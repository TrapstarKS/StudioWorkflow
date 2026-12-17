//! Isolated Play: a server and 1 to 8 clients, each in an engine with a document of its own.
//!
//! The server world is the authority. It has every player, and each player's client VM there runs only
//! `bridge.luau`, as that player's end of the network: the engine itself names the sender of a remote.
//! A client world runs that player's game scripts, and its server VM runs the other end. Between the
//! two there is only `Transit`, so nothing crosses except the changes `feed` allows that client to
//! see and the arguments of remotes.
//!
//! Every world steps one frame at a time, on stepped time:
//! server, server to clients, clients, clients to server.

mod feed;
mod mailbox;
mod replica;
mod request;
mod scripts;
mod spent;
mod transport;
mod world;

use super::{FRAME, Player, SETTLE, STEP_TIMEOUT, WARM_UP, clip, plain, player_env, round, touched_gaps};
use crate::engine::{self, Finished};
use feed::{Change, Feed, View};
use kiu_core::{Doc, Ref, Variant, io};
use mailbox::{Letter, Ports};
use replica::Replica;
use request::{Request, Step};
use scripts::Sources;
use serde_json::{Map, Value, json};
use spent::{MAX_DESTROYED, Spent};
use std::collections::{HashSet, VecDeque};
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};
use transport::{SERVER, Transit};
use world::World;

// of a whole run, from reading the place to the report: a host gives the process 120
const REAL_SECONDS: f64 = 100.0;
// of those, kept to stop the worlds
const CLOSING_SECONDS: f64 = 10.0;
const VALUE_CHARACTERS: usize = 2000;

const NOT_COVERED: &[&str] = &[
    "every world simulates physics and the server's result wins: a client does not own its character's physics, and there are no click, key or touch steps",
    "streaming, players joining or leaving during the run, and Terrain edited at run time",
    "UnreliableRemoteEvent arrives in order and is never lost",
    "a remote event that arrives before its handler is connected is lost; Roblox keeps it in a queue",
    "with deferred signals, a remote fired in the frame that created it can be lost",
];

/// Whether a request asks for isolated Play, rightly or not.
pub fn wanted(request: &Value) -> bool {
    request.get(request::KEY).is_some() || request.get("replication").is_some()
}

/// Keeps the asset stores on this machine: they do not use the game's transport. Call it before any
/// engine code runs.
///
/// # Safety
/// As `std::env::set_var`: no other thread may be using the environment.
pub unsafe fn go_offline() {
    // a closed port; `try_from_env` in ureq takes ALL_PROXY before any other variable
    unsafe {
        std::env::set_var("ALL_PROXY", "http://127.0.0.1:0");
        std::env::remove_var("NO_PROXY");
        std::env::remove_var("no_proxy");
        // Match the isolated host even for direct runs. Local Studio resources can change client startup.
        #[cfg(windows)]
        if let Some(scratch) = std::env::var_os("KIUSTUDIO_SUPPORT_DIR") {
            std::env::set_var("LOCALAPPDATA", scratch);
            std::env::remove_var("KIUSTUDIO_STUDIO_DIR");
        }
    }
    kiu_mesh::use_account_cache(0);
}

/// Runs a request that is `wanted`. Validation comes before the place is read. `temp` is a folder of
/// this run only; the place is never written.
pub fn run(request: &Value, temp: &Path) -> Result<Value, String> {
    if request.get(request::KEY).is_none() {
        return Err("replication is only accepted inside replication_v1, with file and steps; an ordinary Play shares one DataModel between its players".into());
    }
    let budget = Budget::new();
    let request = Request::parse(request)?;
    engine::set_network(false);
    let dom = io::load_place(&request.file).map_err(|error| format!("cannot read {}: {error:#}", request.file.display()))?;
    simulate(&request, Doc::new(dom), &temp.join("data"), budget, Sources::default())
}

