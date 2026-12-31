//! Team Create observer. Joins the session through kiu-net without Studio and speaks the same
//! localhost protocol as `observer.luau`, so the Python bridge still owns files, merges and history.
//! Studio shares the account session: when Studio joins, the server ends ours and the plugin takes over.

mod api;
mod engine;
mod paths;
mod protocol;
mod save;
mod saved;

#[cfg(test)]
use studioworkflow_tc::{overlay, play};

use kiu_core::{Doc, InstanceBuilder, Ref, Variant, WeakDom};
use kiu_net::client::{Client, Level, State, end_code, server_code};
use kiu_net::drafts::DraftStore;
use kiu_net::guard::StudioLook;
use kiu_net::live::{JoinStage, LiveSession, Mode};
use protocol::{Bridge, Failure, Record};
use serde_json::{Value, json};
use std::borrow::Cow;
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, mpsc};
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const EXIT_STUDIO_TOOK_OVER: i32 = 3;
const EXIT_STUDIO_OPEN: i32 = 4;
const EXIT_STUDIO_UNIDENTIFIED: i32 = 5;
const EXIT_CONFIG: i32 = 2;
const OBSERVER_VERSION: &str = env!("CARGO_PKG_VERSION");

// --- options ---

struct Options {
    root: PathBuf,
    alias: String,
    read_only: bool,
    take_over: bool,
    read_saved: bool,
    version: Option<u64>,
    back_to: Option<String>,
    universe: Option<u64>,
}

fn options() -> Result<Options, String> {
    let mut root = None;
    let mut alias = None;
    let mut read_only = false;
    let mut take_over = false;
    let mut read_saved = false;
    let mut version = None;
    let mut back_to = None;
    let mut universe = None;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--root" => root = args.next().map(PathBuf::from),
            "--place" => alias = args.next(),
            "--universe" => universe = args.next().and_then(|v| v.parse().ok()),
            "--read-only" => read_only = true,
            "--take-over" => take_over = true,
            "--read-saved" => read_saved = true,
            "--version" => version = Some(args.next().and_then(|v| v.parse().ok()).ok_or(USAGE)?),
            "--back-to" => back_to = Some(args.next().ok_or(USAGE)?),
            "-h" | "--help" => return Err(USAGE.into()),
            other => return Err(format!("unknown argument {other}\n{USAGE}")),
        }
    }
    Ok(Options {
        root: root.ok_or(USAGE)?,
        alias: alias.ok_or(USAGE)?,
        read_only,
        take_over,
        read_saved,
        version,
        back_to,
        universe,
    })
}

const USAGE: &str = "usage: studioworkflow-tc --root GAME_FOLDER --place ALIAS [--read-saved [--version N | --back-to TIME] | --read-only] [--take-over] [--universe ID]";

struct Workspace {
    port: u16,
    key: String,
    place_id: u64,
    state: PathBuf,
}

fn workspace(root: &Path, alias: &str) -> Result<Workspace, String> {
    if !alias.as_bytes().first().is_some_and(u8::is_ascii_lowercase) || alias.len() > 32
        || !alias.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'_' | b'-'))
    {
        return Err("invalid place alias".into());
    }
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

const LOG_BYTES: u64 = 1_048_576;
static SIGNAL: AtomicI32 = AtomicI32::new(0);

fn stopping(stop: &Path) -> bool {
    SIGNAL.load(Ordering::Relaxed) != 0 || stop.exists()
}

#[cfg(unix)]
extern "C" fn signal_received(number: i32) {
    SIGNAL.store(number, Ordering::Relaxed);
}

fn timestamp() -> String {
    let seconds = now() as u64;
    format!("[{seconds} {:02}:{:02}:{:02} UTC]", seconds / 3600 % 24, seconds / 60 % 60, seconds % 60)
}

fn append_event(path: &Path, line: &str) -> std::io::Result<()> {
    if let Ok(meta) = path.symlink_metadata() {
        if !meta.is_file() {
            return Err(std::io::ErrorKind::InvalidInput.into());
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if meta.nlink() != 1 {
                return Err(std::io::ErrorKind::InvalidInput.into());
            }
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if meta.file_attributes() & 0x400 != 0 {
                return Err(std::io::ErrorKind::InvalidInput.into());
            }
        }
        if meta.len() + line.len() as u64 > LOG_BYTES {
            fs::rename(path, path.with_extension("previous.log"))?;
        }
    }
    OpenOptions::new().create(true).append(true).open(path)?.write_all(line.as_bytes())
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
            "lifetime_lock": true, "version": OBSERVER_VERSION, "offline_reads": true,
            "save_version": true, "sync_details": true,
            // with pid and started, lets the MCP server spot a reused PID
            "exe": std::env::current_exe().ok().and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned())),
            "mode": if read_only { "read-only" } else { "edit" }, "state": "starting",
        });
        Status { file: state.join(format!("tc-{alias}.json")), value, written: Instant::now() - Duration::from_secs(60) }
    }

    fn set(&mut self, key: &str, value: Value) {
        self.value[key] = value;
    }

    fn session(&mut self, bridge: &Bridge) {
        self.set("session", json!(bridge.session()));
        self.set("epoch", json!(bridge.epoch()));
        self.write(true);
    }

    fn event(&self, message: &str) {
        let session = self.value["session"].as_str().unwrap_or("starting");
        let line = format!("{} pid={} session={session} {message}\n", timestamp(), std::process::id());
        // An inherited Windows stderr handle can deny renaming the original log.
        if append_event(&self.file.with_extension("log"), &line).is_err() {
            let _ = append_event(&self.file.with_extension("recent.log"), &line);
        }
    }

    /// Record what the last look at the open Studios rests on. A free place needs no explanation.
    fn studio_check(&mut self, checks: &StudioChecks, found: StudioLook) {
        let mut check = checks.seen.lock().unwrap().clone();
        if found == StudioLook::Free {
            check = Value::Null;
        } else if check["verdict"] != verdict_name(found) {
            check = json!({"verdict": verdict_name(found), "at": now()});
            if found == StudioLook::Unknown {
                check["by"] = json!("timeout");
            }
        }
        self.set("studio_check", check);
    }

    fn finish_if_studio_blocks(&mut self, verdict: StudioLook) -> Option<i32> {
        match verdict {
            StudioLook::Free => None,
            StudioLook::Open => Some(self.finish("studio-open", "studio_open", EXIT_STUDIO_OPEN)),
            StudioLook::Unknown => Some(self.finish("exited", UNIDENTIFIED, EXIT_STUDIO_UNIDENTIFIED)),
        }
    }

    /// The end of a Team Create session, for the record and the log. Codes and numbers only: the text of a
    /// disconnect can hold what the server or the place wrote.
    fn session_end(&mut self, client: &Client, reason: &'static str, stage: &str, since: Instant, watch: Option<&Watch>) {
        let mut end = json!({"reason": reason, "stage": stage, "at": now(), "after_s": seconds(since)});
        if let State::Ended(text) = &client.state && let Some(code) = server_code(text) {
            end["server_code"] = json!(code);
        }
        if let Some(class) = client.last_warning {
            end["warning"] = json!(class);
        }
        let (queued, left) = client.outgoing();
        if queued > left {
            end["not_left"] = json!(queued - left);
        }
        if let Some(batch) = watch.and_then(|w| w.batches.iter().find(|b| left > b.from)) {
            end["last_batch"] = json!({
                "op": batch.op, "edits": batch.to - batch.from, "left": left.min(batch.to) - batch.from, "age_s": seconds(batch.at),
            });
        }
        self.event(&format!("session_end {end}"));
        self.set("last_end", end);
        self.set("copy", Value::Null);
    }

    fn finish(&mut self, state: &str, reason: &str, code: i32) -> i32 {
        self.set("state", json!(state));
        self.set("exit_reason", json!(reason));
        self.set("exit_code", json!(code));
        self.set("ended", json!(now()));
        if state == "exited" {
            self.set("last_error", json!(reason));
        } else if code == EXIT_STUDIO_OPEN {
            self.set("last_error", json!("studio_place_or_universe_conflict"));
        }
        if matches!(code, EXIT_STUDIO_OPEN | EXIT_STUDIO_UNIDENTIFIED) {
            self.set("join_stage", Value::Null);
        }
        self.set("collaborators", json!([]));
        // A reader can briefly prevent replacement of the status file on Windows.
        for attempt in 0..3 {
            if attempt > 0 {
                std::thread::sleep(Duration::from_millis(20));
            }
            if self.persist() {
                break;
            }
        }
        self.event(&format!("exit_reason={reason} exit_code={code}"));
        code
    }

    fn due(&self) -> bool {
        self.written.elapsed() >= Duration::from_secs(2)
    }

    fn write(&mut self, force: bool) {
        if !force && !self.due() {
            return;
        }
        self.persist();
    }

    fn persist(&mut self) -> bool {
        self.value["updated"] = json!(now());
        self.written = Instant::now();
        let temporary = self.file.with_extension(format!("{}-{}.tmp", std::process::id(), self.value["updated"]));
        if let Ok(mut file) = File::create_new(&temporary) {
            // Without the flush a power cut can leave the renamed file full of zeros.
            let wrote = serde_json::to_vec_pretty(&self.value).is_ok_and(|bytes| file.write_all(&bytes).is_ok()) && file.sync_all().is_ok();
            drop(file);
            if wrote && fs::rename(&temporary, &self.file).is_ok() {
                return true;
            }
            let _ = fs::remove_file(temporary);
        }
        false
    }
}

