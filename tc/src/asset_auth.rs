//! A verified session can reuse a short-lived content name, never the signed URL.
#[path = "asset_cache.rs"]
mod cache;
#[path = "asset_select.rs"]
mod select;
#[path = "asset_kind.rs"]
mod kind;
#[path = "asset_batch.rs"]
mod batch;
#[path = "asset_permissions.rs"]
mod permissions;
#[path = "asset_direct.rs"]
mod direct;
#[cfg(test)]
#[path = "asset_batch_tests.rs"]
mod batch_tests;

use kind::{Kind, image_id};
use kiu_core::Doc;
use kiu_net::account::Session;
use select::{Scope, Tier};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::io::Read;
#[cfg(test)]
use std::io::Write;
#[cfg(test)]
use std::net::{Ipv4Addr, Shutdown, TcpListener, TcpStream};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, Weak};
use std::time::{Duration, Instant};

pub const MAX_ASSETS: usize = 16384;
const DELIVERY_BYTES: usize = 64 * 1024;
const MAX_BYTES: usize = 4 * 1024 * 1024;
const LARGE_BYTES: usize = 16 * 1024 * 1024;
// What a request may download without asset_bytes. A read of the private cache costs none of it.
const TOTAL_BYTES: usize = 256 * 1024 * 1024;
const MOST_BYTES: u64 = 2 * 1024 * 1024 * 1024;
// Without paths, what the lazy assets leave for the images of the interface.
const VISIBLE_BYTES: usize = 32 * 1024 * 1024;
// Reserved for a download until its size is known. Nearly every asset is smaller, and most of a
// download is the wait for that answer: reserving the most there can be would let few run at once.
const GUESS: usize = 1024 * 1024;
// Without asset_timeout, a seed stops asking here and lists the rest as time_limit, and a Play
// stops fetching ahead. Callers give the process 45 s more.
const DEADLINE: Duration = Duration::from_secs(270);
const MOST_SECONDS: u64 = 900;
// One delivery to a running Play, under the 60 s the engine waits for an asset.
const WINDOW: Duration = Duration::from_secs(45);
const REQUEST: Duration = Duration::from_secs(4);
const TRANSFER: Duration = Duration::from_secs(20);
const REVERIFY: Duration = Duration::from_secs(10);
const WORKERS: usize = 8;
// Sends of one request while Roblox answers HTTP 429: 1, 2, 4 and 8 s apart.
const ATTEMPTS: u32 = 5;
// Sends of one CDN transfer: 0.25, 0.5, 1, 2 and then 4 s apart, about 16 s in all.
const TRANSFER_TRIES: u32 = 8;
const SAMPLES: usize = 8;
// Rows of asset_report.failed. asset_failures lists every id.
const LISTED: usize = 20;
const BYTE_LIMIT: &str = "asset_auth: authorized content exceeds the byte limit";
// Definitive: every byte of the request is downloaded, and asking again cannot change it.
const SPENT: &str = "asset_auth: the byte budget of this request is spent, nothing more is downloaded";
// Not the end of the budget: what is left is kept for what the request chose and for the interface.
const KEPT: &str = "asset_auth: the bytes left are kept for the chosen and the visible assets";
// Never leaves the download: it starts over once there is room for its size.
const LARGER: &str = "asset_auth: the content is larger than what was reserved for it";
const EMPTY: &str = "asset_auth: empty asset";
const UNAVAILABLE: &str = "asset_auth: HTTP 404, asset unavailable";
const REDIRECT: &str = "asset_auth: redirect refused";
const NETWORK: &str = "asset_auth: asset request failed";
// One request that got no answer in time. TIMEOUT is the time limit of the whole request.
const SLOW: &str = "asset_auth: asset request timed out";
const REVOKED: &str = "asset_auth: HTTP 401, Studio session no longer verified";
const TIMEOUT: &str = "asset_auth: Studio asset time limit reached";
const CHANGED: &str = "asset_auth: Studio account changed or signed out";
const EXPIRED: &str = "asset_auth: HTTP 401, Studio authorization expired or unavailable";
const DENIED: &str = "asset_auth: HTTP 403, access denied for this account";
const LIMITED: &str = "asset_auth: HTTP 429, asset rate limit reached";
const INVALID: &str = "asset_auth: unsupported or invalid asset delivery response";
const UNVERIFIED: &str = "asset_auth: Studio account could not be verified";
// The verification got no answer, or a server error: it says nothing about the session yet.
const UNSURE: &str = "asset_auth: Studio account verification got no answer";
const OUTSIDE: &str = "asset outside the saved Play scope";
const NOT_SELECTED: &str = "asset not selected for this Play";
const CHANNEL: &str = "asset_auth: cannot open the local asset channel";
const OPTIONS: [&str; 8] = ["asset_paths", "asset_rest", "asset_bytes", "asset_timeout", "asset_cache", "asset_scope",
    "follow_requires", "preload_ui"];
type Checked<T> = Result<T, &'static str>;

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

struct Gate {
    // Free turns, and how many urgent callers wait for one.
    state: Mutex<(usize, usize)>,
    wake: Condvar,
}

struct Turn<'a>(&'a Gate);

impl Gate {
    const fn new(turns: usize) -> Self {
        Self { state: Mutex::new((turns, 0)), wake: Condvar::new() }
    }

    // An urgent caller takes the next free turn before any other that waits.
    #[cfg(test)]
    fn enter(&self, urgent: bool) -> Turn<'_> {
        self.acquire(urgent, None).expect("unbounded turn")
    }

    fn acquire(&self, urgent: bool, deadline: Option<Instant>) -> Option<Turn<'_>> {
        let mut state = held(&self.state);
        state.1 += usize::from(urgent);
        while state.0 == 0 || !urgent && state.1 > 0 {
            state = if let Some(deadline) = deadline {
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    state.1 -= usize::from(urgent);
                    self.wake.notify_all();
                    return None;
                }
                self.wake.wait_timeout(state, remaining).unwrap_or_else(|p| p.into_inner()).0
            } else {
                self.wake.wait(state).unwrap_or_else(|p| p.into_inner())
            };
        }
        state.0 -= 1;
        state.1 -= usize::from(urgent);
        if urgent && state.1 == 0 && state.0 > 0 {
            // The others went back to waiting when they saw an urgent caller.
            self.wake.notify_all();
        }
        Some(Turn(self))
    }
}

impl Drop for Turn<'_> {
    fn drop(&mut self) {
        held(&self.0.state).0 += 1;
        self.0.wake.notify_all();
    }
}

// A decoded 4096 x 4096 image takes 64 MiB: the parallel workers take turns.
static DECODES: Gate = Gate::new(2);

/// What happens to the assets the paths of a request do not reach.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Rest {
    /// Asked for when the engine needs them.
    Lazy,
    /// Never asked for.
    Skip,
    /// Fetched ahead too, after the chosen ones.
    All,
}

struct Options {
    limit: usize,
    place: Option<u64>,
    paths: Vec<Vec<String>>,
    rest: Rest,
    bytes: usize,
    timeout: Duration,
    cache: cache::Policy,
    // asset_scope place: the text of every script and attribute names assets, not only the paths'.
    whole: bool,
    follow: bool,
    // preload_ui: the images of the interface are fetched ahead with the paths.
    wide: bool,
}

fn number(request: &Value, field: &str, low: u64, high: u64) -> Result<Option<u64>, String> {
    match request.get(field) {
        None => Ok(None),
        Some(value) => value.as_u64().filter(|number| (low..=high).contains(number)).map(Some)
            .ok_or_else(|| format!("{field} must be an integer from {low} to {high}")),
    }
}

fn choice<T: Copy>(request: &Value, field: &str, choices: &[(&str, T)]) -> Result<Option<T>, String> {
    let Some(value) = request.get(field) else { return Ok(None) };
    choices.iter().find(|named| value.as_str() == Some(named.0)).map(|named| Some(named.1)).ok_or_else(|| {
        let names: Vec<&str> = choices.iter().map(|named| named.0).collect();
        format!("{field} must be one of {}", names.join(", "))
    })
}

fn options(request: &Value) -> Result<Options, String> {
    let limit = number(request, "asset_limit", 1, MAX_ASSETS as u64)?.map_or(MAX_ASSETS, |limit| limit as usize);
    // Only the host sets this, from the place it downloaded itself. A file name is never read.
    let place = match request.get("asset_place_id") {
        None => None,
        Some(value) => Some(value.as_u64().filter(|place| (1..=i64::MAX as u64).contains(place))
            .ok_or("asset_place_id must be a positive integer")?),
    };
    let paths = match request.get("asset_paths") {
        None => Vec::new(),
        Some(value) => select::paths(value)?,
    };
    let rest = choice(request, "asset_rest", &[("lazy", Rest::Lazy), ("skip", Rest::Skip), ("all", Rest::All)])?
        .unwrap_or(Rest::Lazy);
    if rest == Rest::Skip && paths.is_empty() {
        return Err("asset_rest=skip requires asset_paths".into());
    }
    let wide = match request.get("preload_ui") {
        None => false,
        Some(Value::Bool(wide)) => *wide,
        Some(_) => return Err("preload_ui must be true or false".into()),
    };
    let policies = [("use", cache::Policy::Use), ("refresh", cache::Policy::Refresh), ("off", cache::Policy::Off)];
    Ok(Options {
        limit, place, paths, rest, wide,
        bytes: number(request, "asset_bytes", 1, MOST_BYTES)?.map_or(TOTAL_BYTES, |bytes| bytes as usize),
        timeout: number(request, "asset_timeout", 1, MOST_SECONDS)?.map_or(DEADLINE, Duration::from_secs),
        cache: choice(request, "asset_cache", &policies)?.unwrap_or(cache::Policy::Use),
        whole: choice(request, "asset_scope", &[("saved_static", false), ("place", true)])?.unwrap_or(false),
        follow: number(request, "follow_requires", 0, 1)? == Some(1),
    })
}

