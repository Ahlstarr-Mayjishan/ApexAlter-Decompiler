local function count(...)
	return select("#", ...)
end
print(count(), count(nil), count(1, nil, 3))
local function sum(...)
	local s = 0
	for _, v in {...} do s += v end
	return s, ...
end
print(sum(1, 2, 3))
local function pack2(...)
	local t = table.pack(...)
	return t.n, t[1], t[t.n]
end
print(pack2("a", "b", "c"))
local function last(...)
	return (select(-1, ...))
end
print(last(9, 8, 7))
