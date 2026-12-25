//! The shared view of a place file, over a decoded `WeakDom`.
use crate::tree::{Id, Tree};
use rbx_dom_weak::types::{ContentType, Ref, Variant};
use rbx_dom_weak::{Instance, WeakDom, ustr};
use std::collections::HashMap;

/// Where each instance sits, parents before children. Built once per decoded file.
pub struct Index {
    refs: Vec<Ref>,
    ids: HashMap<Ref, Id>,
    parents: Vec<Option<Id>>,
    roots: Vec<Id>,
    children: Vec<Id>,
    // children[first[id]..first[id + 1]]
    first: Vec<u32>,
}

impl Index {
    pub fn new(dom: &WeakDom) -> Self {
        let mut refs: Vec<Ref> = dom.root().children().to_vec();
        let mut parents = vec![None; refs.len()];
        let roots: Vec<Id> = (0..refs.len() as Id).collect();
        let (mut children, mut first) = (Vec::new(), Vec::new());
        let mut id = 0;
        while id < refs.len() {
            first.push(children.len() as u32);
            for child in dom.get_by_ref(refs[id]).expect("a child is in the DOM").children() {
                children.push(refs.len() as Id);
                refs.push(*child);
                parents.push(Some(id as Id));
            }
            id += 1;
        }
        first.push(children.len() as u32);
        let ids = refs.iter().enumerate().map(|(id, referent)| (*referent, id as Id)).collect();
        Self { refs, ids, parents, roots, children, first }
    }
}

pub struct DomTree<'a> {
    pub dom: &'a WeakDom,
    pub index: &'a Index,
}

impl DomTree<'_> {
    fn instance(&self, id: Id) -> &Instance {
        self.dom.get_by_ref(self.index.refs[id as usize]).expect("an indexed instance is in the DOM")
    }
}

impl Tree for DomTree<'_> {
    fn len(&self) -> usize {
        self.index.refs.len()
    }

    fn roots(&self) -> &[Id] {
        &self.index.roots
    }

    fn class(&self, id: Id) -> &str {
        self.instance(id).class.as_str()
    }

    fn name(&self, id: Id) -> &str {
        &self.instance(id).name
    }

    fn parent(&self, id: Id) -> Option<Id> {
        self.index.parents[id as usize]
    }

    fn children(&self, id: Id) -> &[Id] {
        let range = self.index.first[id as usize] as usize..self.index.first[id as usize + 1] as usize;
        &self.index.children[range]
    }

    fn stored(&self, id: Id) -> Vec<&str> {
        self.instance(id).properties.keys().map(|name| name.as_str()).collect()
    }

    fn value(&self, id: Id, stored: &str) -> Option<Variant> {
        self.instance(id).properties.get(&ustr(stored)).cloned()
    }

    fn reference(&self, id: Id, stored: &str) -> Option<Id> {
        let referent = match self.instance(id).properties.get(&ustr(stored))? {
            Variant::Ref(referent) => *referent,
            Variant::Content(content) => match content.value() {
                ContentType::Object(referent) => *referent,
                _ => return None,
            },
            _ => return None,
        };
        self.index.ids.get(&referent).copied()
    }
}
