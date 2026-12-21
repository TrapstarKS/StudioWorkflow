"""Protocol 3 owner changes against a disposable index, without Studio or an observer."""
from concurrent.futures import ThreadPoolExecutor
import itertools
import json
import threading
import unittest
from unittest.mock import Mock, call, patch

import test_workflow as fixtures
from studioworkflow import bridge, mcp, studio


TC = "tc2a1234-s1"
PLUGIN = "plugin-a"


class HandoffCase(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.ws = self.workspace
        self.ids = itertools.count()
        self.clock = self.enterContext(patch.object(bridge, "time"))
        self.clock.time.return_value = 1000.0
        self.clock.monotonic.return_value = 10.0
        self.enterContext(patch.object(studio, "launch_ages", return_value={}))
        self.identity = self.enterContext(patch.object(mcp, "process_identity", return_value=None))
        self.windows_alive = self.enterContext(patch.object(studio, "windows_alive", return_value=False))
        self.audit = self.enterContext(patch.object(bridge, "_record_unexpected_exit"))
        self.recovery = Mock()
        self.schedule = bridge._RecoverySchedule(self.ws, self.recovery)
        self.schedule.regular = 15.0

    def post(self, route, session=TC, **fields):
        envelope = dict(place_id=1, session=session, epoch=0, mode="Edit", protocol_version=3,
                        request_id="req-" + str(next(self.ids)))
        return self.ws.receive(route, envelope | fields)

    def snapshot(self, session=TC, *records, **options):
        snapshot = dict(snapshot_id="snap-" + str(next(self.ids)), **options)
        start = self.post("/snapshot/start", session, count=len(records), **snapshot)
        self.assertNotIn("retry", start)
        if records:
            self.post("/snapshot/batch", session, scripts=list(records), **snapshot)
        self.post("/snapshot/finish", session, **snapshot)

    def contender(self, session=PLUGIN, **options):
        request = dict(request_id="first", count=1, snapshot_id="incoming")
        return self.post("/snapshot/start", session, **(request | options))

    def owner(self):
        with self.ws.connect() as db:
            return dict(db.execute("SELECT * FROM sessions WHERE place='main'").fetchone())

    def info(self):
        return self.ws.status("main")["main"]

    def terminal(self, **fields):
        record = dict(alias="main", place_id=1, session=TC, epoch=0, lifetime_lock=True, pid=42,
                      exe="studioworkflow-tc.exe", mode="edit", started=950, ended=1001,
                      state="handed-over-to-studio", exit_reason="duplicate_login", exit_code=3)
        (self.ws.state / "tc-main.observer.lock").touch()
        (self.ws.state / "tc-main.json").write_text(json.dumps(record | fields))
        self.clock.time.return_value = 1002.0


class OwnerChanges(HandoffCase):
    def test_simultaneous_starts_after_goodbye_have_a_single_winner(self):
        self.snapshot()
        self.post("/disconnect")
        gate = threading.Barrier(2)

        def start(name):
            gate.wait(timeout=5)
            try:
                self.contender(name)
                return name
            except ValueError as error:
                self.assertIn("already active", str(error))
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = list(filter(None, pool.map(start, ("first", "second"))))
        self.assertEqual(winners, [self.owner()["session"]])
        self.assertFalse(self.owner()["complete"])

    def test_start_before_goodbye_retries_without_caching_or_renewing(self):
        self.snapshot(TC, self.record())
        before = self.owner()
        self.clock.time.return_value += 1
        answer = self.contender()
        self.assertEqual(answer, {"ok": True, "retry": True, "retry_after_seconds": 0.25})
        self.assertEqual(self.owner(), before)
        self.identity.assert_not_called()
        self.post("/disconnect")
        self.assertNotIn("retry", self.contender())
        self.assertEqual(self.owner()["session"], PLUGIN)
        self.assertEqual(self.info()["state"], "refreshing")
        self.assertTrue(self.post("/disconnect")["ignored"])
        self.assertFalse(self.post("/heartbeat", PLUGIN)["operations"])
        with self.assertRaisesRegex(ValueError, "Incomplete snapshot"):
            self.post("/snapshot/finish", PLUGIN, snapshot_id="incoming")
        with self.assertRaises(bridge.WorkspaceUnavailable):
            self.ws.queue_apply("main", self.path)
        self.post("/snapshot/batch", PLUGIN, snapshot_id="incoming", scripts=[self.record()])
        self.post("/snapshot/finish", PLUGIN, snapshot_id="incoming")
        self.assertEqual(self.info()["state"], "ready")
        with self.assertRaisesRegex(ValueError, "already active"):
            self.contender("plugin-b")

    def test_conflict_window_is_per_owner_and_timeout_alone_is_not_evidence(self):
        self.snapshot()
        before = self.owner()
        self.assertTrue(self.contender()["retry"])
        with self.assertRaisesRegex(ValueError, "already active"):
            self.contender("second")
        with self.assertRaisesRegex(ValueError, "already active"):
            self.contender(count=8)
        self.clock.monotonic.return_value += 2
        self.clock.time.return_value += 21
        for options in ({}, {"request_id": "other", "epoch": 1}):
            with self.assertRaisesRegex(ValueError, "unverified"):
                self.contender(**options)
        self.assertEqual(self.owner(), before)
        self.assertEqual(self.info()["state"], "offline")

    def test_retired_session_is_fenced_even_after_restart_and_cache_eviction(self):
        self.contender(PLUGIN)
        self.post("/disconnect", PLUGIN, unloaded=True)
        self.snapshot("second")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.contender()
        self.post("/disconnect", "second", unloaded=True)
        with self.ws.connect() as db:
            db.execute("DELETE FROM request_results")
        self.ws = bridge.Workspace(self.root)
        with self.assertRaisesRegex(ValueError, "session ended"):
            self.contender(epoch=1)
        self.snapshot(PLUGIN, place_id=2)
        self.assertEqual(self.owner()["session"], "second")

    def test_goodbye_before_start_cannot_retire_the_live_owner(self):
        self.snapshot()
        before = self.owner()
        self.assertTrue(self.post("/disconnect", PLUGIN, unloaded=True)["ignored"])
        self.assertEqual(self.owner(), before)
        self.post("/disconnect")
        with self.assertRaisesRegex(ValueError, "session ended"):
            self.contender()

    def test_epoch_and_protocol_on_goodbye_must_match(self):
        self.snapshot(PLUGIN, epoch=2)
        before = self.owner()
        for options in (dict(epoch=3), dict(epoch=1), dict(epoch=True), dict(epoch=2, place_id=True),
                        dict(epoch=2, protocol_version=2)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.post("/disconnect", PLUGIN, unloaded=True, **options)
            self.assertEqual(self.owner(), before)
        self.post("/disconnect", PLUGIN, epoch=2, unloaded=True)
        with self.assertRaisesRegex(ValueError, "session ended"):
            self.post("/heartbeat", PLUGIN, epoch=3)

    def test_play_and_then_edit_need_a_new_inventory(self):
        self.snapshot(PLUGIN, self.record())
        self.post("/heartbeat", PLUGIN, epoch=1, mode="Play")
        with self.assertRaisesRegex(ValueError, "already active"):
            self.contender("other")
        with self.assertRaisesRegex(ValueError, "Edit mode"):
            self.contender("other", mode="Play")
        with self.assertRaisesRegex(ValueError, "Stale observer epoch"):
            self.post("/disconnect", PLUGIN, unloaded=True)
        self.assertTrue(self.post("/heartbeat", PLUGIN, epoch=2)["snapshot_required"])
        self.assertEqual(self.info()["editable_scripts"], 0)
        self.snapshot(PLUGIN, self.record(), epoch=2)
        self.assertEqual(self.info()["state"], "ready")

    def test_expired_start_with_same_snapshot_id_cannot_revive_complete_inventory(self):
        self.post("/snapshot/start", count=0, snapshot_id="same")
        self.post("/snapshot/finish", snapshot_id="same")
        self.clock.time.return_value += 21
        self.post("/snapshot/start", count=0, snapshot_id="same")
        self.assertEqual(self.info()["state"], "refreshing")
        self.assertTrue(self.post("/heartbeat")["snapshot_required"])

    def test_busy_owner_does_not_lose_its_place_to_another_plugin(self):
        self.snapshot(PLUGIN)
        self.clock.time.return_value += 19
        self.ws.note_busy_request("/heartbeat", dict(place_id=1, session=PLUGIN, epoch=0,
                                                     protocol_version=3, request_id="busy"))
        self.clock.time.return_value += 2
        with self.assertRaisesRegex(ValueError, "already active"):
            self.contender("second")


class ObserverExit(HandoffCase):
    def setUp(self):
        super().setUp()
        self.snapshot(TC, self.record())
        self.assertTrue(self.contender()["retry"])

    def test_terminal_proof_works_without_goodbye_or_automatic_reconnect(self):
        self.ws.config["auto_reconnect"] = False
        self.terminal()
        self.schedule.tick()
        self.assertEqual(self.owner()["heartbeat"], 0)
        self.assertEqual(self.identity.call_args_list, [call(42), call(42)])
        with self.assertRaisesRegex(ValueError, "session ended"):
            self.post("/heartbeat")
        self.assertNotIn("retry", self.contender())
        self.assertEqual(self.info()["state"], "refreshing")

    def test_wrong_evidence_or_ambiguous_process_keeps_owner(self):
        before = self.owner()
        for options in (dict(epoch=1), dict(session="tc2a1234-s2"), dict(pid=43), dict(place_id=2),
                        dict(alias="hub"), dict(mode="Play"), dict(exit_reason="panic"), dict(ended=999),
                        dict(ended=1003), dict(started=1001), dict(lifetime_lock=1), dict(exit_code=True)):
            with self.subTest(options=options):
                self.terminal(**options)
                self.ws._verify_handoff("main")
                self.assertEqual(self.owner(), before)
        self.terminal(state="studio-open", exit_reason="studio_open", exit_code=4)
        for identity in ((None, None), ("other", 1001), ("studioworkflow-tc.exe", 950)):
            self.identity.return_value = identity
            self.ws._verify_handoff("main")
            self.assertEqual(self.owner(), before)
        self.identity.return_value = None
        with patch.object(bridge, "lock_file", side_effect=BlockingIOError):
            self.schedule.tick()
        self.assertEqual(self.owner(), before)
        self.ws._verify_handoff("main")
        self.assertEqual(self.owner()["heartbeat"], 0)

    def test_reused_or_unreadable_pid_under_lock_blocks_handoff(self):
        self.terminal()
        before = self.owner()
        for identity in (("other", 1002), (None, None), ("studioworkflow-tc.exe", None)):
            with self.subTest(identity=identity):
                self.identity.side_effect = [None, identity]
                self.ws._verify_handoff("main")
                self.assertEqual(self.owner(), before)

    def test_windows_strict_probe_under_lock_fails_closed_on_lookup_errors(self):
        self.terminal()
        before = self.owner()
        with patch.object(bridge, "sys", platform="win32"):
            for second in (True, studio._StudioUnsafe("access denied")):
                self.windows_alive.reset_mock()
                self.windows_alive.side_effect = [False, second]
                self.ws._verify_handoff("main")
                self.assertEqual(self.owner(), before)
                self.assertEqual(self.windows_alive.call_args_list, [call(42, strict=True)] * 2)

    def test_new_owner_between_probe_and_commit_is_preserved(self):
        self.terminal()

        def change_owner(pid):
            self.post("/disconnect")
            self.snapshot("other", self.record())

        self.identity.side_effect = change_owner
        self.ws._verify_handoff("main")
        self.assertEqual(self.owner()["session"], "other")
        self.assertEqual(self.info()["state"], "ready")

    def test_old_terminal_before_new_contact_does_not_release_owner(self):
        self.terminal()
        self.post("/heartbeat")
        self.schedule.tick()
        self.assertEqual(self.info()["state"], "ready")
        self.assertEqual(self.owner()["session"], TC)

    def test_abandoned_contender_does_not_poll_forever(self):
        self.terminal()
        self.clock.monotonic.return_value += 12
        self.schedule.tick()
        self.identity.assert_not_called()
        self.assertEqual(self.owner()["session"], TC)


class Delivery(HandoffCase):
    def test_late_result_and_cached_job_and_chunk_cannot_cross_ownership(self):
        self.snapshot(TC, self.record())
        self.local("return 2\n")
        job = self.ws.queue_apply("main", self.path)["id"]
        self.assertEqual(self.post("/heartbeat", request_id="delivery")["operations"][0]["id"], job)
        chunk = dict(request_id="chunk", id=job, position=1)
        self.post("/operation/chunk", **chunk)
        self.post("/disconnect", request_id="bye")
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        self.snapshot(PLUGIN, self.record())
        self.post("/disconnect", request_id="bye")
        for route, options in (("/heartbeat", dict(request_id="delivery")), ("/operation/chunk", chunk)):
            with self.assertRaisesRegex(ValueError, "complete snapshot"):
                self.post(route, **options)
        self.assertTrue(self.post("/operation/result", id=job, outcome="applied")["terminal"])
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        self.assertEqual(self.post("/heartbeat", PLUGIN)["operations"], [])
        with self.assertRaises(bridge.ApplyConflict):
            self.ws.queue_apply("main", self.path)
        self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 2\n")

    def test_ambiguous_equal_source_cannot_turn_unknown_delivery_into_success(self):
        self.snapshot(TC, self.record())
        self.local("return 2\n")
        job = self.ws.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        self.post("/disconnect")
        for metadata in ({"ambiguous": True, "instance_id": "identity-1"}, {}):
            self.snapshot(PLUGIN, dict(self.record("return 2\n"), metadata=metadata))
            self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        self.snapshot(PLUGIN, self.record("return 2\n"))
        self.assertEqual(self.ws.operation(job)["state"], "superseded")
        self.assertNotIn("confirmed_sha256", self.ws.operation(job))

    def test_pause_holds_and_local_history_survive_a_handoff(self):
        other = "Folder/Held.luau"
        self.snapshot(TC, self.record(), self.record(path=other))
        self.ws.checkout("main", other)
        self.local("return 2\n")
        job = self.ws.queue_apply("main", self.path)["id"]
        self.ws.set_outbound_paused(True, "review", "main")
        self.post("/disconnect")
        self.snapshot(PLUGIN, self.record("return 3\n"), self.record(path=other))
        heartbeat = self.post("/heartbeat", PLUGIN)
        self.assertTrue(heartbeat["outbound_paused"])
        self.assertEqual(heartbeat["operations"], [])
        self.assertEqual(self.ws.operation(job)["result"]["delivery"], "not_delivered")
        with self.ws.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM leases WHERE path=?", (other,)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM history WHERE source=?", ("return 2\n",)).fetchone())
        self.ws.set_outbound_paused(False, place="main")
        with self.assertRaises(bridge.ApplyConflict):
            self.ws.queue_apply("main", self.path)


