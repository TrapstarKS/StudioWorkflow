from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_history, play_quality


class CaptureEvidence(unittest.TestCase):
    def test_unknown_frame_prevents_inference_from_empty_visibility(self):
        known = {"frame": 1, "complete": True, "missing": {}}
        unknown = {"frame": 2, "path": "frame-002.png"}
        failures = [{"id": 7, "visible_in_captures": []}, {"id": 8, "visible_in_captures": [1]},
                    {"id": 9, "kind": "sound"}]
        report = {"visual": {"captures": [known, unknown]}, "asset_report": {"failed": failures}}
        quality = play_quality.describe(report)
        self.assertEqual(quality["status"], "unknown")
        self.assertEqual(quality["assets"], {
            "visible": [{"id": 8}], "background": [{"id": 9, "kind": "sound"}],
            "unknown": [{"id": 7}], "truncated": True,
        })
        unknown.update(complete=True, missing={})
        assets = play_quality.describe(report)["assets"]
        self.assertEqual(assets["unknown"], [])
        self.assertEqual([row["id"] for row in assets["background"]], [7, 9])
        self.assertFalse(assets["truncated"])


class ReportRetention(unittest.TestCase):
    def test_missing_publication_does_not_consume_a_slot(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        area, folder = play_history._location(root)
        kept = [play_history.save(root, {"ok": True}) for _ in range(2)]
        current = play_history.save(root, {"ok": True})
        published = folder / (current + ".json")
        verify = play_history._verified

        def concurrent_cleanup(*args, **kwargs):
            verify(*args, **kwargs)
            published.unlink()

        with mock.patch.object(play_history, "KEEP_REPORTS", 1):
            with mock.patch.object(play_history, "_verified", side_effect=concurrent_cleanup) as check:
                play_history._prune(area, folder, current)
                check.assert_called_once()
            self.assertFalse(published.exists())
            with mock.patch.object(play_history, "_verified") as check:
                play_history._prune(area, folder, current)
                check.assert_not_called()
        for report_id in kept:
            self.assertTrue(play_history.load(root, report_id)["ok"])
