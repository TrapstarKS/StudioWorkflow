-- The Roblox API that a script sees in `run`. An instance is a light userdata, so it costs nothing to
-- list, compares by value and works as a table key. A Vector3 is the native vector.
local native, fileName, arguments = ...

local READ_ONLY = "run only reads the file. To change or save a place, use `lune run script.luau file`"
local make = {}
local rawType, getMeta = type, getmetatable

local function typeOf(value)
    local kind = rawType(value)
    if kind == "vector" then
        return "Vector3"
    elseif kind == "userdata" then
        return "Instance"
    elseif kind == "table" then
        local meta = getMeta(value)
        return if rawType(meta) == "table" then rawget(meta, "__type") or "table" else "table"
    end
    return kind
end

-- the data types are tables here and userdata in Roblox: a walk over a table must not enter them
local function typeName(value)
    local kind = rawType(value)
    return if kind == "table" and typeOf(value) ~= "table" then "userdata" else kind
end

local function readOnly()
    error(READ_ONLY, 2)
end

local short = native.short

-- Roblox keeps these fields as 32-bit floats: Color3.fromRGB(1, 2, 3) equals the one from the file
local function single(value)
    return if rawType(value) == "number" then vector.create(value, 0, 0).x else value
end

local function numbers(...)
    local texts = { ... }
    for index, value in texts do
        texts[index] = short(value)
    end
    return table.concat(texts, ", ")
end

-- Fields that are not stored come from `getters`, then `methods`.
local function datatype(name, methods, getters, toText)
    local meta = { __type = name, __tostring = toText }
    meta.__index = function(self, key)
        local getter = getters and getters[key]
        if getter then
            return getter(self)
        end
        local method = methods and methods[key]
        if method == nil then
            error(`{tostring(key)} is not a valid member of {name}`, 2)
        end
        return method
    end
    meta.__newindex = function(_, key)
        error(`{tostring(key)} cannot be assigned to`, 2)
    end
    return meta
end

-- Vector3 --------------------------------------------------------------------------------------------

local Vector3 = {
    new = function(x, y, z)
        return vector.create(x or 0, y or 0, z or 0)
    end,
    zero = vector.zero,
    one = vector.one,
    xAxis = vector.create(1, 0, 0),
    yAxis = vector.create(0, 1, 0),
    zAxis = vector.create(0, 0, 1),
}

local function fuzzy(a, b, epsilon)
    return vector.magnitude(a - b) <= (epsilon or 1e-5) * math.max(1, vector.magnitude(a))
end

local vectorMethods = {
    Dot = vector.dot,
    Cross = vector.cross,
    Abs = vector.abs,
    Floor = vector.floor,
    Ceil = vector.ceil,
    Sign = vector.sign,
    Max = vector.max,
    Min = vector.min,
    Angle = vector.angle,
    FuzzyEq = fuzzy,
    Lerp = function(a, b, alpha)
        return a + (b - a) * alpha
    end,
}
-- v.X never comes here, v[axis] does
local vectorGetters = {
    Magnitude = vector.magnitude,
    Unit = vector.normalize,
    X = function(self) return self.x end,
    Y = function(self) return self.y end,
    Z = function(self) return self.z end,
}
vectorGetters.x, vectorGetters.y, vectorGetters.z = vectorGetters.X, vectorGetters.Y, vectorGetters.Z

native.vectorMeta({
    __type = "Vector3",
    __index = function(self, key)
        local getter = vectorGetters[key]
        if getter then
            return getter(self)
        end
        local method = vectorMethods[key]
        if method == nil then
            error(`{tostring(key)} is not a valid member of Vector3`, 2)
        end
        return method
    end,
    __tostring = function(self)
        return numbers(self.x, self.y, self.z)
    end,
})

-- Vector2 --------------------------------------------------------------------------------------------

local Vector2 = {}
local vector2Meta
vector2Meta = datatype("Vector2", {
    Dot = function(a, b)
        return a.X * b.X + a.Y * b.Y
    end,
    Cross = function(a, b)
        return a.X * b.Y - a.Y * b.X
    end,
    Lerp = function(a, b, alpha)
        return a + (b - a) * alpha
    end,
}, {
    Magnitude = function(self)
        return math.sqrt(self.X * self.X + self.Y * self.Y)
    end,
    Unit = function(self)
        return self / self.Magnitude
    end,
}, function(self)
    return numbers(self.X, self.Y)
end)

function Vector2.new(x, y)
    return setmetatable({ X = single(x or 0), Y = single(y or 0) }, vector2Meta)
