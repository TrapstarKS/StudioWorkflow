//! ViewportFrames share a bounded texture pool across the HUD and projected world previews.
use super::assets::{self, Lacking, Status, Tracked};
use glam::{Vec3, Vec4};
use kiu_core::tree_log::{TreeLogReader, TreeRead};
use kiu_core::{Doc, Ref, Variant};
use kiu_render::{Camera, GuiScene, SceneParams, SceneRenderer, Shape, scene, wgpu};
use std::collections::HashMap;
use std::time::{Duration, Instant};

// Studio's ViewportFrameMaxSize.
const MAX_SIDE: u32 = 1024;
// Visible frames past this many are reported, not drawn.
const MAX_FRAMES: usize = 32;
// Instances read under one frame before it is reported instead.
const MAX_INSTANCES: usize = 50_000;
// Instances read looking for GUIs placed in the world.
const MAX_WORLD: usize = 400_000;
const MAX_WORLD_FRAMES: usize = 256;
// Limit an incremental check and the work before throttling repeated video scans.
const MAX_WORLD_CHECK: usize = 4096;
const WORLD_WINDOW: Duration = Duration::from_millis(500);

pub(super) struct Host<'a> {
    pub(super) device: &'a wgpu::Device,
    pub(super) queue: &'a wgpu::Queue,
    pub(super) main: &'a mut SceneRenderer,
    pub(super) meshes: &'a kiu_mesh::MeshStore,
    pub(super) fits: &'a kiu_render::layered::FitStore,
    pub(super) textures: &'a kiu_texture::TextureStore,
    pub(super) csg: &'a kiu_csg::CsgStore,
    pub(super) bounds: &'a mut HashMap<u64, (Vec3, Vec3)>,
    pub(super) painter: &'a mut egui_wgpu::Renderer,
}

fn fits_changed(
    previous: Option<[u64; 2]>, now: [u64; 2], lacking: &Lacking, mut pending: impl FnMut(Ref) -> bool,
) -> bool {
    previous.is_some_and(|at| at != now && lacking.fitting.iter().any(|&model| !pending(model)))
}

struct Slot {
    texture: wgpu::Texture,
    id: egui::TextureId,
    /// Document, revision and size the picture was drawn from.
    key: (u64, u64, [u32; 2]),
    lacking: Lacking,
    status: Status,
    maps: usize,
    map_status: Status,
    unmade: Option<[u64; 2]>,
    /// The main renderer's uploads and material maps the picture sampled.
    assets: (u64, u64),
    meshes: Vec<u64>,
    capture: u64,
}

#[derive(Default)]
pub(super) struct Frames {
    renderer: Option<SceneRenderer>,
    slots: HashMap<Ref, Slot>,
    capture: u64,
    settled: [u64; 3],
    world: Option<WorldFrames>,
    tree: TreeLogReader,
    placed: Vec<Placement>,
    /// Of the frames the last layout shows: drawn, left without their world, assets still coming.
    pub(super) drawn: usize,
    pub(super) not_rendered: usize,
    pub(super) coming: usize,
}

impl Frames {
    pub(super) fn append_ids(&self, missing: &mut serde_json::Value) {
        for slot in self.slots.values().filter(|slot| slot.capture == self.capture) {
            if slot.lacking.overflow {
                missing["tracking_limit"] = true.into();
            }
            slot.status.append_ids(missing);
            slot.map_status.append_ids(missing);
        }
    }

    pub(super) fn begin(&mut self) {
        self.capture += 1;
        self.placed.clear();
        self.drawn = 0;
        self.not_rendered = 0;
        self.coming = 0;
    }

    fn release(&mut self, frame: Ref, painter: &mut egui_wgpu::Renderer, shown: &mut HashMap<Ref, egui::TextureId>) -> bool {
        shown.remove(&frame);
        match self.slots.remove(&frame) {
            Some(slot) => {
                painter.free_texture(&slot.id);
                true
            }
            None => false,
        }
    }

    /// Draws the frames the prepared layout lists whose picture is stale and names their textures
    /// in `shown`. Returns whether a picture changed: the GUI composites it on its next pass.
    pub(super) fn update(
        &mut self, doc: &Doc, listed: &[(Ref, [u32; 2])], host: Host<'_>, shown: &mut HashMap<Ref, egui::TextureId>,
    ) -> bool {
        let Host { device, queue, main, meshes, fits, textures, csg, bounds, painter } = host;
        self.drawn = 0;
        self.not_rendered = 0;
        self.coming = 0;
        let settled = [meshes.generation(), textures.generation(), csg.generation()];
        let arrivals = settled != self.settled;
        let textures_changed = settled[1] != self.settled[1];
        self.settled = settled;
        let made = [settled[0], kiu_render::layered::generation()];
        let mut materials = None;
        let mut changed = false;
        let mut variants = None;
        let mut ready = false;
        let mut sizes = [[0; 2]; MAX_FRAMES];
        let mut used = 0;
        for (index, &(frame, size)) in listed.iter().enumerate() {
            // No CurrentCamera: Studio shows only the frame's background.
            let Some(camera) = current_camera(doc, frame) else {
                changed |= self.release(frame, painter, shown);
                continue;
            };
            if index >= MAX_FRAMES {
                self.not_rendered += 1;
                changed |= self.release(frame, painter, shown);
                continue;
            }
            let size = clamp(size);
            sizes[used] = size;
            used += 1;
            let key = (doc.serial, doc.version, size);
            if let Some(slot) = self.slots.get_mut(&frame)
                && slot.key == key
                && !(textures_changed && slot.maps > 0)
                && slot.assets == main.asset_state()
                && !fits_changed(slot.unmade, made, &slot.lacking, |model| {
                    matches!(fits.fitted(&doc.dom, model, meshes), kiu_render::layered::Lookup::Pending)
                })
            {
                let status = (arrivals && !slot.lacking.is_empty()).then(|| slot.lacking.status(meshes, textures, csg));
                if status.as_ref().is_none_or(|status| status.here == slot.status.here) {
                    if let Some(status) = status {
                        slot.status = status;
                    }
                    slot.capture = self.capture;
                    slot.unmade = slot.unmade.map(|_| made);
                    self.drawn += 1;
                    self.coming += slot.status.coming + slot.maps + usize::from(slot.unmade.is_some());
                    continue;
                }
            }
            let (camera, light) = view(doc, frame, camera);
            if !ready {
                // The shared tables must hold their contents before a frame samples them.
                main.ensure_ready(device, queue);
                ready = true;
            }
            let variants = variants.get_or_insert_with(|| scene::Variants::collect(&doc.dom));
            let view = kiu_render::ViewportCull::for_camera(&camera, size);
            let mut lacking = Lacking::in_view(view);
            let build = {
                let mut assets = Tracked {
                    inner: scene::StoreAssets {
                        meshes,
                        fits,
                        textures,
                        csg: Some(csg),
                        mesh_bounds: &mut *bounds,
                        device,
                        queue,
                        renderer: &mut *main,
                    },
                    lacking: &mut lacking,
                };
                build_under(doc, frame, variants, &mut assets, view)
            };
            let Some(build) = build else {
                self.not_rendered += 1;
                changed |= self.release(frame, painter, shown);
                continue;
            };
            let status = lacking.status(meshes, textures, csg);
            let unmade = (build.loading > 0).then_some(made);
            let mut items = build.items;
            items.extend(build.garments.into_iter().map(|g| g.item));
            if items.is_empty() && self.placed.iter().any(|p| p.frame == frame) {
                self.not_rendered += 1;
                self.coming += status.coming;
                changed |= self.release(frame, painter, shown);
                continue;
            }
            let decals = build.decals;
            let (texture, id) = match self.slots.remove(&frame) {
                Some(slot) if [slot.texture.width(), slot.texture.height()] == size => (slot.texture, slot.id),
                old => {
                    let (format, view_format) = SceneRenderer::output_formats();
                    let texture = device.create_texture(&wgpu::TextureDescriptor {
                        label: Some("viewport frame"),
                        size: wgpu::Extent3d { width: size[0], height: size[1], depth_or_array_layers: 1 },
                        mip_level_count: 1,
                        sample_count: 1,
                        dimension: wgpu::TextureDimension::D2,
                        format,
                        usage: wgpu::TextureUsages::TEXTURE_BINDING
                            | wgpu::TextureUsages::COPY_DST
                            | wgpu::TextureUsages::COPY_SRC,
                        view_formats: &[view_format],
                    });
                    let view = texture.create_view(&wgpu::TextureViewDescriptor { format: Some(view_format), ..Default::default() });
                    let id = match old {
                        Some(slot) => {
                            painter.update_egui_texture_from_wgpu_texture(device, &view, wgpu::FilterMode::Linear, slot.id);
                            slot.id
                        }
                        None => painter.register_native_texture(device, &view, wgpu::FilterMode::Linear),
                    };
                    (texture, id)
                }
            };
            let params = SceneParams { show_grid: false, global_shadows: false, gui_scene: Some(light), ..SceneParams::default() };
            let renderer = self.renderer.get_or_insert_with(|| {
                let mut renderer = main.new_sharing(device);
                renderer.pool_targets();
                renderer
            });
            // The maps of a material only a frame draws are asked for here. They land in the main
            // renderer, whose state then differs from the one this picture records.
            let materials = *materials.get_or_insert_with(|| scene::uses_2022_materials(&doc.dom));
            let samples = if materials { assets::material_items(view, &items) } else { Vec::new() };
            let maps = scene::request_material_textures(textures, main, device, queue, &samples);
            main.load_studs(device, queue, &items);
            let assets = main.asset_state();
            renderer.share_assets(main, &items, &decals);
            renderer.set_items(device, queue, &items);
            renderer.set_lights(device, queue, &[]);
            renderer.set_decals(device, queue, &decals);
            renderer.render_into(device, queue, &camera, &params, &texture);
            let meshes_drawn: Vec<u64> =
                items.iter().filter_map(|item| if let Shape::Mesh(key) = item.shape { Some(key) } else { None }).collect();
            self.drawn += 1;
            self.coming += status.coming + maps + usize::from(unmade.is_some());
            self.slots.insert(frame, Slot {
                texture,
                id,
                key,
                lacking,
                status,
                maps,
                map_status: assets::material_status(textures, &samples, super::super::has_account()),
                unmade,
                assets,
                meshes: meshes_drawn,
                capture: self.capture,
            });
            shown.insert(frame, id);
            changed = true;
        }
        let capture = self.capture;
        self.slots.retain(|frame, slot| {
            if slot.capture == capture {
                return true;
            }
            painter.free_texture(&slot.id);
            shown.remove(frame);
            changed = true;
            false
        });
        if let Some(renderer) = self.renderer.as_mut() {
            renderer.retain_targets(&sizes[..used]);
        }
        // The main scene's own item list must not drop the posed meshes only a frame draws.
        main.keep_skins(self.slots.values().flat_map(|slot| slot.meshes.iter().copied()));
        changed
    }

