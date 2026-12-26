use super::*;
use std::sync::mpsc::{Receiver, channel};

fn ticket(id: u64) -> Ticket {
    let body = json!({"op":"save_version", "place_id":20, "session":"tc12-s1", "epoch":0,
                      "request_id": format!("{id:032x}")});
    Ticket::parse(&body).unwrap().unwrap()
}

fn enqueue(saves: &mut Saves, id: u64) -> Receiver<(u16, Value)> {
    let (tx, rx) = channel();
    saves.enqueue(ticket(id), Instant::now(), tx);
    rx
}

fn attempt() -> Attempt {
    Attempt { started: Instant::now(), sent: None, previous: Some(42), doc_version: 7 }
}

fn pending(stamp: Instant) -> SaveState {
    SaveState::Pending { kind: SaveKind::Save, sent: Some(stamp) }
}

fn done(version: Option<u64>) -> SaveState {
    SaveState::Done { kind: SaveKind::Save, version }
}

impl Saves {
    pub(crate) fn with_receipt(observer: &Observer, doc_version: u64) -> (Self, Receiver<(u16, Value)>) {
        let mut saves = Self::default();
        let mut request = ticket(1);
        request.session = observer.bridge.session().to_owned();
        let (tx, rx) = channel();
        saves.enqueue(request, Instant::now(), tx);
        let call = saves.pending.as_mut().unwrap();
        let attempt = call.attempt.insert(Attempt { doc_version, ..attempt() });
        assert_eq!(attempt.submitted(true, &pending(Instant::now())), None);
        let result = attempt.observe(&done(Some(43)));
        assert_eq!(call.receipt_after_heartbeat(result, Instant::now()), None);
        (saves, rx)
    }
}

#[test]
fn exact_wire_fields_and_types_only() {
    let valid = json!({"op":"save_version", "place_id":20, "session":"tc12-s1", "epoch":0,
                       "request_id":"0123456789abcdef0123456789abcdef"});
    let parse = Ticket::parse;
    assert!(parse(&valid).unwrap().is_some());
    for (key, value) in [
        ("place_id", json!(0)), ("place_id", json!(20.0)), ("session", json!("")),
        ("epoch", json!(-1)), ("epoch", json!(false)), ("epoch", json!("0")),
        ("request_id", json!("a".repeat(31))), ("request_id", json!("A".repeat(32))),
        ("request_id", json!("g".repeat(32))), ("publish", json!(false)),
        ("file", json!(null)), ("notes", json!("")), ("upload_to_edge", json!(false)),
        ("target", json!(20)), ("script", json!("")),
    ] {
        let mut body = valid.clone();
        body[key] = value;
        assert!(parse(&body).is_err(), "{key}");
    }
    for key in ["session", "epoch", "place_id", "request_id"] {
        let mut body = valid.clone();
        body.as_object_mut().unwrap().remove(key);
        assert!(parse(&body).is_err());
    }
}

#[test]
fn sync_details_require_explicit_save_opt_in() {
    let mut body = json!({"op":"save_version", "place_id":20, "session":"tc12-s1", "epoch":0,
                         "request_id":"0123456789abcdef0123456789abcdef", "sync_details":true});
    assert!(Ticket::parse(&body).unwrap().unwrap().sync_details);
    body["op"] = json!("save_settled");
    assert!(Ticket::parse(&body).is_err());
    body["op"] = json!("save_version");
    for invalid in [Value::Null, json!(false), json!(1), json!("true")] {
        body["sync_details"] = invalid;
        assert!(Ticket::parse(&body).is_err());
    }
    let mut saves = Saves::default();
    let rx = enqueue(&mut saves, 1);
    saves.interrupt_sync(&json!({"sync_pending":3}));
    let body = rx.try_recv().unwrap().1;
    assert_eq!(body, ticket(1).response(Outcome::Blocked("sync_pending")).1);
}

