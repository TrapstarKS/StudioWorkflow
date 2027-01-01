-- Runs what the MCP server sends to execute_luau in a small place, with only Lune.
-- lune run studio_instances.luau INPUT: { code, place, tree = { service = { {name, class, children, attributes} } } }
--     -> { reply, tree, services, recordings }
local fs = require("@lune/fs")
local luau = require("@lune/luau")
local process = require("@lune/process")
local roblox = require("@lune/roblox")
local serde = require("@lune/serde")
local task = require("@lune/task")

local input = serde.decode("json", fs.readFile(process.args[1]))
local recordings = {}
local active = not input.play and not input.runtime
local editorText = {}
local place = roblox.Instance.new("DataModel")
place.PlaceId = input.place or 7
place:GetService("StudioTestService").EditModeActive = not input.play

roblox.implementMethod("RunService", "IsEdit", function()
    return not input.runtime
end)
roblox.implementMethod("RunService", "IsServer", function()
    return input.runtime == "Server"
end)
roblox.implementMethod("RunService", "IsClient", function()
    return input.runtime == "Client"
end)

roblox.implementMethod("HttpService", "JSONDecode", function(_, text)
    return serde.decode("json", text)
end)
roblox.implementMethod("HttpService", "JSONEncode", function(_, value)
    return serde.encode("json", value)
end)
roblox.implementMethod("ScriptEditorService", "GetEditorSource", function(_, instance)
    return editorText[instance] or instance.Source
end)
roblox.implementMethod("ChangeHistoryService", "TryBeginRecording", function(_, name)
    if input.recording == "busy" then
        return nil
    elseif input.recording == "unavailable" then
        error("recording unavailable")
    end
    if input.recording == "interrupted" then
        active = false
        place:GetService("StudioTestService").EditModeActive = false
    end
    table.insert(recordings, { name = name })
    return tostring(#recordings)
end)
roblox.implementMethod("ChangeHistoryService", "FinishRecording", function(_, identifier, operation)
    recordings[tonumber(identifier)].finish = operation.Name
    if input.recording == "broken" then
        error("cannot finish")
    end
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

-- What Studio makes of a value: a size within its limits, 8 bits for each channel of a color, perpendicular axes.
local function property(name, value, change)
    roblox.implementProperty("Humanoid", name, function()
        return value
    end, function(_, wanted)
        local locked
        value, locked = change(wanted, value)
        if locked then
            error("locked")
        end
    end)
end

property("Extent", roblox.Vector3.new(4, 1, 4), function(wanted)
    return roblox.Vector3.new(math.clamp(wanted.X, 0.001, 2048), math.clamp(wanted.Y, 0.001, 2048),
        math.clamp(wanted.Z, 0.001, 2048))
end)
property("Tone", roblox.Color3.new(0, 0, 0), function(wanted)
    return roblox.Color3.new(wanted.R * 255 // 1 / 255, wanted.G * 255 // 1 / 255, wanted.B * 255 // 1 / 255)
end)
property("Pose", roblox.CFrame.new(1, 2, 3), function(wanted)
    local x, y, z, a, b, c, d, e, f, g, h, i = wanted:GetComponents()
    return roblox.CFrame.new(if x > 4000 then x + 9 else x, y, z, a + 0.0003, b, c, d, e, f, g, h, i)
end)
-- 5 breaks each of these. Only the first takes its old value back whole.
property("Shaky", 1, function(wanted)
    return wanted, wanted == 5
end)
property("Drifting", roblox.Vector3.new(5000, 1, 1), function(wanted)
    return if wanted.X == 5000 then roblox.Vector3.new(5009, 1, 1) else wanted, wanted.X == 5
end)
property("Stuck", 1, function(wanted, value)
    return if value == 1 then wanted else value, wanted == 5 or value == 5
end)
property("Almost", 5000000, function(wanted)
    return wanted + 1, wanted == 5
end)
property("Expires", 1, function(wanted)
    active = false
    return wanted
end)

local function build(parent, items)
    for _, item in items do
        local instance = roblox.Instance.new(item.class)
        instance.Name = item.name
        if item.archivable == false then
            instance.Archivable = false
        end
        if item.source then
            instance.Source = item.source
            editorText[instance] = item.editor
        end
        if item.guid then
            instance.ScriptGuid = item.guid
        end
        for name, value in item.attributes or {} do
            instance:SetAttribute(name, value)
        end
        for _, tag in item.tags or {} do
            instance:AddTag(tag)
        end
        instance.Parent = parent
        build(instance, item.children or {})
    end
end

for service, items in input.tree do
    build(place:GetService(service), items)
end

if input.reference then
    property("IgnoredReference", place:GetService("Workspace"):GetChildren()[1], function(_, value)
        return value
    end)
end

local function dump(parent)
    local list = {}
    for _, child in parent:GetChildren() do
        table.insert(list, {
            name = child.Name,
            class = child.ClassName,
            children = dump(child),
            anchored = if child:IsA("BasePart") then child.Anchored else nil,
            source = if child:IsA("LuaSourceContainer") then child.Source else nil,
            tags = if input.metadata then child:GetTags() else nil,
            attributes = if input.metadata then child:GetAttributes() else nil,
        })
    end
    return list
end

local code = if input.payload then "local REQUEST, checkRequest = ...\n" .. input.code else input.code
local run = luau.load(code, {
    debugName = "execute_luau",
    environment = { game = place, Instance = roblox.Instance, Enum = roblox.Enum, Vector3 = roblox.Vector3,
        Vector2 = roblox.Vector2, Color3 = roblox.Color3, CFrame = roblox.CFrame, UDim = roblox.UDim,
        UDim2 = roblox.UDim2, BrickColor = roblox.BrickColor, typeof = roblox.typeof or typeof, task = task },
})
local reply = run(input.payload, function()
    if input.onAttach then
        local workspace = place:GetService("Workspace")
        local children = workspace:GetChildren()
        if input.onAttach == "detachTarget" and #children[2]:GetChildren() > 0 then
            children[2].Parent = nil
            input.onAttach = nil
        elseif #children > #input.tree.Workspace then
            local child = children[#children]:GetChildren()[1]
            child.Parent = if input.onAttach == "move" then workspace else nil
            input.onAttach = nil
        end
    end
    if not active then
        error("old session", 0)
    end
end)
local tree = {}
for service in input.tree do
    tree[service] = dump(place:GetService(service))
end
local services = {}
for _, service in place:GetChildren() do
    services[service.ClassName] = service.Name
end
print(serde.encode("json", { reply = reply, tree = tree, services = services, recordings = recordings }))
