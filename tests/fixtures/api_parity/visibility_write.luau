local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
assert(player and Players.LocalPlayer == player)
local folder = assert(ReplicatedStorage:FindFirstChild("ParityVisibility"))
assert(folder:GetAttribute("Marker") == "server" and not folder:FindFirstChild("LocalChild"))

folder:SetAttribute("Marker", "client1")
local child = Instance.new("Folder")
child.Name = "LocalChild"
child.Parent = folder
