"""Client-side integrity / anti-tamper map (`_ref/ANTI-CHEAT-MAP.md`).

Every finding is a literal line match with `script:line` evidence, so nothing is inferred beyond what the
source shows. Client-side checks are advisory only: a hostile client can remove them, so the map also
lists which server scripts re-validate (rate limits / nonces).
"""

from __future__ import annotations

import re

from .model import PAGE_BYTES, _site_rank, digest, is_roblox_core_segments, md, normalize_logical_path

MAX_PER_SCRIPT_CATEGORY = 6
MAX_LINE_CHARS = 20_000

_RULES = (
    ("kick", re.compile(r":Kick\s*\(")),
    ("property-watch", re.compile(r"GetPropertyChangedSignal\s*\(\s*[\"'](WalkSpeed|JumpPower|JumpHeight|Health|MaxHealth|CFrame|Position|Anchored|HipHeight|Gravity)[\"']")),
    ("property-compare", re.compile(r"\.(WalkSpeed|JumpPower|JumpHeight|HipHeight|MaxHealth)\s*(?:[<>]=?|~=|==)\s*[\w.]+")),
    ("humanoid-state", re.compile(r"(?:\bHumanoidStateType\.\w+\s*(?:==|~=)|:\s*GetState\s*\(\s*\)\s*(?:==|~=))")),
    ("ban", re.compile(r":\s*BanAsync\s*\(")),
    ("enforcement-remote", re.compile(r"\b(\w+)[\]\"']*\s*:\s*(?:FireServer|InvokeServer|FireClient|FireAllClients)\s*\(")),
    ("crash", re.compile(r"\b(?:while\s+true\s+do\s*(?:;\s*)?(?:end\b|error\s*\()|repeat\s+error\s*\([^\n]*?\)\s*until\s+false\b)")),
    ("movement-delta", re.compile(r"\.Magnitude\s*(?:>|>=)\s*[\w.*/ +-]+")),
    ("heartbeat-watchdog", re.compile(r"(?:Heartbeat|Stepped|RenderStepped)\s*:\s*Connect\s*\(")),
    ("time-delta", re.compile(r"(?:os\.clock|tick|os\.time)\s*\(\s*\)\s*-\s*\w+")),
    ("hook-trap", re.compile(r"\b(?:debug\.info|debug\.traceback|debug\.getinfo|getfenv|setfenv|checkcaller|islclosure|iscclosure|hookfunction|hookmetamethod|getrawmetatable|newcclosure|identifyexecutor|getgc|getconnections)\b")),
    ("log-watch", re.compile(r"(?:ScriptContext\.Error|LogService\.MessageOut|MessageOut\s*:\s*Connect)")),
    ("instance-watch", re.compile(r"(?:CoreGui|PlayerGui|game)\s*(?:\.|:)\s*(?:DescendantAdded|ChildAdded)\b")),
    ("rate-limit", re.compile(r"\b(?:cooldown|Cooldown|lastFire|lastCall|lastUsed|rateLimit|RateLimit|nonce|Nonce|sequence)\b")),
)

_CATEGORY_LABELS = {
    "kick": "Kick calls",
    "property-watch": "Property change watchers (WalkSpeed/CFrame/Health...)",
    "property-compare": "Speed/jump/health comparisons",
    "movement-delta": "Movement delta (.Magnitude) checks",
    "heartbeat-watchdog": "Heartbeat/Stepped loops",
    "time-delta": "Time-delta checks (os.clock/tick)",
    "hook-trap": "Hook/introspection traps (debug.info, getfenv, checkcaller...)",
    "log-watch": "Error/log tamper watchers",
    "instance-watch": "Instance tamper watchers (DescendantAdded)",
    "rate-limit": "Cooldowns, nonces, rate limits",
}

_TIERS = ("enforce", "detect", "weak")
_ENFORCEMENT = {"kick", "ban", "enforcement-remote", "crash"}
_DETECTION = {"property-compare", "humanoid-state"}
_CONDITION = re.compile(r"\b(?:if|elseif|while|until|assert)\b|[<>]=?|[~=]=")
_CRASH_LOOP_START = re.compile(r"\bwhile\s+true\s+do\s*(?:--.*)?$")
_CRASH_LOOP_BODY = re.compile(r"^\s*(?:end\b|error\s*\()")
_MOVEMENT_PROPERTY = re.compile(r"\b(?:WalkSpeed|JumpPower|JumpHeight|HipHeight)\b")
_POSITION = re.compile(r"\b(?:HumanoidRootPart|Position|CFrame)\b")
_PREVIOUS = re.compile(r"\b(?:last|prev(?:ious)?)(?:[A-Z_]\w*)?\b")
_REMOTE_RATE = re.compile(r"\b(?:OnServerEvent|OnServerInvoke|FireServer|InvokeServer)\b")
_KICK_EVIDENCE = re.compile(r":\s*Kick\s*\(|:\s*BanAsync\s*\(|\b[Kk]ick\b|\b[Bb]an(?:ned)?\b")
_REMOTE_NAME = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)")


