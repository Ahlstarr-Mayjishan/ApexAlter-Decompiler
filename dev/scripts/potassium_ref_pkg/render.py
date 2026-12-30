"""Deterministic Markdown, Mermaid, and line-mapped readable Luau renderer."""
import collections
import html
import json
import os
from pathlib import Path
import re
from urllib.parse import quote
from .analyzer import _clean_inline
from .data_schemas import attribute_pages, attribute_sections, attribute_summary, render_data_schemas_markdown, render_ui_tree_markdown, render_world_tree_markdown
from .diagrams import build_graphs_markdown
from .brain_precompute import precompute
from .feature_map import build_features, render_features_markdown
from .fast_index import write_query_sqlite
from .graph import _is_library_node, _subsystem_name, script_hashes_digest
from .knowledge import LIBRARIES_PAGE
from .packets import render_packets_markdown
from .anticheat import render_anti_cheat_markdown
from .animhooks import render_animation_hooks_markdown
from .keybinds import render_keybinds_markdown
from .prompts import render_prompts_markdown
from . import privacy
from .model import dedupe_sites, fix_code_spans, source_key_fn, FORMAT, HEADER_LINES, PAGE_BYTES, VERSION, RefError, digest, json_bytes, md, normalize_logical_path, safe_name, shorten, shorten_path, utf16_len
from .argtypes import payload_compact
from .pacing import pacing_label
from .surface import merge_remote_signature, render_interaction_surface_md
from .ui_map import render_ui_map_markdown


# Visible MCP tools, in MCP_TOOLS order (kept in sync by tests/reference_analysis.py).
MCP_VISIBLE_TOOLS = (
    "get_game_brain",
    "get_anti_cheat_map",
    "get_protocol",
    "trace",
    "search",
    "get_script",
    "lookup",
    "get_feature_brief",
    "get_live_status",
    "live_inspect",
    "live_watch",
    "live_verify",
    "live_refresh_script",
    "live_observe",
)


def _label_with_collision_hint(logical_path, readable_file, limit=64):
    """Tail-preserving path label; adds `[Parent]` hint when readableFile has a `~2` duplicate suffix."""
    lbl = shorten_path(logical_path, limit)
    if readable_file and "~" in Path(readable_file).stem:
        parts = [p for p in normalize_logical_path(logical_path).split("/") if p]
        if len(parts) >= 2 and f"[{parts[-2]}]" not in lbl:
            lbl = f"{lbl} [{parts[-2]}]"
    return lbl


def _disambiguate_remote_labels(paths, limit=28):
    """Return short remote labels; disambiguate duplicate leaf names with their parent segment."""
    unique = list(dict.fromkeys(paths))
    leaf_counts = collections.Counter(p.split("/")[-1] for p in unique)
    labels = []
    seen = set()
    for p in unique:
        parts = [seg for seg in p.split("/") if seg]
        leaf = parts[-1] if parts else p
        lbl = f"{parts[-2]}/{leaf}" if (leaf_counts[leaf] > 1 and len(parts) >= 2) else leaf
        lbl = _clean_inline(lbl, limit)
        if lbl not in seen:
            seen.add(lbl)
            labels.append(lbl)
    return labels

def _dedupe_bus(sites, skey=None):
    return dedupe_sites(sites, lambda x: x.get("logicalPath") or "", lambda x: x.get("line", 0),
                        source_key_of=(lambda x: skey(x.get("script"))) if skey else None)


_TEXT_PAGE_SUFFIXES = (".md", ".txt", ".tsv", ".csv")


def write_file(directory, relative, data):
    path = directory / relative
    if utf16_len(path.parent.parent / path.name) > 32000:
        raise RefError("Output path exceeds the filesystem budget")
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str) and str(relative).endswith(".md"):
        data = fix_code_spans(data)
    if not str(relative).replace("\\", "/").startswith("readable/") and str(relative).endswith(_TEXT_PAGE_SUFFIXES):
        # Final safety net for markdown/text pages only. JSON, journals, locks and other bookkeeping files are never
        # text-scrubbed (a username like `new` would rewrite a key); JSON is cleaned as typed data before serialization.
        data = privacy.active().scrub(data) if isinstance(data, str) else privacy.scrub_bytes(data)
    with path.open("xb") as handle:
        handle.write(data.encode("utf-8") if isinstance(data, str) else data)


def pages(directory, stem, title, entries, preface=""):
    chunks = []
    current = []
    used = 0
    for entry in entries:
        size = len(entry.encode("utf-8"))
        if current and used + size > PAGE_BYTES - 1500:
            chunks.append(current)
            current, used = [], 0
        current.append(entry)
        used += size
    if current or not chunks:
        chunks.append(current)
    paths = [f"{stem}{'-' + str(index + 1) if index else ''}.md" for index in range(len(chunks))]
    for index, chunk in enumerate(chunks):
        navigation = []
        if index:
            navigation.append(f"[Trước]({quote(Path(paths[index - 1]).name)})")
        if index + 1 < len(chunks):
            navigation.append(f"[Tiếp]({quote(Path(paths[index + 1]).name)})")
        text = f"# {title}\n\n{preface}\n\nTrang {index + 1}/{len(chunks)}. " + " | ".join(navigation) + "\n\n" + "\n\n".join(chunk) + "\n"
        write_file(directory, paths[index], text)
    return paths


def _short_button_path(path, parts=3):
    segments = [seg for seg in re.split(r"[./]", str(path or "")) if seg]
    return ".".join(segments[-parts:])


def _button_list(buttons, limit=12):
    """`LootFrame.TopBar.Close [X]`: last 3 path segments plus the label, labeled buttons first, repeats collapsed."""
    seen = {}
    for b in buttons:
        if not isinstance(b, dict):
            continue
        short = _short_button_path(b.get("path"))
        label = _clean_inline(str(b.get("text") or ""), 22)
        item = f"{short} [{label}]" if short and label else (short or (f"[{label}]" if label else ""))
        if item:
            seen[item] = (0 if label else 1, seen.get(item, (0, 0))[1] + 1)
    ranked = sorted(seen.items(), key=lambda kv: (kv[1][0], kv[0]))
    shown = [f"`{md(item)}`" + (f" x{info[1]}" if info[1] > 1 else "") for item, info in ranked[:limit]]
    if len(ranked) > limit:
        shown.append(f"+{len(ranked) - limit} more")
    return ", ".join(shown) or "image buttons"


def path_map_tsv(export):
    """`_ref/PATH-MAP.tsv`: one sorted row per script (account names already normalized in every path)."""
    def cell(value):
        return re.sub(r"[\t\r\n]+", " ", str(value))

    rows = []
    for node in export.scripts:
        lines = 0 if node.text is None else node.text.count("\n") + (0 if node.text.endswith("\n") or not node.text else 1)
        rows.append((node.logical, node.readable or "", str(node.rojo or "").replace("\\", "/"), node.cls, lines))
    rows.sort()
    out = ["roblox_path\treadable_path\tsrc_path\tclass\tlines"]
    out.extend("\t".join(cell(c) for c in row) for row in rows)
    return "\n".join(out) + "\n"


def rate(metric):
    return f"{metric['resolved']}/{metric['total']} ({metric['percent']}%)" if metric["total"] else "0/0 (N/A)"


def bounded_preview(prefix, entries):
    text = prefix
    for entry in entries:
        if len((text + entry + "\n").encode("utf-8")) > PAGE_BYTES - 100:
            break
        text += entry + "\n"
    return text


_DEPTH_LABEL = {"analyzer": "phân tích riêng", "library-only": "chỉ nhận diện thư viện"}
_OTHER_PAGES = ("GAME-BRAIN.md", "CHANGES.md", "WORLD-TREE.md", "ANTI-CHEAT-MAP.md", "ANIMATION-HOOKS.md", "KEYBINDS.md", "PROMPTS.md", "AGENT-QUICKSTART.md")


def render_readme(directory, graph):
    """`_ref/README.md` (one row per area: depth, what this game has, page, MCP call) and `libraries/list*.md`."""
    libraries = graph.get("libraries") or []
    entries = []
    for lib in libraries:
        title = md(lib["name"]) + (f" {md(lib['version'])}" if lib.get("version") else "")
        package = f"package `{md(lib['package'])}`; " if lib.get("package") else ""
        entries.append(f"### {title} ({md(lib['category'])})\n\n- {package}{lib['scripts']} script; {md(lib['confidence'])} ({md(lib['evidence'])})\n"
                       f"- Gốc: `{md(shorten(lib['root'], 160))}`")
    lib_pages = pages(directory, LIBRARIES_PAGE[:-3], "Thư viện đã nhận diện",
                      entries or ["Không nhận ra thư viện nào trong game này."],
                      "Mỗi mục là một bản thư viện (tên + package + phiên bản). Gốc là module ngắn nhất của bản đó; "
                      "mọi script bên dưới gốc là code thư viện, có thể bỏ qua khi đọc logic game. medium = chỉ khớp dấu hiệu trong code, là đoán.")
    stats = graph.get("stats") or {}
    lines = [
        "# Bắt đầu ở đây (start here)\n",
        f"Game này có {stats.get('files', 0)} script, {len(graph.get('remotes') or [])} remote và {len(libraries)} bản thư viện đã nhận diện. "
        "Mỗi mảng có một dòng: mức phân tích, game này có gì, mở trang nào, gọi MCP nào.\n",
        "- **Dev:** mở trang ở cột Trang. Source dễ đọc nằm trong `readable/`, theo đúng cây game.",
        '- **AI agent:** đọc `AGENT-QUICKSTART.md`, rồi gọi MCP `lookup {"section": "areas"}` để lấy bảng này dạng JSON.',
        "- **Mức phân tích:** phân tích riêng = có bước đọc code riêng cho mảng đó. Chỉ nhận diện thư viện = biết thư viện nào, "
        "bản nào, nằm ở đâu, nhưng chưa biết game dùng nó thế nào.\n",
        "## Các mảng\n",
        "| Mảng | Mức phân tích | Game này có | Trang | MCP |",
        "|---|---|---|---|---|",
    ]
    for area in graph.get("areas") or []:
        have = md(area["foundLabel"])
        if area["libraries"]:
            names = area["libraries"][:6]
            have += "; " + ", ".join(md(name) for name in names) + (f" +{len(area['libraries']) - 6}" if len(area["libraries"]) > 6 else "")
        links = " · ".join(f"[{md(page)}]({quote(page)})" for page in area["pages"])
        lines.append(f"| {md(area['title'])} | {_DEPTH_LABEL.get(area['depth'], md(area['depth']))} | {have} | {links} | `{md(area['mcp'])}` |")
    by_category = collections.defaultdict(list)
    for lib in libraries:
        by_category[lib["category"]].append(lib["name"] + (f" {lib['version']}" if lib.get("version") else ""))
    lines.append(f"\n## Thư viện theo nhóm\n\n[Danh sách đầy đủ]({quote(lib_pages[0])}), {len(lib_pages)} trang.\n")
    for category in sorted(by_category):
        names = sorted(set(by_category[category]))
        lines.append(f"- **{md(category)}:** " + ", ".join(md(name) for name in names[:12]) + (f" +{len(names) - 12}" if len(names) > 12 else ""))
    if not by_category:
        lines.append("- Không nhận ra thư viện nào.")
    lines.append("\n## Trang khác\n")
    lines.append("- " + " · ".join(f"[{page}]({quote(page)})" for page in _OTHER_PAGES))
    lines.append("- Dữ liệu cho máy: `graph.json`, `query.sqlite`, `PATH-MAP.tsv` (đường dẫn game, file dễ đọc, file src).")
    write_file(directory, "README.md", bounded_preview("", lines))


