"""Player action chains: trigger (UI button, key, prompt, click) -> client send -> remote -> server handler -> effects.

Answers "what does this button do, what does the server receive and what does it change" in one record per
client->server send site. Everything here is static evidence read from source text with line spans; spans come
from the decompiled indentation (the decompiler and Studio sources both indent function bodies), so a trigger or
handler association is `high` when the send sits inside the trigger's inline closure or a named handler function,
and `medium` when only the closest preceding binding in the same script could be found.

The remote map is for understanding a game, not for sending: nothing here builds or replays a call.
"""
from __future__ import annotations
import re

from .model import source_lines

MAX_ACTIONS = 400
MAX_LIST = 8

_BUTTON_EVENTS = r"(?:MouseButton1Click|MouseButton1Down|MouseButton1Up|MouseButton2Click|Activated|TouchTap)"
_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
# `<expr>.<Event>:Connect(` where <expr> is a dotted/indexed path or a call such as :WaitForChild("X").
_BIND_RE = re.compile(
    r"(?P<expr>(?:" + _IDENT + r")(?:\s*(?:\.\s*" + _IDENT + r"|:\s*(?:WaitForChild|FindFirstChild)\s*\(\s*[\"'][^\"'\r\n]{1,64}[\"'][^)]*\)|\[\s*[\"'][^\"'\r\n]{1,64}[\"']\s*\]))*)"
    r"\s*\.\s*(?P<event>" + _BUTTON_EVENTS + r"|Triggered|MouseClick|InputBegan|InputEnded|Touched)\s*:\s*(?:Connect|Once|ConnectParallel)\s*\(\s*(?P<arg>function\b|" + _IDENT + r")?"
)
_BIND_ACTION_RE = re.compile(r":\s*BindAction(?:AtPriority)?\s*\(\s*[\"']([^\"'\r\n]{1,48})[\"']\s*,\s*(function\b|" + _IDENT + r")")
_KEYCODE_RE = re.compile(r"KeyCode\s*\.\s*(" + _IDENT + r")|UserInputType\s*\.\s*(MouseButton1|MouseButton2|Touch)")
_LAST_NAME_RE = re.compile(r"(?:\.\s*(" + _IDENT + r")|\(\s*[\"']([^\"'\r\n]{1,64})[\"'][^)]*\)|\[\s*[\"']([^\"'\r\n]{1,64})[\"']\s*\])\s*$")
_LOCAL_ASSIGN_RE = r"^\s*(?:local\s+)?{name}\s*=\s*(?P<rhs>.+?)\s*$"
_FUNC_DEF_RE = r"^\s*(?:local\s+)?function\s+(?:[A-Za-z_][A-Za-z0-9_]*[.:])?{name}\s*\(|^\s*(?:local\s+)?(?:[A-Za-z_][A-Za-z0-9_]*\.)?{name}\s*=\s*function\s*\("
_DATASTORE_RE = re.compile(r":\s*(GetAsync|SetAsync|UpdateAsync|IncrementAsync|RemoveAsync)\s*\(")
_SET_ATTR_RE = re.compile(r":\s*SetAttribute\s*\(\s*[\"']([^\"'\r\n]{1,48})[\"']")
_EFFECT_RE = re.compile(r":\s*(TakeDamage|Destroy|Kick|BreakJoints|LoadCharacter|PivotTo|MoveTo|Clone|AddTag|RemoveTag|PromptProductPurchase|PromptGamePassPurchase)\s*\(|\.\s*(Health|WalkSpeed|JumpPower|Parent|CFrame)\s*=[^=]")
_REQUIRE_VAR_RE = re.compile(r"^\s*local\s+(" + _IDENT + r")\s*=\s*require\s*\(")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _body_end(lines: list[str], start: int) -> int:
    """1-based last line of the function body opened on 1-based line `start` (indentation-based)."""
    base = _indent(lines[start - 1])
    head = lines[start - 1]
    # One-line closure: `x:Connect(function() ... end)` on the same line.
    if re.search(r"\bfunction\b.*\bend\b\s*\)?\s*;?\s*$", head):
        return start
    for idx in range(start, len(lines)):
        text = lines[idx]
        if not text.strip():
            continue
        if _indent(text) <= base:
            return idx + 1 if text.lstrip().startswith("end") else idx
    return len(lines)


def _func_span(lines: list[str], name: str, before: int | None = None) -> tuple | None:
    pat = re.compile(_FUNC_DEF_RE.format(name=re.escape(name)))
    best = None
    for idx, text in enumerate(lines):
        if pat.search(text):
            best = idx + 1
            if before is not None and best >= before:
                break
    if best is None:
        return None
    return best, _body_end(lines, best)


