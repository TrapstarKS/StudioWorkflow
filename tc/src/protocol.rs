//! The localhost protocol `observer.luau` speaks to the bridge (protocol version 3).

use serde::Serialize;
use serde_json::{Value, json};
use std::fmt;
use std::time::{Duration, Instant};

const BATCH_BYTES: usize = 450_000;
const CHUNKED_RECORD_BYTES: usize = 700_000;
const CHUNK_BYTES: usize = 199_999;
const MAX_RECORD_BYTES: usize = 16_000_000;
// the bridge's limit on a whole request, envelope included
const MAX_BODY_BYTES: usize = 768 * 1024;
const SCRIPTS: &str = "{\"scripts\":[";
const DELETED: &str = "{\"deleted\":[";

/// A script record as the bridge takes it. It borrows the text, so a record is written once,
/// into the request that carries it.
#[derive(Serialize)]
pub struct Record<'a> {
    pub path: &'a str,
    pub instance_path: &'a str,
    pub source: &'a str,
    pub sync_status: &'static str,
    pub metadata: &'a Value,
}

// names the script and never quotes its text
fn too_large(path: &str) -> Failure {
    Failure::Protocol(format!("{path}: script record exceeds the 16 MB bridge limit; split it in Studio"))
}

// The bridge measures a record as Python's `json.dumps(record, ensure_ascii=False)` writes it,
// when it arrives and again when it stores it, a change and a snapshot alike. The stored record is
// the longer: it has `native_path`, null for a record of this observer. This is one without its
// values. The escapes are serde_json's; ", " and ": " stand where the observer's JSON has no space.
const STORED: &str = "{\"path\": , \"source\": , \"instance_path\": , \"metadata\": , \"native_path\": null, \"sync_status\": }";

// The least and the most a text's escapes allow cost no reading. Only a record the limit falls
// between has its text counted, and no JSON is written to measure one.
#[derive(Clone, Copy)]
enum Count {
    Least,
    Most,
    Exact,
}

// bytes an escape adds to the character it stands for
fn escape(byte: u8) -> usize {
    match byte {
        b'"' | b'\\' | 0x08 | 0x09 | 0x0a | 0x0c | 0x0d => 1,
        // \u00XX
        0x00..=0x1f => 5,
        _ => 0,
    }
}

fn text_bytes(text: &str, count: Count) -> usize {
    let escapes = match count {
        Count::Least => 0,
        // every byte a control character
        Count::Most => 5 * text.len(),
        Count::Exact => text.bytes().map(escape).sum::<usize>(),
    };
    2 + text.len() + escapes
}

fn value_bytes(value: &Value, count: Count) -> usize {
    match value {
        Value::Null | Value::Bool(true) => 4,
        Value::Bool(false) => 5,
        // the observer's metadata has none; Python writes an integer as serde_json does
        Value::Number(number) => number.to_string().len(),
        Value::String(text) => text_bytes(text, count),
        Value::Array(items) => 2 + 2 * items.len().saturating_sub(1) + items.iter().map(|item| value_bytes(item, count)).sum::<usize>(),
        Value::Object(members) => {
            let written: usize = members.iter().map(|(name, item)| text_bytes(name, count) + 2 + value_bytes(item, count)).sum();
            2 + 2 * members.len().saturating_sub(1) + written
        }
    }
}

fn stored_bytes(record: &Record<'_>, count: Count) -> usize {
    STORED.len()
        + text_bytes(record.path, count)
        + text_bytes(record.instance_path, count)
        + text_bytes(record.source, count)
        + text_bytes(record.sync_status, count)
        + value_bytes(record.metadata, count)
}

pub enum Failure {
    // outbound pause requested by the bridge
    Paused(f64),
    SnapshotRequired,
    Protocol(String),
    // bridge unreachable until the retry deadline
    Transport(String),
}

impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Failure::Paused(s) => write!(f, "bridge paused outbound work for {s:.0} s"),
            Failure::SnapshotRequired => write!(f, "bridge requires a fresh snapshot"),
            Failure::Protocol(m) => write!(f, "{m}"),
            Failure::Transport(m) => write!(f, "bridge unreachable: {m}"),
        }
    }
}

pub type Reply = Result<Value, Failure>;

/// Reads the bridge's `/health` from any thread.
#[derive(Clone)]
pub struct Health {
    agent: ureq::Agent,
    endpoint: String,
    key: String,
}

