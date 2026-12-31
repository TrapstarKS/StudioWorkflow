//! One viewport per scenario. The simulation is paused while a frame is collected.
pub(super) use assets::unnamed_failure;
use super::video;
use egui::{Pos2, Rect, Vec2};
use glam::Vec3;
use kiu_core::{Doc, Ref, Variant};
use kiu_engine::assets::{AssetKey, AssetKind, AssetRun, AssetStatus, Priority};
use kiu_render::{Camera, SceneRenderer, scene, wgpu};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    path::PathBuf,
    sync::Arc,
    time::{Duration, Instant},
};

#[path = "visual_assets.rs"]
mod assets;
#[path = "visual_compare.rs"]
mod compare;
#[path = "visual_driver.rs"]
mod driver;
#[path = "visual_effects.rs"]
mod effects;
#[path = "play_progress.rs"]
mod progress;
#[path = "visual_ready.rs"]
mod ready;
#[path = "visual_viewport.rs"]
mod viewport;

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Shot {
    focus: Option<String>,
    from: Option<[f32; 3]>,
    at: Option<[f32; 3]>,
    padding: Option<f32>,
    yaw: Option<f32>,
    pitch: Option<f32>,
    hud: Option<bool>,
    region: Option<[u32; 4]>,
    element: Option<String>,
    scale: Option<f32>,
    #[serde(skip)]
    wait_assets: Option<Duration>,
    // wait_assets false: the picture as it is, however many assets are on their way.
    #[serde(skip)]
    at_once: bool,
    #[serde(skip)]
    compare: Option<compare::Request>,
}

impl Shot {
    pub(super) fn asked_wait(&self) -> Option<Duration> {
        self.wait_assets
    }

    pub(super) fn draws_hud(&self) -> bool {
        self.hud.unwrap_or(true)
    }

    pub fn parse(value: &Value) -> Result<Self, String> {
        let spec: Self = if value == true {
            Self::default()
        } else {
            let mut options = value.clone();
            let compare = options.as_object_mut().ok_or("capture needs true or camera options")?
                .remove("compare").map(compare::Request::parse).transpose()?;
            let at_once = options["wait_assets"] == false;
            let wait = match options.as_object_mut().unwrap().remove("wait_assets") {
                None | Some(Value::Bool(false)) => None,
                Some(Value::Bool(true)) => Some(Duration::from_secs(30)),
                Some(value) => Some(Duration::from_secs_f64(
                    value.as_f64().filter(|v| *v > 0. && *v <= 30.)
                        .ok_or("capture.wait_assets must be boolean or seconds in (0, 30]")?,
                )),
            };
            let mut shot: Self = serde_json::from_value(options).map_err(|e| format!("capture needs true or camera options: {e}"))?;
            shot.compare = compare;
            shot.wait_assets = wait;
            shot.at_once = at_once;
            shot
        };
        if spec.from.is_some() != spec.at.is_some() || spec.from.is_some() && spec.focus.is_some() {
            return Err("choose focus or both from and at".into());
        }
        if spec.element.is_some() && (spec.region.is_some() || spec.hud == Some(false)) {
            return Err("element requires the HUD and cannot accompany region".into());
        }
        if !(1.0..=10.).contains(&spec.padding.unwrap_or(1.15))
            || !(-89.0..=89.).contains(&spec.pitch.unwrap_or(25.))
            || !(0.1..=2.).contains(&spec.scale.unwrap_or(1.))
        {
            return Err("padding 1–10, pitch -89–89 degrees, scale 0.1–2".into());
        }
        if spec.focus.is_none() && (spec.padding.is_some() || spec.yaw.is_some() || spec.pitch.is_some()) {
            return Err("padding, yaw and pitch require focus".into());
        }
        Ok(spec)
    }
    pub fn edit(&self) -> bool {
        (self.focus.is_some() || self.from.is_some()) && self.element.is_none() && self.hud != Some(true)
    }
    pub fn compares(&self) -> bool {
        self.compare.is_some()
    }
    pub fn scaled_size(&self, viewport: [u32; 2]) -> Result<[u32; 2], String> {
        let scale = self.scale.unwrap_or(1.);
        let size = viewport.map(|v| (v as f32 * scale).round() as u32);
        if size.iter().any(|v| !(16..=4096).contains(v)) {
            return Err("scaled viewport must be 16–4096 pixels on each axis".into());
        }
        Ok(size)
    }
    pub fn validate_repetitions(&self, count: u32) -> Result<(), String> {
        if let Some(request) = &self.compare {
            request.at_round(count.checked_sub(1).ok_or("capture.compare requires at least one repetition")?)?;
        }
        Ok(())
    }
    fn camera(&self, doc: &Doc, aspect: f32) -> Result<Camera, String> {
        if let Some(path) = &self.focus {
            let root = resolve(doc, path)?;
            let mut points = Vec::new();
            for r in std::iter::once(root).chain(doc.walk_descendants(root)) {
                if !doc.is_a(r, "BasePart") || doc.is_a(r, "Terrain") {
                    continue;
                }
                let Some(Variant::Vector3(s)) = doc.get_prop(r, "Size") else { continue };
                let (pos, rot) = scene::cframe_of(&doc.dom, r, "CFrame").unwrap_or((Vec3::ZERO, glam::Mat3::IDENTITY));
                for i in 0..8 {
                    let k = |b| if i & b == 0 { -0.5 } else { 0.5 };
                    points.push(pos + rot * Vec3::new(s.x * k(1), s.y * k(2), s.z * k(4)));
                }
            }
            if points.is_empty() {
                return Err(format!("{path} has no geometry; choose a Part or Model containing BaseParts"));
            }
            return Ok(frame(
                &points,
                aspect,
                self.yaw.unwrap_or(35.),
                self.pitch.unwrap_or(25.),
                self.padding.unwrap_or(1.15),
            ));
        }
        if let (Some(from), Some(at)) = (self.from, self.at) {
            let mut cam = Camera {
                position: from.into(),
                ..Default::default()
            };
            if cam.position.distance(at.into()) < 0.001 {
                return Err("from and at must differ".into());
            }
            cam.look_at(at.into());
            return Ok(cam);
        }
        let c = doc
            .service("Workspace")
            .and_then(|r| match doc.get_prop(r, "CurrentCamera") {
                Some(Variant::Ref(c)) if c.is_some() => Some(c),
                _ => doc.find_child_of_class(r, "Camera"),
            })
            .ok_or("no current camera; give focus or from/at")?;
        let (pos, rot) = scene::cframe_of(&doc.dom, c, "CFrame").ok_or("current camera has no CFrame")?;
        let fov = match doc.get_prop(c, "FieldOfView") {
            Some(Variant::Float32(v)) => v,
            _ => 70.,
        };
        Ok(Camera::from_cframe(pos, rot, fov))
    }
}

fn resolve(doc: &Doc, path: &str) -> Result<Ref, String> {
    let path = path.strip_prefix("game.").unwrap_or(path);
    let mut parts = path.split(if path.contains('/') { '/' } else { '.' });
    if parts.next() != Some("Workspace") {
        return Err("use Workspace.Model.Part or Workspace/Model/Part".into());
    }
    let mut root = doc.service("Workspace").ok_or("no Workspace")?;
    for name in parts {
        let mut found = doc.children_of(root).iter().copied().filter(|r| doc.name_of(*r) == name);
        root = match (found.next(), found.next()) {
            (Some(r), None) => r,
            (None, _) => {
                return Err(format!(
                    "{path}: missing {name:?} under {}; check spelling or use mode=play for runtime instances",
                    doc.full_name(root)
                ));
            }
            _ => return Err(format!("{path}: ambiguous {name:?}; target a uniquely named sibling or parent")),
        };
    }
    Ok(root)
}

fn frame(points: &[Vec3], aspect: f32, yaw: f32, pitch: f32, padding: f32) -> Camera {
    let (min, max) = points[1..].iter().fold((points[0], points[0]), |(min, max), &p| (min.min(p), max.max(p)));
    let center = (min + max) * 0.5;
    let (sy, cy) = yaw.to_radians().sin_cos();
    let (sp, cp) = pitch.to_radians().sin_cos();
    let mut cam = Camera {
        position: Vec3::new(sy * cp, sp, cy * cp),
        fov_y_deg: 50.,
        ..Default::default()
    };
    cam.look_at(Vec3::ZERO);
    let tan = (cam.fov_y_deg.to_radians() * 0.5).tan();
    let (right, up, forward) = (cam.right(), cam.up(), cam.forward());
    let distance = points
        .iter()
        .map(|p| {
            let d = *p - center;
            let half = (d.dot(right).abs() / aspect).max(d.dot(up).abs());
            (half * padding / tan).max(0.15) - d.dot(forward)
        })
        .fold(0.2, f32::max);
    cam.position = center - forward * distance;
    cam
}

pub(super) fn complete(info: &Value) -> bool {
    info["ui_pending"] == 0 && info["assets_pending"] == 0
        && info["fonts_pending"] == false && info["sky_missing"] == false
        && compare::world_ready(&info["missing"])
        // A refused HUD image is no longer pending, and the picture still lacks it.
        && info["missing_visible"].as_array().is_none_or(Vec::is_empty)
}

/// The most ViewportFrames one capture of `visual` left without their world.
pub(super) fn unrendered(visual: &Value) -> u64 {
    visual["captures"].as_array().into_iter().flatten()
        .filter_map(|shot| shot["viewport_frames_not_rendered"].as_u64()).max().unwrap_or(0)
}

pub(super) fn summarize(report: &mut Value) {
    let Some(shots) = report["captures"].as_array() else { return };
    let video = report.get("video_requested").is_some();
    let first = if video {
        shots.iter().find(|shot| shot["video_index"] == 1)
    } else {
        shots.first()
    };
    let ready = first.is_some_and(complete);
    if video {
        let mut totals = [0_u64; 5];
        let mut initial = totals;
        let mut frames = 0;
        let mut reused = 0;
        let mut items = 0;
        let fields = ["init", "scene", "draw_read", "png", "total"];
        for shot in shots.iter().filter(|s| s["video_index"].is_u64()) {
            frames += 1;
            for (total, field) in totals.iter_mut().zip(fields) {
                *total += shot["ms"][field].as_u64().unwrap_or(0);
            }
            if frames == 1 {
                initial = totals;
            }
            reused += u32::from(shot["scene_reused"] == true);
            items += shot["items_reused"].as_u64().unwrap_or(0);
        }
        let mut costs = json!({"frames":frames,"scene_reused_frames":reused,"items_reused":items});
        for (index, field) in fields.into_iter().enumerate() {
            costs[field] = json!(totals[index]);
            if frames > 1 {
                costs["mean_after_first"][field] = json!((totals[index] - initial[index]) as f64 / f64::from(frames - 1));
            }
        }
        report["video_cost_ms"] = costs;
    }
    report["first_frame_complete"] = json!(ready);
}

fn asset_id(value: &Value) -> Option<u64> {
    value.as_u64().or_else(|| {
        let text = value.as_str()?;
        let digits = text.strip_prefix("rbxassetid://").unwrap_or(text);
        (digits.len() <= 20 && digits.bytes().all(|c| c.is_ascii_digit()))
            .then(|| digits.parse::<u64>().ok()).flatten()
    })
}

pub(super) fn guest_markers(dir: &std::path::Path, report: &mut Value) {
    if report["visual"]["render_incomplete"] != true {
        return;
    }
    let Some(shots) = report["visual"]["captures"].as_array() else { return };
    if let Some(evidence) = compare::guest_markers(dir, &kiu_mesh::fetch::cache_root(), shots) {
        if report["assets_failed_why"].is_null() && evidence["reasons"].as_object().is_some_and(|m| !m.is_empty()) {
            let mut reasons = serde_json::Map::new();
            for (reason, count) in evidence["reasons"].as_object().unwrap() {
                reasons.insert(format!("previous guest cache: {reason}"), count.clone());
            }
            report["assets_failed_why"] = Value::Object(reasons);
        }
        report["visual"]["negative_cache"] = evidence;
    }
}

// A long clip can otherwise retain the same missing asset list thousands of times.
fn compact_missing(missing: &mut Value) {
    for key in ["meshes", "textures", "loading", "pending"] {
        let Some(items) = missing[key].as_array() else { continue };
        let total = items.len();
        if total == 0 {
            continue;
        }
        let sample: Vec<Value> = items.iter().filter_map(asset_id).take(8).map(Value::from).collect();
        if sample.len() < total {
            missing[format!("{key}_total")] = json!(total);
            missing[format!("{key}_truncated")] = json!(true);
        }
        missing[key] = if sample.is_empty() { json!(total) } else { Value::Array(sample) };
    }
}

fn reuse_frame_assets(missing: &mut Value, shots: &[Value]) {
    let Some(previous) = shots.last() else { return };
    let Some(groups) = missing["assets"].as_object() else { return };
    let Some(first) = previous["missing"]["assets_from_frame"].as_u64().or_else(|| previous["frame"].as_u64()) else {
        return;
    };
    // An optional capture may have consumed a frame number without recording a shot.
    let Ok(at) = shots.binary_search_by_key(&first, |shot| shot["frame"].as_u64().unwrap_or(0)) else { return };
    if missing["assets"] == shots[at]["missing"]["assets"] {
        if groups.keys().all(|k| k == "hud") {
            missing["hud_only"] = json!(true);
        }
        missing.as_object_mut().unwrap().remove("assets");
        missing["assets_from_frame"] = json!(first);
    }
}

const RESERVE: Duration = Duration::from_millis(250);
// Of the allowance, what a picture that waited to its ceiling keeps for drawing what it has.
const FINISH: Duration = Duration::from_secs(15);
/// Real time a run may take beyond real_seconds: while its downloads advance, to open the GPU, and to finish a picture
/// that waited for either.
#[derive(Clone, Default)]
pub(super) struct Allowance(Arc<std::sync::Mutex<[Duration; 2]>>);

impl Allowance {
    pub(super) fn new(most: Duration) -> Self {
        Self(Arc::new(std::sync::Mutex::new([most, Duration::ZERO])))
    }

