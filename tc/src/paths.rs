//! Studio naming, with a Team Create and saved-place identity for verifiable duplicates.

// play_test uses only the naming part
#![allow(dead_code)]

use kiu_core::{Doc, Ref, Variant};
use serde_json::{Map, Value, json};
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};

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

pub(crate) fn class(doc: &Doc, r: Ref) -> &str {
    doc.get(r).map(|i| i.class.as_str()).unwrap_or_default()
}

fn class_is(doc: &Doc, r: Ref, test: impl Fn(&str) -> bool) -> bool {
    doc.get(r).is_some_and(|i| test(i.class.as_str()))
}

pub(crate) fn name(doc: &Doc, r: Ref) -> &str {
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
    let mut encoded = String::with_capacity(name.len());
    for byte in name.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b' ' | b'-') {
            encoded.push(byte as char);
        } else {
            encoded.push_str(&format!("%{byte:02X}"));
        }
    }
    let trimmed = encoded.trim_end_matches(' ').len();
    let spaces = encoded.len() - trimmed;
    encoded.truncate(trimmed);
    for _ in 0..spaces {
        encoded.push_str("%20");
    }
    // Encoded segments are ASCII and literal dots have already been escaped.
    let reserved = match encoded.len() {
        3 => ["con", "prn", "aux", "nul"].iter().any(|s| encoded.eq_ignore_ascii_case(s)),
        4 => matches!(encoded.as_bytes()[3], b'1'..=b'9')
            && (encoded[..3].eq_ignore_ascii_case("com") || encoded[..3].eq_ignore_ascii_case("lpt")),
        _ => false,
    };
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

fn extension(doc: &Doc, r: Ref) -> &'static str {
    match class(doc, r) {
        "ModuleScript" => ".luau",
        "LocalScript" => ".local.luau",
        _ => match run_context(doc, r) {
            "Server" => ".server.luau",
            "Client" => ".client.luau",
            "Plugin" => ".plugin.luau",
            _ => ".legacy.luau",
        },
    }
}

pub(crate) fn sibling_ordinal(doc: &Doc, parent: Ref, r: Ref, own: &str) -> Option<usize> {
    let mut count = 0;
    let mut ordinal = 0;
    for &sibling in doc.children_of(parent) {
        if name(doc, sibling) == own {
            count += 1;
            if sibling == r {
                ordinal = count;
            }
            if count > 1 && ordinal != 0 {
                break;
            }
        }
    }
    (count > 1).then_some(ordinal)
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
        if !parent.is_none() && let Some(ordinal) = sibling_ordinal(doc, parent, current, own) {
            segment = format!("{segment}~{ordinal}");
            ambiguous = true;
        }
        segments.push(segment);
        current = parent;
    }
    segments.reverse();
    (segments.join("/"), ambiguous)
}

// Read only the serialized property. A default or a generated GUID cannot identify a saved script.
fn script_guid(doc: &Doc, r: Ref) -> Option<u128> {
    let Variant::String(raw) = doc.get_raw(r, "ScriptGuid")? else { return None };
    let raw = raw.strip_prefix('{').and_then(|s| s.strip_suffix('}')).unwrap_or(raw);
    if raw.len() != 36 {
        return None;
    }
    let mut guid = 0u128;
    for (i, b) in raw.bytes().enumerate() {
        if matches!(i, 8 | 13 | 18 | 23) {
            if b != b'-' {
                return None;
            }
        } else {
            guid = (guid << 4) | u128::from((b as char).to_digit(16)?);
        }
    }
    (guid != 0).then_some(guid)
}

fn guid_owners(doc: &Doc, refs: impl Iterator<Item = Ref>) -> HashMap<u128, Option<Ref>> {
    let mut owners = HashMap::new();
    for r in refs {
        if let Some(guid) = script_guid(doc, r) {
            owners.entry(guid).and_modify(|owner| *owner = None).or_insert(Some(r));
        }
    }
    owners
}

fn unique_guid(owners: &HashMap<u128, Option<Ref>>, guid: u128, r: Ref) -> Option<String> {
    (owners.get(&guid) == Some(&Some(r))).then(|| format!("{guid:032x}"))
}

fn identified_base(base: &str, guid: &str) -> String {
    // Literal tildes are percent-escaped. No ordinal, including an ancestor's, is part of identity.
    let plain = base.split('/').map(|part| part.split('~').next().unwrap_or_default()).collect::<Vec<_>>().join("/");
    format!("{plain}~g{guid}")
}

/// Relative file and whether the target is still ambiguous. Recomputed before a write.
pub fn file_path(doc: &Doc, r: Ref) -> (String, bool) {
    let (base, ambiguous) = instance_path(doc, r);
    if ambiguous && package_link(doc, r).is_none() && let Some(guid) = script_guid(doc, r)
        && let Some(id) = unique_guid(&guid_owners(doc, scripts(doc).into_iter()), guid, r)
    {
        return (identified_base(&base, &id) + extension(doc, r), false);
    }
    (base + extension(doc, r), ambiguous)
}