end

local function each2(operation)
    return function(a, b)
        local first = if rawType(a) == "number" then { X = a, Y = a } else a
        local second = if rawType(b) == "number" then { X = b, Y = b } else b
        return Vector2.new(operation(first.X, second.X), operation(first.Y, second.Y))
    end
end

vector2Meta.__add = each2(function(a, b) return a + b end)
vector2Meta.__sub = each2(function(a, b) return a - b end)
vector2Meta.__mul = each2(function(a, b) return a * b end)
vector2Meta.__div = each2(function(a, b) return a / b end)
vector2Meta.__unm = function(self) return Vector2.new(-self.X, -self.Y) end
vector2Meta.__eq = function(a, b) return a.X == b.X and a.Y == b.Y end
vector2Meta.__json = function(self) return { self.X, self.Y } end
Vector2.zero, Vector2.one = Vector2.new(0, 0), Vector2.new(1, 1)
Vector2.xAxis, Vector2.yAxis = Vector2.new(1, 0), Vector2.new(0, 1)

-- CFrame: the position and the three columns of the rotation -----------------------------------------

local CFrame = {}
local cframeMeta

local function frame(position, right, up, back)
    return setmetatable({ Position = position, RightVector = right, UpVector = up, ZVector = back }, cframeMeta)
end

local function rotate(self, value)
    return self.RightVector * value.x + self.UpVector * value.y + self.ZVector * value.z
end

local function unrotate(self, value)
    return vector.create(vector.dot(self.RightVector, value), vector.dot(self.UpVector, value),
        vector.dot(self.ZVector, value))
end

local function multiply(a, b)
    if rawType(b) == "vector" then
        return a.Position + rotate(a, b)
    end
    return frame(a.Position + rotate(a, b.Position), rotate(a, b.RightVector), rotate(a, b.UpVector),
        rotate(a, b.ZVector))
end

local function parts(self)
    local p, r, u, b = self.Position, self.RightVector, self.UpVector, self.ZVector
    return p.x, p.y, p.z, r.x, u.x, b.x, r.y, u.y, b.y, r.z, u.z, b.z
end

local function inverse(self)
    local r, u, b = self.RightVector, self.UpVector, self.ZVector
    return frame(-unrotate(self, self.Position), vector.create(r.x, u.x, b.x), vector.create(r.y, u.y, b.y),
        vector.create(r.z, u.z, b.z))
end

local function clampedAsin(value)
    return math.asin(math.clamp(value, -1, 1))
end

local function toOrientation(self)
    local r, u, b = self.RightVector, self.UpVector, self.ZVector
    return clampedAsin(-b.y), math.atan2(b.x, b.z), math.atan2(r.y, u.y)
end

local function toAxisAngle(self)
    local r, u, b = self.RightVector, self.UpVector, self.ZVector
    local axis = vector.create(u.z - b.y, b.x - r.z, r.y - u.x)
    local angle = math.atan2(vector.magnitude(axis), r.x + u.y + b.z - 1)
    if vector.magnitude(axis) > 1e-6 then
        return vector.normalize(axis), angle
    elseif angle < 1 then
        return vector.create(1, 0, 0), 0
    end
    -- half a turn: the axis is the longest column of R + I
    local best = vector.zero
    for _, column in { r + vector.create(1, 0, 0), u + vector.create(0, 1, 0), b + vector.create(0, 0, 1) } do
        if vector.magnitude(column) > vector.magnitude(best) then
            best = column
        end
    end
    return vector.normalize(best), angle
end

local function each(self, change)
    return function(...)
        local results = { ... }
        for index, value in results do
            results[index] = change(self, value)
        end
        return table.unpack(results)
    end
end

local function relative(self, other)
    return multiply(inverse(self), other)
end

local function pointToObject(self, point)
    return unrotate(self, point - self.Position)
end