fn log_messages(client: &mut Client, status: &mut Status) {
    let mut warning = None;
    for (level, _) in std::mem::take(&mut client.messages) {
        match level {
            Level::Info => {}
            Level::Warn if warning.is_none() => warning = Some("team_create_warning"),
            Level::Warn => {}
            Level::Error => warning = Some("team_create_error"),
        }
    }
    let class = client.last_warning;
    if let Some(tag) = warning && (status.value["last_warning"] != tag || status.value["last_warning_class"] != json!(class)) {
        status.event(&format!("{tag} class={}", class.unwrap_or("other")));
        status.set("last_warning", json!(tag));
        status.set("last_warning_class", json!(class));
    }
}

// --- session ---

struct Session {
    client: Client,
    doc: Doc,
    watch: Watch,
}

/// What the monotonic clock says of a session.
struct Watch {
    live: Instant,
    // the last instance that the server added, moved or removed in this copy
    moved: Instant,
    // since when no edit waits in the outgoing queue
    idle: Option<Instant>,
    // the newest first
    batches: VecDeque<Batch>,
}

/// The edits of one write: their places in the outgoing queue.
struct Batch {
    op: &'static str,
    from: u64,
    to: u64,
    at: Instant,
}

const BATCHES: usize = 8;
// The network side takes up to 1.5 s each to empty the queue, to hear that the server has it and to say goodbye.
const LEAVE: Duration = Duration::from_secs(5);

fn seconds(since: Instant) -> Value {
    json!((since.elapsed().as_secs_f64() * 10.0).round() / 10.0)
}

enum Ended {
    StudioOpen,
    StudioUnknown,
    StudioTookOver,
    Stopped,
    Lost(&'static str),
}

/// Keep the reason for refusing this join across callbacks.
#[derive(Clone, Default)]
struct Refusal {
    open: Arc<AtomicBool>,
    unknown: Arc<AtomicBool>,
}

impl Refusal {
    fn gives_up(&self, look: StudioLook) -> bool {
        match look {
            StudioLook::Free => return false,
            StudioLook::Open => self.open.store(true, Ordering::Release),
            StudioLook::Unknown => self.unknown.store(true, Ordering::Release),
        }
        true
    }

    /// A Studio seen with the place is never reported as a doubt.
    fn explain(&self, end: Ended) -> Ended {
        match end {
            Ended::StudioUnknown if self.open.load(Ordering::Acquire) => Ended::StudioOpen,
            Ended::StudioOpen if self.unknown.load(Ordering::Acquire) && !self.open.load(Ordering::Acquire) => Ended::StudioUnknown,
            end => end,
        }
    }
}

fn join(universe: u64, place: u64, mode: Mode, drafts: PathBuf, status: &mut Status,
        checks: &StudioChecks) -> Result<Session, Ended> {
    let refusal = Refusal::default();
    let (last, watch) = (refusal.clone(), refusal.clone());
    let mut studio_open = || {
        let found = checks.look();
        found == StudioLook::Open && watch.gives_up(found)
    };
    status.set("state", json!("joining"));
    status.write(true);
    // A Studio can open after our initial check.
    let final_check = checks.clone();
    let guard = move || last.gives_up(final_check.look()) || stopping(&final_check.stop);
    let session = LiveSession::connect_guarded(universe, place, mode, Some(Box::new(guard)))
        .map_err(|_| Ended::Lost("join_failed"))?;
    let client = Client::with_session(session, universe, place, "studioworkflow".into(), DraftStore::new(drafts));
    enter(client, status, &checks.stop, &checks.doubt, &mut studio_open).map_err(|end| refusal.explain(end))
}

const STUDIO_LOOK: Duration = Duration::from_secs(1);
const STUDIO_DOUBT: Duration = Duration::from_secs(20);
const STUDIO_WAIT: Duration = Duration::from_secs(if cfg!(test) { 0 } else { 3 });
const QUERY_LIMIT: Duration = Duration::from_secs(2);
const STOP_POLL: Duration = Duration::from_millis(50);
const UNIDENTIFIED: &str = "studio_unidentified";
const WAITING_STUDIO: &str = "waiting_studio";

#[derive(Default)]
struct Doubt {
    spent: Duration,
    since: Option<Instant>,
}

impl Doubt {
    fn begin(&mut self, at: Instant) {
        self.since.get_or_insert(at);
    }

    fn until(&self) -> Option<Instant> {
        self.since.map(|at| at + STUDIO_DOUBT.saturating_sub(self.spent))
    }

    fn expired(&self, now: Instant) -> bool {
        self.until().is_some_and(|until| now >= until)
    }

    fn clear(&mut self, now: Instant) {
        if let Some(at) = self.since.take() {
            self.spent += now.saturating_duration_since(at);
        }
    }
}

struct Query {
    until: Instant,
    reply: mpsc::SyncSender<StudioLook>,
}

#[derive(Clone)]
struct StudioChecks {
    requests: mpsc::SyncSender<Query>,
    doubt: Arc<Mutex<Doubt>>,
    /// What the last finished look saw, from `checked`.
    seen: Arc<Mutex<Value>>,
    stop: PathBuf,
    guarded: bool,
}

impl StudioChecks {
    fn new(stop: PathBuf, mut probe: impl FnMut() -> StudioLook + Send + 'static) -> Self {
        // One worker even if an OS lookup stalls. Each caller can abandon its own answer.
        let (requests, rx) = mpsc::sync_channel::<Query>(1);
        let path = stop.clone();
        let _ = std::thread::Builder::new().name("studio-check".into()).spawn(move || {
            while let Ok(query) = rx.recv() {
                if stopping(&path) || Instant::now() >= query.until {
                    continue;
                }
                let found = probe();
                if !stopping(&path) && Instant::now() < query.until {
                    let _ = query.reply.send(found);
                }
            }
        });
        Self { requests, stop, doubt: Arc::default(), seen: Arc::default(), guarded: true }
    }

    fn limit(&self, until: Instant) -> Instant {
        self.doubt.lock().unwrap().until().map_or(until, |deadline| until.min(deadline))
    }

    fn finish_attempt(&mut self, result: &Result<Session, Ended>) {
        // An explicit takeover applies to the first attempt only, even if its guard never ran.
        self.guarded = true;
        match result {
            Ok(_) => self.doubt = Arc::default(),
            Err(Ended::StudioUnknown) => self.doubt.lock().unwrap().begin(Instant::now()),
            Err(_) => {}
        }
    }

    fn pause(&self, wait: Duration) {
        let until = Instant::now() + wait;
        while !stopping(&self.stop) {
            let remaining = self.limit(until).saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            std::thread::sleep(STOP_POLL.min(remaining));
        }
    }

