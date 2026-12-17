local ReplicatedStorage = game:GetService("ReplicatedStorage")
assert(p1 and p2 and p1 ~= p2, "two players are needed")

local wire = ReplicatedStorage.Wire
wire:FireClient(p2, "second", 1)
wire:FireAllClients("all", 2)
wire:FireClient(p1, "first", 3)
wire:FireClient(p2, "second", 4)
wire:FireAllClients("end", 5)
return { ready = true }
