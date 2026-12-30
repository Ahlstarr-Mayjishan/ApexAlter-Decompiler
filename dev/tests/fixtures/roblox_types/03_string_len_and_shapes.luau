local function isBlank(p1)
	return #p1 == 0
end

local function sliceTail(p1)
	if #p1 <= 1 then
		return p1
	end
	return p1:sub(2, #p1)
end

local function appendEntry(p1, p2)
	table.insert(p1, p2 .. "!")
end

assert(isBlank("") == true)
assert(isBlank({ 1 }) == false)
assert(sliceTail("roblox") == "oblox")
local list = {}
appendEntry(list, "ok")
assert(#list == 1)