class CachedReadiness(HandoffCase):
    def setUp(self):
        super().setUp()
        self.snapshot(TC, self.record())

    def idle(self):
        return self.post("/heartbeat", request_id="idle")

    def test_empty_replay_observes_peer_pause_without_delivering_new_work(self):
        idle = self.idle()
        self.assertNotIn("_inventory_id", idle)
        self.assertTrue(idle["complete"])
        self.local("return 2\n")
        job = self.ws.queue_apply("main", self.path)["id"]
        peer = bridge.Workspace(self.root)
        self.addCleanup(peer.close)
        before = self.owner()
        self.clock.time.return_value += 1
        for scope in ("main", None):
            peer.set_outbound_paused(True, "review", scope)
            self.assertEqual(self.idle(), dict(idle, outbound_paused=True, pause_reason="review"))
            peer.set_outbound_paused(False, place=scope)
            self.assertEqual(self.idle(), idle)
        self.assertEqual(self.owner(), before)
        self.assertEqual(self.ws.operation(job)["state"], "queued")
        self.assertEqual(self.post("/heartbeat")["operations"][0]["id"], job)

    def test_blocked_receipt_never_becomes_ready_on_replay(self):
        self.ws.set_outbound_paused(True, "review")
        paused = self.idle()
        self.ws.set_outbound_paused(False)
        self.assertEqual(self.idle(), paused)
        self.assertFalse(self.post("/heartbeat")["outbound_paused"])

    def test_administrative_reset_invalidates_empty_and_snapshot_receipts(self):
        self.post("/snapshot/start", count=0, snapshot_id="reset")
        finish = dict(snapshot_id="reset", request_id="finish")
        self.post("/snapshot/finish", **finish)
        self.idle()
        self.ws.set_outbound_paused(True, "review")
        self.ws.invalidate_sessions("main")
        before = self.owner()
        response = self.idle()
        self.assertTrue(response["snapshot_required"])
        self.assertFalse(response["complete"])
        self.assertTrue(response["outbound_paused"])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.post("/snapshot/finish", **finish)
        self.assertEqual(self.owner(), before)

    def test_same_epoch_replacement_even_without_client_snapshot_ids(self):
        for first, second in (("a", "b"), ("", "")):
            with self.subTest(first=first):
                self.post("/snapshot/start", count=0, snapshot_id=first)
                self.post("/snapshot/finish", snapshot_id=first, request_id="finish-" + first)
                receipt = dict(request_id="idle-" + first)
                self.assertTrue(self.post("/heartbeat", **receipt)["complete"])
                self.post("/snapshot/start", count=0, snapshot_id=second)
                self.assertTrue(self.post("/heartbeat", **receipt)["snapshot_required"])
                self.post("/snapshot/finish", snapshot_id=second)
                before = self.owner()
                self.assertFalse(self.post("/heartbeat", **receipt)["complete"])
                with self.assertRaisesRegex(ValueError, "stale"):
                    self.post("/snapshot/finish", snapshot_id=first, request_id="finish-" + first)
                self.assertEqual(self.owner(), before)
                self.assertTrue(self.post("/heartbeat")["complete"])

    def test_play_in_the_same_epoch_does_not_replay_edit_readiness(self):
        self.idle()
        self.post("/heartbeat", mode="Play")
        before = self.owner()
        self.assertTrue(self.idle()["snapshot_required"])
        self.assertFalse(self.idle()["complete"])
        self.assertEqual(self.owner(), before)

    def test_protocol_change_and_timeout_do_not_refresh_the_receipt(self):
        self.idle()
        before = self.owner()
        self.ws.config["minimum_observer_protocol"] = 4
        self.assertTrue(self.idle()["restart_required"])
        self.clock.time.return_value += self.ws.config["heartbeat_timeout_seconds"]
        self.assertTrue(self.idle()["snapshot_required"])
        self.assertFalse(self.idle()["complete"])
        self.assertEqual(self.owner(), before)

    def test_pre_upgrade_receipt_without_inventory_proof_cannot_authorize(self):
        old = self.idle()
        with self.ws.connect() as db:
            db.execute("UPDATE request_results SET response=? WHERE request_id='idle'", (json.dumps(old),))
        self.assertFalse(self.idle()["complete"])
        self.assertTrue(self.idle()["snapshot_required"])
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET inventory_id='' WHERE place='main'")
            db.execute("UPDATE request_results SET response=? WHERE request_id='idle'",
                       (json.dumps(dict(old, _inventory_id="")),))
        self.assertFalse(self.idle()["complete"])
        self.assertTrue(self.idle()["snapshot_required"])

    def test_cached_delivery_requires_its_original_inventory_and_unpaused_writes(self):
        self.local("return 2\n")
        job = self.ws.queue_apply("main", self.path)["id"]
        delivery = self.post("/heartbeat", request_id="delivery")
        self.assertEqual(self.post("/heartbeat", request_id="delivery"), delivery)
        chunk = dict(id=job, position=1, request_id="part")
        self.post("/operation/chunk", **chunk)
        self.ws.set_outbound_paused(True, "review")
        for route, request in (("/heartbeat", dict(request_id="delivery")), ("/operation/chunk", chunk)):
            with self.assertRaisesRegex(ValueError, "paused"):
                self.post(route, **request)
        self.ws.set_outbound_paused(False)
        self.snapshot(TC, self.record())
        for route, request in (("/heartbeat", dict(request_id="delivery")), ("/operation/chunk", chunk)):
            with self.assertRaisesRegex(ValueError, "complete snapshot"):
                self.post(route, **request)
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        self.assertEqual(self.post("/heartbeat")["operations"], [])

    def test_read_only_export_replay_cannot_bypass_pause_for_direct_writes(self):
        with self.ws.connect() as db:
            db.execute("""INSERT INTO package_exports(id,place,package_id,state,created)
                VALUES('read','main','7','requested',?)""", (self.clock.time.return_value,))
        request = dict(request_id="export", package_exports=True)
        original = self.post("/heartbeat", **request)
        self.assertTrue(original["package_exports"])
        self.ws.set_outbound_paused(True, "review")
        self.assertEqual(self.post("/heartbeat", **request),
                         dict(original, outbound_paused=True, pause_reason="review"))

    def test_late_goodbye_and_higher_epoch_cannot_resurrect_a_retired_owner(self):
        self.idle()
        self.post("/disconnect")
        self.snapshot(PLUGIN, self.record())
        before = self.owner()
        self.assertTrue(self.post("/disconnect")["ignored"])
        with self.assertRaises(ValueError):
            self.idle()
        self.assertEqual(self.owner(), before)
        self.post("/disconnect", PLUGIN, unloaded=True)
        with self.assertRaisesRegex(ValueError, "session ended"):
            self.post("/snapshot/start", count=0, snapshot_id="late", epoch=10)
        self.assertEqual(self.info()["state"], "offline")


