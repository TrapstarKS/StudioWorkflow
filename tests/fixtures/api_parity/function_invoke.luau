local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
assert(player and Players.LocalPlayer == player)
local remote = assert(ReplicatedStorage:WaitForChild("ParityFunction", 2))

local reply
local worker = task.spawn(function()
    reply = table.pack(pcall(function()
        return remote:InvokeServer("double", 6, false)
    end))
end)
for _ = 1, 60 do
    if reply then
        break
    end
    task.wait()
end
if not reply then
    task.cancel(worker)
    error("no reply")
end
assert(reply[1], "invoke failed")
return reply.n == 4 and reply[2] == 12 and reply[3] == true and reply[4] == "ok"
