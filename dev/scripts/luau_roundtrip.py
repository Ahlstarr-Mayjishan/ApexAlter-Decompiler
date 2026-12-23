"""Round-trip check for decompiled Luau: recompile the output, compare it with the original bytecode.

A decompiler can print code that parses and still does something else. This tool
catches that without running anything: it compiles the decompiled source with
``luau-compile`` and compares every function with the matching function of the
original bytecode. Each function gets a score from 0 to 1:

* signature: parameter count, upvalue count, vararg, number of child functions;
* behaviour tokens: the instruction stream with registers removed, keeping the
  operation and its constant (``imp:game``, ``nc:GetService``, ``gk:Health``,
  ``num:2``, ``br:lt`` ...), compared as a sequence;
* constants: the multiset of strings, numbers, imports and field names;
* function types, when both sides carry typeinfo.

Line numbers and local names are ignored: Roblox bytecode has no local names and
decompiled code never keeps the original lines. Moves between registers and
compiler hints (FASTCALL, COVERAGE, CAPTURE ...) are ignored too.

Commands (stdout prints counts only, never source text or names):

    check  BYTECODE SOURCE                score one decompiled file
    pick   BYTECODE SOURCE [SOURCE...]    score several candidates, name the best
    export EXPORT_DIR [--alt NAME=DIR]... score a Native Exporter folder
    types  BYTECODE_OR_DIR...             list parameter and local types kept in bytecode
    folder BYTECODE_DIR --alt NAME=DIR... score a folder of .bin files (bench)

Per-function ensemble: every result has a ``functions`` table with, for each
original function, the winning candidate, its score, the runner-up, the margin,
which candidates compile back exactly, and a confidence (high/medium/low/none).
With ``--merge`` (``pick``, ``export``) or by default (``folder``), the best
script is patched with each function that another candidate got right: the
function's text is spliced in, captured locals are renamed to the base script's
names, the whole script is recompiled, and the swap is kept only if the script
score rises. So the merged source never scores below the best single candidate.
Then ``repair`` rewrites statements a decompiler split or reshaped (a multiple
assignment written as several, ``x += 1`` for ``x, y = x + 1, 2``, an alias local
for a global such as ``vector.create``) and keeps a rewrite only if it makes one
more function compile back exactly and none worse.

Order matters: candidates are listed in trust order (Potassium's source, then
each ``--alt`` as given). A score below exact proves nothing about behaviour,
so when no candidate is exact the first one is kept unless another is ahead by
more than 0.05, and only exact functions are swapped into it. Put the
decompiler that most often runs right first (on the bench: Tovek).

``export`` needs an export made with ``DumpBytecodeAlways = true`` so every
script keeps its bytecode next to Potassium's source. ``--alt NAME=DIR`` adds
another decompiler's output: files named after the bytecode file's stem
(``<stem>.luau`` or ``<stem>.lua``). ``--write-best OUT`` writes a new export
folder whose manifest points every script at its best-scoring source; the input
folder is never changed. Convert OUT with the TUI as usual.

``luau-compile`` is found from ``--luau-compile``, then ``LUAU_COMPILE``, then
PATH. Build it from https://github.com/luau-lang/luau (target Luau.Compile.CLI).

Usage:
    python -I dev/scripts/luau_roundtrip.py check  dump.bin decompiled.luau [--json out.json]
    python -I dev/scripts/luau_roundtrip.py pick   dump.bin a.luau b.luau [--names potassium,tovek]
    python -I dev/scripts/luau_roundtrip.py export EXPORT_DIR [--alt tovek=DIR] [--out roundtrip.json]
        [--write-best OUT_DIR] [--merge]
    python -I dev/scripts/luau_roundtrip.py pick   dump.bin a.luau b.luau --merge merged.luau
    python -I dev/scripts/luau_roundtrip.py folder BC_DIR --alt tovek=DIR --alt fission=DIR
        [--write-merged OUT_DIR] [--no-merge]
    python -I dev/scripts/luau_roundtrip.py types BYTECODE_DIR [--json types.json]

``dev/scripts/roundtrip_bench.py`` runs ``folder`` on a ground-truth corpus and
checks behaviour too; ``.github/workflows/roundtrip-ensemble.yml`` runs it in CI.

Types: the compiler keeps a typeinfo block only for scripts compiled with types
(``--!native`` in Roblox, ``-t1`` in luau-compile). ``types`` reports what is
there: parameter, upvalue and local types such as ``number`` or ``Vector3``.
These are facts from the bytecode, usable as type hints in decompiled code.
"""

from __future__ import annotations

import argparse
import bisect
import difflib
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from array import array
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bytecode_names_audit import (  # noqa: E402  (same folder, standalone script)
    LFT_CALLTARGET,
    LFT_CONSTRUCT,
    LPF_INLINABLE,
    DecodeError,
    Reader,
    _valid_version,
    normalize,
    parse_typeinfo,
)

SCHEMA = "luau-roundtrip/1"
OPT_LEVELS = (1, 2)
COMPILE_TIMEOUT_S = 60
EXACT, CLOSE, DIFFERS = 1.0, 0.9, 0.6
BIG_SEQUENCE = 20000  # tokens; above this the sequence ratio uses the cheap upper bound

# --------------------------------------------------------------------------- opcodes
# Order of LuauOpcode in Common/include/Luau/Bytecode.h (luau-lang/luau, Dec 2026).
OPS = (
    "NOP BREAK LOADNIL LOADB LOADN LOADK MOVE GETGLOBAL SETGLOBAL GETUPVAL SETUPVAL CLOSEUPVALS "
    "GETIMPORT GETTABLE SETTABLE GETTABLEKS SETTABLEKS GETTABLEN SETTABLEN NEWCLOSURE NAMECALL CALL "
    "RETURN JUMP JUMPBACK JUMPIF JUMPIFNOT JUMPIFEQ JUMPIFLE JUMPIFLT JUMPIFNOTEQ JUMPIFNOTLE "
    "JUMPIFNOTLT ADD SUB MUL DIV MOD POW ADDK SUBK MULK DIVK MODK POWK AND OR ANDK ORK CONCAT NOT "
    "MINUS LENGTH NEWTABLE DUPTABLE SETLIST FORNPREP FORNLOOP FORGLOOP FORGPREP_INEXT FASTCALL3 "
    "FORGPREP_NEXT NATIVECALL GETVARARGS DUPCLOSURE PREPVARARGS LOADKX JUMPX FASTCALL COVERAGE "
    "CAPTURE SUBRK DIVRK FASTCALL1 FASTCALL2 FASTCALL2K FORGPREP JUMPXEQKNIL JUMPXEQKB JUMPXEQKN "
    "JUMPXEQKS IDIV IDIVK GETUDATAKS SETUDATAKS NAMECALLUDATA NEWCLASSMEMBER CALLFB CMPPROTO "
    "FASTPCALL NEWCLASS CONSTRUCT FINCONSTRUCT GETPRIVATEFIELD SETPRIVATEFIELD"
).split()
OP = {name: i for i, name in enumerate(OPS)}
# Common/include/Luau/BytecodeUtils.h getOpLength: these carry one AUX word.
AUX_OPS = {
    OP[n]
    for n in (
        "GETGLOBAL SETGLOBAL GETIMPORT GETTABLEKS SETTABLEKS NAMECALL JUMPIFEQ JUMPIFLE JUMPIFLT "
        "JUMPIFNOTEQ JUMPIFNOTLE JUMPIFNOTLT NEWTABLE SETLIST FORGLOOP LOADKX FASTCALL2 FASTCALL2K "
        "FASTCALL3 JUMPXEQKNIL JUMPXEQKB JUMPXEQKN JUMPXEQKS GETUDATAKS SETUDATAKS NAMECALLUDATA "
        "NEWCLASSMEMBER CALLFB CMPPROTO NEWCLASS CONSTRUCT GETPRIVATEFIELD SETPRIVATEFIELD"
    ).split()
}
# Register shuffles and compiler hints: equivalent sources compile them differently.
IGNORED_OPS = {
    OP[n]
    for n in (
        "NOP BREAK MOVE CLOSEUPVALS PREPVARARGS FASTCALL FASTCALL1 FASTCALL2 FASTCALL2K FASTCALL3 "
        "FASTPCALL COVERAGE CAPTURE NATIVECALL FINCONSTRUCT"
    ).split()
}
ARITH = {
    "ADD": "add", "SUB": "sub", "MUL": "mul", "DIV": "div", "MOD": "mod", "POW": "pow", "IDIV": "idiv",
}  # fmt: skip
# Register/constant variants map to one token, plus the constant when there is one.
ARITH_OPS = {n: (ARITH[n], None) for n in ARITH}
ARITH_OPS.update({n + "K": (ARITH[n], "c") for n in ARITH})
# constant on the left (5 - x, 5 / x) gets its own token: same constant, opposite result
ARITH_OPS.update({"SUBRK": ("sub:kl", "b"), "DIVRK": ("div:kl", "b")})
BRANCH = {
    "JUMPIF": "br:t", "JUMPIFNOT": "br:f", "JUMPIFEQ": "br:eq", "JUMPIFNOTEQ": "br:ne",
    "JUMPIFLE": "br:le", "JUMPIFNOTLE": "br:nle", "JUMPIFLT": "br:lt", "JUMPIFNOTLT": "br:nlt",
}  # fmt: skip
SIMPLE = {
    "LOADNIL": "nil", "GETUPVAL": "uv", "SETUPVAL": "suv", "GETTABLE": "gt", "SETTABLE": "st",
    "NEWCLOSURE": "closure", "DUPCLOSURE": "closure", "CALL": "call", "CALLFB": "call",
    "RETURN": "ret", "JUMP": "j", "JUMPBACK": "j", "JUMPX": "j", "AND": "and", "OR": "or",
    "ANDK": "and", "ORK": "or", "CONCAT": "concat", "NOT": "not", "MINUS": "neg", "LENGTH": "len",
    "NEWTABLE": "newtable", "SETLIST": "setlist", "FORNPREP": "fornprep", "FORNLOOP": "fornloop",
    "FORGPREP": "forgprep", "FORGPREP_INEXT": "forgprep", "FORGPREP_NEXT": "forgprep",
    "FORGLOOP": "forgloop", "GETVARARGS": "varargs", "CMPPROTO": "br:proto",
}  # fmt: skip

ORDERED_BRANCHES = {"JUMPIFLE", "JUMPIFNOTLE", "JUMPIFLT", "JUMPIFNOTLT"}
ORDERED_ARITH = {"sub", "div", "mod", "pow", "idiv"}
# Instructions that do not write register A.
NO_WRITE = set(BRANCH) | {
    "SETGLOBAL", "SETUPVAL", "SETTABLE", "SETTABLEKS", "SETTABLEN", "SETUDATAKS", "SETLIST",
    "RETURN", "JUMP", "JUMPBACK", "JUMPX", "JUMPXEQKNIL", "JUMPXEQKB", "JUMPXEQKN", "JUMPXEQKS",
    "FORNLOOP", "FORGLOOP", "CMPPROTO", "SETPRIVATEFIELD",
}  # fmt: skip

# Constant tags (LuauBytecodeConstantType).
K_NIL, K_BOOL, K_NUMBER, K_STRING, K_IMPORT, K_TABLE, K_CLOSURE = 0, 1, 2, 3, 4, 5, 6
K_VECTOR, K_TABLE_WITH_CONSTANTS, K_INTEGER_DEPRECATED, K_CLASS_SHAPE, K_VECTORD = 7, 8, 9, 10, 11

