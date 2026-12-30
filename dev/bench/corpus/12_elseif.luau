local __buf = {}
local function W(...) for i = 1, select("#", ...) do table.insert(__buf, tostring((select(i, ...)))) end end
local function grade(s)
	if s >= 90 then
		return "A"
	elseif s >= 80 then
		return "B"
	elseif s >= 70 then
		if s % 2 == 0 then return "C+" end
		return "C"
	else
		local r = "F"
		if s < 30 then r ..= "-" end
		return r
	end
end
for _, s in {95, 85, 72, 71, 50, 10} do W(grade(s), " ") end
print(table.concat(__buf)); table.clear(__buf)