impl Health {
    pub fn read(&self) -> Option<Value> {
        let mut response = self.agent.get(format!("{}/health", self.endpoint))
            .config()
            .max_redirects(0)
            .timeout_global(Some(Duration::from_millis(500)))
            .build()
            .header("X-Studio-Workflow-Key", &self.key)
            .call().ok()?;
        if response.status().as_u16() != 200 {
            return None;
        }
        let text = response.body_mut().with_config().limit(1024 * 1024).read_to_string().ok()?;
        serde_json::from_str(&text).ok()
    }
}

pub struct Bridge {
    agent: ureq::Agent,
    endpoint: String,
    key: String,
    place_id: u64,
    tag: String,
    session: String,
    sessions: u64,
    released: bool,
    epoch: u64,
    snapshot_id: String,
    snapshots: u64,
    requests: u64,
    record_limit: usize,
    body_limit: usize,
}

impl Bridge {
    pub fn new(port: u16, key: String, place_id: u64, tag: String) -> Self {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            // The loopback bridge and its key must never go through a system proxy.
            .proxy(None)
            .http_status_as_error(false)
            .timeout_global(Some(Duration::from_secs(60)))
            .build()
            .into();
        Bridge {
            agent,
            endpoint: format!("http://127.0.0.1:{port}"),
            key,
            place_id,
            session: format!("{tag}-s0"),
            tag,
            sessions: 0,
            released: true,
            epoch: 0,
            snapshot_id: String::new(),
            snapshots: 0,
            requests: 0,
            record_limit: MAX_RECORD_BYTES,
            body_limit: MAX_BODY_BYTES,
        }
    }

    #[cfg(test)]
    pub fn limit_records(&mut self, bytes: usize) {
        self.record_limit = bytes;
    }

    #[cfg(test)]
    pub fn limit_bodies(&mut self, bytes: usize) {
        self.body_limit = bytes;
    }

