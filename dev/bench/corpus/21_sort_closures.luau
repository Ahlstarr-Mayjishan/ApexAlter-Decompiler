local __buf = {}
local function W(...) for i = 1, select("#", ...) do table.insert(__buf, tostring((select(i, ...)))) end end
local people = {
	{name = "bo", age = 30}, {name = "al", age = 25}, {name = "cy", age = 30}, {name = "di", age = 20},
}
table.sort(people, function(a, b)
	if a.age ~= b.age then return a.age > b.age end
	return a.name < b.name
end)
for _, p in people do W(p.name, p.age, " ") end
print(table.concat(__buf)); table.clear(__buf)
local function memoize(f)
	local cache = {}
	return function(n)
		local v = cache[n]
		if v == nil then v = f(n); cache[n] = v end
		return v
	end
end
local calls = 0
local sq = memoize(function(n) calls += 1; return n * n end)
sq(4); sq(4); sq(5)
print(calls, sq(5))
