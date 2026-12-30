"""Semantic architecture extraction inspired by IDA XREFs, Il2CppDumper, and Hex-Rays.

Extracts from decompiled Luau source (without executing code):
- Reactive State Bus XREFs (Attributes & CollectionService Tags: Writers vs Readers vs Listeners)
- OOP Class & Metatable Catalog (class name, __type, constructor, methods, fields, inheritance)
- Asset-ID XREFs (`rbxassetid://...` mapped to script, line, and field/context)
- Decompile Provenance & Readability Health (per-script provenance, anonymous var density, score)
"""
from __future__ import annotations
import bisect
from collections import defaultdict
import re
from .model import is_roblox_core_segments, source_lines

_ANON_LOCAL_RE = re.compile(r"\blocal\s+(?:v_u_\d+|p_u_\d+|var_?\d+|arg_?\d+|upval_?\d+|L_\d+_|l_\d+|v\d+|u\d+|p\d+)\b")
_LOCAL_IDENT_RE = re.compile(r"\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_PHYSICS_PROP_WRITE_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_.]*)\.(WalkSpeed|JumpPower|JumpHeight|HipHeight|AutoRotate|PlatformStand|FieldOfView|CameraType|CameraSubject|AssemblyLinearVelocity|AssemblyAngularVelocity)\s*(?:\+|-|\*|/)?="
)
_PHYSICS_CFRAME_WRITE_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_.]*(?:Camera|CurrentCamera|HumanoidRootPart|PrimaryPart|RootPart|Torso))\.(CFrame)\s*="
)
_PHYSICS_PROP_READ_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_.]*)\.(WalkSpeed|JumpPower|JumpHeight|HipHeight|AutoRotate|PlatformStand|FieldOfView|CameraType|AssemblyLinearVelocity)\b(?!\s*(?:\+|-|\*|/)?=)"
)


def _newline_offsets(text: str) -> list[int]:
    """Offsets of every "\\n" in text, built once so line lookups are O(log N)."""
    offsets = []
    find = text.find
    pos = find("\n")
    while pos != -1:
        offsets.append(pos)
        pos = find("\n", pos + 1)
    return offsets


def _line_at(newline_offsets: list[int], pos: int) -> int:
    """1-based line of character position pos; equal to text.count("\\n", 0, pos) + 1."""
    return bisect.bisect_left(newline_offsets, pos) + 1


def _is_hex_hash_ident(name: str) -> bool:
    body = name[1:] if name.startswith("_") else name
    if len(body) >= 18 and body[1] == "_":
        body = body[2:]
    if len(body) < 16 or not all(ch in "0123456789abcdefABCDEF" for ch in body):
        return False
    digits = sum(1 for ch in body if ch.isdigit())
    letters = len(body) - digits
    return digits >= 3 and letters >= 3


def _is_anon_or_hashed_ident(name: str) -> bool:
    return bool(_ANON_LOCAL_RE.match(f"local {name}")) or _is_hex_hash_ident(name)

