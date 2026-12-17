local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")
local board = assert(ReplicatedStorage:WaitForChild("Board", 4), "no Board")
local localBoard = assert(ReplicatedStorage:WaitForChild("LocalBoard", 4), "no LocalBoard")

for _ = 1, 120 do
    if board:GetAttribute("Boots") and (RunService:IsServer() or localBoard:GetAttribute("Boots")) then
        break
    end
    task.wait()
end
return {
    server = board:GetAttribute("Boots") or 0,
    client = localBoard:GetAttribute("Boots") or 0,
    owner = localBoard:GetAttribute("Owner") or 0,
}
