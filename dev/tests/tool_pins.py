"""Tests for dev/scripts/tool_pins.py: what counts as better, and what may reach the pull request."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import tool_pins as tp  # noqa: E402

OLD, NEW = "a" * 40, "b" * 40
TEXT = f"# pins\ntovek o/tovek {OLD}\nfission o/fission {OLD}\n"


def scores(bench, roblox, behaves=104):
    tools = {"sunberry": 1, "tovek": 2, "fission": 3}
    return {"bench": {**tools, "ensemble": bench, "total": 740, "behaves": behaves},
            "roblox": {**tools, "ensemble": roblox, "total": 1076, "behaves": 0}}  # fmt: skip


def step(tool, kept, s):
    return {"tool": tool, "kept": kept, "scores": s}


class ToolPins(unittest.TestCase):
    def test_better_needs_more_than_noise(self):
        base = scores(700, 1050)
        self.assertTrue(tp.better(base, scores(703, 1050)))
        self.assertTrue(tp.better(base, scores(699, 1060)))
        self.assertFalse(tp.better(base, scores(701, 1051)))
        self.assertFalse(tp.better(base, scores(690, 1070)))
        self.assertFalse(tp.better(base, scores(710, 1060, behaves=103)))

    def test_only_kept_tools_change(self):
        steps = [step("", 1, scores(700, 1050)), step("tovek", 1, scores(710, 1050)), step("fission", 0, scores(710, 1050))]
        text, title, body = tp.propose(TEXT, {"tovek": NEW, "fission": NEW}, steps, "https://run")
        self.assertEqual(tp.read_pins(text), {"tovek": ("o/tovek", NEW), "fission": ("o/fission", OLD)})
        self.assertIn("tovek bbbbbbbb", title)
        self.assertNotIn("fission", title)
        self.assertIn("710/740", body)

    def test_nothing_kept_changes_nothing(self):
        steps = [step("", 1, scores(700, 1050)), step("tovek", 0, scores(700, 1050))]
        self.assertEqual(tp.propose(TEXT, {"tovek": NEW}, steps, ""), ("", "", ""))

    def test_measured_text_never_reaches_the_pull_request(self):
        bad = scores(700, 1050)
        bad["bench"]["tovek"] = "[link](https://example.com)"
        with self.assertRaises(ValueError):
            tp.propose(TEXT, {"tovek": NEW}, [step("tovek", 1, bad)], "")
        with self.assertRaises(SystemExit):
            tp.propose(TEXT, {"tovek": NEW}, [step("other", 1, scores(1, 1))], "")

    def test_pins_file_is_valid(self):
        pins = tp.read_pins(tp.PINS.read_text("utf-8"))
        self.assertEqual(set(pins), {"fission", "tovek", "sunberry"})
        for _, sha in pins.values():
            self.assertRegex(sha, tp.SHA)


if __name__ == "__main__":
    unittest.main()
