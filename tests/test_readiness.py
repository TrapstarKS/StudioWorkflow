from contextlib import redirect_stderr, redirect_stdout
from http.client import RemoteDisconnected
import io
import json
import unittest
from unittest.mock import patch

import test_workflow as fixtures
from studioworkflow.__main__ import main
from studioworkflow.bridge import WorkspaceUnavailable


class ReadinessTest(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--root", str(self.root), *args])
        return code, json.loads(stdout.getvalue() or "null"), json.loads(stderr.getvalue() or "null")

    def test_wait_sees_finish_from_another_connection_after_counting_only_staged_paths(self):
        self.snapshot([self.record(), self.record(path="Old.luau")])
        self.post("/snapshot/start", count=1)
        self.post("/snapshot/batch", scripts=[self.record()])
        info = self.workspace.status("main")["main"]
        self.assertEqual(info["scripts"], 2)
        self.assertEqual(info["snapshot_progress"], {"received_scripts": 1, "expected_scripts": 1})
        events = []

        def finish(event):
            events.append(event)
            self.post("/snapshot/finish")

        ready = self.workspace.wait_ready("main", 3, progress=finish)
        self.assertEqual(ready["state"], "ready")
        self.assertEqual(events[0]["state"], "refreshing")
        self.assertEqual(events[0]["snapshot_progress"], info["snapshot_progress"])

    def test_existing_inventory_gains_index_for_per_script_collision_checks(self):
        self.snapshot()
        with self.workspace.connect() as conn:
            conn.execute("DROP INDEX scripts_path_nocase")
        self.workspace.ensure_schema()
        sql = "SELECT path FROM scripts WHERE place=? AND path=? COLLATE NOCASE"
        with self.workspace.connect() as conn:
            params = ("main", self.path.lower())
            self.assertEqual(conn.execute(sql, params).fetchone()["path"], self.path)
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchone()["detail"]
            self.assertIn("scripts_path_nocase", plan)

    def test_every_requested_command_can_require_readiness_before_side_effects(self):
        for command in ("apply", "rebase", "changes", "checkpoint", "studio-save", "studio-publish"):
            args = ("--path", self.path) if command in ("apply", "rebase") else ()
            with self.subTest(command=command):
                code, stdout, error = self.invoke(command, "--place", "hub", *args, "--wait-ready", "0")
                self.assertEqual((code, stdout), (1, None))
                self.assertEqual(error["type"], "WorkspaceUnavailable")
                self.assertEqual(error["code"], "bridge_not_ready")
                self.assertEqual(error["state"], "offline")
                self.assertIsNone(error["heartbeat_age_seconds"])
                self.assertTrue(error["timed_out"])
                self.assertEqual(error["hint"], "wait-ready --place hub")
                self.assertNotIn(self.workspace.key, str(error))

    def test_embedded_wait_can_report_progress_while_snapshot_writer_holds_the_lock(self):
        self.post("/snapshot/start", count=2)
        with self.workspace.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch("studioworkflow.bridge.Workspace.ensure_schema", side_effect=AssertionError("opened writer")):
                code, _, error = self.invoke("apply", "--place", "main", "--path", self.path, "--wait-ready", "0")
        self.assertEqual((code, error["state"]), (1, "refreshing"))
        self.assertEqual(error["snapshot_progress"], {"received_scripts": 0, "expected_scripts": 2})

    def test_diagnostics_agree_with_the_write_gate_and_the_index(self):
        self.snapshot()
        for updates, state in (("complete=0", "refreshing"), ("mode='Play',complete=1", "play"),
                               ("heartbeat=0", "offline")):
            with self.workspace.connect() as conn:
                conn.execute("UPDATE sessions SET " + updates + " WHERE place='main'")
                with self.assertRaises(WorkspaceUnavailable) as caught:
                    self.workspace.require_ready(conn, "main")
            self.assertEqual(caught.exception.details["state"], state)
            self.assertEqual(self.workspace.status("main", compact=True)["main"]["state"], state)
            self.assertEqual(self.invoke("wait-ready", "--place", "main", "--timeout", "0")[2]["state"], state)

    def test_ready_source_for_headless_publish_and_optional_wait_for_offline_changes(self):
        self.snapshot()
        with patch("studioworkflow.studio.publish_place", return_value={"state": "dry_run"}) as publish:
            code, result, _ = self.invoke("studio-publish", "--place", "hub", "--from", "main", "--wait-ready")
            self.assertEqual((code, result["state"]), (0, "dry_run"))
            publish.assert_called_once()
        code, result, _ = self.invoke("changes", "--place", "hub")
        self.assertEqual((code, result["status"]["hub"]["state"]), (0, "offline"))
        self.assertEqual(self.invoke("wait-ready", "--place", "main", "--timeout", "0")[1]["state"], "ready")

    def test_cloud_disconnect_keeps_cause_and_reports_observer_context(self):
        for online in (False, True):
            if online:
                self.snapshot()
            with patch("studioworkflow.studio.publish_place", side_effect=RemoteDisconnected("connection closed")):
                code, _, error = self.invoke("studio-publish", "--place", "hub", "--from", "main")
            self.assertEqual((code, error["type"]), (1, "RemoteDisconnected"))
            self.assertEqual(error["code"], "cloud_disconnected")
            self.assertEqual(error["observer"]["state"], "ready" if online else "offline")

    def test_invalid_timeouts_fail_immediately(self):
        for timeout in ("nan", "inf", "-1"):
            code, _, error = self.invoke("wait-ready", "--place", "main", "--timeout", timeout)
            self.assertEqual(code, 1)
            self.assertIn("finite and nonnegative", error["error"])
