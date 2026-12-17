//! Remote messages as `bridge.luau` leaves them in an outbox and reads them from an inbox.
//!
//! A message is an ObjectValue named by its kind. Its Value is the remote, its attributes hold the
//! encoded arguments, which nobody reads on the way, and its children point at the instances in them.

use super::feed::weight;
use kiu_core::{Doc, InstanceBuilder, Ref, Variant, ustr};
use rbx_types::Attributes;
use std::str::FromStr;

pub(super) const PORTS: &str = "return _G.studioWorkflowReplication.ports";
// The engine answers Ok for code that yielded or was stopped by the script timeout: only the value
// tells that `drain` returned.
pub(super) const DRAIN: &str = "_G.studioWorkflowReplication.drain() return \"drained\"";

/// Whether the answer to `DRAIN` is its value, after what was logged meanwhile.
pub(super) fn drained(answer: &str) -> bool {
    answer.lines().next_back() == Some("drained")
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Kind {
    Event,
    Call,
    Reply,
    Failure,
    // only written here: a client's Player gets its character
    Character,
}

const KINDS: [(Kind, &str); 5] = [(Kind::Event, "event"), (Kind::Call, "call"), (Kind::Reply, "reply"), (Kind::Failure, "failure"), (Kind::Character, "character")];

impl Kind {
    fn name(self) -> &'static str {
        KINDS.iter().find(|(kind, _)| *kind == self).map_or("", |(_, name)| *name)
    }

    /// Whether the message goes to the remote itself, and not to a caller that waits.
    pub(super) fn needs_remote(self) -> bool {
        matches!(self, Kind::Event | Kind::Call)
    }
}

#[derive(Debug)]
pub(super) struct Letter {
    pub(super) kind: Kind,
    pub(super) remote: Ref,
    pub(super) items: Vec<Ref>,
    pub(super) body: Attributes,
}

impl Letter {
    pub(super) fn character(player: Ref, character: Ref) -> Letter {
        let body = Attributes::new().with("Call", 0.0f64).with("Count", 1.0f64).with("Body", "i".to_string());
        Letter { kind: Kind::Character, remote: player, items: vec![character], body }
    }

    pub(super) fn bytes(&self) -> usize {
        32 + 16 * self.items.len() + self.body.iter().map(|(name, value)| name.len() + weight(value)).sum::<usize>()
    }

    /// The error that a `Failure` carries, which the VM of the caller logs again. The body has that one
    /// string: a tag, its length in 4 bytes, and the text.
    pub(super) fn failure(&self) -> Option<String> {
        if self.kind != Kind::Failure {
            return None;
        }
        let body: &[u8] = match self.body.get("Body")? {
            Variant::String(text) => text.as_bytes(),
            Variant::BinaryString(bytes) => bytes.as_ref(),
            _ => return None,
        };
        Some(String::from_utf8_lossy(body.get(5..)?).into_owned())
    }

    /// The same message with every instance as the receiver knows it.
    pub(super) fn map(mut self, mut to: impl FnMut(Ref) -> Ref) -> Letter {
        self.remote = to(self.remote);
        for item in &mut self.items {
            *item = to(*item);
        }
        self
    }
}

#[derive(Clone, Copy, Debug)]
pub(super) struct Ports {
    pub(super) inbox: Ref,
    pub(super) outbox: Ref,
    // whose messages this end carries
    pub(super) player: Ref,
}

/// What `GetDebugId` answers, as the identity it stands for.
pub(super) fn identity(text: &str) -> Option<Ref> {
    Ref::from_str(text).ok().filter(|r| r.is_some())
}

impl Ports {
    pub(super) fn parse(text: &str) -> Result<Ports, String> {
        let refs: Vec<Option<Ref>> = text.split_whitespace().map(identity).collect();
        match refs.as_slice() {
            [Some(inbox), Some(outbox), Some(player)] => Ok(Ports { inbox: *inbox, outbox: *outbox, player: *player }),
            _ => Err("the link between the worlds did not answer with its mailboxes and its player".into()),
        }
    }
}

fn pointed(doc: &Doc, holder: Ref) -> Ref {
    match doc.get_raw(holder, "Value") {
        Some(Variant::Ref(target)) => *target,
        _ => Ref::none(),
    }
}

