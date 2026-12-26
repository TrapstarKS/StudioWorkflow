//! Whole runs with real engines, on places built in memory.

use super::*;
use kiu_core::{InstanceBuilder, LogKind, LogLine};

const CLIENT: &str = r##"
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local localPlayer = Players.LocalPlayer
local log = {}
_G.log = log

ReplicatedStorage:SetAttribute("Owner", localPlayer.UserId)
ReplicatedStorage:SetAttribute("Boots", (ReplicatedStorage:GetAttribute("Boots") or 0) + 1)

ReplicatedStorage.Pong.OnClientEvent:Connect(function(kind, userId, ...)
    table.insert(log, `{kind}:{userId}:{select("#", ...)}`)
end)
ReplicatedStorage.Question.OnClientInvoke = function(text)
    if text == "never" then
        task.wait(60)
    end
    return text .. localPlayer.UserId
end
"##;

const SERVER_SCRIPT: &str = r##"
local ReplicatedStorage = game:GetService("ReplicatedStorage")

workspace:SetAttribute("ServerBoots", (workspace:GetAttribute("ServerBoots") or 0) + 1)

ReplicatedStorage.Ping.OnServerEvent:Connect(function(player, ...)
    ReplicatedStorage.Pong:FireClient(player, "only", player.UserId, select("#", ...))
    ReplicatedStorage.Pong:FireAllClients("all", player.UserId, ...)
end)
ReplicatedStorage.Double.OnServerInvoke = function(player, number)
    if number < 0 then
        error("negative number")
    end
    -- the last to ask is the first to be answered
    task.wait(0.1 * (4 - number))
    return player.UserId, number * 2
end
ReplicatedStorage.Echo.OnServerInvoke = function(_, ...)
    _G.last = ...
    return ...
end
"##;

const GUI: &str = r#"
local playerGui = script:FindFirstAncestorOfClass("PlayerGui")
playerGui:SetAttribute("Runs", (playerGui:GetAttribute("Runs") or 0) + 1)
"#;

fn script(class: &str, name: &str, source: &str) -> InstanceBuilder {
    InstanceBuilder::new(class).with_name(name).with_property("Source", Variant::String(source.into()))
}

fn place() -> Doc {
    let mut doc = Doc::new(io::new_place(true));
    let [shared, server, code, gui] = ["ReplicatedStorage", "ServerStorage", "ServerScriptService", "StarterGui"].map(|class| doc.service(class).unwrap());
    let starter = doc.service("StarterPlayer").and_then(|starter| doc.find_child_of_class(starter, "StarterPlayerScripts")).unwrap();
    for name in ["Ping", "Pong"] {
        doc.insert_builder(InstanceBuilder::new("RemoteEvent").with_name(name), shared);
    }
    for name in ["Double", "Echo", "Question"] {
        doc.insert_builder(InstanceBuilder::new("RemoteFunction").with_name(name), shared);
    }
    doc.insert_builder(InstanceBuilder::new("StringValue").with_name("Marker").with_property("Value", Variant::String("place".into())), shared);
    doc.insert_builder(InstanceBuilder::new("Folder").with_name("Secret"), server);
    doc.insert_builder(script("Script", "Main", SERVER_SCRIPT), code);
    doc.insert_builder(script("LocalScript", "Main", CLIENT), starter);
    doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Screen").with_child(script("LocalScript", "Main", GUI)), gui);
    doc
}

fn on(world: usize, code: &str) -> Step {
    Step::Run { code: code.into(), world, timeout: 5.0 }
}

// The bridge with limits that little data reaches: 4 KiB a message, and 16 KiB or 8 messages a frame.
fn narrow() -> Sources {
    let mut sources = Sources::default();
    for (real, less) in [("MAX_MESSAGE_BYTES = 16 * 1024 * 1024", "MAX_MESSAGE_BYTES = 4096"), ("MAX_PENDING_BYTES = 64 * 1024 * 1024", "MAX_PENDING_BYTES = 16384"), ("MAX_PENDING_MESSAGES = 65536", "MAX_PENDING_MESSAGES = 8")] {
        assert_eq!(sources.bridge.matches(real).count(), 1, "{real}");
        sources.bridge = sources.bridge.replace(real, less);
    }
    sources
}

fn play(name: &str, clients: usize, latency: u64, steps: Vec<Step>) -> Value {
    play_with(name, clients, latency, steps, Sources::default())
}

