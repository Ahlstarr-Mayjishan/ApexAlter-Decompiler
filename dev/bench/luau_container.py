"""Container unpacking and opcode decoding for Luau bytecode dumps.

Turns whatever a dump file holds into plain Luau bytecode that any open-source
decompiler can read: raw bytecode (versions 3..14), a bare Zstd frame, an RSB1
container or an XXH32-scrambled RSB1 container, and, when the opcode bytes are
the Roblox client encoding (op * 227 mod 256), rewrites them to the plain
opcodes that luau-compile emits.

The container code is copied from dev/scripts/bytecode_names_audit.py (draft
PR #8) so this folder stands alone. The bytecode layout follows
VM/src/lvmload.cpp and Common/include/Luau/BytecodeUtils.h in luau-lang/luau.
"""

from __future__ import annotations

import struct

RSB1_MAGIC = b"RSB1"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
MAX_DECOMPRESSED = 64 * 1024 * 1024
DEFAULT_SUFFIXES = {".bin", ".luac", ".bytecode"}

# Constant tags (Common/include/Luau/Bytecode.h, LuauBytecodeConstantType).
K_NIL, K_BOOL, K_NUMBER, K_STRING, K_IMPORT, K_TABLE, K_CLOSURE = 0, 1, 2, 3, 4, 5, 6
K_VECTOR, K_TABLE_WITH_CONSTANTS, K_INTEGER_DEPRECATED = 7, 8, 9
K_CLASS_SHAPE, K_VECTORD = 10, 11
LPF_INLINABLE = 1 << 3
LFT_CALLTARGET, LFT_CONSTRUCT = 0, 1


class ZstdUnavailable(Exception):
    pass


class DecodeError(Exception):
    pass


# --------------------------------------------------------------------------- containers


def _xxh32(data: bytes, seed: int) -> int:
    p1, p2, p3, p4, p5 = 0x9E3779B1, 0x85EBCA77, 0xC2B2AE3D, 0x27D4EB2F, 0x165667B1
    mask = 0xFFFFFFFF

    def rotl(x: int, r: int) -> int:
        return ((x << r) | (x >> (32 - r))) & mask

    def rnd(acc: int, lane: int) -> int:
        return (rotl((acc + lane * p2) & mask, 13) * p1) & mask

    n = len(data)
    pos = 0
    if n >= 16:
        v1, v2, v3, v4 = (seed + p1 + p2) & mask, (seed + p2) & mask, seed, (seed - p1) & mask
        while pos + 16 <= n:
            a, b, c, d = struct.unpack_from("<4I", data, pos)
            v1, v2, v3, v4 = rnd(v1, a), rnd(v2, b), rnd(v3, c), rnd(v4, d)
            pos += 16
        h = (rotl(v1, 1) + rotl(v2, 7) + rotl(v3, 12) + rotl(v4, 18)) & mask
    else:
        h = (seed + p5) & mask
    h = (h + n) & mask
    while pos + 4 <= n:
        (lane,) = struct.unpack_from("<I", data, pos)
        h = (rotl((h + lane * p3) & mask, 17) * p4) & mask
        pos += 4
    while pos < n:
        h = (rotl((h + data[pos] * p5) & mask, 11) * p1) & mask
        pos += 1
    h ^= h >> 15
    h = (h * p2) & mask
    h ^= h >> 13
    h = (h * p3) & mask
    h ^= h >> 16
    return h


_ZSTD_BACKEND = None


def _libzstd_backend():
    """Fallback: the system libzstd through ctypes (common on Linux/macOS)."""
    import ctypes
    import ctypes.util

    name = ctypes.util.find_library("zstd")
    if not name:
        return None
    lib = ctypes.CDLL(name)
    lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
    lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.ZSTD_decompress.restype = ctypes.c_size_t
    lib.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]

    def decompress(payload: bytes) -> bytes:
        size = lib.ZSTD_getFrameContentSize(payload, len(payload))
        if size >= 0xFFFFFFFFFFFFFFFE:  # unknown or error: fall back to the cap
            size = MAX_DECOMPRESSED + 1
        size = min(size, MAX_DECOMPRESSED + 1)
        buf = ctypes.create_string_buffer(max(1, size))
        n = lib.ZSTD_decompress(buf, size, payload, len(payload))
        if lib.ZSTD_isError(n):
            raise ValueError("libzstd reported an error")
        return buf.raw[:n]

    return decompress


def _zstd_backend():
    global _ZSTD_BACKEND
    if _ZSTD_BACKEND is None:
        try:
            from compression import zstd as _cz  # Python 3.14+

            _ZSTD_BACKEND = _cz.decompress
        except ImportError:
            try:
                import zstandard  # type: ignore

                def _zs(payload: bytes) -> bytes:
                    return zstandard.ZstdDecompressor().stream_reader(payload).read(MAX_DECOMPRESSED + 1)

                _ZSTD_BACKEND = _zs
            except ImportError:
                _ZSTD_BACKEND = _libzstd_backend() or False
    return _ZSTD_BACKEND


