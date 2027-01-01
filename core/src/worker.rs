use crate::database;
use crate::helper::Pool;
use crate::{Options, Result};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::io;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};
use tokio::sync::{mpsc, oneshot};

pub type Reply = (u16, Value);

pub fn error(code: u16, message: &str) -> Reply {
    (code, json!({"error":message}))
}

pub fn retry() -> Reply {
    (200, json!({"ok":true, "retry":true, "retry_after_seconds":0.2}))
}

fn busy(request: &Value) -> Reply {
    if !matches!(request["action"].as_str(), Some("/console" | "instance_client"))
        && request["payload"]["protocol_version"].as_u64().is_some_and(|v| v >= 2) {
        retry()
    } else {
        error(503, "Bridge busy")
    }
}

struct Message {
    request: Value,
    response: oneshot::Sender<Reply>,
}

#[derive(Default)]
struct HelperFailures {
    transport: u8,
    first_error: Option<Instant>,
}

impl HelperFailures {
    fn reply(&mut self, status: u16, now: Instant) -> bool {
        if status >= 500 {
            let first = self.first_error.get_or_insert(now);
            now.saturating_duration_since(*first) >= Duration::from_secs(60)
        } else {
            *self = Self::default();
            false
        }
    }
}

#[derive(Clone)]
pub struct Client {
    inbox: mpsc::Sender<Message>,
    logs: mpsc::WeakSender<Message>,
    activity: Option<(Pool, PathBuf)>,
}

impl Client {
    pub async fn stop(&self) {
        let (response, _) = oneshot::channel();
        let _ = self.inbox.send(Message { request: json!({"action":"stop"}), response }).await;
    }

    pub async fn call(&self, request: Value) -> Reply {
        let timeout = if request["action"] == "/snapshot/finish" { 60 } else { 10 };
        let heartbeat = (request["action"] == "/heartbeat").then(|| request["payload"].clone());
        let reply = self.call_with_timeout(request, Duration::from_secs(timeout)).await;
        if reply.1["retry"] == true {
            if let (Some((pool, root)), Some(payload)) = (&self.activity, heartbeat) {
                pool.note_busy(root, &payload);
            }
        }
        reply
    }

    async fn call_with_timeout(&self, request: Value, limit: Duration) -> Reply {
        let (response, rx) = oneshot::channel();
        let job = Message { request, response };
        if job.request["action"] == "/console" {
            let Some(logs) = self.logs.upgrade() else { return error(503, "Bridge stopped") };
            forward(&logs, job);
        } else {
            forward(&self.inbox, job);
        }
        match tokio::time::timeout(limit, rx).await {
            Ok(Ok(reply)) => reply,
            Ok(Err(_)) => error(503, "Bridge stopped"),
            Err(_) => error(504, "Bridge deadline exceeded. Delivery unconfirmed. Check status."),
        }
    }
}

pub struct Worker {
    pool: Pool,
    root: PathBuf,
    db: Connection,
    console: Option<Connection>,
    live_sync: bool,
    pub init: Value,
    dependencies: bool,
}

impl Drop for Worker {
    fn drop(&mut self) {
        let _ = self.pool.call(&self.root, &json!({"action":"close"}));
    }
}

impl Worker {
    pub fn bind_failure(&mut self, err: &io::Error) {
        if matches!(err.kind(), io::ErrorKind::AddrInUse | io::ErrorKind::PermissionDenied) {
            let _ = self.pool.call(&self.root, &json!({"action":"bind_failure", "errno":err.raw_os_error(),
                                             "pid":std::process::id()}));
        }
    }

