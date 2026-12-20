"""Exporter privacy: backslash boundary for known UserIds (mirror of `mask_ids` in potassium_ref_pkg/privacy.py).

Runs the real PRIVACY block of `Potassium Decompiler.luau` under the `luau` CLI with mocked Roblox globals; skipped when
`luau` is not on PATH. Run: python -I dev\\tests\\exporter_privacy_boundary.py
"""
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
LUAU = ROOT / "dev" / "Potassium Decompiler.luau"
sys.path.insert(0, str(ROOT / "dev" / "scripts"))

# Parity inputs: the same text must scrub to the same output in Python (`scrub_source_text`) and in the exporter
# (`privacySource`). Names: TestUserA (local). Ids: 123456789, 321, 123456789012345.
SOURCE_CASES = [
    # (1) backslash + CR/LF/CRLF continuation stays inside the quoted string
    "return 'a\\\r\nTestUserA'\n", "return 'a\\\nTestUserA'\n", "return 'a\\\rTestUserA'\n",
    'return "a\\\r\nTestUserA"\n', 'return "a\\\nTestUserA"\n',
    "return 'a\\\r\n\\\r\nTestUserA'\n", "return 'a\\\r\nTestUserA\nTestUserA'\n",
    # (2) backtick interpolation: `{...}` is code; literals nested in it follow the normal rules
    "local s = `{TestUserA}`\n", "local s = `hi TestUserA {TestUserA} TestUserA`\n", "local s = `{[[\\321]]}`\n",
    "local s = `{f({a = 1}, 'TestUserA')} TestUserA`\n", "local s = `a {`b TestUserA {TestUserA}`} TestUserA`\n",
    "local s = `\\{TestUserA}`\n", "local s = `{x -- TestUserA\n}`\n", "local s = `{{TestUserA}}`\n",
    # (3) unterminated literals run to the end of input (a short string stops at its newline)
    "return 'TestUserA", "return [==[TestUserA", "return `TestUserA", "--[[ TestUserA", "-- TestUserA",
    "return 'TestUserA\nTestUserA", "return `a {TestUserA", "return \"TestUserA\\",
    # long strings, comments, escapes, ids (existing behaviour must stay equal)
    "local s = [[TestUserA]] -- TestUserA\n", "--[==[ TestUserA ]==] TestUserA\n", "local s = [[ID \\123456789]]\n",
    'local s = "ID \\123456789"\n', "local s = 'ID \\\\123456789'\n", "-- ID \\123456789\n",
    "x = 123456789 y = 'a 123456789 b' z = 0x123456789\n", "local t = {[1] = 'TestUserA', [2] = [[321]]}\n",
    # (5) 15-digit ids are masked, 16 are not
    "local s = '123456789012345'\n", "local s = '1234567890123456'\n",
    # round 2: hex/unicode escapes protect digits, \\z skips whitespace, comments and short strings end at CR or LF,
    # interpolation depth is unbounded
    "return `\\x321`", "return '\\x321'", "return `\\u{321}`", "return `\\\\x321`", "return -- \\x321\n",
    # round 3: names after a complete hex escape, and a UserId overlapping its final hex digit
    "return `\\xABTestUserA`", "return '\\xABTestUserA'", "return `\\xA321Cafe`", "return '\\xA321Cafe'",
    "return 'x\\z\nTestUserA'", "return 'x\\z\r\n  TestUserA'", "return 'x\\z\rTestUserA'",
    "-- TestUserA\rlocal TestUserA=1", "-- TestUserA\r\nlocal TestUserA=1", "local s = 'TestUserA\rlocal TestUserA=1",
    "return " + "`{" * 13 + "TestUserA" + "}`" * 13, "return " + "`{" * 50 + "TestUserA" + "}`" * 50,
    "return " + "`TestUserA{" * 300 + "TestUserA" + "}`" * 300,
    # (4) pathological nesting
    "[[" * 200 + "TestUserA", "`{" * 20 + "'TestUserA'", "[" * 50 + "TestUserA",
]
# Escaped string literals: identities are matched in the DECODED value; the label replaces the whole source span of the
# match and every other escape stays byte-for-byte. (input, expected) pairs, checked in Python and in the exporter.
# Boundary rule for decoded values: the plain-text rule (a letter touching a name keeps it; ids follow `mask_ids`).
ESCAPED_CASES = [
    (r'return "TestUser\x41"', r'return "LocalPlayer"'),
    (r'return "\x33\x32\x31"', r'return "UserId"'),
    (r'return "\x41321"', r'return "\x41UserId"'),
    (r'return "\xA321"', r'return "\xA321"'),
    (r'return "\\xA321"', r'return "\\xAUserId"'),
    (r'return "\84estUserA \051\050\049"', r'return "LocalPlayer UserId"'),
    (r'return "\u{54}estUserA \u{33}21"', r'return "LocalPlayer UserId"'),
    (r'return "\u{1F600}TestUserA\u{1F600}"', r'return "\u{1F600}LocalPlayer\u{1F600}"'),
    ('return "Test\\z\n   UserA"', 'return "LocalPlayer"'),
    ('return "x\\z \r\n 32\\z\n 1"', 'return "x\\z \r\n UserId"'),
    (r'return "\x41TestUserA"', r'return "\x41TestUserA"'),
    (r"return `TestUserA{x}\x33\x32\x31{y}Test\x55serA`", r"return `LocalPlayer{x}UserId{y}LocalPlayer`"),
    (r"return `{x}TestUser\x41`", r"return `{x}LocalPlayer`"),
    (r"return [[TestUserA \123 \x66]]", r"return [[LocalPlayer \123 \x66]]"),
    (r"return 'Test\65 \x54estUserA'", r"return 'Test\65 LocalPlayer'"),
    ('return "a\\\nTestUser\\x41"', 'return "a\\\nLocalPlayer"'),
    (r'return "\n\t\x41\065\u{263A}\\ \xA3\200\x4 \q 21 \1234 \u{110000}"', None),
    # backtick segmentation: every escape is consumed as a unit before `{` is considered
    (r"return `Tes\u{74}UserA{x}`", r"return `LocalPlayer{x}`"),
    (r"return `\u{41}TestUserA`", r"return `\u{41}TestUserA`"),
    (r"return `\u{54}estUserA{x}`", r"return `LocalPlayer{x}`"),
    (r"return `{x}TestUserA\u{7B}`", r"return `{x}LocalPlayer\u{7B}`"),
    (r"return `\{TestUserA}`", r"return `\{LocalPlayer}`"),
    (r'return `{f("}")}TestUserA`', r'return `{f("}")}LocalPlayer`'),
    (r"return `\n\t\x41\065\u{263A}\\ \` \{ \z   x \q \1234 \u{110000}\xZ`", None),
    # multi-word DisplayName `Blue Moon`: any whitespace run between the words (Python `\\s+`); no gap or `\\z` is no match
    ("return `Blue\tMoon{x}`", "return `LocalPlayer{x}`"),
    (r"return `Blue\tMoon{x}`", r"return `LocalPlayer{x}`"),
    ('return "Blue\tMoon"', 'return "LocalPlayer"'),
    ('return "Blue  Moon"', 'return "LocalPlayer"'),
    (r'return "Blue\nMoon"', r'return "LocalPlayer"'),
    ('return "Blue\\\nMoon"', 'return "LocalPlayer"'),
    (r'return "Blue\z   Moon"', None),
    ('return "BlueMoon"', None),
    ("-- Blue   Moon\n", "-- LocalPlayer\n"),
    ("return [[blue \r\n MOON]]", "return [[LocalPlayer]]"),
    ('return "Blue\u00a0Moon Blue\u2003Moon"', 'return "LocalPlayer LocalPlayer"'),
    (r'return "Blue\xC2\xA0Moon Blue\u{2003}Moon Blue\x1fMoon"', r'return "LocalPlayer LocalPlayer LocalPlayer"'),
    ('return "Blue\u200bMoon Blue-Moon"', None),
    ('return "Blue Moons Blue Moon"', 'return "Blue Moons LocalPlayer"'),
    (r'return "\\"', None),
    # non-ASCII names (fake DisplayName `Càfe` = UTF-8 C3 A0 inside): escape bytes decode as raw bytes and match as UTF-8
    (r'return "C\xC3\xA0fe \67\195\160fe C\xc3\160fe Càfe \u{43}\u{E0}fe Cà\x66e C\xC3\xA0\x66\x65"', r'return "LocalPlayer LocalPlayer LocalPlayer LocalPlayer LocalPlayer LocalPlayer LocalPlayer"'),
    (r'return "\xC3\x89C\xC3\xA0fe É\x43àfe"', r'return "\xC3\x89C\xC3\xA0fe É\x43àfe"'),  # a non-ASCII capital letter touches the name: not a match
    (r'return "x\xC3\xA0fe C\xC3fe C\xA0fe C\xE0\xA0fe C\xC3\xC3\xA0 \xC3 \xFF \195 \1234"', None),  # partial or invalid UTF-8: unchanged
    (r'return "\xC3"', None),
]
PLAIN_CASES = ["id 123456789012345 x", "id 1234567890123456 x", "id 123456789 x", "\\TestUserA", "rbxassetid://321"]


