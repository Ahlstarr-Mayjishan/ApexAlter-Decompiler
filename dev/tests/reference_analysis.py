"""Adversarial, file-integrity and semantic tests for the standalone reference tool.

Run with Python -B. Imported game code is always test data, never executed.
"""
import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
import time
import tracemalloc
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("potassium_ref", ROOT / "scripts/potassium_ref.py")
ref = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ref
spec.loader.exec_module(ref)


def tree_hashes(root, exclude_ref=False):
    result = {}
    for path in root.rglob("*"):
        if path.is_file() and not (exclude_ref and path.relative_to(root).parts[0] == "_ref"):
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class Fixture:
    def __init__(self, directory):
        self.root = directory
        self.nodes = [
            dict(id="root", name="ReplicatedStorage", className="ReplicatedStorage", parentId=None),
            dict(id="movement", name="Movement", className="Folder", parentId="root"),
            dict(id="specials", name="Specials", className="Folder", parentId="movement"),
            dict(id="remotes", name="Remotes", className="Folder", parentId="root"),
            dict(id="remote", name="Action", className="RemoteEvent", parentId="remotes"),
            dict(id="rf", name="Query", className="RemoteFunction", parentId="remotes"),
            dict(id="be", name="LocalEvent", className="BindableEvent", parentId="remotes"),
            dict(id="bf", name="LocalQuery", className="BindableFunction", parentId="remotes"),
        ]
        self.sources = {}
        self.add("replicator", "GrappleReplicator", "specials", "return {}")

    def add(self, ident, name, parent, source, cls="ModuleScript", **extra):
        path = f"src/{ident}/init{ref.SCRIPTS[cls]}"
        self.nodes.append(dict(id=ident, name=name, parentId=parent, className=cls, rojoFile=path, **extra))
        self.sources[path] = source.encode("utf-8") if isinstance(source, str) else source
        return self.nodes[-1]

    def write(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "src").mkdir(exist_ok=True)
        (self.root / "default.project.json").write_bytes(ref.json_bytes(dict(name="Fixture", tree={"$path": "src"})))
        (self.root / "studio-import-manifest.json").write_bytes(ref.json_bytes(dict(schemaVersion=2, nodes=self.nodes)))
        for relative, source in self.sources.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source)
        return self

    def graph(self, **kwargs):
        ref.run(self.root, **kwargs)
        return json.loads((self.root / "_ref/graph.json").read_text(encoding="utf-8"))


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ref-", dir=QA)
        self.base = Path(self.temp.name)
        self.fixture = Fixture(self.base / "export")

    def tearDown(self):
        self.temp.cleanup()

    def analyze(self, source, cls="ModuleScript"):
        self.fixture.add("grapple", "Grapple", "specials", source, cls).update()
        self.fixture.write()
        graph = self.fixture.graph()
        return graph, graph["scripts"]["grapple"]

    def test_reference_forms(self):
        expressions = [
            'game.ReplicatedStorage.Movement.Specials.GrappleReplicator',
            'game:GetService("ReplicatedStorage").Movement.Specials.GrappleReplicator',
            'game:GetService("ReplicatedStorage"):WaitForChild("Movement"):FindFirstChild("Specials")["GrappleReplicator"]',
            'script.Parent.GrappleReplicator',
            'script["Parent"]:WaitForChild("GrappleReplicator")',
            'script.Parent:FindFirstChild("GrappleReplicator", false)',
            'script.Parent[[GrappleReplicator]]',  # Lua string-call syntax: intentionally not a property.
        ]
        for index, expression in enumerate(expressions):
            with self.subTest(expression=expression):
                fixture = Fixture(self.base / f"case-{index}")
                fixture.add("grapple", "Grapple", "specials", f"local x = require({expression})\nreturn {{}}")
                fixture.write()
                graph = fixture.graph()
                if index < len(expressions) - 1:
                    self.assertEqual([e["target"] for e in graph["scripts"]["grapple"]["requires"]], ["replicator"])
                else:
                    self.assertFalse(graph["scripts"]["grapple"]["requires"])

    def test_aliases_and_exports_grapple_oracle(self):
        source = '''local v = game:GetService("ReplicatedStorage").Movement
local Replicator = require(v.Specials.GrappleReplicator)
local t1 = {}
function t1.new() return {} end
function t1:Cast() end
function t1.Start() end
t1.Step = function() end
function t1.End() end
return t1
'''
        graph, analysis = self.analyze(source)
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual([e["target"] for e in analysis["requires"]], ["replicator"])
        self.assertEqual([e["name"] for e in analysis["exports"]], ["Cast", "End", "Start", "Step", "new"])
        self.assertEqual(graph["scripts"]["replicator"]["requiredBy"], ["grapple"])
        self.assertEqual(graph["stats"]["require"], dict(total=1, resolved=1, percent=100.0))

    def test_require_string_roblox_semantics(self):
        expressions = ['./GrappleReplicator', '../Specials/GrappleReplicator', '@self/Child', '@game/ReplicatedStorage/Movement/Specials/GrappleReplicator']
        self.fixture.add("nested", "Child", "grapple", "return {}")
        source = "\n".join(f'require({json.dumps(value)})' for value in expressions) + '\nreturn {}'
        graph, analysis = self.analyze(source)
        self.assertEqual([edge["target"] for edge in analysis["requires"]], ["replicator", "replicator", "nested", "replicator"])

    def test_require_string_no_implicit_init_or_custom_alias(self):
        self.fixture.nodes.append(dict(id="container", parentId="specials", name="Container", className="Folder"))
        self.fixture.add("init", "Init", "container", "return {}")
        graph, analysis = self.analyze('require("./Container"); require("@custom/Init"); return {}')
        self.assertFalse(analysis["requires"])
        self.assertEqual(graph["stats"]["require"]["total"], 2)

    def test_reassignments_and_shadowing_are_not_guessed(self):
        sources = [
            'local v=script.Parent; v=unknown; require(v.GrappleReplicator); return {}',
            'local v=script.Parent; local function f() require(v.GrappleReplicator) end; v=unknown; return {}',
            'local v=script.Parent; if condition then v=unknown end; require(v.GrappleReplicator); return {}',
            'local function f(script) return require(script.Parent.GrappleReplicator) end; return {}',
            'local require=function(x) return x end; require(script.Parent.GrappleReplicator); return {}',
            'local game=unknown; require(game.ReplicatedStorage.Movement.Specials.GrappleReplicator); return {}',
            'require=function(x) return x end; require(script.Parent.GrappleReplicator); return {}',
        ]
        for index, source in enumerate(sources):
            with self.subTest(index=index):
                fixture = Fixture(self.base / f"case-{index}")
                fixture.add("grapple", "Grapple", "specials", source)
                fixture.write()
                graph = fixture.graph()
                self.assertFalse(graph["scripts"]["grapple"]["requires"])
                self.assertEqual(graph["stats"]["require"]["total"], 1)
                self.assertTrue(any(item["kind"] == "require" for item in graph["unresolved"]))

    def test_comments_strings_and_scopes(self):
        source = '''-- require(script.Parent.Missing)
--[=[ require(script.Parent.AlsoMissing) ]=]
local text = "require(script.Parent.Nope)"
local text2 = [==[remote:FireServer()]==]
local keyword = "function"
local v = script.Parent
do local v = unknown; local a = v end
local actual = require(v.GrappleReplicator)
return {}
'''
        graph, analysis = self.analyze(source)
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual(graph["stats"]["require"]["total"], 1)
        self.assertEqual(graph["stats"]["remote"]["total"], 0)
        self.assertEqual(analysis["requires"][0]["line"], 8)

    def test_escaped_child_and_long_string(self):
        self.fixture.add("end", "end", "specials", "return {}")
        graph, analysis = self.analyze('require(script.Parent:WaitForChild("end")); require(script.Parent[ [=[GrappleReplicator]=] ]); return {}')
        self.assertEqual([e["target"] for e in analysis["requires"]], ["end", "replicator"])

    def test_require_coverage_has_unresolved_denominator(self):
        graph, analysis = self.analyze('require(script.Parent.GrappleReplicator)\nrequire(script.Parent[runtimeName])\nreturn {}')
        self.assertEqual(graph["stats"]["require"], dict(total=2, resolved=1, percent=50.0))
        issue = next(item for item in graph["unresolved"] if item["kind"] == "require")
        self.assertEqual(issue["line"], 2)
        self.assertEqual(issue["code"], 'require(script.Parent[runtimeName])')

    def test_duplicate_roblox_children_remain_ambiguous(self):
        self.fixture.add("replicator2", "GrappleReplicator", "specials", "return {}")
        graph, analysis = self.analyze('require(script.Parent.GrappleReplicator); return {}')
        self.assertFalse(analysis["requires"])
        self.assertIn("ambiguous", next(item["reason"] for item in graph["unresolved"] if item["kind"] == "require"))
        readable = [n["readableFile"] for n in graph["nodes"] if n["id"] in {"replicator", "replicator2"}]
        self.assertEqual(len(set(readable)), 2)
        self.assertTrue(any("~2" in path for path in readable))

    def test_remote_directions_callbacks_and_bindables(self):
        source = '''local r = game:GetService("ReplicatedStorage").Remotes
r.Action:FireServer("hello")
r.Action.OnClientEvent:Connect(function(x) end)
r.Query:InvokeServer(1)
r.Query.OnClientInvoke = function(x) return x end
r.LocalEvent:Fire()
r.LocalEvent.Event:Once(function() end)
r.LocalQuery:Invoke()
r.LocalQuery.OnInvoke = function() end
return {}
'''
        graph, analysis = self.analyze(source, "LocalScript")
        self.assertEqual(analysis["parseStatus"], "ok")
        actual = {(item["target"], item["api"], item["mode"], item["direction"]) for item in analysis["remotes"]}
        self.assertEqual(actual, {
            ("remote", "FireServer", "send", "client->server"),
            ("remote", "OnClientEvent:Connect", "listen", "server->client"),
            ("rf", "InvokeServer", "send", "client->server"),
            ("rf", "OnClientInvoke", "handler", "server->client"),
            ("be", "Fire", "send", "local"), ("be", "Event:Once", "listen", "local"),
            ("bf", "Invoke", "send", "local"), ("bf", "OnInvoke", "handler", "local"),
        })
        self.assertEqual(graph["stats"]["remote"], dict(total=8, resolved=8, percent=100.0))
        remote = next(item for item in graph["remotes"] if item["id"] == "remote")
        self.assertEqual(remote["senders"], ["grapple"])
        self.assertEqual(remote["listeners"], ["grapple"])
        self.assertIn("không có source", remote["server"])

    def test_event_reference_is_not_a_listener(self):
        graph, analysis = self.analyze('local event=game.ReplicatedStorage.Remotes.Action.OnClientEvent; return {}')
        remote = next(item for item in graph["remotes"] if item["id"] == "remote")
        self.assertEqual(remote["listeners"], [])
        self.assertEqual(remote["references"], ["grapple"])

    def test_remote_alias_and_handler_removal(self):
        graph, analysis = self.analyze('local r=game.ReplicatedStorage.Remotes\nlocal ev=r.Action.OnClientEvent\nev:Connect(function() end)\nr.Query.OnClientInvoke=nil\nreturn {}')
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual({item["mode"] for item in analysis["remotes"]}, {"reference", "listen", "clear-handler"})
        remote = next(item for item in graph["remotes"] if item["id"] == "rf")
        self.assertEqual(remote["listeners"], [])

    def test_invalid_remote_class_and_dynamic_remote_are_unresolved(self):
        graph, analysis = self.analyze('game.ReplicatedStorage.Remotes.Query:FireServer()\nunknown:InvokeServer()\nreturn {}')
        self.assertEqual(analysis["remotes"], [])
        self.assertEqual(graph["stats"]["remote"], dict(total=2, resolved=0, percent=0.0))

    def test_exports_only_returned_table(self):
        graph, analysis = self.analyze('local a={} local b={}\nfunction a.Nope() end\nfunction b.Yes() end\nlocal function inner() return a end\nreturn setmetatable(b, {})')
        self.assertEqual([item["name"] for item in analysis["exports"]], ["Yes"])

    def test_exports_table_constructor(self):
        graph, analysis = self.analyze('return {new=function() end, ["Step"]=function() end}')
        self.assertEqual([item["name"] for item in analysis["exports"]], ["Step", "new"])

    def test_utf8_byte_escapes_resolve_exact_original_name(self):
        self.fixture.add("unicode", "é", "specials", "return {}")
        graph, analysis = self.analyze(r'require(script.Parent["\195\169"]); require(script.Parent["\xc3\xa9"]); require(script.Parent["\u{e9}"]); return {}')
        self.assertEqual([edge["target"] for edge in analysis["requires"]], ["unicode"] * 3)

    def test_export_named_on_client_event_is_not_a_remote(self):
        graph, analysis = self.analyze('local t={} function t.OnClientEvent() end return t')
        self.assertEqual([item["name"] for item in analysis["exports"]], ["OnClientEvent"])
        self.assertEqual(graph["stats"]["remote"]["total"], 0)

    def test_callback_method_name_is_not_an_engine_event(self):
        graph, analysis = self.analyze('local t={} function t.Step(self) self:OnClientEvent({}) end return t')
        self.assertEqual(graph["stats"]["remote"]["total"], 0)

    def test_deleted_export_is_not_claimed_present(self):
        graph, analysis = self.analyze('local t={} function t.Step() end t.Step=nil return t')
        self.assertEqual(analysis["exports"], [])
        self.assertEqual(analysis["exportsStatus"], "partial-table")
        self.assertTrue(any(item["kind"] == "exports" for item in graph["unresolved"]))

    def test_typed_for_binding_shadows_script(self):
        graph, analysis = self.analyze('for i: number, script: any in pairs(unknown) do require(script.Parent.GrappleReplicator) end return {}')
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual(analysis["requires"], [])
        self.assertEqual(graph["stats"]["require"]["total"], 1)

    def test_unsupported_syntax_does_not_publish_partial_edges(self):
        graph, analysis = self.analyze('require(script.Parent.GrappleReplicator)\n@unsupported\nreturn {}')
        self.assertEqual(analysis["parseStatus"], "unsupported-syntax")
        self.assertEqual(analysis["requires"], [])
        self.assertEqual(graph["stats"]["require"], dict(total=1, resolved=0, percent=0.0))
        self.assertTrue(any(item["kind"] == "syntax" for item in graph["unresolved"]))

    def test_typed_bindings_parameters_and_control_flow(self):
        source = '''type Name = { value: string }
local r: Folder = game.ReplicatedStorage.Remotes
local function f(x: number): number
    if x > 0 then r.Action:FireServer() else return 0 end
    for i=1,3 do local ignored=i end
    return 1
end
return {}
'''
        graph, analysis = self.analyze(source)
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual(len(analysis["remotes"]), 1)

    def test_placeholder_copied_but_not_claimed_available(self):
        self.fixture.add("failed", "Missing", "specials", b"-- Source unavailable in export.\n", status="failed", error="No bytecode")
        self.fixture.write()
        graph = self.fixture.graph()
        self.assertEqual(graph["stats"]["missingSources"], 1)
        self.assertEqual(graph["scripts"]["failed"]["parseStatus"], "missing-source")
        self.assertTrue(any(item["reason"] == "No bytecode" for item in graph["unresolved"]))

    def test_fixed_header_utf8_bom_crlf_and_input_integrity(self):
        source = b'\xef\xbb\xbf-- Ti\xe1\xba\xbfng Vi\xe1\xbb\x87t\r\nlocal t={}\r\nfunction t.Step() end\r\nreturn t\r\n'
        self.fixture.add("grapple", "Grapple", "specials", source)
        self.fixture.write()
        before = tree_hashes(self.fixture.root)
        graph = self.fixture.graph()
        self.assertEqual(before, tree_hashes(self.fixture.root, exclude_ref=True))
        node = next(item for item in graph["nodes"] if item["id"] == "grapple")
        copied = (self.fixture.root / "_ref" / node["readableFile"]).read_bytes()
        self.assertTrue(copied.startswith(b"\xef\xbb\xbf-- Potassium"))
        reconstructed = b"\xef\xbb\xbf" + copied[3:].split(b"\n", ref.HEADER_LINES)[-1]
        self.assertEqual(reconstructed, source)
        self.assertEqual(graph["scripts"]["grapple"]["exports"][0]["line"], 3)
        hashes = json.loads((self.fixture.root / "_ref/hashes.json").read_text(encoding="utf-8"))
        self.assertEqual(next(item for item in hashes["scripts"] if item["id"] == "grapple")["sha256"], hashlib.sha256(source).hexdigest())

    def test_deterministic_all_output_bytes(self):
        self.fixture.add("grapple", "Grapple", "specials", 'require(script.Parent.GrappleReplicator); return {}')
        self.fixture.write().graph()
        first = tree_hashes(self.fixture.root / "_ref")
        self.fixture.graph()
        self.assertEqual(first, tree_hashes(self.fixture.root / "_ref"))

    def test_small_file_read_has_small_memory_budget(self):
        path = self.base / "small.txt"
        path.write_bytes(b"a" * 8192)
        tracemalloc.start()
        try:
            self.assertEqual(ref.read_bytes(path), b"a" * 8192)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * 1024 * 1024, "Reading 8 KiB must not reserve the 512 MiB input cap")

    def test_windows_names_collisions_and_script_children(self):
        names = ['A', 'a', 'A~2', 'x:y', 'x?y', 'CON', 'NUL.txt', 'COM¹', 'trail. ', 'e\u0301', 'é', 'Grapple.luau', 'Grapple']
        for index, name in enumerate(names):
            self.fixture.add(f"s{index:03}", name, "specials", "return {}")
        self.fixture.add("child", "Nested", "s012", "return {}", "LocalScript")
        self.fixture.write()
        graph = self.fixture.graph()
        paths = [item["readableFile"] for item in graph["nodes"] if item["readableFile"]]
        self.assertEqual(len(paths), len({p.casefold() for p in paths}))
        self.assertTrue(all((self.fixture.root / "_ref" / path).is_file() for path in paths))
        self.assertEqual(len(paths), graph["stats"]["files"])

    def test_long_hierarchy_keeps_full_logical_identity(self):
        parent = "specials"
        for index in range(5):
            ident = f"folder{index}"
            self.fixture.nodes.append(dict(id=ident, parentId=parent, name="Long name " + "界" * 25, className="Folder"))
            parent = ident
        self.fixture.add("deep", "Deep", parent, "return {}")
        self.fixture.write()
        graph = self.fixture.graph()
        node = next(item for item in graph["nodes"] if item["id"] == "deep")
        self.assertTrue(node["readableFile"].startswith("readable/_p/"))
        self.assertEqual(len(node["pathSegments"]), 9)

    def test_invalid_inputs_stop_before_creating_ref(self):
        for mode in ("version", "cycle", "parent", "duplicate", "missing-source", "utf8", "escape", "absolute", "ads"):
            with self.subTest(mode=mode):
                fixture = Fixture(self.base / mode).write()
                manifest = fixture.root / "studio-import-manifest.json"
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if mode == "version": data["schemaVersion"] = 1
                elif mode == "cycle": data["nodes"][0]["parentId"] = "specials"
                elif mode == "parent": data["nodes"][0]["parentId"] = "not-present"
                elif mode == "duplicate": data["nodes"].append(data["nodes"][0])
                elif mode == "missing-source": (fixture.root / data["nodes"][-1]["rojoFile"]).unlink()
                elif mode == "utf8": (fixture.root / data["nodes"][-1]["rojoFile"]).write_bytes(b"\xff")
                elif mode == "escape": data["nodes"][-1]["rojoFile"] = "src/../../outside.luau"
                elif mode == "absolute": data["nodes"][-1]["rojoFile"] = "C:\\outside.luau"
                elif mode == "ads": data["nodes"][-1]["rojoFile"] = "src/data:stream"
                manifest.write_bytes(ref.json_bytes(data))
                before = tree_hashes(fixture.root)
                with self.assertRaises((ref.RefError, OSError)):
                    ref.run(fixture.root)
                self.assertFalse((fixture.root / "_ref").exists())
                self.assertEqual(before, tree_hashes(fixture.root))

    def test_unowned_ref_never_removed(self):
        self.fixture.write()
        directory = self.fixture.root / "_ref"
        directory.mkdir()
        (directory / "important.txt").write_text("keep", encoding="utf-8")
        before = tree_hashes(directory)
        with self.assertRaises(ref.RefError): self.fixture.graph()
        self.assertEqual(before, tree_hashes(directory))

    def test_no_script_export_and_missing_source_node(self):
        fixture = self.fixture
        fixture.nodes = [node for node in fixture.nodes if node["id"] != "replicator"]
        fixture.sources = {}
        fixture.nodes.append(dict(id="missing", name="Missing", parentId="root", className="ModuleScript"))
        graph = fixture.write().graph()
        self.assertEqual(graph["stats"]["files"], 0)
        self.assertEqual(graph["stats"]["missingSources"], 1)
        self.assertIsNone(graph["stats"]["require"]["percent"])
        self.assertTrue(any(item["kind"] == "source" for item in graph["unresolved"]))

    def test_header_names_and_markdown_budget(self):
        for index in range(25):
            self.fixture.add(f"long{index}", 'Tên<|' + '界' * 200 + '\n"', "specials", "return {}")
        graph = self.fixture.write().graph()
        for name in ("INDEX.md", "REMOTES.md", "CHANGES.md"):
            self.assertLess((self.fixture.root / "_ref" / name).stat().st_size, ref.PAGE_BYTES)
        for item in graph["nodes"]:
            if item["readableFile"]:
                header = (self.fixture.root / "_ref" / item["readableFile"]).read_bytes().split(b"\n", ref.HEADER_LINES)
                self.assertEqual(len(header), ref.HEADER_LINES + 1)
                self.assertTrue(all(line.startswith(b"-- ") for line in header[:-1]))

    def test_quickstart_tool_list_matches_mcp_server(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import mcp
        render = importlib.import_module("potassium_ref_pkg.render")
        self.assertEqual(tuple(t["name"] for t in mcp.MCP_TOOLS), render.MCP_VISIBLE_TOOLS)

    # Byte budget for the tools/list reply (tool schemas count against small client budgets). Lower it when the surface shrinks.
    TOOLS_LIST_MAX_BYTES = 16000

    def test_mcp_tools_list_stays_within_byte_budget(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import mcp
        sizes = {t["name"]: len(json.dumps(t, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) for t in mcp.MCP_TOOLS}
        total = len(json.dumps({"tools": mcp.MCP_TOOLS}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        table = ", ".join(f"{name}={size}" for name, size in sorted(sizes.items(), key=lambda kv: -kv[1]))
        self.assertLessEqual(total, self.TOOLS_LIST_MAX_BYTES, f"tools/list is {total} bytes; per tool: {table}")

    def test_agent_docs_name_only_visible_mcp_tools(self):
        """Agent-facing docs recommend visible tools only (deprecated aliases stay callable but are not advertised), and state no tool count."""
        import re
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import mcp
        visible = {t["name"] for t in mcp.MCP_TOOLS}
        tool_like = re.compile(r"`((?:get|find|read|inspect|render|analyze|search|live)_[a-z_]+|trace|search)`")
        count_claim = re.compile(r"\b\d+[- ]tool|\b\d+ compact-JSON tools|\(\d+ tools\b")
        for path in (ROOT / "src/bin/tui/mcp_setup.rs", ROOT / "START-HERE.txt", ROOT.parent / "START-HERE.txt", ROOT / "DEV.md",
                     ROOT / "scripts/potassium_ref_pkg/render.py"):
            text = path.read_text(encoding="utf-8-sig")
            self.assertIsNone(count_claim.search(text), f"{path.name}: hard-coded tool count")
            if path.suffix == ".py":
                continue
            for name in tool_like.findall(text):
                self.assertIn(name, visible, f"{path.name} recommends `{name}`, which is not a visible MCP tool")

    def test_all_generated_markdown_links_are_relative_to_their_page(self):
        from urllib.parse import unquote
        import re
        self.fixture.write().graph()
        directory = self.fixture.root / "_ref"
        for page in directory.rglob("*.md"):
            for target in re.findall(r"\]\(([^\n)]+)\)", page.read_text(encoding="utf-8")):
                path = (page.parent / unquote(target.split("#", 1)[0])).resolve()
                self.assertTrue(path.is_relative_to(directory))
                self.assertTrue(path.is_file(), (page.name, target))

    def test_junction_under_ref_is_rejected_without_touching_target(self):
        if os.name != "nt":
            self.skipTest("Windows junction check")
        import subprocess
        self.fixture.write().graph()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        link = self.fixture.root / "_ref/junction"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
        try:
            with self.assertRaises(ref.RefError): self.fixture.graph()
            self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "keep")
        finally:
            link.rmdir()  # Removes this junction itself, never its target.

    def test_interrupted_publication_journal_restores_previous(self):
        self.fixture.write().graph()
        directory = self.fixture.root / "_ref"
        before = tree_hashes(directory)
        stage = directory / (".stage-" + "a" * 32)
        backup = directory / (".backup-" + "b" * 32)
        stage.mkdir(); backup.mkdir()
        os.replace(directory / "INDEX.md", backup / "INDEX.md")
        (directory / "INDEX.md").write_text("incomplete new index", encoding="utf-8")
        (directory / "new.txt").write_text("partial", encoding="utf-8")
        ref.atomic_json(directory / ".journal.json", dict(format=ref.FORMAT, state="publishing", stage=stage.name, backup=backup.name, old=["INDEX.md"], new=["INDEX.md", "new.txt"]))
        ref.recover(directory)
        self.assertEqual(before, tree_hashes(directory))

    def test_interrupted_initial_journal_write_can_retry(self):
        self.fixture.write().graph()
        directory = self.fixture.root / "_ref"
        before = tree_hashes(directory)
        (directory / (".stage-" + "c" * 32)).mkdir()
        (directory / (".backup-" + "d" * 32)).mkdir()
        (directory / ".journal.json.tmp").write_bytes(b'{"format":')
        self.fixture.graph()
        self.assertEqual(before, tree_hashes(directory))

    def test_same_folder_previous_recovers_before_reading_graph(self):
        self.fixture.write().graph()
        directory = self.fixture.root / "_ref"
        stage = directory / (".stage-" + "e" * 32)
        backup = directory / (".backup-" + "f" * 32)
        stage.mkdir(); backup.mkdir()
        os.replace(directory / "graph.json", backup / "graph.json")
        ref.atomic_json(directory / ".journal.json", dict(format=ref.FORMAT, state="publishing", stage=stage.name, backup=backup.name, old=["graph.json"], new=["graph.json"]))
        graph = self.fixture.graph(previous=directory)
        self.assertTrue(graph["comparisonProvided"])
        self.assertEqual(graph["changes"], [])

    def test_runtime_writes_stay_inside_ref(self):
        self.fixture.write()
        ref_root = self.fixture.root / "_ref"
        active = [True]
        writes = []
        def hook(event, args):
            if not active[0]:
                return
            paths = []
            if event == "open" and not isinstance(args[0], int):
                flags = args[2]
                if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                    paths = [args[0]]
            elif event in {"os.mkdir", "os.remove", "os.rmdir"}:
                paths = [args[0]]
            elif event == "os.rename":
                paths = list(args[:2])
            for path in paths:
                absolute = Path(os.path.abspath(path))
                self.assertTrue(absolute == ref_root or absolute.is_relative_to(ref_root), (event, path))
                writes.append(str(absolute))
        sys.addaudithook(hook)
        try:
            self.fixture.graph()
            self.fixture.graph()
        finally:
            active[0] = False
        self.assertGreater(len(writes), 20)

    def test_cli_concurrent_writer_is_rejected(self):
        self.fixture.write().graph()
        before = tree_hashes(self.fixture.root / "_ref")
        with ref.reference_lock(self.fixture.root / "_ref"):
            result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/potassium_ref.py"), str(self.fixture.root)], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Another reference analysis", result.stderr)
        self.assertEqual(before, tree_hashes(self.fixture.root / "_ref"))

    def test_invalid_previous_snapshot_preserves_current(self):
        self.fixture.write().graph()
        before = tree_hashes(self.fixture.root / "_ref")
        previous = self.base / "previous"
        previous.mkdir()
        (previous / "graph.json").write_bytes(ref.json_bytes(dict(format=ref.FORMAT, formatVersion=1, analyzerVersion=ref.VERSION)))
        (previous / "hashes.json").write_bytes(ref.json_bytes(dict(format=ref.FORMAT + "-hashes", formatVersion=1, analyzerVersion=ref.VERSION, scripts=[dict(pathSegments=[], classPath=[], sha256="x", exports=[{}])], remotes=[])))
        with self.assertRaises(ref.RefError): self.fixture.graph(previous=previous)
        self.assertEqual(before, tree_hashes(self.fixture.root / "_ref"))

    def test_ref_hardlink_is_rejected(self):
        self.fixture.write().graph()
        outside = self.base / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        os.link(outside, self.fixture.root / "_ref/linked.txt")
        with self.assertRaises(ref.RefError): self.fixture.graph()
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_failure_before_publication_preserves_previous(self):
        self.fixture.write().graph()
        before = tree_hashes(self.fixture.root / "_ref")
        with mock.patch.object(ref, "render", side_effect=OSError("disk full")):
            with self.assertRaises(OSError): self.fixture.graph()
        self.assertEqual(before, tree_hashes(self.fixture.root / "_ref"))

    def test_publication_failure_rolls_back(self):
        self.fixture.write().graph()
        before = tree_hashes(self.fixture.root / "_ref")
        real_replace = os.replace
        failed = False
        def replace(source, destination):
            nonlocal failed
            if not failed and Path(source).parent.name.startswith(".stage-") and Path(destination).parent == self.fixture.root / "_ref":
                failed = True
                raise OSError("simulated denied publication")
            return real_replace(source, destination)
        with mock.patch.object(ref.os, "replace", side_effect=replace):
            with self.assertRaises(OSError): self.fixture.graph()
        self.assertTrue(failed)
        self.assertEqual(before, tree_hashes(self.fixture.root / "_ref"))

    def test_snapshot_diff_watchlist_and_changed_ids(self):
        old = Fixture(self.base / "old")
        old.add("grapple-old", "Grapple", "specials", 'local t={} function t.Step() end return t')
        old.write().graph()
        self.fixture.add("grapple-new", "Grapple", "specials", 'local t={} function t.Start() end game.ReplicatedStorage.Remotes.Action:FireServer() return t')
        watch = self.base / "watch.txt"
        watch.write_text("Movement/Specials/Grapple\n", encoding="utf-8")
        self.fixture.write()
        old_hash = tree_hashes(old.root)
        graph = self.fixture.graph(previous=old.root, watch=watch)
        changes = [item for item in graph["changes"] if item["path"].endswith("/Grapple")]
        self.assertEqual({item["kind"] for item in changes}, {"content", "exports"})
        self.assertTrue(all(item["watch"] for item in changes))
        exports = next(item for item in changes if item["kind"] == "exports")
        self.assertEqual(exports["detail"], dict(added=["Start"], removed=["Step"]))
        self.assertTrue(any(item["kind"] == "remote-users" for item in graph["changes"]))
        self.assertEqual(old_hash, tree_hashes(old.root))
        self.assertIn("CẢNH BÁO WATCH", (self.fixture.root / "_ref/CHANGES.md").read_text(encoding="utf-8"))

    def test_watch_inside_generated_directory_rejected(self):
        self.fixture.write().graph()
        before = tree_hashes(self.fixture.root / "_ref")
        with self.assertRaises(ref.RefError): self.fixture.graph(watch=self.fixture.root / "_ref/watch.txt")
        self.assertEqual(before, tree_hashes(self.fixture.root / "_ref"))

    def test_luau_function_attributes_and_interpolated_strings(self):
        source = '''local t = {}
@native local function helper(x: number): number
    return x + 1
end
@native function t.Step(v: number)
    local key = `Point{v}`
    local nested = `table { {a = 1} } and \\{lit\\} and {require(script.Parent.GrappleReplicator)}`
    return key, nested
end
t.Inline = @[native, deprecated] function(p)
    return `plain`
end
return t
'''
        graph, analysis = self.analyze(source)
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual([item["name"] for item in analysis["exports"]], ["Inline", "Step"])
        self.assertEqual([edge["target"] for edge in analysis["requires"]], ["replicator"])
        self.assertFalse(any(u["kind"] == "syntax" for u in graph["unresolved"]))

    def test_protocol_extraction_commands_and_handler_params(self):
        source = '''local Action = game:GetService("ReplicatedStorage").Remotes.Action
Action:FireServer("Equip", { Slot = 2, Active = true })
Action.OnClientEvent:Connect(function(status, payload)
    return status, payload
end)
return {}
'''
        graph, analysis = self.analyze(source)
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual(len(graph["protocol"]), 1)
        proto = graph["protocol"][0]
        self.assertIn("Equip", proto["commands"])
        self.assertEqual(proto["sends"][0]["argCount"], 2)
        self.assertEqual(proto["listeners"][0]["params"], ["status", "payload"])
        proto_md = (self.fixture.root / "_ref/PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("Equip", proto_md)
        proto_list = (self.fixture.root / "_ref/protocol/list.md").read_text(encoding="utf-8")
        self.assertIn("function(status, payload)", proto_list)

    def test_mechanics_and_game_brain_generation(self):
        self.fixture.add("itemdata", "ItemData", "specials", 'return { Sword = { Damage = 10 }, Shield = { Defense = 5 }, Bow = { Damage = 8 } }')
        source = '''local CS = game:GetService("CollectionService")
local UIS = game:GetService("UserInputService")
local CAS = game:GetService("ContextActionService")
local RS = game:GetService("RunService")
local MS = game:GetService("MarketplaceService")
local _ = require(script.Parent.GrappleReplicator)
local _items = require(script.Parent.ItemData)
CS:GetTagged("Enemy")
script:GetAttribute("Team")
CAS:BindAction("Dash", function() end, false, Enum.KeyCode.Q)
RS.Heartbeat:Connect(function(dt) end)
MS:PromptGamePassPurchase(nil, 987654)
return {}
'''
        graph, analysis = self.analyze(source)
        self.assertEqual(analysis["parseStatus"], "ok")
        mech = graph["mechanics"]
        self.assertIn("Enemy", mech["tags"])
        self.assertIn("Team", mech["attributes"])
        self.assertIn("KeyCode.Q", mech["keybinds"])
        self.assertIn("Action:Dash", mech["keybinds"])
        self.assertTrue(any(l["api"] == "Heartbeat:Connect" for l in mech["loops"]))
        self.assertIn("987654", mech["marketplaceIds"])
        self.assertTrue(any(t["id"] == "itemdata" and t["entries"] == 3 for t in mech["dataTables"]))
        self.assertTrue(any(h["id"] == "replicator" for h in graph["hubs"]))
        for name in ("GAME-BRAIN.md", "PROTOCOL.md", "MECHANICS.md"):
            p = self.fixture.root / "_ref" / name
            self.assertTrue(p.is_file())
            self.assertLess(p.stat().st_size, ref.PAGE_BYTES)
        brain_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("GrappleReplicator", brain_md)
        self.assertIn("ItemData", brain_md)

    def test_same_place_rerun_compares_against_previous_export_automatically(self):
        def export(source, place):
            self.fixture.nodes = [n for n in self.fixture.nodes if n.get("id") != "grapple"]
            self.fixture.add("grapple", "Grapple", "specials", source)
            self.fixture.write()
            mpath = self.fixture.root / "studio-import-manifest.json"
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
            if place is not None:
                manifest["placeId"] = place
            mpath.write_text(json.dumps(manifest), encoding="utf-8")
            return self.fixture.graph()

        first = export("return {}\n", 4242)
        self.assertFalse(first["comparisonProvided"])
        self.assertNotIn("comparisonSource", first)
        self.assertEqual(json.loads((self.fixture.root / "_ref/hashes.json").read_text(encoding="utf-8"))["placeId"], 4242)
        second = export("return { Fire = function() end }\n", 4242)
        self.assertTrue(second["comparisonProvided"])
        self.assertEqual(second["comparisonSource"], "auto-same-place")
        self.assertIn(("content", "scripts"), {(c["kind"], c["collection"]) for c in second["changes"]})
        self.assertIn("cùng PlaceId", (self.fixture.root / "_ref/CHANGES.md").read_text(encoding="utf-8"))
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            summary = idx._changes_summary()
            diff = idx.get_update_diff()
            self.assertFalse(idx._full_loaded, "change summaries come from query.sqlite")
            self.assertEqual((summary["source"], summary["count"]), ("auto-same-place", len(second["changes"])))
            self.assertEqual(diff["comparisonSource"], "auto-same-place")
            self.assertEqual(diff["changeCount"], len(second["changes"]))
            self.assertEqual(idx.get_game_brain()["changesSinceLastExport"], summary)
        finally:
            if idx._db:
                idx._db.close()
        # Another place in the same folder: no comparison, and the reason is kept.
        third = export("return {}\n", 999)
        self.assertFalse(third["comparisonProvided"])
        self.assertIn("another or an unknown place", third["comparisonSkipped"])
        # No PlaceId: nothing automatic (and fixture runs stay byte-identical).
        fourth = export("return {}\n", None)
        self.assertFalse(fourth["comparisonProvided"])
        self.assertNotIn("comparisonSkipped", fourth)
        # An explicit --previous still wins.
        explicit = self.fixture.graph(previous=self.fixture.root)
        self.assertEqual(explicit["comparisonSource"], "explicit")

    def test_game_context_live_snapshot_renders(self):
        self.fixture.write()
        manifest_path = self.fixture.root / "studio-import-manifest.json"
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        m["placeId"] = 11380216916
        m["gameContext"] = {
            "placeVersion": 42,
            "collectionTags": [{"tag": "BossNPC", "count": 7}],
            "playerAttributes": {"Coins": {"type": "number", "preview": 500}},
            "leaderstats": [{"name": "Wins", "className": "IntValue", "valueType": "number"}],
            "services": {"ReplicatedStorage": {"childCount": 3, "topChildren": [{"name": "Modules", "className": "Folder"}], "attributes": {}}},
        }
        manifest_path.write_text(json.dumps(m), encoding="utf-8")
        self.fixture.graph()
        brain_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        mech_md = (self.fixture.root / "_ref/MECHANICS.md").read_text(encoding="utf-8")
        self.assertIn("11380216916", brain_md)
        self.assertIn("Modules", brain_md)
        self.assertIn("BossNPC", mech_md)
        self.assertIn("Wins", mech_md)
        self.assertIn("Coins", mech_md)

    def test_players_local_player_and_single_assigned_top_globals(self):
        self.fixture.nodes.extend([
            dict(id="players", name="Players", parentId=None, className="Players"),
            dict(id="lp", name="HeroPlayer", parentId="players", className="Player"),
            dict(id="ps", name="PlayerScripts", parentId="lp", className="Folder"),
        ])
        self.fixture.add("pm", "PlayerMod", "ps", "return { Ping = function() end }")
        source = '''Modules = game:GetService("ReplicatedStorage").Movement
Dup = game:GetService("ReplicatedStorage").Movement
Dup = game:GetService("ReplicatedStorage").Remotes
if true then
    Cond = game:GetService("ReplicatedStorage").Movement
end
local a = require(Modules.Specials.GrappleReplicator)
local b = require(game:GetService("Players").LocalPlayer:WaitForChild("PlayerScripts").PlayerMod)
local c = require(Dup.Specials.GrappleReplicator)
local d = require(Cond.Specials.GrappleReplicator)
return {}
'''
        graph, analysis = self.analyze(source)
        self.assertEqual(analysis["parseStatus"], "ok")
        targets = sorted(e["target"] for e in analysis["requires"])
        self.assertEqual(targets, ["pm", "replicator"])
        # Reassigned and conditional globals MUST remain unresolved.
        self.assertEqual(analysis["requireSites"], 4)

    def test_trace_exact_clone_alias_precedes_fuzzy_neighbors(self):
        from potassium_ref_query_pkg.graph_ops import TypedGraph
        graph = TypedGraph({
            "nodes": [dict(id=sid, className="ModuleScript", logicalPath="Modules/Copy" + sid)
                      for sid in ("1", "222", "2220", "333", "3330", "end")],
            "dedup": {"canonicalMap": {"222": "1", "333": "missing"}},
            "edges": [dict(kind="require", source="1", target="end", line=9)],
        })
        for query in (" 222 ", "modules/copy222"):
            self.assertEqual(graph.resolve_seeds(query), ["1"])
            path = graph.find_shortest_path(query, "end")
            self.assertEqual(path["source"], "Modules/Copy1")
            self.assertEqual(path["evidence"][0]["scriptId"], "1")
        for query in ("333", "Modules/Copy333"):
            self.assertEqual(graph.resolve_seeds(query), [])
        self.assertEqual(graph.resolve_seeds("2220"), ["2220"])
        graph.graph["nodes"].append(dict(id="distinct", className="ModuleScript", logicalPath="Modules/Copy222"))
        collision = TypedGraph(graph.graph)
        self.assertEqual(collision.resolve_seeds("Modules/Copy222")[0], "distinct")
        self.assertEqual(collision.resolve_seeds("222"), ["1"])

    def test_trace_ambiguous_runtime_path_requires_explicit_id(self):
        from potassium_ref_query_pkg.graph_ops import TypedGraph
        path = "Workspace/M"
        data = {
            "nodes": [dict(id=sid, className="ModuleScript", logicalPath=path if sid.startswith("copy") else sid)
                      for sid in ("a", "b", "copy1", "copy2", "end")],
            "dedup": {"canonicalMap": {"copy2": "b", "copy1": "a"}},
            "edges": [dict(kind="require", source="b", target="end", line=9)],
        }
        graph = TypedGraph(data)
        for result in (graph.find_shortest_path(path, "end"), graph.find_shortest_path("end", path),
                       graph.render_subgraph(path), graph.analyze_impact(path)):
            self.assertFalse(result["found"])
            self.assertEqual(result["candidateIds"], ["a", "b"])
        self.assertTrue(graph.find_shortest_path("copy2", "end")["found"])
        self.assertFalse(graph.find_shortest_path("copy1", "end")["found"])
        data["dedup"]["canonicalMap"]["copy1"] = "b"
        self.assertTrue(TypedGraph(data).find_shortest_path(path, "end")["found"])
        data["nodes"].append(dict(id="variant", className="ModuleScript", logicalPath=path))
        self.assertEqual(TypedGraph(data).analyze_impact(path)["candidateIds"], ["variant", "b"])

    def test_trace_duplicate_exact_paths_do_not_guess_by_degree(self):
        from potassium_ref_query_pkg.graph_ops import TypedGraph
        path = "Modules/Shared"
        nodes = [dict(id=sid, className="ModuleScript", logicalPath=path)
                 for sid in ("d", "b", "c", "a")]
        nodes.append(dict(id="end", className="ModuleScript", logicalPath="Modules/End"))
        edges = [dict(kind="require", source="d", target="end", line=7),
                 dict(kind="require", source="end", target="d", line=11)]
        for ordered in (nodes, list(reversed(nodes))):
            graph = TypedGraph({"nodes": ordered, "edges": edges})
            for result in (graph.find_shortest_path(path, "end"), graph.find_shortest_path("end", path),
                           graph.render_subgraph(" modules/SHARED "), graph.analyze_impact(path)):
                self.assertFalse(result["found"])
                self.assertEqual(result["candidateIds"], ["a", "b", "c", "d"])
                self.assertEqual(result["candidateCount"], 4)
            self.assertFalse(graph.find_shortest_path("a", "end")["found"])
            route = graph.find_shortest_path("d", "end")
            self.assertEqual(route["evidence"][0]["line"], 7)
            self.assertFalse(route["usedUndirectedFallback"])
            self.assertEqual(graph.resolve_seeds("Modules/End"), ["end"])

    def test_trace_keeps_relative_dependencies_of_analyzed_clones(self):
        from potassium_ref_query_pkg.graph_ops import TypedGraph
        self.fixture.nodes.append(dict(id="world", name="Workspace", className="Workspace", parentId=None))
        for sid, parent, value in (("template", "specials", 1), ("copy", "world", 2)):
            self.fixture.add(sid, "Shared", parent, "return require(script.Parent.Config)")
            self.fixture.add(sid + "_config", "Config", parent, f"return {value}")
        self.fixture.add("consumer", "Consumer", "world", "return require(script.Parent.Shared)")
        data = self.fixture.write().graph()
        self.assertEqual(data["dedup"]["canonicalMap"]["copy"], "template")
        graph = TypedGraph(data)
        for query in ("copy", "Workspace/Shared"):
            result = graph.find_shortest_path(query, "copy_config")
            self.assertTrue(result["found"])
            self.assertEqual(result["evidence"][0]["scriptId"], "copy")
            self.assertFalse(graph.find_shortest_path(query, "template_config")["found"])
        route = graph.find_shortest_path("consumer", "copy_config")
        self.assertEqual([r["scriptId"] for r in route["evidence"]], ["consumer", "copy"])
        self.assertTrue(graph.find_shortest_path("template", "template_config")["found"])

    def test_trace_shared_state_sites_keep_instance_and_owner(self):
        from potassium_ref_query_pkg.graph_ops import TypedGraph
        for role, kind in (("writers", "write"), ("readers", "read"), ("listeners", "listen")):
            graph = TypedGraph({
                "nodes": [dict(id=k, className="ModuleScript", logicalPath=k) for k in ("copy", "original")],
                "scripts": {"copy": {}, "original": {}},
                "dedup": {"canonicalMap": {"copy": "original"}},
                "stateBus": {"tags": [{"key": "Ready", role: [{"script": "original", "line": 8}]}]},
            })
            src, dst = ("copy", "tag:Ready") if role == "writers" else ("tag:Ready", "copy")
            for start, end in ((src, dst), (dst, src)):
                step = graph.find_shortest_path(start, end)["evidence"][0]
                self.assertEqual((step["kind"], step["scriptId"], step["sharedSourceId"], step["line"]),
                                 ("state_" + kind, "copy", "original", 8))
                self.assertEqual(step["reversed"], start == dst)

    def test_trace_proof_require_diamond(self):
        from potassium_ref_query_pkg.graph_ops import TypedGraph
        graph = TypedGraph({
            "nodes": [dict(id=sid, className="ModuleScript", logicalPath=sid) for sid in ("a", "b", "base")],
            "edges": [dict(kind="require", source="a", target="base", line=17),
                      dict(kind="require", source="b", target="base")],
        })
        result = graph.find_shortest_path("a", "b", undirected=True)
        self.assertFalse(result["usedUndirectedFallback"])
        self.assertEqual([(step["scriptId"], step["line"], step["reversed"]) for step in result["evidence"]],
                         [("a", 17, False), ("b", None, True)])
        self.assertFalse(graph.find_shortest_path("a", "b", max_hops=1)["found"])

    def test_trace_proof_source_lines_and_reverse_walk(self):
        from potassium_ref_query_pkg.graph_ops import TypedGraph
        graph = TypedGraph({
            "nodes": [dict(id=sid, className=cls, logicalPath=path) for sid, cls, path in (
                ("writer", "Script", "Writer"), ("reader", "ModuleScript", "Reader"),
                ("listener", "LocalScript", "Listener"), ("event", "RemoteEvent", "Event"))],
            "edges": [dict(kind="remote", source="reader", target="event", mode="send", api="Send", line=22),
                      dict(kind="remote", source="listener", target="event", mode="listen", api="Listen", line=34)],
            "protocol": [dict(id="event", commands=["OtherSite"])],
            "stateBus": {"attributes": [dict(key="Ready", writers=[dict(script="writer", line=7)],
                                              readers=[dict(script="reader", line=14)])]},
        })
        forward = graph.find_shortest_path("writer", "listener")
        self.assertIn("Attribute: Ready --[read]--> Reader:14", forward["steps"][1])
        self.assertIn("Event --[Listen]--> Listener:34", forward["steps"][3])
        self.assertNotIn("OtherSite", forward["mermaid"])
        self.assertEqual([(e["scriptId"], e["line"]) for e in forward["evidence"]],
                         [("writer", 7), ("reader", 14), ("reader", 22), ("listener", 34)])
        self.assertFalse(any(e["reversed"] for e in forward["evidence"]))
        reverse = graph.find_shortest_path("listener", "writer")
        self.assertTrue(reverse["usedUndirectedFallback"])
        self.assertTrue(all(e["reversed"] for e in reverse["evidence"]))
        self.assertEqual([e["walkTo"] for e in reverse["evidence"]], ["event", "reader", "attr:Ready", "writer"])
        self.assertEqual(graph.find_shortest_path("reader", "reader")["evidence"], [])
        self.assertEqual(graph.find_shortest_path("writer", "listener"), forward)

    def test_cross_module_call_graph_flows_and_spy_log(self):
        self.fixture.add("swingmod", "SwingMod", "specials", "local M = {} function M.DoSwing(v) end return M")
        source = '''local UIS = game:GetService("UserInputService")
local Action = game:GetService("ReplicatedStorage").Remotes.Action
local Rep = require(script.Parent.SwingMod)
UIS.InputBegan:Connect(function(input)
    if input.KeyCode == Enum.KeyCode.Q then
        Rep.DoSwing(1)
        Action:FireServer("Swing", { Power = 10 })
        humanoid:TakeDamage(5)
    end
end)
return {}
'''
        self.fixture.add("grapple", "Grapple", "specials", source)
        self.fixture.write()
        spy_path = self.base / "spy.jsonl"
        spy_path.write_text(
            json.dumps({"path": "ReplicatedStorage/Remotes/Action", "api": "FireServer", "direction": "client->server", "args": ["Swing", {"Power": 99}], "caller": "Grapple"}) + "\n",
            encoding="utf-8",
        )
        ref.run(self.fixture.root, spy_log=spy_path)
        graph = json.loads((self.fixture.root / "_ref/graph.json").read_text(encoding="utf-8"))
        self.assertTrue(any(mc["target"] == "swingmod" and mc["symbol"] == "DoSwing" for mc in graph["moduleCalls"]))
        self.assertTrue(any(fl["script"] == "grapple" and "ReplicatedStorage/Remotes/Action" in fl["remotesSent"] for fl in graph["flows"]))
        self.assertIn("TakeDamage", graph["mechanics"]["gameplaySignals"])
        self.assertTrue(any(p.get("observedSamples") for p in graph["protocol"]))
        flows_md = (self.fixture.root / "_ref/FLOWS.md").read_text(encoding="utf-8")
        self.assertIn("DoSwing", flows_md)
        proto_list = (self.fixture.root / "_ref/protocol/list.md").read_text(encoding="utf-8")
        self.assertIn("[observed-runtime]", proto_list)
        self.assertIn("Power", proto_list)
        self.assertTrue((self.fixture.root / "_ref/AGENT-QUICKSTART.md").is_file())

    def test_query_engine_and_mcp_stdio_server(self):
        import subprocess
        self.fixture.add("swingmod", "SwingMod", "specials", "local M = {} function M.DoSwing(v) return v end return M")
        self.fixture.add("grapple", "Grapple", "specials", '''local Action = game:GetService("ReplicatedStorage").Remotes.Action
local Rep = require(script.Parent.SwingMod)
Rep.DoSwing(7)
Action:FireServer("Launch", 42)
return {}
''')
        self.fixture.write().graph()
        query_script = ROOT / "scripts/potassium_ref_query.py"

        # 1) CLI query subcommands
        for subcmd, expected in (
            (["overview"], "topHubs"),
            (["remote", "Action"], "Launch"),
            (["trace", "Grapple", "2"], "SwingMod"),
            (["symbol", "DoSwing"], "DoSwing"),
            (["flows", "Action"], "Grapple"),
            (["search", "Launch"], "Launch"),
            (["slice", "Grapple", "1", "10"], "FireServer"),
        ):
            proc = subprocess.run([sys.executable, str(query_script), "query", str(self.fixture.root), *subcmd], capture_output=True, text=True, check=True)
            self.assertIn(expected, proc.stdout)

        # 2) Full JSON-RPC 2.0 Stdio MCP server (newline-delimited + Content-Length framing)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "find_symbol", "arguments": {"query": "DoSwing"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "ref:///GAME-BRAIN.md"}},
        ]
        stdin_jsonl = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run([sys.executable, str(query_script), "mcp", str(self.fixture.root)], input=stdin_jsonl, capture_output=True, text=True, check=True)
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5])
        self.assertEqual(len(responses[1]["result"]["tools"]), 14)
        self.assertIn("DoSwing", responses[2]["result"]["content"][0]["text"])
        self.assertIn("Game Brain", responses[4]["result"]["contents"][0]["text"])

        # Test Wave 4 CLI & MCP tools: clusters, callers, table
        for subcmd, needle in [
            (["clusters"], "ReplicatedStorage"),
            (["callers", "Action", "3"], "Grapple"),
        ]:
            proc_w4 = subprocess.run([sys.executable, str(query_script), "query", str(self.fixture.root)] + subcmd, capture_output=True, text=True, check=True)
            self.assertIn(needle, proc_w4.stdout)

        # Content-Length LSP framing test
        lsp_msg = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode("utf-8")
        lsp_in = f"Content-Length: {len(lsp_msg)}\r\n\r\n".encode("ascii") + lsp_msg
        proc2 = subprocess.run([sys.executable, str(query_script), "mcp", str(self.fixture.root)], input=lsp_in, capture_output=True, check=True)
        self.assertIn(b"Content-Length:", proc2.stdout)
        self.assertIn(b'"id":9', proc2.stdout)

    def test_guarded_narrowing_local_bindable_non_remote_dot_and_inferred_child(self):
        source = '''local RS = game:GetService("ReplicatedStorage")
local Ev = RS:FindFirstChild("Remotes")
if Ev then
    Ev = Ev:FindFirstChild("Action")
end
if Ev then
    Ev:FireServer("ok")
end
local sig = Instance.new("BindableEvent")
sig:Fire("internal")
sig.Event:Connect(function() end)
local gun = unknownGun
gun.Fire(true)
local cfg = { Event = unknownEv.Event }
RS:WaitForChild("Notify"):Fire("hello")
RS:WaitForChild("Notify").Event:Connect(function(msg) end)
return {}
'''
        graph, analysis = self.analyze(source, "LocalScript")
        self.assertEqual(analysis["parseStatus"], "ok")
        # Ev:FireServer("ok") resolves exact; RS:WaitForChild("Notify") resolves inferred-child;
        # Instance.new("BindableEvent"), gun.Fire(true), and bare cfg.Event are NOT unresolved remotes!
        targets = [(e["target"], e["evidence"], e["mode"]) for e in analysis["remotes"]]
        self.assertIn(("remote", "static-source", "send"), targets)
        inferred_edges = [t for t in targets if t[1] == "static-inferred-child"]
        self.assertEqual(len(inferred_edges), 2)
        self.assertEqual(graph["stats"]["remote"], dict(total=3, resolved=3, percent=100.0))
        self.assertEqual(graph["stats"]["remoteBreakdown"]["exact"], 1)
        self.assertEqual(graph["stats"]["remoteBreakdown"]["inferred"], 2)

    def test_clone_prefers_matching_starter_path_over_identical_templates(self):
        self.fixture.nodes.extend([
            dict(id="sg", name="StarterGui", className="StarterGui", parentId=None),
            dict(id="players", name="Players", className="Players", parentId=None),
            dict(id="user", name="TestUserA", className="Player", parentId="players"),
            dict(id="gui", name="PlayerGui", className="PlayerGui", parentId="user"),
            dict(id="alpha", name="Alpha", className="Folder", parentId="sg"),
            dict(id="beta", name="Beta", className="Folder", parentId="sg"),
            dict(id="mounted", name="Beta", className="Folder", parentId="gui"),
            dict(id="starter", name="StarterPlayer", className="StarterPlayer", parentId=None),
            dict(id="scripts", name="StarterPlayerScripts", className="StarterPlayerScripts", parentId="starter"),
            dict(id="running", name="PlayerScripts", className="PlayerScripts", parentId="user"),
            dict(id="pack", name="StarterPack", className="StarterPack", parentId=None),
            dict(id="bag", name="Backpack", className="Backpack", parentId="user"),
        ])
        for sid, parent in (("storage", "specials"), ("first", "alpha"), ("expected", "beta"), ("copy", "mounted"),
                            ("client", "scripts"), ("client_copy", "running"), ("tool", "pack"), ("tool_copy", "bag")):
            self.fixture.add(sid, "Widget", parent, "return 42\n")
        self.fixture.add("variant", "Widget", "mounted", "return 43\n")
        graph = self.fixture.write().graph()
        mapping = graph["dedup"]["canonicalMap"]
        self.assertEqual(mapping["copy"], "expected")
        self.assertEqual(mapping["client_copy"], "client")
        self.assertEqual(mapping["tool_copy"], "tool")
        self.assertNotIn("variant", mapping)

    def test_search_prefix_filter_preserves_optional_and_alternative_matches(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.add("prefix", "Example", "specials", "Alpha7()\nreturn 1\n")
        self.fixture.add("unicode", "ExampleUnicode", "specials", 'print("ſample7")\n')
        self.fixture.write().graph()
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                for pattern in (r"AlphaX?7", r"AlphaX(?#note)?7", r"AlphaX*7", r"AlphaX{0,2}7", r"Missing|Alpha7",
                                r"X?Alpha7", r"Alpha[0-9]", r"(?i)alpha7"):
                    self.assertEqual(idx.search_scripts(pattern, ignore_case=False)["count"], 1, pattern)
                self.assertEqual(idx.search_scripts(r"ALPHA\d")["count"], 1)
                self.assertEqual(idx.search_scripts(r"sample\d")["count"], 1)
                self.assertEqual(idx.search_scripts(r"alpha\d", ignore_case=False)["count"], 0)
            finally:
                if idx._db is not None:
                    idx._db.close()

    def test_symbol_search_groups_shared_definitions_but_keeps_call_sites(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg.mcp import _dispatch_tool
        self.fixture.nodes.append(dict(id="world", name="Workspace", className="Workspace", parentId=None))
        source = "local M = {}\nfunction M.DoSwing() return 1 end\nreturn M\n"
        caller = "local M = require(script.Parent.SwingMod)\nM.DoSwing()\nreturn {}\n"
        for sid, parent in (("copy", "world"), ("template", "specials")):
            self.fixture.add(sid, "SwingMod", parent, source)
            self.fixture.add(sid + "_caller", "Caller", parent, caller)
            self.fixture.add(sid + "_barrel", "Barrel", parent, "return require(script.Parent.LocalImpl)")
            self.fixture.add(sid + "_impl", "LocalImpl", parent, source.replace("DoSwing", "Local_" + sid))
        self.fixture.add("variant", "Other", "world", source.replace("return 1", "return 2"))
        nodes = {n["id"]: n for n in self.fixture.write().graph()["nodes"]}
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                result = _dispatch_tool(idx, "search", {"mode": "symbol", "query": "DoSwing", "limit": 2})
                for sid in ("copy", "template"):
                    forwarded = idx.find_symbol("Local_" + sid)["exports"]
                    self.assertCountEqual([e["module"] for e in forwarded],
                                          [nodes[sid + suffix]["logicalPath"] for suffix in ("_impl", "_barrel")])
                self.assertCountEqual([e["module"] for e in result["exports"]],
                                      [nodes[sid]["logicalPath"] for sid in ("template", "variant")])
                self.assertCountEqual([e.get("runtimeClones", 0) for e in result["exports"]], [1, 0])
                self.assertCountEqual([(c["caller"], c["targetModule"]) for c in result["calls"]],
                                      [(nodes[sid + "_caller"]["logicalPath"], nodes[sid]["logicalPath"])
                                       for sid in ("copy", "template")])
            finally:
                if idx._db is not None:
                    idx._db.close()

    def test_legacy_schema_cap_recovers_owner_and_sibling_from_indexed_copies(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_pkg.fast_index import write_query_sqlite
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg.mcp import _dispatch_tool
        self.fixture.nodes.append(dict(id="world", name="Workspace", className="Workspace", parentId=None))
        src = "return {\n    A = {\n        Damage = 10,\n    },\n    B = {\n        Damage = 20,\n    },\n}\n"
        self.fixture.add("original", "ItemData", "specials", src)
        for i in range(30):
            self.fixture.add(f"copy{i:02}", "ItemData", "world", src)
        self.fixture.add("other", "ItemData", "world", src.replace("Damage", "Speed"))
        graph = self.fixture.write().graph()
        self.assertCountEqual([s["id"] for s in graph["dataSchemas"]], ["original", "other"])
        # Older indexes could spend all 24 slots on copies before reaching the owner.
        nodes = {n["id"]: n for n in graph["nodes"]}
        schema = next(s for s in graph["dataSchemas"] if s["id"] == "original")
        graph["dataSchemas"] = [dict(schema, id=sid, logicalPath=nodes[sid]["logicalPath"])
                                for sid in sorted(graph["dedup"]["canonicalMap"])[:24]]
        folder = self.fixture.root / "_ref"
        raw = ref.json_bytes(graph)
        (folder / "graph.json").write_bytes(raw)
        write_query_sqlite(folder, graph, raw)
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                for sid in ("original", "copy00", "copy29", "other"):
                    result = _dispatch_tool(idx, "get_script", {"view": "data", "query": sid})
                    self.assertEqual(result["logicalPath"], nodes[sid]["logicalPath"])
                    self.assertEqual(result["unionSchema"], None if sid == "other" else {"Damage": "number"})
                if fast:
                    self.assertFalse(idx._full_loaded)
            finally:
                if idx._db is not None:
                    idx._db.close()

    def test_clone_schema_preserves_query_by_copy(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.nodes.append(dict(id="world", name="Workspace", className="Workspace", parentId=None))
        src = "return {\n" + "".join(
            f"    {key} = {{\n        Damage = 10,\n    }},\n" for key in ("Sword", "Shield", "Bow")
        ) + "}\n"
        self.fixture.add("template", "ItemData", "specials", src)
        self.fixture.add("copy1", "ItemData", "world", src)
        self.fixture.add("copy2", "ItemData", "world", src)
        self.fixture.add("variant", "ItemData", "world", src.replace("10", "11"))
        graph = self.fixture.write().graph()
        self.assertCountEqual([s["id"] for s in graph["dataSchemas"]], ["template", "variant"])
        nodes = {n["id"]: n for n in graph["nodes"]}
        shared = nodes["template"]["readableFile"]
        self.assertEqual(nodes["copy1"]["readableFile"], shared)
        self.assertEqual(nodes["copy2"]["readableFile"], shared)
        self.assertNotEqual(nodes["variant"]["readableFile"], shared)
        ref_dir = self.fixture.root / "_ref"
        self.assertEqual(len(list((ref_dir / "readable").rglob("ItemData*.luau"))), 2)
        self.assertIn("clones: 2", (ref_dir / shared).read_text(encoding="utf-8").splitlines()[0])
        index = "".join(path.read_text(encoding="utf-8") for path in (ref_dir / "index").glob("*.md"))
        self.assertIn("src/copy2/init.luau", index)
        self.assertIn("Source dùng chung", index)
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                from potassium_ref_query_pkg.mcp import _dispatch_tool
                result = _dispatch_tool(idx, "search", {"mode": "text", "query": "Damage = ", "limit": 4})
                matches = result["matches"]
                self.assertEqual([m["script"] for m in matches],
                                 [nodes["template"]["logicalPath"]] * 3 + [nodes["variant"]["logicalPath"]])
                self.assertEqual(matches[0]["runtimeClones"], 2)
                self.assertNotIn("runtimeClones", matches[-1])
                self.assertEqual(idx.search_scripts(r"Damage = 1[01]")["count"], 6)
                if fast:
                    self.assertFalse(idx._full_loaded)
                copy = idx.read_script_lines("copy2", 2, 3)
                self.assertEqual(copy["logicalPath"], nodes["copy2"]["logicalPath"])
                self.assertEqual(copy["content"], idx.read_script_lines("template", 2, 3)["content"])
                self.assertIn("Damage = 10", copy["content"])
                schema = idx.inspect_data_table("template")["unionSchema"]
                self.assertTrue(schema)
                self.assertEqual(idx.inspect_data_table("copy2")["unionSchema"], schema)
                self.assertEqual(idx.get_script_dossier("template")["runtimeClones"], 2)
                self.assertEqual(idx.get_script_dossier("copy1")["runtimeCloneOf"], "template")
                self.assertNotIn("runtimeClones", idx.get_script_dossier("variant"))
                if not fast:
                    idx.nodes["copy1"]["runtimeCloneOf"] = "absent"
                    idx.nodes["copy2"]["readableFile"] = nodes["variant"]["readableFile"]
                    self.assertEqual(idx.search_scripts("Damage = ")["count"], 12)
            finally:
                if idx._db is not None:
                    idx._db.close()

    def test_library_package_filtering_and_runtime_clone_deduplication(self):
        self.fixture.nodes.extend([
            dict(id="pkgs", name="Packages", className="Folder", parentId="root"),
            dict(id="sgui", name="StarterGui", className="StarterGui", parentId=None),
            dict(id="plrs", name="Players", className="Players", parentId=None),
            dict(id="plr1", name="Hero", className="Player", parentId="plrs"),
            dict(id="pgui", name="PlayerGui", className="PlayerGui", parentId="plr1"),
        ])
        self.fixture.add("react", "react", "pkgs", "local R = {}\nfunction R.createElement() end\nreturn R\n")
        self.fixture.add("sound", "SoundManager", "movement", "local S = {}\nfunction S.Play() end\nreturn S\n")
        gui_src = (
            'local React = require(game.ReplicatedStorage.Packages.react)\n'
            'local Sound = require(game.ReplicatedStorage.Movement.SoundManager)\n'
            'local UIS = game:GetService("UserInputService")\n'
            'UIS.InputBegan:Connect(function()\n'
            '    React.createElement("Frame")\n'
            '    Sound.Play("Click")\n'
            '    game.ReplicatedStorage.Remotes.Action:FireServer("GuiClick")\n'
            'end)\n'
        )
        self.fixture.add("gui_tpl", "MainGuiCore", "sgui", gui_src, cls="LocalScript")
        self.fixture.add("gui_clone", "MainGuiCore", "pgui", gui_src, cls="LocalScript")
        self.fixture.write()
        # Attach live gameContext.runtimeConnections to manifest and verify [observed-runtime] fusion.
        manifest_path = self.fixture.root / "studio-import-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["gameContext"] = {
            "runtimeConnections": [{
                "remotePath": "ReplicatedStorage.Remotes.Action",
                "remoteName": "Action",
                "signal": "OnClientEvent",
                "script": "StarterGui.MainGuiCore",
                "funcName": "HandleAction",
                "line": 42,
                "constants": ["GuiClick"],
            }]
        }
        manifest_path.write_bytes(ref.json_bytes(manifest))
        graph = self.fixture.graph()
        self.assertEqual(graph["dedup"]["runtimeClones"], 1)
        self.assertEqual(graph["dedup"]["canonicalMap"].get("gui_clone"), "gui_tpl")
        # Flows must collapse the runtime clone so MainGuiCore appears only once with runtimeClones=1.
        gui_flows = [f for f in graph["flows"] if f["logicalPath"].endswith("MainGuiCore")]
        self.assertEqual(len(gui_flows), 1)
        self.assertEqual(gui_flows[0]["script"], "gui_tpl")
        self.assertEqual(gui_flows[0].get("runtimeClones"), 1)
        # Gameplay hubs must rank SoundManager ahead of React library hub in GAME-BRAIN.md.
        brain_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("SoundManager", brain_md)
        self.assertIn("Library/Package hubs separated", brain_md)
        flows_md = (self.fixture.root / "_ref/FLOWS.md").read_text(encoding="utf-8")
        self.assertIn("SoundManager.Play", flows_md)
        self.assertIn("Library/Package symbols separated", flows_md)
        # PROTOCOL.md must fuse gameContext.runtimeConnections as [observed-runtime] and dedup clone sends (1 send, not 2).
        action_proto = next(p for p in graph["protocol"] if p["id"] == "remote")
        self.assertEqual(len(action_proto["sends"]), 1)
        self.assertTrue(action_proto.get("observedSamples"))
        self.assertIn("HandleAction:42", action_proto["observedSamples"][0]["args"])

    def test_cross_module_constant_exports_local_tables_and_data_table_query(self):
        self.fixture.add(
            "proto_cfg",
            "Protocol",
            "specials",
            'local P = { FOLDER_NAME = "Remotes", EVENT_NAME = "Action", ITEMS = { Sword = { Damage = 35, Rare = true } } }\nreturn P\n',
        )
        client_src = (
            'local RS = game:GetService("ReplicatedStorage")\n'
            'local Proto = require(script.Parent.Protocol)\n'
            'local folder = RS:WaitForChild(Proto.FOLDER_NAME)\n'
            'local ev = folder:WaitForChild(Proto.EVENT_NAME)\n'
            'local localTbl = { Direct = ev }\n'
            'localTbl.Direct:FireServer("Wave4")\n'
            'return {}\n'
        )
        graph, analysis = self.analyze(client_src, "LocalScript")
        self.assertEqual(analysis["parseStatus"], "ok")
        self.assertEqual(len(analysis["remotes"]), 1)
        self.assertEqual(analysis["remotes"][0]["target"], "remote")
        self.assertEqual(analysis["remotes"][0]["evidence"], "static-source")
        # Also verify inspect_data_table via CLI query
        self.fixture.add(
            "item_db",
            "ItemDatabase",
            "specials",
            'return {\n    ["Katana"] = {\n        Damage = 55,\n        Weight = 2.5,\n    },\n    ["Medkit"] = {\n        Heal = 40,\n    },\n}\n',
        )
        self.fixture.write()
        self.fixture.graph()
        query_script = ROOT / "scripts/potassium_ref_query.py"
        proc_tbl = subprocess.run(
            [sys.executable, str(query_script), "query", str(self.fixture.root), "table", "ItemDatabase", "Katana"],
            capture_output=True, text=True, check=True,
        )
        tbl_out = json.loads(proc_tbl.stdout)
        self.assertTrue(tbl_out["found"])
        self.assertEqual(tbl_out["count"], 1)
        self.assertEqual(tbl_out["entries"][0]["key"], "Katana")
        self.assertEqual(tbl_out["entries"][0]["fields"].get("Damage"), "55")

    def test_wave5_state_bus_classes_dossier_health_and_barrel_reexport(self):
        # 1) OOP metatable class with constructor, methods, fields, __type, and attribute writer
        self.fixture.add(
            "signal_cls",
            "Signal",
            "specials",
            '-- Decompiled with Potassium\'s decompiler.\n'
            'local CS = game:GetService("CollectionService")\n'
            'local u1 = {}\n'
            'u1.__index = u1\n'
            'u1.__type = "Signal"\n'
            'function u1.new(name)\n'
            '    return setmetatable({ Name = name, Connections = {} }, u1)\n'
            'end\n'
            'function u1:Fire(payload)\n'
            '    workspace:SetAttribute("CombatState", payload)\n'
            '    CS:AddTag(workspace, "ActiveBoss")\n'
            'end\n'
            'return u1\n',
        )
        # 2) Barrel re-export module (`return require(script.Parent.Signal)`)
        self.fixture.add(
            "signal_barrel",
            "SignalIndex",
            "specials",
            'return require(script.Parent.Signal)\n',
        )
        # 3) Consumer script reading/listening to CombatState & ActiveBoss
        self.fixture.add(
            "hud_consumer",
            "HudConsumer",
            "specials",
            '-- Decompiled with Tovek.\n'
            'local CS = game:GetService("CollectionService")\n'
            'local Sig = require(script.Parent.SignalIndex)\n'
            'workspace:GetAttributeChangedSignal("CombatState"):Connect(function()\n'
            '    local v1 = workspace:GetAttribute("CombatState")\n'
            '    print(v1)\n'
            'end)\n'
            'CS:GetInstanceAddedSignal("ActiveBoss"):Connect(function(inst)\n'
            '    print(inst)\n'
            'end)\n'
            'return {}\n',
            cls="LocalScript",
        )
        self.fixture.write()
        graph = self.fixture.graph()

        # Verify barrel re-export resolved cleanly
        self.assertEqual(graph["scripts"]["signal_barrel"]["exportsStatus"], "re-export")
        self.assertEqual(graph["scripts"]["signal_barrel"]["reexportOf"], "signal_cls")

        # Verify State Bus links Writer -> Reader/Listener across scripts
        attr_bus = {a["key"]: a for a in graph["stateBus"]["attributes"]}
        self.assertIn("CombatState", attr_bus)
        self.assertTrue(attr_bus["CombatState"]["crossScriptBus"])
        self.assertEqual(attr_bus["CombatState"]["writerCount"], 1)
        self.assertEqual(attr_bus["CombatState"]["listenerCount"], 1)

        tag_bus = {t["key"]: t for t in graph["stateBus"]["tags"]}
        self.assertIn("ActiveBoss", tag_bus)
        self.assertTrue(tag_bus["ActiveBoss"]["crossScriptBus"])

        # Verify OOP class catalog
        sig_classes = [c for c in graph["classes"] if c["name"] == "Signal"]
        self.assertEqual(len(sig_classes), 1)
        self.assertIn("Fire", [m["name"] for m in sig_classes[0]["methods"]])
        self.assertIn("Connections", sig_classes[0]["fields"])

        # Verify generated summary docs exist and respect 10KB budget
        self.assertIn("CombatState", (self.fixture.root / "_ref/STATE-BUS.md").read_text(encoding="utf-8"))
        self.assertIn("Signal", (self.fixture.root / "_ref/CLASSES.md").read_text(encoding="utf-8"))

        # Verify new CLI query tools: statebus, classes, dossier, health, graph, path, impact, --compact
        query_script = ROOT / "scripts/potassium_ref_query.py"
        for subcmd, needle in (
            (["statebus", "CombatState"], "crossScriptBus"),
            (["classes", "Signal"], "Connections"),
            (["dossier", "Signal"], "functionOutline"),
            (["health"], "provenanceCounts"),
            (["graph", "CombatState", "2", "compact", "--compact"], "flowchart LR"),
            (["path", "Signal", "HudConsumer"], "CombatState"),
            (["impact", "Signal", "2"], "upstreamCount"),
        ):
            proc = subprocess.run(
                [sys.executable, str(query_script), "query", str(self.fixture.root), *subcmd],
                capture_output=True, text=True, check=True,
            )
            self.assertIn(needle, proc.stdout)

        # Verify GRAPHS.md generated with PASS integrity and strictly quoted Mermaid labels
        graphs_md = (self.fixture.root / "_ref/GRAPHS.md").read_text(encoding="utf-8")
        self.assertIn("Graph integrity: **PASS**", graphs_md)
        self.assertIn("```mermaid", graphs_md)
        self.assertIn("CombatState", graphs_md)

        # Verify tail-preserving path shortening and duplicate remote leaf disambiguation
        from potassium_ref_pkg.model import shorten_path
        from potassium_ref_pkg.render import _disambiguate_remote_labels
        short_lbl = shorten_path("StarterGui/MainGui/Frames/Shop/Tabs/Store/RotatingShopCore", 36)
        self.assertTrue(short_lbl.startswith(".../"))
        self.assertTrue(short_lbl.endswith("RotatingShopCore"))
        self.assertLessEqual(len(short_lbl), 36)
        disambig = _disambiguate_remote_labels([
            "ReplicatedStorage/Events/Loot/LootObject",
            "ReplicatedStorage/Events/Combat/Ping",
            "ReplicatedStorage/Events/Map/Ping",
            "ReplicatedStorage/Events/Map/Ping",
        ])
        self.assertEqual(disambig, ["LootObject", "Combat/Ping", "Map/Ping"])

    def test_diff_protocol_order_and_tag_only_changes(self):
        from potassium_ref_query_pkg.diff_engine import semantic_diff_workspaces, format_diff_markdown
        old, new = self.base / "old", self.base / "new"
        def write(root, commands, tag):
            folder = root / "_ref"
            folder.mkdir(parents=True, exist_ok=True)
            graph = dict(nodes=[], protocol=[dict(logicalPath="Shared", commands=row) for row in commands],
                         stateBus=dict(tags=[dict(key=tag)]))
            (folder / "graph.json").write_bytes(ref.json_bytes(graph))
        write(old, [["A", "Common"], ["B", "Common"]], "OldTag")
        write(new, [["B", "Common"], ["A", "Common"]], "NewTag")
        diff = semantic_diff_workspaces(old, new)
        self.assertEqual(diff["remotes"]["commandChanges"], [])
        report = format_diff_markdown(diff)
        self.assertIn("NewTag", report)
        self.assertIn("OldTag", report)
        write(new, [["C"], ["B", "Common"]], "NewTag")
        changes = semantic_diff_workspaces(old, new)["remotes"]["commandChanges"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["addedCommands"], ["C"])
        self.assertEqual(changes[0]["removedCommands"], ["A"])

    def test_table_diff_missing_duplicate_and_partial_sources(self):
        from potassium_ref_query_pkg.diff_engine import semantic_diff_workspaces, format_diff_markdown
        for side in ("old", "new"):
            root = self.base / side / "_ref"
            (root / "readable").mkdir(parents=True)
            tables = []
            for key in ("Missing", "Partial", "Exact", "Duplicate", "Duplicate"):
                rel = f"readable/{key}.luau"
                tables.append(dict(logicalPath=key, readableFile=rel))
                if key == "Missing" and side == "new":
                    continue
                body = "return {\n    A = 1,\n}\n"
                if key in ("Partial", "Exact"):
                    keys = list(range(401 if key == "Partial" else 400))
                    if side == "new":
                        keys.reverse()
                    body = "return {\n" + "".join(f"    K{i} = {i},\n" for i in keys) + "}\n"
                (root / rel).write_text(body, encoding="utf-8")
            graph = dict(headerLines=0, nodes=[], mechanics=dict(dataTables=tables))
            (root / "graph.json").write_bytes(ref.json_bytes(graph))
        diff = semantic_diff_workspaces(self.base / "old", self.base / "new")
        self.assertEqual(diff["dataTableDiffs"], [])
        coverage = diff["tableCoverage"]
        self.assertEqual(coverage["unavailable"], ["Missing"])
        self.assertEqual(coverage["ambiguous"], ["Duplicate"])
        self.assertEqual(coverage["partial"], ["Partial"])
        self.assertIn("unavailable", format_diff_markdown(diff))

    def test_table_diff_prioritizes_changed_modules(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        for side, damage in (("old", 1), ("new", 2)):
            ws = Fixture(self.base / side)
            for i in range(32):
                value = damage if i == 31 else 1
                ws.add(f"t{i}", f"ItemData{i:02d}", "specials",
                       "return {\n" + "".join(f"    {k} = {{\n        Damage = {value},\n    }},\n"
                                               for k in ("Sword", "Bow", "Rod")) + "}\n")
            ws.write().graph()
        diff = GameRefIndex(ws.root).get_update_diff(str(self.base / "old"))
        self.assertEqual(diff["summary"]["dataTablesChanged"], 1)
        self.assertTrue(diff["dataTableDiffs"][0]["module"].endswith("ItemData31"))
        self.assertEqual(diff["tableCoverage"]["identical"], 31)
        self.assertEqual(diff["tableCoverage"]["deferred"], 0)

    def test_script_churn_graph_fallback(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        old = self.fixture
        new = Fixture(self.base / "new")
        old.add("same", "Shared", "specials", "return 1")
        new.add("renumbered", "Shared", "specials", "return 2")
        new.add("extra", "NewModule", "specials", "return 3")
        old.write().graph()
        new.write().graph()
        idx = GameRefIndex(new.root)
        for ws in (old, new):
            (ws.root / "_ref/hashes.json").unlink()
            diff = idx.get_update_diff(str(old.root), as_markdown=True)
            self.assertEqual(diff["summary"]["scriptsAdded"], 1)
            self.assertEqual(diff["summary"]["scriptsRemoved"], 0)
            self.assertFalse(diff["summary"]["scriptHashesCompared"])
            self.assertTrue(diff["scripts"]["added"][0].endswith("/NewModule"))
            reverse = GameRefIndex(old.root).get_update_diff(str(new.root))
            self.assertEqual(reverse["scripts"]["removed"], diff["scripts"]["added"])
            self.assertEqual(reverse["summary"]["scriptsAdded"], 0)
            self.assertEqual(diff["scripts"]["comparison"], "paths-only")
            self.assertIn("modifications unknown", diff["markdown"])

    def test_script_churn_stale_hashes_same_paths(self):
        from potassium_ref_query_pkg.diff_engine import semantic_diff_workspaces
        old = self.fixture
        new = Fixture(self.base / "new")
        for ws, value in ((old, 1), (new, 2)):
            ws.add("same", "Shared", "specials", f"return {value}")
            ws.write().graph()
        self.assertEqual(semantic_diff_workspaces(old.root, new.root)["summary"]["scriptsModified"], 1)
        (new.root / "_ref/hashes.json").write_bytes((old.root / "_ref/hashes.json").read_bytes())
        diff = semantic_diff_workspaces(old.root, new.root)
        self.assertEqual(diff["scripts"]["comparison"], "paths-only")
        with self.assertRaisesRegex(ref.RefError, "do not match"):
            old.graph(previous=new.root)

    def test_script_churn_incomplete_hashes(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        old = self.fixture
        new = Fixture(self.base / "new")
        old.add("same", "Shared", "specials", "return 1")
        new.add("same", "Shared", "specials", "return 2")
        new.add("extra", "NewModule", "specials", "return 3")
        old.write().graph()
        new.write().graph()
        path = old.root / "_ref/hashes.json"
        original = path.read_bytes()
        rows = json.loads(original)["scripts"]
        idx = GameRefIndex(new.root)
        for bad in (rows[:-1], [rows[0], rows[0]], [rows[0], dict(rows[1], sha256="bad")],
                    [rows[0], dict(rows[1], pathSegments=["Wrong"])], [None], None, "{"):
            with self.subTest(bad=type(bad).__name__):
                path.write_bytes(b"{" if bad == "{" else ref.json_bytes({"scripts": bad}))
                diff = idx.get_update_diff(str(old.root), as_markdown=True)
                self.assertEqual(diff["summary"]["scriptsAdded"], 1)
                self.assertEqual(diff["summary"]["scriptsRemoved"], 0)
                self.assertEqual(diff["scripts"]["comparison"], "paths-only")
                self.assertIn("modifications unknown", diff["markdown"])
        path.write_bytes(original)
        self.assertEqual(idx.get_update_diff(str(old.root))["summary"]["scriptsModified"], 1)

    def test_script_churn_duplicate_order_and_counts(self):
        from potassium_ref_query_pkg.diff_engine import semantic_diff_workspaces
        old = self.fixture
        new = Fixture(self.base / "new")
        for ws, values in ((old, (1, 2, 3)), (new, (4, 3))):
            for i, value in enumerate(values):
                ws.add(f"m{i}", "Shared", "specials", f"return {value}")
            ws.write().graph()
        diff = semantic_diff_workspaces(old.root, new.root)
        self.assertEqual(diff["summary"]["scriptsRemoved"], 1)
        self.assertEqual(diff["summary"]["scriptsModified"], 1)
        path = old.root / "_ref/hashes.json"
        hashes = json.loads(path.read_bytes())
        hashes["scripts"].reverse()
        path.write_bytes(ref.json_bytes(hashes))
        self.assertEqual(diff, semantic_diff_workspaces(old.root, new.root))

    def test_wave7_ui_map_and_semantic_update_diff(self):
        # Build v1 workspace with StarterGui/ShopGui + ItemDatabase (Katana Damage=55)
        self.fixture.nodes.extend([
            dict(id="sg_root", name="StarterGui", className="StarterGui", parentId=None),
            dict(id="shop_gui", name="ShopGui", className="ScreenGui", parentId="sg_root"),
        ])
        self.fixture.add(
            "shop_ctrl",
            "ShopController",
            "shop_gui",
            'local RS = game:GetService("ReplicatedStorage")\n'
            'local btn = script.Parent:WaitForChild("BuyButton")\n'
            'btn.MouseButton1Click:Connect(function()\n'
            '    RS.Remotes.Action:FireServer("BuyItem")\n'
            'end)\n',
            cls="LocalScript",
        )
        self.fixture.add(
            "items_db",
            "ItemDatabase",
            "specials",
            'return {\n    ["Katana"] = {\n        Damage = 55,\n        Weight = 2.5,\n    },\n    ["Medkit"] = {\n        Heal = 40,\n    },\n}\n',
        )
        self.fixture.write()
        g1 = self.fixture.graph()
        self.assertTrue((self.fixture.root / "_ref/UI-MAP.md").is_file())
        self.assertTrue(any(u["screenGui"] == "ShopGui" for u in g1.get("uiMap", [])))
        ui_md = (self.fixture.root / "_ref/UI-MAP.md").read_text(encoding="utf-8")
        self.assertIn("ShopGui", ui_md)
        self.assertIn("BuyButton", ui_md)

        # Build v2 workspace with Katana Damage nerfed/buffed 55 -> 62 + new LaserSword + new command
        v2_dir = self.fixture.root.parent / "v2_export"
        v2 = Fixture(v2_dir)
        v2.nodes.extend([
            dict(id="sg_root", name="StarterGui", className="StarterGui", parentId=None),
            dict(id="shop_gui", name="ShopGui", className="ScreenGui", parentId="sg_root"),
        ])
        v2.add(
            "shop_ctrl",
            "ShopController",
            "shop_gui",
            'local RS = game:GetService("ReplicatedStorage")\n'
            'local btn = script.Parent:WaitForChild("BuyButton")\n'
            'btn.MouseButton1Click:Connect(function()\n'
            '    RS.Remotes.Action:FireServer("BuyItem")\n'
            '    RS.Remotes.Action:FireServer("BuyBundle")\n'
            'end)\n',
            cls="LocalScript",
        )
        v2.add(
            "items_db",
            "ItemDatabase",
            "specials",
            'return {\n    ["Katana"] = {\n        Damage = 62,\n        Weight = 2.5,\n    },\n    ["Medkit"] = {\n        Heal = 40,\n    },\n    ["LaserSword"] = {\n        Damage = 90,\n    },\n}\n',
        )
        v2.write().graph()

        query_script = ROOT / "scripts/potassium_ref_query.py"
        # Verify uimap query
        proc_ui = subprocess.run(
            [sys.executable, str(query_script), "query", str(v2_dir), "uimap", "ShopGui"],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("BuyButton", proc_ui.stdout)
        # Verify semantic update diff query
        proc_diff = subprocess.run(
            [sys.executable, str(query_script), "query", str(v2_dir), "diff", str(self.fixture.root)],
            capture_output=True, text=True, check=True,
        )
        diff_obj = json.loads(proc_diff.stdout)
        self.assertEqual(diff_obj["summary"]["dataTablesChanged"], 1)
        td = diff_obj["dataTableDiffs"][0]
        self.assertIn("LaserSword", td["addedEntries"])
        self.assertTrue(any(fc["entry"] == "Katana" and fc["field"] == "Damage" and fc["old"] == "55" and fc["new"] == "62" for fc in td["fieldChanges"]))
        self.assertTrue(any("BuyBundle" in rc["addedCommands"] for rc in diff_obj["remotes"]["commandChanges"]))

    def test_metatable_proxy_autoloader_and_remote_registry(self):
        # Simulates framework games (e.g. Knit / Survive 99 Nights):
        # Client.__index auto-loads descendant ModuleScripts (Client.Events)
        # Events.__index wraps ReplicatedStorage.Remotes:FindFirstChild(name)
        self.fixture.nodes.extend([
            {"id": "util_dir", "parentId": "specials", "name": "UtilityModules", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "iface_dir", "parentId": "specials", "name": "Interface", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
        ])
        self.fixture.add(
            "client_hub",
            "Client",
            "specials",
            'local M = {}\n'
            'local cache = {}\n'
            'for _, c in pairs(script:GetDescendants()) do\n'
            '    if c:IsA("ModuleScript") then cache[c.Name] = c end\n'
            'end\n'
            'setmetatable(M, { __index = function(_, k) return require(cache[k]) end })\n'
            'return M\n',
        )
        self.fixture.nodes.append(
            {"id": "util_sub", "parentId": "client_hub", "name": "UtilityModules", "className": "Folder", "rojoFile": None, "status": "container", "error": None}
        )
        self.fixture.add(
            "events_proxy",
            "Events",
            "util_sub",
            'local E = {}\n'
            'local Remotes = game:GetService("ReplicatedStorage").Remotes\n'
            'local function AddEvent(name)\n'
            '    local r = Remotes:FindFirstChild(name)\n'
            '    return r\n'
            'end\n'
            'setmetatable(E, { __index = function(_, k) return AddEvent(k) end })\n'
            'return E\n',
        )
        self.fixture.add(
            "hud_ctrl",
            "ShopHUD",
            "iface_dir",
            'local Client = require(script.Parent.Parent.Client)\n'
            'Client.Events.Action:FireServer("Buy")\n'
            'Client.Events.Action:Connect(function(res) print(res) end)\n'
            'return {}\n',
        )
        self.fixture.write()
        graph = self.fixture.graph()
        rems = graph["scripts"]["hud_ctrl"]["remotes"]
        apis = {(e["target"], e["api"], e["mode"], e["evidence"]) for e in rems}
        self.assertIn(("remote", "FireServer", "send", "static-proxy-registry"), apis)
        self.assertIn(("remote", "Proxy:Connect", "listen", "static-proxy-registry"), apis)
        # Verify framework UI controller appears in uiMap
        ui_names = {item["screenGui"] for item in graph["uiMap"]}
        self.assertIn("Interface/ShopHUD", ui_names)

    def test_network_remote_ceiling_breakthroughs_and_live_upvalues(self):
        # Exercises all 7 Wave 8 network-remote resolution breakthroughs:
        # 1) Guarded `and`/`or` short-circuit (`RS and RS:WaitForChild(...)`)
        # 2) `ChildAdded` name-guard narrowing (`if c.Name == "Action" then c:FireServer(...) end`)
        # 3) Local helper parameter propagation (`local function hook(r) r.OnClientEvent:Connect(...) end; hook(Action)`)
        # 4) Single-target reassignment convergence + lazy `Instance.new` singleton
        # 5) Literal-across-newline `(nil).Enabled = false` syntax recovery
        # 6) Live GC upvalue remote binding fusion (`gameContext.runtimeRemoteBindings`)
        self.fixture.add(
            "ceiling_test",
            "CeilingTest",
            "specials",
            'local RS = game:GetService("ReplicatedStorage")\n'
            'local Remotes = RS:WaitForChild("Remotes")\n'
            'local guarded = Remotes and Remotes:WaitForChild("Action")\n'
            'guarded:FireServer("and_guard")\n'
            'local function hook(r)\n'
            '    r.OnClientEvent:Connect(function(x) print(x) end)\n'
            'end\n'
            'local existing = Remotes:FindFirstChild("Action")\n'
            'if existing then hook(existing) end\n'
            'Remotes.ChildAdded:Connect(function(ch)\n'
            '    if ch.Name == "Action" and ch:IsA("RemoteEvent") then\n'
            '        ch:FireServer("child_added")\n'
            '    end\n'
            'end)\n'
            'local lazy = Remotes:FindFirstChild("Action")\n'
            'if not lazy then\n'
            '    lazy = Instance.new("RemoteEvent")\n'
            '    lazy.Name = "Action"\n'
            '    lazy.Parent = Remotes\n'
            'end\n'
            'lazy:FireServer("lazy_singleton")\n'
            'local late = nil\n'
            'late = Remotes:WaitForChild("Action")\n'
            'late:FireServer("late_init")\n'
            'late = nil\n'
            'local _ = (nil)\n'
            '(nil).Enabled = false\n'
            'return {}\n',
            cls="LocalScript",
        )
        # Separate obfuscated/dynamic script that has ZERO static remote edges,
        # linked via live GC upvalue introspection (`runtimeRemoteBindings`).
        self.fixture.add(
            "obf_dyn",
            "ObfDyn",
            "specials",
            'local function run(x) return x end\nreturn run\n',
            cls="ModuleScript",
        )
        self.fixture.write()
        # Inject live upvalue binding into studio-import-manifest.json
        mpath = self.fixture.root / "studio-import-manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mdata["gameContext"] = {
            "runtimeRemoteBindings": [
                {
                    "script": "ReplicatedStorage/Movement/Specials/ObfDyn",
                    "remotePath": "ReplicatedStorage/Remotes/Action",
                    "remoteName": "Action",
                    "remoteClass": "RemoteEvent",
                    "funcName": "run",
                    "line": 1,
                }
            ]
        }
        mpath.write_text(json.dumps(mdata), encoding="utf-8")

        graph = self.fixture.graph()
        an = graph["scripts"]["ceiling_test"]
        self.assertEqual(an["parseStatus"], "ok")
        self.assertEqual(len(an["remotes"]), 5)
        self.assertEqual(graph["stats"]["remoteBreakdown"]["network"]["percent"], 100.0)
        self.assertEqual(graph["stats"]["remoteBreakdown"]["observedUpvalueEdges"], 1)
        upv_edges = [e for e in graph["edges"] if e.get("evidence") == "observed-upvalue"]
        self.assertEqual(len(upv_edges), 1)
        self.assertEqual(upv_edges[0]["source"], "obf_dyn")
        self.assertEqual(upv_edges[0]["target"], "remote")

    def test_wave9_spec_all_12_upgrades(self):
        # Covers P0 #1-#4, P1 #5-#8, P2 #9-#12 + dead Luau-inlined helper skip
        self.fixture.nodes.extend([
            {"id": "pm_dir", "parentId": "specials", "name": "PlayerModule", "className": "ModuleScript", "rojoFile": None, "status": "container", "error": None},
            {"id": "pl_root", "parentId": None, "name": "Players", "className": "Players", "rojoFile": None, "status": "container", "error": None},
            {"id": "pl_user", "parentId": "pl_root", "name": "SomeTestAccount", "className": "Player", "rojoFile": None, "status": "container", "error": None},
            {"id": "pl_gui", "parentId": "pl_user", "name": "PlayerGui", "className": "PlayerGui", "rojoFile": None, "status": "container", "error": None},
        ])
        self.fixture.add(
            "pm_cam",
            "CameraUtils",
            "pm_dir",
            'local CameraUtils = {}\nCameraUtils.__index = CameraUtils\nfunction CameraUtils.new() return setmetatable({}, CameraUtils) end\nreturn CameraUtils\n',
        )
        self.fixture.add(
            "shared_bullet",
            "BulletHandler",
            "specials",
            'local RS = game:GetService("ReplicatedStorage")\n'
            'local RunService = game:GetService("RunService")\n'
            'local Action = RS.Remotes.Action\n'
            'local M = {}\nM.__index = M\n'
            'local FROZEN = table.freeze({ MaxRange = 500 })\n'
            'local function deadInlined(p99)\n'
            '    p99:FireServer("never_called_dead")\n'
            'end\n'
            'function M.PrepareSettings(cfg)\n'
            '    cfg.Firing = true\n'
            '    if RunService:IsServer() then\n'
            '        RS:SetAttribute("ShopRoundActive", true)\n'
            '        if (os.clock() - 0) < 0.1 then return end\n'
            '    elseif RunService:IsClient() then\n'
            '        local _ = RS:GetAttribute("ShopRoundActive")\n'
            '        Action:FireServer("Shoot", 1, 2, 3, 4, 5, 6)\n'
            '        Action:FireServer("rbxassetid://123456789")\n'
            '        Action.OnClientEvent:Connect(function(duration, stationPos) print(duration, stationPos) end)\n'
            '    end\n'
            '    return FROZEN\n'
            'end\n'
            'return M\n',
        )
        self.fixture.add(
            "acct_hud",
            "HudClient",
            "pl_gui",
            'local RS = game:GetService("ReplicatedStorage")\n'
            'local LP = game:GetService("Players").LocalPlayer\n'
            'LP:SetAttribute("FullScreenMenuOpen", false)\n'
            'local _ = RS:GetAttribute("ShopRoundActive")\n'
            'return {}\n',
            cls="LocalScript",
        )
        self.fixture.add(
            "item_db",
            "ItemDatabase",
            "specials",
            'return {\n'
            '    ["Katana"] = {\n'
            '        Type = "Melee",\n'
            '        Saveable = true,\n'
            '        Price = {\n'
            '            Buy = 500,\n'
            '        },\n'
            '    },\n'
            '    ["Medkit"] = {\n'
            '        Type = "Consumable",\n'
            '        Saveable = false,\n'
            '        Price = {\n'
            '            Buy = 120,\n'
            '        },\n'
            '    },\n'
            '}\n',
        )
        self.fixture.write()
        # Attach expanded Wave 9 live gameContext snapshot
        mpath = self.fixture.root / "studio-import-manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mdata["gameContext"] = {
            "replicatedStorageAttributes": {"ShopRoundActive": True},
            "workspaceAttributes": {"NightPhase": 3},
            "characterAttributes": {"Downed": False},
            "playerAttributes": {"FullScreenMenuOpen": {"type": "boolean", "value": False}},
            "proximityPrompts": [
                {"path": "Workspace.Stations.Shop1.Prompt", "actionText": "Open Shop", "objectText": "Vendor", "holdDuration": 0.5, "maxDistance": 12, "requiresLineOfSight": False, "enabled": True, "attributes": {"Tier": 2}},
                {"path": "Workspace.Stations.Shop2.Prompt", "actionText": "Open Shop", "objectText": "Vendor", "holdDuration": 0.5, "maxDistance": 12, "requiresLineOfSight": False, "enabled": True},
            ],
            "uiTree": [{"name": "MainGui", "className": "ScreenGui", "enabled": True, "children": [{"name": "BuyBtn", "className": "TextButton", "visible": True, "text": "Purchase"}]}],
            "worldTree": [{"name": "Mobs", "className": "Folder", "childCount": 12, "children": [{"name": "Zombie1", "className": "Model", "groupCount": 12, "attributes": {"HP": 100}}]}],
        }
        mpath.write_text(json.dumps(mdata), encoding="utf-8")

        graph = self.fixture.graph()
        ref_dir = self.fixture.root / "_ref"
        # P0 #1: Attribute Owner+Type + full statebus/list.md
        sb_md = (ref_dir / "STATE-BUS.md").read_text(encoding="utf-8")
        self.assertIn("ReplicatedStorage.ShopRoundActive: boolean", sb_md)
        self.assertTrue((ref_dir / "statebus/list.md").is_file())
        # P0 #2 & #3: Expanded live context + WORLD-TREE.md + UI-TREE.md
        mech_md = (ref_dir / "MECHANICS.md").read_text(encoding="utf-8")
        self.assertIn("ReplicatedStorage attributes", mech_md)
        self.assertIn("Character attributes", mech_md)
        self.assertIn("LOS=False", mech_md)
        wt_md = (ref_dir / "WORLD-TREE.md").read_text(encoding="utf-8")
        ut_md = (ref_dir / "UI-TREE.md").read_text(encoding="utf-8")
        self.assertIn("Zombie1", wt_md)
        self.assertIn("x12 sample", wt_md)
        self.assertIn("MainGui", ut_md)
        self.assertIn("Purchase", ut_md)
        # P0 #4: C->S inferred tuple, S->C params, asset URL filtered from commands
        proto_md = (ref_dir / "PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("C->S FireServer(", proto_md)
        self.assertIn("S->C OnClientEvent(", proto_md)
        self.assertIn("function(duration, stationPos)", (ref_dir / "protocol/list.md").read_text(encoding="utf-8"))
        self.assertNotIn("rbxassetid://123456789", proto_md)
        # P1 #5: Roblox Core PlayerModule collapsed out of gameplay classes
        cls_md = (ref_dir / "CLASSES.md").read_text(encoding="utf-8")
        self.assertIn("Roblox Core / Default PlayerModule (1)", cls_md)
        # P1 #6: Account username normalized in hashes & display
        hashes_txt = (ref_dir / "hashes.json").read_text(encoding="utf-8")
        self.assertIn("<LocalPlayer>", hashes_txt)
        self.assertNotIn("SomeTestAccount", hashes_txt)
        # P1 #8: Execution context badge in 10-line readable header
        bullet_rd = (ref_dir / "readable/ReplicatedStorage/Movement/Specials/BulletHandler.luau").read_text(encoding="utf-8")
        self.assertIn("context=shared (IsServer+IsClient)", bullet_rd.splitlines()[7])
        # P2 #10: DATA-SCHEMAS.md union schema + samples
        ds_md = (ref_dir / "DATA-SCHEMAS.md").read_text(encoding="utf-8")
        self.assertIn("Price: { Buy: number }", ds_md)
        self.assertIn("Katana", ds_md)
        # P2 #11: Static Pitfalls detected
        gb_md = (ref_dir / "GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("Static Pitfalls", gb_md)
        self.assertIn("mutates-param(cfg.Firing)", gb_md)
        self.assertIn("table.freeze", gb_md)
        # P2 #12: mcp-snippet.json created
        self.assertTrue((ref_dir / "mcp-snippet.json").is_file())
        # Dead Luau-inlined helper skipped cleanly -> 100% network resolution
        self.assertEqual(graph["stats"]["remoteBreakdown"]["deadInlinedHelperSites"], 1)
        self.assertEqual(graph["stats"]["remoteBreakdown"]["network"]["percent"], 100.0)

    def test_wave10_surface_sqlite_dehash_and_live_spy_fusion(self):
        self.fixture.nodes.append({"id": "shoot_rem", "parentId": "remotes", "name": "ShootWeapon", "className": "RemoteEvent", "rojoFile": None, "status": "remote", "error": None})
        self.fixture.add(
            "peodiz_mod",
            "PeodizService",
            "specials",
            'local F08cd6dc91a691dccdebaa138ead8ae84 = {}\n'
            'F08cd6dc91a691dccdebaa138ead8ae84.__index = F08cd6dc91a691dccdebaa138ead8ae84\n'
            'function F08cd6dc91a691dccdebaa138ead8ae84.new() return setmetatable({Speed = 16}, F08cd6dc91a691dccdebaa138ead8ae84) end\n'
            'function F08cd6dc91a691dccdebaa138ead8ae84:Dash(hum, cam)\n'
            '    hum.WalkSpeed = 32\n'
            '    cam.CFrame = CFrame.new(0, 5, 0)\n'
            'end\n'
            'return F08cd6dc91a691dccdebaa138ead8ae84\n',
        )
        self.fixture.add(
            "combat_cli",
            "CombatClient",
            "specials",
            'local UIS = game:GetService("UserInputService")\n'
            'local RS = game:GetService("RunService")\n'
            'local ReplicatedStorage = game:GetService("ReplicatedStorage")\n'
            'local Shoot = ReplicatedStorage.Remotes.ShootWeapon\n'
            'local lastShot = 0\n'
            'UIS.InputBegan:Connect(function(inp)\n'
            '    if inp.KeyCode == Enum.KeyCode.F then\n'
            '        if os.clock() - lastShot < 0.2 then return end\n'
            '        lastShot = os.clock()\n'
            '        Shoot:FireServer("Primary", Vector3.new(1, 2, 3), 42)\n'
            '    end\n'
            'end)\n'
            'RS.RenderStepped:Connect(function()\n'
            '    workspace.CurrentCamera.FieldOfView = 78\n'
            'end)\n',
            cls="LocalScript",
        )
        self.fixture.write()
        spy_file = self.fixture.root / "spy_wave10.jsonl"
        spy_file.write_text(
            json.dumps({
                "path": "ReplicatedStorage/Remotes/ShootWeapon",
                "name": "ShootWeapon",
                "api": "FireServer",
                "direction": "client->server",
                "args": ["Primary", "Vector3(1.00, 2.00, 3.00)", 42],
                "argTypes": ["string", "Vector3", "number"],
                "caller": "ReplicatedStorage/Movement/Specials/CombatClient",
            }) + "\n",
            encoding="utf-8",
        )
        ref.run(self.fixture.root, spy_log=spy_file)
        ref_dir = self.fixture.root / "_ref"
        # 1. De-hashed class name in CLASSES.md (no raw MD5 hash)
        cls_md = (ref_dir / "CLASSES.md").read_text(encoding="utf-8")
        self.assertIn("**PeodizService**", cls_md)
        self.assertNotIn("**F08cd6dc91a691dccdebaa138ead8ae84**", cls_md)
        # 2. INTERACTION-SURFACE.md rendered cleanly with Combat, physics mutators, keybinds, loops
        surf_md = (ref_dir / "INTERACTION-SURFACE.md").read_text(encoding="utf-8")
        self.assertIn("### Combat", surf_md)
        self.assertIn("ShootWeapon:FireServer(", surf_md)
        self.assertIn("[LIVE]", surf_md)
        self.assertIn("WalkSpeed", surf_md)
        self.assertIn("FieldOfView", surf_md)
        self.assertIn("[KEYBINDS.md](KEYBINDS.md)", surf_md)
        # 3. PROTOCOL.md shows [LIVE-VERIFIED] spy payload types & sample
        proto_md = (ref_dir / "PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("LIVE-VERIFIED", proto_md)
        self.assertIn("string, Vector3, number", proto_md)
        # 4. Deterministic SQLite fast index answers queries WITHOUT loading graph.json
        self.assertTrue((ref_dir / "query.sqlite").is_file())
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg.mcp import MCP_TOOLS
        fast_idx = GameRefIndex(self.fixture.root, fast=True)
        self.assertFalse(fast_idx._full_loaded)
        surf_res = fast_idx.get_interaction_surface("Combat")
        self.assertGreaterEqual(len(surf_res["entrypoints"]), 1)
        self.assertEqual(surf_res["entrypoints"][0]["name"], "ShootWeapon")
        self.assertTrue(surf_res["entrypoints"][0]["liveVerified"])
        proto_res = fast_idx.get_remote_protocol("ShootWeapon")
        self.assertEqual(proto_res["count"], 1)
        self.assertEqual(proto_res["remotes"][0]["liveSpy"]["observedArgTypes"], ["string", "Vector3", "number"])
        cls_res = fast_idx.get_classes("PeodizService")
        self.assertEqual(cls_res["count"], 1)
        # Still never needed to deserialize graph.json!
        self.assertFalse(fast_idx._full_loaded)
        self.assertEqual(len(MCP_TOOLS), 14)
        if fast_idx._db:
            fast_idx._db.close()

    def test_wave11_universal_remote_dispatcher_module(self):
        # Centralized remote wrapper module (like Bee Swarm's ReplicatedStorage/Events or Knit/Net)
        self.fixture.add(
            "disp_mod",
            "Events",
            "root",
            'local Children = script:GetChildren()\n'
            'local cache = {}\n'
            'local M = {}\n'
            'for _, v in pairs(Children) do cache[v.Name] = v end\n'
            'function M.ClientCall(name, ...)\n'
            '    local r = cache[name]\n'
            '    if r:IsA("RemoteFunction") then return r:InvokeServer(...) end\n'
            '    r:FireServer(...)\n'
            'end\n'
            'function M.ClientListen(name, cb)\n'
            '    local r = cache[name]\n'
            '    r.OnClientEvent:Connect(cb)\n'
            'end\n'
            'function M.ServerCall(name, plr, ...)\n'
            '    local r = cache[name]\n'
            '    r:FireClient(plr, ...)\n'
            'end\n'
            'return M\n',
        )
        self.fixture.nodes.extend([
            {"id": "d_rem1", "parentId": "disp_mod", "name": "ClaimHive", "className": "RemoteEvent", "rojoFile": None, "status": "remote", "error": None},
            {"id": "d_rem2", "parentId": "disp_mod", "name": "ItemPackageEvent", "className": "RemoteFunction", "rojoFile": None, "status": "remote", "error": None},
        ])
        self.fixture.add(
            "hive_cli",
            "HiveClient",
            "specials",
            'local Events = require(game:GetService("ReplicatedStorage").Events)\n'
            'Events.ClientCall("ClaimHive", 3)\n'
            'Events.ClientCall("ItemPackageEvent", "Equip", "PetalWand")\n'
            'Events.ClientListen("ClaimHive", function(slot, owner) return slot, owner end)\n'
            'Events.ServerCall("ClaimHive", targetPlr, "Sync")\n',
            cls="LocalScript",
        )
        self.fixture.write()
        graph = self.fixture.graph()
        rb = graph["stats"]["remoteBreakdown"]
        self.assertGreaterEqual(rb["dispatcherExact"], 4)
        self.assertEqual(rb["network"]["percent"], 100.0)
        proto_md = (self.fixture.root / "_ref/PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("ItemPackageEvent", proto_md)
        self.assertIn("C->S InvokeServer(", proto_md)
        self.assertIn("S->C OnClientEvent(", proto_md)
        self.assertIn("function(slot, owner)", (self.fixture.root / "_ref/protocol/list.md").read_text(encoding="utf-8"))
        self.assertIn("Equip", proto_md)

    def test_wave12_knit_rpc_oop_wrapper_and_family6_arch_detector(self):
        # Family #5A: Knit Services/ShopService/{RF,RE}/*
        self.fixture.nodes.extend([
            {"id": "knit_svcs", "parentId": "root", "name": "Services", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "shop_svc", "parentId": "knit_svcs", "name": "ShopService", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "shop_rf", "parentId": "shop_svc", "name": "RF", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "shop_re", "parentId": "shop_svc", "name": "RE", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "rf_buy", "parentId": "shop_rf", "name": "BuyItem", "className": "RemoteFunction", "rojoFile": None, "status": "remote", "error": None},
            {"id": "re_stock", "parentId": "shop_re", "name": "StockUpdated", "className": "RemoteEvent", "rojoFile": None, "status": "remote", "error": None},
            {"id": "rem_bullet", "parentId": "remotes", "name": "FireBullet", "className": "RemoteEvent", "rojoFile": None, "status": "remote", "error": None},
        ])
        self.fixture.add("knit_mod", "Knit", "root", 'local M = {}\nfunction M.GetService(n) return {} end\nreturn M\n')
        # Family #5B: BridgeNet2-style OOP Remote Wrapper module
        self.fixture.add(
            "bridge_mod",
            "BridgeNet2",
            "root",
            'local RS = game:GetService("ReplicatedStorage")\n'
            'local Remotes = RS.Remotes\n'
            'local M = {}\nM.__index = M\n'
            'function M.ReferenceBridge(name)\n'
            '    return setmetatable({ _rem = Remotes:FindFirstChild(name) }, M)\n'
            'end\n'
            'function M:Fire(...)\n'
            '    self._rem:FireServer(...)\n'
            'end\n'
            'function M:Connect(fn)\n'
            '    return self._rem.OnClientEvent:Connect(fn)\n'
            'end\n'
            'return M\n',
        )
        # Family #6 marker: ByteNet buffer codec module
        self.fixture.add(
            "bytenet_mod",
            "ByteNet",
            "root",
            'local M = {}\nfunction M.encode(id)\n    local b = buffer.create(4)\n    buffer.writeu8(b, 0, id)\n    return b\nend\nreturn M\n',
        )
        self.fixture.add(
            "client_app",
            "ShopAndCombatClient",
            "specials",
            'local Knit = require(game:GetService("ReplicatedStorage").Knit)\n'
            'local BridgeNet2 = require(game:GetService("ReplicatedStorage").BridgeNet2)\n'
            'local ShopService = Knit.GetService("ShopService")\n'
            'local DeferredShop = nil\n'
            'local function KnitStart()\n'
            '    DeferredShop = Knit.GetService("ShopService")\n'
            'end\n'
            'ShopService:BuyItem("Katana", 1)\n'
            'DeferredShop.StockUpdated:Connect(function(itemId, stock) return itemId, stock end)\n'
            'local BulletBridge = BridgeNet2.ReferenceBridge("FireBullet")\n'
            'BulletBridge:Fire("Headshot", Vector3.new(1, 2, 3))\n'
            'BulletBridge:Connect(function(hitPos) return hitPos end)\n'
            'local dynTbl = {}; local dynKey = "x"; dynTbl[dynKey](1)\n',
            cls="LocalScript",
        )
        self.fixture.write()
        graph = self.fixture.graph()
        rb = graph["stats"]["remoteBreakdown"]
        self.assertEqual(rb["knitRpcExact"], 2)
        self.assertEqual(rb["oopWrapperExact"], 2)
        self.assertEqual(rb["network"]["percent"], 100.0)
        arch = graph["networkArchitecture"]
        self.assertIn("Knit / Service-Proxy RPC", arch["detectedFamilies"])
        self.assertIn("OOP Remote Wrapper", arch["detectedFamilies"])
        self.assertIn("Single-Channel Buffer / Packet Multiplexer", arch["detectedFamilies"])
        self.assertIn("ByteNet", arch["frameworks"])
        self.assertIsNotNone(arch["multiplexerWarning"])
        gb_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("Network architecture", gb_md)
        self.assertIn("Architecture advisory", gb_md)
        proto_md = (self.fixture.root / "_ref/PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("BuyItem", proto_md)
        self.assertIn("StockUpdated", proto_md)
        self.assertIn("FireBullet", proto_md)

    def _family_fixture_knit_oop(self):
        self.fixture.nodes.extend([
            {"id": "knit_svcs", "parentId": "root", "name": "Services", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "shop_svc", "parentId": "knit_svcs", "name": "ShopService", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "shop_rf", "parentId": "shop_svc", "name": "RF", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "rf_buy", "parentId": "shop_rf", "name": "BuyItem", "className": "RemoteFunction", "rojoFile": None, "status": "remote", "error": None},
            {"id": "rem_bullet", "parentId": "remotes", "name": "FireBullet", "className": "RemoteEvent", "rojoFile": None, "status": "remote", "error": None},
        ])
        self.fixture.add("knit_mod", "Knit", "root", 'local M = {}\nfunction M.GetService(n) return {} end\nreturn M\n')
        self.fixture.add(
            "bridge_mod", "BridgeNet2", "root",
            'local Remotes = game:GetService("ReplicatedStorage").Remotes\n'
            'local M = {}\nM.__index = M\n'
            'function M.ReferenceBridge(name)\n    return setmetatable({ _rem = Remotes:FindFirstChild(name) }, M)\nend\n'
            'function M:Fire(...)\n    self._rem:FireServer(...)\nend\n'
            'function M:Connect(fn)\n    return self._rem.OnClientEvent:Connect(fn)\nend\n'
            'return M\n',
        )

    def _by_family(self):
        return self.fixture.graph()["stats"]["remoteBreakdown"]["byFamily"]

    def test_family_resolution_knit_dynamic_service_attributed(self):
        self._family_fixture_knit_oop()
        self.fixture.add(
            "client_app", "ShopClient", "specials",
            'local Knit = require(game:GetService("ReplicatedStorage").Knit)\n'
            'local ShopService = Knit.GetService("ShopService")\n'
            'ShopService:BuyItem("Katana", 1)\n'
            'local dynName = tostring(math.random(1, 3))\n'
            'Knit.GetService(dynName).Thing:FireServer(1)\n',
            cls="LocalScript",
        )
        self.fixture.write()
        fam = self._by_family()
        self.assertEqual(sorted(fam), sorted(["Centralized Function Dispatcher", "Direct Instance Remotes", "Knit / Service-Proxy RPC",
                                              "Local Bindable", "Metatable Proxy Registry", "OOP Remote Wrapper", "unattributed"]))
        self.assertEqual(fam["Knit / Service-Proxy RPC"]["resolved"], 1)
        self.assertEqual(fam["Knit / Service-Proxy RPC"]["unresolved"], 1)
        self.assertEqual(fam["Knit / Service-Proxy RPC"]["percent"], 50.0)
        self.assertEqual(fam["Direct Instance Remotes"]["unresolved"], 0)
        self.assertIsNone(fam["Metatable Proxy Registry"]["percent"])

    def test_family_resolution_oop_dynamic_name_attributed(self):
        self._family_fixture_knit_oop()
        self.fixture.add(
            "client_app", "BulletClient", "specials",
            'local BridgeNet2 = require(game:GetService("ReplicatedStorage").BridgeNet2)\n'
            'local B = BridgeNet2.ReferenceBridge("FireBullet")\n'
            'B:Fire("Headshot")\n'
            'local dynName = tostring(math.random(1, 3))\n'
            'local D = BridgeNet2.ReferenceBridge(dynName)\n'
            'D:Fire("Miss")\n',
            cls="LocalScript",
        )
        self.fixture.write()
        fam = self._by_family()
        self.assertEqual(fam["OOP Remote Wrapper"]["resolved"], 1)
        self.assertEqual(fam["OOP Remote Wrapper"]["unresolved"], 1)
        self.assertEqual(fam["Knit / Service-Proxy RPC"]["unresolved"], 0)

    def test_family_resolution_dispatcher_dynamic_name_attributed(self):
        self.fixture.add(
            "disp_mod", "Events", "root",
            'local cache = {}\nlocal M = {}\n'
            'for _, v in pairs(script:GetChildren()) do cache[v.Name] = v end\n'
            'function M.ClientCall(name, ...)\n    local r = cache[name]\n    r:FireServer(...)\nend\n'
            'return M\n',
        )
        self.fixture.nodes.append(
            {"id": "d_rem1", "parentId": "disp_mod", "name": "ClaimHive", "className": "RemoteEvent", "rojoFile": None, "status": "remote", "error": None})
        self.fixture.add(
            "hive_cli", "HiveClient", "specials",
            'local Events = require(game:GetService("ReplicatedStorage").Events)\n'
            'Events.ClientCall("ClaimHive", 3)\n'
            'local dynName = tostring(math.random(1, 3))\n'
            'Events.ClientCall(dynName, 4)\n',
            cls="LocalScript",
        )
        self.fixture.write()
        fam = self._by_family()
        self.assertEqual(fam["Centralized Function Dispatcher"]["resolved"], 1)
        self.assertEqual(fam["Centralized Function Dispatcher"]["unresolved"], 1)

    def test_family_resolution_proxy_registry_dynamic_key_attributed(self):
        self.fixture.nodes.extend([
            {"id": "util_dir", "parentId": "specials", "name": "UtilityModules", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
            {"id": "iface_dir", "parentId": "specials", "name": "Interface", "className": "Folder", "rojoFile": None, "status": "container", "error": None},
        ])
        self.fixture.add(
            "client_hub", "Client", "specials",
            'local M = {}\nlocal cache = {}\n'
            'for _, c in pairs(script:GetDescendants()) do\n    if c:IsA("ModuleScript") then cache[c.Name] = c end\nend\n'
            'setmetatable(M, { __index = function(_, k) return require(cache[k]) end })\nreturn M\n',
        )
        self.fixture.nodes.append(
            {"id": "util_sub", "parentId": "client_hub", "name": "UtilityModules", "className": "Folder", "rojoFile": None, "status": "container", "error": None})
        self.fixture.add(
            "events_proxy", "Events", "util_sub",
            'local E = {}\nlocal Remotes = game:GetService("ReplicatedStorage").Remotes\n'
            'local function AddEvent(name)\n    local r = Remotes:FindFirstChild(name)\n    return r\nend\n'
            'setmetatable(E, { __index = function(_, k) return AddEvent(k) end })\nreturn E\n',
        )
        self.fixture.add(
            "hud_ctrl", "ShopHUD", "iface_dir",
            'local Client = require(script.Parent.Parent.Client)\n'
            'Client.Events.Action:FireServer("Buy")\n'
            'local dynKey = tostring(math.random(1, 3))\n'
            'Client.Events[dynKey]:FireServer("Sell")\n'
            'return {}\n',
        )
        self.fixture.write()
        fam = self._by_family()
        self.assertEqual(fam["Metatable Proxy Registry"]["resolved"], 1)
        self.assertEqual(fam["Metatable Proxy Registry"]["unresolved"], 1)

    def test_family_resolution_name_collision_is_not_attributed(self):
        # Gameplay modules NAMED Knit / Net without any wrapper evidence must not attract Knit/OOP attribution.
        self.fixture.add("knit_mod", "Knit", "root", 'local M = {}\nfunction M.GetService(n) return {} end\nreturn M\n')
        self.fixture.add("net_mod", "Net", "root", 'local M = {}\nfunction M:RemoteEvent(n) return {} end\nreturn M\n')
        self.fixture.add(
            "client_app", "GameplayClient", "specials",
            'local Knit = require(game:GetService("ReplicatedStorage").Knit)\n'
            'local Net = require(game:GetService("ReplicatedStorage").Net)\n'
            'local dynName = tostring(math.random(1, 3))\n'
            'Knit.GetService(dynName).Thing:FireServer(1)\n'
            'Net:RemoteEvent(dynName):FireServer(2)\n',
            cls="LocalScript",
        )
        self.fixture.write()
        fam = self._by_family()
        self.assertEqual(fam["Knit / Service-Proxy RPC"], {"resolved": 0, "unresolved": 0, "percent": None})
        self.assertEqual(fam["OOP Remote Wrapper"], {"resolved": 0, "unresolved": 0, "percent": None})
        self.assertEqual(fam["Direct Instance Remotes"]["unresolved"], 2)

    def test_family_resolution_deterministic_and_game_brain_bounded(self):
        self._family_fixture_knit_oop()
        self.fixture.add(
            "client_app", "ShopClient", "specials",
            'local Knit = require(game:GetService("ReplicatedStorage").Knit)\n'
            'Knit.GetService("ShopService"):BuyItem("Katana", 1)\n'
            'local dynName = tostring(math.random(1, 3))\n'
            'Knit.GetService(dynName).Thing:FireServer(1)\n'
            'game:GetService("ReplicatedStorage").Remotes.FireBullet:FireServer(1)\n',
            cls="LocalScript",
        )
        self.fixture.write()
        first = self.fixture.graph()
        second = self.fixture.graph()
        self.assertEqual(json.dumps(first["stats"]["remoteBreakdown"]["byFamily"], sort_keys=False),
                         json.dumps(second["stats"]["remoteBreakdown"]["byFamily"], sort_keys=False))
        self.assertEqual(first["networkArchitecture"]["familyResolution"], first["stats"]["remoteBreakdown"]["byFamily"])
        gb = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("Resolution by family", gb)
        self.assertLessEqual(len(gb.encode("utf-8")), 10000)

    def _shared_fixture(self):
        self.fixture.nodes.append({"id": "rem2", "parentId": "remotes", "name": "Other", "className": "RemoteEvent", "rojoFile": None, "status": "remote", "error": None})

    def _unres_remote(self, graph, script_id):
        return [u for u in graph["unresolved"] if u["kind"] == "remote" and u["script"] == script_id]

    def test_shared_global_single_assigner_resolves_consumers(self):
        self.fixture.add(
            "assigner", "Setup", "specials",
            'local R = game:GetService("ReplicatedStorage").Remotes\n'
            'shared.K = R.LocalEvent\n_G["R"] = R.Action\n',
            cls="LocalScript",
        )
        self.fixture.add("c1", "UseShared", "specials", 'shared.K:Fire(1)\nshared.K.Event:Connect(function() end)\n', cls="LocalScript")
        self.fixture.add("c2", "UseG", "specials", '_G.R:FireServer(2)\n', cls="LocalScript")
        self.fixture.write()
        g = self.fixture.graph()
        shared_edges = [e for e in g["edges"] if e["kind"] == "remote" and e["evidence"] == "static-shared-global"]
        self.assertEqual({e["api"] for e in shared_edges}, {"Event:Connect", "Fire", "FireServer"})
        self.assertEqual({(e["source"], e["target"]) for e in shared_edges}, {("c1", "be"), ("c2", "remote")})
        self.assertEqual(self._unres_remote(g, "c1") + self._unres_remote(g, "c2"), [])
        fam = g["stats"]["remoteBreakdown"]["byFamily"]
        self.assertEqual(fam["Direct Instance Remotes"]["resolved"], 1)
        self.assertEqual(fam["Local Bindable"]["resolved"], 2)
        self.assertEqual(fam["unattributed"]["unresolved"], 0)

    def test_shared_global_two_assigners_are_ambiguous_with_candidates(self):
        self._shared_fixture()
        self.fixture.add("a1", "SetupA", "specials", 'shared.K = game:GetService("ReplicatedStorage").Remotes.Other\n', cls="LocalScript")
        self.fixture.add("a2", "SetupB", "specials", 'shared.K = game:GetService("ReplicatedStorage").Remotes.Action\n', cls="LocalScript")
        self.fixture.add("c1", "Use", "specials", 'shared.K:FireServer(1)\nshared.K:Fire(2)\n', cls="LocalScript")
        self.fixture.write()
        g = self.fixture.graph()
        un = self._unres_remote(g, "c1")
        self.assertEqual(len(un), 2)
        for u in un:
            self.assertIn("Shared global 'K' has 2 candidate targets", u["reason"])
            self.assertEqual(u["candidates"], ["ReplicatedStorage/Remotes/Action", "ReplicatedStorage/Remotes/Other"])
        self.assertEqual({u["family"] for u in un}, {"Direct Instance Remotes", "Local Bindable"})
        self.assertFalse([e for e in g["edges"] if e.get("evidence") == "static-shared-global"])
        text = (self.fixture.root / "_ref/unresolved/list-1.md")
        if text.is_file():
            self.assertIn("Candidates: ", text.read_text(encoding="utf-8"))

    def test_shared_global_negatives(self):
        # Flags, parameters, shadowing locals, computed keys never resolve through the global map.
        self.fixture.add(
            "setup", "Setup", "specials",
            'shared.Flag = true\nlocal function set(p) shared.Param = p end\nset(1)\n'
            'local name = "Dyn"\nshared[name] = game:GetService("ReplicatedStorage").Remotes.Action\n'
            'shared.Real = game:GetService("ReplicatedStorage").Remotes.Action\n',
            cls="LocalScript",
        )
        self.fixture.add(
            "shadow", "Shadow", "specials",
            'local shared = {}\nshared.Shadowed = game:GetService("ReplicatedStorage").Remotes.Action\nshared.Real:FireServer(1)\n',
            cls="LocalScript",
        )
        self.fixture.add(
            "use", "Use", "specials",
            'shared.Flag:Fire()\nshared.Param:FireServer(1)\nshared.Dyn:FireServer(2)\nshared.Shadowed:FireServer(3)\nshared.Real:FireServer(4)\n',
            cls="LocalScript",
        )
        self.fixture.write()
        g = self.fixture.graph()
        un = {u["line"]: u for u in self._unres_remote(g, "use")}
        self.assertEqual(set(un), {1, 2, 3, 4})
        self.assertIn("Unknown global 'shared'", un[1]["reason"])
        self.assertIn("assigned a value that is not statically known", un[2]["reason"])
        self.assertNotIn("candidates", un[2])
        self.assertIn("Unknown global 'shared'", un[3]["reason"])
        self.assertIn("Unknown global 'shared'", un[4]["reason"])
        resolved = [(e["source"], e["line"]) for e in g["edges"] if e.get("evidence") == "static-shared-global"]
        self.assertEqual(resolved, [("use", 5)])
        self.assertTrue(self._unres_remote(g, "shadow"))
        self.assertNotIn("static-shared-global", {e.get("evidence") for e in g["edges"] if e["source"] == "shadow"})

    def test_shared_global_mutual_reads_do_not_recurse(self):
        self.fixture.add("loop", "Loop", "specials", 'shared.A = shared.B\nshared.B = shared.A\nshared.A:Fire()\nshared.B:Fire()\n', cls="LocalScript")
        self.fixture.write()
        g = self.fixture.graph()
        un = self._unres_remote(g, "loop")
        self.assertEqual(len(un), 2)
        self.assertTrue(all("not statically known" in u["reason"] for u in un))

    def test_shared_global_deterministic(self):
        self._shared_fixture()
        self.fixture.add("a1", "SetupA", "specials", 'shared.K = game:GetService("ReplicatedStorage").Remotes.Other\nshared.Z = game:GetService("ReplicatedStorage").Remotes.Action\n', cls="LocalScript")
        self.fixture.add("a2", "SetupB", "specials", 'shared.K = game:GetService("ReplicatedStorage").Remotes.Action\n', cls="LocalScript")
        self.fixture.add("c1", "Use", "specials", 'shared.K:FireServer(1)\nshared.Z:FireServer(2)\n', cls="LocalScript")
        self.fixture.write()
        first = self.fixture.graph()
        second = self.fixture.graph()
        self.assertEqual(json.dumps(first["unresolved"], sort_keys=True), json.dumps(second["unresolved"], sort_keys=True))
        self.assertEqual(json.dumps(first["edges"], sort_keys=True), json.dumps(second["edges"], sort_keys=True))
        self.assertEqual(first["stats"]["remoteBreakdown"]["byFamily"], second["stats"]["remoteBreakdown"]["byFamily"])

    def test_wave14_gc_verified_live_flows_and_runtime_only_fusion(self):
        # 1. Static flow script under StarterPlayerScripts (matched from runtime Players.<Acc>.PlayerScripts)
        self.fixture.nodes.extend([
            {"id": "sp_root", "parentId": None, "name": "StarterPlayer", "className": "StarterPlayer", "rojoFile": None, "status": "container", "error": None},
            {"id": "sps_dir", "parentId": "sp_root", "name": "StarterPlayerScripts", "className": "StarterPlayerScripts", "rojoFile": None, "status": "container", "error": None},
        ])
        self.fixture.add(
            "combat_input",
            "CombatInput",
            "sps_dir",
            'local UIS = game:GetService("UserInputService")\n'
            'local Action = game:GetService("ReplicatedStorage").Remotes.Action\n'
            'UIS.InputBegan:Connect(function(inp)\n'
            '    if inp.KeyCode == Enum.KeyCode.E then Action:FireServer("Slash") end\n'
            'end)\n',
            cls="LocalScript",
        )
        # 2. Dynamic/opaque script with ZERO static remote calls, only recoverable via GC live flow
        self.fixture.add(
            "opaque_ui",
            "OpaqueShopBtn",
            "specials",
            'local handler = _G.getHandler()\nreturn handler\n',
            cls="ModuleScript",
        )
        # Add a second remote that only the opaque script fires in RAM
        self.fixture.nodes.append(
            {"id": "rem_secret", "parentId": "remotes", "name": "SecretPurchase", "className": "RemoteEvent", "rojoFile": None, "status": "container", "error": None}
        )
        self.fixture.write()
        mpath = self.fixture.root / "studio-import-manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mdata["gameContext"] = {
            "verifiedLiveFlows": [
                {
                    "triggerKind": "Input",
                    "trigger": "UserInputService.InputBegan",
                    "script": "Players.TestAccount99.PlayerScripts.CombatInput",
                    "funcName": "onInput",
                    "line": 3,
                    "remotes": ["ReplicatedStorage.Remotes.Action"],
                    "hasSendApi": True,
                    "constants": ["Slash", "FireServer"],
                },
                {
                    "triggerKind": "UIButton",
                    "trigger": "ShopGui.BuyBtn.Activated",
                    "script": "ReplicatedStorage.Movement.Specials.OpaqueShopBtn",
                    "funcName": "onBuyClick",
                    "line": 1,
                    "remotes": [{"path": "ReplicatedStorage.Remotes.SecretPurchase", "name": "SecretPurchase", "className": "RemoteEvent"}],
                    "hasSendApi": True,
                    "constants": ["BuyPack", "FireServer"],
                },
            ]
        }
        mpath.write_text(json.dumps(mdata), encoding="utf-8")

        graph = self.fixture.graph()
        vlf = graph["verifiedLiveFlows"]
        self.assertEqual(vlf["total"], 2)
        self.assertEqual(vlf["withRemotes"], 2)
        self.assertEqual(vlf["verifiedStaticFlows"], 1)
        self.assertEqual(vlf["runtimeOnlyFlows"], 1)
        self.assertEqual(vlf["observedLiveFlowEdges"], 1)
        self.assertEqual(graph["stats"]["remoteBreakdown"]["observedLiveFlowEdges"], 1)

        flow_by_sid = {f["script"]: f for f in graph["flows"]}
        self.assertEqual(flow_by_sid["combat_input"]["verification"], "VERIFIED-LIVE")
        self.assertIn("UserInputService.InputBegan", flow_by_sid["combat_input"]["liveTriggers"])
        self.assertEqual(flow_by_sid["opaque_ui"]["verification"], "RUNTIME-ONLY")
        self.assertIn("ReplicatedStorage/Remotes/SecretPurchase", flow_by_sid["opaque_ui"]["remotesSent"])

        # Rendered markdown badges & strict PAGE_BYTES compliance
        flows_md = (self.fixture.root / "_ref/FLOWS.md").read_text(encoding="utf-8")
        self.assertIn("[VERIFIED-LIVE]", flows_md)
        self.assertIn("[RUNTIME-ONLY]", flows_md)
        self.assertIn("GC-Verified Live Flows", flows_md)
        self.assertLessEqual(len(flows_md.encode("utf-8")), ref.PAGE_BYTES)

        gb_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("GC live flow verification", gb_md)
        self.assertLessEqual(len(gb_md.encode("utf-8")), ref.PAGE_BYTES)

        surf_md = (self.fixture.root / "_ref/INTERACTION-SURFACE.md").read_text(encoding="utf-8")
        self.assertIn("SecretPurchase", surf_md)
        self.assertIn("[GC-VERIFIED]", surf_md)
        self.assertLessEqual(len(surf_md.encode("utf-8")), ref.PAGE_BYTES)

        # Fast SQLite index parity
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            q_flows = idx.get_execution_flows("SecretPurchase")
            self.assertEqual(q_flows["count"], 1)
            self.assertEqual(q_flows["verifiedLiveFlows"]["total"], 2)
            q_brain = idx.get_game_brain()
            self.assertEqual(q_brain["verifiedLiveFlows"]["runtimeOnlyFlows"], 1)
        finally:
            if idx._db:
                idx._db.close()

    def test_arch_detector_no_false_positive_blink_zap_red(self):
        # Gameplay scripts coincidentally named Blink / Zap / Red with NO buffer or networking APIs
        # must NEVER trigger Family #6 (Blink/Zap) or Red framework false positives (BSS regression).
        self.fixture.add("blink_fx", "Blink", "specials", 'local M = {}\nfunction M.Play(eye) eye.Transparency = 1 end\nreturn M\n')
        self.fixture.add("zap_fx", "Zap", "specials", 'local M = {}\nfunction M.Spark() return 42 end\nreturn M\n')
        self.fixture.add("red_hq", "Red", "specials", 'local M = { Color = Color3.new(1, 0, 0) }\nreturn M\n')
        # Add a server-only missing-source Script to verify FE breakdown clarity in GAME-BRAIN.md
        self.fixture.nodes.append(
            {"id": "srv_only", "parentId": "root", "name": "ServerLoop", "className": "Script", "rojoFile": None, "status": "failed", "error": "unavailable"}
        )
        self.fixture.write()
        graph = self.fixture.graph()
        arch = graph["networkArchitecture"]
        self.assertNotIn("Blink", arch["frameworks"])
        self.assertNotIn("Zap", arch["frameworks"])
        self.assertNotIn("Red", arch["frameworks"])
        self.assertNotIn("Single-Channel Buffer / Packet Multiplexer", arch["detectedFamilies"])
        self.assertIsNone(arch["multiplexerWarning"])
        gb_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("server-only FE scripts", gb_md)
        self.assertIn("_ref/readable/", gb_md)
        self.assertLessEqual(len(gb_md.encode("utf-8")), ref.PAGE_BYTES)


    def test_health_separates_disassembly_and_source_literals(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_pkg.semantics import detect_provenance
        for marker in ("Tovek", "Pass 4 Disassembler", "DECOMPILE FAILED", "Source unavailable in export",
                       "Decompiled with Potassium", "-- Decompiled with Medal"):
            self.assertEqual(detect_provenance(f'return "{marker}"', False), "clean-or-studio", marker)
        self.assertEqual(detect_provenance("--!strict\n-- Decompiled with Tovek.\nreturn 1", False), "tovek")
        self.assertEqual(detect_provenance("--[[\nDecompiled with Medal\n]]\nreturn 2", False), "medal")
        self.assertEqual(detect_provenance("return [[\n-- DECOMPILE FAILED\n]]", False), "clean-or-studio")
        self.fixture.add("missing", "Missing", "root", "return 7", status="failed")
        self.fixture.add("asm", "Disassembly", "root", "-- [Potassium Bytecode Intelligence Fallback — Pass 4 Disassembler]\n")
        graph = self.fixture.write().graph()
        health = graph["decompileHealth"]
        self.assertEqual(health["sourceCoverage"], 66.7)
        self.assertEqual(health["decompiledReadability"], 67.5)
        self.assertEqual(health["averageReadability"], 45.0)
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                for result in (health, idx.get_decompile_health(), idx.get_game_brain()["decompileHealth"]):
                    self.assertEqual(result["nonFallbackSourceCount"], 1)
                    self.assertEqual(result["nonFallbackCoverage"], 33.3)
                    self.assertEqual(result["nonFallbackReadability"], 100.0)
                if fast:
                    self.assertFalse(idx._full_loaded)
            finally:
                if idx._db is not None:
                    idx._db.close()
        self.assertIn("1/3", (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8"))

    def test_brain_missing_sqlite_sections_fall_back_to_graph(self):
        import sqlite3
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.write().graph()
        expected = GameRefIndex(self.fixture.root, fast=False).get_game_brain()
        db = sqlite3.connect(self.fixture.root / "_ref/query.sqlite")
        try:
            db.execute("DELETE FROM meta WHERE k IN ('protocol', 'hubs', 'flows', 'mechanics', 'stats')")
            db.commit()
        finally:
            db.close()
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            self.assertFalse(idx._full_loaded)
            self.assertEqual(idx.get_game_brain(), expected)
            self.assertTrue(idx._full_loaded)
        finally:
            if idx._db is not None:
                idx._db.close()

    def test_health_search_beyond_preview(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg.mcp import _dispatch_tool
        for i in range(62):
            self.fixture.add(f"m{i}", f"Missing{i:02}", "root", "return 1", status="failed")
        noisy = "".join(f"local v{i} = {i}\n" for i in range(35))
        for i in range(42):
            self.fixture.add(f"c{i}", f"Critical{i:02}", "specials", noisy)
        self.fixture.nodes.append(dict(id="world", name="Workspace", className="Workspace", parentId=None))
        self.fixture.add("copy", "Critical41", "world", noisy)
        graph = self.fixture.write().graph()
        self.assertEqual(graph["dedup"]["canonicalMap"]["copy"], "c41")
        health = graph["decompileHealth"]
        self.assertEqual(len(health["missingOrFallback"]), 60)
        self.assertEqual(len(health["lowReadabilityCritical"]), 40)
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                for query, bucket, expected in (("missing61", "missingOrFallback", "m61"),
                                                ("CRITICAL41", "lowReadabilityCritical", "c41")):
                    result = _dispatch_tool(idx, "lookup", {"section": "health", "query": query, "limit": 1})
                    self.assertEqual([x["id"] for x in result[bucket]], [expected])
                full = idx.get_decompile_health(limit=80)
                self.assertEqual(len(full["missingOrFallback"]), 62)
                self.assertEqual(len(full["lowReadabilityCritical"]), 42)
                self.assertEqual(full["missingOrFallback"][:60], health["missingOrFallback"])
                self.assertEqual(full["lowReadabilityCritical"][:40], health["lowReadabilityCritical"])
                # Legacy reports capped the list at 40 without storing the full count.
                legacy = idx._meta("decompileHealth")
                legacy.pop("lowReadabilityCriticalCount")
                summary = idx._health_summary() if fast else idx.get_game_brain()["decompileHealth"]
                self.assertEqual(summary["lowReadabilityCritical"], 42)
                scope = idx.get_decompile_health("Critical41", limit=1)["filterScope"]
                self.assertEqual(scope["lowReadabilityCriticalTotal"], 42)
                incomplete = {**legacy, "perScript": dict(legacy["perScript"])}
                incomplete["perScript"].pop("c41")
                self.assertIsNone(idx._critical_total(incomplete))
                if fast:
                    self.assertFalse(idx._full_loaded)
            finally:
                if idx._db is not None:
                    idx._db.close()

    def test_health_cache_distinguishes_failed_exports(self):
        for reverse in (False, True):
            ws = Fixture(self.base / str(reverse))
            for i in range(2):
                failed = bool(i) == reverse
                ws.add(f"s{i}", f"Sample{i}", "specials", "return 42", status="failed" if failed else "ok")
            health = ws.write().graph()["decompileHealth"]
            self.assertEqual(health["missingSourceCount"], 1)
            self.assertEqual(health["perScript"][f"s{int(reverse)}"]["provenance"], "missing-source")

    def test_health_query_includes_coverage_and_legacy_scores(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.add("server", "ServerOnly", "root", "-- Source unavailable in export.\n", "Script", status="failed")
        graph = self.fixture.write().graph()
        health = graph["decompileHealth"]
        keys = ("averageReadability", "sourceCoverage", "decompiledReadability", "missingSourceCount")
        expected = {k: health[k] for k in keys}
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                detail = idx.get_decompile_health()
                self.assertEqual(detail["filterScope"]["missingOrFallbackIndexed"], 1)
                for result in (idx.get_game_brain()["decompileHealth"], detail):
                    self.assertEqual({k: result.get(k) for k in keys}, expected)
            finally:
                if idx._db is not None:
                    idx._db.close()
        self.assertEqual(health["lowReadabilityCriticalCount"], 0)
        del health["lowReadabilityCriticalCount"]
        for key in keys[1:]:
            del health[key]
        path = self.fixture.root / "_ref/graph.json"
        path.write_bytes(ref.json_bytes(graph))
        result = GameRefIndex(self.fixture.root).get_decompile_health()
        self.assertEqual({k: result.get(k) for k in keys}, expected)
        health["perScript"].clear()
        path.write_bytes(ref.json_bytes(graph))
        self.assertIsNone(GameRefIndex(self.fixture.root).get_decompile_health()["decompiledReadability"])

    def test_readability_split_excludes_missing_source(self):
        self.fixture.add("rd_a", "ReadA", "specials", 'local M = {}\nfunction M.Run() return 1 end\nreturn M\n')
        self.fixture.add("rd_b", "ReadB", "specials", 'local M = {}\nfunction M.Go() return 2 end\nreturn M\n')
        self.fixture.add("rd_srv", "ServerOnly", "root", "-- Source unavailable in export.\n", "Script", status="failed", error="unavailable")
        self.fixture.write()
        graph = self.fixture.graph()
        health = graph["decompileHealth"]
        per = health["perScript"]
        missing = [k for k, v in per.items() if v["provenance"] == "missing-source"]
        self.assertEqual(missing, ["rd_srv"])
        total = health["uniqueScripts"]
        sourced = [v["readabilityScore"] for k, v in per.items() if k != "rd_srv"]
        self.assertEqual(health["missingSourceCount"], 1)
        self.assertEqual(health["decompiledReadability"], round(sum(sourced) / len(sourced), 1))
        self.assertEqual(health["sourceCoverage"], round(100 * (total - 1) / total, 1))
        self.assertEqual(health["averageReadability"], round(sum(sourced) / total, 1))
        self.assertGreater(health["decompiledReadability"], health["averageReadability"])
        gb_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("on decompiled sources", gb_md)
        self.assertLessEqual(len(gb_md.encode("utf-8")), ref.PAGE_BYTES)

    def _unresolved_member_owner(self, graph, script_id):
        return [u for u in graph["unresolved"] if u["script"] == script_id and u["kind"] == "remote"]

    def test_script_local_field_bindable_positive(self):
        source = '''local Sched = {}
Sched.__index = Sched
function Sched.new()
    local self = setmetatable({}, Sched)
    self._Hold = Instance.new("BindableEvent")
    return self
end
function Sched:Wait() self._Hold.Event:Wait() end
function Sched:Release() self._Hold:Fire() end
return Sched
'''
        graph, analysis = self.analyze(source, "LocalScript")
        self.assertEqual(self._unresolved_member_owner(graph, "grapple"), [])
        self.assertFalse(any(u["script"] == "grapple" and u["line"] in {8, 9} for u in graph["unresolved"]))

    def test_script_local_field_bindable_negatives(self):
        cases = {
            "mixed": 'local a, b = {}, {}\na._E = Instance.new("BindableEvent")\nb._E = workspace.Thing\nlocal function f(x) x._E:Fire() end\nreturn f\n',
            "nilled": 'local t = {}\nt._E = Instance.new("BindableEvent")\nt._E = nil\nlocal function f(x) x._E:Fire() end\nreturn f\n',
            "kinds": 'local a, b = {}, {}\na._E = Instance.new("BindableEvent")\nb._E = Instance.new("BindableFunction")\nlocal function f(x) x._E:Fire() end\nreturn f\n',
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                fixture = Fixture(self.base / f"neg-{name}")
                fixture.add("grapple", "Grapple", "specials", source, "LocalScript")
                fixture.write()
                graph = fixture.graph()
                self.assertTrue(self._unresolved_member_owner(graph, "grapple"))
        # Remote-name collision: a RemoteEvent named Hit exists, so the unknown owner may be real.
        fixture = Fixture(self.base / "neg-collide")
        fixture.nodes.append(dict(id="hit", name="Hit", className="RemoteEvent", parentId="remotes"))
        fixture.add("grapple", "Grapple", "specials",
                    'local S = {}\nfunction S.new() local self = {} self.Hit = Instance.new("BindableEvent") return self end\n'
                    'local function f(obj) obj.Hit:FireServer(1) end\nreturn f\n', "LocalScript")
        fixture.write()
        graph = fixture.graph()
        text = json.dumps(graph["scripts"]["grapple"])
        self.assertNotIn("script-local-field-bindable", text)
        self.assertTrue(self._unresolved_member_owner(graph, "grapple"))
        # Cross-script: inference is per script.
        fixture = Fixture(self.base / "neg-cross")
        fixture.add("a_scr", "A", "specials", 'local t = {}\nt._E = Instance.new("BindableEvent")\nreturn t\n', "LocalScript")
        fixture.add("b_scr", "B", "specials", 'local function f(x) x._E:Fire() end\nreturn f\n', "LocalScript")
        fixture.write()
        graph = fixture.graph()
        self.assertTrue(self._unresolved_member_owner(graph, "b_scr"))

    def test_script_local_field_bindable_reentrant_resolve_does_not_recurse(self):
        source = (
            'local cfg = getConfig()\n'
            'local obj = {}\n'
            'obj.Ev = Instance.new(cfg.Kind)\n'
            'obj.Ev:Fire(1)\n'
            'local function f(p) p.Ev:Fire(2) end\n'
            'return {}\n'
        )
        fixture = Fixture(self.base / "reentrant-field-bindable")
        fixture.add("grapple", "Grapple", "specials", source, "LocalScript")
        fixture.write()
        graph = fixture.graph()
        self.assertNotIn("script-local-field-bindable", json.dumps(graph["scripts"]["grapple"]))
        self.assertTrue(any(u["line"] in {4, 5} for u in self._unresolved_member_owner(graph, "grapple")))

    def test_family6_packet_codec_bytenet_and_generic_buffer(self):
        self.fixture.add(
            "bn_defs", "Packets", "specials",
            'local ByteNet = require(script.Parent.ByteNet)\n'
            'return ByteNet.defineNamespace("Combat", function()\n'
            '\treturn { packets = {\n'
            '\t\tHit = ByteNet.definePacket({ value = ByteNet.struct({ target = ByteNet.uint8, damage = ByteNet.float32 }) }),\n'
            '\t\tDodge = ByteNet.definePacket({ value = ByteNet.nothing }),\n'
            '\t} }\nend)\n',
        )
        self.fixture.add("bn_lib", "ByteNet", "specials", 'local M = {}\nM.buf = buffer.create(8)\nfunction M.defineNamespace() end\nreturn M\n')
        self.fixture.add(
            "bn_client", "CombatClient", "specials",
            'local P = require(script.Parent.Packets)\nP.packets.Hit.send({ target = 1, damage = 2.5 })\n', "LocalScript",
        )
        self.fixture.add(
            "bn_server", "CombatServer", "specials",
            'local P = require(script.Parent.Packets)\nP.packets.Hit.listen(function() end)\nP.packets.Dodge.sendTo(nil, game.Players.X)\n', "Script",
        )
        self.fixture.add(
            "codec_client", "ClientNet", "specials",
            'local remote = game.ReplicatedStorage.Remotes.Main\n'
            'local function Attack(p1, p2)\n'
            '\tlocal b = buffer.create(8)\n'
            '\tbuffer.writeu8(b, 0, 7)\n'
            '\tbuffer.writeu16(b, 1, p1.Combo)\n'
            '\tbuffer.writef32(b, 3, p2)\n'
            '\tremote:FireServer(b)\n'
            'end\n', "LocalScript",
        )
        self.fixture.add(
            "codec_server", "ServerNet", "specials",
            'local remote = game.ReplicatedStorage.Remotes.Main\n'
            'remote.OnServerEvent:Connect(function(plr, b)\n'
            '\tlocal id = buffer.readu8(b, 0)\n'
            '\tif id == 7 then\n'
            '\t\tlocal combo = buffer.readu16(b, 1)\n'
            '\t\tHandlers.Attack(plr, combo)\n'
            '\telseif id == 9 then\n'
            '\t\tHandlers.Block(plr)\n'
            '\tend\n'
            'end)\n', "Script",
        )
        # Negative: save-data serializer with buffer ops but no networking evidence.
        self.fixture.add(
            "save_codec", "SaveCodec", "specials",
            'local function Pack(d)\n\tlocal b = buffer.create(4)\n\tbuffer.writeu8(b, 0, 3)\n\treturn b\nend\nreturn Pack\n',
        )
        self.fixture.write()
        graph = self.fixture.graph()
        packets = {(p["framework"], p["name"]): p for p in graph["packets"]}
        hit = packets[("ByteNet", "Hit")]
        self.assertEqual(hit["namespace"], "Combat")
        self.assertEqual(hit["direction"], "C->S")
        self.assertEqual([(f["name"], f["type"]) for f in hit["fields"]], [("target", "uint8"), ("damage", "float32")])
        self.assertEqual(hit["idSource"], "declaration-order")
        self.assertEqual(packets[("ByteNet", "Dodge")]["direction"], "S->C")
        self.assertEqual(packets[("ByteNet", "Dodge")]["fields"], [])
        by_id = {p["id"]: p for p in graph["packets"] if p["framework"] == "buffer-codec"}
        self.assertEqual(sorted(by_id), [7, 9])
        self.assertEqual(by_id[7]["name"], "Attack")
        self.assertEqual(by_id[7]["direction"], "C->S")
        self.assertEqual([f["type"] for f in by_id[7]["fields"]], ["u16", "f32"])
        self.assertEqual(by_id[7]["fields"][0]["name"], "Combo")
        self.assertEqual(by_id[9]["name"], "Block")
        self.assertEqual(by_id[9]["direction"], "C->S")
        self.assertNotIn("SaveCodec", [p["name"] for p in graph["packets"]])
        self.assertTrue(graph["packetEdges"] and all(e["kind"] == "packet" for e in graph["packetEdges"]))
        md = (self.fixture.root / "_ref/PACKETS.md").read_text(encoding="utf-8")
        self.assertIn("Combat#0", md)
        self.assertLessEqual(len(md.encode("utf-8")), ref.PAGE_BYTES)
        first = tree_hashes(self.fixture.root / "_ref")
        ref.run(self.fixture.root)
        self.assertEqual(first, tree_hashes(self.fixture.root / "_ref"))

    def test_packets_absent_without_codec_evidence(self):
        self.fixture.add("fx", "Blink", "specials", 'local M = {}\nfunction M.Play() end\nreturn M\n')
        self.fixture.write()
        graph = self.fixture.graph()
        self.assertEqual(graph["packets"], [])
        md = (self.fixture.root / "_ref/PACKETS.md").read_text(encoding="utf-8")
        self.assertIn("No binary packet codec evidence", md)


    def test_keybind_shapes_spans_clones_pages_and_determinism(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.keybinds import build_keybinds, render_keybinds_markdown
        from potassium_ref_pkg.render import bounded_preview
        source = '\n'.join([
            'local function dash() DashRemote:FireServer() end',
            'cas:BindAction("Dash", dash, false, Enum.KeyCode.Q)',
            'cas:BindActionAtPriority("Jump", dash, false, 100, Enum.KeyCode.Space)',
            'cas:BindAction("RbxHidden", dash, false, Enum.KeyCode.X)',
            'cas:BindAction("FreecamToggle", dash, false, Enum.KeyCode.X)',
            'cas:BindAction("Mobile", dash, false, Enum.UserInputType.Touch)',
            'cas:BindAction("Pad", dash, false, Enum.KeyCode.ButtonA)',
            'uis.InputBegan:Connect(function(input)',
            '  if input.KeyCode == Enum.KeyCode.E then',
            '    UseRemote:FireServer()',
            '    obj:SetAttribute("Active", true)',
            '  end',
            'end)',
            'uis.InputEnded:Connect(function(input) if input.KeyCode == Enum.KeyCode.E then Stop:FireServer() end end)',
            'x.RegisterKeybind(nil, "Attack", {"M1"}, false, {"Began"}, dash)',
            '_G.Settings.Keybinds.Interact = Enum.KeyCode.F',
            'prompt.KeyboardKeyCode = _G.Settings.Keybinds.Interact',
            'other.KeyboardKeyCode = _G.Settings.Keybinds[v.Action]',
            'local loose = Enum.KeyCode.Z',
            'x.GetKeybindDisplayName("Label", {"Z"}, dash)',
            '-- cas:BindAction("Comment", dash, false, Enum.KeyCode.X)',
        ])
        def node(ident, path, text=source):
            return NS(id=ident, logical=path, missing=False, text=text)
        canonical = node('a', 'StarterGui/Hud/Combat')
        export = NS(scripts=[canonical, node('b', 'Players/TestAccount/PlayerGui/Hud/Combat')])
        table = build_keybinds(export)
        self.assertEqual(table, build_keybinds(NS(scripts=list(reversed(export.scripts)))))
        self.assertEqual(table['deviceOnlyCount'], 2)
        self.assertEqual({r['src'] for r in table['rows']}, {'cas', 'wrap', 'uis', 'setting', 'prompt'})
        actions = {r['action']: r for r in table['rows']}
        self.assertEqual(actions['Dash']['keys'], ['Q'])
        self.assertEqual(actions['Jump']['keys'], ['Space'])
        self.assertEqual(actions['Attack']['keys'], ['M1'])
        self.assertEqual(actions['Attack']['state'], 'Began')
        self.assertEqual(actions['prompt']['keys'], ['F'])
        self.assertIn('_G.Settings.Keybinds[v.Action]', actions['other']['keys'])
        self.assertIn('UseRemote:FireServer', actions['InputBegan']['effects'])
        self.assertIn('attr:Active', actions['InputBegan']['effects'])
        self.assertNotIn('DashRemote:FireServer', actions['InputBegan']['effects'])
        self.assertNotIn('RbxHidden', actions)
        self.assertNotIn('FreecamToggle', actions)
        self.assertNotIn('Label', actions)
        self.assertNotIn('Comment', actions)
        self.assertNotIn('Z', [k for r in table['rows'] for k in r['keys']])
        main, pages = render_keybinds_markdown(table, bounded_preview)
        self.assertNotIn('TestAccount', main)
        self.assertTrue(all(r['path'] == 'StarterGui/Hud/Combat' for r in table['rows']))
        many = {'rows': [dict(actions['Dash'], action=f'Action{i}') for i in range(600)], 'deviceOnlyCount': 0}
        output = render_keybinds_markdown(many, bounded_preview)
        self.assertEqual(output, render_keybinds_markdown(many, bounded_preview))
        self.assertTrue(output[1])
        self.assertIn('keybinds/page-1.md', output[0])
        self.assertEqual(sum(t.count('| cas |') for t in [output[0], *output[1].values()]), 600)
        self.assertTrue(all(len(t.encode('utf-8')) <= ref.PAGE_BYTES for t in [output[0], *output[1].values()]))
        empty = build_keybinds(NS(scripts=[]))
        self.assertEqual(empty, {'rows': [], 'deviceOnlyCount': 0})
        self.assertIn('No keybinds found', render_keybinds_markdown(empty, bounded_preview)[0])

    def test_keybinds_if_expression_and_unclosed_call(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.keybinds import build_keybinds
        src = '\n'.join([
            'local v = if ok then 1 else 2',
            'cas:BindAction("Dash", function() D:FireServer() end, false, Enum.KeyCode.Q)',
            'cas:BindAction("Broken", f, false, Enum.KeyCode.R',
        ])
        node = NS(id='a', logical='StarterGui/Hud/Combat', missing=False, text=src)
        rows = {r['action']: r for r in build_keybinds(NS(scripts=[node]))['rows']}
        self.assertIn('D:FireServer', rows['Dash']['effects'])

    def test_keybinds_page_and_fast_mcp_lookup(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg import mcp as mcp_mod
        self.fixture.add('kb', 'Controls', 'specials',
            'cas:BindAction("Dash", function() Remote:FireServer() end, false, Enum.KeyCode.Q)\n', 'LocalScript')
        self.fixture.write()
        graph = self.fixture.graph()
        self.assertEqual(graph['keybinds']['rows'][0]['keys'], ['Q'])
        page = (self.fixture.root / '_ref/KEYBINDS.md').read_text(encoding='utf-8')
        self.assertIn('| Action | Key(s) | State | Handler file:line | Remote/attr | Src |', page)
        surface = (self.fixture.root / '_ref/INTERACTION-SURFACE.md').read_text(encoding='utf-8')
        self.assertIn('[KEYBINDS.md](KEYBINDS.md)', surface)
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            out = mcp_mod._dispatch_tool(idx, 'lookup', {'section': 'keybinds', 'query': 'Dash'})
            self.assertEqual(out['returned'], 1)
            self.assertFalse(idx._full_loaded)
        finally:
            idx._db.close()

    def _prompt_export(self, live=(), sources=()):
        from types import SimpleNamespace as NS
        scripts = [NS(id=f's{i}', logical=path, missing=False, text=text, cls=cls) for i, (path, text, cls) in enumerate(sources)]
        return NS(scripts=scripts, manifest={'gameContext': {'proximityPrompts': list(live)}}, nodes={})

    def test_prompts_kinds_clones_scrub_pages_and_determinism(self):
        from potassium_ref_pkg import privacy
        from potassium_ref_pkg.prompts import build_prompts, render_prompts_markdown
        from potassium_ref_pkg.render import bounded_preview
        def live(path, hold, action='', obj=''):
            return {'path': path, 'actionText': action, 'objectText': obj, 'holdDuration': hold, 'maxDistance': 8}
        client = '\n'.join([
            'local PPS = game:GetService("ProximityPromptService")',
            'PPS.PromptButtonHoldBegan:Connect(function(prompt)',
            '  TweenService:Create(bar, info, {Size = UDim2.new(1, 0, 1, 0)}):Play()',
            'end)',
            'local p = Instance.new("ProximityPrompt")',
            'p.HoldDuration = 0',
            'p.ActionText = "Open"',
            'p.KeyboardKeyCode = Enum.KeyCode.F',
            'p.Triggered:Connect(function() Door:FireServer() end)',
            '-- p.Triggered:Connect(function() Ghost:FireServer() end)',
        ])
        lookup = '\n'.join([
            'local pr = workspace:FindFirstChild("Mine")',
            'pr = pr:FindFirstChildOfClass("ProximityPrompt")',
            'pr.Triggered:Connect(function() MineRemote:FireServer() end)',
        ])
        server = '\n'.join([
            'local pr = workspace.Forge:FindFirstChild("Forge")',
            'local x = pr.ProximityPrompt',
            'x.Triggered:Connect(function(plr) giveItem(plr) end)',
        ])
        names = privacy.PlayerNames()
        names.add('TestUserA', local=True)
        privacy.set_active(names)
        try:
            export = self._prompt_export(
                live=[live('Workspace.Doors.Door1.Open', 0, 'Open', 'Door'),
                      live('Workspace.Doors.Door2.Open', 0, 'Open', 'Door'),
                      live('Players.TestUserA.Backpack.Tool.Use', 0, 'Use', 'Owned by TestUserA ' + 'x' * 80),
                      live('Workspace.Mine', 3, 'Mine', 'Ore'), live('Workspace.Forge', 2, 'Forge'), live('Workspace.Lone', 4)],
                sources=[('StarterGui/Hud/Prompts', client, 'LocalScript'),
                         ('StarterPlayer/StarterPlayerScripts/Mine', lookup, 'LocalScript'),
                         ('ServerScriptService/Forge', server, 'Script')])
            table = build_prompts(export)
            rev = export.__class__(scripts=list(reversed(export.scripts)), manifest={'gameContext': {
                'proximityPrompts': list(reversed(export.manifest['gameContext']['proximityPrompts']))}}, nodes={})
            self.assertEqual(table, build_prompts(rev))
            rows = {r['prompt']: r for r in table['rows']}
            door = rows['Workspace/Doors/Door1/Open']
            self.assertEqual((door['count'], door['kind']), (2, 'Instant'))  # clones collapsed
            self.assertEqual(rows['Workspace/Mine']['kind'], 'ServerChannelled')
            self.assertIn('MineRemote:FireServer', rows['Workspace/Mine']['effects'])
            self.assertEqual(rows['Workspace/Forge']['kind'], 'ServerChannelled')
            self.assertEqual(rows['Workspace/Lone']['kind'], '?')
            tween = [r for r in table['rows'] if r['kind'] == 'ClientHoldTween']
            self.assertEqual(len(tween), 1)
            self.assertTrue(tween[0]['prompt'].startswith('PPS @ StarterGui/Hud/Prompts'))
            own = [r for r in table['rows'] if r['prompt'].startswith('p @')][0]
            self.assertEqual((own['kind'], own['keys'], own['hold']), ('Instant', ['F'], 0.0))
            self.assertIn('Door:FireServer', own['effects'])
            self.assertFalse(any('Ghost' in e for r in table['rows'] for e in r['effects']))
            main, pages = render_prompts_markdown(table, bounded_preview)
            text = main + ''.join(pages.values())
            self.assertNotIn('TestUserA', text)
            self.assertNotIn('Players/TestUserA', text)
            used = [r for r in table['rows'] if r['prompt'].startswith('StarterPack')][0]
            self.assertIn('<LocalPlayer>', used['object'])
            self.assertLessEqual(len(used['object']), 40)
            self.assertIn('| Prompt | Action/Object text | Key | Hold s | Handler file:line | Effect (remote/attr) | Kind |', main)
            self.assertIn('ClientHoldTween = ', main)
            self.assertEqual(table, build_prompts(export))
            self.assertEqual(main, render_prompts_markdown(table, bounded_preview)[0])
            many = {'rows': [dict(own, prompt=f'Workspace/P{i:04d}') for i in range(500)], 'kindCounts': {'Instant': 500}, 'instanceCount': 500}
            out = render_prompts_markdown(many, bounded_preview)
            self.assertTrue(out[1])
            self.assertIn('prompts/page-1.md', out[0])
            self.assertEqual(sum(t.count('| Instant |') for t in [out[0], *out[1].values()]), 500)
            self.assertTrue(all(len(t.encode('utf-8')) <= ref.PAGE_BYTES for t in [out[0], *out[1].values()]))
            empty = build_prompts(self._prompt_export())
            self.assertEqual(empty['rows'], [])
            self.assertIn('No ProximityPrompt evidence', render_prompts_markdown(empty, bounded_preview)[0])
        finally:
            privacy.set_active(privacy.PlayerNames())

    def test_prompts_join_requires_prompt_use_and_few_scripts(self):
        from potassium_ref_pkg.prompts import build_prompts
        def live(path, hold=0):
            return {'path': path, 'actionText': 'Go', 'objectText': '', 'holdDuration': hold}
        text = '\n'.join([
            'local d = folder:FindFirstChild("Door")',
            'd.Parent = nil',
            'local d2 = folder:FindFirstChild("Door2")',
            'd2.Triggered:Connect(function() D2:FireServer() end)',
            'local p = Instance.new("ProximityPrompt")',
            'p.Triggered:Connect(function() Other:FireServer() end)',
        ])
        table = build_prompts(self._prompt_export(
            live=[live('Workspace.Door'), live('Workspace.Door2')], sources=[('StarterGui/Hud', text, 'LocalScript')]))
        rows = {r['prompt']: r for r in table['rows']}
        self.assertEqual((rows['Workspace/Door']['handler'], rows['Workspace/Door']['effects']), ('', []))
        self.assertTrue(rows['Workspace/Door2']['handler'])
        self.assertEqual(rows['Workspace/Door2']['effects'], ['D2:FireServer'])
        clones = [('StarterGui/Hud', '-- ProximityPrompt\nlocal d = f:FindFirstChild("Gate")\nd.Triggered:Connect(function() G:FireServer() end)', 'LocalScript')] * 4
        rows = {r['prompt']: r for r in build_prompts(self._prompt_export(live=[live('Workspace.Gate')], sources=clones))['rows']}
        self.assertEqual((rows['Workspace/Gate']['handler'], rows['Workspace/Gate']['effects']), ('', []))
        rows = {r['prompt']: r for r in build_prompts(self._prompt_export(live=[live('Workspace.Gate')], sources=clones[:3]))['rows']}
        self.assertTrue(rows['Workspace/Gate']['handler'])

    def test_prompts_kind_needs_triggered_handler(self):
        from potassium_ref_pkg.prompts import build_prompts
        def kind(src, cls='LocalScript'):
            export = self._prompt_export(live=[{'path': 'Workspace.Gate', 'holdDuration': 2}], sources=[('StarterGui/Hud', src, cls)])
            return {r['src']: r['kind'] for r in build_prompts(export)['rows']}['instance']
        ended = 'local PP = "ProximityPrompt"\nlocal g = f:FindFirstChild("Gate")\ng.PromptButtonHoldEnded:Connect(function() g:SetAttribute("X", true) end)'
        self.assertEqual(kind(ended), '?')
        self.assertEqual(kind(ended, 'Script'), '?')
        self.assertEqual(kind(ended.replace('PromptButtonHoldEnded', 'Triggered')), 'ServerChannelled')
        self.assertEqual(kind(ended.replace('g:SetAttribute("X", true)', 'TweenService:Create(b, i, {}):Play()')), 'ClientHoldTween')

    def test_prompts_sort_total_order_for_missing_hold(self):
        from potassium_ref_pkg.prompts import build_prompts
        same = {'path': 'Workspace.Same', 'actionText': 'A', 'objectText': 'B'}
        table = build_prompts(self._prompt_export(live=[dict(same), dict(same, holdDuration=0)]))
        self.assertEqual(sorted(r['hold'] for r in table['rows'] if r['hold'] is not None), [0.0])
        self.assertEqual(len(table['rows']), 2)

    def test_prompts_handler_effects_computed_once_and_shared(self):
        from potassium_ref_pkg.prompts import build_prompts, _scan_scripts
        n = 300
        lines = ['function cb()'] + [f'  o:SetAttribute("a{i}", true)' for i in range(n)] + ['end']
        for i in range(n):
            lines += [f'local p{i} = Instance.new("ProximityPrompt")', f'p{i}.Triggered:Connect(cb)']
        export = self._prompt_export(sources=[('StarterGui/Hud', '\n'.join(lines), 'LocalScript')])
        rows, _ = _scan_scripts(export, None, {})
        self.assertEqual(len(rows), n)
        self.assertEqual(len({id(s) for r in rows for s in r['effects']}), 1)
        table = build_prompts(export)
        self.assertEqual(len(table['rows']), n)
        self.assertTrue(all(0 < len(r['effects']) <= 13 for r in table['rows']))

    def test_prompts_row_cells_are_capped_so_pages_cut_on_row_boundaries(self):
        from potassium_ref_pkg.prompts import render_prompts_markdown, _cell
        from potassium_ref_pkg.render import bounded_preview
        fat = {'prompt': 'P' * 5000, 'count': 3, 'action': 'a' * 5000, 'object': 'o' * 5000, 'keys': ['K' * 500],
               'hold': 2.0, 'handler': 'h' * 5000, 'effects': ['e' * 900] * 10, 'kind': 'ServerChannelled', 'src': 'script'}
        self.assertLessEqual(len(_cell(fat).encode('utf-8')), 700)
        table = {'rows': [dict(fat, prompt=f'{i:04d}' + 'P' * 500) for i in range(60)], 'kindCounts': {'ServerChannelled': 60}, 'instanceCount': 60}
        main, pages = render_prompts_markdown(table, bounded_preview)
        texts = [main, *pages.values()]
        self.assertEqual(sum(t.count('| ServerChannelled |') for t in texts), 60)
        self.assertTrue(all(len(t.encode('utf-8')) <= ref.PAGE_BYTES for t in texts))

    def test_prompts_page_and_fast_mcp_lookup(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg import mcp as mcp_mod
        self.fixture.add('pp', 'Prompts', 'specials',
            'local p = Instance.new("ProximityPrompt")\np.HoldDuration = 2\np.Triggered:Connect(function() Remote:FireServer() end)\n', 'LocalScript')
        self.fixture.write()
        graph = self.fixture.graph()
        self.assertEqual([r['kind'] for r in graph['prompts']['rows']], ['ServerChannelled'])
        page = (self.fixture.root / '_ref/PROMPTS.md').read_text(encoding='utf-8')
        self.assertIn('| Prompt | Action/Object text |', page)
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            out = mcp_mod._dispatch_tool(idx, 'lookup', {'section': 'prompts', 'query': 'Remote'})
            self.assertEqual(out['returned'], 1)
            self.assertFalse(idx._full_loaded)
        finally:
            idx._db.close()

    def test_animation_hooks_page_rows_clones_and_mcp(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg import mcp as mcp_mod
        src = (
            'local anim = Instance.new("Animation")\n'
            'anim.AnimationId = "rbxassetid://123"\n'
            'local track = animator:LoadAnimation(anim)\n'
            'track:GetMarkerReachedSignal("Hit"):Connect(function() Remote:FireServer() end)\n'
            'track.KeyframeReached:Connect(function(name) playSound(name) end)\n'
            '-- track:GetMarkerReachedSignal("Dead"):Connect(function() end)\n')
        self.fixture.add("anim_a", "Combat", "specials", src, "LocalScript")
        self.fixture.add("anim_b", "Clone", "specials", 'loose:GetMarkerReachedSignal("Z"):Connect(onZ)\n', "LocalScript")
        self.fixture.write()
        graph = self.fixture.graph()
        rows = [(h["marker"], h["animation"], h["calls"]) for h in graph["animationHooks"] if h["path"].endswith("Combat")]
        self.assertEqual(sorted(rows), [("Hit", "rbxassetid://123", "Remote:FireServer"), ("KeyframeReached", "rbxassetid://123", "playSound")])
        self.assertIn(("Z", "?", "onZ"), [(h["marker"], h["animation"], h["calls"]) for h in graph["animationHooks"]])
        page = (self.fixture.root / "_ref/ANIMATION-HOOKS.md").read_text(encoding="utf-8")
        self.assertIn("| Script | Line | Marker | Animation | Calls |", page)
        self.assertNotIn("Dead", page)
        self.assertLessEqual(len(page.encode("utf-8")), ref.PAGE_BYTES)
        idx = GameRefIndex(self.fixture.root, fast=True)
        out = mcp_mod._dispatch_tool(idx, "lookup", {"section": "animation", "query": "hit"})
        try:
            self.assertEqual(out["returned"], 1)
            self.assertFalse(idx._full_loaded)
        finally:
            idx._db.close()

    def test_domain_classification_and_anti_cheat_map(self):
        self.fixture.add("ac_client", "Guard", "specials",
            'local Players = game:GetService("Players")\n'
            'local hum = Players.LocalPlayer.Character.Humanoid\n'
            'hum:GetPropertyChangedSignal("WalkSpeed"):Connect(function()\n'
            '\tif hum.WalkSpeed > 20 then Players.LocalPlayer:Kick("speed") end\n'
            'end)\n'
            'game:GetService("RunService").Heartbeat:Connect(function(dt)\n'
            '\tlocal d = os.clock() - last\n'
            '\tlocal i = debug.info(1, "s")\n'
            'end)\n', "LocalScript")
        self.fixture.add("ac_server", "Validate", "specials",
            'local lastFire = {}\n'
            'remote.OnServerEvent:Connect(function(plr) if os.clock() - lastFire[plr] < 1 then return end end)\n', "Script")
        self.fixture.nodes.append(dict(id="fe_only", parentId="root", name="Hidden", className="Script", rojoFile=None, status="failed", error="unavailable"))
        self.fixture.add("lib_sig", "Signal", "root", '-- MIT License\n-- https://github.com/x/signal\nreturn {}\n')
        self.fixture.add("game_sig", "Signal", "specials", 'return {}\n')
        self.fixture.write()
        graph = self.fixture.graph()
        ctx = {k: v["executionContext"] for k, v in graph["scripts"].items()}
        self.assertEqual(ctx["ac_client"], "client-only")
        self.assertEqual(ctx["ac_server"], "server")
        from types import SimpleNamespace
        from potassium_ref_pkg.analyzer import _classify_execution_context
        fe = SimpleNamespace(cls="Script", missing=True, segments=("ServerScriptService", "Hidden"), text="", name="Hidden")
        self.assertEqual(_classify_execution_context(fe), "server-only-fe")
        self.assertEqual(ctx["lib_sig"], "third-party-library")
        self.assertNotEqual(ctx["game_sig"], "third-party-library")
        cats = {(f["category"], f["side"]) for f in graph["antiCheat"]["findings"]}
        for needed in [("kick", "client"), ("property-watch", "client"), ("property-compare", "client"),
                       ("hook-trap", "client"), ("rate-limit", "server")]:
            self.assertIn(needed, cats)
        # generic loops/timers are counted as excluded noise instead of listed
        self.assertNotIn(("heartbeat-watchdog", "client"), cats)
        self.assertGreaterEqual(graph["antiCheat"]["excluded"].get("generic-loop-timer", 0), 2)
        self.assertIn("ac_server", graph["antiCheat"]["serverValidators"])
        md = (self.fixture.root / "_ref/ANTI-CHEAT-MAP.md").read_text(encoding="utf-8")
        self.assertIn("Kick calls", md)
        self.assertLessEqual(len(md.encode("utf-8")), ref.PAGE_BYTES)
        gb = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("Execution domains", gb)


    def test_every_mcp_tool_runs_fast_and_new_tools_use_sqlite_only(self):
        import time
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex, QueryError
        from potassium_ref_query_pkg import mcp as mcp_mod
        self.fixture.add("ac_client", "Guard", "specials",
            'hum:GetPropertyChangedSignal("WalkSpeed"):Connect(function() end)\nplayer:Kick("x")\n', "LocalScript")
        self.fixture.add("codec_client", "ClientNet", "specials",
            'local function Attack(p1)\n\tbuffer.writeu8(b, 0, 7)\n\tbuffer.writeu16(b, 1, p1.Combo)\n\tremote:FireServer(b)\nend\n', "LocalScript")
        self.fixture.write()
        self.fixture.graph()
        idx = GameRefIndex(self.fixture.root, fast=True)
        packets = idx.get_packet_protocol("attack", "C->S")
        self.assertEqual(packets["returned"], 1)
        self.assertEqual(packets["packets"][0]["id"], 7)
        ac = idx.get_anti_cheat_map("kick", "client")
        self.assertEqual(ac["returned"], 1)
        self.assertTrue(ac["findings"][0]["script"].endswith("Guard"))
        self.assertFalse(idx._full_loaded, "packet/anti-cheat tools must not load graph.json")
        names = [t["name"] for t in mcp_mod.MCP_TOOLS]
        self.assertEqual(len(names), len(set(names)))
        for tool in mcp_mod.MCP_TOOLS:
            args = {key: "Guard" for key in tool["inputSchema"].get("required", [])}
            start = time.perf_counter()
            try:
                result = mcp_mod._dispatch_tool(idx, tool["name"], args)
            except QueryError:
                result = {}
            self.assertLess(time.perf_counter() - start, 0.3, tool["name"])
            json.dumps(result)
            self.assertTrue(tool["description"] and tool["inputSchema"]["type"] == "object", tool["name"])
        folded_calls = [("lookup", {"section": section}) for section in mcp_mod._LOOKUP_SECTIONS]
        folded_calls += [("trace", {"mode": "subgraph", "query": "Guard"}), ("get_script", {"view": "data", "query": "Guard"})]
        for name, args in folded_calls:
            start = time.perf_counter()
            try:
                result = mcp_mod._dispatch_tool(idx, name, args)
            except QueryError:
                result = {}
            self.assertLess(time.perf_counter() - start, 0.3, (name, args))
            json.dumps(result)
        if idx._db:
            idx._db.close()


    def test_mcp_prewarm_stages_a_loaded_index_and_main_thread_swaps_it(self):
        import time
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import mcp as mcp_mod
        self.fixture.add("grapple", "Grapple", "specials", 'local Action = game:GetService("ReplicatedStorage").Remotes.Action\nAction:FireServer("Launch", 42)\nreturn {}\n')
        self.fixture.write().graph()
        holder = mcp_mod._IndexHolder(self.fixture.root)
        try:
            self.assertIsNone(holder._prewarm_thread)
            self.assertFalse(holder.index._full_loaded)
            # Same data: the staged warm copy replaces the cold index without a reload notice.
            self.assertTrue(holder._prewarm_once())
            self.assertFalse(holder._prewarm_once(), "one staged copy per signature")
            cold = holder.index
            idx = holder.get()
            self.assertIsNot(idx, cold)
            self.assertTrue(idx._full_loaded and holder.warm)
            self.assertIsNotNone(getattr(idx, "_cached_typed_graph", None))
            self.assertEqual((holder.reloads, holder.changed), (0, False))
            self.assertFalse(holder._prewarm_once(), "nothing to do while the live index is warm")
            before = json.dumps(mcp_mod._dispatch_tool(idx, "get_game_brain", {}), sort_keys=True)
            # New export: the warm index for the new signature is swapped in as a normal reload.
            self.fixture.add("extra", "Extra", "specials", "return {}\n")
            self.fixture.write().graph()
            self.assertTrue(holder._prewarm_once())
            idx2 = holder.get()
            self.assertTrue(idx2._full_loaded and holder.warm)
            self.assertEqual((holder.reloads, holder.changed), (1, True))
            self.assertNotEqual(before, json.dumps(mcp_mod._dispatch_tool(idx2, "get_game_brain", {}), sort_keys=True))
        finally:
            holder.close()
        threaded = mcp_mod._IndexHolder(self.fixture.root, prewarm=True, prewarm_interval=0.05)
        try:
            self.assertTrue(threaded._prewarm_thread.daemon)
            deadline = time.time() + 10
            while threaded._staged is None and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(threaded.get()._full_loaded)
        finally:
            threaded.close()
        self.assertFalse(threaded._prewarm_thread.is_alive())
        old_env = os.environ.get(mcp_mod.PREWARM_ENV)
        try:
            os.environ[mcp_mod.PREWARM_ENV] = "0"
            self.assertFalse(mcp_mod._prewarm_enabled())
            del os.environ[mcp_mod.PREWARM_ENV]
            self.assertTrue(mcp_mod._prewarm_enabled())
        finally:
            if old_env is not None:
                os.environ[mcp_mod.PREWARM_ENV] = old_env


    def test_brain_summaries_are_precomputed_and_match_query_time_fallback(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg import brain_precompute as query_side
        self.assertEqual((ROOT / "scripts/potassium_ref_pkg/brain_precompute.py").read_bytes(),
                         (ROOT / "scripts/potassium_ref_query_pkg/brain_precompute.py").read_bytes())
        self.fixture.add("util_mod", "Util", "root", "local M = {}\nfunction M.Hit(n) return n end\nreturn M\n", "ModuleScript")
        self.fixture.add("grapple", "Grapple", "specials",
            'local Util = require(game:GetService("ReplicatedStorage").Util)\nUtil.Hit(1)\n'
            'local Action = game:GetService("ReplicatedStorage").Remotes.Action\nAction:FireServer("Launch", 42)\nreturn {}\n')
        self.fixture.write().graph()
        graph = json.loads((self.fixture.root / "_ref/graph.json").read_text(encoding="utf-8"))
        self.assertIn("featureClusters", graph)
        self.assertIn("topCalledSymbols", graph)
        # The stored summaries equal a fresh computation over the stored graph (the fallback for older workspaces).
        self.assertEqual(graph["featureClusters"], query_side.feature_clusters(graph))
        self.assertEqual(graph["topCalledSymbols"], query_side.top_called_symbols(graph))
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            clusters = idx.get_feature_clusters(3)
            brain_clusters = idx._brain_clusters()
            self.assertFalse(idx._full_loaded, "feature clusters must come from query.sqlite")
            self.assertGreaterEqual(clusters["clusterCount"], 1)
            self.assertLessEqual(clusters["clusterCount"], 3)
            self.assertEqual(brain_clusters[0]["cluster"], clusters["clusters"][0]["cluster"])
            brain = idx.get_game_brain()
            self.assertEqual(brain["topCalledSymbols"], graph["topCalledSymbols"])
            self.assertIn("uniqueScripts", brain["decompileHealth"])
            self.assertTrue(brain["featureClusters"])
            # Older workspace: no precomputed keys, same answers.
            idx._ensure_full_graph()
            idx._graph.pop("featureClusters")
            idx._graph.pop("topCalledSymbols")
            self.assertEqual(idx.get_feature_clusters(3), clusters)
            self.assertEqual(idx.get_game_brain()["topCalledSymbols"], graph["topCalledSymbols"])
        finally:
            if idx._db:
                idx._db.close()


    def _shop_combat_fixture(self):
        """Small Shop / Combat / Data game: a ScreenGui button and a key both reach server handlers through remotes."""
        add_node = self.fixture.nodes.append
        for ident, name, cls in (("r_buy", "BuyItem", "RemoteEvent"), ("r_attack", "Attack", "RemoteEvent"), ("r_shown", "DamageShown", "RemoteEvent")):
            add_node(dict(id=ident, name=name, className=cls, parentId="remotes"))
        add_node(dict(id="sss", name="ServerScriptService", className="ServerScriptService", parentId=None))
        add_node(dict(id="sg", name="StarterGui", className="StarterGui", parentId=None))
        add_node(dict(id="shopgui", name="ShopGui", className="ScreenGui", parentId="sg"))
        add_node(dict(id="main", name="Main", className="Frame", parentId="shopgui"))
        add_node(dict(id="buy", name="BuyButton", className="TextButton", parentId="main"))
        add_node(dict(id="sps", name="StarterPlayerScripts", className="StarterPlayerScripts", parentId=None))
        self.fixture.add("items", "ItemDatabase", "root", "return {\n  Katana = { Price = 100, Damage = 55 },\n}\n")
        self.fixture.add("data", "DataService", "sss",
            "local DataService = {}\nlocal profiles = {}\nfunction DataService.Get(player) return profiles[player] end\n"
            "function DataService.SpendCoins(player, n) return true end\nreturn DataService\n")
        self.fixture.add("shopsrv", "ShopService", "sss",
            'local RS = game:GetService("ReplicatedStorage")\nlocal DataService = require(script.Parent.DataService)\n'
            'local Items = require(RS.ItemDatabase)\n'
            'RS.Remotes.BuyItem.OnServerEvent:Connect(function(player, itemName, amount)\n'
            '    local item = Items[itemName]\n    if DataService.SpendCoins(player, item.Price * amount) then\n'
            '        table.insert(DataService.Get(player), itemName)\n    end\nend)\n', "Script")
        self.fixture.add("combatsrv", "CombatService", "sss",
            'local RS = game:GetService("ReplicatedStorage")\nlocal Items = require(RS.ItemDatabase)\n'
            'RS.Remotes.Attack.OnServerEvent:Connect(function(player, target, weapon)\n'
            '    local hum = target:FindFirstChildOfClass("Humanoid")\n    hum:TakeDamage(Items[weapon].Damage)\n'
            '    RS.Remotes.DamageShown:FireClient(player, target)\nend)\n', "Script")
        self.fixture.add("shopui", "ShopController", "shopgui",
            'local RS = game:GetService("ReplicatedStorage")\nlocal btn = script.Parent.Main.BuyButton\n'
            'btn.MouseButton1Click:Connect(function()\n    RS.Remotes.BuyItem:FireServer("Katana", 1)\nend)\n', "LocalScript")
        self.fixture.add("combatui", "CombatClient", "sps",
            'local RS = game:GetService("ReplicatedStorage")\nlocal UIS = game:GetService("UserInputService")\n'
            'UIS.InputBegan:Connect(function(input, gp)\n    if input.KeyCode == Enum.KeyCode.F then\n'
            '        RS.Remotes.Attack:FireServer(workspace.Dummy, "Katana")\n    end\nend)\n'
            'RS.Remotes.DamageShown.OnClientEvent:Connect(function(target) print(target) end)\n', "LocalScript")
        return self.fixture.write().graph()

    def test_action_chains_join_trigger_send_remote_and_server_handler(self):
        graph = self._shop_combat_fixture()
        by_remote = {a["remote"].rsplit("/", 1)[-1]: a for a in graph["actionMap"]["actions"]}
        buy = by_remote["BuyItem"]
        self.assertEqual(buy["trigger"]["kind"], "button")
        self.assertEqual(buy["trigger"]["name"], "BuyButton")  # resolved through `local btn = script.Parent.Main.BuyButton`
        self.assertEqual([p["name"] for p in buy["payload"]], ["itemName", "amount"])
        self.assertEqual(buy["handlers"][0]["logicalPath"], "ServerScriptService/ShopService")
        self.assertIn("DataService.SpendCoins", buy["handlers"][0]["calls"])
        self.assertEqual(buy["confidence"], "high")
        attack = by_remote["Attack"]
        self.assertEqual(attack["trigger"]["kind"], "input")
        self.assertEqual(attack["trigger"]["keys"], ["F"])
        self.assertIn("TakeDamage", attack["handlers"][0]["effects"])
        self.assertIn("ReplicatedStorage/Remotes/DamageShown", attack["handlers"][0]["replies"])

    def test_feature_map_names_systems_and_mcp_answers_by_feature(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg import mcp as mcp_mod
        from potassium_ref_query_pkg import feature_map as query_side
        self.assertEqual((ROOT / "scripts/potassium_ref_pkg/feature_map.py").read_bytes(),
                         (ROOT / "scripts/potassium_ref_query_pkg/feature_map.py").read_bytes())
        graph = self._shop_combat_fixture()
        feats = {f["name"]: f for f in graph["features"]["features"]}
        self.assertEqual({"Shop", "Combat"}, set(feats))
        self.assertEqual(feats["Shop"]["confidence"], "high")
        self.assertEqual(feats["Shop"]["client"], ["StarterGui/ShopGui/ShopController"])
        # DataService has no remote and only ShopService requires it, so it belongs to Shop.
        self.assertEqual(sorted(feats["Shop"]["server"]), ["ServerScriptService/DataService", "ServerScriptService/ShopService"])
        self.assertIn("button ShopGui/BuyButton", feats["Shop"]["triggers"])
        self.assertIn("key F", feats["Combat"]["triggers"])
        self.assertIn("ItemDatabase", [m["path"].rsplit("/", 1)[-1] for m in graph["features"]["sharedModules"]])
        # Stored result equals a fresh computation over the stored graph (the fallback for older workspaces).
        self.assertEqual(graph["features"], query_side.build_features(graph))
        page = (self.fixture.root / "_ref/FEATURES.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(page.encode("utf-8")), ref.PAGE_BYTES)
        self.assertIn("## Shop", page)
        self.assertIn("```mermaid", page)
        self.assertIn("BuyButton MouseButton1Click -> ShopController:4 -> BuyItem(itemName", page)
        brain_md = (self.fixture.root / "_ref/GAME-BRAIN.md").read_text(encoding="utf-8")
        self.assertIn("## Game Systems", brain_md)
        self.assertIn("[FEATURES.md](FEATURES.md)", (self.fixture.root / "_ref/INDEX.md").read_text(encoding="utf-8"))
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            listed = mcp_mod._dispatch_tool(idx, "lookup", {"section": "features"})
            self.assertFalse(idx._full_loaded, "features must come from query.sqlite")
            self.assertIn("Shop", [f["name"] for f in listed["features"]])
            one = mcp_mod._dispatch_tool(idx, "lookup", {"section": "features", "query": "shop"})
            self.assertEqual(one["feature"]["name"], "Shop")
            self.assertTrue(one["feature"]["diagram"].startswith("flowchart LR"))
            self.assertIn("BuyButton", one["feature"]["diagram"])
            self.assertEqual(one["feature"]["diagram"].count("s_ShopService -.-> m_DataService"), 1)
            missing = mcp_mod._dispatch_tool(idx, "lookup", {"section": "features", "query": "nothing-like-this"})
            self.assertFalse(missing["matched"])
            brief = mcp_mod._dispatch_tool(idx, "get_feature_brief", {"query": "BuyButton"})
            self.assertTrue(brief["matched"])
            self.assertEqual(brief["features"][0]["name"], "Shop")
            self.assertIn("-> BuyItem(itemName:string, amount:number)", brief["actions"][0])
            brain = idx.get_game_brain()
            self.assertIn("Shop", [f["name"] for f in brain["features"]])
            # Older workspace: no precomputed features, same answer.
            idx._ensure_full_graph()
            idx._graph.pop("features")
            idx._meta_cache.pop("features", None)
            self.assertEqual(mcp_mod._dispatch_tool(idx, "lookup", {"section": "features"}), listed)
        finally:
            if idx._db:
                idx._db.close()

    def test_mcp_consolidation_keeps_deprecated_aliases_with_identical_results(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex, QueryError
        from potassium_ref_query_pkg import mcp as mcp_mod
        self.fixture.add("ac_client", "Guard", "specials", 'local x = 1\nreturn x\n', "LocalScript")
        self.fixture.write()
        self.fixture.graph()
        idx = GameRefIndex(self.fixture.root, fast=True)
        visible = {t["name"] for t in mcp_mod.MCP_TOOLS}
        self.assertTrue({"get_protocol", "trace", "search", "get_script", "lookup"} <= visible)
        for old in mcp_mod._CONSOLIDATED:
            self.assertNotIn(old, visible)
        pairs = [
            ("get_remote_protocol", {"query": "", "limit": 5}, "get_protocol", {"kind": "remote", "limit": 5}),
            ("get_packet_protocol", {"query": ""}, "get_protocol", {"kind": "packet", "limit": 30}),
            ("trace_dependencies", {"query": "Guard", "depth": 2}, "trace", {"mode": "dependencies", "query": "Guard"}),
            ("find_remote_callers_deep", {"query": "Guard"}, "trace", {"mode": "callers", "query": "Guard"}),
            ("analyze_impact", {"query": "Guard"}, "trace", {"mode": "impact", "query": "Guard"}),
            ("find_symbol", {"query": "Guard"}, "search", {"mode": "symbol", "query": "Guard"}),
            ("search_scripts", {"pattern": "local"}, "search", {"mode": "text", "query": "local"}),
            ("get_script_dossier", {"script": "Guard"}, "get_script", {"view": "dossier", "query": "Guard"}),
            ("read_script_lines", {"script": "Guard", "start_line": 1, "end_line": 5}, "get_script", {"view": "lines", "query": "Guard", "start_line": 1, "end_line": 5}),
            ("inspect_data_table", {"script": "Guard", "key_filter": "x"}, "get_script", {"view": "data", "query": "Guard", "key_filter": "x"}),
            ("render_subgraph", {"query": "Guard", "format": "mermaid"}, "trace", {"mode": "subgraph", "query": "Guard", "format": "mermaid"}),
            ("get_mechanics", {"category": "tags", "query": "", "limit": 7}, "lookup", {"section": "mechanics", "filter": "tags", "limit": 7}),
            ("get_mechanics", {}, "lookup", {"section": "mechanics"}),
            ("get_execution_flows", {"query": "Guard"}, "lookup", {"section": "flows", "query": "Guard"}),
            ("get_state_bus", {}, "lookup", {"section": "state_bus"}),
            ("get_classes", {"query": "Guard"}, "lookup", {"section": "classes", "query": "Guard"}),
            ("get_ui_map", {}, "lookup", {"section": "ui"}),
            ("get_interaction_surface", {"domain": "Combat"}, "lookup", {"section": "surface", "filter": "Combat"}),
            ("get_runtime_snapshot", {"kind": "connections"}, "lookup", {"section": "runtime", "filter": "connections"}),
            ("get_decompile_health", {"query": "Guard"}, "lookup", {"section": "health", "query": "Guard"}),
        ]
        for old, old_args, new, new_args in pairs:
            self.assertEqual(
                json.dumps(mcp_mod._dispatch_tool(idx, old, old_args), sort_keys=True),
                json.dumps(mcp_mod._dispatch_tool(idx, new, new_args), sort_keys=True),
                (old, new),
            )
        with self.assertRaises(QueryError):
            mcp_mod._dispatch_tool(idx, "lookup", {"section": "nope"})
        if idx._db:
            idx._db.close()


    def _mcp_session(self, workspace, requests, protocol="2025-06-18"):
        import subprocess
        query_script = ROOT / "scripts/potassium_ref_query.py"
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": protocol}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"}] + requests
        proc = subprocess.run([sys.executable, "-I", str(query_script), "mcp", str(workspace)],
                              input="\n".join(json.dumps(r) for r in reqs) + "\n", capture_output=True, text=True, check=True, timeout=120)
        return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]

    def test_mcp_prompts_resources_negotiation(self):
        self.fixture.add("grapple", "Grapple", "specials", 'local Action = game:GetService("ReplicatedStorage").Remotes.Action\nAction:FireServer("Launch", 42)\nreturn {}\n')
        self.fixture.write().graph()
        reqs = [
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "prompts/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "prompts/get", "params": {"name": "reverse-feature", "arguments": {"feature": "Launch"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "prompts/get", "params": {"name": "reverse-feature", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 6, "method": "prompts/get", "params": {"name": "nope"}},
            {"jsonrpc": "2.0", "id": 7, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 8, "method": "resources/read", "params": {"uri": "ref:///../graph.json"}},
            {"jsonrpc": "2.0", "id": 9, "method": "resources/templates/list"},
            {"jsonrpc": "2.0", "id": 10, "method": "bogus/method"},
        ] + [{"jsonrpc": "2.0", "id": 20 + i, "method": "prompts/get", "params": {"name": n, "arguments": {}}} for i, n in enumerate(("onboard-game", "patch-diff", "audit-anticheat"))]
        out = {r["id"]: r for r in self._mcp_session(self.fixture.root, reqs)}
        init = out[1]["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertLessEqual(len(init["instructions"]), 600)
        self.assertTrue(init["capabilities"]["resources"]["listChanged"])
        old = {r["id"]: r for r in self._mcp_session(self.fixture.root, [], protocol="1999-01-01")}
        self.assertEqual(old[1]["result"]["protocolVersion"], "2025-11-25")
        tools = out[2]["result"]["tools"]
        self.assertEqual(len(tools), 14)
        self.assertTrue(all(t["annotations"]["readOnlyHint"] is True for t in tools))
        self.assertEqual([p["name"] for p in out[3]["result"]["prompts"]], ["audit-anticheat", "onboard-game", "patch-diff", "reverse-feature"])
        text = out[4]["result"]["messages"][0]["content"]["text"]
        self.assertIn("get_feature_brief", text)
        self.assertIn('"Launch"', text)
        self.assertEqual(out[5]["error"]["code"], -32602)
        self.assertEqual(out[6]["error"]["code"], -32602)
        for rid in (20, 21, 22):
            self.assertLessEqual(len(out[rid]["result"]["messages"][0]["content"]["text"].encode("utf-8")), 2000)
        self.assertIn("get_game_brain", out[20]["result"]["messages"][0]["content"]["text"])
        listed = sorted(r["name"] for r in out[7]["result"]["resources"])
        self.assertEqual(listed, sorted([p.name for p in (self.fixture.root / "_ref").glob("*.md")] + ["PATH-MAP.tsv"]))
        self.assertIn("AGENT-QUICKSTART.md", listed)
        self.assertEqual(out[8]["error"]["code"], -32002)
        self.assertEqual(out[9]["result"]["resourceTemplates"][0]["uriTemplate"], "ref:///{section}/{page}")
        self.assertEqual(out[10]["error"]["code"], -32601)

    def test_mcp_section_page_resource_template(self):
        self.fixture.add("grapple", "Grapple", "specials", 'local Action = game:GetService("ReplicatedStorage").Remotes.Action\nAction:FireServer("Launch", 42)\nreturn {}\n')
        self.fixture.write().graph()
        refdir = self.fixture.root / "_ref"
        # Guarantee a known sub-page (the fixture may not paginate) without touching existing ones.
        sub = refdir / "unresolved"
        sub.mkdir(exist_ok=True)
        page = sub / "list-1.md"
        if not page.exists():
            page.write_bytes("# Unresolved 1\n\ncandidate targets: n/a\n".encode("utf-8"))
        readable = refdir / "readable"
        readable.mkdir(exist_ok=True)
        (readable / "secret.md").write_bytes(b"# readable source\n")
        uris = [
            "ref:///unresolved/list-1.md",
            "ref:///readable/secret.md",
            "ref:///unresolved/../GAME-BRAIN.md",
            "ref:///../graph.json",
            "ref:///unresolved/list-1.md/../x.md",
            "ref:///UNRESOLVED/list-1.md",
            "ref:///unresolved/list-1.txt",
            "ref:///nope/list-1.md",
            "ref:///unresolved/%2e%2e%2fGAME-BRAIN.md",
            "ref:///GAME-BRAIN.md",
        ]
        reqs = [{"jsonrpc": "2.0", "id": 2, "method": "resources/templates/list"}]
        reqs += [{"jsonrpc": "2.0", "id": 10 + i, "method": "resources/read", "params": {"uri": u}} for i, u in enumerate(uris)]
        out = {r["id"]: r for r in self._mcp_session(self.fixture.root, reqs)}
        tpl = out[2]["result"]["resourceTemplates"]
        self.assertEqual(len(tpl), 1)
        self.assertEqual(tpl[0]["uriTemplate"], "ref:///{section}/{page}")
        self.assertEqual(tpl[0]["mimeType"], "text/markdown")
        expected = sorted(d.name for d in refdir.iterdir() if d.is_dir() and d.name != "readable" and any(d.glob("*.md")))
        self.assertIn("unresolved", expected)
        self.assertIn("Sections: " + ", ".join(expected) + ".", tpl[0]["description"])
        self.assertNotIn("readable", tpl[0]["description"])
        self.assertIn("ref:///unresolved/list-1.md", tpl[0]["description"])
        self.assertEqual(out[10]["result"]["contents"][0]["text"], page.read_bytes().decode("utf-8"))
        for i in range(1, 9):
            self.assertEqual(out[10 + i]["error"]["code"], -32002, uris[i])
        self.assertTrue(out[19]["result"]["contents"][0]["text"].startswith("# Game Brain"))

    def test_arch_detect_shared_global_counts_as_direct(self):
        from types import SimpleNamespace
        from potassium_ref_pkg.arch_detect import detect_network_architecture
        edges = [{"kind": "remote", "evidence": "static-shared-global", "target": "A", "api": "FireServer"}] * 2
        edges.append({"kind": "remote", "evidence": "static-knit-rpc", "target": "B", "api": "FireServer"})
        export = SimpleNamespace(scripts=[], nodes={})
        arch = detect_network_architecture(export, edges, [], {})
        self.assertIn("Direct Instance Remotes", arch["detectedFamilies"])
        self.assertEqual(arch["primaryFamily"], "Direct Instance Remotes")

    def test_mcp_hot_reload_live_generations(self):
        import subprocess
        import threading
        self.fixture.add("grapple", "Grapple", "specials", "return {}\n")
        self.fixture.write().graph()
        fx2 = Fixture(self.base / "export2")
        fx2.add("grapple", "Grapple", "specials", "return {}\n")
        fx2.add("newgen", "NewGen2Thing", "specials", "return {}\n")
        fx2.write().graph()
        live = self.base / "live"
        live.mkdir()
        shutil.copytree(self.fixture.root, live / "gen-000001")

        def write_status(doc):
            tmp = live / "live-status.json.tmp"
            tmp.write_text(json.dumps(doc), encoding="utf-8")
            os.replace(tmp, live / "live-status.json")

        write_status({"generation": 1, "workspace": "gen-000001", "scripts": 2, "remotes": 4})
        proc = subprocess.Popen([sys.executable, "-I", str(ROOT / "scripts/potassium_ref_query.py"), "mcp", str(live)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        watchdog = threading.Timer(90, proc.kill)
        watchdog.start()
        counter = [0]

        def send(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def call(method, params=None):
            counter[0] += 1
            send({"jsonrpc": "2.0", "id": counter[0], "method": method, "params": params or {}})
            seen = []
            while True:
                msg = json.loads(proc.stdout.readline())
                seen.append(msg)
                if msg.get("id") == counter[0]:
                    return msg, seen

        def tool(name, args=None):
            msg, seen = call("tools/call", {"name": name, "arguments": args or {}})
            return json.loads(msg["result"]["content"][0]["text"]), seen

        try:
            call("initialize", {"protocolVersion": "2025-11-25"})
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            st, seen = tool("get_live_status")
            self.assertEqual((st["mode"], st["generation"], st["reloads"], st["workspace"]), ("live", 1, 0, "gen-000001"))
            self.assertEqual(len(seen), 1)
            shutil.copytree(fx2.root, live / "gen-000002")
            (live / "live-diff.md").write_text("# Live diff\n- added NewGen2Thing\n", encoding="utf-8")
            write_status({"generation": 2, "workspace": "gen-000002", "scripts": 3, "remotes": 4})
            res, seen = tool("search", {"query": "NewGen2Thing"})
            self.assertTrue(json.dumps(res).count("NewGen2Thing") >= 1)
            self.assertEqual(seen[0].get("method"), "notifications/resources/list_changed")
            st, seen = tool("get_live_status")
            self.assertEqual((st["generation"], st["reloads"], st["workspace"]), (2, 1, "gen-000002"))
            self.assertIn("added NewGen2Thing", st["liveDiff"])
            self.assertEqual(len(seen), 1)
            listing, _ = call("resources/list")
            self.assertIn("live:///live-diff.md", [r["uri"] for r in listing["result"]["resources"]])
            write_status({"generation": 3, "workspace": "../evil", "scripts": 1, "remotes": 1})
            st, seen = tool("get_live_status")
            self.assertEqual((st["generation"], st["reloads"]), (2, 1))
            self.assertEqual(len(seen), 1)
        finally:
            try:
                proc.stdin.close()
                proc.wait(timeout=30)
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()
                proc.stdout.close()

    def test_feature_brief_and_runtime_snapshot(self):
        import time
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex, QueryError
        self.fixture.add("grapple", "Grapple", "specials",
                         'local Action = game:GetService("ReplicatedStorage").Remotes.Action\nAction:FireServer("Launch", 42)\nreturn {}\n', "LocalScript")
        self.fixture.add("server", "ActionServer", "specials",
                         'local Action = game:GetService("ReplicatedStorage").Remotes.Action\nAction.OnServerEvent:Connect(function(player, cmd, n)\n    if cmd == "Launch" then\n        player:Kick("bad")\n    end\nend)\n', "Script")
        for i in range(6):
            self.fixture.add(f"launcher{i}", f"Launcher{i}", "specials",
                             'local Action = game:GetService("ReplicatedStorage").Remotes.Action\n' + "-- padding line to make the source slice larger than the minimum budget\n" * 4 + f'Action:FireServer("Launch", {i})\n', "LocalScript")
        self.fixture.add("decoy", "Decoy", "specials", "-- Launch is only mentioned in this comment\nlocal x = 1\nreturn x\n")
        self.fixture.add("ac_client", "Guard", "specials", 'player:Kick("x")\n', "LocalScript")
        self.fixture.write()
        mpath = self.fixture.root / "studio-import-manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        live = json.loads((ROOT / "tests/fixtures/live_game_context.json").read_text(encoding="utf-8"))
        mdata["gameContext"] = live
        mpath.write_text(json.dumps(mdata), encoding="utf-8")
        self.fixture.graph()
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            start = time.perf_counter()
            brief = idx.get_feature_brief("Launch")
            self.assertLess(time.perf_counter() - start, 0.3)
            self.assertNotEqual(brief.get("matched"), False)
            self.assertTrue(any("Action" in r["logicalPath"] for r in brief["remotes"]))
            self.assertFalse(any("Decoy" in r["logicalPath"] or any("Decoy" in s["script"] for s in r["sends"] + r["listeners"]) for r in brief["remotes"]))
            self.assertTrue(brief["sourceSlices"])
            self.assertIn("FireServer", json.dumps(brief["sourceSlices"]))
            raw = json.dumps(brief, ensure_ascii=False, separators=(",", ":"))
            self.assertLessEqual(len(raw.encode("utf-8")), 8000)
            self.assertEqual(raw, json.dumps(idx.get_feature_brief("Launch"), ensure_ascii=False, separators=(",", ":")))
            small = idx.get_feature_brief("Launch", 2000)
            self.assertLessEqual(len(json.dumps(small, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2000)
            self.assertTrue(idx.get_feature_brief("Launch", 2000)["coverage"]["truncated"])
            self.assertIs(idx.get_feature_brief("zzzNoSuchFeature")["matched"], False)
            with self.assertRaises(QueryError):
                idx.get_feature_brief("  ")
            start = time.perf_counter()
            snap = idx.get_runtime_snapshot("", "modules")
            self.assertLess(time.perf_counter() - start, 0.3)
            self.assertTrue(snap["available"])
            self.assertEqual(len(snap["modules"]), len(live["moduleSnapshots"]))
            self.assertEqual(snap["totals"]["modules"], len(live["moduleSnapshots"]))
            self.assertEqual(set(idx.get_runtime_snapshot("", "all")["totals"]), {"modules", "config", "attributes", "connections", "scripts"})
            with self.assertRaises(QueryError):
                idx.get_runtime_snapshot("", "bogus")
            self.assertFalse(idx._full_loaded, "feature brief / runtime snapshot must not load graph.json")
        finally:
            if idx._db:
                idx._db.close()
        bare = Fixture(self.base / "nogc")
        bare.add("grapple", "Grapple", "specials", "return {}\n")
        bare.write().graph()
        idx2 = GameRefIndex(bare.root, fast=True)
        try:
            self.assertFalse(idx2.get_runtime_snapshot()["available"])
        finally:
            if idx2._db:
                idx2._db.close()

    def test_feature_brief_identical_after_line_offset_cache(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex, MAX_SLICE_LINES
        body = "".join(f"local v{i} = {i} -- filler é line\r\n" for i in range(400))
        body += 'local Action = game:GetService("ReplicatedStorage").Remotes.Action\r\nAction:FireServer("Zorblax", 1)\r\nreturn {}'
        self.fixture.add("bigcrlf", "BigCrlf", "specials", body, "LocalScript")
        self.fixture.add("lfonly", "LfOnly", "specials", "".join(f"-- l{i}\n" for i in range(30)), "ModuleScript")
        self.fixture.write()
        self.fixture.graph()
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            first = json.dumps(idx.get_feature_brief("Zorblax"), sort_keys=True)
            self.assertEqual(first, json.dumps(idx.get_feature_brief("Zorblax"), sort_keys=True))
            brief = json.loads(first)
            self.assertTrue(brief["sourceSlices"])
            for sid in ("bigcrlf", "lfonly"):
                node = idx._match_scripts(sid, limit=1)[0]
                path = idx._safe_readable_path(node.get("readableFile"))

                def oracle(start, end):
                    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[idx.header_lines:]
                    total = len(lines)
                    s = max(1, int(start))
                    e = min(total, max(s, min(int(end), s + MAX_SLICE_LINES - 1)))
                    if total == 0 or s > total:
                        return None
                    return {"script": node["logicalPath"], "startLine": s, "endLine": e,
                            "text": "\n".join(f"{ln:5d}: {lines[ln - 1][:200]}" for ln in range(s, e + 1))}

                total = len(path.read_text(encoding="utf-8").splitlines()) - idx.header_lines
                for start, end in ((-2, 4), (1, 5), (total // 2, total // 2 + 8), (total - 3, total + 5), (total, total),
                                   (total + 1, total + 9), (total + 50, total + 60), (3, 3 + MAX_SLICE_LINES + 20)):
                    self.assertEqual(idx._read_lines_light(sid, start, end), oracle(start, end), (sid, start, end))
            self.assertIsNotNone(idx._line_offsets(path))
            # the slice cited by the brief matches a manual splitlines slice
            sl = brief["sourceSlices"][0]
            node = idx._match_scripts("bigcrlf", limit=1)[0]
            lines = idx._safe_readable_path(node.get("readableFile")).read_text(encoding="utf-8").splitlines()[idx.header_lines:]
            self.assertEqual(sl["text"], "\n".join(f"{ln:5d}: {lines[ln - 1][:200]}" for ln in range(sl["startLine"], sl["endLine"] + 1)))
        finally:
            if idx._db:
                idx._db.close()

    def _tool_text(self, workspace, name, args):
        reqs = [{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}}]
        out = {r["id"]: r for r in self._mcp_session(workspace, reqs)}
        return out[2]["result"]["content"][0]["text"]

    def test_mcp_response_budget_trims_large_results(self):
        for i in range(120):
            cmd = f"Command{i:03d}_" + "x" * 300
            self.fixture.add(f"fire{i}", f"Fire{i}", "specials",
                             f'local R = game:GetService("ReplicatedStorage").Remotes.Remote{i:03d}\nR:FireServer("{cmd}", {i})\nreturn {{}}\n', "LocalScript")
        self.fixture.write().graph()
        big = self._tool_text(self.fixture.root, "get_protocol", {"kind": "remote", "limit": 100})
        self.assertLessEqual(len(big.encode("utf-8")), 12100)
        meta = json.loads(big)
        self.assertTrue(meta["truncated"])
        self.assertGreater(meta["originalBytes"], 12000)
        self.assertEqual(big, self._tool_text(self.fixture.root, "get_protocol", {"kind": "remote", "limit": 100}))
        small = json.loads(self._tool_text(self.fixture.root, "get_protocol", {"kind": "remote", "limit": 1}))
        self.assertNotIn("_budget", small)
        self.assertNotIn("truncated", small)

    def test_heavy_tools_budget_ordering_and_truncation(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import index as index_mod, mcp as mcp_mod
        # Bindable with many senders must not outrank network remotes.
        sends = "\n".join(f'ev:Fire("Cmd{i}", {i})' for i in range(30))
        self.fixture.add("bindsend", "BindSend", "specials",
                         'local ev = game:GetService("ReplicatedStorage"):WaitForChild("BigBindable")\n' + sends + "\nreturn {}\n", "LocalScript")
        for i in range(12):
            self.fixture.add(f"net{i}", f"Net{i}", "specials",
                             f'local R = game:GetService("ReplicatedStorage").Remotes.Net{i:02d}\nR:FireServer("Act{i}", {i})\nreturn {{}}\n', "LocalScript")
        self.fixture.write().graph()
        idx = index_mod.GameRefIndex(self.fixture.root, fast=True)
        try:
            ranked = idx.protocol_ranked
            classes = [p.get("className") for p in ranked]
            first_bind = next((i for i, c in enumerate(classes) if c not in index_mod.NETWORK_REMOTE_CLASSES), len(classes))
            self.assertTrue(all(c in index_mod.NETWORK_REMOTE_CLASSES for c in classes[:first_bind]))
            self.assertTrue(all(c not in index_mod.NETWORK_REMOTE_CLASSES for c in classes[first_bind:]))
            self.assertEqual([p["id"] for p in ranked], [p["id"] for p in sorted(ranked, key=idx._protocol_rank)])
            top = idx.get_remote_protocol("", 1)["remotes"][0]
            self.assertIn(top["className"], index_mod.NETWORK_REMOTE_CLASSES)
            for r in idx.get_remote_protocol("", 100)["remotes"]:
                self.assertGreaterEqual(r["sendsTotal"], len(r["sends"]))
                self.assertLessEqual(len(r["sends"]), index_mod.PROTOCOL_LIST_CAP)
            bind = next(p for p in ranked if p["className"] not in index_mod.NETWORK_REMOTE_CLASSES and len(p.get("sends", [])) > index_mod.PROTOCOL_LIST_CAP)
            one = idx.get_remote_protocol(bind["logicalPath"], 5)["remotes"]
            self.assertEqual(one[0]["logicalPath"], bind["logicalPath"])
            self.assertEqual(one[0]["sendsTotal"], len(bind["sends"]))
            self.assertEqual(len(one[0]["sends"]), min(len(bind["sends"]), index_mod.PROTOCOL_DETAIL_CAP))
            brain = idx.get_game_brain()
            self.assertEqual([r["logicalPath"] for r in brain["topRemotes"]][:3], [p["logicalPath"] for p in ranked[:3]])
            # Budget compliance, summary fields kept, limit semantic preserved.
            for tool in ("get_protocol", "get_mechanics", "get_state_bus", "get_ui_map", "get_interaction_surface", "get_game_brain"):
                for budget in (2000, 5000, 12000):
                    args = {"budget_bytes": budget} if tool == "get_game_brain" else {"limit": 100, "budget_bytes": budget}
                    data = mcp_mod._dispatch_tool(idx, tool, args)
                    size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    if tool == "get_game_brain" and budget < 5000:
                        continue  # protected summary fields (stats, networkArchitecture) may exceed tiny budgets
                    if data.get("truncated"):
                        self.assertLessEqual(size, budget + 150 if budget > 2000 else budget + 600, (tool, budget, size))
                        self.assertIsInstance(data["omitted"], dict)
                        self.assertEqual(data["budgetBytes"], budget)
                    else:
                        self.assertLessEqual(size, budget)
                    if tool == "get_game_brain":
                        self.assertIn("stats", data)
                    if tool == "get_protocol":
                        self.assertEqual(data["query"], "")
                        self.assertGreaterEqual(len(data["remotes"]), 1)
            proto = mcp_mod._dispatch_tool(idx, "get_protocol", {"limit": 100, "budget_bytes": 2000})
            self.assertTrue(proto["truncated"])
            self.assertTrue(any(v > 0 for v in proto["omitted"].values()))
            self.assertEqual(mcp_mod._dispatch_tool(idx, "get_protocol", {"limit": 100, "budget_bytes": 2000}), proto)
            self.assertEqual(index_mod.clamp_budget_bytes(1), 2000)
            self.assertEqual(index_mod.clamp_budget_bytes(10**9), 60000)
            self.assertEqual(index_mod.clamp_budget_bytes(None), 12000)
            small = {"query": "q", "items": [1, 2, 3]}
            self.assertIs(index_mod.fit_to_budget(small, 12000), small)
            schemas = mcp_mod._ALL_TOOLS + mcp_mod._COMPOSITE_TOOLS + mcp_mod._BRAIN_TOOLS
            for name in ("get_mechanics", "get_state_bus", "get_ui_map", "get_interaction_surface", "get_protocol", "get_game_brain", "lookup"):
                tool = next(t for t in schemas if t["name"] == name)
                self.assertEqual(tool["inputSchema"]["properties"]["budget_bytes"]["default"], 12000)
        finally:
            if idx._db:
                idx._db.close()

    def test_game_brain_summarizes_game_context(self):
        live = json.loads((ROOT / "tests/fixtures/live_game_context.json").read_text(encoding="utf-8"))
        self.fixture.add("brain_probe", "BrainProbe", "specials", "return {}\n", "ModuleScript")
        self.fixture.write()
        mpath = self.fixture.root / "studio-import-manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mdata["gameContext"] = live
        mpath.write_text(json.dumps(mdata), encoding="utf-8")
        self.fixture.graph()
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            brain = idx.get_game_brain()
        finally:
            if idx._db:
                idx._db.close()
        self.assertNotIn("gameContext", brain)
        self.assertEqual(brain["gameContextSummary"]["moduleSnapshots"], len(live["moduleSnapshots"]))
        self.assertIn("get_runtime_snapshot", brain["gameContextSummary"]["hint"])
        self.assertLess(len(json.dumps(brain, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 24000)

    def test_fit_budget_unit(self):
        import copy
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import mcp as mcp_mod
        data = {"a": [{"name": f"item{i}", "text": "y" * 200, "tags": [str(j) for j in range(10)]} for i in range(300)],
                "b": ["z" * 1000, "w" * 1000], "c": {"k": list(range(5000))}, "d": 7}
        before = copy.deepcopy(data)
        out1 = mcp_mod._fit_budget(data, 24000)
        out2 = mcp_mod._fit_budget(data, 24000)
        self.assertEqual(data, before)
        self.assertEqual(out1, out2)
        self.assertLessEqual(mcp_mod._json_bytes(out1), 24000)
        self.assertTrue(out1["_budget"]["truncated"])
        self.assertIs(mcp_mod._fit_budget({"x": [1, 2]}, 24000)["x"] and mcp_mod._fit_budget(before["c"], 10**9), before["c"])
        self.assertIn("_budget", mcp_mod._fit_budget(list(range(20000)), 24000))

    def test_fit_budget_matches_reference_implementation(self):
        import copy
        import random
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import mcp as mcp_mod
        from potassium_ref_query_pkg.index import GameRefIndex

        def _old_fit_budget(data, max_bytes=mcp_mod.MAX_RESPONSE_BYTES):
            original = mcp_mod._json_bytes(data)
            if original <= max_bytes:
                return data
            note = {"truncated": True, "originalBytes": original, "maxBytes": max_bytes, "hint": mcp_mod._BUDGET_HINT}
            target = max_bytes - mcp_mod._json_bytes({"result": None, "_budget": note}) - 8
            holder = {"r": copy.deepcopy(data)}
            size = original
            while size > target:
                hit = mcp_mod._longest_list(holder["r"])
                if hit is None:
                    break
                parent, key, n = hit
                container = holder if parent is None else parent
                k = "r" if parent is None else key
                container[k] = container[k][: (n + 1) // 2]
                size = mcp_mod._json_bytes(holder["r"])
            for cap in (400, 120):
                if size <= target:
                    break
                mcp_mod._truncate_strings(holder, cap)
                size = mcp_mod._json_bytes(holder["r"])
            while size > target:
                root = holder["r"]
                if isinstance(root, dict):
                    cands = [(k, v) for k, v in root.items() if isinstance(v, (list, dict))]
                elif isinstance(root, list):
                    cands = [(i, v) for i, v in enumerate(root) if isinstance(v, (list, dict))]
                else:
                    cands = []
                if not cands:
                    holder["r"] = "<omitted: %d bytes>" % size
                    break
                sized = [(mcp_mod._json_bytes(v), str(k), k) for k, v in cands]
                nbytes, _, key = max(sized, key=lambda t: (t[0], t[1]))
                root[key] = "<omitted: %d bytes>" % nbytes
                size = mcp_mod._json_bytes(root)
            out = holder["r"]
            if isinstance(out, dict):
                out["_budget"] = note
                return out
            return {"result": out, "_budget": note}

        def check(data, max_bytes):
            before = copy.deepcopy(data)
            new = mcp_mod._fit_budget(data, max_bytes)
            self.assertEqual(data, before, "input must not be mutated")
            old = _old_fit_budget(data, max_bytes)
            self.assertEqual(mcp_mod._json_bytes(new), mcp_mod._json_bytes(old))
            self.assertEqual(json.dumps(new, ensure_ascii=False), json.dumps(old, ensure_ascii=False))

        check({"a": [{"name": f"item{i}", "text": "y" * 200, "tags": [str(j) for j in range(10)]} for i in range(300)],
               "b": ["z" * 1000, "w" * 1000], "c": {"k": list(range(5000))}, "d": 7}, 24000)
        check({"m": {"x": [{"q": [{"s": "t" * 50} for _ in range(40)], "u": "v" * 900} for _ in range(60)]}, "z": ["a" * 5000]}, 3000)
        check(list(range(20000)), 24000)
        check("s" * 50000, 24000)
        check({"only": "s" * 50000}, 24000)

        rng = random.Random(7)

        def gen(depth):
            kind = rng.random()
            if depth <= 0 or kind < 0.3:
                return rng.choice([rng.randint(-5, 10 ** 6), "w" * rng.randint(0, 700), None, True, 1.5, "\u00e9\u4e2d" * rng.randint(0, 40)])
            if kind < 0.65:
                return [gen(depth - 1) for _ in range(rng.randint(0, 30))]
            return {rng.choice(["a", "b", "c", "k1", "k10", "z", "m"]) + str(rng.randint(0, 20)): gen(depth - 1) for _ in range(rng.randint(0, 8))}

        for _ in range(100):
            check(gen(rng.randint(2, 5)), rng.choice([800, 2000, 6000, 24000]))

        self.fixture.add("fit_a", "FitA", "specials", 'local R = game.ReplicatedStorage.Remotes.R1\nR:FireServer("Cmd", 1)\nreturn {}\n', "LocalScript")
        self.fixture.write()
        self.fixture.graph()
        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            for name, args in (("get_mechanics", {"limit": 100}), ("get_protocol", {"kind": "remote", "limit": 100})):
                res = mcp_mod._dispatch_tool(idx, name, args)
                check(res, 24000)
                check(res, 700)
        finally:
            if idx._db:
                idx._db.close()

    def _replace_same_size_graph(self):
        path = self.fixture.root / "_ref/graph.json"
        stamp = path.stat().st_mtime_ns
        original = path.read_bytes()
        changed = original.replace(b"AlphaWidget", b"BravoWidget")
        self.assertNotEqual(original, changed)
        self.assertEqual(len(original), len(changed))
        tmp = path.with_suffix(".next")
        tmp.write_bytes(changed)
        os.utime(tmp, ns=(stamp, stamp))
        os.replace(tmp, path)
        self.assertEqual(path.stat().st_mtime_ns, stamp)

    def test_index_freshness_replacement_while_opening(self):
        from potassium_ref_query_pkg import mcp
        from potassium_ref_query_pkg.index import GameRefIndex
        import sqlite3
        self.fixture.add("widget", "AlphaWidget", "specials", "return 1")
        self.fixture.write().graph()
        for startup in (True, False):
            with self.subTest(startup=startup):
                graph = self.fixture.root / "_ref/graph.json"
                graph.write_bytes(graph.read_bytes().replace(b"BravoWidget", b"AlphaWidget"))
                holder = None if startup else mcp._IndexHolder(self.fixture.root)
                if holder:
                    stamp = graph.stat().st_mtime_ns + 2_000_000_000
                    os.utime(graph, ns=(stamp, stamp))
                opened = []
                def replace_during_open(*args, **kwargs):
                    index = GameRefIndex(*args, **kwargs)
                    opened.append(index)
                    if len(opened) == 1:
                        self._replace_same_size_graph()
                    return index
                try:
                    with mock.patch.object(mcp, "GameRefIndex", side_effect=replace_during_open):
                        if startup:
                            holder = mcp._IndexHolder(self.fixture.root)
                        self.assertIn("BravoWidget", holder.get()._node_lookup("widget")["logicalPath"])
                    self.assertEqual(len(opened), 2)
                    self.assertEqual(holder.reloads, 0 if startup else 1)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        opened[0]._db.execute("SELECT 1")
                finally:
                    if holder:
                        holder.close()

    def test_index_freshness_continuous_replacements_keep_last_good_index(self):
        from potassium_ref_query_pkg import mcp
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.add("widget", "AlphaWidget", "specials", "return 1")
        self.fixture.write().graph()
        holder = mcp._IndexHolder(self.fixture.root)
        graph = self.fixture.root / "_ref/graph.json"
        def touch():
            stamp = graph.stat().st_mtime_ns + 2_000_000_000
            os.utime(graph, ns=(stamp, stamp))
        def racing_open(*args, **kwargs):
            index = GameRefIndex(*args, **kwargs)
            touch()
            return index
        try:
            original = holder.index
            touch()
            with mock.patch.object(mcp, "GameRefIndex", side_effect=racing_open) as opening:
                self.assertIs(holder.get(), original)
                self.assertEqual(opening.call_count, 2)
                self.assertEqual(holder.reloads, 0)
            self.assertIsNot(holder.get(), original)
            self.assertEqual(holder.reloads, 1)
        finally:
            holder.close()

    def test_index_freshness_generation_removed_or_reverted_during_open(self):
        from potassium_ref_query_pkg import mcp
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.add("widget", "AlphaWidget", "specials", "return 1")
        self.fixture.write().graph()
        live = self.base / "live"
        live.mkdir()
        second = live / "gen-000002"
        shutil.copytree(self.fixture.root, second)
        def publish(n):
            (live / "live-status.json").write_text(json.dumps({
                "workspace": f"gen-{n:06d}", "generation": n}), encoding="utf-8")
        publish(1)
        def switch_before_open(path, **kwargs):
            publish(2)
            return GameRefIndex(path, **kwargs)
        with mock.patch.object(mcp, "GameRefIndex", side_effect=switch_before_open) as opening:
            holder = mcp._IndexHolder(live)
            self.assertEqual(opening.call_count, 2)
        try:
            original = holder.index
            self.assertEqual(holder._active, second)
            shutil.copytree(self.fixture.root, live / "gen-000001")
            publish(1)
            with mock.patch.object(mcp, "GameRefIndex", side_effect=switch_before_open):
                self.assertIs(holder.get(), original)
            self.assertEqual(holder.reloads, 0)
            self.assertFalse(holder.changed)
        finally:
            holder.close()

    def test_index_freshness_stale_same_size_sqlite(self):
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.add("widget", "AlphaWidget", "specials", "return 1")
        self.fixture.write().graph()
        self._replace_same_size_graph()
        index = GameRefIndex(self.fixture.root, fast=True)
        try:
            self.assertIn("BravoWidget", index._node_lookup("widget")["logicalPath"])
            self.assertTrue(index._full_loaded)
        finally:
            if index._db is not None:
                index._db.close()

    def test_index_freshness_atomic_replacement_with_preserved_timestamp(self):
        from potassium_ref_query_pkg.mcp import _IndexHolder
        self.fixture.add("widget", "AlphaWidget", "specials", "return 1")
        self.fixture.write().graph()
        holder = _IndexHolder(self.fixture.root)
        try:
            self.assertFalse(holder.get()._full_loaded)
            self.assertTrue(holder._prewarm_once())
            self._replace_same_size_graph()
            self.assertIn("BravoWidget", holder.get()._node_lookup("widget")["logicalPath"])
            holder.get()
            self.assertEqual(holder.reloads, 1)
        finally:
            holder.close()

    def test_search_scripts_sqlite_path_matches_full_graph(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.add("srch_a", "SrchA", "specials", 'local R = game.ReplicatedStorage.Remotes.R1\nR:FireServer("Cmd", 1)\nreturn {}\n', "LocalScript")
        self.fixture.add("srch_b", "SrchB", "specials", 'local x = 1\nprint("FireServer here")\nreturn x\n', "ModuleScript")
        self.fixture.write()
        self.fixture.graph()
        fast = GameRefIndex(self.fixture.root, fast=True)
        full = GameRefIndex(self.fixture.root, fast=False)
        try:
            self.assertIsNotNone(fast._db)
            for pat in ("ZZZ_no_such_text_ZZZ", "NoSuchTextQQ", "FireServer", "return", r"Cmd\W", "print"):
                for ic in (True, False):
                    a = fast.search_scripts(pat, limit=25, ignore_case=ic)
                    b = full.search_scripts(pat, limit=25, ignore_case=ic)
                    self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True), pat)
                    if pat.startswith(("ZZZ", "NoSuch")):
                        self.assertEqual(a["count"], 0)
                        self.assertFalse(fast._full_loaded, "a miss on the sqlite index must not load graph.json")
            self.assertGreater(fast.search_scripts("FireServer")["count"], 0)
            self.assertEqual(fast.search_scripts("FireServer", limit=1), full.search_scripts("FireServer", limit=1))
            # Cached repeat reads give the same answer.
            self.assertEqual(fast.search_scripts("FireServer"), full.search_scripts("FireServer"))
            # Path safety is lexical but must still refuse anything outside _ref.
            for bad in ("../graph.json", "readable/../graph.json", "..\\graph.json", "/graph.json", "C:/Windows/win.ini", "readable\\..\\..\\x", ""):
                self.assertIsNone(fast._safe_readable_path(bad), bad)
        finally:
            if fast._db:
                fast._db.close()

    def test_analyzer_keeps_unicode_separators_inside_luau_strings(self):
        from types import SimpleNamespace
        from potassium_ref_pkg import actions, data_schemas, semantics
        source = ('local label = "a\u2028b\u2029c\x85d"\nbutton.Activated:Connect(function()\n'
                  '    part:SetAttribute("Label", label)\nend)\n')
        result = semantics.extract_script_semantics(SimpleNamespace(text=source, missing=False))
        self.assertEqual(result["health"]["lineCount"], 4)
        self.assertEqual(result["attrOps"][0]["line"], 3)
        self.assertEqual(actions._bindings(source)[0]["span"], (2, 4))
        table = 'return {\n    First = {\n        Value = "x\u2028        Fake = 42,\u2028y",\n    },\n}\n'
        parsed = data_schemas.extract_table_schema(table)
        self.assertEqual(parsed["unionSchema"], {"Value": "string"})
        self.assertNotIn("Fake", parsed["samples"][0]["fields"])

    def test_source_line_numbers_ignore_unicode_separators_inside_strings(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        self.fixture.nodes.append(dict(id="world", name="Workspace", className="Workspace", parentId=None))
        source = 'local label = "a\u2028b\u2029c\x85d"\nreturn {\n    Label = label,\n}\n'
        self.fixture.add("original", "Labels", "specials", source)
        self.fixture.add("duplicate", "Labels", "world", source)
        self.fixture.write().graph()
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                hits = idx.search_scripts("Label = label")["matches"]
                self.assertTrue(hits)
                self.assertEqual({hit["line"] for hit in hits}, {3})
                for sid in ("original", "duplicate"):
                    self.assertEqual(idx.inspect_data_table(sid)["entries"][0]["line"], 3)
                    self.assertIn("Label = label", idx._read_lines_light(sid, 3, 3)["text"])
                    result = idx.read_script_lines(sid, 1, 3)
                    self.assertEqual(result["totalLines"], 4)
                    self.assertIn(source.partition("\n")[0], result["content"])
            finally:
                if idx._db is not None:
                    idx._db.close()

    def test_search_line_boundaries(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg.mcp import _dispatch_tool
        self.fixture.add("edge", "Edge", "specials", "local a = 1\nprint(a)\nreturn a\n")
        self.fixture.write().graph()
        for fast in (True, False):
            idx = GameRefIndex(self.fixture.root, fast=fast)
            try:
                patterns = [r"^print\(a\)$", r"\Aprint\(a\)\Z", r"(?<!\n)print\(a\)(?!\n)"]
                if sys.version_info >= (3, 11):
                    patterns.extend([r"print\(a\)(?>\nreturn|)\B", r"print\(a\)(?:\nreturn)?+\B"])
                for pattern in patterns:
                    result = _dispatch_tool(idx, "search", {"mode": "text", "query": pattern})
                    self.assertEqual([(h["line"], h["text"]) for h in result["matches"]],
                                     [(2, "print(a)")], pattern)
                self.assertEqual(idx.search_scripts(r"print\(a\)\nreturn")["count"], 0)
                if fast:
                    self.assertFalse(idx._full_loaded)
            finally:
                if idx._db is not None:
                    idx._db.close()

    def test_live_exporter_wire_format_gamecontext(self):
        # tests/fixtures/live_game_context.json is a trimmed slice of gameContext written by the real Luau exporter
        # on a live Roblox client; every key it carries must be consumed by the Python analyzer without error.
        live = json.loads((ROOT / "tests/fixtures/live_game_context.json").read_text(encoding="utf-8"))
        self.fixture.add("wire_probe", "WireProbe", "specials", "return {}\n", "ModuleScript")
        self.fixture.write()
        mpath = self.fixture.root / "studio-import-manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mdata["gameContext"] = live
        mpath.write_text(json.dumps(mdata), encoding="utf-8")
        self.fixture.graph()
        mech = (self.fixture.root / "_ref/MECHANICS.md").read_text(encoding="utf-8")
        self.assertIn("Runtime module config snapshots (3, read-only, loaded modules only)", mech)
        self.assertIn(f"{len(live['loadedModules'])} loaded modules", mech)
        self.assertLessEqual(len(mech.encode("utf-8")), 10000)

    def test_packets_review_regressions(self):
        # Gameplay buffer use in a script that merely mentions a Remote must not become a packet table.
        self.fixture.add("pixels", "Pixels", "specials", (
            "local R = game.ReplicatedStorage.Notify\n"
            "local function setOpaque(pixels, idx)\n    buffer.writeu8(pixels, idx + 3, 255)\nend\n"
            "local function decodeTile(chunkBuf, off)\n    local tileType = buffer.readu8(chunkBuf, off)\n"
            "    if tileType == 1 then renderGrass(off)\n    elseif tileType == 2 then renderWater(off) end\nend\n"
            + "".join(f"local x{i} = {i}\n" for i in range(160))
            + "R:FireServer('ready')\n"
        ), "LocalScript")
        # Two opposite-direction events that both use constant id 0 must stay two packets.
        self.fixture.add("swing", "Swing", "specials", (
            "local function WriteEVENT_Swing(v)\n    buffer.writeu8(b, 0, 0)\n    buffer.writeu16(b, 1, v.target)\nend\n"
            "Remote:FireServer(b)\n"
        ), "LocalScript")
        self.fixture.add("vfx", "Vfx", "specials", (
            "local function WriteEVENT_SpawnVFX(v)\n    buffer.writeu8(b, 0, 0)\n    buffer.writef32(b, 1, v.x)\nend\n"
            "Remote:FireClient(p, b)\n"
        ), "Script")
        self.fixture.write()
        graph = self.fixture.graph()
        names = sorted(p["name"] for p in graph["packets"] if p["framework"] == "buffer-codec")
        self.assertEqual(names, ["SpawnVFX", "Swing"])

    def test_bytenet_review_regressions(self):
        self.fixture.add("bytenet_defs", "BytenetDefs", "specials", (
            "local ByteNet = require(script.Parent.ByteNet)\n"
            "local combat = ByteNet.defineNamespace('combat', function()\n"
            "    return {\n"
            "        hit = ByteNet.definePacket({\n"
            "            value = ByteNet.array(ByteNet.struct({ id = ByteNet.uint16, dmg = ByteNet.uint8 })),\n"
            "        }),\n"
            "        attrs = ByteNet.definePacket({\n"
            "            -- format: '(k,v)' and a stray ) in a comment\n"
            "            value = ByteNet.map(ByteNet.string, ByteNet.uint16),\n"
            "        }),\n"
            "    }\n"
            "end)\n"
            "local globalPing = ByteNet.definePacket({ value = ByteNet.nothing })\n"
            "return combat\n"
        ), "ModuleScript")
        self.fixture.add("chat_user", "ChatUser", "specials", "local chat = {}\nchat.send('hi')\nreturn chat\n", "LocalScript")
        self.fixture.write()
        graph = self.fixture.graph()
        by_name = {p["name"]: p for p in graph["packets"] if p["framework"] == "ByteNet"}
        self.assertEqual(by_name["hit"]["namespace"], "combat")
        self.assertEqual(by_name["attrs"]["namespace"], "combat")
        self.assertIsNone(by_name["globalPing"]["namespace"])
        self.assertEqual([(f["name"], f["type"]) for f in by_name["attrs"]["fields"]], [("value", "map(string, uint16)")])
        self.assertEqual([f["name"] for f in by_name["hit"]["fields"]], ["value"])

    def test_family6_real_zap_compiler_output(self):
        # Fixtures produced by the official Zap compiler (red-blox/zap 0.6.29) from tests/fixtures/zap/net.zap.
        fixtures = ROOT / "tests/fixtures/zap"
        self.fixture.add("zap_client", "ZapClient", "specials", (fixtures / "client.luau").read_text(encoding="utf-8"), "LocalScript")
        self.fixture.add("zap_server", "ZapServer", "specials", (fixtures / "server.luau").read_text(encoding="utf-8"), "Script")
        self.fixture.write()
        graph = self.fixture.graph()
        by_name = {p["name"]: p for p in graph["packets"] if p["framework"] == "Zap"}
        self.assertEqual(sorted(by_name), ["Attack", "Damage"])
        self.assertEqual((by_name["Attack"]["direction"], [(f["name"], f["type"]) for f in by_name["Attack"]["fields"]]), ("C->S", [("combo", "u16"), ("power", "f32")]))
        self.assertEqual((by_name["Damage"]["direction"], [(f["name"], f["type"]) for f in by_name["Damage"]["fields"]]), ("S->C", [("amount", "u8"), ("crit", "boolean")]))

    def test_family6_real_blink_compiler_output(self):
        # Fixtures are produced by the official Blink compiler (1Axen/blink, MIT) from tests/fixtures/blink/Net.blink.
        fixtures = ROOT / "tests/fixtures/blink"
        self.fixture.add("blink_client", "NetClient", "specials", (fixtures / "Client.luau").read_text(encoding="utf-8"), "LocalScript")
        self.fixture.add("blink_server", "NetServer", "specials", (fixtures / "Server.luau").read_text(encoding="utf-8"), "Script")
        self.fixture.write()
        graph = self.fixture.graph()
        by_name = {p["name"]: p for p in graph["packets"] if p["framework"] == "buffer-codec"}
        self.assertEqual(sorted(by_name), ["Attack", "Damage"])
        attack, damage = by_name["Attack"], by_name["Damage"]
        self.assertEqual((attack["id"], attack["direction"]), (0, "C->S"))
        self.assertEqual([(f["name"], f["type"]) for f in attack["fields"]][:2], [("Combo", "u16"), ("Power", "f32")])
        self.assertEqual((damage["id"], damage["direction"]), (1, "S->C"))
        self.assertEqual([(f["name"], f["type"]) for f in damage["fields"]], [("Amount", "u8"), ("Crit", "u8")])


def benchmark(directory, count):
    fixture = Fixture(directory)
    for index in range(max(0, count - 1)):
        source = ('local sibling = require(script.Parent.GrappleReplicator)\n'
                  'local remote = game:GetService("ReplicatedStorage").Remotes.Action\n'
                  'local t = {}\nfunction t.new() return {} end\nfunction t:Step() remote:FireServer() end\nreturn t\n')
        fixture.add(f"module{index:06}", f"Module {index:04}", "specials", source)
    fixture.write()
    inputs = tree_hashes(directory, exclude_ref=True)
    report = ref.run(directory)
    first = tree_hashes(directory / "_ref")
    again = ref.run(directory)
    assert first == tree_hashes(directory / "_ref")
    assert inputs == tree_hashes(directory, exclude_ref=True)
    assert report["stats"]["require"]["resolved"] == count - 1
    assert report["stats"]["remote"]["resolved"] == count - 1
    return {"scriptCount": len(fixture.sources), "sourceBytes": sum(len(value) for value in fixture.sources.values()),
            "firstSeconds": report["elapsedSeconds"], "secondSeconds": again["elapsedSeconds"],
            "deterministic": True, "originalFilesUnchanged": True, "stats": report["stats"]}


class RemoteSignatureTests(unittest.TestCase):
    """Merged per-remote signature: precedence, optional slots, unknowns, determinism, untyped filter, helper parity."""

    @staticmethod
    def _mods():
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_pkg import surface
        from potassium_ref_query_pkg import index as index_mod
        return surface, index_mod

    @staticmethod
    def _send(api, shapes, count=None, direction="client->server", static=None):
        s = {"api": api, "direction": direction, "argCount": len(shapes) if count is None else count, "argShapes": shapes, "script": "n1", "line": 1}
        if static is not None:
            s["staticArgTypes"] = static
        return s

    def _item(self, **kw):
        base = {"id": "r1", "logicalPath": "RS/Equip", "className": "RemoteEvent", "sends": [], "listeners": []}
        base.update(kw)
        return base

    def test_precedence_observed_static_literal_and_unknown(self):
        surface, index_mod = self._mods()
        item = self._item(
            sends=[self._send("FireServer", ["u1", "true", "p2", "\"x\""])],
            inferredArgTypes=["Instance|nil", "string", None, None],
            liveSpy={"count": 3, "observedArgTypes": ["Vector3"], "clientToServerCount": 3},
        )
        for mod in (surface, index_mod):
            m = mod.merge_remote_signature(item)
            self.assertEqual(m["signature"]["c2s"], "FireServer(Vector3, string, ?, string)")
            self.assertEqual(m["signatureSources"]["c2s"], "OS?L")
            self.assertEqual((m["typedSlots"], m["totalSlots"]), (3, 4))
            self.assertNotIn("s2c", m["signature"])

    def test_optional_slots_and_listener_direction(self):
        surface, index_mod = self._mods()
        item = self._item(
            className="RemoteFunction",
            sends=[self._send("InvokeServer", ["1", "\"a\"", "true"]), self._send("InvokeServer", ["2"])],
            listeners=[{"api": "OnClientInvoke", "direction": "server->client", "params": ["a", "b"], "script": "n2", "line": 3}],
            inferredListenerArgTypes=["Instance"],
        )
        m = surface.merge_remote_signature(item)
        self.assertEqual(m["signature"]["c2s"], "InvokeServer(number, string?, boolean?)")
        self.assertEqual(m["signature"]["s2c"], "OnClientInvoke(Instance, ?)")
        self.assertEqual(m["signatureSources"], {"c2s": "LLL", "s2c": "U?"})
        self.assertEqual((m["typedSlots"], m["totalSlots"]), (4, 5))
        self.assertEqual(m, index_mod.merge_remote_signature(item))

    def test_no_sites_omits_direction_and_zero_args_is_typed(self):
        surface, _ = self._mods()
        m = surface.merge_remote_signature(self._item(sends=[self._send("FireServer", [])]))
        self.assertEqual(m["signature"], {"c2s": "FireServer()"})
        self.assertEqual((m["typedSlots"], m["totalSlots"]), (0, 0))
        self.assertEqual(surface.merge_remote_signature(self._item())["signature"], {})

    def test_deterministic_and_helper_parity(self):
        import inspect
        surface, index_mod = self._mods()
        item = self._item(
            sends=[self._send("FireServer", ["p1", "nil"]), self._send("FireClient", ["plr", "5"], direction="server->client")],
            listeners=[{"api": "OnClientEvent:Connect", "direction": "server->client", "params": ["x"], "script": "n2", "line": 3}],
        )
        first = json.dumps(surface.merge_remote_signature(item), sort_keys=True)
        self.assertEqual(first, json.dumps(surface.merge_remote_signature(json.loads(json.dumps(item))), sort_keys=True))
        self.assertEqual(first, json.dumps(index_mod.merge_remote_signature(item), sort_keys=True))
        for name in ("merge_remote_signature", "_sig_direction", "_sig_union", "_sig_known", "_sig_literal_type"):
            self.assertEqual(inspect.getsource(getattr(surface, name)), inspect.getsource(getattr(index_mod, name)), name)
        self.assertEqual(surface._SIG_NUM.pattern, index_mod._SIG_NUM.pattern)
        # FireClient's leading player argument is not a payload slot.
        self.assertEqual(surface.merge_remote_signature(item)["signature"]["s2c"], "OnClientEvent(number)")

    def test_untyped_filter_orders_by_traffic_and_skips_bindables(self):
        _, index_mod = self._mods()
        quiet = self._item(id="a", logicalPath="RS/Quiet", sends=[self._send("FireServer", ["p1"])])
        busy = self._item(id="b", logicalPath="RS/Busy", sends=[self._send("FireServer", ["p1"])], liveSpy={"count": 50, "clientToServerCount": 50})
        typed = self._item(id="c", logicalPath="RS/Typed", sends=[self._send("FireServer", ["true"])])
        bind = self._item(id="d", logicalPath="RS/Bind", className="BindableEvent", sends=[self._send("Fire", ["p1"], direction="local")])
        out = index_mod.GameRefIndex._untyped_protocol("", [quiet, typed, bind, busy], 10)
        self.assertEqual([r["logicalPath"] for r in out["remotes"]], ["RS/Busy", "RS/Quiet"])
        self.assertEqual(out["untypedTotal"], 2)
        self.assertTrue(all(r["typedSlots"] < r["totalSlots"] for r in out["remotes"]))
        self.assertEqual(index_mod.GameRefIndex._untyped_protocol("", [quiet, busy], 1)["count"], 1)

    def test_schema_exposes_untyped_and_visible_tools_unchanged(self):
        self._mods()
        from potassium_ref_query_pkg import mcp as mcp_mod
        tool = next(t for t in mcp_mod.MCP_TOOLS if t["name"] == "get_protocol")
        self.assertEqual(tool["inputSchema"]["properties"]["untyped"]["type"], "boolean")


class RenderFixTests(unittest.TestCase):
    def setUp(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))

    def test_interaction_surface_cs_row_ignores_listener_live_evidence(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.surface import build_interaction_surface, render_interaction_surface_md
        nodes = {
            "s1": NS(logical="StarterGui/Hud/Sender", readable="s1.luau", segments=("StarterGui", "Hud", "Sender")),
            "s2": NS(logical="Players/Acct/PlayerGui/Hud/Sender", readable="s2.luau", segments=("Players", "Acct", "PlayerGui", "Hud", "Sender")),
        }
        export = NS(nodes=nodes)
        protocol = [
            {"id": "r1", "className": "RemoteEvent", "logicalPath": "ReplicatedStorage/NB/FragmentUpdate",
             "sends": [{"direction": "client->server", "api": "FireServer", "script": "s1", "line": 7, "argCount": 0},
                       {"direction": "client->server", "api": "FireServer", "script": "s2", "line": 7, "argCount": 0}],
             "listeners": [{"script": "s1", "line": 9}],
             "liveSpy": {"count": 1, "clientToServerCount": 0, "serverToClientCount": 1, "sampleArgs": "{x=1}"},
             "observedSamples": [{"direction": "server->client", "evidence": "observed-live-flow"}]},
            {"id": "r2", "className": "RemoteEvent", "logicalPath": "ReplicatedStorage/NB/ListenOnly",
             "sends": [], "listeners": [{"script": "s1", "line": 3}],
             "liveSpy": {"count": 1, "clientToServerCount": 0, "serverToClientCount": 2},
             "observedSamples": [{"direction": "server->client"}]},
        ]
        surface = build_interaction_surface(export, protocol, {}, {}, [], [], {}, set())
        self.assertEqual([e["name"] for e in surface["entrypoints"]], ["FragmentUpdate"])
        entry = surface["entrypoints"][0]
        self.assertTrue(entry["callExpr"].endswith(":FireServer()"), entry["callExpr"])
        self.assertFalse(entry["liveVerified"])
        self.assertFalse(entry["gcVerified"])
        self.assertIsNone(entry["liveSpy"])
        self.assertEqual(len(entry["callers"]), 1)
        text = render_interaction_surface_md(surface)
        self.assertNotIn("[LIVE]", text)
        self.assertNotIn("spy:", text)

    def test_canonical_site_key_and_dedupe_sites(self):
        from potassium_ref_pkg.model import canonical_site_key, dedupe_sites
        self.assertEqual(canonical_site_key("Players/Moonfox/PlayerGui/Hud/Bash"), "StarterGui/Hud/Bash")
        self.assertEqual(canonical_site_key("Players/Moonfox/PlayerScripts/Cam"), "StarterPlayer/StarterPlayerScripts/Cam")
        self.assertEqual(canonical_site_key("Players/Moonfox/Backpack/Sword/Swing"), "StarterPack/Sword/Swing")
        self.assertEqual(canonical_site_key("Workspace/Models/A/Bash"), "Workspace/Models/A/Bash")
        items = [
            {"logicalPath": "Players/Moonfox/PlayerGui/Hud/Bash", "line": 4},
            {"logicalPath": "StarterGui/Hud/Bash", "line": 4},
            {"logicalPath": "Workspace/M/Bash", "line": 4},
            {"logicalPath": "Workspace/M/Bash", "line": 4},
            {"logicalPath": "Workspace/M/Bash", "line": 5},
        ]
        out = dedupe_sites(items, lambda x: x["logicalPath"], lambda x: x["line"])
        self.assertEqual([(x["logicalPath"], x["line"]) for x in out],
                         [("StarterGui/Hud/Bash", 4), ("Workspace/M/Bash", 4), ("Workspace/M/Bash", 5)])

    def test_anti_cheat_dedupes_clones_and_hides_account_names(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.anticheat import build_anti_cheat_map, render_anti_cheat_markdown
        src = "local p = game.Players.LocalPlayer\np:Kick('x')\n"

        def node(i, logical):
            return NS(id=i, logical=logical, segments=tuple(logical.split("/")), missing=False, text=src, cls="LocalScript")

        export = NS(scripts=[
            node("a", "Players/Moonfox/PlayerGui/Guard"),
            node("b", "StarterGui/Guard"),
            node("c", "Workspace/Models/Guard"),
            node("d", "Workspace/Models/Guard"),
            node("e", "Workspace/Chars/Zephyr/Guard"),
            node("f", "ZephyrModel/Guard"),
        ])
        table = build_anti_cheat_map(export)
        kicks = [f for f in table["findings"] if f["category"] == "kick"]
        self.assertEqual([f["script"] for f in kicks], ["b"])
        self.assertEqual(table["summary"]["kick"]["count"], 1)
        text = render_anti_cheat_markdown({"findings": [kicks[0]], "summary": table["summary"], "serverValidators": []},
                                          lambda i: "Players/Moonfox/PlayerGui/Guard")
        self.assertNotIn("Moonfox", text)
        self.assertIn("Players/&lt;LocalPlayer&gt;/PlayerGui/Guard", text)

    def test_animation_hooks_clone_normalization_and_budget(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.animhooks import build_animation_hooks, render_animation_hooks_markdown
        src = 'local t = a:LoadAnimation(x)\nt:GetMarkerReachedSignal("Hit"):Connect(function() R:FireServer() end)\n'

        def node(i, logical, text=src):
            return NS(id=i, logical=logical, missing=False, text=text)

        hooks = build_animation_hooks(NS(scripts=[node("a", "Players/Moonfox/PlayerGui/Hud/Combat"), node("b", "StarterGui/Hud/Combat")]))
        self.assertEqual([h["path"] for h in hooks], ["StarterGui/Hud/Combat"])
        self.assertNotIn("Moonfox", render_animation_hooks_markdown(hooks))
        self.assertIn("No animation event hooks found", render_animation_hooks_markdown([]))
        many = build_animation_hooks(NS(scripts=[node(f"s{i}", f"StarterGui/Big/S{i:04d}", src.replace("Hit", f"M{i}")) for i in range(600)]))
        self.assertEqual(len(many), 600)
        page = render_animation_hooks_markdown(many)
        self.assertLessEqual(len(page.encode("utf-8")), ref.PAGE_BYTES)
        self.assertIn("more hook(s) in graph.json", page)

    def test_animation_hooks_skip_comments_and_find_handler_remote(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.animhooks import build_animation_hooks

        def hooks_for(src):
            return build_animation_hooks(NS(scripts=[NS(id="s", logical="StarterGui/Hud/Anim", missing=False, text=src)]))

        self.assertEqual(hooks_for('--[[\nt:GetMarkerReachedSignal("Dead"):Connect(function() end)\n]]'), [])
        self.assertEqual(hooks_for('x=1 -- t:GetMarkerReachedSignal("Dead"):Connect(f)'), [])
        string_comment = hooks_for('local s="--" t:GetMarkerReachedSignal("A"):Connect(f)')
        self.assertEqual([(h["marker"], h["calls"]) for h in string_comment], [("A", "f")])
        nested = hooks_for('t:GetMarkerReachedSignal("H"):Connect(function() pcall(function() x() end) Remote:FireServer() end)')
        self.assertEqual([(h["marker"], h["calls"]) for h in nested], [("H", "Remote:FireServer")])
        legend = hooks_for('t:GetMarkerReachedSignal("H"):Connect(function() send(legend) Remote:FireServer() end)')
        self.assertEqual([(h["marker"], h["calls"]) for h in legend], [("H", "Remote:FireServer")])

    def test_state_bus_rows_dedupe_cloned_sites(self):
        from potassium_ref_pkg.render import _dedupe_bus
        sites = [{"logicalPath": "Players/Moonfox/PlayerGui/Hud/Bash", "line": 3},
                 {"logicalPath": "StarterGui/Hud/Bash", "line": 3},
                 {"logicalPath": "Workspace/A/Bash", "line": 3},
                 {"logicalPath": "Workspace/A/Bash", "line": 3}]
        self.assertEqual([x["logicalPath"] for x in _dedupe_bus(sites)], ["StarterGui/Hud/Bash", "Workspace/A/Bash"])
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.model import source_key_fn
        nodes = {i: NS(text="print(1)") for i in ("a", "b", "c")}
        nodes["d"] = NS(text="print(2)")
        skey = source_key_fn(NS(nodes=nodes))
        sites = [{"logicalPath": "ZephyrModel/Bash", "line": 5, "script": "a"},
                 {"logicalPath": "Workspace/Chars/Zephyr/Bash", "line": 5, "script": "b"},
                 {"logicalPath": "StarterPlayer/StarterCharacterScripts/Bash", "line": 5, "script": "c"},
                 {"logicalPath": "Workspace/Other/Bash", "line": 5, "script": "d"}]
        self.assertEqual([x["script"] for x in _dedupe_bus(sites, skey)], ["c", "d"])

    def test_physics_core_note_uses_raw_gameplay_count(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.surface import build_interaction_surface, render_interaction_surface_md
        nodes = {i: NS(text="x.WalkSpeed = 1", logical="p", readable="p", segments=("p",)) for i in "abcde"}
        export = NS(nodes=nodes)
        writes = [{"script": i, "logicalPath": path, "line": 3, "readableFile": f"{i}.luau"} for i, path in
                  zip("abc", ["Workspace/Chars/Zephyr/Bash", "ZephyrModel/Bash", "StarterPlayer/StarterCharacterScripts/Bash"])]
        writes += [{"script": "d", "logicalPath": "Players/Acct/PlayerScripts/PlayerModule/Cam", "line": 9, "readableFile": "d.luau", "isRobloxCore": True}]
        pm = {"property": "WalkSpeed", "writes": writes, "writeCount": 4, "gameplayWriteCount": 3, "readCount": 0}
        surface = build_interaction_surface(export, [], {}, {}, [], [pm], {}, set())
        self.assertEqual(surface["physicsMutators"][0]["rawGameplayWrites"], 3)
        self.assertEqual(len(surface["physicsMutators"][0]["writes"]), 2)
        text = render_interaction_surface_md(surface)
        self.assertIn("(+1 core)", text)
        self.assertEqual(text.count("Bash:3"), 1)

    def test_fix_code_spans(self):
        from potassium_ref_pkg.model import fix_code_spans
        self.assertEqual(fix_code_spans("- `a&#124;b` ok"), "- `a|b` ok")
        self.assertEqual(fix_code_spans("| `a&#124;b` | c |"), "| `a\\|b` | c |")
        self.assertEqual(fix_code_spans("- `x &gt; 5` and `t&#91;1&#93;`"), "- `x > 5` and `t[1]`")
        self.assertEqual(fix_code_spans("a &gt; b &#124; c `d`"), "a > b | c `d`")
        fenced = "```\n`a&#124;b`\n```"
        self.assertEqual(fix_code_spans(fenced), fenced)
        self.assertEqual(fix_code_spans("- `a&#96;b`"), "- `` a`b ``")

    def test_extract_table_schema_keeps_nested_calls_whole(self):
        from potassium_ref_pkg.data_schemas import _top_level_value, extract_table_schema
        self.assertEqual(_top_level_value("Color3.fromRGB(101, 200, 50), -- c"), "Color3.fromRGB(101, 200, 50)")
        self.assertEqual(_top_level_value('"a, b", X = 1'), '"a, b"')
        self.assertEqual(_top_level_value("{1, 2}; y"), "{1, 2}")
        text = (
            "return {\n"
            "\tSword = {\n"
            "\t\tColor = Color3.fromRGB(101, 200, 50),\n"
            "\t\tTilt = CFrame.Angles(3.14, 0, 0),\n"
            '\t\tLabel = "Hi, there", Cost = 5,\n'
            "\t},\n"
            "}\n"
        )
        schema = extract_table_schema(text)
        fields = schema["samples"][0]["fields"]
        self.assertEqual(fields["Color"], "Color3.fromRGB(101, 200, 50)")
        self.assertEqual(fields["Tilt"], "CFrame.Angles(3.14, 0, 0)")
        self.assertEqual(fields["Label"], '"Hi, there"')

    def test_class_line_numbers_use_line_index(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg import semantics
        text = ("-- héllo\r\nlocal Gun = {}\nGun.__index = Gun\n\n"
                "function Gun.new(owner)\n\treturn setmetatable({Owner = owner}, Gun)\nend\n"
                "-- 日本語\r\nfunction Gun:Fire(target, power)\nend\n\nfunction Gun:Reload()\nend\n")
        offsets = semantics._newline_offsets(text)
        for pos in range(len(text) + 1):
            self.assertEqual(semantics._line_at(offsets, pos), text.count("\n", 0, pos) + 1, pos)
        self.assertEqual(semantics._newline_offsets("no newline"), [])
        node = NS(text=text, missing=False, name="Gun", segments=("ReplicatedStorage", "Gun"))
        (cls,) = semantics.extract_script_semantics(node)["classes"]
        self.assertEqual(cls["line"], 3)
        self.assertEqual([(c["name"], c["line"]) for c in cls["constructors"]], [("new", 5)])
        self.assertEqual([(m["name"], m["line"]) for m in cls["methods"]], [("Fire", 9), ("Reload", 12)])

class Wave20PrivacyTests(unittest.TestCase):
    """Wave 20: account-name normalization, attribute redaction, entities, anti-cheat noise, PATH-MAP, pools, schemas."""

    LOCAL, OTHER = "TestUserA", "TestUserB"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="w20-", dir=QA)
        self.base = Path(self.temp.name)
        self.fixture = Fixture(self.base / "export")

    def tearDown(self):
        self.temp.cleanup()

    def _players_fixture(self):
        f = self.fixture
        f.nodes.extend([
            dict(id="ws", name="Workspace", className="Workspace", parentId=None),
            dict(id="chars", name="Chars", className="Folder", parentId="ws"),
            dict(id="plrs", name="Players", className="Players", parentId=None),
            dict(id="pa", name=self.LOCAL, className="Player", parentId="plrs"),
            dict(id="pa_gui", name="PlayerGui", className="PlayerGui", parentId="pa"),
            dict(id="pb", name=self.OTHER, className="Player", parentId="plrs"),
            dict(id="ca", name=self.LOCAL, className="Model", parentId="chars"),
            dict(id="cb", name=self.OTHER, className="Model", parentId="chars"),
        ])
        f.add("hud", "Hud", "pa_gui", "local P = game.Players.LocalPlayer\nP:Kick('x')\n", "LocalScript")
        f.add("hud_b", "Hud", "pb", "return 1\n", "ModuleScript")
        f.add("orphan", "Main", None, "return {}\n")
        f.write()
        manifest_path = f.root / "studio-import-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["gameContext"] = {
            "characterAttributes": {"DisplayName": "Fancy" + self.LOCAL, "Name": self.LOCAL, "Owner1": 5, "Emptied123456789": 3,
                                    "Mode": "Tank", "Notes": "free text with many words inside", "Vec": "Vector2(0.5, 0.2)", "Id": 123456789012},
            "worldTree": [{"className": "Folder", "name": "Chars", "children": [
                {"className": "Model", "name": self.LOCAL, "children": [
                    {"className": "Humanoid", "name": "Humanoid", "attributes": {"Name": self.LOCAL}}]},
                {"className": "Model", "name": self.OTHER, "children": [
                    {"className": "Humanoid", "name": "Humanoid", "attributes": {"Name": self.OTHER}}]}]}],
            "verifiedLiveFlows": [{"path": f"Players.{self.LOCAL}.PlayerGui.Hud", "other": f"Players/{self.OTHER}/Backpack/Tool"}],
        }
        manifest_path.write_bytes(ref.json_bytes(manifest))

    def _all_text(self, root):
        chunks = []
        for path in (root / "_ref").rglob("*"):
            rel = path.relative_to(root / "_ref").as_posix()
            if not path.is_file():
                continue
            chunks.append(rel)
            if rel.startswith("readable/") or path.suffix == ".sqlite":
                continue
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
        import sqlite3
        con = sqlite3.connect(root / "_ref/query.sqlite")
        for table, in con.execute("select name from sqlite_master where type='table'").fetchall():
            for row in con.execute(f'select * from "{table}"'):
                chunks.append(" ".join(str(x) for x in row))
        con.close()
        return "\n".join(chunks)

    def test_account_names_are_normalized_everywhere_and_deterministic(self):
        self._players_fixture()
        graph = self.fixture.graph()
        blob = self._all_text(self.fixture.root)
        for name in (self.LOCAL, self.OTHER, "Fancy" + self.LOCAL):
            self.assertNotIn(name, blob)
        self.assertIn("Players/<LocalPlayer>/PlayerGui/Hud", blob)
        self.assertIn("Players/<OtherPlayer>/Hud", blob)
        self.assertTrue((self.fixture.root / "_ref/readable/Players/_LocalPlayer_/PlayerGui/Hud.client.luau").is_file())
        self.assertTrue((self.fixture.root / "_ref/readable/Players/_OtherPlayer_/Hud.luau").is_file())
        world = (self.fixture.root / "_ref/WORLD-TREE.md").read_text(encoding="utf-8")
        self.assertIn("<LocalPlayer>", world)
        self.assertIn("<OtherPlayer>", world)
        self.assertNotIn("Name=", world)  # Humanoid Name attribute dropped
        self.assertTrue(all("Players/" not in n["logicalPath"] or "/<" in n["logicalPath"] for n in graph["nodes"]))
        first = (self.fixture.root / "_ref/graph.json").read_bytes()
        first_pm = (self.fixture.root / "_ref/PATH-MAP.tsv").read_bytes()
        ref.run(self.fixture.root)
        self.assertEqual((self.fixture.root / "_ref/graph.json").read_bytes(), first)
        self.assertEqual((self.fixture.root / "_ref/PATH-MAP.tsv").read_bytes(), first_pm)

    def test_final_scrub_and_stray_paths(self):
        from potassium_ref_pkg import privacy
        names = privacy.PlayerNames()
        names.add("TestUserA", local=True)
        names.add("TestUserB")
        names.add("ab")  # too short, ignored
        self.assertEqual(names.scrub("x TestUserA, TestUserB. TestUserAB testusera"), "x <LocalPlayer>, <OtherPlayer>. <LocalPlayer>B <LocalPlayer>")
        self.assertEqual(names.scrub("Players.TestUserC.PlayerGui.Hud"), "Players.<LocalPlayer>.PlayerGui.Hud")
        self.assertEqual(names.scrub("Players/TestUserC/Backpack/Tool"), "Players/<OtherPlayer>/Backpack/Tool")
        self.assertEqual(names.scrub("game.Players.LocalPlayer.PlayerGui"), "game.Players.LocalPlayer.PlayerGui")
        self.assertEqual(names.scrub("TESTUSERA says"), "<LocalPlayer> says")
        self.assertEqual(names.scrub("TestUserB_kills and testuserb2"), "<OtherPlayer>_kills and <OtherPlayer>2")
        names.add("Bob")
        self.assertEqual(names.scrub("Bobsled Bob"), "Bobsled <OtherPlayer>")
        self.assertEqual(names.scrub("ScoreBobBonus and scorebobbonus"), "Score<OtherPlayer>Bonus and scorebobbonus")
        names.add("Fancy Phrase")
        self.assertEqual(names.scrub("hi fancy   phrase!"), "hi <OtherPlayer>!")
        self.assertEqual(names.scrub("\uff34\uff45\uff53\uff54\uff35\uff53\uff45\uff52\uff22 x"), "<OtherPlayer> x")
        self.assertEqual(privacy.redact_attr_value("Bob_kills", names), "<string>")
        self.assertEqual(privacy.redact_attr_value("TESTUSERA", names), "<string>")
        self.assertEqual(privacy.redact_attr_value("6", names), "6")
        names.user_ids.add(987654321)
        self.assertEqual(names.scrub("id 987654321 in 1987654321 and 9876543210"), "id <UserId> in 1987654321 and 9876543210")
        self.assertEqual(names.scrub_obj([987654321, 5]), ["<UserId>", 5])
        self.assertEqual(names.scrub_obj({"TestUserA": ["TestUserB", 3]}), {"<LocalPlayer>": ["<OtherPlayer>", 3]})
        from potassium_ref_pkg.model import normalize_logical_path, canonical_site_key
        privacy.set_active(names)
        try:
            self.assertEqual(normalize_logical_path("Players/Whoever/PlayerGui/X"), "Players/<LocalPlayer>/PlayerGui/X")
            self.assertEqual(normalize_logical_path("Players/TestUserB/PlayerGui/X"), "Players/<OtherPlayer>/PlayerGui/X")
            self.assertEqual(canonical_site_key("Players/<OtherPlayer>/PlayerGui/Hud/Bash"), "StarterGui/Hud/Bash")
        finally:
            privacy.set_active(privacy.PlayerNames())

    def test_attribute_redaction(self):
        from potassium_ref_pkg import privacy
        names = privacy.PlayerNames()
        names.add("TestUserA", local=True)
        self.assertIsNone(privacy.redact_attr_key("DisplayName"))
        self.assertIsNone(privacy.redact_attr_key("Name"))
        self.assertIsNone(privacy.redact_attr_key("OwnerId"))
        self.assertEqual(privacy.redact_attr_key("Emptied123456789"), "Emptied<UserId>")
        self.assertEqual(privacy.redact_attr_key("Level12"), "Level12")
        v = lambda x: privacy.redact_attr_value(x, names)
        self.assertEqual(v("Tank"), "Tank")
        self.assertEqual(v("TestUserA"), "<string>")
        self.assertEqual(v("a free text sentence that is long"), "<string>")
        self.assertEqual(v("one two three words"), "<string>")
        self.assertEqual(v("12345"), "12345")
        self.assertEqual(v("1234567890123"), "<string>")
        self.assertEqual(v("call me!"), "<string>")
        self.assertEqual(privacy.redact_attr_value(123456, names, "PlaceId"), 123456)
        self.assertEqual(privacy.redact_attr_value(123456, names, "OwnerPlaceId"), 123456)
        names.user_ids.add(4242)
        self.assertEqual(v(4242), "<UserId>")  # known ids of any length
        self.assertEqual(privacy.redact_attr_value({"UserId": 777888999, "Pos": [4242, 5]}, names, "Info"),
                         {"UserId": "<UserId>", "Pos": ["<UserId>", 5]})
        self.assertEqual(v("123456789"), "<string>")
        self.assertEqual(v(1770000000), 1770000000)  # timestamp kept
        self.assertEqual(v(555666777), 555666777)  # unrelated 9-digit config number kept
        names.user_ids.add(987654321)
        self.assertEqual(v(987654321), "<UserId>")  # known player UserId
        self.assertEqual(privacy.redact_attr_value(111222333, names, "OwnerId"), "<UserId>")
        self.assertEqual(privacy.redact_attr_value("111222333", names, "TargetUserId"), "<UserId>")
        self.assertEqual(privacy.redact_attr_value(111222333, names, "ServerStartTime"), 111222333)
        self.assertEqual(privacy.redact_attr_key("Item987654321", names), "Item<UserId>")  # known id inside a key
        self.assertEqual(privacy.redact_attr_key("Item111222333", names), "Item111222333")
        self.assertEqual(v(1500), 1500)
        self.assertEqual(v(0.25), 0.25)
        self.assertEqual(v(True), True)
        self.assertEqual(v("Vector2(0.5, 0.2)"), "Vector2(0.5, 0.2)")
        self.assertEqual(v("NumberRange"), "NumberRange")
        self.assertEqual(privacy.redact_attr_map({"Name": "x", "Mode": "A", "T": {"preview": "TestUserA", "type": "string"}}, names),
                         {"Mode": "A", "T": {"preview": "<string>", "type": "string"}})
        self.assertEqual(privacy.redact_attr_map({"A": "x"}, names), {"A": "x"})

    def test_known_user_id_as_bare_json_number_keeps_graph_valid(self):
        self._players_fixture()
        path = self.fixture.root / "studio-import-manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["gameContext"]["characterAttributes"]["UserId"] = 987654321
        manifest["gameContext"]["configValues"] = [{"className": "NumberValue", "path": "ReplicatedStorage.X", "value": 987654321}]
        path.write_bytes(ref.json_bytes(manifest))
        ref.run(self.fixture.root)
        raw = (self.fixture.root / "_ref/graph.json").read_text(encoding="utf-8")
        graph = json.loads(raw)
        self.assertNotIn("987654321", self._all_text(self.fixture.root))
        self.assertEqual(graph["mechanics"]["gameContext"]["configValues"][0]["value"], "<UserId>")
        import sqlite3
        sqlite3.connect(self.fixture.root / "_ref/query.sqlite").close()

    def test_script_named_after_account_gets_one_clean_path_everywhere(self):
        self._players_fixture()
        self.fixture.add("named", self.LOCAL + "_Tool", "specials", "-- by " + self.LOCAL + "\nreturn {}\n")
        self.fixture.write()
        manifest_path = self.fixture.root / "studio-import-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["gameContext"] = {"characterAttributes": {"DisplayName": self.LOCAL}}
        manifest_path.write_bytes(ref.json_bytes(manifest))
        ref.run(self.fixture.root)
        ref_dir = self.fixture.root / "_ref"
        blob = self._all_text(self.fixture.root)
        self.assertNotIn(self.LOCAL, blob)
        rows = [r.split("\t") for r in (ref_dir / "PATH-MAP.tsv").read_text(encoding="utf-8").splitlines()[1:]]
        self.assertTrue(any(r[0].endswith("/<LocalPlayer>_Tool") for r in rows))
        for r in rows:
            self.assertTrue((ref_dir / r[1]).is_file(), r[1])
        import re as _re
        for md_path in ref_dir.rglob("*.md"):
            if "readable" in md_path.relative_to(ref_dir).parts:
                continue
            for target in _re.findall(r"\]\(([^)#]+)\)", md_path.read_text(encoding="utf-8")):
                if "://" in target or target.startswith("mailto"):
                    continue
                from urllib.parse import unquote
                self.assertTrue((md_path.parent / unquote(target)).exists(), (md_path.name, target))
        body = (ref_dir / [r[1] for r in rows if r[0].endswith("<LocalPlayer>_Tool")][0]).read_text(encoding="utf-8")
        self.assertNotIn(self.LOCAL, body)

    def test_game_context_redaction_end_to_end(self):
        self._players_fixture()
        self.fixture.graph()
        mech = (self.fixture.root / "_ref/graph.json").read_text(encoding="utf-8")
        graph = json.loads(mech)
        char = graph["mechanics"]["gameContext"]["characterAttributes"]
        self.assertNotIn("DisplayName", char)
        self.assertNotIn("Name", char)
        self.assertNotIn("Owner1", char)
        self.assertEqual(char["Emptied<UserId>"], 3)
        self.assertEqual(char["Mode"], "Tank")
        self.assertEqual(char["Notes"], "<string>")
        self.assertEqual(char["Vec"], "Vector2(0.5, 0.2)")
        self.assertEqual(char["Id"], 123456789012)  # not a known id, key is not id-like

    def test_no_html_entities_in_plain_markdown(self):
        from potassium_ref_pkg.model import fix_code_spans, md
        self.assertEqual(fix_code_spans("a &gt; b &#124; c &amp; d &lt; e"), "a > b | c & d < e")
        self.assertEqual(fix_code_spans("| a &#124; b | `c &#124; d` |"), "| a \\| b | `c \\| d` |")
        self.assertEqual(fix_code_spans("x &#91;t&#93; &amp;lt;"), "x \\[t\\] &lt;")
        self.assertEqual(fix_code_spans("```\n&gt;\n```"), "```\n&gt;\n```")
        text = fix_code_spans("- " + md("Players/<LocalPlayer> | a>b [x]"))
        self.assertNotRegex(text, r"&(?:gt|lt|amp|#\d+);")

    def test_anti_cheat_noise_filters_and_counters(self):
        from types import SimpleNamespace as NS
        from potassium_ref_pkg.anticheat import build_anti_cheat_map, render_anti_cheat_markdown

        def node(i, logical, src, cls="LocalScript"):
            return NS(id=i, logical=logical, segments=tuple(logical.split("/")), missing=False, text="-- padding so the source passes the short-file guard\n" + src, cls=cls)

        export = NS(scripts=[
            node("core", "Players/<LocalPlayer>/PlayerScripts/PlayerModule/CameraModule/Zoom", "local x = 1\nif (a - b).Magnitude > 5 then end\n"),
            node("vec", "StarterGui/Hud/Drag", "local d = Vector2.new(1, 2)\nif (d - last).Magnitude > 5 then end\n"),
            node("move", "StarterPlayer/StarterPlayerScripts/Move", "if (hrp.Position - last).Magnitude > 50 then end\nif hum.MoveDirection.Magnitude > 0.1 then end\n"),
            node("trace", "StarterGui/Hud/Tb", "local t = debug.traceback()\nlocal u = getgc()\n"),
            node("loop", "StarterGui/Hud/Loop", "RunService.Heartbeat:Connect(function() end)\nlocal dt = os.clock() - last\nlocal cooldown = 1\n"),
            node("srv", "ServerScriptService/Guard", "local lastFire = {}\nplayer:Kick('x')\n", "Script"),
            node("mod", "ReplicatedStorage/Shared/Check", "if hum.WalkSpeed > 30 then end\n", "ModuleScript"),
        ])
        table = build_anti_cheat_map(export)
        kept = {(f["script"], f["category"]) for f in table["findings"]}
        self.assertEqual(kept, {("move", "movement-delta"), ("trace", "hook-trap"), ("srv", "rate-limit"), ("srv", "kick"), ("mod", "property-compare")})
        self.assertEqual(table["excluded"], {"generic-loop-timer": 3, "roblox-core-script": 1, "screen-space-magnitude": 2, "traceback-only-hook": 1})
        self.assertEqual(table["excludedTotal"], 7)
        self.assertEqual(table["summary"]["kick"], {"count": 1, "client": 0, "server": 1, "shared": 0})
        self.assertEqual(table["summary"]["property-compare"]["shared"], 1)
        self.assertEqual(table["serverValidators"], ["srv"])
        self.assertEqual(table["sharedValidators"], ["mod"])
        text = render_anti_cheat_markdown(table, lambda i: next(n.logical for n in export.scripts if n.id == i))
        self.assertIn("1 server script(s) (Script class under server roots) and 1 shared ModuleScript(s)", text)
        self.assertIn("`generic-loop-timer`: 3", text)
        self.assertIn("`roblox-core-script`: 1", text)
        self.assertIn("`screen-space-magnitude`: 2", text)
        self.assertIn("`traceback-only-hook`: 1", text)
        self.assertLessEqual(len(text.encode("utf-8")), ref.PAGE_BYTES)

    def test_ui_button_short_paths(self):
        from potassium_ref_pkg.render import _button_list
        text = _button_list([{"path": "StarterGui.Main.LootFrame.TopBar.Close", "text": "X"},
                             {"path": "StarterGui.Main.LootFrame.TopBar.Close", "text": "X"},
                             {"path": "StarterGui.Menu.Play", "text": ""}])
        from potassium_ref_pkg.model import fix_code_spans
        self.assertEqual(fix_code_spans(text), "`LootFrame.TopBar.Close [X]` x2, `StarterGui.Menu.Play`")

    def test_attributes_are_grouped_paged_and_never_lost(self):
        from potassium_ref_pkg.data_schemas import attribute_pages, attribute_sections, attribute_summary, group_attributes
        from potassium_ref_pkg.analyzer import _clean_inline
        from potassium_ref_pkg.model import md
        attrs = {f"NB_Key{i:03d}": i for i in range(400)}
        attrs.update({f"NBTraining_K{i}": True for i in range(30)})
        attrs.update({f"Zed{i}": "Mode" for i in range(40)})
        attrs["Lone_One"] = 1
        groups = dict(group_attributes(attrs))
        self.assertEqual(len(groups["NB_*"]), 400)
        self.assertEqual(len(groups["NBTraining_*"]), 30)
        self.assertIn("Lone_One", groups["(other)"])
        ctx = {"characterAttributes": attrs, "replicatedStorageAttributes": {"A": 1}}
        pages = attribute_pages(attribute_sections(ctx), md, _clean_inline)
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(p.encode("utf-8")) <= ref.PAGE_BYTES for p in pages))
        joined = "\n".join(pages)
        for key in attrs:
            self.assertIn(f"`{key}=", joined)
        line = attribute_summary("Character Attributes", attrs, md, _clean_inline, "worldtree/attrs-1.md")
        self.assertIn("`NB_*` 400", line)
        self.assertIn("worldtree/attrs-1.md", line)

    def test_world_tree_collapses_pools_and_debris(self):
        from potassium_ref_pkg.data_schemas import render_world_tree_markdown
        from potassium_ref_pkg.analyzer import _clean_inline
        from potassium_ref_pkg.model import md
        from potassium_ref_pkg.render import bounded_preview
        ctx = {"worldTree": [
            {"className": "Folder", "name": "Pool", "childCount": 1500, "children": [{"className": "Part", "name": "P", "groupCount": 60}]},
            {"className": "Folder", "name": "Debris", "childCount": 3, "children": [{"className": "Part", "name": "Junk"}]},
            {"className": "Folder", "name": "Small", "childCount": 2, "children": [{"className": "Part", "name": "Keep"}]}]}
        text = render_world_tree_markdown(ctx, md, _clean_inline, bounded_preview)
        self.assertIn("collapsed pool of 1500 x Part", text)
        self.assertIn("collapsed transient Debris container, 3 children", text)
        self.assertNotIn("Junk", text)
        self.assertIn("Keep", text)

    def test_path_map_rows_sorted_and_orphans_prefixed(self):
        self._players_fixture()
        self.fixture.graph()
        rows = (self.fixture.root / "_ref/PATH-MAP.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(rows[0], "roblox_path\treadable_path\tsrc_path\tclass\tlines")
        body = [r.split("\t") for r in rows[1:]]
        self.assertEqual(len(body), len([n for n in self.fixture.nodes if n.get("rojoFile")]))
        self.assertEqual([r[0] for r in body], sorted(r[0] for r in body))
        by_path = {r[0]: r for r in body}
        self.assertEqual(by_path["Main"][1], "readable/_Unparented/Main.luau")
        self.assertEqual(by_path["Players/<LocalPlayer>/PlayerGui/Hud"][3:], ["LocalScript", "2"])
        self.assertTrue(all(len(r) == 5 for r in body))
        self.assertNotIn(self.LOCAL, "\n".join(rows))
        sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg import mcp as mcp_mod
        holder = mcp_mod._IndexHolder(self.fixture.root)
        try:
            index_resources = {e["uri"] for e in mcp_mod._resource_listing(holder)}
        finally:
            holder.index._db.close()
        self.assertIn("ref:///PATH-MAP.tsv", index_resources)

    def test_data_schema_trimming_hides_display_fields_and_keeps_gameplay_tree(self):
        from potassium_ref_pkg.data_schemas import extract_table_schema, trim_balanced
        self.assertEqual(trim_balanced("{ Buy = 5, Sell = NumberRange.new(1, 2), Tags = { \"a\", \"b\" } }", 40),
                         "{ Buy = 5, Sell = NumberRange.new(1, 2), ... }")
        for value in ("NumberRange.new(1000000, 2000000000)", "Color3.fromRGB(101, 200, 50)", "{ A = { B = 1, C = 2 }, D = 3, E = 4 }", '"a, long string, with commas"'):
            for limit in (6, 12, 20, 30):
                out = trim_balanced(value, limit)
                self.assertEqual(out.count("{"), out.count("}"), out)
                self.assertEqual(out.count("("), out.count(")"), out)
                self.assertEqual(out.count('"') % 2, 0, out)
                self.assertNotRegex(out, r"NumberRange\.new\([^)]*$")
        text = (
            "return {\n\tSword = {\n\t\tIcon = \"rbxassetid://1\",\n\t\tSoundHit = \"x\",\n\t\tAnims = { Idle = \"a\" },\n"
            "\t\tTier = 3,\n\t\tPrice = {\n\t\t\tBuy = 5,\n\t\t\tSell = 2,\n\t\t},\n\t\tRequirements = {\n\t\t\tLevel = 4,\n\t\t\tReach = NumberRange.new(1, 2),\n\t\t},\n\t},\n}\n")
        schema = extract_table_schema(text)
        self.assertEqual(sorted(schema["unionSchema"]), ["Price", "Requirements", "Tier"])
        self.assertEqual(schema["hiddenDisplayFields"], ["Anims", "Icon", "SoundHit"])
        self.assertEqual(schema["unionSchema"]["Requirements"], {"Level": "number", "Reach": "NumberRange"})
        self.assertEqual(schema["samples"][0]["fields"]["Requirements"]["Reach"], "NumberRange.new(1, 2)")

    def test_readable_bodies_headers_and_mcp_text_are_scrubbed_and_still_lex(self):
        from potassium_ref_pkg import privacy as pv
        from potassium_ref_pkg.luau_parser import lex
        body = ("-- owner " + self.LOCAL + "\n--[[ Players." + self.OTHER + ".Backpack ]]\nlocal n = \"" + self.LOCAL
                + "\" -- inline " + self.OTHER + "\nlocal uid = \"987654321\"\nlocal t = 1234567\nreturn {}\n")
        self.fixture.add("bodyscript", "Body", "specials", body)
        self._players_fixture()
        path = self.fixture.root / "studio-import-manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["gameContext"]["characterAttributes"]["UserId"] = 987654321
        path.write_bytes(ref.json_bytes(manifest))
        ref.run(self.fixture.root)
        ref_dir = self.fixture.root / "_ref"
        files = [p.read_text(encoding="utf-8") for p in (ref_dir / "readable").rglob("*.lua*")]
        mine = [t for t in files if "local uid" in t]
        self.assertEqual(len(mine), 1)
        text = mine[0]
        for needle in (self.LOCAL, self.OTHER, "987654321"):
            self.assertNotIn(needle, "\n".join(files))
        self.assertIn("LocalPlayer", text)
        self.assertIn("local t = 1234567", text)
        lex(text.split("\n", 10)[-1])
        active = pv.PlayerNames()
        active.add(self.LOCAL, local=True)
        self.assertEqual(active.scrub("src/Players/" + self.LOCAL + "/PlayerGui/x.lua", ident=True), "src/Players/LocalPlayer/PlayerGui/x.lua")
        # a body that would stop lexing after the scrub keeps the original lex-ability
        broken = ("local s = 'a " + self.LOCAL + "'\nreturn " + self.LOCAL + "\n").encode()
        active.user_ids.add(5555)
        out_b = active.scrub_source(broken)
        self.assertIn(b"'a LocalPlayer'", out_b)
        self.assertIn(b"return " + self.LOCAL.encode(), out_b)  # a code identifier is an accepted residual

    def test_spy_log_accounts_and_user_ids_are_learned_before_renaming_paths(self):
        f = self.fixture
        f.nodes.extend([dict(id="plrs", name="Players", className="Players", parentId=None),
                        dict(id="px", name="Stranger", className="Folder", parentId="plrs")])
        f.add("plot", "Plot_987654321", "specials", "return {}\n")
        f.add("named", "Zed_TestUserC", "specials", "return {}\n")
        f.write()
        manifest_path = f.root / "studio-import-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["gameContext"] = {"playerAttributes": {"UserId": 987654321}}
        manifest_path.write_bytes(ref.json_bytes(manifest))
        spy = self.base / "spy.jsonl"
        spy.write_text(json.dumps({"path": "Players.TestUserC.PlayerGui.Hud.Event", "api": "FireServer", "args": []}) + "\n", encoding="utf-8")
        ref.run(f.root, spy_log=spy)
        ref_dir = f.root / "_ref"
        rows = [r.split("\t") for r in (ref_dir / "PATH-MAP.tsv").read_text(encoding="utf-8").splitlines()[1:]]
        blob = "\n".join(r[0] + " " + r[1] for r in rows)
        self.assertNotIn("987654321", blob)
        self.assertNotIn("TestUserC", blob)
        self.assertIn("Plot_<UserId>", blob)
        for r in rows:
            self.assertTrue((ref_dir / r[1]).is_file(), r[1])
        from potassium_ref_pkg import privacy as pv
        names = pv.PlayerNames()
        names.add("TestUserA", local=True)
        self.assertEqual(names.scrub("readable/Players/_LocalPlayer__Alt/PlayerGui/x.lua"), "readable/Players/_LocalPlayer__Alt/PlayerGui/x.lua")
        self.assertEqual(names.scrub("readable/Players/_UserId_/Backpack/x.lua"), "readable/Players/_UserId_/Backpack/x.lua")
        self.assertEqual(names.scrub("Players/Unknownname/Backpack"), "Players/<OtherPlayer>/Backpack")

    def test_name_matching_uses_casefold_index_map_and_display_name_punctuation(self):
        from potassium_ref_pkg import privacy as pv
        names = pv.PlayerNames()
        self.assertTrue(names.add("Stra\u00dfe Boss", display=True))
        self.assertTrue(names.add("O'Connor", display=True))
        self.assertTrue(names.add("Bob-99", display=True))
        self.assertTrue(names.add("\u0130stanbulFan", display=True))
        self.assertFalse(names.add("O'Connor"))  # usernames stay [A-Za-z0-9_]
        self.assertEqual(names.scrub("x STRASSE BOSS y").count("<OtherPlayer>"), 1)
        self.assertEqual(names.scrub("hi Stra\u00dfe Boss! caf\u00e9"), "hi <OtherPlayer>! caf\u00e9")
        self.assertEqual(names.scrub("by O'Connor and Bob-99."), "by <OtherPlayer> and <OtherPlayer>.")
        self.assertEqual(names.scrub("\u0130stanbulFan wins"), "<OtherPlayer> wins")
        self.assertEqual(names.scrub("caf\u00e9 Bob-99s"), "caf\u00e9 Bob-99s")

    def test_config_values_floats_and_graph_scrub_are_unconditional(self):
        from potassium_ref_pkg import privacy as pv
        names = pv.PlayerNames()
        names.user_ids.add(987654321)
        ctx = {"configValues": [{"className": "IntValue", "path": "ReplicatedStorage.RS.OwnerId", "value": 123456789},
                                {"className": "NumberValue", "path": "RS.Cooldown", "value": 123456789}],
               "playerAttributes": {"Score": 987654321.0, "Time": 1700000000}}
        pv.sanitize_game_context(ctx, names)
        self.assertEqual(ctx["configValues"][0]["value"], "<UserId>")
        self.assertEqual(ctx["configValues"][1]["value"], 123456789)
        self.assertEqual(ctx["playerAttributes"]["Score"], "<UserId>")
        self.assertEqual(ctx["playerAttributes"]["Time"], 1700000000)
        self.assertEqual(names.scrub_obj({"v": 987654321.0, "w": 5.5}), {"v": "<UserId>", "w": 5.5})
        # no learned names at all: graph.json and query.sqlite still share one scrubbed object
        self.fixture.write()
        self.fixture.nodes.append(dict(id="x", name="Players", className="Players", parentId=None))
        self.fixture.add("sx", "Sx", "specials", "local p = game.Players.QwertyZ.PlayerGui\nreturn {}\n")
        self.fixture.write()
        ref.run(self.fixture.root)
        ref_dir = self.fixture.root / "_ref"
        raw = (ref_dir / "graph.json").read_bytes()
        import sqlite3, hashlib
        con = sqlite3.connect(ref_dir / "query.sqlite")
        blob = "\n".join(" ".join(str(c) for c in row) for t, in con.execute("select name from sqlite_master where type='table'").fetchall() for row in con.execute(f'select * from "{t}"'))
        con.close()
        self.assertNotIn("QwertyZ", raw.decode("utf-8") + blob)

    def test_wave20_review2_source_text_scrub_numbers_snapshots_and_key_prefixes(self):
        from potassium_ref_pkg import privacy as pv
        from potassium_ref_pkg.luau_parser import lex
        # (#2) stray rule runs with nothing learned; digits in numeric literals and string escapes stay
        empty = pv.PlayerNames()
        got = empty.scrub_source_text("-- Players.QwertyZ.Backpack.X\nreturn 1\n")
        self.assertNotIn("QwertyZ", got)
        ids = pv.PlayerNames()
        ids.user_ids.update({123456, 1234})
        ids.add("TestUserA", local=True)
        code = "local a = 123456.5\nlocal b = 0x123456\nlocal c = 1e123456\nlocal d = '\\u{1234}'\nlocal e = 123456 -- TestUserA\nlocal f = 'id 123456'\n"
        out = ids.scrub_source_text(code)
        for kept in ("123456.5", "0x123456", "1e123456", "\\u{1234}"):
            self.assertIn(kept, out)
        self.assertIn("local e = 123456 -- LocalPlayer", out)
        self.assertIn("local f = 'id UserId'", out)
        lex(out)
        # names are matched before ids: a name followed by a known id is still replaced
        self.assertEqual(ids.scrub("TestUserA123456 won"), "<LocalPlayer><UserId> won")
        # code identifiers and numbers are never touched; comments and strings are
        res = ids.scrub_source_text("local TestUserA = 1 --[[ TestUserA ]]\nlocal s = 'hi TestUserA'\nreturn TestUserA -- TestUserA\n")
        self.assertEqual(res.count("TestUserA"), 2)
        self.assertEqual(res.count("LocalPlayer"), 3)
        # (#4) moduleSnapshots keys/values; ownerid and float ids are learned
        names = pv.PlayerNames()
        ctx = {"playerAttributes": {"OwnerId": 777000111.0},
               "moduleSnapshots": [{"path": "RS.Mod", "value": {"Emptied123456789": True, "DisplayName": "Q", "OwnerId": 5,
                                                                  "Inner": {"Score": 777000111, "Label": "Shop"}}}]}
        pv.sanitize_game_context(ctx, names)
        self.assertIn(777000111, names.user_ids)
        val = ctx["moduleSnapshots"][0]["value"]
        self.assertEqual(sorted(val), ["Inner", "<UserId>"] if "<UserId>" in val else sorted(val))
        self.assertNotIn("Emptied123456789", json.dumps(ctx))
        self.assertNotIn("DisplayName", val)
        self.assertNotIn("OwnerId", val)
        self.assertEqual(val["Inner"], {"Score": "<UserId>", "Label": "Shop"})
        # (#5) prefix keys: case-insensitive, optional separator
        for key in ("Owned_123456789", "player-123456789", "KILLED123456789", "Emptied123456789"):
            self.assertEqual(pv.redact_attr_key(key, pv.PlayerNames()).count("<UserId>"), 1, key)
        self.assertEqual(pv.redact_attr_key("Item_123456789", pv.PlayerNames()), "Item_123456789")

    def test_node_text_is_scrubbed_once_at_load_and_exports_header_is_clean(self):
        src = "-- by TestUserA\nlocal label = 'TestUserA wins'\nreturn { label = label }\n"
        self.fixture.add("exp", "Exp", "specials", src)
        self._players_fixture()
        export = ref.Export(self.fixture.root)
        node = export.nodes["exp"]
        self.assertNotIn("TestUserA", node.text)
        self.assertIn("LocalPlayer", node.text)
        ref.run(self.fixture.root)
        for p in (self.fixture.root / "_ref" / "readable").rglob("*.lua*"):
            self.assertNotIn("TestUserA", p.read_text(encoding="utf-8"), p.name)

    def test_wave20_review3_id_bounds_key_name_order_and_escapes(self):
        from potassium_ref_pkg import privacy as pv
        from potassium_ref_pkg.luau_parser import lex
        names = pv.PlayerNames()
        names.user_ids.add(123456789)
        names.add("TestUserA", local=True)
        # (#1) a letter or dot may touch a known id
        self.assertEqual(names.scrub("Plot123456789"), "Plot<UserId>")
        self.assertEqual(names.scrub("Workspace.Plots.123456789.Prompt"), "Workspace.Plots.<UserId>.Prompt")
        self.assertEqual(names.scrub("see 123456789."), "see <UserId>.")
        for kept in ("0x123456789", "0b123456789", "1.123456789", "123456789.5", "1e123456789", "x = 1234567890"):
            self.assertEqual(names.scrub(kept), kept, kept)
        self.assertEqual(pv.redact_attr_value("Vector3(123456789, 1, 2)", names), "Vector3(<UserId>, 1, 2)")
        self.assertEqual(pv.redact_attr_value("Plot123456789", names), "<string>")
        # (#2) names are scrubbed before digit runs in keys
        names2 = pv.PlayerNames()
        names2.user_ids.add(123456789)
        names2.add("Player99x", local=True)
        names2.add("TestUserB123456789")
        self.assertEqual(pv.redact_attr_key("TestUserB123456789", names2), "<OtherPlayer>")
        # (#3) escape letters are not part of a name; escapes are not ids; lex fallback never drops to comment-only
        code = 'local a = "Hi\\nTestUserA"\nlocal b = "\\123456789"\nlocal c = "x TestUserA"\n--[[ TestUserA ]]\nreturn 1 -- TestUserA\n'
        out = names.scrub_source_text(code)
        self.assertIn('"Hi\\nLocalPlayer"', out)
        self.assertIn('"\\123456789"', out)
        self.assertNotIn("TestUserA", out)
        lex(out)

    def test_scrub_backslash_boundary_for_ids_and_names(self):
        # Boundary rule: a backslash protects digits only in script source (`ident=True`) where it starts an escape;
        # in text (md/json/attrs) or after an escaped backslash it is punctuation, so the id/name is scrubbed.
        from potassium_ref_pkg import privacy as pv
        names = pv.PlayerNames()
        names.user_ids.add(123456789)
        names.add("TestUserA", local=True)
        names.add("Lucky", display=True)
        self.assertEqual(names.scrub("ID \\123456789"), "ID \\<UserId>")
        self.assertEqual(names.scrub("\\u{123456789}"), "\\u{<UserId>}")
        self.assertEqual(names.scrub("\\\\123456789", ident=True), "\\\\UserId")
        self.assertEqual(names.scrub("\\123456789", ident=True), "\\123456789")  # real escape in source
        self.assertEqual(names.scrub("\\u{123456789}", ident=True), "\\u{123456789}")
        self.assertEqual(names.scrub_source_text('local s = "ID \\\\123456789"\n'), 'local s = "ID \\\\UserId"\n')
        self.assertEqual(names.scrub_source_text('local s = "\\123456789"\n'), 'local s = "\\123456789"\n')
        for text, want in (("\\TestUserA", "\\<LocalPlayer>"), ("/TestUserA", "/<LocalPlayer>"), ("_TestUserA", "_<LocalPlayer>"),
                           ("TestUserA_2", "<LocalPlayer>_2"), ("\\Lucky", "\\<OtherPlayer>"), ("Luckyx", "Luckyx"), ("xlucky", "xlucky")):
            self.assertEqual(names.scrub(text), want, text)

    def test_scrub_review2_escape_context_lookback_and_short_ids(self):
        from potassium_ref_pkg import privacy as pv
        names = pv.PlayerNames()
        names.user_ids.update((123456789, 1234, 321))
        names.add("TestUserA", local=True)
        # (#2) a backslash protects digits only inside short-quoted strings; comments and long brackets treat it as plain text
        self.assertEqual(names.scrub_source_text("-- ID \\123456789\n"), "-- ID \\UserId\n")
        self.assertEqual(names.scrub_source_text("--[[ ID \\123456789 ]]\n"), "--[[ ID \\UserId ]]\n")
        self.assertEqual(names.scrub_source_text("local s = [[ID \\123456789]]\n"), "local s = [[ID \\UserId]]\n")
        self.assertEqual(names.scrub_source_text("local s = [==[ID \\123456789]==]\n"), "local s = [==[ID \\UserId]==]\n")
        self.assertEqual(names.scrub_source_text('local s = "ID \\123456789"\n'), 'local s = "ID \\123456789"\n')
        self.assertEqual(names.scrub_source_text("local s = 'ID \\123456789'\n"), "local s = 'ID \\123456789'\n")
        self.assertEqual(names.scrub_source_text("-- see \\TestUserA\n"), "-- see \\LocalPlayer\n")
        # (#3) the whole backslash run counts, not a 48-character window
        self.assertEqual(names.scrub("\\" * 47 + "u{1234}", ident=True), "\\" * 47 + "u{1234}")
        self.assertEqual(names.scrub("\\" * 46 + "u{1234}", ident=True), "\\" * 46 + "u{UserId}")
        # (#4) learned ids of 3 digits are masked like the exporter does (>= 100)
        self.assertEqual(names.scrub("rbxassetid://321"), "rbxassetid://<UserId>")
        self.assertEqual(names.scrub_obj({"url": "/users/321"}), {"url": "/users/<UserId>"})

    def _lexer_names(self):
        from potassium_ref_pkg import privacy as pv
        names = pv.PlayerNames()
        names.user_ids.update((123456789, 321, 123456789012345))
        names.add("TestUserA", local=True)
        return names

    def test_scrub_lexer_backslash_newline_continuation(self):
        names = self._lexer_names()
        for nl in ("\r\n", "\n", "\r"):
            self.assertEqual(names.scrub_source_text("return 'a\\" + nl + "TestUserA'\n"),
                             "return 'a\\" + nl + "LocalPlayer'\n", repr(nl))
            self.assertEqual(names.scrub_source_text('return "a\\' + nl + 'TestUserA"\n'),
                             'return "a\\' + nl + 'LocalPlayer"\n', repr(nl))

    def test_scrub_lexer_backtick_interpolation_is_code(self):
        names = self._lexer_names()
        self.assertEqual(names.scrub_source_text("local s = `{TestUserA}`\n"), "local s = `{TestUserA}`\n")
        self.assertEqual(names.scrub_source_text("local s = `hi TestUserA {TestUserA} TestUserA`\n"),
                         "local s = `hi LocalPlayer {TestUserA} LocalPlayer`\n")
        self.assertEqual(names.scrub_source_text("local s = `{[[\\321]]}`\n"), "local s = `{[[\\UserId]]}`\n")
        self.assertEqual(names.scrub_source_text("local s = `{f({a = 1}, 'TestUserA')} TestUserA`\n"),
                         "local s = `{f({a = 1}, 'LocalPlayer')} LocalPlayer`\n")

    def test_scrub_lexer_unterminated_literals_are_masked(self):
        names = self._lexer_names()
        self.assertEqual(names.scrub_source_text("return 'TestUserA"), "return 'LocalPlayer")
        self.assertEqual(names.scrub_source_text("return [==[TestUserA"), "return [==[LocalPlayer")
        self.assertEqual(names.scrub_source_text("return `TestUserA"), "return `LocalPlayer")
        self.assertEqual(names.scrub_source_text("--[[ TestUserA"), "--[[ LocalPlayer")

    def test_scrub_lexer_scan_is_linear(self):
        names = self._lexer_names()
        timings = {}
        for n in (10000, 20000, 40000):
            text = "[[" * n + "TestUserA"
            t0 = time.perf_counter()
            out = names.scrub_source_text(text)
            timings[n] = time.perf_counter() - t0
            self.assertTrue(out.endswith("LocalPlayer"))
        print("scrub_source_text timings (s):", {k: round(v, 4) for k, v in timings.items()})
        self.assertLess(timings[40000], 0.5)

    def test_scrub_lexer_hex_and_unicode_escapes_protect_digits(self):
        names = self._lexer_names()
        for src in ("return `\\x321`", "return '\\x321'", 'return "\\x321"', "return '\\u{321}'", "return `\\u{321}`",
                    "return `\\321`", "return `{1}\\x321`"):
            self.assertEqual(names.scrub_source_text(src), src, src)
        self.assertEqual(names.scrub_source_text("return `\\\\x321`"), "return `\\\\xUserId`")  # even run: not an escape
        self.assertEqual(names.scrub_source_text("return -- \\x321\n"), "return -- \\xUserId\n")  # comment: plain text

    def _escape_names(self):
        from potassium_ref_pkg import privacy
        names = privacy.PlayerNames()
        names.add("TestUserA", local=True)
        names.add("Cafe", local=True)
        names.user_ids.add(321)
        return names

    def test_scrub_lexer_escaped_literals_match_decoded_value(self):
        names = self._escape_names()
        cases = [
            (r'"Ca\x66e"', r'"LocalPlayer"'),  # review case 1: the name spelled with a hex escape
            (r'"\x33\x32\x31"', r'"UserId"'),  # review case 1: the id spelled with hex escapes
            (r'"\x41321"', r'"\x41UserId"'),  # review case 2: decodes to A321, the digits are a standalone run
            (r'"\xA321"', r'"\xA321"'),  # review case 3: byte 0xA3 then 21, no identity
            (r'"\\xA321"', r'"\\xAUserId"'),  # review case 4: decoded text is \xA321, same boundary rule as plain text
            (r'"\067afe \u{43}afe \u{1F600}Cafe"', r'"LocalPlayer LocalPlayer \u{1F600}LocalPlayer"'),
            (r'"\u{33}\u{32}\u{31}"', r'"UserId"'),
            ('"C\\z  \n  afe"', '"LocalPlayer"'),  # \z splits the name across lines
            ("`Cafe{x}\\x33\\x32\\x31{y}Ca\\x66e`", "`LocalPlayer{x}UserId{y}LocalPlayer`"),  # {expr} is code
            ("`{x}Ca\\x66e`", "`{x}LocalPlayer`"),
            (r"[[Cafe \x66 \123]]", r"[[LocalPlayer \x66 \123]]"),  # long brackets keep escapes as text
            (r'"\x41Cafe"', r'"\x41Cafe"'),  # a letter touches the name: not a match
            (r'"a\n\t\x41\065\u{263A}\\ \xA3\200\x4 \q 21 \1234"', None),  # no identity: byte-identical
        ]
        for source, expected in cases:
            self.assertEqual(names.scrub_source_text(source), source if expected is None else expected, source)

    def test_scrub_lexer_escaped_output_still_lexes(self):
        from potassium_ref_pkg.luau_parser import lex
        names = self._escape_names()
        for source in (r'return "Ca\x66e\x41321"', r'return "\x33\x32\x31\z  Cafe"', r"return `\x43afe{x}\67afe`"):
            lex(names.scrub_source_text(source))

    def test_scrub_lexer_escape_decoding_is_linear(self):
        import time
        names = self._escape_names()
        text = 'return "' + "\\x41" * (2 * 1024 * 1024 // 4) + ' Cafe"'
        t0 = time.perf_counter()
        out = names.scrub_source_text(text)
        elapsed = time.perf_counter() - t0
        print("scrub_source_text 2 MiB of \\x41 (s):", round(elapsed, 3))
        self.assertTrue(out.endswith(' LocalPlayer"'))
        self.assertLess(elapsed, 2.0)

    def test_scrub_lexer_backtick_lex_check_keeps_literal_valid(self):
        from potassium_ref_pkg.luau_parser import lex
        names = self._lexer_names()
        names.add("AbCd", display=True)
        out = names.scrub_source_text("return `\\xAbCd {AbCd} AbCd`")
        lex(out)
        self.assertEqual(out, "return `\\xAbCd {AbCd} OtherPlayer`")

    def test_scrub_lexer_z_escape_skips_whitespace(self):
        names = self._lexer_names()
        for ws in ("\n", "\r\n", "\r", " \n  \t", "\n\n"):
            self.assertEqual(names.scrub_source_text("return 'x\\z" + ws + "TestUserA'"), "return 'x\\z" + ws + "LocalPlayer'", repr(ws))

    def test_scrub_lexer_comment_and_string_end_at_cr_or_lf(self):
        names = self._lexer_names()
        self.assertEqual(names.scrub_source_text("-- TestUserA\rlocal TestUserA=1"), "-- LocalPlayer\rlocal TestUserA=1")
        self.assertEqual(names.scrub_source_text("-- TestUserA\r\nlocal TestUserA=1"), "-- LocalPlayer\r\nlocal TestUserA=1")
        self.assertEqual(names.scrub_source_text("local s = 'TestUserA\rlocal TestUserA=1"), "local s = 'LocalPlayer\rlocal TestUserA=1")

    def test_scrub_lexer_interpolation_depth_is_unbounded(self):
        names = self._lexer_names()
        for depth in (13, 50, 3000):
            src = "return " + "`{" * depth + "TestUserA" + "}`" * depth
            self.assertEqual(names.scrub_source_text(src), src, depth)
            src = "return " + "`TestUserA{" * depth + "TestUserA" + "}`" * depth
            self.assertEqual(names.scrub_source_text(src), src.replace("`TestUserA{", "`LocalPlayer{").replace("TestUserA}", "TestUserA}"), depth)

    def test_scrub_lexer_user_id_upper_bound_is_15_digits(self):
        names = self._lexer_names()
        self.assertEqual(names.scrub("id 123456789012345 x"), "id <UserId> x")
        self.assertEqual(names.scrub("id 1234567890123456 x"), "id 1234567890123456 x")

    def test_wave20_review4_escape_cluster_fold_and_fraction_guards(self):
        from potassium_ref_pkg import privacy as pv
        from potassium_ref_pkg.luau_parser import lex
        names = pv.PlayerNames()
        names.user_ids.add(123456789)
        names.add("TestUserA", local=True)
        names.add("New", display=True)
        names.add("Ren\u00e9", display=True)
        # (#1) an unescaped backslash before a source match starts an escape: leave it
        self.assertEqual(names.scrub_source_text('local s = "\\new"\nreturn 1\n'), 'local s = "\\new"\nreturn 1\n')
        self.assertIn("LocalPlayer", names.scrub_source_text('local s = "\\\\TestUserA"\n'))
        # backtick strings are scrubbed; code identifiers are not
        out = names.scrub_source_text("local TestUserA = `hi TestUserA`\nreturn TestUserA -- TestUserA\n")
        self.assertEqual(out, "local TestUserA = `hi LocalPlayer`\nreturn TestUserA -- LocalPlayer\n")
        # (#2/#3) clusters and no identity shortcut: NFD input matches the composed name; spans stay exact
        self.assertEqual(names.scrub("by Rene\u0301 ok"), "by <OtherPlayer> ok")
        self.assertEqual(names.scrub("by Ren\u00e9!"), "by <OtherPlayer>!")
        self.assertEqual(names.scrub("caf\u00e9 TestUserA"), "caf\u00e9 <LocalPlayer>")
        # (#4) fraction guards only fire for real numeric fractions
        self.assertEqual(names.scrub("Workspace.Plot1.123456789.Prompt"), "Workspace.Plot1.<UserId>.Prompt")
        self.assertEqual(names.scrub("Plots.123456789.1"), "Plots.<UserId>.1")
        self.assertEqual(names.scrub("1.123456789"), "1.123456789")
        self.assertEqual(names.scrub("123456789.5"), "123456789.5")

    def test_wave20_review5_display_name_stoplist_and_workspace_character(self):
        from potassium_ref_pkg import privacy as pv
        names = pv.PlayerNames()
        for word in ("Main", "new", "ADMIN", "Ab", "Humanoid", "local"):
            self.assertFalse(names.add(word, display=True), word)
        self.assertTrue(names.add("Main", local=False))  # usernames are never skipped
        self.assertTrue(names.add("Fancy Hero", display=True))
        entries = [dict(id="ws", name="Workspace", className="Workspace", parentId=None),
                   dict(id="c1", name="PlayerOne", className="Model", parentId="ws"),
                   dict(id="a1", name="Animate", className="LocalScript", parentId="c1"),
                   dict(id="c2", name="Dummy_NPC", className="Model", parentId="ws"),
                   dict(id="a2", name="Animate", className="LocalScript", parentId="c2"),
                   dict(id="c3", name="Shopkeeper", className="Model", parentId="ws"),
                   dict(id="h3", name="Humanoid", className="Humanoid", parentId="c3")]
        found, rename = pv.discover_player_names(entries)
        self.assertIn("PlayerOne", found.names)
        self.assertNotIn("Dummy_NPC", found.names)
        self.assertNotIn("Shopkeeper", found.names)
        self.assertEqual(rename, {"c1"})

    def test_wave20_common_word_usernames_do_not_break_bookkeeping_or_schema(self):
        f = self.fixture
        f.nodes.extend([dict(id="plrs", name="Players", className="Players", parentId=None)])
        for ident, name in (("pn", "New"), ("po", "old"), ("pt", "type")):
            f.nodes.append(dict(id=ident, name=name, className="Player", parentId="plrs"))
        f.nodes.append(dict(id="pn_gui", name="PlayerGui", className="PlayerGui", parentId="pn"))
        f.add("hudn", "Hud", "pn_gui", "return 1\n", "LocalScript")
        f.write()
        ref.run(f.root)  # must not fail with "Invalid recovery entry names"
        ref_dir = f.root / "_ref"
        ref.run(f.root)  # a second build recovers/publishes over the first
        graph = json.loads((ref_dir / "graph.json").read_text(encoding="utf-8"))
        self.assertIn("scripts", graph)
        journal_like = json.loads('{"old": [], "new": ["a"]}')
        from potassium_ref_pkg import privacy as pv
        self.assertEqual(sorted(pv.PlayerNames().scrub_obj(journal_like)), ["new", "old"])
        import re as _re
        for md_path in ref_dir.rglob("*.md"):
            if "readable" in md_path.relative_to(ref_dir).parts:
                continue
            self.assertIsNone(_re.search(r"(?<![\w])(?:New|old|type)(?![\w])", " ".join(
                _re.findall(r"Players[/.](\S+)", md_path.read_text(encoding="utf-8")))), md_path.name)

    def test_display_stoplist_matches_the_exporter(self):
        from potassium_ref_pkg import privacy as pv
        dev = Path(__file__).resolve().parents[1]
        # the exporter and Live Mode (both copies) must skip the same DisplayNames, or live paths stop matching the graph
        for luau_path in (dev / "Potassium Decompiler.luau", dev / "scripts" / "Potassium Live.luau",
                          dev.parent / "Roblox scripts" / "Potassium Live.luau"):
            luau = luau_path.read_text(encoding="utf-8")
            start = luau.index("local displayNameSkip = {}")
            block = luau[start:luau.index("]]):gmatch", start)]
            words = set(block.split("[[", 1)[1].split())
            self.assertEqual(words, set(pv.DISPLAY_STOPLIST), (luau_path.name, sorted(words ^ set(pv.DISPLAY_STOPLIST))))


class ItemMatrixTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="potassium-im-"))
        self.fixture = Fixture(self.base / "export")

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_item_matrix_discovers_by_schema_rejects_lookalikes_and_serves_mcp(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from potassium_ref_query_pkg.index import GameRefIndex
        from potassium_ref_query_pkg import mcp as mcp_mod

        # 1. Neutral folder & child leaf names (`Catalog/<Item>/Spec`): discovered purely by shared schema.
        self.fixture.nodes.append(dict(id="cat_dir", name="Catalog", className="Folder", parentId="specials"))
        for idx, (iname, dmg, rate, rar) in enumerate((("Katana", 45, 0.4, "Epic"), ("Spear", 38, 0.55, "Rare"), ("Hammer", 70, 0.9, "Legendary"))):
            fid = f"item_f_{idx}"
            self.fixture.nodes.append(dict(id=fid, name=iname, className="Folder", parentId="cat_dir"))
            self.fixture.add(
                f"spec_{idx}", "Spec", fid,
                f'return {{\n\tDamage = {dmg},\n\tCooldown = {rate},\n\tRarity = "{rar}",\n\tIcon = "rbxassetid://123",\n}}\n',
                "ModuleScript",
            )

        # 2. Direct sibling modules (`Registry/<Entry>`) using `local cfg = {}` + field assignments.
        self.fixture.nodes.append(dict(id="reg_dir", name="Registry", className="Folder", parentId="specials"))
        for idx, (ename, cost, tier) in enumerate((("Potion", 50, 1), ("Elixir", 180, 2), ("Tonic", 95, 1))):
            self.fixture.add(
                f"reg_{idx}", ename, "reg_dir",
                f'local cfg = {{\n\tPrice = {cost},\n}}\ncfg.Tier = {tier}\ncfg.StackLimit = 10\nreturn cfg\n',
                "ModuleScript",
            )

        # 3. Adversarial negative #1: folder named `Weapons` with code/OOP ModuleScripts -> must NOT become a matrix.
        self.fixture.nodes.append(dict(id="fake_weap", name="Weapons", className="Folder", parentId="specials"))
        for idx, wname in enumerate(("Sword", "Bow", "Axe")):
            self.fixture.add(
                f"fake_w_{idx}", wname, "fake_weap",
                'local W = { Damage = 10, Cooldown = 1 }\nfunction W.Swing(self)\n\treturn self.Damage\nend\nreturn W\n',
                "ModuleScript",
            )

        # 4. Adversarial negative #2: folder named `Items` with 3 pure-data tables that share NO schema -> rejected.
        self.fixture.nodes.append(dict(id="disjoint_dir", name="Items", className="Folder", parentId="specials"))
        for idx, (dname, body) in enumerate((
            ("One", "return { Alpha = 1, Beta = 2 }\n"),
            ("Two", "return { Gamma = 3, Delta = 4 }\n"),
            ("Three", "return { Epsilon = 5, Zeta = 6 }\n"),
        )):
            self.fixture.add(f"dis_{idx}", dname, "disjoint_dir", body, "ModuleScript")

        graph = self.fixture.write().graph()
        matrix = graph["itemMatrix"]
        roots = {(g["root"], g["layout"]): g for g in matrix["groups"]}
        self.assertEqual(set(roots), {
            ("ReplicatedStorage/Movement/Specials/Catalog", "*/Spec"),
            ("ReplicatedStorage/Movement/Specials/Registry", "*"),
        })
        cat_grp = roots[("ReplicatedStorage/Movement/Specials/Catalog", "*/Spec")]
        self.assertEqual(cat_grp["itemCount"], 3)
        self.assertEqual(set(cat_grp["columns"]), {"Cooldown", "Damage", "Rarity"})
        self.assertNotIn("Icon", cat_grp["columns"])

        page = (self.fixture.root / "_ref/WEAPON-ITEM-MATRIX.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(page.encode("utf-8")), ref.PAGE_BYTES)
        self.assertIn("Katana", page)
        self.assertNotIn("Fake", page)
        self.assertNotIn("Weapons", page)

        idx = GameRefIndex(self.fixture.root, fast=True)
        try:
            res_all = mcp_mod._dispatch_tool(idx, "lookup", {"section": "items"})
            self.assertFalse(idx._full_loaded, "items lookup must stay on query.sqlite")
            self.assertEqual(res_all["groupCount"], 2)
            self.assertEqual(res_all["total"], 6)
            res_one = mcp_mod._dispatch_tool(idx, "lookup", {"section": "items", "query": "katana", "limit": 1})
            self.assertEqual(res_one["items"][0]["name"], "Katana")
            self.assertEqual(res_one["items"][0]["values"]["Damage"], "45")
            brief = mcp_mod._dispatch_tool(idx, "get_feature_brief", {"query": "Katana"})
            self.assertTrue(brief["matched"])
            self.assertEqual(brief["items"][0]["name"], "Katana")
        finally:
            if idx._db is not None:
                idx._db.close()

    def test_item_matrix_overflow_pagination_stays_within_page_budget(self):
        self.fixture.nodes.append(dict(id="big_dir", name="Armory", className="Folder", parentId="specials"))
        for i in range(140):
            self.fixture.add(
                f"arm_{i:03d}", f"GearItem_{i:03d}_WithLongDescriptiveName", "big_dir",
                f'return {{\n\tDamage = {10 + i},\n\tRange = {20 + i},\n\tWeight = {5 + (i % 9)},\n\tTier = "Rank_{i % 5}",\n}}\n',
                "ModuleScript",
            )
        self.fixture.write().graph()
        ref_dir = self.fixture.root / "_ref"
        main_page = ref_dir / "WEAPON-ITEM-MATRIX.md"
        self.assertLessEqual(main_page.stat().st_size, ref.PAGE_BYTES)
        overflow = list((ref_dir / "itemmatrix").glob("page-*.md"))
        self.assertGreaterEqual(len(overflow), 1)
        for p in overflow:
            self.assertLessEqual(p.stat().st_size, ref.PAGE_BYTES)


def main():
    global QA
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--benchmark", type=int, default=2000)
    args = parser.parse_args()
    QA = args.report.parent.resolve()
    QA.mkdir(parents=True, exist_ok=True)
    suite = unittest.TestSuite([unittest.defaultTestLoader.loadTestsFromTestCase(ReferenceTests), unittest.defaultTestLoader.loadTestsFromTestCase(RenderFixTests), unittest.defaultTestLoader.loadTestsFromTestCase(RemoteSignatureTests), unittest.defaultTestLoader.loadTestsFromTestCase(Wave20PrivacyTests), unittest.defaultTestLoader.loadTestsFromTestCase(ItemMatrixTests)])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    report = {"toolSha256": hashlib.sha256((ROOT / "scripts/potassium_ref.py").read_bytes()).hexdigest(),
              "pythonVersion": sys.version.split()[0], "testsRun": result.testsRun, "failures": len(result.failures), "errors": len(result.errors), "success": result.wasSuccessful()}
    if result.wasSuccessful() and args.benchmark:
        report["benchmark"] = benchmark(QA / (args.report.stem + "-benchmark-export"), args.benchmark)
    args.report.write_bytes(ref.json_bytes(report))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
