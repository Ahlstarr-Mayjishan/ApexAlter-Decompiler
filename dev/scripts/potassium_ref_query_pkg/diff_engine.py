"""Semantic Game Update Diff Engine (`--diff <old-ws> <new-ws>` & MCP `get_update_diff`).

Compares two converted Roblox Rojo workspaces semantically instead of raw file hashes:
- Added / removed Remotes & changed literal command strings per Remote
- Added / removed State Bus Attributes & CollectionService Tags
- Added / removed OOP Classes & changed methods/fields
- Balance / config Data Table diffs (exact added/removed keys and changed scalar fields
  like `Katana.Damage: 55 -> 62`)
- Script additions, removals, and modified PageRank hubs.
"""
from __future__ import annotations
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re

_TOP_KEY_RE = re.compile(r'^(?:\t|    )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*(.+?)\s*,?\s*$')
_SUB_KEY_RE = re.compile(r'^(?:\t\t|        )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*([^,{}\r\n]{1,64})')
_SUB_TABLE_RE = re.compile(r'^(?:\t\t|        )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*\{\s*$')
_NESTED_KEY_RE = re.compile(r'^(?:\t\t\t|            )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*([^,{}\r\n]{1,64})')


def _load_graph(ws: Path) -> tuple[Path, dict]:
    root = Path(ws).resolve()
    ref_dir = root if root.name == "_ref" and (root / "graph.json").is_file() else root / "_ref"
    gpath = ref_dir / "graph.json"
    if not gpath.is_file():
        raise ValueError(f"Missing _ref/graph.json in {root}")
    return ref_dir, json.loads(gpath.read_text(encoding="utf-8"))


def _extract_table_snapshot(ref_dir: Path, readable_rel: str, header_lines: int):
    """Return parsed entries and whether the scan hit a limit, or None without evidence."""
    if not readable_rel:
        return None
    try:
        path = (ref_dir / readable_rel).resolve()
        if not path.is_relative_to(ref_dir / "readable") or not path.is_file():
            return None
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[header_lines:]
    except (OSError, ValueError, RuntimeError):
        return None
    partial = False
    entries: dict[str, dict[str, str]] = {}
    i = 0
    n = len(lines)
    while i < n:
        m = _TOP_KEY_RE.match(lines[i])
        if m:
            if len(entries) >= 400:
                partial = True
                break
            key = m.group(1) or m.group(2)
            rhs = m.group(3).rstrip(";,")
            if rhs.startswith("{") and not rhs.endswith("}"):
                fields = {}
                j = i + 1
                nested_prefix: str | None = None
                while j < min(n, i + 64):
                    if re.match(r"^(?:\t|    )\}", lines[j]):
                        break
                    if nested_prefix is not None:
                        if re.match(r"^(?:\t\t|        )\}", lines[j]):
                            nested_prefix = None
                        else:
                            nm = _NESTED_KEY_RE.match(lines[j])
                            if nm and len(fields) >= 24:
                                partial = True
                            elif nm:
                                nk = nm.group(1) or nm.group(2)
                                fields[f"{nested_prefix}.{nk}"] = nm.group(3).strip().rstrip(";,")
                        j += 1
                        continue
                    tm = _SUB_TABLE_RE.match(lines[j])
                    if tm:
                        nested_prefix = tm.group(1) or tm.group(2)
                    else:
                        sm = _SUB_KEY_RE.match(lines[j])
                        if sm and len(fields) >= 24:
                            partial = True
                        elif sm:
                            sk = sm.group(1) or sm.group(2)
                            fields[sk] = sm.group(3).strip().rstrip(";,")
                    j += 1
                partial |= j >= min(n, i + 64)
                entries[key] = fields
                i = j
            else:
                entries[key] = {"__value": rhs[:80]}
        i += 1
    return (entries, partial) if entries else None


