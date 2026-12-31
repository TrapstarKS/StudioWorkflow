//! Compare the crop already read back from the GPU against one host-owned run.
use super::{Camera, Shot};
use image::{ColorType, ImageDecoder, Limits, codecs::png::PngDecoder};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs::File,
    io::{self, BufReader, Read, Seek, SeekFrom},
    path::Path,
    time::{Duration, Instant},
};

const MAX_PIXELS: u64 = 4 * 1024 * 1024;
const MAX_REPORT: u64 = 1024 * 1024;
const MAX_PNG: u64 = 20 * 1024 * 1024;
const UNAVAILABLE: &str = "reference_unavailable";
type Comparison<T> = Result<T, &'static str>;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Request {
    run: String,
    frame: u32,
    #[serde(default)]
    tolerance: u8,
    #[serde(default)]
    max_changed_ratio: f64,
}

fn valid_run(id: &str) -> bool {
    id.strip_prefix("run-").is_some_and(|s| {
        s.len() == 8 && s.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
    })
}

pub(super) fn run_id(dir: &Path) -> Option<&str> {
    dir.file_name()?.to_str().filter(|s| valid_run(s))
}

#[derive(Serialize, Deserialize, PartialEq)]
enum Target {
    Full,
    Region([u32; 4]),
    Element(String),
}

#[derive(Serialize, Deserialize, PartialEq)]
pub(super) struct View {
    version: u8,
    viewport: [u32; 2],
    insets: [f32; 4],
    scale: f32,
    hud: bool,
    target: Target,
    position: [f32; 3],
    forward: [f32; 3],
    up: [f32; 3],
    fov_y_deg: f32,
}

pub(super) fn view(spec: &Shot, camera: &Camera, viewport: [u32; 2], insets: [f32; 4], hud: bool) -> Option<View> {
    let target = match (&spec.element, spec.region) {
        (Some(name), _) if name.len() > 256 => return None,
        (Some(name), _) => Target::Element(name.clone()),
        (_, Some(area)) => Target::Region(area),
        _ => Target::Full,
    };
    Some(View {
        version: 1,
        viewport,
        insets,
        scale: spec.scale.unwrap_or(1.),
        hud,
        target,
        position: camera.position.to_array(),
        forward: camera.forward().to_array(),
        up: camera.up().to_array(),
        fov_y_deg: camera.fov_y_deg,
    })
}

#[derive(Deserialize)]
struct Report {
    ok: bool,
    #[serde(default, deserialize_with = "field_present")]
    log_incomplete: bool,
    stopped: Option<String>,
    failed_step: Option<usize>,
    error: Option<serde::de::IgnoredAny>,
    #[serde(default)]
    steps_skipped: usize,
    #[serde(default)]
    steps: Vec<ReportedStep>,
    #[serde(default)]
    errors: Vec<serde::de::IgnoredAny>,
    #[serde(default)]
    kicked: Vec<serde::de::IgnoredAny>,
    problems: Option<Problems>,
    api_diagnostics: Option<Diagnostics>,
    probe: Option<Value>,
    visual: Visual,
    assets_failed: Option<u64>,
    render_incomplete: Option<bool>,
    asset_access: Option<AssetAccess>,
}

#[derive(Deserialize)]
struct AssetAccess {
    complete: bool,
    failed: u64,
}

// Even null marks lost evidence. Only an absent field gets the default false.
fn field_present<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<bool, D::Error> {
    serde::de::IgnoredAny::deserialize(deserializer).map(|_| true)
}

#[derive(Deserialize)]
struct Problems {
    errors: u64,
}

#[derive(Deserialize)]
struct Diagnostics {
    status: String,
}

#[derive(Deserialize)]
struct ReportedStep {
    i: usize,
    ok: bool,
    frames: u32,
    capture: Option<bool>,
    times: Option<u32>,
    done: Option<u32>,
    #[serde(default)]
    errors: u64,
}

impl Report {
    fn successful(&self) -> bool {
        if !self.ok || self.log_incomplete || self.failed_step.is_some() || self.error.is_some() || self.steps_skipped != 0
            || self.render_incomplete == Some(true) || self.visual.render_incomplete == Some(true)
            || self.asset_access.as_ref().is_some_and(|a| !a.complete || a.failed != 0)
            || !self.errors.is_empty() || !self.kicked.is_empty()
            || self.problems.as_ref().is_some_and(|p| p.errors != 0)
            || self.api_diagnostics.as_ref().is_some_and(|a| a.status != "pass")
            || self.probe.as_ref().is_some_and(|p| !crate::play::api_diagnostics::probe_complete(p))
        {
            return false;
        }
        let play = self.visual.mode == "play";
        // Older Play reports could claim success for a step cut off by the clock.
        if play && !self.steps.is_empty() && self.stopped.as_deref().is_some_and(|reason| {
            reason == "time cap" || reason.starts_with("time cap (") && reason.ends_with(" s)")
        }) {
            return false;
        }
        let mut frames = 0u32;
        for (i, step) in self.steps.iter().enumerate() {
            let times = step.times.unwrap_or(1);
            if !step.ok || step.i != i + 1 || step.errors != 0 || !(1..=1000).contains(&times)
                || step.done.is_some_and(|done| done != times)
            {
                return false;
            }
            if step.capture == Some(true) {
                frames += times;
            }
            if step.frames != frames {
                return false;
            }
        }
        if play && frames != self.visual.frames {
            return false;
        }
        let mut compared = 0;
        for shot in &self.visual.captures {
            match (&shot.comparison, shot.step) {
                (None, None) => continue,
                (Some(result), Some(step)) if step > 0 && result.status == "pass" => {
                    let reference = &result.reference;
                    if !reference.valid() || reference.run == shot.run || play && reference.frame != shot.frame {
                        return false;
                    }
                    if play && !self.steps.get(step - 1).is_some_and(|s| {
                        s.capture == Some(true) && shot.frame <= s.frames && s.frames - shot.frame < s.times.unwrap_or(1)
                    }) {
                        return false;
                    }
                    compared += 1;
                }
                _ => return false,
            }
        }
        compared == self.visual.comparisons_requested
    }
}

#[derive(Deserialize)]
struct Visual {
    mode: String,
    render_incomplete: Option<bool>,
    frames: u32,
    captures: Vec<Frame>,
    #[serde(default)]
    comparisons_requested: usize,
}

