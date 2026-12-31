//! Separate serial protocols for guest and Studio workers. Neither can use player saves or game HTTP.
use super::{Doc, Path, PathBuf, Value, api_diagnostics, asset_auth, io, json, overlay, paths, play, simulated_id};
#[cfg(test)]
use super::engine;
use kiu_engine::assets::{AssetBudget, AssetKey, AssetKind, AssetRun, AssetScope, AssetSource, AssetStatus, AssetStores, Priority};
use kiu_gui2d::measure::{FontBytes, FontError, FontSource, FontSourceGuard};
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::io::{BufRead, Read, Seek, Write};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Weak};
use std::time::{Duration, Instant};

const MAX_INPUT: u64 = 8 << 20;
const MAX_PLACE: u64 = 256 << 20;
/// An edit and its next Play come closer than this. After it, the decoded assets only cost memory.
const REST: Duration = Duration::from_secs(10);
const MAX_JOBS: usize = 12;
/// What the host lets a waiting worker hold, the same as in `play_pool.py`.
const MAX_RESIDENT: usize = 1536 << 20;

/// A heap keeps the pages that a Play freed for its next allocation. A resting worker gives them back.
fn settle_heap() {
    #[cfg(windows)]
    {
        #[repr(C)]
        struct Optimize {
            version: u32,
            flags: u32,
        }
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn HeapSetInformation(heap: *mut std::ffi::c_void, class: i32, info: *const std::ffi::c_void, len: usize) -> i32;
        }
        const HEAP_OPTIMIZE_RESOURCES: i32 = 3;
        let ask = Optimize { version: 1, flags: 0 };
        // SAFETY: a null heap means every heap of this process, and `ask` outlives the call.
        unsafe {
            HeapSetInformation(std::ptr::null_mut(), HEAP_OPTIMIZE_RESOURCES, (&raw const ask).cast(), size_of::<Optimize>());
        }
    }
}

#[cfg(windows)]
#[repr(C)]
#[derive(Default)]
struct Counters {
    size: u32,
    faults: u32,
    peak: usize,
    resident: usize,
    pools: [usize; 4],
    committed: usize,
    peak_committed: usize,
}

/// Zeros when the system does not say.
#[cfg(windows)]
fn counters() -> Counters {
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetCurrentProcess() -> *mut std::ffi::c_void;
        fn K32GetProcessMemoryInfo(process: *mut std::ffi::c_void, info: *mut Counters, len: u32) -> i32;
    }
    let mut info = Counters { size: size_of::<Counters>() as u32, ..Default::default() };
    // SAFETY: the handle of this process needs no closing, and `info` has the size it tells.
    let told = unsafe { K32GetProcessMemoryInfo(GetCurrentProcess(), &raw mut info, info.size) };
    if told == 0 { Counters::default() } else { info }
}

#[cfg(not(windows))]
fn status_bytes(status: &str, name: &str) -> usize {
    status.lines().find_map(|line| line.strip_prefix(name)?.trim().strip_suffix("kB")?.trim().parse::<usize>().ok())
        .map_or(0, |kib| kib << 10)
}

/// 0 when the system does not say. The host measures by itself.
fn resident() -> usize {
    #[cfg(windows)]
    {
        counters().resident
    }
    #[cfg(not(windows))]
    {
        status_bytes(&fs::read_to_string("/proc/self/status").unwrap_or_default(), "VmRSS:")
    }
}

/// A Play that holds this much is told: a worker process ends at 3 GiB, see `play_pool.py`.
pub(super) const NEAR_LIMIT_MB: usize = 2048;

/// MB that this process holds now, and the most it held, by what its system limits: committed memory on Windows, the
/// footprint on macOS, resident memory on Linux. Zeros when the system does not say.
pub(super) fn held_mb() -> [usize; 2] {
    #[cfg(windows)]
    let [now, most] = {
        let info = counters();
        [info.committed, info.peak_committed]
    };
    #[cfg(target_os = "macos")]
    let [now, most] = {
        let mut info = std::mem::MaybeUninit::<libc::rusage_info_v4>::zeroed();
        // SAFETY: the flavor names the struct that the pointer leads to, and zeros are a valid one.
        let info = unsafe {
            libc::proc_pid_rusage(libc::getpid(), libc::RUSAGE_INFO_V4, info.as_mut_ptr().cast());
            info.assume_init()
        };
        [info.ri_phys_footprint as usize, info.ri_lifetime_max_phys_footprint as usize]
    };
    #[cfg(not(any(windows, target_os = "macos")))]
    let [now, most] = {
        let status = fs::read_to_string("/proc/self/status").unwrap_or_default();
        [status_bytes(&status, "VmRSS:"), status_bytes(&status, "VmHWM:")]
    };
    [now >> 20, most >> 20]
}