    pub(super) fn has_world(&self) -> bool {
        !self.placed.is_empty()
    }

    pub(super) fn append_world(&self, listed: &mut Vec<(Ref, [u32; 2])>) {
        listed.extend(self.placed.iter().map(|p| (p.frame, p.size)));
    }

    pub(super) fn paint_world(&self, painter: &egui::Painter, area: egui::Rect) {
        for placed in &self.placed {
            if let Some(slot) = self.slots.get(&placed.frame).filter(|slot| slot.capture == self.capture) {
                painter.add(egui::Shape::mesh(placed.mesh(area, slot.id)));
            }
        }
    }

    fn world_candidates(&mut self, doc: &Doc, video: bool) -> bool {
        let mut recent = None;
        if let Some(last) = &mut self.world && last.serial == doc.serial {
            let in_window = video && last.at.elapsed() < WORLD_WINDOW;
            // Leave the log unread so the next still or expired window sees every deferred edit.
            if in_window && (last.remaining.is_none() || last.checked >= MAX_WORLD_CHECK) {
                return !last.frames.is_empty();
            }
            match self.tree.read(doc) {
                TreeRead::Unchanged => return !last.frames.is_empty(),
                TreeRead::Changes(edits) if last.reuse_after(doc, edits.iter().map(|edit| edit.r)) => {
                    return !last.frames.is_empty();
                }
                _ => {}
            }
            if in_window {
                recent = Some((last.at, last.checked));
            }
        } else {
            let _ = self.tree.read(doc);
        }
        let mut next = world_frames(doc);
        // Small scans share one window. A costly scan gets the full cooldown.
        if let Some((at, checked)) = recent && next.remaining.is_some() && next.checked < MAX_WORLD_CHECK {
            next.at = at;
            next.checked += checked;
        }
        let found = !next.frames.is_empty();
        self.world = Some(next);
        found
    }

    /// Count candidates without a safe projection. The shared HUD budget counts overflow.
    pub(super) fn in_world(&mut self, doc: &Doc, camera: &Camera, size: [u32; 2], video: bool) -> usize {
        self.placed.clear();
        if !self.world_candidates(doc, video) {
            return 0;
        }
        let frames = &self.world.as_ref().unwrap().frames;
        let aspect = size[0] as f32 / size[1] as f32;
        let projection = camera.view_proj(aspect);
        let mut omitted = 0;
        for &(gui, frame) in frames {
            let Some(at) = anchor(doc, gui) else { continue };
            let limit = number(doc, gui, "MaxDistance", 0.);
            let far = limit > 0. && camera.position.distance(at) > limit;
            let point = projection.project_point3(at);
            if far || (at - camera.position).dot(camera.forward()) <= 0.1 || !point.is_finite()
                || point.x.abs() > 1. || point.y.abs() > 1. || !displayed(doc, gui, frame)
                || current_camera(doc, frame).is_none() || !has_part(doc, frame)
            {
                continue;
            }
            match placement(doc, gui, frame, camera, size) {
                Some(p) => self.placed.push(p),
                None => omitted += 1,
            }
        }
        self.placed.sort_by(|a, b| b.origin.w.total_cmp(&a.origin.w));
        omitted
    }
}

fn clamp(size: [u32; 2]) -> [u32; 2] {
    let long = size[0].max(size[1]).max(1);
    if long <= MAX_SIDE {
        return size.map(|side| side.max(1));
    }
    size.map(|side| (u64::from(side) * u64::from(MAX_SIDE)).div_ceil(u64::from(long)).clamp(1, u64::from(MAX_SIDE)) as u32)
}

// Studio lights a GuiScene with the square of the colour property.
fn squared(doc: &Doc, r: Ref, name: &str, default: f32) -> [f32; 3] {
    let rgb = match doc.get_prop(r, name) {
        Some(Variant::Color3(c)) => [c.r, c.g, c.b],
        Some(Variant::Color3uint8(c)) => [c.r, c.g, c.b].map(|v| f32::from(v) / 255.),
        _ => [default; 3],
    };
    rgb.map(|v| v * v)
}

fn current_camera(doc: &Doc, frame: Ref) -> Option<Ref> {
    let Some(Variant::Ref(camera)) = doc.get_prop(frame, "CurrentCamera") else { return None };
    (camera.is_some() && doc.is_a(camera, "Camera")).then_some(camera)
}

