//! A blocked submission cannot enforce its own timeout.
use super::ready::Patience;
use std::sync::{Arc, Weak, mpsc};
use std::sync::atomic::{AtomicU8, Ordering};
use std::time::{Duration, Instant};

type Work<S> = Box<dyn FnOnce(&mut S) + Send>;

const IDLE: u8 = 0;
const READING: u8 = 1;
const CLOSED: u8 = 2;

/// One worker per attempt. Closing the gate also prevents a late second read for the HUD.
#[derive(Clone, Default)]
pub(super) struct ModelAccess(Arc<AtomicU8>);

pub(super) struct Reading<'a>(&'a ModelAccess);

impl ModelAccess {
    pub(super) fn enter(&self) -> Result<Reading<'_>, String> {
        self.0.compare_exchange(IDLE, READING, Ordering::AcqRel, Ordering::Acquire)
            .map(|_| Reading(self)).map_err(|_| "capture expired before reading the model".into())
    }

    pub(super) fn close_while_reading(&self) -> bool {
        self.0.swap(CLOSED, Ordering::AcqRel) == READING
    }
}

impl Drop for Reading<'_> {
    fn drop(&mut self) {
        let _ = self.0.0.compare_exchange(READING, IDLE, Ordering::Release, Ordering::Relaxed);
    }
}

#[derive(Default)]
pub(super) struct Driver<S> {
    sender: Option<mpsc::SyncSender<Work<S>>>,
    workers: Vec<Weak<()>>,
}

pub(super) fn cutoff(now: Instant, deadline: Instant, retry: bool) -> Instant {
    if retry || now >= deadline {
        deadline
    } else {
        now + (deadline.saturating_duration_since(now) / 2).min(Duration::from_secs(4))
    }
}

enum Progress<T> {
    Submitting(Instant),
    Done(Result<T, String>),
}

