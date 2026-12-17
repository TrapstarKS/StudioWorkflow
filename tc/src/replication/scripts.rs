//! Client scripts of the place. In the server world their source is a comment that names the real one,
//! because that world has a client VM for each player and none of them may run the game.

use kiu_core::{Doc, InstanceBuilder, Ref, Variant};
use std::collections::{HashMap, HashSet};

const MARK: &str = "--studioworkflow-client-script ";
// after the number, on a script that waits for its world to be ready
const HELD: &str = " held";
const RUN_CONTEXT_CLIENT: u32 = 2;
// its errors about itself start with this too, as `FAULT` in `bridge.luau`
pub(super) const BRIDGE: &str = "StudioWorkflowReplication";
pub(super) const BRIDGE_SOURCE: &str = include_str!("bridge.luau");

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Side {
    Client,
    Server,
}

/// The side a script runs on, or None for a ModuleScript and for anything else.
pub(super) fn side(doc: &Doc, r: Ref) -> Option<Side> {
    match doc.class_of(r)?.as_str() {
        "LocalScript" => Some(Side::Client),
        "Script" => Some(match doc.get_prop(r, "RunContext") {
            Some(Variant::Enum(context)) if context.to_u32() == RUN_CONTEXT_CLIENT => Side::Client,
            _ => Side::Server,
        }),
        _ => None,
    }
}

fn source(doc: &Doc, r: Ref) -> String {
    doc.get_prop(r, "Source").and_then(|value| kiu_core::io::variant_string(&value).map(str::to_string)).unwrap_or_default()
}

fn enabled(doc: &Doc, r: Ref) -> bool {
    !matches!(doc.get_prop(r, "Disabled"), Some(Variant::Bool(true))) && !matches!(doc.get_raw(r, "Enabled"), Some(Variant::Bool(false)))
}

pub(super) struct Sources {
    // what both ends of the link run
    pub(super) bridge: String,
    texts: Vec<String>,
    numbers: HashMap<String, usize>,
}

impl Default for Sources {
    fn default() -> Sources {
        Sources { bridge: BRIDGE_SOURCE.into(), texts: Vec::new(), numbers: HashMap::new() }
    }
}

impl Sources {
    fn mark(&mut self, text: String) -> String {
        let next = self.texts.len();
        let number = *self.numbers.entry(text).or_insert_with_key(|text| {
            self.texts.push(text.clone());
            next
        });
        format!("{MARK}{number}")
    }

    // (the real source, whether the script is held)
    fn read(&self, marked: &str) -> Option<(&str, bool)> {
        let rest = marked.strip_prefix(MARK)?;
        let (number, held) = match rest.strip_suffix(HELD) {
            Some(number) => (number, true),
            None => (rest, false),
        };
        Some((self.texts.get(number.parse::<usize>().ok()?)?.as_str(), held))
    }

    /// What a client runs for `r`. Nothing for a server script: its source never leaves the server.
    pub(super) fn for_client(&self, doc: &Doc, r: Ref) -> Option<Variant> {
        let text = match side(doc, r)? {
            Side::Server => String::new(),
            Side::Client => {
                let text = source(doc, r);
                self.read(&text).map(|(real, _)| real.to_string()).unwrap_or(text)
            }
        };
        Some(Variant::String(text))
    }

    /// Puts every client script of the place behind its mark and adds the bridge. Returns what the
    /// clients must not see: stand-ins for the default scripts that the engine would add for each
    /// player, and the bridge itself.
    pub(super) fn prepare(&mut self, doc: &mut Doc) -> Result<(Ref, HashSet<Ref>), String> {
        for r in doc.descendants(doc.root()) {
            if side(doc, r) == Some(Side::Client) {
                let text = source(doc, r);
                let mark = self.mark(text);
                doc.set_prop(r, "Source", Some(Variant::String(mark)));
            }
        }
        let starter = doc.service("StarterPlayer").and_then(|starter| doc.find_child_of_class(starter, "StarterPlayerScripts"))
            .ok_or("the place has no StarterPlayerScripts")?;
        let mut hidden = HashSet::new();
        for (class, name, text) in [("LocalScript", "PlayerScriptsLoader", ""), ("ModuleScript", "PlayerModule", "return {}"), ("LocalScript", "RbxCharacterSounds", "")] {
            if doc.find_child(starter, name).is_none() {
                hidden.insert(doc.insert_builder(script(class, name, text), starter));
            }
        }
        let bridge = doc.insert_builder(script("LocalScript", BRIDGE, &self.bridge), starter);
        hidden.insert(bridge);
        Ok((bridge, hidden))
    }

