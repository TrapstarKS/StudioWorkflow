local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")
assert(RunService:IsServer() or (player and Players.LocalPlayer == player))
local folder = assert(ReplicatedStorage:WaitForChild("ParityVisibility", 2))
return {
    marker = folder:GetAttribute("Marker"),
    child = folder:FindFirstChild("LocalChild") ~= nil,
}
