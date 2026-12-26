//! Script commands stay with one Play, including when a new GPU has to repaint a frame.
use kiu_core::{Doc, Ref};
use kiu_engine::effects::EffectCommand;
use kiu_render::effects::Call;
use std::collections::{HashMap, VecDeque};

const MAX_AGE: f64 = 60.;
const MAX_CALLS: usize = 65_536;

#[derive(Clone, Copy)]
struct Batch {
    time: f64,
    // Absolute sequence of the last call, even if the queue drops part of this batch.
    end: u64,
}

#[derive(Default, Clone)]
pub(super) struct History {
    end: u64,
    calls: VecDeque<EffectCommand>,
    batches: VecDeque<Batch>,
    offsets: HashMap<Ref, (u64, f64, f32)>,
}

impl History {
    fn remember(
        offsets: &mut HashMap<Ref, (u64, f64, f32)>, before: u64, time: f64, calls: impl Iterator<Item = EffectCommand>,
    ) {
        for (i, command) in calls.enumerate() {
            if let EffectCommand::SetTextureOffset { beam, offset } = command {
                offsets.insert(beam, (before + i as u64 + 1, time, offset));
            }
        }
    }

    fn retire(&mut self, limit: usize) {
        let batch = self.batches[0];
        let before = self.end - self.calls.len() as u64;
        let count = limit.min((batch.end - before) as usize);
        Self::remember(&mut self.offsets, before, batch.time, self.calls.drain(..count));
        if before + count as u64 == batch.end {
            self.batches.pop_front();
        }
    }

    pub(super) fn collect(&mut self, time: f64, calls: Vec<EffectCommand>) {
        while self.batches.front().is_some_and(|batch| time - batch.time > MAX_AGE) {
            self.retire(MAX_CALLS);
        }
        if calls.is_empty() {
            return;
        }
        let keep = MAX_CALLS.saturating_sub(calls.len());
        while self.calls.len() > keep {
            self.retire(self.calls.len() - keep);
        }
        let mut calls = calls.into_iter();
        let excess = calls.len().saturating_sub(MAX_CALLS);
        if excess > 0 {
            Self::remember(&mut self.offsets, self.end, time, calls.by_ref().take(excess));
            self.end += excess as u64;
        }
        self.end += calls.len() as u64;
        self.batches.push_back(Batch { time, end: self.end });
        self.calls.extend(calls);
    }
}

#[derive(Default)]
pub(super) struct Playback {
    scene: Option<u64>,
    applied: u64,
    time: f64,
}

