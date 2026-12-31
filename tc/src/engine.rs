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

fn expression(code: &str) -> Option<String> {
    if let Some(rest) = code.trim_start().strip_prefix("return")
        && !rest.starts_with(|c: char| c.is_ascii_alphanumeric() || c == '_')
    {
        return None;
    }
    let expression = format!("return {code}");
    mlua::chunk::Compiler::new().compile(expression.as_bytes()).is_ok().then_some(expression)
}

/// `code` as a function body; a lone expression such as `workspace.Gravity` returns its value.
pub fn body(code: &str) -> String {
    expression(code).unwrap_or_else(|| code.to_string())
}

/// Keep the exact body that passed the syntax check, including any implicit return.
pub(crate) fn checked_body(code: &str) -> Result<String, String> {
    if let Some(body) = expression(code) {
        return Ok(body);
    }
    mlua::chunk::Compiler::new().compile(code.as_bytes()).map(|_| code.to_string()).map_err(|e| e.to_string())
}

pub fn syntax_error(code: &str) -> Option<String> {
    checked_body(code).err()
}

pub fn wrap(code: &str) -> Wrapped {
    wrap_with("", code)
}

/// `wrap` with `setup` joined into the first line, so its locals are visible to `code` and line
/// numbers do not shift.
pub fn wrap_with(setup: &str, code: &str) -> Wrapped {
    wrap_body(setup, &body(code))
}

/// Statements or an already prepared body. Each invocation still gets its own reply marker.
pub(crate) fn wrap_body(setup: &str, body: &str) -> Wrapped {
    static LINE: std::sync::LazyLock<String> = std::sync::LazyLock::new(|| PRELUDE.trim().replace('\n', " "));
    let (head, tail) = LINE.split_once("%NONCE%").expect("marker in the prelude");
    let nonce = nonce();
    let flat;
    let setup = if setup.contains('\n') {
        flat = one_line(setup);
        flat.as_str()
    } else {
        setup.trim()
    };
    let code = [head, nonce.as_str(), tail, setup, " ", body, EPILOGUE].concat();
    Wrapped { code, marker: format!("\u{1}SW{nonce}") }
}

#[test]
fn prepared_bodies_keep_lines_and_fresh_markers_on_each_call() {
    for (source, expected) in [
        ("workspace.Gravity", "return workspace.Gravity"),
        ("returnValue + 1", "return returnValue + 1"),
        ("return_user()", "return return_user()"),
        ("return(4)", "return(4)"),
        ("  return 4", "  return 4"),
        ("local n = 3\nreturn n", "local n = 3\nreturn n"),
    ] {
        let body = checked_body(source).unwrap();
        assert_eq!(body, expected);
        for setup in ["", " local n = 1 ", "\nlocal p = 1\r\n  local q = 2\n"] {
            let wrapped = wrap_body(setup, &body);
            let nonce = wrapped.marker.strip_prefix("\u{1}SW").unwrap();
            let prelude = PRELUDE.trim().replace('\n', " ").replace("%NONCE%", nonce);
            assert_eq!(wrapped.code, format!("{prelude}{} {expected}{EPILOGUE}", one_line(setup)));
            assert_ne!(wrapped.marker, wrap_body(setup, &body).marker);
        }
    }
    assert!(checked_body("return (").is_err());
    assert!(checked_body("1 +").is_err());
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
        if index == 0 || digits == 0 || digits > 7 {
            continue;
        }
        let after = index + 1 + digits;
        if first[after..].starts_with(": ") && script_name(&first[..index]) {
            let line = first[index + 1..after].parse().ok();
            return (Some(first[..index].to_string()), line, first[after + 2..].to_string());
        }
    }
    (None, None, first.to_string())
}

fn clip(text: &str, max: usize) -> String {
    match text.char_indices().nth(max) {
        Some((end, _)) => format!("{}…", &text[..end]),
        None => text.to_string(),
    }
}

