//! The resident keeps only one verified run's content names, in memory.
use super::{Broker, Checked, DENIED, EMPTY, EXPIRED, Grant, INVALID, Kind, REDIRECT, REQUEST,
    Source, UNAVAILABLE, UNSURE, held, reason};
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

pub(super) const TTL: Duration = Duration::from_secs(30);
const RENEW_BEFORE: Duration = Duration::from_secs(10);

pub(super) struct Snapshot {
    scope: blake3::Hash,
    entries: BTreeMap<u64, Grant>,
}

pub(super) static SAVED: Mutex<Option<Snapshot>> = Mutex::new(None);

impl Grant {
    pub(super) fn valid(&self, expected: Option<Kind>) -> bool {
        self.expected == expected && self.expires > Instant::now()
    }

    pub(super) fn matches(&self, other: &Grant) -> bool {
        self.valid(other.expected) && self.delivered == other.delivered && self.content == other.content
    }

    pub(super) fn due(&self) -> bool {
        self.expires.saturating_duration_since(Instant::now()) <= RENEW_BEFORE
    }
}

impl<S: Source> Broker<S> {
    pub(super) fn restore_permissions(&self, saved: Option<Snapshot>) -> Checked<()> {
        self.source.check(false)?;
        if let Some(mut saved) = saved
            && Some(saved.scope) == self.store.permission_scope()
        {
            saved.entries.retain(|_, grant| grant.expires > Instant::now());
            self.grants.due.store(saved.entries.values().any(Grant::due), Ordering::Release);
            *held(&self.grants.ready) = saved.entries;
        }
        Ok(())
    }

    // Called only after the final account verification. Never transfer in-flight work.
    pub(super) fn save_permissions(&self, slot: &Mutex<Option<Snapshot>>) {
        let live = held(&self.fatal);
        *held(slot) = if live.is_some() {
            None
        } else {
            self.store.permission_scope().map(|scope| {
                let denied = held(&self.denied);
                let entries = held(&self.grants.ready).iter()
                    .filter(|(id, grant)| !denied.contains(*id) && grant.expires > Instant::now())
                    .map(|(&id, grant)| (id, grant.clone())).collect();
                Snapshot { scope, entries }
            })
        };
    }

    pub(super) fn schedule_renewal(self: &Arc<Self>) where S: 'static {
        if !self.grants.due.load(Ordering::Acquire) || self.grants.renewing.swap(true, Ordering::AcqRel) {
            return;
        }
        self.grants.due.store(false, Ordering::Release);
        let broker = Arc::clone(self);
        let started = std::thread::Builder::new().name("asset-permissions".into()).spawn(move || {
            broker.renew(Instant::now() + REQUEST);
            broker.grants.renewing.store(false, Ordering::Release);
        });
        if started.is_err() {
            self.grants.renewing.store(false, Ordering::Release);
        }
    }

    pub(super) fn renew(&self, until: Instant) {
        let candidates: Vec<_> = held(&self.grants.ready).iter()
            .filter(|(_, grant)| grant.due())
            .map(|(&id, grant)| (id, grant.expires)).collect();
        let ids: Vec<_> = candidates.into_iter().filter(|&(id, expires)| {
            expires > Instant::now() && self.known(id) && self.refusal(id).is_none()
                && !self.scope.conflicts.contains(&id) && !held(&self.denied).contains(&id)
        }).collect();
        for group in ids.chunks(super::batch::WIDTH) {
            if self.fatal().is_some() || Instant::now() >= until {
                break;
            }
            let keys: Vec<_> = group.iter().map(|&(id, _)| id).collect();
            let fetch = super::Fetch { until, wait: false };
            let mut replies = BTreeMap::new();
            self.permissions(&keys, fetch, |id, row| {
                if let Some(row) = row {
                    replies.insert(id, row);
                }
                true
            });
            for &(id, previous) in group {
                let answer = match replies.remove(&id) {
                    Some(super::batch::Row::Result(answer)) => answer,
                    Some(super::batch::Row::InPlace(place)) =>
                        self.granted_in_place(id, self.expected(id), place, fetch),
                    None => self.granted(id, self.expected(id), fetch),
                };
                let result = answer.and_then(|reply| self.source.check(false).map(|()| reply));
                if let Err(error) = result
                    && error != UNSURE && reason(error).is_none()
                {
                    held(&self.fatal).get_or_insert(error);
                    held(&self.grants.ready).clear();
                    return;
                }
                let mut ready = held(&self.grants.ready);
                let Some(grant) = ready.get_mut(&id) else { continue };
                if grant.expires != previous {
                    continue;
                }
                match result {
                    Ok((location, kind)) if kind == grant.delivered && location.content == grant.content => {
                        grant.expires = location.expires;
                    }
                    Ok(_) | Err(DENIED | EXPIRED | UNAVAILABLE | EMPTY | REDIRECT | INVALID) => {
                        ready.remove(&id);
                    }
                    // A temporary failure never extends the old deadline.
                    Err(_) => {}
                }
            }
        }
    }
}
