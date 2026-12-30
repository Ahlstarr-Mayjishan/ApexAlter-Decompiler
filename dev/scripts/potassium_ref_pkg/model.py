"""Core data structures, constants, and safe filesystem/manifest loaders."""
import collections
import dataclasses
import hashlib
import html
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import unicodedata

from . import privacy

VERSION = "1.0.0"
FORMAT = "potassium-reference"
SCRIPTS = {"Script": ".server.luau", "LocalScript": ".client.luau", "ModuleScript": ".luau"}
REMOTES = {"RemoteEvent", "UnreliableRemoteEvent", "RemoteFunction", "BindableEvent", "BindableFunction"}
SERVICES = set("Workspace Players Lighting MaterialService ReplicatedFirst ReplicatedStorage "
               "ServerScriptService ServerStorage StarterGui StarterPack StarterPlayer SoundService "
               "Teams TextChatService Chat LocalizationService TestService RunService HttpService "
               "CollectionService TweenService UserInputService GuiService CoreGui CorePackages "
               "RobloxReplicatedStorage NetworkClient NetworkServer JointsService InsertService "
               "Debris PhysicsService PathfindingService ContextActionService ContentProvider".split())
SEND_APIS = {
    "FireServer": ({"RemoteEvent", "UnreliableRemoteEvent"}, "client->server"),
    "FireClient": ({"RemoteEvent", "UnreliableRemoteEvent"}, "server->client"),
    "FireAllClients": ({"RemoteEvent", "UnreliableRemoteEvent"}, "server->clients"),
    "InvokeServer": ({"RemoteFunction"}, "client->server"),
    "InvokeClient": ({"RemoteFunction"}, "server->client"),
    "Fire": ({"BindableEvent"}, "local"),
    "Invoke": ({"BindableFunction"}, "local"),
}
EVENT_APIS = {
    "OnClientEvent": ({"RemoteEvent", "UnreliableRemoteEvent"}, "server->client"),
    "OnServerEvent": ({"RemoteEvent", "UnreliableRemoteEvent"}, "client->server"),
    "Event": ({"BindableEvent"}, "local"),
}
CALLBACK_APIS = {
    "OnClientInvoke": ({"RemoteFunction"}, "server->client"),
    "OnServerInvoke": ({"RemoteFunction"}, "client->server"),
    "OnInvoke": ({"BindableFunction"}, "local"),
}
HEADER_LINES = 10
PATH_BUDGET = 240
PAGE_BYTES = 10_000  # Conservative document budget; not a model-specific token count.
MAX_INPUT = 512 * 1024 * 1024


class RefError(Exception):
    pass


def source_lines(text: str) -> list[str]:
    """Source is newline-normalized on load. Unicode separators are ordinary Luau string data."""
    rows = text.split("\n")
    if not rows[-1]:
        rows.pop()
    return rows


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def reparse(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def no_links(path, checked=None):
    """Check every existing component before any resolve/open/delete operation."""
    last = None
    for item in reversed((path, *path.parents)):
        if checked is not None and item in checked:
            continue
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise RefError(f"Link/junction is not allowed here: {item}")
        if checked is not None and stat.S_ISDIR(info.st_mode):
            checked.add(item)
        if item == path:
            last = info
    return last


def regular(path, checked=None):
    info = no_links(path, checked)
    if info is None:
        info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise RefError(f"Not a regular file: {path}")
    if info.st_size > MAX_INPUT:
        raise RefError(f"Input exceeds 512 MiB: {path}")
    return info


def read_bytes(path, checked=None):
    before = regular(path, checked)
    with path.open("rb") as handle:
        # BufferedReader.read(n) can reserve n bytes even for a tiny file.
        # The extra byte detects growth without allocating the global budget.
        data = handle.read(min(before.st_size + 1, MAX_INPUT + 1))
    after = regular(path, checked)
    if len(data) != before.st_size or len(data) > MAX_INPUT or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RefError(f"Input changed or exceeds 512 MiB: {path}")
    return data


def read_json(path):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f"Duplicate JSON key {key!r}")
            value[key] = item
        return value
    try:
        return json.loads(read_bytes(path).decode("utf-8-sig"), object_pairs_hook=unique)
    except (UnicodeError, ValueError) as error:
        raise RefError(f"Invalid UTF-8 JSON in {path.name}: {error}") from error


