//! Headless Play test of a place file on kiu-engine, without Roblox Studio.
//!
//! usage: play_test < request.json
//! request: {"file": "place.rbxl", "seconds": 10 (of game time), "probe": "Luau", "probe_target": "server"|"client",
//!           "allow_http": false, "strict_apis": false, "limit": 30, "profile_dir": "...", "reset_profile": false,
//!           "user": "name" | 123, "local_scripts": "folder of script files played over the place's"}
//!          plus the fields of a scripted run (`play::FIELDS`) and optional "perf".
//!          True or an options object selects scripted Play. False keeps the original clock.
//!          Or only {"replication_v1": {"file": "place.rbxl", "replication": {"mode": "isolated",
//!          "clients": 1..8, "latency_frames": 0..120}, "steps": [...]}}: see `play::replication`.
//! output: one JSON object on stdout (see `play`), or {"error": "..."} with exit code 1.
//!
//! DataStores, MemoryStores and MessagingService are always local, the place is never linked to its
//! universe, HTTP is off unless allow_http (then public addresses only), and nothing is saved or
//! published. Each run is its own process with its own temp folder, so runs can overlap.

#[path = "../engine.rs"]
mod engine;
#[path = "../overlay.rs"]
mod overlay;
#[path = "../paths.rs"]
mod paths;
#[path = "../play.rs"]
mod play;
use play::api_diagnostics;

use kiu_core::{Doc, Model, Variant, io};
use kiu_engine::{Engine, PlayOptions, RunTarget, Shared};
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
        let copied = if entry.file_type()?.is_dir() { copy_folder(&path, &target) } else { std::fs::copy(&path, target).map(|_| ()) };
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
            if reset {
                let _ = std::fs::remove_dir_all(&data);
                let _ = std::fs::remove_file(dir.join("identity.json"));
            }
            std::fs::create_dir_all(&data).map_err(|e| e.to_string())?;
            Ok(Profile { dir: dir.to_path_buf(), data, mode: "write", reset, _lock: Some(lock) })
        }
        Err(_) => {
            let copy = temp.join("profile-snapshot");
            if data.is_dir() && !reset {
                copy_folder(&data, &copy).map_err(|e| format!("cannot copy the profile: {e}"))?;
            }
            std::fs::create_dir_all(&copy).map_err(|e| e.to_string())?;
            Ok(Profile { dir: dir.to_path_buf(), data: copy, mode: "snapshot", reset, _lock: None })
        }
    }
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

// entries are {store, scope, key, value, user_ids, metadata}
fn seed_stores(datastores: &Path, seed: &Value) -> Result<Vec<Value>, String> {
    let Some(entries) = seed.as_array() else { return Ok(Vec::new()) };
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_millis() as i64).unwrap_or(0);
    let mut report = Vec::new();
    for entry in entries {
        let (Some(store), Some(key)) = (entry["store"].as_str(), entry["key"].as_str()) else {
            return Err("each seed entry needs store and key".into());
        };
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

fn public_json(request: ureq::RequestBuilder<ureq::typestate::WithoutBody>) -> Option<Value> {
    let text = request.header("Accept", "application/json").call().ok()?.body_mut().read_to_string().ok()?;
    serde_json::from_str(&text).ok()
}

// public, unauthenticated users API; a UserId <= 0 is a local test player
fn resolve_user(user: &Value) -> Result<Identity, String> {
    let id = user.as_i64().or_else(|| user.as_str().and_then(|s| s.trim().parse().ok()));
    if let Some(id) = id {
        if id <= 0 {
            return Ok(Identity { name: format!("Player{}", -id.max(-99)), user_id: id, source: "user" });
        }
        let name = public_json(ureq::get(format!("https://users.roblox.com/v1/users/{id}"))).and_then(|v| v["name"].as_str().map(str::to_string));
        return Ok(Identity { name: name.unwrap_or_else(|| format!("User{id}")), user_id: id, source: "user" });
    }
    let name = user.as_str().map(str::trim).filter(|s| !s.is_empty()).ok_or("user is a Roblox username or UserId")?;
    let body = json!({ "usernames": [name], "excludeBannedUsers": false }).to_string();
    let found = ureq::post("https://users.roblox.com/v1/usernames/users")
        .header("Content-Type", "application/json")
        .header("Accept", "application/json")
        .send(body)
        .ok()
        .and_then(|mut r| r.body_mut().read_to_string().ok())
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v["data"].get(0).cloned())
        .ok_or_else(|| format!("no Roblox user named {name:?} (or the users API is unreachable); pass the UserId instead"))?;
    Ok(Identity { name: found["name"].as_str().unwrap_or(name).to_string(), user_id: found["id"].as_i64().ok_or("the users API returned no id")?, source: "user" })
}