fn simulate(request: &Request, mut doc: Doc, data: &Path, budget: Budget, sources: Sources) -> Result<Value, String> {
    doc.record_history = false;
    if let Some(http) = doc.service("HttpService") {
        doc.set_prop(http, "HttpEnabled", Some(Variant::Bool(false)));
    }
    let mut session = Session::start(request, doc, data, budget, sources).map_err(|stop| stop.text())?;
    let mut steps = Vec::new();
    let mut failed = None;
    let mut stop = session.pass(frames(WARM_UP)).err();
    for (index, step) in request.steps.iter().enumerate() {
        if stop.is_some() || failed.is_some() {
            break;
        }
        let (entry, end) = session.step(index + 1, step);
        if entry["ok"] != true {
            failed = Some(index + 1);
        }
        steps.push(entry);
        stop = end;
    }
    Ok(session.finish(request, steps, failed, stop))
}

fn frames(seconds: f64) -> u64 {
    (seconds / FRAME).round().max(1.0) as u64
}

enum Clock {
    Real(Instant),
    // a test's own time
    #[cfg(test)]
    At(Duration),
}

/// The real time of one run. Nothing restarts it: not a world, a step or a wait.
struct Budget {
    clock: Clock,
    all: Duration,
    closing: Duration,
}

impl Budget {
    fn new() -> Budget {
        Budget { clock: Clock::Real(Instant::now()), all: Duration::from_secs_f64(REAL_SECONDS), closing: Duration::from_secs_f64(CLOSING_SECONDS) }
    }

    fn spent(&self) -> Duration {
        match self.clock {
            Clock::Real(started) => started.elapsed(),
            #[cfg(test)]
            Clock::At(spent) => spent,
        }
    }

    /// What is left for everything before the end of Play.
    fn left(&self) -> Duration {
        self.all.saturating_sub(self.closing).saturating_sub(self.spent())
    }

    /// What is left to stop the worlds, all of them together.
    fn closing(&self) -> Duration {
        self.all.saturating_sub(self.spent())
    }
}

enum Stop {
    // what the run was waiting for, when it was for a world
    Budget(Option<String>),
    Log,
    Kicked(String),
    // a world or the link between two of them cannot go on
    Fault(String),
}

impl From<String> for Stop {
    fn from(text: String) -> Stop {
        Stop::Fault(text)
    }
}

impl Stop {
    fn text(&self) -> String {
        match self {
            Stop::Budget(None) => format!("real-time budget ({REAL_SECONDS} s)"),
            Stop::Budget(Some(what)) => format!("real-time budget ({REAL_SECONDS} s), waiting for {what}"),
            Stop::Log => "lost output or replies".into(),
            Stop::Kicked(text) | Stop::Fault(text) => text.clone(),
        }
    }
}

enum Cargo {
    Changes(Arc<Vec<Change>>),
    Letter(Letter),
}

struct Link {
    // of this client's VM in the server world
    near: Ports,
    // of the server VM in this client's world
    far: Ports,
    replica: Replica,
}

#[derive(Default)]
struct Counts {
    // batches of changes applied in a client, and those still in the queue
    changes: u64,
    changes_pending: u64,
    // remote messages handed to the other side, answers included
    remotes: u64,
    // messages whose remote the other side does not have
    dropped: u64,
    // Taken from a mailbox or from the queue, and not known to have got through. Both are 0 between
    // two frames: what is left in them is what a failure interrupted. Not what is still in a mailbox.
    undelivered: u64,
    changes_undelivered: u64,
}

struct Session {
    // 0 is the server
    worlds: Vec<World>,
    links: Vec<Link>,
    players: Vec<Player>,
    feed: Feed,
    sources: Sources,
    transit: Transit<Cargo>,
    spent: Spent,
    frame: u64,
    budget: Budget,
    counts: Counts,
}

// The clients share one copy of a batch, so it takes the queue's room once. The first message has all
// of its bytes: the rest leave in the same `drain`, because they have the same frame and latency.
// What one client can see of a batch is never more than the batch, so the limits hold for each route.
fn share(transit: &mut Transit<Cargo>, pending: &mut u64, frame: u64, clients: usize, batch: Vec<Change>) -> Result<(), String> {
    let batch = Arc::new(batch);
    let mut bytes: usize = batch.iter().map(|change| change.bytes).sum();
    for client in (1..=clients).filter(|client| batch.iter().any(|change| change.audience.includes(*client))) {
        transit.send(frame, SERVER, client, std::mem::take(&mut bytes), Cargo::Changes(batch.clone()))?;
        *pending += 1;
    }
    Ok(())
}

