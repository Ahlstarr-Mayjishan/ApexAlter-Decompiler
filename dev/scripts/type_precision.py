"""How often the polisher's inferred parameter types (``--polish --annotate-types``) are right.

Ground truth is what the parameters hold at run time: every corpus file is run once with each
function instrumented to record ``typeof`` of its parameters, and each ``-- @inferred-params``
type is checked against what was seen there. Only parameters that were called count.

Usage:
    python -I dev/scripts/type_precision.py --polish-bin potassium-rojo-tui.exe --luau luau \\
        --corpus dev/bench/corpus [--corpus conformance] [--json out.json]

Plain Luau corpora have no Roblox objects, so Roblox API types (``Instance``, ``RemoteEvent``)
are counted as wrong when the parameter held something else and are not checked otherwise.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import luau_roundtrip as rt  # noqa: E402

PRELUDE = (
    "local __tp_seen = {}\n"
    "local function __tp(line, ...)\n"
    "\tfor i = 1, select('#', ...) do\n"
    "\t\tlocal key = line .. ':' .. i .. ':' .. typeof((select(i, ...)))\n"
    "\t\tif not __tp_seen[key] then __tp_seen[key] = true; print('@@TP ' .. key) end\n"
    "\tend\n"
    "end\n"
)


def _params(text: str, open_paren: int) -> tuple[list[str], int] | None:
    """Parameter names of the list that opens at ``open_paren`` and the offset after its ``)``."""
    depth, k = 0, open_paren
    while k < len(text):
        if text[k] == "(":
            depth += 1
        elif text[k] == ")":
            depth -= 1
            if depth == 0:
                break
        k += 1
    else:
        return None
    names = []
    for part in text[open_paren + 1 : k].split(","):
        name = part.split(":", 1)[0].strip()
        if name and name != "...":
            names.append(name)
    return names, k + 1


def instrument(text: str) -> tuple[str, dict[int, list[str]]] | None:
    """The source with a ``__tp(line, params...)`` call at the top of each function, and params by line."""
    spans = rt.function_spans(text)
    if spans is None:
        return None
    inserts, by_line = [], {}
    for start, _ in spans:
        got = _params(text, start)
        if got is None:
            continue
        names, after = got
        line = text.count("\n", 0, start) + 1
        if not names or re.match(r"\s*:", text[after:]):  # a return type follows: skip, keeps this simple
            continue
        by_line[line] = names
        inserts.append((after, f" __tp({line}, {', '.join(names)});"))
    out = text
    for at, code in sorted(inserts, reverse=True):
        out = out[:at] + code + out[at:]
    return PRELUDE + out, by_line


def annotations(polished: str) -> dict[int, dict[str, str]]:
    """``-- @inferred-params`` types by the original line of the function they annotate."""
    out, inserted, pending = {}, 0, None
    for n, line in enumerate(polished.split("\n"), start=1):
        stripped = line.strip()
        if stripped.startswith("-- @inferred-params ") or stripped.startswith("-- @inferred-locals "):
            inserted += 1
            if stripped.startswith("-- @inferred-params "):
                pending = stripped[len("-- @inferred-params ") :]
            continue
        if pending is not None:
            types = {}
            for item in _split_top(pending):
                name, _, ty = item.partition(":")
                types[name.strip()] = ty.strip()
            out[n - inserted] = types
            pending = None
    return out


def _split_top(text: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in text:
        depth += ch in "({["
        depth -= ch in ")}]"
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return [p for p in [*parts, cur] if p.strip()]


def kind(inferred: str) -> str:
    """The runtime ``typeof`` an inferred type promises."""
    t = inferred.strip()
    if t in ("number", "string", "boolean"):
        return t
    if t.startswith("(") and "->" in t:
        return "function"
    if t.startswith("{") or t.startswith("Instance &"):
        return "table-like"
    return "roblox"  # Instance, RemoteEvent, API types


def verdict(inferred: str, seen: set[str]) -> str:
    want = kind(inferred)
    values = seen - {"nil"}
    if not values:
        return "only nil"
    if want == "table-like":
        ok = values <= {"table", "userdata", "Instance"}
    elif want == "roblox":
        ok = values <= {"Instance", "userdata"}
    else:
        ok = values == {want}
    return "right" if ok else "wrong"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--polish-bin", required=True)
    ap.add_argument("--luau", required=True)
    ap.add_argument("--corpus", type=Path, action="append", required=True)
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args(argv)
    work = Path(tempfile.mkdtemp(prefix="typeprec_"))
    totals: Counter = Counter()
    files = []
    (work / "in").mkdir()
    for f in (f for d in args.corpus for f in sorted(d.glob("*.luau"))):
        try:
            f.read_bytes().decode("utf-8")
        except UnicodeDecodeError:  # the polisher reads UTF-8 only
            totals["notUtf8"] += 1
            continue
        files.append(f)
        shutil.copy(f, work / "in" / f"{f.parent.name}__{f.name}")
    proc = subprocess.run([args.polish_bin, "--polish", str(work / "in"), "--out", str(work / "out"), "--annotate-types"],
                          capture_output=True, text=True, timeout=600)  # fmt: skip
    if proc.returncode != 0:
        print(proc.stdout, proc.stderr, file=sys.stderr)
        return 1
    by_type: dict[str, Counter] = {}
    wrong: list[str] = []
    for f in files:
        key = f"{f.parent.name}__{f.name}"
        text = f.read_text("utf-8", errors="surrogateescape")
        polished_path = work / "out" / key
        if not polished_path.is_file():  # the polisher writes only files it changed
            totals["filesUnchanged"] += 1
            continue
        notes = annotations(polished_path.read_text("utf-8", errors="surrogateescape"))
        totals["annotated"] += sum(len(v) for v in notes.values())
        inst = instrument(text)
        if inst is None:
            totals["notInstrumented"] += 1
            continue
        code, by_line = inst
        run = work / "run" / key
        run.mkdir(parents=True)
        (run / f.name).write_text(code, "utf-8", errors="surrogateescape")
        try:
            proc = subprocess.run([args.luau, f.name], cwd=run, capture_output=True, text=True, timeout=args.timeout)
        except subprocess.TimeoutExpired:
            totals["runTimeout"] += 1
            continue
        seen: dict[tuple[int, int], set[str]] = {}
        for line in proc.stdout.splitlines():
            if line.startswith("@@TP "):
                ln, i, ty = line[5:].split(":", 2)
                seen.setdefault((int(ln), int(i)), set()).add(ty)
        for ln, types in notes.items():
            names = by_line.get(ln)
            for name, ty in types.items():
                if not names or name not in names:
                    totals["notMatched"] += 1
                    continue
                observed = seen.get((ln, names.index(name) + 1))
                if not observed:
                    totals["notCalled"] += 1
                    continue
                v = verdict(ty, observed)
                totals[v] += 1
                by_type.setdefault(kind(ty), Counter())[v] += 1
                if v == "wrong" and len(wrong) < 200:
                    wrong.append(f"- {key}:{ln} {name}: inferred {ty}, held {', '.join(sorted(observed))}")
    checked = totals["right"] + totals["wrong"]
    precision = totals["right"] / checked if checked else 0.0
    lines = [
        f"inferred parameter types: {totals['annotated']}, checked at run time: {checked}, right {totals['right']}, "
        f"wrong {totals['wrong']}, precision {precision:.3f}; only nil {totals['only nil']}, never called "
        f"{totals['notCalled']}, not matched to a parameter {totals['notMatched']}",
        "by kind: " + "; ".join(f"{k} right {c['right']} wrong {c['wrong']}" for k, c in sorted(by_type.items())),
        *wrong,
    ]
    print("\n".join(lines))
    if args.json:
        args.json.write_text(json.dumps({"totals": totals, "byKind": by_type, "precision": precision, "wrong": wrong},
                                        indent=1), "utf-8")  # fmt: skip
    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
