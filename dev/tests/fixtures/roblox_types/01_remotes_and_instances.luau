local function sendAttack(p1, p2, p3)
	local folder = p3:WaitForChild("Config")
	if p2.Stamina > 0 then
		p1:FireServer(p2.WeaponId, folder.Name)
	end
end

local function fetchInventory(p1, p2)
	p2.Parent = workspace
	return p1:InvokeServer(p2:GetAttribute("Slot"))
end

local rem = Instance.new("RemoteEvent")
local rf = Instance.new("RemoteFunction")
local holder = Instance.new("Folder")
local item = Instance.new("Part")
item:SetAttribute("Slot", 2)
sendAttack(rem, { Stamina = 25, WeaponId = "Katana" }, holder)
fetchInventory(rf, item)