/// The host measures this process a few seconds after a report that says `settling`, when the memory of its Play has
/// left. Only a worker still over the limit waits, and then lets go of the assets it kept.
fn give_back(resident: impl Fn() -> usize, trim: impl FnOnce(), wait: Duration) {
    let settled = || {
        let limit = Instant::now() + wait;
        loop {
            if resident() <= MAX_RESIDENT {
                return true;
            }
            settle_heap();
            if Instant::now() >= limit {
                return resident() <= MAX_RESIDENT;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    };
    if !settled() {
        trim();
        settled();
    }
}

/// Only before guest engine startup. Authenticated runs must keep the broker in the request path.
pub(super) unsafe fn guest_support() -> Result<(), String> {
    if let Some(value) = std::env::var_os("SW_PLAY_GUEST_SUPPORT") {
        let dir = PathBuf::from(value);
        let bad = "invalid private guest cache";
        let info = fs::symlink_metadata(&dir).map_err(|_| bad)?;
        if !dir.is_absolute() || !info.is_dir() || !overlay::plain(&info) {
            return Err(bad.into());
        }
        unsafe { std::env::set_var("KIUSTUDIO_SUPPORT_DIR", dir) };
    }
    Ok(())
}

pub(super) fn validate(request: &Value, resident: bool) -> Result<(), String> {
    if request.get("force").is_some_and(|v| !v.is_boolean()) {
        return Err("force must be true or false".into());
    }
    let check = request["mode"] == "check";
    if !resident && !check {
        return Ok(());
    }
    let fields = request.as_object().ok_or("expected a Play request")?;
    let guest = ["file", "seconds", "probe", "probe_target", "allow_http", "limit", "strict_apis",
        "user", "on", "local_scripts", "force", "capture_dir", "reset_failed_assets", "reset_profile"];
    if fields.keys().any(|key| !guest.contains(&key.as_str()) && !play::FIELDS.contains(&key.as_str()))
        || request.get("allow_http").is_some_and(|v| v != false)
        || request.get("reset_profile").is_some_and(|v| v != false)
        || check && request.get("reset_failed_assets").is_some_and(|v| v != false)
    {
        return Err("check and guest --serve require guest Play without HTTP, assets options, profiles, seeds, perf or replication".into());
    }
    if check {
        if fields.contains_key("capture_dir") || request["steps"].as_array()
            .is_some_and(|steps| steps.iter().any(|step| step.get("capture").is_some()))
        {
            return Err("mode=check cannot capture frames".into());
        }
        for user in std::iter::once(&request["user"]).chain(request["players"].as_array().into_iter().flatten()) {
            if !user.is_null() && !simulated_id(user).is_some_and(|id| id <= 0) {
                return Err("mode=check is offline. Use local player IDs (0 or negative).".into());
            }
        }
    }
    Ok(())
}

fn check_run(report: &mut Value) {
    let errors = report["problems"]["errors"].as_u64().unwrap_or(0);
    if errors > 0 || report.get("errors").is_some() || report.get("errors_more").is_some()
        || report.get("probe").is_some_and(|p| !api_diagnostics::probe_complete(p))
    {
        report["ok"] = json!(false);
    }
}

pub(super) fn display(request: &Value, report: Value) -> Value {
    if request["report"] != "verdict" {
        return report;
    }
    let mut result = json!({"ok":report["ok"]});
    if let Some(phases) = report["time"].get("phases_ms") {
        result["time"] = json!({"phases_ms": phases});
    }
    for key in ["mode", "failed_step", "steps_ok", "render_incomplete", "assets_failed", "asset_auth", "error",
                "reused", "place_cache_hit", "partial"] {
        if let Some(value) = report.get(key) {
            result[key] = value.clone();
        }
    }
    let mut errors = Vec::new();
    let mut count = 0u64;
    let runs = report["runs"].as_array().map(Vec::as_slice).unwrap_or(std::slice::from_ref(&report));
    for run in runs {
        if result["failed_step"].is_null() && !run["failed_step"].is_null() {
            result["failed_step"] = run["failed_step"].clone();
        }
        count = count.saturating_add(run["problems"]["errors"].as_u64().unwrap_or(0));
        for group in run["problems"]["groups"].as_array().into_iter().flatten() {
            if group["level"] == "error" && errors.len() < 3 {
                errors.push(group["message"].as_str().unwrap_or("").chars().take(160).collect::<String>());
            }
        }
    }
    result["error_count"] = json!(count);
    result["errors"] = json!(errors);
    if let Some(shots) = report["visual"]["captures"].as_array() {
        result["png"] = json!(shots.iter().take(3).filter_map(|s| s["path"].as_str()).collect::<Vec<_>>());
    }
    if let Some(text) = report["summary"].as_str() {
        result["summary"] = json!(text.chars().take(240).collect::<String>());
    }
    result
}

pub(super) fn run(
    request: &Value, temp: &Path, cached: Option<&Place>, resources: &mut Resources,
) -> Result<Value, String> {
    let mut result = if request["report"] == "verdict" {
        let mut native = request.clone();
        native["report"] = json!("full");
        super::play(&native, temp, cached, resources)?
    } else {
        super::play(request, temp, cached, resources)?
    };
    resources.spent = take_fault(&mut result);
    if request["mode"] == "check" {
        if let Some(runs) = result.get_mut("runs").and_then(Value::as_array_mut) {
            runs.iter_mut().for_each(check_run);
            if runs.iter().any(|run| run["ok"] != true) {
                result["ok"] = json!(false);
            }
        } else {
            check_run(&mut result);
        }
        result["mode"] = json!("check");
    }
    Ok(result)
}

struct Edit {
    id: kiu_core::Ref,
    script: kiu_core::Instance,
    digest: Option<blake3::Hash>,
}

#[derive(Default)]
struct Scripts {
    /// None for ambiguous paths, which stay ambiguous until the saved place changes.
    files: Option<BTreeMap<String, kiu_core::Ref>>,
    edits: BTreeMap<String, Edit>,
}

fn manifest(root: &Path) -> Result<BTreeMap<String, usize>, String> {
    let mut paths = BTreeMap::new();
    let mut pending = vec![root.to_path_buf()];
    let mut entries = 0;
    let mut bytes = 0u64;
    let marker = root.join(overlay::FOLDER_MARKER);
    let bad = "invalid or oversized local_scripts snapshot";
    while let Some(dir) = pending.pop() {
        let info = fs::symlink_metadata(&dir).map_err(|_| bad)?;
        if !overlay::plain(&info) || !info.is_dir() {
            return Err(bad.into());
        }
        for entry in fs::read_dir(dir).map_err(|_| bad)? {
            let path = entry.map_err(|_| bad)?.path();
            let info = fs::symlink_metadata(&path).map_err(|_| bad)?;
            if path != marker || !info.is_file() {
                entries += 1;
            }
            if entries > 50_000 || !overlay::plain(&info) {
                return Err(bad.into());
            }
            if info.is_dir() {
                pending.push(path);
            } else if path.file_name().and_then(|s| s.to_str()).ok_or(bad)?.ends_with(".luau") {
                bytes = bytes.saturating_add(info.len());
                if !info.is_file() || bytes > 128 << 20 {
                    return Err(bad.into());
                }
                let name = path.strip_prefix(root).map_err(|_| bad)?.to_str().ok_or(bad)?;
                paths.insert(name.replace(std::path::MAIN_SEPARATOR, "/"), info.len() as usize);
            }
        }
    }
    Ok(paths)
}

impl Scripts {
    fn new(doc: &Doc) -> Self {
        let mut files = BTreeMap::new();
        let scripts = paths::script_files(doc);
        let mut folded = HashSet::with_capacity(scripts.len());
        for (id, name, ambiguous) in scripts {
            if ambiguous || !folded.insert(name.to_ascii_lowercase()) {
                return Self::default();
            }
            files.insert(name, id);
        }
        Self { files: Some(files), edits: BTreeMap::new() }
    }

    // Structural changes, path aliases and ambiguous names retain overlay::apply semantics.
    fn update(
        &mut self, base: &Doc, root: &Path, selected: BTreeMap<String, usize>, mut key: Option<&mut blake3::Hasher>,
    ) -> Result<Option<Value>, String> {
        let Some(files) = &self.files else { return Ok(None) };
        let Some(missing) = files.len().checked_sub(selected.len()) else { return Ok(None) };
        let ids = if missing == 0 {
            if files.keys().ne(selected.keys()) {
                return Ok(None);
            }
            files.values().copied().collect()
        } else {
            let Some(ids) = selected.keys().map(|name| files.get(name).copied()).collect::<Option<Vec<_>>>() else {
                return Ok(None);
            };
            self.edits.retain(|name, _| selected.contains_key(name));
            ids
        };
        let mut report = overlay::Overlay { create_folders: overlay::create_folders(root)?, ..Default::default() };
        if let Some(hash) = &mut key {
            hash.update(b"overlay").update(&[u8::from(report.create_folders)]).update(&(selected.len() as u64).to_le_bytes());
        }
        let only_in_place = (missing > 0).then(|| {
            overlay::listed_paths(files.keys().filter(|name| !selected.contains_key(*name)), missing)
        });
        let source = kiu_core::ustr("Source");
        let mut bytes = Vec::new();
        let mut remaining = 128u64 << 20;
        for ((name, expected), id) in selected.into_iter().zip(ids) {
            bytes.clear();
            bytes.reserve_exact(expected.min(remaining as usize) + 1);
            let size = match fs::File::open(root.join(&name))
                .and_then(|file| file.take(expected as u64 + 1).read_to_end(&mut bytes))
            {
                Ok(size) => size as u64,
                Err(error) if error.kind() == std::io::ErrorKind::InvalidData => return Ok(None),
                Err(_) => return Err("cannot read local script".into()),
            };
            if size != expected as u64 {
                return Err("local script changed during Play preparation".into());
            }
            remaining = remaining.checked_sub(size).ok_or("local_scripts exceeds 128 MiB")?;
            let previous = self.edits.get_mut(&name).filter(|edit| {
                matches!(edit.script.properties.get(&source), Some(kiu_core::Variant::String(text)) if text.as_bytes() == bytes.as_slice())
            });
            let retained = previous.is_some();
            let same = !retained && match base.get_raw(id, "Source") {
                Some(kiu_core::Variant::String(text)) => text.as_bytes() == bytes.as_slice(),
                None => bytes.is_empty(),
                _ => false,
            };
            // The place digest covers saved sources. Reuse an edit digest only after comparing every byte.
            let mut digest = None;
            if let Some(hash) = &mut key {
                hash.update(&(name.len() as u64).to_le_bytes()).update(name.as_bytes()).update(&[u8::from(same)]);
                if !same {
                    let slot = previous.map_or(&mut digest, |edit| &mut edit.digest);
                    hash.update(slot.get_or_insert_with(|| blake3::hash(&bytes)).as_bytes());
                }
            }
            if same {
                self.edits.remove(&name);
                report.same += 1;
            } else {
                if !retained {
                    let Ok(text) = overlay::take_text(&mut bytes) else { return Ok(None) };
                    let mut script = base.get(id).ok_or("missing saved script")?.clone();
                    script.properties.insert(source, kiu_core::Variant::String(text));
                    self.edits.insert(name.clone(), Edit { id, script, digest });
                }
                report.changed.push(name);
            }
        }
        Ok(Some(report.report_with_missing(only_in_place)))
    }
}

pub(super) struct Place {
    path: PathBuf,
    size: u64,
    digest: blake3::Hash,
    base: Doc,
    scripts: Option<Scripts>,
}

impl Place {
    pub(super) fn saved(&self) -> &Doc {
        &self.base
    }

    pub(super) fn apply_scripts(&self, copy: &mut Doc) -> Result<(), String> {
        if let Some(scripts) = &self.scripts {
            for edit in scripts.edits.values() {
                let instance = copy.dom.get_by_ref_mut_keeping_id(edit.id).ok_or("missing script in Play copy")?;
                let saved = self.base.get(edit.id).ok_or("missing saved script")?;
                if instance.properties.shares_storage_with(&saved.properties) {
                    instance.properties = edit.script.properties.clone();
                } else {
                    // clone_dom can detach the map to repair a duplicate UniqueId from XML.
                    let source = kiu_core::ustr("Source");
                    let text = edit.script.properties.get(&source).ok_or("missing edited source")?;
                    instance.properties.insert(source, text.clone());
                }
            }
        }
        Ok(())
    }
}

struct Recent {
    key: blake3::Hash,
    at: Instant,
    report: Value,
}

#[derive(Debug, Eq, PartialEq)]
struct Owner {
    workspace: PathBuf,
    file: PathBuf,
    place: Option<u64>,
    principal: u64,
}

impl Owner {
    fn matches(&self, account: Option<u64>) -> bool {
        self.principal != 0 && account == Some(self.principal)
    }
}

#[derive(Default)]
pub(super) struct Resources {
    /// Why this process cannot serve another Play.
    spent: Option<&'static str>,
    owner: Option<Owner>,
    pool: Option<(AssetScope, Arc<AssetStores>)>,
    start: Option<Box<dyn FnOnce() -> Result<(), String>>>,
}

pub(super) struct Active {
    run: Arc<AssetRun>,
    account: u64,
    fonts: Option<FontSourceGuard>,
}

impl Active {
    #[cfg(test)]
    pub(super) fn stores(&self) -> &Arc<AssetStores> {
        self.run.stores()
    }

    pub(super) fn session(&self) -> play::avatar::Session<'_> {
        play::avatar::Session { account: self.account, run: &self.run }
    }
}

impl Drop for Active {
    fn drop(&mut self) {
        drop(self.fonts.take());
        self.run.close();
    }
}

struct Fonts(Weak<AssetRun>);

impl FontSource for Fonts {
    fn fetch(&self, id: u64) -> Result<FontBytes, FontError> {
        let closed = || FontError::Refused("Play ended".into());
        let run = self.0.upgrade().ok_or_else(closed)?;
        let key = AssetKey { kind: AssetKind::Font, id };
        let events = run.subscribe();
        let deadline = Instant::now() + Duration::from_secs(20);
        let mut state = run.request(key, Priority::Visible);
        loop {
            match state {
                AssetStatus::Ready => return run.bytes(key).map(FontBytes::Memory).ok_or_else(closed),
                AssetStatus::Failed { status } => return Err(FontError::Refused(format!("HTTP {status}"))),
                AssetStatus::Pending | AssetStatus::Temporary { .. } => {}
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(FontError::Later("timeout".into(), Duration::from_secs(1)));
            }
            match events.recv_timeout(remaining) {
                Ok(event) if event.key == key && event.generation == run.generation() => state = event.status,
                Ok(_) | Err(RecvTimeoutError::Timeout) => continue,
                Err(RecvTimeoutError::Disconnected) => return Err(closed()),
            }
        }
    }
}

impl Resources {
    /// A failed test alone ends no process: the next Play starts from a clean copy of the place, with an engine, saves
    /// and an asset run of its own.
    fn frame(&mut self, seq: usize, response: Result<Value, String>, cleanup_failed: bool) -> Value {
        let result = response.unwrap_or_else(|error| json!({"error":error}));
        let spent = self.spent.take();
        let why = if result["error"].is_string() {
            Some("run error")
        } else if cleanup_failed {
            Some("temporary files left")
        } else if self.owner.is_some() && result["asset_auth"] != "studio" {
            Some("account not confirmed")
        } else {
            spent.or((seq == MAX_JOBS).then_some("run limit"))
        };
        let mut frame = json!({"seq":seq, "retire":why.is_some()});
        frame[if why.is_some() { "why" } else { "settling" }] = why.map_or(json!(true), |why| json!(why));
        frame["result"] = result;
        frame
    }

    fn rest(&self) {
        play::settle();
        let pool = self.pool.as_ref().map(|(_, pool)| pool.clone());
        give_back(resident, || { pool.map(|pool| pool.trim()); }, Duration::from_millis(200));
    }

    fn studio_frame(&mut self, seq: usize, response: Result<Value, String>, cleanup_failed: bool) -> Value {
        // Only an unused start callback proves that the host could not have started the game.
        let preparing = self.start.take().is_some();
        if preparing && response.is_err() {
            return json!({"seq":seq, "retire":true, "retry_fresh":true});
        }
        self.frame(seq, response, cleanup_failed)
    }

    pub(super) fn authorize_start(&mut self) -> Result<(), String> {
        if let Some(owner) = &self.owner {
            if !owner.matches(kiu_mesh::studio_user_id()) {
                return Err("asset_auth: Studio account changed or signed out".into());
            }
            let start = self.start.take().ok_or("missing Play authorization")?;
            start()?;
        }
        Ok(())
    }

    pub(super) fn begin(
        &mut self, file: &Path, place: Option<u64>, account: u64, source: Option<Arc<dyn AssetSource>>,
    ) -> Result<Active, String> {
        let refused = "asset_auth: Studio account changed or signed out";
        if source.is_some() != (account != 0) {
            return Err(refused.into());
        }
        let file = file.canonicalize().map_err(|_| "cannot read saved place")?;
        let workspace = match &self.owner {
            Some(owner) if owner.matches(Some(account)) && owner.file == file && owner.place == place => &owner.workspace,
            Some(_) => return Err(refused.into()),
            None => &file,
        };
        let scope = AssetScope {
            account_id: account,
            workspace: *blake3::hash(workspace.as_os_str().as_encoded_bytes()).as_bytes(),
            place_id: place.unwrap_or(0),
            universe_id: 0,
        };
        if self.pool.as_ref().is_some_and(|(old, _)| *old != scope) {
            if self.owner.is_some() {
                return Err(refused.into());
            }
            self.pool = None;
        }
        let (_, pool) = self.pool.get_or_insert_with(|| {
            let budget = AssetBudget { ram_bytes: 256 << 20, disk_bytes: if account == 0 { 256 << 20 } else { 0 } };
            (scope, AssetStores::new(scope, kiu_mesh::fetch::cache_root(), budget))
        });
        let run = Arc::new(pool.begin(scope, source).map_err(|_| "cannot start asset preparation")?);
        let fonts = kiu_gui2d::measure::use_font_source(run.generation(), Arc::new(Fonts(Arc::downgrade(&run))));
        Ok(Active { run, account, fonts: Some(fonts) })
    }
}

fn studio_envelope(mut envelope: Value) -> Result<(PathBuf, Value), String> {
    let bad = "invalid Studio worker request";
    if envelope.as_object().is_none_or(|fields| fields.len() != 2) {
        return Err(bad.into());
    }
    let root = PathBuf::from(envelope["workspace"].as_str().ok_or(bad)?);
    let mut request = envelope["play"].take();
    let fields = request.as_object_mut().ok_or(bad)?;
    if fields.remove("force").is_some_and(|v| !v.is_boolean())
        || ["profile", "profile_dir", "seed", "perf", "asset_account", "seed_from_real"].iter().any(|field| fields.contains_key(*field))
        || play::replication::wanted(&request)
        || request.get("allow_http").is_some_and(|v| v != false)
        || request["mode"] == "check"
        || request.get("reset_profile").is_some_and(|v| v != false)
        || !asset_auth::requested(&request)?
        || !root.is_absolute() || !root.is_dir()
    {
        return Err(bad.into());
    }
    Ok((root.canonicalize().map_err(|_| bad)?, request))
}

#[derive(Default)]
struct Worker {
    place: Option<Place>,
    recent: Option<Recent>,
    resources: Resources,
}

fn reusable(request: &Value) -> bool {
    request["mode"] == "check" && request["report"] != "full"
        && ["probe", "watch", "until", "device"].iter().all(|&key| request[key].is_null())
        && request["steps"].as_array().is_none_or(|steps| steps.iter().all(|step|
            step.get("wait").is_some_and(Value::is_number) && step.as_object().is_some_and(|fields|
                fields.keys().all(|key| matches!(key.as_str(), "wait" | "times" | "every" | "timeout")))
        ))
}

fn clean(result: &Value) -> bool {
    passed(result)
        && ["error", "errors", "warnings", "warnings_more", "log_incomplete", "partial", "kicked", "failed_step",
            "asset_failures", "render_incomplete", "steps_skipped", "http_off", "output_dropped"]
            .iter().all(|&key| result.get(key).is_none())
        && result["assets_failed"].as_u64().unwrap_or(0) == 0
        && result["output"].as_array().is_none_or(Vec::is_empty)
        && result["problems"]["warnings"].as_u64().unwrap_or(0) == 0
        && result["problems"]["errors"].as_u64().unwrap_or(0) == 0
        && result["runs"].as_array().is_none_or(|list| list.iter().all(clean))
}

fn passed(result: &Value) -> bool {
    result["ok"] == true && !result["error"].is_string()
        && result["problems"]["errors"].as_u64().unwrap_or(0) == 0
        && result["error_count"].as_u64().unwrap_or(0) == 0
        && result["errors"].as_array().is_none_or(Vec::is_empty)
        && result.get("log_incomplete").is_none()
        && result.get("probe").is_none_or(api_diagnostics::probe_complete)
        && result["runs"].as_array().is_none_or(|runs| runs.iter().all(passed))
}

/// What of a finished run leaves its process in doubt. The mark of the run is for this process and leaves its report.
fn take_fault(result: &mut Value) -> Option<&'static str> {
    let told = result.as_object_mut().and_then(|report| report.remove(play::FAULT));
    let own = [play::ENGINE_FAULT, play::GRAPHICS_FAULT].into_iter()
        .find(|fault| told.as_ref().is_some_and(|told| told == fault))
        .or_else(|| result.get("log_incomplete").is_some().then_some("incomplete log"));
    let runs = result.get_mut("runs").and_then(Value::as_array_mut);
    // Every run gives up its mark.
    let runs: Vec<_> = runs.into_iter().flatten().filter_map(take_fault).collect();
    own.or(runs.first().copied())
}

