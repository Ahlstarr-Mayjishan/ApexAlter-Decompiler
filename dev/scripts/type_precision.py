"""How often the polisher's inferred parameter types (``--polish --annotate-types``) are right.

Ground truth is what the parameters hold at run time: every corpus file is run once with each
function instrumented to record ``typeof`` (or the mocked Roblox class/datatype) of its
parameters, and each ``-- @inferred-params`` type is checked against what was seen at that
parameter slot. Parameters renamed by the polisher are matched by 1-based slot index.

Usage:
    python -I dev/scripts/type_precision.py --polish-bin potassium-rojo-tui.exe --luau luau \\
        --corpus dev/bench/corpus [--corpus conformance] \\
        [--roblox-corpus dev/tests/fixtures/roblox_types] [--json out.json]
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
API_TXT = HERE.parent / "src" / "decompile_polish" / "roblox_api.txt"
sys.path.insert(0, str(HERE))
import luau_roundtrip as rt  # noqa: E402

PRELUDE = (
    "local __tp_seen = {}\n"
    "local function __tp_of(v)\n"
    "\tif type(v) == 'table' then\n"
    "\t\tlocal tag = rawget(v, '__tp_type')\n"
    "\t\tif type(tag) == 'string' then return tag end\n"
    "\tend\n"
    "\treturn typeof(v)\n"
    "end\n"
    "local function __tp(line, ...)\n"
    "\tfor i = 1, select('#', ...) do\n"
    "\t\tlocal key = line .. ':' .. i .. ':' .. __tp_of((select(i, ...)))\n"
    "\t\tif not __tp_seen[key] then __tp_seen[key] = true; print('@@TP ' .. key) end\n"
    "\tend\n"
    "end\n"
)

ROBLOX_MOCK_PRELUDE = r"""
local function __rbx_signal(owner, eventName)
	local listeners = {}
	local sig = { __tp_type = "RBXScriptSignal" }
	function sig:Connect(fn)
		table.insert(listeners, fn)
		return { __tp_type = "RBXScriptConnection", Connected = true, Disconnect = function(c) c.Connected = false end }
	end
	sig.Once = sig.Connect
	sig.ConnectParallel = sig.Connect
	function sig:Fire(...)
		for _, fn in ipairs(listeners) do fn(...) end
	end
	function sig:Wait()
		if eventName == "CharacterAdded" then return Instance.new("Model") end
		if eventName == "PlayerAdded" then return Instance.new("Player") end
		if eventName == "Touched" then return Instance.new("Part") end
		return 0.016
	end
	return sig
end

Vector3 = {
	new = function(x, y, z) return { __tp_type = "Vector3", X = x or 0, Y = y or 0, Z = z or 0, Magnitude = 1 } end,
	zero = { __tp_type = "Vector3", X = 0, Y = 0, Z = 0, Magnitude = 0 },
}
CFrame = {
	new = function(x, y, z) return { __tp_type = "CFrame", Position = Vector3.new(x, y, z) } end,
}
Color3 = {
	new = function(r, g, b) return { __tp_type = "Color3", R = r or 0, G = g or 0, B = b or 0 } end,
	fromRGB = function(r, g, b) return { __tp_type = "Color3", R = r or 0, G = g or 0, B = b or 0 } end,
}
UDim2 = {
	new = function(sx, ox, sy, oy) return { __tp_type = "UDim2", X = sx or 0, Y = sy or 0 } end,
}
Enum = setmetatable({}, {
	__index = function(t, enumName)
		local e = setmetatable({}, {
			__index = function(et, itemName)
				local item = { __tp_type = "EnumItem:" .. enumName, Name = itemName, EnumType = enumName }
				rawset(et, itemName, item)
				return item
			end,
		})
		rawset(t, enumName, e)
		return e
	end,
})

