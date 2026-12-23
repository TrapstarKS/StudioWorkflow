use notify::{EventKind, RecursiveMode, Watcher};
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime};
use tokio::sync::{watch, Notify};

use crate::worker::Client;
use crate::Result;

#[derive(Clone, Default, PartialEq)]
pub struct Stamp {
    pub generation: i64,
    revision: i64,
    pub session: String,
    pub epoch: i64,
    pub enabled: bool,
    pub deadline: f64,
}

#[derive(Default)]
struct Saves {
    paths: BTreeSet<(String, String)>,
    full: bool,
    rehash: bool,
}

impl Saves {
    fn overflow(&mut self) {
        self.full = true;
        self.rehash = true;
    }

    fn retry(&mut self, pending: Self) {
        // A replacement can have the same timestamp and size as the old file.
        self.full = true;
        self.rehash |= pending.rehash;
        if self.paths.len() + pending.paths.len() > 2048 {
            self.overflow();
            self.paths = pending.paths;
        } else {
            self.paths.extend(pending.paths);
        }
    }

    fn resume(&mut self, previous: SystemTime, now: SystemTime) -> bool {
        if now.duration_since(previous).is_ok_and(|gap| gap < Duration::from_secs(10)) {
            return false;
        }
        self.full = true;
        true
    }
}

pub struct Events {
    pub stop: Notify,
    senders: BTreeMap<String, watch::Sender<Stamp>>,
    refresh: Notify,
    scan: Notify,
    saves: Mutex<Saves>,
    capabilities: bool,
}