for _pair in ESCAPED_CASES:
    if _pair[1] is None:  # a string full of escapes and no identity: must come back byte-identical
        ESCAPED_CASES[ESCAPED_CASES.index(_pair)] = (_pair[0], _pair[0])


def lua_str(value):
    return '"' + "".join("\\x%02x" % b for b in value.encode("utf-8")) + '"'


def python_names():
    from potassium_ref_pkg import privacy as pv
    names = pv.PlayerNames()
    names.user_ids.update((123456789, 321, 123456789012345))
    names.add("TestUserA", local=True)
    names.add("C\u00e0fe", local=True)
    names.add("Blue Moon", local=True, display=True)
    return names


def parity_block():
    names = python_names()
    lines = ["-- parity: Python scrub_source_text / scrub vs exporter privacySource / privacyScrub",
             "privacy.nameList = {}", "privacy.userIds = {}",
             "privacy.userIds[123456789] = true", "privacy.userIds[321] = true", "privacy.userIds[123456789012345] = true",
             'privacyAddIdentity("TestUserA", "<LocalPlayer>", true)', "privacyAddIdentity(" + lua_str("C\u00e0fe") + ', "<LocalPlayer>", true)', 'privacyAddIdentity("Blue Moon", "<LocalPlayer>", false)', "privacy.version += 1",
             "local sourceCases, plainCases = {}, {}"]
    for case in SOURCE_CASES:
        lines.append("table.insert(sourceCases, { %s, %s })" % (lua_str(case), lua_str(names.scrub_source_text(case))))
    for source, expected in ESCAPED_CASES:
        lines.append("table.insert(sourceCases, { %s, %s })" % (lua_str(source), lua_str(expected)))
    for case in PLAIN_CASES:
        lines.append("table.insert(plainCases, { %s, %s })" % (lua_str(case), lua_str(names.scrub(case, ident=True, escapes=False))))
    lines += [
        "local function show(s) return (s:gsub('[\\r\\n\\\\]', { ['\\r'] = '<CR>', ['\\n'] = '<LF>', ['\\\\'] = '<BS>' })) end",
        "for index, case in ipairs(sourceCases) do",
        "\tlocal got = privacySource(case[1])",
        '\tassert(got == case[2], string.format("source case %d: input %s expected %s got %s", index, show(case[1]), show(case[2]), show(got)))',
        "end",
        "for index, case in ipairs(plainCases) do",
        '\tlocal got = privacyScrub(case[1], "LocalPlayer", "OtherPlayer", "UserId", false, false)',
        '\tassert(got == case[2], string.format("plain case %d: input %s expected %s got %s", index, show(case[1]), show(case[2]), show(got)))',
        "end",
        "print('EXPORTER_PARITY_OK')",
    ]
    return "\n".join(lines) + "\n"

