local function classify(n)
	return if n < 0 then "neg" elseif n == 0 then "zero" elseif n < 10 then "small" else "big"
end
for _, v in {-5, 0, 3, 100} do print(v, classify(v)) end
local a = 5
local b = if a > 3 then a * 2 else a / 2
print(b)
