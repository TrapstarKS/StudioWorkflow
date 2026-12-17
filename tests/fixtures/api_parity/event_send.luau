local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

assert(player and Players.LocalPlayer == player and player:GetAttribute("EventTrace") == "")
local event = assert(ReplicatedStorage:FindFirstChild("ParityEvent"))
event:FireServer("alpha", 11, false)
event:FireServer("beta", 22, true)
event:FireServer("end")
