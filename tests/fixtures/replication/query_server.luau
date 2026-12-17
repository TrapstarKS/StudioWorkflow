local ReplicatedStorage = game:GetService("ReplicatedStorage")
local ServerStorage = game:GetService("ServerStorage")

local trace = Instance.new("StringValue")
trace.Name = "Trace"
trace.Parent = ServerStorage

local query = Instance.new("RemoteFunction")
query.Name = "Query"
query.OnServerInvoke = function(sender, token, seconds)
    trace.Value ..= `start/{token}/{sender.UserId};`
    if seconds > 0 then
        task.wait(seconds)
    end
    trace.Value ..= `finish/{token}/{sender.UserId};`
    return sender.UserId, token
end
query.Parent = ReplicatedStorage
return { ready = true }
