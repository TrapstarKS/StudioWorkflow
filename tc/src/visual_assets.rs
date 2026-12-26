//! What a capture still lacks: the assets its scene asked for and did not get, whether each can
//! still arrive, and the HUD images the picture shows.
use egui::Rect;
use kiu_core::{Doc, Ref, Variant, WeakDom};
use kiu_render::scene::{self, Assets, MeshInfo};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet, HashMap};

// A capture never waits for the entire background queue.
const MAX_TRACKED: usize = 16_384;
const MAX_ROWS: usize = 32;
const MAX_SHOWN: usize = 4096;
const MAX_WHERE: usize = 256;
const MAX_REASONS: usize = 8;
const MAX_FIELDS: usize = 8;
/// A run this long with a digit in it can be a key.
const KEY: usize = 32;
/// Stands for text a report does not repeat.
const REDACTED: &str = "(redacted)";
const OMITTED: &str = " (other text omitted)";
/// The thumbnail types Roblox documents for `rbxthumb://`.
const THUMBNAILS: [&str; 13] = [
    "Asset", "Avatar", "AvatarBust", "AvatarHeadShot", "BadgeIcon", "BundleThumbnail", "FontFamily", "GameIcon", "GamePass",
    "GameThumbnail", "GroupIcon", "Look", "Outfit",
];
/// A name with one of these can hold a credential. The host has the same list.
const SECRETS: [&str; 13] = [
    "roblosecurity", "bearer", "cookie", "apikey", "api_key", "api-key", "api key", "token", "signature", "secret", "password",
    "credential", "authorization",
];
const FILES: [&str; 11] = ["json", "ttf", "otf", "png", "jpg", "jpeg", "bmp", "tga", "dds", "gif", "mesh"];
/// What a reason says, and the words a report has for it. The first comes before the rest: its text repeats a name.
const REASONS: [(&str, &str); 14] = [
    ("no font family", "no such font family"),
    ("still ", "still loading"),
    ("no connection", "no connection"),
    ("blocked", "blocked by Roblox"),
    ("in review", "in review"),
    ("no such thumbnail", "no such thumbnail"),
    ("not a thumbnail", "not a thumbnail type"),
    ("not among the files", "not a file of this Studio"),
    ("not the address", "not the address of an image"),
    ("not an image", "not an image"),
    ("not a font", "not a font"),
    ("fonts were not found", "no fonts of Studio were found"),
    ("made by scripts", "made by a script"),
    ("not played", "videos are not played"),
];

/// The assets one scene build asked for and did not get.
#[derive(Default)]
pub(super) struct Lacking {
    pub(super) view: Option<kiu_render::ViewportCull>,
    outside: bool,
    meshes: BTreeSet<u64>,
    textures: BTreeSet<u64>,
    pub(super) fitting: std::collections::HashSet<Ref>,
    pub(super) overflow: bool,
    unions: BTreeSet<u64>,
}

/// Where the assets of a `Lacking` stand.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(super) struct Status {
    pub(super) coming: usize,
    pub(super) here: usize,
    pub(super) lost: usize,
    pub(super) reasons: BTreeMap<String, usize>,
    plain: BTreeSet<u64>,
    details: BTreeMap<&'static str, BTreeMap<String, Vec<u64>>>,
}

impl Status {
    pub(super) fn record(&mut self, kind: &'static str, id: u64, fate: Fate) {
        if let Some(reason) = fate.reason() {
            let groups = self.details.entry(kind).or_default();
            if let Some(ids) = groups.get_mut(reason) {
                ids.push(id);
            } else {
                groups.insert(reason.to_owned(), vec![id]);
            }
        }
        self.note(fate);
    }

    fn note(&mut self, fate: Fate) {
        match fate {
            Fate::Coming => self.coming += 1,
            Fate::Here => self.here += 1,
            Fate::Lost(reason) => {
                self.lost += 1;
                if self.reasons.len() < MAX_REASONS || self.reasons.contains_key(&reason) {
                    *self.reasons.entry(reason).or_default() += 1;
                } else {
                    *self.reasons.entry("other".into()).or_default() += 1;
                }
            }
        }
    }

    pub(super) fn report(&self, missing: &mut Value) {
        self.append_ids(missing);
        if self.lost > 0 {
            missing["lost"] = json!(self.lost);
            missing["reasons"] = json!(self.reasons);
        }
    }

    pub(super) fn append_ids(&self, missing: &mut Value) {
        note_plain(self.plain.iter().copied(), missing);
        for (kind, groups) in &self.details {
            for (reason, ids) in groups {
                let list = &mut missing["assets"][*kind][reason.as_str()];
                if let Some(previous) = list.as_array_mut() {
                    previous.extend(ids.iter().copied().map(Value::from));
                } else {
                    *list = json!(ids);
                }
            }
        }
    }
}

/// The world and several embedded views can all use the same resource.
pub(super) fn normalize(missing: &mut Value) {
    let Some(kinds) = missing.get_mut("assets").and_then(Value::as_object_mut) else { return };
    let mut remaining = MAX_TRACKED;
    let mut omitted = 0;
    for groups in kinds.values_mut().filter_map(Value::as_object_mut) {
        for ids in groups.values_mut().filter_map(Value::as_array_mut) {
            ids.sort_unstable_by_key(Value::as_u64);
            ids.dedup();
            omitted += ids.len().saturating_sub(remaining);
            ids.truncate(remaining);
            remaining -= ids.len();
        }
    }
    if omitted != 0 {
        missing["tracking_limit"] = json!(true);
        missing["assets_omitted"] = json!(omitted);
    }
}

impl Lacking {
    pub(super) fn in_view(view: kiu_render::ViewportCull) -> Self {
        Self { view: Some(view), ..Default::default() }
    }

    fn add(set: &mut BTreeSet<u64>, overflow: &mut bool, id: u64) {
        if set.len() < MAX_TRACKED {
            set.insert(id);
        } else if !set.contains(&id) {
            *overflow = true;
        }
    }

    pub(super) fn mesh(&mut self, id: u64) {
        if !self.outside {
            Self::add(&mut self.meshes, &mut self.overflow, id);
        }
    }

    pub(super) fn texture(&mut self, content: &str) {
        if !self.outside && let Some(key) = kiu_texture::content_key(content) {
            Self::add(&mut self.textures, &mut self.overflow, key);
        }
    }

    pub(super) fn is_empty(&self) -> bool {
        self.meshes.is_empty() && self.textures.is_empty() && self.unions.is_empty() && !self.overflow
    }

    pub(super) fn status(
        &self, meshes: &kiu_mesh::MeshStore, textures: &kiu_texture::TextureStore, csg: &kiu_csg::CsgStore,
    ) -> Status {
        let mut status = Status::default();
        for &id in &self.meshes {
            status.record("mesh", id, mesh_fate(meshes.get(id), id));
        }
        for &key in &self.textures {
            status.record("texture", key, texture_fate(textures, key));
        }
        for &key in &self.unions {
            status.record("union", key, mesh_fate(csg.get(key), key));
        }
        status
    }
}

/// A store's answer for one asset.
#[derive(Clone, Copy, Debug)]
pub(super) enum Held<'a> {
    Absent,
    Loading,
    Ready,
    Failed(&'a str),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Fate {
    Coming,
    Here,
    Lost(String),
}

impl Fate {
    fn reason(&self) -> Option<&str> {
        match self {
            Self::Here => None,
            Self::Coming => Some("pending"),
            Self::Lost(reason) => Some(reason.as_str()),
        }
    }
}

/// `known` is the asset broker's word for the id. It refuses before the store hears of it.
pub(super) fn fate(held: Held<'_>, known: Option<&'static str>) -> Fate {
    match (held, known) {
        (Held::Ready, _) => Fate::Here,
        (Held::Failed(text), _) => Fate::Lost(super::super::asset_cause(known, text)),
        (Held::Loading, None | Some("pending" | "http_429" | "network" | "cache_busy"))
        | (Held::Absent, Some("pending")) => Fate::Coming,
        (Held::Loading | Held::Absent, Some(reason)) => Fate::Lost(reason.to_string()),
        // Nothing is in flight: the next build asks again.
        (Held::Absent, None) => Fate::Here,
    }
}

