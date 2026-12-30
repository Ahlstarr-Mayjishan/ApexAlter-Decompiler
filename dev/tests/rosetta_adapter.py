import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import rosetta_adapter as bench


class AdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_sorted_and_duplicate_names(self):
        for name in ("b", "a"):
            (self.root / (name + ".luau")).write_text("--== " + name + "\nprint(42)")
        self.assertEqual(list(bench.cases(self.root)), ["a", "b"])
        (self.root / "c.luau").write_text("--== a\nprint(1)")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            bench.cases(self.root)

    def test_empty_suite_fails(self):
        with self.assertRaises(ValueError):
            bench.cases(self.root)

    def test_bad_input_has_no_stdout(self):
        path = self.root / "bad file"
        path.write_bytes(b"\x00")
        p = subprocess.run([sys.executable, "-IB", str(SCRIPTS / "rosetta_adapter.py"),
                            "apex", str(path)], capture_output=True)
        self.assertEqual((p.returncode, p.stdout), (3, b""))

    def test_fission_jsonl(self):
        record = json.dumps(dict(status="success", output="print(1)")).encode()
        with patch.object(bench, "run", return_value=b"info\n" + record):
            self.assertEqual(bench.source("fission", self.root, False), b"print(1)")

    def test_sunberry_encoding_and_file_output(self):
        raw_file = self.root / "raw.luauc"
        raw_file.write_bytes(b"\x06\x00\x00\x01\x00\x00\x00\x00\x01" + bytes([(22 * 227) & 0xFF, 0, 1, 0]) + b"\x00\x00\x00\x00\x00\x00\x00")
        def fake(cmd):
            self.assertIn("--strict", cmd)
            self.assertEqual(cmd[cmd.index("-e") + 1], "203")
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"print(2)")
        with patch.object(bench, "run", side_effect=fake):
            self.assertEqual(bench.source("sunberry", raw_file, True), b"print(2)")

    @unittest.skipUnless(shutil.which("luau-compile"), "requires luau-compile")
    def test_roblox_encoded_input_unlocks_fission_and_ensemble_fallback(self):
        code = b'local function f(x)\n\treturn x:GetService("Players")\nend\nreturn f\n'
        plain, err = bench.rt.compile_source(Path("luau-compile"), code, 1)
        self.assertIsNone(err)
        encoded = bench.rt.encode_roblox_opcodes(plain)
        rbx_path = self.root / "roblox.bin"
        rbx_path.write_bytes(encoded)
        seen_bytes = []

        def fake_run(cmd):
            seen_bytes.append(Path(cmd[-1]).read_bytes())
            return json.dumps(dict(status="success", output=code.decode())).encode()

        with patch.object(bench, "run", side_effect=fake_run):
            self.assertEqual(bench.source("fission", rbx_path, True), code)
        self.assertEqual(seen_bytes, [plain])

        # In apex --roblox mode, when sunberry and tovek fail, fission now recovers the script.
        calls = []
        def fake_source(name, path, is_encoded):
            calls.append((name, is_encoded))
            return code if name == "fission" else None

        with patch.object(bench, "source", side_effect=fake_source):
            self.assertEqual(bench.decompile("apex", rbx_path, True), code)
        self.assertEqual(calls, [("sunberry", True), ("tovek", True), ("fission", True)])

    def test_malformed_roblox_input_exits_with_refusal_code_3(self):
        bad = self.root / "corrupt.bin"
        bad.write_bytes(b"RSB1not-zstd-at-all")
        for mode in ("apex", "fission", "tovek", "sunberry"):
            p = subprocess.run([sys.executable, "-IB", str(SCRIPTS / "rosetta_adapter.py"),
                                mode, str(bad), "--roblox"], capture_output=True)
            self.assertEqual((p.returncode, p.stdout), (3, b""), mode)

    def test_regression_guard(self):
        base = dict(suite={"hash": "x"}, score={"passed": 5, "total": 6})
        bench.compare(base, base)
        for bad in [dict(base, suite={"hash": "y"}), dict(base, score={"passed": 4, "total": 6}),
                    dict(base, score={"passed": 5, "total": 7})]:
            with self.assertRaises(ValueError):
                bench.compare(base, bad)

    @unittest.skipUnless(shutil.which("luau-compile"), "requires luau-compile")
    def test_strict_source_bypasses_structural_picker(self):
        path = self.root / "case.luauc"
        code = b"print(42)"
        path.write_bytes(bench.rt.compile_source(Path("luau-compile"), code, 1)[0])
        with patch.object(bench, "source", return_value=code) as engine:
            self.assertEqual(bench.decompile("apex", path, False), code)
            engine.assert_called_once_with("sunberry", path, False)

    @unittest.skipUnless(shutil.which("luau-compile"), "requires luau-compile")
    def test_fallback_if_primary_unavailable(self):
        path = self.root / "case.luauc"
        code = b"print(42)"
        path.write_bytes(bench.rt.compile_source(Path("luau-compile"), code, 1)[0])
        for failure in (None, b"  ", FileNotFoundError(), subprocess.TimeoutExpired("sunberry", 10),
                        subprocess.CalledProcessError(3, "sunberry")):
            with self.subTest(failure=failure), patch.object(
                bench, "source", side_effect=[failure, None, code]
            ):
                self.assertEqual(bench.decompile("apex", path, False), code)

    def test_recovery_signals(self):
        from types import SimpleNamespace

        def chunk(calls, typed=False, named=False, version=14):
            proto = SimpleNamespace(tokens=["nc:move"] * calls,
                                    types=bench.rt.TypeInfo(params=["number"]) if typed else None,
                                    upvalue_names=["n"] if named else [])
            return SimpleNamespace(protos=[proto], version=version)

        for typed, named, count, expected in [
            (False, False, 32, True), (False, False, 38, False),
            (True, False, 42, False), (True, True, 42, True)
        ]:
            with patch.object(bench.rt, "parse", return_value=chunk(count)):
                self.assertEqual(bench.needs_recovery(chunk(42, typed, named), b"compiled"), expected)

        with patch.object(bench.rt, "parse", return_value=chunk(32)):
            self.assertFalse(bench.needs_recovery(chunk(42, version=3), b"compiled"))
            self.assertTrue(bench.needs_recovery(chunk(42, True, True, version=6), b"compiled"))

    def test_nasty1313_full_run_guard(self):
        data = dict(suite={"tier": "correct", "name": "rosetta-8", "hash": "full"},
                    profiles=["O1g2+k663", "O2g1+k590"], sections=[{"id": "generated", "tests": [
                        {"name": "nasty1321", "results": "pp"}, {"name": "nasty1313", "results": "pw"}
                    ]}])
        with self.assertRaisesRegex(ValueError, "nasty1313"):
            bench.check_regression(data)
        data["sections"][0]["tests"][1]["results"] = "pp"
        bench.check_regression(data)
        data["sections"][0]["tests"].pop()
        with self.assertRaisesRegex(ValueError, "nasty1313"):
            bench.check_regression(data)

    def test_nasty1321_guard(self):
        data = dict(suite={"tier": "correct", "name": "rosetta-8", "hash": "quick-abc"}, profiles=["O1g2+k663"],
                    sections=[{"id": "generated", "tests": [{"name": "nasty1321", "results": "w"}]}])
        with self.assertRaisesRegex(ValueError, "nasty1321"):
            bench.check_regression(data)
        data["sections"][0]["tests"][0]["results"] = "p"
        bench.check_regression(data)

    @unittest.skipUnless(shutil.which("luau-compile"), "requires luau-compile")
    def test_real_picker_rejects_broken_source(self):
        source = b"print(42)"
        path = self.root / "one file.luauc"
        path.write_bytes(bench.rt.compile_source(Path("luau-compile"), source, 1)[0])
        with patch.object(bench, "source", side_effect=[b"local =", source, None]):
            self.assertEqual(bench.decompile("apex", path, False), source)


if __name__ == "__main__":
    unittest.main()
