//! One permission per id. Only the validated content name survives a transfer.
use super::{Broker, Checked, DENIED, Fetch, INVALID, Kind, LIMITED, Location, NETWORK, SLOW,
    MAX_ASSETS, Source, TIMEOUT, WORKERS, budget, held, location, status};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::sync::{Condvar, Mutex};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub(super) const WIDTH: usize = 128;
/// Downloads beside the ones a picture waits for.
pub(super) const BEHIND: usize = 4;
pub(super) type Answer = Checked<(Location, Kind)>;
type Answers = BTreeMap<u64, Answer>;

pub(super) enum Row {
    Result(Answer),
    InPlace(u64),
}

/// The ids of a batch that can download, for its workers.
#[derive(Default)]
pub(super) struct Line {
    rows: Mutex<(VecDeque<(u64, Option<Row>)>, bool)>,
    changed: Condvar,
}

impl Line {
    pub(super) fn push(&self, id: u64, answer: Option<Row>) {
        held(&self.rows).0.push_back((id, answer));
        self.changed.notify_one();
    }

    /// What a picture waits for by now, then in order once `gives_way` lets it. None when no more will come.
    pub(super) fn next(&self, shown: &Mutex<BTreeSet<u64>>, gives_way: impl Fn() -> bool) -> Option<(u64, Option<Row>)> {
        let mut rows = held(&self.rows);
        loop {
            let first = {
                let shown = held(shown);
                rows.0.iter().position(|(id, _)| shown.contains(id))
            };
            if first.is_some() || !rows.0.is_empty() && !gives_way() {
                return rows.0.remove(first.unwrap_or(0));
            }
            rows = if !rows.0.is_empty() {
                // Nothing tells this batch when the picture has what it waits for from another.
                self.changed.wait_timeout(rows, Duration::from_millis(50)).unwrap_or_else(|e| e.into_inner()).0
            } else if rows.1 {
                return None;
            } else {
                self.changed.wait(rows).unwrap_or_else(|e| e.into_inner())
            };
        }
    }
}

/// Lets the workers end, also when the lookup panics.
pub(super) struct LastRow<'a>(pub(super) &'a Line);

impl Drop for LastRow<'_> {
    fn drop(&mut self) {
        held(&self.0.rows).1 = true;
        self.0.changed.notify_all();
    }
}

fn body(ids: &[u64], place: Option<u64>, expected: impl Fn(u64) -> Option<Kind>) -> Checked<Vec<u8>> {
    let requests: Vec<_> = ids.iter().enumerate().map(|(index, id)| {
        let mut item = json!({"assetId":id,"requestId":index.to_string()});
        // A texture property can name a wrapper such as a decal or shirt.
        if let Some(hint) = expected(*id).and_then(|kind| {
            Some(match kind {
                Kind::Texture | Kind::Body | Kind::Accessory | Kind::AnimationPack => return None,
                Kind::TexturePack => "TexturePack",
                Kind::Sound => "Audio",
                Kind::Mesh => "Mesh",
                Kind::Union => "SolidModel",
                Kind::Animation => "Animation",
                Kind::FontFamily => "FontFamily",
                Kind::FontFace => "FontFile",
                Kind::Shirt => "Shirt",
                Kind::Pants => "Pants",
                Kind::TShirt => "TShirt",
                Kind::Decal => "Decal",
            })
        }) {
            item["assetType"] = json!(hint);
        }
        if let Some(place) = place {
            item["placeId"] = json!(place);
        }
        item
    }).collect();
    serde_json::to_vec(&requests).map_err(|_| INVALID)
}

#[test]
fn texture_properties_do_not_force_a_wrapped_asset_to_be_an_image() {
    let bytes = body(&[1, 2], Some(9), |id| Some(if id == 1 { Kind::Texture } else { Kind::Mesh })).unwrap();
    let items: Vec<Value> = serde_json::from_slice(&bytes).unwrap();
    assert!(items[0].get("assetType").is_none());
    assert_eq!(items[1]["assetType"], "Mesh");
    assert!(items.iter().all(|item| item["placeId"] == 9));
}

fn replies(text: &str, ids: &[u64], expected: impl Fn(u64) -> Option<Kind>) -> Option<Answers> {
    if text.len() > 1024 * 1024 {
        return None;
    }
    let rows = serde_json::from_str::<Vec<Value>>(text).ok()?;
    let mut indexed = vec![None; ids.len()];
    let mut ambiguous = vec![false; ids.len()];
    for row in &rows {
        let Some(key) = row["requestId"].as_str() else { continue };
        let Ok(index) = key.parse::<usize>() else { continue };
        if index >= ids.len() || key != index.to_string() {
            continue;
        }
        if indexed[index].replace(row).is_some() {
            ambiguous[index] = true;
        }
    }
    let mut answers = Answers::new();
    for (index, &id) in ids.iter().enumerate() {
        let Some(row) = indexed[index] else { continue };
        if ambiguous[index] || row.get("assetId").is_some_and(|value| value.as_u64() != Some(id)) {
            continue;
        }
        if row.get("errors").is_none() && row.get("location").is_none() && row.get("locations").is_none() {
            continue;
        }
        // A refusal, unsafe location or type mismatch is an answer. Never reinterpret it as a miss.
        answers.insert(id, location(&row.to_string(), expected(id)));
    }
    (!answers.is_empty()).then_some(answers)
}

