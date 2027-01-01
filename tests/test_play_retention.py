"""Which old capture pictures go. Synthetic runs in a disposable folder only."""

import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest import mock

from studioworkflow import config, mcp, play_retention, playtest

from test_mcp_concurrency import PlayCase

HOUR = 3600
COMPARE = {"mode": "play", "steps": [{"capture": {"compare": {"run": "run-video001", "frame": 1}}}]}


class RetentionCase(PlayCase):
    def setUp(self):
        super().setUp()
        self.captures = self.root / ".studio-workflow" / "captures"
        self.enterContext(mock.patch.dict(play_retention.REMOVED, clear=True))

    def record(self, name="run-video001", shots="ovvvvo", *, hours=25, movie=b"mp4", **video):
        """A run whose letters are ordinary (o) and video (v) frames, last touched hours ago."""
        folder = self.captures / name
        folder.mkdir(parents=True)
        rows, filmed = [], 0
        for n, kind in enumerate(shots, 1):
            (folder / f"frame-{n:03}.png").write_bytes(b"png")
            rows.append({"run": name, "frame": n})
            if kind == "v":
                filmed += 1
                rows[-1]["video_index"] = filmed
        report = {"ok": True, "visual": {"captures": rows}}
        if filmed:
            report["video"] = {"ok": True, "frames": filmed, "requested_frames": filmed, **video}
            if movie is not None:
                (folder / "video.mp4").write_bytes(movie)
        self.write(folder, report)
        self.age(folder, hours)
        return folder

    def write(self, folder, report):
        (folder / "report.json").write_text(json.dumps(report), encoding="utf-8")

    def age(self, folder, hours):
        date = time.time() - hours * HOUR
        for path in (*folder.iterdir(), folder):
            os.utime(path, (date, date))

    def sweep(self, days=0):
        area = playtest.CaptureArea(self.captures)
        play_retention.sweep(area, sorted(os.listdir(self.captures)), days, "test")
        return play_retention.REMOVED.pop("test", (0, 0))[0]

    def pictures(self, folder):
        return [int(path.stem[6:]) for path in sorted(folder.glob("frame-???.png"))]

    def background(self):
        for thread in threading.enumerate():
            if thread.name == "captures":
                thread.join(10)


class SweepTests(RetentionCase):
    def test_a_finished_video_keeps_its_ends_and_everything_that_is_not_its_own(self):
        folder = self.record()
        others = ("frame-099.png", "frame-3.png", "notes.png", "video-manual.mp4", "report.jsonl")
        for name in others:
            (folder / name).write_bytes(b"other")
        self.age(folder, 25)
        self.assertEqual(self.sweep(), 2)
        self.assertEqual(self.pictures(folder), [1, 2, 5, 6, 99])
        self.assertTrue({*others, "video.mp4", "report.json"} <= set(os.listdir(folder)))
        self.age(folder, 400 * 24)
        self.assertEqual(self.sweep(), 0, "ordinary pictures have no age limit by default")

    def test_a_run_that_does_not_prove_its_video_keeps_every_picture(self):
        whole = json.loads((self.record("run-pattern1") / "report.json").read_text(encoding="utf-8"))
        cases = {"no video": self.record("run-case0001", "oooo"), "young": self.record("run-case0002", hours=23),
                 "failed": self.record("run-case0003", ok=False), "short": self.record("run-case0004", frames=3),
                 "fewer than asked": self.record("run-case0005", requested_frames=5),
                 "no MP4": self.record("run-case0006", movie=None), "empty MP4": self.record("run-case0007", movie=b"")}
        broken = {"no report": None, "cut report": b'{"visual":', "another run": json.dumps(whole).encode(),
                  "a list": b"[]"}
        for n, (what, data) in enumerate(broken.items()):
            folder = cases[what] = self.record(f"run-broken{n:02}")
            (folder / "report.json").unlink()
            if data is not None:
                (folder / "report.json").write_bytes(data)
            self.age(folder, 25)
        skipped = cases["index gap"] = self.record("run-case0008")
        report = json.loads((skipped / "report.json").read_text(encoding="utf-8"))
        report["visual"]["captures"][2]["video_index"] = 7
        self.write(skipped, report)
        self.age(skipped, 25)
        before = {what: self.pictures(folder) for what, folder in cases.items()}
        self.assertEqual(self.sweep(), 2, "only the run that adds up")
        self.assertEqual({what: self.pictures(folder) for what, folder in cases.items()}, before)

    def test_the_newest_of_folder_movie_and_report_is_the_age(self):
        for name in ("", "video.mp4", "report.json"):
            with self.subTest(recent=name or "folder"):
                folder = self.record(f"run-recent{len(name):02}")
                os.utime(folder / name)
                self.assertEqual(self.sweep(), 0)

    def test_a_picture_edited_after_the_movie_stays(self):
        folder = self.record()
        date = time.time() - 24.5 * HOUR
        os.utime(folder / "frame-003.png", (date, date))
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.pictures(folder), [1, 2, 3, 5, 6])

    def test_links_and_junctions_are_never_followed_or_deleted(self):
        outside = self.root / "outside"
        outside.mkdir()
        folder = self.record()
        (folder / "frame-003.png").unlink()
        (outside / "mine.png").write_bytes(b"mine")
        os.link(outside / "mine.png", folder / "frame-003.png")
        self.age(folder, 25)
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.pictures(folder), [1, 2, 3, 5, 6])
        moved = self.record("run-linked01").rename(outside / "run-linked01")
        self.age(moved, 25)
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(moved), str(self.captures / "run-linked01"))
            else:
                (self.captures / "run-linked01").symlink_to(moved, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"links are unavailable: {error}")
        self.assertEqual(self.sweep(30), 0)
        self.assertEqual(self.pictures(moved), [1, 2, 3, 4, 5, 6])

    def test_ordinary_pictures_go_only_after_the_configured_days(self):
        stills, failed = self.record("run-stills01", "ooo", hours=49), self.record("run-failed01", ok=False, hours=49)
        folder, unfinished = self.record(hours=49), self.record("run-running1", "oo", hours=49)
        (unfinished / "report.json").unlink()
        self.age(unfinished, 49)
        self.assertEqual(self.sweep(3), 2, "only the frames that the MP4 holds")
        self.age(folder, 49)
        self.assertEqual(self.sweep(2), 3 + 6 + 2)
        self.assertEqual([self.pictures(run) for run in (stills, failed, folder, unfinished)], [[], [], [2, 5], [1, 2]])
        self.assertTrue(all((run / "report.json").is_file() for run in (stills, failed, folder)))
        self.assertTrue((folder / "video.mp4").is_file())

    def test_a_comparison_that_names_the_run_stops_a_sweep_in_progress(self):
        folder = self.record(shots="vvvvvv")
        area = playtest.CaptureArea(self.captures)
        deleting = play_retention._trim(area, folder, 0)
        next(deleting)
        playtest.CaptureArea(self.captures).refresh(folder.name)
        self.assertEqual(list(deleting), [])
        self.assertEqual(self.pictures(folder), [1, 3, 4, 5, 6])

    def test_a_stamp_one_clock_tick_ahead_still_counts(self):
        with mock.patch.object(play_retention.time, "time", return_value=100):
            self.assertTrue(play_retention._recent(mock.Mock(st_size=1, st_mtime=100.016)))
            self.assertFalse(play_retention._recent(mock.Mock(st_size=1, st_mtime=101)))

    def test_one_sweep_an_hour_whoever_asks(self):
        self.captures.mkdir(parents=True)
        ready, won = threading.Barrier(6), []

        def claim():
            area = playtest.CaptureArea(self.captures)
            ready.wait(10)
            try:
                won.append(play_retention._claim(area))
            except OSError:
                won.append(False)  # another one holds the lock

        servers = [threading.Thread(target=claim) for _ in range(6)]
        for server in servers:
            server.start()
        for server in servers:
            server.join(10)
        self.assertEqual(sorted(won), [False] * 5 + [True])
        for hours, again in ((.9, False), (1.1, True), (-2, True)):  # a stamp from the future is a moved clock
            date = time.time() - hours * HOUR
            os.utime(self.captures / play_retention.STAMP, (date, date))
            self.assertEqual(play_retention._claim(playtest.CaptureArea(self.captures)), again)


