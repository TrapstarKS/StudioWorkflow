"""Isolated Play through the host, using a disposable file and mocked process I/O."""

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import playtest, replication


def report():
    return {
        "ok": True, "stopped": "steps done",
        "replication": {"version": 1, "mode": "isolated", "clients": 2, "worlds": 3,
                        "latency_frames": 2, "frames": 92, "delivered": 0, "pending": 1, "dropped": 0,
                        "changes_delivered": 4, "changes_pending": 2},
        "steps": [{"i": 1, "ok": True, "run": 'return "olá"', "on": "server", "value": "olá"},
                  {"i": 2, "ok": True, "wait": 0},
                  {"i": 3, "ok": True, "run": "return 2", "on": "client", "as": 2, "value": 2}],
    }


def completed(value, code=0):
    return subprocess.CompletedProcess(["play_test"], code, json.dumps(value, ensure_ascii=False), "")


class IsolatedHost(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "ação 1.rbxlx"
        self.file.write_bytes(b"disposable")
        self.args = {"file": str(self.file), "replication": {"mode": "isolated", "clients": 2, "latency_frames": 2},
                     "steps": [{"run": 'return "olá"'}, {"wait": 0}, {"run": "return 2", "on": "client", "as": 2}]}
        self.binary = self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.root / "play_test"))
        self.folder = self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.run_process = self.enterContext(mock.patch.object(playtest.play_process, "run",
                                                              return_value=completed(report())))
        self.thread = self.enterContext(mock.patch.object(playtest.threading, "Thread"))

    def test_direct_uses_only_the_envelope_and_disposable_environment(self):
        with mock.patch.dict(os.environ, {"KIU_REAL_STORES": "1", "KIU_PLACE_ID": "1", "NO_PROXY": "*",
                                          "STUDIOWORKFLOW_ROOT": "unused", "ROBLOX_TEST": "unused"}):
            result = playtest.play_test(self.args)
        self.assertEqual(result, report())
        self.assertNotIn("on", self.args["steps"][0])
        self.run_process.assert_called_once()
        call = self.run_process.call_args
        self.assertEqual(call.args[0], [str(self.binary.return_value)])
        self.assertEqual(json.loads(call.kwargs["input"]), replication.envelope(self.args))
        self.assertIn("ação", call.kwargs["input"])
        self.assertEqual(call.kwargs["timeout"], 120)
        env = call.kwargs["env"]
        self.assertEqual(env["KIU_LOCAL_STORES"], "1")
        self.assertEqual(env["RAYON_NUM_THREADS"], "1")
        self.assertFalse(env.keys() & {"KIU_REAL_STORES", "KIU_PLACE_ID", "NO_PROXY", "STUDIOWORKFLOW_ROOT", "ROBLOX_TEST"})
        for key in ("TMPDIR", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            self.assertEqual(env[key], env["TEMP"])
        self.assertFalse(Path(env["TEMP"]).exists())
        self.folder.assert_not_called()

    def test_job_keeps_selected_binary_out_of_the_wire_and_snapshots_arguments(self):
        expected = replication.envelope(self.args)
        binary = str(self.root / "workspace" / "play_test")
        job = playtest.Job(dict(self.args, _binary=binary))
        self.args["steps"][2]["as"] = 1
        self.args["replication"]["clients"] = 1
        job.work()
        self.assertIsNone(job.error)
        self.assertEqual(job.result, report())
        self.assertTrue(job.done.is_set())
        call = self.run_process.call_args
        self.assertEqual(call.args[0], [binary])
        self.assertIs(call.kwargs["job"], job)
        self.assertEqual(json.loads(call.kwargs["input"]), expected)
        self.binary.assert_not_called()

    def test_shared_request_and_limits_unchanged(self):
        self.run_process.return_value = completed({"ok": True})
        args = {"file": "plain.rbxl", "seconds": 5}
        self.assertEqual(playtest.play_test(args), {"ok": True})
        self.assertEqual(json.loads(self.run_process.call_args.kwargs["input"]), args)
        self.assertEqual(self.run_process.call_args.kwargs["timeout"], 185)
        self.assertEqual(playtest.time_limit({"steps": [{"wait": 1}]}), 225)
        self.assertEqual(playtest.time_limit(dict(self.args, real_seconds=3)), 3)
        self.assertEqual(playtest.time_limit(dict(self.args, real_seconds=600)), 120)

    def test_job_cannot_cross_between_shared_and_isolated_after_validation(self):
        isolated = playtest.Job(self.args)
        del isolated.request["replication"]
        shared = playtest.Job({"file": str(self.file)})
        shared.request = self.args
        for job in (isolated, shared):
            job.work()
            self.assertIsInstance(job.error, ValueError)
            self.assertIsNone(job.result)
        self.run_process.assert_not_called()

    def test_invalid_options_stop_before_file_inspection_thread_or_process(self):
        with mock.patch.object(playtest, "_replication_file") as inspect:
            for fields in ({"replication": None}, {"replication": False}, {"replication_v1": self.args},
                           {"source": "live"}, {"allow_http": False}, {"profile_dir": None}, {"perf": True},
                           {"steps": [{"capture": True}]}, {"real_seconds": 1}, {"user": 1}, {"binary": "ignored"},
                           {"steps": [{"run": "return true", "on": "server", "as": 1}]}):
                for entry in (playtest.play_test, playtest.Job):
                    with self.subTest(fields=fields, entry=entry), self.assertRaises(ValueError):
                        entry({**self.args, **fields})
            for key in ("replication_v1", "replication_v2"):
                for entry in (playtest.play_test, playtest.Job):
                    with self.subTest(key=key, entry=entry), self.assertRaises(ValueError):
                        entry({"file": str(self.file), key: self.args})
            with self.assertRaises(ValueError):
                playtest.Job(self.args, prepare=mock.Mock())
            with self.assertRaises(ValueError):
                playtest.Job(self.args, captures=mock.Mock())
            with self.assertRaises(ValueError):
                playtest.Job(dict(self.args, _binary="relative"))
            inspect.assert_not_called()
        self.thread.assert_not_called()
        self.run_process.assert_not_called()
        self.binary.assert_not_called()
        self.folder.assert_not_called()

    def test_only_regular_local_files_before_job_start(self):
        folder = self.root / "directory.rbxl"
        folder.mkdir()
        for file in (folder, self.root / "missing.rbxl", r"\\host\share\place.rbxl", "a.rbxl:stream.rbxl"):
            with self.subTest(file=file), self.assertRaises(ValueError):
                playtest.Job(dict(self.args, file=str(file)))
        self.thread.assert_not_called()
        self.binary.assert_not_called()

    def test_rejects_linked_files_and_directories(self):
        lstat = os.lstat
        for path in (self.root, self.file):
            for mode, attributes in ((stat.S_IFLNK, 0), (lstat(path).st_mode, stat.FILE_ATTRIBUTE_REPARSE_POINT)):
                linked = SimpleNamespace(st_mode=mode, st_nlink=1, st_file_attributes=attributes)
                with mock.patch.object(os, "lstat", side_effect=lambda p: linked if p == path else lstat(p)):
                    with self.subTest(path=path, mode=mode), self.assertRaisesRegex(ValueError, "linked"):
                        playtest.play_test(self.args)
        if os.name != "nt":
            alias = self.root / "alias.rbxlx"
            alias.symlink_to(self.file)
            with self.assertRaisesRegex(ValueError, "linked"):
                playtest.play_test(dict(self.args, file=str(alias)))
        self.run_process.assert_not_called()

    def test_file_changed_before_launch_or_during_play(self):
        job = playtest.Job(self.args)
        self.file.write_bytes(b"changed")
        job.work()
        self.assertIsInstance(job.error, ValueError)
        self.run_process.assert_not_called()

        def replace(*args, **kwargs):
            self.file.write_bytes(b"another change")
            return completed(report())

        self.run_process.side_effect = replace
        with self.assertRaisesRegex(ValueError, "changed"):
            playtest.play_test(self.args)

    def test_never_falls_back_or_retries_with_a_top_level_file(self):
        for response in (completed({"error": "file is required"}, 1), completed({"ok": True}),
                         completed({"ok": True, "steps": report()["steps"], "stopped": "steps done"}),
                         completed(report(), 1)):
            self.run_process.reset_mock()
            self.run_process.return_value = response
            with self.subTest(response=response), self.assertRaises(RuntimeError):
                playtest.play_test(self.args)
            self.run_process.assert_called_once()
            self.assertEqual(json.loads(self.run_process.call_args.kwargs["input"]).keys(), {"replication_v1"})

    def test_report_validation_after_invoke_before_success(self):
        for key, value in (("as", 1), ("on", "server"), ("i", 1), ("ok", False)):
            result = report()
            result["steps"][2][key] = value
            with mock.patch.object(playtest, "_invoke", return_value=result), self.subTest(key=key):
                with self.assertRaisesRegex(RuntimeError, "step 3"):
                    playtest.play_test(self.args)

    def test_invalid_json_evidence_cannot_override_failure(self):
        for data in ('"ok":false', '"extra":NaN', '"extra":1e9999'):
            self.run_process.return_value = subprocess.CompletedProcess([], 0, "{" + data + "," + json.dumps(report())[1:])
            with self.subTest(data=data), self.assertRaises(RuntimeError):
                playtest.play_test(self.args)

    def test_explicit_failure_survives_and_cannot_issue_a_perf_reference(self):
        failure = {"ok": False, "error": "incomplete", "steps": [], "stopped": "time cap"}
        self.run_process.return_value = completed(dict(failure, perf_id="unexpected", perf_comparison={}))
        self.assertEqual(playtest.play_test(self.args), failure)
        self.run_process.return_value = completed({"error": "step 1 failed to compile"}, 1)
        with self.assertRaisesRegex(ValueError, "step 1"):
            playtest.play_test(self.args)

    def test_timeout_and_cancellation_are_terminal(self):
        job = playtest.Job(self.args)
        job.cancel()
        job.work()
        self.assertIsInstance(job.error, playtest.Cancelled)
        self.run_process.assert_not_called()
        self.run_process.side_effect = subprocess.TimeoutExpired("play_test", 120)
        with self.assertRaises(subprocess.TimeoutExpired):
            playtest.play_test(self.args)
        self.run_process.assert_called_once()
        self.assertFalse(Path(self.run_process.call_args.kwargs["env"]["TEMP"]).exists())

    def test_cancel_at_end_cannot_return_success(self):
        job = playtest.Job(self.args)

        def cancel(*args, **kwargs):
            job.cancel()
            return completed(report())

        self.run_process.side_effect = cancel
        job.work()
        self.assertIsInstance(job.error, playtest.Cancelled)
        self.assertIsNone(job.result)
