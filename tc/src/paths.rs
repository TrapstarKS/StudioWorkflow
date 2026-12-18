//! Studio naming, with a Team Create and saved-place identity for verifiable duplicates.

// play_test uses only the naming part
#![allow(dead_code)]

use kiu_core::{Doc, Ref, Variant};
use serde_json::{Map, Value, json};
use std::collections::HashMap;

const ALLOWED_ROOTS: [&str; 10] = [
    "Workspace",
    "ReplicatedFirst",
    "ReplicatedStorage",
    "ServerScriptService",
    "ServerStorage",
    "StarterPlayer",
    "StarterGui",
    "StarterPack",
    "Lighting",
    "SoundService",
];

pub fn is_script(class: &str) -> bool {
    matches!(class, "Script" | "LocalScript" | "ModuleScript")
}

pub fn watched_root(name: &str) -> bool {
    ALLOWED_ROOTS.contains(&name)
}

fn class(doc: &Doc, r: Ref) -> String {
    doc.class_of(r).map(|c| c.to_string()).unwrap_or_default()
}

fn class_is(doc: &Doc, r: Ref, test: impl Fn(&str) -> bool) -> bool {
    doc.get(r).is_some_and(|i| test(i.class.as_str()))
}

fn name(doc: &Doc, r: Ref) -> &str {
    doc.get(r).map(|i| i.name.as_str()).unwrap_or_default()
}

/// Every script under the roots the Studio plugin watches.
pub fn scripts(doc: &Doc) -> Vec<Ref> {
    let root = doc.root();
    let mut found = Vec::new();
    for &service in doc.children_of(root) {
        if !ALLOWED_ROOTS.contains(&name(doc, service)) {
            continue;
        }
        let mut stack = vec![service];
        while let Some(r) = stack.pop() {
            for &child in doc.children_of(r) {
                if class_is(doc, child, is_script) {
                    found.push(child);
                }
                stack.push(child);
            }
        }
    }
    found
}

/// Same as `observer.luau` encodeSegment: keeps [A-Za-z0-9_ -], percent-encodes every other byte.
pub fn encode_segment(name: &str) -> String {
    if name.is_empty() {
        return "%00".into();
    }
    let mut encoded = String::new();
    for byte in name.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b' ' | b'-') {
            encoded.push(byte as char);
        } else {
            encoded.push_str(&format!("%{byte:02X}"));
        }
    }
    let trimmed = encoded.trim_end_matches(' ');
    let spaces = encoded.len() - trimmed.len();
    let mut encoded = format!("{trimmed}{}", "%20".repeat(spaces));
    let base = encoded.split('.').next().unwrap_or(&encoded).to_ascii_lowercase();
    let reserved = matches!(base.as_str(), "con" | "prn" | "aux" | "nul")
        || (base.len() == 4 && (base.starts_with("com") || base.starts_with("lpt")) && matches!(base.as_bytes()[3], b'1'..=b'9'));
    if reserved {
        let first = encoded.as_bytes()[0];
        encoded = format!("%{first:02X}{}", &encoded[1..]);
    }
    encoded
}

/// Inverse of `encode_segment`. None for anything it would not write, including a `~` ordinal,
/// which names a sibling rather than an instance.
pub fn decode_segment(segment: &str) -> Option<String> {
    if segment == "%00" {
        return Some(String::new());
    }
    let mut bytes = Vec::with_capacity(segment.len());
    let mut rest = segment.as_bytes();
    while let Some((&byte, tail)) = rest.split_first() {
        if byte == b'%' {
            let hex = std::str::from_utf8(tail.get(..2)?).ok()?;
            bytes.push(u8::from_str_radix(hex, 16).ok()?);
            rest = &tail[2..];
        } else {
            bytes.push(byte);
            rest = tail;
        }
    }
    let name = String::from_utf8(bytes).ok()?;
    (!name.is_empty() && encode_segment(&name) == segment).then_some(name)
}

/// Class and, for a Script, RunContext for an extension such as `server.luau`.
pub fn script_kind(extension: &str) -> Option<(&'static str, Option<u32>)> {
    Some(match extension {
        "luau" => ("ModuleScript", None),
        "local.luau" => ("LocalScript", None),
        "legacy.luau" => ("Script", Some(0)),
        "server.luau" => ("Script", Some(1)),
        "client.luau" => ("Script", Some(2)),
        "plugin.luau" => ("Script", Some(3)),
        _ => return None,
    })
}

fn run_context(doc: &Doc, r: Ref) -> &'static str {
    match doc.get_prop(r, "RunContext") {
        Some(Variant::Enum(e)) => match e.to_u32() {
            1 => "Server",
            2 => "Client",
            3 => "Plugin",
            _ => "Legacy",
        },
        _ => "Legacy",
    }
}