#[derive(Deserialize)]
struct SavedComparison {
    status: String,
    reference: Request,
}

#[derive(Deserialize)]
struct Frame {
    run: String,
    frame: u32,
    step: Option<usize>,
    comparison: Option<SavedComparison>,
    game_time: Value,
    view: View,
    origin: [u32; 2],
    width: u32,
    height: u32,
    missing: Value,
    ui_pending: usize,
    fonts_pending: bool,
    assets_pending: usize,
    sky_missing: bool,
}

pub(super) fn world_ready(missing: &Value) -> bool {
    if missing.get("avatar").is_some()
        || missing["assets"].as_object().is_some_and(|kinds| kinds.keys().any(|k| k != "hud"))
        || (missing.get("assets_from_frame").is_some() && missing["hud_only"] != true)
        || missing.get("fitting").is_some() || missing["tracking_limit"] == true
    {
        return false;
    }
    if missing.get("saved_assets").is_some_and(|v| v != false) {
        return false;
    }
    ["meshes", "textures", "loading", "pending"].iter().all(|&key| {
        let value = &missing[key];
        value == 0 || value == false || value.as_array().is_some_and(Vec::is_empty)
    })
}

impl Frame {
    fn ready(&self) -> bool {
        self.ui_pending == 0 && !self.fonts_pending && self.assets_pending == 0 && !self.sky_missing
            && world_ready(&self.missing)
    }

    fn bytes(&self) -> Comparison<usize> {
        let pixels = u64::from(self.width) * u64::from(self.height);
        if !(1..=MAX_PIXELS).contains(&pixels) || self.width > 4096 || self.height > 4096 {
            return Err("pixel_limit");
        }
        Ok((pixels * 4) as usize)
    }
}

fn same_time(left: &Value, right: &Value) -> bool {
    match (left.as_f64(), right.as_f64()) {
        // The reference passed through Python's JSON writer.
        (Some(a), Some(b)) => a >= 0. && b >= 0. && (a - b).abs() <= 4. * f64::EPSILON * a.max(1.),
        _ => left.is_null() && right.is_null(),
    }
}

impl Request {
    fn valid(&self) -> bool {
        valid_run(&self.run) && (1..=100).contains(&self.frame) && (0.0..=1.0).contains(&self.max_changed_ratio)
    }

    pub(super) fn at_round(&self, round: u32) -> Comparison<Self> {
        let frame = self.frame.checked_add(round).filter(|&frame| frame <= 100)
            .ok_or("capture.compare frame range must stay within 1–100")?;
        Ok(Self { frame, ..self.clone() })
    }

    pub(super) fn parse(value: Value) -> Comparison<Self> {
        if !value.is_object() {
            return Err("capture.compare needs an object");
        }
        let request: Self = serde_json::from_value(value)
            .map_err(|_| "capture.compare needs run, frame and optional tolerance (0–255) and max_changed_ratio (0–1)")?;
        if !request.valid() {
            return Err("capture.compare needs a run ID, frame 1–100 and max_changed_ratio 0–1");
        }
        Ok(request)
    }

    pub(super) fn create_candidate(&self, dir: &Path, frame: u32) -> Comparison<File> {
        if !valid_run(&self.run) || run_id(dir) == Some(self.run.as_str()) {
            return Err(UNAVAILABLE);
        }
        create_frame(dir, frame)
    }

    pub(super) fn evaluate(&self, dir: &Path, previous: &[Value], info: &Value, pixels: &[u8], deadline: Instant) -> Value {
        let deadline = deadline.min(Instant::now() + Duration::from_secs(2));
        let result = self.compare(dir, previous, info, pixels, deadline);
        let mut output = match budget(deadline).and(result) {
            Ok(metrics) => metrics,
            Err(reason) => json!({"status":"inconclusive","reason":reason}),
        };
        output["reference"] = json!(self);
        output
    }

    fn compare(&self, dir: &Path, previous: &[Value], info: &Value, pixels: &[u8], deadline: Instant) -> Comparison<Value> {
        budget(deadline)?;
        let current = Frame::deserialize(info).map_err(|_| "candidate_metadata")?;
        if run_id(dir) != Some(current.run.as_str()) {
            return Err("candidate_metadata");
        }
        if !current.ready() {
            return Err("candidate_assets");
        }
        let bytes = current.bytes()?;
        if pixels.len() != bytes {
            return Err("candidate_size");
        }
        let base = reference_dir(dir, &self.run)?;
        let report: Report = {
            let mut reader = bounded(&base, "report.json", MAX_REPORT, deadline)?;
            let mut bytes = vec![0; reader.len as usize];
            reader.read_exact(&mut bytes).map_err(|_| "reference_metadata")?;
            budget(deadline)?;
            serde_json::from_slice(&bytes).map_err(|_| "reference_metadata")?
        };
        budget(deadline)?;
        let visual = &report.visual;
        let shots = &visual.captures;
        if !(1..=100).contains(&visual.frames) || shots.len() != visual.frames as usize
            || shots.iter().enumerate().any(|(i, s)| s.frame as usize != i + 1 || s.run != self.run)
        {
            return Err("reference_metadata");
        }
        if !report.successful() {
            return Err("reference_failed");
        }
        let index = self.frame as usize - 1;
        let old = shots.get(index).ok_or("reference_frame")?;
        let play = !current.game_time.is_null();
        if visual.mode != (if play { "play" } else { "edit" }) || !same_time(&current.game_time, &old.game_time) {
            return Err("mode_or_time");
        }
        if play && report.assets_failed.is_none() {
            return Err("reference_metadata");
        }
        if report.assets_failed.unwrap_or(0) != 0 || !old.ready() {
            return Err("reference_assets");
        }
        if current.view != old.view {
            return Err("view_mismatch");
        }
        if (current.origin, current.width, current.height) != (old.origin, old.width, old.height) {
            return Err("crop_mismatch");
        }
        // Effects are stepped once per capture, with a capped delta.
        if play && (previous.len() != index || current.frame != self.frame
            || previous.iter().zip(shots).any(|(a, b)| {
                !a["game_time"].is_number() || !same_time(&a["game_time"], &b.game_time)
            }))
        {
            return Err("capture_schedule");
        }
        drop(report);
        let name = format!("frame-{:03}.png", self.frame);
        let reader = bounded(&base, &name, MAX_PNG, deadline)?;
        let reference = decode(BufReader::new(reader), &current, deadline)?;
        self.difference(&current, pixels, &reference, deadline)
    }

