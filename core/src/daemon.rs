//! Private, per-user control socket. No bridge route can register a workspace.
use crate::helper::Pool;
use crate::{bridge, Options, Result};
use hmac::{Hmac, Mac};
use serde_json::{json, Value};
use sha2::Sha256;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::net::Ipv4Addr;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{oneshot, watch, Semaphore};
use tokio::time::{timeout, Instant};

type Signature = Hmac<Sha256>;
const MAX_CONTROL: usize = 8 * 1024 * 1024;

pub struct Registration {
    pub init: Value,
    pub ready: oneshot::Sender<()>,
    pub shutdown: watch::Receiver<bool>,
}

pub fn acquire(path: &Path) -> io::Result<File> {
    if path.is_symlink() {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let lock = OpenOptions::new().read(true).append(true).create(true).open(path)?;
    lock.try_lock().map_err(io::Error::from)?;
    Ok(lock)
}

pub async fn listener_lock(path: &Path) -> io::Result<File> {
    // A concurrent liveness probe briefly acquires the very lock it checks.
    let end = Instant::now() + Duration::from_millis(250);
    loop {
        match acquire(path) {
            Err(error) if error.kind() == io::ErrorKind::WouldBlock && Instant::now() < end => {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            result => return result,
        }
    }
}

fn publish(path: &Path, data: &str) -> io::Result<()> {
    let tmp = path.with_extension(format!("{}.tmp", std::process::id()));
    let mut file = File::create_new(&tmp)?;
    let result = file.write_all(data.as_bytes());
    drop(file);
    let result = result.and_then(|_| fs::rename(&tmp, path));
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}

pub fn heartbeat(state: &Path, started: Option<f64>, reason: Option<&str>) -> io::Result<()> {
    let record = json!({
        "at":crate::database::now(),"pid":std::process::id(),"core":"rust","started":started,
        "state":if reason.is_none() {"running"} else {"stopped"}, "reason":reason
    });
    publish(&state.join("supervisor.heartbeat"), &record.to_string())
}

pub async fn stopping(state: &Path, installation: &str, started: Option<f64>) -> bool {
    let stop = state.join("supervisor.stop");
    if !stop.exists() || stop.is_symlink() {
        return false;
    }
    // Whoever asks for the stop still holds this lock when the notice of the new file arrives.
    let Ok(_guard) = listener_lock(&state.join("supervisor.stop.lock")).await else { return false };
    if fs::metadata(&stop).is_ok_and(|m| m.len() == installation.len() as u64)
        && fs::read_to_string(&stop).is_ok_and(|s| s == installation)
    {
        // A crash while draining the queues must not undo an accepted stop.
        if heartbeat(state, started, Some("stop_requested")).is_ok() {
            let _ = fs::remove_file(stop);
        }
        return true;
    }
    false
}

pub fn recovering(state: &Path, installation: &str, started: Option<f64>) -> bool {
    let Some(at) = started else { return false };
    let path = state.join("core-recover.json");
    let Ok(info) = path.symlink_metadata() else { return false };
    if !info.is_file() || info.len() > 256 {
        return false;
    }
    let Ok(bytes) = fs::read(&path) else { return false };
    let Ok(request) = serde_json::from_slice::<Value>(&bytes) else { return false };
    if request["installation_id"] != installation || request["started"].as_f64() != Some(at) {
        return false;
    }
    if heartbeat(state, started, Some("unresponsive")).is_ok() {
        let _ = fs::remove_file(path);
    }
    true
}

struct Daemon {
    key: Vec<u8>,
    fingerprint: String,
    instance_routes: bool,
    opts: Options,
    pool: Pool,
    workspaces: Arc<AtomicUsize>,
    slots: Arc<Semaphore>,
    shutdown: watch::Sender<bool>,
}

struct Reservation(Arc<AtomicUsize>);

impl Drop for Reservation {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::Relaxed);
    }
}

