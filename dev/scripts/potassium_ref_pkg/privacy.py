"""Privacy helpers shared by every emitter: account-name normalization and attribute value redaction.

Account names are learned once, in `Export.__init__` (`discover_player_names`), and mapped deterministically:
the local player becomes `<LocalPlayer>`, every other player `<OtherPlayer>` (collapsed, so `--diff` between
captures with different accounts stays clean). Node names, `gameContext` and spy-log events are rewritten at that
point, and every emitted text artifact goes through `scrub_text` / `scrub_bytes` as a final safety net.

Attribute values coming from old `.ahl` files may carry raw strings; `redact_attr_*` keep enum-like strings,
numbers and Roblox structs and drop everything that could be personal data.
"""
from __future__ import annotations

import re
import unicodedata

LOCAL_TOKEN = "<LocalPlayer>"
OTHER_TOKEN = "<OtherPlayer>"
USERID_TOKEN = "<UserId>"
STRING_TOKEN = "<string>"
PLAYER_TOKENS = (LOCAL_TOKEN, OTHER_TOKEN)
MIN_NAME_LEN = 3

# Names that are never treated as accounts (engine words, containers); compared case-insensitively.
_RESERVED = frozenset(
    "players player workspace localplayer character humanoid playergui playerscripts backpack startergear leaderstats "
    "model folder part script name default none true false nil game chars guis debris account user username".split())
_NAME_OK = re.compile(r"^\w+(?: \w+)*$")  # a DisplayName may hold single spaces; it is matched as a phrase
_DISPLAY_OK = re.compile(r"^[\w'\u2019\-]+(?: [\w'\u2019\-]+)*$")  # DisplayNames also allow apostrophes and hyphens
_PLACEHOLDER_SEG = re.compile(r"(?:^|_)(?:LocalPlayer|OtherPlayer|UserId)(?:_|$)")  # readable/ or identifier form of a token
CHARACTER_CONTAINERS = frozenset({"Chars", "PlayerCharacters", "Characters"})
_CHARACTER_FINGERPRINT = frozenset({"Animate", "Humanoid", "HumanoidRootPart"})
_PLAYER_CHILDREN = "PlayerGui|PlayerScripts|Backpack|StarterGear|Character|leaderstats|PlayerData"
_STRAY = re.compile(r"(?<![\w])Players(?P<sep>[./])(?P<name>(?!<)[A-Za-z0-9_]{3,20})(?=(?P=sep)(?P<child>" + _PLAYER_CHILDREN + r")(?![\w]))")
_LOCAL_ONLY_CHILDREN = frozenset({"PlayerGui", "PlayerScripts"})  # replicated to the owning client only

_SCHEMA_KEY = re.compile(r"^[a-z][A-Za-z0-9]*$")
_NUMBER_RUN = re.compile(r"(?<!\d)\d{3,15}(?!\d)")  # known-id runs: same 3..15 digit window as the exporter
_HEX_BEFORE = re.compile(r"0[xXbB][0-9A-Fa-f_]*$")
_FRAC_BEFORE = re.compile(r"(?:^|[^A-Za-z0-9_.])\d+\.$")
_EXP_BEFORE = re.compile(r"\d[eE][+-]?$")
_EXP_AFTER = re.compile(r"^[eE][+-]?\d")


def _backslash_run(text, end):
    """Length of the backslash run that ends right before index `end` (the whole run, no lookback cap)."""
    k = end
    while k > 0 and text[k - 1] == "\\":
        k -= 1
    return end - k


def _escape_before(text, s):
    """True when the digits at `s` are a Luau escape: an odd backslash run right before them, or `\\x` / `\\u{` whose
    backslash is itself unescaped."""
    if s >= 3 and text.startswith("\\u{", s - 3):
        return _backslash_run(text, s - 2) % 2 == 1
    if s >= 2 and text.startswith("\\x", s - 2):
        return _backslash_run(text, s - 1) % 2 == 1
    return _backslash_run(text, s) % 2 == 1


def id_spans(text, ids, escapes=False):
    """Spans `(start, end)` of known UserId digit runs (3+ digits, like the exporter's >= 100); a letter or dot may touch the
    run (`Plot123`, `Plots.123.X`), but hex/binary literals, fractions and exponents are left alone. Backslash boundary rule:
    only with `escapes=True` (text that is still escape-encoded source) does an unescaped backslash (odd run, counted in
    full) start an escape (`\\123`, `\\u{123}`) and protect the digits. Decoded string values use `escapes=False`."""
    out = []
    if not ids or not text:
        return out
    for m in _NUMBER_RUN.finditer(text):
        if int(m.group(0)) not in ids:
            continue
        s, e = m.span()
        before = text[max(0, s - 48):s]
        after = text[e:e + 3]
        if ((escapes and _escape_before(text, s)) or _HEX_BEFORE.search(before) or _FRAC_BEFORE.search(before)
                or _EXP_BEFORE.search(before) or (after[:1] == "." and after[1:2].isdigit() and before[-1:] not in (".", "_") and not before[-1:].isalpha())
                or (_EXP_AFTER.match(after) and not before[-1:].isalpha() and before[-1:] != "_")):
            continue
        out.append((s, e))
    return out


