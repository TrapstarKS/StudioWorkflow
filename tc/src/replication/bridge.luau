-- One end of the link between the server world and a client world.
-- In the server world it runs in each player's client VM. In a client world it runs in the server VM.
local Players = game:GetService("Players")
local RunService = game:GetService("RunService")

local FAULT = "StudioWorkflowReplication: "
local isServer = RunService:IsServer()
local localPlayer = if isServer then Players:GetPlayers()[1] else Players.LocalPlayer
-- The run gives client n the UserId -n.
local clientName = `client {-localPlayer.UserId}`
local route = if isServer then `from {clientName} to the server` else `from the server to {clientName}`

-- The limits of the queue in transport.rs. The two totals are for all clients together.
local MAX_MESSAGE_BYTES = 16 * 1024 * 1024
local MAX_PENDING_BYTES = 64 * 1024 * 1024
local MAX_PENDING_MESSAGES = 65536
-- Keeps writing and reading a frame's messages under the script timeout (10 s in world.rs).
local MAX_FRAME_VALUES = 1048576

-- Bytes charged for what a message holds besides its body.
local MESSAGE_BYTES = 128
-- An instance of the document, not only a reference.
local HOLDER_BYTES = 512
-- The largest attribute: a sequence of 20 keypoints.
local LEAF_BYTES = 352

local inbox = Instance.new("Folder")
local outbox = Instance.new("Folder")
local connections = {}
local waiting = {}
local callCount = 0
local broken = false
-- What is in the outbox, and how much may be.
local frame = { messages = 0, bytes = 0, values = 0, maxMessages = 0, maxBytes = 0 }

-- Values that attributes hold exactly.
local LEAVES = {
    BrickColor = true,
    CFrame = true,
    Color3 = true,
    ColorSequence = true,
    EnumItem = true,
    Font = true,
    NumberRange = true,
    NumberSequence = true,
    Rect = true,
    UDim = true,
    UDim2 = true,
    Vector2 = true,
}

-- Values that they do not, as the parts that build them again.
local COMPOSITES = {
    Axes = {
        split = function(value)
            local parts = {}
            for _, axis in { Enum.Axis.X, Enum.Axis.Y, Enum.Axis.Z } do
                if value[axis.Name] then
                    table.insert(parts, axis)
                end
            end
            return parts
        end,
        join = Axes.new,
    },
    Faces = {
        split = function(value)
            local parts = {}
            for _, face in Enum.NormalId:GetEnumItems() do
                if value[face.Name] then
                    table.insert(parts, face)
                end
            end
            return parts
        end,
        join = Faces.new,
    },
    PhysicalProperties = {
        split = function(value)
            return {
                value.Density,
                value.Friction,
                value.Elasticity,
                value.FrictionWeight,
                value.ElasticityWeight,
                value.AcousticAbsorption,
            }
        end,
        join = PhysicalProperties.new,
    },
    Ray = {
        split = function(value)
            return { value.Origin, value.Direction }
        end,
        join = Ray.new,
    },
    Region3 = {
        split = function(value)
            local center, half = value.CFrame.Position, value.Size / 2
            return { center - half, center + half }
        end,
        join = Region3.new,
    },
    Vector2int16 = {
        split = function(value)
            return { value.X, value.Y }
        end,
        join = Vector2int16.new,
    },
    Vector3int16 = {
        split = function(value)
            return { value.X, value.Y, value.Z }
        end,
        join = Vector3int16.new,
    },
}

-- Called before the copy it pays for. `values` counts work, not memory.
local function charge(target, bytes, values)
    target.bytes += bytes
    target.values += values

    if target.bytes > MAX_MESSAGE_BYTES then
        error(`a message {route} has more than {MAX_MESSAGE_BYTES} bytes: send less data at once`, 0)
    elseif frame.bytes + target.bytes > frame.maxBytes then
        error(`the messages {route} in one frame have more than {frame.maxBytes} bytes: send less per frame`, 0)
    elseif frame.values + target.values > MAX_FRAME_VALUES then
        error(`the messages {route} in one frame have too many values to copy: send smaller tables`, 0)
    end
end

