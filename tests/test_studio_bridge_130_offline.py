"""Why a place is offline, and an index held by another process, without a Studio."""
from contextlib import contextmanager
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_workflow as fixtures
from studioworkflow import bridge, studio
from studioworkflow.bridge import WorkspaceUnavailable

CONNECT = sqlite3.connect
TIMEOUT = 20  # heartbeat_timeout_seconds of the fixture workspace


def impatient(*args, **kwargs):
    kwargs["timeout"] = 0.05  # seconds; the bridge waits 10 for the write lock
    return CONNECT(*args, **kwargs)


class Offline(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp
    record = fixtures.WorkflowTest.record

    def payload(self, session="a", **fields):
        self.requests = getattr(self, "requests", 0) + 1
        return {"place_id": 1, "session": session, "mode": "Edit", "protocol_version": 3, "epoch": 0,
                "request_id": f"request-{self.requests}", **fields}

    def post(self, route, session="a", **fields):
        return self.workspace.try_receive(route, self.payload(session, **fields))

    def snapshot(self, session="a"):
        self.post("/snapshot/start", session, count=1, snapshot_id="snapshot-1")
        self.post("/snapshot/batch", session, scripts=[self.record()], snapshot_id="snapshot-1")
        return self.post("/snapshot/finish", session, snapshot_id="snapshot-1")

    def session(self, **columns):
        assignments = ",".join(name + "=?" for name in columns)
        with self.workspace.connect() as connection:
            connection.execute(f"UPDATE sessions SET {assignments} WHERE place='main'", tuple(columns.values()))

    def info(self):
        return self.workspace.status("main")["main"]

    def count(self, table):
        with self.workspace.connect() as connection:
            return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def frozen(self):
        """The bridge reads time.time(); the returned list holds the instant it sees."""
        clock = [time.time()]
        patcher = patch("studioworkflow.bridge.time.time", lambda: clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        return clock

    @contextmanager
    def other_process(self):
        """Holds the index write lock as a second bridge process does."""
        connection = CONNECT(self.workspace.database, timeout=0.05, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            with patch("studioworkflow.bridge.sqlite3.connect", impatient):
                yield
        finally:
            connection.close()


class OfflineReasonTest(Offline):
    def test_no_session_is_named_as_such(self):
        info = self.info()
        self.assertEqual((info["state"], info["reason"]), ("offline", "No observer session"))
        self.assertIsNone(info["heartbeat_age_seconds"])

    def test_a_disconnect_is_not_dated_as_an_old_heartbeat(self):
        self.snapshot()
        self.assertEqual(self.info()["state"], "ready")
        self.post("/disconnect")
        info = self.info()
        self.assertEqual(info["state"], "offline")
        self.assertEqual(info["reason"], "Observer disconnected (Studio plugin session ended or was reset)")
        self.assertIsNone(info["heartbeat_age_seconds"])
        self.assertNotIn("heartbeat_age_seconds", self.workspace.status("main", compact=True)["main"])

    def test_a_reset_session_reads_as_disconnected(self):
        self.snapshot()
        self.workspace.set_outbound_paused(True, "test", "main")
        self.workspace.invalidate_sessions("main")
        self.assertTrue(self.info()["reason"].startswith("Observer disconnected"))

    def test_an_expired_plugin_says_how_long_ago_and_in_which_mode(self):
        self.snapshot()
        self.session(heartbeat=time.time() - 57910)
        info = self.info()
        self.assertEqual(info["state"], "offline")
        self.assertEqual(info["reason"], "Observer heartbeat expired (Studio plugin last seen 16 h ago in Edit mode)")
        self.assertAlmostEqual(info["heartbeat_age_seconds"], 57910, delta=5)

    def test_the_team_create_observer_is_told_apart_from_the_plugin(self):
        self.snapshot("tc1f2c18f3a9b2c-s0")
        self.session(heartbeat=time.time() - 150, mode="Play")
        reason = self.info()["reason"]
        self.assertEqual(reason, "Observer heartbeat expired (Team Create observer last seen 2 min ago in Play mode)")
        # wait_synced reads "playing" in a reason as a running Play.
        self.assertNotIn("playing", reason.lower())

    def test_an_unexpected_mode_is_not_repeated(self):
        self.snapshot()
        self.session(heartbeat=time.time() - 150, mode="Edit) and ready")
        self.assertEqual(self.info()["reason"],
                         "Observer heartbeat expired (Studio plugin last seen 2 min ago in unknown mode)")

    def test_studio_close_is_reported_only_when_it_follows_the_last_heartbeat(self):
        self.snapshot()
        seen = time.time() - 300
        self.session(heartbeat=seen)
        marker = bridge.closed_marker(self.workspace.state, "main")
        self.assertEqual(marker, studio.closed_marker(self.workspace, "main"))
        clause = "studio-close confirmed that Studio left the place"
        self.assertNotIn(clause, self.info()["reason"])
        for content, expected in ((repr(seen + 200), True), (repr(seen - 100), False), ("soon", False), ("", False)):
            with self.subTest(content=content):
                marker.write_text(content)
                info = self.info()
                self.assertEqual(info["state"], "offline")
                self.assertEqual(clause in info["reason"], expected)
                self.assertIn("Studio plugin last seen 5 min ago in Edit mode", info["reason"])

    def test_studio_close_says_nothing_about_the_team_create_observer(self):
        self.snapshot("tc1f2c18f3a9b2c-s0")
        self.session(heartbeat=time.time() - 300)
        bridge.closed_marker(self.workspace.state, "main").write_text(repr(time.time()))
        self.assertEqual(self.info()["reason"],
                         "Observer heartbeat expired (Team Create observer last seen 5 min ago in Edit mode)")

    def test_spans_keep_one_unit(self):
        for seconds, expected in ((0.4, "0 s"), (45, "45 s"), (119.9, "119 s"), (120, "2 min"), (150, "2 min"),
                                  (7199, "119 min"), (7200, "2 h"), (57910, "16 h"), (172799, "47 h"),
                                  (172800, "2 d"), (259200, "3 d")):
            with self.subTest(seconds=seconds):
                self.assertEqual(bridge._span(seconds), expected)


class OfflineBarrierTest(Offline):
    def test_hold_is_refused_offline_and_leaves_no_lease(self):
        self.snapshot()
        self.session(heartbeat=time.time() - 60)
        with self.assertRaisesRegex(
                WorkspaceUnavailable,
                r"^Studio offline: Observer heartbeat expired \(Studio plugin last seen \d+ s ago in Edit mode\)$",
        ) as caught:
            self.workspace.checkout("main", self.path)
        details = caught.exception.details
        self.assertEqual((details["code"], details["state"], details["place"]), ("bridge_not_ready", "offline", "main"))
        self.assertEqual(self.count("leases"), 0)
        self.assertEqual(self.count("operations"), 0)

    def test_an_apply_is_not_queued_offline(self):
        self.snapshot()
        fixtures.WorkflowTest.local(self, "return 2\n")
        self.post("/disconnect")
        with self.assertRaisesRegex(WorkspaceUnavailable, "^Studio offline: Observer disconnected"):
            self.workspace.queue_apply("main", self.path)
        self.assertEqual(self.count("operations"), 0)

    def test_wait_ready_stops_at_its_deadline_with_the_reason(self):
        with self.assertRaises(WorkspaceUnavailable) as caught:
            self.workspace.wait_ready("main", 0)
        details = caught.exception.details
        self.assertEqual(str(caught.exception), "Studio offline: No observer session")
        self.assertEqual((details["timed_out"], details["timeout_seconds"], details["heartbeat_age_seconds"]),
                         (True, 0, None))

    def test_wait_ready_does_not_take_an_expired_session_for_ready(self):
        self.snapshot()
        self.session(heartbeat=time.time() - 60)
        started = time.monotonic()
        with self.assertRaisesRegex(WorkspaceUnavailable, "Observer heartbeat expired") as caught:
            self.workspace.wait_ready("main", 0.05)
        self.assertGreaterEqual(time.monotonic() - started, 0.05)
        self.assertTrue(caught.exception.details["timed_out"])

    def test_a_heartbeat_after_expiry_still_needs_a_fresh_snapshot(self):
        clock = self.frozen()
        self.snapshot()
        clock[0] += TIMEOUT + 1
        self.assertEqual(self.info()["state"], "offline")
        reply = self.post("/heartbeat")
        self.assertEqual((reply["complete"], reply["snapshot_required"]), (False, True))
        info = self.info()
        self.assertEqual((info["state"], info["reason"]), ("refreshing", "Waiting for a fresh snapshot"))
        self.assertEqual(info["editable_scripts"], 0)


class IndexBusyTest(Offline):
    def test_a_locked_index_asks_the_observer_to_retry(self):
        self.snapshot()
        heartbeat = self.payload()
        with self.other_process():
            self.assertIsNone(self.workspace.try_receive("/heartbeat", heartbeat))
            with self.assertRaisesRegex(bridge.IndexBusy, "index is busy") as caught:
                self.workspace.receive("/heartbeat", heartbeat)
        self.assertIsInstance(caught.exception, sqlite3.OperationalError)
        self.assertEqual(self.workspace.active_requests, set())
        # Nothing of the request was recorded, so the same request is answered afterwards.
        self.assertEqual(self.count("request_results WHERE endpoint='/heartbeat'"), 0)
        reply = self.workspace.try_receive("/heartbeat", heartbeat)
        self.assertEqual((reply["complete"], reply["snapshot_required"], reply["operations"]), (True, False, []))
        self.assertEqual(self.workspace.try_receive("/heartbeat", heartbeat), reply)

    def test_a_snapshot_request_is_retried_whole(self):
        self.post("/snapshot/start", count=1, snapshot_id="snapshot-1")
        batch = self.payload(scripts=[self.record()], snapshot_id="snapshot-1")
        with self.other_process():
            self.assertIsNone(self.workspace.try_receive("/snapshot/batch", batch))
        self.assertEqual(self.count("staging"), 0)
        self.workspace.try_receive("/snapshot/batch", batch)
        self.assertEqual(self.post("/snapshot/finish", snapshot_id="snapshot-1")["scripts"], 1)
        self.assertEqual(self.info()["state"], "ready")

    def test_a_heartbeat_that_expires_behind_the_lock_keeps_the_inventory(self):
        clock = self.frozen()
        self.snapshot()
        clock[0] += TIMEOUT - 5
        heartbeat = self.payload()
        with self.other_process():
            self.assertIsNone(self.workspace.try_receive("/heartbeat", heartbeat))
        self.assertEqual(self.info()["state"], "ready")

        clock[0] += 6
        info = self.info()
        self.assertEqual(info["state"], "offline")
        self.assertEqual(info["reason"], "Observer heartbeat expired (Studio plugin is calling in, but the local "
                                         "index is busy and its heartbeat cannot be recorded)")
        self.assertEqual(info["heartbeat_age_seconds"], TIMEOUT + 1)
        # Still offline: nothing is checked out or queued on the strength of an unrecorded heartbeat.
        with self.assertRaisesRegex(WorkspaceUnavailable, "^Studio offline: Observer heartbeat expired"):
            self.workspace.checkout("main", self.path)
        self.assertEqual(self.count("leases"), 0)

        reply = self.workspace.try_receive("/heartbeat", heartbeat)
        self.assertEqual((reply["complete"], reply["snapshot_required"]), (True, False))
        info = self.info()
        self.assertEqual((info["state"], info["scripts"], info["editable_scripts"]), ("ready", 1, 1))

    def test_a_lock_met_after_the_heartbeat_expired_does_not_revive_the_session(self):
        clock = self.frozen()
        self.snapshot()
        clock[0] += TIMEOUT + 1
        heartbeat = self.payload()
        with self.other_process():
            self.assertIsNone(self.workspace.try_receive("/heartbeat", heartbeat))
        self.assertIn("index is busy", self.info()["reason"])
        reply = self.workspace.try_receive("/heartbeat", heartbeat)
        self.assertEqual((reply["complete"], reply["snapshot_required"]), (False, True))
        self.assertEqual(self.info()["state"], "refreshing")

    def test_old_lock_evidence_is_not_reported_as_a_live_observer(self):
        clock = self.frozen()
        self.snapshot()
        with self.other_process():
            self.assertIsNone(self.post("/heartbeat"))
        clock[0] += 3 * TIMEOUT
        self.assertEqual(self.info()["reason"],
                         "Observer heartbeat expired (Studio plugin last seen 60 s ago in Edit mode)")
        reply = self.post("/heartbeat")
        self.assertEqual((reply["complete"], reply["snapshot_required"]), (False, True))

    def test_another_session_does_not_inherit_the_evidence(self):
        clock = self.frozen()
        self.snapshot()
        clock[0] += TIMEOUT - 5
        with self.other_process():
            self.assertIsNone(self.post("/heartbeat", session="b"))
        clock[0] += 6
        self.assertEqual(self.info()["reason"],
                         "Observer heartbeat expired (Studio plugin last seen 21 s ago in Edit mode)")

    def test_other_index_errors_are_not_taken_for_a_lock(self):
        self.snapshot()
        for error in (sqlite3.OperationalError("disk I/O error"), sqlite3.DatabaseError("database is locked?")):
            with self.subTest(error=str(error)):
                self.assertFalse(bridge.index_busy(error))
        self.assertTrue(bridge.index_busy(sqlite3.OperationalError("database is locked")))
        with patch.object(self.workspace, "observe_liveness", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.post("/heartbeat")
        self.assertNotIsInstance(caught.exception, bridge.IndexBusy)
        self.assertEqual(self.workspace.busy_activity, {})
        self.assertEqual(self.workspace.active_requests, set())

    def test_a_request_the_bridge_refuses_is_still_refused_behind_the_lock(self):
        self.snapshot()
        heartbeat = self.payload()
        self.workspace.try_receive("/heartbeat", heartbeat)
        reused = {**heartbeat, "snapshot_incomplete": True}
        with self.other_process():
            with self.assertRaisesRegex(ValueError, "Request identity was reused with different content"):
                self.workspace.try_receive("/heartbeat", reused)
        self.assertEqual(self.workspace.busy_activity, {})
        self.assertEqual(self.info()["state"], "ready")


if __name__ == "__main__":
    unittest.main()
