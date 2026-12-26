//! What a saved place names, read offline: the instances under the chosen paths, the asset ids in
//! their properties, attributes and script text, and the modules those scripts require by a path
//! written in the text. No Luau runs. Naming an id grants nothing: it only becomes one the Studio
//! account may be asked about.
use super::{Kind, numeric_id};
use kiu_core::{Doc, Ref, Variant, VariantType, reflect};
use rbx_reflection::{PropertyKind, PropertySerialization};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

const MAX_PATHS: usize = 128;
const MAX_PATH_BYTES: usize = 512;
// Modules followed from the scripts of the chosen paths, and the largest text read to find them.
const MAX_FOLLOWED: usize = 512;
const MAX_SOURCE: usize = 1024 * 1024;
const MAX_WHERE: usize = 160;
const PATHS: &str = "asset_paths needs 1 to 128 saved instance paths";
const SHAPE: &str = "asset_paths needs . or / paths of at most 512 UTF-8 bytes each";
const SEGMENTS: &str = "asset_paths cannot contain empty or padded segments or duplicate paths";

/// Served in this order. The lazy assets cannot spend the reserve of the other two.
#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub(super) enum Tier {
    Paths,
    Visible,
    Lazy,
}

impl Tier {
    pub(super) const ALL: [Tier; 3] = [Tier::Paths, Tier::Visible, Tier::Lazy];

    pub(super) fn label(self) -> &'static str {
        match self {
            Self::Paths => "paths",
            Self::Visible => "visible",
            Self::Lazy => "lazy",
        }
    }
}

/// What the paths of a request reached, for its report.
#[derive(Debug, Default, Eq, PartialEq)]
pub(super) struct Chosen {
    pub(super) instances: usize,
    pub(super) scripts: usize,
    pub(super) followed: usize,
}

/// Immutable references shared by all devices of a Play or by a seed.
#[derive(Debug, Default, Eq, PartialEq)]
pub(super) struct Scope {
    /// Named by a property that tells their kind.
    pub(super) assets: BTreeMap<u64, Kind>,
    // Named as two kinds of asset: neither can be checked, so the id is never asked for.
    pub(super) conflicts: BTreeSet<u64>,
    /// Named by text alone: a script, an attribute or another property. The delivery tells the kind.
    pub(super) loose: BTreeSet<u64>,
    /// Paths and Visible only. Any other id of the scope is lazy.
    pub(super) tiers: BTreeMap<u64, Tier>,
    /// The first instance that names each id.
    pub(super) named: BTreeMap<u64, String>,
    pub(super) chosen: Chosen,
    pub(super) limited: bool,
}

impl Scope {
    pub(super) fn names(&self, id: u64) -> bool {
        self.assets.contains_key(&id) || self.loose.contains(&id)
    }

    pub(super) fn len(&self) -> usize {
        self.assets.len() + self.loose.len()
    }

    pub(super) fn tier(&self, id: u64) -> Tier {
        self.tiers.get(&id).copied().unwrap_or(Tier::Lazy)
    }

    pub(super) fn ids(&self) -> impl Iterator<Item = u64> + '_ {
        self.assets.keys().chain(self.loose.iter()).copied()
    }
}

pub(super) struct Wanted<'a> {
    pub(super) paths: &'a [Vec<String>],
    /// Read the text of the whole place, not only of the paths.
    pub(super) whole: bool,
    pub(super) follow: bool,
    pub(super) limit: usize,
}

// One entry: instance names split at `.` or at `/`, never both.
fn segments(path: &str) -> Result<Vec<String>, &'static str> {
    if path.len() > MAX_PATH_BYTES || path.bytes().any(|b| b < 0x20 || b == 0x7f || b == b'\\')
        || path.contains('.') && path.contains('/')
    {
        return Err(SHAPE);
    }
    let parts: Vec<String> = path.split(['.', '/']).map(str::to_string).collect();
    if parts.iter().any(|part| part.is_empty() || part.trim() != part.as_str()) {
        return Err(SEGMENTS);
    }
    Ok(parts)
}

/// The asset_paths of a request, each split into instance names.
pub(super) fn paths(value: &Value) -> Result<Vec<Vec<String>>, &'static str> {
    let list = value.as_array().filter(|list| (1..=MAX_PATHS).contains(&list.len())).ok_or(PATHS)?;
    let mut found: Vec<Vec<String>> = Vec::with_capacity(list.len());
    for path in list {
        let parts = segments(path.as_str().ok_or(SHAPE)?)?;
        if found.contains(&parts) {
            return Err(SEGMENTS);
        }
        found.push(parts);
    }
    Ok(found)
}

// Siblings may share a name: a path means every instance it reaches.
fn reach(doc: &Doc, parts: &[String]) -> Vec<Ref> {
    let parts = match parts {
        [first, rest @ ..] if first.as_str() == "game" && !rest.is_empty() => rest,
        all => all,
    };
    let mut reached = vec![doc.root()];
    for part in parts {
        let mut next = Vec::new();
        for &parent in &reached {
            next.extend(doc.children_of(parent).iter().copied()
                .filter(|&child| doc.get(child).is_some_and(|instance| instance.name == *part)));
        }
        reached = next;
        if reached.is_empty() {
            break;
        }
    }
    reached
}

fn source(doc: &Doc, r: Ref) -> Option<&str> {
    let instance = doc.get(r)?;
    if !matches!(instance.class.as_str(), "Script" | "LocalScript" | "ModuleScript") {
        return None;
    }
    match doc.get_raw(r, "Source")? {
        Variant::String(text) => Some(text.as_str()),
        _ => None,
    }
}

// Where an id is named, for a report a person reads: bounded, and in plain characters.
fn place(doc: &Doc, r: Ref) -> String {
    let name = doc.full_name(r);
    let lower = name.to_ascii_lowercase();
    if ["//", "roblosecurity", "bearer", "cookie", "api_key", "api-key", "api key", "api.key", "apikey",
        "token", "signature", "secret", "password", "credential", "authorization"]
        .iter().any(|part| lower.contains(*part))
        || name.split(|c: char| !(c.is_ascii_alphanumeric() || "_+-".contains(c)))
            .any(|run| run.len() >= 32 && run.bytes().any(|b| b.is_ascii_digit()))
    {
        return "redacted".into();
    }
    name.chars().take(MAX_WHERE)
        .map(|c| if c.is_alphanumeric() || c.is_ascii_graphic() || c == ' ' { c } else { '?' }).collect()
}

