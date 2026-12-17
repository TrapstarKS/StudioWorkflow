local ReplicatedStorage = game:GetService("ReplicatedStorage")
local wire = assert(ReplicatedStorage:WaitForChild("Wire", 4), "no Wire")
local localBoard = ReplicatedStorage.LocalBoard
assert(not localBoard:FindFirstChild("Trace"), "another client shares this world")

local trace = Instance.new("StringValue")
trace.Name = "Trace"
trace.Parent = localBoard
wire.OnClientEvent:Connect(function(kind, sequence)
    trace.Value ..= `{kind}/{sequence};`
end)
return { ready = true }
