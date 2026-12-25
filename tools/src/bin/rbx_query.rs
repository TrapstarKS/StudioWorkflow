//! Offline queries on a Roblox place or model file (.rbxl/.rbxm binary, .rbxlx/.rbxmx XML).
//!
//! usage: rbx_query < request.json
//! request: {"file": "...", "action": "tree"|"find"|"scan"|"get"|"export"|"run", ...}
//!   tree:   {path?, depth? (2), limit? (200)}
//!   find:   {name? (case-insensitive substring), class? (exact ClassName), under?, limit? (100)}
//!   scan:   {under?, class? (IsA), name? (as in find), properties?: [names], pattern? (regular expression),
//!            group_by?: "value"|"match"|"class"|"property"|"parent", limit? (50), context? (60)}
//!           Reads the named properties of every instance below under as text, or without names every stored
//!           text, font family and 64-bit number but those in not_read, and keeps what the pattern matches.
//!           Name, ClassName, Tags, Attributes and Attributes.<name> count as properties. group_by=match
//!           counts the first capture group.
//!   get:    {path, properties?: [names], offset?: 0, max_chars?: 2000, decode_attributes?: false}
//!           Select Source explicitly. Text pages count Unicode scalar values, starting at zero.
//!   export: {path, out}   (writes the subtree as .rbxm, or .rbxmx when out ends with .rbxmx)
//!   run:    {code | script (a .luau file), args?: [texts], timeout? (20 s, at most 50), offset?: 0,
//!            max_chars? (16000, which is the most)}
//!           Runs a read-only Luau script with place, game and the @lune modules that only read. output has
//!           what it printed, from offset; returned has what it returned. See src/luau_place.rs.
//! output: one JSON object on stdout; errors as {"error": "..."} with exit code 1.
//!
//! usage: rbx_query --serve
//! Prints {"ready": "rbx_query"}, then one answer line per request line until stdin closes. The last
//! file stays open until it changes on disk.
//! Errors are {"error": "..."} lines.
//!
//! Paths are dot-separated from the top-level instances ("Workspace.Map.Door"); enums read as
//! "Enum.Material.Neon". A property the file does not store under that name (deprecated, or computed
//! like ClockTime) is answered from the stored one and named in stored_as.

use rbx_dom_weak::types::{Content, ContentType, Matrix3, Ref, Variant};
use rbx_dom_weak::{InstanceBuilder, WeakDom};
use rbx_reflection::{DataType, PropertyDescriptor, PropertyKind, PropertySerialization};
use serde_json::{Map, Value, json};
use std::collections::{HashMap, VecDeque};
use std::fs::File;
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::path::Path;
use std::time::SystemTime;

const STRING_LIMIT: usize = 2000;
const MAX_CHARS: usize = 16_000;
const MAX_OFFSET: usize = 2_147_483_647;

#[path = "../attributes.rs"]
mod attributes;
#[path = "../dom.rs"]
mod dom;
#[path = "../place.rs"]
mod place;
#[path = "../luau_place.rs"]
mod luau_place;
#[path = "../scan.rs"]
mod scan;
#[path = "../tree.rs"]
mod tree;

use dom::Dom;
use place::{Place, Refusal};
use tree::{Id, Tree};

fn bounded(request: &Value, key: &str, default: usize, min: usize, max: usize) -> Result<usize, String> {
    let Some(value) = request.get(key) else { return Ok(default) };
    value.as_u64().and_then(|n| usize::try_from(n).ok())
        .filter(|n| (min..=max).contains(n))
        .ok_or_else(|| format!("{key} must be an integer from {min} to {max}"))
}

#[derive(Clone, Copy)]
struct GetOptions {
    offset: usize,
    max_chars: usize,
    paged: bool,
    decode_attributes: bool,
}

impl GetOptions {
    fn parse(request: &Value) -> Result<Self, String> {
        if let Some(names) = request.get("properties")
            && !names.as_array().is_some_and(|list| list.iter().all(Value::is_string))
        {
            return Err("properties must be an array of names".into());
        }
        Ok(Self {
            offset: bounded(request, "offset", 0, 0, MAX_OFFSET)?,
            max_chars: bounded(request, "max_chars", STRING_LIMIT, 1, MAX_CHARS)?,
            paged: request.get("offset").is_some() || request.get("max_chars").is_some(),
            decode_attributes: match request.get("decode_attributes") {
                None => false,
                Some(v) => v.as_bool().ok_or("decode_attributes must be a boolean")?,
            },
        })
    }

    fn page(self, text: &str) -> (Value, Option<Value>) {
        let total = text.chars().count();
        let count = total.saturating_sub(self.offset).min(self.max_chars);
        let end = self.offset + count;
        let more = end < total;
        let page = (self.paged || more).then(|| json!({
            "offset": self.offset, "returned_chars": count, "total_chars": total,
            "truncated": more, "next_offset": more.then_some(end),
        }));
        let value = if count == 0 {
            String::new()
        } else {
            text.chars().skip(self.offset).take(count).collect()
        };
        (Value::String(value), page)
    }
}

// computed property -> the one files store
const COMPUTED: &[(&str, &str)] = &[("ClockTime", "TimeOfDay"), ("Position", "CFrame"), ("Orientation", "CFrame"), ("Rotation", "CFrame")];

#[derive(Clone, Copy, PartialEq)]
enum Format {
    Binary,
    Xml,
}

fn format_of(path: &str) -> Result<Format, String> {
    let extension = Path::new(path)
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.to_ascii_lowercase())
        .unwrap_or_default();
    match extension.as_str() {
        "rbxl" | "rbxm" => Ok(Format::Binary),
        "rbxlx" | "rbxmx" => Ok(Format::Xml),
        _ => Err(format!("unsupported file extension for {path}: use .rbxl, .rbxm, .rbxlx or .rbxmx")),
    }
}

fn load(path: &str) -> Result<Box<dyn Tree>, String> {
    let format = format_of(path)?;
    let mut file = File::open(path).map_err(|e| format!("cannot open {path}: {e}"))?;
    if format == Format::Xml {
        let dom = rbx_xml::from_reader_default(BufReader::new(file)).map_err(|_| "cannot decode XML place or model")?;
        return Ok(Box::new(Dom::new(dom)));
    }
    if file.metadata().is_ok_and(|metadata| metadata.len() > place::MAX_FILE as u64) {
        return Err("cannot decode binary place or model: the file is larger than any place".into());
    }
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).map_err(|e| format!("cannot read {path}: {e}"))?;
    match Place::open(bytes) {
        Ok(place) => Ok(Box::new(place)),
        Err(Refusal::Broken(why)) => Err(format!("cannot decode binary place or model: {why}")),
        Err(Refusal::Unusual) => {
            let file = File::open(path).map_err(|e| format!("cannot open {path}: {e}"))?;
            // it panics on some malformed files
            let read = std::panic::catch_unwind(|| rbx_binary::from_reader(BufReader::new(file)));
            let dom = read.ok().and_then(Result::ok).ok_or("cannot decode binary place or model")?;
            Ok(Box::new(Dom::new(dom)))
        }
    }
}

// mtime and size
type Stamp = (Option<SystemTime>, u64);

#[derive(Default)]
struct Cache {
    entry: Option<(String, Stamp, Box<dyn Tree>)>,
    loads: usize,
}

