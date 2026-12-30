local function fib(n)
	if n < 2 then return n end
	return fib(n - 1) + fib(n - 2)
end
print(fib(20))
local function hanoi(n, a, b, c, moves)
	if n == 0 then return moves end
	moves = hanoi(n - 1, a, c, b, moves)
	moves += 1
	return hanoi(n - 1, c, b, a, moves)
end
print(hanoi(10, "a", "b", "c", 0))
local even, odd
function even(n) if n == 0 then return true end return odd(n - 1) end
function odd(n) if n == 0 then return false end return even(n - 1) end
print(even(10), odd(7))
