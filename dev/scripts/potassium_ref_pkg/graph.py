"""Whole-game graph construction: PageRank hubs, runtime-clone dedup, flows, diffs, and spy fusion."""
import collections
import hashlib
import json
import os
from pathlib import Path
import re
from .analyzer import _clean_inline, build_shared_global_map, _extract_module_dispatcher_behaviors, _extract_module_proxy_behaviors, _extract_module_static_exports, analyze_script
from .packets import extract_packets
from .pacing import summarize_remote as summarize_pacing
from .anticheat import build_anti_cheat_map
from .animhooks import build_animation_hooks
from .keybinds import build_keybinds
from .prompts import build_prompts
from .argtypes import (PROVENANCE as ARG_TYPE_PROVENANCE, USAGE_PROVENANCE, FORWARD_VIA, WRAPPER_VIA, PARAM_USAGE_VIA,
                       merge_payload_keys, merge_slot_types)
from .arch_detect import build_unique_remote_name_map, detect_network_architecture, extract_module_oop_remote_wrappers, extract_service_rpc_map
from .data_schemas import build_data_schemas, build_item_matrix
from .knowledge import build_app_state, build_areas, build_player_data, detect_library, summarize_libraries
from .model import FORMAT, HEADER_LINES, REMOTES, SCRIPTS, VERSION, RefError, is_roblox_core_segments, no_links, normalize_player_segments, read_bytes, read_json, regular
from .semantics import aggregate_semantics
from .surface import (build_interaction_surface, fuse_live_listener, fuse_live_shape, fuse_live_timing, live_listener_map, live_remote_lookup,
                      live_shape_map, live_timing_map)
from .ui_map import build_ui_map
from .actions import build_actions

def logical_key(node):
    return json.dumps([list(normalize_player_segments(node.segments)), list(node.ancestry)], ensure_ascii=False, separators=(",", ":"))


