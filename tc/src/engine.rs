//! Luau on kiu-engine for the observer's Edit-context `run` and for headless `play_test`.
//! The engine's network layer is swapped for `NoNetwork` (or `PublicHttp` when a Play test allows
//! HTTP), so game code never reaches Roblox web APIs, DataStores or the signed-in account.

#![allow(dead_code)]

use kiu_core::{Doc, InstanceBuilder, LogKind, LogLine, Model, WeakDom};
use kiu_engine::online::{NetError, Transport, WireRequest, WireResponse};
use kiu_engine::{Engine, RunTarget, Shared};
use serde_json::{Value, json};
use std::io::Read;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

// --- network ---

/// Refuses everything: HttpService, web APIs, DataStore web calls.
pub struct NoNetwork;

impl Transport for NoNetwork {
    fn send(&self, _: &WireRequest) -> Result<WireResponse, NetError> {
        Err(NetError::Refused)
    }
}

/// HttpService to public hosts only, for Play tests that allow HTTP. No cookie, no Roblox hosts, and
/// no local, private, link-local, CGNAT, ULA or multicast address, so game code cannot reach the
/// bridge, the LAN or cloud metadata. A name resolves once, every address must be public, and only
/// those vetted addresses are dialed (no DNS rebinding, proxy or redirects).
pub struct PublicHttp;

fn roblox_host(host: &str) -> bool {
    ["roblox.com", "rbxcdn.com", "robloxlabs.com", "roblox.qq.com", "rbx.com"].iter().any(|d| host == *d || host.ends_with(&format!(".{d}")))
}

pub fn public_ip(ip: std::net::IpAddr) -> bool {
    use std::net::{IpAddr, Ipv4Addr};
    fn public_v4(ip: Ipv4Addr) -> bool {
        let [a, b, c, _] = ip.octets();
        !(ip.is_loopback()
            || ip.is_private()
            || ip.is_link_local()
            || ip.is_unspecified()
            || ip.is_multicast()
            || ip.is_broadcast()
            || ip.is_documentation()
            || a == 0
            || (a == 100 && (b & 0xc0) == 64)
            || (a == 192 && b == 0 && c == 0)
            || (a == 198 && (b & 0xfe) == 18)
            || a >= 240)
    }
    match ip {
        IpAddr::V4(v4) => public_v4(v4),
        IpAddr::V6(v6) => {
            if let Some(v4) = v6.to_ipv4_mapped() {
                return public_v4(v4);
            }
            let s = v6.segments();
            // NAT64 (64:ff9b::/96) and IPv4-compatible (::a.b.c.d) embed an IPv4 address
            if (s[0] == 0x64 && s[1] == 0xff9b && s[2..6] == [0; 4]) || s[..6] == [0; 6] {
                let v4 = Ipv4Addr::new((s[6] >> 8) as u8, s[6] as u8, (s[7] >> 8) as u8, s[7] as u8);
                return !v6.is_unspecified() && !v6.is_loopback() && public_v4(v4);
            }
            !(v6.is_loopback()
                || v6.is_unspecified()
                || v6.is_multicast()
                || (s[0] & 0xfe00) == 0xfc00
                || (s[0] & 0xffc0) == 0xfe80
                || (s[0] & 0xffc0) == 0xfec0
                || (s[0] == 0x2001 && s[1] == 0x0db8))
        }
    }
}

/// Normalized host and its public addresses, or why the URL is refused.
pub fn vet_url(url: &str) -> Result<(String, Vec<std::net::SocketAddr>), NetError> {
    use std::net::ToSocketAddrs;
    let uri: ureq::http::Uri = url.parse().map_err(|_| NetError::InvalidUrl)?;
    let port = match uri.scheme_str().map(str::to_ascii_lowercase).as_deref() {
        Some("http") => uri.port_u16().unwrap_or(80),
        Some("https") => uri.port_u16().unwrap_or(443),
        _ => return Err(NetError::InvalidUrl),
    };
    let host = uri.host().ok_or(NetError::InvalidUrl)?.trim_start_matches('[').trim_end_matches(']').trim_end_matches('.').to_ascii_lowercase();
    if host.is_empty() || host == "localhost" || host.ends_with(".localhost") || roblox_host(&host) {
        return Err(NetError::Refused);
    }
    let addresses: Vec<std::net::SocketAddr> = match host.parse::<std::net::IpAddr>() {
        Ok(ip) => vec![std::net::SocketAddr::new(ip, port)],
        Err(_) => (host.as_str(), port).to_socket_addrs().map_err(|_| NetError::Dns)?.collect(),
    };
    if addresses.is_empty() {
        return Err(NetError::Dns);
    }
    if addresses.iter().any(|a| !public_ip(a.ip())) {
        return Err(NetError::Refused);
    }
    Ok((host, addresses))
}