# Type tags (LuauBytecodeType); bit 7 marks optional.
TYPE_NAMES = {
    0: "nil", 1: "boolean", 2: "number", 3: "string", 4: "table", 5: "function", 6: "thread",
    7: "userdata", 8: "vector", 9: "buffer", 10: "integer", 11: "class", 12: "object", 15: "any",
}  # fmt: skip
LBC_TYPE_OPTIONAL_BIT = 0x80
LBC_TYPE_TAGGED_USERDATA_BASE = 64


def type_name(tag: int, userdata: dict[int, str] | None = None) -> str:
    base = tag & ~LBC_TYPE_OPTIONAL_BIT
    if LBC_TYPE_TAGGED_USERDATA_BASE <= base < LBC_TYPE_TAGGED_USERDATA_BASE + 32:
        name = (userdata or {}).get(base - LBC_TYPE_TAGGED_USERDATA_BASE, "userdata")
    else:
        name = TYPE_NAMES.get(base, f"t{base}")
    return name + ("?" if tag & LBC_TYPE_OPTIONAL_BIT else "")


# --------------------------------------------------------------------------- parser


@dataclass
class TypeInfo:
    """Function signature types from the per-function typeinfo block (``-t1`` / ``--!native``)."""

    params: list[str] = field(default_factory=list)
    upvalues: list[str] = field(default_factory=list)
    locals: list[str] = field(default_factory=list)

    @property
    def informative(self) -> bool:
        return any(t != "any" for t in self.params + self.upvalues + self.locals)


@dataclass
class Proto:
    index: int
    num_params: int
    nups: int
    is_vararg: bool
    code: list[int]
    consts: list[object]
    children: list[int]
    line: int
    name: str | None
    types: TypeInfo | None = None
    tokens: list[str] = field(default_factory=list)
    # tokens plus, on each instruction's first token, where its register operands came from
    # (see _tokens); the score compares these, so "return a" and "return b" differ
    flow: list[str] = field(default_factory=list)
    unproven: list[str] = field(default_factory=list)  # why flow cannot prove this function exact
    upvalue_names: list[str] = field(default_factory=list)  # only with -g2 debug info


@dataclass
class Chunk:
    version: int
    types_version: int
    protos: list[Proto]
    main: int
    decode_key: int = 1


def _parse_typeinfo(blob: bytes, types_version: int, userdata: dict[int, str]) -> TypeInfo | None:
    try:
        raw = parse_typeinfo(blob, types_version)
    except DecodeError:
        return None
    if raw is None:
        return None
    names = [[type_name(t, userdata) for t in tags] for tags in (raw.params, raw.upvalues, raw.locals)]
    return TypeInfo(*names)


def _read_constants(r: Reader, count: int, strings: list[bytes]) -> list[object]:
    def s(idx: int) -> str:
        if idx == 0 or idx - 1 >= len(strings):
            return ""
        # Luau strings may contain arbitrary bytes. Keep invalid bytes out of
        # diagnostics and reserve the prefix so literal text cannot mimic a digest.
        raw = strings[idx - 1]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return "~bytes:" + hashlib.sha256(raw).hexdigest()
        return "~bytes:text:" + text if text.startswith("~bytes:") else text

    out: list[object] = []
    for _ in range(count):
        tag = r.u8()
        if tag == K_NIL:
            out.append(None)
        elif tag == K_BOOL:
            out.append(bool(r.u8()))
        elif tag == K_NUMBER:
            out.append(struct.unpack("<d", r.take(8))[0])
        elif tag == K_STRING:
            out.append(("s", s(r.varint())))
        elif tag == K_IMPORT:
            iid = struct.unpack("<I", r.take(4))[0]
            out.append(("imp", iid))  # resolved after all constants are read
        elif tag == K_TABLE:
            keys = [r.varint() for _ in range(r.varint())]
            out.append(("table", keys, []))
        elif tag == K_TABLE_WITH_CONSTANTS:
            keys, values = [], []
            for _ in range(r.varint()):
                keys.append(r.varint())
                values.append(struct.unpack("<i", r.take(4))[0])  # -1: no constant value
            out.append(("table", keys, values))
        elif tag == K_CLOSURE:
            out.append(("closure", r.varint()))
        elif tag == K_VECTOR:
            out.append(("vector", struct.unpack("<4f", r.take(16))))
        elif tag == K_INTEGER_DEPRECATED:
            out.append(struct.unpack("<q", r.take(8))[0])
        elif tag == K_CLASS_SHAPE:
            r.varint()
            private_fields = r.u8()
            private_methods = r.u8()
            props = r.varint()
            methods = r.varint()
            public = (props - private_fields) + (methods - private_methods)
            if public < 0:
                raise DecodeError("class shape with negative member count")
            for _ in range(public):
                r.varint()
            out.append(("class", 0))
        elif tag == K_VECTORD:
            out.append(("vector", struct.unpack("<4d", r.take(32))))
        else:
            raise DecodeError(f"unknown constant tag {tag}")
    # imports: up to three 10-bit constant indices naming the path (game.Workspace.X)
    for i, c in enumerate(out):
        if isinstance(c, tuple) and c[0] == "imp":
            iid = c[1]
            parts = []
            for k in range(iid >> 30):
                idx = (iid >> (20 - 10 * k)) & 1023
                ref = out[idx] if idx < len(out) else None
                parts.append(ref[1] if isinstance(ref, tuple) and ref[0] == "s" else "?")
            out[i] = ("imp", ".".join(parts))
    return out


def _parse_proto(
    r: Reader, index: int, version: int, types_version: int, strings: list[bytes], userdata: dict[int, str]
) -> Proto:
    r.u8()  # maxstacksize
    num_params = r.u8()
    nups = r.u8()
    is_vararg = r.u8() != 0
    flags = 0
    types = None
    if version >= 4:
        flags = r.u8()
        if types_version:
            types = _parse_typeinfo(r.take(r.varint()), types_version, userdata)
    size_code = r.varint()
    code = list(struct.unpack(f"<{size_code}I", r.take(size_code * 4)))
    consts = _read_constants(r, r.varint(), strings)
    children = [r.varint() for _ in range(r.varint())]
    line = r.varint()
    name_idx = r.varint()
    name = strings[name_idx - 1].decode("utf-8", "replace") if 0 < name_idx <= len(strings) else None
    if r.u8():  # lineinfo
        gap = r.u8()
        intervals = ((size_code - 1) >> gap) + 1 if size_code > 0 else 0
        r.skip(size_code + intervals * 4)
    upvalue_names: list[str] = []
    if r.u8():  # debuginfo
        for _ in range(r.varint()):
            r.varint(), r.varint(), r.varint(), r.u8()
        for _ in range(r.varint()):
            idx = r.varint()
            upvalue_names.append(strings[idx - 1].decode("utf-8", "replace") if 0 < idx <= len(strings) else "")
    if version >= 11:
        for _ in range(r.varint()):
            if r.u8() in (LFT_CALLTARGET, LFT_CONSTRUCT):
                r.varint()
            else:
                raise DecodeError("unknown feedback slot kind")
    if version >= 12 and flags & LPF_INLINABLE:
        r.varint(max_bytes=10)
    return Proto(index, num_params, nups, is_vararg, code, consts, children, line, name, types, upvalue_names=upvalue_names)


def parse(data: bytes, roblox_encoded: bool | None = None) -> Chunk:
    """Parse raw or containered Luau bytecode (v3..v14) into protos with behaviour tokens."""
    data, _container = normalize(data)
    r = Reader(data)
    version = r.u8()
    if not _valid_version(version):
        raise DecodeError(f"unsupported bytecode version {version}")
    types_version = r.u8() if version >= 4 else 0
    strings = [r.take(r.varint()) for _ in range(r.varint())]
    userdata: dict[int, str] = {}  # tagged userdata types, e.g. a host's Vector3 or Instance
    if types_version == 3:
        while (tag := r.u8()) != 0:
            ref = r.varint()
            if 0 < ref <= len(strings):
                userdata[tag - 1] = strings[ref - 1].decode("utf-8", "replace")
    protos: list[Proto] = []
    for idx in range(r.varint()):
        if version >= 12:
            size = r.varint()
            start = r.pos
            r.skip(size)
            protos.append(_parse_proto(Reader(data, start, start + size), idx, version, types_version, strings, userdata))
        else:
            protos.append(_parse_proto(r, idx, version, types_version, strings, userdata))
    main = r.varint()
    if not 0 <= main < len(protos):
        raise DecodeError("main function index out of range")
    chunk = Chunk(version, types_version, protos, main)
    chunk.decode_key = _detect_key(chunk, roblox_encoded)
    captures: dict[int, tuple[int, list[str]]] = {}
    for p in protos:
        p.tokens, p.flow = _tokens(p, chunk.decode_key, protos, captures)
    _resolve_upvalues(protos, captures)
    return chunk


_UPVALUE_SLOT = re.compile(r"(?<=[@.])u(\d+)(?=\.|$)")


def _resolve_upvalues(protos: list[Proto], captures: dict[int, tuple[int, list[str]]]) -> None:
    """Replace upvalue slot numbers in ``flow`` with what the parent captured into that slot.

    A slot number alone says nothing: slots are numbered by first use inside the
    function, so "return x" and "return y" both read slot 0 when each is the only
    capture. What tells them apart is the parent's CAPTURE: the capture kind (by
    value, by reference, or one of the parent's own upvalues) and the slot. Which
    value went in is on the parent's closure token, so it is judged in the parent:
    a distance measured over the parent's code says nothing about the closure.
    """
    memo: dict[tuple[int, int], str] = {}

    def describe(index: int, slot: int, depth: int = 0) -> str:
        if (index, slot) in memo:
            return memo[(index, slot)]
        parent, slots = captures.get(index, (None, []))
        text = slots[slot] if slot < len(slots) else "?"
        if text.startswith("up:u"):
            if parent is None or depth >= 50:
                return "?"
            text = "up:" + describe(parent, int(text[4:]), depth + 1)
        memo[(index, slot)] = text
        return text

    def resolve_slot(p: Proto, match: re.Match) -> str:
        value = describe(p.index, int(match.group(1)))
        if "?" in value and not p.unproven:
            p.unproven.append("unknown upvalue capture")
        return "{" + value + "}"

    for p in protos:
        for i, token in enumerate(p.flow):
            if "@" in token and "u" in token:
                head, _, operands = token.partition("@")
                p.flow[i] = head + _UPVALUE_SLOT.sub(lambda m, proto=p: resolve_slot(proto, m), "@" + operands)


def _ends_with_return(code: list[int], key: int) -> bool:
    return bool(code) and ((code[-1] & 0xFF) * key) & 0xFF == OP["RETURN"]


def _detect_key(chunk: Chunk, roblox_encoded: bool | None) -> int:
    """203 undoes the Roblox client opcode encoding (op * 227); 1 is plain Luau."""
    order = (203, 1) if roblox_encoded else (1, 203)
    votes = {k: sum(_ends_with_return(p.code, k) for p in chunk.protos) for k in order}
    return max(order, key=lambda k: votes[k])  # ties keep the hinted order


def _const_token(c: object) -> str:
    if c is None:
        return "nil"
    if isinstance(c, bool):
        return f"b:{str(c).lower()}"
    if isinstance(c, (int, float)):
        return f"num:{c!r}"
    if isinstance(c, tuple):
        kind, value = c[0], c[1]
        if kind == "s":
            return f"k:{value}"
        if kind == "imp":
            return f"imp:{value}"
        if kind == "vector":
            # Six significant digits can collapse distinct float32 and float64 components.
            return "vec:" + ",".join(map(repr, value))
        return kind
    return "k?"