    /// Refuses the whole set when the bridge would refuse one of its records for its size, as it
    /// arrives or as it is stored. Call it before the first request of a snapshot or of a flush,
    /// deletions included, so that nothing of a set the bridge cannot take whole is sent.
    pub fn refuse_oversized(&self, records: &[Record<'_>]) -> Result<(), Failure> {
        for record in records {
            let over = |count| stored_bytes(record, count) > self.record_limit;
            if over(Count::Most) && (over(Count::Least) || over(Count::Exact)) {
                return Err(too_large(record.path));
            }
        }
        Ok(())
    }

    pub fn session(&self) -> &str {
        &self.session
    }

    pub fn place_id(&self) -> u64 {
        self.place_id
    }

    pub fn health(&self) -> Health {
        Health { agent: self.agent.clone(), endpoint: self.endpoint.clone(), key: self.key.clone() }
    }

    pub fn epoch(&self) -> u64 {
        self.epoch
    }

    // each Team Create connection is a new observer session for the bridge
    pub fn new_session(&mut self) {
        self.sessions += 1;
        self.released = true;
        self.session = format!("{}-s{}", self.tag, self.sessions);
        self.epoch = 0;
    }


    pub fn new_snapshot(&mut self) {
        self.released = false;
        self.snapshots += 1;
        self.snapshot_id = format!("{}-snap{}", self.session, self.snapshots);
    }

    fn envelope(&mut self, endpoint: &str, mut payload: Value) -> Value {
        self.requests += 1;
        payload["place_id"] = json!(self.place_id);
        payload["session"] = json!(self.session);
        payload["protocol_version"] = json!(3);
        payload["request_id"] = json!(format!("{}-r{}", self.session, self.requests));
        payload["epoch"] = json!(self.epoch);
        payload["mode"] = json!("Edit");
        let snapshot = endpoint.starts_with("/snapshot/")
            || (endpoint == "/record/chunk" && payload.get("endpoint").and_then(Value::as_str) == Some("/snapshot/batch"));
        if snapshot {
            payload["snapshot_id"] = json!(self.snapshot_id);
        }
        payload
    }

    fn send(&self, endpoint: &str, body: &str, timeout: Duration) -> Result<(u16, String), String> {
        let url = format!("{}{}", self.endpoint, endpoint);
        let mut response = self
            .agent
            .post(&url)
            .config()
            .timeout_global(Some(timeout))
            .build()
            .header("X-Studio-Workflow-Key", &self.key)
            .content_type("application/json")
            .send(body)
            .map_err(|e| e.to_string())?;
        let status = response.status().as_u16();
        let text = response.body_mut().with_config().limit(64 * 1024 * 1024).read_to_string().map_err(|e| e.to_string())?;
        Ok((status, text))
    }

    pub fn post(&mut self, endpoint: &str, payload: Value) -> Reply {
        let payload = self.envelope(endpoint, payload);
        self.exchange(endpoint, &payload.to_string(), payload.get("snapshot_id").is_some())
    }

    // What ends a request that opens with a list: `]`, then the envelope's members. Also whether
    // the request names a snapshot.
    fn tail(&mut self, endpoint: &str) -> (String, bool) {
        let envelope = self.envelope(endpoint, json!({}));
        let snapshot = envelope.get("snapshot_id").is_some();
        // the envelope always has members, so its text is `{` and then those
        (format!("],{}", &envelope.to_string()[1..]), snapshot)
    }

    // `body` is `{"scripts":[` and the records
    fn post_scripts(&mut self, endpoint: &str, mut body: String) -> Result<(), Failure> {
        let (tail, snapshot) = self.tail(endpoint);
        body.push_str(&tail);
        self.exchange(endpoint, &body, snapshot).map(|_| ())
    }

    /// Removes `paths` in one request, as the bridge checks them together. Ok(false) means the
    /// request would pass the bridge's body limit and nothing was sent: a snapshot removes what it
    /// leaves out, so the caller sends one instead.
    pub fn delete(&mut self, paths: &[String]) -> Result<bool, Failure> {
        let (tail, _) = self.tail("/changes");
        // the request to the byte, escapes and envelope included, before any of it is written
        let bytes = DELETED.len() + tail.len() + paths.len().saturating_sub(1) + paths.iter().map(|path| text_bytes(path, Count::Exact)).sum::<usize>();
        if bytes > self.body_limit {
            return Ok(false);
        }
        let mut body = String::with_capacity(bytes);
        body.push_str(DELETED);
        for (index, path) in paths.iter().enumerate() {
            if index > 0 {
                body.push(',');
            }
            body.push_str(&serde_json::to_string(path).map_err(|_| Failure::Protocol("/changes: a deleted path could not be written".into()))?);
        }
        body.push_str(&tail);
        self.exchange("/changes", &body, false).map(|_| true)
    }

    // every attempt sends the same `body`, so the bridge answers a repeat from its request cache
    fn exchange(&self, endpoint: &str, body: &str, snapshot: bool) -> Reply {
        let (timeout, window) = if endpoint == "/snapshot/finish" { (55, 120) } else { (8, 55) };
        let deadline = Instant::now() + Duration::from_secs(window);
        let decoded: Value = loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining < Duration::from_secs(1) {
                return Err(Failure::Transport(format!("{endpoint}: retry deadline exceeded")));
            }
            match self.send(endpoint, body, Duration::from_secs(timeout).min(remaining)) {
                Err(error) => {
                    if Instant::now() + Duration::from_millis(200) >= deadline {
                        return Err(Failure::Transport(error));
                    }
                    std::thread::sleep(Duration::from_millis(200));
                    continue;
                }
                Ok((status, text)) if !(200..300).contains(&status) => {
                    return Err(Failure::Protocol(format!("{endpoint}: {status} {}", text.chars().take(300).collect::<String>())));
                }
                Ok((_, text)) => {
                    // the bridge answers with an object, whatever the request
                    let value = serde_json::from_str::<Value>(&text)
                        .ok()
                        .filter(Value::is_object)
                        .ok_or_else(|| Failure::Protocol(format!("{endpoint}: invalid server response")))?;
                    if value.get("retry") == Some(&Value::Bool(true)) {
                        let wait = value.get("retry_after_seconds").and_then(Value::as_f64).unwrap_or(0.2).clamp(0.1, 1.0);
                        std::thread::sleep(Duration::from_secs_f64(wait));
                        continue;
                    }
                    break value;
                }
            }
        };
        if decoded.get("epoch").and_then(Value::as_u64).is_some_and(|e| e != self.epoch) {
            return Err(Failure::SnapshotRequired);
        }
        if snapshot && decoded.get("snapshot_id").and_then(Value::as_str).is_some_and(|s| s != self.snapshot_id) {
            return Err(Failure::SnapshotRequired);
        }
        if endpoint == "/operation/result" && decoded.get("terminal") == Some(&Value::Bool(true)) && decoded.get("ok") == Some(&Value::Bool(true)) {
            return Ok(decoded);
        }
        if decoded.get("paused").or_else(|| decoded.get("pause")).is_some_and(|v| v.as_bool() == Some(true)) {
            let seconds = decoded.get("retry_after_seconds").or_else(|| decoded.get("retry_after")).and_then(Value::as_f64).unwrap_or(1.0);
            return Err(Failure::Paused(seconds));
        }
        let incomplete = decoded.get("complete") == Some(&Value::Bool(false))
            && matches!(endpoint, "/heartbeat" | "/changes" | "/snapshot/finish");
        if decoded.get("snapshot_required") == Some(&Value::Bool(true)) || incomplete {
            return Err(Failure::SnapshotRequired);
        }
        if decoded.get("ok") == Some(&Value::Bool(false)) {
            return Err(Failure::Protocol(format!("bridge rejected {endpoint}")));
        }
        // Inventory counts as sent on the bridge's own `"ok": true` and nothing less. The other
        // requests keep the plugin's rule: `/operation/chunk` is answered without an `ok`.
        let inventory = endpoint.starts_with("/snapshot/") || matches!(endpoint, "/changes" | "/record/chunk");
        if inventory && decoded.get("ok") != Some(&Value::Bool(true)) {
            return Err(Failure::Protocol(format!("{endpoint}: the bridge did not confirm the request")));
        }
        Ok(decoded)
    }

