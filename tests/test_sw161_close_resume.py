"""Synthetic clocks, disposable indexes and mocked process identities only."""

import json
import subprocess
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_sw160_bridge as fixtures
from studioworkflow import bridge, bridge_recovery as recovery, mcp, studio_lifecycle


class ResumeCase(fixtures.PluginCase):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000
        self.clock = self.enterContext(patch.object(recovery, "time", wraps=time))
        self.enterContext(patch.object(bridge, "time", self.clock))
        self.enterContext(patch.object(studio_lifecycle, "_owner_started", return_value=None))
        self.platform = self.enterContext(patch.object(recovery, "sys", platform="win32"))
        self.enterContext(patch.object(recovery, "_supported", return_value=True))
        self.images = {42: ("studioworkflow-tc.exe", self.now - 20)}
        self.identity = self.enterContext(patch.object(recovery, "_identity", side_effect=self.images.get))
        self.enterContext(patch.object(mcp, "process_identity", side_effect=self.images.get))
        self.studios = self.enterContext(patch.object(recovery, "_studios", return_value=set()))
        self.verify = self.enterContext(patch.object(recovery, "_verified_observer", return_value="verified"))
        self.spawn = self.enterContext(patch.object(mcp, "spawn"))
        self.child = self.spawn.return_value
        self.child.poll.return_value = None
        self.child.pid = 43
        self.record_path = self.ws.state / "tc-main.json"
        self.lock = self.ws.state / "tc-main.observer.lock"
        self.lock.touch()
        self.tc = dict(alias="main", place_id=1, lifetime_lock=True, pid=42, started=self.now - 20,
                       exe="studioworkflow-tc.exe", epoch=2, session="tc2a1234-s1", mode="edit", state="live")
        self.at(-15)
        self.recovery = recovery.Recovery(self.ws)

    def at(self, offset):
        self.clock.time.return_value = self.now + offset
        self.clock.monotonic.return_value = 100.0 + offset

    def tick(self, offset):
        self.at(offset)
        self.recovery.tick("main")

    def status(self, **changes):
        self.record_path.write_text(json.dumps(self.tc | changes))

    def previous(self):
        self.at(-10)
        self.session = self.tc["session"]
        self.status()
        self.snapshot()
        self.tick(-9)
        self.assertIn("main", self.recovery.previous)
        self.at(-1)
        self.post("/disconnect")

    def terminal(self, **changes):
        self.images.pop(42, None)
        fields = dict(state="handed-over-to-studio", exit_code=3, exit_reason="duplicate_login", ended=self.now - 1)
        self.status(**(fields | changes))

    def plugin(self, *, full=True):
        self.at(0)
        self.session = "plugin-a"
        name = "RobloxStudio" if self.platform.platform == "darwin" else "RobloxStudioBeta.exe"
        self.images[17] = (name, self.now - 2)
        self.studios.return_value = {17}
        if full:
            self.snapshot()
        else:
            self.post("/snapshot/start", snapshot_id="short", count=0)
        self.tick(0)

    def arm(self):
        self.previous()
        self.terminal()
        self.plugin()
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "monitoring")

    def exit(self):
        self.images.pop(17, None)
        self.studios.return_value = set()

    def unload(self):
        self.post("/disconnect", unloaded=True)
        self.exit()

    def refused(self):
        self.tick(1)
        self.tick(40)
        self.spawn.assert_not_called()
        self.assertNotIn("main", self.recovery.watches)


