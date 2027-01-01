local fs = require("@lune/fs")
local process = require("@lune/process")
local luau = require("@lune/luau")
local serde = require("@lune/serde")

local path = process.args[1] or "studioworkflow/observer.luau"
local observer = fs.readFile(path)
local first, last = observer:find("-- __WORKFLOW_INSTANCES__", 1, true)
if first then
    local executor = fs.readFile((path:gsub("observer%.luau$", "studio_instances.luau")))
    observer = observer:sub(1, first - 1) .. executor .. observer:sub(last + 1)
end
luau.compile(observer)

local loadObserver = luau.load([[
local fixture = ...
local game = fixture.game
local task = fixture.task
local Instance = fixture.Instance
local plugin = fixture.plugin
local script = fixture.pluginScript
local _G = fixture.globals
local os = { clock = function() return fixture.now end }
local DateTime = { now = function() return { UnixTimestampMillis = fixture.now * 1000 } end }
local warn = function(message) table.insert(fixture.warnings, message) end
local Enum = { HashAlgorithm = { Sha256 = "sha256" }, FinishRecordingOperation = { Commit = "commit", Cancel = "cancel" } }
local __WORKFLOW_CONFIGURATION__ = fixture.configuration
]] .. observer)

local function resumeThread(thread, ...)
    local success, message = coroutine.resume(thread, ...)
    assert(success, message)
end

