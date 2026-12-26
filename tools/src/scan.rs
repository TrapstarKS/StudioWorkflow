//! One pass over the file for the questions a tree or a name search cannot answer.
use super::tree::{Id, Tree};
use super::{COMPUTED, below, bounded, children_of, descriptor, get_str, name_matches, path_of, render, resolve, target, text_of};
use rbx_dom_weak::types::{Variant, VariantType};
use rbx_dom_weak::Ustr;
use rbx_reflection::{DataType, PropertyDescriptor, PropertyKind, PropertySerialization};
use regex::Regex;
use serde_json::{Map, Value, json};
use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap};

const DEFAULT_LIMIT: usize = 50;
const MAX_LIMIT: usize = 1000;
const DEFAULT_CONTEXT: usize = 60;
const MAX_CONTEXT: usize = 500;
const MAX_PATTERN_BYTES: usize = 1000;
// longer texts, and every Source, are answered by excerpts
const SHORT_TEXT: usize = 200;
const MAX_EXCERPTS: usize = 5;
// a pattern without properties leaves these out, and the answer says so
const NOT_READ: [&str; 5] = ["Attributes", "Name", "Source", "SourceAssetId", "Tags"];
const TEXTS: [VariantType; 5] =
    [VariantType::String, VariantType::ContentId, VariantType::Content, VariantType::Int64, VariantType::Font];
// the MCP server cuts a reply at 60,000 characters
const MAX_ROWS_BYTES: usize = 40_000;

#[derive(Clone, Copy, PartialEq)]
enum Group {
    Value,
    Match,
    Class,
    Property,
    Parent,
}

const GROUPS: [(&str, Group); 5] = [
    ("value", Group::Value),
    ("match", Group::Match),
    ("class", Group::Class),
    ("property", Group::Property),
    ("parent", Group::Parent),
];

pub(super) struct Options {
    pattern: Option<Regex>,
    group: Option<(&'static str, Group)>,
    limit: usize,
    context: usize,
}

impl Options {
    pub(super) fn parse(request: &Value) -> Result<Self, String> {
        if get_str(request, "path").is_some() {
            return Err("scan takes under, not path".into());
        }
        let names = match request.get("properties") {
            None => 0,
            Some(list) => list.as_array().filter(|list| list.iter().all(|v| v.as_str().is_some_and(|s| !s.is_empty())))
                .ok_or("properties must be an array of names")?.len(),
        };
        let pattern = match request.get("pattern") {
            None => None,
            Some(text) => {
                let text = text.as_str().filter(|t| !t.is_empty() && t.len() <= MAX_PATTERN_BYTES)
                    .ok_or_else(|| format!("pattern must be a regular expression of 1 to {MAX_PATTERN_BYTES} bytes"))?;
                Some(Regex::new(text).map_err(|e| {
                    format!("pattern is not valid, and look-around and back-references are not supported: {e}")
                })?)
            }
        };
        let group = match request.get("group_by") {
            None => None,
            Some(name) => Some(*GROUPS.iter().find(|(known, _)| name == known)
                .ok_or("group_by must be value, match, class, property or parent")?),
        };
        match group {
            Some((_, Group::Match)) if pattern.is_none() => return Err("group_by=match needs pattern".into()),
            Some((name, Group::Value | Group::Property)) if pattern.is_none() && names == 0 => {
                return Err(format!("group_by={name} needs properties or pattern"));
            }
            _ => {}
        }
        Ok(Self {
            pattern,
            group,
            limit: bounded(request, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT)?,
            context: bounded(request, "context", DEFAULT_CONTEXT, 0, MAX_CONTEXT)?,
        })
    }
}

/// Where a class keeps what was asked under one name.
enum Column<'a> {
    Name,
    ClassName,
    Attribute(&'a str),
    Stored(Vec<StoredName<'a>>),
}

struct StoredName<'a> {
    name: &'a str,
    key: Option<Ustr>,
    kind: Option<&'static str>,
}

struct Hit<'a> {
    property: &'a str,
    text: Cow<'a, str>,
    json: bool,
}

struct Tally<'a> {
    count: usize,
    first: Id,
    properties: BTreeSet<&'a str>,
}

fn is_a(class: &str, wanted: &str) -> bool {
    let database = rbx_reflection_database::get_bundled();
    class == wanted || database.classes.get(class)
        .is_some_and(|found| database.superclasses_iter(found).any(|above| above.name == wanted))
}

fn column<'a>(class: &str, asked: &'a str, shape: Option<&[&'a str]>) -> Column<'a> {
    match asked {
        "Name" => return Column::Name,
        "ClassName" => return Column::ClassName,
        _ => {}
    }
    if let Some(name) = asked.strip_prefix("Attributes.") {
        return Column::Attribute(name);
    }
    fn stored_by(known: &'static PropertyDescriptor<'static>, names: &mut Vec<&'static str>) {
        match &known.kind {
            PropertyKind::Alias { alias_for } => names.push(alias_for),
            PropertyKind::Canonical { serialization: PropertySerialization::SerializesAs(name) } => names.push(name),
            PropertyKind::Canonical { serialization: PropertySerialization::Migrate(to) } => {
                names.extend_from_slice(to.new_property_names());
            }
            _ => names.push(known.name),
        }
    }
    let mut known = Vec::new();
    if let Some(exact) = descriptor(class, asked) {
        stored_by(exact, &mut known);
    } else {
        // MeshPart.TextureID, FileMesh.TextureId
        let database = rbx_reflection_database::get_bundled();
        for class in database.classes.get(class).into_iter().flat_map(|found| database.superclasses_iter(found)) {
            for (name, other) in &class.properties {
                if name.eq_ignore_ascii_case(asked) {
                    known.push(*name);
                    stored_by(other, &mut known);
                }
            }
        }
        known.sort_unstable();
    }
    known.extend(COMPUTED.iter().filter(|(name, _)| *name == asked).map(|(_, from)| *from));
    let mut names = vec![asked.to_string()];
    names.extend(known.into_iter().map(str::to_string));
    // a content property newer than the database: as MeshId, kept as MeshContent
    let short = asked.strip_suffix("Id").or(asked.strip_suffix("ID")).unwrap_or(asked);
    names.extend([short, asked].map(|name| format!("{name}Content")).into_iter().filter(|name| descriptor(class, name).is_none()));
    let mut stored: Vec<StoredName> = Vec::new();
    for name in names {
        // Interned names survive every request in --serve. Borrow binary column names directly.
        let (name, key) = if let Some(shape) = shape {
            let Some(&stored) = shape.iter().find(|&&candidate| candidate == name.as_str()) else { continue };
            (stored, None)
        } else {
            let Some(key) = Ustr::from_existing(&name) else { continue };
            (key.as_str(), Some(key))
        };
        if stored.iter().all(|seen| seen.name != name) {
            let kind = match descriptor(class, name).map(|found| &found.data_type) {
                Some(DataType::Enum(kind)) => Some(*kind),
                _ => None,
            };
            stored.push(StoredName { name, key, kind });
        }
    }
    Column::Stored(stored)
}

fn text<'a>(value: &'a Variant, kind: Option<&str>, target: &dyn Fn(bool) -> Value) -> (Cow<'a, str>, bool) {
    match value {
        Variant::Bool(v) => return (Cow::Borrowed(if *v { "true" } else { "false" }), true),
        Variant::Int32(v) => return (Cow::Owned(v.to_string()), true),
        Variant::Int64(v) => return (Cow::Owned(v.to_string()), true),
        _ => {}
    }
    if let Some(text) = text_of(value) {
        return (Cow::Borrowed(text), false);
    }
    match render(value, kind, target) {
        Value::String(text) => (Cow::Owned(text), false),
        other => (Cow::Owned(other.to_string()), true),
    }
}