class Resume(ResumeCase):
    def test_manual_open_and_immediate_exit_connect_only_on_new_complete_snapshot(self):
        self.arm()
        self.unload()
        self.tick(0.01)
        self.spawn.assert_called_once_with(["verified", "--root", str(self.ws.root), "--place", "main"],
                                           subprocess.DEVNULL)
        self.session = "tc2b1234-s1"
        self.images[43] = ("studioworkflow-tc.exe", self.now + 0.02)
        self.status(pid=43, session=self.session, started=self.now + 0.03)
        self.at(0.04)
        self.post("/snapshot/start", snapshot_id="new", count=0)
        self.tick(0.05)
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "joining")
        self.post("/snapshot/finish", snapshot_id="new")
        self.tick(0.06)
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "connected")
        self.assertFalse(self.recovery.joining)
        self.spawn.assert_called_once()

    def test_short_open_binds_at_start_then_sees_finish_and_unload_together(self):
        self.previous()
        self.terminal()
        self.plugin(full=False)
        self.at(0.1)
        self.post("/snapshot/finish", snapshot_id="short")
        self.unload()
        self.tick(0.2)
        self.spawn.assert_called_once()

    def test_no_complete_plugin_snapshot(self):
        self.previous()
        self.terminal()
        self.plugin(full=False)
        self.unload()
        self.refused()

    def test_status_and_observer_exit_after_plugin(self):
        self.previous()
        self.plugin()
        self.unload()
        self.tick(0.1)
        self.spawn.assert_not_called()
        self.assertGreater(self.ws.reconnect_status["main"]["next_check_monotonic"], 100.1)
        self.terminal(ended=self.now + 0.2)
        self.tick(0.7)
        self.spawn.assert_called_once()

    def test_alive_observer_is_never_replaced(self):
        self.previous()
        self.plugin()
        self.unload()
        self.refused()

    def test_plugin_alone_does_not_join_even_with_terminal_status(self):
        self.terminal()
        self.plugin()
        self.unload()
        self.refused()
        self.studios.assert_not_called()

    def test_initial_studio_open_refusal_is_not_a_session(self):
        self.terminal(session="tc2a1234-s0", epoch=0, state="studio-open", exit_reason="studio_open", exit_code=4)
        self.plugin()
        self.unload()
        self.refused()

    def test_restart_does_not_inherit_a_handoff(self):
        self.arm()
        self.at(0.1)
        self.recovery = recovery.Recovery(self.ws)
        self.post("/heartbeat")
        self.tick(0.2)
        self.unload()
        self.refused()

    def test_already_complete_reply_after_restart_is_not_a_new_tc_inventory(self):
        self.at(-10)
        self.session = self.tc["session"]
        self.post("/snapshot/start", count=0, snapshot_id="earlier")
        self.post("/snapshot/finish", snapshot_id="earlier")
        self.at(-9)
        self.recovery = recovery.Recovery(self.ws)
        self.at(-8)
        self.assertTrue(self.post("/snapshot/finish", snapshot_id="earlier")["complete"])
        self.at(-1)
        self.post("/disconnect")
        self.terminal()
        self.plugin()
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "no_previous_observer")
        self.unload()
        self.refused()

    def test_old_terminal_predates_studio(self):
        self.previous()
        self.terminal(ended=self.now - 8)
        self.plugin()
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "stale_handoff")
        self.unload()
        self.refused()

    def test_epoch_change_during_unload(self):
        self.arm()
        with self.assertRaisesRegex(ValueError, "Stale observer epoch"):
            self.post("/disconnect", unloaded=True, epoch=3)
        self.assertEqual(recovery._session(self.ws, "main")["epoch"], 2)
        self.post("/heartbeat", epoch=3)
        self.post("/disconnect", unloaded=True, epoch=3)
        self.exit()
        self.refused()

    def play(self):
        self.arm()
        self.at(0.1)
        self.post("/heartbeat", mode="Play", epoch=3)
        self.tick(0.2)
        self.assertNotIn("main", self.recovery.watches)
        self.assertIn("main", self.recovery.suspended)
        self.spawn.assert_not_called()

    def fresh_edit(self, epoch=4):
        self.at(0.3)
        self.post("/snapshot/start", count=0, snapshot_id="fresh", epoch=epoch)
        self.tick(0.4)
        self.assertNotIn("main", self.recovery.watches)
        self.at(0.5)
        return self.post("/snapshot/finish", snapshot_id="fresh", epoch=epoch)

    def advancing_clock(self):
        def read():
            self.clock.monotonic.return_value += 0.001
            self.clock.time.return_value += 0.001
            return self.clock.time.return_value
        self.clock.time.side_effect = read

    def during_read(self, marker, action):
        # Run a real request on a second connection before SQLite takes its read snapshot.
        fired = []
        def trace(sql):
            if not fired and marker in sql:
                fired.append(False)
                action()
                fired[0] = True

        self.ws.pool_connections(1)
        try:
            with self.ws.connect() as db:
                db.set_trace_callback(trace)
            self.recovery.tick("main")
        finally:
            self.ws.close()
        self.assertEqual(fired, [True])

    def test_moving_clock_finish_receipt_matches_heartbeat_without_another_request(self):
        self.play()
        self.advancing_clock()
        public = self.fresh_edit()
        row = recovery._session(self.ws, "main")
        with self.ws.connect() as db:
            created, response = db.execute("""SELECT created,response FROM request_results WHERE place='main'
                AND session='plugin-a' AND epoch=4 AND endpoint='/snapshot/finish'""").fetchone()
        self.assertLess(row["last_snapshot"], created)
        self.assertEqual(created, row["heartbeat"])
        self.assertEqual(public, dict(ok=True, scripts=0, snapshot_id="fresh", epoch=4))
        self.assertRegex(row["inventory_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(json.loads(response), dict(public, _inventory_id=row["inventory_id"]))
        self.recovery.tick("main")
        self.assertEqual(self.recovery.watches["main"].heartbeat, created)
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.recovery.tick("main")
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "joining")
        self.spawn.assert_called_once()

    def test_moving_clock_tc_finish_and_plugin_contact_between_ticks(self):
        self.advancing_clock()
        self.at(-10)
        self.session = self.tc["session"]
        self.snapshot()
        previous = recovery._session(self.ws, "main")["heartbeat"]
        self.at(-1)
        self.post("/disconnect")
        self.terminal()
        self.at(0)
        self.session = "plugin-a"
        self.images[17] = ("RobloxStudioBeta.exe", self.now - 2)
        self.studios.return_value = {17}
        self.snapshot()
        self.recovery.tick("main")
        watch = self.recovery.watches["main"]
        self.assertEqual(watch.previous_at, previous)
        self.assertLess(previous, watch.first_contact)
        self.assertLess(watch.first_contact, watch.heartbeat)
        self.unload()
        self.recovery.tick("main")
        self.spawn.assert_called_once()

    def test_finish_and_unload_committed_during_tick_are_not_future_receipts(self):
        self.play()
        self.advancing_clock()
        self.at(0.3)
        self.post("/snapshot/start", count=0, snapshot_id="fresh", epoch=4)
        self.tick(0.4)
        self.during_read("FROM sessions WHERE place=", lambda: self.post(
            "/snapshot/finish", snapshot_id="fresh", epoch=4))
        self.assertEqual(self.recovery.watches["main"].epoch, 4)

        def close():
            self.post("/disconnect", unloaded=True, epoch=4)
            self.exit()

        self.during_read("FROM sessions WHERE place=", close)
        self.spawn.assert_called_once()

    def test_receipt_lookup_time_counts_towards_unload_expiry(self):
        self.arm()
        self.advancing_clock()
        self.unload()
        self.at(9)
        self.during_read("endpoint='/disconnect'", lambda: self.at(11))
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "stale_unload")
        self.spawn.assert_not_called()

    def test_finish_replay_and_new_request_do_not_replace_original_proof(self):
        self.play()
        self.advancing_clock()
        self.at(0.3)
        self.post("/snapshot/start", count=0, snapshot_id="fresh", epoch=4)
        fields = dict(snapshot_id="fresh", epoch=4, request_id="finish")
        first = self.post("/snapshot/finish", **fields)
        self.assertEqual(first, dict(ok=True, scripts=0, snapshot_id="fresh", epoch=4))
        snapshot = recovery._session(self.ws, "main")
        self.assertEqual(self.post("/snapshot/finish", **fields), first)
        self.assertEqual(recovery._session(self.ws, "main")["heartbeat"], snapshot["heartbeat"])
        with self.assertRaisesRegex(ValueError, "different content"):
            self.post("/snapshot/finish", **dict(fields, snapshot_id="other"))
        repeat = self.post("/snapshot/finish", **dict(fields, request_id="again"))
        self.assertIs(repeat["complete"], True)
        current = recovery._session(self.ws, "main")
        self.assertEqual(current["last_snapshot"], snapshot["last_snapshot"])
        self.assertGreater(current["heartbeat"], snapshot["heartbeat"])
        self.recovery.tick("main")
        self.assertEqual(self.recovery.watches["main"].heartbeat, current["heartbeat"])
        self.spawn.assert_not_called()

    def replace_edit_same_tick(self):
        before = recovery._session(self.ws, "main")
        self.post("/heartbeat", snapshot_incomplete=True, epoch=4)
        self.post("/snapshot/start", count=0, snapshot_id="fresh", epoch=4)
        self.post("/snapshot/finish", snapshot_id="fresh", epoch=4, request_id="replacement")
        current = recovery._session(self.ws, "main")
        self.assertNotEqual(current["inventory_id"], before["inventory_id"])
        for key in ("session", "epoch", "snapshot_id", "last_snapshot", "heartbeat"):
            self.assertEqual(current[key], before[key])
        return current["inventory_id"]

    def test_current_receipt_rearms_with_reused_snapshot_id_and_timestamp(self):
        self.play()
        self.fresh_edit()
        current = self.replace_edit_same_tick()
        self.tick(0.6)
        self.assertEqual(self.recovery.watches["main"].inventory_id, current)
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.tick(0.7)
        self.spawn.assert_called_once()

    def test_previous_receipt_cannot_rearm_with_reused_snapshot_id_and_timestamp(self):
        self.play()
        self.fresh_edit()
        self.replace_edit_same_tick()
        with self.ws.connect() as db:
            removed = db.execute("""DELETE FROM request_results WHERE place='main' AND session='plugin-a'
                AND epoch=4 AND endpoint='/snapshot/finish' AND request_id='replacement'""")
            self.assertEqual(removed.rowcount, 1)
        self.tick(0.6)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "unverified_refresh")
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_legacy_finish_cannot_borrow_proof_from_another_place_session_or_epoch(self):
        self.play()
        self.fresh_edit()
        with self.ws.connect() as db:
            db.executemany("""INSERT INTO request_results
                SELECT ?,?,?,request_id,endpoint,request_hash,response,created FROM request_results
                WHERE place='main' AND session='plugin-a' AND epoch=4 AND endpoint='/snapshot/finish'""",
                [("other", self.session, 4), ("main", "plugin-b", 4), ("main", self.session, 5)])
            db.execute("""UPDATE request_results SET response=json_remove(response,'$._inventory_id')
                WHERE place='main' AND session='plugin-a' AND epoch=4 AND endpoint='/snapshot/finish'""")
        self.tick(0.6)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "unverified_refresh")
        self.assertNotIn("main", self.recovery.watches)
        self.spawn.assert_not_called()

    def test_same_tick_replacement_during_probe_requires_new_process_proof(self):
        self.play()
        self.fresh_edit()

        def replace_inventory():
            self.replace_edit_same_tick()
            return {17}

        self.studios.side_effect = replace_inventory
        self.recovery.tick("main")
        self.studios.side_effect = None
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "unverified_refresh")
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_unload_cannot_reuse_binding_after_same_tick_replacement(self):
        self.play()
        self.fresh_edit()
        self.recovery.tick("main")
        self.assertIn("main", self.recovery.watches)
        self.replace_edit_same_tick()
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_inventory_invalidated_during_process_probe_cannot_rearm_on_old_finish(self):
        self.play()
        self.advancing_clock()
        self.fresh_edit()

        def invalidate():
            self.post("/heartbeat", snapshot_incomplete=True, epoch=4)
            return {17}

        self.studios.side_effect = invalidate
        self.recovery.tick("main")
        self.studios.side_effect = None
        self.assertNotIn("main", self.recovery.watches)
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_session_replaced_during_probe_cannot_borrow_finish_receipt(self):
        self.play()
        self.advancing_clock()
        self.fresh_edit()

        def replace_owner():
            self.post("/disconnect", unloaded=True, epoch=4)
            self.session = "plugin-b"
            self.post("/snapshot/start", count=0, snapshot_id="fresh", epoch=4)
            self.post("/snapshot/finish", snapshot_id="fresh", epoch=4)
            return {17}

        self.studios.side_effect = replace_owner
        self.recovery.tick("main")
        self.studios.side_effect = None
        self.assertNotIn("main", self.recovery.watches)
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_later_heartbeat_during_probe_keeps_inventory_but_pause_blocks_launch(self):
        self.play()
        self.advancing_clock()
        self.fresh_edit()

        def pause():
            self.ws.set_outbound_paused(True, "maintenance")
            self.post("/heartbeat", epoch=4)
            return {17}

        self.studios.side_effect = pause
        self.recovery.tick("main")
        self.studios.side_effect = None
        self.assertEqual(self.recovery.watches["main"].heartbeat, recovery._session(self.ws, "main")["heartbeat"])
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "paused")

    def test_play_returns_to_same_process_then_joins_once_on_new_edit_inventory(self):
        self.play()
        self.fresh_edit()
        self.tick(0.6)
        self.assertEqual(self.recovery.watches["main"].epoch, 4)
        self.assertNotIn("main", self.recovery.suspended)
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.tick(0.7)
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "joining")
        self.session = "tc2b1234-s1"
        self.images[43] = ("studioworkflow-tc.exe", self.now + 0.71)
        self.status(pid=43, session=self.session, started=self.now + 0.72)
        self.at(0.8)
        self.snapshot()
        self.tick(0.9)
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "connected")
        self.spawn.assert_called_once()

    def test_same_epoch_replacement_snapshot_can_rearm(self):
        self.arm()
        self.fresh_edit(epoch=2)
        self.tick(0.6)
        self.unload()
        self.tick(0.7)
        self.spawn.assert_called_once()

    def test_complete_refresh_between_ticks_requires_fresh_identity(self):
        self.arm()
        self.at(0.1)
        self.post("/heartbeat", mode="Play", epoch=3)
        self.at(0.3)
        self.post("/snapshot/start", count=0, snapshot_id="fresh", epoch=4)
        self.post("/snapshot/finish", snapshot_id="fresh", epoch=4)
        self.tick(0.5)
        self.assertEqual(self.studios.call_count, 2)
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.tick(0.6)
        self.spawn.assert_called_once()

    def test_close_during_play_never_joins(self):
        self.play()
        self.post("/disconnect", mode="Play", epoch=3, unloaded=True)
        self.exit()
        self.refused()
        self.assertNotIn("main", self.recovery.suspended)

    def test_play_cannot_reuse_its_epoch_in_edit(self):
        self.play()
        self.fresh_edit(epoch=3)
        self.tick(0.6)
        self.post("/disconnect", unloaded=True, epoch=3)
        self.exit()
        self.refused()

    def test_exit_before_refresh_identity_is_observed(self):
        self.play()
        self.fresh_edit()
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_refresh_refuses_reused_studio_pid(self):
        self.play()
        self.fresh_edit()
        self.images[17] = ("RobloxStudioBeta.exe", self.now + 0.25)
        self.tick(0.6)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "studio_identity_changed")
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_refresh_refuses_another_plugin_session(self):
        self.play()
        self.post("/disconnect", mode="Play", epoch=3, unloaded=True)
        self.session = "plugin-b"
        self.at(0.3)
        self.snapshot()
        self.tick(0.6)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "session_changed")
        self.unload()
        self.refused()

    def test_refresh_refuses_changed_tc_owner(self):
        self.play()
        self.fresh_edit()
        self.terminal(session="tc2a1234-s2")
        self.tick(0.6)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "handoff_changed")
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_old_finish_receipt_cannot_authorize_refresh(self):
        self.play()
        self.fresh_edit()
        with self.ws.connect() as db:
            db.execute("DELETE FROM request_results WHERE endpoint='/snapshot/finish' AND epoch=4")
        self.tick(0.6)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "unverified_refresh")
        self.post("/disconnect", unloaded=True, epoch=4)
        self.exit()
        self.refused()

    def test_ignored_repeat_cannot_extend_unload_window(self):
        self.arm()
        self.unload()
        self.at(12)
        self.assertTrue(self.post("/disconnect", unloaded=True)["ignored"])
        self.tick(13)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "stale_unload")
        self.spawn.assert_not_called()

    def test_play_unload(self):
        self.arm()
        self.post("/disconnect", unloaded=True, mode="Play")
        self.exit()
        self.refused()

    def test_new_plugin_wins(self):
        self.arm()
        self.unload()
        self.session = "plugin-b"
        self.snapshot()
        self.refused()

    def test_unload_can_be_plugin_disable_and_checks_back_off(self):
        self.arm()
        self.post("/disconnect", unloaded=True)
        self.tick(0)
        first = self.ws.reconnect_status["main"]["next_check_monotonic"]
        self.tick(0.5)
        second = self.ws.reconnect_status["main"]["next_check_monotonic"]
        self.assertGreater(second - 100.5, first - 100)
        self.tick(11)
        self.assertNotIn("next_check_monotonic", self.ws.reconnect_status["main"])
        self.exit()
        self.tick(12)
        self.spawn.assert_not_called()
        self.studios.assert_called_once()

    def test_heartbeat_gap_while_process_alive_never_starts_or_rescans(self):
        self.arm()
        for offset in (1, 5, 20, 60, 120):
            self.tick(offset)
        self.studios.assert_called_once()
        self.spawn.assert_not_called()

    def test_absence_then_process_back(self):
        self.arm()
        self.exit()
        self.tick(4)
        self.images[17] = ("RobloxStudioBeta.exe", self.now + 6)
        self.tick(8)
        self.exit()
        self.tick(31)
        self.spawn.assert_not_called()

    def test_another_window_during_conservative_wait(self):
        self.arm()
        self.exit()
        self.tick(4)
        self.studios.return_value = {18}
        self.tick(8)
        self.studios.return_value = set()
        self.tick(25)
        self.spawn.assert_not_called()

    def test_timeout_does_not_shorten_absence_window_or_scan_for_minutes(self):
        path = self.root / "studio-workflow.json"
        config = json.loads(path.read_text())
        config["heartbeat_timeout_seconds"] = self.ws.config["heartbeat_timeout_seconds"] = 300
        path.write_text(json.dumps(config))
        self.arm()
        self.exit()
        self.tick(4)
        self.tick(100)
        self.studios.assert_called_once()
        self.tick(280)
        self.tick(299)
        self.spawn.assert_not_called()
        self.tick(301)
        self.spawn.assert_called_once()

    def test_supervisor_stop(self):
        self.arm()
        self.unload()
        (self.ws.state / "supervisor.stop").touch()
        self.refused()

    def test_new_window_at_last_check(self):
        self.arm()
        self.unload()
        self.studios.side_effect = [set(), {55}]
        self.refused()
        self.verify.assert_called_once()

    def test_unknown_original_identity(self):
        self.arm()
        self.unload()
        self.images[17] = (None, None)
        self.refused()

    def test_observer_mode_changes_at_last_check(self):
        self.arm()
        self.unload()
        self.verify.side_effect = lambda: self.terminal(mode="read-only") or "verified"
        self.refused()
        self.verify.assert_called_once()

    def test_replaced_place_record_is_rejected(self):
        self.arm()
        self.terminal(place_id=2)
        self.unload()
        self.refused()

    def test_pending_requests_for_another_place_do_not_block(self):
        self.arm()
        self.ws.active_requests.add(("hub", "other", 3, "busy"))
        self.unload()
        self.tick(0.1)
        self.spawn.assert_called_once()

    def test_busy_other_session_of_same_place(self):
        self.arm()
        self.unload()
        self.ws.busy_activity["main", "other", 2] = dict(first=self.now, last=self.now)
        self.refused()

    def test_pause_blocks_without_removing_holds_or_leases(self):
        self.arm()
        self.ws.set_outbound_paused(True, "maintenance")
        with self.ws.connect() as db:
            db.execute("INSERT INTO leases VALUES ('main','held',?)", (self.now,))
        self.unload()
        self.refused()
        with self.ws.connect() as db:
            self.assertEqual(db.execute("SELECT path FROM leases").fetchone()[0], "held")
            self.assertTrue(self.ws.outbound_pause(db, "main")["paused"])
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "paused")

    def test_unsettled_operations_are_preserved(self):
        self.arm()
        self.unload()
        states = ["queued", "delivered", "uncertain", "applied"]
        with self.ws.connect() as db:
            for state in states:
                db.execute("""INSERT INTO operations
                    (id,place,session,path,instance_id,baseline,source,state,created)
                    VALUES(?,'main','plugin-a',?,'a','base','source',?,?)""", (state, state, state, self.now))
        self.refused()
        with self.ws.connect() as db:
            self.assertEqual(dict(db.execute("SELECT id,state FROM operations")), {s: s for s in states})
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "operation_pending")

    def test_conflict_is_preserved(self):
        self.arm()
        self.unload()
        with self.ws.connect() as db:
            db.execute("INSERT INTO autosync(place,path,state,changed_at) VALUES('main','file','blocked',?)",
                       (self.now,))
        self.refused()
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "conflict")
        with self.ws.connect() as db:
            row = db.execute("SELECT state,changed_at FROM autosync WHERE place='main' AND path='file'").fetchone()
            self.assertEqual(tuple(row), ("blocked", self.now))

    def test_managed_close_without_marker(self):
        self.arm()
        self.unload()
        with patch.object(studio_lifecycle, "status", return_value=dict(operation="close", updated_at=self.now)):
            self.refused()
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "managed_close")

    def test_unconfirmed_receipt_stays_blocked(self):
        self.arm()
        self.unload()
        with patch.object(studio_lifecycle, "status", return_value=dict(unconfirmed_receipt=True)):
            self.refused()
        self.verify.assert_not_called()

    def test_stop_during_verification(self):
        self.arm()
        self.unload()
        self.verify.side_effect = lambda: (self.ws.state / "tc-main.stop").touch() or "verified"
        self.refused()

    def test_lock_busy(self):
        self.arm()
        self.unload()
        with patch.object(recovery, "lock_file", side_effect=BlockingIOError):
            self.refused()

    def test_disable_during_monitoring(self):
        self.arm()
        self.unload()
        self.ws.config["auto_reconnect"] = False
        self.tick(0.1)
        del self.ws.config["auto_reconnect"]
        self.refused()
        self.studios.assert_called_once()

    def test_disk_opt_out_during_verification(self):
        self.arm()
        self.unload()
        def disable():
            path = self.root / "studio-workflow.json"
            config = json.loads(path.read_text())
            path.write_text(json.dumps(dict(config, auto_reconnect=False)))
            return "verified"
        self.verify.side_effect = disable
        self.refused()

    def test_unsupported_platform_does_not_probe(self):
        with patch.object(recovery, "_supported", return_value=False):
            self.tick(0)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "unsupported_platform")
        self.studios.assert_not_called()
        self.identity.assert_not_called()

    def test_unverified_binary(self):
        self.arm()
        self.unload()
        self.verify.side_effect = RuntimeError
        self.refused()
        self.verify.assert_called_once()

    def lease(self):
        directory = self.ws.state / "tc-main.users"
        directory.mkdir()
        lease = directory / "75.json"
        raw = json.dumps(dict(pid=75, started=self.now - 50, exe="python"))
        lease.write_text(raw)
        return lease, raw

    def test_lease_preserved_after_resume(self):
        lease, raw = self.lease()
        self.arm()
        self.unload()
        self.tick(0.1)
        self.spawn.assert_called_once()
        self.assertEqual(lease.read_text(), raw)

    def test_lease_released_during_handoff(self):
        lease, _ = self.lease()
        self.arm()
        lease.unlink()
        self.unload()
        self.refused()
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "leases_changed")

    def test_lease_released_while_verifying_package(self):
        lease, _ = self.lease()
        self.arm()
        self.unload()
        self.verify.side_effect = lambda: lease.unlink() or "verified"
        self.refused()
        self.verify.assert_called_once()

    def test_no_binding_to_remaining_process_after_unload(self):
        self.previous()
        self.terminal()
        self.at(0)
        self.session = "plugin-a"
        self.snapshot()
        self.post("/disconnect", unloaded=True)
        self.studios.return_value = {17}
        self.images[17] = ("RobloxStudioBeta.exe", self.now - 20)
        self.tick(0.2)
        self.exit()
        self.refused()
        self.studios.assert_not_called()

    def test_missing_unload_receipt(self):
        self.arm()
        self.unload()
        with self.ws.connect() as db:
            db.execute("DELETE FROM request_results WHERE endpoint='/disconnect'")
        self.refused()

    def test_new_session_during_package_verification(self):
        self.arm()
        self.unload()
        def change_session():
            self.session = "plugin-b"
            self.snapshot()
            return "verified"
        self.verify.side_effect = change_session
        self.refused()
        self.verify.assert_called_once()

    def test_wrong_mode_child_is_not_connected(self):
        self.arm()
        self.unload()
        self.tick(0.1)
        self.session = "tc2b1234-s1"
        self.images[43] = ("studioworkflow-tc.exe", self.now + 0.2)
        self.status(pid=43, session=self.session, started=self.now + 0.2, mode="read-only")
        self.at(0.3)
        self.snapshot()
        self.tick(1)
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "unverified")
        self.spawn.assert_called_once()

    def test_bad_lease_is_never_pruned(self):
        self.arm()
        self.unload()
        directory = self.ws.state / "tc-main.users"
        directory.mkdir()
        lease = directory / "75.json"
        lease.write_text("{}")
        self.refused()
        self.assertEqual(lease.read_text(), "{}")

    def test_no_retry_on_launch_error_or_repeated_ticks(self):
        self.arm()
        self.unload()
        self.spawn.side_effect = OSError
        self.tick(0.1)
        self.tick(1)
        self.tick(30)
        self.spawn.assert_called_once()

    def test_exited_child_is_not_restarted(self):
        self.arm()
        self.unload()
        self.tick(0.1)
        self.child.poll.return_value = self.child.returncode = 4
        self.tick(1)
        self.tick(30)
        self.spawn.assert_called_once()
        self.assertEqual(self.ws.reconnect_status["main"]["state"], "exited")

    def test_mac_identity(self):
        self.platform.platform = "darwin"
        self.tc["exe"] = "studioworkflow-tc"
        self.images[42] = ("studioworkflow-tc", self.now - 20)
        self.arm()
        self.unload()
        self.tick(0.1)
        self.spawn.assert_called_once()


