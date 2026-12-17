local RunService = game:GetService("RunService")
local order = { "start" }
local function record(label)
    table.insert(order, label)
end

task.defer(record, "defer")
task.spawn(record, "spawn")
record("return")
RunService.Heartbeat:Wait()
record("heartbeat")
return { order = table.concat(order, ",") }
