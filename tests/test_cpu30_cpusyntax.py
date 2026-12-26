import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import syntax


class SyntaxWorkerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = self.root / "studio" / "main" / "Files"
        self.files.mkdir(parents=True)
        for name in ("B.luau", "A.luau"):
            (self.files / name).write_bytes(b"return 1")
        self.binary = self.root / "checker.exe"
        self.binary.write_bytes(b"one")
        self.binary.chmod(0o700)
        self.worker = syntax._Checker()
        self.enterContext(mock.patch.object(syntax, "_WORKER", self.worker))
        self.enterContext(mock.patch.object(syntax.rbxl, "KEEP_OPEN", True))
        self.lookup = self.enterContext(mock.patch.object(syntax, "checker_binary", return_value=self.binary))
        self.start = self.enterContext(mock.patch.object(syntax.rbxl, "Server", side_effect=self.server))
        self.timer = self.enterContext(mock.patch.object(syntax.threading, "Timer"))
        self.run = self.enterContext(mock.patch.object(syntax.subprocess, "run"))
        self.run.return_value = mock.Mock(returncode=0, stdout='{"checked": 2, "errors": []}')
        self.addCleanup(self.worker.close)

    @staticmethod
    def server(binary, identity):
        server = mock.Mock(identity=identity)
        server.process.poll.return_value = None
        server.line.return_value = {"ready": "luau_check"}
        server.ask.side_effect = lambda request, timeout: {"id": request[0], "checked": len(request[1]), "errors": []}
        return server

    def check(self, paths=None):
        return syntax.check_syntax(self.root, "main", paths, limit=1)

    def test_rechecks_every_path_in_order_even_for_same_size_and_time(self):
        self.assertEqual(self.check()["checked"], 2)
        server = self.worker.server
        a, b = self.files / "A.luau", self.files / "B.luau"
        server.ask.assert_called_once_with([1, [str(a), str(b)]], timeout=syntax.REQUEST_SECONDS)
        info = a.stat()
        a.write_bytes(b"return (")
        os.utime(a, ns=(info.st_atime_ns, info.st_mtime_ns))
        error = {"path": str(a), "line": 1, "message": "expected expression"}
        server.ask.side_effect = None
        server.ask.return_value = {"id": 2, "checked": 3, "errors": [error, error]}
        report = self.check(["A.luau", "B.luau", "A.luau"])
        server.ask.assert_called_with([2, [str(a), str(b), str(a)]], timeout=syntax.REQUEST_SECONDS)
        self.assertEqual((report["ok"], report["error_count"], report["truncated"]), (False, 2, True))
        self.assertEqual([e["path"] for e in report["errors"]], ["A.luau"])
        self.assertEqual(self.lookup.call_count, 2)
        self.assertEqual(self.start.call_count, 1)
        self.timer.return_value.start.assert_called_once()
        self.run.assert_not_called()

    def test_binary_replacement_and_old_timer_do_not_reuse_or_close_the_wrong_worker(self):
        self.check()
        previous = self.worker.server
        _, expire, args = self.timer.call_args.args
        info = self.binary.stat()
        self.binary.write_bytes(b"two")
        os.utime(self.binary, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.check()
        previous.close.assert_called_once()
        current = self.worker.server
        self.assertIsNot(current, previous)
        expire(*args)
        current.close.assert_not_called()
        _, expire, args = self.timer.call_args.args
        expire(*args)
        current.close.assert_called_once()
        self.assertIsNone(self.worker.server)

    def test_failed_binary_verification_blocks_reuse(self):
        self.check()
        self.lookup.side_effect = RuntimeError("checksum mismatch")
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            self.check()
        self.worker.server.ask.assert_called_once()
        self.run.assert_not_called()

    def test_paths_beyond_the_error_limit_still_have_to_be_local(self):
        self.check()
        error = {"path": str(self.files / "A.luau"), "line": 1, "message": "expected expression"}
        outside = dict(error, path=str(self.root / "outside.luau"))
        self.worker.server.ask.side_effect = [{"id": 2, "checked": 2, "errors": [error, outside]}]
        with self.assertRaises(ValueError):
            self.check()

    def test_old_binary_uses_original_path_protocol_after_one_probe(self):
        old = mock.Mock()
        old.line.side_effect = TimeoutError
        self.start.side_effect = None
        self.start.return_value = old
        for _ in range(2):
            self.assertTrue(self.check()["ok"])
        old.close.assert_called_once()
        old.ask.assert_not_called()
        self.assertEqual(self.start.call_count, 1)
        self.assertEqual(self.run.call_count, 2)
        self.assertEqual(self.lookup.call_count, 3)
        self.assertEqual(self.run.call_args.kwargs["input"].splitlines(),
                         [str(self.files / "A.luau"), str(self.files / "B.luau")])

    def test_late_or_incomplete_response_discards_worker(self):
        for failure in (TimeoutError(), None, {"id": -1, "checked": 2, "errors": []},
                        {"id": 2, "checked": 1, "errors": []}):
            self.check()
            server = self.worker.server
            if isinstance(failure, dict) and failure["checked"] == 1:
                failure["id"] = self.worker.sequence + 1
            server.ask.side_effect = [failure]
            with self.assertRaisesRegex(RuntimeError, "luau_check"):
                self.check()
            server.close.assert_called_once()
            self.assertIsNone(self.worker.server)
        self.run.assert_not_called()

    def test_one_shot_invocation_starts_no_worker(self):
        with mock.patch.object(syntax.rbxl, "KEEP_OPEN", False):
            self.assertTrue(self.check()["ok"])
        self.run.assert_called_once()
        self.start.assert_not_called()
        self.timer.assert_not_called()
