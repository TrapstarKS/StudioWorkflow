import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool, play_process, playtest


class WorkerSelection(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.place = self.root / "input.rbxl"
        self.place.touch()
        self.binary = str(self.root / "mock-play")
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.enterContext(mock.patch.dict(os.environ, HOME="account-home", SW_PLAY_GUEST_SUPPORT="external"))
        self.pool = self.enterContext(mock.patch.object(play_pool, "run", return_value=None))
        self.child = self.enterContext(mock.patch.object(play_process, "run"))

    def play(self, **options):
        job = playtest.Job({"file": str(self.place), "_binary": self.binary, **options})
        self.assertTrue(job.wait(10))
        if job.error:
            raise job.error
        return job.result

    def respond(self, **fields):
        native = {"ok": True, "stopped": "steps done", **fields}
        self.child.return_value = subprocess.CompletedProcess([], 0, json.dumps(native), "")

    def test_dedicated_check_keeps_guest_envelope_and_host_only_fields(self):
        self.respond(mode="check", worker_mode="pooled", worker_peak_bytes=123, worker_fallback="untrusted")
        report = self.play(mode="check", force=True, worker="dedicated", report="verdict")
        self.pool.assert_not_called()
        self.child.assert_called_once()
        command, args = self.child.call_args
        self.assertEqual(command, ([self.binary],))
        request = json.loads(args["input"])
        self.assertEqual(set(request), {"private_guest_v1"})
        self.assertIs(request["private_guest_v1"]["force"], True)
        self.assertNotIn("worker", request["private_guest_v1"])
        self.assertEqual(args["env"]["HOME"], args["env"]["TMPDIR"])
        self.assertNotIn("SW_PLAY_GUEST_SUPPORT", args["env"])
        self.assertTrue(report["ok"])
        self.assertEqual(report["worker_mode"], "dedicated")
        self.assertNotIn("worker_peak_bytes", report)
        self.assertNotIn("worker_fallback", report)

    def test_studio_alias_keeps_auth_flags_and_requires_access_confirmation(self):
        access = {"scope": "saved_static", "authorized": 0, "cache_hits": 0, "downloaded": 0, "bytes": 0}
        self.respond(asset_auth="studio", asset_access=access, player={"from": "default", "user_id": -1})
        with mock.patch.object(play_pool, "_key", side_effect=AssertionError), \
                mock.patch.object(playtest, "_private_guest", side_effect=AssertionError):
            report = self.play(worker="dedicated", asset_account="studio")
        self.child.assert_called_once()
        command, args = self.child.call_args
        self.assertEqual(command, ([self.binary, "--asset-auth", "studio"],))
        self.assertEqual(json.loads(args["input"]), {"file": str(self.place), "asset_auth": "studio"})
        self.assertEqual(args["env"]["HOME"], "account-home")
        self.assertNotIn("SW_PLAY_GUEST_SUPPORT", args["env"])
        self.assertEqual(report["worker_mode"], "dedicated")
        self.assertEqual(report["asset_access"], access)
        self.respond()
        with self.assertRaisesRegex(RuntimeError, "asset_access"):
            self.play(worker="dedicated", asset_auth="studio")
        self.assertEqual(self.child.call_count, 2)
        self.pool.assert_not_called()

    def test_auto_reports_pool_use_only_when_requested_on_success(self):
        self.pool.return_value = (0, '{"ok":true,"worker_mode":"dedicated","worker_peak_bytes":123}', "")
        legacy = self.play()
        self.assertNotIn("worker_mode", legacy)
        self.assertNotIn("worker_peak_bytes", legacy)
        report = self.play(worker="auto")
        self.assertEqual(report["worker_mode"], "pooled")
        self.assertNotIn("worker_peak_bytes", report)
        self.assertNotIn("worker", self.pool.call_args.args[2])
        self.assertNotIn("worker", json.loads(self.pool.call_args.args[3]))
        self.child.assert_not_called()

    def test_auto_fallback_uses_host_diagnostics_in_short_capture_and_log(self):
        def unavailable(job, *args):
            job.worker_fallback = "worker inputs unavailable"
            return False

        def completed(command, *, job, **kwargs):
            job.worker_peak_bytes = 4096
            return self.child.return_value

        self.pool.side_effect = unavailable
        self.respond(visual={"captures": []}, worker_mode="pooled", worker_peak_bytes=1, worker_fallback="untrusted")
        self.child.side_effect = completed
        folder = self.root / "run-12345678"
        folder.mkdir()
        report = self.play(worker="auto", capture_dir=str(folder))
        self.pool.assert_called_once()
        self.child.assert_called_once()
        for result in (report, json.loads(Path(report["log"]).read_text(encoding="utf-8"))):
            self.assertEqual(result["worker_mode"], "dedicated")
            self.assertEqual(result["worker_peak_bytes"], 4096)
            self.assertEqual(result["worker_fallback"], "worker inputs unavailable")

    def test_a_reused_process_gives_its_memory_only_to_the_play_it_died_in(self):
        worker = play_pool._Worker(SimpleNamespace())
        worker.process = mock.Mock()
        job = playtest.Job.__new__(playtest.Job)
        job.lock, job._io_ready, job.cancelled = threading.Lock(), threading.Event(), False

        def close():
            worker.worker_peak_bytes, worker.worker_limit_bytes = 3000 << 20, 3 << 30

        worker.close_tree = close
        with self.assertRaises(subprocess.TimeoutExpired):
            worker.exchange(job, b"{}", 0)
        worker.kill()
        self.assertEqual((job.worker_peak_bytes, job.worker_limit_bytes), (3000 << 20, 3 << 30))
        kept = play_pool._Worker(SimpleNamespace())
        kept.close_tree = mock.Mock()
        kept.kill()
        self.assertIsNone(kept.failed)

    def test_the_time_before_the_game_is_told_when_it_was_long(self):
        self.respond()

        def slow(job):
            job.admitted -= 4

        job = playtest.Job({"file": str(self.place), "_binary": self.binary, "worker": "dedicated"}, prepare=slow)
        self.assertTrue(job.wait(10))
        self.assertGreaterEqual(job.result["prepare_ms"], 4000)
        self.assertNotIn("prepare_ms", self.play(worker="dedicated"))

    def test_dedicated_timeout_does_not_retry(self):
        self.child.side_effect = subprocess.TimeoutExpired("play_test", 5)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.play(worker="dedicated")
        self.pool.assert_not_called()
        self.child.assert_called_once()

    def test_dedicated_reset_retires_idle_workers_within_original_deadline(self):
        request = {"file": str(self.place), "reset_failed_assets": True}
        job = SimpleNamespace(request=request, workspace=self.root, options={"worker": "dedicated"})
        with mock.patch.object(play_pool, "close_idle") as close, \
                mock.patch.object(playtest.time, "monotonic", side_effect=[10, 15]), \
                self.assertRaises(subprocess.TimeoutExpired):
            playtest.Job.run(job, [self.binary], json.dumps(request), 5, {"TMPDIR": str(self.root)})
        close.assert_called_once_with(self.root)
        self.pool.assert_not_called()
        self.child.assert_not_called()