fn attribute(value: &Variant) -> (Cow<'_, str>, bool) {
    // attributes keep their strings as bytes
    if let Variant::BinaryString(bytes) = value
        && let Ok(text) = std::str::from_utf8(bytes.as_ref())
    {
        return (Cow::Borrowed(text), false);
    }
    text(value, None, &|_| Value::Null)
}

struct Reader<'a> {
    tree: &'a dyn Tree,
    asked: Vec<&'a str>,
    found: Vec<bool>,
    stored_as: Vec<BTreeSet<&'a str>>,
}

impl<'a> Reader<'a> {
    fn columns(&self, id: Id, class: &str, shape: Option<usize>) -> Vec<(usize, Column<'a>)> {
        // All possible names, including a migration that may fail for this particular row.
        let stored = shape.map(|_| self.tree.names(id));
        self.asked.iter().enumerate().filter_map(|(index, &asked)| {
            let column = column(class, asked, stored.as_deref());
            match &column {
                Column::Attribute(_) if stored.as_ref().is_some_and(|names| !names.contains(&"Attributes")) => return None,
                Column::Stored(keys) if keys.is_empty() => return None,
                _ => {}
            }
            Some((index, column))
        }).collect()
    }

    fn read(&mut self, id: Id, columns: &[(usize, Column<'a>)], need_text: bool, hits: &mut Vec<Hit<'a>>) {
        // Attributes and Attributes.<name> can share one decoded map, or one miss.
        let mut attributes: Option<Option<Cow<'a, Variant>>> = None;
        let tree = self.tree;
        for &(index, ref column) in columns {
            let asked = self.asked[index];
            match column {
                Column::Name => hits.push(Hit { property: asked, text: Cow::Borrowed(self.tree.name(id)), json: false }),
                Column::ClassName => {
                    hits.push(Hit { property: asked, text: Cow::Borrowed(self.tree.class(id)), json: false });
                }
                Column::Attribute(name) => {
                    let saved = attributes.get_or_insert_with(|| tree.read(id, "Attributes"));
                    let Some(Variant::Attributes(all)) = saved.as_deref() else { continue };
                    let Some(value) = all.get(*name) else { continue };
                    if need_text {
                        let (text, json) = attribute(value);
                        hits.push(Hit { property: asked, text: Cow::Owned(text.into_owned()), json });
                    } else {
                        hits.push(Hit { property: asked, text: Cow::Borrowed(""), json: false });
                    }
                }
                Column::Stored(names) => {
                    let Some((name, kind, mut value)) = names.iter().find_map(|stored| {
                        let read = || match stored.key {
                            Some(key) => tree.read_key(id, key),
                            None => tree.read(id, stored.name),
                        };
                        let value = if stored.name == "Attributes" {
                            attributes.get_or_insert_with(read).take()
                        } else {
                            read()
                        };
                        Some((stored.name, stored.kind, value?))
                    }) else { continue };
                    if name != asked {
                        self.stored_as[index].insert(name);
                    }
                    // two asked names can lead to one stored property
                    if !hits.iter().any(|hit| hit.property == name) {
                        self.stored(id, name, &mut value, kind, need_text, hits);
                    }
                    if name == "Attributes" {
                        // A malformed map can also be an expensive binary fallback.
                        attributes = Some(Some(value));
                    }
                }
            }
            self.found[index] = true;
        }
    }

    fn stored(&self, id: Id, property: &'a str, value: &mut Cow<'a, Variant>, kind: Option<&str>, need_text: bool, hits: &mut Vec<Hit<'a>>) {
        let mut add = |text, json| hits.push(Hit { property, text, json });
        match value.as_ref() {
            Variant::Attributes(all) => for (key, item) in all.iter() {
                add(if need_text { Cow::Owned(format!("{key}={}", attribute(item).0)) } else { Cow::Borrowed("") }, false);
            },
            Variant::Tags(tags) => for tag in tags.iter() {
                add(if need_text { Cow::Owned(tag.to_string()) } else { Cow::Borrowed("") }, false);
            },
            // A reference can still report a decoding fault when it is followed.
            other if !need_text && (!matches!(other, Variant::Ref(_) | Variant::Content(_)) || text_of(other).is_some()) => {
                add(Cow::Borrowed(""), false);
            }
            _ => {
                let target = |known| target(self.tree, id, property, known);
                let (text, json) = match value {
                    Cow::Borrowed(value) => text(*value, kind, &target),
                    Cow::Owned(Variant::String(s)) => (Cow::Owned(std::mem::take(s)), false),
                    Cow::Owned(value) => {
                        let (text, json) = text(value, kind, &target);
                        (Cow::Owned(text.into_owned()), json)
                    }
                };
                add(text, json);
            }
        }
    }
}

/// The names that every_text reads, for all the instances of one shape.
fn text_names(tree: &dyn Tree, id: Id) -> Vec<&str> {
    let mut names = tree.names_of_types(id, &TEXTS);
    names.retain(|name| !NOT_READ.contains(name));
    names.sort_unstable();
    names
}

// without properties: every text but NOT_READ, and what else names an asset, as FontFace and HumanoidDescription.Shirt do
fn every_text<'a>(tree: &'a dyn Tree, id: Id, names: &[&'a str], hits: &mut Vec<Hit<'a>>) {
    hits.extend(names.iter().filter_map(|property| {
        let (text, json) = match tree.read(id, property)? {
            Cow::Borrowed(Variant::Int64(number)) if *number > 0 => (Cow::Owned(number.to_string()), true),
            Cow::Owned(Variant::Int64(number)) if number > 0 => (Cow::Owned(number.to_string()), true),
            Cow::Borrowed(Variant::Font(font)) => (Cow::Borrowed(font.family.as_str()), false),
            Cow::Owned(Variant::Font(font)) => (Cow::Owned(font.family), false),
            Cow::Owned(Variant::String(text)) => (Cow::Owned(text), false),
            Cow::Borrowed(value) => (Cow::Borrowed(text_of(value)?), false),
            Cow::Owned(value) => (Cow::Owned(text_of(&value)?.to_string()), false),
        };
        Some(Hit { property, text, json })
    }));
}

fn clip(text: &str, characters: usize) -> &str {
    if text.len() <= characters {
        return text;
    }
    text.char_indices().nth(characters).map_or(text, |(end, _)| &text[..end])
}

fn excerpts(text: &str, pattern: &Regex, context: usize) -> Option<Value> {
    let (mut shown, mut hits, mut end) = (Vec::new(), 0usize, 0usize);
    let (mut line, mut counted) = (1usize, 0usize);
    for found in pattern.find_iter(text) {
        hits += 1;
        if shown.len() == MAX_EXCERPTS || found.start() < end {
            continue;
        }
        line += text[counted..found.start()].matches('\n').count();
        counted = found.start();
        let before = text[..found.start()].char_indices().rev().take(context).last().map_or(found.start(), |(at, _)| at);
        let from = before.max(end);
        let hit = clip(found.as_str(), SHORT_TEXT).len();
        end = found.start() + hit + clip(&text[found.start() + hit..], context).len();
        shown.push(json!({"line": line, "text": &text[from..end]}));
    }
    if hits == 0 {
        return None;
    }
    let mut result = json!({"chars": text.chars().count(), "hits": hits});
    result["excerpts"] = Value::Array(shown);
    Some(result)
}

fn shown(hit: &Hit, options: &Options) -> Option<Value> {
    if let Some(pattern) = &options.pattern {
        if !hit.json && (hit.property == "Source" || clip(&hit.text, SHORT_TEXT).len() < hit.text.len()) {
            return excerpts(&hit.text, pattern, options.context);
        }
        if !pattern.is_match(&hit.text) {
            return None;
        }
    }
    if hit.json {
        return Some(serde_json::from_str(&hit.text).unwrap_or(Value::Null));
    }
    let short = clip(&hit.text, SHORT_TEXT);
    Some(if short.len() < hit.text.len() {
        json!({"chars": hit.text.chars().count(), "text": short})
    } else {
        json!(short)
    })
}

#[derive(Default)]
struct Page {
    rows: Vec<Value>,
    bytes: usize,
}

impl Page {
    fn full(&self, limit: usize) -> bool {
        self.rows.len() >= limit || self.bytes >= MAX_ROWS_BYTES
    }

    fn push(&mut self, row: Value) {
        self.bytes += super::attributes::json_bytes(&row);
        // Always one row, whatever its size.
        if self.bytes <= MAX_ROWS_BYTES || self.rows.is_empty() {
            self.rows.push(row);
        }
    }
}

fn count_matches<'a>(pattern: &Regex, hits: &[Hit<'a>], mut add: impl FnMut(&str, Option<&'a str>)) -> bool {
    let mut matched = false;
    for hit in hits {
        if pattern.captures_len() == 1 {
            for found in pattern.find_iter(&hit.text) {
                add(found.as_str(), Some(hit.property));
                matched = true;
            }
        } else {
            for found in pattern.captures_iter(&hit.text) {
                let part = found.get(1).or_else(|| found.get(0)).map_or("", |part| part.as_str());
                add(part, Some(hit.property));
                matched = true;
            }
        }
    }
    matched
}

fn row(tree: &dyn Tree, id: Id, hits: &[Hit], options: &Options) -> Option<Value> {
    let mut values = Map::new();
    for hit in hits {
        let Some(value) = shown(hit, options) else { continue };
        if !matches!(hit.property, "Tags" | "Attributes") {
            values.insert(hit.property.to_string(), value);
        } else if let Value::Array(list) = values.entry(hit.property).or_insert_with(|| json!([])) {
            list.push(value);
        }
    }
    if !hits.is_empty() && values.is_empty() {
        return None;
    }
    let mut result = json!({"path": path_of(tree, Some(id)), "class": tree.class(id)});
    let below = below(tree, tree.children(id)).count();
    if below > 0 {
        result["descendants"] = json!(below);
    }
    if !values.is_empty() {
        result["values"] = Value::Object(values);
    }
    Some(result)
}

fn left_out() -> String {
    format!("{} are read only when properties names them.", NOT_READ.join(", "))
}

fn nothing(class: Option<&str>, name: Option<&str>, selected: usize, read: usize, every: bool, options: &Options) -> String {
    if selected == 0 {
        return match (class, name) {
            (Some(class), _) if !rbx_reflection_database::get_bundled().classes.contains_key(class) => {
                format!("{class} is not a class this build knows, and no instance has exactly that ClassName.")
            }
            (None, None) => "There is nothing below under.".into(),
            _ => "No instance below under has that class and name.".into(),
        };
    }
    if read == 0 && every {
        return format!("The {selected} instances selected store no text. {}", left_out());
    }
    if read == 0 {
        return format!("The {selected} instances selected have no value to read there. Check the property names with get.");
    }
    let mut note = format!("{read} values were read and none matched.");
    if options.pattern.as_ref().is_some_and(|p| !p.as_str().starts_with("(?i)")) {
        note.push_str(" Case counts: (?i) in front of the pattern ignores it.");
    }
    if every {
        note.push(' ');
        note.push_str(&left_out());
    }
    note
}

pub(super) fn scan<'a>(tree: &'a dyn Tree, request: &'a Value, options: &Options) -> Result<Value, String> {
    let (start, ambiguous) = resolve(tree, get_str(request, "under").unwrap_or(""))?;
    let class = get_str(request, "class");
    let name = get_str(request, "name").map(str::to_lowercase);
    let mut asked: Vec<&str> = Vec::new();
    for name in request.get("properties").and_then(Value::as_array).into_iter().flatten().filter_map(Value::as_str) {
        if !asked.contains(&name) {
            asked.push(name);
        }
    }
    let count = asked.len();
    let source_only = options.group.is_none() && asked == ["Source"];
    let mut reader = Reader { tree, asked, found: vec![false; count], stored_as: vec![BTreeSet::new(); count] };
    let reads = count > 0 || options.pattern.is_some();
    let mut classes = HashMap::new();
    let mut columns = HashMap::new();
    let mut shapes: HashMap<usize, Vec<&str>> = HashMap::new();
    let mut groups: HashMap<String, Tally> = HashMap::new();
    let mut page = Page::default();
    let mut hits: Vec<Hit> = Vec::new();
    let (mut scanned, mut selected, mut read, mut total) = (0usize, 0usize, 0usize, 0usize);
    for child in children_of(tree, start) {
        let branch = tree.name(*child);
        for id in below(tree, std::slice::from_ref(child)) {
            scanned += 1;
            let own = tree.class(id);
            if let Some(wanted) = class && !*classes.entry(own).or_insert_with(|| is_a(own, wanted)) {
                continue;
            }
            if name.as_ref().is_some_and(|part| !name_matches(tree.name(id), part)) {
                continue;
            }
            selected += 1;
            hits.clear();
            let show = options.group.is_none() && !page.full(options.limit);
            let mut record = |hits: &[Hit]| {
                // Visible rows do their own matching while collecting excerpts.
                if show {
                    let Some(row) = row(tree, id, hits, options) else { return };
                    page.push(row);
                } else if let Some(pattern) = &options.pattern && !hits.iter().any(|hit| pattern.is_match(&hit.text)) {
                    return;
                }
                total += 1;
            };
            if reads {
                if count == 0 {
                    match tree.shape(id) {
                        Some(shape) => every_text(tree, id, shapes.entry(shape).or_insert_with(|| text_names(tree, id)), &mut hits),
                        None => every_text(tree, id, &text_names(tree, id), &mut hits),
                    }
                } else {
                    let shape = tree.shape(id);
                    let columns = columns.entry((own, shape)).or_insert_with(|| reader.columns(id, own, shape));
                    if source_only && shape.is_some() && !columns.is_empty()
                        && tree.visit_string(id, "Source", &mut |text| {
                            record(&[Hit { property: "Source", text: Cow::Borrowed(text), json: false }]);
                        })
                    {
                        reader.found[0] = true;
                        read += 1;
                        continue;
                    }
                    let need_text = show || options.pattern.is_some() || matches!(options.group, Some((_, Group::Value)));
                    reader.read(id, columns, need_text, &mut hits);
                }
                read += hits.len();
                if let Some(pattern) = &options.pattern && let Some((_, group)) = options.group {
                    match group {
                        Group::Match => {} // count_matches does the search
                        Group::Class | Group::Parent => {
                            if !hits.iter().any(|hit| pattern.is_match(&hit.text)) {
                                continue;
                            }
                        }
                        _ => hits.retain(|hit| pattern.is_match(&hit.text)),
                    }
                }
                if hits.is_empty() {
                    continue;
                }
            }
            let Some((_, group)) = options.group else {
                record(&hits);
                continue;
            };
            let mut add = |key: Cow<'_, str>, property: Option<&'a str>| {
                let tally = match groups.get_mut(key.as_ref()) {
                    Some(tally) => tally,
                    None => groups.entry(key.into_owned())
                        .or_insert(Tally { count: 0, first: id, properties: BTreeSet::new() }),
                };
                tally.count += 1;
                if count != 1 {
                    tally.properties.extend(property);
                }
            };
            match (group, &options.pattern) {
                (Group::Class, _) => add(Cow::Borrowed(own), None),
                (Group::Parent, _) => add(Cow::Borrowed(branch), None),
                (Group::Property, _) => hits.iter().for_each(|hit| add(Cow::Borrowed(hit.property), None)),
                (Group::Match, Some(pattern)) => {
                    if !count_matches(pattern, &hits, |key, property| add(Cow::Borrowed(key), property)) {
                        continue;
                    }
                }
                (Group::Value | Group::Match, _) => hits.drain(..).for_each(|hit| add(hit.text, Some(hit.property))),
            }
            total += 1;
        }
    }
    let mut result = json!({"scanned": scanned, "total": total});
    if reads {
        result["read"] = json!(read);
        if count == 0 {
            result["not_read"] = json!(NOT_READ);
        }
    }
    let (key, all) = match options.group {
        None => ("matches", total),
        Some((label, group)) => {
            let all = groups.len();
            let mut sorted: Vec<_> = groups.into_iter().collect();
            let order = |(a, one): &(String, Tally), (b, other): &(String, Tally)| {
                other.count.cmp(&one.count).then_with(|| a.cmp(b))
            };
            if all > options.limit {
                sorted.select_nth_unstable_by(options.limit, order);
                sorted.truncate(options.limit);
            }
            sorted.sort_unstable_by(order);
            result["total_groups"] = json!(all);
            for (name, tally) in &sorted {
                if page.full(options.limit) {
                    break;
                }
                let short = clip(name, SHORT_TEXT);
                let mut row = json!({(label): short, "count": tally.count});
                if short.len() < name.len() {
                    row["chars"] = json!(name.chars().count());
                }
                if group != Group::Parent {
                    row["example"] = json!(path_of(tree, Some(tally.first)));
                }
                if count != 1 && !tally.properties.is_empty() {
                    row["properties"] = json!(tally.properties);
                }
                page.push(row);
            }
            ("groups", all)
        }
    };
    result["truncated"] = json!(page.rows.len() < all);
    result[key] = Value::Array(page.rows);
    let named = reader.asked.iter().zip(&reader.stored_as).filter(|(_, names)| !names.is_empty());
    let stored_as: Map<String, Value> = named.map(|(asked, names)| (asked.to_string(), json!(names))).collect();
    if !stored_as.is_empty() {
        result["stored_as"] = Value::Object(stored_as);
    }
    let unread = reader.asked.iter().zip(&reader.found).filter(|(_, found)| !**found);
    let missing: Vec<&str> = unread.map(|(name, _)| *name).collect();
    if selected > 0 && !missing.is_empty() {
        result["missing"] = json!(missing);
    }
    if total == 0 {
        result["note"] = json!(nothing(class, name.as_deref(), selected, read, count == 0, options));
    }
    if ambiguous {
        result["ambiguous"] = json!(true);
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{dom::Dom, place::Place};
    use rbx_dom_weak::{InstanceBuilder, WeakDom};
    use rbx_dom_weak::types::{Attributes, BinaryString, CFrame, ContentId, Enum, Font, Matrix3, Tags, Vector3};

    fn new(class: &str, name: &str) -> InstanceBuilder {
        InstanceBuilder::new(class).with_name(name)
    }

    fn id(number: u64) -> ContentId {
        format!("rbxassetid://{number}").into()
    }

    type Readers = Vec<Box<dyn Tree>>;

    fn decoded(dom: WeakDom) -> Readers {
        vec![Box::new(Dom::new(dom))]
    }

    /// Through a binary file, where the old content names become the new ones, with each of its readers.
    fn place() -> Readers {
        let source = format!("local a = 1\n{}\nlocal key = \"é🪐Key\"\nreturn key", "-- filler\n".repeat(40));
        let map = new("Model", "Map").with_children([
            new("MeshPart", "Door").with_property("MeshId", id(1111111)).with_property("TextureID", id(2222222))
                .with_property("Material", Enum::from_u32(288)).with_property("Transparency", 0.5f32)
                .with_property("CFrame", CFrame::new(Vector3::new(1.0, 2.0, 3.0), Matrix3::identity()))
                .with_child(new("Decal", "Face").with_property("Texture", id(2222222))),
            new("Part", "Ball").with_property("Material", Enum::from_u32(288)).with_child(
                new("SpecialMesh", "Mesh").with_property("MeshId", id(1111111)).with_property("TextureId", ContentId::new()),
            ),
        ]);
        let units = new("Folder", "Units").with_children([
            new("Model", "Fern").with_property("Attributes", Attributes::new().with("Rig", BinaryString::from(b"R15".to_vec())).with("Level", 3.0f64))
                .with_property("Tags", Tags::from(vec!["Unit".to_string(), "Rare".to_string()])),
            new("Model", "FERN Tall"),
        ]);
        let storage = new("ReplicatedStorage", "ReplicatedStorage").with_children([
            units,
            new("ModuleScript", "Logic").with_property("Source", source),
            new("LocalScript", "Hud").with_property("Source", "print(1111111)"),
            new("Sound", "Hit").with_property("SoundId", id(3333333)),
            new("HumanoidDescription", "Look").with_property("Shirt", 6666666i64).with_property("Pants", 0i64),
            new("TextLabel", "Title").with_property("FontFace", Font::regular("rbxassetid://7777777")),
        ]);
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([new("Workspace", "Workspace").with_child(map), storage]));
        let mut file = Vec::new();
        rbx_binary::to_writer(&mut file, &dom, dom.root().children()).unwrap();
        let mut readers = decoded(rbx_binary::from_reader(file.as_slice()).unwrap());
        readers.push(Box::new(Place::open(file).unwrap()));
        readers
    }