    pub fn start(opts: &Options, pool: Pool, init: Option<Value>) -> Result<Self> {
        let init = match init {
            Some(init) => init,
            None => pool.call(&opts.root, &json!({"action":"init"}))?.1,
        };
        if !init["code"].is_object() || !init["places"].is_object() {
            return Err("Invalid workspace registration".into());
        }
        let mut db = Connection::open(opts.root.join(".studio-workflow/index.sqlite3"))?;
        db.busy_timeout(Duration::from_millis(100))?;
        db.execute_batch("PRAGMA synchronous=FULL; PRAGMA journal_size_limit=16777216;")?;
        database::install(&mut db, &init)?;
        let dependencies = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('operations') WHERE name='depends_on')",
            [], |row| row.get(0),
        )?;
        let live_sync = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('sessions')
                           WHERE name IN ('capabilities','client_pid'))",
            [], |row| row.get(0),
        )?;
        let console = database::console_connection(&opts.root.join(".studio-workflow/index.sqlite3"))?;
        Ok(Self { pool, root: opts.root.clone(), db, init, dependencies, live_sync, console: Some(console) })
    }

    pub fn start_maintenance(&self) -> Result<()> {
        let active: bool = self.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM sessions WHERE heartbeat>?)
             OR EXISTS(SELECT 1 FROM operations WHERE state IN ('queued','delivered','uncertain')
                       OR (state='applied' AND observed=0))
             OR EXISTS(SELECT 1 FROM autosync WHERE state='waiting')",
            [database::now() - self.init["timeout"].as_f64().unwrap_or(20.0)], |r| r.get(0),
        )?;
        let deferred = self.live_sync && self.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM deferred_edits)", [], |row| row.get::<_, bool>(0),
        )?;
        if (active || deferred) && self.pool.call(&self.root, &json!({"action":"start","binding":self.init}))?.0 != 200 {
            return Err("Cannot initialize workspace maintenance".into());
        }
        Ok(())
    }

    pub fn launch(mut self) -> (Client, std::thread::JoinHandle<()>, oneshot::Receiver<&'static str>) {
        let (tx, mut rx) = mpsc::channel::<Message>(64);
        let quit = tx.downgrade();
        let (logs, mut batches) = mpsc::channel::<Message>(32);
        let client = Client {
            inbox: tx, logs: logs.downgrade(), activity: Some((self.pool.clone(), self.root.clone())),
        };
        let (stopped, done) = oneshot::channel();
        let mut console = self.console.take().unwrap();
        let thread = std::thread::spawn(move || {
            // Count before enqueue. A dequeued job is busy even before the pipe write starts.
            let pending = AtomicUsize::new(0);
            let stopping = AtomicBool::new(false);
            let mut failures = HelperFailures::default();
            let mut failed = false;
            let (fallback, mut compat) = mpsc::channel::<Message>(32);
            let (pool, root, config) = (self.pool.clone(), self.root.clone(), self.init.clone());
            std::thread::scope(|scope| {
                scope.spawn(|| {
                    while let Some(mut job) = compat.blocking_recv() {
                        if stopping.load(Ordering::Acquire) { break; }
                        if job.response.is_closed() {
                            pending.fetch_sub(1, Ordering::Release);
                            continue;
                        }
                        job.request["binding"] = config.clone();
                        let reply = match pool.call(&root, &job.request) {
                            Ok(reply) => {
                                failed = failures.reply(reply.0, Instant::now());
                                reply
                            }
                            Err(err) if err.kind() == io::ErrorKind::WouldBlock => busy(&job.request),
                            Err(err) => {
                                failures.transport += 1;
                                failed = failures.transport >= 3;
                                if err.kind() == io::ErrorKind::TimedOut {
                                    error(504, "Workspace deadline exceeded. Delivery unconfirmed. Inspect status.")
                                } else {
                                    error(503, "Workspace helper stopped. Delivery unconfirmed. Inspect status.")
                                }
                            }
                        };
                        pending.fetch_sub(1, Ordering::Release);
                        if reply.0 == 410 || failed {
                            stopping.store(true, Ordering::Release);
                            let _ = job.response.send(if reply.0 == 410 {
                                error(503, "Bridge package changed. Reconnecting.")
                            } else {
                                reply
                            });
                            // A full inbox already wakes the reader, and a closed one exits.
                            if let Some(inbox) = quit.upgrade() {
                                let (response, _) = oneshot::channel();
                                let _ = inbox.try_send(Message { request: json!({"action":"stop"}), response });
                            }
                            break;
                        }
                        let _ = job.response.send(reply);
                    }
                });
                scope.spawn(|| {
                    while let Some(job) = batches.blocking_recv() {
                        if stopping.load(Ordering::Acquire) { break; }
                        if job.response.is_closed() { continue; }
                        let reply = database::console(&mut console, &config, &job.request["payload"])
                            .unwrap_or_else(|err| match err.sqlite_error_code() {
                                Some(rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked) =>
                                    error(503, "Console database busy"),
                                _ => error(500, "Console transaction failed"),
                            });
                        let _ = job.response.send(reply);
                    }
                });
                while let Some(job) = rx.blocking_recv() {
                    if stopping.load(Ordering::Acquire) || job.request["action"] == "stop" { break; }
                    if job.response.is_closed() { continue; }
                    let heartbeat = job.request["action"] == "/heartbeat";
                    let result = if self.live_sync || self.dependencies {
                        // The installed Workspace owns the whole inventory and receipt transaction,
                        // including dependency order and observers that skip capability negotiation.
                        Ok(None)
                    } else {
                        database::handle(&mut self.db, &self.init, self.dependencies, &job.request)
                    };
                    let reply = match result {
                        Ok(Some(reply)) => reply,
                        Ok(None) if heartbeat && pending.load(Ordering::Acquire) != 0 => busy(&job.request),
                        Ok(None) => {
                            pending.fetch_add(1, Ordering::Relaxed);
                            if !forward(&fallback, job) {
                                pending.fetch_sub(1, Ordering::Release);
                            }
                            continue;
                        }
                        Err(err) => {
                            if matches!(err.sqlite_error_code(), Some(
                                rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked
                            )) {
                                busy(&job.request)
                            } else {
                                error(500, "Workspace transaction failed")
                            }
                        }
                    };
                    let _ = job.response.send(reply);
                }
                stopping.store(true, Ordering::Release);
                drop(fallback);
                drop(logs);
            });
            drop(self);
            let _ = stopped.send(if failed { "helper_failed" } else { "supervisor_error" });
        });
        (client, thread, done)
    }
}

