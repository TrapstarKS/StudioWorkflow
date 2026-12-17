//! The `replication_v1` envelope. Every refusal here happens before the place is read.

use super::transport::{MAX_CLIENTS, MAX_LATENCY_FRAMES, SERVER};
use crate::engine;
use serde_json::{Map, Value};
use std::path::PathBuf;

pub(crate) const KEY: &str = "replication_v1";
const MAX_STEPS: usize = 200;
const MAX_SECONDS: f64 = 3600.0;
const MIN_TIMEOUT: f64 = 0.1;

#[derive(Debug)]
pub(super) struct Request {
    pub(super) file: PathBuf,
    pub(super) clients: usize,
    pub(super) latency: u64,
    pub(super) steps: Vec<Step>,
}

#[derive(Debug)]
pub(super) enum Step {
    // the number as it was asked, for the report
    Wait { asked: Value, frames: u64 },
    // `world` 0 is the server, 1.. are the clients
    Run { code: String, world: usize, timeout: f64 },
}

fn only(object: &Map<String, Value>, allowed: &[&str], place: &str) -> Result<(), String> {
    match object.keys().find(|key| !allowed.contains(&key.as_str())) {
        Some(key) => Err(format!("{place} does not accept {key:?} in isolated replication; it takes {}", allowed.join(", "))),
        None => Ok(()),
    }
}

fn object<'a>(value: &'a Value, place: &str) -> Result<&'a Map<String, Value>, String> {
    value.as_object().ok_or_else(|| format!("{place} must be an object, not {value}"))
}

// as_u64 is None for booleans, fractions, negatives and for 1.0
fn integer(value: &Value, what: &str, low: u64, high: u64) -> Result<u64, String> {
    value.as_u64().filter(|number| (low..=high).contains(number)).ok_or_else(|| format!("{what} must be an integer from {low} to {high}, not {value}"))
}

fn seconds(value: &Value, what: &str, low: f64) -> Result<f64, String> {
    value.as_f64().filter(|number| (low..=MAX_SECONDS).contains(number)).ok_or_else(|| format!("{what} must be {low} to {MAX_SECONDS} seconds, not {value}"))
}

// A path that starts with two separators is read from another machine (`//server/share`) or is a device.
fn local_place(path: &str) -> Result<PathBuf, String> {
    if path.contains('\0') || path.strip_prefix(['/', '\\']).is_some_and(|rest| rest.starts_with(['/', '\\'])) {
        return Err("replication_v1.file must be on this machine, not a network or device path".into());
    }
    let file = PathBuf::from(path);
    let place = file.extension().and_then(|kind| kind.to_str()).is_some_and(|kind| kind.eq_ignore_ascii_case("rbxl") || kind.eq_ignore_ascii_case("rbxlx"));
    if !place {
        return Err(format!("replication_v1.file must be a .rbxl or .rbxlx file, not {}", file.display()));
    }
    if !file.is_file() {
        return Err(format!("no place file {}", file.display()));
    }
    Ok(file)
}

impl Request {
    /// `request` is the whole stdin object. The envelope must be its only field, so that no field of
    /// the shared Play is silently ignored.
    pub(super) fn parse(request: &Value) -> Result<Request, String> {
        let outer = object(request, "the request")?;
        only(outer, &[KEY], "the request around replication_v1")?;
        let body = object(outer.get(KEY).unwrap_or(&Value::Null), KEY)?;
        only(body, &["file", "replication", "steps"], KEY)?;

        let spec = object(body.get("replication").unwrap_or(&Value::Null), "replication")?;
        only(spec, &["mode", "clients", "latency_frames"], "replication")?;
        if spec.get("mode").and_then(Value::as_str) != Some("isolated") {
            return Err(format!("replication.mode must be \"isolated\", not {}", spec.get("mode").unwrap_or(&Value::Null)));
        }
        let clients = integer(spec.get("clients").unwrap_or(&Value::Null), "replication.clients", 1, MAX_CLIENTS as u64)? as usize;
        let latency = match spec.get("latency_frames") {
            Some(value) => integer(value, "replication.latency_frames", 0, MAX_LATENCY_FRAMES)?,
            None => 0,
        };

        let list = body.get("steps").and_then(Value::as_array).ok_or("replication_v1 needs steps, a list of run and wait")?;
        if !(1..=MAX_STEPS).contains(&list.len()) {
            return Err(format!("replication_v1 takes 1 to {MAX_STEPS} steps, not {}", list.len()));
        }
        let steps = list.iter().enumerate().map(|(index, step)| Step::parse(step, index + 1, clients)).collect::<Result<Vec<_>, _>>()?;

        let file = body.get("file").and_then(Value::as_str).filter(|path| !path.trim().is_empty())
            .ok_or("replication_v1.file must be the path of a local .rbxl or .rbxlx file")?;
        Ok(Request { file: local_place(file)?, clients, latency, steps })
    }
}