impl<S: Source> Broker<S> {
    fn post_once(&self, ids: &[u64], place: Option<u64>, fetch: Fetch) -> Checked<Option<Answers>> {
        let until = fetch.until;
        let request = body(ids, place, |id| self.expected(id))?;
        let _turn = self.store.network.acquire(until, fetch.wait)?;
        if let Some(error) = self.fatal() {
            return Err(error);
        }
        self.source.check(false)?;
        let timeout = budget(until)?;
        self.grants.calls.fetch_add(1, Ordering::Relaxed);
        let (code, text) = self.source.post(&request, place, timeout)?;
        self.source.check(false)?;
        budget(until)?;
        match code {
            200 => {
                self.store.network.success();
                Ok(replies(&text, ids, |id| self.expected(id)))
            }
            403 => Err(NETWORK),
            429 => {
                self.store.network.throttle(self.pace, until)?;
                Err(LIMITED)
            }
            400 | 404 | 405 | 413 | 415 | 422 | 501 => Ok(None),
            _ => Err(status(code).err().unwrap_or(INVALID)),
        }
    }

    // Missing or ambiguous positions go to the individual route. On overload only the affected
    // positions go back into the batch, with the original deadline and no permit held while idle.
    fn query(&self, ids: &[u64], place: Option<u64>, fetch: Fetch) -> Answers {
        let until = fetch.until;
        let attempts = fetch.attempts();
        let mut pending = ids.to_vec();
        let mut answers = Answers::new();
        if !fetch.wait {
            let mut deferred = held(&self.grants.deferred);
            let now = Instant::now();
            pending.retain(|id| {
                if deferred.get(id).is_some_and(|due| *due > now) {
                    answers.insert(*id, Err(LIMITED));
                    return false;
                }
                deferred.remove(id);
                true
            });
        }
        for attempt in 0..attempts {
            if pending.is_empty() || self.grants.individual.load(Ordering::Relaxed) {
                break;
            }
            let response = self.post_once(&pending, place, fetch);
            let service_limited = matches!(response, Err(LIMITED));
            let mut batch = match response {
                Ok(Some(batch)) => batch,
                Ok(None) => {
                    self.grants.individual.store(true, Ordering::Relaxed);
                    break;
                }
                Err(error) => pending.iter().map(|&id| (id, Err(error))).collect(),
            };
            let mut limited = Vec::new();
            pending.retain(|id| {
                let Some(answer) = batch.remove(id) else { return false };
                if matches!(answer, Err(LIMITED)) {
                    limited.push(*id);
                }
                if matches!(answer, Err(LIMITED | NETWORK | SLOW)) && attempt + 1 < attempts {
                    return true;
                }
                answers.insert(*id, answer);
                false
            });
            if service_limited {
                if self.store.network.cooldown() >= until.saturating_duration_since(Instant::now()) {
                    answers.extend(pending.iter().map(|&id| (id, Err(LIMITED))));
                    break;
                }
                continue;
            }
            // A rate-limited row in a successful reply must not block its siblings' bodies.
            if !limited.is_empty() {
                self.store.network.limited.fetch_add(limited.len(), Ordering::Relaxed);
                if !fetch.wait {
                    let mut deferred = held(&self.grants.deferred);
                    let due = Instant::now() + self.pace;
                    for &id in &limited {
                        if deferred.len() < MAX_ASSETS {
                            deferred.insert(id, due);
                        }
                    }
                }
            }
            if !pending.is_empty() {
                let base = if limited.is_empty() { self.pace.min(Duration::from_millis(100)) } else { self.pace };
                let delay = base * (1u32 << attempt);
                if delay >= until.saturating_duration_since(Instant::now()) {
                    answers.extend(pending.iter().map(|&id| (id, Err(TIMEOUT))));
                    break;
                }
                std::thread::sleep(delay);
            }
        }
        answers
    }

    fn batch_place(&self, fetch: Fetch) -> Checked<Option<u64>> {
        let mut result = self.vouched(fetch);
        if !self.direct || !fetch.wait {
            return result;
        }
        // Only prefetch retries here. Release the place turn and HTTP permit between tries.
        for attempt in 1..fetch.attempts() {
            let delay = match result {
                Err(LIMITED) => self.store.network.cooldown().max(self.pace),
                Err(NETWORK | super::cache::BUSY) =>
                    self.pace.min(Duration::from_millis(100)) * (1u32 << (attempt - 1)),
                _ => break,
            };
            if delay >= fetch.until.saturating_duration_since(Instant::now()) {
                break;
            }
            // Closing the broker wakes a warmup even during a long service cooldown.
            drop(self.freed.wait_timeout_while(held(&self.bytes), delay, |_| self.fatal().is_none()));
            if let Some(error) = self.fatal() {
                return Err(error);
            }
            result = self.vouched(fetch);
        }
        result
    }

