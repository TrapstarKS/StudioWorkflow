local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local userId = Players.LocalPlayer.UserId
local localBoard = ReplicatedStorage:WaitForChild("LocalBoard")
local wire = ReplicatedStorage:WaitForChild("Wire")

-- Every client writes over the same instance, so each must read only its own id.
ReplicatedStorage:WaitForChild("Board"):WaitForChild("Marker").Value = tostring(userId)
local mine = Instance.new("Folder")
mine.Name = `Only{userId}`
mine.Parent = localBoard

local trace = Instance.new("StringValue")
trace.Name = "Trace"
trace.Parent = localBoard
wire.OnClientEvent:Connect(function(kind, sequence)
    trace.Value ..= `{kind}/{sequence};`
    if kind == "all" then
        wire:FireServer(sequence, userId)
    end
end)
