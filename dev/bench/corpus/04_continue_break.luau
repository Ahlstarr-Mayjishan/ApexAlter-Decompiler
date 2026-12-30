local out = {}
for i = 1, 20 do
	if i % 3 == 0 then continue end
	if i > 14 then break end
	table.insert(out, i)
end
print(table.concat(out, ","))
local j = 0
while true do
	j += 1
	if j % 2 == 1 then continue end
	if j >= 10 then break end
	out[#out + 1] = j * 100
end
print(#out, out[#out])