// pins every lookup to the addresses `vet_url` already checked
#[derive(Debug)]
struct Pinned(Vec<std::net::SocketAddr>);

impl ureq::unversioned::resolver::Resolver for Pinned {
    fn resolve(
        &self,
        _: &ureq::http::Uri,
        _: &ureq::config::Config,
        _: ureq::unversioned::transport::NextTimeout,
    ) -> Result<ureq::unversioned::resolver::ResolvedSocketAddrs, ureq::Error> {
        let mut result = self.empty();
        for address in self.0.iter().take(16) {
            result.push(*address);
        }
        Ok(result)
    }
}

impl Transport for PublicHttp {
    fn send(&self, req: &WireRequest) -> Result<WireResponse, NetError> {
        if req.auth {
            return Err(NetError::Refused);
        }
        let (_, addresses) = vet_url(&req.url)?;
        let config = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .timeout_global(Some(req.timeout))
            .max_redirects(0)
            .proxy(None)
            .build();
        let agent = ureq::Agent::with_parts(config, ureq::unversioned::transport::DefaultConnector::new(), Pinned(addresses));
        let mut builder = ureq::http::Request::builder().method(req.method.as_str()).uri(req.url.as_str());
        for (k, v) in &req.headers {
            if !k.eq_ignore_ascii_case("cookie") {
                builder = builder.header(k.as_str(), v.as_str());
            }
        }
        let request = builder.body(req.body.clone()).map_err(|_| NetError::InvalidUrl)?;
        let mut response = agent.run(request).map_err(|e| NetError::Other(format!("HttpError: {e}")))?;
        let status = response.status();
        let headers = response.headers().iter().map(|(k, v)| (k.as_str().to_string(), String::from_utf8_lossy(v.as_bytes()).into_owned())).collect();
        let mut body = Vec::new();
        response.body_mut().with_config().limit(req.limit).reader().take(req.limit + 1).read_to_end(&mut body).map_err(|_| NetError::TooLarge)?;
        if body.len() as u64 > req.limit {
            return Err(NetError::TooLarge);
        }
        Ok(WireResponse { status: status.as_u16(), reason: String::new(), headers, body })
    }
}

pub fn set_network(allow_public_http: bool) {
    let transport: Arc<dyn Transport> = if allow_public_http { Arc::new(PublicHttp) } else { Arc::new(NoNetwork) };
    kiu_engine::online::set_transport(Some(transport));
}

// --- wrapping code ---

