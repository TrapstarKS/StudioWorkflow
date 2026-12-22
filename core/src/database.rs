use crate::worker::{error, Reply};
use rusqlite::{params, Connection, OptionalExtension, Result, TransactionBehavior};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::time::{SystemTime, UNIX_EPOCH};

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64()
}

pub fn install(db: &mut Connection, init: &Value) -> Result<()> {
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    tx.execute_batch(include_str!("metrics.sql"))?;
    for alias in init["places"].as_object().expect("validated places").keys() {
        if tx.execute("INSERT OR IGNORE INTO core_counts(place) VALUES(?)", [alias])? == 0 {
            continue;
        }
        tx.execute("INSERT OR REPLACE INTO core_flags
            SELECT place,path,valid,valid AND coalesce(json_extract(metadata,'$.script_guid'),'')<>''
            FROM (SELECT place,path,metadata,coalesce(json_extract(metadata,'$.instance_id'),'')<>''
                  AND NOT coalesce(json_extract(metadata,'$.ambiguous'),0) AS valid
                  FROM scripts WHERE place=?)", [alias])?;
        tx.execute("UPDATE core_counts SET (total,eligible,identified)=(
            SELECT count(*),coalesce(sum(eligible),0),coalesce(sum(identified),0)
            FROM core_flags WHERE place=?1) WHERE place=?1", [alias])?;
    }
    for table in ["operations", "package_exports", "outbound_control", "sessions", "autosync",
                  "file_bases", "file_identities", "leases", "deferred_edits"] {
        if !tx.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)",
                         [table], |r| r.get::<_, bool>(0))? {
            continue;
        }
        if table == "sessions" {
            tx.execute_batch(
                "CREATE TRIGGER IF NOT EXISTS core_sessions_invalidation AFTER UPDATE OF expected ON sessions
                 WHEN OLD.expected>=0 AND NEW.expected<0
                 BEGIN UPDATE core_counts SET revision=revision+1,generation=generation+1 WHERE place=NEW.place; END;"
            )?;
        }
        let wake = matches!(table, "operations" | "package_exports" | "outbound_control" | "sessions");
        for action in ["INSERT", "UPDATE", "DELETE"] {
            let row = if action == "DELETE" { "OLD" } else { "NEW" };
            let target = if table == "outbound_control" {
                format!("({row}.scope='' OR place={row}.scope)")
            } else {
                format!("place={row}.place")
            };
            let change = match (table, action) {
                ("sessions", "UPDATE") => " OF complete,epoch,session,mode,unloaded,inventory_id",
                ("operations", "UPDATE") => " OF state,observed,epoch",
                _ => "",
            };
            let when = if table == "sessions" && action == "UPDATE" {
                "WHEN OLD.mode<>NEW.mode OR OLD.complete<>NEW.complete OR OLD.epoch<>NEW.epoch
                 OR OLD.session<>NEW.session OR OLD.unloaded<>NEW.unloaded OR OLD.inventory_id<>NEW.inventory_id"
            } else { "" };
            let increment = if wake { ",generation=generation+1" } else { "" };
            tx.execute_batch(&format!(
                "CREATE TRIGGER IF NOT EXISTS core_{table}_{action} AFTER {action}{change} ON {table} {when}
                 BEGIN UPDATE core_counts SET revision=revision+1{increment} WHERE {target}; END;"
            ))?;
        }
    }
    tx.commit()
}

pub fn alias<'a>(init: &'a Value, id: &Value) -> Option<&'a str> {
    let id = id.as_u64()?;
    init["places"].as_object()?.iter().find_map(|(name, value)| {
        (value.as_u64() == Some(id)).then_some(name.as_str())
    })
}

pub fn handle(db: &mut Connection, init: &Value, dependencies: bool, request: &Value) -> Result<Option<Reply>> {
    let p = &request["payload"];
    match request["action"].as_str() {
        Some(endpoint @ ("/heartbeat" | "/snapshot/batch")) => observe(db, init, dependencies, endpoint, p),
        _ => Ok(None),
    }
}

pub fn console_connection(path: &std::path::Path) -> Result<Connection> {
    let db = Connection::open(path)?;
    db.busy_timeout(std::time::Duration::from_secs(3))?;
    db.execute_batch("PRAGMA synchronous=NORMAL;")?;
    Ok(db)
}

