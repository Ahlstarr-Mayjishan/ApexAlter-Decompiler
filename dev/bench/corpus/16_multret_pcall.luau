local function div(a, b)
	if b == 0 then error("division by zero", 0) end
	return a // b, a % b
end
print(div(17, 5))
local ok, err = pcall(div, 1, 0)
print(ok, err)
local ok2, q, r = pcall(div, 20, 6)
print(ok2, q, r)
print(xpcall(function() error({code = 7}) end, function(e) return e.code end))
local function three() return 1, 2, 3 end
local a, b = three()
local t = {three(), three()}
print(a, b, #t, (three()))