def source_path(root, value, checked=None):
    if not isinstance(value, str) or not value or PureWindowsPath(value).drive or value.startswith(("/", "\\")):
        raise RefError(f"rojoFile must be a relative path inside src/: {value!r}")
    parts = value.replace("\\", "/").split("/")
    if parts[0] != "src" or any(p in ("", ".", "..") or ":" in p or "\x00" in p for p in parts):
        raise RefError(f"Invalid rojoFile path: {value!r}")
    path = root.joinpath(*parts)
    regular(path, checked)
    return path


def md(value):
    value = str(value)
    value = "".join(c if ord(c) >= 32 else f"\\u{ord(c):04x}" for c in value)
    return html.escape(value, quote=False).replace("|", "&#124;").replace("`", "&#96;").replace("[", "&#91;").replace("]", "&#93;")


def utf16_len(value):
    return len(str(value).encode("utf-16-le")) // 2


def shorten(value, limit):
    result = []
    used = 0
    for char in value:
        cost = 2 if ord(char) > 0xFFFF else 1
        if used + cost > limit:
            break
        used += cost
        result.append(char)
    return "".join(result)


_ROBLOX_CORE_SEGMENTS = {
    "playermodule", "cameramodule", "controlmodule", "rbxcharactersounds",
    "playerscriptsloader", "chatscript", "bubblechat", "freecamera",
    "atomicbinding", "windshake", "popperm", "zoomcontroller",
}


def is_roblox_core_segments(segments):
    """True for Roblox default PlayerScripts / core camera / character / wind modules."""
    for seg in segments:
        if str(seg).lower() in _ROBLOX_CORE_SEGMENTS:
            return True
    return False


def normalize_player_segments(segments):
    """Normalize account-specific `Players/<AccountName>/...`: known others -> `<OtherPlayer>`, anything else -> `<LocalPlayer>`."""
    if len(segments) >= 2 and segments[0] == "Players" and segments[1] not in privacy.PLAYER_TOKENS:
        return ("Players", privacy.normalize_account_segment(segments[1]), *segments[2:])
    return tuple(segments)


def normalize_logical_path(path):
    """Normalize account-specific `Players/<AccountName>/...` in slash-separated logical paths."""
    if not path or not path.startswith("Players/"):
        return path
    parts = path.split("/")
    if len(parts) >= 2 and parts[1] not in privacy.PLAYER_TOKENS:
        parts[1] = privacy.normalize_account_segment(parts[1])
        return "/".join(parts)
    return path


def canonical_site_key(logical_path):
    """Map a logical path to the canonical script path used to dedupe `(script, line)` rows."""
    norm = normalize_logical_path(logical_path)
    if not norm:
        return norm
    parts = norm.split("/")
    if len(parts) > 3 and parts[0] == "Players" and parts[1] in privacy.PLAYER_TOKENS:
        root = {
            "PlayerGui": ("StarterGui",),
            "PlayerScripts": ("StarterPlayer", "StarterPlayerScripts"),
            "Backpack": ("StarterPack",),
        }.get(parts[2])
        if root:
            return "/".join((*root, *parts[3:]))
    return norm


_KNOWN_SERVICES = {
    "ReplicatedStorage", "ReplicatedFirst", "ServerScriptService", "ServerStorage", "Lighting",
    "SoundService", "Chat", "TextChatService", "StarterGui", "StarterPack", "StarterPlayer",
}


def _site_rank(path):
    """0 Starter*, 1 other known services, 2 Workspace, 3 Players, 4 anything else."""
    first = (path or "").split("/", 1)[0]
    if first.startswith("Starter"):
        return 0
    if first == "Workspace":
        return 2
    if first == "Players":
        return 3
    if first in _KNOWN_SERVICES:
        return 1
    return 4


def source_key_fn(export):
    """Return `sid -> sha256 of the script source` (None when missing/empty), cached per script id."""
    cache = {}

    def key(sid):
        if sid in cache:
            return cache[sid]
        node = export.nodes.get(sid) if sid is not None else None
        text = getattr(node, "text", None) if node is not None else None
        value = digest(text.encode("utf-8", "surrogatepass")) if text else None
        cache[sid] = value
        return value

    return key


