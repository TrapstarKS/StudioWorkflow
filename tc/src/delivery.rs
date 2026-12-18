//! A DOM push has no acknowledgement. A script echo confirms only its own Source.
use serde_json::{Value, json};
use std::collections::BTreeSet;

const MAX_DETAILS: usize = 32;

pub(super) struct Delivery {
    events: usize,
    sources: usize,
    attempted: usize,
    confirmed: usize,
    scripts: Vec<Value>,
    missing: BTreeSet<String>,
    warnings: BTreeSet<String>,
    truncated: bool,
    pub(super) ended: bool,
}

impl Delivery {
    pub(super) fn new(events: usize, sources: usize) -> Self {
        Self {
            events, sources, attempted: 0, confirmed: 0, scripts: Vec::new(),
            missing: BTreeSet::new(), warnings: BTreeSet::new(), truncated: false, ended: false,
        }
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
            self.warnings.insert("Team Create reported a warning during the edit. Inspect the observer log.".into());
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
        let status = if self.ended {
            "session_ended"
        } else if !local_ok || !self.warnings.is_empty() {
            if changed { "partial" } else { "failed" }
        } else if changed {
            "unconfirmed"
        } else {
            "not_needed"
        };
        if changed || self.ended {
            self.warnings.insert("Delivery and save are unconfirmed. Inspect server state before any retry.".into());
        }
        result["local_ok"] = json!(local_ok);
        result["ok"] = json!(status == "not_needed");
        result["server_confirmed"] = json!(false);
        result["save_confirmed"] = json!(false);
        let mut batches = Vec::new();
        if changed {
            batches.push(json!({
                "batch":1, "events":self.events, "status":status, "server_confirmed":false,
                "sources":self.sources, "sources_confirmed":self.confirmed,
                "sources_unattempted": self.sources.saturating_sub(self.attempted),
            }));
        }
        result["delivery"] = json!({
            "status":status, "batches":batches, "retry_safe":false, "details_truncated":self.truncated,
        });
        if !self.scripts.is_empty() {
            result["scripts"] = Value::Array(self.scripts);
        }
        if !self.warnings.is_empty() {
            result["warnings"] = json!(self.warnings);
            result["sync_warnings"] = json!(self.warnings);
        }
    }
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
    }

    #[test]
    fn session_loss_preserves_partial_counts_and_known_properties_without_log_text() {
        let mut batch = Delivery::new(3, 4);
        batch.message("private-name was created without ColorMap: SurfaceAppearance.ColorMap is not replicated by this server", false);
        batch.script("a.luau", "applied", "confirmed");
        batch.script("b.luau", "rejected", "disconnected");
        batch.ended = true;
        let mut result = json!({});
        batch.finish(&mut result, true);
        assert_eq!(result["delivery"]["status"], "session_ended");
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