    fn look(&self) -> StudioLook {
        if stopping(&self.stop) {
            return StudioLook::Unknown;
        }
        if !self.guarded {
            return StudioLook::Free;
        }
        let began = Instant::now();
        let until = self.limit(began + QUERY_LIMIT);
        if began >= until {
            return StudioLook::Unknown;
        }
        let (reply, rx) = mpsc::sync_channel(1);
        if self.requests.try_send(Query { until, reply }).is_ok() {
            loop {
                let remaining = self.limit(until).saturating_duration_since(Instant::now());
                if remaining.is_zero() || stopping(&self.stop) {
                    break;
                }
                match rx.recv_timeout(STOP_POLL.min(remaining)) {
                    Ok(found) if found != StudioLook::Unknown && !stopping(&self.stop) => {
                        let mut doubt = self.doubt.lock().unwrap();
                        let now = Instant::now();
                        if now >= until || doubt.expired(now) {
                            break;
                        }
                        // A slow, otherwise healthy join must not spend the rest of this budget.
                        if found == StudioLook::Free {
                            doubt.clear(now);
                        }
                        return found;
                    }
                    Err(mpsc::RecvTimeoutError::Timeout) => continue,
                    _ => break,
                }
            }
        }
        self.doubt.lock().unwrap().begin(began);
        StudioLook::Unknown
    }
}

fn settle(checks: &StudioChecks, status: &mut Status) -> StudioLook {
    loop {
        let found = checks.look();
        status.studio_check(checks, found);
        let waiting = status.value["last_error"] == UNIDENTIFIED;
        if found != StudioLook::Unknown {
            if waiting {
                status.set("last_error", Value::Null);
            }
            return found;
        }
        if stopping(&checks.stop) || checks.doubt.lock().unwrap().expired(Instant::now()) {
            return found;
        }
        if !waiting {
            if status.value["state"] != "reconnecting" {
                status.set("state", json!("joining"));
            }
            status.set("last_error", json!(UNIDENTIFIED));
            status.set("join_stage", Value::Null);
            status.event("an open Studio cannot be identified yet; waiting before the join");
        }
        status.write(!waiting);
        checks.pause(STUDIO_LOOK);
    }
}

/// An open Studio has this place, or nothing tells which one it has. Stay until it closes, leaves the place or can be
/// told apart, so that nobody has to connect again. The place's own plugin ends the wait: Studio is the editor then.
fn await_studio(checks: &StudioChecks, status: &mut Status, mut found: StudioLook) -> StudioLook {
    while found != StudioLook::Free && !stopping(&checks.stop) {
        if found == StudioLook::Open && checks.seen.lock().unwrap()["by"] == "plugin" {
            return found;
        }
        let error = if found == StudioLook::Open { "studio_place_or_universe_conflict" } else { UNIDENTIFIED };
        let told = status.value["join_stage"] == WAITING_STUDIO && status.value["last_error"] == error;
        if !told {
            // The bridge follows a change of editor only from an observer that had a session and says so.
            let first = status.value["session"].as_str().is_none_or(|session| session.ends_with("-s0"));
            status.set("state", json!(if first { "joining" } else { "reconnecting" }));
            status.set("join_stage", json!(WAITING_STUDIO));
            status.set("last_error", json!(error));
            status.event(&format!("{error}; waiting for the open Studio, then joining"));
        }
        status.write(!told);
        // Only a join in progress has a limit on doubt. This wait has none and joins on nothing but a clear answer.
        *checks.doubt.lock().unwrap() = Doubt::default();
        checks.pause(STUDIO_WAIT);
        found = checks.look();
        status.studio_check(checks, found);
    }
    if found == StudioLook::Free && status.value["join_stage"] == WAITING_STUDIO {
        status.set("join_stage", Value::Null);
        status.set("last_error", Value::Null);
        status.write(true);
    }
    found
}

/// Roblox can take minutes to answer, and the last session of an account to get in ends the one before it. A
/// Studio that opens this place meanwhile has to be seen first. Dropping the client cancels the join.
fn enter(mut client: Client, status: &mut Status, stop: &Path, doubt: &Mutex<Doubt>,
         studio_open: &mut dyn FnMut() -> bool) -> Result<Session, Ended> {
    let mut scratch = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
    let started = Instant::now();
    let mut looked = (JoinStage::SignIn, started);
    let mut stages: Vec<(JoinStage, Instant)> = Vec::new();
    let reached = |stages: &[(JoinStage, Instant)]| format!("{:?}", stages.last().map_or(JoinStage::SignIn, |s| s.0));
    loop {
        client.poll(&mut scratch, Duration::from_millis(50));
        log_messages(&mut client, status);
        match &client.state {
            State::Ended(reason) => {
                let end = ended(reason);
                let code = match end {
                    Ended::StudioOpen => "studio_open",
                    Ended::StudioUnknown => UNIDENTIFIED,
                    _ => end_code(reason),
                };
                status.session_end(&client, code, &reached(&stages), started, None);
                return Err(end);
            }
            State::Joining { stage, instances, .. } => {
                if stages.last().is_none_or(|(last, _)| last != stage) {
                    stages.push((*stage, Instant::now()));
                }
                if *stage <= JoinStage::Handshake && doubt.lock().unwrap().expired(Instant::now()) {
                    return Err(Ended::StudioUnknown);
                }
                // Handshake starts before the ticket. Receiving proves the server accepted the join.
                if *stage <= JoinStage::Handshake && (*stage != looked.0 || looked.1.elapsed() >= STUDIO_LOOK) {
                    if studio_open() {
                        return Err(Ended::StudioOpen);
                    }
                    looked = (*stage, Instant::now());
                }
                status.set("join_stage", json!(format!("{stage:?}")));
                status.set("instances", json!(instances));
                status.write(false);
            }
            State::Live => {}
        }
        if let Some(dom) = client.take_ready_dom() {
            let mut doc = Doc::new(dom);
            doc.record_bridge = true;
            let ends = stages.iter().skip(1).map(|s| s.1).chain([Instant::now()]);
            let took: Vec<String> = stages.iter().zip(ends).map(|((stage, at), end)| format!("{stage:?} {:.1}", (end - *at).as_secs_f32())).collect();
            status.event(&format!("joined in {:.1} s ({})", started.elapsed().as_secs_f32(), took.join(", ")));
            return Ok(Session::new(client, doc));
        }
        if stopping(stop) {
            return Err(Ended::Stopped);
        }
        if started.elapsed() > Duration::from_secs(300) {
            status.session_end(&client, "join_timeout", &reached(&stages), started, None);
            return Err(Ended::Lost("join_timeout"));
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn ended(reason: &str) -> Ended {
    if kiu_net::client::is_duplicate_login(reason) {
        Ended::StudioTookOver
    } else if kiu_net::live::is_studio_lookup_timeout(reason) {
        Ended::StudioUnknown
    } else if kiu_net::live::is_occupied(reason) {
        Ended::StudioOpen
    } else {
        Ended::Lost("session_lost")
    }
}

impl Session {
    fn new(client: Client, doc: Doc) -> Self {
        let now = Instant::now();
        Session { client, doc, watch: Watch { live: now, moved: now, idle: Some(now), batches: VecDeque::new() } }
    }

    fn poll(&mut self, budget: Duration) {
        if self.client.poll(&mut self.doc, budget).structural {
            self.watch.moved = Instant::now();
        }
        let (queued, left) = self.client.outgoing();
        self.watch.idle = (queued == left).then(|| self.watch.idle.unwrap_or_else(Instant::now));
    }

    /// Notes the edits that `op` put in the outgoing queue after place `from`.
    fn batch(&mut self, op: &'static str, from: u64) {
        let (to, _) = self.client.outgoing();
        if to > from {
            self.watch.batches.truncate(BATCHES - 1);
            self.watch.batches.push_front(Batch { op, from, to, at: Instant::now() });
        }
    }

    /// How settled this copy is, with the session it belongs to. An empty queue says that nothing waits here,
    /// never that the server kept it: only another session shows that.
    fn settled(&self, session: &str) -> Value {
        let (queued, left) = self.client.outgoing();
        let mut copy = json!({"session": session, "outgoing": queued - left, "still_s": seconds(self.watch.moved)});
        if let Some(idle) = self.watch.idle {
            copy["idle_s"] = seconds(idle);
        }
        copy
    }

    /// Why the session ended, as a short code, once it has.
    fn end(&self) -> Option<&'static str> {
        match &self.client.state {
            State::Ended(reason) => Some(end_code(reason)),
            _ => None,
        }
    }

    fn pending_end(&mut self) -> Option<Ended> {
        if matches!(self.client.state, State::Live) && self.client.has_events() {
            self.poll(Duration::from_millis(20));
        }
        match &self.client.state {
            State::Ended(reason) => Some(ended(reason)),
            _ => None,
        }
    }

    fn pump(&mut self, budget: Duration) -> Option<Ended> {
        let events = std::mem::take(&mut self.doc.bridge_events);
        if !events.is_empty() {
            self.client.push_local(&mut self.doc, &events);
        }
        self.poll(budget);
        match &self.client.state {
            State::Ended(reason) => Some(ended(reason)),
            _ => None,
        }
    }

    #[cfg(test)]
    fn source(&self, r: Ref) -> Option<String> {
        self.source_text(r).map(Cow::into_owned)
    }

    fn server_text(&self, r: Ref) -> Option<&str> {
        self.client.model.server_id(r).and_then(|id| self.client.drafts.source(id))
    }

    // borrowed when possible; a scan compares every script's text after each change
    fn source_text(&self, r: Ref) -> Option<Cow<'_, str>> {
        self.server_text(r).map(Cow::Borrowed).or_else(|| document_source(&self.doc, r))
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

/// The first edits that this session could not send, which hold every save until it is renewed.
fn unsent(client: &Client) -> Value {
    if client.unsynced.is_empty() {
        return Value::Null;
    }
    let shown: Vec<String> = client.unsynced.iter().take(3).map(|text| text.chars().take(200).collect()).collect();
    json!({"count": client.unsynced.len(), "first": shown})
}

fn document_source(doc: &Doc, r: Ref) -> Option<Cow<'_, str>> {
    match doc.get_raw(r, "Source") {
        Some(Variant::String(text)) => Some(Cow::Borrowed(text.as_str())),
        Some(_) => None,
        None => match doc.get_prop(r, "Source") {
            Some(Variant::String(text)) => Some(Cow::Owned(text)),
            _ => None,
        },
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
    whole_heartbeat: Instant,
    call: Call,
    pause_until: Option<Instant>,
    read_only: bool,
    api_writable: bool,
    save_ready: bool,
}

// What brings the next heartbeat forward, so that a write does not wait for the one-second beat.
#[derive(Default)]
struct Call {
    // the bridge touches it for every write it queues
    file: PathBuf,
    seen: Option<SystemTime>,
    // the last heartbeat brought a write, and it brings one at a time
    more: bool,
}

impl Call {
    fn due(&mut self) -> bool {
        let time = fs::metadata(&self.file).and_then(|info| info.modified()).ok();
        let touched = time.is_some() && time != self.seen;
        self.seen = time;
        std::mem::take(&mut self.more) || touched
    }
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
    fn scan<'s>(&mut self, session: &'s Session) -> Result<BTreeMap<String, Script<'s>>, Failure> {
        self.collect_scripts(session, false).map(|(_, scripts)| scripts)
    }

    fn changes<'s>(&mut self, session: &'s Session) -> Result<(Vec<String>, BTreeMap<String, Script<'s>>), Failure> {
        self.collect_scripts(session, true)
    }

    // Include unchanged paths when detecting removals from the acknowledged snapshot.
    fn collect_scripts<'s>(&mut self, session: &'s Session, delta: bool) -> Result<(Vec<String>, BTreeMap<String, Script<'s>>), Failure> {
        self.layout.refresh(&session.doc);
        let collision = || Failure::Protocol("script_path_collision".into());
        if self.layout.has_collision(&session.doc) {
            return Err(collision());
        }
        let mut seen = HashSet::with_capacity(if delta { self.sent.len() } else { 0 });
        let mut scripts = BTreeMap::new();
        let mut path = String::new();
        for (placed, item) in self.layout.scripts.iter().enumerate() {
            let r = item.r;
            let Some(source) = session.source_text(r) else { continue };
            let identity = self.identities.entry(r).or_insert_with(|| {
                self.next_identity += 1;
                let id = format!("{}-{:06x}", self.session_tag, self.next_identity);
                self.by_identity.insert(id.clone(), r);
                id
            });
            item.file_into(&session.doc, &mut path);
            let held = if delta && let Some((key, (text, metadata))) = self.sent.get_key_value(&path) {
                if !seen.insert(key.as_str()) {
                    return Err(collision());
                }
                (*text == source).then_some(metadata)
            } else {
                None
            };
            let Cow::Owned(metadata) = item.metadata(&session.doc, identity, held) else { continue };
            if scripts.insert(std::mem::take(&mut path), Script { placed, metadata, source }).is_some() {
                return Err(collision());
            }
        }
        let deleted = if delta && seen.len() < self.sent.len() {
            self.sent.keys().filter(|p| !seen.contains(p.as_str())).cloned().collect()
        } else {
            Vec::new()
        };
        Ok((deleted, scripts))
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

    #[cfg(test)]
    fn snapshot(&mut self, session: &Session) -> Result<usize, Failure> {
        self.send_snapshot(session, None)
    }

    fn send_snapshot(&mut self, session: &Session, reads: api::Reads<'_>) -> Result<usize, Failure> {
        let scan = self.scan(session)?;
        let count = scan.len();
        {
            let layout = &self.layout;
            let records: Vec<Record<'_>> = scan.iter().map(|(path, script)| record(layout, path, script)).collect();
            // a record the bridge would refuse ends the snapshot before the bridge is told of one
            self.bridge.refuse_oversized(&records)?;
            self.bridge.new_snapshot();
            let bridge = &mut self.bridge;
            api::exchange(reads, session, || {
                bridge.post("/snapshot/start", json!({ "count": count }))?;
                bridge.send_batches("/snapshot/batch", &records)?;
                bridge.post("/snapshot/finish", json!({}))
            })?;
        }
        self.sent.retain(|path, _| scan.contains_key(path));
        for (path, script) in scan {
            self.acknowledge(path, script);
        }
        self.initialized = true;
        self.scanned_version = Some(session.doc.version);
        Ok(count)
    }

    #[cfg(test)]
    fn flush(&mut self, session: &Session, force: bool) -> Result<usize, Failure> {
        self.send_changes(session, force, None)
    }

    fn send_changes(&mut self, session: &Session, force: bool, reads: api::Reads<'_>) -> Result<usize, Failure> {
        if !force && self.scanned_version == Some(session.doc.version) {
            return Ok(0);
        }
        let (deleted, changed) = self.changes(session)?;
        let count = changed.len() + deleted.len();
        let fits = {
            let layout = &self.layout;
            let records: Vec<Record<'_>> = changed.iter().map(|(path, script)| record(layout, path, script)).collect();
            // measured before the deletions go: a rename the bridge would refuse keeps its old path
            self.bridge.refuse_oversized(&records)?;
            let bridge = &mut self.bridge;
            let fits = deleted.is_empty() || api::exchange(reads, session, || bridge.delete(&deleted))?;
            if fits {
                for path in &deleted {
                    self.sent.remove(path);
                }
                if !records.is_empty() {
                    api::exchange(reads, session, || bridge.send_batches("/changes", &records))?;
                }
            }
            fits
        };
        if !fits {
            // Nothing was sent. The bridge keeps every path until it has taken the snapshot whole,
            // and drops then what the snapshot leaves out.
            self.send_snapshot(session, reads)?;
            return Ok(count);
        }
        for (path, script) in changed {
            self.acknowledge(path, script);
        }
        // only a flush the bridge took whole counts as this version scanned
        self.scanned_version = Some(session.doc.version);
        Ok(count)
    }

    #[cfg(test)]
    fn heartbeat(&mut self, session: &mut Session, status: &mut Status, stop: &Path) -> Result<Option<Ended>, Failure> {
        self.poll_bridge(session, status, stop, None, &mut save::Saves::default())
    }

    fn poll_bridge(&mut self, session: &mut Session, status: &mut Status, stop: &Path,
                   reads: api::Reads<'_>, saves: &mut save::Saves) -> Result<Option<Ended>, Failure> {
        let started = Instant::now();
        let bridge = &mut self.bridge;
        let response = api::exchange(reads, session, || {
            bridge.post("/heartbeat", json!({ "operation_chunks": true, "package_exports": false }))
        })?;
        if !save::same_owner(&response, bridge.place_id(), bridge.session(), bridge.epoch()) {
            self.api_writable = false;
            self.save_ready = false;
            return Err(Failure::Paused(1.0));
        }
        self.last_heartbeat = started;
        // A bridge busy with another place answers at once, without looking at the pending edits. That tells a save
        // nothing: one already sent goes on, and its receipt waits for a whole answer.
        let whole = response["busy"] != true;
        if whole {
            self.whole_heartbeat = started;
        }
        self.api_writable = self.initialized && api_write_ready(&response)
            && response["epoch"].as_u64() == Some(bridge.epoch()) && response["operations"].is_array();
        self.save_ready = self.api_writable && if whole { save::clean_heartbeat(&response, bridge.epoch()) } else { self.save_ready };
        if !self.api_writable || whole && !self.save_ready {
            // The bridge already delivered this batch. End the save before handling it normally.
            saves.interrupt_sync(&response);
        }
        if let Some(issues) = response.get("sync_issues").and_then(Value::as_array) {
            status.set("sync_issues", Value::Array(issues.clone()));
        }
        if !self.api_writable {
            return Ok(None);
        }
        for operation in response["operations"].as_array().into_iter().flatten() {
            if let Some(end) = self.apply(session, operation, status, stop, reads)? {
                return Ok(Some(end));
            }
            self.call.more = true;
        }
        Ok(None)
    }

    fn apply(&mut self, session: &mut Session, operation: &Value, status: &mut Status, stop: &Path,
             reads: api::Reads<'_>) -> Result<Option<Ended>, Failure> {
        let id = operation["id"].as_str().ok_or(Failure::Protocol("operation without id".into()))?;
        let instance_id = operation["instance_id"].as_str().unwrap_or_default();
        let path = operation["path"].as_str().unwrap_or_default();
        let chunked = if let Some(chunks) = operation.get("chunks").and_then(Value::as_u64) {
            let mut text = String::new();
            let bridge = &mut self.bridge;
            api::exchange(reads, session, || {
                for position in 1..=chunks {
                    let chunk = bridge.post("/operation/chunk", json!({ "id": id, "position": position }))?;
                    text.push_str(chunk["text"].as_str().ok_or(Failure::Protocol("invalid operation chunk".into()))?);
                }
                Ok::<(), Failure>(())
            })?;
            Some(serde_json::from_str::<Value>(&text).map_err(|e| Failure::Protocol(format!("invalid operation content: {e}")))?)
        } else {
            None
        };
        let content = chunked.as_ref().unwrap_or(operation);
        let (Some(baseline), Some(source)) = (content["baseline"].as_str(), content["source"].as_str()) else {
            return Err(Failure::Protocol("operation without source".into()));
        };

        let mut write_attempted = false;
        let mut ended_during = None;
        if stopping(stop) {
            return Ok(Some(Ended::Stopped));
        }
        if let Some(end) = session.pump(Duration::from_millis(20)) {
            return Ok(Some(end));
        }
        let (outcome, message) = match self.by_identity.get(instance_id).copied() {
            _ if self.read_only => ("rejected", "This Team Create observer is read-only".to_string()),
            _ if self.last_heartbeat.elapsed() >= Duration::from_secs(17)
                || operation.get("session").is_some_and(|v| v.as_str() != Some(self.bridge.session()))
                || operation.get("epoch").is_some_and(|v| v.as_u64() != Some(self.bridge.epoch())) =>
                ("rejected", "Expired heartbeat or changed observer session".to_string()),
            Some(r) if session.client.model.server_id(r).is_some() && write_target(&session.doc, r, path)
                && (!path.contains('~') || (self.api_writable
                    && operation["session"].as_str() == Some(self.bridge.session())
                    && operation["epoch"].as_u64() == Some(self.bridge.epoch())
                    && self.sent.get(path).is_some_and(|(_, meta)| meta["instance_id"] == instance_id
                        && meta["script_guid"].is_string() && meta["script_guid"] == operation["script_guid"]))) => {
                if session.source_text(r).as_deref() != Some(baseline) {
                    ("rejected", "Team Create source changed after the local edit began".to_string())
                } else {
                    write_attempted = true;
                    let (outcome, message, end) = commit(session, r, source, path, stop);
                    ended_during = end;
                    (outcome, message)
                }
            }
            _ => ("rejected", "Script identity or path changed".to_string()),
        };
        if let Some(end) = ended_during {
            // /disconnect leaves the delivered operation uncertain for the next snapshot.
            status.event("source_write=uncertain");
            status.set("last_write", json!({ "path": path, "outcome": "uncertain", "message": message, "at": now() }));
            return Ok(Some(end));
        }
        status.event(&format!("source_write={outcome}"));
        status.set("last_write", json!({ "path": path, "outcome": outcome, "message": message, "at": now() }));
        self.send_changes(session, true, reads)?;
        let bridge = &mut self.bridge;
        api::exchange(reads, session, || bridge.post(
            "/operation/result",
            json!({ "id": id, "outcome": outcome, "details": { "message": message, "write_attempted": write_attempted } }),
        ))?;
        Ok(None)
    }
}

fn write_target(doc: &Doc, r: Ref, path: &str) -> bool {
    if !doc.exists(r) || !paths::is_script(paths::class(doc, r)) {
        return false;
    }
    let (file, ambiguous) = paths::file_path(doc, r);
    if ambiguous || file != path {
        return false;
    }
    // Empty names and NUL both encode to %00. Case variants can also share a mirror file.
    let mut check_owners = path.contains("%00");
    let mut current = r;
    while current != doc.root() {
        let parent = doc.parent_of(current);
        let name = paths::name(doc, current);
        if parent.is_none() || (parent == doc.root() && (current == r || !paths::watched_root(name))) {
            return false;
        }
        check_owners |= doc.children_of(parent).iter().any(|&sibling| {
            sibling != current && paths::name(doc, sibling).eq_ignore_ascii_case(name)
        });
        current = parent;
    }
    if check_owners && !path.contains("~g") {
        return !paths::script_files(doc).into_iter().any(|(owner, file, _)| owner != r && file.eq_ignore_ascii_case(path));
    }
    true
}

fn commit(session: &mut Session, r: Ref, source: &str, path: &str, stop: &Path) -> (&'static str, String, Option<Ended>) {
    let target = session.client.model.server_id(r);
    // script writes are LiveScripting commits, not undoable DataModel edits
    let recording = session.doc.record_history;
    session.doc.record_history = false;
    session.doc.set_prop(r, "Source", Some(Variant::String(source.to_string())));
    session.doc.record_history = recording;
    if let Some(end) = session.pump(Duration::from_millis(30)) {
        return ("rejected", format!("Team Create session ended before the write ({})", session.end().unwrap_or("unknown")), Some(end));
    }
    // A RunContext change can move the file without changing the tree version.
    if target.is_none() || target != session.client.model.server_id(r) || !write_target(&session.doc, r, path) {
        if session.doc.exists(r) && target == session.client.model.server_id(r) {
            session.client.discard_draft(&mut session.doc, r);
        }
        return ("rejected", "Script identity changed before commit".into(), None);
    }
    confirm_source(session, r, source, Some(stop))
}

// `source` must already have gone out as a draft through `pump`
fn confirm_source(session: &mut Session, r: Ref, source: &str, stop: Option<&Path>) -> (&'static str, String, Option<Ended>) {
    if stop.is_some_and(stopping) {
        return ("rejected", "Stopped before confirmation".into(), Some(Ended::Stopped));
    }
    let (from, _) = session.client.outgoing();
    let refused = session.client.commit_draft(&session.doc, r, false).is_err();
    session.batch("source", from);
    if refused {
        session.client.discard_draft(&mut session.doc, r);
        return ("rejected", "Team Create refused the commit".into(), None);
    }
    let deadline = Instant::now() + Duration::from_secs(15);
    while Instant::now() < deadline {
        if let Some(end) = session.pump(Duration::from_millis(30)) {
            return ("rejected", format!("Team Create session ended during the write ({})", session.end().unwrap_or("unknown")), Some(end));
        }
        if stop.is_some_and(stopping) {
            return ("rejected", "Stopped during confirmation".into(), Some(Ended::Stopped));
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

fn run(session: &mut Session, observer: &mut Observer, status: &mut Status, stop: &Path,
       api: Option<&api::Api>, saves: &mut save::Saves) -> Ended {
    let mut joined = Instant::now();
    let mut failures = 0u32;
    let mut renew = false;
    let mut last_flush = Instant::now();
    status.set("state", json!("live"));
    status.set("joined", json!(now()));
    status.set("join_stage", Value::Null);
    status.set("last_error", Value::Null);
    status.write(true);
    observer.pause_until = None;
    observer.api_writable = false;
    observer.save_ready = false;
    loop {
        if stopping(stop) {
            return Ended::Stopped;
        }
        if let Some(end) = session.pump(Duration::from_millis(if observer.call.more { 5 } else { 40 })) {
            return end;
        }
        log_messages(&mut session.client, status);
        let paused = observer.pause_until.is_some_and(|t| Instant::now() < t);
        if !paused {
            observer.pause_until = None;
            let heartbeat_due = observer.call.due() || observer.last_heartbeat.elapsed() >= Duration::from_secs(1);
            let flush_due = last_flush.elapsed() >= Duration::from_millis(250);
            let exchange_due = !observer.initialized || heartbeat_due
                || (flush_due && observer.scanned_version != Some(session.doc.version));
            let offline = exchange_due && api.is_some_and(|a| !a.bridge_listening());
            let result: Result<Option<Ended>, Failure> = (|| {
                if offline {
                    return Err(Failure::Transport("bridge_unreachable".into()));
                }
                if !observer.initialized {
                    observer.api_writable = false;
                    if renew {
                        if let Some(end) = session.pending_end() {
                            return Ok(Some(end));
                        }
                        observer.bridge.new_session();
                        status.session(&observer.bridge);
                        renew = false;
                    }
                    let count = observer.send_snapshot(session, api.map(|a| (a, joined)))?;
                    joined = Instant::now();
                    status.event(&format!("snapshot sent: {count} scripts"));
                    status.set("scripts", json!(count));
                    status.write(true);
                }
                let reads = api.map(|a| (a, joined));
                if flush_due {
                    observer.send_changes(session, false, reads)?;
                    last_flush = Instant::now();
                }
                if heartbeat_due {
                    return observer.poll_bridge(session, status, stop, reads, saves);
                }
                Ok(None)
            })();

            if result.is_err() {
                saves.interrupt("bridge_unavailable");
                if let Some(end) = session.pending_end() {
                    return end;
                }
            }
            match result {
                Ok(Some(end)) => return end,
                Ok(None) => {
                    failures = 0;
                    status.set("bridge_error", Value::Null);
                }
                Err(Failure::Paused(seconds)) => {
                    observer.initialized = false;
                    observer.pause_until = Some(Instant::now() + Duration::from_secs_f64(seconds.clamp(1.0, 15.0)));
                }
                Err(Failure::SnapshotRequired) => observer.initialized = false,
                Err(error) => {
                    failures += 1;
                    observer.initialized = false;
                    // No request was attempted on a failed preflight. Keep the original session fence.
                    if !offline && !renew {
                        let bridge = &mut observer.bridge;
                        api::exchange(api.map(|a| (a, joined)), session, || bridge.release());
                        // Keep the old identity until a replacement snapshot can actually start.
                        renew = true;
                    }
                    let message = match error {
                        Failure::Transport(_) => "bridge_unreachable",
                        Failure::Protocol(ref detail) if detail == "script_path_collision" => "script_path_collision",
                        Failure::Protocol(ref detail) if detail.contains("16 MB bridge limit") => "record_too_large",
                        _ => "bridge_protocol_error",
                    };
                    if failures == 1 || failures % 12 == 0 {
                        status.event(message);
                    }
                    status.set("bridge_error", json!(message));
                    status.write(true);
                    observer.pause_until = Some(Instant::now() + Duration::from_secs(2u64.pow(failures.min(3))));
                }
            }
        }
        let ready = observer.initialized && observer.last_heartbeat.elapsed() < Duration::from_secs(1);
        if !ready {
            observer.api_writable = false;
        }
        if let Some(api) = api {
            if stopping(stop) {
                return Ended::Stopped;
            }
            saves.advance(session, observer, status, stop);
            api.drain(session, observer.read_only || !observer.api_writable, joined,
                      ready.then_some(observer.last_heartbeat), saves);
            if let State::Ended(reason) = &session.client.state {
                return ended(reason);
            }
        }
        if status.due() {
            status.set("instances", json!(session.client.model.instance_count()));
            status.set("scripts", json!(observer.sent.len()));
            status.set("collaborators", session.collaborators());
            status.set("copy", session.settled(observer.bridge.session()));
            status.set("unsent", unsent(&session.client));
            status.write(false);
        }
        std::thread::sleep(Duration::from_millis(if paused { 50 } else { 10 }));
    }
}

fn main() {
    let options = match options() {
        Ok(o) => o,
        Err(_) => {
            eprintln!("{} {USAGE}", timestamp());
            std::process::exit(EXIT_CONFIG);
        }
    };
    let workspace = match workspace(&options.root, &options.alias) {
        Ok(w) => w,
        Err(_) => {
            eprintln!("{} invalid workspace configuration or key", timestamp());
            std::process::exit(EXIT_CONFIG);
        }
    };
    if options.read_saved {
        // A running observer keeps the lock below, and this only reads.
        std::process::exit(saved::report(workspace.place_id, options.version, options.back_to.as_deref()));
    }
    let path = workspace.state.join(format!("tc-{}.observer.lock", options.alias));
    let Ok(lock) = OpenOptions::new().create(true).truncate(false).read(true).write(true).open(path) else {
        eprintln!("{} observer lock unavailable", timestamp());
        std::process::exit(EXIT_CONFIG);
    };
    let acquired = (0..=10).any(|attempt| {
        if attempt > 0 {
            std::thread::sleep(Duration::from_millis(25));
        }
        lock.try_lock().is_ok()
    });
    if !acquired {
        eprintln!("{} observer lock busy", timestamp());
        std::process::exit(EXIT_CONFIG);
    }
    #[cfg(unix)]
    unsafe {
        for signal in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
            libc::signal(signal, signal_received as *const () as libc::sighandler_t);
        }
    }
    std::panic::set_hook(Box::new(|_| {}));
    let _ = fs::remove_file(workspace.state.join(format!("tc-{}.stop", options.alias)));
    let mut status = Status::new(&workspace.state, &options.alias, workspace.place_id, options.read_only);
    let session_tag = format!("tc{:x}{:x}", std::process::id(), (now() * 1000.0) as u64);
    status.set("session", json!(format!("{session_tag}-s0")));
    status.set("epoch", json!(0));
    status.write(true);
    status.event("starting");
    let code = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        observe(options, workspace, session_tag, &mut status)
    })).unwrap_or_else(|_| status.finish("exited", "panic", 101));
    std::process::exit(code);
}

