import io
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_process, play_video


@unittest.skipUnless(os.name == "nt", "Windows job objects")
class WindowsJobTests(unittest.TestCase):
    def test_only_api_bindings_are_shared(self):
        import ctypes

        play_process._windows_job_api.cache_clear()
        self.addCleanup(play_process._windows_job_api.cache_clear)
        with mock.patch.object(ctypes, "WinDLL") as load:
            kernel = load.return_value
            kernel.CreateJobObjectW.side_effect = [11, 12]
            first = play_process._windows_job(SimpleNamespace(_handle=21), memory_limit=3 << 30)
            second = play_process._windows_job(SimpleNamespace(_handle=22), report_to=SimpleNamespace())
            second()
            first()
        load.assert_called_once_with("kernel32", use_last_error=True)
        self.assertEqual(kernel.AssignProcessToJobObject.call_args_list, [mock.call(11, 21), mock.call(12, 22)])
        self.assertEqual(kernel.QueryInformationJobObject.call_args.args[0], 12)
        self.assertEqual(kernel.CloseHandle.call_args_list, [mock.call(12), mock.call(11)])


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.ready = mock.Mock(return_value=True)
        self.system = self.enterContext(mock.patch.object(play_process, "os"))
        self.enterContext(mock.patch.object(play_process, "select", SimpleNamespace(PIPE_BUF=512)))
        self.enterContext(mock.patch.object(play_process, "_pipe_ready", return_value=self.ready))
        self.stream = mock.Mock()
        self.stream.fileno.return_value = 17

    def write(self, payload):
        play_process._transfer(self.stream, "stdin", payload, None, threading.Event(), 19)

    def test_large_writes_resume_at_the_first_unsent_byte(self):
        output = bytearray()
        sizes = []
        replies = iter((None, 31))

        def send(block):
            sizes.append(len(block))
            sent = next(replies, len(block))
            if sent is not None:
                output.extend(block[:sent])
            return sent

        self.stream.write.side_effect = send
        size = play_process.BLOCK
        blocks = (bytes(range(256)) * (size // 256) + b"x" * 35, b"tail")
        self.write(iter(blocks))
        self.system.set_blocking.assert_called_once_with(17, False)
        self.assertEqual(sizes, [size, size, size, 4, 4])
        self.assertEqual(output, b"".join(blocks))

    def test_wake_interrupts_a_would_block_retry(self):
        self.ready.side_effect = [True, False]
        self.stream.write.return_value = None
        self.write(b"x" * 2048)
        self.stream.write.assert_called_once()

    def test_blocking_fallback_never_writes_more_than_pipe_buf(self):
        self.system.set_blocking.side_effect = OSError("unsupported")
        self.stream.write.side_effect = len
        self.write(b"x" * 1025)
        self.assertEqual([len(call.args[0]) for call in self.stream.write.call_args_list], [512, 512, 1])


class MediaTests(unittest.TestCase):
    def test_empty_input_closes_on_the_caller_and_drains_metadata(self):
        closed = []

        class Input(io.BytesIO):
            def close(self):
                if not self.closed:
                    closed.append(threading.current_thread())
                super().close()

        child = SimpleNamespace(stdin=Input(), stdout=io.BytesIO(b"metadata"), stderr=io.BytesIO(),
                                returncode=0, wait=mock.Mock(return_value=0))
        with mock.patch.object(play_process.subprocess, "Popen", return_value=child), \
                mock.patch.object(play_process, "os", SimpleNamespace(name="nt")):
            result = play_process.run(["encoder"], input=b"", env={}, timeout=10, creationflags=0, fail_on_stderr=True)
        self.assertEqual(closed, [threading.current_thread()])
        self.assertEqual(result.stdout, "metadata")

    def test_fractional_fps_requires_exact_packet_ticks(self):
        steps = [{"capture": {"video": True, "fps": 30000 / 1001}, "times": 2}]
        video = play_video.plan(steps, {1: (2, None)})
        text = ("#tb 0: 1/90000\n#codec_id 0: h264\n#dimensions 0: 8x4\n"
                "0,0,0,3003,5,0xa\n0,3003,3003,3003,5,0xb\n")
        result = play_video._inspect_packets(text, None, video, (8, 4), 100)
        self.assertEqual(result["fps"], 30000 / 1001)
        with self.assertRaisesRegex(ValueError, "cadence"):
            play_video._inspect_packets(text.replace(",3003,5,0xb", ",3004,5,0xb"), None, video, (8, 4), 100)

    @unittest.skipIf(os.name == "nt", "POSIX path resolution")
    def test_missing_path_entries_skip_resolution_and_are_checked_again_next_time(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root, tools = folder / "workspace", folder / "tools"
        root.mkdir()
        tools.mkdir()
        candidate = tools / "ffprobe"
        with mock.patch.dict(os.environ, {"PATH": str(tools)}), mock.patch.object(play_video, "MAC_PACKAGE_FOLDERS", ()):
            with mock.patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve:
                self.assertIsNone(play_video._find(root, "ffprobe"))
                resolve.assert_called_once_with(root)
            candidate.write_bytes(b"fixture")
            candidate.chmod(0o700)
            self.assertEqual(play_video._find(root, "ffprobe"), candidate)
