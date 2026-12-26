//! One client's copy: the server's changes written into that client's document.
//!
//! Instances keep the server's identity, except for the few that the client engine made itself (its
//! Player and the containers in it), which are aliases. What a client changed locally stays until the
//! server writes the same property again.

use super::feed::{self, Change, Node, Op};
use kiu_core::{Doc, DomEvent, InstanceBuilder, Ref, Ustr, Variant};
use std::collections::{HashMap, HashSet};

pub(super) struct Replica {
    client: usize,
    to_local: HashMap<Ref, Ref>,
    to_server: HashMap<Ref, Ref>,
    // holder here, property, target on the server; a list, so that they resolve in a fixed order
    unresolved: Vec<(Ref, Ustr, Ref)>,
    // player and character on the server, until both are in the tree here
    characters: Vec<(Ref, Ref)>,
}

impl Replica {
    pub(super) fn new(client: usize, unresolved: Vec<(Ref, Ustr, Ref)>) -> Replica {
        Replica { client, to_local: HashMap::new(), to_server: HashMap::new(), unresolved, characters: Vec::new() }
    }

    pub(super) fn alias(&mut self, server: Ref, local: Ref) {
        self.to_local.insert(server, local);
        self.to_server.insert(local, server);
    }

    pub(super) fn local(&self, server: Ref) -> Ref {
        self.to_local.get(&server).copied().unwrap_or(server)
    }

    pub(super) fn server(&self, local: Ref) -> Ref {
        self.to_server.get(&local).copied().unwrap_or(local)
    }

    pub(super) fn apply(&mut self, doc: &mut Doc, changes: &[Change]) {
        let mut spawned = false;
        let client = self.client;
        for change in changes.iter().filter(|change| change.audience.includes(client)) {
            match &change.op {
                Op::Spawn(nodes) => {
                    self.spawn(doc, nodes);
                    spawned = true;
                }
                Op::Move { r, parent } => {
                    let (r, parent) = (self.local(*r), self.local(*parent));
                    // the parent of an instance this client destroyed is locked
                    if !doc.destroyed.contains(&r) && doc.exists(parent) {
                        doc.set_parent(r, parent);
                    }
                }
                Op::Leave { r, destroyed } => {
                    let r = self.local(*r);
                    if !doc.exists(r) || doc.destroyed.contains(&r) {
                        continue;
                    }
                    if *destroyed {
                        doc.destroy(r);
                    } else {
                        doc.set_parent(r, Ref::none());
                    }
                }
                Op::Set { r, prop, value } => {
                    let r = self.local(*r);
                    if !doc.exists(r) {
                        continue;
                    }
                    match value {
                        Some(Variant::String(name)) if prop.as_str() == "Name" => doc.set_name(r, name),
                        Some(value) => {
                            let value = self.value(doc, r, *prop, value, &HashSet::new());
                            doc.set_prop_key(r, *prop, Some(value));
                        }
                        None => {
                            self.settled(r, *prop);
                            doc.set_prop_key(r, *prop, None);
                        }
                    }
                }
                Op::Attributes { r, values, whole } => {
                    let r = self.local(*r);
                    if doc.exists(r) {
                        set_attributes(doc, r, values, *whole);
                    }
                }
                Op::Character { player, character } => {
                    self.characters.retain(|(other, _)| other != player);
                    self.characters.push((*player, *character));
                }
            }
        }
        if spawned {
            self.resolve(doc);
        }
    }

    /// Characters that can be given to their players now, as this client's instances.
    pub(super) fn ready_characters(&mut self, doc: &Doc) -> Vec<(Ref, Ref)> {
        let mut ready = Vec::new();
        for (player, character) in std::mem::take(&mut self.characters) {
            let (owner, model) = (self.local(player), self.local(character));
            if doc.is_in_tree(owner) && (character.is_none() || doc.is_in_tree(model)) {
                ready.push((owner, model));
            } else {
                self.characters.push((player, character));
            }
        }
        ready
    }

    fn settled(&mut self, holder: Ref, prop: Ustr) {
        self.unresolved.retain(|(other, name, _)| *other != holder || *name != prop);
    }

    // `coming` are instances of the same spawn that are not in the document yet
    fn value(&mut self, doc: &Doc, holder: Ref, prop: Ustr, value: &Variant, coming: &HashSet<Ref>) -> Variant {
        let Variant::Ref(target) = value else { return value.clone() };
        self.settled(holder, prop);
        if target.is_none() {
            return Variant::Ref(Ref::none());
        }
        let here = self.local(*target);
        if coming.contains(&here) || doc.exists(here) {
            return Variant::Ref(here);
        }
        self.unresolved.push((holder, prop, *target));
        Variant::Ref(Ref::none())
    }

