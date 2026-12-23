"""Measure the per-function ensemble of luau_roundtrip.py on a ground-truth corpus.

For every corpus file: run it with ``luau`` for the expected result, compile it
at -O0/-O1/-O2, decompile each bytecode with every decompiler found under
``--bin`` (same layout and ``decompilers.json`` as ``dev/bench``), then

* score each decompiler's output with the round-trip check, per function;
* build the ensemble source (best script, better functions swapped in);
* run every output and the ensemble with ``luau`` and compare exit code and stdout
  with the original, so a round-trip score is checked against real behaviour.

Prints a Markdown table; ``--json`` keeps the numbers. Counts only, no source.

Usage:
    python -I dev/scripts/roundtrip_bench.py --bench-dir dev/bench --bin BIN \\
        --luau BIN/luau/luau --luau-compile BIN/luau/luau-compile \\
        --only tovek,fission --corpus dev/bench/corpus [--corpus conformance] [--json out.json]

functionsWon counts functions where that decompiler scored strictly highest;
ties are counted once as "tied".
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import luau_roundtrip as rt  # noqa: E402


def _load_bench(bench_dir: Path):
    spec = importlib.util.spec_from_file_location("decompiler_bench", bench_dir / "decompiler_bench.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--bench-dir", type=Path, required=True, help="folder with decompiler_bench.py and decompilers.json")
    ap.add_argument("--bin", type=Path, required=True)
    ap.add_argument("--luau", required=True)
    ap.add_argument("--luau-compile", required=True)
    ap.add_argument("--only", help="comma-separated decompiler names in trust order (most reliable first)")
    ap.add_argument("--corpus", type=Path, action="append", required=True)
    ap.add_argument("--opt", default="1,2", help="Roblox ships -O1/-O2; the check recompiles at those")
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--run-timeout", type=float, default=5.0)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--md", type=Path)
    ap.add_argument("--diagnose", action="store_true",
                    help="also print why merges fail, which picks misbehave and why unmatched functions differ")
    args = ap.parse_args(argv)
    if args.jobs < 1:
        ap.error("--jobs must be positive")
    for flag, seconds in (("--timeout", args.timeout), ("--run-timeout", args.run_timeout)):
        if not math.isfinite(seconds) or seconds <= 0:
            ap.error(f"{flag} must be finite and positive")
    levels = [level.strip() for level in args.opt.split(",")]
    if any(level not in ("0", "1", "2") for level in levels):
        ap.error("--opt expects comma-separated optimization levels 0, 1 or 2")
    opts = [int(level) for level in levels]
    # luau runs with cwd set to each case folder, so relative paths would break
    args.luau = str(Path(args.luau).resolve()) if Path(args.luau).exists() else args.luau
    args.luau_compile = str(Path(args.luau_compile).resolve()) if Path(args.luau_compile).exists() else args.luau_compile

    for corpus in args.corpus:
        if not corpus.is_dir() or not any(src.is_file() for src in corpus.glob("*.luau")):
            print(f"--corpus requires a directory containing .luau files: {corpus}", file=sys.stderr)
            return 2

    bench = _load_bench(args.bench_dir)
    only = args.only.split(",") if args.only else None
    tools, missing = bench.load_tools(args.bench_dir / "decompilers.json", args.bin, set(only) if only else None)
    if only:
        tools.sort(key=lambda t: only.index(t.name))
    if not tools:
        print("no decompiler binaries found", file=sys.stderr)
        return 2
    compiler = Path(args.luau_compile)
    coverage = dict(planned=0, included=0, referenceFailed=0, compileFailed=0, duplicate=0,
                    scored=0, unscored=0, allCandidatesFailed=0)
    work = Path(tempfile.mkdtemp(prefix="rtbench_"))
    bc_dir = work / "bc"
    bc_dir.mkdir()

    # 1. expected behaviour and bytecode
    cases: dict[str, tuple[str, tuple[int, bytes]]] = {}  # stem -> (file name to run as, expected)
    originals: dict[str, Path] = {}
    for d in args.corpus:
        for src in sorted(path for path in d.glob("*.luau") if path.is_file()):
            coverage["planned"] += len(opts)
            exp_dir = work / "expected" / d.name
            exp_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, exp_dir / src.name)
            expected = bench.run_script(args.luau, exp_dir, src.name, args.run_timeout)
            if expected is None or expected[0] != 0:
                coverage["referenceFailed"] += len(opts)
                continue
            for o in opts:
                try:
                    proc = subprocess.run(
                        [args.luau_compile, "--binary", f"-O{o}", "-g1", str(src)],
                        capture_output=True, check=False, timeout=rt.COMPILE_TIMEOUT_S,
                    )
                except subprocess.TimeoutExpired:
                    coverage["compileFailed"] += 1
                    print(f"compile timeout: {d.name}/{src.name} -O{o}", file=sys.stderr)
                    continue
                if proc.returncode != 0 or not proc.stdout or proc.stdout[0] == 0:
                    coverage["compileFailed"] += 1
                    continue
                stem = f"{d.name}__O{o}__{src.stem}"
                if stem in cases:
                    coverage["duplicate"] += 1
                    continue
                (bc_dir / f"{stem}.bin").write_bytes(proc.stdout)
                cases[stem] = (src.name, expected)
                originals[stem] = src
    print(f"{len(cases)} bytecode cases, decompilers: {[t.name for t in tools]}, missing: {missing}", file=sys.stderr)

    coverage["included"] = len(cases)
    summary = ("Corpus coverage: {included}/{planned} cases included. Excluded by reference failure: "
               "{referenceFailed}, compile failure: {compileFailed}, duplicate key: {duplicate}.").format(**coverage)
    if not cases:
        shutil.rmtree(work, ignore_errors=True)
        print(summary, file=sys.stderr)
        if args.md:
            args.md.write_text(summary + "\n", "utf-8")
        if args.json:
            args.json.write_text(json.dumps({"coverage": coverage, "rows": {}, "totals": {}, "runs": {}}, indent=1), "utf-8")
        return 2

    # 2. decompile
    alts = []
    status: dict[str, Counter] = {}
    for tool in tools:
        out_dir = work / "out" / tool.name
        out_dir.mkdir(parents=True)

        def one(stem: str, tool=tool, out_dir=out_dir) -> str:
            out = out_dir / f"{stem}.luau"
            r = bench.run_tool(tool, bc_dir / f"{stem}.bin", out, args.timeout)
            if not r.produced and out.exists():
                out.unlink()
            if r.produced:
                return "produced"
            return "timedOut" if r.timed_out else "crashed" if r.crashed else "failed"

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            status[tool.name] = Counter(pool.map(one, sorted(cases)))
        alts.append((tool.name, out_dir))

    # 3. round-trip per function + ensemble
    chosen = work / "ensemble"
    report = rt.score_folder(bc_dir, compiler, alts, merge=True, out=chosen, texts=args.diagnose)

    # 4. behaviour of every output and of the ensemble
    def behaves(source: Path, stem: str) -> bool:
        name, expected = cases[stem]
        run_dir = work / "run" / source.parent.name / stem
        run_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, run_dir / name)
        return bench.run_script(args.luau, run_dir, name, args.run_timeout) == expected

    rows: dict[str, Counter] = {}
    behaved: dict[tuple[str, str], bool] = {}
    by_stem = {Path(s["bytecode"]).stem: s for s in report["scripts"]}
    scored = len(cases.keys() & by_stem.keys())
    coverage["scored"] = scored
    coverage["unscored"] = len(cases) - scored
    coverage["allCandidatesFailed"] = sum(
        1 for stem, entry in by_stem.items() if stem in cases and entry["candidates"]
        and all(c.get("error") for c in entry["candidates"])
    )
    summary += (
        f" Scorer results: {scored}/{len(cases)} included cases."
        f" Unreadable bytecode: {report['totals'].get('unreadableBytecode', 0)},"
        f" no candidate: {report['totals'].get('noCandidate', 0)}."
        f" Results with all candidates failing: {coverage['allCandidatesFailed']}."
    )
    for name, folder in [*alts, ("ensemble", chosen)]:
        c = rows.setdefault(name, Counter(output=0, behaves=0, roundTripExact=0, exactButMisbehaves=0))
        for stem in cases:
            src = folder / f"{stem}.luau"
            c["cases"] += 1
            if not src.is_file():
                continue
            c["output"] += 1
            ok = behaves(src, stem)
            behaved[(name, stem)] = ok
            c["behaves"] += ok
            entry = by_stem.get(stem)
            if entry is None:
                continue
            if name == "ensemble":
                score = (entry.get("merged") or {}).get("score", entry["bestScore"])
            else:
                score = next((x["score"] for x in entry["candidates"] if x["candidate"] == name), 0.0)
            exact = score >= rt.EXACT
            c["roundTripExact"] += exact
            c["exactButMisbehaves"] += exact and not ok
    totals = report["totals"]
    for name, _ in alts:
        rows[name]["functionsWon"] = totals.get("fn:win:" + name, 0)
        rows[name]["functionsExact"] = totals.get("fn:exact:" + name, 0)
        rows[name]["functionsOnlyExact"] = totals.get("fn:onlyExact:" + name, 0)
        rows[name]["scriptWins"] = totals.get("scriptWin:" + name, 0)
        rows[name]["undeclaredLocals"] = totals.get("fn:undeclared:" + name, 0)
    def final_functions(entry: dict) -> list[dict]:
        merged = entry.get("merged") or {}
        if merged.get("functions"):
            return merged["functions"]
        return next((c["functions"] for c in entry["candidates"] if c["candidate"] == entry["best"]), [])

    rows["ensemble"]["functionsExact"] = sum(
        1 for entry in report["scripts"] for f in final_functions(entry) if f["score"] >= rt.EXACT
    )

    cols = ["cases", "output", "behaves", "roundTripExact", "exactButMisbehaves", "functionsWon", "functionsExact",
            "functionsOnlyExact", "scriptWins", "undeclaredLocals"]  # fmt: skip
    lines = ["| source | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for name, c in rows.items():
        lines.append(f"| {name} | " + " | ".join(str(c.get(k, 0)) for k in cols) + " |")
    fn = (f"functions {totals.get('fn:total', 0)}, tied {totals.get('fn:tie', 0)}, none exact {totals.get('fn:noneExact', 0)}, "
          f"all below 0.6 {totals.get('fn:allFar', 0)}, scripts improved by swaps "
          f"{totals.get('merged:improvedScripts', 0)}, functions swapped in {totals.get('merged:functionsSwapped', 0)}, "
          f"scripts with no exact output kept with the first (trusted) decompiler {totals.get('pick:trust', 0)}")  # fmt: skip
    kept = ", ".join(f"{k.split(':')[-1]} {v}" for k, v in sorted(totals.items()) if k.startswith("merged:repair:"))
    if kept:
        fn += (f", scripts repaired {totals.get('merged:repairedScripts', 0)} (rewrites kept: {kept}; functions no "
               f"decompiler got right that the repaired ensemble gets right: {totals.get('fn:noneExactRepaired', 0)})")
    why = ", ".join(f"{k.split(':')[-1]} {v}" for k, v in sorted(totals.items()) if k.startswith("merged:skipped:"))
    if why:
        fn += f"\n\nbetter functions not swapped in, by reason: {why}"
    runs = "; ".join(f"{name}: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())) for name, c in status.items())
    md = "\n".join(lines) + "\n\n" + fn + "\n\ndecompiler runs: " + runs + "\n"
    md += "\n" + summary + "\n"
    print(md)
    if args.diagnose:
        diag = diagnose(report, bc_dir, compiler, alts, chosen, behaved, originals)
        print(diag)
        md += "\n" + diag
    if args.md:
        args.md.write_text(md, "utf-8")
    if args.json:
        report = {"rows": rows, "totals": totals, "coverage": coverage,
                  "runs": {name: dict(sorted(counts.items())) for name, counts in sorted(status.items())}}
        args.json.write_text(json.dumps(report, indent=1), "utf-8")
    shutil.rmtree(work, ignore_errors=True)
    return 0


def diagnose(report: dict, bc_dir: Path, compiler: Path, alts: list[tuple[str, Path]], chosen: Path,
             behaved: dict[tuple[str, str], bool], originals: dict[str, Path] | None = None) -> str:  # fmt: skip
    """Plain-text notes on the three known gaps. The corpus is public test code, so short diffs are fine."""
    out = ["### Diagnosis", ""]
    folders = dict(alts)
    layout = Counter()
    layout_lines = []
    kinds = Counter()
    examples: dict[str, str] = {}
    excerpts: dict[str, list[list[str]]] = {}  # group -> a few (original, closest output) excerpts
    unmatched_lines: list[str] = []  # one line per function no output matches
    fixed = 0  # functions no output matches that a verified rewrite made exact
    misbehave_lines = []
    no_gain_kinds = Counter()
    no_gain_lines: list[str] = []
    for entry in report["scripts"]:
        stem = Path(entry["bytecode"]).stem
        orig = rt.parse((bc_dir / entry["bytecode"]).read_bytes())
        merged = entry.get("merged") or {}
        sources = {n: (folders[n] / f"{stem}.luau").read_bytes() for n in folders if (folders[n] / f"{stem}.luau").is_file()}
        # (1) why the best script could not be mapped function by function
        if (merged.get("skipped") or {}).get("baseLayout") and entry["best"] in sources:
            why = rt.layout_problem(orig, compiler, sources[entry["best"]]) or "maps now"
            layout[why.split(":", 1)[0]] += 1
            layout_lines.append(f"- {stem} ({entry['best']}): {why}")
        # (2) the pick runs wrong while another output runs right
        if behaved.get(("ensemble", stem)) is False:
            good = [n for n in sources if behaved.get((n, stem))]
            scores = ", ".join(f"{c['candidate']} {c['score']}" + (" runs right" if behaved.get((c['candidate'], stem)) else " runs wrong")
                               for c in entry["candidates"])  # fmt: skip
            misbehave_lines.append(f"- {stem}: picked {entry['best']}; {scores}")
            if good and entry["best"] in sources:
                a = sources[good[0]].decode("utf-8", "replace").splitlines()
                b = sources[entry["best"]].decode("utf-8", "replace").splitlines()
                diff = list(difflib.unified_diff(a, b, good[0], entry["best"], n=1, lineterm=""))[:80]
                misbehave_lines += ["```diff", *diff, "```"]
        # (4) a better function that did not raise the score once spliced in
        for note in merged.get("noGain") or ():
            if note["fnAfter"] is not None and note["fnAfter"] >= rt.EXACT and note["dropped"]:
                kind = "exact, but another function dropped"
            elif note["fnAfter"] is not None and note["fnAfter"] >= rt.EXACT:
                kind = "exact, score unchanged"
            elif note["levels"][1] != note["levels"][2]:
                kind = "not exact at the merged opt level"
            else:
                kind = "not exact in the base script"
            no_gain_kinds[kind] += 1
            if len(no_gain_lines) < 400:
                no_gain_lines += [
                    f"- {stem} #{note['index']} from {note['candidate']}: {kind}; levels base/alt/merged {note['levels']}; "
                    f"fn {note['fnBefore']} -> alt {note['fnAlt']} -> spliced {note['fnAfter']}; "
                    f"script {note['scriptBefore']} -> {note['scriptAfter']}; dropped {note['dropped']}; "
                    f"upvalues base {note['upvalues'][0]} alt {note['upvalues'][1]}",
                    "```lua", "-- base --", *note.get("baseText", "").splitlines()[:40], "-- alt --", *note.get("altText", "").splitlines()[:40], "```",
                ]  # fmt: skip
        # (3) functions no output matches: why the closest one differs
        closest: dict[int, tuple[float, str]] = {}
        for c in entry["candidates"]:
            for f in c["functions"]:
                if f["score"] > closest.get(f["index"], (-1.0, ""))[0]:
                    closest[f["index"]] = (f["score"], c["candidate"])
        repaired = {f["index"] for f in merged.get("functions") or () if f["score"] >= rt.EXACT}
        fixed += sum(1 for i, (sc, _) in closest.items() if sc < rt.EXACT and i in repaired)
        unmatched = {i: n for i, (sc, n) in closest.items() if sc < rt.EXACT and i not in repaired}
        chunks = {}
        for index, name in unmatched.items():
            if name not in sources:
                kinds["no output"] += 1
                continue
            if name not in chunks:
                chunks[name] = rt.recompiled(orig, compiler, sources[name])
            cand, result = chunks[name]
            if cand is None:
                kinds["does not compile"] += 1
                continue
            f = next((x for x in result["functions"] if x["index"] == index), {})
            ci = f.get("candidateIndex")
            kind, example = rt.difference_kind(orig.protos[index], cand.protos[ci] if ci is not None else None)
            kinds[kind] += 1
            examples.setdefault(kind, f"{stem} #{index} ({name}): {example}")
            unmatched_lines.append(f"- {stem} #{index} line {orig.protos[index].line}: {name} {closest[index][0]:.3f}, {kind}")
            if originals and stem in originals and (len(excerpts.setdefault(kind, [])) < 2 or os.environ.get("RT_DIAG_ALL")):
                excerpts[kind].append([
                    f"{stem} #{index} line {orig.protos[index].line} / {name} line {f.get('candidateLine')}: {example}",
                    *_excerpt(originals[stem].read_text("utf-8", "replace"), orig.protos[index].line),
                    "-- closest output --",
                    *_excerpt(sources[name].decode("utf-8", "replace"), f.get("candidateLine")),
                ])  # fmt: skip
    out.append(f"**Merge could not map the best script** ({sum(layout.values())}): "
               + ", ".join(f"{k} {v}" for k, v in layout.most_common()))  # fmt: skip
    out += layout_lines[:30] + [""]
    out.append(f"**Pick runs wrong** ({sum(1 for l in misbehave_lines if l.startswith('- '))})")
    out += misbehave_lines + [""]
    out.append(f"**Better functions that did not raise the score** ({sum(no_gain_kinds.values())}): "
               + ", ".join(f"{k} {v}" for k, v in no_gain_kinds.most_common()))  # fmt: skip
    out += no_gain_lines + [""]
    out.append(f"**Functions no output matches** ({sum(kinds.values())}; {fixed} more were made exact by verified rewrites), "
               "by first difference in the closest output:")
    for kind, n in kinds.most_common(25):
        out.append(f"- {n} x {kind}" + (f" e.g. {examples[kind]}" if examples.get(kind) else ""))
    out += ["", "All of them (case, function, first line, closest output and its score, first difference):", *sorted(unmatched_lines)]
    for kind, _ in kinds.most_common(None if os.environ.get("RT_DIAG_ALL") else 4):
        for ex in excerpts.get(kind, []):
            out += ["", f"{kind}:", "```lua", *ex, "```"]
    return "\n".join(out) + "\n"


def _excerpt(text: str, line: int | None, size: int = 24 if os.environ.get("RT_DIAG_ALL") else 14) -> list[str]:
    if not line:
        return ["(no line)"]
    lines = text.splitlines()
    return lines[max(0, line - 1) : line - 1 + size]


if __name__ == "__main__":
    sys.exit(main())