def mask_ids(text, ids, token, escapes=False):
    """Replace the spans found by `id_spans` with `token`."""
    spans = id_spans(text, ids, escapes)
    if not spans:
        return text
    out, cursor = [], 0
    for s, e in spans:
        out.append(text[cursor:s])
        out.append(token)
        cursor = e
    out.append(text[cursor:])
    return "".join(out)


_SPECIAL_CHAR = re.compile(r"[-\"'`\[{}]")
_LONG_OPEN = re.compile(r"\[(=*)\[")
_LINE_END = re.compile(r"[\r\n]")
_QUOTE_STOP = {'"': re.compile(r'[\\\r\n"]'), "'": re.compile(r"[\\\r\n']")}
_BACKTICK_STOP = re.compile(r"[\\`{]")
_STRING_WS = re.compile(r"[ \t\r\n\f\v]*")
# One Luau string escape: `\z` + whitespace, `\xHH`, `\ddd` (1-3 digits), `\u{...}`, escaped CRLF, any other `\c`.
_DECODE_ESCAPE = re.compile(r"\\(?:z[ \t\r\n\f\v]*|x(?:[0-9A-Fa-f]{2})?|[0-9]{1,3}|u\{[0-9A-Fa-f]*\}?|\r\n|[\s\S]|)")
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "\r": "\n"}
_BAD_BYTE = b"\xff"  # an invalid escape decodes to a byte that is never valid UTF-8


def _scan_literals(text, out, groups):
    """ONE linear pass over Luau source (mirror of `scanLiterals` in the exporter). Appends one tuple per literal piece:
    `(lit_start, lit_end, content_start, content_end, kind)` with kind `c` comment, `q` short-quoted, `l` long bracket,
    `b` backtick text; `groups` gets the span of each outermost, terminated backtick literal. Code (and the code inside a
    backtick `{...}`) is never in a piece; literals nested in `{...}` are scanned like any other, at any depth (explicit
    stack, no recursion). Unterminated pieces run to end of input; a short string or `--` comment ends at CR or LF; `\\z`
    skips the whitespace after it."""
    n = len(text)
    pos = k = 0
    stack = []  # open backtick literals: [lit_start, segment_start, brace_depth_of_the_current_{...}]
    in_text = False
    while True:
        if in_text:
            e = _BACKTICK_STOP.search(text, k)
            if e is None:
                f = stack[-1]
                out.append((f[0], n, f[1], n, "b"))
                return
            at = e.start()
            ch = text[at]
            if ch == "\\":  # a whole escape is one unit, so `\u{41}` never opens an interpolation
                k = _DECODE_ESCAPE.match(text, at).end()
            elif ch == "`":
                f = stack.pop()
                out.append((f[0], at + 1, f[1], at, "b"))
                if not stack:
                    groups.append((f[0], at + 1))
                in_text = False
                pos = at + 1
            else:  # "{": the code part starts
                f = stack[-1]
                out.append((f[0], at, f[1], at, "b"))
                f[2] = 0
                in_text = False
                pos = at + 1
            continue
        m = _SPECIAL_CHAR.search(text, pos)
        if m is None:
            return
        i = m.start()
        c = text[i]
        if c == "-":
            if text.startswith("-", i + 1):
                m2 = _LONG_OPEN.match(text, i + 2)
                if m2 is not None:
                    level = len(m2.group(1))
                    start = m2.end()
                    close = text.find("]" + "=" * level + "]", start)
                    end = n if close < 0 else close + level + 2
                    out.append((i, end, start, n if close < 0 else close, "c"))
                    pos = end
                else:
                    nl = _LINE_END.search(text, i + 2)
                    end = n if nl is None else nl.start()
                    out.append((i, end, i + 2, end, "c"))
                    pos = n if nl is None else end + 1
            else:
                pos = i + 1
        elif c == '"' or c == "'":
            stop_rx = _QUOTE_STOP[c]
            k2 = i + 1
            while True:
                e = stop_rx.search(text, k2)
                if e is None:
                    stop, closed = n, False
                    break
                at = e.start()
                if text[at] == "\\":
                    if text.startswith("z", at + 1):  # `\z` skips all following whitespace, newlines included
                        k2 = _STRING_WS.match(text, at + 2).end()
                    else:
                        k2 = at + (3 if text.startswith("\r\n", at + 1) else 2)  # `\` + CRLF is one escaped newline
                else:
                    stop, closed = at, text[at] == c
                    break
            out.append((i, stop + 1 if closed else stop, i + 1, stop, "q"))
            pos = stop + 1
        elif c == "[":
            m2 = _LONG_OPEN.match(text, i)
            if m2 is None:
                pos = i + 1
            else:
                level = len(m2.group(1))
                start = m2.end()
                close = text.find("]" + "=" * level + "]", start)
                end = n if close < 0 else close + level + 2
                out.append((i, end, start, n if close < 0 else close, "l"))
                pos = end
        elif c == "`":
            stack.append([i, i + 1, 0])
            in_text = True
            k = i + 1
        elif c == "{":
            if stack:
                stack[-1][2] += 1
            pos = i + 1
        else:  # "}"
            if stack:
                f = stack[-1]
                if f[2] == 0:  # the interpolation ends: backtick text resumes
                    f[1] = k = i + 1
                    in_text = True
                else:
                    f[2] -= 1
            pos = i + 1
