"""AI Action & Control Surface synthesizer (`_ref/INTERACTION-SURFACE.md`).

Correlates static protocol, live spy/GC evidence, static pitfalls, input keybinds,
frame/tick loops, and character/camera physics mutators into one actionable map.
"""
from __future__ import annotations
import re
from collections import defaultdict
from .model import dedupe_sites, is_roblox_core_segments, source_key_fn

try:
    from .live_fusion import (
        TIMING_CLIENT_TOLERANCE,
        TIMING_EDGES_MS,
        _SIG_MAX_SLOTS,
        _SIG_NETWORK,
        _SIG_NUM,
        _SIG_PLAYER_ARG_APIS,
        _live_clean_type,
        _sig_direction,
        _sig_known,
        _sig_literal_type,
        _sig_union,
        _timing_hist,
        _timing_int,
        fuse_live_listener,
        fuse_live_shape,
        fuse_live_timing,
        live_absent_bound,
        live_listener_map,
        live_remote_lookup,
        live_shape_map,
        live_timing_map,
        merge_remote_signature,
        timing_percentile_ms,
    )
except ImportError:  # direct execution from dev/scripts/
    from live_fusion import (  # type: ignore[no-redef]
        TIMING_CLIENT_TOLERANCE,
        TIMING_EDGES_MS,
        _SIG_MAX_SLOTS,
        _SIG_NETWORK,
        _SIG_NUM,
        _SIG_PLAYER_ARG_APIS,
        _live_clean_type,
        _sig_direction,
        _sig_known,
        _sig_literal_type,
        _sig_union,
        _timing_hist,
        _timing_int,
        fuse_live_listener,
        fuse_live_shape,
        fuse_live_timing,
        live_absent_bound,
        live_listener_map,
        live_remote_lookup,
        live_shape_map,
        live_timing_map,
        merge_remote_signature,
        timing_percentile_ms,
    )


_DOMAIN_RULES = (
    ("Combat", ("shoot", "fire", "attack", "hit", "damage", "dmg", "weapon", "gun", "sword", "melee", "skill", "combat", "reload", "bullet", "slash", "punch", "cast", "ability", "strike", "parry", "block")),
    ("Loot & Interact", ("loot", "pickup", "pick", "grab", "collect", "interact", "prompt", "open", "chest", "drop", "harvest", "mine", "chop", "fish", "useitem", "consume")),
    ("Shop & Economy", ("shop", "store", "buy", "sell", "purchase", "trade", "craft", "upgrade", "redeem", "code", "coin", "cash", "money", "spin", "roll", "gacha", "unlock", "rebirth")),
    ("Quest & NPC", ("quest", "npc", "dialog", "dialogue", "talk", "mission", "bounty", "accept", "complete", "claim", "reward")),
    ("Movement & Teleport", ("dash", "dodge", "sprint", "jump", "fly", "teleport", "tp", "warp", "spawn", "respawn", "sit", "climb", "mount", "vehicle", "boat", "ship", "move")),
    ("Inventory & Equip", ("equip", "unequip", "inv", "inventory", "hotbar", "slot", "loadout", "item", "tool", "skin", "emote", "pet", "fruit", "gear", "armor")),
    ("UI & Social", ("chat", "party", "clan", "guild", "crew", "friend", "setting", "option", "menu", "ui", "gui", "tab", "notify", "ping", "vote", "ready", "skip")),
)


def _classify_domain(name: str, logical_path: str) -> str:
    hay = f"{name} {logical_path}".lower()
    for domain, keywords in _DOMAIN_RULES:
        if any(k in hay for k in keywords):
            return domain
    return "General"


def _luau_path_expr(logical_path: str) -> str:
    parts = [p for p in logical_path.split("/") if p]
    if not parts:
        return logical_path
    out = parts[0]
    for seg in parts[1:]:
        if seg.isidentifier():
            out += f".{seg}"
        else:
            escaped = seg.replace("\\", "\\\\").replace('"', '\\"')
            out += f'["{escaped}"]'
    return out


def _infer_arg_tuple_from_sends(sends: list[dict]) -> list[str]:
    cs = [s for s in sends if s.get("direction") == "client->server" and s.get("argShapes")]
    if not cs:
        return []
    max_len = min(8, max(len(s["argShapes"]) for s in cs))
    out = []
    for pos in range(max_len):
        present = [s["argShapes"][pos] for s in cs if len(s["argShapes"]) > pos]
        if not present:
            continue
        counts: dict[str, int] = defaultdict(int)
        for val in present:
            counts[val] += 1
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        optional = len(present) < len(cs)
        out.append(f"{top}?" if optional else top)
    return out


