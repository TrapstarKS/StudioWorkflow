//! One engine with a document of its own: the server's, or one client's.

use super::super::{CHUNK_NAME, HELPER, LogMode, Player, PlayLog, clip};
use super::mailbox::{self, DRAIN, PORTS, Ports};
use super::scripts::BRIDGE;
use super::transport::SERVER;
use super::{Budget, Stop};
use kiu_core::{Doc, Model, Ref};
use kiu_engine::{Engine, PlayIdentity, PlayOptions, RunTarget, Shared};
use std::collections::VecDeque;
use std::path::Path;
use std::sync::Arc;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::time::{Duration, Instant};

// problem groups kept per world
const LIMIT: usize = 30;

pub(super) struct World {
    pub(super) index: usize,
    pub(super) shared: Arc<Shared>,
    pub(super) log: PlayLog,
    engine: Arc<Engine>,
    hands: Hands,
}

pub(super) fn name(index: usize) -> String {
    if index == SERVER { "server".into() } else { format!("client {index}") }
}

enum Order {
    Step,
    Stop,
}

enum Answer {
    Played(Result<(), String>),
    Stepped(Result<u32, String>),
    Stopped(Result<(), String>),
}

// `play_with`, `step` and `stop` wait 60, 300 and 30 s for the engine, whatever is left of the run. A
// thread makes those calls, and the run waits for its answers only as long as it can. When it gives up
// the thread stays behind, until its call returns or the process ends.
struct Hands {
    orders: Sender<Order>,
    answers: Receiver<Answer>,
}

impl Hands {
    fn start(index: usize, engine: Arc<Engine>, options: PlayOptions) -> Result<Hands, String> {
        let (orders, given) = mpsc::channel();
        let (sender, answers) = mpsc::channel();
        std::thread::Builder::new().name(format!("world-{index}")).spawn(move || {
            let mut answer = Answer::Played(engine.play_with(options));
            while sender.send(answer).is_ok() {
                answer = match given.recv() {
                    Ok(Order::Step) => Answer::Stepped(engine.step(1)),
                    Ok(Order::Stop) => Answer::Stopped(engine.stop()),
                    Err(_) => return,
                };
            }
        }).map_err(|error| format!("the {} world has no thread: {error}", name(index)))?;
        Ok(Hands { orders, answers })
    }

    // a thread that is gone shows when its answer is awaited
    fn order(&self, order: Order) {
        let _ = self.orders.send(order);
    }

    fn played(&self, index: usize, left: Duration) -> Result<(), Stop> {
        match self.answers.recv_timeout(left) {
            Ok(Answer::Played(result)) => result.map_err(|error| Stop::Fault(format!("the {} world did not start: {error}", name(index)))),
            other => Err(unanswered(index, other, "start")),
        }
    }

    fn stepped(&self, index: usize, left: Duration) -> Result<(), Stop> {
        match self.answers.recv_timeout(left) {
            Ok(Answer::Stepped(Ok(1))) => Ok(()),
            Ok(Answer::Stepped(Ok(frames))) => Err(Stop::Fault(format!("the {} world stepped {frames} frames instead of 1", name(index)))),
            Ok(Answer::Stepped(Err(error))) => Err(Stop::Fault(format!("the {} world stopped: {error}", name(index)))),
            other => Err(unanswered(index, other, "step")),
        }
    }

    fn stopped(&self, index: usize, left: Duration) -> Result<(), Stop> {
        let end = Instant::now() + left;
        loop {
            match self.answers.recv_timeout(end.saturating_duration_since(Instant::now())) {
                Ok(Answer::Stopped(result)) => return result.map_err(|error| Stop::Fault(format!("the {} world did not stop: {error}", name(index)))),
                // of a call that the run had given up
                Ok(_) => {}
                other => return Err(unanswered(index, other, "stop")),
            }
        }
    }
}

fn unanswered(index: usize, answer: Result<Answer, RecvTimeoutError>, what: &str) -> Stop {
    match answer {
        Err(RecvTimeoutError::Timeout) => Stop::Budget(Some(format!("the {} world to {what}", name(index)))),
        _ => Stop::Fault(format!("the {} world did not answer when asked to {what}", name(index))),
    }
}