_CODE_TOKEN = re.compile(r"[A-Za-z_]\w*|\d+")
_KEY_NUMBER = re.compile(r"(?<!\d)\d{3,15}(?!\d)")
_ENUM_OK = re.compile(r"^[A-Za-z0-9_\-.: ]+$")
_NOT_USER_ID_KEYS = ("placeid", "gameid", "assetid", "productid", "universeid", "groupid", "badgeid")
_NAME_KEY_FOLD = lambda n: unicodedata.normalize("NFKC", n).casefold()  # noqa: E731
USERID_RE = re.compile(r"(?<!\d)\d{6,12}(?!\d)")
_STRUCT_RE = re.compile(
    r"^(?:Vector[23]|Vector[23]int16|CFrame|Color3|UDim2?|NumberRange|NumberSequence|ColorSequence|Rect|BrickColor|Ray|"
    r"Region3|Font|Enum\.[A-Za-z0-9_.]+)(?:\(.*\))?$|^Instance<[\w.]+>$")
_DROP_KEYS = frozenset({"name", "displayname"})


# DisplayNames are free text: skip words that are Luau keywords, Roblox globals/services or common members. Keep in sync
# with the exporter's DisplayName stoplist. Usernames are never skipped.
DISPLAY_STOPLIST = frozenset((
    "and break continue do else elseif end false for function if in local nil not or repeat return then true until while export type "
    "game workspace script shared plugin math string table os task wait spawn print require typeof tostring tonumber pairs ipairs "
    "next select pcall error assert vector color3 cframe instance enum "
    "lighting replicatedstorage serverstorage startergui starterpack starterplayer soundservice runservice "
    "tweenservice httpservice teams chat marketplaceservice userinputservice "
    "player character humanoid health animate name value parent text title tool part model folder main data stats level "
    "coins cash gold team new red blue green admin owner default none "
    "bit32 brickcolor buffer collectionservice contextactionservice coroutine debris debug delay getmetatable physicsservice players "
    "random rawget rawset replicatedfirst serverscriptservice setmetatable textchatservice tick time tweeninfo udim udim2 unpack utf8 "
    "vector2 vector3 warn xpcall").split())


def usable_name(name, display=False) -> bool:
    return (isinstance(name, str) and len(name.strip()) >= MIN_NAME_LEN and not name.startswith("<")
            and name.lower() not in _RESERVED and bool((_DISPLAY_OK if display else _NAME_OK).match(name))
            and not (display and name.strip().lower() in DISPLAY_STOPLIST))


def _tok(token, ident):
    return token.strip("<>") if ident else token


def _fold_map(text):
    """Casefolded text plus, for non-ASCII input, `(starts, ends)`: the original span of every folded character.
    Characters fold as clusters (a base plus its trailing combining marks) so NFD `Rene\u0301` matches `René`."""
    if text.isascii():
        return text.lower(), None
    out, starts, ends = [], [], []
    n, i = len(text), 0
    while i < n:
        j = i + 1
        while j < n and unicodedata.combining(text[j]):
            j += 1
        folded = unicodedata.normalize("NFKC", text[i:j]).casefold()
        out.append(folded)
        starts.extend([i] * len(folded))
        ends.extend([j] * len(folded))
        i = j
    return "".join(out), (starts, ends)


def _blank_spans(text, spans, fill):
    """`text` with every `(start, end, ...)` span overwritten by `fill` characters (same length, so offsets are kept)."""
    out, cursor = [], 0
    for span in sorted(spans):
        if span[0] < cursor:
            continue
        out.append(text[cursor:span[0]])
        out.append(fill * (span[1] - span[0]))
        cursor = span[1]
    out.append(text[cursor:])
    return "".join(out)


