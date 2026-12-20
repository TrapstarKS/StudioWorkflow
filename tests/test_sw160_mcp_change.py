"""A disposable protocol snapshot. No native compiler, Studio, network or observer."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import bridge, change, mcp


class ChangeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = {"version": 1, "installation_id": "0123456789abcdef", "minimum_observer_protocol": 2,
                  "places": {"main": {"place_id": 1}}, "port": 30900}
        (self.root / "studio-workflow.json").write_text(json.dumps(config))
        self.ws = bridge.Workspace(self.root)
        self.addCleanup(self.ws.close)
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.path = "ReplicatedStorage/ExampleConfig.luau"
        self.before = "return {\n  Delay = 10,\n}\n"
        self.after = self.before.replace("10", "12")
        self.file = self.ws.work_file("main", self.path)
        self.entry = {"path": self.path, "old": "10", "new": "12"}
        self.post("/snapshot/start", count=1, snapshot_id="fixture")
        self.post("/snapshot/batch", scripts=[self.record(self.before)], snapshot_id="fixture")
        self.post("/snapshot/finish", snapshot_id="fixture")
        self.compiler = self.enterContext(mock.patch.object(change.syntax, "check_syntax",
                                                             return_value={"checked": 1, "ok": True}))
        self.wait = self.enterContext(mock.patch.object(mcp, "wait_for_change", return_value={"all_synced": False}))
        self.save = self.enterContext(mock.patch.object(mcp, "tool_studio", return_value={"state": "unconfirmed"}))
        self.proof = self.enterContext(mock.patch.object(mcp, "saved_proof", side_effect=AssertionError))
        self.enterContext(mock.patch.object(self.game, "bridge_health", side_effect=AssertionError))

    def post(self, route, **fields):
        return self.ws.receive(route, {"place_id": 1, "session": "fixture", "epoch": 1, "mode": "Edit",
                                       "protocol_version": 2, **fields})

    def record(self, source):
        return {"path": self.path, "source": source, "instance_path": "ReplicatedStorage.ExampleConfig",
                "metadata": {"instance_id": "instance-one"}, "sync_status": "Bridge"}

    def invoke(self, **args):
        return mcp.call_tool(self.game, "change", {"edits": [self.entry], **args})

    def test_batch_and_event_cursor(self):
        args = {"paths": [self.path, {"path": self.path, "start": 2, "lines": 1}]}
        files = mcp.call_tool(self.game, "read", args)["files"]
        self.assertEqual(files[1]["lines"], ["  Delay = 10,\n"])
        self.assertEqual(mcp.call_tool(self.game, "read_script", args)["files"], files)
        parsed = cli.parser().parse_args(["read", "--root", str(self.root), "--batch", json.dumps(args["paths"])])
        self.assertEqual(cli.execute(parsed)["files"], files)
        first = mcp.call_tool(self.game, "place_diff", {})
        self.post("/changes", scripts=[self.record(self.after)])
        page = mcp.call_tool(self.game, "place_diff", {"since": first["cursor"]})
        self.assertEqual([(r["kind"], r["path"]) for r in page["events"]], [("changed", self.path)])
        self.assertFalse(mcp.call_tool(self.game, "place_diff", {"since": page["cursor"]})["events"])

    def test_invalid_edits_and_unsafe_save_are_rejected_before_check(self):
        for args in ({"save": True}, {"save": True, "confirm": "true"}, {"publish": True}, {"sync": False},
                     {"edits": [self.entry] * 2}, {"edits": [{**self.entry, "path": "../bad.luau"}]},
                     {"edits": [{**self.entry, "sha256": "0" * 64}]}, {"edits": [{**self.entry, "old": " "}]}):
            with self.subTest(args=args), self.assertRaises((ValueError, mcp.ToolError)):
                self.invoke(**args)
        self.compiler.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(bridge.read_text(self.file), self.before)

    def test_syntax_failure_only_ever_touches_staging(self):
        def compile_staged(root, place, paths, limit):
            self.assertEqual(bridge.read_text(self.file), self.before)
            self.assertEqual(bridge.read_text(Path(root, "studio", place, "Files", paths[0])), self.after)
            return {"checked": 1, "ok": False}
        self.compiler.side_effect = compile_staged
        self.assertEqual(self.invoke()["code"], "syntax_failed")
        self.assertEqual(bridge.read_text(self.file), self.before)
        self.assertFalse(list(self.game.state.glob("change-*/studio")))
        self.wait.assert_not_called()

    def test_epoch_change_during_check_blocks_the_commit(self):
        def changed(*args, **kwargs):
            self.post("/heartbeat", epoch=2, mode="Play")
            return {"checked": 1, "ok": True}
        self.compiler.side_effect = changed
        self.assertFalse(self.invoke()["ok"])
        self.assertEqual(bridge.read_text(self.file), self.before)
        self.wait.assert_not_called()

    def test_timeout_before_dispatch_restores_the_file(self):
        report = self.invoke(save=True, confirm=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["rollback"], {self.path: "restored"})
        self.assertEqual(bridge.read_text(self.file), self.before)
        self.save.assert_not_called()

    def test_second_replace_failure_rolls_back_the_first_file(self):
        other = "ReplicatedStorage/OtherConfig.luau"
        self.post("/changes", scripts=[{**self.record(self.before), "path": other,
                                       "metadata": {"instance_id": "instance-two"},
                                       "instance_path": "ReplicatedStorage.OtherConfig"}])
        original = bridge.atomic_write
        def write(path, *args, **kwargs):
            if path.name == "OtherConfig.luau":
                raise PermissionError("second file unavailable")
            return original(path, *args, **kwargs)
        self.compiler.return_value = {"checked": 2, "ok": True}
        with mock.patch.object(bridge, "atomic_write", side_effect=write):
            report = self.invoke(edits=[self.entry, {**self.entry, "path": other}])
        self.assertFalse(report["ok"])
        self.assertEqual(report["write_unconfirmed"], other)
        self.assertEqual(report["rollback"], {self.path: "restored"})
        self.assertEqual(bridge.read_text(self.file), self.before)
        self.assertEqual(bridge.read_text(self.ws.work_file("main", other)), self.before)
        self.wait.assert_not_called()

    def test_file_lock_excludes_other_commands(self):
        lock = change.lock_path(self.game, "main", self.path)
        with lock.open("a+b") as stream:
            bridge.lock_file(stream, blocking=False)
            for name, args in (("change", {"edits": [self.entry]}), ("apply", {"path": self.path}),
                               ("hold", {"path": self.path, "action": "checkout"}),
                               ("wait_synced", {"paths": [self.path]})):
                with self.subTest(tool=name), self.assertRaisesRegex((ValueError, mcp.ToolError), "owns"):
                    mcp.call_tool(self.game, name, args)
        self.assertFalse(change.locked(self.game, "main", self.path))
        self.compiler.assert_not_called()

    def test_rollback_preserves_another_writer(self):
        def changed(*args):
            self.file.write_text("another edit", encoding="utf-8")
            return {"all_synced": False}
        self.wait.side_effect = changed
        report = self.invoke()
        self.assertEqual(report["rollback"][self.path], "preserved_conflict")
        self.assertEqual(bridge.read_text(self.file), "another edit")

    def test_pending_operation_is_never_reverted(self):
        def queued(*args):
            self.ws.queue_apply("main", self.path)
            return {"all_synced": False}
        self.wait.side_effect = queued
        result = self.invoke()
        self.assertEqual(result["delivery"], "unknown")
        self.assertEqual(bridge.read_text(self.file), self.after)

    def observe(self, *args):
        self.assertTrue(change.locked(self.game, "main", self.path))
        self.post("/changes", scripts=[self.record(self.after)])
        return {"all_synced": True}

    def test_uncertain_save_needs_exact_content_proof(self):
        self.wait.side_effect = self.observe
        self.proof.side_effect = None
        self.proof.return_value = {"ok": True, "scripts": [{"path": self.path, "saved_sha": bridge.digest(self.after)}],
                                   "version": 4}
        report = self.invoke(save=True, confirm=True)
        self.assertTrue(report["ok"])
        self.assertEqual(report["save"], "unconfirmed")
        self.assertFalse(report["receipt_confirmed"])
        self.assertFalse(report["instance_edits_verified"])
        self.assertEqual(report["content_proof"], "sha256")
        self.assertTrue(report["saved_content"])
        self.assertEqual(report["version"], 4)
        self.assertIn("config-only", report["play_test"])
        self.save.assert_called_once()

    def test_refused_save_cannot_succeed_from_an_existing_copy(self):
        self.wait.side_effect = self.observe
        self.save.return_value = {"state": "failed", "via": "studio-mcp", "code": "save_failed"}
        self.proof.side_effect = None
        self.proof.return_value = {"ok": True, "scripts": [{"path": self.path, "saved_sha": bridge.digest(self.after)}],
                                   "version": 4}
        report = self.invoke(save=True, confirm=True)
        self.assertFalse(report["ok"])
        self.assertEqual((report["phase"], report["save"], report["code"]), ("save", "failed", "save_failed"))
        self.assertEqual(report["delivery"], "observed")
        self.assertFalse(report["retry_safe"])
        self.assertNotIn("saved_content", report)
        self.assertEqual(bridge.read_text(self.file), self.after)
        self.save.assert_called_once()
        self.proof.assert_not_called()

    def test_explicit_failure_wins_even_with_a_version(self):
        self.wait.side_effect = self.observe
        self.save.return_value = {"state": "saved", "ok": False, "via": "studio-mcp", "version": 7}
        report = self.invoke(save=True, confirm=True)
        self.assertFalse(report["ok"])
        self.assertFalse(report["receipt_confirmed"])
        self.assertEqual(report["code"], "save_failed")
        self.assertEqual(report["save"], "failed")
        self.assertEqual(report["phase"], "save")
        self.assertNotIn("saved_content", report)
        self.save.assert_called_once()
        self.proof.assert_not_called()

    def test_timing_evidence_pins_the_version_for_hash_proof(self):
        self.wait.side_effect = self.observe
        self.save.return_value = {"state": "saved", "via": "studio-mcp", "version": 7, "receipt_confirmed": False,
                                  "proof": "cloud_version_after_script_edit"}
        self.proof.side_effect = None
        self.proof.return_value = {"ok": True, "scripts": [{"path": self.path, "saved_sha": bridge.digest(self.after)}],
                                   "version": 7}
        report = self.invoke(save=True, confirm=True)
        self.assertTrue(report["ok"])
        self.assertFalse(report["receipt_confirmed"])
        self.assertFalse(report["instance_edits_verified"])
        self.assertEqual(report["proof"], "cloud_version_after_script_edit")
        self.assertEqual(report["content_proof"], "sha256")
        self.assertEqual(report["version"], 7)
        self.save.assert_called_once()
        self.proof.assert_called_once_with(self.game, "main", {"paths": [self.path], "version": 7})

    def test_matching_hash_in_a_different_version_does_not_confirm_the_receipt_version(self):
        self.wait.side_effect = self.observe
        self.save.return_value = {"state": "saved", "via": "studio-mcp", "version": 7}
        self.proof.side_effect = None
        self.proof.return_value = {"ok": True, "scripts": [{"path": self.path, "saved_sha": bridge.digest(self.after)}],
                                   "version": 8}
        report = self.invoke(save=True, confirm=True)
        self.assertFalse(report["ok"])
        self.assertTrue(report["receipt_confirmed"])
        self.assertEqual(report["save_version"], 7)
        self.assertNotIn("saved_content", report)
        self.save.assert_called_once()

    def test_wrong_saved_hash_never_causes_a_second_save(self):
        self.wait.side_effect = self.observe
        self.proof.side_effect = None
        self.proof.return_value = {"ok": True, "scripts": [{"path": self.path, "saved_sha": bridge.digest(self.before)}],
                                   "version": 4}
        report = self.invoke(save=True, confirm=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["delivery"], "observed")
        self.assertEqual(bridge.read_text(self.file), self.after)
        self.save.assert_called_once()