    fn ask(readers: &Readers, request: Value) -> Value {
        let mut answers = readers.iter().map(|tree| scan(tree.as_ref(), &request, &Options::parse(&request).unwrap()).unwrap());
        let first = answers.next().unwrap();
        answers.for_each(|other| assert_eq!(other, first, "{request}"));
        first
    }

    fn paths(result: &Value) -> Vec<&str> {
        result["matches"].as_array().unwrap().iter().map(|row| row["path"].as_str().unwrap()).collect()
    }

    fn counts(result: &Value, label: &str) -> Vec<(String, u64)> {
        result["groups"].as_array().unwrap().iter()
            .map(|row| (row[label].as_str().unwrap().to_string(), row["count"].as_u64().unwrap())).collect()
    }

    #[test]
    fn request_names_do_not_enter_the_process_string_cache() {
        let name = "MissingProperty_q9u1w48";
        let generated = format!("{name}Content");
        assert!(Ustr::from_existing(name).is_none());
        assert!(Ustr::from_existing(&generated).is_none());
        let shaped = column("Folder", name, Some(&[&generated]));
        assert!(matches!(shaped, Column::Stored(names) if names.len() == 1 && names[0].name == generated));
        assert!(matches!(column("Folder", name, None), Column::Stored(names) if names.is_empty()));
        assert!(Ustr::from_existing(name).is_none());
        assert!(Ustr::from_existing(&generated).is_none());
    }

