//! One set of HTTP permits and one cooldown per workspace, including cache-off runs.
//! OS locks disappear with their owners. Only the cooldown deadline goes on disk.
use super::{BUSY, Checked, Directory, IO, Mode, TIMEOUT, held, lock, regular};
use super::super::{LIMITED, WORKERS};
use std::fs::File;
use std::io::{Read, Write};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const MAX_PAUSE: Duration = Duration::from_secs(30);
static LOCAL: AtomicUsize = AtomicUsize::new(0);

pub(in super::super) struct Permit {
    slot: Option<File>,
}

impl Drop for Permit {
    fn drop(&mut self) {
        if self.slot.is_none() {
            LOCAL.fetch_sub(1, Ordering::Release);
        }
    }
}

pub(in super::super) struct Network {
    dir: Option<Arc<Directory>>,
    next: AtomicUsize,
    pause: Mutex<Instant>,
    consecutive: AtomicUsize,
    pub(in super::super) limited: AtomicUsize,
}

fn now_ms() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as u64
}

fn pending(dir: &Directory) -> Checked<Duration> {
    let path = dir.path.join("http.pause");
    if !regular(&path)? {
        return Ok(Duration::ZERO);
    }
    let mut file = dir.open(&path, Mode::Marker)?;
    let mut bytes = [0; 8];
    file.read_exact(&mut bytes).map_err(|_| IO)?;
    let remaining = Duration::from_millis(u64::from_le_bytes(bytes).saturating_sub(now_ms()));
    // A wall-clock jump must not block an entire workspace.
    Ok(if remaining > MAX_PAUSE { Duration::ZERO } else { remaining })
}

impl Network {
    pub(super) fn new(dir: Option<Arc<Directory>>) -> Self {
        Self {
            dir, next: AtomicUsize::new(std::process::id() as usize / 4),
            pause: Mutex::new(Instant::now()), limited: AtomicUsize::new(0), consecutive: AtomicUsize::new(0),
        }
    }

    #[cfg(test)]
    pub(in super::super) fn turn(&self, until: Instant) -> Checked<Permit> {
        self.acquire(until, true)
    }

    pub(in super::super) fn cooldown(&self) -> Duration {
        held(&self.pause).saturating_duration_since(Instant::now())
    }

    pub(in super::super) fn acquire(&self, until: Instant, wait: bool) -> Checked<Permit> {
        let mut index = self.next.fetch_add(1, Ordering::Relaxed);
        let mut polls = 0u64;
        loop {
            let now = Instant::now();
            if now >= until {
                return Err(TIMEOUT);
            }
            let delay = held(&self.pause).saturating_duration_since(now);
            if !delay.is_zero() {
                if !wait || delay >= until - now {
                    return Err(LIMITED);
                }
                std::thread::sleep(delay);
                continue;
            }
            let slot = index % WORKERS;
            if let Some(dir) = &self.dir {
                let path = dir.path.join(format!("http-{slot}.lock"));
                if let Some(file) = lock(dir, &path, now, Duration::ZERO)? {
                    let delay = pending(dir)?;
                    if delay.is_zero() {
                        return Ok(Permit { slot: Some(file) });
                    }
                    self.defer(delay);
                    continue;
                }
            } else if LOCAL.fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| (n < WORKERS).then_some(n + 1)).is_ok() {
                return Ok(Permit { slot: None });
            }
            index = index.wrapping_add(1);
            polls += 1;
            if !wait {
                if polls >= WORKERS as u64 {
                    return Err(BUSY);
                }
                continue;
            }
            if polls % 2 == 0 {
                let backoff = Duration::from_millis((polls * 2).min(45) + slot as u64);
                std::thread::sleep(backoff.min(until.saturating_duration_since(Instant::now())));
            }
        }
    }

    fn defer(&self, delay: Duration) {
        let mut next = held(&self.pause);
        *next = (*next).max(Instant::now() + delay);
    }

    pub(in super::super) fn success(&self) {
        self.consecutive.store(0, Ordering::Relaxed);
    }

    #[cfg(test)]
    pub(in super::super) fn streak(&self) -> usize {
        self.consecutive.load(Ordering::Relaxed)
    }

    fn backoff(&self, pace: Duration) -> Duration {
        let streak = self.consecutive.fetch_add(1, Ordering::Relaxed).min(4);
        (pace * (1u32 << streak)).min(MAX_PAUSE)
    }

    pub(in super::super) fn throttle(&self, pace: Duration, until: Instant) -> Checked<()> {
        self.limited.fetch_add(1, Ordering::Relaxed);
        let delay = {
            let mut pause = held(&self.pause);
            let now = Instant::now();
            let pace = pace.min(MAX_PAUSE);
            if *pause > now {
                // Several in-flight requests may observe the same service limit.
                *pause = (*pause).max(now + pace);
                return Ok(());
            }
            let delay = self.backoff(pace);
            *pause = now + delay;
            delay
        };
        let Some(dir) = &self.dir else { return Ok(()) };
        let _guard = lock(dir, &dir.path.join("http.lock"), until, Duration::from_millis(500))?.ok_or(BUSY)?;
        if pending(dir)? >= delay {
            return Ok(());
        }
        let tmp = dir.path.join("http.pause.tmp");
        if regular(&tmp)? {
            dir.remove(&tmp).map_err(|_| IO)?;
        }
        let mut file = dir.open(&tmp, Mode::Create)?;
        let end = now_ms().saturating_add(delay.as_millis() as u64);
        file.write_all(&end.to_le_bytes()).map_err(|_| IO)?;
        drop(file);
        dir.replace(&tmp, &dir.path.join("http.pause")).map_err(|_| IO)
    }
}

#[test]
fn concurrent_rate_limits_extend_one_pause_and_advance_only_one_step() {
    let network = Network::new(None);
    let pace = Duration::from_secs(5);
    std::thread::scope(|threads| {
        for _ in 0..8 {
            threads.spawn(|| network.throttle(pace, Instant::now() + MAX_PAUSE).unwrap());
        }
    });
    assert_eq!(network.limited.load(Ordering::Relaxed), 8);
    assert_eq!(network.streak(), 1);
    assert!(network.cooldown() <= pace);
    let next = Instant::now();
    *held(&network.pause) = next;
    network.throttle(pace, next + MAX_PAUSE).unwrap();
    assert_eq!(network.streak(), 2);
    assert!(*held(&network.pause) >= next + pace * 2);
}

#[test]
fn consecutive_service_limits_back_off_across_calls_until_success() {
    let network = Network::new(None);
    let pace = Duration::from_secs(1);
    for factor in [1, 2, 4, 8, 16, 16] {
        assert_eq!(network.backoff(pace), pace * factor);
    }
    network.success();
    assert_eq!(network.backoff(pace), pace);
}

