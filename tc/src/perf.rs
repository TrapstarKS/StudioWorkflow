//! Opt-in performance report of a scripted Play: the `"perf"` field of a play_test request.
//!
//! Every number comes from what kiu-engine already measures: its script profile
//! (`kiu_engine::profiler`), the step phases, `Engine::stats` and `Engine::physics_stats`. What the
//! engine does not give is left out and named in `not_measured`; nothing is derived to fill a gap.
//! A run that asked for script data and could not read it says why in `scripts_unavailable`.
//!
//! A `Session` makes no thread and no GPU device. It reads on the caller's thread, between
//! `Engine::step` batches, less often as the run gets longer.
//!
//! Wiring: `Session::start` once the Play has started and before its first step; `before_step` and
//! `after_step` around each `Engine::step` that succeeded; `finish` while the Play still runs and
//! before the host's own last reads (probe, layout audit). A session dropped without `finish`
//! still switches off the profile it switched on.

use kiu_engine::profiler::{self, ScriptTimes};
use kiu_engine::{Engine, RunTarget, StepPhases};
use serde_json::{Map, Value, json};
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;

const SCHEMA: u64 = 1;
const FRAMES_PER_SECOND: f64 = 60.0;
// frames before the first observation and the least between two (1 s of game time)
const SPACING: u64 = 60;
// engine reads a run may make for each observation it keeps; the final one is not counted
const READS_PER_SAMPLE: usize = 12;
// rows asked of each engine ranking; one that comes back this long may have been cut
const RANKING: usize = 256;
// observations a trend needs, each one comparable with the others
const COMPARABLE: usize = 4;
const MAX_PHASES: usize = 16;
const MAX_SECTIONS: usize = 8;
const MAX_NOTES: usize = 16;
// characters of a script, remote or instance name shown whole; a longer one becomes a marked label
const NAME: usize = 160;
// kiu-engine's site for calls made outside a timed resume
const ENGINE_NO_SITE: &str = "<fora de retomada>";
const NO_SITE: &str = "(outside a resume)";

const BUSY: &str = "script time, API calls, remotes and step phases: another profiled run in this process holds the engine's profile";
const FOREIGN: &str = "script time, API calls and remotes: the engine's script profile was already on for another reader";
const OTHER_CLIENTS: &str = "clients 2 and up: heap, tasks and connections come from the first client only, and [client] script time is the sum of every client";
const SERVER_UNREAD: &str = "server heap, tasks and connections: the engine did not answer every read";
const CLIENT_UNREAD: &str = "client heap, tasks and connections: the engine did not answer every read";
const INTERRUPTED: &str = "script time, API calls and remotes: another reader switched the engine's script profile off or started it again during the run";
const READS_SPENT: &str = "observations past the read budget: only the final one was taken";
const MORE_PHASES: &str = "step phases past the first 16 names: their time is in engine_step_ms only";
const MORE_SECTIONS: &str = "physics sections past the first 8 names: their time is in physics_ms only";
const NO_PHYSICS: &str = "physics: the engine answered no read (no physics in this Play)";
const NO_PHYSICS_WINDOW: &str = "physics time: the totals at the start of the run are not known, or the physics world restarted or did not step";
const LIMITS: [&str; 5] = [
    "function and line self time: a resume is charged whole to the line it resumed at, callees and engine calls included",
    "frame time percentiles: the engine keeps the sum and the longest step, not each frame",
    "garbage collection, allocations and destroyed instances: the engine does not count them, and heap bytes include garbage not collected yet",
    "replication traffic: server and clients share one DataModel; remote bytes are argument sizes as the engine holds them",
    "Roblox timings: these are this engine's wall-clock times on this machine",
];
const SUSPECT_NOTE: &str = "A suspect is a count per script or signal that never fell, rose at least 3 times and was still rising in the last third of the frames it was observed over, across 4 or more comparable observations. A rise in a long gap between observations, which nothing places in that third, makes none. Counts per script leave the test's own Luau out; counts per signal cannot. A game that is loading, spawning or filling its world rises too: growth is not proof of a leak, and heap alone never makes a suspect.";

// physics_stats counts reported as they are at the end of the run
const PHYSICS_COUNTS: [&str; 14] = [
    "parts_in_sim",
    "static_parts",
    "bodies",
    "dynamic_bodies",
    "awake_assemblies",
    "awake_parts",
    "colliders",
    "contact_pairs",
    "touching_pairs",
    "joints",
    "constraints",
    "movers",
    "characters",
    "terrain_chunks",
];

// report name, then where Engine::stats keeps the ranking: section, list, key of a row
const KINDS: [(&str, &str, &str, &str); 3] = [
    ("tasks_by_script", "threads", "by_script", "script"),
    ("connections_by_script", "connections", "by_script", "script"),
    ("connections_by_signal", "connections", "by_signal", "signal"),
];

// --- request ---

#[derive(Clone, Debug, PartialEq)]
pub struct Options {
    top: usize,
    samples: usize,
    scripts: bool,
    memory: bool,
    physics: bool,
}

impl Default for Options {
    fn default() -> Self {
        Options { top: 10, samples: 8, scripts: true, memory: true, physics: true }
    }
}

/// Whether a request's `perf` asks for the report. Null stands for an absent field here, and
/// neither it nor false asks: the run and its report stay as they were. A caller that takes an
/// explicit `null` for a mistake tells it from absence before calling.
pub fn requested(value: &Value) -> bool {
    !matches!(value, Value::Null | Value::Bool(false))
}

/// The options of a request's `perf`, with Null for an absent field as in `requested`.
pub fn parse(value: &Value) -> Result<Option<Options>, String> {
    let fields = match value {
        Value::Null | Value::Bool(false) => return Ok(None),
        Value::Bool(true) => return Ok(Some(Options::default())),
        Value::Object(fields) => fields,
        other => return Err(format!("perf is true, or an object with top, samples, scripts, memory and physics, not {other}")),
    };
    let mut options = Options::default();
    for (name, item) in fields {
        match name.as_str() {
            "top" => options.top = whole(item, "top", 1, 50)?,
            "samples" => options.samples = whole(item, "samples", 4, 32)?,
            "scripts" => options.scripts = flag(item, "scripts")?,
            "memory" => options.memory = flag(item, "memory")?,
            "physics" => options.physics = flag(item, "physics")?,
            "baseline" => return Err("perf.baseline is resolved by the MCP tool; play_test does not take it".into()),
            other => return Err(format!("perf has no field {other}; it takes top, samples, scripts, memory and physics")),
        }
    }
    Ok(Some(options))
}

fn whole(value: &Value, name: &str, low: u64, high: u64) -> Result<usize, String> {
    match value.as_u64() {
        Some(number) if (low..=high).contains(&number) => Ok(number as usize),
        _ => Err(format!("perf.{name} is a whole number from {low} to {high}, not {value}")),
    }
}

fn flag(value: &Value, name: &str) -> Result<bool, String> {
    value.as_bool().ok_or_else(|| format!("perf.{name} is true or false, not {value}"))
}

// --- what a run can be asked ---

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Vm {
    Server,
    Client,
}

impl Vm {
    const ALL: [Vm; 2] = [Vm::Server, Vm::Client];

    fn label(self) -> &'static str {
        match self {
            Vm::Server => "server",
            Vm::Client => "client",
        }
    }

    fn index(self) -> usize {
        match self {
            Vm::Server => 0,
            Vm::Client => 1,
        }
    }
}

/// The engine reads of a session. `Engine` answers them; tests answer from memory.
pub trait Source {
    /// `Engine::stats` of one VM, each ranking cut at `top` rows.
    fn vm(&self, vm: Vm, top: usize) -> Result<Value, String>;
    /// `Engine::physics_stats`: running totals since the physics world started.
    fn physics(&self, top: usize) -> Result<Value, String>;
    /// Instances in the tree of the Play DataModel, the root included.
    fn instances(&self) -> Option<u64>;
}

impl Source for Engine {
    fn vm(&self, vm: Vm, top: usize) -> Result<Value, String> {
        // the engine reads the first client only, whatever the number of players
        let target = match vm {
            Vm::Server => RunTarget::Server,
            Vm::Client => RunTarget::Client,
        };
        self.stats(target, top)
    }

    fn physics(&self, top: usize) -> Result<Value, String> {
        self.physics_stats(top)
    }

    fn instances(&self) -> Option<u64> {
        let model = self.shared.model.read();
        let doc = model.play.as_ref()?;
        u64::try_from(doc.tree_count()).ok()
    }
}

// --- the engine's process-wide profile ---

static CLAIMED: AtomicBool = AtomicBool::new(false);

/// Tests that start a `Session` hold this: the claim and the engine's switch are process-wide.
#[cfg(test)]
pub static TEST_GATE: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// kiu-engine keeps its script profile and step phases in statics shared by every engine of the
/// process. One session at a time reads them, so two runs never mix or switch each other off.
struct Claim {
    // when this session switched the script profile on; None while the profile is not its own
    scripts: Option<Instant>,
}

impl Claim {
    fn take(scripts: bool) -> Option<Claim> {
        if CLAIMED.compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire).is_err() {
            return None;
        }
        // already on: some other reader owns that window, so it is neither read nor switched off
        let scripts = (scripts && !profiler::scripts_on()).then(|| {
            profiler::set_scripts(true);
            let _ = profiler::take_scripts();
            Instant::now()
        });
        // what earlier steps of this process left
        let _ = kiu_engine::take_step_phases();
        Some(Claim { scripts })
    }

    /// Ends this session's script window: its totals, with the profile switched off. None when
    /// the profile was never this session's, or when another reader switched it off or started
    /// it again: what is there now is theirs, so it is not emptied and not switched off.
    fn close(&mut self) -> Option<ScriptTimes> {
        // read before the engine reads its own clock, so a whole window is never the shorter one
        let held = self.scripts.take()?.elapsed().as_secs_f64();
        let times = profiler::peek_scripts();
        if !covers(&times, held) {
            return None;
        }
        profiler::set_scripts(false);
        Some(times)
    }
}

impl Drop for Claim {
    fn drop(&mut self) {
        let _ = self.close();
        CLAIMED.store(false, Ordering::Release);
    }
}

/// Whether `times` covers a profile held for `held` seconds. The engine starts the window when the
/// profile is switched on or taken, which `Claim::take` does before it notes the time: a shorter
/// window is one that somebody else started.
fn covers(times: &ScriptTimes, held: f64) -> bool {
    times.on && times.seconds >= held
}

/// Why a run that asked for script data has none. The words are the report's
/// `scripts_unavailable`: a host tells these runs from a malformed report by them.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Unavailable {
    // another profiled run of this process holds the claim
    Busy,
    // the script profile was already on when the run began
    Foreign,
    // the profile was switched off or started again while the run held it
    Interrupted,
}

impl Unavailable {
    fn word(self) -> &'static str {
        match self {
            Unavailable::Busy => "busy",
            Unavailable::Foreign => "foreign",
            Unavailable::Interrupted => "interrupted",
        }
    }
}

// --- observations ---

#[derive(Default)]
struct Steps {
    count: u64,
    ms: f64,
    max_ms: f64,
    phases: Vec<(&'static str, f64)>,
}

impl Steps {
    fn add(&mut self, taken: &StepPhases) {
        self.count += u64::from(taken.steps);
        self.ms += taken.total_ms;
        self.max_ms = self.max_ms.max(taken.max_ms);
        for &(name, ms) in &taken.phases {
            match self.phases.iter_mut().find(|(known, _)| *known == name) {
                Some((_, total)) => *total += ms,
                None => self.phases.push((name, ms)),
            }
        }
    }
}

struct Ranking {
    // false when the engine may have cut the list or a row could not be read: a name missing from
    // it is then unknown, not zero
    complete: bool,
    // by the tag of the name
    counts: HashMap<String, u64>,
}

impl Ranking {
    fn known(&self, key: &str) -> Option<u64> {
        match self.counts.get(key) {
            Some(count) => Some(*count),
            None if self.complete => Some(0),
            None => None,
        }
    }
}

struct VmRead {
    heap_bytes: Option<u64>,
    tasks: Option<u64>,
    connections: Option<u64>,
    per_frame: Option<u64>,
    // in the order of KINDS
    rankings: [Ranking; 3],
}

struct Observation {
    frame: u64,
    // engine steps since the observation before, as the engine timed each one
    steps: u64,
    step_ms: f64,
    step_max_ms: f64,
    instances: Option<u64>,
    vms: [Option<VmRead>; 2],
}

/// `own` are the chunks of the run's own Luau. Their rows are left out, so a count or a suspect
/// is never the test's; the totals of the VM still hold them.
fn ranking(list: Value, key: &str, asked: usize, own: &[String]) -> Ranking {
    let Value::Array(rows) = list else { return Ranking { complete: false, counts: HashMap::new() } };
    // counted before a row is left out: a list the engine cut stays cut
    let mut complete = rows.len() < asked;
    let mut counts: HashMap<String, u64> = HashMap::with_capacity(rows.len().min(asked));
    let mut unread = Vec::new();
    for mut row in rows {
        let count = row["count"].as_u64();
        let Some(Value::String(name)) = row.get_mut(key) else {
            complete = false;
            continue;
        };
        // Match before shortening names.
        if harness(name, own) {
            complete &= count.is_some();
            continue;
        }
        let name = shortened(name).unwrap_or_else(|| std::mem::take(name));
        if let Some(count) = count {
            let total = counts.entry(name).or_insert(0);
            *total = total.saturating_add(count);
        } else {
            complete = false;
            unread.push(name);
        }
    }
    // a name with a row that could not be read has no known count, even if another row gave one
    for name in unread {
        counts.remove(&name);
    }
    Ranking { complete, counts }
}

fn vm_read(mut value: Value, asked: usize, tools: &[String]) -> VmRead {
    VmRead {
        heap_bytes: value["memory"]["luau_heap_bytes"].as_u64(),
        tasks: value["threads"]["total"].as_u64(),
        connections: value["connections"]["total"].as_u64(),
        per_frame: value["connections"]["per_frame"].as_u64(),
        // only a script ranking names chunks: a signal named like one of the run's is the game's
        rankings: KINDS.map(|(_, section, list, key)| {
            let rows = value.get_mut(section).and_then(|part| part.get_mut(list)).map(Value::take).unwrap_or(Value::Null);
            ranking(rows, key, asked, if key == "script" { tools } else { &[] })
        }),
    }
}

/// Drops the observation whose neighbours are closest, so the ones kept stay spread over the run.
/// The first and the last stay; the steps of the one dropped go to the next.
fn thin(rows: &mut Vec<Observation>) {
    if rows.len() < 3 {
        if !rows.is_empty() {
            rows.remove(0);
        }
        return;
    }
    let mut pick = 1;
    let mut gap = u64::MAX;
    for index in 1..rows.len() - 1 {
        let around = rows[index + 1].frame.saturating_sub(rows[index - 1].frame);
        if around < gap {
            gap = around;
            pick = index;
        }
    }
    let gone = rows.remove(pick);
    let next = &mut rows[pick];
    next.steps += gone.steps;
    next.step_ms += gone.step_ms;
    next.step_max_ms = next.step_max_ms.max(gone.step_max_ms);
}

// --- trends ---

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Trend {
    // says nothing, which is not the same as no change: fewer than COMPARABLE observations, a rise
    // in the last third on fewer rises than Rising needs, or a last rise no read places
    Inconclusive,
    Steady,
    // never fell, rose at least three times and rose in the last third of its frames
    Rising,
    // rose and then stopped, as loading does: no rise in the last third of its frames
    Settled,
    Falling,
    Varying,
}

impl Trend {
    fn label(self) -> &'static str {
        match self {
            Trend::Inconclusive => "inconclusive",
            Trend::Steady => "steady",
            Trend::Rising => "rising",
            Trend::Settled => "settled",
            Trend::Falling => "falling",
            Trend::Varying => "varying",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Late {
    Rose,
    Flat,
    // the last rise is between two reads too far apart to say it was in the last third
    Unplaced,
}

/// What the reads say about the last third of the frames a series that never fell was seen over.
/// A rise between two reads inside the third is one. With none, the reads inside show the third
/// flat when they cover half of it or more. When they cover less, as when the final read comes a
/// few frames after the one before, the last read before the third decides: the same value since
/// then is flat, and a rise since then is in the third only when that read is less than half a
/// third before it. From further back the rise could be anywhere in the gap, so it is not placed.
/// Evenly spaced reads compare the last value with the one a third of them back.
fn late(frames: &[u64], values: &[u64]) -> Late {
    let end = frames.len() - 1;
    let last = frames[end];
    let third = last.saturating_sub(frames[0]) / 3;
    let half = third.div_ceil(2);
    let start = last - third;
    let inside = frames.iter().position(|frame| *frame >= start).unwrap_or(end);
    if values[end] > values[inside] {
        return Late::Rose;
    }
    // a run under three frames long has no third to cover
    if inside == 0 || (half > 0 && last.saturating_sub(frames[inside]) >= half) {
        return Late::Flat;
    }
    let before = inside - 1;
    if values[end] <= values[before] {
        Late::Flat
    } else if start.saturating_sub(frames[before]) < half {
        Late::Rose
    } else {
        Late::Unplaced
    }
}

/// `frames[i]` is when `values[i]` was read. An observation without a value is skipped, never
/// read as zero, and the thirds are of the frames where the value is known.
fn trend(frames: &[u64], values: &[Option<u64>]) -> Trend {
    let (at, known): (Vec<u64>, Vec<u64>) = frames.iter().zip(values).filter_map(|(frame, value)| value.map(|value| (*frame, value))).unzip();
    known_trend(&at, &known)
}

fn known_trend(at: &[u64], known: &[u64]) -> Trend {
    if known.len() < COMPARABLE {
        return Trend::Inconclusive;
    }
    let rises = known.windows(2).filter(|pair| pair[1] > pair[0]).count();
    let falls = known.windows(2).filter(|pair| pair[1] < pair[0]).count();
    match (rises, falls) {
        (0, 0) => Trend::Steady,
        (_, 0) => match late(at, known) {
            Late::Flat => Trend::Settled,
            Late::Rose if rises >= COMPARABLE - 1 => Trend::Rising,
            // still going up on fewer rises than persistent growth needs, or the rise is not placed
            _ => Trend::Inconclusive,
        },
        (0, _) => Trend::Falling,
        _ => Trend::Varying,
    }
}

struct Suspect {
    what: &'static str,
    vm: Vm,
    key: String,
    first: u64,
    last: u64,
    observations: usize,
    values: Vec<Option<u64>>,
}

/// Counts per script or signal that kept rising. Only names in the last observation are looked
/// at, each over the observations where its count is known.
fn suspects(rows: &[Observation]) -> Vec<Suspect> {
    let mut found = Vec::new();
    let Some((latest, earlier)) = rows.split_last() else { return found };
    if rows.len() < COMPARABLE {
        return found;
    }
    let mut at = Vec::with_capacity(rows.len());
    let mut known = Vec::with_capacity(rows.len());
    let mut values = Vec::with_capacity(rows.len());
    // Three rises without a fall require at least three units of growth.
    let minimum = (COMPARABLE - 1) as u64;
    for vm in Vm::ALL {
        let Some(now) = &latest.vms[vm.index()] else { continue };
        for (kind, entry) in KINDS.iter().enumerate() {
            'names: for (key, &last) in &now.rankings[kind].counts {
                if last < minimum {
                    continue;
                }
                at.clear();
                known.clear();
                values.clear();
                for row in earlier {
                    let count = row.vms[vm.index()].as_ref().and_then(|read| read.rankings[kind].known(key));
                    if let Some(value) = count {
                        if known.is_empty() && last.saturating_sub(value) < minimum {
                            continue 'names;
                        }
                        at.push(row.frame);
                        known.push(value);
                    }
                    values.push(count);
                }
                at.push(latest.frame);
                known.push(last);
                if known_trend(&at, &known) != Trend::Rising {
                    continue;
                }
                values.push(Some(last));
                found.push(Suspect { what: entry.0, vm, key: key.clone(), first: known[0], last, observations: known.len(), values: values.clone() });
            }
        }
    }
    found.sort_by(|a, b| {
        (b.last - b.first).cmp(&(a.last - a.first)).then_with(|| a.key.cmp(&b.key)).then_with(|| a.what.cmp(b.what)).then_with(|| a.vm.label().cmp(b.vm.label()))
    });
    found
}

// --- report ---

#[derive(Default)]
struct Metrics {
    values: Map<String, Value>,
    estimated: Vec<String>,
}

impl Metrics {
    fn count(&mut self, name: &str, value: u64) {
        self.values.insert(name.to_string(), json!(value));
    }

