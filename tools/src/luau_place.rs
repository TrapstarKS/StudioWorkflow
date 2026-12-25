//! `run`: a read-only Luau script over a place file. The API that the script sees is in place_api.luau.
use crate::tree::{Id, Tree};
use mlua::chunk::Compiler;
use mlua::{Error, LightUserData, Lua, LuaString, MultiValue, Table, Value, Vector, VmState};
use rbx_dom_weak::types::{BrickColor, ContentType, PhysicalProperties, Variant, VariantType};
use rbx_reflection::{DataType, PropertyKind, PropertySerialization};
use serde_json::{Map, json};
use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::ffi::c_void;
use std::rc::Rc;
use std::sync::mpsc::{RecvTimeoutError, channel};
use std::time::{Duration, Instant};

const API: &str = include_str!("place_api.luau");
const EXIT: &str = "the script called process.exit";
const MEMORY: usize = 256 * 1024 * 1024;
const SECONDS: u64 = 20;
const MAX_SECONDS: usize = 50;
const MAX_SCRIPT: u64 = 2 * 1024 * 1024;
const DEPTH: usize = 64;
// about what one value of a JSON tree takes in memory
const JSON_VALUE: usize = 64;
// how often the watchdog has the VM check its time and memory
const TICK: Duration = Duration::from_millis(20);

pub struct Options {
    code: String,
    args: Vec<String>,
    limit: Duration,
    offset: usize,
    max_chars: usize,
}

impl Options {
    pub fn parse(request: &serde_json::Value) -> Result<Self, String> {
        let text = |key: &str| match request.get(key) {
            None => Ok(None),
            Some(value) => value.as_str().filter(|s| !s.is_empty()).map(Some).ok_or(format!("{key} must be a text")),
        };
        let code = match (text("code")?, text("script")?) {
            (Some(code), None) => code.to_owned(),
            (None, Some(path)) => {
                let size = std::fs::metadata(path).map_err(|e| format!("cannot open {path}: {e}"))?.len();
                if size > MAX_SCRIPT {
                    return Err(format!("{path} has {size} bytes and a script holds {MAX_SCRIPT} at most"));
                }
                std::fs::read_to_string(path).map_err(|e| format!("cannot read {path}: {e}"))?
            }
            _ => return Err("run needs code (Luau text) or script (a .luau file), one of them".into()),
        };
        let args = match request.get("args") {
            None => Vec::new(),
            Some(list) => list.as_array().and_then(|list| list.iter().map(|v| v.as_str().map(str::to_owned)).collect())
                .ok_or("args must be a list of texts")?,
        };
        Ok(Self {
            // Luau refuses the mark that Windows PowerShell writes at the start of a UTF-8 file
            code: code.strip_prefix('\u{feff}').map(str::to_owned).unwrap_or(code),
            args,
            limit: Duration::from_secs(crate::bounded(request, "timeout", SECONDS as usize, 1, MAX_SECONDS)? as u64),
            offset: crate::bounded(request, "offset", 0, 0, crate::MAX_OFFSET)?,
            max_chars: crate::bounded(request, "max_chars", crate::MAX_CHARS, 1, crate::MAX_CHARS)?,
        })
    }
}

// Keeps one page of what the script writes and counts the rest.
struct Output {
    text: String,
    total: usize,
    from: usize,
    to: usize,
}

impl Output {
    fn write(&mut self, text: &str) {
        let start = self.total;
        self.total += text.chars().count();
        if start < self.to && self.total > self.from {
            self.text.extend(text.chars().skip(self.from.saturating_sub(start)).take(self.to - start.max(self.from)));
        }
    }
}

// How a property name of the script reads from the file.
struct Property {
    // the name itself, then the ones that files keep it under
    names: Vec<String>,
    enumeration: Option<&'static str>,
    wants: Option<VariantType>,
    default: Option<&'static Variant>,
}

struct Script<'a> {
    tree: &'a dyn Tree,
    // the top of a model has no Parent
    is_place: bool,
    properties: RefCell<HashMap<&'a str, HashMap<String, Rc<Property>>>>,
    ancestry: RefCell<HashMap<&'a str, HashMap<Vec<u8>, bool>>>,
    items: RefCell<HashMap<(&'static str, u32), Option<&'static str>>>,
    // when the script is late, and the bytes that its JSON may still take: neither passes through the VM
    deadline: Instant,
    json_left: Cell<usize>,
}

fn classes(class: &str) -> impl Iterator<Item = &'static rbx_reflection::ClassDescriptor<'static>> {
    let database = rbx_reflection_database::get_bundled();
    database.classes.get(class).into_iter().flat_map(|class| database.superclasses_iter(class))
}

fn handle(id: Option<Id>) -> LightUserData {
    LightUserData(id.map_or(0, |id| id as usize + 1) as *mut c_void)
}

fn light(found: Option<Id>) -> Option<LightUserData> {
    found.map(|id| handle(Some(id)))
}

// None is the DataModel
fn id_of(value: LightUserData) -> Option<Id> {
    (value.0 as usize).checked_sub(1).map(|id| id as Id)
}

fn text(lua: &Lua, value: impl AsRef<[u8]>) -> mlua::Result<Value> {
    Ok(Value::String(lua.create_string(value)?))
}

fn number(value: impl Into<f64>) -> Value {
    Value::Number(value.into())
}

fn plain(value: Value) -> Vec<Value> {
    vec![Value::Nil, value]
}

fn short(value: f64) -> String {
    let (narrow, whole) = (value as f32, value.to_string());
    // A property of 0.1 is 0.10000000149011612 as an f64. A number that the script wrote itself, such as 200000.125,
    // can also be an exact f32, and then its shorter f32 text would be another number.
    let digits = whole.trim_start_matches(['-', '0', '.']).bytes().filter(u8::is_ascii_digit).count();
    if digits > 15 && f64::from(narrow) == value { narrow.to_string() } else { whole }
}