class PlayerNames:
    """Known account names -> `<LocalPlayer>` / `<OtherPlayer>`; whole-token, case-sensitive, >= 3 chars."""

    def __init__(self):
        self.names: dict[str, str] = {}
        self._lower: dict[str, str] = {}
        self.user_ids: set[int] = set()
        self._rx = None
        self._cache: dict = {}
        self.accounts: set = set()  # usernames (never skipped)
        self.display: set = set()  # names learned only as DisplayNames
        self._cache_sig = None

    def __bool__(self):
        return bool(self.names)

    def add(self, name, local=False, display=False) -> bool:
        if not usable_name(name, display):
            return False
        if local:
            self.names[name] = LOCAL_TOKEN
        else:
            self.names.setdefault(name, OTHER_TOKEN)
        if display and name not in self.accounts:
            self.display.add(name)
        elif not display:
            self.accounts.add(name)
            self.display.discard(name)
        self._rx = None
        self._cache.clear()
        return True

    def token_for(self, name):
        return self.names.get(name)

    def _regex(self):
        if self._rx is None and self.names:
            lower: dict[str, str] = {}
            for name in sorted(self.names, key=lambda n: (self.names[n] == LOCAL_TOKEN, n)):  # local wins a case clash
                lower[" ".join(_NAME_KEY_FOLD(name).split())] = self.names[name]
            self._lower = lower
            ordered = sorted(lower, key=lambda n: (-len(n), n))
            self._rx = re.compile("|".join(r"\s+".join(re.escape(part) for part in n.split(" ")) for n in ordered), re.IGNORECASE)
        return self._rx

    def _stray_repl(self, match, ident=False):
        name = match.group("name")
        folded = name.strip("_").lower()
        if folded in _RESERVED or folded == "otherplayer" or _PLACEHOLDER_SEG.search(name):
            return match.group(0)  # already a placeholder, or its readable/ folder form (`_LocalPlayer__Alt`)
        known = self.names.get(name)
        token = known or (LOCAL_TOKEN if match.group("child") in _LOCAL_ONLY_CHILDREN else OTHER_TOKEN)
        return "Players" + match.group("sep") + _tok(token, ident)

    def _name_spans(self, text, rx, escapes=False):
        """Spans `(start, end, token)` of known names bounded by a non-letter or a case transition (`Bobby_kills`,
        `ScoreBobbyBonus`; not `Bobsled`). Matching runs on casefolded text; spans map back to the original string."""
        spans = []
        if text.isascii():
            if rx.search(text) is None:  # cheap prefilter: no candidate, no lowercase copy
                return spans
        elif rx.search(unicodedata.normalize("NFKC", text).casefold()) is None:  # whole-text fold runs in C; the index map is built only on a hit
            return spans
        folded, index = _fold_map(text)
        pos, last = 0, 0
        while True:
            m = rx.search(folded, pos)
            if m is None:
                break
            start, end = (m.start(), m.end()) if index is None else (index[0][m.start()], index[1][m.end() - 1])
            before = text[start - 1] if start else ""
            after = text[end] if end < len(text) else ""
            first = text[start]
            ok_before = (not before or not before.isalpha() or (before.islower() and first.isupper())
                         or (before in "abfnrtvz" and start >= 2 and text[start - 2] == "\\"))  # `\n` escape letter, not part of a word
            ok_after = not after or not after.isalpha() or after.isupper()
            if escapes and before == "\\":  # a backslash before the match starts an escape unless itself escaped
                run = 0
                while start - 1 - run >= 0 and text[start - 1 - run] == "\\":
                    run += 1
                if run % 2 == 1:
                    ok_before = False
            if ok_before and ok_after and start >= last:
                spans.append((start, end, self._lower.get(" ".join(m.group(0).split()), OTHER_TOKEN)))
                last = end
                pos = m.end()
            else:
                pos = m.start() + 1
        return spans

    def _replace_names(self, text, rx, ident=False, escapes=False):
        spans = self._name_spans(text, rx, escapes)
        if not spans:
            return text
        out, last = [], 0
        for start, end, token in spans:
            out.append(text[last:start])
            out.append(_tok(token, ident))
            last = end
        out.append(text[last:])
        return "".join(out)

    def scrub(self, text, ids=True, ident=False, escapes=None):
        """`ident=True` yields identifier-safe placeholders (`LocalPlayer`, `UserId`) for script bodies. `escapes` (default:
        same as `ident`) says a backslash may start a Luau escape: true only inside short-quoted/backtick strings."""
        if escapes is None:
            escapes = ident
        if not isinstance(text, str) or len(text) < MIN_NAME_LEN:
            return text
        if len(text) > 160:
            return self._scrub(text, ids, ident, escapes)
        sig = (len(self.names), len(self.user_ids))
        if sig != self._cache_sig:
            self._cache.clear()
            self._cache_sig = sig
        key = (text, ids, ident, escapes)
        hit = self._cache.get(key)
        if hit is None:
            if len(self._cache) > 200_000:
                self._cache.clear()
            hit = self._cache[key] = self._scrub(text, ids, ident, escapes)
        return hit

    def _scrub(self, text, ids, ident, escapes=False):
        if "Players" in text:
            text = _STRAY.sub(lambda m: self._stray_repl(m, ident), text)
        rx = self._regex()
        if rx is not None:
            text = self._replace_names(text, rx, ident, escapes)
        if ids and self.user_ids:
            token = _tok(USERID_TOKEN, ident)
            text = mask_ids(text, self.user_ids, token, escapes)
        return text

    def _match_spans(self, text):
        """Identity matches in a plain (already decoded) string, as sorted `(start, end, label)` with identifier-safe labels:
        `Players.<x>.PlayerGui` names, then account names, then known UserIds (seen with the names already masked)."""
        spans = []
        if "Players" in text:
            for m in _STRAY.finditer(text):
                name = m.group("name")
                if name.strip("_").lower() in _RESERVED or name.strip("_").lower() == "otherplayer" or _PLACEHOLDER_SEG.search(name):
                    continue
                token = self.names.get(name) or (LOCAL_TOKEN if m.group("child") in _LOCAL_ONLY_CHILDREN else OTHER_TOKEN)
                spans.append((m.start("name"), m.end("name"), _tok(token, True)))
        rx = self._regex()
        if rx is not None:
            masked = _blank_spans(text, spans, "\x01") if spans else text
            spans += [(s, e, _tok(t, True)) for s, e, t in self._name_spans(masked, rx, False)]
        if self.user_ids:
            masked = _blank_spans(text, spans, "x") if spans else text
            token = _tok(USERID_TOKEN, True)
            spans += [(s, e, token) for s, e in id_spans(masked, self.user_ids, False)]
        spans.sort()
        return spans

    def _scrub_escaped_literal(self, part):
        """Scrub one string-literal body that holds backslash escapes. The body is decoded to its runtime value (every decoded
        character remembers the source span it came from), identities are matched in the VALUE with the plain-text boundary
        rules (a letter touching a name keeps it; an id may not be part of a number literal), and each match replaces the
        whole source span of its characters with the label. Every other escape stays byte-for-byte. One pass, O(len)."""
        buf, lo, hi = bytearray(), [], []  # runtime value as UTF-8/raw bytes; one source span per byte
        pos = 0

        def plain(frm, to):
            run = part[frm:to]
            if run.isascii():
                buf.extend(run.encode())
                lo.extend(range(frm, to))
                hi.extend(range(frm + 1, to + 1))
                return
            for k, ch in enumerate(run, frm):
                raw = ch.encode("utf-8")
                buf.extend(raw)
                lo.extend([k] * len(raw))
                hi.extend([k + 1] * len(raw))

        for m in _DECODE_ESCAPE.finditer(part):
            s, e = m.span()
            if s > pos:
                plain(pos, s)
            pos = e
            kind = part[s + 1:s + 2]
            if kind == "z":
                continue  # skipped whitespace produces no byte
            value = _BAD_BYTE
            if kind == "x":
                if e - s == 4:
                    value = bytes([int(part[s + 2:e], 16)])
            elif kind and kind in "0123456789":
                code = int(part[s + 1:e])
                if code < 256:
                    value = bytes([code])
            elif kind == "u" and part[s + 2:s + 3] == "{":
                digits = part[s + 3:e].rstrip("}")
                code = int(digits, 16) if digits else -1
                if 0 <= code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
                    value = chr(code).encode("utf-8")
            elif kind:
                value = _SIMPLE_ESCAPES.get(part[s + 1:e], part[s + 1:e] if e - s == 2 else "\n").encode("utf-8")
            buf.extend(value)
            lo.extend([s] * len(value))
            hi.extend([e] * len(value))
        if pos < len(part):
            plain(pos, len(part))
        # Invalid or partial UTF-8 bytes become lone surrogates: never letters or digits, so they never match.
        decoded = buf.decode("utf-8", "surrogateescape")
        spans = self._match_spans(decoded)
        if not spans:
            return part
        if len(decoded) == len(buf):
            starts = None
        else:  # byte offset of every decoded character
            starts, at = [], 0
            for ch in decoded:
                starts.append(at)
                c = ord(ch)
                at += 1 if c < 0x80 or 0xDC80 <= c <= 0xDCFF else 2 if c < 0x800 else 3 if c < 0x10000 else 4
            starts.append(at)
        out, cursor = [], 0
        for start, end, label in spans:
            if starts is not None:
                start, end = starts[start], starts[end]
            s, e = lo[start], hi[end - 1]
            if s < cursor:  # two matches inside one escape: the first label covers both
                continue
            out.append(part[cursor:s])
            out.append(label)
            cursor = e
        out.append(part[cursor:])
        return "".join(out)

    def scrub_source_text(self, text: str) -> str:
        """Scrub names and known UserIds inside comments and string literals only (all Luau string forms); code identifiers and
        keywords are never touched. Quoted and backtick-text literals that hold escapes are matched on their decoded value
        (`_scrub_escaped_literal`), so `"Ca\\x66e"` and `"\\x33\\x32\\x31"` are masked while a `\\xA321` byte followed by `21` is not
        an id. `Players.<x>.PlayerGui` inside those segments is normalized even when no account was learned."""
        if not text or not (self.names or self.user_ids or "Players" in text):
            return text
        pieces = []
        _scan_literals(text, pieces, [])
        out, cursor = [], 0
        for _lit_start, _lit_end, start, end, kind in pieces:
            if start < cursor or end <= start:
                continue
            part = text[start:end]
            if kind in ("q", "b") and "\\" in part:
                new = self._scrub_escaped_literal(part)
            else:
                new = self.scrub(part, ident=True, escapes=False)
            if new != part:
                out.append(text[cursor:start])
                out.append(new)
                cursor = end
        out.append(text[cursor:])
        return "".join(out)

    def scrub_source(self, raw: bytes) -> bytes:
        if not raw:
            return raw
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            return raw
        clean = self.scrub_source_text(text)
        return raw if clean == text else clean.encode("utf-8")

    def scrub_obj(self, value):
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, int) and not isinstance(value, bool) and value in self.user_ids:
            return USERID_TOKEN
        if isinstance(value, float) and value.is_integer() and abs(value) < 1e15 and int(value) in self.user_ids:
            return USERID_TOKEN
        if isinstance(value, list):
            return [self.scrub_obj(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.scrub_obj(item) for item in value)
        if isinstance(value, dict):
            # Schema keys (lowerCamel identifiers such as `new`, `type`) are structure, never account data; game-derived keys
            # (attribute names, paths, capitalised or punctuated keys) are scrubbed.
            return {(self.scrub(k) if not _SCHEMA_KEY.match(k) else k) if isinstance(k, str) else k: self.scrub_obj(v)
                    for k, v in value.items()}
        return value

    def scrub_bytes(self, data: bytes, ids=True) -> bytes:
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            return data
        clean = self.scrub(text, ids)
        return data if clean is text or clean == text else clean.encode("utf-8")

    def learn_text(self, text) -> None:
        """Learn accounts from `Players.<name>.PlayerGui|...` paths in a string (runtime captures, spy logs)."""
        if not isinstance(text, str) or "Players" not in text:
            return
        for m in _STRAY.finditer(text):
            name = m.group("name")
            if name.lower() in _RESERVED or _PLACEHOLDER_SEG.search(name):
                continue
            if m.group("child") in _LOCAL_ONLY_CHILDREN:
                self.add(name, local=True)
            else:
                self.add(name)

    def learn_obj(self, value) -> None:
        if isinstance(value, str):
            self.learn_text(value)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self.learn_obj(item)
        elif isinstance(value, dict):
            for k, v in value.items():
                if isinstance(k, str):
                    self.learn_text(k)
                self.learn_obj(v)


_ACTIVE = PlayerNames()


def set_active(names: PlayerNames) -> None:
    global _ACTIVE
    _ACTIVE = names


def active() -> PlayerNames:
    return _ACTIVE


def scrub_text(text):
    return _ACTIVE.scrub(text)


def scrub_bytes(data, ids=True):
    return _ACTIVE.scrub_bytes(data, ids)


def normalize_account_segment(segment):
    """Second segment of a `Players/<x>/...` path: keep placeholders, map known names, else the local player."""
    if segment in PLAYER_TOKENS:
        return segment
    return _ACTIVE.names.get(segment, LOCAL_TOKEN)


# --------------------------------------------------------------------------------------------- name discovery
def discover_player_names(entries, game_context=None, extra_text_sources=()):
    """Return `(PlayerNames, node_ids_to_rename)` from raw manifest entries (dicts with id/parentId/name/className).

    Sources: Player nodes under `Players` (the one with PlayerGui/PlayerScripts is local; a lone Player is local),
    character models (orphan or under Chars/PlayerCharacters/Characters, with an Animate/Humanoid child) and
    `Players.<name>.PlayerGui|...` paths and Chars/Humanoid names found in `game_context` and `extra_text_sources`.
    """
    names = PlayerNames()
    kids: dict = {}
    for entry in entries:
        kids.setdefault(entry.get("parentId"), []).append(entry)
    by_id = {entry["id"]: entry for entry in entries}
    rename: set = set()
    players = []
    for entry in entries:
        if entry.get("className") == "Players":
            for child in kids.get(entry["id"], []):
                grand = {g.get("name") for g in kids.get(child["id"], [])}
                players.append((child, grand))  # Players only holds Player instances: every direct child is an account
    local_flagged = [child for child, grand in players if grand & _LOCAL_ONLY_CHILDREN]
    if not local_flagged and len(players) == 1:
        local_flagged = [players[0][0]]
    local_ids = {child["id"] for child in local_flagged}
    for child, _grand in players:
        if names.add(child.get("name"), local=child["id"] in local_ids):
            rename.add(child["id"])
    for entry in entries:
        if entry.get("className") != "Model" or entry["id"] in rename:
            continue
        parent = by_id.get(entry.get("parentId"))
        if parent is not None and parent.get("name") not in CHARACTER_CONTAINERS:
            continue
        if {g.get("name") for g in kids.get(entry["id"], [])} & _CHARACTER_FINGERPRINT:
            names.add(entry.get("name"), display=True)
    for entry in entries:  # a player character parked directly under Workspace: a Model with an `Animate` LocalScript
        parent = by_id.get(entry.get("parentId"))
        if (entry.get("className") == "Model" and entry["id"] not in rename and parent is not None
                and parent.get("className") == "Workspace" and not _NPC_NAME.search(entry.get("name") or "")
                and any(g.get("name") == "Animate" and g.get("className") == "LocalScript" for g in kids.get(entry["id"], []))
                and names.add(entry.get("name"))):
            rename.add(entry["id"])
    learn_game_context_names(names, game_context)
    names.learn_obj(game_context)
    learn_user_ids(names, game_context)
    for source in extra_text_sources:
        names.learn_obj(source)
        learn_user_ids(names, source)
    for entry in entries:  # exact-name renames use usernames and known ids only; DisplayNames rename Players children and characters
        if (entry["id"] not in rename and entry.get("name") in names.names and entry.get("name") not in names.display
                and entry.get("className") not in _KEEP_NAME_CLASSES):
            rename.add(entry["id"])
    return names, rename


_NPC_NAME = re.compile(r"(?i)npc|dummy|\brig\b|mob|enemy|zombie|\bbot\b|boss|villager|shopkeeper")
_KEEP_NAME_CLASSES = frozenset({"Script", "LocalScript", "ModuleScript", "RemoteEvent", "UnreliableRemoteEvent", "RemoteFunction",
                                "BindableEvent", "BindableFunction"})


def learn_game_context_names(names: PlayerNames, game_context) -> None:
    """Learn display/account names from attribute maps and Humanoid `Name` attributes in `gameContext`."""
    if not isinstance(game_context, dict):
        return
    for key in ("characterAttributes", "playerAttributes", "playersAttributes"):
        amap = game_context.get(key)
        if isinstance(amap, dict):
            for k, v in amap.items():
                if isinstance(k, str) and k.lower() in _DROP_KEYS:
                    value = v.get("preview") if isinstance(v, dict) else v
                    if isinstance(value, str):
                        names.add(value, local=True, display=True)
    def walk(node, under_character):
        if isinstance(node, list):
            for item in node:
                walk(item, under_character)
        elif isinstance(node, dict):
            name = node.get("name")
            is_char = under_character or name in CHARACTER_CONTAINERS
            if is_char and node.get("className") == "Humanoid":
                attrs = node.get("attributes")
                if isinstance(attrs, dict) and isinstance(attrs.get("Name"), str):
                    names.add(attrs["Name"], display=True)
            for child in node.get("children") or ():
                walk(child, is_char)
    walk(game_context.get("worldTree"), False)
    # Character models directly under a Chars-like container are players by construction.
    def walk_chars(node, in_container):
        if isinstance(node, list):
            for item in node:
                walk_chars(item, in_container)
        elif isinstance(node, dict):
            if in_container and node.get("className") == "Model":
                if any(isinstance(c, dict) and c.get("className") == "Humanoid" for c in node.get("children") or ()):
                    names.add(node.get("name"), display=True)
            for child in node.get("children") or ():
                walk_chars(child, node.get("name") in CHARACTER_CONTAINERS)
    walk_chars(game_context.get("worldTree"), False)


# ------------------------------------------------------------------------------------------ attribute redaction
_ID_KEY_SUFFIXES = ("userid", "playerid", "ownerid")
_LEARN_SUFFIXES = ("userid", "playerid", "ownerid")
_ID_KEY_PREFIXES = ("Emptied", "Owned", "Claimed", "Killed", "Target", "Player", "User")
_KEY_PREFIX_DIGITS = re.compile(r"^(?:" + "|".join(_ID_KEY_PREFIXES) + r")[_-]?(\d{6,12})$", re.IGNORECASE)


def id_like_key(key) -> bool:
    low = str(key).lower()
    if low.endswith(_NOT_USER_ID_KEYS):
        return False
    return low.startswith("owner") or low.endswith(_ID_KEY_SUFFIXES)


def redact_attr_key(key, names: "PlayerNames | None" = None):
    """Return the key with UserIds masked, or None when the attribute must be dropped (Name, DisplayName, Owner*).
    Digit runs are masked only when they equal a known UserId or follow a known prefix (`Emptied123456789`)."""
    if not isinstance(key, str):
        return key
    names = _ACTIVE if names is None else names
    key = names.scrub(key, ids=False)  # names first: `<Name><UserId digits>` must match as a whole name
    low = key.lower()
    if low in _DROP_KEYS or low.startswith("owner"):
        return None
    if _KEY_PREFIX_DIGITS.match(key):
        return USERID_RE.sub(USERID_TOKEN, key)
    return _KEY_NUMBER.sub(lambda m: USERID_TOKEN if int(m.group(0)) in names.user_ids else m.group(0), key)


def redact_attr_value(value, names: PlayerNames | None = None, key=None):
    """Enum-like strings, numbers and Roblox structs stay; other strings become `<string>`, UserIds `<UserId>`."""
    names = _ACTIVE if names is None else names
    if isinstance(value, bool) or value is None:
        return value
    known = lambda n: n in names.user_ids or (6 <= len(str(abs(n))) <= 12 and key is not None and id_like_key(key))  # noqa: E731
    if isinstance(value, int):
        return USERID_TOKEN if known(value) else value
    if isinstance(value, float):
        return USERID_TOKEN if value.is_integer() and abs(value) < 1e15 and known(int(value)) else value
    if isinstance(value, str):
        if value in PLAYER_TOKENS or value in (USERID_TOKEN, STRING_TOKEN):
            return value
        if value.isdigit():
            if known(int(value)):
                return USERID_TOKEN
            return value if len(value) < 6 else STRING_TOKEN
        if _STRUCT_RE.match(value):
            return mask_ids(value, names.user_ids, USERID_TOKEN)
        if (len(value) <= 24 and value.count(" ") <= 2 and _ENUM_OK.match(value) and value not in names.names
                and names.scrub(value) == value):
            return value
        return STRING_TOKEN
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k == "type" and isinstance(v, str):
                out[k] = v
                continue
            nk = k if k in ("preview", "value") else redact_attr_key(k, names)
            if nk is not None:
                out[nk] = redact_attr_value(v, names, key if k in ("preview", "value") else k)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_attr_value(v, names, key) for v in value]
    return value