impl World {
    /// Plays `doc` paused, on stepped time. The server world has every player, a client's only its own.
    pub(super) fn start(index: usize, doc: Doc, players: &[Player], data: &Path, budget: &Budget) -> Result<World, Stop> {
        if budget.left().is_zero() {
            return Err(Stop::Budget(Some(format!("the {} world to start", name(index)))));
        }
        let (first, others) = players.split_first().ok_or_else(|| "a world needs a player".to_string())?;
        let data = data.join(name(index).replace(' ', "-"));
        let shared = Shared::new(Model::new(doc, None));
        {
            let mut settings = shared.settings.lock();
            settings.data_dir = data.clone();
            settings.script_timeout = 10.0;
            settings.player_name = first.name.clone();
            settings.user_id = first.user_id;
            settings.game.shift_lock = false;
        }
        let engine = Arc::new(Engine::start(shared.clone()));
        let hands = Hands::start(index, engine.clone(), PlayOptions {
            local_data: true,
            datastore_dir: Some(data.join("datastores")),
            simulated_clock: true,
            paused: true,
            extra_players: others.iter().map(|player| PlayIdentity { user_id: player.user_id, name: player.name.clone(), display_name: player.name.clone(), avatar: None }).collect(),
            ..Default::default()
        })?;
        hands.played(index, budget.left())?;
        let mut log = PlayLog::new(LIMIT, false);
        // The other side's VM in this world is only the end of the link. In the server world the bridge is
        // a script with its name, and in a client's it runs as our own chunk.
        log.mute(if index == SERVER { "client" } else { "server" }, vec![BRIDGE.into(), format!("{HELPER}:")]);
        Ok(World { index, shared, log, engine, hands })
    }

    /// Identity of the document being played. Two worlds never share one.
    pub(super) fn serial(&self) -> u64 {
        self.shared.model.read().active().serial
    }

    /// Starts a frame, which `stepped` waits for.
    pub(super) fn step(&self) {
        self.hands.order(Order::Step);
    }

    pub(super) fn stepped(&self, budget: &Budget) -> Result<(), Stop> {
        self.hands.stepped(self.index, budget.left())
    }

    /// Starts the end of Play, which `stopped` waits for.
    pub(super) fn stop(&self) {
        self.hands.order(Order::Stop);
    }

    pub(super) fn stopped(&self, budget: &Budget) -> Result<(), Stop> {
        self.hands.stopped(self.index, budget.closing())
    }

    // The outer error is of a world that did not answer in time, the inner one of the code.
    fn ask(&self, budget: &Budget, run: impl FnOnce(&Engine, Duration) -> Result<String, String>) -> Result<Result<String, String>, Stop> {
        let late = || Stop::Budget(Some(format!("the {} world to answer", name(self.index))));
        let left = budget.left();
        if left.is_zero() {
            return Err(late());
        }
        let asked = Instant::now();
        let answer = run(self.engine.as_ref(), left);
        // The engine tells that it gave up only in its text.
        if answer.is_err() && asked.elapsed() >= left { Err(late()) } else { Ok(answer) }
    }

    /// Runs a step's code in the VM that plays for the game: the server's here, or the client's.
    pub(super) fn run(&self, code: &str, budget: &Budget) -> Result<Result<String, String>, Stop> {
        let target = if self.index == SERVER { RunTarget::Server } else { RunTarget::Client };
        self.ask(budget, |engine, left| engine.run(code, target, CHUNK_NAME, left))
    }

    /// Runs the link's code: in a player's VM of the server world, or in the server VM of a client's.
    pub(super) fn link(&self, client: usize, code: &str, budget: &Budget) -> Result<String, Stop> {
        let answer = self.ask(budget, |engine, left| {
            if self.index == SERVER { engine.run_client(client - 1, code, HELPER, left) } else { engine.run(code, RunTarget::Server, HELPER, left) }
        })?;
        answer.map_err(|error| Stop::Fault(format!("the link between the server and client {client} failed in the {} world: {error}", name(self.index))))
    }

    /// The bridge's mailboxes. It sets them in its last line, so the answer also tells that it got there.
    pub(super) fn ports(&self, client: usize, budget: &Budget) -> Result<Ports, Stop> {
        Ok(Ports::parse(&self.link(client, PORTS, budget)?)?)
    }

