//! What the server world sends: which instances each client may know, and the changes to them.
//!
//! Nothing here reads a client world. A value that leaves the server is decided by `audience`.

use super::scripts::Sources;
use kiu_core::{Doc, DomEvent, InstanceBuilder, Ref, Ustr, Variant, WeakDom, ustr};
use std::collections::{HashMap, HashSet, VecDeque};

/// Services whose contents clients see. The others reach them as empty services.
pub(super) const SHARED: &[&str] = &[
    "Workspace", "Players", "Lighting", "MaterialService", "ReplicatedFirst", "ReplicatedStorage", "StarterGui", "StarterPack",
    "StarterPlayer", "Teams", "SoundService", "Chat", "TextChatService", "LocalizationService",
];

// one spawn stops growing here, and so does one batch
const BATCH_BYTES: usize = 4 * 1024 * 1024;
// clients never respawn characters by themselves
const NEVER: f32 = 1.0e9;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Audience {
    All,
    // a client, from 1
    Only(usize),
}

impl Audience {
    pub(super) fn includes(self, client: usize) -> bool {
        match self {
            Audience::All => true,
            Audience::Only(owner) => owner == client,
        }
    }
}

#[derive(Debug)]
pub(super) struct Node {
    pub(super) r: Ref,
    pub(super) parent: Ref,
    pub(super) class: Ustr,
    pub(super) name: String,
    pub(super) properties: Vec<(Ustr, Variant)>,
}

#[derive(Debug)]
pub(super) enum Op {
    // a subtree, parents before children
    Spawn(Vec<Node>),
    Move { r: Ref, parent: Ref },
    Leave { r: Ref, destroyed: bool },
    Set { r: Ref, prop: Ustr, value: Option<Variant> },
    // `whole` also removes the attributes that are not listed
    Attributes { r: Ref, values: Vec<(String, Option<Variant>)>, whole: bool },
    Character { player: Ref, character: Ref },
}

#[derive(Debug)]
pub(super) struct Change {
    pub(super) audience: Audience,
    pub(super) bytes: usize,
    pub(super) op: Op,
}

pub(super) struct View {
    pub(super) dom: WeakDom,
    // references to instances the document does not hold (yet): holder, property, target
    pub(super) unresolved: Vec<(Ref, Ustr, Ref)>,
}

#[derive(Clone, Copy, Debug)]
struct Known {
    audience: Audience,
    parent: Ref,
}

// instances that left the clients without being destroyed, by the root that left
struct Parked {
    audience: Audience,
    members: Vec<Ref>,
}

pub(super) struct Feed {
    hidden: HashSet<Ref>,
    // the server's Player of client i + 1
    players: Vec<Ref>,
    known: HashMap<Ref, Known>,
    parked: HashMap<Ref, Parked>,
}

enum Edge {
    Open,
    Closed,
    Owner(usize),
}

/// Properties each world works out by itself, or that this link sends in another form.
pub(super) fn own_to_world(prop: &str) -> bool {
    matches!(
        prop,
        "Parent" | "Source" | "Character" | "CurrentCamera" | "RespawnTime" | "DistributedGameTime" | "LocalTransparencyModifier" | "Transform"
            | "CurrentAngle" | "MoveDirection" | "TextBounds" | "TextFits" | "ContentText" | "TimePosition" | "PlaybackLoudness"
    ) || prop.starts_with("Absolute")
}

/// An estimate of the size a value takes on the wire. Shared strings count as their hash.
pub(super) fn weight(value: &Variant) -> usize {
    match value {
        Variant::String(text) => text.len() + 4,
        Variant::BinaryString(bytes) => AsRef::<[u8]>::as_ref(bytes).len() + 4,
        Variant::Attributes(map) => map.iter().map(|(name, value)| name.len() + 4 + weight(value)).sum(),
        Variant::Tags(tags) => tags.iter().map(|tag| tag.len() + 4).sum(),
        Variant::CFrame(_) => 48,
        Variant::NumberSequence(sequence) => sequence.keypoints.len() * 12,
        Variant::ColorSequence(sequence) => sequence.keypoints.len() * 16,
        _ => 16,
    }
}

