import io
import json
import subprocess
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool as pool, play_process


class Exchanges(unittest.TestCase):
    def setUp(self):
        self.worker = pool._Worker(None)
        self.process = self.worker.process = SimpleNamespace(
            stdin=io.BytesIO(), stdout=mock.Mock(), stderr=None, returncode=0, poll=lambda: None)
        self.addCleanup(self.worker.close)

    @staticmethod
    def job():
        return SimpleNamespace(lock=threading.Lock(), _io_ready=threading.Event(), raise_if_cancelled=mock.Mock())

    def exchange(self, job, payload):
        return self.worker.exchange(job, payload, time.monotonic() + 10)

    def test_studio_wraps_only_the_hosts_exact_serialization(self):
        workspace = 'C:\\work\\caf\u00e9'
        request = {"asset_auth": "studio", "probe": 'return "a\\b"\n'}
        text = json.dumps(request, separators=(",", ":"))
        expected = json.dumps({"workspace": workspace, "play": request}, separators=(",", ":"))
        job = self.job()
        job._wire = text, request
        with mock.patch.object(pool.json, "dumps", wraps=json.dumps) as encode:
            self.assertEqual(pool._studio_envelope(job, workspace, request, text), expected)
            encode.assert_called_once_with(workspace)
        self.assertEqual(pool._studio_envelope(job, workspace, request, "{}\n"), expected)
        changed = dict(request, probe="return 1")
        self.assertEqual(json.loads(pool._studio_envelope(job, workspace, changed, text))["play"], changed)

    def test_handshake_and_two_jobs_use_one_pump_until_close(self):
        self.process.stdout.read.side_effect = [
            b'{"serve":2,"asset_auth":"studio"}\n',
            b'{"prepared":true,"seq":1}\n', b'{"seq":1,"result":{"ok":false}}\n',
            b'{"prepared":true,"seq":2}\n', b'{"seq":2,"result":{"ok":true}}\n',
        ]
        first, second = self.job(), self.job()
        self.assertEqual(self.exchange(first, None)["serve"], 2)
        pump = self.worker.io
        for seq, job in enumerate((first, second), 1):
            self.assertEqual(self.exchange(job, b'{}\n'), {"prepared": True, "seq": seq})
            reply = self.exchange(job, b'{"start":%d}\n' % seq)
            self.assertEqual(reply, {"seq": seq, "result": {"ok": seq == 2}})
            self.assertIs(self.worker.io, pump)
            self.assertTrue(pump.is_alive())
            self.assertIsNone(job.process)
            self.assertFalse(job.owns_tree or job._io_ready.is_set())
        self.assertEqual(self.process.stdin.getvalue(), b'{}\n{"start":1}\n{}\n{"start":2}\n')
        self.worker.close()
        self.assertFalse(pump.is_alive())

    def test_late_frame_after_timeout_does_not_wake_a_fallback(self):
        job = self.job()
        reading, resume = threading.Event(), threading.Event()

        def read(limit):
            reading.set()
            resume.wait(10)
            return b'{"prepared":true,"seq":1}\n'

        def expire(timeout):
            self.assertTrue(reading.wait(5))
            return False

        self.process.stdout.read.side_effect = read
        try:
            with mock.patch.object(job._io_ready, "wait", expire), self.assertRaises(subprocess.TimeoutExpired):
                self.exchange(job, b'{}\n')
        finally:
            resume.set()
        self.worker.io.join(5)
        self.assertFalse(self.worker.io.is_alive())
        self.assertFalse(job._io_ready.is_set())
        self.assertEqual(self.process.stdin.getvalue(), b'{}\n')

    def test_bad_frame_cannot_return_the_last_answer(self):
        self.process.stdout.read.side_effect = [b'{"serve":1}\n', b'{}\n{}\n']
        job = self.job()
        self.assertEqual(self.exchange(job, None), {"serve": 1})
        with self.assertRaises(play_process.MissingReport):
            self.exchange(job, b'{}\n')
        self.assertFalse(job._io_ready.is_set())

    def test_start_cancelled_in_the_queue_is_never_written(self):
        job = self.job()
        job.cancelled = True
        self.worker.inbox.put((job, b'{"start":1}\n', [], time.monotonic() + 10))
        self.worker.inbox.put(None)
        self.worker._pump()
        self.assertEqual(self.process.stdin.getvalue(), b"")
        self.process.stdout.read.assert_not_called()

    def test_start_expired_in_the_queue_is_never_written(self):
        job = self.job()
        owner = threading.current_thread()
        self.process.stdout.read.return_value = b'{"seq":1}\n'
        with mock.patch.object(pool, "time") as clock:
            clock.monotonic.side_effect = lambda: 10 if threading.current_thread() is owner else 20
            with self.assertRaises(subprocess.TimeoutExpired):
                self.worker.exchange(job, b'{"start":1}\n', 20)
        self.assertEqual(self.process.stdin.getvalue(), b"")
        self.process.stdout.read.assert_not_called()
        self.assertFalse(job._io_ready.is_set())
        self.assertTrue(self.worker.stop.is_set())

    def test_both_pipes_belong_to_the_pump_until_it_stops(self):
        thread = self.worker.io = mock.Mock()
        thread.is_alive.return_value = True
        with mock.patch.object(play_process.os, "name", "posix"):
            with self.assertRaises(RuntimeError):
                self.worker.close()
        thread.join.assert_called_once()
        self.assertFalse(self.process.stdin.closed)
        self.process.stdout.close.assert_not_called()
        thread.is_alive.return_value = False

    def test_split_utf8_frame_counts_the_newline_in_the_limit(self):
        data = b'{"word":"caf\xc3\xa9"}\n'
        with mock.patch.object(play_process, "BLOCK", 1):
            self.assertEqual(pool._line(SimpleNamespace(stdout=io.BytesIO(data)), len(data)), {"word": "caf\u00e9"})
            with self.assertRaises(ValueError):
                pool._line(SimpleNamespace(stdout=io.BytesIO(data)), len(data) - 1)


