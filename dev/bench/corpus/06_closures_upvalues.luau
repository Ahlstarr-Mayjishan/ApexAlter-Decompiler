local function counter(start)
	local c = start
	return function(step)
		c = c + (step or 1)
		return c
	end, function() return c end
end
local inc, get = counter(10)
inc(); inc(5)
print("counter", get())
local fns = {}
for i = 1, 3 do
	fns[i] = function() return i * 10 end
end
print(fns[1](), fns[2](), fns[3]())
local acc = 0
local function add(v) acc += v end
for _, v in {4, 5, 6} do add(v) end
print("acc", acc)
local function outer()
	local a = 1
	local function mid()
		local b = 2
		return function() a += 1; b += a; return a + b end
	end
	return mid()
end
local f = outer()
print(f(), f(), f())
