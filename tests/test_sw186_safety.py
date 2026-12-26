"""The CLI keeps ambiguous publishes and interrupted saves distinct from safe recovery."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import unittest
from unittest import mock
from urllib.error import HTTPError

import test_workflow as fixtures
from studioworkflow import bridge, packages, publication, studio, studio_lifecycle
from studioworkflow.__main__ import main


class SafetyCLI(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp

    def refused(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = main(["--root", str(self.root), *args, "--place", "main", "--confirm"])
        self.assertEqual(result, 1, (output.getvalue(), errors.getvalue()))
        self.assertEqual(output.getvalue(), "")
        return json.loads(errors.getvalue())

    def test_busy_wording_in_a_503_does_not_make_a_publish_safe_to_repeat(self):
        body = b'{"message":"Save failed. Server is busy. private context"}'
        with (mock.patch.object(packages, "tls_context"),
              mock.patch.object(packages, "read_key", return_value="private-key"),
              mock.patch.object(studio, "universe_of", return_value=4),
              mock.patch.object(studio, "save_status", return_value={"latest_version": 9, "safe_to_close": True}),
              mock.patch.object(studio, "latest_saved_version", return_value=7),
              mock.patch.object(studio, "download_place", return_value=b"<roblox!fixture")):
            for status, code in ((400, "publish_server_busy"), (503, "delivery_unknown")):
                error = HTTPError("https://example.invalid", status, "private reason", {}, io.BytesIO(body))
                with self.subTest(status=status), mock.patch.object(packages, "urlopen", side_effect=error) as send:
                    reply = self.refused("studio-publish")
                    send.assert_called_once()
                    self.assertEqual(reply["code"], code)
                    self.assertFalse(reply["retry_safe"])
                    self.assertNotIn("private", json.dumps(reply))
                    if status == 503:
                        self.assertIn("Before this call it was 7", reply["error"])
        self.assertEqual(publication.publication_history(self.workspace, "main")["publications"], [])

    def legacy(self):
        self.enterContext(mock.patch.object(bridge, "_observer_pid_absent", return_value=True))
        path = self.workspace.state / "tc-main.json"
        path.write_text(json.dumps({"alias": "main", "place_id": 1, "state": "stopped", "mode": "edit",
                                    "pid": 123, "exe": "studioworkflow-tc", "started": 10, "updated": 12}),
                        encoding="utf-8")
        return path

    def test_recovery_rechecks_the_record_after_taking_the_lifecycle_lock(self):
        path = self.legacy()
        replacement = json.loads(path.read_text(encoding="utf-8"))
        replacement["pid"] = 124
        acquire = studio_lifecycle._acquire

        @contextmanager
        def changed(key, lifecycle):
            with acquire(key, lifecycle):
                bridge.atomic_write(path, json.dumps(replacement))
                yield

        with mock.patch.object(studio_lifecycle, "_acquire", changed):
            self.refused("recover-observer")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), replacement)
        self.assertFalse(list(path.parent.glob("tc-main.legacy-*.bak")))

    def test_old_lifecycle_record_can_indicate_an_unconfirmed_save_without_the_flag(self):
        path = self.legacy()
        before = path.read_bytes()
        record = path.parent / "studio-main.state.json"
        record.write_text(json.dumps({"operation": "save_place", "state": "error", "active": False,
                                      "phase": "confirming_saved_version", "op_id": "a" * 32, "owner_pid": 123,
                                      "started_at": 10, "updated_at": 11}), encoding="utf-8")
        receipt = record.read_bytes()
        self.assertTrue(studio_lifecycle.status(self.workspace, "main")["unconfirmed_receipt"])
        reply = self.refused("recover-observer")
        self.assertIn("receipt", reply["error"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(record.read_bytes(), receipt)
