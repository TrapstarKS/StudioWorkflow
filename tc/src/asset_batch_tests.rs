use super::*;
use super::batch::{BEHIND, LastRow, Line};
use kiu_mesh::fetch::{AssetFailure, AssetKey, AssetKind, AssetRequest, Priority};
use std::fs;
use std::path::PathBuf;

type Reply = fn(&[Value], usize) -> (u16, Value);

struct Server {
    reply: Reply,
    posts: Mutex<Vec<Vec<u64>>>,
    singles: Mutex<Vec<u64>>,
    places: Mutex<Vec<Option<u64>>>,
    bodies: AtomicUsize,
    files: BTreeMap<u64, (u64, Vec<u8>)>,
    first_body: Option<Mutex<std::sync::mpsc::Receiver<()>>>,
    account: u64,
    current: Arc<std::sync::atomic::AtomicU64>,
    switch_during_post: bool,
    place: Option<u64>,
    context_errors: Mutex<Vec<&'static str>>,
    require_place: bool,
}

fn ok(item: &Value) -> Value {
    let id = item["assetId"].as_u64().unwrap();
    json!({"requestId":item["requestId"], "assetTypeId":3, "location":format!("https://test.rbxcdn.com/{id:032x}")})
}

fn error(item: &Value, code: u16) -> Value {
    json!({"requestId":item["requestId"],"errors":[{"code":code,"message":"private diagnostic"}]})
}

fn success(items: &[Value], _: usize) -> (u16, Value) {
    (200, Value::Array(items.iter().rev().map(ok).collect()))
}

fn sound(id: u64) -> Vec<u8> {
    format!("OggS synthetic audio {id}").into_bytes()
}

impl Source for Server {
    const BATCH: bool = true;

    fn check(&self, _: bool) -> Checked<()> {
        (self.current.load(Ordering::SeqCst) == self.account).then_some(()).ok_or(CHANGED)
    }

    fn post(&self, body: &[u8], place: Option<u64>, timeout: Duration) -> Checked<(u16, String)> {
        self.check(false)?;
        assert!(!timeout.is_zero() && timeout <= REQUEST);
        let items: Vec<Value> = serde_json::from_slice(body).unwrap();
        assert!((1..=128).contains(&items.len()));
        let ids: Vec<_> = items.iter().enumerate().map(|(index, item)| {
            assert_eq!(item["requestId"], index.to_string());
            assert_eq!(item["placeId"].as_u64(), place);
            if !item["placeId"].is_null() {
                assert_eq!(item["placeId"].as_u64(), self.place);
            }
            item["assetId"].as_u64().unwrap()
        }).collect();
        assert_eq!(ids.iter().collect::<BTreeSet<_>>().len(), ids.len());
        let number = {
            let mut calls = held(&self.posts);
            calls.push(ids);
            calls.len()
        };
        let (code, response) = (self.reply)(&items, number);
        if self.switch_during_post {
            self.current.store(self.account + 1, Ordering::SeqCst);
        }
        Ok((code, response.to_string()))
    }

    fn context(&self, place: u64, _: Duration) -> Checked<Option<u64>> {
        if let Some(error) = held(&self.context_errors).pop() {
            return Err(error);
        }
        Ok((self.place == Some(place)).then_some(42))
    }

    fn grant(&self, id: u64, timeout: Duration, place: Option<u64>, _: &Arc<cache::Permit>) -> Checked<String> {
        self.check(false)?;
        assert!(!timeout.is_zero() && timeout <= REQUEST);
        held(&self.singles).push(id);
        held(&self.places).push(place);
        if self.require_place && place.is_none() {
            return Err(DENIED);
        }
        let mut answer = ok(&json!({"assetId":id}));
        if let Some((kind, _)) = self.files.get(&id) {
            answer["assetTypeId"] = json!(kind);
        }
        Ok(answer.to_string())
    }

    fn content(&self, location: &Location, _: usize, _: Instant) -> Checked<Vec<u8>> {
        self.check(false)?;
        self.bodies.fetch_add(1, Ordering::SeqCst);
        let id = u64::from_str_radix(&location.content, 16).unwrap();
        if matches!(id, 1 | LATE) && let Some(gate) = &self.first_body {
            held(gate).recv_timeout(Duration::from_secs(5)).map_err(|_| SLOW)?;
        }
        Ok(self.files.get(&id).map_or_else(|| sound(id), |(_, bytes)| bytes.clone()))
    }
}

// The process keeps one list of the files that scripts wait for, by asset id. Another test that ends with the same
// id would let the clock of this one go.
const LATE: u64 = 900_001;

struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        let root = crate::scratch().unwrap();
        #[cfg(unix)]
        let root = root.canonicalize().unwrap();
        fs::create_dir(root.join(".studio-workflow")).unwrap();
        Self(root)
    }

    fn open(&self, account: u64, place: Option<u64>, reply: Reply) -> Broker<Server> {
        let source = Server {
            reply, posts: Mutex::default(), singles: Mutex::default(), bodies: AtomicUsize::new(0),
            account, current: Arc::new(std::sync::atomic::AtomicU64::new(account)), places: Mutex::default(),
            switch_during_post: false, place, first_body: None, files: BTreeMap::new(),
            context_errors: Mutex::default(), require_place: false,
        };
        let store = cache::Cache::new(&self.0.join("example.rbxl"), account, place).unwrap();
        let scope = Scope { assets: (1..=129).map(|id| (id, Kind::Sound)).collect(), ..Scope::default() };
        let mut broker = Broker::new(source, store, scope, None);
        broker.place = place;
        broker.pace = Duration::from_millis(1);
        broker
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        // A late `asset-results` thread still holds the broker, and Windows keeps an open folder. A leak never lets go.
        let limit = Instant::now() + Duration::from_secs(10);
        while let Err(error) = fs::remove_dir_all(&self.0) {
            assert!(Instant::now() < limit, "{error}");
            std::thread::sleep(Duration::from_millis(5));
        }
    }
}