fn in_tree(doc: &Doc, r: Ref) -> Ref {
    if doc.is_in_tree(r) { r } else { Ref::none() }
}

// The engine names the player of a VM as the sender, and the report names it as the actor of a step.
// So every VM has to say itself that it plays as the client this run numbered.
fn identify(doc: &Doc, vm: &str, says: Ref, player: Ref, who: &Player) -> Result<(), String> {
    if says == player && doc.get_prop(player, "UserId") == Some(Variant::Int64(who.user_id)) {
        return Ok(());
    }
    Err(format!("{vm} does not play as {} ({})", who.name, who.user_id))
}

// Pairs the player that a client's engine made with the server's. What that engine copied into it
// goes away: the server's copies come with `join`.
fn meet(replica: &mut Replica, server: &Doc, client: &mut Doc, player: Ref, own: Ref) {
    replica.alias(player, own);
    for class in ["PlayerGui", "Backpack", "StarterGear", "PlayerScripts"] {
        let Some(container) = client.find_child_of_class(own, class) else { continue };
        if class != "PlayerScripts" {
            for child in client.children_of(container).to_vec() {
                client.destroy(child);
            }
        }
        if let Some(original) = server.find_child_of_class(player, class) {
            replica.alias(original, container);
        }
    }
}

impl Session {
    fn start(request: &Request, mut doc: Doc, data: &Path, budget: Budget, mut sources: Sources) -> Result<Session, Stop> {
        let transit = Transit::new(request.clients, request.latency)?;
        let players: Vec<Player> = (1..=request.clients).map(|number| Player { name: format!("Player{number}"), user_id: -(number as i64) }).collect();
        let root = doc.root();
        for class in feed::SHARED {
            if doc.service(class).is_none() {
                doc.create(class, root);
            }
        }
        let (bridge, hidden) = sources.prepare(&mut doc)?;

        let server = World::start(SERVER, doc, &players, data, &budget)?;
        let near = (1..=request.clients).map(|client| server.ports(client, &budget)).collect::<Result<Vec<_>, _>>()?;
        let (feed, view, join, joined, autoload) = {
            let mut model = server.shared.model.write();
            let doc = model.active_mut();
            let service = doc.service("Players").ok_or_else(|| "the server world has no Players".to_string())?;
            let joined: Vec<Ref> = doc.children_of(service).iter().copied().filter(|r| doc.is_a(*r, "Player")).collect();
            if joined.len() != players.len() {
                return Err(format!("the server world has {} players instead of {}", joined.len(), players.len()).into());
            }
            for (index, who) in players.iter().enumerate() {
                identify(doc, &format!("VM {} of the server world", index + 1), near[index].player, joined[index], who)?;
            }
            // Each player already has its copy.
            doc.destroy(bridge);
            let mut feed = Feed::new(hidden, joined.clone());
            let view = feed.view(doc, &mut sources)?;
            let join = feed.join(doc, &sources);
            let autoload = doc.get_prop(service, "CharacterAutoLoads");
            doc.bridge_events.clear();
            doc.record_bridge = true;
            (feed, view, join, joined, autoload)
        };

        let mut session = Session { worlds: vec![server], links: Vec::new(), players, feed, sources, transit, spent: Spent::default(), frame: 0, budget, counts: Counts::default() };
        for (index, near) in near.into_iter().enumerate() {
            session.connect(index + 1, near, joined[index], &view, &join, autoload.clone(), data)?;
        }
        let serials: HashSet<u64> = session.worlds.iter().map(World::serial).collect();
        if serials.len() != request.clients + 1 {
            return Err("two worlds share one document; nothing of this run would prove isolation".to_string().into());
        }
        Ok(session)
    }

