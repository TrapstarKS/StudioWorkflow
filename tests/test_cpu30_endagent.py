import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studioworkflow import syntax


class SyntaxRetryTest(unittest.TestCase):
    def test_slow_start_uses_one_shot_until_the_next_probe(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        files = root / "studio/main/Files"
        files.mkdir(parents=True)
        target = files / "A.luau"
        target.write_bytes(b"return 1")
        checker = root / "checker.exe"
        checker.write_bytes(b"checker")
        checker.chmod(0o700)
        worker = syntax._Checker()
        self.enterContext(mock.patch.object(syntax, "_WORKER", worker))
        self.enterContext(mock.patch.object(syntax.rbxl, "KEEP_OPEN", True))
        clock = self.enterContext(mock.patch.object(syntax, "time"))
        self.enterContext(mock.patch.object(syntax.threading, "Timer"))
        lookup = self.enterContext(mock.patch.object(syntax, "checker_binary", return_value=checker))
        once = self.enterContext(mock.patch.object(syntax, "_once", return_value={"checked": 1, "errors": []}))
        slow, ready = mock.Mock(), mock.Mock()
        slow.line.side_effect = TimeoutError
        ready.line.return_value = {"ready": "luau_check"}
        ready.ask.return_value = {"id": 1, "checked": 1, "errors": []}
        start = self.enterContext(mock.patch.object(syntax.rbxl, "Server", side_effect=[slow, ready]))
        self.addCleanup(worker.close)

        clock.monotonic.return_value = 100
        self.assertTrue(syntax.check_syntax(root, "main")["ok"])
        slow.close.assert_called_once()
        self.assertEqual(lookup.call_count, 2)
        clock.monotonic.return_value = 159
        self.assertTrue(syntax.check_syntax(root, "main")["ok"])
        self.assertEqual(start.call_count, 1)
        self.assertEqual(once.call_args_list, [mock.call(checker, [str(target)])] * 2)

        clock.monotonic.return_value = 160
        self.assertTrue(syntax.check_syntax(root, "main")["ok"])
        self.assertEqual(start.call_count, 2)
        self.assertEqual(once.call_count, 2)
        ready.ask.assert_called_once_with([1, [str(target)]], timeout=syntax.REQUEST_SECONDS)
