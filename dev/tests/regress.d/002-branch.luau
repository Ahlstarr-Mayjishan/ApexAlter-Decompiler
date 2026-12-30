--== false-and-nil
local function selectValue(value)
	if value == nil then
		return "missing"
	end
	return value
end
print(selectValue(nil), selectValue(false), selectValue(0))