    // Starts one client's world and brings it to the server's state before any of its scripts run.
    #[allow(clippy::too_many_arguments)]
    fn connect(&mut self, client: usize, near: Ports, player: Ref, view: &View, join: &[Change], autoload: Option<Variant>, data: &Path) -> Result<(), Stop> {
        let mut doc = Doc::new(io::clone_dom(&view.dom));
        doc.record_history = false;
        let mut world = World::start(client, doc, std::slice::from_ref(&self.players[client - 1]), data, &self.budget)?;
        world.link(client, &self.sources.bridge, &self.budget)?;
        let far = world.ports(client, &self.budget)?;
        let local = world.local_player(&self.budget)?;
        let mut replica = Replica::new(client, view.unresolved.clone());
        {
            let server = self.worlds[SERVER].shared.model.read();
            let mut model = world.shared.model.write();
            let doc = model.active_mut();
            let own = doc.service("Players").and_then(|players| doc.find_child_of_class(players, "Player")).ok_or_else(|| "a client world has no player".to_string())?;
            for says in [far.player, local] {
                identify(doc, &format!("the {} world", world::name(client)), says, own, &self.players[client - 1])?;
            }
            meet(&mut replica, server.active(), doc, player, own);
            replica.apply(doc, join);
            for (owner, character) in replica.ready_characters(doc) {
                mailbox::put(doc, far.inbox, Letter::character(owner, character));
            }
            if let Some(players) = doc.service("Players") {
                doc.set_prop(players, "CharacterAutoLoads", autoload);
            }
            self.sources.release(doc);
        }
        // Assigns the characters first: a LocalScript in one only runs for its own player.
        world.drain(client, VecDeque::new(), &self.players, 0.0, &self.budget)?;
        self.worlds.push(world);
        self.links.push(Link { near, far, replica });
        Ok(())
    }

    fn now(&self) -> f64 {
        self.frame as f64 * FRAME
    }

    fn errors(&self) -> usize {
        self.worlds.iter().map(|world| world.log.problems.errors).sum()
    }

    fn advance(&mut self) -> Result<(), Stop> {
        if self.budget.left().is_zero() {
            return Err(Stop::Budget(None));
        }
        self.frame += 1;
        self.worlds[SERVER].step();
        self.worlds[SERVER].stepped(&self.budget)?;
        // Nothing leaves a world once its link failed, not even what it posted before that.
        self.hear()?;
        self.publish()?;
        self.exchange()?;
        self.step_clients()?;
        self.hear()?;
        self.gather()?;
        // At latency 0 the server hears this frame's calls now. Its answers leave in the next one.
        self.exchange()?;
        self.listen()
    }

    fn pass(&mut self, frames: u64) -> Result<(), Stop> {
        for _ in 0..frames {
            self.advance()?;
        }
        Ok(())
    }

    // Worlds share nothing while they step, so the order in which they finish cannot matter.
    fn step_clients(&self) -> Result<(), Stop> {
        let clients = &self.worlds[1..];
        for world in clients {
            world.step();
        }
        // every one of them is waited for, so that a failure leaves the others between two frames
        let results: Vec<Result<(), Stop>> = clients.iter().map(|world| world.stepped(&self.budget)).collect();
        results.into_iter().collect()
    }

    fn send(&mut self, letters: Vec<(usize, usize, Letter)>) -> Result<(), Stop> {
        for (from, to, letter) in letters {
            if letter.kind.needs_remote() && letter.remote.is_none() {
                self.counts.dropped += 1;
            } else {
                self.transit.send(self.frame, from, to, letter.bytes(), Cargo::Letter(letter))?;
            }
            self.counts.undelivered -= 1;
        }
        Ok(())
    }

    // server to clients: what changed, then the remotes fired since
    fn publish(&mut self) -> Result<(), Stop> {
        let shared = self.worlds[SERVER].shared.clone();
        let mut letters = Vec::new();
        let changes = {
            let mut model = shared.model.write();
            let doc = model.active_mut();
            let events = std::mem::take(&mut doc.bridge_events);
            let changes = self.feed.collect(doc, events, &self.sources);
            self.spent.sweep(doc, self.frame, MAX_DESTROYED)?;
            doc.record_bridge = false;
            for (index, link) in self.links.iter().enumerate() {
                let client = index + 1;
                let (taken, messages) = mailbox::take(doc, link.near.outbox)?;
                for message in messages {
                    self.spent.add(doc, message);
                }
                self.counts.undelivered += taken.len() as u64;
                for letter in taken {
                    letters.push((SERVER, client, letter.map(|r| if self.feed.visible(doc, r, client) { r } else { Ref::none() })));
                }
            }
            doc.record_bridge = true;
            changes
        };
        for batch in feed::batches(changes) {
            share(&mut self.transit, &mut self.counts.changes_pending, self.frame, self.links.len(), batch)?;
        }
        self.send(letters)
    }