cframeMeta = datatype("CFrame", {
    Inverse = inverse,
    GetComponents = parts,
    components = parts,
    ToOrientation = toOrientation,
    ToEulerAnglesYXZ = toOrientation,
    ToEulerAnglesXYZ = function(self)
        local r, u, b = self.RightVector, self.UpVector, self.ZVector
        return math.atan2(-b.y, b.z), clampedAsin(b.x), math.atan2(-u.x, r.x)
    end,
    ToAxisAngle = toAxisAngle,
    ToWorldSpace = function(self, ...) return each(self, multiply)(...) end,
    ToObjectSpace = function(self, ...) return each(self, relative)(...) end,
    PointToWorldSpace = function(self, ...) return each(self, multiply)(...) end,
    PointToObjectSpace = function(self, ...) return each(self, pointToObject)(...) end,
    VectorToWorldSpace = function(self, ...) return each(self, rotate)(...) end,
    VectorToObjectSpace = function(self, ...) return each(self, unrotate)(...) end,
    Orthonormalize = function(self)
        return CFrame.fromMatrix(self.Position, vector.normalize(self.RightVector), self.UpVector)
    end,
    Lerp = function(self, goal, alpha)
        local axis, angle = toAxisAngle(relative(self, goal))
        local turned = multiply(self, CFrame.fromAxisAngle(axis, angle * alpha))
        return frame(self.Position + (goal.Position - self.Position) * alpha, turned.RightVector, turned.UpVector,
            turned.ZVector)
    end,
    FuzzyEq = function(self, other, epsilon)
        return fuzzy(self.Position, other.Position, epsilon) and fuzzy(self.RightVector, other.RightVector, epsilon)
            and fuzzy(self.UpVector, other.UpVector, epsilon)
    end,
}, {
    X = function(self) return self.Position.x end,
    Y = function(self) return self.Position.y end,
    Z = function(self) return self.Position.z end,
    p = function(self) return self.Position end,
    XVector = function(self) return self.RightVector end,
    YVector = function(self) return self.UpVector end,
    LookVector = function(self) return -self.ZVector end,
    Rotation = function(self) return frame(vector.zero, self.RightVector, self.UpVector, self.ZVector) end,
}, function(self)
    return numbers(parts(self))
end)
cframeMeta.__mul = multiply
cframeMeta.__add = function(a, b) return frame(a.Position + b, a.RightVector, a.UpVector, a.ZVector) end
cframeMeta.__sub = function(a, b) return frame(a.Position - b, a.RightVector, a.UpVector, a.ZVector) end
cframeMeta.__eq = function(a, b)
    return a.Position == b.Position and a.RightVector == b.RightVector and a.UpVector == b.UpVector
        and a.ZVector == b.ZVector
end
cframeMeta.__json = function(self)
    local x, y, z = toOrientation(self)
    local function degrees(angle)
        return math.round(math.deg(angle) * 1000) / 1000
    end
    return { position = self.Position, orientation = { degrees(x), degrees(y), degrees(z) } }
end

local X_AXIS, Y_AXIS, Z_AXIS = Vector3.xAxis, Vector3.yAxis, Vector3.zAxis

local function turnX(angle)
    local c, s = math.cos(angle), math.sin(angle)
    return frame(vector.zero, X_AXIS, vector.create(0, c, s), vector.create(0, -s, c))
end

local function turnY(angle)
    local c, s = math.cos(angle), math.sin(angle)
    return frame(vector.zero, vector.create(c, 0, -s), Y_AXIS, vector.create(s, 0, c))
end

local function turnZ(angle)
    local c, s = math.cos(angle), math.sin(angle)
    return frame(vector.zero, vector.create(c, s, 0), vector.create(-s, c, 0), Z_AXIS)
end

function CFrame.lookAt(at, target, up)
    local back = vector.normalize(at - target)
    local right = vector.cross(up or Y_AXIS, back)
    if vector.magnitude(at - target) == 0 then
        return frame(at, X_AXIS, Y_AXIS, Z_AXIS)
    elseif vector.magnitude(right) < 1e-6 then
        right = if back.y > 0 then X_AXIS else -X_AXIS
    end
    right = vector.normalize(right)
    return frame(at, right, vector.cross(back, right), back)
end

function CFrame.new(x, y, z, r00, r01, r02, r10, r11, r12, r20, r21, r22)
    if x == nil then
        return frame(vector.zero, X_AXIS, Y_AXIS, Z_AXIS)
    elseif rawType(x) == "vector" then
        return if y then CFrame.lookAt(x, y) else frame(x, X_AXIS, Y_AXIS, Z_AXIS)
    end
    local position = vector.create(x, y, z)
    if r00 == nil then
        return frame(position, X_AXIS, Y_AXIS, Z_AXIS)
    elseif r11 == nil then
        local size = math.sqrt(r00 * r00 + r01 * r01 + r02 * r02 + r10 * r10)
        local i, j, k, w = r00 / size, r01 / size, r02 / size, r10 / size
        return frame(position,
            vector.create(1 - 2 * (j * j + k * k), 2 * (i * j + k * w), 2 * (i * k - j * w)),
            vector.create(2 * (i * j - k * w), 1 - 2 * (i * i + k * k), 2 * (j * k + i * w)),
            vector.create(2 * (i * k + j * w), 2 * (j * k - i * w), 1 - 2 * (i * i + j * j)))
    end
    return frame(position, vector.create(r00, r10, r20), vector.create(r01, r11, r21), vector.create(r02, r12, r22))
