//! Team Create observer. Joins the session through kiu-net without Studio and speaks the same
//! localhost protocol as `observer.luau`, so the Python bridge still owns files, merges and history.
//! Studio shares the account session: when Studio joins, the server ends ours and the plugin takes over.

mod api;
mod engine;
#[cfg(test)]
mod overlay;
mod paths;
#[cfg(test)]
mod play;
mod protocol;

use kiu_core::{Doc, InstanceBuilder, Ref, Variant, WeakDom};
use kiu_net::client::{Client, Level, State};
use kiu_net::drafts::DraftStore;
use kiu_net::live::{LiveSession, Mode};
use protocol::{Bridge, Failure, Record};
use serde_json::{Value, json};
use std::borrow::Cow;
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const EXIT_STUDIO_TOOK_OVER: i32 = 3;
const EXIT_STUDIO_OPEN: i32 = 4;
const EXIT_CONFIG: i32 = 2;

// --- options ---

struct Options {
    root: PathBuf,
    alias: String,
    read_only: bool,
    take_over: bool,
    universe: Option<u64>,
}

fn options() -> Result<Options, String> {
    let mut root = None;
    let mut alias = None;
    let mut read_only = false;
    let mut take_over = false;
    let mut universe = None;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--root" => root = args.next().map(PathBuf::from),
            "--place" => alias = args.next(),
            "--universe" => universe = args.next().and_then(|v| v.parse().ok()),
            "--read-only" => read_only = true,
            "--take-over" => take_over = true,
            "-h" | "--help" => return Err(USAGE.into()),
            other => return Err(format!("unknown argument {other}\n{USAGE}")),
        }
    }
    Ok(Options {
        root: root.ok_or(USAGE)?,
        alias: alias.ok_or(USAGE)?,
        read_only,
        take_over,
        universe,
    })
}

const USAGE: &str = "usage: studioworkflow-tc --root GAME_FOLDER --place ALIAS [--read-only] [--take-over] [--universe ID]";

struct Workspace {
    port: u16,
    key: String,
    place_id: u64,
    state: PathBuf,
}

fn workspace(root: &Path, alias: &str) -> Result<Workspace, String> {
    let config: Value = std::fs::read_to_string(root.join("studio-workflow.json"))
        .map_err(|e| format!("cannot read studio-workflow.json in {}: {e}", root.display()))
        .and_then(|t| serde_json::from_str(&t).map_err(|e| format!("invalid studio-workflow.json: {e}")))?;
    let port = config["port"].as_u64().filter(|p| (1024..=65535).contains(p)).ok_or("studio-workflow.json has no valid port")? as u16;
    let place_id = config["places"][alias]["place_id"].as_u64().ok_or_else(|| format!("place alias {alias} is not configured"))?;
    let state = root.join(".studio-workflow");
    let key = std::fs::read_to_string(state.join("key")).map_err(|e| format!("cannot read the workspace key: {e}"))?.trim().to_string();
    if key.is_empty() {
        return Err("the workspace key is empty; run studioworkflow init".into());
    }
    Ok(Workspace { port, key, place_id, state })
}

fn universe_of(place: u64, state: &Path) -> Result<u64, String> {
    let cache = state.join(format!("tc-universe-{place}"));
    if let Some(id) = std::fs::read_to_string(&cache).ok().and_then(|t| t.trim().parse().ok()) {
        return Ok(id);
    }
    let url = format!("https://apis.roblox.com/universes/v1/places/{place}/universe");
    let text = ureq::get(&url).call().map_err(|e| format!("universe lookup failed: {e}"))?.body_mut().read_to_string().map_err(|e| e.to_string())?;
    let id = serde_json::from_str::<Value>(&text).ok().and_then(|v| v["universeId"].as_u64()).ok_or("universe lookup returned no universeId")?;
    let _ = std::fs::write(&cache, id.to_string());
    Ok(id)
}