fn op_bytes(op: &Op) -> usize {
    let body: usize = match op {
        Op::Spawn(nodes) => nodes.iter().map(node_bytes).sum(),
        Op::Set { value, .. } => 16 + value.as_ref().map_or(0, weight),
        Op::Attributes { values, .. } => values.iter().map(|(name, value)| name.len() + 4 + value.as_ref().map_or(0, weight)).sum(),
        Op::Move { .. } | Op::Leave { .. } | Op::Character { .. } => 32,
    };
    16 + body
}

fn node_bytes(node: &Node) -> usize {
    32 + node.name.len() + node.properties.iter().map(|(_, value)| 8 + weight(value)).sum::<usize>()
}

fn change(audience: Audience, op: Op) -> Change {
    Change { audience, bytes: op_bytes(&op), op }
}

/// Cuts a frame's changes into batches that fit one message each, in order.
pub(super) fn batches(changes: Vec<Change>) -> Vec<Vec<Change>> {
    let mut out = Vec::new();
    let mut batch: Vec<Change> = Vec::new();
    let mut bytes = 0;
    for change in changes {
        if !batch.is_empty() && bytes + change.bytes > BATCH_BYTES {
            out.push(std::mem::take(&mut batch));
            bytes = 0;
        }
        bytes += change.bytes;
        batch.push(change);
    }
    if !batch.is_empty() {
        out.push(batch);
    }
    out
}

fn gone(doc: &Doc, r: Ref) -> bool {
    !doc.exists(r) || doc.destroyed.contains(&r)
}

fn depth(doc: &Doc, r: Ref) -> usize {
    let mut count = 0;
    let mut current = doc.parent_of(r);
    while current.is_some() {
        count += 1;
        current = doc.parent_of(current);
    }
    count
}

impl Feed {
    pub(super) fn new(hidden: HashSet<Ref>, players: Vec<Ref>) -> Feed {
        Feed { hidden, players, known: HashMap::new(), parked: HashMap::new() }
    }

    fn edge(&self, doc: &Doc, r: Ref, parent: Ref) -> Edge {
        if self.hidden.contains(&r) {
            return Edge::Closed;
        }
        match doc.class_of(r).map(|class| class.as_str()) {
            None | Some("PlayerScripts") => Edge::Closed,
            Some("PlayerGui" | "StarterGear") => match self.players.iter().position(|player| *player == parent) {
                Some(index) => Edge::Owner(index + 1),
                None => Edge::Closed,
            },
            // every client has a camera of its own
            Some("Camera") if doc.class_of(parent).is_some_and(|class| class.as_str() == "Workspace") => Edge::Closed,
            Some(_) => Edge::Open,
        }
    }

    /// Who may know `r` where it is now. None when no client may.
    fn audience(&self, doc: &Doc, r: Ref) -> Option<Audience> {
        let mut audience = Audience::All;
        let mut current = r;
        loop {
            let parent = doc.parent_of(current);
            if parent.is_none() {
                return None;
            }
            if parent == doc.root() {
                return SHARED.contains(&doc.class_of(current)?.as_str()).then_some(audience);
            }
            match self.edge(doc, current, parent) {
                Edge::Open => {}
                Edge::Closed => return None,
                Edge::Owner(client) => audience = Audience::Only(client),
            }
            current = parent;
        }
    }

    /// Whether `client` was told about `r`, which is still where it can see it.
    pub(super) fn visible(&self, doc: &Doc, r: Ref, client: usize) -> bool {
        self.known.contains_key(&r) && self.audience(doc, r).is_some_and(|audience| audience.includes(client))
    }