# `: function` is not a valid Luau type; the exporter rewrites it in code spans only.
# (input, expected output, rewrite count); expected None means the input must stay byte-identical.
FN = "(...any) -> ...any"
FUNCTION_TYPE_CASES = [
    ("local function f(p6: table, p7: string, p8: function) end", "local function f(p6: table, p7: string, p8: " + FN + ") end", 1),
    ("local function f(p: function?) end", "local function f(p: (" + FN + ")?) end", 1),
    ("local x: function = print", "local x: " + FN + " = print", 1),
    ("local y = print :: function", "local y = print :: " + FN, 1),
    ("local t: { f: function } = {}", "local t: { f: " + FN + " } = {}", 1),
    ("local function f(a: function, b: function?, c:function) end", "local function f(a: " + FN + ", b: (" + FN + ")?, c:" + FN + ") end", 3),
    ("local function f(a:\tfunction\n) end", "local function f(a:\t" + FN + "\n) end", 1),
    ("local function f(p: function) return `{p}: function` end", "local function f(p: " + FN + ") return `{p}: function` end", 1),
    ("local function f(p: function) return `{(function(q: function) end)}: function` end", "local function f(p: " + FN + ") return `{(function(q: " + FN + ") end)}: function` end", 2),
    ("local f = function() end", None, 0), ("local f = function () end", None, 0),
    ("local a = {} function a:b() end", None, 0), ("local t = {} local z = t.function_x", None, 0),
    ('local s = "p: function"', None, 0), ("local s = 'p: function'", None, 0), ("-- p: function\n", None, 0),
    ("--[[ p: function ]]", None, 0), ("local s = [[ : function ]]", None, 0), ("local s = [==[ : function ]==]", None, 0),
    ("local x = `{1}: function`", None, 0), ("type functionType = number local x: functionType", None, 0),
    ("local x: function_x", None, 0), ("local f = {g = function(a) end}", None, 0),
]


