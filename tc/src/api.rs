//! Localhost API over the live Team Create DataModel, used by the MCP server. Requests queue to
//! the main loop, which owns the session. Submitting local edits does not confirm replication.

use crate::Session;
use crate::paths::{class, name as instance_name, sibling_ordinal, sibling_ordinals};
use crate::save::{Outcome, Saves, Ticket};
use kiu_core::reflect;
use kiu_core::{Doc, DomEvent, Ref, Variant, VariantType};
use rbx_reflection::DataType;
use rbx_types::{Attributes, BrickColor, CFrame, Color3, Color3uint8, Content, ContentId, Enum, Matrix3, Tags, UDim, UDim2, Vector2, Vector3};
use serde_json::{Map, Value, json};
use std::collections::HashMap;
use std::fmt::Write as _;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::mpsc::{Receiver, Sender, SyncSender, channel, sync_channel};
use std::time::{Duration, Instant};

#[path = "delivery.rs"]
mod delivery;

const MAX_BODY: usize = 8 * 1024 * 1024;
const QUEUE_LIMIT: Duration = Duration::from_millis(1500);
const BRIDGE_UNAVAILABLE: &str = "Sync bridge unavailable or refreshing. Check status and connect without take_over. No operation started.";

pub struct Request {
    pub body: Value,
    save: Option<Ticket>,
    accepted: Instant,
    started: Sender<()>,
    reply: Sender<(u16, Value)>,
}

pub struct Api {
    pub port: u16,
    bridge_port: u16,
    requests: Receiver<Request>,
}

fn offline_read(body: &Value) -> bool {
    matches!(body["op"].as_str(), Some("tree" | "find" | "get" | "history"))
        || (body["op"] == "run" && body["read_only"] == true)
}

fn mutates(body: &Value) -> bool {
    matches!(body["op"].as_str(), Some("set" | "create" | "delete" | "undo" | "redo"))
        || (body["op"] == "run" && body["read_only"] != true)
}

pub type Reads<'a> = Option<(&'a Api, Instant)>;

// Only the transport leaves this thread. The session remains borrowed here, even on a retry.
pub fn exchange<T: Send>(reads: Reads<'_>, session: &Session, send: impl FnOnce() -> T + Send) -> T {
    let Some((api, joined)) = reads else { return send() };
    while_waiting(send, || {
        api.dispatch(joined, None, |body| {
            if !matches!(&session.client.state, kiu_net::client::State::Live) {
                return Err("Team Create session unavailable; no operation started".into());
            }
            local_read(session, body)
        });
    })
}

fn while_waiting<T: Send>(send: impl FnOnce() -> T + Send, mut drain: impl FnMut()) -> T {
    std::thread::scope(|scope| {
        let (done, pending) = sync_channel(1);
        let worker = scope.spawn(move || {
            let result = send();
            let _ = done.send(());
            result
        });
        while let Err(std::sync::mpsc::RecvTimeoutError::Timeout) =
            pending.recv_timeout(Duration::from_millis(75))
        {
            drain();
        }
        worker.join().unwrap_or_else(|error| std::panic::resume_unwind(error))
    })
}

impl Api {
    pub fn start(key: String, bridge_port: u16) -> std::io::Result<Api> {
        let listener = TcpListener::bind("127.0.0.1:0")?;
        let port = listener.local_addr()?.port();
        let (sender, requests) = sync_channel(8);
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let accepted = Instant::now();
                let sender = sender.clone();
                let key = key.clone();
                std::thread::spawn(move || serve_connection(stream, &key, sender, accepted));
            }
        });
        Ok(Api { port, requests, bridge_port })
    }

    // Avoid entering the bridge's long receipt retry window when no listener exists.
    pub fn bridge_listening(&self) -> bool {
        TcpStream::connect_timeout(&([127, 0, 0, 1], self.bridge_port).into(), Duration::from_millis(200)).is_ok()
    }

    pub fn drain(&self, session: &mut Session, read_only: bool, joined: Instant,
                 heartbeat: Option<Instant>, saves: &mut Saves) {
        let writable = !read_only && heartbeat.is_some_and(|stamp| stamp.elapsed() < Duration::from_secs(1));
        let mut partial = false;
        self.dispatch(joined, writable.then_some(&mut *saves), |body| {
            if !offline_read(body) && !heartbeat.is_some_and(|stamp| {
                self.bridge_listening() && stamp.elapsed() < Duration::from_secs(1)
            }) {
                return Err(BRIDGE_UNAVAILABLE.into());
            }
            // Leave time for the next heartbeat even when scripts need individual echoes.
            let result = handle(session, read_only || heartbeat.is_none(), body, Instant::now() + Duration::from_secs(17))?;
            partial = result["delivery"]["status"] == "partial";
            Ok(result)
        });
        if partial {
            saves.partial_edit();
        }
    }

    fn dispatch(&self, joined: Instant, saves: Option<&mut Saves>, process: impl FnOnce(&Value) -> Result<Value, String>) {
        if let Ok(request) = self.requests.try_recv() {
            if request.started.send(()).is_err() {
                return;
            }
            let expired = request.accepted < joined || request.accepted.elapsed() >= QUEUE_LIMIT;
            if let Some(ticket) = request.save {
                let reason = if expired {
                    "expired"
                } else if let Some(saves) = saves {
                    saves.enqueue(ticket, request.accepted, request.reply);
                    return;
                } else {
                    "bridge_busy"
                };
                let _ = request.reply.send(ticket.response(Outcome::Blocked(reason)));
                return;
            }
            let result = if expired {
                Err("Expired request or changed Team Create session; no operation started".into())
            } else if saves.is_some_and(|s| s.overlaps(request.accepted)) && mutates(&request.body) {
                Err("Request overlapped a Team Create save; no operation started".into())
            } else {
                process(&request.body)
            };
            let reply = match result {
                Ok(value) => (200, value),
                Err(message) => (400, json!({ "error": message, "elapsed_ms": request.accepted.elapsed().as_millis() })),
            };
            let _ = request.reply.send(reply);
        }
    }
}

// Do not let a second "op" turn a save into another mutation before validation.
fn decode(raw: &[u8]) -> Option<Value> {
    struct Body;
    impl<'de> serde::de::Visitor<'de> for Body {
        type Value = Value;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("an operation object")
        }

        fn visit_map<M: serde::de::MapAccess<'de>>(self, mut input: M) -> Result<Value, M::Error> {
            let mut object = Map::new();
            while let Some((key, value)) = input.next_entry::<String, Value>()? {
                if object.insert(key, value).is_some() {
                    return Err(serde::de::Error::custom("duplicate field"));
                }
            }
            Ok(Value::Object(object))
        }
    }
    let mut input = serde_json::Deserializer::from_slice(raw);
    let body = serde::Deserializer::deserialize_map(&mut input, Body).ok()?;
    input.end().ok()?;
    Some(body)
}

