local state = {score = 0, lives = 3, level = 1, log = {}}
local function event(kind, value)
	if kind == "hit" then
		state.lives -= 1
		if state.lives <= 0 then
			table.insert(state.log, "gameover")
			return false
		end
	elseif kind == "coin" then
		state.score += value * state.level
		if state.score >= 100 * state.level then
			state.level += 1
			table.insert(state.log, "level" .. state.level)
		end
	elseif kind == "bonus" then
		for i = 1, value do
			state.score += i
		end
	else
		table.insert(state.log, "unknown:" .. tostring(kind))
	end
	return true
end
local events = {{"coin", 50}, {"coin", 60}, {"hit"}, {"bonus", 5}, {"warp"}, {"coin", 200}, {"hit"}, {"hit"}, {"coin", 1}}
for _, e in events do
	if not event(e[1], e[2]) then break end
end
print(state.score, state.lives, state.level, table.concat(state.log, ","))
