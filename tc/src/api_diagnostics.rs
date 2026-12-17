//! Evaluate the engine snapshot before the legacy report drops rows and locations.

use serde_json::{Value, json};

const MAX_ITEMS: usize = 8;
const MAX_SITES: usize = 2;
const SCOPE: &str = "Recorded gaps only. Streaming and local MemoryStore behavior can go unreported.";

pub fn enabled(request: &Value) -> Result<bool, String> {
    match request.get("strict_apis") {
        None => Ok(false),
        Some(Value::Bool(flag)) => Ok(*flag),
        _ => Err("strict_apis must be a boolean".into()),
    }
}

pub fn probe_complete(probe: &Value) -> bool {
    probe["finished"] == true && probe.get("value").is_some() && probe.get("error").is_none()
}

fn script_at(site: &str) -> Option<&str> {
    let (name, line) = site.rsplit_once(':')?;
    let valid_name = !matches!(name.trim(), "" | "?" | "<unknown>") && name.trim() == name;
    (valid_name && !line.starts_with('0') && line.bytes().all(|b| b.is_ascii_digit())
        && line.parse::<u32>().is_ok_and(|n| n > 0)).then_some(name)
}

fn reason(kind: &str) -> &'static str {
    match kind {
        "stub" | "default-only" | "write-ignored" => "unemulated",
        "event-unwired" | "callback-unused" => "stimulus_unknown",
        _ => "unknown_kind",
    }
}

#[derive(Default)]
struct Samples<'a> {
    helper: u64,
    generic: bool,
    sites: Vec<(&'a str, u64)>,
}

// The pin samples at most 64 uses across eight locations. Validate the whole map before truncating.
fn visit_samples<'a>(row: &'a Value, count: u64, helper: Option<&str>, mut visit: impl FnMut(&'a str, u64)) -> Option<u64> {
    let mut helpers = 0;
    let Some(raw) = row.get("scripts") else { return Some(0) };
    let entries = raw.as_object().filter(|entries| entries.len() <= 8)?;
    let mut total = 0u64;
    for (site, value) in entries {
        let n = value.as_u64().filter(|n| *n > 0)?;
        total = total.checked_add(n)?;
        if total > count.min(64) {
            return None;
        }
        if site != "engine" && Some(script_at(site)?) == helper {
            helpers += n;
            continue;
        }
        visit(site, n);
    }
    Some(helpers)
}

fn samples<'a>(row: &'a Value, count: u64, helper: Option<&str>) -> Option<Samples<'a>> {
    let mut result = Samples::default();
    result.helper = visit_samples(row, count, helper, |site, n| {
        result.generic |= site == "engine";
        result.sites.push((site, n));
    })?;
    result.sites.sort_unstable_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(b.0)));
    result.sites.truncate(MAX_SITES);
    Some(result)
}

fn field<'a>(row: &'a Value, name: &str) -> Option<&'a str> {
    row[name].as_str().filter(|text| !text.trim().is_empty())
}

fn gap_fields(row: &Value) -> Option<(&str, &str, &str, u64)> {
    Some((field(row, "class")?, field(row, "member")?, field(row, "kind")?, row["count"].as_u64().filter(|n| *n > 0)?))
}

// Do not certify a prefix-based exclusion if the helper cannot account for the entire row.
pub(super) fn gap_key(row: &Value, excluded: bool) -> Option<(&str, &str, &str, u64)> {
    if ["class", "member", "kind"].iter().any(|&k| row[k].as_str().is_some_and(|s| s.len() > 1024))
        || row["scripts"].as_object().is_some_and(|s| s.len() > 8 || s.keys().any(|site| site.len() > 4096))
    {
        return None;
    }
    let (class, member, kind, count) = gap_fields(row)?;
    let helpers = visit_samples(row, count, Some(super::HELPER), |_, _| {})?;
    if excluded && (helpers != count || reason(kind) == "unknown_kind") {
        return None;
    }
    Some((class, member, kind, count))
}