end

function CFrame.fromMatrix(position, right, up, back)
    return frame(position, right, up, back or vector.normalize(vector.cross(right, up)))
end

function CFrame.Angles(x, y, z)
    return turnX(x) * turnY(y) * turnZ(z)
end

function CFrame.fromOrientation(x, y, z)
    return turnY(y) * turnX(x) * turnZ(z)
end

function CFrame.fromAxisAngle(axis, angle)
    local unit, c, s = vector.normalize(axis), math.cos(angle), math.sin(angle)
    local function turn(value)
        return value * c + vector.cross(unit, value) * s + unit * (vector.dot(unit, value) * (1 - c))
    end
    return frame(vector.zero, turn(X_AXIS), turn(Y_AXIS), turn(Z_AXIS))
end

CFrame.fromEulerAnglesXYZ = CFrame.Angles
CFrame.fromEulerAnglesYXZ = CFrame.fromOrientation
CFrame.identity = CFrame.new()

-- The other data types -------------------------------------------------------------------------------

local function plain(name, fields, extra)
    local meta = datatype(name, extra and extra.methods, extra and extra.getters, extra and extra.text or function(self)
        local texts = {}
        for index, field in fields do
            local value = self[field]
            texts[index] = if rawType(value) == "number" then short(value) else tostring(value)
        end
        return table.concat(texts, ", ")
    end)
    meta.__eq = function(a, b)
        for _, field in fields do
            if a[field] ~= b[field] then
                return false
            end
        end
        return true
    end
    meta.__json = extra and extra.json or function(self)
        local list = {}
        for index, field in fields do
            list[index] = self[field]
        end
        return list
    end
    return function(...)
        local self = {}
        for index, field in fields do
            self[field] = single((select(index, ...)) or 0)
        end
        return setmetatable(self, meta)
    end, meta
end

local Color3 = {}
local function byte(value)
    return math.clamp(math.round(value * 255), 0, 255)
end
Color3.new = plain("Color3", { "R", "G", "B" }, {
    methods = {
        ToHex = function(self)
            return string.format("%02x%02x%02x", byte(self.R), byte(self.G), byte(self.B))
        end,
        ToHSV = function(self)
            local high, low = math.max(self.R, self.G, self.B), math.min(self.R, self.G, self.B)
            local span, hue = high - low, 0
            if span > 0 then
                hue = if high == self.R then (self.G - self.B) / span % 6
                    elseif high == self.G then (self.B - self.R) / span + 2
                    else (self.R - self.G) / span + 4
            end
            return hue / 6, if high > 0 then span / high else 0, high
        end,
        Lerp = function(self, goal, alpha)
            return Color3.new(self.R + (goal.R - self.R) * alpha, self.G + (goal.G - self.G) * alpha,
                self.B + (goal.B - self.B) * alpha)
        end,
    },
})
function Color3.fromRGB(r, g, b)
    return Color3.new((r or 0) / 255, (g or 0) / 255, (b or 0) / 255)
end
function Color3.fromHex(hex)
    local r, g, b = string.match(hex, "^#?(%x%x)(%x%x)(%x%x)$")
    if not r then
        error("Unable to convert characters to hex value", 2)
    end
    return Color3.fromRGB(tonumber(r, 16), tonumber(g, 16), tonumber(b, 16))
end
function Color3.fromHSV(hue, saturation, value)
    local function channel(offset)
        local k = (offset + hue * 6) % 6
        return value - value * saturation * math.clamp(math.min(k, 4 - k), 0, 1)
    end
    return Color3.new(channel(5), channel(3), channel(1))
end