def _dedupe_physics(physics_mutators, skey):
    out = []
    for pm in (physics_mutators or [])[:20]:
        writes = pm.get("writes", [])
        cp = dict(pm)
        cp["rawGameplayWrites"] = sum(1 for w in writes if not w.get("isRobloxCore") and not w.get("isLibrary"))
        cp["writes"] = dedupe_sites(
            writes, lambda w: w.get("logicalPath") or "", lambda w: w.get("line", 0),
            source_key_of=lambda w: skey(w.get("script")),
        )
        out.append(cp)
    return out


def build_interaction_surface(
    export,
    protocol: list[dict],
    mechanics: dict,
    state_bus: dict,
    pitfalls: list[dict],
    physics_mutators: list[dict],
    scripts_map: dict,
    clone_set: set[str],
) -> dict:
    """Synthesize the cross-referenced AI Action & Control Surface."""
    skey = source_key_fn(export)
    pitfalls_by_script: dict[str, set[str]] = defaultdict(set)
    for pf in pitfalls or []:
        sid = pf.get("id")
        if not sid:
            continue
        if pf.get("inPlaceMutations"):
            pitfalls_by_script[sid].add("mutates-param")
        if pf.get("frozenTables"):
            pitfalls_by_script[sid].add("table.freeze")
        for at in pf.get("antiTamper", []):
            kind = at.get("kind")
            if kind:
                pitfalls_by_script[sid].add(kind)

    remotes_by_script: dict[str, list[str]] = defaultdict(list)
    attrs_written_by_script: dict[str, list[str]] = defaultdict(list)
    physics_by_script: dict[str, list[str]] = defaultdict(list)

    for attr in (state_bus or {}).get("attributes", []):
        owner = attr.get("owner") or "Instance"
        label = f"{owner}.{attr['key']}"
        for w in attr.get("writers", []):
            sid = w.get("script")
            if sid and label not in attrs_written_by_script[sid]:
                attrs_written_by_script[sid].append(label)

    for pm in physics_mutators or []:
        prop = pm["property"]
        for w in pm.get("writes", []):
            sid = w.get("script")
            if sid and prop not in physics_by_script[sid]:
                physics_by_script[sid].append(prop)

    entrypoints = []
    by_domain: dict[str, list[dict]] = defaultdict(list)
    for item in protocol or []:
        cls = item.get("className", "")
        if cls not in {"RemoteEvent", "UnreliableRemoteEvent", "RemoteFunction"}:
            continue
        sends = item.get("sends") or []
        listeners = item.get("listeners") or []
        cs_sends = [
            s for s in sends
            if s.get("direction") == "client->server"
            and str(s.get("api") or "").split(":")[0] in {"FireServer", "InvokeServer"}
        ]
        live_spy = item.get("liveSpy") or {}
        cs_live = int(live_spy.get("clientToServerCount") or 0) > 0
        if not cs_sends and not cs_live:
            continue
        samples = item.get("observedSamples") or []
        rname = item["logicalPath"].split("/")[-1]
        callers = []
        caller_pitfalls = set()
        seen_callers = set()
        for c in cs_sends:
            sid = c.get("script")
            if not sid or sid in clone_set:
                continue
            if sid not in seen_callers:
                seen_callers.add(sid)
                node = export.nodes.get(sid)
                if node:
                    callers.append({
                        "script": sid,
                        "logicalPath": node.logical,
                        "readableFile": node.readable,
                        "line": c.get("line", 0),
                    })
                    if rname not in remotes_by_script[sid]:
                        remotes_by_script[sid].append(rname)
            for pk in pitfalls_by_script.get(sid, ()):
                caller_pitfalls.add(pk)
        callers = dedupe_sites(callers, lambda c: c["logicalPath"], lambda c: c["line"],
                               source_key_of=lambda c: skey(c["script"]))

        method = "InvokeServer" if cls == "RemoteFunction" else "FireServer"
        inferred_args = _infer_arg_tuple_from_sends(cs_sends)
        spy_types = (live_spy.get("observedArgTypes") or []) if cs_live else []
        if spy_types:
            arg_sig = ", ".join(spy_types)
        elif inferred_args:
            arg_sig = ", ".join(inferred_args)
        elif cs_sends and all(int(s.get("argCount") or 0) == 0 for s in cs_sends):
            arg_sig = ""
        else:
            arg_sig = "..."
        call_expr = f"{_luau_path_expr(item['logicalPath'])}:{method}({arg_sig})"
        # Per-slot types: observed (live/spy) wins, else inferred-static; provenance kept distinct per slot.
        static_types = item.get("inferredArgTypes") or []
        arg_types, arg_type_sources = [], []
        for pos in range(max(len(spy_types), len(static_types))):
            if pos < len(spy_types) and spy_types[pos]:
                arg_types.append(spy_types[pos])
                arg_type_sources.append("observed")
            elif pos < len(static_types) and static_types[pos]:
                arg_types.append(static_types[pos])
                arg_type_sources.append("inferred-static")
            else:
                arg_types.append(None)
                arg_type_sources.append(None)
        domain = _classify_domain(rname, item["logicalPath"])
        entry = {
            "id": item["id"],
            "name": rname,
            "className": cls,
            "logicalPath": item["logicalPath"],
            "domain": domain,
            "callExpr": call_expr,
            "clientToServer": len(cs_sends),
            "serverToClient": len(listeners),
            "commands": (item.get("commands") or [])[:6],
            "inferredArgTuple": inferred_args,
            "argTypes": arg_types,
            "argTypeSources": arg_type_sources,
            "liveVerified": bool(cs_live or any(o.get("direction") == "client->server" for o in samples)),
            "gcVerified": any(
                o.get("evidence") in {"observed-live-flow", "observed-upvalue"}
                and o.get("direction") != "server->client"
                for o in samples
            ),
            "liveSpy": live_spy if cs_live else None,
            "pitfalls": sorted(caller_pitfalls),
            "callers": callers[:6],
        }
        entrypoints.append(entry)
        by_domain[domain].append(entry)

    entrypoints.sort(key=lambda e: (not e["liveVerified"], -e["clientToServer"], -len(e["callers"]), e["logicalPath"]))
    for dom in by_domain:
        by_domain[dom].sort(key=lambda e: (not e["liveVerified"], -e["clientToServer"], -len(e["callers"]), e["name"]))

    # Keybinds -> Handler -> Downstream Remotes & State Bus
    keybind_surface = []
    for key_name, hits in sorted((mechanics or {}).get("keybinds", {}).items()):
        handlers = []
        seen_s = set()
        for h in hits:
            sid = h.get("script")
            if not sid or sid in clone_set or sid in seen_s:
                continue
            node = export.nodes.get(sid)
            if not node or is_roblox_core_segments(node.segments):
                continue
            seen_s.add(sid)
            handlers.append({
                "script": sid,
                "logicalPath": node.logical,
                "readableFile": node.readable,
                "line": h.get("line", 0),
                "remotes": remotes_by_script.get(sid, [])[:5],
                "writesAttrs": attrs_written_by_script.get(sid, [])[:5],
                "physicsWrites": physics_by_script.get(sid, [])[:4],
            })
        if handlers:
            keybind_surface.append({"key": key_name, "handlers": handlers[:8]})
    keybind_surface.sort(key=lambda x: (-len(x["handlers"]), x["key"]))

    # Frame / Tick Loops -> Downstream Remotes / State / Physics
    loop_surface = []
    seen_loop = set()
    for lp in (mechanics or {}).get("loops", []):
        sid = lp.get("script")
        if not sid or sid in clone_set:
            continue
        node = export.nodes.get(sid)
        if not node or is_roblox_core_segments(node.segments):
            continue
        kind = lp.get("api") or lp.get("kind") or "loop"
        sig = (sid, kind, lp.get("line"))
        if sig in seen_loop:
            continue
        seen_loop.add(sig)
        loop_surface.append({
            "kind": kind,
            "script": sid,
            "logicalPath": node.logical,
            "readableFile": node.readable,
            "line": lp.get("line", 0),
            "remotes": remotes_by_script.get(sid, [])[:5],
            "writesAttrs": attrs_written_by_script.get(sid, [])[:5],
            "physicsWrites": physics_by_script.get(sid, [])[:5],
            "pitfalls": sorted(pitfalls_by_script.get(sid, ())),
        })
    loop_surface.sort(key=lambda x: (-(len(x["physicsWrites"]) + len(x["remotes"]) + len(x["writesAttrs"])), x["kind"], x["logicalPath"], x["line"]))

    return {
        "entrypointCount": len(entrypoints),
        "domains": {dom: len(items) for dom, items in sorted(by_domain.items())},
        "entrypoints": entrypoints[:120],
        "keybinds": keybind_surface,
        "loops": loop_surface[:50],
        "physicsMutators": _dedupe_physics(physics_mutators, skey),
    }


