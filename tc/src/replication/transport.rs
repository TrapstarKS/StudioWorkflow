//! The wire between the authoritative server and the isolated clients of one replicated Play.
//!
//! A local queue timed by the frame number the caller passes: no thread, socket or wall clock.
//! Peer 0 is the server, 1..=clients are the clients, and every message has the server at one end.
//!
//! - All peers use one frame counter. It may repeat or skip a frame, never go back.
//! - A message sent at frame F is due at F + latency, in each direction. `drain` returns all that
//!   is due and nothing early, in the order it was sent.
//! - With latency 0 a message is due in the frame it was sent, for a `drain` made after the `send`.
//!   A caller that answers a drain within the same frame has to bound those rounds itself.
//! - A refused call changes nothing here, but the payload of a refused `send` is gone: the caller
//!   must fail the run.
//! - `drain` hands messages over. It does not say they were applied: the caller confirms and counts.

use std::collections::VecDeque;

pub(crate) const SERVER: usize = 0;
pub(crate) const MAX_CLIENTS: usize = 8;
// in each direction
pub(crate) const MAX_LATENCY_FRAMES: u64 = 120;
// sizes are the ones the sender declares; the queue's own overhead is not in them
pub(crate) const MAX_MESSAGE_BYTES: usize = 16 * 1024 * 1024;
// the two totals cover every route together, counting what was sent and not drained
pub(crate) const MAX_PENDING_BYTES: usize = 64 * 1024 * 1024;
// the only bound on messages of 0 bytes
pub(crate) const MAX_PENDING_MESSAGES: usize = 65_536;

// a message of the largest size has to fit an empty queue
const _: () = assert!(MAX_MESSAGE_BYTES <= MAX_PENDING_BYTES);

#[derive(Debug)]
struct Message<T> {
    due: u64,
    from: usize,
    to: usize,
    bytes: usize,
    payload: T,
}

#[derive(Debug)]
pub(crate) struct Transit<T> {
    clients: usize,
    latency: u64,
    // latest frame of an accepted call
    frame: u64,
    // declared bytes of everything in `queue`
    bytes: usize,
    // sorted by `due`, because frames never go back and the latency is fixed
    queue: VecDeque<Message<T>>,
}

impl<T> Transit<T> {
    pub(crate) fn new(clients: usize, latency_frames: u64) -> Result<Self, String> {
        if !(1..=MAX_CLIENTS).contains(&clients) {
            return Err(format!("replication.clients must be from 1 to {MAX_CLIENTS}, got {clients}"));
        }
        if latency_frames > MAX_LATENCY_FRAMES {
            return Err(format!("replication.latency_frames must be from 0 to {MAX_LATENCY_FRAMES}, got {latency_frames}"));
        }
        Ok(Transit { clients, latency: latency_frames, frame: 0, bytes: 0, queue: VecDeque::new() })
    }

    /// Queues one message. `bytes` is the size of the payload as the caller measures it.
    pub(crate) fn send(&mut self, frame: u64, from: usize, to: usize, bytes: usize, payload: T) -> Result<(), String> {
        self.check_frame(frame)?;
        self.check_route(from, to)?;
        if bytes > MAX_MESSAGE_BYTES {
            return Err(format!("a message from {} to {} has {bytes} bytes and the limit is {MAX_MESSAGE_BYTES}: send less data at once", peer(from), peer(to)));
        }
        if self.queue.len() >= MAX_PENDING_MESSAGES {
            return Err(self.full(from, to, format!("{MAX_PENDING_MESSAGES} messages")));
        }
        if bytes > MAX_PENDING_BYTES - self.bytes {
            return Err(self.full(from, to, format!("{MAX_PENDING_BYTES} bytes")));
        }
        let due = frame.checked_add(self.latency).ok_or_else(|| format!("frame {frame} plus {} frames of latency is past the last frame that can be counted", self.latency))?;
        self.queue.push_back(Message { due, from, to, bytes, payload });
        self.bytes += bytes;
        self.frame = frame;
        Ok(())
    }

