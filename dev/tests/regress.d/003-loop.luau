--== loop-continue
local sum = 0
for index, value in ipairs({ 7, 2, 9, 4 }) do
	if index % 2 == 0 then
		continue
	end
	sum += value
end
print(sum)