fn checked(request: &Value, seed: bool) -> Result<bool, String> {
    let Some(mode) = request.get("asset_auth") else {
        for field in ["asset_limit", "asset_place_id"].into_iter().chain(OPTIONS) {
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
        !known.contains(&k.as_str()) && !OPTIONS.contains(&k.as_str()) && !crate::play::FIELDS.contains(&k.as_str())
            && !(seed && k == "ids")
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

fn numeric_id(value: &str) -> Option<u64> {
    let digits = ["rbxassetid://", "https://www.roblox.com/asset/?id=", "http://www.roblox.com/asset/?id=",
        "https://www.roblox.com/asset?id=", "http://www.roblox.com/asset?id="]
        .iter().find_map(|prefix| value.strip_prefix(*prefix))?;
    if digits.len() > 19 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    digits.parse().ok().filter(|&id| id > 0 && id <= i64::MAX as u64)
}

// The shared, immutable part of a Play's scope. Runtime requests are tracked separately.
fn scope(doc: &Doc, options: &Options) -> Result<Scope, String> {
    select::live(doc, &select::Wanted {
        paths: &options.paths, whole: options.whole, follow: options.follow, limit: options.limit,
    })
}

// What a request fetches before anything else: its paths, and the interface when it says so.
fn chosen(scope: &Scope, wide: bool, id: u64) -> bool {
    match scope.tier(id) {
        Tier::Paths => true,
        Tier::Visible => wide,
        Tier::Lazy => false,
    }
}

fn status(code: u16) -> Checked<()> {
    match code {
        200 => Ok(()),
        204 => Err(EMPTY),
        401 => Err(EXPIRED),
        403 => Err(DENIED),
        408 => Err(SLOW),
        500..=599 => Err(NETWORK),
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
    expires: Instant,
}

impl std::fmt::Debug for Location {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Location({})", self.content)
    }
}

fn location(text: &str, kind: impl Into<Option<Kind>>) -> Checked<(Location, Kind)> {
    if text.len() > DELIVERY_BYTES {
        return Err(INVALID);
    }
    if text.trim().is_empty() {
        return Err(EMPTY);
    }
    let body: Value = serde_json::from_str(text).map_err(|_| INVALID)?;
    delivery(&body, kind.into())
}

// The per-row limit applies to compact JSON, including escaped bytes and unknown fields.
fn location_row(row: &Value, kind: Option<Kind>) -> Checked<(Location, Kind)> {
    struct Remaining(usize);

    impl std::io::Write for Remaining {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0 = self.0.checked_sub(bytes.len()).ok_or(std::io::ErrorKind::InvalidData)?;
            Ok(bytes.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    serde_json::to_writer(Remaining(DELIVERY_BYTES), row).map_err(|_| INVALID)?;
    delivery(row, kind)
}

// https://<label>.rbxcdn.com/[up to 3 short folders/]<32 or 64 hex>[?signature]. No userinfo,
// port, other host, dot segment or escape can pass. `kind` is what a property of the place says
// the id is; without one the delivery must say it.
fn delivery(body: &Value, kind: Option<Kind>) -> Checked<(Location, Kind)> {
    if let Some(errors) = body.get("errors") {
        let errors = errors.as_array().ok_or(INVALID)?;
        if let Some(first) = errors.first() {
            status(first["code"].as_u64().and_then(|c| u16::try_from(c).ok()).unwrap_or(0))?;
            return Err(INVALID);
        }
    }
    let actual = match body.get("assetTypeId") {
        Some(value) => Kind::delivered(value.as_u64().ok_or(INVALID)?).ok_or(INVALID)?,
        None => kind.ok_or(INVALID)?,
    };
    if let Some(expected) = kind
        && actual != expected
        && !(expected == Kind::Texture && actual.wrapper().is_some())
        && !matches!((expected, actual), (Kind::FontFamily, Kind::FontFace))
    {
        return Err(INVALID);
    }
    let address = match (body.get("location"), body.get("locations")) {
        (Some(one), None) => one.as_str(),
        (None, Some(many)) if many.as_array().is_some_and(|a| a.len() == 1) => many[0]["location"].as_str(),
        _ => None,
    }.ok_or(INVALID)?;
    let (host, rest) = address.strip_prefix("https://").and_then(|s| s.split_once('/')).ok_or(INVALID)?;
    let label = host.strip_suffix(".rbxcdn.com").ok_or(INVALID)?;
    let (path, query) = rest.split_once('?').unwrap_or((rest, ""));
    let mut folders = path.rsplit('/');
    let content = folders.next().unwrap_or_default();
    if !(1..=63).contains(&label.len()) || !label.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        || !folders.enumerate().all(|(i, part)| i < 3 && (1..=8).contains(&part.len()) && part.bytes().all(|b| b.is_ascii_alphanumeric()))
        || !matches!(content.len(), 32 | 64) || !content.bytes().all(|b| b.is_ascii_hexdigit())
        || query.len() > 2048 || !query.bytes().all(|b| b.is_ascii_graphic() && !b"#\"<>\\^`{|}".contains(&b))
    {
        return Err(INVALID);
    }
    let address = if query.is_empty() { address.trim_end_matches('?') } else { address };
    Ok((Location {
        url: address.to_owned(), content: content.to_ascii_lowercase(), expires: Instant::now() + permissions::TTL,
    }, actual))
}

// Every asset comes from one host: a connection is kept for each transfer, or most would open their own.
fn cdn_agent() -> ureq::Agent {
    ureq::Agent::config_builder().proxy(None).max_redirects(0)
        .max_idle_connections(cache::TRANSFERS).max_idle_connections_per_host(cache::TRANSFERS)
        .http_status_as_error(false).timeout_global(Some(TRANSFER)).build().into()
}

// Tells who waits that a large file is still on its way.
struct Arriving<R>(R);

impl<R: Read> Read for Arriving<R> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let read = self.0.read(buf)?;
        crate::play::pace::arrived();
        Ok(read)
    }
}

// ureq hands its own time limit over as an error of kind Other.
fn ran_out(error: &std::io::Error) -> bool {
    error.kind() == std::io::ErrorKind::TimedOut
        || matches!(error.get_ref().and_then(|inner| inner.downcast_ref()), Some(ureq::Error::Timeout(_)))
}

// No cookie, proxy or redirect: the signature reaches the validated host and nothing else.
fn download(agent: &ureq::Agent, location: &Location, deadline: Instant, size: Size) -> Checked<Vec<u8>> {
    let left = deadline.saturating_duration_since(Instant::now()).min(TRANSFER);
    if left.is_zero() {
        return Err(TIMEOUT);
    }
    let mut response = agent.get(location.url.as_str()).header("Accept-Encoding", "identity")
        .config().timeout_global(Some(left)).build().call()
        .map_err(|error| if matches!(error, ureq::Error::Timeout(_)) { SLOW } else { NETWORK })?;
    status(response.status().as_u16())?;
    if response.headers().contains_key("Content-Encoding") {
        return Err(INVALID);
    }
    let coming = response.body().content_length().and_then(|length| usize::try_from(length).ok());
    let limit = size(coming.unwrap_or(usize::MAX))?;
    if limit == 0 {
        return Err(BYTE_LIMIT);
    }
    let mut bytes = Vec::with_capacity(coming.unwrap_or(0).min(limit));
    let read = Arriving(response.body_mut().as_reader()).take(limit as u64 + 1).read_to_end(&mut bytes);
    if bytes.len() > limit {
        return Err(BYTE_LIMIT);
    }
    read.map_err(|error| if ran_out(&error) { SLOW } else { NETWORK })?;
    Ok(bytes)
}

// The reason of an asset in asset_access and asset_failures. Any other error ends the whole
// request. A limit of the request is never named as a failure of the network.
fn reason(error: &'static str) -> Option<&'static str> {
    Some(match error {
        EXPIRED => "http_401",
        DENIED => "http_403",
        UNAVAILABLE => "http_404",
        LIMITED => "http_429",
        EMPTY => "empty",
        INVALID | BYTE_LIMIT => "invalid",
        REDIRECT => "redirect",
        NETWORK => "network",
        SLOW => "timeout",
        TIMEOUT => "time_limit",
        SPENT | KEPT => "byte_limit",
        cache::BUSY => "cache_busy",
        _ => return None,
    })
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
    // None while only text names the id and no delivery has told its kind.
    kind: Option<Kind>,
    // A wrapper's image, when that is what failed.
    related: u64,
    hit: bool,
    tier: Tier,
    // Downloaded for it by this request. A read of the private cache counts none.
    bytes: usize,
}

#[derive(Clone, Copy, Default)]
struct Share {
    asked: usize,
    loaded: usize,
    failed: usize,
    hits: usize,
    bytes: usize,
}

/// What one request asked of the Studio account, for the report.
#[derive(Default)]
pub struct Access {
    total: usize,
    pending: usize,
    hits: usize,
    bytes: usize,
    failed: usize,
    reasons: BTreeMap<&'static str, Failure>,
    failures: Vec<(u64, &'static str)>,
    // Assets the time and the byte budget of the request left without an answer.
    late: usize,
    spent: usize,
    statics: usize,
    limited: bool,
    runtime: usize,
    outside: usize,
    on_demand: bool,
    whole: bool,
    budget: usize,
    kept: usize,
    // Read from the private cache.
    read: usize,
    shares: [Share; 3],
    rows: Vec<Value>,
    more: Vec<Value>,
    // Ids the request left out or the place does not name: never asked for, listed with the failed.
    left: Vec<(u64, &'static str)>,
    skipped: usize,
    // Refusals asked again in the context of the place, and how many Roblox then granted.
    contexts: [usize; 2],
    cache: &'static str,
    evicted: usize,
    chosen: [usize; 3],
    grants: [usize; 3],
}

impl Access {
    pub fn complete(&self) -> bool {
        self.failed == 0
    }

    fn count(&mut self, id: u64, outcome: &Outcome) {
        self.total += 1;
        let share = &mut self.shares[outcome.tier as usize];
        share.asked += 1;
        share.bytes += outcome.bytes;
        let Some((error, reason)) = outcome.error.and_then(|error| Some((error, reason(error)?))) else {
            share.loaded += 1;
            share.hits += usize::from(outcome.hit);
            self.hits += usize::from(outcome.hit);
            return;
        };
        share.failed += 1;
        self.failed += 1;
        self.late += usize::from(error == TIMEOUT);
        self.spent += usize::from(matches!(error, SPENT | KEPT));
        self.failures.push((id, reason));
        let entries = self.reasons.entry(reason).or_default();
        entries.count += 1;
        if entries.samples.len() < SAMPLES {
            let mut sample = json!({"id":id, "stage":outcome.stage, "kind":outcome.kind.map_or("unknown", Kind::label)});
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
            "scope":if self.whole { "place" } else { "saved_static" }, "authorized":authorized, "cache_hits":self.hits,
            "downloaded":authorized-self.hits, "bytes":self.bytes, "total":total,
            "complete":self.complete(), "failed":self.failed, "truncated":truncated, "reasons":reasons,
        });
        // Every failed id, then the ids never asked for, for a later seed of only those.
        let failures: Vec<Value> = self.failures.iter().chain(&self.left).take(MAX_ASSETS)
            .map(|&(id, reason)| json!({"id":id, "reason":reason})).collect();
        result["asset_failures"] = json!(failures);
        result["asset_failures_truncated"] = json!(self.failures.len() + self.left.len() > MAX_ASSETS);
        result["asset_scope"] = json!({
            "static":self.statics, "asked":total, "outside":self.outside,
            "time_limit":self.late, "byte_limit":self.spent,
            "mode":if self.on_demand { "on_demand" } else { "batch" },
        });
        if self.runtime != 0 {
            result["asset_scope"]["runtime"] = json!(self.runtime);
        }
        if self.limited {
            result["asset_scope"]["limited"] = json!(true);
        }
        let mut tiers = json!({"skipped":self.skipped});
        for (tier, share) in Tier::ALL.into_iter().zip(&self.shares) {
            tiers[tier.label()] = json!({
                "asked":share.asked, "loaded":share.loaded, "failed":share.failed,
                "cache_hits":share.hits, "bytes":share.bytes,
            });
        }
        result["asset_report"] = json!({
            "budget_bytes":self.budget, "used_bytes":self.bytes, "reserve_bytes":self.kept,
            "cache_hits":self.hits, "cache_bytes":self.read, "cache":self.cache, "cache_evicted":self.evicted,
            "by_tier":tiers, "failed":self.rows, "failed_truncated":self.failed > self.rows.len(),
            "place_context":{"asked":self.contexts[0], "authorized":self.contexts[1]},
            "selection":{"instances":self.chosen[0], "scripts":self.chosen[1], "followed_modules":self.chosen[2]},
            "broker":{"grant_requests":self.grants[0], "grant_hits":self.grants[1], "http_429":self.grants[2]},
        });
        if self.on_demand {
            result["asset_report"]["pending"] = json!(self.pending);
        }
        if !self.more.is_empty() {
            result["asset_report"]["additional_failures"] = json!(self.more);
        }
        if !self.complete() {
            result["asset_note"] = json!(format!(
                "{} of {total} assets asked for are unavailable. Check asset_access.reasons and Studio permissions. Rendering may be incomplete.",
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
        408 | 500..=599 => return Err(UNSURE),
        200 if text.len() <= 64 * 1024 => {}
        _ => return Err(UNVERIFIED),
    }
    if principal == 0 || serde_json::from_str::<Value>(text).ok().and_then(|v| v["id"].as_u64()) != Some(principal) {
        return Err(CHANGED);
    }
    Ok(())
}

type Size<'a> = &'a mut dyn FnMut(usize) -> Checked<usize>;

trait Source: Send + Sync {
    const BATCH: bool = false;
    fn post(&self, _body: &[u8], _place: Option<u64>, _timeout: Duration) -> Checked<(u16, String)> {
        Err(INVALID)
    }

    /// Whether the Studio account is still the one that started. `verify` asks Roblox.
    fn check(&self, verify: bool) -> Checked<()>;
    fn verify(&self, _timeout: Duration) -> Checked<()> {
        self.check(true)
    }
    fn current(&self) -> Checked<()> {
        self.check(false)
    }
    /// The experience of `place`, when Roblox says this account edits it: only then does Studio
    /// ask for assets in the place's name. None is a refusal. An error got no answer.
    fn context(&self, _place: u64, _budget: Duration) -> Checked<Option<u64>> {
        Ok(None)
    }
    /// `place` puts the request in the context of a place `context` confirmed.
    fn grant(&self, id: u64, budget: Duration, place: Option<u64>, turn: &Arc<cache::Permit>) -> Checked<String>;
    fn content(&self, location: &Location, limit: usize, deadline: Instant) -> Checked<Vec<u8>>;
    /// `content`, asking `size` how much it may take once it is known how much is coming.
    fn sized_content(&self, location: &Location, deadline: Instant, size: Size) -> Checked<Vec<u8>> {
        self.content(location, size(usize::MAX)?, deadline)
    }
}

struct Studio {
    session: Arc<Session>,
    unindexed: bool,
    principal: u64,
    cdn: ureq::Agent,
    seen: Mutex<Option<Instant>>,
    // The place and the experience Roblox confirmed for this account.
    edits: Mutex<Option<(u64, u64)>>,
}

fn unanswered(error: impl std::fmt::Display) -> &'static str {
    if error.to_string().contains("timed out") { SLOW } else { NETWORK }
}

impl Studio {
    // The session sends headers without a time limit of its own, so the wait is bounded here.
    fn in_place(&self, endpoint: String, place: u64, universe: u64, budget: Duration,
                turn: Arc<cache::Permit>) -> Checked<(u16, String)> {
        let session = self.session.clone();
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        std::thread::Builder::new().name("asset-auth".into()).spawn(move || {
            let (place, universe) = (place.to_string(), universe.to_string());
            let headers = [("Roblox-Place-Id", place.as_str()), ("Roblox-Universe-Id", universe.as_str())];
            let answer = session.get_with_headers(&endpoint, &headers);
            // A timed-out receiver must not free the network slot while this call is running.
            drop(turn);
            let _ = tx.send(answer.map_err(unanswered));
        }).map_err(|_| NETWORK)?;
        rx.recv_timeout(budget).map_err(|_| SLOW)?
    }

    // A small JSON answer of Roblox. None is a refusal, an error is no answer yet.
    fn read(&self, url: &str, budget: Duration) -> Checked<Option<Value>> {
        let (code, text) = self.session.get_with_timeout(url, budget).map_err(|_| UNSURE)?;
        match code {
            200 if text.len() <= 64 * 1024 => serde_json::from_str(&text).map(Some).map_err(|_| UNSURE),
            200 => Err(UNSURE),
            429 => Err(LIMITED),
            408 | 500..=599 => Err(UNSURE),
            _ => Ok(None),
        }
    }
}

impl Source for Studio {
    const BATCH: bool = true;

    fn current(&self) -> Checked<()> {
        // A batch boundary must not reuse the brief worker-local sign-in check.
        *held(&self.seen) = None;
        self.check(false)
    }

    fn post(&self, body: &[u8], place: Option<u64>, timeout: Duration) -> Checked<(u16, String)> {
        let values;
        let headers;
        let extra: &[(&str, &str)] = if let Some(place) = place {
            let Some((confirmed, universe)) = *held(&self.edits) else { return Err(DENIED) };
            if confirmed != place {
                return Err(DENIED);
            }
            values = (place.to_string(), universe.to_string());
            headers = [("Roblox-Place-Id", values.0.as_str()), ("Roblox-Universe-Id", values.1.as_str())];
            &headers
        } else {
            &[]
        };
        self.session.post_csrf_with_timeout("https://assetdelivery.roblox.com/v1/assets/batch",
            "application/json", body, extra, Some(timeout)).map_err(unanswered)
    }

    fn check(&self, verify: bool) -> Checked<()> {
        if verify {
            return self.verify(REQUEST);
        }
        {
            // Reading the Studio sign-in costs a credential lookup: parallel workers share one.
            let mut seen = held(&self.seen);
            if seen.is_none_or(|at| at.elapsed() >= Duration::from_millis(250)) {
                if kiu_mesh::studio_user_id() != Some(self.principal) {
                    return Err(CHANGED);
                }
                *seen = Some(Instant::now());
            }
        }
        Ok(())
    }

    fn verify(&self, timeout: Duration) -> Checked<()> {
        self.current()?;
        verify_session(&self.session, self.principal, timeout)
    }

    fn context(&self, place: u64, budget: Duration) -> Checked<Option<u64>> {
        let until = Instant::now() + budget;
        let found = self.read(&format!("https://apis.roblox.com/universes/v1/places/{place}/universe"), budget)?;
        let Some(universe) = found.and_then(|found| found["universeId"].as_u64()).filter(|&universe| universe > 0) else {
            return Ok(None);
        };
        let remaining = until.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(SLOW);
        }
        let rights = self.read(&format!("https://develop.roblox.com/v1/universes/{universe}/permissions"), remaining)?;
        if !rights.is_some_and(|rights| rights["canCloudEdit"] == true || rights["canManage"] == true) {
            return Ok(None);
        }
        *held(&self.edits) = Some((place, universe));
        Ok(Some(universe))
    }

    fn grant(&self, id: u64, budget: Duration, place: Option<u64>, turn: &Arc<cache::Permit>) -> Checked<String> {
        let endpoint = format!("https://assetdelivery.roblox.com/v2/assetId/{id}");
        let edits = *held(&self.edits);
        let (code, text) = match (place, edits) {
            (None, _) => self.session.get_with_timeout(&endpoint, budget).map_err(unanswered)?,
            (Some(place), Some((confirmed, universe))) if confirmed == place =>
                self.in_place(endpoint, place, universe, budget, turn.clone())?,
            // A place Roblox did not confirm is never named.
            _ => return Err(DENIED),
        };
        status(code)?;
        Ok(text)
    }

    fn content(&self, location: &Location, limit: usize, deadline: Instant) -> Checked<Vec<u8>> {
        download(&self.cdn, location, deadline, &mut |_| Ok(limit))
    }

    fn sized_content(&self, location: &Location, deadline: Instant, size: Size) -> Checked<Vec<u8>> {
        download(&self.cdn, location, deadline, size)
    }
}

fn verify_session(session: &Session, principal: u64, timeout: Duration) -> Checked<()> {
    if session.profile.id != principal {
        return Err(CHANGED);
    }
    let (code, text) = session.get_with_timeout("https://users.roblox.com/v1/users/authenticated", timeout)
        .map_err(|_| UNSURE)?;
    verify_principal(code, &text, principal)
}

// Ambient lookups are disabled after the first Play. A fresh credential always takes precedence.
fn sign_in<T>(principal: u64, by_id: impl FnOnce(u64) -> Option<String>,
              fallback: impl FnOnce() -> Option<String>,
              validate: impl FnOnce(kiu_net::Redacted) -> Checked<(u64, T)>,
              revalidate: impl FnOnce() -> Checked<(u64, T)>) -> Checked<(T, bool)> {
    let indexed = by_id(principal).filter(|s| !s.is_empty());
    let unindexed = indexed.is_none();
    let (account, session) = match indexed.or_else(fallback).filter(|s| !s.is_empty()) {
        Some(credential) => validate(kiu_net::Redacted::new(credential))?,
        None => revalidate()?,
    };
    if account != principal {
        return Err(CHANGED);
    }
    kiu_mesh::use_account_cache(0);
    Ok((session, unindexed))
}

fn studio(file: &Path, place: Option<u64>, policy: cache::Policy, until: Instant,
          pinned: Option<u64>, previous: Option<Arc<Session>>) -> Checked<(Studio, cache::Cache)> {
    let principal = kiu_mesh::studio_user_id().filter(|id| *id != 0).ok_or("asset_auth: no active Studio account")?;
    if pinned.is_some_and(|account| account != principal) {
        return Err(CHANGED);
    }
    let store = cache::Cache::new(file, principal, place)?.with(policy);
    let _turn = store.network.acquire(until, true)?;
    let session = sign_in(principal, kiu_mesh::studio_roblosecurity_of, kiu_mesh::roblosecurity, |credential| {
        let session = Session::validate(credential).map_err(|error| {
            let message = error.to_string();
            if message.contains("429") { LIMITED }
            else if message.contains("expired") || message.contains("401") { EXPIRED }
            else if message.contains("403") || message.contains("refused") { DENIED }
            else { "asset_auth: Studio session unavailable or unverified" }
        })?;
        Ok((session.profile.id, Arc::new(session)))
    }, || {
        let session = previous.ok_or("asset_auth: Studio session unavailable or unverified")?;
        if pinned != Some(principal) {
            return Err(CHANGED);
        }
        verify_session(&session, principal, budget(until)?).map_err(|e| if e == UNSURE { UNVERIFIED } else { e })?;
        Ok((session.profile.id, session))
    });
    if matches!(session, Err(LIMITED)) {
        store.network.throttle(Duration::from_secs(2), until)?;
    }
    let (session, unindexed) = session?;
    if kiu_mesh::studio_user_id() != Some(principal) {
        return Err(CHANGED);
    }
    // The session owns its transport. The CDN client never receives credentials.
    Ok((Studio { session, unindexed, principal, cdn: cdn_agent(), seen: Mutex::new(None), edits: Mutex::new(None) }, store))
}

fn connect(file: &Path, options: &Options, pinned: Option<u64>, previous: Option<Arc<Session>>,
           live: bool) -> Result<(Studio, cache::Cache), String> {
    let (file, place, policy) = (file.to_owned(), options.place, options.cache);
    let timeout = if live { options.timeout.min(Duration::from_secs(15)) } else { Duration::from_secs(30) };
    let until = Instant::now() + timeout;
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    std::thread::Builder::new().spawn(move || {
        let _ = tx.send(studio(&file, place, policy, until, pinned, previous));
    }).map_err(|_| "asset_auth: cannot start asset preparation")?;
    let verified = rx.recv_timeout(until.saturating_duration_since(Instant::now())).map_err(|_| TIMEOUT)??;
    Ok(verified)
}

#[derive(Default)]
struct Bytes {
    left: usize,
    // Reserved by downloads in flight. What they do not use comes back.
    out: usize,
    spent: usize,
    // Spent by the chosen and the visible, out of what is kept for them.
    first: usize,
    // Read from the private cache.
    read: usize,
}

// What one download may take of the budget: `bytes` are reserved for it.
struct Reservation {
    tier: Tier,
    bytes: usize,
    // The budget had no more to reserve.
    partial: bool,
    // The most an asset of its kind may have, and what this one needs.
    limit: usize,
    size: usize,
}

// Where a delivery stopped and what it downloaded, for its report.
struct Trace {
    source: u64,
    kind: Option<Kind>,
    stage: &'static str,
    bytes: usize,
    // The tier it was served in: an asset shown while it waits is no longer lazy.
    tier: Tier,
}

// Whether the place of the request may put a refused asset in its context.
#[derive(Clone, Copy)]
enum Vouched {
    // Not confirmed yet, and the questions that got no answer so far.
    Unknown(u8),
    Refused,
    Confirmed,
}

// An id being fetched, for a capture that asks why its image is not there yet.
struct Flight<'a>(&'a Mutex<BTreeMap<u64, usize>>, u64);

impl<'a> Flight<'a> {
    fn new(flying: &'a Mutex<BTreeMap<u64, usize>>, id: u64) -> Self {
        *held(flying).entry(id).or_default() += 1;
        Self(flying, id)
    }
}

impl Drop for Flight<'_> {
    fn drop(&mut self) {
        let mut flying = held(self.0);
        if flying.get_mut(&self.1).is_some_and(|count| {
            *count -= 1;
            *count == 0
        }) {
            flying.remove(&self.1);
        }
    }
}

// A grant is only useful with the entry its content name authenticates. The signed
// URL dies with the download, so a missing or damaged entry needs another grant.
#[derive(Clone)]
struct Grant {
    expected: Option<Kind>,
    delivered: Kind,
    content: String,
    expires: Instant,
}

#[derive(Default)]
struct Grants {
    ready: Mutex<BTreeMap<u64, Grant>>,
    deferred: Mutex<BTreeMap<u64, Instant>>,
    individual: AtomicBool,
    renewing: AtomicBool,
    due: AtomicBool,
    // None is the shared place check, Some(id) is a single asset.
    active: Mutex<BTreeSet<Option<u64>>>,
    changed: Condvar,
    calls: AtomicUsize,
    hits: AtomicUsize,
}

struct GrantTurn<'a>(&'a Grants, Option<u64>);

impl Grants {
    fn enter(&self, id: Option<u64>, until: Instant) -> Checked<GrantTurn<'_>> {
        let mut active = held(&self.active);
        while !active.insert(id) {
            let left = until.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err(TIMEOUT);
            }
            active = self.changed.wait_timeout(active, left).unwrap_or_else(|p| p.into_inner()).0;
        }
        Ok(GrantTurn(self, id))
    }
}

impl Drop for GrantTurn<'_> {
    fn drop(&mut self) {
        held(&self.0.active).remove(&self.1);
        self.0.changed.notify_all();
    }
}

