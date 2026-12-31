//! Headless Play test of a place file on kiu-engine, without Roblox Studio.
//!
//! usage: play_test [--seed-assets] [--asset-auth studio] < request.json
//!        play_test --serve (one guest request per line, offline checks in a separate process)
//!        play_test --asset-auth studio --serve (one workspace and one verified account)
//! request: {"file": "place.rbxl", "seconds": 10 (of game time), "probe": "Luau", "probe_target": "server"|"client",
//!           "allow_http": false, "strict_apis": false, "limit": 30, "profile_dir": "...", "reset_profile": false,
//!           "user": "name" | 123, "asset_auth": "studio", "local_scripts": "folder of script files played over the place's",
//!           "asset_limit": 1..16384 and "asset_place_id": the host's own id of the saved place (both with asset_auth),
//!           "reset_failed_assets": false}
//!          plus the fields of a scripted run (`play::FIELDS`) and optional "perf".
//!          With asset_auth: "asset_paths": ["StarterGui/Hud", ...] (1..128 instance paths, split at `.` or at `/`:
//!          their assets, and the ids their properties, attributes and scripts write out, are fetched first),
//!          "asset_rest": "lazy" | "skip" | "all" (what the paths do not reach), "asset_bytes": 1..2147483648 downloaded,
//!          "asset_timeout": 1..900 s, "asset_cache": "use" | "refresh" | "off", "asset_scope": "saved_static" | "place"
//!          (place also reads the text of every script), "follow_requires": 0 | 1 (the modules the scripts of the
//!          paths require by a written path) and "preload_ui": false (the images of the interface, fetched ahead).
//!          --seed-assets takes only "file", "asset_auth", "asset_limit", "asset_place_id", "reset_failed_assets",
//!          those options and "ids": [positive ids], which choose among the assets the place names.
//!          True or an options object selects scripted Play. False keeps the original clock.
//!          Or only {"replication_v1": {"file": "place.rbxl", "replication": {"mode": "isolated",
//!          "clients": 1..8, "latency_frames": 0..120}, "steps": [...]}}: see `play::replication`.
//! output: one JSON object on stdout (see `play`), or {"error": "..."} with exit code 1. A Play whose last check
//!         of the Studio account fails keeps its report, with "ok": false and "error", and exit code 1.
//!
//! DataStores, MemoryStores and MessagingService are always local, the place is never linked to its
//! universe, HTTP is off unless allow_http (then public addresses only), and nothing is saved or
//! published. Each run has its own temp folder, DataModel and engine session.

mod asset_auth;
pub mod engine;
pub mod overlay;
pub mod paths;
pub mod play;
mod play_serve;
use play::api_diagnostics;