    /// The document every client starts from, with the server's identities. The players and what
    /// belongs to them come after it, with `join`.
    pub(super) fn view(&mut self, doc: &Doc, sources: &mut Sources) -> Result<View, String> {
        let root = doc.get(doc.root()).ok_or("the server world has no DataModel")?;
        let mut dom = WeakDom::new(InstanceBuilder::new(root.class).with_referent(root.referent()).with_name(root.name.clone()).with_shared_properties(root.properties.clone()));
        let mut queue = VecDeque::new();
        for &service in root.children() {
            let Some(inst) = doc.get(service) else { continue };
            let mut builder = InstanceBuilder::new(inst.class).with_referent(service).with_name(inst.name.clone());
            let shared = SHARED.contains(&inst.class.as_str());
            if shared {
                builder = builder.with_shared_properties(inst.properties.clone());
                self.known.insert(service, Known { audience: Audience::All, parent: doc.root() });
                queue.extend(inst.children().iter().map(|child| (*child, service)));
            } else {
                // the settings stay readable, what the game put there does not
                let kept = inst.properties.iter().filter(|(name, _)| !matches!(name.as_str(), "Attributes" | "Tags"));
                builder = builder.with_properties(kept.map(|(name, value)| (*name, value.clone())));
            }
            dom.insert(doc.root(), builder);
        }
        while let Some((r, parent)) = queue.pop_front() {
            let Some(inst) = doc.get(r) else { continue };
            if self.players.contains(&r) || !matches!(self.edge(doc, r, parent), Edge::Open) {
                continue;
            }
            self.known.insert(r, Known { audience: Audience::All, parent });
            dom.insert(parent, InstanceBuilder::new(inst.class).with_referent(r).with_name(inst.name.clone()).with_shared_properties(inst.properties.clone()));
            queue.extend(inst.children().iter().map(|child| (*child, r)));
        }

        let mut view = Doc::new(dom);
        view.record_history = false;
        let mut unresolved = Vec::new();
        for r in view.descendants(view.root()) {
            let Some(inst) = view.get(r) else { continue };
            let missing: Vec<(Ustr, Ref)> = inst.properties.iter()
                .filter_map(|(name, value)| match value {
                    Variant::Ref(target) if target.is_some() && !view.exists(*target) => Some((*name, *target)),
                    _ => None,
                })
                .collect();
            for (name, target) in missing {
                view.set_prop_key(r, name, None);
                if !own_to_world(name.as_str()) {
                    unresolved.push((r, name, target));
                }
            }
            sources.hold(&mut view, r);
        }
        if let Some(workspace) = view.service("Workspace") {
            view.set_prop(workspace, "CurrentCamera", None);
        }
        if let Some(players) = view.service("Players") {
            view.set_prop(players, "CharacterAutoLoads", Some(Variant::Bool(false)));
            view.set_prop(players, "RespawnTime", Some(Variant::Float32(NEVER)));
        }
        Ok(View { dom: kiu_core::io::clone_dom(&view.dom), unresolved })
    }

    /// The players, what each client may see in them, and their characters.
    pub(super) fn join(&mut self, doc: &Doc, sources: &Sources) -> Vec<Change> {
        let mut out = Vec::new();
        for player in self.players.clone() {
            self.introduce(doc, sources, player, &mut out);
        }
        for &player in &self.players {
            if let Some(Variant::Ref(character)) = doc.get_raw(player, "Character") {
                out.push(change(Audience::All, Op::Character { player, character: *character }));
            }
        }
        out
    }

    fn node(&self, doc: &Doc, sources: &Sources, r: Ref, parent: Ref) -> Option<Node> {
        let inst = doc.get(r)?;
        let mut properties: Vec<(Ustr, Variant)> = inst.properties.iter().filter(|(name, _)| !own_to_world(name.as_str())).map(|(name, value)| (*name, value.clone())).collect();
        let source = match sources.for_client(doc, r) {
            Some(source) => Some(source),
            None => inst.properties.get(&ustr("Source")).cloned(),
        };
        if let Some(source) = source {
            properties.push((ustr("Source"), source));
        }
        Some(Node { r, parent, class: inst.class, name: inst.name.clone(), properties })
    }