fn known(key: u64) -> Option<&'static str> {
    if key & kiu_texture::LOCAL_BIT != 0 {
        return None;
    }
    super::super::asset_state(key)
}

// The broker takes several locks. A ready store entry already settles the answer.
fn store_fate(held: Held<'_>, reason: impl FnOnce() -> Option<&'static str>) -> Fate {
    let known = if matches!(held, Held::Ready) { None } else { reason() };
    fate(held, known)
}

/// Roblox serves the textures of its own materials only to an account. Without one the picture shows
/// their plain colour: the report tells, and the run does not fail for it.
pub(super) fn plain_materials(absent: &mut Vec<scene::NeedItem>, account: bool) -> Vec<scene::NeedItem> {
    if account {
        return Vec::new();
    }
    let (plain, rest) = std::mem::take(absent).into_iter().partition(|item| matches!(item.need, scene::Need::Pack(_)));
    *absent = rest;
    plain
}

pub(super) fn note_plain(ids: impl Iterator<Item = u64>, missing: &mut Value) {
    let mut all: BTreeSet<u64> = ids.collect();
    all.extend(missing["plain_materials"].as_array().into_iter().flatten().filter_map(Value::as_u64));
    if !all.is_empty() {
        missing["plain_materials"] = json!(all);
    }
}

/// Bound instance paths repeated in a video report.
pub(super) fn missing_scene(
    doc: &Doc, items: &[scene::NeedItem], missing: &mut Value, video: bool,
) {
    let mut status = Status::default();
    let mut sites = Vec::new();
    let mut fitting = Vec::new();
    for item in items {
        let Some((kind, id)) = item.need.asset() else {
            if fitting.len() < MAX_ROWS {
                fitting.push(public_place(doc, item.owner));
            }
            continue;
        };
        let state = match &item.state {
            scene::NeedState::Ready => continue,
            scene::NeedState::Failed(error) => fate(Held::Failed(error), known(id)),
            scene::NeedState::Unasked | scene::NeedState::Requested | scene::NeedState::Retrying(_) => {
                fate(Held::Loading, known(id))
            }
        };
        status.record(kind, id, state);
        if !video && sites.len() < MAX_ROWS {
            sites.push(json!({"kind":kind, "id":id, "where":public_place(doc, item.owner)}));
        }
    }
    status.report(missing);
    if !sites.is_empty() {
        missing["visible"] = Value::Array(sites);
    }
    if !fitting.is_empty() {
        missing["fitting"] = json!(fitting);
    }
}

/// Keep one item per visible material for retries when a pack or one of its images arrives.
pub(super) fn material_items(
    view: kiu_render::ViewportCull, items: &[kiu_render::DrawItem],
) -> Vec<kiu_render::DrawItem> {
    let mut seen = BTreeSet::new();
    items.iter().filter(|i| {
        (i.texture == 0 || i.texture_studs_per_tile > 0.)
            && !seen.contains(&i.material)
            && view.visible(i.position.extend(i.size.length() * 0.5).to_array())
            && seen.insert(i.material)
    }).copied().collect()
}

pub(super) fn material_status(
    textures: &kiu_texture::TextureStore, items: &[kiu_render::DrawItem], account: bool,
) -> Status {
    let packs: BTreeSet<_> = items.iter()
        .filter(|i| i.texture == 0 || i.texture_studs_per_tile > 0.)
        .filter_map(|i| kiu_render::material::texture_pack(i.material))
        .collect();
    let mut status = Status::default();
    let mut images = BTreeSet::new();
    for id in packs {
        match textures.request_pack(id) {
            Some(Some(pack)) => images.extend([pack.color, pack.normal, pack.roughness, pack.metalness]),
            Some(None) if !account => {
                status.plain.insert(id);
            }
            Some(None) => status.record("pack", id, fate(Held::Failed("request failed"), known(id))),
            None => status.record("pack", id, fate(Held::Loading, known(id))),
        }
    }
    for key in images.into_iter().filter(|&key| key != 0) {
        status.record("material", key, texture_fate(textures, key));
    }
    status
}

fn mesh_fate(state: Option<kiu_mesh::MeshState>, id: u64) -> Fate {
    let held = match &state {
        Some(kiu_mesh::MeshState::Ready(_)) => Held::Ready,
        Some(kiu_mesh::MeshState::Failed(text)) => Held::Failed(text.as_str()),
        Some(_) => Held::Loading,
        None => Held::Absent,
    };
    store_fate(held, || known(id))
}

pub(super) fn texture_fate(store: &kiu_texture::TextureStore, key: u64) -> Fate {
    let state = store.get(key);
    let held = match &state {
        Some(kiu_texture::TextureState::Ready(_)) => Held::Ready,
        Some(kiu_texture::TextureState::Failed(text)) => Held::Failed(text.as_str()),
        Some(_) => Held::Loading,
        // Dropped from memory to stay in budget: it comes back from disk.
        None if store.was_ready(key) => Held::Ready,
        None => Held::Absent,
    };
    store_fate(held, || known(key))
}

/// The stores' loader, recording what it could not give.
pub(super) struct Tracked<'a, 'b> {
    pub(super) inner: scene::StoreAssets<'a>,
    pub(super) lacking: &'b mut Lacking,
}

impl Assets for Tracked<'_, '_> {
    fn fit(&mut self, dom: &WeakDom, model: Ref) -> kiu_render::layered::Lookup {
        let fit = self.inner.fit(dom, model);
        if matches!(fit, kiu_render::layered::Lookup::Pending) {
            self.lacking.fitting.insert(model);
        }
        fit
    }

    fn mesh(&mut self, id: u64) -> Option<MeshInfo> {
        let found = self.inner.mesh(id);
        if found.is_none() {
            self.lacking.mesh(id);
        }
        found
    }

    fn part_mesh(&mut self, dom: &WeakDom, r: Ref, id: u64) -> Option<MeshInfo> {
        let found = self.inner.part_mesh(dom, r, id);
        if found.is_none() {
            self.lacking.mesh(id);
        }
        found
    }

    fn begin_part(&mut self, sphere: Option<[f32; 4]>) {
        self.lacking.outside = self.lacking.view.zip(sphere).is_some_and(|(view, bounds)| !view.visible(bounds));
        self.inner.begin_part(sphere);
    }

    fn texture(&mut self, content: &str) -> Option<u64> {
        let found = self.inner.texture(content);
        if found.is_none() {
            self.lacking.texture(content);
        }
        found
    }

    fn texture_set(&mut self, color: &str, normal: Option<&str>, roughness: Option<&str>, metalness: Option<&str>) -> Option<u64> {
        let found = self.inner.texture_set(color, normal, roughness, metalness);
        if found.is_none() {
            for content in [Some(color), normal, roughness, metalness].into_iter().flatten() {
                self.lacking.texture(content);
            }
        }
        found
    }

    #[allow(clippy::too_many_arguments)]
    fn upload_mesh_data(
        &mut self, key: u64, positions: &[[f32; 3]], normals: &[[f32; 3]], uvs: &[[f32; 2]], indices: &[u32],
        min: [f32; 3], max: [f32; 3],
    ) -> bool {
        self.inner.upload_mesh_data(key, positions, normals, uvs, indices, min, max)
    }

    fn union(&mut self, dom: &WeakDom, r: Ref) -> Option<MeshInfo> {
        let found = self.inner.union(dom, r);
        if found.is_none() && !self.lacking.outside
            && let Some(source) = dom.get_by_ref(r).and_then(kiu_csg::union_source)
        {
            let key = match source {
                kiu_csg::UnionSource::Inline(bytes) => kiu_csg::inline_key(bytes),
                kiu_csg::UnionSource::Asset(id) => id,
            };
            Lacking::add(&mut self.lacking.unions, &mut self.lacking.overflow, key);
        }
        found
    }