#[test]
fn sync_interruption_reports_only_counts_and_observed_dispatch() {
    let heartbeat = json!({"operations":[{"source":"private"}, {"path":"private"}], "sync_pending":4});
    for (stage, dispatch) in ["not_sent", "unknown", "sent"].into_iter().enumerate() {
        let mut saves = Saves::default();
        let rx = enqueue(&mut saves, 1);
        let call = saves.pending.as_mut().unwrap();
        call.ticket.sync_details = true;
        if stage > 0 {
            let a = call.attempt.insert(attempt());
            if stage == 2 {
                assert_eq!(a.submitted(true, &pending(Instant::now())), None);
            }
        }
        saves.interrupt_sync(&heartbeat);
        let body = rx.try_recv().unwrap().1;
        let mut expected = ticket(1).response(if stage == 0 {
            Outcome::Blocked("sync_pending")
        } else {
            Outcome::Unconfirmed("sync_pending")
        }).1;
        expected["sync"] = json!({"reason":"bridge_operations", "count":2, "dispatch":dispatch});
        assert_eq!(body, expected);
        assert_eq!(saves.uncertain, stage != 0);
        assert!(rx.try_recv().is_err());
    }
}

#[test]
fn heartbeat_diagnostics_never_echo_malformed_data() {
    for (reply, block) in [
        (json!({"sync_pending":5}), SyncBlock("bridge_pending", Some(5))),
        (json!({"sync_issues":[{"path":"private"}]}), SyncBlock("sync_issues", Some(1))),
        (json!({"package_exports":[{}, {}]}), SyncBlock("package_exports", Some(2))),
        (json!({"operations":"private", "sync_pending":-1}), SyncBlock("heartbeat_not_ready", None)),
        (json!({"sync_pending":false}), SyncBlock("heartbeat_not_ready", None)),
    ] {
        assert_eq!(SyncBlock::heartbeat(&reply), block);
    }
}

#[test]
fn only_a_receipt_has_a_version() {
    for (outcome, state) in [
        (Outcome::Saved(43), "saved"), (Outcome::Blocked("expired"), "blocked"),
        (Outcome::Failed, "failed"), (Outcome::Unconfirmed("timeout"), "unconfirmed"),
    ] {
        let (status, body) = ticket(10).response(outcome);
        assert_eq!(status, 200);
        assert_eq!(body["place_id"], 20);
        assert_eq!(body["session"], "tc12-s1");
        assert_eq!(body["epoch"], 0);
        assert_eq!(body["request_id"], format!("{:032x}", 10));
        assert_eq!(body["state"], state);
        assert_eq!(body["receipt_confirmed"], state == "saved");
        assert_eq!(body["retryable"], false);
        assert_eq!(body["via"], "team-create");
        assert_eq!(body.get("version").and_then(Value::as_u64), (state == "saved").then_some(43));
        assert_eq!(body.get("code").is_some(), state != "saved");
        assert_eq!(body.as_object().unwrap().len(), 9);
    }
}

#[test]
fn heartbeat_must_be_complete_idle_and_current() {
    let ready = json!({"ok":true, "complete":true, "operations":[], "package_exports":[],
        "epoch":0, "sync_issues":[], "restart_required":false, "outbound_paused":false, "snapshot_required":false});
    assert!(clean_heartbeat(&ready, 0));
    assert!(!clean_heartbeat(&ready, 1));
    let mut counted = ready.clone();
    counted["sync_pending"] = json!(0);
    assert!(clean_heartbeat(&counted, 0));
    for value in [json!(1), json!(false), json!("0"), Value::Null] {
        counted["sync_pending"] = value;
        assert!(!clean_heartbeat(&counted, 0));
    }
    for key in ready.as_object().unwrap().keys() {
        let mut reply = ready.clone();
        reply.as_object_mut().unwrap().remove(key);
        assert!(!clean_heartbeat(&reply, 0));
        reply[key.as_str()] = match &ready[key.as_str()] {
            Value::Bool(b) => json!(!*b),
            _ => json!([{}]),
        };
        assert!(!clean_heartbeat(&reply, 0));
    }
}

#[test]
fn health_rejects_offline_play_wrong_inventory_conflicts_and_pending_edits() {
    let ready = json!({"ok":true,"status":{"main":{
        "place":"main", "state":"ready", "observer_version":crate::OBSERVER_VERSION,
        "protocol_version":3, "scripts":10, "last_full_snapshot":1, "heartbeat_age_seconds":0.1,
        "restart_required":false, "outbound_paused":false, "sync_pending":0, "sync_issues":[]
    }}});
    assert!(healthy(&ready, "main", 10));
    assert!(!healthy(&ready, "other", 10));
    assert!(!healthy(&ready, "main", 9));
    assert!(!healthy(&Value::Null, "main", 10));
    for (key, value) in [
        ("state", json!("play")), ("state", json!("offline")), ("observer_version", Value::Null),
        ("last_full_snapshot", json!(0)), ("heartbeat_age_seconds", json!(1)),
        ("heartbeat_age_seconds", json!(-1)), ("outbound_paused", json!(true)),
        ("sync_pending", json!(1)), ("sync_pending", json!(false)), ("sync_issues", json!([{}])),
        ("restart_required", json!(true)), ("bridge_error", json!("bridge_unreachable")),
    ] {
        let mut health = ready.clone();
        health["status"]["main"][key] = value;
        assert!(!healthy(&health, "main", 10), "{key}");
    }
}