local UDim, UDim2, Rect, NumberRange = {}, {}, {}, {}
local udimMeta, udim2Meta, newUDim2
UDim.new, udimMeta = plain("UDim", { "Scale", "Offset" })
udimMeta.__add = function(a, b) return UDim.new(a.Scale + b.Scale, a.Offset + b.Offset) end
udimMeta.__sub = function(a, b) return UDim.new(a.Scale - b.Scale, a.Offset - b.Offset) end
newUDim2, udim2Meta = plain("UDim2", { "X", "Y" }, {
    getters = {
        Width = function(self) return self.X end,
        Height = function(self) return self.Y end,
    },
    methods = {
        Lerp = function(a, b, alpha)
            local function mix(first, second)
                return UDim.new(first.Scale + (second.Scale - first.Scale) * alpha,
                    math.round(first.Offset + (second.Offset - first.Offset) * alpha))
            end
            return newUDim2(mix(a.X, b.X), mix(a.Y, b.Y))
        end,
    },
    text = function(self)
        return `\{{self.X}}, \{{self.Y}}`
    end,
})
udim2Meta.__add = function(a, b) return newUDim2(a.X + b.X, a.Y + b.Y) end
udim2Meta.__sub = function(a, b) return newUDim2(a.X - b.X, a.Y - b.Y) end
function UDim2.new(a, b, c, d)
    if rawType(a) == "table" then
        return newUDim2(a, b)
    end
    return newUDim2(UDim.new(a, b), UDim.new(c, d))
end
function UDim2.fromScale(x, y) return UDim2.new(x, 0, y, 0) end
function UDim2.fromOffset(x, y) return UDim2.new(0, x, 0, y) end

local newRect = plain("Rect", { "Min", "Max" }, {
    getters = {
        Width = function(self) return self.Max.X - self.Min.X end,
        Height = function(self) return self.Max.Y - self.Min.Y end,
    },
})
function Rect.new(a, b, c, d)
    if rawType(a) == "table" then
        return newRect(a, b)
    end
    return newRect(Vector2.new(a, b), Vector2.new(c, d))
end

local newRange = plain("NumberRange", { "Min", "Max" })
function NumberRange.new(low, high)
    return newRange(low, high or low)
end