    fn number(&mut self, name: &str, value: f64) {
        if value.is_finite() {
            self.values.insert(name.to_string(), json!(value));
        }
    }

    // a name ending in _ms is a time: the comparison gives those a noise band
    fn time(&mut self, name: &str, ms: f64) {
        self.number(name, micro(ms));
    }

    fn estimate(&mut self, name: &str, value: u64) {
        self.count(name, value);
        self.estimated.push(name.to_string());
    }
}

// to the microsecond
fn micro(ms: f64) -> f64 {
    (ms * 1000.0).round() / 1000.0
}

fn note(notes: &mut Vec<String>, text: &str) {
    if notes.len() < MAX_NOTES && !notes.iter().any(|known| known == text) {
        notes.push(text.to_string());
    }
}

// FNV-1a, 64 bits. Not std's hasher: the mark of a name must be the same in every run and on every
// machine, because runs are matched by it.
fn mark(text: &str) -> u64 {
    let mut hash = 0xcbf2_9ce4_8422_2325_u64;
    for byte in text.bytes() {
        hash ^= u64::from(byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    hash
}

/// A name as the report shows it, and as observations and runs match it. A name of up to `NAME`
/// characters is itself. A longer one keeps its end, which names the script and the line, and
/// gets the mark of the whole name: two long names with one ending stay apart, and one name has
/// one label in every run. A marked label is longer than `NAME`, so it never equals a short name.
fn tag(text: &str) -> Cow<'_, str> {
    shortened(text).map_or(Cow::Borrowed(text), Cow::Owned)
}

fn shortened(text: &str) -> Option<String> {
    if text.len() <= NAME {
        return None;
    }
    let (cut, ch) = text.char_indices().rev().nth(NAME - 1)?;
    if cut == 0 {
        return None;
    }
    let tail = &text[cut + ch.len_utf8()..];
    Some(format!("…{tail}~{:016x}", mark(text)))
}

// a metric name part: lower case letters, digits and single underscores
fn slug(name: &str) -> String {
    let mut out = String::new();
    for ch in name.chars() {
        if ch.is_ascii_alphanumeric() {
            out.push(ch.to_ascii_lowercase());
        } else if !out.is_empty() && !out.ends_with('_') {
            out.push('_');
        }
        if out.len() >= 48 {
            break;
        }
    }
    while out.ends_with('_') {
        out.pop();
    }
    out
}

/// A site of the run's own Luau (steps, conditions, probe), named by its chunk.
fn harness(site: &str, tools: &[String]) -> bool {
    if !tools.iter().any(|tool| site.starts_with(tool.as_str())) {
        return false;
    }
    let name = match site.rsplit_once(':') {
        Some((name, line)) if line.parse::<u32>().is_ok() => name,
        _ => site,
    };
    tools.iter().any(|tool| tool == name)
}

// one name per VM and site: a module required on both sides runs in both
fn place(vm: &str, site: &str) -> String {
    let site = tag(if site == ENGINE_NO_SITE || site.is_empty() { NO_SITE } else { site });
    let mut name = String::with_capacity(vm.len() + site.len() + 3);
    name.push('[');
    name.push_str(vm);
    name.push_str("] ");
    name.push_str(&site);
    name
}

/// Rows of one name (an API member, a class) summed over their sites, with the site that weighs most.
#[derive(Default)]
struct Group<'a> {
    total: u64,
    ms: f64,
    sites: u64,
    vm: &'a str,
    site: &'a str,
    site_total: u64,
}

impl<'a> Group<'a> {
    fn add(&mut self, vm: &'a str, site: &'a str, total: u64, ms: f64) {
        self.total += total;
        self.ms += ms;
        self.sites += 1;
        if self.sites == 1 || total > self.site_total {
            self.vm = vm;
            self.site = site;
            self.site_total = total;
        }
    }
}

// Break every tie in compare, including at the cutoff.
fn keep_top<T>(rows: &mut Vec<T>, top: usize, compare: impl Fn(&T, &T) -> std::cmp::Ordering) {
    if rows.len() > top {
        rows.select_nth_unstable_by(top, &compare);
        rows.truncate(top);
    }
    rows.sort_unstable_by(compare);
}

fn ranked<'a>(groups: HashMap<Cow<'a, str>, Group<'a>>, top: usize) -> Vec<(Cow<'a, str>, Group<'a>)> {
    let mut rows: Vec<_> = groups.into_iter().collect();
    keep_top(&mut rows, top, |a, b| b.1.total.cmp(&a.1.total).then_with(|| a.0.cmp(&b.0)));
    rows
}

/// Totals are summed over every row the engine kept, before any list is cut to `top`.
fn script_report(times: &ScriptTimes, tools: &[String], top: usize, frames: u64, metrics: &mut Metrics, out: &mut Map<String, Value>) {
    #[derive(Default)]
    struct Row {
        ms: f64,
        max_ms: f64,
        runs: u64,
    }
    let mut rows: HashMap<String, Row> = HashMap::new();
    let (mut wall, mut resumes) = (0.0, 0u64);
    let (mut tool_wall, mut tool_resumes) = (0.0, 0u64);
    let mut by_vm = [0.0; 2];
    for site in &times.sites {
        if !site.ms.is_finite() {
            continue;
        }
        if harness(&site.site, tools) {
            tool_wall += site.ms;
            tool_resumes += site.runs;
            continue;
        }
        wall += site.ms;
        resumes += site.runs;
        for vm in Vm::ALL {
            if site.vm == vm.label() {
                by_vm[vm.index()] += site.ms;
            }
        }
        let row = rows.entry(place(site.vm, &site.site)).or_default();
        row.ms += site.ms;
        row.max_ms = row.max_ms.max(site.max_ms);
        row.runs += site.runs;
    }
    metrics.time("script_wall_ms", wall);
    if frames > 0 {
        metrics.time("script_wall_avg_ms", wall / frames as f64);
    }
    metrics.time("script_server_wall_ms", by_vm[Vm::Server.index()]);
    metrics.time("script_client_wall_ms", by_vm[Vm::Client.index()]);
    metrics.count("script_resumes", resumes);
    metrics.count("script_sites", rows.len() as u64);
    metrics.time("harness_wall_ms", tool_wall);
    metrics.count("harness_resumes", tool_resumes);
    let mut list: Vec<(String, Row)> = rows.into_iter().collect();
    keep_top(&mut list, top, |a, b| b.1.ms.total_cmp(&a.1.ms).then_with(|| a.0.cmp(&b.0)));
    out.insert(
        "scripts".into(),
        Value::Array(list.into_iter().map(|(site, row)| json!({ "site": site, "wall_ms": micro(row.ms), "calls": row.runs, "max_ms": micro(row.max_ms) })).collect()),
    );

    // An API call's time lies inside its resume's, and a nested call's inside its caller's: the
    // times are shown per member and never added up or to script time.
    let mut members: HashMap<_, Group<'_>> = HashMap::new();
    let (mut calls, mut tool_calls) = (0u64, 0u64);
    for call in &times.calls {
        if harness(&call.site, tools) {
            tool_calls += call.calls;
            continue;
        }
        calls += call.calls;
        members.entry(tag(&call.member)).or_default().add(call.vm, &call.site, call.calls, call.ms);
    }
    metrics.count("api_calls", calls);
    metrics.count("api_members", members.len() as u64);
    metrics.count("harness_api_calls", tool_calls);
    let rows = ranked(members, top);
    if !rows.is_empty() {
        out.insert(
            "apis".into(),
            Value::Array(
                rows.into_iter()
                    .map(|(member, group)| json!({ "member": member, "calls": group.total, "inclusive_ms": micro(group.ms), "sites": group.sites, "site": place(group.vm, group.site), "site_calls": group.site_total }))
                    .collect(),
            ),
        );
    }

    let mut classes: HashMap<_, Group<'_>> = HashMap::new();
    let (mut created, mut tool_created) = (0u64, 0u64);
    for item in &times.created {
        if harness(&item.site, tools) {
            tool_created += item.count;
            continue;
        }
        created += item.count;
        classes.entry(tag(&item.class)).or_default().add(item.vm, &item.site, item.count, 0.0);
    }
    metrics.count("instance_new", created);
    metrics.count("harness_instance_new", tool_created);
    let rows = ranked(classes, top);
    if !rows.is_empty() {
        out.insert(
            "created".into(),
            Value::Array(rows.into_iter().map(|(class, group)| json!({ "class": class, "count": group.total, "sites": group.sites, "site": place(group.vm, group.site), "site_count": group.site_total })).collect()),
        );
    }

    // Deliveries are counted. Bytes are argument sizes as the engine holds them, not wire traffic.
    let (mut to_server, mut to_client) = (0u64, 0u64);
    let (mut bytes_up, mut bytes_down) = (0u64, 0u64);
    let mut paths: HashSet<&str> = HashSet::new();
    for remote in &times.remotes {
        paths.insert(remote.path.as_str());
        if remote.to_server {
            to_server += remote.count;
            bytes_up += remote.bytes;
        } else {
            to_client += remote.count;
            bytes_down += remote.bytes;
        }
    }
    metrics.count("remotes", paths.len() as u64);
    metrics.count("remote_messages", to_server + to_client);
    metrics.count("remote_messages_to_server", to_server);
    metrics.count("remote_messages_to_client", to_client);
    metrics.estimate("remote_bytes_estimated", bytes_up + bytes_down);
    metrics.estimate("remote_to_server_bytes_estimated", bytes_up);
    metrics.estimate("remote_to_client_bytes_estimated", bytes_down);
    let mut list: Vec<_> = times.remotes.iter().enumerate().collect();
    keep_top(&mut list, top, |(i, a), (j, b)| {
        b.count.cmp(&a.count).then_with(|| b.bytes.cmp(&a.bytes)).then_with(|| a.path.cmp(&b.path))
            .then_with(|| a.to_server.cmp(&b.to_server)).then_with(|| i.cmp(j))
    });
    if !list.is_empty() {
        out.insert(
            "remotes".into(),
            Value::Array(
                list.into_iter()
                    .map(|(_, remote)| {
                        json!({
                            "remote": tag(&remote.path),
                            "class": tag(&remote.class),
                            "direction": if remote.to_server { "to_server" } else { "to_client" },
                            "messages": remote.count,
                            "bytes_estimated": remote.bytes,
                            "largest_bytes_estimated": remote.max_bytes,
                        })
                    })
                    .collect(),
            ),
        );
    }
}

struct PhysicsWindow {
    frames: u64,
    world_steps: Option<u64>,
    sections: Vec<(String, f64)>,
}

/// What the physics step spent between two reads of the engine's running totals. `start` is None
/// for a world that did not exist yet, whose totals count from nothing. None when the two cannot
/// be subtracted: no frame between them, a section missing, or totals that went back.
fn physics_window(start: Option<&Value>, last: &Value) -> Option<PhysicsWindow> {
    let earlier = |name: &str| match start {
        Some(start) => start[name].as_u64(),
        None => Some(0),
    };
    let frames = last["frames"].as_u64()?.checked_sub(earlier("frames")?)?;
    if frames == 0 {
        return None;
    }
    let before = match start {
        Some(start) => Some(start["sections_ms_total"].as_object()?),
        None => None,
    };
    let mut sections = Vec::new();
    for (name, total) in last["sections_ms_total"].as_object()? {
        let was = match before {
            Some(before) => before.get(name)?.as_f64()?,
            None => 0.0,
        };
        let spent = total.as_f64()? - was;
        if !spent.is_finite() || spent < 0.0 {
            return None;
        }
        sections.push((slug(name), spent));
    }
    let world_steps = match (last["world_steps"].as_u64(), earlier("world_steps")) {
        (Some(after), Some(before)) => after.checked_sub(before),
        _ => None,
    };
    Some(PhysicsWindow { frames, world_steps, sections })
}

// rows of an engine ranking: its name and the numbers asked for, nothing else
fn picked(list: &Value, name: &str, numbers: &[&str], top: usize) -> Vec<Value> {
    let Some(rows) = list.as_array() else { return Vec::new() };
    rows.iter()
        .take(top)
        .filter_map(|row| {
            let mut item = Map::new();
            item.insert(name.to_string(), json!(tag(row[name].as_str()?)));
            for key in numbers {
                if row[*key].is_number() {
                    item.insert((*key).to_string(), row[*key].clone());
                }
            }
            Some(Value::Object(item))
        })
        .collect()
}

/// `start` is the engine's totals when the run began, if it had a physics world by then;
/// `run_frames` is what the run stepped.
fn physics_report(start: Option<&Value>, last: Option<&Value>, run_frames: u64, top: usize, metrics: &mut Metrics, notes: &mut Vec<String>, out: &mut Map<String, Value>) {
    let Some(last) = last else {
        note(notes, NO_PHYSICS);
        return;
    };
    for name in PHYSICS_COUNTS {
        if let Some(count) = last[name].as_u64() {
            metrics.count(&format!("physics_{name}_last"), count);
        }
    }
    // Without totals from the start, a world that stepped no more than the run did was made during
    // the run, so its totals are the run's. An older one cannot be told from what came before.
    let made_here = last["frames"].as_u64().is_some_and(|frames| frames <= run_frames);
    let window = match start {
        Some(start) => physics_window(Some(start), last),
        None if made_here => physics_window(None, last),
        None => None,
    };
    match window {
        Some(window) => {
            let mut total = 0.0;
            let mut sections: HashMap<String, f64> = HashMap::new();
            for (name, spent) in window.sections {
                total += spent;
                if !name.is_empty() {
                    *sections.entry(name).or_insert(0.0) += spent;
                }
            }
            // physics frames the times below cover, which can be fewer than the run's
            metrics.count("physics_frames", window.frames);
            metrics.time("physics_ms", total);
            metrics.time("physics_avg_ms", total / window.frames as f64);
            if let Some(steps) = window.world_steps {
                metrics.count("physics_world_steps", steps);
            }
            // by name, so two runs of one scenario name the same sections
            let mut sections: Vec<(String, f64)> = sections.into_iter().collect();
            sections.sort_by(|a, b| a.0.cmp(&b.0));
            if sections.len() > MAX_SECTIONS {
                note(notes, MORE_SECTIONS);
            }
            for (name, spent) in sections.into_iter().take(MAX_SECTIONS) {
                metrics.time(&format!("physics_section_{name}_ms"), spent);
            }
        }
        None => note(notes, NO_PHYSICS_WINDOW),
    }
    let mut lists = Map::new();
    let models = picked(&last["awake_by_model"], "name", &["awake_parts", "assemblies", "contacts"], top);
    if !models.is_empty() {
        lists.insert("awake_by_model".into(), Value::Array(models));
    }
    let awake = picked(&last["top_awake"], "part", &["parts", "contacts", "speed"], top);
    if !awake.is_empty() {
        lists.insert("top_awake".into(), Value::Array(awake));
    }
    if !lists.is_empty() {
        out.insert("physics".into(), Value::Object(lists));
    }
}

fn column(rows: &[Observation], vm: Vm, pick: fn(&VmRead) -> Option<u64>) -> Vec<Option<u64>> {
    rows.iter().map(|row| row.vms[vm.index()].as_ref().and_then(pick)).collect()
}

// first, last, least and most of what was read; a series with no read at all gives nothing
fn column_out(name: &str, frames: &[u64], values: &[Option<u64>], metrics: &mut Metrics, series: &mut Map<String, Value>) -> Trend {
    let known: Vec<u64> = values.iter().flatten().copied().collect();
    let direction = trend(frames, values);
    if let (Some(first), Some(last)) = (known.first(), known.last()) {
        metrics.count(&format!("{name}_first"), *first);
        metrics.count(&format!("{name}_last"), *last);
        metrics.count(&format!("{name}_min"), known.iter().copied().min().unwrap_or(*first));
        metrics.count(&format!("{name}_max"), known.iter().copied().max().unwrap_or(*last));
        series.insert(name.to_string(), json!({ "trend": direction.label(), "values": values }));
    }
    direction
}

fn memory_report(rows: &[Observation], memory: bool, stepped: bool, top: usize, metrics: &mut Metrics, out: &mut Map<String, Value>) {
    let mut series = Map::new();
    let mut heap = [Trend::Inconclusive; 2];
    // one clock for every series and for the suspects, so their directions agree
    let frames: Vec<u64> = rows.iter().map(|row| row.frame).collect();
    if memory {
        for vm in Vm::ALL {
            let label = vm.label();
            heap[vm.index()] = column_out(&format!("{label}_heap_bytes"), &frames, &column(rows, vm, |read| read.heap_bytes), metrics, &mut series);
            column_out(&format!("{label}_tasks"), &frames, &column(rows, vm, |read| read.tasks), metrics, &mut series);
            column_out(&format!("{label}_connections"), &frames, &column(rows, vm, |read| read.connections), metrics, &mut series);
            if let Some(count) = column(rows, vm, |read| read.per_frame).iter().flatten().last() {
                metrics.count(&format!("{label}_per_frame_handlers_last"), *count);
            }
        }
    }
    let instances: Vec<Option<u64>> = rows.iter().map(|row| row.instances).collect();
    column_out("instances", &frames, &instances, metrics, &mut series);

    let mut trends = Map::new();
    trends.insert("frames".into(), json!(frames));
    if stepped {
        // per observation: the engine steps since the one before, never a frame made up from a batch
        let average: Vec<Option<f64>> = rows.iter().map(|row| (row.steps > 0).then(|| micro(row.step_ms / row.steps as f64))).collect();
        let longest: Vec<Option<f64>> = rows.iter().map(|row| (row.steps > 0).then(|| micro(row.step_max_ms))).collect();
        trends.insert("step_avg_ms".into(), json!(average));
        trends.insert("step_max_ms".into(), json!(longest));
    }
    trends.insert("series".into(), Value::Object(series));
    if memory {
        let found = suspects(rows);
        if found.len() > top {
            trends.insert("suspects_omitted".into(), json!(found.len() - top));
        }
        trends.insert(
            "suspects".into(),
            Value::Array(
                found
                    .iter()
                    .take(top)
                    .map(|suspect| {
                        json!({
                            "what": suspect.what,
                            "vm": suspect.vm.label(),
                            "key": suspect.key,
                            "first": suspect.first,
                            "last": suspect.last,
                            "growth": suspect.last - suspect.first,
                            "observations": suspect.observations,
                            "values": suspect.values,
                            "heap": heap[suspect.vm.index()].label(),
                        })
                    })
                    .collect(),
            ),
        );
        trends.insert("note".into(), json!(SUSPECT_NOTE));
    }
    out.insert("trends".into(), Value::Object(trends));
}

// --- session ---

pub struct Session {
    options: Options,
    tools: Vec<String>,
    claim: Option<Claim>,
    frames: u64,
    batches: u64,
    step_wall_ms: f64,
    batch: Option<Instant>,
    steps: Steps,
    observations: Vec<Observation>,
    // frame count the next observation waits for
    due: u64,
    reads: usize,
    // the engine's physics totals when the run began; None when it had no world to read yet
    physics_start: Option<Value>,
    // set only when the options ask for script data
    unavailable: Option<Unavailable>,
    notes: Vec<String>,
}

impl Session {
    /// Call it before the first step of the Play. `players` is the number of clients of the run.
    /// `tools` are the chunk names of the run's own Luau, whose cost is reported apart from the
    /// game's.
    pub fn start(options: Options, players: usize, tools: &[&str], source: &dyn Source) -> Session {
        let mut notes = Vec::new();
        let claim = Claim::take(options.scripts);
        let mut unavailable = None;
        match &claim {
            None => {
                // step phases are missing too, so the note stands with scripts: false
                note(&mut notes, BUSY);
                unavailable = options.scripts.then_some(Unavailable::Busy);
            }
            Some(claim) if options.scripts && claim.scripts.is_none() => {
                note(&mut notes, FOREIGN);
                unavailable = Some(Unavailable::Foreign);
            }
            Some(_) => {}
        }
        if players > 1 && (options.memory || options.scripts) {
            note(&mut notes, OTHER_CLIENTS);
        }
        // an error is the usual answer here: the engine makes the physics world on the first frame
        let physics_start = if options.physics { source.physics(1).ok() } else { None };
        Session {
            options,
            tools: tools.iter().map(|tool| tool.to_string()).collect(),
            claim,
            frames: 0,
            batches: 0,
            step_wall_ms: 0.0,
            batch: None,
            steps: Steps::default(),
            observations: Vec::new(),
            due: SPACING,
            reads: 0,
            physics_start,
            unavailable,
            notes,
        }
    }