fn default_identity() -> Identity {
    Identity { name: "Player1".into(), user_id: -1, source: "default" }
}

// Saves are keyed by UserId, so a profile belongs to its first player (or the Studio sign-in),
// kept in identity.json. Another UserId is refused until reset_profile.
fn identity(request: &Value, profile: Option<&Profile>) -> Result<Identity, String> {
    let saved = profile.and_then(|p| {
        let saved = serde_json::from_str::<Value>(&std::fs::read_to_string(p.dir.join("identity.json")).ok()?).ok()?;
        Some(Identity { name: saved["name"].as_str()?.to_string(), user_id: saved["user_id"].as_i64()?, source: "profile" })
    });
    let remember = |me: &Identity| {
        if let Some(p) = profile.filter(|p| p.mode == "write") {
            let _ = std::fs::write(p.dir.join("identity.json"), json!({ "name": me.name, "user_id": me.user_id }).to_string());
        }
    };
    if !request["user"].is_null() {
        let me = resolve_user(&request["user"])?;
        match &saved {
            Some(owner) if owner.user_id != me.user_id => {
                return Err(format!(
                    "this profile belongs to {} ({}): use another profile for {} ({}) or pass reset_profile",
                    owner.name, owner.user_id, me.name, me.user_id
                ));
            }
            Some(_) => {}
            None => remember(&me),
        }
        return Ok(me);
    }
    let Some(profile) = profile else { return Ok(default_identity()) };
    if let Some(saved) = saved {
        return Ok(saved);
    }
    // Studio's own Play uses the signed-in account; only its name and id are read
    match kiu_avatar::identity() {
        Ok(me) => {
            let me = Identity { name: me.name, user_id: me.user_id, source: "studio sign-in" };
            if profile.mode == "write" {
                remember(&me);
            }
            Ok(me)
        }
        Err(_) => Ok(default_identity()),
    }
}