impl Playback {
    /// A fresh scene has no surviving particles. A live video keeps them between frames.
    pub(super) fn advance(
        &mut self, doc: &Doc, time: Option<f64>, history: &History,
        mut send: impl FnMut(Ref, Call, f32),
    ) -> f32 {
        let scene = doc.serial;
        let now = time.unwrap_or(MAX_AGE);
        let fresh = self.scene != Some(scene) || self.time > now || self.applied > history.end;
        if fresh {
            self.applied = 0;
            self.time = 0.;
        }
        let before = history.end - history.calls.len() as u64;
        if self.applied < before {
            for (&beam, &(seq, at, offset)) in &history.offsets {
                if seq > self.applied {
                    send(beam, Call::Offset(offset), (now - at).max(0.) as f32);
                }
            }
        }
        let mut cursor = self.applied.max(before);
        if cursor < history.end {
            let first = if cursor == before { 0 } else {
                history.batches.iter().rposition(|batch| batch.end <= cursor).map_or(0, |i| i + 1)
            };
            let mut calls = history.calls.range((cursor - before) as usize..);
            for batch in history.batches.range(first..) {
                let age = (now - batch.time).max(0.) as f32;
                for &command in calls.by_ref().take((batch.end - cursor) as usize) {
                    let (target, call) = match command {
                        EffectCommand::Emit { emitter, count } => (emitter, Call::Emit(count)),
                        EffectCommand::Clear { target } => (target, Call::Clear),
                        EffectCommand::SetTextureOffset { beam, offset } => (beam, Call::Offset(offset)),
                    };
                    send(target, call, age);
                }
                cursor = batch.end;
            }
        }
        let elapsed = (now - self.time).max(0.);
        self.scene = Some(scene);
        self.applied = history.end;
        self.time = now;
        elapsed as f32
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn video_applies_calls_once_and_replacement_devices_replay_the_recent_history() {
        let doc = Doc::new(kiu_core::io::new_place(false));
        let r = doc.root();
        let mut history = History::default();
        let mut playback = Playback::default();
        history.collect(0., vec![EffectCommand::Emit { emitter: r, count: 9 }]);
        history.collect(60.5, vec![EffectCommand::Clear { target: r }, EffectCommand::Emit { emitter: r, count: 3 }]);
        history.collect(61., vec![EffectCommand::SetTextureOffset { beam: r, offset: 0.5 }]);
        let mut calls = Vec::new();
        let elapsed = playback.advance(&doc, Some(62.), &history, |r, c, ago| calls.push((r, c, ago)));
        assert_eq!(elapsed, 62.);
        assert_eq!(calls, [(r, Call::Clear, 1.5), (r, Call::Emit(3), 1.5), (r, Call::Offset(0.5), 1.)]);
        assert_eq!(playback.advance(&doc, Some(62.), &history, |_, _, _| panic!("duplicate")), 0.);
        history.collect(62., vec![EffectCommand::Clear { target: r }]);
        let mut next = Vec::new();
        assert_eq!(playback.advance(&doc, Some(62.5), &history, |_, c, age| next.push((c, age))), 0.5);
        assert_eq!(next, [(Call::Clear, 0.5)]);
        let mut replayed = 0;
        Playback::default().advance(&doc, Some(62.5), &history, |_, _, _| replayed += 1);
        assert_eq!(replayed, 4);
        history.collect(123., Vec::new());
        assert!(history.calls.is_empty());
        let mut aged = Vec::new();
        Playback::default().advance(&doc, Some(123.), &history, |r, c, ago| aged.push((r, c, ago)));
        assert_eq!(aged, [(r, Call::Offset(0.5), 62.)]);
    }

    #[test]
    fn only_the_latest_offset_survives_expiration_and_queue_pressure() {
        let doc = Doc::new(kiu_core::io::new_place(false));
        let beam = doc.root();
        let mut history = History::default();
        let offset = |offset| EffectCommand::SetTextureOffset { beam, offset };
        history.collect(0., vec![offset(0.5), offset(0.75)]);
        history.collect(1., vec![EffectCommand::Clear { target: beam }; MAX_CALLS]);
        assert_eq!(history.calls.len(), MAX_CALLS);
        history.collect(63., vec![]);
        let mut calls = Vec::new();
        let mut playback = Playback::default();
        playback.advance(&doc, Some(63.), &history, |r, c, ago| calls.push((r, c, ago)));
        assert_eq!(calls, [(beam, Call::Offset(0.75), 63.)]);
        playback.advance(&doc, Some(64.), &history, |_, _, _| panic!("duplicate offset"));
    }

    #[test]
    fn oversized_batch_keeps_sequence_and_age_after_partial_eviction() {
        let doc = Doc::new(kiu_core::io::new_place(false));
        let beam = doc.root();
        let offset = |offset| EffectCommand::SetTextureOffset { beam, offset };
        let mut batch = vec![EffectCommand::Clear { target: beam }; MAX_CALLS + 2];
        batch[1] = offset(0.25);
        batch[2] = offset(0.5);
        batch[MAX_CALLS + 1] = offset(0.75);
        let mut history = History::default();
        history.collect(0., batch);
        assert_eq!(history.offsets[&beam], (2, 0., 0.25));
        history.collect(1., vec![EffectCommand::Emit { emitter: beam, count: 2 }]);
        assert_eq!(history.offsets[&beam], (3, 0., 0.5));
        history.collect(MAX_AGE, Vec::new());
        assert_eq!(history.calls.len(), MAX_CALLS);
        history.collect(60.25, Vec::new());
        let mut calls = Vec::new();
        Playback::default().advance(&doc, Some(60.25), &history, |_, c, age| calls.push((c, age)));
        assert_eq!(calls, [(Call::Offset(0.75), 60.25), (Call::Emit(2), 59.25)]);
    }

    #[test]
    fn edit_emitters_are_warm_and_another_run_has_no_calls() {
        let doc = Doc::new(kiu_core::io::new_place(false));
        let history = History::default();
        let mut playback = Playback::default();
        assert_eq!(playback.advance(&doc, None, &history, |_, _, _| unreachable!()), 60.);
        assert_eq!(playback.advance(&doc, None, &history, |_, _, _| unreachable!()), 0.);
    }
}
