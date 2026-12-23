local handlers = {}
for i = 1, 3 do
	local count = 0
	handlers[i] = {
		inc = function() count += i; return count end,
		get = function() return count end,
	}
end
handlers[1].inc(); handlers[2].inc(); handlers[2].inc(); handlers[3].inc()
print(handlers[1].get(), handlers[2].get(), handlers[3].get())
local x = 0
local function bump() x += 1 end
while x < 5 do bump() end
print(x)
