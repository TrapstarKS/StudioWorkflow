from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import sqlite3
import unittest
from unittest import mock

import test_workflow as fixtures
from studioworkflow import publication, studio
from studioworkflow.__main__ import main
from studioworkflow.bridge import Workspace, atomic_write, digest


class PublicationTest(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.snapshot()
        self.snapshot([self.record("return 2\n")], place=2)

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--root", str(self.root), *arguments])
        return code, stdout.getvalue(), stderr.getvalue()

    def cloud(self, *, safe=True, version=7, download=None, upload=None):
        stack = ExitStack()
        stack.enter_context(mock.patch.object(studio.packages, "read_key", return_value="private-key"))
        stack.enter_context(mock.patch.object(studio, "universe_of", return_value=9))
        stack.enter_context(mock.patch.object(studio, "save_status", return_value={
            "latest_version": 40, "safe_to_close": safe}))
        stack.enter_context(mock.patch.object(studio, "latest_saved_version", return_value=version))
        stack.enter_context(mock.patch.object(studio, "studio_pids", return_value=[]))
        downloaded = stack.enter_context(mock.patch.object(studio, "download_place", return_value=b"<roblox!whole-place",
                                                         side_effect=download))
        uploaded = stack.enter_context(mock.patch.object(studio, "upload_place", return_value=8, side_effect=upload))
        return stack, downloaded, uploaded

    def test_a_publish_without_an_answer_names_the_version_from_before(self):
        stack, _, _ = self.cloud(upload=studio.LostWrite("Roblox Assets API returned 503", studio.PUBLISH_LOST))
        with stack, self.assertRaisesRegex(studio.LostWrite, "503.*may be live.*Before this call it was 7") as failed:
            studio.publish_place(self.workspace, "main", confirm=True)
        self.assertEqual(failed.exception.details["code"], "delivery_unknown")

    def test_a_cancelled_publish_sends_nothing(self):
        for asked in (1, 2):  # before the download, and after it
            answers = iter([False] * (asked - 1) + [True])
            stack, _, upload = self.cloud()
            with self.subTest(asked=asked), stack, self.assertRaisesRegex(RuntimeError, "Cancelled. Nothing was sent"):
                studio.publish_place(self.workspace, "main", confirm=True, calls=mock.Mock(gave_up=lambda: next(answers)))
            upload.assert_not_called()

    def test_diff_reads_observed_inventory_not_editable_files(self):
        atomic_write(self.workspace.work_file("main", self.path), "local destination")
        atomic_write(self.workspace.work_file("hub", self.path), "local source")
        result = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(result["paths"], [self.path])
        self.assertEqual(result["changed_files"], 1)
        self.assertEqual(result["changes"][0]["source_sha256"], digest("return 2\n"))
        self.assertEqual(result["changes"][0]["destination_sha256"], digest("return 1\n"))
        self.assertFalse(result["covers_saved_payload"])
        self.assertIn("saved cloud place", " ".join(result["limitations"]))
        self.assertNotIn("private-key", json.dumps(result))

    def test_diff_covers_added_removed_and_metadata_changes(self):
        modified = self.record()
        modified["metadata"].update(enabled=False, tags=["b", "a"])
        self.snapshot([modified, self.record(path="ServerScriptService/Removed.luau")])
        incoming = self.record()
        incoming["metadata"].update(enabled=True, tags=["a", "b"])
        self.snapshot([incoming, self.record(path="ServerScriptService/Added.luau")], place=2)
        result = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(result["counts"], {"added": 1, "modified": 1, "removed": 1})
        self.assertEqual(result["paths"], sorted(result["paths"]))
        self.assertTrue(next(change for change in result["changes"] if change["path"] == self.path)["metadata_changed"])

    def test_per_session_identity_and_tag_order_are_not_publish_differences(self):
        old, new = self.record(), self.record()
        old["metadata"].update(instance_id="old", tags=["b", "a"], non_script_children=[
            {"name": "B", "class": "Part"}, {"name": "A", "class": "Part"}])
        new["metadata"].update(instance_id="new", tags=["a", "b"], non_script_children=[
            {"name": "A", "class": "Part"}, {"name": "B", "class": "Part"}])
        self.snapshot([old])
        self.snapshot([new], place=2)
        self.assertEqual(publication.payload_diff(self.workspace, "main", "hub")["changed_files"], 0)

    def test_offline_complete_inventories_are_labelled_and_can_be_compared(self):
        with self.workspace.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=0")
        result = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(result["state"], "available")
        self.assertEqual(result["snapshots"]["main"]["state"], "offline")
        self.assertTrue(result["snapshots"]["main"]["complete"])

    def test_closed_destination_uses_proven_last_complete_inventory(self):
        self.post("/disconnect")
        audit = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(audit["state"], "available")
        self.assertEqual(audit["snapshots"]["main"]["state"], "offline")
        self.assertEqual(audit["snapshots"]["main"]["inventory_state"], "historical")
        self.assertFalse(audit["snapshots"]["main"]["complete"])
        self.assertTrue(audit["snapshots"]["main"]["usable"])
        stack, _, upload = self.cloud()
        with stack:
            result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
        self.assertEqual(result["state"], "published")
        upload.assert_called_once()

    def test_new_partial_snapshot_cannot_reuse_a_closed_historical_inventory(self):
        self.post("/disconnect")
        self.post("/snapshot/start", count=2)
        audit = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(audit["state"], "unavailable")
        self.assertEqual(audit["snapshots"]["main"]["inventory_state"], "partial")
        self.assertFalse(audit["snapshots"]["main"]["usable"])

    def test_missing_partial_and_invalidated_inventories_are_distinguished(self):
        with self.workspace.connect() as connection:
            connection.execute("DELETE FROM sessions WHERE place='hub'")
        missing = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(missing["snapshots"]["hub"]["inventory_state"], "never_observed")
        self.assertIsNone(missing["changed_files"])
        self.post("/snapshot/start", place=2, count=2)
        partial = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(partial["snapshots"]["hub"]["inventory_state"], "partial")
        self.post("/disconnect", place=2)
        invalidated = publication.payload_diff(self.workspace, "main", "hub")
        self.assertEqual(invalidated["snapshots"]["hub"]["inventory_state"], "invalidated")
        self.assertEqual(invalidated["state"], "unavailable")

    def test_ambiguous_and_same_place_audits_are_not_false_zeroes(self):
        result = publication.payload_diff(self.workspace, "main", "main")
        self.assertEqual(result["reason"], "same_place_has_no_published_script_baseline")
        self.assertIsNone(result["changed_files"])
        record = self.record()
        record["metadata"]["ambiguous"] = True
        self.snapshot([record], place=2)
        self.assertEqual(publication.payload_diff(self.workspace, "main", "hub")["reason"], "ambiguous_script_paths")

    def test_read_only_commands_need_no_key_and_create_no_history_database(self):
        with mock.patch.object(studio.packages, "read_key") as key, mock.patch.object(studio.packages, "call") as cloud:
            code, output, errors = self.invoke("payload-diff", "--place", "main", "--from", "hub")
            self.assertEqual((code, errors), (0, ""))
            self.assertEqual(json.loads(output)["paths"], [self.path])
            code, output, errors = self.invoke("publish-history", "--place", "main")
            self.assertEqual((code, errors), (0, ""))
            self.assertEqual(json.loads(output)["publications"], [])
        key.assert_not_called()
        cloud.assert_not_called()
        self.assertFalse((self.workspace.state / "publications.sqlite3").exists())

    def test_dry_run_lists_diff_and_caches_cloud_version_without_publication(self):
        stack, download, upload = self.cloud()
        with stack:
            result = studio.publish_place(self.workspace, "main", source="hub")
        self.assertEqual(result["state"], "dry_run")
        self.assertEqual(result["payload_diff"]["paths"], [self.path])
        download.assert_not_called()
        upload.assert_not_called()
        history = publication.publication_history(self.workspace, "main")
        self.assertEqual(history["publications"], [])
        self.assertEqual(history["places"]["main"]["last_known_cloud_version"]["version"], 7)
        self.assertFalse(history["network"])

    def test_cross_place_confirm_requires_guard_and_rejects_unexpected_paths(self):
        for options, expected in (({}, "audit_required"), ({"only": []}, "audit_blocked"),
                                  ({"only": ["ServerScriptService/Other.luau"]}, "audit_blocked")):
            with self.subTest(options=options):
                stack, download, upload = self.cloud()
                with stack:
                    result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, **options)
                self.assertEqual(result["state"], expected)
                download.assert_not_called()
                upload.assert_not_called()

    def test_guard_cannot_pass_missing_inventory_even_if_paths_are_allowed(self):
        self.post("/snapshot/start", place=2, count=2)
        stack, download, upload = self.cloud()
        with stack:
            result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
        self.assertEqual(result["state"], "audit_blocked")
        download.assert_not_called()
        upload.assert_not_called()

    def test_guarded_publish_sends_full_download_and_records_workspace_history(self):
        self.workspace.set_outbound_paused(True, "keep paused", "hub")
        stack, download, upload = self.cloud()
        with stack:
            result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
        self.assertEqual((result["state"], result["published_version"], result["previous_published_version"]),
                         ("published", 8, 7))
        download.assert_called_once_with("private-key", 2, 40)
        upload.assert_called_once_with("private-key", 9, 1, b"<roblox!whole-place")
        self.assertTrue(self.workspace.status("hub")["hub"]["outbound_paused"])
        recorded = publication.publication_history(Workspace(self.root, read_only=True), "main")["publications"][0]
        self.assertEqual((recorded["place"], recorded["place_id"], recorded["version"], recorded["source_version"]),
                         ("main", 1, 8, 40))
        self.assertEqual(recorded["bytes"], len(b"<roblox!whole-place"))
        self.assertTrue(recorded["timestamp"].endswith("Z"))
        self.assertEqual(recorded, result["publication"])
        self.assertNotIn("private-key", json.dumps(recorded))

    def test_empty_guard_is_an_explicit_zero_difference_expectation(self):
        self.snapshot([self.record()], place=2)
        stack, _, upload = self.cloud()
        with stack:
            code, output, errors = self.invoke("studio-publish", "--place", "main", "--from", "hub", "--confirm", "--only")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(json.loads(output)["publication_guard"]["expected_paths"], [])
        upload.assert_called_once()

    def test_same_place_publish_preserves_headless_flow_but_reports_audit_unavailable(self):
        with self.workspace.connect() as connection:
            connection.execute("DELETE FROM sessions")
        stack, _, upload = self.cloud()
        with stack:
            result = studio.publish_place(self.workspace, "main", confirm=True)
        self.assertEqual(result["state"], "published")
        self.assertEqual(result["payload_diff"]["state"], "unavailable")
        self.assertIsNone(result["payload_diff"]["changed_files"])
        upload.assert_called_once()

    def test_changed_observations_while_downloading_abort_before_upload(self):
        def change_during_download(*_):
            self.post("/changes", place=2, scripts=[self.record("return 3\n")])
            return b"<roblox!whole-place"

        stack, download, upload = self.cloud(download=change_during_download)
        with stack:
            result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
        self.assertEqual(result["state"], "audit_changed")
        download.assert_called_once()
        upload.assert_not_called()

    def test_unsaved_or_failed_upload_never_creates_a_publication_record(self):
        for safe, failure in ((False, None), (True, RuntimeError("upload failed"))):
            stack, download, upload = self.cloud(safe=safe, upload=failure)
            with stack:
                if failure:
                    with self.assertRaisesRegex(RuntimeError, "upload failed"):
                        studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
                else:
                    result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
                    self.assertEqual(result["state"], "not_saved")
                    download.assert_not_called()
            self.assertEqual(publication.publication_history(self.workspace)["total"], 0)

    def test_duplicate_record_never_overwrites_original_publication_evidence(self):
        stack, _, _ = self.cloud()
        with stack:
            result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
        first = result["publication"]
        retry = publication.record_publication(self.workspace, result | {"source_version": 999}, b"different")
        self.assertEqual(retry, first)
        self.assertEqual(publication.publication_history(self.workspace)["total"], 1)

    def test_delayed_cloud_observations_cannot_regress_the_known_version(self):
        publication.record_cloud_version(self.workspace, "main", 10)
        publication.record_cloud_version(self.workspace, "main", 7)
        publication.record_cloud_version(self.workspace, "main", None)
        known = publication.publication_history(self.workspace, "main")["places"]["main"]["last_known_cloud_version"]
        self.assertEqual(known["version"], 10)

    def test_history_write_failure_does_not_disguise_a_successful_upload(self):
        stack, _, upload = self.cloud()
        with stack, mock.patch.object(publication, "record_publication", side_effect=sqlite3.OperationalError("disk full")):
            result = studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
        self.assertEqual(result["state"], "published")
        self.assertFalse(result["history_recorded"])
        upload.assert_called_once()

    def test_dry_run_shows_last_local_publish_and_changes_since_previous_cloud_check(self):
        stack, _, _ = self.cloud()
        with stack:
            studio.publish_place(self.workspace, "main", source="hub", confirm=True, only=[self.path])
        stack, _, _ = self.cloud(version=9)
        with stack:
            result = studio.publish_place(self.workspace, "main", source="hub")
        self.assertEqual(result["last_publication"]["version"], 8)
        self.assertEqual(result["published_version"], 9)
        self.assertTrue(result["published_since_local_record"])
        self.assertTrue(result["published_since_last_check"])
        self.assertEqual(result["previous_cloud_observation"]["version"], 8)
        stack, _, _ = self.cloud(version=None)
        with stack:
            unknown = studio.publish_place(self.workspace, "main", source="hub")
        self.assertIsNone(unknown["published_since_local_record"])
        self.assertIsNone(unknown["published_version"])

    def test_latest_published_version_can_precede_a_full_page_of_autosaves(self):
        first = {"assetVersions": [{"path": f"assets/1/versions/{n}"} for n in range(60, 10, -1)],
                 "nextPageToken": "next/+page"}
        second = {"assetVersions": [{"path": "assets/1/versions/10", "published": True}]}
        with mock.patch.object(studio.packages, "call", side_effect=[first, second]) as calls:
            self.assertEqual(studio.latest_saved_version("fixture", 1, published=True), 10)
        self.assertIn("pageToken=next%2F%2Bpage", calls.call_args.args[0].full_url)
        with mock.patch.object(studio.packages, "call", return_value=first):
            with self.assertRaisesRegex(RuntimeError, "repeated"):
                studio.latest_saved_version("fixture", 1, published=True)

    def test_cli_failure_codes_and_argument_validation(self):
        stack, _, upload = self.cloud()
        with stack:
            code, output, errors = self.invoke("studio-publish", "--place", "main", "--from", "hub", "--confirm")
        self.assertEqual((code, errors), (1, ""))
        self.assertEqual(json.loads(output)["state"], "audit_required")
        upload.assert_not_called()
        code, output, errors = self.invoke("payload-diff", "--place", "main", "--from", "main")
        self.assertEqual((code, errors), (1, ""))
        self.assertIsNone(json.loads(output)["changed_files"])
        for paths in (["../bad.luau"], ["C:\\bad.luau"], ["Model.rbxm"]):
            with self.assertRaises(ValueError):
                publication.expected_paths(paths)
        for limit, offset in ((0, 0), (201, 0), (1, -1)):
            with self.assertRaises(ValueError):
                publication.publication_history(self.workspace, limit=limit, offset=offset)


if __name__ == "__main__":
    unittest.main()