fn serve_connection(stream: TcpStream, key: &str, sender: SyncSender<Request>, accepted: Instant) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let mut reader = BufReader::new(match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    });
    let mut line = String::new();
    if reader.read_line(&mut line).is_err() {
        return;
    }
    let mut length = 0usize;
    let mut authorized = false;
    loop {
        let mut header = String::new();
        if reader.read_line(&mut header).is_err() || header == "\r\n" || header.is_empty() {
            break;
        }
        let Some((name, value)) = header.split_once(':') else { continue };
        let value = value.trim();
        match name.trim().to_ascii_lowercase().as_str() {
            "content-length" => length = value.parse().unwrap_or(0),
            "x-studio-workflow-key" => authorized = value == key,
            _ => {}
        }
    }
    let (status, body) = if !authorized {
        (401, json!({ "error": "Authentication required" }))
    } else if !line.starts_with("POST ") || length > MAX_BODY {
        (400, json!({ "error": "POST a JSON body" }))
    } else {
        let mut raw = vec![0; length];
        match reader.read_exact(&mut raw).ok().and_then(|_| decode(&raw)) {
            None => (400, json!({ "error": "Invalid JSON" })),
            Some(body) => match Ticket::parse(&body) {
                Ok(save) => submit(sender, body, save, accepted),
                Err(()) => (400, json!({ "error": "Invalid save request" })),
            },
        }
    };
    let text = body.to_string();
    let reason = if status == 200 { "OK" } else { "Error" };
    let mut stream = stream;
    let _ = write!(stream, "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len());
}

fn submit(sender: SyncSender<Request>, body: Value, save: Option<Ticket>, accepted: Instant) -> (u16, Value) {
    let (reply, answer) = channel();
    let (started, queued) = channel();
    if sender.try_send(Request { body, save: save.clone(), accepted, started, reply }).is_err() {
        if let Some(ticket) = save {
            return ticket.response(Outcome::Blocked("queue_full"));
        }
        return (503, json!({ "error": "Observer queue full or closed; no operation started" }));
    }
    if queued.recv_timeout(Duration::from_millis(1800).saturating_sub(accepted.elapsed())).is_err() {
        if let Some(ticket) = save {
            return ticket.response(Outcome::Blocked("expired"));
        }
        return (503, json!({
            "error": "Observer queue timed out. Check the sync bridge and observer status before retrying.",
            "elapsed_ms": accepted.elapsed().as_millis()
        }));
    }
    answer.recv_timeout(Duration::from_secs(41).saturating_sub(accepted.elapsed())).unwrap_or_else(|_| {
        if let Some(ticket) = save {
            return ticket.response(Outcome::Unconfirmed("no_response"));
        }
        (504, json!({
            "error": "Observer queue or operation timed out. Check bridge status. Delivery unknown. Inspect server state before any retry.",
            "elapsed_ms": accepted.elapsed().as_millis()
        }))
    })
}

#[cfg(test)]
mod offline_tests {
    use super::*;

    #[test]
    fn an_exchange_can_wait_for_a_queued_read_without_blocking_it() {
        let (sender, requests) = sync_channel(1);
        let api = Api { port: 0, bridge_port: 0, requests };
        let joined = Instant::now();
        let (started, _queued) = channel();
        let (reply, answer) = channel();
        sender.send(Request { body: json!({"op": "tree"}), save: None, accepted: joined, started, reply }).unwrap();
        let (status, _) = while_waiting(
            move || answer.recv_timeout(Duration::from_secs(3)).unwrap(),
            || api.dispatch(joined, None, |body| {
                assert!(offline_read(body));
                Ok(json!({}))
            }),
        );
        assert_eq!(status, 200);
    }

    #[test]
    fn old_or_abandoned_requests_never_reach_the_session() {
        let (sender, requests) = sync_channel(1);
        let api = Api { port: 0, bridge_port: 0, requests };
        let now = Instant::now();
        for (joined, accepted) in [(now, now - Duration::from_millis(1)), (now - QUEUE_LIMIT, now - QUEUE_LIMIT)] {
            let (started, _queued) = channel();
            let (reply, answer) = channel();
            sender.send(Request { body: json!({"op": "set"}), save: None, accepted, started, reply }).unwrap();
            api.dispatch(joined, None, |_| panic!("late write"));
            assert_eq!(answer.recv().unwrap().0, 400);
        }
        let (started, queued) = channel();
        drop(queued);
        let (reply, answer) = channel();
        sender.send(Request { body: json!({"op": "set"}), save: None, accepted: now, started, reply }).unwrap();
        api.dispatch(now, None, |_| panic!("abandoned write"));
        assert!(answer.recv().is_err());
    }

    #[test]
    fn edits_overlapping_a_save_never_reach_the_handler_even_if_dequeued_late() {
        let (sender, requests) = sync_channel(1);
        let api = Api { port: 0, bridge_port: 0, requests };
        let joined = Instant::now() - Duration::from_millis(2);
        let accepted = joined + Duration::from_millis(1);
        let mut saves = Saves::default();
        let ticket = Ticket::parse(&json!({"op":"save_version","place_id":20,"session":"tc12-s1",
            "epoch":0,"request_id":"123456789abcdef0123456789abcdef0"})).unwrap().unwrap();
        let (reply, save_answer) = channel();
        saves.enqueue(ticket, joined, reply);
        for late in [false, true] {
            if late {
                saves.interrupt("sync_pending");
            }
            for body in [
                json!({"op":"set","read_only":true}), json!({"op":"create"}), json!({"op":"delete"}),
                json!({"op":"undo"}), json!({"op":"redo"}), json!({"op":"run"}),
                json!({"op":"run","read_only":false}), json!({"op":"run","read_only":"true"}),
            ] {
                let (started, _queued) = channel();
                let (reply, answer) = channel();
                sender.send(Request { body, save: None, accepted, started, reply }).unwrap();
                api.dispatch(joined, Some(&mut saves), |_| panic!("overlapping mutation"));
                let (http, result) = answer.try_recv().unwrap();
                assert_eq!(http, 400);
                assert!(result["error"].as_str().unwrap().contains("overlapped"));
            }
            for body in [json!({"op":"history"}), json!({"op":"run","read_only":true}), json!({"op":"export"})] {
                let (started, _queued) = channel();
                let (reply, answer) = channel();
                sender.send(Request { body, save: None, accepted, started, reply }).unwrap();
                api.dispatch(joined, Some(&mut saves), |_| Ok(json!({})));
                assert_eq!(answer.try_recv().unwrap().0, 200);
            }
        }
        assert_eq!(save_answer.try_recv().unwrap().1["state"], "blocked");
        assert!(!saves.overlaps(Instant::now()));
    }

