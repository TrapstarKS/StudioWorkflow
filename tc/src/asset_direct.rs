//! One source belongs to one run. Late callers can never acquire the next run's broker.
use super::{Broker, CHANNEL, EXPIRED, KEPT, Kind, LIMITED, NETWORK, SLOW, Source, TIMEOUT,
    cache, http_code};
use kiu_mesh::fetch::{AssetBytes, AssetFailure, AssetKey, AssetKind, AssetRequest, AssetSource, Priority};
use crate::play::pace;
use std::sync::{Arc, Weak};
use std::time::Instant;

struct Direct<S>(Weak<Broker<S>>);

pub(super) fn source<S: Source + 'static>(broker: &Arc<Broker<S>>) -> Arc<dyn AssetSource> {
    Arc::new(Direct(Arc::downgrade(broker)))
}

// Bodies are checked on receipt and on cache reads. File signatures alone cannot
// distinguish an animation, a union and a wearable in binary model format.
fn matches_request(kind: AssetKind, delivered: Kind) -> bool {
    match kind {
        AssetKind::Texture | AssetKind::Image => delivered == Kind::Texture,
        AssetKind::Pack => delivered == Kind::TexturePack,
        AssetKind::Mesh => delivered == Kind::Mesh,
        AssetKind::Csg => delivered == Kind::Union,
        AssetKind::Font => matches!(delivered, Kind::FontFace | Kind::FontFamily),
        AssetKind::Sound => delivered == Kind::Sound,
        AssetKind::Animation => delivered == Kind::Animation,
        // PreloadAsync may request an id before the caller knows its type.
        AssetKind::Other => true,
    }
}

impl<S: Source> Broker<S> {
    fn check_run(&self) -> bool {
        if self.fatal().is_some() {
            return false;
        }
        if let Err(error) = self.source.current() {
            self.close(error);
            return false;
        }
        self.fatal().is_none()
    }

    fn failure(&self, error: &'static str) -> AssetFailure {
        match error {
            CHANNEL => AssetFailure::Closed,
            LIMITED => AssetFailure::Temporary {
                status: 429, retry_after: Some(self.store.network.cooldown().max(self.pace)),
            },
            SLOW | TIMEOUT => AssetFailure::Temporary { status: 408, retry_after: None },
            NETWORK | cache::BUSY | KEPT | EXPIRED => AssetFailure::Temporary {
                status: http_code(error), retry_after: None,
            },
            _ => AssetFailure::Permanent { status: http_code(error) },
        }
    }
}

impl<S: Source + 'static> AssetSource for Direct<S> {
    fn fetch(&self, request: AssetRequest, deadline: Instant) -> AssetBytes {
        self.fetch_batch(&[request], deadline).pop().unwrap_or(Err(AssetFailure::Closed))
    }

    fn fetch_batch(&self, requests: &[AssetRequest], deadline: Instant) -> Vec<AssetBytes> {
        let mut results = vec![Err(AssetFailure::Closed); requests.len()];
        self.fetch_batch_each(requests, deadline, &mut |index, result| {
            results[index] = result;
            true
        });
        if !self.0.upgrade().is_some_and(|broker| broker.check_run()) {
            results.fill(Err(AssetFailure::Closed));
        }
        results
    }

    fn hurry(&self, key: AssetKey) {
        if let Some(broker) = self.0.upgrade() {
            broker.show(&[key.id]);
        }
    }

    fn fetch_batch_each(&self, requests: &[AssetRequest], deadline: Instant,
                        emit: &mut dyn FnMut(usize, AssetBytes) -> bool) {
        if requests.is_empty() {
            return;
        }
        let fail = |error, emit: &mut dyn FnMut(usize, AssetBytes) -> bool| {
            for index in 0..requests.len() {
                if !emit(index, Err(error)) {
                    break;
                }
            }
        };
        let Some(broker) = self.0.upgrade().filter(|broker| broker.check_run()) else {
            return fail(AssetFailure::Closed, emit);
        };
        if Instant::now() >= deadline {
            return fail(broker.failure(TIMEOUT), emit);
        }

        let mut ids = Vec::with_capacity(requests.len());
        let mut files = Vec::with_capacity(requests.len());
        let mut visible = Vec::new();
        let mut awaited = Vec::new();
        for request in requests {
            let id = request.key.id;
            broker.register(id);
            ids.push(id);
            files.push(request.key.kind == AssetKind::Other);
            if request.priority == Priority::Visible {
                visible.push(id);
                if request.key.kind == AssetKind::Other {
                    awaited.push(id);
                }
            }
        }
        if !visible.is_empty() {
            broker.show(&visible);
        }

        let mut awaited = pace::Asked::new(awaited, deadline);
        // Only the caller can invoke emit. Dropping the receiver stops late workers from
        // publishing into a closed run and bounds the number of bodies waiting in memory.
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        let producer = Arc::clone(&broker);
        let fetch = super::Fetch { until: deadline, wait: false };
        let started = std::thread::Builder::new().name("asset-results".into()).spawn(move || {
            producer.fetch_batch(&ids, &files, fetch, |indices, result| {
                let answer = result.map(|(kind, data)| (kind, Arc::<[u8]>::from(data)))
                    .map_err(|error| producer.failure(error));
                tx.send((indices.to_vec(), answer)).is_ok()
            });
        });
        if started.is_err() {
            return fail(broker.failure(NETWORK), emit);
        }

        let mut pending = vec![true; requests.len()];
        let missing = 'results: loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            let (indices, result) = match rx.recv_timeout(remaining) {
                Ok(row) => row,
                Err(std::sync::mpsc::RecvTimeoutError::Timeout) => break broker.failure(TIMEOUT),
                Err(_) => break broker.failure(NETWORK),
            };
            for index in indices {
                if !broker.check_run() {
                    break 'results AssetFailure::Closed;
                }
                let answer = match &result {
                    Ok((kind, data)) if matches_request(requests[index].key.kind, *kind) => Ok(Arc::clone(data)),
                    Ok(_) => Err(AssetFailure::Permanent { status: 422 }),
                    Err(error) => Err(*error),
                };
                pending[index] = false;
                awaited.answered(requests[index].key.id, matches!(answer, Err(AssetFailure::Temporary { .. })));
                if !emit(index, answer) {
                    return;
                }
            }
        };
        drop(rx);
        let active = broker.check_run();
        let missing = if active { missing } else { AssetFailure::Closed };
        for (index, waiting) in pending.into_iter().enumerate() {
            if waiting && !emit(index, Err(missing)) {
                return;
            }
        }
        if active {
            broker.schedule_renewal();
        }
    }
}
