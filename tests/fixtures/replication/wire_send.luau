local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local claimed = 0
for _, other in Players:GetPlayers() do
    if other ~= Players.LocalPlayer then
        claimed = other.UserId
    end
end
-- The forged id is only payload. The server must report the real sender.
for sequence = 1, 4 do
    ReplicatedStorage.Wire:FireServer(sequence, claimed)
end
return { claimed = claimed }