    /// Sends `r`, from the highest ancestor the clients do not know.
    fn introduce(&mut self, doc: &Doc, sources: &Sources, r: Ref, out: &mut Vec<Change>) {
        let mut top = r;
        loop {
            let parent = doc.parent_of(top);
            if parent.is_none() || parent == doc.root() || self.known.contains_key(&parent) {
                break;
            }
            top = parent;
        }
        let Some(audience) = self.audience(doc, top) else { return };
        let mut roots = VecDeque::from([(top, audience)]);
        let mut returned = Vec::new();
        while let Some((root, audience)) = roots.pop_front() {
            let mut nodes = Vec::new();
            let mut bytes = 0;
            let mut queue = VecDeque::from([root]);
            while let Some(r) = queue.pop_front() {
                if bytes > BATCH_BYTES {
                    roots.push_back((r, audience));
                    continue;
                }
                let parent = doc.parent_of(r);
                let Some(node) = self.node(doc, sources, r, parent) else { continue };
                bytes += node_bytes(&node);
                nodes.push(node);
                self.known.insert(r, Known { audience, parent });
                if let Some(parked) = self.parked.remove(&r) {
                    returned.push(parked);
                }
                for &child in doc.children_of(r) {
                    if self.known.contains_key(&child) {
                        continue;
                    }
                    match self.edge(doc, child, r) {
                        Edge::Open => queue.push_back(child),
                        Edge::Closed => {}
                        Edge::Owner(client) => roots.push_back((child, Audience::Only(client))),
                    }
                }
            }
            if !nodes.is_empty() {
                out.push(change(audience, Op::Spawn(nodes)));
            }
        }
        // The clients kept these under an instance that came back without them.
        for parked in returned {
            for member in parked.members {
                if !self.known.contains_key(&member) {
                    out.push(change(parked.audience, Op::Leave { r: member, destroyed: gone(doc, member) }));
                }
            }
        }
    }

    // `r` and everything under it stop being known. Their last audience, when there was one.
    fn forget(&mut self, doc: &Doc, r: Ref) -> Option<(Audience, Vec<Ref>)> {
        let known = self.known.remove(&r)?;
        let mut members = vec![r];
        for child in doc.descendants(r) {
            if self.known.remove(&child).is_some() {
                members.push(child);
            }
        }
        Some((known.audience, members))
    }

