import json
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import performance, play_pool, play_process, play_quality, playtest


class ReportTests(unittest.TestCase):
    def test_guest_pool_miss_cannot_renew_expired_deadline(self):
        request = {"file": "demo.rbxl", "reset_failed_assets": True}
        job = SimpleNamespace(request=request, workspace=None, options={})
        with mock.patch.object(play_pool, "run", return_value=None), \
                mock.patch.object(playtest.time, "monotonic", side_effect=[10, 15]), \
                mock.patch.object(play_process, "run") as run, self.assertRaises(subprocess.TimeoutExpired):
            playtest.Job.run(job, ["play_test"], json.dumps(request), 5, {})
        run.assert_not_called()

    def test_truncated_native_asset_lists_use_full_count_and_limit_visibility(self):
        shot = {"frame": 1, "complete": False, "missing": {
            "textures": [12, 13], "textures_total": 15, "textures_truncated": True}}
        report = {"visual": {"captures": [shot]},
                  "asset_report": {"failed": [{"id": 9, "visible_in_captures": []}]}}
        quality = play_quality.describe(report)
        self.assertEqual(quality["frames"][0]["textures"], 15)
        self.assertTrue(quality["frames"][0]["limited"])
        self.assertEqual(quality["assets"]["unknown"], [{"id": 9}])

    def test_unsampled_error_blocks_performance_reference(self):
        self.assertEqual(performance._failure({"ok": True, "error_count": 1}), "script errors")

    def test_missing_required_step_invalidates_baseline(self):
        request = {"file": "demo.rbxl", "_binary": "play_test", "mode": "play", "steps": [{"wait": 1}]}
        job = SimpleNamespace(options={"save_report": True})
        with mock.patch.object(playtest, "studio_folder", return_value=None), \
                mock.patch.object(playtest, "_invoke", return_value={"ok": True, "stopped": "steps done"}):
            result = playtest.play_test(request, job)
        self.assertFalse(result["ok"])
        self.assertFalse(job.baseline_data["complete"])