def _resolve_name(lines: list[str], expr: str, line_no: int, depth: int = 0) -> str:
    expr = expr.strip()
    m = _LAST_NAME_RE.search(expr)
    if m and ("." in expr or "(" in expr or "[" in expr):
        return m.group(1) or m.group(2) or m.group(3)
    if depth < 3 and re.fullmatch(_IDENT, expr):
        pat = re.compile(_LOCAL_ASSIGN_RE.format(name=re.escape(expr)))
        for idx in range(min(line_no, len(lines)) - 1, -1, -1):
            am = pat.match(lines[idx])
            if am:
                rhs = am.group("rhs").split("--", 1)[0].strip().rstrip(";")
                if rhs.startswith(("function", "require")):
                    break
                return _resolve_name(lines, rhs, idx + 1, depth + 1)
    return expr


def _trigger_kind(event: str) -> str:
    if event in {"InputBegan", "InputEnded"}:
        return "input"
    if event == "Triggered":
        return "prompt"
    if event == "MouseClick":
        return "click-detector"
    if event == "Touched":
        return "touch"
    return "button"


def _bindings(text: str) -> list[dict]:
    """Every trigger binding in one script with its handler span."""
    lines = source_lines(text)
    out = []
    for idx, line in enumerate(lines):
        if "Connect" not in line and "Once" not in line and "BindAction" not in line:
            continue
        for m in _BIND_RE.finditer(line):
            event = m.group("event")
            arg = m.group("arg") or ""
            kind = _trigger_kind(event)
            if arg == "function":
                span, conf = (idx + 1, _body_end(lines, idx + 1)), "high"
            elif arg:
                span = _func_span(lines, arg, idx + 1)
                conf = "high" if span else "medium"
                span = span or (idx + 1, _body_end(lines, idx + 1))
            else:
                span, conf = (idx + 1, _body_end(lines, idx + 1)), "medium"
            name = _resolve_name(lines, m.group("expr"), idx + 1)
            rec = {"kind": kind, "event": event, "line": idx + 1, "span": span, "confidence": conf}
            if kind in {"button", "prompt", "click-detector", "touch"}:
                rec["name"] = name
            out.append(rec)
        bm = _BIND_ACTION_RE.search(line)
        if bm:
            arg = bm.group(2)
            if arg == "function":
                span = (idx + 1, _body_end(lines, idx + 1))
            else:
                span = _func_span(lines, arg, idx + 1) or (idx + 1, idx + 1)
            out.append({"kind": "action", "event": "BindAction", "name": bm.group(1), "line": idx + 1, "span": span, "confidence": "high"})
    for rec in out:
        keys = []
        first, last = rec["span"]
        scan = lines[rec["line"] - 1:last] if rec["kind"] in {"input", "action"} else []
        for text_line in scan:
            for km in _KEYCODE_RE.finditer(text_line):
                key = km.group(1) or km.group(2)
                if key and key not in keys and key not in {"Unknown"}:
                    keys.append(key)
        if keys:
            rec["keys"] = keys[:4]
    return out


def _innermost(bindings: list[dict], line: int) -> dict | None:
    best = None
    for b in bindings:
        first, last = b["span"]
        if first <= line <= last and (best is None or (last - first) < (best["span"][1] - best["span"][0])):
            best = b
    return best


def _handler_span(lines: list[str], line: int, code: str) -> tuple:
    """Span of a server handler whose registration sits on `line`."""
    if re.search(r"\bfunction\b", code):
        return line, _body_end(lines, line)
    m = re.search(r"(?:Connect|Once)\s*\(\s*(" + _IDENT + r")\s*\)|OnServerInvoke\s*=\s*(" + _IDENT + r")", code)
    if m:
        span = _func_span(lines, m.group(1) or m.group(2))
        if span:
            return span
    return line, line