impl<'a> Script<'a> {
    fn children(&self, id: Option<Id>) -> &'a [Id] {
        id.map_or_else(|| self.tree.roots(), |id| self.tree.children(id))
    }

    fn class(&self, id: Option<Id>) -> &'a str {
        id.map_or("DataModel", |id| self.tree.class(id))
    }

    fn name(&self, id: Option<Id>) -> &'a str {
        id.map_or("DataModel", |id| self.tree.name(id))
    }

    fn parent(&self, id: Option<Id>) -> Option<LightUserData> {
        match self.tree.parent(id?) {
            None if !self.is_place => None,
            parent => Some(handle(parent)),
        }
    }

    // a class inherits from itself; the file may hold a class that this build does not know
    fn is_a(&self, id: Option<Id>, wanted: &[u8]) -> bool {
        let class = self.class(id);
        let mut known = self.ancestry.borrow_mut();
        let known = known.entry(class).or_default();
        if let Some(answer) = known.get(wanted) {
            return *answer;
        }
        let answer = class.as_bytes() == wanted || wanted == b"Instance" || wanted == b"Object"
            || classes(class).any(|class| class.name.as_bytes() == wanted);
        known.insert(wanted.to_vec(), answer);
        answer
    }

    fn walk(&self, under: Option<Id>, mut visit: impl FnMut(Id)) {
        let mut stack: Vec<Id> = self.children(under).iter().rev().copied().collect();
        while let Some(id) = stack.pop() {
            visit(id);
            stack.extend(self.tree.children(id).iter().rev());
        }
    }

    // level by level when recursive, as Lune does
    fn first(&self, under: Option<Id>, recursive: bool, matches: impl Fn(Id) -> bool) -> Option<Id> {
        let found = self.children(under).iter().copied().find(|id| matches(*id));
        if found.is_some() || !recursive {
            return found;
        }
        let mut level: Vec<Id> = self.children(under).to_vec();
        while !level.is_empty() {
            level = level.iter().flat_map(|id| self.tree.children(*id)).copied().collect();
            if let Some(found) = level.iter().find(|id| matches(**id)) {
                return Some(*found);
            }
        }
        None
    }

    fn ancestors(&self, id: Option<Id>) -> impl Iterator<Item = Id> {
        std::iter::successors(id.and_then(|id| self.tree.parent(id)), |id| self.tree.parent(*id))
    }

    fn path(&self, id: Option<Id>) -> String {
        let mut names: Vec<&str> = std::iter::once(self.name(id)).chain(self.ancestors(id).map(|id| self.tree.name(id))).collect();
        names.reverse();
        names.join(".")
    }

    fn service(&self, name: &[u8]) -> Option<Id> {
        let roots = self.tree.roots();
        roots.iter().find(|id| self.tree.class(**id).as_bytes() == name)
            .or_else(|| roots.iter().find(|id| self.tree.name(**id).as_bytes() == name)).copied()
    }

    fn property(&self, class: &'a str, key: &str) -> Rc<Property> {
        if let Some(found) = self.properties.borrow().get(class).and_then(|names| names.get(key)) {
            return found.clone();
        }
        let descriptor = classes(class).find_map(|class| class.properties.get(key));
        let mut names = vec![key.to_owned()];
        let mut add = |name: &str| {
            if !names.iter().any(|known| known == name) {
                names.push(name.to_owned());
            }
        };
        let canonical = match descriptor.map(|property| &property.kind) {
            Some(PropertyKind::Alias { alias_for }) => {
                add(alias_for);
                *alias_for
            }
            _ => key,
        };
        // the name that files use, then the names this one took over from
        for class in classes(class) {
            for (name, property) in &class.properties {
                match &property.kind {
                    PropertyKind::Alias { alias_for } if *alias_for == canonical => add(name),
                    PropertyKind::Canonical { serialization } => match serialization {
                        PropertySerialization::SerializesAs(stored) if *name == canonical => add(stored),
                        PropertySerialization::SerializesAs(stored) if *stored == canonical => add(name),
                        PropertySerialization::Migrate(moved) if *name == canonical => moved.new_property_names().iter().for_each(|name| add(name)),
                        PropertySerialization::Migrate(moved) if moved.new_property_names().contains(&canonical) => add(name),
                        _ => {}
                    },
                    _ => {}
                }
            }
        }
        if key == "WorldPivot" {
            add("WorldPivotData");
        }
        let default = names.iter().find_map(|name| classes(class).find_map(|class| class.default_properties.get(name.as_str())));
        let found = Rc::new(Property {
            enumeration: match descriptor.map(|property| &property.data_type) {
                Some(DataType::Enum(name)) => Some(*name),
                _ => None,
            },
            wants: descriptor.map(|property| property.data_type.ty()),
            default,
            names,
        });
        self.properties.borrow_mut().entry(class).or_default().insert(key.to_owned(), found.clone());
        found
    }

    fn item(&self, enumeration: &'static str, value: u32) -> Option<&'static str> {
        *self.items.borrow_mut().entry((enumeration, value)).or_insert_with(|| {
            let items = &rbx_reflection_database::get_bundled().enums.get(enumeration)?.items;
            // old and new item names can share a value; min keeps the pick stable across runs
            items.iter().filter(|(_, number)| **number == value).map(|(item, _)| *item).min()
        })
    }

    // [kind, fields...] for place_api.luau to build, or [nil, value]
    fn pack(&self, lua: &Lua, value: &Variant, property: Option<&Property>, object: Option<Id>) -> mlua::Result<Vec<Value>> {
        let kind = |name: &str, fields: &[f32]| -> mlua::Result<Vec<Value>> {
            let mut packed = vec![text(lua, name)?];
            packed.extend(fields.iter().map(|field| number(*field)));
            Ok(packed)
        };
        let flat = |name: &str, fields: Vec<f32>| -> mlua::Result<Vec<Value>> {
            Ok(vec![text(lua, name)?, Value::Table(lua.create_sequence_from(fields.into_iter().map(f64::from))?)])
        };
        let content = |uri: Option<&str>| -> mlua::Result<Vec<Value>> {
            if property.is_some_and(|property| property.wants == Some(VariantType::ContentId)) {
                return Ok(plain(text(lua, uri.unwrap_or(""))?));
            }
            let uri = uri.filter(|uri| !uri.is_empty()).map(|uri| text(lua, uri)).transpose()?;
            let object = object.map(|id| Value::LightUserData(handle(Some(id))));
            Ok(vec![text(lua, "Content")?, uri.unwrap_or(Value::Nil), object.unwrap_or(Value::Nil)])
        };
        let opaque = |name: &str, shown: String| -> mlua::Result<Vec<Value>> {
            Ok(vec![text(lua, "Opaque")?, text(lua, name)?, text(lua, shown)?])
        };
        let item = |enumeration: &'static str, value: u32| -> mlua::Result<Vec<Value>> {
            Ok(match self.item(enumeration, value) {
                Some(item) => vec![text(lua, "Enum")?, text(lua, enumeration)?, text(lua, item)?, number(value)],
                None => plain(number(value)),
            })
        };
        Ok(match value {
            Variant::Bool(v) => plain(Value::Boolean(*v)),
            Variant::Int32(v) => plain(number(*v)),
            Variant::Int64(v) => plain(number(*v as f64)),
            Variant::Float32(v) => plain(number(*v)),
            Variant::Float64(v) => plain(number(*v)),
            Variant::String(v) => plain(text(lua, v)?),
            Variant::BinaryString(v) => plain(text(lua, AsRef::<[u8]>::as_ref(v))?),
            Variant::SharedString(v) => plain(text(lua, v.data())?),
            Variant::ContentId(v) if property.is_some_and(|property| property.wants == Some(VariantType::Content)) => {
                content(Some(v.as_str()))?
            }
            Variant::ContentId(v) => plain(text(lua, v.as_str())?),
            Variant::Content(v) => match v.value() {
                ContentType::Uri(uri) => content(Some(uri))?,
                _ => content(None)?,
            },
            Variant::Vector3(v) => plain(Value::Vector(Vector::new(v.x, v.y, v.z))),
            Variant::Vector3int16(v) => plain(Value::Vector(Vector::new(v.x.into(), v.y.into(), v.z.into()))),
            Variant::Vector2(v) => kind("Vector2", &[v.x, v.y])?,
            Variant::Vector2int16(v) => kind("Vector2", &[v.x.into(), v.y.into()])?,
            Variant::OptionalCFrame(None) => plain(Value::Nil),
            Variant::CFrame(v) | Variant::OptionalCFrame(Some(v)) => {
                let (p, m) = (&v.position, &v.orientation);
                kind("CFrame", &[p.x, p.y, p.z, m.x.x, m.x.y, m.x.z, m.y.x, m.y.y, m.y.z, m.z.x, m.z.y, m.z.z])?
            }
            Variant::Color3(v) => kind("Color3", &[v.r, v.g, v.b])?,
            Variant::Color3uint8(v) => kind("Color3", &[f32::from(v.r) / 255.0, f32::from(v.g) / 255.0, f32::from(v.b) / 255.0])?,
            Variant::BrickColor(v) => {
                let color = v.to_color3uint8();
                vec![text(lua, "BrickColor")?, text(lua, v.to_string())?, number(*v as u16), number(color.r), number(color.g), number(color.b)]
            }
            Variant::UDim(v) => kind("UDim", &[v.scale, v.offset as f32])?,
            Variant::UDim2(v) => kind("UDim2", &[v.x.scale, v.x.offset as f32, v.y.scale, v.y.offset as f32])?,
            Variant::Rect(v) => kind("Rect", &[v.min.x, v.min.y, v.max.x, v.max.y])?,
            Variant::NumberRange(v) => kind("NumberRange", &[v.min, v.max])?,
            Variant::NumberSequence(v) => flat("NumberSequence", v.keypoints.iter().flat_map(|k| [k.time, k.value, k.envelope]).collect())?,
            Variant::ColorSequence(v) => flat("ColorSequence", v.keypoints.iter().flat_map(|k| [k.time, k.color.r, k.color.g, k.color.b]).collect())?,
            Variant::PhysicalProperties(PhysicalProperties::Default) => plain(Value::Nil),
            Variant::PhysicalProperties(PhysicalProperties::Custom(v)) => {
                kind("PhysicalProperties", &[v.density(), v.friction(), v.elasticity(), v.friction_weight(), v.elasticity_weight()])?
            }
            Variant::Font(v) => vec![text(lua, "Font")?, text(lua, &v.family)?, number(v.weight.as_u16()), number(v.style.as_u8())],
            Variant::Enum(v) => match property.and_then(|property| property.enumeration) {
                Some(enumeration) => item(enumeration, v.to_u32())?,
                None => plain(number(v.to_u32())),
            },
            Variant::EnumItem(v) => match rbx_reflection_database::get_bundled().enums.get(v.ty.as_str()) {
                Some(enumeration) => item(enumeration.name, v.value)?,
                None => plain(number(v.value)),
            },
            Variant::Tags(v) => plain(Value::Table(lua.create_sequence_from(v.iter())?)),
            other => {
                let mut shown = format!("{other:?}");
                shown.truncate(shown.char_indices().nth(200).map_or(shown.len(), |(at, _)| at));
                opaque(&format!("{:?}", other.ty()), shown)?
            }
        })
    }

    // what a file keeps under one name can stand for another only when the types agree
    fn fits(value: &Variant, wants: VariantType) -> bool {
        use VariantType as T;
        let number = |ty| matches!(ty, T::Int32 | T::Int64 | T::Float32 | T::Float64);
        let same = |ty| match ty {
            T::Content | T::ContentId => T::Content,
            T::Color3uint8 | T::Color3 => T::Color3,
            T::OptionalCFrame | T::CFrame => T::CFrame,
            ty if number(ty) => T::Float64,
            ty => ty,
        };
        same(value.ty()) == same(wants)
    }

    // quiet answers nil where the property would be an error, which costs far less than a pcall that fails
    fn get(&self, lua: &Lua, id: Option<Id>, key: &str, quiet: bool) -> mlua::Result<Vec<Value>> {
        let class = self.class(id);
        let mut problem = None;
        if let Some(id) = id {
            let property = self.property(class, key);
            for (index, name) in property.names.iter().enumerate() {
                if property.wants == Some(VariantType::Ref) {
                    if let Some(found) = self.tree.reference(id, name) {
                        return Ok(plain(Value::LightUserData(handle(Some(found)))));
                    }
                    continue;
                }
                let Some(value) = self.tree.value(id, name) else { continue };
                if index > 0 && property.wants.is_some_and(|wants| !Self::fits(&value, wants)) {
                    problem.get_or_insert_with(|| format!("{class} keeps {key} as {name}: read {name}"));
                    continue;
                }
                let object = if matches!(value, Variant::Content(_)) { self.tree.reference(id, name) } else { None };
                return self.pack(lua, &value, Some(&property), object);
            }
            if property.wants == Some(VariantType::Ref) {
                // files do not store Workspace.Terrain
                let terrain = if key == "Terrain" { self.first(Some(id), false, |id| self.tree.class(id) == key) } else { None };
                return Ok(plain(terrain.map_or(Value::Nil, |id| Value::LightUserData(handle(Some(id))))));
            }
            if let Some(value) = self.computed(lua, id, key)? {
                return Ok(value);
            }
            if problem.is_none() {
                if let Some(default) = property.default {
                    if property.wants.is_none_or(|wants| Self::fits(default, wants)) {
                        return self.pack(lua, default, Some(&property), None);
                    }
                }
                if property.wants.is_some() {
                    problem = Some(format!("The file does not store {key} of this {class}, and its default is not known"));
                }
            }
        }
        if quiet {
            return Ok(plain(Value::Nil));
        }
        if problem.is_none()
            && let Some(child) = self.first(id, false, |child| self.tree.name(child) == key)
        {
            return Ok(plain(Value::LightUserData(handle(Some(child)))));
        }
        let problem = problem.unwrap_or_else(|| format!("{key} is not a valid member of {class} \"{}\"", self.path(id)));
        Ok(vec![text(lua, "Error")?, text(lua, problem)?])
    }

    // what Roblox works out from the stored CFrame or TimeOfDay
    fn computed(&self, lua: &Lua, id: Id, key: &str) -> mlua::Result<Option<Vec<Value>>> {
        if key == "ClockTime" {
            let Some(Variant::String(time)) = self.tree.value(id, "TimeOfDay") else { return Ok(None) };
            let parts: Vec<f64> = time.split(':').filter_map(|part| part.parse().ok()).collect();
            return Ok((parts.len() == 3).then(|| plain(number(parts[0] + parts[1] / 60.0 + parts[2] / 3600.0))));
        }
        if !matches!(key, "Position" | "Orientation" | "Rotation") {
            return Ok(None);
        }
        let Some(Variant::CFrame(frame)) = self.tree.value(id, "CFrame") else { return Ok(None) };
        if key == "Position" {
            return self.pack(lua, &Variant::Vector3(frame.position), None, None).map(Some);
        }
        let [x, y, z] = crate::orientation(&frame.orientation);
        Ok(Some(plain(Value::Vector(Vector::new(x, y, z)))))
    }

    fn attributes(&self, id: Option<Id>) -> Option<rbx_dom_weak::types::Attributes> {
        ["Attributes", "AttributesSerialize"].iter().find_map(|name| match self.tree.value(id?, name) {
            Some(Variant::Attributes(attributes)) => Some(attributes),
            _ => None,
        })
    }

    fn tags(&self, id: Option<Id>) -> Vec<String> {
        match id.and_then(|id| self.tree.value(id, "Tags")) {
            Some(Variant::Tags(tags)) => tags.iter().map(str::to_owned).collect(),
            _ => Vec::new(),
        }
    }

    fn query(&self, lua: &Lua, at: Option<Id>, wanted: Option<Table>) -> mlua::Result<Table> {
        let (mut under, mut name, mut class, mut tag) = (at, None, None, None);
        if let Some(wanted) = wanted {
            for pair in wanted.pairs::<String, Value>() {
                match pair? {
                    (key, Value::LightUserData(value)) if key == "under" => under = id_of(value),
                    (key, Value::String(value)) if key == "under" => {
                        under = crate::resolve(self.tree, &value.to_str()?).map_err(Error::runtime)?.0;
                    }
                    (key, Value::String(value)) if key == "name" => name = Some(value.to_str()?.to_lowercase()),
                    (key, Value::String(value)) if key == "class" => class = Some(value.as_bytes().to_vec()),
                    (key, Value::String(value)) if key == "tag" => tag = Some(value.to_str()?.to_owned()),
                    (key, _) => return Err(Error::runtime(format!("Query takes class, name, tag and under, not {key}"))),
                }
            }
        }
        let mut found = Vec::new();
        self.walk(under, |id| {
            if class.as_ref().is_none_or(|class| self.is_a(Some(id), class))
                && name.as_ref().is_none_or(|name| self.tree.name(id).to_lowercase().contains(name.as_str()))
                && tag.as_ref().is_none_or(|tag| self.tags(Some(id)).contains(tag))
            {
                found.push(handle(Some(id)));
            }
        });
        lua.create_sequence_from(found)
    }

    fn to_json(&self, value: &Value, depth: usize) -> mlua::Result<serde_json::Value> {
        if depth > DEPTH {
            return Err(Error::runtime("the table is too deep or holds itself"));
        }
        if depth == 0 {
            self.json_left.set(MEMORY);
        }
        let size = JSON_VALUE + if let Value::String(text) = value { text.as_bytes().len() } else { 0 };
        self.json_left.set(self.json_left.get().checked_sub(size).ok_or_else(|| {
            Error::runtime(format!("the value takes more than {} MB as JSON: return less", MEMORY >> 20))
        })?);
        if Instant::now() > self.deadline {
            return Err(Error::runtime("the script ran out of time while its value became JSON: return less"));
        }
        let float = |value: f64| short(value).parse::<f64>().ok().filter(|v| v.is_finite()).map_or(json!(null), |value| {
            if value.fract() == 0.0 && value.abs() < 9e15 { json!(value as i64) } else { json!(value) }
        });
        Ok(match value {
            Value::Nil => json!(null),
            Value::Boolean(v) => json!(v),
            Value::Integer(v) => json!(v),
            Value::Number(v) => float(*v),
            Value::String(v) => json!(v.to_string_lossy()),
            Value::Vector(v) => json!([float(v.x().into()), float(v.y().into()), float(v.z().into())]),
            Value::LightUserData(v) => json!(self.path(id_of(*v))),
            Value::Table(table) => {
                if let Some(plain) = table.metatable().and_then(|meta| meta.raw_get::<mlua::Function>("__json").ok()) {
                    return self.to_json(&plain.call(table)?, depth + 1);
                }
                let mut fields = Map::new();
                let mut list = Vec::with_capacity(table.raw_len());
                for pair in table.pairs::<Value, Value>() {
                    let (key, value) = pair?;
                    let value = self.to_json(&value, depth + 1)?;
                    if key.as_f64().or(key.as_integer().map(|key| key as f64)) == Some(list.len() as f64 + 1.0) && fields.is_empty() {
                        list.push(value);
                        continue;
                    }
                    let key = match &key {
                        Value::String(key) => key.to_string_lossy(),
                        Value::Number(key) => short(*key),
                        Value::LightUserData(key) => self.path(id_of(*key)),
                        key => key.to_string()?,
                    };
                    keep(&mut fields, key, value);
                }
                if fields.is_empty() {
                    return Ok(serde_json::Value::Array(list));
                }
                for (index, value) in list.into_iter().enumerate() {
                    keep(&mut fields, (index + 1).to_string(), value);
                }
                serde_json::Value::Object(fields)
            }
            other => json!(format!("<{}>", other.type_name())),
        })
    }
}