    fn texture_image(&mut self, content: &str) -> Option<std::sync::Arc<image::RgbaImage>> {
        let found = self.inner.texture_image(content);
        if found.is_none() {
            self.lacking.texture(content);
        }
        found
    }

    fn texture_failed(&mut self, content: &str) -> bool {
        self.inner.texture_failed(content)
    }

    fn upload_image(&mut self, key: u64, make: &mut dyn FnMut() -> Option<image::RgbaImage>) -> bool {
        self.inner.upload_image(key, make)
    }
}

fn flag(doc: &Doc, r: Ref, name: &str) -> Option<bool> {
    match doc.get_prop(r, name) {
        Some(Variant::Bool(value)) => Some(value),
        _ => None,
    }
}

/// What is left of `rect` once every clipping ancestor cut it, or None when an ancestor hides it.
fn shown_part(doc: &Doc, absolute: &HashMap<Ref, Rect>, r: Ref, mut rect: Rect) -> Option<Rect> {
    let mut at = doc.parent_of(r);
    // A cyclic or absurdly deep tree ends the walk instead of the capture.
    for _ in 0..256 {
        if at.is_none() {
            return Some(rect);
        }
        // A Folder takes no part in the layout, and what holds it still clips.
        if doc.is_a(at, "Folder") {
            at = doc.parent_of(at);
            continue;
        }
        if !doc.is_a(at, "GuiBase2d") {
            return Some(rect);
        }
        if flag(doc, at, "Visible") == Some(false) || flag(doc, at, "Enabled") == Some(false) {
            return None;
        }
        if (flag(doc, at, "ClipsDescendants") == Some(true) || doc.is_a(at, "ScrollingFrame") || doc.is_a(at, "CanvasGroup"))
            && let Some(bounds) = absolute.get(&at)
        {
            rect = rect.intersect(*bounds);
            if !rect.is_positive() {
                return None;
            }
        }
        at = doc.parent_of(at);
    }
    None
}

/// The asset an image object draws.
fn image_id(doc: &Doc, r: Ref) -> Option<u64> {
    if !(doc.is_a(r, "ImageLabel") || doc.is_a(r, "ImageButton")) {
        return None;
    }
    let id = scene::content_of(&doc.dom, r, &["ImageContent", "Image"]).as_deref().and_then(kiu_mesh::asset_id);
    id.filter(|id| (1..=i64::MAX as u64).contains(id))
}

/// Before the first layout, walk only the enabled part of the player's HUD.
pub(super) fn hud_images(doc: &Doc, root: Ref) -> Vec<u64> {
    let mut ids = BTreeSet::new();
    let mut stack = vec![root];
    for _ in 0..MAX_TRACKED {
        let Some(r) = stack.pop() else { break };
        if flag(doc, r, "Visible") == Some(false) || flag(doc, r, "Enabled") == Some(false) {
            continue;
        }
        if let Some(id) = image_id(doc, r)
            && !matches!(doc.get_prop(r, "ImageTransparency"), Some(Variant::Float32(t)) if t >= 1.)
        {
            ids.insert(id);
        }
        stack.extend(doc.children_of(r).iter().take(MAX_TRACKED - stack.len()).copied());
    }
    ids.into_iter().collect()
}

/// The asset images the HUD asks for inside `region`, by id, with the object showing each.
pub(super) fn shown_images(doc: &Doc, absolute: &HashMap<Ref, Rect>, region: Rect) -> BTreeMap<u64, Ref> {
    images_in(doc, absolute, region, None)
}

/// The same once the HUD is painted. An object painted with another image, as a button under the mouse can be, does
/// not lack its own.
pub(super) fn painted_images(
    doc: &Doc, absolute: &HashMap<Ref, Rect>, region: Rect, painted: &HashMap<Ref, kiu_gui2d::ShownImage>,
) -> BTreeMap<u64, Ref> {
    images_in(doc, absolute, region, Some(painted))
}

fn images_in(
    doc: &Doc, absolute: &HashMap<Ref, Rect>, region: Rect, painted: Option<&HashMap<Ref, kiu_gui2d::ShownImage>>,
) -> BTreeMap<u64, Ref> {
    let mut shown = BTreeMap::new();
    for (&r, &bounds) in absolute {
        let part = bounds.intersect(region);
        if !part.is_positive() {
            continue;
        }
        let drawn = if let Some(painted) = painted {
            let Some(image) = painted.get(&r) else { continue };
            image.drawn
        } else {
            None
        };
        let Some(id) = image_id(doc, r) else { continue };
        if drawn.is_some_and(|drawn| drawn != kiu_gui2d::ImageOf::Asset(id)) {
            continue;
        }
        // Only a visible object claims the id. A later one can still need the same image.
        let std::collections::btree_map::Entry::Vacant(entry) = shown.entry(id) else { continue };
        if flag(doc, r, "Visible") == Some(false)
            || matches!(doc.get_prop(r, "ImageTransparency"), Some(Variant::Float32(t)) if t >= 1.)
            || shown_part(doc, absolute, r, part).is_none()
        {
            continue;
        }
        entry.insert(r);
        if shown.len() >= MAX_SHOWN {
            break;
        }
    }
    shown
}

/// Whether an image the laid out HUD still waits for can arrive. `pending` is the GUI's own count.
/// It goes on fetching a stand-in for each image refused for good and nothing tells its fetches
/// apart, so only what exceeds the refused images is known to be something else.
fn held_by(doc: &Doc, absolute: &HashMap<Ref, Rect>, pending: usize, fate: impl Fn(u64) -> Fate) -> bool {
    let mut seen = BTreeSet::new();
    let mut lost = 0;
    for &r in absolute.keys() {
        let Some(id) = image_id(doc, r) else { continue };
        if !seen.insert(id) {
            continue;
        }
        match fate(id) {
            Fate::Coming => return true,
            Fate::Lost(_) => lost += 1,
            Fate::Here => {}
        }
        // Past naming: wait as a capture always did.
        if seen.len() >= MAX_SHOWN {
            return true;
        }
    }
    pending > lost
}

pub(super) fn held(
    doc: &Doc, absolute: &HashMap<Ref, Rect>, textures: &kiu_texture::TextureStore, pending: usize, shown: &[u64],
) -> bool {
    held_by(doc, absolute, pending, |id| {
        let fate = texture_fate(textures, id);
        if fate == Fate::Coming && shown.binary_search(&id).is_err() {
            return Fate::Lost("outside_crop".into());
        }
        fate
    })
}

// The host refuses a report that holds anything it cannot print.
fn plain(text: &str) -> String {
    text.chars().map(|c| if c.is_alphanumeric() || c.is_ascii_graphic() { c } else { ' ' }).take(MAX_WHERE).collect()
}

/// Rows `{id, where, reason}` for the shown images that are not drawn, and how many more were left out.
pub(super) fn missing_visible(
    doc: &Doc, shown: &BTreeMap<u64, Ref>, textures: &kiu_texture::TextureStore,
) -> (Vec<Value>, usize, Status) {
    let mut status = Status::default();
    let mut rows = Vec::new();
    let mut omitted = 0;
    for (&id, &r) in shown {
        let state = texture_fate(textures, id);
        if let Some(reason) = state.reason() {
            if rows.len() < MAX_ROWS {
                rows.push(json!({ "id": id, "where": public_place(doc, r), "reason": reason }));
            } else {
                omitted += 1;
            }
        }
        status.record("hud", id, state);
    }
    (rows, omitted, status)
}

fn digits(text: &str, most: usize) -> bool {
    (1..=most).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_digit())
}

fn has_key(text: &str) -> bool {
    text.split(|c: char| !(c.is_ascii_alphanumeric() || "_+-".contains(c)))
        .any(|run| run.len() >= KEY && run.bytes().any(|b| b.is_ascii_digit()))
}

fn public_text(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    !has_key(&lower)
        && !SECRETS.iter().any(|word| lower.contains(word))
        && text.chars().all(|c| {
            !c.is_ascii() || c.is_ascii_control() || c.is_ascii_alphanumeric() || " ._+!(),'[]-".contains(c)
        })
}

