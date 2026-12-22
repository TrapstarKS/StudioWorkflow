//! Notifications are hints. Only the state of the assets in the picture decides readiness.
use std::sync::{Arc, Condvar, Mutex, Once, Weak};
use std::time::{Duration, Instant};

type Signal = (Mutex<u64>, Condvar);

#[derive(Clone, Default)]
pub(super) struct Wake(Arc<Signal>);

#[derive(Default)]
struct Subscribers(Mutex<Vec<Weak<Signal>>>);

impl Subscribers {
    fn add(&self, wake: &Wake) {
        let mut listeners = self.0.lock().unwrap_or_else(|e| e.into_inner());
        listeners.retain(|weak| weak.strong_count() > 0);
        listeners.push(Arc::downgrade(&wake.0));
    }

    fn signal_all(&self) {
        let mut listeners = self.0.lock().unwrap_or_else(|e| e.into_inner());
        listeners.retain(|weak| {
            let Some(signal) = weak.upgrade() else { return false };
            Wake(signal).signal();
            true
        });
    }
}

fn shared_events(wake: &Wake) {
    static SUBSCRIBERS: Subscribers = Subscribers(Mutex::new(Vec::new()));
    static INIT: Once = Once::new();
    INIT.call_once(|| {
        kiu_render::layered::set_on_ready(|| SUBSCRIBERS.signal_all());
        kiu_gui2d::measure::set_on_face_ready(|| SUBSCRIBERS.signal_all());
    });
    SUBSCRIBERS.add(wake);
}

impl Wake {
    fn on_ready(&self) -> impl Fn() + Send + Sync + 'static + use<> {
        let weak = Arc::downgrade(&self.0);
        move || {
            if let Some(signal) = weak.upgrade() {
                Wake(signal).signal();
            }
        }
    }

    pub(super) fn attach(
        &self, meshes: &kiu_mesh::MeshStore, textures: &kiu_texture::TextureStore,
        csg: &kiu_csg::CsgStore, images: &kiu_gui2d::ImageStore,
    ) {
        meshes.set_on_ready(self.on_ready());
        textures.set_on_ready(self.on_ready());
        csg.set_on_ready(self.on_ready());
        shared_events(self);
        images.set_on_ready(self.on_ready());
    }

    pub(super) fn signal(&self) {
        let (epoch, changed) = &*self.0;
        let mut n = epoch.lock().unwrap_or_else(|e| e.into_inner());
        *n = n.wrapping_add(1);
        changed.notify_all();
    }

    /// Only a face change can replace a stand-in on the already drawn world panels.
    #[cfg(test)]
    pub(super) fn world_fonts(
        &self, until: Instant, epoch: impl Fn() -> u64, mut draw: impl FnMut() -> bool,
    ) -> (bool, Duration) {
        let mut painted = None;
        self.settle(until, || {
            let current = epoch();
            if painted == Some(current) {
                return (true, true);
            }
            painted = Some(current);
            let pending = draw();
            (pending, pending)
        })
    }

    /// Read the epoch before looking in the stores. A concurrent completion cannot slip
    /// between the last read and sleeping, and no store lock is taken under this lock.
    pub(super) fn settle<T>(&self, until: Instant, mut probe: impl FnMut() -> (T, bool)) -> (T, Duration) {
        self.settle_with_retry(until, || {
            let (snapshot, pending) = probe();
            (snapshot, pending, None)
        })
    }

    /// A transient failure may become eligible for another request without a store event.
    pub(super) fn settle_with_retry<T>(
        &self, until: Instant, mut probe: impl FnMut() -> (T, bool, Option<Duration>),
    ) -> (T, Duration) {
        let (epoch, changed) = &*self.0;
        let mut waited = Duration::ZERO;
        loop {
            let before = *epoch.lock().unwrap_or_else(|e| e.into_inner());
            let began = Instant::now();
            let (snapshot, pending, retry) = probe();
            if !pending {
                return (snapshot, waited);
            }
            let latest = epoch.lock().unwrap_or_else(|e| e.into_inner());
            let now = Instant::now();
            if now >= until {
                return (snapshot, waited);
            }
            // Scene construction consumes part of the retry interval too.
            let delay = retry_delay(retry, now - began, until - now);
            let _result = changed.wait_timeout_while(latest, delay, |n| *n == before)
                .unwrap_or_else(|e| e.into_inner());
            waited += now.elapsed();
        }
    }
}