def function_type_block():
    rows = ["cases[#cases + 1] = { %s, %s, %d }" % (lua_str(a), lua_str(a if b is None else b), n) for a, b, n in FUNCTION_TYPE_CASES]
    return "local cases = {}\n" + "\n".join(rows) + "\n" + r'''
for index, case in ipairs(cases) do
	local got, fixes = fixFunctionTypeAnnotations(case[1])
	assert(got == case[2], string.format("function type case %d: input %q expected %q got %q", index, case[1], case[2], got))
	assert(fixes == case[3], string.format("function type case %d: fixes %d expected %d", index, fixes, case[3]))
	if case[1] ~= case[2] then
		-- the original is rejected by Luau, the rewrite must compile
		assert(select(2, loadstring(case[1])) ~= nil, "original compiles: " .. case[1])
		local fn, err = loadstring(case[2])
		assert(fn ~= nil, string.format("rewritten case %d does not compile: %s", index, tostring(err)))
	end
end
-- large input: linear, and no `: function` is left in code
local big = string.rep("local function f(a: function, b: function?) end -- x: function\n", 60000)
local started = os.clock()
local out, n = fixFunctionTypeAnnotations(big)
assert(n == 120000, n)
assert(not out:find("a: function", 1, true))
assert(os.clock() - started < 30, "too slow")
print("EXPORTER_FNTYPE_OK")
'''


HEAD = r'''
function property(obj, key) return obj[key] end
local realTask = task
'''

