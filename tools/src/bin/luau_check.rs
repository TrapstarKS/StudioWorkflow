//! Compiles Luau files as Roblox `loadstring(source)` would, without running them, and reports
//! syntax errors.
//!
//! usage: luau_check < paths      (one file path per line on stdin)
//! output: one JSON object on stdout: {"checked": N, "errors": [{"path", "line", "message"}]}
//! --serve accepts one [request_id, paths] per line and echoes the id with each report.

use mlua::chunk::ChunkMode;
use mlua::{Error, Lua};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::io::{BufRead, Write};

const CACHE_BYTES: usize = 16 * 1024 * 1024;
const CACHE_ENTRIES: usize = 4096;

#[derive(Default)]
struct Compiled {
    by_size: HashMap<usize, Vec<u8>>,
    same_size: HashSet<Vec<u8>>,
    bytes: usize,
}

impl Compiled {
    fn check(&mut self, lua: &mut Option<Lua>, source: Vec<u8>) -> Option<(Option<u64>, String)> {
        // Size only picks a candidate. Distinct scripts of the same size use the fallback set.
        let first = self.by_size.get(&source.len());
        if first.is_some_and(|bytes| bytes == &source || self.same_size.contains(&source)) {
            return None;
        }
        let error = syntax_error(lua.get_or_insert_with(Lua::new), &source);
        let entries = self.by_size.len() + self.same_size.len();
        if error.is_none() && entries < CACHE_ENTRIES && source.capacity() <= CACHE_BYTES - self.bytes {
            self.bytes += source.capacity();
            if first.is_some() {
                self.same_size.insert(source);
            } else {
                self.by_size.insert(source.len(), source);
            }
        }
        error
    }
}

fn syntax_error(lua: &Lua, source: &[u8]) -> Option<(Option<u64>, String)> {
    // text mode, so a file that looks like bytecode is never loaded as bytecode
    let chunk = lua.load(source).set_name("=source").set_mode(ChunkMode::Text);
    match chunk.into_function() {
        Ok(_) => None,
        Err(Error::SyntaxError { message, .. }) => Some(split_location(&message)),
        Err(other) => Some((None, other.to_string())),
    }
}

/// "source:12: Expected ..." -> (Some(12), "Expected ...")
fn split_location(message: &str) -> (Option<u64>, String) {
    let first = message.lines().next().unwrap_or(message);
    if let Some(rest) = first.strip_prefix("source:") {
        if let Some((line, text)) = rest.split_once(':') {
            if let Ok(line) = line.trim().parse() {
                return (Some(line), text.trim().to_string());
            }
        }
    }
    (None, first.trim().to_string())
}

fn check(paths: impl IntoIterator<Item = String>, compiled: &mut Compiled) -> Value {
    let mut lua = None;
    let mut checked = 0u64;
    let mut errors: Vec<Value> = Vec::new();
    for path in paths {
        if path.is_empty() {
            continue;
        }
        checked += 1;
        match std::fs::read(&path) {
            Ok(source) => {
                if let Some((line, message)) = compiled.check(&mut lua, source) {
                    errors.push(json!({"path": path, "line": line, "message": message}));
                }
            }
            Err(error) => errors.push(json!({"path": path, "line": null, "message": format!("unreadable: {error}")})),
        }
    }
    let mut report = json!({"checked": checked});
    report["errors"] = Value::Array(errors);
    report
}

fn serve(input: impl BufRead, mut output: impl Write) {
    let mut compiled = Compiled::default();
    let mut say = |line: Value| writeln!(output, "{line}").and_then(|_| output.flush()).is_ok();
    if !say(json!({"ready": "luau_check"})) {
        return;
    }
    for line in input.lines() {
        let Ok(line) = line else { break };
        let Ok((id, paths)) = serde_json::from_str::<(u64, Vec<String>)>(&line) else { break };
        let mut report = check(paths, &mut compiled);
        report["id"] = Value::from(id);
        if !say(report) {
            break;
        }
    }
}

