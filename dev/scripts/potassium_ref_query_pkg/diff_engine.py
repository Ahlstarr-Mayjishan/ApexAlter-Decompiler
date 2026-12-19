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


def _extract_table_snapshot(ref_dir: Path, readable_rel: str, header_lines: int) -> dict[str, dict[str, str]]:
    if not readable_rel:
        return {}
    path = (ref_dir / readable_rel).resolve()
    if not path.is_file() or not path.is_relative_to(ref_dir):
        return {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[header_lines:]
    entries: dict[str, dict[str, str]] = {}
    i = 0
    n = len(lines)
    while i < n and len(entries) < 400:
        m = _TOP_KEY_RE.match(lines[i])
        if m:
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
                            if nm and len(fields) < 24:
                                nk = nm.group(1) or nm.group(2)
                                fields[f"{nested_prefix}.{nk}"] = nm.group(3).strip().rstrip(";,")
                        j += 1
                        continue
                    tm = _SUB_TABLE_RE.match(lines[j])
                    if tm:
                        nested_prefix = tm.group(1) or tm.group(2)
                    else:
                        sm = _SUB_KEY_RE.match(lines[j])
                        if sm and len(fields) < 24:
                            sk = sm.group(1) or sm.group(2)
                            fields[sk] = sm.group(3).strip().rstrip(";,")
                    j += 1
                entries[key] = fields
                i = j
            else:
                entries[key] = {"__value": rhs[:80]}
        i += 1
    return entries


def semantic_diff_workspaces(old_ws: str | Path, new_ws: str | Path) -> dict:
    """Compute a structured semantic update diff between two converted workspaces."""
    old_ref, old_g = _load_graph(Path(old_ws))
    new_ref, new_g = _load_graph(Path(new_ws))

    # 1. Remote protocol & command diff
    old_proto = {p["logicalPath"]: p for p in old_g.get("protocol", [])}
    new_proto = {p["logicalPath"]: p for p in new_g.get("protocol", [])}
    remotes_added = sorted(set(new_proto) - set(old_proto))
    remotes_removed = sorted(set(old_proto) - set(new_proto))
    remote_cmd_changes = []
    for path in sorted(set(old_proto) & set(new_proto)):
        oc = set(old_proto[path].get("commands") or [])
        nc = set(new_proto[path].get("commands") or [])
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
    old_tables = {
        t["logicalPath"]: t
        for t in ((old_g.get("mechanics") or {}).get("dataTables") or [])
        if not t.get("isLibrary")
    }
    new_tables = {
        t["logicalPath"]: t
        for t in ((new_g.get("mechanics") or {}).get("dataTables") or [])
        if not t.get("isLibrary")
    }
    old_hdr = int(old_g.get("headerLines", 10))
    new_hdr = int(new_g.get("headerLines", 10))
    table_diffs = []
    for tpath in sorted(set(old_tables) & set(new_tables))[:30]:
        osnap = _extract_table_snapshot(old_ref, old_tables[tpath].get("readableFile", ""), old_hdr)
        nsnap = _extract_table_snapshot(new_ref, new_tables[tpath].get("readableFile", ""), new_hdr)
        added_keys = sorted(set(nsnap) - set(osnap))
        removed_keys = sorted(set(osnap) - set(nsnap))
        field_changes = []
        for k in sorted(set(osnap) & set(nsnap)):
            of, nf = osnap[k], nsnap[k]
            for fk in sorted(set(of) | set(nf)):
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
    hashed = all((ref / "hashes.json").is_file() for ref in (old_ref, new_ref))

    def script_groups(ref, graph):
        if hashed:
            rows = json.loads((ref / "hashes.json").read_text(encoding="utf-8"))["scripts"]
        else:
            scripts = graph.get("scripts", {})
            rows = (n for n in graph["nodes"] if n["id"] in scripts or n.get("readableFile"))
        groups = defaultdict(Counter)
        for row in rows:
            segments = row.get("pathSegments") or row["logicalPath"].split("/")
            key = (tuple(segments), tuple(row.get("classPath") or [row.get("className", "")]))
            groups[key][row["sha256"] if hashed else None] += 1
        return groups

    old_h = script_groups(old_ref, old_g)
    new_h = script_groups(new_ref, new_g)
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
    modified = ("modifications unknown (missing hashes.json)" if diff["scripts"].get("comparison") == "paths-only"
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
    if diff["stateBus"]["attributesAdded"] or diff["stateBus"]["attributesRemoved"]:
        lines.append("## State Bus Changes")
        if diff["stateBus"]["attributesAdded"]:
            lines.append("- Attributes added: " + ", ".join(f"`{a}`" for a in diff["stateBus"]["attributesAdded"][:15]))
        if diff["stateBus"]["attributesRemoved"]:
            lines.append("- Attributes removed: " + ", ".join(f"`{a}`" for a in diff["stateBus"]["attributesRemoved"][:15]))
        lines.append("")
    return "\n".join(lines) + "\n"