/// Watched files in script order, without the observer's full names or metadata.
pub fn script_files(doc: &Doc) -> Vec<(Ref, String, bool)> {
    let refs = scripts(doc);
    let mut walk = Walk::new(doc, false);
    let mut owners = None;
    refs.iter().map(|&r| {
        let (mut file, mut ambiguous, _) = walk.path(r);
        if ambiguous && let Some(guid) = script_guid(doc, r) && walk.package(r).is_none()
            && let Some(id) = unique_guid(owners.get_or_insert_with(|| guid_owners(doc, refs.iter().copied())), guid, r)
        {
            file = identified_base(&file, &id);
            ambiguous = false;
        }
        file.push_str(extension(doc, r));
        (r, file, ambiguous)
    }).collect()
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
            (!is_script(c) && c != "Folder").then(|| json!({ "name": doc.name_of(child), "class": c }))
        })
        .collect();
    Value::Array(children)
}

#[cfg(test)]
pub fn metadata(doc: &Doc, r: Ref, identity: &str, ambiguous: bool) -> Value {
    let package = package_link(doc, r).map(|(holder, link)| (instance_path(doc, holder).0, link));
    let placed = Placed {
        r, base: String::new(), ambiguous, guid: None, full_name: String::new(),
        children: non_script_children(doc, r), package,
    };
    placed.metadata(doc, identity, None).into_owned()
}

fn attributes(doc: &Doc, r: Ref) -> Value {
    let mut attributes = Map::new();
    if let Some(Variant::Attributes(list)) = doc.get_prop(r, "Attributes") {
        for (name, value) in list.iter() {
            attributes.insert(name.to_string(), attribute(value));
        }
    }
    Value::Object(attributes)
}

/// The tree facts of a script's record, without the script's own properties.
pub struct Placed {
    pub r: Ref,
    base: String,
    ambiguous: bool,
    guid: Option<String>,
    pub full_name: String,
    children: Value,
    package: Option<(String, Ref)>,
}

impl Placed {
    pub fn file_into(&self, doc: &Doc, file: &mut String) {
        let suffix = extension(doc, self.r);
        if let Some(guid) = &self.guid {
            *file = identified_base(&self.base, guid);
        } else {
            file.clear();
            file.reserve(self.base.len() + suffix.len());
            file.push_str(&self.base);
        }
        file.push_str(suffix);
    }

    pub fn file(&self, doc: &Doc) -> (String, bool) {
        let mut file = String::new();
        self.file_into(doc, &mut file);
        (file, self.ambiguous && self.guid.is_none())
    }

    pub fn record(&self, doc: &Doc, identity: &str) -> (String, Value) {
        (self.file(doc).0, self.metadata(doc, identity, None).into_owned())
    }

    // Only the acknowledged record can be reused. Property changes need not touch tree_version.
    pub fn metadata<'a>(&self, doc: &Doc, identity: &str, held: Option<&'a Value>) -> Cow<'a, Value> {
        let r = self.r;
        let class_name = class(doc, r);
        let attributes = attributes(doc, r);
        let tags = Value::Array(match doc.get_prop(r, "Tags") {
            Some(Variant::Tags(tags)) => tags.iter().map(|tag| Value::String(tag.to_string())).collect(),
            _ => Vec::new(),
        });
        let ambiguous = self.ambiguous && self.guid.is_none();
        let enabled = (class_name != "ModuleScript").then(|| match (doc.get_prop(r, "Enabled"), doc.get_prop(r, "Disabled")) {
            (Some(Variant::Bool(e)), _) => e,
            (_, Some(Variant::Bool(d))) => !d,
            _ => true,
        });
        let context = enabled.map(|_| run_context(doc, r));
        let package = self.package.as_ref().map(|(root, link)| package_json(doc, root, *link));
        if let Some(old) = held
            && old["class"] == class_name && old["instance_id"] == identity
            && old["attributes"] == attributes && old["tags"] == tags
            && old["ambiguous"] == ambiguous && old["non_script_children"] == self.children
            && old["enabled"].as_bool() == enabled && old["run_context"].as_str() == context
            && old.get("package") == package.as_ref() && old["script_guid"].as_str() == self.guid.as_deref()
        {
            return Cow::Borrowed(old);
        }
        let mut metadata = Value::Object(Map::from_iter([
            ("class".to_string(), class_name.into()),
            ("instance_id".to_string(), identity.into()),
            ("attributes".to_string(), attributes),
            ("tags".to_string(), tags),
            ("ambiguous".to_string(), ambiguous.into()),
            ("non_script_children".to_string(), self.children.clone()),
        ]));
        if let Some(enabled) = enabled {
            metadata["enabled"] = json!(enabled);
            metadata["run_context"] = json!(context);
        }
        if let Some(package) = package {
            metadata["package"] = package;
        }
        if let Some(guid) = &self.guid {
            metadata["script_guid"] = json!(guid);
        }
        Cow::Owned(metadata)
    }
}