fn engine_pack(id: u64) -> bool {
    kiu_render::material::TEXTURE_PACKS.iter().any(|&(_, pack)| pack == id)
}

#[derive(Clone, Copy)]
struct Fetch {
    until: Instant,
    wait: bool,
}

impl Fetch {
    fn attempts(self) -> u32 {
        if self.wait { ATTEMPTS } else { 1 }
    }
}

struct Broker<S> {
    source: S,
    direct: bool,
    store: cache::Cache,
    scope: Scope,
    limit: usize,
    runtime: Mutex<BTreeSet<u64>>,
    names: Mutex<BTreeMap<u64, String>>,
    // A seed has one deadline. A Play gives each delivery its own window.
    deadline: Option<Instant>,
    // The first pause after an HTTP 429. It doubles on every further one.
    pace: Duration,
    total: usize,
    // What the lazy assets leave for the chosen and the visible.
    keep: usize,
    rest: Rest,
    wide: bool,
    whole: bool,
    // The place the host vouches for. It is named only once Roblox confirmed it for this account.
    place: Option<u64>,
    vouched: Mutex<Vouched>,
    // Refused in the place too: not asked for again in this run.
    denied: Mutex<BTreeSet<u64>>,
    bytes: Mutex<Bytes>,
    // Wakes who waits for bytes: a download gave back what it did not use, or a capture showed an image.
    freed: Condvar,
    grants: Grants,
    verified: Mutex<Option<Instant>>,
    fatal: Mutex<Option<&'static str>>,
    requested: Mutex<BTreeSet<u64>>,
    outcomes: Mutex<BTreeMap<u64, Outcome>>,
    outside: Mutex<BTreeSet<u64>>,
    skipped: Mutex<BTreeSet<u64>>,
    // Shown by a capture, or an image only script text names: served with the visible from then on.
    shown: Mutex<BTreeSet<u64>>,
    flying: Mutex<BTreeMap<u64, usize>>,
    contexts: [AtomicUsize; 2],
}

impl<S: Source> Broker<S> {
    fn new(source: S, store: cache::Cache, scope: Scope, deadline: Option<Instant>) -> Self {
        Self {
            source, store, scope, deadline,
            direct: false,
            limit: MAX_ASSETS,
            runtime: Mutex::default(),
            names: Mutex::default(),
            pace: Duration::from_secs(1),
            total: TOTAL_BYTES,
            keep: 0,
            rest: Rest::Lazy,
            wide: false,
            whole: false,
            place: None,
            vouched: Mutex::new(Vouched::Unknown(0)),
            denied: Mutex::new(BTreeSet::new()),
            bytes: Mutex::new(Bytes { left: TOTAL_BYTES, ..Bytes::default() }),
            freed: Condvar::new(),
            grants: Grants::default(),
            verified: Mutex::new(None),
            fatal: Mutex::new(None),
            requested: Mutex::default(),
            outcomes: Mutex::new(BTreeMap::new()),
            outside: Mutex::new(BTreeSet::new()),
            skipped: Mutex::new(BTreeSet::new()),
            shown: Mutex::new(BTreeSet::new()),
            flying: Mutex::new(BTreeMap::new()),
            contexts: [AtomicUsize::new(0), AtomicUsize::new(0)],
        }
    }

    // A Play keeps half of the budget for what its request chose, since the engine asks for
    // the rest at any moment. A seed asks in its own order and keeps nothing.
    fn with(mut self, options: &Options, live: bool) -> Self {
        self.limit = options.limit;
        self.total = options.bytes;
        self.bytes = Mutex::new(Bytes { left: options.bytes, ..Bytes::default() });
        self.rest = options.rest;
        self.wide = options.wide;
        self.whole = options.whole;
        self.place = options.place;
        self.keep = match (live && options.rest != Rest::Skip, options.paths.is_empty() && !options.wide) {
            (false, _) => 0,
            (true, false) => options.bytes / 2,
            (true, true) => (options.bytes / 8).min(VISIBLE_BYTES),
        };
        self
    }

