local function block(name, y)
    local part = Instance.new("Part")
    part.Name = name
    part.Anchored = true
    part.Size = Vector3.new(4, 2, 4)
    part.Position = Vector3.new(64, y, 64)
    part.CanCollide = false
    part.Parent = workspace
    return part
end

local near = block("Near", 8)
local far = block("Far", 4)
local params = RaycastParams.new()
params.FilterType = Enum.RaycastFilterType.Include
params.FilterDescendantsInstances = { near, far }
local function hit()
    local result = workspace:Raycast(Vector3.new(64, 12, 64), Vector3.new(0, -16, 0), params)
    return if result then result.Instance.Name else "miss"
end

task.wait()
local before = hit()
near.CanQuery = false
task.wait()
local after = hit()
near:Destroy()
far:Destroy()
return { before = before, after = after }