    pub fn release(&mut self) {
        if !self.released {
            self.released = true;
            let _ = self.post_quiet("/disconnect", json!({}));
        }
    }

    // single best-effort attempt, for shutdown
    pub fn post_quiet(&mut self, endpoint: &str, payload: Value) -> Result<(), String> {
        let payload = self.envelope(endpoint, payload);
        self.send(endpoint, &payload.to_string(), Duration::from_secs(3)).map(|_| ())
    }

    /// Ok means the bridge took every record, in order. A record it cannot take is an error, never
    /// left out: the caller counts as sent what this returns Ok for. The caller has measured the
    /// set with `refuse_oversized`; the bridge still has the last word, and its refusal ends here.
    pub fn send_batches(&mut self, endpoint: &str, records: &[Record<'_>]) -> Result<(), Failure> {
        // the request being filled, and the bytes of its records as the plugin counts a batch
        let mut body = String::new();
        let mut bytes = 0;
        for record in records {
            let serialized =
                serde_json::to_string(record).map_err(|_| Failure::Protocol(format!("{}: script record could not be written", record.path)))?;
            let length = serialized.len();
            if bytes + length > BATCH_BYTES && bytes > 0 {
                self.post_scripts(endpoint, std::mem::take(&mut body))?;
                bytes = 0;
            }
            if length > CHUNKED_RECORD_BYTES {
                let chunks = split_utf8(&serialized, CHUNK_BYTES);
                self.requests += 1;
                let transfer = format!("{}-t{}", self.session, self.requests);
                let total = chunks.len();
                for (index, text) in chunks.into_iter().enumerate() {
                    self.post(
                        "/record/chunk",
                        json!({ "endpoint": endpoint, "transfer": transfer, "position": index + 1, "total": total, "text": text }),
                    )?;
                }
                continue;
            }
            body.push_str(if bytes == 0 { SCRIPTS } else { "," });
            body.push_str(&serialized);
            bytes += length;
        }
        if bytes > 0 {
            self.post_scripts(endpoint, body)?;
        }
        Ok(())
    }
}

/// Pieces of at most `limit` bytes, split on char boundaries. A character wider than `limit`
/// stays whole.
pub fn split_utf8(text: &str, limit: usize) -> Vec<&str> {
    let mut pieces = Vec::new();
    let mut rest = text;
    while !rest.is_empty() {
        let mut end = rest.len().min(limit);
        while !rest.is_char_boundary(end) {
            end -= 1;
        }
        if end == 0 {
            end = rest.chars().next().map_or(rest.len(), char::len_utf8);
        }
        pieces.push(&rest[..end]);
        rest = &rest[end..];
    }
    pieces
}
