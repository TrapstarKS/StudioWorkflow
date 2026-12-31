//! `run`: a read-only Luau script over a place file. The API that the script sees is in place_api.luau.
use crate::tree::{Id, Tree};
use mlua::chunk::Compiler;
use mlua::{Error, ErrorContext, LightUserData, Lua, LuaString, MultiValue, Table, Value, Vector, VmState};
use rbx_dom_weak::types::{Attributes, BrickColor, ContentType, PhysicalProperties, Variant, VariantType};
use rbx_dom_weak::{Ustr, ustr};
use rbx_reflection::{DataType, PropertyKind, PropertySerialization};
use serde_json::{Map, json};
use std::borrow::Cow;
use std::cell::{Cell, RefCell};
use std::collections::{HashMap, VecDeque};
use std::ffi::c_void;
use std::fs::File;
use std::io::Read;
use std::rc::Rc;
use std::sync::LazyLock;
use std::sync::mpsc::{RecvTimeoutError, channel};
use std::time::{Duration, Instant};

const API: &str = include_str!("place_api.luau");
const EXIT: &str = "the script called process.exit";
const MB: usize = 1024 * 1024;
const MEMORY: usize = 256;
const MAX_MEMORY: usize = 1024;
// A value as JSON lives outside the VM, so a higher `memory` does not raise this.
const JSON: usize = 256 * MB;
const SECONDS: u64 = 20;
const MAX_SECONDS: usize = 50;
const MAX_SCRIPT: u64 = 2 * 1024 * 1024;
const MAX_FILES: usize = 64;
const DEPTH: usize = 64;
// Approximate heap cost per node, before strings.
const JSON_VALUE: usize = 64;
// A script can build indexes outside the VM. Only index large sibling lists it keeps searching.
const INDEX_CHILDREN: usize = 64;
const INDEX_LIMIT: usize = 256 * 1024;
const TICK: Duration = Duration::from_millis(20);

pub struct Options {
    code: String,
    // the file that the code came from, which its require("./x") starts at
    path: Option<String>,
    args: Vec<String>,
    files: Vec<Given>,
    limit: Duration,
    memory: usize,
    offset: usize,
    max_chars: usize,
}

/// A text file that the caller named, for `require` and `fs.readFile`.
struct Given {
    path: String,
    // what its errors are called: the name without the folder
    name: String,
    text: String,
}

const PLACE_FILES: [&str; 4] = [".rbxl", ".rbxm", ".rbxlx", ".rbxmx"];

fn is_place_file(path: &str) -> bool {
    let path = path.to_ascii_lowercase();
    PLACE_FILES.iter().any(|end| path.ends_with(end))
}

/// `a/./b/../c.luau` as [a, c.luau]. By the text alone, like same_file.
fn segments(path: &str) -> Vec<String> {
    let mut parts = Vec::new();
    for part in path.replace('\\', "/").split('/') {
        match part {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            part => parts.push(if cfg!(windows) { part.to_lowercase() } else { part.to_owned() }),
        }
    }
    parts
}

fn without_mark(text: String) -> String {
    // Luau refuses the mark that Windows PowerShell writes at the start of a UTF-8 file
    text.strip_prefix('\u{feff}').map(str::to_owned).unwrap_or(text)
}

fn open_script(path: &str) -> Result<String, String> {
    let error = |e| format!("cannot open {path}: {e}");
    let file = File::open(path).map_err(error)?;
    let size = file.metadata().map_err(error)?.len();
    read_script(path, file, size).map(without_mark)
}

fn read_script(path: &str, file: impl Read, size: u64) -> Result<String, String> {
    if size > MAX_SCRIPT {
        return Err(format!("{path} has {size} bytes and a script holds {MAX_SCRIPT} at most"));
    }
    // The file can grow after metadata. The extra byte can split a UTF-8 character.
    let mut file = file.take(MAX_SCRIPT + 1);
    let mut code = String::with_capacity(size as usize + 1);
    let read = file.read_to_string(&mut code);
    if file.limit() == 0 {
        return Err(format!("{path} has at least {} bytes and a script holds {MAX_SCRIPT} at most", MAX_SCRIPT + 1));
    }
    read.map_err(|e| format!("cannot read {path}: {e}"))?;
    Ok(code)
}

impl Options {
    pub fn parse(request: &serde_json::Value) -> Result<Self, String> {
        let text = |key: &str| match request.get(key) {
            None => Ok(None),
            Some(value) => value.as_str().filter(|s| !s.is_empty()).map(Some).ok_or(format!("{key} must be a text")),
        };
        let list = |key: &str| -> Result<Vec<String>, String> {
            match request.get(key) {
                None => Ok(Vec::new()),
                Some(list) => list.as_array().and_then(|list| list.iter().map(|v| v.as_str().map(str::to_owned)).collect())
                    .ok_or(format!("{key} must be a list of texts")),
            }
        };
        let (code, path) = match (text("code")?, text("script")?) {
            (Some(code), None) => (Ok(without_mark(code.to_owned())), None),
            (None, Some(path)) => (open_script(path), Some(path.to_owned())),
            _ => return Err("run needs code (Luau text) or script (a .luau file), one of them".into()),
        };
        let (args, asked) = (list("args")?, list("files")?);
        if asked.len() > MAX_FILES {
            return Err(format!("files takes {MAX_FILES} at most, not {}", asked.len()));
        }
        // Name every file that cannot be read in one answer.
        let (mut files, mut problems) = (Vec::<Given>::new(), Vec::new());
        let code = code.unwrap_or_else(|problem| {
            problems.push(problem);
            String::new()
        });
        for path in asked {
            let read = if is_place_file(&path) {
                Err(format!("files takes text files, and {path} is a place or model: run reads one of those per call"))
            } else {
                open_script(&path)
            };
            match read {
                Ok(text) => {
                    let short = segments(&path).pop().unwrap_or_default();
                    let same = files.iter().filter(|file| file.name.split('#').next() == Some(&short)).count();
                    let name = if same == 0 { short } else { format!("{short}#{}", same + 1) };
                    files.push(Given { path, name, text });
                }
                Err(problem) => problems.push(problem),
            }
        }
        if !problems.is_empty() {
            return Err(problems.join("; "));
        }
        Ok(Self {
            code,
            path,
            args,
            files,
            limit: Duration::from_secs(crate::bounded(request, "timeout", SECONDS as usize, 1, MAX_SECONDS)? as u64),
            memory: crate::bounded(request, "memory", MEMORY, MEMORY, MAX_MEMORY)? * MB,
            offset: crate::bounded(request, "offset", 0, 0, crate::MAX_OFFSET)?,
            max_chars: crate::bounded(request, "max_chars", crate::MAX_CHARS, 1, crate::MAX_CHARS)?,
        })
    }

