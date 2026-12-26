from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import mcp, play_history, play_queue, play_sheet, playtest


class PlayJobFlow(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.request = {"file": str(self.root / "sample.rbxl"), "mode": "play", "report": "verdict"}
        self.thread = self.enterContext(mock.patch.object(playtest.threading, "Thread"))
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.root / "play_test"))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.native = self.enterContext(mock.patch.object(playtest.Job, "run"))
        self.events = []
        self.enterContext(mock.patch.object(play_queue, "reserve", self.reserve))

    @contextmanager
    def reserve(self, job):
        self.events.append("enter")
        job.queue_status = {"queue_ms": 37}
        try:
            yield
        finally:
            self.events.append("leave")

    def test_saved_verdict_round_trips_as_a_baseline_without_relaxing_failure(self):
        options = {"task": "hud", "worker": "dedicated", "queue_wait": 2, "save_report": True}

        def play(command, text, timeout, environment):
            self.events.append("play")
            self.assertEqual(json.loads(text), dict(self.request, report="short"))
            return 0, {"ok": False, "stopped": "steps done", "errors": [{"message": "missing panel"}]}, ""

        self.native.side_effect = play
        for attempt in range(2):
            job = playtest.Job({**self.request, **options}, workspace=self.root,
                               prepare=lambda _: self.events.append("prepare"))
            self.assertEqual(job.options, options)
            job.work()
            self.assertIsNone(job.error)
            self.assertTrue(job.done.is_set())
            self.assertIs(job.result["ok"], False)
            self.assertEqual(job.result["queue_ms"], 37)
            self.assertNotIn("baseline_data", job.result)
            saved = play_history.load(self.root, job.result["report_id"])
            if attempt == 0:
                self.assertNotIn("comparison_errors", job.result)
                options["baseline"] = saved["report_id"]
            else:
                self.assertNotEqual(saved["report_id"], options["baseline"])
                for report in (job.result, saved):
                    comparison = report["comparison_errors"]
                    self.assertEqual(comparison["status"], "ok")
                    self.assertEqual(comparison["errors"]["recurring"], 1)
        self.assertEqual(self.events, ["enter", "prepare", "play", "leave"] * 2)

    def test_visual_verdict_keeps_quality_and_requested_sheet(self):
        shot = {"frame": 1, "path": "frame-001.png", "complete": False}
        self.native.return_value = 0, {"ok": False, "stopped": "steps done", "visual": {"captures": [shot]}}, ""
        sheet = {"ok": True, "frames": 1, "format": "html"}
        captures = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        request = dict(self.request, steps=[{"capture": True}], sheet=True, capture_dir=str(captures.new_run()))
        job = playtest.Job(request, captures=captures, workspace=self.root)
        with mock.patch.object(play_sheet, "create", return_value=sheet) as create:
            job.work()
        self.assertIsNone(job.error)
        create.assert_called_once()
        self.assertIs(job.result["ok"], False)
        self.assertEqual(job.result["quality"]["status"], "issues")
        self.assertEqual(job.result["sheet"], sheet)

    def test_cancellation_in_prepare_releases_slot_and_skips_play_and_history(self):
        finish = mock.Mock()
        job = playtest.Job(dict(self.request, save_report=True), workspace=self.root,
                           prepare=lambda current: current.cancel(), finish=finish)
        with mock.patch.object(play_history, "save") as save:
            job.work()
        self.assertIsInstance(job.error, playtest.Cancelled)
        self.assertTrue(job.done.is_set())
        self.assertEqual(self.events, ["enter", "leave"])
        finish.assert_called_once_with(job)
        self.native.assert_not_called()
        save.assert_not_called()

    def test_missing_baseline_stops_before_preparation(self):
        prepare = mock.Mock()
        job = playtest.Job(dict(self.request, baseline="0" * 32), workspace=self.root, prepare=prepare)
        job.work()
        self.assertIsInstance(job.error, ValueError)
        self.assertEqual(self.events, [])
        prepare.assert_not_called()
        self.native.assert_not_called()

    def test_paused_live_play_does_not_export_the_place(self):
        game = mock.Mock(root=self.root, state=self.root / ".studio-workflow")
        game.place.return_value = "main"
        path, _, _, exported, prepare = mcp.play_place(game, {"source": "live"})
        self.addCleanup(exported.close, cancelled=True)
        job = playtest.Job({"file": str(path)}, workspace=self.root, prepare=prepare)
        with mock.patch.object(play_queue, "reserve", side_effect=TimeoutError("paused")):
            job.work()
        self.assertIsInstance(job.error, TimeoutError)
        game.live.assert_not_called()

    def test_rejected_play_never_reads_real_saves(self):
        game = mock.Mock(root=self.root, state=self.root / ".studio-workflow", config={})
        game.place.return_value = "main"
        (self.root / "sample.rbxl").touch()
        request = {"file": "sample.rbxl", "profile": "temp", "user": "1", "seed_from_real": True,
                   "seed": [{"store": "data", "key": "u{user_id}"}]}
        with mock.patch.object(play_queue, "reserve", side_effect=TimeoutError("paused")):
            job = mcp.start_kiu_play(game, request)
            job.work()
        self.assertIsInstance(job.error, TimeoutError)
        game.universe.assert_not_called()
        game.cloud.assert_not_called()

    def test_denied_slot_never_prepares_or_retries(self):
        prepare = mock.Mock()
        job = playtest.Job(dict(self.request, queue_wait=1), workspace=self.root, prepare=prepare)
        with mock.patch.object(play_queue, "reserve", side_effect=TimeoutError("paused")) as reserve:
            job.work()
        self.assertIsInstance(job.error, TimeoutError)
        reserve.assert_called_once_with(job)
        prepare.assert_not_called()
        self.native.assert_not_called()

    def test_invalid_host_options_cannot_start_a_thread(self):
        for fields in ({"queue_wait": True}, {"worker": "other"}, {"sheet": True}, {"baseline": "bad"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                playtest.Job({**self.request, **fields}, workspace=self.root)
        self.thread.assert_not_called()
