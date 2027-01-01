use crate::database::{alias, now};
use crate::events::Events;
use crate::worker::{error, retry, Client, Reply};
use axum::body::{to_bytes, Body};
use axum::extract::{ConnectInfo, State};
use axum::http::{header, Method, Request, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;
use subtle::ConstantTimeEq;
use tokio::sync::Semaphore;
use tokio::time::{timeout, timeout_at, Instant};

const MAX_BODY: usize = 768 * 1024;

pub struct App {
    pub key: String,
    pub init: Value,
    pub client: Client,
    pub events: Arc<Events>,
    pub slots: Semaphore,
    pub waits: Semaphore,
}

pub async fn handle(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request<Body>,
) -> Response {
    let (status, body) = dispatch(&app, peer, req).await;
    (StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR), Json(body)).into_response()
}

fn capacity<'a>(path: &str, requests: &'a Semaphore, waits: &'a Semaphore) -> &'a Semaphore {
    match path {
        "/poll" | "/wait" => waits,
        _ => requests,
    }
}

async fn dispatch(app: &App, peer: SocketAddr, req: Request<Body>) -> Reply {
    let (head, body) = req.into_parts();
    let keys = head.headers.get_all("x-studio-workflow-key");
    let mut headers = keys.iter();
    let auth = headers.next().is_some_and(|v| bool::from(v.as_bytes().ct_eq(app.key.as_bytes())))
        && headers.next().is_none();
    if !peer.ip().is_loopback() || !auth {
        let _ = timeout(Duration::from_secs(1), to_bytes(body, MAX_BODY)).await;
        return error(401, "Authentication required");
    }
    let path = head.uri.path();
    let instance_client = matches!(path, "/instance/request" | "/instance/status");
    let instances = app.init["instance_routes"] == true;
    let limit = capacity(path, &app.slots, &app.waits);
    let Ok(_permit) = limit.try_acquire() else {
        return if head.method == Method::POST && !instance_client && !matches!(path, "/console" | "/wait" | "/wake") {
            retry()
        } else {
            error(503, "Bridge busy")
        };
    };
    if head.method == Method::GET {
        let query = head.uri.query().unwrap_or_default();
        let field = |key: &str| query.split('&').filter_map(|p| p.split_once('='))
            .find(|(k, _)| *k == key).map(|(_, v)| v);
        return match path {
            "/health" => {
                let mut routes = vec!["poll", "wait", "wake"];
                if instances {
                    routes.push("instances");
                }
                let mut health = json!({
                    "ok":true, "wakeup":{"available":false,"connections":0},
                    "code":app.init["code"], "routes":routes, "core":"rust"
                });
                if field("status") != Some("0") {
                    let (code, status) = app.client.call(json!({"action":"status"})).await;
                    if code != 200 { return (code, status); }
                    health["status"] = status;
                }
                (200, health)
            }
            "/status" => {
                let place = field("place");
                if place.is_some_and(|name| app.init["places"].get(name).is_none()) {
                    return error(400, "Unknown place");
                }
                let (code, status) = app.client.call(json!({
                    "action":"status", "place":place, "compact":field("compact")==Some("1")
                })).await;
                if code != 200 { return (code, status); }
                (200, json!({"ok":true, "status":status}))
            }
            "/wakeup" => error(503, "WebSocket wakeups unavailable; use HTTP polling"),
            _ => error(404, "Not found"),
        };
    }
    if head.method != Method::POST {
        return error(405, "Method not allowed");
    }
    let length = head.headers.get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok()).and_then(|v| v.parse::<usize>().ok()).unwrap_or(0);
    let open = instance_client || matches!(path, "/console" | "/wait" | "/wake" | "/poll");
    if !(1..=MAX_BODY).contains(&length) {
        return error(if open { 400 } else { 413 }, "Batch must be between 1 and 768 KiB");
    }
    let validation = if open { 400 } else { 409 };
    let Ok(Ok(bytes)) = timeout(Duration::from_secs(8), to_bytes(body, MAX_BODY)).await else {
        return error(validation, "Incomplete request");
    };
    let Ok(payload @ Value::Object(_)) = serde_json::from_slice(&bytes) else {
        return error(validation, "Expected an object payload");
    };
    match path {
        _ if !instances && (instance_client || path == "/instance/result") => error(409, "Unknown endpoint"),
        _ if instance_client => {
            let reply = app.client.call(json!({"action":"instance_client","path":path,"payload":payload})).await;
            if path == "/instance/request" && reply.1["state"] == "queued" {
                if let Some(place) = payload["place"].as_str() {
                    app.events.wake(place);
                }
            }
            reply
        }
        "/wait" => wait(app, payload).await,
        "/poll" => poll(app, payload).await,
        "/wake" => {
            let Some(name) = payload["place"].as_str().filter(|s| app.init["places"].get(*s).is_some())
                else { return error(400, "Unknown place") };
            app.events.wake(name);
            app.client.call(json!({"action":"wake","place":name})).await
        }
        "/console" | "/snapshot/start" | "/snapshot/batch" | "/snapshot/finish" |
        "/snapshot/manifest" | "/record/chunk" | "/changes" | "/heartbeat" | "/disconnect" |
        "/operation/result" | "/operation/results" | "/operation/chunk" | "/package/chunk" | "/instance/result" => {
            let result = app.client.call(json!({
                "action":path, "payload":payload, "peer":[peer.ip().to_string(), peer.port()]
            })).await;
            if path == "/instance/result" {
                if let Some(place) = alias(&app.init, &payload["place_id"]) {
                    app.events.wake(place);
                }
            } else if path != "/console" {
                app.events.refresh();
            }
            result
        }
        _ => error(409, "Unknown endpoint"),
    }
}