// --- status ---

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

struct Status {
    file: PathBuf,
    value: Value,
    written: Instant,
}

impl Status {
    fn new(state: &Path, alias: &str, place: u64, read_only: bool) -> Self {
        let value = json!({
            "alias": alias, "place_id": place, "pid": std::process::id(), "started": now(),
            // with pid and started, lets the MCP server spot a reused PID
            "exe": std::env::current_exe().ok().and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned())),
            "mode": if read_only { "read-only" } else { "edit" }, "state": "starting",
        });
        Status { file: state.join(format!("tc-{alias}.json")), value, written: Instant::now() - Duration::from_secs(60) }
    }

    fn set(&mut self, key: &str, value: Value) {
        self.value[key] = value;
    }

    fn due(&self) -> bool {
        self.written.elapsed() >= Duration::from_secs(2)
    }

    fn write(&mut self, force: bool) {
        if !force && !self.due() {
            return;
        }
        self.value["updated"] = json!(now());
        let temporary = self.file.with_extension("json.tmp");
        if std::fs::write(&temporary, serde_json::to_vec_pretty(&self.value).unwrap_or_default()).is_ok() {
            let _ = std::fs::rename(&temporary, &self.file);
        }
        self.written = Instant::now();
    }
}

fn log_messages(client: &mut Client, status: &mut Status) {
    for (level, text) in std::mem::take(&mut client.messages) {
        let tag = match level {
            Level::Info => "info",
            Level::Warn => "warn",
            Level::Error => "error",
        };
        eprintln!("[{tag}] {text}");
        if !matches!(level, Level::Info) {
            status.set("last_warning", json!(text));
        }
    }
}

// --- session ---

struct Session {
    client: Client,
    doc: Doc,
}

enum Ended {
    StudioTookOver,
    Stopped,
    Lost(String),
}