    fn resolve(&mut self, doc: &mut Doc) {
        for (holder, prop, target) in std::mem::take(&mut self.unresolved) {
            let here = self.local(target);
            if !doc.exists(holder) {
                continue;
            }
            if doc.exists(here) {
                doc.set_prop_key(holder, prop, Some(Variant::Ref(here)));
            } else {
                self.unresolved.push((holder, prop, target));
            }
        }
    }

    // New subtrees are built outside the tree, without events, and enter it whole: the engine then
    // sees one ChildAdded, as for a Clone.
    fn spawn(&mut self, doc: &mut Doc, nodes: &[Node]) {
        let coming: HashSet<Ref> = nodes.iter().map(|node| self.local(node.r)).collect();
        let mut fresh = HashSet::new();
        let mut attach = Vec::new();
        for node in nodes {
            let (r, parent) = (self.local(node.r), self.local(node.parent));
            if doc.exists(r) {
                self.update(doc, r, node, &coming);
                attach.push((r, parent));
                continue;
            }
            let mut properties = Vec::with_capacity(node.properties.len());
            for (name, value) in &node.properties {
                properties.push((*name, self.value(doc, r, *name, value, &coming)));
            }
            let builder = InstanceBuilder::new(node.class).with_referent(r).with_name(node.name.clone()).with_properties(properties);
            let inside = fresh.contains(&parent);
            let recording = std::mem::replace(&mut doc.record_events, false);
            doc.insert_builder(builder, if inside { parent } else { Ref::none() });
            doc.record_events = recording;
            fresh.insert(r);
            if !inside {
                attach.push((r, parent));
            }
        }
        for (r, parent) in attach {
            if doc.exists(parent) {
                doc.set_parent(r, parent);
            }
        }
    }

    // an instance that came back, or one that this client's engine made
    fn update(&mut self, doc: &mut Doc, r: Ref, node: &Node, coming: &HashSet<Ref>) {
        doc.destroyed.remove(&r);
        // A reference cleared while hidden is absent from both the local properties and the new snapshot.
        self.unresolved.retain(|(holder, _, _)| *holder != r);
        if !self.to_server.contains_key(&r) {
            let stale: Vec<Ustr> = doc.get(r).map(|inst| {
                inst.properties.iter().map(|(name, _)| *name)
                    .filter(|name| !feed::own_to_world(name.as_str()) && name.as_str() != "Attributes" && !node.properties.iter().any(|(sent, _)| sent == name))
                    .collect()
            }).unwrap_or_default();
            for name in stale {
                doc.set_prop_key(r, name, None);
            }
        }
        doc.set_name(r, &node.name);
        for (name, value) in &node.properties {
            if let Variant::Attributes(map) = value {
                let values: Vec<_> = map.iter().map(|(name, value)| (name.clone(), Some(value.clone()))).collect();
                set_attributes(doc, r, &values, false);
            } else {
                let value = self.value(doc, r, *name, value, coming);
                doc.set_prop_key(r, *name, Some(value));
            }
        }
    }
}

fn set_attributes(doc: &mut Doc, r: Ref, values: &[(String, Option<Variant>)], whole: bool) {
    let mut map = match doc.get_raw(r, "Attributes") {
        Some(Variant::Attributes(map)) => map.clone(),
        _ => rbx_types::Attributes::new(),
    };
    let mut changed = Vec::new();
    if whole {
        let extra: Vec<String> = map.iter().map(|(name, _)| name.clone()).filter(|name| !values.iter().any(|(sent, _)| sent == name)).collect();
        for name in extra {
            map.remove(name.as_str());
            changed.push(name);
        }
    }
    for (name, value) in values {
        if map.get(name.as_str()) == value.as_ref() {
            continue;
        }
        match value {
            Some(value) => map.insert(name.clone(), value.clone()),
            None => map.remove(name.as_str()),
        };
        changed.push(name.clone());
    }
    if changed.is_empty() {
        return;
    }
    doc.set_prop(r, "Attributes", Some(Variant::Attributes(map)));
    for name in changed {
        doc.push_event(DomEvent::AttributeChanged { r, name });
    }
}

#[cfg(test)]
mod tests {
    use super::super::feed::Feed;
    use super::super::scripts::Sources;
    use super::*;
    use kiu_core::{io, ustr};

    // the server's document and one client's, linked without any engine
    struct Pair {
        server: Doc,
        client: Doc,
        feed: Feed,
        sources: Sources,
        replica: Replica,
    }

