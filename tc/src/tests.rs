use crate::paths::{encode_segment, file_path, full_name, scripts};
use crate::protocol::split_utf8;
use kiu_core::{Doc, InstanceBuilder, Variant, WeakDom};

#[test]
fn segments_match_the_studio_plugin() {
    assert_eq!(encode_segment("Main"), "Main");
    assert_eq!(encode_segment(""), "%00");
    assert_eq!(encode_segment("a.b"), "a%2Eb");
    assert_eq!(encode_segment("x  "), "x%20%20");
    assert_eq!(encode_segment("con"), "%63on");
    assert_eq!(encode_segment("COM1"), "%43OM1");
    assert_eq!(encode_segment("com0"), "com0");
    assert_eq!(encode_segment("é"), "%C3%A9");
}

#[test]
fn script_paths_follow_class_and_run_context() {
    let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
    let root = dom.root_ref();
    let sss = dom.insert(root, InstanceBuilder::new("ServerScriptService").with_name("ServerScriptService"));
    let rs = dom.insert(root, InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"));
    let ignored = dom.insert(root, InstanceBuilder::new("Folder").with_name("Elsewhere"));
    dom.insert(ignored, InstanceBuilder::new("Script").with_name("Hidden").with_property("Source", Variant::String(String::new())));
    let main = dom.insert(sss, InstanceBuilder::new("Script").with_name("Main").with_property("Source", Variant::String("print(1)".into())));
    let a = dom.insert(rs, InstanceBuilder::new("ModuleScript").with_name("Util").with_property("Source", Variant::String(String::new())));
    let b = dom.insert(rs, InstanceBuilder::new("ModuleScript").with_name("Util").with_property("Source", Variant::String(String::new())));
    let doc = Doc::new(dom);

    assert_eq!(scripts(&doc).len(), 3);
    assert_eq!(file_path(&doc, main), ("ServerScriptService/Main.legacy.luau".into(), false));
    assert_eq!(file_path(&doc, a), ("ReplicatedStorage/Util~1.luau".into(), true));
    assert_eq!(file_path(&doc, b), ("ReplicatedStorage/Util~2.luau".into(), true));
    assert_eq!(full_name(&doc, main), "ServerScriptService.Main");
}

#[test]
fn a_file_name_gives_back_the_script_it_names() {
    use crate::paths::{decode_segment, script_kind};
    for name in ["Main", "", "a.b", "x  ", "con", "COM1", "é", "a~b", "100%"] {
        assert_eq!(decode_segment(&encode_segment(name)).as_deref(), Some(name), "{name:?}");
    }
    // ordinals name siblings, and anything the plugin would not write is rejected
    for segment in ["Util~1", "%zz", "a%2eb", "a%", "con", "a.b", ""] {
        assert_eq!(decode_segment(segment), None, "{segment:?}");
    }
    assert_eq!(script_kind("luau"), Some(("ModuleScript", None)));
    assert_eq!(script_kind("local.luau"), Some(("LocalScript", None)));
    assert_eq!(script_kind("client.luau"), Some(("Script", Some(2))));
    assert_eq!(script_kind("txt.luau"), None);
}

fn script_files(name: &str, files: &[(&str, &str)]) -> std::path::PathBuf {
    let folder = std::env::temp_dir().join(format!("studioworkflow-overlay-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&folder);
    std::fs::create_dir_all(&folder).unwrap();
    for (file, text) in files {
        let path = folder.join(file);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text).unwrap();
    }
    folder
}

fn module(name: &str, source: &str) -> InstanceBuilder {
    InstanceBuilder::new("ModuleScript").with_name(name).with_property("Source", Variant::String(source.into()))
}

fn source_of(doc: &Doc, path: &str) -> Option<String> {
    match doc.get_prop(doc.resolve(path)?, "Source") {
        Some(Variant::String(text)) => Some(text),
        _ => None,
    }
}

#[test]
fn local_script_files_play_over_the_scripts_of_a_place() {
    let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
    let root = dom.root_ref();
    let sss = dom.insert(root, InstanceBuilder::new("ServerScriptService").with_name("ServerScriptService"));
    let rs = dom.insert(root, InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"));
    dom.insert(sss, InstanceBuilder::new("Script").with_name("Main").with_property("Source", Variant::String("print(1)".into())));
    dom.insert(rs, module("Util", "return 1"));
    dom.insert(rs, module("Gone", "return 'deleted since'"));
    let first = dom.insert(rs, module("Twin", "return 'a'"));
    dom.insert(rs, module("Twin", "return 'b'"));
    let mut doc = Doc::new(dom);
    let folder = script_files(
        "apply",
        &[
            ("ServerScriptService/Main.legacy.luau", "print(2)"),
            ("ReplicatedStorage/Util.luau", "return 1"),
            ("ReplicatedStorage/Twin~1.luau", "return 'edited'"),
            ("ReplicatedStorage/Twin~2.luau", "return 'b'"),
            ("ReplicatedStorage/New.luau", "return 'new'"),
            ("ReplicatedStorage/New/Child.client.luau", "print('child')"),
            ("ReplicatedStorage/Absent/Deep.luau", "return 0"),
            ("Elsewhere/Stray.luau", "return 0"),
            ("ReplicatedStorage/notes.txt", "not a script"),
        ],
    );

    let applied = crate::overlay::apply(&mut doc, &folder).unwrap();
    let _ = std::fs::remove_dir_all(&folder);

    assert_eq!(applied.changed, ["ServerScriptService/Main.legacy.luau"]);
    assert_eq!(applied.created, ["ReplicatedStorage/New.luau", "ReplicatedStorage/New/Child.client.luau"]);
    assert_eq!(applied.same, 2, "Util and the second Twin");
    assert_eq!(applied.only_in_place, ["ReplicatedStorage/Gone.luau"]);
    let skipped = applied.skipped.join("\n");
    assert_eq!(applied.skipped.len(), 3, "{skipped}");
    assert!(skipped.contains("Elsewhere/Stray.luau is under Elsewhere, where scripts are not files"), "{skipped}");
    assert!(skipped.contains("ReplicatedStorage/Absent/Deep.luau is new and its parent Absent is not in this version"), "{skipped}");
    assert!(skipped.contains("ReplicatedStorage/Twin~1.luau differs, but siblings share a name"), "{skipped}");

    assert_eq!(source_of(&doc, "ServerScriptService.Main").as_deref(), Some("print(2)"));
    assert_eq!(source_of(&doc, "ReplicatedStorage.Gone").as_deref(), Some("return 'deleted since'"));
    assert_eq!(doc.get_prop(first, "Source"), Some(Variant::String("return 'a'".into())), "a file that cannot be told from its twin changes nothing");
    assert_eq!(source_of(&doc, "ReplicatedStorage.New").as_deref(), Some("return 'new'"));
    let child = doc.resolve("ReplicatedStorage.New.Child").unwrap();
    assert_eq!(doc.class_of(child).map(|class| class.to_string()).as_deref(), Some("Script"));
    assert_eq!(file_path(&doc, child).0, "ReplicatedStorage/New/Child.client.luau");

    let report = applied.report();
    assert_eq!(report["changed"], serde_json::json!(["ServerScriptService/Main.legacy.luau"]), "{report}");
    assert_eq!((&report["same"], report.get("note")), (&serde_json::json!(2), None), "{report}");
}

#[test]
fn a_file_whose_letter_case_is_older_than_the_script_is_still_its_file() {
    let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
    let root = dom.root_ref();
    let rs = dom.insert(root, InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"));
    dom.insert(rs, module("Main", "return 1"));
    dom.insert(rs, module("Same", "return 3"));
    let mut doc = Doc::new(dom);
    let folder = script_files("case", &[("ReplicatedStorage/main.luau", "return 2"), ("ReplicatedStorage/Same.luau", "return 3")]);

    let applied = crate::overlay::apply(&mut doc, &folder).unwrap();
    assert_eq!((applied.changed.as_slice(), applied.created.len(), applied.same), (["ReplicatedStorage/Main.luau".to_string()].as_slice(), 0, 1));
    assert_eq!(source_of(&doc, "ReplicatedStorage.Main").as_deref(), Some("return 2"));

    let again = crate::overlay::apply(&mut doc, &folder).unwrap();
    let _ = std::fs::remove_dir_all(&folder);
    let report = again.report();
    assert_eq!(report, serde_json::json!({ "changed": [], "same": 2, "note": "no local script differs from this version of the place" }));

    let many = crate::overlay::Overlay { changed: (0..25).map(|n| format!("S/{n}.luau")).collect(), ..Default::default() };
    let listed = many.report()["changed"].as_array().unwrap().clone();
    assert_eq!((listed.len(), listed.last().unwrap()), (21, &serde_json::json!("+5 more")));
}

#[test]
fn chunks_split_on_character_boundaries() {
    let text = "aé".repeat(10);
    let pieces = split_utf8(&text, 4);
    assert_eq!(pieces.concat(), text);
    assert!(pieces.iter().all(|p| p.len() <= 4));
}

// --- engine::run_edit ---

mod luau {
    use crate::engine::{run_edit, split_place, wrap};
    use kiu_core::{Doc, InstanceBuilder, Ref, Variant, io};
    use kiu_net::model::LiveModel;
    use kiu_net::sync::{LiveOp, marks_from_events, plan};
    use serde_json::json;
    use std::time::Duration;

    fn place() -> (Doc, Ref, Ref, Ref) {
        let mut doc = Doc::new(io::new_place(false));
        let workspace = doc.resolve("Workspace").unwrap();
        let service = doc.resolve("ServerScriptService").unwrap();
        let door = doc.insert_builder(InstanceBuilder::new("Part").with_name("Door").with_property("Transparency", Variant::Float32(0.0)), workspace);
        let old = doc.insert_builder(InstanceBuilder::new("Folder").with_name("Old"), workspace);
        let script = doc.insert_builder(
            InstanceBuilder::new("Script").with_name("Main").with_property("Source", Variant::String("print(1)".into())).with_property("ScriptGuid", Variant::String("{0}".into())),
            service,
        );
        doc.commit("setup");
        doc.record_bridge = true;
        (doc, door, old, script)
    }

    fn run(doc: Doc, code: &str, seconds: f64) -> (Doc, serde_json::Value) {
        run_edit(doc, code, Duration::from_secs_f64(seconds))
    }

    #[test]
    fn edits_become_bridge_events_and_one_undo_step() {
        let (doc, door, old, script) = place();
        // the server knows every instance, as after a join
        let mut model = LiveModel::new();
        let mut known: Vec<Ref> = vec![doc.root()];
        known.extend(doc.descendants(doc.root()));
        for (index, r) in known.iter().enumerate() {
            model.bind_local(index as u64 + 1, *r);
        }
        let code = "print(\"hello\", 1 + 1)\nwarn(\"careful\")\nworkspace.Door.Transparency = 0.5\nlocal folder = Instance.new(\"Folder\")\nfolder.Name = \"Made\"\nfolder.Parent = workspace\nworkspace.Old:Destroy()\ngame.ServerScriptService.Main.Source = \"print(2)\"\nreturn { made = folder, n = 3 }";
        let (mut doc, report) = run(doc, code, 5.0);
        assert_eq!(report["ok"], json!(true), "{report}");
        assert_eq!(report["value"], json!({ "made": "Workspace.Made", "n": 3 }));
        let output = report["output"].as_array().unwrap();
        assert!(output.contains(&json!({ "level": "output", "text": "hello 2" })), "{report}");
        assert!(output.contains(&json!({ "level": "warning", "text": "careful" })), "{report}");
        assert!(!report.to_string().contains("\\u0001"), "the result marker stays out of the output");

        // same planning as LiveSession::push_local, one op per change
        let mut next = 1000;
        let ops = plan(&doc, &mut model, &marks_from_events(&doc.bridge_events), &mut || {
            next += 1;
            Ok(next)
        })
        .ops;
        assert!(ops.iter().any(|op| matches!(op, LiveOp::Property { reference, name, .. } if *reference == door && name == "Transparency")), "{ops:?}");
        assert!(ops.iter().any(|op| matches!(op, LiveOp::Create { class, .. } if class == "Folder")), "{ops:?}");
        assert!(ops.iter().any(|op| matches!(op, LiveOp::Delete { reference, .. } if *reference == old)), "{ops:?}");
        assert!(ops.iter().any(|op| matches!(op, LiveOp::Source { text, .. } if text == "print(2)")), "{ops:?}");

        doc.bridge_events.clear();
        doc.commit("luau");
        assert!(doc.undo().is_some());
        assert_eq!(doc.get_prop(door, "Transparency"), Some(Variant::Float32(0.0)));
        assert!(doc.is_in_tree(old));
        assert_eq!(doc.get_prop(script, "Source"), Some(Variant::String("print(1)".into())));
        let workspace = doc.resolve("Workspace").unwrap();
        assert!(doc.children_of(workspace).iter().all(|c| doc.name_of(*c) != "Made"));
        assert!(!doc.bridge_events.is_empty(), "the undo replicates too");
        assert_eq!(doc.undo_label(), Some("setup"));
    }

    #[test]
    fn reads_send_nothing() {
        let (doc, ..) = place();
        let (doc, report) = run(doc, "return #workspace:GetChildren(), workspace.Door.Name", 5.0);
        assert_eq!(report["value"], json!([2, "Door"]), "{report}");
        assert!(doc.bridge_events.is_empty(), "{:?}", doc.bridge_events);
        assert!(doc.events.is_empty());
        let (_, report) = run(doc, "workspace.Door.Name", 5.0);
        assert_eq!(report["value"], json!("Door"), "a lone expression returns its value");
    }

    #[test]
    fn errors_report_the_callers_line() {
        let (doc, ..) = place();
        let (doc, report) = run(doc, "local x = 1\nerror(\"boom\")", 5.0);
        assert_eq!(report["ok"], json!(false));
        assert_eq!(report["error"]["line"], json!(2), "{report}");
        assert!(report["error"]["message"].as_str().unwrap().contains("boom"));
        let (_, report) = run(doc, "local = 1", 5.0);
        assert_eq!(report["ok"], json!(false));
        assert_eq!(report["error"]["line"], json!(1), "{report}");
    }

    #[test]
    fn yields_finish_and_endless_code_is_stopped() {
        let (doc, ..) = place();
        let (doc, report) = run(doc, "task.wait(0.1)\nreturn 5", 5.0);
        assert_eq!(report["value"], json!(5), "{report}");
        let started = std::time::Instant::now();
        let (doc, report) = run(doc, "while true do end", 1.0);
        assert_eq!(report["ok"], json!(false), "{report}");
        assert!(started.elapsed() < Duration::from_secs(8));
        let (doc, report) = run(doc, "while true do task.wait() workspace.Door.Transparency += 0.001 end", 0.6);
        assert_eq!(report["timed_out"], json!(true), "{report}");
        let events = doc.bridge_events.len();
        std::thread::park_timeout(Duration::from_millis(300));
        assert_eq!(doc.bridge_events.len(), events);
    }

    #[test]
    fn wrapped_code_keeps_line_numbers_and_places_split() {
        assert_eq!(wrap("a\nb\nc").code.lines().count(), 4);
        assert_eq!(split_place("live_luau:12: boom: x"), (Some("live_luau".into()), Some(12), "boom: x".into()));
        assert_eq!(split_place("ServerScriptService.Main:3: attempt to index nil"), (Some("ServerScriptService.Main".into()), Some(3), "attempt to index nil".into()));
        assert_eq!(split_place("plain message"), (None, None, "plain message".into()));
        let offer = "Failed to load Roblox offer Product:1234567890: HttpError: Aborted";
        assert_eq!(split_place(offer), (None, None, offer.into()));
        assert_eq!(split_place("Could not buy Product:42: no stock"), (None, None, "Could not buy Product:42: no stock".into()));
        assert_eq!(split_place("Players.Ana.PlayerScripts.Shop:42: no stock"), (Some("Players.Ana.PlayerScripts.Shop".into()), Some(42), "no stock".into()));
    }

    // cargo test --release -- --ignored large_place (one run on 20 000 parts)
    #[test]
    #[ignore]
    fn large_place() {
        let (mut doc, ..) = place();
        let workspace = doc.resolve("Workspace").unwrap();
        for index in 0..20_000 {
            doc.insert_builder(InstanceBuilder::new("Part").with_name(format!("P{index}")), workspace);
        }
        doc.bridge_events.clear();
        let started = std::time::Instant::now();
        let (doc, report) = run(doc, "local n = 0 for _, p in workspace:GetChildren() do if p:IsA(\"BasePart\") then n += 1 end end return n", 10.0);
        println!("run on 20k parts: {:?} {report}", started.elapsed());
        let started = std::time::Instant::now();
        let copy = crate::engine::scratch_copy(&doc);
        println!("scratch copy: {:?} ({} instances)", started.elapsed(), copy.dom.descendants().count());
    }

    #[test]
    fn allowed_http_refuses_local_and_private_addresses() {
        use crate::engine::{public_ip, vet_url};
        use kiu_engine::online::NetError;
        for refused in [
            "127.0.0.1", "127.8.9.1", "10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.0.10", "169.254.169.254", "0.0.0.0",
            "0.1.2.3", "100.64.0.1", "100.127.255.254", "224.0.0.1", "255.255.255.255", "192.0.0.8", "198.18.0.1", "240.0.0.1",
            "192.0.2.1", "::1", "::", "fc00::1", "fd12:3456::1", "fe80::1", "fec0::1", "ff02::1", "::ffff:127.0.0.1",
            "::ffff:10.0.0.1", "64:ff9b::a9fe:a9fe", "::7f00:1", "2001:db8::1",
        ] {
            assert!(!public_ip(refused.parse().unwrap()), "{refused} must be refused");
        }
        for allowed in ["8.8.8.8", "1.1.1.1", "100.128.0.1", "172.32.0.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"] {
            assert!(public_ip(allowed.parse().unwrap()), "{allowed} is public");
        }
        for url in [
            "http://localhost:8080/", "http://LOCALHOST./x", "http://api.localhost/", "http://127.0.0.1:52000/health", "http://[::1]/",
            "http://169.254.169.254/latest/meta-data", "http://10.0.0.5/", "https://www.roblox.com/", "http://[::ffff:192.168.1.1]/",
        ] {
            assert_eq!(vet_url(url).err(), Some(NetError::Refused), "{url}");
        }
        assert_eq!(vet_url("ftp://example.com/").err(), Some(NetError::InvalidUrl));
        assert_eq!(vet_url("not a url").err(), Some(NetError::InvalidUrl));
        let (host, addresses) = vet_url("https://8.8.8.8./dns").unwrap();
        assert_eq!((host.as_str(), addresses[0].port()), ("8.8.8.8", 443));
    }
}

// --- script records (paths::Layout, Observer::changes) ---

#[test]
fn layout_matches_records_worked_out_from_scratch() {
    use crate::paths::{Layout, metadata};
    use kiu_core::Ref;
    use rbx_types::{ContentId, Enum};

    fn check(doc: &Doc, layout: &Layout) {
        assert_eq!(layout.scripts.iter().map(|p| p.r).collect::<Vec<Ref>>(), scripts(doc));
        for placed in &layout.scripts {
            let (path, ambiguous) = file_path(doc, placed.r);
            assert_eq!(placed.record(doc, "id"), (path, metadata(doc, placed.r, "id", ambiguous)));
            assert_eq!(placed.full_name, full_name(doc, placed.r));
        }
    }
    fn add(doc: &mut Doc, class: &str, name: &str, parent: Ref) -> Ref {
        let mut builder = InstanceBuilder::new(class).with_name(name);
        if crate::paths::is_script(class) {
            builder = builder.with_property("Source", Variant::String(format!("-- {name}")));
        }
        doc.insert_builder(builder, parent)
    }

    let mut doc = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
    let root = doc.root();
    let sss = add(&mut doc, "ServerScriptService", "ServerScriptService", root);
    let rs = add(&mut doc, "ReplicatedStorage", "ReplicatedStorage", root);
    let ws = add(&mut doc, "Workspace", "Workspace", root);
    let elsewhere = add(&mut doc, "Folder", "Elsewhere", root);
    add(&mut doc, "Script", "Hidden", elsewhere);
    let main = add(&mut doc, "Script", "Main", sss);
    let package = add(&mut doc, "Folder", "Pkg", sss);
    let link = add(&mut doc, "PackageLink", "PackageLink", package);
    doc.set_prop(link, "PackageId", Some(Variant::ContentId(ContentId::from("rbxassetid://123"))));
    let lib = add(&mut doc, "ModuleScript", "Lib", package);
    let inner = add(&mut doc, "ModuleScript", "Inner", lib);
    add(&mut doc, "Configuration", "Settings", lib);
    add(&mut doc, "Folder", "Sub", lib);
    add(&mut doc, "ModuleScript", "Util", rs);
    let util = add(&mut doc, "ModuleScript", "Util", rs);
    let odd = add(&mut doc, "Folder", "a.b", rs);
    add(&mut doc, "LocalScript", "con", odd);
    let mut models = Vec::new();
    for _ in 0..2 {
        let model = add(&mut doc, "Model", "M", ws);
        add(&mut doc, "Script", "S", model);
        add(&mut doc, "Part", "Handle", model);
        models.push(model);
    }
    for _ in 0..3 {
        add(&mut doc, "Part", "Loose", ws);
    }

    let (first_model, second_model) = (models[0], models[1]);
    let mut layout = Layout::default();
    assert!(layout.refresh(&doc));
    assert!(!layout.refresh(&doc), "an unchanged tree is not walked again");
    assert_eq!(layout.scripts.len(), 8);
    check(&doc, &layout);

    doc.set_prop(main, "RunContext", Some(Variant::Enum(Enum::from_u32(2))));
    doc.set_prop(main, "Disabled", Some(Variant::Bool(true)));
    doc.set_prop(link, "PackageId", Some(Variant::ContentId(ContentId::from("rbxassetid://456"))));
    assert!(!layout.refresh(&doc));
    check(&doc, &layout);
    assert!(layout.scripts.iter().find(|p| p.r == main).unwrap().record(&doc, "id").0.ends_with("Main.client.luau"));

    let changes: Vec<Box<dyn Fn(&mut Doc)>> = vec![
        Box::new(move |doc| doc.set_name(util, "Other")),
        Box::new(move |doc| doc.set_name(util, "Util")),
        Box::new(move |doc| assert!(doc.set_parent(inner, rs))),
        Box::new(move |doc| doc.destroy(link)),
        Box::new(move |doc| doc.set_name(second_model, "N")),
        Box::new(move |doc| {
            let link = add(doc, "PackageLink", "PackageLink", first_model);
            doc.set_prop(link, "PackageId", Some(Variant::ContentId(ContentId::from("rbxassetid://789"))));
        }),
        Box::new(move |doc| {
            add(doc, "Script", "Late", ws);
        }),
        Box::new(move |doc| doc.set_name(ws, "Renamed")),
    ];
    for change in changes {
        change(&mut doc);
        assert!(layout.refresh(&doc));
        check(&doc, &layout);
    }
    assert_eq!(layout.scripts.len(), 6, "scripts under a renamed service are no longer watched");
}

mod observer {
    use crate::protocol::Bridge;
    use crate::{Observer, Session};
    use kiu_core::{Doc, InstanceBuilder, WeakDom};
    use kiu_net::client::Client;
    use kiu_net::drafts::DraftStore;
    use kiu_net::live::{LiveEdit, LiveEvent, LiveSession, Mode};
    use kiu_net::replicator::{PropValue as P, RepOp};
    use serde_json::{Value, json};
    use std::collections::HashMap;
    use std::io::{BufRead, BufReader, Read, Write};
    use std::sync::mpsc::{Receiver, SyncSender};
    use std::sync::{Arc, Mutex};
    use std::time::{Duration, Instant};

    fn new(id: u64, class: &str, parent: u64, props: Vec<(&str, P)>) -> RepOp {
        RepOp::NewInstance { id, class: class.into(), parent: Some(parent), props: props.into_iter().map(|(k, v)| (k.into(), v)).collect() }
    }

    fn named(id: u64, class: &str, parent: u64, name: &str) -> RepOp {
        new(id, class, parent, vec![("Name", P::String(name.into()))])
    }

    fn script(id: u64, class: &str, parent: u64, name: &str, source: &str) -> RepOp {
        new(id, class, parent, vec![("Name", P::String(name.into())), ("Source", P::String(source.into()))])
    }

    // mock server ids: Workspace 13, ServerScriptService 14, ReplicatedStorage 15, collaborator's Player 17
    struct Live {
        session: Session,
        server: SyncSender<LiveEvent>,
        edits: Option<Receiver<LiveEdit>>,
        // keep last: fields drop in order and the session's DraftStore still writes here on drop
        root: TempRoot,
    }

    struct TempRoot(std::path::PathBuf);

    impl std::ops::Deref for TempRoot {
        type Target = std::path::Path;

        fn deref(&self) -> &std::path::Path {
            &self.0
        }
    }

    impl Drop for TempRoot {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn live(tag: &str, place: Vec<RepOp>) -> Live {
        let root = std::env::temp_dir().join(format!("studioworkflow-tc-test-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let (session, server, edits) = LiveSession::mock(Mode::Edit, 9);
        let mut client = Client::with_session(session, 10, 20, "Test".into(), DraftStore::new(root.clone()));
        server.send(LiveEvent::Identity(77)).unwrap();
        let mut ops = vec![
            named(13, "Workspace", 1, "Workspace"),
            named(14, "ServerScriptService", 1, "ServerScriptService"),
            named(15, "ReplicatedStorage", 1, "ReplicatedStorage"),
            named(16, "Players", 1, "Players"),
            new(17, "Player", 16, vec![("Name", P::String("peer".into())), ("UserId", P::Int(78))]),
        ];
        ops.extend(place);
        server.send(LiveEvent::Batch(ops)).unwrap();
        server.send(LiveEvent::Ready).unwrap();
        let mut scratch = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        assert!(client.poll(&mut scratch, Duration::from_secs(60)).ready);
        let mut doc = Doc::new(client.take_ready_dom().unwrap());
        doc.record_bridge = true;
        Live { session: Session { client, doc }, server, edits: Some(edits), root: TempRoot(root) }
    }

    impl Live {
        fn remote(&mut self, ops: Vec<RepOp>) {
            let version = self.session.doc.version;
            self.server.send(LiveEvent::Batch(ops)).unwrap();
            assert!(self.session.pump(Duration::from_secs(5)).is_none());
            assert!(self.session.doc.version > version, "the change reached the document");
        }

        // echo every committed Source back, as Team Create does to confirm a write
        fn confirm_commits(&mut self) {
            let (edits, server) = (self.edits.take().unwrap(), self.server.clone());
            std::thread::spawn(move || {
                for edit in edits {
                    if let LiveEdit::Property { id, name, value, .. } = edit {
                        if name == "Source" {
                            let _ = server.send(LiveEvent::Batch(vec![RepOp::ChangeProperty { id, name, value }]));
                        }
                    }
                }
            });
        }
    }

    // acks everything, records requests, hands out queued ops on /heartbeat
    struct MockBridge {
        port: u16,
        // (endpoint, X-Studio-Workflow-Key, body)
        requests: Arc<Mutex<Vec<(String, String, Value)>>>,
        operations: Arc<Mutex<Vec<Value>>>,
    }

    impl MockBridge {
        fn start() -> MockBridge {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            let (requests, operations) = (Arc::new(Mutex::new(Vec::new())), Arc::new(Mutex::new(Vec::new())));
            let (kept, queued) = (requests.clone(), operations.clone());
            std::thread::spawn(move || {
                for mut stream in listener.incoming().flatten() {
                    let mut reader = BufReader::new(stream.try_clone().unwrap());
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    let endpoint = line.split_whitespace().nth(1).unwrap_or_default().to_string();
                    let (mut length, mut key) = (0, String::new());
                    loop {
                        let mut header = String::new();
                        if reader.read_line(&mut header).unwrap_or(0) == 0 || header == "\r\n" {
                            break;
                        }
                        if let Some((name, value)) = header.split_once(':') {
                            match name.trim().to_ascii_lowercase().as_str() {
                                "content-length" => length = value.trim().parse().unwrap(),
                                "x-studio-workflow-key" => key = value.trim().to_string(),
                                _ => {}
                            }
                        }
                    }
                    let mut body = vec![0; length];
                    reader.read_exact(&mut body).unwrap();
                    let reply = match endpoint.as_str() {
                        "/heartbeat" => json!({ "ok": true, "operations": std::mem::take(&mut *queued.lock().unwrap()) }),
                        _ => json!({ "ok": true }),
                    };
                    kept.lock().unwrap().push((endpoint, key, serde_json::from_slice(&body).unwrap()));
                    let text = reply.to_string();
                    let _ = write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len());
                }
            });
            MockBridge { port, requests, operations }
        }

        fn take(&self) -> Vec<(String, String, Value)> {
            std::mem::take(&mut *self.requests.lock().unwrap())
        }

        fn endpoints(requests: &[(String, String, Value)]) -> Vec<&str> {
            requests.iter().map(|(endpoint, ..)| endpoint.as_str()).collect()
        }
    }

    fn observer(port: u16) -> Observer {
        Observer {
            bridge: Bridge::new(port, "key".into(), 20, "test".into()),
            identities: HashMap::new(),
            by_identity: HashMap::new(),
            next_identity: 0,
            session_tag: "test".into(),
            sent: HashMap::new(),
            layout: Default::default(),
            initialized: false,
            scanned_version: None,
            last_heartbeat: Instant::now(),
            pause_until: None,
            read_only: false,
        }
    }

    // (deleted, changed) paths
    fn sync(observer: &mut Observer, session: &Session) -> (Vec<String>, Vec<String>) {
        let (mut deleted, changed) = observer.changes(session);
        for path in &deleted {
            observer.sent.remove(path);
        }
        let mut paths: Vec<String> = changed.iter().map(|r| r["path"].as_str().unwrap().to_string()).collect();
        for record in changed {
            observer.acknowledge(record);
        }
        deleted.sort();
        paths.sort();
        (deleted, paths)
    }

    fn paths(list: &[&str]) -> Vec<String> {
        let mut paths: Vec<String> = list.iter().map(|p| p.to_string()).collect();
        paths.sort();
        paths
    }

    #[test]
    fn only_what_changed_in_team_create_is_sent() {
        let mut live = live(
            "changes",
            vec![
                named(100, "Folder", 14, "Systems"),
                script(101, "Script", 100, "Main", "print(1)"),
                script(102, "Script", 100, "Other", "print('other')"),
                script(103, "ModuleScript", 15, "Util", "return {}"),
                named(104, "Part", 13, "Door"),
            ],
        );
        let mut observer = observer(1);
        let main = "ServerScriptService/Systems/Main.legacy.luau";
        let other = "ServerScriptService/Systems/Other.legacy.luau";
        assert_eq!(sync(&mut observer, &live.session), (vec![], paths(&[main, other, "ReplicatedStorage/Util.luau"])));
        assert_eq!(sync(&mut observer, &live.session), (vec![], vec![]));
        assert_eq!(observer.sent[main].0, "print(1)");

        live.remote(vec![
            RepOp::ChangeProperty { id: 17, name: "CloudEditPlayerActive".into(), value: P::Bool(false) },
            RepOp::ChangeProperty { id: 104, name: "Transparency".into(), value: P::Float32(0.5) },
        ]);
        assert!(!observer.layout.refresh(&live.session.doc));
        assert_eq!(sync(&mut observer, &live.session), (vec![], vec![]));

        live.remote(vec![RepOp::ChangeProperty { id: 101, name: "Source".into(), value: P::String("print(2)".into()) }]);
        assert_eq!(sync(&mut observer, &live.session), (vec![], paths(&[main])));
        assert_eq!(observer.sent[main].0, "print(2)");

        live.remote(vec![RepOp::ChangeProperty { id: 100, name: "Name".into(), value: P::String("Core".into()) }]);
        let (core_main, core_other) = ("ServerScriptService/Core/Main.legacy.luau", "ServerScriptService/Core/Other.legacy.luau");
        assert_eq!(sync(&mut observer, &live.session), (paths(&[main, other]), paths(&[core_main, core_other])));

        live.remote(vec![RepOp::Reparent { id: 103, parent: 100 }]);
        assert_eq!(sync(&mut observer, &live.session), (paths(&["ReplicatedStorage/Util.luau"]), paths(&["ServerScriptService/Core/Util.luau"])));

        live.remote(vec![script(105, "Script", 100, "Main", "print('twin')")]);
        let (first, second) = ("ServerScriptService/Core/Main~1.legacy.luau", "ServerScriptService/Core/Main~2.legacy.luau");
        assert_eq!(sync(&mut observer, &live.session), (paths(&[core_main]), paths(&[first, second])));
        assert_eq!(observer.sent[first].1["ambiguous"], serde_json::json!(true));

        live.remote(vec![RepOp::DeleteInstance { id: 102 }, RepOp::DeleteInstance { id: 105 }]);
        assert_eq!(sync(&mut observer, &live.session), (paths(&[core_other, first, second]), paths(&[core_main])));

        let core = live.session.doc.resolve("ServerScriptService.Core").unwrap();
        live.session.doc.set_name(core, "Local");
        assert_eq!(
            sync(&mut observer, &live.session),
            (paths(&[core_main, "ServerScriptService/Core/Util.luau"]), paths(&["ServerScriptService/Local/Main.legacy.luau", "ServerScriptService/Local/Util.luau"]))
        );
    }

    #[test]
    fn script_text_comes_from_the_server_then_the_document() {
        use kiu_core::Variant;
        let mut live = live("text", vec![script(101, "Script", 14, "Main", "print(1)")]);
        let session = &mut live.session;
        let main = session.doc.resolve("ServerScriptService.Main").unwrap();
        assert_eq!((session.server_text(main), session.source(main).as_deref()), (Some("print(1)"), Some("print(1)")));
        let service = session.doc.resolve("ServerScriptService").unwrap();
        let local = session.doc.insert_builder(InstanceBuilder::new("ModuleScript").with_name("Local").with_property("Source", Variant::String("return 1".into())), service);
        let bare = session.doc.insert_builder(InstanceBuilder::new("ModuleScript").with_name("Bare"), service);
        assert_eq!(session.server_text(local), None, "not sent to the server yet");
        assert!(matches!(session.source_text(local), Some(std::borrow::Cow::Borrowed("return 1"))));
        let default = match session.doc.get_prop(bare, "Source") {
            Some(Variant::String(text)) => Some(text),
            _ => None,
        };
        assert_eq!(session.source(bare), default);
    }

    // pins the protocol version 3 wire format
    #[test]
    fn snapshot_and_changes_speak_the_bridge_protocol() {
        let bridge = MockBridge::start();
        let mut live = live(
            "protocol",
            vec![
                named(100, "Folder", 14, "Systems"),
                script(101, "Script", 100, "Main", "print(1)"),
                script(103, "ModuleScript", 15, "Util", "return {}"),
                named(106, "Configuration", 103, "Settings"),
            ],
        );
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/snapshot/start", "/snapshot/batch", "/snapshot/finish"]);
        for (_, key, body) in &requests {
            assert_eq!(key, "key");
            assert_eq!([&body["place_id"], &body["protocol_version"], &body["epoch"], &body["mode"]], [&json!(20), &json!(3), &json!(0), &json!("Edit")]);
            assert!(body["session"].as_str().unwrap().starts_with("test-s") && body["request_id"].is_string() && body["snapshot_id"].is_string(), "{body}");
        }
        assert_eq!(requests[0].2["count"], json!(2));
        let scripts = requests[1].2["scripts"].as_array().unwrap();
        let (util, main) = (scripts[0]["metadata"]["instance_id"].clone(), scripts[1]["metadata"]["instance_id"].clone());
        assert!(util.is_string() && main.is_string() && util != main);
        assert_eq!(
            scripts[0],
            json!({
                "path": "ReplicatedStorage/Util.luau", "instance_path": "ReplicatedStorage.Util", "source": "return {}", "sync_status": "Bridge",
                "metadata": { "class": "ModuleScript", "instance_id": util, "attributes": {}, "tags": [], "ambiguous": false, "non_script_children": [{ "name": "Settings", "class": "Configuration" }] },
            })
        );
        assert_eq!(
            scripts[1],
            json!({
                "path": "ServerScriptService/Systems/Main.legacy.luau", "instance_path": "ServerScriptService.Systems.Main", "source": "print(1)", "sync_status": "Bridge",
                "metadata": { "class": "Script", "instance_id": main, "attributes": {}, "tags": [], "ambiguous": false, "non_script_children": [], "enabled": true, "run_context": "Legacy" },
            })
        );

        assert_eq!(observer.flush(&live.session, true).ok(), Some(0));
        assert!(bridge.take().is_empty(), "nothing changed, nothing sent");
        live.remote(vec![RepOp::ChangeProperty { id: 100, name: "Name".into(), value: P::String("Core".into()) }]);
        assert_eq!(observer.flush(&live.session, false).ok(), Some(2));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/changes", "/changes"]);
        assert_eq!(requests[0].2["deleted"], json!(["ServerScriptService/Systems/Main.legacy.luau"]));
        assert!(requests[0].2.get("snapshot_id").is_none());
        let scripts = requests[1].2["scripts"].as_array().unwrap();
        assert_eq!(scripts.len(), 1);
        assert_eq!([&scripts[0]["path"], &scripts[0]["instance_path"], &scripts[0]["metadata"]["instance_id"]], [&json!("ServerScriptService/Core/Main.legacy.luau"), &json!("ServerScriptService.Core.Main"), &main]);
        assert_eq!(observer.flush(&live.session, true).ok(), Some(0));
        assert!(bridge.take().is_empty());
    }

    #[test]
    fn queued_writes_are_committed_and_reported() {
        let bridge = MockBridge::start();
        let mut live = live("apply", vec![named(100, "Folder", 14, "Systems"), script(101, "Script", 100, "Main", "print(1)")]);
        live.confirm_commits();
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(1));
        bridge.take();
        let path = "ServerScriptService/Systems/Main.legacy.luau";
        let identity = observer.sent[path].1["instance_id"].clone();
        bridge.operations.lock().unwrap().extend([
            json!({ "id": "stale", "instance_id": identity, "path": path, "baseline": "print(0)", "source": "print('lost')" }),
            json!({ "id": "write", "instance_id": identity, "path": path, "baseline": "print(1)", "source": "print('files')" }),
        ]);
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &live.root.join("stop")), Ok(None)));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/heartbeat", "/operation/result", "/changes", "/operation/result"]);
        assert_eq!([&requests[0].2["operation_chunks"], &requests[0].2["package_exports"]], [&json!(true), &json!(false)]);
        assert_eq!(
            [&requests[1].2["id"], &requests[1].2["outcome"], &requests[1].2["details"]["write_attempted"]],
            [&json!("stale"), &json!("rejected"), &json!(false)]
        );
        assert_eq!([&requests[2].2["scripts"][0]["path"], &requests[2].2["scripts"][0]["source"]], [&json!(path), &json!("print('files')")]);
        assert_eq!(
            requests[3].2["details"],
            json!({ "message": "Source confirmed by the Team Create server", "write_attempted": true }),
            "{}",
            requests[3].2
        );
        assert_eq!([&requests[3].2["id"], &requests[3].2["outcome"]], [&json!("write"), &json!("applied")]);
        assert_eq!(observer.sent[path].0, "print('files')");
    }

    fn big_place(scripts: usize, loose_parts: usize) -> Vec<RepOp> {
        let mut ops = Vec::new();
        let mut id = 1000u64;
        let mut next = || {
            id += 1;
            id
        };
        let body = "local value = game:GetService(\"Players\")\n".repeat(60);
        let quarter = scripts / 4;
        for f in 0..quarter.div_ceil(25) {
            let folder = next();
            ops.push(named(folder, "Folder", 14, &format!("Systems{f}")));
            for s in 0..25.min(quarter - f * 25) {
                ops.push(script(next(), "Script", folder, &format!("System{s}"), &format!("-- {f}/{s}\n{body}")));
            }
        }
        let modules = scripts / 2;
        for a in 0..10 {
            let top = next();
            ops.push(named(top, "Folder", 15, &format!("Shared{a}")));
            for b in 0..10 {
                let sub = next();
                ops.push(named(sub, "Folder", top, &format!("Group{b}")));
                for m in 0..modules.div_ceil(100) {
                    let module = next();
                    ops.push(script(module, "ModuleScript", sub, &format!("Module{m}"), &format!("-- {a}/{b}/{m}\n{body}")));
                    ops.push(named(next(), "Configuration", module, "Settings"));
                }
            }
        }
        for m in 0..(scripts - quarter - modules) {
            let model = next();
            ops.push(named(model, "Model", 13, &format!("Machine{m}")));
            for p in 0..10 {
                ops.push(named(next(), "Part", model, &format!("Part{p}")));
            }
            ops.push(script(next(), "Script", model, "Behaviour", &format!("-- machine {m}\n{body}")));
        }
        for p in 0..loose_parts {
            ops.push(named(next(), "Part", 13, &format!("Loose{}", p % 5000)));
        }
        ops
    }

    fn best<T>(runs: usize, mut f: impl FnMut() -> T) -> (Duration, T) {
        let mut best = Duration::MAX;
        let mut last = None;
        for _ in 0..runs {
            let started = Instant::now();
            let value = f();
            best = best.min(started.elapsed());
            last = Some(value);
        }
        (best, last.unwrap())
    }

    // cargo test --release -- --ignored --nocapture scan_cost
    // SW_SCRIPTS scripts (default 2000), SW_PARTS loose parts (default 20 000)
    #[test]
    #[ignore]
    fn scan_cost() {
        let scripts: usize = std::env::var("SW_SCRIPTS").ok().and_then(|v| v.parse().ok()).unwrap_or(2000);
        let parts: usize = std::env::var("SW_PARTS").ok().and_then(|v| v.parse().ok()).unwrap_or(20_000);
        let mut live = live("bench", big_place(scripts, parts));
        let mut observer = observer(1);
        let (first, (_, changed)) = best(1, || observer.changes(&live.session));
        println!("place: {} instances, {} scripts", live.session.client.model.instance_count(), changed.len());
        println!("first scan (every record, the snapshot's work): {first:?}");
        let (records, _) = best(3, || {
            let scan = observer.scan(&live.session);
            scan.iter().map(|(path, script)| observer.record(path, script)).count()
        });
        println!("snapshot records, tree unchanged: {records:?}");
        for record in changed {
            observer.acknowledge(record);
        }
        let (unchanged, (deleted, changed)) = best(5, || observer.changes(&live.session));
        assert!(deleted.is_empty() && changed.is_empty());
        println!("flush tick, nothing changed: {unchanged:?}");
        let mut ticks = Duration::ZERO;
        for step in 0..5 {
            live.remote(vec![RepOp::ChangeProperty { id: 17, name: "CloudEditPlayerActive".into(), value: P::Bool(step % 2 == 0) }]);
            let started = Instant::now();
            let (deleted, changed) = observer.changes(&live.session);
            ticks += started.elapsed();
            assert!(deleted.is_empty() && changed.is_empty());
        }
        println!("flush tick after an unrelated remote change: {:?}", ticks / 5);
        let mut ticks = Duration::ZERO;
        for step in 0..5 {
            live.remote(vec![named(900_000 + step, "Part", 13, "Dropped")]);
            let started = Instant::now();
            let (deleted, changed) = observer.changes(&live.session);
            ticks += started.elapsed();
            assert!(deleted.is_empty() && changed.is_empty());
        }
        println!("flush tick after a remote insert (tree walked again): {:?}", ticks / 5);
        let stop = std::env::temp_dir().join("studioworkflow-tc-bench.stop");
        let started = Instant::now();
        for _ in 0..1000 {
            std::hint::black_box(stop.exists());
        }
        println!("stop file check: {:?}", started.elapsed() / 1000);
    }

    // cargo test --release -- --ignored --nocapture apply_cost (heartbeat to reported result)
    #[test]
    #[ignore]
    fn apply_cost() {
        let bridge = MockBridge::start();
        let mut live = live("apply-bench", big_place(2000, 20_000));
        live.confirm_commits();
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2000));
        let path = "ServerScriptService/Systems0/System0.legacy.luau";
        let identity = observer.sent[path].1["instance_id"].clone();
        let mut status = crate::Status::new(&live.root, "bench", 20, false);
        let mut total = Duration::ZERO;
        for step in 0..5 {
            let baseline = observer.sent[path].0.clone();
            let source = format!("{baseline}\n-- edit {step}");
            bridge.take();
            bridge.operations.lock().unwrap().push(json!({ "id": format!("w{step}"), "instance_id": identity, "path": path, "baseline": baseline, "source": source }));
            let started = Instant::now();
            assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &live.root.join("stop")), Ok(None)));
            total += started.elapsed();
            assert_eq!(bridge.take().last().unwrap().2["outcome"], json!("applied"));
        }
        println!("queued write, heartbeat to reported result: {:?}", total / 5);
    }
}

