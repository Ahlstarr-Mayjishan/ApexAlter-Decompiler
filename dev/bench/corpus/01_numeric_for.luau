local s = 0
for i = 1, 10 do s += i end
for i = 10, 1, -2 do s = s * 2 - i end
for i = 0.5, 2.5, 0.5 do s += i end
print("sum", s)
local t = {}
for i = 1, 5 do t[i] = i * i end
print(table.concat(t, ","))