    /// The file in `files` that `asked` names: next to the file that asks, or else the only one that ends that way.
    fn given(&self, asked: &str, from: Option<&str>, module: bool) -> mlua::Result<Option<usize>> {
        let fits = |file: &[String], wanted: &[String], whole: bool| {
            let ends = |file: &[String]| if whole { file == wanted } else { file.ends_with(wanted) };
            let Some((last, folder)) = file.split_last() else { return false };
            let stem = last.strip_suffix(".luau").or_else(|| last.strip_suffix(".lua"));
            ends(file) || module && stem.is_some_and(|stem| {
                ends(&[folder, &[stem.to_owned()]].concat()) || stem == "init" && ends(folder)
            })
        };
        let files: Vec<_> = self.files.iter().map(|file| segments(&file.path)).collect();
        if let Some(from) = from {
            let beside = segments(&format!("{from}/../{asked}"));
            if let Some(index) = files.iter().position(|file| fits(file, &beside, true)) {
                return Ok(Some(index));
            }
        }
        // "@pkg/x" is an alias of the caller's own tools
        let plain = asked.strip_prefix('@').and_then(|rest| rest.split_once('/')).map_or(asked, |(_, rest)| rest);
        let wanted = segments(plain);
        let mut found = files.iter().enumerate().filter(|(_, file)| !wanted.is_empty() && fits(file, &wanted, false)).map(|(index, _)| index);
        match (found.next(), found.next()) {
            (Some(_), Some(_)) => Err(Error::runtime(format!("more than one of the files given ends with {asked}: use a longer path"))),
            (index, _) => Ok(index),
        }
    }

    fn source_of(&self, chunk: Option<&str>) -> Option<&str> {
        match chunk? {
            "script" => self.path.as_deref(),
            name => self.files.iter().find(|file| file.name == name).map(|file| file.path.as_str()),
        }
    }

    /// Everything that the script and its modules ask for by a literal name and `files` does not have.
    fn absent(&self, asked: &str) -> Vec<String> {
        static ASKS: LazyLock<regex::Regex> = LazyLock::new(|| {
            regex::Regex::new(r#"(?s)--\[\[.*?\]\]|--[^\n]*|\b(require|readFile)\s*\(?\s*(?:"([^"\n]+)"|'([^'\n]+)')"#).unwrap()
        });
        let mut absent = vec![asked.to_owned()];
        let texts = self.files.iter().map(|file| (file.text.as_str(), Some(file.path.as_str())));
        for (text, from) in std::iter::once((self.code.as_str(), self.path.as_deref())).chain(texts) {
            for found in ASKS.captures_iter(text) {
                let (Some(call), Some(name)) = (found.get(1), found.get(2).or(found.get(3))) else { continue };
                let (module, name) = (call.as_str() == "require", name.as_str());
                if !(module && name.starts_with("@lune/")) && !is_place_file(name) && !absent.iter().any(|known| known == name)
                    && matches!(self.given(name, from.filter(|_| module), module), Ok(None))
                {
                    absent.push(name.to_owned());
                }
            }
        }
        absent
    }

    fn missing(&self, asked: &str, module: bool, file: &str) -> String {
        if !module && is_place_file(asked) {
            return format!("run reads only {file}. Another place or model file needs a call of its own: {asked}");
        }
        let mut absent = self.absent(asked);
        let more = absent.len().saturating_sub(20);
        absent.truncate(20);
        let what = if module { format!("no module {asked}") } else { format!("run reads only {file} and the texts in files, not {asked}") };
        let rest = if absent.len() > 1 { format!(". All that is missing: {}", absent.join(", ")) } else { String::new() };
        let more = if more > 0 { format!(" and {more} more") } else { String::new() };
        format!("{what}: name the file in files{rest}{more}")
    }
}

/// Why `run` itself ended a script. Kept as a type, since a script can catch the error and raise it again.
#[derive(Debug)]
struct Stop {
    reason: &'static str,
    said: String,
}

impl std::fmt::Display for Stop {
    fn fmt(&self, to: &mut std::fmt::Formatter) -> std::fmt::Result {
        to.write_str(&self.said)
    }
}

impl std::error::Error for Stop {}

fn stop(reason: &'static str, said: String) -> Error {
    Error::external(Stop { reason, said })
}

const PHASES: [&str; 4] = ["open", "load", "run", "write"];
const LOAD: usize = 1;
const RUN: usize = 2;
const WRITE: usize = 3;
const IN_MODULE: &str = "in a module";

struct Clock {
    phase: Cell<usize>,
    since: Cell<Instant>,
    spent: Cell<[Duration; 4]>,
}

impl Clock {
    fn enter(&self, phase: usize) -> usize {
        let now = Instant::now();
        let mut spent = self.spent.get();
        spent[self.phase.get()] += now - self.since.replace(now);
        self.spent.set(spent);
        self.phase.replace(phase)
    }
}

fn seconds(time: Duration) -> f64 {
    (time.as_secs_f64() * 1000.0).round() / 1000.0
}

/// The `stopped` field of an answer: what ended the script, in which phase, and the time in each phase so far.
pub fn stopped(reason: &str, phase: usize, spent: &[Duration]) -> serde_json::Value {
    let times: Map<_, _> = PHASES.iter().zip(spent).map(|(name, time)| ((*name).to_owned(), json!(seconds(*time)))).collect();
    json!({"reason": reason, "phase": PHASES[phase], "seconds": times})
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
        if start >= self.from && self.total <= self.to {
            self.text.push_str(text);
        } else if start < self.to && self.total > self.from {
            self.text.extend(text.chars().skip(self.from.saturating_sub(start)).take(self.to - start.max(self.from)));
        }
    }
}

impl std::fmt::Write for Output {
    fn write_str(&mut self, text: &str) -> std::fmt::Result {
        self.write(text);
        Ok(())
    }
}

struct Property {
    exact: bool,
    dom_key: Option<Ustr>,
    aliases: Vec<&'static str>,
    enumeration: Option<&'static str>,
    wants: Option<VariantType>,
    default: Option<&'static Variant>,
}

struct Properties<'a> {
    stored: Option<Vec<&'a str>>,
    alternatives: Vec<(&'static str, &'static str)>,
    known: HashMap<String, Rc<Property>>,
}

impl Properties<'_> {
    // Retain reflection order when more than one old name can supply a property.
    fn alternatives(class: &str) -> Vec<(&'static str, &'static str)> {
        let mut names = Vec::new();
        for class in classes(class) {
            for (&name, property) in &class.properties {
                match &property.kind {
                    PropertyKind::Alias { alias_for } => names.push((*alias_for, name)),
                    PropertyKind::Canonical { serialization } => match serialization {
                        PropertySerialization::SerializesAs(stored) => {
                            names.push((name, *stored));
                            names.push((*stored, name));
                        }
                        PropertySerialization::Migrate(moved) => {
                            for &new in moved.new_property_names() {
                                names.push((name, new));
                                names.push((new, name));
                            }
                        }
                        _ => {}
                    },
                    _ => {}
                }
            }
        }
        names
    }

    fn has(&self, name: &str) -> bool {
        self.stored.as_ref().is_none_or(|stored| stored.iter().any(|&key| key == name))
    }
}

#[derive(Default)]
struct Siblings<'a> {
    inspected: usize,
    names: HashMap<&'a [u8], Id>,
}

// Depth first. Only a branch with more siblings to visit needs a stack entry.
struct Descendants<'a> {
    tree: &'a dyn Tree,
    current: &'a [Id],
    pending: Vec<&'a [Id]>,
    remaining: Option<usize>,
}

impl Iterator for Descendants<'_> {
    type Item = Id;

    fn next(&mut self) -> Option<Id> {
        if self.current.is_empty() {
            self.current = self.pending.pop()?;
        }
        let (&id, rest) = self.current.split_first()?;
        let children = self.tree.children(id);
        if children.is_empty() {
            self.current = rest;
        } else {
            if !rest.is_empty() {
                self.pending.push(rest);
            }
            self.current = children;
        }
        if let Some(remaining) = &mut self.remaining {
            *remaining -= 1;
        }
        Some(id)
    }

    fn size_hint(&self) -> (usize, Option<usize>) {
        (self.remaining.unwrap_or(self.current.len()), self.remaining)
    }
}