    pub fn before_step(&mut self) {
        self.batch = Some(Instant::now());
    }

    /// `frames` is what `Engine::step` answered, the frames it really played.
    pub fn after_step(&mut self, source: &dyn Source, frames: u32) {
        if let Some(started) = self.batch.take() {
            self.step_wall_ms += started.elapsed().as_secs_f64() * 1000.0;
            self.batches += 1;
        }
        self.frames += u64::from(frames);
        if self.frames < self.due {
            return;
        }
        if self.reads < self.options.samples * READS_PER_SAMPLE {
            self.observe(source);
        } else {
            note(&mut self.notes, READS_SPENT);
            self.due = u64::MAX;
        }
    }

    fn observe(&mut self, source: &dyn Source) {
        let mut row = Observation { frame: self.frames, steps: 0, step_ms: 0.0, step_max_ms: 0.0, instances: source.instances(), vms: [None, None] };
        if self.claim.is_some() {
            let taken = kiu_engine::take_step_phases();
            row.steps = u64::from(taken.steps);
            row.step_ms = taken.total_ms;
            row.step_max_ms = taken.max_ms;
            self.steps.add(&taken);
        }
        if self.options.memory {
            for vm in Vm::ALL {
                match source.vm(vm, RANKING) {
                    Ok(value) => row.vms[vm.index()] = Some(vm_read(value, RANKING, &self.tools)),
                    Err(_) => note(
                        &mut self.notes,
                        match vm {
                            Vm::Server => SERVER_UNREAD,
                            Vm::Client => CLIENT_UNREAD,
                        },
                    ),
                }
            }
        }
        self.reads += 1;
        while self.observations.len() >= self.options.samples {
            thin(&mut self.observations);
        }
        let first = self.observations.first().map_or(self.frames, |row| row.frame);
        self.observations.push(row);
        // the spacing grows with the run, so a long one is not read more often than a short one
        self.due = self.frames + SPACING.max((self.frames - first) / self.options.samples as u64);
    }

