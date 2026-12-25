-- Runs what the MCP server sends to execute_luau in a small place, with only Lune.
-- lune run studio_instances.luau INPUT: { code, tree = { service = { {name, class, children, locked} } } } -> { reply, tree, recordings }
local fs = require("@lune/fs")
local luau = require("@lune/luau")
local process = require("@lune/process")
local roblox = require("@lune/roblox")
local serde = require("@lune/serde")
local task = require("@lune/task")

local input = serde.decode("json", fs.readFile(process.args[1]))
local recordings = {}

roblox.implementMethod("HttpService", "JSONDecode", function(_, text)
    return serde.decode("json", text)
end)
roblox.implementMethod("HttpService", "JSONEncode", function(_, value)
    return serde.encode("json", value)
end)
roblox.implementMethod("ChangeHistoryService", "TryBeginRecording", function(_, name)
    table.insert(recordings, { name = name })
    return tostring(#recordings)
end)
roblox.implementMethod("ChangeHistoryService", "FinishRecording", function(_, identifier, operation)
    recordings[tonumber(identifier)].finish = operation.Name
end)

-- Lune keeps any number. This one is clamped, as Studio does with most of them.
local slope = 89
roblox.implementProperty("Humanoid", "Slope", function()
    return slope
end, function(_, value)
    slope = math.clamp(value, 0, 89)
end)
roblox.implementProperty("Humanoid", "LongId", function()
    return 125367368550847
end)

local place = roblox.Instance.new("DataModel")
place.PlaceId = 7

local function build(parent, items)
    for _, item in items do
        local instance = roblox.Instance.new(item.class)
        instance.Name = item.name
        instance.Parent = parent
        build(instance, item.children or {})
    end
end

for service, items in input.tree do
    build(place:GetService(service), items)
end

local function dump(parent)
    local list = {}
    for _, child in parent:GetChildren() do
        table.insert(list, {
            name = child.Name,
            class = child.ClassName,
            children = dump(child),
            anchored = if child:IsA("BasePart") then child.Anchored else nil,
        })
    end
    return list
end

local run = luau.load(input.code, {
    debugName = "execute_luau",
    environment = { game = place, Instance = roblox.Instance, Enum = roblox.Enum, Vector3 = roblox.Vector3,
        Vector2 = roblox.Vector2, Color3 = roblox.Color3, CFrame = roblox.CFrame, UDim = roblox.UDim,
        UDim2 = roblox.UDim2, BrickColor = roblox.BrickColor, typeof = roblox.typeof or typeof, task = task },
})
local reply = run()
local tree = {}
for service in input.tree do
    tree[service] = dump(place:GetService(service))
end
print(serde.encode("json", { reply = reply, tree = tree, recordings = recordings }))