fn active_plugin(health: &Value, alias: &str, place: u64) -> bool {
    let row = &health["status"][alias];
    health["ok"] == true && row["place"] == alias
        && row.get("place_id").is_none_or(|id| id.as_u64() == Some(place))
        && row["protocol_version"] == 3 && row["observer_version"].is_null()
        && row["plugin_version"].as_str().is_some_and(|v| !v.is_empty())
        && matches!(row["state"].as_str(), Some("ready" | "refreshing" | "play" | "restart_required"))
        && row["heartbeat_age_seconds"].as_f64().is_some_and(|age| age >= 0.0)
}

/// The bridge looks at the open Studios for the request that comes right before the join.
const STUDIOS_CHECK_SECONDS: f64 = 2.0;

/// Diagnostic only. A different place can share the universe, and a Studio can open after the reply.
fn studios_elsewhere(health: &Value, alias: &str, pid: u32, now: f64) -> bool {
    let reconnect = &health["status"][alias]["auto_reconnect"];
    health["ok"] == true && reconnect["state"] == "joining" && reconnect["studio_elsewhere"] == true
        && reconnect["observer_pid"].as_u64() == Some(u64::from(pid))
        && reconnect["studios_checked_at"].as_f64().is_some_and(|at| (0.0..STUDIOS_CHECK_SECONDS).contains(&(now - at)))
}