struct Script<'a> {
    tree: &'a dyn Tree,
    // the top of a model has no Parent
    is_place: bool,
    properties: RefCell<HashMap<(&'a str, Option<usize>), Properties<'a>>>,
    ancestry: RefCell<HashMap<&'a str, Vec<&'static [u8]>>>,
    siblings: RefCell<HashMap<Option<Id>, Siblings<'a>>>,
    indexed: Cell<usize>,
    path_names: RefCell<Vec<&'a str>>,
    deadline: Instant,
}

// A nested serde.encode must not reset the outer conversion's budget.
struct JsonBudget(usize);

impl JsonBudget {
    fn charge(&mut self, bytes: usize) -> mlua::Result<()> {
        self.0 = self.0.checked_sub(bytes).ok_or_else(|| {
            stop("output", format!("the value takes more than {} MB as JSON: return less", JSON / MB))
        })?;
        Ok(())
    }

    fn string(&mut self, text: String) -> mlua::Result<String> {
        self.charge(crate::attributes::string_bytes(&text))?;
        Ok(text)
    }

    fn lua_string(&mut self, value: &LuaString) -> mlua::Result<String> {
        let bytes = value.as_bytes();
        self.charge(bytes.len())?;
        let text = String::from_utf8_lossy(&bytes);
        self.charge(crate::attributes::string_bytes(&text) - bytes.len())?;
        Ok(text.into_owned())
    }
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
    if whole.len() <= 15 || f64::from(narrow) != value {
        return whole;
    }
    // A property of 0.1 is 0.10000000149011612 as an f64. A number that the script wrote itself, such as 200000.125,
    // can also be an exact f32, and then its shorter f32 text would be another number.
    let digits = whole.trim_start_matches(['-', '0', '.']).bytes().filter(u8::is_ascii_digit).count();
    if digits > 15 { narrow.to_string() } else { whole }
}

