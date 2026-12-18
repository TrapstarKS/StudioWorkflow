//! Studio grants are asked per asset and never reused. A seed asks for the saved place's assets in
//! a bounded parallel batch; a Play asks when the engine first needs one of them.
#[path = "asset_cache.rs"]
mod cache;

use kiu_core::{Doc, Variant};
use kiu_net::account::Session;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{Read, Write};
use std::net::{Ipv4Addr, Shutdown, TcpListener, TcpStream};
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, OnceLock};
use std::time::{Duration, Instant};

pub const MAX_ASSETS: usize = 16384;
const MAX_BYTES: usize = 4 * 1024 * 1024;
// The request shares one allowance across downloads and private cache reads.
const TOTAL_BYTES: usize = 256 * 1024 * 1024;
// A seed stops asking here and lists the rest as timeout. Callers give the process 315 s.
const DEADLINE: Duration = Duration::from_secs(270);
// One delivery to a running Play, under the 60 s the engine waits for an asset.
const WINDOW: Duration = Duration::from_secs(45);
const REQUEST: Duration = Duration::from_secs(4);
const TRANSFER: Duration = Duration::from_secs(20);
const REVERIFY: Duration = Duration::from_secs(10);
const WORKERS: usize = 8;
// Sends of one request while Roblox answers HTTP 429: 1, 2, 4 and 8 s apart.
const ATTEMPTS: u32 = 5;
const SAMPLES: usize = 8;
const BYTE_LIMIT: &str = "asset_auth: authorized content exceeds the byte limit";
const SPENT: &str = "asset_auth: the byte budget of this request is spent";
const EMPTY: &str = "asset_auth: empty asset";
const UNAVAILABLE: &str = "asset_auth: HTTP 404, asset unavailable";
const REDIRECT: &str = "asset_auth: redirect refused";
const NETWORK: &str = "asset_auth: asset request failed";
const REVOKED: &str = "asset_auth: HTTP 401, Studio session no longer verified";
const TIMEOUT: &str = "asset_auth: Studio asset time limit reached";
const CHANGED: &str = "asset_auth: Studio account changed or signed out";
const EXPIRED: &str = "asset_auth: HTTP 401, Studio authorization expired or unavailable";
const DENIED: &str = "asset_auth: HTTP 403, access denied for this account";
const LIMITED: &str = "asset_auth: HTTP 429, asset rate limit reached";
const INVALID: &str = "asset_auth: unsupported or invalid asset delivery response";
const OUTSIDE: &str = "asset outside the saved Play scope";
const CHANNEL: &str = "asset_auth: cannot open the local asset channel";
type Checked<T> = Result<T, &'static str>;

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

struct Gate {
    free: Mutex<usize>,
    wake: Condvar,
}

struct Turn<'a>(&'a Gate);

impl Gate {
    const fn new(turns: usize) -> Self {
        Self { free: Mutex::new(turns), wake: Condvar::new() }
    }

    fn enter(&self) -> Turn<'_> {
        let mut free = held(&self.free);
        while *free == 0 {
            free = self.wake.wait(free).unwrap_or_else(|poisoned| poisoned.into_inner());
        }
        *free -= 1;
        Turn(self)
    }
}

impl Drop for Turn<'_> {
    fn drop(&mut self) {
        *held(&self.0.free) += 1;
        self.0.wake.notify_one();
    }
}

// A decoded 4096 x 4096 image takes 64 MiB: the parallel workers take turns.
static DECODES: Gate = Gate::new(2);

struct Options {
    limit: usize,
    place: Option<u64>,
}

fn options(request: &Value) -> Result<Options, String> {
    let limit = match request.get("asset_limit") {
        None => MAX_ASSETS,
        Some(value) => value.as_u64().filter(|limit| (1..=MAX_ASSETS as u64).contains(limit))
            .ok_or("asset_limit must be an integer from 1 to 16384")? as usize,
    };
    // Only the host sets this, from the place it downloaded itself. A file name is never read.
    let place = match request.get("asset_place_id") {
        None => None,
        Some(value) => Some(value.as_u64().filter(|place| (1..=i64::MAX as u64).contains(place))
            .ok_or("asset_place_id must be a positive integer")?),
    };
    Ok(Options { limit, place })
}

fn checked(request: &Value, seed: bool) -> Result<bool, String> {
    let Some(mode) = request.get("asset_auth") else {
        for field in ["asset_limit", "asset_place_id"] {
            if request.get(field).is_some() {
                return Err(format!("{field} requires asset_auth studio"));
            }
        }
        return Ok(false);
    };
    if mode != "studio" {
        return Err("asset_auth must be studio or omitted".into());
    }
    if request.get("allow_http").is_some_and(|v| v != false)
        || request.get("seed_from_real").is_some_and(|v| v != false)
        || !(request["seed"].is_null() || request["seed"].as_array().is_some_and(Vec::is_empty))
    {
        return Err("asset_auth requires local saves without seeds or game HTTP".into());
    }
    let known = ["file", "seconds", "probe", "probe_target", "allow_http", "limit", "strict_apis",
        "user", "on", "asset_auth", "profile_dir", "reset_profile", "seed", "perf", "local_scripts", "capture_dir",
        "asset_limit", "asset_place_id", "reset_failed_assets"];
    if request.as_object().is_none_or(|fields| fields.keys().any(|k| {
        !known.contains(&k.as_str()) && !crate::play::FIELDS.contains(&k.as_str()) && !(seed && k == "ids")
    })) {
        return Err("asset_auth accepts only native Play options".into());
    }
    options(request)?;
    reset_requested(request)?;
    Ok(true)
}

pub fn requested(request: &Value) -> Result<bool, String> {
    checked(request, false)
}

/// Whether the run asked to forget the HTTP 401 and 403 refusals of its signed-out asset cache.
pub fn reset_requested(request: &Value) -> Result<bool, String> {
    match request.get("reset_failed_assets") {
        None => Ok(false),
        Some(Value::Bool(reset)) => Ok(*reset),
        Some(_) => Err("reset_failed_assets must be true or false".into()),
    }
}

/// Forgets those refusals under the engine's cache root. Returns how many.
pub fn forget_denials(root: &Path) -> usize {
    cache::forget_denials(root)
}

pub fn local_file(path: &Path) -> Result<(), String> {
    let name = path.to_str().ok_or("asset_auth requires a local place")?;
    #[cfg(windows)]
    if path.components().any(|part| match part {
        std::path::Component::Prefix(prefix) => !matches!(prefix.kind(), std::path::Prefix::Disk(_)) || !path.is_absolute(),
        std::path::Component::Normal(piece) => piece.to_string_lossy().contains(':'),
        _ => false,
    }) {
        return Err("asset_auth requires a local drive path".into());
    }
    if (name.starts_with(['/', '\\']) && name[1..].starts_with(['/', '\\'])) || name.contains('\0')
        || !path.extension().and_then(|s| s.to_str()).is_some_and(|s| s.eq_ignore_ascii_case("rbxl") || s.eq_ignore_ascii_case("rbxlx"))
        || path.components().any(|p| matches!(p, std::path::Component::ParentDir))
        || !cache::plain_file(path)
    {
        return Err("asset_auth requires a local .rbxl or .rbxlx file without links".into());
    }
    Ok(())
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Kind {
    Mesh,
    Texture,
    Decal,
    Sound,
    Animation,
}

impl Kind {
    fn label(self) -> &'static str {
        match self {
            Self::Mesh => "mesh",
            Self::Texture => "texture",
            Self::Decal => "decal",
            Self::Sound => "sound",
            Self::Animation => "animation",
        }
    }

    fn property(class: &str, property: &str) -> Option<Self> {
        match (class, property) {
            ("MeshPart" | "SpecialMesh", "MeshId" | "MeshContent") => Some(Self::Mesh),
            ("MeshPart" | "SpecialMesh", "TextureID" | "TextureId" | "TextureContent")
            | ("Texture" | "Decal" | "ParticleEmitter" | "Beam" | "Trail", "Texture" | "TextureContent")
            | ("ImageLabel" | "ImageButton", "Image" | "ImageContent" | "HoverImage" | "PressedImage")
            | ("SurfaceAppearance" | "MaterialVariant", "ColorMap" | "MetalnessMap" | "NormalMap" | "RoughnessMap"
                | "ColorMapContent" | "MetalnessMapContent" | "NormalMapContent" | "RoughnessMapContent" | "EmissiveMaskContent")
            | ("Sky", "SkyboxBk" | "SkyboxDn" | "SkyboxFt" | "SkyboxLf" | "SkyboxRt" | "SkyboxUp" | "SunTextureId" | "MoonTextureId") => Some(Self::Texture),
            ("Sound", "SoundId" | "AudioContent") => Some(Self::Sound),
            ("Animation", "AnimationId" | "AnimationContent") => Some(Self::Animation),
            _ => None,
        }
    }

    fn target(self) -> (&'static str, &'static str, u64) {
        match self {
            Self::Mesh => ("meshes", "mesh", 4),
            Self::Texture => ("textures", "img", 1),
            Self::Decal => ("decals", "xml", 13),
            Self::Sound => ("audio", "audio", 3),
            Self::Animation => ("anims", "rbxm", 24),
        }
    }

    fn accepts(self, bytes: &[u8]) -> bool {
        if !(16..=MAX_BYTES).contains(&bytes.len()) {
            return false;
        }
        match self {
            Self::Mesh => bytes.starts_with(b"version ") && bytes[8].is_ascii_digit(),
            Self::Decal => decal_id(bytes).is_some(),
            Self::Texture => image::ImageReader::new(std::io::Cursor::new(bytes))
                .with_guessed_format().ok().and_then(|r| r.into_dimensions().ok())
                .is_some_and(|(w,h)| (1..=4096).contains(&w) && (1..=4096).contains(&h)),
            Self::Animation => bytes.starts_with(b"<roblox!\x89\xff\r\n\x1a\n"),
            Self::Sound => bytes.starts_with(b"OggS") || bytes.starts_with(b"ID3")
                || bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WAVE"
                || bytes[0] == 0xff && bytes[1] & 0xe0 == 0xe0,
        }
    }

    fn valid_download(self, bytes: &[u8]) -> bool {
        if self != Self::Texture {
            return self.accepts(bytes);
        }
        if !(16..=MAX_BYTES).contains(&bytes.len()) {
            return false;
        }
        let Ok(mut reader) = image::ImageReader::new(std::io::Cursor::new(bytes)).with_guessed_format() else {
            return false;
        };
        let mut limits = image::Limits::default();
        limits.max_image_width = Some(4096);
        limits.max_image_height = Some(4096);
        limits.max_alloc = Some(80 * 1024 * 1024);
        reader.limits(limits);
        let _turn = DECODES.enter();
        reader.decode().is_ok_and(|image| image.width() > 0 && image.height() > 0)
    }
}

