"""In-memory read-only graph & source query index over _ref/graph.json."""
from __future__ import annotations
from array import array
import collections
import hashlib
import heapq
from itertools import accumulate
import json
import os
from pathlib import Path
import re
import sqlite3
from .brain_precompute import feature_clusters, top_called_symbols
from .feature_map import action_line, build_features, feature_mermaid
from .diff_engine import format_diff_markdown, semantic_diff_workspaces
from .graph_ops import TypedGraph
import stat

VERSION = "1.0.0"
MCP_PROTOCOL_VERSION = "2024-11-05"
HEADER_LINES = 10
MAX_SLICE_LINES = 250


class QueryError(Exception):
    pass


BUDGET_DEFAULT_BYTES = 12000
BUDGET_MIN_BYTES = 2000
BUDGET_MAX_BYTES = 60000
_BUDGET_PROTECTED = frozenset({
    "stats", "summary", "workspace", "query", "count", "category", "domain", "hint",
    "mechanicsSummary", "gameContextSummary", "networkArchitecture", "verifiedLiveFlows", "evidenceOverlay",
    "unknownReasons", "unknownHints", "argTypeGaps",
})
NETWORK_REMOTE_CLASSES = frozenset({"RemoteEvent", "RemoteFunction", "UnreliableRemoteEvent"})
PROTOCOL_LIST_CAP = 8
PROTOCOL_DETAIL_CAP = 40


# --- Remote signature merge (keep byte-identical in potassium_ref_pkg/surface.py and potassium_ref_query_pkg/index.py;
# the two packages ship separately, tests/reference_analysis.py pins them equal). ---
_SIG_NETWORK = frozenset({"RemoteEvent", "RemoteFunction", "UnreliableRemoteEvent"})
_SIG_PLAYER_ARG_APIS = frozenset({"FireClient", "FireClients", "InvokeClient"})
_SIG_NUM = re.compile(r"^-?(?:0x[0-9a-fA-F_]+|\d[\d_]*\.?\d*(?:[eE][+-]?\d+)?|\.\d+)$")
_SIG_MAX_SLOTS = 10


def _sig_literal_type(shape):
    s = shape.strip() if isinstance(shape, str) else ""
    if s in ("true", "false"):
        return "boolean"
    if s == "nil":
        return "nil"
    if _SIG_NUM.match(s):
        return "number"
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return "string"
    if s.startswith("{"):
        return "table"
    return None


def _sig_known(t):
    return isinstance(t, str) and t.strip() not in ("", "?", "any", "unknown")


def _sig_union(per_send, i):
    """Union of per-send slot types at index i; None when any send that has the slot is unknown."""
    seen = set()
    for lst in per_send:
        if i < len(lst):
            if not _sig_known(lst[i]):
                return None
            seen.update(lst[i].split("|"))
    return "|".join(sorted(seen)) if seen else None


def live_absent_bound(spy, direction):
    """Observed max arity n of a direction ("s2c" | "c2s") when the live evidence is solid (>= 20 events), else None.
    Unresolved slots at positions > n are then absent (the sender never passes them), not unknown."""
    shape = (spy or {}).get("liveShape") or {}
    key, count_key = ("S->C", "serverToClientCount") if direction == "s2c" else ("C->S", "clientToServerCount")
    arities = [a for a in ((shape.get("arities") or {}).get(key) or []) if isinstance(a, int) and not isinstance(a, bool) and a >= 0]
    count = shape.get(count_key)
    if not arities or not isinstance(count, int) or isinstance(count, bool) or count < 20:
        return None
    return max(arities)


def _sig_direction(method, observed, static, static_src, sends, offset_of, live_arities, declared=0, absent_from=None):
    arities = [max(0, int(s.get("argCount") or 0) - offset_of(s)) for s in sends] + [a for a in live_arities if isinstance(a, int)]
    shapes = [list(s.get("argShapes") or [])[offset_of(s):] for s in sends]
    if absent_from is not None:
        # A slot is absent only past BOTH the live max arity and every static sender's arity; a vararg sender makes it unknowable.
        def multi(sh):
            # `...`/unpack, or a call in LAST position (it can return several values; a call elsewhere counts as one)
            if any("..." in str(x) or "unpack(" in str(x) for x in sh):
                return True
            last = str(sh[-1]).strip() if sh else ""
            return last == "call" or (last.endswith(")") and "(" in last and not last.startswith(("(", '"', "'", "{")))

        if any(multi(sh) for sh in shapes):
            absent_from = None
        else:
            absent_from = max([absent_from] + [max(0, int(s.get("argCount") or 0) - offset_of(s)) for s in sends])
    lits = [[_sig_literal_type(x) for x in sh] for sh in shapes]
    stat_sends = [list(s.get("staticArgTypes") or [])[offset_of(s):] for s in sends if s.get("staticArgTypes") is not None]
    n = max([len(observed), len(static)] + [len(x) for x in lits] + arities + [declared])
    n = min(n, 32)
    low = min(arities) if arities else n
    parts, srcs, typed, absent = [], [], 0, []
    for i in range(n):
        optional = i >= low
        if i < len(observed) and _sig_known(observed[i]):
            t, src = observed[i].strip(), "O"
        elif i < len(static) and _sig_known(static[i]):
            t, src = static[i].strip(), static_src
        elif _sig_union(stat_sends, i):
            t, src = _sig_union(stat_sends, i), static_src
        elif _sig_union(lits, i):
            t, src = _sig_union(lits, i), "L"
        elif absent_from is not None and i >= absent_from:
            t, src = "nil", "A"  # known not to be sent; not an observed type, so it is not counted as typed
            absent.append(i + 1)
            optional = False  # an absent slot is not "optional": no trailing `?`
        else:
            t, src = "?", "?"
        typed += src not in ("?", "A")
        if len(t) > 40:
            t = t[:39] + "…"
        parts.append(t + ("?" if optional else ""))
        srcs.append(src)
    shown = parts[:_SIG_MAX_SLOTS] + (["…"] if len(parts) > _SIG_MAX_SLOTS else [])
    return f"{method}({', '.join(shown)})", "".join(srcs), typed, n, absent


def merge_remote_signature(item):
    """One merged signature per direction: observed > static/usage > literal shape per slot.

    Returns {signature:{c2s,s2c,local}, signatureSources:{...}, typedSlots, totalSlots}; directions without sites are omitted.
    When live evidence shows trailing slots are never sent, `absent` lists them per direction and `absentSlots` counts them;
    they are neither typed nor unknown, so typedSlots + absentSlots <= totalSlots.
    Source letters per slot: O observed, S static, U usage, L literal, A absent, ? unknown. Trailing `?` on a type marks an optional slot."""
    cls = item.get("className") or ""
    sends, listeners = item.get("sends") or [], item.get("listeners") or []
    spy = item.get("liveSpy") or {}
    shape = spy.get("liveShape") or {}
    arities = shape.get("arities") or {}
    cs = [s for s in sends if s.get("direction") == "client->server"]
    sc = [s for s in sends if s.get("direction") in ("server->client", "server->clients")]
    loc = [s for s in sends if s.get("direction") == "local"]
    zero = lambda s: 0
    skip_player = lambda s: 1 if s.get("api") in _SIG_PLAYER_ARG_APIS else 0
    out_sig, out_src, typed, total, out_absent = {}, {}, 0, 0, {}

    def put(key, res):
        nonlocal typed, total
        out_sig[key], out_src[key] = res[0], res[1]
        typed += res[2]
        total += res[3]
        if res[4]:
            out_absent[key] = res[4]

    def handler_params(lis):
        """Max positional param count of the listeners, or None when one is variadic (no bound can be derived)."""
        lists = [list(l.get("params") or []) for l in lis]
        return None if any("..." in q for q in lists) else max([len(q) for q in lists] + [0])

    obs_c = list(spy.get("observedArgTypes") or [])
    st_c = list(item.get("inferredArgTypes") or [])
    if cs or st_c or obs_c or int(spy.get("clientToServerCount") or 0):
        invoke = any(s.get("api") == "InvokeServer" for s in cs) or (not cs and cls == "RemoteFunction")
        bound_c = live_absent_bound(spy, "c2s")
        lis_c = [l for l in listeners if l.get("direction") == "client->server"]
        hp_c = handler_params(lis_c) if bound_c is not None and lis_c else None
        declared_c = max(hp_c - 1, 0) if hp_c else 0  # the first handler param is the player
        put("c2s", _sig_direction("InvokeServer" if invoke else "FireServer", obs_c, st_c, "S", cs, zero, arities.get("C->S") or [], declared_c,
                                  bound_c if hp_c is not None else None))
    obs_s = list(spy.get("observedListenerArgTypes") or [])
    st_s = list(item.get("inferredListenerArgTypes") or [])
    lis_s = [l for l in listeners if l.get("direction") == "server->client"]
    if lis_s or sc or st_s or obs_s or int(spy.get("serverToClientCount") or 0):
        apis = sorted({str(l.get("api", "")).split(":")[0] for l in lis_s if l.get("api")})
        method = apis[0] if apis else ("OnClientInvoke" if any(s.get("api") == "InvokeClient" for s in sc) or cls == "RemoteFunction" else "OnClientEvent")
        bound_s = live_absent_bound(spy, "s2c")
        put("s2c", _sig_direction(method, obs_s, st_s, "U", sc, skip_player, arities.get("S->C") or [], max([len(l.get("params") or []) for l in lis_s] + [0]),
                                  bound_s if lis_s and handler_params(lis_s) is not None else None))
    lis_l = [l for l in listeners if l.get("direction") == "local"]
    if loc or lis_l:
        meth = "Invoke" if any(s.get("api") == "Invoke" for s in loc) else "Fire"
        put("local", _sig_direction(meth, [], [], "S", loc, zero, [], max([len(l.get("params") or []) for l in lis_l] + [0])))
    result = {"signature": out_sig, "signatureSources": out_src, "typedSlots": typed, "totalSlots": total}
    if out_absent:
        result["absent"] = out_absent
        result["absentSlots"] = sum(len(v) for v in out_absent.values())
    return result


# --- Live evidence fusion (keep byte-identical in potassium_ref_pkg/surface.py and potassium_ref_query_pkg/index.py;
# graph.py fuses evidence at build time, the MCP overlay re-applies it at query time; tests/live_evidence.py pins them equal). ---
def _live_clean_type(text, limit=48):
    s = str(text).replace("\r", " ").replace("\n", " ").replace("`", "'").replace("](", "] (")
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[:limit - 3] + "..."


def live_remote_lookup(remotes):
    """remotes: iterable of (id, logicalPath, name). Returns (by lower logical path, by lower name -> [ids])."""
    by_path, by_name = {}, {}
    for ident, logical, name in sorted(remotes, key=lambda r: str(r[0])):
        by_path[str(logical).lower()] = ident
        by_name.setdefault(str(name).lower(), []).append(ident)
    return by_path, by_name


def live_shape_map(raw, by_path, by_name):
    """Match persisted argShape records to remote ids. Returns ({id: {"C->S"|"S->C": {count, types, arities}}}, unmatched path count)."""
    shapes, missed = {}, set()
    for shp in (raw if isinstance(raw, list) else [])[:400]:
        if not isinstance(shp, dict) or shp.get("direction") not in ("S->C", "C->S"):
            continue
        spath = str(shp.get("path") or "").replace(".", "/").strip("/")
        matched = by_path.get(spath.lower())
        if matched is None and spath:
            cands = by_name.get(spath.split("/")[-1].lower(), [])
            if len(cands) == 1:
                matched = cands[0]
        raw_types = shp.get("types")
        if matched is None or not isinstance(raw_types, list):
            missed.add(spath.lower())
            continue
        count = shp.get("count") if isinstance(shp.get("count"), int) and not isinstance(shp.get("count"), bool) else 0
        prior = shapes.setdefault(matched, {}).get(shp["direction"])
        if prior is None or count > prior["count"]:
            shapes[matched][shp["direction"]] = {
                "count": count,
                "types": [_live_clean_type(t) for t in raw_types[:12]],
                "arities": sorted(a for a in (shp.get("arities") or []) if isinstance(a, int) and not isinstance(a, bool))[:8],
            }
    return shapes, len(missed)


def fuse_live_shape(entry, shape):
    """Fold one remote's observed shapes into a protocol entry's liveSpy (in place; the caller passes a private copy).
    Spy-log C->S types stay preferred; observed S->C types replace; a liveSpy made from evidence alone is rebuilt."""
    cs_shape, sc_shape = shape.get("C->S"), shape.get("S->C")
    samples = entry.get("observedSamples") or []
    lspy = entry.get("liveSpy")
    if lspy is None or not samples:
        lspy = {
            "count": sum(v["count"] for v in shape.values()),
            "clientToServerCount": cs_shape["count"] if cs_shape else 0,
            "serverToClientCount": sc_shape["count"] if sc_shape else 0,
            "observedArgTypes": [],
            "sampleArgs": "",
            "callers": [],
        }
    else:
        lspy = dict(lspy)
    spy_typed = any(o.get("direction") == "client->server" and o.get("argTypes") for o in samples)
    if cs_shape and not spy_typed:
        lspy["observedArgTypes"] = cs_shape["types"]
    if sc_shape:
        lspy["observedListenerArgTypes"] = sc_shape["types"]
    lspy["liveShape"] = {"evidence": "observed-live-shape",
                         "clientToServerCount": cs_shape["count"] if cs_shape else 0,
                         "serverToClientCount": sc_shape["count"] if sc_shape else 0,
                         "arities": {k: v["arities"] for k, v in sorted(shape.items())}}
    entry["liveSpy"] = lspy
    return entry


def live_listener_map(raw, by_path, by_name):
    """Match persisted listener-state records (S->C) to remote ids. Returns {id: {"state": "present"|"none"|"released", "checks", "at"}}."""
    names = {"connected": "present", "no-listener": "none", "released": "released"}
    out = {}
    for rec in (raw if isinstance(raw, list) else [])[:1200]:
        if not isinstance(rec, dict) or rec.get("direction") != "S->C" or rec.get("state") not in names:
            continue
        spath = str(rec.get("path") or "").replace(".", "/").strip("/")
        matched = by_path.get(spath.lower())
        if matched is None and spath:
            cands = by_name.get(spath.split("/")[-1].lower(), [])
            if len(cands) == 1:
                matched = cands[0]
        if matched is None:
            continue
        at = rec.get("at") if isinstance(rec.get("at"), (int, float)) and not isinstance(rec.get("at"), bool) else 0
        checks = rec.get("checks") if isinstance(rec.get("checks"), int) and not isinstance(rec.get("checks"), bool) else 0
        prior = out.get(matched)
        if prior is None or at >= prior["at"]:
            out[matched] = {"state": names[rec["state"]], "checks": checks, "at": at}
    return out


def fuse_live_listener(entry, listener):
    """Attach the runtime listener state to a protocol entry (in place; the caller passes a private copy)."""
    entry["liveListener"] = dict(listener)
    return entry


# Passive client->server timing (opt-in outgoing capture): histogram buckets are fixed log-scale upper edges in ms (the last
# bucket is open-ended). Keep these edges identical to OUTGOING.gapEdgesMs in dev/scripts/Potassium Live.luau and TIMING_EDGES_MS in
# potassium_live.py; tests/live_evidence.py pins them.
TIMING_EDGES_MS = (1, 2, 5, 10, 20, 35, 50, 75, 100, 150, 250, 400, 600, 1000, 3000)
TIMING_CLIENT_TOLERANCE = 0.9


def _timing_int(value, default=0):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default


def _timing_hist(raw):
    out = [0] * (len(TIMING_EDGES_MS) + 1)
    for i, v in enumerate(raw[:len(out)] if isinstance(raw, list) else []):
        out[i] = min(_timing_int(v), 1 << 40)
    return out


def timing_percentile_ms(hist, q):
    """q-quantile (0..1) of a bucket histogram in ms, interpolated linearly inside its bucket; the open last bucket reports its lower edge."""
    total = sum(hist)
    if total <= 0:
        return None
    target, cum = q * total, 0
    for i, n in enumerate(hist):
        if n and cum + n >= target:
            lo = TIMING_EDGES_MS[i - 1] if i else 0
            if i >= len(TIMING_EDGES_MS):
                return float(lo)
            return round(lo + (TIMING_EDGES_MS[i] - lo) * (target - cum) / n, 1)
        cum += n
    return float(TIMING_EDGES_MS[-1])


