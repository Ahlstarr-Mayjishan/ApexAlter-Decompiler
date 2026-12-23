local Account = {}
Account.__index = Account
function Account.new(owner, balance)
	return setmetatable({owner = owner, balance = balance or 0}, Account)
end
function Account:deposit(v)
	self.balance += v
	return self
end
function Account:describe()
	return self.owner .. ":" .. self.balance
end
local acc = Account.new("ann", 10)
acc:deposit(5):deposit(7)
print(acc:describe())
local vec = setmetatable({}, {
	__add = function(a, b) return a.v + b.v end,
	__tostring = function() return "vec" end,
	__index = function(_, k) return k .. "!" end,
})
vec.v = 3
print(vec + vec, tostring(vec), vec.missing)