    fn read(&self) -> [Duration; 2] {
        *self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(super) fn left(&self) -> Duration {
        self.read()[0]
    }

    pub(super) fn used(&self) -> Duration {
        self.read()[1]
    }

    /// Until when a picture may wait past `soft`, and when it has to be done. Without an allowance
    /// neither moves: the rest of the run's own time belongs to its other steps.
    fn reach(&self, soft: Instant, deadline: Instant) -> (Instant, Instant) {
        let left = self.left();
        (soft + left.saturating_sub(FINISH), deadline + left)
    }

    pub(super) fn spend(&self, time: Duration) {
        let mut state = self.0.lock().unwrap_or_else(|e| e.into_inner());
        let time = time.min(state[0]);
        state[0] -= time;
        state[1] += time;
    }

    /// Gives a run back what a picture that took `took` spent before its scene, nearly all of it opening the GPU,
    /// and in waits past their limits. The two can overlap, so never more than the picture took.
    fn pay(&self, took: Duration, opening: Duration, late: Duration) {
        self.spend((opening + late).min(took));
    }
}

/// A Linux server often has no Vulkan driver, and the fix needs no graphics card.
fn gpu_failure(error: kiu_render::GpuError) -> String {
    let install = cfg!(target_os = "linux") && error == kiu_render::GpuError::Unavailable;
    let help = ". No Vulkan driver works here. No graphics card is required: install libvulkan1 and mesa-vulkan-drivers \
        (Debian, Ubuntu) or vulkan-loader and mesa-vulkan-drivers (Fedora, RHEL)";
    format!("{error}{}", if install { help } else { "" })
}

/// Opening the GPU and dressing the avatar come before the images of a picture. Neither uses up their wait.
fn postponed(until: Instant, spent: Duration, deadline: Instant) -> Instant {
    (until + spent).min(deadline.checked_sub(RESERVE).unwrap_or(deadline)).max(until)
}

fn asset_cutoff(
    now: Instant, deadline: Instant, asked: Option<Duration>, video_round: Option<u32>, previous: Option<&Value>,
) -> Instant {
    let later_video = video_round.is_some_and(|round| round > 0);
    let stalled = later_video && previous.is_some_and(|shot| {
        shot["assets_pending"].as_u64().unwrap_or(0) > 0 || shot["ui_pending"].as_u64().unwrap_or(0) > 0
            || shot["fonts_pending"] == true
    });
    let ms = if stalled { 32 } else if later_video { 250 } else { 1800 };
    now + asked.unwrap_or(Duration::from_millis(ms)).min(deadline.saturating_duration_since(now).saturating_sub(RESERVE))
}

#[derive(Clone, Copy)]
pub(super) enum Source<'a> {
    Edit(&'a Arc<Doc>),
    Play(&'a Arc<kiu_engine::Shared>, &'a kiu_engine::Engine, f64),
}

struct Snapshot {
    doc: Doc,
    changes: std::sync::Mutex<scene::Changes>,
}

#[derive(Clone)]
enum Input {
    Edit(Arc<Doc>),
    Play(std::sync::Weak<kiu_engine::Shared>, Arc<std::sync::OnceLock<Snapshot>>),
}

impl Input {
    fn freeze(&self, scene: &mut scene::SceneCache, access: &driver::ModelAccess) -> Result<(), String> {
        if let Self::Play(shared, frozen) = self && frozen.get().is_none() {
            let _reading = access.enter()?;
            let shared = shared.upgrade().ok_or("capture outlived its game")?;
            let mut doc = scene.snapshot(shared.model.write().active_mut());
            let changes = scene::Changes::drain(&mut doc);
            frozen.set(Snapshot { doc, changes: std::sync::Mutex::new(changes) })
                .map_err(|_| "capture already has a snapshot")?;
        }
        Ok(())
    }

    fn frame(&self, shot: &Shot, aspect: f32, hud: bool, drain: bool) -> Result<(&Doc, Camera, Vec<Ref>, scene::Changes), String> {
        let (doc, edits) = match self {
            Self::Edit(doc) => (doc.as_ref(), None),
            Self::Play(_, frozen) => {
                let copy = frozen.get().ok_or("missing capture snapshot")?;
                (&copy.doc, Some(&copy.changes))
            }
        };
        let cam = shot.camera(doc, aspect)?;
        let containers = if hud { vec![player_gui(doc).ok_or("HUD needs PlayerGui in Play")?] } else { vec![] };
        let changes = if drain && let Some(edits) = edits {
            std::mem::take(&mut *edits.lock().unwrap_or_else(|e| e.into_inner()))
        } else {
            scene::Changes::default()
        };
        Ok((doc, cam, containers, changes))
    }
}

pub struct Session {
    pub shots: Vec<Value>,
    /// MB held before and after each picture. A video only counts in the peak of the whole Play.
    pub(super) memory: Vec<[usize; 2]>,
    journal: Option<progress::Journal>,
    pub frames: u32,
    pub(super) incomplete_assets: bool,
    pub(super) recording: Option<video::Recording>,
    pub(super) avatar: Option<super::avatar::Camera>,
    pixels: Vec<u8>,
    size: [u32; 2],
    insets: [f32; 4],
    dir: PathBuf,
    deadline: Instant,
    pub(super) allowance: Allowance,
    cache: PathBuf,
    driver: driver::Driver<Option<Box<Gpu>>>,
    pub(super) model_blocked: bool,
    /// The worker of a picture that the GPU did not finish may still run in this process.
    pub(super) gpu_failed: bool,
    pub(super) assets: Option<Arc<AssetRun>>,
    pub(super) prefetch_hud: bool,
    hud_revision: Option<[u64; 4]>,
    early_images: Vec<u64>,
    effects: Arc<effects::History>,
}
impl Session {
    pub fn new(dir: PathBuf, size: [u32; 2], insets: [f32; 4], deadline: Instant) -> Self {
        Self {
            shots: vec![],
            memory: vec![],
            journal: progress::Journal::open(&dir),
            frames: 0,
            incomplete_assets: false,
            recording: None,
            avatar: None,
            pixels: Vec::new(),
            size,
            insets,
            dir,
            deadline,
            allowance: Allowance::default(),
            cache: kiu_mesh::fetch::cache_root(),
            driver: driver::Driver::default(),
            model_blocked: false,
            gpu_failed: false,
            assets: None,
            prefetch_hud: false,
            hud_revision: None,
            early_images: Vec::new(),
            effects: Arc::default(),
        }
    }

    fn deadline(&self) -> Instant {
        self.deadline + self.allowance.used()
    }

    // A picture that is almost done takes what it still needs from the allowance.
    fn expired(&self) -> bool {
        let (over, left) = (Instant::now().saturating_duration_since(self.deadline()), self.allowance.left());
        self.allowance.spend(over);
        over > left
    }

    pub(super) fn collect_effects(&mut self, shared: &kiu_engine::Shared, time: f64) {
        Arc::make_mut(&mut self.effects).collect(time, shared.drain_effects());
    }

    pub(super) fn warm_hud(&mut self, shared: &kiu_engine::Shared) {
        if !self.prefetch_hud {
            return;
        }
        let ids = {
            let model = shared.model.read();
            let doc = model.active();
            let revision = [doc.serial, doc.gui_epoch, doc.tree_version, doc.gui_log_start + doc.gui_log.len() as u64];
            if self.hud_revision == Some(revision) {
                return;
            }
            self.hud_revision = Some(revision);
            let Some(root) = player_gui(doc) else { return };
            assets::hud_images(doc, root)
        };
        tell(&mut self.early_images, ids, |ids| {
            super::prefer_assets(ids);
            let textures = shared.texture_store();
            for &id in ids {
                let _ = textures.request(id);
            }
        });
    }
    pub(super) fn record_step(&mut self, step: usize, action: &str, ok: bool, tick: u64, value: Option<&Value>) {
        if let Some(journal) = &mut self.journal {
            journal.record(step, action, ok, self.shots.len(), tick, value);
        }
    }

    pub(super) fn journal_status(&self) -> Option<Value> {
        self.journal.as_ref().map(progress::Journal::status)
    }

    pub(super) fn capture(
        &mut self, source: Source<'_>, spec: &Shot, step: usize, round: u32, video_tick: Option<u64>,
    ) -> Result<Value, String> {
        let [before, _] = crate::play_serve::held_mb();
        let result = self.picture(source, spec, step, round, video_tick);
        if video_tick.is_none() {
            self.memory.push([before, crate::play_serve::held_mb()[0]]);
        }
        result
    }

