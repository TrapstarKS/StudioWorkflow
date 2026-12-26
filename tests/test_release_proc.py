import io
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool, play_process, play_retention, play_video, playtest


class PlayCleanup(unittest.TestCase):
    def test_stopped_writer_does_not_load_the_next_picture(self):
        stop = threading.Event()

        def blocks():
            yield b"frame"
            self.fail("requested another picture")

        def send(data):
            stop.set()
            return len(data)

        stream = mock.Mock()
        stream.write.side_effect = send
        play_process._transfer(stream, "stdin", blocks(), None, stop, None)
        stream.write.assert_called_once()

    def test_stop_during_pipe_wait_prevents_write(self):
        stream, stop = io.BytesIO(), threading.Event()
        with mock.patch.object(play_process, "_pipe_ready", return_value=lambda: stop.set() or True):
            play_process._transfer(stream, "stdin", b"play", None, stop, None)
        self.assertEqual(stream.getvalue(), b"")

    def test_late_worker_response_cannot_pass_the_deadline(self):
        worker = play_pool._Worker(None)
        worker.io = mock.Mock()
        job = SimpleNamespace(lock=threading.Lock(), _io_ready=mock.Mock(), raise_if_cancelled=mock.Mock())

        def late(timeout):
            _, _, output, _ = worker.inbox.get_nowait()
            output.append({"ok": True})
            return True

        job._io_ready.wait.side_effect = late
        with mock.patch.object(play_pool, "time") as clock, self.assertRaises(subprocess.TimeoutExpired):
            clock.monotonic.side_effect = [8, 9, 11]
            worker.exchange(job, b"play", 10)
        self.assertTrue(worker.stop.is_set())

    def test_changed_picture_is_rejected_before_sending_its_header(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = root / "frame-001.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (1).to_bytes(4, "big") * 2 + b"\x08\x06\0\0\0")
        info = path.stat()
        os.utime(path, (1, 1))
        with self.assertRaisesRegex(ValueError, "Frame changed"):
            next(play_video._blocks([(path, info)], (1, 1), None))

    def test_failed_timer_retires_worker_even_after_memory_check(self):
        for settling in (False, True):
            worker = play_pool._Worker(None)
            with self.subTest(settling=settling), mock.patch.object(play_pool, "_workers", [worker]), \
                    mock.patch.object(play_pool, "_large", return_value=None), \
                    mock.patch.object(play_pool.threading, "Timer") as timer:
                if settling:
                    play_pool._release(worker, True, True, True)
                timer.return_value.start.side_effect = RuntimeError()
                if settling:
                    play_pool._expire(worker, worker.used, True)
                else:
                    play_pool._release(worker, True, True)
                self.assertFalse(play_pool._workers)
                self.assertTrue(worker.stop.is_set())

    def test_replaced_sweep_stamp_is_not_overwritten(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        area = playtest.CaptureArea(root / ".studio-workflow" / "captures")
        area.captures.mkdir(parents=True)
        stamp = area.captures / play_retention.STAMP
        stamp.touch()
        replacement = root / "replacement"
        replacement.write_bytes(b"keep")
        os.utime(replacement, (1, 1))
        plain = playtest._plain

        def swap(path, **options):
            info = plain(path, **options)
            if path == stamp and replacement.exists():
                replacement.replace(stamp)
            return info

        with mock.patch.object(playtest, "_plain", side_effect=swap):
            self.assertFalse(play_retention._claim(area))
        self.assertEqual(stamp.read_bytes(), b"keep")

    def test_partial_or_malformed_frame_list_cannot_authorize_deletion(self):
        for frame, partial in ((True, False), (1.0, False), (1, True)):
            report = {"partial": partial, "visual": {"captures": [{"frame": frame, "run": "run-12345678"}]}}
            self.assertEqual(play_retention._disposable(report, "run-12345678", None, True), [])

    def test_video_with_a_gap_cannot_authorize_early_deletion(self):
        shots = [{"frame": n, "run": "run-12345678"} for n in range(1, 5)]
        for index, frame in enumerate((1, 3, 4), 1):
            shots[frame - 1]["video_index"] = index
        report = {"visual": {"captures": shots}, "video": {"ok": True, "frames": 3, "requested_frames": 3}}
        self.assertEqual(play_retention._disposable(report, "run-12345678", SimpleNamespace(st_size=12), False), [])
