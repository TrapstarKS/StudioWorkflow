local ReplicatedStorage = game:GetService("ReplicatedStorage")
assert(p1 and p2 and p1 ~= p2)
local remote = Instance.new("RemoteFunction")
remote.Name = "ParityFunction"
remote.OnServerInvoke = function(sender, ...)
    local verb, number, flag = ...
    if remote:GetAttribute("Request") then
        remote:SetAttribute("Request", "duplicate")
    elseif sender ~= p2 then
        remote:SetAttribute("Request", "wrong_sender")
    elseif select("#", ...) ~= 3 or verb ~= "double" or number ~= 6 or flag ~= false then
        remote:SetAttribute("Request", "wrong_arguments")
    else
        remote:SetAttribute("Request", "request")
        return number * 2, not flag, "ok"
    end
    return nil
end
remote.Parent = ReplicatedStorage
