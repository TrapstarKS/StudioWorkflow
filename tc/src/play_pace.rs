//! Keeps the game clock from running ahead of the downloads, so a wait does not end before the place is
//! up. While a script waits for a file the clock almost stops, and a step that waits for a condition
//! with other downloads on their way runs at most at real time.
use super::visual::Allowance;
use std::collections::BTreeMap;
use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

const FRAME: Duration = Duration::from_micros(16_667);
/// The real time of one frame while a script waits for a file.
const POLL: Duration = Duration::from_millis(100);
/// After the last file, the time a script has to ask for the next one.
const SETTLES: Duration = Duration::from_millis(150);
/// How long a file that failed still counts as on its way.
const AGAIN: Duration = Duration::from_secs(2);
/// Downloads that stopped arriving hold nothing.
const STALLED: Duration = Duration::from_secs(10);

// A process plays one place at a time.
static ARRIVALS: AtomicU64 = AtomicU64::new(0);
static FILES: Mutex<Files> = Mutex::new(Files { waiting: BTreeMap::new(), check: None, last: None });

struct Files {
    // Until when each file counts, by asset id.
    waiting: BTreeMap<u64, Instant>,
    // Earliest possible expiry. Removing a file can leave an early check, never a late one.
    check: Option<Instant>,
    last: Option<Instant>,
}

impl Files {
    fn track(&mut self, id: u64, until: Instant) {
        self.waiting.insert(id, until);
        if self.check.is_none_or(|at| until < at) {
            self.check = Some(until);
        }
    }

    fn pending(&mut self, now: Instant) -> usize {
        if self.check.is_some_and(|at| at <= now) {
            self.waiting.retain(|_, until| *until > now);
            self.check = self.waiting.values().copied().min();
        }
        self.waiting.len()
    }
}

fn files() -> std::sync::MutexGuard<'static, Files> {
    FILES.lock().unwrap_or_else(|e| e.into_inner())
}

/// Grows with every piece of a download. It never goes back.
pub(crate) fn arrivals() -> u64 {
    ARRIVALS.load(Ordering::Relaxed)
}

#[allow(dead_code)]
pub(crate) fn arrived() {
    ARRIVALS.fetch_add(1, Ordering::Relaxed);
}

/// The whole files one request asks for, in the name of a script that yields until they come.
#[allow(dead_code)]
pub(crate) struct Asked(Vec<u64>);

#[allow(dead_code)]
impl Asked {
    pub(crate) fn new(ids: Vec<u64>, until: Instant) -> Self {
        if !ids.is_empty() {
            let mut files = files();
            for &id in &ids {
                files.track(id, until);
            }
        }
        Self(ids)
    }

    /// `again` when it may still be asked for once more.
    pub(crate) fn answered(&mut self, id: u64, again: bool) {
        let Some(at) = self.0.iter().position(|&asked| asked == id) else { return };
        self.0.swap_remove(at);
        let (mut files, now) = (files(), Instant::now());
        if again {
            files.track(id, now + AGAIN);
        } else {
            files.waiting.remove(&id);
            files.last = Some(now);
        }
    }
}