fn forward(channel: &mpsc::Sender<Message>, job: Message) -> bool {
    if let Err(rejected) = channel.try_send(job) {
        let job = rejected.into_inner();
        let _ = job.response.send(busy(&job.request));
        return false;
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn persistent_internal_errors_count_only_until_the_helper_recovers() {
        let mut failures = HelperFailures::default();
        let start = Instant::now();
        let later = |seconds| start + Duration::from_secs(seconds);
        assert!(!failures.reply(500, start));
        assert!(!failures.reply(500, later(59)));
        assert!(!failures.reply(200, later(60)));
        assert!(!failures.reply(500, later(61)));
        assert!(failures.reply(500, later(121)));
        assert!(!failures.reply(409, later(122)));
        assert!(!failures.reply(500, later(123)));
    }

    #[tokio::test]
    async fn neither_full_queue_accepts_a_request_that_it_asks_the_observer_to_retry() {
        let (tx, mut rx) = mpsc::channel(1);
        let client = Client { inbox: tx.clone(), logs: tx.downgrade(), activity: None };
        let (response, _first) = oneshot::channel();
        assert!(tx.try_send(Message { request: json!({"action":"first"}), response }).is_ok());
        for version in [2, 3] {
            let request = json!({"action":"/heartbeat","payload":{"protocol_version":version}});
            let expected = (200, json!({"ok":true,"retry":true,"retry_after_seconds":0.2}));
            assert_eq!(client.call(request.clone()).await, expected);
            let (response, reply) = oneshot::channel();
            assert!(!forward(&tx, Message { request, response }));
            assert_eq!(reply.await.unwrap(), expected);
        }
        assert_eq!(rx.try_recv().unwrap().request["action"], "first");
        assert!(rx.try_recv().is_err());
    }

    #[tokio::test]
    async fn client_deadline_cancels_queued_work_without_authorizing_replay() {
        let (tx, mut rx) = mpsc::channel(1);
        let request = json!({"action":"/heartbeat","payload":{"protocol_version":3}});
        let client = Client { logs: tx.downgrade(), inbox: tx, activity: None };
        let (status, body) = client.call_with_timeout(request, Duration::from_millis(1)).await;
        assert_eq!(status, 504);
        assert!(body.get("retry").is_none());
        assert!(rx.try_recv().unwrap().response.is_closed());
    }

    #[tokio::test]
    async fn console_has_an_independent_queue_and_does_not_keep_the_writer_alive() {
        let (inbox, mut requests) = mpsc::channel(1);
        let (logs, mut batches) = mpsc::channel(1);
        let client = Client { inbox, logs: logs.downgrade(), activity: None };
        let (response, _rx) = oneshot::channel();
        assert!(client.inbox.try_send(Message { request: json!({"action":"first"}), response }).is_ok());
        let request = json!({"action":"/console","payload":{"lines":[]}});
        let (reply, ()) = tokio::join!(client.call(request.clone()), async {
            let batch = tokio::time::timeout(Duration::from_secs(1), batches.recv()).await.unwrap().unwrap();
            assert_eq!(batch.request, request);
            batch.response.send((200, json!({"seq":5}))).unwrap();
        });
        assert_eq!(reply, (200, json!({"seq":5})));
        assert_eq!(requests.try_recv().unwrap().request["action"], "first");
        drop(logs);
        assert!(batches.recv().await.is_none());
        assert_eq!(client.call(request).await.0, 503);
    }
}