    #[test]
    fn each_class_answers_with_the_name_it_stores() {
        let dom = place();
        let result = ask(&dom, json!({"properties": ["MeshId", "TextureID", "SoundId", "Bogus"], "pattern": r"\d{5,}"}));
        assert_eq!(paths(&result), ["Workspace.Map.Door", "Workspace.Map.Ball.Mesh", "ReplicatedStorage.Hit"], "{result}");
        let door = &result["matches"][0];
        assert_eq!(door["values"], json!({"MeshContent": "rbxassetid://1111111", "TextureContent": "rbxassetid://2222222"}));
        assert_eq!((&door["class"], &door["descendants"]), (&json!("MeshPart"), &json!(1)));
        assert!(result["matches"][1].get("descendants").is_none());
        assert_eq!(result["stored_as"], json!({"MeshId": ["MeshContent"], "TextureID": ["TextureContent"], "SoundId": ["AudioContent"]}));
        assert_eq!(result["missing"], json!(["Bogus"]));
        assert_eq!((&result["total"], &result["truncated"]), (&json!(3), &json!(false)));
        // both spellings and the stored name are one value
        let once = ask(&dom, json!({"properties": ["TextureId", "TextureID", "TextureContent"], "class": "MeshPart", "group_by": "value"}));
        assert_eq!(counts(&once, "value"), [("rbxassetid://2222222".to_string(), 1)]);
    }

