local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")

local function token(...)
    local name, number, flag = ...
    local count = select("#", ...)
    if count == 3 and name == "alpha" and number == 11 and flag == false then
        return "A"
    elseif count == 3 and name == "beta" and number == 22 and flag == true then
        return "B"
    elseif count == 1 and name == "end" then
        return "E"
    end
    return "?"
end

local function append(owner, symbol)
    local trace = owner:GetAttribute("EventTrace")
    assert(#trace < 4, "unexpected extra delivery")
    owner:SetAttribute("EventTrace", trace .. symbol)
end

if RunService:IsServer() then
    assert(p1 and p2 and p1 ~= p2 and not ReplicatedStorage:FindFirstChild("ParityEvent"))
    local event = Instance.new("RemoteEvent")
    event.Name = "ParityEvent"
    event:SetAttribute("EventTrace", "")
    event.OnServerEvent:Connect(function(sender, ...)
        local symbol = token(...)
        append(event, if sender == p1 then symbol else "?")
        if symbol == "E" then
            event:FireAllClients("end")
        else
            event:FireClient(p2, ...)
        end
    end)
    event.Parent = ReplicatedStorage
else
    assert(player and Players.LocalPlayer == player)
    local event = assert(ReplicatedStorage:WaitForChild("ParityEvent", 2))
    assert(player:GetAttribute("EventTrace") == nil)
    player:SetAttribute("EventTrace", "")
    event.OnClientEvent:Connect(function(...)
        append(player, token(...))
    end)
end
