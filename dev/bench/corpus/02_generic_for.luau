local t = {a = 1, b = 2, c = 3}
local keys = {}
for k, v in pairs(t) do table.insert(keys, k .. "=" .. v) end
table.sort(keys)
print(table.concat(keys, " "))
local arr = {"x", "y", "z"}
for i, v in ipairs(arr) do print(i, v) end
for i, v in arr do print("gen", i, v) end
local function range(n)
	local i = 0
	return function()
		i += 1
		if i <= n then return i end
		return nil
	end
end
for v in range(4) do print("range", v) end
