"""Offline Rosetta CLI for ApexAlter's round-trip ensemble and its three inputs."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import luau_roundtrip as rt

ENGINES = ("sunberry", "tovek", "fission")
REGRESS = Path(__file__).resolve().parents[1] / "tests" / "regress.d"


def run(cmd):
    result = subprocess.run(cmd, capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, cmd)
    return result.stdout


def _fission_batch(target: Path) -> bytes | None:
    for line in run(["Fission.Batch", "--kind", "bytecode", "--no-ir", target]).splitlines():
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict) and row.get("status") == "success" and isinstance(row.get("output"), str):
            return row["output"].encode()
    return None


def source(name, path, encoded):
    if name == "tovek":
        if encoded:
            data, container = rt.normalize(path.read_bytes())
            if container != "raw":
                with tempfile.TemporaryDirectory() as tmp:
                    unpacked = Path(tmp) / "input.luauc"
                    unpacked.write_bytes(data)
                    return run(["luau-lifter", unpacked, "-e"])
        return run(["luau-lifter", path] + (["-e"] if encoded else []))
    if name == "sunberry":
        with tempfile.TemporaryDirectory() as tmp:
            inp = path
            if encoded:
                data, container = rt.normalize(path.read_bytes())
                if container != "raw":
                    inp = Path(tmp) / "input.luauc"
                    inp.write_bytes(data)
            out = Path(tmp) / "result.luau"
            run(["sunberry", "decompile", "--strict", "-n", "script", "-e", "203" if encoded else "1",
                 "-i", inp, "-o", out])
            return out.read_bytes()
    if encoded:
        plain = rt.to_plain_bytecode(path.read_bytes(), roblox_encoded=True)
        with tempfile.TemporaryDirectory() as tmp:
            plain_path = Path(tmp) / "plain.luauc"
            plain_path.write_bytes(plain)
            return _fission_batch(plain_path)
    return _fission_batch(path)


def needs_recovery(chunk, binary):
    # Named captures plus useful type information give the picker additional
    # evidence. Keep all candidates for these richer debug builds.
    if any(p.upvalue_names for p in chunk.protos) and any(
        p.types and p.types.informative for p in chunk.protos
    ):
        return True

    def methods(parsed):
        return sum(token.startswith("nc:") for p in parsed.protos for token in p.tokens)

    # Rosetta's readability target is 90%. Small counts are noisy across
    # optimization levels, so use the signal only for method-heavy inputs.
    before = methods(chunk)
    if before < 10:
        return False
    try:
        recompiled = rt.parse(binary, roblox_encoded=False)
    except rt.DecodeError:
        return True
    # Different bytecode generations can lower the same call differently.
    # Method counts alone cannot justify splicing across that boundary.
    return chunk.version == recompiled.version and methods(recompiled) * 10 < before * 9


def decompile(engine, path, encoded):
    if engine != "apex":
        return source(engine, path, encoded)
    chunk = rt.parse(path.read_bytes(), roblox_encoded=encoded)
    compiler = Path(shutil.which("luau-compile") or "luau-compile")
    candidates = []
    for name in ENGINES:
        try:
            body = source(name, path, encoded)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            continue
        if body and body.strip():
            if name == "sunberry":
                # A structural match can undo a correct strict decompilation.
                # Recompile without executing the source, including for fidelity.
                binary, error = rt.compile_source(compiler, body, 1)
                if error:
                    continue
                if not needs_recovery(chunk, binary):
                    return body
            candidates.append((name, body))
    if not candidates:
        return None
    result = rt.pick(chunk, compiler, candidates, merge=True)
    if all(c.get("error") for c in result["candidates"]):
        return None
    return (result.get("merged") or {}).get("source") or dict(candidates)[result["best"]]


def cases(root):
    suite = {}
    for path in sorted(root.glob("*.luau")):
        title, _, body = path.read_bytes().partition(b"\n")
        name = title.removeprefix(b"--== ").strip().decode()
        if not title.startswith(b"--== ") or not name or not body.strip():
            raise ValueError(f"invalid case {path.name}")
        if name in suite:
            raise ValueError(f"duplicate case {name}")
        suite[name] = body
    if not suite:
        raise ValueError("empty suite")
    return suite


def regress():
    # Trusted repository fixtures only. Never execute a fidelity corpus.
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "case.luau"
        bc = Path(tmp) / "case.luauc"
        for name, body in cases(REGRESS).items():
            src.write_bytes(body)
            expected = run(["luau", src])
            if not expected.strip():
                raise ValueError(f"{name}: missing observable output")
            for level in (1, 2):
                raw, error = rt.compile_source(Path(shutil.which("luau-compile")), body, level)
                if error:
                    raise ValueError(f"{name}: compilation failed")
                bc.write_bytes(raw)
                outputs = [decompile("apex", bc, False) for _ in range(2)]
                if not outputs[0] or outputs[0] != outputs[1]:
                    raise ValueError(f"{name} O{level}: refused or unstable")
                src.write_bytes(outputs[0])
                if run(["luau", src]) != expected:
                    raise ValueError(f"{name} O{level}: output mismatch")
                print(f"{name} O{level}: ok")


def check_regression(report):
    """Pin the historical behavioral failure independently of aggregate scores."""
    if report["suite"].get("tier") != "correct" or report["suite"].get("name") != "rosetta-8":
        return
    required = {"nasty1321": "O1g2+k663"}
    # The pinned quick sample skips the Luau 590 profile of nasty1313.
    if not report["suite"]["hash"].startswith("quick-"):
        required["nasty1313"] = "O2g1+k590"
    generated = {test["name"]: test["results"] for section in report["sections"]
                 if section["id"] == "generated" for test in section["tests"]}
    for name, profile in required.items():
        outcomes = dict(zip(report["profiles"], generated.get(name, "")))
        if outcomes.get(profile) != "p":
            raise ValueError(f"{name} {profile} missing or failed")


def compare(base, head):
    check_regression(head)
    old, new = base["score"], head["score"]
    if not base["suite"]["hash"] or base["suite"] != head["suite"] or old["total"] != new["total"]:
        raise ValueError("different benchmark suites")
    print(f"public passes {old['passed']} -> {new['passed']} / {old['total']}")
    if not new["passed"] or new["passed"] < old["passed"]:
        raise ValueError("no passes or regression")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=(*ENGINES, "apex", "regress", "compare", "check"))
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--roblox", action="store_true")
    args = parser.parse_args()
    if len(args.files) != {"regress": 0, "compare": 2}.get(args.mode, 1):
        parser.error("expected one input, two reports for compare, or no input for regress")
    if args.mode == "regress":
        regress()
    elif args.mode == "check":
        check_regression(json.loads(args.files[0].read_bytes()))
    elif args.mode == "compare":
        compare(*(json.loads(path.read_bytes()) for path in args.files))
    else:
        try:
            body = decompile(args.mode, args.files[0].resolve(), args.roblox)
        except rt.DecodeError:
            return 3
        except subprocess.CalledProcessError as exc:
            return 101 if exc.returncode < 0 or exc.returncode == 101 else 3
        except subprocess.TimeoutExpired:
            return 124
        if not body or not body.strip():
            return 3
        sys.stdout.buffer.write(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
