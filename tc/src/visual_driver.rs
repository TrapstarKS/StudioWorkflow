//! A blocked submission cannot enforce its own timeout.
use std::sync::{Arc, Weak, mpsc};
use std::time::{Duration, Instant};

type Work = Box<dyn FnOnce() + Send>;

#[derive(Default)]
pub(super) struct Driver {
    sender: Option<mpsc::SyncSender<Work>>,
    workers: Vec<Weak<()>>,
}

fn cutoff(now: Instant, deadline: Instant, retry: bool) -> Instant {
    if retry {
        deadline
    } else {
        now + (deadline.saturating_duration_since(now) / 2).min(Duration::from_secs(4))
    }
}

impl Driver {
    fn start(&mut self) -> Result<(), String> {
        self.workers.retain(|worker| worker.strong_count() != 0);
        if self.workers.len() >= 2 {
            return Err("GPU workers still blocked".into());
        }
        let (tx, rx) = mpsc::sync_channel::<Work>(1);
        let alive = Arc::new(());
        self.workers.push(Arc::downgrade(&alive));
        std::thread::Builder::new().name("play-draw".into()).spawn(move || {
            let _alive = alive;
            for job in rx {
                job();
            }
        }).map_err(|_| "cannot start GPU worker")?;
        self.sender = Some(tx);
        Ok(())
    }

    pub(super) fn run<T: Send + 'static>(
        &mut self, deadline: Instant, retry: bool, discard: impl FnOnce(),
        task: impl FnOnce(Instant) -> Result<T, String> + Send + 'static,
    ) -> Result<T, String> {
        if self.sender.is_none() {
            self.start()?;
        }
        let now = Instant::now();
        if now >= deadline {
            return Err("real_seconds expired before GPU submission".into());
        }
        let until = cutoff(now, deadline, retry);
        let (tx, rx) = mpsc::sync_channel(1);
        let job = Box::new(move || {
            let _ = tx.send(task(until));
        });
        if self.sender.as_ref().unwrap().try_send(job).is_err() {
            self.sender = None;
            return Err("GPU worker unavailable".into());
        }
        let error = match rx.recv_timeout(until.saturating_duration_since(Instant::now())) {
            Ok(Ok(value)) => return Ok(value),
            Ok(Err(error)) => error,
            Err(mpsc::RecvTimeoutError::Timeout) => "GPU timed out".to_owned(),
            Err(mpsc::RecvTimeoutError::Disconnected) => "GPU worker stopped".to_owned(),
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
    fn only_the_initial_attempt_reserves_time_for_recovery() {
        let now = Instant::now();
        let deadline = now + Duration::from_secs(6);
        assert_eq!(cutoff(now, deadline, false), now + Duration::from_secs(3));
        assert_eq!(cutoff(now, deadline, true), deadline);
    }

    #[test]
    fn hung_submission_is_discarded_from_the_caller_and_only_once() {
        let mut driver = Driver::default();
        let caller = std::thread::current().id();
        let mut retired = 0;
        let (release, blocked) = mpsc::channel();
        let first = driver.run(Instant::now() + Duration::from_millis(100), false, || {
            assert_eq!(std::thread::current().id(), caller);
            retired += 1;
        }, move |_| {
            let _ = blocked.recv_timeout(Duration::from_secs(5));
            Ok(1)
        });
        assert!(first.is_err());
        let deadline = Instant::now() + Duration::from_secs(3);
        assert_eq!(driver.run(deadline, true, || retired += 1, move |until| {
            assert_eq!(until, deadline);
            Ok(2)
        }), Ok(2));
        assert_eq!(retired, 1);
        let _ = release.send(());
    }

    #[test]
    fn no_discard_before_work_or_on_success() {
        let mut driver = Driver::default();
        assert!(driver.run(Instant::now(), false, || panic!(), |_| Ok(1)).is_err());
        for _ in 0..3 {
            assert_eq!(driver.run(Instant::now() + Duration::from_secs(2), false, || panic!(), |_| Ok(2)), Ok(2));
        }
        assert_eq!(driver.workers.len(), 1);
    }
}