impl Cache {
    fn tree(&mut self, path: &str) -> Result<&dyn Tree, String> {
        format_of(path)?;
        let metadata = std::fs::metadata(path).map_err(|e| format!("cannot open {path}: {e}"))?;
        let stamp = (metadata.modified().ok(), metadata.len());
        if !self.entry.as_ref().is_some_and(|(file, seen, _)| file == path && *seen == stamp) {
            // drop the old one first; a decoded XML place is many times its file size
            self.entry = None;
            self.entry = Some((path.to_string(), stamp, load(path)?));
            self.loads += 1;
        }
        Ok(self.entry.as_ref().expect("the file was just read").2.as_ref())
    }
}

fn descriptor(class: &str, property: &str) -> Option<&'static PropertyDescriptor<'static>> {
    let database = rbx_reflection_database::get_bundled();
    database.superclasses_iter(database.classes.get(class)?).find_map(|class| class.properties.get(property))
}

// "Enum.Technology.Future", or the bare number when this build does not know the item
fn enum_item(name: Option<&str>, value: u32) -> Value {
    let item = name.and_then(|name| {
        let items = &rbx_reflection_database::get_bundled().enums.get(name)?.items;
        // old and new item names can share a value; min keeps the pick stable across runs
        let item = items.iter().filter(|(_, number)| **number == value).map(|(item, _)| *item).min()?;
        Some(format!("Enum.{name}.{item}"))
    });
    item.map(Value::String).unwrap_or_else(|| json!(value))
}

fn stored_name(tree: &dyn Tree, id: Id, property: &str) -> Option<&'static str> {
    let stored = |name: &str| tree.value(id, name).is_some();
    if property == "AttributesSerialize" && stored("Attributes") {
        return Some("Attributes");
    }
    let known = descriptor(tree.class(id), property).and_then(|descriptor| match &descriptor.kind {
        PropertyKind::Alias { alias_for } => Some(*alias_for),
        PropertyKind::Canonical { serialization: PropertySerialization::SerializesAs(name) } => Some(*name),
        PropertyKind::Canonical { serialization: PropertySerialization::Migrate(migration) } => {
            migration.new_property_names().iter().copied().find(|name| stored(name))
        }
        _ => None,
    });
    let computed = || COMPUTED.iter().find(|(name, _)| *name == property).map(|(_, from)| *from);
    known.filter(|name| stored(name)).or_else(computed).filter(|name| stored(name))
}

// None is the root of the file, which no reader numbers
fn children_of(tree: &dyn Tree, id: Option<Id>) -> &[Id] {
    id.map_or_else(|| tree.roots(), |id| tree.children(id))
}

fn class_of(tree: &dyn Tree, id: Option<Id>) -> &str {
    id.map_or("DataModel", |id| tree.class(id))
}

/// These and all that is below them, level by level.
fn below<'a>(tree: &'a dyn Tree, ids: &[Id]) -> impl Iterator<Item = Id> + use<'a> {
    let mut queue: VecDeque<Id> = ids.iter().copied().collect();
    std::iter::from_fn(move || {
        let id = queue.pop_front()?;
        queue.extend(tree.children(id));
        Some(id)
    })
}

// the root itself is ""
fn path_of(tree: &dyn Tree, id: Option<Id>) -> String {
    let mut names: Vec<&str> = std::iter::successors(id, |id| tree.parent(*id)).map(|id| tree.name(id)).collect();
    names.reverse();
    names.join(".")
}

/// A name can hold dots, so a path can be read in more than one way. The first reading that ends at an instance
/// wins, with the shortest names and the earliest siblings tried first. The bool reports same-named siblings
/// anywhere on the path, or a second reading.
fn resolve(tree: &dyn Tree, path: &str) -> Result<(Option<Id>, bool), String> {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return Ok((None, false));
    }
    // a name can also begin or end with a space
    follow(tree, path).or_else(|error| if trimmed == path { Err(error) } else { follow(tree, trimmed) })
}

fn follow(tree: &dyn Tree, path: &str) -> Result<(Option<Id>, bool), String> {
    let mut found = None;
    let mut furthest = (None, path);
    // an instance, what is left of the path below it, and whether it has a namesake
    let mut open = vec![(None, Some(path), false)];
    while let Some((id, rest, twins)) = open.pop() {
        let Some(rest) = rest else {
            if let Some((first, _)) = found {
                return Ok((first, true));
            }
            found = Some((id, twins));
            continue;
        };
        if rest.len() < furthest.1.len() {
            furthest = (id, rest);
        }
        let mut next: Vec<(Id, usize)> = children_of(tree, id).iter().map(|child| (*child, tree.name(*child)))
            .filter(|(_, name)| rest.strip_prefix(name).is_some_and(|after| after.is_empty() || after.starts_with('.')))
            .map(|(child, name)| (child, name.len())).collect();
        next.sort_by_key(|(_, length)| *length);
        for (at, (child, length)) in next.iter().enumerate().rev() {
            let same = |other: Option<&(Id, usize)>| other.is_some_and(|(_, other)| other == length);
            let twins = twins || same(next.get(at + 1)) || at > 0 && same(next.get(at - 1));
            open.push((Some(*child), rest.get(length + 1..), twins));
        }
    }
    found.ok_or_else(|| {
        let (id, rest) = furthest;
        let parent = path_of(tree, id);
        let parent = if parent.is_empty() { "the file root".to_string() } else { parent };
        format!("no instance named {:?} under {parent}", rest.split('.').next().unwrap_or(rest))
    })
}

fn get_usize(request: &Value, key: &str, default: usize) -> usize {
    request.get(key).and_then(Value::as_u64).map(|v| v as usize).unwrap_or(default)
}

fn get_str<'a>(request: &'a Value, key: &str) -> Option<&'a str> {
    request.get(key).and_then(Value::as_str).filter(|s| !s.is_empty())
}

fn node(tree: &dyn Tree, id: Id, depth: usize) -> Value {
    json!({
        "name": tree.name(id),
        "class": tree.class(id),
        "path": path_of(tree, Some(id)),
        "children": tree.children(id).len(),
        "depth": depth,
    })
}

fn list(tree: &dyn Tree, request: &Value) -> Result<Value, String> {
    let (start, ambiguous) = resolve(tree, get_str(request, "path").unwrap_or(""))?;
    let max_depth = get_usize(request, "depth", 2).max(1);
    let limit = get_usize(request, "limit", 200).max(1);
    let mut nodes = Vec::new();
    let mut truncated = false;
    let top = children_of(tree, start);
    let mut stack: Vec<(Id, usize)> = top.iter().rev().map(|id| (*id, 1)).collect();
    while let Some((id, depth)) = stack.pop() {
        if nodes.len() >= limit {
            truncated = true;
            break;
        }
        nodes.push(node(tree, id, depth));
        if depth < max_depth {
            stack.extend(tree.children(id).iter().rev().map(|id| (*id, depth + 1)));
        }
    }
    let mut result = json!({
        "path": path_of(tree, start),
        "class": class_of(tree, start),
        "children": top.len(),
        "nodes": nodes,
        "truncated": truncated,
    });
    if ambiguous {
        result["ambiguous"] = json!(true);
    }
    Ok(result)
}

