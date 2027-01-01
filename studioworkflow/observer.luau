local HttpService = game:GetService("HttpService")
local RunService = game:GetService("RunService")
local ScriptEditorService = game:GetService("ScriptEditorService")
local StudioTestService = game:GetService("StudioTestService")

local pluginVersion = "1.8.7"
local configuration = __WORKFLOW_CONFIGURATION__

local placeId = game.PlaceId
local placeNumber = string.format("%.0f", placeId)
local placeName = configuration.places[placeNumber]

local CONSOLE_BATCH = 200
local CONSOLE_BUFFER = 2000
local CONSOLE_TEXT_LIMIT = 4000
local INVENTORY_SLICE_SECONDS = 0.005
-- After this long an inventory stops yielding and finishes at once: at a very low frame rate the slices
-- would otherwise delay the next heartbeat toward the bridge's stale-observer timeout.
local INVENTORY_YIELD_LIMIT_SECONDS = 3
local CAPABILITIES = { "operation_batch", "poll", "instances", "instance_clone" }
local OPERATION_BATCH = 16
local MAX_INSTANCE_SECONDS = 30
local MANIFEST_BYTES = 400000
local POLL_SECONDS = 6
-- Checked once a second, so with a poll open a heartbeat leaves every two seconds.
local POLLED_HEARTBEAT_SECONDS = 1.5

local function consoleLevel(messageType)
    if messageType == Enum.MessageType.MessageError then
        return "error"
    elseif messageType == Enum.MessageType.MessageWarning then
        return "warning"
    elseif messageType == Enum.MessageType.MessageInfo then
        return "info"
    end

    return "output"
end

