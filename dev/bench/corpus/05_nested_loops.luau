local found
for i = 1, 9 do
	for j = 1, 9 do
		for k = 1, 9 do
			if i * j * k == 210 and i < j and j < k then
				found = string.format("%d,%d,%d", i, j, k)
				break
			end
		end
		if found then break end
	end
	if found then break end
end
print(found)
local grid = {}
for y = 1, 3 do
	grid[y] = {}
	for x = 1, 4 do
		grid[y][x] = (x + y) % 2 == 0 and "#" or "."
	end
	print(table.concat(grid[y]))
end