def dedupe_sites(items, path_of, line_of, extra_of=None, source_key_of=None):
    """Return items deduped on (source key or canonical_site_key(path), line[, extra]), groups in
    first-occurrence order; each group is represented by its lowest `_site_rank(path)` item (ties: first)."""
    order = []
    chosen = {}
    for item in items:
        path = path_of(item)
        skey = source_key_of(item) if source_key_of is not None else None
        key = (skey if skey is not None else canonical_site_key(path), line_of(item))
        if extra_of is not None:
            key += (extra_of(item),)
        if key not in chosen:
            order.append(key)
            chosen[key] = item
        elif _site_rank(path) < _site_rank(path_of(chosen[key])):
            chosen[key] = item
    return [chosen[k] for k in order]


_CODE_SPAN_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|quot|#39|#x27|#124|#91|#93|#96);")
_PLAIN_ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'", "&#x27;": "'", "&#91;": "\\[", "&#93;": "\\]", "&#96;": "\\`"}


def _plain_entities(segment, in_table):
    """Replace the entities `md()` produces by plain characters in prose; `|` is escaped only inside table rows."""
    if "&" not in segment:
        return segment

    def repl(match):
        entity = match.group(0)
        if entity == "&#124;":
            return "\\|" if in_table else "|"
        return _PLAIN_ENTITIES[entity]

    return _ENTITY_RE.sub(repl, segment)


def fix_code_spans(text):
    """Undo entity escaping in a rendered Markdown page: fully inside single-line code spans, and as plain
    characters in prose (no `&gt;`/`&#124;` anywhere; `|` is escaped as `\\|` only inside table rows)."""
    out = []
    fenced = False
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            out.append(line)
            continue
        if fenced or "&" not in line and "`" not in line:
            out.append(line)
            continue
        in_table = line.lstrip().startswith("|")
        pieces = []
        last = 0
        for match in _CODE_SPAN_RE.finditer(line):
            pieces.append(_plain_entities(line[last:match.start()], in_table))
            inner = html.unescape(match.group(1))
            if in_table:
                inner = inner.replace("|", "\\|")
            pieces.append(f"`` {inner} ``" if "`" in inner else f"`{inner}`")
            last = match.end()
        pieces.append(_plain_entities(line[last:], in_table))
        out.append("".join(pieces))
    return "\n".join(out)


def shorten_path(path, limit):
    """Shorten a Roblox logical path from the left so the leaf script/remote name stays intact."""
    path = normalize_logical_path(path)
    if utf16_len(path) <= limit:
        return path
    parts = [seg for seg in path.split("/") if seg]
    if not parts:
        return shorten(path, limit)
    leaf = parts[-1]
    if utf16_len(leaf) + 4 >= limit:
        return ".../" + shorten(leaf, max(8, limit - 4))
    kept = [leaf]
    used = utf16_len(leaf) + 4
    for seg in reversed(parts[:-1]):
        need = utf16_len(seg) + 1
        if used + need > limit:
            break
        kept.append(seg)
        used += need
    return ".../" + "/".join(reversed(kept))


def safe_name(value):
    name = unicodedata.normalize("NFC", value)
    name = "".join("_" if ord(c) < 32 or c in '<>:"/\\|?*' else c for c in name).rstrip(" .") or "_"
    reserved = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{n}" for p in ("COM", "LPT") for n in "123456789¹²³"}
    if name.split(".")[0].upper() in reserved:
        name = "_" + name
    if utf16_len(name) > 60:
        name = shorten(name, 47).rstrip(" .") + "~" + digest(value.encode("utf-8"))[:12]
    return name


@dataclasses.dataclass
class Node:
    id: str
    parent: str | None
    name: str
    cls: str
    rojo: str | None
    status: str | None = None
    error: str | None = None
    segments: tuple = ()
    ancestry: tuple = ()
    readable: str | None = None
    raw: bytes | None = None
    text: str | None = None
    sha: str | None = None
    missing: bool = False
    roundtrip: dict | None = None

    @property
    def logical(self):
        return "/".join(self.segments)


LIVE_EVIDENCE_MAX_BYTES = 2 * 1024 * 1024
ROUNDTRIP_REPORT_MAX_BYTES = 16 * 1024 * 1024
_RT_CONFIDENCES = frozenset({"high", "medium", "low", "none"})
_RT_WINNER_RE = re.compile(r"^[A-Za-z0-9_+-]{1,32}$")


ORPHAN_DIR = "_Unparented"


