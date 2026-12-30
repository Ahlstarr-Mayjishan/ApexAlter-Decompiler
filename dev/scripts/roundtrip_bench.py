"""Measure the per-function ensemble of luau_roundtrip.py on a ground-truth corpus.

For every corpus file: run it with ``luau`` for the expected result, compile it
at -O0/-O1/-O2, decompile each bytecode with every decompiler found under
``--bin`` (same layout and ``decompilers.json`` as ``dev/bench``), then

* score each decompiler's output with the round-trip check, per function;
* build the ensemble source (best script, better functions swapped in);
* run every output and the ensemble with ``luau`` and compare exit code and stdout
  with the original, so a round-trip score is checked against real behaviour.

``--static-corpus`` folders hold scripts that cannot run under plain ``luau``
(Roblox code that needs ``game``): they are compiled and scored by round trip
only, and the behaviour columns leave them out.

Prints a Markdown table; ``--json`` keeps the numbers. Counts only, no source.

Usage:
    python -I dev/scripts/roundtrip_bench.py --bench-dir dev/bench --bin BIN \\
        --luau BIN/luau/luau --luau-compile BIN/luau/luau-compile \\
        --only tovek,fission --corpus dev/bench/corpus [--corpus conformance] \\
        [--static-corpus "Roblox scripts"] [--json out.json]

functionsWon counts functions where that decompiler scored strictly highest;
ties are counted once as "tied".
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import itertools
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


def _ambiguous_windows_path(path: Path) -> bool:
    # Win32 can strip trailing dots and spaces even when the file does not exist yet.
    return sys.platform == "win32" and any(
        part not in (".", "..") and part.endswith((".", " ")) for part in path.parts
    )


def _resolve_tool(value: str) -> str:
    path = Path(value).expanduser()
    if path.is_file():
        return str(path.absolute())
    found = shutil.which(value)
    return str(Path(found).absolute()) if found else value


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--bench-dir", type=Path, required=True, help="folder with decompiler_bench.py and decompilers.json")
    ap.add_argument("--bin", type=Path, required=True)
    ap.add_argument("--luau", required=True)
    ap.add_argument("--luau-compile", required=True)
    ap.add_argument("--only", help="comma-separated decompiler names in trust order (most reliable first)")
    ap.add_argument("--corpus", type=Path, action="append", default=[])
    ap.add_argument("--static-corpus", type=Path, action="append", default=[],
                    help="folder of scripts scored by round trip only, never run (Roblox code)")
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
    args.luau = _resolve_tool(args.luau)
    args.luau_compile = _resolve_tool(args.luau_compile)

    if not args.corpus and not args.static_corpus:
        ap.error("give at least one --corpus or --static-corpus")
    for corpus in [*args.corpus, *args.static_corpus]:
        if not corpus.is_dir() or not any(src.is_file() for src in corpus.glob("*.luau")):
            print(f"--corpus requires a directory containing .luau files: {corpus}", file=sys.stderr)
            return 2
    try:
        args.static_roots = {d.resolve() for d in args.static_corpus}
    except (OSError, RuntimeError) as exc:
        print(f"cannot resolve corpus paths ({type(exc).__name__})", file=sys.stderr)
        return 2
    args.corpus = [*args.corpus, *(d for d in args.static_corpus if d not in args.corpus)]

    only = [name.strip() for name in args.only.split(",")] if args.only is not None else None
    if only and not all(only):
        ap.error("--only expects comma-separated nonempty decompiler names")
    for flag, path in (("--md", args.md), ("--json", args.json)):
        if path is not None and _ambiguous_windows_path(path):
            ap.error(f"{flag} path components cannot end in a dot or space on Windows")
    try:
        if args.md and args.json and (
            args.md.resolve() == args.json.resolve()
            or (args.md.exists() and args.json.exists() and args.md.samefile(args.json))
        ):
            ap.error("--md and --json must use different output files")
        # Path spelling alone misses hard links to a source file.
        reports = []
        for flag, output in (("--md", args.md), ("--json", args.json)):
            if output is not None:
                if not output.parent.is_dir():
                    ap.error(f"{flag} requires an existing parent directory")
                try:
                    output.stat()
                except FileNotFoundError:
                    continue
                if not output.is_file():
                    ap.error(f"{flag} must point to a regular file")
                reports.append(output)
        if reports:
            for corpus in args.corpus:
                for src in corpus.glob("*.luau"):
                    if src.is_file() and any(src.samefile(report) for report in reports):
                        ap.error("report output must not overwrite a corpus source file")
    except (OSError, RuntimeError) as exc:
        print(f"cannot resolve report paths ({type(exc).__name__})", file=sys.stderr)
        return 2
    try:
        bench = _load_bench(args.bench_dir)
        tools, missing = bench.load_tools(args.bench_dir / "decompilers.json", args.bin, set(only) if only else None)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"cannot load benchmark from --bench-dir ({type(exc).__name__})", file=sys.stderr)
        return 2
    if only:
        order = {name: i for i, name in enumerate(dict.fromkeys(only))}
        tools.sort(key=lambda t: order[t.name])
    if not tools:
        print("no decompiler binaries found", file=sys.stderr)
        return 2
    names = [Path(tool.name) for tool in tools]
    if any(_ambiguous_windows_path(path) for path in names):
        print("decompiler names cannot end in a dot or space on Windows", file=sys.stderr)
        return 2
    if any(not path.name or path.name == ".." or path.name != tool.name for path, tool in zip(names, tools)):
        print("each decompiler name must be a single directory name", file=sys.stderr)
        return 2
    if len(set(names)) != len(names) or Path("ensemble") in names:
        print("decompiler names must be unique and cannot use the reserved name ensemble", file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="rtbench_", ignore_cleanup_errors=True) as tmp:
            return _run_benchmark(args, bench, tools, missing, opts, Path(tmp))
    except (rt.CompilerMissing, rt.OutputConflict) as exc:
        print(exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"benchmark I/O failure ({type(exc).__name__})", file=sys.stderr)
        return 2


def _corpus_labels(roots: list[Path]) -> dict[Path, str]:
    # Reserve real basenames before allocating suffixes. Path follows host case rules.
    names: dict[Path, str] = {}
    for d in roots:
        root = d.resolve()
        # Keep the first __O delimiter unambiguous even for names like a__O1__b.
        name = (d.name if d.name not in ("", "..") else root.name) or "corpus"
        names.setdefault(root, name.replace("%", "%25").replace("__", "%5F%5F"))
    reserved = {Path(name) for name in names.values()}
    counts = Counter()
    for root, name in names.items():
        key = Path(name)
        counts[key] += 1
        if counts[key] > 1:
            while Path(f"{name}__{counts[key]}") in reserved:
                counts[key] += 1
            names[root] = f"{name}__{counts[key]}"
            reserved.add(Path(names[root]))
    return names


def _run_benchmark(args, bench, tools, missing, opts: list[int], work: Path) -> int:
    compiler = Path(args.luau_compile)
    coverage = dict(planned=0, included=0, notRun=0, referenceFailed=0, compileFailed=0, duplicate=0,
                    scored=0, unscored=0, allCandidatesFailed=0)
    bc_dir = work / "bc"
    bc_dir.mkdir()

    # 1. expected behaviour and bytecode
    # stem -> (file name to run as, expected); expected is None for --static-corpus scripts
    cases: dict[str, tuple[str, tuple[int, bytes] | None]] = {}
    originals: dict[str, Path] = {}
    labels = _corpus_labels(args.corpus)
    for d in args.corpus:
        label = labels[d.resolve()]
        static = d.resolve() in args.static_roots
        for src in sorted(path for path in d.glob("*.luau") if path.is_file()):
            coverage["planned"] += len(opts)
            expected = None
            if not static:
                exp_dir = work / "expected" / str(coverage["planned"])
                exp_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy(src, exp_dir / src.name)
                try:
                    expected = bench.run_script(args.luau, exp_dir, src.name, args.run_timeout)
                except OSError as exc:
                    print(f"cannot run reference with --luau ({type(exc).__name__})", file=sys.stderr)
                    return 2
                if expected is None or expected[0] != 0:
                    coverage["referenceFailed"] += len(opts)
                    continue
            for o in opts:
                try:
                    proc = rt.run_compiler(
                        [args.luau_compile, "--binary", f"-O{o}", "-g1", str(src)],
                        capture_output=True, check=False, timeout=rt.COMPILE_TIMEOUT_S,
                    )
                except subprocess.TimeoutExpired:
                    coverage["compileFailed"] += 1
                    print(f"compile timeout: {label}/{src.name} -O{o}", file=sys.stderr)
                    continue
                if proc is None:
                    coverage["compileFailed"] += 1
                    print(f"compile launch error: {label}/{src.name} -O{o}", file=sys.stderr)
                    continue
                if proc.returncode != 0 or not proc.stdout or proc.stdout[0] == 0:
                    coverage["compileFailed"] += 1
                    continue
                stem = f"{label}__O{o}__{src.stem}"
                if stem in cases:
                    coverage["duplicate"] += 1
                    continue
                (bc_dir / f"{stem}.bin").write_bytes(proc.stdout)
                cases[stem] = (src.name, expected)
                originals[stem] = src
                coverage["notRun"] += static
    print(f"{len(cases)} bytecode cases, decompilers: {[t.name for t in tools]}, missing: {missing}", file=sys.stderr)

    coverage["included"] = len(cases)
    summary = ("Corpus coverage: {included}/{planned} cases included ({notRun} scored by round trip only, "
               "not run). Excluded by reference failure: "
               "{referenceFailed}, compile failure: {compileFailed}, duplicate key: {duplicate}.").format(**coverage)
    if not cases:
        print(summary, file=sys.stderr)
        if args.md:
            rt.write_output(args.md, summary + "\n")
        if args.json:
            rt.write_output(args.json, json.dumps({"coverage": coverage, "rows": {}, "totals": {}, "runs": {}}, indent=1))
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
            if r.produced and out.is_file():
                return "produced"
            if out.is_file():
                out.unlink()
            return "timedOut" if r.timed_out else "crashed" if r.crashed else "failed"

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            status[tool.name] = Counter(pool.map(one, sorted(cases)))
        alts.append((tool.name, out_dir))

    # 3. round-trip per function + ensemble
    chosen = work / "ensemble"
    report = rt.score_folder(bc_dir, compiler, alts, merge=True, out=chosen, texts=args.diagnose)

    # 4. behaviour of every output and of the ensemble
    def behaves(source: Path, stem: str) -> bool | None:
        name, expected = cases[stem]
        if expected is None:
            return None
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
            if ok is not None:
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
            c["exactButMisbehaves"] += exact and ok is False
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

    ensemble = rows["ensemble"]
    ensemble["functionsExact"] = ensemble["undeclaredLocals"] = 0
    for entry in report["scripts"]:
        for fn in final_functions(entry):
            ensemble["functionsExact"] += fn["score"] >= rt.EXACT
            # Like _tally, count affected functions, not individual local names.
            ensemble["undeclaredLocals"] += bool(fn.get("undeclared"))

    cols = ["cases", "output", "behaves", "roundTripExact", "exactButMisbehaves", "functionsWon", "functionsExact",
            "functionsOnlyExact", "scriptWins", "undeclaredLocals"]  # fmt: skip
    lines = ["| source | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for name, c in rows.items():
        lines.append(f"| {name} | " + " | ".join(str(c.get(k, 0)) for k in cols) + " |")
    fn = (f"functions {totals.get('fn:total', 0)}, tied {totals.get('fn:tie', 0)}, none exact {totals.get('fn:noneExact', 0)} "
          f"({totals.get('fn:noneExactUncreated', 0)} of them functions the compiler kept but never creates: inlined at O2 or dead code), "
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
    code = 0
    if args.diagnose:
        try:
            diag = diagnose(report, bc_dir, compiler, alts, chosen, behaved, originals)
        except Exception as exc:  # the reports below must still be written
            diag = f"diagnose failed ({type(exc).__name__}: {exc})"
            print(f"warning: {diag}", file=sys.stderr)
            code = 1
        md += "\n" + diag
    if args.md:
        rt.write_output(args.md, md)
    if args.json:
        report = {"rows": rows, "totals": totals, "coverage": coverage,
                  "runs": {name: dict(sorted(counts.items())) for name, counts in sorted(status.items())}}
        rt.write_output(args.json, json.dumps(report, indent=1))
    try:
        print(md)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        print(md.encode(encoding, "backslashreplace").decode(encoding))
    return code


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
    misbehave_count = 0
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
        # (2) the pick runs wrong; compare with a behaving alternative if available
        if behaved.get(("ensemble", stem)) is False:
            misbehave_count += 1
            good = [n for n in sources if behaved.get((n, stem))]
            scores = ", ".join(f"{c['candidate']} {c['score']}" + (" runs right" if behaved.get((c['candidate'], stem)) else " runs wrong")
                               for c in entry["candidates"])  # fmt: skip
            label = f"ensemble (base: {entry['best']})" if merged.get("swapped") else entry["best"]
            misbehave_lines.append(f"- {stem}: picked {label}; {scores}")
            picked = chosen / f"{stem}.luau"
            if good and picked.is_file():
                a = sources[good[0]].decode("utf-8", "replace").splitlines()
                b = picked.read_text("utf-8", "replace").splitlines()
                if max(len(a), len(b)) > 4000:
                    first = next((i for i, pair in enumerate(zip(a, b)) if pair[0] != pair[1]), min(len(a), len(b)))
                    start = max(0, first - 1)
                    misbehave_lines.append(f"Diff window starts at line {start + 1} (up to 200 lines per file).")
                    a, b = a[start:start + 200], b[start:start + 200]
                diff = difflib.unified_diff(a, b, good[0], label, n=1, lineterm="")
                misbehave_lines += ["```diff", *itertools.islice(diff, 80), "```"]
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
        # At equal scores prefer a compiled output, keeping trust order within ties.
        for c in sorted(entry["candidates"], key=lambda c: (c["candidate"] not in sources, bool(c.get("error")))):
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
                cand, result = rt.recompiled(orig, compiler, sources[name])
                by_index = {f["index"]: f for f in result["functions"]} if result is not None else {}
                chunks[name] = cand, by_index
            cand, by_index = chunks[name]
            if cand is None:
                kinds["does not compile"] += 1
                continue
            f = by_index.get(index, {})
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
    out.append(f"**Pick runs wrong** ({misbehave_count})")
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
