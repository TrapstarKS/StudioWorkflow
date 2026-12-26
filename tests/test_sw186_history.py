"""Play history survives the host process and stays local to the workspace."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_baseline, play_history


class PlayHistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / ".studio-workflow" / "play-reports"

    def path(self, report_id):
        return self.folder / f"{report_id}.json"

    def test_fresh_cli_reads_a_failed_verdict_without_private_evidence(self):
        private = "private-fixture-value"
        report = {
            "ok": False, "mode": "play", "worker_mode": "dedicated", "queue_ms": 17,
            "errors": [{"script": private, "message": private, "count": 2}],
            "asset_failures": [{"id": 123, "reason": private}], "assets_failed": 1,
            "summary": private, "log": private, "probe": {"value": private},
            "visual": {"captures": [{"path": private}]}, "sheet": {"path": private},
            "quality": {"status": "issues", "reason": private},
            "comparison_errors": {"status": "ok", "errors": {"new": 1, "samples": [private]}},
            "time": {"phases_ms": {"engine": 15, private: 42}},
            "output": private * 2000, "cookie": private, "file": private,
            "failure_kind": private, "elapsed_ms": private, "exit_code": -1, "exit_code_hex": private,
        }
        report_id = play_history.save(self.root, report)
        self.assertRegex(report_id, r"^[0-9a-f]{32}$")
        raw = self.path(report_id).read_bytes()
        self.assertLessEqual(len(raw), play_history.MAX_REPORT)
        self.assertNotIn(private.encode(), raw)
        saved = play_history.load(self.root, report_id)
        comparison = play_baseline.compare(report, saved)
        self.assertEqual(comparison["status"], "ok")
        for group in ("errors", "assets"):
            self.assertEqual(comparison[group]["recurring"], 1)

        command = [sys.executable, "-m", "studioworkflow", "--root", str(self.root), "play-report", "--id", report_id]
        run = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertNotIn(private.encode(), run.stdout + run.stderr)
        result = json.loads(run.stdout)
        self.assertNotIn("baseline_data", result)
        self.assertNotIn("integrity", result)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["report_id"], report_id)
        self.assertEqual(result["error_count"], 2)
        self.assertEqual(result["frames"], 1)
        self.assertEqual(result["queue_ms"], 17)
        self.assertEqual(result["worker_mode"], "dedicated")
        self.assertEqual(result["exit_code_hex"], "0xFFFFFFFF")
        self.assertEqual(result["quality"], {"status": "issues"})
        self.assertEqual(result["comparison_errors"], {"status": "ok", "errors": {"new": 1}})
        self.assertEqual(result["time"], {"phases_ms": {"engine": 15}})

    def test_missing_and_invalid_ids_do_not_create_state(self):
        for report_id in (None, "../other", "a" * 31, "A" * 32, "a" * 32 + "\n", "a" * 32):
            with self.subTest(report_id=report_id), self.assertRaises(ValueError):
                play_history.load(self.root, report_id)
        self.assertFalse(self.folder.parent.exists())

    def test_edited_truncated_and_oversized_records_are_unreadable(self):
        report_id = play_history.save(self.root, {"ok": True})
        path = self.path(report_id)
        original = path.read_bytes()
        edited = original.replace(b'"ok":true', b'"ok":false', 1)
        self.assertNotEqual(edited, original)
        for data in (edited, original[:-1], b"[]", b"x" * (play_history.MAX_REPORT + 1)):
            path.write_bytes(data)
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                play_history.load(self.root, report_id)

    def test_an_invalid_baseline_cannot_smuggle_text_into_history(self):
        summary = play_baseline.summarize({"ok": True})
        summary["errors"]["private-message"] = 1
        with self.assertRaises(ValueError):
            play_history.save(self.root, {"ok": False, "baseline_data": summary})
        self.assertFalse(list(self.folder.glob("*.json")))

    def test_a_copied_history_is_invalid_in_another_workspace(self):
        report_id = play_history.save(self.root, {"ok": True})
        other = self.root / "other"
        shutil.copytree(self.folder, other / ".studio-workflow" / "play-reports")
        with self.assertRaises(ValueError):
            play_history.load(other, report_id)
        self.assertIs(play_history.load(self.root, report_id)["ok"], True)

    def test_retention_keeps_newest_and_leaves_unowned_files_alone(self):
        with mock.patch.object(play_history, "KEEP_REPORTS", 2):
            old = play_history.save(self.root, {"ok": True})
            recent = play_history.save(self.root, {"ok": False})
            self.assertNotEqual(old, recent)
            os.utime(self.path(old), (1500000000, 1500000000))
            os.utime(self.path(recent), (1600000000, 1600000000))
            notes = self.folder / "notes.json"
            edited = self.path("e" * 32)
            for path in (notes, edited):
                path.write_bytes(b"keep me")
                os.utime(path, (1400000000, 1400000000))
            current = play_history.save(self.root, {"ok": True})
        self.assertFalse(self.path(old).exists())
        self.assertIs(play_history.load(self.root, recent)["ok"], False)
        self.assertIs(play_history.load(self.root, current)["ok"], True)
        for path in (notes, edited):
            self.assertEqual(path.read_bytes(), b"keep me")

    def test_a_hardlinked_report_is_neither_read_nor_pruned(self):
        report_id = play_history.save(self.root, {"ok": True})
        path = self.path(report_id)
        try:
            os.link(path, self.root / "linked.json")
        except OSError as error:
            self.skipTest(f"hard links unavailable: {error}")
        with self.assertRaises(ValueError):
            play_history.load(self.root, report_id)
        with mock.patch.object(play_history, "KEEP_REPORTS", 1):
            play_history.save(self.root, {"ok": True})
        self.assertTrue(path.samefile(self.root / "linked.json"))
