local M = {}
local private = 0
local function helper(v) private += v; return private end
function M.add(v) return helper(v) end
function M.get() return private end
M.const = {PI2 = math.floor(math.pi * 200), NAME = "mod"}
M.sub = {}
function M.sub.deep(x) return x .. M.const.NAME end
M.add(3); M.add(4)
print(M.get(), M.const.PI2, M.sub.deep("a"))
return M