    /// Takes every message due by `frame`, as (from, to, payload) in the order they were sent.
    pub(crate) fn drain(&mut self, frame: u64) -> Result<Vec<(usize, usize, T)>, String> {
        self.check_frame(frame)?;
        self.frame = frame;
        let ready = self.queue.partition_point(|message| message.due <= frame);
        let mut out = Vec::with_capacity(ready);
        for message in self.queue.drain(..ready) {
            self.bytes -= message.bytes;
            out.push((message.from, message.to, message.payload));
        }
        Ok(out)
    }

    /// Messages sent and not drained yet, whether or not they are due.
    pub(crate) fn pending(&self) -> usize {
        self.queue.len()
    }

    fn check_frame(&self, frame: u64) -> Result<(), String> {
        if frame < self.frame {
            return Err(format!("frame {frame} comes before frame {}, which the replication queue already reached: frames cannot go back", self.frame));
        }
        Ok(())
    }

    fn check_route(&self, from: usize, to: usize) -> Result<(), String> {
        for index in [from, to] {
            if index > self.clients {
                return Err(format!("peer {index} does not exist: this run has the server (0) and clients 1 to {}", self.clients));
            }
        }
        if from == to {
            return Err(format!("{} cannot send a message to itself", peer(from)));
        }
        if from != SERVER && to != SERVER {
            return Err(format!("{} cannot send straight to {}: the message has to go through the server", peer(from), peer(to)));
        }
        Ok(())
    }

    fn full(&self, from: usize, to: usize, limit: String) -> String {
        format!(
            "no room for a message from {} to {}: the replication queue holds at most {limit} and has {} messages with {} bytes in transit. Send less per frame, or use fewer clients or a lower latency_frames",
            peer(from),
            peer(to),
            self.queue.len(),
            self.bytes
        )
    }
}

