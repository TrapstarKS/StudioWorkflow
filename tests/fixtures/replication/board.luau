local ReplicatedStorage = game:GetService("ReplicatedStorage")
local board = assert(ReplicatedStorage:FindFirstChild("Board"), "no Board")
local marker = assert(board:FindFirstChild("Marker"), "no Marker")

if args.marker then
    marker.Value = args.marker
end
if args.delta then
    local added = Instance.new("StringValue")
    added.Name = "Delta"
    added.Value = args.delta
    added.Parent = board
end
if args.child then
    local child = Instance.new("Folder")
    child.Name = "LocalChild"
    child.Parent = board
end
if args.destroy then
    board.Doomed:Destroy()
end

local delta = board:FindFirstChild("Delta")
return {
    marker = marker.Value,
    child = board:FindFirstChild("LocalChild") ~= nil,
    doomed = board:FindFirstChild("Doomed") ~= nil,
    delta = if delta then delta.Value else "none",
}