// Bytes, names and arbitrary numeric properties never create a content reference.
fn content_ids(class: &str, name: &str, value: &Variant, read_text: bool) -> Option<[(u64, Kind); 2]> {
    let single = |id, kind| [(id, kind), (0, kind)];
    // Most properties have no id. Only text scans need reflection for a malformed URI:
    // a typed property must never fall through to the looser literal search.
    let id = match value {
        Variant::Enum(material) if name == "Material" && reflect::is_a(class, "BasePart") => {
            return Some(single(kiu_render::material::texture_pack(material.to_u32())?, Kind::TexturePack));
        }
        Variant::ContentId(id) => numeric_id(id.as_str())?,
        Variant::Content(content) => content.as_uri().and_then(numeric_id)?,
        Variant::String(text) => numeric_id(text).or_else(|| read_text.then_some(0))?,
        Variant::Int64(id) if *id > 0 => *id as u64,
        Variant::Font(_) => 0,
        Variant::Attributes(_) if read_text => 0,
        _ => return None,
    };
    // Consume metadata even during a whole-place text scan.
    if matches!((class, name), ("PackageLink", "PackageId") | ("VideoFrame", "Video" | "VideoContent"))
        || name == "LinkedSource" && reflect::is_a(class, "BaseScript")
    {
        return Some(single(0, Kind::Texture));
    }
    if matches!(value, Variant::Attributes(_)) {
        return None;
    }
    let info = reflect::prop(class, name)?;
    if let Variant::Font(font) = value {
        return (info.ty() == VariantType::Font).then(|| [
            (numeric_id(&font.family).unwrap_or(0), Kind::FontFamily),
            (font.cached_face_id.as_deref().and_then(numeric_id).unwrap_or(0), Kind::FontFace),
        ]);
    }
    if matches!(value, Variant::Int64(_)) {
        let PropertyKind::Canonical { serialization: PropertySerialization::Migrate(migration) } =
            &info.descriptor.kind else { return None };
        if !matches!(migration.perform(value), Ok(Variant::Content(_))) {
            return None;
        }
    } else if !matches!(info.ty(), VariantType::Content | VariantType::ContentId) {
        return None;
    }
    // Hints cover legacy deliveries without a type. They never decide eligibility.
    let hint = match info.canonical {
        "AssetId" | "Content" if reflect::is_a(class, "PartOperation") => Kind::Union,
        key if key.contains("TexturePack") => Kind::TexturePack,
        key if key.contains("Mesh") => Kind::Mesh,
        key if key.contains("Sound") || key.contains("Audio") || class == "AudioPlayer" => Kind::Sound,
        key if key.contains("Animation") => Kind::Animation,
        _ => Kind::Texture,
    };
    Some(single(id, hint))
}

pub(super) fn locate(doc: &Doc, mut wanted: BTreeSet<u64>) -> BTreeMap<u64, String> {
    let mut found = BTreeMap::new();
    if wanted.is_empty() {
        return found;
    }
    for r in doc.walk_descendants(doc.root()) {
        let Some(instance) = doc.get(r) else { continue };
        for (name, value) in instance.properties.iter() {
            if let Some(ids) = content_ids(instance.class.as_str(), name.as_str(), value, false) {
                for (id, _) in ids {
                    if id != 0 && wanted.remove(&id) {
                        found.insert(id, place(doc, r));
                        if wanted.is_empty() {
                            return found;
                        }
                    }
                }
            }
        }
    }
    found
}

struct Scan<'a> {
    doc: &'a Doc,
    limit: usize,
    scope: Scope,
    live: bool,
    ranked: BTreeSet<(Tier, u64)>,
    needs_replay: bool,
    last_name: Option<(Ref, u64)>,
}

impl Scan<'_> {
    fn note(&mut self, id: u64, r: Ref, tier: Option<Tier>) -> Result<bool, String> {
        if !self.scope.names(id) {
            if self.scope.len() >= self.limit {
                if !self.live {
                    return Err(format!("asset_auth: saved place exceeds asset_limit of {} distinct static assets", self.limit));
                }
                // Rank only on overflow. A later HUD or selected path displaces a lazy reference.
                let dropped_before = self.scope.limited;
                if !dropped_before {
                    self.ranked.extend(self.scope.ids().map(|key| (self.scope.tier(key), key)));
                    self.scope.limited = true;
                }
                let Some(&(last, key)) = self.ranked.last() else { return Ok(false) };
                if tier.unwrap_or(Tier::Lazy) >= last {
                    return Ok(false);
                }
                self.ranked.pop_last();
                self.needs_replay |= dropped_before;
                self.scope.assets.remove(&key);
                self.scope.named.remove(&key);
                self.scope.tiers.remove(&key);
                self.scope.loose.remove(&key);
                self.scope.conflicts.remove(&key);
            }
            // Many ids can come from one script. Its previous entry may have been displaced.
            let name = self.last_name.filter(|&(instance, _)| instance == r)
                .and_then(|(_, key)| self.scope.named.get(&key)).cloned()
                .unwrap_or_else(|| place(self.doc, r));
            self.scope.named.insert(id, name);
            self.last_name = Some((r, id));
        } else if tier.is_none_or(|next| self.scope.tier(id) <= next) {
            return Ok(true);
        }
        if self.scope.limited {
            self.ranked.remove(&(self.scope.tier(id), id));
        }
        if let Some(tier) = tier {
            let known = self.scope.tiers.entry(id).or_insert(tier);
            *known = (*known).min(tier);
        }
        if self.scope.limited {
            self.ranked.insert((self.scope.tier(id), id));
        }
        Ok(true)
    }

    fn typed(&mut self, id: u64, kind: Kind, r: Ref, tier: Option<Tier>) -> Result<(), String> {
        if self.scope.assets.get(&id) == Some(&kind) && tier.is_none_or(|next| self.scope.tier(id) <= next) {
            return Ok(());
        }
        if !self.note(id, r, tier)? {
            return Ok(());
        }
        self.scope.loose.remove(&id);
        match self.scope.assets.get(&id) {
            Some(&known) if known != kind => {
                self.scope.conflicts.insert(id);
            }
            Some(_) => {}
            None => {
                self.scope.assets.insert(id, kind);
            }
        }
        Ok(())
    }

    fn loose(&mut self, id: u64, r: Ref, tier: Option<Tier>) -> Result<(), String> {
        if self.note(id, r, tier)? && !self.scope.assets.contains_key(&id) {
            self.scope.loose.insert(id);
        }
        Ok(())
    }
}

