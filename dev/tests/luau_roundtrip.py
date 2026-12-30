"""luau_roundtrip.py: score decompiled Luau by recompiling it and comparing bytecode.

Run: python -I -B dev/tests/luau_roundtrip.py
Fixtures: dev/tests/fixtures/roundtrip (rebuild with make_fixtures.py there).
Most tests use the committed .bin files and need no compiler. The tests that
compile need luau-compile on PATH or in LUAU_COMPILE and are skipped otherwise.
"""
import contextlib
import importlib.util
import io
import json
import hashlib
import shutil
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "roundtrip"
NAMES_FIX = ROOT / "tests" / "fixtures" / "bytecode-names"
sys.path.insert(0, str(ROOT / "scripts"))

spec = importlib.util.spec_from_file_location("luau_roundtrip", ROOT / "scripts" / "luau_roundtrip.py")
rt = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = rt
spec.loader.exec_module(rt)

try:
    COMPILER = rt.find_compiler()
except rt.CompilerMissing:
    COMPILER = None


# Small mutation set for the scorer itself: (what changed, original, other source, same behaviour?).
# A wrong source scoring exact is a false acceptance; a same-behaviour source below exact is a false alarm.
MUTATIONS = [
    ("immediate alias after branch", "return function(x,z) local a=x local function w(t) a=t end if z then w(z) end local r=a return r+1 end",
     "return function(x,z) local a=x local function w(t) a=t end if z then w(z) end return a+1 end", True),
    ("snapshot before void call", "return function(x,z) local a=x local function w(t) a=t end local r=a w(z) return r end",
     "return function(x,z) local a=x local function w(t) a=t end w(z) local r=a return r end", False),
    ("snapshot before parent move", "return function(x,z) local a=x local function w(t) a=t end local r=a a=z return r end",
     "return function(x,z) local a=x local function w(t) a=t end a=z local r=a return r end", False),
    ("read after captured write", "return function(x,z) local a,b=x,x local function w(t) a=t end local function v(t) b=t end w(z) return a,v end",
     "return function(x,z) local a,b=x,x local function w(t) a=t end local function v(t) b=t end w(z) return b,v end", False),
    ("conditional copy vs unconditional source", "local function f(a,b,c) if a then b=c end return b end return f",
     "local function f(a,b,c) if a then b=c end return c end return f", False),
    ("conditional copy after register comparison", "local function f(a,b,c) if a<b then b=c end return b end return f",
     "local function f(a,b,c) if a<b then b=c end return c end return f", False),
    ("conditional copy after nil comparison", "local function f(a,b,c) if a==nil then b=c end return b end return f",
     "local function f(a,b,c) if a==nil then b=c end return c end return f", False),
    ("conditional copy renamed", "local function f(a,b,c) if a then b=c end return b end return f",
     "local function f(x,y,z) if x then y=z end return y end return f", True),
    ("return a -> b", "local function f(a, b) return a end\nreturn f\n", "local function f(a, b) return b end\nreturn f\n", False),
    ("a - b -> b - a", "local function f(a, b) return a - b end\nreturn f\n", "local function f(a, b) return b - a end\nreturn f\n", False),
    ("a / b -> b / a", "local function f(a, b) return a / b end\nreturn f\n", "local function f(a, b) return b / a end\nreturn f\n", False),
    ("a < b -> a <= b", "local function f(a, b) if a < b then return 1 end return 2 end\nreturn f\n",
     "local function f(a, b) if a <= b then return 1 end return 2 end\nreturn f\n", False),
    ("return a, b -> b, a", "local function f(a, b) return a, b end\nreturn f\n", "local function f(a, b) return b, a end\nreturn f\n", False),
    ("and -> or", "local function f(a, b) return a and b end\nreturn f\n", "local function f(a, b) return a or b end\nreturn f\n", False),
    ("t.Value = a -> b", "local function f(t, a, b) t.Value = a end\nreturn f\n", "local function f(t, a, b) t.Value = b end\nreturn f\n", False),
    ("g(a, b) -> g(b, a)", "local function f(a, b) return g(a, b) end\nreturn f\n", "local function f(a, b) return g(b, a) end\nreturn f\n", False),
    ("first vs second call result", "return function(f) local x=f() return x end",
     "return function(f) local x,y=f() return y end", False),
    ("second vs third vararg", "return function(...) local x,y=... return y end",
     "return function(...) local x,y,z=... return z end", False),
    ("unused trailing result", "return function(f) local x=f() return x end",
     "return function(f) local x,y=f() return x end", True),
    ("{a} -> {b}", "local function f(a, b) return {a} end\nreturn f\n", "local function f(a, b) return {b} end\nreturn f\n", False),
    ("{a, b} -> {b, a}", "local function f(a, b) return {a, b} end\nreturn f\n", "local function f(a, b) return {b, a} end\nreturn f\n", False),
    ("{a, g()} -> {b, g()}", "local function f(a, b) return {a, g()} end\nreturn f\n",
     "local function f(a, b) return {b, g()} end\nreturn f\n", False),
    ("{g()} -> {(g())}", "local function f() return {g()} end\nreturn f\n", "local function f() return {(g())} end\nreturn f\n", False),
    ("upvalue a -> b", "local function f(a, b) return function() return a end end\nreturn f\n",
     "local function f(a, b) return function() return b end end\nreturn f\n", False),
    ("upvalues a, b -> b, a", "local function f(a, b) return function() return a, b end end\nreturn f\n",
     "local function f(a, b) return function() return b, a end end\nreturn f\n", False),
    ("set upvalue a -> b", "local function f(a, b) return function(v) a = v end, function() return a, b end end\nreturn f\n",
     "local function f(a, b) return function(v) b = v end, function() return a, b end end\nreturn f\n", False),
    ("second call escapes condition", "return function(a,b,c) if a then b() c() end end",
     "return function(a,b,c) if a then b() end c() end", False),
    ("call moved before repeat", "return function(a,b,c) repeat a() b() until c() end",
     "return function(a,b,c) a() repeat b() until c() end", False),
    ("repeat with alias", "return function(a,b,c) repeat a() b() until c() end",
     "return function(a,b,c) local g=a repeat g() b() until c() end", True),
    ("nested branch target", "return function(a,b,c) if a then if b then c() end b() end end",
     "return function(a,b,c) if a then if b then c() b() end end end", False),
    ("branch with alias", "return function(a,b,c) if a then b() c() end end",
     "return function(a,b,c) local g=c if a then b() g() end end", True),
    ("nested upvalue a -> b", "local function f(a, b) return function() return function() return a end end end\nreturn f\n",
     "local function f(a, b) return function() return function() return b end end end\nreturn f\n", False),
    ("{a, a, ...} -> {a, b, ...}", "local function f(a, b, ...) return {a, a, ...} end\nreturn f\n",
     "local function f(a, b, ...) return {a, b, ...} end\nreturn f\n", False),
    ("return a, g() -> b, g()", "local function f(a, b) return a, g() end\nreturn f\n",
     "local function f(a, b) return b, g() end\nreturn f\n", False),
    ("g(a, ...) -> g(b, ...)", "local function f(a, b, ...) return g(a, ...) end\nreturn f\n",
     "local function f(a, b, ...) return g(b, ...) end\nreturn f\n", False),
    ("rename with ...", "local function f(a, b, ...) return {a, b, ...}, g(a, ...) end\nreturn f\n",
     "local function f(x, y, ...) return {x, y, ...}, g(x, ...) end\nreturn f\n", True),
    ("upvalues a, b, a -> a, b, b", "local function f(a, b) return function() return a, b, a end end\nreturn f\n",
     "local function f(a, b) return function() return a, b, b end end\nreturn f\n", False),
    ("rename table values", "local function f(a, b) return {a, b} end\nreturn f\n", "local function f(x, y) return {x, y} end\nreturn f\n", True),
    ("numeric limit and step", "return function(a,b,c) local n=0 for i=a,b,c do n+=i end return n end",
     "return function(a,b,c) local n=0 for i=a,c,b do n+=i end return n end", False),
    ("numeric index vs initial value", "return function(a,b,c) local n=0 for i=a,b,c do n+=i end return n end",
     "return function(a,b,c) local n=0 for i=a,b,c do n+=a end return n end", False),
    ("iterator state and control", "return function(a,b,c) local n=0 for i in a,b,c do n+=i end return n end",
     "return function(a,b,c) local n=0 for i in a,c,b do n+=i end return n end", False),
    ("rename numeric loop", "return function(a,b,c) local n=0 for i=a,b,c do n+=i end return n end",
     "return function(x,y,z) local sum=0 for k=x,y,z do sum+=k end return sum end", True),
    ("parent capture write z", "return function(x,y,z) local a,b=x,y local function w(t) if t then a=t end return a end local function v(t) if t then b=t end return b end a=z return w,v end",
     "return function(x,y,z) local a,b=x,y local function w(t) if t then a=t end return a end local function v(t) if t then b=t end return b end b=z return w,v end", False),
    ("parent capture write 42", "return function(x,y,z) local a,b=x,y local function w(t) if t then a=t end return a end local function v(t) if t then b=t end return b end a=42 return w,v end",
     "return function(x,y,z) local a,b=x,y local function w(t) if t then a=t end return a end local function v(t) if t then b=t end return b end b=42 return w,v end", False),
    ("parent capture write z+1", "return function(x,y,z) local a,b=x,y local function w(t) if t then a=t end return a end local function v(t) if t then b=t end return b end a=z+1 return w,v end",
     "return function(x,y,z) local a,b=x,y local function w(t) if t then a=t end return a end local function v(t) if t then b=t end return b end b=z+1 return w,v end", False),
    ("shared mutable cell", "return function(x) local a,b=x,x local function w(z) a=z end local function v(z) b=z end return w,v,function() return a end end",
     "return function(x) local a,b=x,x local function w(z) a=z end local function v(z) b=z end return w,v,function() return b end end", False),
    ("rename mutable cells", "return function(x) local a,b=x,x local function w(z) a=z end local function v(z) b=z end return w,v,function() return a end end",
     "return function(x) local i,j=x,x local function w(z) i=z end local function v(z) j=z end return w,v,function() return i end end", True),
    ("rename upvalues", "local function f(a, b) return function() return a, b end end\nreturn f\n",
     "local function f(x, y) return function() return x, y end end\nreturn f\n", True),
    ("upvalue through an alias", "local function f(a) return function() return a end end\nreturn f\n",
     "local function f(a) local c = a return function() return c end end\nreturn f\n", True),
    ("rename parameters", "local function f(a, b) return a - b end\nreturn f\n", "local function f(x, y) return x - y end\nreturn f\n", True),
    ("extra local", "local function f(a, b) return a - b end\nreturn f\n", "local function f(a, b) local r = a - b return r end\nreturn f\n", True),
    ("local alias", "local function f(t) return t.Value end\nreturn f\n", "local function f(t) local o = t return o.Value end\nreturn f\n", True),
    ("rename locals", "local function f(t) local n = #t return n * 2, n end\nreturn f\n",
     "local function f(p1) local v1 = #p1 return v1 * 2, v1 end\nreturn f\n", True),
]  # fmt: skip


def false_acceptance(module, compiler):
    """Run MUTATIONS through ``module``'s scorer: wrong sources scored exact, same-behaviour ones not."""
    accepted, alarms = [], []
    for what, orig_src, other, same in MUTATIONS:
        binary, err = module.compile_source(compiler, orig_src.encode(), 1)
        assert err is None, (what, err)
        score = module.check_source(module.parse(binary, roblox_encoded=False), compiler, other.encode())["score"]
        if not same and score >= module.EXACT:
            accepted.append(what)
        if same and score < module.EXACT:
            alarms.append(f"{what} ({score})")
    wrong = sum(1 for m in MUTATIONS if not m[3])
    return {"falseAcceptance": f"{len(accepted)}/{wrong}", "accepted": accepted,
            "falseAlarm": f"{len(alarms)}/{len(MUTATIONS) - wrong}", "alarms": alarms}  # fmt: skip


def load(name, encoded=False):
    return rt.parse((FIX / name).read_bytes(), roblox_encoded=encoded)


def roblox_encode(data):
    """Apply the Roblox client opcode encoding (op * 227) to every instruction, not AUX words."""
    chunk = rt.parse(data, roblox_encoded=False)
    out = bytearray(data)
    for p in chunk.protos:  # each proto's code block is found by its bytes
        blob = struct.pack(f"<{len(p.code)}I", *p.code)
        at = out.find(blob)
        assert at >= 0
        i = 0
        while i < len(p.code):
            op = p.code[i] & 0xFF
            out[at + 4 * i] = (op * 227) & 0xFF
            i += 2 if op in rt.AUX_OPS else 1
    return bytes(out)


def function(result, name):
    return next(f for f in result["functions"] if f["name"] == name)