fn fetch(broker: &Broker<Server>, ids: &[u64], until: Instant) -> Vec<Checked<Vec<u8>>> {
    let results = Mutex::new(vec![None; ids.len()]);
    broker.fetch_batch(ids, &[], Fetch { until, wait: !broker.direct }, |positions, result| {
        let result = result.map(|(_, bytes)| bytes);
        let mut rows = held(&results);
        for &index in positions {
            assert!(rows[index].replace(result.clone()).is_none());
        }
        true
    });
    results.into_inner().unwrap().into_iter().map(Option::unwrap).collect()
}

fn soon() -> Instant {
    Instant::now() + Duration::from_secs(60)
}

fn request(id: u64) -> AssetRequest {
    AssetRequest { key: AssetKey { id, kind: AssetKind::Sound }, priority: Priority::Visible }
}

#[test]
fn untyped_preloads_accept_validated_files_only() {
    let home = Folder::new();
    let mut broker = home.open(7, None, success);
    broker.direct = true;
    broker.grants.individual.store(true, Ordering::Relaxed);
    broker.scope.assets.insert(1, Kind::Texture);
    let mut png = std::io::Cursor::new(Vec::new());
    image::RgbaImage::new(1, 1).write_to(&mut png, image::ImageFormat::Png).unwrap();
    let png = png.into_inner();
    broker.source.files.insert(1, (1, png.clone()));
    broker.source.files.insert(3, (10, sound(3)));
    broker.source.files.insert(4, (3, png.clone()));
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    let requests = [1, 2, 3, 4].map(|id| {
        let mut raw = request(id);
        raw.key.kind = AssetKind::Other;
        raw
    });
    let rows = source.fetch_batch(&requests, soon());
    assert_eq!(rows[0].as_deref().unwrap(), png.as_slice());
    assert_eq!(rows[1].as_deref().unwrap(), sound(2).as_slice());
    for row in &rows[2..] {
        assert_eq!(row, &Err(AssetFailure::Permanent { status: 422 }));
    }
    assert_eq!(source.fetch(request(1), soon()), Err(AssetFailure::Permanent { status: 422 }));
}

