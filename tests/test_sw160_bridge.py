"""Disposable plugin sessions, retained history and automatic handoff without Studio."""
import itertools
import json
import time
import unittest
from unittest.mock import patch

import test_workflow as fixtures
from studioworkflow import __version__, bridge, bridge_recovery, mcp, studio, studio_lifecycle


class PluginCase(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.enterContext(patch.object(studio, "launch_ages", return_value={}))
        self.requests = itertools.count()
        self.ws = self.workspace
        self.ws.config["port"] = 8647
        self.session = "plugin-a"

    def post(self, route, **fields):
        payload = dict(place_id=1, session=self.session, epoch=2, mode="Edit", protocol_version=3,
                       request_id=str(next(self.requests)))
        return self.ws.receive(route, payload | fields)

    def snapshot(self, *scripts, **options):
        identifier = str(next(self.requests))
        start = self.post("/snapshot/start", count=len(scripts), snapshot_id=identifier, **options)
        if scripts:
            self.post("/snapshot/batch", snapshot_id=identifier, scripts=list(scripts))
        self.post("/snapshot/finish", snapshot_id=identifier)
        return start

    def info(self):
        return self.ws.status("main")["main"]


class PluginIdentities(PluginCase):
    def setUp(self):
        super().setUp()
        self.guid = "ab" * 16
        self.path = f"ReplicatedStorage/Example~g{self.guid}.luau"
        self.script = self.record()
        self.script["metadata"].update(ambiguous=False, script_guid=self.guid)

    def test_guid_capability_is_negotiated_per_snapshot(self):
        reply = self.snapshot(self.script, script_guids=True)
        self.assertIs(reply["script_guids"], True)
        self.assertEqual(self.info()["guid_identified_scripts"], 1)
        self.local("return 2\n")
        self.ws.queue_apply("main", self.path)
        job, = self.post("/heartbeat")["operations"]
        self.assertEqual((job["script_guid"], job["instance_id"], job["session"], job["epoch"]),
                         (self.guid, "identity-1", self.session, 2))
        self.post("/changes", scripts=[dict(self.script, source=job["source"])])
        with self.assertRaisesRegex(ValueError, "GUID-aware"):
            self.snapshot(self.script, script_guids="true")

    def test_duplicate_guid_is_not_a_writable_identity(self):
        other = dict(self.script, path=self.path.replace("Example", "Other"),
                     metadata=dict(self.script["metadata"], instance_id="other"))
        with self.assertRaisesRegex(ValueError, "Duplicate script GUID"):
            self.snapshot(self.script, other, script_guids=True)
        self.assertNotEqual(self.info()["state"], "ready")

    def test_ordinal_only_remains_blocked_even_with_force(self):
        self.path = "ReplicatedStorage/Example~1.luau"
        record = self.record()
        record["metadata"]["ambiguous"] = True
        self.snapshot(record)
        self.assertIn("identity_warning", self.info())
        self.local("return 2\n")
        with self.assertRaises(ValueError):
            self.ws.queue_apply("main", self.path, force=True)

    def test_replaced_target_drops_queued_write(self):
        self.snapshot(self.script, script_guids=True)
        self.local("return 3\n")
        self.ws.queue_apply("main", self.path)
        self.script["metadata"]["instance_id"] = "replacement"
        self.post("/changes", scripts=[self.script])
        self.assertFalse(self.post("/heartbeat")["operations"])

    def test_an_undo_is_not_overwritten_by_the_echo_of_the_write_it_undoes(self):
        for session, epoch in (("plugin-a", 3), ("plugin-b", 2)):
            with self.subTest(session=session):
                self.setUp()
                self.snapshot(self.script, script_guids=True)
                self.local("return 2\n")
                operation = self.ws.queue_apply("main", self.path)["id"]
                self.post("/heartbeat")
                self.local("return 1\n")
                if session != self.session:
                    self.post("/disconnect")
                self.session = session
                fields = dict(epoch=epoch, snapshot_id="again")
                for _ in range(2):
                    self.post("/snapshot/start", count=1, script_guids=True, **fields)
                    self.post("/snapshot/batch", scripts=[dict(self.script, source="return 2\n")], **fields)
                    self.post("/snapshot/finish", **fields)
                    self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 1\n")
                    fields["snapshot_id"] = "once more"
                self.assertEqual(self.ws.operation(operation)["state"], "uncertain")
                self.ws.auto_sync()
                self.assertEqual(self.post("/heartbeat", epoch=epoch)["operations"], [])

    def test_epoch_change_invalidates_dirty_guid(self):
        self.snapshot(self.script, script_guids=True)
        self.local("return 3\n")
        self.post("/heartbeat", mode="Play", epoch=3)
        with self.assertRaises(ValueError):
            self.ws.queue_apply("main", self.path, force=True)
        with self.assertRaisesRegex(ValueError, "Stale observer epoch"):
            self.post("/changes", scripts=[self.script])


class SessionFences(PluginCase):
    def test_plugin_release_is_separate_from_protocol_and_cleared_on_a_new_snapshot(self):
        self.snapshot(plugin_version=__version__)
        self.assertEqual(self.info()["plugin_version"], __version__)
        self.assertEqual(self.info()["protocol_version"], 3)
        for options in ({}, {"plugin_version": "unsafe"}, {"plugin_version": "1.6.0\n"}, {"plugin_version": {}}):
            self.snapshot(**options)
            self.assertNotIn("plugin_version", self.info())
            self.assertEqual(self.info()["state"], "ready")

    def test_unload_preserves_epoch_and_rejects_late_traffic(self):
        self.snapshot()
        self.post("/disconnect", unloaded=True)
        row = bridge_recovery._session(self.ws, "main")
        self.assertEqual((row["heartbeat"], row["epoch"], row["unloaded"]), (0, 2, 1))
        with self.assertRaisesRegex(ValueError, "session ended"):
            self.post("/heartbeat")
        self.session = "new-plugin"
        self.snapshot()
        self.assertEqual(self.info()["state"], "ready")

    def test_closed_marker_only_releases_the_previous_plugin_to_tc(self):
        self.snapshot()
        marker = bridge.closed_marker(self.ws.state, "main")
        marker.write_text(str(time.time() - 60))
        self.session = "tc2a1234-s1"
        with self.assertRaisesRegex(ValueError, "already active"):
            self.snapshot()
        marker.write_text(str(time.time()))
        self.session = "new-plugin"
        with self.assertRaisesRegex(ValueError, "already active"):
            self.snapshot()
        self.session = "tc2a1234-s1"
        self.snapshot()
        marker.write_text(str(time.time()))
        self.session = "tc2a1234-s2"
        with self.assertRaisesRegex(ValueError, "already active"):
            self.snapshot()

    def test_a_clean_contact_clears_the_last_transport_issue(self):
        self.post("/snapshot/start", count=0, snapshot_id="s", plugin_transport_error="timeout")
        self.assertEqual(self.info()["plugin_transport_error"], "timeout")
        self.post("/snapshot/finish", snapshot_id="s")
        self.assertNotIn("timeout", self.info()["reason"])
        self.post("/heartbeat", plugin_transport_error="connect_failed")
        self.assertNotIn("plugin_transport_error", self.info())
        self.post("/heartbeat")
        with self.ws.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT plugin_transport_error,plugin_error_reported FROM sessions")
                                   .fetchone()), (None, None))

    def test_compaction_only_reclaims_known_duplicate_payloads(self):
        self.snapshot()
        old = time.time() - 10 * 86400
        with self.ws.connect() as db:
            self.assertLessEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 3000)
            db.execute("INSERT INTO history VALUES(?,?,?)", (bridge.digest("saved"), "saved", old))
            for name, state, source, session in (("old", "applied", "saved", "old"),
                                                  ("active", "applied", "saved", self.session),
                                                  ("unknown", "uncertain", "saved", "old"),
                                                  ("only", "rejected", "unique", "old")):
                db.execute("""INSERT INTO operations
                    (id,place,session,path,instance_id,baseline,source,state,created,completed_at,observed,source_hash)
                    VALUES(?,?,?,?,?,?,?,?,?,?,1,?)""",
                           (name, "main", session, self.path, "a", "base", source, state, old, old, bridge.digest(source)))
        self.ws.compact_index(time.time())
        with self.ws.connect() as db:
            self.assertEqual(dict(db.execute("SELECT id,source FROM operations")),
                             dict(old="", active="saved", unknown="saved", only="unique"))
            self.assertEqual(db.execute("SELECT source FROM history WHERE hash=?", (bridge.digest("saved"),))
                             .fetchone()[0], "saved")