    fn picture(
        &mut self, source: Source<'_>, spec: &Shot, step: usize, round: u32, video_tick: Option<u64>,
    ) -> Result<Value, String> {
        let (shared, time) = match source {
            Source::Play(shared, _, time) => (Some(shared), Some(time)),
            Source::Edit(_) => (None, None),
        };
        let start = Instant::now();
        let deadline = self.deadline();
        if start >= deadline {
            return Err("real_seconds expired before capture".into());
        }
        let comparison = spec.compare.as_ref().map(|request| request.at_round(round)).transpose()?;
        if comparison.is_some() && compare::run_id(&self.dir).is_none() {
            return Err("capture.compare requires a host-created capture directory".into());
        }
        let [w, h] = self.size;

        let size = spec.scaled_size(self.size)?;
        let aspect = size[0] as f32 / size[1] as f32;
        let area = Rect::from_min_size(Pos2::ZERO, Vec2::new(w as f32, h as f32));
        let hud = spec.hud.unwrap_or(time.is_some());
        let wait = spec.wait_assets.filter(|_| round == 0);
        let video_round = video_tick.map(|_| round);
        let video_time = if self.recording.is_some() { time } else { None };
        let frame = self.frames + 1;
        let soft = asset_cutoff(start, deadline, wait, video_round, self.shots.last());
        let (hard, end) = if spec.at_once || video_tick.is_some() { (soft, deadline) } else {
            self.allowance.reach(soft, deadline)
        };
        let run = self.assets.as_ref().map(Arc::downgrade).unwrap_or_default();
        let patience = ready::Patience::new(soft, hard, super::pace::arrivals).ending(end)
            .while_working(|| kiu_render::layered::pending() > 0)
            .while_opening(move || run.upgrade().is_some_and(|run| run.opening()));
        let mut actor = self.avatar.as_mut();
        let mut outfit = super::avatar::Frame::default();
        let input = match source {
            Source::Edit(doc) => Input::Edit(doc.clone()),
            Source::Play(shared, _, _) => Input::Play(Arc::downgrade(shared), Arc::default()),
        };
        let mut retried = false;
        let mut first_draw = true;
        let (init, build, mut missing, composed, cam, gpu) = loop {
            let generation = match kiu_render::headless_gpu(patience.end(deadline)) {
                Ok(generation) => generation,
                Err(kiu_render::GpuError::Lost) if !retried && Instant::now() < patience.end(deadline) => {
                    retried = true;
                    continue;
                }
                Err(error) => {
                    self.gpu_failed = true;
                    return Err(gpu_failure(error));
                }
            };
            let visible = if let (Some(avatar), Source::Play(shared, _, _)) = (&actor, source) {
                let model = shared.model.read();
                let doc = model.active();
                let cam = spec.camera(doc, aspect)?;
                let view = kiu_render::ViewportCull::for_camera(&cam, size);
                super::avatar::visible(doc, view, |character| avatar.load.dresses(character)).then_some(cam)
            } else {
                None
            };
            let in_view = visible.is_some();
            let warm = visible.zip(actor.as_ref().filter(|a| !a.load.settled()).map(|a| a.load.clone()));
            let allowed = if warm.is_some() { patience.clone() } else { patience.without_wait(start) };
            let dressing = patience.clone();
            let worker = generation.clone();
            let shared = shared.cloned();
            let assets = self.assets.clone();
            let insets = self.insets;
            let cache = self.cache.clone();
            let access = driver::ModelAccess::default();
            let fixed = wait.is_some() || video_round.is_some();
            let reader = access.clone();
            let initialized = self.driver.run(deadline, allowed, retried, || generation.discard(), move |slot, limit| {
                if slot.as_ref().is_none_or(|gpu| !Arc::ptr_eq(&gpu.generation, &worker)) {
                    let stores = assets.as_ref().map(|run| run.stores().as_ref());
                    let mut gpu = Gpu::in_cache(insets, shared.as_deref(), stores, &cache, worker)
                        .map_err(|error| error.to_string())?;
                    gpu.assets = assets.as_ref().map(Arc::downgrade).unwrap_or_default();
                    *slot = Some(Box::new(gpu));
                }
                let gpu = slot.as_mut().unwrap();
                gpu.begin();
                let init = start.elapsed();
                let waited = if let (Some((cam, load)), Some(shared)) = (warm, shared) {
                    let _reading = reader.enter()?;
                    // The driver gives up on this job at `limit`.
                    dressing.postpone(|at| postponed(at, init, limit));
                    gpu.wait_for_avatar(&shared, &cam, size, &load, &dressing)
                } else {
                    Duration::ZERO
                };
                let spent = if fixed { init } else { init + waited };
                Ok((init.as_millis(), waited, spent))
            });
            let (init, waited, spent) = match initialized {
                Ok(times) => times,
                Err(error) if access.close_while_reading() => {
                    self.model_blocked = true;
                    return Err(error);
                }
                Err(_) if !retried && Instant::now() < patience.end(deadline) => {
                    retried = true;
                    continue;
                }
                Err(error) => {
                    self.gpu_failed = true;
                    return Err(error);
                }
            };
            patience.postpone(|at| postponed(at, spent, deadline));
            if let (Some(avatar), Source::Play(shared, engine, at)) = (actor.take(), source)
                && in_view
            {
                // No reader may hold the model when step(0) applies the new appearance.
                outfit = avatar.frame(waited, || engine.step(0))?;
                Arc::make_mut(&mut self.effects).collect(at, shared.drain_effects());
            }
            let picture = input.clone();
            let effects = self.effects.clone();
            let shot = spec.clone();
            let mut pixels = std::mem::take(&mut self.pixels);
            let reader = access.clone();
            let drain = std::mem::take(&mut first_draw);
            let device = self.insets;
            let waiting = patience.clone();
            let drawn = self.driver.draw(deadline, patience.clone(), retried, || generation.discard(), move |slot, submit| {
                let gpu = slot.as_mut().ok_or("missing GPU worker state")?;
                picture.freeze(&mut gpu.scene, &reader)?;
                let (doc, cam, containers, changes) = match picture.frame(&shot, aspect, hud, drain) {
                    Ok(frame) => frame,
                    Err(error) => return Ok(Err((error, false))),
                };
                gpu.world_frames = gpu.frames.in_world(doc, &cam, size, video_tick.is_some());
                if !containers.is_empty() {
                    gpu.prime(doc, area, size, &containers, &shot, video_time);
                } else if gpu.frames.has_world() || !gpu.gui.viewport_textures.is_empty() {
                    gpu.viewports(doc, shot.scale.unwrap_or(1.), false);
                }
                let mut missing = gpu.world(doc, &cam, size, time, waiting.clone(), video_tick.is_some(), changes, &effects);
                let build = start.elapsed().as_millis();
                let limit = submit();
                if Instant::now() >= limit || gpu.generation.is_lost() {
                    return Err("GPU unavailable after building the scene".into());
                }
                // A picture, and a video's first frame, are lit from the scene as it is now.
                gpu.world.follow_frames(video_round.is_some_and(|round| round > 0));
                let view = gpu.world.render(gpu.generation.device(), gpu.generation.queue(), size, &cam, &gpu.params);
                if gpu.generation.is_lost() {
                    return Err(kiu_render::GpuError::Lost.to_string());
                }
                let composed = gpu.compose(doc, view, area, size, &containers, &shot, waiting.clone(), video_time);
                let (mut composed, read) = match composed {
                    Ok(frame) => frame,
                    Err(error) => return Ok(Err((error, true))),
                };
                gpu.read_pixels(read, &mut pixels, |gpu| {
                    if video_round.is_none_or(|round| round == 0) {
                        let scale = shot.scale.unwrap_or(1.);
                        composed.missing_ui = gpu.missing_ui(doc, &containers, area, device, composed.region, scale);
                    }
                    limit.max(driver::cutoff(waiting.until(), waiting.end(deadline), retried))
                })?;
                gpu.frames.append_ids(&mut missing);
                Ok(Ok((build, missing, composed, cam, gpu.stats(), pixels)))
            });
            match drawn {
                Ok(Ok((build, missing, composed, cam, stats, pixels))) => {
                    self.pixels = pixels;
                    break (init, build, missing, composed, cam, stats);
                }
                Ok(Err((error, rendered))) => {
                    if rendered && self.recording.is_none() {
                        self.frames = frame;
                    }
                    return Err(error);
                }
                Err(error) if access.close_while_reading() => {
                    self.model_blocked = true;
                    return Err(error);
                }
                Err(_) if !retried && Instant::now() < patience.end(deadline) => retried = true,
                Err(error) => {
                    self.gpu_failed = true;
                    return Err(error);
                }
            }
        };
        drop(input);
        // Once, after the last attempt: `init` counts from the start of the picture in each of them.
        self.allowance.pay(start.elapsed(), Duration::from_millis(init as u64), patience.late());
        if self.recording.is_none() {
            self.frames = frame;
        }
        if self.incomplete_assets {
            missing["saved_assets"] = json!(true);
        }
        let Composed {
            region, loading, held, fonts_pending, missing_visible, omitted, hud_assets, missing_ui,
        } = composed;
        let fonts_pending = fonts_pending || gpu.world_fonts_pending;
        hud_assets.append_ids(&mut missing);
        outfit.report(&mut missing);
        assets::normalize(&mut missing);
        if self.recording.is_some() {
            compact_missing(&mut missing);
            reuse_frame_assets(&mut missing, &self.shots);
        }
        let read = start.elapsed().as_millis();
        let [x, y, width, height] = region;
        if video_tick.is_some() {
            if Instant::now() >= self.deadline() {
                return Err("real_seconds expired before writing video frame".into());
            }
            self.recording.as_mut().ok_or("missing Play video schedule")?.accept_size([width, height])?;
        }
        let path = self.dir.join(format!("frame-{frame:03}.png"));
        use image::ImageEncoder;
        let file = match &comparison {
            Some(request) => request.create_candidate(&self.dir, frame)?,
            None if self.journal.is_some() => compare::create_frame(&self.dir, frame)?,
            None => std::fs::File::create_new(&path).map_err(|e| e.to_string())?,
        };
        let mut writer = std::io::BufWriter::new(file);
        let encode = |out: &mut dyn std::io::Write| image::codecs::png::PngEncoder::new_with_quality(
            out,
            image::codecs::png::CompressionType::Fast,
            if video_tick.is_some() {
                image::codecs::png::FilterType::Sub
            } else {
                image::codecs::png::FilterType::Adaptive
            },
        )
        .write_image(&self.pixels, width, height, image::ExtendedColorType::Rgba8);
        if let Some(video) = &mut self.recording {
            encode(&mut video::PngWriter { sink: &mut writer, used: &mut video.png_bytes })
        } else {
            encode(&mut writer)
        }.map_err(|e| e.to_string())?;
        std::io::Write::flush(&mut writer).map_err(|e| e.to_string())?;
        drop(writer);
        self.frames = frame;
        let elapsed = start.elapsed().as_millis();
        let mut info = json!({"path":path,"width":width,"height":height,"origin":[x,y],"frame":self.frames,"game_time":time,
            "ms":{"init":init,"scene":build-init,"draw_read":read-build,"png":elapsed-read,"total":elapsed},
            "missing":null,"ui_pending":loading,"fonts_pending":fonts_pending,
            "assets_pending":gpu.awaiting + gpu.coming + usize::from(outfit.pending),"sky_missing":gpu.sky_missing,
            "run":compare::run_id(&self.dir)});
        info["missing"] = missing;
        let undrawn = gpu.not_rendered + gpu.world_frames;
        if gpu.drawn + undrawn > 0 {
            info["viewport_frames"] = json!(gpu.drawn);
            info["viewport_frames_not_rendered"] = json!(undrawn);
        }
        if !missing_visible.is_empty() {
            info["missing_visible"] = Value::Array(missing_visible);
            if omitted > 0 {
                info["missing_visible_omitted"] = json!(omitted);
            }
        }
        let (missing_ui, omitted) = missing_ui;
        if !missing_ui.is_empty() {
            info["missing_ui"] = Value::Array(missing_ui);
            if omitted > 0 {
                info["missing_ui_omitted"] = json!(omitted);
            }
        }
        if wait.is_some() {
            // Only a wait the capture asked for is reported: it ends early once nothing can still arrive.
            info["waited_ms"] = json!((gpu.waited + outfit.waited).as_millis().min(u128::from(u32::MAX)) as u64);
            info["wait_timed_out"] = json!(gpu.awaiting + gpu.coming > 0 || held || fonts_pending || outfit.pending);
        }
        if video_round.is_none_or(|round| round == 0) {
            info["complete"] = json!(complete(&info));
        }
        if let Some(tick) = video_tick {
            info["scene_reused"] = json!(gpu.scene_reused);
            info["items_reused"] = json!(gpu.items_reused);
            self.recording.as_mut().ok_or("missing Play video schedule")?.record(&mut info, step, tick);
        } else {
            info["view"] = json!(compare::view(spec, &cam, self.size, self.insets, hud));
        }
        let mut failure = None;
        if let Some(request) = comparison {
            let result = request.evaluate(&self.dir, &self.shots, &info, &self.pixels, self.deadline() + self.allowance.left());
            let total = start.elapsed().as_millis();
            info["ms"]["compare"] = json!(total - elapsed);
            info["ms"]["total"] = json!(total);
            failure = match result["status"].as_str() {
                Some("pass") => None,
                Some("fail") => Some("visual comparison exceeded max_changed_ratio".to_string()),
                _ => Some(format!("visual comparison inconclusive: {}", result["reason"].as_str().unwrap_or("unknown"))),
            };
            info["step"] = json!(step);
            info["comparison"] = result;
        }
        self.shots.push(info);
        if let Some(error) = failure {
            return Err(error);
        }
        if self.expired() {
            return Err("real_seconds expired during capture".into());
        }
        Ok(json!(self.frames))
    }
}

fn player_gui(doc: &Doc) -> Option<Ref> {
    let player = doc.find_child_of_class(doc.service("Players")?, "Player")?;
    doc.find_child_of_class(player, "PlayerGui")
}

// Meshes, textures, unions and fitted clothing.
type Generations = [u64; 4];

struct HudWatch {
    stores: Generations,
    faces: Option<u64>,
    images: Option<u64>,
    visible: Vec<(u64, assets::Fate)>,
    raced: bool,
}

impl HudWatch {
    fn changed(&self, stores: Generations, faces: u64, images: u64, state: impl Fn(u64) -> assets::Fate) -> bool {
        self.raced
            || self.faces.is_some_and(|n| n != faces)
            || self.images.is_some_and(|n| n != images)
            || (self.stores[1] != stores[1] && self.visible.iter().any(|(id, old)| state(*id) != *old))
    }
}

// Conservative video reuse counters. SceneCache decides which parts actually need work.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct SceneKey {
    document: u64,
    revision: u64,
    tree: u64,
    // Unions and fitted clothing, which only a scene asks for and no id names.
    made: [u64; 2],
}

impl SceneKey {
    fn new(doc: &Doc, made: [u64; 2]) -> Self {
        Self { document: doc.serial, revision: doc.version, tree: doc.tree_version, made }
    }
}

struct Composed {
    region: [u32; 4],
    loading: usize,
    /// A HUD image could still arrive when the passes ended.
    held: bool,
    fonts_pending: bool,
    missing_visible: Vec<Value>,
    hud_assets: assets::Status,
    omitted: usize,
    /// Rows for what the interface asks for and is not drawn with, and how many more there were.
    missing_ui: (Vec<Value>, usize),
}

struct Readback {
    buffers: Vec<wgpu::CommandBuffer>,
    id: egui::TextureId,
    row: u32,
    size: [u32; 2],
}

// A pixel region of the scaled picture, in the points the HUD is laid out in.
fn points(region: [u32; 4], scale: f32) -> Rect {
    let [x, y, w, h] = region.map(|v| v as f32 / scale);
    Rect::from_min_size(egui::pos2(x, y), egui::vec2(w, h))
}

// Clip only the final meshes. Layout, asset discovery and tessellation still see the whole screen.
fn clip_composition(jobs: &mut Vec<egui::epaint::ClippedPrimitive>, region: [u32; 4], size: [u32; 2], scale: f32) {
    if region == [0, 0, size[0], size[1]] {
        return;
    }
    // Keep a pixel around the readback for rounding fractional scales back to the scissor grid.
    let clip = points(region, scale).expand(1. / scale);
    jobs.retain_mut(|job| {
        if matches!(&job.primitive, egui::epaint::Primitive::Mesh(_)) {
            job.clip_rect = job.clip_rect.intersect(clip);
            return job.clip_rect.is_positive();
        }
        true
    });
}

/// The HUD's layout alone, with its rects. It asks for no image: only painting does.
fn laid_out(
    ctx: &egui::Context, gui: &mut kiu_gui2d::GuiRenderer, doc: &Doc, area: Rect, containers: &[Ref], time: Option<f64>,
) -> (egui::FullOutput, HashMap<Ref, Rect>) {
    let raw = egui::RawInput {
        screen_rect: Some(area),
        time,
        ..Default::default()
    };
    let output = ctx.run_pass(raw, |ctx| gui.prepare(ctx, area, 1., doc, containers));
    (output, gui.prepared_frame().absolute)
}

/// The asset images the picture's crop shows, in order.
fn crop_images(doc: &Doc, area: Rect, size: [u32; 2], spec: &Shot, absolute: &HashMap<Ref, Rect>) -> Vec<u64> {
    // A crop that cannot be resolved yet fails in `compose`.
    let region = crop(doc, area, spec, absolute, size).map_or(area, |region| points(region, spec.scale.unwrap_or(1.)));
    assets::shown_images(doc, absolute, region).into_keys().collect()
}

fn hud_wait(
    doc: &Doc, area: Rect, size: [u32; 2], spec: &Shot, absolute: &HashMap<Ref, Rect>,
    textures: &kiu_texture::TextureStore, pending: usize,
) -> Option<Vec<u64>> {
    if pending == 0 {
        return None;
    }
    let shown = crop_images(doc, area, size, spec, absolute);
    assets::held(doc, absolute, textures, pending, &shown).then_some(shown)
}

// Local uploads and font installation can finish without another store event.
fn local_pass(previous: Option<(usize, bool)>, pending: usize, fonts: bool, can_upload: impl FnOnce() -> bool) -> bool {
    (fonts && previous.is_none_or(|(_, installing)| !installing))
        || (pending > 0 && previous.is_none_or(|(count, _)| pending < count) && can_upload())
}

/// Passes on the images a picture shows when they are not the ones last told: another screen or
/// crop names its own before anything asks for them.
fn tell(last: &mut Vec<u64>, ids: Vec<u64>, sink: impl FnOnce(&[u64])) {
    if ids != *last {
        sink(&ids);
        *last = ids;
    }
}

// A moving camera often keeps the same visible assets. Only rewrite the changed suffix.
fn update_priorities(last: &mut Vec<u64>, ids: impl Iterator<Item = u64>) -> bool {
    let mut ids = ids.peekable();
    let prefix = last.iter().take_while(|&id| ids.next_if_eq(id).is_some()).count();
    if prefix == last.len() && ids.peek().is_none() {
        return false;
    }
    last.truncate(prefix);
    last.extend(ids);
    true
}

fn fitting<'a>(items: impl Iterator<Item = &'a scene::NeedItem>) -> usize {
    items.filter(|item| item.pixels > 0.0
        && matches!(item.need, scene::Need::Fit(_))
        && !matches!(item.state, scene::NeedState::Ready | scene::NeedState::Failed(_))
    ).count()
}

fn missing_sky(faces: &[String; 8], key: impl Fn(&str) -> Option<u64>) -> bool {
    faces.iter().zip(scene::DEFAULT_SKY).any(|(face, fallback)| {
        !face.is_empty() && key(face).or_else(|| key(fallback)).is_none()
    })
}

/// Assets arrive by the hundred, and each could rebuild the scene. While more are coming, building it
/// takes at most a fifth of the wait. `None` when it is time to, always before the wait ends.
fn rebuild_in(built: Option<(Instant, Duration)>, now: Instant, until: Instant) -> Option<Duration> {
    const LAST: Duration = Duration::from_millis(100);
    let (at, took) = built?;
    let rest = (at + (took * 4).min(Duration::from_millis(500))).checked_duration_since(now).filter(|d| !d.is_zero())?;
    (now + rest + LAST < until).then_some(rest)
}

fn request_scene(
    manifest: &mut scene::Manifest, doc: &Doc, source: &dyn scene::Sources,
) -> (scene::Progress, Option<Duration>) {
    // A mesh arrival can start a fit before the fitting generation changes.
    let progress = manifest.request(&doc.dom, source);
    (progress, manifest.ask_again_in())
}