impl Worker {
    fn bind(&mut self, workspace: PathBuf, file: PathBuf, place: Option<u64>, account: Option<u64>) -> bool {
        let Some(principal) = account.filter(|&id| id != 0) else { return false };
        let owner = Owner { workspace, file, place, principal };
        match &self.resources.owner {
            Some(current) => current == &owner,
            None => {
                self.resources.owner = Some(owner);
                true
            }
        }
    }

    fn load(&mut self, path: &Path) -> Result<bool, String> {
        let error = "cannot read a stable place for --serve";
        let mut input = fs::File::open(path).map_err(|_| error)?;
        let info = input.metadata().map_err(|_| error)?;
        if !info.is_file() || info.len() > MAX_PLACE {
            return Err(error.into());
        }
        let size = info.len();
        if let Some(place) = &self.place && place.path == path && place.size == size {
            // Validate the content without allocating a second place-sized buffer.
            let mut reader = (&mut input).take(size + 1);
            let mut hash = blake3::Hasher::new();
            hash.update_reader(&mut reader).map_err(|_| error)?;
            if reader.limit() != 1 {
                return Err(error.into());
            }
            if hash.finalize() == place.digest {
                return Ok(true);
            }
            input.rewind().map_err(|_| error)?;
        }
        self.place = None;
        self.recent = None;
        let mut bytes = Vec::with_capacity(size as usize + 1);
        input.take(size + 1).read_to_end(&mut bytes).map_err(|_| error)?;
        if bytes.len() as u64 != size {
            return Err(error.into());
        }
        let digest = blake3::hash(&bytes);
        let mut dom = io::read_dom(&bytes).map_err(|_| error)?;
        drop(bytes);
        io::ensure_services(&mut dom);
        let base = Doc::new(dom);
        self.place = Some(Place { path: path.to_owned(), size, digest, base, scripts: None });
        Ok(false)
    }

