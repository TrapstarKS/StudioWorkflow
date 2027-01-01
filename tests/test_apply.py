from contextlib import redirect_stderr, redirect_stdout
import io
import json
import threading
import unittest
from unittest.mock import patch

import test_workflow as fixtures
import test_protocol_integration as protocol
from studioworkflow.__main__ import main, parser
from studioworkflow.bridge import ApplyConflict, atomic_write, digest, read_text


class ApplyTest(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.snapshot()

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--root", str(self.root), *arguments])
        return code, stdout.getvalue(), stderr.getvalue()

    def deliver(self, source="return 2\n"):
        self.local(source)
        operation = self.workspace.queue_apply("main", self.path)
        self.post("/heartbeat")
        return operation

    def test_unchanged_returns_observed_exact_utf8_hash(self):
        source = 'return "\N{GAME DIE}"\r\n'
        self.post("/changes", scripts=[self.record(source)])
        result = self.workspace.queue_apply("main", self.path)
        self.assertEqual(result, {"state": "unchanged", "confirmed_sha256": digest(source)})

    def test_cli_rejects_a_new_snapshot_between_owner_check_and_enqueue(self):
        self.local("return 2\n")
        queue = self.workspace.queue_apply

        def changed(*args, **kwargs):
            self.snapshot()
            return queue(*args, **kwargs)

        with patch.object(type(self.workspace), "queue_apply", side_effect=changed):
            code, output, error = self.invoke("apply", "--place", "main", "--path", self.path, "--wait", "0")
        self.assertEqual(code, 1)
        self.assertIn("edit_owner_changed", output + error)
        self.assertEqual(self.post("/heartbeat")["operations"], [])

    def test_ack_without_echo_is_not_confirmation_or_cli_success(self):
        operation = self.deliver()
        self.post("/operation/result", id=operation["id"], outcome="applied")
        result = self.workspace.wait_operation(operation["id"], 0)
        self.assertEqual((result["state"], result["observed"], result["timed_out"]), ("applied", 0, True))
        self.assertNotIn("confirmed_sha256", result)
        with patch("studioworkflow.__main__.execute", return_value=result):
            code, _, _ = self.invoke("apply", "--place", "main", "--path", self.path)
        self.assertEqual(code, 1)

    def test_wait_checks_again_after_ack_and_returns_exact_observed_hash(self):
        operation = self.deliver()
        self.post("/operation/result", id=operation["id"], outcome="applied")
        with patch("studioworkflow.bridge.time.sleep", side_effect=lambda _: self.post(
                "/changes", scripts=[self.record("return 2\n")])) as sleep:
            result = self.workspace.wait_operation(operation["id"], 30)
        sleep.assert_called_once()
        self.assertEqual((result["state"], result["observed"]), ("applied", 1))
        self.assertEqual(result["confirmed_sha256"], digest("return 2\n"))
        self.assertTrue(result["source_matches_requested"])

    def test_lost_ack_is_confirmed_by_matching_source_and_identity(self):
        operation = self.deliver()
        self.post("/changes", scripts=[self.record("return 2\n")])
        result = self.workspace.wait_operation(operation["id"], 0)
        self.assertEqual(result["confirmed_sha256"], digest("return 2\n"))
        self.assertEqual(result["result"]["confirmed_by"], "source_and_identity")

    def test_later_team_create_edit_is_reported_without_false_success(self):
        operation = self.deliver()
        self.post("/changes", scripts=[self.record("return 2\n")])
        self.post("/changes", scripts=[self.record("return 'newer'\n")])
        result = self.workspace.wait_operation(operation["id"], 0)
        self.assertEqual(result["confirmed_sha256"], digest("return 'newer'\n"))
        self.assertEqual(result["requested_sha256"], digest("return 2\n"))
        self.assertFalse(result["source_matches_requested"])
        with patch("studioworkflow.__main__.execute", return_value=result):
            code, _, _ = self.invoke("apply", "--place", "main", "--path", self.path)
        self.assertEqual(code, 1)

    def test_replacement_with_same_source_does_not_confirm_the_old_identity(self):
        operation = self.deliver()
        self.post("/changes", scripts=[self.record("return 2\n")])
        replacement = self.record("return 2\n")
        replacement["metadata"]["instance_id"] = "replacement"
        self.post("/changes", scripts=[replacement])
        result = self.workspace.wait_operation(operation["id"], 0)
        self.assertEqual(result["historical_confirmed_sha256"], digest("return 2\n"))
        self.assertEqual(result["current_sha256"], digest("return 2\n"))
        self.assertFalse(result["current_identity_matches"])
        self.assertFalse(result["source_matches_requested"])
        self.assertNotIn("confirmed_sha256", result)

    def test_polling_does_not_rehash_new_or_legacy_operation_sources(self):
        operation = self.deliver("return 'large source'\n" * 1000)
        with patch("studioworkflow.bridge.digest", wraps=digest) as hashing:
            self.workspace.operation(operation["id"])
            self.workspace.operation(operation["id"])
        hashing.assert_not_called()
        with self.workspace.connect() as connection:
            connection.execute("UPDATE operations SET source_hash=NULL WHERE id=?", (operation["id"],))
        with patch("studioworkflow.bridge.digest", wraps=digest) as hashing:
            self.workspace.operation(operation["id"])
            self.workspace.operation(operation["id"])
        hashing.assert_called_once()

    def test_wait_returns_terminal_failure_without_sleep(self):
        for state in ("rejected", "expired", "uncertain", "superseded"):
            with self.subTest(state=state):
                with self.workspace.connect() as connection:
                    connection.execute("DELETE FROM operations")
                operation = self.deliver()
                with self.workspace.connect() as connection:
                    connection.execute("UPDATE operations SET state=? WHERE id=?", (state, operation["id"]))
                with patch("studioworkflow.bridge.time.sleep") as sleep:
                    result = self.workspace.wait_operation(operation["id"], 60)
                self.assertEqual(result["state"], state)
                sleep.assert_not_called()

    def test_wait_timeout_is_bounded_and_preserves_operation_for_inspection(self):
        operation = self.deliver()
        with patch("studioworkflow.bridge.time.monotonic", side_effect=[10, 10, 10.05, 10.1]), \
                patch("studioworkflow.bridge.time.sleep") as sleep:
            result = self.workspace.wait_operation(operation["id"], 0.1)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["id"], operation["id"])
        self.assertEqual(result["state"], "delivered")
        self.assertEqual(result["hint"], "operation " + operation["id"])
        self.assertTrue(all(0 < call.args[0] <= 0.1 for call in sleep.call_args_list))

    def test_pending_refusal_exposes_id_and_force_does_not_bypass_it(self):
        operation = self.deliver()
        for force in (False, True):
            with self.subTest(force=force), self.assertRaises(ApplyConflict) as raised:
                self.workspace.queue_apply("main", self.path, force=force)
            self.assertEqual(raised.exception.details["operation_id"], operation["id"])
            self.assertEqual(raised.exception.details["code"], "operation_pending")

    def test_cli_stores_the_edit_while_the_place_has_no_editor(self):
        with self.workspace.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=1 WHERE place='main'")
        command = ["apply", "--place", "main", "--path", self.path]
        code, stdout, _ = self.invoke(*command)
        self.assertEqual((code, json.loads(stdout)["state"]), (1, "no_local_change"))
        self.local("return 2\n")
        code, _, stderr = self.invoke(*command, "--force")
        self.assertEqual(code, 1)
        refused = json.loads(stderr)
        self.assertEqual(refused["code"], "studio_silent")
        self.assertNotIn("Play", refused["error"])
        self.assertEqual(self.workspace.deferred("main"), [])
        code, stdout, stderr = self.invoke(*command)
        result = json.loads(stdout)
        self.assertEqual((code, stderr, result["state"], result["deferred"]), (1, "", "waiting_for_editor", True))
        self.assertEqual(result["requested_sha256"], digest("return 2\n"))
        self.assertEqual([row["path"] for row in self.workspace.deferred("main")], [self.path])

    def test_wait_cli_optional_value_and_default_remain_compatible(self):
        command = ["apply", "--place", "main", "--path", self.path]
        self.assertEqual(parser().parse_args(command).wait, 20)
        self.assertEqual(parser().parse_args(command + ["--wait"]).wait, 60)
        self.assertEqual(parser().parse_args(command + ["--wait", "120"]).wait, 120)
        self.local("return 2\n")
        code, stdout, stderr = self.invoke(*command, "--wait", "0")
        self.assertEqual((code, stderr), (1, ""))
        self.assertTrue(json.loads(stdout)["timed_out"])

    def test_bad_wait_is_rejected_before_queueing(self):
        self.local("return 2\n")
        for timeout in ("-1", "nan", "inf"):
            with self.subTest(timeout=timeout):
                code, stdout, stderr = self.invoke("apply", "--place", "main", "--path", self.path,
                                                 "--wait", timeout)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("finite nonnegative", json.loads(stderr)["error"])
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 0)

    def test_place_ahead_reports_direction_without_auto_sync(self):
        self.workspace.checkout("main", self.path)
        replacement = self.record("return 'newer studio'\n")
        replacement["metadata"]["instance_id"] = "replacement"
        self.post("/changes", scripts=[replacement])
        issue = self.workspace.status("main")["main"]["sync_issues"][0]
        self.assertEqual(issue["direction"], "place_ahead")
        self.assertIn("place is ahead", issue["detail"])
        self.assertTrue(issue["identity_changed"])
        self.assertEqual(issue["studio_sha256"], digest(replacement["source"]))
        with self.assertRaises(ApplyConflict) as raised:
            self.workspace.queue_apply("main", self.path)
        self.assertEqual(raised.exception.details["direction"], "place_ahead")

    def test_identity_change_alone_does_not_claim_studio_is_newer(self):
        self.local("return 'local edit'\n")
        replacement = self.record()
        replacement["metadata"]["instance_id"] = "replacement"
        self.post("/changes", scripts=[replacement])
        with self.assertRaises(ApplyConflict) as raised:
            self.workspace.queue_apply("main", self.path)
        self.assertEqual(raised.exception.details["direction"], "local_ahead")
        self.assertIn("identity alone does not establish", str(raised.exception))

    def test_diverged_does_not_guess_which_source_is_newer(self):
        self.local("return 'local edit'\n")
        self.post("/changes", scripts=[self.record("return 'studio edit'\n")])
        with self.assertRaises(ApplyConflict) as raised:
            self.workspace.queue_apply("main", self.path)
        self.assertEqual(raised.exception.details["direction"], "diverged")
        self.assertIn("both differ", str(raised.exception))

    def test_force_uses_current_identity_and_exact_source_for_cas_and_archives(self):
        self.local("return 'local edit'\n")
        replacement = self.record("return 'studio edit'\n")
        replacement["metadata"]["instance_id"] = "replacement"
        self.post("/changes", scripts=[replacement])
        operation = self.workspace.queue_apply("main", self.path, force=True)
        job = self.post("/heartbeat")["operations"][0]
        self.assertEqual(job["instance_id"], "replacement")
        self.assertEqual(job["baseline"], replacement["source"])
        self.assertEqual(job["source"], "return 'local edit'\n")
        self.assertEqual(job["id"], operation["id"])
        with self.workspace.connect() as connection:
            hashes = {row["hash"] for row in connection.execute("SELECT hash FROM history")}
            event = json.loads(connection.execute("SELECT details FROM events WHERE kind='queued'").fetchone()[0])
        self.assertTrue({digest("return 1\n"), digest(replacement["source"]), digest(job["source"])} <= hashes)
        self.assertTrue(event["forced"])

    def test_force_preserves_ambiguity_pause_and_edit_mode_guards(self):
        self.local("return 2\n")
        self.workspace.set_outbound_paused(True, place="main")
        with self.assertRaisesRegex(ValueError, "paused"):
            self.workspace.queue_apply("main", self.path, force=True)
        self.workspace.set_outbound_paused(False, place="main")
        ambiguous = self.record()
        ambiguous["metadata"]["ambiguous"] = True
        self.post("/changes", scripts=[ambiguous])
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.workspace.queue_apply("main", self.path, force=True)
        self.post("/heartbeat", mode="Play")
        with self.assertRaises(ValueError):
            self.workspace.queue_apply("main", self.path, force=True)

    def test_force_preserves_shared_package_owner_guard(self):
        self.workspace.config["package_owner"] = "hub"
        packaged = self.record()
        packaged["metadata"]["package"] = {"root": "ReplicatedStorage/Shared"}
        self.post("/changes", scripts=[packaged])
        self.local("return 2\n")
        with self.assertRaisesRegex(ValueError, "edit it in place 'hub'"):
            self.workspace.queue_apply("main", self.path, force=True)

    def test_explicit_shared_source_does_not_edit_files_before_observation(self):
        operation = self.workspace.queue_apply("main", self.path, source="return 'shared'\n")
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 1\n")
        job = self.post("/heartbeat")["operations"][0]
        self.assertEqual(job["source"], "return 'shared'\n")
        self.post("/changes", scripts=[self.record(job["source"])])
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), job["source"])
        self.assertTrue(self.workspace.wait_operation(operation["id"], 0)["source_matches_requested"])

    def test_shared_source_preserves_different_local_edits_even_with_force(self):
        self.local("return 'unrelated local'\n")
        for force in (False, True):
            with self.subTest(force=force), self.assertRaises(ApplyConflict) as raised:
                self.workspace.queue_apply("main", self.path, source="return 'shared'\n", force=force)
            self.assertEqual(raised.exception.details["code"], "local_source_conflict")

    def test_shared_source_releases_original_hold_only_after_observation(self):
        self.workspace.checkout("main", self.path)
        operation = self.workspace.queue_apply("main", self.path, source="return 'shared'\n")
        self.post("/heartbeat")
        self.post("/operation/result", id=operation["id"], outcome="applied")
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 1\n")
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM leases").fetchone()[0], 1)
        self.post("/changes", scripts=[self.record("return 'shared'\n")])
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 'shared'\n")

    def test_forced_shared_source_refreshes_old_clean_copy_after_observation(self):
        self.workspace.checkout("main", self.path)
        self.post("/changes", scripts=[self.record("return 'studio'\n")])
        operation = self.workspace.queue_apply("main", self.path, source="return 'shared'\n", force=True)
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 1\n")
        self.post("/heartbeat")
        self.post("/changes", scripts=[self.record("return 'shared'\n")])
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 'shared'\n")
        self.assertTrue(self.workspace.wait_operation(operation["id"], 0)["source_matches_requested"])

    def test_unchanged_forced_shared_source_does_not_leave_a_revert_to_auto_send(self):
        self.workspace.checkout("main", self.path)
        self.post("/changes", scripts=[self.record("return 'shared'\n")])
        result = self.workspace.queue_apply("main", self.path, source="return 'shared'\n", force=True)
        self.assertEqual(result["state"], "unchanged")
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 'shared'\n")

    def test_shared_source_ack_preserves_a_newer_local_edit(self):
        operation = self.workspace.queue_apply("main", self.path, source="return 'shared'\n")
        self.post("/heartbeat")
        self.local("return 'newer local'\n")
        self.post("/operation/result", id=operation["id"], outcome="applied")
        self.post("/changes", scripts=[self.record("return 'shared'\n")])
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 'newer local'\n")
        followup = self.workspace.queue_apply("main", self.path)
        self.assertEqual(followup["state"], "queued")

    def test_expected_studio_hash_is_checked_atomically_even_with_force(self):
        self.post("/changes", scripts=[self.record("return 'newer'\n")])
        with self.assertRaises(ApplyConflict) as raised:
            self.workspace.queue_apply("main", self.path, source="return 'shared'\n", force=True,
                                       expected_studio_hash=digest("return 1\n"))
        self.assertEqual(raised.exception.details["code"], "source_changed")
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 0)


