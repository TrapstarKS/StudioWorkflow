import io
import json
from pathlib import Path
import os
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from studioworkflow import supervisor


INSTALLATION_ID = "0123456789abcdef"


class WindowsShutdownTests(unittest.TestCase):
    def setUp(self):
        self.child = Mock(pid=76543, stdout=io.BytesIO(b"bridge log\n"))
        self.child.poll.return_value = None
        self.child.wait.return_value = 1
        self.log = Mock()
        self.taskkill = Mock()
        self.now = 100
        self.workers = []

        def inline_thread(*, target, args=(), daemon):
            worker = Mock()
            worker.start.side_effect = lambda: target(*args)
            worker.is_alive.return_value = False
            self.workers.append(worker)
            return worker

        threads = self.enterContext(patch.object(supervisor, "threading", Mock(wraps=threading)))
        threads.Thread.side_effect = inline_thread
        self.enterContext(patch.object(supervisor, "time", SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch.object(supervisor, "os", SimpleNamespace(name="nt", getpid=lambda: 65432)))
        self.enterContext(patch.object(supervisor, "subprocess", SimpleNamespace(
            run=self.taskkill, Popen=Mock(return_value=self.child), CREATE_NEW_PROCESS_GROUP=512,
            PIPE=subprocess.PIPE, STDOUT=subprocess.STDOUT, DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError,
        )))

    def force(self):
        supervisor.terminate(self.child, force=True, log=self.log)

    def test_timeout_spends_part_of_the_second_wait(self):
        def timeout(command, **options):
            self.now += options["timeout"]
            raise subprocess.TimeoutExpired(command, options["timeout"])

        self.taskkill.side_effect = timeout
        self.force()
        self.taskkill.assert_called_once_with(
            ["taskkill", "/PID", "76543", "/T", "/F"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=2, check=True)
        self.child.kill.assert_called_once_with()
        self.child.wait.assert_called_once_with(timeout=6)
        self.assertIn("timed out", self.log.write.call_args.args[0])

    def test_unavailable_helper_uses_original_child_handle(self):
        self.taskkill.side_effect = FileNotFoundError("missing helper")
        self.force()
        self.child.kill.assert_called_once_with()
        self.child.wait.assert_called_once_with(timeout=8)
        self.assertIn("missing helper", self.log.write.call_args.args[0])

    def test_no_signal_or_helper_for_exited_child(self):
        self.child.poll.return_value = 0
        supervisor.terminate(self.child)
        self.force()
        self.taskkill.assert_not_called()
        self.child.send_signal.assert_not_called()
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_exit_before_worker_starts_never_targets_the_pid(self):
        self.child.poll.side_effect = [None, 0, 0]
        self.force()
        self.taskkill.assert_not_called()
        self.child.kill.assert_not_called()

    def test_concurrent_exit_after_taskkill_failure_skips_direct_kill(self):
        def exited(command, **options):
            self.child.poll.return_value = 1
            raise subprocess.CalledProcessError(128, command)

        self.taskkill.side_effect = exited
        self.force()
        self.child.kill.assert_not_called()
        self.assertIn("128", self.log.write.call_args.args[0])

    def test_final_poll_can_confirm_exit_at_the_deadline(self):
        def late_exit(timeout):
            self.child.poll.return_value = 0
            raise subprocess.TimeoutExpired("bridge", timeout)

        self.child.kill.side_effect = ProcessLookupError("already gone")
        self.child.wait.side_effect = late_exit
        self.force()
        self.assertIn("already gone", self.log.write.call_args.args[0])

    def test_unconfirmed_exit_reports_both_failures(self):
        self.taskkill.side_effect = subprocess.CalledProcessError(5, "taskkill")
        self.child.kill.side_effect = PermissionError("denied")
        self.child.wait.side_effect = subprocess.TimeoutExpired("bridge", 8)
        with self.assertRaisesRegex(RuntimeError, "taskkill.*5.*denied.*Bridge exit unconfirmed"):
            self.force()
        self.log.write.assert_not_called()

    def test_stuck_helper_reap_does_not_block_supervisor_or_claim_success(self):
        worker = Mock()
        worker.is_alive.return_value = True
        worker.join.side_effect = lambda timeout: setattr(self, "now", self.now + timeout)
        with patch.object(supervisor, "threading", SimpleNamespace(Thread=Mock(return_value=worker))):
            with self.assertRaisesRegex(RuntimeError, "taskkill completion unconfirmed"):
                self.force()
        worker.join.assert_called_once_with(timeout=3)
        self.child.kill.assert_called_once_with()
        self.child.wait.assert_called_once_with(timeout=5)

    def test_successful_helper_is_not_proof_of_exit_and_cleanup_still_runs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = root / ".studio-workflow"
        workspace = SimpleNamespace(root=root, state=state, config={"installation_id": INSTALLATION_ID})
        stopped = Mock()
        stopped.is_set.return_value = False
        stopped.wait.side_effect = lambda timeout: supervisor.request_stop(state / "supervisor.stop", INSTALLATION_ID)
        self.child.wait.side_effect = subprocess.TimeoutExpired("bridge", 8)
        self.taskkill.return_value = subprocess.CompletedProcess("taskkill", 0)
        signals = SimpleNamespace(SIGINT=2, SIGTERM=15, CTRL_BREAK_EVENT=1, signal=Mock())
        with patch.object(supervisor, "signal", signals), patch.object(supervisor, "module_environment", return_value={}):
            with self.assertRaisesRegex(supervisor.SelectiveStopError, "Bridge exit unconfirmed") as caught:
                supervisor.run(workspace, stopped=stopped)
        self.assertIsInstance(caught.exception.__cause__.__cause__, subprocess.TimeoutExpired)
        self.child.send_signal.assert_called_once_with(signals.CTRL_BREAK_EVENT)
        self.taskkill.assert_called_once()
        self.assertEqual(self.child.wait.call_args_list, [call(timeout=8), call(timeout=8)])
        self.workers[0].join.assert_called_once_with(timeout=2)
        self.assertTrue(self.child.stdout.closed)
        self.assertEqual((state / "serve.log").read_bytes(), b"bridge log\n")
        self.assertIn("Accepted stop request pid=65432 command=stop.", (state / "supervisor.log").read_text("utf-8"))
        self.assertFalse((state / "supervisor.stop").exists())
        with (state / "supervisor.lock").open("r+b") as lock:
            supervisor.lock_file(lock, blocking=False)


class PosixShutdownTests(unittest.TestCase):
    def setUp(self):
        self.child = Mock(pid=76543)
        self.child.poll.return_value = None
        self.os = SimpleNamespace(name="posix", killpg=Mock(), getpgid=Mock(return_value=self.child.pid),
                                  getsid=Mock(return_value=self.child.pid))
        self.enterContext(patch.object(supervisor, "os", self.os))
        self.enterContext(patch.object(supervisor, "signal", SimpleNamespace(SIGTERM=15, SIGKILL=9)))

    def test_live_group_is_rechecked_before_forcing(self):
        self.child.wait.side_effect = [subprocess.TimeoutExpired("bridge", 8), 0]
        supervisor._stop_child(self.child, Mock())
        self.assertEqual(self.os.killpg.call_args_list, [call(76543, 15), call(76543, 9)])
        self.assertEqual(self.os.getpgid.call_args_list, [call(76543), call(76543)])
        self.assertEqual(self.os.getsid.call_args_list, [call(76543), call(76543)])
        self.assertEqual(self.child.wait.call_args_list, [call(timeout=8), call(timeout=8)])

    def test_reaped_child_never_targets_a_reused_pid(self):
        self.child.poll.return_value = 0
        for force in (False, True):
            supervisor.terminate(self.child, force=force)
        self.os.getpgid.assert_not_called()
        self.os.killpg.assert_not_called()

    def test_exit_during_group_lookup_cancels_signal(self):
        self.child.poll.side_effect = [None, 0, None, 0]
        for force in (False, True):
            supervisor.terminate(self.child, force=force)
        self.os.killpg.assert_not_called()

    def test_foreign_group_or_session_cannot_be_signalled(self):
        for group, session in ((123, 76543), (76543, 123)):
            self.os.getpgid.return_value = group
            self.os.getsid.return_value = session
            with self.subTest(group=group), self.assertRaisesRegex(RuntimeError, "exit unconfirmed"):
                supervisor.terminate(self.child)
        self.os.killpg.assert_not_called()

    def test_timeout_does_not_authorize_forcing_a_changed_group(self):
        self.child.wait.side_effect = subprocess.TimeoutExpired("bridge", 8)
        self.os.getpgid.side_effect = [76543, 123]
        with self.assertRaisesRegex(RuntimeError, "exit unconfirmed"):
            supervisor._stop_child(self.child, Mock())
        self.os.killpg.assert_called_once_with(76543, 15)

    def test_missing_group_does_not_prove_exit(self):
        self.os.killpg.side_effect = ProcessLookupError("gone")
        with self.assertRaisesRegex(RuntimeError, "exit unconfirmed") as caught:
            supervisor.terminate(self.child)
        self.assertIs(caught.exception.__cause__, self.os.killpg.side_effect)
        self.child.poll.side_effect = [None, None, 0]
        supervisor.terminate(self.child)

    def test_second_timeout_requires_a_final_exit_check(self):
        self.child.wait.side_effect = subprocess.TimeoutExpired("bridge", 8)
        with self.assertRaisesRegex(RuntimeError, "exit unconfirmed"):
            supervisor._stop_child(self.child, Mock())
        self.child.poll.side_effect = [None, None, None, None, 0]
        supervisor._stop_child(self.child, Mock())


class StopRequestTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = root / ".studio-workflow"
        state.mkdir()
        self.workspace = SimpleNamespace(root=root, state=state, config={"installation_id": INSTALLATION_ID})
        self.path = state / "supervisor.stop"
        self.stopped = Mock()
        self.stopped.is_set.return_value = False
        self.stopped.wait.side_effect = self.publish
        self.child = Mock(pid=76543)
        self.child.poll.return_value = None
        self.spawn = self.enterContext(patch.object(supervisor.subprocess, "Popen", return_value=self.child))
        self.terminate = self.enterContext(patch.object(supervisor, "terminate"))
        self.enterContext(patch.object(supervisor, "module_environment", return_value={}))
        threads = self.enterContext(patch.object(supervisor, "threading", Mock(wraps=threading)))
        threads.current_thread.return_value = threads.main_thread.return_value = object()
        self.reader = threads.Thread.return_value = Mock(ident=1)
        self.reader.is_alive.return_value = False
        self.handlers = Mock(side_effect=["old-term", "old-int", None, None])
        self.enterContext(patch.object(supervisor, "signal", SimpleNamespace(SIGTERM=15, SIGINT=2, signal=self.handlers)))
        self.locks = {}

        def acquire(stream, *, blocking):
            self.assertFalse(blocking)
            name = Path(stream.name).name
            if name == "supervisor.lock":
                self.assertFalse(self.locks["supervisor.stop.lock"].closed)
            if name in self.locks and not self.locks[name].closed:
                raise BlockingIOError(name)
            self.locks[name] = stream

        self.enterContext(patch.object(supervisor, "lock_file", side_effect=acquire))

    def publish(self, timeout):
        self.stopped.wait.side_effect = AssertionError("Stop request was lost")
        supervisor.request_stop(self.path, INSTALLATION_ID)
        self.assertEqual(self.path.read_bytes(), INSTALLATION_ID.encode("ascii"))

    def supervise(self):
        return supervisor.run(self.workspace, stopped=self.stopped)

    def test_the_bridge_learns_who_supervises_it(self):
        self.supervise()
        self.assertEqual(self.spawn.call_args.kwargs["env"], {supervisor.SUPERVISOR_PID: str(os.getpid())})

    def test_the_log_names_a_supervisor_that_ended_without_a_goodbye(self):
        heartbeat, log = (self.workspace.state / name for name in ("supervisor.heartbeat", "supervisor.log"))
        heartbeat.write_text(json.dumps({"at": 1_800_000_000, "pid": 4242, "state": "running", "reason": None}))
        self.supervise()
        self.assertIn("Supervisor pid=4242 ended without a goodbye. Last seen 2027-01-15T08:00:00Z.\n", log.read_text())
        for left in ('{"at": 1, "pid": 4242, "state": "stopped", "reason": "shutdown"}', "[]", '{"at": 1e99, "pid": 1, '
                     '"state": "running"}', '{"state": "running"}', "{"):
            with self.subTest(left):
                log.unlink()
                heartbeat.write_text(left)
                self.stopped.wait.side_effect = self.publish
                self.handlers.side_effect = ["old-term", "old-int", None, None]
                self.supervise()
                self.assertNotIn("goodbye", log.read_text())

    def test_startup_excludes_writer_only_until_stale_request_is_cleared(self):
        self.path.write_text(INSTALLATION_ID)
        unlink = Path.unlink

        def interleave(path, **kwargs):
            if path == self.path and not self.spawn.called:
                self.assertFalse(self.locks["supervisor.lock"].closed)
                clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 1]))
                with patch.object(supervisor, "time", clock), self.assertRaisesRegex(TimeoutError, "stop lock"):
                    supervisor.request_stop(self.path, INSTALLATION_ID)
            return unlink(path, **kwargs)

        def publish_after_start(timeout):
            self.assertFalse(self.path.exists())
            self.assertTrue(self.locks["supervisor.stop.lock"].closed)
            self.assertFalse(self.locks["supervisor.lock"].closed)
            self.publish(timeout)

        self.stopped.wait.side_effect = publish_after_start
        with patch.object(Path, "unlink", interleave):
            self.assertTrue(self.supervise())
        self.terminate.assert_called_once_with(self.child)
        self.assertFalse(self.path.exists())
        self.assertTrue(all(stream.closed for stream in self.locks.values()))

    def test_startup_unlink_failure_is_not_selective_and_releases_both_locks(self):
        self.path.write_text(INSTALLATION_ID)
        with patch.object(Path, "unlink", side_effect=PermissionError("stale")), self.assertRaises(PermissionError):
            self.supervise()
        self.spawn.assert_not_called()
        self.assertTrue(self.locks["supervisor.lock"].closed)
        self.assertTrue(self.locks["supervisor.stop.lock"].closed)

    def test_partial_handler_setup_preserves_startup_error_and_restores_first_handler(self):
        failure = ValueError("install failed")
        self.handlers.side_effect = ["old-term", failure, OSError("restore failed")]
        with self.assertRaises(ValueError) as caught:
            self.supervise()
        self.assertIs(caught.exception, failure)
        self.assertIn("restore failed", failure.__notes__[0])
        self.assertEqual(self.handlers.call_args_list[-1], call(15, "old-term"))
        self.assertTrue(self.locks["supervisor.lock"].closed)
        self.spawn.assert_not_called()

    def test_unrelated_stop_is_neither_accepted_nor_removed(self):
        other = "1234567890abcdef"
        self.path.write_text(other)
        self.stopped.wait.side_effect = lambda timeout: setattr(self.stopped.is_set, "return_value", True)
        self.assertTrue(self.supervise())
        self.spawn.assert_called_once()
        self.assertEqual(self.path.read_text(), other)

    def test_global_event_precedes_unaccepted_marker(self):
        def stop_both(timeout):
            self.publish(timeout)
            self.stopped.is_set.return_value = True

        self.stopped.wait.side_effect = stop_both
        failure = RuntimeError("Global shutdown failed")
        self.terminate.side_effect = failure
        with self.assertRaises(RuntimeError) as caught:
            self.supervise()
        self.assertIs(caught.exception, failure)
        self.assertTrue(self.locks["supervisor.lock"].closed)

    def test_replacement_during_shutdown_is_preserved(self):
        other = "1234567890abcdef"
        self.terminate.side_effect = lambda child: supervisor.request_stop(self.path, other)
        self.assertTrue(self.supervise())
        self.assertEqual(self.path.read_text(), other)

    def test_accepted_stop_unlink_failure_is_selective_and_releases_lock(self):
        failure = PermissionError("marker locked")
        with patch.object(Path, "unlink", side_effect=failure), self.assertRaises(supervisor.SelectiveStopError) as caught:
            self.supervise()
        self.assertIs(caught.exception.__cause__, failure)
        self.child.wait.assert_called_once_with(timeout=8)
        self.assertEqual(self.handlers.call_args_list[-2:], [call(15, "old-term"), call(2, "old-int")])
        self.assertTrue(all(stream.closed for stream in self.locks.values()))

    def test_uncertain_exit_survives_reader_handler_and_unlink_failures(self):
        failure = RuntimeError("Bridge exit unconfirmed")
        self.terminate.side_effect = failure
        self.reader.join.side_effect = RuntimeError("reader failure")
        self.handlers.side_effect = ["old-term", "old-int", OSError("restore failure"), None]
        with patch.object(Path, "unlink", side_effect=PermissionError("marker locked")):
            with self.assertRaisesRegex(supervisor.SelectiveStopError,
                                        "exit unconfirmed.*reader failure.*restore failure.*marker locked") as caught:
                self.supervise()
        self.assertIs(caught.exception.__cause__, failure)
        self.assertEqual(self.handlers.call_args_list[-1], call(2, "old-int"))
        self.assertTrue(self.locks["supervisor.lock"].closed)

    def test_reader_timeout_is_reported_without_waiting_twice(self):
        self.reader.is_alive.return_value = True
        with self.assertRaisesRegex(supervisor.SelectiveStopError, "reader exit unconfirmed"):
            self.supervise()
        self.reader.join.assert_called_once_with(timeout=2)
        self.assertFalse(self.path.exists())
        self.assertTrue(self.locks["supervisor.lock"].closed)

    def exit_before_restart(self):
        self.child.returncode = self.child.poll.return_value = 1
        self.stopped.wait.side_effect = [False, AssertionError("Unexpected poll after child exit")]

    def test_restart_only_signals_the_live_replacement(self):
        self.exit_before_restart()
        replacement = Mock(pid=76544)
        replacement.poll.return_value = None
        next_reader = Mock(ident=2)
        next_reader.is_alive.return_value = False
        supervisor.threading.Thread.side_effect = [self.reader, next_reader]

        def spawn(*args, **kwargs):
            if self.spawn.call_count == 1:
                return self.child
            self.reader.join.assert_called_once_with(timeout=2)
            self.reader.is_alive.assert_called_once_with()
            self.stopped.wait.side_effect = self.publish
            return replacement

        self.spawn.side_effect = spawn
        with patch.object(supervisor, "RESTART_DELAY", 0):
            self.assertTrue(self.supervise())
        self.assertEqual(self.spawn.call_count, 2)
        self.terminate.assert_called_once_with(replacement)
        self.reader.join.assert_called_once_with(timeout=2)
        next_reader.join.assert_called_once_with(timeout=2)
        next_reader.is_alive.assert_called_once_with()

    def test_live_reader_blocks_restart_without_rejoining_or_signalling(self):
        self.exit_before_restart()
        self.reader.is_alive.return_value = True
        with patch.object(supervisor, "RESTART_DELAY", 0):
            with self.assertRaisesRegex(RuntimeError, "reader exit unconfirmed") as caught:
                self.supervise()
        self.assertNotIsInstance(caught.exception, supervisor.SelectiveStopError)
        self.spawn.assert_called_once()
        supervisor.threading.Thread.assert_called_once()
        self.reader.join.assert_called_once_with(timeout=2)
        self.reader.is_alive.assert_called_once_with()
        self.terminate.assert_not_called()
        self.child.wait.assert_not_called()
        self.assertTrue(self.locks["supervisor.lock"].closed)
        log = (self.workspace.state / "supervisor.log").read_text(encoding="utf-8")
        self.assertIn("Bridge exited with code 1", log)
        self.assertIn("reader exit unconfirmed", log)
        self.assertNotIn("restarting", log.lower())

    def test_failed_restart_join_keeps_original_error_without_another_wait(self):
        self.exit_before_restart()
        failure = RuntimeError("join failed")
        self.reader.join.side_effect = failure
        self.reader.is_alive.return_value = True
        with self.assertRaises(RuntimeError) as caught:
            self.supervise()
        self.assertIs(caught.exception, failure)
        self.assertIn("reader exit unconfirmed", failure.__notes__[0])
        self.reader.join.assert_called_once_with(timeout=2)
        self.spawn.assert_called_once()
        self.terminate.assert_not_called()

    def test_selective_stop_during_restart_join_reports_reader_timeout_locally(self):
        self.exit_before_restart()
        self.reader.join.side_effect = self.publish
        self.reader.is_alive.return_value = True
        with self.assertRaisesRegex(supervisor.SelectiveStopError, "reader exit unconfirmed") as caught:
            self.supervise()
        self.assertIsInstance(caught.exception.__cause__, RuntimeError)
        self.assertFalse(self.path.exists())
        self.stopped.set.assert_not_called()
        self.spawn.assert_called_once()
        self.reader.join.assert_called_once_with(timeout=2)
        self.terminate.assert_not_called()

    def test_global_stop_during_restart_join_prevents_replacement(self):
        self.exit_before_restart()
        self.reader.join.side_effect = lambda timeout: setattr(self.stopped.is_set, "return_value", True)
        with patch.object(supervisor, "RESTART_DELAY", 0):
            self.assertTrue(self.supervise())
        self.spawn.assert_called_once()
        self.reader.join.assert_called_once_with(timeout=2)
        self.reader.is_alive.assert_called_once_with()
        self.terminate.assert_not_called()