#[test]
fn runtime_avatar_packs_get_a_grant_and_never_substitute_for_a_clip() {
    let home = Folder::new();
    let mut broker = home.open(7, None, |items, _| {
        (200, Value::Array(items.iter().map(|item| {
            let mut answer = ok(item);
            answer["assetTypeId"] = json!(53);
            answer
        }).collect()))
    });
    let pack = br#"<roblox version="4"><Item class="Folder" referent="RBX0"><Properties/>
        <Item class="Animation" referent="RBX1"><Properties/></Item></Item></roblox>"#;
    let script = std::str::from_utf8(pack).unwrap().replace("</Item></Item>",
        r#"</Item><Item class="Script" referent="RBX2"><Properties/></Item></Item>"#);
    broker.direct = true;
    broker.source.files.insert(200, (53, pack.to_vec()));
    broker.source.files.insert(201, (53, script.into_bytes()));
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    let mut file = request(200);
    file.key.kind = AssetKind::Other;
    let mut clip = file;
    clip.key.kind = AssetKind::Animation;
    let mut invalid = file;
    invalid.key.id = 201;
    let rows = source.fetch_batch(&[file, clip, invalid], soon());
    assert_eq!(rows[0].as_deref().unwrap(), pack.as_slice());
    assert_eq!(rows[1], Err(AssetFailure::Permanent { status: 422 }));
    assert_eq!(rows[2], Err(AssetFailure::Permanent { status: 422 }));
    assert_eq!(*held(&broker.source.posts), [vec![200, 201]]);
    assert_eq!(broker.source.bodies.load(Ordering::Relaxed), 2);
}

#[test]
fn an_avatar_file_arrives_before_its_separately_authorized_texture() {
    fn shirts(items: &[Value], _: usize) -> (u16, Value) {
        (200, Value::Array(items.iter().map(|item| {
            let mut row = ok(item);
            row["assetTypeId"] = json!(11);
            row
        }).collect()))
    }
    let xml = br#"<roblox version="4"><Item class="Shirt" referent="RBX0"><Properties><Content name="ShirtTemplate"><url>rbxassetid://2</url></Content></Properties></Item></roblox>"#;
    let mut png = std::io::Cursor::new(Vec::new());
    image::RgbaImage::new(1, 1).write_to(&mut png, image::ImageFormat::Png).unwrap();
    let png = png.into_inner();
    let mut shirt = request(1);
    shirt.key.kind = AssetKind::Other;
    let mut texture = request(1);
    texture.key.kind = AssetKind::Texture;
    for denied in [false, true] {
        let home = Folder::new();
        let mut broker = home.open(7, None, shirts);
        broker.direct = true;
        broker.scope.assets.insert(1, Kind::Texture);
        broker.source.files.insert(1, (11, xml.to_vec()));
        broker.source.files.insert(2, (1, png.clone()));
        broker.source.require_place = denied;
        let broker = Arc::new(broker);
        let source = direct::source(&broker);
        let mut seen = Vec::new();
        source.fetch_batch_each(&[texture, shirt, shirt], soon(), &mut |index, result| {
            seen.push(index);
            match index {
                0 if denied => assert_eq!(result, Err(AssetFailure::Permanent { status: 403 })),
                0 => assert_eq!(&*result.unwrap(), png.as_slice()),
                _ => assert_eq!(&*result.unwrap(), xml.as_slice()),
            }
            true
        });
        assert_eq!(seen, [1, 2, 0]);
        assert_eq!(*held(&broker.source.posts), [vec![1]]);
        assert_eq!(*held(&broker.source.singles), [2]);
        assert_eq!(&*source.fetch(shirt, soon()).unwrap(), xml.as_slice());
        assert_eq!(*held(&broker.source.singles), [2]);
    }
}

#[test]
fn two_authenticated_plays_validate_separately_after_ambient_access_is_disabled() {
    let home = Folder::new();
    let saved = Mutex::new(None);
    let mut validations = 0;
    for expected_posts in [1, 0] {
        let (mut broker, unindexed) = sign_in(7, |id| Some(id.to_string()), || panic!("unexpected fallback"), |_| {
            validations += 1;
            Ok((7, home.open(7, Some(9), success)))
        }, || panic!("unexpected reuse")).unwrap();
        assert!(!unindexed);
        assert_eq!(kiu_mesh::account_cache(), Some(0));
        broker.direct = true;
        broker.restore_permissions(held(&saved).take()).unwrap();
        let broker = Arc::new(broker);
        let source = direct::source(&broker);
        assert_eq!(&**source.fetch(request(2), soon()).as_ref().unwrap(), sound(2).as_slice());
        assert_eq!(held(&broker.source.posts).len(), expected_posts);
        broker.confirm().unwrap();
        broker.save_permissions(&saved);
        broker.close(CHANNEL);
        assert_eq!(source.fetch(request(2), soon()), Err(AssetFailure::Closed));
    }
    assert_eq!(validations, 2);
    assert_eq!(sign_in(7, |_| None, || Some(8.to_string()), |_| Ok((8, ())), || panic!()), Err(CHANGED));
}

#[test]
fn an_unindexed_session_requires_new_online_confirmation_for_every_play() {
    let (first, unindexed) = sign_in(7, |_| None, || Some(7.to_string()), |_| Ok((7, 42)), || panic!()).unwrap();
    assert!(unindexed);
    let again = |answer: Checked<u64>| sign_in(7, |_| None, || None, |_| panic!(), || Ok((answer?, first)));
    assert_eq!(again(Ok(7)), Ok((42, true)));
    assert_eq!(again(Ok(8)), Err(CHANGED));
    assert_eq!(again(Err(REVOKED)), Err(REVOKED));
    assert_eq!(again(Err(UNVERIFIED)), Err(UNVERIFIED));
    assert_eq!(sign_in::<()>(7, |_| Some(7.to_string()), || None, |_| Err(EXPIRED), || panic!()), Err(EXPIRED));
}

#[test]
fn a_slow_body_cannot_hold_ready_indices_or_their_negatives() {
    let home = Folder::new();
    let (release, gate) = std::sync::mpsc::channel();
    let mut broker = home.open(7, None, |items, _| {
        (200, json!([error(&items[2], 403), ok(&items[1]), ok(&items[0])]))
    });
    broker.direct = true;
    broker.store = broker.store.with(cache::Policy::Off);
    broker.source.first_body = Some(Mutex::new(gate));
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    let mut wrong = request(2);
    wrong.key.kind = AssetKind::Mesh;
    let requests = [request(1), request(2), request(2), wrong, request(3)];
    let mut events = Vec::new();
    let mut rows = vec![None; requests.len()];
    let caller = std::thread::current().id();
    source.fetch_batch_each(&requests, soon(), &mut |index, result| {
        assert_eq!(std::thread::current().id(), caller);
        assert!(rows[index].replace(result).is_none());
        events.push(index);
        if events.len() == 4 {
            let mut report = json!({});
            broker.access(true).report(&mut report);
            assert_eq!(report["asset_report"]["pending"], 1);
            assert_eq!(report["asset_access"]["total"], 2);
            release.send(()).unwrap();
        }
        true
    });
    assert_eq!(events.last(), Some(&0));
    assert_eq!(broker.access(true).pending, 0);
    let rows: Vec<_> = rows.into_iter().map(Option::unwrap).collect();
    assert_eq!(&**rows[0].as_ref().unwrap(), sound(1).as_slice());
    assert!(Arc::ptr_eq(rows[1].as_ref().unwrap(), rows[2].as_ref().unwrap()));
    assert_eq!(rows[3], Err(AssetFailure::Permanent { status: 422 }));
    assert_eq!(rows[4], Err(AssetFailure::Permanent { status: 403 }));
}

#[test]
fn streaming_stops_at_cancellation_and_rechecks_the_account_between_indices() {
    for cancel in [true, false] {
        let home = Folder::new();
        let mut broker = home.open(7, None, success);
        broker.direct = true;
        let broker = Arc::new(broker);
        let source = direct::source(&broker);
        let mut seen = Vec::new();
        source.fetch_batch_each(&[request(1), request(1)], soon(), &mut |index, answer| {
            seen.push(index);
            if index == 0 {
                assert!(answer.is_ok());
                broker.source.current.store(8, Ordering::SeqCst);
            } else {
                assert_eq!(answer, Err(AssetFailure::Closed));
            }
            !cancel
        });
        assert_eq!(seen, if cancel { vec![0] } else { vec![0, 1] });
    }
}

#[test]
fn expired_batches_return_temporary_results_without_starting_downloads() {
    let home = Folder::new();
    let broker = Arc::new(home.open(7, None, success));
    let source = direct::source(&broker);
    let mut seen = Vec::new();
    source.fetch_batch_each(&[request(1), request(2)], Instant::now(), &mut |index, answer| {
        assert_eq!(answer, Err(AssetFailure::Temporary { status: 408, retry_after: None }));
        seen.push(index);
        true
    });
    assert_eq!(seen, [0, 1]);
    assert!(held(&broker.source.posts).is_empty());
}

#[test]
fn direct_delivery_shares_one_body_and_rejects_late_callbacks_after_close() {
    let home = Folder::new();
    let mut broker = home.open(7, Some(9), success);
    broker.direct = true;
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    let mut wrong = request(2);
    wrong.key.kind = AssetKind::Mesh;
    let rows = source.fetch_batch(&[request(2), request(200), request(2), wrong], soon());
    assert_eq!(&**rows[0].as_ref().unwrap(), sound(2).as_slice());
    assert_eq!(&**rows[1].as_ref().unwrap(), sound(200).as_slice());
    assert!(Arc::ptr_eq(rows[0].as_ref().unwrap(), rows[2].as_ref().unwrap()));
    assert_eq!(rows[3], Err(AssetFailure::Permanent { status: 422 }));
    assert_eq!(broker.access(true).runtime, 1);
    assert_eq!(*held(&broker.source.posts), [vec![2, 200]]);
    broker.close(CHANNEL);
    assert_eq!(source.fetch(request(2), soon()), Err(AssetFailure::Closed));
    drop(broker);
    let next = Arc::new(home.open(8, Some(9), refused));
    assert_eq!(source.fetch(request(2), soon()), Err(AssetFailure::Closed));
    assert!(held(&next.source.posts).is_empty());
    assert_eq!(direct::source(&next).fetch(request(2), soon()), Err(AssetFailure::Permanent { status: 403 }));
    assert_eq!(next.access(true).read, 0);
}

#[test]
fn direct_delivery_returns_temporary_errors_to_the_scheduler_without_sleeping() {
    let home = Folder::new();
    let mut broker = home.open(7, None, |items, _| {
        (200, json!([error(&items[0], 408), error(&items[1], 503), error(&items[2], 429), ok(&items[3])]))
    });
    broker.direct = true;
    broker.pace = Duration::from_secs(5);
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    let timeout = Err(AssetFailure::Temporary { status: 408, retry_after: None });
    assert_eq!(source.fetch(request(1), Instant::now()), timeout);
    assert!(held(&broker.source.posts).is_empty());
    let results = source.fetch_batch(&[request(1), request(2), request(3), request(4)], soon());
    assert_eq!(results[0], timeout);
    assert_eq!(results[1], Err(AssetFailure::Temporary { status: 503, retry_after: None }));
    assert_eq!(results[2], Err(AssetFailure::Temporary { status: 429, retry_after: Some(broker.pace) }));
    assert_eq!(&**results[3].as_ref().unwrap(), sound(4).as_slice());
    assert_eq!(source.fetch(request(3), soon()), results[2]);
    assert_eq!(held(&broker.source.posts).len(), 1);
    assert_eq!(broker.store.network.limited.load(Ordering::Relaxed), 1);
}

#[test]
fn only_successful_grants_reset_the_service_limit_streak() {
    let root = Folder::new();
    let broker = root.open(7, Some(9), success);
    let network = &broker.store.network;
    let attempt = Fetch { until: soon(), wait: false };
    network.throttle(Duration::ZERO, soon()).unwrap();
    assert_eq!(broker.vouched(attempt), Ok(Some(9)));
    broker.reverify(attempt).unwrap();
    broker.retry(attempt, |_| Ok(())).unwrap();
    assert_eq!(network.streak(), 1);
    broker.ask(1, Some(Kind::Sound), None, attempt).unwrap();
    assert_eq!(network.streak(), 0);
    network.throttle(Duration::ZERO, soon()).unwrap();
    assert_eq!(fetch(&broker, &[1], soon()), [Ok(sound(1))]);
    assert_eq!(network.streak(), 0);
}

#[test]
fn later_rows_and_new_priorities_can_pass_a_previously_scanned_prefix() {
    let line = Line::default();
    let shown = Mutex::new(BTreeSet::from([9, 10, 11]));
    let next = || line.next(&shown, || false).map(|(id, _)| id);
    for id in [1, 2, 3, 4] {
        line.push(id, None);
    }
    assert_eq!(next(), Some(1));
    for id in [9, 8, 10] {
        line.push(id, None);
    }
    assert_eq!([next(), next(), next()], [Some(9), Some(10), Some(2)]);
    held(&shown).insert(4);
    line.push(11, None);
    drop(LastRow(&line));
    assert_eq!([next(), next(), next(), next(), next()], [Some(4), Some(11), Some(3), Some(8), None]);
}

#[test]
fn an_asset_that_becomes_visible_passes_the_others_of_its_batch() {
    let home = Folder::new();
    let mut broker = home.open(7, None, success);
    broker.direct = true;
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    let line = Line::default();
    for id in 1..=5 {
        broker.register(id);
        line.push(id, None);
    }
    let next = || line.next(&broker.shown, || broker.gives_way()).map(|(id, _)| id);
    assert_eq!(next(), Some(1));
    source.hurry(request(4).key);
    assert_eq!([next(), next()], [Some(4), Some(2)]);
    drop(LastRow(&line));
    assert_eq!([next(), next(), next()], [Some(3), Some(5), None]);
}

#[test]
fn what_nobody_sees_leaves_the_downloads_to_a_picture_that_waits() {
    let home = Folder::new();
    let broker = home.open(7, None, success);
    let flight = |id| Flight::new(&broker.flying, id);
    let unseen: Vec<_> = (1..=BEHIND as u64).map(flight).collect();
    assert!(!broker.gives_way(), "no picture waits");
    broker.show(&[50]);
    let seen = flight(50);
    assert!(broker.gives_way());
    let line = Line::default();
    line.push(60, None);
    std::thread::scope(|threads| {
        let taken = threads.spawn(|| line.next(&broker.shown, || broker.gives_way()).map(|(id, _)| id));
        std::thread::sleep(Duration::from_millis(120));
        assert!(!taken.is_finished());
        drop(seen);
        assert_eq!(taken.join().unwrap(), Some(60));
    });
    let _seen = flight(50);
    drop(unseen);
    assert!(!broker.gives_way(), "a few go beside it");
}

#[test]
fn a_service_wide_rate_limit_defers_other_ids_without_prolonging_the_pause() {
    let home = Folder::new();
    let mut broker = home.open(7, None, |_, _| (429, Value::Null));
    broker.direct = true;
    broker.pace = Duration::from_secs(5);
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    for id in [1, 2] {
        assert_eq!(source.fetch(request(id), soon()),
                   Err(AssetFailure::Temporary { status: 429, retry_after: Some(broker.pace) }));
    }
    assert_eq!(held(&broker.source.posts).len(), 1);
    assert_eq!(broker.store.network.limited.load(Ordering::Relaxed), 1);
}

#[test]
fn a_play_waits_for_an_http_slot_instead_of_losing_the_asset() {
    let root = Folder::new();
    let mut broker = root.open(7, None, success);
    broker.direct = true;
    let broker = Arc::new(broker);
    let source = direct::source(&broker);
    let taken: Vec<_> = (0..WORKERS).map(|_| broker.store.network.turn(soon()).unwrap()).collect();
    std::thread::scope(|threads| {
        let waiter = threads.spawn(|| source.fetch_batch(&[request(1), request(2)], soon()));
        std::thread::sleep(Duration::from_millis(150));
        assert!(!waiter.is_finished(), "a taken slot must not fail the request");
        drop(taken);
        for (id, result) in [1, 2].into_iter().zip(waiter.join().unwrap()) {
            assert_eq!(&*result.unwrap(), sound(id).as_slice());
        }
    });
}

#[test]
fn direct_delivery_invalidates_the_source_on_logout_or_account_change() {
    for logout in [true, false] {
        let home = Folder::new();
        let mut broker = home.open(7, None, success);
        broker.direct = true;
        broker.source.switch_during_post = !logout;
        let broker = Arc::new(broker);
        let source = direct::source(&broker);
        if logout {
            assert!(source.fetch(request(1), soon()).is_ok());
            broker.source.current.store(0, Ordering::SeqCst);
        }
        assert_eq!(source.fetch(request(1), soon()), Err(AssetFailure::Closed));
        assert_eq!(broker.fatal(), Some(CHANGED));
        assert!(held(&broker.grants.ready).is_empty());
        broker.source.current.store(7, Ordering::SeqCst);
        assert_eq!(source.fetch(request(1), soon()), Err(AssetFailure::Closed));
        assert_eq!(held(&broker.source.posts).len(), 1);
    }
}

#[test]
fn mixed_grants_keep_first_request_order_and_share_each_cached_or_new_body() {
    let home = Folder::new();
    let broker = home.open(7, None, success);
    assert_eq!(fetch(&broker, &[2, 4], soon()), [Ok(sound(2)), Ok(sound(4))]);
    let ids = [4, 3, 2, 4, 1, 3, 4];
    assert_eq!(fetch(&broker, &ids, soon()), ids.iter().map(|&id| Ok(sound(id))).collect::<Vec<_>>());
    assert_eq!(*held(&broker.source.posts), [vec![2, 4], vec![3, 1]]);
    assert!(held(&broker.source.singles).is_empty());
    assert_eq!(broker.source.bodies.load(Ordering::Relaxed), 4);
    assert_eq!(broker.access(true).grants, [2, 2, 0]);
}

#[test]
fn split_at_128_correlate_reversed_answers_and_share_duplicate_ids() {
    let root = Folder::new();
    let broker = root.open(1, None, success);
    let ids: Vec<_> = (1..=129).chain([128, 3, 129]).collect();
    assert_eq!(fetch(&broker, &ids, soon()), ids.iter().map(|&id| Ok(sound(id))).collect::<Vec<_>>());
    assert_eq!(*held(&broker.source.posts), vec![(1..=128).collect::<Vec<_>>(), vec![129]]);
    assert!(held(&broker.source.singles).is_empty());
    assert_eq!(broker.source.bodies.load(Ordering::SeqCst), 129);
    assert_eq!(broker.access(true).grants[0], 2);
}

#[test]
fn partial_errors_do_not_poison_success_or_become_fallbacks() {
    let root = Folder::new();
    let broker = root.open(1, None, |items, _| {
        let mut unsafe_row = ok(&items[3]);
        unsafe_row["location"] = json!("https://example.invalid/other");
        (200, json!([error(&items[1], 403), ok(&items[0]), error(&items[2], 404), unsafe_row,
            ok(&items[4]), ok(&items[4]), {"requestId":"20"}]))
    });
    assert_eq!(fetch(&broker, &[1, 2, 3, 4, 5, 6], soon()),
        [Ok(sound(1)), Err(DENIED), Err(UNAVAILABLE), Err(INVALID), Ok(sound(5)), Ok(sound(6))]);
    let mut singles = held(&broker.source.singles).clone();
    singles.sort_unstable();
    assert_eq!(singles, [5, 6]);
    let mut report = json!({});
    broker.access(true).report(&mut report);
    assert_eq!(report["asset_access"]["failed"], 3);
    assert!(!report.to_string().contains("private diagnostic"));
}

#[test]
fn schema_refusal_stops_batching_for_the_run_but_keeps_individual_authorization() {
    let root = Folder::new();
    let broker = root.open(7, None, |_, _| (415, Value::Null));
    assert_eq!(fetch(&broker, &[1], soon()), [Ok(sound(1))]);
    assert_eq!(fetch(&broker, &[2], soon()), [Ok(sound(2))]);
    assert_eq!(held(&broker.source.posts).len(), 1);
    assert_eq!(*held(&broker.source.singles), [1, 2]);
}

#[test]
fn live_warmup_waits_for_service_limits_and_retries_the_missing_items() {
    let root = Folder::new();
    let mut broker = root.open(7, None, |items, call| match call {
        1 => (429, Value::Null),
        2 => (200, json!([ok(&items[0]), error(&items[1], 429)])),
        _ => success(items, call),
    });
    broker.direct = true;
    broker.rest = Rest::All;
    broker.scope.assets.retain(|id, _| *id <= 2);
    broker.warm(Duration::from_secs(10));
    let posts = held(&broker.source.posts);
    assert_eq!(posts.len(), 3);
    assert_eq!(posts[0], posts[1]);
    assert_eq!(posts[2], [posts[1][1]]);
    assert_eq!(broker.access(true).failed, 0);
    assert_eq!(broker.source.bodies.load(Ordering::Relaxed), 2);
}

#[test]
fn warmup_retries_the_place_check_without_resending_the_initial_batch() {
    let root = Folder::new();
    let mut broker = root.open(7, Some(9), |items, call| {
        if items[0]["placeId"].is_null() {
            (200, Value::Array(items.iter().map(|item| error(item, 403)).collect()))
        } else {
            success(items, call)
        }
    });
    broker.direct = true;
    broker.rest = Rest::All;
    broker.scope.assets.retain(|id, _| *id <= 2);
    *held(&broker.source.context_errors) = vec![SLOW, UNSURE, LIMITED];
    broker.warm(Duration::from_secs(10));
    assert_eq!(broker.access(true).failed, 0);
    assert_eq!(broker.access(true).contexts, [2, 2]);
    assert_eq!(held(&broker.source.posts).len(), 2);
    assert_eq!(broker.source.bodies.load(Ordering::Relaxed), 2);
}

#[test]
fn a_batch_level_forbidden_response_does_not_deny_any_id() {
    let root = Folder::new();
    let mut broker = root.open(7, Some(9), |items, call| {
        if call == 1 { (403, Value::Null) } else { success(items, call) }
    });
    broker.direct = true;
    assert_eq!(fetch(&broker, &[1, 2], soon()), [Err(NETWORK), Err(NETWORK)]);
    assert!(held(&broker.denied).is_empty());
    assert_eq!(fetch(&broker, &[2], soon()), [Ok(sound(2))]);
    assert_eq!(broker.access(true).contexts, [0, 0]);
}

#[test]
fn unanswered_place_checks_are_temporary_for_batch_and_individual_requests() {
    for individual in [false, true] {
        let root = Folder::new();
        let mut broker = root.open(7, Some(9), |items, call| {
            if items[0]["placeId"].is_null() {
                (200, Value::Array(items.iter().map(|item| error(item, 403)).collect()))
            } else {
                success(items, call)
            }
        });
        broker.direct = true;
        broker.source.require_place = true;
        broker.grants.individual.store(individual, Ordering::Relaxed);
        *held(&broker.source.context_errors) = vec![SLOW, UNSURE, NETWORK, UNSURE];
        let broker = Arc::new(broker);
        let source = direct::source(&broker);
        for _ in 0..4 {
            assert_eq!(source.fetch(request(1), soon()), Err(AssetFailure::Temporary { status: 503, retry_after: None }));
            assert!(held(&broker.denied).is_empty());
            assert_eq!(broker.access(true).contexts, [0, 0]);
        }
        assert_eq!(&**source.fetch(request(1), soon()).as_ref().unwrap(), sound(1).as_slice());
        assert_eq!(broker.access(true).contexts, [1, 1]);
    }
}

#[test]
fn unanswered_place_checks_saturate_in_play_but_stop_in_a_seed() {
    let root = Folder::new();
    let mut broker = root.open(7, Some(9), success);
    let attempt = Fetch { until: soon(), wait: false };
    *held(&broker.source.context_errors) = vec![UNSURE; 4];
    for expected in [NETWORK, NETWORK, DENIED, DENIED] {
        assert_eq!(broker.vouched(attempt), Err(expected));
    }
    assert_eq!(held(&broker.source.context_errors).len(), 1);
    broker.direct = true;
    *held(&broker.vouched) = Vouched::Unknown(u8::MAX);
    assert_eq!(broker.vouched(attempt), Err(NETWORK));
    assert_eq!(broker.vouched(attempt), Ok(Some(9)));
}

#[test]
fn visible_request_joins_the_place_check_in_progress() {
    let root = Folder::new();
    let mut broker = root.open(7, Some(9), success);
    broker.direct = true;
    held(&broker.source.context_errors).push(UNSURE);
    let turn = broker.grants.enter(None, soon()).unwrap();
    std::thread::scope(|threads| {
        let (tx, rx) = std::sync::mpsc::channel();
        let broker = &broker;
        let waiter = threads.spawn(move || {
            tx.send(()).unwrap();
            broker.vouched(Fetch { until: soon(), wait: false })
        });
        rx.recv_timeout(REQUEST).unwrap();
        std::thread::sleep(Duration::from_millis(25));
        *held(&broker.vouched) = Vouched::Confirmed;
        drop(turn);
        assert_eq!(waiter.join().unwrap(), Ok(Some(9)));
    });
    assert_eq!(held(&broker.source.context_errors).len(), 1);
}

#[test]
fn warm_checks_do_not_wait_under_the_place_or_verification_lock_or_charge_a_pause() {
    let root = Folder::new();
    let mut broker = root.open(7, Some(9), success);
    broker.direct = true;
    broker.pace = Duration::from_secs(5);
    let warm = Fetch { until: soon(), wait: true };
    let direct = Fetch { wait: false, ..warm };
    {
        let _place = broker.grants.enter(None, soon()).unwrap();
        let _account = held(&broker.verified);
        let short = Fetch { until: Instant::now() + Duration::from_millis(10), ..direct };
        assert_eq!(broker.vouched(short), Err(NETWORK));
        assert_eq!(broker.reverify(direct), Err(UNSURE));
    }
    held(&broker.source.context_errors).push(LIMITED);
    assert_eq!(broker.vouched(warm), Err(LIMITED));
    for _ in 0..4 {
        assert_eq!(broker.vouched(direct), Err(LIMITED));
    }
    assert_eq!(broker.reverify(warm), Err(LIMITED));
    assert!(matches!(*held(&broker.vouched), Vouched::Unknown(0)));
    assert!(held(&broker.verified).is_none());
    assert_eq!(broker.store.network.limited.load(Ordering::Relaxed), 1);
}

#[test]
fn a_partial_place_batch_uses_individual_context_only_for_missing_rows() {
    let root = Folder::new();
    let broker = root.open(7, Some(9), |items, call| match call {
        1 => (200, Value::Array(items.iter().map(|item| error(item, 403)).collect())),
        _ => (200, json!([ok(&items[1])])),
    });
    assert_eq!(fetch(&broker, &[1, 2, 3], soon()), [Ok(sound(1)), Ok(sound(2)), Ok(sound(3))]);
    let mut singles = held(&broker.source.singles).clone();
    singles.sort_unstable();
    assert_eq!(singles, [1, 3]);
    assert_eq!(*held(&broker.source.places), [Some(9), Some(9)]);
    assert_eq!(broker.access(true).contexts, [3, 3]);
}

#[test]
fn only_denials_are_retried_in_a_verified_place() {
    let root = Folder::new();
    let broker = root.open(7, Some(9), |items, call| {
        if call == 1 {
            assert!(items.iter().all(|row| row["placeId"].is_null()));
            (200, json!([error(&items[0], 403), ok(&items[1]), error(&items[2], 403)]))
        } else {
            assert!(items.iter().all(|row| row["placeId"] == 9));
            (200, json!([error(&items[1], 403), ok(&items[0])]))
        }
    });
    assert_eq!(fetch(&broker, &[3, 1, 2], soon()), [Ok(sound(3)), Ok(sound(1)), Err(DENIED)]);
    assert_eq!(*held(&broker.source.posts), [vec![3, 1, 2], vec![3, 2]]);
    assert_eq!(broker.access(true).contexts, [2, 1]);
}

#[test]
fn retries_408_429_and_503_under_one_deadline_without_repeating_good_items() {
    let root = Folder::new();
    let broker = root.open(7, None, |items, attempt| match attempt {
        1 => (408, Value::Null),
        2 => (429, Value::Null),
        3 => (200, json!([ok(&items[1]), error(&items[0], 503)])),
        _ => success(items, attempt),
    });
    assert_eq!(fetch(&broker, &[1, 2], soon()), [Ok(sound(1)), Ok(sound(2))]);
    assert_eq!(*held(&broker.source.posts), [vec![1, 2], vec![1, 2], vec![1, 2], vec![1]]);
    assert!(held(&broker.source.singles).is_empty());
    assert_eq!(fetch(&broker, &[3], Instant::now()), [Err(TIMEOUT)]);
    assert_eq!(held(&broker.source.posts).len(), 4);
}

#[test]
fn changing_account_between_request_and_reply_stops_every_download() {
    let root = Folder::new();
    let mut broker = root.open(7, None, success);
    broker.source.switch_during_post = true;
    assert_eq!(fetch(&broker, &[1, 2], soon()), [Err(CHANGED), Err(CHANGED)]);
    assert_eq!(broker.source.bodies.load(Ordering::SeqCst), 0);
    assert!(held(&broker.grants.ready).is_empty());
    assert_eq!(broker.fatal(), Some(CHANGED));
}

fn refused(items: &[Value], _: usize) -> (u16, Value) {
    (200, Value::Array(items.iter().map(|item| error(item, 403)).collect()))
}

#[test]
fn repeating_a_denied_batch_keeps_each_failure_and_checks_the_account_on_the_caller() {
    let home = Folder::new();
    let mut broker = home.open(7, None, refused);
    broker.direct = true;
    let ids = [1, 2, 3, 1];
    assert_eq!(fetch(&broker, &ids, soon()), vec![Err(DENIED); ids.len()]);
    let caller = std::thread::current().id();
    let positions = Mutex::new(Vec::new());
    broker.fetch_batch(&ids, &[], Fetch { until: soon(), wait: false }, |indices, result| {
        assert_eq!(std::thread::current().id(), caller);
        assert_eq!(result, Err(DENIED));
        held(&positions).extend_from_slice(indices);
        true
    });
    let mut positions = positions.into_inner().unwrap();
    positions.sort_unstable();
    assert_eq!(positions, [0, 1, 2, 3]);
    assert_eq!(broker.access(true).reasons["http_403"].count, 3);
    assert_eq!(broker.source.bodies.load(Ordering::SeqCst), 0);
    broker.source.current.store(0, Ordering::SeqCst);
    assert_eq!(fetch(&broker, &ids, soon()), vec![Err(CHANGED); ids.len()]);
    assert_eq!(*held(&broker.source.posts), [vec![1, 2, 3]]);
}

fn save(broker: &Broker<Server>) -> permissions::Snapshot {
    let saved = Mutex::new(None);
    broker.confirm().unwrap();
    broker.save_permissions(&saved);
    saved.into_inner().unwrap().unwrap()
}

#[test]
fn only_the_same_verified_scope_can_reuse_unexpired_permissions() {
    let home = Folder::new();
    let other = Folder::new();
    let first = home.open(7, Some(11), success);
    assert_eq!(fetch(&first, &[1], soon()), [Ok(sound(1))]);
    let second = home.open(7, Some(11), success);
    second.restore_permissions(Some(save(&first))).unwrap();
    assert_eq!(fetch(&second, &[1], soon()), [Ok(sound(1))]);
    assert_eq!(second.access(true).grants, [0, 1, 0]);
    assert_eq!(second.source.bodies.load(Ordering::SeqCst), 0);

    for broker in [home.open(8, Some(11), refused), home.open(7, Some(12), refused),
                   other.open(7, Some(11), refused), home.open(7, None, refused)] {
        broker.restore_permissions(Some(save(&first))).unwrap();
        assert!(held(&broker.grants.ready).is_empty());
        assert_eq!(fetch(&broker, &[1], soon()), [Err(DENIED)]);
        assert_eq!((broker.access(true).hits, broker.source.bodies.load(Ordering::SeqCst)), (0, 0));
    }
    let signed_out = home.open(7, Some(11), success);
    signed_out.source.current.store(0, Ordering::SeqCst);
    assert_eq!(signed_out.restore_permissions(Some(save(&first))), Err(CHANGED));
    assert!(held(&signed_out.grants.ready).is_empty());
    assert_eq!(fetch(&signed_out, &[1], soon()), [Err(CHANGED)]);
    assert!(held(&signed_out.source.posts).is_empty());
}

#[test]
fn withdrawn_or_expired_permissions_cannot_read_the_stored_body() {
    let home = Folder::new();
    let first = home.open(7, None, success);
    assert_eq!(fetch(&first, &[1], soon()), [Ok(sound(1))]);
    for renew in [true, false] {
        let next = home.open(7, None, refused);
        next.restore_permissions(Some(save(&first))).unwrap();
        held(&next.grants.ready).get_mut(&1).unwrap().expires =
            Instant::now() + if renew { Duration::from_secs(5) } else { Duration::ZERO };
        if renew {
            next.renew(soon());
        }
        assert_eq!(fetch(&next, &[1], soon()), [Err(DENIED)]);
        assert!(held(&next.grants.ready).is_empty());
        assert_eq!(next.access(true).read, 0);
        assert_eq!(held(&next.source.posts).len(), 1);
    }
}

#[test]
fn renewal_extends_only_an_unchanged_hash_and_temporary_errors_keep_the_original_deadline() {
    let home = Folder::new();
    let first = home.open(7, None, success);
    assert_eq!(fetch(&first, &[1, 2, 3], soon()), [Ok(sound(1)), Ok(sound(2)), Ok(sound(3))]);
    let next = home.open(7, None, |items, _| {
        let mut changed = ok(&items[1]);
        changed["location"] = json!(format!("https://test.rbxcdn.com/{:032x}", 8));
        (200, json!([ok(&items[0]), changed, error(&items[2], 503)]))
    });
    let expires = Instant::now() + Duration::from_secs(5);
    for grant in held(&first.grants.ready).values_mut() {
        grant.expires = expires;
    }
    next.restore_permissions(Some(save(&first))).unwrap();
    assert!(next.grants.due.load(Ordering::Acquire));
    next.renew(soon());
    let ready = held(&next.grants.ready);
    assert!(ready[&1].expires > expires);
    assert!(!ready.contains_key(&2));
    assert_eq!(ready[&3].expires, expires);
    assert_eq!(next.source.bodies.load(Ordering::SeqCst), 0);
}

#[test]
fn a_lost_session_during_renewal_drops_every_ready_entry() {
    let home = Folder::new();
    let mut broker = home.open(7, None, success);
    assert_eq!(fetch(&broker, &[1, 2], soon()), [Ok(sound(1)), Ok(sound(2))]);
    held(&broker.grants.ready).get_mut(&1).unwrap().expires = Instant::now() + Duration::from_secs(5);
    broker.source.switch_during_post = true;
    broker.renew(soon());
    assert_eq!(broker.fatal(), Some(CHANGED));
    assert!(held(&broker.grants.ready).is_empty());
    assert_eq!(broker.deliver(2), Err(CHANGED));
}

#[test]
fn a_wait_does_not_expire_while_the_file_a_script_asked_for_is_on_its_way() {
    use kiu_core::{Doc, InstanceBuilder, Variant, io};
    use kiu_engine::assets::{AssetBudget, AssetScope, AssetStores};
    fn shirt(items: &[Value], _: usize) -> (u16, Value) {
        (200, Value::Array(items.iter().map(|item| {
            let mut row = ok(item);
            row["assetTypeId"] = json!(11);
            row
        }).collect()))
    }
    let home = Folder::new();
    let mut broker = home.open(7, None, shirt);
    broker.direct = true;
    broker.scope = Scope::default();
    broker.source.files.insert(LATE, (11, br#"<roblox version="4"><Item class="Shirt" referent="RBX0"><Properties><Content name="ShirtTemplate"><url>rbxassetid://2</url></Content></Properties></Item></roblox>"#.to_vec()));
    let (arrive, gate) = std::sync::mpsc::channel();
    broker.source.first_body = Some(Mutex::new(gate));
    let broker = Arc::new(broker);
    let scope = AssetScope { account_id: 7, workspace: [3; 32], place_id: 1, universe_id: 0 };
    let pool = AssetStores::new(scope, home.0.join("engine"), AssetBudget { ram_bytes: 1 << 20, disk_bytes: 0 });
    let run = Arc::new(pool.begin(scope, Some(direct::source(&broker))).unwrap());

    let load = || {
        let mut doc = Doc::new(io::new_place(true));
        let scripts = doc.service("ServerScriptService").unwrap();
        let source = "local look = Instance.new('HumanoidDescription') look.Shirt = 900001 \
            game.Players:CreateHumanoidModelFromDescription(look, Enum.HumanoidRigType.R6).Parent = workspace \
            workspace:SetAttribute('Ready', true)";
        doc.dom.insert(scripts, InstanceBuilder::new("Script").with_property("Source", Variant::String(source.into())));
        Ok(doc)
    };
    let _gate = crate::play::perf_gate();
    crate::play::seal_test_engine();
    let stage = crate::play::Stage {
        data_dir: home.0.join("data"), temp: home.0.clone(), allow_http: false,
        players: vec![crate::play::Player { name: "Player1".into(), user_id: -1 }],
    };
    let request = json!({"mode":"play", "steps":[{"wait":"workspace:GetAttribute('Ready') == true", "timeout":5}]});
    // Far more than the engine needs to step five seconds of game.
    let sender = std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(1500));
        arrive.send(()).unwrap();
    });
    let session = crate::play::avatar::Session { account: 0, run: &run };
    let report = crate::play::scripted_with(&request, &load, &stage, &|| false, Some(session), false).unwrap();
    sender.join().unwrap();
    assert_eq!(report["ok"], true, "{report}");
    let played = report["time"]["played"].as_f64().unwrap();
    assert!(played < 3.0, "the game ran {played} s while one file was on its way");
    run.close();
}
