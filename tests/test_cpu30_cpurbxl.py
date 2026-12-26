import io
import json
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import rbxl


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(rbxl.SERVER, {"running": None, "without": None}))
        self.enterContext(mock.patch.object(rbxl, "KEEP_OPEN", True))
        self.binary = self.enterContext(mock.patch.object(rbxl, "query_binary", return_value="reader"))
        self.enterContext(mock.patch.object(rbxl, "identity_of", return_value=("reader", 1)))
        self.once = self.enterContext(mock.patch.object(rbxl.subprocess, "run"))
        self.once.return_value = SimpleNamespace(returncode=0, stdout='{"nodes":[]}\n')
        self.timer = self.enterContext(mock.patch.object(rbxl.threading, "Timer"))

    def reader(self, replies="", *, stdin=None, limit=None):
        process = mock.Mock(stdin=io.StringIO() if stdin is None else stdin,
                            stdout=io.StringIO('{"ready":"rbx_query"}\n' + replies))
        process.poll.return_value = None
        with mock.patch.object(rbxl.subprocess, "Popen", return_value=process):
            reader = rbxl.Server("reader", ("reader", 1), reply_limit=limit)
        self.addCleanup(reader.close)
        self.assertTrue(reader.ready())
        return reader

    def test_script_and_arguments_round_trip_on_one_line_in_both_modes(self):
        request = {"action": "run", "file": "m.rbxl", "args": ["\U0001f642", "\0", "\r\n"],
                   "code": "-- \u00e1\u00e9\u00ed\u00f3\u00fa\nreturn 'a\\b'"}
        reader = self.reader('{"nodes":[]}\n')
        answer = reader.ask(request, timeout=1)
        self.timer.assert_not_called()
        with mock.patch.object(rbxl, "KEEP_OPEN", False):
            self.assertEqual(rbxl.rbxl_query(request), answer)
        sent = self.once.call_args.kwargs["input"]
        self.assertEqual(reader.process.stdin.getvalue(), sent + "\n")
        self.assertNotIn("\n", sent)
        self.assertEqual(json.loads(sent), request)
        self.assertLess(len(sent.encode()), len(json.dumps(request)))
        broken = dict(request, args=["\ud800"])
        self.assertEqual(json.loads(rbxl._request_text(broken).encode()), broken)

    def test_character_limit_still_includes_the_newline(self):
        line = '{"name":"ReplicatedStorage\U0001f642"}\n'
        for limit, output, expected in ((len(line), line, {"name": "ReplicatedStorage\U0001f642"}),
                                        (len(line) - 1, line, None), (len(line), line[:-1], None)):
            with self.subTest(limit=limit, output=output):
                reader = self.reader(output, limit=limit)
                self.assertEqual(reader.ask({"file": "m.rbxl"}, timeout=1), expected)

    def test_stalled_input_uses_the_reply_timeout_and_discards_the_worker(self):
        for operation in ("write", "flush"):
            with self.subTest(operation=operation):
                writing, killed = threading.Event(), threading.Event()

                def stall(*args):
                    writing.set()
                    killed.wait(2)
                    raise BrokenPipeError

                def expire(*, timeout):
                    self.assertTrue(0 < timeout <= rbxl.REQUEST_SECONDS)
                    self.assertTrue(writing.wait(1))
                    raise queue.Empty

                stdin = mock.Mock()
                getattr(stdin, operation).side_effect = stall
                reader = rbxl.SERVER["running"] = self.reader(stdin=stdin)
                reader.process.kill.side_effect = killed.set
                with mock.patch.object(reader.lines, "get", side_effect=expire), \
                        mock.patch.object(rbxl, "_resolve", return_value=("reader", "override")), \
                        self.assertRaisesRegex(RuntimeError, "did not answer within"):
                    rbxl.rbxl_query({"file": "m.rbxl"})
                self.assertTrue(killed.is_set())
                self.assertFalse(reader.worker.is_alive())
                self.assertIsNone(rbxl.SERVER["running"])
                self.once.assert_not_called()

    def test_spent_budget_prevents_dispatch(self):
        stdin = mock.Mock()
        reader = self.reader(stdin=stdin)
        with mock.patch.object(rbxl, "time") as clock:
            clock.monotonic.side_effect = [7, 8]
            with self.assertRaises(TimeoutError):
                reader.ask({"file": "m.rbxl"}, timeout=1)
        reader.close()
        stdin.write.assert_not_called()

    def test_broken_pipe_and_eof_still_allow_a_one_off_retry(self):
        for broken in (True, False):
            with self.subTest(broken=broken), mock.patch.object(rbxl, "_resolve", return_value=("reader", "override")):
                stdin = mock.Mock()
                if broken:
                    stdin.write.side_effect = BrokenPipeError
                reader = rbxl.SERVER["running"] = self.reader(stdin=stdin)
                self.assertEqual(rbxl.rbxl_query({"file": "m.rbxl"}), {"nodes": []})
                self.assertTrue(reader.eof)
                self.assertFalse(reader.worker.is_alive())
                self.assertIsNone(rbxl.SERVER["running"])
        self.assertEqual(self.once.call_count, 2)

    def test_one_off_parses_the_original_report_with_trailing_newline(self):
        class Report(str):
            def strip(self):
                raise AssertionError("unnecessary copy of the report")

        result = {"returned": ["item" * 4096, {"value": 42}]}
        self.once.return_value.stdout = Report(json.dumps(result) + "\n")
        request = {"file": "m.rbxl", "action": "run", "code": "return place.Name"}
        self.assertEqual(rbxl.rbxl_query(request, keep_open=False), result)

    def test_explicit_lifetime_reuses_the_reader_without_changing_the_default(self):
        request = {"file": "m.rbxl"}
        with mock.patch.object(rbxl, "Server") as start, \
                mock.patch.object(rbxl, "_resolve", return_value=("reader", "override")):
            reader = start.return_value
            reader.identity = ("reader", 1)
            reader.process.poll.return_value = None
            reader.ready.return_value = True
            reader.ask.side_effect = [{"n": 1}, {"n": 2}]
            with mock.patch.object(rbxl, "KEEP_OPEN", False):
                self.assertEqual(rbxl.rbxl_query(request, keep_open=True), {"n": 1})
                self.assertEqual(rbxl.rbxl_query(request, keep_open=True), {"n": 2})
                self.assertEqual(rbxl.rbxl_query(request), {"nodes": []})
            self.assertEqual(rbxl.rbxl_query(request, keep_open=False), {"nodes": []})
        self.assertIs(rbxl.KEEP_OPEN, True)
        start.assert_called_once()
        self.assertEqual(reader.ask.call_args_list, [mock.call(request), mock.call(request)])
        self.assertEqual(self.once.call_count, 2)

    def test_queries_share_a_timer_and_a_delayed_callback_observes_the_last_answer(self):
        moments = (0, 1, 7)
        reader = rbxl.SERVER["running"] = self.reader("".join('{"n":%d}\n' % n for n in moments))
        now = self.enterContext(mock.patch.object(rbxl.time, "monotonic", return_value=0))
        for moment in moments:
            now.return_value = moment
            self.assertEqual(reader.ask({"file": "m.rbxl"}), {"n": moment})
        self.timer.assert_called_once()
        self.timer.return_value.cancel.assert_not_called()

        now.return_value = rbxl.IDLE_SECONDS
        delay, callback, args = self.timer.call_args.args
        self.assertEqual(delay, rbxl.IDLE_SECONDS)
        callback(*args)
        self.assertIs(rbxl.SERVER["running"], reader)
        reader.process.kill.assert_not_called()
        now.return_value += 7
        delay, callback, args = self.timer.call_args.args
        self.assertEqual(delay, 7)
        callback(*args)
        self.assertIsNone(rbxl.SERVER["running"])
        self.assertFalse(reader.worker.is_alive())
        self.assertTrue(reader.process.stdin.closed)
        self.assertTrue(reader.process.stdout.closed)
        reader.process.kill.assert_called_once()
        callback(*args)
        reader.process.kill.assert_called_once()

    def test_fallback_rechecks_the_binary_even_on_the_first_request(self):
        for ready in (False, True):
            with self.subTest(ready=ready), mock.patch.dict(rbxl.SERVER, without=None), \
                    mock.patch.object(rbxl, "Server") as start:
                self.binary.side_effect = ["reader", RuntimeError("verification failed")]
                start.return_value.ready.return_value = ready
                start.return_value.ask.return_value = None
                with self.assertRaisesRegex(RuntimeError, "verification failed"):
                    rbxl.rbxl_query({"file": "m.rbxl"})
                start.return_value.close.assert_called_once()
                self.once.assert_not_called()

    def test_known_legacy_binary_needs_only_one_verification_per_launch(self):
        rbxl.SERVER["without"] = ("reader", 1)
        with mock.patch.object(rbxl, "Server") as start:
            self.assertEqual(rbxl.rbxl_query({"file": "m.rbxl"}), {"nodes": []})
        start.assert_not_called()
        self.binary.assert_called_once()
        self.once.assert_called_once()