impl Daemon {
    async fn register(&self, mut data: Value) -> Value {
        if self.pool.outdated() || data["init"]["code"]["fingerprint"] != self.fingerprint.as_str()
            || data["package"].as_str().map(Path::new) != Some(self.opts.package.as_path())
        {
            return json!({"ok":false,"reason":"daemon_outdated"});
        }
        let mut options = self.opts.clone();
        let root = PathBuf::from(data["root"].as_str().unwrap_or(""));
        if !root.is_absolute() || !data["init"]["installation_id"].as_str().is_some_and(|s| s.len() == 16)
            || !data["init"]["port"].as_u64().is_some_and(|n| (1024..=65535).contains(&n))
        {
            return json!({"ok":false,"reason":"invalid_registration"});
        }
        options.root = root;
        options.stop_on_eof = false;
        data["init"]["instance_routes"] = json!(self.instance_routes);
        let (ready, waiting) = oneshot::channel();
        let registration = Registration {
            init: data["init"].take(), ready, shutdown: self.shutdown.subscribe(),
        };
        let pool = self.pool.clone();
        self.workspaces.fetch_add(1, Ordering::Relaxed);
        let reservation = Reservation(self.workspaces.clone());
        let launched = std::thread::Builder::new().name("workspace".into()).spawn(move || {
            let _reservation = reservation;
            // Dropping this runtime cancels just this listener's connections, monitors and watchers.
            if let Ok(rt) = tokio::runtime::Builder::new_current_thread().enable_all().build() {
                let _ = rt.block_on(bridge::serve(options, pool, Some(registration)));
            }
        });
        if launched.is_ok() && waiting.await.is_ok() {
            json!({"ok":true,"pid":std::process::id()})
        } else {
            json!({"ok":false,"reason":"listener_failed"})
        }
    }

    async fn dispatch(&self, data: Value) -> Value {
        if *self.shutdown.borrow() {
            return json!({"ok":false,"reason":"daemon_outdated"});
        }
        match data["action"].as_str() {
            Some("register") => self.register(data).await,
            Some("studio") => {
                let pool = self.pool.clone();
                match tokio::task::spawn_blocking(move || pool.call(Path::new(""), &data)).await {
                    Ok(Ok((200, reply))) => reply,
                    _ => json!({"ok":false,"reason":"studio_unconfirmed"}),
                }
            }
            Some("ping") => json!({
                "ok":true, "pid":std::process::id(), "package":self.opts.package,
                "fingerprint":self.fingerprint, "listeners":self.workspaces.load(Ordering::Acquire)
            }),
            Some("retire") => {
                // Hold the watch write lock across the check. New commands must see shutdown.
                let retired = self.shutdown.send_if_modified(|stop| {
                    if !*stop && data["pid"] == std::process::id()
                        && self.slots.available_permits() == 31
                        && self.workspaces.load(Ordering::Acquire) == 0
                    {
                        *stop = true;
                        return true;
                    }
                    false
                });
                json!({"ok":retired})
            }
            _ => json!({"ok":false,"reason":"unknown_command"}),
        }
    }

    fn sign(&self, side: &[u8], client: &[u8], server: &[u8]) -> Signature {
        let mut mac = Signature::new_from_slice(&self.key).expect("valid HMAC key");
        mac.update(side);
        mac.update(client);
        mac.update(server);
        mac
    }

