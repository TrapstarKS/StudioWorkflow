//! One save on the existing client. Only the loopback transport has a request ID.

use crate::{Observer, Session, Status, api_write_ready, stopping};
use kiu_net::client::{SaveKind, SaveState, State};
use kiu_net::live::Mode;
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashSet;
use std::path::Path;
use std::sync::mpsc::Sender;
use std::time::{Duration, Instant};

const LIMIT: usize = 4096;
const DEADLINE: Duration = Duration::from_secs(35);
type Reply = Sender<(u16, Value)>;
/// The saved versions told what became of the uncertain request. It carries the fields of a save.
const SETTLED: &str = "save_settled";

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Ticket {
    op: String,
    place_id: u64,
    session: String,
    epoch: u64,
    request_id: String,
    #[serde(default)]
    sync_details: bool,
}

impl Ticket {
    pub fn parse(body: &Value) -> Result<Option<Self>, ()> {
        if body["op"] != "save_version" && body["op"] != SETTLED {
            return Ok(None);
        }
        let ticket = Self::deserialize(body).map_err(|_| ())?;
        if ticket.place_id == 0
            || (body.get("sync_details").is_some() && (!ticket.sync_details || ticket.op == SETTLED))
            || ticket.session.is_empty() || ticket.session.len() > 100
            || ticket.request_id.len() != 32
            || !ticket.request_id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err(());
        }
        Ok(Some(ticket))
    }

    pub fn response(&self, result: Outcome) -> (u16, Value) {
        let mut body = json!({
            "place_id": self.place_id, "session": self.session, "epoch": self.epoch,
            "request_id": self.request_id, "via": "team-create", "retryable": false,
            "receipt_confirmed": matches!(result, Outcome::Saved(_)),
        });
        let (state, code) = match result {
            Outcome::Saved(version) => {
                body["version"] = json!(version);
                body["state"] = json!("saved");
                return (200, body);
            }
            Outcome::Settled => {
                body["state"] = json!("settled");
                return (200, body);
            }
            Outcome::Blocked(code) => ("blocked", code),
            Outcome::Failed => ("failed", "save_refused"),
            Outcome::Unconfirmed(code) => ("unconfirmed", code),
        };
        body["state"] = json!(state);
        body["code"] = json!(code);
        (200, body)
    }

    fn current(&self, observer: &Observer, session: &Session, status: &Status) -> bool {
        let bridge = &observer.bridge;
        let client = &session.client;
        self.place_id == bridge.place_id() && self.place_id == client.place
            && self.session == bridge.session() && self.epoch == bridge.epoch()
            && status.value["place_id"] == self.place_id && status.value["session"] == self.session
            && status.value["epoch"] == self.epoch && status.value["state"] == "live"
            && status.value["mode"] == "edit" && status.value["bridge_error"].is_null()
            && matches!(client.state, State::Live) && matches!(client.mode(), Mode::Edit)
            && !observer.read_only && observer.initialized && observer.pause_until.is_none()
    }

    fn health(&self, observer: &Observer, status: &Status) -> Health {
        let Some(alias) = status.value["alias"].as_str() else { return Health::Wrong };
        let Some(health) = observer.bridge.health().read() else { return Health::Late };
        if !same_owner(&health["status"][alias], self.place_id, &self.session, self.epoch) {
            return Health::Wrong;
        }
        judge(health, alias, observer.sent.len())
    }
}

pub(crate) fn same_owner(value: &Value, place: u64, session: &str, epoch: u64) -> bool {
    value.get("place_id").is_none_or(|id| id.as_u64() == Some(place))
        && value.get("session").is_none_or(|s| s.as_str() == Some(session))
        && value.get("epoch").is_none_or(|e| e.as_u64() == Some(epoch))
        && value.get("mode").is_none_or(|m| m == "Edit")
        && value.get("plugin_version").is_none()
}