/// Every id the request may ask for, in the order of the place, with the tier of each.
pub(super) fn scan(doc: &Doc, wanted: &Wanted) -> Result<Scope, String> {
    collect(doc, wanted, false)
}

pub(super) fn live(doc: &Doc, wanted: &Wanted) -> Result<Scope, String> {
    collect(doc, wanted, true)
}

fn collect(doc: &Doc, wanted: &Wanted, live: bool) -> Result<Scope, String> {
    let mut chosen = HashSet::new();
    for parts in wanted.paths {
        let reached = reach(doc, parts);
        if reached.is_empty() {
            return Err(format!("asset_paths: the saved place has no instance {}", parts.join(".")));
        }
        for top in reached {
            if chosen.insert(top) {
                chosen.extend(doc.walk_descendants(top));
            }
        }
    }
    // In the order of the place: two devices of one run must read the same list.
    let mut followed = HashSet::new();
    if wanted.follow && !chosen.is_empty() {
        let mut remaining = chosen.len();
        for r in doc.walk_descendants(doc.root()) {
            if followed.len() >= MAX_FOLLOWED || remaining == 0 {
                break;
            }
            if !chosen.contains(&r) {
                continue;
            }
            remaining -= 1;
            let Some(text) = source(doc, r) else { continue };
            for module in requires(doc, r, text) {
                if !chosen.contains(&module) && followed.len() < MAX_FOLLOWED {
                    followed.insert(module);
                }
            }
        }
    }
    let gui: HashSet<Ref> = doc.service("StarterGui").filter(|top| !chosen.contains(top))
        .map(|top| doc.walk_descendants(top).collect()).unwrap_or_default();
    let (scope, needs_replay) = gather(doc, wanted, live, &chosen, &followed, &gui, None)?;
    if !needs_replay {
        return Ok(scope);
    }
    // A promoted id may have been dropped earlier. Recover its first name and every
    // conflicting type without storing all the ids that exceeded the live limit.
    let (mut retained, _) = gather(doc, wanted, false, &chosen, &followed, &gui, Some(&scope))?;
    retained.limited = true;
    Ok(retained)
}

fn gather(doc: &Doc, wanted: &Wanted, live: bool, chosen: &HashSet<Ref>, followed: &HashSet<Ref>,
          gui: &HashSet<Ref>, retained: Option<&Scope>) -> Result<(Scope, bool), String> {
    let mut scan = Scan {
        doc, limit: wanted.limit, scope: Scope::default(), live, ranked: BTreeSet::new(), needs_replay: false, last_name: None,
    };
    scan.scope.chosen.instances = chosen.len();
    scan.scope.chosen.followed = followed.len();
    for r in doc.walk_descendants(doc.root()) {
        let Some(instance) = doc.get(r) else { continue };
        let class = instance.class.as_str();
        let picked = chosen.contains(&r);
        let module = !picked && followed.contains(&r);
        let mut priority = None;
        let mut tier = || *priority.get_or_insert_with(|| {
            if picked || module {
                Some(Tier::Paths)
            } else {
                (matches!(class, "ImageLabel" | "ImageButton") || gui.contains(&r)).then_some(Tier::Visible)
            }
        });
        if (picked || module) && source(doc, r).is_some() {
            scan.scope.chosen.scripts += 1;
        }
        for (name, value) in instance.properties.iter() {
            let name = name.as_str();
            let read_text = picked || wanted.whole || module && name == "Source";
            if let Some(ids) = content_ids(class, name, value, read_text) {
                for (id, kind) in ids {
                    if id != 0 && retained.is_none_or(|scope| scope.names(id)) {
                        scan.typed(id, kind, r, tier())?;
                    }
                }
                continue;
            }
            if !read_text {
                continue;
            }
            let mut ids = BTreeSet::new();
            match value {
                Variant::ContentId(id) => ids.extend(numeric_id(id.as_str())),
                Variant::Content(content) => ids.extend(content.as_uri().and_then(numeric_id)),
                Variant::String(text) => literals(text, &mut ids),
                Variant::Attributes(attributes) => {
                    for (_, item) in attributes.iter() {
                        if let Variant::String(text) = item {
                            literals(text, &mut ids);
                        }
                    }
                }
                _ => {}
            }
            for id in ids {
                if retained.is_none_or(|scope| scope.names(id)) {
                    scan.loose(id, r, tier())?;
                }
            }
        }
    }
    Ok((scan.scope, scan.needs_replay))
}

/// The ids a text writes out: `rbxassetid://N`, `...asset/?id=N`, and either one joined to a
/// number by `..`. A variable, a call or a bare number names nothing.
fn literals(text: &str, found: &mut BTreeSet<u64>) {
    let bytes = text.as_bytes();
    for (at, word) in text.match_indices("asset") {
        let (before, rest) = (&text[..at], &text[at + word.len()..]);
        let digits = if before.ends_with("rbx") {
            rest.strip_prefix("id://")
        } else if before.ends_with("roblox.com/") {
            rest.strip_prefix("/?id=").or_else(|| rest.strip_prefix("?id="))
        } else {
            None
        };
        let Some(digits) = digits else { continue };
        let from = bytes.len() - digits.len();
        if let Some(id) = number(bytes, from).or_else(|| number(bytes, joined(bytes, from)?)) {
            found.insert(id);
        }
    }
}

