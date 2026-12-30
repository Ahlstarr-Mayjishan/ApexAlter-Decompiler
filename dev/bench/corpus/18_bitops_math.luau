print(bit32.band(0xFF, 0x0F), bit32.bor(1, 2, 4), bit32.bxor(5, 3), bit32.lshift(1, 10), bit32.rshift(1024, 3))
print(7 // 2, -7 // 2, 7 % 3, -7 % 3, 2 ^ 10, 10 / 4)
print(math.floor(3.7), math.ceil(3.2), math.max(1, 9, 3), math.min(4, 2), math.abs(-5))
print(math.clamp(15, 0, 10), math.sign(-3), math.round(2.5))
local x = 10
x -= 3; x *= 2; x /= 7; x ^= 3; x %= 5
print(x)
local s = "a"; s ..= "b"; print(s)
