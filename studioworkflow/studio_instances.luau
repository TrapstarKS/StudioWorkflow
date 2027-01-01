-- Studio MCP supplies a JSON string. The plugin embeds this body with a decoded REQUEST and a non-yielding guard.
local HttpService = game:GetService("HttpService")

local MARK = "StudioWorkflow:"
local SCAN_BATCH = 20000 -- instances between yields, so that a large place does not freeze Studio
local MAX_FLOAT = 3.4028234663852886e38
local HIDDEN_SERVICES = { CoreGui = true, CorePackages = true, StudioData = true, PluginGuiService = true,
    PluginManagementService = true }
local HIDDEN_PROPERTIES = { Source = true, Attributes = true, AttributesSerialize = true, Tags = true,
    ScriptGuid = true, Name = true, Parent = true, ClassName = true }

local embedded = type(REQUEST) == "table"
local envelope = if embedded then REQUEST else HttpService:JSONDecode(REQUEST)
local place, placeNumber = game.PlaceId, string.format("%.0f", game.PlaceId)
local request = envelope
local interrupted = false
local mayHaveChanged = false
local segments = {}
local unchanged = {} -- one check for each thing that this request tried to change
local made = {} -- what each `create` of a batch made, by its number there
local touched = nil -- the instance of the last set or create

local function fail(message)
    error(message, 0)
end

local function listOf(values, kind)
    if type(values) ~= "table" then
        return false
    end
    local nextIndex = 1
    for index, value in values do
        if index ~= nextIndex or type(value) ~= kind then
            return false
        end
        nextIndex += 1
    end
    return true
end

local function guard()
    if interrupted then
        fail("Studio request interrupted")
    end
    interrupted = true
    if game.PlaceId ~= place or placeNumber ~= envelope.place_id then
        fail(`this Studio window has place {string.format("%.0f", game.PlaceId)} open, not {envelope.place_id}`)
    end
    local target = envelope.datamodel_type or "Edit"
    if embedded then
        if target ~= "Edit" then
            fail("the Studio plugin only accepts Edit requests")
        end
        checkRequest()
    else
        local RunService = game:GetService("RunService")
        if target == "Edit" then
            if not RunService:IsEdit() or envelope.writes and not game:GetService("StudioTestService").EditModeActive then
                fail("Studio is not in the required Edit state")
            end
        elseif envelope.writes or RunService:IsEdit() or not (
            target == "Server" and RunService:IsServer() or target == "Client" and RunService:IsClient()
        ) then
            fail("Studio runtime reads need the requested Server or Client")
        end
    end
    interrupted = false
end

local function yieldScan()
    task.wait()
    segments = {}
    guard()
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
        or HIDDEN_SERVICES[service.ClassName] == true or service.ClassName:sub(1, 6) == "Roblox"
end

local function isScript(instance)
    return instance:IsA("LuaSourceContainer")
end

