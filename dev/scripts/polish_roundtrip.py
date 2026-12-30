"""Check that ``--polish`` keeps behaviour: polished source must compile to the same bytecode.

The polisher renames locals (``v1`` -> ``Players``), decodes ``string.char`` literals, drops
redundant service aliases and adds comments. None of that may change what the code does, and
Luau's compiler gives a direct check: local names are not in -g1 bytecode, so every function
of the polished file must compile back to exactly the bytecode of the unpolished one
(``luau_roundtrip.compare``). A function that differs is a polisher bug, shown with the first
difference.

Usage:
    python -I dev/scripts/polish_roundtrip.py --polish-bin potassium-rojo-tui.exe \\
        --luau-compile luau-compile --input DIR [--input DIR] [--annotate-types] [--json out.json]
"""

from __future__ import annotations

import argparse
import difflib
import json
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import luau_roundtrip as rt  # noqa: E402


def check_pair(compiler: Path, before: bytes, after: bytes, level: int = 1) -> tuple[str, list[str]]:
    """("same" | "differs" | "before does not compile" | "after does not compile", differences)."""
    a, _ = rt.compile_source(compiler, before, level)
    if a is None:
        return "before does not compile", []
    b, err = rt.compile_source(compiler, after, level)
    if b is None:
        return "after does not compile", [err or ""]
    orig, cand = rt.parse(a, roblox_encoded=False), rt.parse(b, roblox_encoded=False)
    result = rt.compare(orig, cand)
    diffs = []
    for f in result["functions"]:
        if f["score"] < rt.EXACT:
            ci = f.get("candidateIndex")
            kind, example = rt.difference_kind(orig.protos[f["index"]], cand.protos[ci] if ci is not None else None)
            diffs.append(f"#{f['index']} line {f['line']}: {kind} {example}".rstrip())
    return ("same" if not diffs else "differs"), diffs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--polish-bin", required=True)
    ap.add_argument("--luau-compile", required=True, type=Path)
    ap.add_argument("--input", type=Path, action="append", required=True, help="folder of .luau files")
    ap.add_argument("--annotate-types", action="store_true")
    ap.add_argument("--json", type=Path)
    args = ap.parse_args(argv)
    work = Path(tempfile.mkdtemp(prefix="polishrt_"))
    totals: Counter = Counter()
    lines: list[str] = []
    for n, folder in enumerate(args.input):
        src_dir, out_dir = work / f"in{n}", work / f"out{n}"
        src_dir.mkdir()
        for f in sorted(folder.rglob("*.luau")):
            try:
                f.read_bytes().decode("utf-8")
            except UnicodeDecodeError:  # the polisher reads UTF-8 only
                totals["notUtf8"] += 1
                continue
            rel = f.relative_to(folder)
            (src_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(f, src_dir / rel)
        cmd = [args.polish_bin, "--polish", str(src_dir), "--out", str(out_dir)]
        if args.annotate_types:
            cmd.append("--annotate-types")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            print(proc.stdout, proc.stderr, file=sys.stderr)
            return 1
        for f in sorted(src_dir.rglob("*.luau")):
            totals["files"] += 1
            polished = out_dir / f.relative_to(src_dir)
            if not polished.is_file():  # the polisher writes only files it changed
                totals["unchanged"] += 1
                continue
            totals["polished"] += 1
            verdict, diffs = check_pair(args.luau_compile, f.read_bytes(), polished.read_bytes())
            totals[verdict] += 1
            if verdict != "same" and len(lines) < 300:
                lines.append(f"- {folder.name}/{f.relative_to(src_dir)}: {verdict}")
                lines += [f"  - {d}" for d in diffs[:5]]
                a = f.read_text("utf-8").splitlines()
                b = polished.read_text("utf-8").splitlines()
                changed = [d for d in difflib.unified_diff(a, b, "before", "after", n=0, lineterm="") if d[:1] in "+-@"]
                lines += ["  ```diff", *(f"  {d}" for d in changed[:40]), "  ```"]
    summary = (f"files {totals['files']}, polished {totals['polished']}, same bytecode {totals['same']}, "
               f"differs {totals['differs']}, polished file does not compile {totals['after does not compile']}, "
               f"input does not compile {totals['before does not compile']}, not UTF-8 {totals['notUtf8']}")  # fmt: skip
    print("\n".join([summary, *lines]))
    if args.json:
        args.json.write_text(json.dumps({"totals": totals, "problems": lines}, indent=1), "utf-8")
    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