def semantic_diff_workspaces(old_ws: str | Path, new_ws: str | Path) -> dict:
    """Compute a structured semantic update diff between two converted workspaces."""
    old_ref, old_g = _load_graph(Path(old_ws))
    new_ref, new_g = _load_graph(Path(new_ws))

    # 1. Remote protocol & command diff
    def commands_by_path(graph):
        # IDs can change between exports. Compare the observed command union per path.
        result = defaultdict(set)
        for row in graph.get("protocol") or []:
            result[row["logicalPath"]].update(row.get("commands") or ())
        return result

    old_proto = commands_by_path(old_g)
    new_proto = commands_by_path(new_g)
    remotes_added = sorted(set(new_proto) - set(old_proto))
    remotes_removed = sorted(set(old_proto) - set(new_proto))
    remote_cmd_changes = []
    for path in sorted(set(old_proto) & set(new_proto)):
        oc = old_proto[path]
        nc = new_proto[path]
        if oc != nc:
            remote_cmd_changes.append({
                "remote": path,
                "addedCommands": sorted(nc - oc),
                "removedCommands": sorted(oc - nc),
            })

    # 2. State Bus (Attributes & Tags) diff
    def _bus_keys(g, bucket):
        return {item["key"] for item in ((g.get("stateBus") or {}).get(bucket) or [])}

    old_attrs, new_attrs = _bus_keys(old_g, "attributes"), _bus_keys(new_g, "attributes")
    old_tags, new_tags = _bus_keys(old_g, "tags"), _bus_keys(new_g, "tags")

    # 3. OOP Class & method diff
    old_cls = {(c["logicalPath"], c["name"]): c for c in (old_g.get("classes") or []) if not c.get("isLibrary")}
    new_cls = {(c["logicalPath"], c["name"]): c for c in (new_g.get("classes") or []) if not c.get("isLibrary")}
    classes_added = [f"{name} ({lp})" for lp, name in sorted(set(new_cls) - set(old_cls))]
    classes_removed = [f"{name} ({lp})" for lp, name in sorted(set(old_cls) - set(new_cls))]
    class_method_changes = []
    for key in sorted(set(old_cls) & set(new_cls)):
        om = {m["name"] for m in old_cls[key].get("methods", [])}
        nm = {m["name"] for m in new_cls[key].get("methods", [])}
        if om != nm:
            class_method_changes.append({
                "class": key[1],
                "logicalPath": key[0],
                "addedMethods": sorted(nm - om),
                "removedMethods": sorted(om - nm),
            })

    # 4. Data / Balance Table diff (top gameplay pure-data tables present in both)
    def graph_rows(graph):
        scripts = graph.get("scripts", {})
        return [n for n in graph["nodes"] if n["id"] in scripts or n.get("readableFile")]

    def hash_rows(ref, nodes, graph):
        # A partial or mismatched sidecar would turn missing rows into false churn.
        try:
            data = json.loads((ref / "hashes.json").read_bytes())
        except (OSError, ValueError, RecursionError):
            return None
        rows = data.get("scripts") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) != len(nodes):
            return None
        remaining = {n["id"]: n for n in nodes}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                return None
            node = remaining.pop(row["id"], None)
            if node is None or any(row.get(k) != node.get(k) for k in ("pathSegments", "classPath", "className")):
                return None
            sha = row.get("sha256")
            if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
                return None
        if "scriptHashesDigest" in graph:
            # Standalone query package mirrors graph.script_hashes_digest.
            pairs = sorted((row["id"], row["sha256"]) for row in rows)
            digest = hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode("ascii")).hexdigest()
            if digest != graph["scriptHashesDigest"]:
                return None
        return rows

    old_nodes, new_nodes = graph_rows(old_g), graph_rows(new_g)
    old_rows, new_rows = hash_rows(old_ref, old_nodes, old_g), hash_rows(new_ref, new_nodes, new_g)
    hashed = old_rows is not None and new_rows is not None
    if not hashed:
        old_rows, new_rows = old_nodes, new_nodes

    def tables(graph, rows):
        # IDs join records only within a single export.
        hashes = {r["id"]: r.get("sha256") for r in rows if "id" in r}
        groups = defaultdict(list)
        for t in (graph.get("mechanics") or {}).get("dataTables") or []:
            if not t.get("isLibrary"):
                groups[t["logicalPath"]].append((t.get("readableFile"), hashes.get(t.get("id"))))
        return groups

    old_tables, new_tables = tables(old_g, old_rows), tables(new_g, new_rows)
    old_hdr = int(old_g.get("headerLines", 10))
    new_hdr = int(new_g.get("headerLines", 10))
    table_diffs = []
    common = sorted(old_tables.keys() & new_tables.keys())
    ambiguous, unavailable, partial = [], [], []
    identical = scanned = deferred = 0
    for tpath in common:
        if len(old_tables[tpath]) != 1 or len(new_tables[tpath]) != 1:
            ambiguous.append(tpath)
            continue
        old_file, old_hash = old_tables[tpath][0]
        new_file, new_hash = new_tables[tpath][0]
        if old_hash and old_hash == new_hash:
            identical += 1
            continue
        if scanned >= 30:
            deferred += 1
            continue
        scanned += 1
        old_result = _extract_table_snapshot(old_ref, old_file, old_hdr)
        new_result = _extract_table_snapshot(new_ref, new_file, new_hdr)
        if old_result is None or new_result is None:
            unavailable.append(tpath)
            continue
        osnap, old_partial = old_result
        nsnap, new_partial = new_result
        if old_partial or new_partial:
            partial.append(tpath)
        added_keys = [] if old_partial else sorted(set(nsnap) - set(osnap))
        removed_keys = [] if new_partial else sorted(set(osnap) - set(nsnap))
        field_changes = []
        for k in sorted(set(osnap) & set(nsnap)):
            of, nf = osnap[k], nsnap[k]
            for fk in sorted(set(of) | set(nf)):
                if (old_partial and fk not in of) or (new_partial and fk not in nf):
                    continue
                if of.get(fk) != nf.get(fk):
                    field_changes.append({
                        "entry": k,
                        "field": fk,
                        "old": of.get(fk),
                        "new": nf.get(fk),
                    })
                    if len(field_changes) >= 40:
                        break
            if len(field_changes) >= 40:
                break
        if added_keys or removed_keys or field_changes:
            table_diffs.append({
                "module": tpath,
                "addedEntries": added_keys[:25],
                "removedEntries": removed_keys[:25],
                "fieldChanges": field_changes,
            })

    # Script IDs are local to an export. Compare both sides using the same evidence.
    def script_groups(rows):
        groups = defaultdict(Counter)
        for row in rows:
            segments = row.get("pathSegments") or row["logicalPath"].split("/")
            key = (tuple(segments), tuple(row.get("classPath") or [row.get("className", "")]))
            groups[key][row["sha256"] if hashed else None] += 1
        return groups

    old_h = script_groups(old_rows)
    new_h = script_groups(new_rows)
    scripts_added, scripts_removed, scripts_modified = [], [], []
    for key in sorted(old_h.keys() | new_h.keys()):
        path = "/".join(key[0])
        before, after = old_h[key], new_h[key]
        # Match unchanged siblings first, then pair remaining copies as modifications.
        lost = sum((before - after).values())
        gained = sum((after - before).values())
        paired = min(lost, gained)
        scripts_modified.extend([path] * paired)
        scripts_removed.extend([path] * (lost - paired))
        scripts_added.extend([path] * (gained - paired))

    return {
        "oldWorkspace": str(Path(old_ws)),
        "newWorkspace": str(Path(new_ws)),
        "summary": {
            "scriptsAdded": len(scripts_added),
            "scriptsRemoved": len(scripts_removed),
            "scriptsModified": len(scripts_modified),
            "scriptHashesCompared": hashed,
            "remotesAdded": len(remotes_added),
            "remotesRemoved": len(remotes_removed),
            "remoteCommandDiffs": len(remote_cmd_changes),
            "attributesAdded": len(new_attrs - old_attrs),
            "attributesRemoved": len(old_attrs - new_attrs),
            "tagsAdded": len(new_tags - old_tags),
            "tagsRemoved": len(old_tags - new_tags),
            "classesAdded": len(classes_added),
            "classesRemoved": len(classes_removed),
            "dataTablesChanged": len(table_diffs),
        },
        "remotes": {
            "added": remotes_added[:40],
            "removed": remotes_removed[:40],
            "commandChanges": remote_cmd_changes[:40],
        },
        "stateBus": {
            "attributesAdded": sorted(new_attrs - old_attrs)[:40],
            "attributesRemoved": sorted(old_attrs - new_attrs)[:40],
            "tagsAdded": sorted(new_tags - old_tags)[:40],
            "tagsRemoved": sorted(old_tags - new_tags)[:40],
        },
        "classes": {
            "added": classes_added[:30],
            "removed": classes_removed[:30],
            "methodChanges": class_method_changes[:30],
        },
        "tableCoverage": {
            "common": len(common), "identical": identical, "scanned": scanned, "deferred": deferred,
            "ambiguousCount": len(ambiguous), "ambiguous": ambiguous[:30],
            "unavailable": unavailable, "partial": partial,
        },
        "dataTableDiffs": table_diffs[:25],
        "scripts": {
            "comparison": "hashes" if hashed else "paths-only",
            "added": scripts_added[:40],
            "removed": scripts_removed[:40],
            "modified": scripts_modified[:50],
        },
    }