// The digits at `start`, when they are one whole positive id.
fn number(bytes: &[u8], start: usize) -> Option<u64> {
    let end = start + bytes[start..].iter().take_while(|b| b.is_ascii_digit()).count();
    if !(1..=19).contains(&(end - start)) || bytes.get(end).is_some_and(|&b| word(b)) {
        return None;
    }
    std::str::from_utf8(&bytes[start..end]).ok()?.parse().ok().filter(|&id| id > 0 && id <= i64::MAX as u64)
}

// Past `" .. ` and an opening quote: where a number joined to the prefix starts.
fn joined(bytes: &[u8], start: usize) -> Option<usize> {
    let quote = |at: usize| bytes.get(at).is_some_and(|&b| matches!(b, b'"' | b'\'' | b'`'));
    let blank = |at: usize| at + bytes[at..].iter().take_while(|b| b.is_ascii_whitespace()).count();
    if !quote(start) {
        return None;
    }
    let at = blank(start + 1);
    if bytes.get(at..at + 2) != Some(&b".."[..]) {
        return None;
    }
    let at = blank(at + 2);
    Some(at + usize::from(quote(at)))
}

fn word(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

struct Text<'a> {
    bytes: &'a [u8],
    at: usize,
}

impl<'a> Text<'a> {
    fn blank(&mut self) {
        while self.bytes.get(self.at).is_some_and(|b| b.is_ascii_whitespace()) {
            self.at += 1;
        }
    }

    fn eat(&mut self, token: u8) -> bool {
        self.blank();
        let found = self.bytes.get(self.at) == Some(&token);
        self.at += usize::from(found);
        found
    }

    fn name(&mut self) -> Option<&'a str> {
        self.blank();
        let start = self.at;
        while self.bytes.get(self.at).is_some_and(|&b| word(b)) {
            self.at += 1;
        }
        if self.at == start || self.bytes[start].is_ascii_digit() {
            return None;
        }
        std::str::from_utf8(&self.bytes[start..self.at]).ok()
    }

    // A plain quoted name. An escape or a line break ends the reading.
    fn quoted(&mut self) -> Option<&'a str> {
        self.blank();
        let quote = self.bytes.get(self.at).copied().filter(|&b| b == b'"' || b == b'\'')?;
        let start = self.at + 1;
        let length = self.bytes[start..].iter().position(|&b| b == quote || b == b'\\' || b == b'\n')?;
        if self.bytes[start + length] != quote {
            return None;
        }
        self.at = start + length + 1;
        std::str::from_utf8(&self.bytes[start..start + length]).ok()
    }

    // Nothing else on the line: the value read is the whole expression.
    fn ends(&mut self) -> bool {
        while self.bytes.get(self.at).is_some_and(|&b| matches!(b, b' ' | b'\t' | b'\r')) {
            self.at += 1;
        }
        match self.bytes.get(self.at).copied() {
            None | Some(b'\n' | b';') => true,
            Some(b'-') => self.bytes.get(self.at + 1) == Some(&b'-'),
            _ => false,
        }
    }
}

fn member(doc: &Doc, at: Ref, name: &str) -> Option<Ref> {
    if name == "Parent" {
        let parent = doc.parent_of(at);
        return doc.exists(parent).then_some(parent);
    }
    doc.find_child(at, name)
}

// script, game, workspace or a known local, then `.Name`, `["Name"]`, `.Parent`,
// `:WaitForChild("Name")`, `:FindFirstChild("Name")` and `game:GetService("Name")`.
fn chain<'a>(doc: &Doc, script: Ref, known: &HashMap<&'a str, Ref>, text: &mut Text<'a>) -> Option<Ref> {
    let mut at = match text.name()? {
        "script" => script,
        "game" => doc.root(),
        "workspace" => doc.service("Workspace")?,
        other => *known.get(other)?,
    };
    loop {
        let mark = text.at;
        if text.eat(b'.') {
            at = member(doc, at, text.name()?)?;
        } else if text.eat(b'[') {
            at = doc.find_child(at, text.quoted()?)?;
            if !text.eat(b']') {
                return None;
            }
        } else if text.eat(b':') {
            let method = text.name()?;
            if !text.eat(b'(') {
                return None;
            }
            let name = text.quoted()?;
            if text.eat(b',') {
                // The seconds WaitForChild may wait.
                text.blank();
                while text.bytes.get(text.at).is_some_and(|&b| b.is_ascii_digit() || b == b'.') {
                    text.at += 1;
                }
            }
            if !text.eat(b')') {
                return None;
            }
            at = match method {
                "GetService" if at == doc.root() => doc.find_child_of_class(at, name).or_else(|| doc.find_child(at, name))?,
                "WaitForChild" | "FindFirstChild" => doc.find_child(at, name)?,
                _ => return None,
            };
        } else {
            text.at = mark;
            return Some(at);
        }
    }
}