fn place_in_studio(health: &Value, alias: &str, universe: u64, place: u64,
                   look: impl FnOnce() -> kiu_net::guard::OpenInStudio) -> StudioLook {
    studio_verdict(health, alias, place, || kiu_net::guard::studio_look(universe, place, &look()))
}

fn studio_verdict(health: &Value, alias: &str, place: u64, lookup: impl FnOnce() -> StudioLook) -> StudioLook {
    if active_plugin(health, alias, place) {
        return StudioLook::Open;
    }
    let found = lookup();
    if found == StudioLook::Open && studios_elsewhere(health, alias, std::process::id(), now()) {
        eprintln!("{} Studio may still have this place or its universe open despite a different place report", timestamp());
    }
    found
}

fn verdict_name(found: StudioLook) -> &'static str {
    match found {
        StudioLook::Free => "free",
        StudioLook::Open => "open",
        StudioLook::Unknown => "unknown",
    }
}

/// The verdict on the open Studios and what it rests on, without a title, a path or the ID of another place.
fn checked(health: &Value, alias: &str, universe: u64, place: u64,
           look: impl FnOnce() -> kiu_net::guard::OpenInStudio) -> (StudioLook, Value) {
    let mut open = None;
    let found = place_in_studio(health, alias, universe, place, || open.insert(look()).clone());
    let mut check = json!({"verdict": verdict_name(found), "at": now(), "by": if open.is_some() { "processes" } else { "plugin" }});
    let row = &health["status"][alias];
    if row["plugin_version"].is_string() && row["observer_version"].is_null() && row["heartbeat_age_seconds"].is_number() {
        check["plugin"] = json!({"pid": row["studio_process"]["pid"], "state": row["state"], "version": row["plugin_version"],
                                 "heartbeat_age_seconds": row["heartbeat_age_seconds"]});
    }
    if let Some(open) = open {
        let studio = |seen: kiu_net::guard::Evidence| {
            let age = seen.started.and_then(|at| SystemTime::now().duration_since(at).ok()).map(|age| age.as_secs());
            json!({"pid": seen.pid, "age_seconds": age, "matched": seen.matched, "from": seen.from, "showing": seen.showing})
        };
        check["studios"] = kiu_net::guard::evidence(universe, place, &open).into_iter().map(studio).collect();
    }
    (found, check)
}