# Register operands each instruction reads, and the registers it writes. Registers
# themselves are dropped (equivalent sources allocate them differently); what is
# kept is where each operand's value came from: parameter n ("p0"), or how many
# writes ago it was produced ("3"). MOVE only copies, so an extra local alias
# changes nothing. This tells "return a" from "return b" and "a - b" from "b - a",
# which compile to the same instructions on different registers.
_ARITH_REG = set(ARITH)
_ARITH_K = {n + "K" for n in ARITH} | {"ANDK", "ORK"}


def _reads(name: str, a: int, b: int, c: int, aux: int) -> range | tuple:
    if name == "RETURN":
        return range(a, a + b - 1) if b else (a,)
    if name in ("CALL", "CALLFB"):
        return range(a, a + b) if b else (a,)
    if name in _ARITH_REG or name in ("AND", "OR", "GETTABLE"):
        return (b, c)
    if name in _ARITH_K or name in ("NOT", "MINUS", "LENGTH", "GETTABLEKS", "GETUDATAKS", "GETTABLEN",
                                    "NAMECALL", "NAMECALLUDATA"):  # fmt: skip
        return (b,)
    if name in ("SUBRK", "DIVRK"):
        return (c,)
    if name == "FORNPREP" or name.startswith("FORGPREP"):
        # Numeric: limit, step, initial index. Generic: iterator, state, control.
        return range(a, a + 3)
    if name == "CONCAT":
        return range(b, c + 1)
    if name in ("JUMPIF", "JUMPIFNOT", "SETGLOBAL", "SETUPVAL") or name.startswith("JUMPXEQK"):
        return (a,)
    if name in BRANCH:
        return (a, aux & 0xFF)
    if name in ("SETTABLEKS", "SETUDATAKS", "SETTABLEN"):
        return (a, b)
    if name == "SETTABLE":
        return (a, b, c)
    if name == "SETLIST":
        return (a, *range(b, b + c - 1)) if c else (a, b)
    return ()


def _writes(name: str, a: int, b: int, c: int, aux: int) -> range | tuple:
    if name in NO_WRITE:
        return ()
    if name in ("CALL", "CALLFB"):
        return range(a, a + c - 1) if c else (a,)
    if name == "FORNPREP":
        # The induction variable in the body is no longer just its initial value.
        return (a + 2,)
    if name == "GETVARARGS":
        return range(a, a + b - 1) if b else (a,)
    return (a,)


def _tokens(
    p: Proto, key: int, protos: list[Proto], captures: dict[int, tuple[int, list[str]]] | None = None
) -> tuple[list[str], list[str]]:
    """Tokens and flow for ``p``. What each closure it creates captures goes into ``captures``
    (child proto -> (this proto, one entry per upvalue slot)); see _resolve_upvalues."""
    out: list[str] = []
    flow: list[str] = []
    closure_child: int | None = None  # the closure the following CAPTURE instructions belong to
    closure_flow: int | None = None  # its NEWCLOSURE/DUPCLOSURE flow token, which lists what is captured
    top: int | None = None  # first register of the last "values up to the stack top" (CALL C=0, GETVARARGS B=0)
    values: dict[int, tuple[str, int]] = {r: ("p", r) for r in range(p.num_params)}
    produced = 0
    conditional_move = -1
    ref_cells: dict[int, int] = {}
    next_cell = 0

    def origin(r: int) -> str:
        # A closure may have changed the value since initialization.
        if r in ref_cells:
            # A direct read is equivalent to a snapshot at the same point.
            return f"0:cell{ref_cells[r]}:at{len(flow)}"
        v = values.get(r)
        if v is None:
            return "?"
        if v[0] == "p":
            return f"p{v[1]}"
        distance = str(produced - v[1])
        return distance if v[0] == "w" else distance + v[0]

    code = p.code
    consts = p.consts

    def k(idx: int) -> str:
        return _const_token(consts[idx]) if 0 <= idx < len(consts) else "k?"

    def kname(idx: int) -> str:
        c = consts[idx] if 0 <= idx < len(consts) else None
        return c[1] if isinstance(c, tuple) and c[0] == "s" else "?"

    # Registers are dropped, so "a < b" and "b < a" would look the same. For
    # order-sensitive operations keep one bit instead: which operand was written last.
    written: dict[int, int] = {}

    def order(x: int, y: int) -> str:
        return ":ab" if written.get(x, -1) <= written.get(y, -1) else ":ba"

    # Use normalized token positions, not raw word offsets: aliases and
    # feedback words can change the bytecode size without moving a call.
    forward: dict[int, list[int]] = {}
    # One signed offset per word. AUX positions remain invalid jump targets.
    positions = array("i", [-1]) * len(code)
    i = 0
    n = len(code)
    while i < n:
        positions[i] = len(flow)
        for branch in forward.pop(i, ()):
            flow[branch] += f".skip{len(flow) - branch - 1}"
        w = code[i]
        op = ((w & 0xFF) * key) & 0xFF
        pc = i
        if op in AUX_OPS and i + 1 >= n:
            raise DecodeError(f"missing AUX in proto {p.index} at instruction {pc}")
        aux = code[i + 1] if op in AUX_OPS else 0
        i += 2 if op in AUX_OPS else 1
        a = (w >> 8) & 0xFF
        b = (w >> 16) & 0xFF
        c = (w >> 24) & 0xFF
        if op >= len(OPS) or op in IGNORED_OPS:
            if op >= len(OPS):
                out.append(f"op{op}")
                flow.append(f"op{op}")
            elif op == OP["MOVE"]:
                written[a] = pc
                if pc == conditional_move and values.get(a) != values.get(b):
                    # A one-instruction branch can skip this assignment. Record
                    # both incoming values and give the join its own identity.
                    flow[-1] += f".select:{origin(a)}:{origin(b)}"
                    produced += 1
                    values[a] = ("w", produced)
                elif b in ref_cells:
                    # Void calls and parent MOVEs can mutate a cell without
                    # producing a value. Include their normalized position.
                    values[a] = (f":cell{ref_cells[b]}:at{len(flow)}", produced)
                elif b in values:
                    values[a] = values[b]
                else:
                    values.pop(a, None)
                # A parent assignment is observable through a live reference
                # even if the parent never reads the destination again.
                if a in ref_cells and a != b:
                    out.append("cellwrite")
                    flow.append(f"cellwrite@cell{ref_cells[a]}:{origin(b)}")
            elif op == OP["CLOSEUPVALS"]:
                # A later local may reuse a register after its cell closes.
                # RETURN can still consume the register after the close.
                for r, cell in ref_cells.items():
                    if r >= a:
                        values[r] = (f":cell{cell}:at{len(flow)}", produced)
                ref_cells = {r: cell for r, cell in ref_cells.items() if r < a}
            elif op == OP["CAPTURE"]:
                # LuauCaptureType: 0 value of register B, 1 reference to register B, 2 this function's upvalue B.
                # Where the value came from belongs to this function, so it goes on the closure token here;
                # the child only learns the capture kind and slot (its own body decides how slots are used).
                kind = {0: "val", 1: "ref"}.get(a)
                where = origin(b) if kind else f"u{b}" if a == 2 else "?"
                if kind == "ref":
                    # Equal initial values can belong to independent mutable cells.
                    # Number by first capture so register allocation is irrelevant.
                    if b not in ref_cells:
                        ref_cells[b] = next_cell
                        next_cell += 1
                    where += f":cell{ref_cells[b]}"
                if closure_flow is not None:
                    flow[closure_flow] += ("." if "@" in flow[closure_flow] else "@") + f"c={kind or 'up'}:{where}"
                if closure_child is not None and captures is not None:
                    slots = captures[closure_child][1]
                    if kind:
                        slots.append(f"{kind}{len(slots)}" + (":?" if where.startswith("?") else ""))
                    else:
                        slots.append(f"up:u{b}" if a == 2 else "?")
            continue
        name = OPS[op]
        d = struct.unpack("<h", struct.pack("<H", (w >> 16) & 0xFFFF))[0]
        if (name == "JUMP" and d == 0) or (name == "JUMPX" and (w >> 8) == 0):
            continue  # jump to the next instruction: a `continue` at the end of a loop body does nothing
        # D counts from pc+1, but the next instruction follows any AUX word.
        if (name in BRANCH or name.startswith("JUMPXEQK")) and pc + 1 + d == i + 1:
            conditional_move = i
        start = len(out)
        parts = [origin(r) for r in _reads(name, a, b, c, aux)]
        tail = (name == "SETLIST" and c == 0) or (name in ("RETURN", "CALL", "CALLFB") and b == 0)
        if tail:
            # Values run to the stack top: fixed ones from the base register, then whatever the
            # last open call or ... produced. Without that producer the values are not known.
            base = b if name == "SETLIST" else a
            if top is not None and top >= base:
                parts = ([origin(a)] if name == "SETLIST" else []) + [origin(r) for r in range(base, top + 1)]
                parts.append("*")
            else:
                parts.append("*?")
                p.unproven.append(f"{name.lower()} up to the stack top without a known start")
            top = None
        if name in ("GETUPVAL", "SETUPVAL"):
            parts.append(f"u{b}")  # replaced by what the parent captured into slot B (_resolve_upvalues)
        elif name == "SETLIST":
            parts.append(f"i{aux}")  # first array index written
        source = "@" + ".".join(parts)
        if name in ("NEWCLOSURE", "DUPCLOSURE"):
            child = None
            if name == "NEWCLOSURE" and 0 <= d < len(p.children):
                child = p.children[d]
            elif name == "DUPCLOSURE" and 0 <= d < len(consts) and isinstance(consts[d], tuple) and consts[d][0] == "closure":
                child = consts[d][1]
            closure_child = child if isinstance(child, int) and 0 <= child < len(protos) else None
            if closure_child is not None and captures is not None:
                captures[closure_child] = (p.index, [])
        if name == "LOADB":
            out.append(f"b:{'true' if b else 'false'}")
        elif name == "LOADN":
            out.append(f"num:{float(d)!r}")
        elif name == "LOADK":
            out.append(k(d))
        elif name == "LOADKX":
            out.append(k(aux))
        elif name in ("GETGLOBAL", "SETGLOBAL"):
            out.append(("gg:" if name == "GETGLOBAL" else "sg:") + kname(aux))
        elif name == "GETIMPORT":
            out.append(k(d))
        elif name in ("GETTABLEKS", "GETUDATAKS"):
            out.append("gk:" + kname(aux & 0xFFFF if name == "GETUDATAKS" else aux))
        elif name in ("SETTABLEKS", "SETUDATAKS"):
            out.append("sk:" + kname(aux & 0xFFFF if name == "SETUDATAKS" else aux))
        elif name in ("GETTABLEN", "SETTABLEN"):
            out.append(("gn:" if name == "GETTABLEN" else "sn:") + str(c + 1))
        elif name in ("NAMECALL", "NAMECALLUDATA"):
            out.append("nc:" + kname(aux & 0xFFFF if name == "NAMECALLUDATA" else aux))
        elif name in BRANCH:
            if name in ORDERED_BRANCHES:
                out.append(BRANCH[name] + order(a, aux & 0xFF))
            else:
                out.append(BRANCH[name])
        elif name.startswith("JUMPXEQK"):
            cmp = "br:ne:" if aux >> 31 else "br:eq:"
            if name == "JUMPXEQKNIL":
                out.append(cmp + "nil")
            elif name == "JUMPXEQKB":
                out.append(cmp + ("b:true" if aux & 1 else "b:false"))
            else:
                out.append(cmp + k(aux & 0xFFFFFF))
        elif name in ARITH_OPS:
            base, operand = ARITH_OPS[name]
            out.append(base + (order(b, c) if operand is None and base in ORDERED_ARITH else ""))
            if operand == "b":
                out.append(k(b))
            elif operand == "c":
                out.append(k(c))
        elif name in ("ANDK", "ORK"):
            out.append(SIMPLE[name])
            out.append(k(c))
        elif name == "DUPTABLE":
            out.append("newtable")
            tpl = consts[d] if 0 <= d < len(consts) else None
            if isinstance(tpl, tuple) and tpl[0] == "table":
                for pos, kk in enumerate(tpl[1]):
                    out.append("tk:" + kname(kk))
                    if pos < len(tpl[2]) and tpl[2][pos] >= 0:
                        out.append("tv:" + k(tpl[2][pos]))
        elif name in SIMPLE:
            out.append(SIMPLE[name])
        else:
            out.append(name.lower())
        conditional = name in BRANCH or name.startswith("JUMPXEQK")
        if conditional and d >= 0:
            forward.setdefault(pc + 1 + d, []).append(start)
        elif d < 0 and (conditional or name in ("JUMPBACK", "FORNLOOP", "FORGLOOP")):
            target = pc + 1 + d
            if target < 0 or positions[target] < 0:
                p.unproven.append("invalid loop target")
            else:
                source += f".back{start - positions[target]}"
        if name not in NO_WRITE:
            written[a] = pc
        closure_flow = len(flow) if name in ("NEWCLOSURE", "DUPCLOSURE") and len(out) > start else None
        if len(out) > start:
            flow.extend(t + (source if n == 0 and source != "@" else "") for n, t in enumerate(out[start:]))
        self_value = values.get(b) if name in ("NAMECALL", "NAMECALLUDATA") else None
        targets = _writes(name, a, b, c, aux)
        if name.startswith("FORGPREP"):
            # the loop body sits between FORGPREP and the FORGLOOP it jumps to, whose AUX
            # holds the number of loop variables; they are written at A+3.. before the body runs
            loop = pc + 1 + d
            count = code[loop + 1] & 0xFF if 0 <= loop + 1 < n and ((code[loop] & 0xFF) * key) & 0xFF == OP["FORGLOOP"] else 0
            targets = range(a + 3, a + 3 + count)
        if ref_cells:
            for slot, r in enumerate(targets):
                if r in ref_cells:
                    out.append("cellwrite")
                    flow.append(f"cellwrite@cell{ref_cells[r]}:result{slot + 1}")
        # A single producer can return several values. Track the selected slot
        # without changing earlier origins when unused trailing results exist.
        if name in ("CALL", "CALLFB", "GETVARARGS") and targets:
            produced += 1
            for slot, r in enumerate(targets):
                values[r] = (f":result{slot + 1}" if slot else "w", produced)
        else:
            for r in targets:
                produced += 1
                values[r] = ("w", produced)
        if (name in ("CALL", "CALLFB") and c == 0) or (name == "GETVARARGS" and b == 0):
            top = a
        if self_value is not None:
            values[a + 1] = self_value  # NAMECALL also copies the object into A+1 as self
    if forward:
        p.unproven.append("conditional branch target is not an instruction")
    return out, flow