/// Whether a report may repeat the name of an instance, which can have dots of its own.
fn public_name(name: &str) -> bool {
    public_text(&name.replace('.', "_"))
}

// Redact before joining. A single sensitive name can span several dots.
fn public_place(doc: &Doc, r: Ref) -> String {
    let root = doc.root();
    let mut names = Vec::new();
    let mut at = r;
    // A cyclic or absurdly deep tree ends the walk instead of the capture.
    while names.len() < 256
        && at != root
        && let Some(inst) = doc.get(at)
    {
        let name = inst.name.as_str();
        names.push(if public_name(name) { name } else { REDACTED });
        at = doc.parent_of(at);
    }
    names.reverse();
    let path = plain(&names.join("."));
    if path.trim().is_empty() { "PlayerGui".into() } else { path }
}

/// A thumbnail's address with the fields Roblox documents, in the order they have.
fn thumbnail(query: &str) -> String {
    let mut known = Vec::new();
    let mut omitted = false;
    for field in query.split('&') {
        let (key, value) = field.split_once('=').unwrap_or((field, ""));
        let field = match key.to_ascii_lowercase().as_str() {
            "type" => THUMBNAILS.iter().find(|kind| kind.eq_ignore_ascii_case(value)).map(|kind| format!("type={kind}")),
            "id" if digits(value, 20) => Some(format!("id={value}")),
            "w" if digits(value, 5) => Some(format!("w={value}")),
            "h" if digits(value, 5) => Some(format!("h={value}")),
            "filters" if value.eq_ignore_ascii_case("circular") => Some("filters=circular".to_string()),
            _ => None,
        };
        match field {
            Some(field) if known.len() < MAX_FIELDS => known.push(field),
            _ => omitted = true,
        }
    }
    if known.is_empty() {
        return REDACTED.into();
    }
    format!("rbxthumb://{}{}", known.join("&"), if omitted { OMITTED } else { "" })
}

/// A file of Studio's content folder.
fn public_file(path: &str) -> bool {
    path.len() <= 160
        && path.rsplit_once('.').is_some_and(|(_, kind)| FILES.iter().any(|file| file.eq_ignore_ascii_case(kind)))
        && path.split('/').all(|part| {
            !part.is_empty() && !part.starts_with('.') && !has_key(part)
                && part.bytes().all(|b| b.is_ascii_alphanumeric() || b"_@. -".contains(&b))
        })
}

/// A content address written again from its public parts alone: any other text of it can be a signed address.
fn public_content(text: &str) -> String {
    let text = text.trim();
    if digits(text, 20) {
        return text.into();
    }
    if text.starts_with("//") {
        return "a web address".into();
    }
    let Some((scheme, rest)) = text.split_once("://") else { return REDACTED.into() };
    match scheme.to_ascii_lowercase().as_str() {
        "rbxassetid" => {
            let id = &rest[..rest.bytes().take_while(u8::is_ascii_digit).count()];
            if !digits(id, 20) {
                return REDACTED.into();
            }
            format!("rbxassetid://{id}{}", if id.len() == rest.len() { "" } else { OMITTED })
        }
        "rbxthumb" => thumbnail(rest),
        "rbxasset" if public_file(rest) => format!("rbxasset://{rest}"),
        "http" | "https" => "a web address".into(),
        _ => REDACTED.into(),
    }
}

/// What an object asks for. A font has its weight and slant after the family.
fn asked(kind: &str, text: &str) -> String {
    if kind == "image" && text == "an EditableImage" {
        return text.into();
    }
    if kind == "font" {
        let (face, slant) = text.strip_suffix(" italic").map_or((text, ""), |face| (face, " italic"));
        if let Some((family, weight)) = face.rsplit_once(' ')
            && digits(weight, 4)
        {
            return format!("{} {weight}{slant}", public_content(family));
        }
    }
    public_content(text)
}

fn public_reason(text: &str) -> String {
    let lower = text.to_ascii_lowercase();
    REASONS.iter().find(|(says, _)| lower.contains(says))
        .map_or_else(|| super::super::asset_reason(text), |(_, told)| told.to_string())
}

/// `Image "address" failed to load in "path": reason` as a row, for an address that names no asset id. The names of the
/// path come joined, and one can have dots of its own: the path is public whole or not at all.
pub(in crate::play) fn unnamed_failure(line: &str, reason: &str) -> Value {
    let (head, rest) = line.split_once("\" failed to load in \"").unwrap_or((line, ""));
    let (word, address) = head.split_once('"').unwrap_or((head, ""));
    let path = rest.rsplit_once("\": ").or_else(|| rest.split_once('"')).map_or(rest, |(path, _)| path);
    json!({
        "kind": if word.trim_end().ends_with("Mesh") { "mesh" } else { "image" }, "asked": public_content(address),
        "where": if public_text(path) { plain(path) } else { REDACTED.into() }, "reason": reason,
    })
}

/// What is drawn in the place of what was asked for: a published face, or a file of Studio's by its name.
fn substitute(text: &str) -> String {
    if ["its public thumbnail", "a plain bar"].contains(&text) {
        return text.into();
    }
    if text.starts_with("rbxassetid://") {
        return public_content(text);
    }
    let name = (1..=64).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b));
    if name && !has_key(text) { text.into() } else { REDACTED.into() }
}