/// Watched scripts and their tree facts, rebuilt only when `Doc::tree_version` (inserts, moves,
/// removals, renames, remote ones too) or `Doc::serial` changes, as kiu's tree caches do.
/// Property churn such as a collaborator's camera does not invalidate it.
#[derive(Default)]
pub struct Layout {
    stamp: Option<(u64, u64)>,
    pub scripts: Vec<Placed>,
    guid_candidates: Vec<usize>,
    shared_bases: Vec<usize>,
}

impl Layout {
    // RunContext and GUID changes can make previously distinct files collide without a tree edit.
    pub fn has_collision(&self, doc: &Doc) -> bool {
        let mut names = HashSet::with_capacity(self.shared_bases.len());
        self.shared_bases.iter().any(|&i| {
            let mut file = self.scripts[i].file(doc).0;
            file.make_ascii_lowercase();
            !names.insert(file)
        })
    }

    /// True when the tree had changed.
    pub fn refresh(&mut self, doc: &Doc) -> bool {
        let stamp = (doc.serial, doc.tree_version);
        let changed = self.stamp != Some(stamp);
        if changed {
            let mut walk = Walk::new(doc, true);
            self.scripts = scripts(doc).into_iter().map(|r| walk.place(r)).collect();
            self.guid_candidates = self.scripts.iter().enumerate()
                .filter_map(|(i, s)| (s.ambiguous && s.package.is_none()).then_some(i)).collect();
            // A GUID suffix is globally unique. All other file names retain the encoded base.
            self.shared_bases.clear();
            let mut bases = HashMap::with_capacity(self.scripts.len());
            for (index, script) in self.scripts.iter().enumerate() {
                if let Some(previous) = bases.insert(script.base.to_ascii_lowercase(), index) {
                    self.shared_bases.extend([previous, index]);
                }
            }
            self.shared_bases.sort_unstable();
            self.shared_bases.dedup();
            self.stamp = Some(stamp);
        }
        // Property changes need not advance tree_version. Count even scripts with no readable Source.
        let mut owners = None;
        for &index in &self.guid_candidates {
            let r = self.scripts[index].r;
            let guid = script_guid(doc, r).and_then(|guid| {
                let owners = owners.get_or_insert_with(|| guid_owners(doc, self.scripts.iter().map(|s| s.r)));
                unique_guid(owners, guid, r)
            });
            self.scripts[index].guid = guid;
        }
        changed
    }
}

pub(crate) fn sibling_ordinals(doc: &Doc, parent: Ref) -> HashMap<Ref, usize> {
    let children = doc.children_of(parent);
    if children.len() < 2 {
        return HashMap::new();
    }
    let mut seen: HashMap<&str, (Ref, usize)> = HashMap::new();
    let mut ordinals = HashMap::new();
    for &child in children {
        let (first, count) = seen.entry(name(doc, child)).or_insert((child, 0));
        *count += 1;
        if *count == 2 {
            ordinals.insert(*first, 1);
        }
        if *count > 1 {
            ordinals.insert(child, *count);
        }
    }
    ordinals
}

// memoized per ancestor so many scripts under one parent cost one pass
struct Walk<'d> {
    doc: &'d Doc,
    full_names: bool,
    // parent -> ordinal of each child whose name a sibling shares
    ordinals: HashMap<Ref, HashMap<Ref, usize>>,
    // instance -> (instance path, ambiguous, full name)
    paths: HashMap<Ref, (String, bool, String)>,
    // instance -> its first PackageLink child
    links: HashMap<Ref, Option<Ref>>,
}

impl<'d> Walk<'d> {
    fn new(doc: &'d Doc, full_names: bool) -> Self {
        Self { doc, full_names, ordinals: HashMap::new(), paths: HashMap::new(), links: HashMap::new() }
    }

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
            if !top {
                path.push('/');
                if self.full_names {
                    full.push('.');
                }
            }
            path.push_str(&segment);
            if self.full_names {
                full.push_str(own);
            }
            top = false;
            if node != r || !doc.children_of(node).is_empty() {
                self.paths.insert(node, (path.clone(), ambiguous, full.clone()));
            }
        }
        (path, ambiguous, full)
    }

    fn ordinal(&mut self, r: Ref) -> Option<usize> {
        let doc = self.doc;
        let parent = doc.parent_of(r);
        if parent.is_none() {
            return None;
        }
        let ordinals = self.ordinals.entry(parent).or_insert_with(|| sibling_ordinals(doc, parent));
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