fn json_number(value: f64) -> serde_json::Value {
    if !value.is_finite() {
        return json!(null);
    }
    if value.abs() < 1e15 && value.fract() == 0.0 {
        return json!(value as i64);
    }
    let value = if f64::from(value as f32) == value { short(value).parse::<f64>().unwrap_or(value) } else { value };
    if value.fract() == 0.0 && value.abs() < 9e15 { json!(value as i64) } else { json!(value) }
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
    fn is_a(&self, class: &'a str, wanted: &[u8]) -> bool {
        if class.as_bytes() == wanted || wanted == b"Instance" || wanted == b"Object" {
            return true;
        }
        let mut known = self.ancestry.borrow_mut();
        let supers = known.entry(class).or_insert_with(|| classes(class).map(|class| class.name.as_bytes()).collect());
        supers.iter().any(|&name| name == wanted)
    }

    fn class_test(&self, wanted: &[u8]) -> impl Fn(Id) -> bool {
        let previous = Cell::<Option<(&'a str, bool)>>::new(None);
        move |id| {
            let class = self.class(Some(id));
            if let Some((last, answer)) = previous.get() && last == class {
                return answer;
            }
            let answer = self.is_a(class, wanted);
            previous.set(Some((class, answer)));
            answer
        }
    }

    fn walk(&self, under: Option<Id>) -> Descendants<'a> {
        Descendants {
            tree: self.tree,
            current: self.children(under),
            pending: Vec::new(),
            remaining: under.is_none().then(|| self.tree.len()),
        }
    }

    fn descendants(&self, lua: &Lua, under: Option<Id>) -> mlua::Result<Table> {
        let ids = self.walk(under);
        if under.is_none() {
            return lua.create_sequence_from(ids.map(|id| handle(Some(id))));
        }
        // Only the whole file has a known length. Size the Luau array exactly for a subtree too.
        let found: Vec<Id> = ids.collect();
        lua.create_sequence_from(found.into_iter().map(|id| handle(Some(id))))
    }

    // Keep the first of duplicate names, including when indexing a model's roots.
    fn child(&self, under: Option<Id>, name: &[u8]) -> Option<Id> {
        let children = self.children(under);
        let search = || children.iter().position(|id| self.tree.name(*id).as_bytes() == name);
        if !(INDEX_CHILDREN..=INDEX_LIMIT).contains(&children.len()) {
            return search().map(|index| children[index]);
        }
        let mut parents = self.siblings.borrow_mut();
        if parents.len() >= INDEX_LIMIT / INDEX_CHILDREN && !parents.contains_key(&under) {
            return search().map(|index| children[index]);
        }
        let siblings = parents.entry(under).or_default();
        if siblings.names.is_empty() {
            let total = self.indexed.get() + children.len();
            if siblings.inspected < children.len() || total > INDEX_LIMIT {
                let index = search();
                siblings.inspected = siblings.inspected.saturating_add(index.map_or(children.len(), |at| at + 1));
                return index.map(|at| children[at]);
            }
            self.indexed.set(total);
            for &id in children {
                siblings.names.entry(self.tree.name(id).as_bytes()).or_insert(id);
            }
        }
        siblings.names.get(name).copied()
    }

    // A parent's children have already been checked. Search deeper levels in breadth-first order.
    fn deeper(&self, mut parents: &'a [Id], matches: impl Fn(Id) -> bool) -> Option<Id> {
        let mut pending = VecDeque::new();
        loop {
            for &parent in parents {
                let children = self.tree.children(parent);
                if let Some(found) = children.iter().copied().find(|id| matches(*id)) {
                    return Some(found);
                }
                if !children.is_empty() {
                    pending.push_back(children);
                }
            }
            parents = pending.pop_front()?;
        }
    }

    fn first(&self, under: Option<Id>, recursive: bool, matches: impl Fn(Id) -> bool) -> Option<Id> {
        let children = self.children(under);
        let found = children.iter().copied().find(|id| matches(*id));
        if recursive && found.is_none() { self.deeper(children, matches) } else { found }
    }

    fn find_name(&self, under: Option<Id>, recursive: bool, name: &[u8]) -> Option<Id> {
        let found = self.child(under, name);
        if recursive && found.is_none() {
            self.deeper(self.children(under), |id| self.tree.name(id).as_bytes() == name)
        } else {
            found
        }
    }

    fn ancestors(&self, id: Option<Id>) -> impl Iterator<Item = Id> {
        std::iter::successors(id.and_then(|id| self.tree.parent(id)), |id| self.tree.parent(*id))
    }

    fn path(&self, id: Option<Id>) -> String {
        let mut names = self.path_names.borrow_mut();
        names.clear();
        names.push(self.name(id));
        names.extend(self.ancestors(id).map(|id| self.tree.name(id)));
        names.reverse();
        names.join(".")
    }

    fn service(&self, name: &[u8]) -> Option<Id> {
        let roots = self.tree.roots();
        roots.iter().find(|id| self.tree.class(**id).as_bytes() == name)
            .or_else(|| roots.iter().find(|id| self.tree.name(**id).as_bytes() == name)).copied()
    }

    fn property(&self, id: Id, class: &'a str, key: &str) -> Rc<Property> {
        let shape = self.tree.shape(id);
        let mut properties = self.properties.borrow_mut();
        let reads = properties.entry((class, shape)).or_insert_with(|| Properties {
            stored: shape.map(|_| self.tree.names(id)),
            alternatives: Properties::alternatives(class),
            known: HashMap::new(),
        });
        if let Some(found) = reads.known.get(key) {
            return found.clone();
        }
        let descriptor = classes(class).find_map(|class| class.properties.get(key));
        let mut aliases = Vec::new();
        let mut add = |name: &'static str| {
            if name != key && !aliases.contains(&name) {
                aliases.push(name);
            }
        };
        let canonical = match descriptor.map(|property| &property.kind) {
            Some(PropertyKind::Alias { alias_for }) => {
                add(alias_for);
                *alias_for
            }
            _ => key,
        };
        for &(from, to) in &reads.alternatives {
            if from == canonical {
                add(to);
            }
        }
        if key == "WorldPivot" {
            add("WorldPivotData");
        }
        // A default can live under a name omitted from every row.
        let default_for = |name: &str| classes(class).find_map(|class| class.default_properties.get(name));
        let default = default_for(key).or_else(|| aliases.iter().find_map(|name| default_for(name)));
        aliases.retain(|name| reads.has(name));
        let found = Rc::new(Property {
            exact: reads.has(key),
            dom_key: descriptor.filter(|_| shape.is_none()).map(|_| ustr(key)),
            aliases,
            enumeration: match descriptor.map(|property| &property.data_type) {
                Some(DataType::Enum(name)) => Some(*name),
                _ => None,
            },
            wants: descriptor.map(|property| property.data_type.ty()),
            default,
        });
        // Indexing children with parent[name] can ask about unbounded user keys.
        if descriptor.is_some() || (reads.known.len() < 64 && key.len() <= 128) {
            reads.known.insert(key.to_owned(), found.clone());
        }
        found
    }

    // [kind, fields...] for place_api.luau to build, or [nil, value]
    fn pack(&self, lua: &Lua, value: &Variant, property: Option<&Property>, object: Option<Id>) -> mlua::Result<Vec<Value>> {
        let kind = |name: &str, fields: &[f32]| -> mlua::Result<Vec<Value>> {
            let mut packed = Vec::with_capacity(fields.len() + 1);
            packed.push(text(lua, name)?);
            packed.extend(fields.iter().map(|field| number(*field)));
            Ok(packed)
        };
        fn flat(lua: &Lua, name: &str, fields: impl Iterator<Item = f32>) -> mlua::Result<Vec<Value>> {
            Ok(vec![text(lua, name)?, Value::Table(lua.create_sequence_from(fields.map(f64::from))?)])
        }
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
            Ok(match crate::enum_name(enumeration, value) {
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
            Variant::NumberSequence(v) => flat(lua, "NumberSequence", v.keypoints.iter().flat_map(|k| [k.time, k.value, k.envelope]))?,
            Variant::ColorSequence(v) => flat(lua, "ColorSequence", v.keypoints.iter().flat_map(|k| [k.time, k.color.r, k.color.g, k.color.b]))?,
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
            let property = self.property(id, class, key);
            let aliases: &[&str] = &property.aliases;
            let names = property.exact.then_some(key).into_iter().chain(aliases.iter().copied());
            let mut mismatch = None;
            for name in names {
                if property.wants == Some(VariantType::Ref) {
                    if let Some(found) = self.tree.reference(id, name) {
                        return Ok(plain(Value::LightUserData(handle(Some(found)))));
                    }
                    continue;
                }
                let exact = name == key;
                let value = match property.dom_key {
                    Some(key) if exact => self.tree.read_key(id, key),
                    _ => self.tree.read(id, name),
                };
                let Some(value) = value else { continue };
                if !exact && property.wants.is_some_and(|wants| !Self::fits(&value, wants)) {
                    mismatch.get_or_insert(name);
                    continue;
                }
                let object = if matches!(&*value, Variant::Content(_)) { self.tree.reference(id, name) } else { None };
                return self.pack(lua, &value, Some(&property), object);
            }
            if property.wants == Some(VariantType::Ref) {
                // files do not store Workspace.Terrain
                let terrain = if key == "Terrain" { self.first(Some(id), false, |id| self.tree.class(id) == key) } else { None };
                return Ok(plain(terrain.map_or(Value::Nil, |id| Value::LightUserData(handle(Some(id))))));
            }
            if let Some(value) = self.computed(id, key) {
                return Ok(value);
            }
            if let Some(name) = mismatch {
                if !quiet {
                    problem = Some(format!("{class} keeps {key} as {name}: read {name}"));
                }
            } else {
                if let Some(default) = property.default {
                    if property.wants.is_none_or(|wants| Self::fits(default, wants)) {
                        return self.pack(lua, default, Some(&property), None);
                    }
                }
                if !quiet && property.wants.is_some() {
                    problem = Some(format!("The file does not store {key} of this {class}, and its default is not known"));
                }
            }
        }
        if quiet {
            return Ok(plain(Value::Nil));
        }
        if problem.is_none()
            && let Some(child) = self.child(id, key.as_bytes())
        {
            return Ok(plain(Value::LightUserData(handle(Some(child)))));
        }
        let problem = problem.unwrap_or_else(|| format!("{key} is not a valid member of {class} \"{}\"", self.path(id)));
        Ok(vec![text(lua, "Error")?, text(lua, problem)?])
    }

    // what Roblox works out from the stored CFrame or TimeOfDay
    fn computed(&self, id: Id, key: &str) -> Option<Vec<Value>> {
        if key == "ClockTime" {
            let time = self.tree.read(id, "TimeOfDay");
            let Variant::String(time) = time.as_deref()? else { return None };
            let mut parts = time.split(':').filter_map(|part| part.parse::<f64>().ok());
            let (hours, minutes, seconds) = (parts.next()?, parts.next()?, parts.next()?);
            return parts.next().is_none().then(|| plain(number(hours + minutes / 60.0 + seconds / 3600.0)));
        }
        if !matches!(key, "Position" | "Orientation" | "Rotation") {
            return None;
        }
        let frame = self.tree.read(id, "CFrame");
        let Variant::CFrame(frame) = frame.as_deref()? else { return None };
        if key == "Position" {
            let p = &frame.position;
            return Some(plain(Value::Vector(Vector::new(p.x, p.y, p.z))));
        }
        let [x, y, z] = crate::orientation(&frame.orientation);
        Some(plain(Value::Vector(Vector::new(x, y, z))))
    }

    fn attributes(&self, id: Option<Id>) -> Option<Cow<'a, Attributes>> {
        let id = id?;
        ["Attributes", "AttributesSerialize"].iter().find_map(|name| match self.tree.read(id, name)? {
            Cow::Borrowed(Variant::Attributes(all)) => Some(Cow::Borrowed(all)),
            Cow::Owned(Variant::Attributes(all)) => Some(Cow::Owned(all)),
            _ => None,
        })
    }

    fn has_tag(&self, id: Option<Id>, tag: &str) -> bool {
        let tags = id.and_then(|id| self.tree.read(id, "Tags"));
        matches!(tags.as_deref(), Some(Variant::Tags(tags)) if tags.iter().any(|name| name == tag))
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
        let matches = class.as_deref().filter(|&class| class != b"Instance" && class != b"Object")
            .map(|class| self.class_test(class));
        if matches.is_none() && name.is_none() && tag.is_none() {
            return self.descendants(lua, under);
        }
        let found: Vec<Id> = self.walk(under).filter(|&id| {
            matches.as_ref().is_none_or(|matches| matches(id))
                && name.as_ref().is_none_or(|name| crate::name_matches(self.tree.name(id), name))
                && tag.as_ref().is_none_or(|tag| self.has_tag(Some(id), tag))
        }).collect();
        lua.create_sequence_from(found.into_iter().map(|id| handle(Some(id))))
    }

    fn to_json(&self, value: &Value, depth: usize, budget: &mut JsonBudget) -> mlua::Result<serde_json::Value> {
        if depth > DEPTH {
            return Err(Error::runtime("the table is too deep or holds itself"));
        }
        budget.charge(JSON_VALUE)?;
        if Instant::now() > self.deadline {
            return Err(stop("time", "the script ran out of time while its value became JSON: return less".into()));
        }
        Ok(match value {
            Value::Nil => json!(null),
            Value::Boolean(v) => json!(v),
            Value::Integer(v) => json!(v),
            Value::Number(v) => json_number(*v),
            Value::String(v) => serde_json::Value::String(budget.lua_string(v)?),
            Value::Vector(v) => serde_json::Value::Array(vec![json_number(v.x().into()), json_number(v.y().into()), json_number(v.z().into())]),
            Value::LightUserData(v) => serde_json::Value::String(budget.string(self.path(id_of(*v)))?),
            Value::Table(table) => {
                if let Some(plain) = table.metatable().and_then(|meta| meta.raw_get::<mlua::Function>("__json").ok()) {
                    return self.to_json(&plain.call(table)?, depth + 1, budget);
                }
                let mut fields = Map::new();
                let mut suffixes = HashMap::new();
                // A large cyclic table can appear at every level before the depth check fires.
                let mut list = Vec::with_capacity(table.raw_len().min(4096));
                for pair in table.pairs::<Value, Value>() {
                    let (key, value) = pair?;
                    let value = self.to_json(&value, depth + 1, budget)?;
                    if key.as_f64().or(key.as_integer().map(|key| key as f64)) == Some(list.len() as f64 + 1.0) && fields.is_empty() {
                        list.push(value);
                        continue;
                    }
                    let key = match &key {
                        Value::String(key) => budget.lua_string(key)?,
                        Value::Number(key) => short(*key),
                        Value::LightUserData(key) => budget.string(self.path(id_of(*key)))?,
                        key => budget.string(key.to_string()?)?,
                    };
                    keep(&mut fields, &mut suffixes, key, value);
                }
                if fields.is_empty() {
                    return Ok(serde_json::Value::Array(list));
                }
                for (index, value) in list.into_iter().enumerate() {
                    keep(&mut fields, &mut suffixes, (index + 1).to_string(), value);
                }
                serde_json::Value::Object(fields)
            }
            other => json!(format!("<{}>", other.type_name())),
        })
    }
}

