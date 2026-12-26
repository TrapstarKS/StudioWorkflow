import unittest
from unittest import mock

from studioworkflow import rbxl


class InterruptedReaderTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(rbxl.SERVER, {"running": None, "without": None}))
        self.enterContext(mock.patch.object(rbxl, "query_binary", return_value="reader"))
        self.enterContext(mock.patch.object(rbxl, "identity_of", return_value=("reader", 1)))
        self.enterContext(mock.patch.object(rbxl, "_resolve", return_value=("reader", "override")))
        self.once = self.enterContext(mock.patch.object(rbxl, "_one_off"))
        self.process = self.enterContext(mock.patch.object(rbxl.subprocess, "Popen")).return_value
        self.process.poll.return_value = None
        self.addCleanup(rbxl.close_server)

    def test_thread_start_failure_reaps_process_and_closes_unclaimed_pipes(self):
        with mock.patch.object(rbxl.threading.Thread, "start", side_effect=RuntimeError("no thread")), \
                self.assertRaisesRegex(RuntimeError, "no thread"):
            rbxl.Server("reader", ("reader", 1))
        self.process.kill.assert_called_once_with()
        self.process.wait.assert_called_once_with(timeout=2)
        self.process.stdin.close.assert_called_once_with()
        self.process.stdout.close.assert_called_once_with()

    def test_interrupt_after_thread_started_leaves_pipe_cleanup_to_the_worker(self):
        with mock.patch.object(rbxl.threading, "Thread") as thread:
            worker = thread.return_value
            worker.is_alive.return_value = True
            worker.start.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                rbxl.Server("reader", ("reader", 1))
        self.process.kill.assert_called_once_with()
        worker.join.assert_called_once()
        self.assertLessEqual(worker.join.call_args.kwargs["timeout"], 2)
        self.process.stdin.close.assert_not_called()
        self.process.stdout.close.assert_not_called()

    def test_interrupted_ready_closes_without_marking_binary_legacy(self):
        with mock.patch.object(rbxl, "Server") as start:
            reader = start.return_value
            reader.ready.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                rbxl.rbxl_query({"file": "one.rbxl"}, keep_open=True)
        reader.close.assert_called_once_with()
        reader.ask.assert_not_called()
        self.assertEqual(rbxl.SERVER, {"running": None, "without": None})
        self.once.assert_not_called()

    def test_next_request_cannot_consume_reply_from_interrupted_exchange(self):
        old = rbxl.SERVER["running"] = mock.Mock(identity=("reader", 1))
        old.process.poll.return_value = None
        old.ask.side_effect = [KeyboardInterrupt(), {"file": "one.rbxl"}]
        with self.assertRaises(KeyboardInterrupt):
            rbxl.rbxl_query({"file": "one.rbxl"}, keep_open=True)
        old.close.assert_called_once_with()
        self.assertIsNone(rbxl.SERVER["running"])
        with mock.patch.object(rbxl, "Server") as start:
            start.return_value.ready.return_value = True
            start.return_value.ask.return_value = {"file": "two.rbxl"}
            answer = rbxl.rbxl_query({"file": "two.rbxl"}, keep_open=True)
        self.assertEqual(answer, {"file": "two.rbxl"})
        old.ask.assert_called_once_with({"file": "one.rbxl"})
        self.once.assert_not_called()
