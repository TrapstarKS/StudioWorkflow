use crate::database;
use crate::helper::Pool;
use crate::{Options, Result};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::io;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;
use tokio::sync::{mpsc, oneshot};

pub type Reply = (u16, Value);

pub fn error(code: u16, message: &str) -> Reply {
    (code, json!({"error":message}))
}

pub fn retry() -> Reply {
    (200, json!({"ok":true, "retry":true, "retry_after_seconds":0.2}))
}

fn busy(request: &Value) -> Reply {
    if request["payload"]["protocol_version"].as_u64().is_some_and(|v| v >= 2) {
        retry()
    } else {
        error(503, "Bridge busy")
    }
}

struct Message {
    request: Value,
    response: oneshot::Sender<Reply>,
}

#[derive(Clone)]
pub struct Client(mpsc::Sender<Message>);

impl Client {
    pub async fn stop(&self) {
        let (response, _) = oneshot::channel();
        let _ = self.0.send(Message { request: json!({"action":"stop"}), response }).await;
    }

    pub async fn call(&self, request: Value) -> Reply {
        let (response, rx) = oneshot::channel();
        if let Err(rejected) = self.0.try_send(Message { request, response }) {
            return busy(&rejected.into_inner().request);
        }
        match tokio::time::timeout(Duration::from_secs(10), rx).await {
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
    tracks_studio: bool,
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
        let tracks_studio = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('sessions') WHERE name='client_pid')",
            [], |row| row.get(0),
        )?;
        let console = Connection::open(opts.root.join(".studio-workflow/index.sqlite3"))?;
        console.busy_timeout(Duration::from_secs(3))?;
        console.execute_batch("PRAGMA synchronous=NORMAL;")?;
        Ok(Self { pool, root: opts.root.clone(), db, init, dependencies, tracks_studio, console: Some(console) })
    }

    pub fn start_maintenance(&self) -> Result<()> {
        let active: bool = self.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM sessions WHERE heartbeat>?)
             OR EXISTS(SELECT 1 FROM operations WHERE state IN ('queued','delivered','uncertain'))
             OR EXISTS(SELECT 1 FROM autosync WHERE state='waiting')",
            [database::now() - self.init["timeout"].as_f64().unwrap_or(20.0)], |r| r.get(0),
        )?;
        if active && self.pool.call(&self.root, &json!({"action":"start","binding":self.init}))?.0 != 200 {
            return Err("Cannot initialize workspace maintenance".into());
        }
        Ok(())
    }

    pub fn launch(mut self) -> (Client, std::thread::JoinHandle<()>, oneshot::Receiver<()>) {
        let (tx, mut rx) = mpsc::channel::<Message>(64);
        let (stopped, done) = oneshot::channel();
        let mut console = self.console.take().unwrap();
        let thread = std::thread::spawn(move || {
            let occupied = AtomicBool::new(false);
            let stopping = AtomicBool::new(false);
            let (fallback, mut compat) = mpsc::channel::<Message>(32);
            let (logs, mut batches) = mpsc::channel::<Message>(32);
            let (pool, root, config) = (self.pool.clone(), self.root.clone(), self.init.clone());
            std::thread::scope(|scope| {
                scope.spawn(|| {
                    while let Some(mut job) = compat.blocking_recv() {
                        if stopping.load(Ordering::Acquire) { break; }
                        if job.response.is_closed() { continue; }
                        occupied.store(true, Ordering::Release);
                        job.request["binding"] = config.clone();
                        let reply = pool.call(&root, &job.request).unwrap_or_else(|_| {
                            error(503, "Workspace helper stopped. Delivery unconfirmed. Inspect status.")
                        });
                        occupied.store(false, Ordering::Release);
                        let _ = job.response.send(reply);
                    }
                });
                scope.spawn(|| {
                    while let Some(job) = batches.blocking_recv() {
                        if stopping.load(Ordering::Acquire) { break; }
                        let reply = database::console(&mut console, &config, &job.request["payload"])
                            .unwrap_or_else(|_| error(500, "Console transaction failed"));
                        let _ = job.response.send(reply);
                    }
                });
                while let Some(job) = rx.blocking_recv() {
                    if job.request["action"] == "stop" { break; }
                    if job.response.is_closed() { continue; }
                    if job.request["action"] == "/console" {
                        forward(&logs, job);
                        continue;
                    }
                    let heartbeat = job.request["action"] == "/heartbeat";
                    let plugin = heartbeat && self.tracks_studio
                        && !job.request["payload"]["session"].as_str().is_some_and(|s| s.starts_with("tc"));
                    let available = !occupied.load(Ordering::Acquire) && fallback.capacity() == 32;
                    let result = if plugin {
                        // Keep the socket-to-Studio binding and its registry fresh.
                        Ok(None)
                    } else {
                        database::handle(&mut self.db, &self.init, self.dependencies, &job.request)
                    };
                    let reply = match result {
                        Ok(Some(reply)) => reply,
                        Ok(None) if heartbeat && !available => busy(&job.request),
                        Ok(None) => {
                            forward(&fallback, job);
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
            let _ = stopped.send(());
        });
        (Client(tx), thread, done)
    }
}

fn forward(channel: &mpsc::Sender<Message>, job: Message) {
    if let Err(rejected) = channel.try_send(job) {
        let job = rejected.into_inner();
        let _ = job.response.send(busy(&job.request));
    }
}