    /// Has the bridge handle its inbox. Ok only when it says that it got to the end, and nothing of its
    /// own failed meanwhile. `failures` are the game's errors that it hands to their callers.
    pub(super) fn drain(&mut self, client: usize, failures: VecDeque<String>, players: &[Player], now: f64, budget: &Budget) -> Result<(), Stop> {
        self.log.relay(failures);
        let answer = self.link(client, DRAIN, budget);
        self.listen(players, now);
        self.log.relay(VecDeque::new());
        // what the bridge says of itself explains more than how the engine's call ended
        self.sound()?;
        let answer = answer?;
        if mailbox::drained(&answer) {
            return Ok(());
        }
        Err(Stop::Fault(format!(
            "the link between the server and client {client} did not finish its messages in the {} world: {}", name(self.index), clip(answer.trim(), 200)
        )))
    }

    /// The player of the VM that runs this client's steps, as that VM sees it.
    pub(super) fn local_player(&self, budget: &Budget) -> Result<Ref, Stop> {
        let code = "return game:GetService(\"Players\").LocalPlayer:GetDebugId()";
        let answer = self.ask(budget, |engine, left| engine.run(code, RunTarget::Client, HELPER, left))?
            .map_err(|error| format!("the {} world has no local player: {error}", name(self.index)))?;
        Ok(mailbox::identity(answer.trim()).ok_or_else(|| format!("the {} world has no local player", name(self.index)))?)
    }

    pub(super) fn listen(&mut self, players: &[Player], now: f64) {
        self.log.drain(&self.shared, LogMode::Scripted { players, now });
    }

    /// Whether the world can go on, by what `listen` heard.
    pub(super) fn sound(&self) -> Result<(), Stop> {
        if let Some(fault) = self.log.fault() {
            return Err(Stop::Fault(format!("{fault} (in the {} world)", name(self.index))));
        }
        if self.log.interrupted() { Err(Stop::Log) } else { Ok(()) }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // a world's thread played by the test, with no engine
    fn hands() -> (Hands, Receiver<Order>, Sender<Answer>) {
        let (orders, given) = mpsc::channel();
        let (sender, answers) = mpsc::channel();
        (Hands { orders, answers }, given, sender)
    }

    fn text(result: Result<(), Stop>) -> String {
        result.err().map(|stop| stop.text()).unwrap_or_default()
    }

    #[test]
    fn a_world_that_does_not_answer_is_waited_for_only_while_the_run_has_time() {
        let (hands, _given, sender) = hands();
        assert!(matches!(hands.played(2, Duration::ZERO), Err(Stop::Budget(Some(what))) if what == "the client 2 world to start"));
        assert!(matches!(hands.stepped(SERVER, Duration::ZERO), Err(Stop::Budget(Some(what))) if what == "the server world to step"));
        assert!(matches!(hands.stopped(1, Duration::ZERO), Err(Stop::Budget(Some(what))) if what == "the client 1 world to stop"));
        // an answer that is already there needs no time
        sender.send(Answer::Stepped(Ok(1))).unwrap();
        assert!(hands.stepped(1, Duration::ZERO).is_ok());
        drop(sender);
        assert!(text(hands.stepped(1, Duration::ZERO)).contains("did not answer when asked to step"));
    }

    #[test]
    fn only_one_whole_frame_is_a_step_and_only_a_stop_is_a_stop() {
        let (hands, given, sender) = hands();
        hands.order(Order::Stop);
        assert!(matches!(given.try_recv(), Ok(Order::Stop)));
        for (answer, part) in [(Ok(0), "0 frames instead of 1"), (Ok(2), "2 frames instead of 1"), (Err("Play is not running".to_string()), "client 3 world stopped: Play is not running")] {
            sender.send(Answer::Stepped(answer)).unwrap();
            assert!(text(hands.stepped(3, Duration::ZERO)).contains(part), "{part}");
        }
        // the late answer of a step does not pass for the end of the world
        sender.send(Answer::Stepped(Ok(1))).unwrap();
        assert!(hands.stopped(3, Duration::ZERO).is_err());
        sender.send(Answer::Stepped(Ok(1))).unwrap();
        sender.send(Answer::Stopped(Ok(()))).unwrap();
        assert!(hands.stopped(3, Duration::ZERO).is_ok());
    }
}
