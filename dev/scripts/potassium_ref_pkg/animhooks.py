"""Animation event hooks table (`_ref/ANIMATION-HOOKS.md`): every `GetMarkerReachedSignal("<name>")` and `KeyframeReached` hook.

One regex pass per script that mentions either name (O(N) in source; newline offsets are built once and only for
scripts with a hit). The animation is resolved from the same script only (`track = animator:LoadAnimation(anim)`,
`anim.AnimationId = "rbxassetid://..."`); anything else stays `?`. Handler hint = first remote fired, else first call.
"""

from __future__ import annotations

import re

from .model import PAGE_BYTES, canonical_site_key, md
from .packets import _mask

_NAME = r"[A-Za-z_][\w.]*"
_HOOK = re.compile(
    rf"(?:({_NAME})|LoadAnimation\s*\(\s*([^()\n]{{1,80}}?)\s*\))\s*:\s*GetMarkerReachedSignal\s*\(\s*([\"'])(.{{1,80}}?)\3\s*\)"
    rf"|({_NAME})\s*\.\s*KeyframeReached\b")
_LOAD = re.compile(rf"({_NAME})\s*=\s*{_NAME}\s*:\s*LoadAnimation\s*\(\s*([^()\n]{{1,80}}?)\s*\)")
_ID = re.compile(rf"({_NAME})\s*\.\s*AnimationId\s*=\s*([\"'])(.{{1,120}}?)\2")
_CONNECT = re.compile(r"\s*[:.]\s*(?:Connect|Once|Wait)\s*\(\s*")
_REMOTE = re.compile(rf"({_NAME})\s*:\s*(FireServer|InvokeServer|FireAllClients|FireClient|Fire|Invoke)\s*\(")
_CALL = re.compile(rf"({_NAME}(?::{_NAME})?)\s*\(")
_END = re.compile(r"\bend\s*\)")
_NOT_CALLS = frozenset({"function", "if", "elseif", "while", "return", "and", "or", "not", "until", "for"})
_WINDOW = 500


def _span(text: str, m: re.Match, k: int) -> str | None:
    return text[m.start(k):m.end(k)] if m.start(k) >= 0 else None


def _handler_hint(masked: str, start: int, stop: int) -> str:
    """`masked` is the comment/string-blanked source, so every match here is real code."""
    m = _CONNECT.match(masked, start)
    if not m:
        return ""
    window = masked[m.end():min(stop, m.end() + _WINDOW)]
    if not window.startswith("function"):
        name = re.match(_NAME, window)
        return name.group(0) if name else ""
    remote = _REMOTE.search(window)
    if remote:
        return f"{remote.group(1)}:{remote.group(2)}"
    end = _END.search(window)
    body = window[:end.start()] if end else window
    body = body[body.find(")") + 1:]
    for call in _CALL.finditer(body):
        if call.group(1) not in _NOT_CALLS:
            return call.group(1)
    return ""


def build_animation_hooks(export) -> list[dict]:
    rows: dict[tuple, dict] = {}
    for node in export.scripts:
        text = node.text
        if node.missing or not text or ("GetMarkerReachedSignal" not in text and "KeyframeReached" not in text):
            continue
        loads = {}
        for m in _LOAD.finditer(text):
            loads.setdefault(m.group(1), m.group(2))
        ids = {}
        for m in _ID.finditer(text):
            ids.setdefault(m.group(1), m.group(3))
        # Match on the masked copy (comments and string bodies blanked, same offsets); read names from `text`.
        masked = _mask(text)
        hits = list(_HOOK.finditer(masked))
        path = canonical_site_key(node.logical)
        line, pos = 1, 0
        for i, m in enumerate(hits):
            line += text.count("\n", pos, m.start())
            pos = m.start()
            recv = _span(text, m, 1) or _span(text, m, 5)
            arg = _span(text, m, 2) or loads.get(recv or "")
            anim = ids.get(arg or "") or ids.get(recv or "") or arg or "?"
            marker = _span(text, m, 4) if m.start(4) >= 0 else "KeyframeReached"
            row = {"script": node.id, "path": path, "line": line,
                   "marker": marker, "animation": anim[:80],
                   "calls": _handler_hint(masked, m.end(), hits[i + 1].start() if i + 1 < len(hits) else len(masked))}
            rows.setdefault((path, row["line"], marker, row["animation"], row["calls"]), row)
    return [rows[k] for k in sorted(rows)]


def render_animation_hooks_markdown(hooks: list[dict]) -> str:
    head = ("# Animation Event Hooks\n\n"
            "[Game Brain](GAME-BRAIN.md) · [Interaction Surface](INTERACTION-SURFACE.md).\n\n"
            "Literal `GetMarkerReachedSignal(\"name\")` and `KeyframeReached` matches. Animation = AnimationId or "
            "`LoadAnimation` argument when visible in the same script, else `?`. Calls = first remote fired (or first "
            "function called) in the handler.\n\n")
    if not hooks:
        return head + "No animation event hooks found in available source.\n"
    head += f"{len(hooks)} hook(s).\n\n| Script | Line | Marker | Animation | Calls |\n|---|---|---|---|---|\n"
    entries = [f"| {md(h['path'])} | {h['line']} | {md(h['marker'])} | {md(h['animation'])} | {md(h['calls'])} |" for h in hooks]
    out = head
    shown = 0
    for entry in entries:
        if len((out + entry + "\n").encode("utf-8")) > PAGE_BYTES - 200:
            break
        out += entry + "\n"
        shown += 1
    if shown < len(entries):
        out += f"\n... {len(entries) - shown} more hook(s) in graph.json `animationHooks`.\n"
    return out
