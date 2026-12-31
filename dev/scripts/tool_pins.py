"""Weekly check: do newer Fission, Tovek or Sunberry commits make the ensemble better?

Used by .github/workflows/tool-pins.yml, one command per job:

    resolve   compare dev/bench/ci/tool_pins.txt with each repo's newest commit
    measure   score the ensemble with the pinned tools, then swap in one newer tool at a time
              and keep it only if the ensemble gets better
    propose   write the kept commits into tool_pins.txt and the pull request text

``measure`` runs unreviewed third-party programs, so ``propose`` (the job that may write)
takes the commits from ``resolve`` and only tool names and whole numbers from ``measure``.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PINS = ROOT / "dev/bench/ci/tool_pins.txt"
TRUST = "sunberry,tovek,fission,unluac"
SHA = re.compile(r"[0-9a-f]{40}")
# Two runs on the same tools have differed by 2 functions (decompiler timeouts), so less is noise.
NOISE = 2
CORPORA = {
    "bench": ["--corpus", "dev/bench/corpus", "--corpus", "conformance", "--timeout", "10"],
    "roblox": ["--static-corpus", "Roblox scripts", "--static-corpus", "dev/tests/fixtures/blink",
               "--static-corpus", "dev/tests/fixtures/zap", "--timeout", "60"],
}  # fmt: skip


def read_pins(text: str) -> dict[str, tuple[str, str]]:
    rows = (line.split() for line in text.splitlines() if line.strip() and not line.startswith("#"))
    return {name: (repo, sha) for name, repo, sha in rows}


def resolve(pins: dict[str, tuple[str, str]]) -> dict[str, str]:
    """Tools whose default branch has moved past the pin, with the newest commit."""
    newer = {}
    for name, (repo, sha) in pins.items():
        out = subprocess.run(["git", "ls-remote", f"https://github.com/{repo}.git", "HEAD"],
                             check=True, capture_output=True, text=True, timeout=60).stdout  # fmt: skip
        head = out.split()[0] if out.split() else ""
        if not SHA.fullmatch(head):
            raise SystemExit(f"{repo}: no commit found for HEAD")
        if head != sha:
            newer[name] = head
    return newer


def score(bins: dict[str, Path], work: Path) -> dict[str, dict[str, int]]:
    """Exact functions per tool and for the ensemble, on the bench and on Roblox code."""
    work.mkdir(parents=True)
    bin_dir = work / "bin"
    bin_dir.mkdir()
    for name, folder in bins.items():
        (bin_dir / name).symlink_to(folder.resolve(), target_is_directory=True)
    result = {}
    for corpus, options in CORPORA.items():
        out = work / f"{corpus}.json"
        subprocess.run([sys.executable, "-I", "dev/scripts/roundtrip_bench.py", "--bench-dir", "dev/bench",
                        "--bin", str(bin_dir), "--luau", str(bin_dir / "luau/luau"),
                        "--luau-compile", str(bin_dir / "luau/luau-compile"), "--only", TRUST, *options,
                        "--run-timeout", "5", "--jobs", "4", "--json", str(out)],
                       cwd=ROOT, check=True, stdout=subprocess.DEVNULL)  # fmt: skip
        data = json.loads(out.read_text("utf-8"))
        row = {name: counts["functionsExact"] for name, counts in data["rows"].items()}
        row["total"] = data["totals"]["fn:total"]
        row["behaves"] = data["rows"]["ensemble"]["behaves"]
        result[corpus] = row
    return result


def better(old: dict[str, dict[str, int]], new: dict[str, dict[str, int]]) -> bool:
    """More exact functions than noise explains, no corpus clearly worse, no script newly misbehaving."""
    gains = [new[c]["ensemble"] - old[c]["ensemble"] for c in CORPORA]
    return sum(gains) > NOISE and min(gains) >= -NOISE and new["bench"]["behaves"] >= old["bench"]["behaves"]


def measure(newer: dict[str, str], pinned: Path, newest: Path, work: Path) -> dict:
    bins = {folder.name: folder for folder in sorted(pinned.iterdir()) if folder.is_dir()}
    missing = {"luau", *TRUST.split(",")} - bins.keys()
    if missing:
        raise SystemExit(f"pinned tools did not build: {', '.join(sorted(missing))}")
    current = score(bins, work / "pinned")
    steps = [{"tool": "", "kept": 1, "scores": current}]
    for tool in newer:
        if not (newest / tool).is_dir():
            print(f"{tool}: the newest commit did not build, the pin stays", file=sys.stderr)
            continue
        trial = {**bins, tool: newest / tool}
        scores = score(trial, work / tool)
        kept = better(current, scores)
        steps.append({"tool": tool, "kept": int(kept), "scores": scores})
        if kept:
            bins, current = trial, scores
    return {"steps": steps}


def table(steps: list[dict], newer: dict[str, str]) -> str:
    cols = [(corpus, name) for corpus in CORPORA for name in ("sunberry", "tovek", "fission", "ensemble")]
    lines = ["| tools | " + " | ".join(f"{c} {n}" for c, n in cols) + " | bench scripts that behave | result |",
             "|---" * (len(cols) + 3) + "|"]  # fmt: skip
    for step in steps:
        tool, scores = step["tool"], step["scores"]
        if tool and tool not in newer:
            raise SystemExit("measured a tool that was not resolved")
        cells = [f"{int(scores[c][n])}/{int(scores[c]['total'])}" for c, n in cols]
        label = f"{tool} {newer[tool][:8]}" if tool else "pinned"
        result = ("kept" if step["kept"] else "not better") if tool else "baseline"
        lines.append(f"| {label} | " + " | ".join(cells) + f" | {int(scores['bench']['behaves'])} | {result} |")
    return "\n".join(lines) + "\n"


def propose(text: str, newer: dict[str, str], steps: list[dict], run_url: str) -> tuple[str, str, str]:
    """New tool_pins.txt, pull request title and body. Empty strings when nothing is kept."""
    numbers = table(steps, newer)
    kept = [step["tool"] for step in steps if step["tool"] and step["kept"]]
    if not kept:
        return "", "", ""
    pins = read_pins(text)
    links = []
    for tool in kept:
        repo, old = pins[tool]
        new = newer[tool]
        if not SHA.fullmatch(new):
            raise SystemExit("not a commit hash")
        text = text.replace(f"{tool} {repo} {old}", f"{tool} {repo} {new}")
        links.append(f"- {tool}: https://github.com/{repo}/compare/{old}...{new}")
    title = "Bench: newer " + ", ".join(f"{tool} {newer[tool][:8]}" for tool in kept)
    body = "\n".join([
        "The weekly tool check measured more exact functions in the ensemble with these commits.",
        "Each row below keeps the newer tools of the rows above it that were kept.", "", numbers,
        "Changes in the tools:", *links, "", f"Run: {run_url}", "",
        "GitHub holds the checks of a pull request opened by Actions until someone approves them on this page.",
    ])  # fmt: skip
    return text, title, body


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("resolve", "measure", "propose"))
    ap.add_argument("--newer", default="{}", help="JSON printed by resolve")
    ap.add_argument("--measured", default="{}", help="JSON printed by measure")
    ap.add_argument("--pinned", type=Path, help="folder with the pinned builds")
    ap.add_argument("--newest", type=Path, help="folder with the newer builds")
    ap.add_argument("--work", type=Path, help="new folder for the measurements")
    ap.add_argument("--run-url", default="")
    ap.add_argument("--title-file", type=Path)
    ap.add_argument("--body-file", type=Path)
    args = ap.parse_args()
    newer = json.loads(args.newer)
    if args.command == "resolve":
        print(json.dumps(resolve(read_pins(PINS.read_text("utf-8")))))
    elif args.command == "measure":
        result = measure(newer, args.pinned, args.newest, args.work)
        print(table(result["steps"], newer), file=sys.stderr)
        print(json.dumps(result))
    else:
        text, title, body = propose(PINS.read_text("utf-8"), newer, json.loads(args.measured)["steps"], args.run_url)
        if text:
            PINS.write_text(text, "utf-8", newline="\n")
            args.title_file.write_text(title, "utf-8")
            args.body_file.write_text(body, "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
