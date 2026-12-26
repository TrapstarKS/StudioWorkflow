"""Simulated pipes only. Neither entry point may launch an executable."""

import io
import json
import subprocess
import threading
import unittest
from unittest import mock

from studioworkflow import performance, play_process, playtest, studio


class Pipe(io.BytesIO):
    def __init__(self, data=b""):
        super().__init__(data)
        self.transferred = bytearray()
        self.first = None
        self.worker = None

    def start(self):
        self.worker = threading.current_thread()
        if self.first:
            callback, self.first = self.first, None
            callback()

    def read(self, size):
        self.start()
        if not 0 < size <= play_process.BLOCK:
            raise AssertionError("unbounded read")
        chunk = super().read(size)
        self.transferred.extend(chunk)
        return chunk

    def write(self, buffer):
        self.start()
        self.transferred.extend(buffer[:7])
        return min(len(buffer), 7)


class Child:
    def __init__(self, stdout=b'{"ok":true}', stderr=b"", code=0):
        self.stdin, self.stdout, self.stderr = Pipe(), Pipe(stdout), Pipe(stderr)
        self.code = code
        self.returncode = None
        self.killed = threading.Event()
        self.kill = mock.Mock(side_effect=self.killed.set)
        self.wait = mock.Mock(side_effect=self.reap)

    def poll(self):
        return self.returncode

    def reap(self, timeout):
        self.returncode = -9 if self.killed.is_set() else self.code
        return self.returncode


