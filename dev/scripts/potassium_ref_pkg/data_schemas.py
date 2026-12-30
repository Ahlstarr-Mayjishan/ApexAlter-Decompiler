"""Auto Data/Config Module Union Schema extractor + Live WORLD-TREE / UI-TREE Markdown renderers.

- Extracts union field schemas (including nested sub-table fields like `Price = { Buy: number }`)
  and 2 representative sample entries for large Data/Config tables (`ItemDatabase`, `StatusEffectDatabase`, etc.).
- Renders `_ref/DATA-SCHEMAS.md`, `_ref/WORLD-TREE.md`, and `_ref/UI-TREE.md` within strict 10KB AI context budgets.
"""
from __future__ import annotations
from collections import Counter, OrderedDict
import re
from urllib.parse import quote as _quote

from .model import source_lines

PAGE_LIMIT = 10_000
# Display-only fields never describe gameplay; they are hidden from schemas and samples (and named once per table).
_DISPLAY_FIELD_RE = re.compile(r"^(?:Icons?|Descriptions?|Animations?|Anims?|Images?|Sound\w*)$")
GAMEPLAY_KEYS = ("Compatibility", "Requirements", "Price", "Perks", "Tier")
_OPEN_TO_CLOSE = {"{": "}", "(": ")", "[": "]"}


def _is_display_field(name: str) -> bool:
    return bool(_DISPLAY_FIELD_RE.match(name))