/// Repeats collapsed with a count; keeps the newest `limit`.
pub fn lines_json(lines: &[&LogLine], limit: usize) -> (Vec<Value>, usize) {
    let mut groups: Vec<(&LogLine, usize)> = Vec::new();
    let mut index: std::collections::HashMap<(&'static str, &str), usize> = std::collections::HashMap::new();
    for &line in lines {
        let key = (level(line.kind), line.text.as_str());
        if let Some(&i) = index.get(&key) {
            groups[i].1 += 1;
            continue;
        }
        index.insert(key, groups.len());
        groups.push((line, 1));
    }
    let dropped = groups.len().saturating_sub(limit);
    let mut out = Vec::new();
    for (line, count) in groups.into_iter().skip(dropped) {
        let mut item = json!({ "level": level(line.kind), "text": clip(&line.text, 2000) });
        if !matches!(line.source.as_str(), "edit" | "Edit" | "") {
            item["source"] = json!(line.source);
        }
        if count > 1 {
            item["count"] = json!(count);
        }
        out.push(item);
    }
    (out, dropped)
}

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

#[derive(Default)]
struct Index {
    // Only the first reportable groups need sample data.
    slots: std::collections::HashMap<String, Option<usize>>,
    bytes: usize,
    ungrouped: usize,
    first_unindexed: bool,
}

pub fn local_store_notice(message: &str) -> bool {
    message.starts_with("[kiustudio] ") && message.contains("using local ")
}

impl Index {
    fn distinct(&self) -> usize {
        self.slots.len() + usize::from(self.first_unindexed)
    }
}

/// Separate budgets keep a flood of warnings from hiding the first error.
pub struct Problems {
    pub errors: usize,
    pub warnings: usize,
    pub short_warning_groups: usize,
    errors_index: Index,
    warnings_index: Index,
    limit: usize,
    max_keys: usize,
    max_bytes: usize,
    groups: Vec<Group>,
    pending: Option<usize>,
}

impl Problems {
    pub fn new(limit: usize) -> Self {
        Self {
            errors: 0, warnings: 0, short_warning_groups: 0,
            errors_index: Index::default(), warnings_index: Index::default(),
            limit, max_keys: 1024, max_bytes: 256 * 1024, groups: Vec::new(), pending: None,
        }
    }

    pub fn break_stack(&mut self) {
        self.pending = None;
    }

    pub fn record(&mut self, line: &LogLine, time: f64) {
        if let Some(slot) = self.pending.take()
            && line.kind == LogKind::Info
            && let Some(stack) = line.text.strip_prefix("Stack: ")
        {
            let group = &mut self.groups[slot];
            if group.stack.is_none() && group.source == line.source {
                group.stack = Some(clip(stack, 1500));
            }
        }
        let index = match line.kind {
            LogKind::Error => {
                self.errors += 1;
                &mut self.errors_index
            }
            LogKind::Warn => {
                self.warnings += 1;
                &mut self.warnings_index
            }
            _ => return,
        };
        let first = line.text.lines().next().unwrap_or("").trim();
        let mut fits = line.source.len() <= 1024;
        let mut key = String::new();
        if fits {
            key = format!("{}:{}", line.source.len(), line.source);
            let prefix = key.len();
            let mut digits = false;
            for c in first.chars() {
                if !c.is_ascii_digit() {
                    key.push(c);
                    digits = false;
                } else if !digits {
                    key.push('#');
                    digits = true;
                }
                if key.len() - prefix > 8192 {
                    fits = false;
                    break;
                }
            }
            if fits && let Some(&slot) = index.slots.get(&key) {
                if let Some(i) = slot {
                    self.groups[i].count += 1;
                    self.pending = slot;
                }
                return;
            }
        }
        let distinct = index.distinct();
        let indexable = fits && index.slots.len() < self.max_keys && key.len() <= self.max_bytes - index.bytes;
        if !indexable {
            index.ungrouped += 1;
            // Keep evidence even if the very first error exceeds the key budget.
            if distinct != 0 {
                return;
            }
            index.first_unindexed = true;
        }
        if line.kind == LogKind::Warn && !local_store_notice(first) {
            self.short_warning_groups += 1;
        }
        if indexable {
            index.bytes += key.len();
            let keep = self.groups.len() < self.limit || (line.kind == LogKind::Error && distinct == 0);
            let slot = keep.then_some(self.groups.len());
            index.slots.insert(key, slot);
            if slot.is_none() {
                return;
            }
        }
        let message = clip(first, 500);
        let (script, number, _) = split_place(if first.len() <= 8192 { first } else { &message });
        if line.source.len() <= 1024 {
            self.pending = Some(self.groups.len());
        }
        self.groups.push(Group {
            kind: line.kind, message, source: clip(&line.source, 1024), script, line: number,
            count: 1, first: time, stack: None,
        });
    }

    pub fn ungrouped(&self) -> usize {
        self.errors_index.ungrouped + self.warnings_index.ungrouped
    }

    pub fn distinct_errors(&self) -> usize {
        self.errors_index.distinct()
    }

    pub fn report(&self) -> Value {
        let distinct = self.distinct_errors() + self.warnings_index.distinct();
        let late_error = self.groups.iter().position(|g| g.kind == LogKind::Error).filter(|&i| i >= self.limit);
        let keep = self.limit.saturating_sub(usize::from(late_error.is_some()));
        let list: Vec<Value> = self.groups.iter().take(keep)
            .chain(late_error.map(|i| &self.groups[i]))
            .map(|g| {
                let mut item = json!({ "level": level(g.kind), "count": g.count, "message": g.message, "source": g.source, "first_t": (g.first * 100.0).round() / 100.0 });
                if let Some(script) = &g.script {
                    item["script"] = json!(script);
                }
                if let Some(line) = g.line {
                    item["line"] = json!(line);
                }
                if let Some(stack) = &g.stack {
                    item["stack"] = json!(stack);
                }
                item
            })
            .collect();
        let mut result = json!({ "errors": self.errors, "warnings": self.warnings, "distinct": distinct, "groups": list });
        if distinct > self.limit {
            let more = distinct - self.limit;
            result["more"] = json!(more);
            let how = if self.limit < 500 { format!(". Run again with a higher limit: it was {}, and goes up to 500", self.limit) } else { String::new() };
            result["note"] = json!(format!("{more} more distinct messages are not listed{how}"));
        }
        if self.ungrouped() != 0 {
            result["distinct_is_lower_bound"] = json!(true);
        }
        result
    }
}

#[cfg(test)]
mod log_tests {
    use super::*;

    fn line(kind: LogKind, text: &str) -> LogLine {
        LogLine { seq: 1, time: 0.0, kind, source: "server".into(), text: text.into(), location: None }
    }

    #[test]
    fn warning_flood_keeps_separate_error_capacity_and_counts_known_repeats() {
        let mut problems = Problems::new(2);
        problems.max_keys = 2;
        for text in ["first", "second", "third", "fourth", "first"] {
            problems.record(&line(LogKind::Warn, text), 1.0);
        }
        let before = problems.errors;
        problems.record(&line(LogKind::Error, "App.Main:12: missing 17"), 2.25);
        problems.record(&line(LogKind::Error, "App.Main:34: missing 23"), 3.0);
        problems.record(&line(LogKind::Info, "Stack: caller"), 3.0);
        assert_eq!(problems.errors - before, 2);
        assert_eq!(problems.warnings_index.slots.len(), 2);
        assert_eq!(problems.ungrouped(), 2);
        assert_eq!(problems.distinct_errors(), 1);
        let result = problems.report();
        assert_eq!(result["warnings"], 5);
        assert_eq!(result["distinct_is_lower_bound"], true);
        assert_eq!(result["groups"][0]["count"], 2);
        assert_eq!(result["groups"][1], json!({
            "level":"error", "count":2, "message":"App.Main:12: missing 17", "source":"server",
            "first_t":2.25, "script":"App.Main", "line":12, "stack":"caller"
        }));
    }

    #[test]
    fn display_cut_preserves_totals_without_counting_warnings_as_errors() {
        let mut problems = Problems::new(1);
        for (kind, text) in [
            (LogKind::Warn, "a"), (LogKind::Warn, "b"), (LogKind::Error, "late"),
            (LogKind::Error, "later"), (LogKind::Error, "later"),
        ] {
            problems.record(&line(kind, text), 0.0);
        }
        let report = problems.report();
        assert_eq!(report["errors"], 3);
        assert_eq!(report["warnings"], 2);
        assert_eq!(report["groups"].as_array().unwrap().len(), 1);
        assert_eq!(report["groups"][0]["message"], "late");
        assert_eq!(report["more"], 3);
        assert_eq!(report["note"], "3 more distinct messages are not listed. Run again with a higher limit: it was 1, and goes up to 500");
        assert_eq!(problems.distinct_errors(), 2);
        assert_eq!(problems.ungrouped(), 0);
        assert!(report.get("distinct_is_lower_bound").is_none());
    }

    #[test]
    fn byte_budget_does_not_merge_clipped_text_or_drop_existing_keys() {
        let mut problems = Problems::new(3);
        problems.max_bytes = 12;
        for message in ["猫", "狗", "🦀", "猫"] {
            problems.record(&line(LogKind::Error, message), 0.0);
        }
        assert_eq!(problems.errors, 4);
        assert_eq!(problems.ungrouped(), 2);
        assert!(problems.errors_index.bytes <= 12);
        assert_eq!(problems.report()["groups"][0]["count"], 2);
    }

    #[test]
    fn oversized_first_error_has_a_bounded_unicode_sample_and_stack() {
        let mut problems = Problems::new(1);
        let huge = "🦀".repeat(4096);
        problems.record(&line(LogKind::Error, &huge), 1.5);
        problems.record(&line(LogKind::Info, &format!("Stack: {huge}")), 2.0);
        problems.record(&line(LogKind::Error, &format!("{huge}b")), 3.0);
        assert_eq!(problems.ungrouped(), 2);
        assert_eq!(problems.errors_index.bytes, 0);
        let report = problems.report();
        assert_eq!(report["errors"], 2);
        assert_eq!(report["groups"][0]["count"], 1);
        assert_eq!(report["groups"][0]["message"], format!("{}…", "🦀".repeat(500)));
        assert_eq!(report["groups"][0]["stack"], format!("{}…", "🦀".repeat(1500)));
    }

    #[test]
    fn shared_output_keeps_the_first_source_and_most_recent_distinct_groups() {
        let mut old = line(LogKind::Info, "old");
        old.source = "edit".into();
        let print = line(LogKind::Print, "repeated");
        let mut later = print.clone();
        later.source = "client".into();
        let other = line(LogKind::Info, "repeated");
        let lines = [&old, &print, &other, &later];
        let (out, dropped) = lines_json(&lines, 2);
        assert_eq!(dropped, 1);
        assert_eq!(out, vec![
            json!({"level":"output","text":"repeated","source":"server","count":2}),
            json!({"level":"info","text":"repeated","source":"server"}),
        ]);
        assert!(lines_json(&lines, 3).0[0].get("source").is_none());
    }
}

pub fn limit_gaps(mut list: Value, limit: usize) -> Value {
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
    let mut snapshot = kiu_engine::gaps::snapshot(&shared);
    let gaps = edit_gaps(snapshot["gaps"].take());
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
    if gaps["write_ignored"].as_u64().unwrap_or(0) != 0 {
        report["ok"] = json!(false);
        report["warnings"] = json!(["write-ignored: the engine ignored property writes. See engine_gaps."]);
        if report.get("error").is_none() {
            report["error"] = json!({"message":"One or more property writes were ignored (write-ignored)"});
        }
    }
    if gaps["total"].as_u64().unwrap_or(0) > 0 {
        report["engine_gaps"] = gaps;
    }
    drop(output);
    let _ = std::fs::remove_dir_all(&data_dir);
    (doc, report)
}

fn edit_gaps(mut gaps: Value) -> Value {
    let mut ignored = 0_u64;
    if let Some(rows) = gaps.as_array_mut() {
        for row in rows.iter() {
            if row["kind"] == "write-ignored" {
                ignored = ignored.saturating_add(row["count"].as_u64().unwrap_or(1).max(1));
            }
        }
        if ignored > 0 {
            rows.sort_by_key(|row| row["kind"] != "write-ignored");
        }
    }
    let mut report = limit_gaps(gaps, 15);
    if ignored > 0 {
        report["write_ignored"] = json!(ignored);
    }
    report
}

#[test]
fn ignored_property_beyond_gap_sample_still_fails_the_edit() {
    let mut rows = vec![json!({"kind":"stub"}); 16];
    rows.push(json!({"class":"SurfaceAppearance","member":"EmissiveStrength","kind":"write-ignored","count":2}));
    let gaps = edit_gaps(Value::Array(rows));
    assert_eq!(gaps["write_ignored"], 2);
    assert_eq!(gaps["items"][0]["member"], "EmissiveStrength");
    assert_eq!(gaps["more"], 2);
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