fn join(universe: u64, place: u64, mode: Mode, drafts: PathBuf, status: &mut Status, stop: &Path) -> Result<Session, Ended> {
    status.set("state", json!("joining"));
    status.write(true);
    let session = LiveSession::connect(universe, place, mode).map_err(|e| Ended::Lost(format!("join refused: {e}")))?;
    let mut client = Client::with_session(session, universe, place, "studioworkflow".into(), DraftStore::new(drafts));
    let mut scratch = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
    let started = Instant::now();
    loop {
        client.poll(&mut scratch, Duration::from_millis(50));
        log_messages(&mut client, status);
        match &client.state {
            State::Ended(reason) => return Err(ended(reason)),
            State::Joining { stage, instances, .. } => {
                status.set("join_stage", json!(format!("{stage:?}")));
                status.set("instances", json!(instances));
                status.write(false);
            }
            State::Live => {}
        }
        if let Some(dom) = client.take_ready_dom() {
            let mut doc = Doc::new(dom);
            doc.record_bridge = true;
            eprintln!("[info] joined in {:.1} s: {} instances", started.elapsed().as_secs_f32(), client.model.instance_count());
            return Ok(Session { client, doc });
        }
        if stop.exists() {
            return Err(Ended::Stopped);
        }
        if started.elapsed() > Duration::from_secs(300) {
            return Err(Ended::Lost("join timed out".into()));
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn ended(reason: &str) -> Ended {
    if kiu_net::client::is_duplicate_login(reason) {
        Ended::StudioTookOver
    } else {
        Ended::Lost(reason.to_string())
    }
}

impl Session {
    fn pump(&mut self, budget: Duration) -> Option<Ended> {
        let events = std::mem::take(&mut self.doc.bridge_events);
        if !events.is_empty() {
            self.client.push_local(&mut self.doc, &events);
        }
        self.client.poll(&mut self.doc, budget);
        match &self.client.state {
            State::Ended(reason) => Some(ended(reason)),
            _ => None,
        }
    }

    fn source(&self, r: Ref) -> Option<String> {
        self.source_text(r).map(Cow::into_owned)
    }

    fn server_text(&self, r: Ref) -> Option<&str> {
        self.client.model.server_id(r).and_then(|id| self.client.drafts.source(id))
    }

    // borrowed when possible; a scan compares every script's text after each change
    fn source_text(&self, r: Ref) -> Option<Cow<'_, str>> {
        if let Some(text) = self.server_text(r) {
            return Some(Cow::Borrowed(text));
        }
        match self.doc.get_raw(r, "Source") {
            Some(Variant::String(text)) => Some(Cow::Borrowed(text.as_str())),
            Some(_) => None,
            None => match self.doc.get_prop(r, "Source") {
                Some(Variant::String(text)) => Some(Cow::Owned(text)),
                _ => None,
            },
        }
    }

    fn collaborators(&self) -> Value {
        let list: Vec<Value> = self
            .client
            .collaborators(&self.doc)
            .into_iter()
            .filter(|c| !c.me)
            .map(|c| {
                let script = c.script.filter(|r| self.doc.exists(*r)).map(|r| paths::full_name(&self.doc, r));
                json!({ "user_id": c.user_id, "name": c.name, "idle": c.idle, "script": script, "line": c.line })
            })
            .collect();
        Value::Array(list)
    }
}

// --- observer ---

struct Observer {
    bridge: Bridge,
    identities: HashMap<Ref, String>,
    by_identity: HashMap<String, Ref>,
    next_identity: u64,
    session_tag: String,
    // path -> (source, metadata) last acknowledged by the bridge
    sent: HashMap<String, (String, Value)>,
    layout: paths::Layout,
    initialized: bool,
    scanned_version: Option<u64>,
    last_heartbeat: Instant,
    pause_until: Option<Instant>,
    read_only: bool,
    api_writable: bool,
}

fn api_write_ready(heartbeat: &Value) -> bool {
    heartbeat["ok"] == true && heartbeat["complete"] == true
        && heartbeat["outbound_paused"] == false && heartbeat["restart_required"] == false
        && heartbeat["snapshot_required"] == false
}

struct Script<'s> {
    placed: usize,
    metadata: Value,
    source: Cow<'s, str>,
}

fn record<'a>(layout: &'a paths::Layout, path: &'a str, script: &'a Script<'_>) -> Record<'a> {
    Record {
        path,
        instance_path: &layout.scripts[script.placed].full_name,
        source: &script.source,
        sync_status: "Bridge",
        metadata: &script.metadata,
    }
}

impl Observer {
    fn identity(&mut self, r: Ref) -> String {
        if let Some(id) = self.identities.get(&r) {
            return id.clone();
        }
        self.next_identity += 1;
        let id = format!("{}-{:06x}", self.session_tag, self.next_identity);
        self.identities.insert(r, id.clone());
        self.by_identity.insert(id.clone(), r);
        id
    }

    // tree facts are cached in `layout` until the tree changes; properties and text are read fresh
    fn scan<'s>(&mut self, session: &'s Session) -> BTreeMap<String, Script<'s>> {
        self.layout.refresh(&session.doc);
        let mut scripts = BTreeMap::new();
        for placed in 0..self.layout.scripts.len() {
            let r = self.layout.scripts[placed].r;
            let Some(source) = session.source_text(r) else { continue };
            let identity = self.identity(r);
            let (path, metadata) = self.layout.scripts[placed].record(&session.doc, &identity);
            scripts.insert(path, Script { placed, metadata, source });
        }
        scripts
    }

    // only for what the bridge has taken; a text it already holds keeps its allocation
    fn acknowledge(&mut self, path: String, script: Script<'_>) {
        match self.sent.get_mut(&path) {
            Some((source, metadata)) => {
                if *source != script.source {
                    *source = script.source.into_owned();
                }
                *metadata = script.metadata;
            }
            None => {
                self.sent.insert(path, (script.source.into_owned(), script.metadata));
            }
        }
    }

    // (paths the bridge holds that are gone, scripts whose text or metadata it does not hold)
    fn changes<'s>(&mut self, session: &'s Session) -> (Vec<String>, BTreeMap<String, Script<'s>>) {
        let mut scan = self.scan(session);
        let deleted = self.sent.keys().filter(|p| !scan.contains_key(*p)).cloned().collect();
        let sent = &self.sent;
        scan.retain(|path, script| !sent.get(path).is_some_and(|(source, metadata)| *source == script.source && *metadata == script.metadata));
        (deleted, scan)
    }

    fn snapshot(&mut self, session: &Session) -> Result<usize, Failure> {
        let scan = self.scan(session);
        let count = scan.len();
        {
            let layout = &self.layout;
            let records: Vec<Record<'_>> = scan.iter().map(|(path, script)| record(layout, path, script)).collect();
            // a record the bridge would refuse ends the snapshot before the bridge is told of one
            self.bridge.refuse_oversized(&records)?;
            self.bridge.new_snapshot();
            self.bridge.post("/snapshot/start", json!({ "count": count }))?;
            self.bridge.send_batches("/snapshot/batch", &records)?;
            self.bridge.post("/snapshot/finish", json!({}))?;
        }
        // the bridge now holds this scan and nothing else
        self.sent.retain(|path, _| scan.contains_key(path));
        for (path, script) in scan {
            self.acknowledge(path, script);
        }
        self.initialized = true;
        self.scanned_version = Some(session.doc.version);
        Ok(count)
    }

    fn flush(&mut self, session: &Session, force: bool) -> Result<usize, Failure> {
        if !force && self.scanned_version == Some(session.doc.version) {
            return Ok(0);
        }
        let (deleted, changed) = self.changes(session);
        let count = changed.len() + deleted.len();
        let fits = {
            let layout = &self.layout;
            let records: Vec<Record<'_>> = changed.iter().map(|(path, script)| record(layout, path, script)).collect();
            // measured before the deletions go: a rename the bridge would refuse keeps its old path
            self.bridge.refuse_oversized(&records)?;
            let fits = deleted.is_empty() || self.bridge.delete(&deleted)?;
            if fits {
                for path in &deleted {
                    self.sent.remove(path);
                }
                if !records.is_empty() {
                    self.bridge.send_batches("/changes", &records)?;
                }
            }
            fits
        };
        if !fits {
            // Nothing was sent. The bridge keeps every path until it has taken the snapshot whole,
            // and drops then what the snapshot leaves out.
            eprintln!("[sync] {} deletions do not fit one request; sending a snapshot", deleted.len());
            self.snapshot(session)?;
            return Ok(count);
        }
        for (path, script) in changed {
            eprintln!("[sync] Team Create -> files: {path}");
            self.acknowledge(path, script);
        }
        // only a flush the bridge took whole counts as this version scanned
        self.scanned_version = Some(session.doc.version);
        Ok(count)
    }

    fn heartbeat(&mut self, session: &mut Session, status: &mut Status, stop: &Path) -> Result<Option<Ended>, Failure> {
        let response = self.bridge.post("/heartbeat", json!({ "operation_chunks": true, "package_exports": false }))?;
        self.last_heartbeat = Instant::now();
        self.api_writable = api_write_ready(&response);
        if let Some(issues) = response.get("sync_issues").and_then(Value::as_array) {
            status.set("sync_issues", Value::Array(issues.clone()));
        }
        if response.get("outbound_paused") == Some(&Value::Bool(true)) {
            return Ok(None);
        }
        for operation in response.get("operations").and_then(Value::as_array).cloned().unwrap_or_default() {
            if let Some(end) = self.apply(session, operation, status, stop)? {
                return Ok(Some(end));
            }
        }
        Ok(None)
    }

    fn apply(&mut self, session: &mut Session, mut operation: Value, status: &mut Status, stop: &Path) -> Result<Option<Ended>, Failure> {
        let id = operation["id"].as_str().ok_or(Failure::Protocol("operation without id".into()))?.to_string();
        let instance_id = operation["instance_id"].as_str().unwrap_or_default().to_string();
        let path = operation["path"].as_str().unwrap_or_default().to_string();
        if let Some(chunks) = operation.get("chunks").and_then(Value::as_u64) {
            let mut text = String::new();
            for position in 1..=chunks {
                let chunk = self.bridge.post("/operation/chunk", json!({ "id": id, "position": position }))?;
                text.push_str(chunk["text"].as_str().ok_or(Failure::Protocol("invalid operation chunk".into()))?);
            }
            let content: Value = serde_json::from_str(&text).map_err(|e| Failure::Protocol(format!("invalid operation content: {e}")))?;
            operation["baseline"] = content["baseline"].clone();
            operation["source"] = content["source"].clone();
        }
        let (Some(baseline), Some(source)) = (operation["baseline"].as_str().map(str::to_string), operation["source"].as_str().map(str::to_string)) else {
            return Err(Failure::Protocol("operation without source".into()));
        };

        let mut write_attempted = false;
        let mut ended_during = None;
        let (outcome, message) = match self.by_identity.get(&instance_id).copied() {
            _ if self.read_only => ("rejected", "This Team Create observer is read-only".to_string()),
            Some(r) if session.doc.exists(r) && paths::file_path(&session.doc, r).0 == path => {
                if session.source(r).as_deref() != Some(baseline.as_str()) {
                    ("rejected", "Team Create source changed after the local edit began".to_string())
                } else {
                    write_attempted = true;
                    let (outcome, message, end) = commit(session, r, &source, stop);
                    ended_during = end;
                    (outcome, message)
                }
            }
            _ => ("rejected", "Script identity or path changed".to_string()),
        };
        eprintln!("[sync] files -> Team Create: {path}: {outcome} ({message})");
        status.set("last_write", json!({ "path": path, "outcome": outcome, "message": message, "at": now() }));
        if ended_during.is_none() {
            self.flush(session, true)?;
        }
        self.bridge.post(
            "/operation/result",
            json!({ "id": id, "outcome": outcome, "details": { "message": message, "write_attempted": write_attempted } }),
        )?;
        Ok(ended_during)
    }
}