fn extension(doc: &Doc, r: Ref) -> String {
    match class(doc, r).as_str() {
        "ModuleScript" => ".luau".into(),
        "LocalScript" => ".local.luau".into(),
        _ => format!(".{}.luau", run_context(doc, r).to_ascii_lowercase()),
    }
}

fn instance_path(doc: &Doc, r: Ref) -> (String, bool) {
    let root = doc.root();
    let mut segments = Vec::new();
    let mut ambiguous = false;
    let mut current = r;
    while !current.is_none() && current != root && doc.exists(current) {
        let own = name(doc, current);
        let mut segment = encode_segment(own);
        let parent = doc.parent_of(current);
        if !parent.is_none() {
            let mut count = 0;
            let mut ordinal = 0;
            for &sibling in doc.children_of(parent) {
                if name(doc, sibling) == own {
                    count += 1;
                    if sibling == current {
                        ordinal = count;
                    }
                }
            }
            if count > 1 {
                segment = format!("{segment}~{ordinal}");
                ambiguous = true;
            }
        }
        segments.push(segment);
        current = parent;
    }
    segments.reverse();
    (segments.join("/"), ambiguous)
}

// Read only the serialized property. A default or a generated GUID cannot identify a saved script.
fn script_guid(doc: &Doc, r: Ref) -> Option<String> {
    let Variant::String(raw) = doc.get_raw(r, "ScriptGuid")? else { return None };
    let raw = raw.strip_prefix('{').and_then(|s| s.strip_suffix('}')).unwrap_or(raw);
    if raw.len() != 36 || !raw.bytes().enumerate().all(|(i, b)| {
        if matches!(i, 8 | 13 | 18 | 23) { b == b'-' } else { b.is_ascii_hexdigit() }
    }) {
        return None;
    }
    let guid = raw.replace('-', "").to_ascii_lowercase();
    guid.bytes().any(|b| b != b'0').then_some(guid)
}

fn unique_guids(doc: &Doc, refs: impl Iterator<Item = Ref>) -> HashMap<Ref, String> {
    let mut owners = HashMap::new();
    for r in refs {
        if let Some(guid) = script_guid(doc, r) {
            owners.entry(guid).and_modify(|owner| *owner = None).or_insert(Some(r));
        }
    }
    owners.into_iter().filter_map(|(guid, r)| Some((r?, guid))).collect()
}

fn identified_base(base: &str, guid: &str) -> String {
    // Literal tildes are percent-escaped. No ordinal, including an ancestor's, is part of identity.
    let plain = base.split('/').map(|part| part.split('~').next().unwrap_or_default()).collect::<Vec<_>>().join("/");
    format!("{plain}~g{guid}")
}

/// Relative file and whether the target is still ambiguous. Recomputed before a write.
pub fn file_path(doc: &Doc, r: Ref) -> (String, bool) {
    let (base, ambiguous) = instance_path(doc, r);
    if ambiguous && package_link(doc, r).is_none() && script_guid(doc, r).is_some()
        && let Some(guid) = unique_guids(doc, scripts(doc).into_iter()).get(&r)
    {
        return (identified_base(&base, guid) + &extension(doc, r), false);
    }
    (base + &extension(doc, r), ambiguous)
}

/// Like `Instance:GetFullName()`.
pub fn full_name(doc: &Doc, r: Ref) -> String {
    let root = doc.root();
    let mut names = Vec::new();
    let mut current = r;
    while !current.is_none() && current != root && doc.exists(current) {
        names.push(doc.name_of(current));
        current = doc.parent_of(current);
    }
    names.reverse();
    names.join(".")
}

fn attribute(value: &Variant) -> Value {
    let (kind, text) = match value {
        Variant::String(s) => ("string", s.clone()),
        Variant::Bool(b) => ("boolean", b.to_string()),
        Variant::Float64(n) => ("number", format_number(*n)),
        Variant::Float32(n) => ("number", format_number(*n as f64)),
        Variant::Int32(n) => ("number", n.to_string()),
        Variant::Int64(n) => ("number", n.to_string()),
        other => (variant_kind(other), format!("{other:?}")),
    };
    json!({ "kind": kind, "value": text })
}

fn format_number(n: f64) -> String {
    if n.fract() == 0.0 && n.abs() < 1e15 { format!("{}", n as i64) } else { n.to_string() }
}

