local function process(list)
	local result = {}
	local i = 1
	while i <= #list do
		local v = list[i]
		if type(v) == "number" then
			if v < 0 then
				i += 1
				continue
			elseif v == 0 then
				break
			end
			local acc = 0
			for k = 1, v do
				if k % 2 == 0 then acc += k else acc -= 1 end
			end
			table.insert(result, acc)
		elseif type(v) == "string" then
			repeat
				v = v:sub(2)
			until #v <= 2
			table.insert(result, v)
		else
			table.insert(result, "?")
		end
		i += 1
	end
	return result
end
print(table.concat(process({3, -1, "hello", true, 6, 0, 99}), ","))