def render_interaction_surface_md(surface: dict, max_bytes: int = 9600) -> str:
    """Render budget-safe `_ref/INTERACTION-SURFACE.md` (strictly <= PAGE_BYTES)."""
    eps = surface.get("entrypoints", [])
    kbs = surface.get("keybinds", [])
    loops = surface.get("loops", [])
    phys = surface.get("physicsMutators", [])

    header = (
        "# AI Action & Control Surface\n\n"
        f"**{surface.get('entrypointCount', 0)}** C->S actionable remotes · **{surface.get('keybindCount', len(kbs))}** gameplay keybinds · "
        f"**{len(loops)}** frame/tick loops · **{len(phys)}** character/camera physics properties.\n\n"
        "[Game Brain](GAME-BRAIN.md) · [Protocol](PROTOCOL.md) · [State Bus](STATE-BUS.md) · "
        "[World Tree](WORLD-TREE.md) · [UI Tree](UI-TREE.md).\n\n"
    )

    sections: list[tuple[str, list[str]]] = []

    # 1. Actionable C->S Entrypoints by Domain
    ep_lines: list[str] = []
    if not eps:
        ep_lines.append("- None detected.")
    else:
        grouped: dict[str, list[dict]] = defaultdict(list)
        for e in eps:
            grouped[e["domain"]].append(e)
        domain_order = ["Combat", "Loot & Interact", "Shop & Economy", "Quest & NPC", "Movement & Teleport", "Inventory & Equip", "UI & Social", "General"]
        for dom in domain_order:
            items = grouped.get(dom)
            if not items:
                continue
            ep_lines.append(f"### {dom} ({len(items)})")
            for e in items[:6]:
                badges = []
                if e.get("liveVerified"):
                    badges.append("`[LIVE]`")
                if e.get("gcVerified"):
                    badges.append("`[GC-VERIFIED]`")
                for pf in e.get("pitfalls", [])[:2]:
                    badges.append(f"`[{pf}]`")
                badge_str = (" " + " ".join(badges)) if badges else ""
                caller_str = ", ".join(f"`{c['logicalPath'].split('/')[-1]}:{c['line']}`" for c in e.get("callers", [])[:2]) or "`none`"
                cmd_str = ""
                if e.get("commands"):
                    cmd_str = " · cmds: " + ", ".join(f"`{c[:20]}`" for c in e["commands"][:3])
                ls = e.get("liveSpy")
                spy_str = f" · spy: `{ls['sampleArgs'][:60]}`" if (ls and ls.get("sampleArgs")) else ""
                ep_lines.append(f"- `{e['callExpr'][:90]}`{badge_str} — {caller_str}{cmd_str}{spy_str}")
    sections.append(("## Actionable C->S Remote Entrypoints", ep_lines))

    # 2. Physics Mutators
    phys_lines: list[str] = []
    if not phys:
        phys_lines.append("- None detected.")
    else:
        for pm in phys[:10]:
            gp_writes = [w for w in pm.get("writes", []) if not w.get("isRobloxCore") and not w.get("isLibrary")]
            raw_gp = pm.get("rawGameplayWrites", len(gp_writes))
            shown = gp_writes[:4] if gp_writes else pm.get("writes", [])[:3]
            w_str = ", ".join(f"[{w['logicalPath'].split('/')[-1]}:{w['line']}]({w['readableFile']})" for w in shown) or "none"
            core_note = f" (+{pm['writeCount'] - raw_gp} core)" if raw_gp < pm["writeCount"] else ""
            phys_lines.append(f"- **`{pm['property']}`** ({pm['gameplayWriteCount']}W{core_note}, {pm['readCount']}R) — {w_str}")
    sections.append(("## Character, Humanoid & Camera Physics Mutators", phys_lines))

    # 3. Full input table lives on its own budgeted page.
    sections.append(("## Input Keybinds -> Downstream Actions", [
        f"{surface.get('keybindCount', len(kbs))} keybind(s): [KEYBINDS.md](KEYBINDS.md)."
    ]))

    # 4. Frame / Tick Loops
    lp_lines: list[str] = []
    if not loops:
        lp_lines.append("- None detected.")
    else:
        for lp in loops[:12]:
            touches = []
            if lp["physicsWrites"]:
                touches.append("phys: " + ", ".join(f"`{p}`" for p in lp["physicsWrites"][:3]))
            if lp["writesAttrs"]:
                touches.append("attrs: " + ", ".join(f"`{a}`" for a in lp["writesAttrs"][:2]))
            if lp["remotes"]:
                touches.append("rem: " + ", ".join(f"`{r}`" for r in lp["remotes"][:2]))
            touch_str = (" — " + " · ".join(touches)) if touches else ""
            lp_lines.append(f"- `{lp['kind']}` [{lp['logicalPath'].split('/')[-1]}:{lp['line']}]({lp['readableFile']}){touch_str}")
    sections.append(("## Client Frame / Tick Loops", lp_lines))

    # Assemble within strict byte budget
    out = header
    for title, items in sections:
        sec_head = f"{title}\n\n"
        if len((out + sec_head).encode("utf-8")) > max_bytes - 64:
            break
        out += sec_head
        for line in items:
            candidate = line + "\n"
            if len((out + candidate).encode("utf-8")) > max_bytes - 48:
                out += "- *(truncated for budget; query via `lookup` section=surface)*\n"
                break
            out += candidate
        out += "\n"
    return out
