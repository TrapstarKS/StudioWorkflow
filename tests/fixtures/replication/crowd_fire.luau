local ReplicatedStorage = game:GetService("ReplicatedStorage")
assert(p1 and p8 and p1 ~= p8, "eight players are needed")

local delta = Instance.new("StringValue")
delta.Name = "Delta"
delta.Value = "delta-1"
delta.Parent = ReplicatedStorage.Board

local wire = ReplicatedStorage.Wire
wire:FireClient(p8, "last", 1)
wire:FireAllClients("all", 2)
wire:FireClient(p1, "first", 3)
wire:FireAllClients("end", 4)
return { ready = true }
