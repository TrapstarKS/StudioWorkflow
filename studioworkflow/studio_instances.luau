-- Answers one instance request of the MCP server in the Edit DataModel of an open Studio, in the shape of the
-- observer API. The server puts `local REQUEST = "<json>"` in front of this file.
local ChangeHistoryService = game:GetService("ChangeHistoryService")
local HttpService = game:GetService("HttpService")

local MARK = "StudioWorkflow:"
local SCAN_BATCH = 20000 -- instances between yields, so that a large place does not freeze Studio
local HIDDEN_SERVICES = { CoreGui = true, CorePackages = true, StudioData = true, PluginGuiService = true }
local HIDDEN_PROPERTIES = { Source = true, Attributes = true, AttributesSerialize = true, Tags = true,
    ScriptGuid = true, Name = true, Parent = true, ClassName = true }

local request = HttpService:JSONDecode(REQUEST)
local segments = {}
local unchanged = {} -- one check for each thing that this request tried to change
local made = {} -- what each `create` of a batch made, by its number there
local touched = nil -- the instance of the last set or create

local function fail(message)
    error(message, 0)
end

local function nameOf(instance)
    local ok, name = pcall(function()
        return instance.Name
    end)
    return if ok then name else nil
end

local function isHidden(service)
    local name = nameOf(service)
    return name == nil or HIDDEN_SERVICES[name] == true or name:sub(1, 6) == "Roblox"
end

local function isScript(instance)
    return instance:IsA("LuaSourceContainer")
end

-- Same-named siblings read Name~1, Name~2, as in the observer API. A name that ends like that itself reads Name~2~1.
local function segmentOf(instance, parent)
    local known = segments[parent]
    if not known then
        known = {}
        local counts, ordinals = {}, {}
        for _, child in parent:GetChildren() do
            local name = nameOf(child)
            if name then
                counts[name] = (counts[name] or 0) + 1
                ordinals[child] = { name, counts[name] }
            end
        end
        for child, entry in ordinals do
            known[child] = if counts[entry[1]] > 1 or entry[1]:match("~%d+$") then `{entry[1]}~{entry[2]}` else entry[1]
        end
        segments[parent] = known
    end
    return known[instance] or nameOf(instance) or "?"
end

local function pathOf(instance)
    local parts = {}
    local current = instance
    while current and current ~= game do
        local parent = current.Parent
        table.insert(parts, 1, if parent then segmentOf(current, parent) else current.Name)
        current = parent
    end
    return if #parts == 0 then "game" else table.concat(parts, ".")
end

local function resolve(path, start)
    local names = {}
    if type(path) == "string" then
        local text = path:match("^%s*(.-)%s*$")
        text = if text == "game" then "" elseif text:sub(1, 5) == "game." then text:sub(6) else text
        if text ~= "" then
            names = text:split(".")
        end
    elseif type(path) == "table" then
        names = path
    elseif path ~= nil then
        fail("path must be a dotted string or a list of names")
    end

    local current = start or game
    for index, segment in names do
        segment = tostring(segment)
        local name, ordinal = segment:match("^(.*)~(%d+)$")
        local wanted = math.max(tonumber(ordinal) or 1, 1)
        local seen, found = 0, nil
        for _, child in current:GetChildren() do
            if nameOf(child) == (name or segment) then
                seen += 1
                if seen == wanted then
                    found = child
                    break
                end
            end
        end
        if not found then
            local parent = if index > 1 then table.concat(names, ".", 1, index - 1) else pathOf(current)
            fail(`{parent} has no child named "{name or segment}"`)
        end
        current = found
    end
    return current
end

local function summary(instance)
    return {
        name = nameOf(instance),
        class = instance.ClassName,
        path = pathOf(instance),
        children = #instance:GetChildren(),
    }
end

-- Values

local function round(number)
    if number ~= number or math.abs(number) == math.huge then
        return tostring(number)
    elseif number % 1 == 0 then
        return number -- the rounding below would change a long id
    end
    return math.round(number * 1000) / 1000
end