def live_timing_map(raw, by_path, by_name):
    """Match persisted timing rows (C->S) to remote ids and sum rows that land on one remote.
    Returns {id: {"sends", "minGapMs", "gaps", "maxPerSecond", "starts", "done", "rtt"}}."""
    out = {}
    for rec in (raw if isinstance(raw, list) else [])[:400]:
        if not isinstance(rec, dict) or rec.get("direction") != "C->S":
            continue
        spath = str(rec.get("path") or "").replace(".", "/").strip("/")
        matched = by_path.get(spath.lower())
        if matched is None and spath:
            cands = by_name.get(spath.split("/")[-1].lower(), [])
            if len(cands) == 1:
                matched = cands[0]
        sends = _timing_int(rec.get("sends"))
        if matched is None or sends <= 0:
            continue
        gap = rec.get("minGapMs")
        gap = round(float(gap), 3) if isinstance(gap, (int, float)) and not isinstance(gap, bool) and gap >= 0 else None
        cur = out.get(matched)
        if cur is None:
            cur = out[matched] = {"sends": 0, "minGapMs": None, "gaps": [0] * (len(TIMING_EDGES_MS) + 1), "maxPerSecond": 0,
                                  "starts": 0, "done": 0, "rtt": [0] * (len(TIMING_EDGES_MS) + 1)}
        cur["sends"] += sends
        if gap is not None and (cur["minGapMs"] is None or gap < cur["minGapMs"]):
            cur["minGapMs"] = gap
        cur["gaps"] = [a + b for a, b in zip(cur["gaps"], _timing_hist(rec.get("gaps")))]
        cur["maxPerSecond"] = max(cur["maxPerSecond"], _timing_int(rec.get("maxPerSec", rec.get("maxPerSecond"))))
        cur["starts"] += _timing_int(rec.get("starts"))
        cur["done"] += _timing_int(rec.get("done"))
        cur["rtt"] = [a + b for a, b in zip(cur["rtt"], _timing_hist(rec.get("rtt")))]
    return out


def fuse_live_timing(entry, timing):
    """Attach `liveTiming` (and `observedVsClient` when the remote also has a literal client pace) to a protocol entry (in place; private copy)."""
    live = {"sends": timing["sends"], "minGapMs": timing["minGapMs"], "p50GapMs": timing_percentile_ms(timing["gaps"], 0.5),
            "maxPerSecond": timing["maxPerSecond"]}
    if timing["starts"] > 0:
        live["invokeRtt"] = {"p50Ms": timing_percentile_ms(timing["rtt"], 0.5), "p95Ms": timing_percentile_ms(timing["rtt"], 0.95),
                             "incomplete": max(0, timing["starts"] - timing["done"])}
    entry["liveTiming"] = live
    mins = [v["minInterval"] for v in (entry.get("clientPacing") or {}).values() if isinstance(v, dict) and v.get("minInterval") is not None]
    if mins and live["minGapMs"] is not None:
        client_ms = min(mins) * 1000.0
        entry["observedVsClient"] = {
            "clientMinIntervalMs": round(client_ms, 1), "observedMinGapMs": live["minGapMs"],
            "verdict": "faster-than-client" if live["minGapMs"] < client_ms * TIMING_CLIENT_TOLERANCE else "within-client-pace",
            "scope": "remote-wide: every command of the remote is mixed in the observed gaps",
        }
    return entry


# --- Why an argument slot is unknown (query side only; vocabulary is fixed, see LIVE-MODE.md) ---
UNKNOWN_REASONS = ("no-runtime-listener", "listened-not-fired", "no-static-listener", "c2s-not-captured", "no-live-session", "not-fired", "few-events", "observed-untyped", "unresolved")
UNKNOWN_HINTS = {
    "c2s-not-captured": "No outgoing evidence: live_watch with outgoing=true (hooks FireServer/InvokeServer) captures C->S arg types.",
    "no-runtime-listener": "The game had no OnClientEvent listener when checked, so Observe never connected (queue guard): nothing to capture until a listener exists.",
    "listened-not-fired": "A client listener exists but the server fired nothing while observed: trigger the feature in game, then live_watch/Observe again.",
    "no-static-listener": "No client listener in the analysed source and no runtime information for this remote.",
    "no-live-session": "No live evidence for this place yet: start Live Mode (and Observe) in the game.",
    "not-fired": "A static client listener exists, no runtime listener state and zero events were recorded: run Observe (current agent) and trigger the feature in game.",
    "few-events": "Fewer than 20 events were recorded for this direction (below the threshold for typing/absent slots): more play time may resolve it.",
    "observed-untyped": "20 or more events were recorded but the slot's type could not be inferred (for example nil or an unsupported value on every call).",
}


PACING_HINT = ("clientPacing is the game's OWN client pace for that send (a known-safe rate). It is NOT the server's limit: going faster is "
               "unverified and server limits are not visible from client code. liveTiming/observedVsClient (opt-in outgoing capture) show how fast sends really went.")


def pacing_label(client_pacing) -> str | None:
    """Compact one-liner of a `clientPacing` dict, e.g. ">=0.51s debounce-wait" (smallest literal pace across commands)."""
    if not isinstance(client_pacing, dict) or not client_pacing:
        return None
    order = ("time-guard", "debounce-wait", "loop-wait", "config-cooldown")
    mins = [v["minInterval"] for v in client_pacing.values() if v.get("minInterval") is not None]
    vias = sorted({x for v in client_pacing.values() for x in v.get("via", [])}, key=lambda x: order.index(x) if x in order else 9)
    head = f">={min(mins):g}s " + "+".join(vias) if mins else "+".join(vias) + " (interval from config)"
    paced = sum(v["pacedSites"] for v in client_pacing.values())
    total = sum(v["totalSites"] for v in client_pacing.values())
    return head + (f" ({paced}/{total} sites)" if paced < total else "")


def remote_listener(p) -> dict:
    """S->C listener summary: {static: count of OnClientEvent/OnClientInvoke listeners, runtime: present|none|released|unknown, at?}."""
    static = len([l for l in (p.get("listeners") or []) if l.get("direction") == "server->client"])
    live = p.get("liveListener") if isinstance(p.get("liveListener"), dict) else {}
    runtime = live.get("state") if live.get("state") in ("present", "none", "released") else "unknown"
    out = {"static": static, "runtime": runtime}
    if runtime != "unknown" and isinstance(live.get("at"), (int, float)) and not isinstance(live.get("at"), bool) and live["at"] > 0:
        out["at"] = live["at"]
    return out


def payload_signature(p: dict) -> dict:
    """Compact per-direction/slot table payload shapes from `payloadKeys`: {"c2s": {"1": "table{Health:number, Stamina:?}"}}.
    Separate from merge_remote_signature (whose strings are pinned); same format as potassium_ref_pkg.argtypes.payload_compact."""
    out = {}
    for direction, slots in sorted((p.get("payloadKeys") or {}).items()):
        for slot, rec in sorted(slots.items()):
            keys = rec.get("keys") or {}
            shown = list(keys)[:12]
            more = len(keys) - len(shown) + (1 if rec.get("truncated") else 0)
            parts = [f"{k}:{keys[k]}" for k in shown] + ([f"+{more}"] if more > 0 else [])
            out.setdefault(direction, {})[slot] = "table{" + ", ".join(parts) + "}"
    return out


def arg_slot_counts(protocol) -> tuple:
    """(cToSArgTypes, sToCArgTypes) slot counters of a protocol list: the same rules as the analyzer's build-time `stats`
    (potassium_ref_pkg/graph.py), applied to whatever `liveSpy`/inferred types the entries carry, overlay included."""
    cs = {"slots": 0, "known": 0, "observed": 0, "inferredStatic": 0, "inferredStaticWrapper": 0, "inferredStaticParamUsage": 0}
    sc = {"slots": 0, "known": 0, "observed": 0, "inferredUsage": 0, "inferredUsageForward": 0}
    for p in protocol:
        spy = p.get("liveSpy") or {}
        arity = [min(8, int(s.get("argCount") or 0)) for s in p.get("sends") or [] if s.get("direction") == "client->server"]
        if arity and max(arity):
            obs, inf, srcs = spy.get("observedArgTypes") or [], p.get("inferredArgTypes") or [], p.get("argTypeSources") or []
            for pos in range(max(arity)):
                cs["slots"] += 1
                if pos < len(obs) and obs[pos]:
                    cs["observed"] += 1
                    cs["known"] += 1
                elif pos < len(inf) and inf[pos]:
                    cs["inferredStatic"] += 1
                    cs["known"] += 1
                    src = srcs[pos] if pos < len(srcs) else None
                    if src and src.endswith(":wrapper"):
                        cs["inferredStaticWrapper"] += 1
                    elif src and src.endswith(":param-usage"):
                        cs["inferredStaticParamUsage"] += 1
        arity = [len([n for n in (l.get("params") or []) if n != "..."][:8]) for l in p.get("listeners") or [] if l.get("direction") == "server->client"]
        if arity and max(arity):
            obs, inf, srcs = spy.get("observedListenerArgTypes") or [], p.get("inferredListenerArgTypes") or [], p.get("listenerArgTypeSources") or []
            for pos in range(max(arity)):
                sc["slots"] += 1
                if pos < len(obs) and obs[pos]:
                    sc["observed"] += 1
                    sc["known"] += 1
                elif pos < len(inf) and inf[pos]:
                    sc["inferredUsage"] += 1
                    sc["known"] += 1
                    src = srcs[pos] if pos < len(srcs) else None
                    if src and src.endswith(":forward"):
                        sc["inferredUsageForward"] += 1
    return cs, sc


def has_live_evidence(protocol) -> bool:
    for p in protocol or []:
        spy = p.get("liveSpy") or {}
        if p.get("liveListener") or p.get("liveTiming") or spy.get("liveShape") or int(spy.get("count") or 0) > 0:
            return True
    return False


def unknown_reasons(p, sig: dict, live_any: bool) -> dict:
    """{direction: reason} for each direction of this remote that still has unknown ("?") slots."""
    out = {}
    spy = p.get("liveSpy") or {}
    sources = sig.get("signatureSources") or {}
    for direction in ("c2s", "s2c", "local"):
        if "?" not in (sources.get(direction) or ""):
            continue
        if direction == "local":
            out[direction] = "unresolved"
        elif not live_any:
            out[direction] = "no-live-session"
        elif direction == "c2s":
            seen = int(spy.get("clientToServerCount") or 0)
            out[direction] = "c2s-not-captured" if seen <= 0 else ("few-events" if seen < 20 else "observed-untyped")
        else:
            listener = remote_listener(p)
            seen = int(spy.get("serverToClientCount") or 0)
            if seen > 0:
                out[direction] = "few-events" if seen < 20 else "observed-untyped"
            elif listener["runtime"] in ("none", "released"):
                out[direction] = "no-runtime-listener"
            elif listener["runtime"] == "present":
                out[direction] = "listened-not-fired"
            elif listener["static"] == 0:
                out[direction] = "no-static-listener"
            else:
                out[direction] = "not-fired"
    return out


def unknown_slot_summary(protocol, live_any: bool) -> tuple:
    """(total unknown slots, {reason: slots}) over the network remotes of `protocol`."""
    counts, total = {}, 0
    for p in protocol or []:
        if p.get("className") not in NETWORK_REMOTE_CLASSES:
            continue
        sig = merge_remote_signature(p)
        for direction, reason in unknown_reasons(p, sig, live_any).items():
            n = (sig["signatureSources"].get(direction) or "").count("?")
            counts[reason] = counts.get(reason, 0) + n
            total += n
    return total, dict(sorted(counts.items()))


