local Players = game:GetService("Players")
local screen = Players.LocalPlayer.PlayerGui.ParityScreen
local result = { back = screen:GetAttribute("Back"), front = screen:GetAttribute("Front") }
screen:Destroy()
return result