fn numeric_id(value: &str) -> Option<u64> {
    let digits = ["rbxassetid://", "https://www.roblox.com/asset/?id=", "http://www.roblox.com/asset/?id=",
        "https://www.roblox.com/asset?id=", "http://www.roblox.com/asset?id="]
        .iter().find_map(|prefix| value.strip_prefix(*prefix))?;
    if digits.len() > 19 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    digits.parse().ok().filter(|&id| id > 0 && id <= i64::MAX as u64)
}

type Assets = BTreeMap<u64, Kind>;

/// The assets the saved place names in its own properties. Nothing else is ever asked for.
#[derive(Debug, Default, Eq, PartialEq)]
struct Scope {
    assets: Assets,
    // Named as two kinds of asset: neither can be checked, so the id is never asked for.
    conflicts: BTreeSet<u64>,
}

fn scope(doc: &Doc, limit: usize) -> Result<Scope, String> {
    let mut found = Scope::default();
    for instance in doc.dom.descendants() {
        for (name, value) in instance.properties.iter() {
            let Some(kind) = Kind::property(instance.class.as_str(), name.as_str()) else { continue };
            let text = match value {
                Variant::ContentId(id) => id.as_str(),
                Variant::Content(content) => content.as_uri().unwrap_or_default(),
                Variant::String(text) => text,
                _ => continue,
            };
            let Some(id) = numeric_id(text) else { continue };
            match found.assets.get(&id) {
                Some(&known) if known != kind => {
                    found.conflicts.insert(id);
                }
                Some(_) => {}
                None if found.assets.len() >= limit => {
                    return Err(format!("asset_auth: saved place exceeds asset_limit of {limit} distinct static assets"));
                }
                None => {
                    found.assets.insert(id, kind);
                }
            }
        }
    }
    Ok(found)
}

fn status(code: u16) -> Checked<()> {
    match code {
        200 => Ok(()),
        204 => Err(EMPTY),
        401 => Err(EXPIRED),
        403 => Err(DENIED),
        429 => Err(LIMITED),
        300..=399 => Err(REDIRECT),
        404 => Err(UNAVAILABLE),
        _ => Err(INVALID),
    }
}

/// A validated CDN address. `url` may end in the signature Roblox issued for this request: it
/// stays in memory and goes to that host alone, never to a log, report, file or the engine.
/// `content` is the CDN's name for the bytes, which is all a cache entry keeps of it.
#[derive(Eq, PartialEq)]
struct Location {
    url: String,
    content: String,
}

impl std::fmt::Debug for Location {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Location({})", self.content)
    }
}

// https://<label>.rbxcdn.com/[up to 3 short folders/]<32 or 64 hex>[?signature]. No userinfo,
// port, other host, dot segment or escape can pass.
fn location(text: &str, kind: Kind) -> Checked<(Location, Kind)> {
    if text.len() > 64 * 1024 {
        return Err(INVALID);
    }
    if text.trim().is_empty() {
        return Err(EMPTY);
    }
    let body: Value = serde_json::from_str(text).map_err(|_| INVALID)?;
    if let Some(errors) = body.get("errors") {
        let errors = errors.as_array().ok_or(INVALID)?;
        if let Some(first) = errors.first() {
            status(first["code"].as_u64().and_then(|c| u16::try_from(c).ok()).unwrap_or(0))?;
            return Err(INVALID);
        }
    }
    let actual = match body.get("assetTypeId") {
        None => kind,
        Some(v) if v.as_u64() == Some(kind.target().2) => kind,
        Some(v) if kind == Kind::Texture && v.as_u64() == Some(13) => Kind::Decal,
        _ => return Err(INVALID),
    };
    let address = match (body.get("location"), body.get("locations")) {
        (Some(one), None) => one.as_str(),
        (None, Some(many)) if many.as_array().is_some_and(|a| a.len() == 1) => many[0]["location"].as_str(),
        _ => None,
    }.ok_or(INVALID)?;
    let (host, rest) = address.strip_prefix("https://").and_then(|s| s.split_once('/')).ok_or(INVALID)?;
    let label = host.strip_suffix(".rbxcdn.com").ok_or(INVALID)?;
    let (path, query) = rest.split_once('?').unwrap_or((rest, ""));
    let mut folders: Vec<&str> = path.split('/').collect();
    let content = folders.pop().unwrap_or_default();
    if !(1..=63).contains(&label.len()) || !label.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        || folders.len() > 3
        || !folders.iter().all(|part| (1..=8).contains(&part.len()) && part.bytes().all(|b| b.is_ascii_alphanumeric()))
        || !matches!(content.len(), 32 | 64) || !content.bytes().all(|b| b.is_ascii_hexdigit())
        || query.len() > 2048 || !query.bytes().all(|b| b.is_ascii_graphic() && !b"#\"<>\\^`{|}".contains(&b))
    {
        return Err(INVALID);
    }
    let mut url = format!("https://{host}/{path}");
    if !query.is_empty() {
        url.push('?');
        url.push_str(query);
    }
    Ok((Location { url, content: content.to_ascii_lowercase() }, actual))
}

// Only a delivery explicitly typed as a Decal can name a single additional image.
fn decal_id(bytes: &[u8]) -> Option<u64> {
    use xml::reader::{EventReader, XmlEvent};
    if bytes.len() > 64 * 1024 || bytes.contains(&0) || bytes.windows(2).any(|s| s == b"<!") {
        return None;
    }
    let mut path = Vec::<String>::new();
    let mut decal = false;
    let mut texture = false;
    let mut result = None;
    for event in EventReader::new(bytes) {
        match event.ok()? {
            XmlEvent::StartElement { name, attributes, .. } => {
                if path.len() >= 8 || name.namespace.is_some() {
                    return None;
                }
                let attr = |key: &str| attributes.iter()
                    .find(|a| a.name.local_name == key && a.name.namespace.is_none()).map(|a| a.value.as_str());
                if name.local_name == "Item" {
                    if decal || path != ["roblox"] || attr("class") != Some("Decal") {
                        return None;
                    }
                    decal = true;
                }
                if name.local_name == "Content" && attr("name") == Some("Texture") {
                    if !decal || texture || result.is_some() || path != ["roblox", "Item", "Properties"] {
                        return None;
                    }
                    texture = true;
                } else if texture && (path.len() != 4 || name.local_name != "url" || result.is_some()) {
                    return None;
                }
                path.push(name.local_name);
            }
            XmlEvent::Characters(value) if texture => {
                if result.is_some() || path.len() != 5 {
                    return None;
                }
                result = Some(numeric_id(value.trim())?);
            }
            XmlEvent::EndElement { .. } => {
                if texture && path.len() == 4 {
                    result?;
                    texture = false;
                }
                path.pop()?;
            }
            XmlEvent::ProcessingInstruction { .. } => return None,
            _ => {}
        }
    }
    result
}

// No cookie, proxy or redirect: the signature reaches the validated host and nothing else.
fn download(agent: &ureq::Agent, location: &Location, limit: usize, deadline: Instant) -> Checked<Vec<u8>> {
    let left = deadline.saturating_duration_since(Instant::now()).min(TRANSFER);
    if left.is_zero() {
        return Err(TIMEOUT);
    }
    if limit == 0 {
        return Err(BYTE_LIMIT);
    }
    let mut response = agent.get(location.url.as_str()).header("Accept-Encoding", "identity")
        .config().timeout_global(Some(left)).build().call().map_err(|_| NETWORK)?;
    status(response.status().as_u16())?;
    if response.headers().contains_key("Content-Encoding") {
        return Err(INVALID);
    }
    let mut bytes = Vec::new();
    let read = response.body_mut().as_reader().take(limit as u64 + 1).read_to_end(&mut bytes);
    if bytes.len() > limit {
        return Err(BYTE_LIMIT);
    }
    read.map_err(|_| NETWORK)?;
    Ok(bytes)
}

