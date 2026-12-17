local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")
local ServerStorage = game:GetService("ServerStorage")

local holder = if RunService:IsServer() then ServerStorage else ReplicatedStorage.LocalBoard
local trace = holder:FindFirstChild("Trace")
if trace and args.last then
    for _ = 1, 240 do
        if string.find(trace.Value, args.last, 1, true) then
            break
        end
        task.wait()
    end
    -- Leave room for a duplicate or a misrouted late delivery.
    for _ = 1, 10 do
        task.wait()
    end
end
return { trace = if trace then trace.Value else "missing" }