TEST = r'''
privacy.userIds[123456789] = true
privacy.version += 1
local function text(s) return privacyScrub(s, "<LocalPlayer>", "<OtherPlayer>", "<UserId>") end
local function src(s) return privacyScrub(s, "LocalPlayer", "OtherPlayer", "UserId", false, true) end
-- plain text: a backslash is punctuation
assert(text("ID \\123456789") == "ID \\<UserId>", text("ID \\123456789"))
assert(text("\\u{123456789}") == "\\u{<UserId>}")
-- source: an unescaped backslash starts an escape and keeps the digits; an escaped backslash does not
assert(src("\\123456789") == "\\123456789")
assert(src("\\u{123456789}") == "\\u{123456789}")
assert(src("\\\\123456789") == "\\\\UserId", src("\\\\123456789"))
assert(src("x = 1234567890") == "x = 1234567890")
assert(text("0x123456789") == "0x123456789")
-- names after a backslash: masked in plain text (like Python), still protected as an escape inside source strings
privacy.nameList = {}
privacyAddIdentity("TestUserA", "<LocalPlayer>", true)
privacyAddIdentity("Lucky", "<OtherPlayer>", false)
assert(text("\\TestUserA") == "\\<LocalPlayer>", text("\\TestUserA"))
assert(text("\\Lucky") == "\\<OtherPlayer>", text("\\Lucky"))
-- escape protection only inside short-quoted strings; comments and long brackets treat a backslash as plain text
assert(privacySource("-- ID \\123456789\n") == "-- ID \\UserId\n", privacySource("-- ID \\123456789\n"))
assert(privacySource("--[[ ID \\123456789 ]]\n") == "--[[ ID \\UserId ]]\n")
assert(privacySource("local s = [[ID \\123456789]]\n") == "local s = [[ID \\UserId]]\n")
assert(privacySource("local s = [==[ID \\123456789]==]\n") == "local s = [==[ID \\UserId]==]\n")
assert(privacySource('local s = "ID \\123456789"\n') == 'local s = "ID \\123456789"\n')
assert(privacySource("local s = 'ID \\123456789'\n") == "local s = 'ID \\123456789'\n")
assert(privacySource("-- see \\TestUserA\n") == "-- see \\LocalPlayer\n", privacySource("-- see \\TestUserA\n"))
-- long backslash runs: parity decides
assert(src(string.rep("\\", 47) .. "u{123456789}") == string.rep("\\", 47) .. "u{123456789}")
assert(src(string.rep("\\", 46) .. "u{123456789}") == string.rep("\\", 46) .. "u{UserId}")
-- 3-digit ids (>= 100) are masked
privacy.userIds[321] = true
assert(text("rbxassetid://321") == "rbxassetid://<UserId>")
print("EXPORTER_BOUNDARY_OK")
'''


def privacy_block(text):
    return text.split("-- PRIVACY-BEGIN")[1].split("-- PRIVACY-END")[0]


class ExporterPrivacyBoundary(unittest.TestCase):
    def test_escaped_literals_python(self):
        names = python_names()
        for source, expected in ESCAPED_CASES:
            self.assertEqual(names.scrub_source_text(source), expected, source)

    def test_lexer_parity_with_python_under_luau(self):
        luau = shutil.which("luau")
        if not luau:
            self.skipTest("luau CLI not installed")
        block = privacy_block(LUAU.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.luau"
            path.write_text(HEAD + block + parity_block(), encoding="utf-8")
            r = subprocess.run([luau, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertIn("EXPORTER_PARITY_OK", r.stdout, r.stdout + r.stderr)

    def test_function_type_annotation_fix_under_luau(self):
        luau = shutil.which("luau")
        if not luau:
            self.skipTest("luau CLI not installed")
        block = privacy_block(LUAU.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.luau"
            path.write_text(HEAD + block + function_type_block(), encoding="utf-8")
            r = subprocess.run([luau, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertIn("EXPORTER_FNTYPE_OK", r.stdout, r.stdout + r.stderr)

    def test_userid_backslash_boundary_under_luau(self):
        luau = shutil.which("luau")
        if not luau:
            self.skipTest("luau CLI not installed")
        block = privacy_block(LUAU.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.luau"
            path.write_text(HEAD + block + TEST, encoding="utf-8")
            r = subprocess.run([luau, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertIn("EXPORTER_BOUNDARY_OK", r.stdout, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
