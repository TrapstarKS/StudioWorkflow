//! `play_test` with `local_scripts`: the workspace's script files (`studio/<place>/Files`, named
//! as `paths` names them) played over the saved place. Only the copy in memory changes.

use crate::paths;
use kiu_core::{Doc, Ref, Variant};
use rbx_types::Enum;
use serde_json::{Map, Value, json};
use std::collections::{HashMap, HashSet};
use std::io::Read;
use std::path::Path;

const LISTED: usize = 20;
pub(super) const FOLDER_MARKER: &str = ".sw-create-folders";

#[derive(Default)]
pub struct Overlay {
    pub changed: Vec<String>,
    pub created: Vec<String>,
    pub create_folders: bool,
    pub created_folders: Vec<String>,
    pub same: usize,
    pub skipped: Vec<String>,
    /// scripts with no file; they play as the place has them
    pub only_in_place: Vec<String>,
}

impl Overlay {
    pub fn report(&self) -> Value {
        self.report_with_missing(None)
    }

    pub(super) fn report_with_missing(&self, only_in_place: Option<Value>) -> Value {
        let mut out = Map::new();
        out.insert("changed".into(), listed(&self.changed));
        if self.create_folders {
            out.insert("create_folders".into(), json!(true));
        }
        for (name, files) in [
            ("created", &self.created), ("created_folders", &self.created_folders),
            ("skipped", &self.skipped),
        ] {
            if !files.is_empty() {
                out.insert(name.into(), listed(files));
            }
        }
        if let Some(paths) = only_in_place {
            out.insert("only_in_place".into(), paths);
        } else if !self.only_in_place.is_empty() {
            out.insert("only_in_place".into(), listed(&self.only_in_place));
        }
        out.insert("same".into(), json!(self.same));
        if self.changed.is_empty() && self.created.is_empty() && self.skipped.is_empty() {
            out.insert("note".into(), json!("no local script differs from this version of the place"));
        }
        Value::Object(out)
    }
}

pub(super) fn plain(info: &std::fs::Metadata) -> bool {
    #[cfg(windows)]
    if std::os::windows::fs::MetadataExt::file_attributes(info) & 0x400 != 0 {
        return false;
    }
    !info.is_symlink()
}

// Only the host writes this file, in its private snapshot. Never follow a marker link.
pub(super) fn create_folders(folder: &Path) -> Result<bool, String> {
    let marker = folder.join(FOLDER_MARKER);
    let bad = "invalid local_scripts folder marker";
    let info = match std::fs::symlink_metadata(&marker) {
        Ok(info) => info,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(_) => return Err(bad.into()),
    };
    if !plain(&info) || !info.is_file() || info.len() != 2 {
        return Err(bad.into());
    }
    let mut bytes = Vec::new();
    std::fs::File::open(marker).and_then(|input| input.take(3).read_to_end(&mut bytes)).map_err(|_| bad)?;
    if bytes.as_slice() != b"1\n" {
        return Err(bad.into());
    }
    Ok(true)
}

fn listed(files: &[String]) -> Value {
    listed_paths(files.iter(), files.len())
}

pub(super) fn listed_paths<'a>(files: impl Iterator<Item = &'a String>, count: usize) -> Value {
    let mut shown: Vec<Value> = files.take(LISTED).cloned().map(Value::String).collect();
    if count > LISTED {
        shown.push(Value::String(format!("+{} more", count - LISTED)));
    }
    Value::Array(shown)
}

fn local_files(folder: &Path) -> std::io::Result<Vec<String>> {
    let mut found = Vec::new();
    let mut pending = vec![(folder.to_path_buf(), String::new())];
    while let Some((directory, prefix)) = pending.pop() {
        let info = std::fs::symlink_metadata(&directory)?;
        if !info.is_dir() || !plain(&info) {
            return Err(std::io::Error::other("expected a local_scripts directory without links"));
        }
        for entry in std::fs::read_dir(&directory)? {
            let entry = entry?;
            let name = entry.file_name().into_string().map_err(|_| std::io::Error::other("invalid local_scripts file name"))?;
            let relative = if prefix.is_empty() { name } else { format!("{prefix}/{name}") };
            let kind = entry.file_type()?;
            #[cfg(windows)]
            let linked = !plain(&entry.metadata()?);
            #[cfg(not(windows))]
            let linked = kind.is_symlink();
            if linked {
                return Err(std::io::Error::other("links are not allowed in local_scripts"));
            } else if kind.is_dir() {
                pending.push((entry.path(), relative));
            } else if relative.ends_with(".luau") {
                if !kind.is_file() {
                    return Err(std::io::Error::other("expected a regular local_scripts file"));
                }
                found.push(relative);
            }
        }
    }
    Ok(found)
}

