"""Unit tests for dev/scripts/type_precision.py (slot matching, Roblox class hierarchy, mock runtime)."""

import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import type_precision as tp  # noqa: E402


class TypePrecisionUnitTests(unittest.TestCase):
    def test_renamed_parameters_match_by_slot_index(self):
        polished = (
            'local part = Instance.new("Part")\n'
            "-- @inferred-params hit: BasePart\n"
            "part.Touched:Connect(function(hit)\n"
            "\treturn hit.Position\n"
            "end)\n"
            "-- @inferred-locals Players: Players\n"
            "-- @inferred-params remote: RemoteEvent, amount: number\n"
            "local function send(remote, untyped, amount)\n"
            "\tremote:FireServer(untyped, amount + 1)\n"
            "end\n"
        )
        notes = tp.annotations(polished)
        self.assertEqual(notes[2], [(1, "hit", "BasePart")])
        self.assertEqual(notes[5], [(1, "remote", "RemoteEvent"), (3, "amount", "number")])

    def test_roblox_class_hierarchy_and_optional_types(self):
        self.assertTrue(tp.is_subclass("Part", "Part"))
        self.assertTrue(tp.is_subclass("Part", "BasePart"))
        self.assertTrue(tp.is_subclass("Part", "Instance"))
        self.assertFalse(tp.is_subclass("Part", "Player"))
        self.assertFalse(tp.is_subclass("Folder", "RemoteEvent"))

        self.assertEqual(tp.verdict("BasePart", {"Instance:Part"}), "right")
        self.assertEqual(tp.verdict("Player?", {"nil", "Instance:Player"}), "right")
        self.assertEqual(tp.verdict("Player", {"Instance:Part"}), "wrong")
        self.assertEqual(tp.verdict("RemoteEvent", {"Instance:RemoteEvent"}), "right")
        self.assertEqual(tp.verdict("RemoteEvent", {"Instance:RemoteFunction"}), "wrong")
        self.assertEqual(tp.verdict("Instance & { Name, Value }", {"Instance:Folder"}), "right")
        self.assertEqual(tp.verdict("Instance & { Name, Value }", {"table"}), "wrong")
        self.assertEqual(tp.verdict("Enum.HumanoidStateType", {"EnumItem:HumanoidStateType"}), "right")
        self.assertEqual(tp.verdict("Enum.HumanoidStateType", {"EnumItem:KeyCode"}), "wrong")
        self.assertEqual(tp.verdict("Vector3", {"Vector3"}), "right")
        self.assertEqual(tp.verdict("Vector3", {"CFrame"}), "wrong")
        self.assertEqual(tp.verdict("number?", {"nil", "number"}), "right")

    def test_instrument_prepends_roblox_mock_when_requested(self):
        src = 'local p = Instance.new("Part")\np.Touched:Connect(function(p1) return p1 end)\n'
        res = tp.instrument(src, roblox_mock=True)
        self.assertIsNotNone(res)
        code, by_line = res
        self.assertIn("Instance.new", code)
        self.assertIn("__tp_of", code)
        self.assertEqual(by_line, {2: ["p1"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