local NumberSequence, NumberSequenceKeypoint, ColorSequence, ColorSequenceKeypoint = {}, {}, {}, {}
NumberSequenceKeypoint.new = plain("NumberSequenceKeypoint", { "Time", "Value", "Envelope" })
ColorSequenceKeypoint.new = plain("ColorSequenceKeypoint", { "Time", "Value" })
local function sequence(name, keypoint)
    local new, meta = plain(name, { "Keypoints" }, {
        text = function(self)
            local texts = {}
            for index, point in self.Keypoints do
                texts[index] = tostring(point)
            end
            return table.concat(texts, "; ")
        end,
        json = function(self) return self.Keypoints end,
    })
    meta.__eq = function(a, b)
        for index = 1, math.max(#a.Keypoints, #b.Keypoints) do
            if a.Keypoints[index] ~= b.Keypoints[index] then
                return false
            end
        end
        return true
    end
    return function(first, last)
        if typeOf(first) == "table" then
            return new(first)
        end
        return new({ keypoint(0, first), keypoint(1, if last == nil then first else last) })
    end
end
NumberSequence.new = sequence("NumberSequence", NumberSequenceKeypoint.new)
ColorSequence.new = sequence("ColorSequence", ColorSequenceKeypoint.new)

local PhysicalProperties, Font, Content, BrickColor = {}, {}, {}, {}
local newPhysical = plain("PhysicalProperties",
    { "Density", "Friction", "Elasticity", "FrictionWeight", "ElasticityWeight" })
function PhysicalProperties.new(density, friction, elasticity, frictionWeight, elasticityWeight)
    if rawType(density) ~= "number" then
        error("PhysicalProperties.new takes numbers in run, not a material", 2)
    end
    return newPhysical(density, friction, elasticity, frictionWeight or 1, elasticityWeight or 1)
end
local newFont = plain("Font", { "Family", "Weight", "Style" })
local newBrickColor = plain("BrickColor", { "Name", "Number", "Color" }, {
    text = function(self) return self.Name end,
    json = function(self) return self.Name end,
})
local contentMeta = datatype("Content", nil, nil, function(self)
    return rawget(self, "Uri") or (rawget(self, "Object") and native.path(self.Object)) or ""
end)
contentMeta.__index = nil
contentMeta.__eq = function(a, b) return a.Uri == b.Uri and a.Object == b.Object end
contentMeta.__json = tostring
local opaqueMeta = {}

-- Enums ----------------------------------------------------------------------------------------------

local enumTypes = {}
local itemMeta = datatype("EnumItem", {
    IsA = function(self, name) return self.EnumType == enumTypes[name] end,
}, nil, function(self)
    return `Enum.{self.EnumType.Name}.{self.Name}`
end)
itemMeta.__json = tostring

local function enumItem(enum, item, value)
    local found = enum.items[value]
    if not found then
        found = setmetatable({ Name = item, Value = value, EnumType = enum }, itemMeta)
        enum.items[value] = found
    end
    return found
end

local enumMethods = {
    GetEnumItems = function(self)
        local items = {}
        for _, row in native.enumItems(self.Name) do
            table.insert(items, enumItem(self, row[1], row[2]))
        end
        return items
    end,
    FromValue = function(self, value)
        local item, number = native.enum(self.Name, value)
        return if item then enumItem(self, item, number) else nil
    end,
}
enumMethods.FromName = function(self, name)
    local item, number = native.enum(self.Name, name)
    return if item then enumItem(self, item, number) else nil
end
local enumMeta = {
    __type = "Enum",
    __tostring = function(self) return self.Name end,
    __index = function(self, key)
        local found = enumMethods[key] or enumMethods.FromName(self, key)
        if not found then
            error(`{tostring(key)} is not a valid member of "Enum.{self.Name}"`, 2)
        end
        return found
    end,
}

local function enumType(name)
    local found = enumTypes[name]
    if not found and native.enumItems(name) then
        found = setmetatable({ Name = name, items = {} }, enumMeta)
        enumTypes[name] = found
    end
    return found
end

local Enum = setmetatable({}, {
    __type = "Enums",
    __index = function(_, name)
        return enumType(name) or error(`{tostring(name)} is not a valid member of "Enum"`, 2)
    end,
})

-- What native.get names as the first result ----------------------------------------------------------

make.CFrame = CFrame.new
make.Vector2 = Vector2.new
make.Color3 = Color3.new
make.UDim = UDim.new
make.UDim2 = UDim2.new
make.Rect = Rect.new
make.NumberRange = NumberRange.new
make.PhysicalProperties = PhysicalProperties.new
make.BrickColor = function(name, number, r, g, b)
    return newBrickColor(name, number, Color3.fromRGB(r, g, b))
end
function BrickColor.new(value)
    local name, number, r, g, b = native.brickColor(value)
    if not name then
        error(`run knows no BrickColor {tostring(value)}: give its name or its number`, 2)
    end
    return make.BrickColor(name, number, r, g, b)
end
make.Enum = function(name, item, value)
    local enum = enumType(name)
    return if enum then enumItem(enum, item, value) else value
end
make.Font = function(family, weight, style)
    return newFont(family, enumType("FontWeight"):FromValue(weight), enumType("FontStyle"):FromValue(style))
end
function Font.new(family, weight, style)
    return newFont(family, weight or Enum.FontWeight.Regular, style or Enum.FontStyle.Normal)
end
make.Content = function(uri, object)
    local source = if uri then "Uri" elseif object then "Object" else "None"
    return setmetatable({ Uri = uri, Object = object, SourceType = Enum.ContentSourceType[source] }, contentMeta)
end
make.NumberSequence = function(flat)
    local points = {}
    for index = 1, #flat, 3 do
        table.insert(points, NumberSequenceKeypoint.new(flat[index], flat[index + 1], flat[index + 2]))
    end
    return NumberSequence.new(points)
end
make.ColorSequence = function(flat)
    local points = {}
    for index = 1, #flat, 4 do
        table.insert(points, ColorSequenceKeypoint.new(flat[index],
            Color3.new(flat[index + 1], flat[index + 2], flat[index + 3])))
    end
    return ColorSequence.new(points)
end
make.Opaque = function(kind, text)
    local meta = opaqueMeta[kind]
    if not meta then
        meta = datatype(kind, nil, nil, function(self) return rawget(self, "text") end)
        meta.__json = tostring
        opaqueMeta[kind] = meta
    end
    return setmetatable({ text = text }, meta)
end

function Content.fromUri(uri) return make.Content(uri) end
Content.none = make.Content()

-- Checked before they allocate: the watchdog only sees the memory once it is taken.
local HUGE = 64 * 1024 * 1024
local function limited(library, name, size)
    local original = library[name]
    library[name] = function(...)
        if (size(...) or 0) > HUGE then
            error(`{name} was asked for more than {HUGE // 1048576} MB`, 2)
        end
        return original(...)
    end
end
limited(string, "rep", function(value, count, between)
    return #tostring(value) * (tonumber(count) or 0) + #tostring(between or "") * (tonumber(count) or 0)
end)
limited(table, "create", function(count) return (tonumber(count) or 0) * 16 end)
limited(buffer, "create", tonumber)
limited(table, "concat", function(list, between, first, last)
    local size, gap = 0, #tostring(between or "")
    for index = first or 1, last or #list do
        local value = list[index]
        size += (if rawType(value) == "string" then #value else 0) + gap
        if value == nil or size > HUGE then
            break
        end
    end
    return size
end)

local function build(kind, a, b, c, d, e, f, g, h, i, j, k, l)
    if kind == nil then
        return a
    end
    return make[kind](a, b, c, d, e, f, g, h, i, j, k, l)
end

-- Instance -------------------------------------------------------------------------------------------

local get, nameOf, classOf, parentOf = native.get, native.name, native.className, native.parent
local ancestry = {}

local function isA(self, class)
    local own = classOf(self)
    local known = ancestry[own]
    if not known then
        known = {}
        ancestry[own] = known
    end
    local answer = known[class]
    if answer == nil then
        answer = native.isA(self, class)
        known[class] = answer
    end
    return answer
end

local methods = {
    GetChildren = native.children,
    children = native.children,
    GetDescendants = native.descendants,
    Query = native.query,
    IsA = isA,
    IsDescendantOf = native.isDescendantOf,
    IsAncestorOf = function(self, other) return native.isDescendantOf(other, self) end,
    FindFirstChild = native.findName,
    WaitForChild = function(self, name) return native.findName(self, name, false) end,
    FindFirstDescendant = function(self, name) return native.findName(self, name, true) end,
    FindFirstChildOfClass = native.findClass,
    FindFirstChildWhichIsA = native.findIsA,
    FindFirstAncestor = native.ancestorName,
    FindFirstAncestorOfClass = native.ancestorClass,
    FindFirstAncestorWhichIsA = native.ancestorIsA,
    GetFullName = native.fullName,
    StoredProperties = native.stored,
    -- the property, or nil when the class has none by that name
    Read = function(self, name)
        if name == "Name" or name == "ClassName" or name == "Parent" then
            return self[name]
        end
        return build(get(self, name, true))
    end,
    HasTag = native.hasTag,
    GetTags = native.tags,
    GetAttribute = function(self, name) return build(native.attribute(self, name)) end,
    GetAttributes = function(self)
        local values = {}
        for _, row in native.attributes(self) do
            values[row.name] = build(table.unpack(row, 1, row.n))
        end
        return values
    end,
    GetScale = function(self) return self.Scale end,
    GetPivot = function(self)
        if isA(self, "BasePart") then
            return self.CFrame * self.PivotOffset
        end
        local primary = self.PrimaryPart
        return if primary then primary.CFrame * primary.PivotOffset else self.WorldPivot
    end,
    GetService = function(self, name)
        return native.service(name) or error(`This file has no {name}`, 2)
    end,
    FindService = function(_, name) return native.service(name) end,
}
for _, name in { "Destroy", "ClearAllChildren", "Remove", "Clone", "SetAttribute", "AddTag", "RemoveTag", "PivotTo",
    "ScaleTo", "SetPrimaryPartCFrame" } do
    methods[name] = readOnly
end

native.instanceMeta({
    __type = "Instance",
    __index = function(self, key)
        local method = methods[key]
        if method then
            return method
        elseif key == "Name" then
            return nameOf(self)
        elseif key == "ClassName" then
            return classOf(self)
        elseif key == "Parent" then
            return parentOf(self)
        end
        local kind, a, b, c, d, e, f, g, h, i, j, k, l = get(self, key)
        if kind == nil then
            return a
        elseif kind == "Error" then
            error(a, 2)
        end
        return make[kind](a, b, c, d, e, f, g, h, i, j, k, l)
    end,
    __newindex = function(_, key)
        error(`{tostring(key)} was not set: {READ_ONLY}`, 2)
    end,
    __tostring = nameOf,
})

-- print and the modules a Lune script asks for -------------------------------------------------------

local function describe(value, depth)
    local kind = rawType(value)
    if kind == "string" then
        return if depth > 0 then string.format("%q", value) else value
    elseif kind ~= "table" or getMeta(value) then
        return tostring(value)
    elseif depth > 5 then
        return "{...}"
    end
    local texts, count = {}, #value
    for index = 1, count do
        texts[index] = describe(value[index], depth + 1)
    end
    for key, item in value do
        if rawType(key) ~= "number" or key < 1 or key > count or key % 1 ~= 0 then
            local label = if rawType(key) == "string" then key else `[{describe(key, depth + 1)}]`
            table.insert(texts, `{label} = {describe(item, depth + 1)}`)
        end
    end
    return `\{{table.concat(texts, ", ")}}`
end

local function format(...)
    local texts = table.pack(...)
    for index = 1, texts.n do
        texts[index] = describe(texts[index], 0)
    end
    return table.concat(texts, " ")
end

local function print(...)
    native.write(format(...) .. "\n")
end

local place = native.place()
local file = table.freeze(setmetatable({}, {
    __len = function() return native.fileSize() end,
    __index = function() error("run holds the file open and does not hand over its bytes", 2) end,
    __tostring = function() return fileName end,
}))

local function refuse(what)
    return function()
        error(`{what} is not available in run, which reads {fileName} and nothing else. Use \`lune run\``, 2)
    end
end

local function open(value)
    if value ~= file then
        error(`run opens only {fileName}. Call it once per file, or use \`lune run\``, 3)
    end
end

local function runNow(callback, ...)
    if rawType(callback) == "thread" then
        local ok, problem = coroutine.resume(callback, ...)
        if not ok then
            error(problem, 0)
        end
        return callback
    end
    local thread = coroutine.create(callback)
    local ok, problem = coroutine.resume(thread, ...)
    if not ok then
        error(problem, 0)
    end
    return thread
end

local function refusing(what, module)
    return setmetatable(module, {
        __index = function(_, key)
            return refuse(`{what}.{tostring(key)}`)
        end,
    })
end

local Instance = { new = readOnly }
local types = {
    Instance = Instance, Enum = Enum, Vector3 = Vector3, Vector2 = Vector2, CFrame = CFrame, Color3 = Color3,
    UDim = UDim, UDim2 = UDim2, Rect = Rect, NumberRange = NumberRange, NumberSequence = NumberSequence,
    NumberSequenceKeypoint = NumberSequenceKeypoint, ColorSequence = ColorSequence, Font = Font, Content = Content,
    ColorSequenceKeypoint = ColorSequenceKeypoint, PhysicalProperties = PhysicalProperties, BrickColor = BrickColor,
}

local roblox = table.clone(types)
roblox.deserializePlace = function(value)
    open(value)
    return place
end
roblox.deserializeModel = function(value)
    open(value)
    return native.children(place)
end
roblox.serializePlace = readOnly
roblox.serializeModel = readOnly

local task = {
    spawn = runNow,
    defer = runNow,
    delay = function(_, callback, ...) return runNow(callback, ...) end,
    wait = function(seconds) return seconds or 0 end,
    cancel = function() end,
}

local function jsonOnly(kind)
    if string.lower(kind) ~= "json" then
        error(`run has serde for "json" only, not "{kind}"`, 3)
    end
end

local modules = {
    roblox = refusing("roblox", roblox),
    fs = refusing("fs", {
        readFile = function(path)
            if native.isFile(path) then
                return file
            end
            local index = native.given(path, nil, false)
            return if index then native.text(index) else native.missing(path, false)
        end,
        isFile = function(path)
            return native.isFile(path) or native.given(path, nil, false) ~= nil
        end,
        isDir = function() return false end,
        writeFile = readOnly,
        writeDir = readOnly,
    }),
    process = refusing("process", {
        args = arguments,
        env = {},
        os = native.os,
        arch = native.arch,
        cwd = "",
        exit = native.stop,
    }),
    serde = refusing("serde", {
        encode = function(kind, value, pretty)
            jsonOnly(kind)
            return native.encode(value, pretty == true)
        end,
        decode = function(kind, text)
            jsonOnly(kind)
            return native.decode(text)
        end,
    }),
    stdio = refusing("stdio", {
        write = native.write,
        ewrite = native.write,
        format = format,
        color = function() return "" end,
        style = function() return "" end,
    }),
    task = task,
}

local chunkName = debug.info
-- index of the file -> { its value }, or false while it loads
local loaded = {}

local function require(name)
    local lune = rawType(name) == "string" and string.match(name, "^@lune/(.*)$")
    if lune and modules[lune] then
        return modules[lune]
    elseif lune or rawType(name) ~= "string" then
        error(`run has @lune/roblox, fs, process, serde, stdio and task, not {tostring(name)}`, 2)
    end

    local index = native.given(name, chunkName(2, "s"), true) or native.missing(name, true)
    local found = loaded[index]
    if found == nil then
        loaded[index] = false
        found = { native.load(index) }
        loaded[index] = found
    elseif not found then
        error(`{name} is required while it loads, or it failed to load before`, 2)
    end
    return found[1]
end

local globals = table.clone(types)
globals.typeof = typeOf
globals.type = typeName
globals.print = print
globals.warn = print
globals.require = require
globals.task = task
globals.place = place
globals.game = place
globals.workspace = native.service("Workspace")
return globals