class PlayProcessTests(unittest.TestCase):
    def setUp(self):
        self.spawn = self.enterContext(mock.patch.object(subprocess, "Popen"))
        self.system = self.enterContext(mock.patch.object(play_process, "os"))
        self.system.name = "posix"
        self.system.pipe.return_value = (41, 42)
        self.select = self.enterContext(mock.patch.object(play_process, "select"))
        self.select.PIPE_BUF = 512
        self.select.poll.return_value.poll.return_value = [(7, 1)]
        self.interrupt = self.enterContext(mock.patch.object(studio, "_cancel_windows_io"))
        self.command = ["private folder/versão/play_test"]
        self.env = {"KIU_LOCAL_STORES": "1", "TMP": "Área privada"}
        self.request = {"file": "fixture.rbxl", "seconds": 3}

    def invoke(self, child, background, *, comparing=False):
        self.spawn.return_value = child

        def run(request, job=None):
            return playtest._invoke(job, self.command, request, 10, self.env, comparing=comparing)

        try:
            if not background:
                return run(self.request)
            with mock.patch.object(playtest, "play_test", run):
                job = playtest.Job(self.request.copy(), before_start=lambda job: setattr(self, "job", job))
                self.assertTrue(job.wait(30), "a pipe kept the job alive")
            if job.error is not None:
                self.assertIsNone(job.result)
                raise job.error
            return job.result
        finally:
            if child is not None:
                self.assertIsNotNone(child.poll())
                self.assertTrue(child.wait.called)
                for call in child.wait.call_args_list:
                    self.assertGreater(call.kwargs["timeout"], 0)
                for stream in (child.stdin, child.stdout, child.stderr):
                    self.assertTrue(stream.closed)
                    if stream.worker:
                        self.assertFalse(stream.worker.is_alive())

    def test_both_routes_drain_concurrently_at_the_exact_byte_limits(self):
        prefix = b'{"ok":true,"text":"'
        data = prefix + b"a" * (play_process.BLOCK - len(prefix) - 1) + "🦀".encode() + b'\\n"}\n'
        noise = b"\xff" * 31
        for background in (False, True):
            for system in ("nt", "posix"):
                with self.subTest(background=background, system=system), \
                        mock.patch.object(play_process, "MAX_STDOUT", len(data)), \
                        mock.patch.object(play_process, "MAX_STDERR", len(noise)):
                    self.system.name = system
                    child = Child(data, noise)
                    barrier = threading.Barrier(3, timeout=30)
                    for stream in (child.stdin, child.stdout, child.stderr):
                        stream.first = barrier.wait
                    self.assertEqual(self.invoke(child, background), json.loads(data))
                    self.assertEqual(json.loads(child.stdin.transferred), self.request)
                    self.assertEqual(child.stderr.transferred, noise)
                    child.kill.assert_not_called()
                    self.assertEqual(self.spawn.call_args.args, (self.command,))
                    self.assertEqual(self.spawn.call_args.kwargs, dict(
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        bufsize=0, env=self.env, creationflags=playtest.NO_WINDOW))

    def test_one_extra_byte_fails_even_after_valid_json_and_prevents_perf_publication(self):
        data = b'{"ok":true,"perf_id":"invalid"}'
        self.request["perf"] = True
        with mock.patch.object(play_process, "MAX_STDOUT", len(data)), \
                mock.patch.object(play_process, "MAX_STDERR", 8), \
                mock.patch.object(performance, "require_report") as validate:
            for background in (False, True):
                for channel in ("stdout", "stderr"):
                    child = Child(data + b" " * 100 if channel == "stdout" else data,
                                  b"private noise" if channel == "stderr" else b"")
                    limit = len(data) if channel == "stdout" else 8
                    with self.subTest(background=background, channel=channel), \
                            self.assertRaisesRegex(RuntimeError, f"{channel} exceeded {limit} bytes") as failed:
                        self.invoke(child, background)
                    self.assertNotIn("private", str(failed.exception))
                    self.assertEqual(len(getattr(child, channel).transferred), limit + 1)
                    child.kill.assert_called_once_with()
            validate.assert_not_called()

    def test_io_failure_stops_blocked_peers_without_disclosing_their_output(self):
        for background in (False, True):
            for channel in ("stdin", "stdout", "stderr"):
                child = Child()
                for stream in (child.stdin, child.stdout, child.stderr):
                    stream.first = lambda: child.killed.wait(30)
                getattr(child, channel).first = mock.Mock(side_effect=OSError("private data"))
                with self.subTest(background=background, channel=channel), \
                        self.assertRaisesRegex(RuntimeError, channel) as failed:
                    self.invoke(child, background)
                self.assertNotIn("private", str(failed.exception))
                child.kill.assert_called_once_with()

    def test_incomplete_invalid_or_unexpected_output_is_never_a_report(self):
        for background in (False, True):
            for data in (b'{"ok":true', b'{"ok":true}private', b'["private"]', b'{"ok":true}\xff'):
                with self.subTest(background=background, data=data), self.assertRaises(RuntimeError) as failed:
                    self.invoke(Child(data, b"private panic"), background)
                self.assertNotIn("private", str(failed.exception))
                self.assertLess(len(str(failed.exception)), 200)

    def test_structured_errors_and_failed_comparisons_remain_actionable(self):
        report = {"ok": False, "error": "comparison failed", "visual": {"frames": 1}}
        for background in (False, True):
            with self.assertRaisesRegex(ValueError, "no place file") as failed:
                self.invoke(Child(b'{"error":"no place file /private/place"}', code=1), background)
            self.assertNotIn("private", str(failed.exception))
            child = Child(json.dumps(report).encode(), code=1)
            self.assertEqual(self.invoke(child, background, comparing=True), report)
            with self.assertRaisesRegex(RuntimeError, "no complete capture.compare"):
                self.invoke(Child(b'{"ok":false,', code=1), background, comparing=True)

    def test_start_errors_hide_the_command(self):
        self.spawn.side_effect = PermissionError("private command")
        for background in (False, True):
            with self.assertRaisesRegex(RuntimeError, "permissions") as failure:
                self.invoke(None, background)
            self.assertNotIn("private", str(failure.exception))

    def test_deadline_includes_startup_and_io_and_cleanup_has_its_own_limit(self):
        for background in (False, True):
            for stage in ("startup", "pipes", "wait"):
                with self.subTest(background=background, stage=stage), mock.patch.object(play_process, "time") as clock, \
                        mock.patch.object(playtest, "time") as selection:
                    selection.monotonic.return_value = 0
                    child = Child()
                    if stage == "startup":
                        ticks = iter([0])
                    elif stage == "pipes":
                        child.stdout.first = lambda: child.killed.wait(30)
                        ticks = iter([0, 2, 9.999])
                    else:
                        ticks = iter([0, 2, 3, 7])

                        def expire(timeout):
                            if not child.killed.is_set():
                                raise subprocess.TimeoutExpired(self.command, timeout, output=b"private")
                            return child.reap(timeout)

                        child.wait.side_effect = expire
                    clock.monotonic.side_effect = lambda: next(ticks, 11)
                    with self.assertRaises(subprocess.TimeoutExpired) as failed:
                        self.invoke(child, background)
                    self.assertEqual(failed.exception.timeout, 10)
                    self.assertNotIn("private", str(failed.exception))
                    self.assertIsNone(failed.exception.output)
                    child.kill.assert_called_once_with()
                    if stage == "wait":
                        self.assertEqual(child.wait.call_args_list[0].kwargs["timeout"], 3)
                    self.assertLessEqual(child.wait.call_args.kwargs["timeout"], play_process.CLEANUP_SECONDS)

    def test_reaping_a_slow_child_uses_only_the_remaining_cleanup_budget(self):
        for background in (False, True):
            with mock.patch.object(play_process, "time") as clock, mock.patch.object(play_process, "MAX_STDOUT", 2):
                child = Child()
                clock.monotonic.return_value = 10

                def reap(timeout):
                    if child.wait.call_count == 1:
                        clock.monotonic.return_value += timeout
                        raise subprocess.TimeoutExpired(self.command, timeout)
                    return child.reap(timeout)

                child.wait.side_effect = reap
                with self.assertRaisesRegex(RuntimeError, "stdout exceeded"):
                    self.invoke(child, background)
                self.assertEqual(child.wait.call_count, 2)
                budget = sum(call.kwargs["timeout"] for call in child.wait.call_args_list)
                self.assertLessEqual(budget, play_process.CLEANUP_SECONDS)
                child.kill.assert_called_once_with()

    def test_windows_unblocks_only_the_pending_reader_when_eof_never_arrives(self):
        self.system.name = "nt"
        reading, interrupted = threading.Event(), threading.Event()
        child = Child()

        def block():
            reading.set()
            interrupted.wait(30)

        def fail():
            if reading.wait(30):
                raise OSError("broken writer")

        child.stdout.first = block
        child.stdin.first = fail
        self.interrupt.side_effect = lambda thread: interrupted.set()
        with self.assertRaisesRegex(RuntimeError, "stdin"):
            self.invoke(child, True)
        self.interrupt.assert_called_once_with(child.stdout.worker)
        child.kill.assert_called_once_with()

    def test_posix_stop_wakes_a_reader_even_when_another_process_holds_the_pipe(self):
        reading, closed = threading.Event(), threading.Event()
        child = Child()

        def poll():
            if threading.current_thread().name == "play_test stdout":
                reading.set()
                if closed.wait(30):
                    return [(41, 1)]
            return [(7, 1)]

        def fail():
            if reading.wait(30):
                raise OSError("broken writer")

        self.select.poll.return_value.poll.side_effect = poll
        self.system.close.side_effect = lambda fd: closed.set() if fd == 42 else None
        child.stdin.first = fail
        with self.assertRaisesRegex(RuntimeError, "stdin"):
            self.invoke(child, True)
        self.assertEqual(self.system.close.call_args_list, [mock.call(42), mock.call(41)])
        self.assertFalse(child.stdout.transferred)
        self.interrupt.assert_not_called()
        child.kill.assert_called_once_with()

    def test_cancellation_during_spawn_reaps_without_writing(self):
        child = Child()
        self.spawn.side_effect = lambda *a, **kw: self.job.cancel() or child
        with self.assertRaises(playtest.Cancelled):
            self.invoke(child, True)
        child.kill.assert_called_once_with()
        self.assertEqual(child.stdin.transferred, b"")

    def test_cancellation_during_input_prevents_success(self):
        child = Child()
        child.stdin.first = lambda: self.job.cancel()
        with self.assertRaises(playtest.Cancelled):
            self.invoke(child, True)
        self.assertTrue(child.killed.is_set())