class Export:
    def _merge_live_evidence(self):
        """Fold Live Mode `live-evidence.json` (type-only remote payload shapes) into `gameContext["liveArgShapes"]`.
        Looked up next to the manifest (gen snapshot), else in the receiver's `_stage` sibling while a `gen-*` is being built."""
        candidates = [self.root / "live-evidence.json"]
        if self.root.name.startswith("gen-"):
            candidates.append(self.root.parent / "_stage" / "live-evidence.json")
        for path in candidates:
            try:
                if not path.is_file() or path.is_symlink() or path.stat().st_size > LIVE_EVIDENCE_MAX_BYTES:
                    continue
                data = json.loads(path.read_bytes().decode("utf-8-sig"))
            except (OSError, ValueError, UnicodeError):
                continue
            shapes = data.get("argShapes") if isinstance(data, dict) else None
            if not isinstance(shapes, list):
                continue
            clean = [item for item in shapes[:400] if isinstance(item, dict) and isinstance(item.get("path"), str)
                     and item.get("direction") in ("S->C", "C->S") and isinstance(item.get("types"), list)]
            listeners = data.get("listenerState")
            listeners = [item for item in listeners[:1200] if isinstance(item, dict)
                         and isinstance(item.get("path"), str) and item.get("direction") == "S->C"
                         and item.get("state") in ("connected", "no-listener", "released")] \
                if isinstance(listeners, list) else []
            # Observation times are dropped: graph.json embeds this context and must stay deterministic. Order the records
            # oldest first (stable) before that, so `live_listener_map` still keeps the latest state when two paths match
            # the same remote.
            listeners.sort(key=lambda item: item["at"] if isinstance(item.get("at"), (int, float))
                           and not isinstance(item.get("at"), bool) else 0)
            listeners = [{k: v for k, v in item.items() if k != "at"} for item in listeners]
            timing = data.get("timing")
            timing = [item for item in timing[:400] if isinstance(item, dict) and isinstance(item.get("path"), str)
                      and item.get("direction") == "C->S" and isinstance(item.get("sends"), int) and isinstance(item.get("gaps"), list)] \
                if isinstance(timing, list) else []
            if not clean and not listeners and not timing:
                return
            if not isinstance(self.manifest.get("gameContext"), dict):
                self.manifest["gameContext"] = {}
            if clean:
                self.manifest["gameContext"]["liveArgShapes"] = clean
            if listeners:
                self.manifest["gameContext"]["liveListenerState"] = listeners
            if timing:
                self.manifest["gameContext"]["liveTiming"] = timing
            return

    def __init__(self, directory, spy_events=()):
        raw_root = Path(os.path.abspath(directory))
        no_links(raw_root)
        self.root = raw_root.resolve(strict=True)
        if not self.root.is_dir():
            raise RefError("Export path is not a directory")
        self.ref = self.root / "_ref"
        no_links(self.ref)
        project = read_json(self.root / "default.project.json")
        if not isinstance(project, dict) or not isinstance(project.get("tree"), dict) or project["tree"].get("$path") != "src":
            raise RefError("default.project.json must contain tree.$path = src")
        no_links(self.root / "src")
        if not (self.root / "src").is_dir():
            raise RefError("Missing src/ directory")
        self.manifest = read_json(self.root / "studio-import-manifest.json")
        if not isinstance(self.manifest, dict) or type(self.manifest.get("schemaVersion")) is not int or self.manifest["schemaVersion"] != 2:
            raise RefError("Unsupported studio-import manifest: expected schemaVersion 2")
        self._merge_live_evidence()
        entries = self.manifest.get("nodes")
        if not isinstance(entries, list) or len(entries) > 200_000:
            raise RefError("Manifest nodes must be an array of at most 200000 nodes")
        self.nodes = {}
        self.module_exports = {}
        for entry in entries:
            if not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) for k in ("id", "name", "className")):
                raise RefError("Each node needs string id, name and className")
            ident = entry["id"]
            if not ident or ident in self.nodes:
                raise RefError(f"Duplicate/empty node id: {ident!r}")
            parent = entry.get("parentId")
            rojo = entry.get("rojoFile")
            if parent is not None and not isinstance(parent, str):
                raise RefError(f"Invalid parentId in {ident}")
            if rojo is not None and (not isinstance(rojo, str) or entry["className"] not in SCRIPTS):
                raise RefError(f"Invalid script rojoFile in {ident}")
            for field in ("status", "error"):
                if entry.get(field) is not None and not isinstance(entry[field], str):
                    raise RefError(f"Invalid {field} in {ident}")
            self.nodes[ident] = Node(ident, parent, entry["name"], entry["className"], rojo, entry.get("status"), entry.get("error"),
                                     missing=entry["className"] in SCRIPTS and rojo is None)
        # Account names are learned and rewritten here, once, before names fan out into paths, graph, pages and MCP.
        game_context = self.manifest.get("gameContext")
        self.privacy, rename = privacy.discover_player_names(
            entries, game_context if isinstance(game_context, dict) else None, extra_text_sources=(spy_events,))
        privacy.set_active(self.privacy)
        for node in self.nodes.values():  # every node, scripts included: one clean name feeds paths, headers, links and ids
            clean = self.privacy.scrub(node.name)
            if clean != node.name:
                node.name = clean
        if isinstance(game_context, dict):
            privacy.sanitize_game_context(game_context, self.privacy)
        self.children = collections.defaultdict(list)
        self.by_name = collections.defaultdict(list)
        for node in self.nodes.values():
            if node.parent is not None and node.parent not in self.nodes:
                raise RefError(f"Missing parent {node.parent!r} for {node.id}")
            self.children[node.parent].append(node.id)
            self.by_name[node.parent, node.name].append(node.id)
        for children in self.children.values():
            children.sort()
        pending = collections.deque(self.children[None])
        processed = 0
        while pending:
            ident = pending.popleft()
            node = self.nodes[ident]
            parent = self.nodes.get(node.parent)
            node.segments = (parent.segments if parent else ()) + (node.name,)
            node.ancestry = (parent.ancestry if parent else ()) + (node.cls,)
            processed += 1
            pending.extend(self.children[ident])
        if processed != len(self.nodes):
            raise RefError("Cycle in manifest parent graph")
        self.scripts = [self.nodes[i] for i in sorted(self.nodes) if self.nodes[i].rojo is not None]
        self.checked = set()
        self.stamps = {}
        for path in (self.root / "default.project.json", self.root / "studio-import-manifest.json"):
            info = regular(path)
            self.stamps[path] = (info.st_size, info.st_mtime_ns)
        loaded = {}
        by_sha = {}
        total = 0
        for node in self.scripts:
            path = source_path(self.root, node.rojo, self.checked)
            if path not in loaded:
                raw = read_bytes(path, self.checked)
                total += len(raw)
                if total > MAX_INPUT:
                    raise RefError("Total unique source files exceed 512 MiB")
                sha = digest(raw)
                if sha in by_sha:
                    loaded[path] = by_sha[sha]
                else:
                    try:
                        text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
                    except UnicodeError as error:
                        raise RefError(f"Non-UTF-8 source: {node.rojo}") from error
                    text = self.privacy.scrub_source_text(text)  # once per unique file: every analyzer sees clean text
                    entry = (raw, text, sha)
                    by_sha[sha] = entry
                    loaded[path] = entry
                info = regular(path, self.checked)
                self.stamps[path] = (info.st_size, info.st_mtime_ns)
            node.raw, node.text, node.sha = loaded[path]
            node.missing = node.status in {"failed", "missing", "unavailable"} or node.raw == b"-- Source unavailable in export.\n"
        self._load_roundtrip_report()
        self.allocate_paths()

    def _load_roundtrip_report(self):
        """Attach optional `luau_roundtrip.py export` scores/confidence (`roundtrip.json`) to script nodes."""
        candidates = [self.root / "roundtrip.json"]
        if self.root.name.startswith("gen-"):
            candidates.append(self.root.parent / "_stage" / "roundtrip.json")
        for path in candidates:
            try:
                if not path.is_file() or path.is_symlink() or path.stat().st_size > ROUNDTRIP_REPORT_MAX_BYTES:
                    continue
                data = json.loads(path.read_bytes().decode("utf-8-sig"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(data, dict) or data.get("schema") != "luau-roundtrip/1":
                continue
            rows = data.get("scripts")
            if not isinstance(rows, list):
                continue
            by_sha, by_logical = {}, {}
            for row in rows[:50_000]:
                if not isinstance(row, dict):
                    continue
                raw_score = row.get("selectedScore", row.get("bestScore"))
                if not isinstance(raw_score, (int, float)) or isinstance(raw_score, bool) or not 0.0 <= float(raw_score) <= 1.0:
                    continue
                conf = row.get("selectedConfidence")
                if conf not in _RT_CONFIDENCES:
                    conf = "high" if float(raw_score) >= 1.0 else ("medium" if float(raw_score) >= 0.9 else ("low" if float(raw_score) >= 0.6 else "none"))
                merged = row.get("merged") if isinstance(row.get("merged"), dict) else None
                winner = "merged" if (merged and merged.get("swapped")) else str(row.get("best") or "")
                fns = row.get("functions") if isinstance(row.get("functions"), list) else []
                rec = {
                    "score": round(float(raw_score), 4),
                    "confidence": conf,
                    "functionsTotal": len(fns),
                    "functionsExact": sum(
                        1 for fn in fns
                        if isinstance(fn, dict) and isinstance(fn.get("score"), (int, float)) and not isinstance(fn.get("score"), bool) and float(fn["score"]) >= 1.0
                    ),
                }
                if _RT_WINNER_RE.match(winner):
                    rec["winner"] = winner
                sc = row.get("scoredContent") if isinstance(row.get("scoredContent"), dict) else {}
                sel_sha = sc.get("merged") if isinstance(sc.get("merged"), str) else None
                if not sel_sha and isinstance(sc.get("candidates"), list) and isinstance(row.get("best"), str):
                    for pair in sc["candidates"]:
                        if isinstance(pair, list) and len(pair) == 2 and pair[0] == row["best"] and isinstance(pair[1], str):
                            sel_sha = pair[1]
                            break
                if isinstance(sel_sha, str) and len(sel_sha) == 64:
                    by_sha.setdefault(sel_sha, rec)
                rpath = row.get("robloxPath")
                if isinstance(rpath, str) and rpath.strip():
                    norm = normalize_logical_path(self.privacy.scrub(rpath.replace(".", "/")).strip("/"))
                    if norm:
                        by_logical.setdefault(norm.lower(), rec)
            if not by_sha and not by_logical:
                return
            for node in self.scripts:
                if node.missing:
                    continue
                node.roundtrip = (by_sha.get(node.sha) if node.sha else None) or by_logical.get(node.logical.lower())
            return

    def allocate_paths(self):
        directories = {None: ()}
        pending = collections.deque([None])
        for_probe = self.ref / "readable" / "_p" / ("x" * 16 + ".server.luau")
        if utf16_len(for_probe) > PATH_BUDGET:
            raise RefError("Export path is too long for _ref output; move the export to a shorter path")
        outputs = set()
        while pending:
            parent = pending.popleft()
            occupied = {"_p", ORPHAN_DIR.casefold()} if parent is None else set()
            orphans = set()
            for ident in self.children[parent]:
                node = self.nodes[ident]
                base = safe_name(node.name)
                # A script with no service ancestor would otherwise sit loose at the root of readable/.
                orphan = parent is None and node.rojo is not None
                taken = orphans if orphan else occupied
                number = 1
                while True:
                    name = base if number == 1 else f"{base}~{number}"
                    names = {name.casefold()}
                    if node.rojo is not None:
                        names.add((name + SCRIPTS[node.cls]).casefold())
                    if not taken.intersection(names):
                        taken.update(names)
                        break
                    number += 1
                directories[ident] = directories[parent] + (name,)
                if node.rojo is not None:
                    relative = Path("readable", *((ORPHAN_DIR,) if orphan else directories[parent]), name + SCRIPTS[node.cls])
                    if utf16_len(self.ref / relative) > PATH_BUDGET:
                        relative = Path("readable", "_p", digest(json_bytes([node.segments, node.ancestry, node.id]))[:16] + SCRIPTS[node.cls])
                    key = relative.as_posix().casefold()
                    if key in outputs:
                        raise RefError("Readable-path collision (including shortened paths)")
                    outputs.add(key)
                    node.readable = relative.as_posix()
                pending.append(ident)

    def unchanged(self):
        # Parent checks are shared during reads, then rechecked once per phase.
        for directory in self.checked:
            if reparse(directory):
                raise RefError("Input parent changed into a link/junction")
        for path, stamp in self.stamps.items():
            info = regular(path, self.checked)
            if (info.st_size, info.st_mtime_ns) != stamp:
                raise RefError(f"Input changed during analysis: {path.name}")