#[test]
fn a_late_answer_is_told_from_a_wrong_one() {
    let mut told = json!({"ok":true,"status":{"main":{
        "place":"main", "state":"ready", "observer_version":crate::OBSERVER_VERSION,
        "protocol_version":3, "scripts":10, "last_full_snapshot":1, "heartbeat_age_seconds":0.1,
        "restart_required":false, "outbound_paused":false, "sync_pending":0, "sync_issues":[]
    }}});
    assert_eq!(judge(told.clone(), "main", 10), Health::Ready);
    told["status"]["main"]["heartbeat_age_seconds"] = json!(1.4);
    assert_eq!(judge(told.clone(), "main", 10), Health::Late);
    assert_eq!(judge(told.clone(), "main", 9), Health::Wrong);
    told["status"]["main"]["sync_pending"] = json!(1);
    assert_eq!(judge(told, "main", 10), Health::Wrong);
    assert_eq!(judge(Value::Null, "main", 10), Health::Wrong);
}

#[test]
fn confirmation_requires_a_new_sent_save_then_a_higher_version() {
    assert!(can_start(&SaveState::Idle, None));
    assert!(can_start(&done(Some(42)), Some(42)));
    assert!(!can_start(&done(Some(42)), None));
    assert!(!can_start(&done(Some(43)), Some(42)));
    assert!(!can_start(&pending(Instant::now()), None));
    let mut a = attempt();
    assert_eq!(a.submitted(true, &SaveState::Pending { kind: SaveKind::Save, sent: None }), None);
    let sent = pending(Instant::now());
    assert_eq!(a.observe(&sent), None);
    assert_eq!(a.observe(&sent), None);
    assert_eq!(a.observe(&done(Some(43))), Some(Outcome::Saved(43)));
}

#[test]
fn no_attribution_on_stale_ambiguous_or_foreign_completion() {
    let mut a = attempt();
    let stale = pending(a.started - Duration::from_millis(1));
    assert!(matches!(a.submitted(true, &stale), Some(Outcome::Unconfirmed(_))));
    assert!(matches!(attempt().submitted(true, &done(Some(43))), Some(Outcome::Unconfirmed(_))));
    for state in [
        done(None), done(Some(0)), done(Some(42)), done(Some(41)), SaveState::Idle,
        SaveState::Done { kind: SaveKind::Publish, version: Some(43) },
        SaveState::Pending { kind: SaveKind::Publish, sent: None },
        SaveState::Pending { kind: SaveKind::Save, sent: None },
    ] {
        let mut a = attempt();
        assert_eq!(a.submitted(true, &pending(Instant::now())), None);
        assert!(matches!(a.observe(&state), Some(Outcome::Unconfirmed(_))));
    }
}

#[test]
fn synchronous_refusal_and_failure_after_acceptance_are_distinct() {
    let failure = SaveState::Failed("opaque detail".into());
    assert_eq!(attempt().submitted(false, &failure), Some(Outcome::Failed));
    assert!(matches!(attempt().submitted(false, &SaveState::Idle), Some(Outcome::Blocked(_))));
    let mut a = attempt();
    assert_eq!(a.submitted(true, &pending(Instant::now())), None);
    let result = a.observe(&failure).unwrap();
    assert!(matches!(result, Outcome::Unconfirmed(_)));
    assert!(!ticket(1).response(result).1.to_string().contains("opaque"));
}