Instance = {}
function Instance.new(className, parent)
	local children = {}
	local attrs = {}
	local signals = {}
	local obj = { __tp_type = "Instance:" .. className, ClassName = className, Name = className, Parent = parent }
	if className == "Part" or className == "MeshPart" then
		obj.Position = Vector3.new(0, 5, 0)
		obj.CFrame = CFrame.new(0, 5, 0)
	elseif className == "Players" then
		obj.LocalPlayer = Instance.new("Player")
	elseif className == "Workspace" then
		obj.CurrentCamera = Instance.new("Camera")
	end
	function obj:WaitForChild(n)
		return children[n] or Instance.new("Folder", obj)
	end
	function obj:FindFirstChild(n)
		return children[n]
	end
	function obj:FindFirstChildOfClass(c)
		return Instance.new(c, obj)
	end
	obj.FindFirstChildWhichIsA = obj.FindFirstChildOfClass
	function obj:GetChildren() return {} end
	function obj:GetDescendants() return {} end
	function obj:Clone() return Instance.new(className) end
	function obj:Destroy() obj.Parent = nil end
	function obj:IsA(c) return c == className or c == "Instance" end
	function obj:GetAttribute(k) return attrs[k] end
	function obj:SetAttribute(k, v) attrs[k] = v end
	function obj:FireServer(...) return nil end
	function obj:FireClient(...) return nil end
	function obj:FireAllClients(...) return nil end
	function obj:InvokeServer(...) return true end
	function obj:GetService(svc)
		if not children[svc] then children[svc] = Instance.new(svc, obj) end
		return children[svc]
	end
	setmetatable(obj, {
		__index = function(_, k)
			if not signals[k] then signals[k] = __rbx_signal(obj, k) end
			return signals[k]
		end,
		__newindex = function(t, k, v)
			rawset(t, k, v)
			if type(v) == "table" and rawget(v, "ClassName") then children[k] = v end
		end,
	})
	if parent and type(parent) == "table" then rawset(parent, obj.Name, obj) end
	return obj
end

