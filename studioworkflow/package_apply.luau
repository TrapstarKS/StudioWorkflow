local fs = require("@lune/fs")
local process = require("@lune/process")
local roblox = require("@lune/roblox")
local serde = require("@lune/serde")

local inputPath, prefix, sourcesPath, outputPath = process.args[1], process.args[2], process.args[3], process.args[4]

local RESERVED = { con = true, prn = true, aux = true, nul = true }

local function encodeSegment(name: string): string
	if name == "" then
		return "%00"
	end

	local encoded = name:gsub("[^%w_ %-]", function(character)
		return string.format("%%%02X", string.byte(character))
	end)
	encoded = encoded:gsub(" +$", function(spaces)
		return string.rep("%20", #spaces)
	end)

	local base = string.lower(encoded:match("^[^%.]+") or encoded)
	if RESERVED[base] or base:match("^com[1-9]$") or base:match("^lpt[1-9]$") then
		encoded = string.format("%%%02X", string.byte(encoded, 1)) .. string.sub(encoded, 2)
	end

	return encoded
end

local function suffix(instance): string
	if instance:IsA("ModuleScript") then
		return ".luau"
	end

	if instance:IsA("LocalScript") then
		return ".local.luau"
	end

	local context = instance.RunContext.Name
	return if context == "Legacy" then ".legacy.luau" else "." .. string.lower(context) .. ".luau"
end

local root = roblox.deserializeModel(fs.readFile(inputPath))[1]
local wanted = serde.decode("json", fs.readFile(sourcesPath))
local report = { matched = {}, changed = {}, ambiguous = {}, missing = {} }
local seen = {}

local function walk(instance, parentPath: string, isAmbiguous: boolean)
	local siblings = instance.Parent and instance.Parent:GetChildren() or { instance }
	local count, ordinal = 0, 0
	for _, sibling in siblings do
		if sibling.Name == instance.Name then
			count += 1
			if sibling == instance then
				ordinal = count
			end
		end
	end

	local segment = encodeSegment(instance.Name)
	if count > 1 then
		segment ..= "~" .. ordinal
	end

	local path = parentPath .. "/" .. segment
	local ambiguous = isAmbiguous or count > 1
	if instance:IsA("LuaSourceContainer") then
		local file = path .. suffix(instance)
		seen[file] = true
		local source = wanted[file]
		if source ~= nil then
			if instance.Source == source then
				table.insert(report.matched, file)
			elseif ambiguous then
				table.insert(report.ambiguous, file)
			else
				instance.Source = source
				table.insert(report.changed, file)
			end
		end
	end

	for _, child in instance:GetChildren() do
		walk(child, path, ambiguous)
	end
end

walk(root, prefix, false)
for file in wanted do
	if not seen[file] then
		table.insert(report.missing, file)
	end
end

if outputPath and outputPath ~= "" and #report.ambiguous == 0 and #report.missing == 0 then
	fs.writeFile(outputPath, roblox.serializeModel({ root }))
end

print(serde.encode("json", {
	matched = #report.matched,
	changed = report.changed,
	ambiguous = report.ambiguous,
	missing = report.missing,
}))
