import contextlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_assets, playtest


class AssetFiles(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_small_read_requests_the_file_size_and_one_guard_byte(self):
        area, _ = play_assets._location(self.root)
        path = self.root / "tiny.json"
        path.write_bytes(b"{}")
        fdopen = os.fdopen

        @contextlib.contextmanager
        def inspect(fd, mode):
            with fdopen(fd, mode) as stream:
                reader = mock.Mock(wraps=stream)
                yield reader
                reader.read.assert_called_once_with(3)

        with mock.patch.object(os, "fdopen", inspect):
            self.assertEqual(play_assets._read(area, path, play_assets.MAX_LOG), b"{}")
        with self.assertRaisesRegex(ValueError, "Oversized"):
            play_assets._read(area, path, 1)

    def test_windows_inventory_skips_file_checks_only_within_both_limits(self):
        # A pinned Windows directory yields no dir_fd.
        area = mock.Mock()
        area.directory.return_value = contextlib.nullcontext(None)
        old, current = ("run-" + digit * 24 for digit in "12")
        for run in (old, current):
            (self.root / (run + ".json")).write_bytes(b"{}")
        with mock.patch.object(playtest, "_plain", wraps=playtest._plain) as plain:
            with mock.patch.multiple(play_assets, KEEP_LOGS=2, KEEP_BYTES=4):
                play_assets._prune(area, self.root, current)
            with mock.patch.multiple(play_assets, MAX_SCAN=1, KEEP_LOGS=1):
                play_assets._prune(area, self.root, current)
            plain.assert_not_called()
        for limit in ({"KEEP_LOGS": 1}, {"KEEP_BYTES": 3}):
            with self.subTest(limit=limit), mock.patch.multiple(play_assets, **limit), \
                    mock.patch.object(play_assets, "_verified_rows", side_effect=ValueError) as verify:
                play_assets._prune(area, self.root, current)
                verify.assert_called_once_with(area, self.root, old)
                self.assertTrue((self.root / (old + ".json")).exists())

    def test_cleanup_verifies_only_the_oldest_candidates_even_with_ties(self):
        area, _ = play_assets._location(self.root)
        runs = [f"run-{number:024x}" for number in range(6)]
        for run in runs:
            path = self.root / (run + ".json")
            path.write_bytes(b"{}")
            os.utime(path, (100, 100))
        with mock.patch.multiple(play_assets, KEEP_LOGS=2, MAX_PRUNE=2), \
                mock.patch.object(play_assets, "_verified_rows", side_effect=ValueError) as verify:
            play_assets._prune(area, self.root, runs[0])
        self.assertEqual(verify.call_args_list, [mock.call(area, self.root, run) for run in runs[1:3]])


class AssetReports(unittest.TestCase):
    def test_repeated_paths_are_checked_once_per_frame_and_every_row_is_validated(self):
        row = {"kind": "image", "asked": "rbxassetid://85", "screen": "Hud.Main", "where": "Hud.Token",
               "reason": "timeout"}
        frames = [{"missing_ui": [dict(row) for _ in range(4)]} for _ in range(2)]
        with mock.patch.object(play_assets, "_public_path", wraps=play_assets._public_path) as check:
            play_assets.capture_details({}, {"captures": frames}, {})
        self.assertEqual(check.call_count, 4)
        for frame in frames:
            self.assertEqual(frame["missing_ui"], [dict(row, where="(redacted)")] * 4)
        with self.assertRaisesRegex(ValueError, "Invalid missing_ui"):
            play_assets.capture_details({}, {"missing_ui": [dict(row), dict(row, drawn=False)]}, {})

    def test_key_detection_observes_whole_runs_and_their_boundaries(self):
        for name in ("a" * 256, "a" * 30 + "9", "a" * 50 + ".1", "7é" + "b" * 50):
            self.assertTrue(play_assets._public_path(name))
        for name in ("a" * 31 + "9", "8" + "-" * 31, "é" + "_+" * 16 + "2", "abc." + "x" * 150 + "5"):
            self.assertFalse(play_assets._public_path(name))

    def test_collect_counts_unique_retries_without_building_a_selection(self):
        rows = [{"id": asset, "reason": reason} for asset, reason in (
            (4, "timeout"), (5, "http_429"), (4, "cached: HTTP 403"), (5, "timeout"), (2, "network"))]
        report = {"asset_failures": rows, "asset_failures_truncated": False}
        with mock.patch.object(play_assets, "_retry_ids") as select:
            play_assets.collect(report, None)
            select.assert_not_called()
        self.assertEqual(report["asset_retry_count"], 2)
        self.assertEqual(play_assets._retry_ids(rows), [5, 2])
