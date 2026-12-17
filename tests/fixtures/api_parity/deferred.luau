local disconnected = Instance.new("BindableEvent")
local destroyed = Instance.new("BindableEvent")
local calls = {}
local connection = disconnected.Event:Connect(function()
    table.insert(calls, "disconnect")
end)
destroyed.Event:Connect(function()
    table.insert(calls, "destroy")
end)

disconnected:Fire()
connection:Disconnect()
destroyed:Fire()
destroyed:Destroy()
local synchronous = #calls
task.wait()
disconnected:Destroy()
return { synchronous = synchronous, order = table.concat(calls, ",") }
