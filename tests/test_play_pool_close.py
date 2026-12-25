"""How pooled Play processes end: at exit, when one is slow and when its folder is held. Real processes, no engine."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from studioworkflow import play_pool

ROOT = Path(__file__).resolve().parents[1]
SERVE = """
import json, sys
print(json.dumps({"serve": 1}), flush=True)
for number, line in enumerate(sys.stdin, 1):
    print(json.dumps({"seq": number, "retire": False, "result": {"ok": True}}), flush=True)
"""
HOST = """
import json, subprocess, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from studioworkflow import play_pool

root, start = Path(sys.argv[1]), subprocess.Popen
subprocess.Popen = lambda command, **options: start([sys.executable, str(root / "serve.py")], **options)
request = {"file": str(root / "input.rbxl"), "mode": "check"}
job = SimpleNamespace(workspace=root, result=None, lock=threading.Lock(), _io_ready=threading.Event(),
                      raise_if_cancelled=lambda: None, process=None)
answer = play_pool.run(job, [str(root / "play_test")], request, json.dumps(request), time.monotonic() + 30,
                       {**__import__("os").environ, "TMPDIR": str(root)})
worker, = play_pool._workers
print(json.dumps({"answer": answer, "pid": worker.process.pid, "folder": worker.scratch.name}))
"""


class HostExit(unittest.TestCase):
    def test_a_server_that_ends_with_a_warm_process_leaves_no_error_and_no_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for name in ("input.rbxl", "play_test"):
                (root / name).touch()
            (root / "serve.py").write_text(SERVE, encoding="utf-8")
            scratch = root / "temp"
            scratch.mkdir()
            env = dict(os.environ, PYTHONPATH=str(ROOT), TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
            done = subprocess.run([sys.executable, "-c", HOST, str(root)], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            report = json.loads(done.stdout)
            self.assertEqual(report["answer"][1], {"ok": True})
            self.assertEqual(list(scratch.iterdir()), [])


class SlowEnd(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(play_pool, "_workers", []))
        self.enterContext(mock.patch.object(play_pool, "_sweep", create=True))
        self.key = play_pool._Key(("root", 1, 1), ("binary",), True, (), False, "place", None)

    def worker(self, *failures, **changes):
        """An idle worker whose close() raises each failure in turn and then works."""
        worker = play_pool._Worker(self.key._replace(**changes))
        worker.busy, worker.timer, worker.closed = False, mock.Mock(), threading.Event()
        failures = list(failures)

        def close():
            if failures:
                raise failures.pop(0)
            worker.closed.set()

        worker.close = close
        play_pool._workers.append(worker)
        return worker

    def test_a_process_slow_to_end_does_not_fail_the_next_play(self):
        old = [self.worker(RuntimeError("did not finish cleanup"), place=f"other-{n}") for n in range(play_pool.MAX_WORKSPACE)]
        fresh = play_pool._take(self.key)
        self.assertEqual(fresh.key, self.key)
        self.assertTrue(old[0].closed.wait(30))

    def test_one_that_cannot_close_does_not_keep_the_others_open(self):
        workers = [self.worker(PermissionError("folder in use")), self.worker(RuntimeError("slow")), self.worker()]
        play_pool.close_idle()
        self.assertTrue(all(worker.closed.wait(30) for worker in workers))
        self.assertEqual(play_pool._workers, [])

    def test_a_held_folder_never_takes_a_report_back(self):
        worker = self.worker(PermissionError("folder in use"))
        play_pool._release(worker, False)
        self.assertTrue(worker.closed.wait(30))

    def test_a_failed_run_is_told_and_its_process_is_still_closed(self):
        worker = self.worker(RuntimeError("did not finish cleanup"))
        with self.assertRaisesRegex(RuntimeError, "cleanup"):
            play_pool._release(worker, False)
        self.assertTrue(worker.closed.wait(30))

    def test_a_process_still_ending_is_waited_for(self):
        worker = play_pool._Worker(self.key)
        worker.close_tree = mock.Mock()
        process = worker.process = mock.Mock(returncode=None)

        def wait(timeout):
            process.returncode = 1

        process.wait.side_effect = wait
        worker.close()
        # TerminateProcess on a process that is ending answers "ended" while its folder is still in use.
        process.kill.assert_not_called()
        process.wait.assert_called_once()


class HeldFiles(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "only Windows keeps a file that is open")
    def test_a_file_that_windows_holds_never_takes_the_report_back(self):
        from studioworkflow import playtest
        report = {"ok": False, "errors": ["the real failure"]}
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        files = root / "studio" / "demo" / "Files"
        files.mkdir(parents=True)
        (files / "A.luau").write_text("return 1")
        place = root / "place.rbxl"
        place.write_text("place")
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(tempfile, "tempdir", temp))

        def run(job, command, text, timeout, environment):
            for folder in (environment["TMPDIR"], *filter(None, [job.script_snapshot])):
                self.enterContext(open(Path(folder) / "held", "w"))
            return 0, {**report, "local_scripts": {"same": 1}}, ""

        with mock.patch.object(playtest.Job, "run", run), \
                mock.patch.object(playtest, "play_binary", return_value=Path(sys.executable)):
            for scripts in ({}, {"local_scripts": str(files)}):
                job = playtest.Job({"file": str(place), "seconds": 1, **scripts}, workspace=root)
                self.assertTrue(job.wait(20))
                self.assertIsNone(job.error)
                self.assertEqual(job.result["errors"], report["errors"])


class Leftovers(unittest.TestCase):
    def test_only_old_folders_of_this_tool_are_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("sw-play-worker-old", "sw-guest-assets-old", "sw-play-worker-new", "someone-else"):
                (root / name).mkdir()
                (root / name / "file").touch()
                if not name.endswith("new"):
                    old = time.time() - play_pool.LEFTOVER_SECONDS - 60
                    os.utime(root / name, (old, old))
            with mock.patch.object(play_pool.tempfile, "gettempdir", return_value=folder), \
                    mock.patch.object(play_pool, "_swept", threading.Event()):
                play_pool._sweep()
                for thread in threading.enumerate():
                    if thread.name == "play_test leftovers":
                        thread.join(5)
            self.assertEqual({path.name for path in root.iterdir()}, {"sw-play-worker-new", "someone-else"})


if __name__ == "__main__":
    unittest.main()