    async fn authenticate(&self, stream: &mut TcpStream) -> io::Result<(Value, Signature)> {
        let mut client = [0; 32];
        let mut server = [0; 32];
        stream.read_exact(&mut client).await?;
        getrandom::fill(&mut server).map_err(|_| io::ErrorKind::Other)?;
        let proof = self.sign(b"server", &client, &server).finalize().into_bytes();
        stream.write_all(&server).await?;
        stream.write_all(&proof).await?;
        let mut signature = [0; 32];
        stream.read_exact(&mut signature).await?;
        let length = stream.read_u32().await? as usize;
        if length > MAX_CONTROL {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let mut body = vec![0; length];
        stream.read_exact(&mut body).await?;
        let mut mac = self.sign(b"client", &client, &server);
        mac.update(&body);
        mac.verify_slice(&signature).map_err(|_| io::ErrorKind::PermissionDenied)?;
        Ok((serde_json::from_slice(&body)?, self.sign(b"reply", &client, &server)))
    }

    async fn connection(&self, mut stream: TcpStream) {
        let _ = stream.set_nodelay(true);
        let Ok(Ok((request, mut mac))) = timeout(Duration::from_secs(5), self.authenticate(&mut stream)).await else {
            return;
        };
        let response = self.dispatch(request).await.to_string();
        mac.update(response.as_bytes());
        let proof = mac.finalize().into_bytes();
        let _ = timeout(Duration::from_secs(5), async {
            stream.write_all(&proof).await?;
            stream.write_u32(response.len() as u32).await?;
            stream.write_all(response.as_bytes()).await
        }).await;
    }
}

async fn accepted<T>(next: io::Result<T>) -> Option<T> {
    match next {
        Ok(client) => Some(client),
        Err(_) => {
            // Back off on exhausted handles without taking down registered listeners.
            tokio::time::sleep(Duration::from_millis(50)).await;
            None
        }
    }
}

pub async fn run(opts: Options, pool: Pool) -> Result<()> {
    let _lock = acquire(&opts.root.join("daemon.lock"))?;
    let key = fs::read(opts.root.join("control.key"))?;
    if key.len() != 64 {
        return Err("Invalid control credential".into());
    }
    let port = opts.root.join("daemon.port");
    let (status, identity) = pool.call(Path::new(""), &json!({"action":"identity"}))?;
    let fingerprint = identity["fingerprint"].as_str().filter(|s| status == 200 && !s.is_empty())
        .ok_or("Cannot identify daemon package")?.to_owned();
    let socket = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await?;
    publish(&port, &socket.local_addr()?.port().to_string())?;
    let daemon = Arc::new(Daemon {
        instance_routes: identity["instance_routes"] == true,
        key, opts, pool, fingerprint, workspaces: Arc::default(), slots: Arc::new(Semaphore::new(32)),
        shutdown: watch::channel(false).0,
    });
    let mut last = Instant::now();
    let mut eof = crate::monitor_eof(daemon.opts.stop_on_eof);
    let mut retired = daemon.shutdown.subscribe();
    let mut tick = tokio::time::interval(Duration::from_secs(15));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        tokio::select! {
            _ = retired.changed() => {
                // Let the authenticated retire acknowledgement leave before closing the socket.
                let _ = timeout(Duration::from_secs(5), daemon.slots.acquire_many(32)).await;
                break;
            }
            _ = &mut eof, if daemon.opts.stop_on_eof => {
                daemon.shutdown.send_replace(true);
                let _ = timeout(Duration::from_secs(7), async {
                    while daemon.workspaces.load(Ordering::Relaxed) != 0 || daemon.slots.available_permits() != 32 {
                        tokio::time::sleep(Duration::from_millis(20)).await;
                    }
                }).await;
                break;
            }
            next = socket.accept() => {
                let Some((stream, peer)) = accepted(next).await else { continue };
                if !peer.ip().is_loopback() { continue; }
                let Ok(permit) = daemon.slots.clone().try_acquire_owned() else { continue };
                let daemon = daemon.clone();
                tokio::spawn(async move {
                    let _permit = permit;
                    daemon.connection(stream).await;
                });
                last = Instant::now();
            }
            _ = tick.tick() => {
                if daemon.workspaces.load(Ordering::Relaxed) != 0 || daemon.slots.available_permits() != 32 {
                    last = Instant::now();
                } else if last.elapsed() >= Duration::from_secs(120) {
                    break;
                }
                let pool = daemon.pool.clone();
                tokio::task::spawn_blocking(move || pool.reap_idle());
            }
        }
    }
    let _ = fs::remove_file(port);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn a_probe_can_finish_during_listener_startup() {
        let path = std::env::temp_dir().join(format!("sw-probe-{}.lock", std::process::id()));
        let probe = File::create_new(&path).unwrap();
        probe.try_lock().unwrap();
        let (owner, ()) = tokio::join!(listener_lock(&path), async {
            tokio::time::sleep(Duration::from_millis(30)).await;
            drop(probe);
        });
        let owner = owner.unwrap();
        assert!(acquire(&path).is_err());
        drop(owner);
        fs::remove_file(path).unwrap();
    }

    #[tokio::test]
    async fn a_stop_is_seen_while_the_one_who_asked_still_holds_its_lock() {
        let state = std::env::temp_dir().join(format!("sw-core-stop-{}", std::process::id()));
        fs::create_dir_all(&state).unwrap();
        let guard = acquire(&state.join("supervisor.stop.lock")).unwrap();
        fs::write(state.join("supervisor.stop"), "id").unwrap();
        let asker = tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(50)).await;
            drop(guard);
        });
        assert!(stopping(&state, "id", None).await);
        assert!(!state.join("supervisor.stop").exists());
        asker.await.unwrap();
        fs::remove_dir_all(state).unwrap();
    }

    #[tokio::test]
    async fn failed_accept_backs_off_then_allows_the_next_client() {
        let started = Instant::now();
        let mut clients = Vec::new();
        for next in [Err(io::Error::other("accept failed")), Ok(7)] {
            if let Some(client) = accepted(next).await {
                clients.push(client);
            }
        }
        assert!(started.elapsed() >= Duration::from_millis(50));
        assert_eq!(clients, vec![7]);
    }
}
