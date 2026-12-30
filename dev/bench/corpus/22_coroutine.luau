local gen = coroutine.wrap(function(n)
	for i = 1, n do coroutine.yield(i * i) end
	return "done"
end)
print(gen(4), gen(), gen(), gen(), gen())
local co = coroutine.create(function(a, b)
	local c = coroutine.yield(a + b)
	local d, e = coroutine.yield(c * 2)
	return d + e
end)
print(coroutine.resume(co, 1, 2))
print(coroutine.resume(co, 10))
print(coroutine.resume(co, 3, 4))
print(coroutine.status(co))
