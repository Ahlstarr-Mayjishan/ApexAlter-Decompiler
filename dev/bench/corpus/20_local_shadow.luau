local x = 1
do
	local x = x + 1
	print("inner", x)
	do
		local x = x * 10
		print("innermost", x)
	end
end
print("outer", x)
local a, b, c = 1, 2
print(a, b, c)
local function swap(p, q) return q, p end
a, b = swap(a, b)
print(a, b)
local t = {}
for i = 1, 3 do local i = i * 2; t[#t + 1] = i end
print(table.concat(t, ","))