fn find(tree: &dyn Tree, request: &Value) -> Result<Value, String> {
    let (start, ambiguous) = resolve(tree, get_str(request, "under").unwrap_or(""))?;
    let name = get_str(request, "name").map(str::to_lowercase);
    let class = get_str(request, "class");
    if name.is_none() && class.is_none() {
        return Err("find needs name and/or class".into());
    }
    let limit = get_usize(request, "limit", 100).max(1);
    let mut matches = Vec::new();
    let mut total = 0usize;
    for id in below(tree, children_of(tree, start)) {
        if class.is_some_and(|c| tree.class(id) != c) {
            continue;
        }
        if name.as_ref().is_some_and(|n| !tree.name(id).to_lowercase().contains(n.as_str())) {
            continue;
        }
        total += 1;
        if matches.len() < limit {
            matches.push(json!({
                "name": tree.name(id),
                "class": tree.class(id),
                "path": path_of(tree, Some(id)),
            }));
        }
    }
    let mut result = json!({"matches": matches, "total": total, "truncated": total > limit});
    if ambiguous {
        result["ambiguous"] = json!(true);
    }
    Ok(result)
}

// shortest round-tripping decimal: 0.1, not 0.10000000149011612
fn float(value: f32) -> Value {
    if !value.is_finite() {
        return Value::Null;
    }
    format!("{value}").parse::<f64>().map(Value::from).unwrap_or(Value::Null)
}

fn vector3(v: &rbx_dom_weak::types::Vector3) -> Value {
    json!([float(v.x), float(v.y), float(v.z)])
}

// Roblox Orientation in degrees, applied Y then X then Z; m.x/y/z are the matrix rows
fn orientation(m: &Matrix3) -> [f32; 3] {
    let x = (-m.y.z).clamp(-1.0, 1.0).asin();
    let y = m.x.z.atan2(m.z.z);
    let z = m.y.x.atan2(m.y.y);
    [x.to_degrees(), y.to_degrees(), z.to_degrees()]
}

fn cframe(c: &rbx_dom_weak::types::CFrame) -> Value {
    let [x, y, z] = orientation(&c.orientation);
    let round = |v: f32| float((v * 1000.0).round() / 1000.0);
    json!({"position": vector3(&c.position), "orientation": [round(x), round(y), round(z)]})
}

fn short_debug<T: std::fmt::Debug>(value: &T) -> Value {
    let mut text = format!("{value:?}");
    if text.len() > 200 {
        let mut cut = 200;
        while !text.is_char_boundary(cut) {
            cut -= 1;
        }
        text.truncate(cut);
        text.push_str("...");
    }
    Value::String(text)
}

/// The path that a reference leads to. `known`: the value names an instance.
fn target(tree: &dyn Tree, id: Id, stored: &str, known: bool) -> Value {
    match tree.reference(id, stored) {
        Some(target) => Value::String(path_of(tree, Some(target))),
        None if known => Value::String("<outside this file>".into()),
        None => Value::Null,
    }
}

fn text_of(value: &Variant) -> Option<&str> {
    match value {
        Variant::String(text) => Some(text),
        Variant::ContentId(id) => Some(id.as_str()),
        Variant::Content(c) => match c.value() {
            ContentType::Uri(uri) => Some(uri),
            _ => None,
        },
        _ => None,
    }
}

fn render(value: &Variant, kind: Option<&str>, target: &dyn Fn(bool) -> Value) -> Value {
    match value {
        Variant::Bool(v) => json!(v),
        Variant::Int32(v) => json!(v),
        Variant::Int64(v) => json!(v),
        Variant::Float32(v) => float(*v),
        Variant::Float64(v) => {
            if v.is_finite() {
                json!(v)
            } else {
                Value::Null
            }
        }
        Variant::Vector3(v) => vector3(v),
        Variant::Vector2(v) => json!([float(v.x), float(v.y)]),
        Variant::Vector3int16(v) => json!([v.x, v.y, v.z]),
        Variant::Vector2int16(v) => json!([v.x, v.y]),
        Variant::CFrame(c) => cframe(c),
        Variant::OptionalCFrame(c) => c.as_ref().map(cframe).unwrap_or(Value::Null),
        Variant::Color3(c) => json!([float(c.r), float(c.g), float(c.b)]),
        Variant::Color3uint8(c) => json!([c.r, c.g, c.b]),
        Variant::BrickColor(b) => short_debug(b),
        Variant::Enum(e) => enum_item(kind, e.to_u32()),
        Variant::EnumItem(e) => enum_item(Some(e.ty.as_str()), e.value),
        Variant::Content(c) => match c.value() {
            ContentType::Object(referent) => target(referent.is_some()),
            _ => Value::String(String::new()),
        },
        Variant::Ref(r) => target(r.is_some()),
        Variant::UDim(u) => json!([float(u.scale), u.offset]),
        Variant::UDim2(u) => json!([[float(u.x.scale), u.x.offset], [float(u.y.scale), u.y.offset]]),
        Variant::NumberRange(r) => json!([float(r.min), float(r.max)]),
        Variant::Tags(tags) => json!(tags.iter().collect::<Vec<_>>()),
        Variant::BinaryString(b) => Value::String(format!("<{} bytes>", AsRef::<[u8]>::as_ref(b).len())),
        Variant::SharedString(s) => Value::String(format!("<{} bytes>", s.data().len())),
        other => short_debug(other),
    }
}

fn get(tree: &dyn Tree, request: &Value, options: GetOptions) -> Result<Value, String> {
    let path = get_str(request, "path").ok_or("get needs path")?;
    let (id, ambiguous) = resolve(tree, path)?;
    let wanted = request.get("properties").and_then(Value::as_array);
    let requested = |name: &str| wanted.is_some_and(|list| list.iter().any(|v| v == name));
    let mut properties = Map::new();
    let mut truncated = Map::new();
    let mut pages = Map::new();
    let mut attribute_info = Map::new();
    let mut next_offset = None;
    let mut missing = Vec::new();
    let mut stored_as = Map::new();
    let mut select = |name: &str| {
        if name.eq_ignore_ascii_case("Source") && !requested(name) {
            return false;
        }
        if properties.contains_key(name) {
            return true;
        }
        if let Some((id, value)) = id.and_then(|id| Some((id, tree.value(id, name)?))) {
            if matches!(name, "Attributes" | "AttributesSerialize") || matches!(value, Variant::Attributes(_)) {
                if !options.decode_attributes && wanted.is_none() {
                    return false;
                }
                let output = attributes::read(&value, options, &mut attribute_info);
                if attribute_info.get("attribute_next_offset").is_some_and(Value::is_number) {
                    next_offset = Some(options.offset + options.max_chars);
                }
                properties.insert(name.to_string(), output);
                return true;
            }
            if let Some(text) = text_of(&value) {
                let (slice, page) = options.page(text);
                if let Some(page) = page {
                    if page["truncated"] == true {
                        next_offset = Some(options.offset + options.max_chars);
                        truncated.insert(name.into(), page["total_chars"].clone());
                    }
                    pages.insert(name.into(), page);
                }
                properties.insert(name.into(), slice);
                return true;
            }
            let kind = match descriptor(tree.class(id), name).map(|descriptor| &descriptor.data_type) {
                Some(DataType::Enum(kind)) => Some(*kind),
                _ => None,
            };
            properties.insert(name.to_string(), render(&value, kind, &|known| target(tree, id, name, known)));
            true
        } else {
            false
        }
    };
    match wanted {
        Some(list) => {
            for name in list.iter().filter_map(Value::as_str) {
                if name == "Name" || name == "ClassName" {
                    continue;
                }
                if select(name) {
                    continue;
                }
                match id.and_then(|id| stored_name(tree, id, name)) {
                    Some(stored) if select(stored) => {
                        stored_as.insert(name.to_owned(), json!(stored));
                    }
                    _ => missing.push(name),
                }
            }
        }
        None => {
            for name in id.map(|id| tree.stored(id)).into_iter().flatten() {
                select(name);
            }
        }
    }
    let mut result = json!({
        "path": path_of(tree, id),
        "name": id.map_or("DataModel", |id| tree.name(id)),
        "class": class_of(tree, id),
        "children": children_of(tree, id).len(),
        "properties": properties,
    });
    if let Some(Variant::String(source)) = id.and_then(|id| tree.value(id, "Source")) {
        result["source_length"] = pages.get("Source")
            .map(|page| page["total_chars"].clone())
            .unwrap_or_else(|| json!(source.chars().count()));
    }
    if options.decode_attributes && attribute_info.is_empty() {
        let selected = wanted.is_none() || requested("Attributes") || requested("AttributesSerialize");
        result["attribute_status"] = json!(if selected { "missing" } else { "not_selected" });
    }
    result.as_object_mut().unwrap().extend(attribute_info);
    if options.paged || next_offset.is_some() {
        result["next_offset"] = json!(next_offset);
        result["pages"] = Value::Object(pages);
    }
    if !truncated.is_empty() {
        result["truncated"] = Value::Object(truncated);
        result["note"] = json!("truncated maps properties to full character counts. Continue with offset=next_offset.");
    }
    if !stored_as.is_empty() {
        result["stored_as"] = Value::Object(stored_as);
    }
    if !missing.is_empty() {
        result["missing"] = json!(missing);
    }
    if ambiguous {
        result["ambiguous"] = json!(true);
    }
    Ok(result)
}

