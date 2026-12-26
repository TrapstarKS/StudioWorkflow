import json
import os
from pathlib import Path
import stat
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_assets, play_retention, playtest


class CaptureScan(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / ".studio-workflow" / "captures").mkdir(parents=True)
        self.entries = [SimpleNamespace(name=name, stat=mock.Mock(return_value=SimpleNamespace(
            st_mode=stat.S_IFDIR, st_mtime=0))) for name in ("run-first001", "run-later002")]
        self.scan = self.enterContext(mock.patch.object(os, "scandir"))
        self.scan.return_value.__enter__.return_value = iter(self.entries)
        self.thread = self.enterContext(mock.patch.object(play_retention, "threading")).Thread
        self.enterContext(mock.patch.object(play_retention, "yield_turns"))
        self.enterContext(mock.patch.object(play_retention, "_capture_days", return_value=0))

    def worker(self, won):
        job = self.thread.call_args.kwargs
        with mock.patch.object(play_retention, "_claim", return_value=won):
            job["target"](*job["args"])

    def test_play_stops_at_the_first_old_run_and_the_worker_finishes_the_same_scan(self):
        play_retention.start(self.root)
        self.entries[1].stat.assert_not_called()
        self.scan.return_value.__exit__.assert_not_called()
        with mock.patch.object(play_retention, "_trim", return_value=()) as trim:
            self.worker(True)
        self.assertEqual([call.args[1].name for call in trim.call_args_list], [entry.name for entry in self.entries])
        self.scan.assert_called_once()
        self.scan.return_value.__exit__.assert_called_once()

    def test_losing_the_hourly_claim_releases_the_scan_without_reading_more_entries(self):
        play_retention.start(self.root)
        self.worker(False)
        self.entries[1].stat.assert_not_called()
        self.scan.return_value.__exit__.assert_called_once()

    def test_a_failed_thread_start_releases_the_scan(self):
        self.thread.return_value.start.side_effect = RuntimeError
        play_retention.start(self.root)
        self.scan.return_value.__exit__.assert_called_once()

    def test_files_and_junctions_named_like_runs_do_not_trigger_cleanup(self):
        self.entries[0].stat.return_value.st_mode = stat.S_IFREG
        self.entries[1].stat.return_value.st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT
        play_retention.start(self.root)
        self.thread.assert_not_called()
        self.scan.return_value.__exit__.assert_called_once()

    def test_unsafe_capture_directory_is_rejected_before_enumeration(self):
        with mock.patch.object(playtest, "_plain", side_effect=ValueError):
            play_retention.start(self.root)
        self.scan.assert_not_called()
        self.thread.assert_not_called()

    def test_linked_state_directory_blocks_the_stamp_lookup_and_scan(self):
        state = self.root / ".studio-workflow"
        moved = state.rename(self.root / "previous")
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(moved), str(state))
            else:
                state.symlink_to(moved, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        with mock.patch.object(os, "lstat", wraps=os.lstat) as inspect:
            play_retention.start(self.root)
        self.assertFalse(any(Path(call.args[0]).name == play_retention.STAMP for call in inspect.call_args_list))
        self.scan.assert_not_called()
        self.thread.assert_not_called()

    def test_worker_rejects_a_capture_directory_replaced_since_the_scan_started(self):
        captures = self.root / ".studio-workflow" / "captures"
        with mock.patch.object(playtest, "_pin_windows"):  # Allow the simulated replacement on Windows.
            play_retention.start(self.root)
        captures.rename(self.root / "previous")
        captures.mkdir()
        job = self.thread.call_args.kwargs
        job["target"](*job["args"])
        self.assertFalse((captures / play_retention.STAMP).exists())
        self.entries[1].stat.assert_not_called()
        self.scan.return_value.__exit__.assert_called_once()


class CaptureCleanup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        self.folder = self.area.captures / "run-stills01"
        self.folder.mkdir(parents=True)
        self.report = self.folder / "report.json"
        shots = [{"frame": frame, "run": self.folder.name} for frame in (1, 2)]
        self.report.write_text(json.dumps({"visual": {"captures": shots}}), encoding="utf-8")
        self.date = time.time() - 2 * play_retention.DAY

    def age(self, *paths):
        for path in paths:
            os.utime(path, (self.date, self.date))

    def test_an_expired_run_with_no_pictures_left_skips_the_report_read(self):
        (self.folder / "notes.png").touch()
        self.age(self.report, self.folder)
        with mock.patch.object(play_assets, "_read") as read:
            self.assertEqual(list(play_retention._trim(self.area, self.folder, 1)), [])
        read.assert_not_called()

    def test_a_replaced_report_with_the_same_size_and_date_stops_cleanup(self):
        first, second = self.folder / "frame-001.png", self.folder / "frame-002.png"
        first.write_bytes(b"a")
        second.write_bytes(b"b")
        replacement = self.root / "other.json"
        replacement.write_bytes(self.report.read_bytes())
        self.age(first, second, self.report, self.folder, replacement)
        deleting = play_retention._trim(self.area, self.folder, 1)
        self.assertEqual(next(deleting), 1)
        replacement.replace(self.report)
        self.assertEqual(list(deleting), [])
        self.assertEqual(second.read_bytes(), b"b")

    def test_stamp_replaced_with_a_hardlink_before_open_is_not_written(self):
        stamp = self.area.captures / play_retention.STAMP
        stamp.touch()
        outside, linked = self.root / "outside", self.root / "linked"
        outside.write_bytes(b"keep")
        self.age(outside)
        try:
            os.link(outside, linked)
        except OSError as error:
            self.skipTest(str(error))
        plain = playtest._plain

        def inspect(path, *, directory=False):
            info = plain(path, directory=directory)
            if path == stamp:
                linked.replace(stamp)
            return info

        with mock.patch.object(playtest, "_plain", side_effect=inspect):
            self.assertFalse(play_retention._claim(self.area))
        self.assertEqual(outside.read_bytes(), b"keep")