fn commit(session: &mut Session, r: Ref, source: &str, stop: &Path) -> (&'static str, String, Option<Ended>) {
    // script writes are LiveScripting commits, not undoable DataModel edits
    let recording = session.doc.record_history;
    session.doc.record_history = false;
    session.doc.set_prop(r, "Source", Some(Variant::String(source.to_string())));
    session.doc.record_history = recording;
    if let Some(end) = session.pump(Duration::from_millis(30)) {
        return ("rejected", "Team Create session ended before the write".into(), Some(end));
    }
    confirm_source(session, r, source, Some(stop))
}

// `source` must already have gone out as a draft through `pump`
fn confirm_source(session: &mut Session, r: Ref, source: &str, stop: Option<&Path>) -> (&'static str, String, Option<Ended>) {
    if let Err(error) = session.client.commit_draft(&session.doc, r, false) {
        session.client.discard_draft(&mut session.doc, r);
        return ("rejected", format!("Team Create refused the commit: {error}"), None);
    }
    let deadline = Instant::now() + Duration::from_secs(15);
    while Instant::now() < deadline {
        if let Some(end) = session.pump(Duration::from_millis(30)) {
            return ("rejected", "Team Create session ended during the write".into(), Some(end));
        }
        if stop.is_some_and(Path::exists) {
            break;
        }
        match session.client.has_draft(&session.doc, r) {
            Some((_, true, _)) => {
                session.client.discard_draft(&mut session.doc, r);
                return ("rejected", "A collaborator changed this script at the same time".into(), None);
            }
            Some((false, _, false)) | None => {
                if session.server_text(r) == Some(source) {
                    return ("applied", "Source confirmed by the Team Create server".into(), None);
                }
            }
            _ => {}
        }
        // a check copies nothing, so poll tightly and report soon after the echo
        std::thread::sleep(Duration::from_millis(5));
    }
    if session.server_text(r) == Some(source) {
        return ("applied", "Source confirmed by the Team Create server".into(), None);
    }
    session.client.discard_draft(&mut session.doc, r);
    ("rejected", "The Team Create server did not confirm the write in time".into(), None)
}

