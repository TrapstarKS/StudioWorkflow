//! `play_test` with `local_scripts`: the workspace's script files (`studio/<place>/Files`, named
//! as `paths` names them) played over the saved place. Only the copy in memory changes.

use crate::paths;
use kiu_core::{Doc, Ref, Variant};
use rbx_types::Enum;
use serde_json::{Map, Value, json};
use std::collections::{HashMap, HashSet};
use std::path::Path;

const LISTED: usize = 20;

#[derive(Default)]
pub struct Overlay {
    pub changed: Vec<String>,
    pub created: Vec<String>,
    pub same: usize,
    pub skipped: Vec<String>,
    /// scripts with no file; they play as the place has them
    pub only_in_place: Vec<String>,
}

impl Overlay {
    pub fn report(&self) -> Value {
        let mut out = Map::new();
        out.insert("changed".into(), listed(&self.changed));
        for (name, files) in [("created", &self.created), ("skipped", &self.skipped), ("only_in_place", &self.only_in_place)] {
            if !files.is_empty() {
                out.insert(name.into(), listed(files));
            }
        }
        out.insert("same".into(), json!(self.same));
        if self.changed.is_empty() && self.created.is_empty() {
            out.insert("note".into(), json!("no local script differs from this version of the place"));
        }
        Value::Object(out)
    }
}

fn listed(files: &[String]) -> Value {
    let mut shown: Vec<Value> = files.iter().take(LISTED).map(|file| json!(file)).collect();
    if files.len() > LISTED {
        shown.push(json!(format!("+{} more", files.len() - LISTED)));
    }
    Value::Array(shown)
}

// relative paths, `/`-separated
fn local_files(folder: &Path) -> std::io::Result<Vec<String>> {
    let mut found = Vec::new();
    let mut pending = vec![(folder.to_path_buf(), String::new())];
    while let Some((directory, prefix)) = pending.pop() {
        for entry in std::fs::read_dir(&directory)? {
            let entry = entry?;
            let Ok(name) = entry.file_name().into_string() else { continue };
            let relative = if prefix.is_empty() { name } else { format!("{prefix}/{name}") };
            if entry.file_type()?.is_dir() {
                pending.push((entry.path(), relative));
            } else if relative.ends_with(".luau") {
                found.push(relative);
            }
        }
    }
    Ok(found)
}

fn source(doc: &Doc, r: Ref) -> Option<String> {
    match doc.get_raw(r, "Source") {
        Some(Variant::String(text)) => Some(text.clone()),
        Some(_) => None,
        None => Some(String::new()),
    }
}

fn read(folder: &Path, file: &str) -> Result<String, String> {
    let bytes = std::fs::read(folder.join(file)).map_err(|e| format!("cannot be read ({e})"))?;
    String::from_utf8(bytes).map_err(|_| "is not UTF-8 text".to_string())
}

// class and run context come from the file name; the rest is Roblox's defaults
fn create(doc: &mut Doc, file: &str, text: String) -> Result<(), String> {
    let (folders, last) = file.rsplit_once('/').ok_or("is not under a service")?;
    let kind = last.split_once('.').and_then(|(stem, extension)| Some((paths::decode_segment(stem)?, paths::script_kind(extension)?)));
    let Some((name, (class, run_context))) = kind else {
        return Err("is not named as the plugin names a script".into());
    };
    let mut parent = doc.root();
    for (depth, segment) in folders.split('/').enumerate() {
        let Some(own) = paths::decode_segment(segment) else {
            return Err(format!("is under {segment}, which the saved place does not tell from its siblings"));
        };
        if depth == 0 && !paths::watched_root(&own) {
            return Err(format!("is under {own}, where scripts are not files"));
        }
        let mut named = doc.children_of(parent).iter().copied().filter(|&child| doc.get(child).is_some_and(|i| i.name == own));
        parent = match (named.next(), named.next()) {
            (Some(only), None) => only,
            (None, _) => return Err(format!("is new and its parent {own} is not in this version of the place")),
            _ => return Err(format!("is new and more than one {own} could be its parent")),
        };
    }
    if doc.children_of(parent).iter().any(|&child| doc.get(child).is_some_and(|i| i.name == name)) {
        return Err(format!("is new, but this version of the place has another {name} there (its class or run context changed)"));
    }
    let r = doc.create(class, parent);
    doc.set_name(r, &name);
    if let Some(value) = run_context.filter(|&value| value != 0) {
        doc.set_prop(r, "RunContext", Some(Variant::Enum(Enum::from_u32(value))));
    }
    doc.set_prop(r, "Source", Some(Variant::String(text)));
    Ok(())
}

/// Scripts the folder has no file for are left alone.
pub fn apply(doc: &mut Doc, folder: &Path) -> Result<Overlay, String> {
    let mut files = local_files(folder).map_err(|e| format!("cannot read the local scripts in {}: {e}", folder.display()))?;
    let mut layout = paths::Layout::default();
    layout.refresh(doc);
    let scripts: Vec<(Ref, String, bool)> = layout
        .scripts
        .iter()
        .map(|script| {
            let (file, ambiguous) = script.file(doc);
            (script.r, file, ambiguous)
        })
        .collect();

    // Windows and macOS keep a file's original case, so after renaming `main` to `Main` the
    // file may still be `main.luau`. Match case-insensitively.
    let mut on_disk: HashMap<String, Vec<&str>> = HashMap::new();
    for file in &files {
        on_disk.entry(file.to_lowercase()).or_default().push(file);
    }
    let mut in_place: HashMap<String, usize> = HashMap::new();
    for (_, file, _) in &scripts {
        *in_place.entry(file.to_lowercase()).or_default() += 1;
    }

    let mut out = Overlay::default();
    let mut matched = HashSet::new();
    for (r, file, ambiguous) in scripts {
        let folded = file.to_lowercase();
        let local = match on_disk.get(&folded).map(Vec::as_slice) {
            Some(names) if names.contains(&file.as_str()) => Some(file.as_str()),
            Some(&[only]) if in_place[&folded] == 1 => Some(only),
            _ => None,
        };
        matched.insert(folded);
        let Some(local) = local else {
            out.only_in_place.push(file);
            continue;
        };
        let text = match read(folder, local) {
            Ok(text) => text,
            Err(why) => {
                out.skipped.push(format!("{file} {why}"));
                continue;
            }
        };
        if source(doc, r).as_deref() == Some(text.as_str()) {
            out.same += 1;
        } else if ambiguous {
            out.skipped.push(format!("{file} differs, but siblings share a name on its path and the saved place does not tell which is which"));
        } else {
            doc.set_prop(r, "Source", Some(Variant::String(text)));
            out.changed.push(file);
        }
    }

    // sorted so `A.luau` is created before `A/B.luau` looks for it
    files.retain(|file| !matched.contains(&file.to_lowercase()));
    files.sort();
    for file in files {
        match read(folder, &file).and_then(|text| create(doc, &file, text)) {
            Ok(()) => out.created.push(file),
            Err(why) => out.skipped.push(format!("{file} {why}")),
        }
    }
    out.changed.sort();
    out.only_in_place.sort();
    Ok(out)
}