pub(super) fn fired_count(snapshot: &Value) -> Option<usize> {
    snapshot["events_fired"].as_array()
        .filter(|names| names.iter().all(|name| name.as_str().is_some_and(|s| !s.trim().is_empty())))
        .map(Vec::len)
}

pub fn no_play() -> Value {
    json!({"status":"inconclusive", "coverage":"unavailable", "reason":"edit_without_play"})
}

pub fn inspect(snapshot: &Value, helper: Option<&str>, complete: bool, limit: usize) -> Value {
    let Some(rows) = snapshot["gaps"].as_array() else {
        return json!({"status":"inconclusive", "coverage":"unavailable", "reason":"missing_snapshot"});
    };
    let limit = limit.min(MAX_ITEMS);
    let mut failures = 0;
    let mut uncertain = 0;
    let mut excluded = 0;
    let mut invalid = 0;
    let mut items = Vec::new();
    let mut pending = Vec::new();
    for row in rows {
        let Some((class, member, kind, count)) = gap_fields(row) else {
            invalid += 1;
            continue;
        };
        let Some(Samples { helper: helpers, sites, generic }) = samples(row, count, helper) else {
            invalid += 1;
            continue;
        };
        let kind_reason = reason(kind);
        if helpers == count && sites.is_empty() && kind_reason != "unknown_kind" {
            excluded += 1;
            continue;
        }
        let why = if helpers > 0 && sites.is_empty() && kind_reason != "unknown_kind" {
            "incomplete_attribution"
        } else {
            kind_reason
        };
        let target = if why == "unemulated" {
            failures += 1;
            &mut items
        } else {
            uncertain += 1;
            &mut pending
        };
        if target.len() == limit {
            continue;
        }
        let shown: Vec<Value> = sites.iter().map(|(site, n)| {
            json!({"location":super::clip(site, 160), "samples":n})
        }).collect();
        let sampled = sites.iter().fold(helpers, |sum, (_, n)| sum.saturating_add(*n));
        let mut item = json!({
            "class":super::clip(class, 96), "member":super::clip(member, 96), "kind":super::clip(kind, 64),
            "reason":why, "count":count, "sites":shown,
            "attribution":if sites.is_empty() { "unavailable" } else if !generic && sampled == count { "complete" } else { "partial" }
        });
        if helpers > 0 {
            item["helper_samples"] = json!(helpers);
        }
        target.push(item);
    }
    items.extend(pending.into_iter().take(limit - items.len()));
    let fired = fired_count(snapshot);
    let status = if failures > 0 {
        "fail"
    } else if uncertain > 0 || invalid > 0 || !complete || fired.is_none() {
        "inconclusive"
    } else {
        "pass"
    };
    json!({
        "status":status, "coverage":"partial", "scope":SCOPE, "complete":complete,
        "failures":failures, "uncertain":uncertain, "invalid_rows":invalid,
        "excluded_helper_rows":excluded, "fired_names":fired,
        "event_suppression":"by name, suppressed row count unknown",
        "omitted":failures + uncertain - items.len(), "items":items
    })
}

pub fn attach(report: &mut Value, diagnostics: Value) {
    let status = diagnostics["status"].as_str().unwrap_or("inconclusive");
    if status != "pass" {
        report["ok"] = json!(false);
        let note = format!("API diagnostics {status}");
        report["summary"] = match report["summary"].as_str() {
            Some(summary) => json!(format!("{summary}; {note}")),
            None => json!(note),
        };
    }
    report["api_diagnostics"] = diagnostics;
}