/// The instance and all below it, alone in a DOM that the writers take.
fn copy(tree: &dyn Tree, top: Id) -> (WeakDom, Vec<Ref>) {
    let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
    let root = dom.root_ref();
    let ids: Vec<Id> = below(tree, &[top]).collect();
    let mut refs: HashMap<Id, Ref> = ids.iter().map(|id| (*id, Ref::new())).collect();
    for id in &ids {
        let mut builder = InstanceBuilder::new(tree.class(*id)).with_referent(refs[id]).with_name(tree.name(*id));
        for name in tree.stored(*id) {
            let Some(mut value) = tree.value(*id, name) else { continue };
            // one that leads out of the subtree keeps leading to an instance that is not there
            let mut moved = || tree.reference(*id, name).map(|target| *refs.entry(target).or_insert_with(Ref::new));
            match &value {
                Variant::Ref(_) => value = Variant::Ref(moved().unwrap_or(Ref::none())),
                Variant::Content(content) if matches!(content.value(), ContentType::Object(_)) => {
                    value = moved().map_or(Content::none(), Content::from_referent).into();
                }
                _ => {}
            }
            builder.add_property(name, value);
        }
        let parent = tree.parent(*id).filter(|_| *id != top).map_or(root, |parent| refs[&parent]);
        dom.insert(parent, builder);
    }
    (dom, ids.iter().map(|id| refs[id]).collect())
}

fn export(tree: &dyn Tree, request: &Value) -> Result<Value, String> {
    let path = get_str(request, "path").ok_or("export needs path")?;
    let out = get_str(request, "out").ok_or("export needs out")?;
    let (id, ambiguous) = resolve(tree, path)?;
    let id = id.ok_or("export needs the path of an instance, not the file root")?;
    let format = match format_of(out)? {
        Format::Binary if out.to_ascii_lowercase().ends_with(".rbxm") => Format::Binary,
        Format::Xml if out.to_ascii_lowercase().ends_with(".rbxmx") => Format::Xml,
        _ => return Err("out must end with .rbxm or .rbxmx".into()),
    };
    let (dom, refs) = copy(tree, id);
    if let Some(fault) = tree.fault() {
        return Err(fault.into());
    }
    let file = File::create(out).map_err(|e| format!("cannot create {out}: {e}"))?;
    let mut writer = BufWriter::new(file);
    match format {
        Format::Binary => rbx_binary::to_writer(&mut writer, &dom, &refs[..1]).map_err(|e| format!("cannot encode: {e}"))?,
        Format::Xml => rbx_xml::to_writer_default(&mut writer, &dom, &refs[..1]).map_err(|e| format!("cannot encode: {e}"))?,
    }
    writer.flush().map_err(|e| format!("cannot write {out}: {e}"))?;
    let mut result = json!({
        "out": out,
        "path": path_of(tree, Some(id)),
        "class": tree.class(id),
        "instances": refs.len(),
    });
    if ambiguous {
        result["ambiguous"] = json!(true);
    }
    Ok(result)
}

fn answer(request: &Value, cache: &mut Cache) -> Result<Value, String> {
    let file = get_str(request, "file").ok_or("request needs file")?;
    let action = get_str(request, "action").unwrap_or("tree");
    if !matches!(action, "tree" | "find" | "scan" | "get" | "export" | "run") {
        return Err(format!("unknown action {action:?}: use tree, find, scan, get, export or run"));
    }
    if action == "run" {
        let options = luau_place::Options::parse(request)?;
        let tree = cache.tree(file)?;
        let mut result = luau_place::run(tree, &options, file);
        if let Some(fault) = tree.fault() {
            return Err(fault.into());
        }
        result["file"] = json!(file);
        result["action"] = json!(action);
        return Ok(result);
    }
    if ["code", "script", "args", "timeout"].iter().any(|key| request.get(key).is_some()) {
        return Err("code, script, args and timeout require action=run".into());
    }
    let options = if action == "get" {
        Some(GetOptions::parse(request)?)
    } else {
        if request.get("offset").is_some() || request.get("max_chars").is_some()
            || request.get("decode_attributes").is_some_and(|v| v != false)
        {
            return Err("offset, max_chars and decode_attributes require action=get".into());
        }
        None
    };
    let scanning = if action == "scan" {
        Some(scan::Options::parse(request)?)
    } else if ["pattern", "group_by", "context"].iter().any(|key| request.get(key).is_some()) {
        return Err("pattern, group_by and context require action=scan".into());
    } else {
        None
    };
    let tree = cache.tree(file)?;
    let mut result = match action {
        "tree" => list(tree, request)?,
        "find" => find(tree, request)?,
        "scan" => scan::scan(tree, request, &scanning.unwrap())?,
        "get" => get(tree, request, options.unwrap())?,
        _ => export(tree, request)?,
    };
    if let Some(fault) = tree.fault() {
        return Err(fault.into());
    }
    result["file"] = json!(file);
    result["action"] = json!(action);
    Ok(result)
}

fn run(request: &Value) -> Result<Value, String> {
    answer(request, &mut Cache::default())
}

fn serve(input: impl BufRead, mut output: impl Write) {
    let mut cache = Cache::default();
    let mut say = |line: Value| writeln!(output, "{line}").and_then(|_| output.flush()).is_ok();
    if !say(json!({"ready": "rbx_query"})) {
        return;
    }
    for line in input.lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        let outcome = serde_json::from_str::<Value>(&line)
            .map_err(|e| format!("invalid JSON request: {e}"))
            .and_then(|request| answer(&request, &mut cache));
        if !say(outcome.unwrap_or_else(|error| json!({"error": error}))) {
            break;
        }
    }
}