def _zstd_decompress(payload: bytes) -> bytes:
    backend = _zstd_backend()
    if not backend:
        raise ZstdUnavailable("needs zstd: Python 3.14+ or `pip install zstandard`")
    try:
        out = backend(payload)
    except Exception as exc:  # noqa: BLE001 - any decoder failure is a decode error
        raise DecodeError(f"zstd decompression failed: {exc}") from exc
    if len(out) > MAX_DECOMPRESSED:
        raise DecodeError("decompressed bytecode exceeds 64 MiB")
    return out


def _valid_version(v: int) -> bool:
    return 3 <= v <= 14 or v == 100


def _unpack_rsb1(buf: bytes) -> bytes:
    for start in (8, 4):  # [RSB1][size u32][zstd] or [RSB1][zstd]
        if len(buf) >= start + 4 and buf[start : start + 4] == ZSTD_MAGIC:
            try:
                out = _zstd_decompress(buf[start:])
            except DecodeError:
                continue
            if out and _valid_version(out[0]):
                return out
    raise DecodeError("RSB1 container did not hold Zstd-compressed Luau bytecode")


def _unscramble_rsb1(raw: bytes) -> bytes | None:
    if len(raw) < 12:
        return None
    key = bytes(((raw[i] ^ RSB1_MAGIC[i]) - i * 41) & 0xFF for i in range(4))
    out = bytes(b ^ ((key[i & 3] + i * 41) & 0xFF) for i, b in enumerate(raw))
    if out[:4] != RSB1_MAGIC:
        return None
    if _xxh32(out, 42) != int.from_bytes(key, "little"):
        return None
    return out


def normalize(raw: bytes) -> tuple[bytes, str]:
    """Return (raw Luau bytecode, container name)."""
    if len(raw) < 4:
        raise DecodeError("file shorter than 4 bytes")
    if raw[0] == 0:
        raise DecodeError("compile error chunk (version byte 0)")
    if raw[:4] == RSB1_MAGIC:
        return _unpack_rsb1(raw), "rsb1-plain"
    if raw[:4] == ZSTD_MAGIC:
        out = _zstd_decompress(raw)
        if len(out) >= 4 and _valid_version(out[0]):
            return out, "zstd"
        raise DecodeError("Zstd payload is not Luau bytecode")
    unscrambled = _unscramble_rsb1(raw)
    if unscrambled is not None:
        return _unpack_rsb1(unscrambled), "rsb1-scrambled"
    if _valid_version(raw[0]):
        return raw, "raw"
    raise DecodeError(f"unknown header byte 0x{raw[0]:02x}")



class Reader:
    def __init__(self, data: bytes, pos: int = 0, end: int | None = None):
        self.data = data
        self.pos = pos
        self.end = len(data) if end is None else end

    def u8(self) -> int:
        if self.pos >= self.end:
            raise DecodeError(f"unexpected end of data at byte {self.pos}")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def skip(self, n: int) -> None:
        if n < 0 or self.pos + n > self.end:
            raise DecodeError(f"unexpected end of data skipping {n} bytes at {self.pos}")
        self.pos += n

    def take(self, n: int) -> bytes:
        start = self.pos
        self.skip(n)
        return self.data[start : self.pos]

    def varint(self, max_bytes: int = 5) -> int:
        result = shift = 0
        for _ in range(max_bytes):
            b = self.u8()
            result |= (b & 0x7F) << shift
            if not b & 0x80:
                return result
            shift += 7
        raise DecodeError("varint too long")



def _skip_constants(r: Reader, count: int) -> None:
    for _ in range(count):
        tag = r.u8()
        if tag == K_NIL:
            pass
        elif tag == K_BOOL:
            r.skip(1)
        elif tag == K_NUMBER:
            r.skip(8)
        elif tag in (K_STRING, K_CLOSURE):
            r.varint()
        elif tag == K_IMPORT:
            r.skip(4)
        elif tag == K_TABLE:
            for _ in range(r.varint()):
                r.varint()
        elif tag == K_TABLE_WITH_CONSTANTS:
            for _ in range(r.varint()):
                r.varint()
                r.skip(4)
        elif tag == K_VECTOR:
            r.skip(16)
        elif tag == K_INTEGER_DEPRECATED:
            r.skip(8)
        elif tag == K_CLASS_SHAPE:
            r.varint()  # class name constant
            private_fields = r.u8()
            private_methods = r.u8()
            props = r.varint()
            methods = r.varint()
            public = (props - private_fields) + (methods - private_methods)
            if public < 0:
                raise DecodeError("class shape with negative member count")
            for _ in range(public):
                r.varint()
        elif tag == K_VECTORD:
            r.skip(32)
        else:
            raise DecodeError(f"unknown constant tag {tag}")


# --------------------------------------------------------------------------- opcodes

# Opcodes that take an AUX word (BytecodeUtils.h getOpLength, Luau 0.750).
AUX_OPS = frozenset({7, 8, 12, 15, 16, 20, 27, 28, 29, 30, 31, 32, 53, 55, 58, 60, 66, 74, 75,
                     77, 78, 79, 80, 83, 84, 85, 86, 87, 88, 90, 91, 93, 94})
