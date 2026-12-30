local __buf = {}
local function W(...) for i = 1, select("#", ...) do table.insert(__buf, tostring((select(i, ...)))) end end
local function f(a, b, c)
	if (a and b) or (not a and c) then return 1 end
	if a and not (b or c) then return 2 end
	return 3
end
for _, a in {true, false} do
	for _, b in {true, false} do
		for _, c in {true, false} do
			W(f(a, b, c), " ")
		end
	end
end
print(table.concat(__buf)); table.clear(__buf)
local x = nil
local y = x or "default"
local z = x and x.field or "none"
print(y, z, (nil or false), (false and nil))
local n = 7
print(n > 3 and n < 10, n == 7 and "seven" or "other")