# --------------------------------------------------------------------------- scoring


def _seq_ratio(a: list[str], b: list[str]) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if len(a) + len(b) > BIG_SEQUENCE:
        # quick_ratio ignores order. Equality was already ruled out above.
        return min(sm.quick_ratio(), 0.9999)
    return sm.ratio()


def _multiset_jaccard(a: Counter, b: Counter) -> float:
    if not a and not b:
        return 1.0
    inter = sum((a & b).values())
    union = sum((a | b).values())
    return inter / union if union else 1.0


def _consts(tokens: list[str]) -> Counter:
    return Counter(t for t in tokens if t.split(":", 1)[0] in ("k", "num", "imp", "gk", "sk", "nc", "gg", "sg"))


def score_pair(orig: Proto, cand: Proto) -> tuple[float, dict]:
    sig_parts = [
        orig.num_params == cand.num_params,
        orig.nups == cand.nups,
        orig.is_vararg == cand.is_vararg,
        len(orig.children) == len(cand.children),
    ]
    sig = sum(sig_parts) / len(sig_parts)
    seq = _seq_ratio(orig.flow or orig.tokens, cand.flow or cand.tokens)
    const = _multiset_jaccard(_consts(orig.tokens), _consts(cand.tokens))
    detail = {"signature": round(sig, 4), "sequence": round(seq, 4), "constants": round(const, 4)}
    weights = [(sig, 0.2), (seq, 0.6), (const, 0.2)]
    if orig.types and cand.types and orig.types.informative and cand.types.informative:
        typed = 1.0 if orig.types.params == cand.types.params else 0.0
        detail["types"] = typed
        weights.append((typed, 0.1))
    total = sum(v * w for v, w in weights) / sum(w for _, w in weights)
    if all(value == 1.0 for value, _ in weights):
        total = 1.0
    if orig.unproven or cand.unproven:
        # matching tokens are not evidence here (see Proto.unproven): never report exact
        detail["evidence"] = "insufficient"
        total = min(total, 0.9999)
    return total, detail


def _align(orig_ids: list[int], cand_ids: list[int], orig: Chunk, cand: Chunk) -> list[tuple[int, int | None]]:
    """Pair child functions in order; when counts differ, align by (name, params) keys."""
    if len(orig_ids) == len(cand_ids):
        return list(zip(orig_ids, cand_ids))

    def key(chunk: Chunk, i: int) -> tuple:
        p = chunk.protos[i]
        return (p.name, p.num_params, p.nups)

    a = [key(orig, i) for i in orig_ids]
    b = [key(cand, i) for i in cand_ids]
    pairs: list[tuple[int, int | None]] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "replace" and i2 - i1 != j2 - j1:
            # uneven block: pair by similarity, not position (an extra helper would shift everything)
            block = {}
            options = sorted(
                ((score_pair(orig.protos[orig_ids[i]], cand.protos[cand_ids[j]])[0], i, j)
                 for i in range(i1, i2) for j in range(j1, j2)),
                key=lambda t: (-t[0], t[1], t[2]),
            )  # fmt: skip
            taken = set()
            for score, i, j in options:
                if i not in block and j not in taken:
                    block[i] = j
                    taken.add(j)
            pairs.extend((orig_ids[i], cand_ids[block[i]] if i in block else None) for i in range(i1, i2))
        elif tag in ("equal", "replace"):
            for off in range(i2 - i1):
                j = j1 + off
                pairs.append((orig_ids[i1 + off], cand_ids[j] if j < j2 else None))
        elif tag == "delete":
            pairs.extend((orig_ids[i], None) for i in range(i1, i2))
    # a function whose key changed (an extra capture, a lost name) still has its best partner among the leftovers
    used = {c for _, c in pairs if c is not None}
    left = [c for c in cand_ids if c not in used]
    for n, (o, c) in enumerate(pairs):
        if c is not None or not left:
            continue
        score, ci = max((score_pair(orig.protos[o], cand.protos[x])[0], x) for x in left)
        if score >= DIFFERS:
            pairs[n] = (o, ci)
            left.remove(ci)
    return pairs


# A decompiler's own local names (v1, u2, p3 ... as in luau_names.GENERATED) can only
# compile to a global read or write when the output uses the local outside its scope
# or before its declaration. The original never names such a global, so the recompiled
# function says exactly which locals leaked; the score alone only says "differs".
_GENERATED = re.compile(r"^(?:[vupal]|var|arg|upv|upval|param|local)_?\d+$")


def _global_names(tokens: list[str]) -> set[str]:
    names = set()
    for t in tokens:
        kind, _, value = t.partition(":")
        if kind in ("gg", "sg", "imp"):
            names.add(value.split(".", 1)[0])
    return names


def undeclared_locals(orig_tokens: list[str], cand_tokens: list[str]) -> list[str]:
    """Generated local names the candidate reads or writes as globals and the original does not."""
    return sorted(n for n in _global_names(cand_tokens) - _global_names(orig_tokens) if _GENERATED.match(n))


def _reported_score(score: float) -> float:
    """Four decimal places, reserving EXACT for a genuinely exact input."""
    return EXACT if score == EXACT else min(round(score, 4), 0.9999)


def compare(orig: Chunk, cand: Chunk) -> dict:
    """Score every original function against its match in the recompiled candidate."""
    functions: list[dict] = []
    seen: set[int] = set()

    def walk(oi: int, ci: int | None, depth: int) -> None:
        if oi in seen or depth > 200:
            return
        seen.add(oi)
        op = orig.protos[oi]
        record = {
            "index": oi,
            "name": op.name,
            "line": op.line,
            "weight": max(1, len(op.tokens)),
        }
        if ci is None:
            record.update(score=0.0, candidateLine=None, reason="missing-in-candidate")
            functions.append(record)
            for child in op.children:
                walk(child, None, depth + 1)
            return
        cp = cand.protos[ci]
        total, detail = score_pair(op, cp)
        record.update(score=_reported_score(total), candidateLine=cp.line, candidateIndex=ci, **detail)
        if detail.get("evidence") == "insufficient":
            record["reason"] = "insufficient-evidence"
        leaked = undeclared_locals(op.tokens, cp.tokens)
        if leaked:
            record.update(reason="undeclared-local", undeclared=leaked)
        functions.append(record)
        for o_child, c_child in _align(op.children, cp.children, orig, cand):
            walk(o_child, c_child, depth + 1)

    walk(orig.main, cand.main, 0)
    for i in range(len(orig.protos)):  # protos not reachable from main still count
        if i not in seen:
            walk(i, None, 0)
    weight = sum(f["weight"] for f in functions) or 1
    script = sum(f["score"] * f["weight"] for f in functions) / weight
    return {"score": _reported_score(script), "functions": functions, "counts": bucket_counts(functions)}


def bucket(score: float) -> str:
    if score >= EXACT:
        return "exact"
    if score >= CLOSE:
        return "close"
    if score >= DIFFERS:
        return "differs"
    return "far"


def bucket_counts(functions: list[dict]) -> dict:
    counts = Counter(bucket(f["score"]) for f in functions)
    return {k: counts.get(k, 0) for k in ("exact", "close", "differs", "far")}


# --------------------------------------------------------------------------- compiler


class CompilerMissing(Exception):
    pass


