-- AHL portable exporter. Owner: Ahlstarr Mayijshan.
-- No external loader or HTTP decompiler is bundled. Failures are local to each script.
-- Overrides: getgenv().__AHL_EXPORT_OPTIONS = {Headless=true, OutputFormat="ahl"}
local env = getfenv()
if type(getgenv) == "function" then
	local ok, e = pcall(getgenv)
	if ok and type(e) == "table" then
		env = e
	end
end
local options = env.__AHL_EXPORT_OPTIONS or {}
local function normalizeDecompileMode(value)
	if type(value) ~= "string" then
		return "auto"
	end
	local lower = value:lower()
	if lower == "bytecode" or lower == "bytecode-only" or lower == "tovek" then
		return "bytecode"
	elseif lower == "native" then
		return "native"
	end
	return "auto"
end
-- Numeric options are clamped; non-numbers and NaN fall back to the default.
local function numberOption(value, default, low, high)
	if type(value) ~= "number" or value ~= value then
		return default
	end
	return math.clamp(value, low, high)
end
local CONFIG = {
	OutputFormat = options.OutputFormat,
	Headless = options.Headless == true,
	OutputRoot = options.OutputRoot or ("potassium_export_" .. tostring(game.PlaceId)),
	YieldEvery = math.floor(numberOption(options.YieldEvery, 8, 1, 1000)),
	CooldownSeconds = numberOption(options.CooldownSeconds, 0, 0, 60),
	FrameBudgetMs = numberOption(options.FrameBudgetMs, 8, 2, 20),
	VerifySeconds = options.VerifySeconds or 30,
	Root = options.Root or game,
	DecompileMode = normalizeDecompileMode(options.DecompileMode),
	DegradeAfterFailures = math.floor(numberOption(options.DegradeAfterFailures, 12, 1, 1000)),
	-- While degraded, one real native decompile (probe) runs every ProbeEvery eligible scripts.
	ProbeEvery = math.floor(numberOption(options.ProbeEvery, 25, 1, 10000)),
	-- Compile each new unique source with loadstring (never run) to measure parse success.
	ParseCheck = options.ParseCheck ~= false,
	DumpBytecodeOnFailure = options.DumpBytecodeOnFailure ~= false,
	SnapshotModules = options.SnapshotModules ~= false,
	SnapshotModuleLimit = type(options.SnapshotModuleLimit) == "number" and options.SnapshotModuleLimit or 40,
	DumpBytecodeAlways = options.DumpBytecodeAlways == true,
	-- Each .ahl is a snapshot of one run, but decompiled sources carry over: a script whose bytecode hash was
	-- decompiled in an earlier run of this place (this exporter, Native Exporter or Live) is not decompiled again.
	-- ReuseSources=false decompiles everything like before.
	ReuseSources = options.ReuseSources ~= false,
	SourceCacheRoot = type(options.SourceCacheRoot) == "string" and options.SourceCacheRoot
		or ("potassium_export_" .. tostring(game.PlaceId) .. "_sources"),
	BytecodeUsesRobloxEncoding = options.BytecodeUsesRobloxEncoding ~= false,
}
local api = {
	writefile = writefile,
	readfile = readfile,
	delfile = delfile,
	makefolder = makefolder,
	getscripts = getscripts,
	getnilinstances = getnilinstances,
	getscripthash = getscripthash,
	gethiddenproperty = gethiddenproperty,
	getscriptbytecode = getscriptbytecode,
	decompile = decompile,
	iscclosure = iscclosure,
	identifyexecutor = identifyexecutor,
	gethui = gethui,
	getconnections = getconnections,
	getcallbackvalue = getcallbackvalue,
	getloadedmodules = getloadedmodules,
	getrunningscripts = getrunningscripts,
	getscriptclosure = getscriptclosure,
	getgc = getgc,
	getupvalues = if type(debug) == "table" and type(debug.getupvalues) == "function"
		then debug.getupvalues
		else getupvalues,
	islclosure = islclosure,
	saveinstance = options.SaveInstance or saveinstance,
	loadstring = loadstring,
}
local function available(value)
	return type(value) == "function"
end
local HttpService = game:GetService("HttpService")
-- Step timers: plain numbers only (ms and call counts), no per-call allocation.
local stepMs, stepCalls = {}, {}
local STEP_KEYS = {
	"hash",
	"sourceRead",
	"bytecodeFetch",
	"decompile",
	"parseCheck",
	"utf8Check",
	"closureFallback",
	"yieldWait",
	"loopTotal",
	"serialize",
	"fileWrite",
}
local function resetTimers()
	for _, key in ipairs(STEP_KEYS) do
		stepMs[key] = 0
		stepCalls[key] = 0
	end
end
resetTimers()
local function addStep(key, startedAt)
	stepMs[key] += (os.clock() - startedAt) * 1000
	stepCalls[key] += 1
end
local function timedWriter(name)
	local inner = api[name]
	if type(inner) ~= "function" then
		return
	end
	api[name] = function(...)
		local startedAt = os.clock()
		local ok, first, second = pcall(inner, ...)
		addStep("fileWrite", startedAt)
		if not ok then
			error(first, 0)
		end
		return first, second
	end
end
timedWriter("writefile")
timedWriter("makefolder")
local executorName, executorVersion = "Unknown executor", "unknown"
if available(api.identifyexecutor) then
	local ok, n, v = pcall(api.identifyexecutor)
	if ok then
		executorName = tostring(n)
		executorVersion = tostring(v or "unknown")
	end
end
local captured = env.__AHLSTARR_POTASSIUM_NATIVE_DECOMPILE
if available(captured) and available(api.iscclosure) then
	local ok, native = pcall(api.iscclosure, captured)
	if ok and native then
		api.decompile = captured
	end
end
local capability = {
	ahl = available(api.writefile),
	rbxlx = available(api.writefile) and available(api.readfile) and available(api.saveinstance),
	executor = executorName,
	missingCore = {},
	missingXml = {},
	optional = {},
}
capability.roblox = capability.rbxlx
if not available(api.writefile) then
	table.insert(capability.missingCore, "writefile (UNC/sUNC Filesystem)")
end
if not available(api.readfile) then
	table.insert(capability.missingXml, "readfile (UNC/sUNC Filesystem; verifies saved XML)")
end
if not available(api.saveinstance) then
	table.insert(
		capability.missingXml,
		"saveinstance with supported XML options (executor-specific, not a UNC/sUNC requirement)"
	)
end
for _, name in ipairs({
	"getscripts",
	"getnilinstances",
	"getscripthash",
	"gethiddenproperty",
	"getscriptbytecode",
	"decompile",
}) do
	capability.optional[name] = available(api[name])
end
local scriptClasses = { Script = true, LocalScript = true, ModuleScript = true }
local remoteClasses = {
	RemoteEvent = true,
	RemoteFunction = true,
	UnreliableRemoteEvent = true,
	BindableEvent = true,
	BindableFunction = true,
}
local function property(instance, name)
	local ok, value = pcall(function()
		return instance[name]
	end)
	if ok and value ~= nil then
		return value
	end
	if available(api.gethiddenproperty) then
		ok, value = pcall(api.gethiddenproperty, instance, name)
		if ok then
			return value
		end
	end
	return nil
end
-- PRIVACY-BEGIN
-- Privacy rule (BACKLOG-v3): raw runtime values and account names never reach the .ahl.
local privacy = {
	labels = {},
	userLabels = {},
	entries = {},
	playerInstances = {},
	userIds = {},
	nameList = {},
	characters = {},
	seen = {},
	version = 0,
	matcher = nil,
	matcherVersion = -1,
	conn = nil,
	polling = false,
	players = nil,
	lastYield = os.clock(),
}
local function lowerCodepoint(cp)
	if cp >= 65 and cp <= 90 then
		return cp + 32
	elseif (cp >= 0xC0 and cp <= 0xDE and cp ~= 0xD7) or (cp >= 0x391 and cp <= 0x3A9 and cp ~= 0x3A2) then
		return cp + 32
	elseif cp >= 0x410 and cp <= 0x42F then
		return cp + 32
	elseif cp >= 0x400 and cp <= 0x40F then
		return cp + 80
	elseif cp == 0x178 then
		return 0xFF
	elseif cp >= 0xFF21 and cp <= 0xFF3A then
		return cp + 32 -- fullwidth capitals fold to fullwidth lowercase (same byte length)
	elseif
		(cp >= 0x100 and cp <= 0x137)
		or (cp >= 0x14A and cp <= 0x177)
		or (cp >= 0x1A0 and cp <= 0x1A5)
		or (cp >= 0x1E00 and cp <= 0x1E95)
		or (cp >= 0x1EA0 and cp <= 0x1EFF)
	then
		return if cp % 2 == 0 then cp + 1 else cp
	elseif cp == 0x1AF then
		return 0x1B0
	elseif (cp >= 0x139 and cp <= 0x148) or (cp >= 0x179 and cp <= 0x17E) then
		return if cp % 2 == 1 then cp + 1 else cp
	end
	return cp
end
local function foldRun(run)
	local ok, out = pcall(function()
		local parts = {}
		for _, cp in utf8.codes(run) do
			table.insert(parts, utf8.char(lowerCodepoint(cp)))
		end
		return table.concat(parts)
	end)
	if ok and type(out) == "string" and #out == #run then
		return out
	end
	return run
end
-- One clock shared by every privacy call, so many small calls still yield under the budget.
local function privacyMaybeYield()
	if os.clock() - privacy.lastYield > 0.012 then
		if task ~= nil and task.wait ~= nil then
			task.wait()
		end
		privacy.lastYield = os.clock()
	end
