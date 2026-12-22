//! One source belongs to one run. Late callers can never acquire the next run's broker.
use super::{Broker, CHANNEL, EXPIRED, KEPT, Kind, LIMITED, NETWORK, SLOW, Source, TIMEOUT,
    cache, http_code};
use kiu_mesh::fetch::{AssetBytes, AssetFailure, AssetKind, AssetRequest, AssetSource, Priority};
use std::sync::{Arc, Weak};
use std::time::Instant;

struct Direct<S>(Weak<Broker<S>>);

pub(super) fn source<S: Source + 'static>(broker: &Arc<Broker<S>>) -> Arc<dyn AssetSource> {
    Arc::new(Direct(Arc::downgrade(broker)))
}

fn matches_request(kind: AssetKind, data: &[u8]) -> bool {
    match kind {
        AssetKind::Texture | AssetKind::Image => Kind::Texture.accepts(data),
        AssetKind::Pack => Kind::TexturePack.accepts(data),
        AssetKind::Mesh => Kind::Mesh.accepts(data),
        AssetKind::Csg => Kind::Union.accepts(data),
        AssetKind::Font => Kind::FontFace.accepts(data) || Kind::FontFamily.accepts(data),
        AssetKind::Sound => Kind::Sound.accepts(data),
        AssetKind::Animation => Kind::Animation.accepts(data),
        AssetKind::Other => true, // Already checked against the delivery type.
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
        let mut visible = Vec::new();
        for request in requests {
            let id = request.key.id;
            broker.register(id);
            ids.push(id);
            if request.priority == Priority::Visible {
                visible.push(id);
            }
        }
        if !visible.is_empty() {
            broker.show(&visible);
        }

        // Only the caller can invoke emit. Dropping the receiver stops late workers from
        // publishing into a closed run and bounds the number of bodies waiting in memory.
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        let producer = Arc::clone(&broker);
        let fetch = super::Fetch { until: deadline, wait: false };
        let started = std::thread::Builder::new().name("asset-results".into()).spawn(move || {
            producer.fetch_batch(&ids, fetch, |indices, result| {
                let bytes: AssetBytes = result.map(Arc::from).map_err(|error| producer.failure(error));
                tx.send((indices.to_vec(), bytes)).is_ok()
            });
        });
        if started.is_err() {
            return fail(broker.failure(NETWORK), emit);
        }

        let mut pending = vec![true; requests.len()];
        let missing = 'results: loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            let (indices, bytes) = match rx.recv_timeout(remaining) {
                Ok(row) => row,
                Err(std::sync::mpsc::RecvTimeoutError::Timeout) => break broker.failure(TIMEOUT),
                Err(_) => break broker.failure(NETWORK),
            };
            for index in indices {
                if !broker.check_run() {
                    break 'results AssetFailure::Closed;
                }
                let answer = match &bytes {
                    Ok(data) if !matches_request(requests[index].key.kind, data) =>
                        Err(AssetFailure::Permanent { status: 422 }),
                    _ => bytes.clone(),
                };
                pending[index] = false;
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