def trim_balanced(value: str, limit: int) -> str:
    """Shorten a Luau value to about `limit` chars without cutting inside brackets, quotes or calls.

    Whole value fits: unchanged. Otherwise cut after a top-level `,` inside the outermost `{ }` (never inside
    `NumberRange.new(` or any other call/index), close the open braces, and mark the cut with `...`. Atomic values
    that cannot be cut safely become `{...}` / a closed string / `Name(...)`.
    """
    value = value.strip()
    if len(value) <= limit:
        return value
    stack: list[str] = []
    quote = ""
    cut = -1
    cut_stack: list[str] = []
    i, n = 0, len(value)
    soft = limit + limit // 3
    while i < n and i <= soft:
        ch = value[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch in _OPEN_TO_CLOSE:
            stack.append(ch)
        elif ch in ")}]":
            if stack:
                stack.pop()
        elif ch == "," and stack and all(c == "{" for c in stack) and i + 6 <= soft:
            if len(stack) == 1 or cut < 0 or len(cut_stack) > 1:
                cut = i
                cut_stack = list(stack)
        i += 1
    if cut > 0:
        return value[:cut].rstrip() + ", ..." + " " + "".join(_OPEN_TO_CLOSE[c] for c in reversed(cut_stack))
    if value[0] in "\"'":
        return value[0] + value[1:max(2, limit - 4)].rstrip("\\") + "..." + value[0]
    if value[0] == "{":
        return "{...}"
    head = re.match(r"[A-Za-z_][\w.:]*", value)
    return (head.group(0) + "(...)") if head and "(" in value else value[: max(4, limit - 3)] + "..."

_TOP_ENTRY_RE = re.compile(r'^(?:\t|    )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*\{\s*$')
_SUB_TABLE_RE = re.compile(r'^(?:\t\t|        )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*\{\s*$')
def _top_level_value(rhs: str) -> str:
    """Cut a field's right-hand side at the first `,`/`;`/`--` outside brackets and strings."""
    depth = 0
    quote = ""
    i = 0
    n = len(rhs)
    while i < n:
        ch = rhs[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth = max(0, depth - 1)
        elif depth == 0 and (ch in ",;" or rhs.startswith("--", i)):
            return rhs[:i].strip()
        i += 1
    return rhs.strip()


_SUB_FIELD_RE = re.compile(r'^(?:\t\t|        )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*(.+)')
_NESTED_FIELD_RE = re.compile(r'^(?:\t\t\t|            )(?:\[\s*"([^"]+)"\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*(.+)')


def _infer_value_type(raw_rhs: str) -> str:
    s = raw_rhs.strip().rstrip(";,")
    if s in {"true", "false"}:
        return "boolean"
    if s == "nil":
        return "nil"
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return "string"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return "number"
    if s.startswith("{"):
        return "table"
    for ctor in ("Vector3", "Vector2", "CFrame", "Color3", "UDim2", "NumberRange", "Enum"):
        if s.startswith(ctor + "."):
            return ctor
    return "any"


def extract_table_schema(text: str) -> dict | None:
    """Parse a Luau data table module into `{ entryCount, unionSchema, samples }`."""
    if not text:
        return None
    lines = source_lines(text)
    n = len(lines)
    union_fields: dict[str, set[str]] = {}
    nested_schemas: dict[str, dict[str, set[str]]] = {}
    samples: list[dict] = []
    hidden: set[str] = set()
    entry_count = 0
    i = 0
    while i < n and entry_count < 300:
        m = _TOP_ENTRY_RE.match(lines[i])
        if m:
            entry_key = m.group(1) or m.group(2)
            entry_count += 1
            sample_fields: OrderedDict[str, object] = OrderedDict()
            j = i + 1
            nested_name: str | None = None
            while j < min(n, i + 160):
                if re.match(r"^(?:\t|    )\}", lines[j]):
                    break
                if nested_name is not None:
                    if re.match(r"^(?:\t\t|        )\}", lines[j]):
                        nested_name = None
                    else:
                        nm = _NESTED_FIELD_RE.match(lines[j])
                        if nm and not _is_display_field(nm.group(1) or nm.group(2)):
                            nk = nm.group(1) or nm.group(2)
                            nv = _top_level_value(nm.group(3))
                            nested_schemas.setdefault(nested_name, {}).setdefault(nk, set()).add(_infer_value_type(nv))
                            if len(samples) < 2 and isinstance(sample_fields.get(nested_name), dict) and len(sample_fields[nested_name]) < 12:
                                sample_fields[nested_name][nk] = trim_balanced(nv, 40)
                    j += 1
                    continue
                tm = _SUB_TABLE_RE.match(lines[j])
                if tm and _is_display_field(tm.group(1) or tm.group(2)):
                    hidden.add(tm.group(1) or tm.group(2))
                    nested_name = "\0"  # swallow the hidden table body
                elif tm:
                    nested_name = tm.group(1) or tm.group(2)
                    union_fields.setdefault(nested_name, set()).add("table")
                    if len(samples) < 2 and len(sample_fields) < 16:
                        sample_fields[nested_name] = {}
                else:
                    sm = _SUB_FIELD_RE.match(lines[j])
                    if sm and _is_display_field(sm.group(1) or sm.group(2)):
                        hidden.add(sm.group(1) or sm.group(2))
                    elif sm:
                        fk = sm.group(1) or sm.group(2)
                        fv = _top_level_value(sm.group(3))
                        union_fields.setdefault(fk, set()).add(_infer_value_type(fv))
                        if len(samples) < 2 and len(sample_fields) < 16:
                            sample_fields[fk] = trim_balanced(fv, 48)
                j += 1
            if len(samples) < 2 and sample_fields:
                samples.append({"key": entry_key, "fields": dict(sample_fields)})
            i = j
        i += 1
    if not union_fields:
        return None
    schema_out: dict[str, object] = {}
    for fk in sorted(union_fields)[:80]:
        if fk in nested_schemas and nested_schemas[fk]:
            sub_map = {nk: "|".join(sorted(nt)) for nk, nt in sorted(nested_schemas[fk].items())[:40]}
            schema_out[fk] = sub_map
        else:
            schema_out[fk] = "|".join(sorted(union_fields[fk]))
    return {
        "entryCount": entry_count,
        "unionSchema": schema_out,
        "samples": samples,
        "hiddenDisplayFields": sorted(hidden),
    }


def build_data_schemas(export, data_tables: list[dict]) -> list[dict]:
    """Compute union field schemas + 2 sample entries for top gameplay Data/Config modules."""
    out = []
    for dt in data_tables:
        if dt.get("isLibrary"):
            continue
        node = export.nodes.get(dt["id"])
        if node is None or node.missing:
            continue
        parsed = extract_table_schema(node.text)
        if not parsed:
            continue
        out.append({
            "id": dt["id"],
            "logicalPath": dt["logicalPath"],
            "readableFile": dt["readableFile"],
            "entries": dt.get("entries", parsed["entryCount"]),
            "unionSchema": parsed["unionSchema"],
            "samples": parsed["samples"],
            "hiddenDisplayFields": parsed.get("hiddenDisplayFields") or [],
        })
        if len(out) >= 24:
            break
    return out


def _fmt_schema(schema: dict, keys=None) -> str:
    """Full union schema (nested sub-fields included); `keys` restricts it to some top-level fields."""
    parts = []
    for k, v in schema.items():
        if keys is not None and k not in keys:
            continue
        if isinstance(v, dict):
            sub = ", ".join(f"{sk}: {sv}" for sk, sv in v.items())
            parts.append(f"{k}: {{ {sub} }}")
        else:
            parts.append(f"{k}: {v}")
    return "{ " + ", ".join(parts) + " }" if parts else ""


def _gameplay_tree(schema: dict) -> str:
    present = [k for k in GAMEPLAY_KEYS if k in schema]
    return _fmt_schema(schema, set(present))[2:-2] if present else ""


def _fmt_sample(sample: dict, limit: int = 600) -> str:
    fparts = []
    for fk, fv in sample["fields"].items():
        if isinstance(fv, dict):
            sub = ", ".join(f"{sk}={sv}" for sk, sv in fv.items())
            fparts.append(f"{fk}={{{sub}}}")
        else:
            fparts.append(f"{fk}={fv}")
    out, used = [], 0
    for part in fparts:  # drop whole fields instead of cutting a value in the middle
        if used + len(part) + 2 > limit and out:
            out.append(f"+{len(fparts) - len(out)} more")
            break
        out.append(part)
        used += len(part) + 2
    return ", ".join(out)


def render_data_schemas_markdown(schemas: list[dict], md_fn, quote_fn, shorten_path_fn, clean_fn, bounded_preview_fn):
    """Return `(main_page, [sub_page, ...])`; sub-pages (`dataschemas/schema-N.md`) hold every table's full schema."""
    entries = []
    for item in schemas:
        title = shorten_path_fn(item["logicalPath"], 70)
        block = [f"## [{md_fn(title)}](../{quote_fn(item['readableFile'])}) ({item['entries']} entries)\n"]
        full = _fmt_schema(item["unionSchema"])
        if len(full) <= 900:
            block.append(f"- **Schema**: `{md_fn(full)}`")
        else:
            block.append("- **Schema**:")
            for fk in item["unionSchema"]:
                block.append(f"  - `{md_fn(_fmt_schema(item['unionSchema'], {fk})[2:-2])}`")
        hidden = item.get("hiddenDisplayFields") or []
        if hidden:
            block.append(f"- **Display fields hidden**: {', '.join(f'`{md_fn(h)}`' for h in hidden)}")
        for smp in item.get("samples", [])[:2]:
            block.append(f"- **Sample `{md_fn(clean_fn(smp['key'], 48))}`**: `{md_fn(_fmt_sample(smp))}`")
        text = "\n".join(block) + "\n"
        if len(text.encode("utf-8")) > PAGE_LIMIT - 2500:  # one oversized table must still fit a page
            text = text.encode("utf-8")[: PAGE_LIMIT - 2600].decode("utf-8", "ignore").rsplit("\n", 1)[0] + "\n"
        entries.append(text)
    chunks: list[list[int]] = []
    used = 0
    for idx, text in enumerate(entries):
        size = len(text.encode("utf-8")) + 2
        if not chunks or used + size > PAGE_LIMIT - 1500:
            chunks.append([])
            used = 0
        chunks[-1].append(idx)
        used += size
    sub_pages = []
    page_of = {}
    for number, chunk in enumerate(chunks, 1):
        nav = []
        if number > 1:
            nav.append(f"[Prev](schema-{number - 1}.md)")
        if number < len(chunks):
            nav.append(f"[Next](schema-{number + 1}.md)")
        sub_pages.append(f"# Data & Config Module Schemas, page {number}/{len(chunks)}\n\n[Overview](../DATA-SCHEMAS.md)"
                         + (" | " + " | ".join(nav) if nav else "") + "\n\n" + "\n".join(entries[i] for i in chunk))
        for i in chunk:
            page_of[i] = number
    doc = (
        "# Data & Config Module Schemas\n\n"
        f"**{len(schemas)}** gameplay data tables profiled with union field schemas + 2 sample entries each "
        "(so agents never have to read 3,000-line tables to learn field names). Display-only fields "
        "(`Icon`, `Description`, `Animations`, `Anims`, `Image`, `Sound*`) are hidden.\n\n"
        "[Game Brain](GAME-BRAIN.md) · [Mechanics](MECHANICS.md) · [Protocol](PROTOCOL.md) · [State Bus](STATE-BUS.md).\n\n"
    )
    if sub_pages:
        doc += "Full schemas and samples: " + ", ".join(f"[page {n}](dataschemas/schema-{n}.md)" for n in range(1, len(sub_pages) + 1)) + ".\n\n"
    lines = []
    tree_lines = []
    for item in schemas:
        tree = _gameplay_tree(item["unionSchema"])
        if tree:
            tree_lines.append(f"- **{md_fn(shorten_path_fn(item['logicalPath'], 40).split('/')[-1])}**: `{md_fn(tree)}`")
    if tree_lines:
        lines.append("## Gameplay key tree (" + ", ".join(GAMEPLAY_KEYS) + ")\n")
        lines.extend(tree_lines)
        lines.append("")
    lines.append("## Tables\n")
    for idx, item in enumerate(schemas):
        keys = ", ".join(f"`{md_fn(clean_fn(k, 24))}`" for k in list(item["unionSchema"])[:6])
        more = len(item["unionSchema"]) - 6
        smp = ", ".join(f"`{md_fn(clean_fn(x['key'], 24))}`" for x in item.get("samples", [])[:2])
        lines.append(f"- [{md_fn(shorten_path_fn(item['logicalPath'], 46))}]({quote_fn(item['readableFile'])}) ({item['entries']} entries): {keys}"
                     + (f" +{more} more" if more > 0 else "") + (f"; samples {smp}" if smp else "")
                     + f" → [schema](dataschemas/schema-{page_of[idx]}.md)")
    if not schemas:
        lines = ["No structured multi-entry gameplay data tables were detected.\n"]
    return bounded_preview_fn(doc, lines), sub_pages


# ---- attribute grouping (WORLD-TREE / MECHANICS): nothing is truncated, overflow lives in worldtree/attrs-N.md
_PREFIX_RE = re.compile(r"^([A-Za-z0-9]+_)")


def group_attributes(amap: dict) -> list[tuple[str, list[str]]]:
    """Group keys by `Prefix_` (a prefix needs >= 2 keys); the rest go to `(other)`. Sorted, deterministic."""
    by_prefix: dict[str, list[str]] = {}
    for key in amap:
        m = _PREFIX_RE.match(str(key))
        by_prefix.setdefault(m.group(1) if m else "", []).append(key)
    groups: list[tuple[str, list[str]]] = []
    other: list[str] = list(by_prefix.pop("", []))
    for prefix, keys in sorted(by_prefix.items()):
        if len(keys) >= 2:
            groups.append((prefix + "*", sorted(keys)))
        else:
            other.extend(keys)
    if other:
        groups.append(("(other)", sorted(other)))
    return groups


def fmt_attr_value(value, clean_fn, md_fn, limit: int = 24) -> str:
    if isinstance(value, dict):
        preview = value.get("preview")
        typ = value.get("type")
        if preview is None:
            return f"<{md_fn(str(typ or '?'))}>"
        return f"{md_fn(clean_fn(str(preview), limit))} ({md_fn(str(typ or '?'))})"
    return md_fn(clean_fn(str(value), limit))


def attribute_sections(game_context) -> list[tuple[str, dict]]:
    ctx = game_context if isinstance(game_context, dict) else {}
    out = []
    for title, key in (("ReplicatedStorage Attributes", "replicatedStorageAttributes"), ("Workspace Attributes", "workspaceAttributes"),
                       ("Players Attributes", "playersAttributes"), ("LocalPlayer Attributes", "playerAttributes"),
                       ("Character Attributes", "characterAttributes")):
        amap = ctx.get(key)
        if isinstance(amap, dict) and amap:
            out.append((title, amap))
    return out


def attribute_pages(sections, md_fn, clean_fn) -> list[str]:
    """Every attribute of every container, grouped by prefix; pages stay under the 10,000-byte budget."""
    entries: list[str] = []
    for title, amap in sections:
        entries.append(f"## {title} ({len(amap)})\n")
        for label, keys in group_attributes(amap):
            for start in range(0, len(keys), 40):
                part = keys[start:start + 40]
                suffix = f" ({start + 1}-{start + len(part)} of {len(keys)})" if len(keys) > 40 else f" ({len(keys)})"
                body = ", ".join(f"`{md_fn(clean_fn(k, 40))}={fmt_attr_value(amap[k], clean_fn, md_fn)}`" for k in part)
                entries.append(f"### `{md_fn(label)}`{suffix}\n\n{body}\n")
    pages: list[list[str]] = []
    used = 0
    for entry in entries:
        size = len(entry.encode("utf-8")) + 1
        if not pages or used + size > PAGE_LIMIT - 1800:
            pages.append([])
            used = 0
        pages[-1].append(entry)
        used += size
    out = []
    for number, chunk in enumerate(pages, 1):
        nav = []
        if number > 1:
            nav.append(f"[Prev](attrs-{number - 1}.md)")
        if number < len(pages):
            nav.append(f"[Next](attrs-{number + 1}.md)")
        out.append(f"# Attribute index, page {number}/{len(pages)}\n\nAll runtime attributes captured live, grouped by name prefix. "
                   "Values are redacted: enum-like strings, numbers and structs only. [World Tree](../WORLD-TREE.md) · [Mechanics](../MECHANICS.md)"
                   + (" | " + " | ".join(nav) if nav else "") + "\n\n" + "\n".join(chunk))
    return out


def attribute_summary(title: str, amap: dict, md_fn, clean_fn, link: str | None, sample: int = 8) -> str:
    """Prefix-group counts plus a few `k=v` samples; the complete list lives on the attribute pages."""
    groups = group_attributes(amap)
    gtxt = ", ".join(f"`{md_fn(label)}` {len(keys)}" for label, keys in groups)
    shown = [k for label, keys in groups if label == "(other)" for k in keys][:sample] or [k for _, keys in groups for k in keys][:sample]
    pairs = ", ".join(f"`{md_fn(clean_fn(k, 28))}={fmt_attr_value(amap[k], clean_fn, md_fn, 18)}`" for k in shown)
    tail = f" · all {len(amap)}: [attribute pages]({link})" if link else ""
    return f"- **{title}** ({len(amap)}): groups {gtxt}; e.g. {pairs}{tail}"


def _pool_summary(node: dict, is_ui: bool):
    """`(count, class)` for a PartCache-like pool (> 200 children of one class), or a Debris container marker."""
    name = node.get("name")
    cls = node.get("className")
    total = node.get("childCount") or len(node.get("children") or [])
    if not is_ui and (name == "Debris" or cls == "Debris"):
        return total, "Debris"
    if total > 200:
        classes = Counter(c.get("className") for c in node.get("children") or [] if isinstance(c, dict))
        if classes:
            return total, classes.most_common(1)[0][0] or "Instance"
    return None


def _render_tree_lines(nodes: list[dict], clean_fn, md_fn, is_ui: bool) -> list[str]:
    lines: list[str] = []

    def walk(node: dict, depth: int) -> None:
        indent = "  " * depth
        cls = node.get("className", "Instance")
        nm = clean_fn(node.get("name", "?"), 36)
        pool = _pool_summary(node, is_ui)
        if pool is not None:
            count, pcls = pool
            what = "transient Debris container" if pcls == "Debris" else f"pool of {count} x {pcls}"
            lines.append(f"{indent}- **`{md_fn(nm)}`** ({cls}) — collapsed {what}" + (f", {count} children" if pcls == "Debris" else ""))
            return
        tags = [cls]
        if node.get("groupCount", 1) > 1:
            tags.append(f"x{node['groupCount']} sample")
        elif node.get("childCount"):
            tags.append(f"{node['childCount']} children")
        if node.get("equippedSample"):
            tags.append("Equipped Tool Sample")
        if is_ui:
            if node.get("enabled") is not None:
                tags.append("Enabled" if node["enabled"] else "Disabled")
            elif node.get("visible") is not None and not node["visible"]:
                tags.append("Hidden")
        extra = []
        if node.get("text"):
            extra.append(f'text="{clean_fn(node["text"], 32)}"')
        attrs = node.get("attributes")
        if isinstance(attrs, dict) and attrs:
            ap = ", ".join(f"{k}={clean_fn(v, 18)}" for k, v in list(attrs.items())[:6])
            more = f", +{len(attrs) - 6} more" if len(attrs) > 6 else ""
            extra.append(f"attrs={{{ap}{more}}}")
        tail = f" — `{' | '.join(extra)}`" if extra else ""
        lines.append(f"{indent}- **`{md_fn(nm)}`** ({', '.join(tags)}){tail}")
        for child in (node.get("children") or [])[:12]:
            walk(child, depth + 1)

    for top in nodes[:24]:
        walk(top, 0)
    return lines


def render_world_tree_markdown(game_context: dict | None, md_fn, clean_fn, bounded_preview_fn, attr_link: str | None = None) -> str:
    wtree = (game_context or {}).get("worldTree") if isinstance(game_context, dict) else None
    doc = (
        "# Live World Hierarchy & Archetype Snapshot\n\n"
        "Top-level Workspace structure with **1 representative sample archetype per repeating group** "
        "(plus equipped Tool sample and live container attributes). Pools of more than 200 same-class children and "
        "Debris containers are collapsed to one line.\n\n"
        "[Game Brain](GAME-BRAIN.md) · [UI Tree](UI-TREE.md) · [Mechanics](MECHANICS.md) · [State Bus](STATE-BUS.md).\n\n"
    )
    lines: list[str] = []
    for title, amap in attribute_sections(game_context):
        if title in ("Players Attributes", "LocalPlayer Attributes"):
            continue
        lines.append(attribute_summary(title, amap, md_fn, clean_fn, attr_link))
    if lines:
        lines.append("")
    if isinstance(wtree, list) and wtree:
        lines.append("## Workspace Archetypes\n")
        lines.extend(_render_tree_lines(wtree, clean_fn, md_fn, is_ui=False))
    else:
        lines.append("No live Workspace tree snapshot was captured in this export (re-export with the latest `Potassium Decompiler.luau` to capture live archetypes).\n")
    return bounded_preview_fn(doc, lines)


def render_ui_tree_markdown(game_context: dict | None, md_fn, clean_fn, bounded_preview_fn) -> str:
    utree = (game_context or {}).get("uiTree") if isinstance(game_context, dict) else None
    doc = (
        "# Live PlayerGui / StarterGui Hierarchy Snapshot\n\n"
        "ScreenGui -> Frame/ScrollingFrame -> Button/Label structure captured from live PlayerGui "
        "(with `Enabled`/`Visible` state, sample `Text`, and sibling template grouping).\n\n"
        "[Game Brain](GAME-BRAIN.md) · [UI Map](UI-MAP.md) · [World Tree](WORLD-TREE.md) · [Flows](FLOWS.md).\n\n"
    )
    if isinstance(utree, list) and utree:
        lines = _render_tree_lines(utree, clean_fn, md_fn, is_ui=True)
    else:
        lines = ["No live PlayerGui tree snapshot was captured in this export (re-export with the latest `Potassium Decompiler.luau` to capture `uiTree`).\n"]
    return bounded_preview_fn(doc, lines)


# ---------------------------------------------------------------------------
# P1-8: Per-item / per-weapon config module matrix (`_ref/WEAPON-ITEM-MATRIX.md`)
# Discovers roots purely by structural layout + shared static field schema, never by name.
# ---------------------------------------------------------------------------
_CODE_DISQUALIFIER_RE = re.compile(
    r"\bfunction\b|\bsetmetatable\b|\bInstance\s*\.\s*new\s*\("
    r"|:\s*(?:Connect|Once|ConnectParallel|FireServer|InvokeServer|FireClient|FireAllClients|WaitForChild)\s*\("
)
_RETURN_LOCAL_RE = re.compile(r"\breturn\s+([A-Za-z_][A-Za-z0-9_]*)\s*;?\s*$")
_LOCAL_TABLE_OPEN_RE = re.compile(r"^\s*local\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\{")
_FLAT_KV_RE = re.compile(r'^\s*(?:\[\s*"([^"]+)"\s*\]|\[\s*\'([^\']+)\'\s*\]|([A-Za-z_][A-Za-z0-9_]*))\s*=\s*(.+)$')
_ASSIGN_KV_RE = re.compile(
    r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:\.\s*([A-Za-z_][A-Za-z0-9_]*)|\[\s*"([^"]+)"\s*\]|\[\s*\'([^\']+)\'\s*\])\s*=\s*(.+)$'
)
_CONCRETE_CONFIG_TYPES = frozenset(
    {"number", "boolean", "string", "table", "Vector3", "Vector2", "CFrame", "Color3", "UDim2", "NumberRange", "Enum"}
)


def extract_flat_config(text: str) -> dict[str, tuple[str, str]] | None:
    """Extract `{field: (type, compact_value)}` from a pure-data config ModuleScript, or None if it contains logic."""
    if not text or len(text) > 120_000:
        return None
    from .packets import _mask

    masked = _mask(text)
    if _CODE_DISQUALIFIER_RE.search(masked):
        return None
    stripped_masked = masked.strip()
    ret_var = None
    m_ret = _RETURN_LOCAL_RE.search(stripped_masked)
    if m_ret:
        ret_var = m_ret.group(1)
    elif "return" not in stripped_masked or "{" not in stripped_masked:
        return None

    lines = source_lines(text)
    fields: OrderedDict[str, tuple[str, str]] = OrderedDict()
    hidden_count = 0
    in_root_table = False
    brace_depth = 0
    sub_key: str | None = None
    sub_parts: list[str] = []

    for raw_line in lines:
        s = raw_line.strip()
        if not s or s.startswith("--"):
            continue
        if not in_root_table:
            if s.startswith("return") and "{" in s:
                in_root_table = True
                after = s[s.index("{") + 1 :].strip()
                brace_depth = 1 + after.count("{") - after.count("}")
                if brace_depth <= 0 and after.rstrip("};, ").strip():
                    inner = after.rsplit("}", 1)[0]
                    for piece in inner.split(","):
                        pm = _FLAT_KV_RE.match(piece.strip())
                        if pm:
                            k = pm.group(1) or pm.group(2) or pm.group(3)
                            val = _top_level_value(pm.group(4))
                            if not _is_display_field(k):
                                fields[k] = (_infer_value_type(val), trim_balanced(val, 40))
                continue
            lm = _LOCAL_TABLE_OPEN_RE.match(raw_line)
            if lm and (ret_var is None or lm.group(1) == ret_var):
                ret_var = lm.group(1)
                in_root_table = True
                after = raw_line[raw_line.index("{") + 1 :]
                brace_depth = 1 + after.count("{") - after.count("}")
                continue
            if ret_var:
                am = _ASSIGN_KV_RE.match(raw_line)
                if am and am.group(1) == ret_var:
                    k = am.group(2) or am.group(3) or am.group(4)
                    val = _top_level_value(am.group(5))
                    if _is_display_field(k):
                        hidden_count += 1
                    elif val:
                        fields[k] = (_infer_value_type(val), trim_balanced(val, 40))
            continue

        if brace_depth == 1:
            if s.startswith("}"):
                brace_depth = 0
                in_root_table = False
                continue
            km = _FLAT_KV_RE.match(raw_line)
            if km:
                k = km.group(1) or km.group(2) or km.group(3)
                rhs = km.group(4).strip()
                delta = rhs.count("{") - rhs.count("}")
                if rhs.startswith("{") and delta > 0:
                    sub_key = None if _is_display_field(k) else k
                    if sub_key is None:
                        hidden_count += 1
                    sub_parts = []
                    brace_depth += delta
                    continue
                val = _top_level_value(rhs)
                if _is_display_field(k):
                    hidden_count += 1
                elif val:
                    fields[k] = (_infer_value_type(val), trim_balanced(val, 40))
                brace_depth += delta
                if brace_depth <= 0:
                    in_root_table = False
                continue
        else:
            delta = s.count("{") - s.count("}")
            if brace_depth == 2 and sub_key is not None and not s.startswith("}"):
                km = _FLAT_KV_RE.match(raw_line)
                if km and len(sub_parts) < 6:
                    sk = km.group(1) or km.group(2) or km.group(3)
                    sv = _top_level_value(km.group(4))
                    if not _is_display_field(sk) and sv:
                        sub_parts.append(f"{sk}={trim_balanced(sv, 20)}")
            brace_depth += delta
            if brace_depth == 1 and sub_key is not None:
                summary = "{ " + ", ".join(sub_parts) + " }" if sub_parts else "{...}"
                fields[sub_key] = ("table", trim_balanced(summary, 44))
                sub_key = None
                sub_parts = []
            elif brace_depth <= 0:
                in_root_table = False
                sub_key = None

    if len(fields) < 2 or len(fields) > 120:
        return None
    concrete = sum(1 for ty, _ in fields.values() if ty in _CONCRETE_CONFIG_TYPES)
    if concrete * 2 < len(fields):
        return None
    return dict(fields)


def _finalize_matrix_group(root: str, layout: str, entries: list[tuple[str, object, dict[str, tuple[str, str]]]]) -> dict | None:
    """Validate schema coherence across `entries` (`(item_name, node, fields)`) and build one matrix group."""
    if len(entries) < 3:
        return None
    # Deduplicate same item_name deterministically by node.id
    by_item: dict[str, tuple[object, dict[str, tuple[str, str]]]] = {}
    for item_name, node, fields in sorted(entries, key=lambda e: (e[0].lower(), e[0], e[1].id)):
        by_item.setdefault(item_name, (node, fields))
    if len(by_item) < 3:
        return None
    n_items = len(by_item)
    min_shared = max(2, (n_items * 3 + 4) // 5)  # >= 60% of items (and at least 2)
    field_counts: Counter = Counter()
    field_types: dict[str, set[str]] = {}
    for _, fields in by_item.values():
        for k, (ty, _) in fields.items():
            field_counts[k] += 1
            field_types.setdefault(k, set()).add(ty)
    shared = [k for k, c in field_counts.items() if c >= min_shared]
    if len(shared) < 2:
        return None
    shared.sort(key=lambda k: (-field_counts[k], k))
    columns = shared[:8]
    union_schema = {k: "|".join(sorted(field_types[k])) for k in sorted(field_types)}
    items_out = []
    for item_name in sorted(by_item, key=lambda s: (s.lower(), s)):
        node, fields = by_item[item_name]
        values = {col: fields[col][1] for col in columns if col in fields}
        extra = sum(1 for k in fields if k not in columns)
        rec = {
            "name": item_name,
            "script": node.id,
            "logicalPath": node.logical,
            "readableFile": node.readable,
            "values": values,
        }
        if extra:
            rec["extraFieldCount"] = extra
        items_out.append(rec)
    return {
        "root": root,
        "layout": layout,
        "itemCount": len(items_out),
        "columns": columns,
        "sharedFieldCount": len(shared),
        "unionSchema": union_schema,
        "items": items_out,
    }


def build_item_matrix(export, clone_set: set[str], is_library_fn) -> dict:
    """Discover per-item/weapon config ModuleScript matrices purely by shared field schema."""
    from .model import is_roblox_core_segments

    configs: list[tuple[object, dict[str, tuple[str, str]]]] = []
    for node in export.scripts:
        if (
            node.cls != "ModuleScript"
            or node.missing
            or not node.text
            or node.id in clone_set
            or len(node.segments) < 2
            or is_roblox_core_segments(node.segments)
            or is_library_fn(node)
        ):
            continue
        parsed = extract_flat_config(node.text)
        if parsed is not None:
            configs.append((node, parsed))

    groups: list[dict] = []
    claimed: set[str] = set()

    # Pass 1: uniform child config layout `<Root>/<Item>/<Leaf>` (e.g. `*/Settings`, `*/Stats`, `*/Tune`).
    by_child_layout: dict[tuple[str, str], list[tuple[str, object, dict[str, tuple[str, str]]]]] = {}
    for node, fields in configs:
        if len(node.segments) >= 3:
            root = "/".join(node.segments[:-2])
            item_name = node.segments[-2]
            leaf = node.segments[-1]
            by_child_layout.setdefault((root, leaf), []).append((item_name, node, fields))
    for (root, leaf), entries in sorted(by_child_layout.items()):
        grp = _finalize_matrix_group(root, f"*/{leaf}", entries)
        if grp is not None:
            groups.append(grp)
            claimed.update(it["script"] for it in grp["items"])

    # Pass 2: direct sibling config modules `<Root>/<Item>` (`layout = "*"`).
    by_parent: dict[str, list[tuple[str, object, dict[str, tuple[str, str]]]]] = {}
    for node, fields in configs:
        if node.id in claimed:
            continue
        root = "/".join(node.segments[:-1])
        item_name = node.segments[-1]
        by_parent.setdefault(root, []).append((item_name, node, fields))
    for root, entries in sorted(by_parent.items()):
        grp = _finalize_matrix_group(root, "*", entries)
        if grp is not None:
            groups.append(grp)

    groups.sort(key=lambda g: (-g["itemCount"], g["root"], g["layout"]))
    return {
        "groupCount": len(groups),
        "itemCount": sum(g["itemCount"] for g in groups),
        "groups": groups,
    }


def render_item_matrix_markdown(matrix: dict, md_fn, quote_fn, shorten_path_fn, bounded_preview_fn) -> tuple[str, dict[str, str]]:
    """Render `_ref/WEAPON-ITEM-MATRIX.md` (<= 10,000 UTF-8 bytes) and optional `itemmatrix/page-N.md` overflow pages."""
    groups = (matrix or {}).get("groups") or []
    prefix = (
        "# Per-Item & Weapon Config Matrix\n\n"
        "[Game Brain](GAME-BRAIN.md) · [Data Schemas](DATA-SCHEMAS.md) · [Mechanics](MECHANICS.md).\n\n"
        "Discovered automatically by shared field schema across sibling (`<Root>/*`) or uniform child "
        "(`<Root>/*/<Config>`) pure-data `ModuleScript`s (never by folder name; code/OOP modules are excluded).\n\n"
    )
    if not groups:
        return bounded_preview_fn(prefix, ["No multi-module item/config matrices found in available source."]), {}

    prefix += f"**{matrix.get('groupCount', len(groups))}** matrix group(s), **{matrix.get('itemCount', 0)}** item module(s).\n\n"
    blocks: list[str] = []
    for grp in groups:
        cols = grp.get("columns") or []
        head = f"## `{md_fn(shorten_path_fn(grp['root'], 72))}` (`{md_fn(grp['layout'])}`, {grp['itemCount']} items)\n\n"
        header = "| Item | " + " | ".join(md_fn(c) for c in cols) + " |\n|---|" + "|".join("---" for _ in cols) + "|\n"
        rows = []
        for it in grp.get("items") or []:
            link = f"[{md_fn(it['name'][:36])}]({quote_fn(it['readableFile'])})" if it.get("readableFile") else md_fn(it["name"][:36])
            cells = [md_fn(str((it.get("values") or {}).get(c, "-"))[:36]) for c in cols]
            rows.append("| " + link + " | " + " | ".join(cells) + " |")
        blocks.append((head + header, rows))

    # Pack into main page + optional `itemmatrix/page-N.md` overflow pages within PAGE_LIMIT.
    main_lines: list[str] = []
    overflow_chunks: list[list[str]] = []
    budget = PAGE_LIMIT - 1400
    used = len(prefix.encode("utf-8"))
    for section_head, rows in blocks:
        sh_bytes = len((section_head + "\n").encode("utf-8"))
        if main_lines and used + sh_bytes > budget:
            overflow_chunks.append([section_head.replace("](readable/", "](../readable/")] + [r.replace("](readable/", "](../readable/") for r in rows])
            continue
        if not overflow_chunks:
            main_lines.append(section_head.rstrip("\n"))
            used += sh_bytes
            kept = 0
            for r in rows:
                rb = len((r + "\n").encode("utf-8"))
                if used + rb > budget and kept > 0:
                    rest = [x.replace("](readable/", "](../readable/") for x in rows[kept:]]
                    overflow_chunks.append([section_head.replace("](readable/", "](../readable/"), *rest])
                    main_lines.append(f"\n*... {len(rest)} more item(s) in overflow pages.*\n")
                    break
                main_lines.append(r)
                used += rb
                kept += 1
            else:
                main_lines.append("")
        else:
            overflow_chunks.append([section_head.replace("](readable/", "](../readable/")] + [r.replace("](readable/", "](../readable/") for r in rows])

    pages: dict[str, str] = {}
    for idx, chunk in enumerate(overflow_chunks, 1):
        nav = "[Item Matrix](../WEAPON-ITEM-MATRIX.md)" + (f" · [Next](page-{idx + 1}.md)" if idx < len(overflow_chunks) else "")
        pages[f"itemmatrix/page-{idx}.md"] = bounded_preview_fn(f"# Per-Item & Weapon Config Matrix — page {idx}\n\n{nav}\n\n", chunk)
    if pages:
        prefix += f"[Overflow: {len(pages)} page(s)](itemmatrix/page-1.md).\n\n"
    return bounded_preview_fn(prefix, main_lines), pages
