use notify::{EventKind, RecursiveMode, Watcher};
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::Duration;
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
}

pub struct Events {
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

    fn record(&self, root: &Path, event: notify::Result<notify::Event>) {
        let mut batch = self.saves.lock().unwrap();
        match event {
            Ok(event) if event.need_rescan() => batch.full = true,
            Err(_) => batch.full = true,
            Ok(event) if matches!(event.kind, EventKind::Access(_)) => return,
            Ok(event) => {
                for file in event.paths {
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
                            batch.full = true;
                            break;
                        }
                        if let Some(relative) = tail.to_str() {
                            batch.paths.insert((place.to_owned(), relative.replace('\\', "/")));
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
        std::fs::create_dir_all(&folder).map_err(notify::Error::io)?;
        let events = self.clone();
        tokio::spawn(async move {
            loop {
                events.scan.notified().await;
                tokio::time::sleep(Duration::from_millis(30)).await;
                let pending = std::mem::take(&mut *events.saves.lock().unwrap());
                if !pending.full && pending.paths.is_empty() {
                    continue;
                }
                let request = json!({"action":"scan","full":pending.full,"paths":pending.paths});
                if client.call(request).await.0 != 200 {
                    events.saves.lock().unwrap().full = true;
                    events.scan.notify_one();
                    tokio::time::sleep(Duration::from_millis(250)).await;
                }
            }
        });
        let events = self.clone();
        let prefix = folder.clone();
        let config = notify::Config::default().with_follow_symlinks(false);
        let mut watcher = notify::RecommendedWatcher::new(move |event| events.record(&prefix, event), config)?;
        watcher.watch(&folder, RecursiveMode::Recursive)?;
        let _ = watcher.watch(&root.join(".studio-workflow"), RecursiveMode::NonRecursive);
        Ok(watcher)
    }
}