#[test]
fn concurrent_and_replayed_requests_do_not_replace_the_original() {
    let mut saves = Saves::default();
    let first = enqueue(&mut saves, 1);
    assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "save_busy");
    assert_eq!(enqueue(&mut saves, 1).try_recv().unwrap().1["code"], "replay");
    assert!(first.try_recv().is_err());
    saves.finish(Outcome::Saved(43));
    assert_eq!(first.try_recv().unwrap().1["version"], 43);
    assert_eq!(enqueue(&mut saves, 1).try_recv().unwrap().1["code"], "replay");
    let (tx, rx) = channel();
    saves.enqueue(ticket(3), saves.completed.unwrap() - Duration::from_millis(1), tx);
    assert_eq!(rx.try_recv().unwrap().1["code"], "save_busy");
    assert!(saves.pending.is_none());
    saves.seen = (0..LIMIT).map(|i| format!("{i:032x}")).collect();
    assert_eq!(enqueue(&mut saves, 5000).try_recv().unwrap().1["code"], "request_limit");
}

#[test]
fn a_partial_edit_blocks_queued_and_later_saves_on_this_replica() {
    let mut saves = Saves::default();
    let rx = enqueue(&mut saves, 1);
    saves.partial_edit();
    assert_eq!(rx.try_recv().unwrap().1["code"], "partial_edit");
    assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "partial_edit");
    assert!(saves.pending.is_none());
}

#[test]
fn partial_edit_after_submission_or_provisional_receipt_is_never_confirmed() {
    for receipt in [false, true] {
        let mut saves = Saves::default();
        let rx = enqueue(&mut saves, 1);
        let call = saves.pending.as_mut().unwrap();
        call.attempt = Some(attempt());
        if receipt {
            assert_eq!(call.receipt_after_heartbeat(Some(Outcome::Saved(43)), Instant::now()), None);
        }
        saves.partial_edit();
        let response = rx.try_recv().unwrap().1;
        assert_eq!(response["state"], "unconfirmed");
        assert_eq!(response["code"], "partial_edit");
        assert_eq!(response["receipt_confirmed"], false);
        assert!(response.get("version").is_none());
        saves.finish(Outcome::Saved(43));
        assert!(rx.try_recv().is_err());
        assert!(saves.previous.is_none());
        assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "prior_save_uncertain");
    }
}

#[test]
fn reconnect_keeps_ids_and_version_floor_but_discards_the_old_replica() {
    let mut saves = Saves::default();
    let rx = enqueue(&mut saves, 1);
    saves.finish(Outcome::Saved(43));
    assert_eq!(rx.try_recv().unwrap().1["version"], 43);
    saves.partial_edit();
    saves.disconnected();
    let mut replay = ticket(1);
    replay.session = "tc12-s2".into();
    let (tx, rx) = channel();
    saves.enqueue(replay, Instant::now(), tx);
    assert_eq!(rx.try_recv().unwrap().1["code"], "replay");
    assert_eq!(saves.previous, Some(43));
    let next = enqueue(&mut saves, 2);
    saves.disconnected();
    assert_eq!(next.try_recv().unwrap().1["state"], "blocked");
    assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "replay");
}

#[test]
fn loss_of_caller_or_connection_after_send_survives_reconnect() {
    for lost_reply in [false, true] {
        let mut saves = Saves::default();
        let rx = enqueue(&mut saves, 1);
        saves.pending.as_mut().unwrap().attempt = Some(attempt());
        if lost_reply {
            drop(rx);
            saves.finish(Outcome::Saved(43));
        } else {
            saves.disconnected();
            let response = rx.try_recv().unwrap().1;
            assert_eq!(response["code"], "session_lost");
            assert_eq!(response["state"], "unconfirmed");
            saves.finish(Outcome::Saved(43));
            assert!(rx.try_recv().is_err());
        }
        saves.disconnected();
        assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "prior_save_uncertain");
        assert!(saves.pending.is_none());
    }
}

#[test]
fn timeout_quarantines_late_receipts_for_the_connection() {
    let mut saves = Saves::default();
    let rx = enqueue(&mut saves, 1);
    let call = saves.pending.as_mut().unwrap();
    assert_eq!(call.interrupted("timeout"), Outcome::Blocked("timeout"));
    call.attempt = Some(attempt());
    let timeout = call.interrupted("timeout");
    saves.finish(timeout);
    assert_eq!(rx.try_recv().unwrap().1["state"], "unconfirmed");
    saves.finish(Outcome::Saved(44));
    assert!(saves.previous.is_none());
    assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "prior_save_uncertain");
    assert!(saves.pending.is_none());
}