pub fn aggregate(runs: &[Value]) -> Value {
    let mut failed = 0;
    let mut uncertain = 0;
    for run in runs {
        match run["api_diagnostics"]["status"].as_str() {
            Some("pass") => {}
            Some("fail") => failed += 1,
            _ => uncertain += 1,
        }
    }
    let status = if failed > 0 { "fail" } else if uncertain > 0 || runs.is_empty() { "inconclusive" } else { "pass" };
    json!({
        "status":status, "coverage":"partial", "scope":SCOPE, "failed_runs":failed,
        "inconclusive_runs":uncertain, "details":"runs[].api_diagnostics"
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn review(rows: Value, limit: usize) -> Value {
        inspect(&json!({"gaps":rows, "events_fired":[]}), Some("play_test"), true, limit)
    }

    #[test]
    fn opt_in_is_boolean_and_does_not_select_a_clock() {
        assert!(!enabled(&json!({})).unwrap());
        for value in [true, false] {
            let request = json!({"strict_apis":value});
            assert_eq!(enabled(&request).unwrap(), value);
            assert!(!crate::play::wanted(&request));
        }
        for value in [json!(null), json!(1), json!("false"), json!({})] {
            assert!(enabled(&json!({"strict_apis":value})).is_err());
        }
    }

    #[test]
    fn failure_beyond_the_cut_is_counted_and_shown_first() {
        let mut rows = vec![json!({"class":"A","member":"Changed","kind":"event-unwired","count":99}); 10];
        rows.push(json!({"class":"B","member":"Lookup","kind":"stub","count":2,"scripts":{"step:1":2}}));
        rows.push(json!({"class":"B","member":"Flag","kind":"write-ignored","count":1}));
        let report = review(json!(rows), 1);
        assert_eq!(report["status"], "fail");
        assert_eq!(report["failures"], 2);
        assert_eq!(report["uncertain"], 10);
        assert_eq!(report["omitted"], 11);
        assert_eq!(report["items"][0]["member"], "Lookup");
        assert_eq!(report["items"][0]["sites"][0]["location"], "step:1");
        let capped = review(json!(rows), 500);
        assert_eq!(capped["items"].as_array().unwrap().len(), MAX_ITEMS);
        assert_eq!(capped["items"][1]["attribution"], "unavailable");
    }

    #[test]
    fn helper_samples_cannot_hide_later_or_mixed_use() {
        let mut row = json!({"kind":"default-only","class":"A","member":"Flag","count":64,"scripts":{"play_test:1":64}});
        assert_eq!(review(json!([row]), 1)["status"], "pass");
        row["count"] = json!(65);
        let partial = review(json!([row]), 1);
        assert_eq!(partial["status"], "inconclusive");
        assert_eq!(partial["items"][0]["reason"], "incomplete_attribution");
        row["scripts"] = json!({"play_test:1":60,"play_test:Other:1":1,"step:2":2,"step:3":1});
        let mixed = review(json!([row]), 1);
        assert_eq!(mixed["status"], "fail");
        let item = &mixed["items"][0];
        assert_eq!(item["count"], 65);
        assert_eq!(item["helper_samples"], 60);
        assert_eq!(item["attribution"], "partial");
        assert_eq!(item["sites"].as_array().unwrap().len(), MAX_SITES);
        assert_eq!(item["sites"][1]["location"], "play_test:Other:1");
    }

    #[test]
    fn classify_only_literal_pin_labels_and_keep_generic_engine_origin() {
        for (kind, status, why) in [
            ("stub", "fail", "unemulated"),
            ("default-only", "fail", "unemulated"),
            ("write-ignored", "fail", "unemulated"),
            ("event-unwired", "inconclusive", "stimulus_unknown"),
            ("callback-unused", "inconclusive", "stimulus_unknown"),
            ("stub-extra", "inconclusive", "unknown_kind"),
            ("new-default-only", "inconclusive", "unknown_kind"),
            ("write-ignored ", "inconclusive", "unknown_kind"),
            ("EVENT-UNWIRED", "inconclusive", "unknown_kind"),
            ("fallback", "inconclusive", "unknown_kind"),
        ] {
            let row = json!({"class":"A","member":"Flag","kind":kind,"count":1,"scripts":{"engine":1}});
            let report = review(json!([row]), 1);
            assert_eq!(report["status"], status, "{kind}");
            let item = &report["items"][0];
            assert_eq!(item["reason"], why);
            assert_eq!(item["sites"], json!([{"location":"engine","samples":1}]));
            assert_eq!(item["attribution"], "partial");
        }
        let unknown = json!({"class":"A","member":"Flag","kind":"stub-new","count":1,"scripts":{"play_test:1":1}});
        assert_eq!(review(json!([unknown]), 1)["status"], "inconclusive");
    }

    #[test]
    fn malformed_locations_and_counts_never_exclude_a_helper() {
        for samples in [
            json!({"play_test:1":1, "step:2":0}), json!({"play_test:1":1, "step:2":true}),
            json!({"play_test:1":1, "step:2":-1}), json!({"play_test:1":1, "step:2":0.2}),
            json!({"play_test:1":1, "step:2":1}), json!({"play_test:1":1, "play_test:2":u64::MAX}),
            json!({"play_test:1":1, "?":1}), json!({"play_test:1":2}),
            json!({"play_test:0":1}), json!({"play_test:+1":1}), json!({"play_test:-2":1}),
            json!({"play_test:":1}), json!({"play_test:4294967296":1}), json!({":2":1}),
            json!({"play_test":1}), json!([1]), Value::Null,
        ] {
            let row = json!({"class":"A","member":"Flag","kind":"stub","count":1,"scripts":samples});
            let report = review(json!([row]), 1);
            assert_eq!(report["status"], "inconclusive", "{samples}");
            assert_eq!(report["excluded_helper_rows"], 0);
            assert_eq!(report["invalid_rows"], 1);
        }
        let mut row = json!({"class":"A","member":"Flag","kind":"stub","count":65,"scripts":{"play_test:1":65}});
        assert_eq!(review(json!([row]), 1)["invalid_rows"], 1);
        row["count"] = json!(9);
        let sites: serde_json::Map<String, Value> = (1..=9).map(|i| (format!("play_test:{i}"), json!(1))).collect();
        row["scripts"] = Value::Object(sites);
        assert_eq!(review(json!([row]), 1)["invalid_rows"], 1);
    }

    #[test]
    fn probe_requires_a_return_field_even_for_null() {
        assert!(probe_complete(&json!({"finished":true,"value":null})));
        assert!(probe_complete(&json!({"finished":true,"value":false})));
        for probe in [
            json!({"finished":true}), json!({"finished":false,"value":0}), json!({"value":0}),
            json!({"finished":true,"error":null,"value":0}), json!({"finished":true,"error":"failure"}),
        ] {
            assert!(!probe_complete(&probe));
        }
    }

    #[test]
    fn missing_data_and_unstimulated_events_cannot_pass() {
        let mut row = json!({"kind":"event-unwired","class":"A","member":"Loaded","count":1});
        for kind in ["event-unwired", "callback-unused", "unknown"] {
            row["kind"] = json!(kind);
            assert_eq!(review(json!([row]), 2)["status"], "inconclusive");
        }
        assert_eq!(review(json!([{}]), 2)["invalid_rows"], 1);
        assert_eq!(inspect(&Value::Null, None, true, 1)["coverage"], "unavailable");
        assert_eq!(inspect(&json!({"gaps":[]}), None, true, 1)["status"], "inconclusive");
        let stopped = inspect(&json!({"gaps":[], "events_fired":["Loaded"]}), None, false, 1);
        assert_eq!(stopped["status"], "inconclusive");
        assert_eq!(stopped["fired_names"], 1);
        let mut run = json!({"ok":true});
        attach(&mut run, stopped);
        assert_eq!(run["ok"], false);
        let failed = json!({"api_diagnostics":{"status":"fail"}});
        assert_eq!(aggregate(&[run, failed])["status"], "fail");
        let mut prior = json!({"ok":false});
        attach(&mut prior, review(json!([]), 1));
        assert_eq!(prior["ok"], false);
    }
}
