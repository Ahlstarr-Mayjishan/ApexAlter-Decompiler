local obj = setmetatable({}, {__iter = function(t)
	local i = 0
	return function()
		i += 1
		if i <= 3 then return i, i * 3 end
		return nil
	end
end})
for k, v in obj do print("iter", k, v) end
local nested = {{1, 2}, {3, 4}}
local total = 0
for _, row in nested do for _, v in row do total += v end end
print(total)