class ApplyProtocolTest(unittest.TestCase):
    setUp = protocol.ProtocolIntegrationTest.setUp
    post = protocol.ProtocolIntegrationTest.post
    record = protocol.ProtocolIntegrationTest.record
    snapshot = protocol.ProtocolIntegrationTest.snapshot

    def test_http_wait_stays_pending_until_source_echo(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 2\n")
        operation = self.workspace.queue_apply("main", self.path)
        self.post("/heartbeat", protocol=3)
        self.post("/operation/result", protocol=3, id=operation["id"], outcome="applied")
        waiting, finished = threading.Event(), threading.Event()
        results = []

        def wait():
            waiting.set()
            results.append(self.workspace.wait_operation(operation["id"], 60))
            finished.set()

        worker = threading.Thread(target=wait, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 61)
        self.assertTrue(waiting.wait(30))
        self.assertFalse(finished.wait(0.05))
        self.post("/changes", protocol=3, scripts=[self.record("return 2\n")])
        self.assertTrue(finished.wait(30))
        self.assertEqual(results[0]["confirmed_sha256"], digest("return 2\n"))

    def test_foreign_identity_cannot_supply_hash_confirmation(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 2\n")
        operation = self.workspace.queue_apply("main", self.path)
        self.post("/heartbeat", protocol=3)
        replacement = self.record("return 2\n")
        replacement["metadata"]["instance_id"] = "different"
        self.post("/changes", protocol=3, scripts=[replacement])
        result = self.workspace.wait_operation(operation["id"], 0)
        self.assertTrue(result["timed_out"])
        self.assertNotIn("confirmed_sha256", result)

    def test_ambiguous_observation_cannot_confirm_an_ack(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 2\n")
        operation = self.workspace.queue_apply("main", self.path)
        self.post("/heartbeat", protocol=3)
        ambiguous = self.record("return 2\n")
        ambiguous["metadata"]["ambiguous"] = True
        self.post("/changes", protocol=3, scripts=[ambiguous])
        self.post("/operation/result", protocol=3, id=operation["id"], outcome="applied")
        result = self.workspace.wait_operation(operation["id"], 0)
        self.assertEqual(result["observed"], 0)
        self.assertNotIn("confirmed_sha256", result)

    def test_forced_operation_still_uses_exact_compare_and_swap_protocol(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 'local'\n")
        replacement = self.record("return 'studio'\n")
        replacement["metadata"]["instance_id"] = "replacement"
        self.post("/changes", protocol=3, scripts=[replacement])
        operation = self.workspace.queue_apply("main", self.path, force=True)
        job = self.post("/heartbeat", protocol=3)["operations"][0]
        self.assertEqual(job["baseline"], replacement["source"])
        self.assertEqual(job["instance_id"], "replacement")
        self.assertNotIn("force", job)
        self.post("/operation/result", protocol=3, id=operation["id"], outcome="rejected",
                  details={"code": "source_changed"})
        result = self.workspace.wait_operation(operation["id"], 0)
        self.assertEqual(result["state"], "rejected")
        self.assertNotIn("confirmed_sha256", result)


if __name__ == "__main__":
    unittest.main()