#[test]
fn a_settled_save_frees_the_connection_only_when_nothing_can_still_answer() {
    let mut saves = Saves::default();
    let rx = enqueue(&mut saves, 1);
    saves.pending.as_mut().unwrap().attempt = Some(attempt());
    let mut state = pending(Instant::now());
    assert_eq!(saves.settle(&mut state), Outcome::Blocked("save_state_busy"));
    saves.interrupt("timeout");
    assert_eq!(rx.try_recv().unwrap().1["state"], "unconfirmed");
    assert_eq!(saves.settle(&mut state), Outcome::Blocked("save_state_busy"));
    assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "prior_save_uncertain");
    // The late receipt sets the floor: the same version can never confirm the next save.
    state = done(Some(43));
    assert_eq!(saves.settle(&mut state), Outcome::Settled);
    assert!(matches!(state, SaveState::Idle));
    assert_eq!(saves.previous, Some(43));
    assert!(enqueue(&mut saves, 3).try_recv().is_err());
    for mut state in [SaveState::Idle, SaveState::Failed("opaque".into()), done(None)] {
        let mut saves = Saves::default();
        saves.uncertain = true;
        saves.previous = Some(43);
        assert_eq!(saves.settle(&mut state), Outcome::Settled);
        assert!(can_start(&state, saves.previous));
        assert_eq!(saves.previous, Some(43));
    }
}

#[test]
fn explicit_foreign_owner_or_play_never_completes_a_save() {
    let bound = json!({"place_id":20, "session":"tc12-s1", "epoch":0, "mode":"Edit"});
    assert!(same_owner(&bound, 20, "tc12-s1", 0));
    assert!(same_owner(&json!({"epoch":0}), 20, "tc12-s1", 0));
    for (key, value) in [
        ("place_id", json!(21)), ("session", json!("tc12-s2")), ("session", json!("plugin")),
        ("epoch", json!(1)), ("epoch", json!(false)), ("mode", json!("Play")),
        ("plugin_version", json!("1.8.6")),
    ] {
        let mut changed = bound.clone();
        changed[key] = value;
        assert!(!same_owner(&changed, 20, "tc12-s1", 0), "{key}");
    }
}

#[test]
fn a_stable_receipt_needs_a_later_heartbeat() {
    let mut saves = Saves::default();
    let _rx = enqueue(&mut saves, 1);
    let call = saves.pending.as_mut().unwrap();
    let saved = Some(Outcome::Saved(43));
    assert_eq!(call.receipt_after_heartbeat(saved, Instant::now()), None);
    let when = call.receipt.unwrap().0;
    assert_eq!(call.receipt_after_heartbeat(saved, when), None);
    assert_eq!(call.receipt_after_heartbeat(saved, when + Duration::from_millis(1)), saved);
    for changed in [None, Some(Outcome::Saved(44)), Some(Outcome::Failed)] {
        assert_eq!(call.receipt_after_heartbeat(changed, when + Duration::from_millis(1)),
                   Some(Outcome::Unconfirmed("receipt_changed")));
    }
}

#[test]
fn bridge_loss_before_send_or_while_confirming_releases_the_caller_once() {
    for stage in 0..3 {
        let mut saves = Saves::default();
        let rx = enqueue(&mut saves, 1);
        let call = saves.pending.as_mut().unwrap();
        if stage > 0 {
            call.attempt = Some(attempt());
        }
        if stage == 2 {
            assert_eq!(call.receipt_after_heartbeat(Some(Outcome::Saved(43)), Instant::now()), None);
        }
        saves.interrupt("bridge_unavailable");
        let body = rx.try_recv().unwrap().1;
        assert_eq!(body["state"], if stage == 0 { "blocked" } else { "unconfirmed" });
        assert_eq!(body["receipt_confirmed"], false);
        assert!(body.get("version").is_none());
        saves.finish(Outcome::Saved(43));
        assert!(rx.try_recv().is_err());
        if stage > 0 {
            assert_eq!(enqueue(&mut saves, 2).try_recv().unwrap().1["code"], "prior_save_uncertain");
        }
    }
}

#[test]
fn loss_replies_once_even_on_early_loop_exit() {
    for sent in [false, true] {
        let mut saves = Saves::default();
        let rx = enqueue(&mut saves, 1);
        if sent {
            saves.pending.as_mut().unwrap().attempt = Some(attempt());
        }
        drop(saves);
        let (_, body) = rx.try_recv().unwrap();
        assert_eq!(body["state"], if sent { "unconfirmed" } else { "blocked" });
        assert_eq!(body["code"], "session_lost");
        assert!(rx.try_recv().is_err());
    }
}