// The asset_access reason of an asset. Any other error ends the whole request. The host accepts
// only these names, so a spent time or byte budget has none of its own here.
fn reason(error: &'static str) -> Option<&'static str> {
    Some(match error {
        EXPIRED => "http_401",
        DENIED => "http_403",
        UNAVAILABLE => "http_404",
        LIMITED => "http_429",
        EMPTY => "empty",
        INVALID | BYTE_LIMIT => "invalid",
        REDIRECT => "redirect",
        NETWORK | TIMEOUT | SPENT => "network",
        cache::BUSY => "cache_busy",
        _ => return None,
    })
}

// The same in the list of failed ids, which tells a spent budget from a failed request.
fn listed(error: &'static str) -> &'static str {
    match error {
        TIMEOUT => "timeout",
        SPENT => "other",
        _ => reason(error).unwrap_or("other"),
    }
}

#[derive(Default)]
struct Failure {
    count: usize,
    samples: Vec<Value>,
}

#[derive(Clone, Copy)]
struct Outcome {
    error: Option<&'static str>,
    stage: &'static str,
    kind: Kind,
    // The decal's image, when that is what failed.
    related: u64,
    hit: bool,
}

/// What one request asked of the Studio account, for the report.
#[derive(Default)]
pub struct Access {
    total: usize,
    hits: usize,
    bytes: usize,
    failed: usize,
    reasons: BTreeMap<&'static str, Failure>,
    failures: Vec<(u64, &'static str)>,
    // Assets the time and the byte budget of the request left without an answer.
    late: usize,
    spent: usize,
    statics: usize,
    outside: usize,
    on_demand: bool,
}

impl Access {
    pub fn complete(&self) -> bool {
        self.failed == 0
    }

    fn count(&mut self, id: u64, outcome: &Outcome) {
        self.total += 1;
        let Some((error, reason)) = outcome.error.and_then(|error| Some((error, reason(error)?))) else {
            self.hits += usize::from(outcome.hit);
            return;
        };
        self.failed += 1;
        self.late += usize::from(error == TIMEOUT);
        self.spent += usize::from(error == SPENT);
        self.failures.push((id, listed(error)));
        let entries = self.reasons.entry(reason).or_default();
        entries.count += 1;
        if entries.samples.len() < SAMPLES {
            let mut sample = json!({"id":id, "stage":outcome.stage, "kind":outcome.kind.label()});
            if outcome.related != id {
                sample["related_id"] = json!(outcome.related);
            }
            entries.samples.push(sample);
        }
    }

    pub fn report(&self, result: &mut Value) {
        let mut reasons = json!({});
        let mut truncated = false;
        for (&reason, failure) in &self.reasons {
            let more = failure.count > failure.samples.len();
            reasons[reason] = json!({"count":failure.count, "samples":failure.samples, "truncated":more});
            truncated |= more;
        }
        let total = self.total;
        let authorized = total - self.failed;
        result["asset_auth"] = json!("studio");
        result["asset_access"] = json!({
            "scope":"saved_static", "authorized":authorized, "cache_hits":self.hits,
            "downloaded":authorized-self.hits, "bytes":self.bytes, "total":total,
            "complete":self.complete(), "failed":self.failed, "truncated":truncated, "reasons":reasons,
        });
        // Every failed id, for a later seed of only those. One entry per asset of the scope at most.
        let failures: Vec<Value> = self.failures.iter().map(|&(id, reason)| json!({"id":id, "reason":reason})).collect();
        result["asset_failures"] = json!(failures);
        result["asset_failures_truncated"] = json!(false);
        result["asset_scope"] = json!({
            "static":self.statics, "asked":total, "outside":self.outside,
            "time_limit":self.late, "byte_limit":self.spent,
            "mode":if self.on_demand { "on_demand" } else { "batch" },
        });
        if !self.complete() {
            result["asset_note"] = json!(format!(
                "{} of {total} saved assets asked for are unavailable. Check asset_access.reasons and Studio permissions. Rendering may be incomplete.",
                self.failed));
        }
    }
}

fn budget(deadline: Instant) -> Checked<Duration> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(TIMEOUT);
    }
    Ok(remaining.min(REQUEST))
}

fn verify_principal(code: u16, text: &str, principal: u64) -> Checked<()> {
    match code {
        401 => return Err(REVOKED),
        403 => return Err("asset_auth: HTTP 403, Studio account verification denied"),
        429 => return Err(LIMITED),
        200 if text.len() <= 64 * 1024 => {}
        _ => return Err("asset_auth: Studio account could not be verified"),
    }
    if principal == 0 || serde_json::from_str::<Value>(text).ok().and_then(|v| v["id"].as_u64()) != Some(principal) {
        return Err(CHANGED);
    }
    Ok(())
}

trait Source: Send + Sync {
    /// Whether the Studio account is still the one that started. `verify` asks Roblox.
    fn check(&self, verify: bool) -> Checked<()>;
    fn grant(&self, id: u64, budget: Duration) -> Checked<String>;
    fn content(&self, location: &Location, limit: usize, deadline: Instant) -> Checked<Vec<u8>>;
}

struct Studio {
    session: Session,
    principal: u64,
    cdn: ureq::Agent,
    seen: Mutex<Option<Instant>>,
}

impl Source for Studio {
    fn check(&self, verify: bool) -> Checked<()> {
        {
            // Reading the Studio sign-in costs a credential lookup: parallel workers share one.
            let mut seen = held(&self.seen);
            if verify || seen.is_none_or(|at| at.elapsed() >= Duration::from_millis(250)) {
                if kiu_mesh::studio_user_id() != Some(self.principal) {
                    return Err(CHANGED);
                }
                *seen = Some(Instant::now());
            }
        }
        if verify {
            let (code, text) = self.session.get_with_timeout("https://users.roblox.com/v1/users/authenticated", REQUEST)
                .map_err(|_| "asset_auth: Studio account could not be verified")?;
            verify_principal(code, &text, self.principal)?;
        }
        Ok(())
    }

    fn grant(&self, id: u64, budget: Duration) -> Checked<String> {
        let endpoint = format!("https://assetdelivery.roblox.com/v2/assetId/{id}");
        let (code, text) = self.session.get_with_timeout(&endpoint, budget).map_err(|_| NETWORK)?;
        status(code)?;
        Ok(text)
    }

    fn content(&self, location: &Location, limit: usize, deadline: Instant) -> Checked<Vec<u8>> {
        download(&self.cdn, location, limit, deadline)
    }
}

fn studio() -> Checked<Studio> {
    let principal = kiu_mesh::studio_user_id().filter(|id| *id != 0).ok_or("asset_auth: no active Studio account")?;
    let session = Session::from_studio().map_err(|error| {
        let message = error.to_string();
        if message.contains("expired") || message.contains("401") { EXPIRED }
        else if message.contains("403") || message.contains("refused") { DENIED }
        else if message.contains("429") { LIMITED }
        else { "asset_auth: Studio session unavailable or unverified" }
    })?;
    if session.profile.id != principal {
        return Err(CHANGED);
    }
    // The session owns its transport. The CDN client never receives credentials.
    kiu_mesh::use_account_cache(0);
    let cdn: ureq::Agent = ureq::Agent::config_builder().proxy(None).max_redirects(0)
        .http_status_as_error(false).timeout_global(Some(TRANSFER)).build().into();
    Ok(Studio { session, principal, cdn, seen: Mutex::new(None) })
}

fn connect() -> Result<Studio, String> {
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    std::thread::Builder::new().spawn(move || {
        let _ = tx.send(studio());
    }).map_err(|_| "asset_auth: cannot start asset preparation")?;
    Ok(rx.recv_timeout(Duration::from_secs(30)).map_err(|_| TIMEOUT)??)
}

struct Bytes {
    left: usize,
    spent: usize,
}

// Where a delivery stopped, for its report.
struct Trace {
    source: u64,
    kind: Kind,
    stage: &'static str,
}

struct Broker<S> {
    source: S,
    store: cache::Cache,
    scope: Scope,
    // A seed has one deadline. A Play gives each delivery its own window.
    deadline: Option<Instant>,
    // The first pause after an HTTP 429. It doubles on every further one.
    pace: Duration,
    bytes: Mutex<Bytes>,
    pause: Mutex<Instant>,
    verified: Mutex<Option<Instant>>,
    fatal: Mutex<Option<&'static str>>,
    outcomes: Mutex<BTreeMap<u64, Outcome>>,
    outside: Mutex<BTreeSet<u64>>,
}

impl<S: Source> Broker<S> {
    fn new(source: S, store: cache::Cache, scope: Scope, deadline: Option<Instant>) -> Self {
        Self {
            source, store, scope, deadline,
            pace: Duration::from_secs(1),
            bytes: Mutex::new(Bytes { left: TOTAL_BYTES, spent: 0 }),
            pause: Mutex::new(Instant::now()),
            verified: Mutex::new(None),
            fatal: Mutex::new(None),
            outcomes: Mutex::new(BTreeMap::new()),
            outside: Mutex::new(BTreeSet::new()),
        }
    }

    fn fatal(&self) -> Option<&'static str> {
        *held(&self.fatal)
    }

    // An id the saved place does not name is counted and never asked for.
    fn refuse(&self, id: u64) {
        let mut outside = held(&self.outside);
        if outside.len() < MAX_ASSETS {
            outside.insert(id);
        }
    }

    // HTTP 429 pauses every worker, then this request is sent again.
    fn retry<T>(&self, until: Instant, call: impl Fn() -> Checked<T>) -> Checked<T> {
        for attempt in 0..ATTEMPTS {
            loop {
                let wait = held(&self.pause).saturating_duration_since(Instant::now());
                if wait.is_zero() {
                    break;
                }
                if Instant::now() + wait >= until {
                    return Err(TIMEOUT);
                }
                std::thread::sleep(wait);
            }
            budget(until)?;
            match call() {
                Err(LIMITED) => {
                    let mut pause = held(&self.pause);
                    *pause = (*pause).max(Instant::now() + self.pace * (1u32 << attempt));
                }
                other => return other,
            }
        }
        Err(LIMITED)
    }

    // Reserved whole, so parallel downloads cannot pass the total together.
    fn reserve(&self) -> Checked<usize> {
        let mut bytes = held(&self.bytes);
        let take = bytes.left.min(MAX_BYTES);
        if take == 0 {
            return Err(SPENT);
        }
        bytes.left -= take;
        Ok(take)
    }

    fn settle(&self, reserved: usize, used: usize) {
        let mut bytes = held(&self.bytes);
        let used = used.min(reserved);
        bytes.left += reserved - used;
        bytes.spent += used;
    }

    // A single 401 or 403 cannot distinguish a denied asset from a revoked session.
    fn reverify(&self) -> Checked<()> {
        let mut verified = held(&self.verified);
        if verified.is_some_and(|at| at.elapsed() < REVERIFY) {
            return Ok(());
        }
        self.source.check(true)?;
        *verified = Some(Instant::now());
        Ok(())
    }

    fn attempt(&self, id: u64, kind: Kind, until: Instant, trace: &mut Trace) -> Checked<(Vec<u8>, bool)> {
        let mut all_hits = true;
        loop {
            let source = trace.source;
            trace.stage = "permission";
            trace.kind = kind;
            let text = self.retry(until, || {
                self.source.check(false)?;
                self.source.grant(source, budget(until)?)
            })?;
            let (found, delivered) = location(&text, kind)?;
            trace.kind = delivered;
            if delivered == Kind::Decal && source != id {
                return Err(INVALID);
            }
            self.source.check(false)?;
            trace.stage = "cdn";
            let stage = &mut trace.stage;
            let (data, hit) = self.store.content(source, delivered, &found.content, until, || {
                let reserved = self.reserve()?;
                let received = self.retry(until, || self.source.content(&found, reserved, until));
                // Content cut at the limit was transferred too.
                let over = received.as_ref().is_err_and(|&error| error == BYTE_LIMIT);
                self.settle(reserved, if over { reserved } else { received.as_ref().map_or(0, Vec::len) });
                // Under a whole reservation it is the request's budget that ended, not the asset's.
                let data = received.map_err(|error| if over && reserved < MAX_BYTES { SPENT } else { error })?;
                // An account that changed during the download must not publish.
                self.source.check(false)?;
                *stage = "content";
                if data.is_empty() {
                    return Err(EMPTY);
                }
                Ok(data)
            })?;
            if hit {
                // Downloads already settled their reservation. Only a hit bypasses the callback.
                let mut bytes = held(&self.bytes);
                bytes.left = bytes.left.checked_sub(data.len()).ok_or(SPENT)?;
                bytes.spent += data.len();
            }
            all_hits &= hit;
            self.source.check(false)?;
            budget(until)?;
            if delivered == Kind::Decal {
                trace.source = decal_id(&data).filter(|&child| child != id).ok_or(INVALID)?;
                continue;
            }
            return Ok((data, all_hits));
        }
    }

    /// One asset of the scope, freshly granted: from the private cache or the CDN.
    fn deliver(&self, id: u64) -> Checked<Vec<u8>> {
        let Some(&kind) = self.scope.assets.get(&id) else {
            self.refuse(id);
            return Err(OUTSIDE);
        };
        if let Some(error) = self.fatal() {
            return Err(error);
        }
        let until = self.deadline.unwrap_or_else(|| Instant::now() + WINDOW);
        let mut trace = Trace { source: id, kind, stage: "permission" };
        let result = if self.scope.conflicts.contains(&id) { Err(INVALID) } else { self.attempt(id, kind, until, &mut trace) };
        let error = match result {
            Ok((data, hit)) => {
                held(&self.outcomes).insert(id, Outcome { error: None, stage: trace.stage, kind, related: id, hit });
                return Ok(data);
            }
            Err(error) => error,
        };
        let error = match (error, trace.stage) {
            (EXPIRED | DENIED, "permission") => match self.reverify() {
                // Being unable to ask is not proof that the session is gone.
                Err(lost) if reason(lost).is_none() => lost,
                _ => error,
            },
            _ => error,
        };
        if reason(error).is_none() {
            held(&self.fatal).get_or_insert(error);
            return Err(error);
        }
        let outcome = Outcome { error: Some(error), stage: trace.stage, kind: trace.kind, related: trace.source, hit: false };
        held(&self.outcomes).insert(id, outcome);
        Err(error)
    }

    /// Every asset of the scope, a few at a time. The deadline and the byte limit leave the rest
    /// reported as failures, never as a success.
    fn batch(&self) -> Checked<Access> {
        let ids: Vec<u64> = self.scope.assets.keys().copied().collect();
        let next = AtomicUsize::new(0);
        let work = || {
            while self.fatal().is_none() {
                let Some(&id) = ids.get(next.fetch_add(1, Ordering::Relaxed)) else { break };
                let _ = self.deliver(id);
            }
        };
        std::thread::scope(|threads| {
            for _ in 1..WORKERS.min(ids.len()) {
                let _ = std::thread::Builder::new().spawn_scoped(threads, &work);
            }
            work();
        });
        self.finish(false)
    }

    /// The final account check, then what was asked and how it went.
    fn finish(&self, on_demand: bool) -> Checked<Access> {
        if let Some(error) = self.fatal() {
            return Err(error);
        }
        // The deadline bounds the assets, not this last question.
        self.retry(Instant::now() + WINDOW, || self.source.check(true))?;
        let mut access = Access {
            bytes: held(&self.bytes).spent,
            statics: self.scope.assets.len(),
            outside: held(&self.outside).len(),
            on_demand,
            ..Default::default()
        };
        for (&id, outcome) in held(&self.outcomes).iter() {
            access.count(id, outcome);
        }
        Ok(access)
    }
}