    // clients to server: remotes only
    fn gather(&mut self) -> Result<(), Stop> {
        for client in 1..=self.links.len() {
            let shared = self.worlds[client].shared.clone();
            let letters: Vec<(usize, usize, Letter)> = {
                let mut model = shared.model.write();
                let doc = model.active_mut();
                let link = &self.links[client - 1];
                let (taken, _) = mailbox::take(doc, link.far.outbox)?;
                taken.into_iter().map(|letter| (client, SERVER, letter.map(|r| link.replica.server(in_tree(doc, r))))).collect()
            };
            self.counts.undelivered += letters.len() as u64;
            self.send(letters)?;
        }
        Ok(())
    }

    fn exchange(&mut self) -> Result<(), Stop> {
        let mut outbound: Vec<Vec<Cargo>> = self.links.iter().map(|_| Vec::new()).collect();
        let mut inbound: Vec<Vec<Letter>> = self.links.iter().map(|_| Vec::new()).collect();
        let due = self.transit.drain(self.frame)?;
        let changes = due.iter().filter(|(_, _, cargo)| matches!(cargo, Cargo::Changes(_))).count() as u64;
        self.counts.changes_pending -= changes;
        self.counts.changes_undelivered += changes;
        self.counts.undelivered += due.len() as u64 - changes;
        for (from, to, cargo) in due {
            match cargo {
                cargo if to != SERVER => outbound[to - 1].push(cargo),
                Cargo::Letter(letter) => inbound[from - 1].push(letter),
                Cargo::Changes(_) => return Err(format!("client {from} tried to change the server's document").into()),
            }
        }
        for (index, cargo) in outbound.into_iter().enumerate() {
            self.deliver(index + 1, cargo)?;
        }
        for (index, letters) in inbound.into_iter().enumerate() {
            self.arrive(index + 1, letters)?;
        }
        Ok(())
    }

    // Changes count once the client's document has them, and messages once its VM says that it handled
    // all of the ones it got.
    fn deliver(&mut self, client: usize, cargo: Vec<Cargo>) -> Result<(), Stop> {
        if cargo.is_empty() {
            return Ok(());
        }
        let now = self.now();
        let shared = self.worlds[client].shared.clone();
        let mut letters = Vec::new();
        let (mut messages, mut failures, mut remotes) = (Vec::new(), VecDeque::new(), 0);
        {
            let mut model = shared.model.write();
            let doc = model.active_mut();
            let link = &mut self.links[client - 1];
            for item in cargo {
                match item {
                    Cargo::Changes(batch) => {
                        link.replica.apply(doc, &batch);
                        self.counts.changes += 1;
                        self.counts.changes_undelivered -= 1;
                    }
                    Cargo::Letter(letter) => letters.push(letter),
                }
            }
            for (owner, character) in link.replica.ready_characters(doc) {
                messages.push(mailbox::put(doc, link.far.inbox, Letter::character(owner, character)));
            }
            for letter in letters {
                let letter = letter.map(|r| in_tree(doc, link.replica.local(r)));
                if letter.kind.needs_remote() && letter.remote.is_none() {
                    self.counts.dropped += 1;
                    self.counts.undelivered -= 1;
                    continue;
                }
                failures.extend(letter.failure());
                messages.push(mailbox::put(doc, link.far.inbox, letter));
                remotes += 1;
            }
        }
        if messages.is_empty() {
            return Ok(());
        }
        self.worlds[client].drain(client, failures, &self.players, now, &self.budget)?;
        mailbox::empty(shared.model.write().active_mut(), &messages);
        self.counts.remotes += remotes;
        self.counts.undelivered -= remotes;
        Ok(())
    }