    #[test]
    fn a_content_property_the_database_lacks_is_found() {
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            new("Folder", "A").with_property("FutureContent", id(4444444)),
            new("ClassFromTomorrow", "B").with_property("FutureIdContent", id(5555555)),
        ]));
        let dom = decoded(dom);
        let result = ask(&dom, json!({"properties": ["FutureId"], "pattern": "asset"}));
        assert_eq!(result["stored_as"], json!({"FutureId": ["FutureContent", "FutureIdContent"]}));
        assert_eq!(result["total"], 2);
        assert_eq!(ask(&dom, json!({"class": "ClassFromTomorrow"}))["total"], 1);
    }

    #[test]
    fn a_pattern_alone_finds_an_asset_wherever_it_is_kept() {
        let dom = place();
        let result = ask(&dom, json!({"pattern": "1111111|3333333"}));
        assert_eq!(paths(&result), ["Workspace.Map.Door", "Workspace.Map.Ball.Mesh", "ReplicatedStorage.Hit"]);
        assert_eq!(result["matches"][0]["values"], json!({"MeshContent": "rbxassetid://1111111"}));
        let other = ask(&dom, json!({"pattern": "6666666|7777777"}));
        assert_eq!(paths(&other), ["ReplicatedStorage.Look", "ReplicatedStorage.Title"]);
        assert_eq!(other["matches"][0]["values"], json!({"Shirt": 6666666}));
        assert_eq!(other["matches"][1]["values"], json!({"FontFace": "rbxassetid://7777777"}));
        assert_eq!(ask(&dom, json!({"class": "HumanoidDescription", "pattern": "^0$"}))["total"], 0);
        for (kept, pattern) in [("Name", "^Door$"), ("Tags", "^Rare$"), ("Attributes", "R15"), ("Source", "filler")] {
            let alone = ask(&dom, json!({"pattern": pattern}));
            assert_eq!(alone["total"], 0, "{kept}");
            assert!(alone["not_read"].as_array().unwrap().contains(&json!(kept)), "{alone}");
            assert!(alone["note"].as_str().unwrap().contains(kept), "{alone}");
            let named = ask(&dom, json!({"pattern": pattern, "properties": [kept]}));
            assert_eq!((&named["total"], named.get("not_read")), (&json!(1), None), "{kept}");
        }
        assert!(ask(&dom, json!({"class": "Folder", "pattern": "x"}))["note"].as_str().unwrap().contains("no text"));
        let none = ask(&dom, json!({"pattern": "print"}));
        assert_eq!((&none["total"], &none["matches"]), (&json!(0), &json!([])));
        let note = none["note"].as_str().unwrap();
        assert!(note.contains("none matched") && note.contains("(?i)") && note.contains("Source"), "{note}");
    }

    #[test]
    fn groups_count_and_say_how_many_there_are() {
        let dom = place();
        let ids = json!({"pattern": r"rbxassetid://(\d+)", "group_by": "match"});
        let result = ask(&dom, ids.clone());
        let expected = [("1111111", 2), ("2222222", 2), ("3333333", 1), ("7777777", 1)].map(|(key, count)| (key.to_string(), count));
        assert_eq!(counts(&result, "match"), expected);
        assert_eq!(result["groups"][0]["example"], "Workspace.Map.Door");
        assert_eq!(result["groups"][2]["properties"], json!(["AudioContent"]));
        assert_eq!((&result["total_groups"], &result["total"], &result["truncated"]), (&json!(4), &json!(5), &json!(false)));
        let mut one = ids;
        one["limit"] = json!(1);
        let result = ask(&dom, one);
        assert_eq!((counts(&result, "match").len(), &result["total_groups"], &result["truncated"]), (1, &json!(4), &json!(true)));

        let material = ask(&dom, json!({"class": "BasePart", "under": "Workspace.Map", "properties": ["Material"], "group_by": "value"}));
        assert_eq!(counts(&material, "value"), [("Enum.Material.Neon".to_string(), 2)]);
        assert!(material["groups"][0].get("properties").is_none());
        let property = ask(&dom, json!({"pattern": "rbxassetid", "group_by": "property"}));
        assert_eq!(counts(&property, "property"), [("MeshContent", 2), ("TextureContent", 2), ("AudioContent", 1), ("FontFace", 1)].map(|(k, n)| (k.to_string(), n)));
        let class = ask(&dom, json!({"under": "ReplicatedStorage", "group_by": "class", "limit": 2}));
        assert_eq!(counts(&class, "class"), [("Model".to_string(), 2), ("Folder".to_string(), 1)]);
        assert_eq!((&class["scanned"], &class["total"], &class["total_groups"]), (&json!(8), &json!(8), &json!(7)));
        assert!(class.get("read").is_none());
        let parent = ask(&dom, json!({"group_by": "parent"}));
        assert_eq!(counts(&parent, "parent"), [("ReplicatedStorage".to_string(), 9), ("Workspace".to_string(), 6)]);
    }

    #[test]
    fn match_groups_use_the_first_capture_or_the_whole_match_and_keep_the_top_ties_in_order() {
        let scripts = [("aa", "aa bb aa zz"), ("bb", "bb cc"), ("other", "none")];
        let dom = decoded(WeakDom::new(InstanceBuilder::new("DataModel").with_children(
            scripts.map(|(name, text)| new("ModuleScript", name).with_property("Source", text)),
        )));
        let groups = |pattern: &str| ask(&dom, json!({
            "properties": ["Source", "Name"], "pattern": pattern, "group_by": "match", "limit": 3,
        }));
        let matched = groups("a(a)|bb|zz|cc");
        assert_eq!(counts(&matched, "match"), [("a".to_string(), 3), ("bb".to_string(), 3), ("cc".to_string(), 1)]);
        assert_eq!(matched["groups"][1]["example"], "aa");
        assert_eq!(matched["groups"][1]["properties"], json!(["Name", "Source"]));
        assert_eq!(matched["total"], 2);
        assert_eq!(matched["total_groups"], 4);
        assert_eq!(matched["read"], 6);
        assert_eq!(matched["truncated"], true);
        assert_eq!(counts(&groups("aa|bb"), "match"), [("aa".to_string(), 3), ("bb".to_string(), 3)]);
        assert_eq!(counts(&groups("^|$"), "match"), [(String::new(), 12)]);
        let none = groups("absent");
        assert_eq!(none["total"], 0);
        assert!(none["note"].as_str().unwrap().contains("6 values were read"));
    }

    #[test]
    fn a_class_takes_its_subclasses_and_a_name_any_case() {
        let dom = place();
        assert_eq!(ask(&dom, json!({"class": "BasePart"}))["total"], 2);
        let fern = ask(&dom, json!({"class": "Model", "name": "fern"}));
        assert_eq!(paths(&fern), ["ReplicatedStorage.Units.Fern", "ReplicatedStorage.Units.FERN Tall"]);
        assert!(fern["matches"][0].get("values").is_none());
        let exact = ask(&dom, json!({"class": "LuaSourceContainer", "properties": ["ClassName"], "pattern": "^LocalScript$"}));
        assert_eq!(paths(&exact), ["ReplicatedStorage.Hud"]);
        assert!(ask(&dom, json!({"class": "MeshPrat"}))["note"].as_str().unwrap().contains("not a class this build knows"));
        assert!(ask(&dom, json!({"class": "Beam"}))["note"].as_str().unwrap().contains("that class"));
        assert!(ask(&dom, json!({"under": "ReplicatedStorage.Hit"}))["note"].as_str().unwrap().contains("nothing below"));
        let typo = ask(&dom, json!({"class": "Sound", "properties": ["Volumee"]}));
        assert_eq!(typo["missing"], json!(["Volumee"]));
        assert!(typo["note"].as_str().unwrap().contains("property names"));
    }

    #[test]
    fn source_comes_as_numbered_excerpts() {
        let dom = place();
        let request = |context: usize| json!({"properties": ["Source"], "pattern": "(?i)key|1111111", "context": context});
        let result = ask(&dom, request(1));
        assert_eq!(paths(&result), ["ReplicatedStorage.Logic", "ReplicatedStorage.Hud"]);
        let source = &result["matches"][0]["values"]["Source"];
        assert_eq!(source["hits"], 3);
        assert_eq!(source["excerpts"], json!([{"line": 43, "text": " key "}, {"line": 43, "text": "🪐Key\""}, {"line": 44, "text": " key"}]));
        assert_eq!(result["matches"][1]["values"]["Source"], json!({"chars": 14, "hits": 1, "excerpts": [{"line": 1, "text": "(1111111)"}]}));
        let wide = ask(&dom, request(500));
        let source = &wide["matches"][0]["values"]["Source"];
        assert_eq!((&source["hits"], source["excerpts"].as_array().unwrap().len()), (&json!(3), 1), "one excerpt holds the three");
        let plain = ask(&dom, json!({"class": "ModuleScript", "properties": ["Source"]}));
        assert_eq!(plain["matches"][0]["values"]["Source"]["text"].as_str().unwrap().chars().count(), SHORT_TEXT);
        let by_name = ask(&dom, json!({"properties": ["Source", "Name"], "pattern": "^Logic$"}));
        assert_eq!(paths(&by_name), ["ReplicatedStorage.Logic"]);
        assert_eq!(by_name["matches"][0]["values"], json!({"Name": "Logic"}));
    }

    #[test]
    fn source_scans_visit_scripts_in_place_even_after_the_page_fills() {
        struct Scripts;
        impl Tree for Scripts {
            fn len(&self) -> usize { 4 }
            fn roots(&self) -> &[Id] { &[0, 1, 2, 3] }
            fn class(&self, _: Id) -> &str { "ModuleScript" }
            fn name(&self, id: Id) -> &str { ["First", "Miss", "Later", "Other"][id as usize] }
            fn parent(&self, _: Id) -> Option<Id> { None }
            fn children(&self, _: Id) -> &[Id] { &[] }
            fn reference(&self, _: Id, _: &str) -> Option<Id> { None }
            fn shape(&self, _: Id) -> Option<usize> { Some(0) }
            fn stored(&self, _: Id) -> Vec<&str> { vec!["Source"] }
            fn visit_string(&self, id: Id, stored: &str, visit: &mut dyn FnMut(&str)) -> bool {
                assert_eq!(stored, "Source");
                if id == 3 {
                    return false;
                }
                visit(["é\nkey", "other", "key"][id as usize]);
                true
            }
            fn value(&self, id: Id, stored: &str) -> Option<Variant> {
                assert_eq!((id, stored), (3, "Source"));
                Some(Variant::Int32(17))
            }
        }
        let request = json!({"properties": ["Source", "Source"], "pattern": "key|17", "context": 0, "limit": 1});
        let result = scan(&Scripts, &request, &Options::parse(&request).unwrap()).unwrap();
        assert_eq!(paths(&result), ["First"]);
        assert_eq!(result["matches"][0]["values"]["Source"], json!({
            "chars": 5, "hits": 1, "excerpts": [{"line": 2, "text": "key"}],
        }));
        assert_eq!(result["read"], 4);
        assert_eq!(result["total"], 3);
        assert_eq!(result["truncated"], true);
        assert!(result.get("missing").is_none());
    }

    #[test]
    fn attributes_tags_and_other_types_are_read_as_text() {
        let dom = place();
        let fern = ask(&dom, json!({"properties": ["Attributes", "Tags"], "pattern": "^(Rig=R15|Level=3|Rare)"}));
        assert_eq!(paths(&fern), ["ReplicatedStorage.Units.Fern"]);
        assert_eq!(fern["matches"][0]["values"], json!({"Attributes": ["Level=3.0", "Rig=R15"], "Tags": ["Rare"]}));
        let one = ask(&dom, json!({"properties": ["Attributes.Rig", "Attributes.Absent"], "group_by": "value"}));
        assert_eq!(counts(&one, "value"), [("R15".to_string(), 1)]);
        assert_eq!(one["missing"], json!(["Attributes.Absent"]));
        let door = ask(&dom, json!({"name": "door", "properties": ["Transparency", "Material", "Position"]}));
        let values = &door["matches"][0]["values"];
        assert_eq!((&values["Transparency"], &values["Material"]), (&json!(0.5), &json!("Enum.Material.Neon")));
        assert_eq!(values["CFrame"]["position"], json!([1.0, 2.0, 3.0]));
    }

    #[test]
    fn a_full_page_still_counts_values_and_collects_aliases_from_later_instances() {
        let dom = decoded(WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            new("Folder", "First").with_property("Value", "first"),
            new("Part", "Later")
                .with_property("CFrame", CFrame::new(Vector3::new(1.0, 2.0, 3.0), Matrix3::identity()))
                .with_property("Tags", Tags::from(vec!["x".to_string(), "y".to_string()]))
                .with_property("Attributes", Attributes::new().with("A", true).with("B", "last")),
        ])));
        let mut request = json!({
            "properties": ["Value", "Position", "Rotation", "Attributes.B", "Attributes", "Tags", "Absent"],
            "limit": 1,
        });
        let first = ask(&dom, request.clone());
        assert_eq!(paths(&first), ["First"]);
        assert_eq!(first["truncated"], true);
        assert_eq!(first["total"], 2);
        assert_eq!(first["read"], 7);
        assert_eq!(first["stored_as"], json!({"Position": ["CFrame"], "Rotation": ["CFrame"]}));
        assert_eq!(first["missing"], json!(["Absent"]));
        request["pattern"] = json!("first|last");
        let filtered = ask(&dom, request.clone());
        assert_eq!(filtered, first);
        request["group_by"] = json!("class");
        let classes = ask(&dom, request);
        assert_eq!(classes["read"], 7);
        assert_eq!(classes["total"], 2);
        assert_eq!(counts(&classes, "class"), [("Folder".to_string(), 1)]);
    }

    #[test]
    fn each_shape_reads_only_its_columns_and_decodes_attributes_once() {
        struct File(std::cell::Cell<usize>, Option<Variant>);
        impl Tree for File {
            fn len(&self) -> usize { 2 }
            fn roots(&self) -> &[Id] { &[0, 1] }
            fn class(&self, _: Id) -> &str { "Folder" }
            fn name(&self, id: Id) -> &str { if id == 0 { "Left" } else { "Right" } }
            fn parent(&self, _: Id) -> Option<Id> { None }
            fn children(&self, _: Id) -> &[Id] { &[] }
            fn reference(&self, _: Id, _: &str) -> Option<Id> { None }
            fn shape(&self, id: Id) -> Option<usize> { Some(id as usize) }
            fn stored(&self, id: Id) -> Vec<&str> {
                if id == 0 { vec!["Attributes"] } else { vec!["FutureContent"] }
            }
            fn value(&self, id: Id, stored: &str) -> Option<Variant> {
                match (id, stored) {
                    (0, "Attributes") => {
                        self.0.set(self.0.get() + 1);
                        self.1.clone()
                    }
                    (1, "FutureContent") => Some(Variant::String("asset".into())),
                    _ => panic!("unexpected read of {stored} at {id}"),
                }
            }
        }
        let request = json!({"properties": ["Attributes.A", "Attributes", "Attributes.B", "FutureId"]});
        let inspect = |value| {
            let file = File(std::cell::Cell::new(0), value);
            let result = scan(&file, &request, &Options::parse(&request).unwrap()).unwrap();
            assert_eq!(file.0.get(), 1);
            result
        };
        let result = inspect(Some(Variant::Attributes(Attributes::new().with("A", true).with("B", false))));
        assert_eq!(result["read"], 5);
        assert_eq!(result["matches"][0]["values"], json!({
            "Attributes.A": true, "Attributes": ["A=true", "B=false"], "Attributes.B": false,
        }));
        assert_eq!(result["stored_as"], json!({"FutureId": ["FutureContent"]}));

        let absent = inspect(None);
        assert_eq!(absent["missing"], json!(["Attributes.A", "Attributes", "Attributes.B"]));
        assert_eq!(absent["read"], 1);
        assert_eq!(paths(&absent), ["Right"]);

        let binary = inspect(Some(Variant::BinaryString(BinaryString::from(vec![0xff]))));
        assert_eq!(binary["missing"], json!(["Attributes.A", "Attributes.B"]));
        assert_eq!(binary["read"], 2);
        assert_eq!(binary["matches"][0]["values"], json!({"Attributes": ["<1 bytes>"]}));
    }

    #[test]
    fn a_first_instance_without_the_new_name_hides_no_other() {
        let font = |number| new("TextLabel", "Label").with_property("Fonz", Enum::from_u32(number));
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([font(999), font(3)]));
        let mut file = Vec::new();
        rbx_binary::Serializer::new().compression_type(rbx_binary::CompressionType::None)
            .serialize(&mut file, &dom, dom.root().children()).unwrap();
        // the old name, which the writer would have changed itself
        let at = file.windows(4).position(|name| name == b"Fonz").unwrap();
        file[at + 3] = b't';
        let mut readers = decoded(rbx_binary::from_reader(file.as_slice()).unwrap());
        readers.push(Box::new(Place::open(file).unwrap()));
        assert_eq!(ask(&readers, json!({"pattern": "SourceSans"}))["total"], 1);
        let named = ask(&readers, json!({"properties": ["FontFace"]}));
        assert_eq!(named["total"], 1);
    }

    #[test]
    fn an_answer_stays_small() {
        let parts = (0..900).map(|index| new("StringValue", &format!("V{index}")).with_property("Value", "x".repeat(150)));
        let dom = decoded(WeakDom::new(InstanceBuilder::new("DataModel").with_children(parts)));
        let result = ask(&dom, json!({"properties": ["Value"], "limit": 1000}));
        assert_eq!((&result["total"], &result["truncated"]), (&json!(900), &json!(true)));
        assert!((30_000..45_000).contains(&result.to_string().len()));
    }

    #[test]
    fn byte_cutoff_keeps_the_first_oversized_row_and_stops_at_the_first_overflow() {
        let mut page = Page::default();
        page.push(json!("x".repeat(MAX_ROWS_BYTES - 4)));
        page.push(json!(""));
        assert_eq!(page.rows.len(), 2);
        assert!(page.full(MAX_LIMIT));

        let oversized = json!({"quoted": "\0".repeat(MAX_ROWS_BYTES / 6)});
        let mut page = Page::default();
        page.push(oversized.clone());
        assert_eq!(page.rows.len(), 1);
        assert!(page.full(MAX_LIMIT));

        let mut page = Page::default();
        page.push(json!("ok"));
        page.push(oversized);
        assert_eq!(page.rows, [json!("ok")]);
        assert!(page.full(MAX_LIMIT));
    }

    #[test]
    fn wrong_requests_stop_before_the_file() {
        for (request, reason) in [
            (json!({"path": "Workspace"}), "under, not path"),
            (json!({"pattern": "("}), "pattern is not valid"),
            (json!({"pattern": ""}), "pattern must be"),
            (json!({"pattern": "x".repeat(MAX_PATTERN_BYTES + 1)}), "pattern must be"),
            (json!({"properties": "MeshId"}), "properties"),
            (json!({"properties": [""]}), "properties"),
            (json!({"group_by": "size"}), "group_by must be"),
            (json!({"group_by": "value"}), "needs properties or pattern"),
            (json!({"group_by": "match", "properties": ["Name"]}), "needs pattern"),
            (json!({"limit": 0}), "limit"),
            (json!({"limit": MAX_LIMIT + 1}), "limit"),
            (json!({"context": 501}), "context"),
        ] {
            let mut request = request;
            request["file"] = json!("absent.rbxl");
            request["action"] = json!("scan");
            let error = crate::run(&request).unwrap_err();
            assert!(error.contains(reason), "{request}: {error}");
        }
        for key in ["pattern", "group_by", "context"] {
            let mut request = json!({"file": "absent.rbxl", "action": "find", "name": "a"});
            request[key] = json!("value");
            assert!(crate::run(&request).unwrap_err().contains("require action=scan"));
        }
    }
}