// The engine side of a Play: ids in, bytes out. No address, signature or session crosses it.
trait Deliver: Send + Sync {
    fn names(&self, id: u64) -> bool;
    fn refuse(&self, id: u64);
    fn deliver(&self, id: u64) -> Checked<Vec<u8>>;
}

impl<S: Source> Deliver for Broker<S> {
    fn names(&self, id: u64) -> bool {
        self.scope.assets.contains_key(&id)
    }

    fn refuse(&self, id: u64) {
        Broker::refuse(self, id);
    }

    fn deliver(&self, id: u64) -> Checked<Vec<u8>> {
        Broker::deliver(self, id)
    }
}

// The engine downloads from an address. This one is a loopback listener of this process, with a
// path only this process knows, that answers with content the broker authorized and checked.
struct Channel {
    assets: Arc<dyn Deliver>,
    base: String,
    token: blake3::Hash,
    turns: Gate,
    open: AtomicUsize,
}

static LIVE: OnceLock<Channel> = OnceLock::new();

fn token() -> String {
    use std::hash::{BuildHasher, RandomState};
    // Each state is keyed by the system's randomness.
    (0..4u32).map(|part| format!("{:016x}", RandomState::new().hash_one((std::process::id(), part)))).collect()
}

fn resolve(id: u64) -> Result<String, kiu_mesh::fetch::FetchError> {
    let refused = || kiu_mesh::fetch::FetchError::Account(OUTSIDE.into());
    let channel = LIVE.get().ok_or_else(refused)?;
    if !channel.assets.names(id) {
        channel.assets.refuse(id);
        return Err(refused());
    }
    Ok(format!("{}{id}", channel.base))
}

// What the engine's downloader does with each: it asks again after 401, 429 (once the pause it
// is told has passed) and 5xx, and keeps any other refusal for the run.
fn http_code(error: &'static str) -> u16 {
    match error {
        EXPIRED => 401,
        UNAVAILABLE => 404,
        TIMEOUT => 408,
        BYTE_LIMIT | SPENT => 413,
        EMPTY | INVALID | REDIRECT => 422,
        LIMITED => 429,
        NETWORK | cache::BUSY => 503,
        _ => 403,
    }
}

// The request line of the engine's client: "GET /<token>/<id> HTTP/1.1".
fn asked(head: &[u8], channel: &Channel) -> Option<u64> {
    let line = std::str::from_utf8(head.split(|&b| b == b'\r').next()?).ok()?;
    let (token, id) = line.strip_prefix("GET /")?.strip_suffix(" HTTP/1.1")?.split_once('/')?;
    // Hashes compare in constant time.
    if blake3::hash(token.as_bytes()) != channel.token || id.is_empty() || id.len() > 19
        || !id.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    id.parse().ok()
}

fn answer(mut stream: TcpStream, channel: &Channel) {
    let _ = stream.set_read_timeout(Some(REQUEST));
    let _ = stream.set_write_timeout(Some(TRANSFER));
    let mut head = Vec::new();
    let mut chunk = [0u8; 1024];
    while !head.windows(4).any(|end| end == b"\r\n\r\n") {
        match stream.read(&mut chunk) {
            Ok(count) if count > 0 && head.len() + count <= 8192 => head.extend_from_slice(&chunk[..count]),
            _ => return,
        }
    }
    let outcome = match asked(&head, channel) {
        Some(id) => {
            let _turn = channel.turns.enter();
            channel.assets.deliver(id)
        }
        None => Err(OUTSIDE),
    };
    let (code, body) = match outcome {
        Ok(body) => (200, body),
        Err(error) => (http_code(error), Vec::new()),
    };
    let head = format!(
        "HTTP/1.1 {code} Asset\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\n{}Connection: close\r\n\r\n",
        body.len(), if code == 429 { "Retry-After: 2\r\n" } else { "" });
    let _ = stream.write_all(head.as_bytes()).and_then(|_| stream.write_all(&body)).and_then(|_| stream.flush());
    let _ = stream.shutdown(Shutdown::Write);
}

fn serve(listener: TcpListener) {
    for stream in listener.incoming() {
        let Ok(stream) = stream else {
            std::thread::sleep(Duration::from_millis(50));
            continue;
        };
        let Some(channel) = LIVE.get() else { continue };
        // The engine's stores open a few dozen connections at most. More are not the engine's.
        if channel.open.fetch_add(1, Ordering::AcqRel) >= 64 {
            channel.open.fetch_sub(1, Ordering::AcqRel);
            continue;
        }
        let started = std::thread::Builder::new().name("asset-auth".into()).spawn(move || {
            answer(stream, channel);
            channel.open.fetch_sub(1, Ordering::AcqRel);
        });
        if started.is_err() {
            channel.open.fetch_sub(1, Ordering::AcqRel);
        }
    }
}

/// A Play's access to the saved place's assets, granted as the engine asks for them.
pub struct Live {
    broker: Arc<Broker<Studio>>,
    limit: usize,
}

impl Live {
    pub fn check_scope(&self, doc: &Doc) -> Result<(), String> {
        if self.broker.scope != scope(doc, self.limit)? {
            return Err("asset_auth: saved asset list changed between devices".into());
        }
        Ok(())
    }

    /// Whether an asset of the saved place could not be delivered so far.
    pub fn failed(&self) -> bool {
        self.broker.fatal().is_some() || held(&self.broker.outcomes).values().any(|outcome| outcome.error.is_some())
    }

    /// Call when the Play is over: the account is checked once more before anything is reported.
    pub fn finish(&self) -> Result<Access, String> {
        Ok(self.broker.finish(true)?)
    }
}

pub fn prepare(doc: &Doc, file: &Path, request: &Value) -> Result<Live, String> {
    let options = options(request)?;
    let scope = scope(doc, options.limit)?;
    let studio = connect()?;
    let store = cache::Cache::new(file, studio.principal, options.place)?;
    let broker = Arc::new(Broker::new(studio, store, scope, None));
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).map_err(|_| CHANNEL)?;
    let port = listener.local_addr().map_err(|_| CHANNEL)?.port();
    let token = token();
    let channel = Channel {
        assets: broker.clone(),
        base: format!("http://127.0.0.1:{port}/{token}/"),
        token: blake3::hash(token.as_bytes()),
        turns: Gate::new(WORKERS),
        open: AtomicUsize::new(0),
    };
    if LIVE.set(channel).is_err() {
        return Err(CHANNEL.into());
    }
    std::thread::Builder::new().name("asset-auth".into()).spawn(move || serve(listener)).map_err(|_| CHANNEL)?;
    // Ids outside the saved place are refused, and the engine never holds a signed address.
    kiu_mesh::fetch::set_cloud_asset_resolver(resolve);
    Ok(Live { broker, limit: options.limit })
}

