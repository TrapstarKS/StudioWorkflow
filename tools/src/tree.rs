//! What the readers of a place file share. An instance is its position in the file.
use rbx_dom_weak::types::Variant;

pub type Id = u32;

pub trait Tree {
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
}
