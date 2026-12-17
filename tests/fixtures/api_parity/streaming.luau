local Players = game:GetService("Players")
local player = assert(Players:GetPlayers()[1], "requires a player")
local accepted = pcall(function()
    player:RequestStreamAroundAsync(Vector3.new(4096, 32, 0), 1)
end)
return { enabled = workspace.StreamingEnabled, accepted = accepted }