    fn job(&mut self, mut request: Value, temp: &Path) -> Result<Value, String> {
        let file = Path::new(request["file"].as_str().ok_or("file is required")?);
        if request["capture_dir"].is_string() {
            kiu_render::prewarm_headless();
        }
        let hit = self.load(file)?;
        let place = self.place.as_mut().unwrap();
        let mut key = reusable(&request).then(|| {
            let mut hash = blake3::Hasher::new();
            hash.update(env!("CARGO_PKG_VERSION").as_bytes()).update(place.digest.as_bytes());
            hash
        });
        let forced = request["force"] == true;
        request.as_object_mut().unwrap().remove("force");
        let mut overlay = None;
        if let Some(path) = request["local_scripts"].as_str() {
            let root = Path::new(path);
            let selected = manifest(root)?;
            let scripts = place.scripts.get_or_insert_with(|| Scripts::new(&place.base));
            if let Some(report) = scripts.update(&place.base, root, selected, key.as_mut())? {
                overlay = Some(report);
                request.as_object_mut().unwrap().remove("local_scripts");
            } else {
                key = None;
            }
        }
        if overlay.is_none() && let Some(scripts) = &mut place.scripts {
            scripts.edits.clear();
        }
        let key = if let Some(mut hash) = key {
            hash.update(b"request").update(&serde_json::to_vec(&request).map_err(|_| "invalid request")?);
            Some(hash.finalize())
        } else {
            None
        };
        if let Some(key) = key && !forced && let Some(recent) = &self.recent
            && recent.key == key && recent.at.elapsed() < Duration::from_secs(30)
        {
            let mut result = recent.report.clone();
            result["reused"] = json!(true);
            result["place_cache_hit"] = json!(true);
            return Ok(display(&request, result));
        }
        self.recent = None;
        let mut result = run(&request, temp, Some(place), &mut self.resources)?;
        if let Some(report) = overlay {
            result["local_scripts"] = report;
        }
        result["place_cache_hit"] = json!(hit);
        if let Some(key) = key && clean(&result) && serde_json::to_vec(&result).is_ok_and(|bytes| bytes.len() <= 64 << 10) {
            self.recent = Some(Recent { key, at: Instant::now(), report: result.clone() });
        }
        Ok(display(&request, result))
    }
}

fn read_line(input: &mut impl BufRead) -> Result<Option<Vec<u8>>, String> {
    let mut line = Vec::new();
    let n = input.take(MAX_INPUT + 1).read_until(b'\n', &mut line).map_err(|_| "invalid input")?;
    if n == 0 {
        Ok(None)
    } else if n as u64 > MAX_INPUT || line.last() != Some(&b'\n') {
        Err("invalid or oversized Play line".into())
    } else {
        Ok(Some(line))
    }
}