fn source(doc: &Doc, r: Ref) -> Option<&str> {
    match doc.get_raw(r, "Source") {
        Some(Variant::String(text)) => Some(text.as_str()),
        Some(_) => None,
        None => Some(""),
    }
}

fn read(folder: &Path, file: &str, bytes: &mut Vec<u8>) -> Result<(), String> {
    bytes.clear();
    std::fs::File::open(folder.join(file)).and_then(|mut input| input.read_to_end(bytes))
        .map_err(|e| format!("cannot be read ({e})"))?;
    Ok(())
}

pub(super) fn take_text(bytes: &mut Vec<u8>) -> Result<String, String> {
    let mut text = String::from_utf8(std::mem::take(bytes)).map_err(|_| "is not UTF-8 text".to_string())?;
    if text.capacity() > text.len() * 2 {
        text.shrink_to_fit();
    }
    Ok(text)
}

fn script_base(file: &str) -> &str {
    let leaf = file.rsplit('/').next().unwrap();
    &file[..file.len() - leaf.len() + leaf.find('.').unwrap_or(leaf.len())]
}

struct Parents<'a> {
    // Leave failed scripts here so a child cannot turn one into a Folder.
    pending: HashSet<&'a str>,
    ambiguous: HashSet<&'a str>,
}

impl<'a> Parents<'a> {
    fn plan(files: &'a [String]) -> Self {
        let mut plan = Self { pending: HashSet::with_capacity(files.len()), ambiguous: HashSet::new() };
        let mut spelling = HashMap::with_capacity(files.len());
        let mut previous = "";
        for file in files {
            let base = script_base(file);
            if !plan.pending.insert(base) {
                plan.ambiguous.insert(base);
            }
            // Sorted siblings have already checked the spelling of shared directories.
            let parents = base.rmatch_indices('/')
                .take_while(|&(i, _)| !previous.starts_with(&base[..=i]))
                .map(|(i, _)| &base[..i]);
            for path in parents.chain([base]) {
                if let Some(previous) = spelling.insert(path.to_ascii_lowercase(), path)
                    && previous != path
                {
                    plan.ambiguous.extend([previous, path]);
                }
            }
            previous = base;
        }
        plan
    }
}

#[derive(Clone, Copy)]
enum Child {
    One(Ref),
    Many,
}

// Only the current branch survives between sorted files. A prefix includes its trailing slash.
struct Parent<'a> {
    prefix: &'a str,
    r: Ref,
    searched: bool,
    names: Option<HashMap<String, Child>>,
}

impl<'a> Parent<'a> {
    fn new(prefix: &'a str, r: Ref) -> Self {
        Self { prefix, r, searched: false, names: None }
    }

    fn child(&mut self, doc: &Doc, name: &str, fold: bool) -> Option<Child> {
        let children = doc.children_of(self.r);
        // A single lookup in a large Workspace should not copy all of its names.
        if !self.searched || children.len() < 16 {
            self.searched = true;
            let mut named = children.iter().copied().filter(|&r| {
                doc.get(r).is_some_and(|i| i.name == name || (fold && i.name.eq_ignore_ascii_case(name)))
            });
            let first = named.next()?;
            return Some(if named.next().is_some() { Child::Many } else { Child::One(first) });
        }
        let names = self.names.get_or_insert_with(|| {
            let mut index = HashMap::new();
            for &r in children {
                let Some(child) = doc.get(r) else { continue };
                let key = if fold { child.name.to_ascii_lowercase() } else { child.name.clone() };
                index.entry(key).and_modify(|found| *found = Child::Many).or_insert(Child::One(r));
            }
            index
        });
        (if fold { names.get(&name.to_ascii_lowercase()) } else { names.get(name) }).copied()
    }

    fn insert(&mut self, doc: &mut Doc, class: &str, mut name: String, fold: bool) -> Ref {
        let r = doc.create(class, self.r);
        doc.set_name(r, &name);
        if let Some(names) = &mut self.names {
            if fold {
                name.make_ascii_lowercase();
            }
            names.insert(name, Child::One(r));
        }
        r
    }
}

