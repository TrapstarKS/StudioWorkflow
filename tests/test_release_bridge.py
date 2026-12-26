import io
import os
import unittest
from unittest.mock import patch

from studioworkflow import config, diagnostics, edit_owner, observer_recovery, packages, studio

if __package__:
    from . import test_studio, test_sw186_observer
else:
    import test_studio
    import test_sw186_observer


class RecoveryGuards(unittest.TestCase):
    setUp = test_sw186_observer.RecoverObserverTests.setUp
    index = test_sw186_observer.RecoverObserverTests.index

    def test_reopened_workspace_must_match_expected_place(self):
        with patch.dict(os.environ, {config.EXPECT_PLACE: "2"}), self.assertRaisesRegex(ValueError, config.EXPECT_PLACE):
            observer_recovery.recover(self.root, "main", confirm=True)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(self.guard.exists())

    def test_longer_pid_with_same_prefix_does_not_match(self):
        self.session = self.session.replace("tc2a", "tc2a0")
        self.index()
        with self.assertRaisesRegex(ValueError, "indexed session"):
            observer_recovery.recover(self.root, "main", confirm=True)
        with self.ws.connect() as db:
            self.assertFalse(self.ws._retired(db, "main", self.session))
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_collision_is_reported_even_with_another_ready_place(self):
        self.ws.config["places"]["other"] = {"place_id": 2}
        views = [edit_owner.View("ready", edit_owner.PLUGIN),
                 edit_owner.View("recovering", edit_owner.OBSERVER, why="script_path_collision")]
        issues = []
        with patch.object(edit_owner, "read", side_effect=views):
            diagnostics._check_observers(self.ws, lambda *args, **fields: issues.append(fields))
        self.assertEqual(issues, [{"place": "other", "code": "script_path_collision"}])


class PublishGuards(unittest.TestCase):
    setUp = test_studio.PublishTest.setUp
    run_publish = test_studio.PublishTest.run_publish

    def test_non_boolean_confirmation_does_not_upload(self):
        for confirm in ("false", 1):
            result, _, download, upload = self.run_publish(confirm=confirm)
            self.assertEqual(result["state"], "dry_run")
            download.assert_not_called()
            upload.assert_not_called()

    def test_non_boolean_confirmation_does_not_restart(self):
        with (patch.object(packages, "read_key", return_value="key"),
              patch.object(studio, "universe_of", return_value=3), patch.object(packages, "call") as send):
            result = studio.restart_servers(self.workspace, ["main"], confirm="false")
            self.assertEqual(result["state"], "dry_run")
            send.assert_not_called()

    def test_undecodable_success_is_not_safe_to_repeat(self):
        reply = io.BytesIO(b"[" * 10000 + b"]" * 10000)
        with patch.object(packages, "tls_context"), patch.object(packages, "urlopen", return_value=reply) as send:
            with self.assertRaises(packages.LostWrite):
                studio.upload_place("key", 3, 4, b"<roblox!")
            send.assert_called_once()