class BenchmarkCoverage(unittest.TestCase):
    def test_dropped_cases_are_visible(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        import roundtrip_bench as bench

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a", "b", "c"):
                (root / (name + ".luau")).touch()
            args = ["--bench-dir", tmp, "--bin", tmp, "--corpus", tmp, "--luau", "fake", "--luau-compile",
                    "fake", "--json", str(root / "report.json"), "--md", str(root / "report.md")]
            with patch.object(bench, "_load_bench") as loader, patch.object(bench.subprocess, "run") as compile_case:
                harness = loader.return_value
                harness.load_tools.return_value = ([SimpleNamespace(name="mock")], [])
                harness.run_script.side_effect = [None, (1, b""), (0, b"")]
                harness.run_tool.return_value = SimpleNamespace(produced=False, timed_out=True)
                compile_case.side_effect = [SimpleNamespace(returncode=0, stdout=data) for data in (b"", b"ok")]
                with patch.object(bench.rt, "score_folder", return_value={"scripts": [], "totals": {}}):
                    self.assertEqual(bench.main(args), 0)
                report = json.loads((root / "report.json").read_text())
                self.assertEqual(report["runs"], {"mock": {"timedOut": 1}})
                for name in ("mock", "ensemble"):
                    row = report["rows"][name]
                    self.assertEqual(row["cases"], 1)
                    for field in ("output", "behaves", "roundTripExact", "exactButMisbehaves"):
                        self.assertEqual(row[field], 0)
                self.assertEqual(report["coverage"], {"planned": 6, "included": 1, "notRun": 0, "referenceFailed": 4,
                                                      "compileFailed": 1, "duplicate": 0, "scored": 0, "unscored": 1,
                                                      "allCandidatesFailed": 0})
                self.assertIn("Scorer results: 0/1", (root / "report.md").read_text())
                self.assertIn("1/6", (root / "report.md").read_text())
                harness.run_script.side_effect = [None, (1, b""), (0, b"")]
                compile_case.side_effect = [bench.subprocess.TimeoutExpired("fake", 1),
                                            SimpleNamespace(returncode=0, stdout=b"ok")]
                with patch.object(bench.rt, "score_folder", return_value={"scripts": [], "totals": {}}):
                    with contextlib.redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(bench.main(args), 0)
                self.assertIn("compile timeout: ", err.getvalue())
                self.assertEqual(compile_case.call_args.kwargs["timeout"], bench.rt.COMPILE_TIMEOUT_S)
                self.assertEqual(json.loads((root / "report.json").read_text())["coverage"], report["coverage"])
                harness.run_script.side_effect = [(0, b"")] * 3
                compile_case.side_effect = [SimpleNamespace(returncode=0, stdout=b"ok")] * 6
                mixed = {"scripts": [{"bytecode": f"{root.name}__O1__a.bin", "candidates": []}],
                         "totals": {"unreadableBytecode": 2, "noCandidate": 3}}
                with patch.object(bench.rt, "score_folder", return_value=mixed):
                    self.assertEqual(bench.main(args), 0)
                counts = json.loads((root / "report.json").read_text())["coverage"]
                self.assertEqual((counts["included"], counts["scored"], counts["unscored"]), (6, 1, 5))
                self.assertIn("Unreadable bytecode: 2, no candidate: 3", (root / "report.md").read_text())
                harness.run_script.side_effect = [None] * 3
                self.assertEqual(bench.main(args), 2)
                empty = json.loads((root / "report.json").read_text())
                self.assertEqual(empty["runs"], {})
                self.assertEqual(empty["coverage"]["included"], 0)
                self.assertEqual(empty["coverage"]["unscored"], 0)
                self.assertEqual(empty["rows"], {})


class Parse(unittest.TestCase):
    def test_upvalue_slots_become_what_the_parent_captured(self):
        def proto(index, flow, children=()):
            p = rt.Proto(index, 0, 0, False, [], [], list(children), 1, None)
            p.flow = list(flow)
            return p

        def resolve(caps):
            protos = [proto(0, ["uv@u0", "ret@0"]), proto(1, ["uv@u0", "suv@0.u1"]), proto(2, ["closure"], [1, 0])]
            rt._resolve_upvalues(protos, caps)
            return [p.flow for p in protos]

        got = resolve({1: (2, ["val:p0", "ref:3"]), 0: (1, ["up:u1"])})
        self.assertEqual(got[1], ["uv@{val:p0}", "suv@0.{ref:3}"])
        self.assertEqual(got[0][0], "uv@{up:ref:3}")  # slot 0 of the inner function is the parent's slot 1
        other = resolve({1: (2, ["val:p1", "ref:3"]), 0: (1, ["up:u1"])})
        self.assertNotEqual(got[1], other[1], "same slot, different capture: not the same value")
        self.assertEqual(resolve({})[1][0], "uv@{?}")

    def test_values_up_to_the_stack_top_keep_the_fixed_ones_before_them(self):
        def ins(name, a=0, b=0, c=0):
            return rt.OP[name] | a << 8 | b << 16 | c << 24

        def proto(code):
            p = rt.Proto(0, 2, 0, True, code, [], [], 1, None)
            p.tokens, p.flow = rt._tokens(p, 1, [p])
            return p

        def table(second, varargs=True):
            # {a, <second>, ...}: NEWTABLE R2; MOVE R3 R0; MOVE R4 R<second>; GETVARARGS R5 B=0;
            # SETLIST R2 R3 C=0 AUX=1; RETURN R2 1
            code = [ins("NEWTABLE", 2), 0, ins("MOVE", 3, 0), ins("MOVE", 4, second)]
            code += [ins("GETVARARGS", 5, 0)] if varargs else []
            return proto(code + [ins("SETLIST", 2, 3, 0), 1, ins("RETURN", 2, 2)])

        same, other = table(0), table(1)
        self.assertEqual(same.unproven, [])
        self.assertLess(rt.score_pair(same, other)[0], rt.CLOSE, "{a, a, ...} is not {a, b, ...}")
        self.assertEqual(rt.score_pair(same, table(0))[0], rt.EXACT)
        blind = table(0, varargs=False)  # SETLIST C=0 with nothing that set the stack top
        self.assertTrue(blind.unproven)
        score, detail = rt.score_pair(blind, table(0, varargs=False))
        self.assertLess(score, rt.EXACT)
        self.assertEqual(detail["evidence"], "insufficient")

    def test_unknown_capture_is_not_exact(self):
        for captures in ({}, {0: (1, ["up:u0"])}, {0: (1, ["ref:?"])}):
            p = rt.Proto(0, 0, 1, False, [], [], [], 1, None)
            p.tokens, p.flow = ["uv"], ["uv@u0"]
            rt._resolve_upvalues([p], captures)
            score, detail = rt.score_pair(p, p)
            self.assertLess(score, rt.EXACT)
            self.assertEqual(detail["evidence"], "insufficient")

    def test_flow_keeps_operand_origins_but_not_registers(self):
        plain, renamed = load("sample.bin"), load("sample-renamed.bin")
        self.assertEqual([p.flow for p in plain.protos], [p.flow for p in renamed.protos])
        damage = plain.protos[0]
        self.assertEqual(len(damage.flow), len(damage.tokens))
        self.assertIn("gk:Health@p0", damage.flow)  # hum.Health reads parameter 0
        self.assertEqual(damage.flow[-1], "ret@0")  # returns the value just read

    def test_tokens_keep_names_and_constants_not_registers(self):
        c = load("sample.bin")
        self.assertEqual(c.version, 14)
        self.assertEqual(c.decode_key, 1)
        main = c.protos[c.main].tokens
        for tok in ("imp:game", "nc:GetService", "k:Players", "gk:PlayerAdded", "nc:Connect", "ret"):
            self.assertIn(tok, main)
        damage = next(p for p in c.protos if p.name == "damage")
        self.assertEqual(damage.num_params, 2)
        self.assertIn("gk:Health", damage.tokens)
        self.assertIn("sk:Health", damage.tokens)
        self.assertFalse(any(t.startswith("move") for p in c.protos for t in p.tokens))

    def test_adjacent_vector_components_do_not_score_exact(self):
        def proto(tag, fmt, value):
            raw = bytes([tag]) + struct.pack(fmt, 0, value, 0, 0)
            consts = rt._read_constants(rt.Reader(raw), 1, [])
            token = rt._const_token(consts[0])
            return rt.Proto(0, 0, 0, False, [], consts, [], 1, None, tokens=[token, "ret"])

        for tag, fmt, step in ((rt.K_VECTOR, "<4f", 2**-23), (rt.K_VECTORD, "<4d", 2**-52)):
            with self.subTest(fmt=fmt):
                orig = proto(tag, fmt, 1.0)
                self.assertEqual(rt.score_pair(orig, proto(tag, fmt, 1.0))[0], rt.EXACT)
                self.assertLess(rt.score_pair(orig, proto(tag, fmt, 1.0 + step))[0], rt.EXACT)

    def test_roblox_encoded_opcodes_are_detected(self):
        raw = (FIX / "sample.bin").read_bytes()
        enc = roblox_encode(raw)
        self.assertNotEqual(raw, enc)
        plain, decoded = rt.parse(raw), rt.parse(enc)
        self.assertEqual(decoded.decode_key, 203)
        self.assertEqual([p.tokens for p in plain.protos], [p.tokens for p in decoded.protos])
        self.assertEqual(rt.compare(plain, decoded)["score"], 1.0)

    def test_truncated_aux_is_not_an_explicit_zero(self):
        # v3, no strings, one proto, no params. The header still declares
        # the right word count, so only the instruction decoder sees the gap.
        def chunk(words):
            header = bytes([3, 0, 1, 1, 0, 0, 0, len(words)])
            return header + struct.pack(f"<{len(words)}I", *words) + bytes(7)

        op = rt.OP["NEWTABLE"]
        valid = rt.parse(chunk([op, 0, rt.OP["RETURN"]]), roblox_encoded=False)
        self.assertEqual(valid.protos[0].tokens, ["newtable", "ret"])
        for opcode in sorted(rt.AUX_OPS):
            with self.subTest(opcode=opcode), self.assertRaisesRegex(rt.DecodeError, "missing AUX"):
                rt.parse(chunk([opcode]), roblox_encoded=False)

    def test_containers_from_the_names_audit_fixtures(self):
        plain = rt.parse((NAMES_FIX / "sample-g2.bin").read_bytes())
        have_zstd = bool(sys.modules["bytecode_names_audit"]._zstd_backend())
        for name in ("sample-g2.rsb1.bin", "sample-g2.rsb1-scrambled.bin", "sample-g1.bin", "sample-g2-types.bin"):
            with self.subTest(name):
                if "rsb1" in name and not have_zstd:
                    self.skipTest("no zstd backend (Python 3.14+, zstandard, or libzstd)")
                other = rt.parse((NAMES_FIX / name).read_bytes())
                self.assertEqual(rt.compare(plain, other)["score"], 1.0)

    def test_binary_strings_do_not_collapse_to_replacement_characters(self):
        def proto(raw):
            consts = rt._read_constants(rt.Reader(bytes([rt.K_STRING, 1])), 1, [raw])
            return rt.Proto(0, 0, 0, False, [], consts, [], 1, None, tokens=[rt._const_token(consts[0]), "ret"])

        orig = proto(b"\xff")
        self.assertEqual(rt.score_pair(orig, proto(b"\xff"))[0], rt.EXACT)
        for other in (b"\xfe", "\ufffd".encode(), b"\\xff", orig.consts[0][1].encode()):
            self.assertLess(rt.score_pair(orig, proto(other))[0], rt.EXACT)
        self.assertEqual(proto("t\u00ean".encode()).tokens[0], "k:t\u00ean")
        json.dumps(orig.tokens, ensure_ascii=False).encode("utf-8")

    def test_garbage_is_a_decode_error(self):
        with self.assertRaises(rt.DecodeError):
            rt.parse(b"\x06\x03garbage")


class Compare(unittest.TestCase):
    def setUp(self):
        self.orig = load("sample.bin")

    def test_same_behaviour_with_other_names_and_opt_level_is_exact(self):
        for name in ("sample-renamed.bin", "sample.bin"):
            with self.subTest(name):
                res = rt.compare(self.orig, load(name))
                self.assertEqual(res["score"], 1.0)
                self.assertEqual(res["counts"]["exact"], len(self.orig.protos))

    def test_large_near_matches_never_round_to_exact(self):
        def chunk(tokens, children=None):
            main = rt.Proto(0, 0, 0, False, [], [], [], 1, None, tokens=tokens)
            if children is None:
                return rt.Chunk(6, 3, [main], 0)
            main.children = [1]
            child = rt.Proto(1, 0, 0, False, [], [], [], 2, None, tokens=children)
            return rt.Chunk(6, 3, [main, child], 0)

        prefix = ["nil"] * max(30000, rt.BIG_SEQUENCE + 1)
        orig = chunk(prefix + ["not", "minus", "ret"])
        self.assertEqual(rt.compare(orig, orig)["score"], rt.EXACT)
        for tail in (["minus", "not", "ret"], ["not", "not", "ret"]):
            result = rt.compare(orig, chunk(prefix + tail))
            self.assertLess(result["functions"][0]["score"], rt.EXACT)
            self.assertLess(result["score"], rt.EXACT)
        result = rt.compare(chunk(prefix, ["not"]), chunk(prefix, ["minus"]))
        self.assertEqual(result["functions"][0]["score"], rt.EXACT)
        self.assertLess(result["score"], rt.EXACT)

    def test_inverted_condition_is_caught_in_the_right_function(self):
        res = rt.compare(self.orig, load("sample-inverted.bin"))
        self.assertLess(res["score"], 1.0)
        self.assertLess(function(res, "loop")["score"], 1.0)
        self.assertEqual(function(res, "damage")["score"], 1.0)

    def test_swapped_comparison_is_caught(self):
        res = rt.compare(self.orig, load("sample-swapped.bin"))
        self.assertLess(function(res, "damage")["score"], 1.0)
        self.assertEqual(function(res, "loop")["score"], 1.0)

    def test_missing_function_scores_zero(self):
        cand = load("sample.bin")
        main = cand.protos[cand.main]
        main.children = main.children[:-1]  # drop the PlayerAdded callback
        res = rt.compare(self.orig, cand)
        self.assertEqual(res["counts"]["far"], 1)
        self.assertLess(res["score"], 1.0)

    def test_buckets(self):
        self.assertEqual([rt.bucket(s) for s in (1.0, 0.95, 0.7, 0.1)], ["exact", "close", "differs", "far"])


class DifferenceKindIndexing(unittest.TestCase):
    def test_example_is_read_from_the_list_the_matcher_diffed(self):
        # flow and tokens normally have equal length, but the matcher's indices belong to flow.
        def proto(flow):
            return rt.Proto(0, 0, 0, False, [], [], [], 1, None, tokens=["k", "ret"], flow=flow)

        kind, example = rt.difference_kind(proto(["k", "nop", "ret@1"]), proto(["k", "nop", "ret@2"]))
        self.assertEqual(kind, "replace ret -> ret")
        self.assertEqual(example, "ret@1 -> ret@2")


class ExportFolder(unittest.TestCase):
    """score_export and write_best with compile_source stubbed by fixtures."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="roundtrip-test-"))
        self.export = self.tmp / "export"
        (self.export / "sources").mkdir(parents=True)
        (self.export / "bytecode").mkdir()
        (self.export / "bytecode" / "abc.bin").write_bytes((FIX / "sample.bin").read_bytes())
        (self.export / "sources" / "abc.luau").write_bytes((FIX / "sample-inverted.luau").read_bytes())
        rec = {
            "name": "Module",
            "robloxPath": "ReplicatedStorage.Module",
            "sourceFile": "sources/abc.luau",
            "bytecodeFile": "bytecode/abc.bin",
            "bytecodeRobloxEncoded": False,
            "decompiler": "potassium",
            "status": "decompiled",
        }
        lines = [json.dumps(rec), json.dumps({**rec, "robloxPath": "Workspace.NoBytecode", "bytecodeFile": None})]
        (self.export / "manifest.partial.jsonl").write_text("\n".join(lines) + "\n", "utf-8")
        (self.export / "manifest.json").write_text('{"format": "potassium-native-export"}', "utf-8")
        self.alt = self.tmp / "tovek"
        self.alt.mkdir()
        (self.alt / "abc.luau").write_bytes((FIX / "sample-renamed.luau").read_bytes())
        by_source = {(FIX / f"{n}.luau").read_bytes(): (FIX / f"{n}.bin").read_bytes()
                     for n in ("sample", "sample-renamed", "sample-inverted", "sample-swapped")}  # fmt: skip
        self._real = rt.compile_source
        rt.compile_source = lambda compiler, source, level, debug=1: (by_source.get(source), None if source in by_source else "compile-error: stub")

    def tearDown(self):
        rt.compile_source = self._real
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_regress_pairs_only_identical_inputs_and_keeps_failures(self):
        bc = self.export / "bytecode"
        for name in ("lost", "changed", "failed", "private_case"):
            (bc / f"{name}.bin").write_bytes((FIX / "sample.bin").read_bytes())
            (self.alt / f"{name}.luau").write_bytes((FIX / "sample.luau").read_bytes())
        def run():
            return rt.score_folder(bc, Path("stub"), [("alt", self.alt)])
        before = run()
        (self.alt / "lost.luau").unlink()
        (self.alt / "failed.luau").write_bytes(b"broken")
        (bc / "changed.bin").write_bytes((FIX / "sample-inverted.bin").read_bytes())
        (self.alt / "private_case.luau").write_bytes((FIX / "sample-inverted.luau").read_bytes())
        after = run()
        result = rt.regression_report(before, after)
        self.assertEqual(result["counts"], {"changedInput": 1, "lost": 2, "regressed": 1, "unchanged": 1})
        self.assertEqual(result["paired"], 2)
        self.assertEqual(result["exactLost"], 3)
        self.assertNotIn("private_case", json.dumps(result))
        self.assertEqual(rt.regression_report(after, before)["counts"]["recovered"], 2)
        files = [self.tmp / f"{i}.json" for i in range(2)]
        for path, report in zip(files, (before, after)):
            path.write_text(json.dumps(report), "utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(rt.main(["regress", *map(str, files)]), 1)
        self.assertEqual(json.loads(buf.getvalue()), result)

    def test_regress_accounts_for_functions_when_script_loses_all_output(self):
        identity = {"id": "a" * 64, "input": "b" * 64}
        before = {"cases": [dict(identity, status="scored", score=0.7, functionScores=[1, None, 0.0, 0.8])]}
        for status in ("noCandidate", "noWinner", "unreadableBytecode"):
            after = {"cases": [dict(identity, status=status)]}
            lost = rt.regression_report(before, after)
            self.assertEqual(lost["paired"], 0)
            self.assertEqual(lost["counts"], {"lost": 1})
            fn = lost["functions"]
            self.assertEqual((fn["compared"], fn["missingBoth"]), (3, 0))
            self.assertEqual((fn["regressed"], fn["newlyMissing"], fn["exactLost"]), (3, 3, 1))
            self.assertEqual([ex["index"] for ex in fn["examples"]], [0, 2, 3])
            self.assertTrue(all(ex["afterScore"] is None for ex in fn["examples"]))
            self.assertEqual(rt.regression_report(after, before)["functions"]["recovered"], 3)
            after["cases"][0]["input"] = "c" * 64
            self.assertEqual(rt.regression_report(before, after)["functions"]["regressed"], 0)

    def test_regress_cli_checks_coverage_and_hidden_regressions(self):
        def case(i, score):
            return {"id": f"{i:064x}", "input": "a" * 64, "status": "scored", "score": score, "functionScores": [score]}
        before = [case(1, 1), case(2, 0)]
        after = [case(2, 1), case(1, 0.9)]
        old, new = self.tmp / "old.json", self.tmp / "new.json"
        old.write_text(json.dumps({"cases": before}), "utf-8")
        for rows, expected in ((after, 1), (before[::-1], 0), (before[:1], 2),
                               ([*before, case(3, 1)], 0), ([*before, case(1, 1)], 2),
                               ([case(1, float("nan"))], 2)):
            new.write_text(json.dumps({"cases": rows}), "utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(rt.main(["regress", str(old), str(new)]), expected)
            if expected == 1:
                diff = json.loads(stdout.getvalue())
                self.assertGreater(diff["pairedMeanDelta"], 0)
                self.assertEqual(diff["exactLost"], 1)

    def test_regress_cli_rejects_ambiguous_or_excessively_nested_reports(self):
        row = {"id": "1" * 64, "input": "2" * 64, "status": "scored", "score": 1, "functionScores": [1]}
        valid = json.dumps({"cases": [row]})
        old, new = self.tmp / "old.json", self.tmp / "new.json"
        old.write_text(valid, "utf-8")
        for bad in (valid.replace('"functionScores":', '"functionScores": [0], "functionScores":'),
                    '{"cases": [],' + valid[1:], "[" * 5000 + "]" * 5000):
            new.write_text(bad, "utf-8")
            with self.subTest(size=len(bad)), contextlib.redirect_stdout(io.StringIO()) as stdout, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(rt.main(["regress", str(old), str(new)]), 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertNotIn(row["input"], stderr.getvalue())

    def test_regress_missing_prototypes_and_example_budget(self):
        def report(scores):
            return {"cases": [{"id": "1" * 64, "input": "2" * 64, "status": "scored",
                               "score": 0.5, "functionScores": scores}]}
        before = report([None, None, 0.0] + [1.0] * 42)
        after = report([None, 0.0, None] + [0.5] * 42)
        fn = rt.regression_report(before, after)["functions"]
        self.assertEqual((fn["newlyMissing"], fn["recovered"], fn["missingBoth"]), (1, 1, 1))
        self.assertEqual((fn["regressed"], fn["exactLost"], len(fn["examples"])), (43, 42, 40))
        for scores in ([0], [], None, [True] * 45, [float("nan")] * 45):
            with self.assertRaises(ValueError):
                rt.regression_report(before, report(scores))

    def test_regress_rejects_legacy_or_empty_reports(self):
        for bad in ({}, {"cases": []}, {"cases": [{"id": "invalid"}]}):
            with self.assertRaises(ValueError):
                rt.regression_report(bad, bad)

    def test_alt_wins_and_best_folder_points_to_it(self):
        before = sorted((p.relative_to(self.export), p.read_bytes()) for p in self.export.rglob("*") if p.is_file())
        report, _ = rt.score_export(self.export, Path("stub"), [("tovek", self.alt)])
        self.assertEqual(report["totals"]["scored"], 1)
        self.assertEqual(report["totals"]["noBytecode"], 1)
        self.assertEqual(report["totals"]["altBeatsPrimary"], 1)
        script = report["scripts"][0]
        self.assertEqual(script["best"], "tovek")
        self.assertEqual(script["bestScore"], 1.0)
        out = self.tmp / "best"
        self.assertEqual(rt.write_best(self.export, report, [("tovek", self.alt)], out), 1)
        recs = [json.loads(line) for line in (out / "manifest.partial.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual(recs[0]["decompiler"], "tovek")
        self.assertEqual((out / recs[0]["sourceFile"]).read_bytes(), (FIX / "sample-renamed.luau").read_bytes())
        self.assertTrue((out / "bytecode" / "abc.bin").is_file())
        after = sorted((p.relative_to(self.export), p.read_bytes()) for p in self.export.rglob("*") if p.is_file())
        self.assertEqual(before, after, "the input export must not change")

    def test_best_preserves_same_path_and_unscored_records(self):
        path = self.export / "manifest.partial.jsonl"
        rec = json.loads(path.read_text("utf-8").splitlines()[0])
        records = [{**rec, "index": 1}, {**rec, "index": 2, "bytecodeFile": None},
                   {**rec, "index": 3, "robloxPath": None, "pathSegments": ["Folder", "A"]},
                   {**rec, "index": 4, "robloxPath": None, "pathSegments": ["Folder", "B"], "bytecodeFile": None}]
        path.write_text("".join(json.dumps(r) + "\n" for r in records), "utf-8")
        alts = [("tovek", self.alt)]
        report, merged = rt.score_export(self.export, Path("stub"), alts)
        self.assertEqual(report["totals"]["scored"], 2)
        out = self.tmp / "best"
        self.assertEqual(rt.write_best(self.export, report, alts, out, merged), 2)
        rows = rt._read_manifest(out)
        self.assertEqual([r["decompiler"] for r in rows], ["tovek", "potassium"] * 2)
        self.assertEqual(rows[1::2], records[1::2])

    def test_shared_bytecode_stem_keeps_separate_merged_bodies(self):
        path = self.export / "manifest.partial.jsonl"
        rec = json.loads(path.read_text("utf-8").splitlines()[0])
        path.write_text("".join(json.dumps({**rec, "index": n}) + "\n" for n in (1, 2)), "utf-8")
        report, _ = rt.score_export(self.export, Path("stub"), [])
        for entry in report["scripts"]:
            entry["merged"] = {"base": "primary", "swapped": {"alt": 1}}
        out = self.tmp / "best"
        merged = {0: b"return 1", 1: b"return 2"}
        for entry in report["scripts"]:
            entry["scoredContent"]["merged"] = hashlib.sha256(merged[entry["manifestIndex"]]).hexdigest()
        self.assertEqual(rt.write_best(self.export, report, [], out, merged), 2)
        rows = rt._read_manifest(out)
        self.assertEqual([(out / r["sourceFile"]).read_bytes() for r in rows], list(merged.values()))
        path.write_text(json.dumps(rec) + "\n", "utf-8")
        with self.assertRaisesRegex(ValueError, "Manifest changed"):
            rt.write_best(self.export, report, [], self.tmp / "stale", merged)
        self.assertFalse((self.tmp / "stale").exists())

    def test_write_best_rejects_content_drift_before_creating_output(self):
        alts = [("tovek", self.alt)]
        report, merged = rt.score_export(self.export, Path("stub"), alts)
        for i, path in enumerate((self.export / "bytecode/abc.bin", self.export / "sources/abc.luau",
                                  self.alt / "abc.luau")):
            original = path.read_bytes()
            path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
            out = self.tmp / f"changed-{i}"
            with self.subTest(i=i), self.assertRaisesRegex(ValueError, "content changed"):
                rt.write_best(self.export, report, alts, out, merged)
            path.write_bytes(original)
        self.assertFalse(any(self.tmp.glob("changed-*")))
        with self.assertRaisesRegex(ValueError, "content changed"):
            rt.write_best(self.export, report, alts, self.tmp / "injected", {0: b"return 3"})
        self.assertEqual(rt.write_best(self.export, report, alts, self.tmp / "clean", merged), 1)

    def test_write_best_rejects_changes_during_copy(self):
        from unittest.mock import patch
        alts = [("tovek", self.alt)]
        report, merged = rt.score_export(self.export, Path("stub"), alts)
        copy = shutil.copy2
        for i, target in enumerate((self.export / "bytecode/abc.bin", self.export / "sources/abc.luau",
                                    self.alt / "abc.luau")):
            original = target.read_bytes()
            out = self.tmp / f"race-{i}"
            if i == 1:
                out.mkdir()
            def change_after_preflight(src, dst):
                if Path(src).name == "manifest.json":
                    target.write_bytes(b"changed")
                return copy(src, dst)
            with self.subTest(i=i), patch.object(rt.shutil, "copy2", change_after_preflight):
                with self.assertRaisesRegex(ValueError, "content changed"):
                    rt.write_best(self.export, report, alts, out, merged)
                self.assertFalse(out.exists() and any(out.iterdir()))
            target.write_bytes(original)
        self.assertFalse(list(self.tmp.glob(".roundtrip-stage-*")))
        self.assertEqual(rt.write_best(self.export, report, alts, out, merged), 1)

    def test_write_best_rejects_identity_drift_and_duplicate_positions(self):
        path = self.export / "manifest.partial.jsonl"
        rec = {**rt._read_manifest(self.export)[0], "liveId": 7, "rev": 2, "index": 1, "pathSegments": ["A"]}
        path.write_text(json.dumps(rec), "utf-8")
        report, _ = rt.score_export(self.export, Path("stub"), [])
        out = self.tmp / "stale"
        for field, value in (("rev", 3), ("liveId", 8), ("index", 2), ("pathSegments", ["B"])):
            path.write_text(json.dumps({**rec, field: value}), "utf-8")
            with self.subTest(field=field), self.assertRaises(ValueError):
                rt.write_best(self.export, report, [], out)
        path.write_text(json.dumps(rec), "utf-8")
        for pos in (0, False, None, "0"):
            extra = {**report["scripts"][0], "manifestIndex": pos}
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                rt.write_best(self.export, {"scripts": [*report["scripts"], extra]}, [], out)
        self.assertFalse(out.exists())

    def test_bad_identity_fields_do_not_replace_valid_siblings(self):
        path = self.export / "manifest.partial.jsonl"
        rows = [{"liveId": 1, "rev": 3}, {"liveId": True}, {"liveId": 1, "rev": "4"},
                {"liveId": []}, {"index": {}}, {"pathSegments": [{"name": "A"}]},
                {"robloxPath": []}, {"index": 1}, {"index": True}]
        path.write_text("\n".join(map(json.dumps, rows)), "utf-8")
        self.assertEqual(rt._read_manifest(self.export), rows)

    def test_indexed_merge_reserves_existing_unscored_source(self):
        path = self.export / "manifest.partial.jsonl"
        rec, other = rt._read_manifest(self.export)
        other["sourceFile"] = "sources/roundtrip-merged/0-abc.luau"
        reserved = self.export / other["sourceFile"]
        reserved.parent.mkdir()
        reserved.write_bytes(b"return 42")
        path.write_text("\n".join(map(json.dumps, [rec, other])), "utf-8")
        report, _ = rt.score_export(self.export, Path("stub"), [])
        report["scripts"][0]["merged"] = {"base": "primary", "swapped": {"alt": 1}}
        out = self.tmp / "best"
        report["scripts"][0]["scoredContent"]["merged"] = hashlib.sha256(b"return 2").hexdigest()
        self.assertEqual(rt.write_best(self.export, report, [], out, {0: b"return 2"}), 1)
        first, second = rt._read_manifest(out)
        self.assertEqual((out / first["sourceFile"]).read_bytes(), b"return 2")
        self.assertEqual((out / second["sourceFile"]).read_bytes(), b"return 42")

    def test_manifest_live_revisions_and_legacy_resume(self):
        path = self.export / "manifest.partial.jsonl"
        rec = json.loads(path.read_text("utf-8").splitlines()[0])
        latest = {**rec, "liveId": 1, "rev": 2}
        other = {**rec, "liveId": 2, "rev": 1}
        records = [latest, other, {**latest, "rev": 1, "robloxPath": "Old"}, rec, {**rec, "status": "failed"}]
        path.write_text("null\n[]\n" + "".join(json.dumps(r) + "\n" for r in records), "utf-8")
        self.assertEqual(rt._read_manifest(self.export), [latest, other, records[-1]])

    def test_failed_alternative_never_promoted(self):
        path = self.export / "manifest.partial.jsonl"
        rec = json.loads(path.read_text("utf-8").splitlines()[0])
        rec.update(sourceFile=None, status="failed")
        path.write_text(json.dumps(rec) + "\n", "utf-8")
        (self.alt / "abc.luau").write_bytes(b"invalid")
        alts = [("tovek", self.alt)]
        report, _ = rt.score_export(self.export, Path("stub"), alts)
        out = self.tmp / "best"
        self.assertEqual(rt.write_best(self.export, report, alts, out), 0)
        self.assertEqual(rt._read_manifest(out), [rec])

    def test_compile_error_scores_zero(self):
        (self.export / "sources" / "abc.luau").write_text("local x = ", "utf-8")
        report, _ = rt.score_export(self.export, Path("stub"), [])
        cand = report["scripts"][0]["candidates"][0]
        self.assertEqual(cand["score"], 0.0)
        self.assertTrue(cand["error"].startswith("compile-error"))

    def test_unsafe_paths_are_ignored(self):
        recs = [json.loads(x) for x in (self.export / "manifest.partial.jsonl").read_text("utf-8").splitlines()]
        recs[0]["bytecodeFile"] = "../outside.bin"
        (self.export / "manifest.partial.jsonl").write_text("\n".join(map(json.dumps, recs)), "utf-8")
        report, _ = rt.score_export(self.export, Path("stub"), [])
        self.assertEqual(report["totals"].get("scored", 0), 0)

    def test_cli_prints_counts_only(self):
        buf = io.StringIO()
        real_find = rt.find_compiler
        rt.find_compiler = lambda explicit=None: Path("stub")
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                code = rt.main(["export", str(self.export), "--alt", f"tovek={self.alt}"])
        finally:
            rt.find_compiler = real_find
        self.assertEqual(code, 0)
        text = buf.getvalue()
        self.assertIn("scored: 1", text)
        self.assertNotIn("ReplicatedStorage", text)
        self.assertTrue((self.export / "roundtrip.json").is_file())


def with_userdata_type(data, type_name, param_tag_from, param_tag_to):
    """Register one tagged userdata type in the header and retag one parameter."""
    r = rt.Reader(data)
    assert r.u8() == 14 and r.u8() == 3
    strings = [r.take(r.varint()) for _ in range(r.varint())]
    ref = strings.index(type_name.encode()) + 1
    assert data[r.pos] == 0  # empty userdata remap list
    head, tail = data[: r.pos], data[r.pos :]
    sig = bytes([5, 2, param_tag_from, 3])  # function(userdata?, string)
    assert tail.count(sig) == 1
    tail = tail.replace(sig, bytes([5, 2, param_tag_to, 3]))
    return head + bytes([1, ref]) + tail  # index 0 + 1, name ref; then the old terminator


class Types(unittest.TestCase):
    def test_parameter_type_mismatch_cannot_score_exact(self):
        def proto(param):
            types = rt.TypeInfo(params=[param]) if param else None
            return rt.Proto(0, 1, 0, False, [], [], [], 1, None, types=types, tokens=["ret"])

        orig = proto("number")
        score, detail = rt.score_pair(orig, proto("string"))
        self.assertEqual(detail["types"], 0.0)
        self.assertLess(score, rt.EXACT)
        self.assertEqual(rt.score_pair(orig, proto("number"))[0], rt.EXACT)
        for param in (None, "any"):
            score, detail = rt.score_pair(orig, proto(param))
            self.assertNotIn("types", detail)
            self.assertEqual(score, rt.EXACT)

    def test_parameter_and_local_types(self):
        c = load("typed.bin")
        add = next(p for p in c.protos if p.name == "add")
        greet = next(p for p in c.protos if p.name == "greet")
        self.assertEqual(add.types.params, ["number", "number"])
        self.assertEqual(add.types.locals, ["number"])
        self.assertEqual(greet.types.params, ["userdata?", "string"])
        self.assertIsNone(load("sample.bin").protos[0].types)

    def test_tagged_userdata_gets_its_name(self):
        data = with_userdata_type((FIX / "typed.bin").read_bytes(), "Vector3", 0x87, 0xC0)
        greet = next(p for p in rt.parse(data).protos if p.name == "greet")
        self.assertEqual(greet.types.params, ["Vector3?", "string"])

    def test_types_command(self):
        buf = io.StringIO()
        out = Path(tempfile.mkdtemp(prefix="roundtrip-types-")) / "types.json"
        with contextlib.redirect_stdout(buf):
            self.assertEqual(rt.main(["types", str(FIX / "typed.bin"), str(FIX / "sample.bin"), "--json", str(out)]), 0)
        report = json.loads(out.read_text("utf-8"))
        self.assertEqual(report["totals"]["scriptsWithTypes"], 1)
        self.assertEqual(report["totals"]["functionsWithTypes"], 2)
        self.assertEqual(report["types"]["number"], 3)
        self.assertIn("functionsWithTypes: 2", buf.getvalue())
        self.assertNotIn("greet", buf.getvalue())
        shutil.rmtree(out.parent, ignore_errors=True)


class Ensemble(unittest.TestCase):
    """Per-function table and merge. compile_source is stubbed by the committed fixtures."""

    def setUp(self):
        self.by_source = {(FIX / f"{n}.luau").read_bytes(): (FIX / f"{n}.bin").read_bytes()
                          for n in ("sample", "sample-renamed", "sample-inverted", "sample-swapped")}  # fmt: skip
        self._real = rt.compile_source
        rt.compile_source = lambda compiler, source, level, debug=1: (
            self.by_source.get(source), None if source in self.by_source else "compile-error: stub")  # fmt: skip
        self.inverted = (FIX / "sample-inverted.luau").read_bytes()  # loop() is wrong
        self.swapped = (FIX / "sample-swapped.luau").read_bytes()  # damage() is wrong
        self.tmp = Path(tempfile.mkdtemp(prefix="roundtrip-ens-"))

    def tearDown(self):
        rt.compile_source = self._real
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_function_spans(self):
        text = (
            "local s = 'function end' -- function in a comment\n"
            "local f = function(a) if a then return [[end]] end end\n"
            "function t.m:x(b) repeat b += 1 until b > 3 while b do break end return function() end end\n"
        )
        spans = rt.function_spans(text)
        self.assertEqual([text[a:b].split(")", 1)[0] for a, b in spans], ["(a", "(b", "("])
        self.assertTrue(all(text[a:b].endswith("end") for a, b in spans))
        self.assertIsNone(rt.function_spans("local f = function() if x then end"))  # unbalanced

    def test_function_spans_with_if_expressions(self):
        # if-expressions have no `end`; counting keywords alone lost every span in such scripts
        text = (
            "local f = function(a) return if a then 1 else 2 end\n"
            "local g = if x then function() return 3 end elseif y then nil else function(q) end\n"
            "local function h(n: number): number if n then return (if n > 1 then n // 2 else n) end return n end\n"
        )
        spans = rt.function_spans(text)
        self.assertEqual([text[a:b].split(")", 1)[0] for a, b in spans], ["(a", "(", "(q", "(n: number"])
        self.assertTrue(all(text[a:b].endswith("end") for a, b in spans))
        self.assertEqual(rt._keyword_spans(text), spans)  # the fallback agrees on this text

    def test_rename_preserves_record_keys_and_updates_computed_keys(self):
        body = "(p) p, u1 = 1, 2 return {u1 = u1, [u1] = u1, nested = {u1 = u1}} end"
        expected = "(p) p, v1 = 1, 2 return {u1 = v1, [v1] = v1, nested = {u1 = v1}} end"
        self.assertEqual(rt._rename(body, {"u1": "v1"}), expected)

    def test_rename_keeps_fields_and_methods(self):
        body = "(p) u1 = u1 + p.u1 + t:u1(u1) return u1 end"
        self.assertEqual(rt._rename(body, {"u1": "v1"}), "(p) v1 = v1 + p.u1 + t:u1(v1) return v1 end")

    def test_selected_confidence_tracks_actual_output(self):
        from collections import Counter

        inputs = [("a", self.inverted), ("b", self.swapped)]
        result = rt.pick(load("sample.bin"), Path("stub"), inputs)
        loop = next(row for row in result["functions"] if row["name"] == "loop")
        self.assertEqual((result["best"], loop["winner"], loop["confidence"]), ("a", "b", "high"))
        self.assertEqual(loop["selectedConfidence"], "medium")
        self.assertLess(loop["selectedScore"], loop["score"])
        totals = Counter()
        rt._tally(totals, result)
        self.assertEqual(totals["selectedConfidence:high"], 3)
        self.assertEqual(totals["selectedConfidence:medium"], 1)
        merged = rt.pick(load("sample.bin"), Path("stub"), inputs, merge=True)
        self.assertTrue(all(f["selectedConfidence"] == "high" for f in merged["functions"]))
        self.assertTrue(all(f["selectedScore"] == 1 for f in merged["functions"]))

    def test_selected_confidence_abstains_on_missing_evidence(self):
        failed = rt.pick(load("sample.bin"), Path("stub"), [("failed", b"unavailable")])
        for row in failed["functions"]:
            self.assertEqual(row["selectedConfidence"], "none")
            self.assertEqual(row["selectedReason"], "compile-error")
            self.assertIsNone(row["selectedScore"])
        for error, expected in (("compile-timeout", "compile-timeout"), ("compile-launch-error", "compile-launch-error"),
                                ("recompiled bytecode unreadable: detail", "unreadable-bytecode")):
            row = {"index": 0}
            rt._annotate_selected([row], {"functions": [], "error": error})
            self.assertEqual(row["selectedReason"], expected)
            self.assertIsNone(row["selectedScore"])
        rows = [{"index": i} for i in range(4)]
        selected = [{"index": 2, "score": 0.9999, "evidence": "insufficient"},
                    {"index": 0, "score": 1.0, "reason": "undeclared-local"},
                    {"index": 1, "score": 0, "reason": "missing-in-candidate"}]
        rt._annotate_selected(rows, {"functions": selected})
        self.assertEqual([r["selectedReason"] for r in rows],
                         ["undeclared-local", "missing-in-candidate", "insufficient-evidence", "missing-in-candidate"])
        self.assertTrue(all(r["selectedConfidence"] == "none" for r in rows))

    def test_function_table_names_winner_and_confidence(self):
        res = rt.pick(load("sample.bin"), Path("stub"), [("a", self.inverted), ("b", self.swapped)])
        rows = {f["name"]: f for f in res["functions"]}
        self.assertEqual(rows["damage"]["winner"], "a")
        self.assertEqual(rows["damage"]["exactBy"], ["a"])
        self.assertEqual(rows["loop"]["winner"], "b")
        self.assertEqual(rows["loop"]["confidence"], "high")
        self.assertGreater(rows["loop"]["margin"], 0)
        self.assertEqual(res["functionWinners"], {"a": 1, "b": 1})
        self.assertNotIn("merged", res)

    def test_duplicate_sources_reuse_only_completed_checks(self):
        from unittest.mock import patch

        candidates = [("first", self.inverted), ("second", self.inverted), ("third", self.swapped)]
        with patch.object(rt, "compile_source", wraps=rt.compile_source) as compile_mock:
            picked = rt.pick(load("sample.bin"), Path("stub"), candidates)
            self.assertEqual(compile_mock.call_count, 2 * len(rt.OPT_LEVELS))
        first, second, third = picked["candidates"]
        self.assertEqual([first["candidate"], second["candidate"], third["candidate"]], ["first", "second", "third"])
        self.assertEqual(first["functions"], second["functions"])
        first["functions"][0]["score"] = -1
        self.assertNotEqual(second["functions"][0]["score"], -1)

    def test_partial_check_keeps_score_and_exposes_only_failure_category(self):
        from collections import Counter
        from unittest.mock import patch

        binary = self.by_source[self.inverted]
        for failure, category in (((None, "compile-timeout"), "compile-timeout"),
                                  ((None, "compile-error: private diagnostic"), "compile-error"),
                                  ((b"bad", None), "unreadable-bytecode")):
            with patch.object(rt, "compile_source", side_effect=[(binary, None), failure]):
                picked = rt.pick(load("sample.bin"), Path("stub"), [("a", self.inverted)])
            row = picked["candidates"][0]
            self.assertNotIn("error", row)
            self.assertGreater(row["score"], 0)
            expected = {"reason": category, "failedOptLevel": rt.OPT_LEVELS[1]}
            self.assertEqual(row["partialCheck"], expected)
            entry, _ = rt._script_entry(picked)
            self.assertEqual(entry["selectedPartialCheck"], expected)
            self.assertEqual(entry["candidates"][0]["partialCheck"], expected)
            self.assertNotIn("private diagnostic", json.dumps(entry))
            totals = Counter()
            rt._tally(totals, picked)
            self.assertEqual(totals["selectedPartial:" + category], 1)

    def test_partial_check_follows_the_accepted_splice(self):
        from unittest.mock import patch

        check = rt.check_source
        warning = {"reason": "compile-timeout", "failedOptLevel": rt.OPT_LEVELS[1]}
        inputs = [("a", self.inverted), ("b", self.swapped)]
        for partial in (self.inverted, (FIX / "sample.luau").read_bytes()):
            def marked(orig, compiler, source, **kwargs):
                result = check(orig, compiler, source, **kwargs)
                if source == partial:
                    result["partialCheck"] = warning
                return result

            with patch.object(rt, "check_source", side_effect=marked):
                picked = rt.pick(load("sample.bin"), Path("stub"), inputs, merge=True)
            entry, body = rt._script_entry(picked)
            self.assertEqual(body, (FIX / "sample.luau").read_bytes())
            self.assertEqual(entry.get("selectedPartialCheck"), warning if partial == body else None)
            self.assertEqual(entry["merged"].get("partialCheck"), entry.get("selectedPartialCheck"))

    def test_failed_or_interrupted_check_does_not_poison_duplicate(self):
        from unittest.mock import patch

        binary = self.by_source[self.inverted]
        exact = self.by_source[(FIX / "sample.luau").read_bytes()]
        for prefix in ([], [(binary, None)]):
            attempts = prefix + [(None, "compile-timeout"), (exact, None)]
            with patch.object(rt, "compile_source", side_effect=attempts) as compile_mock:
                picked = rt.pick(load("sample.bin"), Path("stub"), [("a", self.inverted), ("b", self.inverted)])
                self.assertEqual(compile_mock.call_count, len(attempts))
                self.assertEqual(picked["best"], "b")
                self.assertEqual(picked["bestScore"], 1.0)

    def test_identical_candidates_keep_trust_order_without_wins(self):
        for first, second in (("a", "b"), ("b", "a")):
            res = rt.pick(load("sample.bin"), Path("stub"), [(first, self.inverted), (second, self.inverted)])
            self.assertEqual(res["best"], first)
            self.assertEqual(res["functionWinners"], {})
            self.assertTrue(any(row["winner"] == first for row in res["functions"]))
        single = rt.pick(load("sample.bin"), Path("stub"), [("a", self.inverted)])
        self.assertEqual(single["functionWinners"], {"a": 4})

    def test_tally_counts_ties_apart_from_wins(self):
        from collections import Counter

        res = rt.pick(load("sample.bin"), Path("stub"), [("a", self.inverted), ("b", self.swapped)])
        totals = Counter()
        rt._tally(totals, res)
        # damage: only a is right, loop: only b is right, the other two functions tie
        self.assertEqual(totals["fn:win:a"], 1)
        self.assertEqual(totals["fn:win:b"], 1)
        self.assertEqual(totals["fn:tie"], 2)
        self.assertEqual(totals["fn:exact:a"], 3)
        self.assertEqual(totals["fn:total"], 4)

    def test_splice_maps_the_other_decompilers_library_alias(self):
        def layout(text):
            start = text.index("(", text.index("function f"))
            return rt._Layout(text, {1: (start, text.index("end", start) + 3)}, {1: []})

        alt = layout("local __fissionVectorCtor = vector.create\nlocal function f()\n    return __fissionVectorCtor(1, 2, 3)\nend\n")
        own = layout("local createVector = vector.create\nlocal function f()\n\treturn createVector(0, 0, 0)\nend\n")
        self.assertIn("return createVector(1, 2, 3)", rt._splice(own, alt, 1))
        bare = layout("local function f()\n\treturn vector.create(0, 0, 0)\nend\n")
        self.assertIn("return vector.create(1, 2, 3)", rt._splice(bare, alt, 1))

    def test_merge_takes_each_function_from_the_decompiler_that_got_it_right(self):
        res = rt.pick(load("sample.bin"), Path("stub"), [("a", self.inverted), ("b", self.swapped)], merge=True)
        self.assertLess(res["bestScore"], 1.0)
        merged = res["merged"]
        self.assertEqual(merged["score"], 1.0)
        self.assertEqual(merged["base"], "a")
        self.assertEqual(merged["swapped"], {"b": 1})
        self.assertEqual(merged["source"], (FIX / "sample.luau").read_bytes())

    def test_merge_keeps_the_best_script_when_no_swap_helps(self):
        res = rt.pick(load("sample.bin"), Path("stub"), [("a", self.swapped), ("b", b"local x = ")], merge=True)
        self.assertEqual(res["merged"]["swapped"], {})
        self.assertIsNone(res["merged"]["source"])
        self.assertEqual(res["merged"]["score"], res["bestScore"])

    def test_regress_detects_function_loss_under_unchanged_script_score(self):
        bc = self.tmp / "bc"
        bc.mkdir()
        (bc / "private.bin").write_bytes((FIX / "sample.bin").read_bytes())
        reports = []
        for i, body in enumerate((self.swapped, self.inverted)):
            (self.tmp / "private.luau").write_bytes(body)
            reports.append(rt.score_folder(bc, Path("stub"), [("single", self.tmp)]))
        self.assertEqual(reports[0]["cases"][0]["score"], reports[1]["cases"][0]["score"])
        diff = rt.regression_report(*reports)
        self.assertEqual(diff["counts"], {"unchanged": 1})
        self.assertEqual(diff["functions"]["regressed"], 1)
        self.assertEqual(diff["functions"]["improved"], 1)
        self.assertEqual(diff["functions"]["exactLost"], 1)
        self.assertEqual(diff["functions"]["examples"][0]["index"], 1)
        self.assertNotIn("private", json.dumps(diff))
        files = [self.tmp / f"{i}.json" for i in range(2)]
        for path, report in zip(files, reports):
            path.write_text(json.dumps(report), "utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rt.main(["regress", *map(str, files)]), 1)

    def test_folder_mode_counts_wins_and_writes_merged_sources(self):
        bc = self.tmp / "bc"
        bc.mkdir()
        (bc / "s1.bin").write_bytes((FIX / "sample.bin").read_bytes())
        for name, data in (("a", self.inverted), ("b", self.swapped)):
            (self.tmp / name).mkdir()
            (self.tmp / name / "s1.luau").write_bytes(data)
        buf = io.StringIO()
        real_find = rt.find_compiler
        rt.find_compiler = lambda explicit=None: Path("stub")
        try:
            with contextlib.redirect_stdout(buf):
                code = rt.main(["folder", str(bc), "--alt", f"a={self.tmp / 'a'}", "--alt", f"b={self.tmp / 'b'}",
                                "--write-merged", str(self.tmp / "out")])  # fmt: skip
        finally:
            rt.find_compiler = real_find
        self.assertEqual(code, 0)
        totals = json.loads((bc / "roundtrip-folder.json").read_text("utf-8"))["totals"]
        report = json.loads((bc / "roundtrip-folder.json").read_text("utf-8"))
        self.assertEqual(report["cases"][0]["score"], 1.0)
        self.assertEqual(report["cases"][0]["functionScores"], [1.0] * 4)
        self.assertLess(report["scripts"][0]["bestScore"], 1.0)
        self.assertEqual(totals["fn:total"], 4)
        self.assertEqual(totals["fn:onlyExact:a"], 1)
        self.assertEqual(totals["fn:onlyExact:b"], 1)
        self.assertEqual(totals["merged:improvedScripts"], 1)
        self.assertEqual(totals["final:exact"], 1)
        self.assertEqual((self.tmp / "out" / "s1.luau").read_bytes(), (FIX / "sample.luau").read_bytes())
        self.assertNotIn("damage", buf.getvalue())

    def test_export_merge_points_the_manifest_at_the_merged_source(self):
        export = self.tmp / "export"
        (export / "sources").mkdir(parents=True)
        (export / "bytecode").mkdir()
        (export / "bytecode" / "abc.bin").write_bytes((FIX / "sample.bin").read_bytes())
        (export / "sources" / "abc.luau").write_bytes(self.inverted)
        rec = {"robloxPath": "ReplicatedStorage.Module", "sourceFile": "sources/abc.luau",
               "bytecodeFile": "bytecode/abc.bin", "bytecodeRobloxEncoded": False, "decompiler": "potassium"}  # fmt: skip
        (export / "manifest.partial.jsonl").write_text(json.dumps(rec) + "\n", "utf-8")
        alt = self.tmp / "tovek"
        alt.mkdir()
        (alt / "abc.luau").write_bytes(self.swapped)
        report, merged = rt.score_export(export, Path("stub"), [("tovek", alt)], merge=True)
        self.assertEqual(report["scripts"][0]["merged"]["score"], 1.0)
        out = self.tmp / "best"
        self.assertEqual(rt.write_best(export, report, [("tovek", alt)], out, merged), 1)
        got = json.loads((out / "manifest.partial.jsonl").read_text("utf-8").splitlines()[0])
        self.assertEqual(got["decompiler"], "merged:potassium+tovek")
        self.assertEqual((out / got["sourceFile"]).read_bytes(), (FIX / "sample.luau").read_bytes())
        self.assertEqual((export / "sources" / "abc.luau").read_bytes(), self.inverted, "input must not change")


class UndeclaredLocals(unittest.TestCase):
    def test_only_generated_names_new_to_the_candidate_count(self):
        orig = ["gg:print", "imp:game.Players", "gg:v9"]
        cand = ["gg:print", "gg:v2", "sg:u3", "imp:p1.Name", "gg:v9", "gg:Players", "imp:vector.create", "gg:value1"]
        self.assertEqual(rt.undeclared_locals(orig, cand), ["p1", "u3", "v2"])
        self.assertEqual(rt.undeclared_locals(orig, orig), [])


class Rewrites(unittest.TestCase):
    def test_assignment_splits_targets_and_values_at_the_top_level(self):
        self.assertEqual(rt._assignment("\tself.x += p;"), (False, ["self.x"], ["self.x + (p)"]))
        self.assertEqual(rt._assignment("local a, b = f(x, y), {1, 2}"), (True, ["a", "b"], ["f(x, y)", "{1, 2}"]))
        for line in ("if a then b = 1 end", "local function f() end", "x = function()", "return a", "f(x)", "a == b"):
            self.assertIsNone(rt._assignment(line), line)

    def test_folded_chains_are_left_deep_from_a_literal(self):
        chains = list(rt._folded_chains("print(((10 - 3) * 2 / 7) ^ 3 % 5)"))
        self.assertIn(("10", [("-", "3"), ("*", "2"), ("/", "7"), ("^", "3"), ("%", "5")]), [(c[2], c[3]) for c in chains])
        self.assertEqual([c[3] for c in rt._folded_chains("x = 10 - 3 * 2")], [])  # 3 * 2 binds first
        self.assertEqual(list(rt._folded_chains("x = 2 ^ 3 ^ 2")), [])  # right associative
        unfold = [t for k, t in rt._rewrites(["local s = 0 + 1 + 2"], 0) if k.startswith("unfold")]
        self.assertIn("local s = 0\ns += 1\ns += 2", unfold)

    def test_rewrites_move_a_hoisted_local_to_its_value(self):
        lines = ["local v", "print(1)", "if a then", "\tv = 1", "elseif b then", "\tv = g(2)", "else", "\tv = 3", "end", "print(v)"]
        found = [t for k, t in rt._rewrites(lines, 2) if k == "ifvalue"]
        self.assertEqual(found, ["print(1)\nlocal v = if a then 1 elseif b then g(2) else 3\nprint(v)"])
        # no else: v can stay nil, which an if-expression cannot say
        self.assertEqual([k for k, _ in rt._rewrites(["local v", "if a then", "\tv = 1", "end"], 1)], [])
        declared = [t for k, t in rt._rewrites(["local x", "foo()", "x = bar(1)"], 2) if k == "declare"]
        self.assertEqual(declared, ["foo()\nlocal x = bar(1)"])
        # the declaration must open the same block
        self.assertEqual([k for k, _ in rt._rewrites(["do", "\tlocal x", "end", "x = 1"], 3) if k == "declare"], [])

    def test_rewrites_join_runs_and_inline_aliases(self):
        lines = ["Y = nil", "F = nil", "f = nil", "print(Y)"]
        kinds = dict(rt._rewrites(lines, 0))
        self.assertEqual(kinds["join2"].split("\n")[0], "Y, F = nil, nil")
        self.assertEqual(kinds["join3"].split("\n")[0], "Y, F, f = nil, nil, nil")
        alias = dict(rt._rewrites(["local mk = vector.create", "local v = mk(1, 2, 3)", "t.mk = mk"], 0))
        self.assertEqual(alias["alias"], "local v = vector.create(1, 2, 3)\nt.mk = vector.create")
        self.assertNotIn("join2", dict(rt._rewrites(["a, b = f()", "c = 1"], 0)))  # would cut f's results


class BranchAndAlignEdges(unittest.TestCase):
    """Hand-built bytecode for _tokens edge cases, and the _align / merge_functions bounds."""

    @staticmethod
    def word(name, a=0, b=0, c=0):
        return rt.OP[name] | a << 8 | b << 16 | c << 24

    @classmethod
    def flow_of(cls, code, params=0):
        p = rt.Proto(0, params, 0, False, code, [], [], 1, None)
        p.tokens, p.flow = rt._tokens(p, 1, [p])
        return p

    def test_jumpx_negative_e(self):
        # JUMPX E is 24 bits signed (bit 31 of the word); -2 from pc 1 lands on pc 0.
        # Patched by hand: luau-compile only emits JUMPX for jumps beyond D's range.
        jumpx = rt.OP["JUMPX"] | (0xFFFFFE << 8)
        p = self.flow_of([self.word("LOADNIL"), jumpx, self.word("RETURN", 0, 1)])
        self.assertTrue(any(t.endswith(".back1") for t in p.flow), p.flow)
        self.assertNotIn("invalid backward branch target", p.unproven)

    def test_forgprep_loop_minus_one(self):
        # FORGPREP jumping to itself: no FORGLOOP to read the variable count from.
        # Register 3 would be the first loop variable; it must stay unknown.
        code = [self.word("FORGPREP", 0, 0xFF, 0xFF), self.word("RETURN", 3, 2)]
        p = self.flow_of(code)  # must not raise
        self.assertEqual(p.flow[-1], "ret@?")

    def test_namecall_self_unknown(self):
        # NAMECALL A, B: B has no known origin, so A+1 (self) must not keep the older LOADNIL value.
        code = [self.word("LOADNIL", 1), self.word("NAMECALL", 0, 5), 0, self.word("RETURN", 1, 2)]
        p = self.flow_of(code)
        self.assertEqual(p.flow[-1], "ret@?")

    def test_align_budget(self):
        def chunk(n, name):
            protos = [rt.Proto(i, 0, 0, False, [], [], [], 1, "dup") for i in range(n - 1)]
            protos.append(rt.Proto(n - 1, 1, 0, False, [], [], [], 1, name))
            return rt.Chunk(0, 0, protos, 0)

        orig, cand = chunk(600, "only"), chunk(601, "only")  # repeated key + one unique key
        start = time.perf_counter()
        pairs = rt._align(list(range(600)), list(range(601)), orig, cand)
        self.assertLess(time.perf_counter() - start, 5)
        self.assertIn((599, 600), pairs)

    def test_merge_early_return(self):
        orig = load("sample.bin")
        fns = [{"index": i, "score": 0.9} for i in rt._preorder(orig)]
        results = [{"candidate": "a", "score": 0.9, "functions": fns, "counts": {"exact": 0}},
                   {"candidate": "b", "score": 0.9, "functions": fns, "counts": {"exact": 0}}]  # fmt: skip
        merged = rt.merge_functions(orig, Path("stub"), [("a", b""), ("b", b"")], results, 0, [])
        self.assertEqual(merged["tried"], 0)
        self.assertIsNone(merged["functions"])
        self.assertIn("counts", merged)

    def test_diagnose_failure_still_writes_reports_and_exits_1(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        import roundtrip_bench as bench

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.luau").touch()
            args = ["--bench-dir", tmp, "--bin", tmp, "--corpus", tmp, "--luau", "fake", "--luau-compile", "fake",
                    "--diagnose", "--json", str(root / "report.json"), "--md", str(root / "report.md")]
            with patch.object(bench, "_load_bench") as loader, patch.object(bench.subprocess, "run") as compile_case:
                harness = loader.return_value
                harness.load_tools.return_value = ([SimpleNamespace(name="mock")], [])
                harness.run_script.return_value = (0, b"")
                harness.run_tool.return_value = SimpleNamespace(produced=False, timed_out=True)
                compile_case.return_value = SimpleNamespace(returncode=0, stdout=b"ok")
                with patch.object(bench.rt, "score_folder", return_value={"scripts": [], "totals": {}}), \
                        patch.object(bench, "diagnose", side_effect=RuntimeError("boom")):
                    with contextlib.redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(bench.main(args), 1)
                self.assertIn("diagnose failed", err.getvalue())
                self.assertIn("diagnose failed (RuntimeError: boom)", (root / "report.md").read_text())
                self.assertTrue((root / "report.json").exists())


class CompileLaunchErrors(unittest.TestCase):
    def run_with(self, effects):
        from unittest.mock import patch
        ok = type("P", (), {"returncode": 0, "stdout": b"\x06ok", "stderr": b""})()
        side = [ok if e is None else e for e in effects]
        with patch.object(rt.subprocess, "run", side_effect=side) as run, patch.object(rt.time, "sleep"):
            try:
                return rt.compile_source(Path("fake"), b"return 1", 1), run.call_count
            except rt.CompilerMissing:
                return "missing", run.call_count

    def test_environment_errors_are_compiler_missing(self):
        for exc in (FileNotFoundError(), NotADirectoryError(), PermissionError()):
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(self.run_with([exc]), ("missing", 1))

    def test_transient_error_is_retried_once(self):
        self.assertEqual(self.run_with([OSError("locked"), None]), ((b"\x06ok", None), 2))
        self.assertEqual(self.run_with([OSError("locked"), OSError("locked")]), ((None, "compile-launch-error"), 2))
        self.assertEqual(self.run_with([OSError("locked"), FileNotFoundError()]), ("missing", 2))


@unittest.skipUnless(COMPILER, "luau-compile not found")
class WithCompiler(unittest.TestCase):
    def test_functions_the_compiler_never_creates_are_marked(self):
        src = b"local a\n(function(x) a = x end)(23)\nlocal f = function(y) return y end\nprint(a, f(1))\n"
        for level, uncreated in ((1, []), (2, [0])):
            binary, err = rt.compile_source(COMPILER, src, level)
            self.assertIsNone(err)
            chunk = rt.parse(binary, roblox_encoded=False)
            got = [i for i, p in enumerate(chunk.protos) if p.uncreated]
            self.assertEqual(got, uncreated, level)
            missing = rt.compare(chunk, rt.parse(rt.compile_source(COMPILER, b"local a\na = 23\nprint(a, (function(y) return y end)(1))\n", level)[0], roblox_encoded=False))
            if uncreated:
                self.assertTrue(next(f for f in missing["functions"] if f["index"] == 0).get("uncreated"))

    def test_repair_joins_a_split_multiple_assignment(self):
        orig_src = b"local a = {}\nfunction a:add(x)\n\tself.x, a.y = self.x + x, 20\n\treturn self\nend\nreturn a\n"
        split = b"local a = {}\nfunction a:add(x)\n\tself.x += x\n\ta.y = 20\n\treturn self\nend\nreturn a\n"
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        before = rt.check_source(orig, COMPILER, split)
        self.assertLess(before["score"], 1.0)
        fixed = rt.repair(orig, COMPILER, split, before)
        self.assertEqual(fixed["score"], 1.0)
        self.assertEqual(fixed["kept"], {"join": 1})
        self.assertIn(b"self.x, a.y = self.x + (x), 20", fixed["source"])

    def test_merge_takes_a_function_another_candidate_repairs_to_exact(self):
        orig_src = (b"local function f(n)\n\treturn n * 2\nend\nlocal t = {}\nfunction t:add(x)\n"
                    b"\tself.x, t.y = self.x + x, 20\n\treturn self\nend\nreturn f, t\n")  # fmt: skip
        base = orig_src.replace(b"\tself.x, t.y = self.x + x, 20\n", b"\tlocal v = self.x + x\n\tself.x = v\n\tt.y = 20\n")
        other = orig_src.replace(b"n * 2", b"n * 3").replace(
            b"\tself.x, t.y = self.x + x, 20\n", b"\tself.x += x\n\tt.y = 20\n")  # fmt: skip
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        res = rt.pick(rt.parse(binary, roblox_encoded=False), COMPILER, [("a", base), ("b", other)], merge=True)
        self.assertEqual(res["merged"]["score"], 1.0)
        self.assertEqual(res["merged"]["repaired"]["kept"], {"spliced": 1})
        self.assertIn(b"return n * 2", res["merged"]["source"])

    def test_repair_unfolds_a_constant_chain(self):
        orig_src = b"local x = 10\nx -= 3; x *= 2; x %= 5\nprint(x)\n"
        folded = b"print((10 - 3) * 2 % 5)\n"
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        fixed = rt.repair(orig, COMPILER, folded, rt.check_source(orig, COMPILER, folded))
        self.assertEqual(fixed["score"], 1.0)
        self.assertEqual(fixed["kept"], {"unfold": 1})

    def test_repair_moves_hoisted_locals_together(self):
        # the closure captures root and base by value only once both are declared with their value,
        # so neither move alone makes a function exact
        orig_src = b'local mode = ...\nlocal root = if mode then "a" else "b"\nlocal base = if mode then mode .. "/" else "x"\n' \
            b'local function path(name)\n\treturn base .. root .. name\nend\nprint(path("f"))\n'
        cand = b'local mode = ...\nlocal root\nlocal base\nif mode then\n\troot = "a"\nelse\n\troot = "b"\nend\n' \
            b'if mode then\n\tbase = mode .. "/"\nelse\n\tbase = "x"\nend\n' \
            b'local function path(name)\n\treturn base .. root .. name\nend\nprint(path("f"))\n'
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        fixed = rt.repair(orig, COMPILER, cand, rt.check_source(orig, COMPILER, cand))
        self.assertEqual(fixed["score"], 1.0)
        self.assertEqual(fixed["kept"], {"hoist": 2})

    def test_repair_keeps_nothing_that_is_only_closer(self):
        # joining `a = 1` and `b = a + 1` reads the old `a`: closer bytecode, other behaviour
        orig_src = b"a = 1\nb = a + 1\nprint(a, b, c)\n"
        cand = b"a = 1\nb = a + 1\nprint(a, b)\n"
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        orig = rt.parse(binary, roblox_encoded=False)
        before = rt.check_source(orig, COMPILER, cand)
        fixed = rt.repair(orig, COMPILER, cand, before)
        self.assertIsNone(fixed["source"])
        self.assertEqual(fixed["kept"], {})

    def test_benchmark_real_scorer_coverage(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import roundtrip_bench as bench

        def produce(tool, bc, out, timeout):
            if bc.stem.endswith("__good"):
                shutil.copy(FIX / "sample-renamed.luau", out)
            elif bc.stem.endswith("__broken"):
                out.write_text("local =", encoding="utf-8")
            return SimpleNamespace(produced=out.exists(), timed_out=False, crashed=False)

        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "_load_bench") as loader:
            root = Path(tmp)
            for name in ("good", "absent", "broken"):
                shutil.copy(FIX / "sample.luau", root / (name + ".luau"))
            harness = loader.return_value
            harness.load_tools.return_value = ([SimpleNamespace(name="fixture")], [])
            harness.run_tool.side_effect = produce
            harness.run_script.return_value = (0, b"")
            report = root / "report.json"
            self.assertEqual(bench.main(["--bench-dir", tmp, "--bin", tmp, "--corpus", tmp, "--luau", "fake",
                                         "--luau-compile", str(COMPILER), "--json", str(report)]), 0)
            data = json.loads(report.read_text())
            self.assertEqual(data["runs"], {"fixture": {"failed": 2, "produced": 4}})
            counts = data["coverage"]
            self.assertEqual((counts["included"], counts["scored"], counts["unscored"]), (6, 4, 2))
            self.assertEqual(counts["allCandidatesFailed"], 2)
            self.assertEqual(data["totals"]["noCandidate"], 2)
            self.assertEqual(data["totals"]["scriptNoWinner"], 2)
            self.assertEqual(data["rows"]["fixture"]["scriptWins"], 2)
            self.assertEqual(data["rows"]["fixture"]["cases"], 6)

    def test_benchmark_static_corpus_is_scored_but_never_run(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import roundtrip_bench as bench

        def produce(tool, bc, out, timeout):
            shutil.copy(FIX / "sample-renamed.luau", out)
            return SimpleNamespace(produced=True, timed_out=False, crashed=False)

        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "_load_bench") as loader:
            root = Path(tmp) / "roblox"
            root.mkdir()
            shutil.copy(FIX / "sample.luau", root / "script.luau")
            harness = loader.return_value
            harness.load_tools.return_value = ([SimpleNamespace(name="fixture")], [])
            harness.run_tool.side_effect = produce
            harness.run_script.return_value = (1, b"")  # a Roblox script fails under plain luau
            report = Path(tmp) / "report.json"
            self.assertEqual(bench.main(["--bench-dir", tmp, "--bin", tmp, "--static-corpus", str(root), "--luau", "fake",
                                         "--luau-compile", str(COMPILER), "--json", str(report)]), 0)
            harness.run_script.assert_not_called()
            data = json.loads(report.read_text())
            self.assertEqual((data["coverage"]["included"], data["coverage"]["notRun"]), (2, 2))
            row = data["rows"]["fixture"]
            self.assertEqual((row["roundTripExact"], row["behaves"], row["exactButMisbehaves"]), (2, 0, 0))

    def test_check_source_round_trips(self):
        orig = load("sample.bin")
        self.assertEqual(rt.check_source(orig, COMPILER, (FIX / "sample-renamed.luau").read_bytes())["score"], 1.0)
        self.assertLess(rt.check_source(orig, COMPILER, (FIX / "sample-swapped.luau").read_bytes())["score"], 1.0)

    def test_forward_jump_skip_token(self):
        src = b"local function f(x)\n\tif x then g(1) else g(2) end\n\tg(3)\nend\nreturn f\n"
        binary, err = rt.compile_source(COMPILER, src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        jumps = [t for p in orig.protos for t in p.flow if t.startswith("j.skip")]  # unconditional JUMP over the else arm
        self.assertTrue(jumps, [p.flow for p in orig.protos])
        self.assertEqual(rt.check_source(orig, COMPILER, src)["score"], 1.0)

    def test_o2_original_matches_its_source(self):
        orig = load("sample-O2.bin")
        res = rt.check_source(orig, COMPILER, (FIX / "sample.luau").read_bytes())
        self.assertEqual(res["score"], 1.0)
        self.assertEqual(res["optLevel"], 2)

    def test_syntax_error(self):
        res = rt.check_source(load("sample.bin"), COMPILER, b"local x = ")
        self.assertEqual(res["score"], 0.0)
        self.assertTrue(res["error"].startswith("compile-error"))

    def test_pick_names_the_better_candidate(self):
        res = rt.pick(load("sample.bin"), COMPILER, [
            ("a", (FIX / "sample-inverted.luau").read_bytes()),
            ("b", (FIX / "sample-renamed.luau").read_bytes()),
        ])  # fmt: skip
        self.assertEqual(res["best"], "b")

    def test_splice_keeps_record_key_matching_donor_upvalue(self):
        src = b"local v1 = 0\nlocal function bump(n)\n v1 += n\n return {u1 = v1}\nend\nreturn bump\n"
        binary, err = rt.compile_source(COMPILER, src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        base = rt._layout(orig, COMPILER, src.replace(b"+=", b"-="))
        donor = rt._layout(orig, COMPILER, src.replace(b"v1", b"u1").replace(b"= 0", b"= 1"))
        patched = rt._splice(base, donor, next(iter(base.span)))
        self.assertEqual(patched.encode(), src)
        self.assertEqual(rt.check_source(orig, COMPILER, patched.encode())["score"], 1.0)

    def test_splice_rejects_destination_name_in_donor(self):
        base = rt._Layout("(v1) return v1 end", {1: (0, 18)}, {1: ["v1"]})
        donor_text = "(v1) return u1 + v1 end"
        donor = rt._Layout(donor_text, {1: (0, len(donor_text))}, {1: ["u1"]})
        self.assertIsNone(rt._splice(base, donor, 1))

    def test_splice_allows_unoccupied_destination(self):
        base = rt._Layout("(v1) return v1 end", {1: (0, 18)}, {1: ["v1"]})
        donor_text = "(p) return u1 + p end"
        donor = rt._Layout(donor_text, {1: (0, len(donor_text))}, {1: ["u1"]})
        self.assertEqual(rt._splice(base, donor, 1), "(p) return v1 + p end")

    def test_splice_distinguishes_destination_fields_from_variables(self):
        base_text = "(p) return v1 end"
        base = rt._Layout(base_text, {1: (0, len(base_text))}, {1: ["v1"]})

        def splice(text):
            donor = rt._Layout(text, {1: (0, len(text))}, {1: ["u1"]})
            return rt._splice(base, donor, 1)

        body = "(p) return {v1 = u1, result = p.v1 + p:v1(u1)} end"
        wanted = "(p) return {v1 = v1, result = p.v1 + p:v1(v1)} end"
        self.assertEqual(splice(body), wanted)
        for name, text in (("u1", body), ("v1", wanted)):
            source = f"local {name} = 1\nreturn function{text}".encode()
            binary, err = rt.compile_source(COMPILER, source, 1)
            self.assertIsNone(err)
            if name == "u1":
                orig = rt.parse(binary, roblox_encoded=False)
            else:
                self.assertEqual(rt.compare(orig, rt.parse(binary, roblox_encoded=False))["score"], 1)
        for text in ("(p) return { [v1] = u1 } end", "(p) local v1 = 0 return u1 + v1 end",
                     "(p) return {v1 = u1, y = v1} end", "(p) return function(v1) return u1 end end"):
            self.assertIsNone(splice(text), text)

    def test_splice_rejects_implicit_method_self_capture(self):
        for old, new in (("u1", "self"), ("self", "v1")):
            for method in ("self", "run"):
                text = f"(p) function p:{method}() return {old} end return p, {old} end"
                binary, err = rt.compile_source(COMPILER, f"local {old} = 1\nreturn function{text}".encode(), 1)
                self.assertIsNone(err)
                self.assertIsNotNone(binary)
                donor = rt._Layout(text, {1: (0, len(text))}, {1: [old]})
                base = rt._Layout(text, {1: (0, len(text))}, {1: [new]})
                self.assertIsNone(rt._splice(base, donor, 1))

    def test_merge_renames_captured_locals_to_the_base_names(self):
        orig_src = b"local count = 0\nlocal step = 2\nlocal function bump(n)\n\tcount = count + n * step\n\treturn count\nend\nreturn bump, step\n"
        base = b"local v1 = 0\nlocal v2 = 2\nlocal function v3(p1)\n    v1 = v1 - p1 * v2\n    return v1\nend\nreturn v3, v2\n"
        other = b"local u1 = 1\nlocal u2 = 2\nlocal function u3(a)\n    u1 = u1 + a * u2\n    return u1\nend\nreturn u3, u2\n"
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        res = rt.pick(rt.parse(binary, roblox_encoded=False), COMPILER, [("a", base), ("b", other)], merge=True)
        self.assertEqual(res["best"], "a")
        self.assertEqual(res["merged"]["score"], 1.0)
        self.assertIn(b"v1 = v1 + a * v2", res["merged"]["source"])

    def test_merge_maps_scripts_that_use_if_expressions(self):
        orig_src = (b"local function f(a, b)\n\tlocal m = if a > b then a else b\n\treturn m * 2\nend\n"
                    b"local function g(a, b)\n\treturn a + b\nend\nreturn f, g\n")  # fmt: skip
        base = orig_src.replace(b"a + b", b"a - b")  # g wrong
        other = orig_src.replace(b"m * 2", b"m * 3")  # f wrong
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        self.assertIsNone(rt.layout_problem(orig, COMPILER, base))
        res = rt.pick(orig, COMPILER, [("a", base), ("b", other)], merge=True)
        self.assertEqual(res["merged"]["score"], 1.0)
        self.assertEqual(res["merged"]["skipped"], {})

    TWO = (b"local function f(x)\n\treturn x + 1\nend\nlocal function g(y)\n\tif y > 2 then\n"
           b"\t\treturn y * 3, y - 4, y / 5\n\tend\n\treturn y\nend\nreturn f, g\n")  # fmt: skip

    def _two(self):
        binary, err = rt.compile_source(COMPILER, self.TWO, 1)
        self.assertIsNone(err)
        return rt.parse(binary, roblox_encoded=False)

    def test_no_exact_candidate_keeps_the_trusted_one(self):
        orig = self._two()
        a = self.TWO.replace(b"y / 5", b"y / 6")  # g wrong
        b = self.TWO.replace(b"x + 1", b"x + 2")  # f wrong, scores a little higher
        res = rt.pick(orig, COMPILER, [("a", a), ("b", b)], merge=True)
        self.assertLess(res["candidates"][0]["score"], res["candidates"][1]["score"])
        self.assertEqual((res["best"], res["pickedBy"]), ("a", "trust"))
        self.assertEqual(res["merged"]["swapped"], {"b": 1})  # b's f is exact, so it is taken
        self.assertEqual(res["merged"]["score"], 1.0)
        # far behind: the score decides
        c = self.TWO.replace(b"y * 3, y - 4, y / 5", b"y")
        res = rt.pick(orig, COMPILER, [("c", c), ("b", b)])
        self.assertEqual((res["best"], res["pickedBy"]), ("b", "score"))

    def test_no_exact_candidate_yields_to_one_at_least_as_close_everywhere(self):
        orig = self._two()
        a = self.TWO.replace(b"x + 1", b"x + 2").replace(b"y / 5", b"y / 6")  # f and g wrong
        b = self.TWO.replace(b"y / 5", b"y / 6")  # only g wrong, the same way
        margin, rt.TRUST_MARGIN = rt.TRUST_MARGIN, 1.0  # inside the trust margin whatever the gap
        try:
            res = rt.pick(orig, COMPILER, [("a", a), ("b", b)], merge=True)
        finally:
            rt.TRUST_MARGIN = margin
        self.assertLess(res["bestScore"], 1.0)
        self.assertEqual((res["best"], res["pickedBy"]), ("b", "dominates"))
        self.assertEqual(res["merged"]["swapped"], {})

    def test_merge_into_a_guess_takes_only_exact_functions(self):
        orig = self._two()
        a = self.TWO.replace(b"y * 3, y - 4, y / 5", b"y * 3, y - 4")  # g: 0.88
        d = self.TWO.replace(b"y / 5", b"y / 6")  # g: 0.86, closer would still be a guess
        e = self.TWO.replace(b"y * 3, y - 4, y / 5", b"y * 3, y - 4, y / 5 + 0")  # g: 0.91, a guess
        res = rt.pick(orig, COMPILER, [("a", a), ("d", d), ("e", e)], merge=True)
        self.assertLess(res["bestScore"], 1.0)
        self.assertEqual(res["merged"]["swapped"], {})
        self.assertEqual(res["merged"]["tried"], 0)

    def test_extra_helper_does_not_shift_function_pairing(self):
        # the output adds an anonymous helper and one more capture: pair by similarity, not position
        binary, _ = rt.compile_source(COMPILER, b"local u = {}\nreturn function(x) return x + #u end\n", 1)
        orig = rt.parse(binary, roblox_encoded=False)
        cand_src = (b"local u, w = {}, {}\nlocal t = {function() return 0 end}\n"
                    b"return function(x) return x + #u + #w end, t\n")  # fmt: skip
        cand = rt.parse(rt.compile_source(COMPILER, cand_src, 1)[0], roblox_encoded=False)
        (pair,) = rt._align(orig.protos[orig.main].children, cand.protos[cand.main].children, orig, cand)
        self.assertEqual(cand.protos[pair[1]].num_params, 1)

    def test_trailing_continue_is_the_same_loop(self):
        # the biggest group of functions no decompiler matched: `continue` as the last statement of a
        # loop compiles to a jump to the next instruction, which decompilers rightly leave out
        def score(orig_src, cand_src):
            binary, _ = rt.compile_source(COMPILER, orig_src, 1)
            return rt.check_source(rt.parse(binary, roblox_encoded=False), COMPILER, cand_src)["score"]

        self.assertEqual(score(b"function f() repeat continue until false end", b"function f() while true do end end"), 1.0)
        self.assertEqual(score(b"function f() for i=0,0,0 do continue end end", b"function f() for _=0,0,0 do end end"), 1.0)
        # a continue that skips code is not a no-op
        self.assertLess(score(b"function f(x) while x do if x then continue end x() end end",
                              b"function f(x) while x do x() end end"), 1.0)  # fmt: skip

    def test_constant_on_the_left_is_not_exact(self):
        binary, _ = rt.compile_source(COMPILER, b"return function(y) return y / 5, y - 4 end\n", 1)
        orig = rt.parse(binary, roblox_encoded=False)
        self.assertLess(rt.check_source(orig, COMPILER, b"return function(y) return 5 / y, 4 - y end\n")["score"], 1.0)

    def test_layout_problem_names_the_step(self):
        binary, _ = rt.compile_source(COMPILER, b"return 1\n", 1)
        orig = rt.parse(binary, roblox_encoded=False)
        self.assertTrue(rt.layout_problem(orig, COMPILER, b"local f = function() if x then end").startswith("spans"))
        self.assertTrue(rt.layout_problem(orig, COMPILER, b"local x = (\n").startswith(("spans", "compile")))

    def test_scorer_rejects_wrong_dataflow_and_keeps_renames(self):
        result = false_acceptance(rt, COMPILER)
        print("\nmutation check:", json.dumps(result), file=sys.stderr)
        self.assertEqual(result["accepted"], [])
        self.assertEqual(result["alarms"], [])

    def test_difference_kind_names_the_first_difference(self):
        def chunk(src):
            binary, err = rt.compile_source(COMPILER, src, 1)
            self.assertIsNone(err)
            return rt.parse(binary, roblox_encoded=False)

        a = chunk(b"local t = {}\nreturn function(x) return x + 1 end\n")
        b = chunk(b"local t = {}\nreturn function(x) return x + 2 end\n")
        c = chunk(b"local t = {}\nreturn function(x) return t, x + 1 end\n")
        fa, fb, fc = (ch.protos[ch.protos[ch.main].children[0]] for ch in (a, b, c))
        kind, example = rt.difference_kind(fa, fb)
        self.assertTrue(kind.startswith("replace"), kind)
        self.assertIn("1", example)
        self.assertEqual(rt.difference_kind(fa, fc)[0], "signature: upvalues")
        self.assertEqual(rt.difference_kind(fa, None)[0], "missing in the candidate")

    def test_difference_kind_shows_the_flow_origin(self):
        def fn(src):
            binary, err = rt.compile_source(COMPILER, src, 1)
            self.assertIsNone(err)
            ch = rt.parse(binary, roblox_encoded=False)
            return ch.protos[ch.protos[ch.main].children[0]]

        fa = fn(b"return function(a, b) return a end\n")
        fb = fn(b"return function(a, b) return b end\n")
        self.assertEqual(fa.tokens, fb.tokens)
        kind, example = rt.difference_kind(fa, fb)
        self.assertNotEqual(kind, "no difference")
        self.assertNotEqual(example.split(" -> ")[0], example.split(" -> ")[1], example)

    def test_capture_origin_is_judged_in_the_parent_not_the_closure(self):
        orig_src = b"local function f()\n\tlocal x = g()\n\treturn function() return x end\nend\nreturn f\n"
        more = b"local function f()\n\tlocal x = g()\n\th()\n\treturn function() return x end\nend\nreturn f\n"
        other = b"local function f()\n\tlocal x = g()\n\tlocal y = h()\n\treturn function() return y end\nend\nreturn f\n"
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        child = next(p.index for p in orig.protos if p.nups == 1)

        def scores(src):
            _, res = rt.recompiled(orig, COMPILER, src)
            return {f["index"]: f["score"] for f in res["functions"]}

        got = scores(more)  # extra code in the parent moves where x was written; the closure is the same
        self.assertEqual(got[child], rt.EXACT)
        self.assertLess(min(got.values()), rt.EXACT)
        got = scores(other)  # the closure captures another value: the parent, which made it, is not exact
        parent = next(p.index for p in orig.protos if child in p.children)
        self.assertLess(got[parent], rt.EXACT)

    def test_compare_names_a_local_used_out_of_its_scope(self):
        orig_src = b"local function f()\n\tlocal n = 1\n\treturn function() return n + 1 end\nend\nreturn f\n"
        good = b"local function v1()\n\tlocal v2 = 1\n\treturn function() return v2 + 1 end\nend\nreturn v1\n"
        leaked = b"local function v1()\n\tdo local v2 = 1 end\n\treturn function() return v2 + 1 end\nend\nreturn v1\n"
        binary, err = rt.compile_source(COMPILER, orig_src, 1)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        res = rt.pick(orig, COMPILER, [("good", good), ("leaky", leaked)])
        self.assertEqual(res["best"], "good")
        good_fns, leaky_fns = (c["functions"] for c in res["candidates"])
        self.assertFalse(any(f.get("undeclared") for f in good_fns))
        hit = [f for f in leaky_fns if f.get("undeclared")]
        self.assertEqual([f["undeclared"] for f in hit], [["v2"]])
        self.assertEqual(hit[0]["reason"], "undeclared-local")
        cand, _ = rt.recompiled(orig, COMPILER, leaked)
        index = hit[0]["index"]
        self.assertEqual(rt.difference_kind(orig.protos[index], cand.protos[hit[0]["candidateIndex"]]),
                         ("undeclared local", "v2"))  # fmt: skip


class CorpusValidation(unittest.TestCase):
    def test_invalid_run_settings_fail_before_loading_tools(self):
        import roundtrip_bench as bench
        args = ["--bench-dir", str(FIX), "--bin", ".", "--corpus", str(FIX),
                "--luau", "fake", "--luau-compile", "fake"]
        for flag, value in (("--jobs", "0"), ("--jobs", "-1"), ("--timeout", "nan"),
                            ("--run-timeout", "inf"), ("--timeout", "0"), ("--run-timeout", "-1"),
                            ("--opt", "1,"), ("--opt", "3"), ("--opt", "x")):
            with self.subTest(flag=flag, value=value), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as caught:
                    bench.main(args + [flag, value])
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("error: " + flag, err.getvalue())

    def test_invalid_second_corpus_stops_before_loading_tools(self):
        import roundtrip_bench as bench
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty = root / "empty"
            empty.mkdir()
            (empty / "folder.luau").mkdir()
            args = ["--bench-dir", tmp, "--bin", tmp, "--luau", "luau",
                    "--luau-compile", "luau-compile", "--corpus", str(FIX)]
            for bad in (root / "missing", empty, FIX / "sample.luau"):
                with self.subTest(path=bad), contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(bench.main(args + ["--corpus", str(bad)]), 2)
                    self.assertIn(str(bad), err.getvalue())


@unittest.skipUnless(COMPILER, "luau-compile not found")
class UnreachedFunctions(unittest.TestCase):
    def test_functions_no_closure_reaches_are_paired_with_the_candidates(self):
        # O2 keeps the body of an inlined call; a decompiler can keep it in dead code
        # (one with upvalues stays below exact: what they refer to cannot be proven)
        orig_src = b"print((function(x) return x * 2 end)(20))\n"
        kept = b"print(40)\nif false then\n\tlocal _ = function(x) return x * 2 end\nend\n"
        wrong = kept.replace(b"x * 2", b"x * 3")
        binary, err = rt.compile_source(COMPILER, orig_src, 2)
        self.assertIsNone(err)
        orig = rt.parse(binary, roblox_encoded=False)
        dead = [i for i in range(len(orig.protos)) if i != orig.main]
        for cand, exact in ((kept, True), (wrong, False)):
            res = rt.check_source(orig, COMPILER, cand)
            got = next(f for f in res["functions"] if f["index"] == dead[0])
            self.assertEqual(got["score"] >= 1.0, exact, cand)
            self.assertIsNotNone(got.get("candidateIndex"))


@unittest.skipUnless(COMPILER, "luau-compile not found")
class RobloxBytecodeDecoding(unittest.TestCase):
    def test_roblox_opcodes_and_aux_words_roundtrip_to_identical_plain_bytes(self):
        src = (
            b'local RS = game:GetService("ReplicatedStorage")\n'
            b"local function make(scale)\n"
            b"\tlocal t = { a = 1, b = 2 }\n"
            b"\treturn function(x)\n"
            b'\t\tRS.Remotes.Ping:FireServer("tick", x * scale + t.a)\n'
            b"\t\treturn t.b - x\n"
            b"\tend\n"
            b"end\n"
            b"return make(3)(5)\n"
        )
        for level in (1, 2):
            plain, err = rt.compile_source(COMPILER, src, level)
            self.assertIsNone(err)
            encoded = rt.encode_roblox_opcodes(plain)
            self.assertNotEqual(encoded, plain)
            self.assertEqual(rt.parse(encoded, roblox_encoded=True).decode_key, rt.ROBLOX_DECODE)
            self.assertEqual(rt.parse(encoded, roblox_encoded=None).decode_key, rt.ROBLOX_DECODE)
            self.assertEqual(rt.to_plain_bytecode(encoded, roblox_encoded=True), plain)
            self.assertEqual(rt.to_plain_bytecode(encoded, roblox_encoded=None), plain)
            # Plain bytes stay untouched even if caller passes roblox_encoded=True.
            self.assertEqual(rt.to_plain_bytecode(plain, roblox_encoded=True), plain)
        if sys.modules["bytecode_names_audit"]._zstd_backend():
            raw_g2 = (NAMES_FIX / "sample-g2.bin").read_bytes()
            scrambled = (NAMES_FIX / "sample-g2.rsb1-scrambled.bin").read_bytes()
            self.assertEqual(rt.to_plain_bytecode(scrambled, roblox_encoded=True), raw_g2)

    def test_truncated_aux_instruction_is_rejected(self):
        src = b'return game:GetService("Players")\n'
        plain, err = rt.compile_source(COMPILER, src, 1)
        self.assertIsNone(err)
        chunk = rt.parse(plain, roblox_encoded=False)
        proto = chunk.protos[chunk.main]
        # Corrupt the final RETURN word into GETIMPORT (an AUX opcode) with no trailing AUX word.
        corrupt = bytearray(plain)
        last_word = proto.code_offset + (len(proto.code) - 1) * 4
        corrupt[last_word] = (rt.OP["GETIMPORT"] * rt.ROBLOX_ENCODE) & 0xFF
        with self.assertRaises(rt.DecodeError):
            rt.to_plain_bytecode(bytes(corrupt), roblox_encoded=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
