"""Copy Luau's own conformance tests into a corpus folder for decompiler_bench.py.

Takes tests/conformance/*.luau from a luau-lang/luau checkout (MIT licence) and
keeps the ones that run with the plain ``luau`` CLI, exit 0 and print the same
thing twice. Each kept test gets a counter around ``assert`` and prints the
count at the end, so a decompiler that drops code shows a different number
instead of passing silently.

Usage:
    python -I dev/bench/prepare_conformance.py LUAU_CHECKOUT OUT_DIR --luau luau
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Tests whose output depends on line numbers, timing or addresses.
SKIP = {"tmerror.luau", "sort.luau", "events.luau"}
PROLOGUE = (
    "local __bench_asserts = 0\n"
    "local __bench_assert = assert\n"
    "local function assert(...)\n"
    "\t__bench_asserts += 1\n"
    "\treturn __bench_assert(...)\n"
    "end\n"
)
FINAL_RETURN = re.compile(r"return\s*\(?\s*(['\"])OK\1\s*\)?\s*;?\s*$")


def exe_path(value: str) -> str:
    """Make a relative path to a binary absolute: the tests run in another folder."""
    p = Path(value)
    return str(p.resolve()) if (p.parent != Path(".") or p.exists()) else value


def run(luau: str, folder: Path, name: str) -> tuple[int, bytes] | None:
    try:
        p = subprocess.run([luau, name], cwd=folder, capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return p.returncode, p.stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("luau_checkout", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--luau", required=True)
    args = ap.parse_args()
    args.luau = exe_path(args.luau)
    src_dir = args.luau_checkout / "tests" / "conformance"
    args.out.mkdir(parents=True, exist_ok=True)
    kept = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmpd = Path(tmp)
        for src in sorted(src_dir.glob("*.luau")):
            if src.name in SKIP:
                continue
            text = src.read_text(encoding="latin-1").rstrip()
            lines = text.splitlines()
            if not lines or not FINAL_RETURN.match(lines[-1].strip()):
                continue
            lines[-1] = 'print("asserts", __bench_asserts)\nreturn "OK"'
            body = PROLOGUE + "\n".join(lines) + "\n"
            cand = tmpd / src.name
            cand.write_text(body, encoding="latin-1", newline="\n")
            first, second = run(args.luau, tmpd, src.name), run(args.luau, tmpd, src.name)
            if first is None or first[0] != 0 or first != second:
                continue
            shutil.copy(cand, args.out / src.name)
            kept += 1
    print(f"kept {kept} conformance tests in {args.out}", file=sys.stderr)
    return 0 if kept else 1


if __name__ == "__main__":
    sys.exit(main())