fn create<'a>(
    doc: &mut Doc, file: &'a str, text: String, plan: Option<&Parents<'_>>,
    stack: &mut Vec<Parent<'a>>, created: &mut Vec<String>,
) -> Result<(), String> {
    let (_, last) = file.rsplit_once('/').ok_or("is not under a service")?;
    let folders = &file[..file.len() - last.len()];
    let kind = last.split_once('.').and_then(|(stem, extension)| Some((paths::decode_segment(stem)?, paths::script_kind(extension)?)));
    let Some((name, (class, run_context))) = kind else {
        return Err("is not named as the plugin names a script".into());
    };
    if plan.is_some_and(|p| p.ambiguous.contains(script_base(file))) {
        return Err("has conflicting local script names or classes".into());
    }
    let fold = plan.is_some();
    while !folders.starts_with(stack.last().unwrap().prefix) {
        stack.pop();
    }
    let mut missing = Vec::new();
    let mut end = stack.last().unwrap().prefix.len();
    for segment in folders[end..].split_terminator('/') {
        let Some(own) = paths::decode_segment(segment) else {
            return Err(format!("is under {segment}, which the saved place does not tell from its siblings"));
        };
        let service = end == 0;
        if service && !paths::watched_root(&own) {
            return Err(format!("is under {own}, where scripts are not files"));
        }
        end += segment.len() + 1;
        let prefix = &folders[..end];
        let path = &folders[..end - 1];
        if plan.is_some_and(|p| p.ambiguous.contains(path) || p.pending.contains(path)) {
            return Err(format!("has an ambiguous or unavailable local parent {path}"));
        }
        if !missing.is_empty() {
            missing.push((prefix, own));
            continue;
        }
        let parent = match stack.last_mut().unwrap().child(doc, &own, fold) {
            Some(Child::One(only)) if fold && doc.get(only).is_some_and(|i| {
                i.name != own || (service && i.class.as_str() != own.as_str())
            }) => return Err(format!("has a conflicting parent {path}")),
            Some(Child::One(only)) => only,
            None if !service && fold => {
                missing.push((prefix, own));
                continue;
            }
            None => return Err(format!("is new and its parent {own} is not in this version of the place")),
            Some(Child::Many) => return Err(format!("is new and more than one {own} could be its parent")),
        };
        stack.push(Parent::new(prefix, parent));
    }
    if missing.is_empty() && stack.last_mut().unwrap().child(doc, &name, fold).is_some() {
        return Err(format!("is new, but this version of the place has another {name} there (its class or run context changed)"));
    }
    // A rejected leaf must not leave any new instances behind.
    for (prefix, own) in missing {
        let parent = stack.last_mut().unwrap().insert(doc, "Folder", own, fold);
        stack.push(Parent::new(prefix, parent));
        created.push(prefix[..prefix.len() - 1].to_owned());
    }
    let r = stack.last_mut().unwrap().insert(doc, class, name, fold);
    if let Some(value) = run_context.filter(|&value| value != 0) {
        doc.set_prop(r, "RunContext", Some(Variant::Enum(Enum::from_u32(value))));
    }
    doc.set_prop(r, "Source", Some(Variant::String(text)));
    Ok(())
}

