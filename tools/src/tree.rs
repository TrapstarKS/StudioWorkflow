//! What the readers of a place file share. An instance is its position in the file.
use rbx_dom_weak::types::{Variant, VariantType};
use rbx_dom_weak::Ustr;
use std::borrow::Cow;

pub type Id = u32;

pub trait Tree {
    #[allow(dead_code)] // not every binary counts them
    fn len(&self) -> usize;
    /// The services of a place, or the top of a model.
    fn roots(&self) -> &[Id];
    fn class(&self, id: Id) -> &str;
    fn name(&self, id: Id) -> &str;
    fn parent(&self, id: Id) -> Option<Id>;
    fn children(&self, id: Id) -> &[Id];
    /// The names that the file stores for this instance, `Name` left out.
    fn stored(&self, id: Id) -> Vec<&str>;
    /// The value under a stored name. A `Ref` value comes from `reference`.
    fn value(&self, id: Id, stored: &str) -> Option<Variant>;
    /// Borrow an already decoded property. Column readers can return a temporary value.
    fn read(&self, id: Id, stored: &str) -> Option<Cow<'_, Variant>> {
        self.value(id, stored).map(Cow::Owned)
    }
    /// A scan can reuse an interned property key across instances.
    fn read_key(&self, id: Id, key: Ustr) -> Option<Cow<'_, Variant>> {
        self.read(id, key.as_str())
    }
    /// Visit a String once while its storage is live. False for a missing value or any other type.
    fn visit_string(&self, id: Id, stored: &str, visit: &mut dyn FnMut(&str)) -> bool {
        let Some(value) = self.read(id, stored) else { return false };
        let Variant::String(text) = value.as_ref() else { return false };
        visit(text);
        true
    }
    fn reference(&self, id: Id, stored: &str) -> Option<Id>;
    /// Instances of one shape store the same names, but for a value that could not be brought to its new
    /// name. None: ask each instance.
    fn shape(&self, _id: Id) -> Option<usize> {
        None
    }
    /// The names of every instance of the shape, with the ones that this instance has no value for.
    fn names(&self, id: Id) -> Vec<&str> {
        self.stored(id)
    }
    /// False when the value is of none of these types, which can be known without decoding it.
    fn may_be(&self, _id: Id, _stored: &str, _types: &[VariantType]) -> bool {
        true
    }
    /// Like `names`, including any possible migrations, restricted to the requested types.
    fn names_of_types(&self, id: Id, types: &[VariantType]) -> Vec<&str> {
        let mut names = self.names(id);
        names.retain(|name| self.may_be(id, name, types));
        names
    }
    /// Why a value read since the last call could not be decoded. Its `value` was None, so check this before
    /// answering.
    fn fault(&self) -> Option<&str> {
        None
    }
}