impl Drop for Asked {
    fn drop(&mut self) {
        if !self.0.is_empty() {
            let mut files = files();
            self.0.iter().for_each(|id| { files.waiting.remove(id); });
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct Downloads {
    arrivals: u64,
    // Files a script waits for.
    files: usize,
    settling: bool,
    // Every other asset still missing, asked only while a step waits for a condition.
    others: usize,
}

impl Downloads {
    fn now(others: usize) -> Self {
        let (mut files, now) = (files(), Instant::now());
        Self {
            arrivals: arrivals(), files: files.pending(now),
            settling: files.last.is_some_and(|at| now.duration_since(at) < SETTLES), others,
        }
    }
}

pub(super) struct Clock {
    allowance: Allowance,
    // Without an allowance the brake may still take this much of the run's own real time.
    own: Duration,
    pub(super) held: Duration,
    seen: Option<(Downloads, Instant)>,
    exhausted: bool,
}

impl Clock {
    pub(super) fn new(allowance: Allowance, real: f64) -> Self {
        let own = if allowance.left().is_zero() { Duration::from_secs_f64(real / 2.0) } else { Duration::ZERO };
        Self { allowance, own, held: Duration::ZERO, seen: None, exhausted: false }
    }

    /// The real time the next frame has to take, or None to run free.
    pub(super) fn brake(&mut self, others: impl FnOnce() -> usize) -> Option<Duration> {
        // Neither budget can refill during a run.
        if self.exhausted {
            return None;
        }
        self.pace(Downloads::now(others()), Instant::now())
    }

    fn pace(&mut self, downloads: Downloads, now: Instant) -> Option<Duration> {
        let each = match downloads {
            Downloads { files: 1.., .. } => POLL,
            Downloads { settling: true, .. } | Downloads { others: 1.., .. } => FRAME,
            _ => {
                self.seen = None;
                return None;
            }
        };
        match self.seen {
            Some((before, at)) if before == downloads => if now.duration_since(at) >= STALLED { return None },
            _ => self.seen = Some((downloads, now)),
        }
        let left = if self.own.is_zero() { self.allowance.left() } else { self.own };
        self.exhausted = left.is_zero();
        (!self.exhausted).then_some(each.min(left))
    }

    /// Sleeps what is missing from `each`, or until a file a script waits for is here. `paced` is the
    /// real time a run with a speed gives this frame anyway: only what goes past it is held.
    pub(super) fn rest(&mut self, began: Instant, each: Duration, paced: Duration) {
        let start = Instant::now();
        let files = self.seen.map_or(0, |(downloads, _)| downloads.files);
        loop {
            let left = each.saturating_sub(began.elapsed());
            if left.is_zero() || files > 0 && Downloads::now(0).files != files {
                break;
            }
            std::thread::sleep(if files == 0 { left } else { left.min(Duration::from_millis(5)) });
        }
        let slept = start.elapsed().min(began.elapsed().saturating_sub(paced));
        self.held += slept;
        self.own = self.own.saturating_sub(slept);
        self.allowance.spend(slept);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn clock(most: u64) -> Clock {
        Clock::new(Allowance::new(Duration::from_secs(most)), 45.0)
    }

    #[test]
    fn polling_tracks_earlier_retries_and_later_replacements() {
        let mut files = Files { waiting: BTreeMap::new(), check: None, last: None };
        let start = Instant::now();
        let at = |seconds| start + Duration::from_secs(seconds);
        files.track(1, at(10));
        files.track(2, at(10));
        files.track(1, at(2));
        assert_eq!(files.pending(at(1)), 2);
        assert_eq!(files.pending(at(2)), 1);
        files.track(2, at(15));
        assert_eq!(files.pending(at(10)), 1);
        files.track(3, at(12));
        files.waiting.remove(&3);
        assert_eq!(files.pending(at(12)), 1);
        assert_eq!(files.pending(at(15)), 0);
        assert_eq!(files.check, None);
    }

    #[test]
    fn only_downloads_that_advance_hold_the_clock_and_never_past_the_ceiling() {
        let start = Instant::now();
        let at = |seconds| start + Duration::from_secs(seconds);
        let idle = Downloads::default();
        let file = Downloads { files: 1, ..idle };
        let mut clock = clock(60);
        assert_eq!(clock.pace(idle, start), None);
        assert_eq!(clock.pace(file, start), Some(POLL));
        assert_eq!(clock.pace(file, at(9)), Some(POLL));
        assert_eq!(clock.pace(file, at(10)), None, "a file that never comes does not stop the game for good");
        let moved = Downloads { arrivals: 1, ..file };
        assert_eq!(clock.pace(moved, at(11)), Some(POLL));
        assert_eq!(clock.pace(Downloads { others: 3, ..idle }, at(11)), Some(FRAME));
        assert_eq!(clock.pace(Downloads { settling: true, ..idle }, at(11)), Some(FRAME));
        clock.allowance.spend(Duration::from_secs(60));
        assert_eq!(clock.pace(moved, at(12)), None, "the run's allowance is the ceiling");
        assert_eq!(clock.brake(|| panic!("polled after spending the allowance")), None);
    }

    #[test]
    fn final_download_pause_fits_the_remaining_allowance() {
        let mut clock = clock(1);
        clock.allowance.spend(Duration::from_millis(993));
        let file = Downloads { files: 1, ..Downloads::default() };
        assert_eq!(clock.pace(file, Instant::now()), Some(Duration::from_millis(7)));
    }

    #[test]
    fn a_run_at_real_time_sleeps_a_frame_once() {
        let mut clock = clock(60);
        let began = Instant::now();
        assert_eq!(clock.pace(Downloads { others: 1, ..Downloads::default() }, began), Some(FRAME));
        clock.rest(began, FRAME, FRAME);
        let real = began.elapsed();
        assert!(real >= FRAME);
        // What `speed` sees of this frame is the whole of it, so it has nothing left to sleep.
        assert!(real - clock.held >= FRAME, "{real:?} {:?}", clock.held);
        let slow = Instant::now();
        clock.rest(slow, POLL, FRAME);
        assert!(clock.held >= POLL - FRAME);
    }

    #[test]
    fn a_run_with_its_own_real_time_gives_up_to_half_of_it() {
        let mut clock = Clock::new(Allowance::default(), 0.04);
        let image = Downloads { others: 1, ..Downloads::default() };
        let now = Instant::now();
        assert_eq!(clock.pace(image, now), Some(FRAME));
        clock.rest(now, Duration::from_millis(25), Duration::ZERO);
        assert!(clock.held >= Duration::from_millis(20) && clock.own.is_zero());
        assert_eq!(clock.pace(image, Instant::now()), None);
        assert_eq!(clock.brake(|| panic!("polled after spending the run's own time")), None);
    }
}