    fn arrive(&mut self, client: usize, letters: Vec<Letter>) -> Result<(), Stop> {
        if letters.is_empty() {
            return Ok(());
        }
        let now = self.now();
        let shared = self.worlds[SERVER].shared.clone();
        let (mut messages, mut failures) = (Vec::new(), VecDeque::new());
        {
            let mut model = shared.model.write();
            let doc = model.active_mut();
            doc.record_bridge = false;
            for letter in letters {
                let letter = letter.map(|r| if self.feed.visible(doc, r, client) { r } else { Ref::none() });
                if letter.kind.needs_remote() && letter.remote.is_none() {
                    self.counts.dropped += 1;
                    self.counts.undelivered -= 1;
                    continue;
                }
                failures.extend(letter.failure());
                let message = mailbox::put(doc, self.links[client - 1].near.inbox, letter);
                self.spent.add(doc, message);
                messages.push(message);
            }
            doc.record_bridge = true;
        }
        if messages.is_empty() {
            return Ok(());
        }
        self.worlds[SERVER].drain(client, failures, &self.players, now, &self.budget)?;
        {
            let mut model = shared.model.write();
            let doc = model.active_mut();
            doc.record_bridge = false;
            mailbox::empty(doc, &messages);
            doc.record_bridge = true;
        }
        self.counts.remotes += messages.len() as u64;
        self.counts.undelivered -= messages.len() as u64;
        Ok(())
    }

    fn hear(&mut self) -> Result<(), Stop> {
        let now = self.now();
        // all of them, so that the report of a run that one world ended has what the others logged
        for world in &mut self.worlds {
            world.listen(&self.players, now);
        }
        for world in &self.worlds {
            world.sound()?;
        }
        Ok(())
    }

    fn listen(&mut self) -> Result<(), Stop> {
        self.hear()?;
        match self.worlds.iter().find_map(|world| world.log.kicked.first()) {
            Some(kick) => Err(Stop::Kicked(kick.text())),
            None => Ok(()),
        }
    }

    // The outer error ends the run, the inner one is the step's own.
    fn eval(&mut self, code: &str, world: usize, timeout: f64) -> Result<Result<Value, String>, Stop> {
        let wrapped = engine::wrap_with(&player_env(&self.players, world.saturating_sub(1)), code);
        let first = self.worlds[world].run(&wrapped.code, &self.budget)?;
        self.listen()?;
        let limit = self.frame + frames(timeout);
        loop {
            if let Some(line) = self.worlds[world].log.take_signal(|line| wrapped.is_marker(line)) {
                return Ok(match wrapped.finished(std::slice::from_ref(&line)) {
                    Some(Finished::Returned(value)) => Ok(value),
                    Some(Finished::Failed { message, .. }) => Err(plain(&message)),
                    None => Err("the result could not be read".into()),
                });
            }
            if let Err(message) = &first {
                return Ok(Err(plain(message)));
            }
            if self.frame >= limit {
                return Ok(Err(format!("it was still running after {timeout} s of game time")));
            }
            self.advance()?;
        }
    }

    fn step(&mut self, number: usize, step: &Step) -> (Value, Option<Stop>) {
        let errors = self.errors();
        let mut entry = Map::new();
        let mut why = None;
        let mut stop = None;
        entry.insert("i".into(), json!(number));
        match step {
            Step::Wait { asked, frames } => {
                entry.insert("wait".into(), asked.clone());
                stop = self.pass(*frames).err();
            }
            Step::Run { code, world, timeout } => {
                entry.insert("run".into(), json!(clip(code, 80)));
                // of the world that runs it, whose player `identify` checked
                let ran = self.worlds[*world].index;
                entry.insert("on".into(), json!(if ran == SERVER { "server" } else { "client" }));
                if ran != SERVER {
                    entry.insert("as".into(), json!(ran));
                }
                match self.eval(code, *world, *timeout) {
                    Ok(Ok(value)) => {
                        if !value.is_null() {
                            entry.insert("value".into(), shorten(value));
                        }
                        // for handlers and remotes to run before the next step reads them
                        stop = self.pass(frames(SETTLE)).err();
                    }
                    Ok(Err(error)) => why = Some(error),
                    Err(end) => stop = Some(end),
                }
            }
        }
        let why = why.or_else(|| stop.as_ref().map(Stop::text));
        entry.insert("ok".into(), json!(why.is_none()));
        if let Some(why) = why {
            entry.insert("why".into(), json!(clip(&why, 400)));
        }
        let new = self.errors().saturating_sub(errors);
        if new > 0 {
            entry.insert("errors".into(), json!(new));
        }
        (Value::Object(entry), stop)
    }

