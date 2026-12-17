local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local function add(className, name, parent)
    local item = Instance.new(className)
    item.Name = name
    item.Parent = parent
    return item
end

if args.action == "create" then
    local crate = Instance.new("Folder")
    crate.Name = "Crate"
    add("StringValue", "State", crate).Value = "created"
    add("Folder", "Old", crate)
    crate.Parent = ReplicatedStorage
elseif args.action == "change" then
    local crate = ReplicatedStorage.Crate
    crate.State.Value = "changed"
    crate.Old:Destroy()
    add("Folder", "New", crate)
elseif args.action == "destroy" then
    ReplicatedStorage.Crate:Destroy()
end

local crates = 0
for _, child in ReplicatedStorage:GetChildren() do
    if child.Name == "Crate" then
        crates += 1
    end
end
local crate = ReplicatedStorage:FindFirstChild("Crate")
-- A local tag survives a property delta, but not a crate that was cloned again.
if crate and args.tag then
    crate:SetAttribute("SeenBy", Players.LocalPlayer.UserId)
end
return {
    crates = crates,
    state = if crate then crate.State.Value else "none",
    old = crate ~= nil and crate:FindFirstChild("Old") ~= nil,
    new = crate ~= nil and crate:FindFirstChild("New") ~= nil,
    tag = crate and crate:GetAttribute("SeenBy") or 0,
}
