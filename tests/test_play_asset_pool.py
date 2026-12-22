"""Account worker dispatch, with no native process or account access."""
import json
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool, play_process, playtest


class AccountDispatch(unittest.TestCase):
    def setUp(self):
        self.command = ["play_test", "--asset-auth", "studio"]
        self.job = SimpleNamespace(request={"asset_auth": "studio"}, workspace="workspace")
        self.text = json.dumps(dict(self.job.request, file="input.rbxl"))
        self.environment = {"TMPDIR": "scratch"}
        self.pool = self.enterContext(mock.patch.object(play_pool, "run"))
        self.child = self.enterContext(mock.patch.object(play_process, "run"))
        self.child.return_value = subprocess.CompletedProcess([], 0, "fresh", "")
        self.enterContext(mock.patch.object(playtest, "_private_guest", side_effect=AssertionError))
        self.enterContext(mock.patch.object(play_pool, "_key", side_effect=AssertionError))

    def dispatch(self):
        return playtest.Job.run(self.job, self.command, self.text, 9, self.environment)

    def test_account_request_keeps_its_original_flags_and_payload(self):
        self.pool.return_value = (0, "pooled", "")
        with mock.patch.object(playtest.time, "monotonic", return_value=10):
            self.assertEqual(self.dispatch(), (0, "pooled", ""))
        self.pool.assert_called_once_with(self.job, self.command, json.loads(self.text), self.text, 19, self.environment)
        self.child.assert_not_called()

    def test_isolated_attempt_uses_only_remaining_time_and_no_guest_cache(self):
        for answer in (False, None):
            self.pool.return_value = answer
            with mock.patch.object(playtest.time, "monotonic", side_effect=[10, 12]):
                self.assertEqual(self.dispatch(), (0, "fresh", ""))
            self.child.assert_called_once_with(self.command, input=self.text, timeout=7, env=self.environment,
                                               creationflags=playtest.NO_WINDOW, job=self.job)
            self.child.reset_mock()
        self.pool.return_value = False
        with mock.patch.object(playtest.time, "monotonic", side_effect=[10, 19]), self.assertRaises(subprocess.TimeoutExpired):
            self.dispatch()
        self.child.assert_not_called()

    def test_seed_replication_and_ambiguous_failures_cannot_repeat_a_play(self):
        self.pool.side_effect = subprocess.TimeoutExpired("play_test", 9)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.dispatch()
        self.child.assert_not_called()
        self.pool.reset_mock()
        self.job.request["replication"] = {}
        self.dispatch()
        del self.job.request["replication"]
        self.command.insert(1, "--seed-assets")
        self.dispatch()
        self.pool.assert_not_called()
        self.assertEqual(self.child.call_count, 2)