    fn difference(&self, frame: &Frame, pixels: &[u8], reference: &[u8], deadline: Instant) -> Comparison<Value> {
        let mut worst = [0u8; 4];
        let mut changed = 0u32;
        let [mut left, mut top] = [frame.width, frame.height];
        let (mut right, mut bottom) = (0, 0);
        const BLOCK_PIXELS: usize = 64;
        let stride = frame.width as usize * 4;
        for (y, (a, b)) in pixels.chunks_exact(stride).zip(reference.chunks_exact(stride)).enumerate() {
            budget(deadline)?;
            if stride > BLOCK_PIXELS * 4 && a == b {
                continue;
            }
            for (block, (a, b)) in a.chunks(BLOCK_PIXELS * 4).zip(b.chunks(BLOCK_PIXELS * 4)).enumerate() {
                if a == b {
                    continue;
                }
                for (i, (p, q)) in a.chunks_exact(4).zip(b.chunks_exact(4)).enumerate() {
                    let mut different = false;
                    for channel in 0..4 {
                        let delta = p[channel].abs_diff(q[channel]);
                        worst[channel] = worst[channel].max(delta);
                        different |= delta > self.tolerance;
                    }
                    if different {
                        let x = (block * BLOCK_PIXELS + i) as u32;
                        changed += 1;
                        left = left.min(x);
                        top = top.min(y as u32);
                        right = right.max(x + 1);
                        bottom = bottom.max(y as u32 + 1);
                    }
                }
            }
        }
        let total = frame.width * frame.height;
        let ratio = f64::from(changed) / f64::from(total);
        let bounds = (changed > 0).then(|| [frame.origin[0] + left, frame.origin[1] + top, right - left, bottom - top]);
        Ok(json!({
            "status":if ratio <= self.max_changed_ratio { "pass" } else { "fail" },
            "changed_pixels":changed, "total_pixels":total, "changed_ratio":ratio,
            "max_delta_rgba":worst, "bounds":bounds
        }))
    }
}

fn budget(deadline: Instant) -> Comparison<()> {
    (Instant::now() < deadline).then_some(()).ok_or("deadline")
}

// Only the host chooses the workspace. No path from report.json is ever opened.
fn capture_parent(dir: &Path) -> Comparison<Directory> {
    run_id(dir).ok_or(UNAVAILABLE)?;
    let captures = dir.parent().ok_or(UNAVAILABLE)?;
    if !dir.is_absolute() || !captures.ends_with(".studio-workflow/captures")
        || dir.components().any(|part| part == std::path::Component::ParentDir)
    {
        return Err(UNAVAILABLE);
    }
    let workspace = captures.ancestors().nth(2).ok_or(UNAVAILABLE)?;
    let mut dir = Directory::root(workspace).map_err(|_| UNAVAILABLE)?;
    for name in [".studio-workflow", "captures"] {
        dir.descend(name).map_err(|_| UNAVAILABLE)?;
    }
    Ok(dir)
}

fn create_output(dir: &Path, name: &str) -> Comparison<File> {
    let mut captures = capture_parent(dir)?;
    captures.descend(run_id(dir).ok_or(UNAVAILABLE)?).map_err(|_| UNAVAILABLE)?;
    #[cfg(unix)]
    let file = captures.open_at(name, true);
    #[cfg(windows)]
    let file = {
        use std::os::windows::fs::OpenOptionsExt;
        File::options().write(true).create_new(true).share_mode(1).open(captures.path.join(name))
    };
    file.map_err(|_| "could not create capture output")
}

pub(super) fn create_frame(dir: &Path, frame: u32) -> Comparison<File> {
    create_output(dir, &format!("frame-{frame:03}.png"))
}

pub(super) fn create_journal(dir: &Path) -> Comparison<File> {
    create_output(dir, "report.jsonl")
}

// Evidence only. A previous failure says nothing about current grants.
pub(super) fn guest_markers(dir: &Path, root: &Path, shots: &[Value]) -> Option<Value> {
    marker_evidence(dir, root, shots, Instant::now() + Duration::from_millis(50))
}

fn marker_evidence(dir: &Path, root: &Path, shots: &[Value], deadline: Instant) -> Option<Value> {
    const KINDS: [(&str, &str); 2] = [("meshes", "meshes_truncated"), ("textures", "textures_truncated")];
    if !shots.iter().any(|shot| {
        let missing = &shot["missing"];
        KINDS.iter().any(|&(kind, flag)| missing[flag] == true || missing[kind].as_array().is_some_and(|ids| !ids.is_empty()))
    }) {
        return None;
    }
    let mut cache = capture_parent(dir).ok()?;
    let relative = root.strip_prefix(cache.path.join("assets")).ok()?;
    cache.descend("assets").ok()?;
    for part in relative.components() {
        let std::path::Component::Normal(name) = part else { return None };
        cache.descend(name.to_str()?).ok()?;
    }
    let mut reasons = std::collections::BTreeMap::<String, usize>::new();
    let mut checked = std::collections::HashSet::new();
    let mut truncated = false;
    let mut examined = 0;
    'folders: for (kind, flag) in KINDS {
        let Ok(folder) = cache.open(kind, true) else {
            truncated |= shots.iter().any(|shot| shot["missing"][flag] == true);
            continue;
        };
        let folder = Directory { path: cache.path.join(kind), handles: vec![folder] };
        for shot in shots {
            let missing = &shot["missing"];
            truncated |= missing[flag] == true;
            let Some(ids) = missing[kind].as_array() else { continue };
            for asset in ids {
                examined += 1;
                if examined > 4096 || checked.len() >= 128 || Instant::now() >= deadline {
                    truncated = true;
                    break 'folders;
                }
                let Some(id) = super::asset_id(asset) else { continue };
                if !checked.insert((kind, id)) {
                    continue;
                }
                let Ok(file) = folder.open(&format!("{id}.fail"), false) else { continue };
                let mut text = String::new();
                let reason = if file.take(513).read_to_string(&mut text).is_ok() && text.len() <= 512 {
                    super::super::asset_reason(&text)
                } else {
                    "unknown".into()
                };
                *reasons.entry(reason).or_default() += 1;
            }
        }
    }
    (!reasons.is_empty() || truncated).then(|| json!({
        "source":"guest_cache_markers", "checked":checked.len(), "reasons":reasons, "truncated":truncated,
    }))
}