local function newFixture()
    local fixture = {
        now = 100,
        sequence = 0,
        scheduled = {},
        cancelled = {},
        globals = {},
        requests = {},
        requestResponses = {},
        warnings = {},
        operations = {},
        instanceRequests = {},
        replies = {},
        recordings = {},
        clones = 0,
        operationChunks = {},
        history = {},
        results = {},
        mirror = {},
        staging = {},
        complete = false,
        outboundPaused = false,
        runEdit = true,
        writes = 0,
        generation = 1,
        updateCalls = 0,
        connected = 0,
        destroyedEvents = 0,
        childScans = 0,
        sourceReads = 0,
        metadataEncodes = 0,
        recordEncodes = 0,
        frameYields = 0,
        readCost = 0,
        configuration = { endpoint = "http://localhost:12001", key = "fixture-only", places = { ["1"] = "main" } },
    }

    local function schedule(thread, delay, arguments)
        fixture.sequence += 1
        table.insert(fixture.scheduled, { thread = thread, time = fixture.now + (delay or 0), sequence = fixture.sequence, arguments = arguments or {} })
    end

    fixture.task = {
        spawn = function(callback)
            local thread = coroutine.create(callback)
            resumeThread(thread)
            return thread
        end,
        delay = function(delay, callback)
            local thread = coroutine.create(callback)
            schedule(thread, delay)
            return thread
        end,
        cancel = function(thread)
            fixture.cancelled[thread] = true
        end,
        wait = function(delay)
            if delay == nil then
                fixture.frameYields += 1

                if fixture.onFrameYield then
                    fixture.onFrameYield()
                end
            end

            schedule(coroutine.running(), delay)
            return coroutine.yield()
        end,
    }

    function fixture:advance(duration)
        local target = self.now + duration
        local iterations = 0

        while true do
            local nextIndex = nil
            local nextItem = nil

            for index, item in self.scheduled do
                if not self.cancelled[item.thread] and item.time <= target
                    and (not nextItem or item.time < nextItem.time or (item.time == nextItem.time and item.sequence < nextItem.sequence)) then
                    nextIndex = index
                    nextItem = item
                end
            end

            if not nextItem then
                break
            end

            iterations += 1
            assert(iterations < 10000, "Observer scheduler did not settle")
            table.remove(self.scheduled, nextIndex)
            self.now = math.max(self.now, nextItem.time)
            resumeThread(nextItem.thread, table.unpack(nextItem.arguments))
        end

        self.now = math.max(self.now, target)
    end

    local function signal()
        local event = { callbacks = {}, waiters = {}, destroyed = false }

        function event:Connect(callback)
            local connection = { Connected = true, callback = callback }
            fixture.connected += 1

            function connection:Disconnect()
                if self.Connected then
                    self.Connected = false
                    fixture.connected -= 1
                end
            end

            table.insert(self.callbacks, connection)
            return connection
        end

        function event:Fire(...)
            assert(not self.destroyed, "Destroyed event was fired")

            for _, connection in table.clone(self.callbacks) do
                if connection.Connected then
                    connection.callback(...)
                end
            end

            local waiters = self.waiters
            self.waiters = {}

            for _, thread in waiters do
                schedule(thread, 0, { ... })
            end
        end

        function event:Wait()
            table.insert(self.waiters, coroutine.running())
            return coroutine.yield()
        end

        return event
    end

    fixture.Instance = {
        new = function(className)
            assert(className == "BindableEvent", "Observer created a real instance")
            local event = signal()

            return {
                Event = event,
                Fire = function(_, ...) event:Fire(...) end,
                Destroy = function()
                    assert(not event.destroyed, "Event destroyed twice")
                    event.destroyed = true
                    fixture.destroyedEvents += 1
                end,
            }
        end,
    }

    local function node(className, name, parent, source)
        local instance = {
            ClassName = className,
            Name = name,
            Archivable = true,
            Parent = parent,
            Source = source or "",
            children = {},
            attributes = {},
            tags = {},
            Changed = signal(),
            AttributeChanged = signal(),
        }

        function instance:IsA(expected)
            return self.ClassName == expected or (expected == "LuaSourceContainer" and self.ClassName == "ModuleScript")
        end

        function instance:IsDescendantOf(ancestor)
            local parent = self.Parent
            while parent do
                if parent == ancestor then
                    return true
                end
                parent = parent.Parent
            end
            return false
        end

        function instance:Clone()
            fixture.clones += 1
            local copy = node(self.ClassName, self.Name, nil, self.Source)
            copy.ScriptGuid = fixture.cloneGuid
            return setmetatable(copy, {
                __newindex = function(child, key, value)
                    rawset(child, key, value)
                    if key == "Parent" and value then
                        table.insert(value.children, child)
                        fixture.game.DescendantAdded:Fire(child)
                    end
                end,
            })
        end

        function instance:Destroy()
            if self.Parent then
                fixture:remove(self)
            end
        end

        function instance:GetChildren()
            fixture.childScans += 1
            return table.clone(self.children)
        end

        function instance:GetDescendants()
            local descendants = {}

            local function collect(parent)
                for _, child in parent.children do
                    table.insert(descendants, child)
                    collect(child)
                end
            end

            collect(self)
            return descendants
        end

        function instance:FindFirstChildOfClass(className)
            for _, child in self.children do
                if child.ClassName == className then
                    return child
                end
            end

            return nil
        end

        function instance:GetAttributes()
            return table.clone(self.attributes)
        end

        function instance:GetAttribute(key)
            return self.attributes[key]
        end

        function instance:SetAttribute(name, value)
            self.attributes[name] = value
            self.AttributeChanged:Fire(name)
        end

        function instance:GetTags()
            return table.clone(self.tags)
        end

        function instance:GetFullName()
            local names = { self.Name }
            local ancestor = self.Parent

            while ancestor and ancestor ~= fixture.game do
                table.insert(names, 1, ancestor.Name)
                ancestor = ancestor.Parent
            end

            return table.concat(names, ".")
        end

        if parent then
            table.insert(parent.children, instance)
        end

        return instance
    end

    fixture.game = node("DataModel", "game")
    fixture.game.PlaceId = 1
    fixture.placeChanged = signal()
    function fixture.game:GetPropertyChangedSignal(property)
        assert(property == "PlaceId")
        return fixture.placeChanged
    end
    fixture.game.DescendantAdded = signal()
    fixture.game.DescendantRemoving = signal()
    fixture.root = node("ReplicatedStorage", "ReplicatedStorage", fixture.game)
    fixture.script = node("ModuleScript", "Example", fixture.root, "return 'base'")
    fixture.modeChanged = signal()
    fixture.studio = { EditModeActive = true }
    fixture.plugin = { Unloading = signal() }

    function fixture.studio:GetPropertyChangedSignal(property)
        assert(property == "EditModeActive")
        return fixture.modeChanged
    end

    function fixture:setMode(editing)
        self.studio.EditModeActive = editing
        self.modeChanged:Fire()
    end

    function fixture:setSource(instance, source)
        instance.Source = source
        instance.Changed:Fire("Source")
    end

    function fixture:add(name, source)
        local instance = node("ModuleScript", name, self.root, source)
        self.game.DescendantAdded:Fire(instance)
        return instance
    end

    function fixture:folder(name, parent)
        return node("Folder", name, parent)
    end

    function fixture:child(className, name, parent)
        return node(className, name, parent)
    end

    function fixture:move(instance, parent)
        table.remove(instance.Parent.children, assert(table.find(instance.Parent.children, instance)))
        instance.Parent = parent
        table.insert(parent.children, instance)
        instance.Changed:Fire("Parent")
    end

    function fixture:remove(instance)
        self.game.DescendantRemoving:Fire(instance)
        local index = table.find(instance.Parent.children, instance)
        table.remove(instance.Parent.children, index)
        instance.Parent = nil
        instance.Changed:Fire("Parent")
    end

    function fixture:reattach(instance)
        instance.Parent = self.root
        table.insert(self.root.children, instance)
        self.game.DescendantAdded:Fire(instance)
    end

    local editor = { TextDocumentDidChange = signal() }

    function editor:GetEditorSource(instance)
        local source = instance.Source
        -- Simulated engine time, so a long inventory reaches its per-frame budget.
        fixture.now += fixture.readCost
        fixture.sourceReads += 1

        if fixture.removeOnCapture == instance then
            fixture.removeOnCapture = nil
            fixture:remove(instance)
        end

        return source
    end

    function editor:UpdateSourceAsync(instance, callback)
        fixture.updateCalls += 1

        if fixture.beforeWrite then
            fixture.beforeWrite(instance)
        end

        local replacement = callback(instance.Source)

        if replacement then
            fixture.writes += 1
            fixture:setSource(instance, replacement)
        end

        if fixture.afterWrite then
            fixture.afterWrite(instance)
        end
    end

    local http = {}
    local identities = 0

    function http:GenerateGUID()
        identities += 1
        return "fixture-id-" .. tostring(identities)
    end

    local function assertUtf8(value)
        if type(value) == "string" then
            -- Roblox's JSONEncode refuses invalid UTF-8; the mock must too.
            assert(utf8.len(value), "Can't convert to JSON")
        elseif type(value) == "table" then
            for key, item in value do
                assertUtf8(key)
                assertUtf8(item)
            end
        end
    end

    function http:JSONEncode(value)
        assertUtf8(value)

        if fixture.failReply and type(value) == "table" and value.reply and value.reply.ok then
            error("Invalid instance data")
        end

        if type(value) == "table" and value.class ~= nil then
            fixture.metadataEncodes += 1
        end
        if type(value) == "table" then
            if value.metadata then
                fixture.recordEncodes += 1
            elseif value.entries or value.scripts then
                fixture.recordEncodes += #(value.entries or value.scripts)
            end
        end

        return serde.encode("json", value)
    end

    function http:JSONDecode(value)
        return serde.decode("json", value)
    end

    local function serverResponse(endpoint, payload)
        local response = { ok = true, epoch = payload.epoch }

        if payload.snapshot_id then
            response.snapshot_id = payload.snapshot_id
        end

        if endpoint == "/snapshot/start" then
            fixture.complete = false
            fixture.staging = {}
            response.script_guids = fixture.scriptGuids
            if fixture.capabilities then
                for _, name in fixture.capabilities do
                    assert(table.find(payload.capabilities, name))
                end
                response.capabilities = fixture.capabilities
            end
        elseif endpoint == "/snapshot/manifest" then
            response.missing = {}

            for _, entry in payload.entries do
                assert(entry.source == nil and #entry.sha256 == 64)
                local source = fixture.history[entry.sha256]

                if source then
                    local record = table.clone(entry)
                    record.source = source
                    fixture.staging[entry.path] = record
                else
                    table.insert(response.missing, entry.path)
                end
            end
        elseif endpoint == "/snapshot/batch" then
            for _, record in payload.scripts do
                fixture.staging[record.path] = record
                fixture.history[serde.hash("sha256", record.source)] = record.source
            end
        elseif endpoint == "/snapshot/finish" then
            fixture.mirror = fixture.staging
            fixture.complete = true
            response.complete = true
        elseif endpoint == "/changes" then
            for _, record in payload.scripts or {} do
                fixture.mirror[record.path] = record
            end

            for _, path in payload.deleted or {} do
                fixture.mirror[path] = nil
            end
        elseif endpoint == "/heartbeat" then
            response.complete = fixture.complete
            response.outbound_paused = fixture.outboundPaused
            response.operations = {}
            response.instance_request = table.remove(fixture.instanceRequests, 1)

            if fixture.complete and payload.mode == "Edit" and not fixture.outboundPaused then
                if fixture.singleDelivery then
                    -- Like the bridge: one queued job per heartbeat.
                    response.operations = { table.remove(fixture.operations, 1) }
                else
                    response.operations = fixture.operations
                    fixture.operations = {}
                end
            end
        elseif endpoint == "/instance/result" then
            fixture.replies[payload.id] = payload.reply
        elseif endpoint == "/operation/chunk" then
            response = table.clone(assert(fixture.operationChunks[payload.id])[payload.position])
        elseif endpoint == "/operation/result" then
            fixture.results[payload.id] = payload
        elseif endpoint == "/operation/results" then
            assert(#payload.results >= 1 and #payload.results <= 16)

            for _, result in payload.results do
                fixture.results[result.id] = result
            end

            response.terminal = true
            response.snapshot_required = false
        else
            error("Unexpected request: " .. endpoint)
        end

        return response
    end

    function http:RequestAsync(request)
        assert(request.Headers["X-Studio-Workflow-Key"] == fixture.configuration.key)
        assert(request.Url:sub(1, #fixture.configuration.endpoint) == fixture.configuration.endpoint)
        local endpoint = string.sub(request.Url, #fixture.configuration.endpoint + 1)
        local maxTimeout = if endpoint == "/snapshot/finish" then 55 else 8
        assert(request.Timeout >= 1 and request.Timeout <= maxTimeout and request.Timeout % 1 == 0, "Invalid native timeout")
        local payload = self:JSONDecode(request.Body)
        assert(payload.protocol_version == 3, "Missing observer protocol handshake")
        assert(typeof(payload.request_id) == "string" and payload.request_id ~= "", "Missing request identity")
        assert(typeof(payload.epoch) == "number" and payload.epoch >= 0 and payload.epoch % 1 == 0, "Invalid epoch")
        table.insert(fixture.requests, { endpoint = endpoint, payload = payload, time = fixture.now, body = request.Body, timeout = request.Timeout })

        if fixture.beforeRequest then
            fixture.beforeRequest(endpoint, payload)
        end

        if endpoint == "/poll" then
            assert(not fixture.poll, "Overlapping polls")
            local answer

            if payload.generation ~= fixture.generation then
                answer = { ok = true, work = true, generation = fixture.generation, epoch = payload.epoch }
            else
                local held = { thread = coroutine.running() }
                fixture.poll = held
                held.timer = fixture.task.delay(payload.wait_seconds, function()
                    fixture:answerPoll({ ok = true, work = false, generation = fixture.generation, epoch = payload.epoch })
                end)
                answer = coroutine.yield()
            end

            if answer == "dropped" then
                error("Simulated connection reset")
            end

            return { Success = answer ~= "refused", StatusCode = if answer == "refused" then 400 else 200,
                Body = self:JSONEncode(if answer == "refused" then {} else answer) }
        end

        if fixture.busyResponse then
            local busy = fixture.busyResponse(endpoint, payload)

            if busy then
                return { Success = true, StatusCode = 200, Body = self:JSONEncode(busy) }
            end
        end

        local cached = fixture.requestResponses[payload.request_id]

        if cached then
            assert(cached.body == request.Body, "Request identity changed content")
        end

        if fixture.refusedRoute == endpoint then
            return { Success = false, StatusCode = 400, Body = "{}" }
        end

        local response = if cached then nil else serverResponse(endpoint, payload)

        if response and fixture.responseHook then
            response = fixture.responseHook(endpoint, payload, response) or response
        end

        local result = if cached then cached.result else { Success = true, StatusCode = 200, Body = self:JSONEncode(response) }

        if not cached then
            fixture.requestResponses[payload.request_id] = { body = request.Body, result = result }
        end

        if fixture.holdRoute ~= endpoint then
            return result
        end

        fixture.holdRoute = nil
        assert(not fixture.held, "Overlapping HTTP requests")
        local held = { thread = coroutine.running(), response = result }
        fixture.held = held
        held.timeout = fixture.task.delay(request.Timeout, function()
            if fixture.held == held then
                fixture.held = nil
                resumeThread(held.thread, false)
            end
        end)

        local released = coroutine.yield()

        if not released then
            error("Simulated native HTTP timeout")
        end

        return held.response
    end

    local services = {
        HttpService = http,
        ChangeHistoryService = {
            TryBeginRecording = function(_, label)
                if fixture.beforeRecording then
                    fixture.beforeRecording()
                end
                return label
            end,
            FinishRecording = function(_, label, operation)
                table.insert(fixture.recordings, { label = label, operation = operation })
                if fixture.failFinish then
                    error("Could not finish the recording")
                end
            end,
        },
        EncodingService = {
            ComputeStringHash = function(_, input, algorithm)
                assert(algorithm == "sha256")

                -- Roblox returns the 32 bytes, not their hex form.
                return (string.gsub(serde.hash("sha256", input), "%x%x", function(pair)
                    return string.char(tonumber(pair, 16))
                end))
            end,
        },
        RunService = { IsEdit = function() return fixture.runEdit end },
        StudioTestService = fixture.studio,
        ScriptEditorService = editor,
        LogService = {
            MessageOut = {
                Connect = function()
                    return { Disconnect = function() end }
                end,
            },
        },
    }

    function fixture.game:GetService(name)
        return assert(services[name], "Unexpected service")
    end

    function fixture:start()
        self.controller = loadObserver(self)
        return self.controller
    end

    function fixture:answerPoll(answer)
        local held = assert(self.poll, "No open poll")
        self.poll = nil
        self.task.cancel(held.timer)
        schedule(held.thread, 0, { answer })
    end

    function fixture:announceWork()
        self.generation += 1
        self:answerPoll({ ok = true, work = true, generation = self.generation, epoch = 0 })
        self:advance(0)
    end

    function fixture:release()
        local held = assert(self.held, "No suspended HTTP request")
        self.held = nil
        self.task.cancel(held.timeout)
        schedule(held.thread, 0, { true })
        self:advance(0)
    end

    function fixture:operation(source, chunked, name)
        local record = assert(self.mirror["ReplicatedStorage/" .. (name or "Example") .. ".luau"])
        local operation = {
            id = "operation-" .. tostring(#self.requests + #self.operations + 1),
            instance_id = record.metadata.instance_id,
            path = record.path,
            baseline = if name then record.source else self.script.Source,
            source = source,
        }

        if chunked then
            local serialized = serde.encode("json", { baseline = operation.baseline, source = source })
            local middle = math.floor(#serialized / 2)
            operation.baseline = nil
            operation.source = nil
            operation.chunks = 2
            self.operationChunks[operation.id] = {
                { id = operation.id, position = 1, total = 2, text = string.sub(serialized, 1, middle) },
                { id = operation.id, position = 2, total = 2, text = string.sub(serialized, middle + 1) },
            }
        end

        table.insert(self.operations, operation)
        return operation
    end

    function fixture:instance(payload)
        local request = {
            id = string.format("%032x", #self.requests + #self.instanceRequests),
            session = self.controller.session,
            epoch = self.requests[#self.requests].payload.epoch,
            place_id = self.game.PlaceId,
            expires_at = self.now + 10,
            payload = payload,
        }
        table.insert(self.instanceRequests, request)
        return request
    end

    function fixture:count(endpoint)
        local total = 0

        for _, request in self.requests do
            if request.endpoint == endpoint then
                total += 1
            end
        end

        return total
    end

    function fixture:close()
        self.controller.stop()
        self:advance(0)

        if self.held then
            self:release()
        end

        self:advance(20)
        assert(self.connected == 0, "Observer leaked event connections")
        assert(self.destroyedEvents == 1, "Observer did not release its wake event")
    end

    return fixture
end

local passed = 0

local function test(name, callback)
    local fixture = newFixture()
    callback(fixture)
    fixture:close()
    passed += 1
    print("PASS " .. name)
end

test("normal inventory and exact-base application", function(fixture)
    fixture:start()
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'base'")
    local operation = fixture:operation("return 'local'")
    fixture:advance(1)
    assert(fixture.writes == 1 and fixture.results[operation.id].outcome == "applied")
    assert(fixture.mirror[operation.path].source == "return 'local'")
end)

test("snapshot records and manifest rows are encoded only once per transfer", function(fixture)
    fixture.capabilities = { "manifest" }
    local source = 'return "\\n,}] %"\r\n-- café'
    for index = 1, 20 do
        fixture:add("Script" .. index, source)
    end
    fixture:start()
    assert(fixture.recordEncodes == 42 and fixture.sourceReads == 21)
    assert(fixture.mirror["ReplicatedStorage/Script20.luau"].source == source)
    fixture:setMode(false)
    fixture:advance(1)
    fixture:setMode(true)
    fixture:advance(1)
    assert(fixture.recordEncodes == 63 and fixture:count("/snapshot/batch") == 1)
end)

test("an incomplete finish acknowledgement cannot enable writes", function(fixture)
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/snapshot/finish" then
            response.complete = nil
            fixture.responseHook = nil
        end
    end
    fixture:start()
    assert(fixture:count("/heartbeat") == 0)
    fixture:advance(2)
    assert(fixture:count("/snapshot/start") == 2)
end)

test("dirty edit during a suspended changes request survives its ACK", function(fixture)
    fixture:start()
    fixture:setSource(fixture.script, "return 'first'")
    fixture.holdRoute = "/changes"
    fixture:advance(1)
    assert(fixture.held)
    fixture:setSource(fixture.script, "return 'latest'")
    fixture:release()
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'latest'")
    assert(fixture:count("/snapshot/start") == 1)
end)

test("deletion during a suspended changes request survives its ACK", function(fixture)
    local removed = fixture:add("Removed", "return 2")
    fixture:start()
    fixture:setSource(fixture.script, "return 'first'")
    fixture.holdRoute = "/changes"
    fixture:advance(1)
    fixture:remove(removed)
    fixture:release()
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Removed.luau"] == nil)
end)

test("dirty, added and removed scripts during snapshot remain pending", function(fixture)
    local removed = fixture:add("Removed", "return 2")
    fixture.holdRoute = "/snapshot/batch"
    fixture:start()
    fixture:setSource(fixture.script, "return 'latest'")
    fixture:remove(removed)
    fixture:add("Added", "return 3")
    fixture:release()
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'latest'")
    assert(fixture.mirror["ReplicatedStorage/Removed.luau"] == nil)
    assert(fixture.mirror["ReplicatedStorage/Added.luau"].source == "return 3")
end)

test("deletion during capture survives the snapshot acknowledgment", function(fixture)
    local removed = fixture:add("Removed", "return 2")
    fixture.removeOnCapture = removed
    fixture:start()
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Removed.luau"] == nil)
    assert(fixture:count("/changes") > 0)
end)

test("non-UTF-8 names and sources do not stall the inventory", function(fixture)
    fixture:child("Weld", "\255\254", fixture.script)
    fixture:add("Binary", "return '\255'")
    fixture:start()
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'base'")
    assert(fixture.mirror["ReplicatedStorage/Binary.luau"] == nil)
end)

test("reserved names and trailing spaces have distinct portable paths", function(fixture)
    fixture:add("CON", "return 2")
    fixture:add("COM1", "return 3")
    fixture:add("Example ", "return 4")
    fixture:add("Example.", "return 5")
    fixture:start()
    assert(fixture.mirror["ReplicatedStorage/%43ON.luau"].source == "return 2")
    assert(fixture.mirror["ReplicatedStorage/%43OM1.luau"].source == "return 3")
    assert(fixture.mirror["ReplicatedStorage/Example%20.luau"].source == "return 4")
    assert(fixture.mirror["ReplicatedStorage/Example%2E.luau"].source == "return 5")
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'base'")
end)

test("heartbeat complete=false requires another inventory", function(fixture)
    local intercepted = false
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/heartbeat" and not intercepted then
            intercepted = true
            fixture.complete = false
            response.complete = false
            response.operations = { { id = "obsolete-operation" } }
        end
    end
    fixture:start()
    fixture:advance(2)
    assert(fixture:count("/snapshot/start") == 2 and fixture.writes == 0)
end)

test("snapshot finish complete=false never enables operation writes", function(fixture)
    local intercepted = false
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/snapshot/finish" and not intercepted then
            intercepted = true
            fixture.complete = false
            response.complete = false
        end
    end
    fixture:start()
    assert(fixture:count("/heartbeat") == 0)
    fixture:advance(2)
    assert(fixture:count("/snapshot/start") == 2)
end)

test("snapshot_required is honored independently of complete", function(fixture)
    fixture:start()
    local intercepted = false
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/heartbeat" and not intercepted then
            intercepted = true
            response.snapshot_required = true
        end
    end
    fixture:advance(3)
    assert(fixture:count("/snapshot/start") == 2)
end)

test("outbound pause blocks writes and still mirrors Studio edits", function(fixture)
    fixture.outboundPaused = true
    fixture:start()
    fixture:setSource(fixture.script, "return 'teammate'")
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/heartbeat" then
            response.operations = { { id = "must-not-run" } }
        end
    end
    fixture:advance(2)
    assert(fixture.writes == 0 and fixture.updateCalls == 0)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'teammate'")
    fixture.responseHook = nil
    fixture.outboundPaused = false
    fixture:operation("return 'resumed'")
    fixture:advance(1)
    assert(fixture.writes == 1)
end)

test("server pause retry hint is bounded and resumes inventory", function(fixture)
    local intercepted = false
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/snapshot/start" and not intercepted then
            intercepted = true
            response.paused = true
            response.snapshot_id = nil
            response.retry_after_seconds = 3
        end
    end
    fixture:start()
    fixture:advance(2)
    assert(#fixture.requests == 1)
    fixture:advance(3)
    assert(fixture.complete and fixture:count("/snapshot/start") == 2)
end)

for _, endpoint in { "/snapshot/start", "/snapshot/batch", "/snapshot/finish" } do
    test("rapid Play/Edit fences old " .. endpoint .. " response", function(fixture)
        fixture.holdRoute = endpoint
        fixture:start()
        fixture:setMode(false)
        fixture:setMode(true)
        fixture:setSource(fixture.script, "return 'after-play'")
        local requestCount = #fixture.requests
        fixture:release()
        fixture:advance(1)
        assert(fixture.requests[requestCount + 1].endpoint == "/snapshot/start")
        assert(fixture.requests[requestCount + 1].payload.epoch == 2)
        assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'after-play'")
        assert(fixture.writes == 0)
    end)
end

test("rapid Play/Edit discards operations in an old heartbeat", function(fixture)
    fixture:start()
    fixture:operation("return 'obsolete'")
    fixture.holdRoute = "/heartbeat"
    fixture:advance(1)
    fixture:setMode(false)
    fixture:setMode(true)
    fixture:release()
    fixture:advance(1)
    assert(fixture.writes == 0 and fixture.script.Source == "return 'base'")
    assert(fixture:count("/snapshot/start") == 2)
end)

for _, endpoint in { "/snapshot/start", "/snapshot/batch", "/snapshot/finish", "/heartbeat" } do
    test("stop discards outstanding " .. endpoint .. " response", function(fixture)
        fixture.holdRoute = endpoint
        fixture:start()
        local count = #fixture.requests
        fixture.controller.stop()
        fixture:release()
        fixture:advance(10)
        fixture.controller.stop()
        assert(#fixture.requests == count and fixture.writes == 0)
    end)
end

test("stop interrupts network backoff and is idempotent", function(fixture)
    fixture.beforeRequest = function() error("VPN unavailable") end
    fixture:start()
    fixture.controller.stop()
    fixture:advance(10)
    fixture.controller.stop()
    assert(#fixture.requests == 1)
end)

test("concurrent source edit wins inside UpdateSourceAsync", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    fixture.beforeWrite = function(instance) fixture:setSource(instance, "return 'teammate'") end
    fixture:advance(1)
    assert(fixture.writes == 0 and fixture.script.Source == "return 'teammate'")
    assert(fixture.results[operation.id].outcome == "rejected")
    assert(fixture.results[operation.id].details.code == nil)
end)

test("identity is rechecked inside UpdateSourceAsync", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    fixture.beforeWrite = function(instance)
        fixture:remove(instance)
        fixture:reattach(instance)
    end
    fixture:advance(1)
    assert(fixture.writes == 0 and fixture.script.Source == "return 'base'")
    assert(fixture.results[operation.id].outcome == "rejected")
end)

test("a changed PlaceId fences the callback and retires the controller", function(fixture)
    fixture:start()
    fixture:operation("return 'not here'")
    fixture.beforeWrite = function()
        fixture.game.PlaceId = 2
    end
    fixture:advance(1)
    assert(fixture.writes == 0 and fixture.script.Source == "return 'base'")
    fixture.placeChanged:Fire()
    fixture:advance(1)
    assert(fixture.connected == 0)
    for _, request in fixture.requests do
        assert(request.payload.place_id == 1)
    end
end)

test("rapid callback mode change reports no-write transient result", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    fixture.beforeWrite = function()
        fixture:setMode(false)
        fixture:setMode(true)
    end
    fixture:advance(2)
    local result = assert(fixture.results[operation.id])
    assert(fixture.writes == 0 and result.details.write_attempted == false)
    assert(result.details.code == "session_changed")
end)

test("chunk network failure retries before applying the source once", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'chunked'", true)
    local intercepted = false
    fixture.beforeRequest = function(endpoint, payload)
        if endpoint == "/operation/chunk" and payload.position == 2 and not intercepted then
            intercepted = true
            error("VPN interrupted chunk")
        end
    end
    fixture:advance(4)
    local result = assert(fixture.results[operation.id])
    assert(fixture.updateCalls == 1 and fixture.writes == 1)
    assert(result.outcome == "applied" and fixture:count("/operation/chunk") == 3)
    assert(#fixture.warnings == 0)
end)

test("lost result ACK retries the result without another source write", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    local intercepted = false
    fixture.responseHook = function(endpoint)
        if endpoint == "/operation/result" and not intercepted then
            intercepted = true
            error("Result ACK dropped by VPN")
        end
    end
    fixture:advance(4)
    assert(fixture.results[operation.id].outcome == "applied")
    assert(fixture:count("/operation/result") == 2 and fixture.writes == 1 and fixture.updateCalls == 1)
end)

test("source echo transport failure retries without resnapshot", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    local intercepted = false
    fixture.beforeRequest = function(endpoint)
        if endpoint == "/changes" and fixture.writes == 1 and not intercepted then
            intercepted = true
            error("Source echo failed")
        end
    end
    fixture:advance(4)
    assert(fixture.results[operation.id].outcome == "applied" and fixture.writes == 1)
    local changeBodies = {}
    local recovered = false

    for _, request in fixture.requests do
        if request.endpoint == "/changes" then
            table.insert(changeBodies, request.body)
        elseif request.endpoint == "/snapshot/start" and request.payload.epoch > 0 then
            recovered = true
        end
    end

    assert(#changeBodies == 2 and changeBodies[1] == changeBodies[2] and not recovered)
    assert(fixture.mirror[operation.path].source == "return 'local'")
end)

test("duplicate operation ID resends confirmation only", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    fixture:advance(1)
    table.insert(fixture.operations, table.clone(operation))
    fixture:advance(1)
    assert(fixture.writes == 1 and fixture.updateCalls == 1)
    assert(fixture:count("/operation/result") == 2)
end)

test("native timeout recovers with one outstanding HTTP request", function(fixture)
    fixture:start()
    fixture:operation("return 'obsolete'")
    fixture.holdRoute = "/heartbeat"
    fixture:advance(1)
    local count = #fixture.requests
    fixture:advance(7)
    assert(fixture.held and #fixture.requests == count)
    fixture:advance(4)
    assert(not fixture.held and fixture:count("/snapshot/start") == 1)
    assert(fixture.writes == 1 and #fixture.warnings == 0)
end)

test("terminal result ACK can require a snapshot without an ACK retry loop", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/operation/result" then
            fixture.complete = false
            response.terminal = true
            response.snapshot_required = true
            response.complete = false
        end
    end
    fixture:advance(4)
    assert(fixture.results[operation.id].outcome == "applied")
    assert(fixture:count("/operation/result") == 1 and fixture:count("/snapshot/start") == 2)
    assert(fixture.writes == 1 and fixture.complete)
end)

test("rapid Play/Edit interrupts a chunk response without any source attempt", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'chunked'", true)
    fixture.holdRoute = "/operation/chunk"
    fixture:advance(1)
    fixture:setMode(false)
    fixture:setMode(true)
    fixture:release()
    fixture:advance(2)
    local result = assert(fixture.results[operation.id])
    assert(fixture.updateCalls == 0 and fixture:count("/operation/chunk") == 1)
    assert(result.details.code == "session_changed" and result.details.write_attempted == false)
end)

test("path is rechecked inside UpdateSourceAsync", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    fixture.beforeWrite = function(instance)
        instance.Name = "Renamed"
        instance.Changed:Fire("Name")
    end
    fixture:advance(1)
    assert(fixture.writes == 0 and fixture.results[operation.id].outcome == "rejected")
    assert(fixture.mirror[operation.path] == nil)
    assert(fixture.mirror["ReplicatedStorage/Renamed.luau"].source == "return 'base'")
end)

test("an identical concurrent source is confirmed without rewriting it", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'same'")
    fixture.beforeWrite = function(instance) fixture:setSource(instance, "return 'same'") end
    fixture:advance(1)
    assert(fixture.writes == 0 and fixture.results[operation.id].outcome == "applied")
end)

test("replacing the observer stops the old controller before new HTTP", function(fixture)
    fixture.holdRoute = "/snapshot/start"
    fixture:start()
    local replacement = newFixture()
    replacement.globals = fixture.globals
    replacement.beforeRequest = function()
        assert(fixture.connected == 0, "Old observer was active when replacement started")
    end
    replacement:start()
    fixture:release()
    assert(#fixture.requests == 1)
    replacement:close()
end)

test("server busy retries preserve the exact snapshot payload until acknowledged", function(fixture)
    local retries = 0
    fixture.busyResponse = function(endpoint)
        if endpoint == "/snapshot/start" and retries < 2 then
            retries += 1
            return { ok = true, retry = true, retry_after_seconds = 0.2 }
        end
    end
    fixture:start()
    assert(not fixture.complete and fixture:count("/snapshot/batch") == 0)
    fixture:advance(1)
    assert(fixture.complete and fixture:count("/snapshot/start") == 3)
    assert(fixture.requests[1].body == fixture.requests[2].body and fixture.requests[2].body == fixture.requests[3].body)
    assert(fixture.requests[3].payload.epoch == 0 and #fixture.warnings == 0)
end)

test("only a bounded transport code crosses the next request, until acknowledged", function(fixture)
    local first = true
    fixture.beforeRequest = function()
        if first then
            first = false
            error("private/reserved IP addresses are blocked: synthetic-marker")
        end
    end
    fixture.responseHook = function(_, payload, response)
        if payload.plugin_transport_error then
            response.plugin_error_recorded = true
        end
    end
    fixture:start()
    fixture:advance(2)
    assert(fixture.complete and #fixture.warnings == 0)
    assert(fixture.requests[1].body == fixture.requests[2].body)
    assert(fixture.requests[3].payload.plugin_transport_error == "private_ip_blocked")
    assert(fixture.requests[4].payload.plugin_transport_error == nil)
    for _, request in fixture.requests do
        assert(not string.find(request.body, "synthetic-marker", 1, true))
    end
end)

test("transport timeout retries the exact request without restarting inventory", function(fixture)
    fixture.holdRoute = "/snapshot/batch"
    fixture:start()
    assert(fixture.held and fixture:count("/snapshot/start") == 1 and fixture:count("/snapshot/batch") == 1)
    fixture:advance(9)
    assert(fixture.complete and fixture:count("/snapshot/start") == 1 and fixture:count("/snapshot/batch") == 2)
    assert(fixture.requests[2].body == fixture.requests[3].body)
    assert(fixture.requests[3].payload.epoch == 0 and #fixture.warnings == 0)
end)

test("server busy result retry never clears the pending result as an ACK", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'local'")
    local retries = 0
    fixture.busyResponse = function(endpoint)
        if endpoint == "/operation/result" and retries < 2 then
            retries += 1
            return { ok = true, retry = true, retry_after_seconds = 0.2, terminal = true, snapshot_required = true }
        end
    end
    fixture:advance(1)
    assert(fixture.results[operation.id] == nil and fixture.writes == 1)
    fixture:advance(1)
    assert(fixture.results[operation.id].outcome == "applied")
    assert(fixture:count("/operation/result") == 3 and fixture:count("/snapshot/start") == 1)
    assert(fixture.writes == 1 and #fixture.warnings == 0)
end)

test("mode changes interrupt a busy wait before retrying obsolete work", function(fixture)
    local intercepted = false
    fixture.busyResponse = function(endpoint)
        if endpoint == "/snapshot/start" and not intercepted then
            intercepted = true
            return { ok = true, retry = true, retry_after_seconds = 0.2 }
        end
    end
    fixture:start()
    fixture:setMode(false)
    fixture:setMode(true)
    fixture:advance(1)
    assert(fixture.requests[2].endpoint == "/snapshot/start" and fixture.requests[2].payload.epoch == 2)
    assert(fixture.requests[2].payload.snapshot_id ~= fixture.requests[1].payload.snapshot_id)
    assert(fixture.complete and #fixture.warnings == 0)
end)

test("stop during a busy wait prevents the next HTTP request", function(fixture)
    fixture.busyResponse = function()
        return { ok = true, retry = true, retry_after_seconds = 0.2 }
    end
    fixture:start()
    fixture.controller.stop()
    fixture:advance(1)
    assert(#fixture.requests == 1)
end)

test("server busy deadline is bounded without advancing the inventory", function(fixture)
    fixture.busyResponse = function()
        return { ok = true, retry = true, retry_after_seconds = 0.2 }
    end
    fixture:start()
    fixture:advance(55)
    assert(#fixture.warnings == 1 and string.find(fixture.warnings[1], "deadline", 1, true))
    assert(not fixture.complete and fixture:count("/snapshot/batch") == 0)

    for _, request in fixture.requests do
        assert(request.payload.epoch == 0 and request.time - fixture.requests[1].time <= 55)
        assert(request.body == fixture.requests[1].body)
    end
end)

test("snapshot finish survives a busy peer and one lost response", function(fixture)
    local began = fixture.now
    fixture.busyResponse = function(endpoint)
        if endpoint == "/snapshot/finish" and fixture.now - began < 35 then
            return { ok = true, retry = true, retry_after_seconds = 1 }
        end
    end
    fixture.holdRoute = "/snapshot/finish"
    fixture:start()
    fixture:advance(35)
    local stalledRequest = fixture.requests[#fixture.requests]
    assert(fixture.held and stalledRequest.timeout == 55)
    fixture:advance(56)
    local recoveredRequest

    for requestIndex = #fixture.requests, 1, -1 do
        if fixture.requests[requestIndex].endpoint == "/snapshot/finish" then
            recoveredRequest = fixture.requests[requestIndex]
            break
        end
    end

    assert(not fixture.held and fixture.complete and #fixture.warnings == 0)
    assert(recoveredRequest and recoveredRequest ~= stalledRequest)
    assert(recoveredRequest.payload.request_id == stalledRequest.payload.request_id)
    assert(recoveredRequest.body == stalledRequest.body)
    assert(recoveredRequest.time - began + recoveredRequest.timeout <= 120)
end)

test("moving a script to an excluded root removes its old mirror path", function(fixture)
    fixture:start()
    local excluded = fixture:folder("Excluded", fixture.game)
    fixture:move(fixture.script, excluded)
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"] == nil)
    fixture:move(fixture.script, fixture.root)
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'base'")
end)

test("inventory detects ancestor moves out of observed roots", function(fixture)
    local folder = fixture:folder("Nested", fixture.root)
    fixture:move(fixture.script, folder)
    fixture:start()
    local path = "ReplicatedStorage/Nested/Example.luau"
    assert(fixture.mirror[path])
    local excluded = fixture:folder("Excluded", fixture.game)
    fixture:move(folder, excluded)
    fixture:advance(16)
    assert(fixture.mirror[path] == nil)
end)

test("snapshot ID mismatch rejects a stale server confirmation", function(fixture)
    local intercepted = false
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/snapshot/finish" and not intercepted then
            intercepted = true
            response.snapshot_id = "obsolete-snapshot"
        end
    end
    fixture:start()
    fixture:advance(1)
    assert(fixture:count("/snapshot/start") == 2 and fixture.writes == 0)
end)

test("inventory finds a source replaced without a Changed event", function(fixture)
    fixture:start()
    fixture.script.Source = "return 'silent'"
    fixture:advance(10)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'base'")
    fixture:advance(6)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'silent'")
end)

test("script renames reach the mirror with and without a Changed event", function(fixture)
    fixture:start()
    fixture.script.Name = "Renamed"
    fixture.script.Changed:Fire("Name")
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"] == nil)
    assert(fixture.mirror["ReplicatedStorage/Renamed.luau"].source == "return 'base'")
    fixture.script.Name = "Silent"
    fixture:advance(16)
    assert(fixture.mirror["ReplicatedStorage/Renamed.luau"] == nil)
    assert(fixture.mirror["ReplicatedStorage/Silent.luau"].source == "return 'base'")
end)

test("inventory recomputes paths after an ancestor rename and sibling changes", function(fixture)
    local folder = fixture:folder("Nested", fixture.root)
    fixture:move(fixture.script, folder)
    fixture:start()
    assert(fixture.mirror["ReplicatedStorage/Nested/Example.luau"])
    -- Folders raise no event the observer listens to: only the inventory sees these.
    folder.Name = "Renamed"
    fixture:advance(16)
    assert(fixture.mirror["ReplicatedStorage/Nested/Example.luau"] == nil)
    local record = assert(fixture.mirror["ReplicatedStorage/Renamed/Example.luau"])
    assert(record.metadata.ambiguous == false)
    local twin = fixture:folder("Renamed", fixture.root)
    fixture:advance(16)
    assert(fixture.mirror["ReplicatedStorage/Renamed/Example.luau"] == nil)
    record = assert(fixture.mirror["ReplicatedStorage/Renamed~1/Example.luau"])
    assert(record.metadata.ambiguous == true and record.source == "return 'base'")
    table.remove(fixture.root.children, assert(table.find(fixture.root.children, twin)))
    twin.Parent = nil
    fixture:advance(16)
    assert(fixture.mirror["ReplicatedStorage/Renamed~1/Example.luau"] == nil)
    assert(fixture.mirror["ReplicatedStorage/Renamed/Example.luau"].metadata.ambiguous == false)
end)

test("attribute and tag changes reach the mirror with and without events", function(fixture)
    fixture:start()
    fixture.script:SetAttribute("Owner", "team")
    fixture:advance(1)
    local attributes = fixture.mirror["ReplicatedStorage/Example.luau"].metadata.attributes
    assert(attributes.Owner.kind == "string" and attributes.Owner.value == "team")
    fixture.script.attributes.Owner = "other"
    table.insert(fixture.script.tags, "Tagged")
    fixture:advance(10)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].metadata.attributes.Owner.value == "team")
    fixture:advance(6)
    local metadata = fixture.mirror["ReplicatedStorage/Example.luau"].metadata
    assert(metadata.attributes.Owner.value == "other" and metadata.tags[1] == "Tagged")
end)

test("package membership is rechecked by every inventory", function(fixture)
    local package = fixture:folder("Package", fixture.root)
    local link = fixture:child("PackageLink", "PackageLink", package)
    link.PackageId = "rbxassetid://123"
    fixture:move(fixture.script, package)
    local sibling = fixture:child("ModuleScript", "Sibling", package)
    sibling.Source = "return 'sibling'"
    fixture:start()

    for _, path in { "ReplicatedStorage/Package/Example.luau", "ReplicatedStorage/Package/Sibling.luau" } do
        local metadata = fixture.mirror[path].metadata
        assert(metadata.package.root == "ReplicatedStorage/Package" and metadata.package.id == "123")
    end

    table.remove(package.children, assert(table.find(package.children, link)))
    link.Parent = nil
    fixture:advance(16)
    assert(fixture.mirror["ReplicatedStorage/Package/Example.luau"].metadata.package == nil)
    assert(fixture.mirror["ReplicatedStorage/Package/Sibling.luau"].metadata.package == nil)
end)

test("inventory finds a script moved in from an unobserved service", function(fixture)
    local excluded = fixture:folder("Excluded", fixture.game)
    local outside = fixture:child("ModuleScript", "Outside", excluded)
    outside.Source = "return 'outside'"
    fixture:start()
    -- Moving within the DataModel raises no DescendantAdded, and nothing watches this script yet.
    fixture:move(outside, fixture.root)
    fixture:advance(1)
    assert(fixture.mirror["ReplicatedStorage/Outside.luau"] == nil)
    fixture:advance(15)
    assert(fixture.mirror["ReplicatedStorage/Outside.luau"].source == "return 'outside'")
end)

test("an unchanged inventory reads each script once and sends nothing", function(fixture)
    for index = 1, 30 do
        fixture:add("Module" .. tostring(index), "return " .. tostring(index))
    end

    fixture:start()
    fixture:advance(14)
    local requestCount = #fixture.requests
    fixture.childScans = 0
    fixture.sourceReads = 0
    fixture.metadataEncodes = 0
    fixture:advance(2)
    assert(fixture.sourceReads == 31 and fixture.metadataEncodes == 0)
    -- Each script's own children, the DataModel once and each parent once, not once per script below it.
    assert(fixture.childScans <= 31 + 3, "inventory scanned children " .. tostring(fixture.childScans) .. " times")
    assert(#fixture.requests == requestCount + 2)

    for index = requestCount + 1, #fixture.requests do
        assert(fixture.requests[index].endpoint == "/heartbeat")
    end
end)

test("a long inventory yields across frames and defers changes made meanwhile", function(fixture)
    for index = 1, 20 do
        fixture:add("Module" .. tostring(index), "return " .. tostring(index))
    end

    fixture:start()
    fixture.readCost = 0.001
    fixture.script.Source = "return 'before'"
    local changed = false
    fixture.onFrameYield = function()
        if not changed then
            changed = true
            fixture.script.Source = "return 'during'"
        end
    end
    -- Simulated read time pushes each inventory slightly past the whole second.
    fixture:advance(17)
    assert(fixture.frameYields > 0 and changed)
    local source = fixture.mirror["ReplicatedStorage/Example.luau"].source
    assert(source == "return 'before'" or source == "return 'during'")
    fixture:advance(17)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'during'")
    assert(#fixture.warnings == 0)
end)

test("mode change during an inventory yield discards the old epoch's work", function(fixture)
    for index = 1, 20 do
        fixture:add("Module" .. tostring(index), "return " .. tostring(index))
    end

    fixture:start()
    fixture.readCost = 0.001
    fixture.script.Source = "return 'silent'"
    local requestCount = 0
    fixture.onFrameYield = function()
        fixture.onFrameYield = nil
        requestCount = #fixture.requests
        fixture:setMode(false)
        fixture:setMode(true)
    end
    fixture:advance(17)
    assert(requestCount > 0)
    local nextRequest = fixture.requests[requestCount + 1]
    assert(nextRequest.endpoint == "/snapshot/start" and nextRequest.payload.epoch == 2)

    for index = requestCount + 1, #fixture.requests do
        assert(fixture.requests[index].payload.epoch == 2)
    end

    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'silent'")
    assert(#fixture.warnings == 0)
end)

test("stop during an inventory yield sends nothing more", function(fixture)
    for index = 1, 20 do
        fixture:add("Module" .. tostring(index), "return " .. tostring(index))
    end

    fixture:start()
    fixture.readCost = 0.001
    fixture.script.Source = "return 'silent'"
    local requestCount = nil
    fixture.onFrameYield = function()
        fixture.onFrameYield = nil
        requestCount = #fixture.requests
        fixture.controller.stop()
    end
    fixture:advance(17)
    assert(requestCount and #fixture.requests == requestCount)
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'base'")
end)

test("queued operations drain back to back while idle polling stays at one per second", function(fixture)
    fixture:start()
    fixture.singleDelivery = true
    local first = fixture:operation("return 1")
    local second = fixture:operation("return 2")
    second.baseline = "return 1"
    local third = fixture:operation("return 3")
    third.baseline = "return 2"
    local heartbeats = fixture:count("/heartbeat")
    fixture:advance(1)

    for _, operation in { first, second, third } do
        assert(fixture.results[operation.id].outcome == "applied")
    end

    assert(fixture.script.Source == "return 3" and fixture.writes == 3)
    -- One heartbeat per job plus one that finds the queue empty.
    assert(fixture:count("/heartbeat") == heartbeats + 4)
    fixture:advance(3)
    assert(fixture:count("/heartbeat") == heartbeats + 7)
end)

local function polled(fixture)
    fixture.responseHook = function(endpoint, payload, response)
        if endpoint == "/snapshot/start" then
            assert(table.find(payload.capabilities, "poll"))
            response.capabilities = { "poll" }
        end
    end
    fixture:start()
    fixture:advance(3)
    assert(fixture.poll, "The poll is not open")
end

test("an open poll delivers a save without waiting for the next heartbeat", function(fixture)
    polled(fixture)
    local operation = fixture:operation("return 'now'")
    local before = fixture.now
    fixture:announceWork()
    assert(fixture.now == before and fixture.results[operation.id].outcome == "applied")
    fixture:advance(0.2)
    assert(fixture.poll, "The next poll did not open")
end)

test("work announced while a heartbeat is on its way is fetched at once", function(fixture)
    polled(fixture)
    fixture.holdRoute = "/heartbeat"
    fixture:advance(2.5)
    assert(fixture.held, "No heartbeat is on its way")
    local operation = fixture:operation("return 'now'")
    fixture:announceWork()
    fixture:release()
    fixture:advance(0.3)
    assert(fixture.results[operation.id] and fixture.results[operation.id].outcome == "applied")
end)

test("with a poll open an idle observer sends a heartbeat every two seconds", function(fixture)
    polled(fixture)
    local heartbeats, polls = fixture:count("/heartbeat"), fixture:count("/poll")
    fixture:advance(12)
    local sent = fixture:count("/heartbeat") - heartbeats
    assert(sent >= 5 and sent <= 7)
    assert(fixture:count("/poll") - polls <= 3)
    assert(fixture.controller.transportStatus().polling)
end)

test("a dropped poll returns to one-second heartbeats and is opened again", function(fixture)
    polled(fixture)
    local polls = fixture:count("/poll")
    fixture:answerPoll("dropped")
    fixture:advance(0)
    assert(not fixture.controller.transportStatus().polling and fixture.controller.transportStatus().retryFailures == 0)
    local operation = fixture:operation("return 'fallback'")
    fixture:advance(1.9)
    assert(fixture:count("/poll") == polls and fixture.results[operation.id].outcome == "applied")
    fixture:advance(1)
    assert(fixture:count("/poll") == polls + 1 and fixture.poll)
    assert(fixture:count("/snapshot/start") == 1)
end)

test("a refused poll is not repeated before the next snapshot", function(fixture)
    polled(fixture)
    local polls = fixture:count("/poll")
    fixture:answerPoll("refused")
    fixture:advance(20)
    assert(fixture:count("/poll") == polls and not fixture.controller.transportStatus().polling)
    fixture:setMode(false)
    fixture:advance(1)
    fixture:setMode(true)
    fixture:advance(1)
    assert(fixture:count("/snapshot/start") == 2 and fixture:count("/poll") > polls)
end)

test("a poll that outlives its epoch cannot start work for the new one", function(fixture)
    polled(fixture)
    fixture:setMode(false)
    fixture:advance(1)
    local requests = fixture:count("/heartbeat")
    fixture:announceWork()
    assert(fixture:count("/heartbeat") == requests and fixture.writes == 0)
    fixture:setMode(true)
    fixture:advance(2)
    assert(fixture:count("/snapshot/start") == 2 and fixture.poll)
end)

test("an old poll refusal cannot cancel a newly negotiated poll", function(fixture)
    polled(fixture)
    fixture:setMode(false)
    fixture:advance(1)
    fixture:setMode(true)
    fixture:advance(1)
    local polls = fixture:count("/poll")
    fixture:answerPoll("refused")
    fixture:advance(1)
    assert(fixture:count("/snapshot/start") == 2 and fixture:count("/poll") == polls + 1 and fixture.poll)
end)

test("a bridge that does not offer the poll never receives one", function(fixture)
    fixture:start()
    fixture:advance(5)
    assert(fixture:count("/poll") == 0 and fixture:count("/heartbeat") >= 5)
end)

local function setOwner(fixture)
    return fixture:instance({
        op = "set", writes = true, place_id = "1", path = "ReplicatedStorage.Example",
        properties = { Attributes = { Owner = "team" } }, cleared = {}, cleared_attributes = {},
    })
end

local function cloneExample(fixture)
    return fixture:instance({
        op = "clone", writes = true, confirm = true, place_id = "1", path = "ReplicatedStorage.Example",
    })
end

local firstGuid = "{12345678-1234-5678-9ABC-123456789ABC}"
local secondGuid = "ABCDEF12-3456-789A-BCDE-123456789ABC"
local firstId = "12345678123456789abc123456789abc"
local secondId = "abcdef123456789abcde123456789abc"

test("clone needs both capabilities in the current inventory and confirmation for one path", function(fixture)
    fixture.capabilities = { "instances", "instance_clone" }
    fixture:start()
    cloneExample(fixture).payload.confirm = 1
    cloneExample(fixture).payload.batch = { { path = "ReplicatedStorage.Example" } }
    cloneExample(fixture).payload.path = nil
    fixture:advance(1)
    assert(fixture.requests[#fixture.requests].payload.instance_clone == true)
    fixture:setMode(false)
    fixture:advance(1)
    fixture.capabilities = { "instances" }
    fixture:setMode(true)
    fixture:advance(1)
    cloneExample(fixture)
    fixture:advance(1)
    local heartbeat = fixture.requests[#fixture.requests].payload
    assert(heartbeat.instances and heartbeat.instance_clone == nil)
    assert(fixture:count("/instance/result") == 4 and #fixture.recordings == 0 and fixture.clones == 0)
    for _, reply in fixture.replies do
        assert(reply.ok == false and reply.restored == true)
    end
end)

test("a same-name clone updates both script identities before the next heartbeat", function(fixture)
    fixture.capabilities = { "instances", "instance_clone" }
    fixture.scriptGuids = true
    fixture.script.ScriptGuid, fixture.cloneGuid = firstGuid, secondGuid
    fixture:start()
    local edit = cloneExample(fixture)
    table.insert(fixture.instanceRequests, edit)
    fixture:advance(1)
    local answer = assert(fixture.replies[edit.id])
    assert(answer.ok and answer.result.path == "ReplicatedStorage.Example~2", answer.error)
    assert(answer.result.cloned_from == "ReplicatedStorage.Example~1" and fixture.clones == 1)
    assert(not fixture.mirror["ReplicatedStorage/Example.luau"])
    local original = fixture.mirror["ReplicatedStorage/Example~g" .. firstId .. ".luau"]
    local copy = fixture.mirror["ReplicatedStorage/Example~g" .. secondId .. ".luau"]
    assert(original.metadata.script_guid == firstId and copy.metadata.script_guid == secondId)
    assert(copy.source == original.source and copy.metadata.instance_id ~= original.metadata.instance_id)
end)

test("a script clone with a duplicate GUID is refused before parenting", function(fixture)
    fixture.capabilities = { "instances", "instance_clone" }
    fixture.scriptGuids = true
    fixture.script.ScriptGuid, fixture.cloneGuid = firstGuid, firstGuid:sub(2, -2):lower()
    fixture:start()
    local edit = cloneExample(fixture)
    fixture:advance(1)
    local reply = assert(fixture.replies[edit.id])
    assert(fixture.clones == 1 and not reply.ok and reply.restored and reply.error:find("ScriptGuid"))
    assert(#fixture.root.children == 1 and fixture:count("/changes") == 0)
end)

test("a second owner of a GUID in the source callback fences a pending edit", function(fixture)
    fixture.scriptGuids = true
    fixture.script.ScriptGuid = firstGuid
    fixture:add("Example", "return 'sibling'").ScriptGuid = secondGuid
    fixture:start()
    local operation = fixture:operation("return 'new'", false, "Example~g" .. firstId)
    operation.script_guid, operation.session, operation.epoch = firstId, fixture.controller.session, 0
    fixture.beforeWrite = function()
        fixture:add("Copy", "return 'base'").ScriptGuid = firstGuid
    end
    fixture:advance(1)
    assert(fixture.updateCalls == 1 and fixture.writes == 0 and fixture.results[operation.id].outcome == "rejected")
    assert(fixture.script.Source == "return 'base'" and fixture.mirror["ReplicatedStorage/Example~1.luau"].metadata.ambiguous)
end)

test("a negotiated instance request uses the poll and the next heartbeat reads the change", function(fixture)
    fixture.capabilities = { "poll", "instances" }
    fixture:start()
    fixture:advance(3)
    local edit = setOwner(fixture)
    local read = fixture:instance({
        op = "get", writes = false, place_id = "1", path = "ReplicatedStorage.Example", properties = { "Attributes" },
    })
    local before = fixture.now
    fixture:announceWork()
    assert(fixture.now == before and fixture.replies[edit.id].result.undo_step)
    assert(fixture.replies[read.id].result.properties.Attributes.Owner == "team")
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].metadata.attributes.Owner.value == "team")
    assert(#fixture.recordings == 1 and fixture.recordings[1].operation == "commit" and fixture.writes == 0)
    for _, request in fixture.requests do
        if request.endpoint == "/heartbeat" then
            assert(request.payload.instances == true)
        elseif request.endpoint == "/instance/result" then
            assert(request.payload.session == edit.session and request.payload.epoch == edit.epoch)
            assert(request.payload.place_id == 1 and request.payload.mode == "Edit")
        end
    end
end)

test("instance requests require negotiation with this inventory", function(fixture)
    fixture:start()
    setOwner(fixture)
    fixture:advance(1)
    assert(fixture.requests[#fixture.requests].payload.instances == nil)
    assert(fixture:count("/instance/result") == 0 and fixture.script.attributes.Owner == nil)
end)

test("the plugin cannot be asked for its own source or internal services", function(fixture)
    fixture.capabilities = { "instances" }
    fixture.pluginScript = fixture:child("Script", "Plugin", fixture:folder("Plugins", fixture.game))
    fixture:child("CoreGui", "Renamed", fixture.game)
    fixture:start()
    for _, path in { "Plugins.Plugin", "Renamed" } do
        local read = fixture:instance({ op = "get", writes = false, place_id = "1", path = path, properties = { "Source" } })
        fixture:advance(1)
        assert(fixture.replies[read.id].ok == false and not fixture.replies[read.id].result)
    end
end)

test("a script created through the plugin is observed with its initial source", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    local source = "return 'new'"
    fixture.Instance.new = function(class)
        assert(class == "ModuleScript")
        local child = fixture:child(class, class, nil)
        return setmetatable(child, {
            __newindex = function(instance, key, value)
                assert(key == "Parent" and instance.Source == source)
                rawset(instance, key, value)
                table.insert(value.children, instance)
                fixture.game.DescendantAdded:Fire(instance)
            end,
        })
    end
    local edit = fixture:instance({
        op = "create", writes = true, place_id = "1", parent = "ReplicatedStorage", class = "ModuleScript",
        name = "New", source = source, properties = {}, cleared = {}, cleared_attributes = {},
    })
    fixture:advance(1)
    assert(fixture.replies[edit.id].result.path == "ReplicatedStorage.New")
    assert(fixture.mirror["ReplicatedStorage/New.luau"].source == source)
end)

test("a concurrent change defeats a conditional edit before the first write", function(fixture)
    fixture.capabilities = { "instances" }
    fixture.script:SetAttribute("Owner", "initial")
    fixture:start()
    local edit = setOwner(fixture)
    edit.payload.if_properties = { Attributes = { Owner = "initial" } }
    fixture.beforeRecording = function()
        fixture.script:SetAttribute("Owner", "other")
    end
    fixture:advance(1)
    local reply = fixture.replies[edit.id]
    assert(reply.ok == false and reply.restored and reply.error:find("if_properties"))
    assert(fixture.script.attributes.Owner == "other")
end)

test("stale or unbound instance requests cannot write", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    setOwner(fixture).epoch = 1
    setOwner(fixture).session = "other"
    setOwner(fixture).place_id = 2
    setOwner(fixture).expires_at = fixture.now
    setOwner(fixture).id = ""
    fixture:advance(5)
    assert(#fixture.instanceRequests == 0 and #fixture.recordings == 0)
    assert(fixture:count("/instance/result") == 0 and fixture.script.attributes.Owner == nil)
end)

test("invalid, unconfirmed and paused instance edits are refused before writing", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    setOwner(fixture).payload.writes = false
    setOwner(fixture).payload.place_id = "2"
    setOwner(fixture).payload.op = "run"
    setOwner(fixture).payload.properties = { Source = "return 'overwrite'" }
    fixture:instance({ op = "delete", place_id = "1", path = "ReplicatedStorage.Example", writes = true, confirm = 1 })
    fixture:advance(1)
    fixture.outboundPaused = true
    setOwner(fixture)
    fixture:advance(1)
    assert(fixture:count("/instance/result") == 6 and fixture.script.Parent == fixture.root)
    assert(fixture.script.attributes.Owner == nil and fixture.script.Source == "return 'base'")
    for _, reply in fixture.replies do
        assert(reply.ok == false and reply.restored == true)
    end
end)

test("a dropped instance result retries only the answer and a duplicate never executes", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    local edit = setOwner(fixture)
    table.insert(fixture.instanceRequests, edit)
    fixture.responseHook = function(endpoint)
        if endpoint == "/instance/result" then
            fixture.responseHook = nil
            error("Lost the answer")
        end
    end
    fixture:advance(2)
    assert(#fixture.recordings == 1 and fixture.replies[edit.id].ok and #fixture.instanceRequests == 0)
    local bodies = {}
    for _, request in fixture.requests do
        if request.endpoint == "/instance/result" then
            table.insert(bodies, request.body)
        end
    end
    assert(#bodies == 2 and bodies[1] == bodies[2])
end)

test("Play and Edit between starting an undo step and writing fence the instance request", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    setOwner(fixture)
    fixture.beforeRecording = function()
        fixture:setMode(false)
        fixture:setMode(true)
    end
    fixture:advance(2)
    assert(fixture:count("/snapshot/start") == 2 and fixture:count("/instance/result") == 0)
    assert(fixture.script.attributes.Owner == nil)
end)

test("a deadline that passes before the first instance write prevents it", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    local edit = setOwner(fixture)
    fixture.beforeRecording = function()
        fixture.now = edit.expires_at
    end
    fixture:advance(15)
    assert(fixture.script.attributes.Owner == nil and fixture:count("/instance/result") == 0)
    assert(fixture:count("/snapshot/start") == 1)
end)

test("failure after an instance write cannot prove a refusal", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    fixture.failFinish = true
    local edit = setOwner(fixture)
    fixture:advance(1)
    assert(fixture.script.attributes.Owner == "team")
    assert(fixture.replies[edit.id].ok == false and fixture.replies[edit.id].restored == false)
end)

test("a reply that cannot be encoded leaves the deletion outcome uncertain", function(fixture)
    fixture.capabilities = { "instances" }
    local folder = fixture:folder("Old", fixture.root)
    fixture:start()
    fixture.failReply = true
    local edit = fixture:instance({
        op = "delete", place_id = "1", path = "ReplicatedStorage.Old", writes = true, confirm = true,
    })
    fixture:advance(1)
    local reply = assert(fixture.replies[edit.id])
    assert(folder.Parent == nil and reply.ok == false and reply.restored == false)
    assert(fixture:count("/snapshot/start") == 1 and #fixture.recordings == 1)
end)

test("a yielded instance search cannot answer in another epoch", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    fixture:instance({ op = "find", writes = false, place_id = "1", name = "Absent", limit = 1, under = "ReplicatedStorage" })
    local original = fixture.root.GetDescendants
    fixture.root.GetDescendants = function()
        return table.create(20000, fixture.script)
    end
    fixture.onFrameYield = function()
        fixture.root.GetDescendants = original
        fixture:setMode(false)
        fixture:setMode(true)
    end
    fixture:advance(2)
    assert(fixture.frameYields == 1 and fixture:count("/instance/result") == 0)
    assert(fixture:count("/snapshot/start") == 2)
end)

test("an oversized instance answer leaves the source inventory running", function(fixture)
    fixture.capabilities = { "instances" }
    fixture:start()
    local folder = fixture:folder("Large", fixture.root)
    folder.attributes.Long = string.rep("x", 768 * 1024)
    local read = fixture:instance({ op = "get", writes = false, place_id = "1", path = "ReplicatedStorage.Large", properties = {} })
    fixture:advance(1)
    local reply = assert(fixture.replies[read.id])
    assert(reply.ok == false and #reply.error < 200)
    for _, request in fixture.requests do
        assert(#request.body <= 768 * 1024)
    end
    assert(fixture:count("/snapshot/start") == 1)
end)

-- Three scripts, and a bridge that grants batches.
local function batched(fixture)
    fixture:add("Second", "return 'second'")
    fixture:add("Third", "return 'third'")
    fixture.responseHook = function(endpoint, payload, response)
        if endpoint == "/snapshot/start" then
            assert(table.find(payload.capabilities, "operation_batch"))
            response.capabilities = { "operation_batch" }
        end
    end
    fixture:start()
    fixture:advance(1)
    return fixture:operation("return 1"), fixture:operation("return 2", false, "Second"), fixture:operation("return 3", false, "Third")
end



test("a batch is applied in order and answered in one request", function(fixture)
    local first, second, third = batched(fixture)
    local order = {}
    fixture.afterWrite = function(instance)
        table.insert(order, instance.Name)
    end
    local heartbeats, changes = fixture:count("/heartbeat"), fixture:count("/changes")
    fixture:advance(1)

    for _, operation in { first, second, third } do
        assert(fixture.results[operation.id].outcome == "applied")
        assert(fixture.mirror[operation.path].source == operation.source)
    end

    assert(table.concat(order, " ") == "Example Second Third")
    assert(fixture:count("/operation/results") == 1 and fixture:count("/operation/result") == 0)
    assert(fixture:count("/changes") == changes + 1 and fixture:count("/heartbeat") == heartbeats + 2)

    for _, request in fixture.requests do
        assert(request.endpoint ~= "/heartbeat" or request.payload.operation_limit == 16)
    end
end)

test("a refused write in a batch stops only what depends on it", function(fixture)
    local first, second, third = batched(fixture)
    second.after = { first.id }
    fixture.beforeWrite = function(instance)
        if instance == fixture.script then
            fixture:setSource(instance, "return 'teammate'")
        end
    end
    fixture:advance(1)
    assert(fixture.results[first.id].outcome == "rejected" and fixture.script.Source == "return 'teammate'")
    local result = fixture.results[second.id]
    assert(result.outcome == "rejected" and result.details.code == "dependency_failed" and result.details.write_attempted == false)
    assert(fixture.mirror[second.path].source == "return 'second'")
    assert(fixture.results[third.id].outcome == "applied" and fixture.writes == 1)
end)

test("Play in the middle of a batch answers for every write that did not start", function(fixture)
    local first, second, third = batched(fixture)
    fixture.beforeWrite = function(instance)
        if instance ~= fixture.script then
            fixture:setMode(false)
        end
    end
    fixture:advance(2)
    assert(fixture.writes == 1 and fixture.updateCalls == 2)
    assert(fixture:count("/operation/results") == 0)
    fixture:setMode(true)
    fixture:advance(2)
    assert(fixture.results[first.id].outcome == "applied")

    for _, operation in { second, third } do
        local result = fixture.results[operation.id]
        assert(result.outcome == "rejected" and result.details.code == "play_mode" and result.details.write_attempted == false)
    end

    assert(fixture.writes == 1 and fixture:count("/operation/results") == 1)
end)

test("a bridge that stopped taking batches still receives every result once", function(fixture)
    local first, second, third = batched(fixture)
    fixture.refusedRoute = "/operation/results"
    fixture.responseHook = nil
    fixture:advance(6)

    for _, operation in { first, second, third } do
        assert(fixture.results[operation.id].outcome == "applied")
    end

    assert(fixture:count("/operation/results") == 1 and fixture:count("/operation/result") == 3 and fixture.writes == 3)
end)

test("a bridge that does not offer batches is asked for one operation at a time", function(fixture)
    fixture:start()
    local operation = fixture:operation("return 'alone'")
    fixture:advance(1)
    assert(fixture.results[operation.id].outcome == "applied" and fixture:count("/operation/results") == 0)

    for _, request in fixture.requests do
        assert(request.payload.operation_limit == nil)
    end
end)

local function sentSources(fixture, from)
    local paths = {}

    for index = from, #fixture.requests do
        local request = fixture.requests[index]

        if request.endpoint == "/snapshot/batch" then
            for _, record in request.payload.scripts do
                table.insert(paths, record.path)
            end
        end
    end

    table.sort(paths)
    return table.concat(paths, " ")
end

test("a new snapshot sends only the sources the bridge never saw", function(fixture)
    fixture:add("Second", "return 'second'")
    fixture.responseHook = function(endpoint, payload, response)
        if endpoint == "/snapshot/start" then
            assert(table.find(payload.capabilities, "manifest"))
            response.capabilities = { "manifest" }
        end
    end
    fixture:start()
    fixture:advance(1)
    assert(sentSources(fixture, 1) == "ReplicatedStorage/Example.luau ReplicatedStorage/Second.luau")
    local from = #fixture.requests + 1
    fixture:setMode(false)
    fixture:advance(1)
    fixture:setSource(fixture.script, "return 'play'")
    fixture:setMode(true)
    fixture:advance(1)
    assert(fixture:count("/snapshot/manifest") == 2 and fixture:count("/snapshot/finish") == 2)
    assert(sentSources(fixture, from) == "ReplicatedStorage/Example.luau")
    assert(fixture.mirror["ReplicatedStorage/Example.luau"].source == "return 'play'")
    assert(fixture.mirror["ReplicatedStorage/Second.luau"].source == "return 'second'")
end)

test("a manifest is cut before its size limit and a longer entry goes whole", function(fixture)
    for index = 1, 3 do
        fixture:add("Long" .. index .. string.rep("a", 90000), "return " .. index)
    end

    fixture:add("Longer" .. string.rep("a", 250000), "return 'longer'")
    fixture.responseHook = function(endpoint, _, response)
        if endpoint == "/snapshot/start" then
            response.capabilities = { "manifest" }
        end
    end
    fixture:start()
    fixture:advance(1)
    local entries = 0

    for _, request in fixture.requests do
        if request.endpoint == "/snapshot/manifest" then
            entries += #request.payload.entries
            assert(#request.body < 401000)
        end
    end

    assert(fixture:count("/snapshot/manifest") == 2 and entries == 4)
    assert(fixture:count("/snapshot/finish") == 1)
    local received = 0

    for _ in fixture.mirror do
        received += 1
    end

    assert(received == 5)
end)

test("a bridge that does not offer the manifest receives every source", function(fixture)
    fixture:start()
    fixture:advance(1)
    assert(fixture:count("/snapshot/manifest") == 0)
    assert(sentSources(fixture, 1) == "ReplicatedStorage/Example.luau")
end)

print("Observer lifecycle: " .. tostring(passed) .. " scenarios passed")