// `players` is a count (2) or a list including player 1 (["Builderman", 156, null]; null is a
// local test player). Returns players 2 and up.
fn other_players(request: &Value, first: &Identity) -> Result<Vec<Identity>, String> {
    let local = |number: usize| Identity { name: format!("Player{number}"), user_id: -(number as i64), source: "default" };
    let help = format!("players is how many play (2 to {}) or who they are, the first included ([\"Builderman\", 156, null])", play::MAX_PLAYERS);
    let others = match &request["players"] {
        Value::Null => Vec::new(),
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

fn play(request: &Value, temp: &Path) -> Result<Value, String> {
    if !kiu_engine::online::local_stores_forced() {
        return Err("local DataStores are not forced; refusing to play".into());
    }
    if play::replication::wanted(request) {
        return play::replication::run(request, temp);
    }
    let file = PathBuf::from(request["file"].as_str().ok_or("file is required")?);
    if !file.is_file() {
        return Err(format!("no place file {}", file.display()));
    }
    let scripted = play::wanted(request);
    let strict_apis = api_diagnostics::enabled(request)?;
    if scripted {
        // validate before the profile is opened, reset or seeded
        let count = match &request["players"] {
            Value::Array(users) => users.len(),
            other => other.as_u64().unwrap_or(1) as usize,
        };
        play::Plan::parse(request, count.clamp(1, play::MAX_PLAYERS))?;
    }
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

    let profile = match request["profile_dir"].as_str() {
        Some(dir) => Some(open_profile(Path::new(dir), request["reset_profile"].as_bool() == Some(true), temp)?),
        None => None,
    };
    let mut request = request.clone();
    if request["user"].is_null() && !request["players"][0].is_null() {
        request["user"] = request["players"][0].clone();
    }
    let request = &request;
    let player = identity(request, profile.as_ref())?;
    let others = if scripted { other_players(request, &player)? } else { Vec::new() };
    let data_dir = profile.as_ref().map(|p| p.data.clone()).unwrap_or_else(|| temp.join("data"));
    let datastores = data_dir.join("datastores");
    let seeded = seed_stores(&datastores, &request["seed"])?;

    // a multi-device run loads the place once per device; the overlay report is the same each time
    let overlaid = OnceLock::new();
    let load = || -> Result<Doc, String> {
        let dom = io::load_place(&file).map_err(|e| format!("cannot read {}: {e:#}", file.display()))?;
        let mut doc = Doc::new(dom);
        doc.record_history = false;
        if let Some(folder) = &local_scripts {
            let applied = overlay::apply(&mut doc, folder)?;
            let _ = overlaid.set(applied.report());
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
    if scripted {
        let mut players = vec![play::Player { name: player.name.clone(), user_id: player.user_id }];
        players.extend(others.iter().map(|other| play::Player { name: other.name.clone(), user_id: other.user_id }));
        let stage = play::Stage {
            data_dir: data_dir.clone(),
            temp: temp.to_path_buf(),
            players,
            allow_http,
        };
        let mut result = play::scripted(request, &load, &stage)?;
        if let Some(applied) = overlaid.get() {
            result["local_scripts"] = applied.clone();
        }
        if request["report"] == "full" {
            result["file"] = json!(file);
            result["player"] = json!({ "name": player.name, "user_id": player.user_id, "from": player.source });
            result["datastores"] = json!({ "mode": "local", "folder": datastores });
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
    let shared = Shared::new(Model::new(load()?, None));
    {
        let mut settings = shared.settings.lock();
        settings.data_dir = data_dir.clone();
        settings.script_timeout = 10.0;
        settings.player_name = player.name.clone();
        settings.user_id = player.user_id;
    }
    let engine = Engine::start(shared.clone());
    let started = Instant::now();
    engine.play_with(PlayOptions { local_data: true, datastore_dir: Some(datastores.clone()), ..Default::default() })?;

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
    let _ = engine.stop();
    let mut snapshot = kiu_engine::gaps::snapshot(&shared);

    // Include replies and sandbox failures that arrived between the last poll and stop.
    finished = finished.or(log.poll(&shared, &player.name, wrapped.as_ref()));
    let kicked = log.plain_kicks();
    let ok = kicked.is_empty() && !log.incomplete();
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
        "datastores": { "mode": "local", "folder": datastores },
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
    if let Some(diagnostics) = diagnostics {
        api_diagnostics::attach(&mut result, diagnostics);
    }
    Ok(result)
}

fn main() {
    let temp = std::env::temp_dir().join(format!("studioworkflow-play-{}-{}", std::process::id(), Instant::now().elapsed().as_nanos() ^ std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0)));
    let _ = std::fs::create_dir_all(temp.join("support"));
    // set before any engine code runs; the engine reads these once, on first use
    unsafe {
        std::env::set_var("KIU_LOCAL_STORES", "1");
        std::env::remove_var("KIU_REAL_STORES");
        std::env::remove_var("KIUSTUDIO_GAPS");
        std::env::set_var("KIUSTUDIO_SUPPORT_DIR", temp.join("support"));
    }
    let mut input = String::new();
    let result = match std::io::stdin().read_to_string(&mut input).map_err(|e| e.to_string()).and_then(|_| serde_json::from_str::<Value>(&input).map_err(|e| format!("invalid request: {e}"))) {
        Ok(request) if play::replication::wanted(&request) => {
            unsafe { play::replication::go_offline() };
            play(&request, &temp)
        },
        Ok(request) => {
            if let Some(parent) = request["capture_dir"].as_str().and_then(|p| Path::new(p).parent()) {
                // The stores and layered clothing must see the same cache. Saves use data_dir under temp.
                unsafe { std::env::set_var("KIUSTUDIO_SUPPORT_DIR", parent.join("assets")) };
            }
            if request["profile_dir"].is_null() {
                kiu_mesh::use_account_cache(0);
            }
            play(&request, &temp)
        },
        Err(error) => Err(error),
    };
    let (code, value) = match result {
        Ok(value) => (0, value),
        Err(error) => (1, json!({ "error": error })),
    };
    let mut stdout = std::io::stdout();
    let _ = writeln!(stdout, "{value}");
    let _ = stdout.flush();
    let _ = std::fs::remove_dir_all(&temp);
    // engine threads are never joined; exit here
    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;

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
