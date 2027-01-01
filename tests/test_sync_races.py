"""Local files can change while the bridge holds its SQLite writer lock."""

from pathlib import Path
import unittest
from unittest.mock import patch

import test_workflow as fixtures
from studioworkflow import bridge


class LocalRaceTests(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.snapshot()
        self.file = self.workspace.work_file("main", self.path)

    def save_during_write(self, action):
        write = bridge.atomic_write
        newer = "return 'new local edit'\n"

        def update(file, *args, **options):
            if file == self.file:
                self.local(newer)
            return write(file, *args, **options)

        with patch.object(bridge, "atomic_write", side_effect=update):
            with self.assertRaises(bridge.FileChanged):
                action()
        self.assertEqual(bridge.read_text(self.file), newer)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT source FROM file_bases").fetchone()[0], "return 1\n")
        self.assertEqual(self.post("/heartbeat")["operations"], [])

    def test_rebase_preserves_an_edit_saved_while_choosing_the_place_version(self):
        self.workspace.checkout("main", self.path)
        self.post("/changes", scripts=[self.record("return 'remote'\n")])
        for keep in (None, "studio"):
            with self.subTest(keep=keep):
                self.local("return 1\n")
                self.save_during_write(lambda: self.workspace.rebase("main", self.path, keep))

    def test_shared_source_already_in_the_place_does_not_replace_an_edit_saved_during_apply(self):
        self.workspace.checkout("main", self.path)
        shared = "return 'shared'\n"
        self.post("/changes", scripts=[self.record(shared)])
        self.save_during_write(lambda: self.workspace.queue_apply("main", self.path, source=shared, force=True))

    def test_removal_preserves_a_new_edit_saved_while_archiving_the_original(self):
        archive = self.workspace.archive
        original, newer = "return 1\r\n", "return 'new local edit'\n"
        self.local(original)

        def update(db, source):
            if source == original:
                self.local(newer)
            return archive(db, source)

        with patch.object(self.workspace, "archive", side_effect=update):
            self.post("/changes", deleted=[self.path])
        self.assertEqual(bridge.read_text(self.file), newer)
        change, = self.workspace.changes("main")["changes"]
        self.assertEqual((change["state"], change["studio_changed"]), ("modified", True))

    def test_removal_checks_the_file_it_actually_took(self):
        rename = Path.rename
        newer = "return 'saved just before removal'\n"

        def replace(file, destination):
            if file == self.file:
                self.local(newer)
            return rename(file, destination)

        with patch.object(Path, "rename", replace):
            self.post("/changes", deleted=[self.path])
        self.assertEqual(bridge.read_text(self.file), newer)
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])

    def test_a_removal_never_overwrites_an_occupied_recovery_file(self):
        folder = self.file.parent / ".workflow-remove-used"
        folder.mkdir()
        saved = folder / "saved"
        saved.write_text("existing edit", encoding="utf-8")
        with patch.object(bridge.tempfile, "mkdtemp", return_value=str(folder)):
            with self.assertRaises(bridge.FileChanged):
                self.post("/changes", deleted=[self.path])
        self.assertEqual(bridge.read_text(self.file), "return 1\n")
        self.assertEqual(bridge.read_text(saved), "existing edit")

    def test_recovery_of_a_raced_removal_never_overwrites_a_second_save(self):
        rename = Path.rename
        first, second = "return 'first'\n", "return 'second'\n"

        def replace(file, destination):
            self.local(first)
            detached = rename(file, destination)
            self.local(second)
            return detached

        with patch.object(Path, "rename", replace), self.assertRaises(bridge.FileChanged) as caught:
            self.post("/changes", deleted=[self.path])
        self.assertEqual(bridge.read_text(self.file), second)
        kept, = self.file.parent.glob(".workflow-remove-*/*")
        self.assertEqual(bridge.read_text(kept), first)
        self.assertIn(str(kept), str(caught.exception))
        self.assertFalse(kept.name.endswith(".luau"))

    def test_one_changes_request_cannot_confirm_then_delete_or_replace_the_same_script(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        echo = self.record("return 2\n")
        for payload in ({"scripts": [echo], "deleted": [self.path]}, {"scripts": [echo, self.record()]}):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, "Duplicate script path"):
                    self.post("/changes", **payload)
                self.assertEqual(self.workspace.operation(operation)["state"], "delivered")
                self.assertEqual(bridge.read_text(self.file), echo["source"])
                self.assertEqual(bridge.read_text(self.workspace.source_file("main", self.path)), "return 1\n")

    def rename(self):
        moved = "ReplicatedStorage/Renamed.luau"
        self.post("/changes", scripts=[self.record(path=moved)], deleted=[self.path])
        self.assertEqual(bridge.read_text(self.workspace.work_file("main", moved)), "return 1\n")
        self.assertEqual(bridge.read_text(self.file), "return 2\n")
        return moved

    def test_a_rename_withdraws_only_a_write_that_never_left_the_queue(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)["id"]
        self.rename()
        self.assertEqual(self.post("/heartbeat")["operations"], [])
        result = self.workspace.operation(operation)
        self.assertEqual((result["state"], result["result"]["delivery"]), ("expired", "not_delivered"))

    def test_a_rename_cannot_cancel_an_operation_already_handed_out(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        moved = self.rename()
        self.assertEqual(self.workspace.operation(operation)["state"], "delivered")
        bridge.atomic_write(self.workspace.work_file("main", moved), "return 2\n")
        with self.assertRaises(bridge.ApplyConflict) as refused:
            self.workspace.queue_apply("main", moved, force=True)
        self.assertEqual(refused.exception.details["operation_id"], operation)
        self.snapshot([self.record(path=moved)])
        self.assertEqual(self.workspace.operation(operation)["state"], "uncertain")
        with self.assertRaises(bridge.ApplyConflict):
            self.workspace.queue_apply("main", moved)
        self.assertEqual(self.post("/heartbeat")["operations"], [])
        self.post("/operation/result", id=operation, outcome="rejected", details={"write_attempted": False})
        self.assertEqual(self.workspace.queue_apply("main", moved)["state"], "queued")

    def test_a_rename_cannot_confirm_a_write_at_the_new_path(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        moved = self.rename()
        self.file.unlink()
        self.workspace.rebase("main", self.path)
        self.post("/heartbeat")
        for state in ("delivered", "uncertain", "applied"):
            if state == "uncertain":
                self.snapshot([self.record(path=moved)])
            elif state == "applied":
                self.post("/operation/result", id=operation, outcome="applied")
            with self.subTest(state=state):
                item, = self.workspace._wait_answer("main", [moved])["files"]
                self.assertFalse(item["confirmed"])
                self.assertEqual((item["operation_id"], item["operation_state"]), (operation, state))
                checked = self.workspace.verify("main")
                self.assertFalse(checked["in_sync"])
                self.assertEqual(checked["pending_writes"], [{"path": moved, "state": state}])
                self.assertEqual(self.workspace._other_files("main", set())["files"],
                                 [{"path": moved, "state": "uncertain" if state == "uncertain" else "pending"}])
                with self.assertRaises(bridge.ApplyConflict):
                    self.workspace.queue_apply("main", moved, force=True, source="return 2\n")

    def test_a_rename_keeps_the_file_when_the_ack_arrived_before_the_echo(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        self.post("/operation/result", id=operation, outcome="applied")
        moved = self.rename()
        self.assertFalse(self.workspace._wait_answer("main", [moved])["files"][0]["confirmed"])

    def test_reused_instance_ids_in_another_session_do_not_block_an_unrelated_path(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        self.post("/disconnect")
        other = "ReplicatedStorage/Unrelated.luau"
        self.snapshot([self.record(path=other)], session="b")
        bridge.atomic_write(self.workspace.work_file("main", other), "return 3\n")
        self.assertEqual(self.workspace.queue_apply("main", other)["state"], "queued")
        self.assertEqual(self.workspace.operation(operation)["state"], "uncertain")

    def test_a_later_epoch_does_not_inherit_the_rename_guard(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        moved = self.rename()
        envelope = dict(protocol_version=2, epoch=1, snapshot_id="fresh")
        self.post("/snapshot/start", count=1, **envelope)
        self.post("/snapshot/batch", scripts=[self.record(path=moved)], **envelope)
        self.post("/snapshot/finish", **envelope)
        bridge.atomic_write(self.workspace.work_file("main", moved), "return 3\n")
        self.assertEqual(self.workspace.queue_apply("main", moved)["state"], "queued")
        self.assertEqual(self.workspace.operation(operation)["state"], "uncertain")