/// Two keys can have one text: instances with the same path, or 1 and "1". The later ones get #2, #3 and so on.
fn keep(fields: &mut Map<String, serde_json::Value>, key: String, value: serde_json::Value) {
    let mut free = key.clone();
    let mut number = 1;
    while fields.contains_key(&free) {
        number += 1;
        free = format!("{key}#{number}");
    }
    fields.insert(free, value);
}

fn from_json(lua: &Lua, value: &serde_json::Value) -> mlua::Result<Value> {
    Ok(match value {
        serde_json::Value::Null => Value::Nil,
        serde_json::Value::Bool(v) => Value::Boolean(*v),
        serde_json::Value::Number(v) => number(v.as_f64().unwrap_or(f64::NAN)),
        serde_json::Value::String(v) => text(lua, v)?,
        serde_json::Value::Array(list) => {
            let table = lua.create_table_with_capacity(list.len(), 0)?;
            for (index, value) in list.iter().enumerate() {
                table.raw_set(index + 1, from_json(lua, value)?)?;
            }
            Value::Table(table)
        }
        serde_json::Value::Object(fields) => {
            let table = lua.create_table_with_capacity(0, fields.len())?;
            for (key, value) in fields {
                table.raw_set(key.as_str(), from_json(lua, value)?)?;
            }
            Value::Table(table)
        }
    })
}