// headless Play on a game built in memory; DataStores live in a temp folder
mod play {
    use crate::play::{self, Player, Stage};
    use kiu_core::{Doc, InstanceBuilder, LogKind, LogLine, Variant, io};
    use serde_json::{Value, json};

    const SERVER: &str = r#"
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")

local TRAITS = { "Swift", "Tough", "Lucky" }
local offers = {}

local function setUp(player)
    player:SetAttribute("Trait", "None")
    player:SetAttribute("Rolls", 0)
    player:SetAttribute("Gems", 100)
end

Players.PlayerAdded:Connect(setUp)
for _, player in Players:GetPlayers() do
    setUp(player)
end

ReplicatedStorage.Reroll.OnServerEvent:Connect(function(player)
    local rolls = player:GetAttribute("Rolls") + 1
    player:SetAttribute("Rolls", rolls)
    player:SetAttribute("Trait", TRAITS[rolls % #TRAITS + 1])
end)
ReplicatedStorage.Give.OnServerEvent:Connect(function(player, amount, reason)
    player:SetAttribute("Gems", player:GetAttribute("Gems") + amount)
    player:SetAttribute("Reason", reason)
end)
ReplicatedStorage.SetName.OnServerEvent:Connect(function(player, name)
    player:SetAttribute("Nick", name)
end)
ReplicatedStorage.Boom.OnServerEvent:Connect(function()
    error("boom from the server")
end)
ReplicatedStorage.Leave.OnServerEvent:Connect(function(player, reason)
    player:Kick(reason)
end)
ReplicatedStorage.Double.OnServerInvoke = function(_, number)
    return number * 2
end
ReplicatedStorage.TradeRequest.OnServerEvent:Connect(function(player, target)
    offers[target] = player
    ReplicatedStorage.TradeOffer:FireClient(target, player.Name)
end)
ReplicatedStorage.TradeAccept.OnServerEvent:Connect(function(player)
    local from = offers[player]
    if not from then
        return
    end
    offers[player] = nil
    from:SetAttribute("Gems", from:GetAttribute("Gems") - 10)
    player:SetAttribute("Gems", player:GetAttribute("Gems") + 10)
end)

local beat = 0
RunService.Heartbeat:Connect(function(delta)
    beat += delta
end)
workspace:SetAttribute("Wave", 0)
workspace:SetAttribute("StartedAt", workspace:GetServerTimeNow())
workspace:SetAttribute("StartedClock", os.clock())
workspace:SetAttribute("StartedTick", tick())
task.spawn(function()
    while true do
        task.wait(30)
        workspace:SetAttribute("Wave", workspace:GetAttribute("Wave") + 1)
        workspace:SetAttribute("Beat", beat)
    end
end)
task.delay(45, function()
    workspace:SetAttribute("Delayed", time())
end)

local function prompt(name, action, position, parent)
    local holder = Instance.new("Part")
    holder.Name = name
    holder.Anchored = true
    holder.Size = Vector3.new(1, 1, 1)
    holder.Position = position
    holder.Parent = parent or workspace
    local item = Instance.new("ProximityPrompt")
    item.ActionText = action
    item.ObjectText = name
    item.HoldDuration = 0.5
    item.Parent = holder
    item.Triggered:Connect(function(player)
        player:SetAttribute(action, (player:GetAttribute(action) or 0) + 1)
    end)
    return item
end

prompt("Chest", "Open", Vector3.new(60, 3, 60))
prompt("Gate", "Unlock", Vector3.new(-60, 3, 60)).Enabled = false
local shell = Instance.new("Part")
shell.Name = "Shell"
shell.Anchored = true
shell.CanCollide = false
shell.Size = Vector3.new(6, 6, 6)
shell.Position = Vector3.new(60, 3, -60)
shell.Parent = workspace
prompt("Core", "Crack", Vector3.new(60, 3, -60))
"#;

    const CLIENT: &str = r#"
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local ContextActionService = game:GetService("ContextActionService")
local UserInputService = game:GetService("UserInputService")

local player = Players.LocalPlayer
local playerGui = player:WaitForChild("PlayerGui")

local hud = Instance.new("ScreenGui")
hud.Name = "Hud"
hud.ResetOnSpawn = false
hud.Parent = playerGui

local function button(name, text, x, y, parent)
    local item = Instance.new("TextButton")
    item.Name = name
    item.Text = text
    item.TextSize = 14
    item.Position = UDim2.fromOffset(x, y)
    item.Size = UDim2.fromOffset(140, 40)
    item.Parent = parent or hud
    return item
end

local function frame(name, x, y, width, height, parent)
    local item = Instance.new("Frame")
    item.Name = name
    item.Position = UDim2.fromOffset(x, y)
    item.Size = UDim2.fromOffset(width, height)
    item.Parent = parent or hud
    return item
end

button("RerollButton", "Reroll", 20, 20).Activated:Connect(function()
    ReplicatedStorage.Reroll:FireServer()
end)
button("RerollAll", "Reroll All", 20, 70)

local panel = frame("ShopPanel", 200, 20, 320, 120)
panel.Visible = false
button("ShopButton", "Shop", 20, 120).Activated:Connect(function()
    panel.Visible = true
end)
button("Buy", "Buy Sword", 10, 10, panel).Activated:Connect(function()
    ReplicatedStorage.Give:FireServer(-25, "sword")
end)
button("Close", "X", 160, 10, panel).Activated:Connect(function()
    panel.Visible = false
end)

button("Equip", "Equip", 5, 5, frame("SlotA", 20, 180, 150, 50)).Activated:Connect(function()
    player:SetAttribute("Equipped", "A")
end)
button("Equip", "Equip", 5, 5, frame("SlotB", 180, 180, 150, 50)).Activated:Connect(function()
    player:SetAttribute("Equipped", "B")
end)

button("Under", "Under", 20, 250)
local blocker = button("Blocker", "", 20, 250)
blocker.BackgroundTransparency = 1
button("Away", "Away", -600, 250)

local nameBox = Instance.new("TextBox")
nameBox.Name = "NameBox"
nameBox.PlaceholderText = "Your name"
nameBox.Text = "old"
nameBox.Position = UDim2.fromOffset(360, 180)
nameBox.Size = UDim2.fromOffset(200, 40)
nameBox.Parent = hud
nameBox.FocusLost:Connect(function(enterPressed)
    if enterPressed then
        ReplicatedStorage.SetName:FireServer(nameBox.Text)
    end
end)

UserInputService.InputBegan:Connect(function(input)
    if input.KeyCode == Enum.KeyCode.E then
        player:SetAttribute("Pressed", (player:GetAttribute("Pressed") or 0) + 1)
    end
end)
ContextActionService:BindAction("Sprint", function(_, state)
    if state == Enum.UserInputState.Begin then
        player:SetAttribute("Sprints", (player:GetAttribute("Sprints") or 0) + 1)
    end
end, false, Enum.KeyCode.LeftShift)
-- Two actions on one key: the one bound last gets the press and keeps it.
for _, name in { "Dash", "Block" } do
    ContextActionService:BindAction(name, function(_, state)
        if state == Enum.UserInputState.Begin then
            player:SetAttribute(name, (player:GetAttribute(name) or 0) + 1)
        end
    end, false, Enum.KeyCode.G)
end

ReplicatedStorage.TradeOffer.OnClientEvent:Connect(function(from)
    local accept = button("Accept", "Accept " .. from, 360, 250)
    accept.Activated:Connect(function()
        accept:Destroy()
        ReplicatedStorage.TradeAccept:FireServer()
    end)
end)

local layout = Instance.new("ScreenGui")
layout.Name = "Layout"
layout.ResetOnSpawn = false
layout.Parent = playerGui
local wide = button("Wide", "Wide", 700, 20, layout)
wide.Size = UDim2.fromOffset(200, 40)
local left = button("Left", "Left", 20, 290, layout)
left.Size = UDim2.fromOffset(500, 30)
local right = button("Right", "Right", 0, 295, layout)
right.Size = UDim2.fromOffset(500, 30)
right.Position = UDim2.new(1, -520, 0, 295)
local long = Instance.new("TextLabel")
long.Name = "TooLong"
long.Text = "This text is far too long for its little label"
long.TextSize = 20
long.Position = UDim2.fromOffset(580, 180)
long.Size = UDim2.fromOffset(60, 20)
long.Parent = layout
"#;

    fn game() -> Doc {
        let mut doc = Doc::new(io::new_place(true));
        let storage = doc.service("ReplicatedStorage").expect("ReplicatedStorage");
        for name in ["Reroll", "Give", "SetName", "Boom", "Leave", "TradeRequest", "TradeOffer", "TradeAccept"] {
            doc.insert_builder(InstanceBuilder::new("RemoteEvent").with_name(name), storage);
        }
        doc.insert_builder(InstanceBuilder::new("RemoteFunction").with_name("Double"), storage);
        let folder = doc.insert_builder(InstanceBuilder::new("Folder").with_name("Shop"), storage);
        doc.insert_builder(InstanceBuilder::new("RemoteEvent").with_name("Give"), folder);
        let server = doc.service("ServerScriptService").expect("ServerScriptService");
        doc.insert_builder(InstanceBuilder::new("Script").with_name("Game").with_property("Source", Variant::String(SERVER.into())), server);
        let starter = doc.service("StarterPlayer").expect("StarterPlayer");
        let scripts = match doc.find_child(starter, "StarterPlayerScripts") {
            Some(scripts) => scripts,
            None => doc.insert_builder(InstanceBuilder::new("StarterPlayerScripts").with_name("StarterPlayerScripts"), starter),
        };
        doc.insert_builder(InstanceBuilder::new("LocalScript").with_name("Hud").with_property("Source", Variant::String(CLIENT.into())), scripts);
        doc.record_history = false;
        doc
    }

    // Err when the harness refuses the request
    fn run(name: &str, request: Value) -> Result<Value, String> {
        crate::engine::set_network(false);
        let temp = std::env::temp_dir().join(format!("studioworkflow-play-test-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&temp);
        let count = request["players"].as_u64().unwrap_or(1) as usize;
        let players = (1..=count).map(|number| Player { name: format!("Player{number}"), user_id: -(number as i64) }).collect();
        let stage = Stage {
            data_dir: temp.join("data"),
            temp: temp.clone(),
            players,
            allow_http: false,
        };
        let report = play::scripted(&request, &|| Ok(game()), &stage);
        let _ = std::fs::remove_dir_all(&temp);
        report
    }

    fn played(name: &str, request: Value) -> Value {
        run(name, request).unwrap_or_else(|error| panic!("refused: {error}"))
    }

    fn refused(request: Value) -> String {
        play::Plan::parse(&request, 1).err().unwrap_or_else(|| panic!("{request} was accepted"))
    }

    fn text(value: &Value) -> &str {
        value.as_str().unwrap_or("")
    }

    // 1-based, as the report numbers steps
    fn step(report: &Value, index: usize) -> &Value {
        let entry = &report["steps"][index - 1];
        assert_eq!(entry["i"], json!(index), "{report}");
        entry
    }

    fn notes(report: &Value) -> Vec<&str> {
        report["not_covered"].as_array().map(|lines| lines.iter().map(text).collect()).unwrap_or_default()
    }

    fn noted(report: &Value, start: &str) -> bool {
        notes(report).iter().any(|line| line.starts_with(start))
    }

    // --- player actions ---

    #[test]
    fn a_plain_play_test_is_not_a_scripted_one() {
        assert!(!play::wanted(&json!({ "seconds": 5, "probe": "return 1", "user": 1 })));
        for field in play::FIELDS {
            assert!(play::wanted(&json!({ *field: 1 })), "{field}");
        }
    }

    #[test]
    fn one_call_clicks_a_button_ten_times_and_says_what_changed() {
        let report = played("reroll", json!({ "steps": [{ "click": "Reroll", "times": 10 }, { "run": "return player:GetAttribute('Rolls')" }], "watch": { "trait": "player:GetAttribute('Trait')" } }));
        assert_eq!(report["ok"], json!(true), "{report}");
        let click = step(&report, 1);
        assert_eq!((&click["ok"], &click["target"], &click["times"]), (&json!(true), &json!("Hud.RerollButton"), &json!(10)), "{report}");
        assert_eq!(click["changed"]["trait"], json!(10), "{report}");
        assert_eq!(step(&report, 2)["value"], json!(10), "{report}");
        let watched = &report["watch"]["trait"];
        assert_eq!((&watched["from"], &watched["to"], &watched["changes"]), (&json!("None"), &json!("Tough"), &json!(10)), "{report}");
        assert_eq!(watched["seen"], json!(["None", "Tough", "Lucky", "Swift"]), "{report}");
        assert!(watched.get("values").is_none(), "{report}");
        assert_eq!(report["summary"], json!("2/2 steps ok; trait: None -> Tough (10 changes)"), "{report}");
        assert_eq!(report["stopped"], json!("steps done"), "{report}");
    }

    #[test]
    fn a_step_that_cannot_work_says_why_and_what_is_close() {
        let report = played("fail", json!({ "steps": [{ "click": "Rerol" }, { "click": "Shop" }] }));
        assert_eq!(report["ok"], json!(false), "{report}");
        let failed = step(&report, 1);
        assert_eq!(failed["why"], json!("2 GUI objects match \"Rerol\"; name one by a longer path"), "{report}");
        assert_eq!(failed["similar"], json!(["Hud.RerollAll", "Hud.RerollButton"]), "{report}");
        assert_eq!((&report["steps_skipped"], &report["stopped"]), (&json!(1), &json!("step 1 failed")), "{report}");
        assert!(text(&report["summary"]).starts_with("0/2 steps ok; step 1 failed: 2 GUI objects match"), "{report}");

        let report = played("reasons", json!({ "steps": [
            { "click": "Buy Sword", "timeout": 1, "optional": true },
            { "click": "Under", "timeout": 1, "optional": true },
            { "click": "Away", "timeout": 1, "optional": true },
            { "click": "Zzz", "timeout": 1, "optional": true },
            { "click": "Equip", "optional": true },
            { "click": "SlotB.Equip", "expect": "player:GetAttribute('Equipped') == 'B'" },
        ] }));
        assert_eq!(report["ok"], json!(true), "{report}");
        assert_eq!(report["summary"], json!("1/6 steps ok"), "{report}");
        let hidden = step(&report, 1);
        assert_eq!((&hidden["ok"], &hidden["optional"]), (&json!(false), &json!(true)), "{report}");
        assert_eq!(hidden["why"], json!("Hud.ShopPanel.Buy: its ancestor Hud.ShopPanel has Visible false"), "{report}");
        assert!(text(&step(&report, 2)["why"]).contains("it is covered by TextButton Hud.Blocker, which takes the press"), "{report}");
        assert!(text(&step(&report, 3)["why"]).contains("it is off screen (at -600,250 with size 140x40"), "{report}");
        let unknown = step(&report, 4);
        assert_eq!(unknown["why"], json!("no GUI object matches \"Zzz\""), "{report}");
        assert!(unknown["similar"].as_array().is_some_and(|names| !names.is_empty()), "{report}");
        assert_eq!(step(&report, 5)["similar"], json!(["Hud.SlotA.Equip", "Hud.SlotB.Equip"]), "{report}");
        assert_eq!(step(&report, 6)["ok"], json!(true), "{report}");
    }

    #[test]
    fn steps_open_a_panel_and_buy_through_the_gui() {
        let report = played("shop", json!({ "steps": [
            { "click": "Shop" },
            { "click": "Buy Sword", "expect": "player:GetAttribute('Gems') == 75" },
            { "click": "X" },
            { "click": "Buy Sword", "timeout": 1, "optional": true },
        ], "watch": { "gems": "player:GetAttribute('Gems')" } }));
        assert_eq!(report["ok"], json!(true), "{report}");
        assert_eq!(step(&report, 2)["changed"]["gems"], json!([100, 75]), "{report}");
        assert_eq!(step(&report, 2)["target"], json!("Hud.ShopPanel.Buy"), "{report}");
        assert!(text(&step(&report, 4)["why"]).contains("Hud.ShopPanel has Visible false"), "{report}");
        assert_eq!(report["watch"]["gems"], json!({ "from": 100, "to": 75, "changes": 1 }), "{report}");
    }

    #[test]
    fn a_failed_expect_says_what_the_condition_gave() {
        let report = played("expect", json!({ "steps": [{ "click": "Reroll", "expect": "player:GetAttribute('Rolls') == 5", "timeout": 1 }] }));
        assert_eq!(report["ok"], json!(false), "{report}");
        assert_eq!(step(&report, 1)["why"], json!("expect: not true after 1 s of game time; it was false"), "{report}");
        let report = played("expect-error", json!({ "steps": [{ "wait": "player.Nothing.Value > 1", "timeout": 1 }] }));
        let why = text(&step(&report, 1)["why"]);
        assert!(why.starts_with("wait: not true after 1 s of game time; it last failed with: ") && why.contains("Nothing"), "{report}");
    }

    #[test]
    fn a_prompt_is_held_by_the_player_and_a_prompt_that_cannot_show_says_why() {
        let report = played("prompt", json!({ "steps": [
            { "prompt": "Open", "expect": "player:GetAttribute('Open') == 1" },
            { "prompt": "Chest", "expect": "player:GetAttribute('Open') == 2" },
            { "prompt": "Unlock", "timeout": 1, "optional": true },
            { "prompt": "Crack", "timeout": 1, "optional": true },
            { "prompt": "Opn", "optional": true, "timeout": 1 },
        ] }));
        assert_eq!(report["ok"], json!(true), "{report}");
        assert_eq!((&step(&report, 1)["ok"], &step(&report, 1)["target"]), (&json!(true), &json!("Workspace.Chest.ProximityPrompt")), "{report}");
        assert_eq!(step(&report, 2)["ok"], json!(true), "{report}");
        assert_eq!(step(&report, 3)["why"], json!("Workspace.Gate.ProximityPrompt: its Enabled is false"), "{report}");
        let blocked = text(&step(&report, 4)["why"]);
        assert!(blocked.contains("RequiresLineOfSight is on and Workspace.Shell is between the camera and the prompt"), "{report}");
        let unknown = step(&report, 5);
        assert_eq!(unknown["why"], json!("no ProximityPrompt matches \"Opn\""), "{report}");
        assert_eq!(unknown["similar"][0], json!("Open [Workspace.Chest.ProximityPrompt]"), "{report}");
        assert!(noted(&report, "prompts: "), "{report}");
    }

    #[test]
    fn a_remote_is_fired_as_the_client_with_its_arguments() {
        let report = played("fire", json!({ "steps": [
            { "fire": "Give", "args": [5, "gift"], "optional": true },
            { "fire": "ReplicatedStorage.Give", "args": [5, "gift"], "expect": "player:GetAttribute('Gems') == 105 and player:GetAttribute('Reason') == 'gift'" },
            { "fire": "ReplicatedStorage.Give", "args": "-player:GetAttribute('Gems'), 'all'", "expect": "player:GetAttribute('Gems') == 0" },
            { "fire": "Double", "args": [21] },
            { "fire": "Doble", "optional": true, "timeout": 1 },
            { "fire": "Boom" },
        ] }));
        assert_eq!(report["ok"], json!(true), "{report}");
        let ambiguous = step(&report, 1);
        assert_eq!(ambiguous["why"], json!("2 remotes match \"Give\"; name one by a longer path"), "{report}");
        assert_eq!(ambiguous["similar"], json!(["ReplicatedStorage.Give", "ReplicatedStorage.Shop.Give"]), "{report}");
        assert_eq!(step(&report, 2)["ok"], json!(true), "{report}");
        assert_eq!(step(&report, 3)["ok"], json!(true), "{report}");
        assert_eq!(step(&report, 4)["value"], json!(42), "{report}");
        let unknown = step(&report, 5);
        assert_eq!(unknown["why"], json!("no remote matches \"Doble\""), "{report}");
        assert_eq!(unknown["similar"][0], json!("Double"), "{report}");
        assert_eq!(step(&report, 6)["errors"], json!(1), "{report}");
        let error = &report["errors"][0];
        assert!(text(&error["message"]).ends_with("boom from the server"), "{report}");
        assert_eq!((&error["count"], &error["script"]), (&json!(1), &json!("ServerScriptService.Game")), "{report}");
        assert!(text(&report["summary"]).ends_with("1 error in the output"), "{report}");
    }

    #[test]
    fn keys_bound_actions_and_typed_text_reach_the_game() {
        let report = played("input", json!({ "steps": [
            { "key": "E", "expect": "player:GetAttribute('Pressed') == 1" },
            { "key": "e", "times": 3 },
            { "key": "Q1", "optional": true },
            { "action": "Sprint", "expect": "player:GetAttribute('Sprints') == 1" },
            { "action": "Sprnt", "optional": true, "timeout": 1 },
            { "action": "Dash", "expect": "player:GetAttribute('Block') == 1 and player:GetAttribute('Dash') == nil" },
            { "text": "Zed", "into": "Your name", "wait": "player:GetAttribute('Nick') == 'Zed'" },
            { "text": "Ann", "into": "NameBox", "expect": "player:GetAttribute('Nick') == 'Ann'" },
            { "text": "Zed", "into": "NameBx", "optional": true, "timeout": 1 },
            { "run": "return { pressed = player:GetAttribute('Pressed'), box = gui.Hud.NameBox.Text }", "on": "client" },
        ] }));
        assert_eq!(report["ok"], json!(true), "{report}");
        for index in [1, 2, 4, 6, 7, 8, 10] {
            assert_eq!(step(&report, index)["ok"], json!(true), "step {index}: {report}");
        }
        let key = text(&step(&report, 3)["why"]);
        assert!(key.starts_with("\"Q1\" is not a KeyCode"), "{report}");
        assert_eq!(step(&report, 4)["target"], json!("LeftShift (Sprint)"), "{report}");
        let unknown = step(&report, 5);
        assert_eq!(unknown["why"], json!("no bound action or InputAction matches \"Sprnt\""), "{report}");
        assert_eq!(unknown["similar"][0], json!("Sprint"), "{report}");
        let dash = step(&report, 6);
        assert_eq!(dash["target"], json!("G (Dash)"), "{report}");
        assert_eq!(dash["note"], json!("Block is bound to G too and gets the press first; this action only runs if that handler returns Enum.ContextActionResult.Pass"), "{report}");
        assert!(step(&report, 4).get("note").is_none(), "{report}");
        assert_eq!(step(&report, 7)["target"], json!("Hud.NameBox"), "{report}");
        assert_eq!(step(&report, 9)["similar"], json!(["Your name [Hud.NameBox]"]), "{report}");
        assert_eq!(step(&report, 10)["value"], json!({ "pressed": 4, "box": "Ann" }), "{report}");
    }

    #[test]
    fn a_request_with_a_mistake_is_refused_with_what_to_fix() {
        for (request, expected) in [
            (json!({ "steps": [{ "clik": "Reroll" }] }), "step 1: \"clik\" is not a step field (did you mean \"click\"?); actions: capture, click_3d, click, prompt, fire, key, action, text, wait, run, layout"),
            (json!({ "steps": [{ "click": "A" }, { "click": "A", "prompt": "B" }] }), "step 2: 2 actions (click, prompt); use one per step"),
            (json!({ "steps": [{ "times": 3 }] }), "step 1: no action; use one of capture, click_3d, click, prompt, fire"),
            (json!({ "steps": [{ "click": "A", "args": [1] }] }), "step 1: \"args\" goes with fire, not with \"click\""),
            (json!({ "steps": [{ "as": 2, "click": "A" }] }), "step 1: as is player 2 but this run has 1; add \"players\": 2 to the request"),
            (json!({ "steps": [{ "run": "return (" }] }), "step 1: run does not compile: "),
            (json!({ "steps": [{ "fire": "Give", "args": "1, )" }] }), "step 1: args does not compile as a Luau argument list: "),
            (json!({ "steps": [{ "wait": true }] }), "step 1: wait is seconds of game time (2) or a Luau condition"),
            (json!({ "steps": [{ "click": "A", "times": 0 }] }), "step 1: times is a number from 1 to 1000, not 0"),
            (json!({ "steps": "click Reroll" }), "steps is a list of actions, like [{\"click\": \"Play\"}]"),
            (json!({ "until": "wave ==== 5" }), "until does not compile: "),
            (json!({ "watch": { "gems": "player." } }), "watch.gems does not compile: "),
            (json!({ "device": "phon" }), "\"phon\" is none of those (did you mean \"phone\"?)"),
            (json!({ "device": "phone sideways" }), "\"sideways\" in \"phone sideways\" is none of those"),
            (json!({ "speed": 0 }), "speed (game seconds per real second, or \"max\") is a number from 0.05 to 1000, not 0"),
            (json!({ "watch": "1", "seconds": 99999 }), "seconds (the most game time the run takes) is a number from 0.5 to 3600"),
            (json!({ "report": "long" }), "report is \"short\" or \"full\", not \"long\""),
            (json!({ "steps": [{ "click": "A", "on": "both" }] }), "step 1: on is \"server\" or \"client\", not \"both\""),
        ] {
            let error = refused(request.clone());
            assert!(error.contains(expected), "{request}\n  gave: {error}\n  not:  {expected}");
        }
        // `wait` beside an action is its after-wait, not a second action
        assert!(play::Plan::parse(&json!({ "steps": [{ "click": "A", "wait": 2 }, { "click": "A", "wait": "true" }] }), 1).is_ok());
    }

    // --- accelerated time ---

    #[test]
    fn minutes_of_game_run_in_seconds_until_the_condition_holds() {
        let probe = "return { clock = os.clock() - workspace:GetAttribute('StartedClock'), tick = tick() - workspace:GetAttribute('StartedTick'), \
            server = workspace:GetServerTimeNow() - workspace:GetAttribute('StartedAt'), time = time(), beat = workspace:GetAttribute('Beat'), delayed = workspace:GetAttribute('Delayed') }";
        let report = played("waves", json!({ "until": "workspace:GetAttribute('Wave') >= 5", "seconds": 600, "watch": { "wave": "workspace:GetAttribute('Wave')" }, "probe": probe }));
        assert_eq!(report["ok"], json!(true), "{report}");
        let (game, real) = (report["time"]["played"].as_f64().unwrap(), report["time"]["real"].as_f64().unwrap());
        // five waves 30 s apart
        assert!((150.0..150.5).contains(&game), "{report}");
        assert!(real < game / 3.0, "{game} s of game took {real} s: {report}");
        assert!(text(&report["stopped"]).starts_with("until was true at 150."), "{report}");
        assert_eq!(report["watch"]["wave"], json!({ "from": 0, "to": 5, "changes": 5, "seen": [0, 1, 2, 3, 4, 5] }), "{report}");
        let clocks = &report["probe"]["value"];
        for name in ["clock", "tick", "server", "time"] {
            let value = clocks[name].as_f64().unwrap_or(-1.0);
            assert!((value - game).abs() < 1.0, "{name} = {value} after {game} s: {report}");
        }
        assert!((clocks["beat"].as_f64().unwrap_or(-1.0) - 150.0).abs() < 0.5, "{report}");
        assert!((clocks["delayed"].as_f64().unwrap_or(-1.0) - 45.0).abs() < 0.2, "{report}");
        assert!(noted(&report, "timing: "), "{report}");
    }

    #[test]
    fn a_run_stops_at_its_cap_of_game_time() {
        let report = played("cap", json!({ "until": "workspace:GetAttribute('Wave') >= 5", "seconds": 40, "watch": "workspace:GetAttribute('Wave')" }));
        assert_eq!(report["ok"], json!(false), "{report}");
        assert_eq!((&report["stopped"], &report["time"]["played"]), (&json!("until was not true in 40 s"), &json!(40.0)), "{report}");
        assert!(text(&report["summary"]).starts_with("until was not true when the run reached its cap of 40 s of game time (seconds)"), "{report}");
        assert_eq!(report["watch"]["workspace:GetAttribute('Wave')"]["to"], json!(1), "{report}");

        let report = played("wait", json!({ "steps": [{ "wait": "workspace:GetAttribute('Wave') >= 2", "timeout": 100 }, { "wait": 30 }, { "wait": "workspace:GetAttribute('Wave') >= 9", "timeout": 5 }] }));
        assert_eq!(report["ok"], json!(false), "{report}");
        assert_eq!((&step(&report, 1)["ok"], &step(&report, 2)["ok"]), (&json!(true), &json!(true)), "{report}");
        assert_eq!(step(&report, 3)["why"], json!("wait: not true after 5 s of game time; it was false"), "{report}");
        let game = report["time"]["played"].as_f64().unwrap();
        assert!((95.0..98.0).contains(&game), "{report}");
    }

    #[test]
    fn speed_paces_the_game_and_real_seconds_bounds_the_wait() {
        let report = played("paced", json!({ "speed": 20, "seconds": 2 }));
        assert_eq!((&report["ok"], &report["time"]["played"], &report["time"]["speed"]), (&json!(true), &json!(2.0), &json!(20.0)), "{report}");
        let achieved = report["time"]["speed_achieved"].as_f64().unwrap_or(-1.0);
        assert!(achieved > 0.0 && achieved <= 20.5, "{report}");
        assert_eq!(report["stopped"], json!("ran its 2 s"), "{report}");
        assert_eq!(report["summary"], json!("played 2.0 s"), "{report}");
        let real = report["time"]["real"].as_f64().unwrap();
        assert!((0.09..5.0).contains(&real), "{report}");
        let report = played("real", json!({ "speed": 1, "seconds": 0.5 }));
        assert!(!noted(&report, "timing: "), "{report}");

        let report = played("budget", json!({ "until": "false", "seconds": 3600, "real_seconds": 1 }));
        assert_eq!((&report["ok"], &report["stopped"]), (&json!(false), &json!("real-time budget (1 s)")), "{report}");
        assert!(text(&report["summary"]).contains("the run used its 1 s of real time (real_seconds)"), "{report}");
    }

    // --- devices and layout ---

    #[test]
    fn a_device_sets_the_screen_and_the_input_the_game_sees() {
        let probe = "local input = game:GetService('UserInputService') return { view = tostring(workspace.CurrentCamera.ViewportSize), touch = input.TouchEnabled, keyboard = input.KeyboardEnabled, \
            gamepad = input.GamepadEnabled, preferred = input.PreferredInput.Name, tv = game:GetService('GuiService'):IsTenFootInterface() }";
        let report = played("devices", json!({ "device": ["phone", "pc", "console", "tablet portrait", "800x600 touch"], "steps": [{ "click": "Reroll", "expect": "player:GetAttribute('Rolls') == 1" }], "probe": probe, "probe_target": "client" }));
        assert_eq!(report["ok"], json!(true), "{report}");
        let seen: Vec<(&str, Value)> = report["runs"].as_array().unwrap().iter().map(|run| (text(&run["device"]), run["probe"]["value"].clone())).collect();
        let device = |view: &str, touch: bool, keyboard: bool, gamepad: bool, preferred: &str, tv: bool| json!({ "view": view, "touch": touch, "keyboard": keyboard, "gamepad": gamepad, "preferred": preferred, "tv": tv });
        assert_eq!(seen, vec![
            ("phone 750x390 touch", device("750, 390", true, false, false, "Touch", false)),
            ("pc 1920x1080", device("1920, 1080", false, true, false, "KeyboardAndMouse", false)),
            ("console 1920x1080 gamepad", device("1920, 1080", false, false, true, "Gamepad", true)),
            ("tablet portrait 820x1180 touch", device("820, 1180", true, false, false, "Touch", false)),
            ("800x600 touch", device("800, 600", true, false, false, "Touch", false)),
        ], "{report}");
        for run in report["runs"].as_array().unwrap() {
            assert_eq!((&run["ok"], &run["steps"][0]["ok"]), (&json!(true), &json!(true)), "{report}");
            assert!(run["layout"]["checked"].as_u64().unwrap() > 10, "{report}");
        }
        assert!(text(&report["summary"]).starts_with("phone 750x390 touch: 1/1 steps ok; "), "{report}");
        assert!(noted(&report, "layout: ") && noted(&report, "console: "), "{report}");
        assert_eq!(play::device("iPhone small").unwrap().label, "phone small 667x375 touch");
        assert_eq!(play::device("phone portrait").unwrap().label, "phone portrait 390x763 touch");
        assert_eq!(play::device("laptop").unwrap().label, "laptop 1366x768");
    }

    fn issues(layout: &Value, kind: &str) -> Vec<String> {
        let list = layout["list"].as_array().cloned().unwrap_or_default();
        list.iter().filter(|issue| issue["kind"] == kind).map(|issue| if kind == "overlap" { format!("{}|{}", text(&issue["a"]), text(&issue["b"])) } else { text(&issue["gui"]).to_string() }).collect()
    }

    // text is measured only when a Studio install provides the fonts
    fn text_checked(layout: &Value, report: &Value) -> bool {
        if text(&layout["text"]).starts_with("not measured") {
            assert!(noted(report, "text sizes: "), "{report}");
            return false;
        }
        true
    }

    #[test]
    fn the_layout_check_lists_what_is_cut_what_overlaps_and_text_that_does_not_fit() {
        let report = played("layout", json!({ "device": ["phone", "pc"] }));
        let (phone, pc) = (&report["runs"][0]["layout"], &report["runs"][1]["layout"]);
        assert_eq!(issues(phone, "cut"), ["Layout.Wide"], "{report}");
        assert_eq!(phone["list"][0]["by"], json!("right 103 px"), "{report}");
        assert_eq!(issues(phone, "overlap"), ["Layout.Left|Layout.Right"], "{report}");
        // a button parked off screen or under a clear cover is not an issue
        assert_eq!((issues(pc, "cut").len(), issues(pc, "overlap").len()), (0, 0), "{report}");
        for layout in [phone, pc] {
            let long = issues(layout, "text");
            if text_checked(layout, &report) {
                assert_eq!(long, ["Layout.TooLong"], "{report}");
                let issue = layout["list"].as_array().unwrap().iter().find(|issue| issue["kind"] == "text").unwrap();
                assert_eq!((&issue["has"], &issue["text"]), (&json!("60x20"), &json!("This text is far too long f...")), "{report}");
            }
            assert_eq!(layout["issues"].as_u64().unwrap() as usize, layout["list"].as_array().map_or(0, Vec::len), "{report}");
        }
        assert!(text(&report["summary"]).contains(" layout issues | pc 1920x1080: ") && report["runs"][0].get("summary").is_none(), "{report}");

        let report = played("layout-steps", json!({ "device": "phone portrait", "steps": [
            { "layout": true }, { "layout": "Layout.Left" }, { "layout": "Hud" }, { "layout": "ShopPanel" }, { "layout": "Nope", "optional": true },
        ] }));
        assert_eq!(report["device"], json!("phone portrait 390x763 touch"), "{report}");
        let mut cut = issues(&step(&report, 1)["layout"], "cut");
        cut.sort();
        assert_eq!(cut, ["Hud.NameBox", "Layout.Left", "Layout.Right"], "{report}");
        let left = &step(&report, 2)["layout"];
        assert_eq!((&left["checked"], &left["list"][0]["by"]), (&json!(1), &json!("right 130 px")), "{report}");
        assert_eq!(issues(&step(&report, 3)["layout"], "cut"), ["Hud.NameBox"], "{report}");
        assert_eq!(step(&report, 4)["layout"], json!({ "issues": 0, "checked": 0, "note": "it is hidden (Visible or Enabled false): nothing was checked" }), "{report}");
        // with a Studio install the default scripts add TouchGui to this list
        assert!(text(&step(&report, 5)["why"]).starts_with("no GUI named \"Nope\" in the PlayerGui; it has: Hud, Layout"), "{report}");
    }

    // --- several players ---

    #[test]
    fn two_players_trade_each_on_their_own_screen() {
        let report = played("trade", json!({ "players": 2, "steps": [
            { "click": "Accept", "timeout": 1, "optional": true },
            { "fire": "TradeRequest", "args": "p2" },
            { "click": "Accept", "timeout": 1, "optional": true },
            { "as": 2, "click": "Accept", "wait": "p1:GetAttribute('Gems') == 90 and p2:GetAttribute('Gems') == 110" },
            { "as": 2, "click": "Reroll" },
            { "as": 2, "run": "return player.Name .. ' sees ' .. #gui.Hud:GetChildren()", "on": "client" },
            { "run": "return game:GetService('Players').LocalPlayer.Name", "on": "client" },
        ], "watch": { "p1": "p1:GetAttribute('Trait')", "p2": "p2:GetAttribute('Trait')" } }));
        assert_eq!(report["ok"], json!(true), "{report}");
        assert_eq!(step(&report, 1)["ok"], json!(false), "{report}");
        assert_eq!(step(&report, 3)["why"], json!("no GUI object matches \"Accept\""), "{report}");
        let accept = step(&report, 4);
        assert_eq!((&accept["ok"], &accept["as"]), (&json!(true), &json!(2)), "{report}");
        assert_eq!(step(&report, 5)["changed"], json!({ "p2": ["None", "Tough"] }), "{report}");
        assert!(text(&step(&report, 6)["value"]).starts_with("Player2 sees "), "{report}");
        assert_eq!(step(&report, 7)["value"], json!("Player1"), "{report}");
        assert_eq!(report["summary"], json!("5/7 steps ok; p1 stayed None; p2: None -> Tough"), "{report}");
        assert!(noted(&report, "several players: "), "{report}");
    }

    #[test]
    fn each_player_has_their_own_keys_prompts_and_text() {
        let report = played("three", json!({ "players": 3, "steps": [
            { "as": 2, "key": "E" },
            { "as": 3, "key": "E", "times": 2 },
            { "as": 2, "prompt": "Open" },
            { "as": 3, "text": "Cy", "into": "NameBox" },
            { "as": 3, "action": "Sprint" },
            { "run": "local out = {} for index, who in { p1, p2, p3 } do out[index] = { who:GetAttribute('Pressed') or 0, who:GetAttribute('Open') or 0, who:GetAttribute('Nick') or '', who:GetAttribute('Sprints') or 0 } end return out" },
        ] }));
        assert_eq!(report["ok"], json!(true), "{report}");
        assert_eq!(step(&report, 6)["value"], json!([[0, 0, "", 0], [1, 1, "", 0], [2, 0, "Cy", 1]]), "{report}");
    }

    // --- report ---

    // prints, warns twice, errors once on the server, reads a member the engine lacks
    fn noisy(report: &str) -> Value {
        json!({
            "report": report,
            "steps": [{ "click": "Reroll", "times": 3 }, { "fire": "Boom" }, { "run": "print('hello from a step') warn('low on gems') warn('low on gems') return game.Genre" }],
            "watch": { "trait": "player:GetAttribute('Trait')" },
        })
    }

    #[test]
    fn the_short_report_is_small_and_says_what_it_did_not_cover() {
        let short = played("short", noisy("short"));
        assert_eq!(short["ok"], json!(true), "{short}");
        let keys: Vec<&str> = short.as_object().unwrap().keys().map(String::as_str).collect();
        assert_eq!(keys, ["ok", "summary", "steps", "watch", "stopped", "time", "errors", "warnings", "engine_gaps", "not_covered"], "{short}");
        assert_eq!(short["warnings"], json!(["low on gems (x2)"]), "{short}");
        assert_eq!(short["engine_gaps"], json!({ "total": 1, "top": ["DataModel.Genre x1"] }), "{short}");
        assert_eq!(short["errors"].as_array().unwrap().len(), 1, "{short}");
        for start in ["visuals, sounds, animations: ", "replication: ", "Roblox services: ", "engine gaps: ", "timing: "] {
            assert!(noted(&short, start), "{start} in {short}");
        }
        assert!(notes(&short).iter().all(|line| line.len() <= 130), "{short}");
        let size = short.to_string().len();
        assert!(size < 1500, "the short report has {size} characters: {short}");
    }

    #[test]
    fn the_full_report_has_the_output_and_the_details() {
        let full = played("full", noisy("full"));
        assert_eq!(full["ok"], json!(true), "{full}");
        assert_eq!((&full["problems"]["errors"], &full["problems"]["warnings"]), (&json!(1), &json!(2)), "{full}");
        let group = &full["problems"]["groups"][0];
        assert_eq!((&group["script"], &group["source"], &group["count"]), (&json!("ServerScriptService.Game"), &json!("server"), &json!(1)), "{full}");
        assert!(full["output"].as_array().unwrap().iter().any(|line| text(&line["text"]) == "hello from a step"), "{full}");
        assert_eq!(full["engine_gaps"]["items"][0]["member"], json!("Genre"), "{full}");
        assert_eq!(full["watch"]["trait"]["values"], json!(["None", "Tough", "Lucky", "Swift"]), "{full}");
        assert!(full["steps"][0]["t"].as_f64().unwrap() > 1.0 && full["steps"][0]["target"] == "Hud.RerollButton", "{full}");
        assert!(full.get("errors").is_none(), "{full}");
    }

    #[test]
    fn a_cut_value_says_how_much_is_missing() {
        let report = played("cut", json!({ "steps": [{ "run": "return string.rep('a', 400)" }, { "run": "return 'short'" }] }));
        let value = text(&step(&report, 1)["value"]);
        assert!(value.starts_with("aaaa") && value.ends_with("… [100 more characters: report=\"full\" shows all]"), "{report}");
        assert_eq!(step(&report, 2)["value"], json!("short"), "{report}");
        let report = played("cut-full", json!({ "report": "full", "steps": [{ "run": "return string.rep('a', 400)" }] }));
        assert_eq!(text(&report["steps"][0]["value"]).len(), 400, "{report}");
    }

    // --- kicks, assets and web calls ---

    const KICK: &str = "Your saved data needs recovery";

    #[test]
    fn a_kick_fails_the_run_and_ends_that_players_steps() {
        let report = played("kick", json!({ "steps": [{ "click": "Reroll" }, { "fire": "Leave", "args": [KICK] }, { "click": "Reroll" }, { "click": "Shop" }] }));
        assert_eq!(report["ok"], json!(false), "{report}");
        let kick = &report["kicked"][0];
        assert_eq!((&kick["player"], &kick["message"], kick.get("as")), (&json!("Player1"), &json!(KICK), None), "{report}");
        assert!(kick["t"].as_f64().unwrap() > 0.0 && report["kicked"].as_array().unwrap().len() == 1, "{report}");
        // steps after a kick would test a player Roblox has already removed
        assert_eq!((report["steps"].as_array().unwrap().len(), &report["steps_skipped"]), (2, &json!(2)), "{report}");
        assert_eq!(report["stopped"], json!(format!("the game kicked Player1: {KICK}")), "{report}");
        assert_eq!(report["summary"], json!(format!("2/4 steps ok; the game kicked Player1: {KICK} (on Roblox they are disconnected)")), "{report}");
        assert!(report.get("warnings").is_none(), "{report}");

        let report = played("kick-until", json!({ "steps": [{ "fire": "Leave", "args": ["bye"] }], "until": "workspace:GetAttribute('Wave') >= 1", "seconds": 60 }));
        assert_eq!((&report["ok"], &report["stopped"]), (&json!(false), &json!("the game kicked Player1: bye")), "{report}");
        assert!(report["time"]["played"].as_f64().unwrap() < 20.0, "{report}");
    }

    #[test]
    fn a_kick_of_one_player_leaves_the_others_playing() {
        let report = played("kick-two", json!({ "players": 2, "steps": [
            { "as": 2, "fire": "Leave", "args": ["bye"] },
            { "click": "Reroll", "expect": "p1:GetAttribute('Rolls') == 1" },
            { "as": 2, "click": "Reroll" },
        ] }));
        assert_eq!(report["ok"], json!(false), "{report}");
        assert_eq!(report["kicked"][0]["player"], json!("Player2"), "{report}");
        assert_eq!((&report["kicked"][0]["as"], &report["kicked"][0]["message"]), (&json!(2), &json!("bye")), "{report}");
        assert_eq!((&step(&report, 2)["ok"], report["steps"].as_array().unwrap().len()), (&json!(true), 2), "{report}");
        assert!(text(&report["summary"]).contains("the game kicked Player2 (p2): bye"), "{report}");
    }

    fn line(kind: LogKind, source: &str, text: &str) -> LogLine {
        LogLine { seq: 0, time: 0.0, kind, source: source.into(), text: text.into() }
    }

    #[test]
    fn the_engines_kick_line_is_read_with_and_without_a_name() {
        let named = "[kiustudio] Player:Kick(\"gone (\"for now\")\") on Player2: on Roblox the player would be disconnected";
        assert_eq!(play::kick_of(named), Some((Some("Player2".into()), "gone (\"for now\")".into())));
        assert_eq!(play::kick_of("[kiustudio] Player:Kick(\"gone\") — no Roblox o jogador seria desconectado"), Some((None, "gone".into())));
        assert_eq!(play::kick_of("Player:Kick(\"gone\") said the game"), None);
    }

    #[test]
    fn a_plain_run_is_given_real_time_to_start_before_its_cap() {
        // a heavy place can spend a default run's 10 real seconds just starting
        assert_eq!(play::plain_real_cap(10.0), 70.0);
        assert_eq!(play::plain_real_cap(0.5), 60.5);
        assert_eq!(play::plain_real_cap(300.0), 600.0);
    }

    #[test]
    fn failed_assets_and_refused_web_calls_are_told_from_the_games_errors() {
        let asset = "Image \"rbxassetid://1\" failed to load in \"Hud.Icon\": HTTP 403 (Forbidden)";
        assert!(play::asset_failure(&line(LogKind::Error, "kiustudio", asset)));
        assert!(!play::asset_failure(&line(LogKind::Error, "client", asset)));
        let offer = "Failed to load Roblox offer Product:1234567890: HttpError: Aborted";
        assert!(play::http_refused(&line(LogKind::Warn, "client", offer)));
        assert!(!play::http_refused(&line(LogKind::Print, "client", offer)));
        assert!(!play::http_refused(&line(LogKind::Warn, "client", "Failed to load the shop")));

        let report = played("web", json!({ "steps": [{ "run": format!("warn('{offer}') warn('{offer}') warn('real warning')"), "on": "client" }] }));
        assert_eq!((&report["ok"], &report["http_off"], &report["warnings"]), (&json!(true), &json!(2), &json!(["real warning"])), "{report}");
        assert!(noted(&report, "web: 2 calls were refused because HTTP is off"), "{report}");
        assert!(notes(&report).iter().all(|line| line.len() <= 130), "{report}");
        let full = played("web-full", json!({ "report": "full", "steps": [{ "run": format!("warn('{offer}') task.spawn(error, '{offer}', 0)"), "on": "client" }] }));
        assert_eq!((&full["http_off"], &full["assets_failed"], &full["problems"]["errors"], &full["problems"]["warnings"]), (&json!(2), &json!(0), &json!(0), &json!(0)), "{full}");
    }

    // four slots cut the same way, art past the edge, and a client-made copy of Roblox's touch controls
    const SLOTS: &str = "local slots = Instance.new('ScreenGui') slots.Name = 'Slots' slots.ResetOnSpawn = false slots.Parent = gui \
        for index = 1, 4 do local slot = Instance.new('TextButton') slot.Name = 'Slot' slot.Text = '' slot.Size = UDim2.fromOffset(100, 40) slot.Position = UDim2.new(1, -40, 0, 300 + index * 50) slot.Parent = slots end \
        local art = Instance.new('ImageLabel') art.Name = 'Art' art.Size = UDim2.fromOffset(300, 200) art.Position = UDim2.new(1, -100, 0, 60) art.Parent = slots \
        local touch = Instance.new('ScreenGui') touch.Name = 'TouchGui' touch.ResetOnSpawn = false touch.Parent = gui \
        local controls = Instance.new('Frame') controls.Name = 'TouchControlFrame' controls.Size = UDim2.fromScale(1, 1) controls.BackgroundTransparency = 1 controls.Parent = touch \
        local stick = Instance.new('Frame') stick.Name = 'DynamicThumbstickFrame' stick.Size = UDim2.fromOffset(300, 300) stick.Position = UDim2.new(0, -100, 1, -200) stick.Parent = controls";

    #[test]
    fn the_layout_check_groups_repeated_items_and_leaves_out_art_and_roblox_controls() {
        let report = played("layout-groups", json!({ "device": "pc", "steps": [{ "run": SLOTS, "on": "client" }, { "layout": true }] }));
        let layout = &step(&report, 2)["layout"];
        assert_eq!(issues(layout, "cut"), ["Slots.Slot"], "{report}");
        let slot = layout["list"].as_array().unwrap().iter().find(|issue| issue["gui"] == "Slots.Slot").unwrap();
        assert_eq!((&slot["count"], &slot["by"]), (&json!(4), &json!("right 60 px")), "{report}");
        let lines = layout["list"].as_array().unwrap().len() as u64;
        assert_eq!(layout["issues"].as_u64().unwrap(), lines + 3, "{report}");
        assert_eq!(layout["images_cut"], json!(1), "{report}");
        assert!(layout.get("images_cut_list").is_none() && !layout.to_string().contains("TouchGui"), "{report}");
        assert_eq!(report["layout"], json!({ "issues": layout["issues"], "checked": layout["checked"], "same_as_step": 2 }), "{report}");
        let report = played("layout-touch", json!({ "device": "pc", "report": "full", "steps": [{ "run": SLOTS, "on": "client" }, { "layout": "TouchGui" }, { "layout": "Slots" }] }));
        assert_eq!(issues(&step(&report, 2)["layout"], "cut"), ["TouchGui.TouchControlFrame.DynamicThumbstickFrame"], "{report}");
        assert_eq!(step(&report, 3)["layout"]["images_cut_list"], json!(["Slots.Art"]), "{report}");
    }

    #[test]
    fn a_layout_check_says_when_the_game_read_a_size_the_engine_does_not_have() {
        assert!(play::layout_gap("GuiService", "ViewportDisplaySize") && play::layout_gap("UIScale", "Anything") && play::layout_gap("TextLabel", "TextFits"));
        assert!(!play::layout_gap("DataModel", "Genre") && !play::layout_gap("GuiService", "MenuIsOpen") && !play::layout_gap("Humanoid", "DisplayDistanceType"));
        let report = played("layout-gap", json!({ "device": "pc", "steps": [{ "run": "return game.Genre" }] }));
        assert!(report.get("layout_caution").is_none(), "{report}");
    }
}
