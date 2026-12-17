local ReplicatedStorage = game:GetService("ReplicatedStorage")
local ServerScriptService = game:GetService("ServerScriptService")
local ServerStorage = game:GetService("ServerStorage")

local function hide(name, parent)
    local secret = Instance.new("StringValue")
    secret.Name = name
    secret.Value = "revealed"
    secret.Parent = parent
end

if args.action == "hide" then
    hide("RuntimeSecret", ServerStorage)
    hide("RuntimeScript", ServerScriptService)
elseif args.action == "reveal" then
    ServerStorage.RuntimeSecret.Parent = ReplicatedStorage
elseif args.action == "withdraw" then
    ReplicatedStorage.RuntimeSecret.Parent = ServerStorage
end

local known = 0
for name, service in {
    PlaceSecret = ServerStorage,
    RuntimeSecret = ServerStorage,
    PlaceServer = ServerScriptService,
    RuntimeScript = ServerScriptService,
} do
    if service:FindFirstChild(name) then
        known += 1
    end
end
local shared = ReplicatedStorage:FindFirstChild("RuntimeSecret")
return {
    known = known,
    visible = #ServerStorage:GetChildren() + #ServerScriptService:GetChildren(),
    shared = if shared then shared.Value else "none",
}
