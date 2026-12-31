import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_pool, play_process, playtest


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.area = playtest.CaptureArea(root / ".studio-workflow" / "captures")
        self.file = root / "fixture.rbxl"
        self.file.touch()
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=root / "play_test"))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.child = self.enterContext(mock.patch.object(play_process, "run"))

    def interrupted(self, failure, *, memory=None, peak=None):
        folder = self.area.new_run()
        request = {"file": str(self.file), "capture_dir": str(folder), "mode": "play", "real_seconds": 15,
                   "steps": [{"wait": 1}, {"capture": True}], "sheet": True}

        def dispatch(*args):
            row = {"schema": 1, "run": folder.name, "partial": True, "i": 1, "action": "wait",
                   "step_ok": True, "frames": 0, "simulation_tick": 1}
            if memory:
                row["memory_mb"] = memory
            if peak:
                args[0].worker_peak_bytes, args[0].worker_limit_bytes = peak << 20, 3 << 30
            (folder / "report.jsonl").write_bytes(json.dumps(row).encode() + b"\n")
            raise failure

        with mock.patch.object(play_pool, "run", side_effect=dispatch) as pool:
            job = playtest.Job(request, captures=self.area)
            self.assertTrue(job.wait(10))
        pool.assert_called_once()
        self.child.assert_not_called()
        if job.error is not None:
            raise job.error
        report = job.result
        saved = json.loads((folder / "report.json").read_bytes())
        for result in (report, saved):
            self.assertIs(result["ok"], False)
            self.assertIs(result["partial"], True)
            self.assertEqual(result["quality"]["status"], "unknown")
            self.assertIs(result["sheet"]["ok"], False)
            self.assertEqual(result["last_step"], 1)
            self.assertEqual(result["worker_mode"], "pooled")
            self.assertEqual(result["timeout_ms"], 25000)
            self.assertGreaterEqual(result["elapsed_ms"], 0)
            self.assertNotIn("PRIVATE_OUTPUT", json.dumps(result))
        for key in ("failure_kind", "timed_out", "crashed", "exit_code"):
            self.assertEqual(report[key], saved[key])
        return report

    def test_missing_worker_report_with_unknown_status_is_neither_timeout_nor_crash(self):
        report = self.interrupted(play_process.MissingReport("PRIVATE_OUTPUT", None))
        self.assertEqual(report["failure_kind"], "missing_report")
        self.assertIs(report["timed_out"], False)
        self.assertIs(report["crashed"], False)
        self.assertIsNone(report["exit_code"])
        self.assertNotIn("exit_code_hex", report)
        self.assertNotIn("os_diagnostic", report)

    def test_timeout_has_no_inferred_exit_status(self):
        report = self.interrupted(subprocess.TimeoutExpired("fixture", 2, output=b"PRIVATE_OUTPUT"))
        self.assertEqual(report["failure_kind"], "timeout")
        self.assertIs(report["timed_out"], True)
        self.assertIs(report["crashed"], False)
        self.assertIsNone(report["exit_code"])
        self.assertNotIn("exit_code_hex", report)
        self.assertNotIn("os_diagnostic", report)

    def test_the_stop_reason_tells_a_deadline_a_memory_limit_and_a_dead_process_apart(self):
        late, dead = subprocess.TimeoutExpired("fixture", 2), play_process.MissingReport("PRIVATE_OUTPUT", 239)
        for failure, peak, reason, stopped, kind in (
                (late, None, "real_time", "host deadline", "timeout"),
                (dead, None, "process_died", "abnormal exit", "abnormal_exit"),
                (dead, 1500, "process_died", "abnormal exit", "abnormal_exit"),
                (dead, 3050, "memory", "memory limit", "abnormal_exit"),
                (late, 3050, "real_time", "host deadline", "timeout"),
                (play_process.MissingReport("PRIVATE_OUTPUT", None), 3050, "memory", "memory limit", "missing_report"),
                (play_process.MissingReport("PRIVATE_OUTPUT", None), None, "unknown", "incomplete report", "missing_report")):
            with self.subTest(reason=reason, peak=peak):
                report = self.interrupted(failure, memory=1900, peak=peak)
                self.assertEqual([report[key] for key in ("stop_reason", "stopped", "failure_kind")], [reason, stopped, kind])
                self.assertEqual((report["memory_mb"], report["steps"][0]["memory_mb"]), (max(1900, peak or 0), 1900))
                self.assertEqual("3050 of 3072 MB" in report["summary"], peak == 3050)
                short = playtest.verdict(report)
                self.assertEqual((short["stop_reason"], short["memory_mb"]), (reason, report["memory_mb"]))

    def test_without_pictures_the_error_names_the_deadline_and_the_memory(self):
        def dispatch(job, *args):
            job.worker_peak_bytes, job.worker_limit_bytes = 3050 << 20, 3 << 30
            raise failure

        for failure, text in ((subprocess.TimeoutExpired("fixture", 2), "deadline of .* s of real time"),
                              (play_process.MissingReport("No report.", 239), "No report")):
            with mock.patch.object(play_pool, "run", side_effect=dispatch):
                job = playtest.Job({"file": str(self.file), "mode": "play"})
                self.assertTrue(job.wait(10))
            self.assertIsInstance(job.error, type(failure))
            self.assertRegex(str(job.error), text + ".*3050 of 3072 MB")

    def test_zero_and_unrecognized_nonzero_exits_do_not_invent_a_cause(self):
        for code, kind in ((0, "missing_report"), (239, "abnormal_exit")):
            with self.subTest(code=code):
                report = self.interrupted(play_process.MissingReport("PRIVATE_OUTPUT", code))
                self.assertEqual(report["failure_kind"], kind)
                self.assertIs(report["timed_out"], False)
                self.assertIs(report["crashed"], code != 0)
                self.assertEqual(report["exit_code"], code)
                self.assertEqual(report["exit_code_hex"], f"0x{code:08X}")
                self.assertNotIn("os_diagnostic", report)

    def test_recognized_native_status_survives_compaction(self):
        code, name = (0xC0000005, "STATUS_ACCESS_VIOLATION") if os.name == "nt" else (-signal.SIGTERM, "SIGTERM")
        report = self.interrupted(play_process.MissingReport("PRIVATE_OUTPUT", code))
        for result in (report, playtest.verdict(report)):
            self.assertEqual(result["failure_kind"], "abnormal_exit")
            self.assertEqual(result["os_diagnostic"], name)
            self.assertEqual(result["exit_code"], code)
            self.assertEqual(result["exit_code_hex"], f"0x{code & 0xffffffff:08X}")