fn view(doc: &Doc, frame: Ref, camera: Ref) -> (Camera, GuiScene) {
    let (position, rotation) = scene::cframe_of(&doc.dom, camera, "CFrame").unwrap_or((Vec3::ZERO, glam::Mat3::IDENTITY));
    let fov = match doc.get_prop(camera, "FieldOfView") {
        Some(Variant::Float32(v)) if v.is_finite() => v,
        _ => 70.,
    };
    let light_direction = match doc.get_prop(frame, "LightDirection") {
        Some(Variant::Vector3(v)) => Vec3::new(v.x, v.y, v.z),
        _ => Vec3::splat(-1.),
    };
    (
        Camera::from_cframe(position, rotation, fov.clamp(1., 120.)),
        GuiScene {
            ambient: squared(doc, frame, "Ambient", 200. / 255.),
            light_color: squared(doc, frame, "LightColor", 140. / 255.),
            light_direction,
        },
    )
}

fn outside_frame(doc: &Doc, part: Ref, view: kiu_render::ViewportCull) -> bool {
    let Some((at, _)) = scene::cframe_of(&doc.dom, part, "CFrame") else { return false };
    let size = vector(doc, part, "Size");
    size.length_squared() > 0.0 && !view.visible(at.extend(size.length() * 0.5).to_array())
}

// Keep one slice per unfinished branch. Last child first determines which instances fit the budget.
struct Branches<'a, T> {
    siblings: &'a [Ref],
    parent: T,
    pending: Vec<(&'a [Ref], T)>,
}

impl<'a, T: Copy> Branches<'a, T> {
    fn new(siblings: &'a [Ref], parent: T) -> Self {
        Self { siblings, parent, pending: Vec::new() }
    }

    fn pop(&mut self) -> Option<(Ref, T)> {
        if self.siblings.is_empty() {
            (self.siblings, self.parent) = self.pending.pop()?;
        }
        let (&r, rest) = self.siblings.split_last()?;
        self.siblings = rest;
        Some((r, self.parent))
    }

    fn descend(&mut self, children: &'a [Ref], parent: T) {
        if !children.is_empty() {
            if !self.siblings.is_empty() {
                self.pending.push((self.siblings, self.parent));
            }
            self.siblings = children;
            self.parent = parent;
        }
    }
}

/// Everything under `frame`, or None past the instance bound.
fn build_under(
    doc: &Doc, frame: Ref, variants: &scene::Variants, assets: &mut dyn scene::Assets, view: kiu_render::ViewportCull,
) -> Option<scene::SceneBuild> {
    let mut out = scene::SceneBuild::default();
    let mut stack = Branches::new(doc.children_of(frame), ());
    let mut read = 0;
    while let Some((r, _)) = stack.pop() {
        read += 1;
        if read > MAX_INSTANCES {
            return None;
        }
        stack.descend(doc.children_of(r), ());
        let loading = out.loading;
        scene::build_instance(&doc.dom, r, variants, assets, &mut out);
        if out.loading > loading && outside_frame(doc, r, view) {
            out.missing_meshes = out.missing_meshes.saturating_sub(out.loading - loading);
            out.loading = loading;
        }
    }
    Some(out)
}

struct WorldFrames {
    serial: u64,
    at: Instant,
    checked: usize,
    roots: [Option<Ref>; 2],
    // None for a truncated scan. Adding nodes could push a cached preview beyond MAX_WORLD.
    remaining: Option<usize>,
    frames: Vec<(Ref, Ref)>,
}

fn world_roots(doc: &Doc) -> [Option<Ref>; 2] {
    ["Workspace", "Players"].map(|name| doc.service(name))
}

impl WorldFrames {
    fn reuse_after(&mut self, doc: &Doc, edits: impl Iterator<Item = Ref>) -> bool {
        let Some(remaining) = self.remaining else { return false };
        if self.roots != world_roots(doc) {
            return false;
        }
        // A moved or newly attached branch can bring a preview anywhere in its subtree.
        let mut read = 0;
        let mut removed = false;
        for root in edits {
            let mut stack = Branches::new(std::slice::from_ref(&root), ());
            while let Some((r, _)) = stack.pop() {
                read += 1;
                self.checked += 1;
                if read > MAX_WORLD_CHECK || read > remaining {
                    return false;
                }
                let Some(node) = doc.get(r) else {
                    removed = true;
                    continue;
                };
                if doc.is_a(r, "ViewportFrame") {
                    return false;
                }
                stack.descend(node.children(), ());
            }
        }
        // A destroyed ancestor may be the only edit logged for a removed preview.
        if removed && self.frames.iter().any(|&(_, frame)| doc.get(frame).is_none()) {
            return false;
        }
        self.remaining = Some(remaining - read);
        true
    }
}

fn world_frames(doc: &Doc) -> WorldFrames {
    #[derive(Clone, Copy)]
    enum Kind { Frame, Gui, Other }

    let mut found = Vec::new();
    let mut classes = HashMap::new();
    let roots = world_roots(doc);
    let services: Vec<_> = roots.into_iter().flatten().collect();
    let mut stack = Branches::new(&services, Ref::none());
    let mut read = 0;
    while let Some((r, gui)) = stack.pop() {
        read += 1;
        if read > MAX_WORLD || found.len() >= MAX_WORLD_FRAMES {
            break;
        }
        let Some(node) = doc.get(r) else { continue };
        let children = node.children();
        if gui.is_none() && children.is_empty() {
            continue;
        }
        let kind = if let Some(&kind) = classes.get(&node.class) {
            kind
        } else {
            let kind = if doc.is_a(r, "ViewportFrame") {
                Kind::Frame
            } else if doc.is_a(r, "BillboardGui") || doc.is_a(r, "SurfaceGui") {
                Kind::Gui
            } else {
                Kind::Other
            };
            if classes.len() < 256 {
                classes.insert(node.class, kind);
            }
            kind
        };
        // A frame's own world holds no GUI of the place's.
        if matches!(kind, Kind::Frame) {
            if gui.is_some() {
                found.push((gui, r));
            }
            continue;
        }
        let gui = if gui.is_none() && matches!(kind, Kind::Gui) { r } else { gui };
        stack.descend(children, gui);
    }
    WorldFrames {
        serial: doc.serial,
        at: Instant::now(),
        checked: read,
        roots,
        remaining: if found.len() < MAX_WORLD_FRAMES { MAX_WORLD.checked_sub(read) } else { None },
        frames: found,
    }
}

fn adornee(doc: &Doc, gui: Ref) -> Ref {
    match doc.get_prop(gui, "Adornee") {
        Some(Variant::Ref(r)) if r.is_some() => r,
        _ => doc.parent_of(gui),
    }
}

/// Where a world GUI stands: its Adornee, else its parent, when that is a part or sits on one.
fn anchor(doc: &Doc, gui: Ref) -> Option<Vec3> {
    let mut host = adornee(doc, gui);
    if doc.is_a(host, "Attachment") {
        host = doc.parent_of(host);
    }
    if !doc.is_a(host, "BasePart") {
        return None;
    }
    scene::cframe_of(&doc.dom, host, "CFrame").map(|(position, _)| position)
}

struct Placement {
    frame: Ref,
    size: [u32; 2],
    origin: Vec4,
    across: Vec4,
    down: Vec4,
    tint: egui::Color32,
}

impl Placement {
    fn mesh(&self, area: egui::Rect, texture: egui::TextureId) -> egui::Mesh {
        let mut mesh = egui::Mesh::with_texture(texture);
        // egui interpolates UVs in screen space. Subdivide only oblique surfaces.
        let n: u32 = if self.across.w.abs() + self.down.w.abs() > 0.001 { 8 } else { 1 };
        mesh.vertices.reserve_exact(((n + 1) * (n + 1)) as usize);
        mesh.indices.reserve_exact((6 * n * n) as usize);
        for y in 0..=n {
            for x in 0..=n {
                let uv = egui::pos2(x as f32 / n as f32, y as f32 / n as f32);
                let p = self.origin + self.across * uv.x + self.down * uv.y;
                let pos = area.center() + egui::vec2(area.width() * p.x, -area.height() * p.y) * (0.5 / p.w);
                mesh.vertices.push(egui::epaint::Vertex { pos, uv, color: self.tint });
                if x < n && y < n {
                    let i = y * (n + 1) + x;
                    let j = i + n + 1;
                    mesh.indices.extend_from_slice(&[i, i + 1, j, j, i + 1, j + 1]);
                }
            }
        }
        mesh
    }
}

