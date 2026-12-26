//! Notifications are hints. Only the state of the assets in the picture decides readiness.
use std::sync::{Arc, Condvar, Mutex, Once, Weak};
use std::time::{Duration, Instant};

type Signal = (Mutex<u64>, Condvar);

/// Past its time, a picture still waits this long for the next asset to arrive.
const QUIET: Duration = Duration::from_secs(10);
/// How many times longer it waits for news while files that are here are still being opened. Programs that
/// take the whole processor hold that up for seconds, and a file that never opens must not hold the picture.
const PATIENT: u32 = 3;

/// How long a picture waits for its assets: until `soft`, and past it while they keep arriving or are
/// still being put together, never past `hard`. The picture itself is over by `end`. The clones share
/// what they learn, so the GPU driver follows the wait.
#[derive(Clone)]
pub(super) struct Patience(Arc<Mutex<Limits>>);

struct Limits {
    from: [Instant; 2],
    soft: Instant,
    hard: Instant,
    end: Instant,
    quiet: Duration,
    // Grows with every download. It never goes back.
    arrivals: fn() -> u64,
    // Whether work goes on with what is already here. On a busy computer it outlasts the last download.
    working: fn() -> bool,
    // Whether files of this run are here and not opened yet. Asked under other locks: it takes none.
    opening: Arc<dyn Fn() -> bool + Send + Sync>,
    seen: u64,
    last: Option<Instant>,
    late: Duration,
    // Up to here `late` is complete. The waits of one picture may overlap.
    counted: Option<Instant>,
}

impl From<Instant> for Patience {
    fn from(until: Instant) -> Self {
        Self::new(until, until, || 0)
    }
}

impl Patience {
    pub(super) fn new(soft: Instant, hard: Instant, arrivals: fn() -> u64) -> Self {
        let hard = hard.max(soft);
        Self(Arc::new(Mutex::new(Limits {
            from: [soft, hard], soft, hard, end: hard, quiet: QUIET, arrivals, working: || false, opening: Arc::new(|| false),
            seen: arrivals(), last: None, late: Duration::ZERO, counted: None,
        })))
    }

    pub(super) fn while_working(self, working: fn() -> bool) -> Self {
        self.limits().working = working;
        self
    }

    pub(super) fn while_opening(self, opening: impl Fn() -> bool + Send + Sync + 'static) -> Self {
        self.limits().opening = Arc::new(opening);
        self
    }

    /// The time left to draw after the last wait.
    pub(super) fn ending(self, end: Instant) -> Self {
        self.limits().end = end;
        self
    }

    /// For a job of the same picture that waits for no asset, also when it comes after the run's own time.
    pub(super) fn without_wait(&self, start: Instant) -> Self {
        Self::from(start).ending(self.end(start))
    }

    #[cfg(test)]
    pub(super) fn quiet_after(self, quiet: Duration) -> Self {
        self.limits().quiet = quiet;
        self
    }