// A failed visible request may still be promoted from a background attempt.
// Ask at display priority before concluding that its next try misses this frame.
fn retries_too_late<'a>(
    items: impl Iterator<Item = &'a scene::NeedItem>, mut waiting: usize, until: Instant,
    mut request: impl FnMut(AssetKey) -> AssetStatus,
) -> bool {
    let mut blocked = false;
    for item in items {
        match item.state {
            scene::NeedState::Ready | scene::NeedState::Failed(_) => continue,
            scene::NeedState::Retrying(_) => {}
            _ => return false,
        }
        let (kind, id) = match item.need {
            scene::Need::Mesh(id) => (AssetKind::Mesh, id),
            scene::Need::Texture(id) => (AssetKind::Texture, id),
            scene::Need::Union(id) => (AssetKind::Csg, id),
            _ => return false,
        };
        if id == 0 || id & kiu_texture::LOCAL_BIT != 0
            || !matches!(request(AssetKey { kind, id }), AssetStatus::Temporary { retry_at, .. } if retry_at >= until)
        {
            return false;
        }
        blocked = true;
        waiting = waiting.saturating_sub(item.users as usize);
    }
    // The scene can also have work that no retry above accounts for.
    blocked && waiting == 0
}

fn session_gui(cache: &std::path::Path, textures: &Arc<kiu_texture::TextureStore>) -> kiu_gui2d::GuiRenderer {
    let images = kiu_gui2d::ImageStore::new(cache.join("images"), Some(textures.clone()));
    kiu_gui2d::GuiRenderer::with_images(images)
}

struct DrawStats {
    awaiting: usize,
    coming: usize,
    sky_missing: bool,
    not_rendered: usize,
    drawn: usize,
    world_frames: usize,
    world_fonts_pending: bool,
    waited: Duration,
    scene_reused: bool,
    items_reused: usize,
}

struct Gpu {
    assets: std::sync::Weak<AssetRun>,
    manifest: Option<scene::Manifest>,
    prioritized: Vec<u64>,
    world: SceneRenderer,
    meshes: Arc<kiu_mesh::MeshStore>,
    textures: Arc<kiu_texture::TextureStore>,
    csg: Arc<kiu_csg::CsgStore>,
    bounds: HashMap<u64, (Vec3, Vec3)>,
    scene: scene::SceneCache,
    sky_missing: bool,
    playback: effects::Playback,
    params: kiu_render::SceneParams,
    gui: kiu_gui2d::GuiRenderer,
    ctx: egui::Context,
    painter: egui_wgpu::Renderer,
    target: Option<wgpu::Texture>,
    readback: Option<wgpu::Buffer>,
    wake: ready::Wake,
    previous: Option<SceneKey>,
    scene_reused: bool,
    items_reused: usize,
    frames: viewport::Frames,
    preferred: Vec<u64>,
    /// Of this capture: assets still on their way, time spent waiting for them, and ViewportFrames
    /// of world GUIs left undrawn.
    awaiting: usize,
    waited: Duration,
    world_frames: usize,
    world_fonts_pending: bool,
    // Drop all rendering resources on this worker before releasing its generation.
    generation: Arc<kiu_render::HeadlessGpu>,
}
impl Gpu {
    fn stats(&self) -> DrawStats {
        DrawStats {
            awaiting: self.awaiting,
            coming: self.frames.coming,
            sky_missing: self.sky_missing,
            not_rendered: self.frames.not_rendered,
            drawn: self.frames.drawn,
            world_frames: self.world_frames,
            world_fonts_pending: self.world_fonts_pending,
            waited: self.waited,
            scene_reused: self.scene_reused,
            items_reused: self.items_reused,
        }
    }

    fn in_cache(
        insets: [f32; 4], shared: Option<&kiu_engine::Shared>, stores: Option<&kiu_engine::assets::AssetStores>,
        cache: &std::path::Path, generation: Arc<kiu_render::HeadlessGpu>,
    ) -> Result<Self, kiu_render::GpuError> {
        let device = generation.device();
        let world = generation.new_renderer()?;
        let textures = stores.map(|s| s.textures.clone())
            .or_else(|| shared.map(|s| s.texture_store()))
            .unwrap_or_else(|| Arc::new(kiu_texture::TextureStore::new(cache.join("textures"))));
        generation.keep_textures_of(&textures);
        let meshes = stores.map(|s| s.meshes.clone())
            .or_else(|| shared.map(|s| s.mesh_store()))
            .unwrap_or_else(|| Arc::new(kiu_mesh::MeshStore::new(cache.join("meshes"))));
        let mut gui = session_gui(cache, &textures);
        let guis = kiu_render::world_gui::WorldGuis::with_images(device, gui.images().clone());
        gui.set_device_insets(insets);
        let csg = stores.map(|s| s.csg.clone())
            .or_else(|| shared.map(|s| s.csg_store()))
            .unwrap_or_else(|| Arc::new(kiu_csg::CsgStore::new(cache.join("csg"))));
        let ctx = egui::Context::default();
        let wake = ready::Wake::default();
        wake.attach(&meshes, &textures, &csg, gui.images());
        let mut scene = scene::SceneCache::new(scene::Pace::Exact);
        scene.set_world_guis(guis);
        Ok(Self {
            assets: Default::default(),
            manifest: None,
            prioritized: Vec::new(),
            world,
            meshes,
            csg,
            textures,
            bounds: HashMap::new(),
            scene,
            sky_missing: false,
            playback: effects::Playback::default(),
            params: Default::default(),
            gui,
            ctx,
            painter: egui_wgpu::Renderer::new(device, wgpu::TextureFormat::Rgba8Unorm, Default::default()),
            generation,
            target: None,
            readback: None,
            wake,
            previous: None,
            scene_reused: false,
            items_reused: 0,
            frames: Default::default(),
            preferred: Vec::new(),
            awaiting: 0,
            waited: Duration::ZERO,
            world_frames: 0,
            world_fonts_pending: false,
        })
    }

    fn begin(&mut self) {
        self.frames.begin();
        self.awaiting = 0;
        self.waited = Duration::ZERO;
        self.world_frames = 0;
    }

    fn generations(&self) -> Generations {
        [self.meshes.generation(), self.textures.generation(), self.csg.generation(), kiu_render::layered::generation()]
    }
    /// Hands the painter the textures an egui pass made or dropped.
    fn apply_textures(&mut self, output: &mut egui::FullOutput) {
        for (key, deltas) in &output.textures_delta.set {
            for delta in deltas.iter() {
                self.painter.update_texture(self.generation.device(), self.generation.queue(), *key, delta);
            }
        }
        for key in &output.textures_delta.free {
            self.painter.free_texture(key)
        }
        output.textures_delta.clear();
    }

    /// One egui pass: the world picture, when there is one, under the HUD.
    fn pass(
        &mut self, doc: &Doc, area: Rect, containers: &[Ref], world: Option<egui::TextureId>, time: Option<f64>,
    ) -> (egui::FullOutput, HashMap<Ref, Rect>) {
        let raw = egui::RawInput {
            screen_rect: Some(area),
            time,
            ..Default::default()
        };
        let mut absolute = HashMap::new();
        let mut output = self.ctx.run_pass(raw, |ctx| {
            let p = ctx.layer_painter(egui::LayerId::background());
            if let Some(id) = world {
                p.image(id, area, Rect::from_min_max(Pos2::ZERO, egui::pos2(1., 1.)), egui::Color32::WHITE);
                self.frames.paint_world(&p, area);
            }
            if !containers.is_empty() {
                absolute = self.gui.draw(ctx, &p, area, 1., doc, containers).absolute;
            }
        });
        self.apply_textures(&mut output);
        (output, absolute)
    }

    /// Draws the ViewportFrames of the layout just prepared. Returns whether a picture changed.
    fn viewports(&mut self, doc: &Doc, scale: f32, hud: bool) -> bool {
        let mut listed = if hud { self.gui.prepared_viewports(scale) } else { Vec::new() };
        self.frames.append_world(&mut listed);
        if listed.is_empty() && self.gui.viewport_textures.is_empty() {
            return false;
        }
        let host = viewport::Host {
            device: self.generation.device(),
            queue: self.generation.queue(),
            main: &mut self.world,
            meshes: &self.meshes,
            fits: self.scene.fits(),
            textures: &self.textures,
            csg: &self.csg,
            bounds: &mut self.bounds,
            painter: &mut self.painter,
        };
        self.frames.update(doc, &listed, host, &mut self.gui.viewport_textures)
    }

    /// The HUD before the world, so its images and ViewportFrames load while the world waits. It is
    /// laid out, the asset broker hears which images the picture shows, and only then painted:
    /// painting is what asks for them, and the engine keeps for the run a refusal it got before.
    fn prime(&mut self, doc: &Doc, area: Rect, size: [u32; 2], containers: &[Ref], spec: &Shot, time: Option<f64>) {
        let scale = spec.scale.unwrap_or(1.);
        self.ctx.set_pixels_per_point(scale);
        let ids = {
            let (mut output, absolute) = laid_out(&self.ctx, &mut self.gui, doc, area, containers, time);
            self.apply_textures(&mut output);
            crop_images(doc, area, size, spec, &absolute)
        };
        tell(&mut self.preferred, ids, |ids| {
            super::prefer_assets(ids);
            if !ids.is_empty() {
                super::observe_assets(doc, ids);
            }
        });
        self.pass(doc, area, containers, None, time);
        self.viewports(doc, scale, true);
    }

    fn wait_for_avatar(
        &mut self, shared: &kiu_engine::Shared, cam: &Camera, size: [u32; 2],
        load: &kiu_engine::AvatarLoad, patience: &ready::Patience,
    ) -> Duration {
        self.visible(shared.model.read().active(), cam, size);
        let start = Instant::now();
        if start >= patience.until() || load.settled() {
            return Duration::ZERO;
        }
        let manifest = self.manifest.as_mut().unwrap();
        let source = scene::Drawn {
            stores: scene::Stores { meshes: &self.meshes, textures: &self.textures, csg: &self.csg },
            fits: self.scene.fits(),
            world: &self.world,
        };
        // Subscribe before requesting so a completion during waiter startup is visible.
        std::thread::scope(|scope| {
            let wake = &self.wake;
            let mut waiting = false;
            wake.settle_with_retry(patience.clone(), || {
                if waiting && load.settled() {
                    return ((), false, None);
                }
                let (progress, retry) = request_scene(manifest, shared.model.read().active(), &source);
                if !waiting {
                    if progress.settled() || load.settled() {
                        ready::Wake::dressed(load, patience);
                        return ((), false, None);
                    }
                    let waiter = std::thread::Builder::new().name("play-appearance".into()).spawn_scoped(scope, move || {
                        ready::Wake::dressed(load, patience);
                        wake.signal();
                    });
                    if waiter.is_err() {
                        let remaining = patience.until().saturating_duration_since(Instant::now());
                        let delay = retry.unwrap_or(remaining).min(remaining);
                        load.wait_until(Instant::now() + delay);
                        return ((), false, None);
                    }
                    waiting = true;
                }
                ((), !load.settled(), retry)
            });
        });
        start.elapsed()
    }

    fn visible(&mut self, doc: &Doc, cam: &Camera, size: [u32; 2]) {
        let manifest = self.manifest.get_or_insert_with(|| scene::Manifest::open(doc));
        manifest.follow(doc);
        manifest.look(&doc.dom, cam, size);
        let ids = manifest.visible().filter_map(|item| item.need.asset().map(|(_, id)| id))
            .filter(|id| *id != 0 && *id & kiu_texture::LOCAL_BIT == 0);
        if update_priorities(&mut self.prioritized, ids) && !self.prioritized.is_empty() {
            super::prefer_assets(&self.prioritized);
            super::observe_assets(doc, &self.prioritized);
        }
    }

    fn world(
        &mut self, doc: &Doc, cam: &Camera, size: [u32; 2], time: Option<f64>, patience: impl Into<ready::Patience>,
        video: bool, mut changes: scene::Changes, effects: &effects::History,
    ) -> Value {
        let patience = patience.into();
        self.visible(doc, cam, size);
        let now = time.unwrap_or_default() as f32;
        self.params = scene::scene_params(&doc.dom);
        self.params.time = now;
        let marks = scene::Marks::default();
        let mut frame = scene::Frame {
            generation: doc.serial, playing: time.is_some(), camera: cam, size, params: &self.params,
            marks: &marks, step: Some(0.),
        };
        let stores = scene::Stores { meshes: &self.meshes, textures: &self.textures, csg: &self.csg };
        let mut gpu = scene::Gpu {
            renderer: &mut self.world, device: self.generation.device(), queue: self.generation.queue(),
        };
        let manifest = self.manifest.as_mut().unwrap();
        let key = SceneKey::new(doc, [self.csg.generation(), kiu_render::layered::generation()]);
        let mut unchanged = video && self.previous == Some(key);
        let scene = &mut self.scene;
        frame.step = Some(self.playback.advance(doc, time, effects, |r, call, age| scene.call_effect(r, call, age)));
        let mut built = None;
        let ((pending, outside_view, blocked), waited) = self.wake.settle_with_retry(patience.clone(), || {
            let source = scene::Drawn { stores, fits: scene.fits(), world: &*gpu.renderer };
            let (progress, retry) = request_scene(manifest, doc, &source);
            if progress.coming > 0 && let Some(rest) = rebuild_in(built, Instant::now(), patience.until()) {
                let visible = scene.waiting_visible();
                let pending = visible.max(progress.coming);
                let outside_view = scene.waiting().saturating_sub(visible);
                return ((pending, outside_view, false), true, Some(retry.map_or(rest, |retry| retry.min(rest))));
            }
            let started = Instant::now();
            let changed = scene.update(doc, &changes, &frame, stores, &mut gpu);
            scene.apply(stores, &mut gpu);
            built = Some((Instant::now(), started.elapsed()));
            let stats = scene.take_stats();
            unchanged &= !changed && stats.is_some_and(|s| s.full.is_none() && s.set_items_calls == 0);
            // Arrivals repaint this same frame. Never reapply edits or advance the effects twice.
            changes = scene::Changes::default();
            frame.step = Some(0.);
            let visible = scene.waiting_visible();
            let pending = visible.max(progress.coming);
            let outside_view = scene.waiting().saturating_sub(visible);
            let until = patience.until();
            let blocked = retry.is_some() && !scene.fonts_pending() && Instant::now() < until
                && self.assets.upgrade().is_some_and(|run| {
                    retries_too_late(manifest.visible(), visible, until, |key| run.request(key, Priority::Visible))
                });
            ((pending, outside_view, blocked), pending > 0 && !blocked, retry)
        });
        self.waited += waited;
        self.awaiting = if blocked { 0 } else { pending };
        self.scene_reused = unchanged;
        self.items_reused = if unchanged { scene.items().len() } else { 0 };
        self.previous = Some(key);
        let mut absent = manifest.missing();
        let plain = assets::plain_materials(&mut absent, super::has_account());
        if blocked {
            // Report the failure for this frame only. A later frame may retry.
            for item in &mut absent {
                if let scene::NeedState::Retrying(reason) = &item.state {
                    item.state = scene::NeedState::Failed(reason.clone());
                }
            }
        }
        self.sky_missing = scene.sky_pending() || absent.iter().any(|item| item.role == scene::Role::Sky)
            || missing_sky(&scene::sky_faces(&doc.dom), kiu_texture::content_key);
        self.world_fonts_pending = scene.fonts_pending() || absent.iter().any(|item| {
            matches!(item.need, scene::Need::Font(_)) && !matches!(item.state, scene::NeedState::Failed(_))
        });
        let meshes = absent.iter().filter(|item| {
            matches!(item.need, scene::Need::Mesh(_) | scene::Need::Union(_) | scene::Need::Fit(_))
        }).count();
        let mut missing = json!({
            "meshes": meshes, "textures": absent.len() - meshes,
            "loading": fitting(absent.iter()), "pending": self.awaiting,
            "outside_view": outside_view,
        });
        assets::missing_scene(doc, &absent, &mut missing, video);
        assets::note_plain(plain.iter().filter_map(|item| item.need.asset()).map(|(_, id)| id), &mut missing);
        missing
    }

