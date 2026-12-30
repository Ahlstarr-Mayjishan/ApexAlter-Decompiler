"""Checks that the Python packages embedded in the release exe match the files on disk.

Parses dev/src/bin/tui/reference.rs for every "<pkg>/<file>.py" name string and its
include_bytes! path, then asserts:
1. every *.py in dev/scripts/potassium_ref_pkg and potassium_ref_query_pkg is listed;
2. each listed name's include_bytes! path points to the same file, and it exists.

Run: python -I -B dev/tests/embed_list.py
"""
import re
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parents[1]
REFERENCE_RS = DEV / "src" / "bin" / "tui" / "reference.rs"
PACKAGES = {"potassium_ref_pkg": "ANALYZER_PKG_FILES", "potassium_ref_query_pkg": "QUERY_PKG_FILES"}
# Single-source modules in dev/scripts/ embedded into both bundles so build-time and query-time paths share one file.
SHARED_MODULES = {
    "potassium_ref_pkg/live_fusion.py": "live_fusion.py",
    "potassium_ref_query_pkg/live_fusion.py": "live_fusion.py",
}

# A name entry is a tuple: ("<pkg>/<file>.py", include_bytes!("<path>"))
ENTRY_RE = re.compile(
    r'\(\s*"(?P<name>[^"\s]+\.py)"\s*,\s*include_bytes!\(\s*"(?P<path>[^"]+)"\s*\)\s*,?\s*\)',
    re.DOTALL,
)
# Every "<pkg>/<file>.py" string literal, whether or not it is inside a tuple.
NAME_RE = re.compile(r'"((?:potassium_ref_pkg|potassium_ref_query_pkg)/[^"\s]+\.py)"')
INCLUDE_RE = re.compile(r'include_bytes!\(\s*"([^"]+)"\s*\)')


def expected_names(scripts_dir):
    """All *.py directly inside each embedded package folder, plus shared modules embedded into both."""
    names = set(SHARED_MODULES)
    for pkg in PACKAGES:
        folder = scripts_dir / pkg
        for path in folder.glob("*.py"):
            if path.is_file():
                names.add(f"{pkg}/{path.name}")
    return names


def check(text, rs_dir, scripts_dir, extra_expected=()):
    """Return a list of problem strings (empty when the embed list is correct)."""
    problems = []
    entries = {}
    for match in ENTRY_RE.finditer(text):
        name, rel = match.group("name"), match.group("path")
        if name in entries:
            problems.append(f"duplicate entry for {name}")
        entries[name] = rel

    # Every name string must be part of a complete name/include_bytes! entry.
    all_names = set(NAME_RE.findall(text))
    for name in sorted(all_names - set(entries)):
        problems.append(f"name string {name} has no matching include_bytes! entry")

    # 1. Every file on disk must be listed.
    wanted = expected_names(scripts_dir) | set(extra_expected)
    missing = sorted(wanted - set(entries))
    if missing:
        lines = [f'    ("{name}",\n        include_bytes!("../../../scripts/{name}")),' for name in missing]
        problems.append(
            "files missing from the embed lists in reference.rs (add to ANALYZER_PKG_FILES or QUERY_PKG_FILES):\n"
            + "\n".join(f"  {name}" for name in missing)
            + "\n  lines to add:\n"
            + "\n".join(lines)
        )

    # 2. Each listed entry must point at its own file (or shared scripts/<mod>.py), and that file must exist.
    for name, rel in sorted(entries.items()):
        target = (rs_dir / rel).resolve()
        expected_rel = SHARED_MODULES.get(name, name)
        expected = (scripts_dir / expected_rel).resolve()
        if target != expected:
            problems.append(f"{name} include_bytes! points to {rel}, expected scripts/{expected_rel}")
        elif not target.is_file():
            problems.append(f"{name} is listed but {target} does not exist (stale entry)")
    return problems


class EmbedListTests(unittest.TestCase):
    def test_embed_lists_match_disk(self):
        text = REFERENCE_RS.read_text(encoding="utf-8")
        problems = check(text, REFERENCE_RS.parent, DEV / "scripts")
        self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_include_paths_resolve(self):
        text = REFERENCE_RS.read_text(encoding="utf-8")
        for rel in INCLUDE_RE.findall(text):
            if "potassium_ref" in rel:
                self.assertTrue((REFERENCE_RS.parent / rel).resolve().is_file(), rel)

    def test_detects_unlisted_fake_file(self):
        # In-memory only: pretend an extra module exists and confirm the check reports it.
        text = REFERENCE_RS.read_text(encoding="utf-8")
        problems = check(text, REFERENCE_RS.parent, DEV / "scripts",
                         extra_expected=["potassium_ref_pkg/fake_module_not_real.py"])
        self.assertTrue(any("fake_module_not_real.py" in p for p in problems), problems)

    def test_shared_live_fusion_is_embedded_in_both_bundles(self):
        text = REFERENCE_RS.read_text(encoding="utf-8")
        entries = {m.group("name"): m.group("path") for m in ENTRY_RE.finditer(text)}
        for name, shared in SHARED_MODULES.items():
            self.assertIn(name, entries)
            self.assertEqual((REFERENCE_RS.parent / entries[name]).resolve(), (DEV / "scripts" / shared).resolve())


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(EmbedListTests)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if result.wasSuccessful():
        print("OK")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