    /// Keeps a client script of a client's starting document from running before `release`.
    pub(super) fn hold(&mut self, doc: &mut Doc, r: Ref) {
        match side(doc, r) {
            Some(Side::Client) => {
                let text = source(doc, r);
                let mut mark = if self.read(&text).is_some() { text } else { self.mark(text) };
                if enabled(doc, r) {
                    mark.push_str(HELD);
                    doc.set_prop(r, "Disabled", Some(Variant::Bool(true)));
                }
                doc.set_prop(r, "Source", Some(Variant::String(mark)));
            }
            Some(Side::Server) => doc.set_prop(r, "Source", Some(Variant::String(String::new()))),
            None => {}
        }
    }

    /// Gives every held script its source and lets it run, ReplicatedFirst before the rest.
    pub(super) fn release(&self, doc: &mut Doc) {
        let first = doc.service("ReplicatedFirst").map(|first| doc.descendants(first)).unwrap_or_default();
        let early: HashSet<Ref> = first.iter().copied().collect();
        let rest = doc.descendants(doc.root()).into_iter().filter(|r| !early.contains(r));
        for r in first.iter().copied().chain(rest.collect::<Vec<_>>()) {
            if side(doc, r) != Some(Side::Client) {
                continue;
            }
            let text = source(doc, r);
            let Some((real, held)) = self.read(&text) else { continue };
            let real = real.to_string();
            doc.set_prop(r, "Source", Some(Variant::String(real)));
            if held {
                doc.set_prop(r, "Disabled", Some(Variant::Bool(false)));
            }
        }
    }
}

fn script(class: &str, name: &str, text: &str) -> InstanceBuilder {
    InstanceBuilder::new(class).with_name(name).with_property("Source", Variant::String(text.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::io;

    fn text(doc: &Doc, r: Ref) -> String {
        source(doc, r)
    }

    #[test]
    fn marks_hide_client_sources_and_release_restores_them() {
        let mut doc = Doc::new(io::new_place(false));
        let gui = doc.service("StarterGui").unwrap();
        let storage = doc.service("ServerScriptService").unwrap();
        let run = doc.insert_builder(script("LocalScript", "Run", "print(1)"), gui);
        let off = doc.insert_builder(script("LocalScript", "Off", "print(1)").with_property("Disabled", Variant::Bool(true)), gui);
        let module = doc.insert_builder(script("ModuleScript", "Module", "return 1"), gui);
        let server = doc.insert_builder(script("Script", "Server", "print(2)"), storage);

        let mut sources = Sources::default();
        let (bridge, hidden) = sources.prepare(&mut doc).unwrap();
        assert!(hidden.contains(&bridge) && hidden.len() == 4);
        assert!(text(&doc, run).starts_with(MARK) && text(&doc, run) == text(&doc, off));
        assert_eq!((text(&doc, module).as_str(), text(&doc, server).as_str()), ("return 1", "print(2)"));
        assert_eq!(sources.for_client(&doc, run), Some(Variant::String("print(1)".into())));
        assert_eq!(sources.for_client(&doc, server), Some(Variant::String(String::new())));
        assert_eq!(sources.for_client(&doc, module), None);

        for r in [run, off, module, server] {
            sources.hold(&mut doc, r);
        }
        assert!(!enabled(&doc, run) && !enabled(&doc, off));
        assert_eq!(text(&doc, server), "");
        sources.release(&mut doc);
        assert!(enabled(&doc, run) && !enabled(&doc, off), "a script the place disabled stays disabled");
        assert_eq!((text(&doc, run).as_str(), text(&doc, off).as_str()), ("print(1)", "print(1)"));
    }

    #[test]
    fn the_default_scripts_of_the_place_are_kept() {
        let mut doc = Doc::new(io::new_place(false));
        let starter = doc.service("StarterPlayer").and_then(|s| doc.find_child_of_class(s, "StarterPlayerScripts")).unwrap();
        let own = doc.insert_builder(script("ModuleScript", "PlayerModule", "return 'own'"), starter);
        let (_, hidden) = Sources::default().prepare(&mut doc).unwrap();
        assert!(!hidden.contains(&own) && hidden.len() == 3);
        assert_eq!(text(&doc, own), "return 'own'");
    }

    #[test]
    fn the_bridge_is_valid_luau() {
        assert_eq!(crate::engine::syntax_error(BRIDGE_SOURCE), None);
    }
}
