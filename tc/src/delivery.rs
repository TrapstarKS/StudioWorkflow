//! A DOM push has no acknowledgement. A script echo confirms only its own Source.
use kiu_net::client::Client;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::Duration;

const MAX_DETAILS: usize = 32;
const MAX_NAMED: usize = 8;
const REMINDER: &str = "Delivery and save are unconfirmed. Inspect server state before any retry.";

pub(super) struct Delivery {
    events: usize,
    sources: usize,
    attempted: usize,
    confirmed: usize,
    scripts: Vec<Value>,
    missing: BTreeSet<String>,
    warnings: BTreeSet<String>,
    truncated: bool,
    /// Why the session ended during this write.
    pub(super) ended: Option<&'static str>,
    stages: Value,
}

impl Delivery {
    pub(super) fn new(events: usize, sources: usize) -> Self {
        Self {
            events, sources, attempted: 0, confirmed: 0, scripts: Vec::new(),
            missing: BTreeSet::new(), warnings: BTreeSet::new(), truncated: false, ended: None,
            stages: json!({}),
        }
    }

    /// The stages after the run: what entered the outgoing queue from place `from` on, what of it left this
    /// computer, and what never entered it. Nothing here says that the server kept an edit.
    pub(super) fn queue(&mut self, client: &Client, from: u64, removals: u64) {
        let (queued, left) = client.outgoing();
        let edits = queued.saturating_sub(from);
        let gone = left.saturating_sub(from).min(edits);
        self.stages["queued"] = json!(edits);
        self.stages["left"] = json!(gone);
        if client.removals > removals {
            self.stages["removed"] = json!(client.removals - removals);
        }
        if gone < edits {
            let waiting: Vec<String> = client.waiting(from).take(MAX_NAMED).map(short).collect();
            self.stages["not_left"] = json!(waiting);
        }
        if let Some(first) = client.held.first() {
            self.stages["omitted"] = json!(client.held.len());
            self.stages["first_error"] = json!({"target": short(&first.target), "reason": short(&first.reason)});
            if let Some(property) = &first.property {
                self.stages["first_error"]["property"] = json!(property);
            }
        }
    }

    pub(super) fn time(&mut self, stage: &str, took: Duration) {
        self.stages[stage] = json!(took.as_millis() as u64);
    }

    pub(super) fn script(&mut self, file: &str, outcome: &str, message: &str) {
        self.attempted += 1;
        self.confirmed += usize::from(outcome == "applied");
        if self.scripts.len() < MAX_DETAILS {
            self.scripts.push(json!({
                "file": file, "outcome": outcome, "message": message, "source_confirmed": outcome == "applied",
            }));
        } else {
            self.truncated = true;
        }
    }

    pub(super) fn message(&mut self, message: &str, warning: bool) {
        // Names and source text may also occur in these messages. Return only reflected members.
        if let Some((before, _)) = message.rsplit_once(" is not replicated") {
            let member = before.split_whitespace().next_back()
                .and_then(|word| word.rsplit_once('.'))
                .filter(|(class, member)| class.len() <= 96 && member.len() <= 96
                    && kiu_core::reflect::prop(class, member).is_some())
                .map(|(class, member)| format!("{class}.{member}"))
                .unwrap_or_else(|| "unknown".into());
            if self.missing.len() < MAX_DETAILS {
                self.missing.insert(member);
            } else {
                self.truncated = true;
            }
        } else if message.contains("not replicated") || message.contains("was created without") {
            self.warnings.insert("A property was not replicated. Check the server schema.".into());
        } else if warning {
            self.warnings.insert("Team Create reported a warning during the edit. Inspect first_error and the observer log.".into());
        }
    }