def format_diff_markdown(diff: dict) -> str:
    s = diff["summary"]
    modified = ("modifications unknown (missing or inconsistent hashes.json)" if diff["scripts"].get("comparison") == "paths-only"
                else f"~{s['scriptsModified']} modified")
    lines = [
        "# Semantic Game Update Diff",
        "",
        f"- **Old**: `{diff['oldWorkspace']}`",
        f"- **New**: `{diff['newWorkspace']}`",
        f"- **Scripts**: +{s['scriptsAdded']} added / -{s['scriptsRemoved']} removed / {modified}",
        f"- **Remotes**: +{s['remotesAdded']} / -{s['remotesRemoved']} ({s['remoteCommandDiffs']} command contract changes)",
        f"- **State Bus**: Attributes +{s['attributesAdded']}/-{s['attributesRemoved']} · Tags +{s['tagsAdded']}/-{s['tagsRemoved']}",
        f"- **OOP Classes**: +{s['classesAdded']} / -{s['classesRemoved']} · **Data Tables Changed**: {s['dataTablesChanged']}",
        "",
    ]
    if c := diff.get("tableCoverage"):
        lines.append(f"Table paths: {c['common']} shared, {c['identical']} identical by hash, "
                     f"{c['ambiguousCount']} ambiguous, {c['deferred']} deferred. "
                     f"Of {c['scanned']} attempted, {len(c['unavailable'])} unavailable and {len(c['partial'])} partial.")
        lines.append("")
    if diff["dataTableDiffs"]:
        lines.append("## Balance / Data Table Changes")
        for td in diff["dataTableDiffs"]:
            lines.append(f"### `{td['module']}`")
            if td["addedEntries"]:
                lines.append("- Added entries: " + ", ".join(f"`{k}`" for k in td["addedEntries"][:12]))
            if td["removedEntries"]:
                lines.append("- Removed entries: " + ", ".join(f"`{k}`" for k in td["removedEntries"][:12]))
            for fc in td["fieldChanges"][:15]:
                lines.append(f"- `{fc['entry']}.{fc['field']}`: `{fc['old']}` -> `{fc['new']}`")
            lines.append("")
    if diff["remotes"]["added"] or diff["remotes"]["removed"] or diff["remotes"]["commandChanges"]:
        lines.append("## Remote Protocol Changes")
        for r in diff["remotes"]["added"][:15]:
            lines.append(f"- `+` `{r}`")
        for r in diff["remotes"]["removed"][:15]:
            lines.append(f"- `-` `{r}`")
        for rc in diff["remotes"]["commandChanges"][:15]:
            lines.append(f"- `~` `{rc['remote']}`: +{rc['addedCommands']} -{rc['removedCommands']}")
        lines.append("")
    bus = diff["stateBus"]
    if any(bus.values()):
        lines.append("## State Bus Changes")
        for key, label in (("attributesAdded", "Attributes added"), ("attributesRemoved", "Attributes removed"),
                           ("tagsAdded", "Tags added"), ("tagsRemoved", "Tags removed")):
            if bus.get(key):
                lines.append(f"- {label}: " + ", ".join(f"`{a}`" for a in bus[key][:15]))
        lines.append("")
    return "\n".join(lines) + "\n"