fn vector(doc: &Doc, r: Ref, name: &str) -> Vec3 {
    match doc.get_prop(r, name) {
        Some(Variant::Vector3(v)) => Vec3::new(v.x, v.y, v.z),
        _ => Vec3::ZERO,
    }
}

fn number(doc: &Doc, r: Ref, name: &str, default: f32) -> f32 {
    match doc.get_prop(r, name) {
        Some(Variant::Float32(v)) => v,
        Some(Variant::Float64(v)) => v as f32,
        _ => default,
    }
}

// WorldGuis owns the depth-tested pass. Only an unoccluded, simple layer can
// be composited after it without covering an intervening part or UI element.
fn placement(doc: &Doc, gui: Ref, frame: Ref, camera: &Camera, size: [u32; 2]) -> Option<Placement> {
    let host = adornee(doc, gui);
    if !matches!(doc.get_prop(gui, "AlwaysOnTop"), Some(Variant::Bool(true)))
        || !doc.is_a(host, "BasePart") || doc.parent_of(frame) != gui
        || number(doc, frame, "Rotation", 0.) != 0.
        || doc.children_of(gui).len() > 128 || doc.children_of(frame).len() > 4096
        || doc.children_of(gui).iter().chain(doc.children_of(frame)).any(|&child| {
            child != frame && (doc.is_a(child, "GuiObject") || doc.is_a(child, "UIComponent"))
        })
    {
        return None;
    }
    let (at, rotation) = scene::cframe_of(&doc.dom, host, "CFrame")?;
    let screen = glam::Vec2::new(size[0] as f32, size[1] as f32);
    let projection = camera.view_proj(screen.x / screen.y);
    let (center, across, down, canvas) = if doc.is_a(gui, "BillboardGui") {
        let Some(Variant::UDim2(s)) = doc.get_prop(gui, "Size") else { return None };
        if matches!(doc.get_prop(gui, "PlayerToHideFrom"), Some(Variant::Ref(player)) if player.is_some())
            || vector(doc, gui, "ExtentsOffset") != Vec3::ZERO || vector(doc, gui, "ExtentsOffsetWorldSpace") != Vec3::ZERO
            || matches!(doc.get_prop(gui, "SizeOffset"), Some(Variant::Vector2(v)) if v.x != 0. || v.y != 0.)
        {
            return None;
        }
        let shift = vector(doc, gui, "StudsOffset");
        let at = at + vector(doc, gui, "StudsOffsetWorldSpace") + camera.right() * shift.x
            + camera.up() * shift.y - camera.forward() * shift.z;
        let center = projection * at.extend(1.);
        let pixels = screen.y * 0.5 / ((camera.fov_y_deg.to_radians() * 0.5).tan() * center.w);
        let canvas = glam::Vec2::new(s.x.scale * pixels + s.x.offset as f32, s.y.scale * pixels + s.y.offset as f32);
        let clip = canvas / screen * (2. * center.w);
        (center, Vec4::X * clip.x, -Vec4::Y * clip.y, canvas)
    } else {
        let face = match doc.get_prop(gui, "Face") {
            Some(Variant::Enum(e)) => e.to_u32(),
            None => 5,
            _ => return None,
        };
        let (normal, up) = match face {
            0 => (Vec3::X, Vec3::Y),
            1 => (Vec3::Y, Vec3::NEG_Z),
            2 => (Vec3::Z, Vec3::Y),
            3 => (Vec3::NEG_X, Vec3::Y),
            4 => (Vec3::NEG_Y, Vec3::Z),
            5 => (Vec3::NEG_Z, Vec3::Y),
            _ => return None,
        };
        let part = vector(doc, host, "Size");
        let right = up.cross(normal);
        let face = at + rotation * (normal * part * 0.5);
        if (camera.position - face).dot(rotation * normal) <= 0. {
            return None;
        }
        let extent = glam::Vec2::new(part.dot(right.abs()), part.dot(up.abs()));
        let canvas = match doc.get_prop(gui, "SizingMode") {
            Some(Variant::Enum(mode)) if mode.to_u32() == 0 => match doc.get_prop(gui, "CanvasSize") {
                Some(Variant::Vector2(v)) => glam::Vec2::new(v.x, v.y),
                _ => glam::Vec2::new(800., 600.),
            },
            _ => extent * number(doc, gui, "PixelsPerStud", 50.),
        };
        (projection * face.extend(1.), projection * (rotation * (right * extent.x)).extend(0.),
            projection * (rotation * (-up * extent.y)).extend(0.), canvas)
    };
    if !canvas.is_finite() || canvas.min_element() < 1. || canvas.max_element() > 65_536. {
        return None;
    }
    let relative = |u: rbx_types::UDim2| glam::Vec2::new(u.x.scale, u.y.scale)
        + glam::Vec2::new(u.x.offset as f32, u.y.offset as f32) / canvas;
    let extent = match doc.get_prop(frame, "Size") {
        Some(Variant::UDim2(u)) => relative(u),
        _ => return None,
    };
    let mut start = match doc.get_prop(frame, "Position") {
        Some(Variant::UDim2(u)) => relative(u),
        _ => glam::Vec2::ZERO,
    };
    if let Some(Variant::Vector2(v)) = doc.get_prop(frame, "AnchorPoint") {
        start -= glam::Vec2::new(v.x, v.y) * extent;
    }
    if !start.is_finite() || !extent.is_finite() || start.min_element() < -0.0001
        || extent.min_element() <= 0. || (start + extent).max_element() > 1.0001
    {
        return None;
    }
    let origin = center + across * (start.x - 0.5) + down * (start.y - 0.5);
    let (across, down) = (across * extent.x, down * extent.y);
    let corners = [origin, origin + across, origin + down, origin + across + down];
    if corners.iter().any(|v| !v.is_finite() || v.w <= 0.1 || v.x.abs() > v.w * 16. || v.y.abs() > v.w * 16.) {
        return None;
    }
    let size = (canvas * extent).to_array().map(|v| v.round().max(1.) as u32);
    let [r, g, b] = match doc.get_prop(frame, "ImageColor3") {
        Some(Variant::Color3(c)) => [c.r, c.g, c.b].map(|v| (v * 255.).round() as u8),
        Some(Variant::Color3uint8(c)) => [c.r, c.g, c.b],
        _ => [255; 3],
    };
    let alpha = (255. * (1. - number(doc, frame, "ImageTransparency", 0.))).round() as u8;
    let tint = egui::Color32::from_rgba_unmultiplied(r, g, b, alpha);
    Some(Placement { frame, size, origin, across, down, tint })
}

fn off(doc: &Doc, r: Ref, name: &str) -> bool {
    matches!(doc.get_prop(r, name), Some(Variant::Bool(false)))
}

fn displayed(doc: &Doc, gui: Ref, frame: Ref) -> bool {
    if off(doc, gui, "Enabled") || matches!(doc.get_prop(frame, "ImageTransparency"), Some(Variant::Float32(t)) if t >= 1.) {
        return false;
    }
    let mut at = frame;
    for _ in 0..256 {
        if at == gui {
            return true;
        }
        if at.is_none() || off(doc, at, "Visible") {
            return false;
        }
        at = doc.parent_of(at);
    }
    false
}

