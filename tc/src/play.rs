//! Scripted headless Play for requests with a field in `FIELDS` or profiling enabled.
//!
//! The Play starts paused and is stepped at a fixed 60 Hz, with the game's clocks on stepped time.
//! Steps act like a player: a click is a real pointer press at the button's screen position (the
//! engine's layout and hit test decide what it hits), a key is a real key event.
//!
//! The Luau helpers run in the game's VMs, keep no global state, and are sent on one line ahead of
//! the caller's code so its line numbers stay right.

#[path = "api_diagnostics.rs"]
pub mod api_diagnostics;
#[path = "perf.rs"]
mod perf;
#[path = "replication/mod.rs"]
pub mod replication;
#[path = "visual.rs"]
mod visual;
#[path = "visual_avatar.rs"]
pub(crate) mod avatar;
#[path = "video.rs"]
mod video;
#[path = "play_pace.rs"]
pub(crate) mod pace;

use crate::engine::{self, Finished};
use kiu_core::{Doc, LogKind, LogLine, Model};
use kiu_engine::Emulation;
use kiu_engine::PlayIdentity;
use kiu_engine::assets::AssetRun;
use kiu_engine::{Engine, PlayOptions, RunTarget, Shared, TouchPhase, UiInput};
use serde_json::{Map, Value, json};
use std::cell::OnceCell;
use std::collections::{BTreeMap, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

const FRAME: f64 = 1.0 / video::HZ as f64;
// frames between output reads (0.1 s)
const CHUNK: u32 = 6;
// game time for handlers and remotes to run before the next action
const SETTLE: f64 = 0.5;
// for scripts, character and GUI to come up before the first step
const WARM_UP: f64 = 0.5;
const STEP_TIMEOUT: f64 = 5.0;
const WAIT_TIMEOUT: f64 = 60.0;
pub const MAX_SECONDS: f64 = 3600.0;
const FREE_SECONDS: f64 = 10.0;
const SCRIPTED_SECONDS: f64 = 300.0;
// callers stop waiting at about a minute, so stay under it
const REAL_SECONDS: f64 = 45.0;
pub const MAX_REAL_SECONDS: f64 = 600.0;
// what a run without its own real_seconds may add while its downloads advance. playtest.py gives the process 180 s more than the run
const DOWNLOAD_SECONDS: f64 = 90.0;
pub const MAX_PLAYERS: usize = 8;
// chunk name for the caller's Luau (run, conditions, watch, probe)
const CHUNK_NAME: &str = "step";
// chunk name for our own lookups, so engine gaps only they touch are not blamed on the game
const HELPER: &str = "play_test";
const REPLY: Duration = Duration::from_secs(60);
// text fit needs the fonts from a Roblox Studio install
const UNMEASURED: &str = "not measured (see not_covered)";

/// Any of these makes a play_test request scripted.
pub const FIELDS: &[&str] = &[
    "mode",
    "steps",
    "watch",
    "report",
    "until",
    "speed",
    "real_seconds",
    "device",
    "players",
];

pub fn wanted(request: &Value) -> bool {
    // Explicit null must reach plan validation before the host opens any saves.
    request.get("perf").is_some_and(|value| value.is_null() || perf::requested(value))
        || FIELDS.iter().any(|field| !request[*field].is_null())
}

/// Real-time cap for a plain run of `seconds` game time: as long again (at least a minute) for
/// startup and slow frames. playtest.py gives the process the same allowance.
pub fn plain_real_cap(seconds: f64) -> f64 {
    seconds + seconds.max(60.0)
}

// --- plan ---

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Side {
    Server,
    Client,
}

#[derive(Clone, Debug)]
enum Wait {
    Seconds(f64),
    Until(StepCode),
}

#[derive(Clone, Debug)]
struct StepCode {
    body: String,
    label: String,
}

impl StepCode {
    fn parse(value: &Value, what: &str) -> Result<Self, String> {
        let body = code_of(value, what)?;
        Ok(Self { body, label: clip(value.as_str().unwrap(), 80) })
    }
}

#[derive(Clone, Debug)]
enum Action {
    Capture(visual::Shot),
    Point([f64; 2]),
    World(String),
    Click(String),
    Prompt(String),
    Fire { remote: String, args: String },
    Key { key: String, hold: f64 },
    Bound { name: String, hold: f64 },
    Text { text: String, into: String },
    Wait(Wait),
    Run(StepCode),
    Layout(String),
}

impl Action {
    fn field(&self) -> &'static str {
        match self {
            Action::Capture(_) => "capture",
            Action::Point(_) => "click",
            Action::World(_) => "click_3d",
            Action::Click(_) => "click",
            Action::Prompt(_) => "prompt",
            Action::Fire { .. } => "fire",
            Action::Key { .. } => "key",
            Action::Bound { .. } => "action",
            Action::Text { .. } => "text",
            Action::Wait(_) => "wait",
            Action::Run(_) => "run",
            Action::Layout(_) => "layout",
        }
    }

    fn label(&self) -> Value {
        match self {
            Action::Capture(_) => json!(true),
            Action::Point(p) => json!(p),
            Action::World(path) => json!(path),
            Action::Click(text) | Action::Prompt(text) => json!(clip(text, 80)),
            Action::Fire { remote, .. } => json!(remote),
            Action::Key { key, .. } => json!(key),
            Action::Bound { name, .. } => json!(name),
            Action::Text { text, .. } => json!(clip(text, 80)),
            Action::Wait(Wait::Seconds(seconds)) => json!(seconds),
            Action::Wait(Wait::Until(code)) | Action::Run(code) => json!(code.label),
            Action::Layout(root) => if root.is_empty() { json!(true) } else { json!(root) },
        }
    }
}

#[derive(Clone, Debug)]
struct Step {
    action: Action,
    video: Option<video::Schedule>,
    after: Option<Wait>,
    player: usize,
    times: u32,
    every: Option<f64>,
    expect: Option<String>,
    timeout: Option<f64>,
    side: Side,
    optional: bool,
}

#[derive(Clone, Debug)]
pub struct Device {
    pub label: String,
    pub view: [f32; 2],
    pub emulation: Emulation,
}

pub struct Plan {
    players: usize,
    check: bool,
    guest_markers: bool,
    video: Option<video::Plan>,
    strict_apis: bool,
    perf: Option<perf::Options>,
    output: Option<PathBuf>,
    edit: bool,
    steps: Vec<Step>,
    until: Option<String>,
    // game seconds per real second; None is as fast as possible
    speed: Option<f64>,
    seconds: f64,
    real: f64,
    // real time added to it while downloads advance
    more: f64,
    watch: Vec<(String, String)>,
    devices: Vec<Option<Device>>,
    side: Side,
    pub full: bool,
    limit: usize,
    limit_given: bool,
    probe: Option<(String, Side)>,
}

const ACTIONS: &[&str] = &[
    "capture",
    "click_3d",
    "click",
    "prompt",
    "fire",
    "key",
    "action",
    "text",
    "wait",
    "run",
    "layout",
];
const MODIFIERS: &[&str] = &[
    "as",
    "times",
    "every",
    "expect",
    "timeout",
    "on",
    "optional",
    "args",
    "hold",
    "into",
];

fn distance(a: &str, b: &str) -> usize {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let mut row: Vec<usize> = (0..=b.len()).collect();
    for (i, ca) in a.iter().enumerate() {
        let mut previous = row[0];
        row[0] = i + 1;
        for (j, cb) in b.iter().enumerate() {
            let cost = if ca == cb { previous } else { 1 + previous.min(row[j]).min(row[j + 1]) };
            previous = row[j + 1];
            row[j + 1] = cost;
        }
    }
    row[b.len()]
}

fn meant(name: &str, options: &[&str]) -> String {
    let name = name.to_ascii_lowercase();
    options.iter().map(|o| (distance(&name, o), *o)).filter(|(d, o)| *d <= 2.max(o.len() / 3)).min().map(|(_, o)| format!(" (did you mean {o:?}?)")).unwrap_or_default()
}

fn side_of(value: &Value, what: &str) -> Result<Option<Side>, String> {
    match value.as_str() {
        None if value.is_null() => Ok(None),
        Some("server") => Ok(Some(Side::Server)),
        Some("client") => Ok(Some(Side::Client)),
        _ => Err(format!("{what} is \"server\" or \"client\", not {value}")),
    }
}

fn number_of(value: &Value, what: &str, min: f64, max: f64) -> Result<f64, String> {
    match value.as_f64() {
        Some(number) if number.is_finite() && number >= min && number <= max => Ok(number),
        _ => Err(format!("{what} is a number from {min} to {max}, not {value}")),
    }
}

fn code_of(value: &Value, what: &str) -> Result<String, String> {
    let code = value.as_str().filter(|c| !c.trim().is_empty()).ok_or_else(|| format!("{what} is Luau (a string), not {value}"))?;
    engine::checked_body(code).map_err(|error| format!("{what} does not compile: {}", error.lines().next().unwrap_or("syntax error")))
}

fn name_of(value: &Value, what: &str, example: &str) -> Result<String, String> {
    value.as_str().map(str::trim).filter(|n| !n.is_empty()).map(str::to_string).ok_or_else(|| format!("{what} is {example}, not {value}"))
}

impl Step {
    fn parse(index: usize, item: &Value, default_side: Side) -> Result<Step, String> {
        let at = |message: String| format!("step {}: {message}", index + 1);
        let Some(map) = item.as_object() else {
            return Err(at(format!("a step is an object with one action, like {{\"click\": \"Play\"}}, not {item}")));
        };
        let known: Vec<&str> = ACTIONS.iter().chain(MODIFIERS.iter()).copied().collect();
        for key in map.keys() {
            if !known.contains(&key.as_str()) {
                return Err(at(format!("{key:?} is not a step field{}; actions: {}; other fields: {}", meant(key, &known), ACTIONS.join(", "), MODIFIERS.join(", "))));
            }
        }
        let mut present: Vec<&str> = ACTIONS.iter().copied().filter(|a| map.contains_key(*a)).collect();
        // `wait` beside another action runs after it
        let mut after = None;
        if present.len() == 2 && present.contains(&"wait") {
            present.retain(|a| *a != "wait");
            after = Some(Self::wait(&item["wait"]).map_err(&at)?);
        }
        let [action] = present.as_slice() else {
            let message = if present.is_empty() { format!("no action; use one of {}", ACTIONS.join(", ")) } else { format!("{} actions ({}); use one per step", present.len(), present.join(", ")) };
            return Err(at(message));
        };
        for (field, owners) in [("args", &["fire"][..]), ("hold", &["key", "action"][..]), ("into", &["text"][..])] {
            if map.contains_key(field) && !owners.contains(action) {
                return Err(at(format!("{field:?} goes with {}, not with {action:?}", owners.join(" or "))));
            }
        }
        let value = &item[*action];
        let hold = || if item["hold"].is_null() { Ok(0.0) } else { number_of(&item["hold"], "hold (seconds)", 0.0, 60.0) };
        let mut video = None;
        let action = match *action {
            "capture" => {
                let mut shot = value.clone();
                video = video::Schedule::parse(&mut shot, item).map_err(&at)?;
                Action::Capture(visual::Shot::parse(&shot).map_err(&at)?)
            }
            "click_3d" => Action::World(name_of(value, "click_3d", "Workspace.Model.Part").map_err(&at)?),
            "click" if value.is_array() => Action::Point(serde_json::from_value(value.clone()).map_err(|_| at("click coordinates are [x,y]".into()))?),
            "click" => Action::Click(name_of(value, "click", "a button's name, path or text, like \"Reroll\"").map_err(&at)?),
            "prompt" => Action::Prompt(name_of(value, "prompt", "a ProximityPrompt's ActionText, ObjectText, name or path").map_err(&at)?),
            "fire" => {
                let remote = name_of(value, "fire", "a RemoteEvent's or RemoteFunction's name or path").map_err(&at)?;
                let args = match &item["args"] {
                    Value::Null => String::new(),
                    Value::Array(items) => items.iter().map(luau_value).collect::<Vec<_>>().join(", "),
                    Value::String(code) => {
                        if let Some(error) = engine::syntax_error(&format!("local swArgs = table.pack({code})")) {
                            return Err(at(format!("args does not compile as a Luau argument list: {}", error.lines().next().unwrap_or("syntax error"))));
                        }
                        code.clone()
                    }
                    other => return Err(at(format!("args is a JSON list ([5, \"sword\"]) or a Luau argument list (\"player, 5\"), not {other}"))),
                };
                Action::Fire { remote, args }
            }
            "key" => Action::Key { key: name_of(value, "key", "a KeyCode name like \"E\" or \"Space\"").map_err(&at)?, hold: hold().map_err(&at)? },
            "action" => Action::Bound { name: name_of(value, "action", "the name of a ContextActionService action or an InputAction").map_err(&at)?, hold: hold().map_err(&at)? },
            "text" => {
                let text = value.as_str().ok_or_else(|| at(format!("text is the text to type, not {value}")))?.to_string();
                let into = if item["into"].is_null() { String::new() } else { name_of(&item["into"], "into", "a TextBox's name, path or placeholder").map_err(&at)? };
                Action::Text { text, into }
            }
            "wait" => Action::Wait(Self::wait(value).map_err(&at)?),
            "run" => Action::Run(StepCode::parse(value, "run").map_err(&at)?),
            _ => match value {
                Value::Bool(true) => Action::Layout(String::new()),
                Value::String(root) if !root.trim().is_empty() => Action::Layout(root.trim().to_string()),
                other => return Err(at(format!("layout is true (every visible GUI) or the name of one GUI, not {other}"))),
            },
        };
        let player = match &item["as"] {
            Value::Null => 0,
            value => match value.as_u64() {
                Some(n) if n >= 1 && n as usize <= MAX_PLAYERS => n as usize - 1,
                _ => return Err(at(format!("as is a player number from 1 to {MAX_PLAYERS}, not {value}"))),
            },
        };
        let times = match (&action, video) {
            (Action::Capture(shot), _) if shot.compares() => {
                if item["optional"] == true {
                    return Err(at("capture.compare cannot be optional".into()));
                }
                let count = match map.get("times") {
                    None => 1,
                    Some(n) => n.as_u64().filter(|n| (1..=100).contains(n))
                        .ok_or_else(|| at("capture.compare requires integer times from 1 to 100".into()))? as u32,
                };
                shot.validate_repetitions(count).map_err(&at)?;
                count
            }
            (_, Some(schedule)) => schedule.count,
            _ if item["times"].is_null() => 1,
            _ => number_of(&item["times"], "times", 1.0, 1000.0).map_err(&at)? as u32,
        };
        let every = if item["every"].is_null() { None } else { Some(number_of(&item["every"], "every (seconds between repetitions)", 0.0, 600.0).map_err(&at)?) };
        let expect = if item["expect"].is_null() { None } else { Some(code_of(&item["expect"], "expect").map_err(&at)?) };
        let timeout = if item["timeout"].is_null() { None } else { Some(number_of(&item["timeout"], "timeout (seconds of game time)", 0.1, MAX_SECONDS).map_err(&at)?) };
        let side = side_of(&item["on"], "on").map_err(&at)?.unwrap_or(default_side);
        let optional = match &item["optional"] {
            Value::Null => false,
            Value::Bool(flag) => *flag,
            other => return Err(at(format!("optional is true or false, not {other}"))),
        };
        if matches!(action, Action::Capture(_)) && (expect.is_some() || after.is_some()) {
            return Err(at("put wait or expect on the preceding step to check state before capture".into()));
        }
        Ok(Step { action, video, after, player, times, every, expect, timeout, side, optional })
    }

    fn wait(value: &Value) -> Result<Wait, String> {
        match value {
            Value::Number(_) => Ok(Wait::Seconds(number_of(value, "wait (seconds of game time)", 0.0, MAX_SECONDS)?)),
            Value::String(_) => Ok(Wait::Until(StepCode::parse(value, "wait")?)),
            other => Err(format!("wait is seconds of game time (2) or a Luau condition (\"workspace.Wave.Value >= 5\"), not {other}")),
        }
    }
}

/// Accepts "phone", "tablet", "pc", "laptop", "console" or "1280x720", optionally followed by
/// portrait, touch or small ("phone portrait", "800x600 touch").
pub fn device(spec: &str) -> Result<Device, String> {
    let lower = spec.trim().to_ascii_lowercase();
    let mut words = lower.split(|c: char| c.is_whitespace() || c == '-' || c == '_' || c == ',').filter(|w| !w.is_empty());
    let help = "a device is phone, tablet, pc, laptop, console or WIDTHxHEIGHT, optionally followed by portrait, touch or small";
    let base = words.next().ok_or_else(|| format!("{help}; got an empty one"))?;
    let (mut portrait, mut touch, mut small) = (false, false, false);
    for word in words {
        match word {
            "portrait" => portrait = true,
            "landscape" => portrait = false,
            "touch" => touch = true,
            "small" => small = true,
            other => return Err(format!("{help}; {other:?} in {spec:?} is none of those{}", meant(other, &["portrait", "landscape", "touch", "small"]))),
        }
    }
    // sizes from Studio's emulator list: iPhone 14 (iPhone 7 for small), iPad 10th Gen, HD 1080,
    // Average Laptop, Xbox One. Insets are [left, top, right, bottom]; a landscape iPhone has no bottom one.
    let (mut insets, mut ten_foot, mut name) = ([0.0f32; 4], false, "");
    let mut screen: [f32; 2] = match base {
        "phone" | "mobile" | "iphone" => {
            (touch, name) = (true, "phone");
            if small {
                [667.0, 375.0]
            } else {
                insets = if portrait { [0.0, 47.0, 0.0, 34.0] } else { [47.0, 0.0, 47.0, 0.0] };
                [844.0, 390.0]
            }
        }
        "tablet" | "ipad" => {
            (touch, name) = (true, "tablet");
            [1180.0, 820.0]
        }
        "pc" | "desktop" | "computer" => {
            name = "pc";
            [1920.0, 1080.0]
        }
        "laptop" => {
            name = "laptop";
            [1366.0, 768.0]
        }
        "console" | "xbox" | "tv" | "playstation" => {
            (ten_foot, name) = (true, "console");
            [1920.0, 1080.0]
        }
        size => {
            let parsed = size.split_once('x').and_then(|(w, h)| Some((w.parse::<f32>().ok()?, h.parse::<f32>().ok()?)));
            match parsed {
                Some((w, h)) if (100.0..=8192.0).contains(&w) && (100.0..=8192.0).contains(&h) => [w, h],
                _ => return Err(format!("{help}; {size:?} is none of those{}", meant(size, &["phone", "tablet", "pc", "laptop", "console"]))),
            }
        }
    };
    if portrait && screen[0] > screen[1] {
        screen.swap(0, 1);
    }
    let view = [screen[0] - insets[0] - insets[2], screen[1] - insets[1] - insets[3]];
    let orientation = if view[1] > view[0] { 3 } else { 1 };
    // e.g. "phone portrait 390x763 touch", "pc 1920x1080", "800x600 touch"
    let mut label = String::new();
    for word in [name, if portrait { "portrait" } else { "" }, if small && name == "phone" { "small" } else { "" }] {
        if !word.is_empty() {
            label.push_str(word);
            label.push(' ');
        }
    }
    label.push_str(&format!("{}x{}{}", view[0], view[1], if touch { " touch" } else if ten_foot { " gamepad" } else { "" }));
    // consoles: gamepad only
    Ok(Device { label, view, emulation: Emulation { touch, ten_foot, gamepad: ten_foot, orientation, insets } })
}

impl Plan {
    pub fn parse(request: &Value, players: usize) -> Result<Plan, String> {
        let strict_apis = api_diagnostics::enabled(request)?;
        let perf = match request.get("perf") {
            None => None,
            Some(Value::Null) => return Err("perf must be a boolean or an object".into()),
            Some(value) => perf::parse(value)?,
        };
        if perf.is_some() && request.get("mode").is_some_and(|mode| mode != "play") {
            return Err("perf requires mode=play".into());
        }
        let side = side_of(&request["on"], "on")?.unwrap_or(Side::Server);
        let mut steps = match &request["steps"] {
            Value::Null => Vec::new(),
            Value::Array(items) if items.len() <= 200 => items.iter().enumerate().map(|(i, item)| Step::parse(i, item, side)).collect::<Result<_, _>>()?,
            Value::Array(items) => return Err(format!("steps has {} steps; the most is 200 (use times to repeat one)", items.len())),
            other => return Err(format!("steps is a list of actions, like [{{\"click\": \"Play\"}}], not {other}")),
        };
        let visual = steps.iter().any(|step| matches!(step.action, Action::Capture(_)));
        if visual && (players != 1 || !request["players"].is_null() || steps.iter().any(|s| s.player > 0)) {
            return Err("captures require a single camera. Omit players and multi-player as, use user for one simulated player".into());
        }
        for (index, step) in steps.iter().enumerate() {
            if step.player >= players {
                let number = step.player + 1;
                return Err(format!("step {}: as is player {number} but this run has {players}; add \"players\": {number} to the request", index + 1));
            }
        }
        let until = if request["until"].is_null() { None } else { Some(code_of(&request["until"], "until")?) };
        let speed = match &request["speed"] {
            Value::Null => None,
            Value::String(text) if text == "max" => None,
            value => Some(number_of(value, "speed (game seconds per real second, or \"max\")", 0.05, 1000.0)?),
        };
        let scripted = !steps.is_empty() || until.is_some();
        let seconds = if request["seconds"].is_null() { if scripted { SCRIPTED_SECONDS } else { FREE_SECONDS } } else { number_of(&request["seconds"], "seconds (the most game time the run takes)", 0.5, MAX_SECONDS)? };
        let (real, more) = if request["real_seconds"].is_null() {
            let waits: f64 = steps.iter().filter_map(|step| match &step.action {
                Action::Capture(shot) => shot.asked_wait(),
                _ => None,
            }).map(|wait| wait.as_secs_f64()).sum();
            let video = steps.iter().any(|step| step.video.is_some());
            let real = if video { MAX_REAL_SECONDS } else { (REAL_SECONDS + waits).min(MAX_REAL_SECONDS) };
            (real, DOWNLOAD_SECONDS.min(MAX_REAL_SECONDS - real))
        } else {
            (number_of(&request["real_seconds"], "real_seconds (the most real time the run takes)", 1.0, MAX_REAL_SECONDS)?, 0.0)
        };
        let count = match &request["watch"] {
            Value::Array(items) => items.len(),
            Value::Object(map) => map.len(),
            _ => 0,
        };
        if count > 20 {
            return Err(format!("watch has {count} expressions; the most is 20"));
        }
        let watch: Vec<(String, String)> = match &request["watch"] {
            Value::Null => Vec::new(),
            Value::String(_) => vec![(request["watch"].as_str().unwrap_or("").to_string(), code_of(&request["watch"], "watch")?)],
            Value::Array(items) => items.iter().enumerate().map(|(i, item)| Ok((item.as_str().unwrap_or("").to_string(), code_of(item, &format!("watch[{}]", i + 1))?))).collect::<Result<_, String>>()?,
            Value::Object(map) => map.iter().map(|(name, item)| Ok((name.clone(), code_of(item, &format!("watch.{name}"))?))).collect::<Result<_, String>>()?,
            other => return Err(format!("watch is {{\"name\": \"Luau expression\"}}, a list of expressions or one expression, not {other}")),
        };
        let devices = match &request["device"] {
            Value::Null => vec![None],
            Value::String(spec) => vec![Some(device(spec)?)],
            Value::Array(items) if !items.is_empty() && items.len() <= 6 => items.iter().map(|item| item.as_str().ok_or_else(|| format!("a device is a name like \"phone\", not {item}")).and_then(device).map(Some)).collect::<Result<_, _>>()?,
            other => return Err(format!("device is a name like \"phone\" or a list of up to 6 of them, not {other}")),
        };
        let full = match request["report"].as_str() {
            None if request["report"].is_null() => false,
            Some("short") => false,
            Some("full") => true,
            _ => return Err(format!("report is \"short\" or \"full\", not {}", request["report"])),
        };
        let probe = match request["probe"].as_str().filter(|p| !p.trim().is_empty()) {
            Some(code) => Some((code, side_of(&request["probe_target"], "probe_target")?.unwrap_or(Side::Server))),
            None => None,
        };
        let limit = request["limit"].as_u64().unwrap_or(30).clamp(1, 500) as usize;
        let viewport = devices[0].as_ref().map_or([1280, 720], |d| d.view.map(|v| v as u32));
        let video = video::plan(&mut steps, viewport)?;
        let can_edit = visual && video.is_none() && perf.is_none() && until.is_none() && probe.is_none() && watch.is_empty() &&
            steps.iter().all(|s| matches!(&s.action, Action::Capture(shot) if shot.edit())
                && s.expect.is_none() && s.after.is_none() && s.every.is_none() && !s.optional);
        let edit = match &request["mode"] {
            Value::Null => can_edit,
            mode if mode == "play" => false,
            mode if mode == "check" && !visual => false,
            mode if mode == "check" => return Err("mode=check cannot capture frames".into()),
            mode if mode == "edit" && video.is_some() => return Err("video requires mode=play to advance the simulation".into()),
            mode if mode == "edit" && can_edit => true,
            _ => return Err("mode must be play, check (no captures) or edit (only focus or from/at captures without gameplay)".into()),
        };
        let output = if visual {
            if devices.len() != 1 || !request["profile_dir"].is_null() || !request["profile"].is_null()
                || !matches!(request["allow_http"], Value::Null | Value::Bool(false))
                || !matches!(request["reset_profile"], Value::Null | Value::Bool(false))
                || !matches!(request["seed_from_real"], Value::Null | Value::Bool(false))
                || !(request["seed"].is_null() || request["seed"].as_array().is_some_and(Vec::is_empty))
            {
                return Err("captures use one device and one simulated player, without profiles, seeds or HTTP".into());
            }
            Some(PathBuf::from(request["capture_dir"].as_str().ok_or("capture_dir required; update StudioWorkflow")?))
        } else { None };
        Ok(Plan {
            players,
            check: request["mode"] == "check",
            guest_markers: request.get("asset_auth").is_none(),
            video,
            strict_apis,
            perf,
            output, edit,
            steps,
            until,
            speed,
            seconds,
            real,
            more,
            watch,
            devices,
            limit_given: !request["limit"].is_null(),
            side,
            full,
            limit,
            // A bad probe is reported after the scenario, never as a preflight error.
            probe: probe.map(|(code, side)| (engine::body(code), side)),
        })
    }

    fn shown(&self, short: usize) -> usize {
        if self.full || self.limit_given { self.limit } else { short }
    }
}

// --- luau helpers ---