local function toJson(value)
    local kind = typeof(value)
    if kind == "string" then
        return if utf8.len(value) then value else `<binary {#value} bytes>`
    elseif kind == "boolean" then
        return value
    elseif kind == "number" then
        return round(value)
    elseif kind == "Vector3" then
        return { round(value.X), round(value.Y), round(value.Z) }
    elseif kind == "Vector2" then
        return { round(value.X), round(value.Y) }
    elseif kind == "Color3" then
        return { round(value.R), round(value.G), round(value.B) }
    elseif kind == "UDim" then
        return { round(value.Scale), value.Offset }
    elseif kind == "UDim2" then
        return { round(value.X.Scale), value.X.Offset, round(value.Y.Scale), value.Y.Offset }
    elseif kind == "CFrame" then
        local x, y, z, r00, r01, r02, r10, r11, r12, r20, r21, r22 = value:GetComponents()
        return {
            position = { round(x), round(y), round(z) },
            rotation = {
                { round(r00), round(r01), round(r02) },
                { round(r10), round(r11), round(r12) },
                { round(r20), round(r21), round(r22) },
            },
        }
    elseif kind == "EnumItem" then
        return value.Name
    elseif kind == "BrickColor" then
        return value.Number
    elseif kind == "Instance" then
        return pathOf(value)
    end
    return tostring(value):sub(1, 200)
end

local function numbers(value, count, shape)
    local list = {}
    if type(value) == "table" then
        for index = 1, count do
            list[index] = value[index]
        end
        if #value == 0 then
            for index, key in { "x", "y", "z" } do
                list[index] = value[key]
            end
        end
    end
    for index = 1, count do
        if type(list[index]) ~= "number" then
            fail(`expected {shape}`)
        end
    end
    if type(value) == "table" and #value > count then
        fail(`expected {shape}`)
    end
    return list
end

local function toColor(value)
    if type(value) == "string" then
        local digits = value:gsub("^#", "")
        if #digits ~= 6 or digits:match("%X") then
            fail('expected [r, g, b] or "#rrggbb"')
        end
        return Color3.fromHex(digits)
    end
    local list = numbers(value, 3, '[r, g, b] or "#rrggbb"')
    if math.max(list[1], list[2], list[3]) > 1 then
        return Color3.fromRGB(list[1], list[2], list[3])
    end
    return Color3.new(list[1], list[2], list[3])
end

local function toCFrame(value, current)
    if type(value) ~= "table" or #value > 0 then
        return CFrame.new(Vector3.new(table.unpack(numbers(value, 3, "[x, y, z] or {position, rotation}"))))
            * current.Rotation
    end
    for key in value do
        if key ~= "position" and key ~= "rotation" then
            fail(`expected [x, y, z] or \{position, rotation}, not \{{key}}`)
        end
    end
    if next(value) == nil then
        fail("expected [x, y, z] or {position, rotation}")
    end
    local position = current.Position
    if value.position ~= nil then
        position = Vector3.new(table.unpack(numbers(value.position, 3, "position as [x, y, z]")))
    end
    if value.rotation == nil then
        return CFrame.new(position) * current.Rotation
    end
    if type(value.rotation) ~= "table" or #value.rotation ~= 3 then
        fail("expected rotation as [[3], [3], [3]]")
    end
    local components = { position.X, position.Y, position.Z }
    for _, row in value.rotation do
        for _, number in numbers(row, 3, "rotation as [[3], [3], [3]]") do
            table.insert(components, number)
        end
    end
    return CFrame.new(table.unpack(components))
end

local function toEnum(value, current)
    for _, item in current.EnumType:GetEnumItems() do
        if item.Name == value or item.Value == value or tostring(item) == value then
            return item
        end
    end
    fail(`expected an item of {current.EnumType}`)
end