-- Same-named siblings read Name~1, Name~2, as in the observer API. A name that ends like that itself reads Name~2~1.
local function segmentOf(instance, parent)
    local known = segments[parent]
    if not known then
        known = {}
        for _, child in parent:GetChildren() do
            local name = nameOf(child)
            if name then
                local group = known[name] or {}
                known[name] = group
                table.insert(group, child)
                known[child] = #group
            end
        end
        segments[parent] = known
    end
    local name = nameOf(instance) or "?"
    return if known[instance] and (#known[name] > 1 or name:match("~%d+$")) then `{name}~{known[instance]}` else name
end

local function pathOf(instance, segmentsOut)
    local parts = segmentsOut or {}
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
    elseif listOf(path, "string") then
        names = path
    elseif path ~= nil then
        fail("path must be a dotted string or a list of names")
    end

    local current = start or game
    for index, segment in names do
        if envelope.op == "clone" and (segment == "" or segment:find("%z")) then
            fail("clone paths need nonempty names without NUL")
        end
        local name, ordinal = segment:match("^(.*)~(%d+)$")
        local wanted = math.max(tonumber(ordinal) or 1, 1)
        local seen, found = 0, nil
        local known = segments[current]
        if known then
            local group = known[name or segment]
            found = group and group[wanted]
        else
            for _, child in current:GetChildren() do
                if nameOf(child) == (name or segment) then
                    seen += 1
                    if seen == wanted then
                        found = child
                        break
                    end
                end
            end
        end
        if not found then
            local parent = if index > 1 then table.concat(names, ".", 1, index - 1) else pathOf(current)
            fail(`{parent} has no child named "{name or segment}"`)
        end
        if (embedded or envelope.op == "clone") and (found == script or current == game and isHidden(found)
            or found:IsA("Plugin") or found:IsA("PluginGui")) then
            fail("the Studio plugin cannot access internal services or its own script")
        end
        current = found
    end
    return current
end

local function summary(instance, segmentsOut)
    return {
        name = nameOf(instance),
        class = instance.ClassName,
        path = if envelope.batch and envelope.writes then nil else pathOf(instance, segmentsOut),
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

local function finite(value)
    return type(value) == "number" and math.abs(value) < math.huge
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
        if not finite(list[index]) or math.abs(list[index]) > MAX_FLOAT then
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
        if type(value) ~= kind or kind == "number" and not finite(value) then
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

-- A rounded float can verify a write, never a rollback or a precondition.
local float = buffer.create(4)
local function sameValue(left, right, mode)
    if typeof(left) ~= typeof(right) or mode == "expected" and type(right) == "number" and not (math.abs(right) < 2 ^ 53) then
        return false
    end
    if left == right then
        return true
    end
    if typeof(left) == "table" then
        for key, value in left do
            if not sameValue(value, right[key], mode) then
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
    if mode ~= "applied" then
        return false
    end
    local kind, mine, theirs = typeof(left), partsOf(left), partsOf(right)
    if not mine or not theirs then
        return false
    end
    for index, number in mine do
        local other, slack = theirs[index], 0
        if kind == "Color3" then
            slack = 0.004 -- a part keeps 8 bits of each channel
        elseif kind == "CFrame" and index > 3 then
            slack = 0.002 -- the caller has a rotation with 3 decimals, and Studio makes its axes perpendicular again
        end
        if not finite(number) or not finite(other) then
            return false
        end
        if math.abs(number - other) <= slack then
            continue
        end
        buffer.writef32(float, 0, other)
        if other % 1 == 0 or buffer.readf32(float, 0) ~= number then
            return false
        end
    end
    return true
end

-- Reads

local operations = {}

function operations.tree()
    if not finite(request.depth) or request.depth < 1 or request.depth > 6
        or not finite(request.limit) or request.limit < 1 or request.limit > 2000 then
        fail("invalid tree depth or limit")
    end
    local start = resolve(request.path)
    local limit = request.limit
    local count, scanned, truncated = 0, 0, false

    local function walk(parent, depth)
        local items = {}
        -- Matching descendants also need a slot for every ancestor still on the stack.
        local reserved = request.depth - depth
        for _, child in parent:GetChildren() do
            if count + reserved >= limit then
                truncated = true
                break
            end
            if parent == game and isHidden(child) or embedded and child == script then
                continue
            end
            scanned += 1
            if scanned % SCAN_BATCH == 0 then
                yieldScan()
            end
            local nested = if depth > 1 then walk(child, depth - 1) else nil
            local hasMatches = nested and #nested > 0
            if hasMatches or not request.class or child:IsA(request.class) then
                local node = summary(child)
                node.items = if hasMatches then nested else nil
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
    if not (request.name or request.class) or not finite(request.limit) or request.limit < 1 or request.limit > 500 then
        fail("find needs a name or class and a limit up to 500")
    end
    local start = resolve(request.under)
    local wanted = if request.name then request.name:lower() else nil
    local results, scanned = {}, 0
    local roots = if start == game then game:GetChildren() else { start }

    for _, root in roots do
        if start == game and isHidden(root) then
            continue
        end
        local candidates = root:GetDescendants()
        for index = if start == game then 0 else 1, #candidates do
            local instance = if index == 0 then root else candidates[index]
            scanned += 1
            if scanned % SCAN_BATCH == 0 then
                yieldScan()
            end
            if embedded and instance == script or request.class and not instance:IsA(request.class) then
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
            local parts = {}
            local found: any = summary(instance, parts)
            for _, segment in parts do
                if segment:find(".", 1, true) or segment:find("^%s") or segment:find("%s$") then
                    found.path_segments = parts
                    break
                end
            end
            table.insert(results, found)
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

local propertiesByClass = {}
local function savedProperties(class)
    if propertiesByClass[class] then
        return propertiesByClass[class], true
    end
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
    propertiesByClass[class] = names
    return names, true
end

function operations.get()
    local instance = resolve(request.path)
    local result = summary(instance)
    local names, listed = request.properties, true
    if names == nil then
        names, listed = savedProperties(instance.ClassName)
    elseif not listOf(names, "string") then
        fail("properties must be a list of names")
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

    local attributes, tags = properties.Attributes or readProperty(instance, "Attributes"), properties.Tags or instance:GetTags()
    if next(attributes) ~= nil then
        result.attributes = attributes
    end
    if #tags > 0 then
        result.tags = tags
    end
    if isScript(instance) then
        local source = properties.Source or readProperty(instance, "Source") or ""
        local lines = if source == "" then 0 else 1
        for _ in source:gmatch("\n") do
            lines += 1
        end
        result.source_lines = lines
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
        if type(value) == "number" and not finite(value) then
            fail("attribute numbers must be finite")
        end
        return value
    end
    return Vector3.new(table.unpack(numbers(value, 3, "a string, number, boolean or [x, y, z]")))
end

local function checkProperty(name)
    if type(name) ~= "string" or name == "" or name:find("%z") then
        fail("expected a property name")
    end
    local lower = name:lower()
    if lower == "source" or lower == "scriptguid" or lower == "linkedsource" then
        fail("edit the script file instead (studio/<place>/Files); it syncs with conflict checks")
    end
    if lower == "parent" and name ~= "Parent" or lower == "name" and name ~= "Name" then
        fail("use the exact property name, Parent or Name")
    end
end

local function planProperty(instance, name, value, cleared)
    checkProperty(name)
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
    local oldPath = if name == "Parent" then pathOf(instance) else nil
    return {
        name = name,
        apply = function()
            guard()
            instance[name] = planned
        end,
        revert = function()
            guard()
            instance[name] = current
        end,
        restored = function()
            return sameValue(instance[name], current) and (not oldPath or pathOf(instance) == oldPath)
        end,
        holds = function()
            return sameValue(instance[name], planned, "applied")
        end,
    }, planned
end

local function planAttributes(instance, values, cleared)
    if type(values) ~= "table" then
        fail("Attributes must be an object")
    end
    local before = instance:GetAttributes()
    local planned, keys = table.clone(before), {}
    local function validate(key)
        if type(key) ~= "string" or #key > 100 or key:sub(1, 3) == "RBX" or not key:match("^[%w_./%-]+$") then
            fail("invalid attribute name")
        end
        keys[key] = true
    end
    for key, value in values do
        validate(key)
        planned[key] = attributeValue(value)
    end
    for _, key in cleared do
        validate(key)
        planned[key] = nil
    end
    local function put(from)
        for key in keys do
            guard()
            instance:SetAttribute(key, from[key])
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
            return sameValue(instance:GetAttributes(), before)
        end,
        holds = function()
            return sameValue(instance:GetAttributes(), planned, "applied")
        end,
    }
end

local function planTags(instance, tags)
    if not listOf(tags, "string") then
        fail("Tags must be a list of strings")
    end
    local function asSet(list)
        local set = {}
        for _, tag in list do
            set[tag] = true
        end
        return set
    end
    local before, planned = asSet(instance:GetTags()), asSet(tags)
    local function put(wanted)
        local current = asSet(instance:GetTags())
        for tag in current do
            if not wanted[tag] then
                guard()
                instance:RemoveTag(tag)
            end
        end
        for tag in wanted do
            if not current[tag] then
                guard()
                instance:AddTag(tag)
            end
        end
    end
    return {
        name = "Tags",
        apply = function()
            put(planned)
        end,
        revert = function()
            put(before)
        end,
        restored = function()
            return sameValue(asSet(instance:GetTags()), before)
        end,
        holds = function()
            return sameValue(asSet(instance:GetTags()), planned)
        end,
    }
end

local function planProperties(instance, creating)
    local plan, move = {}, nil
    local properties = request.properties
    if type(properties) ~= "table" or not listOf(request.cleared, "string")
        or not listOf(request.cleared_attributes, "string") then
        fail("invalid property list")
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
    if table.find(request.cleared, "Name") then
        fail("Name must be a string")
    end

    for name, value in properties do
        if name == "Attributes" then
            table.insert(plan, planAttributes(instance, value, request.cleared_attributes))
        elseif name == "Tags" then
            table.insert(plan, planTags(instance, value))
        else
            local step, parent = planProperty(instance, name, value, false)
            if name == "Parent" then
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
        table.insert(plan, (planProperty(instance, name, nil, true)))
    end
    -- Last, because moving back would put the instance after its siblings and change their ~numbers.
    if move then
        table.insert(plan, move)
    end
    return plan
end

local function applyPlan(plan)
    for index, step in plan do
        -- A step that fails may have made a part of its change.
        table.insert(unchanged, step.restored)
        local ok, message = pcall(step.apply)
        if not ok then
            for previous = index, 1, -1 do
                pcall(plan[previous].revert)
            end
            segments = {}
            fail(`{step.name}: {message}`)
        end
    end
    segments = {}
end

local function verifyPlan(plan)
    local changed, unverified = {}, {}
    for _, step in plan do
        local ok, holds = pcall(step.holds)
        table.insert(if ok and holds then changed else unverified, step.name)
    end
    return changed, unverified
end

-- Also checked after cancelling a recording, which can take back changes by itself.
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

function operations.set()
    local instance = resolve(request.path)
    if instance == game then
        fail("path must name one instance, such as Workspace.Map.Door")
    end
    local plan = planProperties(instance, false)
    if request.if_properties ~= nil then
        if type(request.if_properties) ~= "table" or not next(request.if_properties) then
            fail("if_properties must be a nonempty object")
        end
        for name, expected in request.if_properties do
            checkProperty(name)
            if not sameValue(readProperty(instance, name), expected, "expected") then
                fail(`if_properties: {name} differs or could not be read. Read the instance again`)
            end
        end
    end
    applyPlan(plan)
    local changed, unverified = verifyPlan(plan)
    local applied = not isRestored()
    touched = instance
    return {
        path = if envelope.batch then nil else pathOf(instance),
        changed = changed,
        unverified_properties = if #unverified > 0 then unverified else nil,
    }, applied
end

local function addInstance(instance, apply, branch)
    local done, result = pcall(apply)
    local function removed()
        if instance.Parent then
            return false
        end
        for _, node in branch or {} do
            if node.copy and node.copy:IsDescendantOf(game) then
                return false
            end
        end
        return true
    end
    unchanged = { removed }
    if not done then
        pcall(function()
            if instance.Parent then
                guard()
                instance.Parent = nil
            elseif removed() then
                instance:Destroy()
                unchanged = {}
            end
        end)
        fail(result)
    end
    touched = instance
    return result
end

function operations.create()
    if type(request.class) ~= "string" or request.name ~= nil and type(request.name) ~= "string"
        or request.source ~= nil and type(request.source) ~= "string" then
        fail("class, name and source must be strings")
    end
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
    guard()
    local ok, instance = pcall(Instance.new, request.class)
    if not ok then
        fail(`{request.class} is not a creatable class`)
    end
    local result = addInstance(instance, function()
        guard()
        instance.Name = request.name or request.class
        if isScript(instance) then
            guard()
            instance.Source = request.source or ""
            if instance.Source ~= (request.source or "") then
                fail("script source could not be verified")
            end
        elseif request.source ~= nil then
            fail("source is only for a script")
        end
        local plan = planProperties(instance, true)
        applyPlan(plan)
        guard()
        instance.Parent = parent
        segments = {}
        if instance.Parent ~= parent then
            fail("Studio did not keep the new parent")
        end
        local _, unverified = verifyPlan(plan)
        if isScript(instance) and instance.Source ~= (request.source or "") then
            table.insert(unverified, "Source")
        end
        local created: any = summary(instance)
        created.unverified_properties = if #unverified > 0 then unverified else nil
        return created
    end)
    if request.number then
        made[request.number] = instance
    end
    return result
end

local function cloneGuid(instance)
    local read, raw = pcall(function()
        return instance.ScriptGuid
    end)
    if not read then
        fail("could not read ScriptGuid to verify clone identity")
    end
    if type(raw) ~= "string" then
        return nil
    end
    raw = raw:match("^%{(.-)%}$") or raw
    if #raw == 36 and raw:match("^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x+$") then
        local guid = raw:gsub("-", ""):lower()
        return if guid:find("[^0]") then guid else nil
    end
    return nil
end

local function cloneScript(instance, owners, detached)
    local guid = cloneGuid(instance)
    if not guid or owners[guid] and owners[guid] ~= instance then
        fail("clone needs a distinct, valid ScriptGuid for every script")
    end
    owners[guid] = instance
    local ok, text = pcall(function()
        local source = instance.Source
        if detached or game:GetService("ScriptEditorService"):GetEditorSource(instance) == source then
            return source
        end
        return nil
    end)
    if not ok or type(text) ~= "string" then
        fail("script Source differs from the editor or could not be verified")
    end
    return guid, text
end

local function checkOwners(owners)
    if not next(owners) then
        return
    end
    for _, service in game:GetChildren() do
        if isHidden(service) then
            continue
        end
        for _, item in service:GetDescendants() do
            if isScript(item) then
                local owner = owners[cloneGuid(item)]
                if owner and owner ~= item then
                    fail("another script has this ScriptGuid")
                end
            end
        end
    end
end

-- Native Clone silently skips non-archivable descendants. Keep identities and sibling order for readback.
local function clonePlan(source, owners)
    local branch = { { original = source } }
    local index = 1
    while index <= #branch do
        local node = branch[index]
        local original = node.original
        if original == script or original:IsA("Plugin") or original:IsA("PluginGui") then
            fail("cannot clone a plugin or its contents")
        end
        if original.Archivable ~= true then
            fail("clone requires Archivable on the entire source tree")
        end
        if isScript(original) then
            node.guid, node.text = cloneScript(original, owners, false)
        end
        local children = original:GetChildren()
        node.name, node.parent = original.Name, original.Parent
        node.offset, node.count = #branch, #children
        for _, child in children do
            table.insert(branch, { original = child })
        end
        index += 1
    end
    return branch
end

local function verifyClone(branch, owners, name, parent)
    local detached = parent == nil
    if not detached and (not parent:IsDescendantOf(game) or not branch[1].original:IsDescendantOf(game)) then
        mayHaveChanged = true
        fail("clone source or parent left the place during parenting")
    end
    if branch[1].copy.Parent ~= parent or #branch[1].original:GetDescendants() ~= #branch - 1 then
        fail("clone parent or source tree changed")
    end
    for index, node in branch do
        local original, copy = node.original, node.copy
        if copy == original or copy.ClassName ~= original.ClassName or copy.Archivable ~= true or original.Archivable ~= true
            or original.Name ~= node.name or original.Parent ~= node.parent
            or copy.Name ~= (if index == 1 then name else node.name) then
            fail("clone did not preserve the source tree")
        end
        local children = copy:GetChildren()
        if #children ~= node.count then
            fail("clone did not preserve all descendants")
        end
        for ordinal, child in children do
            local entry = branch[node.offset + ordinal]
            if child.Parent ~= copy or entry.copy and child ~= entry.copy then
                fail("clone descendants changed during parenting")
            end
            entry.copy = child
        end
        if node.guid then
            local id, text = cloneScript(copy, owners, detached)
            local originalId, originalText = cloneScript(original, owners, false)
            if node.copyId and node.copyId ~= id or node.guid ~= originalId
                or node.text ~= text or node.text ~= originalText then
                fail("script identity or source changed during clone")
            end
            node.copyId = id
        end
    end
    checkOwners(owners)
end

function operations.clone()
    local source = resolve(request.path)
    if isProtected(source) then
        fail("services cannot be cloned")
    end
    local parent = if request.parent ~= nil then resolve(request.parent) else source.Parent
    if parent == game or parent == source or parent:IsDescendantOf(source) then
        fail("clone under a service and outside the source tree")
    end
    local name = if request.name ~= nil then request.name else source.Name
    if type(name) ~= "string" or name == "" or name:find("%z") or not utf8.len(name) then
        fail("clone needs a nonempty UTF-8 name without NUL")
    end
    local owners = {}
    local branch = clonePlan(source, owners)
    guard()
    local copy = source:Clone()
    if not copy or copy == source or copy.Parent ~= nil then
        fail("Studio did not return a detached clone")
    end
    branch[1].copy = copy
    return addInstance(copy, function()
        guard()
        copy.Name = name
        verifyClone(branch, owners, name, nil)
        guard()
        if not parent:IsDescendantOf(game) or not source:IsDescendantOf(game) then
            fail("clone source or parent left the place")
        end
        copy.Parent = parent
        segments = {}
        guard()
        verifyClone(branch, owners, name, parent)
        local path, from = {}, {}
        local result: any = summary(copy, path)
        result.cloned_from = pathOf(source, from)
        result.path_segments, result.cloned_from_segments = path, from
        result.descendants = #branch - 1
        return result
    end, branch)
end

function operations.delete()
    local instance = resolve(request.path)
    if isProtected(instance) then
        fail("services cannot be deleted")
    end
    local path, descendants = pathOf(instance), #instance:GetDescendants()
    local parent = instance.Parent
    table.insert(unchanged, function()
        return instance.Parent == parent and pathOf(instance) == path
    end)
    -- Destroy would lock Parent, and Studio's undo could not bring the instance back.
    guard()
    instance.Parent = nil
    if instance.Parent then
        fail("Studio did not remove the instance")
    end
    return { deleted = path, descendants = descendants }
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
        guard()
        request, unchanged, touched = item, {}, nil
        if writes then
            segments = {}
        end
        local ok, result, applied = pcall(operation)
        if interrupted then
            fail(result)
        end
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
        if writes and (if ok then applied ~= false else not entry.restored) then
            changed = true
            mayHaveChanged = true
            if not ok then
                break
            end
        end
    end
    -- A later rename or move can change the ~number of an earlier path.
    segments = {}
    for entry, instance in instances do
        entry.result.path = pathOf(instance)
    end
    return { results = entries }, changed
end

local function answer()
    local op, operation = request.op, operations[request.op]
    local writes = op == "set" or op == "create" or op == "delete" or op == "clone"
    if not operation or request.writes ~= writes
        or embedded and (op == "delete" or op == "clone") and request.confirm ~= true then
        fail("invalid instance operation or missing confirmation")
    end
    if op == "clone" then
        local allowed = { op = true, writes = true, place_id = true, confirm = true, datamodel_type = true,
            path = true, parent = true, name = true }
        for key in request do
            if not allowed[key] then
                fail("clone accepts only a single path, optional parent and name")
            end
        end
        if request.path == nil or request.confirm ~= nil and request.confirm ~= true then
            fail("missing clone path or confirmation")
        end
    end
    if request.if_properties ~= nil and (op ~= "set" or request.batch ~= nil) then
        fail("if_properties requires a single set")
    end
    guard()
    if request.batch ~= nil then
        local batch = request.batch
        if not (writes or op == "get") or not listOf(batch, "table") or #batch == 0
            or #batch > (if writes then 100 else 500) then
            fail("invalid instance batch")
        end
        for _, item in batch do
            if item.if_properties ~= nil or item.batch ~= nil then
                fail("invalid instance in batch, if_properties requires a single set")
            end
        end
        local single = operation
        operation = function()
            return runBatch(single)
        end
    end
    if not writes then
        return (operation())
    end

    -- Studio MCP can already own a recording. The plugin must get one of its own.
    local ChangeHistoryService = game:GetService("ChangeHistoryService")
    local started, recording = pcall(function()
        return ChangeHistoryService:TryBeginRecording(`StudioWorkflow {op}`)
    end)
    local recordingOpen = started and type(recording) == "string" and recording ~= ""
    if embedded and not recordingOpen then
        fail("Studio could not start an undo recording")
    end
    local ok, result, changed = pcall(function()
        guard()
        local answer, applied = operation()
        guard()
        return answer, applied
    end)
    if recordingOpen then
        local kind = if ok and changed ~= false then Enum.FinishRecordingOperation.Commit else Enum.FinishRecordingOperation.Cancel
        local finished = pcall(function()
            ChangeHistoryService:FinishRecording(recording, kind)
        end)
        if not finished then
            if ok and changed ~= false then
                mayHaveChanged = true
                fail("Studio could not finish the undo recording. Read the changes back")
            end
            fail("Studio could not cancel the undo recording")
        end
    end
    if not ok then
        fail(result)
    end
    result.undo_step = recordingOpen and changed ~= false
    return result
end

local ok, result = pcall(answer)
local reply: any = if ok then { ok = true, result = result }
    else { ok = false, error = tostring(result), restored = not mayHaveChanged and isRestored() }
if embedded then
    return clean(reply)
end
local encoded, text = pcall(function()
    return HttpService:JSONEncode(clean(reply))
end)
if not encoded then
    text = HttpService:JSONEncode({ ok = false, error = "the answer could not be encoded", restored = false })
end
return MARK .. text