fn await_start(seq: usize, input: &mpsc::Receiver<Vec<u8>>, mut output: impl Write) -> Result<(), String> {
    let frame = json!({"seq":seq, "prepared":true});
    writeln!(output, "{frame}").and_then(|_| output.flush()).map_err(|_| "response failed")?;
    let line = input.recv_timeout(Duration::from_secs(10)).map_err(|_| "missing Play authorization")?;
    if serde_json::from_slice::<Value>(&line).ok() != Some(json!({"start":seq})) {
        return Err("invalid Play authorization".into());
    }
    Ok(())
}

fn input_lines() -> Result<mpsc::Receiver<Vec<u8>>, String> {
    let (tx, rx) = mpsc::sync_channel(0);
    std::thread::Builder::new().name("play-input".into()).spawn(move || {
        let mut input = std::io::stdin().lock();
        while let Ok(Some(line)) = read_line(&mut input) {
            if tx.send(line).is_err() {
                break;
            }
        }
    }).map_err(|_| "cannot start Play worker")?;
    Ok(rx)
}

/// The next job, or None when the host is gone or `leave` says so. A worker that rests gives memory back.
fn next_job(input: &mpsc::Receiver<Vec<u8>>, resources: &Resources, leave: impl Fn(Duration) -> bool) -> Option<Vec<u8>> {
    let idle = Instant::now();
    let mut resting = false;
    loop {
        match input.recv_timeout(Duration::from_secs(5)) {
            Ok(line) => return Some(line),
            Err(RecvTimeoutError::Disconnected) => return None,
            Err(RecvTimeoutError::Timeout) => {
                if leave(idle.elapsed()) {
                    return None;
                }
                if !resting && idle.elapsed() >= REST {
                    resting = true;
                    if let Some((_, pool)) = &resources.pool {
                        pool.trim();
                    }
                    settle_heap();
                }
            }
        }
    }
}

pub(super) fn serve_studio() -> Result<Value, String> {
    let rx = std::rc::Rc::new(input_lines()?);
    let mut output = std::io::stdout();
    let mut worker = Worker::default();
    writeln!(output, "{{\"serve\":2,\"asset_auth\":\"studio\"}}")
        .and_then(|_| output.flush()).map_err(|_| "handshake failed")?;
    for seq in 1..=MAX_JOBS {
        let leave = |idle| idle >= Duration::from_secs(60)
            || worker.resources.owner.as_ref().is_some_and(|owner| !owner.matches(kiu_mesh::studio_user_id()));
        let Some(line) = next_job(&rx, &worker.resources, leave) else { break };
        let mut cleanup_failed = false;
        let response = (|| -> Result<Value, String> {
            let envelope = serde_json::from_slice(&line).map_err(|_| "invalid Play request")?;
            let (workspace, request) = studio_envelope(envelope)?;
            let file = Path::new(request["file"].as_str().ok_or("file is required")?);
            asset_auth::local_file(file)?;
            if !file.is_absolute() {
                return Err("invalid place path".into());
            }
            let input = rx.clone();
            worker.resources.start = Some(Box::new(move || await_start(seq, &input, std::io::stdout())));
            let file = file.canonicalize().map_err(|_| "cannot read saved place")?;
            if !worker.bind(workspace, file, request["asset_place_id"].as_u64(), kiu_mesh::studio_user_id()) {
                return Err("cannot reuse this Play worker".into());
            }
            let temp = super::scratch()?;
            let result = worker.job(request, &temp);
            cleanup_failed = fs::remove_dir_all(temp).is_err();
            result
        })();
        let frame = worker.resources.studio_frame(seq, response, cleanup_failed);
        writeln!(output, "{frame}").and_then(|_| output.flush()).map_err(|_| "response failed")?;
        if frame["retire"] == true {
            break;
        }
        worker.resources.rest();
    }
    Ok(Value::Null)
}