    /// The report. The Play must still be running: physics and the VMs are read one last time.
    pub fn finish(mut self, source: &dyn Source) -> Value {
        self.batch = None;
        let physics_last = if self.options.physics { source.physics(self.options.top).ok() } else { None };
        if self.observations.last().is_none_or(|row| row.frame != self.frames) {
            self.observe(source);
        }
        let mut times = None;
        if let Some(claim) = self.claim.as_mut().filter(|claim| claim.scripts.is_some()) {
            times = claim.close();
            // the totals another reader dropped are not zeros
            if times.is_none() {
                note(&mut self.notes, INTERRUPTED);
                self.unavailable = Some(Unavailable::Interrupted);
            }
        }
        let mut metrics = Metrics::default();
        let mut out = Map::new();
        let mut notes = std::mem::take(&mut self.notes);

        metrics.number("virtual_seconds", self.frames as f64 / FRAMES_PER_SECOND);
        metrics.count("observations", self.observations.len() as u64);
        // around each Engine::step call: the engine's steps plus the wait for its thread
        metrics.time("step_wall_ms", self.step_wall_ms);
        metrics.count("step_batches", self.batches);
        if self.frames > 0 {
            metrics.time("step_wall_avg_ms", self.step_wall_ms / self.frames as f64);
        }
        if self.claim.is_some() {
            metrics.count("engine_steps", self.steps.count);
            metrics.time("engine_step_ms", self.steps.ms);
            // one step the engine timed by itself, not a share of a batch
            metrics.time("engine_step_max_ms", self.steps.max_ms);
            if self.steps.count > 0 {
                metrics.time("engine_step_avg_ms", self.steps.ms / self.steps.count as f64);
            }
            let mut phases: HashMap<String, f64> = HashMap::new();
            for (name, ms) in &self.steps.phases {
                let name = slug(name);
                if !name.is_empty() {
                    *phases.entry(name).or_insert(0.0) += ms;
                }
            }
            // by name, so two runs of one scenario name the same phases
            let mut phases: Vec<(String, f64)> = phases.into_iter().collect();
            phases.sort_by(|a, b| a.0.cmp(&b.0));
            if phases.len() > MAX_PHASES {
                note(&mut notes, MORE_PHASES);
            }
            for (name, ms) in phases.into_iter().take(MAX_PHASES) {
                metrics.time(&format!("phase_{name}_ms"), ms);
            }
        }
        if let Some(times) = times {
            script_report(&times, &self.tools, self.options.top, self.frames, &mut metrics, &mut out);
        }
        if let Some(reason) = self.unavailable {
            out.insert("scripts_unavailable".into(), json!(reason.word()));
        }
        if self.options.physics {
            physics_report(self.physics_start.as_ref(), physics_last.as_ref(), self.frames, self.options.top, &mut metrics, &mut notes, &mut out);
        }
        memory_report(&self.observations, self.options.memory, self.claim.is_some(), self.options.top, &mut metrics, &mut out);
        for limit in LIMITS {
            note(&mut notes, limit);
        }
        out.insert("schema".into(), json!(SCHEMA));
        out.insert("frames".into(), json!(self.frames));
        out.insert("estimated".into(), json!(metrics.estimated));
        out.insert("metrics".into(), Value::Object(metrics.values));
        out.insert("not_measured".into(), json!(notes));
        Value::Object(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_engine::profiler::{ApiCall, Created, RemoteTraffic, ScriptSite};
    use std::cell::Cell;

    fn gate() -> std::sync::MutexGuard<'static, ()> {
        TEST_GATE.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    struct Fake {
        vm_reads: Cell<usize>,
        physics_reads: Cell<usize>,
        // the second argument counts the observations so far
        vm: fn(Vm, usize) -> Result<Value, String>,
        physics: fn(usize) -> Result<Value, String>,
        instances: Option<u64>,
    }

    impl Fake {
        fn new(vm: fn(Vm, usize) -> Result<Value, String>, physics: fn(usize) -> Result<Value, String>, instances: Option<u64>) -> Fake {
            Fake { vm_reads: Cell::new(0), physics_reads: Cell::new(0), vm, physics, instances }
        }

        fn silent() -> Fake {
            Fake::new(|_, _| Err("no Play".into()), |_| Err("no physics".into()), None)
        }

        fn growing() -> Fake {
            Fake::new(|_, read| Ok(vm_json(1000 + read as u64 * 100, 2, &[("Workspace.Leaky", 10 + read as u64 * 5), ("Workspace.Calm", 3)])), |read| Ok(physics_json(100 * (read as u64 + 1), 10.0 * (read as f64 + 1.0))), Some(500))
        }
    }

    impl Source for Fake {
        fn vm(&self, vm: Vm, _top: usize) -> Result<Value, String> {
            let reads = self.vm_reads.get();
            self.vm_reads.set(reads + 1);
            (self.vm)(vm, reads / 2)
        }

        fn physics(&self, _top: usize) -> Result<Value, String> {
            let reads = self.physics_reads.get();
            self.physics_reads.set(reads + 1);
            (self.physics)(reads)
        }

        fn instances(&self) -> Option<u64> {
            self.instances
        }
    }

    fn vm_json(heap: u64, tasks: u64, connections: &[(&str, u64)]) -> Value {
        let rows: Vec<Value> = connections.iter().map(|(name, count)| json!({ "script": name, "count": count })).collect();
        let total: u64 = connections.iter().map(|(_, count)| *count).sum();
        json!({
            "memory": { "luau_heap_bytes": heap },
            "threads": { "total": tasks, "by_script": [{ "script": "Workspace.Calm", "count": tasks }] },
            "connections": { "total": total, "per_frame": 1, "by_script": rows, "by_signal": [{ "signal": "RunService.Heartbeat", "count": 1 }] },
        })
    }

    fn physics_json(frames: u64, solver_ms: f64) -> Value {
        json!({
            "frames": frames,
            "world_steps": frames + 20,
            "awake_parts": 12,
            "contact_pairs": 30,
            "sections_ms_total": { "prepare": solver_ms / 2.0, "solver": solver_ms },
            "awake_by_model": [{ "name": "Workspace.Tower", "awake_parts": 12, "assemblies": 4, "contacts": 30 }],
            "top_awake": [{ "part": "Workspace.Tower.Base", "parts": 3, "contacts": 9, "speed": 1.5 }],
        })
    }

    fn read(heap: u64, connections: &[(&str, u64)], complete: bool) -> VmRead {
        let counts: HashMap<String, u64> = connections.iter().map(|(name, count)| (name.to_string(), *count)).collect();
        let total: u64 = counts.values().sum();
        VmRead {
            heap_bytes: Some(heap),
            tasks: Some(1),
            connections: Some(total),
            per_frame: Some(0),
            rankings: [Ranking { complete: true, counts: HashMap::new() }, Ranking { complete, counts }, Ranking { complete: true, counts: HashMap::new() }],
        }
    }

    fn seen(frame: u64, server: Option<VmRead>) -> Observation {
        Observation { frame, steps: 0, step_ms: 0.0, step_max_ms: 0.0, instances: None, vms: [server, None] }
    }

    fn site(vm: &'static str, at: &str, ms: f64, runs: u64) -> ScriptSite {
        ScriptSite { vm, site: at.to_string(), ms, max_ms: ms / runs.max(1) as f64, runs }
    }

    fn call(member: &str, at: &str, calls: u64, ms: f64) -> ApiCall {
        ApiCall { vm: "server", member: member.to_string(), site: at.to_string(), ms, max_ms: ms, calls }
    }

    fn tools() -> Vec<String> {
        vec!["step".to_string(), "play_test".to_string()]
    }

    // characters of the label of a long name: the cut, the ending, the tilde and the mark
    const MARKED: usize = NAME + 17;

    // two long names with one ending and different beginnings
    fn twins(ending: &str) -> (String, String) {
        let deep = "Folder.".repeat(40);
        (format!("ServerScriptService.{deep}{ending}"), format!("ReplicatedStorage.{deep}{ending}"))
    }

    fn unicode_twins() -> (String, String) {
        let deep = "Ícone・".repeat(40);
        (format!("Workspace.Ação.{deep}Botão:7"), format!("Workspace.日本語.{deep}Botão:7"))
    }

    // the engine's answer for a VM with these rows as its connections by script
    fn connections_json(rows: Value) -> Value {
        json!({
            "memory": { "luau_heap_bytes": 1000 },
            "threads": { "total": 1, "by_script": [] },
            "connections": { "total": 1, "per_frame": 0, "by_script": rows, "by_signal": [] },
        })
    }

    // an observation read from the engine's answer, with these connections by script on the server
    fn observed(frame: u64, connections: &[(&str, u64)]) -> Observation {
        seen(frame, Some(vm_read(vm_json(1000, 2, connections), RANKING, &[])))
    }

    // the trend of values read one second of game time apart
    fn evenly(values: &[Option<u64>]) -> Trend {
        let frames: Vec<u64> = (1..=values.len() as u64).map(|index| index * SPACING).collect();
        trend(&frames, values)
    }

    fn all(values: &[u64]) -> Vec<Option<u64>> {
        values.iter().map(|value| Some(*value)).collect()
    }

    // the engine's answer for a VM where a chunk of the run, a game script and a signal named
    // like the run's chunks all hold `count`
    fn crowded_json(count: u64) -> Value {
        json!({
            "memory": { "luau_heap_bytes": 1000 },
            "threads": { "total": 2 * count, "by_script": [{ "script": "step", "count": count }, { "script": "Workspace.play_test", "count": count }] },
            "connections": {
                "total": 3 * count,
                "per_frame": 0,
                "by_script": [{ "script": "play_test:14", "count": count }, { "script": "step", "count": count }, { "script": "Workspace.step", "count": count }],
                "by_signal": [{ "signal": "play_test", "count": count }],
            },
        })
    }

    // what and key of each suspect of the server, in order
    fn blamed(found: &[Suspect]) -> Vec<(&'static str, &str)> {
        let mut pairs: Vec<(&'static str, &str)> = found.iter().filter(|suspect| suspect.vm == Vm::Server).map(|suspect| (suspect.what, suspect.key.as_str())).collect();
        pairs.sort_unstable();
        pairs
    }

    fn scripts_of(times: &ScriptTimes, top: usize, frames: u64) -> (Metrics, Map<String, Value>) {
        let mut metrics = Metrics::default();
        let mut out = Map::new();
        script_report(times, &tools(), top, frames, &mut metrics, &mut out);
        (metrics, out)
    }

    // what performance.py accepts as a metric name
    fn valid_name(name: &str) -> bool {
        let mut chars = name.chars();
        chars.next().is_some_and(|first| first.is_ascii_alphabetic()) && name.len() <= 96 && chars.all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-'))
    }

    // --- request ---

    #[test]
    fn absent_null_and_false_ask_for_nothing() {
        for value in [Value::Null, json!(false)] {
            assert!(!requested(&value));
            assert_eq!(parse(&value), Ok(None));
        }
        assert!(requested(&json!(true)));
        assert!(requested(&json!({})));
        // a wrong type still takes the scripted path, where parse refuses it
        assert!(requested(&json!("yes")));
    }

    #[test]
    fn true_is_the_empty_object_and_both_are_the_defaults() {
        let defaults = Options { top: 10, samples: 8, scripts: true, memory: true, physics: true };
        assert_eq!(parse(&json!(true)), Ok(Some(defaults.clone())));
        assert_eq!(parse(&json!({})), Ok(Some(defaults)));
    }

    #[test]
    fn fields_are_read_within_their_limits() {
        let options = parse(&json!({ "top": 1, "samples": 32, "scripts": false, "memory": false, "physics": false })).unwrap().unwrap();
        assert_eq!(options, Options { top: 1, samples: 32, scripts: false, memory: false, physics: false });
        assert_eq!(parse(&json!({ "top": 50, "samples": 4 })).unwrap().unwrap(), Options { top: 50, samples: 4, ..Options::default() });
        for bad in [json!({ "top": 0 }), json!({ "top": 51 }), json!({ "samples": 3 }), json!({ "samples": 33 })] {
            assert!(parse(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn wrong_types_and_unknown_fields_are_refused() {
        for bad in [
            json!({ "top": "10" }),
            json!({ "top": 10.5 }),
            json!({ "top": -1 }),
            json!({ "top": true }),
            json!({ "samples": null }),
            json!({ "scripts": 1 }),
            json!({ "memory": "true" }),
            json!({ "physics": null }),
            json!({ "gpu": true }),
            json!("on"),
            json!(1),
            json!([]),
        ] {
            assert!(parse(&bad).is_err(), "{bad}");
        }
        let error = parse(&json!({ "frames": 10 })).unwrap_err();
        assert!(error.contains("frames") && error.contains("samples"), "{error}");
    }

    #[test]
    fn baseline_belongs_to_the_mcp_tool() {
        let error = parse(&json!({ "baseline": "perf-00000000000000000000000000000000" })).unwrap_err();
        assert!(error.contains("baseline"), "{error}");
    }

    // --- names ---

    #[test]
    fn metric_name_parts_are_plain() {
        assert_eq!(slug("gui layout"), "gui_layout");
        assert_eq!(slug("pre-simulation"), "pre_simulation");
        assert_eq!(slug("characters_terrain"), "characters_terrain");
        assert_eq!(slug("  -- "), "");
        assert!(slug(&"x".repeat(200)).len() <= 48);
    }

    #[test]
    fn the_mark_of_a_name_is_the_same_everywhere() {
        // published FNV-1a 64 values: a change here would unmatch every saved reference
        assert_eq!(mark(""), 0xcbf2_9ce4_8422_2325);
        assert_eq!(mark("a"), 0xaf63_dc4c_8601_ec8c);
        // every byte counts, in its place
        assert_ne!(mark("ab"), mark("ba"));
        assert_ne!(mark("Workspace.A"), mark("Workspace.B"));
    }

    #[test]
    fn a_short_name_is_shown_as_it_is() {
        assert_eq!(tag("Workspace.Script:3"), "Workspace.Script:3");
        assert_eq!(tag("Workspace.Ação.日本語:7"), "Workspace.Ação.日本語:7");
        assert_eq!(tag(""), "");
        // the limit counts characters, not bytes
        let full = "é".repeat(NAME);
        assert_eq!(tag(&full), full);
        assert_eq!(tag(&format!("{full}é")).chars().count(), MARKED);
    }

    #[test]
    fn the_first_cut_skips_one_multibyte_character_before_the_tail() {
        let tail = "é".repeat(NAME - 1);
        let full = format!("界{tail}");
        assert!(matches!(tag(&full), Cow::Borrowed(_)));
        let longer = format!("a{full}");
        let expected = format!("…{tail}~{:016x}", mark(&longer));
        assert_eq!(tag(&longer), expected.as_str());
    }

    #[test]
    fn long_names_with_one_ending_get_different_bounded_labels() {
        let (first, second) = twins(".Handler:12");
        let (a, b) = (tag(&first), tag(&second));
        assert_ne!(a, b);
        for shown in [&a, &b] {
            assert_eq!(shown.chars().count(), MARKED);
            assert!(shown.starts_with('…'));
            // the script and the line stay readable, and the long beginning of the path is gone
            assert!(shown.contains(".Handler:12~"), "{shown}");
            assert!(!shown.contains("ServerScriptService") && !shown.contains("ReplicatedStorage"), "{shown}");
        }
        // one ending, told apart by the mark alone
        assert_eq!(a[..a.len() - 16], b[..b.len() - 16]);
        assert!(a.ends_with(&format!("{:016x}", mark(&first))));
        // one name, one label: observations and runs match by it
        assert_eq!(tag(&first), a);
    }

    #[test]
    fn long_unicode_names_are_cut_between_characters() {
        let (first, second) = unicode_twins();
        let (a, b) = (tag(&first), tag(&second));
        assert_ne!(a, b);
        assert_eq!((a.chars().count(), b.chars().count()), (MARKED, MARKED));
        assert!(a.contains("Botão:7~") && b.contains("Botão:7~"));
        assert!(!a.contains("Ação") && !b.contains("日本語"));
    }

    #[test]
    fn the_runs_own_chunks_are_told_from_the_games() {
        let tools = tools();
        assert!(harness("step:12", &tools));
        assert!(harness("play_test:1", &tools));
        assert!(harness("play_test", &tools));
        assert!(!harness("stepper:12", &tools));
        assert!(!harness("play_test:4294967296", &tools));
        assert!(!harness("Workspace.step:12", &tools));
        assert!(!harness("ServerScriptService.Main:4", &tools));
        assert!(!harness("step:12", &[]));
    }

    #[test]
    fn a_number_that_is_not_finite_is_no_metric() {
        let mut metrics = Metrics::default();
        metrics.number("a", f64::NAN);
        metrics.time("b_ms", f64::INFINITY);
        metrics.time("c_ms", 1.23456789);
        metrics.estimate("d_bytes_estimated", 7);
        assert_eq!(metrics.values.len(), 2);
        assert_eq!(metrics.values["c_ms"], json!(1.235));
        assert_eq!(metrics.estimated, vec!["d_bytes_estimated".to_string()]);
    }

    // --- scripts, API calls, instances, remotes ---

    #[test]
    fn script_totals_are_summed_before_the_list_is_cut() {
        let times = ScriptTimes {
            on: true,
            seconds: 1.0,
            sites: vec![site("server", "Workspace.A:3", 30.0, 10), site("client", "Workspace.A:3", 5.0, 2), site("server", "Workspace.B:9", 20.0, 4), site("server", "step:1", 100.0, 50), site("client", "play_test:1", 50.0, 25)],
            ..ScriptTimes::default()
        };
        let (metrics, out) = scripts_of(&times, 1, 100);
        let list = out["scripts"].as_array().unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(list[0]["site"], json!("[server] Workspace.A:3"));
        assert_eq!(list[0]["wall_ms"], json!(30.0));
        assert_eq!(list[0]["calls"], json!(10));
        assert_eq!(metrics.values["script_wall_ms"], json!(55.0));
        assert_eq!(metrics.values["script_wall_avg_ms"], json!(0.55));
        assert_eq!(metrics.values["script_server_wall_ms"], json!(50.0));
        assert_eq!(metrics.values["script_client_wall_ms"], json!(5.0));
        assert_eq!(metrics.values["script_resumes"], json!(16));
        assert_eq!(metrics.values["script_sites"], json!(3));
        // the run's own Luau is kept out of the game's cost
        assert_eq!(metrics.values["harness_wall_ms"], json!(150.0));
        assert_eq!(metrics.values["harness_resumes"], json!(75));
    }

    #[test]
    fn one_line_run_by_both_sides_stays_two_sites() {
        let times = ScriptTimes { on: true, sites: vec![site("server", "ReplicatedStorage.Shared:7", 4.0, 1), site("client", "ReplicatedStorage.Shared:7", 6.0, 1)], ..ScriptTimes::default() };
        let (_, out) = scripts_of(&times, 10, 60);
        let names: Vec<&str> = out["scripts"].as_array().unwrap().iter().map(|row| row["site"].as_str().unwrap()).collect();
        assert_eq!(names, ["[client] ReplicatedStorage.Shared:7", "[server] ReplicatedStorage.Shared:7"]);
    }

    #[test]
    fn ties_at_the_cut_keep_name_order_and_the_first_equal_site_or_remote() {
        let times = ScriptTimes {
            sites: (0..64).rev().map(|n| site("server", &format!("Workspace.S{n:02}:3"), 1.0, 1)).collect(),
            calls: vec![call("C", "Third", 6, 1.0), call("A", "", 3, 2.0), call("A", "Other", 3, 4.0), call("B", "Second", 6, 1.0)],
            remotes: (1..=64).map(|max_bytes| RemoteTraffic {
                path: "ReplicatedStorage.Hit".into(), class: "RemoteEvent".into(), to_server: true, count: 100, bytes: 256, max_bytes,
            }).collect(),
            ..ScriptTimes::default()
        };
        let (metrics, out) = scripts_of(&times, 2, 60);
        assert_eq!(metrics.values["script_sites"], json!(64));
        assert_eq!(out["scripts"][0]["site"], json!("[server] Workspace.S00:3"));
        assert_eq!(out["scripts"][1]["site"], json!("[server] Workspace.S01:3"));
        assert_eq!(out["apis"][0]["member"], json!("A"));
        assert_eq!(out["apis"][0]["site"], json!(format!("[server] {NO_SITE}")));
        assert_eq!(out["apis"][0]["inclusive_ms"], json!(6.0));
        assert_eq!(out["apis"][1]["member"], json!("B"));
        assert_eq!(out["remotes"][0]["largest_bytes_estimated"], json!(1));
        assert_eq!(out["remotes"][1]["largest_bytes_estimated"], json!(2));
    }

    #[test]
    fn a_profile_with_nothing_in_it_reports_measured_zeros() {
        let (metrics, out) = scripts_of(&ScriptTimes { on: true, ..ScriptTimes::default() }, 10, 0);
        assert_eq!(out["scripts"], json!([]));
        assert_eq!(metrics.values["script_wall_ms"], json!(0.0));
        assert_eq!(metrics.values["api_calls"], json!(0));
        // no frame was played, so there is no average to give
        assert!(!metrics.values.contains_key("script_wall_avg_ms"));
        assert!(!out.contains_key("apis") && !out.contains_key("created") && !out.contains_key("remotes"));
    }

    #[test]
    fn api_calls_are_counted_and_their_times_never_added_up() {
        let times = ScriptTimes {
            on: true,
            calls: vec![call("FindFirstChild", "Workspace.A:3", 100, 2.0), call("FindFirstChild", "Workspace.B:9", 50, 1.0), call("GetDescendants", "Workspace.A:3", 5, 40.0), call("GetChildren", "step:1", 7, 0.5), call("Clone", ENGINE_NO_SITE, 2, 0.1)],
            ..ScriptTimes::default()
        };
        let (metrics, out) = scripts_of(&times, 2, 60);
        assert_eq!(metrics.values["api_calls"], json!(157));
        assert_eq!(metrics.values["api_members"], json!(3));
        assert_eq!(metrics.values["harness_api_calls"], json!(7));
        // inclusive times overlap each other and script time
        assert!(!metrics.values.keys().any(|name| name.starts_with("api_") && name.ends_with("_ms")));
        let list = out["apis"].as_array().unwrap();
        assert_eq!(list.len(), 2);
        assert_eq!(list[0]["member"], json!("FindFirstChild"));
        assert_eq!(list[0]["calls"], json!(150));
        assert_eq!(list[0]["sites"], json!(2));
        assert_eq!(list[0]["site"], json!("[server] Workspace.A:3"));
        assert_eq!(list[0]["site_calls"], json!(100));
        assert_eq!(list[0]["inclusive_ms"], json!(3.0));
        assert_eq!(list[1]["member"], json!("GetDescendants"));
    }

    #[test]
    fn a_call_outside_a_resume_has_a_site_of_its_own() {
        let times = ScriptTimes { on: true, calls: vec![call("Clone", ENGINE_NO_SITE, 2, 0.1)], ..ScriptTimes::default() };
        let (_, out) = scripts_of(&times, 5, 60);
        assert_eq!(out["apis"][0]["site"], json!(format!("[server] {NO_SITE}")));
    }

    #[test]
    fn new_instances_are_counted_by_class() {
        let made = |class: &str, at: &str, count: u64| Created { vm: "server", class: class.to_string(), site: at.to_string(), count };
        let times = ScriptTimes { on: true, created: vec![made("Part", "Workspace.A:3", 40), made("Part", "Workspace.B:9", 2), made("Folder", "Workspace.A:5", 1), made("Part", "play_test:1", 9)], ..ScriptTimes::default() };
        let (metrics, out) = scripts_of(&times, 10, 60);
        assert_eq!(metrics.values["instance_new"], json!(43));
        assert_eq!(metrics.values["harness_instance_new"], json!(9));
        assert_eq!(out["created"][0], json!({ "class": "Part", "count": 42, "sites": 2, "site": "[server] Workspace.A:3", "site_count": 40 }));
    }

    #[test]
    fn remote_bytes_are_estimates_and_messages_are_counts() {
        let remote = |path: &str, to_server: bool, count: u64, bytes: u64| RemoteTraffic { path: path.to_string(), class: "RemoteEvent".to_string(), to_server, count, bytes, max_bytes: bytes };
        let times = ScriptTimes { on: true, remotes: vec![remote("ReplicatedStorage.Hit", true, 3, 120), remote("ReplicatedStorage.Sync", false, 2, 16), remote("ReplicatedStorage.Hit", false, 1, 8)], ..ScriptTimes::default() };
        let (metrics, out) = scripts_of(&times, 2, 60);
        assert_eq!(metrics.values["remotes"], json!(2));
        assert_eq!(metrics.values["remote_messages"], json!(6));
        assert_eq!(metrics.values["remote_messages_to_server"], json!(3));
        assert_eq!(metrics.values["remote_messages_to_client"], json!(3));
        assert_eq!(metrics.values["remote_bytes_estimated"], json!(144));
        for name in ["remote_bytes_estimated", "remote_to_server_bytes_estimated", "remote_to_client_bytes_estimated"] {
            assert!(metrics.estimated.iter().any(|known| known == name), "{name}");
        }
        assert!(!metrics.estimated.iter().any(|name| name.contains("messages")));
        let list = out["remotes"].as_array().unwrap();
        assert_eq!(list.len(), 2);
        assert_eq!(list[0], json!({ "remote": "ReplicatedStorage.Hit", "class": "RemoteEvent", "direction": "to_server", "messages": 3, "bytes_estimated": 120, "largest_bytes_estimated": 120 }));
    }

    #[test]
    fn long_sites_with_one_ending_keep_their_own_cost() {
        let (first, second) = twins(".Handler:12");
        let (third, _) = unicode_twins();
        let times = ScriptTimes {
            on: true,
            sites: vec![site("server", &first, 30.0, 3), site("server", &second, 5.0, 50), site("client", &first, 1.0, 1), site("client", &third, 2.0, 4)],
            ..ScriptTimes::default()
        };
        let (metrics, out) = scripts_of(&times, 10, 60);
        assert_eq!(metrics.values["script_sites"], json!(4));
        let list = out["scripts"].as_array().unwrap();
        let row = |name: String| list.iter().find(|row| row["site"] == name.as_str()).unwrap_or_else(|| panic!("{name} is not listed"));
        let heavy = row(format!("[server] {}", tag(&first)));
        assert_eq!((&heavy["wall_ms"], &heavy["calls"]), (&json!(30.0), &json!(3)));
        let busy = row(format!("[server] {}", tag(&second)));
        assert_eq!((&busy["wall_ms"], &busy["calls"]), (&json!(5.0), &json!(50)));
        assert_eq!(row(format!("[client] {}", tag(&first)))["wall_ms"], json!(1.0));
        assert_eq!(row(format!("[client] {}", tag(&third)))["calls"], json!(4));
        // the VM and the line are still there to read, and each site is listed once
        let shown = heavy["site"].as_str().unwrap();
        assert!(shown.starts_with("[server] …") && shown.contains(".Handler:12~"), "{shown}");
        let mut sites: Vec<&str> = list.iter().map(|row| row["site"].as_str().unwrap()).collect();
        sites.sort_unstable();
        sites.dedup();
        assert_eq!(sites.len(), 4);
        // another run gives the same sites, so two reports match row by row
        let (_, again) = scripts_of(&times, 10, 60);
        assert_eq!(again["scripts"], out["scripts"]);
    }

    #[test]
    fn long_remotes_with_one_ending_are_listed_apart() {
        let (first, second) = twins(".Events.Hit");
        let remote = |path: &str, count: u64| RemoteTraffic { path: path.to_string(), class: "RemoteEvent".to_string(), to_server: true, count, bytes: count * 8, max_bytes: 8 };
        let times = ScriptTimes { on: true, remotes: vec![remote(&first, 9), remote(&second, 4)], ..ScriptTimes::default() };
        let (metrics, out) = scripts_of(&times, 10, 60);
        assert_eq!(metrics.values["remotes"], json!(2));
        let list = out["remotes"].as_array().unwrap();
        assert_eq!((&list[0]["remote"], &list[0]["messages"]), (&json!(tag(&first)), &json!(9)));
        assert_eq!((&list[1]["remote"], &list[1]["messages"]), (&json!(tag(&second)), &json!(4)));
        assert_ne!(list[0]["remote"], list[1]["remote"]);
    }

    // --- physics ---

    fn physics_of(start: Option<&Value>, last: Option<&Value>, run_frames: u64) -> (Metrics, Vec<String>, Map<String, Value>) {
        let mut metrics = Metrics::default();
        let mut notes = Vec::new();
        let mut out = Map::new();
        physics_report(start, last, run_frames, 5, &mut metrics, &mut notes, &mut out);
        (metrics, notes, out)
    }

    #[test]
    fn physics_time_is_what_two_reads_differ_by() {
        let (metrics, notes, out) = physics_of(Some(&physics_json(100, 30.0)), Some(&physics_json(400, 90.0)), 300);
        assert!(notes.is_empty(), "{notes:?}");
        assert_eq!(metrics.values["physics_frames"], json!(300));
        assert_eq!(metrics.values["physics_world_steps"], json!(300));
        assert_eq!(metrics.values["physics_section_solver_ms"], json!(60.0));
        assert_eq!(metrics.values["physics_section_prepare_ms"], json!(30.0));
        assert_eq!(metrics.values["physics_ms"], json!(90.0));
        assert_eq!(metrics.values["physics_avg_ms"], json!(0.3));
        assert_eq!(metrics.values["physics_awake_parts_last"], json!(12));
        assert_eq!(out["physics"]["awake_by_model"][0]["name"], json!("Workspace.Tower"));
        assert_eq!(out["physics"]["top_awake"][0]["speed"], json!(1.5));
    }

    #[test]
    fn a_world_made_during_the_run_gives_its_whole_totals() {
        // 300 physics frames in a run of 360: the world did not exist before the run
        let (metrics, notes, _) = physics_of(None, Some(&physics_json(300, 60.0)), 360);
        assert!(notes.is_empty(), "{notes:?}");
        assert_eq!(metrics.values["physics_frames"], json!(300));
        assert_eq!(metrics.values["physics_world_steps"], json!(320));
        assert_eq!(metrics.values["physics_section_solver_ms"], json!(60.0));
        assert_eq!(metrics.values["physics_ms"], json!(90.0));
    }

    #[test]
    fn a_world_older_than_the_run_with_no_first_read_gives_counts_and_no_time() {
        let (metrics, notes, _) = physics_of(None, Some(&physics_json(400, 90.0)), 360);
        assert_eq!(metrics.values["physics_contact_pairs_last"], json!(30));
        assert!(!metrics.values.keys().any(|name| name.ends_with("_ms")), "a start was assumed");
        assert!(!metrics.values.contains_key("physics_frames"));
        assert_eq!(notes, [NO_PHYSICS_WINDOW]);
    }

    #[test]
    fn a_physics_world_that_did_not_step_gives_no_time() {
        let last = physics_json(400, 90.0);
        let (metrics, notes, _) = physics_of(Some(&last), Some(&last), 360);
        assert!(!metrics.values.keys().any(|name| name.ends_with("_ms")));
        assert_eq!(notes, [NO_PHYSICS_WINDOW]);
    }

    #[test]
    fn a_physics_world_that_restarted_is_not_subtracted() {
        let (metrics, notes, _) = physics_of(Some(&physics_json(400, 90.0)), Some(&physics_json(50, 5.0)), 360);
        assert!(!metrics.values.contains_key("physics_ms"));
        assert_eq!(notes, [NO_PHYSICS_WINDOW]);
        // more frames, but a section that went back
        let (metrics, _, _) = physics_of(Some(&physics_json(100, 90.0)), Some(&physics_json(400, 5.0)), 360);
        assert!(!metrics.values.contains_key("physics_ms"));
    }

    #[test]
    fn physics_sections_are_capped_and_the_total_keeps_them_all() {
        let mut last = physics_json(100, 0.0);
        let sections: Map<String, Value> = (1..=12u32).map(|index| (format!("part {index}"), json!(f64::from(index)))).collect();
        last["sections_ms_total"] = Value::Object(sections);
        let (metrics, notes, _) = physics_of(None, Some(&last), 100);
        let named = metrics.values.keys().filter(|name| name.starts_with("physics_section_")).count();
        assert_eq!(named, MAX_SECTIONS);
        // the first names in order, whatever they cost: two runs name the same ones
        assert_eq!(metrics.values["physics_section_part_1_ms"], json!(1.0));
        assert_eq!(metrics.values["physics_section_part_12_ms"], json!(12.0));
        assert!(!metrics.values.contains_key("physics_section_part_9_ms"));
        assert_eq!(metrics.values["physics_ms"], json!(78.0));
        assert_eq!(notes, [MORE_SECTIONS]);
    }

    #[test]
    fn no_physics_read_is_said_and_gives_nothing() {
        let (metrics, notes, out) = physics_of(Some(&physics_json(100, 30.0)), None, 360);
        assert!(metrics.values.is_empty() && out.is_empty());
        assert_eq!(notes, [NO_PHYSICS]);
    }

    // --- observations and trends ---

    #[test]
    fn a_cut_ranking_does_not_make_a_missing_name_zero() {
        let value = vm_json(2048, 3, &[("Workspace.A", 4), ("Workspace.B", 1)]);
        let whole = vm_read(value.clone(), 3, &[]);
        assert_eq!((whole.heap_bytes, whole.tasks, whole.connections, whole.per_frame), (Some(2048), Some(3), Some(5), Some(1)));
        assert!(whole.rankings[1].complete);
        assert_eq!(whole.rankings[1].known("Workspace.A"), Some(4));
        assert_eq!(whole.rankings[1].known("Workspace.C"), Some(0));
        let cut = vm_read(value, 2, &[]);
        assert!(!cut.rankings[1].complete);
        assert_eq!(cut.rankings[1].known("Workspace.A"), Some(4));
        assert_eq!(cut.rankings[1].known("Workspace.C"), None);
        assert_eq!(whole.rankings[2].known("RunService.Heartbeat"), Some(1));
    }

    #[test]
    fn a_read_without_a_field_leaves_it_unknown() {
        let bare = vm_read(json!({}), 8, &[]);
        assert_eq!((bare.heap_bytes, bare.tasks, bare.connections, bare.per_frame), (None, None, None, None));
        assert!(bare.rankings.iter().all(|ranking| !ranking.complete && ranking.counts.is_empty()));
    }

    #[test]
    fn malformed_rows_leave_sibling_rankings_and_known_counts_intact() {
        let value = json!({
            "threads": false,
            "connections": {
                "by_script": [null, {"script": false, "count": 2}, {"script": "A", "count": 7}],
                "by_signal": [{"signal": "B", "count": u64::MAX}, {"signal": "B", "count": 1}],
            }
        });
        let read = vm_read(value, RANKING, &[]);
        assert_eq!(read.rankings[0].known("A"), None);
        assert_eq!(read.rankings[1].known("A"), Some(7));
        assert_eq!(read.rankings[1].known("B"), None);
        assert_eq!(read.rankings[2].known("A"), Some(0));
        assert_eq!(read.rankings[2].known("B"), Some(u64::MAX));
    }

    #[test]
    fn a_row_that_cannot_be_read_leaves_the_ranking_incomplete() {
        let list = json!([
            { "script": "Workspace.A", "count": 4 },
            { "script": "Workspace.B", "count": "many" },
            { "script": "Workspace.C", "count": 2 },
            { "script": "Workspace.C", "count": -1 },
            { "count": 9 },
        ]);
        let listed = ranking(list, "script", 64, &[]);
        assert!(!listed.complete);
        assert_eq!(listed.known("Workspace.A"), Some(4));
        // unknown, not zero: a name whose count cannot be read, and a name that is not listed
        assert_eq!(listed.known("Workspace.B"), None);
        assert_eq!(listed.known("Workspace.C"), None);
        assert_eq!(listed.known("Workspace.D"), None);
        // two readable rows of one name are one count
        let twice = ranking(json!([{ "script": "Workspace.A", "count": 4 }, { "script": "Workspace.A", "count": 3 }]), "script", 64, &[]);
        assert!(twice.complete);
        assert_eq!(twice.known("Workspace.A"), Some(7));
    }

    #[test]
    fn long_names_with_one_ending_are_counted_apart() {
        let (first, second) = twins(".Handler");
        let (third, fourth) = unicode_twins();
        let whole = vm_read(vm_json(1000, 2, &[(first.as_str(), 7), (second.as_str(), 500), (third.as_str(), 3), (fourth.as_str(), 40)]), RANKING, &[]);
        let listed = &whole.rankings[1];
        assert!(listed.complete);
        assert_eq!(listed.counts.len(), 4);
        for (name, count) in [(&first, 7), (&second, 500), (&third, 3), (&fourth, 40)] {
            assert_eq!(listed.known(&tag(name)), Some(count));
        }
        // no key is a whole long path
        assert!(listed.counts.keys().all(|key| key.chars().count() == MARKED));
    }

    #[test]
    fn a_rising_long_name_is_not_blamed_on_its_twin() {
        let (rising, steady) = twins(".Handler");
        let rows: Vec<Observation> = [10, 20, 30, 40].iter().enumerate().map(|(index, count)| observed(60 * (index as u64 + 1), &[(rising.as_str(), *count), (steady.as_str(), 500)])).collect();
        let found = suspects(&rows);
        assert_eq!(found.len(), 1);
        assert_eq!((found[0].key.as_str(), found[0].first, found[0].last), (tag(&rising).as_ref(), 10, 40));
    }

    #[test]
    fn twins_that_only_rise_when_added_up_make_no_suspect() {
        // together 15, 25, 35, 45; apart, one goes both ways and the other rose once and stopped
        let (wavy, stepped) = twins(".Handler");
        let counts = [(10, 5), (20, 5), (10, 25), (20, 25)];
        let rows: Vec<Observation> = counts.iter().enumerate().map(|(index, (a, b))| observed(60 * (index as u64 + 1), &[(wavy.as_str(), *a), (stepped.as_str(), *b)])).collect();
        assert!(suspects(&rows).is_empty());
    }

    #[test]
    fn twins_that_cancel_out_do_not_hide_the_one_that_rises() {
        // together 50 every time
        let (rising, falling) = unicode_twins();
        let counts = [(10, 40), (20, 30), (30, 20), (40, 10)];
        let rows: Vec<Observation> = counts.iter().enumerate().map(|(index, (a, b))| observed(60 * (index as u64 + 1), &[(rising.as_str(), *a), (falling.as_str(), *b)])).collect();
        let found = suspects(&rows);
        assert_eq!(found.len(), 1);
        assert_eq!((found[0].key.as_str(), found[0].first, found[0].last), (tag(&rising).as_ref(), 10, 40));
    }

    #[test]
    fn a_name_new_to_a_cut_or_unreadable_ranking_did_not_grow_from_zero() {
        let (late, big) = twins(".Handler");
        let cut = json!([{ "script": big, "count": 900 }, { "script": "Workspace.Other", "count": 800 }]);
        let unreadable = json!([{ "script": big, "count": 900 }, { "script": "Workspace.Other" }]);
        let mut rows = vec![
            seen(60, Some(vm_read(connections_json(cut), 2, &[]))),
            seen(120, Some(vm_read(connections_json(unreadable.clone()), RANKING, &[]))),
            seen(180, Some(vm_read(connections_json(unreadable), RANKING, &[]))),
        ];
        for (index, count) in [50_u64, 60, 70].iter().enumerate() {
            let whole = json!([{ "script": big, "count": 900 }, { "script": late, "count": count }]);
            rows.push(seen(240 + 60 * index as u64, Some(vm_read(connections_json(whole), RANKING, &[]))));
        }
        let values: Vec<Option<u64>> = rows.iter().map(|row| row.vms[0].as_ref().and_then(|read| read.rankings[1].known(&tag(&late)))).collect();
        assert_eq!(values, [None, None, None, Some(50), Some(60), Some(70)]);
        // three known counts: with zeros before them the late name would look like steady growth
        assert!(suspects(&rows).is_empty());
    }

    #[test]
    fn rows_of_the_runs_own_luau_are_left_out_of_a_script_ranking() {
        let list = json!([
            { "script": "step", "count": 9 },
            { "script": "play_test:14", "count": 4 },
            { "script": "Workspace.play_test", "count": 2 },
            { "script": "Workspace.step:12", "count": 1 },
        ]);
        let listed = ranking(list.clone(), "script", 64, &tools());
        assert!(listed.complete);
        let mut names: Vec<&str> = listed.counts.keys().map(String::as_str).collect();
        names.sort_unstable();
        // a game script that ends like a chunk of the run is the game's
        assert_eq!(names, ["Workspace.play_test", "Workspace.step:12"]);
        // the names decide it: without them every row is the game's
        assert_eq!(ranking(list, "script", 64, &[]).counts.len(), 4);
    }

    #[test]
    fn leaving_the_runs_rows_out_does_not_make_a_cut_ranking_whole() {
        let list = json!([{ "script": "step", "count": 9 }, { "script": "Workspace.A", "count": 4 }]);
        // two rows were asked for and two came: the engine may have cut the list
        let cut = ranking(list, "script", 2, &tools());
        assert!(!cut.complete);
        assert_eq!(cut.counts.len(), 1);
        assert_eq!(cut.known("Workspace.B"), None);
        // a row of the run without a count is still a row that could not be read
        let unread = ranking(json!([{ "script": "step" }, { "script": "Workspace.A", "count": 4 }]), "script", 64, &tools());
        assert!(!unread.complete);
        assert_eq!(unread.known("Workspace.A"), Some(4));
        assert!(!unread.counts.contains_key("step"));
    }

    #[test]
    fn a_vm_read_keeps_its_totals_and_a_signal_named_like_the_run() {
        let taken = vm_read(crowded_json(10), RANKING, &tools());
        // the totals are the VM's, with the run's own tasks and connections in them
        assert_eq!((taken.tasks, taken.connections), (Some(20), Some(30)));
        assert_eq!(taken.rankings[0].counts.len(), 1);
        assert!(taken.rankings[0].counts.contains_key("Workspace.play_test"));
        assert_eq!(taken.rankings[1].counts.len(), 1);
        assert!(taken.rankings[1].counts.contains_key("Workspace.step"));
        // a signal is no chunk, whatever its name
        assert_eq!(taken.rankings[2].counts.get("play_test"), Some(&10));
        assert!(taken.rankings.iter().all(|ranking| ranking.complete));
    }

    #[test]
    fn growth_of_the_runs_own_luau_is_not_blamed_on_a_script() {
        let rows = |tools: &[String]| -> Vec<Observation> { (1..=5u64).map(|index| seen(60 * index, Some(vm_read(crowded_json(10 * index), RANKING, tools)))).collect() };
        let found = suspects(&rows(&tools()));
        assert_eq!(blamed(&found), [("connections_by_script", "Workspace.step"), ("connections_by_signal", "play_test"), ("tasks_by_script", "Workspace.play_test")]);
        // a run that names no chunk has nothing left out
        assert_eq!(suspects(&rows(&[])).len(), 6);
    }

    #[test]
    fn a_series_and_its_suspect_agree_when_the_run_ends_just_after_a_read() {
        let counts = [(90, 10), (150, 20), (210, 30), (270, 40), (276, 40)];
        let rows: Vec<Observation> = counts.iter().map(|(frame, count)| observed(*frame, &[("Workspace.Leaky", *count), ("Workspace.Calm", 3)])).collect();
        let mut metrics = Metrics::default();
        let mut out = Map::new();
        memory_report(&rows, true, false, 10, &mut metrics, &mut out);
        // 13, 23, 33, 43 and 43 in the VM, of which Leaky holds 10, 20, 30, 40 and 40
        assert_eq!(out["trends"]["series"]["server_connections"]["trend"], json!("rising"));
        let list = out["trends"]["suspects"].as_array().unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(list[0]["key"], json!("Workspace.Leaky"));
        assert_eq!(list[0]["values"], json!([10, 20, 30, 40, 40]));
        assert_eq!(list[0]["heap"], json!("steady"));
        // one whole spacing later the same flat end is evidence: neither the series nor a suspect
        let later = [(90, 10), (150, 20), (210, 30), (270, 40), (330, 40)];
        let rows: Vec<Observation> = later.iter().map(|(frame, count)| observed(*frame, &[("Workspace.Leaky", *count), ("Workspace.Calm", 3)])).collect();
        let mut out = Map::new();
        memory_report(&rows, true, false, 10, &mut metrics, &mut out);
        assert_eq!(out["trends"]["series"]["server_connections"]["trend"], json!("settled"));
        assert_eq!(out["trends"]["suspects"], json!([]));
    }

    #[test]
    fn a_rise_no_read_places_is_neither_a_rising_series_nor_a_suspect() {
        let report = |counts: &[(u64, u64)]| -> Map<String, Value> {
            let rows: Vec<Observation> = counts.iter().map(|(frame, count)| observed(*frame, &[("Workspace.Leaky", *count), ("Workspace.Calm", 3)])).collect();
            let mut out = Map::new();
            memory_report(&rows, true, false, 10, &mut Metrics::default(), &mut out);
            out
        };
        // the fifth read comes 1760 frames after the fourth: the rise is somewhere in between
        let out = report(&[(60, 10), (120, 20), (180, 30), (240, 40), (2000, 50)]);
        assert_eq!(out["trends"]["series"]["server_connections"]["values"], json!([13, 23, 33, 43, 53]));
        assert_eq!(out["trends"]["series"]["server_connections"]["trend"], json!("inconclusive"));
        assert_eq!(out["trends"]["suspects"], json!([]));
        // the same gap with the same count after it: the end was seen flat
        let out = report(&[(60, 10), (120, 20), (180, 30), (240, 40), (2000, 40)]);
        assert_eq!(out["trends"]["series"]["server_connections"]["trend"], json!("settled"));
        assert_eq!(out["trends"]["suspects"], json!([]));
        // a read inside the last third places the rise after it: the series and the suspect agree
        let out = report(&[(60, 10), (120, 20), (180, 30), (240, 40), (1900, 50), (2000, 60)]);
        assert_eq!(out["trends"]["series"]["server_connections"]["trend"], json!("rising"));
        let list = out["trends"]["suspects"].as_array().unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(list[0]["key"], json!("Workspace.Leaky"));
        assert_eq!(list[0]["values"], json!([10, 20, 30, 40, 50, 60]));
    }

    #[test]
    fn too_few_observations_are_inconclusive_and_not_steady() {
        assert_eq!(evenly(&[Some(5), Some(5), Some(5)]), Trend::Inconclusive);
        assert_eq!(evenly(&[Some(5), None, Some(5), None, Some(5)]), Trend::Inconclusive);
        assert_eq!(evenly(&[]), Trend::Inconclusive);
        assert_eq!(evenly(&[Some(5), Some(5), Some(5), Some(5)]), Trend::Steady);
        assert_eq!(evenly(&[Some(5), None, Some(5), Some(5), Some(5)]), Trend::Steady);
    }

    #[test]
    fn growth_that_stopped_is_settled_and_growth_that_went_on_is_rising() {
        assert_eq!(evenly(&all(&[1, 2, 3, 4])), Trend::Rising);
        assert_eq!(evenly(&all(&[1, 1, 2, 2, 3, 3, 4, 4])), Trend::Rising);
        assert_eq!(evenly(&all(&[1, 1, 1, 1, 2, 3, 4, 5])), Trend::Rising);
        // loading: it grew and then stayed
        assert_eq!(evenly(&all(&[1, 2, 3, 4, 5, 5, 5, 5])), Trend::Settled);
        assert_eq!(evenly(&all(&[1, 9, 9, 9])), Trend::Settled);
        assert_eq!(evenly(&all(&[9, 7, 7, 2])), Trend::Falling);
        assert_eq!(evenly(&all(&[1, 5, 2, 6, 3])), Trend::Varying);
    }

    #[test]
    fn a_late_rise_on_too_few_rises_is_neither_rising_nor_settled() {
        // two rises are not persistent growth, and a count that is still going up has not stopped
        assert_eq!(evenly(&all(&[1, 2, 2, 3])), Trend::Inconclusive);
        assert_eq!(evenly(&all(&[5, 5, 5, 5, 5, 6, 7])), Trend::Inconclusive);
        assert_eq!(evenly(&all(&[5, 5, 5, 5, 5, 9])), Trend::Inconclusive);
        // the same rises, over before the last third
        assert_eq!(evenly(&all(&[5, 6, 7, 7, 7, 7, 7])), Trend::Settled);
    }

    #[test]
    fn evenly_spaced_reads_look_a_third_of_them_back() {
        for count in COMPARABLE..=40 {
            let frames: Vec<u64> = (1..=count as u64).map(|index| index * SPACING).collect();
            let back = count - 1 - ((count - 1) / 3).max(1);
            // a count that rises up to the read `stop` and stays there
            for stop in 1..count {
                let values: Vec<u64> = (0..count).map(|index| index.min(stop) as u64).collect();
                let expected = if stop > back { Late::Rose } else { Late::Flat };
                assert_eq!(late(&frames, &values), expected, "{count} reads, rising up to {stop}");
            }
        }
    }

    #[test]
    fn a_final_read_a_few_frames_after_the_one_before_does_not_end_a_rise() {
        // the run ended six frames after an observation: those frames cannot show that growth stopped
        let frames = [90, 150, 210, 270, 276];
        // the read at 210 is four frames before the last third, which begins at 214
        assert_eq!(late(&frames, &[10, 20, 30, 40, 40]), Late::Rose);
        assert_eq!(trend(&frames, &all(&[10, 20, 30, 40, 40])), Trend::Rising);
        assert_eq!(trend(&frames, &all(&[10, 20, 30, 40, 41])), Trend::Rising);
        // no rise since before the last third began: it did stop
        assert_eq!(trend(&frames, &all(&[10, 20, 30, 30, 30])), Trend::Settled);
        assert_eq!(trend(&frames, &all(&[10, 20, 20, 20, 20])), Trend::Settled);
        // a final read one whole spacing later is evidence, as it was
        assert_eq!(trend(&[90, 150, 210, 270, 330], &all(&[10, 20, 30, 40, 40])), Trend::Settled);
    }

    #[test]
    fn a_long_flat_tail_is_settled_however_few_reads_it_has() {
        // samples thinned to the start of the run, then two reads far apart
        assert_eq!(trend(&[60, 120, 180, 240, 300, 900, 1500], &all(&[1, 2, 3, 4, 5, 5, 5])), Trend::Settled);
        // one read after a long gap (one long step, or the read budget spent): the same value at both ends
        assert_eq!(trend(&[60, 120, 180, 240, 2000], &all(&[1, 2, 3, 4, 4])), Trend::Settled);
        // thinned the other way: sparse at the start, dense at the end
        assert_eq!(trend(&[60, 600, 660, 720, 780], &all(&[1, 4, 5, 6, 7])), Trend::Rising);
        assert_eq!(trend(&[60, 600, 660, 720, 780], &all(&[1, 7, 7, 7, 7])), Trend::Settled);
        // it rose inside the last third (600 to 720): one flat read at the end does not settle it
        assert_eq!(trend(&[60, 600, 660, 720, 780], &all(&[1, 4, 5, 6, 6])), Trend::Rising);
    }

    #[test]
    fn a_rise_in_a_gap_that_begins_long_before_the_last_third_is_not_placed() {
        // the last third begins at 1354, and the only rise that could be in it is somewhere in 240..2000
        let frames = [60, 120, 180, 240, 2000];
        assert_eq!(late(&frames, &[1, 2, 3, 4, 5]), Late::Unplaced);
        assert_eq!(trend(&frames, &all(&[1, 2, 3, 4, 5])), Trend::Inconclusive);
        assert_eq!(trend(&frames, &all(&[1, 1, 1, 1, 2])), Trend::Inconclusive);
        // a rise between two reads inside the last third is seen, whatever gap came before it
        let frames = [60, 120, 180, 240, 1990, 2000];
        assert_eq!(trend(&frames, &all(&[1, 2, 3, 4, 5, 6])), Trend::Rising);
        assert_eq!(trend(&frames, &all(&[1, 2, 3, 4, 4, 5])), Trend::Rising);
        // with none there, the gap is all that could hold the last rise
        assert_eq!(trend(&frames, &all(&[1, 2, 3, 4, 5, 5])), Trend::Inconclusive);
        assert_eq!(trend(&frames, &all(&[1, 2, 3, 4, 4, 4])), Trend::Settled);
        // flat over more than half of the last third (1600 to 2000): it stopped, wherever it rose
        assert_eq!(trend(&[60, 120, 180, 240, 1600, 2000], &all(&[1, 2, 3, 4, 5, 5])), Trend::Settled);
    }

    #[test]
    fn the_read_before_the_last_third_places_a_rise_only_from_close_to_it() {
        // the last third begins at 400 and half of it is 100 frames
        assert_eq!(late(&[0, 100, 200, 301, 600], &[1, 2, 3, 4, 5]), Late::Rose);
        assert_eq!(late(&[0, 100, 200, 300, 600], &[1, 2, 3, 4, 5]), Late::Unplaced);
        assert_eq!(late(&[0, 100, 200, 300, 600], &[1, 2, 3, 4, 4]), Late::Flat);
        // reads inside that cover half of it need no read before it
        assert_eq!(late(&[0, 100, 200, 300, 500, 600], &[1, 2, 3, 4, 5, 5]), Late::Flat);
        assert_eq!(late(&[0, 100, 200, 300, 501, 600], &[1, 2, 3, 4, 5, 5]), Late::Unplaced);
    }

    #[test]
    fn a_read_that_gave_nothing_places_no_rise() {
        let frames = [60, 120, 180, 240, 1900, 2000];
        // nothing at 1900: the value is known at 60, 120, 180, 240 and 2000, with 1760 frames unseen
        assert_eq!(trend(&frames, &[Some(1), Some(2), Some(3), Some(4), None, Some(5)]), Trend::Inconclusive);
        assert_eq!(trend(&frames, &[Some(1), Some(2), Some(3), Some(4), None, Some(4)]), Trend::Settled);
        // known at 1900, it places the rise after it and not the one before it
        assert_eq!(trend(&frames, &[Some(1), Some(2), Some(3), Some(4), Some(4), Some(5)]), Trend::Rising);
        assert_eq!(trend(&frames, &[Some(1), Some(2), Some(3), Some(4), Some(5), Some(5)]), Trend::Inconclusive);
        // nothing at 240 either: three values before the gap and a fourth after it
        assert_eq!(trend(&frames, &[Some(1), Some(2), Some(3), None, None, Some(4)]), Trend::Inconclusive);
    }

    #[test]
    fn the_last_third_is_of_the_frames_where_the_value_is_known() {
        let frames = [60, 120, 180, 240, 300, 306];
        // the reads that gave nothing are no zeros and no flat end
        assert_eq!(trend(&frames, &[Some(1), Some(2), Some(3), Some(4), None, None]), Trend::Rising);
        assert_eq!(trend(&frames, &[Some(1), None, Some(2), Some(3), Some(4), None]), Trend::Rising);
        // known at 60, 180, 240 and 306: the last third begins at 224 and holds 240 and 306
        assert_eq!(trend(&frames, &[Some(1), None, Some(2), Some(3), None, Some(3)]), Trend::Settled);
        // three known values say nothing, wherever they are
        assert_eq!(trend(&frames, &[Some(1), None, None, Some(2), None, Some(3)]), Trend::Inconclusive);
    }

    #[test]
    fn odd_frames_neither_divide_by_zero_nor_overflow() {
        // every read on one frame: the whole series is its last third
        assert_eq!(late(&[7, 7, 7, 7], &[1, 2, 3, 4]), Late::Rose);
        assert_eq!(late(&[7, 7, 7, 7], &[4, 4, 4, 4]), Late::Flat);
        // under three frames there is no third: only a read on the last frame is inside
        assert_eq!(late(&[0, 0, 0, 2], &[1, 2, 3, 4]), Late::Unplaced);
        assert_eq!(late(&[0, 0, 0, 2], &[1, 2, 3, 3]), Late::Flat);
        assert_eq!(late(&[0, 0, 2, 2], &[1, 2, 3, 4]), Late::Rose);
        assert_eq!(late(&[0, 1, 2, 3], &[1, 2, 3, 4]), Late::Rose);
        assert_eq!(late(&[0, 1, 2, 3], &[1, 2, 3, 3]), Late::Flat);
        assert_eq!(late(&[u64::MAX - 3, u64::MAX - 2, u64::MAX - 1, u64::MAX], &[1, 2, 3, 4]), Late::Rose);
        assert_eq!(late(&[u64::MAX - 3, u64::MAX - 2, u64::MAX - 1, u64::MAX], &[1, 2, 3, 3]), Late::Flat);
        assert_eq!(late(&[0, 0, 0, u64::MAX], &[1, 2, 3, 4]), Late::Unplaced);
        assert_eq!(late(&[0, 0, 0, u64::MAX], &[1, 2, 3, 3]), Late::Flat);
        assert_eq!(late(&[0, 1, u64::MAX - 1, u64::MAX], &[1, 2, 3, 4]), Late::Rose);
        assert_eq!(late(&[0, 1, u64::MAX - 1, u64::MAX], &[1, 2, 3, 3]), Late::Unplaced);
        assert_eq!(late(&[0, 1, u64::MAX - 1, u64::MAX], &[1, 2, 2, 2]), Late::Flat);
        // more frames than values, and none at all
        assert_eq!(trend(&[60, 120, 180, 240, 300], &all(&[1, 2, 3, 4])), Trend::Rising);
        assert_eq!(trend(&[], &all(&[1, 2, 3, 4])), Trend::Inconclusive);
        assert_eq!(trend(&[u64::MAX; 4], &all(&[1, 2, 3, u64::MAX])), Trend::Rising);
    }

    #[test]
    fn a_count_that_keeps_rising_in_four_observations_is_a_suspect() {
        let rows: Vec<Observation> = [10, 20, 30, 40].iter().enumerate().map(|(index, count)| seen(60 * (index as u64 + 1), Some(read(1000, &[("Workspace.Leaky", *count), ("Workspace.Calm", 3)], true)))).collect();
        let found = suspects(&rows);
        assert_eq!(found.len(), 1);
        let suspect = &found[0];
        assert_eq!((suspect.what, suspect.vm, suspect.key.as_str()), ("connections_by_script", Vm::Server, "Workspace.Leaky"));
        assert_eq!((suspect.first, suspect.last, suspect.observations), (10, 40, 4));
        // three observations of the same growth say nothing yet
        assert!(suspects(&rows[..3]).is_empty());
    }

    #[test]
    fn growth_that_settled_is_no_suspect() {
        let rows: Vec<Observation> = [10, 20, 30, 30, 30, 30].iter().enumerate().map(|(index, count)| seen(60 * (index as u64 + 1), Some(read(1000, &[("Workspace.Loader", *count)], true)))).collect();
        assert!(suspects(&rows).is_empty());
    }

    #[test]
    fn a_name_that_only_entered_a_cut_ranking_is_no_suspect() {
        // the earlier lists were cut, so its count then is unknown and it did not grow from zero
        let mut rows: Vec<Observation> = (1..=3).map(|index| seen(60 * index, Some(read(1000, &[("Workspace.Big", 900)], false)))).collect();
        rows.push(seen(240, Some(read(1000, &[("Workspace.Big", 900), ("Workspace.Late", 50)], false))));
        rows.push(seen(300, Some(read(1000, &[("Workspace.Big", 900), ("Workspace.Late", 60)], false))));
        assert!(suspects(&rows).is_empty());
    }

    #[test]
    fn a_name_missing_from_a_whole_ranking_counted_zero() {
        let mut rows = vec![seen(60, Some(read(1000, &[("Workspace.Calm", 3)], true)))];
        for (index, count) in [1, 2, 3].iter().enumerate() {
            rows.push(seen(120 + 60 * index as u64, Some(read(1000, &[("Workspace.Calm", 3), ("Workspace.New", *count)], true))));
        }
        let found = suspects(&rows);
        assert_eq!(found.len(), 1);
        assert_eq!((found[0].key.as_str(), found[0].first, found[0].last), ("Workspace.New", 0, 3));
        assert_eq!(found[0].values, [Some(0), Some(1), Some(2), Some(3)]);
    }

    #[test]
    fn minimum_growth_starts_at_the_first_known_count_for_each_name() {
        let mut rows = vec![seen(60, Some(read(1000, &[("Flat", 40)], false)))];
        for i in 0..4_u64 {
            let counts = [("Flat", 40), ("Small", i.min(2)), ("Minimum", i), ("High", 20 + i), ("Falling", 40 - i)];
            rows.push(seen(120 + 60 * i, Some(read(1000, &counts, true))));
        }
        let found = suspects(&rows);
        assert_eq!(found.len(), 2);
        assert_eq!(found[0].key, "High");
        assert_eq!(found[0].values, [None, Some(20), Some(21), Some(22), Some(23)]);
        assert_eq!(found[1].key, "Minimum");
        assert_eq!(found[1].values, [None, Some(0), Some(1), Some(2), Some(3)]);
    }

    #[test]
    fn an_observation_the_vm_did_not_answer_is_skipped_not_zeroed() {
        let mut rows: Vec<Observation> = [10, 20].iter().enumerate().map(|(index, count)| seen(60 * (index as u64 + 1), Some(read(1000, &[("Workspace.Leaky", *count)], true)))).collect();
        rows.push(seen(180, None));
        rows.push(seen(240, Some(read(1000, &[("Workspace.Leaky", 30)], true))));
        // three known values: not enough, and the gap is no fall to zero
        assert!(suspects(&rows).is_empty());
        rows.push(seen(300, Some(read(1000, &[("Workspace.Leaky", 40)], true))));
        let found = suspects(&rows);
        assert_eq!(found[0].values, [Some(10), Some(20), None, Some(30), Some(40)]);
        assert_eq!(found[0].observations, 4);
    }

    #[test]
    fn a_rising_heap_alone_makes_no_suspect() {
        let rows: Vec<Observation> = (1..=5).map(|index| seen(60 * index, Some(read(1000 * index, &[("Workspace.Calm", 3)], true)))).collect();
        let mut metrics = Metrics::default();
        let mut out = Map::new();
        memory_report(&rows, true, false, 10, &mut metrics, &mut out);
        assert_eq!(out["trends"]["suspects"], json!([]));
        assert_eq!(out["trends"]["series"]["server_heap_bytes"]["trend"], json!("rising"));
        assert_eq!(out["trends"]["series"]["server_connections"]["trend"], json!("steady"));
        assert_eq!(metrics.values["server_heap_bytes_first"], json!(1000));
        assert_eq!(metrics.values["server_heap_bytes_last"], json!(5000));
        assert_eq!(metrics.values["server_heap_bytes_max"], json!(5000));
        assert!(out["trends"]["note"].as_str().is_some_and(|text| text.contains("not proof of a leak")));
        // no client answered: its series is absent, not a row of zeros
        assert!(out["trends"]["series"].get("client_heap_bytes").is_none());
        assert!(!metrics.values.contains_key("client_heap_bytes_last"));
    }

    #[test]
    fn the_suspect_list_is_cut_at_top_and_says_how_many_it_left_out() {
        let names = ["Workspace.A", "Workspace.B", "Workspace.C"];
        let rows: Vec<Observation> = (1..=4u64).map(|index| seen(60 * index, Some(read(1000, &[(names[0], index), (names[1], index * 2), (names[2], index * 3)], true)))).collect();
        let mut metrics = Metrics::default();
        let mut out = Map::new();
        memory_report(&rows, true, false, 2, &mut metrics, &mut out);
        let list = out["trends"]["suspects"].as_array().unwrap();
        assert_eq!(list.len(), 2);
        assert_eq!(list[0]["key"], json!("Workspace.C"));
        assert_eq!(list[0]["growth"], json!(9));
        assert_eq!(list[0]["heap"], json!("steady"));
        assert_eq!(out["trends"]["suspects_omitted"], json!(1));
    }

    #[test]
    fn series_keep_a_missing_observation_as_null() {
        let mut rows = vec![seen(60, Some(read(1000, &[], true))), seen(120, None), seen(180, Some(read(3000, &[], true)))];
        rows[0].instances = Some(10);
        rows[2].instances = Some(12);
        let mut metrics = Metrics::default();
        let mut out = Map::new();
        memory_report(&rows, true, true, 10, &mut metrics, &mut out);
        assert_eq!(out["trends"]["frames"], json!([60, 120, 180]));
        assert_eq!(out["trends"]["series"]["server_heap_bytes"]["values"], json!([1000, null, 3000]));
        assert_eq!(out["trends"]["series"]["server_heap_bytes"]["trend"], json!("inconclusive"));
        assert_eq!(out["trends"]["series"]["instances"]["values"], json!([10, null, 12]));
        // no engine step was timed in these windows
        assert_eq!(out["trends"]["step_avg_ms"], json!([null, null, null]));
    }

    #[test]
    fn thinning_keeps_the_ends_and_loses_no_step() {
        let mut rows: Vec<Observation> = (1..=6u64)
            .map(|index| {
                let mut row = seen(60 * index, None);
                row.steps = 60;
                row.step_ms = 30.0;
                row.step_max_ms = index as f64;
                row
            })
            .collect();
        thin(&mut rows);
        assert_eq!(rows.len(), 5);
        assert_eq!((rows[0].frame, rows[4].frame), (60, 360));
        assert_eq!(rows.iter().map(|row| row.steps).sum::<u64>(), 360);
        assert_eq!(rows.iter().map(|row| row.step_ms).sum::<f64>(), 180.0);
        // the one dropped was the second: its steps and its longest step went to the third
        assert_eq!((rows[1].frame, rows[1].steps, rows[1].step_max_ms), (180, 120, 3.0));
        while rows.len() > 2 {
            thin(&mut rows);
        }
        assert_eq!((rows[0].frame, rows[1].frame), (60, 360));
        assert_eq!(rows.iter().map(|row| row.steps).sum::<u64>(), 360);
    }

    // --- session ---

    #[test]
    fn nothing_is_read_before_a_second_of_game_time() {
        let _gate = gate();
        let fake = Fake::growing();
        let mut session = Session::start(Options::default(), 1, &[], &fake);
        session.before_step();
        session.after_step(&fake, 30);
        assert!(session.observations.is_empty());
        assert_eq!(fake.vm_reads.get(), 0);
        session.before_step();
        session.after_step(&fake, 30);
        assert_eq!(session.observations.len(), 1);
        assert_eq!(session.observations[0].frame, 60);
        assert_eq!(fake.vm_reads.get(), 2);
        assert_eq!((session.frames, session.batches), (60, 2));
    }

    #[test]
    fn an_hour_of_game_time_stays_within_the_samples_and_the_read_budget() {
        let _gate = gate();
        let fake = Fake::growing();
        let mut session = Session::start(Options { samples: 4, ..Options::default() }, 1, &[], &fake);
        for _ in 0..3600 {
            session.before_step();
            session.after_step(&fake, 60);
            assert!(session.observations.len() <= 4);
        }
        assert!(session.reads <= 4 * READS_PER_SAMPLE, "{} reads", session.reads);
        assert!(fake.vm_reads.get() <= 2 * 4 * READS_PER_SAMPLE);
        assert_eq!(session.observations[0].frame, 60, "the first observation is the baseline");
        let report = session.finish(&fake);
        assert_eq!(report["frames"], json!(216_000));
        let frames = report["trends"]["frames"].as_array().unwrap();
        assert!(frames.len() <= 4 && frames.len() >= COMPARABLE);
        assert_eq!(frames[frames.len() - 1], json!(216_000));
        assert!(fake.vm_reads.get() <= 2 * (4 * READS_PER_SAMPLE + 1), "the final read is the only one past the budget");
    }

    #[test]
    fn a_spent_read_budget_stops_the_reads_and_says_so() {
        let _gate = gate();
        let fake = Fake::growing();
        let mut session = Session::start(Options { samples: 4, ..Options::default() }, 1, &[], &fake);
        session.reads = 4 * READS_PER_SAMPLE;
        session.before_step();
        session.after_step(&fake, 600);
        assert!(session.observations.is_empty());
        assert_eq!(fake.vm_reads.get(), 0);
        let report = session.finish(&fake);
        assert!(report["not_measured"].as_array().unwrap().iter().any(|note| note == READS_SPENT));
        assert_eq!(report["trends"]["frames"], json!([600]));
    }

    #[test]
    fn a_report_has_the_contract_fields_and_only_finite_numbers() {
        let _gate = gate();
        let fake = Fake::growing();
        let mut session = Session::start(Options::default(), 1, &["step", "play_test"], &fake);
        for _ in 0..10 {
            session.before_step();
            session.after_step(&fake, 60);
        }
        let report = session.finish(&fake);
        assert_eq!(report["schema"], json!(1));
        assert_eq!(report["frames"], json!(600));
        let metrics = report["metrics"].as_object().expect("metrics");
        assert!(metrics.len() <= 128, "{} metrics", metrics.len());
        for (name, value) in metrics {
            assert!(value.as_f64().is_some_and(f64::is_finite), "{name}");
            assert!(valid_name(name), "{name}");
            assert!(!name.contains("p50") && !name.contains("p95") && !name.contains("percentile"), "{name}");
        }
        assert_eq!(metrics["virtual_seconds"], json!(10.0));
        assert_eq!(metrics["step_batches"], json!(10));
        assert_eq!(metrics["instances_last"], json!(500));
        assert_eq!(metrics["physics_frames"], json!(100));
        for name in report["estimated"].as_array().expect("estimated") {
            assert!(metrics.contains_key(name.as_str().expect("a metric name")), "{name}");
        }
        let scripts = report["scripts"].as_array().expect("scripts");
        assert!(report.get("scripts_unavailable").is_none());
        assert!(scripts.len() <= 10);
        let mut sites: Vec<&str> = scripts.iter().map(|row| row["site"].as_str().expect("a site")).collect();
        sites.sort_unstable();
        sites.dedup();
        assert_eq!(sites.len(), scripts.len(), "a site is listed once");
        let notes = report["not_measured"].as_array().expect("not_measured");
        assert!(!notes.is_empty() && notes.len() <= MAX_NOTES);
        assert_eq!(report["trends"]["suspects"][0]["key"], json!("Workspace.Leaky"));
    }

    #[test]
    fn what_is_switched_off_is_neither_read_nor_reported() {
        let _gate = gate();
        let fake = Fake::growing();
        let mut session = Session::start(Options { scripts: false, memory: false, physics: false, ..Options::default() }, 2, &[], &fake);
        assert!(!profiler::scripts_on(), "scripts: false leaves the engine's profile off");
        for _ in 0..5 {
            session.before_step();
            session.after_step(&fake, 60);
        }
        let report = session.finish(&fake);
        assert_eq!((fake.vm_reads.get(), fake.physics_reads.get()), (0, 0));
        assert!(report.get("scripts").is_none() && report.get("apis").is_none() && report.get("physics").is_none());
        let metrics = report["metrics"].as_object().unwrap();
        assert!(!metrics.keys().any(|name| name.starts_with("script_") || name.starts_with("physics_") || name.starts_with("server_") || name.starts_with("remote")));
        assert_eq!(report["estimated"], json!([]));
        assert!(report["trends"].get("suspects").is_none());
        // the instance count costs nothing to read and stays
        assert_eq!(metrics["instances_last"], json!(500));
        assert!(!report["not_measured"].as_array().unwrap().iter().any(|note| note == OTHER_CLIENTS || note == NO_PHYSICS));
    }

    #[test]
    fn an_engine_that_answers_nothing_gives_a_report_without_invented_values() {
        let _gate = gate();
        let fake = Fake::silent();
        let mut session = Session::start(Options::default(), 3, &[], &fake);
        for _ in 0..6 {
            session.before_step();
            session.after_step(&fake, 60);
        }
        assert_eq!(fake.physics_reads.get(), 1, "physics is read when the run starts and when it ends");
        let report = session.finish(&fake);
        assert_eq!(fake.physics_reads.get(), 2);
        assert_eq!(report["schema"], json!(1));
        assert_eq!(report["frames"], json!(360));
        let metrics = report["metrics"].as_object().unwrap();
        for name in ["server_heap_bytes_last", "client_tasks_last", "instances_last", "physics_ms", "physics_awake_parts_last"] {
            assert!(!metrics.contains_key(name), "{name}");
        }
        assert_eq!(report["trends"]["series"], json!({}));
        assert_eq!(report["trends"]["suspects"], json!([]));
        let notes = report["not_measured"].as_array().unwrap();
        for expected in [SERVER_UNREAD, CLIENT_UNREAD, NO_PHYSICS, OTHER_CLIENTS] {
            assert!(notes.iter().any(|note| note == expected), "{expected}");
        }
    }

    #[test]
    fn a_run_without_a_frame_still_reports() {
        let _gate = gate();
        let fake = Fake::growing();
        let report = Session::start(Options::default(), 1, &[], &fake).finish(&fake);
        assert_eq!(report["frames"], json!(0));
        let metrics = report["metrics"].as_object().unwrap();
        assert!(!metrics.contains_key("step_wall_avg_ms") && !metrics.contains_key("script_wall_avg_ms"));
        assert_eq!(report["trends"]["frames"], json!([0]));
        assert_eq!(report["trends"]["series"]["server_heap_bytes"]["trend"], json!("inconclusive"));
    }

    #[test]
    fn a_session_that_ends_just_after_a_read_still_sees_the_rise() {
        let _gate = gate();
        // Leaky holds 10, 20, 30 and 40 connections, and 40 again at the read that ends the run
        let fake = Fake::new(|_, read| Ok(vm_json(1000, 2, &[("Workspace.Leaky", 10 * (read as u64 + 1).min(4)), ("Workspace.Calm", 3)])), |_| Err("no physics".into()), Some(500));
        let mut session = Session::start(Options::default(), 1, &[], &fake);
        for frames in [90, 60, 60, 60, 6] {
            session.before_step();
            session.after_step(&fake, frames);
        }
        let report = session.finish(&fake);
        assert_eq!(report["trends"]["frames"], json!([90, 150, 210, 270, 276]));
        assert_eq!(report["trends"]["series"]["server_connections"]["values"], json!([13, 23, 33, 43, 43]));
        assert_eq!(report["trends"]["series"]["server_connections"]["trend"], json!("rising"));
        let list = report["trends"]["suspects"].as_array().unwrap();
        assert!(list.iter().any(|suspect| suspect["vm"] == "server" && suspect["key"] == "Workspace.Leaky" && suspect["values"] == json!([10, 20, 30, 40, 40])));
        assert_eq!(report["trends"]["series"]["instances"]["trend"], json!("steady"));
    }

    #[test]
    fn a_session_whose_last_step_is_long_does_not_place_the_rise() {
        let _gate = gate();
        // Leaky holds 10 more connections at each read, and the last read comes after one long step
        let fake = Fake::new(|_, read| Ok(vm_json(1000, 2, &[("Workspace.Leaky", 10 * (read as u64 + 1)), ("Workspace.Calm", 3)])), |_| Err("no physics".into()), Some(500));
        let mut session = Session::start(Options::default(), 1, &[], &fake);
        for frames in [60, 60, 60, 60, 1760] {
            session.before_step();
            session.after_step(&fake, frames);
        }
        let report = session.finish(&fake);
        assert_eq!(report["trends"]["frames"], json!([60, 120, 180, 240, 2000]));
        assert_eq!(report["trends"]["series"]["server_connections"]["values"], json!([13, 23, 33, 43, 53]));
        assert_eq!(report["trends"]["series"]["server_connections"]["trend"], json!("inconclusive"));
        assert_eq!(report["trends"]["suspects"], json!([]));
        assert_eq!(report["trends"]["series"]["instances"]["trend"], json!("steady"));
    }

    #[test]
    fn a_session_without_scripts_still_keeps_its_own_luau_out_of_the_suspects() {
        let _gate = gate();
        let fake = Fake::new(|_, read| Ok(crowded_json(10 * (read as u64 + 1))), |_| Err("no physics".into()), None);
        let mut session = Session::start(Options { scripts: false, ..Options::default() }, 1, &["step", "play_test"], &fake);
        for _ in 0..6 {
            session.before_step();
            session.after_step(&fake, 60);
        }
        let report = session.finish(&fake);
        let mut pairs: Vec<(&str, &str)> =
            report["trends"]["suspects"].as_array().unwrap().iter().filter(|suspect| suspect["vm"] == "server").map(|suspect| (suspect["what"].as_str().unwrap(), suspect["key"].as_str().unwrap())).collect();
        pairs.sort_unstable();
        assert_eq!(pairs, [("connections_by_script", "Workspace.step"), ("connections_by_signal", "play_test"), ("tasks_by_script", "Workspace.play_test")]);
        // the totals stay the VM's: the run's own tasks and connections are in them
        let metrics = report["metrics"].as_object().unwrap();
        assert_eq!(metrics["server_tasks_last"], json!(120));
        assert_eq!(metrics["server_connections_last"], json!(180));
    }

    // --- the engine's process-wide profile ---

    // longer than the instant between the two clock reads of `Claim::close`
    const APART: std::time::Duration = std::time::Duration::from_millis(50);

    // absent, not zero: no list and no aggregate of the script profile
    fn assert_no_script_data(report: &Value) {
        for key in ["scripts", "apis", "created", "remotes"] {
            assert!(report.get(key).is_none(), "{key}");
        }
        for name in report["metrics"].as_object().unwrap().keys() {
            assert!(!["script_", "harness_", "api_", "instance_new", "remote"].iter().any(|start| name.starts_with(*start)), "{name}");
        }
        assert_eq!(report["estimated"], json!([]));
    }

    fn noted(report: &Value, text: &str) -> bool {
        report["not_measured"].as_array().unwrap().iter().any(|note| note == text)
    }

    #[test]
    fn a_dropped_session_switches_the_profile_off_and_frees_it() {
        let _gate = gate();
        let quiet = Fake::silent();
        {
            let session = Session::start(Options::default(), 1, &[], &quiet);
            assert!(session.claim.as_ref().is_some_and(|claim| claim.scripts.is_some()));
            assert!(profiler::scripts_on());
            // a second run of the same process reads nothing that is shared, and says so
            let other = Session::start(Options::default(), 1, &[], &quiet);
            assert!(other.claim.is_none());
            assert!(other.notes.iter().any(|note| note == BUSY));
            let report = other.finish(&Fake::growing());
            assert!(report.get("scripts").is_none());
            assert!(!report["metrics"].as_object().unwrap().contains_key("engine_step_ms"));
            assert!(report["trends"].get("step_avg_ms").is_none());
            assert!(profiler::scripts_on(), "the first session still owns the profile");
        }
        assert!(!profiler::scripts_on());
        assert!(!CLAIMED.load(Ordering::Acquire));
        // the next device of the same process starts clean
        let next = Session::start(Options::default(), 1, &[], &quiet);
        assert!(next.claim.as_ref().is_some_and(|claim| claim.scripts.is_some()));
        drop(next);
        assert!(!profiler::scripts_on());
    }

    #[test]
    fn a_profile_held_by_another_run_gives_no_script_numbers() {
        let _gate = gate();
        let quiet = Fake::silent();
        let holder = Session::start(Options::default(), 1, &[], &quiet);
        let fake = Fake::growing();
        let mut other = Session::start(Options::default(), 1, &[], &fake);
        for _ in 0..4 {
            other.before_step();
            other.after_step(&fake, 60);
        }
        let report = other.finish(&fake);
        assert_no_script_data(&report);
        assert_eq!(report["scripts_unavailable"], json!("busy"));
        assert!(noted(&report, BUSY));
        let metrics = report["metrics"].as_object().unwrap();
        // the step phases are the holder's too
        assert!(!metrics.contains_key("engine_steps") && !metrics.contains_key("engine_step_ms"));
        // what does not come from the shared profile is still measured
        assert_eq!(metrics["instances_last"], json!(500));
        assert!(metrics.contains_key("server_heap_bytes_last") && metrics.contains_key("step_wall_ms"));
        drop(holder);
        assert!(!CLAIMED.load(Ordering::Acquire));
    }

    #[test]
    fn a_profile_switched_off_during_the_run_gives_no_script_numbers() {
        let _gate = gate();
        let quiet = Fake::silent();
        let session = Session::start(Options::default(), 1, &[], &quiet);
        // another reader drops the profile, and its totals with it
        profiler::set_scripts(false);
        let report = session.finish(&quiet);
        assert_no_script_data(&report);
        assert_eq!(report["scripts_unavailable"], json!("interrupted"));
        assert!(noted(&report, INTERRUPTED));
        assert!(!profiler::scripts_on());
        assert!(!CLAIMED.load(Ordering::Acquire));
    }

    #[test]
    fn a_window_shorter_than_the_claim_is_somebody_elses() {
        let window = |seconds| ScriptTimes { on: true, seconds, ..ScriptTimes::default() };
        assert!(covers(&window(2.0), 2.0));
        assert!(covers(&window(2.5), 2.0));
        assert!(!covers(&window(1.9), 2.0));
        // off: there is no window at all
        assert!(!covers(&ScriptTimes::default(), 0.0));
    }

    #[test]
    fn a_profile_another_reader_started_again_is_not_read_or_switched_off() {
        let _gate = gate();
        let quiet = Fake::silent();
        // either way the profile is on at the end, with totals that miss the start of the run
        let others: [fn(); 2] = [
            || {
                profiler::set_scripts(false);
                profiler::set_scripts(true);
            },
            || {
                let _ = profiler::take_scripts();
            },
        ];
        for other in others {
            let session = Session::start(Options::default(), 1, &[], &quiet);
            std::thread::sleep(APART);
            other();
            let report = session.finish(&quiet);
            assert_no_script_data(&report);
            assert_eq!(report["scripts_unavailable"], json!("interrupted"));
            assert!(noted(&report, INTERRUPTED));
            assert!(profiler::scripts_on(), "what is on now is the other reader's");
            profiler::set_scripts(false);
            assert!(!CLAIMED.load(Ordering::Acquire));
        }
    }

    #[test]
    fn a_dropped_session_leaves_a_profile_that_is_no_longer_its_own() {
        let _gate = gate();
        let quiet = Fake::silent();
        let session = Session::start(Options::default(), 1, &[], &quiet);
        std::thread::sleep(APART);
        profiler::set_scripts(false);
        profiler::set_scripts(true);
        drop(session);
        assert!(profiler::scripts_on());
        profiler::set_scripts(false);
        assert!(!CLAIMED.load(Ordering::Acquire));
    }

    #[test]
    fn a_finished_session_leaves_the_profile_off() {
        let _gate = gate();
        let quiet = Fake::silent();
        let report = Session::start(Options::default(), 1, &[], &quiet).finish(&quiet);
        assert!(report.get("scripts").is_some(), "the profile was read before it was switched off");
        assert!(!profiler::scripts_on());
        assert!(!CLAIMED.load(Ordering::Acquire));
    }

    #[test]
    fn a_healthy_run_has_a_script_list_and_no_marker() {
        let _gate = gate();
        let quiet = Fake::silent();
        let report = Session::start(Options::default(), 1, &[], &quiet).finish(&quiet);
        // other tests of this process may run scripts meanwhile, so the rows are not compared:
        // a_profile_with_nothing_in_it_reports_measured_zeros covers the empty list
        assert!(report["scripts"].is_array());
        assert!(report["metrics"].as_object().unwrap().contains_key("script_wall_ms"));
        assert!(report.get("scripts_unavailable").is_none());
        assert!(![BUSY, FOREIGN, INTERRUPTED].iter().any(|text| noted(&report, text)));
    }

    #[test]
    fn a_profile_someone_else_switched_on_is_left_alone() {
        let _gate = gate();
        profiler::set_scripts(true);
        let quiet = Fake::silent();
        let session = Session::start(Options::default(), 1, &[], &quiet);
        assert!(session.claim.as_ref().is_some_and(|claim| claim.scripts.is_none()));
        let report = session.finish(&quiet);
        assert_no_script_data(&report);
        assert_eq!(report["scripts_unavailable"], json!("foreign"));
        assert!(noted(&report, FOREIGN));
        // the step phases are not the other reader's, so they are still measured
        assert!(report["metrics"].as_object().unwrap().contains_key("engine_steps"));
        assert!(profiler::scripts_on(), "it was not this session's to switch off");
        profiler::set_scripts(false);
        assert!(!CLAIMED.load(Ordering::Acquire));
    }

    #[test]
    fn a_run_without_scripts_never_has_the_marker() {
        let _gate = gate();
        let quiet = Fake::silent();
        let plain = || Options { scripts: false, ..Options::default() };
        let report = Session::start(plain(), 1, &[], &quiet).finish(&quiet);
        assert_no_script_data(&report);
        assert!(report.get("scripts_unavailable").is_none());
        assert!(![BUSY, FOREIGN, INTERRUPTED].iter().any(|text| noted(&report, text)));

        // while another run holds the claim: the step phases are missing, the script data was not asked for
        let holder = Session::start(Options::default(), 1, &[], &quiet);
        let report = Session::start(plain(), 1, &[], &quiet).finish(&quiet);
        assert_no_script_data(&report);
        assert!(report.get("scripts_unavailable").is_none());
        assert!(noted(&report, BUSY));
        assert!(profiler::scripts_on(), "the holder's profile was not touched");
        drop(holder);

        // with a profile somebody else switched on
        profiler::set_scripts(true);
        let report = Session::start(plain(), 1, &[], &quiet).finish(&quiet);
        assert_no_script_data(&report);
        assert!(report.get("scripts_unavailable").is_none());
        assert!(!noted(&report, FOREIGN));
        assert!(profiler::scripts_on(), "it was not this session's to switch off");
        profiler::set_scripts(false);
        assert!(!CLAIMED.load(Ordering::Acquire));
    }
}
