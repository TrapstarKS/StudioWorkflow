from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest
from unittest import mock

import test_workflow as fixtures
from studioworkflow.__main__ import main, parser
from studioworkflow.bridge import atomic_write, digest, read_text
from studioworkflow import edit_owner, multi_apply


class MultiApplyTest(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.snapshot()
        self.snapshot(place=2)
        self.original_wait = self.workspace.wait_operation
        self.open = self.enterContext(mock.patch.object(multi_apply, "open_place"))
        self.pids = self.enterContext(mock.patch.object(multi_apply, "studio_pids", return_value=[]))

    def deliver(self, operation_id, timeout):
        operation = self.workspace.operation(operation_id)
        place_id = self.workspace.config["places"][operation["place"]]["place_id"]
        jobs = self.post("/heartbeat", place=place_id)["operations"]
        job = next(job for job in jobs if job["id"] == operation_id)
        self.post("/changes", place=place_id, scripts=[self.record(job["source"])])
        self.post("/operation/result", place=place_id, id=operation_id, outcome="applied")
        return self.original_wait(operation_id, timeout)

    def run_batch(self, places="main,hub", **kwargs):
        with mock.patch.object(self.workspace, "wait_operation", side_effect=self.deliver):
            return multi_apply.apply_to_places(self.workspace, places, self.path, **kwargs)

    def test_same_pinned_source_reaches_each_ready_place_and_preserves_later_edits(self):
        source = "return 'shared'\r\n"
        self.local(source)

        def deliver_then_edit(operation_id, timeout):
            operation = self.workspace.operation(operation_id)
            if operation["place"] == "hub":
                self.assertEqual(read_text(self.workspace.work_file("hub", self.path)), "return 1\n")
            result = self.deliver(operation_id, timeout)
            if operation["place"] == "main":
                self.local("return 'next edit'\n")
            return result

        with mock.patch.object(self.workspace, "wait_operation", side_effect=deliver_then_edit):
            result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path)
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "applied")
        self.assertEqual([row["confirmed_sha256"] for row in result["results"]], [digest(source)] * 2)
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 'next edit'\n")
        self.assertEqual(read_text(self.workspace.work_file("hub", self.path)), source)
        self.open.assert_not_called()
        self.pids.assert_not_called()

    def test_opens_only_offline_target_and_keeps_it_available(self):
        self.post("/disconnect", place=2)
        self.open.side_effect = lambda workspace, place, **kwargs: self.snapshot(place=2)
        result = self.run_batch()
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "unchanged")
        self.open.assert_called_once_with(self.workspace, "hub", progress=None)
        self.assertEqual([row["opened"] for row in result["results"]], [False, True])
        self.assertEqual(self.workspace.status("hub")["hub"]["state"], "ready")

    def test_waits_for_an_existing_loading_window_instead_of_opening_a_duplicate(self):
        self.post("/disconnect", place=2)
        self.pids.return_value = [42]
        original_ready = self.workspace.wait_ready

        def ready(place, timeout, progress=None):
            if place == "hub":
                self.snapshot(place=2)
            return original_ready(place, timeout, progress)

        with mock.patch.object(self.workspace, "wait_ready", side_effect=ready):
            result = self.run_batch()
        self.assertTrue(result["ok"])
        self.open.assert_not_called()

    def test_opening_refuses_to_overwrite_a_target_newer_than_the_pinned_inventory(self):
        self.local("return 'shared'\n")
        self.post("/disconnect", place=2)
        self.open.side_effect = lambda *args, **kwargs: self.snapshot(
            [self.record("return 'newer hub'\n")], place=2)
        result = self.run_batch()
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["results"][1]["details"]["code"], "source_changed")
        self.assertEqual(read_text(self.workspace.work_file("hub", self.path)), "return 'newer hub'\n")
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM operations WHERE place='hub'").fetchone()[0], 0)

    def test_force_explicitly_allows_a_refreshed_downstream_target(self):
        self.local("return 'shared'\n")
        self.post("/disconnect", place=2)
        self.open.side_effect = lambda *args, **kwargs: self.snapshot(
            [self.record("return 'newer hub'\n")], place=2)
        result = self.run_batch(force=True)
        self.assertTrue(result["ok"])
        self.assertEqual(read_text(self.workspace.work_file("hub", self.path)), "return 'shared'\n")

    def test_newly_observed_target_uses_its_fresh_inventory(self):
        self.workspace.config["places"]["new"] = {"place_id": 3}
        self.local("return 'shared'\n")
        self.open.side_effect = lambda *args, **kwargs: self.snapshot(place=3)
        result = self.run_batch("main,new")
        self.assertTrue(result["ok"])
        self.assertEqual(read_text(self.workspace.work_file("new", self.path)), "return 'shared'\n")

    def test_refuses_different_destination_local_edit_without_copying_source(self):
        target = self.workspace.work_file("hub", self.path)
        atomic_write(target, "return 'keep this local edit'\n")
        result = self.run_batch(force=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["results"][1]["details"]["code"], "local_source_conflict")
        self.assertEqual(read_text(target), "return 'keep this local edit'\n")
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM operations").fetchone()[0], 0)

    def test_source_local_refresh_aborts_before_any_target_write(self):
        original_ready = self.workspace.wait_ready

        def ready(place, timeout, progress=None):
            self.local("return 'refreshed source'\n")
            return original_ready(place, timeout, progress)

        with mock.patch.object(self.workspace, "wait_ready", side_effect=ready):
            result = self.run_batch(force=True)
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM operations").fetchone()[0], 0)
        self.assertEqual([row["state"] for row in result["results"]], ["failed", "skipped"])
        self.assertIn("Source file changed", result["results"][0]["error"])

    def test_source_studio_refresh_aborts_even_when_force_is_requested(self):
        self.local("return 'intended edit'\n")
        original_ready = self.workspace.wait_ready

        def ready(place, timeout, progress=None):
            self.post("/changes", scripts=[self.record("return 'new collaborator edit'\n")])
            return original_ready(place, timeout, progress)

        with mock.patch.object(self.workspace, "wait_ready", side_effect=ready):
            result = self.run_batch(force=True)
        self.assertEqual(result["results"][0]["details"]["code"], "source_changed")
        self.assertEqual(result["results"][1]["state"], "skipped")
        self.assertEqual(read_text(self.workspace.work_file("main", self.path)), "return 'intended edit'\n")

    def test_pending_source_operation_is_reported_and_stops_following_places(self):
        self.local("return 2\n")
        pending = self.workspace.queue_apply("main", self.path)
        result = self.run_batch()
        self.assertEqual(result["results"][0]["details"]["operation_id"], pending["id"])
        self.assertEqual(result["results"][1]["state"], "skipped")

    def test_unconfirmed_source_times_out_without_starting_next_place(self):
        self.local("return 2\n")
        result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path, wait=0)
        self.assertFalse(result["ok"])
        self.assertTrue(result["results"][0]["timed_out"])
        self.assertEqual(result["results"][1]["state"], "skipped")

    def test_a_timeout_or_disconnect_after_delivery_is_not_a_refusal(self):
        self.local("return 2\n")

        def leave(operation, timeout):
            self.post("/heartbeat")
            if dropped:
                self.post("/disconnect")
            return self.original_wait(operation, 0)

        for dropped in (False, True):
            with self.subTest(dropped=dropped), mock.patch.object(self.workspace, "wait_operation", side_effect=leave):
                result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path)
                source, later = result["results"]
                self.assertEqual((source["state"], source.get("retryable"), source.get("confirmed"), later["state"]),
                                 ("uncertain" if dropped else "delivered", False, False, "skipped"))
                self.assertIn(source["id"], source["hint"])
                if not dropped:
                    self.post("/operation/result", id=source["id"], outcome="rejected", details={"write_attempted": False})

    def test_a_replacement_after_an_ack_cannot_start_delivery_to_the_next_place(self):
        self.local("return 2\n")

        def changed(operation, timeout):
            answer = self.deliver(operation, timeout)
            replacement = self.record("return 2\n")
            replacement["metadata"]["instance_id"] = "replacement"
            self.post("/changes", scripts=[replacement])
            return answer

        with mock.patch.object(self.workspace, "wait_operation", side_effect=changed):
            result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path)
        source, later = result["results"]
        self.assertFalse(source["ok"])
        self.assertEqual(later["state"], "skipped")
        self.assertNotIn("confirmed_sha256", source)
        self.assertEqual(self.post("/heartbeat", place=2)["operations"], [])

    def test_a_replacement_after_unchanged_cannot_start_the_next_place(self):
        queue = self.workspace.queue_apply

        def changed(place, *args, **kwargs):
            answer = queue(place, *args, **kwargs)
            if place == "main":
                self.assertEqual(answer["state"], "unchanged")
                replacement = self.record()
                replacement["metadata"]["instance_id"] = "replacement"
                self.post("/changes", scripts=[replacement])
            return answer

        with mock.patch.object(self.workspace, "queue_apply", side_effect=changed):
            result = self.run_batch()
        source, later = result["results"]
        self.assertFalse(source["ok"])
        self.assertEqual(later["state"], "skipped")
        self.assertNotIn("confirmed_sha256", source)

    def test_the_same_text_in_a_replacement_target_does_not_identify_it(self):
        self.local("return 2\n")

        def replace_target(event):
            if event["phase"] == "applying" and event["target_place"] == "hub":
                replacement = self.record()
                replacement["metadata"]["instance_id"] = "new-instance"
                self.post("/changes", place=2, scripts=[replacement])

        result = self.run_batch(progress=replace_target, wait=0)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["results"][1]["details"]["code"], "identity_changed")
        self.assertEqual(self.post("/heartbeat", place=2)["operations"], [])

    def test_read_only_owner_at_dispatch_blocks_the_write(self):
        self.local("return 2\n")
        owner = edit_owner.read(self.workspace, "main")
        readonly = edit_owner.View("ready", edit_owner.OBSERVER, owner.identity, read_only=True)
        with mock.patch.object(edit_owner, "read", return_value=readonly):
            result = self.run_batch(force=True)
        self.assertEqual([row["state"] for row in result["results"]], ["failed", "skipped"])
        self.assertEqual(result["results"][0]["details"]["code"], "observer_read_only")
        self.assertEqual(self.post("/heartbeat")["operations"], [])

    def test_replaced_snapshot_inside_enqueue_stops_the_batch(self):
        self.local("return 2\n")
        queue_apply = self.workspace.queue_apply

        def changed(*args, **kwargs):
            self.snapshot()
            return queue_apply(*args, **kwargs)

        with mock.patch.object(self.workspace, "queue_apply", side_effect=changed):
            result = self.run_batch()
        self.assertEqual([row["state"] for row in result["results"]], ["failed", "skipped"])
        self.assertEqual(result["results"][0]["details"]["code"], "edit_owner_changed")
        self.assertEqual(self.post("/heartbeat")["operations"], [])

    def test_replaced_snapshot_during_confirmation_does_not_start_the_next_place(self):
        self.local("return 2\n")

        def changed(operation, timeout):
            delivered = self.deliver(operation, timeout)
            self.snapshot([self.record("return 2\n")])
            return delivered

        with mock.patch.object(self.workspace, "wait_operation", side_effect=changed):
            result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path)
        source, later = result["results"]
        self.assertEqual((source["state"], source["retryable"], later["state"]), ("uncertain", False, "skipped"))
        self.assertNotIn("confirmed_sha256", source)
        self.assertEqual(self.workspace.operation(source["id"])["state"], "applied")

    def test_lost_wait_retains_the_operation_id_and_never_reports_refusal(self):
        self.local("return 2\n")

        def lost(operation, timeout):
            self.post("/heartbeat")
            raise OSError("lost answer")

        with mock.patch.object(self.workspace, "wait_operation", side_effect=lost) as wait:
            result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path)
        source, later = result["results"]
        self.assertEqual((source["state"], source["retryable"], later["state"]), ("uncertain", False, "skipped"))
        self.assertEqual(self.workspace.operation(source["id"])["state"], "delivered")
        self.assertEqual(wait.call_count, 1)

    def test_acknowledgement_without_an_echo_is_applied_but_not_confirmed(self):
        self.local("return 2\n")

        def answer(operation, timeout):
            self.post("/heartbeat")
            self.post("/operation/result", id=operation, outcome="applied")
            return self.original_wait(operation, 0)

        with mock.patch.object(self.workspace, "wait_operation", side_effect=answer):
            result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path)
        source, later = result["results"]
        self.assertEqual((source["state"], source["observed"], source["ok"]), ("applied", 0, False))
        self.assertEqual((source["confirmed"], source["retryable"], later["state"]), (False, False, "skipped"))

    def test_changed_confirmed_hash_is_not_reported_as_success(self):
        self.local("return 2\n")

        def deliver_then_change(operation_id, timeout):
            self.deliver(operation_id, timeout)
            self.post("/changes", scripts=[self.record("return 'newer'\n")])
            return self.workspace.operation(operation_id)

        with mock.patch.object(self.workspace, "wait_operation", side_effect=deliver_then_change):
            result = multi_apply.apply_to_places(self.workspace, "main,hub", self.path)
        self.assertEqual(result["results"][0]["state"], "failed")
        self.assertEqual(result["results"][1]["state"], "skipped")

    def test_pause_is_preserved_and_reported_per_target(self):
        self.workspace.set_outbound_paused(True, place="hub")
        result = self.run_batch()
        self.assertEqual(result["state"], "partial")
        self.assertIn("paused", result["results"][1]["error"])

    def test_later_target_failure_does_not_prevent_an_independent_target(self):
        self.workspace.config["places"]["other"] = {"place_id": 3}
        self.snapshot(place=3)
        self.local("return 'shared'\n")
        atomic_write(self.workspace.work_file("hub", self.path), "return 'keep hub edit'\n")
        result = self.run_batch("main,hub,other")
        self.assertEqual(result["state"], "partial")
        self.assertEqual([row["state"] for row in result["results"]], ["applied", "failed", "applied"])
        self.assertEqual(read_text(self.workspace.work_file("other", self.path)), "return 'shared'\n")
        self.assertEqual(read_text(self.workspace.work_file("hub", self.path)), "return 'keep hub edit'\n")

    def test_failed_open_is_reported_for_the_target(self):
        self.post("/disconnect", place=2)
        self.open.side_effect = OSError("Studio launcher unavailable")
        result = self.run_batch()
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["results"][1]["error"], "Studio launcher unavailable")

    def test_invalid_selection_is_rejected_before_launch_or_delivery(self):
        for selection in ("", "main,", "main,main", "main,unknown"):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                self.run_batch(selection)
        self.open.assert_not_called()

    def test_cli_dispatch_and_exit_status_for_partial_results(self):
        self.workspace.set_outbound_paused(True, place="hub")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--root", str(self.root), "apply", "--places", "main,hub", "--path", self.path])
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue(), "")
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["source_place"], "main")
        self.assertEqual(result["state"], "partial")

    def test_cli_place_selection_is_exclusive(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser().parse_args(["apply", "--place", "main", "--places", "main,hub", "--path", self.path])

    def test_cli_rejects_empty_batch_before_opening_studio(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(io.StringIO()):
            code = main(["--root", str(self.root), "apply", "--places", "", "--path", self.path])
        self.assertEqual(code, 1)
        self.assertIn("comma-separated place aliases", json.loads(stderr.getvalue())["error"])
        self.open.assert_not_called()

    def test_cli_reports_success_after_batch_confirmation(self):
        self.local("return 'shared'\n")
        with mock.patch.object(type(self.workspace), "wait_operation", side_effect=self.deliver):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = main(["--root", str(self.root), "apply", "--places", "main,hub", "--path", self.path])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
