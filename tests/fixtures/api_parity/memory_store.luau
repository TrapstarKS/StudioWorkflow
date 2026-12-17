-- Only for play_test's local stores in an unlinked disposable fixture.
assert(game.PlaceId == 0 and game.GameId == 0, "requires a blank local place")
local MemoryStoreService = game:GetService("MemoryStoreService")
local map = MemoryStoreService:GetHashMap("ParityTTL")
map:SetAsync("sample", true, 1)
local present = map:GetAsync("sample") == true
task.wait(2)
return { present = present, expired = map:GetAsync("sample") == nil }