fn peer(index: usize) -> String {
    if index == SERVER { "the server".into() } else { format!("client {index}") }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::rc::Rc;

    fn wire(clients: usize, latency: u64) -> Transit<&'static str> {
        Transit::new(clients, latency).unwrap()
    }

    #[test]
    fn each_direction_takes_the_whole_latency() {
        let mut wire = wire(1, 3);
        wire.send(10, SERVER, 1, 4, "ping").unwrap();
        for frame in 10..13 {
            assert!(wire.drain(frame).unwrap().is_empty(), "early at frame {frame}");
            assert_eq!(wire.pending(), 1);
        }
        assert_eq!(wire.drain(13).unwrap(), [(SERVER, 1, "ping")]);
        assert_eq!(wire.pending(), 0);

        wire.send(13, 1, SERVER, 4, "pong").unwrap();
        for frame in 13..16 {
            assert!(wire.drain(frame).unwrap().is_empty(), "early at frame {frame}");
        }
        assert_eq!(wire.drain(16).unwrap(), [(1, SERVER, "pong")]);
        assert!(wire.drain(16).unwrap().is_empty());
    }

    #[test]
    fn zero_latency_arrives_in_the_same_frame_and_only_once() {
        let mut wire = wire(2, 0);
        wire.send(7, 1, SERVER, 1, "ask").unwrap();
        wire.send(7, 2, SERVER, 1, "ask too").unwrap();
        assert_eq!(wire.drain(7).unwrap(), [(1, SERVER, "ask"), (2, SERVER, "ask too")]);
        assert!(wire.drain(7).unwrap().is_empty());

        wire.send(7, SERVER, 1, 1, "answer").unwrap();
        assert_eq!(wire.drain(7).unwrap(), [(SERVER, 1, "answer")]);
        assert_eq!(wire.pending(), 0);
    }

    #[test]
    fn messages_due_together_keep_the_order_they_were_sent() {
        for latency in [0, 1, MAX_LATENCY_FRAMES] {
            let mut wire = Transit::new(3, latency).unwrap();
            let routes = [(SERVER, 2), (3, SERVER), (SERVER, 1), (1, SERVER), (SERVER, 2), (3, SERVER), (2, SERVER)];
            let mut sent = Vec::new();
            for number in 0..70 {
                let (from, to) = routes[number % routes.len()];
                wire.send(5, from, to, 70 - number, number).unwrap();
                sent.push((from, to, number));
            }
            assert_eq!(wire.drain(5 + latency).unwrap(), sent, "latency {latency}");
        }
    }

    #[test]
    fn a_late_drain_returns_every_frame_in_order() {
        let mut wire = wire(2, 2);
        wire.send(1, SERVER, 1, 1, "a").unwrap();
        wire.send(1, 2, SERVER, 1, "b").unwrap();
        wire.send(2, SERVER, 2, 1, "c").unwrap();
        wire.send(9, SERVER, 1, 1, "d").unwrap();
        assert_eq!(wire.drain(10).unwrap(), [(SERVER, 1, "a"), (2, SERVER, "b"), (SERVER, 2, "c")]);
        assert_eq!(wire.pending(), 1);
        assert_eq!(wire.drain(11).unwrap(), [(SERVER, 1, "d")]);
    }

    #[test]
    fn options_outside_the_contract_are_refused() {
        for (clients, latency) in [(1, 0), (MAX_CLIENTS, MAX_LATENCY_FRAMES)] {
            assert!(Transit::<()>::new(clients, latency).is_ok());
        }
        for clients in [0, MAX_CLIENTS + 1, usize::MAX] {
            let error = Transit::<()>::new(clients, 0).unwrap_err();
            assert!(error.contains("replication.clients"), "{error}");
        }
        for latency in [MAX_LATENCY_FRAMES + 1, u64::MAX] {
            let error = Transit::<()>::new(1, latency).unwrap_err();
            assert!(error.contains("replication.latency_frames"), "{error}");
        }
    }

    #[test]
    fn invalid_routes_are_refused_and_change_nothing() {
        let mut wire = wire(2, 1);
        wire.send(4, SERVER, 2, 3, "kept").unwrap();
        let routes = [
            (1, 2, "through the server"),
            (2, 1, "through the server"),
            (SERVER, SERVER, "itself"),
            (1, 1, "itself"),
            (SERVER, 3, "peer 3 does not exist"),
            (3, SERVER, "peer 3 does not exist"),
            (usize::MAX, SERVER, "does not exist"),
        ];
        for (from, to, reason) in routes {
            let error = wire.send(50, from, to, 1, "lost").unwrap_err();
            assert!(error.contains(reason), "{from} to {to}: {error}");
        }
        assert_eq!((wire.pending(), wire.bytes, wire.frame), (1, 3, 4));
        assert_eq!(wire.drain(5).unwrap(), [(SERVER, 2, "kept")]);
    }

    #[test]
    fn frames_cannot_go_back() {
        let mut wire = wire(1, 1);
        wire.send(5, SERVER, 1, 1, "first").unwrap();
        assert!(wire.send(4, SERVER, 1, 1, "older").unwrap_err().contains("cannot go back"));
        assert!(wire.drain(4).unwrap_err().contains("cannot go back"));
        assert_eq!(wire.pending(), 1);

        assert_eq!(wire.drain(8).unwrap(), [(SERVER, 1, "first")]);
        assert!(wire.send(7, 1, SERVER, 1, "older").is_err());
        assert!(wire.drain(7).is_err());
        wire.send(8, 1, SERVER, 1, "next").unwrap();
        assert_eq!(wire.drain(9).unwrap(), [(1, SERVER, "next")]);
    }

    #[test]
    fn the_last_frame_does_not_wrap_around() {
        let mut late = wire(1, 1);
        assert!(late.send(u64::MAX, SERVER, 1, 1, "lost").unwrap_err().contains("past the last frame"));
        assert_eq!((late.pending(), late.bytes, late.frame), (0, 0, 0));
        late.send(u64::MAX - 1, SERVER, 1, 1, "last").unwrap();
        assert!(late.drain(u64::MAX - 1).unwrap().is_empty());
        assert_eq!(late.drain(u64::MAX).unwrap(), [(SERVER, 1, "last")]);

        let mut instant = wire(1, 0);
        instant.send(u64::MAX, 1, SERVER, 1, "last").unwrap();
        assert_eq!(instant.drain(u64::MAX).unwrap(), [(1, SERVER, "last")]);
    }

    #[test]
    fn one_message_has_a_size_limit() {
        let mut wire = wire(1, 0);
        for bytes in [MAX_MESSAGE_BYTES + 1, usize::MAX] {
            let error = wire.send(1, SERVER, 1, bytes, "lost").unwrap_err();
            assert!(error.contains(&MAX_MESSAGE_BYTES.to_string()), "{error}");
        }
        assert_eq!((wire.pending(), wire.bytes), (0, 0));
        wire.send(1, SERVER, 1, MAX_MESSAGE_BYTES, "largest").unwrap();
        assert_eq!(wire.drain(1).unwrap(), [(SERVER, 1, "largest")]);
    }

    #[test]
    fn bytes_in_transit_are_limited_and_freed_by_the_drain() {
        let mut wire = wire(2, 1);
        let mut left = MAX_PENDING_BYTES - MAX_MESSAGE_BYTES;
        while left > 0 {
            let bytes = left.min(MAX_MESSAGE_BYTES);
            wire.send(1, SERVER, 1, bytes, "full").unwrap();
            left -= bytes;
        }
        wire.send(2, 2, SERVER, MAX_MESSAGE_BYTES, "later").unwrap();
        let pending = wire.pending();

        let error = wire.send(2, SERVER, 1, 1, "lost").unwrap_err();
        assert!(error.contains("no room") && error.contains("latency_frames"), "{error}");
        assert_eq!((wire.pending(), wire.bytes), (pending, MAX_PENDING_BYTES));
        wire.send(2, SERVER, 1, 0, "empty").unwrap();

        assert_eq!(wire.drain(2).unwrap().len(), pending - 1);
        assert_eq!((wire.pending(), wire.bytes), (2, MAX_MESSAGE_BYTES));
        wire.send(2, SERVER, 1, 1, "fits").unwrap();
        assert_eq!(wire.drain(3).unwrap(), [(2, SERVER, "later"), (SERVER, 1, "empty"), (SERVER, 1, "fits")]);
        assert_eq!((wire.pending(), wire.bytes), (0, 0));
    }

    #[test]
    fn messages_in_transit_are_limited_even_when_empty() {
        let mut wire = Transit::new(1, 0).unwrap();
        for number in 0..MAX_PENDING_MESSAGES {
            wire.send(1, 1, SERVER, 0, number).unwrap();
        }
        let error = wire.send(1, SERVER, 1, 0, usize::MAX).unwrap_err();
        assert!(error.contains(&format!("{MAX_PENDING_MESSAGES} messages")), "{error}");
        assert_eq!(wire.pending(), MAX_PENDING_MESSAGES);

        let drained = wire.drain(1).unwrap();
        assert_eq!(drained.len(), MAX_PENDING_MESSAGES);
        assert!(drained.iter().enumerate().all(|(number, message)| *message == (1, SERVER, number)));
        wire.send(1, SERVER, 1, 0, 0).unwrap();
        assert_eq!(wire.pending(), 1);
    }

    #[test]
    fn payloads_are_not_kept_after_they_leave() {
        let payload = Rc::new(());
        let mut wire = Transit::new(1, 1).unwrap();
        assert!(wire.send(1, 1, 1, 1, payload.clone()).is_err());
        assert_eq!(Rc::strong_count(&payload), 1);

        wire.send(1, SERVER, 1, 1, payload.clone()).unwrap();
        wire.send(2, SERVER, 1, 1, payload.clone()).unwrap();
        assert_eq!(Rc::strong_count(&payload), 3);
        drop(wire.drain(2).unwrap());
        assert_eq!(Rc::strong_count(&payload), 2);
        drop(wire);
        assert_eq!(Rc::strong_count(&payload), 1);
    }

    #[test]
    fn a_long_run_does_not_grow_the_queue() {
        let mut wire = Transit::new(1, 2).unwrap();
        let mut received = 0;
        for frame in 0..10_000u64 {
            wire.send(frame, SERVER, 1, 100, frame).unwrap();
            for (_, _, sent) in wire.drain(frame).unwrap() {
                assert_eq!(sent + 2, frame);
                received += 1;
            }
            assert!(wire.pending() <= 2 && wire.bytes <= 200);
        }
        assert_eq!(received, 9_998);
        assert!(wire.queue.capacity() < 64, "{}", wire.queue.capacity());
    }
}