    fn compose(
        &mut self,
        doc: &Doc,
        view: wgpu::TextureView,
        area: Rect,
        size: [u32; 2],
        containers: &[Ref],
        spec: &Shot,
        patience: impl Into<ready::Patience>,
        video_time: Option<f64>,
    ) -> Result<(Composed, Readback), String> {
        let patience = patience.into();
        let id = self.painter.register_native_texture(self.generation.device(), &view, wgpu::FilterMode::Linear);
        let scale = spec.scale.unwrap_or(1.);
        self.ctx.set_pixels_per_point(scale);
        let layers = !containers.is_empty() || self.frames.has_world();
        let mut watch: Option<HudWatch> = None;
        let mut painted = None;
        let (_, waited) = self.wake.clone().settle(patience.clone(), || {
            let stores = self.generations();
            let faces = kiu_gui2d::measure::face_generation();
            let images = self.gui.images().generation();
            if let Some(last) = &mut watch
                && !last.changed(stores, faces, images, |id| assets::texture_fate(&self.textures, id))
            {
                let changed = self.frames.coming > 0 && last.stores != stores
                    && self.viewports(doc, scale, !containers.is_empty());
                last.stores = stores;
                if !changed {
                    return ((), last.images.is_some() || last.faces.is_some() || self.frames.coming > 0);
                }
            }
            // Release the old shapes and layout before painting another full HUD.
            drop(painted.take());
            let mut refresh = layers;
            let mut previous = None;
            loop {
                let (output, absolute) = self.pass(doc, area, containers, Some(id), video_time);
                // A ViewportFrame drawn now is composited by the next pass.
                if std::mem::take(&mut refresh) && self.viewports(doc, scale, !containers.is_empty()) {
                    continue;
                }
                let pending = if !containers.is_empty() && self.gui.layer_images_pending() { self.gui.pending_images() } else { 0 };
                let fonts_pending = !containers.is_empty() && self.gui.fonts_pending();
                let shown = hud_wait(doc, area, size, spec, &absolute, &self.textures, pending);
                let again = local_pass(previous, pending, fonts_pending, || {
                    shown.as_ref().is_some_and(|ids| ids.iter().any(|&key| {
                        matches!(self.textures.get(key), Some(kiu_texture::TextureState::Ready(_)))
                    }))
                });
                if Instant::now() < patience.until() && again {
                    previous = Some((pending, fonts_pending));
                    continue;
                }
                let held = shown.is_some();
                let due = held || fonts_pending || self.frames.coming > 0;
                if due {
                    let visible = shown.unwrap_or_default().into_iter()
                        .map(|key| (key, assets::texture_fate(&self.textures, key))).collect();
                    // A texture could have changed between painting and reading its state.
                    let raced = held && self.textures.generation() != stores[1];
                    watch = Some(HudWatch {
                        stores, faces: fonts_pending.then_some(faces), images: held.then_some(images), visible, raced,
                    });
                }
                painted = Some((output, absolute, pending, fonts_pending, held));
                break ((), due);
            }
        });
        self.waited += waited;
        let (output, absolute, pending, fonts_pending, held) = painted.expect("the first probe paints the HUD");
        let region = crop(doc, area, spec, &absolute, size);
        let region = match region {
            Ok(r) => r,
            Err(e) => {
                self.painter.free_texture(&id);
                return Err(e);
            }
        };
        let mut jobs = self.ctx.tessellate(output.shapes, scale);
        clip_composition(&mut jobs, region, size, scale);
        let (missing_visible, omitted, hud_assets) = if containers.is_empty() || self.gui.shown_images().is_empty() {
            (Vec::new(), 0, assets::Status::default())
        } else {
            let shown = assets::painted_images(doc, &absolute, points(region, scale), self.gui.shown_images());
            assets::missing_visible(doc, &shown, &self.textures)
        };
        let d = self.generation.device();
        let q = self.generation.queue();
        let [x, y, w, h] = region;
        let screen = egui_wgpu::ScreenDescriptor {
            size_in_pixels: size,
            pixels_per_point: scale,
        };
        let mut enc = d.create_command_encoder(&Default::default());
        let mut buffers = self.painter.update_buffers(d, q, &mut enc, &jobs, &screen);
        if self.target.as_ref().is_none_or(|t| [t.width(), t.height()] != size) {
            self.target = Some(d.create_texture(&wgpu::TextureDescriptor {
                label: Some("game viewport"),
                size: wgpu::Extent3d {
                    width: size[0],
                    height: size[1],
                    depth_or_array_layers: 1,
                },
                mip_level_count: 1,
                sample_count: 1,
                dimension: wgpu::TextureDimension::D2,
                format: wgpu::TextureFormat::Rgba8Unorm,
                usage: wgpu::TextureUsages::COPY_SRC | wgpu::TextureUsages::RENDER_ATTACHMENT,
                view_formats: &[],
            }));
        }
        let target = self.target.as_ref().unwrap();
        let color = target.create_view(&Default::default());
        {
            let mut pass = enc
                .begin_render_pass(&wgpu::RenderPassDescriptor {
                    color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                        view: &color,
                        depth_slice: None,
                        resolve_target: None,
                        ops: wgpu::Operations {
                            load: wgpu::LoadOp::Clear(wgpu::Color::BLACK),
                            store: wgpu::StoreOp::Store,
                        },
                    })],
                    ..Default::default()
                })
                .forget_lifetime();
            self.painter.render(&mut pass, &jobs, &screen);
        }
        let row = (w * 4).next_multiple_of(wgpu::COPY_BYTES_PER_ROW_ALIGNMENT);
        let bytes = u64::from(row) * u64::from(h);
        if self.readback.as_ref().is_none_or(|b| b.size() < bytes) {
            self.readback = Some(d.create_buffer(&wgpu::BufferDescriptor {
                label: Some("viewport readback"),
                size: bytes,
                usage: wgpu::BufferUsages::COPY_DST | wgpu::BufferUsages::MAP_READ,
                mapped_at_creation: false,
            }));
        }
        let buffer = self.readback.as_ref().unwrap();
        enc.copy_texture_to_buffer(
            wgpu::TexelCopyTextureInfo {
                origin: wgpu::Origin3d { x, y, z: 0 },
                ..target.as_image_copy()
            },
            wgpu::TexelCopyBufferInfo {
                buffer,
                layout: wgpu::TexelCopyBufferLayout {
                    offset: 0,
                    bytes_per_row: Some(row),
                    rows_per_image: None,
                },
            },
            wgpu::Extent3d {
                width: w,
                height: h,
                depth_or_array_layers: 1,
            },
        );
        buffers.push(enc.finish());
        let composed = Composed {
            region, loading: pending, held, fonts_pending, missing_visible, omitted, hud_assets, missing_ui: Default::default(),
        };
        Ok((composed, Readback { buffers, id, row, size: [w, h] }))
    }

    /// What the interface asks for and this picture is not drawn with, on the screen and on the GUIs of the world.
    /// `region`: the pixels the picture is cut to.
    fn missing_ui(
        &self, doc: &Doc, containers: &[Ref], area: Rect, device: [f32; 4], region: [u32; 4], scale: f32,
    ) -> (Vec<Value>, usize) {
        let mut undrawn = if containers.is_empty() {
            Vec::new()
        } else {
            let insets = kiu_gui2d::GuiInsets { top: kiu_gui2d::TOPBAR_INSET, device };
            self.gui.undrawn(doc, containers, [area.width(), area.height()], insets, Some(points(region, scale)))
        };
        // The screen is asked in its points, and the world in the pixels of the picture.
        undrawn.extend(self.scene.undrawn_guis(doc, Some(points(region, 1.))));
        assets::missing_ui(doc, undrawn, |id| assets::texture_fate(&self.textures, id))
    }

    fn read_pixels(
        &mut self, read: Readback, pixels: &mut Vec<u8>, before_wait: impl FnOnce(&Self) -> Instant,
    ) -> Result<(), String> {
        let Readback { buffers, id, row, size: [w, h] } = read;
        let bytes = u64::from(row) * u64::from(h);
        let buffer = self.readback.as_ref().unwrap();
        if self.generation.is_lost() {
            return Err(kiu_render::GpuError::Lost.to_string());
        }
        let submission = self.generation.queue().submit(buffers);
        self.painter.free_texture(&id);
        let slice = buffer.slice(..bytes);
        let (tx, rx) = std::sync::mpsc::channel();
        slice.map_async(wgpu::MapMode::Read, move |result| {
            let _ = tx.send(result);
        });
        let deadline = before_wait(self);
        self.generation.device().poll(wgpu::PollType::Wait {
            submission_index: Some(submission),
            timeout: Some(deadline.saturating_duration_since(Instant::now())),
        })
        .map_err(|e| format!("GPU timeout: {e:?}"))?;
        rx.recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .map_err(|e| e.to_string())?
            .map_err(|e| e.to_string())?;
        pixels.clear();
        pixels.reserve_exact((w * h * 4) as usize);
        {
            let mapped = slice.get_mapped_range().map_err(|e| e.to_string())?;
            if row == w * 4 {
                pixels.extend_from_slice(&mapped);
            } else {
                for line in mapped.chunks_exact(row as usize) {
                    pixels.extend_from_slice(&line[..(w * 4) as usize]);
                }
            }
        }
        buffer.unmap();
        if self.generation.is_lost() {
            return Err(kiu_render::GpuError::Lost.to_string());
        }
        Ok(())
    }
}

fn crop(doc: &Doc, area: Rect, spec: &Shot, absolute: &HashMap<Ref, Rect>, size: [u32; 2]) -> Result<[u32; 4], String> {
    let rect = if let Some(name) = &spec.element {
        let suffix = format!(".{name}");
        // A name can itself contain dots. Reject unrelated leaves before allocating a full path.
        let tail = name.rsplit('.').next().unwrap();
        let mut matches = absolute.iter().filter(|(r, b)| {
            b.intersects(area) && doc.get(**r).is_some_and(|node| node.name.ends_with(tail))
                && doc.full_name(**r).ends_with(&suffix)
        });
        let (_, rect) = matches.next().ok_or_else(|| format!("no visible UI element {name:?}"))?;
        if matches.next().is_some() {
            return Err(format!("ambiguous element {name:?}; use a longer path"));
        }
        rect.intersect(area)
    } else if let Some([x, y, w, h]) = spec.region {
        let rect = Rect::from_min_size(egui::pos2(x as f32, y as f32), egui::vec2(w as f32, h as f32));
        if !area.contains_rect(rect) {
            return Err("region outside viewport".into());
        }
        rect
    } else {
        return Ok([0, 0, size[0], size[1]]);
    };
    let scale = spec.scale.unwrap_or(1.);
    let x = (rect.left() * scale).floor() as u32;
    let y = (rect.top() * scale).floor() as u32;
    let w = ((rect.right() * scale).ceil() as u32).min(size[0]).saturating_sub(x);
    let h = ((rect.bottom() * scale).ceil() as u32).min(size[1]).saturating_sub(y);
    if w == 0 || h == 0 {
        return Err("capture region is empty".into());
    }
    Ok([x, y, w, h])
}

#[cfg(test)]
const MAX_BUILDS: usize = 4;

#[cfg(test)]
#[derive(Default)]
struct BuildPass {
    initial: Option<usize>,
    arrived: bool,
}

#[cfg(test)]
impl BuildPass {
    fn sample(&mut self, here: usize) {
        self.arrived = here > *self.initial.get_or_insert(here);
    }