impl Events {
    pub fn new(root: &Path, init: &Value) -> Result<Arc<Self>> {
        let db = Connection::open_with_flags(
            root.join(".studio-workflow/index.sqlite3"), OpenFlags::SQLITE_OPEN_READ_ONLY,
        )?;
        let channels = init["places"].as_object().expect("validated places").keys()
            .map(|name| (name.clone(), watch::channel(Stamp::default()).0))
            .collect();
        let capabilities = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('sessions') WHERE name='capabilities')",
            [], |row| row.get(0),
        )?;
        let events = Arc::new(Self {
            stop: Notify::new(),
            senders: channels,
            refresh: Notify::new(),
            scan: Notify::new(),
            saves: Mutex::default(),
            capabilities,
        });
        let timeout = init["timeout"].as_f64().unwrap_or(20.0);
        events.update(&db, timeout)?;
        db.busy_timeout(Duration::ZERO)?;
        let monitor = events.clone();
        tokio::spawn(async move {
            let mut version = -1;
            loop {
                let active = monitor.senders.values().any(|s| s.receiver_count() > 0);
                tokio::select! {
                    _ = monitor.refresh.notified() => (),
                    _ = tokio::time::sleep(Duration::from_millis(500)), if active => (),
                }
                if let Ok(current) = db.query_row("PRAGMA data_version", [], |r| r.get::<_, i64>(0)) {
                    if current != version && monitor.update(&db, timeout).is_ok() {
                        version = current;
                    }
                }
            }
        });
        Ok(events)
    }

    fn update(&self, db: &Connection, timeout: f64) -> rusqlite::Result<()> {
        let caps = if self.capabilities { "s.capabilities" } else { "'[]'" };
        let mut query = db.prepare_cached(&format!(
            "SELECT c.place,c.generation,c.revision,s.session,s.epoch,s.heartbeat,s.unloaded,{caps}
             FROM core_counts c LEFT JOIN sessions s ON s.place=c.place"
        ))?;
        let mut rows = query.query([])?;
        while let Some(row) = rows.next()? {
            let name = row.get::<_, String>(0)?;
            let Some(signal) = self.senders.get(&name) else { continue };
            let caps = row.get::<_, Option<String>>(7)?.unwrap_or_default();
            let enabled = serde_json::from_str::<Vec<String>>(&caps)
                .is_ok_and(|v| v.iter().any(|s| s == "poll"));
            let next = Stamp {
                generation: row.get(1)?,
                revision: row.get(2)?,
                session: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
                epoch: row.get::<_, Option<i64>>(4)?.unwrap_or(-1),
                deadline: if row.get::<_, Option<bool>>(6)?.unwrap_or(true) {
                    0.0
                } else {
                    row.get::<_, Option<f64>>(5)?.unwrap_or_default() + timeout
                },
                enabled,
            };
            signal.send_if_modified(|stamp| {
                let changed = stamp.revision != next.revision || stamp.generation != next.generation
                    || stamp.session != next.session || stamp.epoch != next.epoch;
                *stamp = next;
                changed
            });
        }
        Ok(())
    }

    pub fn subscribe(&self, place: &str) -> Option<watch::Receiver<Stamp>> {
        let rx = self.senders.get(place)?.subscribe();
        self.refresh();
        Some(rx)
    }

    pub fn refresh(&self) {
        self.refresh.notify_one();
    }

    pub fn check_clock(&self, previous: &mut SystemTime) {
        let now = SystemTime::now();
        if self.saves.lock().unwrap().resume(*previous, now) {
            self.scan.notify_one();
            self.refresh();
        }
        *previous = now;
    }

    pub fn wake(&self, place: &str) {
        self.refresh();
        if let Some(signal) = self.senders.get(place) {
            // File changes need not produce a database write, e.g. restoring the local base.
            signal.send_modify(|_| {});
        }
    }

    fn record(&self, root: &Path, event: notify::Result<notify::Event>) {
        let mut batch = self.saves.lock().unwrap();
        match event {
            Ok(event) if event.need_rescan() => batch.overflow(),
            Err(_) => batch.overflow(),
            Ok(event) if matches!(event.kind, EventKind::Access(_)) => return,
            Ok(event) => {
                for file in event.paths {
                    if file.file_name().is_some_and(|name| name == "supervisor.stop" || name == "core-recover.json") {
                        self.stop.notify_one();
                        continue;
                    }
                    if file.file_name().is_some_and(|name| name == "index.sqlite3-wal") {
                        self.refresh();
                        continue;
                    }
                    let Ok(path) = file.strip_prefix(root) else { continue };
                    let mut parts = path.iter();
                    let Some(place) = parts.next().and_then(|v| v.to_str()) else { continue };
                    if !self.senders.contains_key(place) || parts.next().is_none_or(|v| v != "Files") {
                        continue;
                    }
                    let tail = parts.collect::<std::path::PathBuf>();
                    if tail.extension().is_some_and(|e| e == "luau") {
                        if batch.paths.len() >= 1024 {
                            batch.overflow();
                            break;
                        }
                        if let Some(relative) = tail.to_str() {
                            batch.paths.insert((place.to_owned(), relative.replace('\\', "/")));
                            self.wake(place);
                        }
                    }
                }
            }
        }
        if batch.full || !batch.paths.is_empty() {
            self.scan.notify_one();
        }
    }

    pub fn watch(self: &Arc<Self>, root: &Path, client: Client) -> notify::Result<notify::RecommendedWatcher> {
        let folder = root.join("studio");
        let directory = root.to_owned();
        let safety = self.clone();
        tokio::spawn(async move {
            let mut fingerprints = None;
            loop {
                let root = directory.clone();
                let result = tokio::task::spawn_blocking(move || safety_scan(&root, fingerprints)).await;
                let changed;
                (fingerprints, changed) = match result {
                    Ok(Ok((current, dirty))) => (Some(current), dirty),
                    _ => (None, true),
                };
                if changed {
                    safety.saves.lock().unwrap().full = true;
                    safety.scan.notify_one();
                }
                tokio::time::sleep(Duration::from_secs(30)).await;
            }
        });
        let events = self.clone();
        tokio::spawn(async move {
            loop {
                events.scan.notified().await;
                tokio::time::sleep(Duration::from_millis(30)).await;
                let pending = std::mem::take(&mut *events.saves.lock().unwrap());
                if !pending.full && pending.paths.is_empty() {
                    continue;
                }
                let request = json!({
                    "action":"scan","full":pending.full,"paths":&pending.paths,"rehash":pending.rehash
                });
                if client.call(request).await.0 != 200 {
                    events.saves.lock().unwrap().retry(pending);
                    events.scan.notify_one();
                    tokio::time::sleep(Duration::from_millis(250)).await;
                }
            }
        });
        let events = self.clone();
        std::fs::create_dir_all(&folder).map_err(notify::Error::io)?;
        // macOS names a changed file by its real path, such as /private/var for /var.
        #[cfg(unix)]
        let folder = folder.canonicalize().map_err(notify::Error::io)?;
        let prefix = folder.clone();
        let config = notify::Config::default().with_follow_symlinks(false);
        let mut watcher = notify::RecommendedWatcher::new(move |event| events.record(&prefix, event), config)?;
        watcher.watch(&folder, RecursiveMode::Recursive)?;
        let _ = watcher.watch(&root.join(".studio-workflow"), RecursiveMode::NonRecursive);
        Ok(watcher)
    }
}

