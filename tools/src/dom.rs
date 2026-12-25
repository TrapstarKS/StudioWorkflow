//! A decoded WeakDom as a `Tree`: XML files, and the binary ones that `Place` leaves to rbx_binary.
use super::tree::{Id, Tree};
use rbx_dom_weak::types::{ContentType, Ref, Variant};
use rbx_dom_weak::{Instance, WeakDom, ustr};
use std::collections::HashMap;

pub struct Dom {
    dom: WeakDom,
    refs: Vec<Ref>,
    ids: HashMap<Ref, Id>,
    parents: Vec<Option<Id>>,
    // level by level, so the children of an instance are neighbours
    order: Vec<Id>,
    children: Vec<(u32, u32)>,
    roots: usize,
}

impl Dom {
    pub fn new(dom: WeakDom) -> Self {
        let mut refs = dom.root().children().to_vec();
        let roots = refs.len();
        let mut parents = vec![None; roots];
        let mut children = Vec::new();
        let mut at = 0;
        while at < refs.len() {
            let below = dom.get_by_ref(refs[at]).expect("a child is in the DOM").children();
            children.push((refs.len() as u32, (refs.len() + below.len()) as u32));
            refs.extend_from_slice(below);
            parents.resize(refs.len(), Some(at as Id));
            at += 1;
        }
        let ids = refs.iter().enumerate().map(|(id, referent)| (*referent, id as Id)).collect();
        Self { order: (0..refs.len() as Id).collect(), dom, refs, ids, parents, children, roots }
    }

    fn instance(&self, id: Id) -> &Instance {
        self.dom.get_by_ref(self.refs[id as usize]).expect("an id is in the DOM")
    }
}

impl Tree for Dom {
    fn len(&self) -> usize {
        self.refs.len()
    }

    fn roots(&self) -> &[Id] {
        &self.order[..self.roots]
    }

    fn class(&self, id: Id) -> &str {
        self.instance(id).class.as_str()
    }

    fn name(&self, id: Id) -> &str {
        &self.instance(id).name
    }

    fn parent(&self, id: Id) -> Option<Id> {
        self.parents[id as usize]
    }

    fn children(&self, id: Id) -> &[Id] {
        let (from, to) = self.children[id as usize];
        &self.order[from as usize..to as usize]
    }

    fn stored(&self, id: Id) -> Vec<&str> {
        self.instance(id).properties.keys().map(|name| name.as_str()).collect()
    }

    fn value(&self, id: Id, stored: &str) -> Option<Variant> {
        self.instance(id).properties.get(&ustr(stored)).cloned()
    }

    fn reference(&self, id: Id, stored: &str) -> Option<Id> {
        let target = match self.instance(id).properties.get(&ustr(stored))? {
            Variant::Ref(target) => *target,
            Variant::Content(content) => match content.value() {
                ContentType::Object(target) => *target,
                _ => return None,
            },
            _ => return None,
        };
        self.ids.get(&target).copied()
    }

    fn may_be(&self, id: Id, stored: &str, types: &[rbx_dom_weak::types::VariantType]) -> bool {
        self.instance(id).properties.get(&ustr(stored)).is_some_and(|value| types.contains(&value.ty()))
    }
}
