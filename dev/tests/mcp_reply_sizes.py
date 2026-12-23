"""Measure MCP reply sizes per tool/mode on a synthetic mid-size game and check relevance-ranked trimming.

Builds a deterministic export (60 features: client input + remote send, server handler, data module, UI button,
attributes, tags, loops), runs the analyzer, then calls each tool through the same path the MCP server uses
(`_dispatch_tool` + `_fit_budget`). Sizes are compact-JSON bytes; tokens are a rough bytes/4 estimate.

    python -I -B tests/mcp_reply_sizes.py --report <file.json>        # measure + checks
    python -I -B tests/mcp_reply_sizes.py --report <file.json> --test # checks only (CI)
"""
import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
from reference_analysis import Fixture  # noqa: E402
from potassium_ref_query_pkg import index as index_mod, mcp as mcp_mod  # noqa: E402

WORDS = ("Dash Shop Inventory Combat Quest Trade Pet Mount Fishing Mining Crafting Bank Daily Spin Rebirth Guild "
         "Party Emote Ability Sprint Block Parry Heal Shield Teleport Vehicle Garden Cooking Racing Arena "
         "Boss Raid Loot Chest Badge Title Skin Trail Aura Music Chat Report Settings Tutorial Codes Gift "
         "Lottery Auction Mail Friends Leaderboard Season Pass Event Weather Night Tower Dungeon Portal").split()
KEYS = "Q E R F G Z X C V T Y U H J K L B N M One Two Three Four Five".split()


def build_game(root: Path, features: int = 60) -> Path:
    fx = Fixture(root)
    fx.nodes += [
        dict(id="sgui", name="StarterGui", className="StarterGui", parentId=None),
        dict(id="sss", name="ServerScriptService", className="ServerScriptService", parentId=None),
        dict(id="sps", name="StarterPlayerScripts", className="Folder", parentId=None),
        dict(id="data", name="Data", className="Folder", parentId="root"),
    ]
    fx.nodes += [dict(id=f"ui{n}", name=f"UIEvent{n}", className="RemoteEvent", parentId="remotes") for n in range(10)]
    for i, w in enumerate(WORDS[:features]):
        key = KEYS[i % len(KEYS)]
        fx.nodes.append(dict(id=f"re{i}", name=f"{w}Event", className="RemoteEvent", parentId="remotes"))
        fx.add(f"data{i}", f"{w}Data", "data",
               "return {\n" + "".join(f'\t{w}Tier{t} = {{ Damage = {10 + t}, Cooldown = {t / 2}, Cost = {t * 25} }},\n' for t in range(12)) + "}\n")
        fx.add(f"client{i}", f"{w}Client", "sps", (
            'local RS = game:GetService("ReplicatedStorage")\nlocal UIS = game:GetService("UserInputService")\n'
            'local RunService = game:GetService("RunService")\nlocal CS = game:GetService("CollectionService")\n'
            f'local Remote = RS.Remotes.{w}Event\nlocal Data = require(RS.Data.{w}Data)\n'
            'local player = game:GetService("Players").LocalPlayer\n'
            f'UIS.InputBegan:Connect(function(input, gp)\n\tif gp then return end\n\tif input.KeyCode == Enum.KeyCode.{key} then\n'
            f'\t\tif player:GetAttribute("{w}Cooldown") then return end\n'
            f'\t\tRemote:FireServer("{w}Start", {{ Power = Data.{w}Tier1.Damage, Target = workspace.Target }})\n\tend\nend)\n'
            f'RunService.Heartbeat:Connect(function()\n\tfor _, v in CS:GetTagged("{w}Target") do\n\t\tv:SetAttribute("{w}Seen", true)\n\tend\nend)\n'
            f'Remote.OnClientEvent:Connect(function(state, value)\n\tplayer:SetAttribute("{w}State", state)\nend)\n'
            # Busy shared UI remotes whose commands mention the shop: a "Shop" query matches them as well.
            f'RS.Remotes.UIEvent{i % 10}:FireServer("OpenShopFor{w}")\nRS.Remotes.UIEvent{i % 10}:FireServer("CloseShopFor{w}")\n'), "LocalScript")
        fx.add(f"server{i}", f"{w}Server", "sss", (
            'local RS = game:GetService("ReplicatedStorage")\nlocal CS = game:GetService("CollectionService")\n'
            f'local Remote = RS.Remotes.{w}Event\nlocal Data = require(RS.Data.{w}Data)\n'
            f'Remote.OnServerEvent:Connect(function(player, command, payload)\n'
            f'\tif command ~= "{w}Start" then player:Kick("bad {w} command") return end\n'
            f'\tif type(payload) ~= "table" or type(payload.Power) ~= "number" then return end\n'
            f'\tplayer:SetAttribute("{w}Cooldown", true)\n\tCS:AddTag(player.Character, "{w}Target")\n'
            f'\tRemote:FireClient(player, "{w}Done", payload.Power * Data.{w}Tier2.Damage)\n'
            f'\ttask.delay(Data.{w}Tier1.Cooldown, function() player:SetAttribute("{w}Cooldown", nil) end)\nend)\n'), "Script")
        fx.nodes.append(dict(id=f"gui{i}", name=f"{w}Gui", className="ScreenGui", parentId="sgui"))
        fx.nodes.append(dict(id=f"btn{i}", name=f"{w}Button", className="TextButton", parentId=f"gui{i}"))
        fx.add(f"guiscript{i}", f"{w}GuiScript", f"gui{i}", (
            'local RS = game:GetService("ReplicatedStorage")\n'
            f'local button = script.Parent.{w}Button\n'
            f'button.MouseButton1Click:Connect(function()\n\tRS.Remotes.{w}Event:FireServer("{w}Click", {{ Slot = 1 }})\nend)\n'), "LocalScript")
    # A real game puts many helpers under a feature's folder: a query for the feature then matches their paths
    # too, and the items it names (ShopCooldown, ShopState ...) compete with path-only matches (Basket00Open, sorted
    # first) for the budget.
    fx.nodes.append(dict(id="shopui", name="ShopWidgets", className="Folder", parentId="sps"))
    for n in range(40):
        fx.add(f"shopw{n}", f"Widget{n:02d}", "shopui", (
            'local RunService = game:GetService("RunService")\nlocal UIS = game:GetService("UserInputService")\n'
            'local player = game:GetService("Players").LocalPlayer\n'
            f'RunService.RenderStepped:Connect(function()\n\tplayer:SetAttribute("Basket{n:02d}Open", true)\nend)\n'
            f'UIS.InputBegan:Connect(function(input)\n\tif input.KeyCode == Enum.KeyCode.{KEYS[n % len(KEYS)]} then\n'
            f'\t\tplayer:SetAttribute("Basket{n:02d}Hover", player:GetAttribute("Basket{n:02d}Open"))\n\tend\nend)\n'), "LocalScript")
    fx.write().graph()
    return root


