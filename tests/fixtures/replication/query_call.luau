local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")
local query = assert(ReplicatedStorage:WaitForChild("Query", 4), "no Query")

local frames = 0
local connection = RunService.Heartbeat:Connect(function()
    frames += 1
end)
local ok, owner, token = pcall(function()
    return query:InvokeServer(args.token, 0)
end)
connection:Disconnect()
assert(ok, owner)
return { owner = owner, token = token, frames = frames }