    /// The changes since the last call, in an order a client can apply them.
    pub(super) fn collect(&mut self, doc: &Doc, events: Vec<DomEvent>, sources: &Sources) -> Vec<Change> {
        let mut touched = Vec::new();
        let mut props = Vec::new();
        let mut attributes: Vec<(Ref, Vec<String>)> = Vec::new();
        let mut rows: HashMap<Ref, usize> = HashMap::new();
        let mut characters = Vec::new();
        let mut seen_refs = HashSet::new();
        let mut seen_props = HashSet::new();
        let mut row = |attributes: &mut Vec<(Ref, Vec<String>)>, r: Ref| {
            *rows.entry(r).or_insert_with(|| {
                attributes.push((r, Vec::new()));
                attributes.len() - 1
            })
        };
        for event in events {
            match event {
                DomEvent::ChildAdded { child: r, .. } | DomEvent::ChildRemoved { child: r, .. } | DomEvent::AncestryChanged { r, .. } | DomEvent::Destroying { r } => {
                    if seen_refs.insert(r) {
                        touched.push(r);
                    }
                }
                DomEvent::Changed { r, prop } => match prop.as_str() {
                    "Parent" => {
                        if seen_refs.insert(r) {
                            touched.push(r);
                        }
                    }
                    "Character" => {
                        if self.players.contains(&r) && !characters.contains(&r) {
                            characters.push(r);
                        }
                    }
                    "Attributes" => {
                        row(&mut attributes, r);
                    }
                    name if own_to_world(name) => {}
                    _ => {
                        if seen_props.insert((r, prop)) {
                            props.push((r, prop));
                        }
                    }
                },
                DomEvent::AttributeChanged { r, name } => {
                    let index = row(&mut attributes, r);
                    if !attributes[index].1.contains(&name) {
                        attributes[index].1.push(name);
                    }
                }
                // entering or leaving the tree is not a change of the tags
                DomEvent::TagChanged { r, boundary, .. } => {
                    let prop = ustr("Tags");
                    if !boundary && seen_props.insert((r, prop)) {
                        props.push((r, prop));
                    }
                }
            }
        }

        let mut out = Vec::new();
        let mut here = Vec::new();
        let mut away = Vec::new();
        for r in touched {
            match self.audience(doc, r) {
                Some(audience) => here.push((depth(doc, r), r, audience)),
                None => away.push(r),
            }
        }
        // Parents first: each move then finds its new parent already in place.
        here.sort_by_key(|(depth, ..)| *depth);
        let mut fresh = HashSet::new();
        for (_, r, audience) in here {
            let parent = doc.parent_of(r);
            if let Some(known) = self.known.get(&r).copied() {
                if known.audience == audience {
                    if known.parent != parent {
                        if parent != doc.root() && !self.known.contains_key(&parent) {
                            self.spawn_into(doc, sources, parent, &mut out, &mut fresh);
                        }
                        self.known.insert(r, Known { audience, parent });
                        out.push(change(audience, Op::Move { r, parent }));
                    }
                    continue;
                }
                if let Some((was, _)) = self.forget(doc, r) {
                    out.push(change(was, Op::Leave { r, destroyed: false }));
                }
            }
            self.spawn_into(doc, sources, r, &mut out, &mut fresh);
        }
        for r in away {
            if let Some((audience, members)) = self.forget(doc, r) {
                let destroyed = gone(doc, r);
                if !destroyed {
                    self.parked.insert(r, Parked { audience, members });
                }
                out.push(change(audience, Op::Leave { r, destroyed }));
            } else if gone(doc, r) {
                self.parked.remove(&r);
            }
        }

        for (r, prop) in props {
            let Some(known) = self.known.get(&r).filter(|_| !fresh.contains(&r)) else { continue };
            let value = if prop.as_str() == "Name" { Some(Variant::String(doc.name_of(r))) } else { doc.get_raw(r, prop.as_str()).cloned() };
            out.push(change(known.audience, Op::Set { r, prop, value }));
        }
        for (r, names) in attributes {
            let Some(known) = self.known.get(&r).filter(|_| !fresh.contains(&r)) else { continue };
            let map = match doc.get_raw(r, "Attributes") {
                Some(Variant::Attributes(map)) => map.clone(),
                _ => rbx_types::Attributes::new(),
            };
            let whole = names.is_empty();
            let values = if whole {
                map.into_iter().map(|(name, value)| (name, Some(value))).collect()
            } else {
                names.into_iter().map(|name| { let value = map.get(name.as_str()).cloned(); (name, value) }).collect()
            };
            out.push(change(known.audience, Op::Attributes { r, values, whole }));
        }
        for player in characters {
            let character = match doc.get_raw(player, "Character") {
                Some(Variant::Ref(character)) => *character,
                _ => Ref::none(),
            };
            out.push(change(Audience::All, Op::Character { player, character }));
        }
        out
    }