    fn rebuild(&self, builds: usize, fitted: bool) -> bool {
        // Only the first pass can miss an arrival between the build and the first sample.
        builds < MAX_BUILDS && (fitted || self.arrived || builds == 1 && self.initial.unwrap_or(0) > 0)
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn arrivals_share_one_rebuild_of_the_scene_and_the_last_one_never_waits_for_the_end() {
        let ms = Duration::from_millis;
        let start = Instant::now();
        let late = start + ms(10_000);
        assert_eq!(rebuild_in(None, start, late), None, "nothing is built yet");
        assert_eq!(rebuild_in(Some((start, ms(10))), start + ms(15), late), Some(ms(25)));
        assert_eq!(rebuild_in(Some((start, ms(10))), start + ms(40), late), None);
        assert_eq!(rebuild_in(Some((start, ms(900))), start, late), Some(ms(500)), "a heavy scene still shows progress");
        // The picture is taken with what is here: the wait must not end on an older scene.
        assert_eq!(rebuild_in(Some((start, ms(100))), start, start + ms(450)), None);
    }

    #[test]
    fn a_picture_takes_no_time_from_the_other_steps_and_leaves_some_to_be_drawn() {
        let soft = Instant::now() + Duration::from_secs(2);
        let deadline = soft + Duration::from_secs(43);
        assert_eq!(Allowance::default().reach(soft, deadline), (soft, deadline), "the run's own limit is a promise");
        let allowance = Allowance::new(Duration::from_secs(90));
        let (hard, end) = allowance.reach(soft, deadline);
        assert_eq!((hard - soft, end - deadline), (Duration::from_secs(75), Duration::from_secs(90)));
        allowance.spend(Duration::from_secs(80));
        assert_eq!(allowance.reach(soft, deadline).0, soft);
    }

    #[test]
    fn a_picture_that_waits_for_the_avatar_and_its_clothes_pays_for_both_once() {
        let zero = Instant::now();
        let at = |ms| zero + Duration::from_millis(ms);
        // The run ends at 45 s. Times in ms: the picture, its avatar and its clothes.
        let paid = |shot, avatar, clothes, asked: Option<Duration>| {
            let (deadline, allowance) = (at(45_000), Allowance::new(Duration::from_secs(90)));
            let soft = asset_cutoff(at(shot), deadline, asked, None, None);
            let (hard, end) = allowance.reach(soft, deadline);
            let patience = ready::Patience::new(soft, hard, || 0).ending(end);
            patience.waited_until(at(avatar));
            let spent = if asked.is_some() { Duration::ZERO } else { Duration::from_millis(avatar - shot) };
            patience.postpone(|until| postponed(until, spent, deadline));
            patience.waited_until(at(clothes));
            allowance.spend(patience.late());
            allowance.used().as_millis()
        };
        assert_eq!(paid(5000, 26_800, 50_000, None), 20_000 + 21_400);
        // Close to the end of the run the second limit is before the avatar came.
        assert_eq!(paid(40_000, 48_000, 50_000, None), 50_000 - 41_800);
        // An asked wait is one limit for both.
        assert_eq!(paid(5000, 26_800, 50_000, Some(Duration::from_secs(5))), 50_000 - 10_000);
        assert_eq!(paid(5000, 6000, 7000, None), 0);
    }

    #[test]
    fn a_picture_whose_gpu_opened_slowly_leaves_the_run_its_own_time() {
        let secs = Duration::from_secs;
        // A picture of 42 s that ends 1 s after the time of the run: is it lost, does the run go on, what was paid.
        let ended = |more, opening, late| {
            let past = Instant::now() - secs(1);
            let mut session = Session::new(PathBuf::from("unused"), [1280, 720], [0.; 4], past);
            session.allowance = Allowance::new(more);
            session.allowance.pay(secs(42), opening, late);
            let lost = session.expired();
            // The run asks the same of its own clock before it calls the step done.
            (lost, session.deadline() > Instant::now(), session.allowance.used())
        };
        assert_eq!(ended(secs(90), secs(29), Duration::ZERO), (false, true, secs(29)));
        assert_eq!(ended(secs(90), secs(29), secs(20)), (false, true, secs(42)), "no moment is paid twice");
        assert_eq!(ended(secs(30), secs(41), Duration::ZERO), (false, true, secs(30)), "never past the allowance");
        let (lost, goes_on, used) = ended(Duration::ZERO, secs(29), Duration::ZERO);
        assert_eq!((lost, goes_on, used), (true, false, Duration::ZERO), "an explicit real_seconds is a promise");
        let (lost, goes_on, _) = ended(secs(90), Duration::ZERO, Duration::ZERO);
        assert_eq!((lost, goes_on), (false, false), "a run that used its own time still ends");
    }

    use super::*;

    #[test]
    fn scene_priorities_keep_order_and_duplicates_across_frames() {
        let mut last = Vec::with_capacity(4);
        let storage = last.as_ptr();
        let frames: &[&[u64]] = &[&[], &[7, 4, 4], &[7, 4, 4], &[7, 4, 4, 9], &[7, 9, 4, 4], &[7], &[9], &[], &[7]];
        for &ids in frames {
            let changed = last.as_slice() != ids;
            assert_eq!(update_priorities(&mut last, ids.iter().copied()), changed);
            assert_eq!(last.as_slice(), ids);
            assert_eq!(last.as_ptr(), storage);
        }
    }

    #[test]
    fn sky_faces_need_a_local_file_or_a_resolvable_fallback() {
        let mut faces = <[String; 8]>::default();
        assert!(!missing_sky(&faces, |_| None));
        faces[0] = "rbxasset://sky/absent.png".into();
        assert!(missing_sky(&faces, |_| None));
        assert!(!missing_sky(&faces, |path| (path == scene::DEFAULT_SKY[0]).then_some(1)));
        assert!(!missing_sky(&faces, |path| (path == faces[0]).then_some(2)));
        faces[1] = "rbxasset://sky/also-absent.png".into();
        assert!(missing_sky(&faces, |path| (path == faces[0]).then_some(2)));
    }

    #[test]
    fn only_stop_when_every_visible_retry_misses_the_frame() {
        use scene::{Need, NeedItem, NeedState, Role};
        let until = Instant::now() + Duration::from_secs(5);
        let doc = Doc::new(kiu_core::io::new_place(false));
        let mut item = NeedItem {
            need: Need::Mesh(17), role: Role::Part, content: None, owner: doc.root(),
            users: 1, pixels: 20., from: Vec::new(), state: NeedState::Retrying("busy".into()),
        };
        let late = |key: AssetKey| {
            assert_eq!(key, AssetKey { kind: AssetKind::Mesh, id: 17 });
            AssetStatus::Temporary { status: 429, retry_at: until }
        };
        assert!(retries_too_late([&item].into_iter(), 1, until, late));
        assert!(!retries_too_late([&item].into_iter(), 2, until, late));
        assert!(!retries_too_late([&item].into_iter(), 1, until + Duration::from_secs(1), late));
        assert!(!retries_too_late([&item].into_iter(), 1, until, |_| AssetStatus::Pending));
        let blocked = item.clone();
        item.need = Need::Texture(18);
        item.state = NeedState::Requested;
        assert!(!retries_too_late([&blocked, &item].into_iter(), 1, until, late));
        item.state = NeedState::Ready;
        assert!(retries_too_late([&item, &blocked].into_iter(), 1, until, late));
        assert!(!retries_too_late([&item].into_iter(), 0, until, late));
    }

    #[test]
    fn the_visible_manifest_retries_even_if_no_generation_changes() {
        use scene::{Extra, Need, NeedItem, NeedState, Role, Sources};
        use std::cell::Cell;

        struct Late(Cell<bool>);
        impl Sources for Late {
            fn generation(&self) -> Option<u64> { Some(0) }
            fn state(&self, item: &NeedItem) -> NeedState {
                if item.need == Need::Mesh(17) && !self.0.get() {
                    NeedState::Retrying("busy".into())
                } else {
                    NeedState::Ready
                }
            }
            fn ask(&self, item: &NeedItem, _: Option<&[u8]>) -> NeedState { self.state(item) }
            fn extent(&self, _: u64) -> Option<(Vec3, Vec3)> { None }
            fn pack(&self, _: u64) -> Option<kiu_texture::TexturePack> { None }
            fn fit(&self, _: &kiu_core::WeakDom, _: Ref) -> NeedState { NeedState::Ready }
        }

        let doc = Doc::new(kiu_core::io::new_place(false));
        let mut manifest = scene::Manifest::open(&doc);
        manifest.set(Role::Clothing, [Extra {
            need: Need::Mesh(17), owner: doc.service("Workspace").unwrap(), pixels: 50.,
            content: None, state: NeedState::Unasked,
        }]);
        manifest.look(&doc.dom, &Camera::default(), [320, 240]);
        let late = Late(Cell::new(false));
        let wake = ready::Wake::default();
        let mut calls = 0;
        let (done, _) = wake.settle_with_retry(Instant::now() + Duration::from_secs(5), || {
            let (progress, retry) = request_scene(&mut manifest, &doc, &late);
            calls += 1;
            if !late.0.replace(true) {
                assert!(!progress.settled());
                assert!(retry.is_some());
            }
            (progress.settled(), !progress.settled(), retry)
        });
        assert!(done);
        assert_eq!(calls, 2);
    }

    // Reference policies for the original skin, upload and retry regression cases.
    fn bones_read(video: bool, posed: Option<(u64, u64)>, tree: (u64, u64)) -> kiu_core::tree_log::TreeRead<'static> {
        if video && posed == Some(tree) {
            kiu_core::tree_log::TreeRead::Unchanged
        } else {
            kiu_core::tree_log::TreeRead::Lapsed
        }
    }

    fn pose_skins(world: &mut SceneRenderer, queue: &wgpu::Queue, doc: &Doc, posed: &mut Option<(u64, u64)>, video: bool) -> bool {
        let tree = (doc.serial, doc.tree_version);
        let read = bones_read(video, *posed, tree);
        *posed = Some(tree);
        world.update_skins(&doc.dom, queue, read, doc.version, |_| true)
    }

    fn changed_items(old: &[kiu_render::DrawItem], new: &[kiu_render::DrawItem]) -> Option<Vec<usize>> {
        if old.len() != new.len() || old.is_empty() {
            return None;
        }
        let mut changed = Vec::new();
        for (index, (a, b)) in old.iter().zip(new).enumerate() {
            if a != b {
                changed.push(index);
                if changed.len() > old.len() / 4 {
                    return None;
                }
            }
        }
        Some(changed)
    }

    #[test]
    fn wait_budget_is_strict_and_does_not_change_the_clock() {
        for (value, ms) in [(json!(false), None), (json!(true), Some(30000)),
                            (json!(30), Some(30000)), (json!(0.125), Some(125))] {
            let mut shot = json!({"wait_assets":value, "video":true, "fps":60, "duration":1});
            let schedule = video::Schedule::parse(&mut shot, &json!({})).unwrap().unwrap();
            assert_eq!(Shot::parse(&shot).unwrap().wait_assets, ms.map(Duration::from_millis));
            assert_eq!(schedule.deadline(123, 0), 123);
            assert_eq!(schedule.deadline(123, schedule.count), 183);
        }
        for bad in [json!(null), json!(-1), json!(0), json!(30.001), json!("5"), json!([])] {
            assert!(Shot::parse(&json!({"wait_assets":bad})).is_err());
        }
    }

    #[test]
    fn first_video_frame_and_cost_exclude_surrounding_pngs() {
        let ready = json!({"ui_pending":0, "fonts_pending":false, "sky_missing":false, "assets_pending":0,
            "missing":{"textures":0, "meshes":0, "pending":0, "loading":0}});
        let mut a = ready.clone();
        a["video_index"] = json!(1);
        a["ms"] = json!({"scene":90,"draw_read":20,"png":10,"total":120});
        let mut b = a.clone();
        b["video_index"] = json!(2);
        b["scene_reused"] = json!(true);
        b["items_reused"] = json!(20);
        b["ms"] = json!({"scene":6,"draw_read":4,"png":2,"total":12});
        let mut report = json!({"video_requested":2,"captures":[ready,a,b,ready]});
        summarize(&mut report);
        assert_eq!(report["first_frame_complete"], true);
        let costs = &report["video_cost_ms"];
        assert_eq!(costs["frames"], 2);
        assert_eq!(costs["scene"], 96);
        assert_eq!(costs["draw_read"], 24);
        assert_eq!(costs["png"], 12);
        assert_eq!(costs["scene_reused_frames"], 1);
        assert_eq!(costs["items_reused"], 20);
        assert_eq!(costs["mean_after_first"]["scene"], 6.);
        for (key, value) in [("assets_pending", json!(1)), ("ui_pending", json!(1)), ("sky_missing", json!(true)),
                             ("fonts_pending", json!(true)), ("missing", json!({"textures":1}))] {
            let mut affected = report.clone();
            affected["captures"][1][key] = value;
            summarize(&mut affected);
            assert_eq!(affected["first_frame_complete"], false);
        }
        report["captures"] = json!([ready]);
        summarize(&mut report);
        assert_eq!(report["first_frame_complete"], false);
        assert!(report["video_cost_ms"].get("mean_after_first").is_none());
    }

    #[test]
    fn only_the_first_valid_attempt_consumes_live_edits() {
        crate::play::seal_test_engine();
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let ws = doc.service("Workspace").unwrap();
        let piece = doc.create("Part", ws);
        let shared = crate::play::shared(doc, None, true);
        let input = Input::Play(Arc::downgrade(&shared), Arc::default());
        let mut scene = scene::SceneCache::new(scene::Pace::Exact);
        let reader = driver::ModelAccess::default();
        let shot = Shot { from: Some([0., 0., 7.]), at: Some([0., 0., 0.]), ..Default::default() };
        shared.model.write().active_mut().set_prop(piece, "Transparency", Some(Variant::Float32(0.5)));
        input.freeze(&mut scene, &reader).unwrap();
        let frame = |hud, drain| input.frame(&shot, 1., hud, drain).map(|(_, _, _, changes)| changes.dirty);
        assert!(frame(true, true).is_err());
        assert!(frame(false, false).unwrap().is_empty());
        assert!(frame(false, true).unwrap().contains(&piece));
        assert!(frame(false, true).unwrap().is_empty());
        assert!(!reader.close_while_reading());
        shared.model.write().active_mut().set_prop(piece, "Transparency", Some(Variant::Float32(0.75)));
        let retry = input.clone();
        retry.freeze(&mut scene, &reader).unwrap();
        let (same, _, _, edits) = retry.frame(&shot, 1., false, true).unwrap();
        assert!(edits.dirty.is_empty());
        assert_eq!(same.get_prop(piece, "Transparency"), Some(Variant::Float32(0.5)));
        let next = Input::Play(Arc::downgrade(&shared), Arc::default());
        assert!(next.freeze(&mut scene, &reader).is_err());
        next.freeze(&mut scene, &driver::ModelAccess::default()).unwrap();
        let (new, _, _, edits) = next.frame(&shot, 1., false, true).unwrap();
        assert!(edits.dirty.contains(&piece));
        assert_eq!(new.get_prop(piece, "Transparency"), Some(Variant::Float32(0.75)));
    }