use kiu_core::{Doc, Variant, io};
use kiu_engine::{Engine, PlayOptions, RunTarget};
use serde_json::{Value, json};
use std::fs::{File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

const PROBE_CHUNK: &str = "probe";

// --- profiles ---

// One run at a time writes a profile (OS lock on `.lock`, freed when the process exits). A parallel
// run plays on a throwaway copy; two sessions of one player would fight over the game's session locks.
struct Profile {
    dir: PathBuf,
    data: PathBuf,
    mode: &'static str,
    reset: bool,
    _lock: Option<File>,
}

fn copy_folder(from: &Path, to: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(to)?;
    for entry in std::fs::read_dir(from)? {
        let entry = entry?;
        let target = to.join(entry.file_name());
        let path = entry.path();
        // the writing run swaps store.json through store.tmp, which can vanish mid-copy
        if path.extension().is_some_and(|e| e == "tmp") {
            continue;
        }
        let kind = entry.file_type()?;
        if kind.is_symlink() || !kind.is_dir() && !kind.is_file() {
            return Err(std::io::Error::other("invalid entry in local profile"));
        }
        let copied = if kind.is_dir() { copy_folder(&path, &target) } else { std::fs::copy(&path, target).map(|_| ()) };
        match copied {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            other => other?,
        }
    }
    Ok(())
}

fn open_profile(dir: &Path, reset: bool, temp: &Path) -> Result<Profile, String> {
    std::fs::create_dir_all(dir).map_err(|e| format!("cannot create the profile folder {}: {e}", dir.display()))?;
    let lock = OpenOptions::new().create(true).truncate(false).write(true).open(dir.join(".lock")).map_err(|e| format!("cannot open the profile lock: {e}"))?;
    let data = dir.join("data");
    match lock.try_lock() {
        Ok(()) => {
            if !reset {
                std::fs::create_dir_all(&data).map_err(|e| e.to_string())?;
            }
            Ok(Profile { dir: dir.to_path_buf(), data, mode: "write", reset, _lock: Some(lock) })
        }
        Err(std::fs::TryLockError::WouldBlock) => {
            let copy = temp.join("profile-snapshot");
            if data.is_dir() && !reset {
                copy_folder(&data, &copy).map_err(|e| format!("cannot copy the profile: {e}"))?;
            }
            std::fs::create_dir_all(&copy).map_err(|e| e.to_string())?;
            Ok(Profile { dir: dir.to_path_buf(), data: copy, mode: "snapshot", reset, _lock: None })
        }
        Err(std::fs::TryLockError::Error(_)) => Err("cannot lock the local profile".into()),
    }
}

fn store_report(datastores: &Path, persist: bool) -> Value {
    if persist {
        json!({ "mode": "local", "folder": datastores })
    } else {
        json!({ "mode": "memory" })
    }
}

#[test]
fn only_a_profile_writer_reports_a_save_folder() {
    let path = Path::new("datastores");
    assert_eq!(store_report(path, false), json!({"mode":"memory"}));
    assert_eq!(store_report(path, true), json!({"mode":"local", "folder":"datastores"}));
}

// --- seed ---

// must match kiu_engine datastore.rs `Stores::path`: <dir>/v2/<hex of "store/scope" in 100-char
// parts>/store.json, guarded by store.lock
fn store_file(datastores: &Path, name: &str) -> PathBuf {
    let hex: String = name.as_bytes().iter().map(|b| format!("{b:02x}")).collect();
    let mut path = datastores.join("v2");
    for part in hex.as_bytes().chunks(100) {
        path.push(std::str::from_utf8(part).expect("hex is ASCII"));
    }
    path.join("store.json")
}

fn seed_keys(entry: &Value) -> Result<(&str, &str), String> {
    entry["store"].as_str().zip(entry["key"].as_str()).ok_or_else(|| "each seed entry needs store and key".into())
}

fn seed_stores(datastores: &Path, seed: &Value) -> Result<Vec<Value>, String> {
    let Some(entries) = seed.as_array() else { return Ok(Vec::new()) };
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_millis() as i64).unwrap_or(0);
    let mut report = Vec::new();
    for entry in entries {
        let (store, key) = seed_keys(entry)?;
        let scope = entry["scope"].as_str().unwrap_or("global");
        let path = store_file(datastores, &format!("{store}/{scope}"));
        std::fs::create_dir_all(path.parent().expect("store file has a folder")).map_err(|e| e.to_string())?;
        let lock = OpenOptions::new().create(true).truncate(false).read(true).write(true).open(path.with_extension("lock")).map_err(|e| e.to_string())?;
        lock.lock().map_err(|e| e.to_string())?;
        let mut file: Value = std::fs::read(&path).ok().and_then(|b| serde_json::from_slice(&b).ok()).unwrap_or_else(|| json!({ "revision": 0, "entries": {} }));
        let revision = file["revision"].as_u64().unwrap_or(0) + 1;
        file["revision"] = json!(revision);
        if !file["entries"].is_object() {
            file["entries"] = json!({});
        }
        let ids = if entry["user_ids"].is_array() { entry["user_ids"].clone() } else { json!([]) };
        let metadata = if entry["metadata"].is_object() { entry["metadata"].clone() } else { json!({}) };
        file["entries"][key] = json!({ "value": entry["value"].clone(),
            "meta": { "version": revision.to_string(), "created": now, "updated": now, "user_ids": ids, "metadata": metadata } });
        let tmp = path.with_extension("tmp");
        std::fs::write(&tmp, serde_json::to_vec(&file).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
        std::fs::rename(&tmp, &path).map_err(|e| e.to_string())?;
        report.push(json!({ "store": store, "scope": scope, "key": key }));
    }
    Ok(report)
}

// --- identity ---

struct Identity {
    name: String,
    user_id: i64,
    source: &'static str,
}

fn user_api() -> ureq::Agent {
    ureq::Agent::config_builder().max_redirects(0).timeout_global(Some(Duration::from_secs(4))).build().into()
}

fn public_json(mut response: ureq::http::Response<ureq::Body>) -> Option<Value> {
    if response.status().as_u16() != 200 {
        return None;
    }
    let bytes = response.body_mut().with_config().limit(16384).read_to_vec().ok()?;
    serde_json::from_slice(&bytes).ok()
}

fn username(name: &str) -> bool {
    (1..=20).contains(&name.len()) && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
        && !name.bytes().all(|b| b.is_ascii_digit())
}

fn simulated_id(user: &Value) -> Option<i64> {
    user.as_i64().or_else(|| {
        let text = user.as_str()?.trim();
        let digits = text.strip_prefix('-').unwrap_or(text);
        if digits.len() > 19 || !digits.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        text.parse().ok()
    })
}

// public, unauthenticated users API; a UserId <= 0 is a local test player
fn resolve_user(user: &Value) -> Result<Identity, String> {
    if let Some(id) = simulated_id(user) {
        if id <= 0 {
            return Ok(Identity { name: format!("Player{}", -id.max(-99)), user_id: id, source: "user" });
        }
        let name = user_api().get(format!("https://users.roblox.com/v1/users/{id}")).call().ok()
            .and_then(public_json).filter(|v| v["id"] == id)
            .and_then(|v| v["name"].as_str().filter(|s| username(s)).map(str::to_string));
        return Ok(Identity { name: name.unwrap_or_else(|| format!("User{id}")), user_id: id, source: "user" });
    }
    let name = user.as_str().map(str::trim).filter(|s| username(s)).ok_or("user is a Roblox username or UserId")?;
    let body = json!({ "usernames": [name], "excludeBannedUsers": false }).to_string();
    let found = user_api().post("https://users.roblox.com/v1/usernames/users")
        .header("Content-Type", "application/json")
        .header("Accept", "application/json")
        .send(body)
        .ok()
        .and_then(public_json)
        .and_then(|v| v["data"].get(0).cloned())
        .filter(|v| v["name"].as_str().is_some_and(|s| s.eq_ignore_ascii_case(name)))
        .ok_or("Roblox username unavailable; pass the UserId instead")?;
    Ok(Identity { name: found["name"].as_str().unwrap_or(name).to_string(), user_id: found["id"].as_i64().filter(|id| *id > 0).ok_or("the users API returned no id")?, source: "user" })
}

fn default_identity() -> Identity {
    Identity { name: "Player1".into(), user_id: -1, source: "default" }
}

// Saves are keyed by UserId, so a profile belongs to its first simulated player,
// kept in identity.json. Another UserId is refused until reset_profile.
fn remember(profile: Option<&Profile>, me: &Identity) -> Result<(), String> {
    if let Some(p) = profile.filter(|p| p.mode == "write") {
        // Hold the original writer lock, but defer deletion until all players have resolved.
        if p.reset {
            let clear = |result: std::io::Result<()>| match result {
                Ok(()) => Ok(()),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
                Err(_) => Err("cannot reset the local profile"),
            };
            clear(std::fs::remove_dir_all(&p.data))?;
            clear(std::fs::remove_file(p.dir.join("identity.json")))?;
            std::fs::create_dir_all(&p.data).map_err(|e| e.to_string())?;
        }
        let tmp = p.dir.join("identity.tmp");
        let bytes = json!({ "name": me.name, "user_id": me.user_id }).to_string();
        let _ = std::fs::remove_file(&tmp);
        File::create_new(&tmp).and_then(|mut f| f.write_all(bytes.as_bytes()))
            .and_then(|_| std::fs::rename(&tmp, p.dir.join("identity.json")))
            .map_err(|_| "cannot save the local profile identity")?;
    }
    Ok(())
}

fn identities(request: &Value, profile: Option<&Profile>) -> Result<(Identity, Vec<Identity>), String> {
    let saved = profile.filter(|p| !p.reset).and_then(|p| {
        let saved = serde_json::from_str::<Value>(&std::fs::read_to_string(p.dir.join("identity.json")).ok()?).ok()?;
        Some(Identity { name: saved["name"].as_str()?.to_string(), user_id: saved["user_id"].as_i64()?, source: "profile" })
    });
    let user = if request["user"].is_null() { &request["players"][0] } else { &request["user"] };
    let new_profile = saved.is_none();
    let first = if user.is_null() {
        saved.unwrap_or_else(default_identity)
    } else {
        let me = resolve_user(user)?;
        if let Some(owner) = saved && owner.user_id != me.user_id {
            return Err(format!(
                "this profile belongs to {} ({}): use another profile for {} ({}) or pass reset_profile",
                owner.name, owner.user_id, me.name, me.user_id
            ));
        }
        me
    };
    let others = other_players(request, &first)?;
    if new_profile {
        remember(profile, &first)?;
    }
    Ok((first, others))
}

// `players` is a count (2) or a list including player 1 (["Builderman", 156, null]; null is a
// local test player). Returns players 2 and up.
fn other_players(request: &Value, first: &Identity) -> Result<Vec<Identity>, String> {
    if request["players"].is_null() {
        return Ok(Vec::new());
    }
    let local = |number: usize| Identity { name: format!("Player{number}"), user_id: -(number as i64), source: "default" };
    let help = format!("players is how many play (2 to {}) or who they are, the first included ([\"Builderman\", 156, null])", play::MAX_PLAYERS);
    let others: Vec<Identity> = match &request["players"] {
        Value::Number(count) => match count.as_u64() {
            Some(count) if (1..=play::MAX_PLAYERS as u64).contains(&count) => (2..=count as usize).map(local).collect(),
            _ => return Err(format!("{help}, not {count}")),
        },
        Value::Array(users) if !users.is_empty() && users.len() <= play::MAX_PLAYERS => {
            if !users[0].is_null() && !request["user"].is_null() && users[0] != request["user"] {
                return Err("the first of players is player 1: leave it null or drop user".into());
            }
            users.iter().enumerate().skip(1).map(|(index, user)| if user.is_null() { Ok(local(index + 1)) } else { resolve_user(user) }).collect::<Result<_, _>>()?
        }
        other => return Err(format!("{help}, not {other}")),
    };
    let mut seen = vec![first.user_id];
    for (index, other) in others.iter().enumerate() {
        if seen.contains(&other.user_id) {
            return Err(format!("player {} is the same user as another player ({} {}): each player needs its own UserId", index + 2, other.name, other.user_id));
        }
        seen.push(other.user_id);
    }
    Ok(others)
}

fn prepare_players(request: &Value, temp: &Path) -> Result<(Option<Profile>, Identity, Vec<Identity>), String> {
    for entry in request["seed"].as_array().into_iter().flatten() {
        seed_keys(entry)?;
    }
    let dir = request["profile_dir"].as_str().map(Path::new);
    let reset = request["reset_profile"] == true;
    let profile = dir.map(|dir| open_profile(dir, reset, temp)).transpose()?;
    let (player, others) = identities(request, profile.as_ref())?;
    Ok((profile, player, others))
}

// --- play ---

fn plain_complete(ok: bool, probe: bool, finished: Option<&engine::Finished>, played: f64, seconds: f64) -> bool {
    if !ok {
        return false;
    }
    if probe {
        matches!(finished, Some(engine::Finished::Returned(_)))
    } else {
        played + 0.05 >= seconds
    }
}

// What the Play produced stays with its report when the last check of the account fails: the
// frames are already written, and the caller needs them to see what went wrong.
fn close_assets(live: &asset_auth::Live, result: &mut Value) {
    if let Err(error) = live.report(result) {
        result["ok"] = json!(false);
        result["error"] = json!(error);
    }
}

fn play(
    request: &Value, temp: &Path, cached: Option<&play_serve::Place>, resources: &mut play_serve::Resources,
) -> Result<Value, String> {
    if !kiu_engine::online::local_stores_forced() {
        return Err("local DataStores are not forced; refusing to play".into());
    }
    if play::replication::wanted(request) {
        return play::replication::run(request, temp);
    }
    let authorized = asset_auth::requested(request)?;
    let reset = asset_auth::reset_requested(request)?;
    for user in std::iter::once(&request["user"]).chain(request["players"].as_array().into_iter().flatten()) {
        if !user.is_null() && simulated_id(user).is_none() && !user.as_str().is_some_and(|s| username(s.trim())) {
            return Err("user is a Roblox username or UserId".into());
        }
    }
    let file = PathBuf::from(request["file"].as_str().ok_or("file is required")?);
    if authorized {
        asset_auth::local_file(&file)?;
    }
    if !file.is_file() {
        return Err(format!("no place file {}", file.display()));
    }
    let strict_apis = api_diagnostics::enabled(request)?;
    let plan = if play::wanted(request) {
        // validate before the profile is opened, reset or seeded
        let count = match &request["players"] {
            Value::Array(users) => users.len(),
            other => other.as_u64().unwrap_or(1) as usize,
        };
        Some(play::Plan::parse(request, count.clamp(1, play::MAX_PLAYERS))?)
    } else { None };
    let seconds = request["seconds"].as_f64().unwrap_or(10.0).clamp(0.5, 300.0);
    let limit = request["limit"].as_u64().unwrap_or(30).clamp(1, 500) as usize;
    let allow_http = request["allow_http"].as_bool() == Some(true);
    let target = match request["probe_target"].as_str().unwrap_or("server") {
        "server" => RunTarget::Server,
        "client" => RunTarget::Client,
        other => return Err(format!("probe_target must be server or client, not {other}")),
    };
    engine::set_network(allow_http);
    let local_scripts = match &request["local_scripts"] {
        Value::Null => None,
        Value::String(folder) if Path::new(folder).is_dir() => Some(PathBuf::from(folder)),
        other => return Err(format!("local_scripts is the folder of the place's script files, and there is no folder {other}")),
    };

    if cached.is_none() && request["capture_dir"].is_string() {
        kiu_render::prewarm_headless();
    }
    let read_file = || {
        io::load_place(&file).map(Doc::new).map_err(|e| {
            if authorized { "cannot read saved place".to_string() } else { format!("cannot read {}: {e:#}", file.display()) }
        })
    };
    let base = if cached.is_none() && request["device"].as_array().is_some_and(|list| list.len() > 1) {
        Some(read_file()?)
    } else {
        None
    };
    let read_doc = || match cached.map(play_serve::Place::saved).or(base.as_ref()) {
        Some(doc) => Ok(engine::scratch_copy(doc)),
        None => read_file(),
    };
    let initial = std::cell::RefCell::new(None);
    let live = if authorized {
        let doc = read_doc()?;
        let live = asset_auth::prepare(&doc, &file, request)?;
        // Before any capture: it asks why an image is missing, and says which ones it shows.
        play::register_asset_callbacks(asset_auth::capture_reason, asset_auth::prioritize_visible);
        play::register_asset_observer(asset_auth::observe);
        initial.replace(Some(doc));
        Some(live)
    } else {
        kiu_mesh::use_account_cache(0);
        None
    };
    // Only a run without an account keeps refusals: the Studio account is asked again every time.
    let forgotten = reset.then(|| if authorized { 0 } else { asset_auth::forget_denials(&kiu_mesh::fetch::cache_root()) });
    let active = if request["mode"] == "check" {
        None
    } else {
        let (account, source) = match &live {
            Some(live) => (live.principal(), Some(live.source())),
            None => (0, None),
        };
        Some(resources.begin(&file, request["asset_place_id"].as_u64(), account, source)?)
    };
    let session = active.as_ref().map(play_serve::Active::session);
    resources.authorize_start()?;
    let assets_failed = || live.as_ref().is_some_and(asset_auth::Live::failed);
    let (profile, player, others) = prepare_players(request, temp)?;
    let persist = profile.as_ref().is_some_and(|profile| profile.mode == "write");
    let data_dir = profile.as_ref().map(|p| p.data.clone()).unwrap_or_else(|| temp.join("data"));
    let datastores = data_dir.join("datastores");
    let seeded = seed_stores(&datastores, &request["seed"])?;

    // Only clone a pristine input. Neither a running DataModel nor its saves can enter the cache.
    let overlaid = OnceLock::new();
    let load = || -> Result<Doc, String> {
        let mut doc = match initial.take() {
            Some(doc) => doc,
            None => {
                let doc = read_doc()?;
                if let Some(live) = &live {
                    live.check_scope(&doc)?;
                }
                doc
            }
        };
        doc.record_history = false;
        if let Some(folder) = &local_scripts {
            let applied = overlay::apply(&mut doc, folder)?;
            let _ = overlaid.set(applied.report());
        } else if let Some(place) = cached {
            place.apply_scripts(&mut doc)?;
        }
        if !allow_http {
            if let Some(http) = doc.service("HttpService") {
                doc.set_prop(http, "HttpEnabled", Some(Variant::Bool(false)));
            }
        }
        Ok(doc)
    };
    let profile_json = profile.as_ref().map(|profile| {
        let mut out = json!({ "folder": profile.dir, "mode": profile.mode, "reset": profile.reset });
        if profile.mode == "snapshot" {
            let mut note = String::from("another play_test is writing this profile: this run used a copy and its saves were discarded");
            if profile.reset {
                note.push_str("; reset_profile applied to the copy only (the profile itself was not reset)");
            }
            if !seeded.is_empty() {
                note.push_str("; the seed went into the copy only");
            }
            out["note"] = json!(note);
        }
        out
    });
    if let Some(plan) = plan {
        let mut players = vec![play::Player { name: player.name.clone(), user_id: player.user_id }];
        players.extend(others.iter().map(|other| play::Player { name: other.name.clone(), user_id: other.user_id }));
        let stage = play::Stage {
            data_dir: data_dir.clone(),
            temp: temp.to_path_buf(),
            players,
            allow_http,
        };
        let mut result = play::scripted_plan(plan, &load, &stage, &assets_failed, session, persist)?;
        drop(active);
        if let Some(live) = &live {
            close_assets(live, &mut result);
        }
        if let Some(count) = forgotten {
            result["asset_failures_reset"] = json!(count);
        }
        if live.is_some() || !request["capture_dir"].is_null() || request["report"] == "full" {
            result["player"] = json!({ "name": player.name, "user_id": player.user_id, "from": player.source });
        }
        if let Some(applied) = overlaid.get() {
            result["local_scripts"] = applied.clone();
        }
        if request["report"] == "full" {
            result["file"] = json!(file);
            result["datastores"] = store_report(&datastores, persist);
            result["http"] = json!(if allow_http { "public internet only" } else { "off" });
            result["seeded"] = json!(seeded);
            if let Some(profile) = &profile_json {
                result["profile"] = profile.clone();
            }
        } else if let Some(note) = profile_json.as_ref().and_then(|p| p.get("note")) {
            result["profile_note"] = note.clone();
        }
        if !others.is_empty() {
            let names: Vec<String> = std::iter::once(&player).chain(&others).enumerate().map(|(index, who)| format!("p{} {} ({})", index + 1, who.name, who.user_id)).collect();
            result["players"] = json!(names);
        }
        return Ok(result);
    }
    let identity = session.as_ref().and_then(|run| run.appearance(&player.name, player.user_id));
    let shared = play::shared(load()?, session.map(|s| &**s.run), false);
    {
        let mut settings = shared.settings.lock();
        settings.data_dir = data_dir.clone();
        settings.script_timeout = 10.0;
        settings.player_name = player.name.clone();
        settings.user_id = player.user_id;
    }
    let seed = play::initial_data(&datastores, !persist)?;
    let engine = Engine::start(shared.clone());
    let started = Instant::now();
    engine.play_with(PlayOptions {
        identity,
        ..play::local_data(datastores.clone(), persist, seed.as_ref())
    })?;

    let wrapped = request["probe"].as_str().filter(|p| !p.trim().is_empty()).map(engine::wrap);
    let first = wrapped.as_ref().map(|w| engine.run(&w.code, target, PROBE_CHUNK, Duration::from_secs(30)));
    // `seconds` is game time. A heavy place can take 10+ real seconds to reach its second frame and
    // a slow frame counts as 0.1 s, so wall-clock timing could end with nothing played. Wall clock only caps.
    let cap = play::plain_real_cap(seconds);
    let deadline = started + Duration::from_secs_f64(cap);
    let mut finished = None;
    let mut log = play::PlayLog::new(limit, true);
    while Instant::now() < deadline && shared.stats.lock().time < seconds {
        finished = log.poll(&shared, &player.name, wrapped.as_ref());
        if finished.is_some() {
            break;
        }
        if let Some(Err(message)) = &first {
            finished = Some(engine::Finished::Failed { message: message.clone(), stack: None });
            break;
        }
        if log.interrupted() {
            break;
        }
        std::thread::park_timeout(Duration::from_millis(40));
    }
    let played = shared.stats.lock().time;
    let real = started.elapsed().as_secs_f64();
    if live.is_some() && Instant::now() < deadline && !log.interrupted() {
        play::observe_runtime(&shared);
    }
    let stopped = engine.stop().is_ok();
    let mut snapshot = kiu_engine::gaps::snapshot(&shared);

    // Include replies and sandbox failures that arrived between the last poll and stop.
    finished = finished.or(log.poll(&shared, &player.name, wrapped.as_ref()));
    let kicked = log.plain_kicks();
    let ok = stopped && kicked.is_empty() && !log.incomplete();
    let (shown, dropped) = log.output();
    let diagnostics = strict_apis.then(|| {
        let complete = plain_complete(ok, wrapped.is_some(), finished.as_ref(), played, seconds);
        api_diagnostics::inspect(&snapshot, None, complete, limit)
    });
    let gaps = engine::limit_gaps(snapshot.get_mut("gaps").map(Value::take).unwrap_or_default(), limit);
    let mut result = json!({
        "ok": ok,
        "file": file,
        "played_seconds": (played * 100.0).round() / 100.0,
        "real_seconds": (real * 10.0).round() / 10.0,
        "player": { "name": player.name, "user_id": player.user_id, "from": player.source },
        "datastores": store_report(&datastores, persist),
        "http": if allow_http { "public internet only" } else { "off" },
        "assets_failed": log.assets,
        "seeded": seeded,
        "problems": log.problems.report(),
        "output": shown,
        "engine_gaps": gaps,
    });
    if let Some(applied) = overlaid.get() {
        result["local_scripts"] = applied.clone();
    }
    if dropped > 0 {
        result["output_dropped"] = json!(dropped);
    }
    if log.refused > 0 {
        result[if allow_http { "http_refused" } else { "http_off" }] = json!(log.refused);
    }
    if finished.is_none() && !log.interrupted() && played + 0.05 < seconds {
        result["stopped"] = json!(format!("the run used its {cap:.0} s of real time after {played:.1} s of the {seconds} s of game time asked: the place is slow to start or to step"));
        result["stop_reason"] = json!("real_time");
    }
    if !kicked.is_empty() {
        result["summary"] = json!(format!("the game kicked {}: {} (on Roblox they are disconnected)", kicked[0]["player"].as_str().unwrap_or("the player"), kicked[0]["message"].as_str().unwrap_or("")));
        result["kicked"] = json!(kicked);
    }
    if let Some(profile) = profile_json {
        result["profile"] = profile;
    }
    if wrapped.is_some() {
        result["probe"] = match finished {
            Some(engine::Finished::Returned(value)) => json!({ "finished": true, "value": value }),
            Some(engine::Finished::Failed { message, stack }) => json!({ "finished": true, "error": engine::error_json(&message, stack, PROBE_CHUNK) }),
            None if log.interrupted() => json!({ "finished": false, "note": "probe result unavailable (incomplete log)" }),
            None => json!({ "finished": false, "note": format!("still running after {played:.1} s of game time") }),
        };
    }
    log.annotate(&mut result);
    if !stopped {
        result["stopped"] = json!("engine did not confirm stop");
        result["stop_reason"] = json!("engine_stopped");
        result[play::FAULT] = json!(play::ENGINE_FAULT);
    }
    play::asset_failures([&log], &mut result);
    let [_, most] = play_serve::held_mb();
    if request["report"] == "full" || most >= play_serve::NEAR_LIMIT_MB {
        result["memory_mb"] = json!(most);
    }
    if !persist {
        play::leave(engine, shared);
    }
    drop(active);
    if let Some(live) = &live {
        close_assets(live, &mut result);
    }
    if let Some(count) = forgotten {
        result["asset_failures_reset"] = json!(count);
    }
    if let Some(diagnostics) = diagnostics {
        api_diagnostics::attach(&mut result, diagnostics);
    }
    Ok(result)
}

fn scratch() -> Result<PathBuf, String> {
    use std::hash::{BuildHasher, RandomState};
    #[cfg_attr(not(unix), allow(unused_mut))]
    let mut builder = std::fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    let root = std::env::temp_dir();
    for _ in 0..8 {
        let nonce = RandomState::new().hash_one(std::process::id());
        let dir = root.join(format!("studioworkflow-play-{}-{nonce:016x}", std::process::id()));
        match builder.create(&dir) {
            Ok(()) => return Ok(dir),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(_) => break,
        }
    }
    Err("cannot reserve a private Play folder".into())
}

fn execute(temp: &Path) -> Result<Value, String> {
    std::fs::create_dir(temp.join("support")).map_err(|_| "cannot create the Play support folder")?;
    // set before any engine code runs; the engine reads these once, on first use
    unsafe {
        std::env::set_var("KIU_LOCAL_STORES", "1");
        std::env::remove_var("KIU_REAL_STORES");
        std::env::remove_var("KIU_PLACE_ID");
        std::env::remove_var("KIU_UNIVERSE_ID");
        std::env::remove_var("KIUSTUDIO_GAPS");
        std::env::set_var("KIUSTUDIO_SUPPORT_DIR", temp.join("support"));
    }
    if std::env::args_os().skip(1).eq([std::ffi::OsString::from("--serve")]) {
        return play_serve::serve();
    }
    if std::env::args_os().skip(1).eq(["--asset-auth", "studio", "--serve"].map(std::ffi::OsString::from)) {
        return play_serve::serve_studio();
    }
    let mut input = String::new();
    std::io::stdin().read_to_string(&mut input).map_err(|_| "invalid Play input")?;
    let mut request: Value = serde_json::from_str(&input).map_err(|e| format!("invalid request: {e}"))?;
    if request.get("private_guest_v1").is_some() {
        if request.as_object().is_none_or(|fields| fields.len() != 1) || std::env::args_os().len() != 1 {
            return Err("invalid private guest request".into());
        }
        request = request["private_guest_v1"].take();
        if request.get("asset_auth").is_some() || request.get("asset_account").is_some() {
            return Err("invalid private guest request".into());
        }
    }
    let mut args = std::env::args_os().skip(1);
    let mut seed = false;
    let mut auth = false;
    let mut account = false;
    let usage = "usage: play_test [--seed-assets] [--asset-auth studio] < request.json";
    while let Some(arg) = args.next() {
        if arg == "--seed-assets" && !seed {
            seed = true;
        } else if arg == "--asset-auth" && !auth && args.next().is_some_and(|v| v == "studio") {
            auth = true;
        } else if arg == "--asset-account" && !account && args.next().is_some_and(|v| v == "studio") {
            account = true;
        } else {
            return Err(usage.into());
        }
    }
    if let Some(alias) = request.as_object_mut().and_then(|m| m.remove("asset_account")) {
        if request.get("asset_auth").is_some_and(|v| v != &alias) {
            return Err("asset_account conflicts with asset_auth".into());
        }
        request["asset_auth"] = alias;
    }
    if auth || account {
        if !request.is_object() || request.get("asset_auth").is_some_and(|v| v != "studio") {
            return Err(usage.into());
        }
        request["asset_auth"] = json!("studio");
    }
    if seed {
        return asset_auth::seed(&request);
    }
    if ["video", "fps", "duration"].iter().any(|&field| request.get(field).is_some()) {
        return Err("video, fps and duration belong inside steps[].capture".into());
    }
    play_serve::validate(&request, false)?;
    if let Some(fields) = request.as_object_mut() {
        fields.remove("force");
    }
    if play::replication::wanted(&request) || request["mode"] == "check" {
        unsafe { play::replication::go_offline() };
    } else if request.get("asset_auth").is_none() {
        unsafe { play_serve::guest_support()? };
    }
    let report = play_serve::run(&request, temp, None, &mut play_serve::Resources::default())?;
    Ok(play_serve::display(&request, report))
}

/// Runs the command-line protocol and exits the process.
pub fn play_main() -> ! {
    let result = scratch().and_then(|temp| {
        let result = execute(&temp);
        let _ = std::fs::remove_dir_all(&temp);
        result
    });
    let (code, value) = match result {
        // A kept report of a Play whose account check failed (`close_assets`).
        Ok(value) if value["asset_auth"] == "studio" && value["error"].is_string() => (1, value),
        Ok(value) => (0, value),
        Err(error) => (1, json!({ "error": error })),
    };
    if code == 0 && std::env::args_os().skip(1).any(|arg| arg == "--serve") {
        std::process::exit(0);
    }
    let mut stdout = std::io::stdout();
    let _ = writeln!(stdout, "{value}");
    let _ = stdout.flush();
    // engine threads are never joined; exit here
    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_player_supplies_the_user_without_overriding_an_explicit_one() {
        let request = json!({"players":[-7,-8]});
        let (first, others) = identities(&request, None).unwrap();
        assert_eq!((first.user_id, first.source), (-7, "user"));
        assert_eq!(others[0].user_id, -8);
        let conflict = json!({"user":-9,"players":[-7,-8]});
        assert!(identities(&conflict, None).is_err());
        assert_eq!(identities(&json!({"players":2}), None).unwrap().0.source, "default");
    }

    #[test]
    fn an_invalid_roster_or_seed_cannot_reset_a_profile() {
        let temp = scratch().unwrap();
        let dir = temp.join("profile");
        let owner = open_profile(&dir, false, &temp).unwrap();
        assert!(identities(&json!({"players":[-4,-4]}), Some(&owner)).is_err());
        assert!(!dir.join("identity.json").exists());
        identities(&json!({"user":-4}), Some(&owner)).unwrap();
        std::fs::write(owner.data.join("save"), "keep").unwrap();
        drop(owner);
        let mut request = json!({"profile_dir":dir,"reset_profile":true,"players":[-1,-1]});
        assert!(prepare_players(&request, &temp).is_err());
        request["players"] = json!([-7,-8]);
        request["seed"] = json!([{"store":"test"}]);
        assert!(prepare_players(&request, &temp).is_err());
        assert_eq!(std::fs::read_to_string(dir.join("data/save")).unwrap(), "keep");
        request["seed"] = Value::Null;
        let (owner, player, _) = prepare_players(&request, &temp).unwrap();
        assert_eq!(player.user_id, -7);
        assert_eq!(owner.as_ref().unwrap().mode, "write");
        assert!(!dir.join("data/save").exists());
        drop(owner);
        let owner = open_profile(&dir, false, &temp).unwrap();
        assert_eq!(identities(&json!({}), Some(&owner)).unwrap().0.user_id, -7);
        drop(owner);
        std::fs::remove_dir_all(temp).unwrap();
    }

    #[test]
    fn five_temp_roots_and_reset_snapshots_keep_the_writer_and_its_player() {
        let dirs = (0..5).map(|_| scratch().unwrap()).collect::<Vec<_>>();
        let profile = dirs[0].join("local");
        let owner = open_profile(&profile, false, &dirs[0]).unwrap();
        let (user, _) = identities(&json!({"user":-7}), Some(&owner)).unwrap();
        assert_eq!(user.user_id, -7);
        std::fs::write(owner.data.join("writer"), "keep").unwrap();
        for dir in &dirs[1..] {
            let copy = open_profile(&profile, true, dir).unwrap();
            assert_eq!(copy.mode, "snapshot");
            assert!(copy.data.starts_with(dir));
            assert!(!copy.data.join("writer").exists());
            let (guest, _) = identities(&json!({"asset_auth":"studio"}), Some(&copy)).unwrap();
            assert_eq!((guest.user_id, guest.source), (-1, "default"));
            File::create_new(copy.data.join("new")).unwrap();
        }
        assert!(!owner.data.join("new").exists());
        assert_eq!(identities(&json!({}), Some(&owner)).unwrap().0.user_id, -7);
        drop(owner);
        for dir in dirs {
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn plain_diagnostics_follow_the_probe_window_or_the_unprobed_duration() {
        let returned = engine::Finished::Returned(Value::Null);
        let failed = engine::Finished::Failed { message: "failed".into(), stack: None };
        let snapshot = json!({"gaps":[], "events_fired":[]});
        for (ok, probe, reply, played, expected) in [
            (true, true, Some(&returned), 0.1, "pass"),
            (false, true, Some(&returned), 0.1, "inconclusive"),
            (true, true, Some(&failed), 0.1, "inconclusive"),
            (true, true, None, 3.0, "inconclusive"),
            (true, false, None, 0.1, "inconclusive"),
            (true, false, None, 3.0, "pass"),
            (false, false, None, 3.0, "inconclusive"),
        ] {
            let complete = plain_complete(ok, probe, reply, played, 3.0);
            assert_eq!(api_diagnostics::inspect(&snapshot, None, complete, 1)["status"], expected);
        }
    }
}