def _tier(category: str, line: str, context: str) -> str:
    if category in _ENFORCEMENT:
        return "enforce"
    if (category in _DETECTION
        or (category == "property-watch" and _MOVEMENT_PROPERTY.search(line))
        or (category in {"hook-trap", "instance-watch", "log-watch"} and _CONDITION.search(line))
        or (category == "movement-delta" and _POSITION.search(context) and _PREVIOUS.search(context))
        or (category == "rate-limit" and _CONDITION.search(line) and _REMOTE_RATE.search(context))):
        return "detect"
    return "weak"


def _side(node) -> str:
    from .packets import script_side
    return script_side(node)


_CORE_SEGMENTS = {"corepackages", "coregui", "robloxgui", "robloxreplicatedstorage"}
_SCREEN_SPACE = re.compile(r"Vector2|MoveDirection|AbsolutePosition|AbsoluteSize|ViewportSize|GetMouseLocation|TouchPosition|input\.Position|\.Delta\b")
_TRAP_TOKEN = re.compile(r"\b(?:debug\.info|debug\.traceback|debug\.getinfo|getfenv|setfenv|checkcaller|islclosure|iscclosure|hookfunction|hookmetamethod|getrawmetatable|newcclosure|identifyexecutor|getgc|getconnections)\b")

# Reason -> what was left out. Excluded findings are counted per reason, never dropped silently.
EXCLUDE_REASONS = {
    "roblox-core-script": "Roblox-provided CoreScripts (PlayerModule and children, RbxCharacterSounds, camera/chat defaults)",
    "screen-space-magnitude": "`.Magnitude` comparisons on Vector2, MoveDirection, AbsolutePosition and other screen/input values",
    "traceback-only-hook": "hook-trap lines that only call `debug.traceback`",
    "generic-loop-timer": "generic Heartbeat/Stepped loops, os.clock/tick deltas and client-side cooldown variables",
}
_SIDE_NOTE = ("Columns: **Client** = LocalScripts and client-root scripts; **Server** = Scripts under server roots; "
              "**Shared** = ModuleScripts with no fixed side.")


def _is_roblox_core(node) -> bool:
    segments = tuple(getattr(node, "segments", ()) or ())
    return is_roblox_core_segments(segments) or any(str(seg).lower() in _CORE_SEGMENTS for seg in segments)


def _exclusion(category: str, line: str, context: str, side: str) -> str | None:
    if category == "movement-delta" and _SCREEN_SPACE.search(context):
        return "screen-space-magnitude"
    if category == "hook-trap":
        tokens = {m.group(0) for m in _TRAP_TOKEN.finditer(line)}
        if tokens == {"debug.traceback"}:
            return "traceback-only-hook"
    if category in {"heartbeat-watchdog", "time-delta"} or (
        category == "rate-limit" and side != "server" and _tier(category, line, context) == "weak"
    ):
        return "generic-loop-timer"
    return None


def build_anti_cheat_map(export) -> dict:
    raw: list[tuple[str, str, dict]] = []
    for node in sorted(export.scripts, key=lambda n: (n.segments, n.id)):
        if node.missing or not node.text:
            continue
        text = node.text
        side = _side(node)
        core = _is_roblox_core(node)
        src_key = digest(text.encode("utf-8", "surrogatepass"))
        per_cat: dict[tuple, int] = {}
        lines = text.split("\n")
        for lineno, line in enumerate(lines, 1):
            if len(line) > MAX_LINE_CHARS or not line.strip() or line.lstrip().startswith("--"):
                continue
            for category, rule in _RULES:
                if category == "enforcement-remote":
                    nearby = "\n".join(lines[max(0, lineno - 3):lineno])
                    has_evidence = bool(_KICK_EVIDENCE.search(nearby))
                    match = next((m for m in rule.finditer(line) if (
                        {"kick", "ban"}.intersection(w.lower() for w in _REMOTE_NAME.findall(m.group(1)))
                        or ("report" in {w.lower() for w in _REMOTE_NAME.findall(m.group(1))} and has_evidence)
                    )), None)
                else:
                    match = rule.search(line)
                if category == "crash":
                    if side == "server" or not (match or (
                        _CRASH_LOOP_START.search(line) and lineno < len(lines)
                        and _CRASH_LOOP_BODY.match(lines[lineno])
                    )):
                        continue
                elif not match:
                    continue
                context = "\n".join(lines[max(0, lineno - 3):lineno])
                reason = "roblox-core-script" if core else _exclusion(category, line, context, side)
                tier = _tier(category, line, context)
                cap_key = (category, reason, tier)
                if per_cat.get(cap_key, 0) >= MAX_PER_SCRIPT_CATEGORY:
                    continue
                per_cat[cap_key] = per_cat.get(cap_key, 0) + 1
                raw.append((node.logical, src_key, {
                    "category": category, "script": node.id, "line": lineno, "side": side,
                    "tier": tier,
                    "evidence": re.sub(r"\s+", " ", line.strip())[:100], "_reason": reason,
                }))
    # Collapse cloned scripts (identical siblings, Players/<Account>/... runtime clones) per (site, line, category).
    chosen: dict[tuple, tuple] = {}
    order: list[tuple] = []
    for logical, src_key, f in raw:
        key = (src_key, f["line"], f["category"])
        if key not in chosen:
            order.append(key)
            chosen[key] = (logical, f)
        elif _site_rank(logical) < _site_rank(chosen[key][0]):
            chosen[key] = (logical, f)
    findings: list[dict] = []
    excluded: dict[str, int] = {}
    for k in order:
        f = dict(chosen[k][1])
        reason = f.pop("_reason")
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
        else:
            findings.append(f)
    summary: dict[str, dict] = {}
    for f in findings:
        s = summary.setdefault(f["category"], {"count": 0, "client": 0, "server": 0, "shared": 0})
        s["count"] += 1
        s[f["side"]] += 1
    # Scripts that re-validate = authoritative defence; clients alone are bypassable. Server = Script class / server
    # roots; ModuleScripts of unknown side are listed separately because they may run on either side.
    validating = {"rate-limit", "kick", "ban", "movement-delta", "property-compare", "humanoid-state"}
    server_validators = sorted({f["script"] for f in findings if f["side"] == "server" and f["category"] in validating})
    shared_validators = sorted({f["script"] for f in findings if f["side"] == "shared" and f["category"] in validating})
    return {"findings": findings, "summary": dict(sorted(summary.items())), "serverValidators": server_validators,
            "sharedValidators": shared_validators, "excluded": dict(sorted(excluded.items())), "excludedTotal": sum(excluded.values())}