class Handoff(PluginCase):
    def setUp(self):
        super().setUp()
        now = self.start = time.time()
        self.clock = self.enterContext(patch.object(bridge_recovery, "time", wraps=time))
        self.enterContext(patch.object(bridge, "time", self.clock))
        self.clock.time.return_value = now - 4
        self.recovery = bridge_recovery.Recovery(self.ws)
        self.record_path = self.ws.state / "tc-main.json"
        self.stopped = dict(alias="main", place_id=1, lifetime_lock=True, pid=42, started=now-100, ended=now-1,
                            epoch=2, session="tc2a1234-s1", mode="read-only", state="studio-open",
                            exit_code=4, exit_reason="studio_open")
        self.session = self.stopped["session"]
        self.clock.time.return_value = now - 3
        self.snapshot()
        self.post("/disconnect")
        self.session = "plugin-a"
        self.clock.time.return_value = now
        self.record_path.write_text(json.dumps(self.stopped))
        (self.ws.state / "tc-main.observer.lock").touch()
        self.enterContext(patch.object(bridge_recovery, "_supported", return_value=True))
        self.enterContext(patch.object(bridge_recovery, "sys", platform="win32"))
        self.studios = self.enterContext(patch.object(bridge_recovery, "_studios", return_value={17}))
        self.identity = self.enterContext(patch.object(bridge_recovery, "_identity"))
        self.studio = ("RobloxStudioBeta.exe", now-5)
        self.identity.side_effect = lambda pid: self.studio if pid == 17 else None
        self.enterContext(patch.object(bridge_recovery, "_verified_observer", return_value="verified.exe"))
        self.enterContext(patch.object(studio_lifecycle, "_owner_started", return_value=None))
        self.spawn = self.enterContext(patch.object(mcp, "spawn"))
        self.spawn.return_value.poll.return_value = None
        self.snapshot()

    def tick(self, elapsed):
        self.clock.time.return_value = self.start + elapsed
        self.clock.monotonic.return_value = 10 + elapsed
        self.recovery._tick("main")

    def close(self):
        self.tick(0)
        self.post("/disconnect", unloaded=True)
        self.tick(0.1)
        self.spawn.assert_not_called()
        self.studio = None
        self.studios.return_value = set()

    def test_rejoin_once_after_observed_exit_without_takeover(self):
        self.close()
        self.tick(0.5)
        self.spawn.assert_called_once()
        self.tick(30)
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0],
                         ["verified.exe", "--root", str(self.ws.root), "--place", "main", "--read-only"])
        self.assertEqual(self.info()["auto_reconnect"]["state"], "joining")

    def test_missing_unload_can_recover_only_after_exit(self):
        self.tick(0)
        self.tick(30)
        self.spawn.assert_not_called()
        self.studio = None
        self.studios.return_value = set()
        self.tick(31)
        self.tick(50)
        self.spawn.assert_not_called()
        self.tick(52)
        self.spawn.assert_called_once()

    def test_explicit_close_marker_disarms_recovery(self):
        self.close()
        bridge.closed_marker(self.ws.state, "main").write_text(str(self.start + 0.2))
        self.tick(0.5)
        self.assertEqual(self.info()["auto_reconnect"]["state"], "managed_close")
        self.spawn.assert_not_called()

    def test_ambiguous_studio_never_arms(self):
        self.studios.return_value = {17, 18}
        self.close()
        self.tick(0.5)
        self.assertNotIn("main", self.recovery.watches)
        self.spawn.assert_not_called()

    def test_unknown_exit_never_arms(self):
        self.record_path.write_text(json.dumps(dict(self.stopped, exit_reason="panic")))
        self.recovery.tick("main")
        self.assertNotIn("main", self.recovery.watches)
        self.close()
        self.tick(0.5)
        self.spawn.assert_not_called()

    def test_new_session_and_play_cancel_watch(self):
        self.tick(0)
        self.post("/heartbeat", epoch=3, mode="Play")
        self.tick(2)
        self.assertNotIn("main", self.recovery.watches)
        self.spawn.assert_not_called()

    def test_lifecycle_serializes_against_active_close(self):
        self.close()
        with patch.object(studio_lifecycle, "status", return_value={"active": True}):
            self.tick(0.5)
        self.spawn.assert_not_called()

    def test_reused_pid_cancels_resume(self):
        self.close()
        self.studio = ("Other.exe", self.start + 0.2)
        self.tick(0.5)
        self.assertEqual(self.info()["auto_reconnect"]["reason"], "studio_identity_changed")
        self.spawn.assert_not_called()

    def test_a_pending_request_blocks_resume(self):
        self.close()
        self.ws.active_requests.add(("main", self.session, 2, "later"))
        with self.assertRaisesRegex(ValueError, "pending"):
            self.tick(0.5)
        self.spawn.assert_not_called()

    def test_disabled_never_attempts_process_discovery(self):
        self.ws.config["auto_reconnect"] = False
        self.recovery.tick("main")
        self.studios.assert_not_called()
