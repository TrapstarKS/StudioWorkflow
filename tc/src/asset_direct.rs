//! One source belongs to one run. Late callers can never acquire the next run's broker.
use super::{Broker, CHANNEL, EXPIRED, KEPT, Kind, LIMITED, NETWORK, SLOW, Source, TIMEOUT,
    cache, held, http_code};
use kiu_mesh::fetch::{AssetBytes, AssetFailure, AssetKind, AssetRequest, AssetSource, Priority};
use std::sync::{Arc, Mutex, Weak};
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
        if requests.is_empty() {
            return Vec::new();
        }
        let closed = || vec![Err(AssetFailure::Closed); requests.len()];
        let Some(broker) = self.0.upgrade() else { return closed() };
        if !broker.check_run() {
            return closed();
        }
        if Instant::now() >= deadline {
            return vec![Err(broker.failure(TIMEOUT)); requests.len()];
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
        let results = Mutex::new(closed());
        broker.fetch_batch(&ids, super::Fetch { until: deadline, wait: false }, |indices, result| {
            let bytes: AssetBytes = result.map(Arc::from).map_err(|error| broker.failure(error));
            for &index in indices {
                let answer = match &bytes {
                    Ok(data) if !matches_request(requests[index].key.kind, data) =>
                        Err(AssetFailure::Permanent { status: 422 }),
                    _ => bytes.clone(),
                };
                held(&results)[index] = answer;
            }
        });
        if !broker.check_run() {
            return closed();
        }
        broker.schedule_renewal();
        results.into_inner().unwrap_or_else(|poisoned| poisoned.into_inner())
    }
}