class PlayTests(RetentionCase):
    def test_a_play_sweeps_beside_its_run_and_the_first_reply_tells(self):
        folder = self.record()
        run = self.launch(1)
        self.assertTrue(self.stage.entered.acquire(timeout=10))
        self.background()
        self.assertEqual(self.pictures(folder), [1, 2, 5, 6])
        self.stage.release(1, 2)
        self.assertRegex(self.play(run_id=run, wait=10)["captures_removed"], "^2 old pictures .*keeps its MP4")
        second = self.record("run-video002")
        self.assertEqual(self.play(file="p.rbxl", seconds=2, wait=10), {"ok": True, "label": 2})
        self.assertFalse([thread for thread in threading.enumerate() if thread.name == "captures"], "within the hour")
        self.assertEqual(self.pictures(second), [1, 2, 3, 4, 5, 6])

    def test_a_workspace_without_old_runs_gets_no_thread_and_no_file(self):
        self.stage.release(1, 2)
        with mock.patch.object(play_retention, "_work") as work:
            self.play(file="p.rbxl", seconds=1, wait=10)
            self.assertFalse(self.captures.exists())
            self.record(hours=20)
            self.play(file="p.rbxl", seconds=2, wait=10)
        work.assert_not_called()
        self.assertEqual(os.listdir(self.captures), ["run-video001"])

    def test_the_run_named_by_a_comparison_counts_as_new(self):
        folder, other = self.record(), self.record("run-video002")
        self.stage.release(1)
        self.play(file="p.rbxl", seconds=1, wait=10, **COMPARE)
        self.background()
        self.assertEqual((self.pictures(folder), self.pictures(other)), ([1, 2, 3, 4, 5, 6], [1, 2, 5, 6]))

    def test_capture_days_comes_from_the_workspace_and_is_off_unless_valid(self):
        workspace = {"version": 1, "places": {"demo": {"place_id": 7}}, "port": 8647, "installation_id": "0" * 16}
        for value in (-1, 366, 1.5, True, "3"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "capture_days"):
                config.validate_config({**workspace, "play_test": {"capture_days": value}})
        path = self.root / config.CONFIG_NAME
        for settings, days in (({}, 0), ({"play_test": {}}, 0), ({"play_test": {"capture_days": 5}}, 5),
                               ({"play_test": {"capture_days": 5}, "port": 1}, 0)):
            path.write_text(json.dumps({**workspace, **settings}), encoding="utf-8")
            self.assertEqual(play_retention._capture_days(self.root), days)
        path.unlink()
        self.assertEqual(play_retention._capture_days(self.root), 0)

    def test_a_verdict_still_tells_what_was_deleted(self):
        self.assertEqual(playtest.verdict({"ok": True, "captures_removed": "2"})["captures_removed"], "2")
        self.assertIn("captures_removed", mcp.PREVIEW_FIELDS)


if __name__ == "__main__":
    unittest.main()
