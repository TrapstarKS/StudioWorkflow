//! What the link leaves in the server's document: the instances of messages that were handled.
//!
//! The engine frees destroyed instances at the end of every 60th frame, unless `bridge_events` holds a
//! change of that frame, and one part that moves is such a change. So a busy server world may never
//! free any. The messages are freed here, between two frames. What the game destroyed is not: only
//! the engine can tell whether one of its tables (a tween, Debris, an animation) still holds it. Its
//! number is bounded instead.

use kiu_core::{Doc, Ref};
use std::collections::HashSet;

/// Destroyed instances that may wait in the server's document.
pub(super) const MAX_DESTROYED: usize = 100_000;
// as often as the engine, or sooner after this many more
const SWEEP_FRAMES: u64 = 60;
const SWEEP_INSTANCES: usize = 4096;

#[derive(Default)]
pub(super) struct Spent {
    // messages and the holders in them
    ours: HashSet<Ref>,
    swept: usize,
}

impl Spent {
    /// Notes a message of the link, which can be freed once it is destroyed.
    pub(super) fn add(&mut self, doc: &Doc, message: Ref) {
        self.ours.extend(doc.children_of(message));
        self.ours.insert(message);
    }

    /// Call it right after a frame, with `bridge_events` already taken: while an event waits, the
    /// document frees nothing.
    pub(super) fn sweep(&mut self, doc: &mut Doc, frame: u64, limit: usize) -> Result<(), String> {
        if !self.ours.is_empty() && (frame % SWEEP_FRAMES == 0 || self.ours.len() >= self.swept + SWEEP_INSTANCES) {
            // No table of the engine names a message, and one that a script can still reach is pinned.
            let ours = &self.ours;
            let freed = doc.reclaim(usize::MAX, &|r| !ours.contains(&r));
            for r in freed {
                self.ours.remove(&r);
            }
            self.swept = self.ours.len();
        }
        let waiting = doc.reclaim_pending();
        if waiting > limit {
            return Err(format!(
                "{waiting} destroyed instances wait in the server world and the limit is {limit}. In isolated Play they are freed only after a frame that changes nothing, so this alone is not a leak of the game: destroy fewer in one run, or split the steps between runs"
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::mailbox::{self, Letter};
    use super::*;
    use kiu_core::{Variant, io};

    #[test]
    fn messages_are_freed_while_the_server_never_stops_changing() {
        let mut doc = Doc::new(io::new_place(false));
        doc.record_history = false;
        (doc.record_bridge, doc.record_events) = (true, true);
        doc.enable_reclaim();
        let shared = doc.service("ReplicatedStorage").unwrap();
        let value = doc.create("NumberValue", shared);
        let game = doc.create("Folder", shared);
        let outbox = doc.create("Folder", Ref::none());
        let mut spent = Spent::default();
        let mut messages = Vec::new();
        for frame in 1..=240u64 {
            doc.set_prop(value, "Value", Some(Variant::Float64(frame as f64)));
            if frame == 1 {
                doc.destroy(game);
            }
            // the engine handles its events, and then tries to free with this still there
            doc.take_events();
            assert!(!doc.bridge_events.is_empty() && doc.reclaim(usize::MAX, &|_| false).is_empty());
            doc.bridge_events.clear();
            spent.sweep(&mut doc, frame, MAX_DESTROYED).unwrap();

            doc.record_bridge = false;
            mailbox::put(&mut doc, outbox, Letter::character(value, shared));
            for message in mailbox::take(&mut doc, outbox).unwrap().1 {
                spent.add(&doc, message);
                messages.push(message);
            }
            doc.record_bridge = true;
        }
        // a message leaves in the second sweep that sees it
        assert!(messages[..179].iter().all(|message| !doc.exists(*message)));
        assert!(doc.reclaim_pending() <= 121, "{}", doc.reclaim_pending());
        // the game's own waits for the engine, and nothing that is still in place was touched
        assert!(doc.exists(game) && doc.exists(value) && doc.exists(outbox));
    }

    #[test]
    fn too_many_destroyed_instances_are_an_error_that_does_not_blame_the_game() {
        let mut doc = Doc::new(io::new_place(false));
        doc.record_history = false;
        doc.enable_reclaim();
        let shared = doc.service("ReplicatedStorage").unwrap();
        let mut spent = Spent::default();
        for count in 1..=4 {
            let item = doc.create("Folder", shared);
            doc.destroy(item);
            let result = spent.sweep(&mut doc, count, 3);
            assert_eq!(result.is_ok(), count <= 3, "{count}");
            if let Err(error) = result {
                assert!(error.contains("4 destroyed instances") && error.contains("not a leak"), "{error}");
            }
        }
    }
}
