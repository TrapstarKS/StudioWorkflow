local ReplicatedStorage = game:GetService("ReplicatedStorage")
local board = ReplicatedStorage:WaitForChild("Board")
board:SetAttribute("Boots", (board:GetAttribute("Boots") or 0) + 1)