pub fn console(db: &mut Connection, init: &Value, payload: &Value) -> Result<Reply> {
    let Some(place) = alias(init, &payload["place_id"]) else {
        return Ok(error(400, "Place is not allowlisted"));
    };
    let (Some(source @ ("edit" | "server" | "client")), Some(lines)) =
        (payload["source"].as_str(), payload["lines"].as_array()) else {
        return Ok(error(400, "Invalid console batch"));
    };
    if lines.len() > 500 {
        return Ok(error(400, "Invalid console batch"));
    }
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    {
        let mut insert = tx.prepare_cached("INSERT INTO console(place,at,source,level,text) VALUES(?,?,?,?,?)")?;
        for line in lines {
            let Some(text) = line["text"].as_str() else {
                return Ok(error(400, "Invalid console line"));
            };
            let level = match line["level"].as_str() {
                Some(l @ ("info" | "warning" | "error")) => l,
                _ => "output",
            };
            insert.execute(params![place, line["at"].as_f64().unwrap_or_else(now), source,
                                   level, text.chars().take(4000).collect::<String>()])?;
        }
        if let Some(n) = payload["dropped"].as_u64().filter(|n| *n > 0) {
            let text = format!("[StudioWorkflow] {n} console lines were dropped (Studio printed faster than they could be sent)");
            insert.execute(params![place, now(), source, "warning", text])?;
        }
    }
    let seq: i64 = tx.query_row("SELECT coalesce(max(seq),0) FROM console", [], |r| r.get(0))?;
    tx.execute("DELETE FROM console WHERE place=?1 AND seq <= (
        SELECT seq FROM console WHERE place=?1 ORDER BY seq DESC LIMIT 1 OFFSET 5000)", [place])?;
    tx.commit()?;
    Ok((200, json!({"ok":true,"seq":seq})))
}

// Python and Rust can format floating point numbers differently. Do not mint a second receipt.
fn canonical(value: &Value) -> bool {
    match value {
        Value::Array(a) => a.iter().all(canonical),
        Value::Object(o) => o.keys().is_sorted() && o.values().all(canonical),
        Value::Number(n) => n.is_i64() || n.is_u64(),
        _ => true,
    }
}

fn request_hash(endpoint: &str, payload: &Value) -> Option<String> {
    if !canonical(payload) {
        return None;
    }
    let mut hash = Sha256::new();
    hash.update(endpoint.as_bytes());
    hash.update(b"\n");
    hash.update(serde_json::to_vec(payload).ok()?);
    Some(format!("{:x}", hash.finalize()))
}

// An unsupported case returns None before commit. The shared transaction then sees the original state.
fn observe(db: &mut Connection, init: &Value, dependencies: bool, endpoint: &str, p: &Value) -> Result<Option<Reply>> {
    let (Some(place), Some(session), Some(id), Some(epoch), Some(hash)) = (
        alias(init, &p["place_id"]), p["session"].as_str(), p["request_id"].as_str(),
        p["epoch"].as_i64(), request_hash(endpoint, p)
    ) else { return Ok(None) };
    if p["protocol_version"] != 3 || init["minimum_observer_protocol"].as_u64().is_some_and(|n| n > 3)
        || p["mode"] != "Edit" || epoch < 0 || p.get("capabilities").is_some()
        || !(1..=100).contains(&session.chars().count()) || !(1..=100).contains(&id.chars().count())
        || p["snapshot_incomplete"] == true || p.get("plugin_transport_error").is_some()
        || p.get("operation_limit").is_some_and(|v| !v.as_u64().is_some_and(|n| (1..=16).contains(&n)))
    {
        return Ok(None);
    }

    let snapshot = endpoint == "/snapshot/batch";
    if !snapshot && p.get("snapshot_id").is_some() {
        return Ok(None);
    }
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let time = now();
    let inventory: Option<String> = tx.query_row(
        "SELECT inventory_id FROM sessions WHERE place=?1 AND session=?2 AND epoch=?3
         AND complete=?7 AND expected>=0 AND mode='Edit' AND unloaded=0 AND protocol_version=3
         AND (?7 OR snapshot_id=?8)
         AND heartbeat>?4 AND heartbeat<=?5 AND plugin_transport_error IS NULL
         AND NOT EXISTS(SELECT 1 FROM retired_sessions WHERE place=?1 AND session=?2)
         AND NOT EXISTS(SELECT 1 FROM request_results WHERE place=?1 AND session=?2 AND epoch=?3 AND request_id=?6)",
        params![place, session, epoch, time-init["timeout"].as_f64().unwrap_or(20.0), time, id,
                !snapshot, p["snapshot_id"].as_str()],
        |row| row.get(0),
    ).optional()?;
    let Some(inventory) = inventory.filter(|s| !s.is_empty()) else { return Ok(None) };
    let mut receipt = if snapshot {
        let Some(records) = p["scripts"].as_array() else { return Ok(None) };
        let mut stage = tx.prepare_cached("INSERT OR REPLACE INTO staging VALUES(?,?,?,?)")?;
        for raw in records {
            let Some(record) = simple_record(raw) else { return Ok(None) };
            stage.execute(params![place, session, record["path"].as_str(), record.to_string()])?;
        }
        json!({"ok":true, "snapshot_id":p["snapshot_id"]})
    } else {
        let Some(body) = delivery(&tx, p, place, session, epoch, time, dependencies)? else {
            return Ok(None);
        };
        body
    };
    receipt["epoch"] = json!(epoch);
    receipt["_inventory_id"] = json!(inventory);
    tx.execute("UPDATE operations SET state='uncertain',result=? WHERE place=? AND state='delivered'
        AND coalesce(activity_at,delivered_at,created)<?", params![
        r#"{"error":"Delivery has no confirmation; waiting for a fresh observation or result","delivery":"uncertain"}"#,
        place, time-30.0])?;
    tx.execute("UPDATE sessions SET heartbeat=? WHERE place=?", params![time, place])?;
    tx.execute("DELETE FROM request_results WHERE rowid IN (
        SELECT rowid FROM request_results WHERE created<? ORDER BY created LIMIT 64)", [time-120.0])?;
    tx.execute("INSERT INTO request_results VALUES(?,?,?,?,?,?,?,?)",
        params![place, session, epoch, id, endpoint, hash, receipt.to_string(), time])?;
    tx.commit()?;
    receipt.as_object_mut().unwrap().remove("_inventory_id");
    Ok(Some((200, receipt)))
}