/// Takes every message out of `outbox`, in the order they were posted, or none of them. The second
/// list is what is left of them in the document.
pub(super) fn take(doc: &mut Doc, outbox: Ref) -> Result<(Vec<Letter>, Vec<Ref>), String> {
    let messages = doc.children_of(outbox).to_vec();
    let mut kinds = Vec::with_capacity(messages.len());
    for &message in &messages {
        let name = doc.name_of(message);
        kinds.push(KINDS.iter().find(|(_, known)| *known == name).map(|(kind, _)| *kind).ok_or_else(|| format!("the link between the worlds posted an unknown message {name:?}"))?);
        if !matches!(doc.get_raw(message, "Attributes"), Some(Variant::Attributes(_))) {
            return Err("the link between the worlds posted an empty message".into());
        }
    }
    let mut letters = Vec::with_capacity(messages.len());
    for (&message, kind) in messages.iter().zip(kinds) {
        // Moved out, not copied: all the clients' outboxes can be full before the queue refuses any.
        let body = match doc.dom.get_by_ref_mut(message).and_then(|instance| instance.properties.remove(&ustr("Attributes"))) {
            Some(Variant::Attributes(body)) => body,
            _ => Attributes::new(),
        };
        let items = doc.children_of(message).iter().map(|item| pointed(doc, *item)).collect();
        letters.push(Letter { kind, remote: pointed(doc, message), items, body });
        doc.destroy(message);
    }
    Ok((letters, messages))
}

/// Drops the arguments of messages that were read: the document keeps the instances until the Lua
/// collector lets go of them.
pub(super) fn empty(doc: &mut Doc, messages: &[Ref]) {
    for &message in messages {
        doc.set_prop(message, "Attributes", None);
    }
}