def clamp_budget_bytes(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = BUDGET_DEFAULT_BYTES
    return max(BUDGET_MIN_BYTES, min(n, BUDGET_MAX_BYTES))


def _jb(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _budget_lists(node, path, inside_list, protected, out):
    """Collect (container, key, path, inner) for every list with more than one item, in sorted-key order."""
    if isinstance(node, list):
        out.append((node, path, inside_list))
        for item in node:
            if isinstance(item, (list, dict)):
                _budget_lists(item, path + "[]", True, protected, out)
    elif isinstance(node, dict):
        for k in sorted(node, key=str):
            v = node[k]
            if protected and k in protected:
                continue
            if isinstance(v, (list, dict)):
                _budget_lists(v, f"{path}.{k}" if path else str(k), inside_list, None, out)


def _budget_strings(node, cap, protected=None):
    n = 0
    stack = [(node, True)]
    while stack:
        cur, top = stack.pop()
        items = enumerate(cur) if isinstance(cur, list) else (sorted(cur.items(), key=lambda kv: str(kv[0])) if isinstance(cur, dict) else ())
        for k, v in items:
            if top and protected and k in protected:
                continue
            if isinstance(v, str):
                if len(v) > cap and not (top and isinstance(cur, dict)):
                    cur[k] = v[:cap] + "\u2026"
                    n += 1
            elif isinstance(v, (list, dict)):
                stack.append((v, False))
    return n


# Name-like fields used to rank list items against the caller's query when a reply must be trimmed.
_RELEVANCE_NAME_KEYS = frozenset({
    "name", "key", "logicalPath", "scriptPath", "screenGui", "property", "remote", "event", "label",
})
_OMITTED_NAMES_PER_LIST = 12
_OMITTED_NAMES_TOTAL = 40
_FETCH_HINT = "Items listed in omittedNames were cut; call again with query=<name> to get one in full (narrow queries keep exact matches)."


def _is_exact(name: str, q: str) -> bool:
    n = name.lower()
    return n == q or n.endswith("/" + q) or n.endswith("." + q)


def _relevance(item, q: str) -> int:
    """3 = the query names this item (or something inside it), 2 = a name contains it, 1 = it appears anywhere, 0 = absent."""
    if not q:
        return 0
    if isinstance(item, str):
        return 3 if _is_exact(item, q) else (2 if q in item.lower() else 0)
    if not isinstance(item, (dict, list)):
        return 0
    best = 0
    if isinstance(item, dict):
        for k, v in item.items():
            if k in _RELEVANCE_NAME_KEYS and isinstance(v, str):
                if _is_exact(v, q):
                    return 3
                if q in v.lower():
                    best = 2
    stack = [v for v in (item.values() if isinstance(item, dict) else item) if isinstance(v, (dict, list))]
    while stack:  # a container that holds the named thing is as relevant as the thing
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k in _RELEVANCE_NAME_KEYS and isinstance(v, str) and _is_exact(v, q):
                    return 3
                if isinstance(v, (dict, list)):
                    stack.append(v)
        else:
            stack.extend(v for v in cur if isinstance(v, (dict, list)))
    if best:
        return best
    return 1 if q in json.dumps(item, ensure_ascii=False).lower() else 0


def _item_label(item) -> str | None:
    """Short refetch name of a list item: its name field, last path segment only (query matches substrings)."""
    if isinstance(item, dict):
        item = next((item[k] for k in ("name", "key", "logicalPath", "screenGui", "property", "remote", "event", "scriptPath", "label")
                     if isinstance(item.get(k), str) and item[k]), None)
    if not isinstance(item, str) or not item:
        return None
    return item.rsplit("/", 1)[-1][:60] or item[:60]


def fit_to_budget(data: dict, budget_bytes: int = BUDGET_DEFAULT_BYTES, query: str = "") -> dict:
    """Shrink `data` to <= budget_bytes by value: nested lists first, then long strings, then entry lists.

    With a query, the list items least relevant to it go first (`_relevance`); items the query names are never
    dropped. Without one, the longest list loses its tail first. Kept items keep their order. Top-level
    scalars/summary fields are never touched. Adds `truncated: true`, `omitted` (path -> items dropped) and
    `omittedNames` (path -> names of dropped top-level items, refetchable with query=<name>).
    Returns `data` unchanged when it already fits. Deterministic."""
    import copy
    budget = clamp_budget_bytes(budget_bytes)
    if not isinstance(data, dict) or _jb(data) <= budget:
        return data
    out = copy.deepcopy(data)
    original = _jb(data)
    q = str(query or "").strip().lower()
    omitted: dict = {}
    cut_items: dict = {}  # top-level list path -> [(relevance, label)] of dropped items
    strings_cut = 0
    scores: dict = {}
    dropped: list = []  # keeps dropped items alive so their id() is not reused by the score cache

    def size() -> int:
        return _jb(out)

    names_reserve = min(400, budget // 12)

    def target() -> int:
        return budget - 80 - 36 * len(omitted) - (names_reserve if cut_items else 0)

    def score(item) -> int:
        key = id(item)
        if key not in scores:
            scores[key] = _relevance(item, q)
        return scores[key]

    def cut_lists(floor: int, inner_only: bool) -> None:
        while size() > target():
            cands: list = []
            _budget_lists(out, "", False, _BUDGET_PROTECTED, cands)
            best = None
            for lst, path, inner in cands:
                if len(lst) <= floor or (inner_only and not inner):
                    continue
                low = min((score(it) for it in lst), default=3) if q else 0
                if low >= 3:
                    continue  # every item is named by the query
                rank = (low, -len(lst), path)
                if best is None or rank < best[0]:
                    best = (rank, lst, path, inner)
            if best is None:
                return
            (low, _, _), lst, path, inner = best
            want = min(len(lst) - floor, max(1, len(lst) // 3))
            # Drop the lowest-scoring items, latest first, never one the query names; without a query this is
            # the plain tail cut.
            order = range(len(lst) - 1, -1, -1)
            pick = sorted((i for i in order if score(lst[i]) < 3), key=lambda i: (score(lst[i]), -i))[:want] if q else list(order)[:want]
            gone = [lst[i] for i in sorted(pick)]
            for i in sorted(pick, reverse=True):
                del lst[i]
            dropped.extend(gone)
            omitted[path] = omitted.get(path, 0) + len(gone)
            if not inner:
                labels = [(score(it), _item_label(it)) for it in gone]
                cut_items.setdefault(path, []).extend(t for t in labels if t[1] is not None)

    ladder = ((8, None), (8, 300), (4, 300), (4, 120), (2, 120), (1, 80))
    for floor, cap in ladder:
        if cap is not None and size() > target():
            strings_cut += _budget_strings(out, cap, _BUDGET_PROTECTED)
        cut_lists(floor, True)
    if size() > target():
        strings_cut += _budget_strings(out, 80, _BUDGET_PROTECTED)
    cut_lists(1, False)
    out["truncated"] = True
    out["omitted"] = dict(sorted(omitted.items()))
    # Name the cut items, most relevant first, in the room reserved for them (never past the budget).
    names: dict = {}
    room = budget - _jb(out) - len(_FETCH_HINT) - 60
    for path in sorted(cut_items):
        for _, label in sorted(set(cut_items[path]), key=lambda t: (-t[0], t[1]))[:_OMITTED_NAMES_PER_LIST]:
            cost = len(json.dumps(label, ensure_ascii=False).encode("utf-8")) + 1 + (len(path) + 6 if path not in names else 0)
            if cost > room or sum(map(len, names.values())) >= _OMITTED_NAMES_TOTAL:
                break
            names.setdefault(path, []).append(label)
            room -= cost
    if names:
        out["omittedNames"] = names
        out["fetchHint"] = _FETCH_HINT
    if strings_cut:
        out["stringsShortened"] = strings_cut
    out["budgetBytes"] = budget
    out["originalBytes"] = original
    return out


def _resolve_ref_dir(workspace: str | Path) -> Path:
    root = Path(os.path.abspath(str(workspace)))
    ref = root if root.name == "_ref" and (root / "graph.json").is_file() else root / "_ref"
    if not ref.is_dir() or not (ref / "graph.json").is_file():
        raise QueryError(f"Missing _ref/graph.json under {root}. Convert the export first.")
    info = ref.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise QueryError("Refusing to read symlink/junction _ref directory")
    return ref.resolve(strict=True)


def _source_lines(text: str) -> list[str]:
    """Match analyzer lines after universal newline decoding, keeping Unicode separators inside literals."""
    rows = text.split("\n")
    if not rows[-1]:
        rows.pop()
    return rows


class GameRefIndex:
    """Read-only index over _ref/graph.json + _ref/query.sqlite and _ref/readable/."""

    def __init__(self, workspace: str | Path, fast: bool = False):
        self.ref = _resolve_ref_dir(workspace)
        self.workspace = self.ref.parent
        self._db: sqlite3.Connection | None = None
        self._meta_cache: dict[str, object] = {}
        self._full_loaded = False
        self._graph: dict = {}
        self._nodes: dict = {}
        self._scripts: dict = {}
        self._module_calls: list = []
        self._remotes: list = []
        self._edges_by_remote = collections.defaultdict(list)
        self._calls_by_source = collections.defaultdict(list)
        self._calls_by_target = collections.defaultdict(list)
        self._calls_by_symbol = collections.defaultdict(list)
        self.header_lines = HEADER_LINES
        self._overlay: dict | None = None  # live evidence newer than this generation's snapshot (see set_overlay)

        if fast and self._try_open_sqlite():
            return
        self._ensure_full_graph()

    def _try_open_sqlite(self) -> bool:
        db_path = self.ref / "query.sqlite"
        if not db_path.is_file():
            return False
        conn = None
        try:
            graph_path = self.ref / "graph.json"
            graph_size = graph_path.stat().st_size
            uri = db_path.resolve().as_uri() + "?mode=ro"
            # check_same_thread=False: the MCP server may build an index on its prewarm thread and hand it to the main
            # thread; the connection is still used by one thread at a time.
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            meta = dict(conn.execute("SELECT k, v FROM meta WHERE k IN ('graphSize', 'graphSha256', 'headerLines')"))
            if int(meta.get("graphSize", -1)) != graph_size:
                return False
            # A replacement graph can have exactly the same length. Check the
            # producer's digest once per open without materializing its JSON.
            with graph_path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != meta.get("graphSha256"):
                    return False
            if "headerLines" in meta:
                self.header_lines = int(meta["headerLines"])
            self._db = conn
            return True
        except (OSError, sqlite3.Error, TypeError, ValueError):
            return False
        finally:
            if conn is not None and self._db is not conn:
                conn.close()

    def _meta(self, key: str, default=None):
        if self._full_loaded:
            return self._graph.get(key, default)
        if key in self._meta_cache:
            return self._meta_cache[key]
        if self._db is not None:
            row = self._db.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
            if row is not None:
                val = json.loads(row[0])
                self._meta_cache[key] = val
                return val
            # Older indexes may omit whole sections still present in graph.json.
            if key not in {"protocol", "hubs", "mechanics", "flows", "stats"}:
                return default
        self._ensure_full_graph()
        return self._graph.get(key, default)

    def _ensure_full_graph(self) -> None:
        if self._full_loaded:
            return
        raw = (self.ref / "graph.json").read_text(encoding="utf-8")
        self._graph = json.loads(raw)
        self.header_lines = int(self._graph.get("headerLines", HEADER_LINES))
        self._nodes = {n["id"]: n for n in self._graph.get("nodes", [])}
        self._scripts = self._graph.get("scripts", {})
        self._module_calls = self._graph.get("moduleCalls", [])
        self._remotes = self._graph.get("remotes", [])

        self._edges_by_remote = collections.defaultdict(list)
        for edge in self._graph.get("edges", []):
            if edge.get("kind") == "remote":
                self._edges_by_remote[edge["target"]].append(edge)

        self._calls_by_source = collections.defaultdict(list)
        self._calls_by_target = collections.defaultdict(list)
        self._calls_by_symbol = collections.defaultdict(list)
        for mc in self._module_calls:
            self._calls_by_source[mc["source"]].append(mc)
            self._calls_by_target[mc["target"]].append(mc)
            self._calls_by_symbol[mc["symbol"].lower()].append(mc)
        self._full_loaded = True
        if self._db is not None:
            try:
                self._db.close()
            except Exception:
                pass
            self._db = None

    @property
    def graph(self) -> dict:
        self._ensure_full_graph()
        return self._graph

    @property
    def nodes(self) -> dict:
        self._ensure_full_graph()
        return self._nodes

    @property
    def scripts(self) -> dict:
        self._ensure_full_graph()
        return self._scripts

    @property
    def protocol(self) -> list:
        return self._overlay_apply(self._meta("protocol", []))

    # --- live evidence overlay: observed types recorded after this generation was built, applied at query time ---
    def set_overlay(self, overlay: dict | None) -> None:
        """overlay: {"rev", "at", "shapes": [argShape records]} or None. Pass the same dict again to keep the caches."""
        if overlay is self._overlay:
            return
        self._overlay = overlay
        self._protocol_pre_cache = None

    @staticmethod
    def _overlay_lookup(base: list):
        # query.sqlite keeps no remote node names, so the lookup covers remotes that have a protocol entry (a remote
        # with evidence but no entry yet appears after the next rebuild); the short name is the last logical segment.
        return live_remote_lookup((p.get("id"), p.get("logicalPath", ""), str(p.get("logicalPath", "")).rsplit("/", 1)[-1]) for p in base)

    def _overlay_apply(self, base: list) -> list:
        ov = self._overlay
        if ov is None or not isinstance(base, list):
            return base
        cached = self.__dict__.get("_overlay_cache")
        if cached is not None and cached[0] is ov and cached[1] is base:
            return cached[2]
        by_path, by_name = self._overlay_lookup(base)
        shapes, missed = live_shape_map(ov.get("shapes"), by_path, by_name)
        listeners = live_listener_map(ov.get("listeners"), by_path, by_name)
        timings = live_timing_map(ov.get("timing"), by_path, by_name)
        out, applied = [], set()
        for p in base:
            shape, listener, timing = shapes.get(p.get("id")), listeners.get(p.get("id")), timings.get(p.get("id"))
            if shape or listener or timing:
                item = dict(p)
                if shape:
                    fuse_live_shape(item, shape)
                    item["liveSpy"]["overlay"] = True
                    applied.add(p.get("id"))
                if listener:
                    fuse_live_listener(item, listener)
                if timing:
                    item.pop("observedVsClient", None)
                    fuse_live_timing(item, timing)
                out.append(item)
            else:
                out.append(p)
        ov["applied"], ov["unmatched"] = len(applied), missed + len([i for i in shapes if i not in applied])
        ov["matchedRemotes"] = len(shapes)
        ov["matchedListeners"] = len(listeners)
        ov["matchedTiming"] = len(timings)
        self._overlay_cache = (ov, base, out)
        return out

    def overlay_info(self) -> dict | None:
        """{rev, at, applied, unmatched} for responses; computes the overlay on first use."""
        ov = self._overlay
        if ov is None:
            return None
        if "applied" not in ov:
            self._overlay_apply(self._meta("protocol", []) or [])
        info = {"rev": ov.get("rev"), "at": ov.get("at"), "applied": ov.get("applied", 0), "unmatched": ov.get("unmatched", 0)}
        if ov.get("matchedListeners"):
            info["listeners"] = ov["matchedListeners"]
        if ov.get("matchedTiming"):
            info["timing"] = ov["matchedTiming"]
        return info

    def timing_counts(self) -> dict:
        """Remotes with passive outgoing timing (opt-in capture): {remotes, sends, fasterThanClient}. Overlay included."""
        out = {"remotes": 0, "sends": 0, "fasterThanClient": 0}
        for p in self._overlay_apply(self._meta("protocol", []) or []):
            live = p.get("liveTiming")
            if isinstance(live, dict):
                out["remotes"] += 1
                out["sends"] += int(live.get("sends") or 0)
                if (p.get("observedVsClient") or {}).get("verdict") == "faster-than-client":
                    out["fasterThanClient"] += 1
        return out
    def listener_counts(self) -> dict:
        """Runtime listener states of the S->C remotes (matched to protocol entries): present | none | released | unknown (a static
        client listener exists but Observe has not reported a state)."""
        counts = {"present": 0, "none": 0, "released": 0, "unknown": 0}
        for p in self._overlay_apply(self._meta("protocol", []) or []):
            if p.get("className") not in ("RemoteEvent", "UnreliableRemoteEvent"):
                continue
            listener = remote_listener(p)
            if listener["runtime"] != "unknown":
                counts[listener["runtime"]] += 1
            elif listener["static"] > 0:
                counts["unknown"] += 1
        return counts

    @staticmethod
    def _protocol_rank(p: dict):
        """Network remotes first, then relevance (senders+listeners desc), then name: deterministic."""
        net = 0 if p.get("className") in NETWORK_REMOTE_CLASSES else 1
        return (net, -(len(p.get("sends", [])) + len(p.get("listeners", []))), str(p.get("logicalPath", "")), str(p.get("id", "")))

    @property
    def protocol_ranked(self) -> list:
        cached = self.__dict__.get("_protocol_ranked_cache")
        src = self.protocol
        if cached is None or cached[0] is not src:
            cached = (src, sorted(src, key=self._protocol_rank))
            self._protocol_ranked_cache = cached
        return cached[1]

    @property
    def hubs(self) -> list:
        return self._meta("hubs", [])

    @property
    def mechanics(self) -> dict:
        return self._meta("mechanics", {})

    @property
    def flows(self) -> list:
        return self._meta("flows", [])

    @property
    def module_calls(self) -> list:
        self._ensure_full_graph()
        return self._module_calls

    @property
    def remotes(self) -> list:
        self._ensure_full_graph()
        return self._remotes

    @property
    def edges_by_remote(self):
        self._ensure_full_graph()
        return self._edges_by_remote

    @property
    def calls_by_source(self):
        self._ensure_full_graph()
        return self._calls_by_source

    @property
    def calls_by_target(self):
        self._ensure_full_graph()
        return self._calls_by_target

    @property
    def calls_by_symbol(self):
        self._ensure_full_graph()
        return self._calls_by_symbol

    def _safe_readable_path(self, rel: str | None) -> Path | None:
        if not rel:
            return None
        if not isinstance(rel, str) or "\x00" in rel or ":" in rel or rel.startswith(("/", "\\")):
            return None
        parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            return None
        path = self.ref.joinpath(*parts)
        try:
            if not path.is_file():
                return None
        except OSError:
            return None
        return path

    _TEXT_CACHE_MAX = 64 * 1024 * 1024

    def _read_text_cached(self, path: Path, want_lower: bool = False):
        """Return (text, lowered_or_None); lowered only for pure-ASCII text when requested. Bounded LRU by chars."""
        cache = self.__dict__.setdefault("_text_cache", collections.OrderedDict())
        key = str(path)
        ent = cache.get(key)
        if ent is None:
            text = path.read_text(encoding="utf-8", errors="replace")
            ent = [text, None, text.isascii()]
            if len(text) <= self._TEXT_CACHE_MAX:
                cache[key] = ent
                self._text_cache_bytes = self.__dict__.get("_text_cache_bytes", 0) + len(text)
        else:
            cache.move_to_end(key)
        if want_lower and ent[2] and ent[1] is None:
            ent[1] = ent[0].lower()
            if key in cache:
                self._text_cache_bytes += len(ent[1])
        total = self.__dict__.get("_text_cache_bytes", 0)
        while total > self._TEXT_CACHE_MAX and len(cache) > 1:
            _, old = cache.popitem(last=False)
            total -= len(old[0]) + (len(old[1]) if old[1] is not None else 0)
        self._text_cache_bytes = total
        return ent[0], ent[1]

    def _match_scripts(self, query: str, limit: int = 10) -> list[dict]:
        q = query.strip().lower()
        if not q:
            return []
        if self._db is not None and not self._full_loaded:
            like = f"%{q}%"
            rows = self._db.execute(
                "SELECT id, name_lower, logical_lower, node_json FROM scripts "
                "WHERE id = ? OR name_lower = ? OR logical_lower LIKE ?",
                (query.strip(), q, like),
            ).fetchall()
            exact, suffix, contains = [], [], []
            for sid, nm, lp, njson in rows:
                node = json.loads(njson)
                if lp == q or sid.lower() == q:
                    exact.append(node)
                elif nm == q or lp.endswith("/" + q):
                    suffix.append(node)
                elif q in lp:
                    contains.append(node)
            return (exact + suffix + contains)[:limit]
        exact, suffix, contains = [], [], []
        for sid in self.scripts:
            node = self.nodes.get(sid)
            if not node:
                continue
            lp = node["logicalPath"].lower()
            nm = node["name"].lower()
            if lp == q or sid.lower() == q:
                exact.append(node)
            elif nm == q or lp.endswith("/" + q):
                suffix.append(node)
            elif q in lp:
                contains.append(node)
        matches = exact + suffix + contains
        return matches[:limit]

    def _game_context_summary(self) -> dict | None:
        ctx = self.mechanics.get("gameContext")
        if not isinstance(ctx, dict):
            return None
        counts: dict = {}
        for key in sorted(ctx, key=str):
            val = ctx[key]
            if isinstance(val, (list, dict)):
                counts[key] = len(val)
            elif isinstance(val, bool) or (isinstance(val, (int, float)) and not isinstance(val, bool)):
                counts[key] = val
            elif isinstance(val, str) and len(val) <= 80:
                counts[key] = val
        counts["hint"] = "Use get_runtime_snapshot {kind, query} for live module snapshots, config values, attributes and connections."
        return counts

    def get_game_brain(self) -> dict:
        top_symbols = self._meta("topCalledSymbols", None)
        if top_symbols is None:  # workspace exported before the analyzer precomputed it
            top_symbols = top_called_symbols(self.graph, self.nodes)
        gameplay_hubs = [h for h in self.hubs if not h.get("isLibrary")]
        mech_counts = {
            "tags": len(self.mechanics.get("tags", {})),
            "attributes": len(self.mechanics.get("attributes", {})),
            "keybinds": len(self.mechanics.get("keybinds", {})),
            "loops": len(self.mechanics.get("loops", [])),
            "marketplaceIds": len(self.mechanics.get("marketplaceIds", {})),
            "gameplaySignals": len(self.mechanics.get("gameplaySignals", {})),
            "dataTables": len([t for t in self.mechanics.get("dataTables", []) if not t.get("isLibrary")]),
            "services": sorted(self.mechanics.get("services", {}).keys()),
        }
        return {
            "workspace": str(self.workspace),
            "stats": self._overlay_stats(),
            "topHubs": (gameplay_hubs or self.hubs)[:12],
            "topRemotes": [
                {
                    "logicalPath": p["logicalPath"],
                    "className": p["className"],
                    "inferred": bool(p.get("inferred")),
                    "sends": len(p.get("sends", [])),
                    "listeners": len(p.get("listeners", [])),
                    "commands": p.get("commands", [])[:12],
                    "observedSamples": len(p.get("observedSamples", [])),
                    "signature": merge_remote_signature(p)["signature"],
                    **({"payloadSignature": payload_signature(p)} if p.get("payloadKeys") else {}),
                }
                for p in self.protocol_ranked[:12]
            ],
            "topFlows": self.flows[:10],
            "topCalledSymbols": top_symbols,
            "features": self._brain_features(),
            "featureClusters": self._brain_clusters(),
            "decompileHealth": self._health_summary(),
            "changesSinceLastExport": self._changes_summary(),
            "mechanicsSummary": mech_counts,
            "networkArchitecture": self._meta("networkArchitecture", None),
            "verifiedLiveFlows": self._meta("verifiedLiveFlows", None),
            "gameContextSummary": self._game_context_summary(),
            "argTypeGaps": self._arg_type_gaps(),
            "clientPacing": self._client_pacing_line(),
        }

    def _brain_features(self, limit: int = 12) -> list:
        """Named game systems, one compact line each (whole system + diagram: lookup {"section":"features","query":name})."""
        return [
            {"name": f["name"], "confidence": f.get("confidence"), "scripts": f.get("scriptCount", 0),
             "triggers": (f.get("triggers") or [])[:3], "remotes": len(f.get("remotes") or []), "uses": (f.get("uses") or [])[:4]}
            for f in (self._features_map().get("features") or [])[:limit]
        ]

    def _brain_clusters(self, limit: int = 8) -> list:
        """Top feature clusters, one compact line each (full lists: get_feature_clusters, a deprecated alias that stays callable)."""
        return [
            {"cluster": c["cluster"], "scripts": c["scriptCount"], "remotes": len(c["remotes"]),
             "entry": (c["entryScripts"] or [None])[0], "topModule": (c["topModules"] or [{}])[0].get("logicalPath")}
            for c in self.get_feature_clusters(limit)["clusters"]
        ]

    def _changes_summary(self, top: int = 8) -> dict | None:
        """What changed against the compared snapshot (explicit --previous or the same-place same-folder baseline)."""
        if not self._meta("comparisonProvided", False):
            skipped = self._meta("comparisonSkipped", None)
            return {"compared": False, "skipped": skipped} if skipped else None
        changes = self._meta("changes", []) or []
        by_kind: dict = {}
        for item in changes:
            label = f"{item.get('collection')}:{item.get('kind')}"
            by_kind[label] = by_kind.get(label, 0) + 1
        return {
            "compared": True,
            "source": self._meta("comparisonSource", None) or "explicit",
            "count": len(changes),
            "watched": sum(1 for item in changes if item.get("watch")),
            "byKind": dict(sorted(by_kind.items())),
            "top": [f"{item.get('kind')} {item.get('path')}" for item in changes[:top]],
        }

    @staticmethod
    def _critical_row(row):
        if row.get("provenance") in {"missing-source", "pass4-bytecode-disasm"}:
            return False
        if any(row.get(k) is None for k in ("provenance", "isLibrary", "readabilityScore", "lineCount")):
            return None
        return not row["isLibrary"] and row["readabilityScore"] < 75 and row["lineCount"] >= 30

    def _critical_total(self, health):
        total = health.get("lowReadabilityCriticalCount")
        if total is not None:
            return total
        preview = health.get("lowReadabilityCritical")
        if preview is None:
            return None
        if len(preview) < 40:
            return len(preview)
        # A full legacy preview is only a lower bound. Reconstruct the total
        # only when every unique script has the fields used by the analyzer.
        cached = getattr(self, "_critical_total_cache", None)
        if cached is not None and cached[0] is health:
            return cached[1]
        clones = (self._meta("dedup", {}) or {}).get("canonicalMap") or {}
        seen = count = 0
        for sid, row in (health.get("perScript") or {}).items():
            if sid in clones:
                continue
            seen += 1
            critical = self._critical_row(row)
            if critical is None:
                return None
            count += critical
        total = count if seen == health.get("uniqueScripts") and count >= len(preview) else None
        self._critical_total_cache = (health, total)
        return total

    def _health_summary(self) -> dict:
        health = self._meta("decompileHealth", {}) or {}
        total = health.get("uniqueScripts", 0)
        counts = health.get("provenanceCounts") or {}
        missing = health.get("missingSourceCount")
        coverage = health.get("sourceCoverage")
        score = health.get("decompiledReadability")
        # Older exports only stored the overall mean. Recover the source-only
        # mean from complete, clone-free scores, never from a rounded average.
        if missing is None and counts and sum(counts.values()) == total:
            missing = counts.get("missing-source", 0)
        if missing is not None and total:
            sourced = total - missing
            if coverage is None:
                coverage = round(100 * sourced / total, 1)
            if score is None and sourced:
                clones = (self._meta("dedup", {}) or {}).get("canonicalMap") or {}
                scores = [row.get("readabilityScore") for sid, row in (health.get("perScript") or {}).items()
                          if sid not in clones and row.get("provenance") != "missing-source"]
                if len(scores) == sourced and None not in scores:
                    score = round(sum(scores) / sourced, 1)
        return {
            "uniqueScripts": total,
            "averageReadability": health.get("averageReadability", 0.0),
            "decompiledReadability": score,
            "sourceCoverage": coverage,
            "missingSourceCount": missing,
            "nonFallbackSourceCount": health.get("nonFallbackSourceCount"),
            "nonFallbackCoverage": health.get("nonFallbackCoverage"),
            "nonFallbackReadability": health.get("nonFallbackReadability"),
            "provenanceCounts": counts,
            "missingOrFallbackCount": health.get("missingOrFallbackCount", 0),
            "lowReadabilityCritical": self._critical_total(health),
        }

    def _client_pacing_line(self) -> str | None:
        """One line: how many client remotes the game paces itself (known-safe pace, not the server limit) and the busiest examples."""
        stats = (self._meta("stats") or {}).get("pacing") or {}
        if not stats.get("pacedRemotes"):
            return None
        rows = [(p, pacing_label(p["clientPacing"])) for p in self.protocol if p.get("clientPacing")]
        rows.sort(key=lambda r: (-sum(v["pacedSites"] for v in r[0]["clientPacing"].values()), str(r[0].get("logicalPath", ""))))
        shown = "; ".join(f"{str(p['logicalPath']).rsplit('/', 1)[-1]} {label}" for p, label in rows[:4])
        return (f"{stats['pacedRemotes']}/{stats.get('remotes', 0)} client remotes ({stats.get('pacedSites', 0)} send sites) are paced by the game's own "
                f"client code: a known-safe pace, NOT the server limit (going faster is unverified). {shown}")[:480]

    def _arg_type_gaps(self) -> str | None:
        """One line: unknown argument slots by reason, plus runtime listener states (live data only)."""
        proto = self.protocol
        total, counts = unknown_slot_summary(proto, has_live_evidence(proto) or self._overlay is not None)
        if not total:
            return None
        line = f"{total} unknown arg slots: " + ", ".join(f"{k} {v}" for k, v in counts.items())
        listeners = self.listener_counts()
        if any(listeners[k] for k in ("present", "none", "released")):
            line += f"; S->C listeners runtime present {listeners['present']}, none {listeners['none']}, released {listeners['released']}"
        return line

    def _overlay_stats(self) -> dict:
        stats = self._meta("stats", {})
        info = self.overlay_info()
        if info is None or not isinstance(stats, dict):
            return stats
        out = dict(stats, liveEvidence=self._overlay["matchedRemotes"], evidenceOverlay=info)
        # Slot counters follow the overlay: build-time value plus the change the overlay makes to the counted slots, so a
        # generation that already folded the evidence (overlay inactive, this branch not taken) is never counted twice.
        base = self._meta("protocol", []) or []
        over = self._overlay_apply(base)
        cached = self.__dict__.get("_ov_stats_cache")
        if cached is None or cached[0] is not over:
            before, after = arg_slot_counts(base), arg_slot_counts(over)
            deltas = [{k: after[i][k] - before[i][k] for k in after[i]} for i in (0, 1)]
            cached = self._ov_stats_cache = (over, deltas)
        for field, delta in zip(("cToSArgTypes", "sToCArgTypes"), cached[1]):
            if isinstance(stats.get(field), dict) and any(delta.values()):
                out[field] = {k: (v + delta[k] if k in delta and isinstance(v, int) else v) for k, v in stats[field].items()}
        return out

    def _node_lookup(self, sid: str) -> dict:
        if self._full_loaded:
            return self._nodes.get(sid, {})
        if self._db is not None:
            row = self._db.execute("SELECT node_json FROM scripts WHERE id = ?", (sid,)).fetchone()
            if row:
                return json.loads(row[0])
            row = self._db.execute("SELECT remote_json FROM remotes WHERE id = ?", (sid,)).fetchone()
            if row:
                return json.loads(row[0])
            return {}
        return self.nodes.get(sid, {})

    def _remote_edges_for(self, rid: str) -> list[dict]:
        if self._full_loaded:
            return self._edges_by_remote.get(rid, [])
        if self._db is not None:
            rows = self._db.execute(
                "SELECT edge_json FROM edges WHERE kind = 'remote' AND target = ?",
                (rid,),
            ).fetchall()
            return [json.loads(r[0]) for r in rows]
        return self.edges_by_remote.get(rid, [])

    def get_remote_protocol(self, query: str = "", limit: int = 10, untyped: bool = False) -> dict:
        limit = max(1, min(int(limit), 100))
        q = query.strip().lower()
        proto_list = self.protocol_ranked
        live_any = has_live_evidence(proto_list) or (self._overlay is not None and bool(self._overlay.get("shapes") or self._overlay.get("listeners")))
        hits = []
        for p in proto_list:
            lp = p["logicalPath"].lower()
            cmds = " ".join(p.get("commands", [])).lower()
            if not q or q in lp or q in cmds:
                hits.append(p)
        if untyped:
            return self._with_overlay(self._untyped_protocol(query, hits, limit, live_any))
        exact = bool(q) and any(h["logicalPath"].lower() == q or h["logicalPath"].lower().endswith("/" + q) for h in hits)
        cap = PROTOCOL_DETAIL_CAP if (len(hits) == 1 or exact) else PROTOCOL_LIST_CAP
        if q:  # remotes the query names (exact, then path) come before remotes that only carry a matching command
            def tier(h):
                lp = h["logicalPath"].lower()
                return 0 if (lp == q or lp.endswith("/" + q)) else (1 if q in lp else 2)
            hits = sorted(hits, key=tier)
        matches = []
        for p in hits[:limit]:
            item = dict(p)
            item.update(self._signature_extras(p, live_any))
            if p.get("payloadKeys"):
                item["payloadSignature"] = payload_signature(p)
            if p.get("clientPacing"):
                item["pacing"] = pacing_label(p["clientPacing"])
            # Enrich sender/listener script IDs with readable logical paths & code lines.
            edge_lines = {(e["source"], e["line"], e.get("api")): e.get("code", "") for e in self._remote_edges_for(p["id"])}
            item["sendsTotal"] = len(p.get("sends", []))
            item["listenersTotal"] = len(p.get("listeners", []))
            item["sends"] = [
                {
                    **s,
                    "scriptPath": self._node_lookup(s["script"]).get("logicalPath", s["script"]),
                    "readableFile": self._node_lookup(s["script"]).get("readableFile"),
                    "code": edge_lines.get((s["script"], s["line"], s["api"]), "").strip(),
                }
                for s in p.get("sends", [])[:cap]
            ]
            item["listeners"] = [
                {
                    **l,
                    "scriptPath": self._node_lookup(l["script"]).get("logicalPath", l["script"]),
                    "readableFile": self._node_lookup(l["script"]).get("readableFile"),
                    "code": edge_lines.get((l["script"], l["line"], l["api"]), "").strip(),
                }
                for l in p.get("listeners", [])[:cap]
            ]
            matches.append(item)
        # Also include matched remotes that have zero linked protocol entries so caller sees them.
        if q and not matches:
            if self._db is not None and not self._full_loaded:
                rows = self._db.execute(
                    "SELECT id, logical_path, cls, remote_json FROM remotes WHERE logical_lower LIKE ? LIMIT ?",
                    (f"%{q}%", limit),
                ).fetchall()
                for rid, lp, cls, rjson in rows:
                    r = json.loads(rjson)
                    matches.append({
                        "id": rid,
                        "logicalPath": lp,
                        "className": cls,
                        "server": r.get("server", ""),
                        "commands": [],
                        "sends": [],
                        "listeners": [],
                    })
            else:
                for r in self.remotes:
                    node = self.nodes.get(r["id"])
                    if node and q in node["logicalPath"].lower():
                        matches.append({
                            "id": r["id"],
                            "logicalPath": node["logicalPath"],
                            "className": node["className"],
                            "server": r["server"],
                            "commands": [],
                            "sends": [],
                            "listeners": [],
                        })
                        if len(matches) >= limit:
                            break
        result = {"query": query, "count": len(matches), "remotes": matches}
        if any(m.get("clientPacing") for m in matches):
            result["pacingHint"] = PACING_HINT
        return self._with_overlay(result)

    def _with_overlay(self, out: dict) -> dict:
        info = self.overlay_info()
        if info is not None:
            out["evidenceOverlay"] = info
        return out

    @staticmethod
    def _signature_extras(p: dict, live_any: bool, hint: bool = True) -> dict:
        """merge_remote_signature plus, for network remotes, the S->C `listener` summary and `unknownReason` per direction."""
        m = merge_remote_signature(p)
        if p.get("className") in NETWORK_REMOTE_CLASSES:
            m["listener"] = remote_listener(p)
            reasons = unknown_reasons(p, m, live_any)
            if reasons:
                m["unknownReason"] = reasons
                hints = {r: UNKNOWN_HINTS[r] for r in sorted(set(reasons.values())) if r in UNKNOWN_HINTS and r != "unresolved"}
                if hint and "c2s-not-captured" in hints:
                    m["unknownHint"] = hints["c2s-not-captured"]
        return m

    @staticmethod
    def _untyped_protocol(query: str, hits: list, limit: int, live_any: bool = False) -> dict:
        """Network remotes with unresolved argument slots (typedSlots + absentSlots < totalSlots), busiest first: candidates for a live watch."""
        rows, reason_counts = [], {}
        for p in hits:
            if p.get("className") not in NETWORK_REMOTE_CLASSES:
                continue
            m = GameRefIndex._signature_extras(p, live_any, hint=False)
            if m["typedSlots"] + m.get("absentSlots", 0) >= m["totalSlots"]:
                continue
            for direction, reason in (m.get("unknownReason") or {}).items():
                n = (m["signatureSources"].get(direction) or "").count("?")
                reason_counts[reason] = reason_counts.get(reason, 0) + n
            spy = p.get("liveSpy") or {}
            rows.append((
                (-int(spy.get("count") or 0), -(len(p.get("sends", [])) + len(p.get("listeners", []))), m["typedSlots"] + m.get("absentSlots", 0) - m["totalSlots"], str(p.get("logicalPath", "")), str(p.get("id", ""))),
                {
                    "id": p.get("id"),
                    "logicalPath": p.get("logicalPath"),
                    "className": p.get("className"),
                    **m,
                    "sendsTotal": len(p.get("sends", [])),
                    "listenersTotal": len(p.get("listeners", [])),
                    "liveCount": int(spy.get("count") or 0),
                },
            ))
        rows.sort(key=lambda r: r[0])
        out = {"query": query, "untyped": True, "untypedTotal": len(rows), "count": min(len(rows), limit), "remotes": [r[1] for r in rows[:limit]]}
        if reason_counts:
            # slots by reason over every untyped remote of this query (not only the page shown)
            out["unknownReasons"] = dict(sorted(reason_counts.items()))
            out["unknownHints"] = {r: UNKNOWN_HINTS[r] for r in sorted(reason_counts) if r in UNKNOWN_HINTS}
        return out

    def trace_dependencies(self, query: str, depth: int = 2) -> dict:
        depth = max(1, min(int(depth), 4))
        matched = self._match_scripts(query, limit=5)
        if not matched:
            return {"query": query, "found": False, "matches": []}
        root_node = matched[0]
        root_id = root_node["id"]

        def bfs(direction: str) -> list[dict]:
            visited = {root_id}
            frontier = collections.deque([(root_id, 0)])
            out = []
            while frontier:
                cur, d = frontier.popleft()
                if d >= depth:
                    continue
                an = self.scripts.get(cur, {})
                neighbors = (
                    sorted({e["target"] for e in an.get("requires", [])})
                    if direction == "downstream"
                    else list(an.get("requiredBy", []))
                )
                for nb in neighbors:
                    if nb not in visited and nb in self.nodes:
                        visited.add(nb)
                        nd = self.nodes[nb]
                        out.append({"hop": d + 1, "id": nb, "logicalPath": nd["logicalPath"], "className": nd["className"], "readableFile": nd.get("readableFile")})
                        frontier.append((nb, d + 1))
                        if len(out) >= 80:
                            return out
            return out

        an = self.scripts.get(root_id, {})
        calls_out = [
            {
                "target": self.nodes.get(mc["target"], {}).get("logicalPath", mc["target"]),
                "symbol": mc["symbol"],
                "line": mc["line"],
            }
            for mc in self.calls_by_source.get(root_id, [])[:40]
        ]
        calls_in = [
            {
                "caller": self.nodes.get(mc["source"], {}).get("logicalPath", mc["source"]),
                "symbol": mc["symbol"],
                "line": mc["line"],
            }
            for mc in self.calls_by_target.get(root_id, [])[:40]
        ]
        flow = next((f for f in self.flows if f["script"] == root_id), None)
        return {
            "found": True,
            "script": {
                "id": root_id,
                "logicalPath": root_node["logicalPath"],
                "className": root_node["className"],
                "readableFile": root_node.get("readableFile"),
                "parseStatus": an.get("parseStatus"),
                "exports": an.get("exports", []),
                "remotes": [
                    {
                        "remote": self.nodes.get(e["target"], {}).get("logicalPath", e["target"]),
                        "api": e.get("api"),
                        "mode": e.get("mode"),
                        "direction": e.get("direction"),
                        "line": e.get("line"),
                    }
                    for e in an.get("remotes", [])
                ],
            },
            "downstreamRequires": bfs("downstream"),
            "upstreamRequiredBy": bfs("upstream"),
            "moduleCallsOut": calls_out,
            "moduleCallsIn": calls_in,
            "flow": flow,
            "otherMatches": [m["logicalPath"] for m in matched[1:]],
        }

    def find_symbol(self, query: str, limit: int = 30) -> dict:
        limit = max(1, min(int(limit), 100))
        q = query.strip().lower()
        if not q:
            return {"query": query, "exports": [], "calls": []}
        exports = []
        for sid, an in self.scripts.items():
            for fn in an.get("exports", []):
                if q in fn["name"].lower():
                    nd = self.nodes.get(sid, {})
                    # Relative re-exports and call sites still resolve per instance.
                    owner = nd.get("runtimeCloneOf")
                    forwarded = an.get("exportsStatus") == "re-export"
                    if (owner and not forwarded and owner in self.scripts
                            and self.scripts[owner].get("exportsStatus") != "re-export"
                            and nd.get("readableFile") and self.nodes.get(owner, {}).get("readableFile") == nd["readableFile"]):
                        break
                    exports.append({
                        "module": nd.get("logicalPath", sid),
                        "readableFile": nd.get("readableFile"),
                        "name": fn["name"],
                        "line": fn["line"],
                        "method": fn.get("method", False),
                    })
                    if not forwarded and nd.get("runtimeClones"):
                        exports[-1]["runtimeClones"] = nd["runtimeClones"]
                    if len(exports) >= limit:
                        break
            if len(exports) >= limit:
                break
        calls = []
        for sym_lower, items in self.calls_by_symbol.items():
            if q in sym_lower:
                for mc in items:
                    calls.append({
                        "caller": self.nodes.get(mc["source"], {}).get("logicalPath", mc["source"]),
                        "targetModule": self.nodes.get(mc["target"], {}).get("logicalPath", mc["target"]),
                        "symbol": mc["symbol"],
                        "line": mc["line"],
                    })
                    if len(calls) >= limit:
                        break
            if len(calls) >= limit:
                break
        return {"query": query, "exports": exports, "calls": calls}

    def get_mechanics(self, category: str = "all", query: str = "", limit: int = 30) -> dict:
        limit = max(1, min(int(limit), 100))
        cat = category.strip().lower() or "all"
        q = query.strip().lower()
        mech = self.mechanics
        out = {}

        def filter_map(mapping, map_name):
            items = []
            for k, uses in sorted(mapping.items(), key=lambda kv: (-len(kv[1]), kv[0])):
                if q and q not in k.lower():
                    continue
                enriched = []
                for u in uses[:10]:
                    if isinstance(u, dict):
                        sid = u.get("script")
                        enriched.append({**u, "scriptPath": self.nodes.get(sid, {}).get("logicalPath", sid)})
                    else:
                        enriched.append(self.nodes.get(u, {}).get("logicalPath", u))
                items.append({"name": k, "count": len(uses), "samples": enriched})
                if len(items) >= limit:
                    break
            out[map_name] = items

        if cat in {"all", "tags", "tag"}:
            filter_map(mech.get("tags", {}), "tags")
        if cat in {"all", "attributes", "attr", "attrs"}:
            filter_map(mech.get("attributes", {}), "attributes")
        if cat in {"all", "keybinds", "keys", "key", "input", "inputs"}:
            filter_map(mech.get("keybinds", {}), "keybinds")
        if cat in {"all", "signals", "gameplay", "gameplaysignals", "combat"}:
            filter_map(mech.get("gameplaySignals", {}), "gameplaySignals")
        if cat in {"all", "marketplace", "marketplaceids", "shop"}:
            filter_map(mech.get("marketplaceIds", {}), "marketplaceIds")
        if cat in {"all", "services", "service"}:
            filter_map(mech.get("services", {}), "services")
        if cat in {"all", "loops", "loop"}:
            loops = []
            for l in mech.get("loops", []):
                sp = self.nodes.get(l["script"], {}).get("logicalPath", l["script"])
                if q and q not in sp.lower() and q not in l.get("api", "").lower() and q not in l.get("label", "").lower():
                    continue
                loops.append({**l, "scriptPath": sp})
                if len(loops) >= limit:
                    break
            out["loops"] = loops
        if cat in {"all", "tables", "table", "datatables", "data"}:
            tables = []
            for t in mech.get("dataTables", []):
                hay = (t["logicalPath"] + " " + " ".join(t.get("sampleKeys", []))).lower()
                if q and q not in hay:
                    continue
                tables.append(t)
                if len(tables) >= limit:
                    break
            out["dataTables"] = tables
        if cat in {"all", "context", "gamecontext", "live"}:
            out["gameContext"] = mech.get("gameContext")
        return {"category": cat, "query": query, "results": out}

    def get_execution_flows(self, query: str = "", limit: int = 25) -> dict:
        limit = max(1, min(int(limit), 100))
        q = query.strip().lower()
        hits = []
        for fl in self.flows:
            if q:
                hay = " ".join([
                    fl["logicalPath"],
                    *fl.get("triggers", []),
                    *fl.get("remotesSent", []),
                    *fl.get("remotesListened", []),
                    *fl.get("moduleCalls", []),
                    *fl.get("gameplaySignals", []),
                    *fl.get("attributes", []),
                ]).lower()
                if q not in hay:
                    continue
            hits.append(fl)
            if len(hits) >= limit:
                break
        return {
            "query": query,
            "count": len(hits),
            "verifiedLiveFlows": self._meta("verifiedLiveFlows", None),
            "flows": hits,
        }

    def search_scripts(self, pattern: str, limit: int = 25, ignore_case: bool = True) -> dict:
        limit = max(1, min(int(limit), 100))
        flags = re.IGNORECASE if ignore_case else 0
        try:
            rx = re.compile(pattern, flags)
        except re.error as err:
            raise QueryError(f"Invalid regex pattern: {err}") from err
        hits = []
        ok_paths = self.__dict__.setdefault("_ok_paths", {})
        literal = not any(ch in ".^$*+?{}[]\\|()" for ch in pattern)
        needle = pattern if literal else ""
        # Alternatives can bypass a prefix. Drop the last character because
        # even a quantifier after an inline comment can make it optional.
        if not literal and "|" not in pattern:
            prefix = re.match(r"\^?([A-Za-z0-9_]+)", pattern)
            if prefix:
                needle = prefix[1][:-1]
        lit_ci = bool(needle) and ignore_case and needle.isascii()
        lit_cs = bool(needle) and not ignore_case
        needle_l = needle.lower()
        use_db = self._db is not None and not self._full_loaded
        if use_db:
            rows = self._db.execute("SELECT id, node_json, readable FROM scripts").fetchall()
            rows.sort(key=lambda r: r[0])
            readable_by_id = {sid: rel for sid, _, rel in rows}
            entries = ((sid, json.loads(nj)) for sid, nj, _ in rows)
        else:
            entries = ((sid, self.nodes.get(sid)) for sid in sorted(self.scripts))
        for sid, node in entries:
            if not node or node.get("sourceMissing"):
                continue
            rel = node.get("readableFile")
            # Older exports can keep separate readable files for runtime clones.
            owner = node.get("runtimeCloneOf")
            if owner and rel:
                if use_db:
                    owner_rel = readable_by_id.get(owner)
                else:
                    owner_node = self.nodes.get(owner) if owner in self.scripts else None
                    owner_rel = (owner_node or {}).get("readableFile")
                if rel == owner_rel:
                    continue
            path = ok_paths.get(rel)  # validated + existing earlier; the index is immutable per generation
            if path is None:
                path = self._safe_readable_path(rel)
                if path is None:
                    continue
                if isinstance(rel, str):
                    ok_paths[rel] = path
            text, lowered = self._read_text_cached(path, want_lower=lit_ci)
            # Literal-pattern prefilters only ever skip files that cannot match (rx still confirms every hit).
            if lit_ci and lowered is not None and needle_l not in lowered:
                continue
            if lit_cs and needle not in text:
                continue
            # A regex can match an isolated line and fail on the whole file.
            if literal and not rx.search(text):
                continue
            lines = _source_lines(text)
            body = lines[self.header_lines:]
            an = None
            for idx, line in enumerate(body, 1):
                if rx.search(line):
                    if an is None:
                        if use_db:
                            row = self._db.execute("SELECT script_json FROM scripts WHERE id = ?", (sid,)).fetchone()
                            an = json.loads(row[0]) if row else {}
                        else:
                            an = self.scripts[sid]
                    hits.append({
                        "script": node["logicalPath"],
                        "readableFile": node["readableFile"],
                        "line": idx,
                        "text": line.strip()[:180],
                        "requiresCount": len(an.get("requires", [])),
                        "remotesCount": len(an.get("remotes", [])),
                    })
                    if node.get("runtimeClones"):
                        hits[-1]["runtimeClones"] = node["runtimeClones"]
                    if len(hits) >= limit:
                        return {"pattern": pattern, "truncated": True, "count": len(hits), "matches": hits}
        return {"pattern": pattern, "truncated": False, "count": len(hits), "matches": hits}

    def read_script_lines(self, script_query: str, start_line: int = 1, end_line: int = 80) -> dict:
        matched = self._match_scripts(script_query, limit=5)
        if not matched:
            return {"query": script_query, "found": False, "error": "No matching script found"}
        node = matched[0]
        path = self._safe_readable_path(node.get("readableFile"))
        if path is None:
            return {"query": script_query, "found": False, "error": "Readable file unavailable"}
        lines = _source_lines(path.read_text(encoding="utf-8", errors="replace"))
        body = lines[self.header_lines:]
        total = len(body)
        start = max(1, int(start_line))
        end = min(total, max(start, min(int(end_line), start + MAX_SLICE_LINES - 1)))
        sliced = [f"{ln:5d}: {body[ln - 1]}" for ln in range(start, end + 1)]
        an = self.scripts.get(node["id"], {})
        return {
            "found": True,
            "logicalPath": node["logicalPath"],
            "className": node["className"],
            "readableFile": node["readableFile"],
            "totalLines": total,
            "startLine": start,
            "endLine": end,
            "exports": [fn["name"] for fn in an.get("exports", [])[:20]],
            "content": "\n".join(sliced),
            "otherMatches": [m["logicalPath"] for m in matched[1:]],
        }

    def get_feature_clusters(self, limit: int = 16) -> dict:
        """Group non-library, non-clone scripts into functional feature/domain clusters for rapid AI onboarding."""
        limit = max(1, min(int(limit), 100))
        pre = self._meta("featureClusters", None)
        if not isinstance(pre, dict):  # workspace exported before the analyzer precomputed it
            pre = feature_clusters(self.graph, self.nodes)
        out = pre.get("clusters", [])[:limit]
        return {"clusterCount": len(out), "totalDomains": pre.get("totalDomains", 0), "clusters": out}

    def _features_map(self) -> dict:
        pre = self._meta("features", None)
        if not isinstance(pre, dict):  # workspace exported before the analyzer precomputed it
            pre = build_features(self.graph)
        return pre

    @staticmethod
    def _feature_score(f: dict, q: str) -> int:
        """3 = name/slug equals the query, 2 = name contains it, 1 = a member, trigger, GUI, remote or action line does."""
        name = str(f.get("name", "")).lower()
        if q in (name, str(f.get("slug", "")).lower()):
            return 3
        if q in name:
            return 2
        hay = [*f.get("client", []), *f.get("server", []), *f.get("modules", []), *f.get("triggers", []), *f.get("guis", []),
               *(r.get("path", "") for r in f.get("remotes", [])), *f.get("actions", [])]
        return 1 if any(q in str(h).lower() for h in hay) else 0

    def get_features(self, query: str = "", limit: int = 20) -> dict:
        """Named game systems (Shop, Combat, Quest ...) across client and server: members, triggers, remotes, action chains.

        No query: compact list of every system. A query that picks one system returns it whole plus a Mermaid diagram."""
        fmap = self._features_map()
        feats = fmap.get("features") or []
        q = str(query or "").strip().lower()
        limit = max(1, min(int(limit), 60))
        if q:
            scored = sorted(((self._feature_score(f, q), i, f) for i, f in enumerate(feats)), key=lambda t: (-t[0], t[1]))
            scored = [t for t in scored if t[0]]
            if not scored:
                return {"query": query, "matched": False, "features": [c["name"] for c in feats[:30]],
                        "hint": "No system matched; pick a name above, or get_feature_brief {\"query\": ...} for a remote/script substring."}
            best = scored[0][0]
            top = [f for sc, _, f in scored if sc == best]
            if len(top) == 1 and best >= 2 or len(scored) == 1:
                f = dict(top[0])
                f["diagram"] = feature_mermaid(f)
                f.pop("flow", None)
                return {"query": query, "matched": True, "feature": f,
                        "others": [g["name"] for _, _, g in scored[1:8]],
                        "next": [f"get_feature_brief {json.dumps({'query': f['name']}, ensure_ascii=False)}"]
                                + [f"get_script {json.dumps({'view': 'dossier', 'query': p}, ensure_ascii=False)}" for p in (f.get("server") or f.get("client") or [])[:1]]}
            feats = [f for _, _, f in scored]
        out = [{k: f.get(k) for k in ("name", "confidence", "why", "scriptCount", "guis", "triggers", "uses", "usedBy", "actionCount")}
               | {"remotes": [r.get("path") for r in f.get("remotes", [])][:6], "action": (f.get("actions") or [None])[0]}
               for f in feats[:limit]]
        res = {"query": query, "matched": True, "featureCount": len(out), "totalFeatures": fmap.get("totalFeatures", len(feats)),
               "features": out, "sharedModules": (fmap.get("sharedModules") or [])[:8], "method": fmap.get("method")}
        if not q:
            res["hint"] = 'lookup {"section":"features","query":"<name>"} returns one system whole with its Mermaid diagram.'
        return res

    def find_remote_callers_deep(self, query: str, depth: int = 3) -> dict:
        """Trace multi-hop transitive callers backwards from a Remote/Bindable up to UI/Input/Loop entrypoints."""
        q = query.strip().lower()
        if not q:
            return {"query": query, "found": False, "chains": []}
        depth = max(1, min(int(depth), 4))
        clone_set = set((self.graph.get("dedup") or {}).get("canonicalMap") or {})
        flow_by_script = {f["script"]: f for f in self.flows}
        matched_protos = [p for p in self.protocol if q in p["logicalPath"].lower() or q in " ".join(p.get("commands", [])).lower()][:5]
        if not matched_protos:
            return {"query": query, "found": False, "chains": []}
        results = []
        for p in matched_protos:
            direct_sends = [s for s in p.get("sends", []) if s["script"] not in clone_set]
            direct_ids = sorted({s["script"] for s in direct_sends})
            # BFS backwards through requiredBy to find entry scripts and intermediate hops.
            visited = set(direct_ids)
            frontier = collections.deque([(sid, 0, [self.nodes.get(sid, {}).get("logicalPath", sid)]) for sid in direct_ids])
            paths = []
            while frontier and len(paths) < 40:
                cur, hop, chain = frontier.popleft()
                node = self.nodes.get(cur, {})
                fl = flow_by_script.get(cur)
                if hop > 0 or node.get("className") != "ModuleScript" or (fl and fl.get("triggers")):
                    paths.append({
                        "hops": hop,
                        "entryScript": node.get("logicalPath", cur),
                        "className": node.get("className"),
                        "triggers": (fl or {}).get("triggers", [])[:6],
                        "callChain": list(reversed(chain)),
                    })
                if hop >= depth:
                    continue
                an = self.scripts.get(cur, {})
                for caller_id in an.get("requiredBy", []):
                    if caller_id in clone_set or caller_id in visited:
                        continue
                    visited.add(caller_id)
                    cpath = self.nodes.get(caller_id, {}).get("logicalPath", caller_id)
                    # Annotate called symbols from caller -> cur if statically known.
                    syms = sorted({mc["symbol"] for mc in self.calls_by_source.get(caller_id, []) if mc["target"] == cur})
                    label = f"{cpath} [{', '.join(syms[:3])}]" if syms else cpath
                    frontier.append((caller_id, hop + 1, chain + [label]))
            paths.sort(key=lambda x: (0 if x["triggers"] else 1, x["hops"], x["entryScript"]))
            results.append({
                "remote": p["logicalPath"],
                "className": p["className"],
                "inferred": bool(p.get("inferred")),
                "commands": p.get("commands", [])[:12],
                "directSenders": [self.nodes.get(sid, {}).get("logicalPath", sid) for sid in direct_ids[:15]],
                "transitiveCallers": paths[:25],
            })
        return {"query": query, "found": True, "count": len(results), "chains": results}

    def inspect_data_table(self, script_query: str, key_filter: str = "", limit: int = 30) -> dict:
        """Extract structured top-level key/value entries from a pure-data/config ModuleScript."""
        matched = self._match_scripts(script_query, limit=5)
        if not matched:
            return {"query": script_query, "found": False, "error": "No matching script found"}
        node = matched[0]
        path = self._safe_readable_path(node.get("readableFile"))
        if path is None:
            return {"query": script_query, "found": False, "error": "Readable file unavailable"}
        lines = _source_lines(path.read_text(encoding="utf-8", errors="replace"))
        body = lines[self.header_lines:]
        kf = key_filter.strip().lower()
        lim = max(1, min(int(limit), 80))
        entries = []
        # Detect top-level key assignments inside the returned/main table (indent depth 1: 4 spaces or 1 tab).
        key_pat = re.compile(r'^(?:\t|    )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*(.+?)\s*,?\s*$')
        sub_pat = re.compile(r'^(?:\t\t|        )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*([^,{}\r\n]{1,60})')
        i = 0
        total_lines = len(body)
        while i < total_lines:
            m = key_pat.match(body[i])
            if m:
                kname = m.group(1) or m.group(2)
                rhs = m.group(3).rstrip(";,")
                start_ln = i + 1
                fields = {}
                if rhs.startswith("{") and not rhs.endswith("}"):
                    # Collect immediate scalar sub-fields up to 40 lines ahead.
                    j = i + 1
                    while j < min(total_lines, i + 45):
                        if re.match(r'^(?:\t|    )\}', body[j]):
                            break
                        sm = sub_pat.match(body[j])
                        if sm and len(fields) < 12:
                            sk = sm.group(1) or sm.group(2)
                            sv = sm.group(3).strip().rstrip(";,")
                            fields[sk] = sv
                        j += 1
                    i = j
                if not kf or kf in kname.lower() or any(kf in f"{fk}={fv}".lower() for fk, fv in fields.items()):
                    rec = {"key": kname, "line": start_ln}
                    if fields:
                        rec["fields"] = fields
                    else:
                        rec["value"] = rhs[:100]
                    entries.append(rec)
                    if len(entries) >= lim:
                        break
            i += 1
        # Older indexes could fill the 24 slots with copies before the owner.
        # Only inspect indexed schemas, never scan all nodes or match by name.
        schemas = {s["id"]: s for s in self._meta("dataSchemas", []) or []}
        owner = node.get("runtimeCloneOf") or node["id"]
        schema_rec = schemas.get(node["id"]) or schemas.get(owner)
        if not schema_rec and schemas:
            canonical = (self._meta("dedup", {}) or {}).get("canonicalMap") or {}
            schema_rec = next((record for sid, record in schemas.items() if canonical.get(sid) == owner), None)
        return {
            "found": True,
            "logicalPath": node["logicalPath"],
            "readableFile": node.get("readableFile"),
            "keyFilter": key_filter,
            "count": len(entries),
            "unionSchema": schema_rec.get("unionSchema") if schema_rec else None,
            "entries": entries,
            "otherMatches": [m["logicalPath"] for m in matched[1:]],
        }

    def get_state_bus(self, query: str = "", limit: int = 30) -> dict:
        """Query reactive Attribute & CollectionService Tag Writer -> Reader/Listener XREFs."""
        sbus = self._meta("stateBus", None) or {"attributes": [], "tags": []}
        q = query.strip().lower()
        lim = max(1, min(int(limit), 80))

        def _match(items):
            if not q:
                return items[:lim]
            keyed, by_script = [], []  # keys the query names come before keys that only a matching script touches
            for item in items:
                if q in item["key"].lower():
                    keyed.append(item)
                    continue
                if any(
                    q in x.get("logicalPath", "").lower()
                    for bucket in ("writers", "readers", "listeners")
                    for x in item.get(bucket, [])
                ):
                    by_script.append(item)
            return (keyed + by_script)[:lim]

        attrs = _match(sbus.get("attributes") or [])
        tags = _match(sbus.get("tags") or [])
        extra = {}
        for key, buckets in (("appState", ("stores", "dispatches")), ("playerData", ("profileStores", "replicaClasses", "writes", "listens"))):
            block = sbus.get(key)
            if block:  # Rodux/Reflex/Charm stores + dispatches; ProfileStore + Replica classes
                extra[key] = {b: [x for x in block.get(b) or [] if not q or q in json.dumps(x).lower()][:lim] for b in buckets}
        return {**extra,
            "query": query,
            "attributeTotal": len(sbus.get("attributes") or []),
            "tagTotal": len(sbus.get("tags") or []),
            "crossScriptAttributes": sum(1 for a in (sbus.get("attributes") or []) if a.get("crossScriptBus")),
            "crossScriptTags": sum(1 for t in (sbus.get("tags") or []) if t.get("crossScriptBus")),
            "attributes": attrs,
            "tags": tags,
        }

    def get_classes(self, query: str = "", limit: int = 30) -> dict:
        """Query OOP Metatable Class Catalog (constructors, methods, fields, inheritance, callers)."""
        classes = self._meta("classes", []) or []
        q = query.strip().lower()
        lim = max(1, min(int(limit), 80))
        matched = []
        for c in classes:
            if not q:
                matched.append(c)
                continue
            if (
                q in c.get("name", "").lower()
                or q in (c.get("typeName") or "").lower()
                or q in c.get("logicalPath", "").lower()
                or any(q in m.get("name", "").lower() for m in c.get("methods", []))
                or any(q in f.lower() for f in c.get("fields", []))
            ):
                matched.append(c)
        return {
            "query": query,
            "totalClasses": len(classes),
            "gameplayClasses": sum(1 for c in classes if not c.get("isLibrary")),
            "count": len(matched[:lim]),
            "classes": matched[:lim],
        }

    def _health_candidates(self, health):
        """Expand capped graph previews once per index, including legacy snapshots."""
        cached = getattr(self, "_health_candidates_cache", None)
        if cached is not None and cached[0] is health:
            return cached[1:]
        missing = health.get("missingOrFallback") or []
        low = health.get("lowReadabilityCritical") or []
        more_missing = health.get("missingOrFallbackCount", len(missing)) > len(missing)
        total_low = health.get("lowReadabilityCriticalCount")
        more_low = len(low) == 40 if total_low is None else total_low > len(low)
        if not (more_missing or more_low):
            return missing, low

        seen = {r["id"] for r in missing + low}
        clones = (self._meta("dedup", {}) or {}).get("canonicalMap") or {}
        ranks = {h["id"]: (i, h.get("inDegree", 0)) for i, h in enumerate(self._meta("hubs", []) or [], 1)}
        extra_missing, extra_low = [], []
        for sid, row in (health.get("perScript") or {}).items():
            if sid in seen or sid in clones:
                continue
            provenance = row.get("provenance")
            fallback = provenance in {"missing-source", "pass4-bytecode-disasm"}
            if fallback:
                if not more_missing:
                    continue
            elif not more_low or not self._critical_row(row):
                continue
            node = self._node_lookup(sid)
            if not node or node.get("runtimeCloneOf") is not None:
                continue
            rank, degree = ranks.get(sid, (None, 0))
            item = {"id": sid, "logicalPath": node["logicalPath"], "readableFile": node.get("readableFile"),
                    "provenance": provenance, "hubRank": rank, "inDegree": degree}
            if fallback:
                extra_missing.append({**item, "context": row.get("context")})
            else:
                extra_low.append({**item, "readabilityScore": row["readabilityScore"],
                                  "lineCount": row["lineCount"], "anonLocals": row.get("anonLocals", 0)})
        extra_missing.sort(key=lambda r: (-r["inDegree"], r["logicalPath"], r["id"]))
        extra_low.sort(key=lambda r: (-r["inDegree"], r["readabilityScore"], -r["anonLocals"], r["logicalPath"], r["id"]))
        self._health_candidates_cache = (health, missing + extra_missing, low + extra_low)
        return self._health_candidates_cache[1:]

    def get_decompile_health(self, query: str = "", limit: int = 30) -> dict:
        """Audit decompilation coverage, provenance, and critical low-readability / fallback scripts."""
        health = self._meta("decompileHealth", {}) or {}
        q = query.strip().lower()
        lim = max(1, min(int(limit), 80))
        missing, low = self._health_candidates(health)
        scope = {
            "missingOrFallbackIndexed": len(missing),
            "lowReadabilityCriticalIndexed": len(low),
            "lowReadabilityCriticalTotal": self._critical_total(health),
        }
        if q:
            missing = [x for x in missing if q in x.get("logicalPath", "").lower() or q in x.get("provenance", "").lower()]
            low = [x for x in low if q in x.get("logicalPath", "").lower() or q in x.get("provenance", "").lower()]
        return {
            **self._health_summary(),
            "filterScope": scope,
            "totalAnonLocals": health.get("totalAnonLocals", 0),
            "familyResolution": (self._meta("networkArchitecture", {}) or {}).get("familyResolution") or {},
            "missingOrFallback": missing[:lim],
            "lowReadabilityCritical": low[:lim],
        }

    def get_script_dossier(self, script_query: str) -> dict:
        """One-shot complete dossier for any script: provenance, deps, remotes, state bus, classes, outline."""
        matched = self._match_scripts(script_query, limit=5)
        if not matched:
            return {"query": script_query, "found": False, "error": "No matching script found"}
        node = matched[0]
        sid = node["id"]
        an = self.scripts.get(sid, {})
        health_map = (self.graph.get("decompileHealth") or {}).get("perScript") or {}
        hinfo = health_map.get(sid) or {}

        requires = [
            {"logicalPath": self.nodes.get(e["target"], {}).get("logicalPath", e["target"]), "line": e["line"]}
            for e in an.get("requires", [])
        ]
        required_by = [
            self.nodes.get(cid, {}).get("logicalPath", cid)
            for cid in an.get("requiredBy", [])[:25]
        ]
        remotes_sent = []
        remotes_listened = []
        for e in an.get("remotes", []):
            rec = {
                "remote": self.nodes.get(e["target"], {}).get("logicalPath", e["target"]),
                "api": e.get("api"),
                "direction": e.get("direction"),
                "line": e.get("line"),
            }
            if e.get("mode") == "send":
                remotes_sent.append(rec)
            elif e.get("mode") in {"listen", "handler"}:
                remotes_listened.append(rec)

        # Gather state bus touches for this script
        sbus = self.graph.get("stateBus") or {"attributes": [], "tags": []}
        attrs_touched = []
        for item in sbus.get("attributes") or []:
            for role in ("writers", "readers", "listeners"):
                for hit in item.get(role, []):
                    if hit.get("script") == sid:
                        attrs_touched.append({"key": item["key"], "role": role[:-1], "api": hit.get("api"), "line": hit.get("line")})
        tags_touched = []
        for item in sbus.get("tags") or []:
            for role in ("writers", "readers", "listeners"):
                for hit in item.get(role, []):
                    if hit.get("script") == sid:
                        tags_touched.append({"key": item["key"], "role": role[:-1], "api": hit.get("api"), "line": hit.get("line")})

        defined_classes = [c for c in (self.graph.get("classes") or []) if c.get("script") == sid]

        # Extract compact function outline from readable file
        fn_outline = []
        path = self._safe_readable_path(node.get("readableFile"))
        if path is not None:
            body = _source_lines(path.read_text(encoding="utf-8", errors="replace"))[self.header_lines:]
            fn_re = re.compile(r"^\s*(?:local\s+)?function\s+([A-Za-z_][A-Za-z0-9_.:]*)\s*\(([^)\r\n]{0,100})\)")
            for idx, line in enumerate(body, 1):
                m = fn_re.match(line)
                if m and len(fn_outline) < 50:
                    fn_outline.append({"name": m.group(1), "params": m.group(2).strip(), "line": idx})

        pitfall_rec = next((p for p in (self.graph.get("pitfalls") or []) if p.get("id") == sid), None)
        return {
            "found": True,
            "id": sid,
            "logicalPath": node["logicalPath"],
            "className": node.get("className"),
            "readableFile": node.get("readableFile"),
            **{key: node[key] for key in ("runtimeClones", "runtimeCloneOf") if key in node},
            "context": hinfo.get("context"),
            "executionContext": an.get("executionContext"),
            "isLibrary": hinfo.get("isLibrary"),
            "library": an.get("library"),
            "health": {
                "provenance": hinfo.get("provenance"),
                "readabilityScore": hinfo.get("readabilityScore"),
                "lineCount": hinfo.get("lineCount"),
                "anonLocals": hinfo.get("anonLocals"),
            },
            "pitfalls": pitfall_rec,
            "exportsStatus": an.get("exportsStatus"),
            "exports": an.get("exports", [])[:40],
            "requires": requires[:30],
            "requiredByCount": len(an.get("requiredBy", [])),
            "requiredBy": required_by,
            "remotesSent": remotes_sent[:30],
            "remotesListened": remotes_listened[:30],
            "attributes": attrs_touched[:30],
            "tags": tags_touched[:30],
            "classes": defined_classes,
            **{k: an[k] for k in ("codeUi", "appState", "playerData") if an.get(k)},  # UI in code, stores, player data sync
            "functionOutline": fn_outline,
            "otherMatches": [m["logicalPath"] for m in matched[1:]],
        }

    def _typed_graph(self) -> TypedGraph:
        tg = getattr(self, "_cached_typed_graph", None)
        if tg is None:
            tg = TypedGraph(self.graph)
            self._cached_typed_graph = tg
        return tg

    def render_subgraph(
        self,
        query: str,
        depth: int = 2,
        fmt: str = "compact",
        max_nodes: int = 24,
        include_libraries: bool = False,
    ) -> dict:
        return self._typed_graph().render_subgraph(query, depth, fmt, max_nodes, include_libraries)

    def find_shortest_path(
        self,
        src_query: str,
        dst_query: str,
        max_hops: int = 6,
        undirected: bool = False,
    ) -> dict:
        return self._typed_graph().find_shortest_path(src_query, dst_query, max_hops, undirected)

    def analyze_impact(
        self,
        query: str,
        depth: int = 3,
        direction: str = "both",
        include_libraries: bool = False,
    ) -> dict:
        return self._typed_graph().analyze_impact(query, depth, direction, include_libraries)

    def get_areas(self, query: str = "", limit: int = 40) -> dict:
        """Coverage map: one row per area (network, UI, state, player data, ECS...) with its depth, what this game has
        there, the _ref pages and the MCP call, plus the detected library copies (name, version, category, root)."""
        areas = self._meta("areas", None)
        libraries = self._meta("libraries", []) or []
        if areas is None:
            return {"query": query, "areas": [], "libraries": [],
                    "hint": "This workspace predates the area map; rebuild it with --reindex to get _ref/README.md and this section."}
        q = query.strip().lower()
        lim = max(1, min(int(limit), 100))
        matched = [a for a in areas if a.get("id", "").lower() == q] or [
            a for a in areas if not q or q in a.get("id", "").lower() or q in a.get("title", "").lower()
            or any(q in name.lower() for name in a.get("libraries", []))]
        categories = {c for a in matched for c in a.get("categories", [])}
        libs = [lib for lib in libraries if not q or lib.get("category") in categories
                or q in (lib.get("name", "") + " " + (lib.get("package") or "")).lower()]
        return {
            "query": query,
            "areaTotal": len(areas),
            "areas": matched,
            "libraryTotal": len(libraries),
            "libraries": libs[:lim],
            "note": "depth=analyzer: a dedicated pass reads the game's own use (found = items). depth=library-only: only which library, "
                    "version and folder are known; scripts under a library root are vendor code and can be skipped.",
        }

    def get_ui_map(self, query: str = "", limit: int = 30) -> dict:
        """Query ScreenGui -> Button -> Script -> Remote hierarchy."""
        ui_map = self._meta("uiMap", []) or []
        q = query.strip().lower()
        lim = max(1, min(int(limit), 80))
        matched = []
        for g in ui_map:
            if not q:
                matched.append(g)
                continue
            if (
                q in g.get("screenGui", "").lower()
                or any(q in r.lower() for r in g.get("remotesSent", []))
                or any(q in b.lower() for b in g.get("staticButtons", []))
                or any(q in (b.get("name", "") + " " + b.get("text", "")).lower() for b in g.get("liveButtons", []))
                or any(q in sc.get("logicalPath", "").lower() for sc in g.get("scripts", []))
            ):
                matched.append(g)
        return {
            "query": query,
            "screenGuiTotal": len(ui_map),
            "count": len(matched[:lim]),
            "screenGuis": matched[:lim],
        }

    def get_interaction_surface(self, domain: str = "", query: str = "", limit: int = 30) -> dict:
        """Query the AI Action & Control Surface (C->S entrypoints by domain + pitfalls, keybinds, loops, physics mutators)."""
        surf = self._meta("interactionSurface", {}) or {}
        dom_q = domain.strip().lower()
        q = query.strip().lower()
        lim = max(1, min(int(limit), 80))

        eps = surf.get("entrypoints") or []
        if dom_q and dom_q != "all":
            eps = [e for e in eps if dom_q in e.get("domain", "").lower()]
        if q:
            eps = [
                e for e in eps
                if q in e.get("name", "").lower()
                or q in e.get("logicalPath", "").lower()
                or q in e.get("callExpr", "").lower()
                or any(q in c.lower() for c in e.get("commands", []))
                or any(q in pf.lower() for pf in e.get("pitfalls", []))
            ]

        kbs = surf.get("keybinds") or []
        loops = surf.get("loops") or []
        phys = surf.get("physicsMutators") or []
        if q:
            kbs = [k for k in kbs if q in k.get("key", "").lower() or any(q in h.get("logicalPath", "").lower() for h in k.get("handlers", []))]
            loops = [l for l in loops if q in l.get("kind", "").lower() or q in l.get("logicalPath", "").lower() or any(q in p.lower() for p in l.get("physicsWrites", []))]
            phys = [p for p in phys if q in p.get("property", "").lower() or any(q in w.get("logicalPath", "").lower() for w in p.get("writes", []))]

        return {
            "domain": domain,
            "query": query,
            "entrypointTotal": surf.get("entrypointCount", len(eps)),
            "domains": surf.get("domains") or {},
            "entrypoints": eps[:lim],
            "keybinds": kbs[:lim],
            "loops": loops[:lim],
            "physicsMutators": phys[:lim],
        }

    def _logical(self, ident: str) -> str:
        if not self._full_loaded and self._db is not None:
            row = self._db.execute("SELECT logical_path FROM scripts WHERE id = ?", (ident,)).fetchone()
            return row[0] if row else ident
        return (self.nodes.get(ident) or {}).get("logicalPath", ident)

    def get_packet_protocol(self, query: str = "", direction: str = "", limit: int = 30) -> dict:
        """Family #6 binary packets: PacketID -> Event -> Direction -> field schema (from `_ref/PACKETS.md` data)."""
        packets = self._meta("packets", []) or []
        q = query.strip().lower()
        d = direction.strip().upper().replace("->", "->")
        lim = max(1, min(int(limit), 80))
        if q:
            packets = [p for p in packets if q in p.get("name", "").lower() or q in str(p.get("namespace") or "").lower() or str(p.get("id")) == q]
        if d in {"C->S", "S->C", "BOTH", "UNKNOWN"}:
            want = d if d in {"C->S", "S->C"} else d.lower()
            packets = [p for p in packets if p.get("direction") == want]
        rows = []
        for p in packets[:lim]:
            rows.append({
                "id": p.get("id"), "name": p.get("name"), "namespace": p.get("namespace"), "framework": p.get("framework"),
                "direction": p.get("direction"), "fields": p.get("fields"), "reliability": p.get("reliability"),
                "idSource": p.get("idSource"), "scripts": [self._logical(s) for s in p.get("scripts", [])],
            })
        return {"total": len(packets), "returned": len(rows), "note": self._meta("packetNote", ""), "packets": rows}

    def get_keybinds(self, query: str = "", limit: int = 40) -> dict:
        table = self._meta("keybinds", {}) or {}
        rows = table.get("rows", [])
        q = query.strip().lower()
        if q:
            rows = [r for r in rows if q in json.dumps(r, ensure_ascii=False).lower()]
        selected = rows[:max(1, min(int(limit), 100))]
        return {"query": query, "total": len(rows), "returned": len(selected),
                "rows": selected, "deviceOnlyCount": table.get("deviceOnlyCount", 0)}

    def get_prompts(self, query: str = "", limit: int = 40) -> dict:
        table = self._meta("prompts", {}) or {}
        rows = table.get("rows", [])
        q = query.strip().lower()
        if q:
            rows = [r for r in rows if q in json.dumps(r, ensure_ascii=False).lower()]
        selected = rows[:max(1, min(int(limit), 100))]
        return {"query": query, "total": len(rows), "returned": len(selected), "rows": selected,
                "kindCounts": table.get("kindCounts", {}), "instanceCount": table.get("instanceCount", 0)}

    def get_item_matrix(self, query: str = "", limit: int = 40) -> dict:
        """Per-item/weapon config matrices discovered by shared field schema across sibling or `*/<Config>` ModuleScripts."""
        matrix = self._meta("itemMatrix", {}) or {}
        groups = matrix.get("groups") or []
        q = query.strip().lower()
        lim = max(1, min(int(limit), 100))
        if not q:
            rows = [
                {"group": g["root"], "layout": g["layout"], "name": it["name"], "logicalPath": it["logicalPath"],
                 "readableFile": it.get("readableFile"), "values": it.get("values") or {}}
                for g in groups for it in (g.get("items") or [])
            ]
            selected = rows[:lim]
            return {
                "query": query,
                "groupCount": len(groups),
                "total": len(rows),
                "returned": len(selected),
                "groups": [{"root": g["root"], "layout": g["layout"], "itemCount": g["itemCount"], "columns": g["columns"]} for g in groups],
                "items": selected,
            }
        # Rank named item matches (exact, then prefix/substring on item name) ahead of root/field/value matches.
        ranked = []
        matched_groups = set()
        for g in groups:
            g_hay = f"{g['root']} {g['layout']} {' '.join(g.get('columns') or [])}".lower()
            for it in g.get("items") or []:
                nm = it["name"].lower()
                if nm == q:
                    rank = 0
                elif nm.startswith(q):
                    rank = 1
                elif q in nm:
                    rank = 2
                elif q in g_hay or q in json.dumps(it.get("values") or {}, ensure_ascii=False).lower():
                    rank = 3
                else:
                    continue
                matched_groups.add((g["root"], g["layout"]))
                ranked.append((rank, it["name"].lower(), g["root"], {
                    "group": g["root"], "layout": g["layout"], "name": it["name"], "logicalPath": it["logicalPath"],
                    "readableFile": it.get("readableFile"), "values": it.get("values") or {},
                }))
        ranked.sort(key=lambda t: (t[0], t[1], t[2]))
        rows = [t[3] for t in ranked]
        selected = rows[:lim]
        return {
            "query": query,
            "groupCount": len(matched_groups),
            "total": len(rows),
            "returned": len(selected),
            "groups": [
                {"root": g["root"], "layout": g["layout"], "itemCount": g["itemCount"], "columns": g["columns"]}
                for g in groups if (g["root"], g["layout"]) in matched_groups
            ],
            "items": selected,
        }

    def get_animation_hooks(self, query: str = "", limit: int = 40) -> dict:
        """Animation marker/keyframe hooks: script, line, marker name, animation, first remote or call in the handler."""
        hooks = self._meta("animationHooks", []) or []
        q = query.strip().lower()
        if q:
            hooks = [h for h in hooks if q in " ".join(str(h.get(k, "")) for k in ("path", "marker", "animation", "calls")).lower()]
        lim = max(1, min(int(limit), 100))
        rows = [{k: h.get(k) for k in ("path", "line", "marker", "animation", "calls")} for h in hooks[:lim]]
        return {"query": query, "total": len(hooks), "returned": len(rows), "hooks": rows}

    def get_anti_cheat_map(self, category: str = "", side: str = "", query: str = "", limit: int = 40) -> dict:
        """Client/server integrity checks (Kick, property watchers, Heartbeat watchdogs, hook traps, nonces)."""
        table = self._meta("antiCheat", {}) or {}
        findings = table.get("findings") or []
        cat, sd, q = category.strip().lower(), side.strip().lower(), query.strip().lower()
        lim = max(1, min(int(limit), 120))
        if cat:
            findings = [f for f in findings if f.get("category") == cat]
        if sd:
            findings = [f for f in findings if f.get("side") == sd]
        if q:
            findings = [f for f in findings if q in f.get("evidence", "").lower() or q in self._logical(f.get("script", "")).lower()]
        rows = [
            {"category": f["category"], "side": f["side"], "script": self._logical(f["script"]), "line": f["line"], "evidence": f["evidence"]}
            for f in findings[:lim]
        ]
        return {
            "summary": table.get("summary") or {}, "total": len(findings), "returned": len(rows), "findings": rows,
            "serverValidators": [self._logical(s) for s in (table.get("serverValidators") or [])[:20]],
            "sharedValidators": [self._logical(s) for s in (table.get("sharedValidators") or [])[:20]],
            "excluded": table.get("excluded") or {},
            "executionDomains": self._meta("executionDomains", {}) or {},
            "caveat": "Client-side checks are advisory; authority is server-side validation.",
        }

    def get_update_diff(self, old_workspace: str = "", as_markdown: bool = False) -> dict:
        """Compute semantic game update diff against an older converted workspace."""
        if not old_workspace.strip():
            # Fallback to current workspace's built-in CHANGES snapshot summary (query.sqlite, no graph.json load)
            changes = self._meta("changes", []) or []
            out = {
                "mode": "embedded-changes",
                "comparisonProvided": bool(self._meta("comparisonProvided", False)),
                "changeCount": len(changes),
                "changes": changes[:60],
            }
            for key in ("comparisonSource", "comparisonSkipped"):
                if self._meta(key, None) is not None:
                    out[key] = self._meta(key)
            return out
        diff = semantic_diff_workspaces(old_workspace, self.workspace)
        if as_markdown:
            diff["markdown"] = format_diff_markdown(diff)
        return diff

    # ------------------------------------------------------------------
    # Wave 1: one-shot feature brief + live runtime snapshot (sqlite-backed, no full graph load)
    # ------------------------------------------------------------------
    @staticmethod
    def _json_size(obj) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    @staticmethod
    def _cap_strings(obj, limit: int) -> bool:
        """Truncate every string longer than `limit` in place (dict/list values). Returns True if anything changed.

        A string already cut to `limit` + "…" counts as done, so a budget loop calling this again cannot spin forever."""
        changed = False
        if isinstance(obj, dict):
            for k in list(obj):
                v = obj[k]
                if isinstance(v, str):
                    if len(v) > limit + 1:
                        obj[k] = v[:limit] + "…"
                        changed = True
                elif isinstance(v, (dict, list)):
                    changed |= GameRefIndex._cap_strings(v, limit)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                if isinstance(v, str):
                    if len(v) > limit + 1:
                        obj[i] = v[:limit] + "…"
                        changed = True
                elif isinstance(v, (dict, list)):
                    changed |= GameRefIndex._cap_strings(v, limit)
        return changed

    def _read_lines_light(self, script_id: str, start: int, end: int) -> dict | None:
        """Slice original source lines without forcing graph.json (uses the sqlite script row)."""
        matched = self._match_scripts(script_id, limit=1)
        if not matched:
            return None
        node = matched[0]
        path = self._safe_readable_path(node.get("readableFile"))
        if path is None:
            return None
        offsets = self._line_offsets(path)
        if offsets is None:
            body = _source_lines(path.read_text(encoding="utf-8", errors="replace"))[self.header_lines:]
            total = len(body)
            s = max(1, int(start))
            e = min(total, max(s, min(int(end), s + MAX_SLICE_LINES - 1)))
            if total == 0 or s > total:
                return None
            text = "\n".join(f"{ln:5d}: {body[ln - 1][:200]}" for ln in range(s, e + 1))
            return {"script": node["logicalPath"], "startLine": s, "endLine": e, "text": text}
        offs, nlines, eof = offsets  # raw line k starts at offs[k] + k (offs = cumulative line lengths)
        total = max(0, nlines - self.header_lines)
        s = max(1, int(start))
        e = min(total, max(s, min(int(end), s + MAX_SLICE_LINES - 1)))
        if total == 0 or s > total:
            return None
        lo = offs[self.header_lines + s - 1] + self.header_lines + s - 1
        k = self.header_lines + e
        hi = eof if k >= nlines else offs[k] + k
        with open(path, "rb") as fh:
            fh.seek(lo)
            chunk = fh.read(hi - lo).decode("utf-8", errors="replace").replace("\r\n", "\n")
        rows = chunk.split("\n")
        if rows and rows[-1] == "":
            rows.pop()
        text = "\n".join(f"{ln:5d}: {rows[ln - s][:200]}" for ln in range(s, e + 1))
        return {"script": node["logicalPath"], "startLine": s, "endLine": e, "text": text}

    def _line_offsets(self, path: Path):
        """Cache line starts for LF/CRLF files. Bare CR uses universal newline decoding."""
        cache = self.__dict__.setdefault("_line_offset_cache", collections.OrderedDict())
        try:
            st = path.stat()
            key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        data = path.read_bytes()
        offsets = None
        if data.count(b"\r") == data.count(b"\r\n"):
            parts = data.split(b"\n")
            if parts and parts[-1] == b"":
                parts.pop()
            offsets = (array("Q", accumulate(map(len, parts), initial=0)), len(parts), len(data))
        del data
        cache[key] = offsets
        while len(cache) > 4:
            cache.popitem(last=False)
        return offsets

    @staticmethod
    def _flatten_live_flows(raw) -> list:
        if isinstance(raw, dict):
            for key in ("items", "flows", "verifiedLiveFlows"):
                if isinstance(raw.get(key), list):
                    return raw[key]
            for val in raw.values():
                if isinstance(val, list):
                    return val
            return []
        return raw if isinstance(raw, list) else []

    def _protocol_pre(self) -> list:
        """Per-index lazy precompute: (entry, lower logicalPath, lower commands, unique lower send/listener script paths)."""
        pre = self.__dict__.get("_protocol_pre_cache")
        if pre is None:
            logical: dict[str, str] = {}
            pre = []
            for p in self._overlay_apply(self._meta("protocol", []) or []):
                scripts: set[str] = set()
                for s in list(p.get("sends") or []) + list(p.get("listeners") or []):
                    sid = s.get("script", "")
                    if sid not in logical:
                        logical[sid] = self._logical(sid).lower()
                    scripts.add(logical[sid])
                pre.append((p, str(p.get("logicalPath", "")).lower(),
                            tuple(str(c).lower() for c in p.get("commands") or []), "\n".join(scripts)))
            self._protocol_pre_cache = pre
        return pre

    def get_feature_brief(self, query: str, budget_bytes: int = 8000) -> dict:
        """One-shot synthesis for 'how does feature X work': remotes, packets, flows, state keys, anti-cheat, runtime, source slices."""
        q = str(query or "").strip().lower()
        if not q:
            raise QueryError("get_feature_brief requires a non-empty query")
        budget = max(2000, min(int(budget_bytes), 16000))
        logical_cache: dict[str, str] = {}

        def lg(sid: str) -> str:
            if sid not in logical_cache:
                logical_cache[sid] = self._logical(sid)
            return logical_cache[sid]

        def site(s: dict) -> dict:
            return {"script": lg(s.get("script", "")), "line": int(s.get("line") or 0), "api": str(s.get("api") or "")}

        def top_sites(items) -> list:
            keyed = ((lg(s.get("script", "")), int(s.get("line") or 0), str(s.get("api") or "")) for s in items)
            return [{"script": k[0], "line": k[1], "api": k[2]} for k in heapq.nsmallest(8, keyed)]

        script_ids: set[str] = set()
        sites_server: list[tuple[str, int]] = []
        sites_send: list[tuple[str, int]] = []

        # remotes
        remotes = []
        for p, path_l, cmds_l, scripts_l in self._protocol_pre():
            if not (q in path_l or any(q in c for c in cmds_l) or (q in scripts_l if "\n" not in q else any(q in c for c in scripts_l.split("\n")))):
                continue
            sends = p.get("sends") or []
            listeners = p.get("listeners") or []
            sends_s = top_sites(sends)
            lis_s = top_sites(listeners)
            remotes.append({
                "logicalPath": p.get("logicalPath"),
                "className": p.get("className"),
                "commands": sorted(str(c) for c in p.get("commands") or [])[:12],
                "inferred": bool(p.get("inferred")),
                "observedSamples": len(p.get("observedSamples") or []),
                "sends": sends_s[:8],
                "listeners": lis_s[:8],
            })
            for s in sends:
                script_ids.add(s.get("script", ""))
                sites_send.append((s.get("script", ""), int(s.get("line") or 0)))
            for s in listeners:
                script_ids.add(s.get("script", ""))
                (sites_server if str(s.get("api", "")).startswith("OnServer") else sites_send).append((s.get("script", ""), int(s.get("line") or 0)))
        remotes.sort(key=lambda r: (str(r["logicalPath"]), str(r["className"])))

        # packets
        packets = []
        for p in self._meta("packets", []) or []:
            pscripts = [lg(s) for s in p.get("scripts") or []]
            if q in str(p.get("name", "")).lower() or q in str(p.get("namespace") or "").lower() or any(q in s.lower() for s in pscripts):
                packets.append({k: p.get(k) for k in ("id", "name", "namespace", "framework", "direction", "fields", "reliability")})
                script_ids.update(p.get("scripts") or [])
        packets.sort(key=lambda p: (str(p.get("namespace") or ""), str(p.get("name")), str(p.get("id"))))

        # verified live flows (list of strings, list of dicts, or dict wrapping a list)
        live_flows = []
        for item in self._flatten_live_flows(self._meta("verifiedLiveFlows", None)):
            text = json.dumps(item, ensure_ascii=False, sort_keys=True)
            if q in text.lower():
                rec = item if isinstance(item, dict) else {"path": item}
                live_flows.append({k: rec[k] for k in ("triggerKind", "trigger", "scriptPath", "funcName", "line", "remotes", "hasSendApi", "path") if k in rec})
        live_flows.sort(key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))

        # static flows
        flows = []
        for fl in self._meta("flows", []) or []:
            if q in json.dumps(fl, ensure_ascii=False).lower():
                flows.append({
                    "logicalPath": fl.get("logicalPath"),
                    **{k: sorted(str(x) for x in (fl.get(k) or []))[:8] for k in ("triggers", "remotesSent", "remotesListened", "gameplaySignals", "attributes")},
                })
                if fl.get("script"):
                    script_ids.add(fl["script"])
        flows.sort(key=lambda f: str(f["logicalPath"]))
        flows = flows[:8]

        # state bus
        sb = self.get_state_bus(query, 10)

        def sb_items(items):
            out = []
            for it in sorted(items, key=lambda i: str(i.get("key"))):
                rec = {"key": it.get("key"), "crossScriptBus": bool(it.get("crossScriptBus"))}
                for bucket in ("writers", "readers", "listeners"):
                    rec[bucket] = sorted({x.get("logicalPath", "") for x in it.get(bucket, []) if isinstance(x, dict)})[:6]
                out.append(rec)
            return out[:6]

        state_bus = {"attributes": sb_items(sb.get("attributes") or []), "tags": sb_items(sb.get("tags") or [])}

        # runtime snapshots
        snap = self.get_runtime_snapshot(q, "modules", 6)
        runtime = list(snap.get("modules") or []) if snap.get("available") else []

        # scripts
        script_paths = {lg(s) for s in script_ids if s}
        for m in self._match_scripts(q, 8):
            script_paths.add(m["logicalPath"])
            script_ids.add(m["id"])
        for sbk in ("attributes", "tags"):
            for it in state_bus[sbk]:
                for bucket in ("writers", "readers", "listeners"):
                    script_paths.update(x for x in it[bucket] if x)

        # anti-cheat
        anti = []
        for f in (self._meta("antiCheat", {}) or {}).get("findings") or []:
            sp = lg(f.get("script", ""))
            ev = str(f.get("evidence", ""))
            direct = q in sp.lower() or q in ev.lower()
            if direct or f.get("script") in script_ids or sp in script_paths:
                rank = 0 if direct else 1
                anti.append((rank, {"category": f.get("category"), "side": f.get("side"), "script": sp, "line": f.get("line"), "evidence": ev}))
        anti.sort(key=lambda a: (a[0], str(a[1]["script"]), int(a[1]["line"] or 0), str(a[1]["category"])))
        anti_total = len(anti)
        anti = [row for _, row in anti[:12]]

        # pitfalls
        pit = []
        pf = self._meta("pitfalls", None)
        if isinstance(pf, list):
            for item in pf:
                if q in json.dumps(item, ensure_ascii=False).lower():
                    pit.append(item)
        pit.sort(key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
        pit = pit[:5]

        # named systems and player action chains (button/key -> client send -> remote -> server handler)
        feats = [f for sc, _, f in sorted(((self._feature_score(f, q), i, f) for i, f in enumerate(self._features_map().get("features") or [])),
                                          key=lambda t: (-t[0], t[1])) if sc]
        features = [{"name": f["name"], "confidence": f.get("confidence"), "triggers": (f.get("triggers") or [])[:4],
                     "client": (f.get("client") or [])[:3], "server": (f.get("server") or [])[:3], "uses": (f.get("uses") or [])[:4]}
                    for f in feats[:4]]
        actions = []
        for a in (self._meta("actionMap", {}) or {}).get("actions") or []:
            trig = a.get("trigger") or {}
            hay = [a.get("remote", ""), trig.get("name") or "", trig.get("gui") or "", " ".join(trig.get("keys") or []),
                   (a.get("send") or {}).get("logicalPath", ""), *(h.get("logicalPath", "") for h in a.get("handlers") or [])]
            if any(q in str(h).lower() for h in hay):
                actions.append(action_line(a))
                if len(actions) >= 8:
                    break
        actions.sort()

        # item/weapon config matrix rows
        items_hit = (self.get_item_matrix(q, 6).get("items") or []) if q else []
        for it in items_hit:
            if it.get("logicalPath"):
                script_paths.add(it["logicalPath"])

        # source slices: server-side listeners first, then sends
        slices = []
        seen_sites = set()
        for sid, line in sorted(set(sites_server)) + sorted(set(sites_send)):
            if len(slices) >= 4:
                break
            if not sid or line <= 0 or (sid, line) in seen_sites:
                continue
            seen_sites.add((sid, line))
            try:
                sl = self._read_lines_light(sid, line - 3, line + 5)
            except (QueryError, OSError):
                sl = None
            if sl:
                slices.append(sl)

        coverage = {
            "remotes": len(remotes), "packets": len(packets), "verifiedLiveFlows": len(live_flows), "flows": len(flows),
            "stateBusAttributes": len(state_bus["attributes"]), "stateBusTags": len(state_bus["tags"]),
            "antiCheat": anti_total, "runtimeSnapshots": len(runtime), "scripts": len(script_paths),
            "sourceSlices": len(slices), "pitfalls": len(pit), "features": len(features), "actions": len(actions),
            "items": len(items_hit), "truncated": False,
        }
        if not any(coverage[k] for k in coverage if k != "truncated"):
            return {
                "query": query, "matched": False,
                "hint": "No system, action, remote, packet, flow, state key or script matched; try lookup {\"section\":\"features\"} (all systems), search {\"mode\":\"text\",\"query\":\"<regex>\"} or get_game_brain {}",
            }
        scripts = sorted(script_paths)[:20]
        nxt = []
        if remotes:
            nxt.append(f"get_protocol {json.dumps({'kind': 'remote', 'query': remotes[0]['logicalPath']}, ensure_ascii=False)}")
        if packets:
            nxt.append(f"get_protocol {json.dumps({'kind': 'packet', 'query': str(packets[0]['name'])}, ensure_ascii=False)}")
        if scripts:
            nxt.append(f"get_script {json.dumps({'view': 'dossier', 'query': scripts[0]}, ensure_ascii=False)}")
        if not nxt:
            nxt.append(f"search {json.dumps({'mode': 'text', 'query': str(query)}, ensure_ascii=False)}")
        result = {
            "query": query, "matched": True, "features": features, "actions": actions, "remotes": remotes, "packets": packets, "verifiedLiveFlows": live_flows,
            "flows": flows, "stateBus": state_bus, "antiCheat": anti, "runtimeSnapshots": runtime, "scripts": scripts,
            "sourceSlices": slices, "pitfalls": pit,
            **({"items": items_hit} if items_hit else {}),
            "coverage": coverage, "next": nxt[:3],
        }

        def lists():
            base_lists = [
                (result, "flows"), (result, "antiCheat"), (state_bus, "attributes"), (state_bus, "tags"), (result, "runtimeSnapshots"),
                (result, "verifiedLiveFlows"), (result, "packets"), (result, "remotes"), (result, "scripts"), (result, "actions"), (result, "features"),
            ]
            if "items" in result:
                base_lists.insert(5, (result, "items"))
            return base_lists

        def mark():
            coverage["truncated"] = True

        while self._json_size(result) > budget:
            mark()
            cands = [(len(c[k]), i, c, k) for i, (c, k) in enumerate(lists()) if len(c[k]) > 1]
            if cands:
                _, _, c, k = max(cands, key=lambda t: (t[0], -t[1]))
                c[k] = c[k][: max(1, (len(c[k]) + 1) // 2)]
                continue
            if self._cap_strings(result, 300):
                continue
            if result["sourceSlices"]:
                result["sourceSlices"].pop()
                continue
            if self._cap_strings(result, 80):
                continue
            nonempty = [(c, k) for c, k in lists() + [(result, "pitfalls")] if c[k]]
            if not nonempty:
                break
            c, k = nonempty[0] if len(nonempty) == 1 else min(nonempty, key=lambda ck: len(json.dumps(ck[0][ck[1]], ensure_ascii=False)))
            c[k] = []
        return result

    def get_runtime_snapshot(self, query: str = "", kind: str = "all", limit: int = 20) -> dict:
        """Read-only view of the live `gameContext` captured by the in-game exporter."""
        ctx = (self._meta("mechanics", {}) or {}).get("gameContext")
        if not isinstance(ctx, dict):
            return {"available": False, "note": "No live gameContext in this export; re-export with the latest Potassium Decompiler.luau"}
        kind = str(kind or "all").strip().lower()
        kinds = ("modules", "config", "attributes", "connections", "scripts")
        if kind != "all" and kind not in kinds:
            raise QueryError(f"Unknown kind: {kind}; expected modules|config|attributes|connections|scripts|all")
        q = str(query or "").strip().lower()
        lim = max(1, min(int(limit), 80))
        want = kinds if kind == "all" else (kind,)

        def txt(x) -> str:
            return json.dumps(x, ensure_ascii=False, sort_keys=True)

        def lst(key) -> list:
            v = ctx.get(key)
            return v if isinstance(v, list) else []

        def cap_val(v):
            if isinstance(v, str):
                return v if len(v) <= 120 else v[:120] + "…"
            if isinstance(v, (dict, list)):
                t = txt(v)
                return v if len(t) <= 120 else t[:120] + "…"
            return v

        out: dict = {"available": True, "query": query, "kind": kind, "totals": {}}
        if "modules" in want:
            snaps = [r for r in lst("moduleSnapshots") if isinstance(r, dict)]
            out["totals"]["modules"] = len(snaps)
            rows = []
            for r in snaps:
                val = r.get("value") if isinstance(r.get("value"), dict) else {}
                path = str(r.get("path", ""))
                if q and q not in path.lower() and not any(q in str(k).lower() for k in val):
                    continue
                keys = sorted(val, key=str)
                rows.append({"path": path, "keys": len(val), "value": {str(k): cap_val(val[k]) for k in keys[:40]}})
            rows.sort(key=lambda r: r["path"])
            out["modules"] = rows[:lim]
        if "config" in want:
            vals = lst("configValues")
            out["totals"]["config"] = len(vals)
            rows = [v for v in vals if not q or q in txt(v).lower()]
            rows.sort(key=txt)
            out["config"] = rows[:lim]
        if "attributes" in want:
            owners = (
                ("character", "characterAttributes"), ("localPlayer", "playerAttributes"), ("players", "playersAttributes"),
                ("replicatedStorage", "replicatedStorageAttributes"), ("workspace", "workspaceAttributes"),
            )
            total = 0
            attrs: dict = {}
            for owner, key in owners:
                amap = ctx.get(key)
                if not isinstance(amap, dict):
                    continue
                total += len(amap)
                picked = {str(k): amap[k] for k in sorted(amap, key=str) if not q or q in str(k).lower()}
                if picked:
                    attrs[owner] = dict(list(picked.items())[:lim])
            out["totals"]["attributes"] = total
            out["attributes"] = attrs
        if "connections" in want:
            conns = lst("runtimeConnections")
            binds = lst("runtimeRemoteBindings")
            out["totals"]["connections"] = len(conns) + len(binds)
            rows = []
            for label, items in (("connection", conns), ("binding", binds)):
                for it in items:
                    if not q or q in txt(it).lower():
                        rows.append({"kind": label, **it} if isinstance(it, dict) else {"kind": label, "value": it})
            rows.sort(key=txt)
            out["connections"] = rows[:lim]
        if "scripts" in want:
            mods, runs = lst("loadedModules"), lst("runningScripts")
            out["totals"]["scripts"] = len(mods) + len(runs)
            out["scripts"] = {
                "loadedModules": sorted((m for m in mods if not q or q in txt(m).lower()), key=txt)[:lim],
                "runningScripts": sorted((m for m in runs if not q or q in txt(m).lower()), key=txt)[:lim],
            }

        def containers():
            res = []
            for key in ("modules", "config", "connections"):
                if isinstance(out.get(key), list):
                    res.append((out, key))
            if isinstance(out.get("scripts"), dict):
                res.extend((out["scripts"], k) for k in ("loadedModules", "runningScripts"))
            return res

        while self._json_size(out) > 12000:
            cands = [(len(c[k]), i, c, k) for i, (c, k) in enumerate(containers()) if len(c[k]) > 1]
            if cands:
                _, _, c, k = max(cands, key=lambda t: (t[0], -t[1]))
                c[k] = c[k][: max(1, (len(c[k]) + 1) // 2)]
                continue
            if self._cap_strings(out, 120) or self._cap_strings(out, 40):
                continue
            break
        return out