game = Instance.new("DataModel")
workspace = game:GetService("Workspace")
Workspace = workspace
script = Instance.new("LocalScript")
""".lstrip()


def load_class_parents(api_path: Path = API_TXT) -> dict[str, str | None]:
    """Map each Roblox class name in ``roblox_api.txt`` to its superclass (or None at root)."""
    parents: dict[str, str | None] = {}
    if not api_path.is_file():
        return parents
    for line in api_path.read_text("utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "C":
            parents[parts[1]] = None if parts[2] == "<<<ROOT>>>" else parts[2]
    return parents


CLASS_PARENTS = load_class_parents()


def is_subclass(actual: str, expected: str, parents: dict[str, str | None] = CLASS_PARENTS) -> bool:
    cur: str | None = actual
    seen = set()
    while cur is not None and cur not in seen:
        if cur == expected:
            return True
        seen.add(cur)
        cur = parents.get(cur)
    return expected == "Instance" and actual in parents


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


def instrument(text: str, roblox_mock: bool = False) -> tuple[str, dict[int, list[str]]] | None:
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
    head = (ROBLOX_MOCK_PRELUDE + PRELUDE) if roblox_mock else PRELUDE
    return head + out, by_line


def _line_param_names(line_text: str) -> list[str] | None:
    """Extract parameter names from the first ``function ...(...)`` on ``line_text``."""
    m = re.search(r"\bfunction\b[^(]*\(", line_text)
    if not m:
        return None
    got = _params(line_text, m.end() - 1)
    if got is None:
        return None
    names, _ = got
    return [n for n in names if n != "self"]


def annotations(polished: str) -> dict[int, list[tuple[int | None, str, str]]]:
    """``-- @inferred-params`` entries ``(1-based slot or None, name, type)`` by original function line."""
    out: dict[int, list[tuple[int | None, str, str]]] = {}
    inserted, pending = 0, None
    for n, line in enumerate(polished.split("\n"), start=1):
        stripped = line.strip()
        if stripped.startswith("-- @inferred-params ") or stripped.startswith("-- @inferred-locals "):
            inserted += 1
            if stripped.startswith("-- @inferred-params "):
                pending = stripped[len("-- @inferred-params ") :]
            continue
        if pending is not None:
            header_names = _line_param_names(line)
            entries: list[tuple[int | None, str, str]] = []
            for item in _split_top(pending):
                name, _, ty = item.partition(":")
                pname, pty = name.strip(), ty.strip()
                slot = (header_names.index(pname) + 1) if (header_names and pname in header_names) else None
                entries.append((slot, pname, pty))
            out[n - inserted] = entries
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
    """Category bucket of an inferred type for summary reporting."""
    t = inferred.strip().rstrip("?").strip()
    if t in ("number", "string", "boolean", "buffer"):
        return t
    if t.startswith("(") and "->" in t:
        return "function"
    if t.startswith("Instance &"):
        return "roblox-instance"
    if t.startswith("{"):
        return "table-like"
    if t.startswith("Enum."):
        return "roblox-enum"
    if t in CLASS_PARENTS or t == "Instance":
        return "roblox-instance"
    return "roblox-datatype"


def _matches_one(base_type: str, observed_tag: str) -> bool:
    if base_type in ("number", "string", "boolean", "buffer"):
        return observed_tag == base_type
    if base_type.startswith("(") and "->" in base_type:
        return observed_tag == "function"
    if base_type.startswith("Instance &"):
        if observed_tag in ("Instance", "userdata"):
            return True
        return observed_tag.startswith("Instance:")
    if base_type.startswith("{"):
        return (
            observed_tag in ("table", "userdata", "Instance")
            or observed_tag.startswith("Instance:")
            or observed_tag in ("Vector3", "CFrame", "Color3", "UDim2", "Vector2", "Rect", "Ray")
        )
    if base_type.startswith("Enum."):
        want_enum = base_type.split(".", 1)[1]
        return observed_tag in ("EnumItem", "userdata", f"EnumItem:{want_enum}")
    if base_type in CLASS_PARENTS or base_type == "Instance":
        if observed_tag in ("Instance", "userdata"):
            return True
        if observed_tag.startswith("Instance:"):
            actual_cls = observed_tag.split(":", 1)[1]
            return is_subclass(actual_cls, base_type)
        return False
    # Roblox structs/datatypes (Vector3, CFrame, Color3, UDim2, RBXScriptSignal, ...)
    return observed_tag in (base_type, "userdata")


def verdict(inferred: str, seen: set[str]) -> str:
    base_type = inferred.strip().rstrip("?").strip()
    values = seen - {"nil"}
    if not values:
        return "only nil"
    ok = all(_matches_one(base_type, v) for v in values)
    return "right" if ok else "wrong"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--polish-bin", required=True)
    ap.add_argument("--luau", required=True)
    ap.add_argument("--corpus", type=Path, action="append", default=[])
    ap.add_argument("--roblox-corpus", type=Path, action="append", default=[])
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args(argv)
    if not args.corpus and not args.roblox_corpus:
        ap.error("at least one --corpus or --roblox-corpus is required")
    work = Path(tempfile.mkdtemp(prefix="typeprec_"))
    totals: Counter = Counter()
    files: list[tuple[Path, bool]] = []
    (work / "in").mkdir()
    sources = [(d, False) for d in args.corpus] + [(d, True) for d in args.roblox_corpus]
    for idx_dir, (d, is_rbx) in enumerate(sources):
        for f in sorted(d.glob("*.luau")):
            try:
                f.read_bytes().decode("utf-8")
            except UnicodeDecodeError:  # the polisher reads UTF-8 only
                totals["notUtf8"] += 1
                continue
            key = f"{idx_dir}_{f.parent.name}__{f.name}"
            files.append((f, is_rbx, key))
            shutil.copy(f, work / "in" / key)
    proc = subprocess.run([args.polish_bin, "--polish", str(work / "in"), "--out", str(work / "out"), "--annotate-types"],
                          capture_output=True, text=True, timeout=600)  # fmt: skip
    if proc.returncode != 0:
        print(proc.stdout, proc.stderr, file=sys.stderr)
        shutil.rmtree(work, ignore_errors=True)
        return 1
    by_type: dict[str, Counter] = {}
    wrong: list[str] = []
    for f, is_rbx, key in files:
        text = f.read_text("utf-8", errors="surrogateescape")
        polished_path = work / "out" / key
        if not polished_path.is_file():  # the polisher writes only files it changed
            totals["filesUnchanged"] += 1
            continue
        notes = annotations(polished_path.read_text("utf-8", errors="surrogateescape"))
        totals["annotated"] += sum(len(v) for v in notes.values())
        inst = instrument(text, roblox_mock=is_rbx)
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
        for ln, entries in notes.items():
            names = by_line.get(ln)
            for slot, name, ty in entries:
                idx = slot if (slot is not None and names and 1 <= slot <= len(names)) else (
                    (names.index(name) + 1) if (names and name in names) else None
                )
                if idx is None:
                    totals["notMatched"] += 1
                    continue
                observed = seen.get((ln, idx))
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