# (tool, args) pairs: the calls an agent typically makes. Queries are one feature name and an empty listing.
CALLS = [
    ("get_game_brain", {}),
    ("get_feature_brief", {"query": "Dash"}),
    ("get_protocol", {"kind": "remote", "limit": 100}),
    ("get_protocol", {"kind": "remote", "query": "Shop"}),
    ("get_protocol", {"kind": "remote", "query": "Event", "limit": 100, "budget_bytes": 4000}),
    ("get_protocol", {"kind": "remote", "query": "Shop", "limit": 100, "budget_bytes": 4000}),
    ("get_protocol", {"kind": "remote", "untyped": True, "limit": 100}),
    ("get_protocol", {"kind": "packet"}),
    ("lookup", {"section": "mechanics", "limit": 100}),
    ("lookup", {"section": "mechanics", "query": "Dash", "limit": 100}),
    ("lookup", {"section": "flows", "limit": 100}),
    ("lookup", {"section": "state_bus", "limit": 80}),
    ("lookup", {"section": "state_bus", "query": "Dash", "limit": 80}),
    ("lookup", {"section": "state_bus", "query": "Shop", "limit": 80}),
    ("lookup", {"section": "state_bus", "query": "Shop", "limit": 80, "budget_bytes": 4000}),
    ("lookup", {"section": "mechanics", "query": "Shop", "limit": 100, "budget_bytes": 2000}),
    ("lookup", {"section": "ui", "limit": 80}),
    ("lookup", {"section": "surface", "limit": 80}),
    ("lookup", {"section": "surface", "query": "Dash", "limit": 80}),
    ("lookup", {"section": "surface", "query": "Shop", "limit": 80}),
    ("lookup", {"section": "surface", "query": "Shop", "limit": 80, "budget_bytes": 4000}),
    ("lookup", {"section": "classes", "limit": 80}),
    ("lookup", {"section": "health", "limit": 100}),
    ("lookup", {"section": "areas", "limit": 100}),
    ("lookup", {"section": "features", "limit": 100}),
    ("trace", {"mode": "dependencies", "query": "DashClient"}),
    ("trace", {"mode": "callers", "query": "DashEvent"}),
    ("trace", {"mode": "impact", "query": "DashData"}),
    ("trace", {"mode": "subgraph", "query": "DashClient", "max_nodes": 60}),
    ("search", {"mode": "symbol", "query": "Remote", "limit": 100}),
    ("search", {"mode": "text", "query": "FireServer", "limit": 100}),
    ("get_script", {"query": "DashServer"}),
    ("get_script", {"query": "DashData", "view": "data", "limit": 100}),
    ("get_script", {"query": "DashClient", "view": "lines", "start_line": 1, "end_line": 400}),
    ("get_anti_cheat_map", {"limit": 120}),
]