    // `introduce`, noting what was sent so that its older property events are not sent again
    fn spawn_into(&mut self, doc: &Doc, sources: &Sources, r: Ref, out: &mut Vec<Change>, fresh: &mut HashSet<Ref>) {
        let start = out.len();
        self.introduce(doc, sources, r, out);
        for change in &out[start..] {
            if let Op::Spawn(nodes) = &change.op {
                fresh.extend(nodes.iter().map(|node| node.r));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::io;

    struct Stage {
        doc: Doc,
        feed: Feed,
        sources: Sources,
        players: [Ref; 2],
    }

    // a document with two players, the way the engine leaves it, already shown to the clients
    fn stage() -> Stage {
        let mut doc = Doc::new(io::new_place(false));
        let service = doc.service("Players").unwrap();
        let players = [1, 2].map(|number| {
            let player = doc.insert_builder(InstanceBuilder::new("Player").with_name(format!("Player{number}")), service);
            for class in ["PlayerGui", "PlayerScripts", "Backpack"] {
                doc.create(class, player);
            }
            player
        });
        let mut feed = Feed::new(HashSet::new(), players.to_vec());
        let mut sources = Sources::default();
        feed.view(&doc, &mut sources).unwrap();
        feed.join(&doc, &sources);
        doc.record_bridge = true;
        doc.bridge_events.clear();
        Stage { doc, feed, sources, players }
    }

    impl Stage {
        fn changes(&mut self) -> Vec<Change> {
            let events = std::mem::take(&mut self.doc.bridge_events);
            self.feed.collect(&self.doc, events, &self.sources)
        }

        fn storage(&self) -> Ref {
            self.doc.service("ReplicatedStorage").unwrap()
        }

        fn secret(&self) -> Ref {
            self.doc.service("ServerStorage").unwrap()
        }
    }

    fn spawned(changes: &[Change]) -> Vec<Ref> {
        changes.iter().filter_map(|change| match &change.op { Op::Spawn(nodes) => Some(nodes), _ => None }).flatten().map(|node| node.r).collect()
    }

    #[test]
    fn the_view_holds_no_server_content_and_keeps_identities() {
        let mut doc = Doc::new(io::new_place(false));
        let (storage, server) = (doc.service("ReplicatedStorage").unwrap(), doc.service("ServerStorage").unwrap());
        let secret = doc.create("Folder", server);
        doc.set_prop(server, "Attributes", Some(Variant::Attributes(rbx_types::Attributes::new().with("Key", true))));
        let shown = doc.create("ObjectValue", storage);
        doc.set_prop(shown, "Value", Some(Variant::Ref(secret)));
        let mut feed = Feed::new(HashSet::new(), Vec::new());
        let view = feed.view(&doc, &mut Sources::default()).unwrap();
        let copy = Doc::new(view.dom);
        assert!(copy.exists(shown) && copy.exists(server) && !copy.exists(secret));
        assert!(copy.children_of(server).is_empty() && copy.get_raw(server, "Attributes").is_none());
        assert_eq!(copy.get_raw(shown, "Value"), None);
        assert_eq!(view.unresolved, vec![(shown, ustr("Value"), secret)]);
        assert!(feed.visible(&doc, shown, 1) && !feed.visible(&doc, secret, 1) && !feed.visible(&doc, server, 1));
    }

    #[test]
    fn a_players_gui_reaches_its_owner_only() {
        let mut stage = stage();
        let [first, second] = stage.players;
        let gui = stage.doc.find_child_of_class(first, "PlayerGui").unwrap();
        let scripts = stage.doc.find_child_of_class(first, "PlayerScripts").unwrap();
        let screen = stage.doc.create("ScreenGui", gui);
        let tool = { let pack = stage.doc.find_child_of_class(second, "Backpack").unwrap(); stage.doc.create("Tool", pack) };
        let loose = stage.doc.create("Folder", scripts);
        let changes = stage.changes();
        assert_eq!(changes.len(), 2);
        assert!(changes.iter().any(|change| change.audience == Audience::Only(1) && matches!(&change.op, Op::Spawn(nodes) if nodes[0].r == screen)));
        assert!(changes.iter().any(|change| change.audience == Audience::All && matches!(&change.op, Op::Spawn(nodes) if nodes[0].r == tool)));
        assert!(stage.feed.visible(&stage.doc, screen, 1) && !stage.feed.visible(&stage.doc, screen, 2) && !stage.feed.visible(&stage.doc, loose, 1));
    }

    #[test]
    fn many_writes_in_a_frame_are_one_change_with_the_last_value() {
        let mut stage = stage();
        let value = { let parent = stage.storage(); stage.doc.create("StringValue", parent) };
        let first = stage.changes();
        assert_eq!(spawned(&first), vec![value]);
        assert!(stage.changes().is_empty(), "a quiet frame sends nothing");
        for text in ["a", "b", "c"] {
            stage.doc.set_prop(value, "Value", Some(Variant::String(text.into())));
        }
        let changes = stage.changes();
        assert_eq!(changes.len(), 1);
        assert!(matches!(&changes[0].op, Op::Set { r, value: Some(Variant::String(text)), .. } if *r == value && text == "c"));
    }

    #[test]
    fn a_new_instance_is_sent_once_with_its_final_state() {
        let mut stage = stage();
        let parent = stage.storage();
        let folder = stage.doc.create("Folder", parent);
        let value = stage.doc.create("StringValue", folder);
        stage.doc.set_prop(value, "Value", Some(Variant::String("ready".into())));
        stage.doc.set_name(folder, "Renamed");
        let changes = stage.changes();
        assert_eq!(changes.len(), 1);
        let Op::Spawn(nodes) = &changes[0].op else { panic!("{changes:?}") };
        assert_eq!(nodes.iter().map(|node| node.r).collect::<Vec<_>>(), vec![folder, value]);
        assert_eq!(nodes[0].name, "Renamed");
        assert!(nodes[1].properties.contains(&(ustr("Value"), Variant::String("ready".into()))));
    }

    #[test]
    fn leaving_the_shared_tree_is_told_apart_from_destruction() {
        let mut stage = stage();
        let (shared, server) = (stage.storage(), stage.secret());
        let moved = stage.doc.create("Folder", shared);
        let child = stage.doc.create("Folder", moved);
        let dead = stage.doc.create("Folder", shared);
        stage.changes();
        stage.doc.set_parent(moved, server);
        stage.doc.destroy(dead);
        let leaves = |changes: &[Change]| changes.iter().filter_map(|change| match change.op { Op::Leave { r, destroyed } => Some((r, destroyed)), _ => None }).collect::<Vec<_>>();
        let changes = stage.changes();
        assert_eq!(leaves(&changes), vec![(moved, false), (dead, true)]);
        assert!(!stage.feed.visible(&stage.doc, child, 1));

        // Changes while it is away are not sent, and it returns as it is then.
        stage.doc.set_name(moved, "Back");
        stage.doc.destroy(child);
        assert!(stage.changes().is_empty());
        stage.doc.set_parent(moved, shared);
        let changes = stage.changes();
        assert_eq!(spawned(&changes), vec![moved]);
        assert_eq!(leaves(&changes), vec![(child, true)]);
    }

    #[test]
    fn swapped_parents_are_moved_from_the_top_down() {
        let mut stage = stage();
        let shared = stage.storage();
        let outer = stage.doc.create("Folder", shared);
        let inner = stage.doc.create("Folder", outer);
        stage.changes();
        stage.doc.set_parent(inner, shared);
        stage.doc.set_parent(outer, inner);
        let moves: Vec<_> = stage.changes().iter().map(|change| match change.op { Op::Move { r, parent } => (r, parent), _ => panic!("{change:?}") }).collect();
        assert_eq!(moves, vec![(inner, shared), (outer, inner)]);
    }

    #[test]
    fn a_known_child_of_a_new_parent_is_moved_and_not_sent_again() {
        let mut stage = stage();
        let shared = stage.storage();
        let child = stage.doc.create("Folder", shared);
        stage.changes();
        let parent = stage.doc.create("Folder", shared);
        stage.doc.set_parent(child, parent);
        let changes = stage.changes();
        assert_eq!(spawned(&changes), vec![parent]);
        assert!(matches!(changes[1].op, Op::Move { r, parent: to } if r == child && to == parent));
    }

    #[test]
    fn attributes_are_sent_by_name() {
        let mut stage = stage();
        let folder = { let parent = stage.storage(); stage.doc.create("Folder", parent) };
        stage.changes();
        let map = rbx_types::Attributes::new().with("Kept", 1.0f64).with("New", 2.0f64);
        stage.doc.set_prop(folder, "Attributes", Some(Variant::Attributes(map)));
        stage.doc.push_event(DomEvent::AttributeChanged { r: folder, name: "New".into() });
        stage.doc.push_event(DomEvent::AttributeChanged { r: folder, name: "Old".into() });
        let changes = stage.changes();
        assert_eq!(changes.len(), 1);
        let Op::Attributes { values, whole, .. } = &changes[0].op else { panic!("{changes:?}") };
        assert!(!whole);
        assert_eq!(*values, vec![("New".to_string(), Some(Variant::Float64(2.0))), ("Old".to_string(), None)]);
    }

    #[test]
    fn batches_keep_the_order_and_the_limit() {
        let big = || change(Audience::All, Op::Set { r: Ref::new(), prop: ustr("Value"), value: Some(Variant::String("x".repeat(BATCH_BYTES / 2))) });
        let cut = batches(vec![big(), big(), big()]);
        assert_eq!(cut.iter().map(Vec::len).collect::<Vec<_>>(), vec![1, 1, 1]);
        assert!(batches(Vec::new()).is_empty());
    }
}
