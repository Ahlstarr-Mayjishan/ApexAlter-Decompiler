#!/usr/bin/env python3
"""Live-mode receiver: tails the native-export folder written by `Potassium Live.luau`
and rebuilds a generation workspace (converted sources + `_ref` + `query.sqlite`) on change.

Channels (executor -> TUI): append-only file batches are authoritative; an optional
WebSocket server only wakes the rebuild early ("flush" messages), so a missed socket
message never loses data. Python 3.11+, standard library only. Never executes game code.

Layout of --out:
    gen-000001/ ...        converted workspace of generation 1 (never edited after publish)
    live-status.json       {"generation": N, "workspace": "gen-00000N", ...}  (no timestamps)
    _stage/                compacted native input (rewritten each generation)
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time

WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# ---------- compaction (pure, deterministic) ----------
def read_jsonl(path):
    """Read JSON lines, ignoring a torn final line (the writer may be mid-append)."""
    records = []
    if not path.is_file():
        return records
    data = path.read_bytes().decode("utf-8-sig", errors="replace")
    lines = data.split("\n")
    for number, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            if number == len(lines) - 1 or number == len(lines) - 2:
                continue  # incomplete tail; the next pass will see it whole
            raise
        if isinstance(value, dict):
            records.append(value)
    return records


def compact_scripts(records):
    """Latest `rev` per `liveId` wins; order by liveId; reassign contiguous `index`."""
    latest = {}
    for position, record in enumerate(records):
        key = record.get("liveId", ("anon", position))
        old = latest.get(key)
        if old is None or record.get("rev", 0) >= old.get("rev", 0):
            latest[key] = record
    ordered = sorted(latest.values(), key=lambda r: (r.get("liveId", 1 << 60), r.get("index", 0)))
    out = []
    for index, record in enumerate(ordered, 1):
        item = dict(record)
        item["index"] = index
        out.append(item)
    return out


def compact_remotes(records):
    seen = {}
    for record in records:
        key = (record.get("className"), tuple(record.get("pathSegments") or []), record.get("robloxPath"))
        seen.setdefault(key, record)
    ordered = sorted(seen.values(), key=lambda r: (r.get("robloxPath", ""), r.get("className", "")))
    return [dict(item, index=i) for i, item in enumerate(ordered, 1)]


EVIDENCE_CAP = 200
_TYPE_OK = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_:.")


def _clean_type(text):
    return isinstance(text, str) and 0 < len(text) <= 64 and all(ch in _TYPE_OK for ch in text)


def compact_evidence(records, cap=EVIDENCE_CAP):
    """Merge argShape records per (path, direction): sum counts, union arities, per-slot type union ("a|b").
    Types only (never values). Idempotent, so a previously compacted list can be merged again."""
    merged = {}
    for record in records:
        if record.get("kind") not in (None, "argShape"):
            continue  # listener-state lines share the stream (see compact_listeners)
        path, direction = record.get("path"), record.get("direction")
        if not isinstance(path, str) or not path or len(path.encode("utf-8", "replace")) > 500 or direction not in ("S->C", "C->S"):
            continue
        if any(ord(ch) < 32 for ch in path):
            continue
        count = record.get("count")
        count = count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0
        entry = merged.setdefault((path, direction), {"count": 0, "arities": set(), "slots": [], "className": None})
        entry["count"] += count
        if isinstance(record.get("className"), str) and _clean_type(record["className"]):
            entry["className"] = record["className"]
        for arity in record.get("arities") or []:
            if isinstance(arity, int) and not isinstance(arity, bool) and 0 <= arity <= 255:
                entry["arities"].add(arity)
        for slot, text in enumerate((record.get("types") or [])[:12]):
            while len(entry["slots"]) <= slot:
                entry["slots"].append(set())
            for part in str(text).split("|") if isinstance(text, str) else []:
                if _clean_type(part):
                    entry["slots"][slot].add(part)
    rows = []
    for (path, direction), entry in merged.items():
        if entry["count"] <= 0:
            continue
        rows.append({
            "path": path,
            "direction": direction,
            "className": entry["className"] or "RemoteEvent",
            "count": entry["count"],
            "arities": sorted(entry["arities"]),
            "types": ["|".join(sorted(slot)) or "nil" for slot in entry["slots"]],
        })
    # cap by remote (both directions of one remote count once), keeping the busiest
    totals = {}
    for row in rows:
        totals[row["path"]] = totals.get(row["path"], 0) + row["count"]
    keep = set(sorted(totals, key=lambda p: (-totals[p], p))[:cap])
    rows = [row for row in rows if row["path"] in keep]
    rows.sort(key=lambda r: (r["path"], r["direction"]))
    return rows


TIMING_EDGES_MS = (1, 2, 5, 10, 20, 35, 50, 75, 100, 150, 250, 400, 600, 1000, 3000)  # == OUTGOING.gapEdgesMs in Potassium Live.luau
TIMING_BUCKETS = len(TIMING_EDGES_MS) + 1
TIMING_CAP = 400


def _tcount(value):
    return min(value, 1 << 40) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _thist(raw):
    out = [0] * TIMING_BUCKETS
    for i, v in enumerate(raw[:TIMING_BUCKETS] if isinstance(raw, list) else []):
        out[i] = _tcount(v)
    return out


def compact_timing(records, cap=TIMING_CAP):
    """Merge `timing` lines per remote (C->S): SUM sends, histograms, invoke starts/done; MIN gap; MAX sends in one second. Counts and
    bucket histograms only (never values). Idempotent for one list; a total across sessions is built with session_totals."""
    merged = {}
    for record in records:
        if record.get("kind") != "timing":
            continue
        path = record.get("path")
        if not isinstance(path, str) or not path or len(path.encode("utf-8", "replace")) > 500 or record.get("direction") != "C->S":
            continue
        if any(ord(ch) < 32 for ch in path):
            continue
        sends = _tcount(record.get("sends"))
        if sends <= 0:
            continue
        entry = merged.setdefault(path, {"className": None, "sends": 0, "minGap": None, "gaps": [0] * TIMING_BUCKETS, "maxPerSec": 0,
                                         "starts": 0, "done": 0, "rtt": [0] * TIMING_BUCKETS})
        if isinstance(record.get("className"), str) and _clean_type(record["className"]):
            entry["className"] = record["className"]
        entry["sends"] += sends
        gap = record.get("minGapMs")
        if isinstance(gap, (int, float)) and not isinstance(gap, bool) and gap >= 0 and gap == gap and gap != float("inf"):
            entry["minGap"] = gap if entry["minGap"] is None else min(entry["minGap"], gap)
        entry["gaps"] = [a + b for a, b in zip(entry["gaps"], _thist(record.get("gaps")))]
        entry["maxPerSec"] = max(entry["maxPerSec"], _tcount(record.get("maxPerSec")))
        entry["starts"] += _tcount(record.get("starts"))
        entry["done"] += _tcount(record.get("done"))
        entry["rtt"] = [a + b for a, b in zip(entry["rtt"], _thist(record.get("rtt")))]
    rows = []
    for path, entry in merged.items():
        row = {"kind": "timing", "path": path, "direction": "C->S", "className": entry["className"] or "RemoteEvent", "sends": entry["sends"],
               "gaps": entry["gaps"], "maxPerSec": entry["maxPerSec"], "starts": entry["starts"], "done": entry["done"], "rtt": entry["rtt"]}
        if entry["minGap"] is not None:
            row["minGapMs"] = round(float(entry["minGap"]), 3)
        rows.append(row)
    rows.sort(key=lambda r: r["path"])
    if len(rows) > cap:  # keep the busiest
        rows = sorted(sorted(rows, key=lambda r: (-r["sends"], r["path"]))[:cap], key=lambda r: r["path"])
    return rows


def evidence_doc(shapes, listeners, timing=None):
    """live-evidence.json body of a generation snapshot; `listenerState` / `timing` only when there is any."""
    doc = {"argShapes": shapes}
    if listeners:
        doc["listenerState"] = listeners
    if timing:
        doc["timing"] = timing
    return doc


LISTENER_CAP = 1000
LISTENER_STATES = ("connected", "no-listener", "released")


def compact_listeners(records, cap=LISTENER_CAP):
    """Latest record per (path, direction) of kind "listener": {kind, path, direction, state, checks, at}. Ties on `at` go to the later
    record. Metadata only (never values). Idempotent, so a carried list merges again unchanged."""
    latest = {}
    for record in records:
        if record.get("kind") != "listener":
            continue
        path, direction, state = record.get("path"), record.get("direction"), record.get("state")
        if not isinstance(path, str) or not path or len(path.encode("utf-8", "replace")) > 500 or direction != "S->C" or state not in LISTENER_STATES:
            continue
        if any(ord(ch) < 32 for ch in path):
            continue
        at = record.get("at")
        at = at if isinstance(at, (int, float)) and not isinstance(at, bool) and at >= 0 else 0
        checks = record.get("checks")
        checks = checks if isinstance(checks, int) and not isinstance(checks, bool) and checks >= 0 else 0
        old = latest.get((path, direction))
        if old is None or at >= old["at"]:
            latest[(path, direction)] = {"kind": "listener", "path": path, "direction": direction, "state": state, "checks": min(checks, 1 << 30), "at": at}
    rows = sorted(latest.values(), key=lambda r: (r["path"], r["direction"]))
    if len(rows) > cap:  # keep the most recently seen
        rows = sorted(sorted(rows, key=lambda r: (-r["at"], r["path"]))[:cap], key=lambda r: (r["path"], r["direction"]))
    return rows


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def write_atomic(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def stage_input(live, stage, file_hashes=None, pending=None):
    """Build a compacted, immutable-sources native input under `stage`. Returns (scripts, remotes)."""
    scripts = compact_scripts(read_jsonl(live / "manifest.partial.jsonl"))
    remotes = compact_remotes(read_jsonl(live / "remotes.partial.jsonl"))
    stage.mkdir(parents=True, exist_ok=True)
    for sub in ("sources", "bytecode"):
        (stage / sub).mkdir(exist_ok=True)
    meta = read_json(live / "manifest.json")
    meta.update({"schemaVersion": 2, "format": "potassium-native-export", "formatVersion": 1})
    write_atomic(stage / "manifest.json", dumps(meta) + "\n")
    kept = []
    staged_files = set()
    for record in scripts:
        for field in ("sourceFile", "bytecodeFile"):
            rel = record.get(field)
            if not rel:
                continue
            parts = rel.replace("\\", "/").split("/")
            if len(parts) != 2 or parts[0] not in ("sources", "bytecode") or parts[1] in ("", ".", ".."):
                record.pop(field, None)
                continue
            src, dst = live / rel, stage / rel
            if not src.is_file():
                if pending is not None:
                    pending.add(src)
                record.pop(field, None)  # file not flushed yet; treat as not available this generation
                continue
            if dst in staged_files:
                continue
            staged_files.add(dst)
            # Paths may be reused after a reset, even for different data of the same size.
            data = src.read_bytes()
            if not dst.is_file() or dst.read_bytes() != data:
                dst.write_bytes(data)
            if file_hashes is not None:
                file_hashes[rel] = hashlib.sha256(data).digest()
        if record.get("status") == "decompiled" and not record.get("sourceFile"):
            continue  # source still being written; picked up next generation
        kept.append(record)
    write_atomic(stage / "manifest.partial.jsonl", "".join(dumps(r) + "\n" for r in kept))
    write_atomic(stage / "remotes.partial.jsonl", "".join(dumps(r) + "\n" for r in remotes))
    stream = read_jsonl(live / "evidence.partial.jsonl")
    write_atomic(stage / "live-evidence.json", dumps(evidence_doc(compact_evidence(stream), compact_listeners(stream), compact_timing(stream))) + "\n")
    return kept, remotes


# ---------- generations ----------
def next_generation(out):
    numbers = [int(p.name[4:]) for p in out.glob("gen-[0-9][0-9][0-9][0-9][0-9][0-9]") if p.is_dir()]
    return max(numbers, default=0) + 1


def run_exe(exe, args, log, capture=None):
    result = subprocess.run([str(exe), *map(str, args)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        log(f"exe failed ({result.returncode}): {(result.stderr or result.stdout).strip()[:400]}")
    elif capture is not None:
        write_atomic(capture, result.stdout)
    return result.returncode == 0


ABORTED = "aborted"
OVERLAY_INTERVAL = 5.0  # seconds between evidence-overlay writes (evidence-only changes never rebuild)
# Rebuild debounce: a burst of new scripts builds one gen-N once no new data has arrived for REBUILD_QUIET_S.
# Continuous traffic still builds every REBUILD_MAX_WAIT_S (LiveReceiver.step, dirty_since check).
REBUILD_QUIET_S = 1.0
REBUILD_MAX_WAIT_S = 15.0


SESSION_CAP = 32  # per-session totals kept in the carry; older ones fold into one "older" bucket


def _by_session(stream, session):
    """Group stream lines by the agent session that wrote them (lines without one belong to the current session)."""
    groups = {}
    for record in stream:
        sid = record.get("session")
        sid = sid if isinstance(sid, str) and sid else (session or "")
        groups.setdefault(sid, []).append(record)
    return groups


def session_totals(carried, stream, session, compactor, legacy_total=None, folded=None):
    """Counts are SUMMED, so a carried total must never be added to lines it already contains. The carry keeps one compacted total
    per agent session (`carried`: {session: rows}); every session present in the stream is recomputed from THAT session's lines
    only (the agent appends to the same evidence.partial.jsonl after a restart, so older sessions' lines are still in it), and
    carried sessions that are no longer in the stream come from the carry. Returns (per_session, total). Re-reading the stream,
    restarting the receiver or the agent, and rebuilding all give the same total."""
    per = {}
    if isinstance(carried, dict):
        for sid, rows in carried.items():
            if isinstance(sid, str) and isinstance(rows, list):
                per[sid] = rows
    elif isinstance(legacy_total, list) and legacy_total:
        per["legacy"] = legacy_total
    gone = set(folded) if isinstance(folded, list) else set()  # sessions already folded into "older": never count their lines again
    for sid, records in _by_session(stream, session).items():
        if sid in gone:
            continue
        rows = compactor(records)
        per.pop(sid, None)
        if rows:
            per[sid] = rows  # re-inserted last: insertion order is age
    while len([k for k in per if k != "older"]) > SESSION_CAP:
        oldest = next(k for k in per if k != "older")
        per["older"] = compactor(per.get("older", []) + per.pop(oldest))
        gone.add(oldest)
    total = compactor([row for rows in per.values() for row in rows])
    return per, total, sorted(gone)


def _carry_for(out, place_id):
    carried = read_json(out / "live-evidence-carry.json")
    return carried if place_id is not None and carried.get("placeId") == place_id else {}


def carry_totals(out, place_id, session, stream):
    """(shape_sessions, shapes, timing_sessions, timing) of earlier sessions of the same place plus the stream, each session once."""
    carried = _carry_for(out, place_id)
    legacy_s = None
    if "shapesBySession" not in carried:  # carry written before per-session totals: the old base/total rule, once
        # `argShapes` already holds the writer session's lines. When that session is the current one or still has lines in the
        # stream, it is recomputed from the stream below, so only `base` (everything before it) may be carried.
        writer = carried.get("session")
        writer_in_stream = isinstance(writer, str) and bool(writer) and (writer == session or any(r.get("session") == writer for r in stream))
        legacy_s = carried["base"] if writer_in_stream and isinstance(carried.get("base"), list) else carried.get("argShapes")
    shape_per, shapes, shape_gone = session_totals(carried.get("shapesBySession"), stream, session, compact_evidence, legacy_s, carried.get("shapesFolded"))
    time_per, timing, time_gone = session_totals(carried.get("timingBySession"), stream, session, compact_timing, None, carried.get("timingFolded"))
    return shape_per, shapes, time_per, timing, (shape_gone, time_gone)


def listener_base(out, place_id):
    """Listener states carried from earlier sessions of the same place. States are latest-wins, so re-reading the still-growing
    evidence.partial.jsonl of the current session on top of them is idempotent (no base/total split needed)."""
    carried = read_json(out / "live-evidence-carry.json")
    if place_id is None or carried.get("placeId") != place_id:
        return []
    rows = carried.get("listenerState")
    return rows if isinstance(rows, list) else []


def write_carry(out, place_id, session, shape_per, shapes, listeners, time_per, timing, folded=((), ())):
    write_atomic(out / "live-evidence-carry.json", dumps({"placeId": place_id, "session": session, "argShapes": shapes, "shapesBySession": shape_per,
                                                          "listenerState": listeners or [], "timing": timing or [], "timingBySession": time_per,
                                                          "shapesFolded": list(folded[0]), "timingFolded": list(folded[1])}) + "\n")


def write_evidence_overlay(live, out, place_id, session, log=None):
    """Recompute carry + current evidence.partial.jsonl (same rules as build_generation) into `out/live-evidence.json` and bump
    evidenceRev/evidenceAt/liveEvidence in live-status.json. Returns the new revision, or None when nothing was written."""
    status = read_json(out / "live-status.json")
    if not isinstance(status.get("workspace"), str):
        return None  # no generation to overlay yet
    stream = read_jsonl(live / "evidence.partial.jsonl")
    shape_per, total, time_per, timing, folded = carry_totals(out, place_id, session, stream)
    listeners = compact_listeners(listener_base(out, place_id) + stream)
    meta = read_json(live / "manifest.json")
    now_session = meta.get("session") if isinstance(meta.get("session"), str) else read_json(live / "live-status.json").get("session")
    if session is not None and now_session != session:
        return None  # agent restarted while reading: the reset path will rebuild
    last = read_json(out / "live-evidence.json").get("rev")
    prev = max((v for v in (status.get("evidenceRev"), last) if isinstance(v, int) and not isinstance(v, bool)), default=0)
    rev, at = prev + 1, round(time.time(), 3)
    write_atomic(out / "live-evidence.json", dumps({"rev": rev, "at": at, "placeId": place_id, "session": session, "argShapes": total, "listenerState": listeners,
                                                    "timing": timing}) + "\n")
    status.update({"liveEvidence": len(total), "liveListeners": len(listeners), "liveTiming": len(timing), "evidenceRev": rev, "evidenceAt": at})
    write_atomic(out / "live-status.json", dumps(status) + "\n")
    if place_id is not None:
        write_carry(out, place_id, session, shape_per, total, listeners, time_per, timing, folded)  # a reset before the next build must not lose this
    return rev


def session_digest(session):
    return hashlib.sha256(session.encode("utf-8", errors="surrogatepass")).hexdigest()


def build_generation(live, out, exe, keep, log, suppress_diff=False, session=None, place_id=None, resets=0, reason="update", expected_session=None, expected_size=None, build_cache=None, follow_base=None):
    stage = out / "_stage"
    fingerprint = {}
    pending = set()
    scripts, remotes = stage_input(live, stage, fingerprint, pending)
    if build_cache is not None:
        build_cache["pending"] = pending
    stream = read_jsonl(live / "evidence.partial.jsonl")
    shape_per, merged, time_per, merged_time, folded = carry_totals(out, place_id, session, stream)
    merged_listeners = compact_listeners(listener_base(out, place_id) + stream)
    write_atomic(stage / "live-evidence.json", dumps(evidence_doc(merged, merged_listeners, merged_time)) + "\n")

    def restarted():
        if follow_base is not None:
            followed = resolve_follow(follow_base)
            if followed is not None and followed != live:
                return True
        now_session, now_place, _ = agent_identity(live)
        if follow_base is not None and now_place is not None and now_place != place_id:
            return True
        if expected_session is not None and now_session != expected_session:
            return True
        if expected_size is None or expected_size < 0:
            return False
        try:
            return (live / "manifest.partial.jsonl").stat().st_size < expected_size
        except OSError:
            return True

    if restarted():
        log("agent restarted while staging; generation discarded")
        return ABORTED
    if not scripts and not remotes:
        return None
    published = read_json(out / "live-status.json")
    if build_cache is not None:
        # Only reuse an intact generation published by this receiver. Include folded
        # evidence and metadata, so a repeated journal line cannot hide a real change.
        for filename in ("manifest.json", "manifest.partial.jsonl", "remotes.partial.jsonl", "live-evidence.json"):
            fingerprint[filename] = hashlib.sha256((stage / filename).read_bytes()).digest()
        previous_name = build_cache.get("workspace")
        if (not suppress_diff and previous_name and published.get("workspace") == previous_name
                and (out / previous_name).is_dir() and published.get("evidenceRev") == published.get("evidenceFolded")
                and build_cache["identity"] == (live, session, place_id, fingerprint)):
            log("compacted input unchanged; keeping current generation")
            return None
    number = next_generation(out)
    name = f"gen-{number:06d}"
    target = out / name
    ok = run_exe(exe, ["--convert-native", "--no-tovek-update", stage, target], log)
    if ok and restarted():
        log("agent restarted during conversion; generation discarded")
        shutil.rmtree(target, ignore_errors=True)
        return ABORTED
    if not ok:
        shutil.rmtree(target, ignore_errors=True)
        return False  # distinguish conversion failure from empty or unchanged input
    snapshot = stage / "live-evidence.json"
    if snapshot.is_file():
        try:
            shutil.copyfile(snapshot, target / "live-evidence.json")  # reproducible --reindex of this generation
        except OSError:
            pass
    # A crash may leave a higher numbered directory that readers never saw.
    # Use disk order for allocation only. Never follow an arbitrary status path.
    prior = published.get("generation")
    previous = None
    if type(prior) is int and 0 < prior < number and published.get("workspace") == f"gen-{prior:06d}":
        previous = out / f"gen-{prior:06d}"
    pending_diff = target / ".live-diff.pending"
    has_diff = False
    compare = not suppress_diff and previous is not None and previous.is_dir()
    if compare:
        # Keep the published diff intact until the slow subprocess has finished.
        has_diff = run_exe(exe, ["--diff", previous, target, "--md"], log, capture=pending_diff)
    # agentRoot lets the MCP server find the agent's probe/ mailbox (see dev/LIVE-MODE.md "Live probes").
    status = {"generation": number, "workspace": name, "scripts": len(scripts), "remotes": len(remotes), "agentRoot": str(Path(live).resolve())}
    # Deterministic session facts for the MCP / TUI (no timestamps): short session id, place, reset count, why this generation exists.
    if session:
        status["session"] = str(session)[:8]
        status["sessionDigest"] = session_digest(str(session))
    if place_id is not None:
        status["placeId"] = place_id
    status["resets"] = resets
    status["reason"] = reason
    staged_json = read_json(stage / "live-evidence.json")
    staged = staged_json.get("argShapes")
    staged_listeners = staged_json.get("listenerState") if isinstance(staged_json.get("listenerState"), list) else []
    staged_timing = staged_json.get("timing") if isinstance(staged_json.get("timing"), list) else []
    if isinstance(staged, list):
        status["liveEvidence"] = len(staged)
        status["liveListeners"] = len(staged_listeners)
        status["liveTiming"] = len(staged_timing)
    # This generation's snapshot already holds every overlay up to this revision; the MCP ignores an overlay that is not newer.
    rev = read_json(out / "live-status.json").get("evidenceRev")
    rev = rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 0 else 0
    status["evidenceRev"] = status["evidenceFolded"] = rev
    if restarted():
        log("agent restarted before publication; generation discarded")
        shutil.rmtree(target, ignore_errors=True)
        return ABORTED
    if suppress_diff:
        where = place_id if place_id is not None else "unknown"
        write_atomic(out / "live-diff.md", f"New server session (reset); diff against the previous session suppressed. placeId: {where}.\n")
    elif has_diff:
        pending_diff.replace(out / "live-diff.md")
    elif compare or (out / "live-diff.md").exists():
        # MCP reads this path independently of the generation directory.
        cause = "comparison failed" if compare else "previous generation missing"
        write_atomic(out / "live-diff.md", f"Diff unavailable for {name} ({cause}).\n")
    write_atomic(out / "live-status.json", dumps(status) + "\n")
    if place_id is not None and isinstance(staged, list):
        # Evidence survives agent resets for the same place; analyzer matches it by path.
        write_carry(out, place_id, session, shape_per, staged, staged_listeners, time_per, staged_timing, folded)
    for old in sorted(out.glob("gen-[0-9][0-9][0-9][0-9][0-9][0-9]"))[:-keep]:
        shutil.rmtree(old, ignore_errors=True)  # best effort: a reader may still hold a file open
    if build_cache is not None:
        build_cache.update(workspace=name, identity=(live, session, place_id, fingerprint))
    return status


def signature(live, meta=None):
    # Only the last component can be applied as an evidence overlay.
    parts = []
    for name in ("manifest.partial.jsonl", "remotes.partial.jsonl", "evidence.partial.jsonl"):
        path = live / name
        try:
            stat = path.stat()
            parts.append((stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            parts.append(None)
    # Reuse the identity read. Equal metadata must not reset a failed build's
    # retry budget just because the writer touched or reformatted the file.
    if meta is None:
        meta = read_json(live / "manifest.json")
    parts.insert(-1, dumps(meta) if meta else None)
    return tuple(parts)


# ---------- session / place tracking ----------
FALLBACK_CAP = 120.0  # agent without phase info: build after this long even if data still streams
PHASE_CAP = 600.0  # agent stuck in phase "initial" (e.g. paused client): build anyway


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def resolve_follow(base):
    """Folder named by `<base>/follow.json` if it is a sibling of `base` (same parent; name `base` or `base-*`), else None."""
    root = read_json(base / "follow.json").get("root")
    if not isinstance(root, str) or not root.strip():
        return None
    norm = root.replace("\\", "/")
    segments = [seg for seg in norm.split("/") if seg]
    if not segments or any(seg in (".", "..") or ":" in seg[1:] for seg in segments):
        return None
    name = segments[-1]
    if name != base.name and not name.startswith(base.name + "-"):
        return None
    parent = base.parent
    if norm.startswith("/") or (len(norm) > 1 and norm[1] == ":"):
        try:
            if Path(root).parent.resolve() != parent.resolve():
                return None
        except OSError:
            return None
    else:
        tail = segments[:-1]
        parts = list(parent.parts)
        if tail and (len(tail) > len(parts) or parts[len(parts) - len(tail):] != tail):
            return None
    candidate = parent / name
    return candidate if candidate.is_dir() else None


def agent_identity(live, meta=None):
    if meta is None:
        meta = read_json(live / "manifest.json")
    status = read_json(live / "live-status.json")
    session = meta.get("session") if isinstance(meta.get("session"), str) else None
    if session is None and isinstance(status.get("session"), str):
        session = status["session"]
    same = status.get("session") == session
    place = meta.get("placeId")
    if place is None and same:
        place = status.get("placeId")
    # A status left by the previous session cannot establish place or readiness.
    phase = None
    if session is not None:
        phase = status["phase"] if same and isinstance(status.get("phase"), str) else "initial"
    return session, place, phase


class LiveReceiver:
    """Polling state machine. `step(now)` does the bookkeeping and at most one build; tests drive it with a fake clock."""

    def __init__(self, base, out, exe, keep, quiet, max_wait, log, once=False, build=None, overlay_interval=OVERLAY_INTERVAL):
        self.base, self.live, self.out, self.exe, self.keep = Path(base), Path(base), out, exe, keep
        self.quiet, self.max_wait, self.log, self.once = quiet, max_wait, log, once
        self.build = build or build_generation
        self.build_cache = {}
        self.retry_at = None
        self.overlay_interval = overlay_interval
        self.last_overlay = None
        self.overlays = 0
        self.built = None
        self.seen = None
        self.last_change = None
        self.dirty_since = None
        self.prev_size = None
        self.session = None
        self.place_id = None
        self.resets = 0
        self.waiting = True  # startup may land mid-initialScan: wait for "steady" like after a reset
        self.wait_start = None
        self.pending_reset = False

    def _begin_reset(self, now, text):
        self.resets += 1
        self.pending_reset = True
        self.build_cache.clear()
        self.retry_at = None
        self.waiting, self.wait_start = True, now
        self.built = None
        self.dirty_since = None
        self.log(f"agent reset: {text}, waiting for initial scan")

    def step(self, now):
        followed = resolve_follow(self.base)
        if followed is not None and followed != self.live:
            self.live = followed
            self.place_id = None
            self.session, self.prev_size, self.seen = None, None, None
            self._begin_reset(now, f"following {followed.name}")
        meta = read_json(self.live / "manifest.json")
        current = signature(self.live, meta)
        session, place, phase = agent_identity(self.live, meta)
        size = current[0][0] if current[0] else -1
        shrank = self.prev_size is not None and size >= 0 and size < self.prev_size
        changed_session = session is not None and self.session is not None and session != self.session
        # A fresh receiver has no in-memory identity. Compare against the
        # published session and place before choosing a diff baseline.
        if self.seen is None and not self.pending_reset:
            published = read_json(self.out / "live-status.json")
            old_session, old_place = published.get("session"), published.get("placeId")
            # Older publications only have the display prefix.
            digest = published.get("sessionDigest")
            same_session = (session_digest(session) == digest if digest and session
                            else old_session == (session or "")[:8])
            if (old_session and not same_session) or (old_place is not None and old_place != place):
                self._begin_reset(now, "published session or place changed")
        if changed_session or shrank:
            self._begin_reset(now, f"new session {str(session)[:8]}" if changed_session else "manifest shrank")
        elif place is not None and place != self.place_id and self.seen is not None:
            self._begin_reset(now, "place changed")
        if place is not None or changed_session or shrank:
            self.place_id = place
        if session is not None:
            self.session = session
        self.prev_size = size
        # A late file can arrive after the final journal append. Poll only
        # unresolved paths and debounce their arrival like a manifest change.
        pending = self.build_cache.get("pending")
        if pending and any(path.is_file() for path in pending):
            self.build_cache.pop("pending")
            self.built = self.seen = None
        # New structural input gets its own attempt budget. Evidence alone must
        # never revive an exhausted conversion or publish over the old workspace.
        if self.seen is None or current[:-1] != self.seen[:-1]:
            self.retry_at = None
        if current != self.seen:
            self.seen, self.last_change = current, now
        if self.retry_at is not None and now < self.retry_at:
            return None
        if self.wait_start is None:
            self.wait_start = now
        # Only manifest, metadata or remotes changes need a rebuild once a generation exists; evidence alone goes through the overlay.
        key = slice(None) if self.built is None else slice(0, -1)
        dirty = current[key] != (self.built or ())[key] and any(current)
        self.dirty_since = (now if self.dirty_since is None else self.dirty_since) if dirty else None
        if not dirty:
            if (self.built is not None and not self.once and not self.waiting and not self.pending_reset
                    and current[-1] != self.built[-1] and now - (self.last_overlay if self.last_overlay is not None else -1e9) >= self.overlay_interval):
                self.last_overlay = now
                if write_evidence_overlay(self.live, self.out, self.place_id, self.session, self.log) is not None:
                    self.overlays += 1
                    self.built = current  # evidence revision now reflected by the overlay
            return None
        quiet_for = now - self.last_change
        if self.once:
            ready = True
        elif self.waiting:
            if phase is not None:
                ready = phase == "steady" or now - self.wait_start >= PHASE_CAP
            else:
                ready = quiet_for >= self.quiet or now - self.wait_start >= FALLBACK_CAP
        else:
            ready = quiet_for >= self.quiet or now - self.dirty_since >= self.max_wait
        if not ready:
            return None
        self.dirty_since = None
        status = self.build(self.live, self.out, self.exe, self.keep, self.log, suppress_diff=self.pending_reset, session=self.session,
                            place_id=self.place_id, resets=self.resets, reason="reset" if self.pending_reset else "update",
                            expected_session=self.session, expected_size=size,
                            **({"build_cache": self.build_cache, "follow_base": self.base} if self.build is build_generation else {}))
        if status == ABORTED:
            return None  # stay dirty; the next step sees the new session/size and starts the reset normally
        if status is False and not self.once:
            if self.retry_at is None:
                self.retry_at = now + max(1.0, self.quiet)
                self.log("conversion failed; retrying once")
            else:
                self.retry_at = float("inf")
                self.log("conversion failed twice; waiting for changed input")
            return None
        self.retry_at = None
        self.built = current
        self.waiting = False
        if status:
            self.pending_reset = False
        return status or False


# ---------- minimal RFC 6455 server (wake-up channel only) ----------
def _recv_exact(conn, count):
    data = b""
    while len(data) < count:
        chunk = conn.recv(count - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def ws_handshake(conn):
    request = b""
    while b"\r\n\r\n" not in request:
        chunk = conn.recv(4096)
        if not chunk or len(request) > 16384:
            raise ConnectionError("bad handshake")
        request += chunk
    key = None
    for line in request.decode("latin-1").split("\r\n")[1:]:
        if line.lower().startswith("sec-websocket-key:"):
            key = line.split(":", 1)[1].strip()
    if not key:
        raise ConnectionError("no key")
    accept = base64.b64encode(hashlib.sha1(key.encode() + WS_GUID).digest()).decode()
    conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())


def ws_read_frame(conn):
    head = _recv_exact(conn, 2)
    opcode, masked, length = head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
    if length == 126:
        length = struct.unpack(">H", _recv_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _recv_exact(conn, 8))[0]
    if length > 1 << 20:
        raise ConnectionError("frame too large")
    mask = _recv_exact(conn, 4) if masked else b""
    payload = bytearray(_recv_exact(conn, length))
    if masked:
        for i in range(length):
            payload[i] ^= mask[i % 4]
    return opcode, bytes(payload)


def ws_send(conn, text, opcode=1):
    data = text.encode() if isinstance(text, str) else text
    header = bytes([0x80 | opcode])
    if len(data) < 126:
        header += bytes([len(data)])
    elif len(data) < 65536:
        header += bytes([126]) + struct.pack(">H", len(data))
    else:
        header += bytes([127]) + struct.pack(">Q", len(data))
    conn.sendall(header + data)


def serve_ws(port, wake, stop, log, clients):
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))  # loopback only
    server.listen(4)
    server.settimeout(0.5)

    def client(conn):
        conn.settimeout(None)
        try:
            ws_handshake(conn)
            clients.append(conn)
            while not stop.is_set():
                opcode, payload = ws_read_frame(conn)
                if opcode == 8:
                    break
                if opcode == 9:
                    ws_send(conn, payload, 10)
                elif opcode == 1:
                    try:
                        message = json.loads(payload.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(message, dict) and message.get("t") == "flush":
                        wake.set()
        except (OSError, ConnectionError):
            pass
        finally:
            if conn in clients:
                clients.remove(conn)
            conn.close()

    def accept():
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=client, args=(conn,), daemon=True).start()
        server.close()

    threading.Thread(target=accept, daemon=True).start()
    log(f"WebSocket wake-up channel on ws://127.0.0.1:{port}")


# ---------- main ----------
def main(argv=None):
    parser = argparse.ArgumentParser(description="Live mode receiver for Potassium Live.luau")
    parser.add_argument("live", type=Path, help="Native export folder written by the agent (workspace/AHL Live/<id>)")
    parser.add_argument("--out", type=Path, required=True, help="Output folder for generations")
    parser.add_argument("--exe", type=Path, required=True, help="potassium-rojo-tui.exe")
    parser.add_argument("--ws-port", type=int, default=0, help="Optional loopback WebSocket port (0 = off)")
    parser.add_argument("--quiet", type=float, default=REBUILD_QUIET_S, help="Seconds without new data before rebuilding")
    parser.add_argument("--max-wait", type=float, default=REBUILD_MAX_WAIT_S, help="Rebuild at least this often while data keeps streaming")
    parser.add_argument("--interval", type=float, default=0.5, help="Polling interval for file changes")
    parser.add_argument("--keep", type=int, default=3, help="Generations to retain")
    parser.add_argument("--once", action="store_true", help="Build one generation and exit")
    args = parser.parse_args(argv)
    log = lambda text: print(text, flush=True)
    args.out.mkdir(parents=True, exist_ok=True)
    wake, stop, clients = threading.Event(), threading.Event(), []
    if args.ws_port:
        serve_ws(args.ws_port, wake, stop, log, clients)
    receiver = LiveReceiver(args.live, args.out, args.exe, args.keep, args.quiet, args.max_wait, log, once=args.once)
    try:
        while True:
            status = receiver.step(time.monotonic())
            if status is not None:
                if status:
                    log(f"generation {status['generation']}: {status['scripts']} scripts, {status['remotes']} remotes")
                    for conn in list(clients):
                        try:
                            ws_send(conn, dumps({"t": "built", **status}))
                        except OSError:
                            pass
                if args.once:
                    return 0 if status else 1
            wake.wait(args.interval)
            if wake.is_set():
                wake.clear()
                if receiver.last_change is not None:
                    receiver.last_change = min(receiver.last_change, time.monotonic() - args.quiet)
    except KeyboardInterrupt:
        stop.set()
        return 130


if __name__ == "__main__":
    sys.exit(main())
