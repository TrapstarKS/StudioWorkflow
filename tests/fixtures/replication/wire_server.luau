local ReplicatedStorage = game:GetService("ReplicatedStorage")
local ServerStorage = game:GetService("ServerStorage")

local trace = Instance.new("StringValue")
trace.Name = "Trace"
trace.Parent = ServerStorage

local wire = Instance.new("RemoteEvent")
wire.Name = "Wire"
wire.OnServerEvent:Connect(function(sender, ...)
    local sequence, claimed = ...
    trace.Value ..= `{sender.UserId}/{sequence}/{claimed}/{select("#", ...)};`
end)
wire.Parent = ReplicatedStorage
return { ready = true }