def _dedup(seq, limit=MAX_LIST):
    out = []
    for item in seq:
        if item and item not in out:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def build_actions(export, scripts: dict, protocol: list, module_calls: list, clone_set: set, is_library) -> dict:
    """Build the action map stored as graph["actionMap"]."""
    nodes = export.nodes
    proto_by_id = {p.get("id"): p for p in protocol if isinstance(p, dict)}
    calls_by_script: dict[str, list] = {}
    for mc in module_calls or []:
        calls_by_script.setdefault(mc["source"], []).append(mc)
    lines_cache: dict[str, list[str]] = {}

    def lines_of(sid):
        if sid not in lines_cache:
            node = nodes.get(sid)
            lines_cache[sid] = source_lines(node.text) if node is not None and not node.missing and node.text else []
        return lines_cache[sid]

    library = sorted(n.id for n in export.scripts if n.id not in clone_set and is_library(n))
    library_set = set(library)

    # Server side: one handler record per (remote, listener script, line).
    handlers: dict[str, list] = {}
    for sid, an in scripts.items():
        if sid in clone_set or sid in library_set:
            continue
        lines = lines_of(sid)
        req_vars = {}
        for req in an.get("requires", []):
            if 0 < req.get("line", 0) <= len(lines):
                rm = _REQUIRE_VAR_RE.match(lines[req["line"] - 1])
                if rm and req["target"] in nodes:
                    req_vars[rm.group(1)] = nodes[req["target"]].logical
        for edge in an.get("remotes", []):
            if edge.get("mode") not in {"listen", "handler"} or edge.get("direction") != "client->server":
                continue
            line = edge.get("line", 0)
            span = _handler_span(lines, line, edge.get("code", "")) if lines and 0 < line <= len(lines) else (line, line)
            first, last = span
            body = lines[first - 1:last] if lines else []
            calls = _dedup(f"{nodes[mc['target']].name}.{mc['symbol']}" for mc in calls_by_script.get(sid, [])
                           if first <= mc.get("line", 0) <= last and mc["target"] in nodes)
            replies = _dedup(nodes[e["target"]].logical for e in an.get("remotes", [])
                             if e.get("mode") == "send" and first <= e.get("line", 0) <= last and e["target"] in nodes)
            body_text = "\n".join(body)
            reads = _dedup(path for var, path in sorted(req_vars.items()) if re.search(r"\b" + re.escape(var) + r"\b", body_text))
            store_ops = _dedup(m.group(1) for m in _DATASTORE_RE.finditer(body_text))
            attrs = _dedup(m.group(1) for m in _SET_ATTR_RE.finditer(body_text))
            effects = _dedup((m.group(1) or (m.group(2) + "=")) for m in _EFFECT_RE.finditer(body_text))
            rec = {"script": sid, "logicalPath": nodes[sid].logical, "line": line, "span": [first, last],
                   "api": edge.get("api", ""), "confidence": "high" if last > first else "medium"}
            for key, value in (("calls", calls), ("reads", reads), ("replies", replies), ("dataStore", store_ops),
                               ("attributes", attrs), ("effects", effects)):
                if value:
                    rec[key] = value
            handlers.setdefault(edge["target"], []).append(rec)

    actions = []
    for sid, an in sorted(scripts.items(), key=lambda kv: nodes[kv[0]].logical if kv[0] in nodes else kv[0]):
        if sid in clone_set or sid in library_set or sid not in nodes:
            continue
        sends = [e for e in an.get("remotes", []) if e.get("mode") == "send" and e.get("direction") == "client->server"]
        if not sends:
            continue
        lines = lines_of(sid)
        binds = _bindings("\n".join(lines)) if lines else []
        segs = nodes[sid].segments
        gui = segs[1] if len(segs) >= 2 and segs[0] == "StarterGui" else (segs[3] if len(segs) >= 4 and segs[0] == "Players" and segs[2] == "PlayerGui" else None)
        for edge in sends:
            target = edge["target"]
            if target not in nodes:
                continue
            proto = proto_by_id.get(target) or {}
            line = edge.get("line", 0)
            bind = _innermost(binds, line)
            trigger = {"kind": "code", "confidence": "low"}
            if bind:
                trigger = {k: v for k, v in bind.items() if k != "span"}
                if gui and trigger["kind"] == "button":
                    trigger["gui"] = gui
            send = {"script": sid, "logicalPath": nodes[sid].logical, "line": line, "api": edge.get("api", "")}
            for ps in proto.get("sends") or []:
                if ps.get("script") == sid and ps.get("line") == line:
                    if ps.get("argShapes"):
                        send["args"] = [str(a)[:40] for a in ps["argShapes"][:6]]
                    if ps.get("command"):
                        send["command"] = str(ps["command"])[:48]
                    break
            payload = []
            types = proto.get("inferredArgTypes") or []
            for lst in proto.get("listeners") or []:
                params = list(lst.get("params") or [])
                if params and lst.get("direction", "client->server") == "client->server":
                    for pos, pname in enumerate(params[1:7]):
                        slot = {"name": str(pname)[:32]}
                        if pos < len(types) and types[pos] and types[pos] != "?":
                            slot["type"] = str(types[pos])[:24]
                        payload.append(slot)
                    break
            if not payload and types:
                payload = [{"name": f"arg{pos + 1}", "type": str(t)[:24]} for pos, t in enumerate(types[:6])]
            hs = handlers.get(target, [])
            conf = "high" if bind and bind["confidence"] == "high" and hs else ("medium" if bind or hs else "low")
            actions.append({
                "remote": nodes[target].logical, "remoteId": target, "className": nodes[target].cls,
                "trigger": trigger, "send": send, "payload": payload,
                "handlers": hs[:4], "handlerCount": len(hs), "confidence": conf,
            })
            if len(actions) >= MAX_ACTIONS:
                break
        if len(actions) >= MAX_ACTIONS:
            break
    rank = {"high": 0, "medium": 1, "low": 2}
    order = {"button": 0, "action": 1, "input": 1, "prompt": 2, "click-detector": 2, "touch": 3, "code": 4}
    actions.sort(key=lambda a: (rank[a["confidence"]], order.get(a["trigger"]["kind"], 5), a["remote"], a["send"]["logicalPath"], a["send"]["line"]))
    return {
        "actions": actions,
        "count": len(actions),
        "library": library,
        "note": "Static spans from indentation; `high` = send inside the trigger closure or named handler and a server handler was found.",
    }