fn luau_string(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if (c as u32) < 32 || c as u32 == 127 => out.push_str(&format!("\\{:03}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn luau_value(value: &Value) -> String {
    match value {
        Value::Null => "nil".into(),
        Value::Bool(flag) => flag.to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => luau_string(text),
        Value::Array(items) => format!("{{{}}}", items.iter().map(luau_value).collect::<Vec<_>>().join(", ")),
        Value::Object(map) => format!("{{{}}}", map.iter().map(|(key, item)| format!("[{}] = {}", luau_string(key), luau_value(item))).collect::<Vec<_>>().join(", ")),
    }
}

// swScore: 3 equal, 2 one contains the other, else the share of the wanted name's letter pairs found
const NAMES_LIB: &str = r#"
local function swTrim(text)
    return (string.gsub(string.gsub(text, "^%s+", ""), "%s+$", ""))
end
local function swScore(wanted, name)
    name = string.lower(name)
    if name == "" or wanted == "" then
        return 0
    end
    if name == wanted then
        return 3
    end
    if string.find(name, wanted, 1, true) or string.find(wanted, name, 1, true) then
        return 2
    end
    local found = 0
    for index = 1, #wanted - 1 do
        if string.find(name, string.sub(wanted, index, index + 1), 1, true) then
            found += 1
        end
    end
    return found / math.max(#wanted - 1, 1)
end
local function swBest(scored)
    table.sort(scored, function(a, b)
        if a.score ~= b.score then
            return a.score > b.score
        end
        return a.name < b.name
    end)
    local names, seen = {}, {}
    for _, item in scored do
        if not seen[item.name] and #names < 6 then
            seen[item.name] = true
            table.insert(names, item.name)
        end
    end
    return names
end
local function swSuffix(inst, parts, top)
    local node = inst
    for index = #parts, 1, -1 do
        if not node or node == top or string.lower(node.Name) ~= parts[index] then
            return false
        end
        node = node.Parent
    end
    return true
end
"#;

// Coordinates are AbsolutePosition, as scripts read them; the screen spans x 0..swWidth and
// y -swTop..swHeight-swTop.
const GUI_LIB: &str = r#"
local swTop, swWidth, swHeight = @TOP@, @WIDTH@, @HEIGHT@
local function swPath(inst)
    local names = {}
    local node = inst
    while node and node ~= gui and node ~= game do
        table.insert(names, 1, node.Name)
        node = node.Parent
    end
    return table.concat(names, ".")
end
local function swText(inst)
    if not (inst:IsA("TextLabel") or inst:IsA("TextButton") or inst:IsA("TextBox")) then
        return nil
    end
    local ok, content = pcall(function()
        return inst.ContentText
    end)
    local text = swTrim(if ok and typeof(content) == "string" and content ~= "" then content else inst.Text)
    return if text ~= "" then text else nil
end
local function swLabel(inst)
    local text = swText(inst)
    if text then
        return text
    end
    for _, child in inst:GetDescendants() do
        local inner = swText(child)
        if inner then
            return inner
        end
    end
    return nil
end
local function swHidden(inst)
    local node = inst
    while node and node ~= gui do
        if node:IsA("GuiObject") and not node.Visible then
            return if node == inst then "its Visible is false" else "its ancestor " .. swPath(node) .. " has Visible false"
        end
        if node:IsA("LayerCollector") and not node.Enabled then
            return node.ClassName .. " " .. swPath(node) .. " has Enabled false"
        end
        node = node.Parent
    end
    if not node then
        return "it left the PlayerGui"
    end
    local size = inst.AbsoluteSize
    if size.X < 1 or size.Y < 1 then
        return "its size on screen is 0"
    end
    return nil
end
local function swShift(low, high, from, to)
    if high - low > to - from then
        return if high <= from or low >= to then low - from else 0
    end
    return if low < from then low - from elseif high > to then high - to else 0
end
local function swPoint(inst)
    local corner, size = inst.AbsolutePosition, inst.AbsoluteSize
    local left, up, right, down = corner.X, corner.Y, corner.X + size.X, corner.Y + size.Y
    local node = inst.Parent
    while node and node ~= gui do
        if node:IsA("GuiObject") and node.ClipsDescendants then
            local from, extent = node.AbsolutePosition, node.AbsoluteSize
            if node:IsA("ScrollingFrame") and node.ScrollingEnabled then
                local moveX, moveY = swShift(left, right, from.X, from.X + extent.X), swShift(up, down, from.Y, from.Y + extent.Y)
                if moveX ~= 0 or moveY ~= 0 then
                    node.CanvasPosition += Vector2.new(moveX, moveY)
                    return nil, "it is scrolled out of view in " .. swPath(node)
                end
            end
            left, up, right, down = math.max(left, from.X), math.max(up, from.Y), math.min(right, from.X + extent.X), math.min(down, from.Y + extent.Y)
            if right - left < 1 or down - up < 1 then
                return nil, "it is clipped out of " .. swPath(node)
            end
        end
        node = node.Parent
    end
    left, up, right, down = math.max(left, 0), math.max(up, -swTop), math.min(right, swWidth), math.min(down, swHeight - swTop)
    if right - left < 1 or down - up < 1 then
        return nil, string.format("it is off screen (at %d,%d with size %dx%d; the screen is %dx%d)", corner.X, corner.Y, size.X, size.Y, swWidth, swHeight)
    end
    return Vector2.new((left + right) / 2, (up + down) / 2), nil
end
local function swCover(inst, point)
    local ok, hits = pcall(function()
        return gui:GetGuiObjectsAtPosition(point.X, point.Y)
    end)
    if not ok or typeof(hits) ~= "table" or #hits == 0 then
        return nil
    end
    local taker, drawn = nil, false
    for _, hit in hits do
        drawn = drawn or hit == inst
        if not taker and (hit:IsA("GuiButton") or hit:IsA("TextBox")) then
            taker = hit
        end
    end
    if not drawn then
        return "it is not drawn there yet"
    end
    if (inst:IsA("GuiButton") or inst:IsA("TextBox")) and taker ~= inst then
        return "it is covered by " .. taker.ClassName .. " " .. swPath(taker) .. ", which takes the press"
    end
    return nil
end
local function swSimilar(wanted, kind)
    local scored, visible = {}, 0
    for _, inst in gui:GetDescendants() do
        local fits = if kind == "text" then inst:IsA("TextBox") else inst:IsA("GuiButton")
        if fits and not swHidden(inst) then
            visible += 1
            local label = if kind == "text" then swTrim(inst.PlaceholderText) else swLabel(inst)
            label = if label ~= "" then label else nil
            local path = swPath(inst)
            local score = math.max(swScore(wanted, inst.Name), if label then swScore(wanted, label) else 0)
            table.insert(scored, { score = score, name = if label and string.lower(label) ~= string.lower(inst.Name) then label .. " [" .. path .. "]" else path })
        end
    end
    return swBest(scored), visible
end
local function swResolve(query, kind)
    local wanted = string.lower(swTrim(query))
    local parts = string.split((string.gsub(wanted, "/", ".")), ".")
    local exact, partial = {}, {}
    local function goalOf(inst)
        if kind == "text" then
            return if inst:IsA("TextBox") then inst else nil
        end
        local node = inst
        while node and node ~= gui do
            if node:IsA("GuiButton") then
                return node
            end
            node = node.Parent
        end
        return inst
    end
    for _, inst in gui:GetDescendants() do
        if inst:IsA("GuiObject") then
            local name = string.lower(inst.Name)
            local text = swText(inst)
            text = text and string.lower(text)
            local hint = if kind == "text" and inst:IsA("TextBox") then string.lower(swTrim(inst.PlaceholderText)) else nil
            local found = nil
            if wanted == "" then
                found = if kind == "text" then exact else nil
            elseif name == wanted or text == wanted or hint == wanted or (#parts > 1 and swSuffix(inst, parts, gui)) then
                found = exact
            elseif string.find(name, wanted, 1, true) or (text and string.find(text, wanted, 1, true)) or (hint and string.find(hint, wanted, 1, true)) then
                found = partial
            end
            local goal = found and goalOf(inst)
            if goal then
                found[goal] = true
            end
        end
    end
    local ready, waiting = {}, {}
    for goal in if next(exact) then exact else partial do
        local why = swHidden(goal)
        local point = nil
        if not why then
            point, why = swPoint(goal)
        end
        if not why and kind == "text" and not goal.TextEditable then
            why = "its TextEditable is false"
        end
        if not why then
            local ok, interactable = pcall(function()
                return goal.Interactable
            end)
            if ok and interactable == false then
                why = "its Interactable is false"
            end
        end
        if not why then
            why = swCover(goal, point)
        end
        local path = swPath(goal)
        if why then
            table.insert(waiting, { path = path, why = why })
        else
            table.insert(ready, { goal = goal, point = point, path = path })
        end
    end
    local function byPath(a, b)
        return a.path < b.path
    end
    table.sort(ready, byPath)
    table.sort(waiting, byPath)
    if #ready > 1 and kind ~= "text" then
        local buttons = {}
        for _, item in ready do
            if item.goal:IsA("GuiButton") then
                table.insert(buttons, item)
            end
        end
        if #buttons > 0 then
            ready = buttons
        end
    end
    if #ready == 1 then
        return { state = "ready", path = ready[1].path, x = ready[1].point.X, y = ready[1].point.Y }, ready[1].goal
    end
    if #ready > 1 then
        local options = {}
        for index = 1, math.min(#ready, 6) do
            table.insert(options, ready[index].path)
        end
        return { state = "ambiguous", options = options, count = #ready }, nil
    end
    if #waiting > 0 then
        return { state = "wait", path = waiting[1].path, why = waiting[1].why }, nil
    end
    local similar, visible = swSimilar(wanted, kind)
    return { state = "none", similar = similar, visible = visible }, nil
end
"#;

// prints the token when the press lands; buttons listen on MouseButton1Click (touch fires it too),
// anything else on InputBegan
const CLICK: &str = r#"
local swResult, swGoal = swResolve(@QUERY@, "click")
if swGoal then
    local swButton = swGoal:IsA("GuiButton")
    local swSignal = if swButton then swGoal.MouseButton1Click else swGoal.InputBegan
    local swConnection
    swConnection = swSignal:Connect(function(input)
        if not swButton and input.UserInputType ~= Enum.UserInputType.MouseButton1 and input.UserInputType ~= Enum.UserInputType.Touch then
            return
        end
        swConnection:Disconnect()
        print(@TOKEN@)
    end)
    task.delay(5, function()
        swConnection:Disconnect()
    end)
    swResult.signal = if swButton then "MouseButton1Click" else "InputBegan"
    if swButton and not swGoal.Active then
        swResult.note = "its Active is false: Activated does not fire for it (MouseButton1Click does)"
    end
end
return swResult
"#;

const TEXT: &str = r#"
local swResult, swBox = swResolve(@QUERY@, "text")
if swBox then
    local swTyped = nil
    local swFocused, swChanged, swLost
    local function swStop()
        swFocused:Disconnect()
        swChanged:Disconnect()
        swLost:Disconnect()
    end
    swFocused = swBox.Focused:Connect(function()
        swBox.Text = ""
        swTyped = ""
    end)
    swChanged = swBox:GetPropertyChangedSignal("Text"):Connect(function()
        if swTyped and swBox.Text ~= "" then
            swTyped = swBox.Text
        end
    end)
    swLost = swBox.FocusLost:Connect(function(enter)
        swStop()
        print(@TOKEN@ .. swEncode({ enter = enter, text = swTyped }, 0, {}))
    end)
    task.delay(5, swStop)
end
return swResult
"#;

const KEY: &str = r#"
local swWanted = string.lower(@KEY@)
local swScored = {}
for _, item in Enum.KeyCode:GetEnumItems() do
    if string.lower(item.Name) == swWanted then
        return { state = "ready", code = item.Name }
    end
    local score = swScore(swWanted, item.Name)
    if score >= 0.5 then
        table.insert(swScored, { score = score, name = item.Name })
    end
end
return { state = "none", similar = swBest(swScored) }
"#;

// A ContextActionService action returns its inputs for the caller to press; a Bool InputAction
// is fired here directly, down now and up after the hold.
const BOUND: &str = r#"
local swWanted = string.lower(swTrim(@NAME@))
local swScored = {}
local swBound = game:GetService("ContextActionService"):GetAllBoundActionInfo()
for name, info in swBound do
    if string.lower(name) == swWanted then
        local inputs = {}
        for _, input in info.inputTypes or {} do
            table.insert(inputs, tostring(input))
        end
        -- The actions that get an input before this one: a higher priority, or the same and bound later.
        local first = {}
        for other, otherInfo in swBound do
            local ahead = (otherInfo.priorityLevel or 0) > (info.priorityLevel or 0) or ((otherInfo.priorityLevel or 0) == (info.priorityLevel or 0) and (otherInfo.stackOrder or 0) > (info.stackOrder or 0))
            if other ~= name and ahead then
                for _, input in otherInfo.inputTypes or {} do
                    local key = tostring(input)
                    first[key] = first[key] or {}
                    table.insert(first[key], other)
                end
            end
        end
        return { state = "bound", name = name, inputs = inputs, first = first }
    end
    table.insert(swScored, { score = swScore(swWanted, name), name = name })
end
for _, root in { player, game:GetService("ReplicatedStorage"), workspace } do
    for _, inst in if root then root:GetDescendants() else {} do
        if inst:IsA("InputAction") then
            if string.lower(inst.Name) == swWanted then
                local ok, bool = pcall(function()
                    return inst.Type == Enum.InputActionType.Bool
                end)
                if not ok or not bool then
                    return { state = "none", why = "InputAction " .. inst:GetFullName() .. " is not a Bool action; fire it from a run step with the value it takes" }
                end
                inst:Fire(true)
                task.delay(@HOLD@, function()
                    inst:Fire(false)
                end)
                return { state = "fired", path = inst:GetFullName() }
            end
            table.insert(swScored, { score = swScore(swWanted, inst.Name), name = inst.Name })
        end
    end
end
return { state = "none", similar = swBest(swScored), count = #swScored }
"#;

const FIRE: &str = r#"
local swWanted = string.lower(swTrim(@NAME@))
local swParts = string.split((string.gsub(swWanted, "/", ".")), ".")
local swFound, swScored = {}, {}
for _, root in { game:GetService("ReplicatedStorage"), workspace, player, game:GetService("ReplicatedFirst") } do
    for _, inst in if root then root:GetDescendants() else {} do
        if inst:IsA("RemoteEvent") or inst:IsA("UnreliableRemoteEvent") or inst:IsA("RemoteFunction") then
            if string.lower(inst.Name) == swWanted or (#swParts > 1 and swSuffix(inst, swParts, game)) then
                table.insert(swFound, inst)
            else
                table.insert(swScored, { score = swScore(swWanted, inst.Name), name = inst.Name })
            end
        end
    end
end
if #swFound == 0 then
    return { state = "none", similar = swBest(swScored), count = #swScored }
end
if #swFound > 1 then
    local options = {}
    for index = 1, math.min(#swFound, 6) do
        table.insert(options, swFound[index]:GetFullName())
    end
    return { state = "ambiguous", options = options, count = #swFound }
end
local swRemote = swFound[1]
if swRemote:IsA("RemoteFunction") then
    local swAnswer = table.pack(swRemote:InvokeServer(@ARGS@))
    return { state = "ready", path = swRemote:GetFullName(), invoked = true, value = if swAnswer.n <= 1 then swAnswer[1] else { table.unpack(swAnswer, 1, swAnswer.n) } }
end
swRemote:FireServer(@ARGS@)
return { state = "ready", path = swRemote:GetFullName() }
"#;

// Moves the character within reach and turns the camera to the prompt, then holds once the engine
// shows it. A prompt that is not shown cannot be held, in Studio either.
const PROMPT: &str = r#"
local swWanted = string.lower(swTrim(@QUERY@))
local swParts = string.split((string.gsub(swWanted, "/", ".")), ".")
local function swHolder(prompt)
    local parent = prompt.Parent
    if not parent then
        return nil
    end
    if parent:IsA("BasePart") then
        return parent.Position
    end
    if parent:IsA("Attachment") then
        return parent.WorldPosition
    end
    if parent:IsA("Model") and parent.PrimaryPart then
        return parent.PrimaryPart.Position
    end
    return nil
end
local function swRootOf()
    local model = player and player.Character
    return model and (model.PrimaryPart or model:FindFirstChild("HumanoidRootPart")), model
end
local swRoot = swRootOf()
local swPrompt, swNear, swScored = nil, math.huge, {}
for _, inst in workspace:GetDescendants() do
    if inst:IsA("ProximityPrompt") then
        local names = { inst.Name, inst.ActionText, inst.ObjectText, if inst.Parent then inst.Parent.Name else "" }
        local matches = #swParts > 1 and swSuffix(inst, swParts, game)
        for _, name in names do
            matches = matches or string.lower(swTrim(name)) == swWanted
        end
        if matches then
            local position = swHolder(inst)
            local far = if position and swRoot then (position - swRoot.Position).Magnitude else math.huge
            if not swPrompt or (inst.Enabled and not swPrompt.Enabled) or (inst.Enabled == swPrompt.Enabled and far < swNear) then
                swPrompt, swNear = inst, far
            end
        else
            local best, label = 0, inst.Name
            for _, name in names do
                local score = swScore(swWanted, name)
                if score > best then
                    best, label = score, name
                end
            end
            table.insert(swScored, { score = best, name = if inst.ActionText ~= "" then inst.ActionText .. " [" .. inst:GetFullName() .. "]" else inst:GetFullName() })
        end
    end
end
if not swPrompt then
    return { state = "none", similar = swBest(swScored), count = #swScored }
end
local swPath = swPrompt:GetFullName()
local swPosition = swHolder(swPrompt)
if not swPrompt.Enabled then
    return { state = "wait", path = swPath, why = "its Enabled is false" }
end
if not swPosition then
    local parent = swPrompt.Parent
    return { state = "wait", path = swPath, why = "its parent " .. parent:GetFullName() .. " (" .. parent.ClassName .. ") cannot show a prompt: it has to be a BasePart, an Attachment or a Model with a PrimaryPart" }
end
if not swRoot then
    return { state = "wait", path = swPath, why = "the player has no character" }
end
if not game:GetService("ProximityPromptService").Enabled then
    return { state = "wait", path = swPath, why = "ProximityPromptService.Enabled is false" }
end
local swReach = swPrompt.MaxActivationDistance
if (swPosition - swRoot.Position).Magnitude >= swReach * 0.9 then
    local away = (swRoot.Position - swPosition) * Vector3.new(1, 0, 1)
    away = if away.Magnitude > 0.1 then away.Unit else Vector3.new(0, 0, 1)
    player.Character:PivotTo(CFrame.new(swPosition + away * math.clamp(swReach * 0.4, 0.5, 5) + Vector3.new(0, 2.5, 0)))
    swRoot.AssemblyLinearVelocity = Vector3.zero
end
local swRunService = game:GetService("RunService")
local swLimit = time() + @TIMEOUT@ + swPrompt.HoldDuration
local swDone, swBegan = false, false
local swAim, swPress, swFired, swHeld
local function swEye(root)
    return root.Position + Vector3.new(0, 2, 0)
end
local function swWhy()
    local root = swRootOf()
    local position = swHolder(swPrompt)
    if not swPrompt:IsDescendantOf(workspace) then
        return "it left the Workspace"
    end
    if not swPrompt.Enabled then
        return "its Enabled became false"
    end
    if not root or not position then
        return "the character or the prompt's parent is gone"
    end
    local far = (position - root.Position).Magnitude
    if far >= swPrompt.MaxActivationDistance then
        return string.format("the character does not stay in reach: it is %.1f studs away and MaxActivationDistance is %.1f", far, swPrompt.MaxActivationDistance)
    end
    if swBegan then
        return "the hold began but the prompt was hidden or released before HoldDuration ended"
    end
    if swPrompt.RequiresLineOfSight then
        local params = RaycastParams.new()
        params.FilterType = Enum.RaycastFilterType.Exclude
        params.FilterDescendantsInstances = { player.Character, swPrompt.Parent }
        local hit = workspace:Raycast(swEye(root), position - swEye(root), params)
        if hit then
            return "RequiresLineOfSight is on and " .. hit.Instance:GetFullName() .. " is between the camera and the prompt"
        end
    end
    return "it is enabled and in reach but was never shown (another prompt with the same key may take its place)"
end
local function swEnd(result)
    if swDone then
        return
    end
    swDone = true
    swAim:Disconnect()
    swPress:Disconnect()
    swFired:Disconnect()
    swHeld:Disconnect()
    pcall(function()
        swPrompt:InputHoldEnd()
    end)
    print(@TOKEN@ .. swEncode(result, 0, {}))
end
swFired = swPrompt.Triggered:Connect(function()
    swEnd({ ok = true })
end)
swHeld = swPrompt.PromptButtonHoldBegan:Connect(function()
    swBegan = true
end)
swAim = swRunService.Stepped:Connect(function()
    local root = swRootOf()
    local position = swHolder(swPrompt)
    local camera = workspace.CurrentCamera
    if root and position and camera and (position - swEye(root)).Magnitude > 0.05 then
        camera.CFrame = CFrame.lookAt(swEye(root), position)
    end
end)
swPress = swRunService.Heartbeat:Connect(function()
    if time() >= swLimit then
        swEnd({ ok = false, why = swWhy() })
        return
    end
    pcall(function()
        swPrompt:InputHoldBegin()
    end)
end)
return { state = "ready", path = swPath, hold = swPrompt.HoldDuration }
"#;

// Reports once, from Heartbeat unless already true. An error counts as not yet; on timeout it
// reports the last value.
const WATCHER: &str = r#"
local swOk, swValue = pcall(swCheck)
if swOk and swValue then
    return true
end
local swLimit = time() + @TIMEOUT@
local swConnection
swConnection = game:GetService("RunService").Heartbeat:Connect(function()
    local ok, value = pcall(swCheck)
    if ok and value then
        swConnection:Disconnect()
        print(@TOKEN@ .. "true")
    elseif time() >= swLimit then
        swConnection:Disconnect()
        print(@TOKEN@ .. swEncode({ value = if ok then value else nil, error = if ok then nil else tostring(value) }, 0, {}))
    end
end)
return false
"#;

// GUI cut by the screen edge, text that does not fit, overlapping buttons or texts. Only what the
// player can see counts (not clipped, not under an opaque panel); panels parked fully off screen
// are counted, not reported.
const AUDIT: &str = r#"
local swLeft, swUp, swRight, swDown = -@LEFT@, -swTop - @UP@, swWidth + @RIGHT@, swHeight - swTop + @DOWN@
local swIssues, swChecked, swParked = {}, 0, 0
local swButtons, swTexts, swImages = {}, {}, {}
local swMeasuredOk, swSample = pcall(function()
    return game:GetService("TextService"):GetTextSize("Wg", 20, Enum.Font.SourceSans, Vector2.new(1000, 1000))
end)
local swMeasured = swMeasuredOk and swSample.X > 0
local function swSolid(inst)
    if inst:IsA("GuiButton") or inst:IsA("TextBox") or inst:IsA("ViewportFrame") or inst:IsA("VideoFrame") then
        return true
    end
    if inst:IsA("TextLabel") and swText(inst) and inst.TextTransparency < 1 then
        return true
    end
    if inst:IsA("ImageLabel") and inst.Image ~= "" and inst.ImageTransparency < 1 then
        return true
    end
    return inst.BackgroundTransparency < 1
end
local function swShort(text)
    return if #text > 28 then string.sub(text, 1, 27) .. "..." else text
end
-- An image with no text and nothing to press inside it is art: it may run past the edge on purpose.
local function swDecoration(inst)
    if not inst:IsA("ImageLabel") then
        return false
    end
    for _, inner in inst:GetDescendants() do
        if inner:IsA("GuiButton") or inner:IsA("TextBox") or swText(inner) then
            return false
        end
    end
    return true
end
-- What Roblox's own scripts put in the PlayerGui (the touch controls, the developer's free camera):
-- the game did not lay it out, so it is not cut by the game's doing.
local function swRobloxMade(layer)
    return layer.Name == "Freecam" or (layer.Name == "TouchGui" and layer:FindFirstChild("TouchControlFrame") ~= nil)
end
local swWalk
local function swVisit(child, clipLeft, clipUp, clipRight, clipDown, cut)
    if child:IsA("GuiObject") and child.Visible then
        swChecked += 1
        local corner, size = child.AbsolutePosition, child.AbsoluteSize
        local left, up, right, down = corner.X, corner.Y, corner.X + size.X, corner.Y + size.Y
        local seenLeft, seenUp, seenRight, seenDown = math.max(left, clipLeft), math.max(up, clipUp), math.min(right, clipRight), math.min(down, clipDown)
        local shown = size.X >= 1 and size.Y >= 1 and seenRight - seenLeft >= 1 and seenDown - seenUp >= 1
        local inner = cut
        if shown and swSolid(child) then
            if seenRight <= swLeft or seenLeft >= swRight or seenDown <= swUp or seenUp >= swDown then
                swParked += 1
                shown = false
            else
                local sides, worst = {}, 0
                for _, side in { { "left", swLeft - seenLeft }, { "top", swUp - seenUp }, { "right", seenRight - swRight }, { "bottom", seenDown - swDown } } do
                    if side[2] > 2 then
                        table.insert(sides, string.format("%s %d px", side[1], side[2]))
                        worst = math.max(worst, side[2])
                    end
                end
                if #sides > 0 and #sides < 4 then
                    if cut then
                        cut.also = (cut.also or 0) + 1
                    elseif swDecoration(child) then
                        inner = { gui = swPath(child) }
                        table.insert(swImages, inner.gui)
                    else
                        inner = { kind = "cut", gui = swPath(child), by = table.concat(sides, ", "), weight = worst }
                        table.insert(swIssues, inner)
                    end
                end
            end
        end
        if shown then
            local text = swMeasured and swText(child)
            if text and child.TextTransparency < 1 then
                local bounds = child.TextBounds
                if not child.TextFits then
                    table.insert(swIssues, { kind = "text", gui = swPath(child), text = swShort(text), needs = string.format("%dx%d", bounds.X, bounds.Y), has = string.format("%dx%d", size.X, size.Y), weight = math.max(bounds.X - size.X, bounds.Y - size.Y, 1) })
                end
                local width, height = math.min(bounds.X, size.X), math.min(bounds.Y, size.Y)
                local alignX, alignY = child.TextXAlignment.Name, child.TextYAlignment.Name
                local textLeft = if alignX == "Left" then left elseif alignX == "Right" then right - width else (left + right - width) / 2
                local textUp = if alignY == "Top" then up elseif alignY == "Bottom" then down - height else (up + down - height) / 2
                table.insert(swTexts, { inst = child, left = math.max(textLeft, seenLeft), up = math.max(textUp, seenUp), right = math.min(textLeft + width, seenRight), down = math.min(textUp + height, seenDown) })
            end
            if child:IsA("GuiButton") or child:IsA("TextBox") then
                table.insert(swButtons, { inst = child, left = seenLeft, up = seenUp, right = seenRight, down = seenDown })
            end
        end
        if child.ClipsDescendants then
            swWalk(child, seenLeft, seenUp, seenRight, seenDown, inner)
        else
            swWalk(child, clipLeft, clipUp, clipRight, clipDown, inner)
        end
    elseif child:IsA("Folder") then
        swWalk(child, clipLeft, clipUp, clipRight, clipDown, cut)
    end
end
function swWalk(node, clipLeft, clipUp, clipRight, clipDown, cut)
    for _, child in node:GetChildren() do
        swVisit(child, clipLeft, clipUp, clipRight, clipDown, cut)
    end
end
local function swOpaque(inst)
    if inst.BackgroundTransparency < 0.5 then
        return true
    end
    return (inst:IsA("ImageLabel") or inst:IsA("ImageButton")) and inst.Image ~= "" and inst.ImageTransparency < 0.5
end
-- What hides an item at its middle: the first opaque thing drawn over it, or nil when it is seen.
local function swCoverOf(item)
    local ok, hits = pcall(function()
        return gui:GetGuiObjectsAtPosition((item.left + item.right) / 2, (item.up + item.down) / 2)
    end)
    if not ok or typeof(hits) ~= "table" then
        return nil
    end
    for _, hit in hits do
        if hit == item.inst or hit:IsDescendantOf(item.inst) or item.inst:IsDescendantOf(hit) then
            return nil
        end
        if swOpaque(hit) then
            return hit
        end
    end
    return nil
end
-- Two items meet on screen unless one of them is hidden under something else (a HUD under a panel).
local function swUnder(item, other)
    return item.cover ~= nil and item.cover ~= other.inst and not item.cover:IsDescendantOf(other.inst)
end
local function swOverlaps(list, what, nested)
    local seen = {}
    for index = 1, math.min(#list, 250) do
        local item = list[index]
        if item.right - item.left >= 1 and item.down - item.up >= 1 then
            item.cover = swCoverOf(item)
            table.insert(seen, item)
        end
    end
    for first = 1, #seen do
        local a = seen[first]
        for second = first + 1, #seen do
            local b = seen[second]
            local width, height = math.min(a.right, b.right) - math.max(a.left, b.left), math.min(a.down, b.down) - math.max(a.up, b.up)
            if width > 2 and height > 2 and not swUnder(a, b) and not swUnder(b, a) and not a.inst:IsDescendantOf(b.inst) and not b.inst:IsDescendantOf(a.inst) then
                local smaller = math.min((a.right - a.left) * (a.down - a.up), (b.right - b.left) * (b.down - b.up))
                local shared = width * height
                if smaller > 0 and shared >= smaller * 0.25 and (nested or shared < smaller * 0.95) then
                    table.insert(swIssues, { kind = "overlap", what = what, a = swPath(a.inst), b = swPath(b.inst), px = string.format("%dx%d", width, height), weight = shared })
                end
            end
        end
    end
end
local swRoots = {}
local swWantedRoot = string.lower(swTrim(@ROOT@))
if swWantedRoot == "" then
    swRoots = { gui }
else
    local parts = string.split((string.gsub(swWantedRoot, "/", ".")), ".")
    local scored, layers = {}, {}
    for _, inst in gui:GetDescendants() do
        if inst:IsA("GuiObject") or inst:IsA("LayerCollector") then
            if string.lower(inst.Name) == swWantedRoot or (#parts > 1 and swSuffix(inst, parts, gui)) then
                table.insert(swRoots, inst)
            else
                local score = swScore(swWantedRoot, inst.Name)
                if score >= 0.5 then
                    table.insert(scored, { score = score, name = swPath(inst) })
                end
                if inst:IsA("LayerCollector") then
                    table.insert(layers, { score = 0, name = inst.Name })
                end
            end
        end
    end
    if #swRoots == 0 then
        return { state = "none", similar = swBest(if #scored > 0 then scored else layers) }
    end
end
local swHuge = math.huge
for _, root in swRoots do
    if root == gui then
        for _, layer in gui:GetDescendants() do
            if layer:IsA("ScreenGui") and layer.Enabled then
                -- Roblox's own controls still count for what lies over what, not for what is cut.
                swWalk(layer, -swHuge, -swHuge, swHuge, swHuge, if swRobloxMade(layer) then {} else nil)
            end
        end
    elseif root:IsA("LayerCollector") then
        if root.Enabled then
            swWalk(root, -swHuge, -swHuge, swHuge, swHuge, nil)
        end
    elseif not swHidden(root) then
        swVisit(root, -swHuge, -swHuge, swHuge, swHuge, nil)
    end
end
swOverlaps(swButtons, "buttons", false)
swOverlaps(swTexts, "texts", true)
-- The slots of a list share one name: one line says it for all of them, with how many they are.
local swCounts, swGroups, swGroupOf = { cut = 0, text = 0, overlap = 0 }, {}, {}
for _, issue in swIssues do
    swCounts[issue.kind] += 1
    local key = issue.kind .. "|" .. (issue.gui or (issue.a .. "|" .. issue.b))
    local group = swGroupOf[key]
    if group then
        group.count = (group.count or 1) + 1
        group.weight = math.max(group.weight, issue.weight)
    else
        swGroupOf[key] = issue
        table.insert(swGroups, issue)
    end
end
local swOrder = { cut = 1, text = 2, overlap = 3 }
table.sort(swGroups, function(a, b)
    if a.kind ~= b.kind then
        return swOrder[a.kind] < swOrder[b.kind]
    end
    return a.weight > b.weight
end)
local swList, swImageList = {}, {}
for _, group in swGroups do
    group.weight = nil
    if #swList < @LIMIT@ then
        table.insert(swList, group)
    end
end
for _, path in swImages do
    if #swImageList < @LIMIT@ then
        table.insert(swImageList, path)
    end
end
return { state = "ready", issues = swList, counts = swCounts, total = #swIssues, groups = #swGroups, images = #swImages, image_list = swImageList, checked = swChecked, parked = swParked, measured = swMeasured }
"#;

// --- run ---

pub struct Player {
    pub name: String,
    pub user_id: i64,
}

/// The first run plays on `data_dir`; other devices play on copies of it taken before that run,
/// under `temp`.
pub struct Stage {
    pub data_dir: PathBuf,
    pub temp: PathBuf,
    pub players: Vec<Player>,
    pub allow_http: bool,
}

#[derive(Debug)]
enum Stop {
    // `seconds`
    Cap,
    // `real_seconds`
    Budget,
    Engine(String),
    Log,
}

impl Stop {
    fn reason(&self) -> &'static str {
        match self {
            Stop::Cap => "game_time",
            Stop::Budget => "real_time",
            Stop::Engine(_) => "engine_stopped",
            Stop::Log => "lost_output",
        }
    }
}

#[derive(Default)]
struct Outcome {
    ok: bool,
    why: Option<String>,
    similar: Vec<String>,
    target: Option<String>,
    value: Option<Value>,
    layout: Option<Value>,
    note: Option<String>,
}

impl Outcome {
    fn done() -> Outcome {
        Outcome { ok: true, ..Default::default() }
    }

    fn fail(why: impl Into<String>) -> Outcome {
        Outcome { ok: false, why: Some(why.into()), ..Default::default() }
    }
}

#[derive(Default, Clone)]
struct Watched {
    from: Option<Value>,
    to: Option<Value>,
    changes: u32,
    values: Vec<Value>,
}

// A repeated step only reports the change count. A single action also needs the previous value.
struct WatchStart {
    initialized: bool,
    to: Option<Value>,
    changes: u32,
}

impl Watched {
    fn sample(&mut self, item: Option<&mut Value>) {
        let value = if let Some(error) = item.as_deref().and_then(|item| item["e"].as_str()) {
            let value = json!({ "error": plain(error) });
            if self.from.is_none() {
                self.to = Some(value);
                return;
            }
            value
        } else {
            item.and_then(|item| item.get_mut("v")).map(Value::take).unwrap_or_default()
        };
        // The first successful sample establishes the baseline, even if it returned nil.
        if self.from.is_none() {
            self.from = Some(value.clone());
            self.values.push(value.clone());
        } else if self.to.as_ref() != Some(&value) {
            self.changes += 1;
            if self.values.len() < 12 {
                self.values.push(value.clone());
            }
        }
        self.to = Some(value);
    }

    fn before_step(&self, times: u32) -> WatchStart {
        let to = if times > 1 { None } else { self.to.clone() };
        WatchStart { initialized: self.from.is_some(), to, changes: self.changes }
    }

    fn change(&self, before: &WatchStart, times: u32) -> Option<Value> {
        if self.changes > before.changes {
            Some(if times > 1 { json!(self.changes - before.changes) } else { json!([before.to, self.to]) })
        } else if !before.initialized && self.from.is_some() {
            Some(json!([Value::Null, self.to]))
        } else {
            None
        }
    }
}

struct Run<'a> {
    perf: Option<perf::Session>,
    visual: Option<visual::Session>,
    plan: &'a Plan,
    players: &'a [Player],
    environments: &'a [OnceCell<String>; MAX_PLAYERS],
    shared: Arc<Shared>,
    engine: Engine,
    started: Instant,
    frames: u64,
    // plan's `seconds`, raised slightly for the final reads
    cap: f64,
    log: PlayLog,
    stop: Option<Stop>,
    watch_chunk: Option<&'a str>,
    watched: Vec<Watched>,
    // `watch` values right before the current step acted, after it found its target
    base: Option<Vec<WatchStart>>,
    allowance: visual::Allowance,
    clock: pace::Clock,
    // a step waits for a condition
    waiting: bool,
}

// On Roblox a kicked player is gone; the engine keeps playing, so the run has to report it.
#[derive(Clone)]
struct Kick {
    // known when the engine names them or the run has one player
    player: Option<usize>,
    name: Option<String>,
    // "Player1", "Player2 (p2)" with several players, or "a player"
    who: String,
    message: String,
    time: f64,
}

impl Kick {
    fn text(&self) -> String {
        format!("the game kicked {}: {}", self.who, clip(&self.message, 200))
    }

    // an unnamed kick stops every player
    fn stops(&self, player: usize) -> bool {
        self.player.is_none_or(|kicked| kicked == player)
    }
}

/// Parses the engine's `Player:Kick` warning; only newer engines name the player.
pub fn kick_of(text: &str) -> Option<(Option<String>, String)> {
    kick_parts(text).map(|(name, message)| (name.map(str::to_string), message.to_string()))
}

fn kick_parts(text: &str) -> Option<(Option<&str>, &str)> {
    let rest = text.strip_prefix("[kiustudio] Player:Kick(\"")?;
    if let Some(end) = rest.rfind("\") on ") {
        let after = &rest[end + 6..];
        let name = after.split_once(": ").map_or(after, |(name, _)| name).trim();
        return Some(((!name.is_empty()).then_some(name), &rest[..end]));
    }
    let end = rest.rfind("\")")?;
    Some((None, &rest[..end]))
}

/// Asset download failures (403, 404, no network) come from the sandbox, not the game.
pub fn asset_failure(line: &LogLine) -> bool {
    line.source == "kiustudio" && line.text.contains("\" failed to load in \"")
}

/// What the game logs when a web call is refused with HTTP off.
pub fn http_refused(line: &LogLine) -> bool {
    line.kind != LogKind::Print && line.source != "kiustudio" && line.text.contains("HttpError: Aborted")
}

type AssetHooks = (fn(u64) -> Option<&'static str>, fn(&[u64]));

// Set once by the host of an authorized Play. Neither call waits or fetches.
static ASSET_HOOKS: std::sync::OnceLock<AssetHooks> = std::sync::OnceLock::new();
type AssetObserver = fn(&Doc, &[u64]);
static ASSET_OBSERVER: std::sync::OnceLock<AssetObserver> = std::sync::OnceLock::new();

#[allow(dead_code)]
pub(crate) fn register_asset_observer(observer: AssetObserver) {
    let _ = ASSET_OBSERVER.set(observer);
}

fn observe_assets(doc: &Doc, ids: &[u64]) {
    if let Some(observe) = ASSET_OBSERVER.get() {
        observe(doc, ids);
    }
}

// The live document and its script-created instances disappear on stop.
pub(crate) fn observe_runtime(shared: &Shared) {
    if let Some(observe) = ASSET_OBSERVER.get() {
        observe(shared.model.read().active(), &[]);
    }
}

/// `reason` names why an asset is missing in the words of the run's report ("pending" while it is
/// being fetched, None once delivered or when nothing asked for it). `prioritize` receives the ids
/// a capture shows. Without them a capture knows only what the engine's stores tell.
#[allow(dead_code)]
pub(crate) fn register_asset_callbacks(reason: fn(u64) -> Option<&'static str>, prioritize: fn(&[u64])) {
    let _ = ASSET_HOOKS.set((reason, prioritize));
}

// A reason is a short word of the report. Anything else from a hook is not passed on.
fn reason_word(name: &'static str) -> &'static str {
    let word = !name.is_empty() && name.len() <= 24
        && name.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_');
    if word { name } else { "unknown" }
}

fn asset_state(id: u64) -> Option<&'static str> {
    let (reason, _) = ASSET_HOOKS.get()?;
    reason(id).map(reason_word)
}

// Without an account nothing answers for the assets.
fn has_account() -> bool {
    ASSET_HOOKS.get().is_some()
}

fn prefer_assets(ids: &[u64]) {
    if let Some((_, prioritize)) = ASSET_HOOKS.get()
        && !ids.is_empty()
    {
        prioritize(ids);
    }
}

// The host's verdict on the asset, when it has one, instead of the status its channel answered with.
fn asset_cause(known: Option<&'static str>, text: &str) -> String {
    match known {
        Some(reason) if reason != "pending" => reason.to_string(),
        _ => asset_reason(text),
    }
}

// the line ends with e.g. "HTTP 403 (Forbidden)" or "Request failed"
fn asset_reason(text: &str) -> String {
    let reason = text.rsplit_once("\": ").map_or(text, |(_, reason)| reason).trim();
    let head = reason.get(..reason.len().min(512)).unwrap_or("").to_ascii_lowercase();
    // Refused before any request: what an authorized Play left out, not an answer of the network.
    if head.contains("outside the saved play scope") {
        return "outside".into();
    }
    if head.contains("not selected for this play") {
        return "not_selected".into();
    }
    let cached = head.contains("cached") || head.contains("negative cache") || head.contains(".fail");
    let prefix = if cached { "cached: " } else { "" };
    let status = head.split_once("http ").map(|(_, code)| code).unwrap_or(&head)
        .split(|ch: char| !ch.is_ascii_digit()).next().unwrap_or("");
    if status.len() == 3 && status.starts_with(['4', '5']) {
        return format!("{prefix}HTTP {status}");
    }
    let reason = if head.contains("empty body") || head.contains("empty response") || head.contains("empty asset") {
        "empty"
    } else if head == "forbidden" {
        "forbidden"
    } else if head.contains("timeout") || head.contains("timed out") {
        "timeout"
    } else if head == "request failed" {
        "request failed"
    } else {
        "unknown"
    };
    format!("{prefix}{reason}")
}

// The ids one report lists as failed. A place names at most this many.
const MAX_FAILED: usize = 16384;
// The failures without an asset id that one report tells.
const MAX_UNNAMED: usize = 32;

/// Why the process of a run may not serve another, whatever the run's verdict. For `play_serve` alone.
pub(crate) const FAULT: &str = "process_fault";
pub(crate) const ENGINE_FAULT: &str = "engine fault";
pub(crate) const GRAPHICS_FAULT: &str = "graphics fault";

// `Image "rbxassetid://123" failed to load in "Hud": http 403`
fn failed_asset(text: &str) -> Option<u64> {
    let (head, _) = text.split_once("\" failed to load in \"")?;
    kiu_mesh::asset_id(head.split_once('"')?.1).filter(|id| (1..=i64::MAX as u64).contains(id))
}

/// The failed asset ids of a Play that asked without an account, at the top of its report, for a
/// later request of only those. Absent when none failed.
pub fn asset_failures<'a>(logs: impl IntoIterator<Item = &'a PlayLog>, report: &mut Value) {
    let mut failed = BTreeMap::new();
    let mut lost = false;
    for log in logs {
        lost |= log.failed_lost;
        for (&id, (reason, tries)) in &log.failed {
            if failed.len() < MAX_FAILED || failed.contains_key(&id) {
                failed.entry(id).or_insert((reason.as_str(), 0)).1 += tries;
            } else {
                lost = true;
            }
        }
    }
    if failed.is_empty() && !lost {
        return;
    }
    let rows: Vec<Value> = failed.iter().map(|(id, (reason, tries))| {
        let mut row = json!({ "id": id, "reason": reason });
        if *tries > 1 {
            row["tries"] = json!(tries);
        }
        row
    }).collect();
    report["asset_failures"] = Value::Array(rows);
    report["asset_failures_truncated"] = json!(lost);
}

enum LogMode<'a> {
    Plain { player: &'a str, probe: Option<&'a engine::Wrapped> },
    Scripted { players: &'a [Player], now: f64 },
}

fn line_bytes(line: &LogLine) -> usize {
    line.source.len() + line.text.len()
}

#[derive(Default)]
struct Prints {
    lines: VecDeque<LogLine>,
    bytes: usize,
    dropped: usize,
}

impl Prints {
    fn record(&mut self, line: &LogLine, count: usize, budget: usize) {
        let size = line_bytes(line);
        if count == 0 || size > budget || line.source.len() > 1024 {
            self.dropped += 1;
            return;
        }
        while self.lines.len() >= count || self.bytes + size > budget {
            let Some(old) = self.lines.pop_front() else { break };
            self.bytes -= line_bytes(&old);
            self.dropped += 1;
        }
        self.bytes += size;
        self.lines.push_back(line.clone());
    }
}

pub struct PlayLog {
    cursor: u64,
    gap: bool,
    signals: Vec<LogLine>,
    signal_bytes: usize,
    signals_lost: usize,
    kicked: Vec<Kick>,
    kicks_seen: usize,
    kicks_lost: usize,
    pub assets: usize,
    reasons: Map<String, Value>,
    reasons_dropped: usize,
    // Each failed asset id with its first reason.
    // the first reason and the number of tries
    failed: BTreeMap<u64, (String, u64)>,
    failed_lost: bool,
    // What failed under an address that names no id.
    unnamed: Vec<Value>,
    unnamed_lost: usize,
    pub refused: usize,
    pub problems: engine::Problems,
    prints: Option<Prints>,
    muted: Option<Muted>,
    fault: Option<String>,
}

// One VM of an isolated world that runs the host's own code and no script of the game.
struct Muted {
    source: &'static str,
    // a line with one of these is about the host's code
    own: Vec<String>,
    // errors of the game, already logged in the world they happened in, that this VM will repeat
    relayed: VecDeque<String>,
    // an error that nothing explains yet: the engine logs its stack in the next line
    open: Option<String>,
}

enum Heard {
    Nothing,
    Fault(String),
    // not known to be the host's: reported like any other, never hidden
    Problem,
}

impl Muted {
    fn hear(&mut self, line: &LogLine) -> Heard {
        let own = |text: &str| self.own.iter().any(|mark| text.contains(mark.as_str()));
        if line.kind != LogKind::Error {
            return match self.open.take() {
                Some(error) if line.text.starts_with("Stack: ") => if own(&line.text) { Heard::Fault(error) } else { Heard::Problem },
                _ => Heard::Nothing,
            };
        }
        self.open = None;
        if let Some(index) = self.relayed.iter().position(|text| *text == line.text) {
            self.relayed.remove(index);
            return Heard::Nothing;
        }
        if own(&line.text) {
            return Heard::Fault(clip(&line.text, 1000));
        }
        self.open = Some(clip(&line.text, 1000));
        Heard::Problem
    }
}

impl PlayLog {
    pub fn new(limit: usize, full: bool) -> Self {
        Self {
            cursor: 0, gap: false, signals: Vec::new(), signal_bytes: 0, signals_lost: 0,
            kicked: Vec::new(), kicks_seen: 0, kicks_lost: 0, assets: 0, reasons: Map::new(), reasons_dropped: 0,
            failed: BTreeMap::new(), failed_lost: false, unnamed: Vec::new(), unnamed_lost: 0,
            refused: 0, problems: engine::Problems::new(limit), prints: full.then(Prints::default),
            muted: None, fault: None,
        }
    }

    /// Leaves out what one VM logs, except for its errors. One of the host's own code, which has one of
    /// the `own` marks in its text or its stack, becomes the `fault`.
    fn mute(&mut self, source: &'static str, own: Vec<String>) {
        self.muted = Some(Muted { source, own, relayed: VecDeque::new(), open: None });
    }

    /// The errors of the game that the muted VM may repeat from now on, each of them once.
    fn relay(&mut self, errors: VecDeque<String>) {
        if let Some(muted) = &mut self.muted {
            muted.relayed = errors;
        }
    }

    fn fault(&self) -> Option<&str> {
        self.fault.as_deref()
    }

    fn drain(&mut self, shared: &Shared, mode: LogMode<'_>) {
        let output = shared.output.lock();
        let last = output.last_seq();
        if last == self.cursor {
            return;
        }
        if last < self.cursor {
            self.gap = true;
            self.problems.break_stack();
            self.cursor = 0;
        }
        let lines = output.lines();
        let first = lines.partition_point(|line| line.seq <= self.cursor);
        for line in lines.iter().skip(first) {
            self.record(line, &mode);
        }
        if last != self.cursor {
            self.gap = true;
            self.problems.break_stack();
            self.cursor = last;
        }
    }

    fn record(&mut self, line: &LogLine, mode: &LogMode<'_>) {
        if line.seq != self.cursor.saturating_add(1) {
            self.gap = true;
            self.problems.break_stack();
        }
        self.cursor = line.seq;
        let (marker, time) = match mode {
            LogMode::Scripted { now, .. } => (engine::any_marker(line), *now),
            LogMode::Plain { probe, .. } => (probe.is_some_and(|w| w.is_marker(line)), line.time),
        };
        if marker && !matches!(line.kind, LogKind::Error | LogKind::Warn) {
            // Replies must be read whole, independently of the display budgets.
            let size = line_bytes(line);
            if self.signals.len() >= 64 || self.signal_bytes + size > 2 * 1024 * 1024 {
                self.signals_lost += 1;
            } else {
                self.signal_bytes += size;
                self.signals.push(line.clone());
            }
            return;
        }
        if let Some(muted) = &mut self.muted && line.source == muted.source {
            match muted.hear(line) {
                Heard::Nothing => return,
                Heard::Fault(text) => {
                    self.fault.get_or_insert(text);
                    return;
                }
                Heard::Problem => {}
            }
        }
        let kick = kick_parts(&line.text);
        if let Some((name, message)) = kick {
            self.kicks_seen += 1;
            self.kick(mode, name, message, time);
        }
        if asset_failure(line) {
            self.assets += 1;
            let id = failed_asset(&line.text);
            let reason = asset_cause(id.and_then(asset_state), &line.text);
            if let Some(id) = id {
                if self.failed.len() < MAX_FAILED || self.failed.contains_key(&id) {
                    self.failed.entry(id).or_insert_with(|| (reason.clone(), 0)).1 += 1;
                } else {
                    self.failed_lost = true;
                }
            } else {
                self.record_unnamed(visual::unnamed_failure(&line.text, &reason));
            }
            if let Some(count) = self.reasons.get_mut(&reason) {
                *count = json!(count.as_u64().unwrap_or(0) + 1);
            } else if self.reasons.len() < 64 {
                self.reasons.insert(reason, json!(1));
            } else {
                self.reasons_dropped += 1;
            }
            return;
        }
        if http_refused(line) {
            self.refused += 1;
            return;
        }
        if kick.is_some() || (line.source == "kiustudio" && line.text.contains("engine gaps touched")) {
            return;
        }
        self.problems.record(line, time);
        if let Some(prints) = &mut self.prints
            && line.source != "kiustudio"
            && (line.kind == LogKind::Print || (line.kind == LogKind::Info && !line.text.starts_with("Stack: ")))
        {
            prints.record(line, 2000, 1024 * 1024);
        }
    }

    fn record_unnamed(&mut self, row: Value) {
        if self.unnamed.contains(&row) {
            return;
        }
        if self.unnamed.len() < MAX_UNNAMED {
            self.unnamed.push(row);
        } else {
            self.unnamed_lost += 1;
        }
    }

    fn kick(&mut self, mode: &LogMode<'_>, name: Option<&str>, message: &str, time: f64) {
        let (player, name, many) = match mode {
            LogMode::Plain { player, .. } => (None, Some(name.unwrap_or(player)), false),
            LogMode::Scripted { players, .. } => {
                let index = match name {
                    Some(name) => players.iter().position(|p| p.name == name),
                    None => (players.len() == 1).then_some(0),
                };
                (index, name.or_else(|| index.map(|i| players[i].name.as_str())), players.len() > 1)
            }
        };
        let scripted = matches!(mode, LogMode::Scripted { .. });
        if self.kicked.iter().any(|k| k.player == player && k.name.as_deref() == name && (scripted || k.message == message)) {
            return;
        }
        if self.kicked.len() >= 32 {
            self.kicks_lost += 1;
            return;
        }
        if name.is_some_and(|s| s.chars().nth(256).is_some()) || (!scripted && message.chars().nth(4096).is_some()) {
            self.kicks_lost += 1;
        }
        let name = name.map(|s| clip(s, 256));
        let who = match (&name, player) {
            (Some(name), Some(index)) if many => format!("{name} (p{})", index + 1),
            (Some(name), _) => name.clone(),
            _ => "a player".to_string(),
        };
        self.kicked.push(Kick { player, name, who, message: clip(message, if scripted { 300 } else { 4096 }), time });
    }

    fn take_signal(&mut self, matches: impl Fn(&LogLine) -> bool) -> Option<LogLine> {
        let index = self.signals.iter().position(matches)?;
        let line = self.signals.remove(index);
        self.signal_bytes -= line_bytes(&line);
        Some(line)
    }

    pub fn poll(&mut self, shared: &Shared, player: &str, probe: Option<&engine::Wrapped>) -> Option<Finished> {
        self.drain(shared, LogMode::Plain { player, probe });
        let probe = probe?;
        let line = self.take_signal(|line| probe.is_marker(line))?;
        probe.finished(std::slice::from_ref(&line))
    }

    pub fn plain_kicks(&self) -> Vec<Value> {
        self.kicked.iter().map(|k| json!({ "player": k.name, "message": k.message })).collect()
    }

    pub fn output(&self) -> (Vec<Value>, usize) {
        let Some(prints) = &self.prints else { return (Vec::new(), 0) };
        let lines: Vec<_> = prints.lines.iter().collect();
        let (shown, dropped) = engine::lines_json(&lines, 100);
        (shown, dropped + prints.dropped)
    }

    pub fn interrupted(&self) -> bool {
        self.gap || self.signals_lost != 0
    }

    pub fn incomplete(&self) -> bool {
        self.interrupted() || self.kicks_lost != 0 || self.problems.ungrouped() != 0
    }

    pub fn annotate(&self, report: &mut Value) {
        if self.assets > 0 {
            report["assets_failed_why"] = json!(self.reasons);
            if self.reasons_dropped > 0 {
                report["assets_failed_why_dropped"] = json!(self.reasons_dropped);
            }
        }
        if !self.unnamed.is_empty() {
            report["assets_failed_no_id"] = json!(self.unnamed);
            if self.unnamed_lost > 0 {
                report["assets_failed_no_id_omitted"] = json!(self.unnamed_lost);
            }
        }
        if self.incomplete() {
            report["ok"] = json!(false);
            report["log_incomplete"] = json!({
                "sequence_gap": self.gap, "signals_lost": self.signals_lost,
                "kicks_seen": self.kicks_seen, "kicks_incomplete": self.kicks_lost,
                "ungrouped": self.problems.ungrouped(), "errors_seen": self.problems.errors, "warnings_seen": self.problems.warnings
            });
            for key in ["summary", "stopped"] {
                report[key] = match report[key].as_str() {
                    Some(text) => json!(format!("{text} (incomplete log)")),
                    None => json!("incomplete log"),
                };
            }
        }
    }
}

fn clip(text: &str, max: usize) -> String {
    if text.char_indices().nth(max).is_none() {
        return text.to_string();
    }
    let cut: String = text.chars().take(max.saturating_sub(1)).collect();
    format!("{cut}…")
}

// drops our chunk's "step:1: " prefix, keeping the line number past line 1
fn plain(message: &str) -> String {
    let first = message.lines().next().unwrap_or("").trim();
    match engine::split_place(first) {
        (Some(script), Some(line), text) if [CHUNK_NAME, HELPER].iter().any(|name| script == *name || script.ends_with(&format!("\"{name}\"]"))) => {
            if line > 1 { format!("line {line}: {text}") } else { text }
        }
        _ => first.to_string(),
    }
}

const MAX_GAP_ROWS: usize = 8192;

// A comparison hint for the same executable. Sort borrowed fields, never the displayed rows.
fn gap_signature(snapshot: &Value, touched: impl Fn(&Value) -> bool) -> Option<u64> {
    use std::hash::{DefaultHasher, Hash, Hasher};

    let rows = snapshot["gaps"].as_array()?;
    let fired = snapshot["events_fired"].as_array()?;
    if rows.len() > MAX_GAP_ROWS || fired.len() > MAX_GAP_ROWS {
        return None;
    }
    if fired.iter().any(|name| name.as_str().is_some_and(|s| s.len() > 1024)) {
        return None;
    }
    api_diagnostics::fired_count(snapshot)?;
    let mut keys = Vec::with_capacity(rows.len());
    for row in rows {
        let include = touched(row);
        let key = api_diagnostics::gap_key(row, !include)?;
        if include {
            keys.push(key);
        }
    }
    keys.sort_unstable();
    let mut hash = DefaultHasher::new();
    keys.hash(&mut hash);
    Some(hash.finish())
}

fn touched_gaps(mut snapshot: Value, perf: Option<&mut Value>) -> Vec<Value> {
    let own = format!("{HELPER}:");
    let touched = |gap: &Value| gap["scripts"].as_object()
        .is_none_or(|places| places.is_empty() || places.keys().any(|place| !place.starts_with(&own)));
    let signature = perf.as_ref().and_then(|_| gap_signature(&snapshot, touched));
    let mut items = match snapshot.get_mut("gaps").map(Value::take) {
        Some(Value::Array(items)) => items,
        _ => Vec::new(),
    };
    items.retain(touched);
    if let Some(report) = perf && (signature.is_none() || !items.is_empty()) {
        report["gap_signature"] = json!(signature.map(|hash| format!("{hash:016x}")));
    }
    items
}

/// Whether reading this unimplemented member can change the GUI layout from Roblox's, e.g. a UI
/// scaled from `GuiService.ViewportDisplaySize`, which only has its default here.
pub fn layout_gap(class: &str, member: &str) -> bool {
    let has = |words: &[&str]| words.iter().any(|word| member.contains(word));
    match class {
        "GuiService" => has(&["Viewport", "Display", "Inset", "SafeZone"]),
        "TextService" => true,
        "Camera" => member.starts_with("Viewport"),
        "ScreenGui" | "LayerCollector" | "GuiBase2d" | "GuiObject" | "Frame" | "ScrollingFrame" | "CanvasGroup" | "TextLabel" | "TextButton" | "TextBox" | "ImageLabel" | "ImageButton" => {
            has(&["Size", "Position", "Anchor", "Inset", "SafeArea", "Bounds", "Fits", "Scaled", "Wrap", "Truncate", "Canvas", "Clip", "LineHeight", "Font"])
        }
        _ => class.starts_with("UI"),
    }
}

// e.g. "GuiService.ViewportDisplaySize (Ui.State:16)", with the first place that touched it
fn layout_gaps(items: &[Value]) -> Vec<String> {
    let own = format!("{HELPER}:");
    items
        .iter()
        .filter(|gap| layout_gap(gap["class"].as_str().unwrap_or(""), gap["member"].as_str().unwrap_or("")))
        .take(4)
        .map(|gap| {
            let name = format!("{}.{}", gap["class"].as_str().unwrap_or("?"), gap["member"].as_str().unwrap_or("?"));
            match gap["scripts"].as_object().and_then(|places| places.keys().find(|place| !place.starts_with(&own))) {
                Some(place) => format!("{name} ({place})"),
                None => name,
            }
        })
        .collect()
}

fn round(value: f64) -> f64 {
    (value * 100.0).round() / 100.0
}

fn strings(value: &Value) -> Vec<String> {
    value.as_array().map(|items| items.iter().filter_map(|i| i.as_str().map(str::to_string)).collect()).unwrap_or_default()
}

// defines p1..pN, player, gui and character for user code
fn player_env(players: &[Player], player: usize) -> String {
    let mut out = String::from("local swPlayers = game:GetService(\"Players\") ");
    for (index, who) in players.iter().enumerate() {
        out.push_str(&format!("local p{} = swPlayers:GetPlayerByUserId({}) ", index + 1, who.user_id));
    }
    out.push_str(&format!("local player = p{} local gui = player and player:FindFirstChildOfClass(\"PlayerGui\") local character = player and player.Character ", player + 1));
    out
}

static NAMES_LINE: LazyLock<String> = LazyLock::new(|| engine::one_line(NAMES_LIB));
static GUI_LINE: LazyLock<String> = LazyLock::new(|| engine::one_line(GUI_LIB));

fn gui_setup(env: &str, top: f32, width: f32, height: f32) -> String {
    let (head, tail) = GUI_LINE.split_once("@TOP@, @WIDTH@, @HEIGHT@").expect("viewport in GUI helper");
    let view = format!("{top}, {width}, {height}");
    [env, " ", NAMES_LINE.as_str(), " ", head, view.as_str(), tail].concat()
}

fn watch_chunk(plan: &Plan, players: &[Player]) -> Option<String> {
    use std::fmt::Write;

    if plan.watch.is_empty() {
        return None;
    }
    const START: &str = "local swOut = {} local function swTake(index, check) local ok, value = pcall(check) swOut[index] = if ok then { v = value } else { e = tostring(value) } end\n";
    let env = player_env(players, 0);
    let bytes: usize = plan.watch.iter().map(|(_, code)| env.len() + code.len() + "swTake(20, function() \nend)\n".len()).sum();
    let mut chunk = String::with_capacity(START.len() + bytes + "return swOut".len());
    chunk.push_str(START);
    for (index, (_, code)) in plan.watch.iter().enumerate() {
        writeln!(chunk, "swTake({}, function() {env}{code}\nend)", index + 1).unwrap();
    }
    chunk.push_str("return swOut");
    Some(chunk)
}

// Commands have no timestamps. With pictures, date them at most one short step late.
fn step_batch(
    frames: u32, pictures: bool, mut step: impl FnMut(u32) -> Result<u32, String>,
    mut collect: impl FnMut(u32),
) -> Result<u32, (u32, String)> {
    let mut done = 0;
    while done < frames {
        let left = frames - done;
        let part = if pictures { left.min(CHUNK) } else { left };
        let n = step(part).map_err(|error| (done, error))?;
        if n > part {
            return Err((done, format!("stepped {n} of {part} requested frames")));
        }
        done += n;
        if pictures {
            collect(done);
        }
        if n != part {
            break;
        }
    }
    Ok(done)
}

impl<'a> Run<'a> {
    fn now(&self) -> f64 {
        self.frames as f64 * FRAME
    }

    fn touch(&self) -> bool {
        self.shared.emulation.lock().touch
    }

    fn drain(&mut self) {
        let now = self.now();
        self.log.drain(&self.shared, LogMode::Scripted { players: self.players, now });
        if self.log.interrupted() && self.stop.is_none() {
            self.stop = Some(Stop::Log);
        }
    }

    fn time_left(&self) -> Duration {
        (Duration::from_secs_f64(self.plan.real) + self.allowance.used()).saturating_sub(self.started.elapsed())
    }

    fn running(&mut self) -> bool {
        if self.stop.is_none() && self.time_left().is_zero() {
            self.stop = Some(Stop::Budget);
        }
        self.stop.is_none()
    }

    fn remaining(&self) -> u32 {
        ((self.cap / FRAME).round() as u64).saturating_sub(self.frames) as u32
    }

    fn can_advance(&mut self) -> bool {
        if self.running() && self.remaining() == 0 {
            self.stop = Some(Stop::Cap);
        }
        self.stop.is_none()
    }

    // Pollers must see replies from a short final batch. Timed work checks its own target.
    fn advance(&mut self, frames: u32) -> bool {
        if frames == 0 {
            return self.running();
        }
        if !self.can_advance() {
            return false;
        }
        // Keep paced batches within the one-second sleep below, including long holds.
        let batch = self.plan.speed.map_or(600, |speed| (speed / FRAME).clamp(1.0, 600.0) as u32);
        let frames = frames.clamp(1, self.remaining().min(batch));
        let began = Instant::now();
        // The profiler times the engine, not the network.
        let brake = if self.perf.is_some() { None } else {
            let others = || if self.waiting { kiu_engine::assets::queue_size(&self.shared) } else { 0 };
            self.clock.brake(others)
        };
        let frames = if brake.is_some() { 1 } else { frames };
        if let Some(session) = &mut self.perf {
            session.before_step();
        }
        let start = self.frames;
        let stepped = step_batch(frames, self.visual.is_some(), |part| self.engine.step(part), |done| {
            if let Some(visual) = &mut self.visual {
                visual.collect_effects(&self.shared, (start + u64::from(done)) as f64 * FRAME);
            }
        });
        match stepped {
            Ok(done) => {
                if let Some(session) = &mut self.perf {
                    session.after_step(&self.engine, done);
                }
                self.frames += u64::from(done);
                if let Some(visual) = &mut self.visual {
                    visual.warm_hud(&self.shared);
                }
                if done != frames {
                    self.stop = Some(Stop::Engine(format!("stepped {done} of {frames} frames")));
                }
            }
            Err((done, error)) => {
                self.frames += u64::from(done);
                self.stop = Some(Stop::Engine(error));
                return false;
            }
        }
        self.drain();
        if self.stop.is_none() && let Some(each) = brake {
            let paced = self.plan.speed.map_or(0.0, |speed| f64::from(frames) * FRAME / speed);
            let limit = began.elapsed() + self.time_left() + self.allowance.left();
            self.clock.rest(began, each.min(limit), Duration::from_secs_f64(paced));
        }
        if self.stop.is_none() && let Some(speed) = self.plan.speed {
            // Time held for a download is not time the game has to catch up.
            let elapsed = (self.started.elapsed() - self.clock.held).as_secs_f64();
            let ahead = (self.now() / speed).min(self.plan.real) - elapsed;
            if ahead > 0.0 {
                std::thread::sleep(Duration::from_secs_f64(ahead.min(1.0)).min(self.time_left()));
            }
        }
        self.running()
    }

    fn pass(&mut self, seconds: f64) -> bool {
        let frames = if seconds > 0.0 { (seconds / FRAME).round().max(1.0) as u64 } else { 0 };
        let end = self.frames + frames;
        let mut sampled = self.frames;
        while self.frames < end {
            if !self.advance((end - self.frames).min(60) as u32) {
                return false;
            }
            if self.frames - sampled >= 60 {
                sampled = self.frames;
                self.sample();
            }
        }
        self.running()
    }

    fn take(&mut self, token: &str) -> Option<String> {
        let line = self.log.take_signal(|line| line.text.starts_with(token))?;
        Some(line.text[token.len()..].to_string())
    }

    fn stopped(&self) -> Option<String> {
        Some(match self.stop.as_ref()? {
            Stop::Cap => format!("the run reached its cap of {} s of game time (seconds)", self.plan.seconds),
            Stop::Budget => format!("the run used its {} s of real time (real_seconds) after {:.1} s of game time", self.plan.real, self.now()),
            Stop::Engine(error) => format!("the engine stopped: {error}"),
            Stop::Log => "the output lost lines or replies".to_string(),
        })
    }

    // Only the lookup source is constant. The game resolves the current player and character each time.
    fn env(&self, player: usize) -> &'a str {
        self.environments[player].get_or_init(|| player_env(self.players, player))
    }

    fn gui_lib(&self, player: usize) -> String {
        let [width, height] = *self.shared.viewport.lock();
        let top = if self.shared.core_gui.lock().topbar { kiu_engine::TOPBAR_HEIGHT } else { 0.0 };
        gui_setup(self.env(player), top, width, height)
    }

    fn names_lib(&self, player: usize) -> String {
        [self.env(player), " ", NAMES_LINE.as_str()].concat()
    }

    // `patience` is game seconds for code that yields
    fn eval(&mut self, side: Side, player: usize, setup: &str, code: &str, patience: f64) -> Result<Value, String> {
        self.eval_as(CHUNK_NAME, side, player, setup, code, patience)
    }

    fn ask(&mut self, side: Side, player: usize, setup: &str, code: &str, patience: f64) -> Result<Value, String> {
        self.eval_as(HELPER, side, player, setup, code, patience)
    }

    fn eval_as(&mut self, chunk: &str, side: Side, player: usize, setup: &str, code: &str, patience: f64) -> Result<Value, String> {
        if !self.running() {
            return Err(self.stopped().unwrap());
        }
        let started = Instant::now();
        let wrapped = engine::wrap_body(setup, code);
        let reply = REPLY.min(self.time_left());
        if reply.is_zero() {
            self.stop = Some(Stop::Budget);
            return Err(self.stopped().unwrap());
        }
        let first = match side {
            Side::Server => self.engine.run(&wrapped.code, RunTarget::Server, chunk, reply),
            Side::Client => self.engine.run_client(player, &wrapped.code, chunk, reply),
        };
        self.drain();
        let limit = self.now() + patience;
        loop {
            if let Some(line) = self.log.take_signal(|line| wrapped.is_marker(line)) {
                return match wrapped.finished(std::slice::from_ref(&line)) {
                    Some(Finished::Returned(value)) => Ok(value),
                    Some(Finished::Failed { message, .. }) => Err(plain(&message)),
                    None => Err("the result could not be read".into()),
                };
            }
            if let Err(message) = &first {
                return Err(plain(message));
            }
            if self.now() >= limit {
                let real_ms = started.elapsed().as_millis();
                return Err(format!("it was still running after {patience} s of game time ({real_ms} ms real). For asynchronous work, adjust the step timeout or use speed=1"));
            }
            if !self.advance(1) {
                return Err(self.stopped().unwrap_or_else(|| "the run stopped".into()));
            }
        }
    }

    // retried until ready or timed out, since a button may not exist yet or a prompt be disabled
    fn lookup(&mut self, step: &Step, side: Side, setup: &str, code: &str) -> Result<Value, Outcome> {
        let limit = self.now() + step.timeout.unwrap_or(STEP_TIMEOUT);
        loop {
            let found = self.ask(side, step.player, setup, code, 2.0).map_err(|error| Outcome::fail(format!("the lookup failed: {error}")))?;
            match found["state"].as_str() {
                Some("wait") | Some("none") if self.now() < limit && self.advance(CHUNK) && self.can_advance() => {}
                _ => return Ok(found),
            }
        }
    }

    fn missing(&self, found: &Value, what: &str, query: &str, listed: &str) -> Outcome {
        let mut outcome = match found["state"].as_str() {
            Some("ambiguous") => Outcome::fail(format!("{} {what}s match {query:?}; name one by a longer path", found["count"].as_u64().unwrap_or(2))),
            Some("wait") => Outcome::fail(format!("{}: {}", found["path"].as_str().unwrap_or(query), found["why"].as_str().unwrap_or("it is not ready"))),
            _ => match found["why"].as_str() {
                Some(why) => Outcome::fail(why),
                None => Outcome::fail(format!("no {what} matches {query:?}")),
            },
        };
        outcome.similar = strings(&found["options"]);
        if outcome.similar.is_empty() {
            outcome.similar = strings(&found["similar"]);
        }
        if found["state"] == "none" && found["why"].is_null() {
            let why = outcome.why.take().unwrap_or_default();
            outcome.why = Some(if outcome.similar.is_empty() { format!("{why}; {listed}") } else { why });
        }
        if let Some(stopped) = self.stopped() {
            outcome.why = Some(format!("{}; {stopped}", outcome.why.take().unwrap_or_default()));
        }
        outcome.target = found["path"].as_str().map(str::to_string);
        outcome
    }

    // Never leave a release or text event for a later probe to deliver.
    fn input<const N: usize>(&mut self, player: usize, events: [UiInput; N], frames: u32) -> Result<(), String> {
        if !self.can_advance() {
            return Err(self.stopped().unwrap());
        }
        if player > 0 {
            self.shared.client_events.lock().extend(events.into_iter().map(|event| (player, event)));
        } else {
            self.shared.ui_events.lock().extend(events);
        }
        let end = self.frames + u64::from(frames);
        while self.frames < end {
            if !self.advance((end - self.frames) as u32) {
                if player > 0 {
                    self.shared.client_events.lock().clear();
                } else {
                    self.shared.ui_events.lock().clear();
                }
                return Err(self.stopped().unwrap());
            }
        }
        Ok(())
    }

    // x, y as scripts read them (AbsolutePosition); a finger on touch devices, else left mouse
    fn press(&mut self, player: usize, x: f64, y: f64) -> Result<(), String> {
        let top = if self.shared.core_gui.lock().topbar { kiu_engine::TOPBAR_HEIGHT } else { 0.0 };
        self.viewport_press(player, x as f32, y as f32 + top)
    }

    fn viewport_press(&mut self, player: usize, x: f32, y: f32) -> Result<(), String> {
        if self.touch() {
            let touch = |phase| UiInput::Touch { id: 1, phase, x, y, processed: false };
            self.input(player, [touch(TouchPhase::Begin)], 1)?;
            self.input(player, [touch(TouchPhase::End)], 2)
        } else {
            let button = |down| UiInput::MouseButton { button: 1, down, x, y, processed: false };
            self.input(player, [UiInput::MouseMove { x, y, dx: 0.0, dy: 0.0 }, button(true)], 1)?;
            self.input(player, [button(false)], 2)
        }
    }

    fn fired(&mut self, token: &str, frames: u32) -> Option<String> {
        for _ in 0..frames {
            if let Some(rest) = self.take(token) {
                return Some(rest);
            }
            if !self.advance(1) {
                break;
            }
        }
        self.take(token)
    }

    fn click(&mut self, step: &Step, query: &str) -> Outcome {
        let token = engine::token();
        let setup = self.gui_lib(step.player);
        let code = CLICK.replace("@QUERY@", &luau_string(query)).replace("@TOKEN@", &luau_string(&token));
        let found = match self.lookup(step, Side::Client, &setup, &code) {
            Ok(found) => found,
            Err(outcome) => return outcome,
        };
        if found["state"] != "ready" {
            let listed = if found["visible"].as_u64() == Some(0) { "no button is visible in the PlayerGui" } else { "see similar for the visible buttons" };
            return self.missing(&found, "GUI object", query, listed);
        }
        let (x, y) = (found["x"].as_f64().unwrap_or(0.0), found["y"].as_f64().unwrap_or(0.0));
        let path = found["path"].as_str().unwrap_or(query).to_string();
        self.mark(step.times);
        if let Err(error) = self.press(step.player, x, y) {
            return Outcome { target: Some(path), ..Outcome::fail(error) };
        }
        let mut outcome = match self.fired(&token, 10) {
            Some(_) => Outcome::done(),
            None => Outcome::fail(format!("the press reached the screen at ({x:.0}, {y:.0}) but {path}.{} did not fire", found["signal"].as_str().unwrap_or("MouseButton1Click"))),
        };
        outcome.target = Some(path);
        outcome.note = found["note"].as_str().map(str::to_string);
        outcome
    }

    fn text(&mut self, step: &Step, text: &str, into: &str) -> Outcome {
        let token = engine::token();
        let setup = self.gui_lib(step.player);
        let code = TEXT.replace("@QUERY@", &luau_string(into)).replace("@TOKEN@", &luau_string(&token));
        let found = match self.lookup(step, Side::Client, &setup, &code) {
            Ok(found) => found,
            Err(outcome) => return outcome,
        };
        if found["state"] != "ready" {
            let listed = if found["visible"].as_u64() == Some(0) { "no TextBox is visible in the PlayerGui" } else { "see similar for the visible TextBoxes" };
            return self.missing(&found, "TextBox", into, listed);
        }
        let path = found["path"].as_str().unwrap_or(into).to_string();
        self.mark(step.times);
        let enter = |down| UiInput::Key { code: "Return".into(), down, processed: false };
        let typed = self.press(step.player, found["x"].as_f64().unwrap_or(0.0), found["y"].as_f64().unwrap_or(0.0))
            .and_then(|_| self.input(step.player, [UiInput::Text(text.to_string())], 1))
            .and_then(|_| self.input(step.player, [enter(true)], 1))
            .and_then(|_| self.input(step.player, [enter(false)], 1));
        if let Err(error) = typed {
            return Outcome { target: Some(path), ..Outcome::fail(error) };
        }
        let mut outcome = match self.fired(&token, 10).and_then(|rest| serde_json::from_str::<Value>(&rest).ok()) {
            Some(lost) if lost["text"].as_str() == Some(text) || (text.is_empty() && lost["text"].as_str().is_none_or(str::is_empty)) => Outcome::done(),
            Some(lost) if lost["text"].is_null() => Outcome::fail(format!("{path} never took the focus (FocusLost fired without Focused)")),
            Some(lost) => Outcome::fail(format!("{path} held {} instead of {text:?} when it lost the focus", lost["text"])),
            None => Outcome::fail(format!("{path} was pressed but it did not take the focus and lose it with Enter")),
        };
        outcome.target = Some(path);
        outcome
    }

    fn key_name(key: &str) -> String {
        let lower = key.trim().to_ascii_lowercase();
        let named = match lower.as_str() {
            "0" => "Zero",
            "1" => "One",
            "2" => "Two",
            "3" => "Three",
            "4" => "Four",
            "5" => "Five",
            "6" => "Six",
            "7" => "Seven",
            "8" => "Eight",
            "9" => "Nine",
            "enter" => "Return",
            "esc" => "Escape",
            "shift" => "LeftShift",
            "ctrl" | "control" => "LeftControl",
            "alt" => "LeftAlt",
            "spacebar" | " " => "Space",
            "del" => "Delete",
            _ => return key.trim().to_string(),
        };
        named.to_string()
    }

    // mouse buttons and fingers press at the middle of the screen
    fn hold(&mut self, player: usize, input: &str, hold: f64) -> Result<(), String> {
        let [width, height] = *self.shared.viewport.lock();
        let (x, y) = (width / 2.0, height / 2.0);
        let frames = (hold / FRAME).round().clamp(1.0, 3600.0) as u32;
        let button = match input.to_ascii_lowercase().as_str() {
            "mousebutton1" | "mouse1" => Some(1),
            "mousebutton2" | "mouse2" => Some(2),
            "mousebutton3" | "mouse3" => Some(3),
            _ => None,
        };
        if let Some(button) = button {
            let press = |down| UiInput::MouseButton { button, down, x, y, processed: false };
            self.input(player, [UiInput::MouseMove { x, y, dx: 0.0, dy: 0.0 }, press(true)], frames)?;
            self.input(player, [press(false)], 1)
        } else if input.eq_ignore_ascii_case("touch") {
            let touch = |phase| UiInput::Touch { id: 1, phase, x, y, processed: false };
            self.input(player, [touch(TouchPhase::Begin)], frames)?;
            self.input(player, [touch(TouchPhase::End)], 1)
        } else {
            let setup = self.names_lib(player);
            let found = self.ask(Side::Client, player, &setup, &KEY.replace("@KEY@", &luau_string(&Self::key_name(input))), 2.0)?;
            let Some(code) = found["code"].as_str().filter(|c| *c != "Unknown") else {
                let similar = strings(&found["similar"]);
                return Err(format!("{input:?} is not a KeyCode{}", if similar.is_empty() { String::new() } else { format!("; close names: {}", similar.join(", ")) }));
            };
            let key = |down| UiInput::Key { code: code.to_string(), down, processed: false };
            self.input(player, [key(true)], frames)?;
            self.input(player, [key(false)], 1)
        }
    }

    fn bound(&mut self, step: &Step, name: &str, hold: f64) -> Outcome {
        let setup = self.names_lib(step.player);
        let code = BOUND.replace("@NAME@", &luau_string(name)).replace("@HOLD@", &hold.max(FRAME).to_string());
        let found = match self.lookup(step, Side::Client, &setup, &code) {
            Ok(found) => found,
            Err(outcome) => return outcome,
        };
        match found["state"].as_str() {
            Some("fired") => {
                let ok = self.pass(hold.max(FRAME) + FRAME);
                Outcome { ok, why: self.stopped(), target: found["path"].as_str().map(str::to_string), ..Default::default() }
            }
            Some("bound") => {
                let inputs = strings(&found["inputs"]);
                // inputs look like "Enum.KeyCode.E" or "Enum.UserInputType.MouseButton1"; take the first we can send
                let sendable = inputs.iter().find_map(|input| {
                    let name = input.rsplit('.').next()?;
                    let pad = ["Button", "Thumbstick", "DPad", "Gamepad", "Mouse", "Accelerometer", "Gyro", "Focus", "TextInput", "InputMethod", "None", "Keyboard"].iter().any(|p| name.starts_with(p));
                    (!pad || name.starts_with("MouseButton")).then(|| name.to_string())
                });
                let Some(input) = sendable else {
                    return Outcome::fail(format!("{name} is bound to {} only, which this run cannot press", if inputs.is_empty() { "no input".into() } else { inputs.join(", ") }));
                };
                let ahead: Vec<String> = found["first"].as_object().into_iter().flatten().filter(|(key, _)| key.rsplit('.').next() == Some(input.as_str())).flat_map(|(_, names)| strings(names)).collect();
                let note = (!ahead.is_empty()).then(|| format!("{} is bound to {input} too and gets the press first; this action only runs if that handler returns Enum.ContextActionResult.Pass", ahead.join(", ")));
                match self.hold(step.player, &input, hold) {
                    Ok(()) => Outcome { ok: true, target: Some(format!("{input} ({})", found["name"].as_str().unwrap_or(name))), note, ..Default::default() },
                    Err(error) => Outcome::fail(error),
                }
            }
            _ => {
                let listed = if found["count"].as_u64() == Some(0) { "no ContextActionService action is bound and no InputAction exists on this client" } else { "see similar for the bound actions" };
                self.missing(&found, "bound action or InputAction", name, listed)
            }
        }
    }

    fn fire(&mut self, step: &Step, remote: &str, args: &str) -> Outcome {
        let setup = self.names_lib(step.player);
        let code = FIRE.replace("@NAME@", &luau_string(remote)).replace("@ARGS@", args);
        let limit = self.now() + step.timeout.unwrap_or(STEP_TIMEOUT);
        loop {
            // an InvokeServer the server never answers blocks until the step's timeout
            let mut found = match self.ask(Side::Client, step.player, &setup, &code, step.timeout.unwrap_or(STEP_TIMEOUT)) {
                Ok(found) => found,
                Err(error) if error.contains("still running") => return Outcome::fail(format!("{remote}:InvokeServer got no answer ({error}); is OnServerInvoke set on the server?")),
                Err(error) => return Outcome::fail(error),
            };
            match found["state"].as_str() {
                Some("ready") => {
                    let value = if found["invoked"] == true { Some(found["value"].take()) } else { None };
                    return Outcome { ok: true, target: found["path"].as_str().map(str::to_string), value, ..Default::default() };
                }
                Some("none") if self.now() < limit && self.advance(CHUNK) && self.can_advance() => {}
                _ => {
                    let listed = if found["count"].as_u64() == Some(0) { "the client sees no RemoteEvent or RemoteFunction" } else { "see similar" };
                    return self.missing(&found, "remote", remote, listed);
                }
            }
        }
    }

    fn prompt(&mut self, step: &Step, query: &str) -> Outcome {
        let token = engine::token();
        let timeout = step.timeout.unwrap_or(STEP_TIMEOUT);
        let setup = self.names_lib(step.player);
        let code = PROMPT.replace("@QUERY@", &luau_string(query)).replace("@TOKEN@", &luau_string(&token)).replace("@TIMEOUT@", &timeout.to_string());
        let found = match self.lookup(step, Side::Client, &setup, &code) {
            Ok(found) => found,
            Err(outcome) => return outcome,
        };
        if found["state"] != "ready" {
            let listed = if found["count"].as_u64() == Some(0) { "the Workspace has no ProximityPrompt" } else { "see similar" };
            return self.missing(&found, "ProximityPrompt", query, listed);
        }
        self.mark(step.times);
        let path = found["path"].as_str().unwrap_or(query).to_string();
        let limit = self.now() + timeout + found["hold"].as_f64().unwrap_or(0.0) + 1.0;
        let mut result = None;
        while result.is_none() && self.now() < limit {
            result = self.take(&token);
            if result.is_none() && !self.advance(2) {
                break;
            }
        }
        let mut outcome = match result.or_else(|| self.take(&token)).and_then(|rest| serde_json::from_str::<Value>(&rest).ok()) {
            Some(ended) if ended["ok"] == true => Outcome::done(),
            Some(ended) => Outcome::fail(format!("{path}: {}", ended["why"].as_str().unwrap_or("it was not triggered"))),
            None => Outcome::fail(format!("{path} was not triggered{}", self.stopped().map(|s| format!("; {s}")).unwrap_or_default())),
        };
        outcome.target = Some(path);
        outcome
    }

    fn until(&mut self, code: &str, side: Side, player: usize, timeout: f64) -> Result<f64, String> {
        self.waiting = true;
        let result = self.watch_for(code, side, player, timeout);
        self.waiting = false;
        result
    }

    // the error carries the condition's last value
    fn watch_for(&mut self, code: &str, side: Side, player: usize, timeout: f64) -> Result<f64, String> {
        let token = engine::token();
        let chunk = format!("local function swCheck() {}{code}\nend\n{}", self.env(player), WATCHER.replace("@TOKEN@", &luau_string(&token)).replace("@TIMEOUT@", &timeout.to_string()));
        if self.eval(side, player, "", &chunk, 2.0)? == true {
            return Ok(self.now());
        }
        let limit = self.now() + timeout + 1.0;
        let mut sampled = self.now();
        let kicks = self.log.kicked.len();
        loop {
            if let Some(rest) = self.take(&token) {
                if rest == "true" {
                    return Ok(self.now());
                }
                let last: Value = serde_json::from_str(&rest).unwrap_or(Value::Null);
                return Err(match last["error"].as_str() {
                    Some(error) => format!("not true after {timeout} s of game time; it last failed with: {}", plain(error)),
                    None => format!("not true after {timeout} s of game time; it was {}", if last["value"].is_null() { "nil".to_string() } else { last["value"].to_string() }),
                });
            }
            if self.now() >= limit {
                return Err(format!("not true after {timeout} s of game time"));
            }
            if !self.advance(CHUNK) {
                return Err(format!("not true when {}", self.stopped().unwrap_or_else(|| "the run stopped".into())));
            }
            // a kicked player is gone on Roblox, so their wait can never be met
            if let Some(kick) = self.log.kicked[kicks..].iter().find(|kick| kick.stops(player)) {
                return Err(format!("not true when {}", kick.text()));
            }
            if self.now() - sampled >= 1.0 {
                sampled = self.now();
                self.sample();
            }
        }
    }

    fn wait(&mut self, wait: &Wait, step: &Step, default_timeout: f64) -> Outcome {
        match wait {
            Wait::Seconds(seconds) => {
                if self.pass(*seconds) {
                    Outcome::done()
                } else {
                    Outcome::fail(self.stopped().unwrap_or_else(|| "the run stopped".into()))
                }
            }
            Wait::Until(code) => match self.until(&code.body, step.side, step.player, step.timeout.unwrap_or(default_timeout)) {
                Ok(_) => Outcome::done(),
                Err(why) => Outcome::fail(format!("wait: {why}")),
            },
        }
    }

    fn audit(&mut self, player: usize, root: &str) -> Result<Value, String> {
        let setup = self.gui_lib(player);
        let [left, up, right, down] = self.shared.emulation.lock().insets;
        let code = AUDIT
            .replace("@LEFT@", &left.to_string())
            .replace("@UP@", &up.to_string())
            .replace("@RIGHT@", &right.to_string())
            .replace("@DOWN@", &down.to_string())
            .replace("@ROOT@", &luau_string(root))
            .replace("@LIMIT@", &self.plan.shown(10).to_string());
        let mut found = self.ask(Side::Client, player, &setup, &code, 2.0)?;
        if found["state"] != "ready" {
            let similar = strings(&found["similar"]);
            return Err(format!("no GUI named {root:?} in the PlayerGui{}", if similar.is_empty() { String::new() } else { format!("; it has: {}", similar.join(", ")) }));
        }
        let mut report = json!({ "issues": found["total"], "checked": found["checked"] });
        let total = found["total"].as_u64().unwrap_or(0);
        if total > 0 {
            // per-kind counts only matter when the list was cut
            if found["groups"].as_u64().unwrap_or(total) as usize > found["issues"].as_array().map_or(0, Vec::len) {
                report["counts"] = found["counts"].take();
            }
            report["list"] = found["issues"].take();
        }
        // images often run past the edge on purpose; report a count, not issues
        let images = found["images"].as_u64().unwrap_or(0);
        if images > 0 {
            report["images_cut"] = json!(images);
            if self.plan.full {
                report["images_cut_list"] = found["image_list"].take();
            }
        }
        if found["parked"].as_u64().unwrap_or(0) > 0 && self.plan.full {
            report["off_screen"] = found["parked"].clone();
        }
        if found["checked"].as_u64() == Some(0) {
            report["note"] = json!(if root.is_empty() { "no GUI is visible on this player's screen" } else { "it is hidden (Visible or Enabled false): nothing was checked" });
        }
        if found["measured"] == false && found["checked"].as_u64() != Some(0) {
            report["text"] = json!(UNMEASURED);
        }
        Ok(report)
    }

    fn act(&mut self, index: usize, step: &Step, round: u32) -> Outcome {
        match &step.action {
            Action::Capture(spec) => {
                let now = self.now();
                let tick = step.video.map(|_| self.frames);
                let source = visual::Source::Play(&self.shared, &self.engine, now);
                match self.visual.as_mut().unwrap().capture(source, spec, index + 1, round, tick) {
                    Ok(frame) => Outcome { value: Some(frame), ..Outcome::done() },
                    Err(error) => Outcome::fail(error),
                }
            }
            Action::Point([x, y]) => {
                let [w,h] = *self.shared.viewport.lock();
                if !(0.0..w as f64).contains(x) || !(0.0..h as f64).contains(y) {
                    return Outcome::fail("click outside viewport");
                }
                match self.viewport_press(step.player, *x as f32, *y as f32) {
                    Ok(()) => Outcome::done(),
                    Err(error) => Outcome::fail(error),
                }
            }
            Action::World(path) => self.click_world(step, path),
            Action::Click(query) => self.click(step, query),
            Action::Prompt(query) => self.prompt(step, query),
            Action::Fire { remote, args } => self.fire(step, remote, args),
            Action::Key { key, hold } => match self.hold(step.player, key, *hold) {
                Ok(()) => Outcome::done(),
                Err(error) => Outcome::fail(error),
            },
            Action::Bound { name, hold } => self.bound(step, name, *hold),
            Action::Text { text, into } => self.text(step, text, into),
            Action::Wait(wait) => self.wait(wait, step, WAIT_TIMEOUT),
            Action::Run(code) => {
                let setup = self.env(step.player);
                match self.eval(step.side, step.player, setup, &code.body, step.timeout.unwrap_or(STEP_TIMEOUT)) {
                    Ok(value) => Outcome { ok: true, value: (!value.is_null()).then_some(value), ..Default::default() },
                    Err(error) => Outcome::fail(error),
                }
            }
            Action::Layout(root) => match self.audit(step.player, root) {
                Ok(report) => Outcome { ok: true, layout: Some(report), ..Default::default() },
                Err(error) => Outcome::fail(error),
            },
        }
    }

    fn sample(&mut self) {
        let Some(chunk) = self.watch_chunk else { return };
        if !self.running() {
            return;
        }
        let Ok(mut values) = self.eval(self.plan.side, 0, "", chunk, 2.0) else { return };
        for (index, watched) in self.watched.iter_mut().enumerate() {
            watched.sample(values.get_mut(index));
        }
    }

    // taken after the target is found, so waiting for it is not counted as the step's effect
    fn mark(&mut self, times: u32) {
        if self.base.is_none() && !self.plan.watch.is_empty() {
            self.sample();
            self.base = Some(self.watched.iter().map(|watch| watch.before_step(times)).collect());
        }
    }

    fn step(&mut self, index: usize, step: &Step) -> Result<(bool, Value), String> {
        let errors = self.log.problems.errors;
        self.sample();
        let started = self.watched.iter().map(|watch| watch.before_step(step.times)).collect();
        self.base = None;
        let quiet = matches!(step.action, Action::Wait(_) | Action::Layout(_) | Action::Capture(_));
        let every = step.every.unwrap_or(if quiet { 0.0 } else { SETTLE });
        let mut outcome = Outcome::done();
        let mut done = 0;
        let video_start = if step.video.is_some_and(|s| s.offset > 0) {
            self.visual.as_ref().and_then(|v| v.recording.as_ref()?.next_tick)
        } else {
            Some(self.frames)
        };
        for round in 0..step.times {
            if round > 0 {
                self.sample();
            }
            // A read or a zero wait can finish at the boundary. A new input cannot.
            if !self.running() || (!quiet && !self.can_advance()) {
                outcome = Outcome::fail(self.stopped().unwrap());
                break;
            }
            if let Some(schedule) = step.video {
                let Some(start) = video_start else {
                    outcome = Outcome::fail("previous video interval is missing");
                    break;
                };
                if let Err(why) = schedule.require_interval(start, round, self.frames, self.remaining()) {
                    outcome = Outcome::fail(why);
                    break;
                }
                if self.log.kicked.iter().any(|kick| kick.stops(step.player)) {
                    outcome = Outcome::fail("player left during video");
                    break;
                }
            }
            outcome = self.act(index, step, round);
            // Even an optional shot cannot resume a writer behind a stalled model reader.
            if self.visual.as_ref().is_some_and(|session| session.model_blocked) {
                return Err("capture timed out reading the model, Play terminated".into());
            }
            if outcome.ok && self.running() {
                if let Some(after) = &step.after {
                    outcome = Outcome { target: outcome.target.take(), value: outcome.value.take(), note: outcome.note.take(), ..self.wait(after, step, WAIT_TIMEOUT) };
                }
            }
            if outcome.ok && self.running() {
                if let (Some(schedule), Some(start)) = (step.video, video_start) {
                    // Include the last interval so the next step starts at the clip boundary.
                    let target = schedule.deadline(start, round + 1);
                    let result = video::advance_to(self.frames, target, |batch| {
                        if !self.advance(batch) {
                            return Err(self.stopped().unwrap_or_else(|| "video interrupted".into()));
                        }
                        if self.log.kicked.iter().any(|kick| kick.stops(step.player)) {
                            return Err("player left during video".into());
                        }
                        Ok(self.frames)
                    });
                    if let Err(error) = result {
                        outcome = Outcome::fail(error);
                    } else if let Some(recording) = self.visual.as_mut().and_then(|v| v.recording.as_mut()) {
                        recording.next_tick = Some(target);
                        recording.completed += 1;
                    }
                } else if let Some(expect) = &step.expect {
                    if let Err(why) = self.until(expect, step.side, step.player, step.timeout.unwrap_or(STEP_TIMEOUT)) {
                        outcome.ok = false;
                        outcome.why = Some(format!("expect: {why}"));
                    }
                } else if step.after.is_none() || round + 1 < step.times {
                    let last = round + 1 == step.times && index + 1 == self.plan.steps.len();
                    let delay = if last && step.every.is_none() {
                        every.min(f64::from(self.remaining()) * FRAME)
                    } else {
                        every
                    };
                    if !self.pass(delay) {
                        outcome.ok = false;
                        outcome.why = self.stopped();
                    }
                }
            }
            if !self.running() && outcome.ok {
                outcome.ok = false;
                outcome.why = self.stopped();
            }
            if !outcome.ok {
                break;
            }
            done += 1;
        }
        self.sample();
        self.drain();
        if !self.running() && outcome.ok {
            outcome.ok = false;
            outcome.why = self.stopped();
        }
        let before = self.base.take().unwrap_or(started);
        let mut entry = Map::new();
        entry.insert("i".into(), json!(index + 1));
        entry.insert(step.action.field().into(), step.action.label());
        entry.insert("ok".into(), json!(outcome.ok));
        if let Some(schedule) = step.video {
            entry.insert("video".into(), json!({
                "fps":schedule.fps, "requested":schedule.count, "start_tick":video_start,
                "expected_end_tick":video_start.map(|t| schedule.deadline(t, schedule.count)),
                "completed_intervals":done,
            }));
        }
        if step.player > 0 {
            entry.insert("as".into(), json!(step.player + 1));
        }
        if step.times > 1 {
            entry.insert("times".into(), json!(step.times));
            if done < step.times {
                entry.insert("done".into(), json!(done));
            }
        }
        if step.optional && !outcome.ok {
            entry.insert("optional".into(), json!(true));
        }
        if let Some(why) = &outcome.why {
            entry.insert("why".into(), json!(clip(why, 400)));
        }
        if !outcome.similar.is_empty() {
            entry.insert("similar".into(), json!(outcome.similar));
        }
        if let Some(note) = &outcome.note {
            entry.insert("note".into(), json!(note));
        }
        // the real target when the step matched it by text or a partial name
        let named = match &step.action {
            Action::Click(query) | Action::Prompt(query) | Action::Fire { remote: query, .. } | Action::Text { into: query, .. } => Some(query.to_ascii_lowercase()),
            _ => None,
        };
        if let Some(target) = &outcome.target {
            let lower = target.to_ascii_lowercase();
            if self.plan.full || named.is_none_or(|n| !(lower == n || lower.ends_with(&format!(".{n}")))) {
                entry.insert("target".into(), json!(target));
            }
        }
        if let Some(value) = outcome.value {
            entry.insert("value".into(), self.shorten(value));
        }
        if let Some(layout) = outcome.layout {
            entry.insert("layout".into(), layout);
        }
        let mut changed = Map::new();
        for ((name, _), (now, was)) in self.plan.watch.iter().zip(self.watched.iter().zip(&before)) {
            if let Some(change) = now.change(was, step.times) {
                changed.insert(name.clone(), change);
            }
        }
        if !changed.is_empty() {
            entry.insert("changed".into(), Value::Object(changed));
        }
        let new_errors = self.log.problems.errors.saturating_sub(errors);
        if new_errors > 0 {
            entry.insert("errors".into(), json!(new_errors));
        }
        if self.plan.full {
            entry.insert("t".into(), json!(round(self.now())));
        }
        Ok((outcome.ok, Value::Object(entry)))
    }

    fn shorten(&self, value: Value) -> Value {
        if self.plan.full {
            return value;
        }
        // say how much was cut, or a partial value reads as the whole one
        let cut = |text: &str, max: usize| {
            let length = text.chars().count();
            if length <= max {
                return None;
            }
            let kept: String = text.chars().take(max).collect();
            Some(json!(format!("{kept}… [{} more characters: report=\"full\" shows all]", length - max)))
        };
        match &value {
            Value::String(text) => cut(text, 300),
            Value::Array(_) | Value::Object(_) => cut(&value.to_string(), 600),
            _ => None,
        }.unwrap_or(value)
    }
}

struct Played {
    perf: Option<Value>,
    load_ms: Option<u128>,
    engine_ms: u128,
    warmup_ms: u128,
    scenario_ms: u128,
    finish_ms: u128,
    diagnostics: Option<Value>,
    visual: Option<Value>,
    device: Option<String>,
    ok: bool,
    // the scenario alone, without the picture
    steps_ok: bool,
    steps: Vec<Value>,
    failed: Option<(usize, String)>,
    skipped: usize,
    until: Option<Result<f64, String>>,
    watched: Vec<Watched>,
    stopped: String,
    // what ended the run early, also when `stopped` names the step it ended in
    stop_reason: Option<&'static str>,
    place_id: u64,
    screen: [f32; 2],
    played: f64,
    real: f64,
    log: PlayLog,
    gaps: Value,
    layout: Option<Value>,
    probe: Option<Value>,
    layout_gaps: Vec<String>,
    fault: Option<&'static str>,
}

// Asset failures can arrive after readback. The log cannot reliably attribute them to a single frame.
fn reconcile_comparisons(
    shots: &mut [Value],
    steps: &mut [Value],
    failed: &mut Option<(usize, String)>,
    stopped: &mut String,
    reason: &str,
) {
    let why = format!("visual comparison inconclusive: {reason}");
    for shot in shots {
        let Some(comparison) = shot.get_mut("comparison") else { continue };
        if comparison["status"] == "inconclusive" {
            continue;
        }
        *comparison = json!({
            "status":"inconclusive", "reason":reason, "reference":comparison["reference"]
        });
        let Some(number) = shot["step"].as_u64() else { continue };
        if let Some(step) = steps.iter_mut().find(|s| s["i"] == number && s["capture"] == true) {
            if step["times"].as_u64().is_some_and(|times| times > 1) {
                step["done"] = json!(0);
            }
            if step["ok"] == true {
                step["ok"] = json!(false);
                step["why"] = json!(why);
            }
        }
        if failed.is_none() {
            *failed = Some((number as usize, why.clone()));
            let message = format!("step {number} failed");
            *stopped = if stopped.as_str() == "steps done" { message } else { format!("{stopped}; {message}") };
        }
    }
}

/// Whether no step failed, once the comparisons that `undecided` leaves open have failed theirs.
fn steps_passed(
    shots: Option<&mut [Value]>, steps: &mut [Value], failed: &mut Option<(usize, String)>, stopped: &mut String,
    undecided: Option<&str>,
) -> bool {
    if let (Some(shots), Some(reason)) = (shots, undecided) {
        reconcile_comparisons(shots, steps, failed, stopped, reason);
    }
    failed.is_none()
}

/// A limit of the run and lost output end it with the engine still in order.
fn process_fault(stop: Option<&Stop>, gpu_failed: bool) -> Option<&'static str> {
    match stop {
        Some(Stop::Engine(_)) => Some(ENGINE_FAULT),
        _ => gpu_failed.then_some(GRAPHICS_FAULT),
    }
}

pub(crate) fn shared(doc: Doc, run: Option<&AssetRun>, drawing: bool) -> Arc<Shared> {
    let model = Model::new(doc, None);
    let Some(run) = run else { return Shared::new(model) };
    Shared::with_stores(model, kiu_engine::Stores::of_run(run, kiu_audio::OutputMode::Silent, !drawing))
}

struct Media<'a> {
    run: Option<&'a Arc<AssetRun>>,
    identity: Option<PlayIdentity>,
    persist: bool,
    seed: Option<kiu_engine::datastore_admin::StoreCopy>,
    watch: OnceCell<Option<String>>,
}

pub(crate) fn initial_data(folder: &Path, needed: bool) -> Result<Option<kiu_engine::datastore_admin::StoreCopy>, String> {
    if needed && folder.try_exists().map_err(|e| format!("cannot inspect the local saves: {e}"))? {
        return kiu_engine::datastore_admin::read_all(folder).map(Some);
    }
    Ok(None)
}

pub(crate) fn local_data(
    folder: PathBuf, persist: bool, seed: Option<&kiu_engine::datastore_admin::StoreCopy>,
) -> PlayOptions {
    PlayOptions {
        local_data: true,
        discard_data: !persist,
        datastore_dir: persist.then_some(folder),
        first_data: if persist { None } else { seed.cloned() },
        ..Default::default()
    }
}

#[test]
fn only_a_profile_writer_saves_changes_and_a_snapshot_can_still_read_its_seed() {
    let absent = PathBuf::new();
    let empty = local_data(absent.clone(), false, None);
    assert!(empty.local_data && empty.discard_data && empty.datastore_dir.is_none() && empty.first_data.is_none());
    let seed = kiu_engine::datastore_admin::StoreCopy::default();
    let writer = local_data(absent.clone(), true, Some(&seed));
    assert!(writer.local_data && !writer.discard_data && writer.first_data.is_none());
    assert_eq!(writer.datastore_dir.as_ref(), Some(&absent));
    let snapshot = local_data(absent, false, Some(&seed));
    assert!(snapshot.local_data && snapshot.discard_data && snapshot.datastore_dir.is_none());
    assert!(snapshot.first_data.is_some());
}

/// The memory of a finished game, on its way out beside the report about it.
static LEAVING: std::sync::Mutex<Option<std::thread::JoinHandle<()>>> = std::sync::Mutex::new(None);

/// Waits for the memory of the game before. Two games never fill it together.
pub(crate) fn settle() {
    let last = LEAVING.lock().unwrap_or_else(std::sync::PoisonError::into_inner).take();
    if let Some(last) = last {
        let _ = last.join();
    }
}

/// A big place takes more than a second to free, which the report does not need to wait for.
pub(crate) fn leave(engine: Engine, shared: Arc<Shared>) {
    settle();
    let free = move || {
        drop(engine);
        // The engine's thread ends by itself. Whoever lets go last frees the place, and this thread is waited for.
        let limit = Instant::now() + Duration::from_secs(2);
        while Arc::strong_count(&shared) > 1 && Instant::now() < limit {
            std::thread::sleep(Duration::from_millis(5));
        }
        drop(shared);
    };
    let started = std::thread::Builder::new().name("play-leaving".into()).spawn(free).ok();
    *LEAVING.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = started;
}

#[test]
fn a_finished_game_is_gone_before_the_next_one_loads() {
    let shared = shared(Doc::new(kiu_core::io::new_place(true)), None, false);
    let game = Arc::downgrade(&shared);
    let held = shared.clone();
    leave(Engine::start(shared.clone()), shared);
    std::thread::sleep(Duration::from_millis(50));
    assert!(game.strong_count() >= 2, "it waits for whoever still uses the place");
    drop(held);
    settle();
    assert_eq!(game.strong_count(), 0);
}

fn play_once(
    plan: &Plan, device: Option<&Device>, doc: Doc, data_dir: &Path, stage: &Stage, assets_failed: &dyn Fn() -> bool,
    media: &Media<'_>,
) -> Result<Played, String> {
    let startup = Instant::now();
    let shared = shared(doc, media.run.map(Arc::as_ref), plan.output.is_some());
    {
        let mut settings = shared.settings.lock();
        settings.data_dir = data_dir.to_path_buf();
        settings.script_timeout = 10.0;
        settings.player_name = stage.players[0].name.clone();
        settings.user_id = stage.players[0].user_id;
        // new-player default; with Shift Lock on the default scripts take LeftShift
        settings.game.shift_lock = false;
    }
    if let Some(device) = device {
        shared.set_viewport_size(device.view);
        shared.set_emulation(device.emulation);
    } else if plan.output.is_some() {
        shared.set_viewport_size([1280., 720.]);
    }
    if media.run.is_none() && plan.output.is_some() {
        *shared.meshes.lock() = Some(Arc::new(kiu_mesh::MeshStore::new(kiu_mesh::MeshStore::default_cache_dir())));
        *shared.csg.lock() = Some(Arc::new(kiu_csg::CsgStore::new(kiu_csg::CsgStore::default_cache_dir())));
    }
    let engine = Engine::start(shared.clone());
    let datastores = data_dir.join("datastores");
    let extra_players = stage.players[1..].iter().map(|p| PlayIdentity { user_id: p.user_id, name: p.name.clone(), display_name: p.name.clone(), avatar: None }).collect();
    engine.play_with(PlayOptions {
        identity: media.identity.clone(),
        simulated_clock: true,
        paused: true,
        extra_players,
        ..local_data(datastores, media.persist, media.seed.as_ref())
    })?;
    let play_ms = startup.elapsed().as_millis();
    let mut visual = plan.session(device, startup);
    let allowance = visual.as_ref().map_or_else(|| plan.allowance(), |session| session.allowance.clone());
    if let Some(session) = &mut visual {
        session.avatar = media.identity.as_ref().and_then(|id| id.avatar.clone()).map(avatar::Camera::new);
        session.assets = media.run.cloned();
        session.incomplete_assets = assets_failed();
        session.collect_effects(&shared, 0.);
        session.warm_hud(&shared);
    }
    let watch = media.watch.get_or_init(|| watch_chunk(plan, &stage.players));
    let environments = [const { OnceCell::new() }; MAX_PLAYERS];
    let mut run = Run {
        visual,
        plan,
        players: &stage.players,
        environments: &environments,
        shared: shared.clone(),
        started: if plan.output.is_some() { startup } else { Instant::now() },
        perf: plan.perf.clone().map(|options| {
            perf::Session::start(options, stage.players.len(), &[CHUNK_NAME, HELPER], &engine)
        }),
        engine,
        frames: 0,
        cap: plan.seconds,
        log: PlayLog::new(plan.limit, plan.full),
        stop: None,
        watch_chunk: watch.as_deref(),
        watched: vec![Watched::default(); plan.watch.len()],
        base: None,
        clock: pace::Clock::new(allowance.clone(), plan.real),
        allowance,
        waiting: false,
    };
    run.drain();
    run.pass(WARM_UP);
    let ready_ms = startup.elapsed().as_millis();

    let mut steps = Vec::with_capacity(plan.steps.len());
    let mut failed = None;
    for (index, step) in plan.steps.iter().enumerate() {
        // skip steps of a kicked player; on Roblox they are gone
        if run.log.interrupted() || run.log.kicked.iter().any(|kick| kick.stops(step.player)) {
            break;
        }
        let start = Instant::now();
        let (ok, mut entry) = run.step(index, step)?;
        if let Some(v) = &mut run.visual {
            entry["ms"] = json!(start.elapsed().as_millis());
            entry["frames"] = json!(v.frames);
            v.record_step(index + 1, step.action.field(), ok, run.frames, entry.get("value"));
        }
        if !ok && (!step.optional || run.stop.is_some()) {
            failed = Some((index + 1, entry["why"].as_str().unwrap_or("it failed").to_string()));
        }
        steps.push(entry);
        if failed.is_some() {
            break;
        }
    }
    let skipped = plan.steps.len() - steps.len();
    let mut until = None;
    if let (None, Some(code), true) = (&failed, &plan.until, run.log.kicked.is_empty()) {
        let left = (plan.seconds - run.now()).max(0.0);
        until = Some(match run.stopped() {
            Some(reason) => Err(format!("not true when {reason}")),
            None => run.until(code, plan.side, 0, left),
        });
    }
    let idle = plan.steps.is_empty() && plan.until.is_none();
    if idle {
        run.pass(f64::from(run.remaining()) * FRAME);
    }
    run.sample();
    let scenario_end_ms = startup.elapsed().as_millis();
    // Probes and the automatic layout audit can advance the engine past the scenario.
    let mut perf = run.perf.take().map(|session| session.finish(&run.engine));
    let played = run.now();
    // Only extend a live clock. A cut input must never resume during a final read.
    let finished = run.running();
    if finished {
        run.cap = run.now() + 60.0;
    }
    let probe = match (&plan.probe, finished) {
        (Some((code, side)), true) => {
            let setup = run.env(0);
            let result = run.eval(*side, 0, setup, code, 30.0);
            Some(match result {
                Ok(value) => {
                    let mut probe = json!({ "finished": true });
                    probe["value"] = value;
                    probe
                }
                Err(error) if run.stop.is_some() || error.contains("still running") => json!({ "finished": false, "note": error }),
                Err(error) => json!({ "finished": true, "error": { "message": error } }),
            })
        }
        (Some(_), false) => Some(json!({ "finished": false, "note": "the run stopped before the probe" })),
        _ => None,
    };
    let layout = match device {
        Some(_) if finished && run.stop.is_none() && run.visual.is_none() => Some(run.audit(0, "").unwrap_or_else(|error| json!({ "error": error }))),
        _ => None,
    };
    // if a layout step already listed the same issues, point at it instead of repeating them
    let layout = layout.map(|report| match steps.iter().find(|step| report["list"].is_array() && step["layout"]["list"] == report["list"] && step["layout"]["issues"] == report["issues"]) {
        Some(step) => json!({ "issues": report["issues"], "checked": report["checked"], "same_as_step": step["i"] }),
        None => report,
    });
    let audited = layout.is_some() || steps.iter().any(|step| step.get("layout").is_some());
    run.running();
    let real = run.started.elapsed().as_secs_f64();
    if !matches!(run.stop, Some(Stop::Engine(_) | Stop::Budget)) {
        observe_runtime(&shared);
    }
    if let Err(error) = run.engine.stop() {
        run.stop = Some(Stop::Engine(error));
    }
    let fault = process_fault(run.stop.as_ref(), run.visual.as_ref().is_some_and(|session| session.gpu_failed));
    run.drain();
    let mut stopped = match (&failed, &until, &run.stop) {
        (Some((index, _)), _, _) => format!("step {index} failed"),
        _ if !run.log.kicked.is_empty() && (skipped > 0 || plan.until.is_some()) => run.log.kicked[0].text(),
        (_, _, Some(Stop::Budget)) => match run.allowance.used().as_secs_f64() {
            0.0 => format!("real-time budget ({} s)", plan.real),
            more => format!("real-time budget ({} s, and {more:.0} s for downloads and pictures)", plan.real),
        },
        (_, _, Some(Stop::Engine(error))) => format!("engine stopped: {error}"),
        (_, _, Some(Stop::Log)) => "lost output or replies".to_string(),
        (_, Some(Err(_)), _) => format!("until was not true in {} s", plan.seconds),
        (_, _, Some(Stop::Cap)) => format!("time cap ({} s)", plan.seconds),
        (_, Some(Ok(at)), _) => format!("until was true at {at:.1} s"),
        _ if idle => format!("ran its {} s", plan.seconds),
        _ => "steps done".to_string(),
    };
    // Asked once the Play is over: an asset can fail at any point of it.
    let incomplete_assets = assets_failed();
    // A missing image is not a failed step. A comparison it leaves undecided is one.
    let mut undecided = None;
    if let Some(visual) = &mut run.visual {
        visual.incomplete_assets = incomplete_assets;
        let incomplete = incomplete_assets || run.log.assets > 0 || visual.shots.iter().any(|s| !visual::complete(s));
        if incomplete || run.log.incomplete() {
            undecided = Some(if incomplete { "candidate_assets" } else { "incomplete_log" });
        }
    }
    let steps_ok = steps_passed(run.visual.as_mut().map(|v| &mut v.shots[..]), &mut steps, &mut failed, &mut stopped, undecided)
        && skipped == 0 && run.log.kicked.is_empty() && !run.log.incomplete()
        && !matches!(until, Some(Err(_))) && run.stop.is_none();
    let snapshot = kiu_engine::gaps::snapshot(&shared);
    let ok = steps_ok
        && run.visual.as_ref().is_none_or(|v| !incomplete_assets && run.log.assets == 0 && v.shots.iter().all(visual::complete));
    let diagnostics = plan.strict_apis.then(|| {
        let complete = ok && probe.as_ref().is_none_or(api_diagnostics::probe_complete);
        api_diagnostics::inspect(&snapshot, Some(HELPER), complete, plan.limit)
    });
    let items = touched_gaps(snapshot, perf.as_mut());
    let layout_gaps = if audited { layout_gaps(&items) } else { Vec::new() };
    let gaps = engine::limit_gaps(Value::Array(items), plan.limit);
    let place_id = shared.model.read().place_id;
    let screen = *shared.viewport.lock();
    drop(shared);
    if !media.persist {
        leave(run.engine, run.shared);
    }
    Ok(Played {
        perf,
        diagnostics,
        visual: run.visual.map(|v| plan.visual_report(v, play_ms)),
        load_ms: None,
        engine_ms: play_ms,
        warmup_ms: ready_ms.saturating_sub(play_ms),
        scenario_ms: scenario_end_ms.saturating_sub(ready_ms),
        finish_ms: startup.elapsed().as_millis().saturating_sub(scenario_end_ms),
        device: device.map(|d| d.label.clone()),
        ok,
        steps_ok,
        steps,
        failed,
        skipped,
        until,
        watched: run.watched,
        stopped,
        stop_reason: run.stop.as_ref().map(Stop::reason),
        place_id,
        screen,
        played,
        real,
        log: run.log,
        gaps,
        layout,
        probe,
        layout_gaps,
        fault,
    })
}

// --- report ---

fn watch_json(plan: &Plan, watched: Vec<Watched>) -> Option<Value> {
    if plan.watch.is_empty() {
        return None;
    }
    let mut out = Map::new();
    for ((name, _), watched) in plan.watch.iter().zip(watched) {
        let mut item = json!({ "from": null, "to": null, "changes": watched.changes });
        item["from"] = watched.from.unwrap_or_default();
        item["to"] = watched.to.unwrap_or_default();
        if plan.full {
            item["values"] = Value::Array(watched.values);
        } else if watched.changes > 1 {
            let mut seen = Vec::new();
            for value in watched.values {
                if !seen.contains(&value) {
                    seen.push(value);
                }
            }
            if seen.len() > 2 && seen.len() <= 8 {
                item["seen"] = Value::Array(seen);
            }
        }
        out.insert(name.clone(), item);
    }
    Some(Value::Object(out))
}

fn show(value: &Option<Value>) -> String {
    const LIMIT: usize = 40;
    match value {
        Some(Value::String(text)) => clip(text, LIMIT),
        Some(other) => {
            // One extra character distinguishes an exact fit. A split UTF-8 suffix is past the cut.
            let mut bytes = [0; 4 * (LIMIT + 1)];
            let mut available = &mut bytes[..];
            if serde_json::to_writer(&mut available, other).is_err() && !available.is_empty() {
                return clip(&other.to_string(), LIMIT);
            }
            let left = available.len();
            clip(&String::from_utf8_lossy(&bytes[..bytes.len() - left]), LIMIT)
        }
        None => "nil".into(),
    }
}

fn summary(plan: &Plan, played: &Played, errors: u64) -> String {
    let mut parts = Vec::new();
    if !plan.steps.is_empty() {
        let passed = played.steps.iter().filter(|s| s["ok"] == true).count();
        parts.push(format!("{passed}/{} steps ok", plan.steps.len()));
        if let Some((index, why)) = &played.failed {
            parts.push(format!("step {index} failed: {}", clip(why, 160)));
        }
    }
    for kick in &played.log.kicked {
        parts.push(format!("{} (on Roblox they are disconnected)", kick.text()));
    }
    match &played.until {
        Some(Ok(at)) => parts.push(format!("until was true at {at:.1} s")),
        Some(Err(why)) => parts.push(format!("until was {}", clip(why, 160))),
        None => {}
    }
    if plan.steps.is_empty() && played.until.is_none() {
        parts.push(format!("played {:.1} s", played.played));
    }
    for ((name, _), watched) in plan.watch.iter().zip(&played.watched).take(4) {
        parts.push(match watched.changes {
            0 => format!("{name} stayed {}", show(&watched.to)),
            1 => format!("{name}: {} -> {}", show(&watched.from), show(&watched.to)),
            n => format!("{name}: {} -> {} ({n} changes)", show(&watched.from), show(&watched.to)),
        });
    }
    if let Some(layout) = &played.layout {
        parts.push(match layout["issues"].as_u64() {
            Some(0) => "no layout issue".to_string(),
            Some(n) => format!("{n} layout issue{}", if n == 1 { "" } else { "s" }),
            None => "layout not checked".to_string(),
        });
    }
    if errors > 0 {
        parts.push(format!("{errors} error{} in the output", if errors == 1 { "" } else { "s" }));
    }
    let missing = if plan.output.is_some() && played.log.assets > 0 {
        // One asset can be asked for again in every frame.
        match (played.log.failed.len() + played.log.unnamed.len(), played.log.assets) {
            (assets, tries) if tries > assets && !played.log.failed_lost && played.log.unnamed_lost == 0 => {
                format!("{assets} asset{} failed in {tries} tries", if assets == 1 { "" } else { "s" })
            }
            (_, tries) => format!("{tries} asset failures"),
        }
    } else if played.visual.as_ref().is_some_and(|v| v["render_incomplete"] == true) {
        "assets missing or pending".into()
    } else {
        String::new()
    };
    if !missing.is_empty() {
        let only = if played.steps_ok { ". No step failed" } else { "" };
        parts.push(format!("capture incomplete: {missing}{only}"));
    }
    parts.join("; ")
}

fn run_json(plan: &Plan, played: &mut Played, stage: &Stage) -> Value {
    // sandbox failures (assets, HTTP off) are counted apart so errors and warnings are the game's own
    let assets = played.log.assets;
    let refused = played.log.refused;
    let http_field = if stage.allow_http { "http_refused" } else { "http_off" };
    let problems = played.log.problems.report();
    let errors = played.log.problems.errors as u64;
    let mut out = Map::new();
    if let Some(device) = &played.device {
        out.insert("device".into(), json!(device));
    }
    out.insert("ok".into(), json!(played.ok));
    if played.visual.is_some() {
        out.insert("steps_ok".into(), json!(played.steps_ok));
    }
    if let Some(visual) = &mut played.visual && (assets > 0 || visual["render_incomplete"] == true) {
        visual["render_incomplete"] = json!(true);
        out.insert("render_incomplete".into(), json!(true));
    }
    out.insert("summary".into(), json!(summary(plan, played, errors)));
    if !played.log.kicked.is_empty() {
        let kicked: Vec<Value> = played.log
            .kicked
            .iter()
            .map(|kick| {
                let mut item = Map::new();
                if let Some(name) = &kick.name {
                    item.insert("player".into(), json!(name));
                }
                if let (Some(index), true) = (kick.player, stage.players.len() > 1) {
                    item.insert("as".into(), json!(index + 1));
                }
                item.insert("message".into(), json!(clip(&kick.message, 300)));
                item.insert("t".into(), json!(round(kick.time)));
                Value::Object(item)
            })
            .collect();
        out.insert("kicked".into(), Value::Array(kicked));
    }
    if !played.steps.is_empty() {
        out.insert("steps".into(), Value::Array(std::mem::take(&mut played.steps)));
    }
    if played.skipped > 0 {
        out.insert("steps_skipped".into(), json!(played.skipped));
    }
    if let Some(watch) = watch_json(plan, std::mem::take(&mut played.watched)) {
        out.insert("watch".into(), watch);
    }
    out.insert("stopped".into(), json!(played.stopped));
    if let Some(reason) = played.stop_reason {
        out.insert("stop_reason".into(), json!(reason));
    }
    let mut time = json!({ "played": round(played.played), "real": round(played.real) });
    if let Some(load) = played.load_ms {
        time["phases_ms"] = json!({
            "load": load, "engine": played.engine_ms, "warmup": played.warmup_ms,
            "scenario": played.scenario_ms, "finish": played.finish_ms,
        });
    }
    if let Some(speed) = plan.speed {
        time["speed"] = json!(speed);
    }
    // effective speed including load time, i.e. what "max" came to
    if played.real >= 0.05 {
        time["speed_achieved"] = json!((played.played / played.real * 10.0).round() / 10.0);
    }
    out.insert("time".into(), time);
    if let Some(layout) = played.layout.take() {
        out.insert("layout".into(), layout);
    }
    if let Some(probe) = played.probe.take() {
        out.insert("probe".into(), probe);
    }
    if plan.full {
        let (shown, dropped) = played.log.output();
        out.insert("played_seconds".into(), json!(round(played.played)));
        out.insert("assets_failed".into(), json!(assets));
        if refused > 0 {
            out.insert(http_field.into(), json!(refused));
        }
        out.insert("problems".into(), problems);
        out.insert("output".into(), Value::Array(shown));
        if dropped > 0 {
            out.insert("output_dropped".into(), json!(dropped));
        }
        out.insert("engine_gaps".into(), played.gaps.take());
    } else {
        if assets > 0 {
            out.insert("assets_failed".into(), json!(assets));
        }
        if refused > 0 {
            out.insert(http_field.into(), json!(refused));
        }
        let shown = plan.shown(5);
        let groups = problems["groups"].as_array().map(Vec::as_slice).unwrap_or_default();
        let list: Vec<Value> = groups
            .iter()
            .filter(|g| g["level"] == "error")
            .take(shown)
            .map(|g| {
                let mut item = json!({ "count": g["count"], "message": clip(g["message"].as_str().unwrap_or(""), 240), "t": g["first_t"] });
                for key in ["script", "line"] {
                    if !g[key].is_null() {
                        item[key] = g[key].clone();
                    }
                }
                item
            })
            .collect();
        let distinct = played.log.problems.distinct_errors();
        if errors > 0 {
            out.insert("error_count".into(), json!(errors));
            let count = list.len();
            out.insert("errors".into(), Value::Array(list));
            if distinct > count {
                out.insert("errors_more".into(), json!(distinct - count));
            }
        }
        // skip the engine's own notice that the stores are local
        let warned: Vec<String> = groups
            .iter()
            .filter(|g| g["level"] == "warning")
            .filter_map(|g| {
                let message = g["message"].as_str().unwrap_or("");
                let notice = engine::local_store_notice(message);
                let count = g["count"].as_u64().unwrap_or(1);
                (!notice).then(|| if count > 1 { format!("{} (x{count})", clip(message, 200)) } else { clip(message, 200) })
            })
            .take(shown.min(3))
            .collect();
        if !warned.is_empty() {
            out.insert("warnings".into(), json!(warned));
        }
        let more = played.log.problems.short_warning_groups.saturating_sub(warned.len());
        if more > 0 {
            out.insert("warnings_more".into(), json!(more));
        }
        let gap_total = played.gaps["total"].as_u64().unwrap_or(0);
        if gap_total > 0 {
            let top: Vec<String> = played.gaps["items"].as_array().map(|items| items.iter().take(shown).map(|g| format!("{}.{} x{}", g["class"].as_str().unwrap_or("?"), g["member"].as_str().unwrap_or("?"), g["count"])).collect()).unwrap_or_default();
            out.insert("engine_gaps".into(), json!({ "total": gap_total, "top": top }));
        }
    }
    if let Some(perf) = played.perf.take() {
        out.insert("perf".into(), perf);
    }
    if let Some(visual) = played.visual.take() {
        let unrendered = visual::unrendered(&visual);
        if unrendered > 0 {
            let gaps = out.entry("engine_gaps").or_insert_with(|| json!({ "total": 0 }));
            gaps["not_rendered"] = unrendered_gap(unrendered);
        }
        out.insert("visual".into(), visual);
    }
    if let Some((i, _)) = played.failed {
        out.insert("failed_step".into(), json!(i));
    }
    if let Some(fault) = played.fault {
        out.insert(FAULT.into(), json!(fault));
    }
    let mut report = Value::Object(out);
    played.log.annotate(&mut report);
    if let Some(diagnostics) = played.diagnostics.take() {
        api_diagnostics::attach(&mut report, diagnostics);
    }
    report
}

// Visible content the renderer left out, listed beside the APIs the game touched.
fn unrendered_gap(count: u64) -> Value {
    json!([{ "class": "ViewportFrame", "visible": count }])
}

// what still needs a real Studio test
fn not_covered(plan: &Plan, runs: &[Played], stage: &Stage) -> Vec<String> {
    let mut out = vec![
        if plan.output.is_some() { "visuals: Kiu renderer, no Roblox CoreGui or audio. ForceField may appear flat. Unavailable assets may be missing" } else { "visuals, sounds, animations: nothing is drawn or played" }.to_string(),
        "replication: server and clients share one DataModel (what a client must not see or change, lag, network ownership)".to_string(),
        "Roblox services: real DataStores (local here), purchases, badges, teleports, chat filter".to_string(),
    ];
    out.push("os.clock(): UI changes in one frame can share a timestamp. Check on separate ticks".into());
    out.push("PreloadAsync: a warm cache can still time out. Steps use simulation time".into());
    let assets: usize = runs.iter().map(|r| r.log.assets).sum();
    if assets > 0 {
        out.push(format!("assets: {assets} did not load (see assets_failed): code that reads a mesh's size or a sound's length may act differently"));
    }
    let refused: usize = runs.iter().map(|r| r.log.refused).sum();
    if refused > 0 && !stage.allow_http {
        out.push(format!("web: {refused} calls were refused because HTTP is off (http_off); allow_http: true lets the public ones out"));
    }
    if runs.iter().any(|r| r.gaps["total"].as_u64().unwrap_or(0) > 0) {
        out.push("engine gaps: the APIs in engine_gaps are not implemented here; code using them may act differently in Studio".to_string());
    }
    for run in runs {
        let [w, h] = run.screen;
        let place = if run.place_id == 0 { "game.PlaceId 0 (a file does not have it)".to_string() } else { format!("game.PlaceId {}", run.place_id) };
        let screen = if run.device.is_none() { format!(", a {w}x{h} screen that no device asked for") } else { String::new() };
        let line = format!("simulated values: {place}{screen}, a Heartbeat of exactly 60 Hz and no CPU or GPU times in Stats. They say nothing about hardware or the real place");
        if !out.contains(&line) {
            out.push(line);
        }
    }
    if plan.speed != Some(1.0) {
        let http = if stage.allow_http { "; HTTP still answers in real time (use speed 1 for flows that wait on it)" } else { "" };
        out.push(format!("timing: simulated in fixed 60 Hz frames, not real time{http}"));
    }
    let stepped = |field: &str| runs.iter().any(|r| r.steps.iter().any(|s| s.get(field).is_some()));
    if stepped("prompt") {
        out.push("prompts: the character was put next to the prompt and the camera turned to it; walking there was not tested".to_string());
    }
    if plan.devices.iter().any(Option::is_some) || stepped("layout") {
        out.push("layout: measured by the engine's own layout, not Roblox's renderer; confirm what it flags in Studio's device emulator".to_string());
    }
    let unmeasured = |layout: &Value| layout["text"] == UNMEASURED;
    if runs.iter().any(|r| r.layout.as_ref().is_some_and(unmeasured) || r.steps.iter().any(|s| unmeasured(&s["layout"]))) {
        out.push("text sizes: no Roblox Studio install was found for its fonts, so text that does not fit was not looked for".to_string());
    }
    if stage.players.len() > 1 {
        out.push("several players: they share the first player's camera, screen and device".to_string());
    }
    if plan.devices.iter().flatten().any(|device| device.emulation.gamepad) {
        out.push("console: gamepad buttons and GUI selection are not emulated; clicks used the pointer".to_string());
    }
    out
}

/// `scripted_with` for a host that knows beforehand whether its assets are complete.
pub fn scripted(request: &Value, load: &dyn Fn() -> Result<Doc, String>, stage: &Stage, incomplete_assets: bool) -> Result<Value, String> {
    scripted_with(request, load, stage, &|| incomplete_assets, None, true)
}

/// `load` must return a fresh copy of the place on each call. `assets_failed` tells whether an
/// asset the host answers for itself has failed so far: it is asked as the run goes.
pub(crate) fn scripted_with(
    request: &Value, load: &dyn Fn() -> Result<Doc, String>, stage: &Stage, assets_failed: &dyn Fn() -> bool,
    active: Option<avatar::Session<'_>>, persist: bool,
) -> Result<Value, String> {
    if stage.players.is_empty() || stage.players.len() > MAX_PLAYERS {
        return Err(format!("a run has 1 to {MAX_PLAYERS} players"));
    }
    let plan = Plan::parse(request, stage.players.len())?;
    scripted_plan(plan, load, stage, assets_failed, active, persist)
}

pub(crate) fn scripted_plan(
    plan: Plan, load: &dyn Fn() -> Result<Doc, String>, stage: &Stage, assets_failed: &dyn Fn() -> bool,
    active: Option<avatar::Session<'_>>, persist: bool,
) -> Result<Value, String> {
    if !(1..=MAX_PLAYERS).contains(&plan.players) || stage.players.len() != plan.players {
        return Err("the number of players differs from the validated plan".into());
    }
    let started = Instant::now();
    if plan.edit {
        let mut report = plan.inspect(load()?, started, assets_failed, active.map(|session| session.run))?;
        if plan.guest_markers {
            visual::guest_markers(plan.output.as_deref().unwrap(), &mut report);
        }
        if plan.strict_apis {
            api_diagnostics::attach(&mut report, api_diagnostics::no_play());
        }
        return Ok(report);
    }
    let local = &stage.players[0];
    let identity = active.as_ref().and_then(|run| run.appearance(&local.name, local.user_id));
    // Freeze the starting saves before the first device can write to the profile.
    let seed = initial_data(&stage.data_dir.join("datastores"), !persist || plan.devices.len() > 1)?;
    let mut media = Media { run: active.map(|session| session.run), identity, persist, seed, watch: OnceCell::new() };
    let mut load_ms = 0;
    let mut runs = Vec::new();
    for (index, device) in plan.devices.iter().enumerate() {
        let device_start = if index == 0 { started } else { Instant::now() };
        media.persist = persist && index == 0;
        let data_dir = if index == 0 { stage.data_dir.clone() } else { stage.temp.join(format!("device-{index}")) };
        settle();
        let doc = load()?;
        load_ms = device_start.elapsed().as_millis();
        let mut played = play_once(&plan, device.as_ref(), doc, &data_dir, stage, assets_failed, &media)?;
        // A worker can answer a later check from this report without running its scenario.
        played.load_ms = (!plan.check).then_some(load_ms);
        runs.push(played);
    }
    drop(media);
    let mut uncovered = not_covered(&plan, &runs, stage);
    let mut report = if let [only] = runs.as_mut_slice() {
        run_json(&plan, only, stage)
    } else {
        let mut list: Vec<Value> = runs.iter_mut().map(|run| run_json(&plan, run, stage)).collect();
        let mut all = Map::new();
        all.insert("ok".into(), json!(list.iter().all(|item| item["ok"] == true)));
        if plan.strict_apis {
            all.insert("api_diagnostics".into(), api_diagnostics::aggregate(&list));
        }
        let mut lines = Vec::new();
        for (run, item) in runs.iter().zip(list.iter_mut()) {
            let line = item.as_object_mut().and_then(|map| map.remove("summary"));
            lines.push(format!("{}: {}", run.device.as_deref().unwrap_or("default"), line.as_ref().and_then(Value::as_str).unwrap_or("")));
        }
        all.insert("summary".into(), json!(lines.join(" | ")));
        all.insert("runs".into(), Value::Array(list));
        Value::Object(all)
    };
    let mut layout_gaps: Vec<&String> = Vec::new();
    for gap in runs.iter().flat_map(|run| &run.layout_gaps) {
        if !layout_gaps.contains(&gap) {
            layout_gaps.push(gap);
        }
    }
    if !layout_gaps.is_empty() {
        let names: Vec<&str> = layout_gaps.iter().map(|gap| gap.as_str()).collect();
        report["layout_caution"] = json!(format!(
            "the game read {}, which this engine does not emulate (it only has a default): a UI sized from it is laid out differently on Roblox, so confirm cut items and text that does not fit in Studio",
            names.join(", ")
        ));
    }
    if let Some(dir) = &plan.output {
        report["visual"]["load_ms"] = json!(load_ms);
        if plan.guest_markers {
            visual::guest_markers(dir, &mut report);
        }
    }
    let unrendered = visual::unrendered(&report["visual"]);
    if unrendered > 0 {
        uncovered.push(format!("ViewportFrame: {unrendered} visible in a capture were not drawn (viewport_frames_not_rendered); an empty frame there is not the game's"));
    }
    report["not_covered"] = json!(uncovered);
    asset_failures(runs.iter().map(|run| &run.log), &mut report);
    let [_, most] = crate::play_serve::held_mb();
    if plan.full || most >= crate::play_serve::NEAR_LIMIT_MB {
        report["memory_mb"] = json!(most);
    }
    Ok(report)
}

impl Plan {
    fn comparisons_requested(&self) -> u32 {
        self.steps.iter().filter(|step| {
            matches!(&step.action, Action::Capture(shot) if shot.compares())
        }).map(|step| step.times).sum()
    }

    fn visual_report(&self, session: visual::Session, ms: u128) -> Value {
        let mut report = json!({"frames":session.frames});
        if let Some(status) = session.journal_status() {
            report["journal"] = status;
        }
        if session.incomplete_assets || session.shots.iter().any(|s| !visual::complete(s)) {
            report["render_incomplete"] = json!(true);
        }
        let requested = self.comparisons_requested();
        if requested > 0 {
            report["comparisons_requested"] = json!(requested);
        }
        if let (Some(video), Some(recording)) = (self.video, session.recording) {
            report["simulation_hz"] = json!(video::HZ);
            report["video_requested"] = json!(video.frames);
            report["video_frames"] = json!(recording.count);
            report["video_fps"] = json!(video.fps);
            report["video_intervals"] = json!(recording.completed);
            report["sampling_complete"] = json!(recording.completed == video.frames && recording.count == video.frames);
            report["png_bytes"] = json!(recording.png_bytes);
        }
        if session.memory.iter().any(|[_, after]| *after >= crate::play_serve::NEAR_LIMIT_MB) {
            report["memory_mb"] = json!(session.memory);
        }
        report["captures"] = Value::Array(session.shots);
        visual::summarize(&mut report);
        report["mode"] = json!(if self.edit { "edit" } else { "play" });
        report[if self.edit { "load_ms" } else { "play_ms" }] = json!(ms);
        report
    }

    fn allowance(&self) -> visual::Allowance {
        visual::Allowance::new(Duration::from_secs_f64(self.more))
    }

    fn session(&self, device: Option<&Device>, started: Instant) -> Option<visual::Session> {
        let dir = self.output.clone()?;
        let size = device.map_or([1280,720], |d| d.view.map(|v| v as u32));
        let insets = device.map_or([0.;4], |d| d.emulation.insets);
        let mut session = visual::Session::new(dir, size, insets, started + Duration::from_secs_f64(self.real));
        session.allowance = self.allowance();
        session.prefetch_hud = self.steps.iter().any(|s| matches!(&s.action, Action::Capture(shot) if shot.draws_hud()));
        session.recording = self.video.map(|_| video::Recording::default());
        Some(session)
    }

    fn inspect(
        &self, doc: Doc, started: Instant, assets_failed: &dyn Fn() -> bool, assets: Option<&Arc<AssetRun>>,
    ) -> Result<Value, String> {
        let doc = Arc::new(doc);
        let load_ms = started.elapsed().as_millis();
        let mut session = self.session(self.devices[0].as_ref(), started).unwrap();
        session.assets = assets.cloned();
        session.incomplete_assets = assets_failed();
        let mut failed = None;
        let mut reason = "Edit captures complete".to_string();
        for (i, step) in self.steps.iter().enumerate() {
            let Action::Capture(spec) = &step.action else {unreachable!()};
            for round in 0..step.times {
                if let Err(error) = session.capture(visual::Source::Edit(&doc), spec, i + 1, round, None) {
                    failed = Some(i+1);
                    reason = error;
                    break;
                }
            }
            session.record_step(i + 1, "capture", failed.is_none(), 0, None);
            if failed.is_some() {
                break;
            }
        }
        session.incomplete_assets = assets_failed();
        let incomplete = session.incomplete_assets || session.shots.iter().any(|s| !visual::complete(s));
        if incomplete {
            reconcile_comparisons(&mut session.shots, &mut [], &mut None, &mut String::new(), "candidate_assets");
        }
        if incomplete && failed.is_none() {
            reason = "Edit capture incomplete: assets missing or pending".into();
        }
        let gpu_failed = session.gpu_failed;
        let visual = self.visual_report(session, load_ms);
        let unrendered = visual::unrendered(&visual);
        let mut report = json!({"ok":failed.is_none() && !incomplete,"steps_ok":failed.is_none(),"stopped":reason,"summary":reason,"failed_step":failed,
            "render_incomplete":incomplete,
            "not_covered":["visuals: Kiu renderer. ForceField may appear flat. Confirm material fidelity in Studio."],
            "time":{"real":round(started.elapsed().as_secs_f64()),"played":0}});
        report["visual"] = visual;
        if unrendered > 0 {
            report["engine_gaps"] = json!({ "total": 0, "not_rendered": unrendered_gap(unrendered) });
        }
        if gpu_failed {
            report[FAULT] = json!(GRAPHICS_FAULT);
        }
        Ok(report)
    }
}

impl Run<'_> {
    fn click_world(&mut self, step: &Step, path: &str) -> Outcome {
        let token = engine::token();
        let setup = self.env(step.player);
        let top = if self.shared.core_gui.lock().topbar { kiu_engine::TOPBAR_HEIGHT } else { 0.0 };
        let code = WORLD_CLICK.replace("@TOP@", &top.to_string()).replace("@TOKEN@", &luau_string(&token)).replace("@PATH@", &luau_string(path));
        let point = match self.ask(Side::Client, step.player, setup, &code, STEP_TIMEOUT) {
            Ok(v) => v,
            Err(e) => return Outcome::fail(e),
        };
        let (Some(x), Some(y)) = (point["x"].as_f64(), point["y"].as_f64()) else {
            return Outcome::fail(point["error"].as_str().unwrap_or("could not project target"));
        };
        if let Err(error) = self.viewport_press(step.player, x as f32, y as f32) {
            return Outcome::fail(error);
        }
        match self.fired(&token, 6) {
            Some(hit) if hit.starts_with("hit ") => Outcome {target:Some(hit[4..].into()),value:Some(json!([x,y])),..Outcome::done()},
            Some(error) => Outcome::fail(error),
            None => Outcome::fail("no input reached the client"),
        }
    }
}

const WORLD_CLICK: &str = r#"
local path = @PATH@
local parts = string.split(string.gsub(path, "/", "."), ".")
if parts[1] ~= "Workspace" then return {error = "use Workspace.Model.Part"} end
local target = workspace
for i = 2, #parts do
    local found
    for _, child in target:GetChildren() do
        if child.Name == parts[i] then
            if found then return {error = "ambiguous path at " .. parts[i]} end
            found = child
        end
    end
    if not found then return {error = "missing child " .. parts[i]} end
    target = found
end
local position
if target:IsA("BasePart") then
    position = target.Position
elseif target:IsA("Model") and target:FindFirstChildWhichIsA("BasePart", true) then
    position = target:GetBoundingBox().Position
else
    return {error = "choose a Part or Model with geometry"}
end
local camera = workspace.CurrentCamera
local point, visible = camera:WorldToViewportPoint(position)
if not visible or point.Z <= 0 then return {error = "target offscreen or behind camera"} end
local filter = RaycastParams.new()
filter.FilterDescendantsInstances = {character}
local function check(x, y)
    local ray = camera:ViewportPointToRay(x, y)
    local hit = workspace:Raycast(ray.Origin, ray.Direction * 2048, filter)
    if not hit then return "no hit at projected center; choose a queryable Part" end
    if hit.Instance ~= target and not hit.Instance:IsDescendantOf(target) then
        return "occluded by " .. hit.Instance:GetFullName()
    end
    return "hit " .. hit.Instance:GetFullName()
end
local result = check(point.X, point.Y)
if string.sub(result, 1, 4) ~= "hit " then return {error = result} end
local connection
connection = game:GetService("UserInputService").InputBegan:Connect(function(input, processed)
    if input.UserInputType == Enum.UserInputType.MouseButton1 or input.UserInputType == Enum.UserInputType.Touch then
        connection:Disconnect()
        local p = input.Position
        print(@TOKEN@ .. (if processed then "input consumed by UI" else check(p.X, p.Y + @TOP@)))
    end
end)
return {x = point.X, y = point.Y}
"#;

#[cfg(test)]
mod log_tests {
    use super::*;

    fn line(seq: u64, kind: LogKind, source: &str, text: &str) -> LogLine {
        LogLine { seq, time: 7.5, kind, source: source.into(), text: text.into(), location: None }
    }

    fn scripted() -> LogMode<'static> {
        LogMode::Scripted { players: &[], now: 2.0 }
    }

    #[test]
    fn gui_setup_keeps_the_current_view_and_player_on_one_line() {
        for (env, top, width, height) in [("local player = p1 ", 0., 720., 480.), ("local player = p2 ", 36., 1234.5, 638.)] {
            let setup = gui_setup(env, top, width, height);
            let gui = GUI_LIB.replace("@TOP@", &top.to_string()).replace("@WIDTH@", &width.to_string()).replace("@HEIGHT@", &height.to_string());
            assert_eq!(setup, format!("{env} {} {}", engine::one_line(NAMES_LIB), engine::one_line(&gui)));
        }
    }

    #[test]
    fn watch_limit_precedes_luau_compilation() {
        let oversized = vec!["1 +"; 21];
        let error = Plan::parse(&json!({"watch":oversized}), 1).err().unwrap();
        assert!(error.contains("21 expressions"));
    }

    #[test]
    fn watch_source_keeps_each_players_lookup_and_both_kinds_of_body() {
        let players = [Player { name: "A".into(), user_id: -7 }, Player { name: "B".into(), user_id: -8 }];
        let empty = Plan::parse(&json!({}), players.len()).unwrap();
        assert!(watch_chunk(&empty, &players).is_none());
        let plan = Plan::parse(&json!({"watch":["p2.Name", "local who = player; return who.Name"]}), players.len()).unwrap();
        let source = watch_chunk(&plan, &players).unwrap();
        assert_eq!(source.matches("GetPlayerByUserId(-8)").count(), 2);
        assert_eq!(source.matches("player.Character").count(), 2);
        assert!(source.contains("return p2.Name"));
        assert!(source.contains("local who = player; return who.Name"));
        assert!(engine::syntax_error(&source).is_none());
    }

    #[test]
    fn large_repeated_watches_keep_their_indices_and_line_endings() {
        let players = [Player { name: "Guest".into(), user_id: -1 }];
        let mut plan = Plan::parse(&json!({}), 1).unwrap();
        let code = format!("return player.Name -- {}", "é".repeat(2048));
        plan.watch = (1..=20).map(|index| (index.to_string(), code.clone())).collect();
        let chunk = watch_chunk(&plan, &players).unwrap();
        let env = player_env(&players, 0);
        let mut lines = chunk.split_once('\n').unwrap().1;
        for i in 1..=20 {
            let call = format!("swTake({i}, function() {env}{code}\nend)\n");
            lines = lines.strip_prefix(call.as_str()).unwrap();
        }
        assert_eq!(lines, "return swOut");
    }

    #[test]
    fn probe_preparation_preserves_statements_and_defers_syntax_errors() {
        for (source, body) in [
            ("player.Name", "return player.Name"),
            ("local p = player\nreturn p.Name", "local p = player\nreturn p.Name"),
            ("1 +", "1 +"),
        ] {
            let request = json!({"probe":source, "probe_target":"client", "device":["phone","pc"]});
            let plan = Plan::parse(&request, 1).unwrap();
            assert_eq!(plan.probe, Some((body.to_string(), Side::Client)));
        }
        assert!(Plan::parse(&json!({"watch":"1 +"}), 1).is_err());
    }

    #[test]
    fn validated_plan_refuses_a_different_player_count_before_loading() {
        let plan = Plan::parse(&json!({"players":2, "steps":[{"run":"p2.Name","as":2}]}), 2).unwrap();
        let stage = Stage {
            players: vec![Player { name: "Guest".into(), user_id: -1 }],
            data_dir: PathBuf::new(), temp: PathBuf::new(), allow_http: false,
        };
        let error = scripted_plan(plan, &|| panic!("loaded the place"), &stage, &|| false, None, false).unwrap_err();
        assert!(error.contains("number of players"));
    }

    #[test]
    fn watch_values_keep_nil_errors_and_the_first_twelve_samples() {
        let mut watch = Watched::default();
        watch.sample(Some(&mut json!({"e":"step:1: loading"})));
        assert!(watch.from.is_none());
        assert_eq!(watch.to, Some(json!({"error":"loading"})));
        watch.sample(Some(&mut json!({})));
        watch.sample(None);
        watch.sample(Some(&mut json!({"e":"step:1: absent"})));
        for n in 1..=13 {
            let mut sample = json!({"v":{"n":n}});
            watch.sample(Some(&mut sample));
            assert_eq!(sample["v"], Value::Null);
        }
        let plan = Plan::parse(&json!({"watch":"player.Name","report":"full"}), 1).unwrap();
        let report = watch_json(&plan, vec![watch]).unwrap();
        let item = &report["player.Name"];
        assert_eq!(item["from"], Value::Null);
        assert_eq!(item["to"], json!({"n":13}));
        assert_eq!(item["changes"], 14);
        assert_eq!(item["values"].as_array().unwrap().len(), 12);
        assert_eq!(item["values"][0], Value::Null);
        assert_eq!(item["values"][1], json!({"error":"absent"}));
        assert_eq!(item["values"][11], json!({"n":10}));
    }

    #[test]
    fn watch_summary_matches_clipped_compact_json_at_character_boundaries() {
        assert_eq!(show(&None), "nil");
        assert_eq!(show(&Some(json!("a\nb"))), "a\nb");
        for value in [
            Value::Null, json!([1, false]), json!(["x".repeat(36)]), json!(["x".repeat(37)]),
            json!({"a":"\n\"".repeat(200)}), json!(["\u{1f41f}".repeat(200)]),
        ] {
            let expected = clip(&value.to_string(), 40);
            assert_eq!(show(&Some(value)), expected);
        }
    }

    #[test]
    fn step_changes_use_the_last_value_and_only_count_repetitions() {
        let mut watch = Watched::default();
        let empty = watch.before_step(1);
        watch.to = Some(json!({"error":"loading"}));
        assert_eq!(watch.change(&empty, 1), None);
        watch.from = Some(Value::Null);
        watch.to = Some(Value::Null);
        assert_eq!(watch.change(&empty, 1), Some(json!([null, null])));
        watch.to = Some(json!({"level":4}));
        watch.changes = 12;
        let before = watch.before_step(1);
        let repeated = watch.before_step(3);
        assert!(repeated.to.is_none());
        assert_eq!(watch.change(&before, 1), None);
        watch.to = Some(json!({"level":6}));
        watch.changes += 2;
        assert_eq!(watch.change(&before, 1), Some(json!([{"level":4}, {"level":6}])));
        assert_eq!(watch.change(&repeated, 3), Some(json!(2)));
    }

    #[test]
    fn print_queue_bounds_both_lines_and_utf8_bytes() {
        let mut prints = Prints::default();
        for (i, text) in ["a", "b", "c", "🦀", "x", "too many bytes"].into_iter().enumerate() {
            prints.record(&line(i as u64, LogKind::Print, "", text), 2, 5);
            assert!(prints.lines.len() <= 2 && prints.bytes <= 5);
        }
        assert_eq!(prints.dropped, 4);
        assert_eq!(prints.lines[0].text, "🦀");
        assert_eq!(prints.lines[1].text, "x");
    }

    #[test]
    fn plain_output_keeps_game_time_and_filters_sandbox_messages() {
        let mut log = PlayLog::new(3, true);
        let mode = LogMode::Plain { player: "Guest", probe: None };
        for item in [
            line(1, LogKind::Print, "client", "hello"),
            line(2, LogKind::Warn, "server", "warning"),
            line(3, LogKind::Info, "server", "Stack: main"),
            line(4, LogKind::Info, "kiustudio", "engine gaps touched"),
            line(5, LogKind::Error, "client", "HttpError: Aborted"),
            line(6, LogKind::Print, "server", "hello"),
            line(7, LogKind::Warn, "kiustudio", "[kiustudio] Player:Kick(\"gone\")"),
            line(8, LogKind::Warn, "kiustudio", "[kiustudio] Player:Kick(\"gone\") on Guest"),
        ] {
            log.record(&item, &mode);
        }
        assert_eq!(log.plain_kicks(), vec![json!({"player":"Guest","message":"gone"})]);
        assert_eq!(log.refused, 1);
        assert_eq!(log.problems.report(), json!({
            "errors":0,"warnings":1,"distinct":1,"groups":[
                {"level":"warning","count":1,"message":"warning","source":"server","first_t":7.5,"stack":"main"}
            ]
        }));
        assert_eq!(log.output(), (vec![json!({"level":"output","source":"client","text":"hello","count":2})], 0));
        assert!(!log.incomplete());
    }

    #[test]
    fn late_asset_http_kick_and_replies_survive_an_unindexable_error() {
        let mut log = PlayLog::new(1, true);
        let players = [Player { name: "Guest".into(), user_id: -1 }];
        let mode = LogMode::Scripted { players: &players, now: 2.0 };
        let token = engine::token();
        let other = engine::token();
        for item in [
            line(1, LogKind::Warn, "server", "first"),
            line(2, LogKind::Error, "client", &"x".repeat(9000)),
            line(3, LogKind::Print, "server", &format!("{token}true")),
            line(4, LogKind::Print, "kiustudio", "Image \"id\" failed to load in \"Hud\": forbidden"),
            line(5, LogKind::Info, "client", "Stack: after marker"),
            line(6, LogKind::Warn, "server", "HttpError: Aborted"),
            line(7, LogKind::Warn, "kiustudio", "[kiustudio] Player:Kick(\"gone\")"),
            line(8, LogKind::Print, "server", &format!("{other}false")),
            line(9, LogKind::Error, "kiustudio", "Image \"id\" failed to load in \"Hud\": forbidden"),
        ] {
            log.record(&item, &mode);
        }
        assert!(log.incomplete() && !log.interrupted());
        assert_eq!((log.assets, log.refused, log.kicked.len()), (2, 1, 1));
        assert_eq!(log.reasons.get("forbidden"), Some(&json!(2)));
        assert_eq!(log.kicked[0].player, Some(0));
        let report = log.problems.report();
        assert_eq!(report["groups"][0]["level"], "error");
        assert_eq!(report["groups"][0]["stack"], "after marker");
        assert_eq!(report["groups"][0]["first_t"], 2.0);
        assert_eq!(log.take_signal(|l| l.text.starts_with(&other)).unwrap().text, format!("{other}false"));
        assert_eq!(log.take_signal(|l| l.text.starts_with(&token)).unwrap().text, format!("{token}true"));
        assert_eq!(log.signal_bytes, 0);
        assert_eq!(log.output(), (Vec::<Value>::new(), 0));
    }

    #[test]
    fn asset_reasons_survive_short_and_plain_reports_without_raw_responses() {
        for mode in [scripted(), LogMode::Plain { player:"Guest", probe:None }] {
            let mut log = PlayLog::new(1, false);
            for (index, reason) in ["http 401", "HTTP 403 (Forbidden)", "cached HTTP 404", "empty body", "private message"].iter().enumerate() {
                let message = format!("Image \"id\" failed to load in \"Hud\": {reason}");
                log.record(&line(index as u64 + 1, LogKind::Warn, "kiustudio", &message), &mode);
            }
            let mut report = json!({});
            log.annotate(&mut report);
            assert_eq!(report["assets_failed_why"], json!({
                "HTTP 401":1, "HTTP 403":1, "cached: HTTP 404":1, "empty":1, "unknown":1,
            }));
        }
    }

    #[test]
    fn refusals_of_an_authorized_play_are_named_apart_from_network_answers() {
        assert_eq!(asset_reason("asset outside the saved Play scope"), "outside");
        assert_eq!(asset_reason("Image \"id\" failed to load in \"Hud\": asset not selected for this Play"), "not_selected");
        // The channel answers a refusal with a status of its own. The host's word wins.
        for known in ["outside", "not_selected", "time_limit", "byte_limit", "timeout", "http_403"] {
            assert_eq!(asset_cause(Some(known), "HTTP 403 (Forbidden)"), known);
        }
        assert_eq!(asset_cause(Some("pending"), "HTTP 408"), "HTTP 408");
        assert_eq!(asset_cause(None, "request failed"), "request failed");
        assert_eq!(reason_word("byte_limit"), "byte_limit");
        for odd in ["", "HTTP 403", "https://example.invalid/a", "a-very-long-reason-that-is-not-a-word"] {
            assert_eq!(reason_word(odd), "unknown");
        }
        assert_eq!(unrendered_gap(3), json!([{"class":"ViewportFrame","visible":3}]));
    }

    #[test]
    fn failed_asset_ids_are_listed_once_at_the_top_of_the_report() {
        let record = |log: &mut PlayLog, seq: u64, text: &str| log.record(&line(seq, LogKind::Error, "kiustudio", text), &scripted());
        let mut first = PlayLog::new(1, false);
        record(&mut first, 1, "Image \"rbxassetid://11\" failed to load in \"Hud\": http 403");
        record(&mut first, 2, "Mesh \"rbxassetid://12\" failed to load in \"Workspace.Part\": http 404");
        record(&mut first, 3, "Image \"rbxassetid://11\" failed to load in \"Other\": http 401");
        record(&mut first, 4, "Image \"rbxasset://textures/face.png\" failed to load in \"Hud\": request failed");
        let mut second = PlayLog::new(1, false);
        record(&mut second, 1, "Image \"rbxassetid://12\" failed to load in \"Hud\": cached http 404");
        record(&mut second, 2, "Image \"rbxassetid://9\" failed to load in \"Hud\": empty body");
        assert_eq!((first.assets, second.assets), (4, 2));
        let mut report = json!({});
        asset_failures([&first, &second], &mut report);
        assert_eq!(report, json!({
            "asset_failures":[{"id":9,"reason":"empty"}, {"id":11,"reason":"HTTP 403","tries":2}, {"id":12,"reason":"HTTP 404","tries":2}],
            "asset_failures_truncated":false,
        }));
        let mut none = json!({});
        asset_failures([&PlayLog::new(1, false)], &mut none);
        assert_eq!(none, json!({}));

        let mut full = PlayLog::new(1, false);
        for id in 1..=MAX_FAILED as u64 + 1 {
            record(&mut full, id, &format!("Image \"rbxassetid://{id}\" failed to load in \"Hud\": http 403"));
        }
        record(&mut full, MAX_FAILED as u64 + 2, "Image \"rbxassetid://1\" failed to load in \"Hud\": http 403");
        let mut report = json!({});
        asset_failures([&full], &mut report);
        assert_eq!(report["asset_failures"].as_array().unwrap().len(), MAX_FAILED);
        assert_eq!(report["asset_failures_truncated"], true);
    }

    #[test]
    fn a_failure_without_an_asset_id_says_where_it_is_and_nothing_private() {
        let mut log = PlayLog::new(1, false);
        let told = |log: &PlayLog| {
            let mut report = json!({});
            log.annotate(&mut report);
            report
        };
        let mut seq = 0;
        let mut fail = |log: &mut PlayLog, text: &str| {
            seq += 1;
            log.record(&line(seq, LogKind::Error, "kiustudio", text), &scripted());
        };
        for text in [
            r#"Image "rbxasset://textures/face.png" failed to load in "Players.Guest1.PlayerGui.Hud.Icon": Request failed"#,
            r#"Image "rbxasset://textures/face.png" failed to load in "Players.Guest1.PlayerGui.Hud.Icon": Request failed"#,
            r#"Mesh "rbxasset://fonts/torso.mesh" failed to load in "Workspace.Rig "Old": x.Torso": HTTP 404 (Not Found)"#,
            r#"Image "https://example.invalid/a.png?key=secret" failed to load in "Workspace.Sign.Decal": Request failed"#,
            r#"Image "my picture" failed to load in "Workspace.https://example.invalid": private words"#,
            r#"Image "rbxassetid://12" failed to load in "Workspace.Known": HTTP 403 (Forbidden)"#,
            r#"6 meshes failed to load: Request failed. The first ones: Mesh "rbxasset://fonts/head.mesh" failed to load in "Workspace.A"; Mesh "id" failed to load in "Workspace.B""#,
        ] {
            fail(&mut log, text);
        }
        let report = told(&log);
        assert_eq!(log.assets, 7, "every failure is still counted");
        assert_eq!(report["assets_failed_no_id"], json!([
            {"kind":"image", "asked":"rbxasset://textures/face.png", "where":"Players.Guest1.PlayerGui.Hud.Icon", "reason":"request failed"},
            {"kind":"mesh", "asked":"rbxasset://fonts/torso.mesh", "where":"(redacted)", "reason":"HTTP 404"},
            {"kind":"image", "asked":"a web address", "where":"Workspace.Sign.Decal", "reason":"request failed"},
            {"kind":"image", "asked":"(redacted)", "where":"(redacted)", "reason":"unknown"},
            {"kind":"mesh", "asked":"rbxasset://fonts/head.mesh", "where":"Workspace.A", "reason":"unknown"},
        ]));
        assert!(report.get("assets_failed_no_id_omitted").is_none());
        for n in 0..40 {
            fail(&mut log, &format!(r#"Image "rbxasset://textures/{n}.png" failed to load in "Hud": Request failed"#));
        }
        let report = told(&log);
        assert_eq!(report["assets_failed_no_id"].as_array().unwrap().len(), MAX_UNNAMED);
        assert_eq!(report["assets_failed_no_id_omitted"], 40 + 5 - MAX_UNNAMED);
        assert_eq!(report["assets_failed_why"]["request failed"], 43);
        assert!(told(&PlayLog::new(1, false)).as_object().unwrap().is_empty());
    }

    #[test]
    fn reason_samples_can_end_while_asset_totals_keep_growing() {
        let mut log = PlayLog::new(1, true);
        for seq in 1u64..=66 {
            let text = format!("Image \"id\" failed to load in \"Hud\": HTTP {}", 400 + seq.min(65));
            log.record(&line(seq, LogKind::Print, "kiustudio", &text), &scripted());
        }
        log.record(&line(67, LogKind::Error, "kiustudio", "Image \"id\" failed to load in \"Hud\": HTTP 401"), &scripted());
        assert_eq!((log.assets, log.reasons.len(), log.reasons_dropped), (67, 64, 2));
        assert_eq!(log.reasons.get("HTTP 401"), Some(&json!(2)));
        assert_eq!(log.problems.errors, 0);
        assert!(!log.incomplete());
    }

    #[test]
    fn unique_plain_kicks_have_a_hard_limit_and_cannot_hide_late_errors() {
        let mut log = PlayLog::new(1, true);
        let mode = LogMode::Plain { player: "Guest", probe: None };
        for seq in 1..=33 {
            let text = format!("[kiustudio] Player:Kick(\"reason {seq}\")");
            log.record(&line(seq, LogKind::Warn, "kiustudio", &text), &mode);
        }
        log.record(&line(34, LogKind::Error, "server", "late"), &mode);
        assert_eq!(log.plain_kicks().len(), 32);
        assert!(log.incomplete());
        assert_eq!(log.kicks_seen, 33);
        assert_eq!((log.kicks_lost, log.problems.errors, log.problems.warnings), (1, 1, 0));
        assert_eq!(log.problems.report()["groups"][0]["message"], "late");
    }

    #[test]
    fn missing_records_break_stack_continuity_and_invalidate_a_clean_snapshot() {
        let mut log = PlayLog::new(1, false);
        log.record(&line(1, LogKind::Warn, "server", "early"), &scripted());
        log.record(&line(3, LogKind::Info, "server", "Stack: unrelated"), &scripted());
        assert!(log.interrupted());
        assert!(log.problems.report()["groups"][0].get("stack").is_none());
        let mut report = json!({"ok":true, "stopped":"step 2 failed","perf":{"schema":1}});
        log.annotate(&mut report);
        let diagnostics = api_diagnostics::inspect(&json!({"gaps":[],"events_fired":[]}), None, !log.incomplete(), 1);
        api_diagnostics::attach(&mut report, diagnostics);
        assert_eq!(report["ok"], false);
        assert_eq!(report["perf"]["schema"], 1);
        assert_eq!(report["log_incomplete"]["sequence_gap"], true);
        assert_eq!(report["stopped"], "step 2 failed (incomplete log)");
        assert_eq!(report["api_diagnostics"]["status"], "inconclusive");
    }

    #[test]
    fn replies_cannot_evict_each_other_or_be_returned_partially() {
        let token = engine::token();
        let mut log = PlayLog::new(1, false);
        for seq in 1..=65 {
            log.record(&line(seq, LogKind::Print, "", &format!("{token}{seq}")), &scripted());
        }
        log.record(&line(66, LogKind::Error, "server", &format!("{token}error")), &scripted());
        assert_eq!(log.problems.errors, 1);
        assert!(log.interrupted());
        assert_eq!((log.signals.len(), log.signals_lost), (64, 1));
        assert_eq!(log.take_signal(|_| true).unwrap().text, format!("{token}1"));
        assert!(log.take_signal(|l| l.text == format!("{token}65")).is_none());
        assert!(log.prints.is_none());
    }

    #[test]
    fn a_muted_source_still_answers_and_still_tells_its_fault() {
        let mut log = PlayLog::new(5, false);
        log.mute("client", vec!["Link".into(), "host:".into()]);
        log.relay(["play:3: game error".to_string(), "Link of the game".into()].into());
        let token = engine::token();
        for item in [
            line(1, LogKind::Error, "client", "play:3: game error"),
            line(2, LogKind::Error, "client", "Link of the game"),
            line(3, LogKind::Error, "server", "Link: a game that says the same"),
            line(4, LogKind::Info, "client", &format!("{token}reply")),
            line(5, LogKind::Warn, "client", "host:1: only a warning"),
        ] {
            log.record(&item, &scripted());
        }
        assert_eq!((log.problems.errors, log.fault()), (1, None));
        assert!(log.take_signal(|l| l.text.starts_with(&token)).is_some());
        log.record(&line(6, LogKind::Error, "client", "x:1: Link: broken"), &scripted());
        log.record(&line(7, LogKind::Error, "client", "Link: later"), &scripted());
        assert_eq!((log.problems.errors, log.fault()), (1, Some("x:1: Link: broken")));
        assert!(!log.incomplete());
    }

    #[test]
    fn a_muted_source_never_hides_an_error_it_cannot_explain() {
        let muted = || {
            let mut log = PlayLog::new(5, false);
            log.mute("client", vec!["host:".into()]);
            log
        };
        // relayed once, so the second one is not the game's
        let mut log = muted();
        log.relay(["again".to_string()].into());
        for seq in 1..=2 {
            log.record(&line(seq, LogKind::Error, "client", "again"), &scripted());
        }
        assert_eq!((log.problems.errors, log.fault()), (1, None));

        // an engine error has no place in its text, only in the stack
        for (stack, fault) in [("Stack: host:12 function post", Some("invalid argument #1")), ("Stack: Animate:3", None)] {
            let mut log = muted();
            log.record(&line(1, LogKind::Error, "client", "invalid argument #1"), &scripted());
            log.record(&line(2, LogKind::Info, "client", stack), &scripted());
            log.record(&line(3, LogKind::Info, "client", "Stack: host:99 of something else"), &scripted());
            assert_eq!((log.problems.errors, log.fault()), (1, fault));
        }

        let mut log = muted();
        log.record(&line(1, LogKind::Error, "client", "Script timeout: exhausted allowed execution time em host:40 (the thread was terminated)"), &scripted());
        assert!(log.fault().is_some_and(|text| text.starts_with("Script timeout")));
    }

    #[test]
    fn compact_report_reserves_the_first_error_without_bloating_the_normal_result() {
        let plan = Plan::parse(&json!({"steps":[], "limit":1}), 1).unwrap();
        let stage = Stage {
            players: vec![Player { name: "Guest".into(), user_id: -1 }],
            data_dir: PathBuf::new(), temp: PathBuf::new(), allow_http: false,
        };
        let mut log = PlayLog::new(plan.limit, false);
        for item in [
            line(1, LogKind::Warn, "server", "first"),
            line(2, LogKind::Print, "client", "print"),
            line(3, LogKind::Warn, "server", "second"),
            line(4, LogKind::Error, "server", "failure"),
            line(5, LogKind::Error, "server", "different"),
        ] {
            log.record(&item, &scripted());
        }
        let mut played = Played {
            perf: None, diagnostics: None, visual: None, device: None, ok: true, steps_ok: true,
            load_ms: None, engine_ms: 0, warmup_ms: 0, scenario_ms: 0, finish_ms: 0,
            steps: vec![], failed: None, skipped: 0, until: None, watched: vec![],
            stopped: "step 1 failed".into(), stop_reason: Some(Stop::Budget.reason()), place_id: 0, screen: [1280., 720.],
            played: 2.0, real: 0.0, log,
            gaps: json!({"total":0,"items":[]}), layout: None, probe: None, layout_gaps: vec![], fault: None,
        };
        let report = run_json(&plan, &mut played, &stage);
        assert_eq!(report["ok"], true);
        assert_eq!(report["errors"], json!([{"count":1,"message":"failure","t":2.0}]));
        assert_eq!(report["errors_more"], 1);
        assert_eq!(report["warnings_more"], 2);
        // the step it ended in does not hide what ended it
        assert_eq!((&report["stopped"], &report["stop_reason"]), (&json!("step 1 failed"), &json!("real_time")));
        let told = not_covered(&plan, std::slice::from_ref(&played), &stage);
        assert!(told.iter().any(|line| line.starts_with("simulated values: game.PlaceId 0") && line.contains("1280x720")), "{told:?}");
        assert!(report["summary"].as_str().unwrap().contains("2 errors"));
        for key in ["log_incomplete", "problems", "output", "perf", "visual", FAULT] {
            assert!(report.get(key).is_none());
        }
        played.fault = Some(GRAPHICS_FAULT);
        assert_eq!(run_json(&plan, &mut played, &stage)[FAULT], GRAPHICS_FAULT);
    }
}

// Studio resource discovery is cached at the first engine startup in this test process.
// One test at a time holds the engine's clock.
#[cfg(test)]
pub(crate) fn perf_gate() -> std::sync::MutexGuard<'static, ()> {
    perf::TEST_GATE.lock().unwrap_or_else(|p| p.into_inner())
}

#[cfg(test)]
pub(crate) fn seal_test_engine() {
    static ONCE: std::sync::Once = std::sync::Once::new();
    ONCE.call_once(|| unsafe {
        std::env::set_var("KIU_LOCAL_STORES", "1");
        std::env::set_var("KIUSTUDIO_SUPPORT_DIR", std::env::temp_dir().join(format!("studioworkflow-play-support-{}", std::process::id())));
        replication::go_offline();
    });
    engine::set_network(false);
}

#[cfg(test)]
mod perf_tests {
    use super::*;

    fn coverage(snapshot: Value) -> (Value, Value) {
        let mut perf = json!({"schema":1});
        let items = touched_gaps(snapshot, Some(&mut perf));
        (perf, engine::limit_gaps(Value::Array(items), 1))
    }

    #[test]
    fn gap_signature_ignores_order_and_sites_but_covers_omitted_rows() {
        let first = json!({"class":"A","member":"Flag","kind":"default-only","count":7});
        let second = json!({"class":"B","member":"Call","kind":"stub","count":2,"scripts":{"step:1":2}});
        let snapshot = json!({"gaps":[first,second],"events_fired":[]});
        let (base, shown) = coverage(snapshot.clone());
        let signature = base["gap_signature"].as_str().unwrap();
        assert_eq!(signature.len(), 16);
        assert!(signature.bytes().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        assert_eq!(shown, json!({"total":2,"items":[first],"more":1}));
        let mut reversed = json!({"gaps":[second,first],"events_fired":[]});
        reversed["gaps"][0]["scripts"] = json!({"other:2":1});
        assert_eq!(coverage(reversed).0, base);
        for (field, value) in [
            ("class", json!("C")), ("member", json!("Other")), ("kind", json!("write-ignored")), ("count", json!(3)),
        ] {
            let mut changed = snapshot.clone();
            changed["gaps"][1][field] = value;
            let (perf, same_display) = coverage(changed);
            assert_eq!(same_display, shown);
            assert!(perf["gap_signature"].is_string());
            assert_ne!(perf, base, "{field}");
        }
        assert_eq!(touched_gaps(snapshot, None), vec![first, second]);
    }

    #[test]
    fn zero_gaps_omit_the_signature_but_bad_snapshots_explicitly_report_unknown() {
        let helper = json!({"class":"A","member":"Flag","kind":"stub","count":1,"scripts":{"play_test:1":1}});
        for rows in [json!([]), json!([helper])] {
            let (perf, shown) = coverage(json!({"gaps":rows,"events_fired":[]}));
            assert!(perf.get("gap_signature").is_none());
            assert_eq!(shown["total"], 0);
        }
        let invalid = |snapshot| {
            let (perf, _) = coverage(snapshot);
            assert_eq!(perf.get("gap_signature"), Some(&Value::Null));
        };
        for snapshot in [
            Value::Null, json!([]), json!({}), json!({"gaps":[]}), json!({"gaps":null,"events_fired":[]}),
            json!({"gaps":[],"events_fired":[false]}), json!({"gaps":[null],"events_fired":[]}),
            json!({"gaps":vec![Value::Null; MAX_GAP_ROWS + 1],"events_fired":[]}),
        ] {
            invalid(snapshot);
        }
        for (field, bad) in [
            ("class", json!(" ")), ("member", json!(2)), ("kind", Value::Null), ("count", json!(true)),
            ("count", json!(0)), ("count", json!(2)), ("scripts", json!({"play_test:0":1})),
            ("member", json!("x".repeat(1025))),
        ] {
            let mut row = helper.clone();
            row[field] = bad;
            invalid(json!({"gaps":[row],"events_fired":[]}));
        }
    }

    fn blank(request: Value) -> Value {
        let _gate = perf_gate();
        let temp = std::env::temp_dir().join(format!("sw-clock-{}", std::process::id()));
        std::fs::create_dir(&temp).unwrap();
        let stage = Stage {
            data_dir: temp.join("data"), temp, allow_http: false,
            players: vec![Player { name: "Player1".into(), user_id: -1 }],
        };
        seal_test_engine();
        let result = scripted(&request, &|| Ok(Doc::new(kiu_core::io::new_place(true))), &stage, false);
        let _ = std::fs::remove_dir_all(&stage.temp);
        result.unwrap()
    }

    #[test]
    fn a_check_repeats_actions_and_observes_fresh_values_with_no_extra_ticks() {
        let read = "workspace:GetAttribute('Round') or 0";
        let ready = "workspace:GetAttribute('Round') == 3";
        let result = blank(json!({
            "mode":"check", "seconds":1, "watch":{"round":read}, "until":ready, "probe":read,
            "steps":[
                {"run":"local n = (workspace:GetAttribute('Round') or 0) + 1\nworkspace:SetAttribute('Round', n)\nreturn {n, n*2}",
                 "times":3, "expect":"workspace:GetAttribute('Round') > 0"},
                {"wait":ready},
                {"run":read,"every":0}
            ]
        }));
        assert_eq!(result["ok"], true, "{result}");
        assert_eq!(result["time"]["played"], 0.5);
        assert_eq!(result["steps"][0]["changed"]["round"], 3);
        assert_eq!(result["steps"][0]["value"], json!([3,6]));
        assert_eq!(result["steps"][1]["wait"], ready);
        assert_eq!(result["steps"][2]["run"], read);
        assert_eq!(result["steps"][2]["value"], 3);
        assert_eq!(result["watch"]["round"], json!({"from":0,"to":3,"changes":3,"seen":[0,1,2,3]}));
        assert_eq!(result["probe"], json!({"finished":true,"value":3}));
    }

    #[test]
    fn ui_can_observe_equal_same_frame_clocks_and_a_later_explicit_tick() {
        let code = r#"
            local title = Instance.new("TextLabel")
            title.Text = "first"
            local first = os.clock()
            title.Text = "second"
            local second = os.clock()

            task.wait()
            local advanced = os.clock() > second
            local visibleText = title.Text
            title:Destroy()
            return { sameFrame = first == second, advanced = advanced, text = visibleText }
        "#;
        let result = blank(json!({"steps":[{"run":code,"on":"client"}]}));
        assert_eq!(result["ok"], true, "{result}");
        assert_eq!(result["steps"][0]["value"], json!({"sameFrame":true, "advanced":true, "text":"second"}));
        assert!(result["not_covered"].as_array().unwrap().iter().any(|v| v.as_str().unwrap().starts_with("os.clock()")));
    }

    #[test]
    fn two_clicks_need_the_intervening_delay_on_each_device() {
        let mut request = json!({
            "seconds":1, "perf":true, "strict_apis":true, "device":["phone", "pc"],
            "steps":[{"click":[10,10]}, {"click":[10,10]}],
            "probe":include_str!("../../tests/fixtures/api_parity/scheduler.luau")
        });
        let report = blank(request.clone());
        assert_eq!(report["ok"], false);
        assert_ne!(report["api_diagnostics"]["status"], "pass");
        let runs = report["runs"].as_array().unwrap();
        assert_eq!(runs.len(), 2);
        for run in runs {
            assert_eq!(run["ok"], false);
            assert_eq!(run["failed_step"], 1);
            assert_eq!(run["steps_skipped"], 1);
            assert_eq!(run["steps"][0]["ok"], false);
            assert!(run["steps"][0]["why"].as_str().unwrap().contains("cap"));
            assert_eq!(run["probe"]["finished"], false);
            assert!(run.get("layout").is_none());
            assert_eq!(run["perf"]["frames"], 60);
            assert_eq!(run["api_diagnostics"]["complete"], false);
        }
        request["seconds"] = json!(2);
        request["strict_apis"] = json!(false);
        request["report"] = json!("full");
        request.as_object_mut().unwrap().remove("device");
        let complete = blank(request);
        assert_eq!(complete["ok"], true);
        assert_eq!(complete["stopped"], "steps done");
        assert_eq!(complete["steps"][1]["ok"], true);
        assert_eq!(complete["perf"]["frames"], 96);
        assert_eq!(complete["probe"]["finished"], true);
    }

    #[test]
    fn only_a_broken_engine_or_gpu_puts_the_process_in_doubt() {
        for stop in [None, Some(Stop::Cap), Some(Stop::Budget), Some(Stop::Log)] {
            assert_eq!(process_fault(stop.as_ref(), false), None);
            assert_eq!(process_fault(stop.as_ref(), true), Some(GRAPHICS_FAULT));
        }
        for gpu in [false, true] {
            assert_eq!(process_fault(Some(&Stop::Engine("no answer".into())), gpu), Some(ENGINE_FAULT));
        }
    }

    #[test]
    fn a_missing_image_and_a_failed_step_are_told_apart() {
        let _gate = perf_gate();
        seal_test_engine();
        let temp = std::env::temp_dir().join(format!("sw-steps-{}", std::process::id()));
        std::fs::create_dir(&temp).unwrap();
        let stage = Stage {
            data_dir: temp.join("data"), temp: temp.clone(), allow_http: false,
            players: vec![Player { name: "Player1".into(), user_id: -1 }],
        };
        for (step, passed) in [(json!({"wait":0.1}), true), (json!({"click":[-1,0]}), false)] {
            let plan = Plan::parse(&json!({"seconds":2, "steps":[step]}), 1).unwrap();
            let media = Media { run: None, identity: None, persist: false, seed: None, watch: OnceCell::new() };
            let doc = Doc::new(kiu_core::io::new_place(true));
            let mut played = play_once(&plan, None, doc, &stage.data_dir, &stage, &|| false, &media).unwrap();
            assert_eq!((played.steps_ok, played.ok), (passed, passed));
            // The picture of the same run, taken while an image was still on its way.
            played.visual = Some(json!({"render_incomplete":true, "captures":[]}));
            played.ok = false;
            let report = run_json(&plan, &mut played, &stage);
            assert_eq!(report["steps_ok"], passed, "{report}");
            assert_eq!((&report["ok"], &report["render_incomplete"]), (&json!(false), &json!(true)));
            let summary = report["summary"].as_str().unwrap();
            assert!(summary.contains("capture incomplete") && summary.ends_with("No step failed") == passed, "{summary}");
        }
        let _ = std::fs::remove_dir_all(temp);
    }

    #[test]
    fn a_comparison_left_undecided_by_a_missing_asset_is_a_failed_step() {
        let judged = |shot: Value, undecided| {
            let (mut shots, mut steps) = ([shot], [json!({"i":1, "capture":true, "ok":true})]);
            let (mut failed, mut stopped) = (None, "steps done".to_owned());
            let passed = steps_passed(Some(&mut shots), &mut steps, &mut failed, &mut stopped, undecided);
            assert_eq!(passed, failed.is_none() && steps[0]["ok"] == true);
            passed
        };
        let compared = json!({"step":1, "comparison":{"status":"pass", "reference":"run-1"}});
        assert!(judged(compared.clone(), None));
        assert!(!judged(compared, Some("candidate_assets")));
        assert!(judged(json!({"step":1}), Some("candidate_assets")), "a missing image alone fails no step");
    }

    #[test]
    fn a_run_without_its_own_limit_may_wait_longer_for_downloads() {
        let limits = |request: Value| Plan::parse(&request, 1).map(|plan| (plan.real, plan.more)).unwrap();
        assert_eq!(limits(json!({"steps":[{"wait":1}]})), (45.0, 90.0));
        assert_eq!(limits(json!({"steps":[{"wait":1}], "real_seconds":45})), (45.0, 0.0), "an explicit limit is a promise");
        let shot = json!({"capture":{"wait_assets":true}});
        assert_eq!(limits(json!({"steps":[shot, shot], "capture_dir":"unused"})), (105.0, 90.0));
        let video = json!({"capture":{"video":true,"fps":30,"duration":1}});
        assert_eq!(limits(json!({"steps":[video], "capture_dir":"unused"})), (600.0, 0.0));
    }

    #[test]
    fn cut_inputs_and_explicit_delays_never_count_as_complete() {
        for (frames, step, done) in [
            (30, json!({"wait":0.001}), 0),
            (30, json!({"click":[10,10]}), 0),
            (31, json!({"click":[10,10]}), 0),
            (35, json!({"click":[10,10],"every":0,"times":2}), 1),
            (60, json!({"key":"MouseButton1","hold":0.5}), 0),
            (60, json!({"key":"Touch","hold":1,"optional":true}), 0),
            (60, json!({"click":[10,10],"wait":0.5}), 0),
            (60, json!({"click":[10,10],"every":0.5}), 0),
            (60, json!({"wait":0,"times":2,"every":0.3}), 1),
        ] {
            let result = blank(json!({"seconds":f64::from(frames) * FRAME, "steps":[step]}));
            assert_eq!(result["ok"], false, "{step}");
            assert_eq!(result["failed_step"], 1);
            assert_eq!(result["steps"][0]["ok"], false);
            if step["times"] == 2 {
                assert_eq!(result["steps"][0]["done"], done);
            }
        }
    }

    #[test]
    fn only_the_last_implicit_settle_can_be_shortened() {
        for (seconds, steps) in [
            (0.5, json!([{"wait":0}])),
            (0.55, json!([{"click":[10,10]}])),
            (0.6, json!([{"click":[10,10],"every":0,"times":2}])),
            (1.0, json!([{"click":[10,10],"every":0.45}])),
            (1.0, json!([{"wait":0.5},{"wait":0}])),
        ] {
            let result = blank(json!({"seconds":seconds, "steps":steps}));
            assert_eq!(result["ok"], true, "{result}");
            assert_eq!(result["time"]["played"], seconds);
            assert_eq!(result["stopped"], "steps done");
        }
        let idle = blank(json!({"seconds":0.5}));
        assert_eq!(idle["ok"], true);
        assert_eq!(idle["stopped"], "ran its 0.5 s");
    }

    #[test]
    fn long_hold_crosses_the_engine_batch_limit_and_releases_before_the_cap() {
        let report = blank(json!({
            "seconds":12, "perf":true, "steps":[{"key":"MouseButton1","hold":11,"every":0}]
        }));
        assert_eq!(report["ok"], true);
        assert_eq!(report["perf"]["frames"], 30 + 660 + 1);
    }

    #[test]
    fn an_optional_failure_cannot_hide_the_next_required_input_or_a_clock_stop() {
        for steps in [
            json!([{"click":[-1,0],"optional":true},{"wait":0.5},{"click":[10,10]}]),
            json!([{"wait":0.5},{"wait":0},{"click":[10,10],"optional":true},{"wait":0}]),
        ] {
            let result = blank(json!({"seconds":1,"steps":steps}));
            assert_eq!(result["ok"], false);
            assert_eq!(result["failed_step"], 3);
            assert_eq!(result["steps"][2]["ok"], false);
            if steps.as_array().unwrap().len() == 4 {
                assert_eq!(result["steps_skipped"], 1);
            } else {
                assert_eq!(result["steps"][0]["why"], "click outside viewport");
            }
        }
    }

    #[test]
    fn only_enabled_profiling_changes_the_clock() {
        assert!(!FIELDS.contains(&"perf"));
        for request in [json!({}), json!({"perf":false}), json!({"perf":false,"strict_apis":true})] {
            assert!(!wanted(&request));
            assert!(Plan::parse(&request, 1).unwrap().perf.is_none());
        }
        let steps = json!({"steps":[],"perf":false});
        assert!(wanted(&steps));
        assert!(Plan::parse(&steps, 1).unwrap().perf.is_none());
        for request in [json!({"perf":true}), json!({"perf":{}}), json!({"mode":"play","perf":true})] {
            assert!(wanted(&request));
            let plan = Plan::parse(&request, 1).unwrap();
            assert_eq!(plan.perf, Some(perf::Options::default()));
            assert!(!plan.edit && plan.output.is_none());
            assert_eq!(plan.seconds, FREE_SECONDS);
        }
    }

    #[test]
    fn invalid_perf_cannot_bypass_preflight_as_a_plain_request() {
        for value in [
            Value::Null, json!(0), json!(1), json!("true"), json!([]), json!({"baseline":"previous"}),
            json!({"unknown":true}), json!({"top":0}), json!({"samples":33}), json!({"scripts":null}),
            json!({"physics":1}), json!({"memory":"false"}),
        ] {
            let request = json!({"perf":value});
            assert!(wanted(&request));
            assert!(Plan::parse(&request, 1).err().unwrap().contains("perf"));
        }
        for mode in [json!("edit"), Value::Null, json!(false)] {
            let request = json!({"mode":mode,"perf":true});
            assert_eq!(Plan::parse(&request, 1).err().unwrap(), "perf requires mode=play");
        }
    }

    #[test]
    fn simulated_capture_user_keeps_http_profile_seed_and_player_guards() {
        let mut request = json!({"steps":[{"capture":true}],"capture_dir":"unused","user":-8});
        assert!(!Plan::parse(&request, 1).unwrap().edit);
        assert!(Plan::parse(&request, 2).err().unwrap().contains("players"));
        request["user"] = json!("Simulated");
        assert!(Plan::parse(&request, 1).is_ok());
        for (key, value) in [
            ("allow_http", json!(true)), ("profile_dir", json!("unused")), ("reset_profile", json!(true)),
            ("seed_from_real", json!(true)), ("seed", json!([{}])), ("players", json!([1])),
        ] {
            let mut bad = request.clone();
            bad[key] = value;
            assert!(Plan::parse(&bad, 1).is_err(), "{key}");
        }
    }

    #[test]
    fn ordinary_frames_also_need_complete_asset_evidence() {
        let info = json!({
            "ui_pending":0,"assets_pending":0,"fonts_pending":false,"sky_missing":false,
            "missing":{"meshes":[],"textures":[],"loading":false,"pending":0}
        });
        assert!(visual::complete(&info));
        for (field, value) in [("/assets_pending",json!(1)),("/fonts_pending",json!(true)),("/missing/meshes",json!([1])),
            ("/ui_pending",json!(1)),("/missing/loading",json!(true)),("/sky_missing",json!(true))] {
            let mut incomplete = info.clone();
            *incomplete.pointer_mut(field).unwrap() = value;
            assert!(!visual::complete(&incomplete));
        }
    }

    #[test]
    fn perf_forces_implicit_edit_to_play_and_keeps_capture_limits() {
        let mut request = json!({
            "capture_dir":"unused", "steps":[{"capture":{"from":[0,0,10],"at":[0,0,0]}}]
        });
        assert!(Plan::parse(&request, 1).unwrap().edit);
        request["perf"] = json!(false);
        assert!(Plan::parse(&request, 1).unwrap().edit);
        request["mode"] = json!("edit");
        assert!(Plan::parse(&request, 1).unwrap().edit);
        for option in [json!(true), json!({"top":2})] {
            request["perf"] = option;
            assert_eq!(Plan::parse(&request, 1).err().unwrap(), "perf requires mode=play");
            let mut implicit = request.clone();
            implicit.as_object_mut().unwrap().remove("mode");
            assert!(!Plan::parse(&implicit, 1).unwrap().edit);
            implicit["mode"] = json!("play");
            assert!(!Plan::parse(&implicit, 1).unwrap().edit);
            for (field, value) in [
                ("allow_http", json!(true)), ("profile_dir", json!("unused")), ("device", json!(["pc","phone"])),
            ] {
                let mut invalid = implicit.clone();
                invalid[field] = value;
                assert!(Plan::parse(&invalid, 1).is_err());
            }
        }
    }

    #[test]
    fn capped_step_finishes_the_session_and_keeps_the_failure_in_the_visual_report() {
        let _gate = perf_gate();
        let plan = Plan::parse(&json!({
            "perf":true, "strict_apis":true, "seconds":0.75, "steps":[{"wait":3},{"wait":1}]
        }), 1).unwrap();
        let temp = std::env::temp_dir().join(format!("sw-perf-{}", std::process::id()));
        std::fs::create_dir(&temp).unwrap();
        let stage = Stage {
            data_dir: temp.join("data"), temp, allow_http: false,
            players: vec![Player { name: "Player1".into(), user_id: -1 }],
        };
        seal_test_engine();
        let media = Media { run: None, identity: None, persist: false, seed: None, watch: OnceCell::new() };
        let result = play_once(&plan, None, Doc::new(kiu_core::io::new_place(true)), &stage.data_dir, &stage, &|| false, &media);
        let _ = std::fs::remove_dir_all(&stage.temp);
        assert!(!kiu_engine::profiler::scripts_on());
        let mut played = result.unwrap();
        // Exercise the visual report branch without requesting a renderer.
        played.visual = Some(json!({"mode":"play","frames":0,"captures":[]}));
        let report = run_json(&plan, &mut played, &stage);
        assert_eq!(report["ok"], false);
        assert_eq!(report["failed_step"], 1);
        assert_eq!(report["stopped"], "step 1 failed");
        assert_eq!(report["steps_skipped"], 1);
        assert!(report["steps"][0]["why"].as_str().unwrap().contains("cap"));
        assert!(matches!(report["api_diagnostics"]["status"].as_str(), Some("inconclusive" | "fail")));
        assert_eq!(report["visual"]["frames"], 0);
        assert_eq!(report["perf"]["schema"], 1);
        assert_eq!(report["perf"]["frames"], 45);
        assert_eq!(report["perf"]["trends"]["frames"], json!([45]));
        assert_eq!(report["perf"]["metrics"]["virtual_seconds"], 0.75);
    }

    #[test]
    fn scripted_play_times_each_device_without_profiling_but_omits_phases_for_checks() {
        let touch = "game:GetService('UserInputService').TouchEnabled";
        let play = blank(json!({
            "mode":"play", "device":["phone","pc"], "seconds":1, "steps":[{"wait":0.1}],
            "on":"client", "watch":{"touch":touch}, "probe":touch, "probe_target":"client"
        }));
        let runs = play["runs"].as_array().unwrap();
        assert_eq!(runs.len(), 2);
        for (run, expected) in runs.iter().zip([true, false]) {
            assert_eq!(run["probe"], json!({"finished":true,"value":expected}));
            assert_eq!(run["watch"]["touch"], json!({"from":expected,"to":expected,"changes":0}));
            assert!(run.get("perf").is_none());
            for phase in ["load", "engine", "warmup", "scenario", "finish"] {
                assert!(run["time"]["phases_ms"][phase].is_u64(), "{phase}: {run}");
            }
        }
        let check = blank(json!({"mode":"check", "seconds":1, "steps":[{"wait":0.1}]}));
        assert!(check["time"]["played"].is_number());
        assert!(check["time"].get("phases_ms").is_none());
    }
}

#[cfg(test)]
mod visual_tests {
    use super::*;

    #[test]
    fn pictures_date_effects_in_short_steps_without_changing_the_batch_total() {
        let mut steps = Vec::new();
        let mut at = Vec::new();
        let done = step_batch(601, true, |n| { steps.push(n); Ok(n) }, |n| at.push(n));
        assert_eq!(done, Ok(601));
        assert_eq!(steps.len(), 101);
        assert_eq!(&steps[..100], &[6; 100]);
        assert_eq!(steps[100], 1);
        assert_eq!(at, (6..=600).step_by(6).chain([601]).collect::<Vec<u32>>());
        steps.clear();
        assert_eq!(step_batch(600, false, |n| { steps.push(n); Ok(n) }, |_| panic!()), Ok(600));
        assert_eq!(steps, [600]);
    }

    #[test]
    fn effect_steps_stop_on_empty_short_or_failed_batches() {
        assert_eq!(step_batch(0, true, |_| panic!(), |_| panic!()), Ok(0));
        let mut at = Vec::new();
        assert_eq!(step_batch(8, true, |n| Ok(if n == 2 { 1 } else { n }), |n| at.push(n)), Ok(7));
        assert_eq!(at, [6, 7]);
        at.clear();
        let result = step_batch(8, true, |n| if n == 2 { Err("stopped".into()) } else { Ok(n) }, |n| at.push(n));
        assert_eq!(result, Err((6, "stopped".into())));
        assert_eq!(at, [6]);
        assert_eq!(step_batch(8, true, |_| Ok(0), |n| assert_eq!(n, 0)), Ok(0));
    }

    fn comparison_step() -> Value {
        json!({"capture":{"from":[0,0,10],"at":[0,0,0],"compare":{"run":"run-abc12345","frame":99}},"times":2})
    }

    #[test]
    fn validate_repetitions_before_play_or_edit_without_rendering() {
        for mode in ["play", "edit"] {
            let mut request = json!({"mode":mode,"capture_dir":"unused","steps":[comparison_step()]});
            let plan = Plan::parse(&request, 1).unwrap();
            assert_eq!(plan.steps[0].times, 2);
            let session = plan.session(None, Instant::now()).unwrap();
            let report = plan.visual_report(session, 0);
            assert_eq!(report["comparisons_requested"], 2);
            assert_eq!(report["frames"], 0);
            assert!(report["captures"].as_array().unwrap().is_empty());
            request["steps"][0]["optional"] = json!(true);
            assert!(Plan::parse(&request, 1).err().unwrap().contains("optional"));
            request["steps"][0]["optional"] = json!(false);
            for times in [Value::Null, json!(0), json!(-1), json!(1.2), json!("2"), json!(true), json!(3)] {
                request["steps"][0]["times"] = times;
                assert!(Plan::parse(&request, 1).is_err());
            }
        }
        let ordinary = Step::parse(0, &json!({"capture":true,"optional":true}), Side::Server).unwrap();
        assert!(ordinary.optional);
    }

    fn shot(step: usize, frame: u32) -> Value {
        json!({"step":step,"frame":frame,"path":"frame.png","comparison":{
            "reference":{"run":"run-abc12345","frame":frame,"tolerance":2,"max_changed_ratio":0.001},
            "status":"pass","changed_pixels":0,"max_delta_rgba":[0,0,0,0]
        }})
    }

    #[test]
    fn incomplete_log_with_no_observed_asset_failure_still_blocks_comparison() {
        let mut shots = [shot(1, 1)];
        let mut steps = [json!({"i":1,"capture":true,"ok":true})];
        let mut failed = None;
        let mut stopped = "steps done".to_string();
        reconcile_comparisons(&mut shots, &mut steps, &mut failed, &mut stopped, "incomplete_log");
        assert_eq!(steps[0]["ok"], false);
        assert_eq!(shots[0]["comparison"]["status"], "inconclusive");
        assert_eq!(shots[0]["comparison"]["reason"], "incomplete_log");
        assert!(shots[0]["comparison"].get("changed_pixels").is_none());
        assert_eq!(shots[0]["path"], "frame.png");
        assert_eq!(failed.unwrap().0, 1);
    }

    #[test]
    fn late_assets_fail_the_actual_steps_before_strict_diagnostics() {
        let mut steps = [
            json!({"i":1,"capture":true,"optional":true,"ok":false,"why":"no frame"}),
            json!({"i":2,"capture":true,"times":2,"ok":true}),
            json!({"i":3,"capture":true,"ok":true}),
        ];
        let mut shots = [shot(2, 1), shot(2, 2), shot(3, 3)];
        let mut failed = None;
        let mut stopped = "steps done".to_owned();
        reconcile_comparisons(&mut shots, &mut steps, &mut failed, &mut stopped, "candidate_assets");
        assert_eq!(failed.as_ref().unwrap().0, 2);
        assert_eq!(stopped, "step 2 failed");
        assert_eq!(steps[0]["why"], "no frame");
        assert_eq!(steps[1]["done"], 0);
        assert!(steps.iter().all(|step| step["ok"] == false));
        for (i, frame) in shots.iter().enumerate() {
            let previous = shot(2, i as u32 + 1);
            assert_eq!(frame["path"], previous["path"]);
            assert_eq!(frame["comparison"], json!({
                "status":"inconclusive","reason":"candidate_assets","reference":previous["comparison"]["reference"]
            }));
        }
        let diagnostics = api_diagnostics::inspect(&json!({"gaps":[],"events_fired":[]}), None, failed.is_none(), 1);
        assert_eq!(diagnostics["status"], "inconclusive");
    }

    #[test]
    fn an_existing_failure_keeps_its_diagnosis_and_missing_frames_stay_absent() {
        let mut steps = [json!({"i":1,"capture":true,"ok":true}), json!({"i":2,"capture":true,"ok":false,"why":"bad crop"})];
        let mut shots = [shot(1, 1), shot(2, 2)];
        shots[1]["comparison"] = json!({"status":"inconclusive","reason":"crop_mismatch"});
        let mut failed = Some((2, "bad crop".to_string()));
        let mut stopped = "step 2 failed".to_string();
        reconcile_comparisons(&mut shots, &mut steps, &mut failed, &mut stopped, "candidate_assets");
        assert_eq!(shots[0]["comparison"]["reason"], "candidate_assets");
        assert_eq!(shots[1]["comparison"]["reason"], "crop_mismatch");
        assert_eq!(steps[1]["why"], "bad crop");
        assert_eq!(failed, Some((2, "bad crop".to_string())));
        assert_eq!(stopped, "step 2 failed");
    }
}
