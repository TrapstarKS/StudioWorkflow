local ReplicatedStorage = game:GetService("ReplicatedStorage")
local remote = assert(ReplicatedStorage:FindFirstChild("ParityFunction"))
return remote:GetAttribute("Request")