    fn fatal(&self) -> Option<&'static str> {
        *held(&self.fatal)
    }

    fn close(&self, error: &'static str) {
        held(&self.fatal).get_or_insert(error);
        self.store.close();
        held(&self.grants.ready).clear();
        let _bytes = held(&self.bytes);
        self.freed.notify_all();
    }

    // Only the in-process source may introduce an id.
    fn register(&self, id: u64) {
        if self.deadline.is_some() || self.rest == Rest::Skip || !(1..=i64::MAX as u64).contains(&id)
            || self.scope.names(id)
        {
            return;
        }
        let mut runtime = held(&self.runtime);
        if runtime.len() < self.limit.saturating_sub(self.scope.len()) && runtime.insert(id) {
            held(&self.outside).remove(&id);
        }
    }

    fn known(&self, id: u64) -> bool {
        self.scope.names(id) || held(&self.runtime).contains(&id)
    }

    fn observe(&self, doc: &Doc, ids: &[u64]) {
        let mut wanted = if ids.is_empty() {
            let mut ids = held(&self.runtime).clone();
            ids.extend(held(&self.outside).iter().copied());
            let outcomes = held(&self.outcomes);
            ids.retain(|id| outcomes.get(id).is_none_or(|outcome| outcome.error.is_some()));
            ids
        } else {
            ids.iter().copied().take(MAX_ASSETS).collect()
        };
        let names = held(&self.names);
        wanted.retain(|id| !names.contains_key(id) && !self.scope.named.contains_key(id));
        drop(names);
        if !wanted.is_empty() {
            let found = select::locate(doc, wanted);
            let mut names = held(&self.names);
            let free = MAX_ASSETS.saturating_sub(names.len());
            names.extend(found.into_iter().take(free));
        }
    }

    // A pack or family can name assets without an instance of their own. Only carry the origin.
    fn links(&self, id: u64, kind: Kind, data: &[u8]) {
        let children: Vec<u64> = match kind {
            Kind::TexturePack => {
                let Some(pack) = kiu_texture::parse_texture_pack(data) else { return };
                vec![pack.color, pack.normal, pack.roughness, pack.metalness, pack.height]
            }
            Kind::FontFamily => {
                let Ok(family) = serde_json::from_slice::<Value>(data) else { return };
                let Some(faces) = family["faces"].as_array() else { return };
                faces.iter().filter_map(|face| numeric_id(face["assetId"].as_str()?)).collect()
            }
            _ => return,
        };
        let mut names = held(&self.names);
        let origin = self.scope.named.get(&id).or_else(|| names.get(&id)).cloned()
            .or_else(|| engine_pack(id).then(|| "MaterialService".into()));
        let Some(origin) = origin else { return };
        for child in children {
            if child != 0 && child != id && names.len() < MAX_ASSETS && !self.scope.named.contains_key(&child) {
                names.entry(child).or_insert_with(|| origin.clone());
            }
        }
    }

    // Why an id is never asked for, when it is not: counted, with no question to Roblox and no
    // byte of the budget.
    fn refusal(&self, id: u64) -> Option<&'static str> {
        if !self.scope.names(id) {
            // Match register's lock order so a newly registered id cannot also land outside.
            let runtime = held(&self.runtime);
            if !runtime.contains(&id) {
                let mut outside = held(&self.outside);
                if (1..=i64::MAX as u64).contains(&id) && outside.len() < MAX_ASSETS {
                    outside.insert(id);
                }
                return Some(OUTSIDE);
            }
        }
        if self.rest == Rest::Skip && !chosen(&self.scope, self.wide, id) {
            held(&self.skipped).insert(id);
            return Some(NOT_SELECTED);
        }
        None
    }

    fn tier(&self, id: u64) -> Tier {
        match self.scope.tier(id) {
            Tier::Lazy if held(&self.shown).contains(&id) => Tier::Visible,
            tier => tier,
        }
    }

    // Release the HTTP permit before waiting. A cache hit never needs one.
    fn retry<T>(&self, fetch: Fetch, call: impl Fn(&Arc<cache::Permit>) -> Checked<T>) -> Checked<T> {
        let until = fetch.until;
        for _ in 0..fetch.attempts() {
            if let Some(error) = self.fatal() {
                return Err(error);
            }
            let turn = Arc::new(self.store.network.acquire(until, fetch.wait)?);
            if let Some(error) = self.fatal() {
                return Err(error);
            }
            budget(until)?;
            match call(&turn) {
                Err(LIMITED) => self.store.network.throttle(self.pace, until)?,
                Err(error) if error != UNSURE && reason(error).is_none() => {
                    held(&self.fatal).get_or_insert(error);
                    held(&self.grants.ready).clear();
                    return Err(error);
                }
                other => return other,
            }
        }
        Err(LIMITED)
    }

    // The CDN answers 503 in bursts of a second or more. The signed address is still good, so the same
    // transfer is asked for again here. The slot stays taken through the pause: a strained CDN then gets
    // fewer requests at once.
    fn receive(&self, found: &Location, share: &mut Reservation, until: Instant) -> Checked<Vec<u8>> {
        let until = until.min(found.expires);
        let mut pause = self.pace / 4;
        for attempt in 1.. {
            let _slot = self.store.transfers.acquire(until)?;
            if let Some(error) = self.fatal() {
                return Err(error);
            }
            self.source.check(false)?;
            let error = match self.source.sized_content(found, until, &mut |size| self.fit(share, size)) {
                Err(error @ (NETWORK | SLOW | LIMITED)) => error,
                other => return other,
            };
            if attempt == TRANSFER_TRIES || pause >= until.saturating_duration_since(Instant::now()) {
                return Err(error);
            }
            drop(self.freed.wait_timeout_while(held(&self.bytes), pause, |_| self.fatal().is_none()));
            pause = (pause * 2).min(self.pace * 4);
        }
        unreachable!()
    }

    // Reserved first, so parallel downloads cannot pass the total together. A lazy asset leaves
    // what is still kept for the chosen and the visible. What a download does not use comes
    // back: a request that finds too little waits for those in flight, and is refused only when
    // none of them can give it more.
    fn reserve(&self, id: u64, limit: usize, until: Instant) -> Checked<(Tier, usize)> {
        let mut bytes = held(&self.bytes);
        loop {
            if let Some(error) = self.fatal() {
                return Err(error);
            }
            // Read after each wait: a capture may have shown the image meanwhile.
            let tier = self.tier(id);
            let kept = if tier == Tier::Lazy { self.keep.saturating_sub(bytes.first) } else { 0 };
            let free = bytes.left.saturating_sub(kept);
            if free >= limit || free > 0 && bytes.out == 0 {
                let take = free.min(limit);
                bytes.left -= take;
                bytes.out += take;
                return Ok((tier, take));
            }
            if bytes.out == 0 {
                return Err(if bytes.left == 0 { SPENT } else { KEPT });
            }
            let wait = until.saturating_duration_since(Instant::now());
            if wait.is_zero() {
                return Err(TIMEOUT);
            }
            bytes = self.freed.wait_timeout(bytes, wait).unwrap_or_else(|poisoned| poisoned.into_inner()).0;
        }
    }

    // The size of a download is known: its share becomes that. What is missing is only taken when it is
    // free, since a download that waited here would hold what others wait for. It starts over instead.
    fn fit(&self, share: &mut Reservation, size: usize) -> Checked<usize> {
        let size = size.clamp(1, share.limit);
        let mut bytes = held(&self.bytes);
        if size > share.bytes {
            if share.partial {
                return Ok(share.bytes);
            }
            let kept = if share.tier == Tier::Lazy { self.keep.saturating_sub(bytes.first) } else { 0 };
            if bytes.left.saturating_sub(kept) < size - share.bytes {
                share.size = size;
                return Err(LARGER);
            }
        }
        bytes.left = bytes.left + share.bytes - size;
        bytes.out = bytes.out + size - share.bytes;
        share.bytes = size;
        drop(bytes);
        self.freed.notify_all();
        Ok(size)
    }

    // Whether the whole budget is gone with it.
    fn settle(&self, tier: Tier, reserved: usize, used: usize) -> bool {
        let mut bytes = held(&self.bytes);
        let used = used.min(reserved);
        bytes.out -= reserved;
        bytes.left += reserved - used;
        bytes.spent += used;
        if tier != Tier::Lazy {
            bytes.first += used;
        }
        let gone = bytes.left == 0 && bytes.out == 0;
        drop(bytes);
        self.freed.notify_all();
        gone
    }

    // Images served with the visible from now on. One that waits for bytes is told at once.
    fn show(&self, ids: &[u64]) {
        {
            let mut shown = held(&self.shown);
            for &id in ids {
                if self.known(id) && shown.len() < MAX_ASSETS {
                    shown.insert(id);
                }
            }
        }
        // Under the lock of who waits, so none misses it between its check and its wait.
        let _bytes = held(&self.bytes);
        self.freed.notify_all();
    }

    // Only a confirmed place may be named. A Play has per-request deadlines, while
    // the offline seed limits how many unanswered checks it makes in total.
    fn vouched(&self, fetch: Fetch) -> Checked<Option<u64>> {
        let Some(place) = self.place else { return Ok(None) };
        // Join an in-flight check without spending the engine's retries on contention.
        let until = if self.direct {
            fetch.until.min(Instant::now() + REQUEST + Duration::from_secs(1))
        } else {
            fetch.until
        };
        let _turn = self.grants.enter(None, until).map_err(|_| NETWORK)?;
        let tries = match *held(&self.vouched) {
            Vouched::Confirmed => return Ok(Some(place)),
            Vouched::Refused => return Ok(None),
            Vouched::Unknown(tries) if self.direct || tries < 3 => tries,
            _ => return Err(DENIED),
        };
        // Prefetch shares the turn with visible requests. Never wait out a cooldown here.
        let fetch = if self.direct { Fetch { wait: false, ..fetch } } else { fetch };
        match self.retry(fetch, |_| self.source.context(place, budget(fetch.until)?)) {
            Ok(Some(_)) => {
                *held(&self.vouched) = Vouched::Confirmed;
                Ok(Some(place))
            }
            Ok(None) => {
                *held(&self.vouched) = Vouched::Refused;
                Ok(None)
            }
            Err(error @ (LIMITED | cache::BUSY | TIMEOUT)) => Err(if fetch.wait { DENIED } else { error }),
            Err(_) => {
                let unanswered = tries.saturating_add(1);
                *held(&self.vouched) = Vouched::Unknown(unanswered);
                Err(if self.direct || (!fetch.wait && unanswered < 3) { NETWORK } else { DENIED })
            }
        }
    }

    // A single 401 or 403 cannot distinguish a denied asset from a revoked session.
    fn reverify(&self, fetch: Fetch) -> Checked<()> {
        if self.direct && fetch.until.saturating_duration_since(Instant::now()) < REQUEST {
            // The final verification remains mandatory, even when the asset deadline has passed.
            return self.source.current();
        }
        let mut verified = if self.direct {
            self.verified.try_lock().map_err(|_| UNSURE)?
        } else {
            held(&self.verified)
        };
        if verified.is_some_and(|at| at.elapsed() < REVERIFY) {
            return Ok(());
        }
        let fetch = if self.direct { Fetch { wait: false, ..fetch } } else { fetch };
        self.retry(fetch, |_| self.source.verify(budget(fetch.until)?))?;
        *verified = Some(Instant::now());
        Ok(())
    }

    // A grant and the address it gives. Roblox serves some assets of an experience only to a
    // request that names its place, as Studio's own requests do: a refused asset is asked for
    // once more that way. Only the place the host vouches for is named, only after Roblox
    // confirmed that this account edits its experience, and Roblox still decides each asset.
    fn ask(&self, source: u64, kind: Option<Kind>, place: Option<u64>, fetch: Fetch) -> batch::Answer {
        self.retry(fetch, |turn| {
            self.source.check(false)?;
            let remaining = budget(fetch.until)?;
            self.grants.calls.fetch_add(1, Ordering::Relaxed);
            let text = self.source.grant(source, remaining, place, turn)?;
            let result = location(&text, kind)?;
            self.store.network.success();
            Ok(result)
        })
    }

    fn deny(&self, source: u64) {
        let mut denied = held(&self.denied);
        if denied.len() < MAX_ASSETS * 2 {
            denied.insert(source);
        }
        held(&self.grants.ready).remove(&source);
    }

    fn granted(&self, source: u64, kind: Option<Kind>, fetch: Fetch) -> batch::Answer {
        match self.ask(source, kind, None, fetch) {
            Err(DENIED) => {}
            other => return other,
        }
        let Some(place) = self.vouched(fetch)? else {
            self.deny(source);
            return Err(DENIED);
        };
        self.contexts[0].fetch_add(1, Ordering::Relaxed);
        self.granted_in_place(source, kind, place, fetch)
    }

    fn granted_in_place(&self, source: u64, kind: Option<Kind>, place: u64, fetch: Fetch) -> batch::Answer {
        let found = self.ask(source, kind, Some(place), fetch);
        match found {
            Ok(_) => {
                self.contexts[1].fetch_add(1, Ordering::Release);
            }
            Err(DENIED) => self.deny(source),
            Err(_) => {}
        }
        found
    }

    fn authorized(&self, source: u64, expected: Option<Kind>, fetch: Fetch,
                  prepared: Option<batch::Row>) -> Checked<(Grant, Option<Location>)> {
        budget(fetch.until)?;
        if let Some(error) = self.fatal() {
            return Err(error);
        }
        self.source.check(false)?;
        if held(&self.denied).contains(&source) {
            return Err(DENIED);
        }
        if let Some(batch::Row::Result(Err(error))) = prepared {
            return Err(error);
        }
        {
            let mut ready = held(&self.grants.ready);
            if let Some(grant) = ready.get(&source) {
                if grant.valid(expected) {
                    return Ok((grant.clone(), None));
                }
                ready.remove(&source);
            }
        }
        let (found, delivered) = match prepared {
            Some(batch::Row::Result(Ok(answer))) if answer.0.expires > Instant::now() => answer,
            Some(batch::Row::InPlace(place)) => self.granted_in_place(source, expected, place, fetch)?,
            _ => self.granted(source, expected, fetch)?,
        };
        Ok((Grant {
            expected, delivered, content: found.content.clone(), expires: found.expires,
        }, Some(found)))
    }

    fn attempt(&self, id: u64, kind: Option<Kind>, fetch: Fetch, trace: &mut Trace,
               mut prepared: Option<batch::Row>,
               follow: &mut dyn FnMut(Kind, &[u8]) -> bool) -> Checked<(Kind, Vec<u8>, bool)> {
        let until = fetch.until;
        const EVICTED: &str = "asset_auth: previously granted entry no longer cached";
        let mut all_hits = true;
        let mut expected = kind;
        loop {
            let source = trace.source;
            trace.stage = "permission";
            trace.kind = expected;
            let _turn = self.grants.enter(Some(source), until)?;
            let (grant, found) = self.authorized(source, expected, fetch, prepared.take())?;
            let delivered = grant.delivered;
            trace.kind = Some(delivered);
            if delivered.wrapper().is_some() && source != id {
                return Err(INVALID);
            }
            if source == id && (delivered == Kind::Texture || delivered.wrapper().is_some())
                && !self.scope.assets.contains_key(&id)
            {
                // An image only script text names is most often an icon a script puts on the
                // interface: it is served with the visible, as one a capture shows.
                self.show(&[id]);
            }
            self.source.check(false)?;
            trace.stage = "cdn";
            let (stage, fetched, served) = (&mut trace.stage, &mut trace.bytes, &mut trace.tier);
            let read = self.store.content(source, delivered, &grant.content, until, || {
                let found = found.as_ref().ok_or(EVICTED)?;
                let limit = delivered.limit();
                let mut size = limit.min(GUESS);
                let data = loop {
                    let (tier, reserved) = self.reserve(id, size, until)?;
                    let mut share = Reservation { tier, bytes: reserved, partial: reserved < size, limit, size };
                    *served = tier;
                    let received = self.receive(found, &mut share, until);
                    // Content cut at the limit was transferred too.
                    let over = received.as_ref().is_err_and(|&error| error == BYTE_LIMIT);
                    let used = if over { share.bytes } else { received.as_ref().map_or(0, Vec::len).min(share.bytes) };
                    let gone = self.settle(tier, share.bytes, used);
                    *fetched += used;
                    if matches!(received, Err(LARGER)) {
                        size = share.size;
                        continue;
                    }
                    // Under a partial reservation it is the request's budget that ended, not the asset's.
                    let ended = if gone { SPENT } else { KEPT };
                    break received.map_err(|error| if over && share.partial { ended } else { error })?;
                };
                // An account that changed during the download must not publish.
                self.source.check(false)?;
                if let Some(error) = self.fatal() {
                    return Err(error);
                }
                *stage = "content";
                if data.is_empty() {
                    return Err(EMPTY);
                }
                Ok(data)
            });
            if matches!(read, Err(EVICTED)) {
                held(&self.grants.ready).remove(&source);
                continue;
            }
            let (data, hit) = read?;
            if hit {
                // A read of the private cache downloads nothing: it costs none of the budget.
                held(&self.bytes).read += data.len();
            }
            all_hits &= hit;
            self.source.check(false)?;
            budget(until)?;
            let live = held(&self.fatal);
            if let Some(error) = *live {
                return Err(error);
            }
            if grant.expires <= Instant::now() {
                continue;
            }
            if self.store.keeps() {
                if held(&self.denied).contains(&source) {
                    return Err(DENIED);
                }
                let mut ready = held(&self.grants.ready);
                if found.is_none() {
                    // A renewal can withdraw the grant during a disk read.
                    if !ready.get(&source).is_some_and(|now| now.matches(&grant)) {
                        continue;
                    }
                    self.grants.hits.fetch_add(1, Ordering::Relaxed);
                    if grant.due() {
                        self.grants.due.store(true, Ordering::Release);
                    }
                } else if ready.len() < 2 * MAX_ASSETS {
                    ready.insert(source, grant);
                }
            }
            drop(live);
            drop(_turn);
            if delivered.wrapper().is_some() && follow(delivered, &data) {
                trace.source = image_id(delivered, &data).filter(|&child| child != id).ok_or(INVALID)?;
                expected = Some(Kind::Texture);
                continue;
            }
            self.links(id, delivered, &data);
            return Ok((delivered, data, all_hits));
        }
    }

    fn record(&self, id: u64, mut outcome: Outcome) {
        let mut outcomes = held(&self.outcomes);
        if let Some(before) = outcomes.get(&id) {
            outcome.bytes += before.bytes;
            // What this request downloaded earlier, the cache only repeats.
            outcome.hit &= before.bytes == 0;
        }
        outcomes.insert(id, outcome);
    }

    /// One asset of the scope with a valid grant.
    #[cfg(test)]
    fn deliver(&self, id: u64) -> Checked<Vec<u8>> {
        self.fetch(id, self.deadline.unwrap_or_else(|| Instant::now() + WINDOW))
    }

    fn fetch(&self, id: u64, until: Instant) -> Checked<Vec<u8>> {
        self.fetch_with(id, Fetch { until, wait: true }, None, &mut |_, _| true).map(|(_, bytes)| bytes)
    }

    fn expected(&self, id: u64) -> Option<Kind> {
        self.scope.assets.get(&id).copied().or_else(|| engine_pack(id).then_some(Kind::TexturePack))
    }

    fn fetch_with(&self, id: u64, fetch: Fetch, prepared: Option<batch::Row>,
                  follow: &mut dyn FnMut(Kind, &[u8]) -> bool) -> Checked<(Kind, Vec<u8>)> {
        if let Some(error) = self.refusal(id) {
            return Err(error);
        }
        if let Some(error) = self.fatal() {
            return Err(error);
        }
        let kind = self.expected(id);
        let _flight = Flight::new(&self.flying, id);
        let mut trace = Trace { source: id, kind, stage: "permission", bytes: 0, tier: self.tier(id) };
        let result = if self.scope.conflicts.contains(&id) { Err(INVALID) }
            else { self.attempt(id, kind, fetch, &mut trace, prepared, follow) };
        // A cache hit reserves nothing: it is counted in the tier the asset has now.
        let tier = if trace.bytes == 0 { self.tier(id) } else { trace.tier };
        let error = match result {
            Ok((delivered, data, hit)) => {
                self.record(id, Outcome { error: None, stage: trace.stage, kind: Some(delivered), related: id,
                    hit, tier, bytes: trace.bytes });
                return Ok((delivered, data));
            }
            Err(error) => error,
        };
        let error = match (error, trace.stage) {
            (EXPIRED | DENIED, "permission") => match self.reverify(fetch) {
                // Being unable to ask is not proof that the session is gone.
                Err(lost) if lost != UNSURE && reason(lost).is_none() => lost,
                _ => error,
            },
            _ => error,
        };
        if reason(error).is_none() {
            held(&self.fatal).get_or_insert(error);
            held(&self.grants.ready).clear();
            return Err(error);
        }
        // byte_limit at "budget" is the end of the budget. At "scope" the rest is kept for the
        // chosen and the visible, and the asset loads once a path or a capture names it.
        let stage = match error {
            SPENT | TIMEOUT => "budget",
            KEPT => "scope",
            _ => trace.stage,
        };
        self.record(id, Outcome {
            error: Some(error), stage, kind: trace.kind, related: trace.source, hit: false, tier, bytes: trace.bytes,
        });
        Err(error)
    }

    // A few assets at a time, in the order given.
    fn each(&self, ids: &[u64], until: Instant) {
        if S::BATCH {
            self.fetch_batch(ids, &[], Fetch { until, wait: true }, |_, _| true);
            return;
        }
        let next = AtomicUsize::new(0);
        let work = || {
            while self.fatal().is_none() {
                let Some(&id) = ids.get(next.fetch_add(1, Ordering::Relaxed)) else { break };
                let _ = self.fetch(id, until);
            }
        };
        std::thread::scope(|threads| {
            for _ in 1..WORKERS.min(ids.len()) {
                let _ = std::thread::Builder::new().spawn_scoped(threads, &work);
            }
            work();
        });
    }

    // The chosen first, then the visible, then the rest.
    fn ordered(&self, mut ids: Vec<u64>) -> Vec<u64> {
        ids.sort_by_key(|&id| (self.scope.tier(id), id));
        ids
    }

    #[cfg(test)]
    fn batch(&self) -> Checked<Access> {
        self.batch_of(self.scope.ids().collect())
    }

    /// The assets a seed asks for, a few at a time. The deadline and the byte limit leave the
    /// rest reported as failures, never as a success.
    fn batch_of(&self, ids: Vec<u64>) -> Checked<Access> {
        self.each(&self.ordered(ids), self.deadline.unwrap_or_else(|| Instant::now() + WINDOW));
        self.finish(false)
    }

    /// Rotate only within a tier. Adjacent Windows process IDs commonly differ by four.
    fn warm_order(&self, ids: Vec<u64>, pid: u32) -> Vec<u64> {
        let mut ids = self.ordered(ids);
        let offset = pid.wrapping_mul(0x9e37_79b9).rotate_right(16) as usize;
        for group in ids.chunk_by_mut(|a, b| self.scope.tier(*a) == self.scope.tier(*b)) {
            group.rotate_left(offset % group.len());
        }
        ids
    }

    fn warm(&self, limit: Duration) {
        if !self.store.keeps() {
            return;
        }
        let ahead = self.scope.ids().filter(|&id| self.rest == Rest::All || chosen(&self.scope, self.wide, id)).collect();
        self.each(&self.warm_order(ahead, std::process::id()), Instant::now() + limit);
    }

    // The last question of a request. One that gets no answer is asked again, briefly: a lost
    // connection is not a lost session, and must not discard what a whole Play produced.
    fn confirm(&self) -> Checked<()> {
        if let Some(error) = self.fatal() {
            return Err(error);
        }
        if self.direct {
            let until = Instant::now() + Duration::from_secs(6);
            for attempt in 0..4 {
                let Ok(timeout) = budget(until) else { break };
                let delay = match self.source.verify(timeout) {
                    Ok(()) => return self.source.current(),
                    Err(UNSURE) => self.pace.min(Duration::from_millis(100)),
                    Err(LIMITED) => self.pace,
                    Err(error) => return Err(error),
                } * (1u32 << attempt);
                if attempt == 3 || delay >= until.saturating_duration_since(Instant::now()) {
                    break;
                }
                std::thread::sleep(delay);
            }
            return Err(UNVERIFIED);
        }
        // The deadline bounds the assets, not this last question.
        let until = Instant::now() + WINDOW;
        let mut wait = self.pace / 2;
        for last in [false, false, false, true] {
            match self.retry(Fetch { until, wait: true }, |_| self.source.check(true)) {
                Err(UNSURE) if !last => std::thread::sleep(wait),
                Err(UNSURE) => break,
                other => return other,
            }
            wait *= 2;
        }
        Err(UNVERIFIED)
    }

    fn access(&self, on_demand: bool) -> Access {
        // Each recorded outcome has already settled its bytes.
        let outcomes = held(&self.outcomes);
        let (spent, read) = {
            let bytes = held(&self.bytes);
            (bytes.spent, bytes.read)
        };
        // Prefetch may still be running. Every reported grant must have its request counted.
        let authorized = self.contexts[1].load(Ordering::Acquire);
        let mut access = Access {
            bytes: spent,
            read,
            statics: self.scope.len(),
            limited: self.scope.limited,
            on_demand,
            whole: self.whole,
            budget: self.total,
            kept: self.keep,
            cache: self.store.label(),
            contexts: [self.contexts[0].load(Ordering::Relaxed), authorized],
            chosen: [self.scope.chosen.instances, self.scope.chosen.scripts, self.scope.chosen.followed],
            grants: [self.grants.calls.load(Ordering::Relaxed), self.grants.hits.load(Ordering::Relaxed),
                self.store.network.limited.load(Ordering::Relaxed)],
            ..Default::default()
        };
        access.pending = held(&self.requested).iter().filter(|id| !outcomes.contains_key(*id)).count();
        let mut failed = Vec::new();
        for (&id, outcome) in outcomes.iter() {
            access.count(id, outcome);
            if let Some(reason) = outcome.error.and_then(reason) {
                failed.push((outcome.tier, id, reason, outcome.kind, outcome.related));
            }
        }
        drop(outcomes);
        failed.sort_by_key(|row| (row.0, row.1));
        let skipped: Vec<u64> = held(&self.skipped).iter().copied().collect();
        let runtime = held(&self.runtime);
        let outside: Vec<u64> = held(&self.outside).difference(&runtime).copied().collect();
        access.runtime = runtime.len();
        drop(runtime);
        access.skipped = skipped.len();
        access.outside = outside.len();
        access.left = skipped.into_iter().map(|id| (id, "not_selected"))
            .chain(outside.into_iter().map(|id| (id, "outside"))).collect();
        let names = held(&self.names);
        let origin = |id: u64| {
            names.get(&id).or_else(|| self.scope.named.get(&id))
                .map(String::as_str).filter(|name| !name.is_empty())
                .unwrap_or_else(|| if engine_pack(id) { "MaterialService" }
                    else if self.scope.names(id) { "saved place" }
                    else { "runtime" })
        };
        for (tier, id, reason, kind, related) in failed {
            let mut row = json!({"id":id, "reason":reason, "tier":tier.label(),
                "kind":kind.map_or("unknown", Kind::label), "where":origin(id)});
            if related != id {
                row["related_id"] = json!(related);
            }
            if access.rows.len() < LISTED {
                access.rows.push(row);
            } else {
                access.more.push(row);
            }
        }
        for &(id, reason) in &access.left {
            access.more.push(json!({"id":id, "reason":reason, "where":origin(id)}));
        }
        access
    }

    /// The final account check, then what was asked and how it went.
    fn finish(&self, on_demand: bool) -> Checked<Access> {
        self.confirm()?;
        Ok(self.access(on_demand))
    }

    // What a capture may tell of an image it shows: why it is missing, or that it is on its way.
    fn state(&self, id: u64) -> Option<&'static str> {
        if !self.known(id) {
            return (self.rest == Rest::Skip || self.deadline.is_some() || held(&self.outside).contains(&id))
                .then_some("outside");
        }
        if self.rest == Rest::Skip && !chosen(&self.scope, self.wide, id) {
            return Some("not_selected");
        }
        if held(&self.flying).contains_key(&id) {
            return Some("pending");
        }
        match held(&self.outcomes).get(&id) {
            Some(outcome) => outcome.error.and_then(reason),
            // Nothing more is asked once the session is gone.
            None => self.fatal().map(|_| "http_401"),
        }
    }
}

// Only the synchronous capture callbacks consult the active run. Delivery uses a run-bound Weak.
struct Resident {
    principal: Option<u64>,
    active: Option<Weak<Broker<Studio>>>,
    unindexed: Option<Arc<Session>>,
}

static RESIDENT: Mutex<Resident> = Mutex::new(Resident { principal: None, active: None, unindexed: None });

fn current() -> Option<Arc<Broker<Studio>>> {
    RESIDENT.try_lock().ok()?.active.as_ref()?.upgrade()
}

/// Associate runtime references with the current instance names without starting downloads.
pub(crate) fn observe(doc: &Doc, ids: &[u64]) {
    if let Some(channel) = current() {
        channel.observe(doc, ids);
    }
}

/// Why an image a capture shows is missing, as this run's report names it, or "pending" while it
/// is being fetched. None when it was delivered, or when nothing has asked for it. It only reads.
pub(crate) fn capture_reason(id: u64) -> Option<&'static str> {
    current()?.state(id)
}

/// Images a capture shows. Asked for from now on, they pass ahead of the lazy assets and may
/// spend what is kept for the interface: one that waits for bytes goes on at once. Nothing is
/// fetched here and no id enters the scope. Told before the capture draws, none is refused first.
pub(crate) fn prioritize_visible(ids: &[u64]) {
    if let Some(channel) = current() {
        channel.show(ids);
    }
}

fn http_code(error: &'static str) -> u16 {
    match error {
        EXPIRED => 401,
        UNAVAILABLE => 404,
        TIMEOUT => 503,
        BYTE_LIMIT | SPENT | KEPT => 413,
        EMPTY | INVALID | REDIRECT => 422,
        LIMITED => 429,
        NETWORK | SLOW | cache::BUSY => 503,
        _ => 403,
    }
}