class ProcessList(unittest.TestCase):
    def test_mac_uses_fixed_kernel_names_only(self):
        listing = SimpleNamespace(stdout=b"  1 launchd\n 40 RobloxStudio\n 42 RobloxStudioLau\n", stderr=b"")
        with patch.object(recovery, "sys", platform="darwin"), patch.object(subprocess, "run", return_value=listing) as run:
            self.assertEqual(recovery._studios(), {40, 42})
        run.assert_called_once_with(["/bin/ps", "-xww", "-o", "pid=,ucomm="], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=1, check=True)

    def test_incomplete_mac_listing_is_not_absence(self):
        with patch.object(recovery, "sys", platform="darwin"), patch.object(subprocess, "run") as run:
            for stdout, stderr in ((b"", b""), (b"17\n", b""), (b"1 launchd", b"warning")):
                run.return_value = SimpleNamespace(stdout=stdout, stderr=stderr)
                with self.assertRaises(OSError):
                    recovery._studios()

    def test_windows_includes_launchers(self):
        with patch.object(recovery, "sys", platform="win32"), patch.object(recovery, "windows_pids") as pids:
            recovery._studios()
        self.assertIn("RobloxStudioBeta.exe", pids.call_args.args)
        self.assertIn("RobloxStudioLauncherBeta.exe", pids.call_args.args)