-- The property's current value says what type it takes.
local function fromJson(current, value)
    local kind = typeof(current)
    if kind == "string" or kind == "boolean" or kind == "number" then
        if type(value) ~= kind then
            fail(`expected a {kind}`)
        end
        return value
    elseif kind == "Vector3" then
        return Vector3.new(table.unpack(numbers(value, 3, "[x, y, z]")))
    elseif kind == "Vector2" then
        return Vector2.new(table.unpack(numbers(value, 2, "[x, y]")))
    elseif kind == "Color3" then
        return toColor(value)
    elseif kind == "UDim" then
        return UDim.new(table.unpack(numbers(value, 2, "[scale, offset]")))
    elseif kind == "UDim2" then
        return UDim2.new(table.unpack(numbers(value, 4, "[xScale, xOffset, yScale, yOffset]")))
    elseif kind == "CFrame" then
        return toCFrame(value, current)
    elseif kind == "EnumItem" then
        return toEnum(value, current)
    elseif kind == "BrickColor" then
        if type(value) ~= "number" or BrickColor.new(value).Number ~= value then
            fail("expected a valid BrickColor number")
        end
        return BrickColor.new(value)
    elseif kind == "Content" and type(value) == "string" then
        return Content.fromUri(value)
    elseif kind == "Instance" or kind == "nil" then
        if type(value) ~= "string" and type(value) ~= "table" then
            fail("expected the path of an instance")
        end
        local target = resolve(value)
        if target == game then
            fail("expected the path of an instance, not game")
        end
        return target
    end
    fail(`{kind} cannot be set through this tool`)
end

-- The numbers that a value is made of, or nil.
local function partsOf(value)
    local kind = typeof(value)
    if kind == "number" then
        return { value }
    elseif kind == "Vector3" then
        return { value.X, value.Y, value.Z }
    elseif kind == "Vector2" then
        return { value.X, value.Y }
    elseif kind == "Color3" then
        return { value.R, value.G, value.B }
    elseif kind == "UDim" then
        return { value.Scale, value.Offset }
    elseif kind == "UDim2" then
        return { value.X.Scale, value.X.Offset, value.Y.Scale, value.Y.Offset }
    elseif kind == "CFrame" then
        return { value:GetComponents() }
    end
    return nil
end

-- A clamped number is not the one that was asked for. Only what a 32-bit float loses is let through.
local function sameValue(left, right, loose)
    if typeof(left) ~= typeof(right) then
        return false
    end
    local kind, mine, theirs = typeof(left), partsOf(left), partsOf(right)
    if not mine or not theirs then
        return left == right or kind ~= "string" and tostring(left) == tostring(right)
    end
    for index, number in mine do
        local other, slack = theirs[index], 0
        if loose and kind == "Color3" then
            slack = 0.004 -- a part keeps 8 bits of each channel
        elseif loose and kind == "CFrame" and index > 3 then
            slack = 0.002 -- the caller has a rotation with 3 decimals, and Studio makes its axes perpendicular again
        end
        slack = math.max(slack, 0.00001 * math.max(1, math.abs(other)))
        local both = number == other or number ~= number and other ~= other
        if not both and not (math.abs(number - other) <= slack) then
            return false
        end
    end
    return true
end

-- What Studio made of a value that was asked for.
local function holdsValue(value, asked)
    return sameValue(value, asked, true)
end

-- Reads

local operations = {}

function operations.tree()
    local start = resolve(request.path)
    local limit = request.limit
    local count, truncated = 0, false

    local function walk(parent, depth)
        local items = {}
        for _, child in parent:GetChildren() do
            if count >= limit then
                truncated = true
                break
            end
            if parent == game and isHidden(child) then
                continue
            end
            local node = summary(child)
            if depth > 1 and node.children > 0 then
                local nested = walk(child, depth - 1)
                if #nested > 0 then
                    node.items = nested
                end
            end
            if node.items or not request.class or child:IsA(request.class) then
                count += 1
                table.insert(items, node)
            end
        end
        return items
    end

    local items = walk(start, request.depth)
    return { path = pathOf(start), class = start.ClassName, items = items, truncated = truncated }
end

function operations.find()
    local start = resolve(request.under)
    local wanted = if request.name then request.name:lower() else nil
    local results, scanned = {}, 0
    local roots = if start == game then game:GetChildren() else { start }

    for _, root in roots do
        if start == game and isHidden(root) then
            continue
        end
        local candidates = root:GetDescendants()
        if start == game then
            table.insert(candidates, 1, root)
        end
        for _, instance in candidates do
            scanned += 1
            if scanned % SCAN_BATCH == 0 then
                task.wait()
            end
            if request.class and not instance:IsA(request.class) then
                continue
            end
            local name = nameOf(instance)
            if not name then
                continue
            end
            if wanted then
                local lowered = name:lower()
                if lowered ~= wanted and (request.exact or not lowered:find(wanted, 1, true)) then
                    continue
                end
            end
            table.insert(results, summary(instance))
            if #results >= request.limit then
                return { results = results, truncated = true }
            end
        end
    end
    return { results = results, truncated = false, scanned = scanned }