pub(super) fn serve() -> Result<Value, String> {
    let input = input_lines()?;
    let mut output = std::io::stdout();
    let mut worker = Worker::default();
    let mut offline = None;
    writeln!(output, "{{\"serve\":1}}").and_then(|_| output.flush()).map_err(|_| "handshake failed")?;
    for seq in 1..=MAX_JOBS {
        // The host ends an idle guest.
        let Some(line) = next_job(&input, &worker.resources, |_| false) else { break };
        let mut cleanup_failed = false;
        let response = (|| -> Result<Value, String> {
            let request: Value = serde_json::from_slice(&line).map_err(|_| "invalid Play request")?;
            validate(&request, true)?;
            let check = request["mode"] == "check";
            match offline {
                None => {
                    // Environment changes are safe only before the first engine thread.
                    if check {
                        unsafe { play::replication::go_offline() };
                    } else {
                        unsafe { guest_support()? };
                    }
                    offline = Some(check);
                }
                Some(policy) if policy != check => return Err("cannot change Play network policy".into()),
                _ => {}
            }
            let temp = super::scratch()?;
            let result = worker.job(request, &temp);
            cleanup_failed = fs::remove_dir_all(temp).is_err();
            result
        })();
        let frame = worker.resources.frame(seq, response, cleanup_failed);
        writeln!(output, "{frame}").and_then(|_| output.flush()).map_err(|_| "response failed")?;
        if frame["retire"] == true {
            break;
        }
        worker.resources.rest();
    }
    Ok(Value::Null)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resident_reuses_only_pristine_matching_content() {
        let dir = super::super::scratch().unwrap();
        let file = dir.join("input.rbxl");
        io::save_place(&io::new_place(true), &file).unwrap();
        let mut worker = Worker::default();
        assert!(!worker.load(&file).unwrap());
        let base = &worker.place.as_ref().unwrap().base;
        let mut first = engine::scratch_copy(base);
        let workspace = first.service("Workspace").unwrap();
        first.set_name(workspace, "mutated");
        assert_eq!(first.dom.get_by_ref(workspace).unwrap().name, "mutated");
        assert!(worker.load(&file).unwrap());
        let second = engine::scratch_copy(&worker.place.as_ref().unwrap().base);
        let workspace = second.service("Workspace").unwrap();
        assert_ne!(second.dom.get_by_ref(workspace).unwrap().name, "mutated");
        worker.recent = Some(Recent { key: blake3::hash(b""), at: Instant::now(), report: json!({}) });
        io::save_place(&io::new_place(false), &file).unwrap();
        assert!(!worker.load(&file).unwrap());
        assert!(worker.recent.is_none());
        let mut changed = fs::read(&file).unwrap();
        changed[0] = 0;
        fs::write(&file, changed).unwrap();
        assert!(worker.load(&file).is_err());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn resident_overlays_share_only_clean_script_properties_and_forget_removed_files() {
        use kiu_core::Variant;
        let dir = super::super::scratch().unwrap();
        let mut base = Doc::new(io::new_place(false));
        let workspace = base.service("Workspace").unwrap();
        let id = base.create("ModuleScript", workspace);
        base.set_name(id, "Data");
        let saved = Variant::String("saved".into());
        base.set_prop(id, "Source", Some(saved.clone()));
        let scripts = Some(Scripts::new(&base));
        let mut place = Place { path: dir.join("unused.rbxl"), size: 0, digest: blake3::hash(b""), base, scripts };
        let file = "Workspace/Data.luau";
        fs::create_dir(dir.join("Workspace")).unwrap();
        let refresh = |place: &mut Place| {
            let names = manifest(&dir).unwrap();
            let mut key = blake3::Hasher::new();
            let report = place.scripts.as_mut().unwrap().update(&place.base, &dir, names, Some(&mut key)).unwrap()?;
            Some((report, key.finalize()))
        };
        let play_copy = |place: &Place| {
            let mut copy = engine::scratch_copy(place.saved());
            assert_eq!(copy.get_raw(id, "Source"), Some(&saved));
            place.apply_scripts(&mut copy).unwrap();
            copy
        };
        fs::write(dir.join(file), "edited").unwrap();
        let (report, digest) = refresh(&mut place).unwrap();
        assert_eq!(report["changed"], json!([file]));
        let mut first = play_copy(&place);
        assert_eq!(first.get_raw(id, "Source"), Some(&Variant::String("edited".into())));
        assert_eq!(refresh(&mut place).unwrap().1, digest);
        let second = play_copy(&place);
        assert!(first.get(id).unwrap().properties.shares_storage_with(&second.get(id).unwrap().properties));
        first.set_prop(id, "Source", None);
        assert_eq!(second.get_raw(id, "Source"), Some(&Variant::String("edited".into())));
        assert_eq!(place.base.get_raw(id, "Source"), Some(&saved));

        fs::write(dir.join(file), "second").unwrap();
        assert_ne!(refresh(&mut place).unwrap().1, digest);
        assert_eq!(play_copy(&place).get_raw(id, "Source"), Some(&Variant::String("second".into())));
        fs::remove_file(dir.join(file)).unwrap();
        assert_eq!(refresh(&mut place).unwrap().0["only_in_place"], json!([file]));
        assert_eq!(play_copy(&place).get_raw(id, "Source"), Some(&saved));
        fs::write(dir.join(file), "edited").unwrap();
        assert_eq!(refresh(&mut place).unwrap().1, digest);
        fs::write(dir.join(file), "saved").unwrap();
        assert_eq!(refresh(&mut place).unwrap().0["same"], 1);
        assert_eq!(play_copy(&place).get_raw(id, "Source"), Some(&saved));
        fs::write(dir.join("Workspace/New.luau"), "new").unwrap();
        assert!(refresh(&mut place).is_none());
        fs::remove_file(dir.join(file)).unwrap();
        assert!(refresh(&mut place).is_none());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn resident_overlay_preserves_unique_ids_repaired_by_the_play_copy() {
        use kiu_core::Variant;
        let mut base = Doc::new(io::new_place(false));
        let workspace = base.service("Workspace").unwrap();
        let id = base.create("ModuleScript", workspace);
        let duplicate = rbx_types::UniqueId::nil();
        base.set_prop(workspace, "UniqueId", Some(Variant::UniqueId(duplicate)));
        base.set_prop(id, "UniqueId", Some(Variant::UniqueId(duplicate)));
        let mut script = base.get(id).unwrap().clone();
        let edited = Variant::String("edited".into());
        script.properties.insert(kiu_core::ustr("Source"), edited.clone());
        let mut scripts = Scripts::new(&base);
        scripts.edits.insert("Workspace/ModuleScript.luau".into(), Edit { id, script, digest: None });
        let place = Place { path: PathBuf::new(), size: 0, digest: blake3::hash(b""), base, scripts: Some(scripts) };
        let mut copy = engine::scratch_copy(place.saved());
        let repaired = copy.dom.get_unique_id(id).unwrap();
        assert_ne!(repaired, duplicate);
        place.apply_scripts(&mut copy).unwrap();
        assert_eq!(copy.dom.get_unique_id(id), Some(repaired));
        assert_eq!(copy.get_raw(id, "Source"), Some(&edited));
        assert_eq!(place.saved().dom.get_unique_id(id), Some(duplicate));
    }

    #[test]
    fn sparse_overlays_match_full_reports_and_key_even_unchanged_selections() {
        let dir = super::super::scratch().unwrap();
        let mut base = Doc::new(io::new_place(false));
        let workspace = base.service("Workspace").unwrap();
        fs::create_dir(dir.join("Workspace")).unwrap();
        for index in 0..32 {
            let id = base.create("ModuleScript", workspace);
            base.set_name(id, &format!("Item{index:02}"));
            base.set_prop(id, "Source", Some(kiu_core::Variant::String("saved".into())));
        }
        let mut scripts = Scripts::new(&base);
        let update = |scripts: &mut Scripts| {
            let mut key = blake3::Hasher::new();
            let names = manifest(&dir).unwrap();
            let actual = scripts.update(&base, &dir, names, Some(&mut key)).unwrap().unwrap();
            let expected = overlay::apply(&mut engine::scratch_copy(&base), &dir).unwrap().report();
            assert_eq!(actual.to_string(), expected.to_string());
            key.finalize()
        };
        let first = dir.join("Workspace/Item01.luau");
        let last = dir.join("Workspace/Item31.luau");
        fs::write(&first, "saved").unwrap();
        let initial = update(&mut scripts);
        fs::rename(&first, &last).unwrap();
        let renamed = update(&mut scripts);
        assert_ne!(renamed, initial);
        fs::write(&first, "edit1").unwrap();
        let preview = scripts.update(&base, &dir, manifest(&dir).unwrap(), None).unwrap().unwrap();
        assert_eq!(preview["same"], 1);
        assert!(scripts.edits.values().next().unwrap().digest.is_none());
        let edited = update(&mut scripts);
        assert_eq!(scripts.edits.len(), 1);
        assert!(scripts.edits.values().next().unwrap().digest.is_some());
        assert_eq!(update(&mut scripts), edited);
        fs::write(&first, "edit2").unwrap();
        let replaced = update(&mut scripts);
        assert_ne!(replaced, edited);
        fs::write(dir.join(".sw-create-folders"), b"1\n").unwrap();
        assert_ne!(update(&mut scripts), replaced);
        fs::remove_file(&first).unwrap();
        update(&mut scripts);
        assert!(scripts.edits.is_empty());
        let stale = manifest(&dir).unwrap();
        fs::write(&last, [0xff]).unwrap();
        assert!(scripts.update(&base, &dir, stale, None).is_err());
        assert!(scripts.update(&base, &dir, manifest(&dir).unwrap(), None).unwrap().is_none());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn an_unchanged_place_exports_the_same_bytes_and_a_changed_one_does_not() {
        let dir = super::super::scratch().unwrap();
        let mut doc = Doc::new(io::new_place(true));
        let workspace = doc.service("Workspace").unwrap();
        for n in 0..40 {
            let part = doc.create(["Part", "Folder", "Script", "TextLabel"][n % 4], workspace);
            doc.set_name(part, &format!("Item{n}"));
        }
        let export = |doc: &Doc, name: &str| {
            let file = dir.join(name);
            io::save_place(&engine::scratch_copy(doc).dom, &file).unwrap();
            fs::read(file).unwrap()
        };
        let first = export(&doc, "a.rbxl");
        assert!(first == export(&doc, "b.rbxl"));
        doc.set_name(workspace, "Other");
        assert!(first != export(&doc, "c.rbxl"));
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_resident_keeps_the_pool_but_rechecks_access_and_replaces_the_game() {
        use kiu_engine::assets::{AssetBytes, AssetFailure, AssetRequest};
        struct Source(bool);
        impl AssetSource for Source {
            fn fetch(&self, _: AssetRequest, _: Instant) -> AssetBytes {
                if self.0 {
                    Ok(Arc::from(&b"sample"[..]))
                } else {
                    Err(AssetFailure::Permanent { status: 403 })
                }
            }
        }
        let dir = super::super::scratch().unwrap();
        let file = dir.join("input.rbxl");
        io::save_place(&io::new_place(true), &file).unwrap();
        let mut worker = Worker::default();
        assert!(worker.bind(dir.canonicalize().unwrap(), file.canonicalize().unwrap(), Some(1), Some(7)));
        worker.load(&file).unwrap();
        let doc = || engine::scratch_copy(&worker.place.as_ref().unwrap().base);
        let res = &mut worker.resources;
        let permit = || Some(Arc::new(Source(true)) as Arc<dyn AssetSource>);
        let mut first = res.begin(&file, Some(1), 7, permit()).unwrap();
        assert_eq!(first.session().account, 7);
        assert!(first.fonts.is_some());
        assert!(res.begin(&file, Some(1), 7, permit()).is_err());
        let pool = res.pool.as_ref().unwrap().1.clone();
        assert_eq!(pool.budget().disk_bytes, 0);
        let previous = first.run.generation();
        let old_fonts = Fonts(Arc::downgrade(&first.run));
        assert!(matches!(old_fonts.fetch(77), Ok(FontBytes::Memory(b)) if &*b == b"sample"));
        let first_game = play::shared(doc(), Some(&first.run), false);
        assert!(Arc::ptr_eq(&first_game.mesh_store(), &first.stores().meshes));
        first_game.stats.lock().time = 14.;
        first_game.settings.lock().player_name = "old player".into();

        // The cached bytes cease to be accessible as soon as the run closes.
        struct OnDetach(Arc<AssetRun>, mpsc::Sender<bool>);
        impl FontSource for OnDetach {
            fn fetch(&self, _: u64) -> Result<FontBytes, FontError> {
                Err(FontError::Refused("unused".into()))
            }
        }
        impl Drop for OnDetach {
            fn drop(&mut self) {
                let font = AssetKey { kind: AssetKind::Font, id: 77 };
                let _ = self.1.send(self.0.bytes(font).is_some());
            }
        }
        let (tx, rx) = mpsc::channel();
        first.fonts = Some(kiu_gui2d::measure::use_font_source(previous, Arc::new(OnDetach(first.run.clone(), tx))));
        drop(first);
        assert_eq!(rx.try_recv(), Ok(true));
        assert!(old_fonts.fetch(77).is_err());
        assert!(res.begin(&file, Some(1), 0, None).is_err());
        assert!(res.begin(&file, Some(1), 7, None).is_err());
        assert!(res.begin(&file, Some(1), 8, permit()).is_err());
        assert_eq!(res.owner.as_ref().unwrap().principal, 7);
        assert!(res.begin(&file, Some(2), 7, permit()).is_err());
        let second = res.begin(&file, Some(1), 7, Some(Arc::new(Source(false)))).unwrap();
        assert!(second.fonts.is_some());
        assert!(old_fonts.fetch(77).is_err());
        assert!(Arc::ptr_eq(&pool, &res.pool.as_ref().unwrap().1));
        assert_ne!(previous, second.run.generation());
        assert!(matches!(Fonts(Arc::downgrade(&second.run)).fetch(77), Err(FontError::Refused(_))));
        let game = play::shared(doc(), Some(&second.run), true);
        assert!(game.avatar.lock().is_none());
        assert!(Arc::ptr_eq(&game.texture_store(), &second.stores().textures));
        assert!(Arc::ptr_eq(&game.anims, &second.stores().anims));
        assert!(!Arc::ptr_eq(&first_game.audio_engine(), &game.audio_engine()));
        assert_eq!(game.stats.lock().time, 0.);
        assert_ne!(game.settings.lock().player_name, "old player");
        drop(second);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn no_account_or_mutable_store_can_enter_a_guest_worker() {
        for field in ["asset_auth", "asset_account", "profile_dir", "seed", "perf", "replication_v1"] {
            let mut request = json!({"file":"input.rbxl"});
            request[field] = Value::Null;
            assert!(validate(&request, true).is_err(), "{field}");
        }
        assert!(validate(&json!({"allow_http":true}), true).is_err());
        assert!(validate(&json!({"mode":"check","players":[null,1]}), false).is_err());
        assert!(validate(&json!({"mode":"check","steps":[{"capture":true}]}), false).is_err());
        assert!(validate(&json!({"mode":"check","user":-2,"force":true}), true).is_ok());
        assert!(validate(&json!({"mode":"check","force":1}), true).is_err());
        assert!(validate(&json!({"asset_auth":"studio"}), true).is_err());
    }

    #[test]
    fn only_preparation_errors_get_an_isolated_retry() {
        let mut res = Resources::default();
        let invalid = res.studio_frame(1, Err("invalid request".into()), false);
        assert_eq!(invalid["result"]["error"], "invalid request");
        assert!(invalid.get("retry_fresh").is_none());

        res.start = Some(Box::new(|| panic!("scripts cannot start during preparation")));
        let retry = res.studio_frame(2, Err("cannot prepare scratch".into()), false);
        assert_eq!(retry, json!({"seq":2, "retire":true, "retry_fresh":true}));
        assert!(res.start.is_none());

        res.start = Some(Box::new(|| Ok(())));
        let start = res.start.take().unwrap();
        start().unwrap();
        let failed = res.studio_frame(3, Err("game stopped".into()), false);
        assert_eq!(failed, json!({"seq":3, "retire":true, "why":"run error", "result":{"error":"game stopped"}}));
    }

    #[test]
    fn only_a_process_in_doubt_retires_and_the_host_hears_why() {
        let frame = |seq, mut result: Value, left| {
            let mut res = Resources { spent: take_fault(&mut result), ..Default::default() };
            res.frame(seq, Ok(result), left)
        };
        for failed in [
            json!({"ok":false,"steps_ok":true,"render_incomplete":true,"assets_failed":3}),
            json!({"ok":false,"failed_step":2,"steps":[{"i":2,"ok":false}]}),
            json!({"ok":false,"error_count":4,"errors":[{"message":"boom"}],"problems":{"errors":4}}),
            json!({"ok":false,"probe":{"finished":false},"stopped":"time cap (5 s)"}),
            json!({"ok":false,"kicked":[{"message":"bye"}],"runs":[{"ok":false,"failed_step":1},{"ok":true}]}),
        ] {
            assert_eq!(frame(1, failed.clone(), false), json!({"seq":1, "retire":false, "settling":true, "result":failed}));
        }
        for (result, seq, left, why) in [
            (json!({"ok":true}), MAX_JOBS, false, "run limit"),
            (json!({"ok":true}), 1, true, "temporary files left"),
            (json!({"ok":false,"log_incomplete":{}}), 1, false, "incomplete log"),
            (json!({"ok":true,"runs":[{"ok":true},{"ok":false,"log_incomplete":{}}]}), 1, false, "incomplete log"),
            (json!({"ok":false,"error":"no place file"}), 1, false, "run error"),
        ] {
            assert_eq!(frame(seq, result.clone(), left), json!({"seq":seq, "retire":true, "why":why, "result":result}));
        }
        for fault in [play::ENGINE_FAULT, play::GRAPHICS_FAULT] {
            let mut one = json!({"ok":false});
            one[play::FAULT] = json!(fault);
            for marked in [one.clone(), json!({"ok":false,"runs":[{"ok":true}, one.clone(), one]})] {
                let told = frame(1, marked, false);
                assert_eq!((&told["retire"], &told["why"]), (&json!(true), &json!(fault)));
                assert!(!told["result"].to_string().contains(play::FAULT), "{told}");
            }
        }
        let mut studio = Resources::default();
        studio.owner = Some(Owner { workspace: "a".into(), file: "b".into(), place: None, principal: 7 });
        assert_eq!(studio.frame(1, Ok(json!({"ok":true,"asset_auth":"studio"})), false)["retire"], false);
        assert_eq!(studio.frame(2, Ok(json!({"ok":true})), false)["why"], "account not confirmed");
    }

    #[test]
    fn only_a_worker_over_the_limit_waits_and_lets_its_assets_go() {
        use std::cell::Cell;
        let (asked, trimmed) = (Cell::new(0), Cell::new(false));
        let run = |sizes: &dyn Fn(usize) -> usize| {
            asked.set(0);
            trimmed.set(false);
            let measure = || {
                asked.set(asked.get() + 1);
                sizes(asked.get())
            };
            give_back(measure, || trimmed.set(true), Duration::from_millis(60));
            (asked.get(), trimmed.get())
        };
        assert_eq!(run(&|_| MAX_RESIDENT), (1, false));
        assert_eq!(run(&|n| if n < 3 { MAX_RESIDENT + 1 } else { 1 }), (3, false));
        assert!(run(&|_| if trimmed.get() { 1 } else { usize::MAX }).1);
        let started = Instant::now();
        assert!(run(&|_| usize::MAX).1);
        assert!(started.elapsed() < Duration::from_secs(5));
        if cfg!(any(windows, target_os = "linux")) {
            assert!((1 << 20..64 << 30).contains(&resident()));
        }
    }

    #[test]
    fn a_failed_play_leaves_nothing_for_the_next_one_in_its_process() {
        let _gate = play::perf_gate();
        play::seal_test_engine();
        let dir = super::super::scratch().unwrap();
        let file = dir.join("input.rbxl");
        let mut dom = io::new_place(true);
        let scripts = dom.root().children().iter().copied()
            .find(|&r| dom.get_by_ref(r).unwrap().class == "ServerScriptService").unwrap();
        dom.insert(scripts, kiu_core::InstanceBuilder::new("Script").with_name("Main").with_property("Source",
            "workspace:SetAttribute('Runs', (workspace:GetAttribute('Runs') or 0) + 1)\nprint('started')"));
        io::save_place(&dom, &file).unwrap();
        let play = |worker: &mut Worker, seq: usize, fields: Value| {
            let temp = super::super::scratch().unwrap();
            let mut request = json!({"file":file, "seconds":5, "on":"server"});
            request.as_object_mut().unwrap().extend(fields.as_object().unwrap().clone());
            let response = worker.job(request, &temp);
            let frame = worker.resources.frame(seq, response, fs::remove_dir_all(temp).is_err());
            assert_eq!(frame["retire"], false, "{frame}");
            frame["result"].clone()
        };
        // Files that this Studio lacks are told by the clock of the computer, sometimes after so short a Play.
        let told = |report: &Value| ["ok", "summary", "steps", "stopped", "probe", "played_seconds", "problems", "output", "engine_gaps"]
            .map(|key| report[key].clone());
        let clean = json!({"steps":[{"wait":0.5}], "report":"full", "probe":"
            local store = game:GetService('DataStoreService'):GetDataStore('Saves')
            local names = {}
            for _, item in workspace:GetChildren() do table.insert(names, item.Name) end
            table.sort(names)
            return {runs = workspace:GetAttribute('Runs'), names = names, left = _G.Left or shared.Left or 'none',
                saved = store:GetAsync('coins') or 'none', gravity = workspace.Gravity,
                time = math.round(workspace.DistributedGameTime), players = #game:GetService('Players'):GetPlayers()}"});
        let expected = play(&mut Worker::default(), 1, clean.clone());
        assert_eq!(expected["ok"], true, "{expected}");
        assert_eq!((&expected["probe"]["value"]["runs"], &expected["probe"]["value"]["saved"]), (&json!(1), &json!("none")));
        let mut worker = Worker::default();
        let mess = "_G.Left = 1; shared.Left = 1; workspace.Gravity = 1; workspace:SetAttribute('Runs', 40)
            Instance.new('Folder', workspace).Name = 'Left'
            game:GetService('DataStoreService'):GetDataStore('Saves'):SetAsync('coins', 9)
            task.spawn(function() while true do task.wait() workspace:SetAttribute('Runs', 50) end end)";
        for (index, failed) in [
            json!({"steps":[{"run":format!("{mess} error('boom')")}]}),
            json!({"steps":[{"run":mess}, {"wait":"false", "timeout":0.2}]}),
            json!({"steps":[{"run":format!("{mess} task.spawn(error, 'late')")}, {"wait":0.2}], "until":"false", "seconds":1}),
            json!({"steps":[{"run":mess}, {"run":"game.Players:GetPlayers()[1]:Kick('bye')"}, {"wait":1}]}),
            json!({"steps":[{"run":mess}], "probe":"while true do task.wait() end"}),
        ].into_iter().enumerate() {
            let report = play(&mut worker, index * 2 + 1, failed);
            assert!(report["ok"] != true || report["probe"]["finished"] == false || report["error_count"].is_u64(), "{report}");
            assert_eq!(told(&play(&mut worker, index * 2 + 2, clean.clone())), told(&expected));
        }
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_studio_worker_needs_the_current_jobs_start_before_running_scripts() {
        for (input, expected) in [(r#"{"start":2}"#, true), (r#"{"start":1}"#, false), ("{}", false)] {
            let (tx, rx) = mpsc::channel();
            tx.send(input.as_bytes().to_vec()).unwrap();
            let mut output = Vec::new();
            assert_eq!(await_start(2, &rx, &mut output).is_ok(), expected);
            assert_eq!(serde_json::from_slice::<Value>(&output).unwrap(), json!({"seq":2, "prepared":true}));
        }
    }

    #[test]
    fn studio_worker_cannot_downgrade_channel_or_open_persistent_state() {
        let mut payload = json!({"workspace":std::env::temp_dir(), "play":{"asset_auth":"studio"}});
        assert!(studio_envelope(payload.clone()).is_ok());
        for key in ["profile", "profile_dir", "seed", "perf", "replication_v1", "replication", "asset_account", "allow_http", "reset_profile"] {
            let mut bad = payload.clone();
            bad["play"][key] = json!(true);
            assert!(studio_envelope(bad).is_err(), "{key}");
        }
        payload["play"]["mode"] = json!("check");
        assert!(studio_envelope(payload.clone()).is_err());
        payload["play"] = json!({"file":"input.rbxl"});
        assert!(studio_envelope(payload).is_err());
    }

    #[test]
    fn changing_account_workspace_place_or_signing_out_refuses_reuse() {
        let mut worker = Worker::default();
        let mut bind = |root: &str, file: &str, id, account| worker.bind(root.into(), file.into(), id, account);
        assert!(!bind("one", "a", Some(1), None));
        assert!(!bind("one", "a", Some(1), Some(0)));
        assert!(bind("one", "a", Some(1), Some(7)));
        assert!(bind("one", "a", Some(1), Some(7)));
        assert!(!bind("one", "a", Some(1), Some(8)));
        assert!(!bind("one", "a", Some(1), None));
        assert!(!bind("two", "a", Some(1), Some(7)));
        assert!(!bind("one", "b", Some(1), Some(7)));
        assert!(!bind("one", "a", Some(2), Some(7)));
        assert!(!bind("one", "a", None, Some(7)));
        let owner = worker.resources.owner.unwrap();
        assert!(owner.matches(Some(7)));
        assert!(!owner.matches(None));
        assert!(!owner.matches(Some(8)));
    }

    #[test]
    fn reuse_is_limited_to_clean_offline_passes() {
        assert!(reusable(&json!({"mode":"check","steps":[{"wait":1}]})));
        for request in [
            json!({"mode":"play"}), json!({"mode":"check","report":"full"}),
            json!({"mode":"check","steps":[{"click":"button"}]}),
            json!({"mode":"check","probe":"true"}), json!({"mode":"check","watch":"false"}),
        ] {
            assert!(!reusable(&request));
        }
        for result in [
            json!({"ok":false}), json!({"ok":true,"log_incomplete":{}}),
            json!({"ok":true,"asset_failures":[]}), json!({"ok":true,"problems":{"errors":1}}),
            json!({"ok":true,"runs":[{"ok":false}]}),
        ] {
            assert!(!clean(&result));
        }
    }

    #[test]
    fn console_and_probe_errors_fail_check_even_after_all_steps() {
        let mut report = json!({"ok":true,"problems":{"errors":1,"groups":[{"level":"error","message":"bad"}]}});
        check_run(&mut report);
        let verdict = display(&json!({"report":"verdict"}), report);
        assert_eq!(verdict["ok"], false);
        assert_eq!(verdict["error_count"], 1);
        assert_eq!(verdict["errors"][0], "bad");
        let mut probe = json!({"ok":true,"probe":{"finished":false}});
        check_run(&mut probe);
        assert_eq!(probe["ok"], false);
    }
}