/// Two keys can have one text: instances with the same path, or 1 and "1". The later ones get #2, #3 and so on.
fn keep(fields: &mut Map<String, serde_json::Value>, suffixes: &mut HashMap<String, usize>, key: String, value: serde_json::Value) {
    use serde_json::map::Entry;

    let key = match fields.entry(key) {
        Entry::Vacant(slot) => {
            slot.insert(value);
            return;
        }
        Entry::Occupied(slot) => slot.key().clone(),
    };
    let mut number = suffixes.get(&key).copied().unwrap_or(1);
    loop {
        number += 1;
        if let Entry::Vacant(slot) = fields.entry(format!("{key}#{number}")) {
            slot.insert(value);
            suffixes.insert(key, number);
            return;
        }
    }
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

/// The error in one line, with the line of the script where it happened, the reason, and whether a module raised it.
fn message(error: &Error, memory: usize) -> (String, &'static str, bool) {
    let (mut cause, mut trace, mut module) = (error, "", false);
    loop {
        cause = match cause {
            Error::CallbackError { traceback, cause } => {
                trace = if trace.is_empty() { traceback } else { trace };
                cause
            }
            Error::WithContext { context, cause } => {
                module |= context == IN_MODULE;
                cause
            }
            _ => break,
        };
    }
    let reason = match cause {
        Error::MemoryError(_) => "memory",
        other => other.downcast_ref::<Stop>().map_or("error", |stop| stop.reason),
    };
    let full = match cause {
        Error::RuntimeError(text) | Error::SyntaxError { message: text, .. } => text.clone(),
        Error::MemoryError(_) => {
            let higher = if memory < MAX_MEMORY * MB { format!(" (memory goes up to {MAX_MEMORY})") } else { String::new() };
            format!("the script needs more than {} MB{higher}", memory / MB)
        }
        other => other.to_string(),
    };
    let (text, rest) = full.split_once("\nstack traceback:").unwrap_or((&full, trace));
    if text.starts_with("script:") {
        return (text.to_owned(), reason, module);
    }
    let line = rest.lines().find_map(|line| line.trim().strip_prefix("script:")).and_then(|line| line.split(|c: char| !c.is_ascii_digit()).next());
    let said = line.filter(|line| !line.is_empty()).map_or_else(|| text.to_owned(), |line| format!("script:{line}: {text}"));
    (said, reason, module)
}

/// A nil that is a global of the engine reads like a mistake in the script. Name the global.
fn engine_only(said: &str, code: &str) -> Option<String> {
    static NIL_GLOBAL: LazyLock<regex::Regex> = LazyLock::new(|| {
        regex::Regex::new(r"(?:^|[^.:\w])(TweenInfo|Random|Ray|RaycastParams|OverlapParams|DateTime|Region3|Region3int16|Vector2int16|Vector3int16|Axes|Faces|PathWaypoint|SharedTable|script|shared|tick|delay|spawn|wait)\s*(?:[.:]\s*(\w+)|\()").unwrap()
    });
    let field = said.split_once("attempt to index nil with '").and_then(|(_, rest)| rest.split('\'').next());
    if field.is_none() && !said.contains("attempt to call a nil value") {
        return None;
    }
    let line = said.strip_prefix("script:")?.split(':').next()?.parse::<usize>().ok()?;
    let line = code.lines().nth(line.checked_sub(1)?)?;
    let name = NIL_GLOBAL.captures_iter(line).find(|found| found.get(2).map(|key| key.as_str()) == field)?.get(1)?.as_str();
    (!code.contains(&format!("local {name}"))).then(|| format!("{said}. {name} exists only in the engine, not in run: check this with play_test"))
}

fn same_file(asked: &str, file: &str) -> bool {
    // By the text alone: looking at a path can reach another computer, and wait for it past the limit of the script.
    let full = |path: &str| std::path::absolute(path).ok().map(|path| {
        let text = path.to_string_lossy().replace('\\', "/");
        if cfg!(windows) { text.to_lowercase() } else { text }
    });
    asked == file || full(asked).is_some_and(|asked| Some(asked) == full(file))
}

pub fn run(tree: &dyn Tree, options: &Options, file: &str, opened: Duration) -> serde_json::Value {
    let started = Instant::now();
    let clock = Clock { phase: Cell::new(LOAD), since: Cell::new(started), spent: Cell::new([opened, Duration::ZERO, Duration::ZERO, Duration::ZERO]) };
    let script = Script {
        tree,
        is_place: matches!(file.rsplit('.').next().map(str::to_ascii_lowercase).as_deref(), Some("rbxl" | "rbxlx")),
        properties: RefCell::default(),
        ancestry: RefCell::default(),
        siblings: RefCell::default(),
        indexed: Cell::new(0),
        path_names: RefCell::default(),
        deadline: started + options.limit,
    };
    let output = RefCell::new(Output { text: String::new(), total: 0, from: options.offset, to: options.offset.saturating_add(options.max_chars) });
    let exited = Cell::new(None);
    let missed = RefCell::new(None);
    let lua = Lua::new();
    let (limit, memory) = (options.limit, options.memory);
    let peak = Rc::new(Cell::new(0));
    let seen = peak.clone();
    let interrupt = lua.set_interrupt_oneshot(move |lua| {
        if started.elapsed() > limit {
            return Err(stop("time", format!("the script did not finish within {} s (timeout goes up to {MAX_SECONDS})", limit.as_secs())));
        }
        let used = lua.used_memory();
        seen.set(used.max(seen.get()));
        // The heap also holds what the script already dropped. Only what it still uses can be too much, and the
        // eighth that must come free keeps a script near its limit from collecting at every tick.
        if used > memory {
            lua.gc_collect()?;
            if lua.used_memory() > memory / 8 * 7 {
                return Err(Error::MemoryError(String::new()));
            }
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
        let returned = execute(&lua, &script, options, file, &output, &exited, &missed, &clock);
        drop(finished);
        returned
    });
    peak.set(peak.get().max(lua.used_memory()));
    drop(lua);
    let output = output.into_inner();
    let end = options.offset + output.text.chars().count();
    let more = end < output.total;
    let mut result = json!({
        "output": output.text,
        "output_chars": output.total,
        "truncated": more,
        "instances": tree.len(),
        "seconds": seconds(started.elapsed()),
    });
    let peak = peak.get();
    if peak > options.memory / 2 {
        result["peak_mb"] = json!(peak.div_ceil(MB));
    }
    if more {
        result["next_offset"] = json!(end);
    }
    match returned {
        Ok(Some(value)) => {
            // Keep the prefix, even when an array would take hundreds of MB as text.
            let mut shown = Output { text: String::new(), total: 0, from: 0, to: options.max_chars };
            if let Some(text) = value.as_str() {
                shown.write(text);
            } else {
                std::fmt::write(&mut shown, format_args!("{value}")).expect("writing into a string cannot fail");
            }
            if shown.total > options.max_chars {
                result["returned"] = serde_json::Value::String(shown.text);
                result["returned_chars"] = json!(shown.total);
                result["truncated"] = json!(true);
            } else {
                result["returned"] = value;
            }
        }
        // a pcall or a coroutine kept the exit from ending the script
        Ok(None) => {
            if let Some(code) = exited.get().filter(|code| *code != 0.0) {
                result["exit_code"] = json!(code as i64);
            }
        }
        Err(error) => match (message(&error, options.memory), exited.get()) {
            ((said, ..), Some(code)) if said.ends_with(EXIT) => {
                if code != 0.0 {
                    result["exit_code"] = json!(code as i64);
                }
            }
            ((said, reason, in_module), _) => {
                let last = clock.enter(0);
                result["error"] = json!(engine_only(&said, &options.code).unwrap_or(said));
                result["stopped"] = stopped(reason, if in_module { LOAD } else { last }, &clock.spent.get()[..=last]);
                result["stopped"]["peak_mb"] = json!(peak.div_ceil(MB));
                result["stopped"]["limit_mb"] = json!(options.memory / MB);
                result.as_object_mut().unwrap().remove("peak_mb");
            }
        },
    }
    // The script may have caught the error of a file that is not there, and then failed or gone on without it.
    if let Some(asked) = missed.into_inner().filter(|asked| !result["error"].as_str().is_some_and(|said| said.contains(asked.as_str()))) {
        result["missing"] = json!(options.absent(&asked));
    }
    result
}

fn execute(
    lua: &Lua, script: &Script, options: &Options, file: &str, output: &RefCell<Output>, exited: &Cell<Option<f64>>,
    missed: &RefCell<Option<String>>, clock: &Clock,
) -> mlua::Result<Option<serde_json::Value>> {
    lua.scope(|scope| {
        let native = lua.create_table()?;
        macro_rules! native {
            ($name:literal, $function:expr) => {
                native.raw_set($name, scope.create_function($function)?)?
            };
        }
        native!("get", |lua, (at, key, quiet): (LightUserData, LuaString, Option<bool>)| {
            let key = key.as_bytes();
            script.get(lua, id_of(at), &String::from_utf8_lossy(&key), quiet == Some(true)).map(MultiValue::from_vec)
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
        native!("isA", |_, (at, class): (LightUserData, LuaString)| Ok(script.is_a(script.class(id_of(at)), &class.as_bytes())));
        native!("children", |lua, at: LightUserData| {
            lua.create_sequence_from(script.children(id_of(at)).iter().map(|id| handle(Some(*id))))
        });
        native!("descendants", |lua, at: LightUserData| script.descendants(lua, id_of(at)));
        native!("query", |lua, (at, wanted): (LightUserData, Option<Table>)| script.query(lua, id_of(at), wanted));
        native!("findName", |_, (at, name, recursive): (LightUserData, LuaString, Option<bool>)| {
            Ok(light(script.find_name(id_of(at), recursive == Some(true), &name.as_bytes())))
        });
        native!("findClass", |_, (at, class): (LightUserData, LuaString)| {
            let class = class.as_bytes();
            Ok(light(script.first(id_of(at), false, |id| script.tree.class(id).as_bytes() == &*class)))
        });
        native!("findIsA", |_, (at, class, recursive): (LightUserData, LuaString, Option<bool>)| {
            let class = class.as_bytes();
            Ok(light(script.first(id_of(at), recursive == Some(true), script.class_test(&class))))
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
            Ok(light(script.ancestors(id_of(at)).find(|id| script.is_a(script.tree.class(*id), &class))))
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
        native!("tags", |lua, at: LightUserData| {
            let tags = id_of(at).and_then(|id| script.tree.read(id, "Tags"));
            match tags.as_deref() {
                Some(Variant::Tags(tags)) => lua.create_sequence_from(tags.iter()),
                _ => lua.create_table(),
            }
        });
        native!("hasTag", |_, (at, tag): (LightUserData, String)| Ok(script.has_tag(id_of(at), &tag)));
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
            let Some(all) = script.attributes(id_of(at)) else { return lua.create_table() };
            let attributes = all.iter();
            let rows = lua.create_table_with_capacity(attributes.size_hint().0, 0)?;
            for (index, (name, value)) in attributes.enumerate() {
                let packed = script.pack(lua, value, None, None)?;
                let row = lua.create_table_with_capacity(packed.len(), 2)?;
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
            let item = value.and_then(|value| crate::enum_name(found.name, value));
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
            output.borrow_mut().write(&String::from_utf8_lossy(&text.as_bytes()));
            Ok(())
        });
        native.raw_set("os", std::env::consts::OS)?;
        native.raw_set("arch", std::env::consts::ARCH)?;
        native!("isFile", |_, asked: String| Ok(same_file(&asked, file)));
        native!("fileSize", |_, ()| Ok(std::fs::metadata(file).map(|data| data.len() as f64).unwrap_or(0.0)));
        native!("stop", |_, code: Option<f64>| -> mlua::Result<()> {
            exited.set(Some(code.unwrap_or(0.0)));
            Err(Error::runtime(EXIT))
        });
        native!("encode", |_, (value, pretty): (Value, bool)| {
            let value = script.to_json(&value, 0, &mut JsonBudget(JSON))?;
            Ok(if pretty { serde_json::to_string_pretty(&value).map_err(Error::external)? } else { value.to_string() })
        });
        native!("decode", |lua, text: LuaString| {
            from_json(lua, &serde_json::from_slice(&text.as_bytes()).map_err(Error::external)?)
        });
        native!("given", |_, (asked, chunk, module): (String, Option<String>, bool)| {
            options.given(&asked, options.source_of(chunk.as_deref()), module)
        });
        native!("missing", |_, (asked, module): (String, bool)| -> mlua::Result<()> {
            missed.borrow_mut().get_or_insert_with(|| asked.clone());
            Err(Error::runtime(options.missing(&asked, module, file)))
        });
        native!("text", |lua, index: usize| lua.create_string(&options.files[index].text));
        native!("load", |lua, index: usize| {
            let given = &options.files[index];
            let before = clock.enter(LOAD);
            let value = lua.load(given.text.as_str()).set_name(format!("={}", given.name)).call::<Value>(());
            clock.enter(before);
            value.map_err(|error| error.context(IN_MODULE))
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
        let chunk = lua.load(options.code.as_str()).set_name("=script").into_function()?;
        clock.enter(RUN);
        let results: MultiValue = chunk.call(())?;
        clock.enter(WRITE);
        let mut budget = JsonBudget(JSON);
        Ok(match results.len() {
            0 => None,
            1 => Some(script.to_json(&results[0], 0, &mut budget)?),
            _ => Some(serde_json::Value::Array(results.iter().enumerate().map(|(index, value)| {
                script.to_json(value, index.min(1), &mut budget)
            }).collect::<mlua::Result<_>>()?)),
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
        run(&Dom::new(sample()), &Options::parse(&request).unwrap(), file, Duration::ZERO)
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
    fn repeated_name_searches_keep_the_first_sibling_and_the_shallowest_match() {
        let needle = || InstanceBuilder::new("Part").with_name("Portão");
        let folder = |name: &str| InstanceBuilder::new("Folder").with_name(name);
        let workspace = InstanceBuilder::new("Workspace").with_name("Workspace")
            .with_child(folder("Deep").with_child(folder("Inside").with_child(needle())))
            .with_child(folder("Near").with_child(needle()))
            .with_child(folder("Twin"))
            .with_children((0..INDEX_CHILDREN).map(|_| folder("Twin")))
            .with_child(folder("Tail"));
        let tree = Dom::new(WeakDom::new(InstanceBuilder::new("DataModel").with_child(workspace)));
        let options = Options::parse(&json!({"code": r#"
            local w = workspace
            local first = w:GetChildren()[3]
            assert(w:FindFirstChild("Absent") == nil)
            assert(w:FindFirstChild("Twin") == first and w.Twin == first)
            assert(w:FindFirstChild("Tail") == w.Tail and w:Read("Tail") == nil)
            assert(w:FindFirstChild("Portão") == nil)
            local all = w:GetDescendants()
            local query = place:Query{under=w}
            assert(#all == #query)
            for i, one in all do assert(query[i] == one) end
            return w:FindFirstDescendant("Portão"), w:FindFirstChildWhichIsA("BasePart", true),
                w:Query{name="PORTÃO", class="BasePart"}, #place:Query{class="Object"}
        "#})).unwrap();
        let result = run(&tree, &options, "map.rbxl", Duration::ZERO);
        assert_eq!(result["returned"], json!(["Workspace.Near.Portão", "Workspace.Near.Portão",
            ["Workspace.Deep.Inside.Portão", "Workspace.Near.Portão"], tree.len()]), "{result}");
    }

    #[test]
    fn columns_and_individual_properties_supply_the_same_aliases_and_defaults() {
        let mut tags = Tags::new();
        tags.push("Gear");
        let part = InstanceBuilder::new("MeshPart").with_name("Handle")
            .with_property("MeshId", rbx_dom_weak::types::ContentId::from("rbxassetid://123"))
            .with_property("CFrame", CFrame::new(Vector3::new(1.0, 2.0, 3.0), Matrix3::identity()))
            .with_property("Attributes", Attributes::new().with("Level", 4.0f64))
            .with_property("Tags", tags);
        let model = InstanceBuilder::new("Model").with_name("Gear").with_property("PrimaryPart", part.referent()).with_child(part);
        let source = WeakDom::new(InstanceBuilder::new("DataModel").with_child(model));
        let mut bytes = Vec::new();
        rbx_binary::to_writer(&mut bytes, &source, source.root().children()).unwrap();
        let place = crate::place::Place::open(bytes).unwrap();
        let dom = Dom::new(source);
        let options = Options::parse(&json!({"code": r#"
            local p = place.Gear.PrimaryPart
            local tags, attributes = p:GetTags(), p:GetAttributes()
            assert(tags[1] == "Gear" and attributes.Level == 4)
            tags[1], attributes.Level = "Changed", 5
            return p.MeshId, p.MeshContent.Uri, p.Position, p.Anchored, p:GetAttribute("Level"), p:GetTags(),
                p:HasTag("Gear"), p:HasTag("gear"), #place:Query{tag="Gear"}, p:Read("Unknown")
        "#})).unwrap();
        for tree in [&dom as &dyn Tree, &place] {
            let result = run(tree, &options, "gear.rbxm", Duration::ZERO);
            assert_eq!(tree.fault(), None);
            assert_eq!(result["returned"], json!(["rbxassetid://123", "rbxassetid://123", [1, 2, 3], false, 4, ["Gear"],
                true, false, 1, null]), "{result}");
        }
    }

    #[test]
    fn json_budget_counts_escaped_strings_and_keys() {
        let key = "A\0\"🧭";
        let mut budget = JsonBudget(json!(key).to_string().len());
        assert_eq!(budget.string(key.into()).unwrap(), key);
        assert_eq!(budget.0, 0);
        assert!(budget.string(String::new()).unwrap_err().to_string().contains("return less"));
        let lua = Lua::new();
        let raw = lua.create_string([0xff, 0]).unwrap();
        let mut budget = JsonBudget(json!("\u{fffd}\0").to_string().len());
        assert_eq!(budget.lua_string(&raw).unwrap(), "\u{fffd}\0");
        assert_eq!(budget.0, 0);
        assert!(budget.lua_string(&raw).is_err());
    }

    #[test]
    fn duplicate_paths_skip_suffixes_already_taken_by_real_names() {
        let mut fields = Map::new();
        let mut suffixes = HashMap::new();
        for (index, key) in ["Part#2", "Part", "Part", "Part#4", "Part", "Part#2"].into_iter().enumerate() {
            keep(&mut fields, &mut suffixes, key.to_owned(), json!(index));
        }
        assert_eq!(serde_json::Value::Object(fields), json!({
            "Part#2": 0, "Part": 1, "Part#3": 2, "Part#4": 3, "Part#5": 4, "Part#2#2": 5,
        }));
    }

    #[test]
    fn a_truncated_array_counts_json_escapes_and_whole_characters() {
        let expected = json!(["Água", ".\n", 1, true]).to_string();
        let answer = ask("map.rbxl", json!({"code": r#"return {"Água", ".\n", 1, true}"#, "max_chars": 4}));
        assert_eq!(answer["returned"], expected.chars().take(4).collect::<String>());
        assert_eq!(answer["returned_chars"], expected.chars().count());
        assert_eq!(answer["truncated"], true);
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
            ("require('./helper')", "no module ./helper: name the file in files"),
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
    fn an_early_stop_names_the_reason_the_phase_and_the_memory() {
        for (code, reason, phase) in [
            ("while true do end", "time", "run"), ("error('no')", "error", "run"), ("local = 1", "error", "load"),
            ("local all = {} while true do table.insert(all, string.rep('x', 1000) .. #all) end", "memory", "run"),
            ("local t = {} for _ = 1, 40 do t = {t, t} end return t", "output", "write"),
            ("local ok, problem = pcall(function() while true do end end) error(problem)", "time", "run"),
        ] {
            // a slow computer needs more than 5 s to reach the other limits
            let answer = ask("map.rbxl", json!({"code": code, "timeout": if reason == "time" { 5 } else { 50 }}));
            let stopped = &answer["stopped"];
            assert_eq!((&stopped["reason"], &stopped["phase"]), (&json!(reason), &json!(phase)), "{code}: {answer}");
            assert!(stopped["seconds"][phase].is_number() && stopped["limit_mb"] == 256, "{answer}");
            assert_eq!(stopped["peak_mb"].as_u64().unwrap() > 256, reason == "memory", "{answer}");
        }
        let small = ask("map.rbxl", json!({"code": "return 1"}));
        assert!(small.get("stopped").is_none() && small.get("peak_mb").is_none(), "{small}");
    }

    #[test]
    fn the_memory_limit_counts_what_a_script_keeps_and_can_be_raised() {
        let keep = |mb: usize, dropped: usize| format!("local all = {{}} for i = 1, {mb} do all[i] = string.rep('x', 2^20 - 100) .. i end \
            for i = 1, {dropped} do local _ = string.rep('y', 2^20 - 100) .. i end return #all");
        // 150 MB in use and 600 MB dropped: the heap passes the limit and the script does not
        let answer = ask("map.rbxl", json!({"code": keep(150, 600), "timeout": 50}));
        assert_eq!(answer["returned"], 150, "{answer}");
        assert!(answer["peak_mb"].as_u64().unwrap() > 128, "{answer}");
        let answer = ask("map.rbxl", json!({"code": keep(400, 0), "timeout": 50}));
        assert!(answer["error"].as_str().unwrap().contains("more than 256 MB (memory goes up to 1024)"), "{answer}");
        let answer = ask("map.rbxl", json!({"code": keep(400, 0), "timeout": 50, "memory": 1024}));
        assert_eq!(answer["returned"], 400, "{answer}");
    }

    #[test]
    fn a_script_uses_the_files_that_were_named_and_learns_all_that_are_missing() {
        let folder = std::env::temp_dir().join(format!("luau_place_files_{}", std::process::id()));
        std::fs::create_dir_all(folder.join("lib/deep")).unwrap();
        let write = |name: &str, text: &str| {
            let path = folder.join(name);
            std::fs::write(&path, text).unwrap();
            path.to_string_lossy().into_owned()
        };
        let main = write("main.luau", "local lib = require('./lib') return lib.sum(2), lib == require('./lib'), \
            require('@lune/serde').decode('json', require('@lune/fs').readFile('data.json')).n");
        let files = json!([
            write("lib/init.luau", "\u{feff}local add = require('./lib/deep/add') return { sum = function(n) return add(n, 1) end }"),
            write("lib/deep/add.luau", "return function(a, b) return a + b end"), write("data.json", "{\"n\": 7}"),
        ]);
        let answer = ask("map.rbxl", json!({"script": main, "files": files}));
        assert_eq!(answer["returned"], json!([3, true, 7]), "{answer}");

        // one failure names every file that a later run would ask for
        let code = "-- require('./comment')\nlocal a = require('./a') local b = require(\"pkg/b\") require('@lune/fs').readFile('c.json')";
        let answer = ask("map.rbxl", json!({"code": code, "files": files}));
        assert_eq!(answer["error"], "script:2: no module ./a: name the file in files. All that is missing: ./a, pkg/b, c.json");
        let answer = ask("map.rbxl", json!({"code": "pcall(require, './a') pcall(require, './b') require('./b') while true do end", "timeout": 1}));
        assert!(answer["error"].as_str().unwrap().contains("no module ./b"), "{answer}");
        let answer = ask("map.rbxl", json!({"code": "pcall(function() return require('./a'), require('./b') end) while true do end", "timeout": 1}));
        assert_eq!((&answer["stopped"]["reason"], &answer["missing"]), (&json!("time"), &json!(["./a", "./b"])), "{answer}");
        // a file that is not there, and a place in files, are refused together before the run
        let refused = Options::parse(&json!({"code": "return 1", "files": ["absent1.luau", "absent2.json", "b.rbxl"]})).err().unwrap();
        assert!(["absent1.luau", "absent2.json", "b.rbxl is a place"].iter().all(|said| refused.contains(said)), "{refused}");

        let broken = json!([write("broken.luau", "\nerror('boom')"), write("loop.luau", "return require('./loop')")]);
        let answer = ask("map.rbxl", json!({"code": "\nreturn require('./broken')", "files": broken}));
        assert_eq!((&answer["error"], &answer["stopped"]["phase"]), (&json!("script:2: broken.luau:2: boom"), &json!("load")), "{answer}");
        let answer = ask("map.rbxl", json!({"code": "return require('./loop')", "files": broken}));
        assert!(answer["error"].as_str().unwrap().contains("required while it loads"), "{answer}");
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn a_global_of_the_engine_is_not_taken_for_a_mistake_in_the_script() {
        for (code, name) in [("return TweenInfo.new(1)", "TweenInfo"), ("local a = 1\nreturn script.Parent", "script"), ("return tick()", "tick")] {
            assert!(problem(code).ends_with(&format!("{name} exists only in the engine, not in run: check this with play_test")), "{}", problem(code));
        }
        // the engine has one, but it is not what was nil
        for code in ["local a a.new = Random", "local tick tick()", "local a = nil a() task.wait()"] {
            assert!(!problem(code).contains("engine"), "{}", problem(code));
        }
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
    fn a_script_that_grows_after_metadata_stops_at_the_first_extra_byte() {
        let mut bytes = vec![b'a'; MAX_SCRIPT as usize];
        assert_eq!(read_script("a.luau", bytes.as_slice(), MAX_SCRIPT).unwrap().len(), MAX_SCRIPT as usize);
        bytes.extend_from_slice("é more".as_bytes());
        let mut input = bytes.as_slice();
        let error = read_script("a.luau", &mut input, MAX_SCRIPT).unwrap_err();
        assert!(error.contains("a script holds"), "{error}");
        assert_eq!(input.len(), bytes.len() - MAX_SCRIPT as usize - 1);
        let size = bytes.len() as u64;
        assert_eq!(read_script("a.luau", &mut input, size).unwrap_err(),
            format!("a.luau has {size} bytes and a script holds {MAX_SCRIPT} at most"));
        assert_eq!(input.len(), bytes.len() - MAX_SCRIPT as usize - 1);
        assert!(read_script("a.luau", &[0xff][..], 1).unwrap_err().starts_with("cannot read a.luau: "));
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
