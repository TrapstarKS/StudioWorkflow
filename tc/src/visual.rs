//! One viewport per scenario. The simulation is paused while a frame is collected.
use super::video;
use egui::{Pos2, Rect, Vec2};
use glam::Vec3;
use kiu_core::{Doc, Ref, Variant};
use kiu_render::{Camera, SceneRenderer, scene, wgpu};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    path::PathBuf,
    sync::Arc,
    time::{Duration, Instant},
};

#[path = "visual_compare.rs"]
mod compare;
#[path = "play_progress.rs"]
mod progress;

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
    #[serde(skip)]
    compare: Option<compare::Request>,
}

impl Shot {
    pub fn parse(value: &Value) -> Result<Self, String> {
        let spec: Self = if value == true {
            Self::default()
        } else {
            let mut options = value.clone();
            let compare = options.as_object_mut().ok_or("capture needs true or camera options")?
                .remove("compare").map(compare::Request::parse).transpose()?;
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
            for r in std::iter::once(root).chain(doc.descendants(root)) {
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
    let min = points.iter().copied().reduce(Vec3::min).unwrap();
    let max = points.iter().copied().reduce(Vec3::max).unwrap();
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
    let distance = points
        .iter()
        .map(|p| {
            let d = *p - center;
            let half = (d.dot(cam.right()).abs() / aspect).max(d.dot(cam.up()).abs());
            (half * padding / tan).max(0.15) - d.dot(cam.forward())
        })
        .fold(0.2, f32::max);
    cam.position = center - cam.forward() * distance;
    cam
}

pub(super) fn complete(info: &Value) -> bool {
    info["ui_pending"] == 0 && info["assets_pending"] == 0
        && info["fonts_pending"] == false && info["sky_missing"] == false
        && compare::world_ready(&info["missing"])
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

pub struct Session {
    pub shots: Vec<Value>,
    journal: Option<progress::Journal>,
    pub frames: u32,
    pub(super) incomplete_assets: bool,
    pub(super) recording: Option<video::Recording>,
    pixels: Vec<u8>,
    size: [u32; 2],
    insets: [f32; 4],
    dir: PathBuf,
    deadline: Instant,
    gpu: Option<Box<Gpu>>,
}
impl Session {
    pub fn new(dir: PathBuf, size: [u32; 2], insets: [f32; 4], deadline: Instant) -> Self {
        Self {
            shots: vec![],
            journal: progress::Journal::open(&dir),
            frames: 0,
            incomplete_assets: false,
            recording: None,
            pixels: Vec::new(),
            size,
            insets,
            dir,
            deadline,
            gpu: None,
        }
    }
    pub(super) fn record_step(&mut self, step: usize, action: &str, ok: bool, tick: u64, value: Option<&Value>) {
        if let Some(journal) = &mut self.journal {
            journal.record(step, action, ok, self.shots.len(), tick, value);
        }
    }

    pub(super) fn journal_status(&self) -> Option<Value> {
        self.journal.as_ref().map(progress::Journal::status)
    }

    pub fn capture(
        &mut self, doc: &Doc, spec: &Shot, step: usize, round: u32, play: Option<(&kiu_engine::Shared, f64)>,
        video_tick: Option<u64>,
    ) -> Result<Value, String> {
        let time = play.map(|(_, t)| t);
        let start = Instant::now();
        if start >= self.deadline {
            return Err("real_seconds expired before capture".into());
        }
        let comparison = spec.compare.as_ref().map(|request| request.at_round(round)).transpose()?;
        if comparison.is_some() && compare::run_id(&self.dir).is_none() {
            return Err("capture.compare requires a host-created capture directory".into());
        }
        let [w, h] = self.size;

        let size = spec.scaled_size(self.size)?;
        let cam = spec.camera(doc, size[0] as f32 / size[1] as f32)?;
        if self.gpu.is_none() {
            self.gpu = Some(Box::new(Gpu::new(self.insets, play.map(|(shared, _)| shared))?))
        }
        let gpu = self.gpu.as_mut().unwrap();
        let init = start.elapsed().as_millis();
        let area = Rect::from_min_size(Pos2::ZERO, Vec2::new(w as f32, h as f32));
        let hud = spec.hud.unwrap_or(time.is_some());
        let containers = if hud {
            let player = doc.service("Players").and_then(|r| doc.find_child_of_class(r, "Player"));
            vec![
                player
                    .and_then(|p| doc.find_child_of_class(p, "PlayerGui"))
                    .ok_or("HUD needs PlayerGui in Play")?,
            ]
        } else {
            vec![]
        };
        let stalled = self.shots.last().is_some_and(|last| last["assets_pending"].as_u64().unwrap_or(0) > 0);
        let budget = if self.frames == 0 { 1800 } else if stalled { 32 } else { 250 };
        let wait = spec.wait_assets.filter(|_| round == 0);
        let until = self.deadline.min(Instant::now() + wait.unwrap_or(Duration::from_millis(budget)));
        let mut missing = gpu.world(doc, &cam, size, time.unwrap_or(0.) as f32, until, wait.is_some(), video_tick.is_some());
        if self.recording.is_some() {
            compact_missing(&mut missing);
        }
        if self.incomplete_assets {
            missing["saved_assets"] = json!(true);
        }
        let pending = gpu.pending();
        let build = start.elapsed().as_millis();
        if Instant::now() >= self.deadline {
            return Err("real_seconds expired building the scene".into());
        }
        let view = gpu.world.render(&gpu.device, &gpu.queue, size, &cam, &gpu.params);
        let frame = self.frames + 1;
        if self.recording.is_none() {
            // Ordinary captures count attempts, including a failed optional crop.
            self.frames = frame;
        }
        let video_time = if self.recording.is_some() { time } else { None };
        let (region, loading, fonts_pending) = gpu.compose(
            doc, view, area, size, &containers, spec, self.deadline, wait.map(|_| until), video_time, &mut self.pixels,
        )?;
        let read = start.elapsed().as_millis();
        let [x, y, width, height] = region;
        if video_tick.is_some() {
            if Instant::now() >= self.deadline {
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
            "missing":missing,"ui_pending":loading,"fonts_pending":fonts_pending,
            "assets_pending":pending.max(gpu.pending()),"sky_missing":gpu.sky_missing,
            "run":compare::run_id(&self.dir)});
        if round == 0 {
            info["complete"] = json!(complete(&info));
        }
        if let Some(tick) = video_tick {
            info["scene_reused"] = json!(gpu.scene_reused);
            info["items_reused"] = json!(gpu.items_reused);
            self.recording.as_mut().ok_or("missing Play video schedule")?.record(&mut info, step, tick);
        } else {
            info["view"] = json!(compare::view(spec, &cam, self.size, self.insets, hud));
        }
        // Retain the entire PNG sequence. Any incomplete frame disqualifies the run.
        let mut failure = None;
        if let Some(request) = comparison {
            let result = request.evaluate(&self.dir, &self.shots, &info, &self.pixels, self.deadline);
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
        if Instant::now() > self.deadline {
            return Err("real_seconds expired during capture".into());
        }
        Ok(json!(self.frames))
    }
}

type Generations = [u64; 4];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct SceneKey {
    document: u64,
    revision: u64,
    tree: u64,
    assets: Generations,
}

impl SceneKey {
    fn new(doc: &Doc, assets: Generations) -> Self {
        Self { document: doc.serial, revision: doc.version, tree: doc.tree_version, assets }
    }
}

// Only retain the draw list, never a second copy of terrain or texture data.
const CACHE_BYTES: usize = 32 * 1024 * 1024;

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

struct Gpu {
    device: wgpu::Device,
    queue: wgpu::Queue,
    world: SceneRenderer,
    meshes: Arc<kiu_mesh::MeshStore>,
    textures: Arc<kiu_texture::TextureStore>,
    csg: kiu_csg::CsgStore,
    bounds: HashMap<u64, (Vec3, Vec3)>,
    sky: Option<[String; 8]>,
    sky_missing: bool,
    effects: kiu_render::effects::Effects,
    last_time: f32,
    params: kiu_render::SceneParams,
    guis: kiu_render::world_gui::WorldGuis,
    gui: kiu_gui2d::GuiRenderer,
    ctx: egui::Context,
    painter: egui_wgpu::Renderer,
    target: Option<wgpu::Texture>,
    readback: Option<wgpu::Buffer>,
    stalled_hud: bool,
    installed: Option<SceneKey>,
    items: Vec<kiu_render::DrawItem>,
    refs: Vec<Ref>,
    scene_reused: bool,
    items_reused: usize,
}
impl Gpu {
    fn new(insets: [f32; 4], shared: Option<&kiu_engine::Shared>) -> Result<Self, String> {
        let cache = kiu_mesh::fetch::cache_root();
        let (device, queue) = kiu_render::headless_device().ok_or("no GPU adapter for capture")?;
        let textures = shared
            .map(|s| s.texture_store())
            .unwrap_or_else(|| Arc::new(kiu_texture::TextureStore::new(cache.join("textures"))));
        let meshes = shared
            .and_then(|s| s.meshes.lock().clone())
            .unwrap_or_else(|| Arc::new(kiu_mesh::MeshStore::new(cache.join("meshes"))));
        kiu_gui2d::set_texture_store(textures.clone());
        let mut gui = kiu_gui2d::GuiRenderer::new(cache.join("images"));
        gui.set_device_insets(insets);
        Ok(Self {
            world: SceneRenderer::new(&device),
            meshes,
            csg: kiu_csg::CsgStore::new(cache.join("csg")),
            textures,
            bounds: HashMap::new(),
            sky: None,
            sky_missing: false,
            effects: kiu_render::effects::Effects::new(),
            last_time: 0.,
            params: Default::default(),
            guis: kiu_render::world_gui::WorldGuis::new(&device),
            gui,
            ctx: Default::default(),
            painter: egui_wgpu::Renderer::new(&device, wgpu::TextureFormat::Rgba8Unorm, Default::default()),
            device,
            queue,
            target: None,
            readback: None,
            stalled_hud: false,
            installed: None,
            items: Vec::new(),
            refs: Vec::new(),
            scene_reused: false,
            items_reused: 0,
        })
    }
    fn build(&mut self, doc: &Doc) -> scene::SceneBuild {
        let mut assets = scene::StoreAssets {
            meshes: &self.meshes,
            textures: &self.textures,
            csg: Some(&self.csg),
            mesh_bounds: &mut self.bounds,
            device: &self.device,
            queue: &self.queue,
            renderer: &mut self.world,
        };
        scene::build(&doc.dom, &mut assets, scene::BuildOptions { skip_unions: false })
    }
    fn pending(&self) -> usize {
        self.meshes.pending() + self.textures.pending() + self.csg.pending() + kiu_render::layered::pending()
    }
    fn generations(&self) -> Generations {
        [self.meshes.generation(), self.textures.generation(), self.csg.generation(), kiu_render::layered::generation()]
    }

    fn wait_for_assets(&self, until: Instant, explicit: bool) {
        let mut last = self.generations();
        let mut progress = Instant::now();
        while self.pending() > 0 && Instant::now() < until
            && (explicit || progress.elapsed() < Duration::from_millis(350))
        {
            std::thread::park_timeout(Duration::from_millis(12).min(until.saturating_duration_since(Instant::now())));
            let current = self.generations();
            if current != last {
                progress = Instant::now();
                last = current;
            }
        }
    }

    fn assemble(&mut self, doc: &Doc, until: Instant, explicit: bool, video: bool) -> Value {
        let mut key = SceneKey::new(doc, self.generations());
        self.items_reused = 0;
        self.scene_reused = video && self.installed == Some(key) && self.pending() == 0;
        self.installed = None;
        if self.scene_reused {
            if self.world.update_items(&self.device, &self.queue, &self.items, &[], &[]) {
                self.items_reused = self.items.len();
            } else {
                self.world.set_items(&self.device, &self.queue, &self.items);
            }
            self.installed = Some(key);
            return json!({"meshes":0,"textures":0,"loading":0,"pending":0});
        }

        let materials = scene::uses_2022_materials(&doc.dom);
        let mut pass = 0;
        let mut b = loop {
            pass += 1;
            key.assets = self.generations();
            let mut b = self.build(doc);
            if materials {
                scene::request_material_textures(&self.textures, &mut self.world, &self.device, &self.queue, &b.items);
            }
            if !b.terrain.indices.is_empty() {
                if let Some((slots, layers)) = scene::terrain_materials(&self.textures, &doc.dom, &b.terrain.used_materials()) {
                    self.world.set_terrain_materials(&self.device, &self.queue, &slots, &layers);
                } else {
                    b.loading += 1;
                }
            }
            // The first refresh incorporates arrivals during the initial build. Further waves
            // (such as textures discovered through meshes) share the explicit deadline.
            if pass > 1 && (!explicit || Instant::now() >= until) {
                break b;
            }
            self.wait_for_assets(until, explicit);
            if self.generations() == key.assets || pass > 1 && Instant::now() >= until {
                break b;
            }
        };

        let d = &self.device;
        let q = &self.queue;
        b.items.extend(b.garments.into_iter().map(|g| g.item));
        if video && let Some(changes) = changed_items(&self.items, &b.items)
            && self.world.update_items(d, q, &b.items, &changes, &[])
        {
            self.items_reused = b.items.len() - changes.len();
        } else {
            self.world.set_items(d, q, &b.items);
        }
        self.world.set_water_mesh(d, &b.water.0, &b.water.1, &b.water.2);
        self.world.set_water_cells(&b.water_cells);
        self.world.set_terrain_mesh(d, &b.terrain);
        self.world.set_decals(d, q, &b.decals);
        self.world.set_lights(d, q, &b.lights);
        let waiting = self.pending();
        let missing = json!({"meshes":b.missing_meshes,"textures":b.missing_textures,"loading":b.loading,"pending":waiting});
        self.refs = b.refs;
        let bytes = b.items.capacity() * size_of::<kiu_render::DrawItem>() + self.refs.capacity() * size_of::<Ref>();
        self.items = if video && bytes <= CACHE_BYTES {
            if compare::world_ready(&missing) && self.generations() == key.assets {
                self.installed = Some(key);
            }
            b.items
        } else {
            Vec::new()
        };
        missing
    }

    fn world(&mut self, doc: &Doc, cam: &Camera, size: [u32; 2], time: f32, until: Instant, explicit: bool, video: bool) -> Value {
        let missing = self.assemble(doc, until, explicit, video);
        let d = &self.device;
        let q = &self.queue;
        self.params = scene::scene_params(&doc.dom);
        self.params.time = time;
        let faces = scene::sky_faces(&doc.dom);
        if self.sky.as_ref() != Some(&faces) {
            let remaining = until.saturating_duration_since(Instant::now());
            let sky = scene::load_sky_faces(
                &self.textures,
                &faces,
                if explicit { remaining } else { remaining.min(Duration::from_millis(500)) },
            );
            self.world.set_sky_faces(d, q, sky.as_ref());
            self.sky_missing = sky.is_none() && faces.iter().any(|face| !face.is_empty());
            if sky.is_some() && self.textures.pending() == 0 {
                self.sky = Some(faces);
            } else {
                self.sky = None;
            }
        }
        self.effects.collect(&doc.dom);
        let mut assets = scene::StoreAssets {
            meshes: &self.meshes,
            textures: &self.textures,
            csg: Some(&self.csg),
            mesh_bounds: &mut self.bounds,
            device: d,
            queue: q,
            renderer: &mut self.world,
        };
        self.effects.step(
            &doc.dom,
            &mut assets,
            cam,
            size[0] as f32 / size[1] as f32,
            (time - self.last_time).clamp(0., 0.1),
        );
        self.last_time = time;
        self.effects.upload(d, q, &mut self.world, &self.refs);
        if self.installed.is_none() {
            self.refs = Vec::new();
        }
        self.guis.collect(doc);
        self.guis.frame(d, q, &mut self.world, doc, cam, size, &self.params);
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
        deadline: Instant,
        assets_until: Option<Instant>,
        video_time: Option<f64>,
        pixels: &mut Vec<u8>,
    ) -> Result<([u32; 4], usize, bool), String> {
        let d = &self.device;
        let q = &self.queue;
        let id = self.painter.register_native_texture(d, &view, wgpu::FilterMode::Linear);
        let wait = if self.stalled_hud { 32 } else { 2000 };
        let until = assets_until.unwrap_or_else(|| deadline.min(Instant::now() + Duration::from_millis(wait)));
        let scale = spec.scale.unwrap_or(1.);
        self.ctx.set_pixels_per_point(scale);
        let mut absolute = HashMap::new();
        let mut pass = 0;
        let (jobs, pending, fonts_pending) = loop {
            pass += 1;
            let raw = egui::RawInput {
                screen_rect: Some(area),
                time: video_time,
                ..Default::default()
            };
            let mut output = self.ctx.run_pass(raw, |ctx| {
                let p = ctx.layer_painter(egui::LayerId::background());
                p.image(id, area, Rect::from_min_max(Pos2::ZERO, egui::pos2(1., 1.)), egui::Color32::WHITE);
                if !containers.is_empty() {
                    absolute = self.gui.draw(ctx, &p, area, 1., doc, containers).absolute;
                }
            });
            for (key, deltas) in &output.textures_delta.set {
                for delta in deltas.iter() {
                    self.painter.update_texture(d, q, *key, delta);
                }
            }
            for key in &output.textures_delta.free {
                self.painter.free_texture(key)
            }
            output.textures_delta.clear();
            let pending = self.gui.pending_images();
            let fonts_pending = !containers.is_empty() && self.gui.fonts_pending();
            if containers.is_empty() || pass >= 2 && ((!fonts_pending && pending == 0) || Instant::now() >= until) {
                break (self.ctx.tessellate(output.shapes, scale), pending, fonts_pending);
            }
            if pass > 1 {
                std::thread::park_timeout(Duration::from_millis(16).min(until.saturating_duration_since(Instant::now())))
            }
        };
        self.stalled_hud = !containers.is_empty() && (pending > 0 || fonts_pending);
        let region = crop(doc, area, spec, &absolute, size);
        let region = match region {
            Ok(r) => r,
            Err(e) => {
                self.painter.free_texture(&id);
                return Err(e);
            }
        };
        let [x, y, w, h] = region;
        let screen = egui_wgpu::ScreenDescriptor {
            size_in_pixels: size,
            pixels_per_point: scale,
        };
        let mut enc = d.create_command_encoder(&Default::default());
        let buffers = self.painter.update_buffers(d, q, &mut enc, &jobs, &screen);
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
        q.submit(buffers.into_iter().chain([enc.finish()]));
        self.painter.free_texture(&id);
        let slice = buffer.slice(..bytes);
        let (tx, rx) = std::sync::mpsc::channel();
        slice.map_async(wgpu::MapMode::Read, move |result| {
            let _ = tx.send(result);
        });
        d.poll(wgpu::PollType::Wait {
            submission_index: None,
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
        Ok((region, pending, fonts_pending))
    }
}

fn crop(doc: &Doc, area: Rect, spec: &Shot, absolute: &HashMap<Ref, Rect>, size: [u32; 2]) -> Result<[u32; 4], String> {
    let rect = if let Some(name) = &spec.element {
        let suffix = format!(".{name}");
        let mut matches = absolute
            .iter()
            .filter(|(r, b)| b.intersects(area) && doc.full_name(**r).ends_with(&suffix));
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
mod tests {
    use super::*;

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
    fn cache_requires_the_same_document_revision_and_asset_generations() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let key = SceneKey::new(&doc, [0; 4]);
        assert_eq!(key, SceneKey::new(&doc, [0; 4]));
        for i in 0..4 {
            let mut assets = [0; 4];
            assets[i] = 1;
            assert_ne!(key, SceneKey::new(&doc, assets));
        }
        let ws = doc.service("Workspace").unwrap();
        let part = doc.create("Part", ws);
        let inserted = SceneKey::new(&doc, [0; 4]);
        assert_ne!(key, inserted);
        doc.set_prop(part, "Transparency", Some(Variant::Float32(0.5)));
        assert_ne!(inserted, SceneKey::new(&doc, [0; 4]));
        assert_ne!(key, SceneKey::new(&Doc::new(kiu_core::io::new_place(true)), [0; 4]));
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