fn simple_record(raw: &Value) -> Option<Value> {
    let path = raw["path"].as_str()?;
    if !path.ends_with(".luau") || raw.get("native_path").is_some_and(|n| !n.is_null())
        || !raw["metadata"].is_object() || raw["metadata"].get("script_guid").is_some()
        || !path.bytes().all(|c| c.is_ascii_alphanumeric() || b" _-./".contains(&c)) {
        return None;
    }
    for part in path.split('/') {
        let stem = part.split('.').next()?.to_ascii_lowercase();
        if part.is_empty() || part.ends_with(['.', ' ']) || matches!(stem.as_str(), "con" | "prn" | "aux" | "nul")
            || stem.starts_with("com") || stem.starts_with("lpt") {
            return None;
        }
    }
    Some(json!({"path":path, "metadata":raw["metadata"], "instance_path":raw["instance_path"].as_str()?,
                "source":raw["source"].as_str()?, "native_path":null, "sync_status":raw["sync_status"].as_str()?}))
}

fn delivery(tx: &Connection, p: &Value, place: &str, session: &str, epoch: i64,
            time: f64, dependencies: bool) -> Result<Option<Value>> {
    if p["package_exports"] == true && tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM package_exports WHERE place=? AND state IN ('requested','delivered'))",
        [place], |r| r.get::<_, bool>(0),
    )? {
        return Ok(None);
    }
    let pauses: Vec<String> = tx.prepare_cached(
        "SELECT reason FROM outbound_control WHERE scope IN ('',?) AND paused=1 ORDER BY scope")?
        .query_map([place], |r| r.get(0))?.collect::<Result<_>>()?;
    let mut jobs = vec![];
    if pauses.is_empty() {
        let job = tx.query_row(
            "SELECT * FROM operations WHERE place=? AND session=? AND epoch=? AND state='queued' ORDER BY created LIMIT 1",
            params![place, session, epoch], job_json,
        ).optional()?;
        if let Some(job) = job {
            let path = job["path"].as_str().unwrap_or_default();
            if p.get("operation_limit").is_some_and(|v| v != 1) || path.contains('~')
                || job["created"].as_f64().unwrap_or_default() < time - 30.0
                || (dependencies && job["depends_on"] != "[]")
                || job.to_string().len() + 256 > 600_000
            {
                return Ok(None);
            }
            let eligible: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM scripts WHERE place=? AND path=? AND source=?
                 AND json_extract(metadata,'$.instance_id')=? AND NOT coalesce(json_extract(metadata,'$.ambiguous'),0))",
                params![place, path, job["baseline"].as_str(), job["instance_id"].as_str()], |r| r.get(0),
            )?;
            if !eligible {
                return Ok(None);
            }
            if tx.execute("UPDATE operations SET state='delivered',delivered_at=?1,activity_at=?1
                WHERE id=?2 AND state='queued'", params![time, job["id"].as_str()])? != 1 {
                return Ok(None);
            } else {
                jobs.push(job);
            }
        }
    }
    let issues: Vec<String> = tx.prepare_cached(
        "SELECT path||': '||detail FROM autosync WHERE place=? AND state='blocked' ORDER BY path LIMIT 3")?
        .query_map([place], |r| r.get(0))?.collect::<Result<_>>()?;
    Ok(Some(json!({
        "ok":true, "complete":true, "operations":jobs, "package_exports":[],
        "snapshot_required":false, "restart_required":false, "outbound_paused":!pauses.is_empty(),
        "pause_reason":pauses.into_iter().filter(|v| !v.is_empty()).collect::<Vec<_>>().join("; "),
        "sync_issues":issues
    })))
}