// one line so the caller's line numbers hold in errors; the result is printed after a per-run
// marker because yielding code finishes later, in the engine's own steps
const PRELUDE: &str = r#"
local swMarker = "\1SW%NONCE%"
local function swQuote(text)
    local named = { ['"'] = '\\"', ['\\'] = '\\\\', ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t' }
    return '"' .. (string.gsub(text, '[%c"\\]', function(c) return named[c] or string.format("\\u%04x", string.byte(c)) end)) .. '"'
end
local function swEncode(value, depth, seen)
    local kind = typeof(value)
    if kind == "nil" then
        return "null"
    elseif kind == "boolean" then
        return tostring(value)
    elseif kind == "number" then
        if value ~= value or value == math.huge or value == -math.huge then
            return "null"
        end
        local short = string.format("%.14g", value)
        if tonumber(short) == value then
            return short
        end
        return string.format("%.17g", value)
    elseif kind == "string" then
        return swQuote(value)
    elseif kind == "Instance" then
        return swQuote(value:GetFullName())
    elseif kind == "table" then
        if seen[value] or depth > 16 then
            return swQuote("<cycle>")
        end
        seen[value] = true
        local count = 0
        for _ in pairs(value) do
            count += 1
        end
        local parts = {}
        if count == #value then
            for index = 1, count do
                parts[index] = swEncode(value[index], depth + 1, seen)
            end
            seen[value] = nil
            return "[" .. table.concat(parts, ",") .. "]"
        end
        for key, item in pairs(value) do
            table.insert(parts, swQuote(tostring(key)) .. ":" .. swEncode(item, depth + 1, seen))
        end
        seen[value] = nil
        return "{" .. table.concat(parts, ",") .. "}"
    end
    return swQuote(tostring(value))
end
local function swFinish(ok, result)
    if ok then
        local value = if result.n <= 1 then result[1] else { table.unpack(result, 1, result.n) }
        print(swMarker .. "R" .. swEncode(value, 0, {}))
    else
        print(swMarker .. "E" .. swEncode(result, 0, {}))
    end
end
swFinish(xpcall(function(...) return table.pack((function(...) "#;

const EPILOGUE: &str = "\nend)(...)) end, function(message) return { message = tostring(message), stack = debug.traceback() } end))";

pub struct Wrapped {
    pub code: String,
    marker: String,
}

fn nonce() -> String {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.subsec_nanos()).unwrap_or(0);
    format!("{:x}{:x}{:x}", std::process::id(), nanos, NEXT.fetch_add(1, Ordering::Relaxed))
}

/// `code` as a function body; a lone expression such as `workspace.Gravity` returns its value.
pub fn body(code: &str) -> String {
    let expression = format!("return {code}");
    if !code.trim_start().starts_with("return") && mlua::chunk::Compiler::new().compile(expression.as_bytes()).is_ok() { expression } else { code.to_string() }
}

pub fn syntax_error(code: &str) -> Option<String> {
    mlua::chunk::Compiler::new().compile(body(code).as_bytes()).err().map(|e| e.to_string())
}

pub fn wrap(code: &str) -> Wrapped {
    wrap_with("", code)
}

/// `wrap` with `setup` joined into the first line, so its locals are visible to `code` and line
/// numbers do not shift.
pub fn wrap_with(setup: &str, code: &str) -> Wrapped {
    let nonce = nonce();
    let prelude = PRELUDE.trim().replace('\n', " ").replace("%NONCE%", &nonce);
    let setup = one_line(setup);
    Wrapped { code: format!("{prelude}{setup} {}{EPILOGUE}", body(code)), marker: format!("\u{1}SW{nonce}") }
}

/// Joins statements onto one line; only safe for code without comments or multi-line strings.
pub fn one_line(code: &str) -> String {
    code.lines().map(str::trim).filter(|l| !l.is_empty()).collect::<Vec<_>>().join(" ")
}

pub fn token() -> String {
    format!("\u{1}SW{}T", nonce())
}

/// Matches markers from any run.
pub fn any_marker(line: &LogLine) -> bool {
    line.text.starts_with("\u{1}SW")
}

pub enum Finished {
    Returned(Value),
    Failed { message: String, stack: Option<String> },
}

impl Wrapped {
    pub fn finished(&self, lines: &[LogLine]) -> Option<Finished> {
        lines.iter().find_map(|line| {
            let rest = line.text.strip_prefix(&self.marker)?;
            let (kind, text) = rest.split_at(rest.char_indices().nth(1).map(|(i, _)| i).unwrap_or(rest.len()));
            let value = serde_json::from_str::<Value>(text).unwrap_or_else(|_| json!(text));
            Some(match kind {
                "R" => Finished::Returned(value),
                _ => Finished::Failed {
                    message: value["message"].as_str().map(str::to_string).unwrap_or_else(|| value.to_string()),
                    stack: value["stack"].as_str().map(|s| s.trim().to_string()).filter(|s| !s.is_empty()),
                },
            })
        })
    }

    pub fn is_marker(&self, line: &LogLine) -> bool {
        line.text.starts_with(&self.marker)
    }

    /// `finished` over the lines after `seen`; advances `seen`.
    pub fn poll(&self, shared: &Shared, seen: &mut u64) -> Option<Finished> {
        let output = shared.output.lock();
        let lines: Vec<LogLine> = output.lines().iter().rev().take_while(|l| l.seq > *seen).filter(|l| self.is_marker(l)).cloned().collect();
        *seen = output.last_seq();
        drop(output);
        self.finished(&lines)
    }
}

// --- output ---

pub fn level(kind: LogKind) -> &'static str {
    match kind {
        LogKind::Print => "output",
        LogKind::Warn => "warning",
        LogKind::Error => "error",
        LogKind::Info => "info",
    }
}

// an instance path (`Service.Folder.Script`, first name without spaces) or a chunk name (`step`,
// `[string "step"]`), but not prose like "Failed to load offer Product"
fn script_name(name: &str) -> bool {
    if name.starts_with("[string \"") {
        return true;
    }
    let head = name.split('.').next().unwrap_or("");
    !head.is_empty() && !head.contains(char::is_whitespace)
}

/// "Script.Path:12: message" gives (Some("Script.Path"), Some(12), "message"). An id between colons,
/// as in "Failed to load offer Product:1234567890: HttpError", is not a place.
pub fn split_place(text: &str) -> (Option<String>, Option<u64>, String) {
    let first = text.lines().next().unwrap_or("").trim();
    let bytes = first.as_bytes();
    for (index, _) in first.match_indices(':') {
        let digits = bytes[index + 1..].iter().take_while(|b| b.is_ascii_digit()).count();
        // more than 7 digits is an id, not a line number
        if index == 0 || digits == 0 || digits > 7 || !script_name(&first[..index]) {
            continue;
        }
        let after = index + 1 + digits;
        if first[after..].starts_with(": ") {
            let line = first[index + 1..after].parse().ok();
            return (Some(first[..index].to_string()), line, first[after + 2..].to_string());
        }
    }
    (None, None, first.to_string())
}

fn clip(text: &str, max: usize) -> String {
    if text.chars().count() <= max {
        return text.to_string();
    }
    let cut: String = text.chars().take(max).collect();
    format!("{cut}…")
}

/// Repeats collapsed with a count; keeps the newest `limit`.
pub fn lines_json(lines: &[&LogLine], limit: usize) -> (Vec<Value>, usize) {
    let mut out: Vec<Value> = Vec::new();
    let mut index: std::collections::HashMap<(&'static str, String), usize> = std::collections::HashMap::new();
    for line in lines {
        let key = (level(line.kind), line.text.clone());
        if let Some(&i) = index.get(&key) {
            let count = out[i]["count"].as_u64().unwrap_or(1) + 1;
            out[i]["count"] = json!(count);
            continue;
        }
        index.insert(key, out.len());
        let mut item = json!({ "level": level(line.kind), "text": clip(&line.text, 2000) });
        if !matches!(line.source.as_str(), "edit" | "Edit" | "") {
            item["source"] = json!(line.source);
        }
        out.push(item);
    }
    let dropped = out.len().saturating_sub(limit);
    (out.split_off(dropped), dropped)
}

/// Grouped by message with digits ignored.
pub fn group_errors(lines: &[&LogLine], limit: usize) -> Value {
    struct Group {
        kind: LogKind,
        message: String,
        source: String,
        script: Option<String>,
        line: Option<u64>,
        count: usize,
        first: f64,
        stack: Option<String>,
    }
    let mut groups: Vec<Group> = Vec::new();
    let mut index: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
    let (mut errors, mut warnings) = (0, 0);
    for (i, line) in lines.iter().enumerate() {
        if !matches!(line.kind, LogKind::Error | LogKind::Warn) {
            continue;
        }
        if line.kind == LogKind::Error {
            errors += 1;
        } else {
            warnings += 1;
        }
        let first_line = line.text.lines().next().unwrap_or("").trim().to_string();
        let mut key = format!("{:?}|{}|", line.kind, line.source);
        let mut digits = false;
        for c in first_line.chars() {
            if c.is_ascii_digit() {
                if !digits {
                    key.push('#');
                }
                digits = true;
            } else {
                digits = false;
                key.push(c);
            }
        }
        let stack = lines.get(i + 1).filter(|n| n.kind == LogKind::Info && n.source == line.source).and_then(|n| n.text.strip_prefix("Stack: ")).map(|s| clip(s, 1500));
        match index.get(&key) {
            Some(&g) => {
                groups[g].count += 1;
                if groups[g].stack.is_none() {
                    groups[g].stack = stack;
                }
            }
            None => {
                let (script, number, _) = split_place(&first_line);
                index.insert(key, groups.len());
                groups.push(Group { kind: line.kind, message: clip(&first_line, 500), source: line.source.clone(), script, line: number, count: 1, first: line.time, stack });
            }
        }
    }
    let distinct = groups.len();
    let list: Vec<Value> = groups
        .into_iter()
        .take(limit)
        .map(|g| {
            let mut item = json!({ "level": level(g.kind), "count": g.count, "message": g.message, "source": g.source, "first_t": (g.first * 100.0).round() / 100.0 });
            if let Some(script) = g.script {
                item["script"] = json!(script);
            }
            if let Some(line) = g.line {
                item["line"] = json!(line);
            }
            if let Some(stack) = g.stack {
                item["stack"] = json!(stack);
            }
            item
        })
        .collect();
    let mut result = json!({ "errors": errors, "warnings": warnings, "distinct": distinct, "groups": list });
    if distinct > limit {
        result["more"] = json!(distinct - limit);
    }
    result
}

/// APIs the code hit that kiu-engine does not implement yet, with script:line.
pub fn gaps(shared: &Shared, limit: usize) -> Value {
    let mut snapshot = kiu_engine::gaps::snapshot(shared);
    let mut list = snapshot["gaps"].take();
    let total = list.as_array().map(Vec::len).unwrap_or(0);
    if let Some(items) = list.as_array_mut() {
        items.truncate(limit);
    }
    let mut result = json!({ "total": total, "items": list });
    if total > limit {
        result["more"] = json!(total - limit);
    }
    result
}

pub fn error_json(message: &str, stack: Option<String>, chunk: &str) -> Value {
    let (script, line, text) = split_place(message);
    let mut error = json!({ "message": clip(message.trim(), 2000) });
    if let Some(line) = line {
        error["line"] = json!(line);
        if script.as_deref() != Some(chunk) {
            error["script"] = json!(script);
        } else {
            error["text"] = json!(text);
        }
    }
    if let Some(stack) = stack {
        error["stack"] = json!(clip(&stack, 1500));
    }
    error
}

// --- edit context ---

pub const EDIT_CHUNK: &str = "live_luau";

fn temporary_folder(kind: &str) -> PathBuf {
    std::env::temp_dir().join(format!("studioworkflow-{kind}-{}", nonce()))
}

fn empty_doc() -> Doc {
    Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")))
}

/// Runs `code` like the command bar and returns `doc` with its changes, as undo history and, if
/// `doc` records them, replication events. Code still running at `timeout` is stopped; what it
/// changed so far stays.
pub fn run_edit(doc: Doc, code: &str, timeout: Duration) -> (Doc, Value) {
    set_network(false);
    let record_events = doc.record_events;
    let data_dir = temporary_folder("luau");
    let shared = Shared::new(Model::new(doc, None));
    {
        let mut settings = shared.settings.lock();
        // per-resume limit, so an endless loop errors instead of hanging
        settings.script_timeout = timeout.as_secs_f64();
        settings.data_dir = data_dir.clone();
    }
    let started = Instant::now();
    let engine = Engine::start(shared.clone());
    let wrapped = wrap(code);
    let deadline = started + timeout;
    let first = engine.run(&wrapped.code, RunTarget::Edit, EDIT_CHUNK, timeout + Duration::from_secs(5));
    let mut finished = None;
    let mut timed_out = false;
    let mut seen = 0;
    loop {
        if let Some(result) = wrapped.poll(&shared, &mut seen) {
            finished = Some(result);
            break;
        }
        if let Err(message) = &first {
            // compile errors, or errors outside the wrapper's xpcall such as the script timeout
            finished = Some(Finished::Failed { message: message.clone(), stack: None });
            break;
        }
        if Instant::now() >= deadline {
            timed_out = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(15));
    }
    // drop the edit VM and its threads; commands run in order, so Stop answering means it is done
    engine.reset_edit();
    let _ = engine.stop();
    let gaps = gaps(&shared, 15);
    drop(engine);
    let mut doc = std::mem::replace(&mut shared.model.write().edit, empty_doc());
    doc.record_events = record_events;
    if !record_events {
        doc.events.clear();
    }

    let output = shared.output.lock();
    let lines: Vec<&LogLine> = output.lines().iter().filter(|l| !wrapped.is_marker(l)).collect();
    let (shown, dropped) = lines_json(&lines, 200);
    let mut report = json!({ "ok": matches!(finished, Some(Finished::Returned(_))), "output": shown, "elapsed_ms": started.elapsed().as_millis() as u64 });
    if dropped > 0 {
        report["output_dropped"] = json!(dropped);
    }
    match finished {
        Some(Finished::Returned(value)) => report["value"] = value,
        Some(Finished::Failed { message, stack }) => report["error"] = error_json(&message, stack, EDIT_CHUNK),
        None => {}
    }
    if timed_out {
        report["timed_out"] = json!(true);
        report["error"] = json!({ "message": format!("the code was still running after {:.1} s and was stopped", timeout.as_secs_f64()) });
    }
    if gaps["total"].as_u64().unwrap_or(0) > 0 {
        report["engine_gaps"] = gaps;
    }
    drop(output);
    let _ = std::fs::remove_dir_all(&data_dir);
    (doc, report)
}

/// Copy without history or replication, for read-only runs and Play exports.
pub fn scratch_copy(doc: &Doc) -> Doc {
    let mut copy = Doc::new(kiu_core::io::clone_dom(&doc.dom));
    copy.record_history = false;
    copy.record_bridge = false;
    copy
}

pub fn temporary(kind: &str) -> PathBuf {
    temporary_folder(kind)
}