def render_anti_cheat_markdown(table: dict, name_for_script, max_bytes: int = PAGE_BYTES - 300) -> str:
    from .render import bounded_preview

    findings = table.get("findings") or []
    groups = {tier: [] for tier in _TIERS}
    for finding in findings:
        groups[finding.get("tier", "weak")].append(finding)
    excluded = table.get("excluded") or {}
    head = (
        "# Anti-Cheat / Integrity Map\n\n"
        "[Game Brain](GAME-BRAIN.md) · [Protocol](PROTOCOL.md) · [Interaction Surface](INTERACTION-SURFACE.md).\n\n"
        "Literal source matches only (`script:line`). Client-side checks are advisory: a hostile client can delete them; "
        "authority comes from server-side validation.\n\n"
    )
    tail = ""
    if excluded:
        tail = "\n## Excluded as noise (counts only)\n\n" + "".join(
            f"- `{reason}`: {count} — {md(EXCLUDE_REASONS.get(reason, reason))}\n" for reason, count in sorted(excluded.items()))
    servers = len(table.get("serverValidators") or [])
    shared = len(table.get("sharedValidators") or [])
    counts = ", ".join(f"{tier}: {len(groups[tier])}" for tier in _TIERS)
    head += (f"{len(findings)} finding(s) kept ({counts})"
             + (f", {sum(excluded.values())} excluded as noise" if excluded else "")
             + f". Server validation signals: {servers} server script(s) (Script class under server roots) and "
             f"{shared} shared ModuleScript(s).\n\n{_SIDE_NOTE}\n\n")
    head += "| Category | Total | Client | Server | Shared |\n|---|---|---|---|---|\n"
    for cat, s in (table.get("summary") or {}).items():
        head += f"| {md(_CATEGORY_LABELS.get(cat, cat))} | {s['count']} | {s['client']} | {s['server']} | {s['shared']} |\n"
    order = {"client": 0, "shared": 1, "server": 2}
    headings = {tier: f"\n## {tier}\n\n" for tier in _TIERS}
    weak_count = f"{len(groups['weak'])} weak finding(s), up to 5 examples below.\n\n"
    footer = "\nFull findings in graph.json `antiCheat`.\n"
    remaining = min(max_bytes, PAGE_BYTES - 100) - len(
        (head + "".join(headings.values()) + weak_count + footer + tail).encode("utf-8")
    )
    entries = []
    for tier in _TIERS:
        entries.append(headings[tier].rstrip("\n") + "\n")
        if tier == "weak":
            entries.append(weak_count.rstrip("\n") + "\n")
        rows = sorted(groups[tier], key=lambda f: (order[f["side"]], f["category"], f["script"], f["line"]))
        for f in rows[:5] if tier == "weak" else rows:
            row = f"- `{f['category']}` ({f['side']}) {md(normalize_logical_path(name_for_script(f['script'])))}:{f['line']} — `{md(f['evidence'])}`"
            size = len(row.encode("utf-8")) + 1
            if size > remaining:
                break
            entries.append(row)
            remaining -= size
    entries.append(footer + tail.rstrip("\n"))
    return bounded_preview(head, entries)