    pub(super) fn permissions(&self, ids: &[u64], fetch: Fetch, mut send: impl FnMut(u64, Option<Row>) -> bool) {
        let mut answers = self.query(ids, None, fetch);
        let mut refused = Vec::new();
        for &id in ids {
            let answer = answers.remove(&id);
            if matches!(answer, Some(Err(DENIED))) {
                refused.push(id);
            } else if !send(id, answer.map(Row::Result)) {
                return;
            }
        }
        if refused.is_empty() {
            return;
        }
        let place = match self.batch_place(fetch) {
            Ok(Some(place)) => place,
            outcome => {
                for id in refused {
                    if outcome.is_ok() {
                        self.deny(id);
                    }
                    if !send(id, Some(Row::Result(Err(outcome.err().unwrap_or(DENIED))))) {
                        return;
                    }
                }
                return;
            }
        };
        self.contexts[0].fetch_add(refused.len(), Ordering::Relaxed);
        let mut context = self.query(&refused, Some(place), fetch);
        for id in refused {
            let row = match context.remove(&id) {
                Some(answer) => {
                    match answer {
                        Ok(_) => { self.contexts[1].fetch_add(1, Ordering::Relaxed); }
                        Err(DENIED) => self.deny(id),
                        Err(_) => {}
                    }
                    Row::Result(answer)
                }
                None => Row::InPlace(place),
            };
            if !send(id, Some(row)) {
                return;
            }
        }
    }

    /// Whether what nobody sees yet has all the downloads it may take from a picture that waits for its own.
    pub(super) fn gives_way(&self) -> bool {
        let flying = held(&self.flying);
        let shown = held(&self.shown);
        let seen = flying.keys().filter(|id| shown.contains(id)).count();
        seen > 0 && flying.len() - seen >= BEHIND
    }

    /// Each id owns all its original indices. Workers can start cached items while
    /// permissions are pending, then authorized items before a second place lookup.
    pub(super) fn fetch_batch(&self, ids: &[u64], files: &[bool], fetch: Fetch,
                              receive: impl Fn(&[usize], Checked<(Kind, Vec<u8>)>) -> bool + Sync) {
        let mut order = Vec::new();
        let mut positions = BTreeMap::<u64, Vec<usize>>::new();
        for (index, &id) in ids.iter().enumerate() {
            let indices = positions.entry(id).or_default();
            if indices.is_empty() {
                order.push(id);
            }
            indices.push(index);
        }
        let stopped = AtomicBool::new(false);
        for chunk in order.chunks(WIDTH) {
            if stopped.load(Ordering::Acquire) {
                return;
            }
            let error = self.fatal().or_else(|| (self.direct && Instant::now() >= fetch.until).then_some(TIMEOUT));
            if let Some(error) = error {
                for id in chunk {
                    if !receive(&positions[id], Err(error)) {
                        return;
                    }
                }
                continue;
            }
            let line = Line::default();
            let work = || {
                while !stopped.load(Ordering::Acquire) {
                    let Some((id, answer)) = line.next(&self.shown, || self.gives_way()) else { break };
                    let indices = &positions[&id];
                    let mut remaining = None;
                    let result = self.fetch_with(id, fetch, answer, &mut |kind, wrapper| {
                        // A shirt and its texture can have the same id. The texture's child
                        // needs its own grant, and that grant cannot delay the clothing file.
                        if files.is_empty() || !indices.iter().any(|&i| files[i]) {
                            return true;
                        }
                        if indices.iter().all(|&i| files[i]) {
                            return false;
                        }
                        let (whole, follow): (Vec<_>, Vec<_>) = indices.iter().copied().partition(|&i| files[i]);
                        remaining = Some(follow);
                        if !receive(&whole, Ok((kind, wrapper.to_vec()))) {
                            stopped.store(true, Ordering::Release);
                            return false;
                        }
                        true
                    });
                    if stopped.load(Ordering::Acquire) || !receive(remaining.as_deref().unwrap_or(indices), result) {
                        stopped.store(true, Ordering::Release);
                        return;
                    }
                }
            };
            std::thread::scope(|threads| {
                let last = LastRow(&line);
                for _ in 1..WORKERS.min(chunk.len()) {
                    let _ = std::thread::Builder::new().spawn_scoped(threads, &work);
                }
                let send = |id, answer| {
                    let going = !stopped.load(Ordering::Acquire);
                    if going {
                        line.push(id, answer);
                    }
                    going
                };
                let mut missing = Vec::new();
                for &id in chunk {
                    let allowed = self.refusal(id).is_none();
                    if allowed && self.direct {
                        held(&self.requested).insert(id);
                    }
                    if allowed && !self.scope.conflicts.contains(&id)
                        && !held(&self.denied).contains(&id)
                        && !held(&self.grants.ready).get(&id).is_some_and(|grant| grant.valid(self.expected(id)))
                    {
                        missing.push(id);
                    } else if !send(id, None) {
                        break;
                    }
                }
                if !stopped.load(Ordering::Acquire) && !missing.is_empty() {
                    self.permissions(&missing, fetch, send);
                }
                drop(last);
                work();
            });
        }
    }
}