fn handover(status: &mut Status, bridge: &mut Bridge) -> i32 {
    status.set("session", json!(bridge.session()));
    status.set("epoch", json!(bridge.epoch()));
    let code = status.finish("handed-over-to-studio", "duplicate_login", EXIT_STUDIO_TOOK_OVER);
    bridge.release();
    code
}

fn observe(options: Options, workspace: Workspace, session_tag: String, status: &mut Status) -> i32 {
    let universe = match options.universe.map(Ok).unwrap_or_else(|| universe_of(workspace.place_id, &workspace.state)) {
        Ok(u) => u,
        Err(_) => return status.finish("exited", "universe_lookup_failed", EXIT_CONFIG),
    };
    let stop = workspace.state.join(format!("tc-{}.stop", options.alias));
    let api = match api::Api::start(workspace.key.clone(), workspace.port) {
        Ok(api) => {
            status.set("api_port", json!(api.port));
            Some(api)
        }
        Err(_) => {
            status.event("instance_api_unavailable");
            None
        }
    };
    status.set("universe_id", json!(universe));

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
        whole_heartbeat: Instant::now() - Duration::from_secs(10),
        call: Call { file: workspace.state.join(format!("tc-{}.call", options.alias)), ..Call::default() },
        pause_until: None,
        read_only: options.read_only,
        api_writable: false,
        save_ready: false,
    };
    let mode = if options.read_only { Mode::ReadOnly } else { Mode::Edit };
    let drafts = workspace.state.join("tc-drafts").join(workspace.place_id.to_string());
    let mut retry = 0u32;
    let (health, alias, place) = (observer.bridge.health(), options.alias.clone(), workspace.place_id);
    let seen = Arc::<Mutex<Value>>::default();
    let last = seen.clone();
    let mut checks = StudioChecks::new(stop.clone(), move || {
        let (found, check) = checked(&health.read().unwrap_or_default(), &alias, universe, place, kiu_net::guard::open_in_studio);
        *last.lock().unwrap() = check;
        found
    });
    checks.seen = seen;
    checks.guarded = !options.take_over;
    let mut saves = save::Saves::default();

    let code = loop {
        if stopping(&stop) {
            break 0;
        }
        let found = settle(&checks, status);
        let found = await_studio(&checks, status, found);
        if stopping(&stop) {
            break 0;
        }
        if let Some(code) = status.finish_if_studio_blocks(found) {
            return code;
        }
        let joined = join(universe, place, mode, drafts.clone(), status, &checks);
        checks.finish_attempt(&joined);
        let end = match joined {
            Ok(mut session) => {
                retry = 0;
                observer.identities.clear();
                observer.by_identity.clear();
                observer.initialized = false;
                observer.bridge.new_session();
                status.session(&observer.bridge);
                let end = run(&mut session, &mut observer, status, &stop, api.as_ref(), &mut saves);
                saves.disconnected();
                let mut reason = session.end().unwrap_or("unknown");
                if session.end().is_none() && (matches!(end, Ended::Stopped) || stopping(&stop)) {
                    // The process ends next, and with it whatever the network side still had to send.
                    reason = if session.client.leave(LEAVE) { "stop_requested" } else { "stop_cut_short" };
                }
                status.session_end(&session.client, reason, "live", session.watch.live, Some(&session.watch));
                end
            }
            Err(end) => end,
        };
        let end = if stopping(&stop) { Ended::Stopped } else { end };
        match end {
            Ended::Stopped => {
                observer.bridge.release();
                break 0;
            }
            Ended::StudioOpen => {
                observer.bridge.release();
                status.studio_check(&checks, StudioLook::Open);
            }
            Ended::StudioUnknown => {
                observer.bridge.release();
                status.studio_check(&checks, StudioLook::Unknown);
                status.set("last_error", json!(UNIDENTIFIED));
                status.write(true);
                checks.pause(STUDIO_LOOK);
            }
            Ended::StudioTookOver => return handover(status, &mut observer.bridge),
            Ended::Lost(reason) => {
                observer.bridge.release();
                retry += 1;
                let wait = Duration::from_secs((5 * 2u64.pow(retry.min(4))).min(60));
                status.event(&format!("{reason} retry_in={}s", wait.as_secs()));
                status.set("state", json!("reconnecting"));
                status.set("last_error", json!(reason));
                status.write(true);
                checks.pause(wait);
            }
        }
    };
    let _ = std::fs::remove_file(&stop);
    let signal = SIGNAL.load(Ordering::Relaxed);
    if signal != 0 {
        status.set("signal", json!(signal));
        status.finish("stopped", "signal", 128 + signal)
    } else {
        status.finish("stopped", "stop_requested", code)
    }
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod identity_tests {
    use super::*;

    const GUID: &str = "{ABCDEF01-1111-2222-3333-444455556666}";

    fn twins(reverse: bool) -> (Doc, Ref, Ref) {
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        let service = dom.insert(root, InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"));
        let mut insert = |guid: &str| {
            let folder = dom.insert(service, InstanceBuilder::new("Folder").with_name("Shared"));
            dom.insert(folder, InstanceBuilder::new("ModuleScript").with_name("Main")
                .with_property("ScriptGuid", Variant::String(guid.into()))
                .with_property("Source", Variant::String("return 1".into())))
        };
        let a = insert(if reverse { "" } else { GUID });
        let b = insert(if reverse { GUID } else { "" });
        let doc = Doc::new(dom);
        if reverse { (doc, b, a) } else { (doc, a, b) }
    }

    #[test]
    fn ancestor_order_changes_neither_file_nor_saved_overlay_target() {
        let (doc, script, sibling) = twins(false);
        let (file, ambiguous) = paths::file_path(&doc, script);
        assert!(!ambiguous);
        assert_eq!(file, "ReplicatedStorage/Shared/Main~gabcdef01111122223333444455556666.luau");
        assert!(paths::file_path(&doc, sibling).1);
        let mut layout = paths::Layout::default();
        layout.refresh(&doc);
        let (path, meta) = layout.scripts.iter().find(|s| s.r == script).unwrap().record(&doc, "binding");
        assert_eq!(file, path);
        assert_eq!(meta["script_guid"], "abcdef01111122223333444455556666");
        let (mut other, target, untouched) = twins(true);
        assert_eq!(paths::file_path(&other, target).0, file);
        let dir = fixture("overlay");
        let dest = dir.join(&file);
        fs::create_dir_all(dest.parent().unwrap()).unwrap();
        fs::write(dest, "return 2").unwrap();
        let applied = crate::overlay::apply(&mut other, &dir).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(applied.changed, [file]);
        assert_eq!(other.get_prop(target, "Source"), Some(Variant::String("return 2".into())));
        assert_eq!(other.get_prop(untouched, "Source"), Some(Variant::String("return 1".into())));
    }

    #[test]
    fn property_only_collision_invalidates_the_cache_and_the_write_target() {
        let (mut doc, script, sibling) = twins(false);
        let mut layout = paths::Layout::default();
        layout.refresh(&doc);
        doc.set_prop(sibling, "ScriptGuid", Some(Variant::String(GUID.to_ascii_lowercase())));
        layout.refresh(&doc);
        for placed in &layout.scripts {
            assert!(placed.file(&doc).1);
            assert!(placed.record(&doc, "binding").1.get("script_guid").is_none());
        }
        assert!(paths::file_path(&doc, script).1);
        doc.set_prop(script, "ScriptGuid", Some(Variant::String("00000000-0000-0000-0000-000000000000".into())));
        assert!(paths::file_path(&doc, script).1);
    }

    #[test]
    fn write_target_rechecks_colliding_files_under_distinct_names() {
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        let service = dom.insert(root, InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"));
        let script = dom.insert(service, InstanceBuilder::new("ModuleScript").with_name(""));
        let folder = dom.insert(service, InstanceBuilder::new("Folder").with_name("\0"));
        let child = dom.insert(folder, InstanceBuilder::new("ModuleScript").with_name("Main"));
        let mut doc = Doc::new(dom);
        let path = "ReplicatedStorage/%00.luau";
        let nested = "ReplicatedStorage/%00/Main.luau";
        assert!(write_target(&doc, script, path));
        assert!(write_target(&doc, child, nested));
        assert!(!write_target(&doc, child, path));

        let other = doc.insert_builder(InstanceBuilder::new("ModuleScript").with_name("Main"), script);
        assert_eq!(paths::file_path(&doc, other), paths::file_path(&doc, child));
        assert!(!write_target(&doc, child, nested));
        assert!(!write_target(&doc, other, nested));
        assert!(write_target(&doc, script, path));
        doc.set_name(folder, "Other");
        assert!(write_target(&doc, other, nested));
        let twin = doc.insert_builder(InstanceBuilder::new("ModuleScript").with_name("\0"), service);
        assert!(!write_target(&doc, script, path));
        assert!(!write_target(&doc, twin, path));
    }

    #[test]
    fn run_context_can_create_a_case_collision_without_a_tree_change() {
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        let service = dom.insert(root, InstanceBuilder::new("ServerScriptService").with_name("ServerScriptService"));
        let first = dom.insert(service, InstanceBuilder::new("Folder").with_name("Shared"));
        let second = dom.insert(service, InstanceBuilder::new("Folder").with_name("shared"));
        let a = dom.insert(first, InstanceBuilder::new("Script").with_name("Main"));
        let b = dom.insert(second, InstanceBuilder::new("Script").with_name("Main"));
        let mut doc = Doc::new(dom);
        let mut layout = paths::Layout::default();
        let path = "ServerScriptService/Shared/Main.legacy.luau";
        doc.set_prop(b, "RunContext", Some(Variant::Enum(rbx_types::Enum::from_u32(1))));
        layout.refresh(&doc);
        assert!(!layout.has_collision(&doc));
        assert!(write_target(&doc, a, path));
        let old = paths::file_path(&doc, b).0;
        doc.set_prop(b, "RunContext", Some(Variant::Enum(rbx_types::Enum::from_u32(0))));
        assert!(!layout.refresh(&doc));
        assert!(layout.has_collision(&doc));
        assert!(!write_target(&doc, a, path));
        assert!(!write_target(&doc, b, &old));
    }

    #[test]
    fn file_inventory_matches_the_observer_and_write_guard() {
        let (mut doc, script, _) = twins(false);
        let mut layout = paths::Layout::default();
        let mut check = |doc: &Doc| {
            layout.refresh(doc);
            let files = paths::script_files(doc);
            assert_eq!(files.iter().map(|f| f.0).collect::<Vec<_>>(), paths::scripts(doc));
            assert_eq!(files.len(), layout.scripts.len());
            for ((r, file, ambiguous), placed) in files.into_iter().zip(&layout.scripts) {
                assert_eq!(r, placed.r);
                assert_eq!(write_target(doc, r, &file), !ambiguous);
                assert_eq!((file, ambiguous), placed.file(doc));
                assert_eq!(placed.file(doc), paths::file_path(doc, r));
                assert_eq!(placed.full_name, paths::full_name(doc, r));
            }
        };
        let holder = doc.parent_of(script);
        let service = doc.parent_of(holder);
        let third = doc.insert_builder(InstanceBuilder::new("Folder").with_name("Shared"), service);
        let child = doc.insert_builder(InstanceBuilder::new("ModuleScript").with_name("Child"), third);
        let other = doc.insert_builder(InstanceBuilder::new("Script").with_name("A.β "), service);
        doc.set_prop(other, "RunContext", Some(Variant::Enum(rbx_types::Enum::from_u32(3))));
        let guid = "00000000-0000-0000-0000-00000000000A";
        doc.set_prop(script, "ScriptGuid", Some(Variant::String(guid.into())));
        check(&doc);
        assert_eq!(paths::file_path(&doc, child), ("ReplicatedStorage/Shared~3/Child.luau".into(), true));
        assert!(paths::file_path(&doc, script).0.ends_with("~g0000000000000000000000000000000a.luau"));
        assert!(paths::file_path(&doc, other).0.ends_with("A%2E%CE%B2%20.plugin.luau"));
        // An unambiguous script without an explicit Source still participates in uniqueness.
        doc.set_prop(other, "ScriptGuid", Some(Variant::String(format!("{{{guid}}}"))));
        check(&doc);
        assert!(paths::file_path(&doc, script).1);
        doc.set_prop(other, "ScriptGuid", Some(Variant::String("00000000-0000-0000-0000-00000000000Z".into())));
        check(&doc);
        assert!(!paths::file_path(&doc, script).1);
        doc.insert_builder(InstanceBuilder::new("PackageLink"), holder);
        check(&doc);
        assert!(paths::file_path(&doc, script).1);
    }

    #[test]
    fn only_matching_acknowledged_metadata_is_borrowed() {
        use rbx_types::{Attributes, ContentId, Enum, Tags};

        let (mut doc, parent, _) = twins(false);
        let script = doc.insert_builder(InstanceBuilder::new("Script").with_name("Nested"), parent);
        let link = doc.insert_builder(InstanceBuilder::new("PackageLink"), parent);
        doc.insert_builder(InstanceBuilder::new("Configuration").with_name("Settings"), script);
        let mut layout = paths::Layout::default();
        layout.refresh(&doc);
        let placed = layout.scripts.iter().find(|s| s.r == script).unwrap();
        let mut held = placed.record(&doc, "id").1;
        assert!(matches!(placed.metadata(&doc, "id", Some(&held)), Cow::Borrowed(value) if std::ptr::eq(value, &held)));
        assert!(matches!(placed.metadata(&doc, "other", Some(&held)), Cow::Owned(_)));
        for (r, property, value) in [
            (script, "RunContext", Variant::Enum(Enum::from_u32(2))),
            (script, "Attributes", Variant::Attributes(Attributes::new().with("Count", 2.0f64))),
            (script, "Tags", Variant::Tags(Tags::from(vec!["one".to_string(), "two".to_string()]))),
            (link, "PackageId", Variant::ContentId(ContentId::from("rbxassetid://42"))),
        ] {
            doc.set_prop(r, property, Some(value));
            let Cow::Owned(updated) = placed.metadata(&doc, "id", Some(&held)) else { panic!("missed {property}") };
            assert_eq!(updated, placed.record(&doc, "id").1);
            assert!(matches!(placed.metadata(&doc, "id", Some(&held)), Cow::Owned(_)), "unacknowledged {property}");
            held = updated;
        }
        assert_eq!(held["run_context"], "Client");
        assert_eq!(held["attributes"]["Count"], json!({"kind":"number", "value":"2"}));
        assert_eq!(held["tags"], json!(["one", "two"]));
        assert_eq!(held["package"]["id"], "42");
        assert_eq!(held["non_script_children"], json!([{"name":"Settings", "class":"Configuration"}]));
        for key in ["class", "enabled", "ambiguous", "non_script_children", "script_guid"] {
            let mut different = held.clone();
            different[key] = json!("different");
            assert!(matches!(placed.metadata(&doc, "id", Some(&different)), Cow::Owned(_)), "missed {key}");
        }
    }

    fn fixture(name: &str) -> PathBuf {
        let stamp = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
        let dir = std::env::temp_dir().join(format!("tc-{name}-{}-{stamp}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        dir
    }

    #[test]
    fn terminal_status_and_log_keep_pid_session_and_bounded_events() {
        let dir = fixture("exit");
        let mut status = Status::new(&dir, "main", 1, false);
        status.set("session", json!("tc123-s1"));
        let log = dir.join("tc-main.log");
        fs::write(&log, vec![b'x'; LOG_BYTES as usize]).unwrap();
        status.finish("exited", "panic", 101);
        let terminal: Value = serde_json::from_slice(&fs::read(&status.file).unwrap()).unwrap();
        assert_eq!(terminal["pid"], json!(std::process::id()));
        assert_eq!(terminal["session"], "tc123-s1");
        assert_eq!(terminal["exit_reason"], "panic");
        assert_eq!(terminal["last_error"], "panic");
        let line = fs::read_to_string(log).unwrap();
        assert!(line.contains("UTC] pid=") && line.contains("session=tc123-s1 exit_reason=panic"));
        assert!(line.len() < 256);
        fs::remove_dir_all(dir).unwrap();
    }
}