type Fingerprints = BTreeMap<(String, String), (SystemTime, u64)>;

// The helper can be asleep and the native watcher can miss a replacement.
fn safety_scan(root: &Path, previous: Option<Fingerprints>) -> rusqlite::Result<(Fingerprints, bool)> {
    let db = Connection::open_with_flags(
        root.join(".studio-workflow/index.sqlite3"), OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    let studio = root.join("studio");
    let last_report = studio.join("sync-status.json").metadata().and_then(|m| m.modified()).ok();
    let mut current = BTreeMap::new();
    let mut query = db.prepare("SELECT place,path FROM file_bases")?;
    let mut rows = query.query([])?;
    while let Some(row) = rows.next()? {
        let (place, path): (String, String) = (row.get(0)?, row.get(1)?);
        if [&place, &path].iter().any(|p| Path::new(p).components()
            .any(|part| !matches!(part, std::path::Component::Normal(_)))) {
            continue;
        }
        let file = studio.join(&place).join("Files").join(&path);
        if let Ok(meta) = file.symlink_metadata() {
            if let Ok(modified) = meta.modified() {
                current.insert((place, path), (modified, meta.len()));
            }
        }
    }
    let dirty = match previous {
        Some(old) => old != current,
        None => current.values().any(|(at, _)| last_report.is_none_or(|last| *at >= last)),
    };
    Ok((current, dirty))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_rejected_scan_keeps_old_and_concurrent_paths_once_per_place() {
        let mut saves = Saves::default();
        let first = ("first".to_owned(), "example.luau".to_owned());
        let next = ("second".to_owned(), "example.luau".to_owned());
        saves.paths.insert(first.clone());
        let pending = std::mem::take(&mut saves);
        saves.paths.insert(next.clone());
        saves.retry(pending);
        let pending = std::mem::take(&mut saves);
        saves.paths.insert(first.clone());
        saves.retry(pending);
        assert!(saves.full);
        assert_eq!(saves.paths, BTreeSet::from([first, next]));
    }

    #[test]
    fn overflowing_retries_invalidate_fingerprints_until_the_scan_is_accepted() {
        let mut saves = Saves::default();
        for batch in 0..4 {
            let pending = std::mem::take(&mut saves);
            for file in 0..1024 {
                saves.paths.insert(("main".into(), format!("s{batch}_{file}.luau")));
            }
            saves.retry(pending);
            assert!(saves.paths.len() <= 2048);
            assert_eq!(saves.rehash, batch >= 2);
            assert!(saves.full);
        }
    }

    #[test]
    fn a_sleep_or_clock_reset_requests_a_full_scan_without_losing_locked_paths() {
        let before = SystemTime::UNIX_EPOCH + Duration::from_secs(3600);
        let mut saves = Saves::default();
        saves.paths.insert(("main".into(), "example.luau".into()));
        assert!(!saves.resume(before, before + Duration::from_secs(5)));
        assert!(!saves.full);
        for after in [before + Duration::from_secs(900), before - Duration::from_secs(120)] {
            saves.full = false;
            assert!(saves.resume(before, after));
            assert!(saves.full);
            assert_eq!(saves.paths.len(), 1);
        }
    }
}