def redact_attr_map(amap, names: PlayerNames | None = None):
    """Redact an attribute map (`{key: value}` or `{key: {"preview": v, "type": t}}`); non-dicts pass through."""
    if not isinstance(amap, dict):
        return amap
    out = {}
    for key, value in amap.items():
        new_key = redact_attr_key(key, names)
        if new_key is None:
            continue
        out[new_key] = redact_attr_value(value, names, key)
    return out


_ATTR_MAP_KEYS = ("playerAttributes", "playersAttributes", "characterAttributes", "replicatedStorageAttributes", "workspaceAttributes")


def learn_user_ids(names: PlayerNames, node) -> None:
    """Known player UserIds: numeric values under `...UserId`/`...PlayerId` keys anywhere in `gameContext`."""
    if isinstance(node, list):
        for item in node:
            learn_user_ids(names, item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and key.lower().endswith(_LEARN_SUFFIXES):
                raw = value.get("preview") if isinstance(value, dict) else value
                if isinstance(raw, str) and raw.isdigit():
                    raw = int(raw)
                if isinstance(raw, float) and raw.is_integer() and abs(raw) < 1e15:
                    raw = int(raw)
                if isinstance(raw, int) and not isinstance(raw, bool) and 3 <= len(str(abs(raw))) <= 12:
                    names.user_ids.add(raw)
            if isinstance(value, (list, dict)):
                learn_user_ids(names, value)


def redact_snapshot(value, names: PlayerNames, key=None):
    """Module snapshot tables: drop Name/DisplayName/Owner* keys, mask UserId keys and id values; other strings stay."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            nk = redact_attr_key(k, names) if isinstance(k, str) else k
            if nk is not None:
                out[nk] = redact_snapshot(v, names, k if isinstance(k, str) else None)
        return out
    if isinstance(value, list):
        return [redact_snapshot(v, names, key) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        return redact_attr_value(value, names, key)
    return value


def sanitize_game_context(game_context, names: PlayerNames):
    """Rewrite a `gameContext` dict in place: account names scrubbed, attribute values redacted."""
    if not isinstance(game_context, dict):
        return game_context
    learn_game_context_names(names, game_context)
    learn_user_ids(names, game_context)
    for key in _ATTR_MAP_KEYS:
        if isinstance(game_context.get(key), dict):
            game_context[key] = redact_attr_map(game_context[key], names)

    def redact_nested(node):
        if isinstance(node, list):
            for item in node:
                redact_nested(item)
        elif isinstance(node, dict):
            attrs = node.get("attributes")
            if isinstance(attrs, dict):
                node["attributes"] = redact_attr_map(attrs, names)
            if str(node.get("className", "")).endswith("Value") and "value" in node:
                leaf = re.split(r"[./\\]", str(node.get("path") or node.get("name") or ""))[-1]
                node["value"] = redact_attr_value(node["value"], names, leaf or None)
            for value in node.values():
                if isinstance(value, (list, dict)):
                    redact_nested(value)
    redact_nested({k: v for k, v in game_context.items() if k not in _ATTR_MAP_KEYS})
    for snap in game_context.get("moduleSnapshots") or ():
        if isinstance(snap, dict) and isinstance(snap.get("value"), (dict, list)):
            snap["value"] = redact_snapshot(snap["value"], names)
    cleaned = names.scrub_obj(game_context)
    game_context.clear()
    game_context.update(cleaned)
    return game_context


def _scrub_comment_lines(names: PlayerNames, text: str) -> str:
    return "\n".join(names.scrub(line, ident=True, escapes=False) if line.lstrip().startswith("--") else line for line in text.split("\n"))


def scrub_leading_comments(raw: bytes) -> bytes:
    """Scrub comment-only lines of a script (decompiler banners and notes carry original paths); code is left byte-exact."""
    active = _ACTIVE
    if not (active.names or active.user_ids) or not raw:
        return raw
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    body = raw[len(bom):]
    lines = body.split(b"\n")
    changed = False
    for index, line in enumerate(lines):
        if not line.lstrip().startswith(b"--"):
            continue
        clean = active.scrub_bytes(line)
        if clean != line:
            lines[index] = clean
            changed = True
    return bom + b"\n".join(lines) if changed else raw