    impl Pair {
        fn new(build: impl FnOnce(&mut Doc)) -> Pair {
            let mut server = Doc::new(io::new_place(false));
            build(&mut server);
            let mut feed = Feed::new(HashSet::new(), Vec::new());
            let mut sources = Sources::default();
            let view = feed.view(&server, &mut sources).unwrap();
            server.record_bridge = true;
            server.bridge_events.clear();
            let mut client = Doc::new(view.dom);
            client.record_history = false;
            client.record_events = true;
            Pair { server, client, feed, sources, replica: Replica::new(1, view.unresolved) }
        }

        fn sync(&mut self) {
            let events = std::mem::take(&mut self.server.bridge_events);
            let changes = self.feed.collect(&self.server, events, &self.sources);
            self.replica.apply(&mut self.client, &changes);
        }

        fn shared(&self) -> Ref {
            self.server.service("ReplicatedStorage").unwrap()
        }
    }

    fn text(value: &str) -> Option<Variant> {
        Some(Variant::String(value.into()))
    }

    #[test]
    fn creation_reparenting_and_destruction_keep_one_identity() {
        let mut pair = Pair::new(|_| {});
        let shared = pair.shared();
        let outer = pair.server.create("Folder", shared);
        let item = pair.server.create("StringValue", outer);
        pair.server.set_prop(item, "Value", text("first"));
        pair.sync();
        assert_eq!((pair.client.parent_of(outer), pair.client.parent_of(item)), (shared, outer));
        assert_eq!(pair.client.get_prop(item, "Value"), text("first"));

        pair.server.set_parent(item, shared);
        pair.server.set_prop(item, "Value", text("second"));
        pair.sync();
        assert_eq!(pair.client.parent_of(item), shared);
        assert_eq!(pair.client.get_prop(item, "Value"), text("second"));

        pair.server.destroy(item);
        pair.sync();
        assert!(pair.client.parent_of(item).is_none() && pair.client.destroyed.contains(&item));
        assert!(pair.client.exists(outer));
    }

    #[test]
    fn a_new_subtree_enters_the_tree_with_one_event() {
        let mut pair = Pair::new(|_| {});
        let shared = pair.shared();
        let outer = pair.server.create("Folder", shared);
        pair.server.create("Folder", outer);
        pair.client.take_events();
        pair.sync();
        let added: Vec<Ref> = pair.client.take_events().iter().filter_map(|event| match event { DomEvent::ChildAdded { child, .. } => Some(*child), _ => None }).collect();
        assert_eq!(added, vec![outer]);
    }

    #[test]
    fn local_changes_stay_until_the_server_writes_the_same_thing() {
        let mut pair = Pair::new(|doc| {
            let shared = doc.service("ReplicatedStorage").unwrap();
            for name in ["Marker", "Other", "Doomed"] {
                let value = doc.create("StringValue", shared);
                doc.set_name(value, name);
            }
        });
        let shared = pair.shared();
        let [marker, other, doomed] = ["Marker", "Other", "Doomed"].map(|name| pair.server.find_child(shared, name).unwrap());
        pair.client.set_prop(marker, "Value", text("mine"));
        set_attributes(&mut pair.client, marker, &[("Seen".into(), Some(Variant::Bool(true)))], false);
        pair.client.destroy(doomed);
        let own = pair.client.create("Folder", shared);
        assert_eq!(pair.server.get_raw(marker, "Value"), None);
        assert!(!pair.server.exists(own) && pair.server.parent_of(doomed) == shared);

        pair.server.set_prop(other, "Value", text("delta"));
        pair.server.set_prop(doomed, "Value", text("late"));
        pair.server.set_parent(doomed, other);
        pair.sync();
        assert_eq!(pair.client.get_prop(marker, "Value"), text("mine"));
        assert_eq!(pair.client.get_prop(other, "Value"), text("delta"));
        assert!(pair.client.parent_of(doomed).is_none() && pair.client.parent_of(own) == shared);

        pair.server.set_prop(marker, "Value", text("server"));
        pair.server.set_prop(marker, "Attributes", Some(Variant::Attributes(rbx_types::Attributes::new().with("Other", 1.0f64))));
        pair.server.push_event(DomEvent::AttributeChanged { r: marker, name: "Other".into() });
        pair.sync();
        assert_eq!(pair.client.get_prop(marker, "Value"), text("server"));
        let Some(Variant::Attributes(map)) = pair.client.get_raw(marker, "Attributes") else { panic!("no attributes") };
        assert_eq!((map.get("Seen"), map.get("Other")), (Some(&Variant::Bool(true)), Some(&Variant::Float64(1.0))));
    }

