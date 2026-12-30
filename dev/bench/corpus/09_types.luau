type Point = {x: number, y: number}
local function len(p: Point): number
	return math.sqrt(p.x * p.x + p.y * p.y)
end
local p: Point = {x = 3, y = 4}
print(len(p))
local function generic<T>(v: T): {T}
	return {v, v}
end
print(#generic("a"))
local s = (5 :: any) :: number
print(s + 1)