fn main() {
    if std::env::args().nth(1).as_deref() == Some("--serve") {
        return serve(std::io::stdin().lock(), std::io::stdout().lock());
    }
    let mut input = String::new();
    let outcome = std::io::stdin()
        .read_to_string(&mut input)
        .map_err(|e| format!("cannot read stdin: {e}"))
        .and_then(|_| serde_json::from_str::<Value>(&input).map_err(|e| format!("invalid JSON request: {e}")))
        .and_then(|request| run(&request));
    let mut stdout = std::io::stdout().lock();
    match outcome {
        Ok(result) => {
            let _ = writeln!(stdout, "{result}");
            if result.get("error").is_some() {
                let _ = stdout.flush();
                std::process::exit(1);
            }
        }
        Err(error) => {
            let _ = writeln!(stdout, "{}", json!({"error": error}));
            let _ = stdout.flush();
            std::process::exit(1);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rbx_dom_weak::InstanceBuilder;
    use rbx_dom_weak::types::{Attributes, BinaryString, CFrame, Color3, ColorSequence, ColorSequenceKeypoint, Vector3};

    fn sample() -> WeakDom {
        let map = InstanceBuilder::new("Model")
            .with_name("Map")
            .with_child(
                InstanceBuilder::new("Part")
                    .with_name("Door")
                    .with_property("Size", Vector3::new(4.0, 7.0, 0.5))
                    .with_property("Color", Color3::new(1.0, 0.5, 0.0))
                    .with_property("Anchored", true)
                    .with_property(
                        "CFrame",
                        CFrame::new(
                            Vector3::new(1.0, 2.0, 3.0),
                            // 90 degrees around Y
                            Matrix3::new(
                                Vector3::new(0.0, 0.0, 1.0),
                                Vector3::new(0.0, 1.0, 0.0),
                                Vector3::new(-1.0, 0.0, 0.0),
                            ),
                        ),
                    ),
            )
            .with_child(InstanceBuilder::new("Part").with_name("Door"))
            .with_child(InstanceBuilder::new("Folder").with_name("My.Dotted").with_child(InstanceBuilder::new("Part").with_name("Inner")))
            .with_child(
                InstanceBuilder::new("Script")
                    .with_name("Logic")
                    .with_property("Source", "x".repeat(STRING_LIMIT + 5)),
            );
        let workspace = InstanceBuilder::new("Workspace").with_name("Workspace").with_child(map);
        let storage = InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage");
        WeakDom::new(InstanceBuilder::new("DataModel").with_children([workspace, storage]))
    }

    fn temp(name: &str) -> String {
        let directory = std::env::temp_dir().join(format!("rbx_query_test_{}", std::process::id()));
        std::fs::create_dir_all(&directory).unwrap();
        directory.join(name).to_string_lossy().into_owned()
    }

    fn written(name: &str) -> String {
        let dom = sample();
        let path = temp(name);
        let file = BufWriter::new(File::create(&path).unwrap());
        rbx_binary::to_writer(file, &dom, dom.root().children()).unwrap();
        path
    }

    #[test]
    fn resolves_paths_with_duplicates_and_dotted_names() {
        let dom = Dom::new(sample());
        let (door, ambiguous) = resolve(&dom, "Workspace.Map.Door").unwrap();
        assert!(ambiguous);
        assert!(dom.value(door.unwrap(), "Size").is_some());
        let (inner, ambiguous) = resolve(&dom, "Workspace.Map.My.Dotted.Inner").unwrap();
        assert!(!ambiguous);
        assert_eq!(path_of(&dom, inner), "Workspace.Map.My.Dotted.Inner");
        assert!(resolve(&dom, "Workspace.Nope").unwrap_err().contains("Nope"));
    }

    #[test]
    fn a_path_that_a_query_gave_leads_back_to_its_instance() {
        let named = |name: &str| InstanceBuilder::new("Folder").with_name(name);
        let dom = Dom::new(WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            named("Plane"), named("Plane.010").with_child(named("Bolt")), named("Plane.0"),
            named("Crate"), named("Crate").with_child(named("Lid")),
            named("Lamp").with_child(named("Off")), named("Lamp "),
            named("Rock").with_child(named("2")), named("Rock.2"),
        ])));
        let read = |path: &str| resolve(&dom, path).map(|(id, ambiguous)| (id.unwrap(), ambiguous));
        for id in 0..dom.len() as Id {
            let path = path_of(&dom, Some(id));
            let (found, ambiguous) = read(&path).unwrap();
            assert!(found == id || ambiguous, "{path:?} led to {:?} with no warning", path_of(&dom, Some(found)));
        }
        assert_eq!(read("Plane.010.Bolt"), read(" Plane.010.Bolt "));
        assert!(!read("Plane.010").unwrap().1);
        assert!(read("Crate.Lid").unwrap().1);
        // the shortest names are still the first choice
        let (rock, ambiguous) = read("Rock.2").unwrap();
        assert!(ambiguous && dom.parent(rock).is_some());
        assert_eq!(read("Plane.010.Nut").unwrap_err(), "no instance named \"Nut\" under Plane.010");
        assert_eq!(read("Nope.Nut").unwrap_err(), "no instance named \"Nope\" under the file root");
    }

    #[test]
    fn orientation_matches_roblox_degrees() {
        let m = Matrix3::new(Vector3::new(0.0, 0.0, 1.0), Vector3::new(0.0, 1.0, 0.0), Vector3::new(-1.0, 0.0, 0.0));
        let [x, y, z] = orientation(&m);
        assert!(x.abs() < 1e-4 && (y - 90.0).abs() < 1e-4 && z.abs() < 1e-4);
    }

    #[test]
    fn tree_find_get_on_a_binary_file() {
        let file = written("place.rbxl");
        let roots = run(&json!({"file": file, "action": "tree", "depth": 1})).unwrap();
        let names: Vec<_> = roots["nodes"].as_array().unwrap().iter().map(|n| n["path"].as_str().unwrap().to_string()).collect();
        assert_eq!(names, ["Workspace", "ReplicatedStorage"]);

        let limited = run(&json!({"file": file, "action": "tree", "path": "Workspace", "depth": 5, "limit": 2})).unwrap();
        assert_eq!(limited["nodes"].as_array().unwrap().len(), 2);
        assert_eq!(limited["truncated"], json!(true));
        assert_eq!(limited["nodes"][1]["path"], json!("Workspace.Map.Door"));

        let found = run(&json!({"file": file, "action": "find", "name": "DOOR", "class": "Part"})).unwrap();
        assert_eq!(found["total"], json!(2));
        let none = run(&json!({"file": file, "action": "find", "class": "Part", "under": "ReplicatedStorage"})).unwrap();
        assert_eq!(none["total"], json!(0));

        let door = run(&json!({"file": file, "action": "get", "path": "Workspace.Map.Door"})).unwrap();
        assert_eq!(door["ambiguous"], json!(true));
        assert_eq!(door["properties"]["Size"], json!([4.0, 7.0, 0.5]));
        // binary files store Part.Color as Color3uint8
        assert_eq!(door["properties"]["Color"], json!([255, 128, 0]));
        assert_eq!(door["properties"]["Anchored"], json!(true));
        assert_eq!(door["properties"]["CFrame"]["position"], json!([1.0, 2.0, 3.0]));
        assert_eq!(door["properties"]["CFrame"]["orientation"], json!([0.0, 90.0, 0.0]));

        let some = run(&json!({"file": file, "action": "get", "path": "Workspace.Map.Door", "properties": ["Size", "Bogus"]})).unwrap();
        assert_eq!(some["properties"].as_object().unwrap().len(), 1);
        assert_eq!(some["missing"], json!(["Bogus"]));

        let summary = run(&json!({"file":file, "action":"get", "path":"Workspace.Map.Logic"})).unwrap();
        assert!(summary["properties"].get("Source").is_none());
        assert_eq!(summary["source_length"], STRING_LIMIT + 5);
        let script = run(&json!({"file":file, "action":"get", "path":"Workspace.Map.Logic","properties":["Source"]})).unwrap();
        assert_eq!(script["properties"]["Source"].as_str().unwrap().len(), STRING_LIMIT);
        assert_eq!(script["source_length"], json!(STRING_LIMIT + 5));
        assert_eq!(script["truncated"]["Source"], json!(STRING_LIMIT + 5));
        assert_eq!(script["next_offset"], STRING_LIMIT);
    }

    #[test]
    fn pages_reassemble_exact_source_on_the_cached_dom() {
        let source = format!("{}🪐e\u{301}中文\r\nz", "á".repeat(STRING_LIMIT - 1));
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_child(
            InstanceBuilder::new("ModuleScript").with_name("Text").with_property("Source", source.clone()),
        ));
        let path = temp("unicode.rbxl");
        rbx_binary::to_writer(File::create(&path).unwrap(), &dom, dom.root().children()).unwrap();
        let mut cache = Cache::default();
        let mut query = json!({"file":path,"action":"get","path":"Text","properties":["Source"]});
        let mut combined = String::new();
        loop {
            let response = answer(&query, &mut cache).unwrap();
            let page = &response["pages"]["Source"];
            assert_eq!(page["offset"], combined.chars().count());
            assert_eq!(page["total_chars"], source.chars().count());
            let slice = response["properties"]["Source"].as_str().unwrap();
            assert_eq!(page["returned_chars"], slice.chars().count());
            combined.push_str(slice);
            assert_eq!(page["next_offset"], response["next_offset"]);
            if response["next_offset"].is_null() {
                assert_eq!(page["truncated"], false);
                break;
            }
            assert_eq!(page["truncated"], true);
            assert_eq!(response["next_offset"], combined.chars().count());
            assert!(!slice.is_empty());
            query["offset"] = response["next_offset"].clone();
            query["max_chars"] = json!(1);
        }
        assert_eq!(cache.loads, 1);
        assert_eq!(combined, source);
        for offset in [source.chars().count(), MAX_OFFSET] {
            query["offset"] = json!(offset);
            let page = answer(&query, &mut cache).unwrap();
            assert_eq!(page["properties"]["Source"], "");
            assert_eq!(page.get("next_offset"), Some(&Value::Null));
        }
        query["properties"] = json!([]);
        let summary = answer(&query, &mut cache).unwrap();
        assert_eq!(summary["properties"], json!({}));
        assert_eq!(summary["pages"], json!({}));
    }

    #[test]
    fn paging_is_per_string_and_respects_stored_names() {
        let file = settings("paged-alias.rbxl", "12:34:56");
        let result = run(&json!({"file":file, "path":"Lighting", "action":"get", "properties":["ClockTime"],
            "offset":3, "max_chars":2})).unwrap();
        assert_eq!(result["properties"]["TimeOfDay"], "34");
        assert_eq!(result["stored_as"]["ClockTime"], "TimeOfDay");
        assert_eq!(result["truncated"]["TimeOfDay"], 8);
        assert_eq!(result["next_offset"], 5);
        let options = GetOptions::parse(&json!({"max_chars":MAX_CHARS})).unwrap();
        let (_, page) = options.page(&"é".repeat(MAX_CHARS));
        assert_eq!(page.unwrap()["truncated"], false);

        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_child(
            InstanceBuilder::new("Folder").with_name("Test")
                .with_property("First", "🐱ab")
                .with_property("Second", "βçde")
                .with_property("Source", "hidden"),
        ));
        let dom = Dom::new(dom);
        let first = inspect(&dom, json!({"offset":1,"max_chars":2,"decode_attributes":true}));
        assert_eq!(first["properties"], json!({"First":"ab","Second":"çd"}));
        assert_eq!(first["truncated"], json!({"Second":4}));
        assert_eq!(first["pages"]["First"]["truncated"], false);
        assert_eq!(first["pages"]["Second"]["next_offset"], 3);
        assert_eq!(first["attribute_status"], "missing");
        let last = inspect(&dom, json!({"offset":first["next_offset"],"max_chars":2}));
        assert_eq!(last["properties"], json!({"First":"","Second":"e"}));
        assert_eq!(last.get("next_offset"), Some(&Value::Null));
    }

    #[test]
    fn invalid_controls_are_rejected_before_opening_or_exporting() {
        for (key, invalid) in [
            ("offset", json!([-1,MAX_OFFSET+1,false,0.5,null,"10"])),
            ("max_chars", json!([0,-1,MAX_CHARS+1,true,1.0,null,"1"])),
            ("decode_attributes", json!([0,1,"true",{},[],null])),
            ("properties", json!(["Source",[1],[null],{},false])),
        ] {
            for v in invalid.as_array().unwrap() {
                let mut request = json!({"action":"get","file":"absent.rbxl","path":"Test"});
                request[key] = v.clone();
                assert!(run(&request).unwrap_err().contains(key));
            }
        }
        for action in ["tree", "find", "export"] {
            let request = json!({"file":"absent.rbxl","action":action,"offset":0});
            assert!(run(&request).unwrap_err().contains("require action=get"));
        }
    }

    fn attribute_dom(value: impl Into<Variant>) -> WeakDom {
        WeakDom::new(InstanceBuilder::new("DataModel").with_child(
            InstanceBuilder::new("Folder").with_name("Test").with_property("Attributes", value),
        ))
    }

    fn inspect(tree: &dyn Tree, args: Value) -> Value {
        let mut request = json!({"path":"Test","action":"get"});
        request.as_object_mut().unwrap().extend(args.as_object().unwrap().clone());
        get(tree, &request, GetOptions::parse(&request).unwrap()).unwrap()
    }

    #[test]
    fn only_requested_attributes_decode_and_utf8_text_can_continue() {
        let attrs = Attributes::new()
            .with("Label", "🌎ábc")
            .with("Visible", true)
            .with("Size", Vector3::new(1., 2., 3.))
            .with("Colors", ColorSequence { keypoints: vec![
                ColorSequenceKeypoint::new(0., Color3::new(1., 0., 0.)),
                ColorSequenceKeypoint::new(1., Color3::new(0., 1., 0.)),
            ] });
        let dom = attribute_dom(attrs);
        let mut binary = Vec::new();
        rbx_binary::to_writer(&mut binary, &dom, dom.root().children()).unwrap();
        let mut xml = Vec::new();
        rbx_xml::to_writer_default(&mut xml, &dom, dom.root().children()).unwrap();
        let saved: [Box<dyn Tree>; 3] = [
            Box::new(Dom::new(rbx_binary::from_reader(binary.as_slice()).unwrap())),
            Box::new(Dom::new(rbx_xml::from_reader_default(xml.as_slice()).unwrap())),
            Box::new(Place::open(binary).unwrap()),
        ];
        for saved in saved {
            let saved = saved.as_ref();
            assert!(inspect(saved, json!({}))["properties"].get("Attributes").is_none());
            let skipped = inspect(saved, json!({"properties":["Name"],"decode_attributes":true}));
            assert_eq!(skipped["attribute_status"], "not_selected");
            let raw = inspect(saved, json!({"properties":["Attributes"]}));
            assert_eq!(raw["properties"]["Attributes"]["Label"], "<8 bytes>");
            let first = inspect(saved, json!({"properties":["AttributesSerialize"],"decode_attributes":true,"max_chars":2}));
            assert_eq!(first["stored_as"]["AttributesSerialize"], "Attributes");
            assert_eq!(first["attribute_status"], "ok");
            let values = &first["properties"]["Attributes"];
            assert_eq!(values["Label"], json!({"type":"String","value":"🌎á"}));
            assert_eq!(values["Visible"], json!({"type":"Bool","value":true}));
            assert_eq!(values["Size"], json!({"type":"Vector3","value":[1.0,2.0,3.0]}));
            assert_eq!(values["Colors"]["type"], "ColorSequence");
            assert_eq!(values["Colors"]["value"]["keypoints"][1]["color"], json!([0.0,1.0,0.0]));
            assert_eq!(first["attribute_pages"]["Label"]["total_chars"], 4);
            assert_eq!(first["next_offset"], 2);
            let last = inspect(saved, json!({"decode_attributes":true,"offset":first["next_offset"]}));
            assert_eq!(last["properties"]["Attributes"]["Label"]["value"], "bc");
            assert_eq!(last.get("next_offset"), Some(&Value::Null));
        }
    }

    #[test]
    fn unknown_or_malformed_attributes_do_not_expose_binary_data() {
        // Truncated count and an unknown type byte after a one-character key.
        for blob in ["AQ==", "AQAAAAEAAABB/w=="] {
            let xml = format!(r#"<roblox version="4"><Item class="Folder" referent="RBX1">
                <Properties><string name="Name">Test</string>
                <BinaryString name="AttributesSerialize">{blob}</BinaryString></Properties>
                </Item></roblox>"#);
            let dom = Dom::new(rbx_xml::from_str_default(&xml).unwrap());
            let result = inspect(&dom, json!({"decode_attributes":true}));
            assert_eq!(result["attribute_status"], "invalid_or_unsupported");
            assert_eq!(result["properties"].get("Attributes"), Some(&Value::Null));
            assert!(!result.to_string().contains(blob));
        }
        let attrs = Attributes::new().with("Reference", Ref::none()).with("Broken", BinaryString::from(vec![255]))
            .with("InvalidNumber", f64::NAN).with("Valid", true);
        let result = inspect(&Dom::new(attribute_dom(attrs)), json!({"decode_attributes":true}));
        assert_eq!(result["attribute_status"], "partial");
        let entries = &result["properties"]["Attributes"];
        assert_eq!(entries["Reference"]["error"], "unsupported_type");
        assert_eq!(entries["Broken"]["error"], "invalid_utf8");
        assert!(entries["Broken"].get("value").is_none());
        assert_eq!(entries["InvalidNumber"]["error"], "non_finite");
        assert_eq!(entries["Valid"]["value"], true);
    }

    #[test]
    fn attribute_limits_are_reported_without_returning_a_misleading_prefix() {
        let mut many = Attributes::new();
        for index in 0..65 {
            many.insert(format!("A{index}"), true.into());
        }
        for attrs in [
            many,
            Attributes::new().with("a".repeat(257), true),
            Attributes::new().with("A", "🧭".repeat(9000)),
        ] {
            let reply = inspect(&Dom::new(attribute_dom(attrs)), json!({"decode_attributes":true,"max_chars":16000}));
            assert_eq!(reply["attribute_status"], "limit_exceeded");
            assert_eq!(reply["properties"]["Attributes"], Value::Null);
        }
        let points = vec![ColorSequenceKeypoint::new(0., Color3::new(1., 0., 0.)); 65];
        let attrs = Attributes::new().with("Long", "a".repeat(1_048_577)).with("Seq", ColorSequence { keypoints:points });
        let result = inspect(&Dom::new(attribute_dom(attrs)), json!({"decode_attributes":true}));
        assert_eq!(result["attribute_status"], "partial");
        for name in ["Long", "Seq"] {
            assert_eq!(result["properties"]["Attributes"][name]["error"], "limit_exceeded");
        }
    }

    #[test]
    fn export_writes_a_loadable_subtree() {
        let file = written("export-source.rbxl");
        let out = temp("map.rbxm");
        let result = run(&json!({"file": file, "action": "export", "path": "Workspace.Map", "out": out})).unwrap();
        assert_eq!(result["instances"], json!(6));
        let model = run(&json!({"file": out, "action": "tree", "depth": 1})).unwrap();
        assert_eq!(model["nodes"][0]["path"], json!("Map"));
        let xml_out = temp("map.rbxmx");
        run(&json!({"file": file, "action": "export", "path": "Workspace.Map", "out": xml_out})).unwrap();
        let reread = run(&json!({"file": xml_out, "action": "find", "class": "Script"})).unwrap();
        assert_eq!(reread["matches"][0]["path"], json!("Map.Logic"));
    }

    #[test]
    fn an_export_is_the_one_that_the_whole_decoded_file_gives() {
        let (door, frame) = (Ref::new(), Ref::new());
        let weld = |name: &str, to: Ref| {
            InstanceBuilder::new("WeldConstraint").with_name(name).with_property("Part0", to).with_property("Part1", frame)
        };
        let map = InstanceBuilder::new("Model").with_name("Map").with_property("PrimaryPart", door).with_children([
            InstanceBuilder::new("Part").with_name("Door").with_referent(door).with_property("Transparency", 0.5f32),
            weld("In", door), weld("Out", frame),
        ]);
        let outside = InstanceBuilder::new("Part").with_name("Frame").with_referent(frame);
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([outside, map]));
        let path = temp("export-refs.rbxl");
        rbx_binary::to_writer(File::create(&path).unwrap(), &dom, dom.root().children()).unwrap();
        let whole = rbx_binary::from_reader(File::open(&path).unwrap()).unwrap();
        let top = &whole.root().children()[1..];
        let (mut binary, mut xml) = (Vec::new(), Vec::new());
        rbx_binary::to_writer(&mut binary, &whole, top).unwrap();
        rbx_xml::to_writer_default(&mut xml, &whole, top).unwrap();
        for (name, expected) in [("refs.rbxm", binary), ("refs.rbxmx", xml)] {
            let out = temp(name);
            let done = run(&json!({"file": path, "action": "export", "path": "Map", "out": out})).unwrap();
            assert_eq!(done["instances"], 4);
            assert!(std::fs::read(&out).unwrap() == expected, "{name}");
        }
    }

    #[test]
    fn a_file_that_only_rbx_binary_takes_is_still_answered() {
        let path = written("orphan.rbxl");
        let bytes = std::fs::read(&path).unwrap();
        // the last block before END lists the parents; one instance less in it is an orphan
        let at = bytes.windows(4).rposition(|name| name == b"PRNT").unwrap();
        let dom = sample();
        let count = dom.descendants().count() as u32 - 1;
        let mut parents = vec![0u8];
        parents.extend((count - 1).to_le_bytes());
        // 0, 1, 2... below nothing
        for first in [0u8, 1] {
            let row = |id: u32| if id == 0 { first } else if first == 0 { 2 } else { 0 };
            parents.extend(std::iter::repeat_n(0, 3 * (count as usize - 1)));
            parents.extend((0..count - 1).map(row));
        }
        let mut changed = bytes[..at].to_vec();
        changed.extend(b"PRNT\0\0\0\0");
        changed.extend((parents.len() as u32).to_le_bytes());
        changed.extend([0; 4]);
        changed.extend(parents);
        changed.extend(b"END\0\0\0\0\0\x09\0\0\0\0\0\0\0</roblox>");
        std::fs::write(&path, changed).unwrap();
        assert!(matches!(Place::open(std::fs::read(&path).unwrap()), Err(Refusal::Unusual)));
        let all = run(&json!({"file": path, "action": "tree", "depth": 9})).unwrap();
        assert_eq!(all["nodes"].as_array().unwrap().len(), count as usize - 1, "{all}");
        std::fs::write(&path, &bytes[..bytes.len() / 2]).unwrap();
        assert!(run(&json!({"file": path, "action": "tree"})).unwrap_err().starts_with("cannot decode binary place or model"));
    }

    #[test]
    fn a_property_that_cannot_be_decoded_spoils_only_the_answers_that_need_it() {
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_child(
            InstanceBuilder::new("Part").with_name("Ball").with_property("Transparency", 0.5f32)
                .with_property("CFrame", CFrame::new(Vector3::new(1.0, 2.0, 3.0), Matrix3::identity())),
        ));
        let path = temp("rotation.rbxl");
        rbx_binary::Serializer::new().compression_type(rbx_binary::CompressionType::None)
            .serialize(File::create(&path).unwrap(), &dom, dom.root().children()).unwrap();
        let mut bytes = std::fs::read(&path).unwrap();
        let at = bytes.windows(7).position(|name| name == b"CFrame\x10").unwrap() + 7;
        // no rotation has this number
        bytes[at] = 1;
        std::fs::write(&path, bytes).unwrap();
        let mut cache = Cache::default();
        let mut ask = |properties: Value| answer(&json!({"file": path, "action": "get", "path": "Ball", "properties": properties}), &mut cache);
        assert_eq!(ask(json!(["Transparency"])).unwrap()["properties"]["Transparency"], 0.5);
        assert!(ask(json!(["CFrame"])).unwrap_err().starts_with("cannot decode binary place or model"));
        assert_eq!(ask(json!(["Transparency"])).unwrap()["properties"]["Transparency"], 0.5);
    }

    fn settings(name: &str, hour: &str) -> String {
        use rbx_dom_weak::types::Enum;
        let lighting = InstanceBuilder::new("Lighting").with_name("Lighting").with_property("TimeOfDay", hour);
        let lamp = InstanceBuilder::new("Part")
            .with_name("Lamp")
            .with_property("Material", Enum::from_u32(288))
            .with_property("Shape", Enum::from_u32(4_000_000))
            .with_property("CFrame", CFrame::new(Vector3::new(1.0, 2.0, 3.0), Matrix3::identity()));
        let workspace = InstanceBuilder::new("Workspace").with_name("Workspace").with_child(lamp);
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([workspace, lighting]));
        let path = temp(name);
        let file = BufWriter::new(File::create(&path).unwrap());
        rbx_binary::to_writer(file, &dom, dom.root().children()).unwrap();
        path
    }

    #[test]
    fn enum_values_are_named() {
        let file = settings("enums.rbxl", "14:30:00");
        let lamp = run(&json!({"file": file, "action": "get", "path": "Workspace.Lamp", "properties": ["Material", "Shape"]})).unwrap();
        assert_eq!(lamp["properties"]["Material"], json!("Enum.Material.Neon"), "{lamp}");
        assert_eq!(lamp["properties"]["Shape"], json!(4_000_000), "{lamp}");
        assert_eq!(enum_item(Some("NoSuchEnum"), 1), json!(1));
        assert_eq!(enum_item(None, 1), json!(1));
    }

    #[test]
    fn a_name_the_file_does_not_store_answers_with_the_one_it_does() {
        let file = settings("stored.rbxl", "14:30:00");
        let lighting = run(&json!({"file": file, "action": "get", "path": "Lighting", "properties": ["ClockTime", "Bogus"]})).unwrap();
        assert_eq!(lighting["properties"], json!({"TimeOfDay": "14:30:00"}), "{lighting}");
        assert_eq!(lighting["stored_as"], json!({"ClockTime": "TimeOfDay"}), "{lighting}");
        assert_eq!(lighting["missing"], json!(["Bogus"]), "{lighting}");
        let lamp = run(&json!({"file": file, "action": "get", "path": "Workspace.Lamp", "properties": ["Position", "CFrame"]})).unwrap();
        assert_eq!(lamp["properties"]["CFrame"]["position"], json!([1.0, 2.0, 3.0]), "{lamp}");
        assert_eq!(lamp["stored_as"], json!({"Position": "CFrame"}), "{lamp}");
        assert!(lamp.get("missing").is_none(), "{lamp}");
        let plain = run(&json!({"file": file, "action": "get", "path": "Lighting", "properties": ["TimeOfDay"]})).unwrap();
        assert!(plain.get("stored_as").is_none(), "{plain}");
    }

    #[test]
    fn a_file_is_read_once_until_it_changes() {
        let file = settings("cached.rbxl", "14:30:00");
        let mut cache = Cache::default();
        let hour = |cache: &mut Cache| answer(&json!({"file": file, "action": "get", "path": "Lighting"}), cache).unwrap()["properties"]["TimeOfDay"].clone();
        assert_eq!(hour(&mut cache), json!("14:30:00"));
        answer(&json!({"file": file, "action": "tree"}), &mut cache).unwrap();
        assert_eq!(cache.loads, 1);
        // rewritten with another size, so the cache must reload
        settings("cached.rbxl", "6:00");
        assert_eq!(hour(&mut cache), json!("6:00"));
        assert_eq!(cache.loads, 2);
        assert!(answer(&json!({"file": temp("absent.rbxl"), "action": "tree"}), &mut cache).unwrap_err().contains("cannot open"));
        assert_eq!(hour(&mut cache), json!("6:00"));
    }

    #[test]
    fn a_server_answers_a_line_for_each_line() {
        let file = settings("served.rbxl", "14:30:00");
        let requests = format!("{}\n\nnot json\n{}\n", json!({"file": file, "action": "find", "class": "Part"}), json!({"file": file, "action": "nope"}));
        let mut output = Vec::new();
        serve(requests.as_bytes(), &mut output);
        let lines: Vec<Value> = String::from_utf8(output).unwrap().lines().map(|line| serde_json::from_str(line).unwrap()).collect();
        assert_eq!(lines.len(), 4, "{lines:?}");
        assert_eq!(lines[0], json!({"ready": "rbx_query"}));
        assert_eq!(lines[1]["matches"][0]["path"], json!("Workspace.Lamp"));
        assert!(lines[2]["error"].as_str().unwrap().contains("invalid JSON"));
        assert!(lines[3]["error"].as_str().unwrap().contains("unknown action"));
    }

    #[test]
    fn errors_are_reported() {
        assert!(run(&json!({"file": "x.txt", "action": "tree"})).unwrap_err().contains("extension"));
        let file = written("errors.rbxl");
        assert!(run(&json!({"file": file, "action": "nope"})).unwrap_err().contains("unknown action"));
        assert!(run(&json!({"file": file, "action": "find"})).unwrap_err().contains("name"));
        assert!(run(&json!({"file": file, "action": "export", "path": "Workspace", "out": "x.rbxl"})).is_err());
    }
}
