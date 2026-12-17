local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")
local ServerStorage = game:GetService("ServerStorage")
local board = ReplicatedStorage.Board
local localBoard = ReplicatedStorage.LocalBoard

local mine = {}
for _, child in localBoard:GetChildren() do
    if child:IsA("Folder") then
        table.insert(mine, child.Name)
    end
end
table.sort(mine)

local holder = if RunService:IsServer() then ServerStorage else localBoard
local trace = holder:FindFirstChild("Trace")
local calls = string.split(if trace then trace.Value else "missing;", ";")
-- Every call ends in a semicolon, which leaves an empty last piece.
table.remove(calls)
if RunService:IsServer() then
    -- Nothing orders the calls of different clients.
    table.sort(calls)
end

local delta = board:FindFirstChild("Delta")
return {
    marker = board.Marker.Value,
    mine = mine,
    delta = if delta then delta.Value else "none",
    calls = calls,
    players = #Players:GetPlayers(),
    first = if p1 then p1.UserId else 0,
    last = if p8 then p8.UserId else 0,
    isLocal = player ~= nil and player == Players.LocalPlayer,
}
