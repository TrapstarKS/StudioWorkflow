local Players = game:GetService("Players")

local ids = {}
for _, other in Players:GetPlayers() do
    table.insert(ids, other.UserId)
end
table.sort(ids)
return {
    ids = ids,
    seats = {
        if p1 then p1.UserId else 0,
        if p2 then p2.UserId else 0,
        if p3 then p3.UserId else 0,
    },
    isLocal = player ~= nil and player == Players.LocalPlayer,
}
