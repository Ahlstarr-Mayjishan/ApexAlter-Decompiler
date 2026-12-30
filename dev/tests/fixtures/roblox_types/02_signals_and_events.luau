local part = Instance.new("Part")
part.Touched:Connect(function(p1)
	local _ = p1.Position
end)

local Players = game:GetService("Players")
Players.PlayerAdded:Connect(function(p1)
	p1.CharacterAdded:Once(function(p2)
		local _ = p2:FindFirstChildOfClass("Humanoid")
	end)
	p1.CharacterAdded:Fire(Instance.new("Model"))
end)

local RunService = game:GetService("RunService")
RunService.Heartbeat:Connect(function(p1)
	local _ = p1 * 60
end)

local UIS = game:GetService("UserInputService")
UIS.InputBegan:Connect(function(p1, p2)
	if not p2 then
		local _ = p1
	end
end)

local hum = Instance.new("Humanoid")
hum.StateChanged:Connect(function(p1, p2)
	local _ = p1 ~= p2
end)

part.Touched:Fire(Instance.new("Part"))
Players.PlayerAdded:Fire(Instance.new("Player"))
RunService.Heartbeat:Fire(0.016)
UIS.InputBegan:Fire(Instance.new("InputObject"), false)
hum.StateChanged:Fire(Enum.HumanoidStateType.Running, Enum.HumanoidStateType.Jumping)