fn variant_kind(value: &Variant) -> &'static str {
    match value {
        Variant::Vector3(_) => "Vector3",
        Variant::Vector2(_) => "Vector2",
        Variant::Color3(_) => "Color3",
        Variant::CFrame(_) => "CFrame",
        Variant::UDim(_) => "UDim",
        Variant::UDim2(_) => "UDim2",
        Variant::BrickColor(_) => "BrickColor",
        Variant::NumberRange(_) => "NumberRange",
        Variant::NumberSequence(_) => "NumberSequence",
        Variant::ColorSequence(_) => "ColorSequence",
        Variant::Rect(_) => "Rect",
        Variant::Font(_) => "Font",
        _ => "unknown",
    }
}

fn package_link_of(doc: &Doc, holder: Ref) -> Option<Ref> {
    doc.children_of(holder).iter().copied().find(|&child| class_is(doc, child, |c| c == "PackageLink"))
}

// package root: the nearest ancestor (or `r`) holding a PackageLink
fn package_link(doc: &Doc, r: Ref) -> Option<(Ref, Ref)> {
    let root = doc.root();
    let mut current = r;
    while !current.is_none() && current != root && doc.exists(current) {
        if let Some(link) = package_link_of(doc, current) {
            return Some((current, link));
        }
        current = doc.parent_of(current);
    }
    None
}

fn package_json(doc: &Doc, root: &str, link: Ref) -> Value {
    let raw = doc.get_prop(link, "PackageId").map(|v| format!("{v:?}")).unwrap_or_default();
    let digits: String = raw.chars().rev().skip_while(|c| !c.is_ascii_digit()).take_while(char::is_ascii_digit).collect();
    let id: String = digits.chars().rev().collect();
    json!({ "root": root, "id": if id.is_empty() { Value::Null } else { json!(id) } })
}

fn non_script_children(doc: &Doc, r: Ref) -> Value {
    let children: Vec<Value> = doc
        .children_of(r)
        .iter()
        .filter_map(|&child| {
            let c = class(doc, child);
            (!is_script(&c) && c != "Folder").then(|| json!({ "name": doc.name_of(child), "class": c }))
        })
        .collect();
    Value::Array(children)
}

// computed from scratch; the observer gets the same from a `Layout`
#[cfg(test)]
pub fn metadata(doc: &Doc, r: Ref, identity: &str, ambiguous: bool) -> Value {
    let package = package_link(doc, r).map(|(holder, link)| (instance_path(doc, holder).0, link));
    script_metadata(doc, r, identity, ambiguous, &non_script_children(doc, r), package.as_ref().map(|(root, link)| (root.as_str(), *link)))
}

// `package` is the package root's instance path and its PackageLink
fn script_metadata(doc: &Doc, r: Ref, identity: &str, ambiguous: bool, children: &Value, package: Option<(&str, Ref)>) -> Value {
    let class_name = class(doc, r);
    let mut attributes = Map::new();
    if let Some(Variant::Attributes(list)) = doc.get_prop(r, "Attributes") {
        for (name, value) in list.iter() {
            attributes.insert(name.to_string(), attribute(value));
        }
    }
    let tags: Vec<String> = match doc.get_prop(r, "Tags") {
        Some(Variant::Tags(tags)) => tags.iter().map(str::to_string).collect(),
        _ => Vec::new(),
    };
    let mut metadata = json!({
        "class": class_name,
        "instance_id": identity,
        "attributes": attributes,
        "tags": tags,
        "ambiguous": ambiguous,
        "non_script_children": children.clone(),
    });
    if class_name != "ModuleScript" {
        let enabled = match (doc.get_prop(r, "Enabled"), doc.get_prop(r, "Disabled")) {
            (Some(Variant::Bool(e)), _) => e,
            (_, Some(Variant::Bool(d))) => !d,
            _ => true,
        };
        metadata["enabled"] = json!(enabled);
        metadata["run_context"] = json!(run_context(doc, r));
    }
    if let Some((root, link)) = package {
        metadata["package"] = package_json(doc, root, link);
    }
    metadata
}

/// The tree facts of a script's record, without the script's own properties.
pub struct Placed {
    pub r: Ref,
    // file path without its extension
    base: String,
    ambiguous: bool,
    guid: Option<String>,
    pub full_name: String,
    children: Value,
    package: Option<(String, Ref)>,
}

impl Placed {
    pub fn file(&self, doc: &Doc) -> (String, bool) {
        if let Some(guid) = &self.guid {
            return (identified_base(&self.base, guid) + &extension(doc, self.r), false);
        }
        (self.base.clone() + &extension(doc, self.r), self.ambiguous)
    }

    pub fn record(&self, doc: &Doc, identity: &str) -> (String, Value) {
        let package = self.package.as_ref().map(|(root, link)| (root.as_str(), *link));
        let (file, ambiguous) = self.file(doc);
        let mut metadata = script_metadata(doc, self.r, identity, ambiguous, &self.children, package);
        if let Some(guid) = &self.guid {
            metadata["script_guid"] = json!(guid);
        }
        (file, metadata)
    }
}

