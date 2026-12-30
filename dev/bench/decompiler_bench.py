"""Compare open-source Luau decompilers on the same inputs.

Two modes:

``corpus``  Ground truth. Compiles every ``.luau`` file in the corpus folders
            with ``luau-compile`` (-O0/-O1/-O2, -g1 like the Roblox client), runs
            each decompiler on the bytecode, then checks the output three ways:
            it exists, it compiles again (``luau-compile --null``), and running it
            with ``luau`` prints exactly what the original prints.

``dump``    Real bytecode from a game dump. Unpacks each file (raw, Zstd, RSB1,
            scrambled RSB1; Roblox opcode encoding is undone), runs each
            decompiler, and checks that the output exists and compiles again.
            Only counts are printed or saved. No script name or source text is
            printed, and nothing is sent anywhere.

Decompilers come from ``decompilers.json``. A decompiler whose binary is not in
``--bin`` is skipped, so the same file serves a cloud run with three tools and a
local run with ten.

Usage:
    python -I dev/bench/decompiler_bench.py corpus --bin BIN --luau-compile luau-compile
        --luau luau [--corpus DIR ...] [--opt 0,1,2] [--json out.json] [--md out.md]
    python -I dev/bench/decompiler_bench.py dump --bin BIN DUMP_FOLDER
        [--luau-compile luau-compile] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import luau_container  # noqa: E402

DEFAULT_SUFFIXES = {".bin", ".luac", ".luauc", ".bytecode"}
# Text that decompilers write in place of a function they could not rebuild.
FAILURE_MARKERS = re.compile(
    r"failed to decompile|decompil\w* (?:error|failed)|\[unluac error\]|"
    r"unsupported (?:opcode|instruction)|could not (?:decompile|lift)",
    re.IGNORECASE,
)


@dataclass
class Tool:
    name: str
    command: list[str]
    output: str  # stdout | file | fission-jsonl
    env: dict[str, str]
    ok_codes: set[int]
    note: str = ""


@dataclass
class Result:
    produced: bool = False
    parses: bool = False
    behaves: bool | None = None
    similarity: float | None = None
    partial: bool = False
    crashed: bool = False
    timed_out: bool = False
    seconds: float = 0.0


@dataclass
class Tally:
    total: int = 0
    produced: int = 0
    parses: int = 0
    behaves: int = 0
    behaves_checked: int = 0
    similarity: list[float] = field(default_factory=list)
    partial: int = 0
    crashed: int = 0
    timed_out: int = 0
    seconds: list[float] = field(default_factory=list)

    def add(self, r: Result) -> None:
        self.total += 1
        self.produced += r.produced
        self.parses += r.parses
        self.partial += r.partial
        self.crashed += r.crashed
        self.timed_out += r.timed_out
        self.seconds.append(r.seconds)
        if r.similarity is not None:
            self.similarity.append(r.similarity)
        if r.behaves is not None:
            self.behaves_checked += 1
            self.behaves += r.behaves

    def as_dict(self) -> dict:
        return {
            "total": self.total,
            "produced": self.produced,
            "parses": self.parses,
            "behaves": self.behaves,
            "behaves_checked": self.behaves_checked,
            "bytecode_similarity_mean": round(statistics.fmean(self.similarity), 4) if self.similarity else None,
            "partial": self.partial,
            "crashed": self.crashed,
            "timed_out": self.timed_out,
            "seconds_total": round(sum(self.seconds), 3),
            "seconds_median": round(statistics.median(self.seconds), 4) if self.seconds else 0.0,
        }


# --------------------------------------------------------------------------- tools


def _find_exe(bin_dir: Path, rel: str) -> Path | None:
    base = bin_dir / rel
    for cand in (base, base.with_name(base.name + ".exe")):
        if cand.is_file():
            return cand
    return None


def load_tools(config: Path, bin_dir: Path, only: set[str] | None) -> tuple[list[Tool], list[str]]:
    tools: list[Tool] = []
    missing: list[str] = []
    for entry in json.loads(config.read_text(encoding="utf-8")):
        name = entry["name"]
        if only and name not in only:
            continue
        exe = _find_exe(bin_dir, entry["exe"])
        if exe is None:
            missing.append(name)
            continue
        tools.append(
            Tool(
                name=name,
                command=[str(exe), *entry["args"]],
                output=entry.get("output", "stdout"),
                env={k: str(v) for k, v in entry.get("env", {}).items()},
                ok_codes=set(entry.get("ok_codes", [0])),
                note=entry.get("note", ""),
            )
        )
    return tools, missing


def run_tool(tool: Tool, src: Path, out: Path, timeout: float) -> Result:
    res = Result()
    cmd = [a.replace("{in}", str(src)).replace("{out}", str(out)) for a in tool.command]
    env = os.environ.copy()
    env.update(tool.env)
    started = time.perf_counter()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        res.timed_out = True
        res.seconds = timeout
        return res
    except OSError:
        res.crashed = True
        return res
    res.seconds = time.perf_counter() - started
    if proc.returncode not in tool.ok_codes:
        # Negative codes are signals; 101 is a Rust panic; 0xC0000005-style codes on Windows.
        res.crashed = proc.returncode < 0 or proc.returncode == 101 or proc.returncode > 255
        if out.exists():
            out.unlink()
        return res
    if tool.output == "stdout":
        out.write_bytes(proc.stdout)
    elif tool.output == "fission-jsonl":
        text = ""
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("status") == "success" and isinstance(rec.get("output"), str):
                text = rec["output"]
                break
        out.write_text(text, encoding="utf-8")
    if not out.exists():
        return res
    body = out.read_text(encoding="utf-8", errors="replace")
    res.produced = bool(body.strip())
    res.partial = bool(FAILURE_MARKERS.search(body))
    return res


def compiles(luau_compile: str | None, file: Path, timeout: float = 30.0) -> bool:
    if not luau_compile:
        return False
    try:
        proc = subprocess.run(
            [luau_compile, "--null", str(file)], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def opcode_histogram(data: bytes) -> dict[int, int]:
    hist: dict[int, int] = {}
    for off, count in luau_container.code_spans(data):
        i = 0
        while i < count:
            op = data[off + i * 4]
            hist[op] = hist.get(op, 0) + 1
            i += 2 if op in luau_container.AUX_OPS else 1
    return hist


def bytecode_similarity(luau_compile: str, original: bytes, out: Path, opt: int) -> float:
    """Recompile the output at the same -O level; overlap of the two opcode multisets (0..1)."""
    try:
        proc = subprocess.run([luau_compile, "--binary", f"-O{opt}", "-g1", str(out)],
                              capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
        a, b = opcode_histogram(original), opcode_histogram(proc.stdout)
    except (subprocess.TimeoutExpired, OSError, luau_container.DecodeError, IndexError):
        return 0.0
    common = sum(min(n, b.get(op, 0)) for op, n in a.items())
    return common / max(sum(a.values()), sum(b.values()), 1)


def run_script(luau: str, folder: Path, name: str, timeout: float) -> tuple[int, bytes] | None:
    try:
        proc = subprocess.run(
            [luau, name], cwd=folder, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return proc.returncode, proc.stdout


# --------------------------------------------------------------------------- corpus mode


def cmd_corpus(args: argparse.Namespace) -> int:
    tools, missing = load_tools(args.config, args.bin, set(args.only.split(",")) if args.only else None)
    if not tools:
        print("no decompiler binaries found in", args.bin, file=sys.stderr)
        return 2
    corpus_dirs = args.corpus or [HERE / "corpus"]
    sources: list[tuple[str, Path]] = []
    for d in corpus_dirs:
        for p in sorted(Path(d).glob("*.luau")):
            sources.append((Path(d).name, p))
    opts = [int(x) for x in args.opt.split(",")]
    work = Path(tempfile.mkdtemp(prefix="decompbench_"))
    compilers = [("v14", args.luau_compile)]
    if args.luau_compile_old:
        compilers.append((args.old_label, args.luau_compile_old))

    # 1. expected behaviour and bytecode
    cases = []  # (track, set, opt, name, bytecode path, expected)
    for set_name, src in sources:
        exp_dir = work / "expected" / set_name
        exp_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, exp_dir / src.name)
        expected = run_script(args.luau, exp_dir, src.name, args.run_timeout)
        if expected is None or expected[0] != 0:
            continue
        for track, comp in compilers:
            for o in opts:
                bc = work / "bytecode" / track / set_name / f"O{o}" / (src.stem + ".luauc")
                bc.parent.mkdir(parents=True, exist_ok=True)
                proc = subprocess.run([comp, "--binary", f"-O{o}", "-g1", str(src)], capture_output=True)
                if proc.returncode != 0 or not proc.stdout or proc.stdout[0] == 0:
                    continue
                bc.write_bytes(proc.stdout)
                cases.append((track, set_name, o, src.name, bc, expected))
    versions = sorted({c[4].read_bytes()[0] for c in cases})
    print(f"{len(sources)} sources, {len(cases)} bytecode cases, bytecode versions {versions}", file=sys.stderr)

    # 2. decompile, recompile, run
    def one(tool: Tool, case) -> tuple[str, str, Result]:
        track, set_name, o, name, bc, expected = case
        run_dir = work / "out" / tool.name / track / set_name / f"O{o}"
        run_dir.mkdir(parents=True, exist_ok=True)
        out = run_dir / name
        r = run_tool(tool, bc, out, args.timeout)
        if r.produced:
            r.parses = compiles(args.luau_compile, out)
            if r.parses:
                r.similarity = bytecode_similarity(args.luau_compile, bc.read_bytes(), out, o)
                got = run_script(args.luau, run_dir, name, args.run_timeout)
                r.behaves = got is not None and got == expected
            else:
                r.behaves = False
                r.similarity = 0.0
        else:
            r.behaves = False
            r.similarity = 0.0
        return track, set_name, r

    report: dict = {"mode": "corpus", "versions": versions, "missing": missing, "tools": {}}
    for tool in tools:
        tallies: dict[str, Tally] = {}
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for track, set_name, r in pool.map(lambda c: one(tool, c), cases):
                for key in ("all", track, f"{track}/{set_name}"):
                    tallies.setdefault(key, Tally()).add(r)
        report["tools"][tool.name] = {
            "note": tool.note,
            "wall_seconds": round(time.perf_counter() - started, 2),
            **{k: t.as_dict() for k, t in sorted(tallies.items())},
        }
        a = tallies.get("all", Tally())
        print(f"  {tool.name:18} produced {a.produced}/{a.total}  parses {a.parses}  behaves {a.behaves}",
              file=sys.stderr)

    if args.keep:
        print("work folder kept:", work, file=sys.stderr)
    else:
        shutil.rmtree(work, ignore_errors=True)
    write_outputs(report, args, [t for t, _ in compilers])
    return 0


# --------------------------------------------------------------------------- dump mode


def collect(paths: list[Path], all_files: bool) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            out.extend(f for f in sorted(p.rglob("*")) if f.is_file() and (all_files or f.suffix.lower() in DEFAULT_SUFFIXES))
    return out


def cmd_dump(args: argparse.Namespace) -> int:
    tools, missing = load_tools(args.config, args.bin, set(args.only.split(",")) if args.only else None)
    if not tools:
        print("no decompiler binaries found in", args.bin, file=sys.stderr)
        return 2
    files = collect(args.paths, args.all_files)
    work = Path(tempfile.mkdtemp(prefix="decompbench_dump_"))
    inputs: list[Path] = []
    unpack = {"files": len(files), "unreadable": 0, "containers": {}, "encodings": {}, "versions": {}}
    for i, f in enumerate(files):
        try:
            data, container, enc = luau_container.to_plain(f.read_bytes(), args.encoding)
        except (luau_container.DecodeError, luau_container.ZstdUnavailable, OSError):
            unpack["unreadable"] += 1
            continue
        for key, val in (("containers", container), ("encodings", enc), ("versions", str(data[0]))):
            unpack[key][val] = unpack[key].get(val, 0) + 1
        p = work / "in" / f"{i:06d}.luauc"  # numbered: no script names leave this folder
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        inputs.append(p)
    print(f"{len(files)} files, {len(inputs)} readable; versions {unpack['versions']}; "
          f"encodings {unpack['encodings']}", file=sys.stderr)

    report: dict = {"mode": "dump", "unpack": unpack, "missing": missing, "tools": {}}
    for tool in tools:
        out_dir = work / "out" / tool.name
        out_dir.mkdir(parents=True, exist_ok=True)

        def one(p: Path) -> Result:
            out = out_dir / (p.stem + ".luau")
            r = run_tool(tool, p, out, args.timeout)
            if r.produced and args.luau_compile:
                r.parses = compiles(args.luau_compile, out)
            if out.exists() and not args.keep:
                out.unlink()
            return r

        tally = Tally()
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for r in pool.map(one, inputs):
                tally.add(r)
        report["tools"][tool.name] = {"note": tool.note, "wall_seconds": round(time.perf_counter() - started, 2),
                                      "all": tally.as_dict()}
        print(f"  {tool.name:18} produced {tally.produced}/{tally.total}  parses {tally.parses}  "
              f"crashed {tally.crashed}  timeouts {tally.timed_out}", file=sys.stderr)
    if args.keep:
        print("work folder kept (holds decompiled source):", work, file=sys.stderr)
    else:
        shutil.rmtree(work, ignore_errors=True)
    write_outputs(report, args, ["all"])
    return 0


# --------------------------------------------------------------------------- output


def pct(n: int, d: int) -> str:
    return f"{100.0 * n / d:.1f}%" if d else "-"


def markdown(report: dict, tracks: list[str]) -> str:
    lines = []
    mode = report["mode"]
    for track in tracks if mode == "corpus" else ["all"]:
        rows = []
        for name, data in report["tools"].items():
            t = data.get(track)
            if not t:
                continue
            rows.append((name, t, data["wall_seconds"]))
        if not rows:
            continue
        key = (lambda r: (r[1]["behaves"], r[1]["parses"], r[1]["produced"])) if mode == "corpus" else \
              (lambda r: (r[1]["parses"], r[1]["produced"]))
        rows.sort(key=key, reverse=True)
        lines.append(f"### {track}" if mode == "corpus" else "### dump")
        head = "| decompiler | output | compiles again |" + (" same behaviour | bytecode match |" if mode == "corpus" else "") + \
               " with failure marker | crash | timeout | median s | total s |"
        lines.append(head)
        lines.append("|" + "|".join(["---"] * (head.count("|") - 1)) + "|")
        for name, t, _wall in rows:
            n = t["total"]
            cells = [name, pct(t["produced"], n), pct(t["parses"], n)]
            if mode == "corpus":
                cells.append(pct(t["behaves"], n))
                sim = t.get("bytecode_similarity_mean")
                cells.append("-" if sim is None else f"{100 * sim:.1f}%")
            cells += [str(t["partial"]), str(t["crashed"]), str(t["timed_out"]),
                      f"{t['seconds_median']:.3f}", f"{t['seconds_total']:.1f}"]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append(f"\n{rows[0][1]['total']} inputs per decompiler.\n")
    if report.get("missing"):
        lines.append("Not run (binary not found): " + ", ".join(report["missing"]))
    return "\n".join(lines) + "\n"


def write_outputs(report: dict, args: argparse.Namespace, tracks: list[str]) -> None:
    md = markdown(report, tracks)
    print(md)
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")
    if args.md:
        Path(args.md).write_text(md, encoding="utf-8")


def cmd_merge(args: argparse.Namespace) -> int:
    """Join corpus reports made with --only into one table (used by CI)."""
    merged: dict = {"mode": "corpus", "versions": None, "missing": [], "tools": {}}
    tracks: list[str] = []
    for path in args.reports:
        rep = json.loads(Path(path).read_text(encoding="utf-8"))
        merged["mode"] = rep.get("mode", "corpus")
        merged["versions"] = merged["versions"] or rep.get("versions")
        merged["tools"].update(rep.get("tools", {}))
        for data in rep.get("tools", {}).values():
            for key in data:
                if key not in ("note", "wall_seconds", "all") and "/" not in key and key not in tracks:
                    tracks.append(key)
    names = [e["name"] for e in json.loads(Path(args.config).read_text(encoding="utf-8"))]
    merged["missing"] = [n for n in names if n not in merged["tools"]]
    write_outputs(merged, args, tracks or ["all"])
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="mode", required=True)
    for name in ("corpus", "dump"):
        sp = sub.add_parser(name)
        sp.add_argument("--bin", type=Path, required=True, help="folder with the decompiler binaries")
        sp.add_argument("--config", type=Path, default=HERE / "decompilers.json")
        sp.add_argument("--only", help="comma-separated decompiler names")
        sp.add_argument("--luau-compile", help="luau-compile binary (used to check that output compiles)")
        sp.add_argument("--timeout", type=float, default=30.0, help="seconds per decompile")
        sp.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1))
        sp.add_argument("--json")
        sp.add_argument("--md")
        sp.add_argument("--keep", action="store_true", help="keep the temporary work folder")
    c = sub.choices["corpus"]
    c.add_argument("--luau", required=True, help="luau runtime binary")
    c.add_argument("--corpus", type=Path, action="append", help="folder of .luau sources (repeatable)")
    c.add_argument("--opt", default="0,1,2")
    c.add_argument("--luau-compile-old", help="an older luau-compile for a second, older bytecode track")
    c.add_argument("--old-label", default="v6")
    c.add_argument("--run-timeout", type=float, default=20.0)
    d = sub.choices["dump"]
    d.add_argument("paths", type=Path, nargs="+")
    d.add_argument("--all-files", action="store_true", help="take every file, not only .bin/.luac/.luauc/.bytecode")
    d.add_argument("--encoding", choices=["auto", "plain", "roblox"], default="auto")
    m = sub.add_parser("merge", help="join JSON reports made with --only")
    m.add_argument("reports", nargs="+")
    m.add_argument("--config", type=Path, default=HERE / "decompilers.json")
    m.add_argument("--json")
    m.add_argument("--md")
    args = ap.parse_args(argv)
    if args.mode == "merge":
        return cmd_merge(args)
    for name in ("luau", "luau_compile", "luau_compile_old"):
        value = getattr(args, name, None)
        if value and (Path(value).parent != Path(".") or Path(value).exists()):
            setattr(args, name, str(Path(value).resolve()))  # scripts run in other folders
    if args.mode == "corpus" and not args.luau_compile:
        ap.error("corpus mode needs --luau-compile")
    return cmd_corpus(args) if args.mode == "corpus" else cmd_dump(args)


if __name__ == "__main__":
    sys.exit(main())