pub(super) fn put(doc: &mut Doc, inbox: Ref, letter: Letter) -> Ref {
    let pointer = |name: &str, target: Ref| InstanceBuilder::new("ObjectValue").with_name(name).with_property("Value", Variant::Ref(target));
    let message = pointer(letter.kind.name(), letter.remote)
        .with_property("Attributes", Variant::Attributes(letter.body))
        .with_children(letter.items.into_iter().map(|item| pointer("item", item)));
    doc.insert_builder(message, inbox)
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::io;

    #[test]
    fn messages_keep_their_order_arguments_and_instances() {
        let mut doc = Doc::new(io::new_place(false));
        let shared = doc.service("ReplicatedStorage").unwrap();
        let remote = doc.create("RemoteEvent", shared);
        let other = doc.create("Folder", shared);
        let mailbox = doc.create("Folder", Ref::none());
        for (number, kind) in [Kind::Event, Kind::Call].into_iter().enumerate() {
            let body = Attributes::new().with("Call", number as f64).with("Count", 2.0f64).with("Body", "ii".to_string());
            put(&mut doc, mailbox, Letter { kind, remote, items: vec![other, Ref::none()], body });
        }
        let (letters, left) = take(&mut doc, mailbox).unwrap();
        assert!(left.len() == 2 && left.iter().all(|message| doc.destroyed.contains(message) && doc.get_raw(*message, "Attributes").is_none()));
        assert_eq!(letters.iter().map(|letter| letter.kind).collect::<Vec<_>>(), vec![Kind::Event, Kind::Call]);
        assert_eq!((letters[1].remote, letters[1].items.as_slice()), (remote, [other, Ref::none()].as_slice()));
        assert_eq!(letters[1].body.get("Call"), Some(&Variant::Float64(1.0)));
        assert!(doc.children_of(mailbox).is_empty() && take(&mut doc, mailbox).unwrap().0.is_empty());
        assert!(letters[0].bytes() > 32);

        let mapped = Letter::character(remote, other).map(|r| if r == other { remote } else { Ref::none() });
        assert_eq!((mapped.remote, mapped.items), (Ref::none(), vec![remote]));
    }

    #[test]
    fn a_body_leaves_the_document_without_a_copy() {
        let place = |body: &Attributes| match body.get("Body") {
            Some(Variant::String(text)) => text.as_ptr(),
            other => panic!("{other:?}"),
        };
        let mut doc = Doc::new(io::new_place(false));
        let mailbox = doc.create("Folder", Ref::none());
        let message = put(&mut doc, mailbox, Letter::character(Ref::none(), Ref::none()));
        let Some(Variant::Attributes(body)) = doc.get_raw(message, "Attributes") else { panic!("no body") };
        let before = place(body);
        assert_eq!(place(&take(&mut doc, mailbox).unwrap().0[0].body), before);
    }

    #[test]
    fn something_else_in_an_outbox_is_an_error() {
        let mut doc = Doc::new(io::new_place(false));
        let mailbox = doc.create("Folder", Ref::none());
        let message = put(&mut doc, mailbox, Letter::character(Ref::none(), Ref::none()));
        doc.create("Folder", mailbox);
        assert!(take(&mut doc, mailbox).is_err());
        // what could be read is still there, so nothing was lost without a count
        assert!(doc.children_of(mailbox).contains(&message) && doc.get_raw(message, "Attributes").is_some());
    }

    #[test]
    fn a_drain_is_done_only_when_its_value_came_back() {
        for answer in ["drained", "[error] play:3: game error\ndrained", "[error] a\n[warn] b\ndrained\n"] {
            assert!(drained(answer), "{answer}");
        }
        // what the engine answers for code that yielded, or that the script timeout stopped
        const RUNNING: &str = "(o código cedeu e continua rodando em segundo plano)";
        for answer in ["", "nil", RUNNING, &format!("[error] Script timeout: exhausted allowed execution time\n{RUNNING}"), &format!("drained\n{RUNNING}"), "[error] not drained"] {
            assert!(!drained(answer), "{answer}");
        }
    }

    #[test]
    fn a_failure_is_read_back_as_the_caller_will_log_it() {
        let letter = |kind, body| Letter { kind, remote: Ref::none(), items: vec![], body: Attributes::new().with("Body", body) };
        let body = |text: &[u8]| [b"s".as_slice(), &(text.len() as u32).to_le_bytes(), text].concat();
        let text = "Main:17: número negativo";
        assert_eq!(letter(Kind::Failure, Variant::BinaryString(body(text.as_bytes()).into())).failure().as_deref(), Some(text));
        assert_eq!(letter(Kind::Failure, Variant::String("s\u{3}\0\0\0bad".into())).failure().as_deref(), Some("bad"));
        assert_eq!(letter(Kind::Failure, Variant::String("s".into())).failure(), None);
        assert_eq!(letter(Kind::Reply, Variant::String("s\u{3}\0\0\0bad".into())).failure(), None);
    }

    #[test]
    fn ports_are_two_mailboxes_and_a_player() {
        let (inbox, outbox, player) = (Ref::new(), Ref::new(), Ref::new());
        let ports = Ports::parse(&format!("{inbox} {outbox} {player}\n")).unwrap();
        assert_eq!((ports.inbox, ports.outbox, ports.player), (inbox, outbox, player));
        for text in ["", "nil", &format!("{inbox} {outbox}"), &format!("{inbox} {outbox} {player} {inbox}"), &format!("{inbox} {outbox} nil"), "0 0 0"] {
            assert!(Ports::parse(text).is_err(), "{text}");
        }
    }

    #[test]
    fn the_bridge_marks_its_own_errors() {
        use super::super::scripts::{BRIDGE, BRIDGE_SOURCE};
        assert!(BRIDGE_SOURCE.contains(&format!("local FAULT = \"{BRIDGE}: \"")));
        assert!(KINDS.iter().all(|(_, name)| BRIDGE_SOURCE.contains(&format!("function handlers.{name}("))));
    }

    // The bridge refuses a message before it copies it, so the queue must not count more than the bridge.
    #[test]
    fn the_bridge_has_the_limits_of_the_queue_and_never_charges_less() {
        use super::super::{scripts::BRIDGE_SOURCE, transport::{MAX_MESSAGE_BYTES, MAX_PENDING_BYTES, MAX_PENDING_MESSAGES}};
        use rbx_types::{Color3, ColorSequence, ColorSequenceKeypoint};
        const MESSAGE: usize = 128;
        const HOLDER: usize = 512;
        const LEAF: usize = 352;
        for line in [
            format!("local MAX_MESSAGE_BYTES = {} * 1024 * 1024", MAX_MESSAGE_BYTES >> 20), format!("local MAX_PENDING_BYTES = {} * 1024 * 1024", MAX_PENDING_BYTES >> 20),
            format!("local MAX_PENDING_MESSAGES = {MAX_PENDING_MESSAGES}"),
            format!("local MESSAGE_BYTES = {MESSAGE}"), format!("local HOLDER_BYTES = {HOLDER}"), format!("local LEAF_BYTES = {LEAF}"),
        ] {
            assert!(BRIDGE_SOURCE.lines().any(|known| known == line), "{line}");
        }
        let body = |text: &str| Attributes::new().with("Call", 1.0f64).with("Count", 1.0f64).with("Body", text.to_string());
        let bytes = |body, items| Letter { kind: Kind::Event, remote: Ref::none(), items, body }.bytes();
        assert!(bytes(body(""), vec![]) <= MESSAGE && bytes(body("i"), vec![Ref::none()]) <= MESSAGE + 1 + HOLDER);
        let keypoints = vec![ColorSequenceKeypoint::new(0.0, Color3::new(0.0, 0.0, 0.0)); 20];
        assert!(bytes(body("a").with("v1048576", ColorSequence { keypoints }), vec![]) <= MESSAGE + 1 + LEAF);
    }
}