/// Watched scripts and their tree facts, rebuilt only when `Doc::tree_version` (inserts, moves,
/// removals, renames, remote ones too) or `Doc::serial` changes, as kiu's tree caches do.
/// Property churn such as a collaborator's camera does not invalidate it.
#[derive(Default)]
pub struct Layout {
    stamp: Option<(u64, u64)>,
    pub scripts: Vec<Placed>,
}

impl Layout {
    /// True when the tree had changed.
    pub fn refresh(&mut self, doc: &Doc) -> bool {
        let stamp = (doc.serial, doc.tree_version);
        let changed = self.stamp != Some(stamp);
        if changed {
            let mut walk = Walk { doc, ordinals: HashMap::new(), paths: HashMap::new(), links: HashMap::new() };
            self.scripts = scripts(doc).into_iter().map(|r| walk.place(r)).collect();
            self.stamp = Some(stamp);
        }
        // Property changes need not advance tree_version. Count even scripts with no readable Source.
        if self.scripts.iter().any(|s| s.ambiguous && s.package.is_none()) {
            let mut unique = unique_guids(doc, self.scripts.iter().map(|s| s.r));
            for script in &mut self.scripts {
                if script.ambiguous && script.package.is_none() {
                    script.guid = unique.remove(&script.r);
                }
            }
        }
        changed
    }
}

// memoized per ancestor so many scripts under one parent cost one pass
struct Walk<'d> {
    doc: &'d Doc,
    // parent -> ordinal of each child whose name a sibling shares
    ordinals: HashMap<Ref, HashMap<Ref, usize>>,
    // instance -> (instance path, ambiguous, full name)
    paths: HashMap<Ref, (String, bool, String)>,
    // instance -> its first PackageLink child
    links: HashMap<Ref, Option<Ref>>,
}

impl Walk<'_> {
    fn place(&mut self, r: Ref) -> Placed {
        let (base, ambiguous, full_name) = self.path(r);
        let package = self.package(r);
        Placed { r, base, ambiguous, guid: None, full_name, children: non_script_children(self.doc, r), package }
    }

    fn path(&mut self, r: Ref) -> (String, bool, String) {
        let doc = self.doc;
        let root = doc.root();
        // uncached ancestors, nearest first
        let mut chain = Vec::new();
        let mut current = r;
        while !current.is_none() && current != root && doc.exists(current) && !self.paths.contains_key(&current) {
            chain.push(current);
            current = doc.parent_of(current);
        }
        let known = self.paths.get(&current).cloned();
        let mut top = known.is_none();
        let (mut path, mut ambiguous, mut full) = known.unwrap_or_default();
        for &node in chain.iter().rev() {
            let own = name(doc, node);
            let mut segment = encode_segment(own);
            if let Some(ordinal) = self.ordinal(node) {
                segment = format!("{segment}~{ordinal}");
                ambiguous = true;
            }
            if top {
                (path, full) = (segment, own.to_string());
                top = false;
            } else {
                path = format!("{path}/{segment}");
                full = format!("{full}.{own}");
            }
            self.paths.insert(node, (path.clone(), ambiguous, full.clone()));
        }
        (path, ambiguous, full)
    }

    fn ordinal(&mut self, r: Ref) -> Option<usize> {
        let doc = self.doc;
        let parent = doc.parent_of(r);
        if parent.is_none() {
            return None;
        }
        let ordinals = self.ordinals.entry(parent).or_insert_with(|| {
            let children = doc.children_of(parent);
            let mut counts: HashMap<&str, usize> = HashMap::new();
            for &child in children {
                *counts.entry(name(doc, child)).or_default() += 1;
            }
            let mut seen: HashMap<&str, usize> = HashMap::new();
            let mut ordinals = HashMap::new();
            for &child in children {
                let own = name(doc, child);
                if counts[own] > 1 {
                    let ordinal = seen.entry(own).or_default();
                    *ordinal += 1;
                    ordinals.insert(child, *ordinal);
                }
            }
            ordinals
        });
        ordinals.get(&r).copied()
    }

    fn package(&mut self, r: Ref) -> Option<(String, Ref)> {
        let doc = self.doc;
        let root = doc.root();
        let mut current = r;
        while !current.is_none() && current != root && doc.exists(current) {
            if let Some(link) = *self.links.entry(current).or_insert_with(|| package_link_of(doc, current)) {
                return Some((self.path(current).0, link));
            }
            current = doc.parent_of(current);
        }
        None
    }
}