end

local function readProperty(instance, name)
    if name == "Attributes" or name == "Tags" then
        local values = {}
        local current = if name == "Tags" then instance:GetTags() else instance:GetAttributes()
        for key, value in current do
            values[key] = toJson(value)
        end
        return values
    end
    local ok, value = pcall(function()
        return instance[name]
    end)
    return if ok and value ~= nil then toJson(value) else nil
end

local function savedProperties(class)
    local ok, listed = pcall(function()
        return game:GetService("ReflectionService"):GetPropertiesOfClass(class)
    end)
    if not ok or not listed then
        return {}, false
    end
    local names = {}
    for _, property in listed do
        if property.Serialized and not HIDDEN_PROPERTIES[property.Name] then
            table.insert(names, property.Name)
        end
    end
    return names, true
end

function operations.get()
    local instance = resolve(request.path)
    local result = summary(instance)
    local names, listed = request.properties, true
    if not names then
        names, listed = savedProperties(instance.ClassName)
    end

    local properties, missing = {}, {}
    for _, name in names do
        local value = readProperty(instance, name)
        if value ~= nil then
            properties[name] = value
        elseif request.properties then
            table.insert(missing, name)
        end
    end
    result.properties = properties
    result.missing = missing
    if not listed then
        result.note = "This Studio does not list the properties of a class. Name the ones to read in properties."
    end

    local attributes, tags = readProperty(instance, "Attributes"), instance:GetTags()
    if next(attributes) ~= nil then
        result.attributes = attributes
    end
    if #tags > 0 then
        result.tags = tags
    end
    if isScript(instance) then
        local source = readProperty(instance, "Source")
        result.source_lines = if source and source ~= "" then #source:split("\n") else 0
    end
    if instance.Parent then
        result.parent = pathOf(instance.Parent)
    end
    return result
end

-- Writes. Everything is checked before the first change, and a change that fails puts the earlier ones back.

local function isProtected(instance)
    return instance == game or instance.Parent == game
end

local function attributeValue(value)
    if type(value) ~= "table" then
        return value
    end
    return Vector3.new(table.unpack(numbers(value, 3, "a string, number, boolean or [x, y, z]")))
end

local function planProperty(instance, name, value, cleared)
    local ok, current = pcall(function()
        return instance[name]
    end)
    if not ok then
        fail(`{instance.ClassName} has no property {name} that can be read`)
    end
    local planned = nil
    if not cleared then
        local converted, result = pcall(fromJson, current, value)
        if not converted then
            fail(`{name}: {result}`)
        end
        planned = result
    end
    return {
        name = name,
        apply = function()
            instance[name] = planned
        end,
        revert = function()
            instance[name] = current
        end,
        restored = function()
            return instance[name] == current or sameValue(instance[name], current)
        end,
        holds = function()
            return holdsValue(instance[name], planned)
        end,
    }
end

local function sameTable(left, right)
    for key, value in left do
        if not sameValue(value, right[key]) then
            return false
        end
    end
    for key in right do
        if left[key] == nil then
            return false
        end
    end
    return true
end

local function planAttributes(instance, values, cleared)
    if type(values) ~= "table" then
        fail("Attributes must be an object")
    end
    local before, planned = instance:GetAttributes(), {}
    for key, value in values do
        planned[key] = attributeValue(value)
    end
    local function put(from)
        for key in values do
            instance:SetAttribute(key, from[key])
        end
        for _, key in cleared do
            instance:SetAttribute(key, if from == planned then nil else from[key])
        end
    end
    return {
        name = "Attributes",
        apply = function()
            put(planned)
        end,
        revert = function()
            put(before)
        end,
        restored = function()
            return sameTable(instance:GetAttributes(), before)
        end,
        holds = function()
            for key, value in planned do
                if not holdsValue(instance:GetAttribute(key), value) then
                    return false
                end
            end
            return true
        end,
    }