    fn finish(mut self, request: &Request, steps: Vec<Value>, failed: Option<usize>, mut stop: Option<Stop>) -> Value {
        if stop.is_none() {
            // What the last frame left behind was sent, not delivered.
            stop = self.publish().and_then(|_| self.gather()).err();
        }
        let real = self.budget.spent().as_secs_f64();
        for world in &self.worlds {
            world.stop();
        }
        let closed: Vec<Result<(), Stop>> = self.worlds.iter().map(|world| world.stopped(&self.budget)).collect();
        let open: Vec<String> = self.worlds.iter().zip(&closed).filter(|(_, closed)| closed.is_err()).map(|(world, _)| world::name(world.index)).collect();
        let last = self.listen();
        if stop.is_none() {
            stop = last.and(closed.into_iter().collect::<Result<(), Stop>>()).err();
        }

        let skipped = request.steps.len() - steps.len();
        let incomplete = self.worlds.iter().any(|world| world.log.incomplete());
        let ok = failed.is_none() && stop.is_none() && skipped == 0 && !incomplete;
        let stopped = match (&stop, failed) {
            (Some(stop), _) => stop.text(),
            (None, Some(number)) => format!("step {number} failed"),
            (None, None) if incomplete => "steps done (incomplete log)".into(),
            (None, None) => "steps done".into(),
        };

        let errors = self.errors();
        let mut out = Map::new();
        out.insert("ok".into(), json!(ok));
        out.insert("summary".into(), json!(format!(
            "isolated Play, server and {} client{}: {}; {} of {} steps, {errors} error{}",
            request.clients, if request.clients == 1 { "" } else { "s" }, clip(&stopped, 200),
            steps.iter().filter(|step| step["ok"] == true).count(), request.steps.len(), if errors == 1 { "" } else { "s" },
        )));
        out.insert("steps".into(), Value::Array(steps));
        if skipped > 0 {
            out.insert("steps_skipped".into(), json!(skipped));
        }
        if let Some(number) = failed {
            out.insert("failed_step".into(), json!(number));
        }
        out.insert("stopped".into(), json!(stopped));
        if incomplete {
            out.insert("log_incomplete".into(), json!(true));
        }
        out.insert("time".into(), json!({ "played": round(self.now()), "real": round(real) }));
        if !open.is_empty() {
            out.insert("not_stopped".into(), json!(open));
        }
        out.insert("replication".into(), json!({
            "version": 1, "mode": "isolated", "clients": request.clients, "latency_frames": request.latency,
            "worlds": self.worlds.len(), "frames": self.frame,
            // Remote messages only: a moving part sends changes every frame, so a queue that counts them never empties.
            "delivered": self.counts.remotes, "pending": self.transit.pending() as u64 - self.counts.changes_pending, "dropped": self.counts.dropped,
            "changes_delivered": self.counts.changes, "changes_pending": self.counts.changes_pending,
        }));
        for (key, count) in [("undelivered", self.counts.undelivered), ("changes_undelivered", self.counts.changes_undelivered)] {
            if count > 0 {
                out["replication"][key] = json!(count);
            }
        }
        self.describe(&mut out);
        out.insert("not_covered".into(), json!(NOT_COVERED));
        Value::Object(out)
    }

