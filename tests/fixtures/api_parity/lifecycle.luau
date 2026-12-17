local holder = Instance.new("Folder")
local root = Instance.new("Folder")
root.Parent = holder
local kept = Instance.new("Folder")
kept.Name = "Kept"
kept.Parent = root
local excluded = Instance.new("Folder")
excluded.Name = "Excluded"
excluded.Archivable = false
excluded.Parent = root

local copy = assert(root:Clone())
local child = copy:FindFirstChild("Kept")
local result = {
    copied = child ~= nil and child ~= kept,
    skipped = copy:FindFirstChild("Excluded") == nil,
}
root:Destroy()
result.detached = root.Parent == nil and kept.Parent == nil and excluded.Parent == nil
result.locked = not pcall(function()
    kept.Parent = holder
end)
result.survived = child ~= nil and child.Parent == copy
copy:Destroy()
holder:Destroy()
return result
