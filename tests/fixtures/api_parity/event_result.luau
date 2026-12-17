local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")

local owner
if RunService:IsServer() then
    owner = assert(ReplicatedStorage:FindFirstChild("ParityEvent"))
else
    assert(player and Players.LocalPlayer == player)
    owner = player
end

local trace = owner:GetAttribute("EventTrace")
for _ = 1, 60 do
    if trace and string.find(trace, "E", 1, true) then
        break
    end
    task.wait()
    trace = owner:GetAttribute("EventTrace")
end
assert(trace and string.find(trace, "E", 1, true), "missing end marker")
return trace
