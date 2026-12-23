//! One private compatibility process. Replies are correlated across independent workspace writers.
use crate::worker::Reply;
use crate::Options;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

const DRAIN_GRACE: Duration = Duration::from_secs(120);

struct Flight {
    owner: PathBuf,
    deadline: Instant,
    busy: bool,
    reply: mpsc::Sender<Reply>,
}

#[derive(Default)]
struct Pending {
    closed: bool,
    replies: HashMap<u64, Flight>,
}

impl Pending {
    fn blocked(&self, root: &Path, action: &str, now: Instant) -> bool {
        if action == "close" || root.as_os_str().is_empty() {
            return false;
        }
        self.replies.values().any(|f| {
            f.owner == root && (f.deadline <= now || (action == "busy" && f.busy))
        })
    }

    fn stuck(&self, now: Instant) -> bool {
        self.replies.values().any(|f| now.saturating_duration_since(f.deadline) >= DRAIN_GRACE)
    }

    fn can_abort(&self, id: u64, action: &str) -> bool {
        // A timed-out caller can still have a transaction in Python until its reply arrives.
        let Some(flight) = self.replies.get(&id) else { return false };
        // Studio broker calls have no workspace identity. Treat each as a separate owner.
        action != "close" && self.replies.iter().all(|(other, f)| {
            *other == id || (!flight.owner.as_os_str().is_empty() && flight.owner == f.owner)
        })
    }
}

type Replies = Arc<Mutex<Pending>>;

struct Helper {
    child: Child,
    requests: Option<mpsc::SyncSender<Vec<u8>>>,
    pending: Replies,
    roots: HashSet<PathBuf>,
    last: Instant,
    next: u64,
}

/// The clock ends the wait, not a count of pauses: macOS can stretch a short pause to more than twice its length.
fn exited(child: &mut Child, limit: Duration, pause: Duration) -> bool {
    let start = Instant::now();
    loop {
        if matches!(child.try_wait(), Ok(Some(_))) {
            return true;
        }
        let left = limit.saturating_sub(start.elapsed());
        if left.is_zero() {
            return false;
        }
        std::thread::sleep(pause.min(left));
    }
}

