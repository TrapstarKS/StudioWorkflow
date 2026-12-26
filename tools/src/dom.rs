//! A decoded WeakDom as a `Tree`: XML files, and the binary ones that `Place` leaves to rbx_binary.
use super::tree::{Id, Tree};
use rbx_dom_weak::types::{ContentType, Ref, Variant, VariantType};
use rbx_dom_weak::{Instance, Ustr, WeakDom};
use std::borrow::Cow;
use std::cell::OnceCell;
use std::collections::HashMap;

pub struct Dom {
    dom: WeakDom,
    refs: Vec<Ref>,
    ids: OnceCell<HashMap<Ref, Id>>,
    classes: Vec<Ustr>,
    names: Vec<String>,
    parents: Vec<Id>,
    // level by level, so the children of an instance are neighbours
    order: Vec<Id>,
    child_starts: Vec<Id>,
}

impl Dom {
    pub fn new(mut dom: WeakDom) -> Self {
        let mut refs = dom.root().children().to_vec();
        let roots = refs.len();
        let mut classes = Vec::with_capacity(roots);
        let mut names = Vec::with_capacity(roots);
        let mut parents = Vec::new();
        let mut child_starts = vec![roots as Id];
        let mut at = 0;
        while at < refs.len() {
            let instance = dom.get_by_ref_mut(refs[at]).expect("a child is in the DOM");
            classes.push(instance.class);
            names.push(std::mem::take(&mut instance.name));
            refs.extend_from_slice(instance.children());
            parents.resize(refs.len() - roots, at as Id);
            child_starts.push(refs.len() as Id);
            at += 1;
        }
        let order = (0..refs.len() as Id).collect();
        Self { dom, refs, ids: OnceCell::new(), classes, names, parents, order, child_starts }
    }

    fn instance(&self, id: Id) -> &Instance {
        self.dom.get_by_ref(self.refs[id as usize]).expect("an id is in the DOM")
    }

    fn property(&self, id: Id, stored: &str) -> Option<&Variant> {
        let properties = &self.instance(id).properties;
        if properties.len() <= 4 {
            return properties.iter().find_map(|(key, value)| (key.as_str() == stored).then_some(value));
        }
        // Script member probes can supply unbounded child names to the process-wide interner.
        properties.get(&Ustr::from_existing(stored)?)
    }
}

impl Tree for Dom {
    fn len(&self) -> usize {
        self.refs.len()
    }

    fn roots(&self) -> &[Id] {
        &self.order[..self.child_starts[0] as usize]
    }

    fn class(&self, id: Id) -> &str {
        self.classes[id as usize].as_str()
    }

    fn name(&self, id: Id) -> &str {
        &self.names[id as usize]
    }

    fn parent(&self, id: Id) -> Option<Id> {
        id.checked_sub(self.child_starts[0]).map(|at| self.parents[at as usize])
    }

    fn children(&self, id: Id) -> &[Id] {
        let at = id as usize;
        &self.order[self.child_starts[at] as usize..self.child_starts[at + 1] as usize]
    }

    fn stored(&self, id: Id) -> Vec<&str> {
        self.instance(id).properties.keys().map(|name| name.as_str()).collect()
    }

    fn value(&self, id: Id, stored: &str) -> Option<Variant> {
        self.property(id, stored).cloned()
    }

