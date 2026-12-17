local ReplicatedStorage = game:GetService("ReplicatedStorage")
local carrier = assert(ReplicatedStorage:WaitForChild("Carrier", 4), "no Carrier")
local board = ReplicatedStorage.Board
board.Marker.Value = args.marker

local onlyHere = Instance.new("Folder")
onlyHere.Name = "OnlyHere"
onlyHere.Parent = ReplicatedStorage.LocalBoard

local reply
local connection = carrier.OnClientEvent:Connect(function(...)
    reply = table.pack(...)
end)
carrier:FireServer(board, onlyHere, "end")
for _ = 1, 240 do
    if reply then
        break
    end
    task.wait()
end
connection:Disconnect()
assert(reply, "no reply")

local facts, given, secret, tail = table.unpack(reply, 1, 4)
return {
    serverSame = facts.same,
    serverMarker = facts.marker,
    serverHidden = facts.hidden,
    serverTail = facts.tail,
    clientSame = given == board,
    clientMarker = if given == board then given.Marker.Value else "none",
    clientSecret = typeof(secret),
    clientTail = tail,
}