fn play_with(name: &str, clients: usize, latency: u64, steps: Vec<Step>, sources: Sources) -> Value {
    crate::play::seal_test_engine();
    let data = std::env::temp_dir().join(format!("studioworkflow-replication-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&data);
    let request = Request { file: "memory.rbxl".into(), clients, latency, steps };
    let report = simulate(&request, place(), &data, Budget::new(), sources);
    let _ = std::fs::remove_dir_all(&data);
    report.unwrap_or_else(|error| panic!("the run did not start: {error}"))
}

// a run that is ready for its first step, for what no step can do
fn session(name: &str, clients: usize, test: impl FnOnce(Session, &Request)) {
    crate::play::seal_test_engine();
    let data = std::env::temp_dir().join(format!("studioworkflow-replication-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&data);
    let request = Request { file: "memory.rbxl".into(), clients, latency: 0, steps: Vec::new() };
    let mut doc = place();
    doc.record_history = false;
    let mut session = passed(Session::start(&request, doc, &data, Budget::new(), Sources::default()));
    passed(session.pass(frames(WARM_UP)));
    test(session, &request);
    let _ = std::fs::remove_dir_all(&data);
}

fn passed<T>(result: Result<T, Stop>) -> T {
    result.unwrap_or_else(|stop| panic!("{}", stop.text()))
}

// the values of the steps of a run that has to pass
fn values(report: &Value) -> Vec<Value> {
    assert_eq!((&report["ok"], &report["stopped"]), (&json!(true), &json!("steps done")), "{report:#}");
    assert!(report.get("errors").is_none(), "{report:#}");
    report["steps"].as_array().unwrap().iter().map(|step| step["value"].clone()).collect()
}

fn count(report: &Value, key: &str) -> u64 {
    report["replication"][key].as_u64().unwrap_or_else(|| panic!("{key}: {report:#}"))
}

#[test]
fn a_write_in_one_world_is_not_seen_in_another() {
    const READ: &str = r#"
        local storage = game:GetService("ReplicatedStorage")
        return {
            marker = storage.Marker.Value,
            owner = storage:GetAttribute("Owner") or 0,
            boots = storage:GetAttribute("Boots") or 0,
            secrets = #game:GetService("ServerStorage"):GetChildren() + #game:GetService("ServerScriptService"):GetChildren(),
            me = if game:GetService("Players").LocalPlayer then player == game:GetService("Players").LocalPlayer else false,
            players = #game:GetService("Players"):GetPlayers(),
            serverBoots = workspace:GetAttribute("ServerBoots"),
        }"#;
    let report = play("isolation", 2, 0, vec![
        on(1, "game:GetService(\"ReplicatedStorage\").Marker.Value = \"one\""), on(0, READ), on(1, READ), on(2, READ),
    ]);
    let seen = values(&report);
    let expected = |marker: &str, owner: i64, boots: u64, secrets: u64| json!({
        "marker": marker, "owner": owner, "boots": boots, "secrets": secrets, "me": owner != 0, "players": 2, "serverBoots": 1
    });
    assert_eq!(seen[1], expected("place", 0, 0, 2));
    assert_eq!(seen[2], expected("one", -1, 1, 0));
    assert_eq!(seen[3], expected("place", -2, 1, 0));
    assert_eq!((count(&report, "worlds"), count(&report, "clients")), (3, 2));
    assert!(count(&report, "frames") >= 30 + 4 * 30);
}

#[test]
fn a_client_created_bindable_is_private_even_in_replicated_storage() {
    const READ: &str = r#"
        local callback = game:GetService("ReplicatedStorage"):FindFirstChild("LocalCallback")
        return callback and callback.ClassName or "absent"
    "#;
    let report = play("private-bindable", 2, 2, vec![
        on(1, r#"
            local ReplicatedStorage = game:GetService("ReplicatedStorage")
            local callback = Instance.new("BindableFunction")
            callback.Name = "LocalCallback"
            callback.Parent = ReplicatedStorage
            local marker, reply = ReplicatedStorage.Echo:InvokeServer("received", callback)
            return { private = reply == nil, marker = marker }"#),
        on(0, READ), on(2, READ), on(1, READ),
    ]);
    let seen = values(&report);
    assert_eq!(seen[0], json!({ "private": true, "marker": "received" }));
    assert_eq!(seen[1..], [json!("absent"), json!("absent"), json!("BindableFunction")]);
}

#[test]
fn a_client_keeps_its_reference_through_server_changes() {
    let report = play("deltas", 1, 0, vec![
        on(0, r#"
            local crate = Instance.new("Part")
            crate.Name = "Crate"
            crate.Anchored = true
            crate:SetAttribute("Health", 10)
            local label = Instance.new("StringValue")
            label.Name = "Label"
            label.Value = "new"
            label.Parent = crate
            crate.Parent = workspace"#),
        on(1, r#"
            _G.crate = workspace.Crate
            _G.crate:SetAttribute("Seen", true)
            return { health = _G.crate:GetAttribute("Health"), label = _G.crate.Label.Value }"#),
        on(0, r#"
            local box = Instance.new("Model")
            box.Name = "Box"
            box.Parent = workspace
            workspace.Crate:SetAttribute("Health", 5)
            workspace.Crate.Label.Value = "old"
            workspace.Crate.Parent = box"#),
        on(1, r#"
            local crate = workspace.Box.Crate
            return { same = crate == _G.crate, health = crate:GetAttribute("Health"), seen = crate:GetAttribute("Seen"), label = crate.Label.Value }"#),
        on(0, "workspace.Box.Crate:Destroy()"),
        on(1, "return { gone = _G.crate.Parent == nil, left = #workspace.Box:GetChildren() }"),
    ]);
    let seen = values(&report);
    assert_eq!(seen[1], json!({ "health": 10, "label": "new" }));
    assert_eq!(seen[3], json!({ "same": true, "health": 5, "seen": true, "label": "old" }));
    assert_eq!(seen[5], json!({ "gone": true, "left": 0 }));
    assert!(count(&report, "changes_delivered") >= 3);
}

#[test]
fn remote_events_reach_their_targets_with_the_real_sender() {
    const FIRE: &str = "game:GetService(\"ReplicatedStorage\").Ping:FireServer(\"a\", nil, nil)";
    let report = play("events", 2, 2, vec![on(1, FIRE), on(2, FIRE), on(1, "return _G.log"), on(2, "return _G.log")]);
    let seen = values(&report);
    assert_eq!(seen[2], json!(["only:-1:1", "all:-1:3", "all:-2:3"]));
    assert_eq!(seen[3], json!(["all:-1:3", "only:-2:1", "all:-2:3"]));
    // 2 calls to the server, then 3 answers for each
    assert_eq!((count(&report, "delivered"), count(&report, "pending"), count(&report, "dropped")), (8, 0, 0));
}

#[test]
fn remote_functions_answer_the_caller_in_both_directions() {
    let report = play("functions", 2, 1, vec![
        on(1, r#"
            local double = game:GetService("ReplicatedStorage").Double
            local answers = {}
            for number = 1, 3 do
                task.spawn(function()
                    local userId, result = double:InvokeServer(number)
                    answers[number] = `{userId}:{result}`
                end)
            end
            task.wait(1)
            return answers"#),
        on(2, r#"
            local ok, message = pcall(function()
                return game:GetService("ReplicatedStorage").Double:InvokeServer(-1)
            end)
            return { ok = ok, told = string.find(message, "negative number", 1, true) ~= nil }"#),
        on(0, "return game:GetService(\"ReplicatedStorage\").Question:InvokeClient(p2, \"hi\")"),
    ]);
    // the server's own error is a problem of the game, so the run is read by hand
    assert_eq!(report["ok"], true, "{report:#}");
    assert_eq!(report["steps"][0]["value"], json!(["-1:2", "-1:4", "-1:6"]));
    assert_eq!(report["steps"][1]["value"], json!({ "ok": false, "told": true }));
    assert_eq!(report["steps"][2]["value"], "hi-2");
    // once: the client's end of the link logs it again, and that is not a fault of the link
    assert_eq!((&report["errors"][0]["world"], report["errors"].as_array().unwrap().len()), (&json!("server"), 1), "{report:#}");
}

#[test]
fn a_call_without_an_answer_ends_with_the_steps_timeout() {
    let mut steps = vec![on(0, "return game:GetService(\"ReplicatedStorage\").Question:InvokeClient(p1, \"never\")"), on(0, "return 1")];
    let Step::Run { timeout, .. } = &mut steps[0] else { unreachable!() };
    *timeout = 0.5;
    let report = play("timeout", 1, 0, steps);
    assert_eq!((&report["ok"], &report["failed_step"], &report["steps_skipped"]), (&json!(false), &json!(1), &json!(1)), "{report:#}");
    assert!(report["steps"][0]["why"].as_str().unwrap().contains("still running after 0.5 s"));
    assert_eq!(report["stopped"], "step 1 failed");
}

#[test]
fn latency_counts_frames_in_each_direction() {
    const TRIP: &str = r#"
        local frames = 0
        local connection = game:GetService("RunService").Heartbeat:Connect(function()
            frames += 1
        end)
        game:GetService("ReplicatedStorage").Echo:InvokeServer()
        connection:Disconnect()
        return frames"#;
    let trips = [0, 10].map(|latency| values(&play(&format!("latency-{latency}"), 1, latency, vec![on(1, TRIP)]))[0].as_u64().unwrap());
    assert!((1..=2).contains(&trips[0]), "{trips:?}");
    assert!((trips[0] + 19..=trips[0] + 21).contains(&trips[1]), "{trips:?}");
}

#[test]
fn what_is_still_queued_is_pending_and_never_delivered() {
    const FIRE: &str = "local pong = game:GetService(\"ReplicatedStorage\").Pong pong:FireAllClients(\"all\", 0) pong:FireClient(p1, \"one\", 0)";
    let early = play("pending", 2, 120, vec![on(0, FIRE)]);
    values(&early);
    assert_eq!(count(&early, "delivered"), 0);
    // FireAllClients is one message for each client
    assert_eq!(count(&early, "pending"), 3);
    assert_eq!(count(&early, "changes_delivered"), 0);
    let late = play("arrived", 2, 120, vec![on(0, FIRE), Step::Wait { asked: json!(2.5), frames: 150 }, on(1, "return _G.log"), on(2, "return _G.log")]);
    let seen = values(&late);
    assert_eq!((count(&late, "delivered"), count(&late, "pending")), (3, 0));
    assert_eq!((&seen[2], &seen[3]), (&json!(["all:0:0", "one:0:0"]), &json!(["all:0:0"])));
    assert_eq!(late["steps"][1]["wait"], 2.5);
}

#[test]
fn a_rally_at_latency_zero_takes_a_frame_for_each_round() {
    let report = play("rally", 2, 0, vec![
        on(0, r#"
            local rally = Instance.new("RemoteEvent")
            rally.Name = "Rally"
            rally.OnServerEvent:Connect(function(player, round)
                rally:FireClient(player, round + 1)
            end)
            rally.Parent = game:GetService("ReplicatedStorage")"#),
        on(1, r#"
            local rally = game:GetService("ReplicatedStorage"):WaitForChild("Rally")
            local frames, rounds = 0, 0
            game:GetService("RunService").Heartbeat:Connect(function()
                frames += 1
            end)
            rally.OnClientEvent:Connect(function(round)
                rounds = round
                rally:FireServer(round)
            end)
            rally:FireServer(0)
            task.wait(1)
            return { frames = frames, rounds = rounds }"#),
    ]);
    let seen = &values(&report)[1];
    let (frames, rounds) = (seen["frames"].as_u64().unwrap(), seen["rounds"].as_u64().unwrap());
    assert!(frames >= 59 && rounds.abs_diff(frames) <= 1, "{seen}");
}

#[test]
fn a_message_over_the_limit_ends_the_run_with_the_queues_error() {
    let report = play("limit", 1, 0, vec![
        on(1, "game:GetService(\"ReplicatedStorage\").Ping:FireServer(string.rep(\"x\", 17 * 1024 * 1024))"), on(0, "return 1"),
    ]);
    assert_eq!((&report["ok"], &report["failed_step"], &report["steps_skipped"]), (&json!(false), &json!(1), &json!(1)), "{report:#}");
    assert!(report["stopped"].as_str().unwrap().contains("from client 1 to the server"), "{report:#}");
    assert_eq!((count(&report, "delivered"), count(&report, "pending")), (0, 0));
}

#[test]
fn a_call_over_the_limit_ends_the_run_even_when_the_game_catches_it() {
    const REPLY: &str = "game:GetService(\"ReplicatedStorage\").Echo.OnServerInvoke = function() return string.rep(\"x\", 4096) end";
    let call = |text: &str| format!("return (pcall(function() return game:GetService(\"ReplicatedStorage\").Echo:InvokeServer({text}) end))");
    for (name, steps, part, undelivered) in [
        ("call", vec![on(0, "return 1"), on(1, &call("string.rep(\"x\", 4096)"))], "a message from client 1 to the server has more than 4096 bytes", json!(null)),
        // the call arrives and runs, but the same drain fails on its answer, so it does not count
        ("reply", vec![on(0, REPLY), on(1, &call("1"))], "a message from the server to client 1 has more than 4096 bytes", json!(1)),
    ] {
        let report = play_with(name, 1, 0, steps.into_iter().chain([on(0, "return 1")]).collect(), narrow());
        assert_eq!((&report["ok"], &report["failed_step"], &report["steps_skipped"]), (&json!(false), &json!(2), &json!(1)), "{report:#}");
        assert!(report["stopped"].as_str().unwrap().contains(part), "{report:#}");
        // the caller never hears of it, and nobody waits for the step's 5 s
        assert!(report["steps"][1].get("value").is_none() && report["time"]["played"].as_f64().unwrap() < 3.0, "{report:#}");
        assert_eq!((count(&report, "delivered"), count(&report, "pending"), &report["replication"]["undelivered"]), (0, 0, &undelivered), "{report:#}");
        assert!(report.get("errors").is_none(), "the link's own failure is not the game's: {report:#}");
    }
}

#[test]
fn every_frame_has_the_whole_budget_and_one_frame_has_no_more() {
    let fire = |frames: usize, times: usize, bytes: usize| format!(r#"
        local ping = game:GetService("ReplicatedStorage").Ping
        for _ = 1, {frames} do
            task.wait()
            for _ = 1, {times} do
                ping:FireServer(string.rep("x", {bytes}))
            end
        end"#);
    // More than half of a frame's bytes each time, and the server sends them back in a frame too.
    let report = play_with("budget", 1, 0, vec![on(1, &fire(6, 3, 3072))], narrow());
    values(&report);
    assert_eq!((count(&report, "delivered"), count(&report, "pending")), (6 * 3 * 3, 0), "{report:#}");

    for (name, times, bytes, part) in [("bytes", 8, 3072, "in one frame have more than 16384 bytes"), ("messages", 12, 1, "there are more than 8 messages from client 1 to the server")] {
        let report = play_with(name, 1, 0, vec![on(1, &fire(1, times, bytes)), on(0, "return 1")], narrow());
        assert_eq!((&report["ok"], &report["steps_skipped"]), (&json!(false), &json!(1)), "{report:#}");
        assert!(report["stopped"].as_str().unwrap().contains(part), "{report:#}");
        // those that did fit stay in the mailbox of the world that failed
        assert_eq!((count(&report, "delivered"), count(&report, "pending")), (0, 0), "{report:#}");
    }
}

#[test]
fn each_client_has_its_part_of_a_frame_and_one_whole_message_always_fits() {
    // "all", 0 and the text take 150 bytes besides its length
    let fire = |frames: usize, times: usize, bytes: usize| on(0, &format!(r#"
        local pong = game:GetService("ReplicatedStorage").Pong
        for _ = 1, {frames} do
            task.wait()
            for _ = 1, {times} do
                pong:FireAllClients("all", 0, string.rep("x", {}))
            end
        end"#, bytes - 150));
    // for the two clients together: half of it is less than a message
    let sources = || {
        let mut sources = narrow();
        sources.bridge = sources.bridge.replace("MAX_PENDING_BYTES = 16384", "MAX_PENDING_BYTES = 4096");
        assert!(sources.bridge.lines().any(|line| line == "local MAX_PENDING_BYTES = 4096"));
        sources
    };
    for (name, frames, times, bytes) in [("whole", 3, 1, 4096), ("halves", 3, 2, 2048)] {
        let report = play_with(name, 2, 0, vec![fire(frames, times, bytes)], sources());
        values(&report);
        assert_eq!((count(&report, "delivered"), count(&report, "pending")), (2 * (frames * times) as u64, 0), "{report:#}");
    }
    for (name, times, bytes, part) in [("over", 1, 4097, "has more than 4096 bytes"), ("together", 2, 2049, "in one frame have more than 4096 bytes")] {
        let report = play_with(name, 2, 0, vec![fire(1, times, bytes), on(0, "return 1")], sources());
        assert_eq!((&report["ok"], &report["steps_skipped"]), (&json!(false), &json!(1)), "{report:#}");
        let stopped = report["stopped"].as_str().unwrap();
        assert!(stopped.contains("from the server to client") && stopped.contains(part), "{report:#}");
        assert_eq!((count(&report, "delivered"), count(&report, "pending")), (0, 0), "{report:#}");
    }
}

#[test]
fn a_body_leaves_the_document_when_its_message_is_read() {
    session("read", 1, |mut session, _| {
        let now = session.now();
        let inbox = session.links[0].far.inbox;
        let (players, budget) = (&session.players, &session.budget);
        let world = &mut session.worlds[1];
        let shared = world.shared.clone();
        let post = |body: &str| {
            let mut model = shared.model.write();
            let doc = model.active_mut();
            let remote = doc.service("ReplicatedStorage").and_then(|storage| doc.find_child(storage, "Pong")).unwrap();
            let body = rbx_types::Attributes::new().with("Call", 0.0f64).with("Count", 1.0f64).with("Body", body.to_string());
            mailbox::put(doc, inbox, Letter { kind: mailbox::Kind::Event, remote, items: Vec::new(), body })
        };
        let holds = |message: Ref| matches!(shared.model.read().active().get_raw(message, "Attributes"), Some(Variant::Attributes(body)) if body.get("Body").is_some());

        // the drain ends at the second one, which cannot be read
        let messages = ["n", "?", "n"].map(post);
        assert!(messages.iter().all(|message| holds(*message)));
        let error = world.drain(1, VecDeque::new(), players, now, budget).err().map(|stop| stop.text()).unwrap_or_default();
        assert!(error.contains("a message could not be read"), "{error}");
        assert_eq!(messages.map(holds), [false, false, true]);
    });
}

#[test]
fn a_drain_counts_only_when_the_bridge_says_that_it_finished() {
    session("drain", 1, |mut session, _| {
        let now = session.now();
        let (players, budget) = (&session.players, &session.budget);
        let world = &mut session.worlds[1];
        passed(world.drain(1, VecDeque::new(), players, now, budget));
        passed(world.link(1, "_G.drain = _G.studioWorkflowReplication.drain", budget));
        for (body, timeout, part) in [
            ("task.wait()", 10.0, "did not finish its messages in the client 1 world"),
            // the engine stops the thread and answers as if it had only yielded
            ("while true do end", 0.05, "Script timeout"),
            // the bridge's own fault, in a thread that its drain does not wait for
            ("task.spawn(error, \"StudioWorkflowReplication: too much\", 0)", 10.0, "too much"),
            ("_G.drain() error(\"after the messages\")", 10.0, "after the messages"),
        ] {
            world.shared.settings.lock().script_timeout = 10.0;
            passed(world.link(1, &format!("_G.studioWorkflowReplication.drain = function() {body} end"), budget));
            world.shared.settings.lock().script_timeout = timeout;
            let error = world.drain(1, VecDeque::new(), players, now, budget).err().map(|stop| stop.text()).unwrap_or_default();
            assert!(error.contains(part), "{body}: {error}");
            world.log.fault = None;
        }
        // not known to be the link's: the run goes on, and the report has it
        world.shared.settings.lock().script_timeout = 10.0;
        passed(world.link(1, "_G.studioWorkflowReplication.drain = function() task.spawn(error, \"unexplained\", 0) end", budget));
        let errors = world.log.problems.errors;
        passed(world.drain(1, VecDeque::new(), players, now, budget));
        assert_eq!(world.log.problems.errors, errors + 1);
    });
}

#[test]
fn a_failure_reports_what_it_took_from_the_queue_and_did_not_deliver() {
    session("undelivered", 2, |mut session, request| {
        passed(session.worlds[1].link(1, "_G.studioWorkflowReplication.drain = function() error(\"broken link\") end", &session.budget));
        passed(session.worlds[2].run("task.spawn(error, \"another world\", 0)", &session.budget)).unwrap();
        passed(session.worlds[SERVER].run("game:GetService(\"ReplicatedStorage\").Pong:FireAllClients(\"all\", 0)", &session.budget)).unwrap();
        let stop = session.pass(1).err();
        let report = session.finish(request, Vec::new(), None, stop);
        assert!(report["ok"] == false && report["stopped"].as_str().unwrap().contains("broken link"), "{report:#}");
        // the first client's was not handled, and the second client's was never tried
        assert_eq!((count(&report, "delivered"), count(&report, "pending"), count(&report, "undelivered")), (0, 0, 2));
        let error = &report["errors"][0];
        assert_eq!((&error["world"], &error["message"]), (&json!("client 2"), &json!("another world")), "{report:#}");
    });
}

#[test]
fn one_deadline_covers_every_world_and_the_end() {
    let spent = || Clock::At(Duration::from_secs_f64(REAL_SECONDS - CLOSING_SECONDS));
    // no engine starts without time
    let request = Request { file: "memory.rbxl".into(), clients: 1, latency: 0, steps: Vec::new() };
    let error = simulate(&request, place(), Path::new("unused"), Budget { clock: spent(), ..Budget::new() }, Sources::default()).unwrap_err();
    assert_eq!(error, "real-time budget (100 s), waiting for the server world to start");

    session("deadline", 2, |mut session, request| {
        let frame = session.frame;
        session.budget.clock = spent();
        for world in &session.worlds[1..] {
            assert!(matches!(world.link(world.index, "return 1", &session.budget), Err(Stop::Budget(Some(_)))));
        }
        let stop = session.pass(5).err();
        assert!(matches!(stop, Some(Stop::Budget(None))) && session.frame == frame);
        // what was kept for the end is enough to stop every world
        let report = session.finish(request, Vec::new(), None, stop);
        assert_eq!((&report["ok"], &report["stopped"]), (&json!(false), &json!("real-time budget (100 s)")));
        assert!(report.get("not_stopped").is_none(), "{report:#}");
    });
}

#[test]
fn a_batch_takes_the_queues_room_once_for_all_clients() {
    let batch = |audience, bytes| vec![Change { audience, bytes, op: feed::Op::Leave { r: Ref::none(), destroyed: true } }];
    const PART: usize = transport::MAX_PENDING_BYTES / 16;
    let (mut transit, mut pending) = (Transit::new(8, 2).unwrap(), 0);
    for _ in 0..16 {
        share(&mut transit, &mut pending, 1, 8, batch(feed::Audience::All, PART)).unwrap();
    }
    assert_eq!((pending, transit.pending()), (128, 128));
    // full until every client's copy leaves
    let error = share(&mut transit, &mut pending, 2, 8, batch(feed::Audience::Only(8), PART)).unwrap_err();
    assert!(error.contains("no room for a message from the server to client 8"), "{error}");
    assert!(transit.drain(2).unwrap().is_empty());
    assert_eq!(transit.drain(3).unwrap().len(), 128);
    share(&mut transit, &mut pending, 3, 8, batch(feed::Audience::Only(8), PART)).unwrap();
    assert_eq!((pending, transit.pending()), (129, 1));
    // refused before any client has it
    let error = share(&mut transit, &mut pending, 3, 8, batch(feed::Audience::All, transport::MAX_MESSAGE_BYTES + 1)).unwrap_err();
    assert!(error.contains("the limit is"), "{error}");
    assert_eq!((pending, transit.pending()), (129, 1));
}

#[test]
fn every_vm_has_to_play_as_the_client_it_stands_for() {
    let mut doc = place();
    let players = doc.service("Players").unwrap();
    let [first, second] = [-1i64, -2].map(|user| doc.insert_builder(InstanceBuilder::new("Player").with_property("UserId", Variant::Int64(user)), players));
    let who = Player { name: "Player1".into(), user_id: -1 };
    assert!(identify(&doc, "VM 1", first, first, &who).is_ok());
    // the VM of another player, and the right VM for the wrong client
    assert!(identify(&doc, "VM 1", second, first, &who).is_err());
    assert!(identify(&doc, "VM 1", second, second, &who).unwrap_err().contains("VM 1 does not play as Player1 (-1)"));
}

#[test]
fn every_step_names_its_world_also_when_the_client_is_implied() {
    let implied = json!([{ "run": "return player.UserId" }, { "run": "return player.UserId", "on": "client" }, { "run": "return player.UserId", "on": "client", "as": 2 }, { "wait": 0 }]);
    let file = std::env::temp_dir().join(format!("studioworkflow-replication-actors-{}.rbxlx", std::process::id()));
    std::fs::write(&file, "<roblox version=\"4\"></roblox>").unwrap();
    let request = Request::parse(&json!({ "replication_v1": { "file": file, "replication": { "mode": "isolated", "clients": 2 }, "steps": implied } })).unwrap();
    let _ = std::fs::remove_file(&file);
    let report = play("actors", 2, 0, request.steps);
    let actors: Vec<Value> = report["steps"].as_array().unwrap().iter().map(|step| json!([step["i"], step["on"], step["as"], step["wait"]])).collect();
    assert_eq!(actors, vec![json!([1, "server", null, null]), json!([2, "client", 1, null]), json!([3, "client", 2, null]), json!([4, null, null, 0])]);
    assert_eq!(values(&report)[1..3], [json!(-1), json!(-2)]);
}

#[test]
fn values_and_instances_cross_two_worlds_and_come_back_equal() {
    let report = play("values", 1, 0, vec![on(1, r#"
        local echo = game:GetService("ReplicatedStorage").Echo
        local wrong = {}
        for index, value in {
            1.5, 1e300, math.huge, "text\0\255\n", "", true, false, Vector3.new(0.1, -2, 3e5), Vector2.new(1, 2.5),
            CFrame.new(1, 2, 3) * CFrame.Angles(0.3, 1, -2), Color3.fromRGB(1, 20, 255), UDim.new(0.5, 3), UDim2.new(0.1, 2, 0.3, 4),
            Enum.Material.Grass, BrickColor.new("Bright red"), NumberRange.new(1, 2), NumberSequence.new(0, 1), Rect.new(1, 2, 3, 4),
            ColorSequence.new(Color3.new(1, 0, 0), Color3.new(0, 1, 0)), Font.fromEnum(Enum.Font.Gotham), Vector2int16.new(-1, 2),
            Vector3int16.new(-1, 2, 3), Ray.new(Vector3.zero, Vector3.yAxis), Region3.new(Vector3.zero, Vector3.new(4, 8, 12)),
            PhysicalProperties.new(1, 0.5, 0.25, 2, 3), Faces.new(Enum.NormalId.Top, Enum.NormalId.Left), Axes.new(Enum.Axis.Y), workspace,
        } do
            local back = echo:InvokeServer(value)
            if typeof(back) ~= typeof(value) or tostring(back) ~= tostring(value) then
                table.insert(wrong, `{index}: {typeof(value)} {tostring(value)} came back as {typeof(back)} {tostring(back)}`)
            end
        end

        local mine = Instance.new("Folder")
        mine.Parent = workspace
        local packed = table.pack(echo:InvokeServer(1, mine, workspace.Baseplate, nil, "end", nil))
        local nested = echo:InvokeServer({ list = { 1, "two", { deep = true } }, part = workspace.Baseplate, empty = {} })
        local bytes = echo:InvokeServer(buffer.fromstring("\1\0\2"))
        local notNumber = echo:InvokeServer(0 / 0)
        return {
            wrong = wrong,
            count = packed.n,
            mine = packed[2] == nil,
            same = packed[3] == workspace.Baseplate and nested.part == workspace.Baseplate,
            tail = packed[5],
            deep = nested.list[3].deep and nested.list[2] == "two" and #nested.list == 3 and next(nested.empty) == nil,
            bytes = buffer.tostring(bytes) == "\1\0\2",
            notNumber = notNumber ~= notNumber,
        }"#),
        // the engine itself would cut a table with a hole on its way back
        on(1, "local mine = Instance.new(\"Folder\") mine.Parent = workspace game:GetService(\"ReplicatedStorage\").Echo:InvokeServer({ 1, mine, 3 })"),
        on(0, "return { _G.last[1], _G.last[2] == nil, _G.last[3] }"),
    ]);
    let seen = values(&report);
    assert_eq!(seen[0], json!({
        "wrong": [], "count": 6, "mine": true, "same": true, "tail": "end", "deep": true, "bytes": true, "notNumber": true
    }));
    assert_eq!(seen[2], json!([1, true, 3]));
}

#[test]
fn guis_belong_to_their_player_and_run_in_its_world_only() {
    const READ: &str = r#"
        local gui = p1 and p1:FindFirstChildOfClass("PlayerGui")
        return {
            runs = gui and gui:GetAttribute("Runs") or 0,
            screens = gui and #gui:GetChildren() or 0,
            mine = player:FindFirstChildOfClass("PlayerGui"):GetAttribute("Runs") or 0,
        }"#;
    let report = play("gui", 2, 0, vec![
        on(0, "local extra = Instance.new(\"ScreenGui\") extra.Name = \"Extra\" extra.Parent = p1.PlayerGui"), on(0, READ), on(1, READ), on(2, READ),
    ]);
    let seen = values(&report);
    assert_eq!(seen[1], json!({ "runs": 0, "screens": 2, "mine": 0 }));
    assert_eq!(seen[2], json!({ "runs": 1, "screens": 2, "mine": 1 }));
    assert_eq!(seen[3], json!({ "runs": 0, "screens": 0, "mine": 1 }));
}

#[test]
fn characters_are_the_same_instances_in_every_world() {
    const READ: &str = "return { p1.Character:GetDebugId(), p2.Character:GetDebugId(), tostring(p1.Character.Parent == workspace) }";
    let report = play("characters", 2, 0, vec![on(0, READ), on(1, READ), on(2, READ), on(0, "workspace.Baseplate.Position += Vector3.yAxis"), on(2, "return workspace.Baseplate.Position.Y")]);
    let seen = values(&report);
    assert_eq!(seen[0][2], "true");
    assert_eq!((&seen[1], &seen[2]), (&seen[0], &seen[0]));
    assert_eq!(seen[4], -7);
}

#[test]
fn a_failed_step_or_a_kick_ends_the_run_with_its_evidence() {
    let report = play("failed", 1, 0, vec![on(1, "error(\"boom\")"), on(0, "return 1")]);
    assert_eq!((&report["ok"], &report["failed_step"], &report["steps_skipped"]), (&json!(false), &json!(1), &json!(1)), "{report:#}");
    assert!(report["steps"][0]["why"].as_str().unwrap().contains("boom"));
    assert_eq!(count(&report, "worlds"), 2);

    let report = play("kicked", 2, 0, vec![on(0, "p2:Kick(\"bye\")"), on(0, "return 1")]);
    assert_eq!(report["ok"], false, "{report:#}");
    assert!(report["stopped"].as_str().unwrap().contains("Player2"));
    assert_eq!(report["kicked"][0]["message"], "bye");
}

#[test]
fn requests_for_replication_never_reach_the_shared_play() {
    let temp = std::env::temp_dir();
    for request in [json!({ "file": "a.rbxl", "replication": { "mode": "isolated", "clients": 2 }, "steps": [] }), json!({ "replication": null })] {
        assert!(wanted(&request));
        assert!(run(&request, &temp).unwrap_err().contains("only accepted inside replication_v1"));
    }
    assert!(wanted(&json!({ "replication_v1": null })) && run(&json!({ "replication_v1": null }), &temp).is_err());
    assert!(!wanted(&json!({ "file": "a.rbxl", "players": 2 })) && !wanted(&json!([])));
}

fn log(problems: &mut engine::Problems, kind: LogKind, text: String) {
    problems.record(&LogLine { seq: 1, time: 0.0, kind, source: "server".into(), text, location: None }, 0.0);
}

// a world that keeps `limit` groups and logged these, the warnings first and every line twice
fn logged(limit: usize, warnings: usize, errors: usize) -> engine::Problems {
    let mut problems = engine::Problems::new(limit);
    for (kind, groups) in [(LogKind::Warn, warnings), (LogKind::Error, errors)] {
        for line in 0..2 * groups {
            // numbers do not tell groups apart
            log(&mut problems, kind, format!("Main:1: {}", "x".repeat(1 + line / 2)));
        }
    }
    problems
}

fn described(server: &engine::Problems, client: &engine::Problems) -> Value {
    let mut out = Map::new();
    problems(&mut out, [("server".to_string(), server), ("client 1".to_string(), client)].into_iter());
    Value::Object(out)
}

#[test]
fn an_error_group_is_listed_or_in_one_count_of_those_cut() {
    for (cut, server, client, listed, more, unsampled) in [
        ("nothing", logged(30, 3, 5), logged(30, 0, 7), 12, json!(null), json!(null)),
        ("by the list", logged(30, 0, 10), logged(30, 0, 5), 12, json!(3), json!(null)),
        // a short list, so there is no `errors_more`
        ("by a world", logged(4, 4, 3), logged(4, 0, 2), 3, json!(null), json!([{ "world": "server", "groups": 2, "count": 4 }])),
        ("by both", logged(10, 0, 14), logged(10, 2, 9), 12, json!(6), json!([
            { "world": "server", "groups": 4, "count": 8 }, { "world": "client 1", "groups": 1, "count": 2 },
        ])),
    ] {
        let report = described(&server, &client);
        let errors = report["errors"].as_array().unwrap();
        assert!(errors.len() == listed && errors.iter().all(|error| error["count"] == 2), "{cut}: {report:#}");
        assert_eq!((&report["errors_more"], &report["errors_unsampled"]), (&more, &unsampled), "{cut}");
        let apart: u64 = unsampled.as_array().into_iter().flatten().filter_map(|world| world["groups"].as_u64()).sum();
        assert_eq!(listed as u64 + more.as_u64().unwrap_or(0) + apart, (server.distinct_errors() + client.distinct_errors()) as u64, "{cut}");
    }
    let quiet = described(&logged(4, 6, 0), &logged(4, 0, 0));
    assert!(["errors", "errors_more", "errors_unsampled"].iter().all(|key| quiet.get(key).is_none()), "{quiet:#}");
}

#[test]
fn errors_that_no_group_took_are_counted_without_a_guess_at_their_groups() {
    let mut server = logged(30, 0, 1);
    // over what the sampler compares, so it cannot tell whether these are the same
    for end in ["a", "b", "b"] {
        log(&mut server, LogKind::Error, "y".repeat(9000) + end);
    }
    let report = described(&server, &logged(30, 0, 0));
    assert_eq!(report["errors"].as_array().unwrap().len(), 1);
    assert_eq!(report["errors_unsampled"], json!([{ "world": "server", "groups": 0, "count": 3, "groups_is_lower_bound": true }]));
    assert!(report.get("errors_more").is_none());
}

#[test]
fn long_values_say_what_was_cut() {
    assert_eq!(shorten(json!({ "a": 1 })), json!({ "a": 1 }));
    let cut = shorten(json!("é".repeat(VALUE_CHARACTERS + 5)));
    assert!(cut.as_str().unwrap().ends_with("[5 more characters: return less]"));
}