_ATTR_CALL_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_.]*)\s*:\s*(SetAttribute|GetAttribute|GetAttributeChangedSignal)\s*\(\s*[\"']([^\"'\r\n]{1,64})[\"'](?:\s*,\s*([^)\r\n]{1,48}))?"
)


def _classify_attr_owner_text(raw_owner: str) -> str:
    tok = raw_owner.strip()
    leaf = tok.split(".")[-1]
    low = leaf.lower()
    if leaf in {"LocalPlayer", "Character", "Humanoid", "ReplicatedStorage", "Workspace", "Players"}:
        return leaf
    if low in {"lp", "localplayer"}:
        return "LocalPlayer"
    if "char" in low:
        return "Character"
    if low in {"plr", "player"} or "player" in low:
        return "Player"
    if low in {"rs", "replicatedstorage"}:
        return "ReplicatedStorage"
    if low in {"ws", "workspace"}:
        return "Workspace"
    if "hum" in low:
        return "Humanoid"
    if "part" in low or "hit" in low or "basepart" in low:
        return "Instance(Part)"
    if "model" in low or "rig" in low or "mob" in low or "enemy" in low:
        return "Instance(Model)"
    if "tool" in low or "gun" in low or "weapon" in low:
        return "Instance(Tool)"
    if "prompt" in low:
        return "ProximityPrompt"
    if "gui" in low or "frame" in low or "btn" in low or "button" in low:
        return "GuiObject"
    return "Instance"


def _classify_attr_val_text(raw_val: str | None) -> str | None:
    if not raw_val:
        return None
    s = raw_val.strip()
    if s in {"true", "false"}:
        return "boolean"
    if s == "nil":
        return None
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return "string"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return "number"
    for ctor in ("Vector3", "Vector2", "CFrame", "Color3", "UDim2", "BrickColor"):
        if s.startswith(ctor + "."):
            return ctor
    return None
_TAG_CALL_RE = re.compile(
    r":\s*(AddTag|RemoveTag|HasTag|GetTagged|GetInstanceAddedSignal|GetInstanceRemovedSignal)\s*\(([^)\r\n]{1,160})\)"
)
_QUOTED_STR_RE = re.compile(r"[\"']([^\"'\r\n]{1,64})[\"']")
_ASSET_ID_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*[\"'](rbxassetid://\d+)[\"']|[\"'](rbxassetid://\d+)[\"']")

# OOP Class patterns: `local C = {}; C.__index = C` or `C.__index = C` + `setmetatable(..., C)`
_CLASS_INDEX_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.__index\s*=\s*\1\b")
_CLASS_TYPE_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.(?:__type|ClassName)\s*=\s*[\"']([^\"'\r\n]{1,48})[\"']")
_CLASS_INHERIT_RE = re.compile(r"setmetatable\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*(?:\{\s*__index\s*=\s*)?([A-Za-z_][A-Za-z0-9_]*)")
_CLASS_METHOD_RE = re.compile(
    r"\bfunction\s+([A-Za-z_][A-Za-z0-9_]*)([.:])([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)\r\n]{0,120})\)"
)
_SETMETATABLE_OPEN_RE = re.compile(r"setmetatable\s*\(\s*\{")
_SETMETATABLE_TAIL_RE = re.compile(r"\s*,\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)")
_FIELD_KEY_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=")


def _extract_setmetatable_fields(text: str, class_vars: dict) -> None:
    """Brace-balanced extractor for `setmetatable({ Field = ..., Sub = {} }, ClassVar)`."""
    for m in _SETMETATABLE_OPEN_RE.finditer(text):
        start = m.end()
        depth = 1
        i = start
        limit = min(len(text), start + 1200)
        top_level_chars = []
        while i < limit and depth > 0:
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            elif depth == 1:
                top_level_chars.append(ch)
            i += 1
        if depth != 0:
            continue
        tail = _SETMETATABLE_TAIL_RE.match(text, i + 1)
        if not tail:
            continue
        mt = tail.group(1)
        if mt in class_vars:
            top_body = "".join(top_level_chars)
            for fm in _FIELD_KEY_RE.finditer(top_body):
                fname = fm.group(1)
                if fname not in {"__index", "__newindex"}:
                    class_vars[mt]["fields"].add(fname)

_ATTR_ROLE = {
    "SetAttribute": "write",
    "GetAttribute": "read",
    "GetAttributeChangedSignal": "listen",
}
_TAG_ROLE = {
    "AddTag": "write",
    "RemoveTag": "write",
    "HasTag": "read",
    "GetTagged": "read",
    "GetInstanceAddedSignal": "listen",
    "GetInstanceRemovedSignal": "listen",
}


def detect_provenance(text: str, missing: bool) -> str:
    if missing:
        return "missing-source"
    # Only leading Luau comments carry provenance. Strings may quote exporter diagnostics.
    prefix = text[:600].lstrip("\ufeff")
    pos = 0
    while pos < len(prefix):
        if prefix[pos].isspace():
            pos += 1
            continue
        if not prefix.startswith("--", pos):
            break
        block = re.match(r"\[(=*)\[", prefix[pos + 2:])
        if block:
            closing = "]" + block[1] + "]"
            end = prefix.find(closing, pos + 2 + block.end())
            pos = len(prefix) if end < 0 else end + len(closing)
        else:
            end = prefix.find("\n", pos)
            pos = len(prefix) if end < 0 else end + 1
    head = prefix[:pos]
    if "Pass 4 Disassembler" in head or "Potassium Bytecode Intelligence Fallback" in head:
        return "pass4-bytecode-disasm"
    if "Decompiled with Tovek" in head or "Tovek" in head:
        return "tovek"
    if "Decompiled with Potassium" in head:
        return "native-potassium"
    if "Decompiled with Medal" in head:
        return "medal"
    if "Decompiled with Konstant" in head:
        return "konstant"
    if "Decompiled with Oracle" in head:
        return "oracle"
    if "Source unavailable in export" in head or "DECOMPILE FAILED" in head or not text.strip():
        return "missing-source"
    if "-- Decompiled" in head:
        return "external-decompiler"
    return "clean-or-studio"


def compute_readability(provenance: str, line_count: int, anon_locals: int) -> int:
    if provenance == "missing-source" or line_count == 0:
        return 0
    if provenance == "pass4-bytecode-disasm":
        return 35
    density = anon_locals / (max(line_count, 10) / 10.0)
    penalty = min(55.0, density * 14.0)
    return int(max(30, min(100, round(100.0 - penalty))))


def script_context(node) -> str:
    if node.cls == "LocalScript":
        return "client"
    if node.cls == "Script":
        return "server"
    top = node.segments[0] if node.segments else ""
    if top in {"ServerScriptService", "ServerStorage"}:
        return "server"
    if top in {"StarterPlayer", "StarterGui", "StarterPack", "ReplicatedFirst", "Players"}:
        return "client"
    return "shared"


def extract_script_semantics(node) -> dict:
    """Fast per-script semantic extraction (cached by source hash and availability)."""
    text = node.text or ""
    lines = source_lines(text)
    line_count = len(lines)
    provenance = detect_provenance(text, node.missing)
    anon_locals = 0
    if text:
        for lm in _LOCAL_IDENT_RE.finditer(text):
            if _is_anon_or_hashed_ident(lm.group(1)):
                anon_locals += 1
    readability = compute_readability(provenance, line_count, anon_locals)
    is_stub = node.missing or provenance == "missing-source" or (line_count <= 3 and "return {}" in text)

    attr_ops = []
    tag_ops = []
    asset_refs = []
    physics_ops = []
    _PHYS_KEYWORDS = ("WalkSpeed", "JumpPower", "JumpHeight", "HipHeight", "AutoRotate", "PlatformStand", "FieldOfView", "CameraType", "CameraSubject", "AssemblyLinearVelocity", "AssemblyAngularVelocity", "CFrame")
    if not node.missing and text:
        for lineno, line in enumerate(lines, 1):
            if "Attribute" in line:
                for m in _ATTR_CALL_RE.finditer(line):
                    raw_owner, api, key, raw_val = m.group(1), m.group(2), m.group(3), m.group(4)
                    attr_ops.append({
                        "key": key,
                        "api": api,
                        "role": _ATTR_ROLE[api],
                        "line": lineno,
                        "owner": _classify_attr_owner_text(raw_owner),
                        "valueType": _classify_attr_val_text(raw_val) if api == "SetAttribute" else None,
                    })
            if "Tag" in line or "GetInstanceAddedSignal" in line or "GetInstanceRemovedSignal" in line:
                for m in _TAG_CALL_RE.finditer(line):
                    api, raw_args = m.group(1), m.group(2)
                    # For AddTag/RemoveTag/HasTag(inst, "Tag"), the string literal is the tag name
                    strs = _QUOTED_STR_RE.findall(raw_args)
                    if strs:
                        tag_name = strs[-1] if api in {"AddTag", "RemoveTag", "HasTag"} else strs[0]
                        tag_ops.append({"key": tag_name, "api": api, "role": _TAG_ROLE[api], "line": lineno})
            if "rbxassetid://" in line and len(asset_refs) < 40:
                for m in _ASSET_ID_RE.finditer(line):
                    ctx = m.group(1) or ""
                    aid = m.group(2) or m.group(3)
                    if aid:
                        asset_refs.append({"assetId": aid, "line": lineno, "context": ctx})
            if len(physics_ops) < 80 and any(k in line for k in _PHYS_KEYWORDS):
                for m in _PHYSICS_PROP_WRITE_RE.finditer(line):
                    physics_ops.append({"prop": m.group(2), "target": m.group(1).split(".")[-1], "role": "write", "line": lineno})
                for m in _PHYSICS_CFRAME_WRITE_RE.finditer(line):
                    owner_leaf = m.group(1).split(".")[-1]
                    prop_label = "Camera.CFrame" if "Camera" in owner_leaf else "RootPart.CFrame"
                    physics_ops.append({"prop": prop_label, "target": owner_leaf, "role": "write", "line": lineno})
                for m in _PHYSICS_PROP_READ_RE.finditer(line):
                    physics_ops.append({"prop": m.group(2), "target": m.group(1).split(".")[-1], "role": "read", "line": lineno})

    # OOP Class extraction
    classes = []
    if not node.missing and ".__index" in text:
        class_vars = {}
        newline_offsets = _newline_offsets(text)
        for m in _CLASS_INDEX_RE.finditer(text):
            cvar = m.group(1)
            if cvar not in class_vars:
                lineno = _line_at(newline_offsets, m.start())
                class_vars[cvar] = {
                    "varName": cvar,
                    "typeName": None,
                    "line": lineno,
                    "inherits": None,
                    "constructors": [],
                    "methods": [],
                    "fields": set(),
                }
        if class_vars:
            for m in _CLASS_TYPE_RE.finditer(text):
                if m.group(1) in class_vars:
                    class_vars[m.group(1)]["typeName"] = m.group(2)
            for m in _CLASS_INHERIT_RE.finditer(text):
                child_v, parent_v = m.group(1), m.group(2)
                if child_v in class_vars and parent_v != child_v:
                    class_vars[child_v]["inherits"] = parent_v
            for m in _CLASS_METHOD_RE.finditer(text):
                owner, sep, mname, params = m.group(1), m.group(2), m.group(3), m.group(4).strip()
                if owner in class_vars:
                    lineno = _line_at(newline_offsets, m.start())
                    entry = {"name": mname, "sep": sep, "params": params, "line": lineno}
                    if mname.lower() in {"new", "create", "init", "construct"}:
                        class_vars[owner]["constructors"].append(entry)
                    else:
                        class_vars[owner]["methods"].append(entry)
            _extract_setmetatable_fields(text, class_vars)
            for cvar, info in sorted(class_vars.items(), key=lambda kv: kv[1]["line"]):
                is_anon = _is_anon_or_hashed_ident(cvar)
                display = info["typeName"] or (node.name if is_anon else cvar)
                classes.append({
                    "name": display,
                    "varName": cvar,
                    "isHashedVar": is_anon,
                    "typeName": info["typeName"],
                    "line": info["line"],
                    "inherits": info["inherits"],
                    "constructors": info["constructors"][:4],
                    "methods": info["methods"][:40],
                    "fields": sorted(info["fields"])[:30],
                })

    return {
        "health": {
            "provenance": provenance,
            "lineCount": line_count,
            "anonLocals": anon_locals,
            "readabilityScore": readability,
            "isStub": is_stub,
        },
        "attrOps": attr_ops,
        "tagOps": tag_ops,
        "assetRefs": asset_refs,
        "physicsOps": physics_ops,
        "classes": classes,
    }


def aggregate_semantics(export, scripts_map, hubs, clone_to_canonical, is_library_fn):
    """Aggregate per-script semantic extractions into workspace-wide XREFs & Health."""
    clone_set = set(clone_to_canonical.keys())
    hub_rank = {h["id"]: (idx + 1, h.get("score", 0.0), h.get("inDegree", 0)) for idx, h in enumerate(hubs)}

    sem_cache = {}
    attr_bus = defaultdict(lambda: {"writers": [], "readers": [], "listeners": [], "owners": defaultdict(int), "valueTypes": defaultdict(int)})
    tag_bus = defaultdict(lambda: {"writers": [], "readers": [], "listeners": []})
    physics_bus = defaultdict(lambda: {"writes": [], "reads": []})
    all_classes = []
    asset_xrefs = defaultdict(list)

    # Runtime attribute owner/type enrichment from live gameContext snapshot (if present)
    live_ctx = export.manifest.get("gameContext") if isinstance(export.manifest, dict) else None
    runtime_attr_meta = {}
    if isinstance(live_ctx, dict):
        for ctx_key, owner_name in (
            ("replicatedStorageAttributes", "ReplicatedStorage"),
            ("workspaceAttributes", "Workspace"),
            ("playersAttributes", "Players"),
            ("playerAttributes", "LocalPlayer"),
            ("characterAttributes", "Character"),
        ):
            amap = live_ctx.get(ctx_key)
            if isinstance(amap, dict):
                for ak, av in amap.items():
                    ty = "boolean" if isinstance(av, bool) else ("number" if isinstance(av, (int, float)) else ("string" if isinstance(av, str) else None))
                    runtime_attr_meta[ak] = (owner_name, ty)

    provenance_counts = defaultdict(int)
    total_anon = 0
    score_sum = 0
    scored_files = 0
    non_fallback_score = 0
    src_score_sum = 0
    src_files = 0
    low_readability = []
    missing_or_fallback = []
    per_script_health = {}
    rt_scored = 0
    rt_exact = 0
    rt_score_sum = 0.0
    rt_fn_exact = 0
    rt_fn_total = 0
    rt_conf = defaultdict(int)

    for node in export.scripts:
        # Failed exports may contain the same bytes as a valid script.
        cache_key = (node.sha, node.missing)
        if cache_key not in sem_cache:
            sem_cache[cache_key] = extract_script_semantics(node)
        sem = sem_cache[cache_key]
        h = sem["health"]
        ctx = script_context(node)
        is_lib = is_library_fn(node)
        h_entry = {**h, "context": ctx, "isLibrary": is_lib}
        if isinstance(node.roundtrip, dict):
            h_entry["roundTrip"] = node.roundtrip
        per_script_health[node.id] = h_entry

        if node.id in clone_set:
            continue

        if isinstance(node.roundtrip, dict):
            rt_scored += 1
            rt_score_sum += float(node.roundtrip["score"])
            if float(node.roundtrip["score"]) >= 1.0:
                rt_exact += 1
            rt_conf[node.roundtrip["confidence"]] += 1
            rt_fn_exact += int(node.roundtrip.get("functionsExact", 0))
            rt_fn_total += int(node.roundtrip.get("functionsTotal", 0))

        provenance_counts[h["provenance"]] += 1
        total_anon += h["anonLocals"]
        score_sum += h["readabilityScore"]
        scored_files += 1
        if h["provenance"] != "missing-source":
            src_score_sum += h["readabilityScore"]
            src_files += 1

        if h["provenance"] not in {"missing-source", "pass4-bytecode-disasm"}:
            non_fallback_score += h["readabilityScore"]

        rank_idx, pr_score, in_deg = hub_rank.get(node.id, (9999, 0.0, 0))
        if h["provenance"] in {"missing-source", "pass4-bytecode-disasm"}:
            missing_or_fallback.append({
                "id": node.id,
                "logicalPath": node.logical,
                "readableFile": node.readable,
                "provenance": h["provenance"],
                "context": ctx,
                "inDegree": in_deg,
                "hubRank": rank_idx if rank_idx < 9999 else None,
            })
        elif not is_lib and h["readabilityScore"] < 75 and h["lineCount"] >= 30:
            low_readability.append({
                "id": node.id,
                "logicalPath": node.logical,
                "readableFile": node.readable,
                "readabilityScore": h["readabilityScore"],
                "anonLocals": h["anonLocals"],
                "lineCount": h["lineCount"],
                "provenance": h["provenance"],
                "inDegree": in_deg,
                "hubRank": rank_idx if rank_idx < 9999 else None,
            })

        role_bucket = {"write": "writers", "read": "readers", "listen": "listeners"}
        seen_attr = set()
        for op in sem["attrOps"]:
            sig = (op["key"], op["role"], op["line"])
            if sig in seen_attr:
                continue
            seen_attr.add(sig)
            bucket = attr_bus[op["key"]]
            bucket[role_bucket[op["role"]]].append({
                "script": node.id,
                "logicalPath": node.logical,
                "context": ctx,
                "api": op["api"],
                "line": op["line"],
                "owner": op.get("owner") or "Instance",
            })
            ow = op.get("owner")
            if ow and ow != "Instance":
                bucket["owners"][ow] += 1
            vt = op.get("valueType")
            if vt:
                bucket["valueTypes"][vt] += 1

        seen_tag = set()
        for op in sem["tagOps"]:
            sig = (op["key"], op["role"], op["line"])
            if sig in seen_tag:
                continue
            seen_tag.add(sig)
            tag_bus[op["key"]][role_bucket[op["role"]]].append({
                "script": node.id,
                "logicalPath": node.logical,
                "context": ctx,
                "api": op["api"],
                "line": op["line"],
            })

        # Tag-bound components (analyzer + knowledge.py): the class that runs for every instance with the tag.
        for bound in (scripts_map.get(node.id) or {}).get("tagComponents") or ():
            sig = (bound["tag"], "listen", bound["line"])
            if sig in seen_tag:
                continue
            seen_tag.add(sig)
            hit = {"script": node.id, "logicalPath": node.logical, "context": ctx, "api": bound["framework"],
                   "line": bound["line"], "component": bound["component"]}
            if bound.get("componentScript") in export.nodes:
                hit["componentScript"] = export.nodes[bound["componentScript"]].logical
            tag_bus[bound["tag"]]["listeners"].append(hit)

        for aref in sem["assetRefs"]:
            if len(asset_xrefs[aref["assetId"]]) < 12:
                asset_xrefs[aref["assetId"]].append({
                    "script": node.id,
                    "logicalPath": node.logical,
                    "line": aref["line"],
                    "context": aref["context"],
                })

        # Classes with caller enrichment (`requiredBy` of defining ModuleScript)
        req_by = scripts_map.get(node.id, {}).get("requiredBy", [])
        instantiators = [export.nodes[rid].logical for rid in req_by if rid not in clone_set][:12]
        is_core = is_roblox_core_segments(node.segments)
        seen_phys = set()
        for pop in sem.get("physicsOps", []):
            psig = (pop["prop"], pop["role"], pop["line"])
            if psig in seen_phys:
                continue
            seen_phys.add(psig)
            bucket = physics_bus[pop["prop"]]["writes" if pop["role"] == "write" else "reads"]
            bucket.append({
                "script": node.id,
                "logicalPath": node.logical,
                "readableFile": node.readable,
                "line": pop["line"],
                "target": pop["target"],
                "context": ctx,
                "isRobloxCore": is_core,
                "isLibrary": is_lib,
            })
        for cls in sem["classes"]:
            display_name = cls["typeName"] or (node.name if cls.get("isHashedVar") else cls["name"])
            all_classes.append({
                **cls,
                "name": display_name,
                "script": node.id,
                "logicalPath": node.logical,
                "readableFile": node.readable,
                "context": ctx,
                "isLibrary": is_lib,
                "isRobloxCore": is_core,
                "requiredByCount": len(req_by),
                "requiredBySample": instantiators,
            })

    def finalize_bus(raw_bus, include_owner=False):
        out = []
        for key, roles in raw_bus.items():
            for r in ("writers", "readers", "listeners"):
                roles[r].sort(key=lambda x: (x["logicalPath"], x["line"]))
            scripts_involved = {
                x["script"] for r in ("writers", "readers", "listeners") for x in roles[r]
            }
            cross_script = len(scripts_involved) >= 2 and bool(roles["writers"]) and bool(roles["readers"] or roles["listeners"])
            rec = {
                "key": key,
                "scriptCount": len(scripts_involved),
                "crossScriptBus": cross_script,
                "writerCount": len(roles["writers"]),
                "readerCount": len(roles["readers"]),
                "listenerCount": len(roles["listeners"]),
                "writers": roles["writers"][:24],
                "readers": roles["readers"][:24],
                "listeners": roles["listeners"][:24],
            }
            if include_owner:
                rt = runtime_attr_meta.get(key)
                owners_map = roles.get("owners") or {}
                types_map = roles.get("valueTypes") or {}
                if rt:
                    rec["owner"] = rt[0]
                    rec["ownerSource"] = "runtime"
                    if rt[1]:
                        rec["valueType"] = rt[1]
                elif owners_map:
                    rec["owner"] = sorted(owners_map.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
                    rec["ownerSource"] = "static"
                else:
                    rec["owner"] = "Instance"
                    rec["ownerSource"] = "unknown"
                if "valueType" not in rec and types_map:
                    rec["valueType"] = sorted(types_map.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            out.append(rec)
        out.sort(key=lambda x: (not x["crossScriptBus"], -x["scriptCount"], -(x["writerCount"] + x["listenerCount"] + x["readerCount"]), x["key"]))
        return out

    all_classes.sort(key=lambda c: (c["isLibrary"] or c.get("isRobloxCore", False), -c["requiredByCount"], -len(c["methods"]), c["name"], c["logicalPath"]))
    low_readability.sort(key=lambda x: (-x["inDegree"], x["readabilityScore"], -x["anonLocals"], x["logicalPath"]))
    missing_or_fallback.sort(key=lambda x: (-x["inDegree"], x["logicalPath"]))

    top_assets = [
        {"assetId": aid, "refCount": len(refs), "refs": refs}
        for aid, refs in sorted(asset_xrefs.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:150]
    ]

    state_bus = {
        "attributes": finalize_bus(attr_bus, include_owner=True),
        "tags": finalize_bus(tag_bus, include_owner=False),
    }
    non_fallback = scored_files - len(missing_or_fallback)
    decompile_health = {
        "uniqueScripts": scored_files,
        "provenanceCounts": dict(sorted(provenance_counts.items())),
        "averageReadability": round(score_sum / scored_files, 1) if scored_files else 0.0,
        "decompiledReadability": round(src_score_sum / src_files, 1) if src_files else 0.0,
        "sourceCoverage": round(100 * src_files / scored_files, 1) if scored_files else 0.0,
        "missingSourceCount": scored_files - src_files,
        "nonFallbackSourceCount": non_fallback,
        "nonFallbackCoverage": round(100 * non_fallback / scored_files, 1) if scored_files else None,
        "nonFallbackReadability": round(non_fallback_score / non_fallback, 1) if non_fallback else None,
        "totalAnonLocals": total_anon,
        "missingOrFallbackCount": len(missing_or_fallback),
        "missingOrFallback": missing_or_fallback[:60],
        "lowReadabilityCriticalCount": len(low_readability),
        "lowReadabilityCritical": low_readability[:40],
        "perScript": per_script_health,
    }
    if rt_scored:
        decompile_health["roundTrip"] = {
            "scoredScripts": rt_scored,
            "exactScripts": rt_exact,
            "meanScore": round(rt_score_sum / rt_scored, 4),
            "confidenceCounts": dict(sorted(rt_conf.items())),
            "functionsExact": rt_fn_exact,
            "functionsTotal": rt_fn_total,
        }
    physics_mutators = []
    for prop, roles in sorted(physics_bus.items()):
        for r in ("writes", "reads"):
            roles[r].sort(key=lambda x: (x["isRobloxCore"] or x["isLibrary"], x["logicalPath"], x["line"]))
        gameplay_writes = [x for x in roles["writes"] if not x["isRobloxCore"] and not x["isLibrary"]]
        if not roles["writes"] and not roles["reads"]:
            continue
        physics_mutators.append({
            "property": prop,
            "writeCount": len(roles["writes"]),
            "gameplayWriteCount": len(gameplay_writes),
            "readCount": len(roles["reads"]),
            "writes": roles["writes"][:24],
            "reads": roles["reads"][:16],
        })
    physics_mutators.sort(key=lambda x: (-x["gameplayWriteCount"], -x["writeCount"], x["property"]))

    return {
        "stateBus": state_bus,
        "classes": all_classes,
        "assetXrefs": top_assets,
        "decompileHealth": decompile_health,
        "physicsMutators": physics_mutators,
    }