class Reservations(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(pool, "_workers", []))
        self.enterContext(mock.patch.object(pool, "_sweep"))
        self.key = pool._Key(("root", 1, 1), ("binary",), True, (), False, "place", None)

    def idle(self):
        worker = pool._Worker(self.key)
        worker.timer = mock.Mock()
        worker.busy, worker.settling = False, True
        worker.used -= pool.SETTLED_SECONDS
        pool._workers.append(worker)
        return worker

    def test_expired_request_never_launches_another_process(self):
        worker = pool._Worker(self.key)
        self.addCleanup(worker.close)
        with mock.patch.object(pool, "_windows_slot", return_value=mock.Mock()), \
                mock.patch.object(pool.tempfile, "TemporaryDirectory"), mock.patch.object(subprocess, "Popen") as launch:
            with self.assertRaises(subprocess.TimeoutExpired):
                worker.start(Exchanges.job(), ["play_test"], {}, time.monotonic() - 1)
            launch.assert_not_called()

    def test_measurement_reserves_only_its_worker_and_replaces_it_if_too_large(self):
        old = self.idle()

        def measure(process):
            self.assertTrue(old.busy)
            self.assertTrue(pool._lock.acquire(blocking=False))
            pool._lock.release()
            return "memory 1600 MB"

        with mock.patch.object(pool, "_large", measure):
            fresh = pool._take(self.key)
        self.assertIsNot(fresh, old)
        self.assertEqual(pool._workers, [fresh])
        self.assertTrue(old.stop.is_set())
        pool._release(fresh, False)

    def test_cancelled_timer_skips_measurement_and_cannot_retire_a_new_run(self):
        worker = self.idle()
        with mock.patch.object(pool, "_large") as measure:
            pool._expire(worker, worker.used - 1, True)
            worker.busy = True
            pool._expire(worker, worker.used, True)
            measure.assert_not_called()
        self.assertEqual(pool._workers, [worker])

    def test_all_expired_processes_are_signalled_before_waiting_on_any_one(self):
        events = []
        for number in range(2):
            worker = self.idle()
            worker.used -= pool.IDLE_SECONDS
            worker.close_tree = lambda n=number: events.append(("kill", n))
            worker.close = lambda n=number: events.append(("wait", n))
        fresh = pool._take(self.key)
        self.assertEqual(events, [("kill", 0), ("kill", 1), ("wait", 0), ("wait", 1)])
        pool._release(fresh, False)