    #[test]
    fn cache_requires_the_same_document_revision_and_made_assets() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let key = SceneKey::new(&doc, [0; 2]);
        assert_eq!(key, SceneKey::new(&doc, [0; 2]));
        for i in 0..2 {
            let mut made = [0; 2];
            made[i] = 1;
            assert_ne!(key, SceneKey::new(&doc, made));
        }
        let ws = doc.service("Workspace").unwrap();
        let part = doc.create("Part", ws);
        let inserted = SceneKey::new(&doc, [0; 2]);
        assert_ne!(key, inserted);
        doc.set_prop(part, "Transparency", Some(Variant::Float32(0.5)));
        assert_ne!(inserted, SceneKey::new(&doc, [0; 2]));
        assert_ne!(key, SceneKey::new(&Doc::new(kiu_core::io::new_place(true)), [0; 2]));
    }

    #[test]
    fn a_capture_reports_refused_hud_images_and_undrawn_viewport_frames() {
        let ready = json!({"ui_pending":0, "fonts_pending":false, "sky_missing":false, "assets_pending":0,
            "missing":{"textures":0, "meshes":0, "pending":0, "loading":0}});
        assert!(complete(&ready));
        let mut refused = ready.clone();
        refused["missing_visible"] = json!([]);
        assert!(complete(&refused));
        refused["missing_visible"] = json!([{"id":7, "where":"PlayerGui.Hud.Icon", "reason":"http_403"}]);
        assert!(!complete(&refused));
        let mut lost = ready.clone();
        lost["missing"] = json!({"textures":2, "meshes":0, "pending":0, "loading":0, "lost":2, "reasons":{"outside":2}});
        assert!(!complete(&lost));
        // An undrawn ViewportFrame is the engine's gap, not a missing asset.
        let mut undrawn = ready.clone();
        undrawn["viewport_frames_not_rendered"] = json!(2);
        assert!(complete(&undrawn));
        let mut told = ready.clone();
        told["missing_ui"] = json!([{"kind":"font", "asked":"rbxassetid://7 400", "screen":"Hud", "where":"Hud.Title", "reason":"http 403"}]);
        assert!(complete(&told));
        assert_eq!(unrendered(&json!({"captures":[ready, undrawn, {"viewport_frames_not_rendered":1}]})), 2);
        assert_eq!(unrendered(&json!({"captures":[]})), 0);
        assert_eq!(unrendered(&Value::Null), 0);
    }

    #[test]
    fn element_crops_keep_dotted_names_and_reject_ambiguous_paths() {
        use kiu_core::InstanceBuilder;
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let hud = doc.create("ScreenGui", doc.service("StarterGui").unwrap());
        let add = |doc: &mut Doc, parent, name: &str| {
            doc.insert_builder(InstanceBuilder::new("Frame").with_name(name), parent)
        };
        let dotted = add(&mut doc, hud, "Shop.Buy");
        let different = add(&mut doc, hud, "Shop.ReBuy");
        let shop = add(&mut doc, hud, "Shop");
        let nested = add(&mut doc, shop, "Buy");
        let area = Rect::from_min_size(Pos2::ZERO, Vec2::new(640., 360.));
        let button = Rect::from_min_size(egui::pos2(3., 5.), Vec2::new(30., 20.));
        let mut layout = HashMap::from([(dotted, button), (different, area), (shop, area)]);
        let shot = Shot::parse(&json!({"element":"Shop.Buy"})).unwrap();
        assert_eq!(crop(&doc, area, &shot, &layout, [640, 360]).unwrap(), [3, 5, 30, 20]);
        layout.insert(nested, button);
        assert!(crop(&doc, area, &shot, &layout, [640, 360]).unwrap_err().contains("ambiguous"));
    }

    #[test]
    fn a_scaled_region_is_read_in_layout_points() {
        assert_eq!(points([0, 0, 640, 360], 1.), Rect::from_min_size(Pos2::ZERO, Vec2::new(640., 360.)));
        assert_eq!(points([100, 50, 200, 80], 2.), Rect::from_min_size(egui::pos2(50., 25.), Vec2::new(100., 40.)));
        assert_eq!(points([10, 20, 30, 40], 0.5), Rect::from_min_size(egui::pos2(20., 40.), Vec2::new(60., 80.)));
    }

    #[test]
    fn cropped_composition_keeps_every_read_pixel_and_the_original_layer_order() {
        use egui::epaint::{ClippedPrimitive, Primitive};
        let mesh = |clip_rect| ClippedPrimitive { clip_rect, primitive: Primitive::Mesh(Default::default()) };
        let size = [320, 240];
        for scale in [0.1, 0.75, 1., 1.33, 2.] {
            let screen = points([0, 0, 320, 240], scale);
            let panel = points([102, 80, 6, 10], scale);
            let outside = points([10, 5, 20, 30], scale);
            let mut jobs = vec![mesh(screen), mesh(outside), mesh(panel)];
            clip_composition(&mut jobs, [0, 0, 320, 240], size, scale);
            assert_eq!(jobs.len(), 3);
            assert_eq!(jobs[0].clip_rect, screen);
            let region = [101, 79, 9, 13];
            clip_composition(&mut jobs, region, size, scale);
            assert_eq!(jobs.len(), 2);
            let background = jobs[0].clip_rect;
            assert!(background.contains_rect(points(region, scale)));
            assert!(background.width() * scale < 12.);
            assert_eq!(jobs[1].clip_rect, panel);
        }
    }

    // The images a capture's crop shows, from the layout alone: nothing may have asked for one yet.
    fn named(ctx: &egui::Context, hud: &mut kiu_gui2d::GuiRenderer, doc: &Doc, container: Ref, spec: &Shot) -> Vec<u64> {
        let area = Rect::from_min_size(Pos2::ZERO, Vec2::new(640., 360.));
        let (_, absolute) = laid_out(ctx, hud, doc, area, &[container], None);
        assert_eq!(hud.pending_images(), 0);
        assert!(!hud.layer_images_pending());
        crop_images(doc, area, [640, 360], spec, &absolute)
    }

    #[test]
    fn a_capture_names_its_images_before_anything_asks_for_them() {
        use kiu_core::InstanceBuilder;
        let size = |w: i32, h: i32| Variant::UDim2(rbx_types::UDim2::new(rbx_types::UDim::new(0., w), rbx_types::UDim::new(0., h)));
        let image = |id: u64| Variant::Content(rbx_types::Content::from_uri(format!("rbxassetid://{id}")));
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let players = doc.service("Players").unwrap();
        let player = doc.create("Player", players);
        let container = doc.create("PlayerGui", player);
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), container);
        let mut screen = |name: &str, id: u64, shown: bool| {
            let frame = InstanceBuilder::new("Frame").with_name(name).with_property("Size", size(200, 200))
                .with_property("Visible", Variant::Bool(shown));
            let frame = doc.insert_builder(frame, gui);
            let icon = InstanceBuilder::new("ImageLabel").with_name("Icon").with_property("Size", size(64, 64))
                .with_property("ImageContent", image(id));
            doc.insert_builder(icon, frame);
            frame
        };
        let home = screen("Home", 11, true);
        let shop = screen("Shop", 22, false);
        assert_eq!(assets::hud_images(&doc, container), [11]);
        let cache = std::env::temp_dir().join(format!("sw-hud-{}", std::process::id()));
        let mut hud = kiu_gui2d::GuiRenderer::new(cache);
        let ctx = egui::Context::default();
        let whole = Shot::default();
        let mut last = Vec::new();
        let mut told: Vec<Vec<u64>> = Vec::new();
        tell(&mut last, named(&ctx, &mut hud, &doc, container, &whole), |ids| told.push(ids.to_vec()));
        assert_eq!(told, [vec![11]]);
        tell(&mut last, named(&ctx, &mut hud, &doc, container, &whole), |ids| told.push(ids.to_vec()));
        assert_eq!(told.len(), 1);
        doc.set_prop(home, "Visible", Some(Variant::Bool(false)));
        doc.set_prop(shop, "Visible", Some(Variant::Bool(true)));
        assert_eq!(assets::hud_images(&doc, container), [22]);
        tell(&mut last, named(&ctx, &mut hud, &doc, container, &whole), |ids| told.push(ids.to_vec()));
        assert_eq!(told, [vec![11], vec![22]]);
        let corner = Shot::parse(&json!({"region":[400, 250, 100, 100]})).unwrap();
        assert!(named(&ctx, &mut hud, &doc, container, &corner).is_empty());
    }

    #[test]
    fn opening_a_second_play_cannot_replace_the_first_hud_store() {
        use kiu_engine::assets::{AssetBudget, AssetScope, AssetStores};
        let cache = std::env::temp_dir();
        let open = |account_id| {
            let scope = AssetScope { workspace: [1; 32], account_id, place_id: 0, universe_id: 0 };
            let budget = AssetBudget { ram_bytes: 1 << 20, disk_bytes: 0 };
            let stores = AssetStores::new(scope, cache.clone(), budget);
            let gui = session_gui(&cache, &stores.textures);
            (stores, gui)
        };
        let (first, a) = open(1);
        let (second, b) = open(2);
        assert!(Arc::ptr_eq(a.images().textures().unwrap(), &first.textures));
        assert!(Arc::ptr_eq(b.images().textures().unwrap(), &second.textures));
        assert!(!Arc::ptr_eq(&first.textures, &second.textures));
        assert!(!Arc::ptr_eq(a.images(), b.images()));
    }

    #[test]
    fn a_mesh_arrival_alone_can_start_a_visible_fit() {
        use scene::{Extra, Need, NeedItem, NeedState, Role, Sources};
        use std::cell::Cell;

        struct Mesh(Cell<u64>);
        impl Sources for Mesh {
            fn generation(&self) -> Option<u64> { Some(self.0.get()) }
            fn ask(&self, item: &NeedItem, _: Option<&[u8]>) -> NeedState { self.state(item) }
            fn state(&self, item: &NeedItem) -> NeedState {
                if item.need == Need::Mesh(17) && self.0.get() == 0 { NeedState::Requested } else { NeedState::Ready }
            }
            fn extent(&self, _: u64) -> Option<(Vec3, Vec3)> { None }
            fn pack(&self, _: u64) -> Option<kiu_texture::TexturePack> { None }
            fn fit(&self, _: &kiu_core::WeakDom, _: Ref) -> NeedState {
                if self.0.get() == 0 { NeedState::Requested } else { NeedState::Ready }
            }
        }

        let doc = Doc::new(kiu_core::io::new_place(false));
        let owner = doc.service("Workspace").unwrap();
        let mut manifest = scene::Manifest::open(&doc);
        manifest.set(Role::Clothing, [Need::Mesh(17), Need::Fit(owner)].map(|need| Extra {
            need, owner, pixels: 20., content: None, state: NeedState::Unasked,
        }));
        manifest.look(&doc.dom, &Camera::default(), [320, 240]);
        let meshes = Mesh(Cell::new(0));
        let wake = ready::Wake::default();
        let mut counts = Vec::new();
        let until = Instant::now() + Duration::from_secs(1);
        wake.settle_with_retry(until, || {
            let (_, retry) = request_scene(&mut manifest, &doc, &meshes);
            let pending = fitting(manifest.visible());
            counts.push(pending);
            if meshes.0.replace(1) == 0 {
                wake.signal();
            }
            ((), pending > 0, retry)
        });
        assert_eq!(counts, [1, 0]);
    }

    #[test]
    fn rebuilds_require_new_visible_results_and_stop_at_four() {
        let rebuild = |builds, initial, here, fitted| {
            let mut pass = BuildPass::default();
            pass.sample(initial);
            pass.sample(here);
            pass.rebuild(builds, fitted)
        };
        assert!(!rebuild(1, 0, 0, false));
        assert!(rebuild(1, 1, 1, false));
        assert!(!rebuild(2, 1, 1, false));
        assert!(rebuild(2, 1, 2, false));
        assert!(rebuild(3, 1, 1, true));
        assert!(!rebuild(4, 1, 2, true));
    }

    #[test]
    fn pending_items_outside_the_view_do_not_delay_a_complete_picture() {
        let mut info = json!({"ui_pending":0, "fonts_pending":false, "sky_missing":false, "assets_pending":0,
            "missing":{"textures":0, "meshes":0, "pending":0, "loading":0, "outside_view":12}});
        assert!(complete(&info));
        info["missing"]["pending"] = json!(1);
        assert!(!complete(&info));
    }

    #[test]
    fn a_missing_avatar_keeps_the_world_out_of_comparisons() {
        let mut missing = json!({"meshes":0,"textures":0,"loading":0,"pending":0});
        assert!(compare::world_ready(&missing));
        for reason in ["pending", "unavailable"] {
            missing["avatar"] = json!(reason);
            assert!(!compare::world_ready(&missing));
        }
        missing.as_object_mut().unwrap().remove("avatar");
        missing["assets"]["avatar"] = json!({"http_403":[1]});
        assert!(!compare::world_ready(&missing));
    }

    #[test]
    fn opening_the_gpu_and_the_avatar_do_not_use_up_the_wait_for_assets() {
        let start = Instant::now();
        let after = |ms| start + Duration::from_millis(ms);
        let opened = |deadline| postponed(asset_cutoff(start, deadline, None, None, None), Duration::from_millis(2600), deadline);
        assert_eq!(opened(after(60_000)), after(4400));
        assert_eq!(opened(after(3000)), after(2750));
        assert_eq!(opened(after(200)), start);
        assert_eq!(postponed(after(1800), Duration::ZERO, after(60_000)), after(1800));
        // The driver's own limit is nearer than a slow opening asks for.
        assert_eq!(postponed(after(1800), Duration::from_secs(9), after(5800)), after(5550));
    }

    #[test]
    fn only_stalled_video_frames_shorten_the_default_wait() {
        let start = Instant::now();
        let after = |ms| start + Duration::from_millis(ms);
        let ample = after(60_000);
        assert_eq!(asset_cutoff(start, ample, None, None, None), after(1800));
        assert_eq!(asset_cutoff(start, ample, None, Some(1), None), after(250));
        for previous in [json!({"ui_pending":2}), json!({"assets_pending":1}), json!({"fonts_pending":true})] {
            assert_eq!(asset_cutoff(start, ample, None, Some(1), Some(&previous)), after(32));
            assert_eq!(asset_cutoff(start, ample, None, None, Some(&previous)), after(1800));
            assert_eq!(asset_cutoff(start, ample, None, Some(0), Some(&previous)), after(1800));
            assert_eq!(asset_cutoff(start, after(270), None, Some(8), Some(&previous)), after(20));
        }
        for ms in [500, 2000, 30_000] {
            let wait = Some(Duration::from_millis(ms));
            assert_eq!(asset_cutoff(start, ample, wait, None, None), after(ms));
            assert_eq!(asset_cutoff(start, ample, wait, Some(0), None), after(ms));
            assert_eq!(asset_cutoff(start, after(400), wait, None, None), after(150));
            assert_eq!(asset_cutoff(start, after(200), wait, None, None), start);
        }
    }

    #[test]
    fn unrelated_arrivals_do_not_paint_the_hud() {
        let mut watch = HudWatch {
            stores: [0; 4], faces: None, images: Some(0), visible: vec![(7, assets::Fate::Coming)], raced: false,
        };
        for n in 1..100 {
            assert!(!watch.changed([n; 4], n, 0, |id| {
                assert_eq!(id, 7);
                assets::Fate::Coming
            }));
        }
        assert!(watch.changed([1; 4], 0, 0, |_| assets::Fate::Here));
        assert!(watch.changed([1; 4], 0, 0, |_| assets::Fate::Lost("HTTP 403".into())));
        assert!(watch.changed([0; 4], 0, 1, |_| unreachable!()));
        watch.faces = Some(0);
        assert!(watch.changed([0; 4], 1, 0, |_| unreachable!()));
        watch.raced = true;
        assert!(watch.changed([0; 4], 0, 0, |_| unreachable!()));
    }

    #[test]
    fn local_uploads_progress_without_an_event_and_stall_without_spinning() {
        assert!(local_pass(None, 3, false, || true));
        assert!(local_pass(Some((3, false)), 1, false, || true));
        assert!(!local_pass(Some((1, false)), 1, false, || unreachable!()));
        assert!(!local_pass(None, 3, false, || false));
        assert!(!local_pass(None, 0, false, || unreachable!()));
        assert!(local_pass(None, 3, true, || unreachable!()));
        assert!(local_pass(None, 0, true, || unreachable!()));
        assert!(!local_pass(Some((0, true)), 0, true, || unreachable!()));
    }

    #[test]
    fn refused_images_end_even_an_explicit_wait_immediately() {
        let wake = ready::Wake::default();
        for ms in [500, 2000, 30_000] {
            let (_, waited) = wake.settle(Instant::now() + Duration::from_millis(ms), || {
                let fate = assets::fate(assets::Held::Loading, Some("http_403"));
                ((), fate == assets::Fate::Coming)
            });
            assert_eq!(waited, Duration::ZERO);
            let (_, waited) = wake.settle(Instant::now(), || ((), true));
            assert_eq!(waited, Duration::ZERO);
        }
    }

    #[test]
    fn a_clip_looks_the_bones_up_again_only_when_the_tree_changed() {
        use kiu_core::tree_log::TreeRead;
        let tree = (7, 3);
        // A still knows nothing of what changed since the last one.
        assert_eq!(bones_read(false, None, tree), TreeRead::Lapsed);
        assert_eq!(bones_read(false, Some(tree), tree), TreeRead::Lapsed);
        // Neither does a clip's first frame, nor one after another tree or document.
        assert_eq!(bones_read(true, None, tree), TreeRead::Lapsed);
        assert_eq!(bones_read(true, Some((7, 2)), tree), TreeRead::Lapsed);
        assert_eq!(bones_read(true, Some((8, 3)), tree), TreeRead::Lapsed);
        assert_eq!(bones_read(true, Some(tree), tree), TreeRead::Unchanged);
    }

    fn lifted(y: f32) -> Variant {
        Variant::CFrame(rbx_types::CFrame::new(rbx_types::Vector3::new(0., y, 0.), rbx_types::Matrix3::identity()))
    }

    // With the same tree a frame is posed again only when the version it hands over moved.
    #[test]
    fn a_moved_bone_changes_the_version_a_frame_is_posed_for_and_not_the_tree() {
        use kiu_core::tree_log::TreeRead;
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let ws = doc.service("Workspace").unwrap();
        let part = doc.create("MeshPart", ws);
        let root = doc.create("Bone", part);
        let tip = doc.create("Bone", root);
        let tree = (doc.serial, doc.tree_version);
        let mut version = doc.version;
        for (bone, name) in [(tip, "Transform"), (root, "CFrame"), (tip, "CFrame"), (root, "Transform")] {
            doc.set_prop(bone, name, Some(lifted(1.)));
            assert_ne!(doc.version, version, "{name}");
            assert_eq!(bones_read(true, Some(tree), (doc.serial, doc.tree_version)), TreeRead::Unchanged, "{name}");
            version = doc.version;
        }
    }

    // Needs a GPU adapter: `cargo test -- --ignored a_bone_moved_between_frames`.
    #[test]
    #[ignore = "needs a GPU adapter"]
    fn a_bone_moved_between_frames_of_one_tree_poses_the_mesh_again() {
        use kiu_mesh::{Envelope, MeshBone, MeshData, Skin};
        let (device, queue) = kiu_render::headless_device().expect("a GPU adapter");
        let mut world = SceneRenderer::new(&device);
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let ws = doc.service("Workspace").unwrap();
        let part = doc.create("MeshPart", ws);
        let root = doc.create("Bone", part);
        doc.set_name(root, "Root");
        let tip = doc.create("Bone", root);
        doc.set_name(tip, "Tip");
        let bone = |name: &str, parent| MeshBone {
            name: name.into(),
            parent,
            position: [0.; 3],
            rotation_rows: [[1., 0., 0.], [0., 1., 0.], [0., 0., 1.]],
        };
        let mesh = Arc::new(MeshData {
            positions: vec![[-0.5, -0.5, 0.], [0.5, -0.5, 0.], [0.5, 0.5, 0.], [-0.5, 0.5, 0.]],
            normals: vec![[0., 0., 1.]; 4],
            uvs: vec![[0., 0.]; 4],
            indices: vec![0, 1, 2, 0, 2, 3],
            min: [-0.5, -0.5, -0.25],
            max: [0.5, 0.5, 0.25],
            skin: Some(Skin {
                bones: vec![bone("Root", None), bone("Tip", Some(0))],
                vertices: vec![Envelope { bones: [1, 0, 0, 0], weights: [255, 0, 0, 0] }; 4],
            }),
            ..Default::default()
        });
        world.remember_skin(7, &mesh);
        world.upload_mesh(&device, &queue, 7, &mesh.positions, &mesh.normals, &mesh.indices, mesh.min, mesh.max);
        let key = world.bind_skin(&doc.dom, part, 7, &device, &queue);
        let mut written = world.skin_poses(&[key]);
        assert_eq!(written.len(), 1);
        // A later scene binding the part again gets the pose it had, whatever the bones did since.
        doc.set_prop(tip, "Transform", Some(lifted(1.)));
        assert_eq!(world.bind_skin(&doc.dom, part, 7, &device, &queue), key);
        assert_eq!(world.skin_poses(&[key]), written);
        // A still poses it.
        let mut posed = None;
        assert!(pose_skins(&mut world, &queue, &doc, &mut posed, false));
        assert_ne!(world.skin_poses(&[key]), written);
        written = world.skin_poses(&[key]);
        // Frames of a clip over one tree: each bone of the chain, by its frame and by its transform.
        let tree = doc.tree_version;
        for (step, (bone, name)) in [(tip, "Transform"), (root, "CFrame"), (root, "Transform"), (tip, "CFrame")].into_iter().enumerate() {
            doc.set_prop(bone, name, Some(lifted(step as f32 + 2.)));
            assert!(pose_skins(&mut world, &queue, &doc, &mut posed, true), "{name}");
            assert_ne!(world.skin_poses(&[key]), written, "{name}");
            written = world.skin_poses(&[key]);
            // A frame in which nothing moved writes nothing.
            assert!(!pose_skins(&mut world, &queue, &doc, &mut posed, true), "{name}");
            assert_eq!(world.skin_poses(&[key]), written, "{name}");
        }
        assert_eq!(doc.tree_version, tree);
        // The tree changing elsewhere leaves the pose, and the next move is still followed.
        doc.create("Folder", ws);
        assert!(!pose_skins(&mut world, &queue, &doc, &mut posed, true));
        doc.set_prop(tip, "Transform", Some(lifted(9.)));
        assert!(pose_skins(&mut world, &queue, &doc, &mut posed, true));
        assert_ne!(world.skin_poses(&[key]), written);
    }

    #[test]
    fn incremental_upload_compares_every_item_and_falls_back_on_large_changes() {
        let old = [kiu_render::DrawItem::default(); 8];
        let mut new = old;
        assert_eq!(changed_items(&old, &new), Some(vec![]));
        new[1].position.x += 2.;
        new[7].texture = 123;
        assert_eq!(changed_items(&old, &new), Some(vec![1, 7]));
        new[5].transparency = 0.25;
        assert_eq!(changed_items(&old, &new), None);
        assert_eq!(changed_items(&old, &old[..7]), None);
    }

    #[test]
    fn one_second_at_sixty_projects_sixty_distinct_positions_without_a_gpu() {
        let doc = Doc::new(kiu_core::io::new_place(true));
        let mut shot = json!({"from":[0,0,12], "at":[0,0,0], "video":true, "fps":60, "duration":1});
        let schedule = video::Schedule::parse(&mut shot, &json!({})).unwrap().unwrap();
        let aspect = 16.0 / 9.0;
        let projection = Shot::parse(&shot).unwrap().camera(&doc, aspect).unwrap().view_proj(aspect);
        let mut tick = 30;
        let mut x = -1.5;
        let mut positions = Vec::new();
        for i in 0..schedule.count {
            schedule.require_tick(30, i, tick).unwrap();
            let point = projection.project_point3(Vec3::new(x, 0., 0.));
            positions.push((640.0 * (point.x + 1.0)).round() as i32);
            video::advance_to(tick, schedule.deadline(30, i + 1), |n| {
                x += n as f32 * 3.0 / video::HZ as f32;
                tick += u64::from(n);
                Ok(tick)
            }).unwrap();
        }
        assert_eq!(positions.len(), 60);
        assert!(positions.windows(2).all(|p| p[0] != p[1]));
        assert_eq!(tick, 90);
    }

    #[test]
    fn video_asset_references_survive_gaps_and_never_point_to_another_reference() {
        let source = json!({"meshes":0, "textures":0, "pending":0, "loading":0, "assets":{"hud":{"http_403":[11]}}});
        let mut shots = vec![json!({"frame":1}), json!({"frame":3, "missing":source})];
        for frame in [5, 6] {
            let mut missing = source.clone();
            reuse_frame_assets(&mut missing, &shots);
            assert_eq!(missing["assets_from_frame"], 3);
            assert!(missing.get("assets").is_none());
            assert!(compare::world_ready(&missing));
            shots.push(json!({"frame":frame, "missing":missing}));
        }
        let mut changed = source.clone();
        changed["assets"]["mesh"] = json!({"pending":[8]});
        reuse_frame_assets(&mut changed, &shots);
        assert_eq!(changed["assets"]["mesh"]["pending"], json!([8]));
        assert!(changed.get("assets_from_frame").is_none());
        let mut missing = source.clone();
        reuse_frame_assets(&mut missing, &shots[2..]);
        assert_eq!(missing, source);
    }

    #[test]
    fn bounded_video_asset_samples_never_hide_an_incomplete_frame() {
        let mut missing = json!({"meshes":[],"textures":0,"loading":false,"pending":0});
        compact_missing(&mut missing);
        assert!(compare::world_ready(&missing));
        missing["textures"] = json!((1..=1373).collect::<Vec<_>>());
        missing["meshes"] = json!(["rbxassetid://15", "untrusted"]);
        compact_missing(&mut missing);
        assert!(!compare::world_ready(&missing));
        assert_eq!(missing["textures"].as_array().unwrap().len(), 8);
        assert_eq!(missing["textures_total"], 1373);
        assert_eq!(missing["textures_truncated"], true);
        assert_eq!(missing["meshes"], json!([15]));
        let mut invalid = json!({"meshes":["bad"],"textures":[],"loading":0,"pending":0});
        compact_missing(&mut invalid);
        assert_eq!(invalid["meshes"], 1);
        assert!(!compare::world_ready(&invalid));
    }

    #[test]
    fn focus_includes_the_root_and_parts_nested_inside_folders() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let ws = doc.service("Workspace").unwrap();
        let root = doc.insert_builder(kiu_core::InstanceBuilder::new("Part").with_name("Target"), ws);
        let folder = doc.create("Folder", root);
        let child = doc.create("Part", folder);
        let mut corners = Vec::new();
        for (part, y) in [(root, -9.), (child, 17.)] {
            doc.set_prop(part, "CFrame", Some(lifted(y)));
            doc.set_prop(part, "Size", Some(Variant::Vector3(rbx_types::Vector3::new(2., 4., 6.))));
            for x in [-1., 1.] {
                for dy in [-2., 2.] {
                    for z in [-3., 3.] {
                        corners.push(Vec3::new(x, y + dy, z));
                    }
                }
            }
        }
        let shot = Shot::parse(&json!({"focus":"Workspace.Target"})).unwrap();
        let expected = frame(&corners, 1.5, 35., 25., 1.15);
        assert_eq!(shot.camera(&doc, 1.5).unwrap().position, expected.position);
    }

    #[test]
    fn camera_keeps_even_deep_corners_inside_padding() {
        let points = [Vec3::new(-4., -2., -12.), Vec3::new(2., 9., 8.), Vec3::new(12., 2., -8.)];
        for aspect in [0.5, 1., 2.] {
            let cam = frame(&points, aspect, 130., -14., 1.25);
            for point in points {
                let p = cam.view_proj(aspect).project_point3(point);
                assert!(p.x.abs() <= 0.801 && p.y.abs() <= 0.801 && p.z > 0.);
            }
        }
    }

    #[test]
    fn invalid_targets_fail_before_device_creation() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let ws = doc.service("Workspace").unwrap();
        for name in ["Same", "Same", "Empty"] {
            doc.insert_builder(kiu_core::InstanceBuilder::new("Model").with_name(name), ws);
        }
        for (name, why) in [("Missing", "missing"), ("Same", "ambiguous"), ("Empty", "no geometry")] {
            let shot = Shot::parse(&json!({"focus":format!("Workspace.{name}")})).unwrap();
            assert!(shot.camera(&doc, 1.).unwrap_err().contains(why));
        }
        for invalid in [
            json!({"from":[0,1,2]}),
            json!({"padding":0}),
            json!({"element":"b","hud":false}),
            json!({"path":"a"}),
        ] {
            assert!(Shot::parse(&invalid).is_err());
        }
    }
}
