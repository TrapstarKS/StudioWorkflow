//! Script commands stay with one Play, including when a new GPU has to repaint a frame.
use kiu_core::{Doc, Ref};
use kiu_engine::effects::EffectCommand;
use kiu_render::effects::Call;
use std::collections::{HashMap, VecDeque};

const MAX_AGE: f64 = 60.;
const MAX_CALLS: usize = 65_536;

#[derive(Default, Clone)]
pub(super) struct History {
    end: u64,
    calls: VecDeque<(f64, EffectCommand)>,
    offsets: HashMap<Ref, (u64, f64, f32)>,
}

impl History {
    fn retire(&mut self) {
        let seq = self.end - self.calls.len() as u64 + 1;
        if let Some((time, EffectCommand::SetTextureOffset { beam, offset })) = self.calls.pop_front() {
            self.offsets.insert(beam, (seq, time, offset));
        }
    }

    pub(super) fn collect(&mut self, time: f64, calls: Vec<EffectCommand>) {
        while self.calls.front().is_some_and(|(at, _)| time - at > MAX_AGE) {
            self.retire();
        }
        for call in calls {
            if self.calls.len() == MAX_CALLS {
                self.retire();
            }
            self.calls.push_back((time, call));
            self.end += 1;
        }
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
        if self.applied < history.end - history.calls.len() as u64 {
            for (&beam, &(seq, at, offset)) in &history.offsets {
                if seq > self.applied {
                    send(beam, Call::Offset(offset), (now - at).max(0.) as f32);
                }
            }
        }
        let count = (history.end - self.applied).min(history.calls.len() as u64) as usize;
        for &(at, command) in history.calls.range(history.calls.len() - count..) {
            let (target, call) = match command {
                EffectCommand::Emit { emitter, count } => (emitter, Call::Emit(count)),
                EffectCommand::Clear { target } => (target, Call::Clear),
                EffectCommand::SetTextureOffset { beam, offset } => (beam, Call::Offset(offset)),
            };
            send(target, call, (now - at).max(0.) as f32);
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
    fn edit_emitters_are_warm_and_another_run_has_no_calls() {
        let doc = Doc::new(kiu_core::io::new_place(false));
        let history = History::default();
        let mut playback = Playback::default();
        assert_eq!(playback.advance(&doc, None, &history, |_, _, _| unreachable!()), 60.);
        assert_eq!(playback.advance(&doc, None, &history, |_, _, _| unreachable!()), 0.);
    }
}