OP_COUNT = 95  # LOP__COUNT in Luau 0.750
OP_PREPVARARGS = 65
ROBLOX_ENCODE = 227  # client bytes are op * 227 mod 256
ROBLOX_DECODE = 203  # 227 * 203 == 1 mod 256


def _code_span(r: Reader, version: int, types_version: int) -> tuple[int, int]:
    """Read a proto header up to its code; return (code offset, instruction count)."""
    r.u8()  # maxstacksize
    r.u8()  # numparams
    r.u8()  # nups
    r.u8()  # is_vararg
    if version >= 4:
        r.u8()  # flags
        if types_version:
            r.skip(r.varint())
    size_code = r.varint()
    start = r.pos
    r.skip(size_code * 4)
    return start, size_code


def _skip_proto_tail(r: Reader, version: int, size_code: int, flags: int) -> None:
    _skip_constants(r, r.varint())
    for _ in range(r.varint()):
        r.varint()
    r.varint()  # linedefined
    r.varint()  # debugname
    if r.u8():
        gap = r.u8()
        intervals = ((size_code - 1) >> gap) + 1 if size_code > 0 else 0
        r.skip(size_code + intervals * 4)
    if r.u8():
        for _ in range(r.varint()):
            r.varint(); r.varint(); r.varint(); r.u8()
        for _ in range(r.varint()):
            r.varint()
    if version >= 11:
        for _ in range(r.varint()):
            r.u8(); r.varint()
    if version >= 12 and flags & (1 << 3):
        r.varint(max_bytes=10)


def code_spans(data: bytes) -> list[tuple[int, int]]:
    """(byte offset, instruction count) of every proto's code array."""
    r = Reader(data)
    version = r.u8()
    if not _valid_version(version):
        raise DecodeError(f"unsupported bytecode version {version}")
    types_version = r.u8() if version >= 4 else 0
    for _ in range(r.varint()):
        r.skip(r.varint())
    if types_version == 3:
        while r.u8() != 0:
            r.varint()
    spans = []
    for _ in range(r.varint()):
        if version >= 12:
            size = r.varint()
            start = r.pos
            r.skip(size)
            sub = Reader(data, start, start + size)
            spans.append(_code_span(sub, version, types_version))
        else:
            head = r.pos
            flags_pos = head + 4
            span = _code_span(r, version, types_version)
            flags = data[flags_pos] if version >= 4 else 0
            _skip_proto_tail(r, version, span[1], flags)
            spans.append(span)
    return spans


def _bad_ops(data: bytes, spans: list[tuple[int, int]], key: int) -> tuple[int, int]:
    """Walk every proto with opcode = byte * key; count (invalid, total) opcodes."""
    bad = total = 0
    for off, count in spans:
        i = 0
        while i < count:
            op = (data[off + i * 4] * key) & 0xFF
            total += 1
            if op >= OP_COUNT:
                bad += 1
                i += 1
                continue
            i += 2 if op in AUX_OPS else 1
    return bad, total


def detect_encoding(data: bytes, spans: list[tuple[int, int]] | None = None) -> str:
    """'plain' or 'roblox' (opcode bytes multiplied by 227)."""
    spans = code_spans(data) if spans is None else spans
    plain_bad, _ = _bad_ops(data, spans, 1)
    rbx_bad, _ = _bad_ops(data, spans, ROBLOX_DECODE)
    if rbx_bad < plain_bad:
        return "roblox"
    if rbx_bad == plain_bad and spans:
        # Tie (often 0/0): the main proto opens with PREPVARARGS in compiler output.
        off, count = spans[-1]
        if count and data[off] == (OP_PREPVARARGS * ROBLOX_ENCODE) & 0xFF:
            return "roblox"
    return "plain"


def decode_opcodes(data: bytes, encoding: str = "auto") -> tuple[bytes, str]:
    """Return (bytecode with plain opcodes, encoding that was found)."""
    spans = code_spans(data)
    if encoding == "auto":
        encoding = detect_encoding(data, spans)
    if encoding == "plain":
        return data, "plain"
    out = bytearray(data)
    for off, count in spans:
        i = 0
        while i < count:
            pos = off + i * 4
            op = (out[pos] * ROBLOX_DECODE) & 0xFF
            out[pos] = op
            i += 2 if op in AUX_OPS else 1
    return bytes(out), "roblox"


def encode_opcodes(data: bytes) -> bytes:
    """Plain -> Roblox client encoding (used by the self-test)."""
    out = bytearray(data)
    for off, count in code_spans(data):
        i = 0
        while i < count:
            pos = off + i * 4
            op = out[pos]
            out[pos] = (op * ROBLOX_ENCODE) & 0xFF
            i += 2 if op in AUX_OPS else 1
    return bytes(out)


def to_plain(raw: bytes, encoding: str = "auto") -> tuple[bytes, str, str]:
    """Container + opcodes -> plain bytecode. Returns (bytes, container, encoding)."""
    data, container = normalize(raw)
    data, enc = decode_opcodes(data, encoding)
    return data, container, enc
