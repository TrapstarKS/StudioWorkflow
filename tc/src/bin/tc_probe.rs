//! Creates or deletes `ServerStorage.StudioWorkflowTcTest.Probe` in a live Team Create place to
//! test writes away from game code (scripts in ServerStorage never run).
//!
//! usage: tc_probe <universe> <place> create|delete|show

use kiu_core::{Doc, InstanceBuilder, Ref, Variant, WeakDom};
use kiu_net::client::{Client, State};
use kiu_net::drafts::DraftStore;
use kiu_net::live::{LiveSession, Mode};
use std::time::{Duration, Instant};

const FOLDER: &str = "StudioWorkflowTcTest";
const FIRST: &str = "-- StudioWorkflow Team Create test script (safe to delete)\nreturn 1\n";

fn join(universe: u64, place: u64, mode: Mode) -> (Client, Doc) {
    let drafts = std::env::temp_dir().join(format!("swtc-probe-{}", std::process::id()));
    let session = LiveSession::connect(universe, place, mode).unwrap_or_else(|e| panic!("join refused: {e}"));
    let mut client = Client::with_session(session, universe, place, "probe".into(), DraftStore::new(drafts));
    let mut scratch = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
    let started = Instant::now();
    loop {
        client.poll(&mut scratch, Duration::from_millis(50));
        if let State::Ended(reason) = &client.state {
            panic!("session ended while joining: {reason}");
        }
        if let Some(dom) = client.take_ready_dom() {
            let mut doc = Doc::new(dom);
            doc.record_bridge = true;
            return (client, doc);
        }
        assert!(started.elapsed() < Duration::from_secs(240), "join timed out");
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn pump(client: &mut Client, doc: &mut Doc, for_: Duration) {
    let until = Instant::now() + for_;
    while Instant::now() < until {
        let events = std::mem::take(&mut doc.bridge_events);
        client.push_local(doc, &events);
        client.poll(doc, Duration::from_millis(30));
        if let State::Ended(reason) = &client.state {
            panic!("session ended: {reason}");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn folder(doc: &Doc) -> Option<Ref> {
    doc.find_child(doc.service("ServerStorage")?, FOLDER)
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let usage = "usage: tc_probe <universe> <place> create|delete|show";
    let universe: u64 = args.get(1).and_then(|a| a.parse().ok()).expect(usage);
    let place: u64 = args.get(2).and_then(|a| a.parse().ok()).expect(usage);
    let action = args.get(3).map(String::as_str).expect(usage);
    match action {
        "show" => {
            let (_, doc) = join(universe, place, Mode::ReadOnly);
            match folder(&doc).and_then(|f| doc.find_child(f, "Probe")) {
                Some(probe) => println!("Probe.Source = {:?}", doc.get_prop(probe, "Source")),
                None => println!("no {FOLDER} folder"),
            }
        }
        "create" => {
            let (mut client, mut doc) = join(universe, place, Mode::Edit);
            if folder(&doc).is_some() {
                println!("{FOLDER} already exists; nothing created");
                return;
            }
            let storage = doc.service("ServerStorage").expect("no ServerStorage");
            let new_folder = doc.create("Folder", Ref::none());
            doc.set_name(new_folder, FOLDER);
            let script = doc.create("Script", new_folder);
            doc.set_name(script, "Probe");
            doc.set_prop(script, "ScriptGuid", Some(Variant::String(kiu_net::sync::new_script_guid())));
            doc.set_prop(script, "Source", Some(Variant::String(FIRST.into())));
            // parent last so the server gets folder and script as one tree
            doc.set_parent(new_folder, storage);
            pump(&mut client, &mut doc, Duration::from_secs(6));
            println!("created ServerStorage.{FOLDER}.Probe");
        }
        "delete" => {
            let (mut client, mut doc) = join(universe, place, Mode::Edit);
            match folder(&doc) {
                Some(f) => {
                    doc.destroy(f);
                    pump(&mut client, &mut doc, Duration::from_secs(5));
                    println!("deleted ServerStorage.{FOLDER}");
                }
                None => println!("no {FOLDER} folder to delete"),
            }
        }
        _ => panic!("{usage}"),
    }
    std::thread::sleep(Duration::from_secs(2));
}