fn main() {
    let stdin = std::io::stdin().lock();
    let mut stdout = std::io::stdout().lock();
    if std::env::args().nth(1).as_deref() == Some("--serve") {
        return serve(stdin, stdout);
    }
    let paths = stdin.lines().map(|line| {
        let mut path = line.unwrap_or_else(|error| {
            eprintln!("cannot read luau_check paths: {error}");
            std::process::exit(1);
        });
        path.truncate(path.trim_end_matches('\r').len());
        path
    });
    let output = check(paths, &mut Compiled::default());
    let _ = writeln!(stdout, "{output}");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn valid_roblox_luau_compiles() {
        let lua = Lua::new();
        let source = b"--!strict\nlocal x: number = 1\nx += 1\nlocal s = `v{x}`\nfor i = 1, 3 do if i == 2 then continue end end\nreturn if x > 1 then s else nil\n";
        assert_eq!(syntax_error(&lua, source), None);
    }

    #[test]
    fn syntax_error_reports_line_and_message() {
        let lua = Lua::new();
        let (line, message) = syntax_error(&lua, b"local a = 1\nlocal function f(\nreturn a\n").unwrap();
        assert_eq!(line, Some(3));
        assert!(!message.is_empty());
    }

    #[test]
    fn bytecode_lookalike_is_parsed_as_text() {
        let lua = Lua::new();
        assert!(syntax_error(&lua, b"\x1bLua").is_some());
    }

    #[test]
    fn identical_bytes_skip_even_starting_lua_but_failures_do_not() {
        let mut compiled = Compiled::default();
        let mut lua = None;
        let good = b"return 1".to_vec();
        assert_eq!(compiled.check(&mut lua, good.clone()), None);
        assert!(lua.is_some());
        lua = None;
        assert_eq!(compiled.check(&mut lua, good), None);
        assert!(lua.is_none());
        for _ in 0..2 {
            assert!(compiled.check(&mut lua, b"return (".to_vec()).is_some());
        }
        assert_eq!(compiled.by_size.len(), 1);
        assert!(compiled.same_size.is_empty());
        assert_eq!(compiled.bytes, compiled.by_size.values().next().unwrap().capacity());
    }

    #[test]
    fn full_cache_still_checks_new_sources() {
        let mut compiled = Compiled { bytes: CACHE_BYTES, ..Compiled::default() };
        let mut lua = None;
        assert_eq!(compiled.check(&mut lua, b"return 2".to_vec()), None);
        assert!(compiled.check(&mut lua, b"return (".to_vec()).is_some());
        assert!(compiled.by_size.is_empty());
        assert!(compiled.same_size.is_empty());
    }

    #[test]
    fn same_size_scripts_are_cached_separately_and_still_match_at_the_byte_limit() {
        let mut compiled = Compiled::default();
        let mut lua = None;
        assert_eq!(compiled.check(&mut lua, b"return 1".to_vec()), None);
        assert_eq!(compiled.check(&mut lua, b"return 2".to_vec()), None);
        let first = compiled.by_size.values().next().unwrap();
        let other = compiled.same_size.iter().next().unwrap();
        assert_eq!(compiled.bytes, first.capacity() + other.capacity());
        compiled.bytes = CACHE_BYTES;
        lua = None;
        assert_eq!(compiled.check(&mut lua, b"return 1".to_vec()), None);
        assert_eq!(compiled.check(&mut lua, b"return 2".to_vec()), None);
        assert!(lua.is_none());
        assert!(compiled.check(&mut lua, b"return (".to_vec()).is_some());
        assert_eq!(compiled.check(&mut lua, b"return 3".to_vec()), None);
        assert_eq!(compiled.by_size.len(), 1);
        assert_eq!(compiled.same_size.len(), 1);
    }

    #[test]
    fn server_replies_in_order_and_preserves_each_unreadable_path() {
        let mut output = Vec::new();
        serve(&b"[7, [\"a\\u0000\", \"a\\u0000\"]]\n[9, []]\n"[..], &mut output);
        let replies: Vec<Value> = output.as_slice().lines()
            .map(|line| serde_json::from_str(&line.unwrap()).unwrap())
            .collect();
        assert_eq!(replies.len(), 3);
        assert_eq!(replies[0], json!({"ready": "luau_check"}));
        assert_eq!(replies[1]["id"], 7);
        assert_eq!(replies[1]["checked"], 2);
        assert_eq!(replies[1]["errors"].as_array().unwrap().len(), 2);
        assert_eq!(replies[1]["errors"][1]["path"], "a\0");
        assert_eq!(replies[2], json!({"id": 9, "checked": 0, "errors": []}));
    }
}