/// The modules a script requires by a path written in its text. A local bound to such a path
/// counts, in the order of the text. Nothing is evaluated, and no module is followed further.
fn requires(doc: &Doc, script: Ref, source: &str) -> Vec<Ref> {
    let bytes = source.as_bytes();
    let mut found = Vec::new();
    if bytes.len() > MAX_SOURCE {
        return found;
    }
    let Some(last) = source.rfind("require") else { return found };
    let mut known: HashMap<&str, Ref> = HashMap::new();
    for start in 0..=last {
        if !matches!(bytes[start], b'l' | b'r') || start > 0 && word(bytes[start - 1]) {
            continue;
        }
        let rest = &bytes[start..];
        if rest.starts_with(b"local") && rest.get(5).is_some_and(|b| b.is_ascii_whitespace()) {
            let mut text = Text { bytes, at: start + 5 };
            let Some(name) = text.name() else { continue };
            if !text.eat(b'=') {
                continue;
            }
            match chain(doc, script, &known, &mut text) {
                Some(target) if text.ends() && known.len() < 256 => {
                    known.insert(name, target);
                }
                // Bound to something else now.
                _ => {
                    known.remove(name);
                }
            }
        } else if rest.starts_with(b"require") {
            let mut text = Text { bytes, at: start + 7 };
            if !text.eat(b'(') {
                continue;
            }
            let Some(target) = chain(doc, script, &known, &mut text) else { continue };
            if text.eat(b')') && !found.contains(&target)
                && doc.class_of(target).is_some_and(|class| class.as_str() == "ModuleScript")
            {
                found.push(target);
                if found.len() == 64 {
                    break;
                }
            }
        }
    }
    found
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::{InstanceBuilder, WeakDom};

    fn empty() -> Doc {
        Doc::new(WeakDom::new(InstanceBuilder::new("DataModel")))
    }

    fn add(doc: &mut Doc, parent: Ref, class: &str, name: &str) -> Ref {
        doc.insert_builder(InstanceBuilder::new(class).with_name(name), parent)
    }

    fn with(doc: &mut Doc, parent: Ref, class: &str, name: &str, property: &str, value: &str) -> Ref {
        let builder = InstanceBuilder::new(class).with_name(name).with_property(property, Variant::String(value.into()));
        doc.insert_builder(builder, parent)
    }

    fn found(doc: &Doc, paths: &[&str], whole: bool, follow: bool) -> Result<Scope, String> {
        let paths: Vec<Vec<String>> = paths.iter().map(|path| segments(path).unwrap()).collect();
        scan(doc, &Wanted { paths: &paths, whole, follow, limit: 16384 })
    }

    fn read(text: &str) -> Vec<u64> {
        let mut ids = BTreeSet::new();
        literals(text, &mut ids);
        ids.into_iter().collect()
    }

    // A HUD of 25 images in properties and 7 more that only two modules name.
    fn screen() -> Doc {
        let mut doc = empty();
        let top = doc.root();
        let gui = add(&mut doc, top, "StarterGui", "StarterGui");
        let hud = add(&mut doc, gui, "ScreenGui", "Hud");
        for id in 101..=125 {
            with(&mut doc, hud, "ImageLabel", &format!("Icon{id}"), "Image", &format!("rbxassetid://{id}"));
        }
        with(&mut doc, hud, "LocalScript", "Client", "Source", concat!(
            "local ReplicatedStorage = game:GetService(\"ReplicatedStorage\")\n",
            "local UI = ReplicatedStorage:WaitForChild(\"UI\", 5)\n",
            "local Brand = require(UI.BrandAssets)\n",
            "local Images = require(script.Parent.Images)\n",
            "local Missing = require(UI.Missing)\n",
        ));
        with(&mut doc, hud, "ModuleScript", "Images", "Source",
            "return { Timer = \"rbxassetid://201\", Log = 'rbxassetid://202', Event = \"rbxassetid://\" .. 203 }");
        let shared = add(&mut doc, top, "ReplicatedStorage", "ReplicatedStorage");
        let ui = add(&mut doc, shared, "Folder", "UI");
        with(&mut doc, ui, "ModuleScript", "BrandAssets", "Source", concat!(
            "local More = require(script.Parent.Deeper)\n",
            "return { Hero = \"rbxassetid://204\", Alert = \"http://www.roblox.com/asset/?id=205\",\n",
            "  Seal = \"rbxassetid://\" .. \"206\", Item = \"rbxassetid://207\" }",
        ));
        with(&mut doc, ui, "ModuleScript", "Deeper", "Source", "return \"rbxassetid://301\"");
        with(&mut doc, ui, "ModuleScript", "Unused", "Source", "return \"rbxassetid://302\"");
        let storage = add(&mut doc, top, "ServerStorage", "ServerStorage");
        with(&mut doc, storage, "MeshPart", "Map", "MeshId", "rbxassetid://401");
        with(&mut doc, storage, "Sound", "Theme", "SoundId", "rbxassetid://402");
        doc
    }

    #[test]
    fn paths_split_at_one_separator_and_refuse_what_python_refuses() {
        assert_eq!(segments("StarterGui/Hud v1").unwrap(), ["StarterGui", "Hud v1"]);
        assert_eq!(segments("ReplicatedStorage.UI").unwrap(), ["ReplicatedStorage", "UI"]);
        assert_eq!(segments("Workspace").unwrap(), ["Workspace"]);
        let long = "a".repeat(513);
        for bad in ["A.B/C", "A\\B", "A\nB", "A\u{7f}", long.as_str()] {
            assert_eq!(segments(bad), Err(SHAPE), "{bad:?}");
        }
        for bad in ["", "A..B", "/A", "A/", "A/ B", "A /B", "."] {
            assert_eq!(segments(bad), Err(SEGMENTS), "{bad:?}");
        }
        assert!(segments(&"é".repeat(256)).is_ok());
        assert_eq!(segments(&"é".repeat(257)), Err(SHAPE));
        let many: Vec<String> = (0..129).map(|n| format!("A{n}")).collect();
        for bad in [serde_json::json!([]), serde_json::json!("A"), serde_json::json!(null), serde_json::json!(many)] {
            assert_eq!(paths(&bad), Err(PATHS));
        }
        assert_eq!(paths(&serde_json::json!([1])), Err(SHAPE));
        assert_eq!(paths(&serde_json::json!(["A/B", "A.B"])), Err(SEGMENTS));
        assert_eq!(paths(&serde_json::json!(["A/B", "A"])).unwrap().len(), 2);
    }

    #[test]
    fn only_written_ids_are_read_from_text() {
        assert_eq!(read("Image = \"rbxassetid://12\""), [12]);
        assert_eq!(read("a = 'rbxassetid://13' b = `rbxassetid://14`"), [13, 14]);
        assert_eq!(read("\"rbxassetid://\" .. 15, \"rbxassetid://\"..\"16\", 'rbxassetid://'  ..  '17'"), [15, 16, 17]);
        assert_eq!(read("https://www.roblox.com/asset/?id=18 http://roblox.com/asset?id=19"), [18, 19]);
        assert_eq!(read("\"http://www.roblox.com/asset/?id=\" .. 20"), [20]);
        assert_eq!(read("asset \u{e9}rbxassetid://5 roblox.com/asset?id=4 rbxassetid://5 asset?id=3"), [4, 5]);
        assert_eq!(read(&format!("rbxassetid://{}", i64::MAX)), [i64::MAX as u64]);
        let beyond = format!("rbxassetid://{}", i64::MAX as u64 + 1);
        for nothing in [
            "\"rbxassetid://\" .. id", "\"rbxassetid://\" .. tostring(21)", "Icon = 22", "rbxassetid://%d",
            "rbxassetid://23abc", "rbxassetid://0", "\"rbxassetid://\" ... 24", "rbxassetid:// 25",
            "rbxassetid://99999999999999999999", "\"rbxassetid://\" + 26", "rbxthumb://type=Asset&id=27",
            beyond.as_str(), "rbxassetid://", "\"rbxassetid://\" ..",
        ] {
            assert_eq!(read(nothing), [0u64; 0], "{nothing}");
        }
    }

    #[test]
    fn a_screen_of_32_icons_is_chosen_with_the_7_only_its_modules_name() {
        let doc = screen();
        let scope = found(&doc, &["StarterGui/Hud"], false, true).unwrap();
        let icons: Vec<u64> = scope.tiers.iter().filter(|entry| *entry.1 == Tier::Paths).map(|entry| *entry.0).collect();
        assert_eq!(icons, (101..=125).chain(201..=207).collect::<Vec<u64>>());
        assert_eq!(scope.loose, (201..=207).collect::<BTreeSet<u64>>());
        assert_eq!(scope.chosen, Chosen { instances: 28, scripts: 3, followed: 1 });
        // The place's own static assets stay in the scope, lazy. ServerStorage is not chosen.
        assert_eq!(scope.assets.len(), 27);
        assert_eq!((scope.tier(401), scope.tier(402), scope.names(401)), (Tier::Lazy, Tier::Lazy, true));
        // A module is followed one level, and an unrequired one is not read.
        assert!(!scope.names(301) && !scope.names(302));
        assert_eq!(scope.named[&101], "StarterGui.Hud.Icon101");
        assert_eq!(scope.named[&204], "ReplicatedStorage.UI.BrandAssets");

        let plain = found(&doc, &["StarterGui/Hud"], false, false).unwrap();
        assert_eq!(plain.loose, (201..=203).collect::<BTreeSet<u64>>());
        assert_eq!(plain.chosen.followed, 0);
        // Without paths the scope is the static one of 1.4.0, with the interface ranked first.
        let fixed = found(&doc, &[], false, false).unwrap();
        assert!(fixed.loose.is_empty() && fixed.assets.len() == 27 && fixed.chosen == Chosen::default());
        assert!((101..=125).all(|id| fixed.tier(id) == Tier::Visible));
        // The whole place adds what any script writes, lazy unless chosen.
        let whole = found(&doc, &["StarterGui/Hud"], true, false).unwrap();
        assert_eq!(whole.loose, (201..=207).chain(301..=302).collect::<BTreeSet<u64>>());
        assert_eq!((whole.tier(201), whole.tier(204), whole.tier(302)), (Tier::Paths, Tier::Lazy, Tier::Lazy));
        // Without a path, what a script of the interface writes is ranked with the interface.
        let open = found(&doc, &[], true, false).unwrap();
        assert_eq!((open.tier(201), open.tier(204), open.chosen == Chosen::default()), (Tier::Visible, Tier::Lazy, true));
    }

    #[test]
    fn requires_follow_written_paths_and_nothing_evaluated() {
        let mut doc = empty();
        let top = doc.root();
        let shared = add(&mut doc, top, "ReplicatedStorage", "ReplicatedStorage");
        let ui = add(&mut doc, shared, "Folder", "UI");
        let names = ["A", "B", "C", "D", "E", "My Module", "F"];
        let modules: Vec<Ref> = names.iter().map(|name| add(&mut doc, ui, "ModuleScript", name)).collect();
        let folder = add(&mut doc, ui, "Folder", "NotCode");
        let script = add(&mut doc, ui, "LocalScript", "Client");
        let text = concat!(
            "local RS = game:GetService('ReplicatedStorage')\n",
            "local UI = RS.UI -- the folder\n",
            "local a = require(UI.A)\n",
            "local b = require(script.Parent.B)\n",
            "local c = require(game.ReplicatedStorage:WaitForChild(\"UI\"):FindFirstChild(\"C\"))\n",
            "local d = require( UI[\"My Module\"] )\n",
            "local e = require(game\n    :GetService(\"ReplicatedStorage\").UI.D)\n",
            "local again = require(UI.A)\n",
            "local name = \"E\"\n",
            "local f = require(UI[name])\n",
            "local g = require(UI:FindFirstChild(name))\n",
            "local h = require(UI.NotCode)\n",
            "local i = require(UI.Gone)\n",
            "local j = require(12345)\n",
            "local UI = other.Place\n",
            "local k = require(UI.F)\n",
            "local Two = RS.UI .. \"x\"\n",
            "local l = require(Two.F)\n",
            "prequire(script.Parent.E)\n",
        );
        let reached = requires(&doc, script, text);
        assert_eq!(reached, [modules[0], modules[1], modules[2], modules[5], modules[3]]);
        assert!(!reached.contains(&folder));
        assert!(requires(&doc, script, &"-".repeat(MAX_SOURCE + 1)).is_empty());
        assert!(requires(&doc, script, "require(script.Parent.Parent.Parent.Parent.A)").is_empty());
    }

    #[test]
    fn require_search_keeps_the_first_64_distinct_modules() {
        let mut doc = empty();
        let top = doc.root();
        let script = add(&mut doc, top, "LocalScript", "Client");
        let mut text = String::new();
        let mut modules = Vec::new();
        for i in 0..65 {
            modules.push(add(&mut doc, top, "ModuleScript", &format!("M{i}")));
            text.push_str(&format!("require(script.Parent.M{i})\nrequire(script.Parent.M{i})\n"));
        }
        assert_eq!(requires(&doc, script, &text).as_slice(), &modules[..64]);
        assert!(requires(&doc, script, "local m = script.Parent.M0").is_empty());
    }

    #[test]
    fn failure_names_hide_credentials_before_truncating() {
        let mut doc = empty();
        let top = doc.root();
        for name in ["Hud.Password".to_string(), "api.key".to_string(), format!("{}7", "a".repeat(MAX_WHERE))] {
            let r = add(&mut doc, top, "Folder", &name);
            assert_eq!(place(&doc, r), "redacted");
        }
    }

    #[test]
    fn text_order_redaction_and_later_types_survive_a_live_limit() {
        let mut doc = empty();
        let top = doc.root();
        let script = with(&mut doc, top, "ModuleScript", "ApiKey", "Source", concat!(
            "return {'rbxassetid://8', 'http://www.roblox.com/asset/?id=' .. 7, ",
            "'https://www.roblox.com/asset?id=2', 'rbxassetid://7'}",
        ));
        let sound = with(&mut doc, script, "Sound", "First", "SoundId", "rbxassetid://2");
        with(&mut doc, sound, "ImageButton", "Second", "Image", "rbxassetid://2");
        let scope = live(&doc, &Wanted { paths: &[], whole: true, follow: false, limit: 2 }).unwrap();
        assert!(scope.limited);
        assert_eq!(scope.ids().collect::<Vec<_>>(), [2, 7]);
        assert_eq!(scope.assets[&2], Kind::Sound);
        assert!(scope.conflicts.contains(&2));
        assert_eq!(scope.tier(2), Tier::Visible);
        assert_eq!(scope.named[&2], "redacted");
        assert_eq!(scope.named[&7], "redacted");
        let origins = locate(&doc, BTreeSet::from([2, 7, 8]));
        assert_eq!(origins, BTreeMap::from([(2, "redacted".to_string())]));
    }

    #[test]
    fn repeated_assets_keep_their_first_name_but_can_gain_priority_or_conflict() {
        let mut doc = empty();
        let top = doc.root();
        let first = with(&mut doc, top, "Decal", "First", "Texture", "rbxassetid://1");
        with(&mut doc, first, "Decal", "Second", "Texture", "rbxassetid://1");
        with(&mut doc, first, "Sound", "Other", "SoundId", "rbxassetid://2");
        with(&mut doc, first, "ImageLabel", "Hud", "Image", "rbxassetid://1");
        with(&mut doc, first, "ImageLabel", "Focus", "Image", "rbxassetid://1");
        with(&mut doc, first, "Sound", "Conflict", "SoundId", "rbxassetid://1");
        let paths = [vec!["First".into(), "Focus".into()]];
        let scope = live(&doc, &Wanted { paths: &paths, whole: false, follow: false, limit: 1 }).unwrap();
        assert!(scope.limited);
        assert_eq!(scope.ids().collect::<Vec<_>>(), [1]);
        assert_eq!(scope.named[&1], "First");
        assert_eq!(scope.tier(1), Tier::Paths);
        assert!(scope.conflicts.contains(&1));
    }

    #[test]
    fn a_promoted_id_keeps_the_type_that_was_over_the_limit() {
        let mut doc = empty();
        let top = doc.root();
        let first = with(&mut doc, top, "Sound", "First", "SoundId", "rbxassetid://1");
        let other = with(&mut doc, first, "Sound", "Other", "SoundId", "rbxassetid://2");
        with(&mut doc, other, "ImageLabel", "Shown", "Image", "rbxassetid://2");
        let scope = live(&doc, &Wanted { paths: &[], whole: false, follow: false, limit: 1 }).unwrap();
        assert!(scope.limited);
        assert_eq!(scope.ids().collect::<Vec<_>>(), [2]);
        assert_eq!(scope.tier(2), Tier::Visible);
        assert_eq!(scope.named[&2], "First.Other");
        assert_eq!(scope.assets[&2], Kind::Sound);
        assert!(scope.conflicts.contains(&2));
    }

    #[test]
    fn live_overflow_keeps_paths_then_visible_and_seed_still_fails_closed() {
        let mut doc = empty();
        let top = doc.root();
        with(&mut doc, top, "Sound", "Sound", "SoundId", "rbxassetid://1");
        with(&mut doc, top, "ImageLabel", "Hud", "Image", "rbxassetid://2");
        with(&mut doc, top, "MeshPart", "Focus", "MeshId", "rbxassetid://3");
        let paths = [vec!["Focus".into()]];
        let mut wanted = Wanted { paths: &paths, whole: false, follow: false, limit: 2 };
        assert!(scan(&doc, &wanted).is_err());
        let scope = live(&doc, &wanted).unwrap();
        assert!(scope.limited);
        assert_eq!(scope.ids().collect::<Vec<_>>(), [2, 3]);
        wanted.limit = 1;
        assert_eq!(live(&doc, &wanted).unwrap().ids().collect::<Vec<_>>(), [3]);
    }

    #[test]
    fn metadata_and_video_never_spend_the_scene_budget_even_under_chosen_paths() {
        let mut doc = empty();
        let top = doc.root();
        let folder = add(&mut doc, top, "Folder", "Chosen");
        for (class, key, id) in [("PackageLink", "PackageId", 1), ("Script", "LinkedSource", 2),
                                 ("VideoFrame", "Video", 3), ("ImageLabel", "Image", 4)] {
            with(&mut doc, folder, class, class, key, &format!("rbxassetid://{id}"));
        }
        let scope = scan(&doc, &Wanted {
            paths: &[vec!["Chosen".into()]], whole: true, follow: false, limit: 1,
        }).unwrap();
        assert_eq!(scope.ids().collect::<Vec<_>>(), [4]);
        assert_eq!(scope.assets[&4], Kind::Texture);
    }

    #[test]
    fn reflected_content_covers_legacy_ids_faces_and_materials() {
        let mut doc = empty();
        let top = doc.root();
        for (class, property, id) in [
            ("UnionOperation", "AssetId", 1), ("Shirt", "ShirtTemplate", 2),
            ("Pants", "PantsTemplate", 3), ("ShirtGraphic", "Graphic", 4),
            ("FileMesh", "MeshId", 5), ("FileMesh", "TextureId", 6),
            ("ImageButton", "HoverImage", 7), ("ScrollingFrame", "TopImage", 8),
        ] {
            with(&mut doc, top, class, class, property, &format!("rbxassetid://{id}"));
        }
        doc.insert_builder(InstanceBuilder::new("CharacterMesh")
            .with_property("MeshId", Variant::Int64(9))
            .with_property("BaseTextureId", Variant::Int64(10))
            .with_property("OverlayTextureId", Variant::Int64(11)), top);
        let mut font = rbx_types::Font::regular("rbxassetid://12");
        font.cached_face_id = Some("rbxassetid://13".into());
        doc.insert_builder(InstanceBuilder::new("TextLabel").with_property("FontFace", Variant::Font(font)), top);
        doc.insert_builder(InstanceBuilder::new("IntValue").with_property("Value", Variant::Int64(14)), top);
        let (material, pack) = kiu_render::material::TEXTURE_PACKS[0];
        doc.insert_builder(InstanceBuilder::new("Part").with_name("Floor")
            .with_property("Material", Variant::Enum(rbx_types::Enum::from_u32(material))), top);
        let scope = found(&doc, &[], false, false).unwrap();
        assert_eq!(scope.assets[&1], Kind::Union);
        for id in [2, 3, 4, 6, 7, 8, 10, 11] {
            assert_eq!(scope.assets[&id], Kind::Texture);
        }
        assert_eq!((scope.assets[&5], scope.assets[&9]), (Kind::Mesh, Kind::Mesh));
        assert_eq!((scope.assets[&12], scope.assets[&13]), (Kind::FontFamily, Kind::FontFace));
        assert_eq!((scope.assets[&pack], scope.named[&pack].as_str()), (Kind::TexturePack, "Floor"));
        assert!(!scope.names(14));
        with(&mut doc, top, "ImageLabel", "Bad", "Image", "rbxassetid://15?extra");
        with(&mut doc, top, "StringValue", "Loose", "Value", "rbxassetid://16?extra");
        let scope = found(&doc, &[], true, false).unwrap();
        assert!(!scope.names(15));
        assert!(scope.loose.contains(&16));
    }

    #[test]
    fn attributes_and_untyped_properties_count_only_where_text_is_read() {
        let mut doc = empty();
        let top = doc.root();
        let gui = add(&mut doc, top, "StarterGui", "StarterGui");
        let mut attributes = rbx_types::Attributes::new();
        attributes.insert("Icon".into(), Variant::String("rbxassetid://11".into()));
        attributes.insert("Count".into(), Variant::Float64(12.0));
        let frame = doc.insert_builder(InstanceBuilder::new("Frame").with_name("Card")
            .with_property("Attributes", Variant::Attributes(attributes)), gui);
        with(&mut doc, frame, "StringValue", "Art", "Value", "rbxassetid://13");
        with(&mut doc, frame, "Sound", "Click", "SoundId", "rbxassetid://14");
        let shared = add(&mut doc, top, "ReplicatedStorage", "ReplicatedStorage");
        with(&mut doc, shared, "ImageLabel", "Template", "Image", "rbxassetid://15");
        with(&mut doc, shared, "StringValue", "Other", "Value", "rbxassetid://16");
        // Text names the same id a property types: the property wins.
        with(&mut doc, shared, "StringValue", "Same", "Value", "rbxassetid://14");

        let fixed = found(&doc, &[], false, false).unwrap();
        assert_eq!(fixed.ids().collect::<Vec<_>>(), [14, 15]);
        assert_eq!((fixed.tier(14), fixed.tier(15)), (Tier::Visible, Tier::Visible));
        let card = found(&doc, &["StarterGui.Card"], false, false).unwrap();
        assert_eq!(card.loose, BTreeSet::from([11, 13]));
        assert_eq!((card.tier(11), card.tier(14), card.tier(15)), (Tier::Paths, Tier::Paths, Tier::Visible));
        let whole = found(&doc, &[], true, false).unwrap();
        assert_eq!(whole.loose, BTreeSet::from([11, 13, 16]));
        assert_eq!(whole.assets.len(), 2);
        assert_eq!(whole.tier(16), Tier::Lazy);
    }

    #[test]
    fn missing_paths_shared_names_and_the_limit_are_explicit() {
        let mut doc = empty();
        let top = doc.root();
        let gui = add(&mut doc, top, "StarterGui", "StarterGui");
        for id in [1, 2] {
            let twin = add(&mut doc, gui, "Frame", "Twin");
            with(&mut doc, twin, "ImageLabel", "Icon", "Image", &format!("rbxassetid://{id}"));
            with(&mut doc, twin, "ModuleScript", "Art\nwork", "Source", &format!("return 'rbxassetid://{}'", id + 10));
        }
        assert_eq!(found(&doc, &["PlayerGui/Hud"], false, false).unwrap_err(), "asset_paths: the saved place has no instance PlayerGui.Hud");
        assert!(found(&doc, &["StarterGui/Twin/Gone"], false, false).is_err());
        let both = found(&doc, &["game/StarterGui/Twin"], false, false).unwrap();
        assert_eq!(both.ids().collect::<Vec<_>>(), [1, 2, 11, 12]);
        assert_eq!(both.chosen.instances, 6);
        assert_eq!(both.named[&11], "StarterGui.Twin.Art?work");
        // A nested path adds nothing twice.
        assert_eq!(found(&doc, &["StarterGui", "StarterGui/Twin"], false, false).unwrap().chosen.instances, 7);
        let paths = [segments("StarterGui").unwrap()];
        let bounded = |limit| scan(&doc, &Wanted { paths: &paths, whole: false, follow: false, limit });
        assert_eq!(bounded(4).unwrap().len(), 4);
        assert_eq!(bounded(3).unwrap_err(), "asset_auth: saved place exceeds asset_limit of 3 distinct static assets");
        // The same list every time it is read.
        assert_eq!(bounded(4).unwrap(), bounded(4).unwrap());
    }
}