    fn limits(&self) -> std::sync::MutexGuard<'_, Limits> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn arrived(&self) {
        self.limits().last = Some(Instant::now());
    }

    /// Where the wait ends, as far as is known now.
    pub(super) fn until(&self) -> Instant {
        let mut limits = self.limits();
        // A video frame's two limits move together even when the GPU opening is charged later.
        if limits.from[0] == limits.from[1] {
            return limits.soft;
        }
        let count = (limits.arrivals)();
        if count != limits.seen || (limits.working)() {
            limits.seen = count;
            limits.last = Some(Instant::now());
        }
        let opening = (limits.opening)();
        if opening {
            limits.last.get_or_insert_with(Instant::now);
        }
        let quiet = if opening { limits.quiet * PATIENT } else { limits.quiet };
        limits.last.map_or(limits.soft, |at| (at + quiet).clamp(limits.soft, limits.hard))
    }

    /// The real time the waits of this picture took past their limits.
    pub(super) fn late(&self) -> Duration {
        self.limits().late
    }

    /// When a run that ends at `deadline` has to be done with this picture.
    pub(super) fn end(&self, deadline: Instant) -> Instant {
        let limits = self.limits();
        deadline.max(limits.end).max(limits.hard)
    }

    fn waited(&self) {
        self.waited_until(Instant::now());
    }

    pub(super) fn waited_until(&self, now: Instant) {
        let mut limits = self.limits();
        let now = now.min(limits.hard);
        let from = limits.counted.map_or(limits.soft, |at| at.max(limits.soft));
        if now > from {
            limits.late += now - from;
            limits.counted = Some(now);
        }
    }

    /// Moves both limits from where they began. Every call replaces the one before.
    pub(super) fn postpone(&self, by: impl Fn(Instant) -> Instant) {
        let mut limits = self.limits();
        limits.soft = by(limits.from[0]);
        limits.hard = if limits.from[0] == limits.from[1] { limits.soft } else { limits.from[1].max(limits.soft) };
    }
}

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
    pub(super) fn settle<T>(&self, until: impl Into<Patience>, mut probe: impl FnMut() -> (T, bool)) -> (T, Duration) {
        self.settle_with_retry(until, || {
            let (snapshot, pending) = probe();
            (snapshot, pending, None)
        })
    }

    /// A transient failure may become eligible for another request without a store event.
    pub(super) fn settle_with_retry<T>(
        &self, until: impl Into<Patience>, mut probe: impl FnMut() -> (T, bool, Option<Duration>),
    ) -> (T, Duration) {
        let patience = until.into();
        let (epoch, changed) = &*self.0;
        let mut waited = Duration::ZERO;
        loop {
            let before = *epoch.lock().unwrap_or_else(|e| e.into_inner());
            let began = Instant::now();
            let (snapshot, pending, retry) = probe();
            if !pending {
                return (snapshot, waited);
            }
            let mut latest = epoch.lock().unwrap_or_else(|e| e.into_inner());
            if *latest != before {
                patience.arrived();
            }
            let asleep = Instant::now();
            let mut until = patience.until();
            if asleep >= until {
                return (snapshot, waited);
            }
            // Scene construction consumes part of the retry interval too.
            let due = retry.map(|_| asleep + retry_delay(retry, asleep - began, until - asleep));
            while *latest == before {
                let now = Instant::now();
                // An asset still on its way moves the limit without a store event.
                until = until.max(patience.until());
                let left = due.map_or(until, |at| at.min(until)).saturating_duration_since(now);
                if left.is_zero() {
                    break;
                }
                latest = changed.wait_timeout(latest, left).unwrap_or_else(|e| e.into_inner()).0;
            }
            if *latest != before {
                patience.arrived();
            }
            patience.waited();
            waited += asleep.elapsed();
        }
    }

    /// `load` tells nothing while its pieces arrive: the limit is read again every half second.
    pub(super) fn dressed(load: &kiu_engine::AvatarLoad, patience: &Patience) {
        while !load.settled() {
            let (now, until) = (Instant::now(), patience.until());
            if now >= until {
                break;
            }
            load.wait_until(until.min(now + Duration::from_millis(500)));
            patience.waited();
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

    fn arriving(wake: &Wake, every: u64, count: u64) -> (Arc<std::sync::atomic::AtomicU64>, std::thread::JoinHandle<()>) {
        let here = Arc::new(std::sync::atomic::AtomicU64::new(0));
        let (seen, wake) = (Arc::clone(&here), wake.clone());
        (here, std::thread::spawn(move || for _ in 0..count {
            std::thread::sleep(Duration::from_millis(every));
            seen.fetch_add(1, Ordering::SeqCst);
            wake.signal();
        }))
    }

    #[test]
    fn a_fixed_frame_never_needs_store_progress_to_find_its_deadline() {
        let start = Instant::now();
        let frame = Patience::from(start)
            .while_working(|| panic!("unexpected fit lookup"))
            .while_opening(|| panic!("unexpected file lookup"));
        assert_eq!(frame.until(), start);
        let open = Duration::from_millis(45);
        frame.postpone(|at| at + open);
        frame.arrived();
        assert_eq!(frame.until(), start + open);
        frame.waited_until(start + open * 2);
        assert_eq!(frame.late(), Duration::ZERO);
    }

    #[test]
    fn a_picture_keeps_waiting_while_its_assets_arrive() {
        let ms = Duration::from_millis;
        let wake = Wake::default();
        let start = Instant::now();
        let patience = Patience::new(start + ms(60), start + ms(120_000), || 0).quiet_after(ms(60_000));
        let mut others = None;
        let (count, _) = wake.settle(patience.clone(), || {
            // The first asset arrives during the first look: a busy machine may start the sender after the limit.
            let (here, _) = others.get_or_insert_with(|| {
                wake.signal();
                arriving(&wake, 40, 7)
            });
            let count = 1 + here.load(Ordering::SeqCst);
            (count, count < 8)
        });
        assert_eq!(count, 8, "the picture was taken at its first limit, with assets still arriving");
        let late = patience.late();
        assert!(late >= ms(200) && late <= start.elapsed() - ms(60), "{late:?}");
        others.unwrap().1.join().unwrap();
    }

    #[test]
    fn a_picture_stops_at_its_ceiling_and_when_nothing_arrives() {
        let ms = Duration::from_millis;
        let wake = Wake::default();
        // A busy machine stops for seconds and starts a sender late: the first asset arrives during the
        // first look, and what must not be waited for lies minutes away.
        let start = Instant::now();
        let (soft, hard) = (start + ms(30), start + ms(200));
        let endless = Patience::new(soft, hard, || 0).quiet_after(ms(60_000));
        let (mut looks, mut sender) = (Vec::new(), None);
        wake.settle(endless.clone(), || {
            sender.get_or_insert_with(|| {
                wake.signal();
                arriving(&wake, 10, 60).1
            });
            looks.push(Instant::now());
            ((), true)
        });
        assert!((ms(200)..ms(30_000)).contains(&start.elapsed()), "{:?}", start.elapsed());
        // Every wait but the last look is counted, and nothing past the ceiling.
        let counted = looks.iter().rev().nth(1).map_or(Duration::ZERO, |at| hard.min(*at).saturating_duration_since(soft));
        assert!((counted..=ms(170)).contains(&endless.late()), "{:?} of {counted:?}", endless.late());
        sender.unwrap().join().unwrap();

        let start = Instant::now();
        let quiet = Patience::new(start + ms(40), start + ms(120_000), || 0).quiet_after(ms(60_000));
        wake.settle(quiet.clone(), || ((), true));
        assert!(start.elapsed() < ms(30_000) && quiet.late() < ms(30_000), "no asset arrived: the first limit holds");
        let start = Instant::now();
        let stalled = Patience::new(start + ms(30), start + ms(120_000), || 0).quiet_after(ms(100));
        let (mut others, mut arrived) = (None, 0);
        wake.settle(stalled, || {
            let (here, _) = others.get_or_insert_with(|| {
                wake.signal();
                arriving(&wake, 20, 3)
            });
            arrived = here.load(Ordering::SeqCst);
            ((), true)
        });
        // The time without news runs from the last one that arrived.
        assert!((ms(100 + 20 * arrived)..ms(30_000)).contains(&start.elapsed()), "{:?} after {arrived}", start.elapsed());
        others.unwrap().1.join().unwrap();
    }

    #[test]
    fn a_picture_waits_for_what_is_still_being_put_together() {
        static WORKING: AtomicBool = AtomicBool::new(true);
        let ms = Duration::from_millis;
        let wake = Wake::default();
        let worker = wake.clone();
        // The last download came long ago, and the clothes take 400 ms more on a busy computer.
        let dresser = std::thread::spawn(move || {
            std::thread::sleep(ms(400));
            WORKING.store(false, Ordering::SeqCst);
            worker.signal();
        });
        let now = Instant::now();
        let patience = Patience::new(now + ms(30), now + ms(120_000), || 0).quiet_after(ms(60))
            .while_working(|| WORKING.load(Ordering::SeqCst));
        let (dressed, _) = wake.settle(patience, || {
            let working = WORKING.load(Ordering::SeqCst);
            (!working, working)
        });
        dresser.join().unwrap();
        assert!(dressed);
        // Work that never ends still meets the ceiling.
        let now = Instant::now();
        let patience = Patience::new(now + ms(20), now + ms(200), || 0).quiet_after(ms(50)).while_working(|| true);
        wake.settle(patience, || ((), true));
        assert!((ms(200)..ms(30_000)).contains(&now.elapsed()));
    }

    #[test]
    fn a_picture_waits_for_files_that_are_here_and_not_forever() {
        let ms = Duration::from_millis;
        let wake = Wake::default();
        let opening = Arc::new(AtomicBool::new(true));
        let (worker, opened) = (wake.clone(), Arc::clone(&opening));
        // Nothing arrives any more, and other programs leave no processor to open what is here.
        let opener = std::thread::spawn(move || {
            std::thread::sleep(ms(400));
            opened.store(false, Ordering::SeqCst);
            worker.signal();
        });
        let now = Instant::now();
        let seen = Arc::clone(&opening);
        let patience = Patience::new(now + ms(30), now + ms(240_000), || 0).quiet_after(ms(60_000))
            .while_opening(move || seen.load(Ordering::SeqCst));
        let (complete, _) = wake.settle(patience, || {
            let opening = opening.load(Ordering::SeqCst);
            (!opening, opening)
        });
        opener.join().unwrap();
        assert!(complete, "the picture was taken with files still to be opened");

        // One that never opens: longer than without it, and well before the ceiling.
        let now = Instant::now();
        let stuck = Patience::new(now + ms(20), now + ms(240_000), || 0).quiet_after(ms(100)).while_opening(|| true);
        wake.settle(stuck, || ((), true));
        assert!((ms(300)..ms(60_000)).contains(&now.elapsed()), "{:?}", now.elapsed());
        // And never past the ceiling.
        let now = Instant::now();
        let short = Patience::new(now + ms(20), now + ms(200), || 0).quiet_after(ms(60_000)).while_opening(|| true);
        wake.settle(short, || ((), true));
        assert!((ms(200)..ms(60_000)).contains(&now.elapsed()), "{:?}", now.elapsed());
    }

    #[test]
    fn a_download_still_transferring_counts_as_an_arrival() {
        static BYTES: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let ms = Duration::from_millis;
        let start = Instant::now();
        let patience = Patience::new(start + ms(100), start + ms(120_000), || BYTES.load(Ordering::SeqCst)).quiet_after(ms(300));
        // The first bytes are here before the wait: a busy machine may start the sender after the limit.
        BYTES.fetch_add(1, Ordering::SeqCst);
        let sender = std::thread::spawn(move || for _ in 0..10 {
            std::thread::sleep(ms(50));
            BYTES.fetch_add(1, Ordering::SeqCst);
        });
        // No store event at all: one large file is on its way.
        let mut parts = 0;
        Wake::default().settle(patience, || {
            parts = BYTES.load(Ordering::SeqCst);
            ((), true)
        });
        assert!(start.elapsed() >= ms(300 + 50 * (parts - 1)), "{:?} after {parts}", start.elapsed());
        sender.join().unwrap();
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