    #[test]
    fn command_fields_are_unique_before_routing() {
        assert!(decode(br#"{"op":"save_version","op":"delete"}"#).is_none());
        assert!(decode(br#"{"op":"save_version","epoch":0,"ep\u006fch":0}"#).is_none());
        assert!(decode(br#"{"op":"tree"}{}"#).is_none());
        let edit = json!({"op":"set","properties":{"Name":"part"}});
        assert_eq!(decode(&serde_json::to_vec(&edit).unwrap()), Some(edit));
    }

    #[test]
    fn saves_never_run_in_a_bridge_exchange_or_after_a_queue_timeout() {
        let (sender, requests) = sync_channel(1);
        let api = Api { port: 0, bridge_port: 0, requests };
        let joined = Instant::now();
        for (accepted, expected) in [(joined, "bridge_busy"), (joined - QUEUE_LIMIT, "expired")] {
            let body = json!({"op":"save_version","place_id":20,"session":"tc12-s1",
                "epoch":0,"request_id":"123456789abcdef0123456789abcdef0"});
            let save = Ticket::parse(&body).unwrap();
            let (started, _queued) = channel();
            let (reply, answer) = channel();
            sender.send(Request { body, save, accepted, started, reply }).unwrap();
            api.dispatch(joined, None, |_| panic!("save reached generic handler"));
            let (http, value) = answer.try_recv().unwrap();
            assert_eq!(http, 200);
            assert_eq!(value["state"], "blocked");
            assert_eq!(value["code"], expected);
        }
    }

    #[test]
    fn offline_access_is_explicitly_read_only() {
        for op in ["tree", "get", "find", "history"] {
            assert!(offline_read(&json!({"op": op})));
        }
        assert!(offline_read(&json!({"op": "run", "read_only": true})));
        for op in ["set", "delete", "create", "undo", "redo", "export", "save_version", "unknown"] {
            assert!(!offline_read(&json!({"op": op, "read_only": true})));
        }
        for flag in [json!(false), json!(1), json!("true"), Value::Null] {
            assert!(!offline_read(&json!({"op": "run", "read_only": flag})));
        }
        assert!(!offline_read(&json!({"op": "run"})));
    }

    #[test]
    fn an_invalid_path_item_cannot_select_an_unnamed_instance() {
        use kiu_core::{InstanceBuilder, WeakDom};
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        let unnamed = dom.insert(root, InstanceBuilder::new("Folder").with_name(""));
        let doc = Doc::new(dom);
        assert_eq!(resolve(&doc, &json!([""])).unwrap(), unnamed);
        assert!(resolve(&doc, &json!([null])).is_err());
        assert!(resolve(&doc, &json!([2])).is_err());
    }

    #[test]
    fn filtered_paths_use_all_siblings_and_keep_matching_ancestors() {
        use kiu_core::{InstanceBuilder, WeakDom};
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        let first = dom.insert(root, InstanceBuilder::new("Folder").with_name("Map"));
        let second = dom.insert(root, InstanceBuilder::new("Folder").with_name("Map"));
        dom.insert(second, InstanceBuilder::new("Folder").with_name("Door"));
        let door = dom.insert(second, InstanceBuilder::new("Part").with_name("Door"));
        dom.insert(second, InstanceBuilder::new("Part").with_name("Door"));
        let doc = Doc::new(dom);
        assert_eq!(resolve(&doc, &json!("game.Map~0")).unwrap(), first);
        assert_eq!(resolve(&doc, &json!(["Map~2", "Door~2"])).unwrap(), door);
        assert_eq!(resolve(&doc, &json!("Map~2.Door~4")).unwrap_err(), "Map~2 has no child named \"Door\"");
        let result = tree(&doc, &json!({"class":"Part","depth":2})).unwrap();
        assert_eq!(result["path"], "game");
        assert_eq!(result["items"], json!([{
            "name":"Map", "class":"Folder", "path":"Map~2", "children":3,
            "items":[
                {"name":"Door","class":"Part","path":"Map~2.Door~2","children":0},
                {"name":"Door","class":"Part","path":"Map~2.Door~3","children":0}
            ]
        }]));
        let limited = tree(&doc, &json!({"class":"Part","depth":2,"limit":1})).unwrap();
        assert_eq!(limited["truncated"], true);
        assert_eq!(limited["items"][0]["items"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn find_preserves_case_folding_hidden_services_and_limit_reporting() {
        use kiu_core::{InstanceBuilder, WeakDom};
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        let hidden = dom.insert(root, InstanceBuilder::new("Folder").with_name("CoreGui"));
        dom.insert(hidden, InstanceBuilder::new("Part").with_name("Door"));
        let map = dom.insert(root, InstanceBuilder::new("Folder").with_name("Map"));
        for name in ["Door", "DÖÖR", "Outdoor"] {
            dom.insert(map, InstanceBuilder::new("Part").with_name(name));
        }
        let doc = Doc::new(dom);
        let parts = find(&doc, &json!({"class":"Part"})).unwrap();
        assert_eq!(parts["scanned"], 4);
        assert_eq!(parts["results"].as_array().unwrap().len(), 3);
        let partial = find(&doc, &json!({"name":"DOOR","limit":2})).unwrap();
        assert_eq!(partial["results"][0]["path"], "Map.Door");
        assert_eq!(partial["results"][1]["path"], "Map.Outdoor");
        assert_eq!(partial["truncated"], true);
        assert!(partial.get("scanned").is_none());
        let exact = find(&doc, &json!({"name":"döör","exact":true})).unwrap();
        assert_eq!(exact["results"][0]["path"], "Map.DÖÖR");
        let direct = find(&doc, &json!({"under":"CoreGui","name":"door","exact":true})).unwrap();
        assert_eq!(direct["results"][0]["path"], "CoreGui.Door");
    }
}

// --- paths ---

// Per listing. A shared ancestor alone doesn't justify indexing all its siblings.
enum SiblingIndex {
    One(Ref, Option<usize>),
    All(HashMap<Ref, usize>),
}

type SiblingIndexes = HashMap<Ref, SiblingIndex>;

fn ordinal(doc: &Doc, parent: Ref, r: Ref, own: &str, indexes: Option<&mut SiblingIndexes>) -> Option<usize> {
    if parent.is_none() || doc.children_of(parent).len() < 2 {
        return None;
    }
    let Some(indexes) = indexes else { return sibling_ordinal(doc, parent, r, own) };
    let index = indexes.entry(parent).or_insert_with(|| SiblingIndex::One(r, sibling_ordinal(doc, parent, r, own)));
    match index {
        SiblingIndex::One(child, number) if *child == r => *number,
        SiblingIndex::All(ordinals) => ordinals.get(&r).copied(),
        SiblingIndex::One(..) => {
            let ordinals = sibling_ordinals(doc, parent);
            let number = ordinals.get(&r).copied();
            *index = SiblingIndex::All(ordinals);
            number
        }
    }
}

/// Unique dotted path such as `Workspace.Map.Part`, with `~N` when siblings share a name.
fn dotted_path(doc: &Doc, r: Ref, mut indexes: Option<&mut SiblingIndexes>) -> String {
    let root = doc.root();
    let mut segments = Vec::new();
    let mut current = r;
    while !current.is_none() && current != root && doc.exists(current) {
        let name = instance_name(doc, current);
        let parent = doc.parent_of(current);
        segments.push((name, ordinal(doc, parent, current, name, indexes.as_deref_mut())));
        current = parent;
    }
    if segments.is_empty() {
        return "game".into();
    }
    let mut path = String::new();
    for (i, (name, number)) in segments.into_iter().rev().enumerate() {
        if i != 0 {
            path.push('.');
        }
        path.push_str(name);
        if let Some(n) = number {
            let _ = write!(path, "~{n}");
        }
    }
    path
}

pub fn path_of(session: &Session, r: Ref) -> String {
    dotted_path(&session.doc, r, None)
}

fn resolve(doc: &Doc, path: &Value) -> Result<Ref, String> {
    let segments: Vec<&str> = match path {
        Value::Null => Vec::new(),
        Value::String(s) => {
            let s = s.trim();
            let s = if s == "game" { "" } else { s.strip_prefix("game.").unwrap_or(s) };
            if s.is_empty() { Vec::new() } else { s.split('.').collect() }
        }
        Value::Array(items) => items.iter().map(|v| v.as_str().ok_or("path names must be strings"))
            .collect::<Result<_, _>>()?,
        _ => return Err("path must be a dotted string or an array of names".into()),
    };
    let mut current = doc.root();
    for (index, &segment) in segments.iter().enumerate() {
        let (name, ordinal) = segment.rsplit_once('~')
            .and_then(|(name, n)| n.parse::<usize>().ok().map(|n| (name, n))).unwrap_or((segment, 1));
        let mut matches = doc.children_of(current).iter().copied().filter(|&c| instance_name(doc, c) == name);
        current = matches.nth(ordinal.saturating_sub(1)).ok_or_else(|| {
            format!("{} has no child named {name:?}", if index == 0 { "game".to_string() } else { segments[..index].join(".") })
        })?;
    }
    Ok(current)
}

/// What an edit changes or points at. An empty path is the whole place, and no edit means that.
fn one(session: &Session, path: &Value, what: &str) -> Result<Ref, String> {
    let found = resolve(&session.doc, path)?;
    if found == session.doc.root() {
        return Err(format!("{what} must name one instance, such as Workspace.Map.Door"));
    }
    Ok(found)
}

// --- values ---

fn round(n: f32) -> Value {
    json!((n as f64 * 1000.0).round() / 1000.0)
}

fn v3(v: &Vector3) -> Value {
    json!([round(v.x), round(v.y), round(v.z)])
}

fn to_json(session: &Session, class_name: &str, property: &str, value: &Variant) -> Value {
    match value {
        Variant::String(s) => json!(s),
        Variant::Bool(b) => json!(b),
        Variant::Float32(n) => round(*n),
        Variant::Float64(n) => json!(n),
        Variant::Int32(n) => json!(n),
        Variant::Int64(n) => json!(n),
        Variant::Vector3(v) => v3(v),
        Variant::Vector2(v) => json!([round(v.x), round(v.y)]),
        Variant::Color3(c) => json!([round(c.r), round(c.g), round(c.b)]),
        Variant::Color3uint8(c) => json!([c.r, c.g, c.b]),
        Variant::UDim(u) => json!([round(u.scale), u.offset]),
        Variant::UDim2(u) => json!([round(u.x.scale), u.x.offset, round(u.y.scale), u.y.offset]),
        Variant::CFrame(c) => json!({
            "position": v3(&c.position),
            "rotation": [v3(&c.orientation.x), v3(&c.orientation.y), v3(&c.orientation.z)],
        }),
        Variant::Enum(e) => {
            let item = reflect::prop(class_name, property).and_then(|p| match &p.descriptor.data_type {
                DataType::Enum(name) => reflect::enum_item_name(name, e.to_u32()),
                _ => None,
            });
            item.map(|i| json!(i)).unwrap_or_else(|| json!(e.to_u32()))
        }
        Variant::Ref(r) => {
            if r.is_none() || !session.doc.exists(*r) { Value::Null } else { json!(path_of(session, *r)) }
        }
        Variant::BrickColor(b) => json!(*b as u16),
        Variant::ContentId(c) => json!(c.as_str()),
        Variant::Content(c) => c.as_uri().map(|u| json!(u)).unwrap_or_else(|| json!(format!("{c:?}"))),
        Variant::Tags(t) => json!(t.iter().collect::<Vec<_>>()),
        Variant::Attributes(a) => {
            let mut map = Map::new();
            for (k, v) in a.iter() {
                map.insert(k.to_string(), to_json(session, "", "", v));
            }
            Value::Object(map)
        }
        Variant::BinaryString(b) => json!(format!("<binary {} bytes>", AsRef::<[u8]>::as_ref(b).len())),
        Variant::SharedString(s) => json!(format!("<shared {} bytes>", s.data().len())),
        other => {
            let text = format!("{other:?}");
            json!(if text.len() > 200 { format!("{}…", &text[..text.char_indices().nth(200).map(|(i, _)| i).unwrap_or(text.len())]) } else { text })
        }
    }
}

fn numbers(value: &Value, count: usize) -> Result<Vec<f64>, String> {
    let list: Vec<f64> = match value {
        Value::Array(items) => items.iter().filter_map(Value::as_f64).collect(),
        Value::Object(map) => ["x", "y", "z", "w"].iter().filter_map(|k| map.get(*k).and_then(Value::as_f64)).collect(),
        Value::Number(n) => vec![n.as_f64().unwrap_or_default()],
        _ => Vec::new(),
    };
    if list.len() == count { Ok(list) } else { Err(format!("expected {count} numbers")) }
}

fn color(value: &Value) -> Result<[f64; 3], String> {
    if let Some(hex) = value.as_str() {
        let hex = hex.trim_start_matches('#');
        if hex.len() == 6 && hex.is_ascii() {
            let channel = |i: usize| u8::from_str_radix(&hex[i..i + 2], 16).map(|c| c as f64 / 255.0).map_err(|e| e.to_string());
            return Ok([channel(0)?, channel(2)?, channel(4)?]);
        }
        return Err("colors are [r, g, b] (0-1) or \"#rrggbb\"".into());
    }
    let n = numbers(value, 3)?;
    let scale = if n.iter().any(|c| *c > 1.0) { 255.0 } else { 1.0 };
    Ok([n[0] / scale, n[1] / scale, n[2] / scale])
}

fn vector3(n: &[f64]) -> Vector3 {
    Vector3 { x: n[0] as f32, y: n[1] as f32, z: n[2] as f32 }
}

fn from_json(session: &Session, r: Ref, property: &str, value: &Value) -> Result<Variant, String> {
    let class_name = class(&session.doc, r);
    let info = reflect::prop(class_name, property).ok_or_else(|| format!("{class_name} has no property {property}"))?;
    let kind = match &info.descriptor.data_type {
        DataType::Enum(name) => {
            let number = match value {
                Value::String(item) => reflect::enum_item_value(name, item.rsplit('.').next().unwrap_or(item))
                    .ok_or_else(|| format!("{name} has no item {item}"))?,
                _ => value.as_u64().ok_or_else(|| format!("{property} is an Enum.{name}: give an item name or number"))? as u32,
            };
            return Ok(Variant::Enum(Enum::from_u32(number)));
        }
        DataType::Value(kind) => *kind,
        _ => return Err(format!("{property} cannot be set through this API")),
    };
    let fail = |what: &str| format!("{property} expects {what}");
    Ok(match kind {
        VariantType::String => Variant::String(value.as_str().ok_or_else(|| fail("a string"))?.to_string()),
        VariantType::Bool => Variant::Bool(value.as_bool().ok_or_else(|| fail("true or false"))?),
        VariantType::Float32 => Variant::Float32(value.as_f64().ok_or_else(|| fail("a number"))? as f32),
        VariantType::Float64 => Variant::Float64(value.as_f64().ok_or_else(|| fail("a number"))?),
        VariantType::Int32 => Variant::Int32(value.as_i64().ok_or_else(|| fail("an integer"))? as i32),
        VariantType::Int64 => Variant::Int64(value.as_i64().ok_or_else(|| fail("an integer"))?),
        VariantType::Vector3 => Variant::Vector3(vector3(&numbers(value, 3).map_err(|_| fail("[x, y, z]"))?)),
        VariantType::Vector2 => {
            let n = numbers(value, 2).map_err(|_| fail("[x, y]"))?;
            Variant::Vector2(Vector2 { x: n[0] as f32, y: n[1] as f32 })
        }
        VariantType::Color3 => {
            let c = color(value)?;
            Variant::Color3(Color3 { r: c[0] as f32, g: c[1] as f32, b: c[2] as f32 })
        }
        VariantType::Color3uint8 => {
            let c = color(value)?;
            Variant::Color3uint8(Color3uint8 { r: (c[0] * 255.0).round() as u8, g: (c[1] * 255.0).round() as u8, b: (c[2] * 255.0).round() as u8 })
        }
        VariantType::UDim => {
            let n = numbers(value, 2).map_err(|_| fail("[scale, offset]"))?;
            Variant::UDim(UDim { scale: n[0] as f32, offset: n[1] as i32 })
        }
        VariantType::UDim2 => {
            let n = numbers(value, 4).map_err(|_| fail("[xScale, xOffset, yScale, yOffset]"))?;
            Variant::UDim2(UDim2 { x: UDim { scale: n[0] as f32, offset: n[1] as i32 }, y: UDim { scale: n[2] as f32, offset: n[3] as i32 } })
        }
        VariantType::CFrame => {
            let current = match session.doc.get_prop(r, property) {
                Some(Variant::CFrame(c)) => c,
                _ => CFrame { position: Vector3 { x: 0.0, y: 0.0, z: 0.0 }, orientation: identity() },
            };
            match value {
                Value::Object(map) if map.is_empty() || map.keys().any(|key| key != "position" && key != "rotation") => {
                    return Err(fail("{position: [x,y,z], rotation: [[3],[3],[3]]}, one of them or both"));
                }
                Value::Object(map) => {
                    let position = map.get("position").map(|p| numbers(p, 3)).transpose()?.map(|n| vector3(&n)).unwrap_or(current.position);
                    let orientation = match map.get("rotation") {
                        Some(Value::Array(rows)) if rows.len() == 3 => Matrix3 {
                            x: vector3(&numbers(&rows[0], 3)?),
                            y: vector3(&numbers(&rows[1], 3)?),
                            z: vector3(&numbers(&rows[2], 3)?),
                        },
                        None => current.orientation,
                        _ => return Err(fail("{position: [x,y,z], rotation: [[3],[3],[3]]}")),
                    };
                    Variant::CFrame(CFrame { position, orientation })
                }
                _ => Variant::CFrame(CFrame { position: vector3(&numbers(value, 3).map_err(|_| fail("[x, y, z] or {position, rotation}"))?), orientation: current.orientation }),
            }
        }
        VariantType::BrickColor => {
            let number = value.as_u64().ok_or_else(|| fail("a BrickColor number"))? as u16;
            Variant::BrickColor(BrickColor::from_number(number).ok_or_else(|| fail("a valid BrickColor number"))?)
        }
        VariantType::Ref => match value {
            Value::Null => Variant::Ref(Ref::none()),
            other => Variant::Ref(one(session, other, property)?),
        },
        VariantType::ContentId => Variant::ContentId(ContentId::from(value.as_str().ok_or_else(|| fail("a string"))?)),
        VariantType::Content => Variant::Content(Content::from(value.as_str().ok_or_else(|| fail("a string"))?)),
        other => return Err(format!("{property} has type {other:?}, which this API cannot set yet")),
    })
}

fn identity() -> Matrix3 {
    Matrix3 {
        x: Vector3 { x: 1.0, y: 0.0, z: 0.0 },
        y: Vector3 { x: 0.0, y: 1.0, z: 0.0 },
        z: Vector3 { x: 0.0, y: 0.0, z: 1.0 },
    }
}

fn attribute_value(value: &Value) -> Result<Variant, String> {
    Ok(match value {
        Value::String(s) => Variant::String(s.clone()),
        Value::Bool(b) => Variant::Bool(*b),
        Value::Number(n) => Variant::Float64(n.as_f64().unwrap_or_default()),
        Value::Array(items) if items.len() == 3 => Variant::Vector3(vector3(&numbers(value, 3)?)),
        _ => return Err("attribute values are strings, numbers, booleans or [x, y, z]".into()),
    })
}

// --- operations ---

fn local_read(session: &Session, body: &Value) -> Result<Value, String> {
    match body["op"].as_str() {
        Some("tree") => tree(&session.doc, body),
        Some("get") => get(session, body),
        Some("find") => find(&session.doc, body),
        Some("history") => Ok(json!({ "undo": session.doc.undo_label(), "redo": session.doc.redo_label() })),
        Some("run") if body["read_only"] == true => {
            let (code, timeout) = run_arguments(body)?;
            let (_, mut report) = crate::engine::run_edit(crate::engine::scratch_copy(&session.doc), code, timeout);
            report["read_only"] = json!(true);
            Ok(report)
        }
        _ => Err(BRIDGE_UNAVAILABLE.into()),
    }
}

pub(crate) fn handle(session: &mut Session, read_only: bool, body: &Value, deadline: Instant) -> Result<Value, String> {
    let op = body["op"].as_str().ok_or("missing op")?;
    if op == "run" && body.get("read_only").is_some_and(|v| !v.is_boolean()) {
        return Err("read_only must be a boolean".into());
    }
    let writes = mutates(body);
    if writes && read_only {
        let hint = if op == "run" { "; pass read_only=true to run the code on a scratch copy" } else { "" };
        return Err(format!("This Team Create observer is read-only or the bridge has not confirmed a writable session{hint}"));
    }
    if Instant::now() >= deadline || !matches!(&session.client.state, kiu_net::client::State::Live)
        || (writes && session.pump(Duration::from_millis(20)).is_some())
        || !matches!(&session.client.state, kiu_net::client::State::Live)
        || Instant::now() >= deadline
    {
        return Err("Team Create session unavailable or request expired; no operation started".into());
    }
    if offline_read(body) {
        return local_read(session, body);
    }
    let warnings_before = session.client.messages.len();
    session.client.held.clear();
    let ((from, _), removals, started) = (session.client.outgoing(), session.client.removals, Instant::now());
    let mut result = match op {
        "set" => set(session, body),
        "create" => create(session, body),
        "delete" => delete(session, body),
        "undo" => step(session, true),
        "redo" => step(session, false),
        "run" => run(session, body),
        "export" => export(session, body),
        _ => Err(format!("unknown op {op}")),
    }?;
    if matches!(op, "set" | "create" | "delete") {
        // one labelled undo waypoint per call
        let label = match op {
            "set" => format!("set {}", result["path"].as_str().unwrap_or_default()),
            "create" => format!("create {}", result["path"].as_str().unwrap_or_default()),
            _ => format!("delete {}", result["deleted"].as_str().unwrap_or_default()),
        };
        session.doc.commit(&label);
    }
    if writes {
        let (ran, sending) = (started.elapsed(), Instant::now());
        let mut delivery = send_edits(session, matches!(op, "run" | "undo" | "redo"), deadline);
        delivery.time("run_ms", ran);
        delivery.time("send_ms", sending.elapsed());
        delivery.queue(&session.client, from, removals);
        session.batch(OPS.into_iter().find(|name| *name == op).unwrap_or("edit"), from);
        for (level, message) in session.client.messages.iter().skip(warnings_before) {
            delivery.message(message, !matches!(level, kiu_net::client::Level::Info));
        }
        delivery.finish(&mut result, matches!(op, "create" | "set" | "delete" | "undo" | "redo"));
    }
    Ok(result)
}

fn summary(doc: &Doc, r: Ref, indexes: Option<&mut SiblingIndexes>) -> Value {
    Value::Object(Map::from_iter([
        ("name".to_string(), instance_name(doc, r).into()),
        ("class".to_string(), class(doc, r).into()),
        ("path".to_string(), Value::String(dotted_path(doc, r, indexes))),
        ("children".to_string(), doc.children_of(r).len().into()),
    ]))
}

fn tree(doc: &Doc, body: &Value) -> Result<Value, String> {
    let start = resolve(doc, &body["path"])?;
    let depth = body["depth"].as_u64().unwrap_or(1).clamp(1, 6) as usize;
    let limit = body["limit"].as_u64().unwrap_or(200).clamp(1, 2000) as usize;
    let class_filter = body["class"].as_str();
    let mut count = 0;
    let mut truncated = false;
    fn walk(doc: &Doc, r: Ref, depth: usize, limit: usize, filter: Option<&str>, count: &mut usize,
            truncated: &mut bool, indexes: &mut SiblingIndexes) -> Vec<Value> {
        let mut out = Vec::new();
        for &child in doc.children_of(r) {
            if *count >= limit {
                *truncated = true;
                break;
            }
            let nested = if depth > 1 && !doc.children_of(child).is_empty() {
                walk(doc, child, depth - 1, limit, filter, count, truncated, indexes)
            } else {
                Vec::new()
            };
            if !nested.is_empty() || filter.is_none_or(|f| reflect::is_a(class(doc, child), f)) {
                let mut node = summary(doc, child, Some(indexes));
                if !nested.is_empty() {
                    node["items"] = Value::Array(nested);
                }
                *count += 1;
                out.push(node);
            }
        }
        out
    }
    let mut indexes = SiblingIndexes::new();
    let items = walk(doc, start, depth, limit, class_filter, &mut count, &mut truncated, &mut indexes);
    Ok(Value::Object(Map::from_iter([
        ("path".to_string(), Value::String(dotted_path(doc, start, Some(&mut indexes)))),
        ("class".to_string(), class(doc, start).into()),
        ("items".to_string(), Value::Array(items)),
        ("truncated".to_string(), truncated.into()),
    ])))
}

fn get(session: &Session, body: &Value) -> Result<Value, String> {
    let r = resolve(&session.doc, &body["path"])?;
    let class_name = class(&session.doc, r);
    let mut properties = Map::new();
    match body["properties"].as_array() {
        Some(names) => {
            for name in names.iter().filter_map(Value::as_str) {
                let value = match session.doc.get_prop(r, name) {
                    Some(Variant::String(s)) => Value::String(s),
                    Some(v) => to_json(session, class_name, name, &v),
                    None => Value::Null,
                };
                properties.insert(name.to_string(), value);
            }
        }
        None => {
            if let Some(instance) = session.doc.get(r) {
                let mut entries: Vec<_> = instance.properties.iter().map(|(k, v)| (k.as_str(), v))
                    .filter(|&(name, _)| !matches!(name, "Source" | "Attributes" | "Tags" | "ScriptGuid")).collect();
                entries.sort_unstable_by_key(|&(name, _)| name);
                for (name, value) in entries {
                    properties.insert(name.to_string(), to_json(session, class_name, name, value));
                }
            }
        }
    }
    let mut result = summary(&session.doc, r, None);
    result["properties"] = Value::Object(properties);
    if let Some(Variant::Attributes(a)) = session.doc.get_prop(r, "Attributes") {
        if !a.is_empty() {
            result["attributes"] = to_json(session, class_name, "Attributes", &Variant::Attributes(a));
        }
    }
    if let Some(Variant::Tags(t)) = session.doc.get_prop(r, "Tags") {
        if !t.is_empty() {
            result["tags"] = json!(t.iter().collect::<Vec<_>>());
        }
    }
    if crate::paths::is_script(class_name) {
        result["file"] = json!(crate::paths::file_path(&session.doc, r).0);
        result["source_lines"] = json!(session.source_text(r).map(|s| s.lines().count()).unwrap_or(0));
    }
    let parent = session.doc.parent_of(r);
    if !parent.is_none() {
        result["parent"] = json!(path_of(session, parent));
    }
    Ok(result)
}

fn find(doc: &Doc, body: &Value) -> Result<Value, String> {
    let start = resolve(doc, &body["under"])?;
    let name = body["name"].as_str().map(str::to_lowercase);
    let exact = body["exact"].as_bool().unwrap_or(false);
    let class_filter = body["class"].as_str();
    let limit = body["limit"].as_u64().unwrap_or(50).clamp(1, 500) as usize;
    if name.is_none() && class_filter.is_none() {
        return Err("give name and/or class".into());
    }
    let mut lower = String::new();
    let mut matches_name = |candidate: &str, needle: &str| {
        if candidate.is_ascii() {
            if exact {
                return candidate.eq_ignore_ascii_case(needle);
            }
            lower.clear();
            lower.push_str(candidate);
            lower.make_ascii_lowercase();
        } else {
            lower = candidate.to_lowercase();
        }
        if exact { lower == needle } else { lower.contains(needle) }
    };
    let mut indexes = SiblingIndexes::new();
    let mut found = Vec::new();
    let mut scanned = 0usize;
    let root = doc.root();
    let mut stack = vec![start];
    'scan: while let Some(r) = stack.pop() {
        for &child in doc.children_of(r) {
            // Roblox internals (RobloxReplicatedStorage, CoreGui...) only when asked for
            if r == root && internal_service(instance_name(doc, child)) {
                continue;
            }
            scanned += 1;
            if name.as_deref().is_none_or(|n| matches_name(instance_name(doc, child), n))
                && class_filter.is_none_or(|c| reflect::is_a(class(doc, child), c))
            {
                found.push(summary(doc, child, Some(&mut indexes)));
                if found.len() >= limit {
                    break 'scan;
                }
            }
            stack.push(child);
        }
    }
    let truncated = found.len() >= limit;
    let mut result = Map::from_iter([
        ("results".to_string(), Value::Array(found)),
        ("truncated".to_string(), truncated.into()),
    ]);
    if !truncated {
        result.insert("scanned".into(), scanned.into());
    }
    Ok(Value::Object(result))
}

fn internal_service(name: &str) -> bool {
    name.starts_with("Roblox") || matches!(name, "CoreGui" | "CorePackages" | "StudioData" | "PluginGuiService")
}

fn protected(session: &Session, r: Ref) -> bool {
    let root = session.doc.root();
    r == root || session.doc.parent_of(r) == root
}

fn apply_properties(session: &mut Session, r: Ref, properties: &Map<String, Value>) -> Result<(Vec<String>, Vec<String>), String> {
    let mut changed = Vec::new();
    let mut ignored = Vec::new();
    // validate all first so a bad value leaves the instance untouched
    let mut planned: Vec<(String, Variant)> = Vec::new();
    let mut new_parent = None;
    let mut new_name = None;
    for (name, value) in properties {
        match name.as_str() {
            "Name" => new_name = Some(value.as_str().ok_or("Name must be a string")?.to_string()),
            "Parent" => {
                let parent = one(session, value, "Parent")?;
                if parent == r || session.doc.descendants(r).contains(&parent) {
                    return Err("cannot parent an instance to itself or a descendant".into());
                }
                new_parent = Some(parent);
            }
            "Source" => return Err("edit the script file instead (studio/<place>/Files); it syncs with conflict checks".into()),
            "Attributes" => {
                let mut attributes = match session.doc.get_prop(r, "Attributes") {
                    Some(Variant::Attributes(a)) => a,
                    _ => Attributes::new(),
                };
                for (key, item) in value.as_object().ok_or("Attributes must be an object")? {
                    if item.is_null() {
                        attributes.remove(key.as_str());
                    } else {
                        // Studio's own rule for SetAttribute
                        if !(1..=100).contains(&key.len()) || key.starts_with("RBX")
                            || !key.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.')) {
                            return Err(format!("{key:?} cannot be an attribute name: up to 100 letters, digits, _ - and ., not starting with RBX"));
                        }
                        attributes.insert(key.clone(), attribute_value(item)?);
                    }
                }
                planned.push(("Attributes".into(), Variant::Attributes(attributes)));
            }
            "Tags" => {
                let tags: Vec<String> = value.as_array().ok_or("Tags must be a list")?.iter()
                    .map(|t| t.as_str().map(str::to_owned).ok_or("Each tag must be a string")).collect::<Result<_, _>>()?;
                planned.push(("Tags".into(), Variant::Tags(Tags::from(tags))));
            }
            other => planned.push((other.to_string(), from_json(session, r, other, value)?)),
        }
    }
    if let Some(parent) = new_parent {
        if !session.doc.set_parent(r, parent) {
            return Err("Team Create refused the new parent".into());
        }
        changed.push("Parent".into());
    }
    for (name, value) in planned {
        session.doc.set_prop(r, &name, Some(value.clone()));
        if session.doc.get_prop(r, &name).as_ref() == Some(&value) {
            changed.push(name);
        } else {
            ignored.push(name);
        }
    }
    if let Some(name) = new_name {
        session.doc.set_name(r, &name);
        changed.push("Name".into());
    }
    Ok((changed, ignored))
}

fn report_ignored(result: &mut Value, ignored: Vec<String>) {
    if !ignored.is_empty() {
        result["ok"] = json!(false);
        result["warnings"] = json!(["Some properties differed on local readback. Inspect unverified_properties."]);
        result["unverified_properties"] = json!(ignored);
    }
}

fn set(session: &mut Session, body: &Value) -> Result<Value, String> {
    let r = one(session, &body["path"], "path")?;
    let properties = body["properties"].as_object().ok_or("properties must be an object")?;
    if protected(session, r) && (properties.contains_key("Parent") || properties.contains_key("Name")) {
        return Err("services cannot be renamed or moved".into());
    }
    let (changed, ignored) = apply_properties(session, r, properties)?;
    let mut result = json!({ "path": path_of(session, r), "changed": changed });
    report_ignored(&mut result, ignored);
    Ok(result)
}

fn create(session: &mut Session, body: &Value) -> Result<Value, String> {
    let parent = resolve(&session.doc, &body["parent"])?;
    if parent == session.doc.root() {
        return Err("create under a service, not directly under game".into());
    }
    let class_name = body["class"].as_str().ok_or("class is required")?;
    if reflect::class(class_name).is_none() || !reflect::is_creatable(class_name) || reflect::is_service(class_name) {
        return Err(format!("{class_name} is not a creatable class"));
    }
    if !body["properties"].is_null() && !body["properties"].is_object() {
        return Err("properties must be an object".into());
    }
    if body["properties"].get("Parent").is_some() {
        return Err("use parent instead of properties.Parent when creating an instance".into());
    }
    let r = session.doc.create(class_name, Ref::none());
    session.doc.set_name(r, body["name"].as_str().unwrap_or(class_name));
    if crate::paths::is_script(class_name) {
        session.doc.set_prop(r, "ScriptGuid", Some(Variant::String(kiu_net::sync::new_script_guid())));
        session.doc.set_prop(r, "Source", Some(Variant::String(body["source"].as_str().unwrap_or_default().to_string())));
    }
    let mut ignored = Vec::new();
    if let Some(properties) = body["properties"].as_object() {
        match apply_properties(session, r, properties) {
            Ok((_, unverified)) => ignored = unverified,
            Err(error) => {
                session.doc.destroy(r);
                return Err(error);
            }
        }
    }
    // parent last so the server gets the instance and its properties in one step
    if !session.doc.set_parent(r, parent) {
        session.doc.destroy(r);
        return Err("Team Create refused the parent".into());
    }
    let mut result = summary(&session.doc, r, None);
    report_ignored(&mut result, ignored);
    if crate::paths::is_script(class_name) {
        result["file"] = json!(crate::paths::file_path(&session.doc, r).0);
    }
    Ok(result)
}

fn step(session: &mut Session, undo: bool) -> Result<Value, String> {
    let label = if undo { session.doc.undo() } else { session.doc.redo() };
    match label {
        Some(label) => {
            let mut result = json!({ "next_undo": session.doc.undo_label(), "next_redo": session.doc.redo_label() });
            result[if undo { "undone" } else { "redone" }] = json!(label);
            Ok(result)
        }
        None => Err(format!("nothing to {}", if undo { "undo" } else { "redo" })),
    }
}

// --- luau ---

// the main loop (heartbeats, replication) blocks on a run, and the bridge drops us after 20 s silence
const MAX_RUN_SECONDS: f64 = 15.0;

// (server scripts whose Source changed locally, added instances that may hold new scripts)
fn edited_scripts(session: &Session) -> (Vec<Ref>, Vec<Ref>) {
    let doc = &session.doc;
    let (mut sources, mut added) = (Vec::new(), Vec::new());
    let mut seen = std::collections::HashSet::new();
    for event in &doc.bridge_events {
        match event {
            DomEvent::Changed { r, prop } if prop.as_str() == "Source" => {
                if doc.exists(*r) && seen.insert((*r, true)) && session.client.has_draft(doc, *r).is_some() {
                    sources.push(*r);
                }
            }
            DomEvent::ChildAdded { child, .. } if seen.insert((*child, false)) => added.push(*child),
            _ => {}
        }
    }
    (sources, added)
}

const OPS: [&str; 6] = ["set", "create", "delete", "undo", "redo", "run"];
// an edit leaves within a tick of 20 ms; a large one takes a tick for each 64 instances or 1 MB
const SEND_WAIT: Duration = Duration::from_secs(2);

// a changed Source goes out as a confirmed LiveScripting commit like file writes; new scripts
// get a ScriptGuid first
fn send_edits(session: &mut Session, scripts: bool, deadline: Instant) -> delivery::Delivery {
    let (sources, mut added) = if scripts { edited_scripts(session) } else { (vec![], vec![]) };
    let recording = session.doc.record_history;
    session.doc.record_history = false;
    let mut visited = std::collections::HashSet::new();
    while let Some(r) = added.pop() {
        if !visited.insert(r) || !session.doc.exists(r) {
            continue;
        }
        added.extend(session.doc.children_of(r).iter().copied());
        if crate::paths::is_script(class(&session.doc, r))
            && !matches!(session.doc.get_prop(r, "ScriptGuid"), Some(Variant::String(g)) if !g.is_empty())
            && session.client.has_draft(&session.doc, r).is_none()
        {
            session.doc.set_prop(r, "ScriptGuid", Some(Variant::String(kiu_net::sync::new_script_guid())));
        }
    }
    session.doc.record_history = recording;
    let mut delivery = delivery::Delivery::new(session.doc.bridge_events.len(), sources.len());
    let (before, _) = session.client.outgoing();
    let until = deadline.min(Instant::now() + SEND_WAIT);
    let mut ended = session.pump(Duration::from_millis(60)).is_some();
    // The network side reports an edit that it could not write before it counts that edit as done.
    while !ended && session.client.outgoing().0 > before {
        let (queued, left) = session.client.outgoing();
        ended = session.pump(Duration::from_millis(20)).is_some();
        if left >= queued || Instant::now() >= until {
            break;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    if ended {
        delivery.ended = session.end().or(Some("unknown"));
    }
    for r in sources {
        if delivery.ended.is_some() || Instant::now() + Duration::from_secs(15) >= deadline {
            break;
        }
        let Some(Variant::String(text)) = session.doc.get_prop(r, "Source") else { break };
        let file = crate::paths::file_path(&session.doc, r).0;
        let (outcome, message, ended) = crate::confirm_source(session, r, &text, None);
        delivery.script(&file, outcome, &message);
        if ended.is_some() {
            delivery.ended = session.end().or(Some("unknown"));
        }
        if outcome != "applied" {
            break;
        }
    }
    delivery
}

fn run_arguments(body: &Value) -> Result<(&str, Duration), String> {
    let code = body["code"].as_str().filter(|c| !c.trim().is_empty()).ok_or("code is required")?;
    let timeout = Duration::from_secs_f64(body["timeout"].as_f64().unwrap_or(10.0).clamp(0.5, MAX_RUN_SECONDS));
    Ok((code, timeout))
}

// A live run records one undo waypoint, even if the code fails after a mutation.
fn run(session: &mut Session, body: &Value) -> Result<Value, String> {
    let (code, timeout) = run_arguments(body)?;
    let placeholder = kiu_core::Doc::new(kiu_core::WeakDom::new(kiu_core::InstanceBuilder::new("DataModel")));
    let doc = std::mem::replace(&mut session.doc, placeholder);
    let (doc, mut report) = crate::engine::run_edit(doc, code, timeout);
    session.doc = doc;
    let first_line: String = code.lines().map(str::trim).find(|l| !l.is_empty()).unwrap_or_default().chars().take(60).collect();
    session.doc.commit(&format!("luau {first_line}"));
    let mut touched = std::collections::HashSet::new();
    for event in &session.doc.bridge_events {
        let r = match event {
            DomEvent::Changed { r, .. } | DomEvent::AncestryChanged { r, .. } | DomEvent::Destroying { r } | DomEvent::AttributeChanged { r, .. } | DomEvent::TagChanged { r, .. } => *r,
            DomEvent::ChildAdded { child, .. } | DomEvent::ChildRemoved { child, .. } => *child,
        };
        touched.insert(r);
    }
    report["changed_instances"] = json!(touched.len());
    if !touched.is_empty() {
        report["undo"] = json!(session.doc.undo_label());
    }
    Ok(report)
}

// live DataModel with current server sources, as the .rbxl a headless Play test loads
fn export(session: &Session, body: &Value) -> Result<Value, String> {
    let path = std::path::PathBuf::from(body["path"].as_str().ok_or("path is required")?);
    if !path.is_absolute() || path.extension().and_then(|e| e.to_str()) != Some("rbxl") {
        return Err("path must be an absolute .rbxl file path".into());
    }
    let mut copy = crate::engine::scratch_copy(&session.doc);
    let mut scripts = 0;
    for r in crate::paths::scripts(&session.doc) {
        if let Some(source) = session.source_text(r) {
            if !matches!(copy.get_raw(r, "Source"), Some(Variant::String(text)) if text.as_str() == source.as_ref()) {
                copy.set_prop(r, "Source", Some(Variant::String(source.into_owned())));
            }
            scripts += 1;
        }
    }
    kiu_core::io::save_place(&copy.dom, &path).map_err(|e| format!("cannot write {}: {e}", path.display()))?;
    Ok(json!({ "path": path, "instances": copy.dom.descendants().count(), "scripts": scripts }))
}

fn delete(session: &mut Session, body: &Value) -> Result<Value, String> {
    let r = one(session, &body["path"], "path")?;
    if protected(session, r) {
        return Err("services cannot be deleted".into());
    }
    let path = path_of(session, r);
    let descendants = session.doc.descendants(r).len();
    session.doc.destroy(r);
    Ok(json!({ "deleted": path, "descendants": descendants }))
}