fn reference_dir(dir: &Path, run: &str) -> Comparison<Directory> {
    if !valid_run(run) || run_id(dir) == Some(run) {
        return Err(UNAVAILABLE);
    }
    let mut parent = capture_parent(dir)?;
    parent.open(run_id(dir).ok_or(UNAVAILABLE)?, true).map_err(|_| UNAVAILABLE)?;
    parent.descend(run).map_err(|_| UNAVAILABLE)?;
    Ok(parent)
}

struct Directory {
    path: std::path::PathBuf,
    // Keep all Windows parents open without FILE_SHARE_DELETE.
    handles: Vec<File>,
}

impl Directory {
    fn root(path: &Path) -> io::Result<Self> {
        if !path.symlink_metadata()?.is_dir() {
            return Err(io::ErrorKind::InvalidData.into());
        }
        #[cfg(windows)]
        let root = windows_open(path, true)?;
        #[cfg(unix)]
        let root = File::open(path)?;
        Ok(Self { path: path.to_owned(), handles: vec![root] })
    }

    fn descend(&mut self, name: &str) -> io::Result<()> {
        let next = self.open(name, true)?;
        self.handles.push(next);
        self.path.push(name);
        Ok(())
    }

    fn open(&self, name: &str, directory: bool) -> io::Result<File> {
        let path = self.path.join(name);
        let entry = path.symlink_metadata()?;
        if (directory && !entry.is_dir()) || (!directory && !entry.is_file()) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        #[cfg(windows)]
        return windows_open(&path, directory);
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let parent = self.handles.last().unwrap();
            let file = self.open_at(name, false)?;
            let meta = file.metadata()?;
            if meta.dev() != parent.metadata()?.dev() || meta.dev() != entry.dev() || meta.ino() != entry.ino()
                || (!directory && meta.nlink() != 1)
            {
                return Err(io::ErrorKind::InvalidData.into());
            }
            Ok(file)
        }
    }

    #[cfg(all(unix, not(any(target_os = "macos", target_os = "linux"))))]
    fn open_at(&self, _name: &str, _create: bool) -> io::Result<File> {
        Err(io::ErrorKind::Unsupported.into())
    }

    #[cfg(any(target_os = "macos", target_os = "linux"))]
    fn open_at(&self, name: &str, create: bool) -> io::Result<File> {
        use std::os::fd::{AsRawFd, FromRawFd};
        use std::ffi::{CString, c_char, c_int};
        unsafe extern "C" {
            fn openat(dir: c_int, name: *const c_char, flags: c_int, ...) -> c_int;
        }
        // O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, plus O_WRONLY | O_CREAT | O_EXCL for the candidate.
        #[cfg(target_os = "macos")]
        let flags = 0x100 | 4 | 0x1000000 | if create { 1 | 0x200 | 0x800 } else { 0 };
        #[cfg(target_os = "linux")]
        let flags = 0x20000 | 0x800 | 0x80000 | if create { 1 | 0x40 | 0x80 } else { 0 };
        let name = CString::new(name)?;
        let parent = self.handles.last().unwrap();
        // SAFETY: the borrowed directory and single NUL-terminated name outlive the call.
        let fd = unsafe { openat(parent.as_raw_fd(), name.as_ptr(), flags, 0o600 as c_int) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: openat returned a new descriptor owned by this File.
        Ok(unsafe { File::from_raw_fd(fd) })
    }
}

#[cfg(windows)]
fn windows_open(path: &Path, directory: bool) -> io::Result<File> {
    use std::os::windows::{fs::{MetadataExt, OpenOptionsExt}, io::AsRawHandle};
    use std::ffi::c_void;
    #[repr(C)]
    #[derive(Default)]
    struct FileStandardInfo {
        allocation_size: i64,
        end_of_file: i64,
        links: u32,
        delete_pending: u8,
        directory: u8,
    }
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetFileInformationByHandleEx(file: *mut c_void, class: i32, info: *mut FileStandardInfo, len: u32) -> i32;
    }
    // OPEN_REPARSE_POINT opens a junction itself. BACKUP_SEMANTICS permits directory handles.
    let file = File::options().read(true).share_mode(if directory { 3 } else { 1 })
        .custom_flags(0x00200000 | 0x02000000).open(path)?;
    let meta = file.metadata()?;
    if meta.file_attributes() & 0x400 != 0 || (if directory { !meta.is_dir() } else { !meta.is_file() }) {
        return Err(io::ErrorKind::InvalidData.into());
    }
    if !directory {
        let mut info = FileStandardInfo::default();
        // SAFETY: class 1 takes a FILE_STANDARD_INFO and the handle is borrowed for this call.
        let ok = unsafe {
            GetFileInformationByHandleEx(file.as_raw_handle(), 1, &mut info, size_of::<FileStandardInfo>() as u32)
        };
        if ok == 0 || info.links != 1 || info.delete_pending != 0 {
            return Err(io::ErrorKind::InvalidData.into());
        }
    }
    Ok(file)
}

struct Input {
    file: File,
    len: u64,
    position: u64,
    deadline: Instant,
}

fn bounded(dir: &Directory, name: &str, cap: u64, deadline: Instant) -> Comparison<Input> {
    budget(deadline)?;
    let file = dir.open(name, false).map_err(|_| UNAVAILABLE)?;
    let len = file.metadata().map_err(|_| UNAVAILABLE)?.len();
    if len == 0 || len > cap {
        return Err("file_size");
    }
    Ok(Input { file, len, position: 0, deadline })
}

impl Read for Input {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        if Instant::now() >= self.deadline {
            return Err(io::ErrorKind::TimedOut.into());
        }
        let available = (self.len - self.position) as usize;
        let size = buffer.len().min(available).min(16 * 1024);
        let read = self.file.read(&mut buffer[..size])?;
        self.position += read as u64;
        Ok(read)
    }
}

impl Seek for Input {
    fn seek(&mut self, offset: SeekFrom) -> io::Result<u64> {
        if Instant::now() >= self.deadline {
            return Err(io::ErrorKind::TimedOut.into());
        }
        let position = self.file.seek(offset)?;
        if position > self.len {
            return Err(io::ErrorKind::InvalidData.into());
        }
        self.position = position;
        Ok(position)
    }
}