// --- main loop ---

fn run(session: &mut Session, observer: &mut Observer, status: &mut Status, stop: &Path, api: Option<&api::Api>) -> Ended {
    let mut joined = Instant::now();
    let mut failures = 0u32;
    let mut last_flush = Instant::now();
    status.set("state", json!("live"));
    status.set("joined", json!(now()));
    status.set("join_stage", Value::Null);
    status.set("last_error", Value::Null);
    loop {
        if stop.exists() {
            return Ended::Stopped;
        }
        if let Some(end) = session.pump(Duration::from_millis(40)) {
            return end;
        }
        log_messages(&mut session.client, status);
        if observer.pause_until.is_some_and(|t| Instant::now() < t) {
            std::thread::sleep(Duration::from_millis(50));
            continue;
        }
        observer.pause_until = None;

        let result: Result<Option<Ended>, Failure> = (|| {
            if !observer.initialized {
                observer.api_writable = false;
                let count = observer.snapshot(session)?;
                joined = Instant::now();
                eprintln!("[sync] snapshot sent: {count} scripts");
                status.set("scripts", json!(count));
                status.write(true);
            }
            if last_flush.elapsed() >= Duration::from_millis(250) {
                observer.flush(session, false)?;
                last_flush = Instant::now();
            }
            if observer.last_heartbeat.elapsed() >= Duration::from_secs(1) {
                return observer.heartbeat(session, status, stop);
            }
            Ok(None)
        })();

        match result {
            Ok(Some(end)) => return end,
            Ok(None) => {
                failures = 0;
                if let Some(api) = api && observer.last_heartbeat.elapsed() < Duration::from_secs(1) {
                    if stop.exists() {
                        return Ended::Stopped;
                    }
                    api.drain(session, observer.read_only || !observer.api_writable, joined);
                    if let State::Ended(reason) = &session.client.state {
                        return ended(reason);
                    }
                }
            }
            Err(Failure::Paused(seconds)) => {
                observer.initialized = false;
                observer.pause_until = Some(Instant::now() + Duration::from_secs_f64(seconds.clamp(1.0, 15.0)));
            }
            Err(Failure::SnapshotRequired) => observer.initialized = false,
            Err(error) => {
                failures += 1;
                observer.initialized = false;
                // the bridge fences a session to one epoch; recover with a fresh session
                let _ = observer.bridge.post_quiet("/disconnect", json!({}));
                observer.bridge.new_session();
                let message = error.to_string();
                if failures == 1 || failures % 12 == 0 {
                    eprintln!("[warn] bridge: {message}");
                }
                status.set("bridge_error", json!(message));
                observer.pause_until = Some(Instant::now() + Duration::from_secs(2u64.pow(failures.min(3))));
            }
        }
        if failures == 0 {
            status.set("bridge_error", Value::Null);
        }
        if status.due() {
            status.set("instances", json!(session.client.model.instance_count()));
            status.set("scripts", json!(observer.sent.len()));
            status.set("collaborators", session.collaborators());
            status.write(false);
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn main() {
    let options = match options() {
        Ok(o) => o,
        Err(message) => {
            eprintln!("{message}");
            std::process::exit(EXIT_CONFIG);
        }
    };
    let workspace = match workspace(&options.root, &options.alias) {
        Ok(w) => w,
        Err(message) => {
            eprintln!("{message}");
            std::process::exit(EXIT_CONFIG);
        }
    };
    let universe = match options.universe.map(Ok).unwrap_or_else(|| universe_of(workspace.place_id, &workspace.state)) {
        Ok(u) => u,
        Err(message) => {
            eprintln!("{message}");
            std::process::exit(EXIT_CONFIG);
        }
    };
    let stop = workspace.state.join(format!("tc-{}.stop", options.alias));
    let _ = std::fs::remove_file(&stop);
    let mut status = Status::new(&workspace.state, &options.alias, workspace.place_id, options.read_only);
    let api = match api::Api::start(workspace.key.clone()) {
        Ok(api) => {
            status.set("api_port", json!(api.port));
            Some(api)
        }
        Err(error) => {
            eprintln!("[warn] instance API unavailable: {error}");
            None
        }
    };
    status.set("universe_id", json!(universe));

    if !options.take_over {
        if let Some(conflict) = kiu_net::guard::studio_conflict(universe, workspace.place_id, &kiu_net::guard::open_in_studio()) {
            eprintln!("Roblox Studio has this place open ({conflict}); joining would disconnect it. Close Studio or pass --take-over.");
            status.set("state", json!("studio-open"));
            status.write(true);
            std::process::exit(EXIT_STUDIO_OPEN);
        }
    }

    let session_tag = format!("tc{:x}{:x}", std::process::id(), (now() * 1000.0) as u64);
    let bridge = Bridge::new(workspace.port, workspace.key.clone(), workspace.place_id, session_tag.clone());
    let mut observer = Observer {
        bridge,
        identities: HashMap::new(),
        by_identity: HashMap::new(),
        next_identity: 0,
        session_tag,
        sent: HashMap::new(),
        layout: paths::Layout::default(),
        initialized: false,
        scanned_version: None,
        last_heartbeat: Instant::now() - Duration::from_secs(10),
        pause_until: None,
        read_only: options.read_only,
        api_writable: false,
    };
    let mode = if options.read_only { Mode::ReadOnly } else { Mode::Edit };
    let drafts = workspace.state.join("tc-drafts").join(workspace.place_id.to_string());
    let mut retry = 0u32;

    let code = loop {
        let end = match join(universe, workspace.place_id, mode, drafts.clone(), &mut status, &stop) {
            Ok(mut session) => {
                retry = 0;
                observer.identities.clear();
                observer.by_identity.clear();
                observer.initialized = false;
                observer.bridge.new_session();
                run(&mut session, &mut observer, &mut status, &stop, api.as_ref())
            }
            Err(end) => end,
        };
        let _ = observer.bridge.post_quiet("/disconnect", json!({}));
        match end {
            Ended::Stopped => {
                status.set("state", json!("stopped"));
                break 0;
            }
            Ended::StudioTookOver => {
                eprintln!("[info] Roblox Studio joined this place with the same account; handing over to the Studio plugin");
                status.set("state", json!("handed-over-to-studio"));
                break EXIT_STUDIO_TOOK_OVER;
            }
            Ended::Lost(reason) => {
                retry += 1;
                let wait = Duration::from_secs((5 * 2u64.pow(retry.min(4))).min(60));
                eprintln!("[warn] Team Create session lost: {reason}; rejoining in {} s", wait.as_secs());
                status.set("state", json!("reconnecting"));
                status.set("last_error", json!(reason));
                status.write(true);
                let until = Instant::now() + wait;
                while Instant::now() < until {
                    if stop.exists() {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(200));
                }
                if stop.exists() {
                    status.set("state", json!("stopped"));
                    break 0;
                }
            }
        }
    };
    status.set("collaborators", json!([]));
    status.write(true);
    let _ = std::fs::remove_file(&stop);
    std::process::exit(code);
}

#[cfg(test)]
mod tests;