impl<S: Default + 'static> Driver<S> {
    fn start(&mut self) -> Result<(), String> {
        self.workers.retain(|worker| worker.strong_count() != 0);
        if self.workers.len() >= 2 {
            return Err("GPU workers still blocked".into());
        }
        let (tx, rx) = mpsc::sync_channel::<Work<S>>(1);
        let alive = Arc::new(());
        self.workers.push(Arc::downgrade(&alive));
        std::thread::Builder::new().name("play-draw".into()).spawn(move || {
            let _alive = alive;
            let mut state = S::default();
            for job in rx {
                job(&mut state);
            }
        }).map_err(|_| "cannot start GPU worker")?;
        self.sender = Some(tx);
        Ok(())
    }

    pub(super) fn run<T: Send + 'static>(
        &mut self, deadline: Instant, assets_until: impl Into<Patience>, retry: bool, discard: impl FnOnce(),
        task: impl FnOnce(&mut S, Instant) -> Result<T, String> + Send + 'static,
    ) -> Result<T, String> {
        self.draw(deadline, assets_until, retry, discard, move |state, submit| task(state, submit()))
    }

    pub(super) fn draw<T: Send + 'static>(
        &mut self, deadline: Instant, assets_until: impl Into<Patience>, retry: bool, discard: impl FnOnce(),
        task: impl FnOnce(&mut S, Box<dyn FnOnce() -> Instant>) -> Result<T, String> + Send + 'static,
    ) -> Result<T, String> {
        if self.sender.is_none() {
            self.start()?;
        }
        let now = Instant::now();
        let patience = assets_until.into();
        // The wait before this job, such as the avatar's, may have gone past the run's own time.
        if now >= patience.end(deadline) {
            return Err("real_seconds expired before GPU submission".into());
        }
        // Scene assembly may itself upload buffers. Bound a stuck upload separately.
        let assembly = {
            let patience = patience.clone();
            move || patience.end(deadline).min(patience.until().max(now) + Duration::from_secs(12))
        };
        // Assets that keep arriving move the limit of the whole attempt with them.
        let submission = {
            let patience = patience.clone();
            move || cutoff(patience.until(), patience.end(deadline), retry)
        };
        let mut until = assembly();
        let mut submitted = false;
        let (tx, rx) = mpsc::sync_channel(2);
        let job = Box::new(move |state: &mut S| {
            let notice = tx.clone();
            let submit = Box::new(move || {
                let limit = cutoff(Instant::now().max(patience.until()), patience.end(deadline), retry);
                if notice.send(Progress::Submitting(limit)).is_err() {
                    return Instant::now();
                }
                limit
            });
            let _ = tx.send(Progress::Done(task(state, submit)));
        });
        if self.sender.as_ref().unwrap().try_send(job).is_err() {
            self.sender = None;
            return Err("GPU worker unavailable".into());
        }
        let error = loop {
            match rx.recv_timeout(until.saturating_duration_since(Instant::now())) {
                Ok(Progress::Submitting(limit)) => (until, submitted) = (limit, true),
                Ok(Progress::Done(Ok(value))) => return Ok(value),
                Ok(Progress::Done(Err(error))) => break error,
                Err(mpsc::RecvTimeoutError::Timeout) => {
                    let moved = if submitted { submission() } else { assembly() };
                    if moved <= Instant::now() {
                        break "GPU timed out".to_owned();
                    }
                    until = moved;
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => break "GPU worker stopped".to_owned(),
            }
        };
        self.sender = None;
        discard();
        Err(error)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_timeout_holding_the_model_must_end_play_and_never_reopen_the_gate() {
        let access = ModelAccess::default();
        let worker = access.clone();
        let read = worker.enter().unwrap();
        assert!(access.close_while_reading());
        drop(read);
        assert!(worker.enter().is_err());
    }

    #[test]
    fn a_timeout_between_world_and_hud_reads_allows_a_retry_but_no_late_read() {
        let access = ModelAccess::default();
        let worker = access.clone();
        drop(worker.enter().unwrap());
        assert!(!access.close_while_reading());
        assert!(worker.enter().is_err());
        assert!(ModelAccess::default().enter().is_ok());
    }

    #[test]
    fn only_the_initial_attempt_reserves_time_for_recovery() {
        let now = Instant::now();
        let deadline = now + Duration::from_secs(6);
        assert_eq!(cutoff(now, deadline, false), now + Duration::from_secs(3));
        assert_eq!(cutoff(now, deadline, true), deadline);
        assert_eq!(cutoff(deadline + Duration::from_secs(1), deadline, false), deadline);
    }

    #[test]
    fn submission_budget_starts_after_scene_assembly_and_keeps_the_original_deadline() {
        let mut driver = Driver::<()>::default();
        let now = Instant::now();
        let deadline = now + Duration::from_secs(15);
        let (built, limit) = driver.draw(deadline, now, false, || panic!(), |_, submit| {
            let built = Instant::now();
            Ok((built, submit()))
        }).unwrap();
        assert!(limit >= cutoff(built, deadline, false));
        assert!(limit <= deadline);
        let heavy = now + Duration::from_secs(10);
        assert_eq!(cutoff(heavy, deadline, false), heavy + Duration::from_millis(2500));
    }

    #[test]
    fn assets_that_keep_arriving_do_not_make_the_gpu_look_stuck() {
        let mut driver = Driver::<()>::default();
        let now = Instant::now();
        let ms = Duration::from_millis;
        // The run ends at 300 ms, and the job waits 600 ms for its assets, one every 50 ms.
        let patience = Patience::new(now + ms(100), now + ms(5000), || 0).quiet_after(ms(1000));
        let waiting = patience.clone();
        let wake = super::super::ready::Wake::default();
        let drawn = driver.run(now + ms(300), patience, false, || panic!(), move |_, _| {
            let sender = wake.clone();
            let feeder = std::thread::spawn(move || for _ in 0..12 {
                std::thread::sleep(ms(50));
                sender.signal();
            });
            wake.settle(waiting, || ((), !feeder.is_finished()));
            Ok(3)
        });
        assert_eq!(drawn, Ok(3));
    }

    #[test]
    fn a_picture_whose_avatar_came_after_the_runs_own_time_is_still_drawn() {
        let mut driver = Driver::<()>::default();
        let now = Instant::now();
        let ms = Duration::from_millis;
        let deadline = now + ms(60);
        let patience = Patience::new(now + ms(30), now + ms(5000), || 0).while_working(|| true);
        let (waiting, wake) = (patience.clone(), super::super::ready::Wake::default());
        driver.run(deadline, patience.clone(), false, || panic!(), move |_, _| {
            let (sender, here) = (wake.clone(), Arc::new(std::sync::atomic::AtomicBool::new(false)));
            let ready = here.clone();
            let avatar = std::thread::spawn(move || {
                std::thread::sleep(ms(200));
                ready.store(true, std::sync::atomic::Ordering::SeqCst);
                sender.signal();
            });
            wake.settle(waiting, || ((), !here.load(std::sync::atomic::Ordering::SeqCst)));
            avatar.join().unwrap();
            Ok(())
        }).unwrap();
        assert!(Instant::now() > deadline);
        assert_eq!(driver.draw(deadline, patience.clone(), false, || panic!(), |_, submit| Ok(submit() > Instant::now())), Ok(true));
        // The second attempt opens the GPU again, with nothing left to wait for.
        assert_eq!(driver.run(deadline, patience.without_wait(now), true, || panic!(), |_, limit| Ok(limit > Instant::now())), Ok(true));
    }

    #[test]
    fn resources_live_and_drop_on_the_same_worker() {
        struct Handle(std::thread::ThreadId, mpsc::Sender<std::thread::ThreadId>);
        impl Drop for Handle {
            fn drop(&mut self) {
                let _ = self.1.send(std::thread::current().id());
            }
        }
        let mut driver = Driver::<Option<Handle>>::default();
        let (done, dropped) = mpsc::channel();
        let now = Instant::now();
        let deadline = now + Duration::from_secs(5);
        let thread = driver.run(deadline, now, false, || panic!(), move |slot, _| {
            let id = std::thread::current().id();
            *slot = Some(Handle(id, done));
            Ok(id)
        }).unwrap();
        assert_ne!(thread, std::thread::current().id());
        let same = driver.run(deadline, now, false, || panic!(), |slot, _| Ok(slot.as_ref().unwrap().0)).unwrap();
        assert_eq!(thread, same);
        drop(driver);
        assert_eq!(dropped.recv_timeout(Duration::from_secs(5)).unwrap(), thread);
    }

    #[test]
    fn hung_submission_is_discarded_from_the_caller_and_only_once() {
        let mut driver = Driver::<()>::default();
        let caller = std::thread::current().id();
        let mut retired = 0;
        let (release, blocked) = mpsc::channel();
        let first = driver.run(Instant::now() + Duration::from_millis(100), Instant::now(), false, || {
            assert_eq!(std::thread::current().id(), caller);
            retired += 1;
        }, move |_, _| {
            let _ = blocked.recv_timeout(Duration::from_secs(5));
            Ok(1)
        });
        assert!(first.is_err());
        let deadline = Instant::now() + Duration::from_secs(3);
        assert_eq!(driver.run(deadline, Instant::now(), true, || retired += 1, move |_, until| {
            assert_eq!(until, deadline);
            Ok(2)
        }), Ok(2));
        assert_eq!(retired, 1);
        let _ = release.send(());
    }

    #[test]
    fn no_discard_before_work_or_on_success() {
        let mut driver = Driver::<()>::default();
        assert!(driver.run(Instant::now(), Instant::now(), false, || panic!(), |_, _| Ok(1)).is_err());
        for _ in 0..3 {
            assert_eq!(driver.run(Instant::now() + Duration::from_secs(2), Instant::now(), false, || panic!(), |_, _| Ok(2)), Ok(2));
        }
        assert_eq!(driver.workers.len(), 1);
    }
}
