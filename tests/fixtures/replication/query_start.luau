local ReplicatedStorage = game:GetService("ReplicatedStorage")
local query = assert(ReplicatedStorage:WaitForChild("Query", 4), "no Query")
local localBoard = ReplicatedStorage.LocalBoard
assert(not localBoard:FindFirstChild("Trace"), "another client shares this world")

local trace = Instance.new("StringValue")
trace.Name = "Trace"
trace.Parent = localBoard
task.spawn(function()
    local ok, owner, token = pcall(function()
        return query:InvokeServer(args.token, args.seconds)
    end)
    trace.Value ..= `{ok}/{owner}/{token};`
end)
return { trace = trace.Value }
