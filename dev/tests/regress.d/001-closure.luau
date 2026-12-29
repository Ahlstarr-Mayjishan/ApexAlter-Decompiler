--== captured-state
local function counter(start)
	return function(step)
		start += step
		return start
	end
end
local advance = counter(10)
print(advance(2), advance(-3))