end
-- Lowercase that also folds Latin (incl. Vietnamese), Greek, Cyrillic and fullwidth capitals. Byte length
-- never changes, so positions found in the lowered copy are valid in the original text. Large texts are
-- folded in chunks with yields (never inside a gsub callback).
local function lowerFull(text, state)
	if #text <= 65536 then
		local lowered = text:lower()
		if lowered:find("[\128-\255]") then
			lowered = lowered:gsub("[\128-\255]+", foldRun)
		end
		return lowered
	end
	local parts, pos = {}, 1
	while pos <= #text do
		local e = math.min(pos + 65535, #text)
		while e < #text do
			local b = text:byte(e + 1)
			if b >= 128 and b < 192 then
				e += 1
			else
				break
			end
		end
		local chunk = text:sub(pos, e):lower()
		if chunk:find("[\128-\255]") then
			chunk = chunk:gsub("[\128-\255]+", foldRun)
		end
		table.insert(parts, chunk)
		pos = e + 1
		privacyMaybeYield()
	end
	return table.concat(parts)
end
local function privacyStop()
	if privacy.conn ~= nil then
		pcall(function()
			privacy.conn:Disconnect()
		end)
		privacy.conn = nil
	end
end
-- DisplayNames are free-form and not unique, so words that are Luau keywords, Roblox globals, service
-- names or common member names (or shorter than 3 characters) are never treated as identities.
-- Keep in sync with DISPLAY_STOPLIST (minimum length 3 too) in dev/scripts/potassium_ref_pkg/privacy.py.
local displayNameSkip = {}
for word in
	([[and break do else elseif end false for function if in local nil not or repeat return then true until while
	continue export type typeof game workspace script plugin shared require print warn error pcall xpcall spawn delay wait
	tick time os math string table task enum instance vector vector2 vector3 cframe color3 udim udim2 brickcolor tweeninfo
	random bit32 utf8 coroutine debug buffer next pairs ipairs select unpack tostring tonumber assert setmetatable
	getmetatable rawget rawset players lighting replicatedstorage replicatedfirst serverstorage serverscriptservice
	starterplayer startergui starterpack soundservice teams chat runservice httpservice tweenservice debris
	userinputservice contextactionservice collectionservice marketplaceservice textchatservice physicsservice
	player character humanoid health animate name value parent text title tool part model folder main data stats level
	coins cash gold team new red blue green admin owner default none]]):gmatch("%S+")
do
	displayNameSkip[word] = true
end
local function privacyAddIdentity(value, label, isUser)
	local key = lowerFull(value)
	if not isUser then
		local okLen, length = pcall(utf8.len, value)
		if not okLen or length == nil or length < 3 or displayNameSkip[key] then
			return
		end
	end
	if label == "<LocalPlayer>" or privacy.labels[key] ~= "<LocalPlayer>" then
		privacy.labels[key] = label
	end
	local entry = privacy.entries[key]
	if entry == nil then
		entry = { isUser = false }
		privacy.entries[key] = entry
		table.insert(privacy.nameList, key)
		privacy.seen[key] = true
		privacy.version += 1
	end
	if isUser then
		if not entry.isUser then
			entry.isUser = true
			privacy.version += 1
		end
		if label == "<LocalPlayer>" or privacy.userLabels[key] ~= "<LocalPlayer>" then
			privacy.userLabels[key] = label
		end
	end
end
local function privacyAddPlayer(p, isLocal)
	local label = if isLocal then "<LocalPlayer>" else "<OtherPlayer>"
	local userName = property(p, "Name")
	if type(userName) == "string" and userName ~= "" then
		privacyAddIdentity(userName, label, true)
	end
	local displayName = property(p, "DisplayName")
	if type(displayName) == "string" and displayName ~= "" then
		privacyAddIdentity(displayName, label, false)
	end
	local uid = property(p, "UserId")
	if type(uid) == "number" and not privacy.userIds[uid] then
		privacy.userIds[uid] = true
		privacy.version += 1
	end
	privacy.playerInstances[p] = label
	local character = property(p, "Character")
	if character ~= nil then
		privacy.characters[character] = label
	end
end
-- Identities are accumulated for the whole export: PlayerAdded is connected before the first scan
-- and nobody is forgotten when they leave.
local function privacyReset(playersService)
	privacyStop()
	privacy.labels, privacy.userIds, privacy.nameList, privacy.characters = {}, {}, {}, {}
	privacy.userLabels, privacy.entries, privacy.playerInstances = {}, {}, {}
	privacy.seen, privacy.version, privacy.matcher, privacy.matcherVersion = {}, 0, nil, -1
	privacy.polling, privacy.players = false, nil
	privacy.lastYield = os.clock()
	local players = playersService
	if players == nil then
		local okSvc, svc = pcall(game.GetService, game, "Players")
		players = if okSvc then svc else nil
	end
	if players == nil then
		return
	end
	privacy.players = players
	local okConn, conn = pcall(function()
		return players.PlayerAdded:Connect(function(p)
			pcall(privacyAddPlayer, p, p == property(players, "LocalPlayer"))
		end)
	end)
	if okConn and conn ~= nil then
		privacy.conn = conn
	else
		privacy.polling = true
	end
	local localPlayer = property(players, "LocalPlayer")
	local okList, list = pcall(function()
		return players:GetPlayers()
	end)
	if okList and type(list) == "table" then
		for _, p in ipairs(list) do
			if p ~= localPlayer then
				privacyAddPlayer(p, false)
			end
		end
	end
	if localPlayer ~= nil then
		privacyAddPlayer(localPlayer, true)
	end
end
-- Only used when PlayerAdded could not be connected: union in whoever is present now.
local function privacyRefresh()
	if not privacy.polling or privacy.players == nil then
		return
	end
	local localPlayer = property(privacy.players, "LocalPlayer")
	local okList, list = pcall(function()
		return privacy.players:GetPlayers()
	end)
	if okList and type(list) == "table" then
		for _, p in ipairs(list) do
			privacyAddPlayer(p, p == localPlayer)
		end
	end
end
local function privacyYield()
	task.wait()
	privacy.lastYield = os.clock()
	privacyRefresh()
end
-- A known player's UserId (ignoring tiny values that are far more likely game numbers).
local function knownUserId(n)
	return type(n) == "number" and n == math.floor(n) and n >= 100 and privacy.userIds[n] == true
end
local function knownUserIdDigits(digits)
	if #digits > 15 then
		return false
	end
	return knownUserId(tonumber(digits))
end
-- End (exclusive) of the whitespace run starting at `pos`; `pos` itself when there is none. The class is Python's `\s` on
-- a decoded value: ASCII space, \t \n \r \f \v, 0x1C-0x1F, and as UTF-8 U+0085, U+00A0, U+1680, U+2000-200A, U+2028,
-- U+2029, U+202F, U+205F, U+3000. One pass, so a long run costs its length once.
local function gapEnd(text, pos)
	while true do
		local b = text:byte(pos)
		if b == nil then
			return pos
		elseif b == 32 or (b >= 9 and b <= 13) or (b >= 28 and b <= 31) then
			pos += 1
		elseif b == 0xC2 then
			local c = text:byte(pos + 1)
			if c ~= 0x85 and c ~= 0xA0 then
				return pos
			end
			pos += 2
		elseif b == 0xE1 then
			if text:byte(pos + 1) ~= 0x9A or text:byte(pos + 2) ~= 0x80 then
				return pos
			end
			pos += 3
		elseif b == 0xE2 then
			local c, d = text:byte(pos + 1), text:byte(pos + 2)
			if c == 0x80 and d ~= nil and ((d >= 0x80 and d <= 0x8A) or d == 0xA8 or d == 0xA9 or d == 0xAF) then
				pos += 3
			elseif c == 0x81 and d == 0x9F then
				pos += 3
			else
				return pos
			end
		elseif b == 0xE3 then
			if text:byte(pos + 1) ~= 0x80 or text:byte(pos + 2) ~= 0x80 then
				return pos
			end
			pos += 3
		else
			return pos
		end
	end
end
-- Words of a lowered identity (split on the whitespace class above).
local function identityWords(key)
	local words, pos, size = {}, 1, #key
	while pos <= size do
		local after = gapEnd(key, pos)
		if after > pos then
			pos = after
		else
			local stop = pos
			while stop <= size and gapEnd(key, stop) == stop do
				stop += 1
			end
			table.insert(words, key:sub(pos, stop - 1))
			pos = stop
		end
	end
	return words
end
-- First match of identity `m` in `lowered` at or after `pos`, as first, last. Words of a multi-word name are separated by
-- one or more whitespace characters (Python: `\s+` between the words); a one-word name is a plain find.
local function findIdentity(lowered, m, pos)
	local words = m.words
	if #words <= 1 then
		return lowered:find(m.text, pos, true)
	end
	local first = words[1]
	while true do
		local i, j = lowered:find(first, pos, true)
		if i == nil then
			return nil
		end
		local at, ok = j + 1, true
		for w = 2, #words do
			local after = gapEnd(lowered, at)
			local word = words[w]
			if after == at or lowered:sub(after, after + #word - 1) ~= word then
				ok = false
				break
			end
			at = after + #word
		end
		if ok then
			return i, at - 1
		end
		pos = i + 1
	end
end
-- Matcher over lowered identities, longest first; rebuilt only when the identity set changes.
local function privacyMatcher()
	if privacy.matcher ~= nil and privacy.matcherVersion == privacy.version then
		return privacy.matcher
	end
	local list = {}
	for _, candidate in ipairs(privacy.nameList) do
		table.insert(list, {
			text = candidate,
			words = identityWords(candidate),
			short = #candidate < 3,
			isLocal = privacy.labels[candidate] == "<LocalPlayer>",
			isUser = privacy.entries[candidate].isUser,
		})
	end
	table.sort(list, function(a, b)
		if #a.text ~= #b.text then
			return #a.text > #b.text
		end
		return a.text < b.text
	end)
	privacy.matcher, privacy.matcherVersion = list, privacy.version
	return list
end
local function isLetterCodepoint(cp)
	return (cp >= 65 and cp <= 90)
		or (cp >= 97 and cp <= 122)
		or (cp >= 0xC0 and cp <= 0x24F and cp ~= 0xD7 and cp ~= 0xF7)
		or (cp >= 0x370 and cp <= 0x3FF)
		or (cp >= 0x400 and cp <= 0x4FF)
		or (cp >= 0x1E00 and cp <= 0x1EFF)
		or (cp >= 0x3040 and cp <= 0x30FF)
		or (cp >= 0x4E00 and cp <= 0x9FFF)
		or (cp >= 0xAC00 and cp <= 0xD7AF)
		or (cp >= 0xFF21 and cp <= 0xFF3A)
		or (cp >= 0xFF41 and cp <= 0xFF5A)
end
local function codepointBefore(text, i)
	if i <= 1 then
		return nil
	end
	local k = i - 1
	while k > 1 do
		local b = text:byte(k)
		if b >= 128 and b < 192 then
			k -= 1
		else
			break
		end
	end
	local ok, cp = pcall(utf8.codepoint, text, k)
	return if ok then cp else nil
end
local function codepointAt(text, i)
	if i > #text then
		return nil
	end
	local ok, cp = pcall(utf8.codepoint, text, i)
	return if ok then cp else nil
end
-- Number of consecutive backslashes ending right before position i.
local function backslashesBefore(text, i)
	local count, k = 0, i - 1
	while k >= 1 and text:byte(k) == 92 do
		count += 1
		k -= 1
	end
	return count
end
local escapeLetters = { n = true, t = true, r = true, a = true, b = true, f = true, v = true, z = true }
-- Token boundary: anything that is not a letter (digits, underscores, punctuation, symbols), or a
-- camelCase transition (lower->Upper before, Upper after). Only a letter touching the name keeps it.
-- A name right after an escape letter (`\n<name>`) still matches. Inside a short-quoted source string (`inSource`)
-- a name that starts right after an unescaped backslash is left alone so a replacement can never turn a valid
-- escape into an invalid one; in plain text, comments and long brackets a backslash is just a character.
local function tokenBoundary(text, i, j, short, inSource)
	if inSource and i > 1 and text:byte(i - 1) == 92 and backslashesBefore(text, i) % 2 == 1 then
		return false
	end
	local beforeCp, afterCp = codepointBefore(text, i), codepointAt(text, j + 1)
	local beforeLetter = beforeCp ~= nil and isLetterCodepoint(beforeCp)
	if
		beforeLetter
		and i > 2
		and escapeLetters[text:sub(i - 1, i - 1)]
		and text:byte(i - 2) == 92
		and backslashesBefore(text, i - 1) % 2 == 1
	then
		beforeLetter = false
	end
	local afterLetter = afterCp ~= nil and isLetterCodepoint(afterCp)
	if short then
		return not beforeLetter and not afterLetter
	end
	local beforeOk = not beforeLetter or (beforeCp >= 97 and beforeCp <= 122 and text:sub(i, i):match("%u") ~= nil)
	local afterOk = not afterLetter or (afterCp >= 65 and afterCp <= 90)
	return beforeOk and afterOk
end
-- Number of consecutive backslashes ending at position `at`.
local function backslashRun(text, at)
	local n = 0
	while at - n >= 1 and text:sub(at - n, at - n) == "\\" do
		n += 1
	end
	return n
end
-- A KNOWN UserId run (always a maximal digit run) is replaced unless it is part of a number literal or
-- escape: hex/binary digits, fraction digits, exponent digits. Backslash rule (keep equal to mask_ids in
-- privacy.py): only in script source (`inSource`) does an unescaped backslash (odd run) start an escape
-- (`\123`, `\u{123}`) and protect the digits; in plain text, or after an escaped backslash, the id is replaced.
local function userIdRunBounded(text, i, j, inSource)
	local before = if i > 1 then text:sub(i - 1, i - 1) else ""
	local after = text:sub(j + 1, j + 1)
	if inSource and before == "\\" and backslashRun(text, i - 1) % 2 == 1 then
		return false
	end
	-- Fraction digits only when the neighbouring digits form a whole-number token, not a path segment.
	if before == "." and i > 2 and text:sub(i - 2, i - 2):match("%d") then
		local k = i - 2
		while k > 1 and text:sub(k - 1, k - 1):match("%d") do
			k -= 1
		end
		if k == 1 or not text:sub(k - 1, k - 1):match("[%a_%.]") then
			return false
		end
	end
	if after == "." and text:sub(j + 2, j + 2):match("%d") and not before:match("[%a_%.]") then
		return false
	end
	-- exponent: digit, e/E, optional sign, then the run
	local k = i - 1
	if k >= 1 and text:sub(k, k):match("[%+%-]") then
		k -= 1
	end
	if k >= 2 and text:sub(k, k):match("[eE]") and text:sub(k - 1, k - 1):match("%d") then
		return false
	end
	-- escape \u{...}
	if inSource and text:sub(i - 3, i - 1) == "\\u{" and backslashRun(text, i - 3) % 2 == 1 then
		return false
	end
	-- escape \x..
	if inSource and text:sub(i - 2, i - 1) == "\\x" and backslashRun(text, i - 2) % 2 == 1 then
		return false
	end
	-- hex / binary literal: 0x or 0b followed by hex digits and underscores
	local h = i - 1
	local steps = 0
	while h >= 1 and steps < 64 and text:sub(h, h):match("[%x_xX]") do
		h -= 1
		steps += 1
	end
	local region = text:sub(h + 1, i - 1):lower()
	if region:match("^0[xb]") and (h < 1 or not text:sub(h, h):match("[%w_]")) then
		return false
	end
	return true
end
-- Replaces known player names (token rule) first, then known UserIds. Labels differ per caller:
-- display text uses <LocalPlayer>/<OtherPlayer>/<UserId>; script source uses identifier-safe words.
local function privacyScrub(text, labelLocal, labelOther, labelId, usersOnly, inSource)
	privacyMaybeYield()
	local changed = false
	local matcher = privacyMatcher()
	if #matcher > 0 then
		local lowered = lowerFull(text)
		for _, m in ipairs(matcher) do
			local pos, cursor, out = 1, 1, nil
			while true and (m.isUser or not usersOnly) do
				local i, j = findIdentity(lowered, m, pos)
				if not i then
					break
				end
				if tokenBoundary(text, i, j, m.short, inSource) then
					out = out or {}
					table.insert(out, text:sub(cursor, i - 1))
					table.insert(out, if m.isLocal then "\1L\2" else "\1O\2")
					cursor, pos = j + 1, j + 1
				else
					pos = i + 1
				end
				privacyMaybeYield()
			end
			if out ~= nil then
				table.insert(out, text:sub(cursor))
				text = table.concat(out)
				lowered = lowerFull(text)
				changed = true
			end
			privacyMaybeYield()
		end
	end
	if next(privacy.userIds) ~= nil and text:find("%d") then
		local pos, cursor, out = 1, 1, nil
		while true do
			local i, j = text:find("%d+", pos)
			if not i then
				break
			end
			if j - i < 15 and knownUserIdDigits(text:sub(i, j)) and userIdRunBounded(text, i, j, inSource) then
				out = out or {}
				table.insert(out, text:sub(cursor, i - 1))
				table.insert(out, "\1U\2")
				cursor = j + 1
			end
			pos = j + 1
			privacyMaybeYield()
		end
		if out ~= nil then
			table.insert(out, text:sub(cursor))
			text = table.concat(out)
			changed = true
		end
	end
	if changed then
		text = text:gsub("\1L\2", labelLocal):gsub("\1O\2", labelOther):gsub("\1U\2", labelId)
	end
	return text
end
local function instanceName(instance)
	local name = tostring(property(instance, "Name") or "unnamed")
	if #privacy.nameList == 0 and next(privacy.userIds) == nil then
		return name
	end
	-- The Player object and its character are renamed; any other instance named exactly like a username
	-- or a known UserId is renamed wherever it sits. DisplayNames are not unique, so they never rename
	-- unrelated instances.
	local label = privacy.playerInstances[instance] or privacy.characters[instance]
	if label ~= nil then
		return label
	end
	label = privacy.userLabels[lowerFull(name)]
	if label ~= nil then
		return label
	end
	if name:match("^%d+$") and knownUserIdDigits(name) then
		return "<UserId>"
	end
	return privacyScrub(name, "<LocalPlayer>", "<OtherPlayer>", "<UserId>", true)
end
local function fullName(instance)
	local ok, name = pcall(instance.GetFullName, instance)
	if not ok then
		return instanceName(instance)
	end
	if #privacy.nameList == 0 and next(privacy.userIds) == nil then
		return name
	end
	local lowered, hit = lowerFull(name), false
	for _, candidate in ipairs(privacy.nameList) do
		if lowered:find(candidate, 1, true) then
			hit = true
			break
		end
	end
	if not hit and not name:find("%d%d%d") then
		return name
	end
	local parts, current, guard = {}, instance, 0
	while current ~= nil and current ~= game and guard < 128 do
		table.insert(parts, 1, instanceName(current))
		current = property(current, "Parent")
		guard += 1
	end
	return table.concat(parts, ".")
end
local function sanitizeUtf8Text(text)
	local okLen, length = pcall(utf8.len, text)
	if not okLen or length == nil then
		text = text:gsub("[^\32-\126\r\n\t]", "?")
	end
	return text
end
-- Attribute string VALUES: strict enum rule, any known name/UserId inside rejects the value.
local function privacyString(value)
	local text = tostring(value or "")
	local okLen, length = pcall(utf8.len, text)
	if not okLen or length == nil or length > 24 then
		return "<string>"
	end
	local _, spaces = text:gsub(" ", "")
	if spaces > 2 or text:find("[^%w_%-%.: ]") or (text:match("^%d+$") and #text >= 6) then
		return "<string>"
	end
	local lowered = lowerFull(text)
	if privacy.labels[lowered] ~= nil then
		return "<string>"
	end
	for _, candidate in ipairs(privacy.nameList) do
		if #candidate >= 3 and lowered:find(candidate, 1, true) then
			return "<string>"
		end
	end
	for digits in text:gmatch("%d+") do
		if knownUserIdDigits(digits) then
			return "<string>"
		end
	end
	return text
end
-- Displayed text (UI, prompts, module snapshots): kept and truncated, but account names and
-- UserIds are replaced (case-insensitive, token or camelCase-embedded, not inside longer words).
local function privacyText(value, maxBytes)
	local text = sanitizeUtf8Text(tostring(value or ""))
	text = text:gsub("[\1\2]", "?")
	text = privacyScrub(text, "<LocalPlayer>", "<OtherPlayer>", "<UserId>")
	if maxBytes and #text > maxBytes then
		local cut = maxBytes - 3
		while cut > 0 and utf8.len(text:sub(1, cut)) == nil do
			cut -= 1
		end
		text = text:sub(1, cut) .. "..."
	end
	return text
end
-- Path-like strings (chunknames, debug sources): same scrub, plus any account segment after Players.
local function privacyPath(value)
	local text = privacyText(value)
	text = text:gsub("(Players[%./])([^%./%s\"']+)", function(prefix, segment)
		if segment == "<LocalPlayer>" or segment == "<OtherPlayer>" then
			return nil
		end
		return prefix .. "<OtherPlayer>"
	end)
	return text
end
-- Script source: identifier-safe replacements so the code still parses.
local function longBracketLevel(text, pos)
	local eq = text:match("^%[(=*)%[", pos)
	if eq == nil then
		return nil
	end
	return #eq
end
-- Collects the literal ranges (string contents and comments) of Luau source; code is never in a range. One linear pass
-- with an explicit stack (no recursion, so interpolation depth is unbounded). A range is { first, last, escapes }.
-- A short string or `--` comment ends at CR or LF; `\z` skips the whitespace after it; unterminated literals run to the end.
local function scanLiterals(text, ranges)
	local size = #text
	local pos, k = 1, 1
	local stack = {} -- open backtick literals: { segmentStart, braceDepthOfTheCurrent{...} }
	local inText = false
	while true do
		if inText then
			local e = text:find("[\\`{]", k)
			if e == nil then
				local frame = stack[#stack]
				table.insert(ranges, { frame[1], size, true })
				return
			end
			local ch = text:sub(e, e)
			if ch == "\\" then
				-- a whole escape is one unit, so `\u{41}` never opens an interpolation
				local kind = text:sub(e + 1, e + 1)
				if kind == "" then
					k = e + 1
				elseif kind == "z" then
					k = text:find("[^ \t\r\n\f\v]", e + 2) or size + 1
				elseif kind == "x" then
					k = e + 2 + (if text:match("^%x%x", e + 2) then 2 else 0)
				elseif kind:match("^%d$") then
					k = e + 1 + #text:match("^%d%d?%d?", e + 1)
				elseif kind == "u" and text:sub(e + 2, e + 2) == "{" then
					k = e + 3 + #text:match("^%x*", e + 3)
					if text:sub(k, k) == "}" then
						k += 1
					end
				elseif kind == "\r" and text:sub(e + 2, e + 2) == "\n" then
					k = e + 3
				else
					k = e + 2
				end
			elseif ch == "`" then
				local frame = table.remove(stack)
				table.insert(ranges, { frame[1], e - 1, true })
				inText = false
				pos = e + 1
			else
				local frame = stack[#stack]
				table.insert(ranges, { frame[1], e - 1, true })
				frame[2] = 0
				inText = false
				pos = e + 1
			end
			continue
		end
		local i = text:find("[%-\"'`%[{}]", pos)
		if i == nil then
			return
		end
		local c = text:sub(i, i)
		if c == "-" then
			if text:sub(i + 1, i + 1) == "-" then
				local level = longBracketLevel(text, i + 2)
				if level ~= nil then
					local startContent = i + 2 + level + 2
					local closeStart, closeEnd = text:find("]" .. string.rep("=", level) .. "]", startContent, true)
					table.insert(ranges, { startContent, if closeStart then closeStart - 1 else size })
					pos = if closeEnd then closeEnd + 1 else size + 1
				else
					local newline = text:find("[\r\n]", i + 2)
					table.insert(ranges, { i + 2, if newline then newline - 1 else size })
					pos = if newline then newline + 1 else size + 1
				end
			else
				pos = i + 1
			end
		elseif c == '"' or c == "'" then
			local j, stop = i + 1, nil
			while true do
				local e = text:find("[\\\r\n" .. c .. "]", j)
				if e == nil then
					stop = size + 1
					break
				end
				if text:sub(e, e) == "\\" then
					if text:sub(e + 1, e + 1) == "z" then
						-- `\z` skips all following whitespace, newlines included
						j = text:find("[^ \t\r\n\f\v]", e + 2) or size + 1
					else
						-- a backslash plus CR, LF or CRLF is one escaped newline and stays inside the literal
						j = if text:sub(e + 1, e + 2) == "\r\n" then e + 3 else e + 2
					end
				else
					stop = e
					break
				end
			end
			table.insert(ranges, { i + 1, stop - 1, true })
			pos = stop + 1
		elseif c == "[" then
			local level = longBracketLevel(text, i)
			if level ~= nil then
				local startContent = i + level + 2
				local closeStart, closeEnd = text:find("]" .. string.rep("=", level) .. "]", startContent, true)
				table.insert(ranges, { startContent, if closeStart then closeStart - 1 else size })
				pos = if closeEnd then closeEnd + 1 else size + 1
			else
				pos = i + 1
			end
		elseif c == "`" then
			table.insert(stack, { i + 1, 0 })
			inText = true
			k = i + 1
		elseif c == "{" then
			if #stack > 0 then
				stack[#stack][2] += 1
			end
			pos = i + 1
		else
			if #stack > 0 then
				local frame = stack[#stack]
				if frame[2] == 0 then
					-- the interpolation ends: backtick text resumes
					frame[1] = i + 1
					k = i + 1
					inText = true
				else
					frame[2] -= 1
				end
			end
			pos = i + 1
		end
	end
end
-- Escaped string literals (mirror of `_scrub_escaped_literal` in privacy.py): the body is decoded to its runtime value, every
-- decoded byte remembers the source span it came from, identities are matched in the VALUE (as UTF-8 bytes; escape bytes
-- that are not valid UTF-8 never match) with the plain-text boundary rules, and each match replaces the whole source span of its bytes with the label. Other escapes stay byte-for-byte.
local simpleEscapes = { n = "\n", t = "\t", r = "\r", a = "\a", b = "\b", f = "\f", v = "\v" }
local NO_CHAR = "\255" -- an invalid escape decodes to a byte that is never valid UTF-8; raw escape bytes stay bytes
local function decodeLiteral(src)
	local parts, lo, hi, n = {}, {}, {}, 0
	local size, pos, count = #src, 1, 0
	while pos <= size do
		local e = src:find("\\", pos, true)
		local stop = if e then e - 1 else size
		if stop >= pos then
			table.insert(parts, src:sub(pos, stop))
			for k = pos, stop do
				n += 1
				lo[n], hi[n] = k, k
			end
		end
		if e == nil then
			break
		end
		count += 1
		if count % 256 == 0 then
			privacyMaybeYield()
		end
		local kind = src:sub(e + 1, e + 1)
		local last, value = e + 1, NO_CHAR -- last byte of the escape, decoded bytes (nil: none)
		if kind == "" then
			last = e
		elseif kind == "z" then
			last = (src:find("[^ \t\r\n\f\v]", e + 2) or size + 1) - 1
			value = nil
		elseif kind == "x" then
			local hex = src:match("^%x%x", e + 2)
			if hex ~= nil then
				last = e + 3
				value = string.char(tonumber(hex, 16))
			end
		elseif kind:match("^%d$") then
			local digits = src:match("^%d%d?%d?", e + 1)
			last = e + #digits
			local code = tonumber(digits)
			if code < 256 then
				value = string.char(code)
			end
		elseif kind == "u" and src:sub(e + 2, e + 2) == "{" then
			local digits = src:match("^%x*", e + 3)
			last = e + 2 + #digits
			if src:sub(last + 1, last + 1) == "}" then
				last += 1
			end
			local code = if #digits > 0 then tonumber(digits, 16) else -1
			if code >= 0 and code <= 0x10FFFF and not (code >= 0xD800 and code <= 0xDFFF) then
				value = utf8.char(code)
			end
		elseif kind == "\r" then
			value = "\n"
			if src:sub(e + 2, e + 2) == "\n" then
				last = e + 2
			end
		else
			value = simpleEscapes[kind] or kind
		end
		if value ~= nil then
			table.insert(parts, value)
			for _ = 1, #value do
				n += 1
				lo[n], hi[n] = e, last
			end
		end
		pos = last + 1
	end
	return table.concat(parts), lo, hi
end
-- `text` with every { first, last } span overwritten by `fill` bytes (same length, so offsets are kept).
local function blankSpans(text, spans, fill)
	table.sort(spans, function(a, b)
		return a[1] < b[1]
	end)
	local out, cursor = {}, 1
	for _, span in ipairs(spans) do
		if span[1] >= cursor then
			table.insert(out, text:sub(cursor, span[1] - 1))
			table.insert(out, string.rep(fill, span[2] - span[1] + 1))
			cursor = span[2] + 1
		end
	end
	table.insert(out, text:sub(cursor))
	return table.concat(out)
end
-- Identity matches in a decoded value as sorted { first, last, label }: names (longest first), then known UserIds seen
-- with the names already masked.
local function matchSpans(text)
	local spans = {}
	local matcher = privacyMatcher()
	if #matcher > 0 then
		local working = text
		local lowered = lowerFull(working)
		for _, m in ipairs(matcher) do
			local pos, cursor, out = 1, 1, nil
			while true do
				local i, j = findIdentity(lowered, m, pos)
				if not i then
					break
				end
				if tokenBoundary(working, i, j, m.short, false) then
					out = out or {}
					table.insert(out, working:sub(cursor, i - 1))
					table.insert(out, string.rep("\1", j - i + 1))
					table.insert(spans, { i, j, if m.isLocal then "LocalPlayer" else "OtherPlayer" })
					cursor, pos = j + 1, j + 1
				else
					pos = i + 1
				end
				privacyMaybeYield()
			end
			if out ~= nil then
				table.insert(out, working:sub(cursor))
				working = table.concat(out)
				lowered = lowerFull(working)
			end
		end
	end
	if next(privacy.userIds) ~= nil and text:find("%d") then
		local masked = if #spans > 0 then blankSpans(text, spans, "x") else text
		local pos = 1
		while true do
			local i, j = masked:find("%d+", pos)
			if not i then
				break
			end
			if j - i < 15 and knownUserIdDigits(masked:sub(i, j)) and userIdRunBounded(masked, i, j, false) then
				table.insert(spans, { i, j, "UserId" })
			end
			pos = j + 1
			privacyMaybeYield()
		end
	end
	table.sort(spans, function(a, b)
		return a[1] < b[1]
	end)
	return spans
end
local function scrubEscapedLiteral(src)
	local decoded, lo, hi = decodeLiteral(src)
	local spans = matchSpans(decoded)
	if #spans == 0 then
		return src
	end
	local out, cursor = {}, 1
	for _, span in ipairs(spans) do
		local first, last = lo[span[1]], hi[span[2]]
		if first >= cursor then -- two matches inside one escape: the first label covers both
			table.insert(out, src:sub(cursor, first - 1))
			table.insert(out, span[3])
			cursor = last + 1
		end
	end
	table.insert(out, src:sub(cursor))
	return table.concat(out)
end
local function sourceMayContainIdentity(text)
	local lowered = lowerFull(text)
	for _, m in ipairs(privacyMatcher()) do
		if findIdentity(lowered, m, 1) then
			return true
		end
	end
	for id in pairs(privacy.userIds) do
		if id >= 100 and text:find(string.format("%.0f", id), 1, true) then
			return true
		end
	end
	return false
end
-- Script source: names and known UserIds are replaced ONLY inside string literals and comments (plain,
-- long-bracket and interpolated strings). Code identifiers and keywords are never touched, so the output
-- parses wherever the input did; replacements are identifier-safe words.
local function privacySource(text)
	if type(text) ~= "string" or (#privacy.nameList == 0 and next(privacy.userIds) == nil) then
		return text
	end
	if not sourceMayContainIdentity(text) and not text:find("\\", 1, true) then -- an escape can spell an identity
		return text
	end
	local ranges = {}
	scanLiterals(text, ranges)
	-- O(R log R) in the number of literals R, within the O(N log N) budget of AGENTS.md; do not replace.
	table.sort(ranges, function(a, b)
		return a[1] < b[1]
	end)
	local out, cursor = {}, 1
	for _, range in ipairs(ranges) do
		local first, last = range[1], range[2]
		if first >= cursor and last >= first then
			table.insert(out, text:sub(cursor, first - 1))
			local body = text:sub(first, last)
			if range[3] == true and body:find("\\", 1, true) then
				table.insert(out, scrubEscapedLiteral(body))
			else
				table.insert(out, privacyScrub(body, "LocalPlayer", "OtherPlayer", "UserId", false, false))
			end
			cursor = last + 1
		end
	end
	table.insert(out, text:sub(cursor))
	return table.concat(out)
end
-- The in-game decompiler emits `p: function` / `p: function?`, which Luau rejects as a type annotation. In code spans
-- only (never strings, long strings, backtick text or comments), `: function` that is not followed by `(` becomes
-- `: (...any) -> ...any` (`function?` becomes `((...any) -> ...any)?`). One linear pass; returns the text and the count.
local FUNCTION_TYPE = "(...any) -> ...any"
local function fixFunctionTypeAnnotations(text)
	if type(text) ~= "string" or not text:find(":%s*function") then
		return text, 0
	end
	local ranges = {}
	scanLiterals(text, ranges)
	table.sort(ranges, function(a, b)
		return a[1] < b[1]
	end)
	local out, cursor, fixes = {}, 1, 0
	local function fixCode(first, last)
		if last < first then
			return
		end
		local code = text:sub(first, last)
		if not code:find(":%s*function") then
			table.insert(out, code)
			return
		end
		local pos, copied = 1, 1
		while true do
			local _, e = code:find(":%s*function", pos)
			if e == nil then
				break
			end
			pos = e + 1
			if not code:find("^[%w_]", e + 1) then
				local nextAt = code:find("[^%s]", e + 1)
				if nextAt == nil or code:sub(nextAt, nextAt) ~= "(" then
					table.insert(out, code:sub(copied, e - 8))
					if code:sub(e + 1, e + 1) == "?" then
						table.insert(out, "(" .. FUNCTION_TYPE .. ")?")
						pos = e + 2
					else
						table.insert(out, FUNCTION_TYPE)
					end
					copied = pos
					fixes += 1
				end
			end
		end
		table.insert(out, code:sub(copied))
		privacyMaybeYield()
	end
	for _, range in ipairs(ranges) do
		local first, last = range[1], range[2]
		if first >= cursor and last >= first then
			fixCode(cursor, first - 1)
			table.insert(out, text:sub(first, last))
			cursor = last + 1
		end
	end
	fixCode(cursor, #text)
	if fixes == 0 then
		return text, 0
	end
	return table.concat(out), fixes
end
-- Table keys and similar identifiers: Player instances map to their label, strings go through privacyText.
local function privacyKeyText(key, maxBytes)
	if typeof(key) == "Instance" then
		return privacyText(instanceName(key), maxBytes)
	end
	return privacyText(tostring(key), maxBytes)
end
local function privacyKeyDropped(key)
	local lower = key:lower()
	return lower == "displayname" or lower == "name" or lower:sub(1, 5) == "owner"
end
local idKeyPrefixes = { "emptied", "owned", "claimed", "killed", "target", "player", "user" }
-- Returns the exported key name, or nil when the key must not be exported. A digit run is masked only when
-- it is a known UserId or the key is a player-action prefix (any case, optional `_`/`-`) plus 6-12 digits.
local function privacyKey(key)
	if type(key) ~= "string" or privacyKeyDropped(key) then
		return nil
	end
	-- Player names first, then known UserIds, then the unknown-id prefix rule.
	local cleaned = privacyText(key)
	local lowered = cleaned:lower()
	for _, prefix in ipairs(idKeyPrefixes) do
		local separator, digits = lowered:match("^" .. prefix .. "([_%-]?)(%d+)$")
		if digits ~= nil and #digits >= 6 and #digits <= 12 then
			cleaned = cleaned:sub(1, #prefix + #separator) .. "<UserId>"
			break
		end
	end
	return cleaned
end
local nonUserIdSuffixes = {
	"placeid",
	"gameid",
	"assetid",
	"productid",
	"universeid",
	"groupid",
	"badgeid",
	"passid",
	"meshid",
	"textureid",
	"imageid",
	"soundid",
	"animationid",
	"decalid",
	"templateid",
	"itemid",
	"bundleid",
	"jobid",
	"serverid",
}
-- Id-holder keys: Owner*, *UserId, *PlayerId, *OwnerId. WeaponId, MusicId, a bare Id etc. are game ids.
local function idLikeKey(key)
	if type(key) ~= "string" then
		return false
	end
	local lower = key:lower()
	for _, suffix in ipairs(nonUserIdSuffixes) do
		if lower:sub(-#suffix) == suffix then
			return false
		end
	end
	return lower:sub(1, 5) == "owner"
		or lower:sub(-6) == "userid"
		or lower:sub(-8) == "playerid"
		or lower:sub(-7) == "ownerid"
end
local function privacyNumber(value, key)
	if knownUserId(value) then
		return "<UserId>"
	end
	if value == value and value ~= math.huge and value ~= -math.huge and value == math.floor(value) then
		local digits = #string.format("%.0f", math.abs(value))
		if digits >= 6 and digits <= 12 and idLikeKey(key) then
			return "<UserId>"
		end
	end
	if value ~= value or value == math.huge or value == -math.huge then
		return tostring(value)
	end
	return value
end
local function privacyNum(n)
	if knownUserId(n) then
		return "<UserId>"
	end
	if n ~= n or n == math.huge or n == -math.huge then
		return tostring(n)
	end
	if n == 0 then
		return "0"
	end
	if math.abs(n) >= 10000 then
		return string.format("%.0f", n)
	end
	return string.format("%.4g", n)
end
local function privacyStruct(value, kind)
	local ok, text = pcall(function()
		if kind == "Vector2" then
			return ("Vector2(%s, %s)"):format(privacyNum(value.X), privacyNum(value.Y))
		elseif kind == "Vector3" then
			return ("Vector3(%s, %s, %s)"):format(privacyNum(value.X), privacyNum(value.Y), privacyNum(value.Z))
		elseif kind == "NumberRange" then
			return ("NumberRange(%s, %s)"):format(privacyNum(value.Min), privacyNum(value.Max))
		elseif kind == "Color3" then
			return ("Color3(%d, %d, %d)"):format(
				math.floor(value.R * 255 + 0.5),
				math.floor(value.G * 255 + 0.5),
				math.floor(value.B * 255 + 0.5)
			)
		elseif kind == "UDim2" then
			return ("UDim2(%s, %s, %s, %s)"):format(
				privacyNum(value.X.Scale),
				privacyNum(value.X.Offset),
				privacyNum(value.Y.Scale),
				privacyNum(value.Y.Offset)
			)
		elseif kind == "CFrame" then
			local position = value.Position
			local head = ("%s, %s, %s"):format(privacyNum(position.X), privacyNum(position.Y), privacyNum(position.Z))
			local okRot, rx, ry, rz = pcall(function()
				return value:ToEulerAnglesXYZ()
			end)
			if okRot and type(rx) == "number" and type(ry) == "number" and type(rz) == "number" then
				return ("CFrame(%s, %s, %s, %s)"):format(head, privacyNum(rx), privacyNum(ry), privacyNum(rz))
			end
			return ("CFrame(%s)"):format(head)
		elseif kind == "EnumItem" then
			return tostring(value)
		end
		return nil
	end)
	if ok and type(text) == "string" then
		return text
	end
	return nil
end
-- The single preview path for attribute values, ValueBase values and UI text.
local function privacyPreview(value, key)
	local kind = typeof(value)
	if kind == "boolean" then
		return value
	elseif kind == "number" then
		return privacyNumber(value, key)
	elseif kind == "string" then
		return privacyString(value)
	end
	return privacyStruct(value, kind) or kind
end
-- PRIVACY-END
-- Identify Roblox-owned roots by reference, never by a game folder's name.
-- CoreGui may also contain executor/game UI, so preserve its other branches.
local systemRoots = {}
do
	local ok, core = pcall(game.GetService, game, "CorePackages")
	if ok and property(core, "ClassName") == "CorePackages" then
		table.insert(systemRoots, core)
	end
	local found, gui = pcall(game.GetService, game, "CoreGui")
	if found and property(gui, "ClassName") == "CoreGui" then
		local listed, children = pcall(gui.GetChildren, gui)
		if listed and type(children) == "table" then
			local names = { RobloxGui = true, RobloxPromptGui = true, RobloxLoadingGui = true }
			for _, child in ipairs(children) do
				if names[property(child, "Name")] then
					table.insert(systemRoots, child)
				end
			end
		end
	end
end
local function failureText(value)
	if type(value) ~= "string" then
		return false
	end
	local matched = false
	local comments = 0
	for line in (value .. "\n"):gmatch("([^\r\n]*)\r?\n") do
		local trimmed = line:match("^%s*(.-)%s*$") or ""
		if trimmed ~= "" then
			if trimmed:sub(1, 2) == "--" then
				comments += 1
				if comments <= 12 then
					local lower = string.lower(trimmed:sub(1, 256))
					if
						lower:match("^%-%-.*failed to decompile")
						or lower:match("^%-%-.*decompilation failed")
						or lower:match("^%-%-.*deserialization failed")
						or lower:match("^%-%-.*decompiler error")
						or lower:match("^%-%-.*empty bytecode")
						or lower:match("^%-%-.*https://lua%.expert/")
					then
						matched = true
					end
				end
			else
				return false
			end
		end
	end
	return matched
end
local function validUtf8(value)
	local ok, length = pcall(utf8.len, value)
	return ok and length ~= nil
end
local function safeJsonString(value, maxBytes)
	local text = tostring(value or "")
	if maxBytes and #text > maxBytes then
		local cut = maxBytes - 3
		if cut < 1 then
			cut = 1
		end
		while cut > 0 and not validUtf8(text:sub(1, cut)) do
			cut -= 1
		end
		text = text:sub(1, cut) .. "..."
	end
	if not validUtf8(text) then
		text = text:gsub("[^\32-\126\r\n\t]", "?")
	end
	return text
end
local function safeJsonNumber(value)
	if type(value) ~= "number" then
		return nil
	end
	if value ~= value or value == math.huge or value == -math.huge then
		return tostring(value)
	end
	return value
end
local function sanitizeForJson(value, depth, seenTables)
	local kind = type(value)
	if kind == "nil" or kind == "boolean" then
		return value
	elseif kind == "number" then
		return safeJsonNumber(value)
	elseif kind == "string" then
		return safeJsonString(value)
	elseif kind ~= "table" then
		return safeJsonString(typeof(value))
	end
	local currentDepth = depth or 0
	if currentDepth > 12 then
		return "<max-depth>"
	end
	local seen = seenTables or {}
	if seen[value] then
		return "<cycle>"
	end
	seen[value] = true
	local count = 0
	local maxInt = 0
	local isArray = true
	for k in pairs(value) do
		count += 1
		if type(k) == "number" and k >= 1 and math.floor(k) == k then
			if k > maxInt then
				maxInt = k
			end
		else
			isArray = false
		end
	end
	local out = {}
	if isArray and count == maxInt then
		for i = 1, count do
			local cleaned = sanitizeForJson(value[i], currentDepth + 1, seen)
			table.insert(out, if cleaned == nil then "" else cleaned)
		end
	else
		for k, v in pairs(value) do
			local keyStr = safeJsonString(k)
			local cleaned = sanitizeForJson(v, currentDepth + 1, seen)
			if cleaned ~= nil then
				out[keyStr] = cleaned
			end
		end
	end
	seen[value] = nil
	return out
end
local function encodeJsonSafe(value)
	local startedAt = os.clock()
	local ok, encoded = pcall(HttpService.JSONEncode, HttpService, value)
	if not (ok and type(encoded) == "string") then
		encoded = HttpService:JSONEncode(sanitizeForJson(value, 0, {}))
	end
	addStep("serialize", startedAt)
	return encoded
end
local function arrayJson(items)
	local encoded = {}
	for _, item in ipairs(items) do
		table.insert(encoded, encodeJsonSafe(item))
	end
	return "[" .. table.concat(encoded, ",") .. "]"
end
local uiStatus, uiProgress, setBusy, uiFallback
local function status(message, ratio)
	print("[AHL Exporter] " .. message)
	if uiStatus then
		uiStatus.Text = message
	end
	if uiProgress and ratio then
		uiProgress.Size = UDim2.new(math.clamp(ratio, 0, 1), 0, 1, 0)
	end
end
local function collect(outputDirectory)
	privacyReset()
	local scripts, remotes, seen = {}, {}, {}
	local systemMemo, excludedScripts, excludedRemotes = {}, 0, 0
	local rootSet = {}
	for _, root in ipairs(systemRoots) do
		rootSet[root] = true
	end
	local function systemInstance(instance)
		local chain, visited, current = {}, {}, instance
		while current and current ~= game and systemMemo[current] == nil and not rootSet[current] do
			if visited[current] then
				return false
			end
			visited[current] = true
			table.insert(chain, current)
			current = property(current, "Parent")
		end
		local excluded = current ~= nil and (rootSet[current] == true or systemMemo[current] == true)
		for _, object in ipairs(chain) do
			systemMemo[object] = excluded
		end
		return excluded
	end
	local function add(instance)
		if seen[instance] then
			return false
		end
		seen[instance] = true
		if CONFIG.Root ~= game and instance ~= CONFIG.Root then
			local ok, included = pcall(instance.IsDescendantOf, instance, CONFIG.Root)
			if not ok or not included then
				return false
			end
		end
		local class = property(instance, "ClassName")
		if systemInstance(instance) then
			if scriptClasses[class] then
				excludedScripts += 1
			elseif remoteClasses[class] then
				excludedRemotes += 1
			end
			return false
		end
		if scriptClasses[class] then
			table.insert(scripts, instance)
		elseif remoteClasses[class] then
			table.insert(remotes, instance)
		end
		return true
	end
	status("Scanning game scripts and remotes; excluding Roblox system libraries", 0)
	local ok, descendants = pcall(CONFIG.Root.GetDescendants, CONFIG.Root)
	if not ok or type(descendants) ~= "table" then
		error("Cannot enumerate game:GetDescendants(): " .. tostring(descendants))
	end
	add(CONFIG.Root)
	for i, instance in ipairs(descendants) do
		add(instance)
		if i % 1000 == 0 then
			privacyYield()
		end
	end
	for _, name in ipairs({ "getscripts", "getnilinstances" }) do
		if available(api[name]) then
			local listed, values = pcall(api[name])
			if listed and type(values) == "table" then
				for index, instance in ipairs(values) do
					-- A nil-parented container can own scripts/remotes that are
					-- absent from game:GetDescendants() and the returned API list.
					if instance ~= game and not seen[instance] and add(instance) then
						local listedChildren, children = pcall(instance.GetDescendants, instance)
						if listedChildren and type(children) == "table" then
							for childIndex, child in ipairs(children) do
								add(child)
								if childIndex % 1000 == 0 then
									privacyYield()
								end
							end
						end
					end
					if index % 1000 == 0 then
						privacyYield()
					end
				end
			else
				warn("[AHL Exporter] " .. name .. " failed; using visible inventory")
			end
		end
	end
	local sortNames = {}
	for index, instance in ipairs(scripts) do
		sortNames[instance] = fullName(instance)
		if index % 1000 == 0 then
			privacyYield()
		end
	end
	table.sort(scripts, function(a, b)
		return sortNames[a] < sortNames[b]
	end)
	local nodes, nodeByInstance = {}, {}
	local function hierarchyNode(instance)
		if instance == nil or instance == game then
			return nil
		end
		local chain, visited, current = {}, {}, instance
		while current and current ~= game and not nodeByInstance[current] do
			if visited[current] then
				error("Instance ancestry cycle")
			end
			visited[current] = true
			table.insert(chain, current)
			if #chain > 128 then
				error("Instance ancestry exceeds 128 levels")
			end
			current = property(current, "Parent")
		end
		local parent = current and nodeByInstance[current]
		for i = #chain, 1, -1 do
			local object = chain[i]
			local node = {
				id = ("n%06d"):format(#nodes + 1),
				parentId = parent and parent.id or nil,
				name = instanceName(object),
				className = tostring(property(object, "ClassName") or "Folder"),
			}
			table.insert(nodes, node)
			nodeByInstance[object] = node
			parent = node
		end
		return nodeByInstance[instance]
	end
	local remoteRecords = {}
	for _, instance in ipairs(remotes) do
		local node = hierarchyNode(instance)
		table.insert(
			remoteRecords,
			{ nodeId = node.id, name = node.name, className = node.className, robloxPath = fullName(instance) }
		)
	end
	resetTimers()
	local stats = {
		discovered = #scripts,
		decompiled = 0,
		readable = 0,
		duplicate = 0,
		failed = 0,
		-- Legacy failed remains the total number of scripts without exported source.
		sourceUnavailable = 0,
		decompileFailed = 0,
		invalidSource = 0,
		uniqueSources = 0,
		-- readable = real Script.Source only; closure-fallback stubs are counted separately.
		closureFallback = 0,
		cacheHits = 0,
		-- Sources taken from an earlier run's file by bytecode hash (ReuseSources); also counted in decompiled.
		reusedSources = 0,
		-- `: function` annotations the decompiler emitted that were rewritten to a valid function type.
		typeAnnotationFixes = 0,
		-- Parse check (loadstring compile, never executed), counted per script that has source.
		parseChecked = 0,
		parseFailed = 0,
		parseUnchecked = 0,
		parseCheck = "disabled",
		degradeEpisodes = 0,
		degradedSkipped = 0,
		probeAttempts = 0,
		probeRecoveries = 0,
		probeEvery = CONFIG.ProbeEvery,
		missingGroups = {},
		bytes = { bytecode = 0, source = 0 },
		timing = stepMs,
		timingCalls = stepCalls,
		bytecodeDumped = 0,
		bytecodeAttached = 0,
		decompileMode = CONFIG.DecompileMode,
		degradedToBytecode = false,
		frameBudgetMs = CONFIG.FrameBudgetMs,
		cooldownSeconds = CONFIG.CooldownSeconds,
		excludedSystemScripts = excludedScripts,
		excludedSystemRemotes = excludedRemotes,
	}
	local bytecodeDirReady = false
	local bytecodeDirFailed = false
	local dumpedBytecodeByKey = {}
	local bytecodeSubdir = if outputDirectory
		then "bytecode"
		else (CONFIG.OutputRoot:match("([^/\\]+)$") or "export") .. "_bytecode"
	local bytecodeParent = if outputDirectory then outputDirectory else CONFIG.OutputRoot:match("^(.*)[/\\][^/\\]+$")
	local function sanitizeKey(value)
		local cleaned = tostring(value):gsub("[^%w_%-]", "_")
		if #cleaned == 0 then
			return "script"
		end
		return cleaned:sub(1, 64)
	end
	local function ensureBytecodeDir()
		if bytecodeDirReady then
			return true
		end
		if bytecodeDirFailed or not available(api.makefolder) then
			return false
		end
		if not outputDirectory and CONFIG.DecompileMode ~= "bytecode" then
			return false
		end
		local dirPath = if bytecodeParent and #bytecodeParent > 0
			then (bytecodeParent .. "/" .. bytecodeSubdir)
			else bytecodeSubdir
		local ok, result = pcall(api.makefolder, dirPath)
		if ok and result ~= false then
			bytecodeDirReady = true
			return true
		end
		bytecodeDirFailed = true
		return false
	end
	local function saveBytecode(bytecode, cacheKey)
		if type(bytecode) ~= "string" or #bytecode == 0 then
			return nil
		end
		if not ensureBytecodeDir() then
			return nil
		end
		local safeKey = sanitizeKey(cacheKey)
		local relative = bytecodeSubdir .. "/" .. safeKey .. ".bin"
		if not dumpedBytecodeByKey[safeKey] then
			local fullPath = if bytecodeParent and #bytecodeParent > 0
				then (bytecodeParent .. "/" .. relative)
				else relative
			local ok = pcall(api.writefile, fullPath, bytecode)
			if not ok then
				return nil
			end
			dumpedBytecodeByKey[safeKey] = relative
			stats.bytecodeDumped += 1
		end
		return dumpedBytecodeByKey[safeKey]
	end
	-- REUSE-BEGIN
	-- Earlier runs of this place, read-only except the exporter's own cache folder (written privacy-scrubbed).
	local reuseDirs = {
		CONFIG.SourceCacheRoot,
		"potassium_native_decompile_" .. tostring(game.PlaceId) .. "/sources",
		"AHL Live/" .. tostring(game.PlaceId) .. "/sources",
	}
	local reuseCacheReady = false
	local function reusableHash(hash)
		return type(hash) == "string" and string.match(hash, "^[%w_%-]+$") ~= nil
	end
	local function readReusedSource(hash)
		if not CONFIG.ReuseSources or not reusableHash(hash) or type(api.readfile) ~= "function" then
			return nil
		end
		for _, dir in ipairs(reuseDirs) do
			local ok, text = pcall(api.readfile, dir .. "/" .. hash .. ".luau")
			if ok and type(text) == "string" and #text > 0 and not failureText(text) and validUtf8(text) then
				return text
			end
		end
		return nil
	end
	local function writeReusedSource(hash, text)
		if not CONFIG.ReuseSources or not reusableHash(hash) or type(api.writefile) ~= "function" then
			return
		end
		if not reuseCacheReady then
			-- makefolder may throw when the folder already exists; a failed write below is ignored too.
			if type(api.makefolder) == "function" then
				pcall(api.makefolder, CONFIG.SourceCacheRoot)
			end
			reuseCacheReady = true
		end
		pcall(api.writefile, CONFIG.SourceCacheRoot .. "/" .. hash .. ".luau", text)
	end
	-- REUSE-END
	local explicitBytecode = CONFIG.DecompileMode == "bytecode"
	-- Auto-degrade: a sliding window of the last 40 native attempts (non-empty bytecode only).
	-- Enter when consecutive failures >= DegradeAfterFailures and window failure rate >= 0.75;
	-- while degraded, one probe per ProbeEvery eligible scripts; a successful probe exits.
	local degradeEnabled = CONFIG.DecompileMode == "auto" and outputDirectory ~= nil
	local degraded = false
	local consecutiveBytecodeFailures = 0
	local eligibleWhileDegraded = 0
	local WINDOW_SIZE = 40
	local windowFails, windowPos, windowCount, windowFailSum = {}, 0, 0, 0
	local function windowReset()
		table.clear(windowFails)
		windowPos, windowCount, windowFailSum = 0, 0, 0
	end
	local function windowPush(failedAttempt)
		local slot = windowPos % WINDOW_SIZE + 1
		if windowCount == WINDOW_SIZE then
			windowFailSum -= windowFails[slot]
		else
			windowCount += 1
		end
		local value = if failedAttempt then 1 else 0
		windowFails[slot] = value
		windowFailSum += value
		windowPos = slot
	end
	local function recordNativeAttempt(success)
		windowPush(not success)
		if success then
			consecutiveBytecodeFailures = 0
			if degraded then
				degraded = false
				eligibleWhileDegraded = 0
				windowReset()
				windowPush(false)
				stats.probeRecoveries += 1
				warn("[AHL Exporter] Probe decompile succeeded; leaving bytecode-only degraded mode.")
			end
		else
			consecutiveBytecodeFailures += 1
			if
				not degraded
				and consecutiveBytecodeFailures >= CONFIG.DegradeAfterFailures
				and windowFailSum / windowCount >= 0.75
			then
				degraded = true
				eligibleWhileDegraded = 0
				stats.degradedToBytecode = true
				stats.degradeEpisodes += 1
				warn(
					("[AHL Exporter] Native decompile failed %d times in a row (%d/%d recent); degrading to fast bytecode dump for offline Tovek, probing every %d scripts."):format(
						consecutiveBytecodeFailures,
						windowFailSum,
						windowCount,
						CONFIG.ProbeEvery
					)
				)
			end
		end
	end
	local parseEnabled = CONFIG.ParseCheck and available(api.loadstring)
	local parseThrows = 0
	local parseState, parseErrors = {}, {}
	stats.parseCheck = if not CONFIG.ParseCheck
		then "disabled"
		elseif available(api.loadstring) then "loadstring"
		else "unavailable"
	status(
		("Found %d game scripts, %d remotes; excluded %d Roblox system scripts"):format(
			#scripts,
			#remotes,
			excludedScripts
		),
		0
	)
	local sources, sourceByText, hashCache, records = {}, {}, {}, {}
	local clock = os.clock
	local loopStart = clock()
	local frameStart = loopStart
	for index, instance in ipairs(scripts) do
		local node = hierarchyNode(instance)
		local props = {}
		if node.className == "Script" or node.className == "LocalScript" then
			local disabled = property(instance, "Disabled")
			if type(disabled) == "boolean" then
				props.Disabled = disabled
			end
		end
		if node.className == "Script" then
			local context = property(instance, "RunContext")
			local value = type(context) == "number" and context or (context and property(context, "Value"))
			if value ~= nil then
				props.RunContext = ({ [0] = "Legacy", [1] = "Server", [2] = "Client", [3] = "Plugin" })[value]
			end
		end
		if next(props) then
			node.properties = props
		end
		local serverish = node.className == "Script"
			and (props.RunContext == nil or props.RunContext == "Legacy" or props.RunContext == "Server")
		local hash
		if available(api.getscripthash) then
			local startedAt = clock()
			local hashed, value = pcall(api.getscripthash, instance)
			addStep("hash", startedAt)
			if hashed and type(value) == "string" and #value > 0 then
				hash = value
			end
		end
		local source, reason, method, sourceStatus, originalMethod, missingGroup
		local rawBytecode, bytecodeFetched = nil, false
		local function fetchBytecode()
			if bytecodeFetched then
				return rawBytecode
			end
			bytecodeFetched = true
			if available(api.getscriptbytecode) then
				local startedAt = clock()
				local fetched, bytecode = pcall(api.getscriptbytecode, instance)
				addStep("bytecodeFetch", startedAt)
				if fetched and type(bytecode) == "string" then
					rawBytecode = bytecode
					stats.bytes.bytecode += #bytecode
				end
			end
			return rawBytecode
		end
		local cached = if hash then hashCache[hash] else nil
		if cached then
			source = cached.source
			method = "cached"
			originalMethod = cached.method
			stats.cacheHits += 1
		else
			local startedAt = clock()
			local value = property(instance, "Source")
			addStep("sourceRead", startedAt)
			-- Replicated Script.Source can be readable but stripped to "".
			-- A successful property read alone must not claim code recovery.
			local reused = if type(value) == "string" and #value > 0 then nil else readReusedSource(hash)
			if type(value) == "string" and #value > 0 then
				source = value
				method = "readable"
			elseif reused then
				source = reused
				method = "decompiled"
				stats.reusedSources += 1
				node.reused = true
			elseif explicitBytecode then
				local bytecode = fetchBytecode()
				if type(bytecode) == "string" and #bytecode == 0 then
					reason = "Empty bytecode; no verifiable Source available"
					sourceStatus = "unavailable"
					missingGroup = "empty_bytecode"
				elseif type(bytecode) == "string" then
					reason = "Skipped in-game decompile (bytecode-only mode for offline Tovek)"
					sourceStatus = "decompile_failed"
					missingGroup = "bytecode_only_skipped"
				else
					reason = "Source inaccessible and getscriptbytecode unavailable"
					sourceStatus = "unavailable"
					missingGroup = "no_getscriptbytecode"
				end
			elseif available(api.decompile) then
				local bytecode = fetchBytecode()
				local hasBytecode = type(bytecode) == "string" and #bytecode > 0
				if type(bytecode) == "string" and #bytecode == 0 then
					reason = "Empty bytecode; no verifiable Source available"
					sourceStatus = "unavailable"
					missingGroup = "empty_bytecode"
				else
					local attempt = true
					if degraded then
						if hasBytecode then
							eligibleWhileDegraded += 1
							if eligibleWhileDegraded % CONFIG.ProbeEvery == 0 then
								stats.probeAttempts += 1
							else
								attempt = false
							end
						else
							attempt = false
						end
					end
					if attempt then
						local decompileStart = clock()
						local decoded, result = pcall(api.decompile, instance)
						addStep("decompile", decompileStart)
						if decoded and type(result) == "string" and #result > 0 and not failureText(result) then
							source = result
							method = "decompiled"
							if degradeEnabled and hasBytecode then
								recordNativeAttempt(true)
							end
						else
							reason = privacyPath(tostring(result))
							sourceStatus = "decompile_failed"
							missingGroup = "decompile_error"
							if degradeEnabled and hasBytecode then
								recordNativeAttempt(false)
							end
						end
						if CONFIG.CooldownSeconds > 0 then
							local waitStart = clock()
							task.wait(CONFIG.CooldownSeconds)
							addStep("yieldWait", waitStart)
						end
					else
						stats.degradedSkipped += 1
						if hasBytecode then
							reason =
								"Skipped in-game decompile after repeated native failures (bytecode saved for offline Tovek)"
							sourceStatus = "decompile_failed"
							missingGroup = "bytecode_only_skipped"
						else
							reason = "Source inaccessible and getscriptbytecode unavailable"
							sourceStatus = "unavailable"
							missingGroup = "no_getscriptbytecode"
						end
					end
				end
			else
				sourceStatus = "unavailable"
				missingGroup = "empty_source_no_decompiler"
				reason =
					"Source inaccessible or empty: provide executor decompile (not a UNC/sUNC standard) or nonempty Script.Source"
			end
			if source and hash then
				hashCache[hash] = { source = source, method = method }
			end
		end
		if source and not cached then
			local startedAt = clock()
			local valid = validUtf8(source)
			addStep("utf8Check", startedAt)
			if not valid then
				source = nil
				reason = "Returned source is not valid UTF-8"
				sourceStatus = "invalid_source"
				missingGroup = "invalid_utf8"
				if hash then
					hashCache[hash] = nil
				end
			end
		end
		if not source and sourceStatus == "unavailable" and serverish then
			missingGroup = "server_script_no_client_bytecode"
		end
		local attachedBytecodePath
		if (not source and CONFIG.DumpBytecodeOnFailure) or CONFIG.DumpBytecodeAlways then
			local bytecode = fetchBytecode()
			if type(bytecode) == "string" and #bytecode > 0 then
				local cacheKey = hash or node.id
				attachedBytecodePath = saveBytecode(bytecode, cacheKey)
				if attachedBytecodePath then
					node.bytecodeFile = attachedBytecodePath
					node.bytecodeHash = hash or node.id
					node.bytecodeRobloxEncoded = CONFIG.BytecodeUsesRobloxEncoding
					stats.bytecodeAttached += 1
				end
			end
		end
		if
			not source
			and not attachedBytecodePath
			and available(api.getscriptclosure)
			and type(debug) == "table"
			and type(debug.getconstants) == "function"
		then
			local startedAt = clock()
			local okCl, cl = pcall(api.getscriptclosure, instance)
			if okCl and type(cl) == "function" then
				local okConsts, consts = pcall(debug.getconstants, cl)
				if okConsts and type(consts) == "table" and #consts > 0 then
					local clean = {}
					local seenC = {}
					for _, c in ipairs(consts) do
						if
							type(c) == "string"
							and #c > 0
							and #c <= 96
							and not seenC[c]
							and not c:find("[\r\n%z]")
							and validUtf8(c)
						then
							seenC[c] = true
							table.insert(clean, c)
							if #clean >= 80 then
								break
							end
						end
					end
					if #clean > 0 then
						source = "--!nocheck\n-- [Potassium Closure Intelligence Fallback]\n-- Decompiler & bytecode unavailable; extracted runtime closure string constants ("
							.. tostring(#clean)
							.. "):\n-- "
							.. table.concat(clean, ", ")
							.. "\nreturn nil\n"
						method = "closure-fallback"
						reason = nil
						missingGroup = nil
					end
				end
			end
			addStep("closureFallback", startedAt)
		end
		local parseOk, parseError
		if source then
			if method == "decompiled" or (method == "cached" and originalMethod == "decompiled") then
				-- decompiler output, including hash-cache clones (hashCache stores the unfixed text)
				local fixes
				source, fixes = fixFunctionTypeAnnotations(source)
				if method ~= "cached" then
					stats.typeAnnotationFixes += fixes
				end
			end
			source = privacySource(source)
			if method == "decompiled" and not node.reused then
				writeReusedSource(hash, source)
			end
			local sourceId = sourceByText[source]
			if sourceId then
				stats.duplicate += 1
				node.status = "duplicate"
			else
				sourceId = ("s%06d"):format(#sources + 1)
				table.insert(sources, { id = sourceId, source = source })
				sourceByText[source] = sourceId
				stats.uniqueSources += 1
				stats.bytes.source += #source
				local counted = if method == "cached" then originalMethod else method
				if counted == "decompiled" then
					stats.decompiled += 1
				elseif counted == "closure-fallback" then
					stats.closureFallback += 1
				else
					stats.readable += 1
				end
				node.status = method
				-- Parse check: compile only (never call the result); stubs are not real decompiler output.
				if parseEnabled and counted ~= "closure-fallback" then
					local startedAt = clock()
					local okParse, compiled, compileError = pcall(api.loadstring, source, "=potassium_parsecheck")
					addStep("parseCheck", startedAt)
					if okParse then
						parseThrows = 0
						if type(compiled) == "function" then
							parseState[sourceId] = true
						elseif type(compileError) == "string" then
							parseState[sourceId] = false
							parseErrors[sourceId] = safeJsonString(compileError:match("^[^\r\n]*") or compileError, 240)
						end
					else
						parseThrows += 1
						if parseThrows >= 3 then
							parseEnabled = false
							stats.parseCheck = "disabled-after-errors"
						end
					end
				end
			end
			node.sourceId = sourceId
			parseOk = parseState[sourceId]
			parseError = parseErrors[sourceId]
			node.parseOk, node.parseError = parseOk, parseError
			node.method = method
			node.originalMethod = originalMethod
			if parseOk == nil then
				stats.parseUnchecked += 1
			else
				stats.parseChecked += 1
				if not parseOk then
					stats.parseFailed += 1
				end
			end
		else
			node.status = "failed"
			node.sourceStatus = sourceStatus
			node.error = reason
			node.missingGroup = missingGroup
			stats.failed += 1
			if missingGroup then
				stats.missingGroups[missingGroup] = (stats.missingGroups[missingGroup] or 0) + 1
			end
			if sourceStatus == "unavailable" then
				stats.sourceUnavailable += 1
			elseif sourceStatus == "decompile_failed" then
				stats.decompileFailed += 1
			else
				stats.invalidSource += 1
			end
		end
		table.insert(records, {
			nodeId = node.id,
			name = node.name,
			className = node.className,
			status = node.status,
			sourceStatus = sourceStatus,
			error = reason,
			robloxPath = if source then nil else fullName(instance),
			runContext = props.RunContext,
			missingGroup = if source then nil else missingGroup,
			method = method,
			originalMethod = originalMethod,
			parseOk = parseOk,
			parseError = parseError,
		})
		if index % CONFIG.YieldEvery == 0 or index == #scripts then
			status(
				("Scripts %d/%d · no source %d (unavailable %d · decompile failed %d · invalid %d) · parse fail %d · remotes %d"):format(
					index,
					#scripts,
					stats.failed,
					stats.sourceUnavailable,
					stats.decompileFailed,
					stats.invalidSource,
					stats.parseFailed,
					#remotes
				),
				index / math.max(#scripts, 1)
			)
		end
		if
			(clock() - frameStart) * 1000 >= CONFIG.FrameBudgetMs
			or index == #scripts
			or (type(source) == "string" and #source > 32768)
		then
			local waitStart = clock()
			privacyYield()
			addStep("yieldWait", waitStart)
			frameStart = clock()
		end
		-- No failure counter can terminate this loop.
	end
	stepMs.loopTotal = (clock() - loopStart) * 1000
	stepCalls.loopTotal = #scripts
	do
		local grouped = 0
		for _, count in pairs(stats.missingGroups) do
			grouped += count
		end
		if grouped ~= stats.failed then
			stats.missingGroups.unclassified = stats.failed - grouped
			warn(
				("[AHL Exporter] %d of %d scripts without source had no missing-source group; reported as unclassified."):format(
					stats.failed - grouped,
					stats.failed
				)
			)
		end
	end
	local safeAttributePreview = privacyPreview
	local function collectGameContext()
		local ctx = {
			placeVersion = 0,
			collectionTags = {},
			playerAttributes = {},
			characterAttributes = {},
			replicatedStorageAttributes = {},
			workspaceAttributes = {},
			playersAttributes = {},
			leaderstats = {},
			services = {},
			runtimeConnections = {},
			runtimeRemoteBindings = {},
			verifiedLiveFlows = {},
			loadedModules = {},
			moduleSnapshots = {},
			runningScripts = {},
			configValues = {},
			proximityPrompts = {},
			uiButtons = {},
			uiTree = {},
			worldTree = {},
		}
		local function inspectHandler(remoteInst, signalName, fn)
			if type(fn) ~= "function" or #ctx.runtimeConnections >= 400 then
				return
			end
			local src, lineNum, funcName = "", 0, ""
			if type(debug) == "table" and type(debug.info) == "function" then
				local okI, s, l, n = pcall(debug.info, fn, "sln")
				if okI then
					src = type(s) == "string" and s or ""
					lineNum = type(l) == "number" and l or 0
					funcName = type(n) == "string" and n or ""
				end
			end
			if src == "[C]" then
				return
			end
			local scriptPath = ""
			if type(getfenv) == "function" then
				local okE, fe = pcall(getfenv, fn)
				if okE and type(fe) == "table" and typeof(fe.script) == "Instance" then
					if systemInstance(fe.script) then
						return
					end
					scriptPath = fullName(fe.script)
				end
			end
			local consts = {}
			if type(debug) == "table" and type(debug.getconstants) == "function" then
				local okC, rawConsts = pcall(debug.getconstants, fn)
				if okC and type(rawConsts) == "table" then
					local seenC = {}
					for _, c in ipairs(rawConsts) do
						if type(c) == "string" and #c >= 2 and #c <= 48 and not seenC[c] and not c:find("[\r\n%z]") then
							seenC[c] = true
							table.insert(consts, privacyText(c))
							if #consts >= 6 then
								break
							end
						end
					end
				end
			end
			table.insert(ctx.runtimeConnections, {
				remotePath = fullName(remoteInst),
				remoteName = instanceName(remoteInst),
				signal = signalName,
				script = scriptPath,
				source = privacyPath(src),
				funcName = funcName,
				line = lineNum,
				constants = if #consts > 0 then consts else nil,
			})
		end
		if available(api.getconnections) or available(api.getcallbackvalue) then
			for idx, rem in ipairs(remotes) do
				if #ctx.runtimeConnections >= 400 then
					break
				end
				local rCls = property(rem, "ClassName")
				if available(api.getconnections) and (rCls == "RemoteEvent" or rCls == "UnreliableRemoteEvent") then
					local okConns, conns = pcall(api.getconnections, rem.OnClientEvent)
					if okConns and type(conns) == "table" then
						for _, conn in ipairs(conns) do
							local fn = type(conn) == "table" and conn.Function or nil
							if fn == nil then
								local okF, v = pcall(function()
									return conn.Function
								end)
								if okF then
									fn = v
								end
							end
							inspectHandler(rem, "OnClientEvent", fn)
						end
					end
				elseif available(api.getconnections) and rCls == "BindableEvent" then
					local okConns, conns = pcall(api.getconnections, rem.Event)
					if okConns and type(conns) == "table" then
						for _, conn in ipairs(conns) do
							local okF, fn = pcall(function()
								return conn.Function
							end)
							if okF then
								inspectHandler(rem, "Event", fn)
							end
						end
					end
				elseif available(api.getcallbackvalue) and (rCls == "RemoteFunction" or rCls == "BindableFunction") then
					local propName = if rCls == "RemoteFunction" then "OnClientInvoke" else "OnInvoke"
					local okCb, cb = pcall(api.getcallbackvalue, rem, propName)
					if okCb and type(cb) == "function" then
						inspectHandler(rem, propName, cb)
					end
				end
				if idx % 100 == 0 then
					privacyYield()
				end
			end
		end
		if available(api.getgc) and available(api.getupvalues) then
			local okGc, gcList = pcall(api.getgc, false)
			if okGc and type(gcList) == "table" then
				local seenBind = {}
				local scanned = 0
				local function recordRemoteBind(scriptPath, remInst, funcName, lineNum, hasSendApi)
					if #ctx.runtimeRemoteBindings >= 512 or typeof(remInst) ~= "Instance" then
						return
					end
					local rCls = property(remInst, "ClassName")
					if rCls ~= "RemoteEvent" and rCls ~= "RemoteFunction" and rCls ~= "UnreliableRemoteEvent" then
						return
					end
					if systemInstance(remInst) then
						return
					end
					local rPath = fullName(remInst)
					local dedupKey = scriptPath .. "\0" .. rPath
					if seenBind[dedupKey] then
						return
					end
					seenBind[dedupKey] = true
					table.insert(ctx.runtimeRemoteBindings, {
						script = scriptPath,
						remotePath = rPath,
						remoteName = instanceName(remInst),
						remoteClass = rCls,
						funcName = funcName,
						line = lineNum,
						hasSendApi = hasSendApi == true,
					})
				end
				local function scanTableForRemotes(tbl, depth, visited, onRemote)
					if depth > 3 or type(tbl) ~= "table" or visited[tbl] then
						return
					end
					visited[tbl] = true
					pcall(function()
						local checked = 0
						for _, tv in pairs(tbl) do
							checked += 1
							if checked > 64 then
								break
							end
							if typeof(tv) == "Instance" then
								onRemote(tv)
							elseif type(tv) == "table" and depth < 3 then
								scanTableForRemotes(tv, depth + 1, visited, onRemote)
							end
						end
					end)
				end
				local function fnHasSendConstant(fn)
					if type(debug) ~= "table" or type(debug.getconstants) ~= "function" then
						return false
					end
					local okC, consts = pcall(debug.getconstants, fn)
					if not okC or type(consts) ~= "table" then
						return false
					end
					for _, c in ipairs(consts) do
						if c == "FireServer" or c == "InvokeServer" or c == "Fire" or c == "Invoke" then
							return true
						end
					end
					return false
				end
				local gcStart = os.clock()
				for i = 1, #gcList do
					if #ctx.runtimeRemoteBindings >= 512 or scanned >= 30000 then
						break
					end
					if i % 1500 == 0 then
						privacyYield()
						if os.clock() - gcStart > 1.5 then
							break
						end
					end
					local obj = gcList[i]
					if type(obj) == "function" then
						local isLuau = true
						if available(api.islclosure) then
							local okL, resL = pcall(api.islclosure, obj)
							isLuau = okL and resL == true
						elseif available(api.iscclosure) then
							local okC, resC = pcall(api.iscclosure, obj)
							isLuau = okC and resC ~= true
						end
						if isLuau then
							local scriptPath = ""
							if type(getfenv) == "function" then
								local okE, fe = pcall(getfenv, obj)
								if
									okE
									and type(fe) == "table"
									and typeof(fe.script) == "Instance"
									and not systemInstance(fe.script)
								then
									scriptPath = fullName(fe.script)
								end
							end
							if scriptPath ~= "" then
								scanned += 1
								local okU, upvals = pcall(api.getupvalues, obj)
								if okU and type(upvals) == "table" then
									local funcName, lineNum = "", 0
									if type(debug) == "table" and type(debug.info) == "function" then
										local okI, _, l, n = pcall(debug.info, obj, "sln")
										if okI then
											lineNum = type(l) == "number" and l or 0
											funcName = type(n) == "string" and n or ""
										end
									end
									local hasSend = nil
									local visitedTbl = {}
									local function emit(remInst)
										if hasSend == nil then
											hasSend = fnHasSendConstant(obj)
										end
										recordRemoteBind(scriptPath, remInst, funcName, lineNum, hasSend)
									end
									for _, uv in pairs(upvals) do
										if typeof(uv) == "Instance" then
											emit(uv)
										elseif type(uv) == "table" then
											scanTableForRemotes(uv, 1, visitedTbl, emit)
										end
									end
								end
								if scanned % 2500 == 0 then
									privacyYield()
								end
							end
						end
					end
				end
			end
		end
		if available(api.getloadedmodules) then
			local okMod, mods = pcall(api.getloadedmodules)
			if okMod and type(mods) == "table" then
				local seenMod = {}
				for _, m in ipairs(mods) do
					if typeof(m) == "Instance" and not systemInstance(m) then
						local p = fullName(m)
						if not seenMod[p] then
							seenMod[p] = true
							table.insert(ctx.loadedModules, p)
						end
					end
				end
				table.sort(ctx.loadedModules)
				if #ctx.loadedModules > 300 then
					local trimmed = {}
					for i = 1, 300 do
						trimmed[i] = ctx.loadedModules[i]
					end
					ctx.loadedModules = trimmed
				end
			end
		end
		if CONFIG.SnapshotModules and available(api.getloadedmodules) then
			-- Read-only runtime config snapshot: only modules the game already loaded (require returns the cached
			-- table, it never re-runs module code). Tables are walked with next() so no __index/__pairs runs.
			local function snapshotValue(value, depth, nodes, key)
				local kind = typeof(value)
				if kind == "number" then
					return privacyNumber(value, key)
				elseif kind == "string" then
					if key ~= nil and idLikeKey(key) and value:match("^%d+$") and #value >= 6 and #value <= 12 then
						return "<UserId>"
					end
					return privacyText(value, 80)
				elseif kind == "boolean" then
					return value
				elseif kind == "function" then
					return "<function>"
				elseif kind == "table" then
					if depth >= 3 or nodes.n >= 400 then
						return "<truncated>"
					end
					local out, count = {}, 0
					for k, v in next, value do
						count += 1
						if count > 40 then
							out["<more>"] = true
							break
						end
						nodes.n += 1
						local cleanKey = if type(k) == "string" then privacyKey(k) else privacyKeyText(k, 48)
						if cleanKey == nil then
							continue
						end
						out[safeJsonString(cleanKey, 48)] =
							snapshotValue(v, depth + 1, nodes, if type(k) == "string" then k else key)
					end
					return out
				end
				return safeJsonString(privacyText(tostring(value), 80))
			end
			local okSnap, loaded = pcall(api.getloadedmodules)
			if okSnap and type(loaded) == "table" then
				local started = os.clock()
				local taken = 0
				for _, m in ipairs(loaded) do
					if taken >= CONFIG.SnapshotModuleLimit or os.clock() - started > 2 then
						break
					end
					if typeof(m) == "Instance" and m:IsA("ModuleScript") and not systemInstance(m) then
						local done, okReq, result = false, false, nil
						task.spawn(function()
							okReq, result = pcall(require, m)
							done = true
						end)
						local waitStart = os.clock()
						while not done and os.clock() - waitStart < 0.25 do
							privacyYield()
						end
						if done and okReq and type(result) == "table" then
							table.insert(ctx.moduleSnapshots, {
								path = safeJsonString(fullName(m)),
								value = snapshotValue(result, 0, { n = 0 }),
							})
							taken += 1
						end
						privacyYield()
					end
				end
			end
		end
		if available(api.getrunningscripts) then
			local okRun, runs = pcall(api.getrunningscripts)
			if okRun and type(runs) == "table" then
				local seenRun = {}
				for _, s in ipairs(runs) do
					if typeof(s) == "Instance" and not systemInstance(s) then
						local p = fullName(s)
						if not seenRun[p] then
							seenRun[p] = true
							table.insert(ctx.runningScripts, p)
						end
					end
				end
				table.sort(ctx.runningScripts)
				if #ctx.runningScripts > 200 then
					local trimmed = {}
					for i = 1, 200 do
						trimmed[i] = ctx.runningScripts[i]
					end
					ctx.runningScripts = trimmed
				end
			end
		end
		local okPv, pv = pcall(function()
			return game.PlaceVersion
		end)
		if okPv and type(pv) == "number" then
			ctx.placeVersion = pv
		end
		local okCs, cs = pcall(function()
			return game:GetService("CollectionService")
		end)
		if okCs and cs then
			local okTags, allTags = pcall(function()
				return cs:GetAllTags()
			end)
			if okTags and type(allTags) == "table" then
				local list = {}
				for _, tag in ipairs(allTags) do
					if type(tag) == "string" and privacyKey(tag) ~= nil then
						local count = 0
						local okTagged, tagged = pcall(function()
							return cs:GetTagged(tag)
						end)
						if okTagged and type(tagged) == "table" then
							count = #tagged
						end
						table.insert(list, { tag = privacyKey(tag), count = count })
					end
				end
				table.sort(list, function(a, b)
					if a.count ~= b.count then
						return a.count > b.count
					end
					return a.tag < b.tag
				end)
				for i = 1, math.min(#list, 200) do
					ctx.collectionTags[i] = list[i]
				end
			end
		end
		local okPlr, players = pcall(function()
			return game:GetService("Players")
		end)
		if okPlr and players then
			local okLp, lp = pcall(function()
				return players.LocalPlayer
			end)
			if okLp and lp then
				local okAttrs, attrs = pcall(function()
					return lp:GetAttributes()
				end)
				if okAttrs and type(attrs) == "table" then
					local keys = {}
					for k in pairs(attrs) do
						if type(k) == "string" then
							table.insert(keys, k)
						end
					end
					table.sort(keys)
					for i = 1, math.min(#keys, 100) do
						local k = keys[i]
						local v = attrs[k]
						local pk = privacyKey(k)
						if pk then
							ctx.playerAttributes[pk] = {
								type = typeof(v),
								preview = safeAttributePreview(v, k),
							}
						end
					end
				end
				local okLs, ls = pcall(function()
					return lp:FindFirstChild("leaderstats")
				end)
				if okLs and ls then
					local okCh, children = pcall(function()
						return ls:GetChildren()
					end)
					if okCh and type(children) == "table" then
						for i = 1, math.min(#children, 50) do
							local child = children[i]
							local okVal, val = pcall(function()
								return child.Value
							end)
							table.insert(ctx.leaderstats, {
								name = privacyText(instanceName(child), 48),
								className = child.ClassName,
								valueType = if okVal then typeof(val) else "unknown",
							})
						end
					end
				end
			end
		end
		for _, serviceName in ipairs({ "ReplicatedStorage", "Workspace", "StarterGui", "Lighting", "SoundService" }) do
			local okSvc, svc = pcall(function()
				return game:GetService(serviceName)
			end)
			if okSvc and svc then
				local entry = {
					childCount = 0,
					topChildren = {},
					attributes = {},
				}
				local okCh, children = pcall(function()
					return svc:GetChildren()
				end)
				if okCh and type(children) == "table" then
					entry.childCount = #children
					local items = {}
					for _, ch in ipairs(children) do
						table.insert(items, { name = instanceName(ch), className = ch.ClassName })
					end
					table.sort(items, function(a, b)
						if a.name ~= b.name then
							return a.name < b.name
						end
						return a.className < b.className
					end)
					for i = 1, math.min(#items, 40) do
						entry.topChildren[i] = items[i]
					end
				end
				local okAttrs, attrs = pcall(function()
					return svc:GetAttributes()
				end)
				if okAttrs and type(attrs) == "table" then
					local keys = {}
					for k in pairs(attrs) do
						if type(k) == "string" then
							table.insert(keys, k)
						end
					end
					table.sort(keys)
					for i = 1, math.min(#keys, 50) do
						local k = keys[i]
						local pk = privacyKey(k)
						if pk then
							entry.attributes[pk] = typeof(attrs[k])
						end
					end
				end
				ctx.services[serviceName] = entry
			end
		end
		-- Capture live ValueBase tuning constants, Workspace ProximityPrompts, and StarterGui button labels.
		local valueClasses = {
			NumberValue = true,
			IntValue = true,
			StringValue = true,
			BoolValue = true,
		}
		for _, svcName in ipairs({ "ReplicatedStorage", "ReplicatedFirst", "Lighting" }) do
			if #ctx.configValues >= 250 then
				break
			end
			local okS, svc = pcall(game.GetService, game, svcName)
			if okS and svc then
				local okD, descs = pcall(svc.GetDescendants, svc)
				if okD and type(descs) == "table" then
					for idx, inst in ipairs(descs) do
						if #ctx.configValues >= 250 then
							break
						end
						local cls = property(inst, "ClassName")
						if valueClasses[cls] then
							local val = property(inst, "Value")
							if privacyKey(tostring(property(inst, "Name") or "")) ~= nil then
								table.insert(ctx.configValues, {
									path = fullName(inst),
									className = cls,
									value = safeAttributePreview(val, property(inst, "Name")),
								})
							end
						elseif cls == "Configuration" then
							local okA, attrs = pcall(inst.GetAttributes, inst)
							if okA and type(attrs) == "table" and next(attrs) ~= nil then
								local preview = {}
								local cnt = 0
								local cKeys = {}
								for k in pairs(attrs) do
									if type(k) == "string" then
										table.insert(cKeys, k)
									end
								end
								table.sort(cKeys)
								for _, k in ipairs(cKeys) do
									local pk = privacyKey(k)
									if pk then
										cnt += 1
										if cnt > 12 then
											break
										end
										preview[pk] = safeAttributePreview(attrs[k], k)
									end
								end
								table.insert(ctx.configValues, {
									path = fullName(inst),
									className = "Configuration",
									attributes = preview,
								})
							end
						end
						if idx % 1000 == 0 then
							privacyYield()
						end
					end
				end
			end
		end
		local function captureAttributes(inst, limit)
			local out = {}
			if typeof(inst) ~= "Instance" then
				return out
			end
			local okA, attrs = pcall(inst.GetAttributes, inst)
			if okA and type(attrs) == "table" then
				local cnt = 0
				local keys = {}
				for k in pairs(attrs) do
					if type(k) == "string" then
						table.insert(keys, k)
					end
				end
				table.sort(keys)
				for _, k in ipairs(keys) do
					local pk = privacyKey(k)
					if pk then
						cnt += 1
						if cnt > (limit or 64) then
							break
						end
						out[pk] = safeAttributePreview(attrs[k], k)
					end
				end
			end
			return out
		end
		local okRsSvc, rsSvc = pcall(game.GetService, game, "ReplicatedStorage")
		if okRsSvc and rsSvc then
			ctx.replicatedStorageAttributes = captureAttributes(rsSvc, 80)
		end
		local okPlSvc, plSvc = pcall(game.GetService, game, "Players")
		if okPlSvc and plSvc then
			ctx.playersAttributes = captureAttributes(plSvc, 48)
			local lp = property(plSvc, "LocalPlayer")
			if typeof(lp) == "Instance" then
				local ch = property(lp, "Character")
				if typeof(ch) == "Instance" then
					ctx.characterAttributes = captureAttributes(ch, 80)
				end
			end
		end
		local livePromptInstances = {}
		local okWs, ws = pcall(game.GetService, game, "Workspace")
		if okWs and ws then
			ctx.workspaceAttributes = captureAttributes(ws, 64)
			local okD, descs = pcall(ws.GetDescendants, ws)
			if okD and type(descs) == "table" then
				for idx, inst in ipairs(descs) do
					if #ctx.proximityPrompts >= 140 then
						break
					end
					if property(inst, "ClassName") == "ProximityPrompt" then
						table.insert(livePromptInstances, inst)
						local pAttrs = captureAttributes(inst, 12)
						table.insert(ctx.proximityPrompts, {
							path = safeJsonString(fullName(inst)),
							actionText = privacyText(property(inst, "ActionText"), 80),
							objectText = privacyText(property(inst, "ObjectText"), 80),
							holdDuration = safeJsonNumber(property(inst, "HoldDuration")),
							maxDistance = safeJsonNumber(property(inst, "MaxActivationDistance")),
							requiresLineOfSight = property(inst, "RequiresLineOfSight"),
							enabled = property(inst, "Enabled"),
							attributes = if next(pAttrs) ~= nil then pAttrs else nil,
						})
					end
					if idx % 1000 == 0 then
						privacyYield()
					end
				end
			end
			-- Compact World Tree snapshot: top-level containers + 1 representative sample archetype per repeating group
			local function snapshotArchetype(inst, depth, maxDepth)
				local cls = tostring(property(inst, "ClassName") or "Instance")
				local nm = instanceName(inst)
				local node = { name = nm, className = cls }
				local attrs = captureAttributes(inst, 16)
				if next(attrs) ~= nil then
					node.attributes = attrs
				end
				if depth >= maxDepth then
					return node
				end
				local okC, kids = pcall(inst.GetChildren, inst)
				if not okC or type(kids) ~= "table" or #kids == 0 then
					return node
				end
				node.childCount = #kids
				local groups = {}
				local order = {}
				for _, child in ipairs(kids) do
					local cCls = tostring(property(child, "ClassName") or "Instance")
					local cNm = instanceName(child)
					-- Group repeating siblings by (className, stripped trailing number)
					local stem = cNm:gsub("[_%-%s]*%d+$", "")
					if stem == "" then
						stem = cNm
					end
					local gKey = cCls .. ":" .. stem
					local g = groups[gKey]
					if not g then
						g = { count = 0, sample = child, stem = stem, cls = cCls }
						groups[gKey] = g
						table.insert(order, gKey)
					end
					g.count += 1
				end
				local outKids = {}
				for _, gKey in ipairs(order) do
					if #outKids >= 14 then
						break
					end
					local g = groups[gKey]
					local entry = snapshotArchetype(g.sample, depth + 1, maxDepth)
					if g.count > 1 then
						entry.groupCount = g.count
					end
					table.insert(outKids, entry)
				end
				if #outKids > 0 then
					node.children = outKids
				end
				return node
			end
			local okWc, wKids = pcall(ws.GetChildren, ws)
			if okWc and type(wKids) == "table" then
				for _, child in ipairs(wKids) do
					if #ctx.worldTree >= 28 then
						break
					end
					local cls = tostring(property(child, "ClassName") or "")
					if cls ~= "Terrain" and cls ~= "Camera" then
						table.insert(ctx.worldTree, snapshotArchetype(child, 0, 2))
					end
				end
			end
			-- Also capture equipped Tool archetype from LocalPlayer.Character if present
			if okPlSvc and plSvc then
				local lp = property(plSvc, "LocalPlayer")
				local ch = if typeof(lp) == "Instance" then property(lp, "Character") else nil
				if typeof(ch) == "Instance" then
					local okCc, cKids = pcall(ch.GetChildren, ch)
					if okCc and type(cKids) == "table" then
						for _, child in ipairs(cKids) do
							if property(child, "ClassName") == "Tool" then
								local toolSnap = snapshotArchetype(child, 0, 2)
								toolSnap.equippedSample = true
								table.insert(ctx.worldTree, toolSnap)
								break
							end
						end
					end
				end
			end
		end
		-- Compact UI Tree snapshot (prefer live PlayerGui; fallback to StarterGui)
		local uiRoot = nil
		if okPlSvc and plSvc then
			local lp = property(plSvc, "LocalPlayer")
			if typeof(lp) == "Instance" then
				local okPg, pg = pcall(lp.FindFirstChildOfClass, lp, "PlayerGui")
				if okPg and typeof(pg) == "Instance" then
					uiRoot = pg
				end
			end
		end
		local okSg, sg = pcall(game.GetService, game, "StarterGui")
		if uiRoot == nil and okSg and sg then
			uiRoot = sg
		end
		if uiRoot ~= nil then
			local uiClasses = {
				ScreenGui = true,
				Frame = true,
				ScrollingFrame = true,
				CanvasGroup = true,
				TextButton = true,
				ImageButton = true,
				TextLabel = true,
				TextBox = true,
			}
			local function snapshotUiNode(inst, depth)
				local cls = tostring(property(inst, "ClassName") or "")
				if not uiClasses[cls] then
					return nil
				end
				local node = { name = instanceName(inst), className = cls }
				if cls == "ScreenGui" then
					node.enabled = property(inst, "Enabled")
				else
					node.visible = property(inst, "Visible")
				end
				if cls == "TextButton" or cls == "TextLabel" or cls == "TextBox" then
					local txt = privacyText(property(inst, "Text"), 40)
					if txt ~= "" then
						node.text = txt
					end
				end
				if depth >= 3 then
					return node
				end
				local okC, kids = pcall(inst.GetChildren, inst)
				if not okC or type(kids) ~= "table" then
					return node
				end
				local groups = {}
				local order = {}
				for _, child in ipairs(kids) do
					local cCls = tostring(property(child, "ClassName") or "")
					if uiClasses[cCls] then
						local cNm = instanceName(child)
						local stem = cNm:gsub("[_%-%s]*%d+$", "")
						if stem == "" then
							stem = cNm
						end
						local gKey = cCls .. ":" .. stem
						if not groups[gKey] then
							groups[gKey] = { count = 0, sample = child }
							table.insert(order, gKey)
						end
						groups[gKey].count += 1
					end
				end
				local outKids = {}
				for _, gKey in ipairs(order) do
					if #outKids >= 14 then
						break
					end
					local g = groups[gKey]
					local sub = snapshotUiNode(g.sample, depth + 1)
					if sub then
						if g.count > 1 then
							sub.groupCount = g.count
						end
						table.insert(outKids, sub)
					end
				end
				if #outKids > 0 then
					node.children = outKids
				end
				return node
			end
			local okUc, uKids = pcall(uiRoot.GetChildren, uiRoot)
			if okUc and type(uKids) == "table" then
				for _, child in ipairs(uKids) do
					if #ctx.uiTree >= 32 then
						break
					end
					if property(child, "ClassName") == "ScreenGui" then
						local snap = snapshotUiNode(child, 0)
						if snap then
							table.insert(ctx.uiTree, snap)
						end
					end
				end
			end
		end
		if okSg and sg then
			local okD, descs = pcall(sg.GetDescendants, sg)
			if okD and type(descs) == "table" then
				for idx, inst in ipairs(descs) do
					if #ctx.uiButtons >= 150 then
						break
					end
					local cls = property(inst, "ClassName")
					if cls == "TextButton" or cls == "ImageButton" then
						local txt = if cls == "TextButton" then privacyText(property(inst, "Text"), 48) else ""
						table.insert(ctx.uiButtons, {
							path = safeJsonString(fullName(inst)),
							className = cls,
							text = txt,
						})
					end
					if idx % 1000 == 0 then
						privacyYield()
					end
				end
			end
		end
		-- Live Trigger -> Closure -> Deep Upvalue Remote Flow Verifier (100% read-only, heartbeat-safe)
		if available(api.getconnections) then
			local flowStart = os.clock()
			local seenFlows = {}
			local checkedSignals = 0
			local function isLiveLuauFn(fn)
				if type(fn) ~= "function" then
					return false
				end
				if available(api.islclosure) then
					local okL, resL = pcall(api.islclosure, fn)
					return okL and resL == true
				elseif available(api.iscclosure) then
					local okC, resC = pcall(api.iscclosure, fn)
					return okC and resC ~= true
				end
				return true
			end
			local function traceHandlerFlow(fn)
				local remoteSet, remoteList = {}, {}
				local constSet, constList = {}, {}
				local hasSend = false
				local visitedFns, visitedTbls = {}, {}
				local function addRemote(inst)
					if #remoteList >= 10 or typeof(inst) ~= "Instance" or systemInstance(inst) then
						return
					end
					local cls = property(inst, "ClassName")
					if
						cls == "RemoteEvent"
						or cls == "RemoteFunction"
						or cls == "UnreliableRemoteEvent"
						or cls == "BindableEvent"
						or cls == "BindableFunction"
					then
						local p = safeJsonString(fullName(inst))
						if not remoteSet[p] then
							remoteSet[p] = true
							table.insert(remoteList, p)
						end
					end
				end
				local function scanConsts(f)
					if type(debug) ~= "table" or type(debug.getconstants) ~= "function" then
						return
					end
					local okC, cs = pcall(debug.getconstants, f)
					if not okC or type(cs) ~= "table" then
						return
					end
					for _, c in ipairs(cs) do
						if type(c) == "string" and #c >= 2 and #c <= 40 and not c:find("[\r\n%z]") and validUtf8(c) then
							if c == "FireServer" or c == "InvokeServer" or c == "Fire" or c == "Invoke" then
								hasSend = true
							end
							if not constSet[c] and #constList < 8 then
								constSet[c] = true
								table.insert(constList, privacyText(c))
							end
						end
					end
				end
				local walkFn
				local function walkTable(tbl, depth)
					if depth > 3 or type(tbl) ~= "table" or visitedTbls[tbl] or #remoteList >= 10 then
						return
					end
					visitedTbls[tbl] = true
					pcall(function()
						local cnt = 0
						for _, v in pairs(tbl) do
							cnt += 1
							if cnt > 48 or #remoteList >= 10 then
								break
							end
							if typeof(v) == "Instance" then
								addRemote(v)
							elseif type(v) == "table" and depth < 3 then
								walkTable(v, depth + 1)
							elseif type(v) == "function" and depth < 2 and isLiveLuauFn(v) then
								walkFn(v, depth + 1)
							end
						end
					end)
				end
				function walkFn(f, depth)
					if depth > 3 or visitedFns[f] or not isLiveLuauFn(f) then
						return
					end
					visitedFns[f] = true
					scanConsts(f)
					if available(api.getupvalues) then
						local okU, uvs = pcall(api.getupvalues, f)
						if okU and type(uvs) == "table" then
							for _, uv in pairs(uvs) do
								if #remoteList >= 10 then
									break
								end
								if typeof(uv) == "Instance" then
									addRemote(uv)
								elseif type(uv) == "table" then
									walkTable(uv, depth + 1)
								elseif type(uv) == "function" and depth < 3 then
									walkFn(uv, depth + 1)
								end
							end
						end
					end
					if depth == 0 and type(debug) == "table" and type(debug.getprotos) == "function" then
						local okP, protos = pcall(debug.getprotos, f)
						if okP and type(protos) == "table" then
							for idxP = 1, math.min(#protos, 6) do
								if type(protos[idxP]) == "function" then
									scanConsts(protos[idxP])
								end
							end
						end
					end
				end
				walkFn(fn, 0)
				return remoteList, hasSend, constList
			end
			local function inspectTriggerSignal(triggerKind, triggerLabel, signal)
				if #ctx.verifiedLiveFlows >= 250 or (os.clock() - flowStart) > 2.0 then
					return
				end
				checkedSignals += 1
				if checkedSignals % 30 == 0 then
					privacyYield()
				end
				local okConns, conns = pcall(api.getconnections, signal)
				if not okConns or type(conns) ~= "table" then
					return
				end
				for _, conn in ipairs(conns) do
					if #ctx.verifiedLiveFlows >= 250 or (os.clock() - flowStart) > 2.0 then
						break
					end
					local fn = type(conn) == "table" and conn.Function or nil
					if fn == nil then
						local okF, v = pcall(function()
							return conn.Function
						end)
						if okF then
							fn = v
						end
					end
					if isLiveLuauFn(fn) then
						local scriptPath = ""
						if type(getfenv) == "function" then
							local okE, fe = pcall(getfenv, fn)
							if
								okE
								and type(fe) == "table"
								and typeof(fe.script) == "Instance"
								and not systemInstance(fe.script)
							then
								scriptPath = safeJsonString(fullName(fe.script))
							end
						end
						if scriptPath ~= "" then
							local funcName, lineNum = "", 0
							if type(debug) == "table" and type(debug.info) == "function" then
								local okI, _, l, n = pcall(debug.info, fn, "sln")
								if okI then
									lineNum = type(l) == "number" and l or 0
									funcName = safeJsonString(type(n) == "string" and n or "", 40)
								end
							end
							local dedup = triggerKind
								.. "\0"
								.. triggerLabel
								.. "\0"
								.. scriptPath
								.. "\0"
								.. tostring(lineNum)
							if not seenFlows[dedup] then
								seenFlows[dedup] = true
								local remList, hasSend, constList = traceHandlerFlow(fn)
								table.insert(ctx.verifiedLiveFlows, {
									triggerKind = triggerKind,
									trigger = safeJsonString(triggerLabel, 96),
									script = scriptPath,
									funcName = funcName,
									line = lineNum,
									remotes = remList,
									hasSendApi = hasSend,
									constants = if #constList > 0 then constList else nil,
								})
							end
						end
					end
				end
			end
			-- 1. Input triggers
			local okUis, uis = pcall(game.GetService, game, "UserInputService")
			if okUis and uis then
				pcall(inspectTriggerSignal, "Input", "UIS.InputBegan", uis.InputBegan)
				pcall(inspectTriggerSignal, "Input", "UIS.InputEnded", uis.InputEnded)
			end
			-- 2. Frame / Tick loops
			local okRun, runSvc = pcall(game.GetService, game, "RunService")
			if okRun and runSvc then
				pcall(inspectTriggerSignal, "Loop", "RunService.RenderStepped", runSvc.RenderStepped)
				pcall(inspectTriggerSignal, "Loop", "RunService.Heartbeat", runSvc.Heartbeat)
				pcall(inspectTriggerSignal, "Loop", "RunService.Stepped", runSvc.Stepped)
			end
			-- 3. Live PlayerGui Buttons
			if uiRoot ~= nil and (os.clock() - flowStart) <= 2.0 then
				local okUd, uDescs = pcall(uiRoot.GetDescendants, uiRoot)
				if okUd and type(uDescs) == "table" then
					local scannedBtns = 0
					for idx, inst in ipairs(uDescs) do
						if scannedBtns >= 220 or #ctx.verifiedLiveFlows >= 250 or (os.clock() - flowStart) > 2.0 then
							break
						end
						local cls = property(inst, "ClassName")
						if cls == "TextButton" or cls == "ImageButton" then
							scannedBtns += 1
							local txt = if cls == "TextButton" then privacyText(property(inst, "Text"), 28) else ""
							local lbl = fullName(inst)
							if txt ~= "" then
								lbl = lbl .. " (" .. txt .. ")"
							end
							pcall(inspectTriggerSignal, "UIButton", lbl, inst.MouseButton1Click)
							pcall(inspectTriggerSignal, "UIButton", lbl, inst.Activated)
						end
						if idx % 400 == 0 then
							privacyYield()
						end
					end
				end
			end
			-- 4. World ProximityPrompts
			for _, prm in ipairs(livePromptInstances) do
				if #ctx.verifiedLiveFlows >= 250 or (os.clock() - flowStart) > 2.0 then
					break
				end
				local act = privacyText(property(prm, "ActionText"), 28)
				local lbl = fullName(prm) .. (if act ~= "" then (" (" .. act .. ")") else "")
				pcall(inspectTriggerSignal, "ProximityPrompt", lbl, prm.Triggered)
			end
		end
		return ctx
	end
	local okCtx, gameContext = pcall(collectGameContext)
	return {
		schemaVersion = 2,
		hierarchyFormat = "potassium-nodes-v2",
		nodes = nodes,
		sources = sources,
		executor = executorName,
		executorVersion = executorVersion,
		placeId = game.PlaceId,
		gameId = game.GameId,
		generatedAtUnix = os.time(),
		stats = stats,
		scripts = records,
		remotes = remoteRecords,
		remoteCount = #remoteRecords,
		capabilities = capability,
		gameContext = if okCtx then gameContext else nil,
	}
end
local function writeAhl(report)
	local packet = {
		format = "potassium-ahl",
		formatVersion = 1,
		schemaVersion = 2,
		hierarchyFormat = report.hierarchyFormat,
		placeId = report.placeId,
		gameId = report.gameId,
		executor = report.executor,
		stats = report.stats,
		generatedAtUnix = report.generatedAtUnix,
		scope = "scripts-remotes-and-ancestors",
		robloxSystemLibraries = "excluded",
		fallbackReason = report.fallbackReason,
		gameContext = report.gameContext,
	}
	local encoded = encodeJsonSafe(packet)
	encoded = encoded:sub(1, -2)
		.. ',"nodes":'
		.. arrayJson(report.nodes)
		.. ',"sources":'
		.. arrayJson(report.sources)
		.. "}"
	local path = CONFIG.OutputRoot .. ".ahl"
	api.writefile(path, encoded)
	report.outputFile = path
	report.outputFormat = "ahl"
	return path
end
local function savePlace(allowBinary)
	local path = CONFIG.OutputRoot .. ".rbxlx"
	local stagedPath
	local nativePotassium = false
	if not options.SaveInstance and executorName:lower():find("potassium", 1, true) and available(api.iscclosure) then
		local ok, native = pcall(api.iscclosure, api.saveinstance)
		nativePotassium = ok and native == true
	end
	if nativePotassium and allowBinary then
		local token = HttpService:GenerateGUID(false):gsub("[^%w]", "")
		stagedPath = CONFIG.OutputRoot .. "_saving_" .. token:sub(1, 12) .. ".rbxl"
		path = stagedPath
	end
	-- Potassium's native API accepts (object, options); installed Lua XML
	-- adapters use the single options-table contract instead.
	local result
	if nativePotassium then
		result = api.saveinstance(CONFIG.Root, {
			FileName = path,
			Decompile = true,
			NilInstances = available(api.getnilinstances),
			SavePlayers = true,
			RemovePlayerCharacters = false,
			ShowStatus = false,
			MaxThreads = 3,
			DecompileIgnore = { "CorePackages", "CoreGui" },
		})
	else
		result = api.saveinstance({
			FilePath = CONFIG.OutputRoot,
			Mode = "full",
			mode = "full",
			Decompile = true,
			SavePlayers = true,
			RemovePlayerCharacters = false,
			ShowStatus = false,
			Binary = false,
			NilInstances = available(api.getnilinstances),
			IgnoreList = systemRoots,
			DecompileIgnore = systemRoots,
		})
	end
	local deadline = os.clock() + CONFIG.VerifySeconds
	repeat
		local ok, data = pcall(api.readfile, path)
		if type(result) == "string" and (result:match("<roblox%s") or result:sub(1, 8) == "<roblox!") then
			ok, data = true, result
		end
		if ok and type(data) == "string" then
			local savedFormat
			if data:match("<roblox%s") and data:match("</roblox>%s*$") then
				savedFormat = "rbxlx"
			elseif
				allowBinary
				and data:sub(1, 14) == "<roblox!\137\255\r\n\26\n"
				and #data >= 57
				and data:sub(-9) == "</roblox>"
			then
				savedFormat = "rbxl"
			end
			if savedFormat then
				local output = CONFIG.OutputRoot .. "." .. savedFormat
				if output ~= path or type(result) == "string" then
					api.writefile(output, data)
				end
				if stagedPath and available(api.delfile) then
					pcall(api.delfile, stagedPath)
				end
				return output, savedFormat
			end
		end
		task.wait(0.1)
	until os.clock() >= deadline
	error(
		"saveinstance did not produce complete "
			.. (allowBinary and "Roblox place" or "XML")
			.. " at "
			.. path
			.. "; check the installed saveinstance API and its options"
	)
end
local function missingGroupSummary(stats)
	local names = {}
	for name in pairs(stats.missingGroups or {}) do
		table.insert(names, name)
	end
	table.sort(names)
	local parts = {}
	for _, name in ipairs(names) do
		table.insert(parts, name .. "=" .. tostring(stats.missingGroups[name]))
	end
	return table.concat(parts, ",")
end
local function timingSummary(stats)
	local names = {}
	for _, key in ipairs(STEP_KEYS) do
		if key ~= "loopTotal" and (stats.timing[key] or 0) > 0 then
			table.insert(names, key)
		end
	end
	table.sort(names, function(a, b)
		if stats.timing[a] ~= stats.timing[b] then
			return stats.timing[a] > stats.timing[b]
		end
		return a < b
	end)
	local perScript = math.max(stats.discovered, 1)
	local parts = {}
	for i = 1, math.min(#names, 5) do
		local ms = stats.timing[names[i]]
		table.insert(parts, ("%s %.0fms (%.2f ms/script)"):format(names[i], ms, ms / perScript))
	end
	return ("Timing: loop %.0fms · %s"):format(stats.timing.loopTotal or 0, table.concat(parts, " · "))
end
local function runExport(format)
	if not capability.ahl then
		error("Missing required API: " .. table.concat(capability.missingCore, ", "))
	end
	local outputDirectory, packagingNote
	if not options.OutputRoot then
		local token = HttpService:GenerateGUID(false):gsub("[^%w]", "")
		CONFIG.OutputRoot = "potassium_export_" .. tostring(game.PlaceId) .. "_" .. token:sub(1, 12)
		if format ~= "legacy" then
			local made, result = false, "makefolder unavailable"
			if available(api.makefolder) then
				made, result = pcall(api.makefolder, CONFIG.OutputRoot)
				made = made and result ~= false
			end
			if made then
				outputDirectory = CONFIG.OutputRoot
				CONFIG.OutputRoot ..= "/export"
			else
				packagingNote = "Folder packaging unavailable ("
					.. privacyPath(tostring(result))
					.. "); using flat files."
				warn("[AHL Exporter] " .. packagingNote)
			end
		end
	end
	if (format == "rbxlx" or format == "roblox") and capability.rbxlx then
		status("Saving Roblox place with executor saveinstance", 0)
		local ok, result, savedFormat = pcall(savePlace, format == "roblox")
		if ok then
			status("Saved " .. result, 1)
			return {
				outputFormat = savedFormat,
				outputFile = result,
				capabilities = capability,
				outputDirectory = outputDirectory,
				packagingNote = packagingNote,
			}
		end
		status("Roblox place save failed; preparing AHL fallback", 0)
		local okCollect, report = pcall(collect, outputDirectory)
		privacyStop()
		if not okCollect then
			error(report, 0)
		end
		report.outputDirectory, report.packagingNote = outputDirectory, packagingNote
		report.fallbackReason = privacyPath(tostring(result))
		writeAhl(report)
		status("Roblox place save failed; saved " .. report.outputFile, 1)
		if uiFallback then
			uiFallback(report.fallbackReason)
		end
		return report
	end
	local okCollect, report = pcall(collect, outputDirectory)
	privacyStop()
	if not okCollect then
		error(report, 0)
	end
	report.outputDirectory, report.packagingNote = outputDirectory, packagingNote
	if format == "rbxlx" or format == "roblox" then
		report.fallbackReason = "Roblox place unavailable: " .. table.concat(capability.missingXml, ", ")
	end
	if format == "legacy" then
		if not available(api.makefolder) then
			error("Legacy directories require makefolder; use AHL instead")
		end
		pcall(api.makefolder, CONFIG.OutputRoot)
		pcall(api.makefolder, CONFIG.OutputRoot .. "/sources")
		local sourceMap = {}
		for _, source in ipairs(report.sources) do
			sourceMap[source.id] = "sources/" .. source.id .. ".luau"
			api.writefile(CONFIG.OutputRoot .. "/" .. sourceMap[source.id], source.source)
		end
		for _, node in ipairs(report.nodes) do
			node.sourceFile = sourceMap[node.sourceId]
			node.sourceId = nil
		end
		local packet = {
			schemaVersion = 2,
			hierarchyFormat = report.hierarchyFormat,
			placeId = report.placeId,
			stats = report.stats,
			gameContext = report.gameContext,
		}
		local encoded = encodeJsonSafe(packet)
		api.writefile(
			CONFIG.OutputRoot .. "/manifest.json",
			encoded:sub(1, -2) .. ',"nodes":' .. arrayJson(report.nodes) .. "}"
		)
		report.outputFile = CONFIG.OutputRoot .. "/manifest.json"
		report.outputFormat = "legacy"
	else
		writeAhl(report)
	end
	print("[AHL Exporter] " .. timingSummary(report.stats))
	local groups = missingGroupSummary(report.stats)
	status(
		("Saved %s · scripts %d · no source %d (unavailable %d · decompile failed %d · invalid %d) · parse fail %d · remotes %d%s"):format(
			report.outputFile,
			report.stats.discovered,
			report.stats.failed,
			report.stats.sourceUnavailable,
			report.stats.decompileFailed,
			report.stats.invalidSource,
			report.stats.parseFailed,
			report.remoteCount,
			if groups ~= "" then " · groups " .. groups else ""
		),
		1
	)
	if uiStatus then
		local bcSuffix = if report.stats.bytecodeDumped > 0
			then (" · bytecode " .. tostring(report.stats.bytecodeDumped))
			else ""
		uiStatus.Text = ("Scripts %d · no source %d\n(unavailable %d · decompile failed %d · invalid %d) · parse fail %d · remotes %d%s"):format(
			report.stats.discovered,
			report.stats.failed,
			report.stats.sourceUnavailable,
			report.stats.decompileFailed,
			report.stats.invalidSource,
			report.stats.parseFailed,
			report.remoteCount,
			bcSuffix
		)
	end
	return report
end

-- Diagnostic copies only: never reparent hierarchy nodes or change source references.
local function writeMissingSourceReports(report)
	if not report.stats or report.stats.failed == 0 then
		return
	end
	local directory = (report.outputDirectory or CONFIG.OutputRoot .. "_reports") .. "/missing-source"
	if report.outputFormat == "legacy" then
		directory = CONFIG.OutputRoot .. "/missing-source"
	end
	if not available(api.makefolder) then
		error("Missing-source reports skipped: makefolder unavailable; source outcomes remain in AHL/manifest")
	end
	if not report.outputDirectory and report.outputFormat ~= "legacy" then
		local ok, result = pcall(api.makefolder, CONFIG.OutputRoot .. "_reports")
		if not ok or result == false then
			error("Missing-source report folder unavailable: " .. tostring(result))
		end
	end
	local made, result = pcall(api.makefolder, directory)
	if not made or result == false then
		error("Missing-source report folder unavailable: " .. tostring(result))
	end
	local groups = { ["suspected-server"] = {}, unavailable = {}, ["decompile-failed"] = {}, ["invalid-source"] = {} }
	local byId = {}
	for index, node in ipairs(report.nodes) do
		byId[node.id] = node
		if index % 200 == 0 then
			task.wait()
		end
	end
	for index, record in ipairs(report.scripts) do
		if record.status == "failed" then
			local group = if record.sourceStatus == "decompile_failed"
				then "decompile-failed"
				elseif record.sourceStatus == "invalid_source" then "invalid-source"
				elseif
					record.className == "Script" and (record.runContext == "Legacy" or record.runContext == "Server")
				then "suspected-server"
				else "unavailable"
			local copy = table.clone(record)
			copy.parentId = byId[record.nodeId].parentId
			copy.classification = group
			table.insert(groups[group], copy)
		end
		if index % 200 == 0 then
			task.wait()
		end
	end
	local lines = {
		"# Missing source diagnostics",
		"These reports are diagnostic copies. Original hierarchy and available source references are preserved in the export.",
		"suspected-server means unavailable source on Script with observed RunContext Legacy/Server. It is unconfirmed; empty bytecode alone does not prove server-side/FE code. Unknown contexts, LocalScript and ModuleScript remain unavailable. No source recovery is implied.",
		"Each JSON record preserves the original error, node/parent ID, Roblox path and observed RunContext where available.",
	}
	for _, group in ipairs({ "suspected-server", "unavailable", "decompile-failed", "invalid-source" }) do
		local records = groups[group]
		if #records > 0 then
			api.writefile(directory .. "/" .. group .. ".json", arrayJson(records))
			table.insert(lines, ("- [%s.json](%s.json): %d"):format(group, group, #records))
		end
	end
	api.writefile(directory .. "/summary.md", table.concat(lines, "\n\n") .. "\n")
	report.missingSourceReport = directory .. "/summary.md"
end
local function oneExportAtATime(work, ...)
	local key = "__AHL_ACTIVE_EXPORT_THREAD"
	local active = rawget(env, key)
	if type(active) == "thread" and coroutine.status(active) ~= "dead" then
		error("An export is already running. Wait for the current export to finish.", 0)
	end
	local owner = coroutine.running()
	rawset(env, key, owner)
	local ok, result = pcall(work, ...)
	if rawget(env, key) == owner then
		rawset(env, key, nil)
	end
	if not ok then
		error(result, 0)
	end
	return result
end

local function exportWithGuide(format)
	local report = runExport(format)
	local diagnosticsOk, diagnosticsError = pcall(writeMissingSourceReports, report)
	if not diagnosticsOk then
		report.diagnosticWarning = "Export saved; diagnostic reports incomplete: " .. tostring(diagnosticsError)
		warn("[AHL Exporter] " .. report.diagnosticWarning)
	end
	local isManifest = report.outputFormat == "legacy"
	local guidePath = if report.outputDirectory
		then report.outputDirectory .. "/HOW-TO-CONVERT.md"
		else report.outputFile .. ".md"
	local inputHint = if isManifest
		then "Select `manifest.json` in Potassium Rojo TUI. Keep the `sources/` folder next to the manifest."
		else "Drop `" .. report.outputFile .. "` (or its folder) onto `potassium-rojo-tui.exe`."
	local lines = {
		"# Convert Raw Export to Rojo Project",
		"",
		inputHint,
		"Press `C`, verify the destination folder, and confirm. Open the generated folder containing `default.project.json` and `src/` to work with Rojo.",
		"Once those two items exist, conversion is complete. When background reference linking finishes, start with `_ref/GAME-BRAIN.md` (AI-ready game architecture overview), `_ref/PROTOCOL.md` (remote payload schemas), `_ref/MECHANICS.md` (tags, attributes, inputs, loops, data tables), `_ref/INDEX.md`, and `_ref/REMOTES.md`.",
	}
	if report.packagingNote then
		table.insert(lines, report.packagingNote)
	end
	if options.OutputRoot then
		table.insert(
			lines,
			"Explicit `OutputRoot` preserves flat stem naming: `.ahl`/`.rbxlx`/`.rbxl` is appended to the stem without creating a wrapper folder."
		)
	end
	if report.stats and report.stats.bytecodeDumped and report.stats.bytecodeDumped > 0 then
		table.insert(
			lines,
			("Offline Tovek bytecode cache: saved %d unique bytecode files for %d scripts under `bytecode/`. Keep `bytecode/` next to `export.ahl` so Potassium Rojo TUI can automatically decompile them offline (mode: `%s`%s)."):format(
				report.stats.bytecodeDumped,
				report.stats.bytecodeAttached or report.stats.bytecodeDumped,
				tostring(report.stats.decompileMode or "auto"),
				report.stats.degradedToBytecode and ", auto-degraded after repeated native failures" or ""
			)
		)
	end
	if report.missingSourceReport then
		table.insert(
			lines,
			"Missing-source diagnostics: `"
				.. report.missingSourceReport
				.. "`. `suspected-server` only indicates unavailable source on a `Script` with Legacy/Server `RunContext`; it does not prove FE/server-only code."
		)
	elseif report.diagnosticWarning then
		table.insert(lines, report.diagnosticWarning)
	end
	if report.stats then
		table.insert(
			lines,
			("Scripts without exported source: %d (source unavailable: %d; decompile failed: %d; invalid source: %d)."):format(
				report.stats.failed,
				report.stats.sourceUnavailable,
				report.stats.decompileFailed,
				report.stats.invalidSource
			)
		)
		local groups = missingGroupSummary(report.stats)
		if groups ~= "" then
			table.insert(lines, "Missing-source groups: " .. groups .. ".")
		end
		table.insert(
			lines,
			"Unavailable source means empty bytecode or unreadable `Source` without a decompiler. Node hierarchy and ancestry are always preserved; `stats.failed` keeps the legacy total-missing-source meaning."
		)
	end
	local ok, reason = pcall(api.writefile, guidePath, table.concat(lines, "\n\n") .. "\n")
	report.guideFile = if ok then guidePath else nil
	if not ok then
		report.guideWarning = "Export saved; conversion guide unavailable: " .. tostring(reason)
		warn("[AHL Exporter] Could not write conversion guide: " .. tostring(reason))
	end
	return report
end

local function showUI()
	if not Instance or not Color3 or not UDim2 then
		return false
	end
	local parent
	if available(api.gethui) then
		local ok, p = pcall(api.gethui)
		if ok then
			parent = p
		end
	end
	if not parent then
		local ok, p = pcall(function()
			return game:GetService("Players").LocalPlayer:WaitForChild("PlayerGui", 5)
		end)
		if ok then
			parent = p
		end
	end
	if not parent then
		return false
	end
	pcall(function()
		local existing = parent:FindFirstChild("AhlExportPicker")
		if existing then
			existing:Destroy()
		end
	end)
	local gui = Instance.new("ScreenGui")
	gui.Name = "AhlExportPicker"
	gui.ResetOnSpawn = false
	pcall(function()
		gui.DisplayOrder = 100
		gui.ZIndexBehavior = Enum.ZIndexBehavior.Sibling
	end)
	local parented = pcall(function()
		gui.Parent = parent
	end)
	if not parented then
		gui:Destroy()
		return false
	end

	-- Shared design tokens (Machined Obsidian-Slate, WCAG 2.2 AA contrast verified)
	local THEME = {
		ShellBg = Color3.fromRGB(14, 16, 21),
		ShellStroke = Color3.fromRGB(48, 55, 68),
		CoreBg = Color3.fromRGB(20, 23, 30),
		CoreStroke = Color3.fromRGB(36, 42, 54),
		ControlBg = Color3.fromRGB(28, 33, 43),
		ControlHover = Color3.fromRGB(38, 45, 58),
		ControlPress = Color3.fromRGB(22, 26, 35),
		ControlStroke = Color3.fromRGB(54, 62, 78),
		Primary = Color3.fromRGB(29, 116, 198),
		PrimaryHover = Color3.fromRGB(38, 130, 214),
		PrimaryPress = Color3.fromRGB(23, 96, 166),
		DisabledBg = Color3.fromRGB(26, 29, 36),
		TextPrimary = Color3.fromRGB(238, 242, 248),
		TextOnPrimary = Color3.fromRGB(247, 250, 255),
		TextMuted = Color3.fromRGB(160, 171, 189),
		TextDisabled = Color3.fromRGB(115, 124, 140),
		FocusRing = Color3.fromRGB(122, 188, 255),
		Success = Color3.fromRGB(52, 199, 134),
		Warning = Color3.fromRGB(235, 179, 68),
		Danger = Color3.fromRGB(224, 92, 108),
		RailBg = Color3.fromRGB(32, 37, 48),
	}
	local GEO = {
		Width = 368,
		CollapsedWidth = 228,
		TrayPad = 4,
		RadiusOuter = 14,
		RadiusInner = 10,
		RadiusControl = 7,
		PadX = 12,
		PadY = 10,
		Gap = 8,
		TopH = 28,
		CtaH = 34,
		SegH = 30,
		RailH = 4,
		StatusH = 30,
	}

	local function safeEnum(group, name, fallback)
		local ok, val = pcall(function()
			return Enum[group][name]
		end)
		return if ok and val ~= nil then val else fallback
	end
	local FONT_BOLD = safeEnum("Font", "GothamBold", Enum.Font.Gotham)
	local FONT_MED = safeEnum("Font", "GothamMedium", Enum.Font.Gotham)
	local FONT_REG = Enum.Font.Gotham
	local FONT_MONO = safeEnum("Font", "Code", Enum.Font.Gotham)
	local ALIGN_LEFT = Enum.TextXAlignment.Left
	local ALIGN_CENTER = safeEnum("TextXAlignment", "Center", Enum.TextXAlignment.Left)
	local STROKE_BORDER = safeEnum("ApplyStrokeMode", "Border", nil)
	local TRUNC_END = safeEnum("TextTruncate", "AtEnd", nil)

	local okTw, TweenService = pcall(game.GetService, game, "TweenService")
	local okUis, UserInputService = pcall(game.GetService, game, "UserInputService")
	local tweenInfoFast = if okTw
			and TweenService
			and TweenInfo
		then pcall(function()
			return TweenInfo.new(0.15, Enum.EasingStyle.Quint, Enum.EasingDirection.Out)
		end) and TweenInfo.new(0.15, Enum.EasingStyle.Quint, Enum.EasingDirection.Out)
		else nil
	local tweenInfoMed = if okTw
			and TweenService
			and TweenInfo
		then pcall(function()
			return TweenInfo.new(0.22, Enum.EasingStyle.Quint, Enum.EasingDirection.Out)
		end) and TweenInfo.new(0.22, Enum.EasingStyle.Quint, Enum.EasingDirection.Out)
		else nil

	local uiConns = {}
	local function connectSafe(signal, fn)
		if signal == nil then
			return nil
		end
		local ok, conn = pcall(function()
			return signal:Connect(fn)
		end)
		if ok and conn then
			table.insert(uiConns, conn)
			return conn
		end
		return nil
	end
	local function tweenProps(obj, info, props)
		if okTw and TweenService and info then
			local ok = pcall(function()
				TweenService:Create(obj, info, props):Play()
			end)
			if ok then
				return
			end
		end
		for k, v in pairs(props) do
			pcall(function()
				obj[k] = v
			end)
		end
	end
	local function create(class, properties, container)
		local object = Instance.new(class)
		for k, v in pairs(properties) do
			if v ~= nil then
				pcall(function()
					object[k] = v
				end)
			end
		end
		object.Parent = container
		return object
	end
	local function addStroke(target, color, thickness, transparency)
		return create("UIStroke", {
			Color = color,
			Thickness = thickness or 1,
			Transparency = transparency or 0,
			ApplyStrokeMode = STROKE_BORDER,
		}, target)
	end

	local hasWarning = (not capability.ahl) or not capability.rbxlx or (not available(api.decompile))
	local hintH = if hasWarning then 28 else 16
	local innerExpandedH = GEO.PadY
		+ GEO.TopH
		+ GEO.Gap
		+ GEO.CtaH
		+ GEO.Gap
		+ GEO.SegH
		+ 6
		+ hintH
		+ GEO.Gap
		+ GEO.RailH
		+ 6
		+ GEO.StatusH
		+ GEO.PadY
	local expandedH = innerExpandedH + GEO.TrayPad * 2
	local collapsedH = GEO.TopH + (GEO.PadY - 2) * 2 + GEO.TrayPad * 2

	-- Outer Double-Bezel machined tray
	local shell = create("Frame", {
		Name = "Shell",
		AnchorPoint = Vector2.new(1, 0),
		Position = UDim2.new(1, -16, 0, 16),
		Size = UDim2.fromOffset(GEO.Width, expandedH),
		BackgroundColor3 = THEME.ShellBg,
		BorderSizePixel = 0,
		ClipsDescendants = true,
	}, gui)
	create("UISizeConstraint", {
		MinSize = Vector2.new(GEO.CollapsedWidth, collapsedH),
		MaxSize = Vector2.new(420, expandedH + 24),
	}, shell)
	create("UICorner", { CornerRadius = UDim.new(0, GEO.RadiusOuter) }, shell)
	addStroke(shell, THEME.ShellStroke, 1, 0)

	-- Inner concentric machined core
	local core = create("Frame", {
		Name = "Core",
		Position = UDim2.fromOffset(GEO.TrayPad, GEO.TrayPad),
		Size = UDim2.new(1, -GEO.TrayPad * 2, 1, -GEO.TrayPad * 2),
		BackgroundColor3 = THEME.CoreBg,
		BorderSizePixel = 0,
		ClipsDescendants = true,
	}, shell)
	create("UICorner", { CornerRadius = UDim.new(0, GEO.RadiusInner) }, core)
	addStroke(core, THEME.CoreStroke, 1, 0)

	-- Draggable compact header bar
	local header = create("Frame", {
		Name = "Header",
		Position = UDim2.fromOffset(GEO.PadX, GEO.PadY - 2),
		Size = UDim2.new(1, -GEO.PadX * 2, 0, GEO.TopH),
		BackgroundTransparency = 1,
		Active = true,
	}, core)
	local statusDot = create("Frame", {
		Name = "StatusDot",
		AnchorPoint = Vector2.new(0, 0.5),
		Position = UDim2.new(0, 0, 0.5, 0),
		Size = UDim2.fromOffset(8, 8),
		BackgroundColor3 = if capability.ahl then THEME.Success else THEME.Danger,
		BorderSizePixel = 0,
	}, header)
	create("UICorner", { CornerRadius = UDim.new(0, 99) }, statusDot)

	local titleLbl = create("TextLabel", {
		Text = "AHL Exporter",
		Position = UDim2.fromOffset(16, 0),
		Size = UDim2.fromOffset(96, GEO.TopH),
		BackgroundTransparency = 1,
		TextColor3 = THEME.TextPrimary,
		Font = FONT_BOLD,
		TextSize = 13,
		TextXAlignment = ALIGN_LEFT,
	}, header)
	local metaLbl = create("TextLabel", {
		Text = "0.5.0 · " .. executorName,
		Position = UDim2.fromOffset(112, 0),
		Size = UDim2.new(1, -172, 0, GEO.TopH),
		BackgroundTransparency = 1,
		TextColor3 = THEME.TextMuted,
		Font = FONT_REG,
		TextSize = 12,
		TextXAlignment = ALIGN_LEFT,
		TextTruncate = TRUNC_END,
	}, header)

	local function makeIconBtn(glyph, rightOffset)
		local btn = create("TextButton", {
			Text = glyph,
			AnchorPoint = Vector2.new(1, 0.5),
			Position = UDim2.new(1, rightOffset, 0.5, 0),
			Size = UDim2.fromOffset(26, 26),
			BackgroundColor3 = THEME.ControlBg,
			BackgroundTransparency = 0.25,
			TextColor3 = THEME.TextMuted,
			Font = FONT_BOLD,
			TextSize = 14,
			BorderSizePixel = 0,
			AutoButtonColor = false,
			Selectable = true,
		}, header)
		create("UICorner", { CornerRadius = UDim.new(0, 6) }, btn)
		local st = addStroke(btn, THEME.CoreStroke, 1, 0.4)
		connectSafe(btn.MouseEnter, function()
			if btn.Active ~= false then
				tweenProps(btn, tweenInfoFast, {
					BackgroundColor3 = THEME.ControlHover,
					BackgroundTransparency = 0,
					TextColor3 = THEME.TextPrimary,
				})
			end
		end)
		connectSafe(btn.MouseLeave, function()
			tweenProps(
				btn,
				tweenInfoFast,
				{ BackgroundColor3 = THEME.ControlBg, BackgroundTransparency = 0.25, TextColor3 = THEME.TextMuted }
			)
		end)
		connectSafe(btn.SelectionGained, function()
			st.Color = THEME.FocusRing
			st.Thickness = 2
			st.Transparency = 0
		end)
		connectSafe(btn.SelectionLost, function()
			st.Color = THEME.CoreStroke
			st.Thickness = 1
			st.Transparency = 0.4
		end)
		return btn
	end
	local collapseBtn = makeIconBtn("-", -30)
	local close = makeIconBtn("x", 0)

	-- Body container (hidden cleanly when collapsed to floating pill)
	local bodyY = (GEO.PadY - 2) + GEO.TopH + GEO.Gap
	local body = create("Frame", {
		Name = "Body",
		Position = UDim2.fromOffset(GEO.PadX, bodyY),
		Size = UDim2.new(1, -GEO.PadX * 2, 1, -(bodyY + GEO.PadY)),
		BackgroundTransparency = 1,
	}, core)

	-- 1. Action Row: Primary ("Export .ahl") + Secondary ("Export Roblox place") side-by-side
	local ctaRow = create("Frame", {
		Name = "CtaRow",
		Position = UDim2.fromOffset(0, 0),
		Size = UDim2.new(1, 0, 0, GEO.CtaH),
		BackgroundTransparency = 1,
	}, body)

	local function makeActionBtn(text, isPrimary, pos, size, enabled)
		local baseBg = if not enabled then THEME.DisabledBg elseif isPrimary then THEME.Primary else THEME.ControlBg
		local hoverBg = if isPrimary then THEME.PrimaryHover else THEME.ControlHover
		local pressBg = if isPrimary then THEME.PrimaryPress else THEME.ControlPress
		local fgColor = if not enabled
			then THEME.TextDisabled
			elseif isPrimary then THEME.TextOnPrimary
			else THEME.TextPrimary
		local btn = create("TextButton", {
			Text = text,
			Position = pos,
			Size = size,
			BackgroundColor3 = baseBg,
			TextColor3 = fgColor,
			Font = if isPrimary then FONT_BOLD else FONT_MED,
			TextSize = 13,
			BorderSizePixel = 0,
			AutoButtonColor = false,
			Active = enabled,
			Selectable = enabled,
			TextTruncate = TRUNC_END,
		}, ctaRow)
		create("UICorner", { CornerRadius = UDim.new(0, GEO.RadiusControl) }, btn)
		local strokeColor = if not enabled
			then THEME.CoreStroke
			elseif isPrimary then THEME.PrimaryHover
			else THEME.ControlStroke
		local st = addStroke(btn, strokeColor, 1, if enabled then 0 else 0.5)
		connectSafe(btn.MouseEnter, function()
			if btn.Active then
				tweenProps(btn, tweenInfoFast, { BackgroundColor3 = hoverBg })
			end
		end)
		connectSafe(btn.MouseLeave, function()
			local targetBg = if not btn.Active
				then THEME.DisabledBg
				elseif isPrimary then THEME.Primary
				else THEME.ControlBg
			tweenProps(btn, tweenInfoFast, { BackgroundColor3 = targetBg })
		end)
		connectSafe(btn.MouseButton1Down, function()
			if btn.Active then
				tweenProps(btn, tweenInfoFast, { BackgroundColor3 = pressBg })
			end
		end)
		connectSafe(btn.MouseButton1Up, function()
			if btn.Active then
				tweenProps(btn, tweenInfoFast, { BackgroundColor3 = hoverBg })
			end
		end)
		connectSafe(btn.SelectionGained, function()
			st.Color = THEME.FocusRing
			st.Thickness = 2
			st.Transparency = 0
		end)
		connectSafe(btn.SelectionLost, function()
			st.Color = if btn.Active then strokeColor else THEME.CoreStroke
			st.Thickness = 1
			st.Transparency = if btn.Active then 0 else 0.5
		end)
		local function applyEnabled(isOn)
			btn.Active = isOn
			btn.AutoButtonColor = false
			pcall(function()
				btn.Selectable = isOn
			end)
			tweenProps(btn, tweenInfoFast, {
				BackgroundColor3 = if not isOn
					then THEME.DisabledBg
					elseif isPrimary then THEME.Primary
					else THEME.ControlBg,
				TextColor3 = if not isOn
					then THEME.TextDisabled
					elseif isPrimary then THEME.TextOnPrimary
					else THEME.TextPrimary,
			})
			st.Color = if isOn then strokeColor else THEME.CoreStroke
			st.Transparency = if isOn then 0 else 0.5
		end
		return btn, applyEnabled
	end

	local ahl, setAhlEnabled =
		makeActionBtn("Export .ahl", true, UDim2.new(0, 0, 0, 0), UDim2.new(0.47, -4, 1, 0), capability.ahl)
	local xml, setXmlEnabled = makeActionBtn(
		"Export Roblox place",
		false,
		UDim2.new(0.47, 4, 0, 0),
		UDim2.new(0.53, -4, 1, 0),
		capability.rbxlx
	)

	-- 2. Connected 3-Segment Decompile Mode Control (Auto | Bytecode | Native)
	local segY = GEO.CtaH + GEO.Gap
	local segTrack = create("Frame", {
		Name = "ModeSegment",
		Position = UDim2.fromOffset(0, segY),
		Size = UDim2.new(1, 0, 0, GEO.SegH),
		BackgroundColor3 = THEME.ControlBg,
		BorderSizePixel = 0,
	}, body)
	create("UICorner", { CornerRadius = UDim.new(0, GEO.RadiusControl) }, segTrack)
	addStroke(segTrack, THEME.CoreStroke, 1, 0)

	local modeOrder = { "auto", "bytecode", "native" }
	local modeShort = { auto = "Auto", bytecode = "Bytecode", native = "Native" }
	local modeHints = {
		auto = "Auto · hybrid decompile + offline Tovek fallback",
		bytecode = "Bytecode · fast dump for offline Tovek decompile",
		native = "Native · always invoke executor decompile",
	}
	local segButtons = {}
	local segStrokes = {}
	for idx, modeKey in ipairs(modeOrder) do
		local seg = create("TextButton", {
			Text = modeShort[modeKey],
			Position = UDim2.new((idx - 1) / 3, 3, 0, 3),
			Size = UDim2.new(1 / 3, -6, 1, -6),
			BackgroundColor3 = THEME.CoreBg,
			BackgroundTransparency = 1,
			TextColor3 = THEME.TextMuted,
			Font = FONT_MED,
			TextSize = 12,
			BorderSizePixel = 0,
			AutoButtonColor = false,
			Active = capability.ahl,
			Selectable = capability.ahl,
			TextXAlignment = ALIGN_CENTER,
		}, segTrack)
		create("UICorner", { CornerRadius = UDim.new(0, 5) }, seg)
		local sst = addStroke(seg, THEME.ControlStroke, 1, 1)
		segButtons[modeKey] = seg
		segStrokes[modeKey] = sst
		connectSafe(seg.SelectionGained, function()
			sst.Color = THEME.FocusRing
			sst.Thickness = 2
			sst.Transparency = 0
		end)
		connectSafe(seg.SelectionLost, function()
			local isSel = CONFIG.DecompileMode == modeKey
			sst.Color = THEME.ControlStroke
			sst.Thickness = 1
			sst.Transparency = if isSel then 0 else 1
		end)
	end

	-- 3. Compact contextual hint / warning line
	local hintY = segY + GEO.SegH + 6
	local info = create("TextLabel", {
		Text = "",
		Position = UDim2.fromOffset(0, hintY),
		Size = UDim2.new(1, 0, 0, hintH),
		BackgroundTransparency = 1,
		TextColor3 = if not capability.ahl then THEME.Danger elseif hasWarning then THEME.Warning else THEME.TextMuted,
		Font = FONT_REG,
		TextSize = 12,
		TextWrapped = true,
		TextXAlignment = ALIGN_LEFT,
		TextTruncate = TRUNC_END,
	}, body)

	local function refreshModeVisuals(isBusy)
		for _, modeKey in ipairs(modeOrder) do
			local seg = segButtons[modeKey]
			local sst = segStrokes[modeKey]
			local selected = (CONFIG.DecompileMode == modeKey)
			local enabled = (not isBusy) and capability.ahl
			seg.Active = enabled
			seg.AutoButtonColor = false
			pcall(function()
				seg.Selectable = enabled
			end)
			tweenProps(seg, tweenInfoFast, {
				BackgroundColor3 = if selected then THEME.CoreBg else THEME.ControlBg,
				BackgroundTransparency = if selected then 0 else 1,
				TextColor3 = if not enabled
					then THEME.TextDisabled
					elseif selected then THEME.TextPrimary
					else THEME.TextMuted,
			})
			pcall(function()
				seg.Font = if selected then FONT_BOLD else FONT_MED
			end)
			sst.Color = THEME.ControlStroke
			sst.Thickness = 1
			sst.Transparency = if selected and enabled then 0 else 1
		end
		if not hasWarning then
			info.Text = modeHints[CONFIG.DecompileMode] or modeHints.auto
		end
	end

	if not capability.ahl then
		info.Text = "Cannot export. Required: " .. table.concat(capability.missingCore, ", ")
	elseif not capability.rbxlx then
		info.Text = "RBXLX unavailable. Missing: " .. table.concat(capability.missingXml, ", ")
	elseif not available(api.decompile) then
		info.Text = "No decompile API: readable Source and bytecode dumps are used."
	else
		info.Text = modeHints[CONFIG.DecompileMode] or modeHints.auto
	end
	refreshModeVisuals(false)

	-- 4. Slim rounded progress rail + compact tabular status footer
	local railY = hintY + hintH + GEO.Gap
	local rail = create("Frame", {
		Name = "ProgressRail",
		Position = UDim2.fromOffset(0, railY),
		Size = UDim2.new(1, 0, 0, GEO.RailH),
		BackgroundColor3 = THEME.RailBg,
		BorderSizePixel = 0,
		ClipsDescendants = true,
	}, body)
	create("UICorner", { CornerRadius = UDim.new(0, 99) }, rail)
	uiProgress = create("Frame", {
		Size = UDim2.new(0, 0, 1, 0),
		BackgroundColor3 = THEME.Primary,
		BorderSizePixel = 0,
	}, rail)
	create("UICorner", { CornerRadius = UDim.new(0, 99) }, uiProgress)

	local statusY = railY + GEO.RailH + 6
	uiStatus = create("TextLabel", {
		Text = "Ready",
		Position = UDim2.fromOffset(0, statusY),
		Size = UDim2.new(1, 0, 0, GEO.StatusH),
		BackgroundTransparency = 1,
		TextColor3 = THEME.TextMuted,
		Font = FONT_MONO,
		TextSize = 12,
		TextWrapped = true,
		TextXAlignment = ALIGN_LEFT,
	}, body)

	-- Drag-anywhere top header (uses UserInputService so cursor never drops out)
	local dragging, dragStart, startPos = false, nil, nil
	connectSafe(header.InputBegan, function(input)
		local ut = input and input.UserInputType
		local isMouse = ut == safeEnum("UserInputType", "MouseButton1", nil)
		local isTouch = ut == safeEnum("UserInputType", "Touch", nil)
		if isMouse or isTouch then
			dragging = true
			dragStart = input.Position
			startPos = shell.Position
		end
	end)
	if okUis and UserInputService then
		connectSafe(UserInputService.InputChanged, function(input)
			if not dragging or not dragStart or not startPos then
				return
			end
			local ut = input and input.UserInputType
			local isMove = ut == safeEnum("UserInputType", "MouseMovement", nil)
			local isTouch = ut == safeEnum("UserInputType", "Touch", nil)
			if isMove or isTouch then
				local delta = input.Position - dragStart
				shell.Position = UDim2.new(
					startPos.X.Scale,
					startPos.X.Offset + delta.X,
					startPos.Y.Scale,
					startPos.Y.Offset + delta.Y
				)
			end
		end)
		connectSafe(UserInputService.InputEnded, function(input)
			local ut = input and input.UserInputType
			if
				ut == safeEnum("UserInputType", "MouseButton1", nil)
				or ut == safeEnum("UserInputType", "Touch", nil)
			then
				dragging = false
			end
		end)
	end

	-- 1-click collapse to sleek floating pill
	local collapsed = false
	local function setCollapsed(isMin)
		collapsed = isMin
		collapseBtn.Text = if isMin then "+" else "-"
		body.Visible = not isMin
		metaLbl.Visible = not isMin
		titleLbl.Size = UDim2.fromOffset(if isMin then 140 else 96, GEO.TopH)
		tweenProps(shell, tweenInfoMed, {
			Size = UDim2.fromOffset(
				if isMin then GEO.CollapsedWidth else GEO.Width,
				if isMin then collapsedH else expandedH
			),
		})
	end
	connectSafe(collapseBtn.Activated, function()
		setCollapsed(not collapsed)
	end)

	local busy = false
	setBusy = function(value)
		busy = value
		setAhlEnabled(not value and capability.ahl)
		setXmlEnabled(not value and capability.rbxlx)
		refreshModeVisuals(value)
		close.Active = not value
		if value then
			statusDot.BackgroundColor3 = THEME.FocusRing
			uiProgress.BackgroundColor3 = THEME.FocusRing
			uiProgress.Size = UDim2.new(0.03, 0, 1, 0)
			uiStatus.TextColor3 = THEME.TextPrimary
		else
			statusDot.BackgroundColor3 = if capability.ahl then THEME.Success else THEME.Danger
			uiProgress.BackgroundColor3 = THEME.Success
		end
	end

	for _, modeKey in ipairs(modeOrder) do
		connectSafe(segButtons[modeKey].Activated, function()
			if busy or not capability.ahl then
				return
			end
			CONFIG.DecompileMode = modeKey
			refreshModeVisuals(false)
		end)
	end

	uiFallback = function(reason)
		hasWarning = true
		info.TextColor3 = THEME.Warning
		info.Text = "Saved AHL fallback. RBXLX error: " .. reason
	end

	local function begin(format)
		if busy or not capability[format] then
			return
		end
		setBusy(true)
		task.spawn(function()
			local ok, result = pcall(oneExportAtATime, exportWithGuide, format)
			if not ok then
				statusDot.BackgroundColor3 = THEME.Danger
				uiProgress.BackgroundColor3 = THEME.Danger
				uiStatus.TextColor3 = THEME.Danger
				status("Export failed: " .. tostring(result), 0)
			end
			setBusy(false)
		end)
	end

	connectSafe(ahl.Activated, function()
		begin("ahl")
	end)
	connectSafe(xml.Activated, function()
		begin("roblox")
	end)
	local function teardown()
		if busy then
			return
		end
		for _, conn in ipairs(uiConns) do
			pcall(function()
				conn:Disconnect()
			end)
		end
		table.clear(uiConns)
		gui:Destroy()
		uiStatus = nil
		uiProgress = nil
	end
	connectSafe(close.Activated, teardown)
	if okUis and UserInputService then
		connectSafe(UserInputService.InputBegan, function(input, gameProcessed)
			if not gameProcessed and input and input.KeyCode == safeEnum("KeyCode", "Escape", nil) and not busy then
				setCollapsed(not collapsed)
			end
		end)
	end
	return true
end
env.__AHL_EXPORT_CAPABILITIES = capability
if not CONFIG.Headless and not CONFIG.OutputFormat then
	local ok, shown = pcall(showUI)
	if ok and shown then
		return { capabilities = capability, ui = true }
	end
	warn("[AHL Exporter] GUI unavailable; using AHL console fallback. " .. (ok and "" or tostring(shown)))
end
if not capability.ahl then
	local message = "Missing required API: " .. table.concat(capability.missingCore, ", ")
	warn("[AHL Exporter] " .. message)
	return { capabilities = capability, error = message }
end
local format = CONFIG.OutputFormat or "ahl"
if format ~= "ahl" and format ~= "rbxlx" and format ~= "roblox" and format ~= "legacy" then
	error("OutputFormat must be ahl, roblox, rbxlx or legacy")
end
return oneExportAtATime(exportWithGuide, format)
