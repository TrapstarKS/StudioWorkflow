import json
import os
from pathlib import Path
import stat
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_retention, playtest


class RetentionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.captures = root / ".studio-workflow" / "captures"
        self.captures.mkdir(parents=True)
        self.area = playtest.CaptureArea(self.captures)

    def test_an_unreadable_entry_does_not_end_the_scan_after_claiming_it(self):
        entries = [SimpleNamespace(name=f"run-{i:08}", stat=mock.Mock(return_value=SimpleNamespace(
            st_mode=stat.S_IFDIR, st_mtime=0))) for i in range(3)]
        entries[1].stat.side_effect = PermissionError
        with mock.patch.object(play_retention, "os") as filesystem:
            scan = filesystem.scandir.return_value
            scan.__enter__.return_value = iter(entries)
            runs = play_retention._old_runs(self.captures)
            self.assertEqual(next(runs), entries[0].name)
            self.assertEqual(list(runs), [entries[2].name])
            scan.__exit__.assert_called_once()

    def test_each_run_releases_only_its_own_pin_even_when_unfinished(self):
        folders = [self.captures / f"run-{i:08}" for i in range(4)]
        for folder in folders:
            folder.mkdir()
        (folders[1] / "report.json").write_bytes(b"{}")
        with self.area.directory(folders[0]):
            pass
        before = self.area.pins.copy()

        def runs():
            for folder in folders:
                yield folder.name
                self.assertEqual(self.area.pins, before)

        play_retention.sweep(self.area, runs(), 0, str(self.area.root))

    def test_a_changed_movie_stops_deletion_before_the_next_picture(self):
        old = time.time() - 2 * play_retention.DAY
        for i, change in enumerate(("removed", "replaced", "truncated", "updated")):
            with self.subTest(change=change):
                folder = self.captures / f"run-{i:08}"
                folder.mkdir()
                movie = folder / "video.mp4"
                movie.write_bytes(b"mp4")
                shots = []
                for frame in range(1, 5):
                    (folder / f"frame-{frame:03}.png").write_bytes(b"png")
                    shots.append({"run": folder.name, "frame": frame, "video_index": frame})
                report = {"visual": {"captures": shots}, "video": {"ok": True, "frames": 4, "requested_frames": 4}}
                (folder / "report.json").write_text(json.dumps(report), encoding="utf-8")
                for path in (*folder.iterdir(), folder):
                    os.utime(path, (old, old))
                deleting = play_retention._trim(self.area, folder, 0)
                self.assertEqual(next(deleting), 3)
                if change == "removed":
                    movie.unlink()
                elif change == "replaced":
                    replacement = self.captures / "replacement.mp4"
                    replacement.write_bytes(b"new")
                    os.utime(replacement, (old, old))
                    replacement.replace(movie)
                elif change == "truncated":
                    movie.write_bytes(b"")
                    os.utime(movie, (old, old))
                else:
                    os.utime(movie)
                self.assertEqual(list(deleting), [])
                self.assertEqual((folder / "frame-003.png").read_bytes(), b"png")