end

local function planTags(instance, tags)
    if type(tags) ~= "table" then
        fail("Tags must be a list")
    end
    for _, tag in tags do
        if type(tag) ~= "string" then
            fail("Each tag must be a string")
        end
    end
    local before = instance:GetTags()
    local function put(wanted)
        for _, tag in instance:GetTags() do
            if not table.find(wanted, tag) then
                instance:RemoveTag(tag)
            end
        end
        for _, tag in wanted do
            instance:AddTag(tag)
        end
    end
    return {
        name = "Tags",
        apply = function()
            put(tags)
        end,
        revert = function()
            put(before)
        end,
        restored = function()
            local now = instance:GetTags()
            table.sort(now)
            table.sort(before)
            return sameTable(now, before)
        end,
        holds = function()
            for _, tag in tags do
                if not instance:HasTag(tag) then
                    return false
                end
            end
            return true
        end,
    }
end

local function planProperties(instance, creating)
    local plan, move = {}, nil
    local properties = request.properties or {}
    if properties.Source ~= nil then
        fail("edit the script file instead (studio/<place>/Files); it syncs with conflict checks")
    end
    if creating and (properties.Parent ~= nil or table.find(request.cleared, "Parent")) then
        fail("use parent instead of properties.Parent when creating an instance")
    end
    if not creating and isProtected(instance) and (properties.Parent ~= nil or properties.Name ~= nil) then
        fail("services cannot be renamed or moved")
    end
    if table.find(request.cleared, "Parent") then
        fail("Parent needs the path of an instance. Use delete_instance to remove one")
    end

    for name, value in properties do
        if name == "Attributes" then
            table.insert(plan, planAttributes(instance, value, request.cleared_attributes))
        elseif name == "Tags" then
            table.insert(plan, planTags(instance, value))
        else
            local step = planProperty(instance, name, value, false)
            if name == "Parent" then
                local parent = resolve(value)
                if parent == instance or parent:IsDescendantOf(instance) then
                    fail("cannot parent an instance to itself or a descendant")
                end
                move = step
            else
                table.insert(plan, step)
            end
        end
    end
    for _, name in request.cleared do
        table.insert(plan, planProperty(instance, name, nil, true))
    end
    -- Last, because moving back would put the instance after its siblings and change their ~numbers.
    if move then
        table.insert(plan, move)
    end
    return plan
end

local function applyPlan(plan)
    local done, changed, unverified = {}, {}, {}
    for _, step in plan do
        -- A step that fails may have made a part of its change.
        table.insert(done, step)
        table.insert(unchanged, step.restored)
        local ok, message = pcall(step.apply)
        if not ok then
            for index = #done, 1, -1 do
                pcall(done[index].revert)
            end
            segments = {}
            fail(`{step.name}: {message}`)
        end
    end
    segments = {}
    for _, step in plan do
        local ok, holds = pcall(step.holds)
        table.insert(if ok and holds then changed else unverified, step.name)
    end
    return changed, unverified
end

function operations.set()
    local instance = resolve(request.path)
    if instance == game then
        fail("path must name one instance, such as Workspace.Map.Door")
    end
    local changed, unverified = applyPlan(planProperties(instance, false))
    touched = instance
    return { path = pathOf(instance), changed = changed, unverified_properties = unverified }
end

function operations.create()
    local parent
    if request.under then
        if not made[request.under] then
            fail(`edits[{request.under}] was not made, and this one goes under it`)
        end
        parent = resolve(request.rest, made[request.under])
    else
        parent = resolve(request.parent)
    end
    if parent == game then
        fail("create under a service, not directly under game")
    end
    local ok, instance = pcall(Instance.new, request.class)
    if not ok then
        fail(`{request.class} is not a creatable class`)
    end
    local done, result = pcall(function()
        instance.Name = request.name or request.class
        if isScript(instance) then
            (instance :: any).Source = request.source or ""
        end
        local _, unverified = applyPlan(planProperties(instance, true))
        instance.Parent = parent
        segments = {}
        local created: any = summary(instance)
        created.unverified_properties = unverified
        return created
    end)
    if not done then
        pcall(instance.Destroy, instance)
        -- What was set on it goes away with it.
        unchanged = {
            function()
                return instance.Parent == nil
            end,
        }
        fail(result)
    end
    if request.number then
        made[request.number] = instance
    end
    touched = instance
    return result
