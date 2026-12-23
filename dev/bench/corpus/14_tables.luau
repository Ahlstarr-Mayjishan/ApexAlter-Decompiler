local t = {1, 2, 3, x = "a", ["y z"] = "b", [10] = "ten", nested = {deep = {true}}}
print(#t, t.x, t["y z"], t[10], t.nested.deep[1])
local mixed = {10, 20, n = 2, 30}
print(mixed[3], mixed.n)
local big = {}
for i = 1, 50 do big[i] = i end
print(#big, big[50])
local m = {[1] = "one", [2] = "two"}
print(m[1], m[2])
t.x, t.y = t.y, t.x
print(t.x, t.y)