// One line, with the line of the script where it happened.
fn message(error: &Error) -> String {
    let (mut cause, mut trace) = (error, "");
    while let Error::CallbackError { traceback, cause: inner } = cause {
        trace = if trace.is_empty() { traceback } else { trace };
        cause = inner;
    }
    let full = match cause {
        Error::RuntimeError(text) | Error::SyntaxError { message: text, .. } => text.clone(),
        Error::MemoryError(_) => format!("the script needs more than {} MB", MEMORY >> 20),
        other => other.to_string(),
    };
    let (text, rest) = full.split_once("\nstack traceback:").unwrap_or((&full, trace));
    if text.starts_with("script:") {
        return text.to_owned();
    }
    let line = rest.lines().find_map(|line| line.trim().strip_prefix("script:")).and_then(|line| line.split(|c: char| !c.is_ascii_digit()).next());
    line.filter(|line| !line.is_empty()).map_or_else(|| text.to_owned(), |line| format!("script:{line}: {text}"))
}

fn same_file(asked: &str, file: &str) -> bool {
    // By the text alone: looking at a path can reach another computer, and wait for it past the limit of the script.
    let full = |path: &str| std::path::absolute(path).ok().map(|path| {
        let text = path.to_string_lossy().replace('\\', "/");
        if cfg!(windows) { text.to_lowercase() } else { text }
    });
    asked == file || full(asked).is_some_and(|asked| Some(asked) == full(file))
}