end

function operations.delete()
    local instance = resolve(request.path)
    if isProtected(instance) then
        fail("services cannot be deleted")
    end
    local path, descendants = pathOf(instance), #instance:GetDescendants()
    local parent = instance.Parent
    table.insert(unchanged, function()
        return instance.Parent == parent
    end)
    -- Destroy would lock Parent, and Studio's undo could not bring the instance back.
    instance.Parent = nil
    return { deleted = path, descendants = descendants }
end

-- Read after a cancelled recording took its own changes back.
local function isRestored()
    segments = {}
    for _, check in unchanged do
        local read, same = pcall(check)
        if not read or not same then
            return false
        end
    end
    return true
end

-- JSONEncode refuses text that is not valid UTF-8, which a name or a tag can hold.
local function clean(value)
    if type(value) == "string" then
        if utf8.len(value) then
            return value
        end
        return (value:gsub("[\128-\255]", function(character)
            return string.format("\\x%02X", character:byte())
        end))
    elseif type(value) == "table" then
        local copy = {}
        for key, inner in value do
            copy[clean(key)] = clean(inner)
        end
        return copy
    end
    return value
end

-- Several requests of one kind, in order. A refused one changed nothing and the next ones still run. One that could
-- not be put back ends the list. Returns the entries and whether anything changed.
local function runBatch(operation)
    local writes, limit = request.writes, request.reply_chars
    local entries, size, changed = {}, 0, false
    local instances = {}
    for _, item in request.batch do
        request, unchanged, touched = item, {}, nil
        if writes then
            segments = {}
        end
        local ok, result = pcall(operation)
        local entry: any = if ok then { ok = true, result = result } else { ok = false, error = tostring(result) }
        if not writes then
            size += #HttpService:JSONEncode(clean(entry))
            if #entries > 0 and size > limit then
                break
            end
        elseif not ok then
            entry.restored = isRestored()
        end
        table.insert(entries, entry)
        instances[entry] = if ok then touched else nil
        if writes and (ok or not entry.restored) then
            changed = true
            if not ok then
                break
            end
        end
    end
    -- From here on nobody can say that nothing changed.
    unchanged = if changed then { function()
        return false
    end } else {}
    -- A later rename or move can change the ~number of an earlier path.
    segments = {}
    for entry, instance in instances do
        entry.result.path = pathOf(instance)
    end
    return { results = entries }, changed
end

local function answer()
    if game.PlaceId ~= tonumber(request.place_id) then
        fail(`this Studio window has place {string.format("%d", game.PlaceId)} open, not {request.place_id}`)
    end
    local op, operation = request.op, operations[request.op]
    if request.batch then
        local single = operation
        operation = function()
            return runBatch(single)
        end
    end
    if not request.writes then
        return (operation())
    end

    -- No recording means that another one is open. The edit is still made, without a step of its own.
    local started, recording = pcall(function()
        return ChangeHistoryService:TryBeginRecording(`StudioWorkflow {op}`)
    end)
    local ok, result, changed = pcall(operation)
    if started and recording then
        local kind = if ok and changed ~= false then Enum.FinishRecordingOperation.Commit else Enum.FinishRecordingOperation.Cancel
        pcall(function()
            ChangeHistoryService:FinishRecording(recording, kind)
        end)
    end
    if not ok then
        fail(result)
    end
    result.undo_step = started and recording ~= nil and changed ~= false
    return result
end

local ok, result = pcall(answer)
local reply: any = if ok then { ok = true, result = result }
    else { ok = false, error = tostring(result), restored = isRestored() }
local encoded, text = pcall(function()
    return HttpService:JSONEncode(clean(reply))
end)
if not encoded then
    text = HttpService:JSONEncode({ ok = false, error = "the answer could not be encoded", restored = isRestored() })
end
return MARK .. text