fn retry_delay(interval: Option<Duration>, elapsed: Duration, left: Duration) -> Duration {
    interval.map_or(left, |interval| {
        interval.saturating_sub(elapsed).max(Duration::from_millis(50)).min(left)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::super::assets::{self, Fate, Held, Status};
    use serde_json::json;
    use std::sync::atomic::{AtomicBool, Ordering};

    fn snapshot(state: Fate) -> (Status, bool) {
        let mut status = Status::default();
        status.record("mesh", 17, state);
        let pending = status.coming > 0;
        (status, pending)
    }

    #[test]
    fn expensive_probes_leave_room_for_other_work_without_extending_the_budget() {
        let ms = Duration::from_millis;
        assert_eq!(retry_delay(Some(ms(500)), ms(120), ms(800)), ms(380));
        assert_eq!(retry_delay(Some(ms(500)), ms(530), ms(800)), ms(50));
        assert_eq!(retry_delay(Some(ms(500)), ms(530), ms(20)), ms(20));
        assert_eq!(retry_delay(None, ms(900), ms(800)), ms(800));
    }

    #[test]
    fn transient_failure_retries_without_an_arrival_but_not_after_the_budget() {
        let wake = Wake::default();
        let mut requests = 0;
        let until = Instant::now() + Duration::from_secs(5);
        let (ready, _) = wake.settle_with_retry(until, || {
            requests += 1;
            (Instant::now() < until, requests == 1, Some(Duration::from_millis(1)))
        });
        assert!(ready);
        assert_eq!(requests, 2);
        let (_, waited) = wake.settle_with_retry(Instant::now(), || {
            requests += 1;
            ((), true, Some(Duration::from_secs(30)))
        });
        assert_eq!(requests, 3);
        assert_eq!(waited, Duration::ZERO);
    }

    #[test]
    fn world_font_arriving_during_draw_repaints_before_the_photo() {
        let wake = Wake::default();
        let generation = std::cell::Cell::new(1);
        let mut draws = 0;
        let (pending, _) = wake.world_fonts(Instant::now() + Duration::from_secs(1), || generation.get(), || {
            draws += 1;
            if draws == 1 {
                generation.set(2);
                wake.signal();
                true
            } else {
                false
            }
        });
        assert!(!pending);
        assert_eq!(draws, 2);
        let (pending, _) = wake.world_fonts(Instant::now(), || 3, || true);
        assert!(pending);
    }

    #[test]
    fn shared_fit_and_font_events_reach_every_live_capture() {
        let listeners = Subscribers::default();
        let a = Wake::default();
        let b = Wake::default();
        listeners.add(&a);
        listeners.add(&b);
        listeners.signal_all();
        assert_eq!(*a.0.0.lock().unwrap(), 1);
        assert_eq!(*b.0.0.lock().unwrap(), 1);
        drop(a);
        listeners.signal_all();
        assert_eq!(*b.0.0.lock().unwrap(), 2);
        assert_eq!(listeners.0.lock().unwrap().len(), 1);
    }

    #[test]
    fn image_callback_during_a_probe_is_seen_and_does_not_keep_a_session_alive() {
        let wake = Wake::default();
        let session = Arc::downgrade(&wake.0);
        let ready = wake.on_ready();
        let mut probes = 0;
        let limit = Duration::from_secs(5);
        let (_, waited) = wake.settle(Instant::now() + limit, || {
            probes += 1;
            if probes == 1 {
                ready();
            }
            ((), probes == 1)
        });
        assert_eq!(probes, 2);
        assert!(waited < limit / 2);
        drop(wake);
        ready();
        assert!(session.upgrade().is_none());
    }

    #[test]
    fn completion_during_wait_wakes_the_capture() {
        let wake = Wake::default();
        let ready = AtomicBool::new(false);
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::scope(|scope| {
            let worker = wake.clone();
            let flag = &ready;
            scope.spawn(move || {
                rx.recv().unwrap();
                flag.store(true, Ordering::Release);
                worker.signal();
            });
            let limit = Duration::from_secs(5);
            let (status, waited) = wake.settle(Instant::now() + limit, || {
                if ready.load(Ordering::Acquire) {
                    return snapshot(Fate::Here);
                }
                tx.send(()).unwrap();
                snapshot(Fate::Coming)
            });
            assert_eq!((status.here, status.coming), (1, 0));
            assert!(waited < limit / 2);
        });
    }

    #[test]
    fn unrelated_completion_cannot_finish_the_wait_or_lose_the_next_signal() {
        let wake = Wake::default();
        let mut reads = 0;
        let limit = Duration::from_secs(5);
        let (status, waited) = wake.settle(Instant::now() + limit, || {
            reads += 1;
            if reads < 3 {
                wake.signal();
                return snapshot(Fate::Coming);
            }
            snapshot(Fate::Here)
        });
        assert_eq!(reads, 3);
        assert_eq!(status.here, 1);
        assert!(waited < limit / 2);
    }

    #[test]
    fn discarded_mesh_does_not_rebuild_on_unrelated_arrivals() {
        let wake = Wake::default();
        let mut builds = 0;
        loop {
            builds += 1;
            let mut pass = super::super::BuildPass::default();
            let mut samples = 0;
            wake.settle(Instant::now() + Duration::from_secs(2), || {
                samples += 1;
                pass.sample(1);
                if samples < 64 {
                    wake.signal();
                }
                ((), samples < 64)
            });
            assert_eq!(samples, 64);
            if !pass.rebuild(builds, false) {
                break;
            }
            assert!(builds < 3);
        }
        assert_eq!(builds, 2);
    }

    #[test]
    fn permanent_failure_reports_the_reason_without_waiting() {
        let wake = Wake::default();
        let (status, waited) = wake.settle(Instant::now() + Duration::from_secs(5), || {
            snapshot(assets::fate(Held::Loading, Some("http_403")))
        });
        assert_eq!(waited, Duration::ZERO);
        assert_eq!((status.lost, status.coming), (1, 0));
        let mut missing = json!({});
        status.report(&mut missing);
        assert_eq!(missing["assets"], json!({"mesh":{"http_403":[17]}}));
    }

    #[test]
    fn deadline_keeps_the_exact_ids_and_the_next_capture_uses_late_arrivals() {
        let wake = Wake::default();
        let ready = AtomicBool::new(false);
        let probe = || {
            let mut status = Status::default();
            for (kind, id) in [("mesh", 23), ("union", 7), ("mesh", 17), ("mesh", 23)] {
                status.record(kind, id, if ready.load(Ordering::Acquire) { Fate::Here } else { Fate::Coming });
            }
            status.record("texture", 42, Fate::Here);
            status.record("hud", 15, Fate::Lost("outside".into()));
            let pending = status.coming > 0;
            (status, pending)
        };
        let (first, _) = wake.settle(Instant::now(), probe);
        let mut missing = json!({});
        first.report(&mut missing);
        assets::normalize(&mut missing);
        assert_eq!(missing["assets"], json!({
            "mesh":{"pending":[17,23]}, "union":{"pending":[7]}, "hud":{"outside":[15]}
        }));
        ready.store(true, Ordering::Release);
        wake.signal();
        let (second, waited) = wake.settle(Instant::now() + Duration::from_secs(5), probe);
        assert_eq!(waited, Duration::ZERO);
        assert_eq!((second.here, second.coming), (5, 0));
        let mut after = json!({});
        second.report(&mut after);
        assert_eq!(after["assets"], json!({"hud":{"outside":[15]}}));
    }
}