def _bytes(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def call(idx, name: str, args: dict):
    """Same path as serve_mcp's tools/call for static tools."""
    raw = mcp_mod._dispatch_tool_raw(idx, name, args)
    data = mcp_mod._dispatch_tool(idx, name, args)
    cap = max(mcp_mod.MAX_RESPONSE_BYTES, index_mod.clamp_budget_bytes(args.get("budget_bytes")) if name in mcp_mod._BUDGETED_TOOLS else 0)
    data = mcp_mod._fit_budget(data, cap)
    return raw, data


def measure(workspace: Path) -> list:
    idx = index_mod.GameRefIndex(workspace, fast=True)
    rows = []
    try:
        for name, args in CALLS:
            try:
                raw, data = call(idx, name, args)
            except index_mod.QueryError as err:
                rows.append({"tool": name, "args": args, "error": str(err)})
                continue
            rb, sb = _bytes(raw), _bytes(data)
            row = {"tool": name, "args": args, "rawBytes": rb, "sentBytes": sb, "sentTokens": (sb + 3) // 4,
                   "trimmed": bool(isinstance(data, dict) and (data.get("truncated") or data.get("_budget")))}
            if args.get("query"):
                want = _name_hits(raw, args["query"])
                row["nameMatchesKept"] = f"{len(want & _name_hits(data, args['query']))}/{len(want)}"
            rows.append(row)
    finally:
        if idx._db:
            idx._db.close()
    return rows


def _label(item):
    if isinstance(item, dict):
        for k in ("name", "key", "logicalPath", "screenGui", "property"):
            if isinstance(item.get(k), str):
                return item[k]
    return item if isinstance(item, str) else None


def _name_hits(reply, query: str) -> set:
    """Labels of top-level list items whose own name contains the query (what the agent asked about)."""
    q = query.lower()
    if isinstance(reply, dict) and isinstance(reply.get("result"), dict):
        reply = reply["result"]
    hits = set()
    for key, value in (reply.items() if isinstance(reply, dict) else ()):
        if isinstance(value, list):
            hits |= {f"{key}:{lab}" for lab in map(_label, value) if isinstance(lab, str) and q in lab.lower()}
    return hits


def _names(node) -> set:
    """Every name-like string in a reply (used to check that the queried item survives)."""
    out, stack = set(), [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if isinstance(v, str) and k in index_mod._RELEVANCE_NAME_KEYS:
                    out.add(v)
                elif isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return out


class RelevanceTrimTests(unittest.TestCase):
    workspace: Path = None

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="mcp-sizes-")
        cls.workspace = build_game(Path(cls._tmp.name) / "game")
        cls.idx = index_mod.GameRefIndex(cls.workspace, fast=True)

    @classmethod
    def tearDownClass(cls):
        if cls.idx._db:
            cls.idx._db.close()
        cls._tmp.cleanup()

    def test_named_item_survives_tight_budget(self):
        # "Shop" also matches 10 busier UI remotes through their commands; those rank first and filled the old cut.
        data = mcp_mod._dispatch_tool(self.idx, "get_protocol", {"kind": "remote", "query": "Shop", "limit": 100, "budget_bytes": 4000})
        self.assertTrue(data["truncated"])
        self.assertIn("ReplicatedStorage/Remotes/ShopEvent", [r["logicalPath"] for r in data["remotes"]])
        self.assertLessEqual(_bytes(data), 4000)
        # Same at the default limit (10): the named remote is not pushed out by the busier ones.
        top = mcp_mod._dispatch_tool(self.idx, "get_protocol", {"kind": "remote", "query": "Shop"})
        self.assertEqual(top["remotes"][0]["logicalPath"], "ReplicatedStorage/Remotes/ShopEvent")
        # Attributes the query names come before the 80 that a ShopWidgets script only touches (limit and budget).
        bus = mcp_mod._dispatch_tool(self.idx, "lookup", {"section": "state_bus", "query": "Shop", "limit": 80})
        keys = [a["key"] for a in bus["attributes"]]
        self.assertTrue({"ShopCooldown", "ShopSeen", "ShopState"} <= set(keys), keys[:10])
        tight = mcp_mod._dispatch_tool(self.idx, "lookup", {"section": "state_bus", "query": "Shop", "limit": 80, "budget_bytes": 2000})
        self.assertTrue(tight["truncated"])
        self.assertTrue(any(a["key"].startswith("Shop") for a in tight["attributes"]))

    def test_trim_drops_least_relevant_first(self):
        data = {"query": "Dash", "items": [{"name": f"Other{i}", "info": "x" * 200} for i in range(40)]}
        data["items"].insert(37, {"name": "Dash", "info": "x" * 200})
        data["items"].insert(5, {"name": "DashCooldown", "info": "x" * 200})
        out = index_mod.fit_to_budget(data, 2000, query="Dash")
        names = [i["name"] for i in out["items"]]
        self.assertIn("Dash", names)          # exact match never dropped
        self.assertIn("DashCooldown", names)  # partial match outranks unrelated items
        self.assertLessEqual(_bytes(out), 2000 + 150)
        # Kept items keep their original order.
        self.assertEqual(names, [i["name"] for i in data["items"] if i["name"] in names])
        # The reply names what was cut so the agent can fetch it with query=<name>.
        self.assertIn("items", out["omittedNames"])
        self.assertTrue(set(out["omittedNames"]["items"]) <= {i["name"] for i in data["items"]} - set(names))
        self.assertIn("query", out["fetchHint"])

    def test_no_query_keeps_previous_order(self):
        data = {"query": "", "a": [{"name": f"A{i}", "v": "y" * 120} for i in range(30)], "b": list(range(5))}
        out = index_mod.fit_to_budget(data, 2000)
        self.assertEqual([i["name"] for i in out["a"]], [f"A{i}" for i in range(len(out["a"]))])
        self.assertEqual(out, index_mod.fit_to_budget(data, 2000))

    def test_omitted_name_fetches_the_item(self):
        full = mcp_mod._dispatch_tool_raw(self.idx, "lookup", {"section": "state_bus", "limit": 80})
        out = index_mod.fit_to_budget(full, 2000)
        cut = next(iter(out["omittedNames"].values()))[0]
        again = mcp_mod._dispatch_tool(self.idx, "lookup", {"section": "state_bus", "query": cut, "limit": 80, "budget_bytes": 2000})
        self.assertIn(cut, _names(again))

    def test_sent_replies_stay_within_caps(self):
        for row in measure(self.workspace):
            if "error" in row:
                continue
            cap = index_mod.clamp_budget_bytes(row["args"].get("budget_bytes")) if row["tool"] in mcp_mod._BUDGETED_TOOLS else mcp_mod.MAX_RESPONSE_BYTES
            self.assertLessEqual(row["sentBytes"], max(cap, mcp_mod.MAX_RESPONSE_BYTES) + 600, row)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path)
    parser.add_argument("--test", action="store_true", help="run checks only")
    args = parser.parse_args()
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(RelevanceTrimTests))
    if not args.test and args.report:
        with tempfile.TemporaryDirectory(prefix="mcp-sizes-") as tmp:
            rows = measure(build_game(Path(tmp) / "game"))
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({"rows": rows}, indent=1), encoding="utf-8")
        for r in sorted(rows, key=lambda r: -r.get("rawBytes", 0)):
            print(f"{r.get('rawBytes', 0):>8} {r.get('sentBytes', 0):>7} {r.get('sentTokens', 0):>6} {'T' if r.get('trimmed') else ' '} {r.get('nameMatchesKept', '-'):>6} {r['tool']} {json.dumps(r['args'])}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