impl Drop for Helper {
    fn drop(&mut self) {
        self.requests.take();
        // Closing stdin is also the shutdown signal for maintenance and StudioMCP.
        if exited(&mut self.child, Duration::from_secs(5), Duration::from_millis(50)) {
            return;
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl Helper {
    fn start(opts: &Options) -> io::Result<Self> {
        Self::spawn(opts, include_bytes!("compat.py"))
    }

    fn spawn(opts: &Options, script: &'static [u8]) -> io::Result<Self> {
        let mut cmd = Command::new(&opts.python);
        cmd.args(["-I", "-u", "-c", "import sys;exec(sys.stdin.buffer.read(int(sys.argv[1])))"])
            .arg(script.len().to_string())
            .arg(&opts.package)
            .arg(if opts.recovery { "1" } else { "0" })
            .current_dir(&opts.package)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x08000000);
        }
        let mut child = cmd.spawn()?;
        let mut input = child.stdin.take().expect("piped stdin");
        let mut output = BufReader::new(child.stdout.take().expect("piped stdout"));
        let (tx, rx) = mpsc::sync_channel::<Vec<u8>>(64);
        let pending = Replies::default();
        let replies = pending.clone();
        std::thread::spawn(move || {
            if input.write_all(script).is_ok() {
                for packet in rx {
                    if input.write_all(&packet).and_then(|_| input.flush()).is_err() {
                        break;
                    }
                }
            }
        });
        std::thread::spawn(move || {
            let mut line = String::new();
            while let Ok(1..) = output.read_line(&mut line) {
                let Ok(mut response) = serde_json::from_str::<Value>(&line) else { break };
                let (Some(id), Some(status @ 200..=599)) =
                    (response["id"].as_u64(), response["status"].as_u64()) else { break };
                if let Some(flight) = replies.lock().unwrap().replies.remove(&id) {
                    let _ = flight.reply.send((status as u16, response["body"].take()));
                }
                line.clear();
            }
            let mut state = replies.lock().unwrap();
            state.closed = true;
            state.replies.clear();
        });
        Ok(Self {
            child, requests: Some(tx), pending, roots: HashSet::new(), last: Instant::now(), next: 0,
        })
    }

    fn enqueue(&mut self, root: &Path, request: &Value, limit: Duration) -> io::Result<mpsc::Receiver<Reply>> {
        let action = request["action"].as_str().unwrap_or_default();
        if self.pending.lock().unwrap().blocked(root, action, Instant::now()) {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        self.next += 1;
        self.last = Instant::now();
        let (tx, rx) = mpsc::channel();
        let mut packet = serde_json::to_vec(&json!({"root":root,"id":self.next,"request":request}))?;
        packet.push(b'\n');
        let mut state = self.pending.lock().unwrap();
        if state.closed {
            return Err(io::ErrorKind::BrokenPipe.into());
        }
        state.replies.insert(self.next, Flight {
            owner: root.to_owned(), deadline: self.last + limit, busy: action == "busy", reply: tx,
        });
        if self.requests.as_ref().unwrap().try_send(packet).is_err() {
            state.replies.remove(&self.next);
            return Err(io::ErrorKind::WouldBlock.into());
        }
        drop(state);
        if !root.as_os_str().is_empty() {
            if request["action"] == "close" {
                self.roots.remove(root);
            } else {
                self.roots.insert(root.to_owned());
            }
        }
        Ok(rx)
    }
}

#[derive(Clone)]
pub struct Pool {
    opts: Arc<Options>,
    process: Arc<Mutex<Option<Helper>>>,
    outdated: Arc<AtomicBool>,
}

impl Pool {
    pub fn new(opts: &Options) -> Self {
        Self { opts: Arc::new(opts.clone()), process: Arc::default(), outdated: Arc::default() }
    }

    pub fn outdated(&self) -> bool {
        self.outdated.load(Ordering::Acquire)
    }

    pub fn note_busy(&self, root: &Path, payload: &Value) {
        // A snapshot can still hold the workspace writer. Never wait for it here.
        if let Ok(mut state) = self.process.try_lock() {
            if let Some(helper) = state.as_mut().filter(|h| h.roots.contains(root)) {
                let _ = helper.enqueue(root, &json!({"action":"busy","payload":payload}), Duration::from_secs(15));
            }
        }
    }

    pub fn call(&self, root: &Path, request: &Value) -> io::Result<Reply> {
        let action = request["action"].as_str().unwrap_or_default();
        let timeout = Duration::from_secs(match action {
            "/snapshot/finish" => 120,
            "studio" => 135,
            "close" => 30,
            _ => 15,
        });
        let (rx, id, generation) = {
            let mut state = self.process.lock().unwrap();
            if let Some(helper) = state.as_mut() {
                if helper.child.try_wait()?.is_some() || helper.pending.lock().unwrap().closed {
                    state.take();
                }
            }
            if request["action"] == "close" && !state.as_ref().is_some_and(|h| h.roots.contains(root)) {
                return Ok((200, Value::Null));
            }
            if state.is_none() {
                *state = Some(Helper::start(&self.opts)?);
            }
            let h = state.as_mut().unwrap();
            (h.enqueue(root, request, timeout)?, h.next, h.pending.clone())
        };
        match rx.recv_timeout(timeout) {
            Ok(reply) => {
                // A supervisor started before the update can still have the old fingerprint cached.
                if reply.0 == 410 {
                    self.outdated.store(true, Ordering::Release);
                }
                Ok(reply)
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                // Never resend. The transaction might have committed before the pipe broke.
                self.abort_if_exclusive(&generation, id, action);
                Err(io::ErrorKind::TimedOut.into())
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => Err(io::ErrorKind::BrokenPipe.into()),
        }
    }

    fn abort_if_exclusive(&self, generation: &Replies, id: u64, action: &str) {
        let mut state = self.process.lock().unwrap();
        if let Some(h) = state.as_mut() {
            if Arc::ptr_eq(&h.pending, generation) && generation.lock().unwrap().can_abort(id, action) {
                let _ = h.child.kill();
                state.take();
            }
        }
    }

    pub fn reap_idle(&self) {
        self.reap_at(Instant::now());
    }

    fn reap_at(&self, now: Instant) {
        let mut state = self.process.lock().unwrap();
        let Some(h) = state.as_mut() else { return };
        if matches!(h.child.try_wait(), Ok(Some(_))) {
            state.take();
            return;
        }
        // Even two stalled owners or a stranded close must eventually release their locks.
        if h.pending.lock().unwrap().stuck(now) {
            let _ = h.child.kill();
            state.take();
            return;
        }
        if now.saturating_duration_since(h.last) < Duration::from_secs(60)
            || !h.pending.lock().unwrap().replies.is_empty() {
            return;
        }
        let Ok(rx) = h.enqueue(Path::new(""), &json!({"action":"idle"}), Duration::from_secs(15)) else { return };
        if let Ok((200, body)) = rx.recv_timeout(Duration::from_secs(1)) {
            if body["idle"] == true {
                state.take();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn flight(root: &Path) -> Flight {
        Flight { owner: root.to_owned(), deadline: Instant::now(), busy: false, reply: mpsc::channel().0 }
    }

    #[test]
    fn a_stalled_workspace_cannot_fill_the_pool_or_suppress_another_workspace() {
        let root = Path::new("first");
        let mut pending = Pending::default();
        let deadline = Instant::now() + Duration::from_secs(15);
        pending.replies.insert(1, Flight { deadline, busy: true, ..flight(root) });
        assert!(pending.blocked(root, "busy", Instant::now()));
        assert!(!pending.blocked(root, "status", Instant::now()));
        assert!(pending.blocked(root, "status", deadline));
        assert!(!pending.blocked(Path::new("second"), "status", deadline));
        assert!(!pending.blocked(root, "close", deadline));
        assert!(!pending.stuck(deadline));
        assert!(pending.stuck(deadline + DRAIN_GRACE));
        pending.replies.clear();
        assert!(!pending.blocked(root, "status", deadline));
        assert!(!pending.stuck(deadline + DRAIN_GRACE));
    }

    #[test]
    fn two_unanswered_calls_release_both_games_at_the_final_deadline() {
        let package = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap().to_owned();
        let opts = Options {
            root: package.clone(), package, recovery: false, stop_on_eof: false,
            python: PathBuf::from(if cfg!(windows) { "py" } else { "python3" }),
        };
        let pool = Pool::new(&opts);
        let mut helper = Helper::spawn(&opts, b"for line in sys.stdin.buffer: pass").unwrap();
        let request = json!({"action":"identity"});
        let roots = [Path::new("first"), Path::new("second")];
        let waiting = roots.map(|root| helper.enqueue(root, &request, Duration::ZERO).unwrap());
        let last = helper.last;
        *pool.process.lock().unwrap() = Some(helper);
        pool.reap_at(last);
        for root in roots {
            assert_eq!(pool.call(root, &request).unwrap_err().kind(), io::ErrorKind::WouldBlock);
            pool.note_busy(root, &Value::Null);
        }
        assert_eq!(pool.process.lock().unwrap().as_ref().unwrap().next, 2);
        pool.reap_at(last + DRAIN_GRACE);
        for rx in waiting {
            assert_eq!(rx.recv_timeout(Duration::from_secs(2)), Err(mpsc::RecvTimeoutError::Disconnected));
        }
        for root in roots {
            assert_eq!(pool.call(root, &request).unwrap().0, 200);
        }
    }

    #[test]
    fn long_pauses_do_not_extend_the_wait_for_a_helper_that_stays() {
        let mut child = Command::new(if cfg!(windows) { "py" } else { "python3" })
            .args(["-c", "import time; time.sleep(60)"]).spawn().unwrap();
        let start = Instant::now();
        assert!(!exited(&mut child, Duration::from_millis(100), Duration::from_secs(20)));
        assert!(start.elapsed() < Duration::from_secs(10));
        child.kill().unwrap();
        assert!(exited(&mut child, Duration::from_secs(20), Duration::from_millis(5)));
    }

    #[test]
    fn a_deadline_cannot_interrupt_another_game_or_kill_on_close() {
        let a = Path::new("first");
        let b = Path::new("second");
        let mut pending = Pending::default();
        pending.replies.insert(1, flight(a));
        assert!(!pending.can_abort(1, "close"));
        assert!(pending.can_abort(1, "/health"));
        pending.replies.insert(2, flight(b));
        assert!(!pending.can_abort(1, "/health"));
        assert!(!pending.can_abort(2, "/snapshot/finish"));
        pending.replies.remove(&2);
        assert!(!pending.can_abort(2, "/snapshot/finish"));
        assert!(pending.can_abort(1, "/health"));
        pending.replies.insert(3, flight(Path::new("")));
        assert!(!pending.can_abort(1, "/health"));
        pending.replies.remove(&1);
        pending.replies.insert(4, flight(Path::new("")));
        assert!(!pending.can_abort(3, "studio"));
    }
}
