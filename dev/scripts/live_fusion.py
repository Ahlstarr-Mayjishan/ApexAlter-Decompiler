"""Shared remote-signature merging and Live Mode evidence fusion.

Embedded into both the analyzer bundle (`potassium_ref_pkg/live_fusion.py`) and
the query/MCP bundle (`potassium_ref_query_pkg/live_fusion.py`) by
`dev/src/bin/tui/reference.rs`, so build-time fusion and query-time overlay
always execute the exact same code without duplicate copies on disk.
"""
from __future__ import annotations

import re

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
