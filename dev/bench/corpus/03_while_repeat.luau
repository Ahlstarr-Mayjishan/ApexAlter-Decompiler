local n, steps = 27, 0
while n ~= 1 do
	if n % 2 == 0 then n = n // 2 else n = 3 * n + 1 end
	steps += 1
end
print("collatz", steps)
local x = 0
repeat
	local y = x * 2
	x += 1
until y > 10
print("repeat", x)
