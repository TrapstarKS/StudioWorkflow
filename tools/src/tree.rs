//! What the readers of a place file share. An instance is its position in the file.
use rbx_dom_weak::types::{Variant, VariantType};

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
    /// Why a value read since the last call could not be decoded. Its `value` was None, so check this before
    /// answering.
    fn fault(&self) -> Option<&str> {
        None
    }
}