pub fn run(tree: &dyn Tree, options: &Options, file: &str) -> serde_json::Value {
    let started = Instant::now();
    let script = Script {
        tree,
        is_place: matches!(file.rsplit('.').next().map(str::to_ascii_lowercase).as_deref(), Some("rbxl" | "rbxlx")),
        properties: RefCell::default(),
        ancestry: RefCell::default(),
        items: RefCell::default(),
        deadline: started + options.limit,
        json_left: Cell::new(MEMORY),
    };
    let output = RefCell::new(Output { text: String::new(), total: 0, from: options.offset, to: options.offset.saturating_add(options.max_chars) });
    let stopped = Cell::new(None);
    let lua = Lua::new();
    let limit = options.limit;
    let interrupt = lua.set_interrupt_oneshot(move |lua| {
        if started.elapsed() > limit {
            return Err(Error::runtime(format!("the script did not finish within {} s (timeout goes up to {MAX_SECONDS})", limit.as_secs())));
        }
        if lua.used_memory() > MEMORY {
            return Err(Error::MemoryError(String::new()));
        }
        Ok(VmState::Continue)
    });
    let (finished, waiting) = channel::<()>();
    let returned = std::thread::scope(|threads| {
        threads.spawn(move || {
            // Once late it never rests, or a pcall in a loop would catch each error and go on.
            while waiting.recv_timeout(if started.elapsed() > limit { Duration::ZERO } else { TICK }) == Err(RecvTimeoutError::Timeout) {
                interrupt.arm();
            }
        });
        let returned = execute(&lua, &script, options, file, &output, &stopped);
        drop(finished);
        returned
    });
    let output = output.into_inner();
    let end = options.offset + output.text.chars().count();
    let more = end < output.total;
    let mut result = json!({
        "output": output.text,
        "output_chars": output.total,
        "truncated": more,
        "instances": tree.len(),
        "seconds": (started.elapsed().as_secs_f64() * 1000.0).round() / 1000.0,
    });
    if more {
        result["next_offset"] = json!(end);
    }
    match returned {
        Ok(Some(value)) => {
            let shown = value.as_str().map_or_else(|| value.to_string(), str::to_owned);
            let total = shown.chars().count();
            if total > options.max_chars {
                result["returned"] = json!(shown.chars().take(options.max_chars).collect::<String>());
                result["returned_chars"] = json!(total);
                result["truncated"] = json!(true);
            } else {
                result["returned"] = value;
            }
        }
        // a pcall or a coroutine kept the exit from ending the script
        Ok(None) => {
            if let Some(code) = stopped.get().filter(|code| *code != 0.0) {
                result["exit_code"] = json!(code as i64);
            }
        }
        Err(error) => match (message(&error), stopped.get()) {
            (said, Some(code)) if said.ends_with(EXIT) => {
                if code != 0.0 {
                    result["exit_code"] = json!(code as i64);
                }
            }
            (said, _) => result["error"] = json!(said),
        },
    }
    result
}