local function write(target, value)
    local kind = typeof(value)
    local parts = target.parts

    if value == nil then
        charge(target, 1, 0)
        table.insert(parts, "n")
    elseif kind == "boolean" then
        charge(target, 1, 0)
        table.insert(parts, if value then "t" else "f")
    elseif kind == "number" then
        charge(target, 9, 0)
        table.insert(parts, "d" .. string.pack("<d", value))
    elseif kind == "string" then
        charge(target, 5 + #value, 0)
        table.insert(parts, "s" .. string.pack("<I4", #value))
        table.insert(parts, value)
    elseif kind == "buffer" then
        charge(target, 5 + buffer.len(value), 0)
        table.insert(parts, "b" .. string.pack("<I4", buffer.len(value)))
        table.insert(parts, buffer.tostring(value))
    elseif kind == "Vector3" then
        charge(target, 13, 0)
        table.insert(parts, "v" .. string.pack("<fff", value.X, value.Y, value.Z))
    elseif kind == "Instance" then
        charge(target, 1 + HOLDER_BYTES, 0)
        local holder = Instance.new("ObjectValue")
        holder.Value = value
        holder.Parent = target.message
        table.insert(parts, "i")
    elseif kind == "table" then
        local length, count = 0, 0
        for key in value do
            count += 1
            if type(key) == "number" then
                length = math.max(length, key)
            end
        end

        -- The reader makes room for the holes too.
        charge(target, 9, 2 * count + math.max(0, length - count))
        table.insert(parts, "[" .. string.pack("<I4I4", length, count))
        for key, item in value do
            write(target, key)
            write(target, item)
        end
    elseif LEAVES[kind] then
        target.leaves += 1
        -- Setting an attribute copies the ones that are already there.
        charge(target, 1 + LEAF_BYTES, target.leaves // 16)
        target.message:SetAttribute("v" .. target.leaves, value)
        table.insert(parts, "a")
    elseif COMPOSITES[kind] then
        charge(target, 2 + #kind, 0)
        table.insert(parts, "c" .. string.pack("<s1", kind))
        write(target, COMPOSITES[kind].split(value))
    else
        error(`a remote cannot carry {kind} between worlds`, 0)
    end
end

local function take(source, format)
    local fields = table.pack(string.unpack(format, source.body, source.position))
    source.position = fields[fields.n]
    return fields[1], fields[2], fields[3]
end

local function read(source)
    local tag = string.sub(source.body, source.position, source.position)
    source.position += 1

    if tag == "n" then
        return nil
    elseif tag == "t" then
        return true
    elseif tag == "f" then
        return false
    elseif tag == "d" then
        return (take(source, "<d"))
    elseif tag == "s" then
        return (take(source, "<s4"))
    elseif tag == "b" then
        return buffer.fromstring((take(source, "<s4")))
    elseif tag == "v" then
        return Vector3.new(take(source, "<fff"))
    elseif tag == "i" then
        source.items += 1
        return source.holders[source.items].Value
    elseif tag == "[" then
        local length, count = take(source, "<I4I4")
        -- With holes, # is only right while the items are in the array part.
        local result = if length > 0 then table.create(length) else {}
        for _ = 1, count do
            local key = read(source)
            result[key] = read(source)
        end
        return result
    elseif tag == "a" then
        source.leaves += 1
        return source.message:GetAttribute("v" .. source.leaves)
    elseif tag == "c" then
        local kind = take(source, "<s1")
        return COMPOSITES[kind].join(table.unpack(read(source)))
    end
    error(`{FAULT}a message could not be read`, 0)
end

-- Ends the run. The game may catch the error of a call it made, so this one has a thread of its own.
-- Only the first is told: the log holds so many lines, and the rest would push it out.
local function fail(reason)
    broken = true
    task.spawn(function()
        error(`{FAULT}{reason}`, 0)
    end)
end

local function fill(target, call, values)
    charge(target, MESSAGE_BYTES, values.n)
    for index = 1, values.n do
        write(target, values[index])
    end

    target.message:SetAttribute("Call", call)
    target.message:SetAttribute("Count", values.n)
    target.message:SetAttribute("Body", table.concat(target.parts))
end

-- Whether the message is in the outbox. If not, the run is over.
local function post(kind, remote, call, values)
    if broken then
        return false
    end

    -- The host takes everything in the outbox at once.
    if frame.messages == 0 or not outbox:FindFirstChildOfClass("ObjectValue") then
        local clients = math.max(1, #Players:GetPlayers())
        frame.messages, frame.bytes, frame.values = 0, 0, 0
        frame.maxMessages = MAX_PENDING_MESSAGES // clients
        -- A part for each end, because the VMs of the server world have only the document in common, and
        -- the game sees that. One message of the largest size always fits.
        frame.maxBytes = math.max(MAX_PENDING_BYTES // clients, MAX_MESSAGE_BYTES)
    end
    if frame.messages >= frame.maxMessages then
        fail(`there are more than {frame.maxMessages} messages {route} in one frame: send fewer`)
        return false
    end

    local message = Instance.new("ObjectValue")
    message.Name = kind
    message.Value = remote

    local target = { message = message, parts = {}, leaves = 0, bytes = 0, values = 0 }
    local ok, problem = pcall(fill, target, call, values)
    if not ok then
        message:Destroy()
        fail(tostring(problem))
        return false
    end

    frame.messages += 1
    frame.bytes += target.bytes
    frame.values += target.values
    message.Parent = outbox
    return true
end

-- Runs as the callback of a RemoteFunction: the answer comes from the other world.
local function ask(remote, ...)
    callCount += 1
    local call = callCount
    if not post("call", remote, call, table.pack(...)) then
        -- Nothing resumes it: the caller gets no error to catch while the run ends.
        coroutine.yield()
    end

    waiting[call] = coroutine.running()
    local values, failure = coroutine.yield()
    if not values then
        error(failure, 0)
    end
    return table.unpack(values, 1, values.n)
end

local function attach(item)
    -- Calling IsA on a server-only service can fail in the client VM.
    local class = item.ClassName
    if class == "RemoteFunction" then
        if isServer then
            item.OnServerInvoke = function(_, ...)
                return ask(item, ...)
            end
        else
            item.OnClientInvoke = function(...)
                return ask(item, ...)
            end
        end
    elseif class == "RemoteEvent" or class == "UnreliableRemoteEvent" then
        local id = item:GetDebugId()
        if connections[id] and connections[id].Connected then
            return
        end

        if isServer then
            connections[id] = item.OnServerEvent:Connect(function(_, ...)
                post("event", item, 0, table.pack(...))
            end)
        else
            connections[id] = item.OnClientEvent:Connect(function(...)
                post("event", item, 0, table.pack(...))
            end)
        end
    end
end

local function resume(call, ...)
    local thread = waiting[call]
    waiting[call] = nil
    if thread then
        task.spawn(thread, ...)
    end
end

local handlers = {}

function handlers.event(remote, _, values)
    if isServer then
        remote:FireClient(localPlayer, table.unpack(values, 1, values.n))
    else
        remote:FireServer(table.unpack(values, 1, values.n))
    end
end

function handlers.call(remote, call, values)
    task.spawn(function()
        local results = table.pack(pcall(function()
            if isServer then
                return remote:InvokeClient(localPlayer, table.unpack(values, 1, values.n))
            end
            return remote:InvokeServer(table.unpack(values, 1, values.n))
        end))

        if results[1] then
            post("reply", remote, call, table.pack(table.unpack(results, 2, results.n)))
        else
            post("failure", remote, call, { n = 1, tostring(results[2]) })
        end
    end)
end

function handlers.reply(_, call, values)
    resume(call, values)
end

function handlers.failure(_, call, values)
    resume(call, nil, values[1])
end

function handlers.character(player, _, values)
    player.Character = values[1]
end

local function drain()
    for _, message in inbox:GetChildren() do
        local source = {
            message = message,
            body = message:GetAttribute("Body"),
            holders = message:GetChildren(),
            position = 1,
            items = 0,
            leaves = 0,
        }
        -- The document would keep its copy until every message was handled.
        message:SetAttribute("Body", nil)

        local values = { n = message:GetAttribute("Count") }
        for index = 1, values.n do
            values[index] = read(source)
        end

        local kind, remote, call = message.Name, message.Value, message:GetAttribute("Call")
        message:Destroy()
        -- The game's code runs next, and it can post as much again.
        source.body = nil
        handlers[kind](remote, call, values)
    end
end

game.DescendantAdded:Connect(attach)
for _, item in game:GetDescendants() do
    attach(item)
end

_G.studioWorkflowReplication = {
    ports = `{inbox:GetDebugId()} {outbox:GetDebugId()} {localPlayer:GetDebugId()}`,
    drain = drain,
}