def render(directory, export, graph, hashes):
    if getattr(export, "privacy", None) is not None:
        privacy.set_active(export.privacy)
    canonical = graph["dedup"]["canonicalMap"]
    clone_counts = collections.Counter(canonical.values())
    groups = collections.defaultdict(list)
    for node in export.scripts:
        key = node.segments[0] if len(node.segments) > 1 else "[detached scripts]"
        groups[key].append(node)
    details = {}
    summaries = []
    for group in sorted(groups):
        nodes = sorted(groups[group], key=lambda node: (node.segments, node.cls, node.id))
        stem = "index/" + safe_name(group)[:32] + "~" + digest(group.encode("utf-8"))[:10]
        entries = []
        for node in nodes:
            item = graph["scripts"][node.id]
            anchor = "s-" + digest(node.id.encode("utf-8"))[:12]
            entry = f'<a id="{anchor}"></a>\n\n## {md(node.logical)}\n\n'
            entry += f"Class: {md(node.cls)}; ID: {md(node.id)}; source: {'missing' if node.missing else 'available'}; analysis: {item['parseStatus']}.\n\n"
            label = "Source đọc được"
            if node.id in canonical:
                label = "Source dùng chung"
                entry += f"Bản gốc: {md(export.nodes[canonical[node.id]].logical)}. Context: {md(item.get('executionContext', 'client-only'))}.\n\n"
            entry += f"[{label}](../{quote(node.readable)}) — `{md(node.rojo)}`; offset +{HEADER_LINES}.\n\n"
            for heading, edges in (("REQUIRES", item["requires"]), ("REMOTES", item["remotes"])):
                entry += heading + ":\n\n"
                entry += "\n".join(f"- {md(export.nodes[edge['target']].logical)} — dòng gốc {edge['line']}" + (f"; {md(edge['api'])}; {edge['mode']}; {edge['direction']}" if heading == "REMOTES" else "") for edge in edges) or "- Không có liên kết đã xác định."
                entry += "\n\n"
            entry += "REQUIRED BY:\n\n" + ("\n".join(f"- {md(export.nodes[ident].logical)}" for ident in item["requiredBy"]) or "- Không có.") + "\n\n"
            entry += "EXPORTS: " + (", ".join(f"{md(fn['name'])} (dòng {fn['line']})" for fn in item["exports"]) or "không có hàm xác định") + f"; trạng thái {item['exportsStatus']}."
            entries.append(entry)
        paths = pages(directory, stem, md(group), entries)
        # Locate sections without guessing which pagination page owns the anchor.
        for path in paths:
            text = (directory / path).read_text(encoding="utf-8")
            for anchor in re.findall(r'<a id="(s-[a-f0-9]+)"></a>', text):
                details[anchor] = path
        modules = sum(node.cls == "ModuleScript" for node in nodes)
        summaries.append(f"- [{md(shorten(group, 100))}]({quote(paths[0])}) — {len(nodes)} script, {modules} ModuleScript; {len(paths)} trang chi tiết.")
    overview = pages(directory, "index/overview", "Các nhóm thư mục", [entry.replace("](index/", "](") for entry in summaries])
    index = "# Potassium reference\n\n"
    index += f"{len(export.scripts)} file đọc được; {sum(n.cls == 'ModuleScript' for n in export.scripts)} ModuleScript; {len(graph['remotes'])} remote/bindable.\n\n"
    index += f"Require đã nối: **{rate(graph['stats']['require'])}**. Remote usage đã nối: **{rate(graph['stats']['remote'])}**.\n\n"
    index += f"Source thiếu: {graph['stats']['missingSources']}; file phân tích đầy đủ: {graph['stats']['fullyParsedFiles']}; một phần/không hỗ trợ: {graph['stats']['partialOrUnsupportedFiles']}.\n\n"
    tovek_meta = export.manifest.get("tovek") if isinstance(export.manifest, dict) else None
    if isinstance(tovek_meta, dict) and tovek_meta.get("uniqueBytecodes", 0) > 0:
        t_strict = tovek_meta.get("recoveredStrict", 0)
        t_disp = tovek_meta.get("recoveredDispatcher", 0)
        t_fb = tovek_meta.get("recoveredFallback", 0)
        t_disasm = tovek_meta.get("recoveredDisasm", 0)
        t_unpacked = tovek_meta.get("unpackedContainers", 0)
        t_fail = tovek_meta.get("failed", 0)
        t_hits = (tovek_meta.get("cache") or {}).get("hits", 0)
        t_ver = tovek_meta.get("toolVersion") or tovek_meta.get("mode") or "offline"
        extra_bits = []
        if t_disasm:
            extra_bits.append(f"{t_disasm} bytecode-disasm")
        if t_unpacked:
            extra_bits.append(f"{t_unpacked} RSB1/Zstd unpacked")
        extra_str = (", " + ", ".join(extra_bits)) if extra_bits else ""
        index += f"Offline decompiler ({md(str(t_ver))}): recovered {t_strict} strict, {t_disp} dispatcher, {t_fb} fallback{extra_str}; failed {t_fail}; cache hits {t_hits}.\n\n"
    index += "AI Agent Start Here: [GAME-BRAIN.md](GAME-BRAIN.md) · [FEATURES.md](FEATURES.md) · [FLOWS.md](FLOWS.md) · [PROTOCOL.md](PROTOCOL.md) · [MECHANICS.md](MECHANICS.md) · [AGENT-QUICKSTART.md](AGENT-QUICKSTART.md).\n\n"
    index += "Đọc [CHANGES.md](CHANGES.md) trước, rồi [REMOTES.md](REMOTES.md), [UNRESOLVED.md](UNRESOLVED.md) hoặc header source.\n\n"
    index += f"[Toàn bộ nhóm thư mục]({quote(overview[0])}).\n\n"
    index += "Bản sao chỉ phục vụ đọc. Số dòng source = số dòng bản sao − 10. Tên hậu tố không làm mất tên gốc trong graph.json.\n\n"
    index += "Liên kết là bằng chứng tĩnh trong source, không chứng minh nhánh đã chạy. File lỗi cú pháp/nguồn thiếu được ghi riêng; phần đó có thể chứa thêm tham chiếu chưa đếm được. Mục tiêu 95% không phải bảo đảm độ chính xác hay độ bao phủ runtime.\n"
    write_file(directory, "INDEX.md", bounded_preview(index + "\n", summaries[:20]))

    grouped_edges = collections.defaultdict(list)
    for edge in graph["edges"]:
        if edge["kind"] == "remote":
            grouped_edges[edge["target"]].append(edge)
    remote_entries = []
    for remote in graph["remotes"]:
        node = export.nodes[remote["id"]]
        entry = f"## {md(node.logical)}\n\n{md(node.cls)} — {md(remote['server'])}.\n\n"
        for mode, label in (("send", "Gửi/gọi"), ("listen", "Nghe"), ("handler", "Gán callback"), ("reference", "Chỉ tham chiếu"), ("clear-handler", "Gỡ callback")):
            edges = [edge for edge in grouped_edges[node.id] if edge["mode"] == mode]
            entry += f"{label}:\n\n" + ("\n".join(f"- {md(export.nodes[edge['source']].logical)}:{edge['line']} — {md(edge['api'])}; {edge['direction']}" for edge in edges) or "- Chưa xác định.") + "\n\n"
        remote_entries.append(entry)
    remote_pages = pages(directory, "remotes/list", "Chi tiết remote và bindable", remote_entries, "Các dòng bên dưới là dòng ở source gốc. Chỉ tham chiếu event không được tính là đã đăng ký nghe.")
    remote_doc = f"# Remotes\n\n{len(graph['remotes'])} remote/bindable; usage nối được {rate(graph['stats']['remote'])}.\n\n[Danh sách đầy đủ]({quote(remote_pages[0])}) ({len(remote_pages)} trang).\n\n"
    preview = [f"- {md(shorten(export.nodes[item['id']].logical, 160))} — gửi {len(item['senders'])}, nghe/callback {len(item['listeners'])}; {md(item['server'])}." for item in graph["remotes"][:20]]
    write_file(directory, "REMOTES.md", bounded_preview(remote_doc, preview))

    unresolved_entries = [f"## {md(export.nodes[item['script']].logical)}:{item['line']}\n\n{item['kind']}: {md(item['reason'])}\n\n{('Candidates: ' + ', '.join(md(c) for c in item['candidates']) + chr(10) + chr(10)) if item.get('candidates') else ''}<pre>{html.escape(item['code'])}</pre>" for item in graph["unresolved"]]
    unresolved_pages = pages(directory, "unresolved/list", "Tham chiếu chưa nối được", unresolved_entries)
    write_file(directory, "UNRESOLVED.md", f"# Unresolved\n\n{len(graph['unresolved'])} items. [All entries with source lines and reasons]({quote(unresolved_pages[0])}).\n\nTargets are never guessed and code is never executed.\n")

    change_entries = []
    for item in graph["changes"]:
        detail = json.dumps(item["detail"], ensure_ascii=False, sort_keys=True) if not isinstance(item["detail"], str) else item["detail"]
        change_entries.append(f"## {'CẢNH BÁO WATCH — ' if item['watch'] else ''}{md(item['path'])}\n\n{item['kind']} ({item['collection']}): {md(detail)}")
    change_pages = pages(directory, "changes/list", "Chi tiết thay đổi", change_entries)
    message = "Không có thay đổi đã xác định." if graph["comparisonProvided"] else "Chưa cung cấp snapshot cũ. Lần này tạo baseline; không diễn giải tất cả file thành mới thêm."
    source_note = ""
    if graph.get("comparisonSource") == "auto-same-place":
        source_note = " So với lần export trước trong cùng thư mục (cùng PlaceId)."
    elif graph.get("comparisonSkipped"):
        source_note = f" Không so với lần trước: {md(graph['comparisonSkipped'])}."
    change_doc = f"# Changes\n\n{message if not graph['changes'] else str(len(graph['changes'])) + ' thay đổi; watchlist được xếp trước.'}{source_note}\n\n[Chi tiết đầy đủ]({quote(change_pages[0])}).\n\n"
    change_preview = []
    if graph["comparisonProvided"] and graph["changes"]:
        rem_added = [c["path"] for c in graph["changes"] if c["collection"] == "remotes" and c["kind"] == "added"]
        rem_removed = [c["path"] for c in graph["changes"] if c["collection"] == "remotes" and c["kind"] == "removed"]
        rem_users = [c["path"] for c in graph["changes"] if c["collection"] == "remotes" and c["kind"] == "remote-users"]
        exp_chg = [c for c in graph["changes"] if c["collection"] == "scripts" and c["kind"] == "exports"]
        if any((rem_added, rem_removed, rem_users, exp_chg)):
            change_preview.append("## Breaking / Gameplay Diff Summary\n")
            if rem_added:
                change_preview.append(f"- **Remotes Added ({len(rem_added)})**: " + ", ".join(f"`{md(shorten_path(p, 48))}`" for p in rem_added[:8]))
            if rem_removed:
                change_preview.append(f"- **Remotes Removed ({len(rem_removed)})**: " + ", ".join(f"`{md(shorten_path(p, 48))}`" for p in rem_removed[:8]))
            if rem_users:
                change_preview.append(f"- **Remote Caller/Listener Changes ({len(rem_users)})**: " + ", ".join(f"`{md(shorten_path(p, 48))}`" for p in rem_users[:8]))
            if exp_chg:
                change_preview.append(f"- **Module Export API Changes ({len(exp_chg)})**: " + ", ".join(f"`{md(shorten_path(c['path'], 48))}`" for c in exp_chg[:8]))
            change_preview.append("\n> For full Balance/Data Table value diffs & State Bus diffs, run `potassium-rojo-tui.exe --diff <old-ws> <new-ws> --md` or MCP `get_update_diff`.\n")
    for item in graph["changes"][:20]:
        detail = json.dumps(item["detail"], ensure_ascii=False, sort_keys=True) if not isinstance(item["detail"], str) else item["detail"]
        change_preview.append(f"- {'**CẢNH BÁO WATCH** ' if item['watch'] else ''}{md(shorten(item['path'], 160))}: {item['kind']} — {md(detail[:300])}")
    write_file(directory, "CHANGES.md", bounded_preview(change_doc, change_preview))
    write_file(directory, "watch.txt", "# Effective watchlist; supply --watch from outside _ref to preserve manual edits.\n" + "\n".join(graph["watch"]) + ("\n" if graph["watch"] else ""))

    # --- AI-Agent Suite: PROTOCOL.md + protocol/list*.md ---
    proto_entries = []
    for pitem in graph["protocol"]:
        entry = f"## {md(pitem['logicalPath'])}\n\n"
        entry += f"Class: {md(pitem['className'])} — {md(pitem['server'])}.\n\n"
        if pitem["commands"]:
            cmds = ", ".join(f"`{_clean_inline(c, 48)}`" for c in pitem["commands"][:24])
            entry += f"Detected literal commands/actions ({len(pitem['commands'])}): {cmds}\n\n"
        if pitem.get("clientPacing"):
            entry += "Client pacing (how fast the game's own client sends this; a known-safe pace, NOT the server's limit):\n\n"
            for cmd, rec in list(pitem["clientPacing"].items())[:8]:
                interval = f">={rec['minInterval']:g}s" if rec.get("minInterval") is not None else "interval from config"
                ex = rec.get("example") or {}
                ex_node = export.nodes.get(ex.get("script"))
                where = f", e.g. {md(ex_node.logical)}:{ex.get('line')}" if ex_node is not None else ""
                entry += f"- `{_clean_inline(cmd, 40)}`: {interval} via {', '.join(rec['via'])} ({rec['pacedSites']}/{rec['totalSites']} sites){where}\n"
            if len(pitem["clientPacing"]) > 8 or pitem.get("clientPacingTruncated"):
                entry += "- ... more commands are paced; see graph.json `clientPacing`.\n"
            entry += "\n"
        if pitem["sends"]:
            entry += "Senders & static payload shapes:\n\n"
            for s in pitem["sends"][:40]:
                args_str = ", ".join(_clean_inline(a, 36) for a in s["argShapes"])
                if s["argCount"] > len(s["argShapes"]):
                    args_str += ", ..."
                src_node = export.nodes[s["script"]]
                entry += f"- {md(src_node.logical)}:{s['line']} — `{md(s['api'])}({md(args_str)})` ({s['direction']})\n"
            if len(pitem["sends"]) > 40:
                entry += f"- ... and {len(pitem['sends']) - 40} more call sites.\n"
            entry += "\n"
        if pitem["listeners"]:
            entry += "Listeners & handler parameter signatures:\n\n"
            for l in pitem["listeners"][:40]:
                src_node = export.nodes[l["script"]]
                sig = f"function({', '.join(_clean_inline(x, 24) for x in l['params'])})" if l["params"] is not None else "callback ref"
                entry += f"- {md(src_node.logical)}:{l['line']} — `{md(l['api'])}` -> `{md(sig)}` ({l['direction']})\n"
            if len(pitem["listeners"]) > 40:
                entry += f"- ... and {len(pitem['listeners']) - 40} more listener sites.\n"
            entry += "\n"
        pkeys = pitem.get("payloadKeys")
        if pkeys:
            entry += "Table payload keys (static, identifier keys only):\n\n"
            for dkey, dlabel in (("c2s", "C->S"), ("s2c", "S->C")):
                for slot, rec in sorted((pkeys.get(dkey) or {}).items())[:4]:
                    entry += f"- {dlabel} arg {slot}: `{md(payload_compact(rec, 10))}` via {', '.join(rec['via'])}\n"
            entry += "\n"
        if pitem.get("observedSamples"):
            entry += "Observed runtime samples `[observed-runtime]`:\n\n"
            for obs in pitem["observedSamples"]:
                caller_s = f" from {md(obs['caller'])}" if obs.get("caller") else ""
                entry += f"- `{md(obs['api'])}({md(obs['args'])})` ({md(obs['direction'])}{caller_s})\n"
            entry += "\n"
        proto_entries.append(entry.strip())
    proto_pages = pages(
        directory,
        "protocol/list",
        "Static Remote Protocol Specification",
        proto_entries,
        "Statically inferred argument shapes, literal action strings, and handler parameter names from source code. Runtime spy samples, when provided via --spy-log, are explicitly marked [observed-runtime].",
    )
    cmd_remotes = [p for p in graph["protocol"] if p["commands"]]
    obs_remotes = [p for p in graph["protocol"] if p.get("observedSamples")]
    obs_note = f"; {len(obs_remotes)} enriched with `[observed-runtime]` spy samples" if obs_remotes else ""
    proto_doc = (
        "# Remote Protocol Specification\n\n"
        f"{len(graph['protocol'])}/{len(graph['remotes'])} remotes/bindables have linked call/listener contracts; "
        f"{len(cmd_remotes)} carry literal string command/action discriminators{obs_note}.\n\n"
        f"[Full per-remote protocol contracts]({quote(proto_pages[0])}) ({len(proto_pages)} page(s)) · "
        "[Game Brain](GAME-BRAIN.md) · [Flows](FLOWS.md) · [Mechanics](MECHANICS.md) · [Remotes](REMOTES.md).\n\n"
        "## Top Active Remotes & Detected Commands\n\n"
    )
    pacing_stats = (graph.get("stats") or {}).get("pacing") or {}
    if pacing_stats.get("pacedRemotes"):
        proto_doc = proto_doc.replace(
            "## Top Active Remotes",
            f"`pace` = how fast the game's own client sends a remote ({pacing_stats['pacedRemotes']}/{pacing_stats['remotes']} remotes, "
            f"{pacing_stats['pacedSites']} sites): a known-safe pace, NOT the server's limit; going faster is unverified.\n\n## Top Active Remotes", 1)
    proto_preview = []
    for pitem in graph["protocol"][:25]:
        msig = merge_remote_signature(pitem)
        dir_bits = []
        for key, label in (("c2s", "C->S"), ("s2c", "S->C"), ("local", "local")):
            if key in msig["signature"]:
                dir_bits.append(f"`{label} {md(msig['signature'][key])}` src `{msig['signatureSources'][key]}`")
        if msig["totalSlots"]:
            dir_bits.append(f"typed {msig['typedSlots']}/{msig['totalSlots']}" + (f", absent {msig['absentSlots']}" if msig.get("absentSlots") else ""))
        dir_note = " · " + " · ".join(dir_bits) if dir_bits else ""
        cmd_note = ""
        if pitem["commands"]:
            shown = ", ".join(_clean_inline(c, 26) for c in pitem["commands"][:4])
            more = f" +{len(pitem['commands']) - 4}" if len(pitem["commands"]) > 4 else ""
            cmd_note = f"; cmds: `{md(shown)}{more}`"
        spy_note = ""
        lspy = pitem.get("liveSpy")
        if lspy and lspy.get("count"):
            s_str = _clean_inline(lspy.get("sampleArgs") or "", 48)
            detail = ": " + md(s_str) if s_str else ""
            spy_note = f" `[LIVE-VERIFIED x{lspy['count']}{detail}]`"
        pace_label = pacing_label(pitem.get("clientPacing"))
        pace_note = f" · pace `{md(pace_label)}`" if pace_label else ""
        proto_preview.append(
            f"- **{md(shorten_path(pitem['logicalPath'], 85))}** ({md(pitem['className'])}, "
            f"{len(pitem['sends'])}S/{len(pitem['listeners'])}L){dir_note}{cmd_note}{pace_note}{spy_note}"
        )
    if not proto_preview:
        proto_preview.append("- No statically linked remote protocol contracts detected in this export.")
    write_file(directory, "PROTOCOL.md", bounded_preview(proto_doc, proto_preview))

    # --- AI-Agent Suite: MECHANICS.md + mechanics/list*.md ---
    mech = graph["mechanics"]
    live_ctx = mech.get("gameContext") if isinstance(mech.get("gameContext"), dict) else None
    # Every live attribute is kept: prefix-grouped summaries on WORLD-TREE/MECHANICS, the full list on worldtree/attrs-N.md.
    attr_page_texts = attribute_pages(attribute_sections(live_ctx), md, _clean_inline)
    for number, text in enumerate(attr_page_texts, 1):
        write_file(directory, f"worldtree/attrs-{number}.md", text)
    attr_link = "worldtree/attrs-1.md" if attr_page_texts else None
    mech_entries = []
    if mech["tags"]:
        lines_out = ["## CollectionService Tags (Static Code)\n"]
        for tag, uses in sorted(mech["tags"].items(), key=lambda kv: (-len(kv[1]), kv[0])):
            locs = ", ".join(f"{md(shorten(export.nodes[u['script']].logical, 70))}:{u['line']} ({u['api']})" for u in uses[:6])
            extra = f" +{len(uses) - 6} more" if len(uses) > 6 else ""
            lines_out.append(f"- `{md(_clean_inline(tag, 60))}` ({len(uses)}): {locs}{extra}")
        mech_entries.append("\n".join(lines_out))
    if mech["attributes"]:
        lines_out = ["## Runtime Attributes (GetAttribute / SetAttribute)\n"]
        for attr, uses in sorted(mech["attributes"].items(), key=lambda kv: (-len(kv[1]), kv[0])):
            locs = ", ".join(f"{md(shorten(export.nodes[u['script']].logical, 70))}:{u['line']} ({u['api']})" for u in uses[:5])
            extra = f" +{len(uses) - 5} more" if len(uses) > 5 else ""
            lines_out.append(f"- `{md(_clean_inline(attr, 60))}` ({len(uses)}): {locs}{extra}")
        mech_entries.append("\n".join(lines_out))
    if mech["keybinds"]:
        lines_out = ["## Player Inputs & Keybinds\n"]
        for key, uses in sorted(mech["keybinds"].items(), key=lambda kv: (-len(kv[1]), kv[0])):
            locs = ", ".join(f"{md(shorten(export.nodes[u['script']].logical, 70))}:{u['line']}" for u in uses[:5])
            extra = f" +{len(uses) - 5} more" if len(uses) > 5 else ""
            lines_out.append(f"- `{md(_clean_inline(key, 60))}` ({len(uses)}): {locs}{extra}")
        mech_entries.append("\n".join(lines_out))
    if mech["loops"]:
        lines_out = ["## Active Game Loops (RunService)\n"]
        for item in mech["loops"][:120]:
            lbl = f" (`{md(_clean_inline(item['label'], 48))}`)" if item["label"] else ""
            lines_out.append(f"- {md(export.nodes[item['script']].logical)}:{item['line']} — `{md(item['api'])}`{lbl}")
        if len(mech["loops"]) > 120:
            lines_out.append(f"- ... and {len(mech['loops']) - 120} more loop bindings.")
        mech_entries.append("\n".join(lines_out))
    if mech["marketplaceIds"]:
        lines_out = ["## MarketplaceService Product / GamePass IDs\n"]
        for mid, uses in sorted(mech["marketplaceIds"].items(), key=lambda kv: (-len(kv[1]), kv[0])):
            locs = ", ".join(f"{md(shorten(export.nodes[u['script']].logical, 70))}:{u['line']} ({u['api']})" for u in uses[:5])
            lines_out.append(f"- `{mid}`: {locs}")
        mech_entries.append("\n".join(lines_out))
    if mech["dataTables"]:
        lines_out = ["## Pure-Data / Config Table Modules\n"]
        for tbl in mech["dataTables"][:80]:
            keys_s = ", ".join(_clean_inline(k, 24) for k in tbl["sampleKeys"][:8])
            lines_out.append(f"- [{md(shorten(tbl['logicalPath'], 90))}](../{quote(tbl['readableFile'])}) — {tbl['entries']} entries" + (f"; keys: `{md(keys_s)}`" if keys_s else ""))
        mech_entries.append("\n".join(lines_out))
    if mech["services"]:
        lines_out = ["## Core Roblox Services Used\n"]
        for svc, sids in sorted(mech["services"].items(), key=lambda kv: (-len(kv[1]), kv[0])):
            sample = ", ".join(md(shorten(export.nodes[s].logical, 60)) for s in sids[:6])
            more = f" +{len(sids) - 6} more" if len(sids) > 6 else ""
            lines_out.append(f"- **{md(svc)}** ({len(sids)} scripts): {sample}{more}")
        mech_entries.append("\n".join(lines_out))
    mech_pages = pages(
        directory,
        "mechanics/list",
        "Game Mechanics Surface Index",
        mech_entries,
        "Static code inventory of CollectionService tags, instance attributes, player controls, RunService loops, Marketplace IDs, data tables, and core Roblox services.",
    )
    mech_doc = (
        "# Game Mechanics Surface Index\n\n"
        f"Static inventory: **{len(mech['tags'])}** CollectionService tags, **{len(mech['attributes'])}** runtime attributes, "
        f"**{len(mech['keybinds'])}** input/keybind signals, **{len(mech['loops'])}** RunService loops, "
        f"**{len(mech['marketplaceIds'])}** Marketplace IDs, **{len(mech['dataTables'])}** config/data modules.\n\n"
        f"[Full mechanics index]({quote(mech_pages[0])}) ({len(mech_pages)} page(s)) · "
        "[Game Brain](GAME-BRAIN.md) · [Protocol](PROTOCOL.md) · [Index](INDEX.md).\n\n"
    )
    mech_preview = []
    if live_ctx:
        live_tags = live_ctx.get("collectionTags") if isinstance(live_ctx.get("collectionTags"), list) else []
        live_attrs = live_ctx.get("playerAttributes") if isinstance(live_ctx.get("playerAttributes"), dict) else {}
        live_rs_attrs = live_ctx.get("replicatedStorageAttributes") if isinstance(live_ctx.get("replicatedStorageAttributes"), dict) else {}
        live_ws_attrs = live_ctx.get("workspaceAttributes") if isinstance(live_ctx.get("workspaceAttributes"), dict) else {}
        live_pl_attrs = live_ctx.get("playersAttributes") if isinstance(live_ctx.get("playersAttributes"), dict) else {}
        live_ch_attrs = live_ctx.get("characterAttributes") if isinstance(live_ctx.get("characterAttributes"), dict) else {}
        live_ls = live_ctx.get("leaderstats") if isinstance(live_ctx.get("leaderstats"), list) else []
        live_conns = live_ctx.get("runtimeConnections") if isinstance(live_ctx.get("runtimeConnections"), list) else []
        live_binds = live_ctx.get("runtimeRemoteBindings") if isinstance(live_ctx.get("runtimeRemoteBindings"), list) else []
        live_mods = live_ctx.get("loadedModules") if isinstance(live_ctx.get("loadedModules"), list) else []
        live_runs = live_ctx.get("runningScripts") if isinstance(live_ctx.get("runningScripts"), list) else []
        live_vals = live_ctx.get("configValues") if isinstance(live_ctx.get("configValues"), list) else []
        live_prompts = live_ctx.get("proximityPrompts") if isinstance(live_ctx.get("proximityPrompts"), list) else []
        live_btns = live_ctx.get("uiButtons") if isinstance(live_ctx.get("uiButtons"), list) else []
        if any((live_tags, live_attrs, live_rs_attrs, live_ws_attrs, live_pl_attrs, live_ch_attrs, live_ls, live_conns, live_binds, live_mods, live_runs, live_vals, live_prompts, live_btns)):
            mech_preview.append("## Live Export Context Snapshot\n")
            if live_ls:
                ls_s = ", ".join(f"{md(_clean_inline(x.get('name', '?'), 32))} ({md(str(x.get('className', '?')))})" for x in live_ls[:15] if isinstance(x, dict))
                mech_preview.append(f"- **leaderstats**: {ls_s}")
            for label, amap in (
                ("ReplicatedStorage attributes", live_rs_attrs),
                ("Workspace attributes", live_ws_attrs),
                ("Players attributes", live_pl_attrs),
                ("LocalPlayer attributes", live_attrs),
                ("Character attributes", live_ch_attrs),
            ):
                if amap:
                    mech_preview.append(attribute_summary(label, amap, md, _clean_inline, attr_link, sample=6))
            if live_tags:
                tg_s = ", ".join(f"{md(_clean_inline(t.get('tag', '?'), 32))} ({t.get('count', 0)})" for t in live_tags[:15] if isinstance(t, dict))
                mech_preview.append(f"- **Live CollectionService tags ({len(live_tags)})**: {tg_s}")
            live_snaps = live_ctx.get("moduleSnapshots") if isinstance(live_ctx.get("moduleSnapshots"), list) else []
            if live_snaps:
                def _snap_score(rec):
                    val = rec.get("value") if isinstance(rec, dict) else None
                    if not isinstance(val, dict):
                        return (0, "")
                    scalars = sum(1 for v in val.values() if isinstance(v, (int, float, str, bool)) and v != "<function>")
                    return (-scalars, str(rec.get("path", "")))
                ranked = sorted((r for r in live_snaps if isinstance(r, dict)), key=_snap_score)
                parts = []
                for rec in ranked[:6]:
                    val = rec.get("value") if isinstance(rec.get("value"), dict) else {}
                    keys = ", ".join(md(_clean_inline(str(k), 20)) for k in sorted(val)[:6])
                    parts.append(f"`{md(shorten_path(str(rec.get('path', '?')).replace('.', '/'), 44))}` ({len(val)} keys: {keys})")
                mech_preview.append(f"- **Runtime module config snapshots ({len(live_snaps)}, read-only, loaded modules only)**: " + "; ".join(parts))
            if live_conns or live_binds or live_mods or live_runs:
                invoke_cbs = [c for c in live_conns if isinstance(c, dict) and "OnClientInvoke" in str(c.get("signal", ""))]
                mech_preview.append(
                    f"- **Live runtime telemetry**: {len(live_conns)} active connections (`getconnections`), "
                    f"{len(live_binds)} GC upvalue remote bindings, {len(live_mods)} loaded modules, {len(live_runs)} running scripts"
                )
                if invoke_cbs:
                    inv_s = ", ".join(
                        f"`{md(shorten_path(str(c.get('remotePath', '')).replace('.', '/'), 36))}` <- `{md(shorten_path(str(c.get('script') or c.get('source') or '?').replace('.', '/'), 36))}`"
                        for c in invoke_cbs[:8]
                    )
                    mech_preview.append(f"- **Active `OnClientInvoke` bindings ({len(invoke_cbs)})**: {inv_s}")
            if live_vals:
                val_s = ", ".join(
                    f"{md(_clean_inline(str(v.get('path', '')).split('.')[-1], 24))}={md(_clean_inline(str(v.get('value', 'cfg')), 20))}"
                    for v in live_vals[:10] if isinstance(v, dict)
                )
                mech_preview.append(f"- **Live ValueBase/Config tuning ({len(live_vals)})**: {val_s}")
            if live_prompts:
                # Group duplicate prompts by (parent_stem, actionText, objectText) and show rich fields without truncation
                grouped_p = collections.OrderedDict()
                for p in live_prompts:
                    if not isinstance(p, dict):
                        continue
                    fp = str(p.get("path") or "?")
                    act = str(p.get("actionText") or "")
                    obj = str(p.get("objectText") or "")
                    gk = (re.sub(r"\d+", "#", fp), act, obj)
                    if gk not in grouped_p:
                        grouped_p[gk] = {"sample": p, "count": 0}
                    grouped_p[gk]["count"] += 1
                mech_preview.append(f"- **World ProximityPrompts ({len(live_prompts)} total, {len(grouped_p)} unique groups)**:")
                for gval in list(grouped_p.values())[:10]:
                    sp = gval["sample"]
                    cnt_s = f" (x{gval['count']})" if gval["count"] > 1 else ""
                    attr_s = ""
                    if isinstance(sp.get("attributes"), dict) and sp["attributes"]:
                        attr_s = " | attrs={" + ", ".join(f"{k}={_clean_inline(v, 14)}" for k, v in list(sp["attributes"].items())[:4]) + "}"
                    mech_preview.append(
                        f"  - `{md(_clean_inline(sp.get('path', '?'), 88))}`{cnt_s} | "
                        f"Action=`{md(_clean_inline(sp.get('actionText', ''), 24))}` | "
                        f"Obj=`{md(_clean_inline(sp.get('objectText', ''), 24))}` | "
                        f"Hold={sp.get('holdDuration', 0)}s | Dist={sp.get('maxDistance', 0)} | "
                        f"LOS={sp.get('requiresLineOfSight', True)} | En={sp.get('enabled', True)}{md(attr_s)}"
                    )
            if live_btns:
                labeled = [b for b in live_btns if isinstance(b, dict) and b.get("text")]
                mech_preview.append(f"- **UI Buttons ({len(live_btns)} total, {len(labeled)} labeled)**: " + _button_list(live_btns))
            mech_preview.append("")
    if mech["tags"]:
        mech_preview.append("## Top CollectionService Tags (Static)\n")
        for tag, uses in sorted(mech["tags"].items(), key=lambda kv: (-len(kv[1]), kv[0]))[:12]:
            mech_preview.append(f"- `{md(_clean_inline(tag, 50))}` — {len(uses)} reference(s)")
        mech_preview.append("")
    if mech["attributes"]:
        mech_preview.append("## Top Instance Attributes (Static)\n")
        for attr, uses in sorted(mech["attributes"].items(), key=lambda kv: (-len(kv[1]), kv[0]))[:12]:
            mech_preview.append(f"- `{md(_clean_inline(attr, 50))}` — {len(uses)} reference(s)")
        mech_preview.append("")
    if mech["keybinds"]:
        mech_preview.append("## Top Controls & Keybinds\n")
        for key, uses in sorted(mech["keybinds"].items(), key=lambda kv: (-len(kv[1]), kv[0]))[:12]:
            mech_preview.append(f"- `{md(_clean_inline(key, 50))}` — {len(uses)} reference(s)")
        mech_preview.append("")
    if mech["dataTables"]:
        mech_preview.append("## Largest Data / Config Modules\n")
        for tbl in mech["dataTables"][:10]:
            keys_s = ", ".join(_clean_inline(k, 20) for k in tbl["sampleKeys"][:6])
            mech_preview.append(f"- [{md(shorten(tbl['logicalPath'], 80))}]({quote(tbl['readableFile'])}) — {tbl['entries']} entries" + (f" (`{md(keys_s)}`)" if keys_s else ""))
    write_file(directory, "MECHANICS.md", bounded_preview(mech_doc, mech_preview))

    # --- AI-Agent Suite: GAME-BRAIN.md (llms.txt-style Executive Onboarding) ---
    clone_set = set((graph.get("dedup") or {}).get("canonicalMap") or {})
    place_id = export.manifest.get("placeId") if isinstance(export.manifest, dict) else None
    place_line = f"PlaceId `{place_id}` · " if isinstance(place_id, int) and place_id > 0 else ""
    module_count = sum(n.cls == "ModuleScript" for n in export.scripts)
    local_count = sum(n.cls == "LocalScript" for n in export.scripts)
    server_count = sum(n.cls == "Script" for n in export.scripts)
    rb = graph["stats"].get("remoteBreakdown") or {}
    net_m = rb.get("network")
    bind_m = rb.get("bindable")
    remote_detail = ""
    if isinstance(net_m, dict) and net_m.get("total"):
        remote_detail += f" (network **{rate(net_m)}**"
        if isinstance(bind_m, dict) and bind_m.get("total"):
            remote_detail += f", bindables **{rate(bind_m)}**"
        if rb.get("inferred"):
            remote_detail += f", {rb['inferred']} inferred-child"
        remote_detail += ")"
    dedup_note = f", {len(clone_set)} runtime clones collapsed" if clone_set else ""
    net_arch = graph.get("networkArchitecture") or {}
    arch_line = ""
    if net_arch.get("primaryFamily"):
        fw_txt = f" ({', '.join(net_arch['frameworks'][:5])})" if net_arch.get("frameworks") else ""
        arch_line = f"- **Network architecture**: **{md(net_arch['primaryFamily'])}**{md(fw_txt)}.\n"
        domains = graph.get("executionDomains") or {}
        if domains:
            arch_line += "- **Execution domains**: " + ", ".join(f"{md(k)} {v}" for k, v in domains.items()) + " (see `context=` in `readable/` headers).\n"
        ac_summary = (graph.get("antiCheat") or {}).get("findings") or []
        if ac_summary:
            ac_noise = (graph.get("antiCheat") or {}).get("excludedTotal") or 0
            arch_line += f"- **Anti-cheat signals**: {len(ac_summary)} in [ANTI-CHEAT-MAP.md](ANTI-CHEAT-MAP.md)" + (f" ({ac_noise} noise findings excluded, counted there)" if ac_noise else "") + ".\n"
        if graph.get("packets"):
            arch_line += f"- **Binary packets**: {len(graph['packets'])} decoded packet(s) in [PACKETS.md](PACKETS.md).\n"
        fam_res = [(k, v) for k, v in sorted((net_arch.get("familyResolution") or {}).items())
                   if v.get("resolved", 0) + v.get("unresolved", 0) > 0]
        if fam_res:
            arch_line += "- **Resolution by family**: " + "; ".join(
                f"{md(k)} {v['resolved']}/{v['resolved'] + v['unresolved']} ({v['percent']}%)" for k, v in fam_res) + ".\n"
        if net_arch.get("multiplexerWarning"):
            arch_line += f"- **Architecture advisory**: {md(net_arch['multiplexerWarning'])} {md(net_arch.get('recommendedWorkflow', ''))}\n"
    missing_server = sum(1 for n in export.nodes.values() if n.cls == "Script" and n.missing)
    missing_client = max(0, graph["stats"]["missingSources"] - missing_server)
    missing_detail = (
        f"{missing_server} server-only FE scripts (no client bytecode), {missing_client} client missing"
        if missing_server > 0
        else f"{graph['stats']['missingSources']} missing source"
    )
    brain = (
        "# Game Brain — AI Architecture Overview\n\n"
        f"{place_line}{len(export.scripts)} scripts ({module_count} ModuleScript, {local_count} LocalScript, {server_count} Script{dedup_note}) · "
        f"{len(graph['remotes'])} remotes/bindables.\n\n"
        f"- **Static link coverage**: requires **{rate(graph['stats']['require'])}**, remotes **{rate(graph['stats']['remote'])}**{remote_detail}.\n"
        f"{arch_line}"
        f"- **Parse health**: {graph['stats']['fullyParsedFiles']} fully parsed, {graph['stats']['partialOrUnsupportedFiles']} partial/unsupported, {missing_detail}.\n"
    )
    vlf = graph.get("verifiedLiveFlows") or {}
    if vlf.get("total", 0) > 0:
        kinds_s = ", ".join(f"{k}={v}" for k, v in (vlf.get("byTriggerKind") or {}).items())
        brain += (
            f"- **GC live flow verification**: **{vlf['total']}** active Trigger->Closure traces "
            f"(**{vlf.get('withRemotes', 0)}** holding live Remotes, **{vlf.get('verifiedStaticFlows', 0)}** `[VERIFIED-LIVE]`, "
            f"**{vlf.get('runtimeOnlyFlows', 0)}** `[RUNTIME-ONLY]`"
            + (f"; {md(kinds_s)}" if kinds_s else "")
            + ").\n"
        )
    if isinstance(tovek_meta, dict) and tovek_meta.get("uniqueBytecodes", 0) > 0:
        t_rec = (
            tovek_meta.get("recoveredStrict", 0)
            + tovek_meta.get("recoveredDispatcher", 0)
            + tovek_meta.get("recoveredFallback", 0)
            + tovek_meta.get("recoveredDisasm", 0)
        )
        t_dis = tovek_meta.get("recoveredDisasm", 0)
        t_unp = tovek_meta.get("unpackedContainers", 0)
        extra_t = []
        if t_dis:
            extra_t.append(f"{t_dis} disasm")
        if t_unp:
            extra_t.append(f"{t_unp} unpacked")
        extra_t_s = (", " + ", ".join(extra_t)) if extra_t else ""
        brain += (
            f"- **Offline decompiler**: {md(str(tovek_meta.get('toolVersion') or tovek_meta.get('mode') or 'Tovek'))} "
            f"recovered {t_rec}/{tovek_meta.get('uniqueBytecodes', 0)} unique bytecodes (failed {tovek_meta.get('failed', 0)}{extra_t_s}).\n"
        )
    health = graph.get("decompileHealth") or {}
    if health:
        prov_s = ", ".join(f"{k}={v}" for k, v in (health.get("provenanceCounts") or {}).items())
        score = health.get("nonFallbackReadability")
        score_label = f"{score}/100" if score is not None else "unavailable"
        polish_hint = " — run `--polish` to rename anonymous locals" if score is not None and score < 80 and health.get("totalAnonLocals", 0) > 50 else ""
        brain += (
            f"- **Decompile health**: {health.get('nonFallbackSourceCount', 0)}/{health.get('uniqueScripts', 0)} unique scripts "
            f"have source (readability **{score_label}** on decompiled sources, excluding disassembly). "
            f"Including disassembly, coverage is {health.get('sourceCoverage', 0)}% and readability is "
            f"{health.get('decompiledReadability', 0)}/100. Overall readability is {health.get('averageReadability', 0)}/100 "
            f"({health.get('totalAnonLocals', 0)} anonymous locals, {health.get('missingOrFallbackCount', 0)} missing/Pass-4 fallback"
            + (f"; {md(prov_s)}" if prov_s else "")
            + f"){polish_hint}.\n"
        )
        rt_meta = health.get("roundTrip")
        if isinstance(rt_meta, dict) and rt_meta.get("scoredScripts"):
            rt_conf_s = ", ".join(f"{k}={v}" for k, v in (rt_meta.get("confidenceCounts") or {}).items())
            brain += (
                f"- **Round-trip verification**: {rt_meta.get('exactScripts', 0)}/{rt_meta.get('scoredScripts', 0)} scored scripts exact "
                f"(mean score **{rt_meta.get('meanScore', 0)}**, functions exact {rt_meta.get('functionsExact', 0)}/{rt_meta.get('functionsTotal', 0)}"
                + (f"; confidence {md(rt_conf_s)}" if rt_conf_s else "")
                + ").\n"
            )
    brain += (
        "- **Workspace layout**: read human-named scripts under `_ref/readable/...` (`src/n*/` uses short Rojo node IDs to prevent Windows `MAX_PATH` overflow).\n"
    )
    brain += (
        "\n## Start Here (Recommended Agent Reading Order)\n\n"
        "1. [GAME-BRAIN.md](GAME-BRAIN.md) — Game systems, core hub modules, subsystem map, top remotes, and data tables (this file).\n"
        "2. [FEATURES.md](FEATURES.md) — Named game systems (Shop, Combat ...): client/server scripts, buttons/keys, remotes, button -> remote -> server handler chains, Mermaid per system.\n"
        "3. [GRAPHS.md](GRAPHS.md) — Verified Mermaid architecture graphs (Subsystems, Remote Network Topology, State Bus Dataflow).\n"
        "4. [INTERACTION-SURFACE.md](INTERACTION-SURFACE.md) — Actionable C->S remote calls (by domain + pitfalls), Keybinds -> Remotes, Frame loops & Character/Camera physics mutators.\n"
        "5. [FLOWS.md](FLOWS.md) · [PROTOCOL.md](PROTOCOL.md) — Input/UI/Loop -> Remote chains, client/server contracts, literal commands, live spy payloads & handler signatures.\n"
        "6. [STATE-BUS.md](STATE-BUS.md) · [CLASSES.md](CLASSES.md) · [UI-MAP.md](UI-MAP.md) · [DATA-SCHEMAS.md](DATA-SCHEMAS.md) — Attribute/Tag XREFs (Owner+Type), de-hashed OOP classes, ScreenGui->Remote map & data table schemas.\n"
        "7. [WORLD-TREE.md](WORLD-TREE.md) · [UI-TREE.md](UI-TREE.md) · [MECHANICS.md](MECHANICS.md) — Live Workspace archetypes, PlayerGui tree, attributes, prompts, keybinds & RunService loops.\n"
        "8. [AGENT-QUICKSTART.md](AGENT-QUICKSTART.md) — MCP server (`--mcp`), ready-to-copy `mcp-snippet.json`, & sub-150ms SQLite CLI (`--query`, `--polish`, `--inspect-bytecode`, `--diff`).\n"
        "9. [REMOTES.md](REMOTES.md) · [INDEX.md](INDEX.md) · [CHANGES.md](CHANGES.md) · [UNRESOLVED.md](UNRESOLVED.md).\n\n"
    )
    brain_lines = []
    # Named game systems first: the one-screen answer to "what systems does this game have and where do I start".
    systems = build_features(graph, limit=10).get("features") or []
    if systems:
        brain_lines.append("## Game Systems\n")
        brain_lines.append("Named from shared words in script, ScreenGui and remote names; `(low)` means the name is a guess. Full map: [FEATURES.md](FEATURES.md).\n")
        for feat in systems:
            bits = [f"{feat['scriptCount']} scripts"]
            if feat.get("triggers"):
                bits.append(", ".join(feat["triggers"][:3]))
            if feat.get("remotes"):
                bits.append(f"{len(feat['remotes'])} remote(s)")
            if feat.get("uses"):
                bits.append("uses " + ", ".join(feat["uses"][:3]))
            brain_lines.append(f"- **{md(feat['name'])}** ({feat.get('confidence')}): {md(_clean_inline(' · '.join(bits), 200))}")
            if feat.get("actions"):
                brain_lines.append(f"  - `{_clean_inline(feat['actions'][0], 220).replace('`', chr(39))}`")
        brain_lines.append("")
    # Subsystem Mermaid Flowchart (top 14 deduplicated edges by traffic)
    sub_edges = collections.Counter()
    for e in graph["edges"]:
        if e["source"] in clone_set:
            continue
        src_n = export.nodes.get(e["source"])
        tgt_n = export.nodes.get(e["target"])
        if src_n is None or tgt_n is None:
            continue
        s_sub = _subsystem_name(src_n)
        t_sub = _subsystem_name(tgt_n)
        if s_sub != t_sub:
            sub_edges[(s_sub, t_sub, e["kind"])] += 1
    if sub_edges:
        top_sub = sorted(sub_edges.items(), key=lambda kv: (-kv[1], kv[0]))[:14]
        sub_names = sorted({k[0] for k, _ in top_sub} | {k[1] for k, _ in top_sub})
        sub_ids = {name: f"S{idx}" for idx, name in enumerate(sub_names)}
        brain_lines.append("## Subsystem Dependency Map\n")
        brain_lines.append("```mermaid")
        brain_lines.append("flowchart LR")
        for name, sid in sub_ids.items():
            safe_lbl = _clean_inline(name, 40).replace('"', "'").replace("[", "(").replace("]", ")")
            brain_lines.append(f'    {sid}["{safe_lbl}"]')
        for (s_sub, t_sub, kind), cnt in top_sub:
            arrow = f"-->|{cnt} req|" if kind == "require" else f"-.->|{cnt} rem|"
            brain_lines.append(f"    {sub_ids[s_sub]} {arrow} {sub_ids[t_sub]}")
        brain_lines.append("```\n")
    gameplay_hubs = [h for h in graph["hubs"] if not h.get("isLibrary")]
    library_hubs = [h for h in graph["hubs"] if h.get("isLibrary")]
    if gameplay_hubs or library_hubs:
        brain_lines.append("## Core Hub Modules (Gameplay — Ranked by PageRank & Fan-In)\n")
        shown_hubs = gameplay_hubs[:15] if gameplay_hubs else library_hubs[:15]
        for hub in shown_hubs:
            exps = ", ".join(_clean_inline(fn, 24) for fn in hub["exports"][:5])
            more_e = f" +{hub['exportCount'] - 5}" if hub["exportCount"] > 5 else ""
            exp_txt = f" — exports: `{md(exps)}{more_e}`" if exps else ""
            brain_lines.append(
                f"- [{md(_label_with_collision_hint(hub['logicalPath'], hub['readableFile'], 80))}]({quote(hub['readableFile'])}) "
                f"(used by **{hub['requiredByCount']}**, req {hub['requiresCount']}){exp_txt}"
            )
        if gameplay_hubs and library_hubs:
            lib_brief = ", ".join(
                f"`{md(shorten(h['logicalPath'].split('/')[-1], 24))}` ({h['requiredByCount']})"
                for h in sorted(library_hubs, key=lambda x: (-x["requiredByCount"], x["logicalPath"]))[:6]
            )
            brain_lines.append(f"\n> Library/Package hubs separated from gameplay list ({len(library_hubs)}): {lib_brief}")
        brain_lines.append("")
    if graph["protocol"]:
        brain_lines.append("## Top Active Remotes\n")
        for pitem in graph["protocol"][:10]:
            cmd_txt = ""
            if pitem["commands"]:
                cmds = ", ".join(_clean_inline(c, 22) for c in pitem["commands"][:4])
                cmd_txt = f" — cmds: `{md(cmds)}`"
            inf_tag = " [inferred]" if pitem.get("inferred") else ""
            brain_lines.append(
                f"- **{md(shorten_path(pitem['logicalPath'], 85))}** ({md(pitem['className'])}{inf_tag}, "
                f"{len(pitem['sends'])} send / {len(pitem['listeners'])} listen){cmd_txt}"
            )
        brain_lines.append("")
    gameplay_tables = [t for t in mech["dataTables"] if not t.get("isLibrary")]
    if gameplay_tables:
        brain_lines.append("## Key Data / Config Modules\n")
        for tbl in gameplay_tables[:8]:
            keys_s = ", ".join(_clean_inline(k, 20) for k in tbl["sampleKeys"][:5])
            brain_lines.append(
                f"- [{md(shorten_path(tbl['logicalPath'], 85))}]({quote(tbl['readableFile'])}) "
                f"({tbl['entries']} entries" + (f": `{md(keys_s)}`" if keys_s else "") + ")"
            )
        brain_lines.append("")
    if live_ctx and isinstance(live_ctx.get("services"), dict):
        svc_lines = []
        for sname in ("ReplicatedStorage", "Workspace", "StarterGui"):
            sinfo = live_ctx["services"].get(sname)
            if isinstance(sinfo, dict) and sinfo.get("childCount", 0) > 0:
                tops = [c.get("name", "") for c in (sinfo.get("topChildren") or [])[:8] if isinstance(c, dict) and c.get("name")]
                svc_lines.append(f"- **{sname}** ({sinfo.get('childCount', 0)} children): `{md(_clean_inline(', '.join(tops), 100))}`")
        if svc_lines:
            brain_lines.append("## Live World & Service Layout\n")
            brain_lines.extend(svc_lines)
            brain_lines.append("")
    pitfalls = graph.get("pitfalls") or []
    if pitfalls:
        brain_lines.append("## Static Pitfalls (External-Caller Hazards)\n")
        for pf in pitfalls[:8]:
            tags = []
            if pf.get("inPlaceMutations"):
                muts = ", ".join(f"{m['param']}.{m['field']}" for m in pf["inPlaceMutations"][:2])
                tags.append(f"mutates-param({muts})")
            if pf.get("frozenTables"):
                tags.append(f"table.freeze(x{len(pf['frozenTables'])})")
            if pf.get("antiTamper"):
                kinds = sorted({a["kind"] for a in pf["antiTamper"]})
                tags.append("/".join(kinds))
            brain_lines.append(
                f"- [{md(shorten_path(pf['logicalPath'], 64))}]({quote(pf['readableFile'])}) — `{md(', '.join(tags))}`"
            )
        brain_lines.append("")
    write_file(directory, "GAME-BRAIN.md", bounded_preview(brain, brain_lines))

    # --- AI-Agent Suite: FLOWS.md + flows/list*.md ---
    gameplay_call_counts = collections.Counter()
    gameplay_call_callers = collections.defaultdict(set)
    lib_call_counts = collections.Counter()
    lib_call_callers = collections.defaultdict(set)
    for mc in graph["moduleCalls"]:
        if mc["source"] in clone_set:
            continue
        tgt_node = export.nodes[mc["target"]]
        key = (tgt_node.logical, mc["symbol"])
        if _is_library_node(tgt_node):
            lib_call_counts[key] += 1
            lib_call_callers[key].add(mc["source"])
        else:
            gameplay_call_counts[key] += 1
            gameplay_call_callers[key].add(mc["source"])
    top_gameplay_calls = sorted(gameplay_call_counts.items(), key=lambda kv: (-len(gameplay_call_callers[kv[0]]), -kv[1], kv[0]))
    top_lib_calls = sorted(lib_call_counts.items(), key=lambda kv: (-len(lib_call_callers[kv[0]]), -kv[1], kv[0]))

    dedup_signals = {}
    for sig, uses in mech["gameplaySignals"].items():
        filtered = [u for u in uses if u["script"] not in clone_set]
        dedup_signals[sig] = filtered if filtered else uses

    flow_entries = []
    for fl in graph["flows"][:120]:
        clone_badge = f" *(+{fl['runtimeClones']} runtime clone)*" if fl.get("runtimeClones") else ""
        ver_tag = fl.get("verification")
        ver_badge = f" `[{ver_tag}]`" if ver_tag in {"VERIFIED-LIVE", "RUNTIME-ONLY"} else ""
        parts = [f"## [{md(fl['logicalPath'])}](../{quote(fl['readableFile'])}){ver_badge}{clone_badge}\n"]
        if fl["triggers"]:
            parts.append("- **Triggers**: " + ", ".join(f"`{md(_clean_inline(t, 40))}`" for t in fl["triggers"]))
        if fl.get("liveTriggers"):
            parts.append("- **Live GC Triggers**: " + ", ".join(f"`{md(_clean_inline(t, 44))}`" for t in fl["liveTriggers"]))
        if fl["remotesSent"]:
            parts.append("- **Sends Remotes**: " + ", ".join(f"`{md(_clean_inline(r, 60))}`" for r in fl["remotesSent"]))
        if fl["remotesListened"]:
            parts.append("- **Listens Remotes**: " + ", ".join(f"`{md(_clean_inline(r, 60))}`" for r in fl["remotesListened"]))
        if fl["moduleCalls"]:
            parts.append("- **Calls Module Symbols**: " + ", ".join(f"`{md(_clean_inline(c, 45))}`" for c in fl["moduleCalls"]))
        if fl["gameplaySignals"]:
            parts.append("- **Gameplay/Physics Signals**: " + ", ".join(f"`{md(_clean_inline(s, 32))}`" for s in fl["gameplaySignals"]))
        if fl["attributes"]:
            parts.append("- **Attributes Touched**: " + ", ".join(f"`{md(_clean_inline(a, 32))}`" for a in fl["attributes"]))
        flow_entries.append("\n".join(parts))
    vlf_items = (graph.get("verifiedLiveFlows") or {}).get("items") or []
    if vlf_items:
        vlf_block = ["## GC-Verified Live Flows (Trigger -> Closure -> Remote in RAM)\n"]
        for lf in vlf_items[:60]:
            rems_s = ", ".join(_clean_inline(r.split("/")[-1], 28) for r in lf.get("remotes", [])[:5]) or "(no direct remote upvalue)"
            send_tag = " `[SEND-API]`" if lf.get("hasSendApi") else ""
            loc_s = f"{lf['scriptPath']}:{lf['line']}" if lf.get("line") else lf["scriptPath"]
            vlf_block.append(f"- `[{md(lf['triggerKind'])}]` `{md(_clean_inline(lf['trigger'], 44))}` -> `{md(shorten_path(loc_s, 52))}`{send_tag} -> `{md(rems_s)}`")
        flow_entries.append("\n".join(vlf_block))
    if top_gameplay_calls:
        call_block = ["## Cross-Module Function Call Hotspots (Gameplay)\n"]
        for (mod_path, sym), total_c in top_gameplay_calls[:60]:
            call_block.append(f"- `{md(shorten_path(mod_path, 70))}.{md(_clean_inline(sym, 40))}` — {total_c} call(s) across {len(gameplay_call_callers[(mod_path, sym)])} script(s)")
        flow_entries.append("\n".join(call_block))
    if top_lib_calls:
        lib_block = ["## Library / Package Symbol Calls\n"]
        for (mod_path, sym), total_c in top_lib_calls[:25]:
            lib_block.append(f"- `{md(shorten_path(mod_path, 70))}.{md(_clean_inline(sym, 40))}` — {total_c} call(s) across {len(lib_call_callers[(mod_path, sym)])} script(s)")
        flow_entries.append("\n".join(lib_block))
    if dedup_signals:
        sig_block = ["## Gameplay, Combat & Physics Signals\n"]
        for sig, uses in sorted(dedup_signals.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            sample = ", ".join(f"{md(shorten_path(export.nodes[u['script']].logical, 60))}:{u['line']}" for u in uses[:6])
            extra = f" +{len(uses) - 6} more" if len(uses) > 6 else ""
            sig_block.append(f"- `{md(sig)}` ({len(uses)}): {sample}{extra}")
        flow_entries.append("\n".join(sig_block))
    flow_pages = pages(
        directory,
        "flows/list",
        "Execution Flows & Cross-Module Call Graph",
        flow_entries,
        "Static correlation of UI/input/loop triggers, outbound remotes, cross-module function calls, and character/combat signals (runtime GUI/character clones deduplicated).",
    )
    trigger_remote_count = sum(1 for f in graph["flows"] if f["triggers"] and f["remotesSent"])
    total_gameplay_calls = sum(gameplay_call_counts.values())
    clone_flow_note = f" ({len(clone_set)} runtime clones collapsed)" if clone_set else ""
    vlf_meta = graph.get("verifiedLiveFlows") or {}
    vlf_head = (
        f" · **{vlf_meta.get('total', 0)}** GC live flows "
        f"(**{vlf_meta.get('verifiedStaticFlows', 0)}** `[VERIFIED-LIVE]`, **{vlf_meta.get('runtimeOnlyFlows', 0)}** `[RUNTIME-ONLY]`)"
        if vlf_meta.get("total", 0) > 0
        else ""
    )
    flows_doc = (
        "# Execution Flows & Cross-Module Call Graph\n\n"
        f"**{len(graph['flows'])}** unique flow scripts{clone_flow_note} (**{trigger_remote_count}** directly link Input/UI/Loop triggers to outbound Remotes{vlf_head}); "
        f"**{total_gameplay_calls}** gameplay cross-module calls (**{len(gameplay_call_counts)}** symbols, plus {sum(lib_call_counts.values())} library calls); "
        f"**{len(dedup_signals)}** gameplay/physics signal types.\n\n"
        f"[Full execution flows & call graph]({quote(flow_pages[0])}) ({len(flow_pages)} page(s)) · "
        "[Game Brain](GAME-BRAIN.md) · [Protocol](PROTOCOL.md) · [Mechanics](MECHANICS.md).\n\n"
    )
    flows_preview = []
    if graph["flows"]:
        flows_preview.append("## Top Input / UI / Loop -> Remote Chains\n")
        for fl in graph["flows"][:14]:
            trig_s = ", ".join(_clean_inline(t, 24) for t in fl["triggers"][:3]) or "direct"
            rem_labels = _disambiguate_remote_labels(fl["remotesSent"])
            rem_s = ", ".join(rem_labels[:3]) or "none"
            c_tag = f" (+{fl['runtimeClones']}c)" if fl.get("runtimeClones") else ""
            v_tag = f" `[{fl['verification']}]`" if fl.get("verification") in {"VERIFIED-LIVE", "RUNTIME-ONLY"} else ""
            flows_preview.append(
                f"- [{md(shorten_path(fl['logicalPath'], 64))}]({quote(fl['readableFile'])}){v_tag}{c_tag} — "
                f"`{md(trig_s)}` -> `{md(rem_s)}`"
            )
        flows_preview.append("")
    if vlf_items:
        with_rem = [x for x in vlf_items if x.get("remotes")]
        shown_vlf = (with_rem[:10] if with_rem else vlf_items[:8])
        flows_preview.append("## GC-Verified Live Flows (Trigger -> Closure -> Remote in RAM)\n")
        for lf in shown_vlf:
            rem_names = [_clean_inline(r.split("/")[-1], 22) for r in lf.get("remotes", [])[:3]]
            rem_extra = f" +{len(lf.get('remotes', [])) - 3}" if len(lf.get("remotes", [])) > 3 else ""
            rem_s = (", ".join(rem_names) + rem_extra) if rem_names else "no direct remote"
            send_t = " `[SEND]`" if lf.get("hasSendApi") else ""
            trig_disp = shorten_path(lf["trigger"].replace(".", "/"), 42)
            flows_preview.append(
                f"- `[{md(lf['triggerKind'])}]` `{md(trig_disp)}` -> "
                f"`{md(shorten_path(lf['scriptPath'], 40))}:{lf.get('line', 0)}`{send_t} -> `{md(rem_s)}`"
            )
        flows_preview.append("")
    if top_gameplay_calls or top_lib_calls:
        flows_preview.append("## Most-Called Cross-Module Symbols (Gameplay)\n")
        shown_calls = top_gameplay_calls[:14] if top_gameplay_calls else top_lib_calls[:14]
        shown_callers = gameplay_call_callers if top_gameplay_calls else lib_call_callers
        for (mod_path, sym), total_c in shown_calls:
            flows_preview.append(
                f"- `{md(shorten(mod_path.split('/')[-1], 32))}.{md(_clean_inline(sym, 32))}` "
                f"— **{total_c}** call(s) from {len(shown_callers[(mod_path, sym)])} script(s)"
            )
        if top_gameplay_calls and top_lib_calls:
            lib_s = ", ".join(
                f"`{md(shorten(mp.split('/')[-1], 20))}.{md(_clean_inline(s, 20))}` ({c})"
                for (mp, s), c in top_lib_calls[:5]
            )
            flows_preview.append(f"\n> Library/Package symbols separated ({len(top_lib_calls)}): {lib_s}")
        flows_preview.append("")
    if dedup_signals:
        flows_preview.append("## Gameplay / Combat / Physics Signals\n")
        for sig, uses in sorted(dedup_signals.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:10]:
            flows_preview.append(f"- `{md(sig)}` — {len(uses)} reference(s)")
    write_file(directory, "FLOWS.md", bounded_preview(flows_doc, flows_preview))

    # --- AI-Agent Suite: STATE-BUS.md + statebus/list*.md (Owner + Type + Full XREF List) ---
    sbus = graph.get("stateBus") or {"attributes": [], "tags": []}
    attr_bus = sbus.get("attributes") or []
    tag_bus = sbus.get("tags") or []
    cross_attrs = sum(1 for a in attr_bus if a.get("crossScriptBus"))
    cross_tags = sum(1 for t in tag_bus if t.get("crossScriptBus"))

    def _fmt_attr_head(item):
        ow = item.get("owner") or "Instance"
        ty = item.get("valueType")
        base = f"{ow}.{_clean_inline(item['key'], 38)}"
        return f"{base}: {ty}" if ty else base

    _skey = source_key_fn(export)
    bus_full_entries = []
    if attr_bus:
        lines_a = ["## All Attributes (Owner.Name: Type — Writers -> Readers / Listeners)\n"]
        for item in attr_bus:
            badge = " `[BUS]`" if item.get("crossScriptBus") else ""
            w_s = ", ".join(shorten_path(x["logicalPath"], 34) + f":{x['line']}" for x in _dedupe_bus(item["writers"], _skey)[:5]) or "none"
            r_s = ", ".join(shorten_path(x["logicalPath"], 34) + f":{x['line']}" for x in _dedupe_bus(item["listeners"] + item["readers"], _skey)[:5]) or "none"
            lines_a.append(
                f"- `{md(_fmt_attr_head(item))}`{badge} ({item['writerCount']}W/{item['readerCount']}R/{item['listenerCount']}L) "
                f"— writes: `{md(w_s)}` -> reads/listens: `{md(r_s)}`"
            )
        bus_full_entries.append("\n".join(lines_a))
    if tag_bus:
        lines_t = ["## All CollectionService Tags\n"]
        for item in tag_bus:
            badge = " `[BUS]`" if item.get("crossScriptBus") else ""
            w_s = ", ".join(shorten_path(x["logicalPath"], 34) + f":{x['line']}" for x in _dedupe_bus(item["writers"], _skey)[:5]) or "none"
            r_s = ", ".join(shorten_path(x["logicalPath"], 34) + f":{x['line']}" for x in _dedupe_bus(item["listeners"] + item["readers"], _skey)[:5]) or "none"
            lines_t.append(
                f"- `{md(_clean_inline(item['key'], 42))}`{badge} ({item['writerCount']}W/{item['readerCount']}R/{item['listenerCount']}L) "
                f"— writes: `{md(w_s)}` -> reads/listens: `{md(r_s)}`"
            )
        bus_full_entries.append("\n".join(lines_t))
    bus_pages = pages(directory, "statebus/list", "Full Reactive State Bus XREFs", bus_full_entries, "Complete list of Attributes (with inferred Owner + Type) and CollectionService Tags.")
    bus_doc = (
        "# Reactive State Bus XREFs (Attributes & CollectionService Tags)\n\n"
        f"**{len(attr_bus)}** attributes (**{cross_attrs}** cross-script buses with writers + readers/listeners) · "
        f"**{len(tag_bus)}** CollectionService tags (**{cross_tags}** cross-script buses).\n\n"
        f"[Full state bus list]({quote(bus_pages[0])}) ({len(bus_pages)} page(s)) · "
        "[Game Brain](GAME-BRAIN.md) · [Classes](CLASSES.md) · [Protocol](PROTOCOL.md) · [Mechanics](MECHANICS.md).\n\n"
    )
    bus_preview = []
    if attr_bus:
        bus_preview.append("## Attribute State Bus (Owner.Name: Type — Writers -> Readers / Listeners)\n")
        for item in attr_bus[:26]:
            badge = " `[BUS]`" if item.get("crossScriptBus") else ""
            w_s = ", ".join(shorten(x["logicalPath"].split("/")[-1], 24) + f":{x['line']}" for x in _dedupe_bus(item["writers"], _skey)[:3]) or "none"
            r_s = ", ".join(shorten(x["logicalPath"].split("/")[-1], 24) + f":{x['line']}" for x in _dedupe_bus(item["listeners"] + item["readers"], _skey)[:3]) or "none"
            bus_preview.append(
                f"- `{md(_fmt_attr_head(item))}`{badge} ({item['writerCount']}W / {item['readerCount']}R / {item['listenerCount']}L) "
                f"— writes: `{md(w_s)}` -> reads/listens: `{md(r_s)}`"
            )
        bus_preview.append("")
    if tag_bus:
        bus_preview.append("## CollectionService Tag Bus (Add/Remove -> HasTag / AddedSignal)\n")
        for item in tag_bus[:18]:
            badge = " `[BUS]`" if item.get("crossScriptBus") else ""
            w_s = ", ".join(shorten(x["logicalPath"].split("/")[-1], 24) + f":{x['line']}" for x in _dedupe_bus(item["writers"], _skey)[:3]) or "none"
            r_s = ", ".join(shorten(x["logicalPath"].split("/")[-1], 24) + f":{x['line']}" for x in _dedupe_bus(item["listeners"] + item["readers"], _skey)[:3]) or "none"
            bus_preview.append(
                f"- `{md(_clean_inline(item['key'], 42))}`{badge} ({item['writerCount']}W / {item['readerCount']}R / {item['listenerCount']}L) "
                f"— writes: `{md(w_s)}` -> reads/listens: `{md(r_s)}`"
            )
    bus_preview.extend(_app_state_lines(sbus.get("appState")) + _player_data_lines(sbus.get("playerData")))
    if not bus_preview:
        bus_preview.append("- No Attribute or CollectionService Tag state buses detected.")
    write_file(directory, "STATE-BUS.md", bounded_preview(bus_doc, bus_preview))

    # --- AI-Agent Suite: CLASSES.md (Gameplay OOP Catalog; Roblox Core & Libraries collapsed) ---
    all_classes = graph.get("classes") or []
    gameplay_classes = [c for c in all_classes if not c.get("isLibrary") and not c.get("isRobloxCore")]
    core_classes = [c for c in all_classes if c.get("isRobloxCore")]
    lib_classes = [c for c in all_classes if c.get("isLibrary") and not c.get("isRobloxCore")]
    cls_doc = (
        "# OOP Class & Metatable Catalog\n\n"
        f"**{len(gameplay_classes)}** gameplay classes "
        f"(plus {len(core_classes)} Roblox Core/PlayerModule & {len(lib_classes)} library classes collapsed below) "
        "recovered from `.__index` / `setmetatable` patterns.\n\n"
        "[Game Brain](GAME-BRAIN.md) · [State Bus](STATE-BUS.md) · [Flows](FLOWS.md) · [Protocol](PROTOCOL.md).\n\n"
    )
    cls_preview = []
    shown_cls = gameplay_classes[:28] if gameplay_classes else all_classes[:28]
    for c in shown_cls:
        ctor_s = ", ".join(f"{m['name']}({m['params'][:32]})" for m in c.get("constructors", [])[:2])
        meth_s = ", ".join(m["name"] for m in c.get("methods", [])[:6])
        more_m = f" +{len(c.get('methods', [])) - 6}" if len(c.get("methods", [])) > 6 else ""
        fld_s = ", ".join(c.get("fields", [])[:5])
        inh_s = f" extends `{md(c['inherits'])}`" if c.get("inherits") else ""
        parts = [f"- **{md(_clean_inline(c['name'], 36))}**{inh_s} in [{md(_label_with_collision_hint(c['logicalPath'], c['readableFile'], 64))}]({quote(c['readableFile'])}) (used by {c.get('requiredByCount', 0)})"]
        if ctor_s:
            parts.append(f"ctor: `{md(_clean_inline(ctor_s, 60))}`")
        if meth_s:
            parts.append(f"methods: `{md(_clean_inline(meth_s, 80))}{more_m}`")
        if fld_s:
            parts.append(f"fields: `{md(_clean_inline(fld_s, 60))}`")
        cls_preview.append(" — ".join(parts))
    if gameplay_classes and (core_classes or lib_classes):
        sup_names = ", ".join(f"`{md(_clean_inline(c['name'], 24))}`" for c in (core_classes + lib_classes)[:8])
        cls_preview.append(f"\n> Roblox Core / Default PlayerModule ({len(core_classes)}) & Library ({len(lib_classes)}) classes separated: {sup_names}")
    if not cls_preview:
        cls_preview.append("- No `.__index` OOP metatable classes detected in this export.")
    write_file(directory, "CLASSES.md", bounded_preview(cls_doc, cls_preview))

    # --- AI-Agent Suite: GRAPHS.md (Verified Mermaid Architecture Diagrams) ---
    write_file(
        directory,
        "GRAPHS.md",
        build_graphs_markdown(export, graph, _subsystem_name, _is_library_node, bounded_preview),
    )

    # --- AI-Agent Suite: UI-MAP.md (ScreenGui -> Button -> Script -> Remote Map) ---
    write_file(
        directory,
        "UI-MAP.md",
        render_ui_map_markdown(
            graph.get("uiMap") or [],
            md,
            quote,
            shorten_path,
            _clean_inline,
            _disambiguate_remote_labels,
            bounded_preview,
        ),
    )

    # --- AI-Agent Suite: DATA-SCHEMAS.md, WORLD-TREE.md, UI-TREE.md ---
    schema_main, schema_pages = render_data_schemas_markdown(graph.get("dataSchemas") or [], md, quote, shorten_path, _clean_inline, bounded_preview)
    write_file(directory, "DATA-SCHEMAS.md", schema_main)
    for number, text in enumerate(schema_pages, 1):
        write_file(directory, f"dataschemas/schema-{number}.md", text)
    write_file(
        directory,
        "WORLD-TREE.md",
        render_world_tree_markdown(live_ctx, md, _clean_inline, bounded_preview, attr_link=attr_link),
    )
    write_file(
        directory,
        "UI-TREE.md",
        render_ui_tree_markdown(live_ctx, md, _clean_inline, bounded_preview),
    )

    # --- AI-Agent Suite: mcp-config.json, mcp-snippet.json & AGENT-QUICKSTART.md ---
    exe_cmd = str(getattr(export, "tui_exe", None) or "potassium-rojo-tui.exe").replace("\\", "/")
    ws_path = str(export.root.resolve()).replace("\\", "/")
    if ws_path.startswith("//?/"):
        ws_path = ws_path[4:]
    mcp_cfg = {
        "mcpServers": {
            "roblox-game-ref": {
                "command": exe_cmd,
                "args": ["--mcp", ws_path],
            }
        }
    }
    write_file(directory, "mcp-config.json", json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n")
    write_file(directory, "mcp-snippet.json", json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n")

    quickstart = (
        f"# AI Agent Quickstart ({len(MCP_VISIBLE_TOOLS)}-Tool MCP, Fast SQLite CLI, Action Surface & Verified Graphs)\n\n"
        "This workspace includes an indexed static knowledge graph (`graph.json`), verified Mermaid diagrams (`GRAPHS.md`), "
        "and auto-provisioned MCP configs for all major AI agents.\n\n"
        "## 1. Auto-Configured MCP Files (Zero Setup)\n\n"
        "When converted or reindexed with `potassium-rojo-tui.exe`, project-local MCP configs are created automatically:\n"
        "- `.mcp.json` — Claude Code, Antigravity, OpenCode, Windsurf, generic MCP clients\n"
        "- `.cursor/mcp.json` — Cursor IDE\n"
        "- `.vscode/mcp.json` — VS Code, GitHub Copilot, Cline\n"
        "- `.roo/mcp.json` — Roo Code\n"
        "- `AGENTS.md` & `CLAUDE.md` — Universal agent onboarding guides\n"
        "- `_ref/mcp-config.json` — Ready-to-copy standard MCP snippet\n\n"
        "If you move this folder later, run `potassium-rojo-tui.exe --setup-mcp <new-folder>` to refresh paths.\n\n"
        "## 2. Ready-to-Copy MCP Config\n\n"
        "```json\n"
        + json.dumps(mcp_cfg, ensure_ascii=False, indent=2)
        + "\n```\n\n"
        f"Exposed MCP tools ({len(MCP_VISIBLE_TOOLS)}): "
        + ", ".join(f"`{name}`" for name in MCP_VISIBLE_TOOLS)
        + ". Start with prompt `onboard-game` or `get_feature_brief {{\"query\": \"<feature>\"}}` for any feature question; deprecated aliases stay callable.\n\n"
        "## 3. Token-Minimal CLI Queries, Graphs, Polishing & Bytecode CFG\n\n"
        "```powershell\n"
        f'"{exe_cmd}" --query "{ws_path}" graph <target> 2 mermaid\n'
        f'"{exe_cmd}" --query "{ws_path}" path <from-script> <to-remote> --compact\n'
        f'"{exe_cmd}" --query "{ws_path}" impact <module-or-attr> 3 --compact\n'
        f'"{exe_cmd}" --query "{ws_path}" dossier <script-substring> --compact\n'
        f'"{exe_cmd}" --query "{ws_path}" statebus [attribute-or-tag]\n'
        f'"{exe_cmd}" --query "{ws_path}" classes [class-filter]\n'
        f'"{exe_cmd}" --query "{ws_path}" health\n'
        f'"{exe_cmd}" --polish "{ws_path}" [--in-place | --out <clean-dir>]\n'
        f'"{exe_cmd}" --inspect-bytecode <file.bin> [--cfg] [--json]\n'
        "```\n\n"
        "## 4. Fast Reading Order (Zero Tooling Needed)\n\n"
        "- [README.md](README.md): one row per area (network, modules, UI, state, player data, ECS...) with depth, page and MCP call; "
        "the same map is `lookup {\"section\": \"areas\"}`. Scripts under a library root in [libraries/list.md](libraries/list.md) are vendor code.\n"
        "- [GAME-BRAIN.md](GAME-BRAIN.md) · [FEATURES.md](FEATURES.md) · [GRAPHS.md](GRAPHS.md) · [UI-MAP.md](UI-MAP.md) · [FLOWS.md](FLOWS.md) · [PROTOCOL.md](PROTOCOL.md) · "
        "[STATE-BUS.md](STATE-BUS.md) · [CLASSES.md](CLASSES.md) · [MECHANICS.md](MECHANICS.md)\n\n"
        "## 5. Re-Indexing & Remote Spy Log Correlation\n\n"
        f'`"{exe_cmd}" --reindex "{ws_path}" --spy-log <remote_spy_log.jsonl>`\n'
    )
    write_file(directory, "AGENT-QUICKSTART.md", quickstart)

    def brief(values):
        text = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
        return f"{len(values)}; " + (text if len(text) <= 300 else text[:297] + "...")

    for node in export.scripts:
        if node.id in canonical:
            continue
        badge = f"; clones: {clone_counts[node.id]}" if node.id in clone_counts else ""
        item = graph["scripts"][node.id]
        anchor = "s-" + digest(node.id.encode("utf-8"))[:12]
        detail = details[anchor] + "#" + anchor
        relative_detail = os.path.relpath(export.ref / details[anchor], (export.ref / node.readable).parent).replace("\\", "/") + "#" + anchor
        header = [f"-- Potassium reference {VERSION}; offset +{HEADER_LINES}; static evidence, not runtime observation{badge}",
                  "-- PATH: " + json.dumps(node.logical, ensure_ascii=False),
                  "-- SOURCE: " + json.dumps(privacy.active().scrub(node.rojo.replace("\\", "/"), ident=True), ensure_ascii=False),
                  "-- REQUIRES: " + brief([export.nodes[edge["target"]].logical for edge in item["requires"]]),
                  "-- REQUIRED BY: " + brief([export.nodes[ident].logical for ident in item["requiredBy"]]),
                  "-- REMOTES: " + brief([export.nodes[edge["target"]].logical + " [" + edge["api"] + "]" for edge in item["remotes"]]),
                  "-- EXPORTS: " + brief([fn["name"] for fn in item["exports"]]),
                  f"-- STATUS: {'missing source' if node.missing else 'source available'}; parse={item['parseStatus']}; exports={item['exportsStatus']}; context={item.get('executionContext', 'client-only')}",
                  "-- DETAILS: " + relative_detail,
                  f"-- Original line = this file line - {HEADER_LINES}; full lists: {detail}"]
        header = [header[0], header[1], header[2]] + [privacy.active().scrub(line) for line in header[3:]]
        assert len(header) == HEADER_LINES and all("\n" not in line and "\r" not in line for line in header)
        prefix = ("\n".join(header) + "\n").encode("utf-8")
        bom = b"\xef\xbb\xbf"
        source = privacy.active().scrub_source(node.raw)
        body = bom + prefix + source[3:] if source.startswith(bom) else prefix + source
        write_file(directory, node.readable, body)
    write_file(directory, "PACKETS.md", render_packets_markdown(
        {"packets": graph.get("packets") or [], "frameworks": sorted({p["framework"] for p in graph.get("packets") or []}), "note": graph.get("packetNote", "")},
        lambda ident: export.nodes[ident].logical if ident in export.nodes else ident))
    write_file(directory, "ANTI-CHEAT-MAP.md", render_anti_cheat_markdown(graph.get("antiCheat") or {}, lambda ident: export.nodes[ident].logical if ident in export.nodes else ident))
    write_file(directory, "ANIMATION-HOOKS.md", render_animation_hooks_markdown(graph.get("animationHooks") or []))
    write_file(directory, "INTERACTION-SURFACE.md", render_interaction_surface_md(graph.get("interactionSurface") or {}, max_bytes=PAGE_BYTES - 256))
    kb_main, kb_pages = render_keybinds_markdown(graph.get("keybinds") or {}, bounded_preview)
    write_file(directory, "KEYBINDS.md", kb_main)
    for kb_name, kb_text in sorted(kb_pages.items()):
        write_file(directory, kb_name, kb_text)
    pr_main, pr_pages = render_prompts_markdown(graph.get("prompts") or {}, bounded_preview)
    write_file(directory, "PROMPTS.md", pr_main)
    for pr_name, pr_text in sorted(pr_pages.items()):
        write_file(directory, pr_name, pr_text)
    render_readme(directory, graph)
    # Clean the typed object (names in strings and keys, known UserId numbers) so graph.json and query.sqlite share it.
    graph = privacy.active().scrub_obj(graph)
    # Brain summaries come from the scrubbed graph, so the query-side fallback for older workspaces gives the same result.
    precompute(graph)
    write_file(directory, "FEATURES.md", render_features_markdown(graph["features"], max_bytes=PAGE_BYTES - 300))
    hashes = privacy.active().scrub_obj(hashes)
    graph["scriptHashesDigest"] = script_hashes_digest(hashes["scripts"])
    graph_raw = json_bytes(graph)
    write_file(directory, "graph.json", graph_raw)
    write_query_sqlite(directory, graph, graph_raw)
    write_file(directory, "hashes.json", json_bytes(hashes))
    write_file(directory, "PATH-MAP.tsv", path_map_tsv(export))
    for name in ("README.md", "INDEX.md", "REMOTES.md", "CHANGES.md", "GAME-BRAIN.md", "INTERACTION-SURFACE.md", "GRAPHS.md", "UI-MAP.md", "DATA-SCHEMAS.md", "WORLD-TREE.md", "UI-TREE.md", "PROTOCOL.md", "PACKETS.md", "ANTI-CHEAT-MAP.md", "ANIMATION-HOOKS.md", "KEYBINDS.md", "PROMPTS.md", "MECHANICS.md", "FLOWS.md", "STATE-BUS.md", "CLASSES.md", "AGENT-QUICKSTART.md", "FEATURES.md"):
        if (directory / name).stat().st_size > PAGE_BYTES:
            raise RefError(f"Summary {name} exceeds the 10000-byte document budget")
    expected = {node.readable for node in export.scripts}
    actual = {path.relative_to(directory).as_posix() for path in (directory / "readable").rglob("*.luau") if path.is_file()}
    if expected != actual or len(actual) != len(export.scripts) - len(canonical):
        raise RefError("Readable paths differ from the canonical script set")
    files = sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file())
    write_file(directory, ".generation.json", json_bytes({"format": FORMAT, "formatVersion": 1, "files": files}))


def _short_list(items, limit=8, width=24):
    items = list(items)
    text = ", ".join(shorten(str(x), width) for x in items[:limit])
    return text + (f" (+{len(items) - limit})" if len(items) > limit else "")


def _app_state_lines(app):
    """STATE-BUS.md: Rodux / Reflex / Charm stores and who dispatches which action."""
    if not app:
        return []
    out = [f"## App state ({app.get('storeTotal', 0)} stores · {app.get('dispatchTotal', 0)} dispatches)\n"]
    for st in app.get("stores", [])[:24]:
        head = f"{st['framework']} {st['kind']}" + (f" `{md(st['name'])}`" if st.get("name") else "")
        bits = [f"in `{md(shorten_path(st['script'], 40))}`"]
        if st.get("stateKeys"):
            bits.append(f"state: `{md(_short_list(st['stateKeys']))}`")
        if st.get("actions"):
            bits.append(f"actions: `{md(_short_list(st['actions']))}`")
        if st.get("slices"):
            bits.append(f"slices: `{md(_short_list(st['slices']))}`")
        if st.get("remotes") or st.get("direction"):
            bits.append(f"sync {st.get('direction', '')} {_short_list(st.get('remotes') or [])}".rstrip())
        out.append(f"- {head} — " + " · ".join(bits))
    for d in app.get("dispatches", [])[:24]:
        to = d.get("target") or d.get("via")
        where = f" -> `{md(shorten_path(to, 34))}`" if to else ""
        handled = f" · handled by `{md(_short_list(p.split('/')[-1] for p in d['handledBy']))}`" if d.get("handledBy") else ""
        out.append(f"- `{md(d['action'])}` {d['op']} from `{md(shorten_path(d['from'], 34))}:{d['line']}`{where}{handled}")
    out.append("")
    return out


def _player_data_lines(pd):
    """STATE-BUS.md: ProfileStore/ProfileService stores and Replica classes (what the server writes, what clients hear)."""
    if not pd:
        return []
    out = ["## Player data (profiles + replicas)\n"]
    for st in pd.get("profileStores", [])[:12]:
        keys = f" — template: `{md(_short_list(st.get('templateKeys') or []))}`" if st.get("templateKeys") else ""
        out.append(f"- {st['framework']} store `{md(st.get('name') or '?')}` in `{md(shorten_path(st['script'], 40))}`{keys}")
    for c in pd.get("replicaClasses", [])[:16]:
        bits = []
        if c.get("dataKeys"):
            bits.append(f"data: `{md(_short_list(c['dataKeys']))}`")
        if c.get("serverWrites"):
            bits.append(f"server writes: `{md(_short_list(c['serverWrites']))}`")
        if c.get("clientListens"):
            bits.append(f"client listens: `{md(_short_list(c['clientListens']))}`")
        if c.get("clientScripts"):
            bits.append(f"clients: `{md(_short_list(p.split('/')[-1] for p in c['clientScripts']))}`")
        out.append(f"- Replica `{md(c['class'])}`" + (" — " + " · ".join(bits) if bits else ""))
    out.append("")
    return out