// Return only files that do not match any saved script, even an ambiguous one.
fn apply_saved(doc: &mut Doc, folder: &Path, files: Vec<String>, out: &mut Overlay) -> Result<Vec<String>, String> {
    // Windows and macOS keep a file's original case, so after renaming `main` to `Main` the
    // file may still be `main.luau`. Match case-insensitively.
    let mut on_disk = HashMap::with_capacity(files.len());
    for (index, file) in files.iter().enumerate() {
        if on_disk.insert(file.to_ascii_lowercase(), index).is_some() {
            return Err("conflicting local_scripts file names".into());
        }
    }

    let scripts = paths::script_files(doc);
    if scripts.is_empty() {
        return Ok(files);
    }
    if files.is_empty() {
        out.only_in_place = scripts.into_iter().map(|(_, file, _)| file).collect();
        return Ok(files);
    }
    // Count collisions before applying any edits. Saved paths are percent-encoded ASCII.
    let mut counts = vec![0usize; files.len()];
    let mut folded = String::new();
    let matches: Vec<_> = scripts.iter().map(|(_, file, _)| {
        folded.clear();
        folded.push_str(file);
        folded.make_ascii_lowercase();
        let &index = on_disk.get(&folded)?;
        counts[index] += 1;
        Some(index)
    }).collect();
    drop(on_disk);
    let mut bytes = Vec::new();
    for ((r, file, ambiguous), index) in scripts.into_iter().zip(matches) {
        let Some(index) = index else {
            out.only_in_place.push(file);
            continue;
        };
        if counts[index] != 1 {
            out.skipped.push(format!("{file} matches more than one saved script"));
            continue;
        }
        if let Err(why) = read(folder, &files[index], &mut bytes) {
            out.skipped.push(format!("{file} {why}"));
            continue;
        }
        // Identical bytes are already valid UTF-8. Reuse their buffer on the next read.
        if source(doc, r).is_some_and(|text| text.as_bytes() == bytes.as_slice()) {
            out.same += 1;
            continue;
        }
        match take_text(&mut bytes) {
            Err(why) => out.skipped.push(format!("{file} {why}")),
            Ok(_) if ambiguous => out.skipped.push(format!("{file} differs, but siblings share a name on its path and the saved place does not tell which is which")),
            Ok(text) => {
                doc.set_prop(r, "Source", Some(Variant::String(text)));
                out.changed.push(file);
            }
        }
    }
    Ok(files.into_iter().zip(counts).filter_map(|(file, count)| (count == 0).then_some(file)).collect())
}