    #[test]
    fn references_wait_for_their_target_and_a_newer_write_wins() {
        let mut pair = Pair::new(|doc| {
            let (shared, server) = (doc.service("ReplicatedStorage").unwrap(), doc.service("ServerStorage").unwrap());
            let target = doc.create("Folder", server);
            for name in ["Kept", "Cleared"] {
                let pointer = doc.create("ObjectValue", shared);
                doc.set_name(pointer, name);
                doc.set_prop(pointer, "Value", Some(Variant::Ref(target)));
            }
        });
        let (shared, server) = (pair.shared(), pair.server.service("ServerStorage").unwrap());
        let [kept, cleared] = ["Kept", "Cleared"].map(|name| pair.server.find_child(shared, name).unwrap());
        let target = pair.server.children_of(server)[0];
        assert_eq!(pair.client.get_raw(kept, "Value"), None);

        pair.server.set_prop(cleared, "Value", None);
        pair.sync();
        pair.server.set_parent(target, shared);
        pair.sync();
        assert_eq!(pair.client.get_raw(kept, "Value"), Some(&Variant::Ref(target)));
        assert!(!matches!(pair.client.get_raw(cleared, "Value"), Some(Variant::Ref(r)) if r.is_some()));

        pair.server.set_parent(target, server);
        pair.sync();
        assert!(pair.client.exists(target) && pair.client.parent_of(target).is_none(), "it left without being destroyed");
        pair.server.set_parent(target, shared);
        pair.sync();
        assert_eq!(pair.client.parent_of(target), shared);
    }

    #[test]
    fn a_reference_cleared_while_hidden_does_not_return_with_its_target() {
        let mut pair = Pair::new(|doc| {
            let target = doc.create("Folder", doc.service("ServerStorage").unwrap());
            let pointer = doc.create("ObjectValue", doc.service("ReplicatedStorage").unwrap());
            doc.set_name(pointer, "Pointer");
            doc.set_prop(pointer, "Value", Some(Variant::Ref(target)));
        });
        let (shared, server) = (pair.shared(), pair.server.service("ServerStorage").unwrap());
        let target = pair.server.children_of(server)[0];
        let pointer = pair.server.find_child(shared, "Pointer").unwrap();
        pair.server.set_parent(pointer, server);
        pair.sync();
        pair.server.set_prop(pointer, "Value", None);
        pair.sync();
        pair.server.set_parent(pointer, shared);
        pair.sync();
        pair.server.set_parent(target, shared);
        pair.sync();

        assert_eq!(pair.client.parent_of(pointer), shared);
        assert_eq!(pair.client.parent_of(target), shared);
        assert_eq!(pair.client.get_raw(pointer, "Value"), None);
    }

    #[test]
    fn aliases_replace_the_servers_player_everywhere() {
        let mut pair = Pair::new(|_| {});
        let (server_player, local_player) = (Ref::new(), pair.client.create("Player", pair.client.service("Players").unwrap()));
        pair.replica.alias(server_player, local_player);
        let pointer = Node { r: Ref::new(), parent: pair.shared(), class: ustr("ObjectValue"), name: "Owner".into(), properties: vec![(ustr("Value"), Variant::Ref(server_player))] };
        let player = Node { r: server_player, parent: pair.server.service("Players").unwrap(), class: ustr("Player"), name: "Player1".into(), properties: Vec::new() };
        let owner = pointer.r;
        pair.replica.spawn(&mut pair.client, &[player]);
        pair.replica.spawn(&mut pair.client, &[pointer]);
        assert!(!pair.client.exists(server_player));
        assert_eq!(pair.client.name_of(local_player), "Player1");
        assert_eq!(pair.client.get_raw(owner, "Value"), Some(&Variant::Ref(local_player)));
        assert_eq!((pair.replica.local(server_player), pair.replica.server(local_player)), (local_player, server_player));
    }

    #[test]
    fn a_character_waits_for_its_model() {
        let mut pair = Pair::new(|_| {});
        let players = pair.client.service("Players").unwrap();
        let player = pair.client.create("Player", players);
        let model = Ref::new();
        let change = Change { audience: feed::Audience::All, bytes: 0, op: Op::Character { player, character: model } };
        pair.replica.apply(&mut pair.client, &[change]);
        assert!(pair.replica.ready_characters(&pair.client).is_empty());
        let workspace = pair.client.service("Workspace").unwrap();
        pair.client.insert_builder(InstanceBuilder::new("Model").with_referent(model), workspace);
        assert_eq!(pair.replica.ready_characters(&pair.client), vec![(player, model)]);
        assert!(pair.replica.ready_characters(&pair.client).is_empty());
    }
}