    // what went wrong in every world, each with the world it happened in
    fn describe(&self, out: &mut Map<String, Value>) {
        let mut kicked = Vec::new();
        let mut gaps: Vec<(String, u64)> = Vec::new();
        for world in &self.worlds {
            let place = world::name(world.index);
            for kick in &world.log.kicked {
                kicked.push(json!({ "world": place, "player": kick.name, "message": clip(&kick.message, 300), "t": round(kick.time) }));
            }
            for gap in touched_gaps(kiu_engine::gaps::snapshot(&world.shared), None) {
                let name = format!("{}.{}", gap["class"].as_str().unwrap_or("?"), gap["member"].as_str().unwrap_or("?"));
                let count = gap["count"].as_u64().unwrap_or(1);
                match gaps.iter_mut().find(|(known, _)| *known == name) {
                    Some((_, total)) => *total += count,
                    None => gaps.push((name, count)),
                }
            }
        }
        list(out, "kicked", kicked, 8);
        problems(out, self.worlds.iter().map(|world| (world::name(world.index), &world.log.problems)));
        let count = |of: fn(&World) -> usize| self.worlds.iter().map(of).sum::<usize>();
        let (assets, http) = (count(|world| world.log.assets), count(|world| world.log.refused));
        if assets > 0 {
            out.insert("assets_failed".into(), json!(assets));
        }
        if http > 0 {
            out.insert("http_off".into(), json!(http));
        }
        if !gaps.is_empty() {
            gaps.sort_by(|(a, x), (b, y)| y.cmp(x).then_with(|| a.cmp(b)));
            let top: Vec<String> = gaps.iter().take(5).map(|(name, count)| format!("{name} x{count}")).collect();
            out.insert("engine_gaps".into(), json!({ "total": gaps.len(), "top": top }));
        }
    }
}

fn list(out: &mut Map<String, Value>, key: &str, mut items: Vec<Value>, most: usize) {
    let more = items.len().saturating_sub(most);
    items.truncate(most);
    if !items.is_empty() {
        out.insert(key.into(), Value::Array(items));
    }
    if more > 0 {
        out.insert(format!("{key}_more"), json!(more));
    }
}

// An error group that is not in `errors` is in one of two counts, never in both: `errors_more` has those
// that a world kept and the list has no room for, `errors_unsampled` those that a world did not keep.
// The host takes `errors_more` only with a full list, and warnings can fill a world before its errors.
fn problems<'a>(out: &mut Map<String, Value>, worlds: impl Iterator<Item = (String, &'a engine::Problems)>) {
    let (mut errors, mut warnings, mut unsampled) = (Vec::new(), Vec::new(), Vec::new());
    for (place, problems) in worlds {
        let report = problems.report();
        let (mut groups, mut times) = (0, 0);
        for group in report["groups"].as_array().into_iter().flatten() {
            let message = group["message"].as_str().unwrap_or("");
            if group["level"] == "error" {
                groups += 1;
                times += group["count"].as_u64().unwrap_or(0);
                let mut item = json!({ "world": place, "count": group["count"], "message": clip(message, 240), "t": group["first_t"] });
                for key in ["script", "line"] {
                    if !group[key].is_null() {
                        item[key] = group[key].clone();
                    }
                }
                errors.push(item);
            } else if !engine::local_store_notice(message) {
                warnings.push(json!(format!("{place}: {}", clip(message, 200))));
            }
        }
        // `count` is in errors, as in `errors`, and always exact
        let count = (problems.errors as u64).saturating_sub(times);
        if count > 0 {
            let mut item = json!({ "world": place, "groups": problems.distinct_errors().saturating_sub(groups), "count": count });
            // some lines, errors or warnings, were too many or too long to group
            if problems.ungrouped() > 0 {
                item["groups_is_lower_bound"] = json!(true);
            }
            unsampled.push(item);
        }
    }
    list(out, "errors", errors, 12);
    if !unsampled.is_empty() {
        out.insert("errors_unsampled".into(), Value::Array(unsampled));
    }
    list(out, "warnings", warnings, 5);
}

// says how much was cut, or a partial value reads as the whole one
fn shorten(value: Value) -> Value {
    let text = match &value {
        Value::String(text) => text.clone(),
        Value::Array(_) | Value::Object(_) => value.to_string(),
        _ => return value,
    };
    let length = text.chars().count();
    if length <= VALUE_CHARACTERS {
        return value;
    }
    let kept: String = text.chars().take(VALUE_CHARACTERS).collect();
    json!(format!("{kept}… [{} more characters: return less]", length - VALUE_CHARACTERS))
}

#[cfg(test)]
mod tests;