def find_compiler(explicit: str | None = None) -> Path:
    for cand in (explicit, os.environ.get("LUAU_COMPILE")):
        if cand:
            path = Path(cand)
            if path.is_file():
                return path
            raise CompilerMissing(f"luau-compile not found at {cand}")
    for name in ("luau-compile", "luau-compile.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    raise CompilerMissing("luau-compile not found (use --luau-compile or LUAU_COMPILE)")


def compile_source(compiler: Path, source: bytes, level: int, debug: int = 1) -> tuple[bytes | None, str | None]:
    """Return (bytecode, error). Compile errors come back as bytecode version 0 plus a message."""
    with tempfile.TemporaryDirectory(prefix="roundtrip-") as tmp:
        path = Path(tmp) / "candidate.luau"
        path.write_bytes(source)
        try:
            run = subprocess.run(
                [str(compiler), "--binary", f"-O{level}", f"-g{debug}", str(path)],
                capture_output=True,
                timeout=COMPILE_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, "compile-timeout"
    out = run.stdout
    if run.returncode != 0 or not out or out[0] == 0:
        message = (out[1:] if out[:1] == b"\0" else run.stderr or out).decode("utf-8", "replace")
        return None, "compile-error: " + (message.strip().splitlines() or ["unknown"])[0][:200]
    return out, None


def check_source(orig: Chunk, compiler: Path, source: bytes) -> dict:
    """Compile ``source`` at each optimisation level and keep the closest match."""
    best: dict | None = None
    error = None
    for level in OPT_LEVELS:
        binary, error = compile_source(compiler, source, level)
        if binary is None:
            break  # a syntax error does not depend on the level
        try:
            cand = parse(binary, roblox_encoded=False)
        except DecodeError as exc:
            error = f"recompiled bytecode unreadable: {exc}"
            break
        result = compare(orig, cand)
        result["optLevel"] = level
        if best is None or result["score"] > best["score"]:
            best = result
        if result["score"] >= EXACT:
            break
    if best is None:
        functions = [
            {"index": p.index, "name": p.name, "line": p.line, "weight": max(1, len(p.tokens)), "score": 0.0}
            for p in orig.protos
        ]
        return {"score": 0.0, "error": error, "functions": functions, "counts": bucket_counts(functions)}
    return best


def pick(orig: Chunk, compiler: Path, candidates: list[tuple[str, bytes]], merge: bool = False) -> dict:
    """Score candidates; the best script score wins, ties keep the earlier candidate.

    Candidates come in trust order (most reliable decompiler first). A round-trip
    score below exact proves nothing about behaviour, so when no candidate is
    exact the first one that compiles is kept unless another beats it by more
    than ``TRUST_MARGIN``; the merge then only takes exact functions from others.

    ``functions`` says, for every original function, which candidate matched it
    best and how sure that is. With ``merge`` the best script is also patched
    with better functions from the others (see ``merge_functions``).
    """
    results = []
    for name, source in candidates:
        res = check_source(orig, compiler, source)
        res["candidate"] = name
        results.append(res)
    best = max(range(len(results)), key=lambda i: (results[i]["score"], -i)) if results else None
    picked_by = "score"
    if best is not None and results[best]["score"] < EXACT:
        trusted = next((i for i, r in enumerate(results) if not r.get("error")), best)
        if trusted != best and results[best]["score"] - results[trusted]["score"] <= TRUST_MARGIN:
            best, picked_by = trusted, "trust"
    table = function_table(results)
    out = {
        "best": results[best]["candidate"] if best is not None else None,
        "bestScore": results[best]["score"] if best is not None else None,
        "pickedBy": picked_by,
        # Ties retain a preferred source for merging but earn no win, as in _tally.
        "functionWinners": dict(Counter(f["winner"] for f in table if f["winner"] and f["margin"] != 0)),
        "functions": table,
        "candidates": results,
    }
    if merge and best is not None and len(results) > 1:
        out["merged"] = merge_functions(orig, compiler, candidates, results, best, table)
        _repair_merged(orig, compiler, candidates[best][1], results[best], out["merged"])
    return out


def _repair_merged(orig: Chunk, compiler: Path, best_src: bytes, best: dict, merged: dict) -> None:
    """Run ``repair`` on the merged script (or the best one) and fold the result into ``merged``."""
    if best.get("error") or merged["score"] >= EXACT:
        return
    source = merged.get("source") or best_src
    current = {"score": merged["score"], "functions": merged.get("functions") or best["functions"],
               "counts": merged.get("counts") or best["counts"], "optLevel": best.get("optLevel")}  # fmt: skip
    fixed = repair(orig, compiler, source, current)
    merged["repaired"] = {"kept": fixed["kept"], "tried": fixed["tried"]}
    if fixed["source"] is None:
        return
    final = check_source(orig, compiler, fixed["source"])  # every level, as for any candidate
    if final.get("error") or final["score"] <= merged["score"]:
        return
    merged.update(score=final["score"], functions=final["functions"], counts=final["counts"], source=fixed["source"])


# --------------------------------------------------------------------------- per-function ensemble
#
# Several decompilers often get different functions of one script right. The
# round-trip score says, per function, whose output compiles back to the same
# bytecode. ``function_table`` records that choice; ``merge_functions`` builds
# one source from it: start from the best whole script, swap in a better
# function body from another decompiler, recompile, and keep the swap only if
# the whole script now scores higher. A swap that breaks anything is undone, so
# the merged script never scores below the best single candidate.

MIN_GAIN = 0.001  # a function must beat the current one by this much to be tried
TRUST_MARGIN = 0.05  # with no exact candidate, how far the trusted one may trail and still be kept
MERGE_MAX_TRIES = 200  # bound per script; each try is two compiles

_lexer = None


def _luau():
    """The repo's Luau lexer and parser (potassium_ref_pkg/luau_parser.py), loaded without the package."""
    global _lexer
    if _lexer is None:
        import importlib.util

        path = Path(__file__).resolve().parent / "potassium_ref_pkg" / "luau_parser.py"
        spec = importlib.util.spec_from_file_location("_roundtrip_luau_lexer", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod  # dataclasses look the module up while building Token
        spec.loader.exec_module(mod)
        _lexer = mod
    return _lexer


def _lex(text: str):
    return _luau().lex(text)


def confidence(score: float, agree: int) -> str:
    """high: compiles back to the same bytecode (and another decompiler agrees, or nothing better exists);
    medium: close; low: differs; none: far or nothing compiled."""
    if score >= EXACT:
        return "high"
    if score >= CLOSE:
        return "medium"
    if score >= DIFFERS:
        return "low"
    return "none"


def function_table(results: list[dict]) -> list[dict]:
    """One row per original function: winner, its score, runner-up, margin, who else is exact."""
    rows: dict[int, dict] = {}
    scores: dict[int, list[tuple[float, int]]] = {}
    for ci, res in enumerate(results):
        for f in res["functions"]:
            rows.setdefault(f["index"], {k: f.get(k) for k in ("index", "name", "line", "weight")})
            scores.setdefault(f["index"], []).append((f["score"], -ci))
    table = []
    for index in sorted(rows):
        ranked = sorted(scores[index], reverse=True)
        top_score, top_ci = ranked[0]
        row = dict(rows[index])
        agree = [results[-ci]["candidate"] for sc, ci in ranked if sc >= EXACT]
        row.update(
            winner=results[-top_ci]["candidate"] if top_score > 0 else None,
            score=top_score,
            runnerUp=results[-ranked[1][1]]["candidate"] if len(ranked) > 1 else None,
            runnerUpScore=ranked[1][0] if len(ranked) > 1 else None,
            margin=round(top_score - ranked[1][0], 4) if len(ranked) > 1 else None,
            exactBy=agree,
            confidence=confidence(top_score, len(agree)),
        )
        table.append(row)
    return table


def function_spans(text: str) -> list[tuple[int, int]] | None:
    """(start of the parameter list, end of the matching ``end``) for every ``function``, in source order.

    The repo's parser is tried first: it knows Luau's ``if a then b else c`` expressions, which have no
    ``end`` and break a plain keyword count. The keyword count stays as the fallback for text it rejects.
    """
    spans = _parser_spans(text)
    return spans if spans is not None else _keyword_spans(text)


def _parser_spans(text: str) -> list[tuple[int, int]] | None:
    try:
        mod = _luau()
        parser = mod.Parser(text)
        parser.block()
        if parser.current.kind != "eof":
            return None
        tokens = parser.tokens
    except (Exception, RecursionError):  # SyntaxIssue or anything odd: let the fallback try
        return None
    starts = [t.start for t in tokens]
    out: list[tuple[int, int]] = []
    for fn in parser.fn_list:
        k = bisect.bisect_left(starts, fn.token.start)
        while k < len(tokens) and tokens[k].syntax != "(":
            k += 1
        if k == len(tokens) or tokens[k].start >= fn.end:
            return None
        out.append((tokens[k].start, fn.end))
    return out


# a token after which `if` starts an expression, not a statement
_EXPR_BEFORE = {"=", "(", "[", "{", ",", "return", "in", "and", "or", "not", "..", "+", "-", "*", "/", "//", "%",
                "^", "#", "==", "~=", "<", ">", "<=", ">=", "+=", "-=", "*=", "/=", "//=", "%=", "^=", "..=", "::"}


def _keyword_spans(text: str) -> list[tuple[int, int]] | None:
    try:
        tokens = [t for t in _lex(text) if t.kind not in ("comment",)]
    except Exception:
        return None
    spans: list[list[int] | None] = []
    stack: list[int | None] = []  # index into spans for `function`, None for other blocks
    pending_fn: list[int] = []  # spans waiting for their "("
    # `then`/`else` inside an if-expression lead to another expression, so an `if` there is one too
    expr_ifs = 0
    prev = ""
    for tok in tokens:
        if tok.kind not in ("name", "keyword", "symbol", "op"):
            prev = "<literal>"
            continue
        syn = tok.syntax
        if syn == "function":
            spans.append(None)
            pending_fn.append(len(spans) - 1)
            stack.append(len(spans) - 1)
        elif syn == "(" and pending_fn:
            i = pending_fn.pop()
            spans[i] = [tok.start, -1]
        elif syn == "if":
            if prev in _EXPR_BEFORE or (expr_ifs and prev in ("then", "else")):
                expr_ifs += 1
            else:
                stack.append(None)
        elif syn == "do":
            stack.append(None)
        elif syn == "repeat":
            stack.append(-1)
        elif syn == "until":
            if not stack or stack.pop() != -1:
                return None
        elif syn == "end":
            if not stack:
                return None
            top = stack.pop()
            if top == -1:
                return None
            if top is not None:
                if spans[top] is None:
                    return None
                spans[top][1] = tok.end
        prev = syn
    if stack or pending_fn or any(sp is None or sp[1] < 0 for sp in spans):
        return None
    return [(a, b) for a, b in spans]


def _preorder(chunk: Chunk) -> list[int]:
    """Proto indices in source order, main excluded (children lists keep source order)."""
    out: list[int] = []
    seen: set[int] = set()

    def walk(i: int, depth: int) -> None:
        for child in chunk.protos[i].children:
            if child in seen or depth > 200:
                continue
            seen.add(child)
            out.append(child)
            walk(child, depth + 1)

    walk(chunk.main, 0)
    return out


@dataclass
class _Layout:
    """Where each original function lives in one candidate's text."""

    text: str
    span: dict[int, tuple[int, int]]  # original function index -> text span
    upvalues: dict[int, list[str]]  # original function index -> upvalue names in this text


def _layout(orig: Chunk, compiler: Path, source: bytes) -> _Layout | None:
    layout, _ = _layout_or_reason(orig, compiler, source)
    return layout


def layout_problem(orig: Chunk, compiler: Path, source: bytes) -> str | None:
    """Why a source cannot be mapped function by function (None when it can)."""
    return _layout_or_reason(orig, compiler, source)[1]


def _layout_or_reason(orig: Chunk, compiler: Path, source: bytes) -> tuple[_Layout | None, str | None]:
    text = source.decode("utf-8", "replace")
    spans = function_spans(text)
    if spans is None:
        return None, "spans: function boundaries not found in the text"
    binary, err = compile_source(compiler, source, 0, debug=2)  # -O0 keeps constant locals as upvalues
    if binary is None:
        return None, f"compile: {err}"
    try:
        cand = parse(binary, roblox_encoded=False)
    except DecodeError as exc:
        return None, f"decode: {exc}"
    order = _preorder(cand)
    if len(order) != len(spans):
        # the compiler folded or dropped a function; no safe mapping
        return None, f"count: {len(spans)} functions in the text, {len(order)} in the -O0 bytecode"
    at = {proto: spans[k] for k, proto in enumerate(order)}
    span, ups = {}, {}
    for f in compare(orig, cand)["functions"]:
        ci = f.get("candidateIndex")
        if ci is not None and ci in at:
            span[f["index"]] = at[ci]
            ups[f["index"]] = cand.protos[ci].upvalue_names
    return _Layout(text, span, ups), None


def _rename(body: str, mapping: dict[str, str]) -> str:
    """Rename free uses of ``mapping`` keys in ``body``; field names after ``.``/``:`` stay."""
    if not mapping:
        return body
    try:
        tokens = _lex(body)
    except Exception:
        return body
    fields = set()
    if "{" in body and "=" in body:
        # Parse the parameter list and body as a function expression. Commas
        # alone cannot distinguish record keys from multi-assignment targets.
        prefix = "return function"
        try:
            parser = _luau().Parser(prefix + body)
            parser.named_field_offsets = set()
            parser.block()
            fields = {p - len(prefix) for p in parser.named_field_offsets}
        except Exception:
            return body
    out, last, prev = [], 0, None
    for tok in tokens:
        if tok.start in fields:
            prev = tok
            continue
        if tok.kind == "name" and tok.value in mapping and (prev is None or prev.syntax not in (".", ":", "::")):
            out.append(body[last : tok.start])
            out.append(mapping[tok.value])
            last = tok.end
        if tok.kind != "comment":
            prev = tok
    out.append(body[last:])
    return "".join(out)


def _splice(base: _Layout, alt: _Layout, index: int) -> str | None:
    """Base text with function ``index``'s parameters and body taken from ``alt``."""
    if index not in base.span or index not in alt.span:
        return None
    b0, b1 = base.span[index]
    a0, a1 = alt.span[index]
    body = alt.text[a0:a1]
    old, new = alt.upvalues.get(index, []), base.upvalues.get(index, [])
    mapping = _alias_mapping(base.text, alt.text)
    if len(old) == len(new):
        mapping.update({o: n for o, n in zip(old, new) if o and n and o != n})
    return base.text[:b0] + _rename(body, mapping) + base.text[b1:]


_ALIAS = re.compile(r"^local\s+([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\s*;?\s*$", re.M)


def _alias_mapping(base_text: str, alt_text: str) -> dict[str, str]:
    """Names ``alt`` binds at the top to a library function (``local __fissionVectorCtor = vector.create``),
    mapped to the base text's own name for it, or to the library path when the base has none."""
    base = {}
    for name, path in _ALIAS.findall(base_text):
        base.setdefault(path, name)
    mapping = {}
    for name, path in _ALIAS.findall(alt_text):
        target = base.get(path, path)
        if target != name:
            mapping[name] = target
    return mapping


def _strip_block_comments(text: str) -> str:
    return re.sub(r"--\[(=*)\[.*?\]\1\]\s*", "", text, flags=re.S)


def _no_gain_note(index: int, alt: dict, before: dict, after: dict, base: _Layout, alt_layout: _Layout) -> dict:
    """Why splicing ``index`` from ``alt`` did not raise the script score (for --diagnose)."""
    def scores(res: dict) -> dict[int, float]:
        return {f["index"]: f["score"] for f in res["functions"]}

    b, a = scores(before), scores(after)
    dropped = [(i, b[i], a.get(i, 0.0)) for i in b if a.get(i, 0.0) < b[i] - 1e-6]
    b0, b1 = base.span[index]
    a0, a1 = alt_layout.span[index]
    return {
        "index": index,
        "candidate": alt["candidate"],
        "levels": [before.get("optLevel"), alt.get("optLevel"), after.get("optLevel")],
        "fnBefore": b.get(index), "fnAlt": scores(alt).get(index), "fnAfter": a.get(index),
        "scriptBefore": before["score"], "scriptAfter": after["score"],
        "dropped": dropped[:6],
        "upvalues": [base.upvalues.get(index, []), alt_layout.upvalues.get(index, [])],
        "baseText": base.text[b0:b1][:1500], "altText": _strip_block_comments(alt_layout.text[a0:a1])[:1500],
    }


def merge_functions(
    orig: Chunk, compiler: Path, candidates: list[tuple[str, bytes]], results: list[dict], best: int, table: list[dict]
) -> dict:
    """Patch the best script with better-scoring functions from the other candidates."""
    current = results[best]
    if current.get("error"):
        return {"score": current["score"], "base": current["candidate"], "swapped": {}, "tried": 0, "source": None,
                "skipped": {"baseError": 1}}
    base_src = candidates[best][1]
    exact_only = current["score"] < EXACT
    base = _layout(orig, compiler, base_src)
    alts: dict[int, _Layout | None] = {}
    swapped: Counter = Counter()
    skipped: Counter = Counter()  # why a better function was not swapped in
    no_gain: list[dict] = []  # what happened when a better function did not raise the score
    tried = 0
    if base is None:
        skipped["baseLayout"] += 1
    else:
        cur_scores = {f["index"]: f["score"] for f in current["functions"]}
        for index in _preorder(orig):  # source order: a parent is tried before its children
            if tried >= MERGE_MAX_TRIES:
                break
            here = cur_scores.get(index, 0.0)
            # best other candidate for this function
            best_other = None
            for ci, res in enumerate(results):
                f = next((x for x in res["functions"] if x["index"] == index), None)
                if exact_only and (f is None or f["score"] < EXACT):
                    continue  # a guess from another decompiler is no better than the trusted guess
                if f and not res.get("error") and f["score"] > here + MIN_GAIN:
                    if best_other is None or f["score"] > best_other[1]:
                        best_other = (ci, f["score"])
            if best_other is None:
                continue
            ci = best_other[0]
            if ci not in alts:
                alts[ci] = _layout(orig, compiler, candidates[ci][1])
            if alts[ci] is None:
                skipped["altLayout"] += 1
                continue
            text = _splice(base, alts[ci], index)
            if text is None:
                skipped["noSpan"] += 1
                continue
            tried += 1
            res = check_source(orig, compiler, text.encode("utf-8"))
            if res.get("error"):
                skipped["compileError"] += 1
                continue
            if res["score"] <= current["score"] + 1e-6:
                skipped["noGain"] += 1
                if len(no_gain) < 20:
                    no_gain.append(_no_gain_note(index, results[ci], current, res, base, alts[ci]))
                continue
            new_base = _layout(orig, compiler, text.encode("utf-8"))
            if new_base is None:
                skipped["relayout"] += 1
                continue
            base, current = new_base, res
            cur_scores = {f["index"]: f["score"] for f in current["functions"]}
            swapped[results[ci]["candidate"]] += 1
    merged_source = base.text.encode("utf-8") if swapped and base is not None else None
    return {
        "score": current["score"],
        "base": results[best]["candidate"],
        "swapped": dict(swapped),
        "tried": tried,
        "skipped": dict(skipped),
        **({"noGain": no_gain} if no_gain else {}),
        "counts": current["counts"],
        "functions": current["functions"] if swapped else None,
        "source": merged_source,
    }


# --------------------------------------------------------------------------- verified repairs
#
# Decompilers write a multiple assignment such as ``a, b = 1, x`` as two statements, write
# ``self.x, t.y = self.x + p, 20`` as ``self.x += p`` and ``t.y = 20``, or load a global once into
# an alias local (``local createVector = vector.create``). Luau compiles the two forms differently,
# so such a function never compiles back to the same bytecode. ``repair`` tries one rewrite at a
# time on the lines of the functions that are not exact (join a run of assignments, inline an
# alias or a one-use temporary), recompiles, and keeps it only if one more function is then exact
# and none scores lower. Exact bytecode is the proof that the rewrite kept behaviour; a rewrite
# that only scores closer is dropped, since closer bytecode can still run differently.

REPAIR_MAX_TRIES = 300  # bound per script; each try is one compile
REPAIR_MAX_JOIN = 6  # longest run of assignments joined into one
_COMPOUND = {"+=": "+", "-=": "-", "*=": "*", "/=": "/", "//=": "//", "%=": "%", "^=": "^", "..=": ".."}
_BLOCK_WORDS = {"function", "do", "end", "then", "elseif", "repeat", "until", "while", "for", "return", "break",
                "continue", "goto", "export", "type"}  # fmt: skip


def _assignment(line: str) -> tuple[bool, list[str], list[str]] | None:
    """(is local, targets, values) for a one-line assignment; a compound one is expanded."""
    try:
        tokens = [t for t in _lex(line) if t.kind != "eof"]
    except Exception:
        return None
    while tokens and tokens[-1].syntax == ";":
        tokens.pop()
    if not tokens or any(t.syntax in _BLOCK_WORDS for t in tokens) or tokens[0].syntax == "if":
        return None
    is_local = tokens[0].syntax == "local"
    depth, eq, cuts = 0, None, []  # cuts: top-level commas
    for i, t in enumerate(tokens):
        syn = t.syntax
        if syn in ("(", "[", "{"):
            depth += 1
        elif syn in (")", "]", "}"):
            depth -= 1
        elif depth == 0 and syn == ",":
            cuts.append(i)
        elif depth == 0 and eq is None and (syn == "=" or syn in _COMPOUND):
            eq = i
    if eq is None or eq == int(is_local) or depth != 0 or eq == len(tokens) - 1:
        return None

    def parts(lo: int, hi: int) -> list[str]:
        bounds = [lo, *(c for c in cuts if lo <= c < hi), hi]
        out = []
        for a, b in zip(bounds, bounds[1:]):
            first = a if a == lo else a + 1
            if first >= b:
                return []
            out.append(line[tokens[first].start : tokens[b - 1].end].strip())
        return out

    targets, values = parts(int(is_local), eq), parts(eq + 1, len(tokens))
    if not targets or not values:
        return None
    op = tokens[eq].syntax
    if op != "=":
        if is_local or len(targets) != 1 or len(values) != 1:
            return None
        values = [f"{targets[0]} {_COMPOUND[op]} ({values[0]})"]
    return is_local, targets, values


def _owned_lines(text: str, layout: _Layout | None, index: int, main: int) -> list[int]:
    """0-based line numbers of ``text`` that belong to function ``index`` itself, not to a nested one."""
    starts = [0]
    for k, ch in enumerate(text):
        if ch == "\n":
            starts.append(k + 1)
    spans = list(layout.span.values()) if layout else []
    own = layout.span.get(index) if layout and index != main else (0, len(text))
    if own is None:
        return []
    inner = [sp for sp in spans if own[0] <= sp[0] and sp[1] <= own[1] and sp != own]
    out = []
    for n, at in enumerate(starts):
        if own[0] <= at < own[1] and not any(a <= at < b for a, b in inner):
            out.append(n)
    return out


_PATH = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){1,2}")


def _substitute(text: str, name: str, value: str) -> str:
    """``text`` with free uses of ``name`` replaced by ``value``; fields after ``.``/``:`` stay."""
    try:
        tokens = _lex(text)
    except Exception:
        return text
    out, last, prev = [], 0, None
    for tok in tokens:
        if tok.kind == "name" and tok.value == name and (prev is None or prev.syntax not in (".", ":", "::")):
            out += [text[last : tok.start], value]
            last = tok.end
        if tok.kind != "comment":
            prev = tok
    out.append(text[last:])
    return "".join(out)


def _rewrites(lines: list[str], a: int):
    """(kind, new text) for each repair that starts at line ``a``."""
    first = _assignment(lines[a])
    if not first:
        return
    # a run of single assignments: `Y = nil`, `F = nil`, `f = nil` -> `Y, F, f = nil, nil, nil`
    run = [first]
    while len(run) < REPAIR_MAX_JOIN and a + len(run) < len(lines):
        nxt = _assignment(lines[a + len(run)])
        # `a, b = f()` takes all of f's results; a value after it would cut them
        if not nxt or nxt[0] != first[0] or len(run[-1][1]) != len(run[-1][2]):
            break
        run.append(nxt)
        indent = lines[a][: len(lines[a]) - len(lines[a].lstrip())]
        targets = [t for r in run for t in r[1]]
        values = [v for r in run for v in r[2]]
        new = f"{indent}{'local ' if first[0] else ''}{', '.join(targets)} = {', '.join(values)}"
        yield f"join{len(run)}", "\n".join(lines[:a] + [new] + lines[a + len(run) :])
    # `local createVector = vector.create`: an alias the decompiler made for a global it saw loaded once
    if first[0] and len(first[1]) == 1 and len(first[2]) == 1 and _PATH.fullmatch(first[2][0]):
        name = first[1][0].split(":", 1)[0].strip()
        if re.fullmatch(r"[A-Za-z_]\w*", name):
            rest = _substitute("\n".join(lines[a + 1 :]), name, first[2][0])
            yield "alias", "\n".join(lines[:a] + [rest])
    # `local a2 = a` then one use of a2: a temporary the decompiler named
    if first[0] and len(first[1]) == 1 and len(first[2]) == 1:
        name = first[1][0].split(":", 1)[0].strip()
        rest = "\n".join(lines[a + 1 :])
        if re.fullmatch(r"[A-Za-z_]\w*", name) and len(re.findall(rf"(?<![\w.:]){re.escape(name)}\b", rest)) == 1:
            value = first[2][0]
            if not re.fullmatch(r"[\w.]+|\"[^\"]*\"", value):
                value = f"({value})"
            yield "inline", "\n".join(lines[:a] + [_substitute(rest, name, value)])


def repair(orig: Chunk, compiler: Path, source: bytes, current: dict) -> dict:
    """Rewrite split statements in the functions of ``source`` that are not exact (see the comment above)."""
    text = source.decode("utf-8", "replace")
    tried = 0
    kept: Counter = Counter()
    level = current.get("optLevel", OPT_LEVELS[0])
    failed: set[tuple] = set()  # a rewrite that did not help is not tried again on the same lines
    while tried < REPAIR_MAX_TRIES:
        weak = [f["index"] for f in current["functions"] if f["score"] < EXACT]
        if not weak:
            break
        layout = _layout(orig, compiler, text.encode("utf-8")) if weak != [orig.main] else None
        lines = text.split("\n")
        starts = sorted({n for index in weak for n in _owned_lines(text, layout, index, orig.main) if lines[n].strip()})
        before = {f["index"]: f["score"] for f in current["functions"]}
        better = None
        for a in starts:
            for kind, cand_text in _rewrites(lines, a):
                key = (kind, *lines[a : a + REPAIR_MAX_JOIN])
                if key in failed:
                    continue
                if tried >= REPAIR_MAX_TRIES:
                    break
                tried += 1
                failed.add(key)
                binary, _ = compile_source(compiler, cand_text.encode("utf-8"), level)
                if binary is None:
                    continue
                try:
                    res = compare(orig, parse(binary, roblox_encoded=False))
                except DecodeError:
                    continue
                # Only an exact function proves the rewrite kept behaviour, so a closer but
                # still different function is not enough: one more must be exact, none worse.
                exact = sum(f["score"] >= EXACT for f in res["functions"])
                if exact > sum(v >= EXACT for v in before.values()) and all(
                    f["score"] >= before.get(f["index"], 0.0) - 1e-9 for f in res["functions"]
                ):
                    res["optLevel"] = level
                    better = (kind, cand_text, res)
                    break
            if better or tried >= REPAIR_MAX_TRIES:
                break
        if better is None:
            break
        kind, text, current = better
        kept[kind.rstrip("0123456789")] += 1
    return {"kept": dict(kept), "tried": tried, "score": current["score"], "functions": current["functions"],
            "counts": current["counts"], "source": text.encode("utf-8") if kept else None}  # fmt: skip


# --------------------------------------------------------------------------- diagnostics


def recompiled(orig: Chunk, compiler: Path, source: bytes) -> tuple[Chunk | None, dict | None]:
    """The candidate's recompiled chunk at its best level, with its compare() result."""
    best: tuple[Chunk | None, dict | None] = (None, None)
    for level in OPT_LEVELS:
        binary, _ = compile_source(compiler, source, level)
        if binary is None:
            break
        try:
            cand = parse(binary, roblox_encoded=False)
        except DecodeError:
            break
        result = compare(orig, cand)
        if best[1] is None or result["score"] > best[1]["score"]:
            best = (cand, result)
        if result["score"] >= EXACT:
            break
    return best


def _token_kind(token: str) -> str:
    return token.split("@", 1)[0].split(":", 1)[0]


def difference_kind(op: Proto, cp: Proto | None) -> tuple[str, str]:
    """(group, example) for why a recompiled function differs from the original."""
    if cp is None:
        return "missing in the candidate", ""
    leaked = undeclared_locals(op.tokens, cp.tokens)
    if leaked:  # first: it also shows up as a lost upvalue, but this is the cause
        return "undeclared local", ", ".join(leaked[:3])
    sig = [
        name
        for name, same in (
            ("params", op.num_params == cp.num_params),
            ("upvalues", op.nups == cp.nups),
            ("vararg", op.is_vararg == cp.is_vararg),
            ("children", len(op.children) == len(cp.children)),
        )
        if not same
    ]
    if sig:
        return "signature: " + "+".join(sig), f"upvalues {op.nups}->{cp.nups}, children {len(op.children)}->{len(cp.children)}"
    if op.flow == cp.flow:
        return "types only", ""
    sm = difflib.SequenceMatcher(None, op.flow, cp.flow, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        a, b = op.tokens[i1 : min(i2, i1 + 2)], cp.tokens[j1 : min(j2, j1 + 2)]
        group = f"{tag} {' '.join(map(_token_kind, a)) or '-'} -> {' '.join(map(_token_kind, b)) or '-'}"
        return group, f"{' '.join(a)} -> {' '.join(b)}"
    return "other", ""


# --------------------------------------------------------------------------- export folders


def _read_manifest(root: Path) -> list[dict]:
    path = root / "manifest.partial.jsonl"
    if not path.is_file():
        raise SystemExit(f"{root}: not a Native Exporter folder (manifest.partial.jsonl missing)")
    records: dict[str, dict] = {}
    order: list[str] = []
    for line in path.read_text("utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = rec.get("robloxPath") or json.dumps(rec.get("pathSegments")) or str(len(order))
        if key not in records:
            order.append(key)
        records[key] = rec  # later lines replace earlier ones (resumed runs)
    return [records[k] for k in order]


def _inside(root: Path, relative: str | None) -> Path | None:
    if not relative:
        return None
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        return None
    path = root / rel
    return path if path.is_file() else None


def _tally(totals: Counter, result: dict) -> None:
    """Add one script's per-function and merge numbers to ``totals``."""
    totals["scored"] += 1
    totals["best:" + bucket(result["bestScore"] or 0.0)] += 1
    if result.get("pickedBy") == "trust":
        totals["pick:trust"] += 1  # no exact candidate; kept the trusted decompiler's output
    for row in result["functions"]:
        totals["fn:total"] += 1
        if row["winner"] and row["margin"] == 0:
            totals["fn:tie"] += 1  # first candidate keeps it, but nobody "won"
        elif row["winner"]:
            totals["fn:win:" + row["winner"]] += 1
        for name in row["exactBy"]:
            totals["fn:exact:" + name] += 1
        if len(row["exactBy"]) == 1:
            totals["fn:onlyExact:" + row["exactBy"][0]] += 1
        if not row["exactBy"]:
            totals["fn:noneExact"] += 1
        if row["score"] < DIFFERS:
            totals["fn:allFar"] += 1
    for cand in result["candidates"]:
        leaked = sum(1 for f in cand["functions"] if f.get("undeclared"))
        if leaked:
            totals["fn:undeclared:" + cand["candidate"]] += leaked  # output uses a local out of its scope
    merged = result.get("merged")
    if merged and merged.get("swapped"):
        totals["merged:improvedScripts"] += 1
        totals["merged:functionsSwapped"] += sum(merged["swapped"].values())
    for why, n in ((merged or {}).get("skipped") or {}).items():
        totals["merged:skipped:" + why] += n
    kept = ((merged or {}).get("repaired") or {}).get("kept") or {}
    if kept and merged.get("source"):
        totals["merged:repairedScripts"] += 1
        for kind, n in kept.items():
            totals["merged:repair:" + kind] += n
        final_exact = {f["index"] for f in merged.get("functions") or () if f["score"] >= EXACT}
        # functions no decompiler got right that the repaired script gets right
        totals["fn:noneExactRepaired"] += sum(1 for row in result["functions"] if not row["exactBy"] and row["index"] in final_exact)
    final = merged["score"] if merged else result["bestScore"] or 0.0
    totals["final:" + bucket(final)] += 1


def _script_entry(result: dict, texts: bool = False) -> tuple[dict, bytes | None]:
    entry = {
        "best": result["best"],
        "bestScore": result["bestScore"],
        "pickedBy": result.get("pickedBy", "score"),
        "functionWinners": result["functionWinners"],
        "functions": result["functions"],
        "candidates": [
            {
                "candidate": c["candidate"],
                "score": c["score"],
                "error": c.get("error"),
                "optLevel": c.get("optLevel"),
                "counts": c["counts"],
                "functions": c["functions"],
            }
            for c in result["candidates"]
        ],
    }
    source = None
    merged = result.get("merged")
    if merged:
        source = merged.get("source")
        entry["merged"] = {k: merged.get(k) for k in ("score", "base", "swapped", "tried", "skipped", "repaired", "counts", "functions")}
        if merged.get("noGain"):  # source text only when asked (bench diagnosis on public test code)
            entry["merged"]["noGain"] = [n if texts else {k: v for k, v in n.items() if not k.endswith("Text")}
                                         for n in merged["noGain"]]  # fmt: skip
    return entry, source


def score_export(
    root: Path, compiler: Path, alts: list[tuple[str, Path]], progress=None, merge: bool = False
) -> tuple[dict, dict[str, bytes]]:
    """Score every script of an export. Returns the report and, with ``merge``, merged sources by robloxPath."""
    scripts = []
    merged_sources: dict[str, bytes] = {}
    totals = Counter()
    for n, rec in enumerate(_read_manifest(root)):
        bc_path = _inside(root, rec.get("bytecodeFile"))
        if bc_path is None:
            totals["noBytecode"] += 1
            continue
        try:
            orig = parse(bc_path.read_bytes(), roblox_encoded=rec.get("bytecodeRobloxEncoded", True))
        except DecodeError:
            totals["unreadableBytecode"] += 1
            continue
        candidates: list[tuple[str, bytes]] = []
        src = _inside(root, rec.get("sourceFile"))
        if src is not None:
            candidates.append((rec.get("decompiler") or "potassium", src.read_bytes()))
        candidates.extend(_alt_sources(alts, bc_path.stem))
        if not candidates:
            totals["noCandidate"] += 1
            continue
        result = pick(orig, compiler, candidates, merge=merge)
        entry, merged_source = _script_entry(result)
        entry = {"robloxPath": rec.get("robloxPath"), "bytecodeFile": rec.get("bytecodeFile"),
                 "sourceFile": rec.get("sourceFile"), **entry}  # fmt: skip
        if merged_source is not None and rec.get("robloxPath"):
            merged_sources[rec["robloxPath"]] = merged_source
        scripts.append(entry)
        _tally(totals, result)
        if result["best"] and src is not None and result["best"] != candidates[0][0]:
            totals["altBeatsPrimary"] += 1
        if progress and n % 50 == 0:
            progress(n)
    return {"schema": SCHEMA, "totals": dict(sorted(totals.items())), "scripts": scripts}, merged_sources


def _alt_sources(alts: list[tuple[str, Path]], stem: str) -> list[tuple[str, bytes]]:
    out = []
    for name, folder in alts:
        for ext in (".luau", ".lua"):
            alt = folder / f"{stem}{ext}"
            if alt.is_file():
                out.append((name, alt.read_bytes()))
                break
    return out


BYTECODE_SUFFIXES = (".bin", ".luauc", ".bytecode")


def score_folder(
    folder: Path, compiler: Path, alts: list[tuple[str, Path]], merge: bool = True, out: Path | None = None,
    texts: bool = False,
) -> dict:
    """Bench mode: every bytecode file in ``folder`` against same-stem sources from each ``--alt`` folder.

    No source names or text are printed or stored, only scores (``texts`` keeps the
    function text of failed swaps, for bench diagnosis only). With ``out``,
    the merged sources are written there as ``<stem>.luau``.
    """
    totals = Counter()
    scripts = []
    for bc_path in sorted(p for p in folder.iterdir() if p.suffix in BYTECODE_SUFFIXES and p.is_file()):
        try:
            orig = parse(bc_path.read_bytes())
        except DecodeError:
            totals["unreadableBytecode"] += 1
            continue
        candidates = _alt_sources(alts, bc_path.stem)
        missing = [name for name, _ in alts if name not in {c[0] for c in candidates}]
        for name in missing:
            totals["noOutput:" + name] += 1
        if not candidates:
            totals["noCandidate"] += 1
            continue
        result = pick(orig, compiler, candidates, merge=merge)
        entry, merged_source = _script_entry(result, texts)
        scripts.append({"bytecode": bc_path.name, **entry})
        _tally(totals, result)
        # The fallback source is still available for inspection when every
        # candidate failed, but its position in the input list earns no win.
        if any(c["candidate"] == result["best"] and not c.get("error") for c in result["candidates"]):
            totals["scriptWin:" + result["best"]] += 1
        else:
            totals["scriptNoWinner"] += 1
        if out is not None:
            out.mkdir(parents=True, exist_ok=True)
            best_source = merged_source or dict(candidates).get(result["best"])
            if best_source is not None:
                (out / f"{bc_path.stem}.luau").write_bytes(best_source)
    return {"schema": SCHEMA, "totals": dict(sorted(totals.items())), "scripts": scripts}


def write_best(
    root: Path, report: dict, alts: list[tuple[str, Path]], out: Path, merged: dict[str, bytes] | None = None
) -> int:
    """Copy the export to ``out`` with each script pointed at its best-scoring source.

    A merged source (best script patched with better functions) wins over every
    single candidate, because it only exists when it scored higher.
    """
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty")
    alt_dirs = dict(alts)
    best_by_path = {s["robloxPath"]: s for s in report["scripts"]}
    out.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", "remotes.json", "remotes.partial.jsonl", "summary.json"):
        if (root / name).is_file():
            shutil.copy2(root / name, out / name)
    changed = 0
    lines = []
    for rec in _read_manifest(root):
        rec = dict(rec)
        for key in ("sourceFile", "bytecodeFile"):
            src = _inside(root, rec.get(key))
            if src is not None:
                dst = out / rec[key]
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists():
                    shutil.copy2(src, dst)
        entry = best_by_path.get(rec.get("robloxPath"))
        winner = entry and entry["best"]
        merged_source = (merged or {}).get(rec.get("robloxPath"))
        if merged_source is not None and entry and entry.get("bytecodeFile"):
            stem = Path(entry["bytecodeFile"]).stem
            rel = f"sources/roundtrip-merged/{stem}.luau"
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            (out / rel).write_bytes(merged_source)
            rec["sourceFile"] = rel
            rec["status"] = "decompiled"
            rec["decompiler"] = "merged:" + "+".join([entry["merged"]["base"], *sorted(entry["merged"]["swapped"])])
            changed += 1
        elif winner and winner in alt_dirs and entry["bytecodeFile"]:
            stem = Path(entry["bytecodeFile"]).stem
            for ext in (".luau", ".lua"):
                alt = alt_dirs[winner] / f"{stem}{ext}"
                if alt.is_file():
                    rel = f"sources/roundtrip-{winner}/{stem}.luau"
                    (out / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(alt, out / rel)
                    rec["sourceFile"] = rel
                    rec["status"] = "decompiled"
                    rec["decompiler"] = winner
                    changed += 1
                    break
        lines.append(json.dumps(rec, ensure_ascii=False))
    (out / "manifest.partial.jsonl").write_text("\n".join(lines) + "\n", "utf-8")
    return changed


# --------------------------------------------------------------------------- types


def type_report(files: list[Path]) -> dict:
    """Function types kept in bytecode: hints for decompiled code (parameter and local types)."""
    totals: Counter = Counter()
    type_counts: Counter = Counter()
    scripts = []
    for f in files:
        totals["files"] += 1
        try:
            chunk = parse(f.read_bytes())
        except (DecodeError, OSError):
            totals["unreadable"] += 1
            continue
        totals["scripts"] += 1
        functions = []
        for p in chunk.protos:
            totals["functions"] += 1
            if not p.types:
                continue
            totals["functionsWithTypeInfo"] += 1
            if not p.types.informative:
                continue
            totals["functionsWithTypes"] += 1
            type_counts.update(t for t in p.types.params + p.types.upvalues + p.types.locals if t != "any")
            functions.append(
                {
                    "index": p.index,
                    "name": p.name,
                    "line": p.line,
                    "params": p.types.params,
                    "upvalues": p.types.upvalues,
                    "locals": [t for t in p.types.locals if t != "any"],
                }
            )
        if functions:
            totals["scriptsWithTypes"] += 1
            scripts.append({"file": str(f), "functions": functions})
    return {"schema": SCHEMA, "totals": dict(sorted(totals.items())), "types": dict(type_counts.most_common()), "scripts": scripts}


def _bytecode_files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            out.extend(f for f in sorted(p.rglob("*")) if f.is_file() and f.suffix.lower() in (".bin", ".luac", ".bytecode"))
        else:
            out.append(p)
    return out


# --------------------------------------------------------------------------- CLI


def _print_counts(label: str, result: dict) -> None:
    c = result["counts"]
    err = f"  ({result['error'].split(':', 1)[0]})" if result.get("error") else ""
    print(
        f"{label}: score {result['score']:.3f}  functions exact {c['exact']}, close {c['close']}, "
        f"differs {c['differs']}, far {c['far']}{err}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--luau-compile", help="path to luau-compile")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("bytecode", type=Path)
    c.add_argument("source", type=Path)
    c.add_argument("--json", type=Path)
    p = sub.add_parser("pick")
    p.add_argument("bytecode", type=Path)
    p.add_argument("sources", type=Path, nargs="+")
    p.add_argument("--names", help="comma-separated candidate names")
    p.add_argument("--json", type=Path)
    p.add_argument("--merge", type=Path, metavar="OUT.luau", help="write the best script patched with better functions")
    t = sub.add_parser("types", help="list the types kept in bytecode (needs no compiler)")
    t.add_argument("paths", type=Path, nargs="+")
    t.add_argument("--json", type=Path)
    e = sub.add_parser("export")
    e.add_argument("root", type=Path)
    e.add_argument("--alt", action="append", default=[], metavar="NAME=DIR", help="repeat; tried after Potassium's source, in this order")
    e.add_argument("--out", type=Path, help="report path (default EXPORT_DIR/roundtrip.json)")
    e.add_argument("--write-best", type=Path, metavar="OUT_DIR")
    e.add_argument("--merge", action="store_true", help="also patch each best script with better functions")
    f = sub.add_parser("folder")
    f.add_argument("root", type=Path, help="folder of bytecode files (.bin, .luauc, .bytecode)")
    f.add_argument("--alt", action="append", default=[], metavar="NAME=DIR", help="repeat; trust order, most reliable first")
    f.add_argument("--out", type=Path, help="report path (default ROOT/roundtrip-folder.json)")
    f.add_argument("--write-merged", type=Path, metavar="OUT_DIR", help="write the chosen source per file")
    f.add_argument("--no-merge", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "types":
        report = type_report(_bytecode_files(args.paths))
        for key, value in report["totals"].items():
            print(f"{key}: {value}")
        if report["types"]:
            print("types: " + ", ".join(f"{k} {v}" for k, v in list(report["types"].items())[:12]))
        if args.json:
            args.json.write_text(json.dumps(report, indent=1, ensure_ascii=False), "utf-8")
        return 0

    try:
        compiler = find_compiler(args.luau_compile)
    except CompilerMissing as exc:
        print(exc, file=sys.stderr)
        return 2

    if args.cmd in ("check", "pick"):
        try:
            orig = parse(args.bytecode.read_bytes())
        except DecodeError as exc:
            print(f"bytecode unreadable: {exc}", file=sys.stderr)
            return 1
        if args.cmd == "check":
            result = check_source(orig, compiler, args.source.read_bytes())
            _print_counts("candidate", result)
        else:
            names = args.names.split(",") if args.names else [s.stem for s in args.sources]
            if len(names) != len(args.sources):
                print("--names must name every source", file=sys.stderr)
                return 2
            result = pick(
                orig, compiler, [(n, s.read_bytes()) for n, s in zip(names, args.sources)], merge=bool(args.merge)
            )
            for cand in result["candidates"]:
                _print_counts(cand["candidate"], cand)
            print(f"best: {result['best']}  function winners: {result['functionWinners']}")
            merged = result.get("merged")
            if args.merge and merged:
                source = merged.pop("source")
                if source is not None:
                    args.merge.write_bytes(source)
                    print(f"merged: score {merged['score']:.3f}  functions swapped in: {merged['swapped']}")
                else:
                    print("merged: no function swap raised the score; nothing written")
        if args.json:
            if isinstance(result.get("merged"), dict):
                result["merged"].pop("source", None)
            args.json.write_text(json.dumps(result, indent=1, ensure_ascii=False), "utf-8")
        return 0

    alts = []
    for item in args.alt:
        name, _, folder = item.partition("=")
        if not name or not folder or not Path(folder).is_dir():
            print(f"--alt {item!r}: expected NAME=EXISTING_DIR", file=sys.stderr)
            return 2
        alts.append((name, Path(folder)))
    if args.cmd == "folder":
        if not alts:
            print("folder needs at least one --alt NAME=DIR", file=sys.stderr)
            return 2
        report = score_folder(args.root, compiler, alts, merge=not args.no_merge, out=args.write_merged)
        out = args.out or args.root / "roundtrip-folder.json"
        out.write_text(json.dumps(report, indent=1, ensure_ascii=False), "utf-8")
        for key, value in report["totals"].items():
            print(f"{key}: {value}")
        return 0
    report, merged = score_export(
        args.root, compiler, alts, progress=lambda n: print(f"  {n} scripts...", file=sys.stderr), merge=args.merge
    )
    out = args.out or args.root / "roundtrip.json"
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False), "utf-8")
    for key, value in report["totals"].items():
        print(f"{key}: {value}")
    if not report["scripts"] and report["totals"].get("noBytecode"):
        print("no script kept its bytecode: export again with DumpBytecodeAlways = true")
    if args.write_best:
        changed = write_best(args.root, report, alts, args.write_best, merged)
        print(f"wrote {args.write_best} ({changed} scripts switched to another decompiler)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
