//! Compiles Luau files as Roblox `loadstring(source)` would, without running them, and reports
//! syntax errors.
//!
//! usage: luau_check < paths      (one file path per line on stdin)
//! output: one JSON object on stdout: {"checked": N, "errors": [{"path", "line", "message"}]}

use mlua::chunk::ChunkMode;
use mlua::{Error, Lua};
use serde_json::{Value, json};
use std::io::{BufRead, Write};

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

fn main() {
    let lua = Lua::new();
    let mut checked = 0u64;
    let mut errors: Vec<Value> = Vec::new();
    for path in std::io::stdin().lock().lines().map_while(Result::ok) {
        let path = path.trim_end_matches('\r');
        if path.is_empty() {
            continue;
        }
        checked += 1;
        match std::fs::read(path) {
            Ok(source) => {
                if let Some((line, message)) = syntax_error(&lua, &source) {
                    errors.push(json!({"path": path, "line": line, "message": message}));
                }
            }
            Err(error) => errors.push(json!({"path": path, "line": null, "message": format!("unreadable: {error}")})),
        }
    }
    let output = json!({"checked": checked, "errors": errors});
    let mut stdout = std::io::stdout().lock();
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
}
