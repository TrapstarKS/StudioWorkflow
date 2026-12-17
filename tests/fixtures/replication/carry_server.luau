local ReplicatedStorage = game:GetService("ReplicatedStorage")
local ServerStorage = game:GetService("ServerStorage")
local board = ReplicatedStorage.Board

local carrier = Instance.new("RemoteEvent")
carrier.Name = "Carrier"
carrier.OnServerEvent:Connect(function(sender, given, hidden, tail)
    local facts = {
        same = given == board,
        marker = if given == board then given.Marker.Value else "none",
        hidden = typeof(hidden),
        tail = tail,
    }
    carrier:FireClient(sender, facts, board, ServerStorage.PlaceSecret, "end")
end)
carrier.Parent = ReplicatedStorage
return { ready = true }