fn selection(request: &Value) -> Result<Option<BTreeSet<u64>>, String> {
    let Some(ids) = request.get("ids") else { return Ok(None) };
    let invalid = "ids must list 1 to 16384 positive asset ids";
    let list = ids.as_array().filter(|list| (1..=MAX_ASSETS).contains(&list.len())).ok_or(invalid)?;
    let mut wanted = BTreeSet::new();
    for id in list {
        wanted.insert(id.as_u64().filter(|id| (1..=i64::MAX as u64).contains(id)).ok_or(invalid)?);
    }
    Ok(Some(wanted))
}

pub fn seed(request: &Value) -> Result<Value, String> {
    let fields = ["asset_auth", "file", "asset_limit", "asset_place_id", "ids", "reset_failed_assets"];
    if request.as_object().is_none_or(|m| m.keys().any(|k| !fields.contains(&k.as_str()))) || !checked(request, true)? {
        return Err("seed_assets requires only file and asset_auth studio".into());
    }
    let options = options(request)?;
    let wanted = selection(request)?;
    let reset = reset_requested(request)?;
    let file = Path::new(request["file"].as_str().ok_or("file is required")?);
    local_file(file)?;
    let doc = kiu_core::io::load_place(file).map(Doc::new).map_err(|_| "seed_assets: cannot read saved place")?;
    cache::require_workspace(file)?;
    let mut scope = scope(&doc, options.limit)?;
    drop(doc);
    let statics = scope.assets.len();
    let mut outside = 0;
    if let Some(wanted) = &wanted {
        // The ids only choose among the place's own assets: they never add one.
        outside = wanted.iter().filter(|id| !scope.assets.contains_key(id)).count();
        scope.assets.retain(|id, _| wanted.contains(id));
        if scope.assets.is_empty() {
            return Err("seed_assets: none of the ids is a static asset of the saved place".into());
        }
    }
    let studio = connect()?;
    let mut store = cache::Cache::new(file, studio.principal, options.place)?;
    store.require_disk()?;
    let mut access = Broker::new(studio, store, scope, Some(Instant::now() + DEADLINE)).batch()?;
    access.statics = statics;
    access.outside = outside;
    let mut result = json!({"seed_assets":true,"ok":access.complete()});
    access.report(&mut result);
    if reset {
        // The Studio account keeps no refusals: each grant is asked again on every request.
        result["asset_failures_reset"] = json!(0);
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::{InstanceBuilder, WeakDom};
    use std::fs;
    use std::path::PathBuf;
    use std::sync::atomic::AtomicBool;

    const HASH: &str = "0123456789abcdef0123456789abcdef";
    const SOUND: &[u8] = b"OggS synthetic sound fixture";

    struct Fake<C, G, D> {
        check: C,
        grant: G,
        content: D,
    }

    impl<C, G, D> Source for Fake<C, G, D>
    where
        C: Fn(bool) -> Checked<()> + Send + Sync,
        G: Fn(u64) -> Checked<String> + Send + Sync,
        D: Fn(&Location, usize) -> Checked<Vec<u8>> + Send + Sync,
    {
        fn check(&self, verify: bool) -> Checked<()> {
            (self.check)(verify)
        }

        fn grant(&self, id: u64, _: Duration) -> Checked<String> {
            (self.grant)(id)
        }

        fn content(&self, location: &Location, limit: usize, _: Instant) -> Checked<Vec<u8>> {
            (self.content)(location, limit)
        }
    }

    fn signed_in(_: bool) -> Checked<()> {
        Ok(())
    }

    fn granted(_: u64) -> Checked<String> {
        Ok(reply())
    }

    fn sound(_: &Location, _: usize) -> Checked<Vec<u8>> {
        Ok(SOUND.to_vec())
    }

    fn offline(_: &Location, _: usize) -> Checked<Vec<u8>> {
        unreachable!()
    }

    fn reply() -> String {
        json!({"locations":[{"location":format!("https://fts.rbxcdn.com/ab/cde/{HASH}?discard=test")}],"assetTypeId":3}).to_string()
    }

    fn workspace() -> PathBuf {
        let root = crate::scratch().unwrap();
        #[cfg(unix)]
        let root = root.canonicalize().unwrap();
        fs::create_dir(root.join(".studio-workflow")).unwrap();
        root
    }

    fn assets() -> Assets {
        BTreeMap::from([(12, Kind::Sound)])
    }

    fn sounds(ids: std::ops::RangeInclusive<u64>) -> Assets {
        ids.map(|id| (id, Kind::Sound)).collect()
    }

    fn open<S: Source>(source: S, file: &Path, principal: u64, assets: Assets, seed: bool, deadline: Instant) -> Broker<S> {
        let mut store = cache::Cache::new(file, principal, None).unwrap();
        if seed {
            store.require_disk().unwrap();
        }
        let mut broker = Broker::new(source, store, Scope { assets, conflicts: BTreeSet::new() }, Some(deadline));
        broker.pace = Duration::from_millis(1);
        broker
    }

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(60)
    }

    fn reported(access: &Access) -> Value {
        let mut report = json!({});
        access.report(&mut report);
        report
    }

    fn slots(root: &Path) -> usize {
        fs::read_dir(root.join(".studio-workflow/private-play-assets-v2")).unwrap()
            .filter(|entry| entry.as_ref().unwrap().path().extension().is_some_and(|kind| kind == "bin")).count()
    }

    #[test]
    fn authorization_is_explicit_and_cannot_enable_http_or_seeds() {
        assert!(!requested(&json!({})).unwrap());
        assert!(requested(&json!({"asset_auth":"studio","user":-3})).unwrap());
        assert!(requested(&json!({"asset_auth":"studio","asset_ids":[42]})).is_err());
        assert!(requested(&json!({"asset_auth":"studio","ids":[42]})).is_err());
        for bad in [json!(null), json!(true), json!(1), json!("Studio"), json!({"studio":true})] {
            assert_eq!(requested(&json!({"asset_auth":bad})).unwrap_err(), "asset_auth must be studio or omitted");
        }
        for (key, setting) in [("seed", json!([{}])), ("allow_http", json!(true)), ("seed_from_real", json!(true)), ("allow_http", json!("false"))] {
            let mut request = json!({"asset_auth":"studio"});
            request[key] = setting;
            assert!(requested(&request).is_err());
        }
    }

    #[test]
    fn limits_places_and_resets_are_exact_and_need_the_studio_account() {
        let with = |key: &str, value: Value| -> Value {
            let mut request = json!({"asset_auth":"studio"});
            request[key] = value;
            request
        };
        for limit in [json!(1), json!(2048), json!(16384)] {
            assert!(requested(&with("asset_limit", limit)).unwrap());
        }
        for limit in [json!(0), json!(16385), json!(-1), json!(1.5), json!("8"), json!(true), json!(null)] {
            assert_eq!(requested(&with("asset_limit", limit)).unwrap_err(), "asset_limit must be an integer from 1 to 16384");
        }
        assert_eq!(options(&json!({})).unwrap().limit, MAX_ASSETS);
        assert_eq!(options(&with("asset_place_id", json!(77))).unwrap().place, Some(77));
        for place in [json!(0), json!(-5), json!("77"), json!(1.5), json!(null), json!(u64::MAX)] {
            assert!(requested(&with("asset_place_id", place)).is_err());
        }
        for field in ["asset_limit", "asset_place_id"] {
            let mut request = json!({});
            request[field] = json!(5);
            assert!(requested(&request).unwrap_err().contains("requires asset_auth"));
        }
        assert!(!reset_requested(&json!({})).unwrap());
        assert!(reset_requested(&json!({"reset_failed_assets":true})).unwrap());
        assert!(!reset_requested(&json!({"reset_failed_assets":false})).unwrap());
        for reset in [json!(1), json!("true"), json!(null), json!([true])] {
            assert!(reset_requested(&json!({"reset_failed_assets":reset.clone()})).is_err());
            assert!(requested(&with("reset_failed_assets", reset)).is_err());
        }
    }

    #[test]
    fn a_seed_only_chooses_among_listed_positive_ids() {
        assert_eq!(selection(&json!({})).unwrap(), None);
        assert_eq!(selection(&json!({"ids":[3, 1, 3]})).unwrap(), Some(BTreeSet::from([1, 3])));
        assert!(selection(&json!({"ids":[i64::MAX]})).is_ok());
        assert!(selection(&json!({"ids":[i64::MAX as u64 + 1]})).is_err());
        let many: Vec<u64> = (1..=MAX_ASSETS as u64 + 1).collect();
        for bad in [json!([]), json!([0]), json!([-1]), json!(["1"]), json!([1.5]), json!(7), json!(null), json!([[1]]), json!(many)] {
            assert!(selection(&json!({"ids":bad})).is_err());
        }
        let probe = seed(&json!({"steps":[],"asset_auth":"studio"})).unwrap_err();
        assert_eq!(probe, "seed_assets requires only file and asset_auth studio");
        for extra in ["user", "capture_dir", "place_id", "from_run", "seed_assets"] {
            let mut request = json!({"asset_auth":"studio","file":"missing.rbxl"});
            request[extra] = json!(1);
            assert_eq!(seed(&request).unwrap_err(), probe);
        }
        assert_eq!(seed(&json!({"file":"missing.rbxl"})).unwrap_err(), probe);
        assert!(seed(&json!({"asset_auth":"studio","ids":[0]})).unwrap_err().contains("ids"));
        assert!(seed(&json!({"asset_auth":"studio","ids":[1]})).unwrap_err().contains("file"));
    }

    #[test]
    fn static_properties_only_and_overlapping_ids_are_deduplicated() {
        let mut doc = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        let top = doc.root();
        for (class, name, url) in [
            ("Script", "Source", "rbxassetid://9"),
            ("StringValue", "Value", "rbxassetid://10"),
            ("ImageLabel", "Image", "https://www.roblox.com.invalid/asset/?id=11"),
            ("Sound", "SoundId", "rbxassetid://12"),
            ("Sound", "SoundId", "https://www.roblox.com/asset/?id=12"),
            ("Sound", "SoundId", "rbxassetid://13?extra=1"),
        ] {
            doc.insert_builder(InstanceBuilder::new(class).with_property(name, Variant::String(url.into())), top);
        }
        assert_eq!(scope(&doc, MAX_ASSETS).unwrap(), Scope { assets: assets(), conflicts: BTreeSet::new() });
        // One id named as two kinds stays in the list, and is refused without a request.
        doc.insert_builder(InstanceBuilder::new("Animation").with_property("AnimationId", Variant::String("rbxassetid://12".into())), top);
        let found = scope(&doc, MAX_ASSETS).unwrap();
        assert_eq!(found, Scope { assets: assets(), conflicts: BTreeSet::from([12]) });
        let root = workspace();
        let requests = AtomicUsize::new(0);
        let source = Fake {
            check: signed_in,
            grant: |_: u64| -> Checked<String> {
                requests.fetch_add(1, Ordering::SeqCst);
                Ok(reply())
            },
            content: sound,
        };
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        let access = Broker::new(source, store, found, Some(soon())).batch().unwrap();
        assert_eq!(requests.load(Ordering::SeqCst), 0);
        assert_eq!(reported(&access)["asset_access"]["reasons"]["invalid"]["samples"][0], json!({"id":12,"stage":"permission","kind":"sound"}));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn scope_is_bounded_before_asking_for_access() {
        let mut doc = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        for i in 1..=2049 {
            let url = rbx_types::Content::from_uri(format!("rbxassetid://{i}"));
            doc.insert_builder(InstanceBuilder::new("ImageLabel").with_property("ImageContent", Variant::Content(url)), doc.root());
        }
        // A place of this size was refused before asset_limit existed.
        assert_eq!(scope(&doc, MAX_ASSETS).unwrap().assets.len(), 2049);
        assert_eq!(scope(&doc, 2049).unwrap().assets.len(), 2049);
        assert_eq!(scope(&doc, 2048).unwrap_err(), "asset_auth: saved place exceeds asset_limit of 2048 distinct static assets");
        assert!(scope(&doc, 1).is_err());
    }

    #[test]
    fn delivery_accepts_both_cdn_layouts_and_keeps_the_signature_out_of_the_cache_name() {
        let signed = |address: &str| -> String { json!({"locations":[{"location":address}]}).to_string() };
        let plain = format!("https://c0.rbxcdn.com/{HASH}");
        for (address, sent) in [
            (format!("https://fts.rbxcdn.com/ab/cde/{HASH}?verify=1&sig=A-b_c.d~e%2F%3D"), None),
            (format!("https://fts.rbxcdn.com/abc/{HASH}?Expires=1&Signature=x+y/z=&Key-Pair-Id=K"), None),
            (format!("{plain}?"), Some(plain.clone())),
            (plain.clone(), None),
            (format!("https://t7.rbxcdn.com/a/b/c/{HASH}{HASH}"), None),
        ] {
            let (found, kind) = location(&signed(&address), Kind::Mesh).unwrap();
            assert_eq!(kind, Kind::Mesh);
            assert_eq!(found.url, sent.unwrap_or(address));
            assert!(found.content.starts_with(HASH) && !found.content.contains(['?', '/', '.']));
            assert!(!format!("{found:?}").contains(['?', '=']));
        }
        let upper = location(&signed(&format!("https://fts.rbxcdn.com/AB/{}?s=1", HASH.to_uppercase())), Kind::Mesh).unwrap().0;
        assert_eq!(upper.content, HASH);
        assert_eq!(location(&reply(), Kind::Sound).unwrap().0.content, HASH);
        assert!(location(&reply(), Kind::Mesh).is_err());
    }

    #[test]
    fn delivery_cannot_supply_a_redirect_credentials_or_an_arbitrary_destination() {
        for prefix in ["http://c0.rbxcdn.com", "https://a@c0.rbxcdn.com", "https://c0.rbxcdn.com.evil",
                       "https://c0.rbxcdn.com:44", "https://evil.example", "https://127.0.0.1", "https://evil%2frbxcdn.com",
                       "https://a.b.rbxcdn.com", "https://rbxcdn.com", "https://.rbxcdn.com", "https://C0.rbxcdn.com",
                       "https://c0.rbxcdn.com/..", "https://c0.rbxcdn.com/.", "https://c0.rbxcdn.com/a/b/c/d",
                       "https://c0.rbxcdn.com/toolongfolder", "https://c0.rbxcdn.com/a%2fb", "https://c0.rbxcdn.com/",
                       "https://c0.rbxcdn.com/a b", "https://c0.rbxcdn.com/a\\b", "https://c0.rbxcdn.com/@evil.example",
                       "https://c0.rbxcdn.com/a?b"] {
            let metadata = json!({"locations":[{"location":format!("{prefix}/{HASH}")}]}).to_string();
            assert_eq!(location(&metadata, Kind::Mesh), Err(INVALID), "{prefix}");
        }
        for suffix in ["?a b", "?a\r\nHost: evil.example", "?a#b", "?a\"b", "?a<b>", "?\u{e9}", "/", "0", "?a\\b"] {
            let metadata = json!({"location":format!("https://c0.rbxcdn.com/{HASH}{suffix}")}).to_string();
            assert_eq!(location(&metadata, Kind::Mesh), Err(INVALID), "{suffix}");
        }
        let long = json!({"location":format!("https://c0.rbxcdn.com/{HASH}?{}", "a".repeat(2049))}).to_string();
        assert_eq!(location(&long, Kind::Mesh), Err(INVALID));
        let two = json!({"locations":[{"location":format!("https://c0.rbxcdn.com/{HASH}")},{"location":format!("https://c1.rbxcdn.com/{HASH}")}]}).to_string();
        assert_eq!(location(&two, Kind::Mesh), Err(INVALID));
        assert_eq!(location(" \n", Kind::Sound), Err(EMPTY));
        for (code, message) in [(401, EXPIRED), (403, DENIED), (404, UNAVAILABLE), (204, EMPTY), (429, LIMITED)] {
            assert_eq!(status(code), Err(message));
            let metadata = json!({"errors":[{"code":code,"message":"discard"}]}).to_string();
            assert_eq!(location(&metadata, Kind::Sound), Err(message));
        }
        for code in [204, 301, 302, 307, 308, 404, 500] {
            assert!(status(code).is_err());
        }
    }

    #[test]
    fn reauthorize_every_hit_and_separate_projects_principals_and_runs() {
        let root = workspace();
        let requests = AtomicUsize::new(0);
        let grants = AtomicUsize::new(0);
        let run = |name: &str, principal: u64, denied: bool| -> (Checked<Vec<u8>>, Access) {
            let source = Fake {
                check: signed_in,
                grant: |id: u64| -> Checked<String> {
                    assert_eq!(id, 12);
                    grants.fetch_add(1, Ordering::SeqCst);
                    if denied { Err(DENIED) } else { Ok(reply()) }
                },
                content: |location: &Location, limit: usize| -> Checked<Vec<u8>> {
                    assert!(location.url.ends_with("?discard=test") && !location.content.contains('?'));
                    assert_eq!(limit, MAX_BYTES);
                    requests.fetch_add(1, Ordering::SeqCst);
                    Ok(SOUND.to_vec())
                },
            };
            let broker = open(source, &root.join(name), principal, assets(), false, soon());
            let bytes = broker.deliver(12);
            (bytes, broker.finish(true).unwrap())
        };
        let (bytes, access) = run("one.rbxl", 7, false);
        assert_eq!(bytes.unwrap(), SOUND);
        let report = reported(&access);
        assert_eq!(report["asset_auth"], "studio");
        assert_eq!(report["asset_access"], json!({
            "scope":"saved_static","authorized":1,"cache_hits":0,"downloaded":1,"bytes":SOUND.len(),
            "total":1,"failed":0,"complete":true,"truncated":false,"reasons":{}
        }));
        assert_eq!(report["asset_failures"], json!([]));
        assert_eq!(report["asset_failures_truncated"], false);
        assert_eq!(report["asset_scope"], json!({"static":1,"asked":1,"outside":0,"time_limit":0,"byte_limit":0,"mode":"on_demand"}));
        assert!(report.get("asset_note").is_none());
        let (bytes, access) = run("one.rbxl", 7, true);
        assert_eq!((bytes, access.failed), (Err(DENIED), 1));
        let (bytes, access) = run("one.rbxl", 7, false);
        assert_eq!((bytes.unwrap(), access.hits, access.bytes), (SOUND.to_vec(), 1, SOUND.len()));
        assert_eq!(run("one.rbxl", 8, false).1.hits, 0);
        assert_eq!(run("two.rbxl", 7, false).1.hits, 0);
        assert_eq!(requests.load(Ordering::SeqCst), 3);
        // A hit never skips the grant.
        assert_eq!(grants.load(Ordering::SeqCst), 5);
        let stored = fs::read_dir(root.join(".studio-workflow/private-play-assets-v2")).unwrap()
            .map(|entry| fs::read(entry.unwrap().path()).unwrap()).collect::<Vec<_>>().concat();
        assert!(stored.windows(SOUND.len()).any(|part| part == SOUND));
        assert!(!stored.windows(7).any(|part| part == b"discard"));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn partial_preparation_retains_the_next_asset_and_rechecks_denials() {
        let root = workspace();
        let verifications = AtomicUsize::new(0);
        let source = Fake {
            check: |verify: bool| -> Checked<()> {
                if verify {
                    verifications.fetch_add(1, Ordering::SeqCst);
                }
                Ok(())
            },
            grant: |id: u64| -> Checked<String> {
                match id {
                    1 => Err(EXPIRED),
                    2 => Ok(json!({"errors":[{"code":403,"message":"discard-me"}]}).to_string()),
                    _ => Ok(json!({"location":format!("https://c{id}.rbxcdn.com/{HASH}?discard-me=1"),"assetTypeId":3}).to_string()),
                }
            },
            content: |location: &Location, _: usize| -> Checked<Vec<u8>> {
                match &location.url[9..10] {
                    "3" => Ok(Vec::new()),
                    "4" => Ok(b"invalid data".to_vec()),
                    "5" => Err(DENIED),
                    "6" => Err(REDIRECT),
                    "7" => Ok(SOUND.to_vec()),
                    _ => unreachable!(),
                }
            },
        };
        let result = open(source, &root.join("place.rbxl"), 2, sounds(1..=7), true, soon()).batch().unwrap();
        let mut report = json!({"ok":true});
        result.report(&mut report);
        // The first denial asks who is signed in and the next one relies on that answer. Then the end.
        assert_eq!(verifications.load(Ordering::SeqCst), 2);
        assert_eq!(report["ok"], true);
        assert!(!report.to_string().contains("discard-me"));
        assert!(report["asset_note"].is_string());
        let access = &report["asset_access"];
        assert_eq!(access["authorized"], 1);
        assert_eq!(access["failed"], 6);
        assert_eq!(access["complete"], false);
        let reasons = &access["reasons"];
        assert_eq!(reasons["http_401"]["samples"][0], json!({"id":1,"stage":"permission","kind":"sound"}));
        assert_eq!(reasons["http_403"]["count"], 2);
        assert_eq!(reasons["http_403"]["samples"][1]["stage"], "cdn");
        for key in ["empty", "invalid", "redirect"] {
            assert_eq!(reasons[key]["count"], 1);
        }
        assert_eq!(report["asset_failures"], json!([
            {"id":1,"reason":"http_401"}, {"id":2,"reason":"http_403"}, {"id":3,"reason":"empty"},
            {"id":4,"reason":"invalid"}, {"id":5,"reason":"http_403"}, {"id":6,"reason":"redirect"},
        ]));
        assert_eq!(report["asset_scope"]["mode"], "batch");
        assert_eq!(slots(&root), 1);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn large_partial_report_limits_samples_without_losing_counts() {
        let mut access = Access { statics: 1373, ..Default::default() };
        for id in 1..=1373u64 {
            let (error, stage) = match id {
                1..=40 => (Some(DENIED), "permission"),
                41..=51 => (Some(EMPTY), "content"),
                _ => (None, "cdn"),
            };
            access.count(id, &Outcome { error, stage, kind: Kind::Texture, related: id, hit: id > 1000 });
        }
        let mut report = json!({"seed_assets":true, "ok":access.complete()});
        access.report(&mut report);
        assert_eq!(report["ok"], false);
        assert!(report.get("player").is_none());
        let info = &report["asset_access"];
        assert_eq!(info["total"], 1373);
        assert_eq!(info["authorized"], 1322);
        assert_eq!(info["cache_hits"], 373);
        assert_eq!(info["downloaded"], 949);
        assert_eq!(info["failed"], 51);
        assert_eq!(info["truncated"], true);
        for (key, count) in [("http_403", 40), ("empty", 11)] {
            let reason = &info["reasons"][key];
            assert_eq!(reason["count"], count);
            assert_eq!(reason["samples"].as_array().unwrap().len(), SAMPLES);
            assert_eq!(reason["truncated"], true);
        }
        // The samples are cut. The list a later seed reads is not.
        assert_eq!(report["asset_failures"].as_array().unwrap().len(), 51);
        assert_eq!(report["asset_failures"][50], json!({"id":51,"reason":"empty"}));
    }

    #[test]
    fn a_place_of_9469_assets_is_asked_by_a_few_workers_at_once() {
        let (active, peak, grants) = (AtomicUsize::new(0), AtomicUsize::new(0), AtomicUsize::new(0));
        let source = Fake {
            check: signed_in,
            grant: |id: u64| -> Checked<String> {
                let now = active.fetch_add(1, Ordering::SeqCst) + 1;
                peak.fetch_max(now, Ordering::SeqCst);
                grants.fetch_add(1, Ordering::SeqCst);
                if id % 97 == 0 {
                    std::thread::sleep(Duration::from_millis(1));
                }
                active.fetch_sub(1, Ordering::SeqCst);
                if id % 1000 == 0 { Err(DENIED) } else { Ok(reply()) }
            },
            content: sound,
        };
        // No workspace here: each asset is downloaded and none is written.
        let folder = crate::scratch().unwrap();
        let store = cache::Cache::new(&folder.join("loose.rbxl"), 7, None).unwrap();
        let mut broker = Broker::new(source, store, Scope { assets: sounds(1..=9469), conflicts: BTreeSet::new() }, Some(soon()));
        broker.pace = Duration::from_millis(1);
        let report = reported(&broker.batch().unwrap());
        assert_eq!(grants.load(Ordering::SeqCst), 9469);
        assert!((1..=WORKERS).contains(&peak.load(Ordering::SeqCst)));
        let access = &report["asset_access"];
        assert_eq!((access["total"].as_u64(), access["authorized"].as_u64(), access["failed"].as_u64()), (Some(9469), Some(9460), Some(9)));
        assert_eq!(access["bytes"], 9460 * SOUND.len());
        assert_eq!(report["asset_failures"].as_array().unwrap().len(), 9);
        assert_eq!(report["asset_scope"], json!({"static":9469,"asked":9469,"outside":0,"time_limit":0,"byte_limit":0,"mode":"batch"}));
        drop(broker);
        fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn rate_limits_pause_and_ask_again_before_an_asset_is_given_up() {
        let root = workspace();
        let sent = Mutex::new(BTreeMap::<u64, u32>::new());
        let source = Fake {
            check: signed_in,
            grant: |id: u64| -> Checked<String> {
                let mut sent = held(&sent);
                let count = sent.entry(id).or_default();
                *count += 1;
                // 1 passes on its third request, 2 never does.
                if id == 2 || *count < 3 { Err(LIMITED) } else { Ok(reply()) }
            },
            content: sound,
        };
        let access = open(source, &root.join("one.rbxl"), 7, sounds(1..=2), true, soon()).batch().unwrap();
        assert_eq!(*held(&sent), BTreeMap::from([(1, 3), (2, ATTEMPTS)]));
        let report = reported(&access);
        assert_eq!(report["asset_access"]["authorized"], 1);
        assert_eq!(report["asset_access"]["reasons"]["http_429"]["count"], 1);
        assert_eq!(report["asset_failures"], json!([{"id":2,"reason":"http_429"}]));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn the_deadline_and_the_byte_limit_leave_an_explicit_partial_result() {
        let root = workspace();
        let file = root.join("one.rbxl");
        let source = || Fake { check: signed_in, grant: granted, content: sound };
        let late = open(source(), &file, 7, sounds(1..=20), true, Instant::now()).batch().unwrap();
        let report = reported(&late);
        assert_eq!(report["asset_access"]["reasons"]["network"]["count"], 20);
        assert_eq!((late.complete(), late.total, late.failed, late.bytes), (false, 20, 20, 0));
        assert_eq!(report["asset_failures"][19], json!({"id":20,"reason":"timeout"}));
        assert_eq!((&report["asset_scope"]["time_limit"], &report["asset_scope"]["byte_limit"]), (&json!(20), &json!(0)));
        assert_eq!(slots(&root), 0);

        let limited = open(source(), &file, 7, sounds(1..=3), true, soon());
        *held(&limited.bytes) = Bytes { left: SOUND.len() * 2, spent: 0 };
        for id in 1..=3 {
            let _ = limited.deliver(id);
        }
        let short = limited.finish(false).unwrap();
        drop(limited);
        assert_eq!((short.total, short.failed, short.bytes), (3, 1, SOUND.len() * 2));
        let report = reported(&short);
        assert_eq!(report["asset_failures"], json!([{"id":3,"reason":"other"}]));
        assert_eq!((&report["asset_access"]["reasons"]["network"]["count"], &report["asset_scope"]["byte_limit"]), (&json!(1), &json!(1)));
        // Two concurrent cache hits compete for the last item of the allowance.
        let again = open(Fake { check: signed_in, grant: granted, content: offline }, &file, 7, sounds(1..=2), true, soon());
        *held(&again.bytes) = Bytes { left: SOUND.len(), spent: 0 };
        let hits = again.batch().unwrap();
        drop(again);
        assert_eq!((hits.hits, hits.failed, hits.bytes), (1, 1, SOUND.len()));
        assert_eq!(reported(&hits)["asset_scope"]["byte_limit"], 1);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_download_and_a_hit_charge_one_shared_allowance_once_each() {
        let root = workspace();
        let file = root.join("one.rbxl");
        let broker = open(Fake { check: signed_in, grant: granted, content: sound }, &file, 7, sounds(1..=2), true, soon());
        *held(&broker.bytes) = Bytes { left: 2 * SOUND.len(), spent: 0 };
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        assert_eq!(broker.deliver(1), Err(SPENT));
        assert_eq!(broker.deliver(2), Err(SPENT));
        let info = broker.finish(true).unwrap();
        assert_eq!((info.bytes, info.spent), (2 * SOUND.len(), 2));
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn revocation_and_account_changes_are_global_failures() {
        assert_eq!(verify_principal(200, r#"{"id":7}"#, 7), Ok(()));
        assert_eq!(verify_principal(200, r#"{"id":8}"#, 7), Err(CHANGED));
        assert_eq!(verify_principal(200, "{}", 7), Err(CHANGED));
        assert_eq!(verify_principal(401, "", 7), Err(REVOKED));
        assert_eq!(verify_principal(429, "", 7), Err(LIMITED));
        let root = workspace();
        let file = root.join("one.rbxl");
        {
            let revoked = Fake {
                check: |verify: bool| -> Checked<()> { if verify { Err(REVOKED) } else { Ok(()) } },
                grant: |_: u64| -> Checked<String> { Err(EXPIRED) },
                content: offline,
            };
            let broker = open(revoked, &file, 7, sounds(1..=40), true, soon());
            assert_eq!(broker.batch().err(), Some(REVOKED));
            // Nothing is delivered or reported once the session is known to be gone.
            assert_eq!(broker.deliver(1), Err(REVOKED));
            assert_eq!(broker.finish(true).err(), Some(REVOKED));
        }
        for error in [CHANGED, "asset_auth: private asset cache unavailable"] {
            let source = Fake { check: signed_in, grant: granted, content: move |_: &Location, _: usize| -> Checked<Vec<u8>> { Err(error) } };
            assert_eq!(open(source, &file, 7, assets(), true, soon()).batch().err(), Some(error));
        }
        for (error, name) in [(BYTE_LIMIT, "invalid"), (LIMITED, "http_429"), (TIMEOUT, "timeout"), (NETWORK, "network")] {
            let source = Fake { check: signed_in, grant: granted, content: move |_: &Location, _: usize| -> Checked<Vec<u8>> { Err(error) } };
            let access = open(source, &file, 7, assets(), true, soon()).batch().unwrap();
            assert_eq!(reported(&access)["asset_failures"], json!([{"id":12,"reason":name}]));
        }
        {
            // A rate limit on the verification itself is not proof of a lost session.
            let unsure = Fake {
                check: |verify: bool| -> Checked<()> { if verify { Err(LIMITED) } else { Ok(()) } },
                grant: |_: u64| -> Checked<String> { Err(DENIED) },
                content: offline,
            };
            let broker = open(unsure, &file, 7, assets(), true, soon());
            assert_eq!(broker.deliver(12), Err(DENIED));
            assert_eq!(broker.fatal(), None);
            assert_eq!(broker.finish(true).err(), Some(LIMITED));
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn seed_reuses_granted_content_without_importing_or_removing_anonymous_entries() {
        let root = workspace();
        let file = root.join("one.rbxl");
        let anonymous = root.join(".studio-workflow/captures/assets/audio");
        fs::create_dir_all(&anonymous).unwrap();
        fs::write(anonymous.join("12.fail"), b"HTTP 403").unwrap();
        fs::write(anonymous.join("12.audio"), b"OggS other cached data").unwrap();
        let run = |denied: bool, seed: bool, online: bool| -> Access {
            let source = Fake {
                check: signed_in,
                grant: move |_: u64| -> Checked<String> { if denied { Err(DENIED) } else { Ok(reply()) } },
                content: move |_: &Location, _: usize| -> Checked<Vec<u8>> { if online { Ok(SOUND.to_vec()) } else { unreachable!() } },
            };
            open(source, &file, 7, assets(), seed, soon()).batch().unwrap()
        };
        assert_eq!(run(false, true, true).hits, 0);
        assert_eq!(run(true, true, true).failed, 1);
        assert_eq!(run(false, true, true).hits, 1);
        // A Play of the same file and account reads what the seed stored.
        assert_eq!(run(false, false, false).hits, 1);
        assert_eq!(fs::read(anonymous.join("12.fail")).unwrap(), b"HTTP 403");
        assert_eq!(fs::read(anonymous.join("12.audio")).unwrap(), b"OggS other cached data");
        assert_eq!(fs::read_dir(root.join(".studio-workflow/captures/assets")).unwrap().count(), 1);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn decal_texture_requires_a_separate_grant_even_after_seed() {
        let root = workspace();
        let xml: &[u8] = br#"<roblox><Item class="Decal"><Properties><Content name="Texture"><url>rbxassetid://42</url></Content></Properties></Item></roblox>"#;
        assert_eq!(decal_id(xml), Some(42));
        let mut png = std::io::Cursor::new(Vec::new());
        image::RgbaImage::new(1, 1).write_to(&mut png, image::ImageFormat::Png).unwrap();
        let png: Vec<u8> = png.into_inner();
        assert!(!Kind::Texture.valid_download(&png[..33]));
        let run = |denied: bool| -> (Checked<Vec<u8>>, Access) {
            let source = Fake {
                check: signed_in,
                grant: move |id: u64| -> Checked<String> {
                    if id == 42 && denied {
                        return Err(DENIED);
                    }
                    let kind = match id { 11 => 13, 42 => 1, _ => unreachable!() };
                    Ok(json!({"location":format!("https://c{id}.rbxcdn.com/{HASH}?discard=test"), "assetTypeId":kind}).to_string())
                },
                content: |location: &Location, _: usize| -> Checked<Vec<u8>> {
                    Ok(if location.url.contains("c11.") { xml.to_vec() } else { png.clone() })
                },
            };
            let broker = open(source, &root.join("one.rbxl"), 7, BTreeMap::from([(11, Kind::Texture)]), false, soon());
            let bytes = broker.deliver(11);
            (bytes, broker.finish(true).unwrap())
        };
        let (bytes, access) = run(false);
        assert!(access.complete());
        // The engine receives the image, never the decal that names it.
        assert_eq!(bytes.as_ref(), Ok(&png));
        let (bytes, blocked) = run(true);
        assert_eq!(bytes, Err(DENIED));
        assert_eq!(blocked.reasons["http_403"].samples[0]["related_id"], 42);
        assert_eq!(run(false).1.hits, 1);
        let text = std::str::from_utf8(xml).unwrap();
        for bad in [text.replace("Decal", "Model"), text.replace("42", "42?extra"),
            text.replace("</Properties>", "<Item class=\"Script\"/></Properties>"), format!("<!DOCTYPE roblox>{text}")] {
            assert!(decal_id(bad.as_bytes()).is_none());
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn account_change_during_download_never_publishes_content() {
        let root = workspace();
        let file = root.join("one.rbxl");
        let valid = AtomicBool::new(true);
        {
            let source = Fake {
                check: |_: bool| -> Checked<()> { valid.load(Ordering::SeqCst).then_some(()).ok_or(CHANGED) },
                grant: granted,
                content: |_: &Location, _: usize| -> Checked<Vec<u8>> {
                    valid.store(false, Ordering::SeqCst);
                    Ok(SOUND.to_vec())
                },
            };
            let changed = open(source, &file, 1, assets(), true, soon());
            assert_eq!(changed.deliver(12), Err(CHANGED));
            assert_eq!(changed.finish(false).err(), Some(CHANGED));
        }
        assert_eq!(slots(&root), 0);
        let stored = Fake { check: signed_in, grant: granted, content: sound };
        assert!(open(stored, &file, 1, assets(), true, soon()).batch().unwrap().complete());
        assert_eq!(slots(&root), 1);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn the_local_channel_answers_only_its_own_path_with_ids_of_the_scope() {
        let root = workspace();
        let sent = Arc::new(AtomicUsize::new(0));
        let grants = sent.clone();
        let source = Fake {
            check: signed_in,
            grant: move |id: u64| -> Checked<String> {
                grants.fetch_add(1, Ordering::SeqCst);
                match id {
                    1 => Ok(reply()),
                    2 => Err(UNAVAILABLE),
                    _ => Err(LIMITED),
                }
            },
            content: sound,
        };
        let broker = Arc::new(open(source, &root.join("one.rbxl"), 7, sounds(1..=3), false, soon()));
        let secret = token();
        assert!(secret.len() == 64 && secret != token() && secret.bytes().all(|b| b.is_ascii_hexdigit()));
        let channel = Channel {
            assets: broker.clone(), base: String::new(), token: blake3::hash(secret.as_bytes()),
            turns: Gate::new(2), open: AtomicUsize::new(0),
        };
        assert_eq!(asked(format!("GET /{secret}/12 HTTP/1.1\r\nHost: x\r\n\r\n").as_bytes(), &channel), Some(12));
        for line in [format!("GET /{secret}x/12 HTTP/1.1"), "GET /12 HTTP/1.1".to_string(), format!("POST /{secret}/12 HTTP/1.1"),
            format!("GET /{secret}/12 HTTP/1.0"), format!("GET /{secret}/ HTTP/1.1"), format!("GET /{secret}/1a HTTP/1.1"),
            format!("GET /{secret}/12/3 HTTP/1.1"), format!("GET /{secret}/{} HTTP/1.1", "9".repeat(20)), "GET //12 HTTP/1.1".to_string()] {
            assert_eq!(asked(format!("{line}\r\n\r\n").as_bytes(), &channel), None, "{line}");
        }
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
        let address = listener.local_addr().unwrap();
        let get = |path: &str| -> (String, Vec<u8>) {
            let mut client = TcpStream::connect(address).unwrap();
            client.write_all(format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept-Encoding: gzip\r\n\r\n").as_bytes()).unwrap();
            answer(listener.accept().unwrap().0, &channel);
            let mut reply = Vec::new();
            client.read_to_end(&mut reply).unwrap();
            let end = reply.windows(4).position(|part| part == b"\r\n\r\n").unwrap();
            (String::from_utf8(reply[..end].to_vec()).unwrap(), reply[end + 4..].to_vec())
        };
        let (head, body) = get(&format!("/{secret}/1"));
        assert!(head.starts_with("HTTP/1.1 200 ") && head.contains(&format!("Content-Length: {}", SOUND.len())));
        assert_eq!(body, SOUND);
        assert!(get(&format!("/{secret}/2")).0.starts_with("HTTP/1.1 404 "));
        let (head, body) = get(&format!("/{secret}/3"));
        assert!(head.starts_with("HTTP/1.1 429 ") && head.contains("Retry-After: 2") && body.is_empty());
        let before = sent.load(Ordering::SeqCst);
        // Out of the scope, or without the path: refused with no request to Roblox.
        for path in [format!("/{secret}/4"), "/wrong/1".to_string(), format!("/{}/1", "0".repeat(64))] {
            let (head, body) = get(&path);
            assert!(head.starts_with("HTTP/1.1 403 ") && body.is_empty());
        }
        assert_eq!(sent.load(Ordering::SeqCst), before);
        assert!(channel.assets.names(3) && !channel.assets.names(4));
        let access = broker.finish(true).unwrap();
        assert_eq!((access.total, access.failed, access.outside, access.on_demand), (3, 2, 1, true));
        for (error, code) in [(EXPIRED, 401), (DENIED, 403), (UNAVAILABLE, 404), (TIMEOUT, 408), (BYTE_LIMIT, 413), (SPENT, 413), (INVALID, 422),
            (EMPTY, 422), (REDIRECT, 422), (LIMITED, 429), (NETWORK, 503), (cache::BUSY, 503), (OUTSIDE, 403), (REVOKED, 403), (CHANGED, 403)] {
            assert_eq!(http_code(error), code);
        }
        drop(channel);
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }
}
