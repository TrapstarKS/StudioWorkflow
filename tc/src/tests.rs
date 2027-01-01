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
    // a limit narrower than a character still ends, one whole character at a time
    let wide = "a😀é".repeat(3);
    let pieces = split_utf8(&wide, 1);
    assert_eq!(pieces.concat(), wide);
    assert_eq!(pieces.len(), 9);
    assert!(split_utf8("", 4).is_empty());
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
    use crate::protocol::{Bridge, Failure, Record};
    use crate::{Observer, Session};
    use kiu_core::{Doc, InstanceBuilder, Ref, Variant, WeakDom};
    use kiu_net::client::Client;
    use kiu_net::drafts::DraftStore;
    use kiu_net::guard::StudioLook;
    use kiu_net::live::{JoinStage, LiveEdit, LiveEvent, LiveSession, Mode};
    use kiu_net::replicator::{PropValue as P, RepOp};
    use serde_json::{Value, json};
    use std::collections::{HashMap, HashSet};
    use std::hash::{DefaultHasher, Hash, Hasher};
    use std::io::{BufRead, BufReader, Read, Write};
    use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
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
        // how many edits the network side has written; the mock starts with every one
        written: Arc<AtomicU64>,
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
        let written = session.mock_written();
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
        Live { session: Session::new(client, doc), server, edits: Some(edits), written, root: TempRoot(root) }
    }

    #[test]
    fn direct_edits_need_a_complete_unpaused_bridge_heartbeat() {
        let ready = json!({"ok":true,"complete":true,"outbound_paused":false,
            "restart_required":false,"snapshot_required":false});
        assert!(crate::api_write_ready(&ready));
        for field in ["ok", "complete", "outbound_paused", "restart_required", "snapshot_required"] {
            let mut reply = ready.clone();
            for value in [json!(!ready[field].as_bool().unwrap()), json!(null), json!(0), json!("false")] {
                reply[field] = value;
                assert!(!crate::api_write_ready(&reply));
            }
        }
    }

    #[test]
    fn only_an_active_plugin_for_this_alias_prevents_a_new_join() {
        let mut health = json!({"ok":true, "status":{"main":{
            "place":"main", "place_id":20, "state":"ready", "heartbeat_age_seconds":0.1,
            "plugin_version":"1.7.2", "protocol_version":3
        }}});
        assert!(!crate::active_plugin(&health, "other", 20));
        assert!(!crate::active_plugin(&health, "main", 21));
        for state in ["ready", "refreshing", "play", "restart_required"] {
            health["status"]["main"]["state"] = json!(state);
            assert!(crate::active_plugin(&health, "main", 20));
        }
        health["status"]["main"]["state"] = json!("offline");
        assert!(!crate::active_plugin(&health, "main", 20));
        health["status"]["main"]["state"] = json!("ready");
        health["status"]["main"]["observer_version"] = json!("1.7.2");
        assert!(!crate::active_plugin(&health, "main", 20));
    }

    #[test]
    fn the_bridge_report_belongs_to_one_join_only() {
        let health = json!({"ok":true, "status":{"main":{
            "auto_reconnect":{"state":"joining", "studio_elsewhere":true, "observer_pid":43, "studios_checked_at":100.0}
        }}});
        assert!(crate::studios_elsewhere(&health, "main", 43, 100.5));
        assert!(!crate::studios_elsewhere(&health, "main", 44, 100.5));
        assert!(!crate::studios_elsewhere(&health, "other", 43, 100.5));
        assert!(!crate::studios_elsewhere(&Value::Null, "main", 43, 100.5));
        for (field, value) in [("state", json!("connected")), ("studio_elsewhere", json!(false)),
                               ("studio_elsewhere", Value::Null), ("observer_pid", Value::Null),
                               ("studios_checked_at", Value::Null), ("studios_checked_at", json!("now"))] {
            let mut changed = health.clone();
            changed["status"]["main"]["auto_reconnect"][field] = value;
            assert!(!crate::studios_elsewhere(&changed, "main", 43, 100.5));
        }
    }

    #[test]
    fn an_old_look_at_the_open_studios_does_not_skip_the_guard() {
        let health = json!({"ok":true, "status":{"main":{
            "auto_reconnect":{"state":"joining", "studio_elsewhere":true, "observer_pid":43, "studios_checked_at":100.0}
        }}});
        assert!(crate::studios_elsewhere(&health, "main", 43, 100.0));
        for now in [102.0, 160.0, 99.0] {
            assert!(!crate::studios_elsewhere(&health, "main", 43, now));
        }
    }

    fn other_place_report() -> Value {
        json!({"ok":true, "status":{"main":{
            "auto_reconnect":{"state":"joining", "studio_elsewhere":true,
                              "observer_pid":std::process::id(), "studios_checked_at":crate::now()}
        }}})
    }

    #[test]
    fn another_place_in_the_same_universe_vetoes_the_first_rejoin() {
        let health = other_place_report();
        let mut open = kiu_net::guard::OpenInStudio::default();
        open.places.insert(21);
        open.universes.insert(10);
        assert_eq!(crate::place_in_studio(&health, "main", 10, 20, || open.clone()), StudioLook::Open);
        assert_eq!(crate::place_in_studio(&health, "main", 11, 20, || open), StudioLook::Free);
    }

    #[test]
    fn a_studio_opened_after_the_bridge_reply_vetoes_the_ticket() {
        let health = other_place_report();
        let mut open = kiu_net::guard::OpenInStudio::default();
        assert_eq!(crate::place_in_studio(&health, "main", 10, 20, || open.clone()), StudioLook::Free);
        open.places.insert(20);
        assert_eq!(crate::place_in_studio(&health, "main", 10, 20, || open), StudioLook::Open);
    }

    #[test]
    fn a_different_place_report_cannot_clear_a_blocked_join_or_change_its_reason() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-verdict-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let health = other_place_report();
        for (answer, code, state, reason) in [
            (StudioLook::Unknown, 5, "exited", "studio_unidentified"),
            (StudioLook::Open, 4, "studio-open", "studio_open"),
        ] {
            let mut status = crate::Status::new(&root, "test", 20, false);
            let verdict = crate::studio_verdict(&health, "main", 20, || answer);
            assert_eq!(verdict, answer);
            assert_eq!(status.finish_if_studio_blocks(verdict), Some(code));
            assert_eq!(status.value["state"], state);
            assert_eq!(status.value["exit_reason"], reason);
            assert_eq!(status.value["exit_code"], code);
        }
        let mut status = crate::Status::new(&root, "test", 20, false);
        let free = crate::studio_verdict(&health, "main", 20, || StudioLook::Free);
        assert_eq!(status.finish_if_studio_blocks(free), None);
    }

    #[test]
    fn a_verdict_leaves_its_evidence_for_the_user() {
        use kiu_net::guard::{OpenInStudio, SeenStudio};
        let started = std::time::SystemTime::now() - Duration::from_secs(300);
        let start_page = SeenStudio { pid: Some(7), started: Some(started), elsewhere: true, document: Some(0), named: Vec::new() };
        let with_place = SeenStudio {
            pid: Some(8), started: Some(started), document: Some(20),
            named: vec![("own_log", OpenInStudio { places: HashSet::from([20]), ..Default::default() })], ..Default::default()
        };
        let unclear = SeenStudio { pid: Some(9), started: Some(started), ..Default::default() };
        let look = |studios: &[&SeenStudio]| OpenInStudio {
            places: studios.iter().flat_map(|studio| &studio.named).flat_map(|(_, ids)| ids.places.clone()).collect(),
            unknown: studios.iter().filter(|studio| !studio.elsewhere).count(),
            studios: studios.iter().map(|&studio| studio.clone()).collect(), ..Default::default()
        };
        let mut health = json!({"ok":true, "status":{"main":{
            "place":"main", "place_id":20, "state":"ready", "heartbeat_age_seconds":14.0,
            "plugin_version":"1.8.6", "protocol_version":3, "studio_process":{"pid":7, "started":1.0}
        }}});
        let check = |health: &Value, studios: &[&SeenStudio]| crate::checked(health, "main", 10, 20, || look(studios));

        // The plugin still counts while its last sign is recent, and that sign is the whole reason.
        let (found, told) = check(&health, &[&start_page]);
        assert_eq!((found, &told["by"]), (StudioLook::Open, &json!("plugin")));
        assert_eq!(told["plugin"], json!({"pid":7, "state":"ready", "version":"1.8.6", "heartbeat_age_seconds":14.0}));
        assert!(told["studios"].is_null());
        // Once that sign is old, a Studio on its start page does not hold the place.
        health["status"]["main"]["state"] = json!("offline");
        let (found, told) = check(&health, &[&start_page]);
        assert_eq!((found, &told["by"]), (StudioLook::Free, &json!("processes")));
        assert_eq!(told["studios"][0]["matched"], "nothing");
        // Of two Studios only the one with the place is the reason, and a doubt names its Studio.
        let (found, told) = check(&health, &[&start_page, &with_place]);
        assert_eq!(found, StudioLook::Open);
        let reason = &told["studios"][1];
        assert_eq!((&reason["pid"], &reason["matched"], &reason["from"], &reason["showing"]),
                   (&json!(8), &json!("place"), &json!("own_log"), &json!("place")));
        assert!((300..310).contains(&reason["age_seconds"].as_u64().unwrap()));
        let (found, told) = check(&health, &[&start_page, &unclear]);
        assert_eq!((found, &told["studios"][1]["matched"]), (StudioLook::Unknown, &json!("unknown")));

        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-evidence-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let mut status = crate::Status::new(&root, "test", 20, false);
        let checks = crate::StudioChecks::new(root.join("stop"), || StudioLook::Free);
        *checks.seen.lock().unwrap() = told.clone();
        status.studio_check(&checks, StudioLook::Unknown);
        assert_eq!(status.finish_if_studio_blocks(StudioLook::Unknown), Some(5));
        let saved: Value = serde_json::from_slice(&std::fs::read(&status.file).unwrap()).unwrap();
        // Parse both timestamps through JSON to compare them at the same precision.
        let expected: Value = serde_json::from_slice(&serde_json::to_vec(&told).unwrap()).unwrap();
        assert_eq!(saved["studio_check"], expected);
        // An answer that never came is not explained by the one before it.
        status.studio_check(&checks, StudioLook::Open);
        assert!(status.value["studio_check"]["studios"].is_null());
        status.studio_check(&checks, StudioLook::Free);
        assert!(status.value["studio_check"].is_null());
    }

    /// Answers each look in turn, starting with `spent` of the wait already used.
    fn settle(tag: &str, spent: Duration, looks: &[StudioLook]) -> (StudioLook, usize, Duration, Value) {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-{tag}-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let mut status = crate::Status::new(&root, "test", 20, false);
        let asked = Arc::new(AtomicUsize::new(0));
        let count = asked.clone();
        let answers = looks.to_vec();
        let checks = crate::StudioChecks::new(root.join("stop"), move || answers[count.fetch_add(1, Ordering::Relaxed)]);
        let start = Instant::now();
        if !spent.is_zero() {
            let mut doubt = checks.doubt.lock().unwrap();
            doubt.spent = spent;
            doubt.begin(start);
        }
        let found = crate::settle(&checks, &mut status);
        (found, asked.load(Ordering::Relaxed), spent + start.elapsed(), status.value.clone())
    }

    #[test]
    fn a_studio_that_gets_identified_lets_the_join_go_on() {
        let (found, asked, doubt, status) = settle("doubt-clears", Duration::ZERO, &[StudioLook::Unknown, StudioLook::Free]);
        assert_eq!((found, asked), (StudioLook::Free, 2));
        assert!(doubt >= crate::STUDIO_LOOK && doubt < crate::STUDIO_DOUBT);
        assert_eq!(status["state"], "joining");
        assert!(status["last_error"].is_null(), "the reason to wait is over");
        assert_eq!(settle("doubt-opens", Duration::ZERO, &[StudioLook::Unknown, StudioLook::Open]).0, StudioLook::Open);
    }

    #[test]
    fn the_wait_for_an_unidentified_studio_ends_without_freeing_the_place() {
        let spent = crate::STUDIO_DOUBT - Duration::from_millis(500);
        let (found, asked, doubt, status) = settle("doubt-ends", spent, &[StudioLook::Unknown; 3]);
        assert_eq!((found, asked), (StudioLook::Unknown, 1));
        assert!(doubt >= crate::STUDIO_DOUBT);
        assert_eq!(status["last_error"], "studio_unidentified");
        let (found, asked, _, _) = settle("doubt-spent", crate::STUDIO_DOUBT, &[StudioLook::Free]);
        assert_eq!((found, asked), (StudioLook::Unknown, 0));
    }

    #[test]
    fn an_open_studio_is_waited_for_and_only_the_plugin_of_the_place_ends_the_wait() {
        use StudioLook::{Free, Open, Unknown};
        let wait = |tag: &str, session: &str, looks: &[StudioLook], plugin_at: usize| {
            let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-{tag}-{}", std::process::id())));
            std::fs::create_dir_all(&*root).unwrap();
            let mut status = crate::Status::new(&root, "test", 20, false);
            status.set("session", json!(session));
            let (asked, seen) = (Arc::new(AtomicUsize::new(0)), Arc::<Mutex<Value>>::default());
            let (count, last, answers) = (asked.clone(), seen.clone(), looks.to_vec());
            let states = Arc::<Mutex<Vec<Value>>>::default();
            let (told, file) = (states.clone(), status.file.clone());
            let mut checks = crate::StudioChecks::new(root.join("stop"), move || {
                let at = count.fetch_add(1, Ordering::Relaxed);
                told.lock().unwrap().push(serde_json::from_slice(&std::fs::read(&file).unwrap()).unwrap());
                *last.lock().unwrap() = json!({"by": if at == plugin_at { "plugin" } else { "processes" }});
                answers[at]
            });
            checks.seen = seen;
            // The doubt of the join before it is spent, and does not count here.
            checks.doubt.lock().unwrap().spent = crate::STUDIO_DOUBT;
            let found = crate::await_studio(&checks, &mut status, Open);
            let states = states.lock().unwrap().clone();
            (found, asked.load(Ordering::Relaxed), status.value.clone(), states)
        };
        // It has the place, cannot be told for a moment, then closes.
        let (found, asked, status, states) = wait("wait-closes", "tc1-s0", &[Open, Unknown, Open, Free], 9);
        assert_eq!((found, asked), (Free, 4));
        let seen: Vec<_> = states.iter().map(|s| (s["state"].as_str().unwrap(), s["join_stage"].as_str().unwrap(), s["last_error"].as_str().unwrap())).collect();
        let conflict = ("joining", "waiting_studio", "studio_place_or_universe_conflict");
        assert_eq!(seen, [conflict, conflict, ("joining", "waiting_studio", "studio_unidentified"), conflict]);
        assert!(status["last_error"].is_null() && status["join_stage"].is_null());
        // The plugin starts to work there: Studio is the editor.
        let (found, asked, _, states) = wait("wait-plugin", "tc1-s2", &[Unknown, Open], 1);
        assert_eq!((found, asked), (Open, 2));
        assert_eq!(states[0]["state"], "reconnecting");
    }

    #[test]
    fn a_stalled_final_check_cannot_outlive_the_first_doubt_or_use_a_late_answer() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-slow-look-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let (release, wait) = std::sync::mpsc::channel();
        let mut calls = 0;
        let checks = crate::StudioChecks::new(root.join("stop"), move || {
            calls += 1;
            if calls == 1 {
                return StudioLook::Free;
            }
            let _ = wait.recv_timeout(Duration::from_secs(5));
            StudioLook::Free
        });
        assert_eq!(checks.look(), StudioLook::Free);
        assert!(checks.doubt.lock().unwrap().until().is_none());
        let last = checks.clone();
        let until = Instant::now() + Duration::from_millis(150);
        checks.doubt.lock().unwrap().begin(until - crate::STUDIO_DOUBT);
        assert_eq!(last.look(), StudioLook::Unknown);
        assert!(Instant::now() >= until);
        assert!(until.elapsed() < Duration::from_secs(1));
        release.send(()).unwrap();
        assert_eq!(checks.look(), StudioLook::Unknown);
        assert_eq!(checks.doubt.lock().unwrap().until(), Some(until));
    }

    #[test]
    fn a_final_lookup_timeout_before_the_callback_spends_the_same_budget() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-no-look-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let mut checks = crate::StudioChecks::new(root.join("stop"), || StudioLook::Open);
        checks.guarded = false;
        assert_eq!(checks.look(), StudioLook::Free);
        let timeout = || crate::ended(kiu_net::live::STUDIO_LOOKUP_TIMEOUT);
        assert!(matches!(timeout(), crate::Ended::StudioUnknown));
        checks.finish_attempt(&Err(timeout()));
        let deadline = checks.doubt.lock().unwrap().until().unwrap();
        checks.finish_attempt(&Err(timeout()));
        assert_eq!(checks.doubt.lock().unwrap().until(), Some(deadline));
        assert_eq!(checks.look(), StudioLook::Open);
        let refusal = crate::Refusal::default();
        refusal.gives_up(StudioLook::Open);
        assert!(matches!(refusal.explain(timeout()), crate::Ended::StudioOpen));
    }

    #[test]
    fn a_clear_studio_stops_spending_time_during_a_long_join() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-slow-join-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let mut first = true;
        let checks = crate::StudioChecks::new(root.join("stop"), move || {
            if std::mem::take(&mut first) { StudioLook::Unknown } else { StudioLook::Free }
        });
        assert_eq!(checks.look(), StudioLook::Unknown);
        let previous_limit = checks.doubt.lock().unwrap().until().unwrap();
        assert_eq!(checks.look(), StudioLook::Free);
        assert!(!checks.doubt.lock().unwrap().expired(previous_limit + Duration::from_secs(45)));
        let mut looks = 0;
        let (end, _) = enter_with_doubt("slow-resolved", &[JoinStage::Connecting], &checks.doubt, |server| {
            looks += 1;
            if looks == 1 {
                server.send(LiveEvent::Stage(JoinStage::Handshake)).unwrap();
            }
            looks == 2
        });
        assert!(matches!(end, Some(crate::Ended::StudioOpen)));
        assert_eq!(looks, 2);
    }

    #[test]
    fn a_resolved_doubt_does_not_shorten_a_network_retry() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-network-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let mut checks = crate::StudioChecks::new(root.join("stop"), || StudioLook::Free);
        checks.doubt.lock().unwrap().begin(Instant::now() - Duration::from_secs(3));
        assert_eq!(checks.look(), StudioLook::Free);
        checks.finish_attempt(&Err(crate::Ended::Lost("session_lost")));
        let next = Instant::now() + Duration::from_secs(60);
        assert_eq!(checks.limit(next), next);
        assert!(checks.doubt.lock().unwrap().spent >= Duration::from_secs(3));
    }

    #[test]
    fn two_periods_of_doubt_share_twenty_seconds_across_attempts() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-sum-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let mut checks = crate::StudioChecks::new(root.join("stop"), || StudioLook::Free);
        let mut status = crate::Status::new(&root, "test", 20, false);
        let now = Instant::now();
        {
            let mut doubt = checks.doubt.lock().unwrap();
            doubt.begin(now - Duration::from_secs(80));
            doubt.clear(now - Duration::from_secs(68));
            assert!(!doubt.expired(now - Duration::from_secs(9)));
            doubt.begin(now - Duration::from_secs(8));
            assert_eq!(doubt.until(), Some(now));
        }
        checks.finish_attempt(&Err(crate::Ended::StudioUnknown));
        assert_eq!(crate::settle(&checks, &mut status), StudioLook::Unknown);
    }

    #[test]
    fn a_stop_during_a_lookup_disallows_even_a_free_answer() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-stop-look-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let stop = root.join("stop");
        let checks = crate::StudioChecks::new(stop.clone(), move || {
            std::fs::write(&stop, b"stop").unwrap();
            StudioLook::Free
        });
        assert_eq!(checks.look(), StudioLook::Unknown);
        assert!(checks.stop.exists());
        assert_eq!(checks.look(), StudioLook::Unknown);
    }

    #[test]
    fn a_join_given_up_for_doubt_is_told_from_a_studio_that_has_the_place() {
        let explained = |looks: &[StudioLook], end: crate::Ended| {
            let refusal = crate::Refusal::default();
            for look in looks {
                assert_eq!(refusal.gives_up(*look), *look != StudioLook::Free);
            }
            refusal.explain(end)
        };
        assert!(matches!(explained(&[StudioLook::Free, StudioLook::Unknown], crate::Ended::StudioOpen), crate::Ended::StudioUnknown));
        assert!(matches!(explained(&[StudioLook::Unknown, StudioLook::Open], crate::Ended::StudioOpen), crate::Ended::StudioOpen));
        // A refusal without an inconclusive check keeps its original reason.
        assert!(matches!(explained(&[StudioLook::Free], crate::Ended::StudioOpen), crate::Ended::StudioOpen));
        assert!(matches!(explained(&[StudioLook::Unknown], crate::Ended::Lost("session_lost")), crate::Ended::Lost("session_lost")));
    }

    /// Plays the part of Roblox while the observer tries to get in. `studio_open` answers each look.
    fn enter(tag: &str, stages: &[JoinStage], studio_open: impl FnMut(&SyncSender<LiveEvent>) -> bool) -> (Option<crate::Ended>, bool) {
        enter_with_doubt(tag, stages, &Mutex::default(), studio_open)
    }

    fn enter_with_doubt(tag: &str, stages: &[JoinStage], doubt: &Mutex<crate::Doubt>,
                        mut studio_open: impl FnMut(&SyncSender<LiveEvent>) -> bool) -> (Option<crate::Ended>, bool) {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-{tag}-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let (session, server, _edits) = LiveSession::mock(Mode::Edit, 9);
        let client = Client::with_session(session, 10, 20, "Test".into(), DraftStore::new(root.join("drafts")));
        for stage in stages {
            server.send(LiveEvent::Stage(*stage)).unwrap();
        }
        let mut status = crate::Status::new(&root, "test", 20, false);
        let end = crate::enter(client, &mut status, &root.join("stop"), doubt, &mut || studio_open(&server)).err();
        (end, server.send(LiveEvent::Ready).is_err())
    }

    #[test]
    fn a_join_that_fails_keeps_its_cause_and_the_step_it_had_reached() {
        let root = TempRoot(std::env::temp_dir().join(format!("studioworkflow-tc-test-join-end-{}", std::process::id())));
        std::fs::create_dir_all(&*root).unwrap();
        let (session, server, _edits) = LiveSession::mock(Mode::Edit, 9);
        let client = Client::with_session(session, 10, 20, "Test".into(), DraftStore::new(root.join("drafts")));
        server.send(LiveEvent::Stage(JoinStage::Handshake)).unwrap();
        let mut status = crate::Status::new(&root, "test", 20, false);
        let end = crate::enter(client, &mut status, &root.join("stop"), &Mutex::default(), &mut || {
            let _ = server.send(LiveEvent::Disconnected("timed out".into()));
            false
        }).err();
        assert!(matches!(end, Some(crate::Ended::Lost("session_lost"))));
        let last = &status.value["last_end"];
        assert_eq!((&last["reason"], &last["stage"]), (&json!("timeout"), &json!("Handshake")), "{last}");
        assert!(last["after_s"].is_number() && last["at"].is_number() && last["last_batch"].is_null());
    }

    #[test]
    fn a_studio_that_opens_while_the_server_is_awaited_cancels_the_join() {
        let mut looks = 0;
        let (end, cancelled) = enter("studio-opens", &[JoinStage::SignIn, JoinStage::Matchmaking], |_| {
            looks += 1;
            looks == 3
        });
        assert!(matches!(end, Some(crate::Ended::StudioOpen)));
        assert!(cancelled, "the client that was getting in must be gone");
        assert_eq!(looks, 3);
    }

    #[test]
    fn the_studios_are_looked_at_once_more_right_before_the_connection() {
        let mut looks = 0;
        let started = Instant::now();
        let (end, _) = enter("studio-connecting", &[JoinStage::Matchmaking], |server| {
            looks += 1;
            if looks == 1 {
                server.send(LiveEvent::Stage(JoinStage::Connecting)).unwrap();
            }
            looks == 2
        });
        assert!(matches!(end, Some(crate::Ended::StudioOpen)));
        assert!(started.elapsed() < crate::STUDIO_LOOK, "a new stage does not wait for the next second");
    }

    #[test]
    fn a_join_the_engine_gave_up_at_the_last_look_ends_as_studio_open() {
        let (end, _) = enter("studio-last-look", &[JoinStage::Connecting], |server| {
            server.send(LiveEvent::Error(format!("session failed ({})", kiu_net::live::OCCUPIED))).unwrap();
            false
        });
        assert!(matches!(end, Some(crate::Ended::StudioOpen)), "a refusal is not a lost session to retry");
    }

    #[test]
    fn a_studio_that_opens_during_the_handshake_cancels_the_join() {
        let (end, cancelled) = enter("studio-handshake", &[JoinStage::Handshake], |_| true);
        assert!(matches!(end, Some(crate::Ended::StudioOpen)));
        assert!(cancelled, "a handshake in progress must be cancelled");
    }

    #[test]
    fn a_studio_that_comes_after_the_observer_got_in_is_left_to_the_server() {
        let mut looks = 0;
        let (end, _) = enter("studio-later", &[JoinStage::Matchmaking], |server| {
            looks += 1;
            server.send(LiveEvent::Stage(JoinStage::Receiving)).unwrap();
            server.send(LiveEvent::Disconnected("joined from another device".into())).unwrap();
            false
        });
        assert!(matches!(end, Some(crate::Ended::StudioTookOver | crate::Ended::Lost(_))));
        assert_eq!(looks, 1);
    }

    #[test]
    fn handover_keeps_the_terminal_identity_and_releases_only_the_registered_session() {
        let bridge = MockBridge::start();
        let mut observer = observer(bridge.port);
        let live = live("handover", vec![]);
        std::fs::create_dir_all(&*live.root).unwrap();
        let mut status = crate::Status::new(&live.root, "test", 20, true);
        observer.bridge.release();
        observer.bridge.new_session();
        assert!(bridge.take().is_empty());
        assert!(observer.snapshot(&live.session).is_ok());
        bridge.take();
        status.set("session", json!("old"));
        bridge.fail("/disconnect", 0, 409);
        assert_eq!(crate::handover(&mut status, &mut observer.bridge), 3);
        observer.bridge.release();
        observer.bridge.new_session();
        observer.bridge.release();
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/disconnect"]);
        let terminal: Value = serde_json::from_slice(&std::fs::read(&status.file).unwrap()).unwrap();
        for key in ["session", "epoch", "place_id"] {
            assert_eq!(terminal[key], requests[0].2[key]);
        }
        assert_eq!(terminal["mode"], "read-only");
        assert_eq!(terminal["pid"], std::process::id());
        assert_eq!(terminal["state"], "handed-over-to-studio");
        assert_eq!(terminal["exit_reason"], "duplicate_login");
        assert_eq!(terminal["exit_code"], 3);
        assert!(terminal["ended"].is_number());
    }

    #[test]
    fn a_foreign_heartbeat_never_dispatches_an_operation_or_changes_the_owner() {
        let bridge = MockBridge::start();
        let mut observer = observer(bridge.port);
        let mut live = live("foreign-heartbeat", vec![]);
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        assert!(observer.snapshot(&live.session).is_ok());
        let session = observer.bridge.session().to_owned();
        bridge.take();
        observer.api_writable = true;
        observer.save_ready = true;
        bridge.answer("/heartbeat", 0, r#"{"ok":true,"session":"other","epoch":0,"operations":[{}]}"#);
        let result = observer.heartbeat(&mut live.session, &mut status, &live.root.join("stop"));
        assert!(matches!(result, Err(Failure::Paused(_))));
        assert!(!observer.api_writable && !observer.save_ready);
        assert_eq!(observer.bridge.session(), session);
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/heartbeat"]);
    }

    #[test]
    fn missing_epoch_does_not_authorize_a_script_write_or_save() {
        let bridge = MockBridge::start();
        let (mut live, mut observer) = two_writes("missing-epoch", &bridge);
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        let mut reply = json!({"ok":true, "complete":true, "outbound_paused":false,
            "restart_required":false, "snapshot_required":false, "operations":[]});
        reply["operations"] = json!([bridge.operations.lock().unwrap()[0].clone()]);
        bridge.answer("/heartbeat", 0, &reply.to_string());
        let result = observer.heartbeat(&mut live.session, &mut status, &live.root.join("stop"));
        assert!(matches!(result, Ok(None)));
        assert!(!observer.api_writable && !observer.save_ready);
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/heartbeat"]);
        assert_eq!(observer.sent[MAIN].0, "print(1)");
    }

    #[test]
    fn observer_save_requires_the_exact_live_edit_session_before_and_after_waiting() {
        use crate::save::{Saves, Ticket};

        let mut live = live("save-gates", vec![]);
        let _ = live.edits.as_ref().unwrap().try_iter().count();
        let stop = live.root.join("stop");
        for gate in ["session", "epoch", "place", "client_place", "read_only", "offline", "inventory",
                     "pause", "play", "switched", "unsent"] {
            let mut observer = observer(0);
            observer.initialized = true;
            observer.api_writable = true;
            observer.scanned_version = Some(live.session.doc.version);
            let mut status = crate::Status::new(&live.root, "main", 20, false);
            assert_eq!(status.value["save_version"], true);
            status.set("state", json!("live"));
            status.set("session", json!(observer.bridge.session()));
            status.set("epoch", json!(0));
            let mut body = json!({"op":"save_version", "place_id":20, "session":observer.bridge.session(),
                "epoch":0, "request_id":"123456789abcdef0123456789abcdef0"});
            live.session.client.place = 20;
            match gate {
                "session" => body["session"] = json!("tc11-s2"),
                "epoch" => body["epoch"] = json!(1),
                "place" => body["place_id"] = json!(21),
                "client_place" => live.session.client.place = 21,
                "read_only" => observer.read_only = true,
                "offline" => status.set("bridge_error", json!("bridge_unreachable")),
                "inventory" => observer.initialized = false,
                "pause" => observer.pause_until = Some(Instant::now() + Duration::from_secs(1)),
                "play" => status.set("mode", json!("play")),
                _ => {}
            }
            let ticket = Ticket::parse(&body).unwrap().unwrap();
            let mut saves = Saves::default();
            let (tx, rx) = std::sync::mpsc::channel();
            saves.enqueue(ticket, Instant::now(), tx);
            saves.advance(&mut live.session, &observer, &status, &stop);
            if matches!(gate, "switched" | "unsent") {
                assert!(rx.try_recv().is_err());
                if gate == "switched" {
                    observer.bridge.new_session();
                } else {
                    observer.last_heartbeat = Instant::now() + Duration::from_millis(1);
                    observer.whole_heartbeat = observer.last_heartbeat;
                    observer.save_ready = true;
                    live.session.client.unsynced.push("fixture".into());
                }
                saves.advance(&mut live.session, &observer, &status, &stop);
            }
            let (http, response) = rx.try_recv().unwrap();
            assert_eq!(http, 200);
            assert_eq!(response["state"], "blocked", "{gate}");
            assert!(live.edits.as_ref().unwrap().try_recv().is_err());
        }
    }

    // The next heartbeat goes out only after a second, and its answer can take longer on a busy computer.
    #[test]
    fn a_late_heartbeat_delays_a_save_and_never_ends_it() {
        use crate::save::{Saves, Ticket};
        use kiu_net::client::{SaveKind, SaveState};

        for sent in [false, true] {
            let mut live = live(&format!("late-heartbeat-{sent}"), vec![]);
            let _ = live.edits.as_ref().unwrap().try_iter().count();
            live.session.client.place = 20;
            let mut observer = observer(0);
            observer.initialized = true;
            observer.save_ready = true;
            observer.scanned_version = Some(live.session.doc.version);
            let mut status = crate::Status::new(&live.root, "test", 20, false);
            status.set("state", json!("live"));
            status.set("epoch", json!(0));
            status.set("session", json!(observer.bridge.session()));
            let stop = live.root.join("stop");
            let (mut saves, rx) = if sent {
                live.session.client.save = SaveState::Done { kind: SaveKind::Save, version: Some(43) };
                Saves::with_receipt(&observer, live.session.doc.version)
            } else {
                let body = json!({"op":"save_version", "place_id":20, "session":observer.bridge.session(),
                    "epoch":0, "request_id":"123456789abcdef0123456789abcdef0"});
                let (tx, rx) = std::sync::mpsc::channel();
                let mut saves = Saves::default();
                saves.enqueue(Ticket::parse(&body).unwrap().unwrap(), Instant::now(), tx);
                (saves, rx)
            };
            observer.api_writable = false;
            observer.last_heartbeat = Instant::now() - Duration::from_secs(5);
            observer.whole_heartbeat = observer.last_heartbeat;
            for _ in 0..3 {
                saves.advance(&mut live.session, &observer, &status, &stop);
                assert!(rx.try_recv().is_err(), "sent={sent}");
            }
            // The late answer arrives and the save goes on to its next check, which has no bridge here.
            std::thread::sleep(Duration::from_millis(2));
            observer.api_writable = true;
            observer.last_heartbeat = Instant::now();
            observer.whole_heartbeat = observer.last_heartbeat;
            saves.advance(&mut live.session, &observer, &status, &stop);
            assert!(rx.try_recv().is_err(), "a bridge that does not answer yet ends nothing, sent={sent}");
            status.set("alias", Value::Null);
            saves.advance(&mut live.session, &observer, &status, &stop);
            assert_eq!(rx.try_recv().unwrap().1["code"], if sent { "owner_unverified" } else { "bridge_not_ready" });
            assert!(live.edits.as_ref().unwrap().try_recv().is_err());
        }
    }

    #[test]
    fn only_the_observer_of_the_session_is_told_that_a_save_was_settled() {
        use crate::save::{Saves, Ticket};

        let mut live = live("settled", vec![]);
        live.session.client.place = 20;
        let mut observer = observer(0);
        observer.initialized = true;
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        status.set("state", json!("live"));
        status.set("epoch", json!(0));
        status.set("session", json!(observer.bridge.session()));
        for (session, state) in [("tc99-s9", "blocked"), (observer.bridge.session(), "settled")] {
            let body = json!({"op":"save_settled", "place_id":20, "session":session, "epoch":0,
                              "request_id":"123456789abcdef0123456789abcdef0"});
            let (tx, rx) = std::sync::mpsc::channel();
            let mut saves = Saves::default();
            saves.enqueue(Ticket::parse(&body).unwrap().unwrap(), Instant::now(), tx);
            saves.advance(&mut live.session, &observer, &status, &live.root.join("stop"));
            let response = rx.try_recv().unwrap().1;
            assert_eq!((&response["state"], &response["receipt_confirmed"]), (&json!(state), &json!(false)));
        }
    }

    #[test]
    fn an_edit_or_handoff_invalidates_a_receipt_even_after_another_scan() {
        for gate in ["scanned", "unsynced", "owner", "epoch"] {
            let mut live = live(&format!("receipt-{gate}"), vec![]);
            live.session.client.place = 20;
            let mut observer = observer(0);
            observer.initialized = true;
            observer.api_writable = true;
            observer.save_ready = true;
            observer.scanned_version = Some(live.session.doc.version);
            let mut status = crate::Status::new(&live.root, "test", 20, false);
            status.set("state", json!("live"));
            status.set("epoch", json!(0));
            status.set("session", json!(observer.bridge.session()));
            let original = observer.bridge.session().to_owned();
            let (mut saves, rx) = crate::save::Saves::with_receipt(&observer, live.session.doc.version);
            match gate {
                "scanned" => {
                    live.session.doc.version += 1;
                    observer.scanned_version = Some(live.session.doc.version);
                }
                "unsynced" => live.session.client.unsynced.push("fixture".into()),
                "owner" => {
                    observer.bridge.new_session();
                    status.set("session", json!(observer.bridge.session()));
                }
                "epoch" => status.set("epoch", json!(1)),
                _ => unreachable!(),
            }
            observer.last_heartbeat = Instant::now();
            observer.whole_heartbeat = observer.last_heartbeat;
            saves.advance(&mut live.session, &observer, &status, &live.root.join("stop"));
            let response = rx.try_recv().unwrap().1;
            assert_eq!(response["session"], original);
            assert_eq!(response["state"], "unconfirmed");
            assert_eq!(response["code"], if matches!(gate, "owner" | "epoch") {
                "session_unavailable"
            } else {
                "sync_changed"
            });
            assert_eq!(response["retryable"], false);
            assert!(response.get("version").is_none());
        }
    }

    #[test]
    fn no_edit_means_the_whole_place() {
        let mut model = live("whole-place", vec![]);
        let end = Instant::now() + Duration::from_secs(55);
        let mut ask = |body: Value| crate::api::handle(&mut model.session, false, &body, end);
        for (class, name) in [("Part", "Door"), ("ObjectValue", "Link"), ("Folder", "gameplay")] {
            ask(json!({"op":"create","class":class,"parent":"Workspace","name":name})).unwrap();
        }
        for path in [Value::Null, json!(""), json!(" "), json!("game"), json!("game."), json!([])] {
            for body in [
                json!({"op":"set","path":path,"properties":{"Attributes":{"Wave":5}}}),
                json!({"op":"delete","path":path}),
                json!({"op":"set","path":"Workspace.Door","properties":{"Parent":path}}),
            ] {
                assert!(ask(body.clone()).is_err(), "{body}");
            }
            if !path.is_null() {
                assert!(ask(json!({"op":"set","path":"Workspace.Link","properties":{"Value":path}})).is_err(), "{path}");
            }
        }
        for value in [json!({}), json!({"x":1,"y":2,"z":3}), json!({"Position":[1,2,3]})] {
            assert!(ask(json!({"op":"set","path":"Workspace.Door","properties":{"CFrame":value}})).is_err(), "{value}");
        }
        for (path, properties) in [
            ("game.Workspace.Door", json!({"CFrame":{"position":[1,2,3]}})),
            ("Workspace.Link", json!({"Value":"Workspace.Door"})),
            ("Workspace.Link", json!({"Value":null})),
            ("Workspace.Door", json!({"Parent":"Workspace.gameplay"})),
        ] {
            let done = ask(json!({"op":"set","path":path,"properties":properties})).unwrap();
            assert_eq!(done["local_ok"], true, "{done}");
        }
        // The name of a child of game that begins with these letters is not cut.
        assert!(ask(json!({"op":"get","path":"gameplay"})).unwrap_err().contains("gameplay"));
    }

    #[test]
    fn observer_does_not_report_local_create_set_or_luau_as_server_success() {
        let mut model = live("delivery", vec![]);
        let end = Instant::now() + Duration::from_secs(55);
        let create = json!({"op":"create","class":"Folder","parent":"Workspace","name":"Example"});
        assert!(crate::api::handle(&mut model.session, true, &create, end).is_err());
        assert!(crate::api::handle(&mut model.session, false, &create, Instant::now()).is_err());
        let invalid = json!({"op":"run","read_only":"false","code":"return 1"});
        assert!(crate::api::handle(&mut model.session, false, &invalid, end).is_err());
        for body in [
            create,
            json!({"op":"set","path":"Workspace.Example","properties":{"Name":"After"}}),
            json!({"op":"run","code":"workspace.After.Name = 'Again'"}),
        ] {
            let result = crate::api::handle(&mut model.session, false, &body, end).unwrap();
            assert_eq!(result["local_ok"], true, "{result}");
            assert_eq!(result["ok"], false);
            assert_eq!(result["server_confirmed"], false);
            assert_eq!(result["save_confirmed"], false);
            assert_eq!(result["delivery"]["batches"][0]["server_confirmed"], false);
        }
        let read = json!({"op":"run","code":"return workspace.Again.Name"});
        let result = crate::api::handle(&mut model.session, false, &read, end).unwrap();
        assert_eq!(result["ok"], true, "{result}");
        assert_eq!(result["value"], "Again");
        assert_eq!(result["delivery"]["status"], "not_needed");
    }

    fn door() -> Vec<RepOp> {
        vec![new(20, "Model", 13, vec![("Name", P::String("Door".into()))])]
    }

    #[test]
    fn a_cut_write_names_the_cause_and_the_attributes_that_had_not_left() {
        let mut model = live("cut-attributes", door());
        let end = Instant::now() + Duration::from_secs(17);
        model.written.store(0, Ordering::Release);
        let (edits, server, written) = (model.edits.take().unwrap(), model.server.clone(), model.written.clone());
        let network = std::thread::spawn(move || {
            assert!(matches!(edits.recv().unwrap(), LiveEdit::Attribute { id: 20, name, .. } if name == "Count"));
            // Both edits must be queued before the mock disconnects with only Count written.
            let next = edits.recv_timeout(Duration::from_secs(5)).unwrap();
            assert!(matches!(next, LiveEdit::Attribute { id: 20, name, .. } if name == "Label"));
            written.store(1, Ordering::Release);
            server.send(LiveEvent::Disconnected("closed by peer: error 1099511628036".into())).unwrap();
        });
        let set = json!({"op":"set", "path":"Workspace.Door", "properties":{"Attributes":{"Label":"ação", "Count":0.48}}});
        let result = crate::api::handle(&mut model.session, false, &set, end).unwrap();
        network.join().unwrap();
        let delivery = &result["delivery"];
        assert_eq!((&delivery["status"], &delivery["end_reason"]), (&json!("session_ended"), &json!("edit_unreadable")), "{result}");
        let batch = &delivery["batches"][0];
        assert_eq!((&batch["queued"], &batch["left"]), (&json!(2), &json!(1)), "{result}");
        assert_eq!(batch["not_left"], json!(["set Workspace.Door attribute \"Label\""]));

        std::fs::create_dir_all(&*model.root).unwrap();
        let mut status = crate::Status::new(&model.root, "test", 20, false);
        let session = &model.session;
        status.session_end(&session.client, session.end().unwrap(), "live", session.watch.live, Some(&session.watch));
        let ended = &status.value["last_end"];
        assert_eq!((&ended["reason"], &ended["server_code"], &ended["stage"], &ended["not_left"]),
                   (&json!("edit_unreadable"), &json!(260), &json!("live"), &json!(1)), "{ended}");
        assert_eq!((&ended["last_batch"]["op"], &ended["last_batch"]["edits"], &ended["last_batch"]["left"]), (&json!("set"), &json!(2), &json!(1)));
        let log = std::fs::read_to_string(model.root.join("tc-test.log")).unwrap();
        assert!(log.contains("session_end") && log.contains("edit_unreadable") && !log.contains("Door"), "{log}");
    }

    #[test]
    fn a_write_says_what_left_and_the_first_edit_that_did_not_go() {
        let mut model = live("stages", door());
        let end = || Instant::now() + Duration::from_secs(17);
        let mut set = |properties: Value| crate::api::handle(&mut model.session, false,
            &json!({"op":"set", "path":"Workspace.Door", "properties":properties}), end());
        for name in ["", "with space", "RBXSecret"] {
            assert!(set(json!({"Attributes":{"Good":1, name:2}})).unwrap_err().contains("attribute name"), "{name}");
        }
        let result = set(json!({"Attributes":{"Good":1, "Text":""}})).unwrap();
        let batch = &result["delivery"]["batches"][0];
        assert_eq!((&batch["queued"], &batch["left"], &batch["first_error"]), (&json!(2), &json!(2), &Value::Null), "{result}");
        assert!(batch["send_ms"].is_u64() && batch["run_ms"].is_u64());
        assert_eq!(result["delivery"]["status"], "unconfirmed");

        // The network side answers after the edit left the document. The write waits for it.
        model.written.store(2, Ordering::Release);
        let _ = model.edits.as_ref().unwrap().try_iter().count();
        let (edits, server, written) = (model.edits.take().unwrap(), model.server.clone(), model.written.clone());
        let network = std::thread::spawn(move || {
            let _ = edits.recv().unwrap();
            server.send(LiveEvent::EditFailed { id: 20, property: Some("Name".into()), error: "Model.Name is not replicated by this server".into() }).unwrap();
            written.store(3, Ordering::Release);
        });
        let result = crate::api::handle(&mut model.session, false,
            &json!({"op":"set", "path":"Workspace.Door", "properties":{"Name":"Gate"}}), end()).unwrap();
        network.join().unwrap();
        let batch = &result["delivery"]["batches"][0];
        assert_eq!(batch["first_error"], json!({"target":"Workspace.Gate", "property":"Name", "reason":"Model.Name is not replicated by this server"}), "{result}");
        assert_eq!((&result["delivery"]["status"], &batch["omitted"]), (&json!("partial"), &json!(1)));
        assert_eq!(crate::unsent(&model.session.client)["count"], 1, "the status names what holds a save");
    }

    #[test]
    fn a_deletion_is_counted_and_a_settled_copy_says_since_when() {
        let mut model = live("settled", vec![named(20, "Folder", 13, "Box"), named(21, "Part", 20, "In")]);
        let result = crate::api::handle(&mut model.session, false, &json!({"op":"delete", "path":"Workspace.Box"}),
                                        Instant::now() + Duration::from_secs(17)).unwrap();
        assert_eq!((&result["descendants"], &result["delivery"]["batches"][0]["removed"]), (&json!(1), &json!(1)), "{result}");
        let past = Instant::now() - Duration::from_secs(9);
        model.session.watch.moved = past;
        model.session.watch.idle = Some(past);
        model.session.pump(Duration::ZERO);
        let copy = model.session.settled("tc1-s1");
        assert_eq!((&copy["session"], &copy["outgoing"]), (&json!("tc1-s1"), &json!(0)));
        assert!(copy["still_s"].as_f64() >= Some(9.0) && copy["idle_s"].as_f64() >= Some(9.0), "{copy}");
        model.remote(vec![named(30, "Folder", 13, "Late")]);
        assert!(model.session.settled("")["still_s"].as_f64() < Some(9.0), "the copy was still loading");
        model.written.store(0, Ordering::Release);
        model.session.pump(Duration::ZERO);
        let copy = model.session.settled("");
        assert!(copy["idle_s"].is_null() && copy["outgoing"].as_u64() > Some(0), "{copy}");
    }

    #[test]
    fn what_only_this_copy_can_have_never_holds_a_save() {
        let mut model = live("local-service", vec![]);
        let code = "local s = game:GetService('RunService') local f = Instance.new('Folder') f.Parent = s \
                    game:GetService('HttpService') f.Name = 'Kept' s.Name = 'Run Service'";
        let result = crate::api::handle(&mut model.session, false, &json!({"op":"run", "code":code}),
                                        Instant::now() + Duration::from_secs(17)).unwrap();
        assert_eq!(result["local_ok"], true, "{result}");
        assert!(model.session.client.unsynced.is_empty(), "{:?}", model.session.client.unsynced);
        assert_eq!(crate::unsent(&model.session.client), Value::Null);
        assert_eq!(model.edits.as_ref().unwrap().try_iter().count(), 0);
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

    // Records requests, hands out one queued op to a /heartbeat, and keeps the bridge's inbound
    // rules an observer can run into: the request and record limits, a record measured as Python
    // writes it, chunks put back together, a snapshot that has to be whole, one session at a time,
    // a request it took answered again from what it kept of it. Its thread ends with it.
    struct MockBridge {
        port: u16,
        // (endpoint, X-Studio-Workflow-Key, body)
        requests: Arc<Mutex<Vec<(String, String, Value)>>>,
        operations: Arc<Mutex<Vec<Value>>>,
        // path -> source, as the last whole snapshot and the changes after it left them
        files: Arc<Mutex<HashMap<String, String>>>,
        // (endpoint, requests to let through first, status), each used once; status 0 takes the
        // request and loses the answer, BUSY takes nothing and asks for the request again
        faults: Arc<Mutex<Vec<(String, usize, u16)>>>,
        // the most a record may be, 16 MB unless a test asks for less
        limit: Arc<AtomicUsize>,
        // the most a request may be, 768 KiB unless a test asks for less
        body_limit: Arc<AtomicUsize>,
        // (endpoint, requests to let through first, body), each used once: the answer to a request
        // the mock took, in place of its own
        answers: Arc<Mutex<Vec<(String, usize, String)>>>,
        // the thread that answers; None only while `start` builds the mock
        _served: Option<Served>,
    }

    #[derive(Default)]
    struct Inventory {
        session: String,
        expected: usize,
        complete: bool,
        // path -> the record as the bridge stores it
        staging: HashMap<String, Value>,
        transfers: HashMap<String, Vec<Option<String>>>,
    }

    // What the bridge keeps of a request it took. The same request is answered with `answer`
    // again and does nothing more; its identity with another content is refused.
    struct Taken {
        // session, epoch, request id
        identity: (String, u64, String),
        // a hash of the endpoint and the body, so a large batch is not kept twice
        content: u64,
        answer: String,
    }

    // the bridge keeps them for two minutes; a repeat follows its request at once
    const KEPT: usize = 32;
    // a fault that is no HTTP status: the bridge is busy
    const BUSY: u16 = 1;
    // what the mock's thread panics with for a request it cannot read
    const UNREAD: &str = "the mock bridge could not read a request";

    const TOO_LARGE: &str = "Script record exceeds the 16 MB bridge limit; edit or split it in Studio";

    // Python's `json.dumps(value, ensure_ascii=False)`, which the bridge measures a record by:
    // ", " between items and ": " after a name, where the observer's own JSON has no space.
    fn dumped(value: &Value) -> String {
        match value {
            Value::Array(items) => format!("[{}]", items.iter().map(dumped).collect::<Vec<_>>().join(", ")),
            Value::Object(members) => {
                let members: Vec<String> = members.iter().map(|(name, item)| format!("{}: {}", Value::from(name.as_str()), dumped(item))).collect();
                format!("{{{}}}", members.join(", "))
            }
            scalar => scalar.to_string(),
        }
    }

    // what the bridge measures of a record: (as it arrives, as it is stored)
    fn python(record: &Record<'_>) -> (usize, usize) {
        let arrived = serde_json::to_value(record).unwrap();
        let stored = checked(&arrived, usize::MAX).unwrap();
        (dumped(&arrived).len(), dumped(&stored).len())
    }

    // Measures the record as it arrives and gives it as the bridge stores it. The bridge measures
    // that one too: a change at once, a snapshot record at `/snapshot/finish`.
    fn checked(record: &Value, limit: usize) -> Result<Value, String> {
        let (Some(path), Some(source)) = (record["path"].as_str(), record["source"].as_str()) else {
            return Err("Expected a Luau source record".into());
        };
        if dumped(record).len() > limit {
            return Err(TOO_LARGE.into());
        }
        Ok(json!({
            "path": path,
            "source": source,
            "instance_path": record["instance_path"],
            "metadata": record["metadata"],
            "native_path": null,
            "sync_status": record["sync_status"],
        }))
    }

    // a change, whole or in pieces
    fn checked_twice(record: &Value, limit: usize) -> Result<Value, String> {
        let stored = checked(record, limit)?;
        if dumped(&stored).len() > limit {
            return Err(TOO_LARGE.into());
        }
        Ok(stored)
    }

    fn text_of(record: &Value, member: &str) -> String {
        record[member].as_str().unwrap_or_default().to_string()
    }

    // what is set for the request to `endpoint` that follows the ones to let through
    fn take_planned<T>(planned: &Mutex<Vec<(String, usize, T)>>, endpoint: &str) -> Option<T> {
        let mut planned = planned.lock().unwrap();
        let index = planned.iter().position(|(target, ..)| target.as_str() == endpoint)?;
        if planned[index].1 > 0 {
            planned[index].1 -= 1;
            return None;
        }
        Some(planned.remove(index).2)
    }

    impl Inventory {
        fn receive(&mut self, endpoint: &str, payload: &Value, files: &Mutex<HashMap<String, String>>, queued: &Mutex<Vec<Value>>, limit: usize) -> Result<Value, String> {
            let session = payload["session"].as_str().unwrap_or_default();
            if endpoint == "/snapshot/start" {
                if !self.session.is_empty() && self.session != session {
                    return Err("Another observer session is already active for this place".into());
                }
                *self = Inventory { session: session.into(), expected: payload["count"].as_u64().unwrap_or(0) as usize, ..Default::default() };
                return Ok(json!({ "ok": true }));
            }
            if self.session != session {
                return Err("Observer must start a new complete snapshot".into());
            }
            match endpoint {
                "/disconnect" => *self = Inventory::default(),
                // one queued write to a heartbeat, the oldest first
                "/heartbeat" => {
                    let mut queued = queued.lock().unwrap();
                    let count = queued.len().min(1);
                    let handed: Vec<Value> = queued.drain(..count).collect();
                    return Ok(json!({ "ok": true, "operations": handed, "complete": self.complete,
                        "epoch": payload["epoch"], "outbound_paused": false, "snapshot_required": !self.complete,
                        "restart_required": false, "sync_issues": [], "package_exports": [] }));
                }
                "/snapshot/batch" => {
                    let records: Vec<Value> = payload["scripts"].as_array().into_iter().flatten().map(|record| checked(record, limit)).collect::<Result<_, _>>()?;
                    self.staging.extend(records.into_iter().map(|record| (text_of(&record, "path"), record)));
                }
                "/snapshot/finish" => {
                    if self.staging.len() != self.expected {
                        return Err(format!("Incomplete snapshot: {} / {}", self.staging.len(), self.expected));
                    }
                    // a stored record is `, "native_path": null` longer than the one that arrived
                    if self.staging.values().any(|record| dumped(record).len() > limit) {
                        return Err(TOO_LARGE.into());
                    }
                    *files.lock().unwrap() = std::mem::take(&mut self.staging).into_iter().map(|(path, record)| (path, text_of(&record, "source"))).collect();
                    self.complete = true;
                }
                "/changes" => {
                    if !self.complete {
                        return Err("Complete the initial snapshot before sending changes".into());
                    }
                    // nothing of a request is kept when one of its records is refused
                    let records: Vec<Value> = payload["scripts"].as_array().into_iter().flatten().map(|record| checked_twice(record, limit)).collect::<Result<_, _>>()?;
                    let mut files = files.lock().unwrap();
                    files.extend(records.iter().map(|record| (text_of(record, "path"), text_of(record, "source"))));
                    for path in payload["deleted"].as_array().into_iter().flatten() {
                        files.remove(path.as_str().unwrap_or_default());
                    }
                }
                "/record/chunk" => {
                    let target = payload["endpoint"].as_str().unwrap_or_default();
                    let (position, total) = (payload["position"].as_u64().unwrap_or(0) as usize, payload["total"].as_u64().unwrap_or(0) as usize);
                    let text = payload["text"].as_str().unwrap_or_default();
                    if !(1..=total).contains(&position) || total > 100 || text.len() > 200_000 || !matches!(target, "/snapshot/batch" | "/changes") {
                        return Err("Invalid chunk".into());
                    }
                    if target == "/changes" && !self.complete {
                        return Err("Snapshot incomplete".into());
                    }
                    let transfer = payload["transfer"].as_str().unwrap_or_default();
                    let pieces = self.transfers.entry(transfer.to_string()).or_insert_with(|| vec![None; total]);
                    if pieces.len() != total {
                        return Err("Inconsistent chunks".into());
                    }
                    pieces[position - 1] = Some(text.to_string());
                    if pieces.iter().all(Option::is_some) {
                        let whole: String = pieces.iter().flatten().map(String::as_str).collect();
                        self.transfers.remove(transfer);
                        let record: Value = serde_json::from_str(&whole).map_err(|_| "Invalid record".to_string())?;
                        if target == "/changes" {
                            let record = checked_twice(&record, limit)?;
                            files.lock().unwrap().insert(text_of(&record, "path"), text_of(&record, "source"));
                        } else {
                            let record = checked(&record, limit)?;
                            self.staging.insert(text_of(&record, "path"), record);
                        }
                    }
                }
                _ => {}
            }
            Ok(json!({ "ok": true }))
        }
    }

    impl MockBridge {
        fn start() -> MockBridge {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            let mut bridge = MockBridge {
                port,
                requests: Default::default(),
                operations: Default::default(),
                files: Default::default(),
                faults: Default::default(),
                limit: Arc::new(AtomicUsize::new(16_000_000)),
                body_limit: Arc::new(AtomicUsize::new(768 * 1024)),
                answers: Default::default(),
                _served: None,
            };
            let (kept, queued, files, faults) = (bridge.requests.clone(), bridge.operations.clone(), bridge.files.clone(), bridge.faults.clone());
            let (limit, body_limit, answers) = (bridge.limit.clone(), bridge.body_limit.clone(), bridge.answers.clone());
            let mut inventory = Inventory::default();
            let mut taken: Vec<Taken> = Vec::new();
            bridge._served = Some(Served::start(listener, move |mut stream, input| {
                let mut reader = BufReader::new(input);
                let mut line = String::new();
                reader.read_line(&mut line).expect(UNREAD);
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
                reader.read_exact(&mut body).expect(UNREAD);
                let payload: Value = serde_json::from_slice(&body).expect(UNREAD);
                let identity = (text_of(&payload, "session"), payload["epoch"].as_u64().unwrap_or(0), text_of(&payload, "request_id"));
                let mut hasher = DefaultHasher::new();
                (endpoint.as_str(), body.as_slice()).hash(&mut hasher);
                let content = hasher.finish();
                // the bridge answers a request it has already taken from what it kept of it
                let again = taken.iter().find(|entry| entry.identity == identity).map(|entry| (entry.content, entry.answer.clone()));
                let fault = if again.is_some() { None } else { take_planned(&faults, &endpoint) };
                let (status, text) = if length > body_limit.load(Ordering::Relaxed) {
                    (413, json!({ "error": "Batch must be between 1 and 768 KiB" }).to_string())
                } else if let Some((known, answer)) = again {
                    if known == content {
                        (200, answer)
                    } else {
                        (409, json!({ "error": "Request identity was reused with different content" }).to_string())
                    }
                } else if fault == Some(BUSY) {
                    (200, json!({ "ok": true, "retry": true, "retry_after_seconds": 0.1 }).to_string())
                } else if let Some(status) = fault.filter(|status| *status != 0) {
                    (status, json!({ "error": "refused by the test" }).to_string())
                } else {
                    match inventory.receive(&endpoint, &payload, &files, &queued, limit.load(Ordering::Relaxed)) {
                        Ok(reply) => {
                            // an answer the test set stands for the mock's own, unless this one is lost
                            let planned = if fault == Some(0) { None } else { take_planned(&answers, &endpoint) };
                            let answer = planned.unwrap_or_else(|| reply.to_string());
                            if taken.len() == KEPT {
                                taken.remove(0);
                            }
                            taken.push(Taken { identity, content, answer: answer.clone() });
                            (200, answer)
                        }
                        Err(error) => (409, json!({ "error": error }).to_string()),
                    }
                };
                kept.lock().unwrap().push((endpoint, key, payload));
                if fault == Some(0) {
                    return;
                }
                let _ = write!(stream, "HTTP/1.1 {status} Mock\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len());
            }));
            bridge
        }

        fn take(&self) -> Vec<(String, String, Value)> {
            std::mem::take(&mut *self.requests.lock().unwrap())
        }

        // the request to `endpoint` that follows `passing` more of them gets `status`
        fn fail(&self, endpoint: &str, passing: usize, status: u16) {
            self.faults.lock().unwrap().push((endpoint.to_string(), passing, status));
        }

        // the request to `endpoint` that follows `passing` more of them finds the bridge busy
        fn busy(&self, endpoint: &str, passing: usize) {
            self.fail(endpoint, passing, BUSY);
        }

        fn holds(&self) -> HashMap<String, String> {
            self.files.lock().unwrap().clone()
        }

        fn limit_records(&self, bytes: usize) {
            self.limit.store(bytes, Ordering::Relaxed);
        }

        fn limit_bodies(&self, bytes: usize) {
            self.body_limit.store(bytes, Ordering::Relaxed);
        }

        // the request to `endpoint` that follows `passing` more of them is taken and answered `body`
        fn answer(&self, endpoint: &str, passing: usize, body: &str) {
            self.answers.lock().unwrap().push((endpoint.to_string(), passing, body.to_string()));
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
            whole_heartbeat: Instant::now(),
            call: Default::default(),
            pause_until: None,
            read_only: false,
            api_writable: false,
            save_ready: false,
        }
    }

    // (deleted, changed) paths
    fn sync(observer: &mut Observer, session: &Session) -> (Vec<String>, Vec<String>) {
        let (mut deleted, changed) = observer.changes(session).unwrap_or_else(|error| panic!("{error}"));
        for path in &deleted {
            observer.sent.remove(path);
        }
        // a BTreeMap's keys come out sorted
        let paths: Vec<String> = changed.keys().cloned().collect();
        for (path, script) in changed {
            observer.acknowledge(path, script);
        }
        deleted.sort();
        (deleted, paths)
    }

    // true when the observer counts as sent exactly what the bridge holds
    fn agree(observer: &Observer, bridge: &MockBridge) -> bool {
        let sent: HashMap<String, String> = observer.sent.iter().map(|(path, (source, _))| (path.clone(), source.clone())).collect();
        sent == bridge.holds()
    }

    // "" when the bridge took it
    fn refusal<T>(result: Result<T, Failure>) -> String {
        match result {
            Ok(_) => String::new(),
            Err(failure) => failure.to_string(),
        }
    }

    // A script only this document has: the scan reads its text from the document, so a large text
    // never goes through the mock session.
    fn local(session: &mut Session, service: &str, name: &str, source: &str) -> Ref {
        let parent = session.doc.resolve(service).unwrap();
        session.doc.insert_builder(InstanceBuilder::new("ModuleScript").with_name(name).with_property("Source", Variant::String(source.to_string())), parent)
    }

    #[test]
    fn duplicate_encoded_paths_cannot_replace_a_script_in_a_snapshot_or_delta() {
        let mut live = live("duplicate-encoded-paths", vec![]);
        let mut observer = observer(1);
        local(&mut live.session, "ReplicatedStorage", "", "return 1");
        sync(&mut observer, &live.session);
        local(&mut live.session, "ReplicatedStorage", "\0", "return 2");
        assert_eq!(refusal(observer.snapshot(&live.session)), "script_path_collision");
        assert_eq!(refusal(observer.flush(&live.session, true)), "script_path_collision");
        assert_eq!(observer.sent["ReplicatedStorage/%00.luau"].0, "return 1");
    }

    fn wire<'a>(path: &'a str, source: &'a str, metadata: &'a Value) -> Record<'a> {
        Record { path, instance_path: "ReplicatedStorage.Record", source, sync_status: "Bridge", metadata }
    }

    // what the bridge measures of the record the next flush sends for `path`
    fn measured(observer: &mut Observer, session: &Session, path: &str) -> (usize, usize) {
        let (_, changed) = observer.changes(session).unwrap_or_else(|error| panic!("{error}"));
        python(&crate::record(&observer.layout, path, &changed[path]))
    }

    // as a change, or as a whole snapshot; it does not measure first, so only the bridge can refuse
    fn deliver(link: &mut Bridge, snapshot: bool, records: &[Record<'_>]) -> Result<(), Failure> {
        if !snapshot {
            return link.send_batches("/changes", records);
        }
        link.new_snapshot();
        link.post("/snapshot/start", json!({ "count": records.len() }))?;
        link.send_batches("/snapshot/batch", records)?;
        link.post("/snapshot/finish", json!({})).map(|_| ())
    }

    // a link to a bridge that holds a whole, empty snapshot, so it takes changes
    fn linked(bridge: &MockBridge) -> Bridge {
        let mut link = Bridge::new(bridge.port, "key".into(), 20, "link".into());
        link.new_snapshot();
        assert!(link.post("/snapshot/start", json!({ "count": 0 })).is_ok() && link.post("/snapshot/finish", json!({})).is_ok());
        bridge.take();
        link
    }

    // Sends records of these sizes on the wire as changes: the refusal, and each request as
    // "endpoint scripts".
    fn sent_as(link: &mut Bridge, bridge: &MockBridge, sizes: &[usize]) -> (String, Vec<String>) {
        let metadata = json!({ "class": "ModuleScript" });
        let paths: Vec<String> = (0..sizes.len()).map(|index| format!("ReplicatedStorage/R{index}.luau")).collect();
        let texts: Vec<String> =
            paths.iter().zip(sizes).map(|(path, bytes)| "a".repeat(*bytes - serde_json::to_string(&wire(path, "", &metadata)).unwrap().len())).collect();
        let records: Vec<Record<'_>> = paths.iter().zip(&texts).map(|(path, text)| wire(path, text, &metadata)).collect();
        let message = refusal(link.send_batches("/changes", &records));
        let requests: Vec<String> =
            bridge.take().iter().map(|(endpoint, _, body)| format!("{endpoint} {}", body["scripts"].as_array().map_or(0, Vec::len))).collect();
        (message, requests)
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
        // the bridge hands out one write to a heartbeat
        for _ in 0..2 {
            assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &live.root.join("stop")), Ok(None)));
        }
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/heartbeat", "/operation/result", "/heartbeat", "/changes", "/operation/result"]);
        assert_eq!([&requests[0].2["operation_chunks"], &requests[0].2["package_exports"]], [&json!(true), &json!(false)]);
        assert_eq!(
            [&requests[1].2["id"], &requests[1].2["outcome"], &requests[1].2["details"]["write_attempted"]],
            [&json!("stale"), &json!("rejected"), &json!(false)]
        );
        assert_eq!([&requests[3].2["scripts"][0]["path"], &requests[3].2["scripts"][0]["source"]], [&json!(path), &json!("print('files')")]);
        assert_eq!(
            requests[4].2["details"],
            json!({ "message": "Source confirmed by the Team Create server", "write_attempted": true }),
            "{}",
            requests[4].2
        );
        assert_eq!([&requests[4].2["id"], &requests[4].2["outcome"]], [&json!("write"), &json!("applied")]);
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
        let (first, (_, changed)) = best(1, || observer.changes(&live.session).unwrap_or_else(|error| panic!("{error}")));
        println!("place: {} instances, {} scripts", live.session.client.model.instance_count(), changed.len());
        println!("first scan (every script is new to the bridge): {first:?}");
        let (records, _) = best(3, || {
            let scan = observer.scan(&live.session).unwrap_or_else(|error| panic!("{error}"));
            scan.iter().map(|(path, script)| serde_json::to_string(&crate::record(&observer.layout, path, script)).map_or(0, |text| text.len())).sum::<usize>()
        });
        println!("snapshot records written, tree unchanged: {records:?}");
        for (path, script) in changed {
            observer.acknowledge(path, script);
        }
        let (unchanged, quiet) = best(5, || {
            let (deleted, changed) = observer.changes(&live.session).unwrap_or_else(|error| panic!("{error}"));
            deleted.is_empty() && changed.is_empty()
        });
        assert!(quiet);
        println!("flush tick, nothing changed: {unchanged:?}");
        let mut ticks = Duration::ZERO;
        for step in 0..5 {
            live.remote(vec![RepOp::ChangeProperty { id: 17, name: "CloudEditPlayerActive".into(), value: P::Bool(step % 2 == 0) }]);
            let started = Instant::now();
            let (deleted, changed) = observer.changes(&live.session).unwrap_or_else(|error| panic!("{error}"));
            ticks += started.elapsed();
            assert!(deleted.is_empty() && changed.is_empty());
        }
        println!("flush tick after an unrelated remote change: {:?}", ticks / 5);
        let mut ticks = Duration::ZERO;
        for step in 0..5 {
            live.remote(vec![named(900_000 + step, "Part", 13, "Dropped")]);
            let started = Instant::now();
            let (deleted, changed) = observer.changes(&live.session).unwrap_or_else(|error| panic!("{error}"));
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

    // a record over the limit used to be left out of the request and still counted as sent
    #[test]
    fn a_record_the_bridge_cannot_take_fails_the_flush_and_is_not_counted_as_sent() {
        let bridge = MockBridge::start();
        let mut live = live("oversized-change", vec![script(101, "Script", 14, "Main", "print(1)"), script(103, "ModuleScript", 15, "Util", "return {}")]);
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        bridge.take();
        observer.bridge.limit_records(2_000);
        bridge.limit_records(2_000);
        let (util, big) = ("ReplicatedStorage/Util.luau", "ServerScriptService/Big.luau");

        live.remote(vec![RepOp::ChangeProperty { id: 103, name: "Source".into(), value: P::String("return 1".into()) }]);
        // the text is within the limit; the record around it is not
        let added = local(&mut live.session, "ServerScriptService", "Big", &"a".repeat(2_000));
        let message = refusal(observer.flush(&live.session, true));
        assert!(message.contains(big) && message.contains("16 MB") && message.len() < 200, "{message}");
        assert!(bridge.take().is_empty(), "Util waits in the same request: it does not go out alone");
        assert_eq!(observer.sent[util].0, "return {}");
        assert!(!observer.sent.contains_key(big) && agree(&observer, &bridge));
        // a failed flush is not a finished scan
        assert!(observer.flush(&live.session, false).is_err());
        assert!(bridge.take().is_empty());

        live.session.doc.set_prop(added, "Source", Some(Variant::String("return 2".into())));
        assert_eq!(observer.flush(&live.session, true).ok(), Some(2));
        assert_eq!((observer.sent[util].0.as_str(), observer.sent[big].0.as_str()), ("return 1", "return 2"));
        assert!(agree(&observer, &bridge));
    }

    #[test]
    fn a_snapshot_with_a_record_the_bridge_cannot_take_is_never_started() {
        let bridge = MockBridge::start();
        let mut live = live("oversized-snapshot", vec![script(101, "Script", 14, "Main", "print(1)")]);
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(1));
        bridge.take();
        observer.bridge.limit_records(2_000);
        bridge.limit_records(2_000);
        let big = "ServerScriptService/Big.luau";

        // over the limit on its own, then well under it until its escapes are written
        let added = local(&mut live.session, "ServerScriptService", "Big", "");
        for text in ["a".repeat(2_001), "\n".repeat(1_000), "\u{1}".repeat(400)] {
            live.session.doc.set_prop(added, "Source", Some(Variant::String(text)));
            let message = refusal(observer.snapshot(&live.session));
            assert!(message.contains(big) && message.contains("16 MB") && message.len() < 200, "{message}");
            // the bridge is not told a snapshot began, so the one it has stays whole
            assert!(bridge.take().is_empty());
            assert!(observer.sent.len() == 1 && agree(&observer, &bridge));
        }

        live.session.doc.set_prop(added, "Source", Some(Variant::String("a".repeat(1_000))));
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        assert!(observer.initialized && agree(&observer, &bridge));
        assert_eq!(observer.sent[big].0.len(), 1_000);
    }

    // The renamed record fits the limit as it arrives and is one byte over as the bridge stores
    // it. The deletion of the old path used to go before any record was measured.
    #[test]
    fn a_rename_the_bridge_would_refuse_keeps_the_old_path() {
        let bridge = MockBridge::start();
        let mut live = live("oversized-rename", vec![script(101, "Script", 14, "Main", "print(1)"), script(103, "ModuleScript", 15, "Util", "return {}")]);
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        bridge.take();
        let (util, renamed) = ("ReplicatedStorage/Util.luau", "ReplicatedStorage/Renamed.luau");

        live.remote(vec![RepOp::ChangeProperty { id: 103, name: "Name".into(), value: P::String("Renamed".into()) }]);
        let (arrived, stored) = measured(&mut observer, &live.session, renamed);
        assert_eq!(stored, arrived + 21);
        observer.bridge.limit_records(stored - 1);
        bridge.limit_records(stored - 1);
        let (version, held) = (observer.scanned_version, bridge.holds());
        let message = refusal(observer.flush(&live.session, true));
        assert!(message.contains(renamed) && message.contains("16 MB") && message.len() < 200, "{message}");
        assert!(bridge.take().is_empty(), "no request, not even the deletion");
        assert!(bridge.holds() == held && held[util] == "return {}");
        assert!(observer.sent.contains_key(util) && !observer.sent.contains_key(renamed) && agree(&observer, &bridge));
        assert!(observer.scanned_version == version && version != Some(live.session.doc.version));

        // one byte less of text, and the stored record is exactly the limit
        live.remote(vec![RepOp::ChangeProperty { id: 103, name: "Source".into(), value: P::String("return 1".into()) }]);
        assert_eq!(measured(&mut observer, &live.session, renamed).1, stored - 1);
        assert_eq!(observer.flush(&live.session, false).ok(), Some(2));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/changes", "/changes"]);
        assert_eq!(requests[0].2["deleted"], json!([util]));
        assert_eq!(requests[1].2["scripts"][0]["path"], json!(renamed));
        assert!(!bridge.holds().contains_key(util) && bridge.holds()[renamed] == "return 1" && agree(&observer, &bridge));
    }

    // the records ahead of a refused one used to go out before it was measured
    #[test]
    fn nothing_of_a_flush_goes_out_when_a_later_record_is_refused() {
        let bridge = MockBridge::start();
        let mut live = live("oversized-later", vec![script(101, "Script", 14, "Main", "print(1)")]);
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(1));
        bridge.take();
        observer.bridge.limit_records(250_000);
        bridge.limit_records(250_000);
        let big = "ServerScriptService/Big.luau";

        // some 200 KB each: A and B fill a request that comes before Big's
        for name in ["A", "B", "C"] {
            local(&mut live.session, "ReplicatedStorage", name, &format!("-- {name}\n{}", "x".repeat(200_000)));
        }
        let added = local(&mut live.session, "ServerScriptService", "Big", &"x".repeat(250_000));
        let message = refusal(observer.flush(&live.session, true));
        assert!(message.contains(big) && message.contains("16 MB") && message.len() < 200, "{message}");
        assert!(bridge.take().is_empty());
        assert!(observer.sent.len() == 1 && agree(&observer, &bridge));
        assert!(observer.scanned_version != Some(live.session.doc.version));

        live.session.doc.set_prop(added, "Source", Some(Variant::String("return 1".into())));
        assert_eq!(observer.flush(&live.session, true).ok(), Some(4));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/changes", "/changes"]);
        assert_eq!([requests[0].2["scripts"].as_array().map(Vec::len), requests[1].2["scripts"].as_array().map(Vec::len)], [Some(2), Some(2)]);
        assert!(observer.sent.len() == 5 && agree(&observer, &bridge));
    }

    // the observer's limit is left at 16 MB, so only the bridge refuses
    #[test]
    fn a_record_only_the_bridge_refuses_is_not_counted_as_sent_and_a_fresh_session_recovers() {
        let bridge = MockBridge::start();
        let mut live = live("refused-size", vec![script(101, "Script", 14, "Main", "print(1)"), script(103, "ModuleScript", 15, "Util", "return {}")]);
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        bridge.take();
        bridge.limit_records(1_000);
        let util = "ReplicatedStorage/Util.luau";

        live.remote(vec![RepOp::ChangeProperty { id: 103, name: "Source".into(), value: P::String("x".repeat(1_000)) }]);
        let message = refusal(observer.flush(&live.session, true));
        assert!(message.starts_with("/changes: 409") && message.contains("bridge limit"), "{message}");
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/changes"]);
        assert!(observer.sent[util].0 == "return {}" && agree(&observer, &bridge));
        assert!(observer.scanned_version != Some(live.session.doc.version));

        // what `run` does with a failure; the snapshot is refused too, and the last whole one stays
        let _ = observer.bridge.post_quiet("/disconnect", json!({}));
        observer.bridge.new_session();
        let message = refusal(observer.snapshot(&live.session));
        assert!(message.starts_with("/snapshot/batch: 409") && message.contains("bridge limit"), "{message}");
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/disconnect", "/snapshot/start", "/snapshot/batch"]);
        assert_eq!(bridge.holds()[util], "return {}");

        live.remote(vec![RepOp::ChangeProperty { id: 103, name: "Source".into(), value: P::String("return 1".into()) }]);
        let _ = observer.bridge.post_quiet("/disconnect", json!({}));
        observer.bridge.new_session();
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        assert!(observer.sent[util].0 == "return 1" && agree(&observer, &bridge));
    }

    #[test]
    fn a_refused_request_leaves_every_change_of_the_flush_to_send_again() {
        let bridge = MockBridge::start();
        let mut live = live("refused-batch", vec![script(101, "Script", 14, "Main", "print(1)")]);
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(1));
        bridge.take();
        let main = "ServerScriptService/Main.legacy.luau";

        live.remote(vec![RepOp::ChangeProperty { id: 101, name: "Source".into(), value: P::String("print(2)".into()) }]);
        // some 200 KB each: A and B fill a request, C and Main go in a second one
        for name in ["A", "B", "C"] {
            local(&mut live.session, "ReplicatedStorage", name, &format!("-- {name}\n{}", "x".repeat(200_000)));
        }
        bridge.fail("/changes", 1, 500);
        let message = refusal(observer.flush(&live.session, true));
        assert!(message.starts_with("/changes: 500"), "{message}");
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/changes", "/changes"]);
        assert_eq!([requests[0].2["scripts"].as_array().map(Vec::len), requests[1].2["scripts"].as_array().map(Vec::len)], [Some(2), Some(2)]);
        // the bridge took A and B; nothing counts as sent before it has taken the whole flush
        assert_eq!(bridge.holds().len(), 3);
        assert_eq!((observer.sent.len(), observer.sent[main].0.as_str()), (1, "print(1)"));
        assert!(observer.scanned_version != Some(live.session.doc.version));

        // what `run` does with a failure: the session is given up and a fresh one sends a snapshot
        let _ = observer.bridge.post_quiet("/disconnect", json!({}));
        observer.bridge.new_session();
        assert_eq!(observer.snapshot(&live.session).ok(), Some(4));
        assert!(agree(&observer, &bridge) && observer.sent[main].0 == "print(2)");
    }

    #[test]
    fn a_snapshot_that_loses_a_piece_is_not_finished_and_the_next_one_is_whole() {
        let bridge = MockBridge::start();
        let mut live = live("refused-piece", vec![script(101, "Script", 14, "Main", "print(1)")]);
        // 5 bytes of text and 8 on the wire each: a record of 1.2 MB, sent in pieces
        let text = "é\"\\\n".repeat(150_000);
        local(&mut live.session, "ReplicatedStorage", "Wide", &text);
        let wide = "ReplicatedStorage/Wide.luau";
        let mut observer = observer(bridge.port);

        bridge.fail("/record/chunk", 2, 409);
        let message = refusal(observer.snapshot(&live.session));
        assert!(message.starts_with("/record/chunk: 409"), "{message}");
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/snapshot/start", "/record/chunk", "/record/chunk", "/record/chunk"]);
        assert!(!observer.initialized && observer.sent.is_empty() && bridge.holds().is_empty());

        let _ = observer.bridge.post_quiet("/disconnect", json!({}));
        observer.bridge.new_session();
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        let requests = bridge.take();
        let pieces: Vec<&Value> = requests.iter().filter(|(endpoint, ..)| endpoint.as_str() == "/record/chunk").map(|(.., body)| body).collect();
        assert!(pieces.len() > 5 && pieces.len() <= 100, "{}", pieces.len());
        let mut whole = String::new();
        for (index, piece) in pieces.iter().enumerate() {
            assert_eq!(
                [&piece["endpoint"], &piece["position"], &piece["total"], &piece["transfer"]],
                [&json!("/snapshot/batch"), &json!(index + 1), &json!(pieces.len()), &pieces[0]["transfer"]]
            );
            assert!(piece["snapshot_id"].is_string(), "a piece of a snapshot names it");
            let part = piece["text"].as_str().unwrap();
            assert!(part.len() <= 199_999);
            whole.push_str(part);
        }
        let record: Value = serde_json::from_str(&whole).unwrap();
        assert!(record["path"] == json!(wide) && record["source"].as_str() == Some(text.as_str()), "the pieces make the record again");
        assert_eq!(MockBridge::endpoints(&requests).last(), Some(&"/snapshot/finish"));
        assert!(observer.initialized && agree(&observer, &bridge) && observer.sent[wide].0 == text);
    }

    // the numbers are the bridge's: 768 KiB a request and 200 000 bytes a piece
    #[test]
    fn records_meet_the_bridge_limits_to_the_byte() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        // 450 000 bytes of records share a request, and one more byte starts the next
        assert_eq!(sent_as(&mut link, &bridge, &[200_000, 250_000, 1_000]).1, ["/changes 2", "/changes 1"]);
        assert_eq!(sent_as(&mut link, &bridge, &[200_000, 250_001]).1, ["/changes 1", "/changes 1"]);
        // 700 000 bytes still go whole, in a request under 768 KiB; one more byte goes in pieces
        assert_eq!(sent_as(&mut link, &bridge, &[700_000]).1, ["/changes 1"]);
        assert_eq!(sent_as(&mut link, &bridge, &[700_001]).1, ["/record/chunk 0"; 4]);
        // a record in pieces keeps its place among the others
        assert_eq!(
            sent_as(&mut link, &bridge, &[1_000, 700_001, 1_000]).1,
            ["/changes 1", "/record/chunk 0", "/record/chunk 0", "/record/chunk 0", "/record/chunk 0", "/changes 1"]
        );
    }

    // texts of 40 characters under limits of a few hundred bytes, on both sides of each
    #[test]
    fn a_record_is_measured_as_the_bridge_measures_it() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        let path = "ReplicatedStorage/Measured.luau";
        let metadata = json!({
            "class": "ModuleScript",
            "attributes": { "quoted \"name\"": { "kind": "string", "value": "tab\there, é and \u{1}" } },
            "tags": ["a", "b\\c", "😀"],
            "ambiguous": false,
            "non_script_children": [{ "name": "Door", "class": "Part" }, { "name": "", "class": "Model" }],
            "package": { "root": "ReplicatedStorage.Pack", "id": null },
            "enabled": true,
            "count": 12,
        });
        for unit in ["a", "\"", "\\", "\n", "\r\t", "\u{8}\u{c}", "\u{0}", "\u{1f}", "\u{7f}", "é", "€", "😀", "\u{2028}", "a\"é\\😀\n\u{1}"] {
            let text = unit.repeat(40);
            let records = [wire(path, &text, &metadata)];
            let (arrived, stored) = python(&records[0]);
            let compact = serde_json::to_string(&records[0]).unwrap().len();
            assert!(compact < arrived && stored == arrived + 21, "{unit:?}");
            // one byte short, then the record as it arrives, then as the observer writes it
            for limit in [stored - 1, arrived, compact] {
                link.limit_records(limit);
                let message = refusal(link.refuse_oversized(&records));
                assert!(message.contains(path) && message.contains("16 MB") && !message.contains(&text) && message.len() < 200, "{unit:?} {message}");
            }
            assert!(bridge.take().is_empty(), "{unit:?}");
            link.limit_records(stored);
            bridge.limit_records(stored);
            assert!(link.refuse_oversized(&records).is_ok(), "{unit:?}");
            assert!(link.send_batches("/changes", &records).is_ok(), "{unit:?}");
            assert_eq!(MockBridge::endpoints(&bridge.take()), ["/changes"], "{unit:?}");
            assert!(bridge.holds()[path] == text, "{unit:?}");
        }
    }

    // A limit in a record's last 21 bytes takes it as it arrives and not as it is stored. The
    // bridge then refuses it whole or in pieces, a change at once and a snapshot at
    // `/snapshot/finish`, and keeps nothing of it.
    #[test]
    fn the_stored_record_is_what_has_to_fit_on_every_route() {
        let (path, metadata) = ("ReplicatedStorage/Stored.luau", json!({ "class": "ModuleScript" }));
        // 3 bytes of text and 4 on the wire each; the longer text goes in pieces
        for (snapshot, units) in [(false, 30), (false, 250_000), (true, 30), (true, 250_000)] {
            let bridge = MockBridge::start();
            let mut link = linked(&bridge);
            let text = "é\n".repeat(units);
            let records = [wire(path, &text, &metadata)];
            let (arrived, stored) = python(&records[0]);
            assert_eq!(stored, arrived + 21);
            for limit in [arrived, stored - 1] {
                bridge.limit_records(limit);
                let message = refusal(deliver(&mut link, snapshot, &records));
                assert!(message.contains(": 409") && message.contains("bridge limit"), "{snapshot} {units} {message}");
                assert!(bridge.holds().is_empty(), "{snapshot} {units}");
                bridge.take();
                // measured first, none of those requests is made
                link.limit_records(limit);
                let message = refusal(link.refuse_oversized(&records));
                assert!(message.contains(path) && message.contains("16 MB") && message.len() < 200, "{snapshot} {units} {message}");
            }
            link.limit_records(stored);
            bridge.limit_records(stored);
            assert!(link.refuse_oversized(&records).is_ok(), "{snapshot} {units}");
            assert!(deliver(&mut link, snapshot, &records).is_ok(), "{snapshot} {units}");
            let pieces = bridge.take().iter().filter(|(endpoint, ..)| endpoint.as_str() == "/record/chunk").count();
            assert_eq!(pieces > 0, units > 30, "{snapshot} {units}");
            assert!(bridge.holds()[path] == text, "{snapshot} {units}");
        }
    }

    // the one test at the bridge's own number; a text this long is counted and never sent
    #[test]
    fn the_most_a_record_may_be_is_sixteen_million_bytes_as_the_bridge_stores_it() {
        let link = Bridge::new(1, "key".into(), 20, "link".into());
        let (path, metadata) = ("ReplicatedStorage/Most.luau", json!({ "class": "ModuleScript" }));
        // with all of this text the record is one byte over as it arrives
        let text = "a".repeat(16_000_001 - python(&wire(path, "", &metadata)).0);
        let cut = |bytes: usize| [wire(path, &text[..text.len() - bytes], &metadata)];
        // 16 000 000 bytes as it arrives are 21 too many as it is stored
        for bytes in [0, 1, 21] {
            assert!(link.refuse_oversized(&cut(bytes)).is_err(), "{bytes}");
        }
        assert!(link.refuse_oversized(&cut(22)).is_ok());
    }

    // The record the Rust and the Python suites share: path A.luau, instance path A, metadata
    // {"instance_id": "x"}, status Bridge, no native path, and a source of U+0022 005C 002F 0008
    // 0009 000A 000C 000D 0000 001F 007F 00E9 1F3B2. What Python's `json.dumps(record,
    // ensure_ascii=False)` writes for it is spelled out and counted here by hand, with no
    // serializer: 147 bytes as the record arrives, 168 as the bridge stores it.
    #[test]
    fn the_record_both_suites_share_is_168_bytes_as_the_bridge_stores_it() {
        fn shared<'a>(source: &'a str, metadata: &'a Value) -> Record<'a> {
            Record { path: "A.luau", instance_path: "A", source, sync_status: "Bridge", metadata }
        }
        let metadata = json!({ "instance_id": "x" });
        let source = "\u{22}\u{5c}\u{2f}\u{8}\u{9}\u{a}\u{c}\u{d}\u{0}\u{1f}\u{7f}\u{e9}\u{1f3b2}";
        // seven escapes of two bytes and two of six; `/`, U+007F, é and 🎲 go as they are
        let text = concat!(r#""\"\\/\b\t\n\f\r\u0000\u001f"#, "\u{7f}", r#"é🎲""#);
        let arrived = format!(r#"{{"path": "A.luau", "instance_path": "A", "source": {text}, "sync_status": "Bridge", "metadata": {{"instance_id": "x"}}}}"#);
        let stored = format!(r#"{{"path": "A.luau", "source": {text}, "instance_path": "A", "metadata": {{"instance_id": "x"}}, "native_path": null, "sync_status": "Bridge"}}"#);
        assert_eq!([source.len(), text.len(), arrived.len(), stored.len()], [17, 36, 147, 168]);
        // the mock writes the text as Python does and comes to the same two lengths
        assert_eq!(dumped(&json!(source)), text);
        assert_eq!(python(&shared(source, &metadata)), (147, 168));

        // the observer's own guard: 147 bytes are the record as it arrives, and it is the stored one that has to fit
        let longer = format!("{source}a");
        let mut link = Bridge::new(1, "key".into(), 20, "link".into());
        for (limit, fits, one_more_fits) in [(147, false, false), (167, false, false), (168, true, false), (169, true, true)] {
            link.limit_records(limit);
            assert_eq!(link.refuse_oversized(&[shared(source, &metadata)]).is_ok(), fits, "{limit}");
            assert_eq!(link.refuse_oversized(&[shared(&longer, &metadata)]).is_ok(), one_more_fits, "{limit}");
        }
        // at the bridge's own limit: ASCII fills the record to 16 000 000 bytes as stored, and one more is refused
        let link = Bridge::new(1, "key".into(), 20, "link".into());
        let filled = format!("{source}{}", "a".repeat(16_000_000 - 168 + 1));
        assert!(link.refuse_oversized(&[shared(&filled[..filled.len() - 1], &metadata)]).is_ok());
        assert!(link.refuse_oversized(&[shared(&filled, &metadata)]).is_err());
    }

    #[test]
    fn pieces_keep_whole_characters_and_fit_a_request_however_the_text_escapes() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        let (path, metadata) = ("ReplicatedStorage/Wide.luau", json!({ "class": "ModuleScript" }));
        for unit in ["\"", "\\", "\n", "\u{1}", "é", "€", "😀", "a\"é\\😀\n"] {
            let text = unit.repeat(800_000 / unit.len());
            let records = [wire(path, &text, &metadata)];
            // the mock answers 413 to a request over 768 KiB and 409 to a piece over 200 000 bytes
            assert!(link.send_batches("/changes", &records).is_ok(), "{unit:?}");
            let requests = bridge.take();
            let pieces: Vec<&str> = requests.iter().map(|(.., body)| body["text"].as_str().unwrap_or_default()).collect();
            assert!(pieces.len() > 3 && pieces.iter().all(|piece| !piece.is_empty() && piece.len() <= 199_999), "{unit:?}");
            assert!(pieces.concat() == serde_json::to_string(&records[0]).unwrap(), "{unit:?}");
            assert!(bridge.holds()[path] == text, "{unit:?}");
        }
    }

    #[test]
    fn a_request_whose_answer_is_lost_goes_again_as_the_same_request() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        let metadata = json!({ "class": "ModuleScript" });
        let records = [wire("ReplicatedStorage/A.luau", "return 1", &metadata), wire("ReplicatedStorage/B.luau", "return 2", &metadata)];
        bridge.fail("/changes", 0, 0);
        assert!(link.send_batches("/changes", &records).is_ok());
        let requests = bridge.take();
        assert!(requests.len() >= 2, "{}", requests.len());
        assert!(requests.iter().all(|(endpoint, _, body)| endpoint.as_str() == "/changes" && *body == requests[0].2), "the repeat is the request the bridge has, id and all");
        assert_eq!(requests[0].2["scripts"].as_array().map(Vec::len), Some(2));
        assert_eq!(bridge.holds().len(), 2);
    }

    const MAIN: &str = "ServerScriptService/Main.legacy.luau";
    const UTIL: &str = "ReplicatedStorage/Util.luau";

    // Main and Util in a whole snapshot, and a write queued for each: "first", then "second"
    fn two_writes(tag: &str, bridge: &MockBridge) -> (Live, Observer) {
        let mut live = live(tag, vec![script(101, "Script", 14, "Main", "print(1)"), script(103, "ModuleScript", 15, "Util", "return {}")]);
        live.confirm_commits();
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        bridge.take();
        let write = |id: &str, path: &str, baseline: &str, source: &str| {
            json!({ "id": id, "instance_id": observer.sent[path].1["instance_id"], "path": path, "baseline": baseline, "source": source })
        };
        bridge.operations.lock().unwrap().extend([write("first", MAIN, "print(1)", "print(2)"), write("second", UTIL, "return {}", "return 1")]);
        (live, observer)
    }

    #[test]
    fn a_delivered_edit_invalidates_the_save_but_keeps_its_own_result() {
        let bridge = MockBridge::start();
        let (mut live, mut observer) = two_writes("receipt-delivery", &bridge);
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        let stop = live.root.join("stop");
        let (mut saves, rx) = crate::save::Saves::with_receipt(&observer, live.session.doc.version);
        for id in ["first", "second"] {
            let result = observer.poll_bridge(&mut live.session, &mut status, &stop, None, &mut saves);
            assert!(matches!(result, Ok(None)));
            let requests = bridge.take();
            assert_eq!(MockBridge::endpoints(&requests), ["/heartbeat", "/changes", "/operation/result"]);
            assert_eq!(requests[2].2["id"], id);
            assert_eq!(requests[2].2["outcome"], "applied");
            if id == "first" {
                let response = rx.try_recv().unwrap().1;
                assert_eq!(response["state"], "unconfirmed");
                assert_eq!(response["code"], "sync_pending");
                assert_eq!(response["receipt_confirmed"], false);
                assert!(response.get("version").is_none());
            }
        }
        let result = observer.poll_bridge(&mut live.session, &mut status, &stop, None, &mut saves);
        assert!(matches!(result, Ok(None)));
        assert!(observer.save_ready && agree(&observer, &bridge));
        assert!(rx.try_recv().is_err());
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/heartbeat"]);
    }

    // While another place holds its lock, the bridge answers a heartbeat without looking at the edits.
    #[test]
    fn a_short_answer_of_a_busy_bridge_neither_ends_a_save_nor_confirms_it() {
        let bridge = MockBridge::start();
        let (mut live, mut observer) = two_writes("busy-save", &bridge);
        bridge.operations.lock().unwrap().clear();
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        let stop = live.root.join("stop");
        observer.initialized = true;
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
        assert!(observer.save_ready);
        let (mut saves, rx) = crate::save::Saves::with_receipt(&observer, live.session.doc.version);
        let whole = observer.whole_heartbeat;
        let short = json!({ "ok": true, "complete": true, "busy": true, "operations": [], "snapshot_required": false,
            "restart_required": false, "outbound_paused": false, "pause_reason": null, "sync_issues": [], "epoch": 0 });
        bridge.answers.lock().unwrap().push(("/heartbeat".into(), 0, short.to_string()));
        assert!(matches!(observer.poll_bridge(&mut live.session, &mut status, &stop, None, &mut saves), Ok(None)));
        assert!(rx.try_recv().is_err() && observer.save_ready && observer.api_writable);
        assert!(observer.whole_heartbeat == whole && observer.last_heartbeat > whole);
        // The version that Team Create confirmed waits for a whole answer: the short one says nothing of the edits.
        live.session.client.place = 20;
        live.session.client.save = kiu_net::client::SaveState::Done { kind: kiu_net::client::SaveKind::Save, version: Some(43) };
        observer.scanned_version = Some(live.session.doc.version);
        for (key, value) in [("state", json!("live")), ("epoch", json!(0)), ("session", json!(observer.bridge.session()))] {
            status.set(key, value);
        }
        status.set("alias", Value::Null); // The next check of the save refuses this, so passing the wait shows.
        saves.advance(&mut live.session, &observer, &status, &stop);
        assert!(rx.try_recv().is_err(), "a short answer is no heartbeat after the receipt");
        // Nor does it end one that waits to be sent after a heartbeat with edits.
        observer.save_ready = false;
        bridge.answers.lock().unwrap().push(("/heartbeat".into(), 0, short.to_string()));
        assert!(matches!(observer.poll_bridge(&mut live.session, &mut status, &stop, None, &mut saves), Ok(None)));
        assert!(rx.try_recv().is_err() && !observer.save_ready);
        observer.save_ready = true;
        saves.advance(&mut live.session, &observer, &status, &stop);
        assert!(rx.try_recv().is_err());
        // A pause is told even by a short answer, and still ends the save.
        let mut paused = short;
        paused["outbound_paused"] = json!(true);
        bridge.answers.lock().unwrap().push(("/heartbeat".into(), 0, paused.to_string()));
        let _ = observer.poll_bridge(&mut live.session, &mut status, &stop, None, &mut saves);
        assert_eq!(rx.try_recv().unwrap().1["code"], "sync_pending");
    }

    #[test]
    fn a_queued_write_brings_the_next_heartbeat_forward() {
        let bridge = MockBridge::start();
        let (mut live, mut observer) = two_writes("call", &bridge);
        std::fs::create_dir_all(&*live.root).unwrap();
        observer.call.file = live.root.join("tc-test.call");
        assert!(!observer.call.due(), "no write was ever queued");
        std::fs::write(&observer.call.file, "").unwrap();
        assert!(observer.call.due());
        assert!(!observer.call.due(), "one touch is one heartbeat");
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        let stop = live.root.join("stop");
        for brought in [true, true, false] {
            assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
            assert_eq!(observer.call.due(), brought, "asks again until a heartbeat brings nothing");
        }
        let later = std::time::SystemTime::now() + Duration::from_secs(1);
        std::fs::File::options().write(true).open(&observer.call.file).unwrap().set_modified(later).unwrap();
        assert!(observer.call.due());
    }

    #[test]
    fn a_queue_of_writes_does_not_wait_a_second_for_each() {
        let bridge = MockBridge::start();
        let (mut live, mut observer) = two_writes("queue", &bridge);
        let identity = observer.sent[MAIN].1["instance_id"].clone();
        bridge.operations.lock().unwrap().extend((2..8).map(|step| json!({ "id": format!("more-{step}"), "instance_id": identity,
            "path": MAIN, "baseline": format!("print({step})"), "source": format!("print({})", step + 1) })));
        std::fs::create_dir_all(&*live.root).unwrap();
        let (mut status, stop) = (crate::Status::new(&live.root, "test", 20, false), live.root.join("stop"));
        let (requests, started) = (bridge.requests.clone(), Instant::now());
        let results = std::thread::scope(|scope| {
            let watcher = scope.spawn(|| {
                let mut results = Vec::new();
                while results.len() < 8 && started.elapsed() < Duration::from_secs(40) {
                    std::thread::sleep(Duration::from_millis(20));
                    let taken = std::mem::take(&mut *requests.lock().unwrap());
                    results.extend(taken.into_iter().filter(|(endpoint, ..)| endpoint == "/operation/result"));
                }
                std::fs::write(&stop, "").unwrap();
                results
            });
            crate::run(&mut live.session, &mut observer, &mut status, &stop, None, &mut crate::save::Saves::default());
            watcher.join().unwrap()
        });
        assert_eq!(results.len(), 8);
        assert!(results.iter().all(|(_, _, result)| result["outcome"] == "applied"), "{results:?}");
        assert!(started.elapsed() < Duration::from_secs(6), "a heartbeat a second would take 8 s");
        assert_eq!(observer.sent[MAIN].0, "print(8)");
    }

    // The bridge takes the heartbeat and hands a write out, and the answer is lost. It answers the
    // repeat from what it kept of the request: that write again, and no other.
    #[test]
    fn a_heartbeat_whose_answer_is_lost_is_answered_again_with_the_write_it_handed_out() {
        let bridge = MockBridge::start();
        let (mut live, mut observer) = two_writes("heartbeat-lost", &bridge);
        let (mut status, stop) = (crate::Status::new(&live.root, "test", 20, false), live.root.join("stop"));
        bridge.fail("/heartbeat", 0, 0);
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
        let requests = bridge.take();
        let attempts = requests.iter().take_while(|(endpoint, ..)| endpoint.as_str() == "/heartbeat").count();
        assert!(attempts >= 2 && requests[..attempts].iter().all(|(.., body)| *body == requests[0].2), "the repeat is the request the bridge has, id and all");
        // the write of the lost answer is committed once and reported once
        assert_eq!(MockBridge::endpoints(&requests[attempts..]), ["/changes", "/operation/result"]);
        assert_eq!([&requests[attempts].2["scripts"][0]["path"], &requests[attempts].2["scripts"][0]["source"]], [&json!(MAIN), &json!("print(2)")]);
        assert_eq!([&requests[attempts + 1].2["id"], &requests[attempts + 1].2["outcome"]], [&json!("first"), &json!("applied")]);
        assert_eq!(bridge.operations.lock().unwrap().len(), 1, "the repeat took no other write");
        // a new heartbeat is another request: it hands out the next write and not the first again
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
        let next = bridge.take();
        assert_eq!(MockBridge::endpoints(&next), ["/heartbeat", "/changes", "/operation/result"]);
        assert_ne!(next[0].2["request_id"], requests[0].2["request_id"]);
        assert_eq!([&next[2].2["id"], &next[2].2["outcome"]], [&json!("second"), &json!("applied")]);
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/heartbeat"]);
        assert!(bridge.holds()[MAIN] == "print(2)" && bridge.holds()[UTIL] == "return 1" && agree(&observer, &bridge));
        // an identity the bridge has taken does not pass with another content: this is the
        // session and the id of the observer's first request
        let mut twin = Bridge::new(bridge.port, "key".into(), 20, "test".into());
        let message = refusal(twin.post("/heartbeat", json!({})));
        assert!(message.contains(": 409") && message.contains("reused with different content"), "{message}");
    }

    // A busy bridge asks for the request again and has taken nothing of it: no write left the
    // queue and nothing is kept to answer from. The request that goes again is the one it takes.
    #[test]
    fn a_heartbeat_the_bridge_asks_for_again_hands_its_write_out_once() {
        let bridge = MockBridge::start();
        let (mut live, mut observer) = two_writes("heartbeat-busy", &bridge);
        let (mut status, stop) = (crate::Status::new(&live.root, "test", 20, false), live.root.join("stop"));
        bridge.busy("/heartbeat", 0);
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/heartbeat", "/heartbeat", "/changes", "/operation/result"]);
        assert_eq!(requests[0].2, requests[1].2, "the request goes again as it was, id and all");
        // the busy answer took no write, or the second would be the one handed out
        assert_eq!([&requests[2].2["scripts"][0]["path"], &requests[2].2["scripts"][0]["source"]], [&json!(MAIN), &json!("print(2)")]);
        assert_eq!([&requests[3].2["id"], &requests[3].2["outcome"]], [&json!("first"), &json!("applied")]);
        assert_eq!(bridge.operations.lock().unwrap().len(), 1);

        // asked for again and then refused, a heartbeat has taken nothing and confirmed nothing
        bridge.busy("/heartbeat", 0);
        bridge.fail("/heartbeat", 0, 500);
        let message = refusal(observer.heartbeat(&mut live.session, &mut status, &stop));
        assert!(message.contains("/heartbeat: 500"), "{message}");
        let refused = bridge.take();
        assert_eq!(MockBridge::endpoints(&refused), ["/heartbeat", "/heartbeat"]);
        assert_eq!(refused[0].2, refused[1].2);
        assert!(bridge.operations.lock().unwrap().len() == 1 && bridge.holds()[UTIL] == "return {}" && observer.sent[UTIL].0 == "return {}");

        // the next heartbeat is another request, and the write is still there for it
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
        let next = bridge.take();
        assert_eq!(MockBridge::endpoints(&next), ["/heartbeat", "/changes", "/operation/result"]);
        assert!(next[0].2["request_id"] != requests[0].2["request_id"] && next[0].2["request_id"] != refused[0].2["request_id"]);
        assert_eq!([&next[2].2["id"], &next[2].2["outcome"]], [&json!("second"), &json!("applied")]);
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &stop), Ok(None)));
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/heartbeat"]);
        assert!(bridge.holds()[MAIN] == "print(2)" && bridge.holds()[UTIL] == "return 1" && agree(&observer, &bridge));
    }

    // The thread of a mock ends with the mock, which frees what it kept. The connection that ends
    // it is no request and takes no write.
    #[test]
    fn a_mock_bridge_ends_with_its_scope_and_frees_what_it_kept() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        let metadata = json!({ "class": "ModuleScript" });
        assert!(deliver(&mut link, false, &[wire("ReplicatedStorage/Kept.luau", "return 1", &metadata)]).is_ok());
        assert_eq!(bridge.holds().len(), 1);
        bridge.operations.lock().unwrap().push(json!({ "id": "waiting" }));
        let (requests, operations, files) = (bridge.requests.clone(), bridge.operations.clone(), Arc::downgrade(&bridge.files));
        drop(bridge);
        // only these two clones are left, so the thread and all it held are gone
        assert_eq!((Arc::strong_count(&requests), Arc::strong_count(&operations)), (1, 1));
        assert!(files.upgrade().is_none());
        assert_eq!(MockBridge::endpoints(&requests.lock().unwrap()), ["/changes"]);
        assert_eq!(*operations.lock().unwrap(), [json!({ "id": "waiting" })]);

        // a test that fails drops its mock while it unwinds: freed all the same, and no second panic
        let mut kept = None;
        let failed = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let bridge = MockBridge::start();
            kept = Some(Arc::downgrade(&bridge.files));
            std::panic::resume_unwind(Box::new("a failed assertion"));
        }));
        assert!(failed.is_err() && kept.is_some_and(|kept| kept.upgrade().is_none()));

        // a request the mock cannot read panics its thread, and that fails the test the mock ends in
        let bridge = MockBridge::start();
        let mut empty = std::net::TcpStream::connect(("127.0.0.1", bridge.port)).unwrap();
        empty.shutdown(std::net::Shutdown::Write).unwrap();
        empty.set_read_timeout(Some(PATIENCE)).unwrap();
        // The mock closes a connection as it gives it up, so the end below cannot come before
        // the panic. A read that only ran out of time would say nothing of the mock.
        assert_eq!(empty.read(&mut [0]).ok(), Some(0));
        let failure = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || drop(bridge))).unwrap_err();
        assert!(failure.downcast_ref::<String>().is_some_and(|message| message.starts_with(UNREAD)), "the mock ended with another failure");
    }

    // A request its peer never ends is being read when the fixture ends. The end interrupts that
    // read and does not wait for the peer.
    #[test]
    fn the_end_of_a_fixture_interrupts_a_request_left_incomplete() {
        let (told, heard) = std::sync::mpsc::channel();
        let served = Served::start(std::net::TcpListener::bind("127.0.0.1:0").unwrap(), move |_, mut input| {
            told.send("reading").unwrap();
            // no end of the request ever comes; interrupted, this is an end or an error by the system
            let _ = input.read_to_end(&mut Vec::new());
            told.send("read").unwrap();
        });
        let mut peer = std::net::TcpStream::connect(("127.0.0.1", served.port)).unwrap();
        peer.write_all(b"POST /changes HTTP/1.1\r\nContent-Length: 9\r\n\r\n{").unwrap();
        assert_eq!(heard.recv_timeout(PATIENCE), Ok("reading"));
        drop(served);
        // the thread is over: its read ended, and the channel that `answer` held is closed
        assert_eq!(heard.try_recv(), Ok("read"));
        assert_eq!(heard.try_recv(), Err(std::sync::mpsc::TryRecvError::Disconnected));
        // the peer was there all the while, its request unfinished
        drop(peer);
    }

    // A thread the end cannot interrupt is waited for, for a time, and then left behind. That
    // fails the test the fixture ends in, unless the test is failing already: its failure stays.
    #[test]
    fn a_thread_that_outlasts_its_fixture_fails_the_test_and_hides_no_failure() {
        for unwinding in [false, true] {
            let (told, heard) = std::sync::mpsc::channel();
            let (gate, shut) = std::sync::mpsc::channel::<()>();
            let mut served = Served::start(std::net::TcpListener::bind("127.0.0.1:0").unwrap(), move |_, _| {
                told.send(()).unwrap();
                // not a read of the connection, so the end has nothing to interrupt
                let _ = shut.recv();
            });
            // any time will do: the thread cannot end before `gate` goes
            served.patience = Duration::from_millis(1);
            let peer = std::net::TcpStream::connect(("127.0.0.1", served.port)).unwrap();
            assert_eq!(heard.recv_timeout(PATIENCE), Ok(()));
            let failure = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
                let _served = served;
                if unwinding {
                    std::panic::resume_unwind(Box::new("the failure of the test"));
                }
            }))
            .unwrap_err();
            if unwinding {
                assert_eq!(failure.downcast_ref::<&str>(), Some(&"the failure of the test"));
            } else {
                assert!(failure.downcast_ref::<String>().is_some_and(|message| message.starts_with(LEFT)));
            }
            // let go, the thread ends on its own: the channel that `answer` held closes
            drop(gate);
            assert_eq!(heard.recv_timeout(PATIENCE), Err(std::sync::mpsc::RecvTimeoutError::Disconnected));
            drop(peer);
        }
    }

    #[test]
    fn a_second_snapshot_copies_only_the_text_that_changed() {
        let bridge = MockBridge::start();
        let mut live = live(
            "snapshot-again",
            vec![script(101, "Script", 14, "Main", "print(1)"), script(102, "Script", 14, "Gone", "print('gone')"), script(103, "ModuleScript", 15, "Util", "return {}")],
        );
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(3));
        let (main, gone, util) = ("ServerScriptService/Main.legacy.luau", "ServerScriptService/Gone.legacy.luau", "ReplicatedStorage/Util.luau");
        assert!(observer.sent.contains_key(gone));
        let kept = observer.sent[util].0.as_ptr();

        live.remote(vec![RepOp::ChangeProperty { id: 101, name: "Source".into(), value: P::String("print(2)".into()) }, RepOp::DeleteInstance { id: 102 }]);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        assert_eq!(observer.sent[util].0.as_ptr(), kept, "a text the bridge already had is not copied again");
        assert_eq!(observer.sent[main].0, "print(2)");
        assert!(!observer.sent.contains_key(gone) && agree(&observer, &bridge));
    }

    // Sends `deleted` to learn the bytes of its request. The next ones are as long while the
    // request id keeps its digits.
    fn deletion_bytes(link: &mut Bridge, bridge: &MockBridge, deleted: &[String]) -> usize {
        assert!(matches!(link.delete(deleted), Ok(true)));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/changes"]);
        assert_eq!(requests[0].2["deleted"], json!(deleted));
        // written again it has the same members, so the same bytes
        requests[0].2.to_string().len()
    }

    // The bridge answers 413 to a request over its limit, and every deleted path used to go in
    // one request of any size.
    #[test]
    fn a_deletion_request_is_measured_to_the_byte_however_its_paths_escape() {
        for unit in ["a", "\"\\", "\n\r\t\u{8}\u{c}", "\u{0}\u{1f}", "\u{7f}", "é€", "😀", "a\"é\\😀\n\u{1}"] {
            let bridge = MockBridge::start();
            let mut link = linked(&bridge);
            let deleted = [format!("ReplicatedStorage/{}.luau", unit.repeat(9)), unit.to_string(), "ServerScriptService/Main.legacy.luau".to_string()];
            let bytes = deletion_bytes(&mut link, &bridge, &deleted);
            // a byte short on the observer's side: nothing is sent
            link.limit_bodies(bytes - 1);
            assert!(matches!(link.delete(&deleted), Ok(false)), "{unit:?}");
            assert!(bridge.take().is_empty(), "{unit:?}");
            // a byte short on the bridge's side: the request is as long as the observer counted
            link.limit_bodies(bytes);
            bridge.limit_bodies(bytes - 1);
            let message = refusal(link.delete(&deleted));
            assert!(message.starts_with("/changes: 413"), "{unit:?} {message}");
            bridge.limit_bodies(bytes);
            assert!(matches!(link.delete(&deleted), Ok(true)), "{unit:?}");
            assert_eq!(bridge.take().last().unwrap().2["deleted"], json!(deleted), "{unit:?}");
        }
    }

    // the envelope is part of the request: a longer request id or session is a longer request
    #[test]
    fn the_identifiers_of_a_deletion_request_count_toward_the_limit() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        let deleted = ["ReplicatedStorage/Util.luau".to_string(), "ServerScriptService/Main.legacy.luau".to_string()];
        let bytes = deletion_bytes(&mut link, &bridge, &deleted);
        link.limit_bodies(bytes);
        bridge.limit_bodies(bytes);
        // the tenth request of a session has an id one digit longer
        let mut id = String::new();
        for _ in 0..9 {
            if id.ends_with("-r9") {
                break;
            }
            assert!(matches!(link.delete(&deleted), Ok(true)), "{id}");
            id = text_of(&bridge.take()[0].2, "request_id");
        }
        assert!(id.ends_with("-r9"), "{id}");
        assert!(matches!(link.delete(&deleted), Ok(false)));
        assert!(bridge.take().is_empty());
        link.limit_bodies(bytes + 1);
        assert!(refusal(link.delete(&deleted)).starts_with("/changes: 413"));
        bridge.limit_bodies(bytes + 1);
        assert!(matches!(link.delete(&deleted), Ok(true)));

        // a longer tag is in the session and in the request id
        let other = MockBridge::start();
        let mut long = Bridge::new(other.port, "key".into(), 20, "link-of-a-longer-name".into());
        long.new_snapshot();
        assert!(long.post("/snapshot/start", json!({ "count": 0 })).is_ok() && long.post("/snapshot/finish", json!({})).is_ok());
        other.take();
        assert_eq!(deletion_bytes(&mut long, &other, &deleted), bytes + 2 * "-of-a-longer-name".len());
    }

    // the one deletion at the bridge's own number; the paths are only as long as it takes
    #[test]
    fn deletions_fill_a_request_to_768_kib_and_not_a_byte_more() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        // eight paths of `text` bytes in all
        let fill = |text: usize| -> Vec<String> { (0..8).map(|index| "a".repeat(if index < 7 { 90_000 } else { text - 630_000 })).collect() };
        let around = deletion_bytes(&mut link, &bridge, &fill(700_000)) - 700_000;
        let most = 768 * 1024 - around;
        assert!(matches!(link.delete(&fill(most)), Ok(true)));
        assert_eq!(bridge.take()[0].2["deleted"].as_array().map(Vec::len), Some(8));
        assert!(matches!(link.delete(&fill(most + 1)), Ok(false)));
        assert!(bridge.take().is_empty());
        // what the same paths met before they were measured
        let message = refusal(link.post("/changes", json!({ "deleted": fill(most + 1) })));
        assert!(message.starts_with("/changes: 413"), "{message}");
    }

    // A folder renamed over many scripts used to be one request of any size. Over 768 KiB the
    // bridge answered 413, and the session was given up with no path removed.
    #[test]
    fn deletions_that_do_not_fit_a_request_go_as_a_snapshot_of_the_same_session() {
        let bridge = MockBridge::start();
        let mut live = live(
            "mass-deletion",
            vec![
                named(100, "Folder", 14, "Systems"),
                script(101, "Script", 100, "Main", "print(1)"),
                script(102, "Script", 100, "Other", "print(2)"),
                script(104, "Script", 100, "Gone", "print(3)"),
                script(103, "ModuleScript", 15, "Util", "return {}"),
            ],
        );
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(4));
        let session = bridge.take()[0].2["session"].clone();
        let util = "ReplicatedStorage/Util.luau";
        let keys = |bridge: &MockBridge| {
            let mut keys: Vec<String> = bridge.holds().into_keys().collect();
            keys.sort();
            keys
        };

        // one path fits: the request the plugin sends
        live.remote(vec![RepOp::DeleteInstance { id: 104 }]);
        assert_eq!(observer.flush(&live.session, false).ok(), Some(1));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/changes"]);
        assert_eq!(requests[0].2["deleted"], json!(["ServerScriptService/Systems/Gone.legacy.luau"]));
        // room for that request with a longer id, and not for a second path
        observer.bridge.limit_bodies(requests[0].2.to_string().len() + 8);

        live.remote(vec![RepOp::ChangeProperty { id: 100, name: "Name".into(), value: P::String("Core".into()) }]);
        assert_eq!(observer.flush(&live.session, false).ok(), Some(4));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/snapshot/start", "/snapshot/batch", "/snapshot/finish"]);
        assert!(requests.iter().all(|(.., body)| body["session"] == session), "the session goes on");
        assert_eq!(requests[0].2["count"], json!(3));
        assert_eq!(keys(&bridge), paths(&[util, "ServerScriptService/Core/Main.legacy.luau", "ServerScriptService/Core/Other.legacy.luau"]));
        assert!(observer.initialized && agree(&observer, &bridge) && observer.scanned_version == Some(live.session.doc.version));
        assert_eq!(observer.flush(&live.session, true).ok(), Some(0));
        assert!(bridge.take().is_empty());

        // The snapshot that stands for the deletions fails at its end: the bridge has removed
        // nothing, and the observer counts nothing as removed.
        live.remote(vec![RepOp::ChangeProperty { id: 100, name: "Name".into(), value: P::String("Systems".into()) }]);
        let (version, held) = (observer.scanned_version, bridge.holds());
        bridge.fail("/snapshot/finish", 0, 500);
        let message = refusal(observer.flush(&live.session, false));
        assert!(message.starts_with("/snapshot/finish: 500"), "{message}");
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/snapshot/start", "/snapshot/batch", "/snapshot/finish"]);
        assert!(bridge.holds() == held && agree(&observer, &bridge) && observer.scanned_version == version);

        // what `run` does with a failure
        let _ = observer.bridge.post_quiet("/disconnect", json!({}));
        observer.bridge.new_session();
        assert_eq!(observer.snapshot(&live.session).ok(), Some(3));
        assert_eq!(keys(&bridge), paths(&[util, "ServerScriptService/Systems/Main.legacy.luau", "ServerScriptService/Systems/Other.legacy.luau"]));
        assert!(agree(&observer, &bridge));
    }

    // the records are measured before the deletions are, whichever way those go
    #[test]
    fn a_record_the_bridge_would_refuse_stops_the_snapshot_that_stands_for_deletions() {
        let bridge = MockBridge::start();
        let mut live = live(
            "oversized-mass-rename",
            vec![named(100, "Folder", 14, "Systems"), script(101, "Script", 100, "Main", "print(1)"), script(102, "Script", 100, "Other", "print(2)")],
        );
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        bridge.take();
        // no deletion fits a request this small
        observer.bridge.limit_bodies(64);

        live.remote(vec![RepOp::ChangeProperty { id: 100, name: "Name".into(), value: P::String("Core".into()) }]);
        let renamed = ["ServerScriptService/Core/Main.legacy.luau", "ServerScriptService/Core/Other.legacy.luau"];
        let stored = renamed.map(|path| measured(&mut observer, &live.session, path).1);
        let most = stored[0].max(stored[1]);
        observer.bridge.limit_records(most - 1);
        bridge.limit_records(most - 1);
        let (version, held) = (observer.scanned_version, bridge.holds());
        let message = refusal(observer.flush(&live.session, true));
        assert!(message.contains("ServerScriptService/Core/") && message.contains("16 MB") && message.len() < 200, "{message}");
        assert!(bridge.take().is_empty(), "no deletion and no snapshot");
        assert!(bridge.holds() == held && agree(&observer, &bridge) && observer.scanned_version == version);

        observer.bridge.limit_records(most);
        bridge.limit_records(most);
        assert_eq!(observer.flush(&live.session, true).ok(), Some(4));
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/snapshot/start", "/snapshot/batch", "/snapshot/finish"]);
        assert!(bridge.holds().len() == 2 && renamed.iter().all(|path| bridge.holds().contains_key(*path)) && agree(&observer, &bridge));
    }

    // `apply` flushes before it reports: the bridge has the whole snapshot when the result goes
    #[test]
    fn a_write_is_reported_after_the_snapshot_that_stands_for_its_flush() {
        let bridge = MockBridge::start();
        let mut live = live(
            "apply-mass-deletion",
            vec![
                named(100, "Folder", 14, "Systems"),
                script(101, "Script", 100, "Main", "print(1)"),
                script(102, "Script", 100, "Other", "print(2)"),
                script(103, "ModuleScript", 15, "Util", "return {}"),
            ],
        );
        live.confirm_commits();
        let mut observer = observer(bridge.port);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(3));
        bridge.take();
        // no deletion fits a request this small
        observer.bridge.limit_bodies(64);
        let util = "ReplicatedStorage/Util.luau";
        let identity = observer.sent[util].1["instance_id"].clone();

        live.remote(vec![RepOp::ChangeProperty { id: 100, name: "Name".into(), value: P::String("Core".into()) }]);
        bridge.operations.lock().unwrap().push(json!({ "id": "write", "instance_id": identity, "path": util, "baseline": "return {}", "source": "return 1" }));
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        assert!(matches!(observer.heartbeat(&mut live.session, &mut status, &live.root.join("stop")), Ok(None)));
        let requests = bridge.take();
        assert_eq!(MockBridge::endpoints(&requests), ["/heartbeat", "/snapshot/start", "/snapshot/batch", "/snapshot/finish", "/operation/result"]);
        assert!(requests.iter().all(|(.., body)| body["session"] == requests[0].2["session"]));
        assert_eq!([&requests[4].2["id"], &requests[4].2["outcome"]], [&json!("write"), &json!("applied")]);
        assert!(bridge.holds().len() == 3 && bridge.holds()[util] == "return 1" && bridge.holds().contains_key("ServerScriptService/Core/Main.legacy.luau"));
        assert!(agree(&observer, &bridge));
    }

    // The bridge answers every inventory request `"ok": true`. An empty object, a null or an `ok`
    // that is no boolean used to count as the request taken.
    #[test]
    fn an_inventory_request_counts_only_on_the_bridges_own_ok() {
        let bridge = MockBridge::start();
        let mut link = linked(&bridge);
        // in an order the mock takes again and again: changes to a whole snapshot, then a new one
        let requests = [
            ("/changes", json!({ "deleted": [] })),
            ("/record/chunk", json!({ "endpoint": "/changes", "transfer": "t", "position": 1, "total": 2, "text": "{" })),
            ("/snapshot/start", json!({ "count": 0 })),
            ("/snapshot/batch", json!({ "scripts": [] })),
            ("/snapshot/finish", json!({})),
        ];
        let (invalid, unconfirmed) = ("invalid server response", "the bridge did not confirm the request");
        let answers = [
            ("", invalid),
            ("{", invalid),
            ("null", invalid),
            ("true", invalid),
            ("1", invalid),
            ("\"ok\"", invalid),
            ("[{\"ok\":true}]", invalid),
            ("{}", unconfirmed),
            ("{\"epoch\":0}", unconfirmed),
            ("{\"ok\":null}", unconfirmed),
            ("{\"ok\":1}", unconfirmed),
            ("{\"ok\":\"true\"}", unconfirmed),
            ("{\"okay\":true}", unconfirmed),
        ];
        for (answer, reason) in answers {
            for (endpoint, payload) in &requests {
                bridge.answer(endpoint, 0, answer);
                assert_eq!(refusal(link.post(endpoint, payload.clone())), format!("{endpoint}: {reason}"), "{answer}");
            }
        }
        for (endpoint, payload) in &requests {
            bridge.answer(endpoint, 0, "{\"ok\":false}");
            assert_eq!(refusal(link.post(endpoint, payload.clone())), format!("bridge rejected {endpoint}"));
        }
        // an epoch that is not the session's asks for a snapshot, whatever else the answer says
        bridge.answer("/changes", 0, "{\"ok\":true,\"epoch\":1}");
        assert!(matches!(link.post("/changes", json!({ "deleted": [] })), Err(Failure::SnapshotRequired)));
        // the bridge's own answer
        for (endpoint, payload) in &requests {
            assert!(link.post(endpoint, payload.clone()).is_ok(), "{endpoint}");
        }

        // The other requests keep the plugin's rule, an object that does not say `"ok": false`:
        // the bridge answers a piece of an operation without an `ok`.
        bridge.answer("/operation/chunk", 0, "{\"id\":\"write\",\"position\":1,\"total\":1,\"text\":\"{}\"}");
        let piece = link.post("/operation/chunk", json!({ "id": "write", "position": 1 })).ok();
        assert_eq!(piece.map(|piece| piece["text"].clone()), Some(json!("{}")));
        for endpoint in ["/heartbeat", "/operation/chunk", "/operation/result"] {
            bridge.answer(endpoint, 0, "{\"complete\":true}");
            assert!(link.post(endpoint, json!({ "id": "write" })).is_ok(), "{endpoint}");
            bridge.answer(endpoint, 0, "null");
            assert_eq!(refusal(link.post(endpoint, json!({ "id": "write" }))), format!("{endpoint}: {invalid}"));
            bridge.answer(endpoint, 0, "{\"ok\":false}");
            assert_eq!(refusal(link.post(endpoint, json!({ "id": "write" }))), format!("bridge rejected {endpoint}"));
        }
    }

    #[test]
    fn what_the_bridge_did_not_confirm_is_not_counted_as_sent_and_a_fresh_session_recovers() {
        let bridge = MockBridge::start();
        let mut live = live("unconfirmed", vec![script(101, "Script", 14, "Main", "print(1)"), script(103, "ModuleScript", 15, "Util", "return {}")]);
        let mut observer = observer(bridge.port);
        // what `run` does with a failure
        let renew = |observer: &mut Observer| {
            let _ = observer.bridge.post_quiet("/disconnect", json!({}));
            observer.bridge.new_session();
        };
        // each request of the first snapshot in turn; the bridge has all of it at the last one
        for endpoint in ["/snapshot/start", "/snapshot/batch", "/snapshot/finish"] {
            bridge.answer(endpoint, 0, "{}");
            assert_eq!(refusal(observer.snapshot(&live.session)), format!("{endpoint}: the bridge did not confirm the request"));
            assert!(!observer.initialized && observer.sent.is_empty() && observer.scanned_version.is_none(), "{endpoint}");
            renew(&mut observer);
        }
        assert_eq!(observer.snapshot(&live.session).ok(), Some(2));
        assert!(observer.initialized && agree(&observer, &bridge));
        bridge.take();
        let (main, util, kept) = ("ServerScriptService/Main.legacy.luau", "ReplicatedStorage/Util.luau", "ReplicatedStorage/Kept.luau");

        // the deletion is confirmed and the record after it is not
        live.remote(vec![RepOp::DeleteInstance { id: 101 }, RepOp::ChangeProperty { id: 103, name: "Source".into(), value: P::String("return 1".into()) }]);
        let version = observer.scanned_version;
        bridge.answer("/changes", 1, "{}");
        assert_eq!(refusal(observer.flush(&live.session, false)), "/changes: the bridge did not confirm the request");
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/changes", "/changes"]);
        assert!(!observer.sent.contains_key(main) && observer.sent[util].0 == "return {}" && bridge.holds()[util] == "return 1");
        assert!(observer.scanned_version == version && version != Some(live.session.doc.version));
        renew(&mut observer);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(1));
        assert!(observer.sent[util].0 == "return 1" && agree(&observer, &bridge));
        bridge.take();

        // the deletion itself is not confirmed: the record after it is not sent
        live.remote(vec![RepOp::DeleteInstance { id: 103 }]);
        local(&mut live.session, "ReplicatedStorage", "Kept", "return 3");
        let version = observer.scanned_version;
        bridge.answer("/changes", 0, "null");
        assert_eq!(refusal(observer.flush(&live.session, true)), "/changes: invalid server response");
        assert_eq!(MockBridge::endpoints(&bridge.take()), ["/changes"]);
        assert!(observer.sent.contains_key(util) && !observer.sent.contains_key(kept) && observer.scanned_version == version);
        renew(&mut observer);
        assert_eq!(observer.snapshot(&live.session).ok(), Some(1));
        assert!(observer.sent.len() == 1 && observer.sent[kept].0 == "return 3" && agree(&observer, &bridge));
    }

    // `run`'s own recovery: the refused session is given up, a pause follows, a fresh session sends the snapshot
    #[test]
    fn a_refused_snapshot_goes_again_from_a_fresh_session_after_the_pause() {
        let bridge = MockBridge::start();
        let mut live = live("recovery", vec![script(101, "Script", 14, "Main", "print(1)"), script(103, "ModuleScript", 15, "Util", "return {}")]);
        let mut observer = observer(bridge.port);
        std::fs::create_dir_all(&*live.root).unwrap();
        let stop = live.root.join("stop");
        let mut status = crate::Status::new(&live.root, "test", 20, false);
        bridge.fail("/snapshot/batch", 0, 500);
        let (seen, flag) = (bridge.requests.clone(), stop.clone());
        let watcher = std::thread::spawn(move || {
            let started = Instant::now();
            // a minute ends a run that never recovers
            while started.elapsed() < Duration::from_secs(60) && !seen.lock().unwrap().iter().any(|(endpoint, ..)| endpoint.as_str() == "/snapshot/finish") {
                std::thread::sleep(Duration::from_millis(20));
            }
            std::fs::write(&flag, b"").unwrap();
        });
        let started = Instant::now();
        let end = crate::run(&mut live.session, &mut observer, &mut status, &stop, None,
                             &mut crate::save::Saves::default());
        watcher.join().unwrap();
        assert!(matches!(end, crate::Ended::Stopped));
        assert!(started.elapsed() >= Duration::from_secs(2), "the first failure pauses for two seconds");
        let requests = bridge.take();
        let endpoints = MockBridge::endpoints(&requests);
        assert!(
            endpoints.starts_with(&["/snapshot/start", "/snapshot/batch", "/disconnect", "/snapshot/start", "/snapshot/batch", "/snapshot/finish"]),
            "{endpoints:?}"
        );
        let session = |index: usize| requests[index].2["session"].as_str().unwrap();
        assert_eq!((session(1), session(2)), (session(0), session(0)), "the refused session is the one given up");
        assert_ne!(session(3), session(0));
        assert_eq!((session(4), session(5)), (session(3), session(3)));
        assert!(observer.initialized && observer.sent.len() == 2 && agree(&observer, &bridge));
        assert_eq!(status.value["bridge_error"], Value::Null);
    }

    // how long the end of a `Served` waits for its thread, and a test for a signal of its own
    const PATIENCE: Duration = Duration::from_secs(5);
    // what a `Served` panics with when its thread outlasts that
    const LEFT: &str = "a served thread did not end";

    type Serving = Mutex<(bool, std::sync::Weak<std::net::TcpStream>)>;

    struct Input<'a>(&'a std::net::TcpStream, &'a Serving);

    impl Read for Input<'_> {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            loop {
                match self.0.read(buf) {
                    Err(e) if matches!(e.kind(), std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock) => {
                        if self.1.lock().unwrap().0 {
                            return Ok(0);
                        }
                    }
                    result => return result,
                }
            }
        }
    }

    // A listener answered on a thread that ends with this value. Dropping it ends a read that
    // waits for the rest of a request, frees the port and all that `answer` held, and fails the
    // test with the panic of the thread, or for a thread that did not end.
    struct Served {
        port: u16,
        // the port is this value's own until it is gone, so its last connection reaches no other listener
        _listener: std::net::TcpListener,
        // (ending, the connection being answered)
        state: Arc<Serving>,
        // closes when the thread ends, whatever ended it
        ended: Receiver<()>,
        // how long the end waits for that
        patience: Duration,
        thread: Option<std::thread::JoinHandle<()>>,
    }

    impl Served {
        fn start(listener: std::net::TcpListener, mut answer: impl FnMut(&std::net::TcpStream, Input<'_>) + Send + 'static) -> Served {
            let port = listener.local_addr().unwrap().port();
            let accepting = listener.try_clone().unwrap();
            let state: Arc<Serving> = Default::default();
            let (shared, (alive, ended)) = (state.clone(), std::sync::mpsc::channel::<()>());
            let thread = std::thread::spawn(move || {
                let _alive = alive;
                for stream in accepting.incoming() {
                    let mut now = shared.lock().unwrap();
                    // seen before any read: the connection that wakes `accept` at the end is no request
                    if now.0 {
                        break;
                    }
                    // a connection that did not arrive is no request either
                    let Ok(stream) = stream else { continue };
                    // what the end shuts down; it closes with the answer, and with a panic too
                    // On Windows, shutdown can leave a blocking recv in progress.
                    #[cfg(windows)]
                    stream.set_read_timeout(Some(Duration::from_millis(100))).unwrap();
                    let held = Arc::new(stream);
                    now.1 = Arc::downgrade(&held);
                    drop(now);
                    answer(&held, Input(&held, &shared));
                }
            });
            Served { port, _listener: listener, state, ended, patience: PATIENCE, thread: Some(thread) }
        }
    }

    impl Drop for Served {
        fn drop(&mut self) {
            let Some(thread) = self.thread.take() else { return };
            {
                // a thread that panicked under the lock is ending all the same
                let mut now = self.state.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
                now.0 = true;
                // this fails when the peer is gone already, and then no read waits for it
                if let Some(stream) = now.1.upgrade() {
                    let _ = stream.shutdown(std::net::Shutdown::Both);
                }
            }
            // `accept` only returns for a connection, so one is made, and kept until the thread saw it
            let woken = std::net::TcpStream::connect_timeout(&std::net::SocketAddr::from(([127, 0, 0, 1], self.port)), PATIENCE);
            if self.ended.recv_timeout(self.patience) == Err(std::sync::mpsc::RecvTimeoutError::Disconnected) {
                // never a second panic while the test unwinds from its own
                if let Err(panic) = thread.join()
                    && !std::thread::panicking()
                {
                    std::panic::resume_unwind(panic);
                }
            } else if !std::thread::panicking() {
                // nothing ends a thread from outside: it is left behind, and the test fails for it
                panic!("{LEFT} in {:?}; waking it: {:?}", self.patience, woken.err());
            }
        }
    }

    // answers ok and keeps nothing, so a measurement is the observer's own work
    fn sink() -> Served {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        Served::start(listener, |mut stream, input| {
            let mut reader = BufReader::new(input);
            let mut length = 0;
            loop {
                let mut header = String::new();
                if reader.read_line(&mut header).unwrap_or(0) == 0 || header == "\r\n" {
                    break;
                }
                if let Some((_, value)) = header.split_once(':').filter(|(name, _)| name.trim().eq_ignore_ascii_case("content-length")) {
                    length = value.trim().parse().unwrap();
                }
            }
            let mut body = vec![0; length];
            reader.read_exact(&mut body).unwrap();
            let _ = write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{{\"ok\":true}}");
        })
    }

    // cargo test --release -- --ignored --nocapture snapshot_cost
    // SW_SCRIPTS scripts (default 2000, at least 100). This test, `sink`, `Served`, `PATIENCE` and
    // `LEFT` use nothing newer than `scan_cost` does, so they also build against an older observer
    // for a comparison.
    #[test]
    #[ignore]
    fn snapshot_cost() {
        let scripts: usize = std::env::var("SW_SCRIPTS").ok().and_then(|v| v.parse().ok()).unwrap_or(2000);
        let mut live = live("snapshot-bench", big_place(scripts, 0));
        // started before the first timed call and ended after the last one
        let sink = sink();
        let mut observer = observer(sink.port);
        let (first, count) = best(1, || observer.snapshot(&live.session).ok());
        println!("snapshot of {count:?} scripts: {first:?}");
        let (again, _) = best(3, || observer.snapshot(&live.session).ok());
        println!("the same snapshot again: {again:?}");
        // ids 1002 to 1026 are the scripts of the first folder `big_place` makes
        live.remote((1002..=1026).map(|id| RepOp::ChangeProperty { id, name: "Source".into(), value: P::String(format!("-- edited {id}\n{}", "local value = 1\n".repeat(150))) }).collect());
        let (flush, sent) = best(1, || observer.flush(&live.session, true).ok());
        println!("flush of {sent:?} changed scripts: {flush:?}");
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

    // The library seals only the process of its own tests. Unsealed, Play finds the Studio of this
    // computer and asks for assets as its account.
    fn seal() {
        static ONCE: std::sync::Once = std::sync::Once::new();
        ONCE.call_once(|| unsafe {
            std::env::set_var("KIU_LOCAL_STORES", "1");
            std::env::set_var("KIUSTUDIO_SUPPORT_DIR", std::env::temp_dir().join(format!("studioworkflow-play-support-{}", std::process::id())));
            play::replication::go_offline();
        });
        crate::engine::set_network(false);
    }

    // Err when the harness refuses the request
    fn run(name: &str, request: Value) -> Result<Value, String> {
        seal();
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
        let report = play::scripted(&request, &|| Ok(game()), &stage, false);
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
    #[ignore = "requires a kiu-types revision with utf8.graphemes"]
    fn utf8_graphemes_returns_inclusive_byte_ranges_in_both_vms() {
        let probe = r#"
            local accent = "e" .. utf8.char(0x301)
            local flag = utf8.char(0x1F1E7, 0x1F1F7)
            local emoji = utf8.char(0x1F469, 0x200D, 0x1F4BB)
            local text = "X" .. accent .. flag .. emoji .. "\r\nY"
            local spans = {}
            for first, last in utf8.graphemes(text, 2, -2) do
                table.insert(spans, {first, last})
            end

            assert(utf8.graphemes("")() == nil)
            assert(utf8.graphemes(text, -1)() == #text)
            local valid = pcall(function()
                for _ in utf8.graphemes(string.char(255)) do end
            end)
            assert(not valid)
            return spans
        "#;
        let report = played("graphemes", json!({ "steps": [
            { "run": probe, "on": "server" },
            { "run": probe, "on": "client" },
        ] }));
        assert_eq!(report["ok"], json!(true), "{report}");
        for index in 1..=2 {
            assert_eq!(step(&report, index)["value"], json!([[2, 4], [5, 12], [13, 23], [24, 25]]), "{report}");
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
        let mut short = played("short", noisy("short"));
        // The engine asks for one asset of its own in the background. Without network it fails, before or after the report.
        if short.get("assets_failed").is_some() {
            assert_eq!((&short["assets_failed"], &short["assets_failed_why"]), (&json!(1), &json!({ "request failed": 1 })), "{short}");
            assert!(noted(&short, "assets: 1 did not load "), "{short}");
            let report = short.as_object_mut().unwrap();
            report.shift_remove("assets_failed");
            report.shift_remove("assets_failed_why");
            report["not_covered"].as_array_mut().unwrap().retain(|line| !text(line).starts_with("assets: "));
        }
        assert_eq!(short["ok"], json!(true), "{short}");
        let keys: Vec<&str> = short.as_object().unwrap().keys().map(String::as_str).collect();
        assert_eq!(keys, ["ok", "summary", "steps", "watch", "stopped", "time", "error_count", "errors", "warnings", "engine_gaps", "not_covered"], "{short}");
        assert_eq!(short["error_count"], json!(1), "{short}");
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
        LogLine { seq: 0, time: 0.0, kind, source: source.into(), text: text.into(), location: None }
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