fn execute(lua: &Lua, script: &Script, options: &Options, file: &str, output: &RefCell<Output>, stopped: &Cell<Option<f64>>) -> mlua::Result<Option<serde_json::Value>> {
    lua.scope(|scope| {
        let native = lua.create_table()?;
        macro_rules! native {
            ($name:literal, $function:expr) => {
                native.raw_set($name, scope.create_function($function)?)?
            };
        }
        native!("get", |lua, (at, key, quiet): (LightUserData, LuaString, Option<bool>)| {
            script.get(lua, id_of(at), &key.to_string_lossy(), quiet == Some(true)).map(MultiValue::from_vec)
        });
        // The three that every loop reads go straight, without a list of results.
        native!("name", |_, at: LightUserData| Ok(script.name(id_of(at))));
        native!("className", |_, at: LightUserData| Ok(script.class(id_of(at))));
        native!("parent", |_, at: LightUserData| Ok(script.parent(id_of(at))));
        native!("stored", |_, at: LightUserData| {
            let mut names = id_of(at).map(|id| script.tree.stored(id)).unwrap_or_default();
            names.sort_unstable();
            Ok(names)
        });
        native!("isA", |_, (at, class): (LightUserData, LuaString)| Ok(script.is_a(id_of(at), &class.as_bytes())));
        native!("children", |lua, at: LightUserData| {
            lua.create_sequence_from(script.children(id_of(at)).iter().map(|id| handle(Some(*id))))
        });
        native!("descendants", |lua, at: LightUserData| {
            let mut found = Vec::new();
            script.walk(id_of(at), |id| found.push(handle(Some(id))));
            lua.create_sequence_from(found)
        });
        native!("query", |lua, (at, wanted): (LightUserData, Option<Table>)| script.query(lua, id_of(at), wanted));
        native!("findName", |_, (at, name, recursive): (LightUserData, LuaString, Option<bool>)| {
            let name = name.as_bytes();
            Ok(light(script.first(id_of(at), recursive == Some(true), |id| script.tree.name(id).as_bytes() == &*name)))
        });
        native!("findClass", |_, (at, class): (LightUserData, LuaString)| {
            let class = class.as_bytes();
            Ok(light(script.first(id_of(at), false, |id| script.tree.class(id).as_bytes() == &*class)))
        });
        native!("findIsA", |_, (at, class, recursive): (LightUserData, LuaString, Option<bool>)| {
            let class = class.as_bytes();
            Ok(light(script.first(id_of(at), recursive == Some(true), |id| script.is_a(Some(id), &class))))
        });
        native!("ancestorName", |_, (at, name): (LightUserData, LuaString)| {
            let name = name.as_bytes();
            Ok(light(script.ancestors(id_of(at)).find(|id| script.tree.name(*id).as_bytes() == &*name)))
        });
        native!("ancestorClass", |_, (at, class): (LightUserData, LuaString)| {
            let class = class.as_bytes();
            Ok(light(script.ancestors(id_of(at)).find(|id| script.tree.class(*id).as_bytes() == &*class)))
        });
        native!("ancestorIsA", |_, (at, class): (LightUserData, LuaString)| {
            let class = class.as_bytes();
            Ok(light(script.ancestors(id_of(at)).find(|id| script.is_a(Some(*id), &class))))
        });
        native!("isDescendantOf", |_, (at, above): (LightUserData, LightUserData)| {
            let (at, above) = (id_of(at), id_of(above));
            Ok(at.is_some() && (above.is_none() || script.ancestors(at).any(|id| Some(id) == above)))
        });
        let path = |_: &Lua, at: LightUserData| Ok(script.path(id_of(at)));
        native!("fullName", path);
        native!("path", path);
        native!("service", |_, name: LuaString| Ok(light(script.service(&name.as_bytes()))));
        native!("place", |_, ()| Ok(handle(None)));
        native!("tags", |_, at: LightUserData| Ok(script.tags(id_of(at))));
        native!("hasTag", |_, (at, tag): (LightUserData, String)| Ok(script.tags(id_of(at)).contains(&tag)));
        native!("attribute", |lua, (at, name): (LightUserData, String)| {
            Ok(MultiValue::from_vec(match script.attributes(id_of(at)).as_ref().and_then(|all| all.get(name.as_str())) {
                Some(value) => script.pack(lua, value, None, None)?,
                None => plain(Value::Nil),
            }))
        });
        native!("brickColor", |lua, value: Value| {
            let color = match &value {
                Value::String(name) => BrickColor::from_name(&name.to_string_lossy()),
                Value::Number(value) if value.fract() == 0.0 && (0.0..65536.0).contains(value) => BrickColor::from_number(*value as u16),
                Value::Integer(number) => u16::try_from(*number).ok().and_then(BrickColor::from_number),
                _ => None,
            };
            Ok(match color {
                Some(color) => MultiValue::from_vec(script.pack(lua, &Variant::BrickColor(color), None, None)?.split_off(1)),
                None => MultiValue::new(),
            })
        });
        native!("attributes", |lua, at: LightUserData| {
            let rows = lua.create_table()?;
            for (index, (name, value)) in script.attributes(id_of(at)).iter().flat_map(|all| all.iter()).enumerate() {
                let packed = script.pack(lua, value, None, None)?;
                let row = lua.create_table()?;
                row.raw_set("name", name.as_str())?;
                row.raw_set("n", packed.len())?;
                for (field, value) in packed.into_iter().enumerate() {
                    row.raw_set(field + 1, value)?;
                }
                rows.raw_set(index + 1, row)?;
            }
            Ok(rows)
        });
        native!("enumItems", |lua, name: String| {
            let Some(found) = rbx_reflection_database::get_bundled().enums.get(name.as_str()) else { return Ok(None) };
            let mut items: Vec<_> = found.items.iter().map(|(name, value)| (*value, *name)).collect();
            items.sort_unstable();
            items.dedup_by_key(|(value, _)| *value);
            let rows = items.into_iter().map(|(value, name)| lua.create_sequence_from([text(lua, name)?, number(value)]));
            lua.create_sequence_from(rows.collect::<mlua::Result<Vec<_>>>()?).map(Some)
        });
        native!("enum", |_, (name, wanted): (String, Value)| {
            let Some(found) = rbx_reflection_database::get_bundled().enums.get(name.as_str()) else { return Ok((None, None)) };
            let value = match &wanted {
                Value::String(item) => found.items.get(&*item.to_str()?).copied(),
                // mlua hands a whole number over as an integer
                other => other.as_integer().and_then(|value| u32::try_from(value).ok()),
            };
            let item = value.and_then(|value| script.item(found.name, value));
            Ok((item, item.and(value)))
        });
        native!("vectorMeta", |lua, meta: Table| {
            lua.set_type_metatable::<Vector>(Some(meta));
            Ok(())
        });
        native!("instanceMeta", |lua, meta: Table| {
            lua.set_type_metatable::<LightUserData>(Some(meta));
            Ok(())
        });
        native!("short", |_, value: f64| Ok(short(value)));
        native!("write", |_, text: LuaString| {
            output.borrow_mut().write(&text.to_string_lossy());
            Ok(())
        });
        native.raw_set("os", std::env::consts::OS)?;
        native.raw_set("arch", std::env::consts::ARCH)?;
        native!("isFile", |_, asked: String| Ok(same_file(&asked, file)));
        native!("fileSize", |_, ()| Ok(std::fs::metadata(file).map(|data| data.len() as f64).unwrap_or(0.0)));
        native!("stop", |_, code: Option<f64>| -> mlua::Result<()> {
            stopped.set(Some(code.unwrap_or(0.0)));
            Err(Error::runtime(EXIT))
        });
        native!("encode", |_, (value, pretty): (Value, bool)| {
            let value = script.to_json(&value, 0)?;
            Ok(if pretty { serde_json::to_string_pretty(&value).map_err(Error::external)? } else { value.to_string() })
        });
        native!("decode", |lua, text: LuaString| {
            from_json(lua, &serde_json::from_slice(&text.as_bytes()).map_err(Error::external)?)
        });

        // The API is not inlined, or the levels of its errors would name another line.
        let compiler = Compiler::new().set_debug_level(1).add_disabled_builtin("typeof").add_disabled_builtin("type");
        lua.set_compiler(compiler.clone().set_optimization_level(2));
        let args = lua.create_sequence_from(std::iter::once(file).chain(options.args.iter().map(String::as_str)))?;
        let api: Table = lua.load(API).set_name("=api").set_compiler(compiler).call((native, file, args))?;
        let globals = lua.globals();
        for pair in api.pairs::<Value, Value>() {
            let (name, value) = pair?;
            globals.raw_set(name, value)?;
        }
        for name in ["loadstring", "getfenv", "setfenv", "newproxy", "collectgarbage"] {
            globals.raw_set(name, Value::Nil)?;
        }
        lua.sandbox(true)?;
        let results: MultiValue = lua.load(options.code.as_str()).set_name("=script").call(())?;
        Ok(match results.len() {
            0 => None,
            1 => Some(script.to_json(&results[0], 0)?),
            _ => Some(serde_json::Value::Array(results.iter().enumerate().map(|(index, value)| script.to_json(value, index.min(1))).collect::<mlua::Result<_>>()?)),
        })
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::dom::Dom;
    use rbx_dom_weak::types::{Attributes, CFrame, Color3, Content, Enum, Font, FontStyle, FontWeight, Matrix3, Ref, Tags, Vector3};
    use rbx_dom_weak::{InstanceBuilder, WeakDom};

    fn sample() -> WeakDom {
        let handle = InstanceBuilder::new("MeshPart")
            .with_name("Handle")
            .with_property("Size", Vector3::new(4.0, 7.0, 0.5))
            .with_property("Material", Enum::from_u32(288))
            .with_property("Color", Color3::new(1.0, 0.5, 0.0))
            .with_property("Transparency", 0.3f32)
            .with_property("Attributes", Attributes::new().with("Tint", Color3::new(1.0, 0.1, 0.0)))
            .with_property("MeshContent", Content::from_uri("rbxassetid://123"))
            // a quarter turn around Y
            .with_property("CFrame", CFrame::new(Vector3::new(1.0, 2.0, 3.0), Matrix3::new(
                Vector3::new(0.0, 0.0, 1.0), Vector3::new(0.0, 1.0, 0.0), Vector3::new(-1.0, 0.0, 0.0),
            )));
        let referent: Ref = handle.referent();
        let mut tags = Tags::new();
        tags.push("Weapon");
        let sword = InstanceBuilder::new("Model")
            .with_name("Sword")
            .with_property("PrimaryPart", referent)
            .with_property("Attributes", Attributes::new().with("Damage", 12.0f64).with("Reach", Vector3::new(1.0, 0.0, 0.0)))
            .with_property("Tags", tags)
            .with_children([handle, InstanceBuilder::new("Sound").with_name("Hit").with_property("SoundId", "rbxassetid://9")]);
        let workspace = InstanceBuilder::new("Workspace").with_name("Workspace")
            .with_children([sword, InstanceBuilder::new("Part").with_name("Hit"), InstanceBuilder::new("Part").with_name("Size")])
            .with_children([
                InstanceBuilder::new("Terrain").with_name("Terrain"),
                InstanceBuilder::new("TextLabel").with_name("Label")
                    .with_property("FontFace", Font::new("rbxasset://fonts/families/Arial.json", FontWeight::Bold, FontStyle::Italic)),
            ]);
        WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            workspace, InstanceBuilder::new("Lighting").with_name("Lighting").with_property("TimeOfDay", "14:30:00"),
        ]))
    }

    fn ask(file: &str, request: serde_json::Value) -> serde_json::Value {
        run(&Dom::new(sample()), &Options::parse(&request).unwrap(), file)
    }

    fn value(code: &str) -> serde_json::Value {
        let answer = ask("map.rbxl", json!({"code": code}));
        assert!(answer.get("error").is_none(), "{code}\n{answer}");
        answer["returned"].clone()
    }

    fn problem(code: &str) -> String {
        ask("map.rbxl", json!({"code": code}))["error"].as_str().unwrap_or_else(|| panic!("no error: {code}")).to_owned()
    }

    #[test]
    fn a_script_walks_the_place() {
        assert_eq!(value("local names = {} for _, one in place:GetDescendants() do table.insert(names, one.Name) end return names"),
            json!(["Workspace", "Sword", "Handle", "Hit", "Hit", "Size", "Terrain", "Label", "Lighting"]));
        assert_eq!(value("return #game:GetChildren(), workspace.Parent == game, game.Parent, workspace.Sword.Handle:GetFullName()"),
            json!([2, true, null, "Workspace.Sword.Handle"]));
        // the shallowest one wins
        assert_eq!(value("return workspace:FindFirstChild('Hit', true).ClassName, workspace:FindFirstChild('Handle'), workspace:FindFirstChild('Handle', true)"),
            json!(["Part", null, "Workspace.Sword.Handle"]));
        assert_eq!(value("local h = workspace.Sword.Handle return h:IsA('BasePart'), h:IsA('Model'), h:IsA('Instance'), h:IsDescendantOf(game), \
            h:FindFirstAncestorOfClass('Workspace'), h:FindFirstAncestorWhichIsA('PVInstance').Name, workspace:FindFirstChildOfClass('Model').Name"),
            json!([true, false, true, true, "Workspace", "Sword", "Sword"]));
        assert_eq!(value("return game:GetService('Lighting').ClockTime, game:FindService('Chat')"), json!([14.5, null]));
        assert_eq!(value("local seen = {} for _, one in workspace:GetChildren() do seen[one] = true end return seen[workspace.Sword], typeof(workspace), tostring(workspace)"),
            json!([true, "Instance", "Workspace"]));
    }

    #[test]
    fn query_lists_what_a_loop_would() {
        assert_eq!(value("return #place:Query{class='BasePart'}, #place:Query{name='hI'}, #place:Query{tag='Weapon'}, #place:Query()"), json!([4, 2, 1, 9]));
        assert_eq!(value("return place:Query{class='BasePart', under='Workspace.Sword'}, #workspace.Sword:Query{}"), json!([["Workspace.Sword.Handle"], 2]));
        assert!(problem("place:Query{classs='Part'}").contains("Query takes class, name, tag and under, not classs"));
        assert!(problem("place:Query{under='Workspace.Nope'}").contains("\"Nope\" under Workspace"));
    }

    #[test]
    fn a_returned_value_loses_neither_digits_nor_keys() {
        assert_eq!(value("return {200000.125, 1234567.125, 8193.75, 100000008, 2^-20, 0.1, -0.5}"),
            json!([200000.125, 1234567.125, 8193.75, 100000008, 9.5367431640625e-7, 0.1, -0.5]));
        assert_eq!(value("return workspace.Sword.Handle.Transparency"), json!(0.3));
        let kept = value("local found = {} for _, d in place:GetDescendants() do found[d] = d.ClassName end return found");
        let count = value("return #place:GetDescendants()");
        assert_eq!(json!(kept.as_object().unwrap().len()), count, "{kept}");
        assert_eq!(value("return {[1] = 'a', ['1'] = 'b', x = 1}").as_object().unwrap().len(), 3);
    }

    #[test]
    fn a_path_is_compared_without_looking_at_the_disk() {
        let started = Instant::now();
        assert!(!same_file("\\\\192.0.2.1\\share\\map.rbxl", "map.rbxl") && !same_file("", "map.rbxl"));
        assert!(started.elapsed().as_millis() < 500);
        assert!(same_file("./map.rbxl", "map.rbxl") && same_file("map.rbxl", "map.rbxl"));
        assert_eq!(same_file("MAP.rbxl", "map.rbxl"), cfg!(windows));
    }

    #[test]
    fn a_property_answers_by_its_old_and_its_new_name() {
        assert_eq!(value("local h = workspace.Sword.Handle return h.MeshId, h.MeshContent, typeof(h.MeshContent), h.MeshContent.Uri, h.MeshContent.SourceType"),
            json!(["rbxassetid://123", "rbxassetid://123", "Content", "rbxassetid://123", "Enum.ContentSourceType.Uri"]));
        assert_eq!(value("local h = workspace.Sword.Handle return h.Position, h.Orientation, h.CFrame.LookVector, h.Material, h.Material == Enum.Material.Neon, h.Transparency"),
            json!([[1, 2, 3], [0, 90, 0], [-1, 0, 0], "Enum.Material.Neon", true, 0.3]));
        assert_eq!(value("return workspace.Sword.PrimaryPart.Name, workspace.Sword:GetAttribute('Damage'), workspace.Sword:GetAttributes().Reach, \
            workspace.Sword:GetTags(), workspace.Sword:HasTag('Weapon'), workspace.Sword.Handle:GetAttribute('Nope')"),
            json!(["Handle", 12, [1, 0, 0], ["Weapon"], true, null]));
        // Part.Size is a property, so the child of that name needs FindFirstChild; the file leaves Anchored to its default
        assert_eq!(value("return typeof(workspace.Hit.Size), workspace:FindFirstChild('Size').Name, workspace.Hit.Anchored"), json!(["Vector3", "Size", false]));
        assert_eq!(value("return workspace.Hit:Read('Bogus'), workspace.Sword:Read('Handle'), workspace.Sword.Handle:Read('MeshId'), workspace:Read('Name'), \
            workspace.Sword.Handle:StoredProperties()[1]"), json!([null, null, "rbxassetid://123", "Workspace", "Attributes"]));
        // files do not store this reference
        assert_eq!(value("return workspace.Terrain.ClassName, workspace.CurrentCamera"), json!(["Terrain", null]));
        assert!(problem("\n\nreturn workspace.Hit.Bogus").starts_with("script:3: Bogus is not a valid member of Part \"Workspace.Hit\""));
    }

    #[test]
    fn a_lune_script_runs_as_it_is() {
        let code = r#"
            local fs, process, serde = require("@lune/fs"), require("@lune/process"), require("@lune/serde")
            local roblox = require("@lune/roblox")
            local game = roblox.deserializePlace(fs.readFile(process.args[1]))
            for _, found in game:GetDescendants() do
                if string.find(found.Name, process.args[2]) then print(found.ClassName, #process.args) end
            end
            print(serde.encode("json", { size = game.Workspace.Sword.Handle.Size }), serde.decode("json", '{"a":[1,2]}').a[2])
            process.exit(0)
        "#;
        let answer = ask("map.rbxl", json!({"code": code, "args": ["^Hi"]}));
        assert_eq!(answer["output"], "Sound 2\nPart 2\n{\"size\":[4,7,0.5]} 2\n", "{answer}");
        assert!(answer.get("error").is_none() && answer.get("exit_code").is_none());
        assert_eq!(ask("map.rbxl", json!({"code": "require('@lune/process').exit(1)"}))["exit_code"], 1);
        assert!(problem("pcall(require('@lune/process').exit) error('later')").contains("later"));
        let top = "return require('@lune/roblox').deserializeModel(require('@lune/fs').readFile('map.rbxm'))[1].Parent";
        assert_eq!(ask("map.rbxm", json!({"code": top}))["returned"], json!(null));
    }

    #[test]
    fn data_types_do_the_usual_sums() {
        assert_eq!(value("local a = CFrame.new(1, 2, 3) * CFrame.Angles(0, math.rad(90), 0) local b = a * Vector3.new(0, 0, -2) \
            return b:FuzzyEq(Vector3.new(-1, 2, 3)), a:PointToObjectSpace(b):FuzzyEq(Vector3.new(0, 0, -2)), (a:Inverse() * a):FuzzyEq(CFrame.identity), \
            CFrame.new(1, 2, 3):Lerp(CFrame.new(3, 2, 3), 0.5) == CFrame.new(2, 2, 3)"),
            json!([true, true, true, true]));
        assert_eq!(value("local x, y, z = CFrame.fromOrientation(0.1, 0.2, 0.3):ToOrientation() return math.round(x * 1e4), math.round(y * 1e4), math.round(z * 1e4)"),
            json!([1000, 2000, 3000]));
        assert_eq!(value("local axis, angle = CFrame.fromAxisAngle(Vector3.yAxis, 1):ToAxisAngle() return axis, math.round(angle * 1e4)"), json!([[0, 1, 0], 10000]));
        assert_eq!(value("return (CFrame.lookAt(Vector3.zero, Vector3.new(0, 0, -5))).LookVector, (Vector3.new(3, 4, 0)).Magnitude, Vector3.new(1, 0, 0):Cross(Vector3.new(0, 1, 0))"),
            json!([[0, 0, -1], 5, [0, 0, 1]]));
        assert_eq!(value("return tostring(Vector3.new(0.1, 2, 3)), Color3.fromRGB(255, 128, 0):ToHex(), tostring(UDim2.new(1, 2, 0.5, 4)), UDim2.fromScale(1, 1) == UDim2.new(1, 0, 1, 0)"),
            json!(["0.1, 2, 3", "ff8000", "{1, 2}, {0.5, 4}", true]));
        assert_eq!(value("return Enum.Material.Neon.Value, Enum.Material.Neon.EnumType == Enum.Material, #Enum.NormalId:GetEnumItems(), typeof(Enum.Material.Neon)"),
            json!([288, true, 6, "EnumItem"]));
        assert_eq!(value("return Enum.Material:FromValue(288), Enum.Material:FromName('Neon'), Enum.Material:FromValue(-1), workspace.Label.FontFace.Weight, workspace.Label.FontFace.Style"),
            json!(["Enum.Material.Neon", "Enum.Material.Neon", null, "Enum.FontWeight.Bold", "Enum.FontStyle.Italic"]));
        assert_eq!(value("local sum = 0 for _, axis in {'X', 'Y', 'z'} do sum += Vector3.new(1, 2, 4)[axis] end return sum, tostring(Vector3.new(100000008, 0.1, 0))"),
            json!([7, "100000008, 0.1, 0"]));
        assert_eq!(value("return type(CFrame.new()), type(Enum.Material), type(workspace), type({}), type(Vector3.zero), type(1)"),
            json!(["userdata", "userdata", "userdata", "table", "vector", "number"]));
    }

    #[test]
    fn a_script_cannot_write_or_leave_the_file() {
        for code in [
            "workspace.Name = 'x'", "workspace:Destroy()", "workspace:SetAttribute('a', 1)", "workspace.Sword.Parent = nil",
            "Instance.new('Part')", "require('@lune/roblox').serializePlace(game)", "require('@lune/fs').writeFile('a', 'b')",
        ] {
            let said = problem(code);
            assert!(said.starts_with("script:1: ") && said.contains("run only reads the file") && said.contains("lune run"), "{code}: {said}");
        }
        for (code, said) in [
            ("require('@lune/fs').readFile('other.rbxl')", "reads only map.rbxl"),
            ("require('@lune/fs').readDir('.')", "fs.readDir is not available"),
            ("require('@lune/process').exec('cmd')", "process.exec is not available"),
            ("require('@lune/net')", "not @lune/net"),
            ("require('./helper')", "A script is one file"),
            ("require('@lune/roblox').deserializePlace('text')", "opens only map.rbxl"),
        ] {
            assert!(problem(code).contains(said), "{code}: {}", problem(code));
        }
        assert_eq!(value("return io, os.execute, os.getenv, loadstring, getfenv, debug.getregistry"), json!([null, null, null, null, null, null]));
    }

    #[test]
    fn time_memory_and_output_have_limits() {
        for code in ["while true do end", "while true do pcall(function() while true do end end) end"] {
            let started = Instant::now();
            let answer = ask("map.rbxl", json!({"code": code, "timeout": 1}));
            assert!(answer["error"].as_str().unwrap().contains("did not finish within 1 s"), "{answer}");
            assert!(started.elapsed().as_secs() < 10, "{code} took {:?}", started.elapsed());
        }
        assert!(problem("local all = {} while true do table.insert(all, string.rep('x', 1000) .. #all) end").contains("256 MB"));
        assert!(problem("return #string.rep('x', 1e9)").contains("rep was asked for more than 64 MB"));
        assert!(problem("return #table.concat(table.create(1e6, string.rep('x', 900)))").contains("concat was asked for more than 64 MB"));
        assert!(problem("task.spawn(coroutine.create(function() error('lost') end))").contains("lost"));
        assert_eq!(value("return table.concat({1, 'a', 2}, '-', 2)"), json!("a-2"));
        assert!(problem("local t = {} t.t = t return t").contains("holds itself"));
        // a small table that is huge as JSON, which the VM does not see
        assert!(problem("local t = {} for _ = 1, 40 do t = {t, t} end return t").contains("return less"));
        assert_eq!(value("local encode, s = require('@lune/serde').encode, string.rep('x', 1e6) for _ = 1, 300 do encode('json', s) end return 'done'"), "done");
        assert!(problem("local s, t = string.rep('x', 1e6), {} for i = 1, 1000 do t[i] = s end return t").contains("return less"));

        let code = "for i = 1, 5 do print('né' .. i) end return ('é'):rep(20)";
        let first = ask("map.rbxl", json!({"code": code, "max_chars": 6}));
        assert_eq!((&first["output"], &first["output_chars"], &first["next_offset"]), (&json!("né1\nné"), &json!(20), &json!(6)));
        assert_eq!((&first["returned"], &first["returned_chars"], &first["truncated"]), (&json!("éééééé"), &json!(20), &json!(true)));
        let rest = ask("map.rbxl", json!({"code": code, "offset": 6}));
        assert_eq!((&rest["output"], &rest["truncated"]), (&json!("2\nné3\nné4\nné5\n"), &json!(false)));
        let failed = ask("map.rbxl", json!({"code": "print('before') error('no')"}));
        assert_eq!((&failed["output"], &failed["error"]), (&json!("before\n"), &json!("script:1: no")));
        assert!(problem("local = 1").starts_with("script:1:"));
    }

    #[test]
    fn a_value_that_the_script_builds_equals_the_one_from_the_file() {
        for code in [
            "Color3.new(1, 0.1, 0) == place:Query({name = 'Handle'})[1]:GetAttribute('Tint')",
            "Color3.fromRGB(163, 162, 165).R == vector.create(163 / 255, 0, 0).x",
            "Vector2.new(0.1, 0).X == vector.create(0.1, 0, 0).x and UDim.new(0.1, 5).Offset == 5",
            "Font.new('a') == Font.new('a', Enum.FontWeight.Regular, Enum.FontStyle.Normal)",
            "PhysicalProperties.new(1, 0.3, 0.5) == PhysicalProperties.new(1, 0.3, 0.5, 1, 1)",
            "NumberSequence.new(1) == NumberSequence.new(1) and NumberSequence.new(1) ~= NumberSequence.new(2)",
            "BrickColor.new('Bright red') == BrickColor.new(21) and BrickColor.new(21).Name == 'Bright red'",
            "BrickColor.new('Bright red').Color == Color3.fromRGB(196, 40, 28)",
        ] {
            assert_eq!(value(&format!("return {code}")), true, "{code}");
        }
        assert!(problem("return BrickColor.new('Nope')").contains("no BrickColor Nope"));
        assert!(problem("return PhysicalProperties.new(Enum.Material.Wood)").contains("not a material"));
    }

    #[test]
    fn a_request_is_checked_before_the_file_is_opened() {
        for (request, said) in [
            (json!({}), "code"), (json!({"code": "a", "script": "b"}), "one of them"), (json!({"code": 5}), "code must be"),
            (json!({"code": "a", "timeout": 51}), "timeout"), (json!({"code": "a", "args": [1]}), "args"),
            (json!({"code": "a", "max_chars": 0}), "max_chars"), (json!({"script": "absent.luau"}), "cannot open absent.luau"),
        ] {
            assert!(Options::parse(&request).err().unwrap().contains(said), "{request}");
        }
    }
}
