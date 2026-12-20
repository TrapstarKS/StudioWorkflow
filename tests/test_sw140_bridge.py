"""Disposable indexes, synthetic script identities and mocked process probes."""
import itertools
import json
import unittest
from unittest.mock import patch

import test_workflow as fixtures
from studioworkflow import bridge


class DuplicateScripts(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.requests = itertools.count()
        self.session = "tc2a1234-s1"
        self.epoch = 0
        self.guid = "ab" * 16
        self.path = f"ReplicatedStorage/Folder/Example~g{self.guid}.luau"

    def identified(self, identity="first", source="return 1\n"):
        row = self.record(source)
        row["metadata"] = {"instance_id": identity, "script_guid": self.guid, "ambiguous": False}
        return row

    def post(self, route, **payload):
        return self.workspace.receive(route, {"place_id": 1, "session": self.session, "epoch": self.epoch,
                                              "mode": "Edit", "protocol_version": 3,
                                              "request_id": str(next(self.requests)), **payload})

    def snapshot(self, *rows):
        snapshot = str(next(self.requests))
        self.post("/snapshot/start", snapshot_id=snapshot, count=len(rows))
        self.post("/snapshot/batch", snapshot_id=snapshot, scripts=list(rows))
        self.post("/snapshot/finish", snapshot_id=snapshot)

    def test_delivery_and_confirmation(self):
        self.snapshot(self.identified())
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)
        job, = self.post("/heartbeat")["operations"]
        self.assertEqual((job["script_guid"], job["instance_id"], job["session"], job["epoch"]),
                         (self.guid, "first", self.session, 0))
        self.post("/changes", scripts=[self.identified(source=job["source"])])
        self.assertTrue(self.workspace.operation(operation["id"])["source_matches_requested"])
        report = self.workspace.verify("main")
        self.assertEqual((report["guid_identified_scripts"], report["ambiguous_scripts"]), (1, 0))
        self.epoch += 1
        self.snapshot(self.identified(source=job["source"]))
        self.assertFalse(self.workspace.operation(operation["id"])["current_identity_matches"])

    def test_chunked_write_still_checks_ownership(self):
        self.snapshot(self.identified())
        self.local("x" * 620000)
        self.workspace.queue_apply("main", self.path)
        job, = self.post("/heartbeat", operation_chunks=True)["operations"]
        self.assertEqual(job["script_guid"], self.guid)
        self.assertGreater(job["chunks"], 1)
        self.post("/changes", scripts=[self.identified("replacement")])
        with self.assertRaisesRegex(ValueError, "identity"):
            self.post("/operation/chunk", id=job["id"], position=1)

    def test_replaced_after_queue_never_delivered(self):
        self.snapshot(self.identified())
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)
        self.post("/changes", scripts=[self.identified("replacement")])
        self.assertFalse(self.post("/heartbeat")["operations"])
        self.assertEqual(self.workspace.operation(operation["id"])["state"], "rejected")

    def test_dirty_file_never_rebound_across_session_or_epoch_even_by_force(self):
        self.snapshot(self.identified())
        self.local("return 2\n")
        self.epoch += 1
        self.snapshot(self.identified())
        with self.assertRaisesRegex(ValueError, "identity"):
            self.workspace.queue_apply("main", self.path, force=True)
        self.post("/disconnect")
        self.session = "tc2a1234-s2"
        self.snapshot(self.identified("second"))
        with self.assertRaisesRegex(ValueError, "identity"):
            self.workspace.queue_apply("main", self.path)
        self.assertEqual(bridge.read_text(self.workspace.work_file("main", self.path)), "return 2\n")

    def test_untrusted_identity_cannot_enable_ordinal_writes(self):
        for path in (self.path.replace(self.guid, "0" * 32), self.path.replace("~g", "~1~g"),
                     self.path.replace(self.guid, "ba" * 16), "ReplicatedStorage/D~1.luau"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.workspace.normalize({**self.identified(), "path": path})
        duplicate = {**self.identified("second"), "path": self.path.replace("Folder", "Other")}
        self.snapshot(self.identified())
        with self.assertRaisesRegex(ValueError, "Duplicate script GUID"):
            self.post("/changes", scripts=[duplicate])
        with self.assertRaisesRegex(ValueError, "collision"):
            self.post("/changes", scripts=[{**self.identified(), "path": self.path.lower()}])
        with self.assertRaisesRegex(ValueError, "Duplicate script GUID"):
            self.snapshot(self.identified(), duplicate)

    def test_verify_priority_and_counts_before_limit(self):
        rows = []
        for root in ("Lighting", "ServerStorage", "ServerScriptService"):
            for n in (1, 2):
                row = self.record(path=f"{root}/Folder~{n}/Thing.luau")
                row["metadata"]["ambiguous"] = True
                rows.append(row)
        self.snapshot(*rows)
        report = self.workspace.verify("main", limit=1)
        self.assertEqual((report["ambiguous_groups"], report["ambiguous_scripts"]), (3, 6))
        self.assertEqual(report["ambiguous"][0]["category"], "active_code")
        self.assertEqual(report["ambiguous_by_category"]["storage"], {"groups": 1, "scripts": 2})
        self.assertEqual(report["ambiguous_by_category"]["other"]["scripts"], 2)


class ObserverTermination(unittest.TestCase):
    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.state = self.workspace.state
        self.guard = self.state / "tc-main.observer.lock"
        self.guard.touch()
        self.path = self.state / "tc-main.json"
        self.record = dict(alias="main", place_id=1, pid=42, started=1, session="tc2a1234-s1",
                           epoch=0, state="live", lifetime_lock=True, last_error="untrusted text")
        self.path.write_text(json.dumps(self.record), encoding="utf-8")

    def inspect(self):
        bridge._record_unexpected_exit(self.state, "main", 1)
        return json.loads(self.path.read_text(encoding="utf-8"))

    @patch("studioworkflow.mcp.process_matches", return_value=False)
    def test_exit_preserves_only_a_numeric_observer_version(self, matches):
        for version, reason in (("1.5.0", "bridge_unreachable"), ("1.6.0", "bridge_unreachable"),
                                ("private-marker", "private-marker"), ({"invalid": 1}, [])):
            self.path.write_text(json.dumps(dict(self.record, version=version, bridge_error=reason)), encoding="utf-8")
            status = self.inspect()
            self.assertEqual(status.get("version"), version if version in ("1.5.0", "1.6.0") else None)
            details = bridge._observer_diagnostics(self.state, "main", 1, self.record)
            self.assertEqual(details.get("observer_version"), status.get("version"))
            self.assertEqual(details.get("bridge_error"), "bridge_unreachable" if reason == "bridge_unreachable" else None)
            self.assertNotIn("private-marker", json.dumps(status))

    @patch("studioworkflow.mcp.process_matches", return_value=False)
    def test_gone_process_has_a_bounded_sanitized_terminal_record(self, matches):
        log = self.path.with_suffix(".log")
        log.write_bytes(b"x" * 1_048_576)
        status = self.inspect()
        self.assertEqual(status["exit_reason"], "unrecorded")
        self.assertEqual(status["state"], "exited")
        self.assertEqual(status["pid"], 42)
        self.assertNotIn("untrusted text", json.dumps(status))
        self.assertEqual(status, self.inspect())
        line = log.read_text(encoding="utf-8")
        self.assertEqual(len(line.splitlines()), 1)
        self.assertIn("UTC] pid=42 session=tc2a1234-s1", line)
        self.assertEqual(bridge._observer_diagnostics(self.state, "main", 1, self.record)["exit_reason"], "unrecorded")
        self.assertEqual(bridge._observer_diagnostics(self.state, "main", 1, dict(self.record, epoch=1)), {})

    @patch("studioworkflow.mcp.process_matches", return_value=True)
    def test_heartbeat_age_is_not_evidence_of_exit(self, matches):
        self.assertEqual(self.inspect(), self.record)
        matches.assert_called_once()

    @patch("studioworkflow.mcp.process_matches", return_value=False)
    def test_lifetime_lock_or_mismatched_session_prevents_rewrite(self, matches):
        with self.guard.open("r+b") as handle:
            bridge.lock_file(handle)
            self.assertEqual(self.inspect(), self.record)
        self.record["session"] = "tcff1234-s2"
        self.path.write_text(json.dumps(self.record), encoding="utf-8")
        self.assertEqual(self.inspect(), self.record)
        matches.assert_not_called()