// The 1.6 transport remains a test fixture for its wire-level refusal checks.
#[cfg(test)]
include!("asset_http_fixture.rs");

/// A Play's access to the saved place's assets, granted as the engine asks for them.
pub struct Live {
    broker: Arc<Broker<Studio>>,
    options: Options,
}

impl Drop for Live {
    fn drop(&mut self) {
        self.broker.close(CHANNEL);
        held(&RESIDENT).active = None;
    }
}

impl Live {
    pub fn principal(&self) -> u64 {
        self.broker.source.principal
    }

    pub fn source(&self) -> Arc<dyn kiu_mesh::fetch::AssetSource> {
        direct::source(&self.broker)
    }

    pub fn check_scope(&self, doc: &Doc) -> Result<(), String> {
        if self.broker.scope != scope(doc, &self.options)? {
            return Err("asset_auth: saved asset list changed between devices".into());
        }
        Ok(())
    }

    /// Whether an asset of the saved place could not be delivered so far.
    pub fn failed(&self) -> bool {
        self.broker.fatal().is_some() || held(&self.broker.outcomes).values().any(|outcome| outcome.error.is_some())
    }

    /// Call when the Play is over. The account is checked once more, and what was asked is
    /// written either way: a check that fails is returned for the run to carry beside its report.
    pub fn report(&self, result: &mut Value) -> Result<(), String> {
        let end = self.broker.confirm();
        held(&RESIDENT).unindexed = (end.is_ok() && self.broker.source.unindexed)
            .then(|| Arc::clone(&self.broker.source.session));
        if let Err(error) = end {
            self.broker.close(error);
            *held(&permissions::SAVED) = None;
        } else {
            self.broker.save_permissions(&permissions::SAVED);
        }
        let mut access = self.broker.access(true);
        access.evicted = self.broker.store.trim();
        access.report(result);
        Ok(end?)
    }
}