    pub(super) fn finish(mut self, result: &mut Value, mutation: bool) {
        let changed = mutation || self.events > 0 || self.sources > 0;
        let local_ok = result["ok"].as_bool().unwrap_or(true);
        if !self.missing.is_empty() {
            self.warnings.insert("Properties in not_replicated were not sent. Check *Content support for SurfaceAppearance maps.".into());
            result["not_replicated"] = json!(self.missing);
        }
        if self.sources > self.confirmed {
            self.warnings.insert("Some Source commits were unconfirmed or not attempted. Check scripts and drafts.".into());
        }
        if let Some(existing) = result["warnings"].as_array() {
            self.warnings.extend(existing.iter().filter_map(Value::as_str).map(str::to_owned));
        }
        let status = if self.ended.is_some() {
            "session_ended"
        } else if !local_ok || !self.warnings.is_empty() {
            if changed { "partial" } else { "failed" }
        } else if changed {
            "unconfirmed"
        } else {
            "not_needed"
        };
        let sync_warnings = json!(self.warnings);
        if changed || self.ended.is_some() {
            self.warnings.insert(REMINDER.into());
        }
        result["local_ok"] = json!(local_ok);
        result["ok"] = json!(status == "not_needed");
        result["server_confirmed"] = json!(false);
        result["save_confirmed"] = json!(false);
        let mut batches = Vec::new();
        if changed {
            let mut batch = json!({
                "batch":1, "events":self.events, "status":status, "server_confirmed":false,
                "sources":self.sources, "sources_confirmed":self.confirmed,
                "sources_unattempted": self.sources.saturating_sub(self.attempted),
            });
            if let (Value::Object(batch), Value::Object(stages)) = (&mut batch, self.stages) {
                batch.extend(stages);
            }
            batches.push(batch);
        }
        result["delivery"] = json!({
            "status":status, "batches":batches, "retry_safe":false, "details_truncated":self.truncated,
        });
        if let Some(reason) = self.ended {
            result["delivery"]["end_reason"] = json!(reason);
        }
        if !self.scripts.is_empty() {
            result["scripts"] = Value::Array(self.scripts);
        }
        if !self.warnings.is_empty() {
            result["warnings"] = json!(self.warnings);
        }
        // The reminder is in `warnings`. Here it would only say it again.
        if sync_warnings != json!([]) {
            result["sync_warnings"] = sync_warnings;
        }
    }
}

fn short(text: impl AsRef<str>) -> String {
    text.as_ref().chars().take(200).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_completion_and_source_echo_cannot_confirm_dom_or_save() {
        let mut batch = Delivery::new(200, 1);
        batch.script("a.luau", "applied", "confirmed");
        let mut result = json!({"ok":true, "changed_instances":50});
        batch.finish(&mut result, true);
        assert_eq!(result["local_ok"], true);
        assert_eq!(result["ok"], false);
        assert_eq!(result["save_confirmed"], false);
        assert_eq!(result["delivery"]["status"], "unconfirmed");
        assert_eq!(result["delivery"]["batches"][0]["sources_confirmed"], 1);
        assert_eq!(result["delivery"]["batches"][0]["server_confirmed"], false);
        assert_eq!(result["warnings"], json!([REMINDER]));
        assert_eq!(result["sync_warnings"], Value::Null, "the reminder is said once");
    }

    #[test]
    fn session_loss_preserves_partial_counts_and_known_properties_without_log_text() {
        let mut batch = Delivery::new(3, 4);
        batch.message("private-name was created without ColorMap: SurfaceAppearance.ColorMap is not replicated by this server", false);
        batch.script("a.luau", "applied", "confirmed");
        batch.script("b.luau", "rejected", "disconnected");
        batch.ended = Some("timeout");
        let mut result = json!({});
        batch.finish(&mut result, true);
        assert_eq!(result["delivery"]["status"], "session_ended");
        assert_eq!(result["delivery"]["end_reason"], "timeout");
        assert_eq!(result["delivery"]["batches"][0]["sources_unattempted"], 2);
        assert_eq!(result["not_replicated"][0], "SurfaceAppearance.ColorMap");
        assert!(!result.to_string().contains("private-name"));
        assert_eq!(result["ok"], false);
    }

    #[test]
    fn no_changes_needed_is_distinct_from_ignored_writes() {
        for ok in [true, false] {
            let mut result = json!({"ok":ok});
            Delivery::new(0, 0).finish(&mut result, false);
            assert_eq!(result["ok"], ok);
            assert_eq!(result["delivery"]["batches"], json!([]));
        }
    }
}