#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub(crate) enum Outcome {
    Saved(u64),
    Blocked(&'static str),
    Failed,
    Unconfirmed(&'static str),
    Settled,
}

fn empty(value: &Value) -> bool {
    value.as_array().is_some_and(Vec::is_empty)
}

pub(crate) fn clean_heartbeat(value: &Value, epoch: u64) -> bool {
    api_write_ready(value) && value["epoch"].as_u64() == Some(epoch)
        && value.get("sync_pending").is_none_or(|n| n.as_u64() == Some(0))
        && empty(&value["operations"]) && empty(&value["sync_issues"])
        && empty(&value["package_exports"])
}

/// What the bridge says of the place. Late is no answer, or one from before the last heartbeat arrived.
#[derive(Debug, PartialEq, Eq)]
enum Health {
    Ready,
    Late,
    Wrong,
}

fn judge(mut health: Value, alias: &str, count: usize) -> Health {
    if healthy(&health, alias, count) {
        return Health::Ready;
    }
    let old = health["status"][alias]["heartbeat_age_seconds"].as_f64().is_some_and(|age| age >= 1.0);
    if old {
        health["status"][alias]["heartbeat_age_seconds"] = json!(0);
    }
    if old && healthy(&health, alias, count) { Health::Late } else { Health::Wrong }
}

fn healthy(health: &Value, alias: &str, count: usize) -> bool {
    let place = &health["status"][alias];
    health["ok"] == true && place["place"] == alias && place["state"] == "ready"
        && place["observer_version"] == crate::OBSERVER_VERSION
        && place["protocol_version"] == 3 && place["scripts"].as_u64() == Some(count as u64)
        && place["last_full_snapshot"].as_f64().is_some_and(|t| t > 0.0)
        && place["heartbeat_age_seconds"].as_f64().is_some_and(|age| (0.0..1.0).contains(&age))
        && place["restart_required"] == false && place["outbound_paused"] == false
        && place["sync_pending"].as_u64() == Some(0) && empty(&place["sync_issues"])
        && place["bridge_error"].is_null() && place["last_error"].is_null()
}

#[derive(Debug, PartialEq, Eq)]
struct SyncBlock(&'static str, Option<u64>);

impl SyncBlock {
    fn heartbeat(response: &Value) -> Self {
        for (field, reason) in [
            ("operations", "bridge_operations"), ("sync_issues", "sync_issues"),
            ("package_exports", "package_exports"),
        ] {
            if let Some(items) = response[field].as_array().filter(|items| !items.is_empty()) {
                return Self(reason, Some(items.len() as u64));
            }
        }
        match response["sync_pending"].as_u64() {
            Some(count) if count > 0 => Self("bridge_pending", Some(count)),
            _ => Self("heartbeat_not_ready", None),
        }
    }
}

fn sync_block(session: &mut Session, scanned: Option<u64>) -> Option<SyncBlock> {
    let client = &mut session.client;
    if scanned != Some(session.doc.version) {
        return Some(SyncBlock("unscanned_version", None));
    }
    if !session.doc.bridge_events.is_empty() {
        return Some(SyncBlock("bridge_events", Some(session.doc.bridge_events.len() as u64)));
    }
    if !client.unsynced.is_empty() {
        return Some(SyncBlock("unsynced", Some(client.unsynced.len() as u64)));
    }
    if client.degraded != 0 {
        return Some(SyncBlock("degraded", None));
    }
    if client.has_lacking() {
        return Some(SyncBlock("lacking", None));
    }
    let unconfirmed = client.unconfirmed();
    if unconfirmed != 0 {
        return Some(SyncBlock("unconfirmed", Some(unconfirmed as u64)));
    }
    let unsubmitted = client.drafts.has_unsubmitted();
    if !unsubmitted && client.has_events() {
        return Some(SyncBlock("client_events", None));
    }
    for id in client.drafts.ids() {
        if client.drafts.conflict(id) {
            return Some(SyncBlock("draft_conflict", None));
        }
        if client.drafts.awaiting_echo(id) {
            return Some(SyncBlock("draft_awaiting_echo", None));
        }
    }
    unsubmitted.then_some(SyncBlock("draft_unsubmitted", None))
}

// A late heartbeat delays dispatch. A receipt requires a heartbeat that began after it.
fn fresh(observer: &Observer) -> bool {
    observer.api_writable && observer.whole_heartbeat.elapsed() < Duration::from_secs(1)
}

struct Call {
    ticket: Ticket,
    reply: Reply,
    deadline: Instant,
    queued: Instant,
    attempt: Option<Attempt>,
    receipt: Option<(Instant, u64)>,
    sync: Option<SyncBlock>,
}

impl Call {
    fn interrupted(&self, reason: &'static str) -> Outcome {
        if self.attempt.is_some() { Outcome::Unconfirmed(reason) } else { Outcome::Blocked(reason) }
    }

    fn response(&self, result: Outcome) -> (u16, Value) {
        let (status, mut body) = self.ticket.response(result);
        if self.ticket.sync_details
            && matches!(result, Outcome::Blocked("sync_pending") | Outcome::Unconfirmed("sync_pending"))
            && let Some(SyncBlock(reason, count)) = &self.sync
        {
            let dispatch = match &self.attempt {
                None => "not_sent",
                Some(attempt) if attempt.sent.is_some() => "sent",
                Some(_) => "unknown",
            };
            body["sync"] = json!({"reason": reason, "dispatch": dispatch});
            if let Some(n) = count {
                body["sync"]["count"] = json!(n);
            }
        }
        (status, body)
    }

    fn receipt_after_heartbeat(&mut self, result: Option<Outcome>, heartbeat: Instant) -> Option<Outcome> {
        match (self.receipt, result) {
            (None, Some(Outcome::Saved(version))) => {
                self.receipt = Some((Instant::now(), version));
                None
            }
            (Some((observed, first)), Some(Outcome::Saved(version))) if first == version =>
                (heartbeat > observed).then_some(Outcome::Saved(version)),
            (Some(_), _) => Some(Outcome::Unconfirmed("receipt_changed")),
            (None, other) => other,
        }
    }

    fn advance(&mut self, session: &mut Session, observer: &Observer, status: &Status,
               stop: &Path, previous: Option<u64>) -> Option<Outcome> {
        if Instant::now() >= self.deadline {
            return Some(self.interrupted("timeout"));
        }
        if !self.ticket.current(observer, session, status) || stopping(stop) {
            return Some(self.interrupted("session_unavailable"));
        }
        if let Some(attempt) = &mut self.attempt {
            if !observer.save_ready || session.doc.version != attempt.doc_version
                || !session.doc.bridge_events.is_empty() || !session.client.unsynced.is_empty()
                || session.client.degraded != 0
            {
                return Some(Outcome::Unconfirmed("sync_changed"));
            }
            let result = attempt.observe(&session.client.save);
            let result = self.receipt_after_heartbeat(result, observer.whole_heartbeat)?;
            let saved = matches!(result, Outcome::Saved(_));
            let health = if saved { self.ticket.health(observer, status) } else { Health::Ready };
            if health == Health::Late {
                return None;
            }
            if saved
                && (health == Health::Wrong
                    || sync_block(session, observer.scanned_version).is_some()
                    || !self.ticket.current(observer, session, status)
                    || stopping(stop) || Instant::now() >= self.deadline)
            {
                return Some(Outcome::Unconfirmed("owner_unverified"));
            }
            return Some(result);
        }
        // Require a normal heartbeat *after* dequeue. Never solicit another delivery here.
        if observer.whole_heartbeat <= self.queued || !fresh(observer) {
            return None;
        }
        self.sync = if observer.save_ready {
            sync_block(session, observer.scanned_version)
        } else {
            Some(SyncBlock("heartbeat_not_ready", None))
        };
        if self.sync.is_some() {
            return Some(Outcome::Blocked("sync_pending"));
        }
        match self.ticket.health(observer, status) {
            Health::Ready => {}
            Health::Late => return None,
            Health::Wrong => return Some(Outcome::Blocked("bridge_not_ready")),
        }
        if sync_block(session, observer.scanned_version).is_some() || !self.ticket.current(observer, session, status)
            || stopping(stop) || Instant::now() >= self.deadline
        {
            return Some(Outcome::Blocked("preflight_changed"));
        }
        let client = &mut session.client;
        if !can_start(&client.save, previous) {
            return Some(Outcome::Blocked("save_state_busy"));
        }
        let attempt = self.attempt.insert(Attempt {
            started: Instant::now(), sent: None, previous, doc_version: session.doc.version,
        });
        let accepted = client.request_save().is_ok();
        attempt.submitted(accepted, &client.save)
    }
}

fn can_start(state: &SaveState, previous: Option<u64>) -> bool {
    match state {
        SaveState::Idle => true,
        SaveState::Done { kind: SaveKind::Save, version: Some(v) } => Some(*v) == previous && *v > 0,
        _ => false,
    }
}

struct Attempt {
    started: Instant,
    sent: Option<Instant>,
    previous: Option<u64>,
    doc_version: u64,
}

impl Attempt {
    fn submitted(&mut self, accepted: bool, state: &SaveState) -> Option<Outcome> {
        if accepted {
            return self.observe(state);
        }
        Some(if can_start(state, self.previous) {
            Outcome::Blocked("client_refused")
        } else if matches!(state, SaveState::Failed(_)) {
            Outcome::Failed
        } else {
            Outcome::Unconfirmed("request_uncertain")
        })
    }

    fn observe(&mut self, state: &SaveState) -> Option<Outcome> {
        match state {
            SaveState::Pending { kind: SaveKind::Save, sent: None } if self.sent.is_none() => None,
            SaveState::Pending { kind: SaveKind::Save, sent: Some(stamp) }
                if *stamp >= self.started && *stamp <= Instant::now() && self.sent.is_none_or(|s| s == *stamp) =>
            {
                self.sent = Some(*stamp);
                None
            }
            SaveState::Done { kind: SaveKind::Save, version: Some(v) }
                if self.sent.is_some() && *v > self.previous.unwrap_or(0) => Some(Outcome::Saved(*v)),
            // A string alone cannot distinguish refusal from a transport timeout after acceptance.
            SaveState::Failed(_) => Some(Outcome::Unconfirmed("save_failed")),
            _ => Some(Outcome::Unconfirmed("ambiguous_receipt")),
        }
    }
}

#[derive(Default)]
pub(crate) struct Saves {
    pending: Option<Call>,
    settling: Option<(Ticket, Reply)>,
    seen: HashSet<String>,
    completed: Option<Instant>,
    previous: Option<u64>,
    uncertain: bool,
    partial: bool,
}

impl Saves {
    pub fn overlaps(&self, accepted: Instant) -> bool {
        self.pending.is_some() || self.completed.is_some_and(|end| accepted < end)
    }

    pub fn disconnected(&mut self) {
        self.interrupt("session_lost");
        // A new replica replaces local edits. IDs, the version floor and uncertainty belong to the process.
        self.partial = false;
    }

    // A later clean heartbeat cannot establish delivery of an omitted instance property.
    pub fn partial_edit(&mut self) {
        self.partial = true;
        self.interrupt("partial_edit");
    }

    // A late receipt from a pending request could be mistaken for the next save's receipt.
    fn settle(&mut self, state: &mut SaveState) -> Outcome {
        if self.pending.is_some() || matches!(state, SaveState::Pending { .. }) {
            return Outcome::Blocked("save_state_busy");
        }
        if let SaveState::Done { version, .. } = state {
            self.previous = self.previous.max(*version);
        }
        *state = SaveState::Idle;
        self.uncertain = false;
        Outcome::Settled
    }

    pub fn enqueue(&mut self, ticket: Ticket, accepted: Instant, reply: Reply) {
        if ticket.op == SETTLED {
            self.settling = Some((ticket, reply));
            return;
        }
        // Never evict an ID while this observer can still receive a replay.
        let reason = if self.uncertain {
            "prior_save_uncertain"
        } else if self.partial {
            "partial_edit"
        } else if self.seen.len() >= LIMIT {
            "request_limit"
        } else if !self.seen.insert(ticket.request_id.clone()) {
            "replay"
        } else if self.overlaps(accepted) {
            "save_busy"
        } else {
            self.pending = Some(Call {
                ticket, reply, deadline: accepted + DEADLINE, queued: Instant::now(),
                attempt: None, receipt: None, sync: None,
            });
            return;
        };
        let _ = reply.send(ticket.response(Outcome::Blocked(reason)));
    }

    pub fn advance(&mut self, session: &mut Session, observer: &Observer, status: &Status, stop: &Path) {
        if let Some((ticket, reply)) = self.settling.take() {
            let result = if ticket.current(observer, session, status) {
                self.settle(&mut session.client.save)
            } else {
                Outcome::Blocked("session_unavailable")
            };
            let _ = reply.send(ticket.response(result));
        }
        if let Some(call) = &mut self.pending
            && let Some(result) = call.advance(session, observer, status, stop, self.previous)
        {
            self.finish(result);
        }
    }

    pub fn interrupt(&mut self, reason: &'static str) {
        if let Some(call) = &self.pending {
            self.finish(call.interrupted(reason));
        }
    }

    pub fn interrupt_sync(&mut self, response: &Value) {
        if let Some(call) = &mut self.pending {
            call.sync = Some(SyncBlock::heartbeat(response));
            self.interrupt("sync_pending");
        }
    }

    fn finish(&mut self, result: Outcome) {
        if let Some(call) = self.pending.take() {
            match result {
                Outcome::Saved(version) => self.previous = Some(version),
                Outcome::Unconfirmed(_) => self.uncertain = true,
                _ => {}
            }
            if call.reply.send(call.response(result)).is_err() && matches!(result, Outcome::Saved(_)) {
                self.uncertain = true;
            }
            self.completed = Some(Instant::now());
        }
    }
}

impl Drop for Saves {
    fn drop(&mut self) {
        self.interrupt("session_lost");
    }
}

#[cfg(test)]
#[path = "save_tests.rs"]
mod tests;