-- Forwards this DataModel's Output to the bridge (the console tool). It never prints or warns itself, so a
-- failing request cannot feed its own error back into the Output; lines wait in a bounded buffer instead.
local function startConsoleForwarder()
    local isServer = RunService.IsServer ~= nil and RunService:IsServer()
    local source = if RunService:IsEdit() then "edit" elseif isServer then "server" else "client"
    local LogService = game:GetService("LogService")
    local pending = {}
    local dropped = 0
    local flushing = false
    local forwarding = true

    local function flush()
        while forwarding and game.PlaceId == placeId and #pending > 0 do
            local count = math.min(#pending, CONSOLE_BATCH)
            local lines = table.move(pending, 1, count, 1, {})
            local success, response = pcall(function()
                return HttpService:RequestAsync({
                    Url = configuration.endpoint .. "/console",
                    Method = "POST",
                    Headers = {
                        ["Content-Type"] = "application/json",
                        ["X-Studio-Workflow-Key"] = configuration.key,
                    },
                    Body = HttpService:JSONEncode({
                        place_id = placeId,
                        source = source,
                        lines = lines,
                        dropped = dropped,
                    }),
                })
            end)

            if not success or not response.Success then
                -- Bridge down or restarting: keep the lines and retry later.
                task.wait(5)
                return
            end

            dropped = 0
            pending = table.move(pending, count + 1, #pending, 1, {})
        end
    end

    local connection = LogService.MessageOut:Connect(function(message, messageType)
        if not forwarding or game.PlaceId ~= placeId then
            return
        end

        if #pending >= CONSOLE_BUFFER then
            dropped += 1
            return
        end

        table.insert(pending, {
            at = DateTime.now().UnixTimestampMillis / 1000,
            level = consoleLevel(messageType),
            text = string.sub(message, 1, CONSOLE_TEXT_LIMIT),
        })

        if flushing then
            return
        end

        flushing = true
        task.spawn(function()
            repeat
                task.wait(0.5)
                flush()
            until not forwarding or game.PlaceId ~= placeId or #pending == 0

            flushing = false
        end)
    end)

    return function()
        forwarding = false
        connection:Disconnect()
    end
end

if not placeName then
    return
end

if not RunService:IsEdit() then
    -- Play server and client DataModels only forward their Output; syncing runs in the Edit DataModel.
    local stopConsole = startConsoleForwarder()

    if plugin then
        plugin.Unloading:Connect(stopConsole)
    end

    return
end

local stopConsole = startConsoleForwarder()

local session = HttpService:GenerateGUID(false)
local connections = {}
local watched = {}
local identities = {}
local instancesById = {}
local sent = {}
local dirty = {}
local deleted = {}
local knownPaths = {}
local refreshPaths = false
local running = true
local initialized = false
local epoch = 0
local changeVersion = 0
local operationResults = {}
local pendingResults = {}
local attemptedOperations = {}
local outboundPaused = false
local serverPaused = false
local pauseUntil = 0
local failures = 0
local pendingTransportError
local obsoleteWork = {}
local pausedWork = {}
local incompleteSnapshot = {}
local lastHeartbeat = 0
local lastSyncWarning = ""
local lastInventory = 0
local guidEnabled = true
local wakeSignal = Instance.new("BindableEvent")
local wakePending = false
local wakeWaiting = false
local accepted = {}
local pollThread
local polling = false
local pollGeneration = 0
local pollSignals = 0

local function signalWake()
    wakePending = true

    if wakeWaiting then
        wakeSignal:Fire()
    end
end

local allowedRoots = {
    Workspace = true,
    ReplicatedFirst = true,
    ReplicatedStorage = true,
    ServerScriptService = true,
    ServerStorage = true,
    StarterPlayer = true,
    StarterGui = true,
    StarterPack = true,
    Lighting = true,
    SoundService = true,
}

local function canEdit()
    return game.PlaceId == placeId and RunService:IsEdit() and StudioTestService.EditModeActive
end

local EncodingService

-- The hash the bridge keeps for every source: SHA-256 of its UTF-8 bytes, in lowercase hex.
local function sourceHash(source)
    local bytes = EncodingService:ComputeStringHash(source, Enum.HashAlgorithm.Sha256)

    return (string.gsub(bytes, ".", function(byte)
        return string.format("%02x", string.byte(byte))
    end))
end

-- The manifest is offered only when this Studio gives the published SHA-256 of "abc".
local hashes, sample = pcall(function()
    EncodingService = game:GetService("EncodingService")
    return sourceHash("abc")
end)

if hashes and sample == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" then
    table.insert(CAPABILITIES, 1, "manifest")
end

local lastEditing = canEdit()

local function invalidate()
    epoch += 1
    initialized = false
    lastHeartbeat = 0
    signalWake()
end

local function refreshMode()
    local editing = canEdit()

    if editing ~= lastEditing then
        lastEditing = editing
        serverPaused = false
        pauseUntil = 0
        invalidate()
    end

    return editing
end

local function checkEpoch(expectedEpoch, requireEdit)
    local editing = refreshMode()

    if not running or expectedEpoch ~= epoch or game.PlaceId ~= placeId or (requireEdit and not editing) then
        error(obsoleteWork, 0)
    end
end

local function markDirty(instance)
    changeVersion += 1
    dirty[instance] = changeVersion
end

local function markDeleted(path)
    changeVersion += 1
    deleted[path] = changeVersion
end

local function transportCode(message)
    local text = string.lower(string.sub(tostring(message), 1, 512))
    if string.find(text, "private/reserved", 1, true) then
        return "private_ip_blocked"
    elseif string.find(text, "timeout", 1, true) or string.find(text, "timed out", 1, true) then
        return "timeout"
    elseif string.find(text, "connect", 1, true) then
        return "connect_failed"
    elseif string.find(text, "permission", 1, true) or string.find(text, "not enabled", 1, true) then
        return "http_disabled"
    end

    return "transport_failed"
end

local function httpRequest(endpoint, payload, requestTimeout, encodedRecords)
    local body
    if encodedRecords then
        -- Each row was already JSON-encoded to measure the batch.
        local envelope = HttpService:JSONEncode(payload)
        local field = if endpoint == "/snapshot/manifest" then ',"entries":[' else ',"scripts":['
        body = envelope:sub(1, -2) .. field .. table.concat(encodedRecords, ",") .. "]}"
    elseif endpoint == "/instance/result" then
        local encoded, text = pcall(HttpService.JSONEncode, HttpService, payload)
        if encoded and #text <= 768 * 1024 then
            body = text
        else
            local reason = if encoded then "Instance reply exceeds 768 KiB" else "Could not encode the instance reply"
            payload.reply = { ok = false, error = reason, restored = false }
        end
    end

    return {
        Url = configuration.endpoint .. endpoint,
        Method = "POST",
        Timeout = requestTimeout,
        Headers = {
            ["Content-Type"] = "application/json",
            ["X-Studio-Workflow-Key"] = configuration.key,
        },
        Body = body or HttpService:JSONEncode(payload),
    }
end

local function post(endpoint, payload, expectedEpoch, requireEdit, encodedRecords)
    checkEpoch(expectedEpoch, requireEdit)
    payload.place_id = game.PlaceId
    payload.session = session
    payload.protocol_version = 3
    payload.request_id = HttpService:GenerateGUID(false)
    payload.epoch = expectedEpoch
    payload.mode = if canEdit() then "Edit" else "Play"
    -- Keep retries byte-identical. Report a failure on the next distinct request.
    local reporting = pendingTransportError
    payload.plugin_transport_error = if reporting then reporting.code else nil

    local requestTimeout = if endpoint == "/snapshot/finish" then 55 else 8
    local requestDeadline = if endpoint == "/snapshot/finish" then 120 elseif endpoint == "/instance/result" then 8 else 55
    local request = httpRequest(endpoint, payload, requestTimeout, encodedRecords)
    local deadline = os.clock() + requestDeadline
    local decoded
    local lastTransportError

    while true do
        checkEpoch(expectedEpoch, requireEdit)
        local remaining = math.floor(deadline - os.clock())

        if remaining < 1 then
            if lastTransportError then
                error("Studio workflow: request retry deadline exceeded: " .. lastTransportError)
            end

            error("Studio workflow: server busy retry deadline exceeded")
        end

        request.Timeout = math.min(requestTimeout, remaining)
        local requestSucceeded, response = pcall(function()
            return HttpService:RequestAsync(request)
        end)
        checkEpoch(expectedEpoch, requireEdit)

        if not requestSucceeded then
            lastTransportError = transportCode(response)
            pendingTransportError = { code = lastTransportError }
            task.wait(math.min(0.2, math.max(0, deadline - os.clock())))
            continue
        end

        lastTransportError = nil

        if not response.Success then
            local code = if response.StatusCode == 401 then "authentication_failed" else "http_error"
            pendingTransportError = { code = code }
            error("Studio workflow: " .. code)
        end

        local valid, body = pcall(function()
            return HttpService:JSONDecode(response.Body)
        end)
        decoded = body

        if not valid or typeof(decoded) ~= "table" then
            pendingTransportError = { code = "invalid_response" }
            error("Studio workflow: invalid server response")
        end

        if decoded.retry ~= true then
            break
        end

        if decoded.ok ~= true then
            error("Studio workflow: invalid server retry response")
        end

        local retryAfter = tonumber(decoded.retry_after_seconds) or 0.2

        if retryAfter ~= retryAfter then
            retryAfter = 0.2
        end

        task.wait(math.min(math.clamp(retryAfter, 0.1, 1), math.max(0, deadline - os.clock())))
        checkEpoch(expectedEpoch, requireEdit)
    end

    if decoded.epoch ~= nil and decoded.epoch ~= expectedEpoch then
        invalidate()
        error(obsoleteWork, 0)
    end

    if decoded.outbound_paused ~= nil then
        outboundPaused = decoded.outbound_paused == true
    end

    if reporting and pendingTransportError == reporting and decoded.ok == true and decoded.plugin_error_recorded == true then
        pendingTransportError = nil
    end

    if (endpoint == "/operation/result" or endpoint == "/operation/results") and decoded.terminal == true and decoded.ok == true then
        if decoded.snapshot_required == true or decoded.complete == false then
            initialized = false
        end

        return decoded
    end

    if decoded.paused or decoded.pause then
        initialized = false
        serverPaused = true
        pauseUntil = os.clock() + math.clamp(tonumber(decoded.retry_after_seconds or decoded.retry_after) or 1, 1, 15)
        error(pausedWork, 0)
    end

    if payload.snapshot_id and decoded.snapshot_id ~= payload.snapshot_id then
        invalidate()
        error(obsoleteWork, 0)
    end

    if endpoint == "/heartbeat" then
        serverPaused = false
    end

    if decoded.snapshot_required == true or (endpoint == "/snapshot/finish" and decoded.complete ~= true)
        or (decoded.complete == false and (endpoint == "/heartbeat" or endpoint == "/changes")) then
        initialized = false
        error(incompleteSnapshot, 0)
    end

    if decoded.ok == false or (decoded.ok ~= true and
        (payload.snapshot_id or endpoint == "/record/chunk" or endpoint == "/changes" or endpoint == "/heartbeat")) then
        error("Studio workflow: server rejected " .. endpoint)
    end

    return decoded
end

local function executeInstances(REQUEST, checkRequest)
    -- __WORKFLOW_INSTANCES__
end

local INSTANCE_WRITES = { tree = false, find = false, get = false, set = true, create = true, delete = true, clone = true }
local instanceAttempts = {}

local function handleInstance(response, expectedEpoch)
    local request = response.instance_request
    if not accepted.instances or response.ok ~= true or response.complete ~= true or response.epoch ~= expectedEpoch
        or response.restart_required or response.busy or type(request) ~= "table"
        or type(request.id) ~= "string" or #request.id ~= 32 or not request.id:match("^[0-9a-f]+$") or instanceAttempts[request.id]
        or request.session ~= session or request.epoch ~= expectedEpoch or request.place_id ~= placeId
        or game.PlaceId ~= placeId then
        return false
    end

    local now = DateTime.now().UnixTimestampMillis / 1000
    if type(request.expires_at) ~= "number"
        or not (now < request.expires_at and request.expires_at <= now + MAX_INSTANCE_SECONDS + 0.001) then
        return false
    end
    for id, expiresAt in instanceAttempts do
        if expiresAt <= now then
            instanceAttempts[id] = nil
        end
    end
    -- Only the answer may be retried, even if the executor raises or the result never arrives.
    instanceAttempts[request.id] = request.expires_at
    local payload = request.payload
    local deadline = os.clock() + (request.expires_at - now)
    local function checkRequest()
        checkEpoch(expectedEpoch, true)
        if not initialized or serverPaused or game.PlaceId ~= placeId or (payload.writes and outboundPaused)
            or os.clock() >= deadline or DateTime.now().UnixTimestampMillis / 1000 >= request.expires_at then
            error(obsoleteWork, 0)
        end
    end

    local reply
    if type(payload) ~= "table" or payload.place_id ~= placeNumber
        or type(payload.writes) ~= "boolean" or INSTANCE_WRITES[payload.op] ~= payload.writes
        or ((payload.op == "delete" or payload.op == "clone") and payload.confirm ~= true) then
        reply = { ok = false, error = "Invalid instance request or missing confirmation", restored = true }
    elseif payload.op == "clone" and (not accepted.instance_clone or payload.batch ~= nil or payload.path == nil) then
        reply = { ok = false, error = "Cloning requires a negotiated single path", restored = true }
    elseif payload.writes and response.outbound_paused ~= false then
        reply = { ok = false, error = "Outbound delivery is paused", restored = true }
    else
        checkRequest()
        local executed, answer = pcall(executeInstances, payload, checkRequest)
        checkRequest()
        reply = if executed and type(answer) == "table" then answer
            else { ok = false, error = "Instance request interrupted", restored = false }
        if payload.op == "clone" and reply.restored ~= true then
            refreshPaths = true
        end
    end

    post("/instance/result", { id = request.id, reply = reply }, expectedEpoch, true)
    return true
end

local function pollOnce(expectedEpoch)
    local response = HttpService:RequestAsync(httpRequest("/poll", {
        place_id = game.PlaceId,
        session = session,
        protocol_version = 3,
        request_id = HttpService:GenerateGUID(false),
        epoch = expectedEpoch,
        mode = "Edit",
        generation = pollGeneration,
        wait_seconds = POLL_SECONDS,
    }, POLL_SECONDS + 2))

    if not response.Success then
        return nil
    end

    local answer = HttpService:JSONDecode(response.Body)

    if typeof(answer) ~= "table" or answer.ok ~= true or typeof(answer.generation) ~= "number" then
        return nil
    end

    return answer
end

-- The bridge holds each request until there is work. A poll never carries work: it only brings the next
-- heartbeat forward, so losing one costs no more than the one-second heartbeat that takes over.
local function pollForWork()
    local pollFailures = 0

    while running and accepted.poll do
        local expectedEpoch = epoch

        if not initialized or serverPaused or not canEdit() then
            polling = false
            task.wait(0.5)
            continue
        end

        local reached, answer = pcall(pollOnce, expectedEpoch)

        if not running then
            break
        end

        if expectedEpoch ~= epoch or not initialized or not accepted.poll then
            polling = false
            continue
        end

        if not reached then
            polling = false
            pollFailures += 1
            task.wait(math.min(2 ^ pollFailures, 30))
        elseif not answer then
            -- Refused. The next snapshot negotiates again.
            accepted.poll = nil
        elseif answer.stale then
            polling = false
            pollSignals += 1
            lastHeartbeat = 0
            signalWake()
            task.wait(0.5)
        else
            polling = true
            pollFailures = 0
            pollGeneration = answer.generation

            if answer.work then
                pollSignals += 1
                lastHeartbeat = 0
                signalWake()

                -- Zero until a heartbeat comes back with nothing left to do.
                while running and lastHeartbeat == 0 and expectedEpoch == epoch do
                    task.wait(0.1)
                end
            end
        end
    end

    polling = false
end

local function accept(capabilities)
    table.clear(accepted)

    if typeof(capabilities) ~= "table" then
        return
    end

    for _, capability in capabilities do
        accepted[capability] = true
    end
    if not accepted.instances then
        accepted.instance_clone = nil
    end
end

local function supported(instance)
    if not instance:IsA("LuaSourceContainer") then
        return false
    end

    local ancestor = instance
    local parent = instance.Parent

    while parent and parent ~= game do
        ancestor = parent
        parent = ancestor.Parent
    end

    return parent == game and allowedRoots[ancestor.Name] == true
end

-- Release each service's descendant list as soon as its scripts have been selected.
local function observedScripts(yieldWhenBusy)
    local scripts = {}
    for _, root in game:GetChildren() do
        if allowedRoots[root.Name] then
            if root:IsA("LuaSourceContainer") then
                table.insert(scripts, root)
            end
            for index, instance in root:GetDescendants() do
                if instance:IsA("LuaSourceContainer") then
                    table.insert(scripts, instance)
                end
                if yieldWhenBusy and index % 100 == 0 then
                    yieldWhenBusy()
                end
            end
        end
    end

    return scripts
end

local function encodeSegment(name)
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

    if base == "con" or base == "prn" or base == "aux" or base == "nul"
        or base:match("^com[1-9]$") or base:match("^lpt[1-9]$") then
        encoded = string.format("%%%02X", string.byte(encoded, 1)) .. string.sub(encoded, 2)
    end

    return encoded
end

local function filename(instance)
    if instance:IsA("ModuleScript") then
        return ".luau"
    end

    if instance:IsA("LocalScript") then
        return ".local.luau"
    end

    local context = instance.RunContext.Name

    if context == "Legacy" then
        return ".legacy.luau"
    end

    return "." .. string.lower(context) .. ".luau"
end

-- Lookups shared by every script read in one pass, so each parent's children are scanned once instead of
-- once per script below it. A pass whose results are sent must not span a yield: the tree may change meanwhile.
local function newPass()
    return { paths = {}, ambiguous = {}, siblings = {}, links = {} }
end

local function siblingOrdinals(parent, pass)
    local siblings = pass.siblings[parent]

    if siblings then
        return siblings
    end

    siblings = { counts = {}, ordinals = {} }

    for _, sibling in parent:GetChildren() do
        local name = sibling.Name
        local count = (siblings.counts[name] or 0) + 1
        siblings.counts[name] = count
        siblings.ordinals[sibling] = count
    end

    pass.siblings[parent] = siblings
    return siblings
end

local function instancePath(instance, pass)
    if instance == game then
        return "", false
    end

    pass = pass or newPass()
    local cached = pass.paths[instance]

    if cached then
        return cached, pass.ambiguous[instance]
    end

    local name = instance.Name
    local parent = instance.Parent
    local path = encodeSegment(name)
    local ambiguous = false

    if parent then
        local siblings = siblingOrdinals(parent, pass)

        if (siblings.counts[name] or 0) > 1 then
            path ..= "~" .. tostring(siblings.ordinals[instance] or 0)
            ambiguous = true
        end

        if parent ~= game then
            local parentPath, parentAmbiguous = instancePath(parent, pass)
            path = parentPath .. "/" .. path
            ambiguous = ambiguous or parentAmbiguous
        end
    end

    pass.paths[instance] = path
    pass.ambiguous[instance] = ambiguous
    return path, ambiguous
end

local function packageOf(instance, pass)
    local ancestor = instance

    while ancestor and ancestor ~= game do
        local link = pass.links[ancestor]

        if link == nil then
            link = ancestor:FindFirstChildOfClass("PackageLink") or false
            pass.links[ancestor] = link
        end

        if link then
            return ancestor, link
        end

        ancestor = ancestor.Parent
    end

    return nil, nil
end

local function scriptGuid(instance)
    local ok, raw = pcall(function()
        return instance.ScriptGuid
    end)

    if not ok or type(raw) ~= "string" then
        return nil
    end

    raw = raw:match("^%{(.-)%}$") or raw
    if #raw ~= 36 or not raw:match("^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x+$") then
        return nil
    end

    local guid = raw:gsub("-", ""):lower()
    return if guid:find("[^0]") then guid else nil
end

local function paths(instance, pass)
    pass = pass or newPass()
    local base, ambiguous = instancePath(instance, pass)
    local guid = if ambiguous and guidEnabled and not packageOf(instance, pass) then scriptGuid(instance) else nil

    if guid then
        if not pass.guidOwners then
            local owners = {}
            for _, candidate in pass.scripts or observedScripts() do
                local id = scriptGuid(candidate)
                if id then
                    owners[id] = if owners[id] == nil then candidate else false
                end
            end
            pass.guidOwners = owners
        end

        if pass.guidOwners[guid] == instance then
            return base:gsub("~%d+", "") .. "~g" .. guid .. filename(instance), false, guid
        end
    end

    return base .. filename(instance), ambiguous, nil
end

-- JSONEncode rejects invalid UTF-8 and would stall the whole snapshot. Names from old free models
-- sometimes carry raw binary bytes, so metadata text is escaped instead of failing.
local function safeText(text)
    if utf8.len(text) then
        return text
    end

    return (string.gsub(text, "[\128-\255]", function(character)
        return string.format("\\x%02X", string.byte(character))
    end))
end

local skippedSources = {}

-- Everything the bridge stores about a script except its source. The inventory compares a fresh copy with
-- what was last sent, so a field added here is also checked there.
local function describe(instance, pass)
    pass = pass or newPass()
    local path, ambiguous, guid = paths(instance, pass)
    local attributes = {}

    for name, value in instance:GetAttributes() do
        attributes[safeText(name)] = { kind = typeof(value), value = safeText(tostring(value)) }
    end

    local tags = {}

    for _, tag in instance:GetTags() do
        table.insert(tags, safeText(tag))
    end

    local metadata = {
        class = instance.ClassName,
        instance_id = identities[instance],
        script_guid = guid,
        attributes = attributes,
        tags = tags,
        ambiguous = ambiguous,
        non_script_children = {},
    }

    if instance:IsA("BaseScript") then
        metadata.enabled = instance.Enabled
        metadata.run_context = instance.RunContext.Name
    end

    local packageRoot, packageLink = packageOf(instance, pass)

    if packageRoot then
        metadata.package = {
            root = (instancePath(packageRoot, pass)),
            id = string.match(tostring(packageLink.PackageId), "%d+$"),
        }
    end

    for _, child in instance:GetChildren() do
        if not child:IsA("LuaSourceContainer") and not child:IsA("Folder") then
            table.insert(metadata.non_script_children, { name = safeText(child.Name), class = child.ClassName })
        end
    end

    return path, metadata
end

local function capture(instance, pass)
    if not pass.scripts and not supported(instance) then
        if knownPaths[instance] then
            markDeleted(knownPaths[instance])
            knownPaths[instance] = nil
            sent[instance] = nil
        end

        return nil
    end

    local path, metadata = describe(instance, pass)
    local previous = knownPaths[instance]

    if previous and previous ~= path then
        markDeleted(previous)
    end

    knownPaths[instance] = path

    local source = ScriptEditorService:GetEditorSource(instance)

    if not utf8.len(source) then
        -- Escaping would corrupt the script on the way back, so only this script stays out of sync.
        if not skippedSources[instance] then
            skippedSources[instance] = true
            warn("StudioWorkflow: skipping " .. safeText(instance:GetFullName()) .. " because its source is not valid UTF-8")
        end

        return nil
    end

    skippedSources[instance] = nil

    return {
        path = path,
        instance_path = safeText(instance:GetFullName()),
        source = source,
        sync_status = "Bridge",
        metadata = metadata,
    }
end

-- Structural equality of captured metadata (strings, booleans and nested tables), so an unchanged script is
-- recognised without encoding it.
local function sameValue(left, right)
    if type(left) ~= "table" or type(right) ~= "table" then
        return left == right
    end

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

local function matchesSent(instance, pass)
    local previous = sent[instance]

    if not previous or not supported(instance) then
        return false
    end

    local path, metadata = describe(instance, pass)

    return path == previous.path and path == knownPaths[instance]
        and ScriptEditorService:GetEditorSource(instance) == previous.source
        and sameValue(metadata, previous.metadata)
end

local function watch(instance, knownScript)
    if watched[instance] or (not knownScript and not supported(instance)) then
        return
    end

    local identity = identities[instance] or HttpService:GenerateGUID(false)
    identities[instance] = identity
    instancesById[identity] = instance
    markDirty(instance)

    watched[instance] = {
        instance.Changed:Connect(function(property)
            if property == "Source" or property == "Name" or property == "Parent"
                or property == "Enabled" or property == "RunContext" or property == "ScriptGuid" then
                markDirty(instance)
            end
        end),
        instance.AttributeChanged:Connect(function()
            markDirty(instance)
        end),
    }
end

local function sendBatches(endpoint, records, expectedEpoch, snapshotId)
    local batch = {}
    local bytes = 0

    for _, record in records do
        checkEpoch(expectedEpoch, true)
        local serialized = HttpService:JSONEncode(record)
        local length = #serialized

        if length > 16000000 then
            error("StudioWorkflow: script record exceeds the 16 MB bridge limit; split it in Studio")
        end

        if bytes + length > 450000 and #batch > 0 then
            post(endpoint, { snapshot_id = snapshotId }, expectedEpoch, true, batch)
            batch = {}
            bytes = 0
        end

        if length > 700000 then
            local chunks = {}
            local offset = 1

            while offset <= length do
                local ending = math.min(offset + 199999, length)

                while ending < length do
                    local nextByte = string.byte(serialized, ending + 1)

                    if nextByte < 128 or nextByte >= 192 then
                        break
                    end

                    ending -= 1
                end

                table.insert(chunks, string.sub(serialized, offset, ending))
                offset = ending + 1
            end

            local transfer = HttpService:GenerateGUID(false)

            for position, text in chunks do
                post("/record/chunk", {
                    endpoint = endpoint,
                    transfer = transfer,
                    position = position,
                    total = #chunks,
                    text = text,
                    snapshot_id = snapshotId,
                }, expectedEpoch, true)
            end

            continue
        end

        table.insert(batch, serialized)
        bytes += length + 1
    end

    if #batch > 0 then
        post(endpoint, { snapshot_id = snapshotId }, expectedEpoch, true, batch)
    end
end

-- Sends the hash of every source and returns the records whose source the bridge does not have.
local function sendManifest(records, expectedEpoch, snapshotId)
    local recordsByPath = {}
    local missing = {}
    local entries = {}
    local bytes = 0
    local manifestStarted = os.clock()
    local sliceStarted = manifestStarted

    local function send()
        local response = post("/snapshot/manifest", { snapshot_id = snapshotId }, expectedEpoch, true, entries)

        if typeof(response.missing) ~= "table" then
            error("Studio workflow: invalid manifest response")
        end

        for _, path in response.missing do
            local record = recordsByPath[path]

            if not record then
                error("Studio workflow: invalid manifest response")
            end

            table.insert(missing, record)
            recordsByPath[path] = nil
        end

        table.clear(recordsByPath)
        entries = {}
        bytes = 0
        manifestStarted = os.clock()
        sliceStarted = manifestStarted
    end

    for _, record in records do
        local entry = {
            path = record.path,
            instance_path = record.instance_path,
            sync_status = record.sync_status,
            metadata = record.metadata,
            sha256 = sourceHash(record.source),
        }
        local serialized = HttpService:JSONEncode(entry)
        local length = #serialized + 1

        if length > MANIFEST_BYTES then
            -- Names and metadata alone fill a request, so this script goes whole, as without a manifest.
            table.insert(missing, record)
        else
            if bytes + length > MANIFEST_BYTES then
                send()
            end

            recordsByPath[record.path] = record
            table.insert(entries, serialized)
            bytes += length
        end

        local now = os.clock()

        if now - sliceStarted >= INVENTORY_SLICE_SECONDS and now - manifestStarted < INVENTORY_YIELD_LIMIT_SECONDS then
            task.wait()
            checkEpoch(expectedEpoch, true)
            sliceStarted = os.clock()
        end
    end

    if #entries > 0 then
        send()
    end

    return missing
end

local function captureSnapshot()
    local records = {}
    local snapshotSent = {}
    local snapshotDirty = {}
    local pass = newPass()
    pass.scripts = observedScripts()

    for _, instance in pass.scripts do
        watch(instance, true)
        snapshotDirty[instance] = dirty[instance]
        local record = capture(instance, pass)

        if record then
            table.insert(records, record)
            snapshotSent[instance] = { path = record.path, source = record.source, metadata = record.metadata }
        end
    end

    return records, snapshotSent, snapshotDirty, pass.guidOwners ~= nil
end

local function fullSnapshot(expectedEpoch)
    checkEpoch(expectedEpoch, true)
    local snapshotDeleted = table.clone(deleted)
    local snapshotId = HttpService:GenerateGUID(false)
    local records, snapshotSent, snapshotDirty, usedGuids = captureSnapshot()

    local response = post("/snapshot/start", {
        plugin_version = pluginVersion,
        count = #records,
        snapshot_id = snapshotId,
        script_guids = true,
        capabilities = CAPABILITIES,
    }, expectedEpoch, true)

    accept(response.capabilities)

    if guidEnabled and response.script_guids ~= true then
        guidEnabled = false
        if usedGuids then
            error(incompleteSnapshot, 0)
        end
    end
    if accepted.manifest then
        records = sendManifest(records, expectedEpoch, snapshotId)
    end

    sendBatches("/snapshot/batch", records, expectedEpoch, snapshotId)
    post("/snapshot/finish", { snapshot_id = snapshotId }, expectedEpoch, true)

    for instance, version in snapshotDirty do
        if dirty[instance] == version then
            dirty[instance] = nil
        end
    end

    for path, version in snapshotDeleted do
        if deleted[path] == version then
            deleted[path] = nil
        end
    end

    for instance, record in snapshotSent do
        if identities[instance] ~= record.metadata.instance_id then
            snapshotSent[instance] = nil
        end
    end

    sent = snapshotSent
    initialized = true
    lastInventory = os.clock()

    if accepted.poll and (not pollThread or coroutine.status(pollThread) == "dead") then
        pollThread = task.spawn(pollForWork)
    end
end

local function flush(expectedEpoch)
    checkEpoch(expectedEpoch, true)
    local pass = newPass()
    if refreshPaths then
        -- A clone can change the paths of existing siblings without firing Changed on them.
        for instance, path in knownPaths do
            if not dirty[instance] and (not supported(instance) or paths(instance, pass) ~= path) then
                markDirty(instance)
            end
        end
        refreshPaths = false
    end
    local pending = table.clone(dirty)
    local acknowledged = {}
    local records = {}

    for instance in pending do
        local record = capture(instance, pass)

        if record then
            local previous = sent[instance]

            if not previous or previous.path ~= record.path or previous.source ~= record.source
                or not sameValue(record.metadata, previous.metadata) then
                table.insert(records, record)
                acknowledged[instance] = { path = record.path, source = record.source, metadata = record.metadata }
            end
        end
    end

    local removed = {}
    local pendingDeleted = table.clone(deleted)

    if next(pendingDeleted) then
        local livePaths = {}

        for _, path in knownPaths do
            livePaths[path] = true
        end

        for path in pendingDeleted do
            if not livePaths[path] then
                table.insert(removed, path)
            end
        end
    end

    if #removed > 0 then
        post("/changes", { deleted = removed }, expectedEpoch, true)
    end

    sendBatches("/changes", records, expectedEpoch)

    for instance, record in acknowledged do
        if identities[instance] == record.metadata.instance_id then
            sent[instance] = record
        end
    end

    for instance, version in pending do
        if dirty[instance] == version then
            dirty[instance] = nil
        end
    end

    for path, version in pendingDeleted do
        if deleted[path] == version then
            deleted[path] = nil
        end
    end
end

-- The periodic safety net for changes that raise no event: an ancestor renamed, a source replaced without
-- Changed, tags or children edited, or a script moved in from an unobserved service. Only scripts whose fresh
-- read differs from what the bridge acknowledged are marked dirty, and the work is spread across frames. Its
-- single pass may go stale across those yields, which can only defer a change made meanwhile to the next
-- inventory: flush reads every dirty script again with a fresh pass before anything is sent.
local function inventory(expectedEpoch)
    local inventoryStarted = os.clock()
    local sliceStarted = inventoryStarted

    local function yieldWhenBusy()
        local now = os.clock()

        if now - sliceStarted >= INVENTORY_SLICE_SECONDS and now - inventoryStarted < INVENTORY_YIELD_LIMIT_SECONDS then
            task.wait()
            checkEpoch(expectedEpoch, true)
            sliceStarted = os.clock()
        end
    end

    for index, instance in observedScripts(yieldWhenBusy) do
        watch(instance)

        if index % 100 == 0 then
            yieldWhenBusy()
        end
    end

    local scripts = {}

    for instance in watched do
        table.insert(scripts, instance)
    end

    local pass = newPass()

    for _, instance in scripts do
        if watched[instance] and not dirty[instance] and not matchesSent(instance, pass) then
            markDirty(instance)
        end

        yieldWhenBusy()
    end

    lastInventory = os.clock()
end

local function sendPendingResults(expectedEpoch)
    while accepted.operation_batch and next(pendingResults) do
        local results = {}

        for _, result in pendingResults do
            table.insert(results, result)

            if #results == OPERATION_BATCH then
                break
            end
        end

        local success, message = pcall(post, "/operation/results", { results = results }, expectedEpoch, true)

        if not success then
            -- An older bridge may have taken over. One at a time works with both, until the next snapshot.
            accepted.operation_batch = nil
            error(message, 0)
        end

        for _, result in results do
            pendingResults[result.id] = nil
        end
    end

    for operationId, result in pendingResults do
        post("/operation/result", result, expectedEpoch, true)
        pendingResults[operationId] = nil
    end
end

local function targetMatches(instance, operation, expectedEpoch)
    if not instance or not supported(instance) or identities[instance] ~= operation.instance_id
        or instancesById[operation.instance_id] ~= instance then
        return false
    end

    local path, ambiguous, guid = paths(instance)
    if ambiguous or path ~= operation.path or guid ~= operation.script_guid then
        return false
    end

    return not guid or (operation.session == session and operation.epoch == expectedEpoch)
end

local function performOperation(operation, expectedEpoch, attempt)
    checkEpoch(expectedEpoch, true)

    if not initialized then
        error(incompleteSnapshot, 0)
    end

    if typeof(operation.id) ~= "string" or typeof(operation.instance_id) ~= "string" or typeof(operation.path) ~= "string" then
        error("Studio workflow: invalid operation identity")
    end

    if operationResults[operation.id] then
        pendingResults[operation.id] = operationResults[operation.id]
        return
    end

    if outboundPaused then
        error(pausedWork, 0)
    end

    if operation.chunks then
        if typeof(operation.chunks) ~= "number" or operation.chunks % 1 ~= 0 or operation.chunks < 1 or operation.chunks > 1000 then
            error("Studio workflow: invalid operation chunk count")
        end

        local chunks = {}

        for position = 1, operation.chunks do
            local chunk = post("/operation/chunk", { id = operation.id, position = position }, expectedEpoch, true)

            if chunk.id ~= operation.id or chunk.position ~= position or chunk.total ~= operation.chunks or typeof(chunk.text) ~= "string" then
                error("Studio workflow: inconsistent operation chunk")
            end

            table.insert(chunks, chunk.text)
        end

        local content = HttpService:JSONDecode(table.concat(chunks))

        if typeof(content) ~= "table" or typeof(content.baseline) ~= "string" or typeof(content.source) ~= "string" then
            error("Studio workflow: invalid operation content")
        end

        operation.baseline = content.baseline
        operation.source = content.source
    end

    if typeof(operation.baseline) ~= "string" or typeof(operation.source) ~= "string" then
        error("Studio workflow: invalid operation source")
    end

    checkEpoch(expectedEpoch, true)
    local instance = instancesById[operation.instance_id]
    local outcome = "rejected"
    local reason = "Script identity or path changed"

    if targetMatches(instance, operation, expectedEpoch) then
        reason = "Studio source changed after the local edit began"

        ScriptEditorService:UpdateSourceAsync(instance, function(current)
            if not running or expectedEpoch ~= epoch or not canEdit() or outboundPaused
                or current ~= operation.baseline or not targetMatches(instance, operation, expectedEpoch) then
                return nil
            end

            attempt.writeAttempted = true
            return operation.source
        end)

        checkEpoch(expectedEpoch, true)

        if targetMatches(instance, operation, expectedEpoch) and ScriptEditorService:GetEditorSource(instance) == operation.source then
            outcome = "applied"
            reason = "Source verified in the Studio editor"
        end

        markDirty(instance)
    end

    local result = { id = operation.id, outcome = outcome, details = { message = reason } }
    operationResults[operation.id] = result
    pendingResults[operation.id] = result
end

local function refuseOperation(operation, code, message)
    local result = {
        id = operation.id,
        outcome = "rejected",
        details = { message = message, code = code, write_attempted = false },
    }
    operationResults[operation.id] = result
    pendingResults[operation.id] = result
end

local function interruptionCode(expectedEpoch, message)
    if not canEdit() then
        return "play_mode"
    elseif expectedEpoch ~= epoch then
        return "session_changed"
    elseif message == incompleteSnapshot then
        return "snapshot_incomplete"
    end

    return "transfer_interrupted"
end

local function applyOperation(operation, expectedEpoch)
    if typeof(operation) ~= "table" or typeof(operation.id) ~= "string" then
        error("Studio workflow: invalid operation")
    end

    local attempt = attemptedOperations[operation.id]

    if attempt and attempt.writeAttempted and not operationResults[operation.id] then
        error("Studio workflow: previous source update has an uncertain outcome")
    end

    attempt = { writeAttempted = false }
    attemptedOperations[operation.id] = attempt
    local success, message = pcall(performOperation, operation, expectedEpoch, attempt)

    if success then
        attemptedOperations[operation.id] = nil
        return
    end

    if running and not attempt.writeAttempted and not operationResults[operation.id] then
        refuseOperation(operation, interruptionCode(expectedEpoch, message), "Operation interrupted before a source write")
    end

    if operationResults[operation.id] then
        attemptedOperations[operation.id] = nil
    end

    error(message, 0)
end

local function dependencyFailed(operation)
    for _, operationId in operation.after or {} do
        local earlier = operationResults[operationId]

        if not earlier or earlier.outcome ~= "applied" then
            return true
        end
    end

    return false
end

-- Applies what one heartbeat brought, in order, and reports it together.
local function applyOperations(operations, expectedEpoch)
    for position, operation in operations do
        if typeof(operation) == "table" and typeof(operation.id) == "string"
            and not operationResults[operation.id] and dependencyFailed(operation) then
            refuseOperation(operation, "dependency_failed", "A required module was not applied")
            continue
        end

        local success, message = pcall(applyOperation, operation, expectedEpoch)

        if not success then
            -- The bridge counts every operation it handed out as possibly written until it hears otherwise.
            for later = position + 1, #operations do
                local waiting = operations[later]

                if running and typeof(waiting) == "table" and typeof(waiting.id) == "string"
                    and not operationResults[waiting.id] and not attemptedOperations[waiting.id] then
                    refuseOperation(waiting, interruptionCode(expectedEpoch, message), "Operation interrupted before a source write")
                end
            end

            error(message, 0)
        end
    end

    -- The new sources go first, so each result finds its write already observed.
    flush(expectedEpoch)
    sendPendingResults(expectedEpoch)
end

local function exportPackage(request, expectedEpoch)
    if typeof(request) ~= "table" or typeof(request.id) ~= "string" or typeof(request.package_id) ~= "string" then
        error("Studio workflow: invalid package export")
    end

    checkEpoch(expectedEpoch, true)
    local roots = {}
    local source = if request.source == "published" then "published" else "place"
    local loadedModel = nil

    local function fail(message)
        post("/package/chunk", { id = request.id, source = source, error = message }, expectedEpoch, true)
    end

    if source == "published" then
        local loaded, model = pcall(function()
            return game:GetService("InsertService"):LoadAsset(tonumber(request.package_id))
        end)

        if not loaded or not model or #model:GetChildren() ~= 1 then
            fail("Could not load the published package: " .. tostring(model))
            return
        end

        loadedModel = model
        table.insert(roots, model:GetChildren()[1])
    end

    for _, descendant in (if source == "place" then game:GetDescendants() else {}) do
        if descendant:IsA("PackageLink") and descendant.Parent
            and string.match(tostring(descendant.PackageId), "%d+$") == request.package_id then
            table.insert(roots, descendant.Parent)
        end
    end

    if #roots ~= 1 then
        fail("Expected one copy of package " .. request.package_id .. " in this place, found " .. tostring(#roots))
        return
    end

    local baseVersion = nil

    if source == "place" then
        local link = roots[1]:FindFirstChildOfClass("PackageLink")
        local versionRead, version = pcall(function()
            return link and link.VersionNumber
        end)

        if not versionRead or typeof(version) ~= "number" then
            fail("Could not read the package version in Studio")
            return
        end

        baseVersion = version
    end

    local copy = roots[1]:Clone()

    if loadedModel then
        loadedModel:Destroy()
    end

    if not copy then
        fail("Package root is not Archivable")
        return
    end

    local links = 0

    for _, descendant in copy:GetDescendants() do
        if descendant:IsA("PackageLink") then
            links += 1
            descendant:Destroy()
        end
    end

    if links ~= (if source == "place" then 1 else 0) then
        copy:Destroy()
        fail("Nested packages are not supported; publish them from Studio")
        return
    end

    local serialized, encoded
    local serializeSucceeded, serializeError = pcall(function()
        serialized = game:GetService("SerializationService"):SerializeInstancesAsync({ copy })
        encoded = buffer.tostring(game:GetService("EncodingService"):Base64Encode(serialized))
    end)
    copy:Destroy()
    checkEpoch(expectedEpoch, true)

    if not serializeSucceeded then
        fail("Package serialization failed: " .. tostring(serializeError))
        return
    end

    local chunkSize = 500000
    local total = math.max(1, math.ceil(#encoded / chunkSize))

    for position = 1, total do
        post("/package/chunk", {
            id = request.id,
            position = position,
            total = total,
            base_version = baseVersion,
            source = source,
            text = string.sub(encoded, (position - 1) * chunkSize + 1, position * chunkSize),
        }, expectedEpoch, true)
    end
end

table.insert(connections, game.DescendantAdded:Connect(function(instance)
    watch(instance)
end))

table.insert(connections, game.DescendantRemoving:Connect(function(instance)
    if not watched[instance] then
        return
    end

    if knownPaths[instance] then
        markDeleted(knownPaths[instance])
        knownPaths[instance] = nil
    end

    for _, connection in watched[instance] do
        connection:Disconnect()
    end

    instancesById[identities[instance]] = nil
    identities[instance] = nil
    watched[instance] = nil
    sent[instance] = nil
    dirty[instance] = nil
    skippedSources[instance] = nil
end))

table.insert(connections, ScriptEditorService.TextDocumentDidChange:Connect(function(document)
    local instance = document:GetScript()

    if instance and watched[instance] then
        markDirty(instance)
    end
end))

table.insert(connections, StudioTestService:GetPropertyChangedSignal("EditModeActive"):Connect(function()
    lastEditing = canEdit()
    serverPaused = false
    pauseUntil = 0
    invalidate()
end))

local controllerKey = configuration.controller_key or "StudioWorkflow"
local controller

local function stop()
    if not running then
        return
    end

    running = false
    if _G[controllerKey] == controller then
        _G[controllerKey] = nil
    end
    invalidate()
    stopConsole()

    if pollThread then
        -- The engine may refuse to cancel a thread inside a request; it then ends with that request.
        pcall(task.cancel, pollThread)
        pollThread = nil
        polling = false
    end

    for _, connection in connections do
        connection:Disconnect()
    end

    table.clear(connections)

    for _, instanceConnections in watched do
        for _, connection in instanceConnections do
            connection:Disconnect()
        end
    end

    table.clear(watched)
end

table.insert(connections, game:GetPropertyChangedSignal("PlaceId"):Connect(stop))

if plugin then
    table.insert(connections, plugin.Unloading:Connect(function()
        if not running then
            return
        end

        local finalEpoch = epoch
        stop()
        task.spawn(function()
            pcall(function()
                HttpService:RequestAsync(httpRequest("/disconnect", {
                    place_id = placeId,
                    session = session,
                    protocol_version = 3,
                    request_id = HttpService:GenerateGUID(false),
                    epoch = finalEpoch,
                    unloaded = true,
                    mode = if canEdit() then "Edit" else "Play",
                }, 1))
            end)
        end)
    end))
end

controller = {
    version = pluginVersion,
    session = session,
    place = placeName,
    stop = stop,
    transportStatus = function()
        return {
            transport = "http",
            heartbeatInterval = if polling then 2 else 1,
            polling = polling,
            retryFailures = failures,
            pendingTransportError = if pendingTransportError then pendingTransportError.code else nil,
        }
    end,
}

if _G[controllerKey] then
    _G[controllerKey].stop()
end

_G[controllerKey] = controller

task.spawn(function()
    while running do
        refreshMode()
        local expectedEpoch = epoch
        wakePending = false

        local success, message = pcall(function()
            if not canEdit() then
                post("/heartbeat", {}, expectedEpoch, false)
                return
            end

            if serverPaused then
                if os.clock() < pauseUntil then
                    return
                end

                post("/heartbeat", {}, expectedEpoch, true)
                return
            end

            sendPendingResults(expectedEpoch)

            if not initialized then
                fullSnapshot(expectedEpoch)
            end

            if os.clock() - lastInventory > 15 then
                inventory(expectedEpoch)
            end

            if refreshPaths or next(dirty) or next(deleted) then
                flush(expectedEpoch)
            end

            if os.clock() - lastHeartbeat >= (if polling then POLLED_HEARTBEAT_SECONDS else 1) then
                local signals = pollSignals
                local response = post("/heartbeat", {
                    operation_chunks = true,
                    package_exports = true,
                    instances = accepted.instances,
                    instance_clone = accepted.instance_clone,
                    operation_limit = if accepted.operation_batch then OPERATION_BATCH else nil,
                }, expectedEpoch, true)
                local syncWarning = table.concat(response.sync_issues or {}, "\n")

                if syncWarning ~= lastSyncWarning then
                    if syncWarning ~= "" then
                        warn("StudioWorkflow needs attention:\n" .. syncWarning)
                    end

                    lastSyncWarning = syncWarning
                end

                local handled = 0

                if not outboundPaused and response.operations and #response.operations > 0 then
                    applyOperations(response.operations, expectedEpoch)
                    handled += #response.operations
                end

                if response.instance_request and handleInstance(response, expectedEpoch) then
                    handled += 1
                end

                for _, request in response.package_exports or {} do
                    exportPackage(request, expectedEpoch)
                    handled += 1
                end

                if handled > 0 or pollSignals ~= signals then
                    -- While a queue drains, ask for the rest at once instead of a full interval later. A poll
                    -- answered during this heartbeat may announce work the heartbeat did not bring.
                    lastHeartbeat = 0
                    signalWake()
                else
                    lastHeartbeat = os.clock()
                end
            end
        end)

        local failed = not success and message ~= obsoleteWork and message ~= pausedWork and message ~= incompleteSnapshot

        if failed and running and expectedEpoch == epoch then
            invalidate()
            failures += 1

            if failures == 1 or failures % 12 == 0 then
                warn(tostring(message))
            end
        elseif success then
            failures = 0
        end

        if not running then
            break
        end

        if wakePending and not failed then
            continue
        end

        wakePending = false
        wakeWaiting = true

        local timeout

        timeout = task.delay(if failed then math.min(2 ^ math.min(failures, 3), 8) else 1, function()
            timeout = nil

            if wakeWaiting then
                wakeSignal:Fire()
            end
        end)

        wakeSignal.Event:Wait()
        wakeWaiting = false
        if timeout then
            task.cancel(timeout)
        end
    end

    wakeSignal:Destroy()
end)

return controller