class Maintenance(HandoffCase):
    def test_epoch_and_play_wake_only_the_affected_place(self):
        self.snapshot(PLUGIN)
        self.schedule.tick()
        self.recovery.reset_mock()
        self.post("/heartbeat", PLUGIN, epoch=1, mode="Play")
        self.schedule.tick()
        self.post("/heartbeat", PLUGIN, epoch=1, mode="Play")
        self.schedule.tick()
        self.recovery.tick.assert_called_once_with("main")

    def test_recovery_sees_only_committed_changes_and_no_replayed_events(self):
        self.snapshot()
        self.schedule.tick()
        self.post("/disconnect")
        self.contender()
        self.schedule.tick()
        self.post("/snapshot/batch", PLUGIN, snapshot_id="incoming", scripts=[self.record()])
        self.schedule.tick()
        self.post("/snapshot/finish", PLUGIN, snapshot_id="incoming", request_id="done")
        self.schedule.tick()
        self.post("/snapshot/finish", PLUGIN, snapshot_id="incoming", request_id="done")
        self.schedule.tick()
        self.ws.maintenance_wake.clear()
        self.post("/disconnect", PLUGIN, unloaded=True)
        self.assertTrue(self.ws.maintenance_wake.is_set())
        self.schedule.tick()
        self.assertEqual(self.recovery.tick.call_args_list, [call("main")] * 4)
        self.audit.assert_not_called()

    def test_deadlines_are_private_clamped_and_bounded(self):
        self.ws.reconnect_status["main"] = {"state": "verifying_exit", "next_check_monotonic": 3.0}
        self.ws._signal_recovery("main")
        self.schedule.tick()
        self.assertEqual(self.info()["auto_reconnect"], {"state": "verifying_exit"})
        self.assertEqual(self.schedule.timeout(20.0), 0.25)
        for _ in range(12):
            self.clock.monotonic.return_value += 0.25
            self.schedule.tick()
        self.assertEqual(self.recovery.tick.call_count, 1 + bridge.RECOVERY_EXTRA_TICKS)
        self.assertFalse(self.schedule.due)
        self.audit.assert_not_called()

    def test_invalid_deadlines_do_not_drive_a_loop(self):
        for deadline in (None, True, "soon", float("inf"), float("nan")):
            self.ws.reconnect_status["main"] = dict(state="monitoring", next_check_monotonic=deadline)
            self.ws._signal_recovery("main")
            self.schedule.tick()
            self.assertFalse(self.schedule.due)
        self.clock.monotonic.return_value += 5
        self.schedule.tick()
        self.assertEqual(self.audit.call_count, 2)