fn job_json(row: &rusqlite::Row<'_>) -> Result<Value> {
    use rusqlite::types::ValueRef;
    let mut object = serde_json::Map::new();
    for (index, name) in row.as_ref().column_names().into_iter().enumerate() {
        let value = match row.get_ref(index)? {
            ValueRef::Null => Value::Null,
            ValueRef::Integer(n) => Value::from(n),
            ValueRef::Real(n) => Value::from(n),
            ValueRef::Text(_) => Value::String(row.get(index)?),
            ValueRef::Blob(_) => return Err(rusqlite::Error::InvalidQuery),
        };
        object.insert(name.into(), value);
    }
    Ok(Value::Object(object))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn console_waits_for_short_writes_and_rolls_back_malformed_batches() -> Result<()> {
        let mut db = console_connection(std::path::Path::new(":memory:"))?;
        let setting = |name: &str| db.query_row(name, [], |r| r.get::<_, i64>(0));
        assert_eq!(setting("PRAGMA busy_timeout")?, 3000);
        assert_eq!(setting("PRAGMA synchronous")?, 1);
        db.execute_batch("CREATE TABLE console(seq INTEGER PRIMARY KEY,place TEXT,at REAL,source TEXT,level TEXT,text TEXT);")?;
        let init = json!({"places":{"main":1}});
        let mut payload = json!({"place_id":1,"source":"edit","lines":[{"text":"first"},{}]});
        assert_eq!(console(&mut db, &init, &payload)?.0, 400);
        payload["lines"][1] = json!({"text":"second"});
        let (status, reply) = console(&mut db, &init, &payload)?;
        assert_eq!(status, 200);
        assert_eq!(reply["seq"], 2);
        Ok(())
    }

    #[test]
    fn simple_paths_are_a_subset_of_workspace_paths() {
        let mut record = json!({"instance_path":"S.X","source":"return 1","metadata":{},"sync_status":"Bridge"});
        for path in ["../x.luau", "A//x.luau", "C:/x.luau", "NUL.luau", "com9/a.luau", "a./x.luau", "a~1.luau"] {
            record["path"] = json!(path);
            assert!(simple_record(&record).is_none());
        }
        record["path"] = json!("S/X.luau");
        assert_eq!(simple_record(&record).unwrap()["source"], "return 1");
    }

    #[test]
    fn counters_track_replacements_and_rollback() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch("
            CREATE TABLE scripts(place TEXT,path TEXT,metadata TEXT,source TEXT,PRIMARY KEY(place,path));
            CREATE TABLE autosync(place TEXT,path TEXT,state TEXT);
            CREATE TABLE package_exports(place TEXT,state TEXT,created REAL);
            INSERT INTO scripts VALUES('main','x','{}','original');")?;
        let init = json!({"places":{"main":1,"hub":2}});
        install(&mut db, &init)?;
        let counts = |cx: &Connection| cx.query_row(
            "SELECT total,eligible,identified FROM core_counts WHERE place='main'", [],
            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?, r.get::<_, i64>(2)?))
        );
        assert_eq!(counts(&db)?, (1, 0, 0));
        for recursive in [false, true] {
            db.pragma_update(None, "recursive_triggers", recursive)?;
            let tx = db.transaction()?;
            let metadata = json!({"instance_id":"id","script_guid":"guid"});
            tx.execute("INSERT OR REPLACE INTO scripts VALUES('main','x',?,'new')", [metadata.to_string()])?;
            assert_eq!(counts(&tx)?, (1, 1, 1));
            tx.execute("DELETE FROM scripts", [])?;
            assert_eq!(counts(&tx)?, (0, 0, 0));
            tx.rollback()?;
            assert_eq!(counts(&db)?, (1, 0, 0));
        }
        install(&mut db, &init)?;
        assert_eq!(counts(&db)?, (1, 0, 0));
        Ok(())
    }
}