fn decode(mut reader: BufReader<Input>, frame: &Frame, deadline: Instant) -> Comparison<Vec<u8>> {
    const BAD: &str = "invalid_png";
    let bytes = frame.bytes()?;
    let len = reader.get_ref().len;
    if len < 57 {
        return Err(BAD);
    }
    // The frame decoder can finish before IEND. Only accept our static RGBA8 layout.
    let mut header = [0; 33];
    reader.read_exact(&mut header).map_err(|_| BAD)?;
    if &header[..16] != b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
        || header[16..20] != frame.width.to_be_bytes() || header[20..24] != frame.height.to_be_bytes()
        || header[24..29] != [8, 6, 0, 0, 0]
    {
        return Err(BAD);
    }
    let mut position = 33;
    let mut chunks = 0;
    while position + 12 < len {
        budget(deadline)?;
        let mut chunk = [0; 8];
        reader.read_exact(&mut chunk).map_err(|_| BAD)?;
        let size = u64::from(u32::from_be_bytes(chunk[..4].try_into().unwrap()));
        chunks += 1;
        position += 12 + size;
        if &chunk[4..] != b"IDAT" || chunks > 4096 || position + 12 > len {
            return Err(BAD);
        }
        reader.seek_relative(size as i64 + 4).map_err(|_| BAD)?;
    }
    let mut end = [0; 12];
    reader.read_exact(&mut end).map_err(|_| BAD)?;
    if chunks == 0 || &end != b"\0\0\0\0IEND\xaeB\x60\x82" {
        return Err(BAD);
    }
    reader.seek_relative(-(len as i64)).map_err(|_| BAD)?;
    let mut limits = Limits::default();
    limits.max_image_width = Some(frame.width);
    limits.max_image_height = Some(frame.height);
    limits.max_alloc = Some(MAX_PIXELS * 4);
    let decoder = PngDecoder::with_limits(reader, limits).map_err(|_| BAD)?;
    if decoder.dimensions() != (frame.width, frame.height) || decoder.color_type() != ColorType::Rgba8
        || decoder.total_bytes() != bytes as u64
    {
        return Err(BAD);
    }
    budget(deadline)?;
    let mut pixels = vec![0; bytes];
    decoder.read_image(&mut pixels).map_err(|_| BAD)?;
    budget(deadline)?;
    Ok(pixels)
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{ImageEncoder, codecs::png::PngEncoder};
    use std::{fs, path::PathBuf, sync::atomic::{AtomicUsize, Ordering}};

    const BASE: &str = "run-abc12345";
    const CURRENT: &str = "run-cand_001";
    const PIXELS: [u8; 16] = [10; 16];

    fn deadline() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    struct Example {
        root: PathBuf,
        dir: PathBuf,
        report: Value,
        info: Value,
        request: Request,
    }

    impl Example {
        fn new() -> Self {
            static COUNTER: AtomicUsize = AtomicUsize::new(0);
            let n = COUNTER.fetch_add(1, Ordering::Relaxed);
            let root = std::env::temp_dir().join(format!("sw-compare-{}-{n}", std::process::id()));
            fs::create_dir(&root).unwrap();
            let captures = root.join(".studio-workflow/captures");
            let dir = captures.join(CURRENT);
            let first = captures.join(BASE);
            fs::create_dir_all(&dir).unwrap();
            fs::create_dir(&first).unwrap();
            let shot = Shot::parse(&json!({
                "region":[3,4,1,1], "scale":2, "compare":{"run":BASE,"frame":1}
            })).unwrap();
            let mut info = json!({
                "run":BASE, "frame":1, "game_time":0.5, "width":2, "height":2, "origin":[6,8],
                "view":view(&shot, &Camera::default(), [640,480], [0.;4], true),
                "missing":{"meshes":[], "textures":0, "loading":false, "pending":0},
                "ui_pending":0, "fonts_pending":false, "assets_pending":0, "sky_missing":false,
                "path":"../../ignore/this.png"
            });
            let report = json!({
                "ok":true, "steps":[{"i":1,"capture":true,"frames":1,"ok":true}],
                "visual":{"mode":"play","frames":1,"captures":[info]},"assets_failed":0
            });
            info["run"] = json!(CURRENT);
            let png = File::create_new(first.join("frame-001.png")).unwrap();
            PngEncoder::new(png).write_image(&PIXELS, 2, 2, image::ExtendedColorType::Rgba8).unwrap();
            let example = Self { root, dir, report, info, request: shot.compare.unwrap() };
            example.save();
            example
        }

        fn base(&self) -> PathBuf {
            self.dir.parent().unwrap().join(BASE)
        }

        fn save(&self) {
            fs::write(self.base().join("report.json"), self.report.to_string()).unwrap();
        }

        fn result(&self, pixels: &[u8]) -> Value {
            self.request.evaluate(&self.dir, &[], &self.info, pixels, deadline())
        }
    }

    impl Drop for Example {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.root).unwrap();
        }
    }

    #[test]
    fn request_uses_only_opaque_run_ids_and_bounded_numbers() {
        assert!(Shot::parse(&json!(true)).unwrap().compare.is_none());
        for id in ["run-../abcde", "run-abcd/123", "run-abcd\\123", "/tmp/run-abc12345",
                   "C:\\temp", "run-UPPER123", "run-ü123456", "run-abc1234", "run-abc123456"] {
            let error = Shot::parse(&json!({"compare":{"run":id,"frame":1}})).unwrap_err();
            assert!(!error.contains(id));
        }
        for arg in [
            Value::Null, json!(true), json!([BASE, 1]), json!({"run":BASE}),
            json!({"run":BASE,"frame":1,"path":"a.png"}), json!({"run":BASE,"frame":101}),
            json!({"run":BASE,"frame":0}), json!({"run":BASE,"frame":1.5}),
            json!({"run":BASE,"frame":1,"tolerance":256}), json!({"run":BASE,"frame":1,"tolerance":true}),
            json!({"run":BASE,"frame":1,"max_changed_ratio":-0.01}),
            json!({"run":BASE,"frame":1,"max_changed_ratio":1.01}),
        ] {
            assert!(Shot::parse(&json!({"compare":arg})).is_err());
        }
        assert!(Request::parse(json!({"run":BASE,"frame":100,"tolerance":255,"max_changed_ratio":1})).is_ok());
    }

    #[test]
    fn equal_rows_preserve_the_origin_and_denominator_of_the_difference() {
        let case = Example::new();
        let mut pixels = PIXELS;
        pixels[15] = 0;
        let result = case.result(&pixels);
        assert_eq!(result["changed_pixels"], 1);
        assert_eq!(result["changed_ratio"], 0.25);
        assert_eq!(result["bounds"], json!([7, 9, 1, 1]));
        assert_eq!(result["max_delta_rgba"], json!([0, 0, 0, 10]));
    }

    #[test]
    fn sparse_changes_span_whole_blocks_and_a_partial_last_block() {
        let mut case = Example::new();
        case.request.tolerance = 4;
        let mut frame = Frame::deserialize(&case.info).unwrap();
        frame.width = 193;
        frame.height = 3;
        let old = vec![0u8; frame.bytes().unwrap()];
        let mut pixels = old.clone();
        pixels[4] = 4;
        pixels[(193 + 64) * 4 + 1] = 5;
        pixels[(193 + 192) * 4 + 3] = 255;
        let result = case.request.difference(&frame, &pixels, &old, deadline()).unwrap();
        assert_eq!(result["changed_pixels"], 2);
        assert_eq!(result["total_pixels"], 579);
        assert_eq!(result["bounds"], json!([70, 9, 129, 1]));
        assert_eq!(result["max_delta_rgba"], json!([4, 5, 0, 255]));
    }

    #[test]
    fn exact_crop_and_tolerances_have_compact_metrics_in_viewport_pixels() {
        let mut case = Example::new();
        let equal = case.result(&PIXELS);
        assert_eq!(equal["status"], "pass", "{equal}");
        assert_eq!(equal["changed_pixels"], 0);
        assert_eq!(equal["max_delta_rgba"], json!([0,0,0,0]));
        assert!(equal["bounds"].is_null());
        assert!(!equal.to_string().contains("ignore"));
        assert!(equal.to_string().len() < 384);

        let mut pixels = PIXELS;
        pixels[0] = 8;
        pixels[7] = 15;
        pixels[9] = 1;
        let result = case.result(&pixels);
        assert_eq!(result["status"], "fail");
        assert_eq!(result["changed_ratio"], 0.75);
        assert_eq!(result["bounds"], json!([6,8,2,2]));
        assert_eq!(result["max_delta_rgba"], json!([2,9,0,5]));
        case.request.tolerance = 5;
        case.request.max_changed_ratio = 0.25;
        let result = case.result(&pixels);
        assert_eq!(result["status"], "pass");
        assert_eq!(result["changed_pixels"], 1);
        assert_eq!(result["bounds"], json!([6,9,1,1]));
        case.request.max_changed_ratio = 0.249;
        assert_eq!(case.result(&pixels)["status"], "fail");
    }

    #[test]
    fn settled_hud_denials_alone_do_not_disqualify_an_image_comparison() {
        let mut case = Example::new();
        let failed = json!({"hud":{"http_403":[7]}});
        case.info["missing"]["assets"] = failed.clone();
        case.info["missing_visible"] = json!([{"id":7, "where":"Hud.Icon", "reason":"http_403"}]);
        case.report["visual"]["captures"][0]["missing"]["assets"] = failed;
        case.save();
        assert_eq!(case.result(&PIXELS)["status"], "pass");
        assert!(!super::super::complete(&case.info));
        case.info["missing"]["assets"]["mesh"] = json!({"pending":[8]});
        assert_eq!(case.result(&PIXELS)["reason"], "candidate_assets");
    }

    #[test]
    fn missing_view_or_assets_cannot_pass_on_either_side() {
        let mut case = Example::new();
        let original = case.report.clone();
        let info = case.info.clone();
        for (key, value) in [
            ("/ui_pending", json!(1)), ("/fonts_pending", json!(true)), ("/assets_pending", json!(1)),
            ("/sky_missing", json!(true)), ("/missing/loading", json!(true)), ("/missing/meshes", json!([3])),
            ("/missing/textures", json!(3)), ("/missing/pending", Value::Null),
            ("/view/hud", json!(false)), ("/view/scale", json!(1)), ("/view/viewport/0", json!(641)),
            ("/view/insets/0", json!(10)), ("/view/position/0", json!(200)),
            ("/view/target", json!({"Element":"Button"})), ("/view", Value::Null),
            ("/origin/0", json!(7)), ("/width", json!(1)), ("/game_time", json!(0.55)),
        ] {
            *case.info.pointer_mut(key).unwrap() = value.clone();
            assert_eq!(case.result(&PIXELS)["status"], "inconclusive", "{key}");
            case.info = info.clone();
            *case.report["visual"]["captures"][0].pointer_mut(key).unwrap() = value;
            case.save();
            assert_eq!(case.result(&PIXELS)["status"], "inconclusive", "{key}");
            case.report = original.clone();
            case.save();
        }
        case.report["assets_failed"] = json!(1);
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_assets");
    }

    #[test]
    fn mode_and_prior_play_clock_must_agree() {
        let mut case = Example::new();
        case.report["visual"]["mode"] = json!("edit");
        case.report.as_object_mut().unwrap().remove("steps");
        case.report.as_object_mut().unwrap().remove("assets_failed");
        case.report["failed_step"] = Value::Null;
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "mode_or_time");
        case.report["visual"]["captures"][0]["game_time"] = Value::Null;
        case.info["game_time"] = Value::Null;
        case.save();
        assert_eq!(case.result(&PIXELS)["status"], "pass");

        let mut case = Example::new();
        let mut second = case.report["visual"]["captures"][0].clone();
        second["frame"] = json!(2);
        second["game_time"] = json!(1.);
        case.report["visual"]["captures"].as_array_mut().unwrap().push(second);
        case.report["visual"]["frames"] = json!(2);
        case.report["steps"][0]["frames"] = json!(2);
        case.report["steps"][0]["times"] = json!(2);
        case.info["frame"] = json!(2);
        case.info["game_time"] = json!(1.);
        let request = case.request.at_round(1).unwrap();
        case.save();
        fs::copy(case.base().join("frame-001.png"), case.base().join("frame-002.png")).unwrap();
        let evaluate = |t: f64| request.evaluate(&case.dir, &[json!({"game_time":t})], &case.info, &PIXELS, deadline());
        assert_eq!(evaluate(0.6)["reason"], "capture_schedule");
        let result = evaluate(0.5);
        assert_eq!(result["status"], "pass");
        assert_eq!(result["reference"], json!({"run":BASE,"frame":2,"tolerance":0,"max_changed_ratio":0.0}));
        assert_eq!(case.request.frame, 1);
    }

    #[test]
    fn repeated_frames_preserve_tolerances_and_cannot_wrap() {
        let request = Request::parse(json!({
            "run":BASE,"frame":98,"tolerance":2,"max_changed_ratio":0.001
        })).unwrap();
        for round in 0..3 {
            let effective = request.at_round(round).unwrap();
            assert_eq!(json!(effective), json!({
                "run":BASE,"frame":98 + round,"tolerance":2,"max_changed_ratio":0.001
            }));
        }
        assert!(request.at_round(3).is_err());
        assert!(request.at_round(u32::MAX).is_err());
    }

    #[test]
    fn identical_png_from_failed_or_incomplete_run_cannot_pass() {
        let mut case = Example::new();
        let original = case.report.clone();
        for (key, value) in [
            ("ok", json!(false)), ("failed_step", json!(1)), ("steps_skipped", json!(1)),
            ("stopped", json!("time cap")), ("stopped", json!("time cap (1 s)")),
            ("error", json!("failure")), ("problems", json!({"errors":1})),
            ("probe", json!({"finished":true})), ("api_diagnostics", json!({"status":"inconclusive"})),
            ("kicked", json!([{}])), ("errors", json!([{}])),
            ("steps", json!([{"i":1,"ok":false,"frames":1,"capture":true,"optional":true}])),
        ] {
            case.report[key] = value;
            case.save();
            assert_eq!(case.result(&PIXELS)["reason"], "reference_failed", "{key}");
            case.report = original.clone();
        }
        case.report.as_object_mut().unwrap().remove("ok");
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_metadata");
        case.report = original;
        case.report["visual"]["comparisons_requested"] = json!(1);
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_failed");
        case.report["visual"]["captures"][0]["step"] = json!(1);
        let reference = json!({"run":"run-older001","frame":1,"tolerance":0,"max_changed_ratio":0.0});
        for status in ["fail", "inconclusive", "unknown", "pass"] {
            case.report["visual"]["captures"][0]["comparison"] = json!({"status":status,"reference":reference});
            case.save();
            let expected = if status == "pass" { "pass" } else { "inconclusive" };
            assert_eq!(case.result(&PIXELS)["status"], expected);
        }
    }

    #[test]
    fn lost_log_evidence_rejects_identical_pixels_but_print_omissions_do_not() {
        for mode in ["play", "edit"] {
            let mut case = Example::new();
            if mode == "edit" {
                case.report["visual"]["mode"] = json!("edit");
                case.report["visual"]["captures"][0]["game_time"] = Value::Null;
                case.info["game_time"] = Value::Null;
                case.report.as_object_mut().unwrap().remove("steps");
                case.report.as_object_mut().unwrap().remove("assets_failed");
            }
            case.report["output_dropped"] = json!(12);
            case.save();
            assert_eq!(case.result(&PIXELS)["status"], "pass", "{mode}");

            for marker in [json!({"sequence_gap":true}), json!({}), Value::Null, json!(false), json!("bad"), json!([])] {
                case.report["log_incomplete"] = marker;
                case.save();
                assert_eq!(case.result(&PIXELS), json!({
                    "status":"inconclusive", "reason":"reference_failed", "reference":case.request
                }), "{mode}");
            }
        }
    }

    #[test]
    fn incomplete_authorized_assets_disqualify_both_sides_even_for_matching_pixels() {
        let mut case = Example::new();
        assert_eq!(case.result(&PIXELS)["status"], "pass");
        case.info["missing"]["saved_assets"] = json!(true);
        assert_eq!(case.result(&PIXELS)["reason"], "candidate_assets");
        case.info["missing"].as_object_mut().unwrap().remove("saved_assets");
        case.report["asset_access"] = json!({"complete":false, "failed":1});
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_failed");
        case.report["asset_access"] = json!({"complete":true, "failed":0});
        case.report["visual"]["render_incomplete"] = json!(true);
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_failed");
    }

    #[test]
    fn incomplete_log_is_rejected_before_opening_the_reference_png() {
        let mut case = Example::new();
        fs::remove_file(case.base().join("frame-001.png")).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], UNAVAILABLE);
        case.report["log_incomplete"] = Value::Null;
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_failed");

        case.report["visual"]["frames"] = json!(2);
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_metadata");
        case.info["assets_pending"] = json!(1);
        assert_eq!(case.result(&PIXELS)["reason"], "candidate_assets");
    }

    #[test]
    fn limits_and_truncation_never_return_partial_success() {
        let mut case = Example::new();
        let output = case.request.evaluate(&case.dir, &[], &case.info, &PIXELS, Instant::now());
        assert_eq!(output["reason"], "deadline");
        let path = case.base().join("frame-001.png");
        let bytes = fs::read(&path).unwrap();
        for len in [1, bytes.len() / 2, bytes.len() - 12, bytes.len() - 1] {
            fs::write(&path, &bytes[..len]).unwrap();
            assert_eq!(case.result(&PIXELS)["reason"], "invalid_png");
        }
        File::create(&path).unwrap().set_len(MAX_PNG + 1).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], "file_size");
        File::create(case.base().join("report.json")).unwrap().set_len(MAX_REPORT + 1).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], "file_size");
        case.info["width"] = json!(4096);
        case.info["height"] = json!(1025);
        assert_eq!(case.result(&PIXELS)["reason"], "pixel_limit");
    }

    #[test]
    fn reference_reads_cross_buffer_boundaries_and_require_the_whole_report() {
        let mut case = Example::new();
        case.report["output"] = json!(["a".repeat(32 * 1024)]);
        case.save();
        assert_eq!(case.result(&PIXELS)["status"], "pass");
        let base = reference_dir(&case.dir, BASE).unwrap();
        let frame = Frame::deserialize(&case.info).unwrap();
        let reader = bounded(&base, "frame-001.png", MAX_PNG, deadline()).unwrap();
        let tiny = BufReader::with_capacity(8, reader);
        assert_eq!(decode(tiny, &frame, deadline()).unwrap(), PIXELS);
        fs::write(case.base().join("report.json"), format!("{}0", case.report)).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_metadata");
    }

    #[test]
    fn old_incomplete_or_unrelated_reports_are_not_baselines() {
        let mut case = Example::new();
        let original = case.report.clone();
        for key in ["view", "game_time", "ui_pending", "missing"] {
            case.report["visual"]["captures"][0].as_object_mut().unwrap().remove(key);
            case.save();
            assert_eq!(case.result(&PIXELS)["reason"], "reference_metadata");
            case.report = original.clone();
        }
        case.report["visual"]["captures"][0]["run"] = json!(CURRENT);
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_metadata");
        case.report = original;
        case.report["visual"]["frames"] = json!(2);
        case.save();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_metadata");
        fs::write(case.base().join("report.json"), b"{").unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], "reference_metadata");
    }

    #[test]
    fn guest_marker_reasons_are_historical_bounded_and_deduplicated() {
        let case = Example::new();
        let cache = case.dir.parent().unwrap().join("assets/cache");
        let meshes = cache.join("meshes");
        fs::create_dir_all(&meshes).unwrap();
        for (id, text) in [(1, "HTTP 401"), (2, "http 403"), (3, "404"), (4, "empty response"), (5, "")] {
            fs::write(meshes.join(format!("{id}.fail")), text).unwrap();
        }
        let shots = vec![json!({"missing":{"meshes":[1,2,3,4,5,"rbxassetid://1","../6"]}}); 2];
        let report = marker_evidence(&case.dir, &cache, &shots, Instant::now() + Duration::from_secs(10)).unwrap();
        assert_eq!(report["checked"], 5);
        assert_eq!(report["reasons"], json!({"HTTP 401":1,"HTTP 403":1,"HTTP 404":1,"empty":1,"unknown":1}));
        let expired = marker_evidence(&case.dir, &cache, &shots, Instant::now()).unwrap();
        assert_eq!(expired["truncated"], true);
        assert_eq!(expired["checked"], 0);
        let mut counts = json!({"missing":{"meshes":2, "textures":[]}});
        assert!(marker_evidence(&case.dir, &cache, std::slice::from_ref(&counts), deadline()).is_none());
        for flag in ["meshes_truncated", "textures_truncated"] {
            counts["missing"][flag] = json!(true);
            let partial = marker_evidence(&case.dir, &cache, std::slice::from_ref(&counts), deadline()).unwrap();
            assert_eq!(partial["truncated"], true);
            assert_eq!(partial["checked"], 0);
            counts["missing"][flag] = json!(false);
        }
        assert!(guest_markers(&case.dir, &case.base(), &shots).is_none());
        assert_eq!(fs::read(meshes.join("2.fail")).unwrap(), b"http 403");
    }

    #[test]
    fn interrupted_journal_preserves_only_the_completed_prefix() {
        let case = Example::new();
        let mut journal = super::super::progress::Journal::open(&case.dir).unwrap();
        for step in 1..=33 {
            let action = if step % 3 == 0 { "capture" } else { "run" };
            journal.record(step, action, step != 33, (step / 3).min(10), step as u64 * 30, Some(&json!(step)));
        }
        journal.record(35, "run", true, 10, 1080, None);
        journal.record(34, "run", true, 10, 1110, None);
        assert_eq!(journal.status()["steps_written"], 33);
        assert_eq!(journal.status()["write_failed"], true);
        let path = case.dir.join("report.jsonl");
        assert!(create_journal(&case.dir).is_err());
        let text = fs::read_to_string(path).unwrap();
        assert!(text.ends_with('\n'));
        let lines = text.lines().map(|line| serde_json::from_str::<Value>(line).unwrap()).collect::<Vec<_>>();
        assert_eq!(lines.len(), 33);
        assert!(lines.iter().all(|line| line["run"] == CURRENT && line["partial"] == true && line.get("ok").is_none()));
        assert_eq!(lines[32]["step_ok"], false);
        assert_eq!(lines[32]["frames"], 10);
        assert_eq!(lines[32]["value"], 33);
        assert!(lines.iter().all(|line| line["memory_mb"].as_u64().is_some_and(|mb| mb > 0)), "{}", lines[0]);
    }

    #[test]
    fn progress_never_replaces_a_link_or_creates_a_non_host_run() {
        let case = Example::new();
        let sentinel = case.root.join("sentinel");
        fs::write(&sentinel, b"original").unwrap();
        fs::hard_link(&sentinel, case.dir.join("report.jsonl")).unwrap();
        assert!(create_journal(&case.dir).is_err());
        assert!(create_journal(&case.dir.join("..").join(BASE)).is_err());
        assert_eq!(fs::read(&sentinel).unwrap(), b"original");
    }

    #[test]
    fn same_run_links_and_special_entries_are_rejected() {
        let mut case = Example::new();
        case.request.run = CURRENT.into();
        assert_eq!(case.result(&PIXELS)["reason"], UNAVAILABLE);
        assert!(case.request.create_candidate(&case.dir, 1).is_err());
        case.request.run = BASE.into();
        drop(case.request.create_candidate(&case.dir, 1).unwrap());
        assert!(case.request.create_candidate(&case.dir, 1).is_err());
        let path = case.base().join("frame-001.png");
        fs::hard_link(&path, case.root.join("other.png")).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], UNAVAILABLE);
        fs::remove_file(&path).unwrap();
        fs::create_dir(&path).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], UNAVAILABLE);
    }

    #[cfg(unix)]
    #[test]
    fn symlinks_to_a_valid_file_or_run_are_rejected() {
        use std::os::unix::fs::symlink;
        let case = Example::new();
        let path = case.base().join("report.json");
        let outside = case.root.join("copy.json");
        fs::rename(&path, &outside).unwrap();
        symlink(&outside, &path).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], UNAVAILABLE);
        fs::remove_file(&path).unwrap();
        fs::rename(&outside, &path).unwrap();
        fs::rename(case.base(), &outside).unwrap();
        symlink(&outside, case.base()).unwrap();
        assert_eq!(case.result(&PIXELS)["reason"], UNAVAILABLE);
    }
}