def load_watch(path):
    if path is None:
        return []
    try:
        text = read_bytes(Path(os.path.abspath(path))).decode("utf-8-sig")
    except UnicodeError as error:
        raise RefError("watch.txt must be UTF-8") from error
    return sorted({line.strip().replace("\\", "/").strip("/") for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")})


def watched(segments, watch):
    return any(len(parts := tuple(item.split("/"))) <= len(segments) and tuple(segments[-len(parts):]) == parts for item in watch)


def script_hashes_digest(rows):
    """Bind graph and hash rows independently of export order. Also used by standalone diff."""
    pairs = sorted((row["id"], row["sha256"]) for row in rows)
    return hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode("ascii")).hexdigest()


def load_previous(path):
    if path is None:
        return None
    directory = Path(os.path.abspath(path))
    no_links(directory)
    if (directory / "_ref").is_dir():
        directory /= "_ref"
    graph = read_json(directory / "graph.json")
    hashes = read_json(directory / "hashes.json")
    if not isinstance(graph, dict) or graph.get("format") != FORMAT or graph.get("formatVersion") != 1:
        raise RefError("Previous graph is not a supported Potassium reference snapshot")
    if not isinstance(hashes, dict) or hashes.get("format") != FORMAT + "-hashes" or hashes.get("formatVersion") != 1:
        raise RefError("Previous hashes are not a supported Potassium reference snapshot")
    if hashes.get("analyzerVersion") != VERSION or graph.get("analyzerVersion") != VERSION:
        raise RefError("Previous snapshot uses a different analyzer version; regenerate it before comparison")
    for collection in ("scripts", "remotes"):
        if not isinstance(hashes.get(collection), list):
            raise RefError(f"Previous snapshot has no valid {collection} list")
        for item in hashes[collection]:
            if not isinstance(item, dict) or not isinstance(item.get("pathSegments"), list) or not isinstance(item.get("classPath"), list) or not all(isinstance(x, str) for x in item["pathSegments"] + item["classPath"]):
                raise RefError(f"Invalid identity in previous {collection}")
            if collection == "scripts" and (not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"]) or not isinstance(item.get("exports"), list) or not all(isinstance(name, str) for name in item["exports"]) or type(item.get("exportsKnown")) is not bool):
                raise RefError("Invalid previous script hash/exports")
            if collection == "remotes":
                if not isinstance(item.get("users"), list) or not all(isinstance(user, str) for user in item["users"]):
                    raise RefError("Invalid previous remote users")
                for user in item["users"]:
                    try:
                        value = json.loads(user)
                        identity = json.loads(value["source"])
                        if not isinstance(identity, list) or len(identity) != 2 or any(not isinstance(parts, list) or not all(isinstance(part, str) for part in parts) for parts in identity):
                            raise ValueError("Invalid user identity")
                    except (ValueError, TypeError, KeyError) as error:
                        raise RefError("Invalid previous remote user identity") from error
    if "scriptHashesDigest" in graph:
        if (not all(isinstance(row.get("id"), str) for row in hashes["scripts"])
                or script_hashes_digest(hashes["scripts"]) != graph["scriptHashesDigest"]):
            raise RefError("Previous script hashes do not match graph.json")
    return hashes


def compare(hashes, previous, watch):
    changes = []
    if previous is None:
        return changes

    def key(item):
        return json.dumps([item["pathSegments"], item["classPath"]], ensure_ascii=False, separators=(",", ":"))

    for collection in ("scripts", "remotes"):
        old = collections.defaultdict(list)
        new = collections.defaultdict(list)
        for item in previous[collection]:
            old[key(item)].append(item)
        for item in hashes[collection]:
            new[key(item)].append(item)
        for identity in sorted(old.keys() | new.keys()):
            before, after = old[identity], new[identity]
            sample = (after or before)[0]

            def changed(kind, detail):
                affected_watch = False
                if collection == "remotes":
                    for item in before + after:
                        for user in item["users"]:
                            parts = json.loads(json.loads(user)["source"])[0]
                            affected_watch |= watched(parts, watch)
                changes.append({"kind": kind, "pathSegments": sample["pathSegments"],
                                "path": "/".join(sample["pathSegments"]), "collection": collection,
                                "watch": watched(sample["pathSegments"], watch) or affected_watch, "detail": detail})

            if len(before) > 1 or len(after) > 1:
                fields = ("sha256", "exports", "exportsKnown") if collection == "scripts" else ("users",)
                signature = lambda items: sorted(json.dumps([item.get(field) for field in fields], ensure_ascii=False, sort_keys=True) for item in items)
                if signature(before) != signature(after):
                    changed("ambiguous", f"Duplicate logical identity: {len(before)} before, {len(after)} now; individual nodes are not guessed")
                continue
            if not before:
                changed("added", "New module/script" if collection == "scripts" else "New remote/bindable")
            elif not after:
                changed("removed", "Removed module/script" if collection == "scripts" else "Removed remote/bindable")
            elif collection == "scripts":
                if before[0]["sha256"] != after[0]["sha256"]:
                    changed("content", "Original source SHA-256 changed")
                if before[0].get("exportsKnown") and after[0].get("exportsKnown"):
                    removed = sorted(set(before[0]["exports"]) - set(after[0]["exports"]))
                    added = sorted(set(after[0]["exports"]) - set(before[0]["exports"]))
                    if removed or added:
                        changed("exports", {"removed": removed, "added": added})
                elif before[0].get("exportsKnown") != after[0].get("exportsKnown"):
                    changed("exports-unverified", "Exported API could not be compared reliably on both snapshots")
            elif before[0]["users"] != after[0]["users"]:
                changed("remote-users", "Static sender/listener/reference list changed")
    return sorted(changes, key=lambda item: (not item["watch"], item["path"], item["collection"], item["kind"]))


_LIBRARY_SEGMENTS = {
    "packages", "_index", "devpackages", "wallypackages",
    "node_modules", "roblox_packages", "lune_packages",
}
_LIBRARY_PREFIXES = (
    "jsdotlua_", "sleitnick_", "evaera_", "lukas_", "elttob_",
    "luau-polyfill", "react-reconciler", "react-roblox", "es7-types",
)


def _is_library_node(node):
    """True for third-party/vendor package modules (React/LuauPolyfill) or Roblox default core scripts."""
    if is_roblox_core_segments(node.segments):
        return True
    for seg in node.segments:
        low = seg.lower()
        if low in _LIBRARY_SEGMENTS or low.startswith(_LIBRARY_PREFIXES):
            return True
    library = detect_library(node)  # known library copied outside a package folder (knowledge.py)
    return library is not None and library["confidence"] == "high"


def _is_template_script_path(segments):
    if not segments:
        return False
    return segments[0] in {"StarterGui", "StarterPlayer", "StarterPack", "ReplicatedStorage", "ReplicatedFirst"}


def _is_runtime_clone_path(segments):
    if len(segments) >= 3 and segments[0] == "Players" and segments[2] in {"PlayerGui", "PlayerScripts", "Backpack"}:
        return True
    if len(segments) >= 2 and segments[0] == "Workspace":
        return True
    return False


_STARTER_PREFIX = {
    "PlayerGui": ("StarterGui",),
    "PlayerScripts": ("StarterPlayer", "StarterPlayerScripts"),
    "Backpack": ("StarterPack",),
}


def _classify_runtime_clones(export):
    """Map runtime-cloned scripts (PlayerGui/Workspace/Backpack/PlayerScripts) to their canonical template node."""
    by_sig = collections.defaultdict(list)
    for node in export.scripts:
        if node.missing or not node.sha:
            continue
        by_sig[(node.sha, node.cls, node.name)].append(node)
    clone_to_canonical = {}
    clone_counts = collections.Counter()
    for group in by_sig.values():
        if len(group) < 2:
            continue
        runtime_copies = [n for n in group if _is_runtime_clone_path(n.segments)]
        if not runtime_copies:
            continue
        runtime_copies.sort(key=lambda n: (n.logical, n.id))
        templates = [n for n in group if _is_template_script_path(n.segments)]
        if templates:
            templates.sort(key=lambda n: (n.logical, n.id))
            # Only ambiguous Players copies need a starter-path lookup.
            by_path = {}
            if len(templates) > 1 and any(n.segments[0] == "Players" for n in runtime_copies):
                for template in templates:
                    by_path.setdefault(tuple(template.segments), template)
            for copy in runtime_copies:
                canonical = templates[0]
                if by_path and copy.segments[0] == "Players":
                    path = _STARTER_PREFIX[copy.segments[2]] + tuple(copy.segments[3:])
                    canonical = by_path.get(path, canonical)
                if copy.id != canonical.id:
                    clone_to_canonical[copy.id] = canonical.id
                    clone_counts[canonical.id] += 1
        elif len(runtime_copies) == len(group):
            canonical = runtime_copies[0]
            for copy in runtime_copies[1:]:
                clone_to_canonical[copy.id] = canonical.id
                clone_counts[canonical.id] += 1
    return clone_to_canonical, clone_counts


def compute_pagerank(export, scripts, clone_to_canonical=None):
    """Deterministic PageRank + fan-in centrality over the static require graph (separating gameplay vs library hubs)."""
    clone_set = set(clone_to_canonical or {})
    module_ids = sorted(node.id for node in export.scripts if node.cls == "ModuleScript" and node.id not in clone_set)
    if not module_ids:
        return []
    module_set = set(module_ids)
    # Build outgoing unique require edges from non-clone scripts -> modules, and module -> module.
    all_ids = sorted(sid for sid in scripts.keys() if sid not in clone_set)
    n = len(all_ids)
    if n == 0:
        return []
    outgoing = {sid: sorted({e["target"] for e in scripts[sid]["requires"] if e["target"] in module_set}) for sid in all_ids}
    incoming = collections.defaultdict(list)
    for sid, targets in outgoing.items():
        for tgt in targets:
            incoming[tgt].append(sid)
    d = 0.85
    ranks = {sid: 1.0 / n for sid in all_ids}
    for _ in range(20):
        sink = sum(ranks[sid] for sid in all_ids if not outgoing[sid])
        base = (1.0 - d) / n + d * sink / n
        next_ranks = {}
        for sid in all_ids:
            acc = base
            for src in incoming.get(sid, ()):
                acc += d * ranks[src] / len(outgoing[src])
            next_ranks[sid] = acc
        ranks = next_ranks
    gameplay_hubs = []
    library_hubs = []
    for mid in module_ids:
        node = export.nodes[mid]
        item = scripts[mid]
        is_lib = _is_library_node(node)
        unique_callers = [c for c in item["requiredBy"] if c not in clone_set]
        entry = {
            "id": mid,
            "logicalPath": node.logical,
            "readableFile": node.readable,
            "pageRank": round(ranks[mid], 6),
            "requiredByCount": len(unique_callers),
            "requiresCount": len({e["target"] for e in item["requires"]}),
            "exports": [fn["name"] for fn in item["exports"][:12]],
            "exportCount": len(item["exports"]),
            "isLibrary": is_lib,
        }
        (library_hubs if is_lib else gameplay_hubs).append(entry)
    key_fn = lambda h: (-h["pageRank"], -h["requiredByCount"], h["logicalPath"], h["id"])
    gameplay_hubs.sort(key=key_fn)
    library_hubs.sort(key=key_fn)
    return gameplay_hubs[:25] + library_hubs[:12]


def _subsystem_name(node):
    if not node.segments:
        return "[detached]"
    if len(node.segments) >= 2 and node.segments[0] in {"ReplicatedStorage", "StarterPlayer", "ServerScriptService", "ServerStorage", "Workspace", "StarterGui"}:
        return f"{node.segments[0]}/{node.segments[1]}"
    return node.segments[0]


def load_spy_log(path):
    """Load optional runtime Remote Spy observations (JSON array or JSONL, read-only, <=32 MiB)."""
    if path is None:
        return []
    target = Path(os.path.abspath(path))
    info = regular(target)
    if info.st_size > 32 * 1024 * 1024:
        raise RefError("Remote spy log exceeds 32 MiB safety budget")
    try:
        text = read_bytes(target).decode("utf-8-sig")
    except UnicodeError as error:
        raise RefError("Remote spy log must be UTF-8") from error
    stripped = text.strip()
    if not stripped:
        return []
    raw_items = []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                raw_items = parsed
        except ValueError as error:
            raise RefError(f"Invalid JSON in spy log: {error}") from error
    else:
        for line in stripped.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    raw_items.append(item)
            except ValueError:
                continue
    normalized = []
    for item in raw_items[:50_000]:
        if not isinstance(item, dict):
            continue
        remote_path = str(item.get("path") or item.get("remote") or item.get("fullName") or "").replace(".", "/").strip("/")
        remote_name = str(item.get("name") or (remote_path.split("/")[-1] if remote_path else "")).strip()
        if not remote_path and not remote_name:
            continue
        api = str(item.get("api") or item.get("method") or "FireServer").strip()
        direction = str(item.get("direction") or ("server->client" if "Client" in api else "client->server")).strip()
        args = item.get("args")
        raw_arg_types = item.get("argTypes")
        arg_types = []
        if isinstance(raw_arg_types, list):
            arg_types = [_clean_inline(str(t), 24) for t in raw_arg_types[:8]]
        elif isinstance(args, list):
            for a in args[:8]:
                if isinstance(a, bool):
                    arg_types.append("boolean")
                elif isinstance(a, (int, float)):
                    arg_types.append("number")
                elif isinstance(a, dict):
                    arg_types.append("table")
                elif isinstance(a, list):
                    arg_types.append("array")
                elif a is None:
                    arg_types.append("nil")
                else:
                    s_a = str(a)
                    if s_a.startswith(("Vector3(", "CFrame(", "Instance<", "Color3(", "UDim2(", "Vector2(")):
                        arg_types.append(s_a.split("(", 1)[0].split("<", 1)[0])
                    else:
                        arg_types.append("string")
        if isinstance(args, list):
            arg_summary = ", ".join(_clean_inline(json.dumps(a, ensure_ascii=False) if not isinstance(a, str) else a, 40) for a in args[:6])
            if len(args) > 6:
                arg_summary += ", ..."
        elif args is not None:
            arg_summary = _clean_inline(str(args), 120)
        else:
            arg_summary = ""
        caller = _clean_inline(str(item.get("caller") or item.get("script") or ""), 80)
        normalized.append({
            "path": remote_path,
            "name": remote_name,
            "api": _clean_inline(api, 32),
            "direction": _clean_inline(direction, 24),
            "args": arg_summary,
            "argTypes": arg_types,
            "caller": caller,
        })
    return normalized


def build_graph(export, watch, previous, spy_events=None):
    scripts = {}
    parse_cache = {}
    all_proto = collections.defaultdict(list)
    mech_tags = collections.defaultdict(list)
    mech_attrs = collections.defaultdict(list)
    mech_keys = collections.defaultdict(list)
    mech_loops = []
    mech_market = collections.defaultdict(list)
    mech_services = collections.defaultdict(list)
    mech_tables = []
    mech_signals = collections.defaultdict(list)
    all_module_calls = []
    per_script_mech = {}

    # Pass 0: populate static exported constants, Instance references, and metatable-proxy
    # behaviors (module auto-loaders & remote registry folders) from ModuleScripts.
    export.module_exports = {}
    export.module_autoload_children = {}
    export.module_remote_folders = {}
    export.module_remote_dispatchers = {}
    export.module_oop_remote_wrappers = {}
    export.service_rpc_map = extract_service_rpc_map(export)
    export.remote_by_unique_name = build_unique_remote_name_map(export)
    clone_to_canonical, clone_counts = _classify_runtime_clones(export)
    clone_set = set(clone_to_canonical)
    # Share only the source file. Relative requires and context still resolve per instance.
    for copy_id, template_id in clone_to_canonical.items():
        export.nodes[copy_id].readable = export.nodes[template_id].readable
    for node in export.scripts:
        if node.cls == "ModuleScript" and not node.missing:
            exported = _extract_module_static_exports(export, node, parse_cache)
            if exported:
                export.module_exports[node.id] = exported
            autoload, rem_folder = _extract_module_proxy_behaviors(export, node, parse_cache)
            if autoload:
                export.module_autoload_children[node.id] = autoload
            if rem_folder is not None:
                export.module_remote_folders[node.id] = rem_folder
            disp = _extract_module_dispatcher_behaviors(export, node, parse_cache)
            if disp is not None:
                export.module_remote_dispatchers[node.id] = disp
            oop_w = extract_module_oop_remote_wrappers(export, node, parse_cache)
            if oop_w is not None:
                export.module_oop_remote_wrappers[node.id] = oop_w

    build_shared_global_map(export, parse_cache)

    for node in export.scripts:
        analysis, proto_events, mech = analyze_script(export, node, parse_cache)
        scripts[node.id] = analysis
        per_script_mech[node.id] = mech
        for ev in proto_events:
            all_proto[ev["remote"]].append(ev)
        for tag, line, api in mech["tags"]:
            mech_tags[tag].append({"script": node.id, "line": line, "api": api})
        for attr, line, api, owner_lbl, val_ty in mech["attributes"]:
            mech_attrs[attr].append({"script": node.id, "line": line, "api": api, "owner": owner_lbl, "valueType": val_ty})
        for key, line, src in mech["keybinds"]:
            mech_keys[key].append({"script": node.id, "line": line, "source": src})
        for api, line, label in mech["loops"]:
            mech_loops.append({"script": node.id, "line": line, "api": api, "label": label})
        for mid, line, api in mech["marketplaceIds"]:
            mech_market[mid].append({"script": node.id, "line": line, "api": api})
        for svc in sorted(mech["services"]):
            mech_services[svc].append(node.id)
        for sig, line in mech["gameplaySignals"]:
            mech_signals[sig].append({"script": node.id, "line": line})
        for target_mod, sym, line in mech["moduleCalls"]:
            all_module_calls.append({"source": node.id, "target": target_mod, "symbol": sym, "line": line})
        if mech["dataTable"] is not None:
            mech_tables.append({"id": node.id, "logicalPath": node.logical, "readableFile": node.readable, "isLibrary": _is_library_node(node), **mech["dataTable"]})
    parse_cache.clear()
    edges = []
    unresolved = []
    for ident, analysis in scripts.items():
        edges.extend(analysis["requires"] + analysis["remotes"])
        unresolved.extend(analysis["unresolved"])
        for dependency in analysis["requires"]:
            target = scripts.get(dependency["target"])
            if target is not None:
                target["requiredBy"].append(ident)
    for node in export.nodes.values():
        if node.cls in SCRIPTS and node.rojo is None:
            unresolved.append({"script": node.id, "kind": "source", "line": 0, "code": "",
                               "reason": node.error or "Script node has no rojoFile/source in this export"})
    for analysis in scripts.values():
        analysis["requiredBy"] = sorted(set(analysis["requiredBy"]))
    edges.sort(key=lambda item: (item["source"], item["line"], item["kind"], item["target"], item.get("api", "")))
    unresolved.sort(key=lambda item: (item["script"], item["line"], item["kind"], item["reason"]))
    all_module_calls.sort(key=lambda item: (item["target"], item["symbol"], item["source"], item["line"]))
    remote_users = collections.defaultdict(list)
    for edge in edges:
        if edge["kind"] == "remote":
            remote_users[edge["target"]].append(edge)
    have_server_scripts = any(node.cls == "Script" and not node.missing for node in export.scripts)

    # Index remotes by logical path & unique short name for optional [observed-runtime] spy / getconnections correlation.
    remote_by_path, remote_by_name = live_remote_lookup(
        (ident, node.logical, node.name) for ident, node in export.nodes.items() if node.cls in REMOTES)
    observed_by_remote = collections.defaultdict(list)
    seen_obs = collections.defaultdict(set)
    if spy_events:
        for ev in spy_events:
            matched = remote_by_path.get(ev["path"].lower())
            if matched is None and ev["name"]:
                cands = remote_by_name.get(ev["name"].lower(), [])
                if len(cands) == 1:
                    matched = cands[0]
            if matched is not None:
                sig = (ev["api"], ev["direction"], ev["args"], ev["caller"])
                if sig not in seen_obs[matched] and len(observed_by_remote[matched]) < 12:
                    seen_obs[matched].add(sig)
                    observed_by_remote[matched].append({
                        "api": ev["api"],
                        "direction": ev["direction"],
                        "args": ev["args"],
                        "argTypes": ev.get("argTypes", []),
                        "caller": ev["caller"],
                        "evidence": "observed-runtime",
                    })
    # Also fuse live `getconnections` snapshots captured in `gameContext.runtimeConnections`.
    live_ctx_raw = export.manifest.get("gameContext") if isinstance(export.manifest, dict) else None
    if isinstance(live_ctx_raw, dict) and isinstance(live_ctx_raw.get("runtimeConnections"), list):
        for conn in live_ctx_raw["runtimeConnections"]:
            if not isinstance(conn, dict):
                continue
            rpath = str(conn.get("remotePath") or "").replace(".", "/").strip("/")
            rname = rpath.split("/")[-1] if rpath else str(conn.get("remoteName") or "")
            matched = remote_by_path.get(rpath.lower())
            if matched is None and rname:
                cands = remote_by_name.get(rname.lower(), [])
                if len(cands) == 1:
                    matched = cands[0]
            if matched is not None:
                api_s = str(conn.get("signal") or "OnClientEvent") + ":Connect"
                caller_s = str(conn.get("script") or conn.get("source") or "")
                fn_s = str(conn.get("funcName") or "")
                line_s = conn.get("line")
                detail = f"{fn_s}" + (f":{line_s}" if line_s else "")
                if conn.get("constants"):
                    consts = ", ".join(str(c)[:24] for c in conn["constants"][:4])
                    detail = (detail + " " if detail else "") + f"consts=[{consts}]"
                dir_s = "local" if export.nodes[matched].cls.startswith("Bindable") else "server->client"
                sig = (api_s, dir_s, detail, caller_s)
                if sig not in seen_obs[matched] and len(observed_by_remote[matched]) < 16:
                    seen_obs[matched].add(sig)
                    observed_by_remote[matched].append({
                        "api": api_s,
                        "direction": dir_s,
                        "args": detail or "live connection",
                        "caller": caller_s,
                        "evidence": "observed-runtime",
                    })
    # Helper to match live Roblox FullName script/remote strings back to canonical graph IDs.
    script_by_path = {n.logical.lower(): n.id for n in export.scripts}

    def _resolve_live_script(raw_path: str):
        spath = str(raw_path or "").replace(".", "/").strip("/")
        if not spath:
            return None
        segs = tuple(p for p in spath.split("/") if p)
        norm_segs = normalize_player_segments(segs)
        candidates = ["/".join(norm_segs).lower(), spath.lower()]
        # Map runtime PlayerScripts / PlayerGui / Backpack / Character clones back to Starter* canonicals.
        if len(norm_segs) >= 3 and norm_segs[0] == "Players" and norm_segs[1] == "<LocalPlayer>":
            if norm_segs[2] == "PlayerScripts" and len(norm_segs) > 3:
                candidates.append("starterplayer/starterplayerscripts/" + "/".join(norm_segs[3:]).lower())
            elif norm_segs[2] == "PlayerGui" and len(norm_segs) > 3:
                candidates.append("startergui/" + "/".join(norm_segs[3:]).lower())
            elif norm_segs[2] == "Backpack" and len(norm_segs) > 3:
                candidates.append("starterpack/" + "/".join(norm_segs[3:]).lower())
        elif len(norm_segs) >= 3 and norm_segs[0] == "Workspace":
            candidates.append("starterplayer/startercharacterscripts/" + "/".join(norm_segs[2:]).lower())
        for cand in candidates:
            sid = script_by_path.get(cand)
            if sid is not None and sid in scripts:
                return clone_to_canonical.get(sid, sid)
        return None

    def _resolve_live_remote(rpath_raw: str, rname_raw: str):
        rpath = str(rpath_raw or "").replace(".", "/").strip("/")
        rname = rpath.split("/")[-1] if rpath else str(rname_raw or "")
        matched = remote_by_path.get(rpath.lower())
        if matched is None and rname:
            cands = remote_by_name.get(rname.lower(), [])
            if len(cands) == 1:
                matched = cands[0]
        return matched

    # Fuse live GC/upvalue remote bindings (`gameContext.runtimeRemoteBindings`) to break past
    # the static ceiling for dynamic-name or obfuscated scripts holding real live Remote instances.
    observed_upvalue_edges = 0
    existing_pairs = {(e["source"], e["target"]) for e in edges if e["kind"] == "remote"}
    if isinstance(live_ctx_raw, dict) and isinstance(live_ctx_raw.get("runtimeRemoteBindings"), list):
        for bind in live_ctx_raw["runtimeRemoteBindings"]:
            if not isinstance(bind, dict):
                continue
            matched = _resolve_live_remote(bind.get("remotePath"), bind.get("remoteName"))
            if matched is None:
                continue
            spath = str(bind.get("script") or "").replace(".", "/").strip("/")
            sid = _resolve_live_script(spath)
            fn_s = str(bind.get("funcName") or "")
            line_s = int(bind.get("line") or 0)
            has_send = bool(bind.get("hasSendApi"))
            api_s = "UpvalueSend" if has_send else "UpvalueRef"
            detail = f"upvalue({fn_s}:{line_s})" if fn_s else f"upvalue(L{line_s})"
            dir_s = "client->server" if not export.nodes[matched].cls.startswith("Bindable") else "local"
            caller_lbl = export.nodes[sid].logical if sid is not None else spath
            sig = (api_s, dir_s, detail, caller_lbl)
            if sig not in seen_obs[matched] and len(observed_by_remote[matched]) < 20:
                seen_obs[matched].add(sig)
                observed_by_remote[matched].append({
                    "api": api_s,
                    "direction": dir_s,
                    "args": detail,
                    "caller": caller_lbl,
                    "evidence": "observed-upvalue",
                })
            if sid is not None and sid in scripts and (sid, matched) not in existing_pairs:
                existing_pairs.add((sid, matched))
                upv_edge = {
                    "kind": "remote",
                    "source": sid,
                    "target": matched,
                    "line": line_s,
                    "code": detail,
                    "api": api_s,
                    "mode": "send" if has_send else "reference",
                    "direction": dir_s,
                    "evidence": "observed-upvalue",
                }
                edges.append(upv_edge)
                remote_users[matched].append(upv_edge)
                observed_upvalue_edges += 1

    # Fuse Wave 14 read-only GC Live Flow Verification (`gameContext.verifiedLiveFlows`):
    # Active triggers (Input/Loop/UIButton/Prompt `getconnections`) -> live Lua closures -> deep upvalue remotes.
    observed_live_flow_edges = 0
    live_by_script = collections.defaultdict(lambda: {"triggers": set(), "remotes": set(), "triggerKinds": set(), "hasSendApi": False})
    live_flows_items = []
    live_trigger_kind_counts = collections.Counter()
    seen_live_items = set()
    if isinstance(live_ctx_raw, dict) and isinstance(live_ctx_raw.get("verifiedLiveFlows"), list):
        for lf in live_ctx_raw["verifiedLiveFlows"]:
            if not isinstance(lf, dict):
                continue
            tkind = str(lf.get("triggerKind") or "Signal")
            trig = str(lf.get("trigger") or "").strip()
            if not trig:
                continue
            spath_raw = str(lf.get("script") or "").replace(".", "/").strip("/")
            sid = _resolve_live_script(spath_raw)
            fn_s = str(lf.get("funcName") or "")
            line_s = int(lf.get("line") or 0)
            has_send = bool(lf.get("hasSendApi"))
            consts = [str(c)[:36] for c in (lf.get("constants") or []) if isinstance(c, str)][:6]
            resolved_rems = []
            seen_rem_paths = set()
            for rrec in (lf.get("remotes") or []):
                if isinstance(rrec, str):
                    r_path_raw, r_name_raw = rrec, ""
                elif isinstance(rrec, dict):
                    r_path_raw, r_name_raw = rrec.get("path"), rrec.get("name")
                else:
                    continue
                rid = _resolve_live_remote(r_path_raw, r_name_raw)
                r_logical = export.nodes[rid].logical if rid is not None else str(r_path_raw or r_name_raw or "").replace(".", "/").strip("/")
                if r_logical and r_logical not in seen_rem_paths:
                    seen_rem_paths.add(r_logical)
                    resolved_rems.append(r_logical)
                if rid is not None:
                    dir_s = "client->server" if not export.nodes[rid].cls.startswith("Bindable") else "local"
                    api_s = "LiveTriggerSend" if has_send else "LiveTriggerRef"
                    caller_lbl = export.nodes[sid].logical if sid is not None else spath_raw
                    detail = f"{trig} ({fn_s}:{line_s})" if fn_s else f"{trig} (L{line_s})"
                    sig = (api_s, dir_s, detail, caller_lbl)
                    if sig not in seen_obs[rid] and len(observed_by_remote[rid]) < 24:
                        seen_obs[rid].add(sig)
                        observed_by_remote[rid].append({
                            "api": api_s,
                            "direction": dir_s,
                            "args": detail,
                            "caller": caller_lbl,
                            "evidence": "observed-live-flow",
                        })
                    if sid is not None and sid in scripts and (sid, rid) not in existing_pairs:
                        existing_pairs.add((sid, rid))
                        lf_edge = {
                            "kind": "remote",
                            "source": sid,
                            "target": rid,
                            "line": line_s,
                            "code": detail,
                            "api": api_s,
                            "mode": "send" if has_send else "reference",
                            "direction": dir_s,
                            "evidence": "observed-live-flow",
                        }
                        edges.append(lf_edge)
                        remote_users[rid].append(lf_edge)
                        observed_live_flow_edges += 1
            if sid is not None:
                info = live_by_script[sid]
                info["triggers"].add(trig)
                info["triggerKinds"].add(tkind)
                if has_send:
                    info["hasSendApi"] = True
                for r_logical in resolved_rems:
                    info["remotes"].add(r_logical)
            item_sig = (tkind, trig, sid or spath_raw, fn_s, line_s)
            if item_sig not in seen_live_items:
                seen_live_items.add(item_sig)
                live_trigger_kind_counts[tkind] += 1
                live_flows_items.append({
                    "triggerKind": tkind,
                    "trigger": trig,
                    "script": sid,
                    "scriptPath": export.nodes[sid].logical if sid is not None else (spath_raw or "[anonymous]"),
                    "readableFile": export.nodes[sid].readable if sid is not None else None,
                    "funcName": fn_s,
                    "line": line_s,
                    "remotes": sorted(resolved_rems)[:10],
                    "hasSendApi": has_send,
                    "constants": consts,
                })
    live_flows_items.sort(key=lambda x: (-(1 if x["remotes"] else 0), -(1 if x["hasSendApi"] else 0), x["triggerKind"], x["trigger"], x["scriptPath"], x["line"]))

    # Persisted live evidence (`gameContext.liveArgShapes`, types only): per remote and direction.
    # It never creates edges and never counts toward static resolution stats.
    live_shapes = {}
    if isinstance(live_ctx_raw, dict) and isinstance(live_ctx_raw.get("liveArgShapes"), list):
        live_shapes, _ = live_shape_map(live_ctx_raw["liveArgShapes"], remote_by_path, remote_by_name)
    # Runtime listener state (S->C): metadata only. The observation time is dropped so graph.json stays deterministic.
    live_listeners = {}
    if isinstance(live_ctx_raw, dict) and isinstance(live_ctx_raw.get("liveListenerState"), list):
        live_listeners = {k: {f: v for f, v in rec.items() if f != "at"}
                          for k, rec in live_listener_map(live_ctx_raw["liveListenerState"], remote_by_path, remote_by_name).items()}

    live_timing = {}
    if isinstance(live_ctx_raw, dict) and isinstance(live_ctx_raw.get("liveTiming"), list):
        live_timing = live_timing_map(live_ctx_raw["liveTiming"], remote_by_path, remote_by_name)
    remotes = []
    protocol = []
    pacing_remotes = paced_remotes = paced_sites = 0
    for ident in sorted(export.nodes):
        node = export.nodes[ident]
        if node.cls not in REMOTES:
            continue
        uses = remote_users[ident]
        is_inferred = node.status == "inferred-child"
        server_handlers = [edge for edge in uses if edge["mode"] in {"listen", "handler"} and edge["api"].startswith(("OnServerEvent", "OnServerInvoke"))]
        server = "local bindable; no client/server boundary" if node.cls.startswith("Bindable") else (
            "server: có handler trong source đã phân tích" if server_handlers else
            "server: chưa nối được handler; không kết luận là không có" if have_server_scripts else
            "server: không có source phía server được xác nhận trong bản export")
        rem_rec = {"id": ident, "senders": sorted({edge["source"] for edge in uses if edge["mode"] == "send"}),
                   "listeners": sorted({edge["source"] for edge in uses if edge["mode"] in {"listen", "handler"}}),
                   "references": sorted({edge["source"] for edge in uses if edge["mode"] == "reference"}), "server": server}
        if is_inferred:
            rem_rec["inferred"] = True
        remotes.append(rem_rec)
        # Deduplicate runtime-cloned scripts in PROTOCOL/GAME-BRAIN so GUI/character clones don't 2x inflate call counts.
        pevs = [ev for ev in sorted(all_proto.get(ident, []), key=lambda x: (x["script"], x["line"], x["api"])) if ev["script"] not in clone_set]
        if not pevs and all_proto.get(ident):
            pevs = sorted(all_proto.get(ident, []), key=lambda x: (x["script"], x["line"], x["api"]))
        obs = sorted(observed_by_remote.get(ident, []), key=lambda x: (x["api"], x["args"], x["caller"]))
        shape = live_shapes.get(ident)
        if pevs or obs or shape or live_timing.get(ident):
            commands = sorted({ev["command"] for ev in pevs if ev.get("command")})
            sends = [{"script": ev["script"], "line": ev["line"], "api": ev["api"], "direction": ev["direction"],
                      "argCount": ev.get("argCount", 0), "argShapes": ev.get("argShapes", []), "command": ev.get("command"),
                      "staticArgTypes": ev.get("staticArgTypes", []),
                      **({"staticArgVia": ev["staticArgVia"]} if ev.get("staticArgVia") else {}),
                      **({"pacing": ev["pacing"]} if ev.get("pacing") else {})}
                     for ev in pevs if ev["mode"] == "send"]
            listeners = [{"script": ev["script"], "line": ev["line"], "api": ev["api"], "direction": ev["direction"],
                          "params": ev.get("params"), "paramTypes": ev.get("paramTypes") or [],
                          **({"paramTypeVia": ev["paramTypeVia"]} if ev.get("paramTypeVia") else {})}
                         for ev in pevs if ev["mode"] in {"listen", "handler"}]
            entry_proto = {"id": ident, "logicalPath": node.logical, "className": node.cls,
                           "server": server, "commands": commands, "sends": sends, "listeners": listeners}
            if is_inferred:
                entry_proto["inferred"] = True
            client_pacing, pacing_truncated, paced_n, send_n = summarize_pacing(sends)
            if send_n:
                pacing_remotes += 1
            if client_pacing:
                entry_proto["clientPacing"] = client_pacing
                if pacing_truncated:
                    entry_proto["clientPacingTruncated"] = True
                paced_remotes += 1
                paced_sites += paced_n
            cs_static = [s["staticArgTypes"] for s in sends if s["direction"] == "client->server" and s.get("staticArgTypes")]
            if cs_static:
                merged = merge_slot_types(cs_static)
                if any(merged):
                    # Provenance: static data flow only; observed liveSpy types are kept separately and win in rendering.
                    entry_proto["inferredArgTypes"] = merged
                    entry_proto["argTypeProvenance"] = ARG_TYPE_PROVENANCE
                    # Per-slot source: "inferred-static:wrapper" only when no send site typed the slot directly.
                    cs_sites = [s for s in sends if s["direction"] == "client->server" and s.get("staticArgTypes")]
                    slot_src = []
                    for pos, t in enumerate(merged):
                        direct, vias = False, set()
                        for s in cs_sites:
                            if pos < len(s["staticArgTypes"]) and s["staticArgTypes"][pos]:
                                if pos < len(s.get("staticArgVia") or []) and s["staticArgVia"][pos]:
                                    vias.add(s["staticArgVia"][pos])
                                else:
                                    direct = True
                        slot_src.append(None if not t else ARG_TYPE_PROVENANCE if direct or not vias
                                        else f"{ARG_TYPE_PROVENANCE}:{sorted(vias)[0]}")
                    if any(x and ":" in x for x in slot_src):
                        entry_proto["argTypeSources"] = slot_src
            sc_static = [l["paramTypes"] for l in listeners
                         if l["direction"] == "server->client" and l["paramTypes"]]
            if sc_static:
                merged_sc = merge_slot_types(sc_static)
                if any(merged_sc):
                    # Usage-derived (handler body); observed liveSpy.observedListenerArgTypes still wins per slot.
                    entry_proto["inferredListenerArgTypes"] = merged_sc
                    entry_proto["listenerArgTypeProvenance"] = USAGE_PROVENANCE
                    sc_ls = [l for l in listeners if l["direction"] == "server->client" and l["paramTypes"]]
                    slot_src = []
                    for pos, t in enumerate(merged_sc):
                        direct = fwd = False
                        for l in sc_ls:
                            if pos < len(l["paramTypes"]) and l["paramTypes"][pos]:
                                if pos < len(l.get("paramTypeVia") or []) and l["paramTypeVia"][pos]:
                                    fwd = True
                                else:
                                    direct = True
                        slot_src.append(None if not t else USAGE_PROVENANCE if direct or not fwd
                                        else f"{USAGE_PROVENANCE}:{FORWARD_VIA}")
                    if any(x and ":" in x for x in slot_src):
                        entry_proto["listenerArgTypeSources"] = slot_src
            payload_keys = merge_payload_keys(pevs)
            if payload_keys:
                entry_proto["payloadKeys"] = payload_keys
            if obs:
                entry_proto["observedSamples"] = obs
                cs_obs = [o for o in obs if o.get("direction") == "client->server"]
                sc_obs = [o for o in obs if o.get("direction") == "server->client"]
                richest_types = max((o.get("argTypes") or [] for o in cs_obs), key=len, default=[])
                sample_args = next((o.get("args") for o in (cs_obs or obs) if o.get("args")), "")
                spy_callers = sorted({o["caller"] for o in obs if o.get("caller")})[:6]
                entry_proto["liveSpy"] = {
                    "count": len(obs),
                    "clientToServerCount": len(cs_obs),
                    "serverToClientCount": len(sc_obs),
                    "observedArgTypes": richest_types,
                    "sampleArgs": sample_args,
                    "callers": spy_callers,
                }
            if shape:
                fuse_live_shape(entry_proto, shape)
            if live_listeners.get(ident):
                fuse_live_listener(entry_proto, live_listeners[ident])
            if live_timing.get(ident):
                fuse_live_timing(entry_proto, live_timing[ident])
            protocol.append(entry_proto)
    c2s_slots = c2s_known = c2s_observed = c2s_static = c2s_wrapper = c2s_pusage = 0
    for p_entry in protocol:
        cs_arity = [min(8, int(s.get("argCount") or 0)) for s in p_entry["sends"] if s.get("direction") == "client->server"]
        if not cs_arity or not max(cs_arity):
            continue
        obs_types = (p_entry.get("liveSpy") or {}).get("observedArgTypes") or []
        inf_types = p_entry.get("inferredArgTypes") or []
        for pos in range(max(cs_arity)):
            c2s_slots += 1
            if pos < len(obs_types) and obs_types[pos]:
                c2s_observed += 1
                c2s_known += 1
            elif pos < len(inf_types) and inf_types[pos]:
                c2s_static += 1
                c2s_known += 1
                srcs = p_entry.get("argTypeSources") or []
                if pos < len(srcs) and srcs[pos] and srcs[pos].endswith(":" + WRAPPER_VIA):
                    c2s_wrapper += 1
                elif pos < len(srcs) and srcs[pos] and srcs[pos].endswith(":" + PARAM_USAGE_VIA):
                    c2s_pusage += 1
    c_to_s_arg_types = {"slots": c2s_slots, "known": c2s_known, "observed": c2s_observed, "inferredStatic": c2s_static, "inferredStaticWrapper": c2s_wrapper,
                       "inferredStaticParamUsage": c2s_pusage}
    s2c_slots = s2c_known = s2c_observed = s2c_usage = s2c_fwd = 0
    for p_entry in protocol:
        sc_arity = [len([n for n in (l.get("params") or []) if n != "..."][:8])
                    for l in p_entry["listeners"] if l.get("direction") == "server->client"]
        if not sc_arity or not max(sc_arity):
            continue
        obs_types = (p_entry.get("liveSpy") or {}).get("observedListenerArgTypes") or []
        inf_types = p_entry.get("inferredListenerArgTypes") or []
        for pos in range(max(sc_arity)):
            s2c_slots += 1
            if pos < len(obs_types) and obs_types[pos]:
                s2c_observed += 1
                s2c_known += 1
            elif pos < len(inf_types) and inf_types[pos]:
                s2c_usage += 1
                s2c_known += 1
                srcs = p_entry.get("listenerArgTypeSources") or []
                if pos < len(srcs) and srcs[pos] and srcs[pos].endswith(":" + FORWARD_VIA):
                    s2c_fwd += 1
    s_to_c_arg_types = {"slots": s2c_slots, "known": s2c_known, "observed": s2c_observed, "inferredUsage": s2c_usage, "inferredUsageForward": s2c_fwd}
    payload_key_remotes = {"cToS": sum(1 for p in protocol if "c2s" in (p.get("payloadKeys") or {})),
                           "sToC": sum(1 for p in protocol if "s2c" in (p.get("payloadKeys") or {}))}
    protocol.sort(key=lambda p: (-(len(p["sends"]) + len(p["listeners"]) + len(p.get("observedSamples", []))), p["logicalPath"], p["id"]))

    # Synthesize deduplicated per-script execution flows (Triggers/Inputs/Loops -> Remotes & Cross-Module Calls)
    # and cross-verify against live GC Trigger -> Closure -> Remote snapshots.
    flows = []
    flow_script_ids = set()
    verified_static_flows = 0
    runtime_only_flows = 0
    for node in export.scripts:
        if node.id in clone_set:
            continue
        m = per_script_mech[node.id]
        an = scripts[node.id]
        triggers = sorted({t[0] for t in m["triggers"]} | {k[0] for k in m["keybinds"] if k[0].startswith(("KeyCode.", "Action:", "UIS."))} | {l[0] for l in m["loops"]})
        rem_sent = sorted({export.nodes[e["target"]].logical for e in an["remotes"] if e["mode"] == "send"})
        rem_list = sorted({export.nodes[e["target"]].logical for e in an["remotes"] if e["mode"] in {"listen", "handler"}})
        mod_syms = sorted({f"{export.nodes[t].name}.{sym}" for t, sym, _ in m["moduleCalls"] if not _is_library_node(export.nodes[t])})
        attrs_t = sorted({a[0] for a in m["attributes"]})
        sigs_t = sorted({s[0] for s in m["gameplaySignals"]})
        if (triggers and (rem_sent or mod_syms or sigs_t)) or rem_sent:
            live_info = live_by_script.get(node.id)
            fl_entry = {
                "script": node.id,
                "logicalPath": node.logical,
                "readableFile": node.readable,
                "triggers": triggers[:12],
                "remotesSent": rem_sent[:12],
                "remotesListened": rem_list[:12],
                "moduleCalls": mod_syms[:12],
                "attributes": attrs_t[:10],
                "gameplaySignals": sigs_t[:10],
                "verification": "VERIFIED-LIVE" if live_info else "STATIC-ONLY",
            }
            if live_info:
                verified_static_flows += 1
                fl_entry["liveTriggers"] = sorted(live_info["triggers"])[:8]
                if live_info["remotes"]:
                    fl_entry["liveRemotes"] = sorted(live_info["remotes"])[:12]
                    merged_sent = sorted(set(rem_sent) | set(live_info["remotes"]))
                    fl_entry["remotesSent"] = merged_sent[:12]
            if clone_counts.get(node.id, 0) > 0:
                fl_entry["runtimeClones"] = clone_counts[node.id]
            flows.append(fl_entry)
            flow_script_ids.add(node.id)
    # Synthesize RUNTIME-ONLY flows for scripts connected to live triggers + remotes that static analysis missed.
    for sid in sorted(live_by_script):
        if sid in flow_script_ids or sid in clone_set or sid not in export.nodes:
            continue
        info = live_by_script[sid]
        if not info["remotes"] and not info["hasSendApi"]:
            continue
        node = export.nodes[sid]
        runtime_only_flows += 1
        fl_entry = {
            "script": sid,
            "logicalPath": node.logical,
            "readableFile": node.readable,
            "triggers": sorted(info["triggers"])[:12],
            "remotesSent": sorted(info["remotes"])[:12],
            "remotesListened": [],
            "moduleCalls": [],
            "attributes": [],
            "gameplaySignals": [],
            "verification": "RUNTIME-ONLY",
            "liveTriggers": sorted(info["triggers"])[:8],
            "liveRemotes": sorted(info["remotes"])[:12],
        }
        if clone_counts.get(sid, 0) > 0:
            fl_entry["runtimeClones"] = clone_counts[sid]
        flows.append(fl_entry)
    _ver_rank = {"VERIFIED-LIVE": 2, "RUNTIME-ONLY": 1, "STATIC-ONLY": 0}
    flows.sort(key=lambda f: (-(1 if (f["triggers"] and f["remotesSent"]) else 0), -_ver_rank.get(f.get("verification", "STATIC-ONLY"), 0), -(len(f["remotesSent"]) * 3 + len(f["triggers"]) + len(f["moduleCalls"])), f["logicalPath"]))
    verified_live_flows_summary = {
        "total": len(live_flows_items),
        "withRemotes": sum(1 for x in live_flows_items if x["remotes"]),
        "verifiedStaticFlows": verified_static_flows,
        "runtimeOnlyFlows": runtime_only_flows,
        "observedLiveFlowEdges": observed_live_flow_edges,
        "byTriggerKind": dict(sorted(live_trigger_kind_counts.items())),
        "items": live_flows_items[:120],
    }

    def identity(node):
        return {"id": node.id, "pathSegments": list(normalize_player_segments(node.segments)), "classPath": list(node.ancestry), "className": node.cls}

    hashes = {"format": FORMAT + "-hashes", "formatVersion": 1, "analyzerVersion": VERSION, "scripts": [], "remotes": []}
    for node in export.scripts:
        analysis = scripts[node.id]
        hashes["scripts"].append({**identity(node), "sha256": node.sha,
                                  "exports": sorted({item["name"] for item in analysis["exports"]}),
                                  "exportsKnown": analysis["exportsStatus"] in {"static-table", "non-table"}})
    for remote in remotes:
        node = export.nodes[remote["id"]]
        users = {json.dumps({"source": logical_key(export.nodes[edge["source"]]), "api": edge["api"], "mode": edge["mode"], "direction": edge["direction"]}, ensure_ascii=False, sort_keys=True) for edge in remote_users[node.id]}
        hashes["remotes"].append({**identity(node), "users": sorted(users)})
    stats = {"files": len(export.scripts), "availableSources": sum(not node.missing for node in export.scripts),
             "missingSources": sum(node.missing for node in export.nodes.values() if node.cls in SCRIPTS),
             "fullyParsedFiles": sum(item["parseStatus"] == "ok" for item in scripts.values()),
             "partialOrUnsupportedFiles": sum(item["parseStatus"] not in {"ok", "missing-source"} for item in scripts.values()),
             "runtimeClonesDeduped": len(clone_to_canonical),
             "liveEvidence": len(live_shapes),
             "liveListeners": len(live_listeners),
             "liveTiming": len(live_timing),
             "cToSArgTypes": c_to_s_arg_types,
             "sToCArgTypes": s_to_c_arg_types,
             "payloadKeyRemotes": payload_key_remotes,
             "pacing": {"remotes": pacing_remotes, "pacedRemotes": paced_remotes, "pacedSites": paced_sites}}
    for name, collection, field in (("require", "requires", "requireSites"), ("remote", "remotes", "remoteSites")):
        total = sum(item[field] for item in scripts.values())
        resolved = sum(len(item[collection]) for item in scripts.values())
        stats[name] = {"resolved": resolved, "total": total, "percent": round(100 * resolved / total, 2) if total else None}
    # Transparent breakdown of exact vs proxy vs inferred-child vs observed-upvalue, and network vs bindable.
    net_apis = ("FireServer", "InvokeServer", "FireClient", "FireAllClients", "InvokeClient", "OnClientEvent", "OnServerEvent", "OnClientInvoke", "OnServerInvoke")
    rem_exact = sum(1 for e in edges if e["kind"] == "remote" and e.get("evidence") in {"static-source", "static-shared-global", "static-proxy-registry", "static-dispatcher-wrapper", "static-knit-rpc", "static-oop-wrapper"})
    rem_proxy = sum(1 for e in edges if e["kind"] == "remote" and e.get("evidence") == "static-proxy-registry")
    rem_dispatcher = sum(1 for e in edges if e["kind"] == "remote" and e.get("evidence") == "static-dispatcher-wrapper")
    rem_knit = sum(1 for e in edges if e["kind"] == "remote" and e.get("evidence") == "static-knit-rpc")
    rem_oop = sum(1 for e in edges if e["kind"] == "remote" and e.get("evidence") == "static-oop-wrapper")
    rem_inferred = sum(1 for e in edges if e["kind"] == "remote" and e.get("evidence") in {"static-inferred-child", "static-proxy-inferred", "static-dispatcher-inferred", "static-oop-inferred"})
    net_res = sum(1 for e in edges if e["kind"] == "remote" and e.get("api", "").startswith(net_apis))
    net_unres = sum(1 for u in unresolved if u["kind"] == "remote" and u.get("reason", "").startswith(net_apis))
    bind_res = sum(1 for e in edges if e["kind"] == "remote" and e.get("evidence") not in {"observed-upvalue", "observed-live-flow"} and not e.get("api", "").startswith(net_apis))
    bind_unres = sum(1 for u in unresolved if u["kind"] == "remote" and not u.get("reason", "").startswith(net_apis))
    fam_by_evidence = {
        "static-knit-rpc": "Knit / Service-Proxy RPC", "static-oop-wrapper": "OOP Remote Wrapper",
        "static-dispatcher-wrapper": "Centralized Function Dispatcher", "static-dispatcher-inferred": "Centralized Function Dispatcher",
        "static-proxy-registry": "Metatable Proxy Registry", "static-proxy-inferred": "Metatable Proxy Registry",
        "static-source": "Direct Instance Remotes", "static-inferred-child": "Direct Instance Remotes",
        "static-shared-global": "Direct Instance Remotes",
    }
    fam_names = ("Centralized Function Dispatcher", "Direct Instance Remotes", "Knit / Service-Proxy RPC", "Local Bindable",
                 "Metatable Proxy Registry", "OOP Remote Wrapper", "unattributed")
    fam_res = dict.fromkeys(fam_names, 0)
    fam_unres = dict.fromkeys(fam_names, 0)
    for e in edges:
        if e["kind"] != "remote":
            continue
        ev = e.get("evidence")
        if ev in {"static-source", "static-inferred-child", "static-shared-global"} and not e.get("api", "").startswith(net_apis):
            fam_res["Local Bindable"] += 1
        elif ev in fam_by_evidence:
            fam_res[fam_by_evidence[ev]] += 1
    for u in unresolved:
        if u["kind"] == "remote":
            fam = u.get("family")
            fam_unres[fam if fam in fam_unres else "unattributed"] += 1
    by_family = {}
    for name in fam_names:
        tot = fam_res[name] + fam_unres[name]
        by_family[name] = {"resolved": fam_res[name], "unresolved": fam_unres[name],
                           "percent": round(100 * fam_res[name] / tot, 2) if tot else None}
    proxy_plumbing = sum(item.get("proxyWrapperSites", 0) for item in scripts.values())
    dead_inlined = sum(item.get("deadInlinedHelperSites", 0) for item in scripts.values())
    stats["remoteBreakdown"] = {
        "exact": rem_exact,
        "proxyExact": rem_proxy,
        "dispatcherExact": rem_dispatcher,
        "knitRpcExact": rem_knit,
        "oopWrapperExact": rem_oop,
        "inferred": rem_inferred,
        "proxyWrapperPlumbing": proxy_plumbing,
        "deadInlinedHelperSites": dead_inlined,
        "observedUpvalueEdges": observed_upvalue_edges,
        "observedLiveFlowEdges": observed_live_flow_edges,
        "network": {"resolved": net_res, "total": net_res + net_unres, "percent": round(100 * net_res / (net_res + net_unres), 2) if (net_res + net_unres) else None},
        "byFamily": by_family,
        "bindable": {"resolved": bind_res, "total": bind_res + bind_unres, "percent": round(100 * bind_res / (bind_res + bind_unres), 2) if (bind_res + bind_unres) else None},
    }
    nodes = []
    for node in sorted(export.nodes.values(), key=lambda node: node.id):
        nrec = {**identity(node), "parentId": node.parent, "name": node.name, "logicalPath": node.logical,
                "rojoFile": node.rojo.replace("\\", "/") if node.rojo else None, "readableFile": node.readable,
                "sourceMissing": node.missing, "status": node.status, "error": node.error}
        if node.status == "inferred-child":
            nrec["inferred"] = True
        if node.id in clone_to_canonical:
            nrec["runtimeCloneOf"] = clone_to_canonical[node.id]
        elif node.id in clone_counts:
            nrec["runtimeClones"] = clone_counts[node.id]
        nodes.append(nrec)
    hubs = compute_pagerank(export, scripts, clone_to_canonical)
    # Forward exports across single-hop barrel re-exports (`return require(target)`).
    for sid, sdata in scripts.items():
        if sdata.get("exportsStatus") == "re-export" and sdata.get("reexportOf") in scripts:
            seen_chain = {sid}
            cur = sdata["reexportOf"]
            while cur in scripts and scripts[cur].get("exportsStatus") == "re-export" and scripts[cur].get("reexportOf") not in seen_chain:
                seen_chain.add(cur)
                cur = scripts[cur]["reexportOf"]
            if cur in scripts and scripts[cur].get("exports"):
                sdata["exports"] = list(scripts[cur]["exports"])
    sem_bundle = aggregate_semantics(export, scripts, hubs, clone_to_canonical, _is_library_node)
    _skip = {sid for sid in scripts if sid in clone_set or _is_library_node(export.nodes[sid])}
    for _key, _value in (("appState", build_app_state(export, scripts, all_module_calls, _skip)),
                         ("playerData", build_player_data(export, scripts, _skip))):
        if _value:
            sem_bundle["stateBus"][_key] = _value  # app state stores (Rodux/Reflex/Charm) and player data sync (Profile/Replica)
    ui_map = build_ui_map(export, scripts, flows, sem_bundle["stateBus"], clone_to_canonical)
    action_map = build_actions(export, scripts, protocol, all_module_calls, clone_set, _is_library_node)
    mech_loops.sort(key=lambda x: (x["api"], export.nodes[x["script"]].logical, x["line"]))
    # Filter before ranking so copies cannot crowd distinct schemas out of the 24-table budget.
    mech_tables = [table for table in mech_tables if table["id"] not in clone_set]
    mech_tables.sort(key=lambda x: (x["isLibrary"], -x["entries"], x["logicalPath"], x["id"]))
    data_schemas = build_data_schemas(export, mech_tables)
    item_matrix = build_item_matrix(export, clone_set, _is_library_node)
    pitfalls_list = []
    for node in export.scripts:
        if node.id in clone_set or _is_library_node(node):
            continue
        pf = per_script_mech[node.id].get("pitfalls") or {}
        if pf.get("inPlaceMutations") or pf.get("frozenTables") or pf.get("antiTamper"):
            pitfalls_list.append({
                "id": node.id,
                "logicalPath": node.logical,
                "readableFile": node.readable,
                "inPlaceMutations": pf.get("inPlaceMutations", []),
                "frozenTables": pf.get("frozenTables", []),
                "antiTamper": pf.get("antiTamper", []),
            })
    pitfalls_list.sort(key=lambda p: (-(len(p["inPlaceMutations"]) * 2 + len(p["frozenTables"]) * 2 + len(p["antiTamper"])), p["logicalPath"]))
    mechanics = {
        "tags": {k: sorted(v, key=lambda x: (x["script"], x["line"], x["api"])) for k, v in sorted(mech_tags.items())},
        "attributes": {k: sorted(v, key=lambda x: (x["script"], x["line"], x["api"])) for k, v in sorted(mech_attrs.items())},
        "keybinds": {k: sorted(v, key=lambda x: (x["script"], x["line"], x["source"])) for k, v in sorted(mech_keys.items())},
        "loops": mech_loops,
        "marketplaceIds": {k: sorted(v, key=lambda x: (x["script"], x["line"], x["api"])) for k, v in sorted(mech_market.items())},
        "services": {k: sorted(set(v)) for k, v in sorted(mech_services.items())},
        "gameplaySignals": {k: sorted(v, key=lambda x: (x["script"], x["line"])) for k, v in sorted(mech_signals.items())},
        "dataTables": mech_tables,
        "gameContext": export.manifest.get("gameContext") if isinstance(export.manifest, dict) else None,
    }
    interaction_surface = build_interaction_surface(
        export,
        protocol,
        mechanics,
        sem_bundle["stateBus"],
        pitfalls_list[:80],
        sem_bundle.get("physicsMutators") or [],
        scripts,
        clone_set,
    )
    net_arch = detect_network_architecture(export, edges, unresolved, stats)
    packet_table = extract_packets(export)
    anti_cheat = build_anti_cheat_map(export)
    animation_hooks = build_animation_hooks(export)
    keybinds = build_keybinds(export, scripts)
    prompts = build_prompts(export, scripts)
    interaction_surface["keybindCount"] = len(keybinds["rows"])
    domain_counts = {}
    for _item in scripts.values():
        _ctx = _item.get("executionContext") or "unknown"
        domain_counts[_ctx] = domain_counts.get(_ctx, 0) + 1
    graph = {"format": FORMAT, "formatVersion": 1, "analyzerVersion": VERSION, "sourceSchemaVersion": 2,
             "headerLines": HEADER_LINES, "nodes": nodes, "scripts": scripts, "edges": edges,
             "remotes": remotes, "protocol": protocol, "hubs": hubs, "mechanics": mechanics,
             "stateBus": sem_bundle["stateBus"], "classes": sem_bundle["classes"],
             "assetXrefs": sem_bundle["assetXrefs"], "decompileHealth": sem_bundle["decompileHealth"],
             "physicsMutators": sem_bundle.get("physicsMutators") or [],
             "interactionSurface": interaction_surface,
             "networkArchitecture": net_arch,
             "packets": packet_table["packets"], "packetEdges": packet_table["packetEdges"],
             "packetNote": packet_table["note"],
             "antiCheat": anti_cheat, "animationHooks": animation_hooks, "keybinds": keybinds, "prompts": prompts, "executionDomains": dict(sorted(domain_counts.items())),
             "uiMap": ui_map, "actionMap": action_map, "dataSchemas": data_schemas, "itemMatrix": item_matrix, "pitfalls": pitfalls_list[:80],
             "moduleCalls": all_module_calls, "flows": flows,
             "verifiedLiveFlows": verified_live_flows_summary,
             "dedup": {"runtimeClones": len(clone_to_canonical), "canonicalMap": clone_to_canonical},
             "unresolved": unresolved, "stats": stats, "watch": watch,
             "comparisonProvided": previous is not None,
             "limitations": ["Static source references are not runtime observations.",
                             "Dynamic paths, reassigned bindings, missing source and unsupported syntax remain unresolved.",
                             "Client exports do not establish unseen server handlers.",
                             "Sequential export IDs are not cross-snapshot identities.",
                             "Markdown budgets are measured in UTF-8 bytes, not exact model tokens."]}
    graph["changes"] = compare(hashes, previous, watch)
    graph["libraries"] = summarize_libraries(export, scripts)
    graph["areas"] = build_areas(graph, graph["libraries"])
    return graph, hashes