pub fn prepare(doc: &Doc, file: &Path, request: &Value) -> Result<Live, String> {
    let mut resident = RESIDENT.try_lock().map_err(|_| CHANNEL)?;
    if resident.active.is_some() {
        return Err(CHANNEL.into());
    }
    let saved = held(&permissions::SAVED).take();
    let options = options(request)?;
    let scope = scope(doc, &options)?;
    let (studio, store) = connect(file, &options, resident.principal, resident.unindexed.take(), true)?;
    let mut broker = Broker::new(studio, store, scope, None).with(&options, true);
    broker.direct = true;
    broker.restore_permissions(saved)?;
    let broker = Arc::new(broker);
    // A legacy caller without the per-run source must fail closed.
    kiu_mesh::fetch::set_cloud_asset_resolver(|_| Err(kiu_mesh::fetch::FetchError::Account(CHANNEL.into())));
    resident.principal = Some(broker.source.principal);
    resident.active = Some(Arc::downgrade(&broker));
    drop(resident);
    broker.schedule_renewal();
    if broker.store.keeps() && (options.rest == Rest::All || options.wide || !options.paths.is_empty()) {
        let warm = Arc::clone(&broker);
        let limit = options.timeout;
        let _ = std::thread::Builder::new().name("asset-prefetch".into()).spawn(move || warm.warm(limit));
    }
    Ok(Live { broker, options })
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
    if request.as_object().is_none_or(|m| m.keys().any(|k| !fields.contains(&k.as_str()) && !OPTIONS.contains(&k.as_str())))
        || !checked(request, true)?
    {
        return Err("seed_assets requires only file and asset_auth studio".into());
    }
    let options = options(request)?;
    if options.cache == cache::Policy::Off {
        return Err("seed_assets needs asset_cache use or refresh".into());
    }
    let wanted = selection(request)?;
    let reset = reset_requested(request)?;
    let file = Path::new(request["file"].as_str().ok_or("file is required")?);
    local_file(file)?;
    let doc = kiu_core::io::load_place(file).map(Doc::new).map_err(|_| "seed_assets: cannot read saved place")?;
    cache::require_workspace(file)?;
    let scope = select::scan(&doc, &select::Wanted {
        paths: &options.paths, whole: options.whole, follow: options.follow, limit: options.limit,
    })?;
    drop(doc);
    // With paths, a seed asks for what they chose unless the request says all. The ids only
    // choose among the assets the place names: they never add one.
    let narrow = !options.paths.is_empty() && options.rest != Rest::All;
    let asked: Vec<u64> = scope.ids().filter(|id| match &wanted {
        Some(wanted) => wanted.contains(id),
        None => !narrow || chosen(&scope, options.wide, *id),
    }).collect();
    if wanted.is_some() && asked.is_empty() {
        return Err("seed_assets: none of the ids is a static asset of the saved place".into());
    }
    let outside: Vec<u64> = wanted.iter().flatten().copied().filter(|&id| !scope.names(id)).collect();
    let (studio, mut store) = connect(file, &options, None, None, false)?;
    store.require_disk()?;
    let broker = Broker::new(studio, store, scope, Some(Instant::now() + options.timeout)).with(&options, false);
    for id in outside {
        broker.refusal(id);
    }
    let mut access = broker.batch_of(asked)?;
    access.evicted = broker.store.trim();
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
    use kiu_core::{InstanceBuilder, Variant, WeakDom};
    use std::fs;
    use std::path::PathBuf;

    const HASH: &str = "0123456789abcdef0123456789abcdef";
    const SOUND: &[u8] = b"OggS synthetic sound fixture";
    type Assets = BTreeMap<u64, Kind>;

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

        fn grant(&self, id: u64, _: Duration, _: Option<u64>, _: &Arc<cache::Permit>) -> Checked<String> {
            (self.grant)(id)
        }

        fn content(&self, location: &Location, limit: usize, _: Instant) -> Checked<Vec<u8>> {
            (self.content)(location, limit)
        }
    }

    // A source that is told the place a grant is asked in, with what Roblox says of that place.
    struct Placed<G> {
        grant: G,
        edits: Checked<Option<u64>>,
        asked: AtomicUsize,
    }

    impl<G: Fn(u64, Option<u64>) -> Checked<String> + Send + Sync> Source for Placed<G> {
        fn check(&self, _: bool) -> Checked<()> {
            Ok(())
        }

        fn context(&self, _: u64, _: Duration) -> Checked<Option<u64>> {
            self.asked.fetch_add(1, Ordering::SeqCst);
            self.edits
        }

        fn grant(&self, id: u64, _: Duration, place: Option<u64>, _: &Arc<cache::Permit>) -> Checked<String> {
            (self.grant)(id, place)
        }

        fn content(&self, _: &Location, _: usize, _: Instant) -> Checked<Vec<u8>> {
            Ok(SOUND.to_vec())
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
        let mut broker = Broker::new(source, store, Scope { assets, ..Default::default() }, Some(deadline));
        broker.pace = Duration::from_millis(1);
        broker
    }

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(60)
    }

    // The scope of a request without options: what the properties of the place name.
    fn statics(doc: &Doc, limit: usize) -> Result<Scope, String> {
        select::scan(doc, &select::Wanted { paths: &[], whole: false, follow: false, limit })
    }

    fn with(key: &str, value: Value) -> Value {
        let mut request = json!({"asset_auth":"studio"});
        request[key] = value;
        request
    }

    fn options_of(request: Value) -> Options {
        options(&request).unwrap()
    }

    // A source that counts its grants and its downloads. Asset 2 is unavailable.
    fn counting<'a>(grants: &'a AtomicUsize, downloads: &'a AtomicUsize) -> impl Source + 'a {
        Fake {
            check: signed_in,
            grant: move |id: u64| -> Checked<String> {
                grants.fetch_add(1, Ordering::SeqCst);
                if id == 2 { Err(UNAVAILABLE) } else { Ok(reply()) }
            },
            content: move |_: &Location, _: usize| -> Checked<Vec<u8>> {
                downloads.fetch_add(1, Ordering::SeqCst);
                Ok(SOUND.to_vec())
            },
        }
    }

    // Sounds 1..=last, the first `chosen` of them under the paths of the request.
    fn tiered(last: u64, chosen: u64) -> Scope {
        Scope { assets: sounds(1..=last), tiers: (1..=chosen).map(|id| (id, Tier::Paths)).collect(), ..Default::default() }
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
        // A script or a value names nothing unless the request reads text there.
        let found = statics(&doc, MAX_ASSETS).unwrap();
        assert_eq!((&found.assets, found.conflicts.len(), found.loose.len(), found.tiers.len()), (&assets(), 0, 0, 0));
        // One id named as two kinds stays in the list, and is refused without a request.
        doc.insert_builder(InstanceBuilder::new("Animation").with_property("AnimationId", Variant::String("rbxassetid://12".into())), top);
        let found = statics(&doc, MAX_ASSETS).unwrap();
        assert_eq!((&found.assets, &found.conflicts, found.loose.len()), (&assets(), &BTreeSet::from([12]), 0));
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
        assert_eq!(statics(&doc, MAX_ASSETS).unwrap().assets.len(), 2049);
        assert_eq!(statics(&doc, 2049).unwrap().assets.len(), 2049);
        assert_eq!(statics(&doc, 2048).unwrap_err(), "asset_auth: saved place exceeds asset_limit of 2048 distinct static assets");
        assert!(statics(&doc, 1).is_err());
    }

    #[test]
    fn delivery_accepts_both_cdn_layouts_and_keeps_the_signature_out_of_the_cache_name() {
        let signed = |address: &str| -> String { json!({"locations":[{"location":address}]}).to_string() };
        let plain = format!("https://c0.rbxcdn.com/{HASH}");
        for (address, sent) in [
            (format!("https://fts.rbxcdn.com/ab/cde/{HASH}?verify=1&sig=A-b_c.d~e%2F%3D"), None),
            (format!("https://fts.rbxcdn.com/abc/{HASH}?Expires=1&Signature=x+y/z=&Key-Pair-Id=K"), None),
            (format!("{plain}?sig=a?"), None),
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
    fn individual_delivery_counts_the_original_response_bytes() {
        let mut text = reply();
        text.push_str(&" ".repeat(64 * 1024 - text.len()));
        assert_eq!(location(&text, Kind::Sound).unwrap().0.content, HASH);
        text.push(' ');
        assert_eq!(location(&text, Kind::Sound), Err(INVALID));
    }

    #[test]
    fn delivered_types_choose_bounded_validators() {
        let metadata = |ty: u64| json!({"assetTypeId":ty, "location":format!("https://a.rbxcdn.com/{HASH}")}).to_string();
        for (ty, kind) in [(39, Kind::Union), (63, Kind::TexturePack), (73, Kind::FontFamily), (74, Kind::FontFace)] {
            assert_eq!(location(&metadata(ty), None).unwrap().1, kind);
            assert!(!kind.accepts(SOUND));
        }
        assert!(location(&metadata(5), None).is_err());
        for (ty, class, prop) in [(11, "Shirt", "ShirtTemplate"), (12, "Pants", "PantsTemplate"), (2, "ShirtGraphic", "Graphic")] {
            let kind = location(&metadata(ty), Kind::Texture).unwrap().1;
            let xml = format!(r#"<roblox><Item class="{class}"><Properties><Content name="{prop}"><url>rbxassetid://17</url></Content></Properties></Item></roblox>"#);
            assert!(kind.valid_download(xml.as_bytes()));
            assert_eq!(image_id(kind, xml.as_bytes()), Some(17));
            assert!(!kind.accepts(xml.replace(class, "Script").as_bytes()));
        }
        let mut union = [0; 32];
        union[..14].copy_from_slice(b"<roblox!\x89\xff\r\n\x1a\n");
        assert!(Kind::Union.accepts(&union));
        let pack = b"<roblox><TexturePack_Version>1</TexturePack_Version><Color>17</Color></roblox>";
        assert!(Kind::TexturePack.accepts(pack));
        assert!(!Kind::TexturePack.accepts(&pack[..48]));
        assert!(Kind::FontFamily.accepts(br#"{"faces":[{"assetId":"rbxassetid://18"}]}"#));
        assert!(!Kind::FontFamily.accepts(br#"{"faces":[{"assetId":"file:///x"}]}"#));
        let mut face = [0; 32];
        face[1] = 1;
        face[5] = 1;
        face[12..16].copy_from_slice(b"head");
        face[23] = 28;
        face[27] = 4;
        assert!(Kind::FontFace.accepts(&face));
        assert!(!Kind::FontFace.accepts(&face[..31]));
        assert_eq!(http_code(status(408).unwrap_err()), 503);
        assert_eq!(http_code(status(502).unwrap_err()), 503);
    }

    #[test]
    fn runtime_ids_require_their_own_account_grant_and_show_the_current_instance() {
        let root = workspace();
        let file = root.join("one.rbxl");
        let mut doc = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        let options = options_of(json!({"asset_auth":"studio","asset_limit":1}));
        let run = |principal: u64, doc: &Doc| {
            let source = Fake {
                check: signed_in,
                grant: |id: u64| -> Checked<String> {
                    assert_eq!(id, 42);
                    if principal == 8 { Err(DENIED) } else { Ok(reply()) }
                },
                content: sound,
            };
            let store = cache::Cache::new(&file, principal, None).unwrap();
            let broker = Broker::new(source, store, Scope::default(), None).with(&options, true);
            broker.observe(doc, &[42]);
            assert_eq!(broker.state(42), None);
            assert_eq!(broker.deliver(42), Err(OUTSIDE));
            for id in [0, u64::MAX, 42, 43] {
                Deliver::register(&broker, id);
            }
            assert_eq!(broker.deliver(43), Err(OUTSIDE));
            let answer = broker.deliver(42);
            (answer, reported(&broker.finish(true).unwrap()))
        };
        // This property appears after reading the saved place.
        let top = doc.root();
        doc.insert_builder(InstanceBuilder::new("Sound").with_name("Bell")
            .with_property("SoundId", Variant::String("rbxassetid://42".into())), top);
        let (bytes, first) = run(7, &doc);
        assert_eq!(bytes.unwrap(), SOUND);
        assert_eq!(first["asset_scope"]["runtime"], 1);
        assert_eq!(first["asset_scope"]["outside"], 1);
        let (denied, second) = run(8, &doc);
        assert_eq!(denied, Err(DENIED));
        assert_eq!(second["asset_access"]["cache_hits"], 0);
        assert_eq!(second["asset_report"]["failed"][0], json!({
            "id":42, "where":"Bell", "reason":"http_403", "tier":"lazy", "kind":"unknown"
        }));
        assert_eq!(run(7, &doc).1["asset_access"]["cache_hits"], 1);
        for (deadline, rest) in [(Some(soon()), Rest::All), (None, Rest::Skip)] {
            let source = Fake { check: signed_in, grant: granted, content: offline };
            let mut broker = Broker::new(source, cache::Cache::new(&file, 7, None).unwrap(), Scope::default(), deadline);
            broker.rest = rest;
            broker.register(42);
            assert_eq!(broker.deliver(42), Err(OUTSIDE));
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn material_children_inherit_an_origin_but_never_a_grant() {
        let root = workspace();
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        let pack = kiu_render::material::TEXTURE_PACKS[0].1;
        let data = b"<roblox><TexturePack_Version>1</TexturePack_Version><Color>17</Color></roblox>";
        let source = Fake {
            check: signed_in,
            grant: |id: u64| -> Checked<String> {
                if id == pack {
                    Ok(json!({"location":format!("https://a.rbxcdn.com/{HASH}"), "assetTypeId":63}).to_string())
                } else {
                    Err(DENIED)
                }
            },
            content: |_: &Location, _: usize| -> Checked<Vec<u8>> { Ok(data.to_vec()) },
        };
        let scope = Scope {
            assets: BTreeMap::from([(pack, Kind::TexturePack)]),
            named: BTreeMap::from([(pack, "Floor".into())]),
            ..Default::default()
        };
        let broker = Broker::new(source, store, scope, None);
        assert_eq!(broker.deliver(pack).unwrap(), data.as_slice());
        assert_eq!(broker.deliver(17), Err(OUTSIDE));
        broker.register(17);
        assert_eq!(broker.deliver(17), Err(DENIED));
        assert_eq!(reported(&broker.finish(true).unwrap())["asset_report"]["failed"][0]["where"], "Floor");
        drop(broker);
        fs::remove_dir_all(root).unwrap();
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
        // A hit downloads nothing, so it costs none of the budget.
        assert_eq!((bytes.unwrap(), access.hits, access.bytes, access.read), (SOUND.to_vec(), 1, 0, SOUND.len()));
        assert_eq!(run("one.rbxl", 8, false).1.hits, 0);
        // Another file of the workspace finds the bytes, and only with a grant of its own.
        let (bytes, access) = run("two.rbxl", 7, true);
        assert_eq!((bytes, access.hits, access.read), (Err(DENIED), 0, 0));
        assert_eq!(run("two.rbxl", 7, false).1.hits, 1);
        let other = workspace();
        assert_eq!(run(other.join("one.rbxl").to_str().unwrap(), 7, false).1.hits, 0);
        assert_eq!(requests.load(Ordering::SeqCst), 3);
        // Each run, including a cache hit, starts with a grant request.
        assert_eq!(grants.load(Ordering::SeqCst), 7);
        let stored = fs::read_dir(root.join(".studio-workflow/private-play-assets-v2")).unwrap()
            .map(|entry| fs::read(entry.unwrap().path()).unwrap()).collect::<Vec<_>>().concat();
        assert!(stored.windows(SOUND.len()).any(|part| part == SOUND));
        assert!(!stored.windows(7).any(|part| part == b"discard"));
        fs::remove_dir_all(root).unwrap();
        fs::remove_dir_all(other).unwrap();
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
            let tier = if id <= 45 { Tier::Paths } else { Tier::Lazy };
            access.count(id, &Outcome { error, stage, kind: Some(Kind::Texture), related: id, hit: id > 1000, tier, bytes: 3 });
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
        assert_eq!(report["asset_report"]["by_tier"], json!({
            "paths":{"asked":45,"loaded":0,"failed":45,"cache_hits":0,"bytes":135},
            "visible":{"asked":0,"loaded":0,"failed":0,"cache_hits":0,"bytes":0},
            "lazy":{"asked":1328,"loaded":1322,"failed":6,"cache_hits":373,"bytes":3984},
            "skipped":0,
        }));
        assert_eq!(report["asset_report"]["cache_hits"], info["cache_hits"]);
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
        let mut broker = Broker::new(source, store, Scope { assets: sounds(1..=9469), ..Default::default() }, Some(soon()));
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
    fn the_public_list_is_limited_to_twenty_without_losing_retry_ids() {
        let root = workspace();
        let source = Fake { check: signed_in, grant: granted, content: offline };
        let broker = open(source, &root.join("one.rbxl"), 7, sounds(1..=37), true, Instant::now());
        let report = reported(&broker.batch().unwrap());
        let listed = report["asset_report"]["failed"].as_array().unwrap();
        assert_eq!(listed.len(), 20);
        assert_eq!(listed[19]["id"], 20);
        let more = report["asset_report"]["additional_failures"].as_array().unwrap();
        assert_eq!(more.len(), 17);
        assert_eq!(more[16]["id"], 37);
        assert_eq!(more[16]["reason"], "time_limit");
        assert_eq!(report["asset_report"]["failed_truncated"], true);
        assert_eq!(report["asset_failures"].as_array().unwrap().len(), 37);
        assert_eq!(report["asset_report"]["broker"]["grant_requests"], 0);
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_strained_cdn_is_asked_again_before_the_asset_counts_as_failed() {
        let root = workspace();
        let sent = AtomicUsize::new(0);
        let content = |_: &Location, _: usize| {
            // Several refusals in a row, and then the file.
            if sent.fetch_add(1, Ordering::SeqCst) < 5 { Err(NETWORK) } else { Ok(SOUND.to_vec()) }
        };
        let grants = AtomicUsize::new(0);
        let grant = |_: u64| { grants.fetch_add(1, Ordering::SeqCst); Ok(reply()) };
        let broker = open(Fake { check: signed_in, grant, content }, &root.join("a.rbxl"), 7, assets(), false, soon());
        // A request that may not wait for a service limit still rides out a strained CDN.
        let found = broker.fetch_with(12, Fetch { until: soon(), wait: false }, None, &mut |_, _| true);
        assert_eq!(found.map(|(_, bytes)| bytes), Ok(SOUND.to_vec()));
        drop(broker);
        assert_eq!((sent.load(Ordering::SeqCst), grants.load(Ordering::SeqCst)), (6, 1));

        let refused = open(Fake { check: signed_in, grant: granted, content: |_: &Location, _: usize| Err(NETWORK) },
            &root.join("a.rbxl"), 8, assets(), false, soon());
        assert_eq!(refused.fetch(12, soon()), Err(NETWORK), "it gives up, and says so");
        drop(refused);
        fs::remove_dir_all(root).unwrap();
    }

    // Answers `count` requests on each connection with a body of five bytes, or only its first two.
    fn cdn(whole: bool) -> (String, Arc<AtomicUsize>) {
        use std::io::{BufRead, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/a", listener.local_addr().unwrap());
        let opened = Arc::new(AtomicUsize::new(0));
        let seen = Arc::clone(&opened);
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                seen.fetch_add(1, Ordering::SeqCst);
                std::thread::spawn(move || {
                    let mut input = std::io::BufReader::new(stream.try_clone().unwrap());
                    let mut output = stream;
                    let mut line = String::new();
                    while input.read_line(&mut line).is_ok_and(|n| n > 0) {
                        if line == "\r\n" {
                            let body = if whole { "bytes" } else { "by" };
                            let _ = write!(output, "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n{body}");
                        }
                        line.clear();
                    }
                });
            }
        });
        (url, opened)
    }

    fn at(url: String) -> Location {
        Location { url, content: HASH.into(), expires: soon() }
    }

    #[test]
    fn a_transfer_that_stalls_is_a_timeout_and_not_a_lost_connection() {
        let (url, _) = cdn(false);
        let until = Instant::now() + Duration::from_millis(300);
        assert_eq!(download(&cdn_agent(), &at(url), until, &mut |_| Ok(64)), Err(SLOW));
    }

    #[test]
    fn parallel_transfers_reuse_their_connections() {
        let (url, opened) = cdn(true);
        let (agent, location) = (cdn_agent(), at(url));
        let together = std::sync::Barrier::new(WORKERS);
        std::thread::scope(|threads| {
            for _ in 0..WORKERS {
                threads.spawn(|| for _ in 0..5 {
                    together.wait();
                    let mut coming = None;
                    let mut size = |size: usize| -> Checked<usize> {
                        coming = Some(size);
                        Ok(64)
                    };
                    assert_eq!(download(&agent, &location, soon(), &mut size).unwrap(), b"bytes");
                    assert_eq!(coming, Some(5));
                });
            }
        });
        assert!(opened.load(Ordering::SeqCst) <= WORKERS, "{} connections for {WORKERS} workers", opened.load(Ordering::SeqCst));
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
        assert_eq!(report["asset_report"]["broker"]["http_429"], ATTEMPTS + 2);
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
        // A limit of the request is named as one, never as a failure of the network.
        assert_eq!(report["asset_access"]["reasons"], json!({"time_limit":{"count":20, "truncated":true,
            "samples":(1..=8).map(|id| json!({"id":id,"stage":"budget","kind":"sound"})).collect::<Vec<_>>()}}));
        assert_eq!((late.complete(), late.total, late.failed, late.bytes), (false, 20, 20, 0));
        assert_eq!(report["asset_failures"][19], json!({"id":20,"reason":"time_limit"}));
        assert_eq!((&report["asset_scope"]["time_limit"], &report["asset_scope"]["byte_limit"]), (&json!(20), &json!(0)));
        assert_eq!(slots(&root), 0);

        let limited = open(source(), &file, 7, sounds(1..=3), true, soon());
        *held(&limited.bytes) = Bytes { left: SOUND.len() * 2, ..Bytes::default() };
        for id in 1..=3 {
            let _ = limited.deliver(id);
        }
        let short = limited.finish(false).unwrap();
        drop(limited);
        assert_eq!((short.total, short.failed, short.bytes), (3, 1, SOUND.len() * 2));
        let report = reported(&short);
        assert_eq!(report["asset_failures"], json!([{"id":3,"reason":"byte_limit"}]));
        assert_eq!(report["asset_access"]["reasons"]["byte_limit"]["samples"], json!([{"id":3,"stage":"budget","kind":"sound"}]));
        assert_eq!((&report["asset_scope"]["time_limit"], &report["asset_scope"]["byte_limit"]), (&json!(0), &json!(1)));
        assert!(report["asset_access"]["reasons"].get("network").is_none());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn only_a_download_spends_the_budget_and_what_was_stored_is_read_after_it_ends() {
        let root = workspace();
        let file = root.join("one.rbxl");
        let source = || Fake { check: signed_in, grant: granted, content: sound };
        let broker = open(source(), &file, 7, sounds(1..=3), true, soon());
        *held(&broker.bytes) = Bytes { left: 2 * SOUND.len(), ..Bytes::default() };
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        // Read again from the cache: the budget is where it was.
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        assert_eq!(broker.deliver(2).unwrap(), SOUND);
        assert_eq!(broker.deliver(3), Err(SPENT));
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        let info = broker.finish(true).unwrap();
        // What this request downloaded is not counted as a hit when it is read again.
        assert_eq!((info.bytes, info.read, info.hits, info.spent), (2 * SOUND.len(), 2 * SOUND.len(), 0, 1));
        drop(broker);
        // The next request resumes where this one stopped: two reads cost nothing, and the third fits.
        let resumed = open(Fake { check: signed_in, grant: granted, content: sound }, &file, 7, sounds(1..=3), true, soon());
        *held(&resumed.bytes) = Bytes { left: SOUND.len(), ..Bytes::default() };
        let access = resumed.batch().unwrap();
        drop(resumed);
        assert_eq!((access.hits, access.failed, access.bytes, access.read), (2, 0, SOUND.len(), 2 * SOUND.len()));
        // With nothing left to spend, everything stored is still served.
        let stored = open(Fake { check: signed_in, grant: granted, content: offline }, &file, 7, sounds(1..=3), true, soon());
        *held(&stored.bytes) = Bytes::default();
        let access = stored.batch().unwrap();
        drop(stored);
        assert_eq!((access.hits, access.failed, access.bytes), (3, 0, 0));
        let report = reported(&access);
        assert_eq!((&report["asset_report"]["used_bytes"], &report["asset_report"]["cache_bytes"]), (&json!(0), &json!(3 * SOUND.len())));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn half_of_the_budget_of_a_play_is_kept_for_what_its_request_chose() {
        let root = workspace();
        let size = SOUND.len();
        let request = json!({"asset_auth":"studio","asset_paths":["StarterGui/Hud"],"asset_bytes":4 * size});
        let options = options(&request).unwrap();
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        // 1 and 2 are under the paths. The engine asks for the scene first.
        let broker = Broker::new(Fake { check: signed_in, grant: granted, content: sound }, store, tiered(6, 2), None).with(&options, true);
        assert_eq!((broker.total, broker.keep), (4 * size, 2 * size));
        assert_eq!(broker.deliver(3).unwrap(), SOUND);
        assert_eq!(broker.deliver(4).unwrap(), SOUND);
        // What is left is kept: not the end of the budget. Then the end of it, which nothing passes.
        assert_eq!(broker.deliver(5), Err(KEPT));
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        assert_eq!(broker.deliver(2).unwrap(), SOUND);
        assert_eq!(broker.deliver(6), Err(SPENT));
        let report = reported(&broker.finish(true).unwrap());
        drop(broker);
        assert_eq!(report["asset_access"]["bytes"], 4 * size);
        assert_eq!(report["asset_access"]["reasons"]["byte_limit"]["count"], 2);
        assert_eq!(report["asset_access"]["reasons"]["byte_limit"]["samples"], json!([
            {"id":5,"stage":"scope","kind":"sound"}, {"id":6,"stage":"budget","kind":"sound"},
        ]));
        assert_eq!(report["asset_scope"]["byte_limit"], 2);
        let info = &report["asset_report"];
        assert_eq!((&info["budget_bytes"], &info["used_bytes"], &info["reserve_bytes"]), (&json!(4 * size), &json!(4 * size), &json!(2 * size)));
        assert_eq!(info["by_tier"]["paths"], json!({"asked":2,"loaded":2,"failed":0,"cache_hits":0,"bytes":2 * size}));
        assert_eq!(info["by_tier"]["lazy"], json!({"asked":4,"loaded":2,"failed":2,"cache_hits":0,"bytes":2 * size}));
        assert_eq!(info["failed"], json!([
            {"id":5,"reason":"byte_limit","tier":"lazy","kind":"sound","where":"saved place"},
            {"id":6,"reason":"byte_limit","tier":"lazy","kind":"sound","where":"saved place"},
        ]));
        assert_eq!(info["failed_truncated"], false);
        // What the chosen do not use, the rest may: the reserve is not a second limit.
        let all = |live: bool, request: Value| {
            let store = cache::Cache::new(&root.join("two.rbxl"), 7, None).unwrap();
            Broker::new(Fake { check: signed_in, grant: granted, content: sound }, store, tiered(6, 2), None)
                .with(&options_of(request), live).keep
        };
        let big = 256 * 1024 * 1024;
        assert_eq!(all(true, json!({"asset_auth":"studio"})), VISIBLE_BYTES);
        assert_eq!(all(true, json!({"asset_auth":"studio","asset_bytes":8192})), 1024);
        assert_eq!(all(true, json!({"asset_auth":"studio","preload_ui":true})), big / 2);
        assert_eq!(all(true, json!({"asset_auth":"studio","asset_paths":["A"],"asset_rest":"all"})), big / 2);
        assert_eq!(all(true, json!({"asset_auth":"studio","asset_paths":["A"],"asset_rest":"skip"})), 0);
        assert_eq!(all(false, json!({"asset_auth":"studio","asset_paths":["A"]})), 0);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_request_waits_for_the_bytes_that_downloads_in_flight_give_back() {
        let root = workspace();
        let slow = |_: &Location, _: usize| -> Checked<Vec<u8>> {
            std::thread::sleep(Duration::from_millis(40));
            Ok(SOUND.to_vec())
        };
        // A budget for three sounds, smaller than one reservation: the first download holds it
        // whole, and the others wait for what it gives back instead of being refused.
        let broker = open(Fake { check: signed_in, grant: granted, content: slow }, &root.join("one.rbxl"), 7, sounds(1..=3), true, soon());
        *held(&broker.bytes) = Bytes { left: 3 * SOUND.len(), ..Bytes::default() };
        let access = broker.batch().unwrap();
        assert_eq!((access.total, access.failed, access.bytes, access.spent), (3, 0, 3 * SOUND.len(), 0));
        {
            let bytes = held(&broker.bytes);
            assert_eq!((bytes.left, bytes.out, bytes.spent), (0, 0, 3 * SOUND.len()));
        }
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    // A source that says how much is coming. The first `together` downloads only end side by side.
    struct Told {
        size: usize,
        together: usize,
        begun: AtomicUsize,
        asked: AtomicUsize,
    }

    impl Told {
        fn new(size: usize, together: usize) -> Self {
            Self { size, together, begun: AtomicUsize::new(0), asked: AtomicUsize::new(0) }
        }
    }

    impl Source for Told {
        fn check(&self, _: bool) -> Checked<()> {
            Ok(())
        }

        fn grant(&self, id: u64, _: Duration, _: Option<u64>, _: &Arc<cache::Permit>) -> Checked<String> {
            granted(id)
        }

        fn content(&self, _: &Location, _: usize, _: Instant) -> Checked<Vec<u8>> {
            Err(INVALID)
        }

        fn sized_content(&self, _: &Location, _: Instant, size: Size) -> Checked<Vec<u8>> {
            self.asked.fetch_add(1, Ordering::SeqCst);
            let limit = size(self.size)?;
            assert_eq!(limit, self.size);
            self.begun.fetch_add(1, Ordering::SeqCst);
            let until = Instant::now() + Duration::from_secs(5);
            while self.begun.load(Ordering::SeqCst) < self.together {
                if Instant::now() > until {
                    return Err(INVALID);
                }
                std::thread::sleep(Duration::from_millis(2));
            }
            let mut sound = SOUND.to_vec();
            sound.resize(self.size, 0);
            Ok(sound)
        }
    }

    #[test]
    fn a_download_holds_only_its_own_size_once_the_server_tells_it() {
        let root = workspace();
        let run = |source: Told, left: usize, count: u64, name: &str| {
            let size = source.size;
            let mut broker = open(source, &root.join(name), 7, sounds(1..=count), true, soon());
            // Two ids may share a lock of the disk cache, and here they download side by side.
            broker.store = broker.store.with(cache::Policy::Off);
            *held(&broker.bytes) = Bytes { left, ..Bytes::default() };
            let access = broker.batch().unwrap();
            let all = count as usize * size;
            assert_eq!((access.total, access.failed, access.bytes), (count as usize, 0, all));
            {
                let bytes = held(&broker.bytes);
                assert_eq!((bytes.left, bytes.out, bytes.spent), (left - all, 0, all));
            }
            broker.source.asked.load(Ordering::SeqCst)
        };
        // Room for one to begin, and not for two: the second begins when the first tells its size.
        assert_eq!(run(Told::new(SOUND.len(), 2), GUESS + SOUND.len(), 2, "small.rbxl"), 2);
        // Larger than the guess, with room: it grows where it is.
        assert_eq!(run(Told::new(2 * GUESS, 2), 4 * GUESS, 2, "large.rbxl"), 2);
        fs::remove_dir_all(root).unwrap();
    }

    // A large sound and a small one that begin together. The small one tells its size after the large
    // one found no room.
    #[derive(Default)]
    struct Crowded {
        asked: AtomicUsize,
        refused: std::sync::atomic::AtomicBool,
    }

    impl Source for Crowded {
        fn check(&self, _: bool) -> Checked<()> {
            Ok(())
        }

        fn grant(&self, id: u64, _: Duration, _: Option<u64>, _: &Arc<cache::Permit>) -> Checked<String> {
            granted(id)
        }

        fn content(&self, _: &Location, _: usize, _: Instant) -> Checked<Vec<u8>> {
            Err(INVALID)
        }

        fn sized_content(&self, _: &Location, _: Instant, size: Size) -> Checked<Vec<u8>> {
            let until = Instant::now() + Duration::from_secs(5);
            let wait = |ready: &dyn Fn() -> bool| while !ready() && Instant::now() < until {
                std::thread::sleep(Duration::from_millis(2));
            };
            let turn = self.asked.fetch_add(1, Ordering::SeqCst);
            wait(&|| self.asked.load(Ordering::SeqCst) >= 2);
            let mut sound = SOUND.to_vec();
            match turn {
                0 => {
                    let refused = size(3 * GUESS).unwrap_err();
                    self.refused.store(true, Ordering::SeqCst);
                    return Err(refused);
                }
                1 => {
                    wait(&|| self.refused.load(Ordering::SeqCst));
                    assert_eq!(size(sound.len()), Ok(sound.len()));
                }
                _ => {
                    assert_eq!(size(3 * GUESS), Ok(3 * GUESS));
                    sound.resize(3 * GUESS, 0);
                }
            }
            Ok(sound)
        }
    }

    #[test]
    fn a_download_that_finds_no_room_for_its_size_starts_over_and_holds_nothing_meanwhile() {
        let root = workspace();
        let mut broker = open(Crowded::default(), &root.join("one.rbxl"), 7, sounds(1..=2), true, soon());
        broker.store = broker.store.with(cache::Policy::Off);
        let all = 3 * GUESS + SOUND.len();
        *held(&broker.bytes) = Bytes { left: all, ..Bytes::default() };
        let access = broker.batch().unwrap();
        assert_eq!((access.total, access.failed, access.bytes), (2, 0, all));
        assert_eq!(broker.source.asked.load(Ordering::SeqCst), 3);
        {
            let bytes = held(&broker.bytes);
            assert_eq!((bytes.left, bytes.out, bytes.spent), (0, 0, all));
        }
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn kept_bytes_refuse_a_lazy_asset_until_a_capture_shows_it_and_the_end_of_the_budget_is_final() {
        let root = workspace();
        let size = SOUND.len();
        let grants = AtomicUsize::new(0);
        let downloads = AtomicUsize::new(0);
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        // 1 is under the paths of the request. Two sounds fit, and one of them is kept for it.
        let mut broker = Broker::new(counting(&grants, &downloads), store, tiered(5, 1), None);
        broker.total = 2 * size;
        broker.keep = size;
        *held(&broker.bytes) = Bytes { left: 2 * size, ..Bytes::default() };
        assert_eq!(broker.deliver(3).unwrap(), SOUND);
        // Asking again changes nothing, and nothing is downloaded for it.
        assert_eq!((broker.deliver(4), broker.deliver(4)), (Err(KEPT), Err(KEPT)));
        assert_eq!((broker.state(4), downloads.load(Ordering::SeqCst)), (Some("byte_limit"), 1));
        // A capture shows it: the next request is served from what was kept.
        Deliver::prefer(&broker, &[4]);
        assert_eq!(broker.deliver(4).unwrap(), SOUND);
        assert_eq!((broker.state(4), downloads.load(Ordering::SeqCst)), (None, 2));
        // The whole budget is downloaded: neither a path nor a capture passes it.
        assert_eq!((broker.deliver(1), broker.deliver(5)), (Err(SPENT), Err(SPENT)));
        Deliver::prefer(&broker, &[5]);
        assert_eq!(broker.deliver(5), Err(SPENT));
        assert_eq!(downloads.load(Ordering::SeqCst), 2);
        // What is stored is still read.
        assert_eq!(broker.deliver(3).unwrap(), SOUND);
        let report = reported(&broker.finish(true).unwrap());
        drop(broker);
        let info = &report["asset_report"];
        assert_eq!((&info["budget_bytes"], &info["used_bytes"]), (&json!(2 * size), &json!(2 * size)));
        assert_eq!(info["by_tier"]["visible"]["loaded"], 1);
        assert_eq!(report["asset_access"]["reasons"]["byte_limit"]["samples"], json!([
            {"id":1,"stage":"budget","kind":"sound"}, {"id":5,"stage":"budget","kind":"sound"},
        ]));
        assert_eq!(report["asset_scope"]["byte_limit"], 2);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn an_image_only_a_script_names_is_served_with_the_interface() {
        let root = workspace();
        let mut png = std::io::Cursor::new(Vec::new());
        image::RgbaImage::new(1, 1).write_to(&mut png, image::ImageFormat::Png).unwrap();
        let png: Vec<u8> = png.into_inner();
        let last = AtomicUsize::new(0);
        // Script text alone names 5 and 6. Roblox delivers 5 as an image and 6 as a sound.
        let source = Fake {
            check: signed_in,
            grant: |id: u64| -> Checked<String> {
                last.store(id as usize, Ordering::SeqCst);
                let kind = if id == 5 { 1 } else { 3 };
                Ok(json!({"location":format!("https://c0.rbxcdn.com/{HASH}"), "assetTypeId":kind}).to_string())
            },
            content: |_: &Location, _: usize| -> Checked<Vec<u8>> {
                Ok(if last.load(Ordering::SeqCst) == 5 { png.clone() } else { SOUND.to_vec() })
            },
        };
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        let mut broker = Broker::new(source, store, Scope { loose: BTreeSet::from([5, 6]), ..Default::default() }, None);
        // Every byte left is kept for the chosen and the visible.
        broker.keep = TOTAL_BYTES;
        assert!(!Deliver::urgent(&broker, 5));
        assert_eq!(broker.deliver(6), Err(KEPT));
        assert_eq!(broker.deliver(5).unwrap(), png);
        assert!(Deliver::urgent(&broker, 5) && !Deliver::urgent(&broker, 6));
        let access = broker.access(true);
        assert_eq!((access.shares[1].loaded, access.shares[2].failed), (1, 1));
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn direct_confirmation_retries_only_unanswered_or_limited_checks() {
        let root = workspace();
        let file = root.join("one.rbxl");
        for (first, expected, tries) in [
            (UNSURE, Ok(()), 2), (LIMITED, Ok(()), 2),
            (REVOKED, Err(REVOKED), 1), (CHANGED, Err(CHANGED), 1),
        ] {
            let checks = AtomicUsize::new(0);
            let source = Fake {
                check: |verify| if verify && checks.fetch_add(1, Ordering::Relaxed) == 0 {
                    Err(first)
                } else { Ok(()) },
                grant: granted, content: offline,
            };
            let mut broker = open(source, &file, 7, assets(), false, soon());
            broker.direct = true;
            assert_eq!(broker.confirm(), expected);
            assert_eq!(checks.load(Ordering::Relaxed), tries);
        }
        let source = Fake {
            check: |_: bool| Err(UNSURE), grant: granted, content: offline,
        };
        let mut broker = open(source, &file, 7, assets(), false, soon());
        broker.direct = true;
        assert_eq!(broker.confirm(), Err(UNVERIFIED));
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
        for code in [408, 500, 502, 503, 504] {
            assert_eq!(verify_principal(code, "", 7), Err(UNSURE));
        }
        assert_eq!(verify_principal(404, "", 7), Err(UNVERIFIED));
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
        for (error, name) in [(BYTE_LIMIT, "invalid"), (LIMITED, "http_429"), (TIMEOUT, "time_limit"), (NETWORK, "network"),
            (SLOW, "timeout")] {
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
        assert_eq!(image_id(Kind::Decal, xml), Some(42));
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
            assert!(image_id(Kind::Decal, bad.as_bytes()).is_none());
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
    fn the_options_of_a_request_are_exact_and_need_the_studio_account() {
        let defaults = options_of(json!({"asset_auth":"studio"}));
        assert!(defaults.paths.is_empty() && !defaults.whole && !defaults.follow && !defaults.wide);
        assert_eq!((defaults.rest, defaults.bytes, defaults.timeout, defaults.cache), (Rest::Lazy, TOTAL_BYTES, DEADLINE, cache::Policy::Use));
        let chosen = options_of(json!({
            "asset_auth":"studio", "asset_paths":["StarterGui/Hud", "ReplicatedStorage.UI"], "asset_rest":"skip",
            "asset_bytes":2147483648u64, "asset_timeout":900, "asset_cache":"refresh", "asset_scope":"place",
            "follow_requires":1, "preload_ui":true,
        }));
        assert_eq!(chosen.paths, [["StarterGui", "Hud"], ["ReplicatedStorage", "UI"]]);
        assert_eq!((chosen.rest, chosen.bytes, chosen.timeout, chosen.cache),
            (Rest::Skip, 1 << 31, Duration::from_secs(900), cache::Policy::Refresh));
        assert!(chosen.whole && chosen.follow && chosen.wide);
        assert!(!options_of(with("follow_requires", json!(0))).follow);
        let bad = |key: &str, value: Value| requested(&with(key, value)).unwrap_err();
        for value in [json!(0), json!(2147483649u64), json!(-1), json!(1.5), json!("1"), json!(true), json!(null)] {
            assert_eq!(bad("asset_bytes", value), "asset_bytes must be an integer from 1 to 2147483648");
        }
        for value in [json!(0), json!(901), json!(2.5), json!("30"), json!(null)] {
            assert_eq!(bad("asset_timeout", value), "asset_timeout must be an integer from 1 to 900");
        }
        for value in [json!(2), json!(-1), json!(true), json!("1"), json!(null)] {
            assert_eq!(bad("follow_requires", value), "follow_requires must be an integer from 0 to 1");
        }
        for (key, choices) in [("asset_rest", "lazy, skip, all"), ("asset_cache", "use, refresh, off"), ("asset_scope", "saved_static, place")] {
            for value in [json!("Lazy"), json!(""), json!(1), json!(null), json!(["lazy"])] {
                assert_eq!(bad(key, value), format!("{key} must be one of {choices}"));
            }
        }
        for value in [json!(1), json!("true"), json!(null)] {
            assert_eq!(bad("preload_ui", value), "preload_ui must be true or false");
        }
        assert_eq!(bad("asset_rest", json!("skip")), "asset_rest=skip requires asset_paths");
        assert_eq!(bad("asset_paths", json!([])), "asset_paths needs 1 to 128 saved instance paths");
        assert_eq!(bad("asset_paths", json!(["A.B/C"])), "asset_paths needs . or / paths of at most 512 UTF-8 bytes each");
        assert_eq!(bad("asset_paths", json!(["A", "A"])), "asset_paths cannot contain empty or padded segments or duplicate paths");
        for field in OPTIONS {
            let mut request = json!({});
            request[field] = json!(1);
            assert_eq!(requested(&request).unwrap_err(), format!("{field} requires asset_auth studio"));
        }
        // A seed takes the same options, and has to store what it downloads.
        assert_eq!(seed(&with("asset_cache", json!("off"))).unwrap_err(), "seed_assets needs asset_cache use or refresh");
        assert_eq!(seed(&with("asset_rest", json!("skip"))).unwrap_err(), "asset_rest=skip requires asset_paths");
        assert!(seed(&with("asset_paths", json!(["StarterGui"]))).unwrap_err().contains("file"));
    }

    // A screen of 25 images in properties and 7 more that only two modules name, with a map behind it.
    fn screen() -> Doc {
        let mut doc = Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        let top = doc.root();
        let text = |class: &str, name: &str, property: &str, value: String| {
            InstanceBuilder::new(class).with_name(name).with_property(property, Variant::String(value))
        };
        let gui = doc.insert_builder(InstanceBuilder::new("StarterGui").with_name("StarterGui"), top);
        let hud = doc.insert_builder(InstanceBuilder::new("ScreenGui").with_name("Hud"), gui);
        for id in 101..=125 {
            doc.insert_builder(text("ImageLabel", &format!("Icon{id}"), "Image", format!("rbxassetid://{id}")), hud);
        }
        doc.insert_builder(text("LocalScript", "Client", "Source", concat!(
            "local Brand = require(game:GetService(\"ReplicatedStorage\").UI.BrandAssets)\n",
            "local Images = require(script.Parent.Images)\n").into()), hud);
        doc.insert_builder(text("ModuleScript", "Images", "Source",
            "return { \"rbxassetid://201\", \"rbxassetid://\" .. 202, 'rbxassetid://203' }".into()), hud);
        let shared = doc.insert_builder(InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"), top);
        let ui = doc.insert_builder(InstanceBuilder::new("Folder").with_name("UI"), shared);
        doc.insert_builder(text("ModuleScript", "BrandAssets", "Source", concat!(
            "return { \"rbxassetid://204\", \"rbxassetid://205\", \"rbxassetid://206\",\n",
            "  \"http://www.roblox.com/asset/?id=207\" }").into()), ui);
        let storage = doc.insert_builder(InstanceBuilder::new("ServerStorage").with_name("ServerStorage"), top);
        for id in 301..=340 {
            doc.insert_builder(text("Sound", &format!("Track{id}"), "SoundId", format!("rbxassetid://{id}")), storage);
        }
        doc
    }

    #[test]
    fn a_screen_of_32_icons_is_fetched_first_with_the_7_only_its_modules_name() {
        let root = workspace();
        let doc = screen();
        let mut png = std::io::Cursor::new(Vec::new());
        image::RgbaImage::new(1, 1).write_to(&mut png, image::ImageFormat::Png).unwrap();
        let png: Vec<u8> = png.into_inner();
        let size = png.len();
        let asked = Mutex::new(Vec::<u64>::new());
        // What is asked before the Play, what the engine then gets, every grant asked for, and the report.
        // Each account starts with nothing stored.
        let run = |account: u64, request: Value, engine: &[u64]| -> (Vec<u64>, Vec<Checked<usize>>, usize, Value) {
            held(&asked).clear();
            let options = options_of(request);
            let source = Fake {
                check: signed_in,
                grant: |id: u64| -> Checked<String> {
                    held(&asked).push(id);
                    // Two of the icons the modules name are refused to this account.
                    if id == 204 || id == 207 {
                        return Err(DENIED);
                    }
                    Ok(json!({"location":format!("https://c0.rbxcdn.com/{HASH}"), "assetTypeId":1}).to_string())
                },
                content: |_: &Location, _: usize| -> Checked<Vec<u8>> { Ok(png.clone()) },
            };
            let store = cache::Cache::new(&root.join("one.rbxl"), account, None).unwrap();
            let broker = Broker::new(source, store, scope(&doc, &options).unwrap(), None).with(&options, true);
            broker.warm(Duration::from_secs(60));
            let mut ahead = held(&asked).clone();
            ahead.sort();
            let answers = engine.iter().map(|&id| broker.deliver(id).map(|data| data.len())).collect();
            let report = reported(&broker.finish(true).unwrap());
            (ahead, answers, held(&asked).len(), report)
        };
        let chosen = json!({"asset_auth":"studio","asset_paths":["StarterGui/Hud"],"follow_requires":1,"asset_rest":"skip"});
        let (ahead, answers, grants, report) = run(7, chosen, &[301, 101, 204, 201, 999]);
        assert_eq!(ahead, (101..=125).chain(201..=207).collect::<Vec<u64>>());
        assert_eq!(answers, [Err(NOT_SELECTED), Ok(size), Err(DENIED), Ok(size), Err(OUTSIDE)]);
        // The warm grants and the final refusals both last for this run.
        assert_eq!(grants, 32);
        assert_eq!(report["asset_report"]["broker"], json!({"grant_requests":32,"grant_hits":2,"http_429":0}));
        assert_eq!(report["asset_access"], json!({
            "scope":"saved_static","authorized":30,"cache_hits":0,"downloaded":30,"bytes":30 * size,"total":32,"failed":2,
            "complete":false,"truncated":false,
            "reasons":{"http_403":{"count":2,"truncated":false,"samples":[
                {"id":204,"stage":"permission","kind":"unknown"}, {"id":207,"stage":"permission","kind":"unknown"}]}},
        }));
        assert_eq!(report["asset_scope"], json!({"static":72,"asked":32,"outside":1,"time_limit":0,"byte_limit":0,"mode":"on_demand"}));
        assert_eq!(report["asset_failures"], json!([
            {"id":204,"reason":"http_403"}, {"id":207,"reason":"http_403"}, {"id":301,"reason":"not_selected"},
            {"id":999,"reason":"outside"},
        ]));
        assert_eq!(report["asset_failures_truncated"], false);
        let info = &report["asset_report"];
        assert_eq!(info["by_tier"], json!({
            "paths":{"asked":32,"loaded":30,"failed":2,"cache_hits":0,"bytes":30 * size},
            "visible":{"asked":0,"loaded":0,"failed":0,"cache_hits":0,"bytes":0},
            "lazy":{"asked":0,"loaded":0,"failed":0,"cache_hits":0,"bytes":0},
            "skipped":1,
        }));
        assert_eq!(info["failed"], json!([
            {"id":204,"reason":"http_403","tier":"paths","kind":"unknown","where":"ReplicatedStorage.UI.BrandAssets"},
            {"id":207,"reason":"http_403","tier":"paths","kind":"unknown","where":"ReplicatedStorage.UI.BrandAssets"},
        ]));
        assert_eq!(info["selection"], json!({"instances":28,"scripts":3,"followed_modules":1}));
        assert_eq!((&info["budget_bytes"], &info["used_bytes"], &info["reserve_bytes"], &info["cache"]),
            (&json!(TOTAL_BYTES), &json!(30 * size), &json!(0), &json!("use")));

        // Without the paths the scope is what the properties of the place name, as before: the 7 are outside it.
        let (ahead, answers, grants, report) = run(8, json!({"asset_auth":"studio"}), &[201, 204, 101]);
        assert!(ahead.is_empty());
        assert_eq!((answers, grants), (vec![Err(OUTSIDE), Err(OUTSIDE), Ok(size)], 1));
        assert_eq!(report["asset_scope"], json!({"static":65,"asked":1,"outside":2,"time_limit":0,"byte_limit":0,"mode":"on_demand"}));
        assert_eq!(report["asset_failures"], json!([{"id":201,"reason":"outside"}, {"id":204,"reason":"outside"}]));
        assert_eq!(report["asset_report"]["by_tier"]["visible"]["loaded"], 1);
        assert_eq!(report["asset_report"]["reserve_bytes"], VISIBLE_BYTES);

        // preload_ui asks ahead for the images of the interface, and for nothing of the map.
        let (ahead, _, _, report) = run(9, json!({"asset_auth":"studio","preload_ui":true}), &[]);
        assert_eq!(ahead, (101..=125).collect::<Vec<u64>>());
        assert_eq!(report["asset_report"]["by_tier"]["visible"], json!({"asked":25,"loaded":25,"failed":0,"cache_hits":0,"bytes":25 * size}));

        // asset_scope place reads every script: the 7 are in the scope without a path, asked for when needed.
        let (ahead, answers, _, report) = run(10, json!({"asset_auth":"studio","asset_scope":"place"}), &[201, 205]);
        assert!(ahead.is_empty());
        assert_eq!(answers, [Ok(size), Ok(size)]);
        assert_eq!((&report["asset_access"]["scope"], &report["asset_scope"]["static"]), (&json!("place"), &json!(72)));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_refused_asset_is_asked_once_more_in_the_place_the_host_vouches_for() {
        const PLACE: u64 = 987_654_321;
        let root = workspace();
        let sent = Mutex::new(Vec::new());
        let run = |place: Option<u64>| -> (Vec<Checked<Vec<u8>>>, Value) {
            held(&sent).clear();
            let grant = |id: u64, place: Option<u64>| -> Checked<String> {
                held(&sent).push((id, place));
                match (id, place) {
                    // 1 belongs to the group that owns the experience. 2 says so in the body of its answer.
                    (1, None) => Err(DENIED),
                    (2, None) => Ok(json!({"errors":[{"code":403,"message":"discard-me"}]}).to_string()),
                    // 3 is not this account's to read, in any place.
                    (3, _) => Err(DENIED),
                    // Only the place the host named is ever sent.
                    (_, Some(other)) if other != PLACE => unreachable!(),
                    _ => Ok(reply()),
                }
            };
            // Roblox says this account edits the experience of the place.
            let source = Placed { grant, edits: Ok(Some(55)), asked: AtomicUsize::new(0) };
            let mut request = json!({"asset_auth":"studio"});
            if let Some(place) = place {
                request["asset_place_id"] = json!(place);
            }
            let options = options_of(request);
            let store = cache::Cache::new(&root.join("one.rbxl"), 7, options.place).unwrap();
            let broker = Broker::new(source, store, Scope { assets: sounds(1..=4), ..Default::default() }, None).with(&options, true);
            let answers = (1..=4).map(|id| broker.deliver(id)).collect();
            (answers, reported(&broker.finish(true).unwrap()))
        };
        let (answers, report) = run(Some(PLACE));
        assert_eq!(answers, [Ok(SOUND.to_vec()), Ok(SOUND.to_vec()), Err(DENIED), Ok(SOUND.to_vec())]);
        // The place is named only after a refusal, and once.
        assert_eq!(*held(&sent), [(1, None), (1, Some(PLACE)), (2, None), (2, Some(PLACE)), (3, None), (3, Some(PLACE)), (4, None)]);
        assert_eq!(report["asset_report"]["place_context"], json!({"asked":3,"authorized":2}));
        assert_eq!(report["asset_failures"], json!([{"id":3,"reason":"http_403"}]));
        assert!(!report.to_string().contains("discard-me") && !report.to_string().contains(&PLACE.to_string()));
        // A place the host does not vouch for is never named: the refusal stands.
        let (answers, report) = run(None);
        assert_eq!(answers, [Err(DENIED), Err(DENIED), Err(DENIED), Ok(SOUND.to_vec())]);
        assert_eq!(*held(&sent), [(1, None), (2, None), (3, None), (4, None)]);
        assert_eq!(report["asset_report"]["place_context"], json!({"asked":0,"authorized":0}));
        assert_eq!(report["asset_access"]["reasons"]["http_403"]["count"], 3);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_place_is_named_only_once_roblox_confirms_it_and_a_refusal_there_is_final() {
        const PLACE: u64 = 987_654_321;
        let root = workspace();
        let sent = Mutex::new(Vec::new());
        // The engine asks for 1, for 2 twice, then for 1 again. 2 is refused in the place too.
        let run = |file: &str, edits: Checked<Option<u64>>| -> (Vec<Checked<Vec<u8>>>, usize, Value) {
            held(&sent).clear();
            let grant = |id: u64, place: Option<u64>| -> Checked<String> {
                held(&sent).push((id, place));
                if place.is_none() || id == 2 { Err(DENIED) } else { Ok(reply()) }
            };
            let source = Placed { grant, edits, asked: AtomicUsize::new(0) };
            let options = options_of(json!({"asset_auth":"studio","asset_place_id":PLACE}));
            let store = cache::Cache::new(&root.join(file), 7, options.place).unwrap();
            let broker = Broker::new(source, store, Scope { assets: sounds(1..=2), ..Default::default() }, None).with(&options, true);
            let answers = [1, 2, 2, 1].map(|id| broker.deliver(id)).to_vec();
            let confirmations = broker.source.asked.load(Ordering::SeqCst);
            (answers, confirmations, reported(&broker.finish(true).unwrap()))
        };
        let refused = || -> Vec<Checked<Vec<u8>>> { vec![Err(DENIED); 4] };
        let (answers, confirmations, report) = run("one.rbxl", Ok(Some(55)));
        assert_eq!(answers, [Ok(SOUND.to_vec()), Err(DENIED), Err(DENIED), Ok(SOUND.to_vec())]);
        // One confirmation serves the whole run, and what the place refused is not asked for again.
        assert_eq!(confirmations, 1);
        assert_eq!(*held(&sent), [(1, None), (1, Some(PLACE)), (2, None), (2, Some(PLACE))]);
        assert_eq!(report["asset_report"]["place_context"], json!({"asked":2,"authorized":1}));
        assert_eq!(report["asset_failures"], json!([{"id":2,"reason":"http_403"}]));
        assert!(!report.to_string().contains(&PLACE.to_string()));
        // Roblox says the account does not edit that experience: the place is never named.
        let (answers, confirmations, report) = run("two.rbxl", Ok(None));
        assert_eq!((answers, confirmations), (refused(), 1));
        assert_eq!(*held(&sent), [(1, None), (2, None)]);
        assert_eq!(report["asset_report"]["place_context"], json!({"asked":0,"authorized":0}));
        // No answer is not a confirmation. It is asked a few times, then no more.
        let (answers, confirmations, report) = run("three.rbxl", Err(UNSURE));
        assert_eq!((answers, confirmations), (refused(), 3));
        assert!(held(&sent).iter().all(|&(_, place)| place.is_none()));
        assert_eq!(report["asset_access"]["reasons"]["http_403"]["count"], 2);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn an_unanswered_account_check_is_asked_again_and_never_loses_the_report() {
        let root = workspace();
        let file = root.join("one.rbxl");
        let checks = AtomicUsize::new(0);
        // The check answers from its `answers`-th question on.
        let run = |answers: usize, denied: bool| -> (Checked<Vec<u8>>, Option<&'static str>, Checked<()>, Value, usize) {
            checks.store(0, Ordering::SeqCst);
            let source = Fake {
                check: |verify: bool| -> Checked<()> {
                    if verify && checks.fetch_add(1, Ordering::SeqCst) + 1 < answers { Err(UNSURE) } else { Ok(()) }
                },
                grant: |_: u64| -> Checked<String> { if denied { Err(DENIED) } else { Ok(reply()) } },
                content: sound,
            };
            let broker = open(source, &file, 7, assets(), false, soon());
            let bytes = broker.deliver(12);
            let fatal = broker.fatal();
            let end = broker.confirm();
            (bytes, fatal, end, reported(&broker.access(true)), checks.load(Ordering::SeqCst))
        };
        // The connection drops for two questions and comes back: the Play ends well.
        let (bytes, _, end, report, asked) = run(3, false);
        assert_eq!((bytes, end, asked), (Ok(SOUND.to_vec()), Ok(()), 3));
        assert_eq!(report["asset_access"]["authorized"], 1);
        // It never comes back: the end is the error the host knows, after a few questions, and
        // what the Play asked is still there to report.
        let (bytes, _, end, report, asked) = run(usize::MAX, false);
        assert_eq!((bytes, end, asked), (Ok(SOUND.to_vec()), Err(UNVERIFIED), 4));
        assert_eq!((&report["asset_auth"], &report["asset_access"]["authorized"], &report["asset_scope"]["mode"]),
            (&json!("studio"), &json!(1), &json!("on_demand")));
        assert!(report["asset_report"].is_object());
        // A denial that cannot be checked stays the asset's own: it does not end the request.
        let (bytes, fatal, end, _, _) = run(usize::MAX, true);
        assert_eq!((bytes, fatal, end), (Err(DENIED), None, Err(UNVERIFIED)));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn warm_grants_are_reused_only_within_the_play_that_requested_them() {
        let root = workspace();
        let (grants, downloads) = (AtomicUsize::new(0), AtomicUsize::new(0));
        let source = || counting(&grants, &downloads);
        let counted = || (grants.load(Ordering::SeqCst), downloads.load(Ordering::SeqCst));
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        // 1 to 3 are under the paths. 4 to 6 are fetched when the engine needs them.
        let broker = Broker::new(source(), store, tiered(6, 3), None);
        broker.warm(Duration::from_secs(60));
        assert_eq!(counted(), (3, 2));
        assert_eq!(broker.state(2), Some("http_404"));
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        assert_eq!(broker.deliver(4).unwrap(), SOUND);
        assert_eq!(counted(), (4, 3));
        let access = broker.finish(true).unwrap();
        // Stored ahead by this request, so a download and not a hit.
        assert_eq!((access.total, access.failed, access.hits, access.bytes, access.read), (4, 1, 0, 3 * SOUND.len(), SOUND.len()));
        assert_eq!((access.shares[0].asked, access.shares[0].loaded, access.shares[2].asked), (3, 2, 1));
        drop(broker);
        // `all` stores the rest too, after the chosen. Without a cache nothing is fetched ahead.
        let mut everything = Broker::new(source(), cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap(), tiered(6, 3), None);
        everything.rest = Rest::All;
        everything.warm(Duration::from_secs(60));
        assert_eq!(counted(), (4 + 6, 3 + 2));
        drop(everything);
        let loose = Broker::new(source(), cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap().with(cache::Policy::Off), tiered(6, 3), None);
        loose.warm(Duration::from_secs(60));
        assert_eq!(counted(), (10, 5));
        // A time limit that is over leaves the chosen for when the engine asks.
        let late = Broker::new(source(), cache::Cache::new(&root.join("one.rbxl"), 8, None).unwrap(), tiered(6, 3), None);
        late.warm(Duration::ZERO);
        assert_eq!((counted(), late.state(1)), ((10, 5), Some("time_limit")));
        assert_eq!(late.deliver(1).unwrap(), SOUND);
        assert_eq!(late.state(1), None);
        drop((loose, late));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn concurrent_deliveries_use_one_grant_and_one_copy_in_a_run() {
        let root = workspace();
        let (grants, downloads) = (AtomicUsize::new(0), AtomicUsize::new(0));
        let broker = open(counting(&grants, &downloads), &root.join("one.rbxl"), 7, assets(), false, soon());
        let ready = std::sync::Barrier::new(5);
        std::thread::scope(|threads| {
            for _ in 0..5 {
                threads.spawn(|| {
                    ready.wait();
                    assert_eq!(broker.deliver(12).unwrap(), SOUND);
                });
            }
        });
        assert_eq!((grants.load(Ordering::Relaxed), downloads.load(Ordering::Relaxed)), (1, 1));
        let access = broker.finish(true).unwrap();
        assert_eq!(access.grants, [1, 4, 0]);
        assert_eq!((access.total, access.bytes, access.read), (1, SOUND.len(), 4 * SOUND.len()));
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn rotating_warm_work_keeps_the_priority_order() {
        let root = workspace();
        let source = Fake { check: signed_in, grant: granted, content: offline };
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        let broker = Broker::new(source, store, tiered(32, 16), None);
        let order = |pid| broker.warm_order((1..=32).rev().collect(), pid);
        let mut ids = order(4);
        assert_ne!(ids, order(8));
        assert!(ids[..16].iter().all(|id| *id <= 16));
        ids.sort();
        assert_eq!(ids, (1..=32).collect::<Vec<_>>());
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn damaged_warm_content_requires_a_new_grant_and_cannot_bypass_a_refusal() {
        let root = workspace();
        let grants = AtomicUsize::new(0);
        let source = Fake {
            check: signed_in,
            grant: |_: u64| if grants.fetch_add(1, Ordering::Relaxed) == 0 { Ok(reply()) } else { Err(DENIED) },
            content: sound,
        };
        let broker = open(source, &root.join("one.rbxl"), 7, assets(), false, soon());
        assert_eq!(broker.deliver(12).unwrap(), SOUND);
        let entries = fs::read_dir(root.join(".studio-workflow/private-play-assets-v2")).unwrap();
        let slot = entries.flatten().map(|entry| entry.path())
            .find(|p| p.extension().is_some_and(|kind| kind == "bin")).unwrap();
        fs::write(slot, b"damaged").unwrap();
        assert_eq!(broker.deliver(12), Err(DENIED));
        assert_eq!(grants.load(Ordering::Relaxed), 2);
        assert!(held(&broker.grants.ready).is_empty());
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_lost_account_invalidates_the_ready_grants() {
        let root = workspace();
        let source = Fake {
            check: |verify: bool| if verify { Err(REVOKED) } else { Ok(()) },
            grant: granted,
            content: sound,
        };
        let broker = open(source, &root.join("one.rbxl"), 7, assets(), false, soon());
        assert_eq!(broker.deliver(12).unwrap(), SOUND);
        assert_eq!(broker.confirm(), Err(REVOKED));
        assert!(held(&broker.grants.ready).is_empty());
        assert_eq!(broker.deliver(12), Err(REVOKED));
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_capture_learns_why_an_image_is_missing_and_puts_what_it_shows_first() {
        let root = workspace();
        let source = Fake {
            check: signed_in,
            grant: |id: u64| -> Checked<String> { if id == 2 { Err(DENIED) } else { Ok(reply()) } },
            content: sound,
        };
        let options = options_of(json!({"asset_auth":"studio","asset_paths":["A"],"asset_rest":"skip"}));
        let store = cache::Cache::new(&root.join("one.rbxl"), 7, None).unwrap();
        let broker = Broker::new(source, store, tiered(4, 2), None).with(&options, true);
        assert_eq!((broker.state(1), broker.state(3), broker.state(9)), (None, Some("not_selected"), Some("outside")));
        // Asking why costs nothing and records nothing.
        assert!(held(&broker.skipped).is_empty() && held(&broker.outside).is_empty());
        {
            let _flight = Flight::new(&broker.flying, 1);
            let _again = Flight::new(&broker.flying, 1);
            assert_eq!(broker.state(1), Some("pending"));
        }
        assert_eq!(broker.state(1), None);
        assert_eq!(broker.deliver(1).unwrap(), SOUND);
        assert_eq!(broker.deliver(2), Err(DENIED));
        assert_eq!((broker.state(1), broker.state(2)), (None, Some("http_403")));
        // Showing an id grants nothing: one the request left out stays out, and none enters the scope.
        Deliver::prefer(&broker, &[3, 9]);
        assert_eq!((broker.deliver(3), broker.deliver(9)), (Err(NOT_SELECTED), Err(OUTSIDE)));
        assert_eq!(*held(&broker.shown), BTreeSet::from([3]));
        drop(broker);

        let lazy = open(Fake { check: signed_in, grant: granted, content: sound }, &root.join("one.rbxl"), 8, sounds(1..=2), false, soon());
        assert!(!Deliver::urgent(&lazy, 1));
        Deliver::prefer(&lazy, &[1]);
        assert!(Deliver::urgent(&lazy, 1) && !Deliver::urgent(&lazy, 2));
        assert_eq!(lazy.deliver(1).unwrap(), SOUND);
        assert_eq!(lazy.access(true).shares[1].loaded, 1);
        *held(&lazy.fatal) = Some(REVOKED);
        assert_eq!((lazy.state(1), lazy.state(2)), (None, Some("http_401")));
        drop(lazy);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_timed_out_urgent_turn_releases_its_priority() {
        let gate = Gate::new(1);
        let busy = gate.enter(false);
        assert!(gate.acquire(true, Some(Instant::now())).is_none());
        assert_eq!(*held(&gate.state), (0, 0));
        drop(busy);
        assert_eq!(*held(&gate.state), (1, 0));
    }

    #[test]
    fn an_urgent_caller_takes_the_next_turn() {
        let gate = Gate::new(1);
        let order = Mutex::new(Vec::new());
        let waiting = |urgent: usize| {
            while held(&gate.state).1 != urgent {
                std::thread::sleep(Duration::from_millis(2));
            }
        };
        std::thread::scope(|threads| {
            let turn = gate.enter(false);
            threads.spawn(|| {
                let _turn = gate.enter(false);
                held(&order).push("lazy");
            });
            std::thread::sleep(Duration::from_millis(60));
            threads.spawn(|| {
                let _turn = gate.enter(true);
                held(&order).push("urgent");
            });
            waiting(1);
            drop(turn);
        });
        assert_eq!(*held(&order), ["urgent", "lazy"]);
        assert_eq!(*held(&gate.state), (1, 0));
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
            assets: broker.clone(), token: blake3::hash(secret.as_bytes()),
            turns: Gate::new(2), closed: AtomicBool::new(false),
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
        assert!(channel.assets.refusal(3).is_none() && channel.assets.refusal(4) == Some(OUTSIDE));
        let access = broker.finish(true).unwrap();
        assert_eq!((access.total, access.failed, access.outside, access.on_demand), (3, 2, 1, true));
        // The id out of the scope is listed with the failed ones, by its own reason.
        assert_eq!(reported(&access)["asset_failures"], json!([
            {"id":2,"reason":"http_404"}, {"id":3,"reason":"http_429"}, {"id":4,"reason":"outside"},
        ]));
        // The engine asks again after 401, 429 and 503, and keeps any other answer for the run.
        for (error, code) in [(EXPIRED, 401), (DENIED, 403), (UNAVAILABLE, 404), (TIMEOUT, 503), (BYTE_LIMIT, 413), (SPENT, 413), (KEPT, 413), (INVALID, 422),
            (EMPTY, 422), (REDIRECT, 422), (LIMITED, 429), (NETWORK, 503), (SLOW, 503), (cache::BUSY, 503), (OUTSIDE, 403),
            (NOT_SELECTED, 403), (REVOKED, 403), (CHANGED, 403)] {
            assert_eq!(http_code(error), code);
        }
        drop(channel);
        drop(broker);
        fs::remove_dir_all(root).unwrap();
    }
}
