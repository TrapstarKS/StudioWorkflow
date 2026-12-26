import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool as pool, play_pool_scripts as scripts, play_process, playtest


class WorkerFallback(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.binary = self.root / "binary"
        self.binary.touch()
        self.place = self.root / "private.rbxl"
        self.place.write_bytes(b"place")
        self.job = SimpleNamespace(workspace=self.root, lock=threading.Lock(), _io_ready=threading.Event(),
                                   raise_if_cancelled=mock.Mock())
        self.enterContext(mock.patch.object(pool, "_workers", []))
        self.enterContext(mock.patch.object(pool, "_unsupported_studio", {}))
        self.enterContext(mock.patch.object(pool, "_sweep"))
        self.start = self.enterContext(mock.patch.object(pool._Worker, "start", return_value=False))

    def attempt(self, **options):
        request = dict(file=str(self.place), **options)
        command = [str(self.binary)]
        if options.get("asset_auth") == "studio":
            command += ["--asset-auth", "studio"]
        return pool.run(self.job, command, request, json.dumps(request), time.monotonic() + 30, {"TMPDIR": "tmp"})

    def test_exclusions_report_only_the_reason(self):
        for fields, why in [({"profile_dir": str(self.root)}, "profile"), ({"seed": {"secret": 1}}, "seed"),
                            ({"perf": {}}, "perf"), ({"allow_http": True}, "game HTTP")]:
            with self.subTest(why=why):
                self.assertIsNone(self.attempt(**fields))
                self.assertEqual(self.job.worker_fallback, why)
        with mock.patch.object(pool, "MAX_PLACE", 1):
            self.assertIsNone(self.attempt())
            self.assertEqual(self.job.worker_fallback, "place size limit")
        self.start.assert_not_called()

    def test_busy_backoff_and_startup_remain_distinct(self):
        with mock.patch.object(pool, "MAX_TOTAL", 0):
            self.assertIsNone(self.attempt())
            self.assertEqual(self.job.worker_fallback, "workers busy")
        key = pool._key(self.root, self.binary, {"file": str(self.place), "asset_auth": "studio"}, {"TMPDIR": "tmp"})
        pool._unsupported_studio[key.binary] = time.monotonic() + 60
        self.assertIsNone(self.attempt(asset_auth="studio"))
        self.assertEqual(self.job.worker_fallback, "studio handshake backoff")
        self.start.side_effect = OSError(str(self.place))
        self.assertIs(self.attempt(), False)
        self.assertEqual(self.job.worker_fallback, "worker startup failed")
        self.assertFalse(pool._workers)

    def test_verdict_carries_only_the_host_reason(self):
        report = {"ok": True, "stopped": "done", "worker_fallback": str(self.place)}
        child = subprocess.CompletedProcess([], 0, json.dumps(report), "")
        with mock.patch.object(play_process, "run", return_value=child) as invoke, \
                mock.patch.object(playtest, "studio_folder", return_value=None):
            job = playtest.Job({"file": str(self.place), "_binary": str(self.binary),
                                "allow_http": True, "report": "verdict"}, workspace=self.root)
            self.assertTrue(job.wait(15))
            self.assertIsNone(job.error)
            self.assertEqual(job.result["worker_fallback"], "game HTTP")
            self.assertTrue(job.result["ok"])
            self.start.assert_not_called()
            invoke.assert_called_once()


class ScriptRefresh(unittest.TestCase):
    def test_only_same_size_files_need_a_byte_comparison(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source = root / "studio" / "demo" / "Files"
        target = root / "copy" / "Files"
        for directory in (source, target):
            (directory / "Service").mkdir(parents=True)
            (directory / "Service" / "small.luau").write_bytes(b"a")
            (directory / "Service" / "same.luau").write_bytes(b"abc")
        edited = source / "Service" / "same.luau"
        stamp = edited.stat()
        edited.write_bytes(b"def")
        os.utime(edited, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        (source / "Service" / "small.luau").write_bytes(b"longer")
        job = SimpleNamespace(raise_if_cancelled=mock.Mock())
        old_open = os.open

        def checked(path, *args, **kwargs):
            self.assertNotEqual(path, target / "Service" / "small.luau")
            return old_open(path, *args, **kwargs)

        with mock.patch.object(scripts.os, "open", side_effect=checked):
            self.assertTrue(scripts._refresh(source, target, job))
        self.assertEqual((target / "Service" / "same.luau").read_bytes(), b"def")
        self.assertEqual((target / "Service" / "small.luau").read_bytes(), b"longer")