    fn read(&self, id: Id, stored: &str) -> Option<Cow<'_, Variant>> {
        self.property(id, stored).map(Cow::Borrowed)
    }

    fn read_key(&self, id: Id, key: Ustr) -> Option<Cow<'_, Variant>> {
        self.instance(id).properties.get(&key).map(Cow::Borrowed)
    }

    fn reference(&self, id: Id, stored: &str) -> Option<Id> {
        let target = match self.property(id, stored)? {
            Variant::Ref(target) => *target,
            Variant::Content(content) => match content.value() {
                ContentType::Object(target) => *target,
                _ => return None,
            },
            _ => return None,
        };
        if target.is_none() {
            return None;
        }
        let ids = self.ids.get_or_init(|| {
            self.refs.iter().enumerate().map(|(id, referent)| (*referent, id as Id)).collect()
        });
        ids.get(&target).copied()
    }

    fn may_be(&self, id: Id, stored: &str, types: &[VariantType]) -> bool {
        self.property(id, stored).is_some_and(|value| types.contains(&value.ty()))
    }

    fn names_of_types(&self, id: Id, types: &[VariantType]) -> Vec<&str> {
        self.instance(id).properties.iter()
            .filter_map(|(name, value)| types.contains(&value.ty()).then_some(name.as_str()))
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rbx_dom_weak::{InstanceBuilder, ustr};
    use rbx_dom_weak::types::Content;

    #[test]
    fn xml_keeps_root_and_child_ranges_with_empty_branches() {
        let empty = Dom::new(WeakDom::new(InstanceBuilder::new("DataModel")));
        assert!(empty.roots().is_empty());

        let folder = |name: &str| InstanceBuilder::new("Folder").with_name(name);
        let value = InstanceBuilder::new("StringValue").with_name("雪.1").with_property("Value", "café");
        let model = WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            folder("A").with_children([folder("Same"), folder("Same").with_child(value)]),
            folder("B").with_child(folder("Leaf")),
        ]));
        let mut xml = Vec::new();
        rbx_xml::to_writer_default(&mut xml, &model, model.root().children()).unwrap();
        let tree = Dom::new(rbx_xml::from_reader_default(xml.as_slice()).unwrap());
        assert_eq!(tree.len(), 6);
        assert_eq!(tree.roots(), &[0, 1]);
        assert_eq!(tree.children(0), &[2, 3]);
        assert_eq!(tree.children(1), &[4]);
        assert!(tree.children(2).is_empty());
        assert_eq!(tree.children(3), &[5]);
        assert!(tree.children(5).is_empty());
        assert_eq!([0, 1, 2, 3, 4, 5].map(|id| tree.parent(id)), [None, None, Some(0), Some(0), Some(1), Some(3)]);
        assert_eq!((tree.name(5), tree.class(5)), ("雪.1", "StringValue"));
        assert!(matches!(tree.read(5, "Value"), Some(Cow::Borrowed(Variant::String(text))) if text == "café"));
        assert!(tree.read(5, "value").is_none());
        assert!(tree.ids.get().is_none());
    }

    #[test]
    fn only_nonempty_references_need_the_reverse_index() {
        let target = Ref::new();
        let links = InstanceBuilder::new("Folder")
            .with_property("Direct", target)
            .with_property("Asset", Content::from_referent(target))
            .with_property("Missing", Ref::new())
            .with_property("Empty", Ref::none())
            .with_property("Label", "a".repeat(8192));
        let dom = Dom::new(WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            links, InstanceBuilder::new("Part").with_referent(target),
        ])));
        let tree: &dyn Tree = &dom;
        let missing = "UnknownChildOverTheSparsePropertyThreshold";
        assert!(tree.read(0, missing).is_none());
        assert!(Ustr::from_existing(missing).is_none());
        assert_eq!(tree.names_of_types(0, &[VariantType::String]), ["Label"]);
        let Some(Cow::Borrowed(label)) = tree.read(0, "Label") else { panic!("expected a borrowed property") };
        let Some(Cow::Borrowed(keyed)) = tree.read_key(0, ustr("Label")) else { panic!("expected the same property") };
        assert!(std::ptr::eq(label, keyed));
        assert!(tree.read_key(1, ustr("Label")).is_none());
        assert_eq!(tree.reference(0, "Label"), None);
        assert_eq!(tree.reference(0, "Empty"), None);
        assert!(dom.ids.get().is_none());
        assert_eq!(tree.reference(0, "Asset"), Some(1));
        assert_eq!(tree.reference(0, "Direct"), Some(1));
        assert_eq!(tree.reference(0, "Missing"), None);
        assert_eq!(dom.ids.get().unwrap().len(), tree.len());
    }
}