fn duration(body: &Value, field: &str, max: f64) -> Option<Duration> {
    let seconds = match body.get(field) {
        None => max,
        Some(v) => v.as_f64()?,
    };
    (0.0..=max).contains(&seconds).then(|| Duration::from_secs_f64(seconds))
}

struct WatchDisconnect<'a> {
    app: &'a App,
    place: &'a str,
    session: &'a str,
    epoch: i64,
    armed: bool,
}

impl Drop for WatchDisconnect<'_> {
    fn drop(&mut self) {
        if self.armed {
            let client = self.app.client.clone();
            let request = json!({"action":"disconnect_hint","place":self.place,
                                 "session":self.session,"epoch":self.epoch});
            tokio::spawn(async move { client.call(request).await });
        }
    }
}

async fn poll(app: &App, p: Value) -> Reply {
    let (Some(place), Some(generation), Some(epoch), Some(session), Some(limit)) = (
        alias(&app.init, &p["place_id"]), p["generation"].as_i64(), p["epoch"].as_i64(),
        p["session"].as_str(), duration(&p, "wait_seconds", 6.0),
    ) else { return error(400, "Invalid poll") };
    if p["protocol_version"] != 3 || p["mode"] != "Edit" || epoch < 0
        || !(1..=100).contains(&session.chars().count())
        || !p["request_id"].as_str().is_some_and(|id| (1..=100).contains(&id.chars().count())) {
        return error(400, "Invalid poll");
    }
    let mut rx = app.events.subscribe(place).expect("configured place");
    let mut guard = WatchDisconnect { app, place, session, epoch, armed: true };
    let deadline = Instant::now() + limit;
    let response = loop {
        let s = rx.borrow_and_update().clone();
        let (code, probe) = app.client.call(json!({"action":"poll_probe","payload":p})).await;
        if code != 200 || (!probe.is_null() && probe["fallback"] != true) {
            break (code, probe);
        }
        if probe.is_null() {
            if Instant::now() >= deadline {
                break (200, json!({"ok":true,"work":false,"generation":generation,"epoch":epoch}));
            }
            if let Ok(Err(_)) = timeout_at(deadline, rx.changed()).await {
                break error(503, "Bridge stopped");
            }
            continue;
        }
        if s.epoch != epoch || s.session != session || s.deadline <= now() {
            break (200, json!({"ok":true,"work":true,"generation":s.generation,"stale":true}));
        }
        if !s.enabled {
            break error(409, "Poll was not negotiated");
        }
        let work = s.generation != generation;
        if work || Instant::now() >= deadline {
            break (200, json!({"ok":true,"work":work,"generation":s.generation,"epoch":epoch}));
        }
        if let Ok(Err(_)) = timeout_at(deadline, rx.changed()).await {
            break error(503, "Bridge stopped");
        }
    };
    guard.armed = false;
    response
}

async fn wait(app: &App, mut payload: Value) -> Reply {
    if payload.get("timeout_seconds").is_none() {
        payload["timeout_seconds"] = json!(20);
    }
    let (Some(name), Some(limit)) = (payload["place"].as_str(), duration(&payload, "timeout_seconds", 25.0))
        else { return error(400, "Invalid wait") };
    let Some(mut rx) = app.events.subscribe(name) else { return error(400, "Unknown place") };
    let paths = payload.get("paths").filter(|v| !v.is_null());
    if payload.get("flush").is_some_and(|v| !v.is_boolean()) || paths.is_some_and(|v| {
        !v.as_array().is_some_and(|paths| (1..=200).contains(&paths.len()) && paths.iter().all(Value::is_string))
    }) {
        return error(400, "Invalid paths or flush flag");
    }
    let start = Instant::now();
    let deadline = start + limit;
    let mut request = json!({"action":"probe","payload":payload});
    loop {
        rx.borrow_and_update();
        let (code, mut body) = app.client.call(request.clone()).await;
        if code != 200 { return (code, body); }
        if let Some(paths) = body.as_object_mut().and_then(|o| o.remove("_wait_paths")) {
            request["wait_paths"] = paths;
        }
        let done = body["done"] == true;
        if done || Instant::now() >= deadline {
            body["elapsed_ms"] = json!(start.elapsed().as_millis());
            body["timed_out"] = Value::Bool(!done);
            return (200, body);
        }
        request["payload"]["flush"] = Value::Bool(false);
        if request.get("wait_paths").is_none() && request["payload"]["paths"].is_null() {
            if let Some(files) = body["files"].as_array().filter(|v| !v.is_empty() && v.len() <= 200) {
                request["payload"]["paths"] = Value::Array(files.iter().map(|file| file["path"].clone()).collect());
            }
        }
        let expires = rx.borrow().deadline - now();
        let until = if expires > 0.0 && expires < 25.0 {
            deadline.min(Instant::now() + Duration::from_secs_f64(expires))
        } else { deadline };
        if let Ok(Err(_)) = timeout_at(until, rx.changed()).await {
            return error(503, "Bridge stopped");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saturated_long_polls_leave_capacity_for_heartbeats() {
        let requests = Semaphore::new(1);
        let waits = Semaphore::new(96);
        let held: Vec<_> = (0..96).map(|i| {
            let path = if i % 2 == 0 { "/poll" } else { "/wait" };
            capacity(path, &requests, &waits).try_acquire().unwrap()
        }).collect();
        assert!(capacity("/poll", &requests, &waits).try_acquire().is_err());
        let _heartbeat = capacity("/heartbeat", &requests, &waits).try_acquire().unwrap();
        drop(held);
        assert!(capacity("/wait", &requests, &waits).try_acquire().is_ok());
    }
}