fn has_part(doc: &Doc, frame: Ref) -> bool {
    let mut stack = Branches::new(doc.children_of(frame), ());
    let mut read = 0;
    while let Some((r, _)) = stack.pop() {
        read += 1;
        if read > 4096 {
            return false;
        }
        if doc.is_a(r, "BasePart") {
            return true;
        }
        stack.descend(doc.children_of(r), ());
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::InstanceBuilder;

    struct ViewportDir(std::path::PathBuf);

    impl ViewportDir {
        fn new() -> Self {
            #[cfg_attr(not(unix), allow(unused_mut))]
            let mut builder = std::fs::DirBuilder::new();
            #[cfg(unix)]
            {
                use std::os::unix::fs::DirBuilderExt;
                builder.mode(0o700);
            }
            for _ in 0..8 {
                let path = crate::engine::temporary("viewport");
                match builder.create(&path) {
                    Ok(()) => return Self(path),
                    Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
                    Err(error) => panic!("cannot reserve a viewport test directory: {error}"),
                }
            }
            panic!("viewport test directory names exhausted");
        }
    }

    impl Drop for ViewportDir {
        fn drop(&mut self) {
            if let Err(error) = std::fs::remove_dir_all(&self.0)
                && error.kind() != std::io::ErrorKind::NotFound && !std::thread::panicking()
            {
                panic!("cannot remove the viewport test directory: {error}");
            }
        }
    }

    #[test]
    fn viewport_directories_are_exclusive_and_cleaned_independently() {
        let first = ViewportDir::new();
        let second = ViewportDir::new();
        let path = first.0.clone();
        assert_ne!(path, second.0);
        std::fs::File::create_new(path.join("frame-001.png")).unwrap();
        drop(first);
        assert!(!path.try_exists().unwrap());
        assert!(second.0.is_dir());
    }

    struct NoAssets;
    impl scene::Assets for NoAssets {
        fn mesh(&mut self, _id: u64) -> Option<scene::MeshInfo> {
            None
        }
        fn texture(&mut self, _content: &str) -> Option<u64> {
            None
        }
    }

    fn cframe(x: f32, y: f32, z: f32) -> Variant {
        Variant::CFrame(rbx_types::CFrame::new(rbx_types::Vector3::new(x, y, z), rbx_types::Matrix3::identity()))
    }

    /// A ViewportFrame under `parent` whose camera at +Z looks at a red cube on the origin.
    fn red_cube(doc: &mut Doc, parent: Ref) -> (Ref, Ref) {
        let frame = doc.insert_builder(InstanceBuilder::new("ViewportFrame").with_name("Preview"), parent);
        let camera = doc.insert_builder(InstanceBuilder::new("Camera").with_property("CFrame", cframe(0., 0., 8.)), frame);
        doc.set_prop(frame, "CurrentCamera", Some(Variant::Ref(camera)));
        let cube = doc.create("Part", frame);
        doc.set_prop(cube, "CFrame", Some(cframe(0., 0., 0.)));
        doc.set_prop(cube, "Size", Some(Variant::Vector3(rbx_types::Vector3::new(2., 2., 2.))));
        doc.set_prop(cube, "Color", Some(Variant::Color3(rbx_types::Color3::new(1., 0., 0.))));
        (frame, cube)
    }

    #[test]
    fn a_frame_is_seen_through_its_own_camera_and_light() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui"), root);
        let (frame, _) = red_cube(&mut doc, gui);
        let (camera, light) = view(&doc, frame, current_camera(&doc, frame).unwrap());
        assert!(camera.position.distance(Vec3::new(0., 0., 8.)) < 1e-4);
        assert!(camera.forward().dot(Vec3::NEG_Z) > 0.999);
        // Studio's defaults: Ambient 200, LightColor 140, LightDirection (-1, -1, -1).
        assert!((light.ambient[0] - (200.0f32 / 255.).powi(2)).abs() < 1e-5);
        assert!((light.light_color[1] - (140.0f32 / 255.).powi(2)).abs() < 1e-5);
        assert_eq!(light.light_direction, Vec3::splat(-1.));
        doc.set_prop(frame, "Ambient", Some(Variant::Color3(rbx_types::Color3::new(0.5, 1., 0.))));
        doc.set_prop(frame, "LightDirection", Some(Variant::Vector3(rbx_types::Vector3::new(0., -1., 0.))));
        let (_, light) = view(&doc, frame, current_camera(&doc, frame).unwrap());
        assert_eq!(light.ambient, [0.25, 1., 0.]);
        assert_eq!(light.light_direction, Vec3::NEG_Y);
        doc.set_prop(frame, "CurrentCamera", Some(Variant::Ref(Ref::none())));
        assert!(current_camera(&doc, frame).is_none());
    }

    #[test]
    fn a_mesh_can_start_a_fit_but_only_a_finished_fit_invalidates_the_preview() {
        let mut lacking = Lacking::default();
        let model = Ref::new();
        lacking.fitting.insert(model);
        let before = Some([1, 2]);
        assert!(!fits_changed(before, [1, 2], &lacking, |_| unreachable!()));
        let mut started = false;
        assert!(!fits_changed(before, [2, 2], &lacking, |who| {
            started = who == model;
            true
        }));
        assert!(started);
        assert!(!fits_changed(before, [1, 3], &lacking, |_| true));
        assert!(fits_changed(before, [1, 3], &lacking, |_| false));
        assert!(!fits_changed(None, [2, 3], &lacking, |_| unreachable!()));
    }

    #[test]
    fn only_the_preview_camera_decides_whether_a_fit_can_delay_the_frame() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let (frame, part) = red_cube(&mut doc, root);
        let (camera, _) = view(&doc, frame, current_camera(&doc, frame).unwrap());
        let cull = kiu_render::ViewportCull::for_camera(&camera, [120, 120]);
        assert!(!outside_frame(&doc, part, cull));
        doc.set_prop(part, "CFrame", Some(cframe(1000., 0., 0.)));
        assert!(outside_frame(&doc, part, cull));
    }

    #[test]
    fn the_red_cube_under_a_frame_becomes_its_scene() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui"), root);
        let (frame, cube) = red_cube(&mut doc, gui);
        let model = doc.create("WorldModel", frame);
        let nested = doc.create("Part", model);
        doc.set_prop(nested, "CFrame", Some(cframe(4., 0., 0.)));
        let variants = scene::Variants::collect(&doc.dom);
        let (camera, _) = view(&doc, frame, current_camera(&doc, frame).unwrap());
        let cull = kiu_render::ViewportCull::for_camera(&camera, [120, 120]);
        let build = build_under(&doc, frame, &variants, &mut NoAssets, cull).unwrap();
        assert_eq!(build.items.len(), 2);
        let index = build.refs.iter().position(|r| *r == cube).unwrap();
        let item = &build.items[index];
        assert!(item.color[0] > 0.9 && item.color[1] < 0.1 && item.color[2] < 0.1);
        assert!(item.position.length() < 1e-4);
        // The baseplate of the place is not part of the frame's world.
        assert!(build.refs.iter().all(|r| *r == cube || *r == nested));
    }

    #[test]
    fn sizes_follow_studio_s_limit_and_keep_the_shape() {
        assert_eq!(clamp([0, 0]), [1, 1]);
        assert_eq!(clamp([640, 360]), [640, 360]);
        assert_eq!(clamp([2048, 1024]), [1024, 512]);
        assert_eq!(clamp([4096, 1]), [1024, 1]);
        assert_eq!(clamp([u32::MAX, u32::MAX]), [1024, 1024]);
    }

    #[test]
    fn a_world_without_previews_skips_leaf_edits_and_notices_an_incoming_gui() {
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let ws = doc.service("Workspace").unwrap();
        let folder = doc.create("Folder", Ref::none());
        let gui = doc.create("SurfaceGui", folder);
        let preview = doc.create("ViewportFrame", gui);
        let mut frames = Frames::default();
        assert!(!frames.world_candidates(&doc, false));
        let first = frames.world.as_ref().unwrap().remaining.unwrap();
        let part = doc.create("Part", ws);
        assert!(!frames.world_candidates(&doc, false));
        doc.set_parent(part, Ref::none());
        assert!(!frames.world_candidates(&doc, false));
        assert!(frames.world.as_ref().unwrap().remaining.unwrap() < first);
        doc.set_parent(folder, ws);
        assert!(frames.world_candidates(&doc, false));
        assert_eq!(frames.world.as_ref().unwrap().frames, [(gui, preview)]);
        doc.destroy(folder);
        assert!(!frames.world_candidates(&doc, false));
    }

    #[test]
    fn consecutive_frames_ignore_unrelated_branches_and_follow_preview_moves() {
        let (mut doc, gui, frame, camera) = world_cube("BillboardGui");
        let ws = doc.service("Workspace").unwrap();
        let host = doc.parent_of(gui);
        let mut frames = Frames::default();
        let size = [256, 256];
        assert_eq!(frames.in_world(&doc, &camera, size, true), 0);
        assert_eq!(frames.placed[0].frame, frame);
        let first = frames.world.as_ref().unwrap().remaining.unwrap();
        let extra = doc.create("Model", ws);
        doc.create("Part", extra);
        assert!(frames.world_candidates(&doc, true));
        doc.set_parent(extra, Ref::none());
        assert!(frames.world_candidates(&doc, true));
        assert!(frames.world.as_ref().unwrap().remaining.unwrap() < first);
        doc.set_parent(host, Ref::none());
        assert_eq!(frames.in_world(&doc, &camera, size, true), 0);
        assert!(!frames.has_world());
        doc.set_parent(host, ws);
        assert_eq!(frames.in_world(&doc, &camera, size, true), 0);
        assert_eq!(frames.placed[0].frame, frame);
        doc.destroy(host);
        assert!(!frames.world_candidates(&doc, true));
    }

    #[test]
    fn busy_video_scans_leave_edits_for_the_next_window_or_still() {
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let ws = doc.service("Workspace").unwrap();
        let gui = doc.create("SurfaceGui", ws);
        let mut frames = Frames::default();
        assert!(!frames.world_candidates(&doc, true));

        let preview = doc.create("ViewportFrame", gui);
        let last = frames.world.as_mut().unwrap();
        last.checked = MAX_WORLD_CHECK - 1;
        let at = Instant::now();
        last.at = at;
        assert!(frames.world_candidates(&doc, true));
        let last = frames.world.as_ref().unwrap();
        assert_eq!(last.at, at);
        assert!(last.checked >= MAX_WORLD_CHECK);
        doc.destroy(preview);
        assert!(frames.world_candidates(&doc, true));
        frames.world.as_mut().unwrap().at = Instant::now() - WORLD_WINDOW;
        assert!(!frames.world_candidates(&doc, true));

        doc.create("ViewportFrame", gui);
        let last = frames.world.as_mut().unwrap();
        last.remaining = None;
        last.at = Instant::now();
        assert!(!frames.world_candidates(&doc, true));
        assert!(frames.world_candidates(&doc, false));
        frames.world.as_mut().unwrap().remaining = None;
        let other = Doc::new(kiu_core::io::new_place(false));
        assert!(!frames.world_candidates(&other, true));
    }

    #[test]
    fn world_edits_rescan_when_the_previous_prefix_could_overflow() {
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let ws = doc.service("Workspace").unwrap();
        let mut scan = world_frames(&doc);
        let model = doc.create("Model", ws);
        doc.create("Part", model);
        scan.remaining = Some(1);
        assert!(!scan.reuse_after(&doc, [model].into_iter()));
        scan.remaining = None;
        assert!(!scan.reuse_after(&doc, [model].into_iter()));
    }

    #[test]
    fn a_moved_preview_keeps_the_same_order_and_gui_as_a_fresh_scan() {
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let ws = doc.service("Workspace").unwrap();
        let first = doc.create("SurfaceGui", ws);
        let unrelated = doc.create("Part", first);
        let frame = doc.create("ViewportFrame", first);
        doc.create("ViewportFrame", first);
        let second = doc.create("BillboardGui", ws);
        let mut frames = Frames::default();
        assert!(frames.world_candidates(&doc, false));
        doc.destroy(unrelated);
        assert!(frames.world_candidates(&doc, false));
        assert_eq!(frames.world.as_ref().unwrap().frames, world_frames(&doc).frames);
        doc.set_parent(frame, second);
        assert!(frames.world_candidates(&doc, false));
        assert_eq!(frames.world.as_ref().unwrap().frames, world_frames(&doc).frames);
        assert_eq!(frames.world.as_ref().unwrap().frames[0], (second, frame));
    }

    #[test]
    fn world_scan_preserves_gui_scope_and_skips_a_previews_own_world() {
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let root = doc.root();
        let ws = doc.service("Workspace").unwrap();
        let players = doc.service("Players").unwrap_or_else(|| doc.create("Players", root));
        let gui = doc.create("SurfaceGui", ws);
        let first = doc.create("ViewportFrame", gui);
        let nested = doc.create("BillboardGui", gui);
        let second = doc.create("ViewportFrame", nested);
        let internal = doc.create("SurfaceGui", second);
        doc.create("ViewportFrame", internal);
        doc.create("ViewportFrame", ws);
        let other = doc.create("BillboardGui", players);
        let third = doc.create("ViewportFrame", other);
        let scan = world_frames(&doc);
        assert!(scan.remaining.is_some());
        assert_eq!(scan.frames, [(other, third), (gui, second), (gui, first)]);
    }

    #[test]
    fn world_scan_caps_the_same_last_child_first_prefix() {
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let ws = doc.service("Workspace").unwrap();
        let gui = doc.create("SurfaceGui", ws);
        let frames: Vec<_> = (0..=MAX_WORLD_FRAMES).map(|_| doc.create("ViewportFrame", gui)).collect();
        let scan = world_frames(&doc);
        assert!(scan.remaining.is_none());
        assert_eq!(scan.frames.len(), MAX_WORLD_FRAMES);
        assert!(scan.frames.iter().copied().eq(frames[1..].iter().rev().map(|&r| (gui, r))));
    }

    #[test]
    fn a_frame_in_a_world_gui_is_counted_as_not_drawn_only_when_it_would_show() {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let ws = doc.service("Workspace").unwrap();
        let post = doc.create("Part", ws);
        doc.set_prop(post, "CFrame", Some(cframe(0., 0., 0.)));
        let gui = doc.insert_builder(InstanceBuilder::new("BillboardGui"), post);
        let (frame, cube) = red_cube(&mut doc, gui);
        let mut camera = Camera { position: Vec3::new(0., 0., 20.), ..Default::default() };
        camera.look_at(Vec3::ZERO);
        let mut frames = Frames::default();
        assert_eq!(frames.in_world(&doc, &camera, [640, 640], false), 1);
        // Behind the camera, hidden, empty or without a camera of its own it would not show in Studio.
        let mut away = Camera { position: Vec3::new(0., 0., 20.), ..Default::default() };
        away.look_at(Vec3::new(0., 0., 40.));
        assert_eq!(frames.in_world(&doc, &away, [640, 640], false), 0);
        doc.set_prop(gui, "Enabled", Some(Variant::Bool(false)));
        assert_eq!(frames.in_world(&doc, &camera, [640, 640], false), 0);
        doc.set_prop(gui, "Enabled", Some(Variant::Bool(true)));
        doc.set_prop(gui, "MaxDistance", Some(Variant::Float32(5.)));
        assert_eq!(frames.in_world(&doc, &camera, [640, 640], false), 0);
        doc.set_prop(gui, "MaxDistance", Some(Variant::Float32(0.)));
        doc.set_prop(frame, "Visible", Some(Variant::Bool(false)));
        assert_eq!(frames.in_world(&doc, &camera, [640, 640], false), 0);
        doc.set_prop(frame, "Visible", Some(Variant::Bool(true)));
        assert_eq!(frames.in_world(&doc, &camera, [640, 640], false), 1);
        doc.set_parent(cube, ws);
        assert_eq!(frames.in_world(&doc, &camera, [640, 640], false), 0);
        // A HUD frame is drawn by `update`, never counted here.
        let hud = doc.insert_builder(InstanceBuilder::new("ScreenGui"), ws);
        red_cube(&mut doc, hud);
        assert_eq!(frames.in_world(&doc, &camera, [640, 640], false), 0);
    }

    fn world_cube(layer: &str) -> (Doc, Ref, Ref, Camera) {
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let materials = doc.service("MaterialService").unwrap_or_else(|| doc.create("MaterialService", root));
        doc.set_prop(materials, "Use2022Materials", Some(Variant::Bool(false)));
        let ws = doc.service("Workspace").unwrap();
        let post = doc.create("Part", ws);
        doc.set_prop(post, "CFrame", Some(cframe(12., 10., 0.)));
        doc.set_prop(post, "Size", Some(Variant::Vector3(rbx_types::Vector3::new(6., 6., 1.))));
        let gui = doc.insert_builder(InstanceBuilder::new(layer), post);
        doc.set_prop(gui, "AlwaysOnTop", Some(Variant::Bool(true)));
        let square = |scale, offset| {
            let side = rbx_types::UDim::new(scale, offset);
            Variant::UDim2(rbx_types::UDim2::new(side, side))
        };
        if layer == "SurfaceGui" {
            doc.set_prop(gui, "Face", Some(Variant::Enum(rbx_types::Enum::from_u32(2))));
        } else {
            doc.set_prop(gui, "Size", Some(square(0., 96)));
        }
        let (frame, _) = red_cube(&mut doc, gui);
        doc.set_prop(frame, "Size", Some(square(1., 0)));
        let mut camera = Camera { position: Vec3::new(12., 10., 12.), ..Default::default() };
        camera.look_at(Vec3::new(12., 10., 0.));
        (doc, gui, frame, camera)
    }

    #[test]
    fn simple_world_previews_project_under_the_hud_and_unsafe_layers_stay_reported() {
        for layer in ["SurfaceGui", "BillboardGui"] {
            let (mut doc, gui, frame, camera) = world_cube(layer);
            let mut frames = Frames::default();
            let size = [256, 256];
            assert_eq!(frames.in_world(&doc, &camera, size, false), 0);
            assert_eq!(frames.placed.len(), 1);
            let area = egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(256., 256.));
            let mesh = frames.placed[0].mesh(area, egui::TextureId::User(7));
            assert_eq!(mesh.indices.len(), 6);
            assert!(mesh.vertices[0].pos.x < 128. && mesh.vertices[0].pos.y < 128.);
            assert!(mesh.vertices[3].pos.x > 128. && mesh.vertices[3].pos.y > 128.);
            assert_eq!(frames.placed[0].frame, frame);
            doc.set_prop(gui, "AlwaysOnTop", Some(Variant::Bool(false)));
            assert_eq!(frames.in_world(&doc, &camera, size, false), 1);
            assert!(!frames.has_world());
            doc.set_prop(gui, "AlwaysOnTop", Some(Variant::Bool(true)));
            doc.create("ImageLabel", gui);
            assert_eq!(frames.in_world(&doc, &camera, size, false), 1);
            assert!(!frames.has_world());
        }
    }

    #[test]
    #[ignore = "needs a GPU adapter"]
    fn a_pending_mesh_only_holds_a_picture_that_sees_it() {
        use super::super::Gpu;
        use kiu_engine::assets::*;
        use std::sync::{Arc, Mutex, mpsc};
        struct Delayed(Mutex<mpsc::Receiver<()>>);
        impl AssetSource for Delayed {
            fn fetch(&self, request: AssetRequest, deadline: Instant) -> AssetBytes {
                if request.key.id == 117 {
                    let _ = self.0.lock().unwrap().recv_timeout(deadline.saturating_duration_since(Instant::now()));
                }
                Err(AssetFailure::Permanent { status: 403 })
            }
        }
        crate::play::seal_test_engine();
        let directory = ViewportDir::new();
        let scope = AssetScope { account_id: 1, workspace: [2; 32], place_id: 0, universe_id: 0 };
        let stores = AssetStores::new(scope, directory.0.clone(), AssetBudget { ram_bytes: 1 << 20, disk_bytes: 0 });
        let (release, blocked) = mpsc::channel();
        let run = stores.begin(scope, Some(Arc::new(Delayed(Mutex::new(blocked))))).unwrap();
        let generation = kiu_render::headless_gpu(Instant::now() + Duration::from_secs(60)).unwrap();
        let mut gpu = Gpu::in_cache([0.; 4], None, Some(run.stores()), &directory.0, generation).unwrap();
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let place = doc.root();
        let materials = doc.service("MaterialService").unwrap_or_else(|| doc.create("MaterialService", place));
        doc.set_prop(materials, "Use2022Materials", Some(Variant::Bool(false)));
        let ws = doc.service("Workspace").unwrap();
        let part = doc.create("MeshPart", ws);
        doc.set_prop(part, "MeshId", Some(Variant::ContentId("rbxassetid://117".into())));
        doc.set_prop(part, "CFrame", Some(cframe(0., 10., 0.)));
        let mut camera = Camera { position: Vec3::new(0., 10., 9.), ..Default::default() };
        for visible in [false, true, false] {
            camera.look_at(Vec3::new(0., 10., if visible { 0. } else { 20. }));
            let changes = scene::Changes::drain(&mut doc);
            gpu.begin();
            // Allow local sky textures to settle while the mesh is behind the camera.
            let until = Instant::now() + if visible { Duration::ZERO } else { Duration::from_secs(20) };
            let missing = gpu.world(&doc, &camera, [96, 128], Some(0.), until, true, changes, &Default::default());
            assert!(gpu.scene.waiting() > 0);
            assert_eq!(gpu.scene.waiting_visible() > 0, visible);
            assert_eq!(gpu.awaiting > 0, visible);
            assert_eq!(missing["outside_view"], if visible { 0 } else { 1 });
        }
        drop(release);
    }

    #[test]
    #[ignore = "needs a GPU adapter"]
    fn incremental_frame_matches_a_fresh_picture_after_color_and_pose_edits() {
        use super::super::{Gpu, Shot};
        crate::play::seal_test_engine();
        let root = ViewportDir::new();
        let deadline = Instant::now() + Duration::from_secs(60);
        let generation = kiu_render::headless_gpu(deadline).unwrap();
        let fresh = || Gpu::in_cache([0.; 4], None, None, &root.0, generation.clone()).unwrap();
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let place = doc.root();
        let materials = doc.service("MaterialService").unwrap_or_else(|| doc.create("MaterialService", place));
        doc.set_prop(materials, "Use2022Materials", Some(Variant::Bool(false)));
        let ws = doc.service("Workspace").unwrap();
        let part = doc.create("Part", ws);
        let color = |r, b| Some(Variant::Color3(rbx_types::Color3::new(r, 0., b)));
        doc.set_prop(part, "Color", color(1., 0.));
        doc.set_prop(part, "Size", Some(Variant::Vector3(rbx_types::Vector3::new(4., 4., 2.))));
        doc.set_prop(part, "CFrame", Some(cframe(0., 10., 0.)));
        let mut camera = Camera { position: Vec3::new(0., 10., 9.), ..Default::default() };
        camera.look_at(Vec3::new(0., 10., 0.));
        let draw = |gpu: &mut Gpu, doc: &mut Doc| {
            let size = [96, 128];
            let area = egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(96., 128.));
            let changes = scene::Changes::drain(doc);
            gpu.begin();
            let until = Instant::now() + Duration::from_secs(2);
            gpu.world(doc, &camera, size, Some(0.), until, true, changes, &Default::default());
            let view = gpu.world.render(generation.device(), generation.queue(), size, &camera, &gpu.params);
            let (_, read) = gpu.compose(doc, view, area, size, &[], &Shot::default(), until, Some(0.)).unwrap();
            let mut pixels = Vec::new();
            gpu.read_pixels(read, &mut pixels, |_| deadline).unwrap();
            pixels
        };
        let mut gpu = fresh();
        let before = draw(&mut gpu, &mut doc);
        doc.set_prop(part, "Color", color(0., 1.));
        let recolored = draw(&mut gpu, &mut doc);
        assert!(recolored != before);
        doc.set_prop(part, "CFrame", Some(cframe(1., 10., 0.)));
        let moved = draw(&mut gpu, &mut doc);
        assert!(moved != recolored);
        drop(gpu);
        let rebuilt = draw(&mut fresh(), &mut doc);
        assert_eq!(rebuilt.len(), 96 * 128 * 4);
        assert!(moved == rebuilt, "incremental and fresh RGBA frames differ");

        let mut gpu = fresh();
        let mut snapshot = gpu.scene.snapshot(&mut doc);
        doc.set_prop(part, "CFrame", Some(cframe(0., 10., 0.)));
        assert!(draw(&mut gpu, &mut snapshot) == moved, "a later move leaked into the picture");
        let mut snapshot = gpu.scene.snapshot(&mut doc);
        doc.set_prop(part, "Color", color(1., 0.));
        assert!(draw(&mut gpu, &mut snapshot) == recolored, "the next picture missed a move");
        let mut snapshot = gpu.scene.snapshot(&mut doc);
        assert!(draw(&mut gpu, &mut snapshot) == before, "the next picture missed a color edit");
    }

    #[test]
    #[ignore = "explicit capture on a GPU adapter"]
    fn a_world_preview_draws_the_red_cube_in_the_final_png() {
        use super::super::{Gpu, Session, Shot};
        let root = ViewportDir::new();
        let mut session = Session::new(root.0.clone(), [256, 256], [0.; 4], Instant::now() + Duration::from_secs(60));
        session.cache = root.0.clone();
        let shot = Shot { from: Some([12., 10., 12.]), at: Some([12., 10., 0.]), ..Default::default() };
        for (index, layer) in ["SurfaceGui", "BillboardGui"].into_iter().enumerate() {
            let (doc, _, _, _) = world_cube(layer);
            session.capture(super::super::Source::Edit(&std::sync::Arc::new(doc)), &shot, 1, index as u32, None).unwrap();
            let info = session.shots.last().unwrap();
            assert_eq!(info["complete"], super::super::complete(info));
            let fields: Vec<_> = info.as_object().unwrap().keys().map(String::as_str)
                .filter(|&field| matches!(field, "missing" | "ui_pending")).collect();
            assert_eq!(fields, ["missing", "ui_pending"]);
            assert!(info["missing"].is_object());
            assert_eq!(info["viewport_frames"], 1);
            assert_eq!(info["viewport_frames_not_rendered"], 0);
            let expected = root.0.join(format!("frame-{:03}.png", index + 1));
            assert_eq!(std::path::Path::new(info["path"].as_str().unwrap()), expected.as_path());
            let pixels = image::open(expected).unwrap().to_rgba8();
            assert_eq!(pixels.dimensions(), (256, 256));
            let [r, g, b, _] = pixels.get_pixel(128, 128).0.map(i32::from);
            assert!(r > g + 40 && r > b + 40, "{layer}: no red cube at centre");
        }
        let deadline = session.deadline;
        let cache = root.0.clone();
        let first = session.driver.run(deadline, Instant::now(), true, || panic!(), |slot, _| {
            Ok(slot.take().unwrap().generation.generation())
        }).unwrap();
        session.driver.run(deadline, Instant::now(), true, || panic!(), move |_, _| {
            let generation = kiu_render::headless_gpu(deadline).unwrap();
            let next = Gpu::in_cache([0.; 4], None, None, &cache, generation).unwrap();
            assert_eq!(next.generation.generation(), first);
            assert!(next.target.is_none() && next.readback.is_none());
            Ok(())
        }).unwrap();
    }

    #[test]
    #[ignore = "needs a GPU adapter"]
    fn the_red_cube_is_drawn_into_the_frame_s_texture() {
        let (device, queue) = kiu_render::headless_device().expect("a GPU adapter");
        let root_dir = ViewportDir::new();
        let cache = &root_dir.0;
        let meshes = kiu_mesh::MeshStore::new(cache.join("meshes"));
        let textures = kiu_texture::TextureStore::new(cache.join("textures"));
        let csg = kiu_csg::CsgStore::new(cache.join("csg"));
        let fits = kiu_render::layered::FitStore::default();
        let mut main = SceneRenderer::new(&device);
        let mut painter = egui_wgpu::Renderer::new(&device, wgpu::TextureFormat::Rgba8Unorm, Default::default());
        let mut bounds = HashMap::new();
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        // Plain materials: the built-in maps would be fetched.
        let materials = doc.service("MaterialService").unwrap_or_else(|| doc.create("MaterialService", root));
        doc.set_prop(materials, "Use2022Materials", Some(Variant::Bool(false)));
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui"), root);
        let (frame, _) = red_cube(&mut doc, gui);
        let mut frames = Frames::default();
        let mut shown = HashMap::new();
        let mut draw = |frames: &mut Frames, doc: &Doc, shown: &mut HashMap<Ref, egui::TextureId>| {
            frames.begin();
            let host = Host {
                device: &device,
                queue: &queue,
                main: &mut main,
                meshes: &meshes,
                fits: &fits,
                textures: &textures,
                csg: &csg,
                bounds: &mut bounds,
                painter: &mut painter,
            };
            frames.update(doc, &[(frame, [64, 64])], host, shown)
        };
        assert!(draw(&mut frames, &doc, &mut shown));
        assert_eq!((frames.drawn, frames.not_rendered, frames.coming), (1, 0, 0));
        assert!(shown.contains_key(&frame));
        assert!(!draw(&mut frames, &doc, &mut shown));
        frames.slots.get_mut(&frame).unwrap().lacking.overflow = true;
        let mut missing = serde_json::json!({"meshes":0, "textures":0, "loading":0, "pending":0});
        frames.append_ids(&mut missing);
        assert_eq!(missing["tracking_limit"], true);
        assert!(!super::super::compare::world_ready(&missing));
        let texture = &frames.slots[&frame].texture;
        let buffer = device.create_buffer(&wgpu::BufferDescriptor {
            label: None,
            size: 64 * 64 * 4,
            usage: wgpu::BufferUsages::COPY_DST | wgpu::BufferUsages::MAP_READ,
            mapped_at_creation: false,
        });
        let mut encoder = device.create_command_encoder(&Default::default());
        encoder.copy_texture_to_buffer(
            texture.as_image_copy(),
            wgpu::TexelCopyBufferInfo {
                buffer: &buffer,
                layout: wgpu::TexelCopyBufferLayout { offset: 0, bytes_per_row: Some(64 * 4), rows_per_image: None },
            },
            wgpu::Extent3d { width: 64, height: 64, depth_or_array_layers: 1 },
        );
        queue.submit([encoder.finish()]);
        let slice = buffer.slice(..);
        let (tx, rx) = std::sync::mpsc::channel();
        slice.map_async(wgpu::MapMode::Read, move |result| {
            let _ = tx.send(result);
        });
        device.poll(wgpu::PollType::Wait { submission_index: None, timeout: Some(Duration::from_secs(30)) }).unwrap();
        rx.recv().unwrap().unwrap();
        let pixels = slice.get_mapped_range().unwrap().to_vec();
        let at = (32 * 64 + 32) * 4;
        let [r, g, b] = [pixels[at], pixels[at + 1], pixels[at + 2]].map(i32::from);
        assert!(r > g + 40 && r > b + 40, "centre pixel {r},{g},{b} is not the red cube");
        // The corner shows no cube.
        let [r, g, b] = [pixels[0], pixels[1], pixels[2]].map(i32::from);
        assert!(r <= g + 40 || r <= b + 40, "corner pixel {r},{g},{b}");
    }
}