/// Rows for what the interface asks for and is not drawn with, and how many more were left out. An asset image of the
/// HUD that `fate` does not have here is in `missing_visible` instead. One of a GUI of the world is only here.
pub(super) fn missing_ui(
    doc: &Doc, undrawn: Vec<kiu_gui2d::Undrawn>, fate: impl Fn(u64) -> Fate,
) -> (Vec<Value>, usize) {
    use kiu_gui2d::UndrawnKind;
    let mut rows = Vec::new();
    let mut omitted = 0;
    for lost in undrawn {
        let kind = match lost.kind {
            UndrawnKind::Image => "image",
            UndrawnKind::Font => "font",
            UndrawnKind::Video => "video",
        };
        let in_world = doc.is_a(lost.screen, "SurfaceGui") || doc.is_a(lost.screen, "BillboardGui");
        if kind == "image" && !in_world && image_id(doc, lost.owner).is_some_and(|id| fate(id) != Fate::Here) {
            continue;
        }
        if rows.len() >= MAX_ROWS {
            omitted += 1;
            continue;
        }
        let mut row = json!({
            "kind": kind, "asked": asked(kind, &lost.asked), "screen": public_place(doc, lost.screen),
            "where": public_place(doc, lost.owner), "reason": public_reason(&lost.reason),
        });
        if let Some(drawn) = &lost.drawn {
            row["drawn"] = json!(substitute(drawn));
        }
        if lost.others > 0 {
            row["others"] = json!(lost.others);
        }
        rows.push(row);
    }
    (rows, omitted)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn what_the_interface_lacks_is_told_with_its_screen_and_no_private_address() {
        use kiu_core::InstanceBuilder;
        use kiu_gui2d::{Undrawn, UndrawnKind};
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), root);
        let face = doc.insert_builder(InstanceBuilder::new("ImageLabel").with_name("Face"), gui);
        let asset = Variant::Content(rbx_types::Content::from_uri("rbxassetid://15"));
        let icon = InstanceBuilder::new("ImageLabel").with_name("Icon").with_property("ImageContent", asset);
        let icon = doc.insert_builder(icon, gui);
        let lost = |kind, asked: &str, owner, reason: &str| Undrawn {
            kind, asked: asked.into(), owner, screen: gui, others: 0, reason: reason.into(), drawn: None,
        };
        // Which of two ids an address means is for the engine to say: the row repeats the address.
        let thumb = "rbxthumb://type=AvatarHeadShot&id=11&id=12";
        let undrawn = vec![
            Undrawn { others: 2, ..lost(UndrawnKind::Image, thumb, face, "HTTP 429") },
            Undrawn { drawn: Some("SourceSansPro-Regular".into()), ..lost(UndrawnKind::Font, "rbxassetid://9 700", face, "http 403") },
            lost(UndrawnKind::Video, "https://example.invalid/clip?key=secret", face, "failed at https://example.invalid/?key=secret"),
            lost(UndrawnKind::Image, "rbxassetid://15", icon, "HTTP 403"),
        ];
        let (rows, omitted) = missing_ui(&doc, undrawn.clone(), |_| Fate::Lost("http_403".into()));
        assert_eq!(rows, [
            json!({"kind":"image", "asked":thumb, "screen":"Hud", "where":"Hud.Face", "reason":"HTTP 429", "others":2}),
            json!({"kind":"font", "asked":"rbxassetid://9 700", "screen":"Hud", "where":"Hud.Face", "reason":"HTTP 403",
                "drawn":"SourceSansPro-Regular"}),
            json!({"kind":"video", "asked":"a web address", "screen":"Hud", "where":"Hud.Face", "reason":"unknown"}),
        ]);
        assert_eq!(omitted, 0);
        // The store has the asset and the picture still went without it: nothing else would tell.
        assert_eq!(missing_ui(&doc, undrawn, |_| Fate::Here).0.len(), 4);
        let many = vec![lost(UndrawnKind::Image, "picture.png", face, "not the address of an image"); MAX_ROWS + 3];
        let (rows, omitted) = missing_ui(&doc, many, |_| Fate::Here);
        assert_eq!((rows.len(), omitted), (MAX_ROWS, 3));
    }

    #[test]
    fn an_image_a_gui_of_the_world_lacks_is_told_with_its_object() {
        use kiu_core::InstanceBuilder;
        use kiu_gui2d::{Undrawn, UndrawnKind};
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        // The three ask for the same image: `missing_visible` tells only of the one of the HUD.
        let guis = [("ScreenGui", "Hud"), ("SurfaceGui", "Sign"), ("BillboardGui", "Tag")].map(|(class, name)| {
            let gui = doc.insert_builder(InstanceBuilder::new(class).with_name(name), root);
            let asset = Variant::Content(rbx_types::Content::from_uri("rbxassetid://15"));
            let icon = InstanceBuilder::new("ImageLabel").with_name("Icon").with_property("ImageContent", asset);
            (gui, doc.insert_builder(icon, gui))
        });
        for (fate, reason) in [(Fate::Lost("http_403".into()), "HTTP 403"), (Fate::Coming, "still loading")] {
            let undrawn = guis.iter().map(|&(screen, owner)| Undrawn {
                kind: UndrawnKind::Image, asked: "rbxassetid://15".into(), owner, screen, others: 0, reason: reason.into(),
                drawn: None,
            }).collect();
            let (rows, omitted) = missing_ui(&doc, undrawn, |_| fate.clone());
            assert_eq!(rows, [
                json!({"kind":"image", "asked":"rbxassetid://15", "screen":"Sign", "where":"Sign.Icon", "reason":reason}),
                json!({"kind":"image", "asked":"rbxassetid://15", "screen":"Tag", "where":"Tag.Icon", "reason":reason}),
            ]);
            assert_eq!(omitted, 0);
        }
    }

    #[test]
    fn a_button_painted_with_another_image_does_not_lack_its_own() {
        use kiu_core::InstanceBuilder;
        use kiu_gui2d::{ImageOf, ShownImage};
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), root);
        let [button, label] = [("ImageButton", "Buy"), ("ImageLabel", "Icon")].map(|(class, name)| {
            let asset = Variant::Content(rbx_types::Content::from_uri("rbxassetid://7"));
            doc.insert_builder(InstanceBuilder::new(class).with_name(name).with_property("ImageContent", asset), gui)
        });
        let area = Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(100., 100.));
        let image = |wanted: u64, drawn: Option<ImageOf>| ShownImage {
            wanted: ImageOf::Asset(wanted), drawn, coming: Vec::new(),
        };
        // The images the picture answers for, with the object told of when the store does not have one.
        let asked = |painted: &[(Ref, ShownImage)]| {
            let absolute: HashMap<Ref, Rect> = painted.iter().map(|(r, _)| (*r, area)).collect();
            let painted: HashMap<Ref, ShownImage> = painted.iter().cloned().collect();
            painted_images(&doc, &absolute, area, &painted)
        };
        let hovered = (button, image(8, Some(ImageOf::Asset(8))));
        assert!(asked(std::slice::from_ref(&hovered)).is_empty());
        assert!(asked(&[(button, image(8, Some(ImageOf::Other)))]).is_empty());
        // Another object that needs the image still counts, whichever comes first.
        assert_eq!(asked(&[hovered, (label, image(7, None))]), BTreeMap::from([(7, label)]));
        // With nothing painted, or its own image or what stands in for it, the button answers for its own.
        let own = BTreeMap::from([(7, button)]);
        assert_eq!(asked(&[(button, image(8, None))]), own);
        assert_eq!(asked(&[(button, image(8, Some(ImageOf::Asset(7))))]), own);
        // Before anything is painted, the image is still named to be asked for. One never painted lacks nothing.
        let absolute = HashMap::from([(button, area)]);
        assert_eq!(shown_images(&doc, &absolute, area), own);
        assert!(painted_images(&doc, &absolute, area, &HashMap::new()).is_empty());
    }

    #[test]
    fn a_row_repeats_only_the_public_parts_of_what_is_asked_for() {
        for (kind, text, told) in [
            ("image", "15", "15"),
            ("image", "rbxassetid://15", "rbxassetid://15"),
            ("image", "RbxAssetId://15?signature=MARK", "rbxassetid://15 (other text omitted)"),
            ("image", "rbxassetid://MARK", "(redacted)"),
            ("image", "rbxthumb://type=AvatarHeadShot&id=7&w=150&h=150", "rbxthumb://type=AvatarHeadShot&id=7&w=150&h=150"),
            ("image", "rbxthumb://type=avatar&id=7&filters=circular", "rbxthumb://type=Avatar&id=7&filters=circular"),
            ("image", "rbxthumb://type=Avatar&id=7&signature=MARK", "rbxthumb://type=Avatar&id=7 (other text omitted)"),
            ("image", "rbxthumb://type=MARK&id=7", "rbxthumb://id=7 (other text omitted)"),
            ("image", "rbxthumb://type=Avatar&id=7MARK", "rbxthumb://type=Avatar (other text omitted)"),
            ("image", "rbxthumb://MARK", "(redacted)"),
            ("image", "rbxasset://textures/ui/face.png", "rbxasset://textures/ui/face.png"),
            ("image", "rbxasset://textures/ui/face.png?sig=MARK", "(redacted)"),
            ("image", "rbxasset://MARK", "(redacted)"),
            ("image", "an EditableImage", "an EditableImage"),
            ("image", "see rbxassetid://15 MARK", "(redacted)"),
            ("image", "cdn.example.invalid/face.png?key=MARK", "(redacted)"),
            ("image", "picture MARK", "(redacted)"),
            ("video", "//cdn.example.invalid/clip?signature=MARK", "a web address"),
            ("video", "https://example.invalid/clip?signature=MARK", "a web address"),
            ("font", "rbxassetid://9 700 italic", "rbxassetid://9 700 italic"),
            ("font", "rbxasset://fonts/families/Arial.json 400", "rbxasset://fonts/families/Arial.json 400"),
            ("font", "rbxassetid://9?sig=MARK 400", "rbxassetid://9 (other text omitted) 400"),
            ("font", "//example.invalid/family.json?sig=MARK 400 italic", "a web address 400 italic"),
            ("font", "MARK 400", "(redacted) 400"),
        ] {
            assert_eq!(asked(kind, text), told, "{text}");
        }
        let long = format!("rbxasset://textures/{}.png", "a1".repeat(KEY / 2));
        assert_eq!(asked("image", &long), "(redacted)");
        let many = format!("rbxthumb://type=Asset{}", "&id=7".repeat(99));
        assert!(asked("image", &many).len() <= MAX_WHERE);

        for (text, told) in [
            ("HTTP 429", "HTTP 429"), ("http 403", "HTTP 403"), ("timeout", "timeout"), ("still downloading", "still loading"),
            ("not the address of an image", "not the address of an image"),
            ("there is no font family \"https://example.invalid/?sig=MARK\"", "no such font family"),
            ("refused by //example.invalid/?sig=MARK", "unknown"), ("MARK", "unknown"),
        ] {
            assert_eq!(public_reason(text), told, "{text}");
        }
        for (text, told) in [
            ("its public thumbnail", "its public thumbnail"), ("SourceSansPro-Bold", "SourceSansPro-Bold"),
            ("rbxassetid://9", "rbxassetid://9"), ("rbxassetid://9?sig=MARK", "rbxassetid://9 (other text omitted)"),
            ("//example.invalid/?sig=MARK", "(redacted)"), ("", "(redacted)"),
        ] {
            assert_eq!(substitute(text), told, "{text}");
        }
    }

    #[test]
    fn a_row_leaves_out_the_names_that_can_hold_an_address_or_a_key() {
        use kiu_core::InstanceBuilder;
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), root);
        let long = "a1".repeat(KEY / 2);
        for (name, told) in [
            ("Row (2), new!", "Hud.Row (2), new!.Face"),
            ("Loja \u{e9}pica\n", "Hud.Loja \u{e9}pica .Face"),
            ("v1.2 Panel", "Hud.v1.2 Panel.Face"),
            ("icon.png", "Hud.icon.png.Face"),
            ("clip?signature=MARK", "Hud.(redacted).Face"),
            ("//cdn/clip?MARK", "Hud.(redacted).Face"),
            (long.as_str(), "Hud.(redacted).Face"),
        ] {
            let row = doc.insert_builder(InstanceBuilder::new("Frame").with_name(name), gui);
            let face = doc.insert_builder(InstanceBuilder::new("ImageLabel").with_name("Face"), row);
            assert_eq!(public_place(&doc, face), told, "{name}");
        }
        let long = doc.insert_builder(InstanceBuilder::new("Frame").with_name("a.".repeat(MAX_WHERE)), gui);
        assert_eq!(public_place(&doc, long).chars().count(), MAX_WHERE);
    }

    #[test]
    fn no_part_of_a_private_name_with_dots_reaches_a_row() {
        use kiu_core::InstanceBuilder;
        use kiu_gui2d::{Undrawn, UndrawnKind};
        for name in [
            "clip?signature=v1.MARK", "?signature=v1.MARK", "clip.mp4?MARK", "clip.mp4?v1.MARK", "https://example.invalid/clip.MARK",
            "Bearer MARK", "Bearer v1.MARK", "bearer.MARK", "Api.Key.MARK", "signature v1.MARK", "a.b=c.MARK",
        ] {
            let mut doc = Doc::new(kiu_core::io::new_place(true));
            let root = doc.root();
            let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name(name), root);
            let row = doc.insert_builder(InstanceBuilder::new("Frame").with_name(name), gui);
            let clip = doc.insert_builder(InstanceBuilder::new("VideoFrame").with_name("Clip"), row);
            let lost = Undrawn {
                kind: UndrawnKind::Video, asked: "https://example.invalid/clip".into(), owner: clip, screen: gui, others: 2,
                reason: "videos are not played yet".into(), drawn: None,
            };
            let (rows, omitted) = missing_ui(&doc, vec![lost], |_| Fate::Here);
            assert_eq!(rows, [json!({
                "kind":"video", "asked":"a web address", "screen":"(redacted)", "where":"(redacted).(redacted).Clip",
                "reason":"videos are not played", "others":2,
            })], "{name}");
            assert_eq!(omitted, 0);
            assert!(!Value::Array(rows).to_string().contains("MARK"), "{name}");
        }
    }

    #[test]
    fn a_panel_clips_an_image_through_a_folder() {
        use kiu_core::InstanceBuilder;
        for (class, clips) in [("Frame", true), ("CanvasGroup", false)] {
            let mut doc = Doc::new(kiu_core::io::new_place(true));
            let root = doc.root();
            let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), root);
            let panel = doc.insert_builder(InstanceBuilder::new(class).with_name("Panel"), gui);
            doc.set_prop(panel, "ClipsDescendants", Some(Variant::Bool(clips)));
            let folder = doc.insert_builder(InstanceBuilder::new("Folder").with_name("Folder"), panel);
            let image = Variant::Content(rbx_types::Content::from_uri("rbxassetid://11"));
            let icon = InstanceBuilder::new("ImageLabel").with_name("Icon").with_property("ImageContent", image);
            let icon = doc.insert_builder(icon, folder);
            let at = |x: f32, w: f32| Rect::from_min_size(egui::pos2(x, 0.), egui::vec2(w, 40.));
            let mut absolute = HashMap::from([(panel, at(0., 100.)), (icon, at(10., 40.))]);
            assert_eq!(shown_images(&doc, &absolute, at(0., 200.)), BTreeMap::from([(11, icon)]), "{class}");
            absolute.insert(icon, at(120., 40.));
            assert!(shown_images(&doc, &absolute, at(0., 200.)).is_empty(), "{class}");
        }
    }

    #[test]
    fn visible_terrain_and_clothing_report_only_safe_details() {
        let mut doc = Doc::new(kiu_core::io::new_place(false));
        let ws = doc.service("Workspace").unwrap();
        let owner = doc.insert_builder(kiu_core::InstanceBuilder::new("Model").with_name("token=omit"), ws);
        let terrain = scene::NeedItem {
            need: scene::Need::Pack(7),
            role: scene::Role::Terrain(1),
            content: Some("omit content".into()),
            owner, users: 1, pixels: 10.,
            from: vec![scene::DrawnFrom::Store],
            state: scene::NeedState::Failed("HTTP 403: omit details".into()),
        };
        let fit = scene::NeedItem {
            need: scene::Need::Fit(owner),
            role: scene::Role::Clothing,
            state: scene::NeedState::Requested,
            ..terrain.clone()
        };
        let mut missing = json!({});
        let hidden = scene::NeedItem { pixels: 0., ..fit.clone() };
        let done = scene::NeedItem { state: scene::NeedState::Ready, ..fit.clone() };
        let failed = scene::NeedItem { state: scene::NeedState::Failed("missing".into()), ..fit.clone() };
        assert_eq!(super::super::fitting([&hidden, &done, &failed, &terrain].into_iter()), 0);
        assert_eq!(super::super::fitting([&hidden, &done, &failed, &fit].into_iter()), 1);
        missing_scene(&doc, &[terrain, fit], &mut missing, false);
        assert_eq!(missing["assets"]["pack"]["HTTP 403"], json!([7]));
        assert_eq!(missing["lost"], 1);
        assert_eq!(missing["reasons"]["HTTP 403"], 1);
        assert_eq!(missing["fitting"], json!(["Workspace.(redacted)"]));
        assert_eq!(missing["visible"][0]["where"], "Workspace.(redacted)");
        assert!(!missing.to_string().contains("omit"));
    }

    #[test]
    fn a_guest_picture_tells_of_plain_materials_without_failing_for_them() {
        let doc = Doc::new(kiu_core::io::new_place(false));
        let pack = scene::NeedItem {
            need: scene::Need::Pack(9),
            role: scene::Role::Material(256),
            content: None,
            owner: doc.service("Workspace").unwrap(), users: 1, pixels: 10.,
            from: vec![scene::DrawnFrom::Store],
            state: scene::NeedState::Failed("HTTP 401".into()),
        };
        let image = scene::NeedItem { need: scene::Need::Texture(5), role: scene::Role::Decal, ..pack.clone() };
        let slow = scene::NeedItem { need: scene::Need::Pack(7), state: scene::NeedState::Requested, ..pack.clone() };
        let all = vec![pack, image, slow];
        let mut guest = all.clone();
        let plain = plain_materials(&mut guest, false);
        assert_eq!(plain.iter().map(|item| item.need).collect::<Vec<_>>(), [scene::Need::Pack(9), scene::Need::Pack(7)]);
        assert_eq!(guest.iter().map(|item| item.need).collect::<Vec<_>>(), [scene::Need::Texture(5)]);
        let mut account = all.clone();
        assert!(plain_materials(&mut account, true).is_empty());
        assert_eq!(account.len(), all.len());

        let ready = || json!({"meshes":0, "textures":0, "loading":0, "pending":0});
        let mut missing = ready();
        note_plain([9, 7, 9].into_iter(), &mut missing);
        Status { plain: [8, 9].into(), ..Default::default() }.append_ids(&mut missing);
        assert_eq!(missing["plain_materials"], json!([7, 8, 9]));
        assert!(super::super::compare::world_ready(&missing));
        note_plain(std::iter::empty(), &mut missing);
        assert_eq!(missing["plain_materials"], json!([7, 8, 9]));
        let mut none = ready();
        note_plain(std::iter::empty(), &mut none);
        assert_eq!(none, ready());
        missing_scene(&doc, &guest, &mut missing, false);
        assert!(!super::super::compare::world_ready(&missing), "a refused image still fails the picture");
    }

    #[test]
    fn ready_assets_skip_the_broker_and_other_states_ask_again() {
        assert_eq!(store_fate(Held::Ready, || panic!("unexpected broker lookup")), Fate::Here);
        let mut answers = ["pending", "outside", "http_403", "time_limit"].into_iter();
        let mut reason = || answers.next();
        assert_eq!(store_fate(Held::Loading, &mut reason), Fate::Coming);
        assert_eq!(store_fate(Held::Loading, &mut reason), Fate::Lost("outside".into()));
        assert_eq!(store_fate(Held::Failed("request failed"), &mut reason), Fate::Lost("http_403".into()));
        assert_eq!(store_fate(Held::Absent, &mut reason), Fate::Lost("time_limit".into()));
    }

    #[test]
    fn only_assets_that_can_still_arrive_are_awaited() {
        assert_eq!(fate(Held::Ready, Some("http_403")), Fate::Here);
        assert_eq!(fate(Held::Loading, None), Fate::Coming);
        assert_eq!(fate(Held::Loading, Some("pending")), Fate::Coming);
        for reason in ["network", "http_429", "cache_busy"] {
            assert_eq!(fate(Held::Loading, Some(reason)), Fate::Coming);
            assert_eq!(fate(Held::Failed("request failed"), Some(reason)), Fate::Lost(reason.into()));
        }
        assert_eq!(fate(Held::Absent, Some("pending")), Fate::Coming);
        assert_eq!(fate(Held::Absent, None), Fate::Here);
        for reason in ["outside", "not_selected", "time_limit", "byte_limit", "timeout", "http_403", "http_404"] {
            assert_eq!(fate(Held::Loading, Some(reason)), Fate::Lost(reason.into()));
            assert_eq!(fate(Held::Absent, Some(reason)), Fate::Lost(reason.into()));
            assert_eq!(fate(Held::Failed("request failed"), Some(reason)), Fate::Lost(reason.into()));
        }
        // Without the broker the store's own text is reduced to a reason, never repeated.
        let Fate::Lost(reason) = fate(Held::Failed("HTTP 403 from https://example.invalid/?key=secret"), None) else {
            panic!("a failed asset is lost")
        };
        assert!(!reason.contains("example") && !reason.contains("secret") && reason.len() <= 64);
        assert_eq!(fate(Held::Failed("asset outside the saved Play scope"), None), Fate::Lost("outside".into()));
        assert_eq!(fate(Held::Failed("asset not selected for this Play"), Some("pending")), Fate::Lost("not_selected".into()));
    }

    #[test]
    fn lacking_assets_are_bounded_and_counted_once() {
        let mut lacking = Lacking::default();
        assert!(lacking.is_empty());
        for _ in 0..3 {
            lacking.mesh(7);
            lacking.texture("rbxassetid://9");
        }
        lacking.texture("");
        assert_eq!((lacking.meshes.len(), lacking.textures.len(), lacking.overflow), (1, 1, false));
        for id in 1..=MAX_TRACKED as u64 + 1 {
            lacking.mesh(id);
        }
        assert_eq!(lacking.meshes.len(), MAX_TRACKED);
        assert!(lacking.overflow && !lacking.is_empty());
    }

    #[test]
    fn terminal_reasons_are_summarised_without_hiding_the_loss() {
        let mut status = Status::default();
        status.note(Fate::Coming);
        status.note(Fate::Here);
        for i in 0..MAX_REASONS + 3 {
            status.note(Fate::Lost(format!("http_4{i:02}")));
        }
        status.note(Fate::Lost("http_400".into()));
        assert_eq!((status.coming, status.here, status.lost), (1, 1, MAX_REASONS + 4));
        assert_eq!(status.reasons.values().sum::<usize>(), status.lost);
        assert_eq!(status.reasons["other"], 3);
        assert_eq!(status.reasons["http_400"], 2);
        let mut missing = json!({"meshes":0,"textures":2,"loading":0,"pending":1});
        status.report(&mut missing);
        assert_eq!(missing["lost"], MAX_REASONS + 4);
        let mut clean = json!({"meshes":0});
        Status::default().report(&mut clean);
        assert_eq!(clean, json!({"meshes":0}));
    }

    #[test]
    fn the_first_visible_object_claims_a_shared_hud_image() {
        use kiu_core::InstanceBuilder;
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui"), doc.root());
        let area = Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(40., 40.));
        let mut absolute = HashMap::new();
        for _ in 0..4 {
            let image = Variant::Content(rbx_types::Content::from_uri("rbxassetid://12"));
            let label = InstanceBuilder::new("ImageLabel").with_property("ImageContent", image);
            absolute.insert(doc.insert_builder(label, gui), area);
        }
        let order: Vec<_> = absolute.keys().copied().collect();
        doc.set_prop(order[0], "Visible", Some(Variant::Bool(false)));
        doc.set_prop(order[1], "ImageTransparency", Some(Variant::Float32(1.)));
        assert_eq!(shown_images(&doc, &absolute, area), BTreeMap::from([(12, order[2])]));
        doc.set_prop(order[0], "Visible", Some(Variant::Bool(true)));
        assert_eq!(shown_images(&doc, &absolute, area), BTreeMap::from([(12, order[0])]));
    }

    #[test]
    fn hud_images_count_only_when_shown_inside_the_capture() {
        use kiu_core::InstanceBuilder;
        let image = |id: u64| Variant::Content(rbx_types::Content::from_uri(format!("rbxassetid://{id}")));
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), root);
        let panel = doc.insert_builder(InstanceBuilder::new("Frame").with_name("Panel"), gui);
        doc.set_prop(panel, "ClipsDescendants", Some(Variant::Bool(true)));
        let mut absolute = HashMap::new();
        absolute.insert(panel, Rect::from_min_max(egui::pos2(0., 0.), egui::pos2(100., 100.)));
        let mut add = |doc: &mut Doc, parent: Ref, name: &str, id: u64, rect: [f32; 4]| {
            let label = InstanceBuilder::new("ImageLabel").with_name(name).with_property("ImageContent", image(id));
            let r = doc.insert_builder(label, parent);
            absolute.insert(r, Rect::from_min_max(egui::pos2(rect[0], rect[1]), egui::pos2(rect[2], rect[3])));
            r
        };
        let inside = add(&mut doc, panel, "Inside", 11, [10., 10., 40., 40.]);
        add(&mut doc, panel, "Clipped", 12, [120., 10., 160., 40.]);
        add(&mut doc, gui, "Elsewhere", 13, [300., 300., 340., 340.]);
        let clear = add(&mut doc, gui, "Clear", 14, [50., 50., 60., 60.]);
        doc.set_prop(clear, "ImageTransparency", Some(Variant::Float32(1.)));
        let hidden = doc.insert_builder(InstanceBuilder::new("Frame").with_name("Hidden"), gui);
        doc.set_prop(hidden, "Visible", Some(Variant::Bool(false)));
        add(&mut doc, hidden, "Under", 15, [20., 20., 30., 30.]);
        add(&mut doc, gui, "Twin", 11, [60., 60., 90., 90.]);
        let region = Rect::from_min_max(egui::pos2(0., 0.), egui::pos2(200., 200.));
        let shown = shown_images(&doc, &absolute, region);
        assert_eq!(shown.keys().copied().collect::<Vec<_>>(), [11]);
        assert!(doc.full_name(shown[&11]).contains("Hud"));
        let narrow = Rect::from_min_max(egui::pos2(60., 60.), egui::pos2(90., 90.));
        assert_eq!(shown_images(&doc, &absolute, narrow).len(), 1);
        assert!(shown_images(&doc, &absolute, Rect::from_min_max(egui::pos2(400., 0.), egui::pos2(500., 50.))).is_empty());
        doc.set_prop(inside, "Name", Some(Variant::String("A\nB".into())));
        assert_eq!(public_place(&doc, inside), "Hud.Panel.A B");
    }

    #[test]
    fn missing_ids_are_bounded_after_deduplication() {
        let mut missing = json!({"assets":{"mesh":{"pending": (1..=MAX_TRACKED + 2).collect::<Vec<_>>()}}});
        missing["assets"]["mesh"]["pending"].as_array_mut().unwrap().push(json!(1));
        normalize(&mut missing);
        assert_eq!(missing["assets"]["mesh"]["pending"].as_array().unwrap().len(), MAX_TRACKED);
        assert_eq!(missing["tracking_limit"], true);
        assert_eq!(missing["assets_omitted"], 2);
    }

    #[test]
    fn one_picture_budget_is_shared_across_all_reasons_and_kinds() {
        let mut missing = json!({"assets":{
            "mesh":{"pending":(1..=MAX_TRACKED).collect::<Vec<_>>()},
            "texture":{"pending":[1,2,2],"http_403":[3,4]},
            "hud":{"outside":[5]}
        }});
        normalize(&mut missing);
        let total: usize = missing["assets"].as_object().unwrap().values()
            .flat_map(|reasons| reasons.as_object().unwrap().values())
            .map(|ids| ids.as_array().unwrap().len()).sum();
        assert_eq!(total, MAX_TRACKED);
        assert_eq!(missing["assets_omitted"], 5);
        assert_eq!(missing["tracking_limit"], true);
    }

    #[test]
    fn denied_image_and_pending_image_outside_crop_do_not_hold_the_picture() {
        use super::super::{Shot, asset_cutoff, hud_wait};
        use kiu_engine::assets::*;
        use std::sync::{Arc, Mutex, mpsc};
        use std::time::{Duration, Instant};
        struct Deny(Mutex<mpsc::Receiver<()>>);
        impl AssetSource for Deny {
            fn fetch(&self, request: AssetRequest, deadline: Instant) -> AssetBytes {
                if request.key.id == 12 {
                    let _ = self.0.lock().unwrap().recv_timeout(deadline.saturating_duration_since(Instant::now()));
                }
                Err(AssetFailure::Permanent { status: 403 })
            }
        }
        let scope = AssetScope { workspace: [1; 32], account_id: 1, place_id: 0, universe_id: 0 };
        let budget = AssetBudget { ram_bytes: 1 << 20, disk_bytes: 0 };
        let pool = AssetStores::new(scope, std::env::temp_dir(), budget);
        let (done, blocked) = mpsc::channel();
        let run = pool.begin(scope, Some(Arc::new(Deny(Mutex::new(blocked))))).unwrap();
        let textures = &run.stores().textures;
        let (send, receive) = mpsc::channel();
        textures.set_on_ready(move || { let _ = send.send(()); });
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let gui = doc.insert_builder(kiu_core::InstanceBuilder::new("ScreenGui").with_name("Hud"), doc.root());
        let mut absolute = HashMap::new();
        for (id, x) in [(11, 0.), (12, 40.)] {
            let image = Variant::Content(rbx_types::Content::from_uri(format!("rbxassetid://{id}")));
            let label = kiu_core::InstanceBuilder::new("ImageLabel").with_name("token=omit").with_property("ImageContent", image);
            let rect = Rect::from_min_size(egui::pos2(x, 0.), egui::vec2(8., 8.));
            absolute.insert(doc.insert_builder(label, gui), rect);
        }
        let _ = textures.request(11);
        receive.recv_timeout(Duration::from_secs(5)).unwrap();
        assert_eq!(texture_fate(textures, 11), Fate::Lost("HTTP 403".into()));
        let _ = textures.request(12);
        let crop = Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(20., 20.));
        let shown = shown_images(&doc, &absolute, crop).into_keys().collect::<Vec<_>>();
        assert_eq!(shown, [11]);
        assert!(held(&doc, &absolute, textures, 2, &[11, 12]));
        let wake = super::super::ready::Wake::default();
        let (_, waited) = wake.settle(Instant::now() + Duration::from_secs(2), || {
            ((), held(&doc, &absolute, textures, 2, &shown))
        });
        assert_eq!(waited, Duration::ZERO);
        let area = Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(80., 40.));
        let size = [80, 40];
        let full = Shot::default();
        assert_eq!(hud_wait(&doc, area, size, &full, &absolute, textures, 2), Some(vec![11, 12]));
        let (rows, omitted, status) = missing_visible(&doc, &shown_images(&doc, &absolute, crop), textures);
        assert_eq!((status.lost, status.coming, rows.len(), omitted), (1, 0, 1, 0));
        assert_eq!(rows[0]["id"], 11);
        assert_eq!(rows[0]["where"], "Hud.(redacted)");
        assert_eq!(rows[0]["reason"], "HTTP 403");
        for ms in [500, 2000, 30_000] {
            let shot = Shot::parse(&json!({"region":[0,0,20,20], "wait_assets":ms as f64 / 1000.})).unwrap();
            let start = Instant::now();
            let until = asset_cutoff(start, start + Duration::from_secs(60), shot.wait_assets, None, None);
            assert_eq!(until - start, Duration::from_millis(ms));
            let (held, waited) = wake.settle(until, || {
                let pending = hud_wait(&doc, area, size, &shot, &absolute, textures, 2).is_some();
                (pending, pending)
            });
            assert!(!held);
            assert_eq!(waited, Duration::ZERO);
        }
        done.send(()).unwrap();
        receive.recv_timeout(Duration::from_secs(5)).unwrap();
        assert_eq!(texture_fate(textures, 12), Fate::Lost("HTTP 403".into()));
        assert!(hud_wait(&doc, area, size, &full, &absolute, textures, 2).is_none());
    }

    #[test]
    fn a_refused_image_holds_no_capture_while_another_can_still_arrive() {
        use kiu_core::InstanceBuilder;
        let image = |id: u64| Variant::Content(rbx_types::Content::from_uri(format!("rbxassetid://{id}")));
        let mut doc = Doc::new(kiu_core::io::new_place(true));
        let root = doc.root();
        let gui = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), root);
        let bounds = Rect::from_min_max(egui::pos2(0., 0.), egui::pos2(8., 8.));
        let mut absolute = HashMap::new();
        absolute.insert(gui, bounds);
        for id in [11, 12, 12, 13] {
            let label = InstanceBuilder::new("ImageLabel").with_property("ImageContent", image(id));
            absolute.insert(doc.insert_builder(label, gui), bounds);
        }
        // Two images refused for good: up to two of the GUI's fetches are their stand-ins.
        let refused = |id: u64| if id == 13 { Fate::Here } else { Fate::Lost("byte_limit".into()) };
        assert!(!held_by(&doc, &absolute, 1, refused));
        assert!(!held_by(&doc, &absolute, 2, refused));
        assert!(held_by(&doc, &absolute, 3, refused));
        // One the store is still loading holds the capture whatever the count.
        let loading = |id: u64| if id == 13 { Fate::Coming } else { Fate::Lost("http_403".into()) };
        assert!(held_by(&doc, &absolute, 1, loading));
        // With nothing refused every fetch is awaited, as before.
        assert!(held_by(&doc, &absolute, 1, |_| Fate::Here));
        assert!(!held_by(&doc, &absolute, 0, |_| Fate::Here));
    }
}
