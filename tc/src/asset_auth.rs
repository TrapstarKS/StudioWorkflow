//! Studio grants are checked before startup, while only the saved DOM can name assets.
#[path = "asset_cache.rs"]
mod cache;

use kiu_core::{Doc, Variant};
use kiu_net::account::Session;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const MAX_ASSETS: usize = 2048;
const MAX_BYTES: usize = 4 * 1024 * 1024;
const TOTAL_BYTES: usize = 256 * 1024 * 1024;
const DEADLINE: Duration = Duration::from_secs(300);
const SAMPLES: usize = 8;
const BYTE_LIMIT: &str = "asset_auth: authorized content exceeds the byte limit";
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
type Checked<T> = Result<T, &'static str>;

pub fn requested(request: &Value) -> Result<bool, String> {
    let Some(mode) = request.get("asset_auth") else { return Ok(false) };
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
        "user", "on", "asset_auth", "profile_dir", "reset_profile", "seed", "perf", "local_scripts", "capture_dir"];
    if request.as_object().is_none_or(|fields| fields.keys().any(|k| {
        !known.contains(&k.as_str()) && !crate::play::FIELDS.contains(&k.as_str())
    })) {
        return Err("asset_auth accepts only native Play options".into());
    }
    Ok(true)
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

fn scope(doc: &Doc) -> Checked<Assets> {
    let mut assets = Assets::new();
    for instance in doc.dom.descendants() {
        for (name, value) in instance.properties.iter() {
            let Some(kind) = Kind::property(instance.class.as_str(), name.as_str()) else { continue };
            let text = match value {
                Variant::ContentId(id) => id.as_str(),
                Variant::Content(content) => content.as_uri().unwrap_or_default(),
                Variant::String(text) => text,
                _ => continue,
            };
            if let Some(id) = numeric_id(text) {
                if assets.insert(id, kind).is_some_and(|old| old != kind) {
                    return Err("asset_auth: conflicting types for one asset in the saved place");
                }
                if assets.len() > MAX_ASSETS {
                    return Err("asset_auth: saved place exceeds the limit of 2048 distinct static assets");
                }
            }
        }
    }
    Ok(assets)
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

// Rebuild an unsigned CDN URL. Never forward a query, userinfo or a signed path.
fn location(text: &str, kind: Kind) -> Checked<(String, Kind)> {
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
    let url = match (body.get("location"), body.get("locations")) {
        (Some(one), None) => one.as_str(),
        (None, Some(many)) if many.as_array().is_some_and(|a| a.len() == 1) => many[0]["location"].as_str(),
        _ => None,
    }.ok_or(INVALID)?;
    let (host, path) = url.strip_prefix("https://").and_then(|s| s.split_once('/')).ok_or(INVALID)?;
    let label = host.strip_suffix(".rbxcdn.com").ok_or(INVALID)?;
    let hash = path.split_once('?').map_or(path, |(path, _)| path);
    if !(1..=63).contains(&label.len()) || !label.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        || !matches!(hash.len(), 32 | 64) || !hash.bytes().all(|b| b.is_ascii_hexdigit())
    {
        return Err(INVALID);
    }
    Ok((format!("https://{host}/{hash}"), actual))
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

fn download(agent: &ureq::Agent, url: &str, remaining: usize, deadline: Instant, transferred: &std::cell::Cell<usize>) -> Checked<Vec<u8>> {
    if Instant::now() >= deadline {
        return Err(TIMEOUT);
    }
    let mut response = agent.get(url).header("Accept-Encoding", "identity").call().map_err(|_| NETWORK)?;
    status(response.status().as_u16())?;
    if response.headers().contains_key("Content-Encoding") {
        return Err(INVALID);
    }
    use std::io::Read;
    let limit = remaining.min(MAX_BYTES).min(TOTAL_BYTES - transferred.get());
    if limit == 0 {
        return Err(BYTE_LIMIT);
    }
    let mut bytes = Vec::new();
    let read = response.body_mut().as_reader().take(limit as u64 + 1).read_to_end(&mut bytes);
    if bytes.len() > limit {
        return Err(BYTE_LIMIT);
    }
    transferred.set(transferred.get() + bytes.len());
    read.map_err(|_| NETWORK)?;
    Ok(bytes)
}

#[derive(Default)]
struct Failure {
    count: usize,
    samples: Vec<Value>,
}

#[derive(Default)]
pub struct Access {
    assets: Assets,
    hits: usize,
    bytes: usize,
    failed: usize,
    reasons: BTreeMap<&'static str, Failure>,
}

impl Access {
    pub fn check_scope(&self, doc: &Doc) -> Result<(), String> {
        if self.assets != scope(doc)? {
            return Err("asset_auth: saved asset list changed between devices".into());
        }
        Ok(())
    }

    pub fn complete(&self) -> bool {
        self.failed == 0
    }

    fn failure(&mut self, error: &'static str, id: u64, source: u64, kind: Kind, stage: &str) -> Checked<()> {
        let reason = match error {
            EXPIRED => "http_401",
            DENIED => "http_403",
            UNAVAILABLE => "http_404",
            EMPTY => "empty",
            INVALID => "invalid",
            REDIRECT => "redirect",
            NETWORK => "network",
            cache::BUSY => "cache_busy",
            _ => return Err(error),
        };
        self.failed += 1;
        let entries = self.reasons.entry(reason).or_default();
        entries.count += 1;
        if entries.samples.len() < SAMPLES {
            let mut sample = json!({"id":id, "stage":stage, "kind":kind.label()});
            if source != id {
                sample["related_id"] = json!(source);
            }
            entries.samples.push(sample);
        }
        Ok(())
    }

    pub fn report(&self, result: &mut Value) {
        let mut reasons = json!({});
        let mut truncated = false;
        for (&reason, failure) in &self.reasons {
            let more = failure.count > failure.samples.len();
            reasons[reason] = json!({"count":failure.count, "samples":failure.samples, "truncated":more});
            truncated |= more;
        }
        let total = self.assets.len();
        let authorized = total - self.failed;
        result["asset_auth"] = json!("studio");
        result["asset_access"] = json!({
            "scope":"saved_static", "authorized":authorized, "cache_hits":self.hits,
            "downloaded":authorized-self.hits, "bytes":self.bytes, "total":total,
            "complete":self.complete(), "failed":self.failed, "truncated":truncated, "reasons":reasons,
        });
        if !self.complete() {
            result["asset_note"] = json!(format!(
                "{} of {total} saved assets unavailable. Check asset_access.reasons and Studio permissions. Rendering may be incomplete.",
                self.failed));
        }
    }
}

fn budget(deadline: Instant) -> Checked<Duration> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(TIMEOUT);
    }
    Ok(remaining.min(Duration::from_secs(4)))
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

fn fetch(assets: Assets, file: PathBuf, deadline: Instant, seed: bool) -> Checked<Access> {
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
        .http_status_as_error(false).timeout_global(Some(Duration::from_secs(4))).build().into();
    let root = (!seed).then(|| kiu_mesh::fetch::cache_root().to_path_buf());
    let transferred = std::cell::Cell::new(0);
    stage(
        assets, &file, principal, root.as_deref(), deadline,
        |verify| {
            if kiu_mesh::studio_user_id() != Some(principal) {
                return Err(CHANGED);
            }
            if verify {
                let (code, text) = session.get_with_timeout("https://users.roblox.com/v1/users/authenticated", budget(deadline)?)
                    .map_err(|_| "asset_auth: Studio account could not be verified")?;
                verify_principal(code, &text, principal)?;
            }
            Ok(())
        },
        |id, budget| {
            let endpoint = format!("https://assetdelivery.roblox.com/v2/assetId/{id}");
            let (code, text) = session.get_with_timeout(&endpoint, budget).map_err(|_| NETWORK)?;
            status(code)?;
            Ok(text)
        },
        |url, remaining, deadline| download(&cdn, url, remaining, deadline, &transferred),
    )
}

fn stage(
    assets: Assets, file: &Path, principal: u64, root: Option<&Path>, deadline: Instant,
    check: impl Fn(bool) -> Checked<()>,
    grant: impl Fn(u64, Duration) -> Checked<String>,
    content: impl Fn(&str, usize, Instant) -> Checked<Vec<u8>>,
) -> Checked<Access> {
    let mut store = cache::Cache::new(file, principal)?;
    if root.is_none() {
        store.require_disk()?;
    }
    let mut access = Access::default();
    let mut remaining = TOTAL_BYTES;
    for (&id, &kind) in &assets {
        let mut source = id;
        let mut actual = kind;
        let mut phase = "permission";
        let result = (|| {
            let mut all_hits = true;
            loop {
                check(false)?;
                phase = "permission";
                actual = kind;
                let text = grant(source, budget(deadline)?)?;
                let (url, delivered) = location(&text, kind)?;
                actual = delivered;
                if delivered == Kind::Decal && source != id {
                    return Err(INVALID);
                }
                check(false)?;
                if remaining == 0 {
                    return Err(BYTE_LIMIT);
                }
                phase = "cdn";
                let (data, hit) = store.content(source, delivered, &url, deadline, || {
                    let data = content(&url, remaining, deadline)?;
                    check(false)?;
                    phase = "content";
                    remaining = remaining.checked_sub(data.len()).ok_or(BYTE_LIMIT)?;
                    if data.len() > MAX_BYTES {
                        return Err(BYTE_LIMIT);
                    }
                    if data.is_empty() {
                        return Err(EMPTY);
                    }
                    Ok(data)
                })?;
                if hit {
                    remaining = remaining.checked_sub(data.len()).ok_or(BYTE_LIMIT)?;
                }
                all_hits &= hit;
                check(false)?;
                budget(deadline)?;
                if delivered == Kind::Decal {
                    source = decal_id(&data).filter(|&child| child != id).ok_or(INVALID)?;
                    continue;
                }
                if let Some(root) = root {
                    let (dir, ext, _) = kind.target();
                    let folder = root.join(dir);
                    std::fs::create_dir_all(&folder)
                        .and_then(|_| std::fs::write(folder.join(format!("{id}.{ext}")), &data))
                        .map_err(|_| "asset_auth: cannot stage content in the private Play folder")?;
                }
                access.bytes += data.len();
                access.hits += usize::from(all_hits);
                return Ok(());
            }
        })();
        if let Err(error) = result {
            // A single 401 cannot distinguish a denied asset from a revoked session.
            if phase == "permission" && matches!(error, EXPIRED | DENIED) {
                check(true)?;
            }
            access.failure(error, id, source, actual, phase)?;
        }
    }
    check(true)?;
    budget(deadline)?;
    access.assets = assets;
    Ok(access)
}

pub fn prepare(doc: &Doc, file: &Path, seed: bool) -> Result<Access, String> {
    let deadline = Instant::now() + DEADLINE;
    let assets = scope(doc)?;
    budget(deadline)?;
    let file = file.to_path_buf();
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    std::thread::Builder::new().spawn(move || {
        let outcome = fetch(assets, file, deadline, seed);
        let _ = tx.send(outcome);
    }).map_err(|_| "asset_auth: cannot start asset preparation")?;
    let access = rx.recv_timeout(deadline.saturating_duration_since(Instant::now())).map_err(|_| TIMEOUT)??;
    if !seed {
        // No signed locations or dynamic asset lookups enter the engine.
        kiu_mesh::fetch::set_cloud_asset_resolver(|_| Err(kiu_mesh::fetch::FetchError::Account(
            "asset outside the saved Play scope".into()
        )));
    }
    Ok(access)
}

pub fn seed(request: &Value) -> Result<Value, String> {
    if request.as_object().is_none_or(|m| m.keys().any(|k| k != "asset_auth" && k != "file")) || !requested(request)? {
        return Err("seed_assets requires only file and asset_auth studio".into());
    }
    let file = Path::new(request["file"].as_str().ok_or("file is required")?);
    local_file(file)?;
    let doc = kiu_core::io::load_place(file).map(Doc::new).map_err(|_| "seed_assets: cannot read saved place")?;
    cache::require_workspace(file)?;
    let access = prepare(&doc, file, true)?;
    let mut result = json!({"seed_assets":true,"ok":access.complete()});
    access.report(&mut result);
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::{InstanceBuilder, WeakDom};
    use std::{cell::Cell, fs};

    const HASH: &str = "0123456789abcdef0123456789abcdef";
    const SOUND: &[u8] = b"OggS synthetic sound fixture";

    fn reply() -> String {
        json!({"locations":[{"location":format!("https://c0.rbxcdn.com/{HASH}?discard=test")}],"assetTypeId":3}).to_string()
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

    #[test]
    fn authorization_is_explicit_and_cannot_enable_http_or_seeds() {
        assert!(!requested(&json!({})).unwrap());
        assert!(requested(&json!({"asset_auth":"studio","user":-3})).unwrap());
        assert!(requested(&json!({"asset_auth":"studio","asset_ids":[42]})).is_err());
        for bad in [json!(null), json!(true), json!(1), json!("Studio"), json!({"studio":true})] {
            assert!(requested(&json!({"asset_auth":bad})).is_err());
        }
        for (key, setting) in [("seed", json!([{}])), ("allow_http", json!(true)), ("seed_from_real", json!(true)), ("allow_http", json!("false"))] {
            let mut request = json!({"asset_auth":"studio"});
            request[key] = setting;
            assert!(requested(&request).is_err());
        }
    }

    #[test]
    fn static_properties_only_and_overlapping_ids_are_deduplicated() {
        let mut doc = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        let root = doc.root();
        for (class, name, url) in [
            ("Script", "Source", "rbxassetid://9"),
            ("StringValue", "Value", "rbxassetid://10"),
            ("ImageLabel", "Image", "https://www.roblox.com.invalid/asset/?id=11"),
            ("Sound", "SoundId", "rbxassetid://12"),
            ("Sound", "SoundId", "https://www.roblox.com/asset/?id=12"),
            ("Sound", "SoundId", "rbxassetid://13?extra=1"),
        ] {
            doc.insert_builder(InstanceBuilder::new(class).with_property(name, Variant::String(url.into())), root);
        }
        assert_eq!(scope(&doc).unwrap(), assets());
        doc.insert_builder(InstanceBuilder::new("Animation").with_property("AnimationId", Variant::String("rbxassetid://12".into())), root);
        assert!(scope(&doc).is_err());
    }

    #[test]
    fn scope_is_bounded_before_asking_for_access() {
        let mut doc = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        for i in 1..=MAX_ASSETS + 1 {
            let url = rbx_types::Content::from_uri(format!("rbxassetid://{i}"));
            doc.insert_builder(InstanceBuilder::new("ImageLabel").with_property("ImageContent", Variant::Content(url)), doc.root());
        }
        assert!(scope(&doc).is_err());
    }

    #[test]
    fn delivery_cannot_supply_a_redirect_credentials_or_an_arbitrary_destination() {
        assert_eq!(location(&reply(), Kind::Sound).unwrap(), (format!("https://c0.rbxcdn.com/{HASH}"), Kind::Sound));
        assert!(location(&reply(), Kind::Mesh).is_err());
        for prefix in ["http://c0.rbxcdn.com", "https://a@c0.rbxcdn.com", "https://c0.rbxcdn.com.evil",
                       "https://c0.rbxcdn.com:44", "https://evil.example", "https://c0.rbxcdn.com/sub",
                       "https://127.0.0.1", "https://evil%2frbxcdn.com"] {
            let metadata = json!({"locations":[{"location":format!("{prefix}/{HASH}")}]}).to_string();
            assert_eq!(location(&metadata, Kind::Mesh), Err(INVALID));
        }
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
        let deadline = Instant::now() + DEADLINE;
        let requests = Cell::new(0);
        let run = |name: &str, principal, folder: &str, denied| {
            stage(assets(), &root.join(name), principal, Some(&root.join(folder)), deadline, |_| Ok(()),
                |id, _| {
                    assert_eq!(id, 12);
                    if denied { Err(DENIED) } else { Ok(reply()) }
                },
                |url, _, _| {
                    assert!(!url.contains('?'));
                    requests.set(requests.get() + 1);
                    Ok(SOUND.to_vec())
                })
        };
        let mut report = json!({});
        run("one.rbxl", 7, "a", false).unwrap().report(&mut report);
        assert_eq!(report["asset_auth"], "studio");
        assert_eq!(report["asset_access"], json!({
            "scope":"saved_static","authorized":1,"cache_hits":0,"downloaded":1,"bytes":SOUND.len(),
            "total":1,"failed":0,"complete":true,"truncated":false,"reasons":{}
        }));
        assert_eq!(run("one.rbxl", 7, "denied", true).unwrap().failed, 1);
        assert!(!root.join("denied").exists());
        assert_eq!(run("one.rbxl", 7, "b", false).unwrap().hits, 1);
        assert_eq!(run("one.rbxl", 8, "c", false).unwrap().hits, 0);
        assert_eq!(run("two.rbxl", 7, "d", false).unwrap().hits, 0);
        assert_eq!(requests.get(), 3);
        for dir in ["a","b","c","d"] {
            assert_eq!(fs::read(root.join(dir).join("audio/12.audio")).unwrap(), SOUND);
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn partial_preparation_retains_the_next_asset_and_rechecks_denials() {
        let root = workspace();
        let current = Cell::new(0);
        let verifications = Cell::new(0);
        let result = stage((1..=7).map(|id| (id, Kind::Sound)).collect(),
            &root.join("place.rbxl"), 2, Some(&root.join("run")), Instant::now() + DEADLINE,
            |verify| {
                if verify {
                    verifications.set(verifications.get() + 1);
                }
                Ok(())
            },
            |id, _| {
                current.set(id);
                match id {
                    1 => Err(EXPIRED),
                    2 => Ok(json!({"errors":[{"code":403,"message":"discard-me"}]}).to_string()),
                    _ => Ok(reply()),
                }
            },
            |_, _, _| match current.get() {
                3 => Ok(Vec::new()),
                4 => Ok(b"invalid data".to_vec()),
                5 => Err(DENIED),
                6 => Err(REDIRECT),
                7 => Ok(SOUND.to_vec()),
                _ => unreachable!(),
            }).unwrap();
        let mut report = json!({"ok":true});
        result.report(&mut report);
        assert_eq!(verifications.get(), 3);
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
        assert_eq!(fs::read_dir(root.join("run/audio")).unwrap().count(), 1);
        assert_eq!(fs::read(root.join("run/audio/7.audio")).unwrap(), SOUND);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn large_partial_report_limits_samples_without_losing_counts() {
        let mut access = Access {
            assets: (1..=1373).map(|id| (id, Kind::Texture)).collect(),
            ..Default::default()
        };
        for id in 1..=51 {
            let (error, stage) = if id <= 40 { (DENIED, "permission") } else { (EMPTY, "content") };
            access.failure(error, id, id, Kind::Texture, stage).unwrap();
        }
        let mut report = json!({"seed_assets":true, "ok":access.complete()});
        access.report(&mut report);
        assert_eq!(report["ok"], false);
        assert!(report.get("player").is_none());
        let info = &report["asset_access"];
        assert_eq!(info["total"], 1373);
        assert_eq!(info["authorized"], 1322);
        assert_eq!(info["failed"], 51);
        assert_eq!(info["truncated"], true);
        for (key, count) in [("http_403", 40), ("empty", 11)] {
            let reason = &info["reasons"][key];
            assert_eq!(reason["count"], count);
            assert_eq!(reason["samples"].as_array().unwrap().len(), SAMPLES);
            assert_eq!(reason["truncated"], true);
        }
    }

    #[test]
    fn revocation_limits_and_account_changes_are_global_failures() {
        assert_eq!(verify_principal(200, r#"{"id":7}"#, 7), Ok(()));
        assert_eq!(verify_principal(200, r#"{"id":8}"#, 7), Err(CHANGED));
        assert_eq!(verify_principal(200, "{}", 7), Err(CHANGED));
        assert_eq!(verify_principal(401, "", 7), Err(REVOKED));
        assert_eq!(verify_principal(429, "", 7), Err(LIMITED));
        let root = workspace();
        let result = stage(assets(), &root.join("one.rbxl"), 7, None, Instant::now() + DEADLINE,
            |verify| if verify { Err(REVOKED) } else { Ok(()) },
            |_, _| Err(EXPIRED), |_, _, _| unreachable!());
        assert_eq!(result.err(), Some(REVOKED));
        for error in [BYTE_LIMIT, LIMITED, TIMEOUT, CHANGED] {
            let result = stage(assets(), &root.join("one.rbxl"), 7, None, Instant::now() + DEADLINE,
                |_| Ok(()), |_, _| Ok(reply()), |_, _, _| Err(error));
            assert_eq!(result.err(), Some(error));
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
        let seed = |denied| stage(assets(), &file, 7, None, Instant::now() + DEADLINE,
            |_| Ok(()), |_, _| if denied { Err(DENIED) } else { Ok(reply()) }, |_, _, _| Ok(SOUND.to_vec())).unwrap();
        assert_eq!(seed(false).hits, 0);
        assert_eq!(seed(true).failed, 1);
        assert_eq!(seed(false).hits, 1);
        let run = root.join("run");
        assert!(!run.exists());
        let access = stage(assets(), &file, 7, Some(&run), Instant::now() + DEADLINE,
            |_| Ok(()), |_, _| Ok(reply()), |_, _, _| unreachable!()).unwrap();
        assert_eq!(access.hits, 1);
        assert_eq!(fs::read(run.join("audio/12.audio")).unwrap(), SOUND);
        assert_eq!(fs::read(anonymous.join("12.fail")).unwrap(), b"HTTP 403");
        assert_eq!(fs::read(anonymous.join("12.audio")).unwrap(), b"OggS other cached data");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn decal_texture_requires_a_separate_grant_even_after_seed() {
        let root = workspace();
        let xml = br#"<roblox><Item class="Decal"><Properties><Content name="Texture"><url>rbxassetid://42</url></Content></Properties></Item></roblox>"#;
        assert_eq!(decal_id(xml), Some(42));
        let mut png = std::io::Cursor::new(Vec::new());
        image::RgbaImage::new(1, 1).write_to(&mut png, image::ImageFormat::Png).unwrap();
        assert!(!Kind::Texture.valid_download(&png.get_ref()[..33]));
        let run = |denied, folder: &str| {
            stage(BTreeMap::from([(11, Kind::Texture)]), &root.join("one.rbxl"), 7,
                Some(&root.join(folder)), Instant::now() + DEADLINE, |_| Ok(()),
                |id, _| {
                    if id == 42 && denied {
                        return Err(DENIED);
                    }
                    let kind = match id { 11 => 13, 42 => 1, _ => unreachable!() };
                    Ok(json!({"location":format!("https://c{id}.rbxcdn.com/{HASH}?discard=test"),
                        "assetTypeId":kind}).to_string())
                },
                |url, _, _| {
                    assert!(!url.contains('?'));
                    Ok(if url.contains("c11.") { xml.to_vec() } else { png.get_ref().clone() })
                }).unwrap()
        };
        assert!(run(false, "a").complete());
        assert_eq!(fs::read(root.join("a/textures/11.img")).unwrap(), *png.get_ref());
        let blocked = run(true, "b");
        assert_eq!(blocked.reasons["http_403"].samples[0]["related_id"], 42);
        assert!(!root.join("b").exists());
        assert_eq!(run(false, "c").hits, 1);
        let xml = std::str::from_utf8(xml).unwrap();
        for bad in [xml.replace("Decal", "Model"), xml.replace("42", "42?extra"),
            xml.replace("</Properties>", "<Item class=\"Script\"/></Properties>"), format!("<!DOCTYPE roblox>{xml}")] {
            assert!(decal_id(bad.as_bytes()).is_none());
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn account_change_during_download_never_publishes_content() {
        let root = workspace();
        let now = Instant::now();
        let valid = Cell::new(true);
        let outcome = stage(assets(), &root.join("one.rbxl"), 1, Some(&root.join("run")), now + DEADLINE,
            |_| valid.get().then_some(()).ok_or(CHANGED),
            |_, _| Ok(reply()),
            |_, _, _| {
                valid.set(false);
                Ok(SOUND.to_vec())
            });
        assert_eq!(outcome.err(), Some(CHANGED));
        assert!(!root.join("run").exists());
        let outcome = stage(assets(), &root.join("one.rbxl"), 1, Some(&root.join("retry")), now + DEADLINE,
            |_| Ok(()), |_, _| Ok(reply()), |_, _, _| Err(LIMITED));
        assert_eq!(outcome.err(), Some(LIMITED));
        let outcome = stage(assets(), &root.join("one.rbxl"), 1, Some(&root.join("expired")), now,
            |_| Ok(()), |_, _| unreachable!(), |_, _, _| unreachable!());
        assert_eq!(outcome.err(), Some(TIMEOUT));
        fs::remove_dir_all(root).unwrap();
    }
}