/// Scripts the folder has no file for are left alone.
pub fn apply(doc: &mut Doc, folder: &Path) -> Result<Overlay, String> {
    let files = local_files(folder).map_err(|e| format!("cannot read the local scripts in {}: {e}", folder.display()))?;
    let create_folders = create_folders(folder)?;
    let mut out = Overlay { create_folders, ..Default::default() };
    let mut files = apply_saved(doc, folder, files, &mut out)?;
    out.changed.sort_unstable();
    out.only_in_place.sort_unstable();
    if files.is_empty() {
        return Ok(out);
    }

    // sorted so `A.luau` is created before `A/B.luau` looks for it
    files.sort_unstable();
    let mut plan = create_folders.then(|| Parents::plan(&files));
    let mut stack = vec![Parent::new("", doc.root())];
    let mut bytes = Vec::new();
    let mut created = Vec::with_capacity(files.len());
    for file in files.iter().map(String::as_str) {
        let result = read(folder, file, &mut bytes).and_then(|()| {
            create(doc, file, take_text(&mut bytes)?, plan.as_ref(), &mut stack, &mut out.created_folders)
        });
        created.push(result.is_ok());
        match result {
            Ok(()) => {
                if let Some(plan) = &mut plan {
                    plan.pending.remove(script_base(file));
                }
            }
            Err(why) => out.skipped.push(format!("{file} {why}")),
        }
    }
    drop(stack);
    drop(plan);
    out.created = if created.iter().all(|&ok| ok) {
        files
    } else {
        files.into_iter().zip(created).filter_map(|(file, ok)| ok.then_some(file)).collect()
    };
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::{InstanceBuilder, WeakDom};
    use std::fs;

    fn snapshot(name: &str, files: &[&str]) -> (Doc, std::path::PathBuf) {
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        dom.insert(root, InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"));
        let dir = std::env::temp_dir().join(format!("sw-folders-{name}-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        for file in files {
            let path = dir.join(file);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, "return 1").unwrap();
        }
        (Doc::new(dom), dir)
    }

    #[test]
    fn lazy_missing_paths_keep_report_order_and_stop_at_the_limit() {
        let paths: Vec<_> = (0..25).map(|n| format!("ReplicatedStorage/M{n:02}.luau")).collect();
        let mut visited = 0;
        let shown = listed_paths(paths.iter().inspect(|_| visited += 1), paths.len());
        assert_eq!(visited, LISTED);
        assert_eq!(shown[LISTED], "+5 more");
        let lazy = Overlay::default().report_with_missing(Some(shown));
        let all = Overlay { only_in_place: paths, ..Default::default() }.report();
        assert_eq!(lazy.to_string(), all.to_string());
    }

    #[test]
    fn shared_prefixes_do_not_hide_different_spellings_at_any_depth() {
        let files = [
            "ReplicatedStorage/Shared/Mods/First.luau",
            "ReplicatedStorage/Shared/Mods/Second.luau",
            "ReplicatedStorage/Shared/mods/Other.luau",
            "ReplicatedStorage/shared/Tools/Last.luau",
        ].map(str::to_owned);
        let plan = Parents::plan(&files);
        assert_eq!(plan.ambiguous, HashSet::from([
            "ReplicatedStorage/Shared/Mods", "ReplicatedStorage/Shared/mods",
            "ReplicatedStorage/Shared", "ReplicatedStorage/shared",
        ]));
    }

    #[test]
    fn matching_reuses_unchanged_bytes_without_hiding_invalid_input() {
        let (mut doc, dir) = snapshot("bytes", &[]);
        let service = doc.resolve("ReplicatedStorage").unwrap();
        let large = "x".repeat(32_768);
        for name in ["Same", "Broken", "Edit", "Absent"] {
            let r = doc.create("ModuleScript", service);
            doc.set_name(r, name);
            let text = if name == "Same" { large.clone() } else { "old".into() };
            doc.set_prop(r, "Source", Some(Variant::String(text)));
        }
        let empty = apply(&mut doc, &dir).unwrap();
        assert_eq!(empty.only_in_place, [
            "ReplicatedStorage/Absent.luau", "ReplicatedStorage/Broken.luau",
            "ReplicatedStorage/Edit.luau", "ReplicatedStorage/Same.luau",
        ]);
        let files = dir.join("ReplicatedStorage");
        fs::create_dir(&files).unwrap();
        fs::write(files.join("Same.luau"), large).unwrap();
        fs::write(files.join("Broken.luau"), [0xff]).unwrap();
        fs::write(files.join("edit.luau"), "new").unwrap();
        let result = apply(&mut doc, &dir).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(result.same, 1);
        assert_eq!(result.skipped, ["ReplicatedStorage/Broken.luau is not UTF-8 text"]);
        assert_eq!(result.changed, ["ReplicatedStorage/Edit.luau"]);
        assert_eq!(result.only_in_place, ["ReplicatedStorage/Absent.luau"]);
        assert!(result.created.is_empty());
        assert_eq!(source(&doc, doc.resolve("ReplicatedStorage.Broken").unwrap()), Some("old"));
        assert_eq!(source(&doc, doc.resolve("ReplicatedStorage.Edit").unwrap()), Some("new"));
    }

    #[test]
    fn indexed_siblings_preserve_parent_conflicts_and_see_new_modules() {
        let (mut doc, dir) = snapshot("indexed", &[
            "ReplicatedStorage/A.luau",
            "ReplicatedStorage/A/First.luau",
            "ReplicatedStorage/A/Second.luau",
            "ReplicatedStorage/AA/Next.luau",
            "ReplicatedStorage/B.luau",
            "ReplicatedStorage/B/Nested.luau",
            "ReplicatedStorage/Case/Child.luau",
            "ReplicatedStorage/Taken.luau",
            "ReplicatedStorage/Twin/Child.luau",
        ]);
        fs::write(dir.join(".sw-create-folders"), b"1\n").unwrap();
        let service = doc.resolve("ReplicatedStorage").unwrap();
        for name in (0..20).map(|n| format!("F{n}")).chain(["case", "TAKEN", "Twin", "twin"].map(str::to_owned)) {
            let r = doc.create("Folder", service);
            doc.set_name(r, &name);
        }
        let result = apply(&mut doc, &dir).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(result.created.len(), 6);
        assert_eq!(result.created_folders, ["ReplicatedStorage/AA"]);
        assert!(doc.resolve("ReplicatedStorage.AA.Next").is_some());
        assert!(doc.resolve("ReplicatedStorage.B.Nested").is_some());
        assert_eq!(result.skipped, [
            "ReplicatedStorage/Case/Child.luau has a conflicting parent ReplicatedStorage/Case",
            "ReplicatedStorage/Taken.luau is new, but this version of the place has another Taken there (its class or run context changed)",
            "ReplicatedStorage/Twin/Child.luau is new and more than one Twin could be its parent",
        ]);
    }

    #[test]
    fn indexed_names_without_folder_creation_are_case_sensitive() {
        let (mut doc, dir) = snapshot("exact", &[
            "ReplicatedStorage/First.luau",
            "ReplicatedStorage/Main.luau",
            "ReplicatedStorage/Main.server.luau",
            "ReplicatedStorage/Main/Child.luau",
        ]);
        let service = doc.resolve("ReplicatedStorage").unwrap();
        for _ in 0..16 {
            let r = doc.create("Folder", service);
            doc.set_name(r, "main");
        }
        let result = apply(&mut doc, &dir).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(result.created.len(), 3);
        assert_eq!(result.skipped.len(), 1);
        assert!(result.skipped[0].starts_with("ReplicatedStorage/Main.server.luau is new, but"));
        assert!(doc.resolve("ReplicatedStorage.Main.Child").is_some());
    }

    #[test]
    fn an_unencoded_unicode_name_cannot_replace_an_ascii_script() {
        let (mut doc, dir) = snapshot("unicode", &[]);
        let service = doc.resolve("ReplicatedStorage").unwrap();
        let saved = doc.create("ModuleScript", service);
        doc.set_name(saved, "K");
        let mut report = Overlay::default();
        let local = String::from("ReplicatedStorage/\u{212a}.luau");
        let new = apply_saved(&mut doc, &dir, vec![local.clone()], &mut report).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(new, [local]);
        assert_eq!(report.only_in_place, ["ReplicatedStorage/K.luau"]);
    }

    #[test]
    fn one_file_cannot_replace_two_saved_scripts() {
        let (mut doc, dir) = snapshot("collision", &["ReplicatedStorage/Main.luau"]);
        let service = doc.resolve("ReplicatedStorage").unwrap();
        for name in ["Main", "main"] {
            let r = doc.create("ModuleScript", service);
            doc.set_name(r, name);
            doc.set_prop(r, "Source", Some(Variant::String("return 2".into())));
        }
        let result = apply(&mut doc, &dir).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert!(result.changed.is_empty());
        assert!(result.created.is_empty());
        assert_eq!(result.skipped.len(), 2);
        assert!(result.report().get("note").is_none());
        for &r in doc.children_of(service) {
            assert_eq!(source(&doc, r), Some("return 2"));
        }
    }

    #[test]
    fn only_an_explicit_snapshot_creates_folders_around_a_module() {
        let (mut doc, dir) = snapshot("module", &[
            "ReplicatedStorage/New/A.luau",
            "ReplicatedStorage/New/A/B/Child.client.luau",
        ]);
        let default = apply(&mut doc, &dir).unwrap();
        assert_eq!(default.skipped.len(), 2);
        assert!(default.report().get("create_folders").is_none());
        assert!(doc.resolve("ReplicatedStorage.New").is_none());
        let marker = dir.join(".sw-create-folders");
        fs::write(&marker, b"0\n").unwrap();
        assert!(apply(&mut doc, &dir).is_err());
        fs::write(&marker, b"1\n").unwrap();
        let result = apply(&mut doc, &dir).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(result.report()["create_folders"], true);
        assert_eq!(result.created_folders, ["ReplicatedStorage/New", "ReplicatedStorage/New/A/B"]);
        assert_eq!(result.created.len(), 2);
        let module = doc.resolve("ReplicatedStorage.New.A").unwrap();
        assert_eq!(doc.get(module).unwrap().class.as_str(), "ModuleScript");
        let child = doc.resolve("ReplicatedStorage.New.A.B.Child").unwrap();
        assert_eq!(paths::file_path(&doc, child).0, "ReplicatedStorage/New/A/B/Child.client.luau");
    }

    #[test]
    fn conflicting_or_failed_parents_never_become_folders() {
        let (mut doc, dir) = snapshot("reject", &[
            "ReplicatedStorage/Twin/Child.luau",
            "ReplicatedStorage/New/Bad~1/Child.luau",
            "ReplicatedStorage/A.luau",
            "ReplicatedStorage/A.server.luau",
            "ReplicatedStorage/A/Child.luau",
            "ReplicatedStorage/B.luau",
            "ReplicatedStorage/B/Child.luau",
            "ServerStorage/Missing/Child.luau",
        ]);
        let service = doc.resolve("ReplicatedStorage").unwrap();
        for _ in 0..2 {
            let twin = doc.create("Folder", service);
            doc.set_name(twin, "Twin");
        }
        fs::write(dir.join(".sw-create-folders"), b"1\n").unwrap();
        fs::write(dir.join("ReplicatedStorage/B.luau"), [0xff]).unwrap();
        let result = apply(&mut doc, &dir).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert!(result.created_folders.is_empty());
        assert!(result.created.is_empty());
        assert_eq!(result.skipped.len(), 8);
        assert_eq!(doc.children_of(service).len(), 2);
        assert!(doc.resolve("ServerStorage").is_none());
    }
}
