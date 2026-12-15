//! The localhost protocol `observer.luau` speaks to the bridge (protocol version 3).

use serde_json::{Value, json};
use std::fmt;
use std::time::{Duration, Instant};

const BATCH_BYTES: usize = 450_000;
const CHUNKED_RECORD_BYTES: usize = 700_000;
const CHUNK_BYTES: usize = 199_999;
const MAX_RECORD_BYTES: usize = 16_000_000;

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

pub struct Bridge {
    agent: ureq::Agent,
    endpoint: String,
    key: String,
    place_id: u64,
    tag: String,
    session: String,
    sessions: u64,
    epoch: u64,
    snapshot_id: String,
    snapshots: u64,
    requests: u64,
}

impl Bridge {
    pub fn new(port: u16, key: String, place_id: u64, tag: String) -> Self {
        let agent: ureq::Agent = ureq::Agent::config_builder()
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
            epoch: 0,
            snapshot_id: String::new(),
            snapshots: 0,
            requests: 0,
        }
    }

    // each Team Create connection is a new observer session for the bridge
    pub fn new_session(&mut self) {
        self.sessions += 1;
        self.session = format!("{}-s{}", self.tag, self.sessions);
        self.epoch = 0;
    }


    pub fn new_snapshot(&mut self) {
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
        let body = payload.to_string();
        let (timeout, window) = if endpoint == "/snapshot/finish" { (55, 120) } else { (8, 55) };
        let deadline = Instant::now() + Duration::from_secs(window);
        let decoded: Value = loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining < Duration::from_secs(1) {
                return Err(Failure::Transport(format!("{endpoint}: retry deadline exceeded")));
            }
            match self.send(endpoint, &body, Duration::from_secs(timeout).min(remaining)) {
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
                    let value: Value = serde_json::from_str(&text).map_err(|_| Failure::Protocol(format!("{endpoint}: invalid server response")))?;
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
        if payload.get("snapshot_id").is_some()
            && decoded.get("snapshot_id").and_then(Value::as_str).is_some_and(|s| s != self.snapshot_id)
        {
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
        Ok(decoded)
    }

    // single best-effort attempt, for shutdown
    pub fn post_quiet(&mut self, endpoint: &str, payload: Value) -> Result<(), String> {
        let payload = self.envelope(endpoint, payload);
        self.send(endpoint, &payload.to_string(), Duration::from_secs(3)).map(|_| ())
    }

    pub fn send_batches(&mut self, endpoint: &str, records: &[Value]) -> Result<(), Failure> {
        let mut batch: Vec<Value> = Vec::new();
        let mut bytes = 0;
        for record in records {
            let serialized = record.to_string();
            let length = serialized.len();
            if length > MAX_RECORD_BYTES {
                eprintln!("[warn] skipping {}: script record exceeds the 16 MB bridge limit", record["path"]);
                continue;
            }
            if bytes + length > BATCH_BYTES && !batch.is_empty() {
                self.post(endpoint, json!({ "scripts": std::mem::take(&mut batch) }))?;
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
            batch.push(record.clone());
            bytes += length;
        }
        if !batch.is_empty() {
            self.post(endpoint, json!({ "scripts": batch }))?;
        }
        Ok(())
    }
}

/// Pieces of at most `limit` bytes, split on char boundaries.
pub fn split_utf8(text: &str, limit: usize) -> Vec<&str> {
    let mut pieces = Vec::new();
    let mut rest = text;
    while !rest.is_empty() {
        let mut end = rest.len().min(limit);
        while !rest.is_char_boundary(end) {
            end -= 1;
        }
        pieces.push(&rest[..end]);
        rest = &rest[end..];
    }
    pieces
}