impl Step {
    fn parse(value: &Value, number: usize, clients: usize) -> Result<Step, String> {
        let place = format!("step {number}");
        let step = object(value, &place)?;
        if let Some(wait) = step.get("wait") {
            only(step, &["wait"], &format!("{place} (wait)"))?;
            let length = seconds(wait, &format!("{place}: wait"), 0.0)?;
            let frames = if length > 0.0 { (length * 60.0).round().max(1.0) as u64 } else { 0 };
            return Ok(Step::Wait { asked: wait.clone(), frames });
        }
        only(step, &["run", "on", "as", "timeout"], &place)?;
        let code = step.get("run").and_then(Value::as_str).filter(|code| !code.trim().is_empty() && !code.contains('\0'))
            .ok_or_else(|| format!("{place} needs run with Luau text, or wait with seconds"))?;
        let client = match step.get("on") {
            None => false,
            Some(Value::String(side)) if side == "server" => false,
            Some(Value::String(side)) if side == "client" => true,
            Some(other) => return Err(format!("{place}: on must be \"server\" or \"client\", not {other}")),
        };
        let world = match (client, step.get("as")) {
            (true, Some(number)) => integer(number, &format!("{place}: as"), 1, clients as u64)? as usize,
            (true, None) => 1,
            (false, Some(_)) => return Err(format!("{place}: as picks a client, so it needs on: \"client\"")),
            (false, None) => SERVER,
        };
        let timeout = match step.get("timeout") {
            Some(value) => seconds(value, &format!("{place}: timeout"), MIN_TIMEOUT)?,
            None => super::STEP_TIMEOUT,
        };
        if let Some(error) = engine::syntax_error(code) {
            return Err(format!("{place}: run is not valid Luau: {error}"));
        }
        Ok(Step::Run { code: code.to_string(), world, timeout })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    // any existing file with the right extension: validation never reads it
    fn place() -> PathBuf {
        let path = std::env::temp_dir().join(format!("studioworkflow-replication-request-{}.rbxlx", std::process::id()));
        std::fs::write(&path, "<roblox version=\"4\"></roblox>").unwrap();
        path
    }

    fn envelope(change: impl FnOnce(&mut Value)) -> Value {
        let mut body = json!({
            "file": place(),
            "replication": { "mode": "isolated", "clients": 2, "latency_frames": 3 },
            "steps": [{ "run": "return 1" }, { "run": "return 2", "on": "client", "as": 2, "timeout": 0.5 }, { "run": "return 3", "on": "client" }, { "wait": 0.05 }],
        });
        change(&mut body);
        json!({ "replication_v1": body })
    }

    #[test]
    fn a_complete_envelope_keeps_sides_defaults_and_frames() {
        let request = Request::parse(&envelope(|_| {})).unwrap();
        assert_eq!((request.clients, request.latency, request.steps.len()), (2, 3, 4));
        assert!(matches!(&request.steps[0], Step::Run { world: 0, timeout, .. } if *timeout == crate::play::replication::STEP_TIMEOUT));
        assert!(matches!(&request.steps[1], Step::Run { world: 2, timeout, .. } if *timeout == 0.5));
        assert!(matches!(&request.steps[2], Step::Run { world: 1, .. }));
        assert!(matches!(&request.steps[3], Step::Wait { frames: 3, asked } if *asked == json!(0.05)));
        let request = Request::parse(&envelope(|body| { body["replication"].as_object_mut().unwrap().remove("latency_frames"); })).unwrap();
        assert_eq!(request.latency, 0);
        let request = Request::parse(&envelope(|body| body["steps"] = json!([{ "wait": 0 }, { "wait": 0.001 }]))).unwrap();
        assert!(matches!((&request.steps[0], &request.steps[1]), (Step::Wait { frames: 0, .. }, Step::Wait { frames: 1, .. })));
    }

    #[test]
    fn counts_are_never_coerced_or_rounded() {
        for clients in [json!(null), json!(0), json!(9), json!(-1), json!(true), json!(1.5), json!(2.0), json!("2")] {
            let error = Request::parse(&envelope(|body| body["replication"]["clients"] = clients.clone())).unwrap_err();
            assert!(error.contains("replication.clients"), "{clients}: {error}");
        }
        for latency in [json!(null), json!(-1), json!(121), json!(true), json!(0.5), json!("1")] {
            let error = Request::parse(&envelope(|body| body["replication"]["latency_frames"] = latency.clone())).unwrap_err();
            assert!(error.contains("replication.latency_frames"), "{latency}: {error}");
        }
        for number in [json!(0), json!(3), json!(true), json!(1.5), json!("1")] {
            let error = Request::parse(&envelope(|body| body["steps"] = json!([{ "run": "return 1", "on": "client", "as": number }]))).unwrap_err();
            assert!(error.contains("step 1: as"), "{number}: {error}");
        }
    }

    #[test]
    fn fields_of_the_shared_play_are_refused_by_name() {
        for field in ["players", "profile_dir", "allow_http", "device", "perf", "strict_apis", "replication_v1"] {
            let error = Request::parse(&envelope(|body| body[field] = json!(true))).unwrap_err();
            assert!(error.contains(field), "{error}");
            let mut outer = envelope(|_| {});
            outer["file"] = json!("place.rbxl");
            assert!(Request::parse(&outer).unwrap_err().contains("\"file\""));
        }
        assert!(Request::parse(&envelope(|body| body["replication"]["seed"] = json!(1))).unwrap_err().contains("\"seed\""));
        assert!(Request::parse(&envelope(|body| body["replication"]["mode"] = json!("shared"))).unwrap_err().contains("replication.mode"));
    }

    #[test]
    fn steps_outside_the_contract_are_refused() {
        for (steps, part) in [
            (json!([]), "1 to 200"), (json!(null), "needs steps"), (json!([1]), "must be an object"),
            (json!([{ "capture": true }]), "\"capture\""), (json!([{}]), "needs run"), (json!([{ "run": " " }]), "needs run"), (json!([{ "run": "x\0y" }]), "needs run"),
            (json!([{ "run": "return 1", "wait": 1 }]), "\"run\""), (json!([{ "wait": true }]), "wait must be"),
            (json!([{ "wait": 3601 }]), "wait must be"), (json!([{ "wait": -1 }]), "wait must be"),
            (json!([{ "run": "return 1", "on": "edit" }]), "on must be"), (json!([{ "run": "return 1", "as": 1 }]), "as picks a client"),
            (json!([{ "run": "return 1", "on": "server", "as": 1 }]), "as picks a client"),
            (json!([{ "run": "return 1", "timeout": 0 }]), "timeout must be"), (json!([{ "run": "local = 1" }]), "not valid Luau"),
        ] {
            let error = Request::parse(&envelope(|body| body["steps"] = steps.clone())).unwrap_err();
            assert!(error.contains(part), "{steps}: {error}");
        }
    }

    #[test]
    fn a_broken_envelope_never_reads_as_a_missing_file_field() {
        for body in [json!(null), json!({}), json!([]), json!("x")] {
            let error = Request::parse(&json!({ "replication_v1": body })).unwrap_err();
            assert!(error != "file is required", "{error}");
        }
        for file in [json!(null), json!(""), json!("missing-place.rbxl"), json!("place.txt"), json!("\\\\host\\share\\a.rbxl"), json!("//host/share/a.rbxl"), json!("/\\host\\a.rbxl")] {
            let error = Request::parse(&envelope(|body| body["file"] = file.clone())).unwrap_err();
            assert!(error.contains("file") && error != "file is required", "{error}");
        }
    }
}
