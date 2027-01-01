"""No installed services, real user state, Studio or task scheduler."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import errno
from http.client import HTTPConnection, IncompleteRead
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from studioworkflow import bridge, bridge_ports, config, installation, supervisor
from test_core_protocol import CORE, PROJECT, instrument_package, save


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(installation, "user_home", return_value=self.temp))
        self.ws = self.workspace("first")

    def workspace(self, name):
        root = self.temp / name
        root.mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        data = {"version": 1, "installation_id": os.urandom(8).hex(), "port": port,
                "places": {"main": {"place_id": 1}}, "core": "rust", "auto_sync": False}
        (root / "studio-workflow.json").write_text(json.dumps(data), encoding="utf-8")
        ws = bridge.Workspace(root)
        self.addCleanup(ws.close)
        return ws


class Selection(Fixture):
    def heartbeat(self, workspace, started, reason):
        (workspace.state / "supervisor.heartbeat").write_text(json.dumps({
            "at": time.time(), "started": started, "core": "rust",
            "state": "stopped" if reason else "running", "reason": reason,
        }), encoding="utf-8")

    def test_new_launcher_inherits_only_its_own_helper_failure(self):
        for matching in (True, False):
            with self.subTest(matching=matching), patch.object(supervisor, "_register") as register:
                started = time.time()
                supervisor._transition(self.ws, "rust", 0, started=started)
                self.heartbeat(self.ws, started if matching else started - 1, "helper_failed")
                selected, _ = supervisor._select_core(self.ws)
                self.assertEqual(selected, "python" if matching else "rust")
                self.assertEqual(register.call_count, 0 if matching else 1)

    def test_watch_keeps_its_last_failed_attempt_until_the_writer_drains(self):
        cancel = Mock()
        cancel.is_set.return_value = False
        with self.ws.connect() as writer:
            def register(workspace):
                if launch.call_count == 1:
                    return  # The listener disappears before its first heartbeat.
                if launch.call_count == 3:
                    writer.execute("BEGIN IMMEDIATE")
                raise ConnectionError()

            def wait(seconds):
                self.assertEqual(seconds, 2)
                self.assertTrue(writer.in_transaction)
                self.assertEqual(supervisor.core_status(self.ws)["failures"], 3)
                writer.rollback()
                return False

            cancel.wait.side_effect = wait
            with patch.object(supervisor, "_register", side_effect=register) as launch, \
                    patch.object(supervisor, "_run_python", return_value=True) as python:
                self.assertTrue(supervisor.run(self.ws, stopped=cancel))
            cancel.wait.assert_called_once_with(2)
            self.assertEqual(launch.call_count, 3)
            python.assert_called_once_with(self.ws, stopped=cancel)
            self.assertEqual(supervisor.core_status(self.ws)["reason"], "rust_fallback")

    def test_watch_retries_transient_transition_errors_but_honors_stop(self):
        transition = supervisor._transition
        cancel = Mock()
        cancel.is_set.return_value = False
        cancel.wait.side_effect = [False, False, True]
        errors = iter([PermissionError(), TimeoutError(), supervisor.StartupError()])

        def fail_on_return(workspace, core, *args, **kwargs):
            if core == "python":
                raise next(errors)
            return transition(workspace, core, *args, **kwargs)

        def register(workspace):
            self.heartbeat(workspace, supervisor._runtime_record(workspace)["started"], "helper_failed")

        with patch.object(supervisor, "_transition", side_effect=fail_on_return), \
                patch.object(supervisor, "_register", side_effect=register) as launch, \
                patch.object(supervisor, "_run_python") as python:
            self.assertTrue(supervisor.run(self.ws, stopped=cancel))
            self.assertEqual(cancel.wait.call_count, 3)
            launch.assert_called_once()
            python.assert_not_called()

    def test_stop_during_registration_is_not_cleared_by_python_takeover(self):
        stop = self.ws.state / "supervisor.stop"

        def register(workspace):
            supervisor.request_stop(stop, workspace.config["installation_id"])
            raise supervisor._DaemonOutdated()

        with patch.object(supervisor, "_register", side_effect=register), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")):
            self.assertTrue(supervisor.run(self.ws))
        self.assertFalse(stop.exists())
        heartbeat = json.loads((self.ws.state / "supervisor.heartbeat").read_text(encoding="utf-8"))
        self.assertEqual(heartbeat["reason"], "stop_requested")

    def test_only_python_repairs_a_damaged_or_foreign_record_and_keeps_the_queue(self):
        path = supervisor._runtime_path(self.ws)
        self.pending("uncertain")
        foreign = json.dumps(dict(installation_id="different", core="rust", failures=2))
        for requested in ("python", "rust"):
            self.ws.config["core"] = requested
            for record in ("{", foreign):
                with self.subTest(core=requested, record=record), patch.object(supervisor, "_register") as launch, \
                        patch.object(supervisor, "_run_python", return_value=True) as python:
                    path.write_text(record, encoding="utf-8")
                    with (self.ws.state / "core-helper.lock").open("a+b") as helper:
                        bridge.lock_file(helper, blocking=False)
                        with self.assertRaises(BlockingIOError):
                            supervisor._select_core(self.ws)
                        self.assertEqual(path.read_text(encoding="utf-8"), record)
                    self.assertTrue(supervisor.run(self.ws))
                    launch.assert_not_called()
                    python.assert_called_once()
                    owner = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(owner["installation_id"], self.ws.config["installation_id"])
                    self.assertEqual((owner["core"], owner["failures"]), ("python", 0))
                    with self.ws.connect() as db:
                        self.assertEqual([r[0] for r in db.execute("SELECT state FROM operations")], ["uncertain"])

    def test_crash_window_survives_new_launchers_and_expires_old_exits(self):
        clock = Mock(wraps=time)
        for gaps, expected in (((40, 40, 40), "python"), ((40, 590, 40), "rust")):
            with self.subTest(gaps=gaps), patch.object(supervisor, "time", clock), \
                    patch.object(supervisor, "_register"):
                supervisor._transition(self.ws, "python", 0)
                clock.time.return_value = 1000
                selected, started = supervisor._select_core(self.ws)
                for gap in gaps:
                    self.assertEqual(selected, "rust")
                    clock.time.return_value += gap
                    self.heartbeat(self.ws, started, None)
                    selected, started = supervisor._select_core(self.ws)
                self.assertEqual(selected, expected)
                self.assertEqual(supervisor.core_status(self.ws)["failures"], 3 if expected == "python" else 2)

    def test_health_probes_require_consecutive_misses_and_target_the_current_listener(self):
        started = time.time()
        supervisor._transition(self.ws, "rust", 0, started=started)
        self.heartbeat(self.ws, started, None)
        cancel = Mock()
        cancel.wait.return_value = cancel.is_set.return_value = False
        missed = (None, "timeout")
        answers = [missed, missed, ({"ok": True}, None), missed, missed, missed]
        marker = self.ws.state / "core-recover.json"

        def probe(workspace, timeout, *, include_status):
            self.assertFalse(include_status)
            self.assertFalse(marker.exists())
            return answers.pop(0)

        with patch.object(supervisor, "HEALTH_INTERVAL", 0), \
                patch.object(installation, "_supervisor_running", side_effect=[True] * 7 + [False]), \
                patch.object(installation, "probe_bridge", side_effect=probe):
            self.assertTrue(supervisor._watch_listener(self.ws, started, cancel))
        self.assertFalse(answers)
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8")),
                         dict(installation_id=self.ws.config["installation_id"], started=started))
        self.assertFalse((self.ws.state / "supervisor.stop").exists())
        self.heartbeat(self.ws, started, "unresponsive")
        self.assertFalse(supervisor._requested_shutdown(self.ws, started))
        with patch.object(supervisor, "_register") as launch:
            self.assertEqual(supervisor._select_core(self.ws), ("python", None))
            launch.assert_not_called()

    def test_slow_daemon_owner_gets_one_startup_budget_even_if_a_second_child_exits(self):
        folder = supervisor._private_dir()
        for already_locked in (False, True):
            clock = Mock(wraps=time)
            clock.monotonic.return_value = 0

            def advance(delay):
                clock.monotonic.return_value += delay

            def spawn(directory):
                self.assertEqual(directory, folder)
                bridge.lock_file(owner, blocking=False)
                return Mock(poll=Mock(return_value=1))

            def alive(deadline, **kwargs):
                return clock.monotonic() >= 6

            clock.sleep.side_effect = advance
            with self.subTest(already_locked=already_locked), (folder / "daemon.lock").open("a+b") as owner, \
                    patch.object(supervisor, "time", clock), patch.object(supervisor, "_daemon_alive", side_effect=alive), \
                    patch.object(supervisor, "_spawn_daemon", side_effect=spawn) as launch, \
                    patch.object(supervisor, "_control", return_value={"ok": True}) as control:
                if already_locked:
                    bridge.lock_file(owner, blocking=False)
                self.assertEqual(supervisor._select_core(self.ws)[0], "rust")
                self.assertEqual(launch.call_count, 0 if already_locked else 1)
                control.assert_called_once()
                self.assertAlmostEqual(control.call_args.args[1] - clock.monotonic(), 4)
                self.assertEqual(supervisor.core_status(self.ws)["failures"], 0)

    def test_crash_before_health_ack_honors_only_the_matching_recovery_request(self):
        marker = self.ws.state / "core-recover.json"
        installation_id = self.ws.config["installation_id"]
        started = time.time()
        for owner, attempt, expected in (("other", started, "rust"), (installation_id, started - 1, "rust"),
                                         (installation_id, started, "python")):
            supervisor._transition(self.ws, "rust", 0, started=started)
            self.heartbeat(self.ws, started, None)
            marker.write_text(json.dumps(dict(installation_id=owner, started=attempt)), encoding="utf-8")
            with patch.object(supervisor, "_register"):
                self.assertEqual(supervisor._select_core(self.ws)[0], expected)

    def test_implicit_rust_default_respects_an_explicit_python_choice(self):
        del self.ws.config["core"]
        with patch.object(supervisor, "DEFAULT_CORE", "rust"), patch.object(supervisor, "_register") as register:
            self.assertEqual(supervisor._select_core(self.ws)[0], "rust")
            self.ws.config["core"] = "python"
            self.assertEqual(supervisor._select_core(self.ws), ("python", None))
        register.assert_called_once()

    def test_fallback_resets_once_per_release_and_still_checks_pending_edits(self):
        supervisor._transition(self.ws, "python", 3, "rust_fallback")
        with patch.object(supervisor, "_register", side_effect=OSError()) as register:
            self.assertEqual(supervisor._select_core(self.ws), ("python", None))
            register.assert_not_called()
            with patch.object(supervisor, "__version__", "next"):
                self.pending("uncertain")
                self.assertEqual(supervisor._select_core(self.ws), ("python", None))
                self.assertEqual(supervisor.core_status(self.ws)["reason"], "edits_pending")
                register.assert_not_called()
                with self.ws.connect() as db:
                    db.execute("DELETE FROM operations")
                for _ in range(2):
                    self.assertEqual(supervisor._select_core(self.ws), ("python", None))
                self.assertEqual(register.call_count, 3)
                self.assertEqual(supervisor.core_status(self.ws)["reason"], "rust_fallback")

    def test_disk_full_cannot_launch_an_unrecorded_listener(self):
        supervisor._transition(self.ws, "python", 0)
        path = supervisor._runtime_path(self.ws)
        before = path.read_bytes()
        with patch.object(supervisor, "atomic_write", side_effect=OSError(errno.ENOSPC, "full")), \
                patch.object(supervisor.time, "sleep") as delay, patch.object(supervisor, "_register") as launch:
            for pending in (False, True):
                if pending:
                    self.pending("delivered")
                with self.assertRaises(OSError):
                    supervisor._select_core(self.ws)
                self.assertEqual(delay.call_count, 3)
                delay.reset_mock()
            launch.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(supervisor._select_core(self.ws), ("python", None))
        with self.ws.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM operations").fetchone()[0], "delivered")

    def test_reservation_retries_a_locked_file_before_registering_once(self):
        write = supervisor.atomic_write
        attempts = []

        def locked(path, data):
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError(errno.EACCES, "held")
            write(path, data)

        def register(workspace):
            self.assertEqual(len(attempts), 2)
            self.assertIsNotNone(json.loads(attempts[-1].read_text())["started"])

        with patch.object(supervisor, "atomic_write", side_effect=locked), \
                patch.object(supervisor, "_register", side_effect=register) as launch:
            self.assertEqual(supervisor._select_core(self.ws)[0], "rust")
        launch.assert_called_once()
        self.assertEqual(len(attempts), 2)

    def test_watch_survives_temporarily_unreadable_registration(self):
        cancel = Mock()
        cancel.wait.return_value = cancel.is_set.return_value = False
        with patch.object(installation, "_supervisor_running", side_effect=[True, True, False]), \
                patch.object(supervisor, "_same_registration", side_effect=[PermissionError(), True]):
            self.assertTrue(supervisor._watch_listener(self.ws, time.time(), cancel))
        self.assertEqual(cancel.wait.call_count, 2)

    def test_clock_jump_cannot_hide_a_stop_or_borrow_an_old_stop(self):
        heartbeat = self.ws.state / "supervisor.heartbeat"
        for started, at, expected in ((20, 10, True), (10, 30, False)):
            heartbeat.write_text(json.dumps(dict(core="rust", state="stopped", reason="stop_requested",
                                                 started=started, at=at)))
            self.assertEqual(supervisor._requested_shutdown(self.ws, 20), expected)

    def test_update_never_relaunches_while_a_helper_still_owns_the_writer(self):
        supervisor._transition(self.ws, "rust", 0)
        clock = Mock()
        clock.monotonic.side_effect = [0, 51]
        clock.time.return_value = 0
        with patch.object(installation, "time", clock), patch.object(installation, "_read_record", return_value={}), \
                patch.object(installation, "_record_matches"), patch.object(installation, "preflight", return_value=None), \
                patch.object(installation, "bind_failure", return_value=None), patch.object(supervisor, "request_stop"), \
                patch.object(installation, "bridge_health", side_effect=[{"ok": True}, None]), \
                patch.object(installation, "_start_direct") as start, \
                (self.ws.state / "core-helper.lock").open("a+b") as owner:
            bridge.lock_file(owner, blocking=False)
            self.assertEqual(installation.restart_bridge(self.ws)["status"], "stop_unconfirmed")
            start.assert_not_called()

    def test_update_waits_for_rust_drain_without_extending_the_health_check(self):
        supervisor._transition(self.ws, "rust", 0)
        clock = Mock()
        clock.monotonic.side_effect = [0, 45, 46]
        clock.time.return_value = 0
        with patch.object(installation, "time", clock), patch.object(installation, "_read_record", return_value={}), \
                patch.object(installation, "_record_matches"), patch.object(installation, "preflight", return_value=None), \
                patch.object(installation, "bind_failure", return_value=None), patch.object(supervisor, "request_stop"), \
                patch.object(installation, "_supervisor_running", side_effect=[True, False]), \
                patch.object(installation, "bridge_health", side_effect=[{"ok": True}, None, {"ok": True}]), \
                patch.object(installation, "_start_direct") as start:
            self.assertTrue(installation.restart_bridge(self.ws)["restarted"])
            start.assert_called_once()

    def test_unknown_daemon_stays_up_and_only_the_new_workspace_uses_python(self):
        with patch.object(supervisor, "_control", return_value={"ok": True, "pid": 42}) as control, \
                patch.object(supervisor, "_run_python") as python:
            supervisor.run(self.ws)
            python.assert_called_once()
            self.assertEqual(control.call_count, 1)
            self.assertEqual(supervisor.core_status(self.ws)["reason"], "daemon_outdated")

    def test_default_keeps_existing_launcher(self):
        del self.ws.config["core"]
        with patch.object(supervisor, "_run_python", return_value=True) as run:
            self.assertTrue(supervisor.run(self.ws))
            run.assert_called_once_with(self.ws, stopped=None)
        for bad in (None, False, "auto", "Rust", []):
            with self.assertRaisesRegex(ValueError, "core"):
                config.validate_config(dict(self.ws.config, core=bad))

    def test_error_type_only_and_an_unwritable_log_cannot_block_recovery(self):
        with patch.object(supervisor, "_register", side_effect=ConnectionError("private detail")), \
                patch.object(supervisor, "_run_python") as python:
            supervisor.run(self.ws)
            log = (self.ws.state / "supervisor.log").read_text(encoding="utf-8")
            self.assertEqual(log.count("ConnectionError"), 3)
            self.assertNotIn("private detail", log)
            with patch.object(supervisor.RotatingLog, "write", side_effect=PermissionError()):
                supervisor.run(self.workspace("no-log"))
            self.assertEqual(python.call_count, 2)

    def test_three_failures_fall_back_once_and_report_why(self):
        with patch.object(supervisor, "_register", side_effect=OSError()) as register, \
                patch.object(supervisor, "_run_python", return_value=True) as python:
            self.assertTrue(supervisor.run(self.ws))
            self.assertEqual(register.call_count, 3)
            self.assertEqual(supervisor.core_status(self.ws),
                             dict(requested="rust", core="python", failures=3, reason="rust_fallback"))
            self.assertTrue(supervisor.run(self.ws))
            self.assertEqual(register.call_count, 3)
            self.assertEqual(python.call_count, 2)
            self.ws.config["core"] = "python"
            supervisor.run(self.ws)
            self.assertEqual(supervisor.core_status(self.ws)["failures"], 0)

    @patch.object(supervisor, "_watch_listener", return_value=False)
    def test_startup_failures_reset_after_healthy_shutdown(self, watch):
        with patch.object(supervisor, "_register", side_effect=[OSError(), None, None]) as register:
            supervisor.run(self.ws)
            self.assertEqual(register.call_count, 2)
            (self.ws.state / "supervisor.heartbeat").write_text(json.dumps(
                {"state": "stopped", "core": "rust", "at": time.time()}))
            supervisor.run(self.ws)
            self.assertEqual(supervisor.core_status(self.ws)["failures"], 0)

    def test_occupied_helper_prevents_takeover_after_daemon_exit(self):
        with (self.ws.state / "core-helper.lock").open("a+b") as owner:
            bridge.lock_file(owner, blocking=False)
            with self.assertRaises(BlockingIOError):
                supervisor._transition(self.ws, "rust", 0)
        self.assertEqual(supervisor.core_status(self.ws)["core"], "python")
        supervisor._transition(self.ws, "rust", 0)
        self.assertEqual(supervisor.core_status(self.ws)["core"], "rust")

    @patch.object(supervisor, "_watch_listener", return_value=False)
    def test_rapid_crashes_count_even_if_registration_succeeded(self, watch):
        with patch.object(supervisor, "_register") as register, patch.object(supervisor, "_run_python") as python:
            for _ in range(3):
                supervisor.run(self.ws)
                (self.ws.state / "supervisor.heartbeat").write_text(json.dumps(
                    {"state": "running", "core": "rust", "at": time.time()}))
            supervisor.run(self.ws)
            self.assertEqual(register.call_count, 3)
            python.assert_called_once()
            self.assertEqual(supervisor.core_status(self.ws)["reason"], "rust_fallback")

    def test_watcher_restarts_only_after_unrequested_exit(self):
        heartbeat = self.ws.state / "supervisor.heartbeat"
        reasons = iter(("supervisor_error", "stop_requested"))

        def register(workspace):
            heartbeat.write_text(json.dumps(dict(at=time.time(), core="rust", state="stopped",
                                                  reason=next(reasons))))

        with patch.object(supervisor, "_register", side_effect=register) as launch, \
                patch.object(supervisor, "_run_python") as python:
            self.assertTrue(supervisor.run(self.ws))
        self.assertEqual(launch.call_count, 2)
        python.assert_not_called()

    def test_watcher_counts_crashes_even_before_the_first_heartbeat(self):
        with patch.object(supervisor, "_register", side_effect=[None] * 3) as register, \
                patch.object(supervisor, "_run_python", return_value=True) as python:
            self.assertTrue(supervisor.run(self.ws))
            self.assertEqual(register.call_count, 3)
            self.assertEqual(supervisor.core_status(self.ws)["reason"], "rust_fallback")
            python.assert_called_once_with(self.ws, stopped=None)

    def test_watcher_leaves_a_newer_registration_alone(self):
        def replace(workspace, started, stopped):
            supervisor._record_core(workspace, "rust", 0, started=started + 1)
            return True

        with patch.object(supervisor, "_register") as launch, \
                patch.object(supervisor, "_watch_listener", side_effect=replace):
            self.assertTrue(supervisor.run(self.ws))
            launch.assert_called_once()

    def pending(self, state):
        with self.ws.connect() as db:
            db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                          VALUES('job','main','session','Example.luau','instance','old','new',?,?)""",
                       (state, time.time()))

    def test_return_to_python_removes_only_owned_metrics(self):
        supervisor._transition(self.ws, "rust", 0)
        with self.ws.connect() as db:
            db.executescript((PROJECT / "core/src/metrics.sql").read_text(encoding="utf-8"))
            db.executescript("""
                CREATE TRIGGER core_operations_INSERT AFTER INSERT ON operations
                BEGIN UPDATE core_counts SET revision=revision+1; END;
                CREATE TRIGGER core_sessions_invalidation AFTER UPDATE ON sessions
                BEGIN UPDATE core_counts SET revision=revision+1; END;
                CREATE TRIGGER core_unrelated AFTER INSERT ON operations BEGIN SELECT 1; END;
            """)
        self.pending("uncertain")
        supervisor._transition(self.ws, "python", 3, "rust_fallback")
        with self.ws.connect() as db:
            names = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE name GLOB 'core_*'")}
            self.assertEqual(names, {"core_unrelated"})
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='inventory_versions'").fetchone())
            self.assertEqual(db.execute("SELECT state FROM operations").fetchone()[0], "uncertain")

    def test_possible_write_keeps_python_serving_in_both_directions(self):
        with patch.object(supervisor, "_register") as register, patch.object(supervisor, "_run_python") as python:
            for state in ("queued", "delivered", "uncertain", "applied"):
                for target in ("rust", "python"):
                    with self.subTest(state=state, target=target):
                        if target == "python":
                            supervisor._transition(self.ws, "rust", 0)
                        self.ws.config["core"] = target
                        self.pending(state)
                        with self.ws.connect() as db:
                            original = tuple(db.execute("SELECT * FROM operations").fetchone())
                        python.reset_mock()
                        supervisor.run(self.ws)
                        status = supervisor.core_status(self.ws)
                        self.assertEqual(status["core"], "python")
                        self.assertEqual(status["reason"], "edits_pending" if target == "rust" else None)
                        register.assert_not_called()
                        python.assert_called_once_with(self.ws, stopped=None)
                        with self.ws.connect() as db:
                            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM operations")], [original])
                            db.execute("DELETE FROM operations")

    def test_switch_to_rust_waits_for_instance_writes_in_the_current_inventory(self):
        with self.ws.connect() as db:
            db.execute("""INSERT INTO sessions(place,session,heartbeat,inventory_id)
                          VALUES('main','plugin',?,'current')""", (time.time(),))
            db.execute("""INSERT INTO instance_requests
                (id,place,session,epoch,inventory_id,writes,request_hash,state,expires)
                VALUES('edit','main','plugin',1,'current',1,'hash','queued',?)""", (time.time() + 20,))
        for state, outcome in (("queued", None), ("delivered", None), ("uncertain", None), ("completed", "unknown")):
            with self.subTest(state=state):
                with self.ws.connect() as db:
                    db.execute("UPDATE instance_requests SET state=?,outcome=?", (state, outcome))
                self.assertEqual(supervisor._transition(self.ws, "rust", 0), "python")
                self.assertEqual(supervisor.core_status(self.ws)["reason"], "edits_pending")
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET inventory_id='fresh'")
            db.execute("""INSERT INTO instance_requests
                (id,place,session,epoch,inventory_id,writes,request_hash,state,expires)
                VALUES('read','main','plugin',1,'fresh',0,'hash','queued',?)""", (time.time() + 20,))
        self.assertEqual(supervisor._transition(self.ws, "rust", 0), "rust")
        with self.ws.connect() as db:
            self.assertEqual(db.execute("SELECT outcome FROM instance_requests WHERE id='edit'").fetchone()[0], "unknown")

    def test_switch_to_rust_accepts_an_index_before_instance_requests(self):
        with self.ws.connect() as db:
            db.execute("DROP TABLE instance_requests")
        self.assertEqual(supervisor._transition(self.ws, "rust", 0), "rust")

    def test_concurrent_callers_start_exactly_one_launcher(self):
        barrier = threading.Barrier(2)
        active = threading.Event()

        def launch(workspace):
            time.sleep(0.05)
            active.set()
            return Mock()

        def caller():
            barrier.wait(timeout=30)
            return supervisor.ensure_bridge(self.ws)

        with patch.object(installation, "_start_direct", side_effect=launch) as start, \
                patch.object(installation, "probe_bridge", return_value=({"ok": True}, None)), \
                patch.object(bridge_ports, "bridge_locked", side_effect=lambda ws: active.is_set()), \
                ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(caller) for _ in range(2)]
            self.assertEqual([f.result(timeout=30)["state"] for f in futures], ["online", "online"])
            start.assert_called_once_with(self.ws)

    def test_stop_and_unverified_owner_are_not_overridden(self):
        marker = self.ws.state / "supervisor.stop"
        marker.write_text(self.ws.config["installation_id"])
        with patch.object(installation, "_start_direct") as start:
            for locked, running in ((True, False), (False, True), (True, True)):
                with patch.object(bridge_ports, "bridge_locked", return_value=locked), \
                        patch.object(installation, "_supervisor_running", return_value=running):
                    self.assertEqual(supervisor.ensure_bridge(self.ws)["reason"], "stopping")
            marker.unlink()
            with patch.object(bridge_ports, "bridge_locked", return_value=True), \
                    patch.object(installation, "probe_bridge", return_value=(None, "owner_changed")):
                self.assertEqual(supervisor.ensure_bridge(self.ws)["state"], "blocked")
            start.assert_not_called()

    def test_stop_while_offline_does_not_disable_the_next_call(self):
        marker = self.ws.state / "supervisor.stop"
        for core in ("python", "rust"):
            self.ws.config["core"] = core
            supervisor.request_stop(marker, self.ws.config["installation_id"])

            def launch(workspace):
                self.assertTrue(marker.exists())
                marker.unlink()  # run consumes it under the stop guard
                return Mock()

            with patch.object(config, "read_config", return_value=self.ws.config), \
                    patch.object(installation, "_start_direct", side_effect=launch) as start, \
                    patch.object(bridge_ports, "bridge_locked", side_effect=[False, True]), \
                    patch.object(installation, "probe_bridge", return_value=({"ok": True}, None)):
                self.assertTrue(supervisor.ensure_bridge(self.ws)["ok"])
                start.assert_called_once_with(self.ws)


class ResourceBudget(Fixture):
    def test_five_default_plays_can_start_together_with_zero_budget_wait(self):
        start = threading.Barrier(5)
        reserved = threading.Barrier(5)

        def play():
            start.wait(timeout=30)
            with supervisor.play_slot(timeout=0):
                reserved.wait(timeout=30)

        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(play) for _ in range(5)]
            for future in futures:
                future.result(timeout=10)

    def test_each_dimension_and_slot_count_are_enforced_across_callers(self):
        with supervisor.play_slot(gpu=5):
            with self.assertRaises(TimeoutError), supervisor.play_slot():
                self.fail("GPU budget exceeded")
            with supervisor.play_slot(gpu=0):
                pass
        for cost in ({"memory_mb": 20480}, {"cpu": 10}):
            with supervisor.play_slot(**cost), self.assertRaises(TimeoutError), supervisor.play_slot():
                self.fail("Resource budget exceeded")
        with ExitStack() as slots:
            for _ in range(5):
                slots.enter_context(supervisor.play_slot(100, 1, 0))
            with self.assertRaises(TimeoutError), supervisor.play_slot(100, 1, 0):
                self.fail("Slot count exceeded")
        with supervisor.play_slot(16384, 6, 2) as lease:
            self.assertEqual(lease, {"memory_mb": 16384, "cpu": 6, "gpu": 2})

    def test_exception_releases_and_unlocked_stale_record_is_ignored(self):
        with self.assertRaises(RuntimeError), supervisor.play_slot(16384, 6, 2):
            raise RuntimeError("child exited")
        with supervisor.play_slot(16384, 6, 2):
            pass
        for bad in ({"memory_mb": 0}, {"cpu": True}, {"gpu": -1}):
            with self.assertRaises(ValueError), supervisor.play_slot(**bad):
                self.fail("Invalid cost accepted")

    def test_closed_proxy_does_not_affect_the_other_client(self):
        with patch.object(supervisor, "_ensure_daemon"), patch.object(supervisor, "_control") as call:
            call.side_effect = [{"ok": True, "generation": "shared"}, {"ok": True, "generation": "shared"},
                                {"ok": True, "result": {"tools": []}}]
            with supervisor.studio_proxy(self.ws) as a, supervisor.studio_proxy(self.ws) as b:
                a.close()
                self.assertEqual(b.request("tools/list", {}), {"tools": []})
                self.assertEqual(call.call_args.args[0]["generation"], "shared")

    def test_lost_broker_does_not_retry_a_mutation(self):
        with patch.object(supervisor, "_ensure_daemon"), patch.object(supervisor, "_control") as call:
            call.side_effect = [{"ok": True, "generation": "old"}, ConnectionError()]
            with supervisor.studio_proxy(self.ws) as client:
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    client.call_tool("save_place", {"studio_id": "test"})
                self.assertTrue(client.closed)
            self.assertEqual(call.call_count, 2)


class OutdatedDaemon(unittest.TestCase):
    """The daemon of a replaced package, seen by the first listener of the new one."""

    def alive(self, *replies):
        self.clock = Mock(monotonic=Mock(side_effect=lambda: self.clock.sleep.call_count * 0.05))
        with patch.object(supervisor, "_control", side_effect=replies) as self.control, \
                patch.object(supervisor, "time", self.clock), patch.object(supervisor, "_private_dir", return_value=Path()), \
                patch.object(supervisor, "_election") as self.election:
            return supervisor._daemon_alive(20, replace=True)

    def ping(self, listeners):
        return {"ok": True, "pid": 7, "package": "old", "fingerprint": "old", "listeners": listeners}

    def test_a_listener_that_is_just_leaving_does_not_keep_it(self):
        self.assertFalse(self.alive(self.ping(1), self.ping(0), {"ok": False}, self.ping(0), {"ok": True}))
        self.election.assert_called_once()
        self.assertEqual(self.control.call_args.args[0], {"action": "retire", "pid": 7})

    def test_one_that_stays_keeps_it_after_a_second(self):
        with self.assertRaises(supervisor._DaemonOutdated):
            self.alive(*[self.ping(1)] * 30)
        self.assertEqual(self.clock.sleep.call_count, 20)
        self.election.assert_not_called()


@unittest.skipUnless(CORE, "Build sw_core or set SW_CORE_TEST_BINARY")
class Daemon(Fixture):
    def test_recovery_drains_only_the_requested_registration(self):
        other = self.workspace("other")
        self.register(other)
        self.listeners.append(self.ws)
        selected, started = supervisor._select_core(self.ws)
        self.assertEqual(selected, "rust")
        marker = self.ws.state / "core-recover.json"
        supervisor._request_recovery(self.ws, started - 1)
        self.assertFalse(marker.exists())
        self.assertEqual(self.http(self.ws, "/health?status=0")[0], 200)
        supervisor._request_recovery(self.ws, started)
        deadline = time.monotonic() + 9
        while installation._supervisor_running(self.ws) and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertFalse(installation._supervisor_running(self.ws))
        self.assertFalse(bridge_ports.bridge_locked(self.ws))
        self.assertEqual(supervisor._listener_heartbeat(self.ws, started)["reason"], "unresponsive")
        self.assertEqual(supervisor._select_core(self.ws), ("python", None))
        self.assertEqual(self.http(other)[0], 200)
        self.start.assert_called_once()

    def test_failed_reservation_cannot_be_claimed_by_a_late_registration(self):
        started = time.time()
        supervisor._transition(self.ws, "rust", 1, "rust_start_failed", started=started)
        with self.assertRaises(supervisor.StartupError):
            supervisor._register(self.ws)
        self.assertFalse(bridge_ports.bridge_locked(self.ws))

    def test_orphaned_helper_releases_a_stuck_close_after_daemon_loss(self):
        self.register(self.ws)
        self.assertEqual(self.http(self.ws)[0], 200)
        self.assertTrue(supervisor.helper_busy(self.ws))
        (self.package / "short-drain").touch()
        (self.ws.state / "slow-close").touch()
        child = self.children[0]
        child.kill()
        child.wait(timeout=5)
        child.stdin.close()
        self.children.remove(child)
        deadline = time.monotonic() + 4
        while supervisor.helper_busy(self.ws) and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertFalse(supervisor.helper_busy(self.ws))
        self.assertFalse((self.ws.state / "finished-close").exists())
        # The lock is free a moment before the process ends, and Windows keeps the folder that it runs in until then.
        deadline = time.monotonic() + 30
        while self.package.exists() and time.monotonic() < deadline:
            shutil.rmtree(self.package, ignore_errors=True)
            time.sleep(0.025)
        self.assertFalse(self.package.exists(), "the orphaned helper never ended")

    def test_repeated_helper_crashes_fall_back_only_for_the_affected_workspace(self):
        other = self.workspace("other")
        self.register(other)
        self.listeners.append(self.ws)
        selected, started = supervisor._select_core(self.ws)
        self.assertEqual(selected, "rust")
        (self.ws.state / "crash-on-status").touch()
        for _ in range(3):
            try:
                self.assertEqual(self.http(self.ws)[0], 503)
            except (ConnectionError, IncompleteRead):
                pass
        deadline = time.monotonic() + 5
        while installation._supervisor_running(self.ws) and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertFalse(installation._supervisor_running(self.ws))
        self.assertEqual(supervisor._listener_heartbeat(self.ws, started)["reason"], "helper_failed")
        self.assertFalse(supervisor._requested_shutdown(self.ws, started))
        self.assertEqual(supervisor._select_core(self.ws, lost=started), ("python", None))
        self.assertEqual(supervisor.core_status(self.ws)["reason"], "rust_fallback")
        self.assertEqual(self.http(other)[0], 200)
        self.assertEqual(self.start.call_count, 1)

    def test_lost_registration_ack_keeps_its_watch_and_rejects_a_stale_attempt(self):
        self.listeners.append(self.ws)
        control = supervisor._control
        packets = []

        def drop_ack(request, deadline):
            result = control(request, deadline)
            if request["action"] == "register":
                self.assertTrue(result["ok"])
                packets.append(request)
                raise TimeoutError
            return result

        with patch.object(supervisor, "_control", side_effect=drop_ack):
            selected, started = supervisor._select_core(self.ws)
        self.assertEqual(selected, "rust")
        self.assertEqual(len(packets), 1)
        self.assertTrue(supervisor._same_registration(self.ws, started))
        self.assertEqual(supervisor._listener_heartbeat(self.ws, started)["state"], "running")
        self.assertEqual(self.http(self.ws)[0], 200)
        self.stop(self.ws)
        self.assertTrue(supervisor._watch_listener(self.ws, started, threading.Event()))
        self.assertTrue(supervisor._requested_shutdown(self.ws, started))
        supervisor._transition(self.ws, "rust", 0, started=started + 1)
        self.assertFalse(control(packets[0], time.monotonic() + 4)["ok"])
        self.assertFalse(bridge_ports.bridge_locked(self.ws))

    def test_implicit_default_needs_a_supervisor_reservation(self):
        self.listeners.append(self.ws)
        del self.ws.config["core"]
        (self.ws.root / "studio-workflow.json").write_text(json.dumps(self.ws.config), encoding="utf-8")
        with self.assertRaises(supervisor.StartupError):
            supervisor._register(self.ws)
        with patch.object(supervisor, "DEFAULT_CORE", "rust"):
            self.assertEqual(supervisor._select_core(self.ws)[0], "rust")
        self.assertEqual(self.http(self.ws)[1]["core"], "rust")

    def test_removing_explicit_rust_during_registration_invalidates_the_attempt(self):
        self.listeners.append(self.ws)
        supervisor._transition(self.ws, "rust", 0, started=time.time())
        saved = dict(self.ws.config)
        del saved["core"]
        (self.ws.root / "studio-workflow.json").write_text(json.dumps(saved), encoding="utf-8")
        with self.assertRaises(supervisor.StartupError):
            supervisor._register(self.ws)
        self.assertFalse(bridge_ports.bridge_locked(self.ws))

    def setUp(self):
        super().setUp()
        self.package = self.temp / "instrumented"
        self.package.mkdir()
        instrument_package(self.package)
        self.enterContext(patch.object(supervisor, "_package_root", return_value=self.package))
        self.children = []

        def start(folder):
            child = subprocess.Popen([CORE, "daemon", "--root", str(folder), "--python", sys.executable,
                                      "--package", str(self.package), "--no-recovery", "--stop-on-eof"],
                                     cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
            self.children.append(child)
            return child

        self.start = self.enterContext(patch.object(supervisor, "_spawn_daemon", side_effect=start))
        self.addCleanup(self.shutdown)
        self.listeners = []

    def shutdown(self):
        try:
            for ws in self.listeners:
                if installation._supervisor_running(ws):
                    self.stop(ws)
        finally:
            for child in self.children:
                child.stdin.close()
                try:
                    self.assertEqual(child.wait(timeout=8), 0)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()

    def stop(self, ws, timeout=30):
        supervisor.request_stop(ws.state / "supervisor.stop", ws.config["installation_id"])
        end = time.monotonic() + timeout
        while installation._supervisor_running(ws) and time.monotonic() < end:
            time.sleep(0.025)
        self.assertFalse(bridge_ports.bridge_locked(ws))

    def http(self, ws, path="/health", payload=None, key=None):
        client = HTTPConnection("127.0.0.1", ws.config["port"], timeout=8)
        try:
            client.request("GET" if payload is None else "POST", path,
                           json.dumps(payload) if payload is not None else None,
                           {"X-Studio-Workflow-Key": key or ws.key})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def register(self, ws):
        self.listeners.append(ws)
        supervisor._register(ws)
        self.assertTrue(bridge_ports.bridge_locked(ws))
        return json.loads((ws.state / "supervisor.heartbeat").read_text())["pid"]

    def test_daemon_loss_then_startup_failures_preserve_receipt_and_queue(self):
        ws = self.ws
        self.listeners.append(ws)
        register = supervisor._register
        request = dict(place_id=1, session="observer", mode="Edit", epoch=1, protocol_version=3)
        delivery = dict(request, request_id="once")
        jobs = []
        receipt = {}

        def post(path, payload):
            for _ in range(10):
                status, reply = self.http(ws, path, payload)
                self.assertEqual(status, 200)
                if not reply.get("retry"):
                    return reply
                time.sleep(0.2)
            self.fail("Bridge remained busy")

        def start_then_crash(workspace):
            if jobs:
                raise ConnectionError("simulated startup failure")
            register(workspace)
            records = [dict(path=f"ReplicatedStorage/{name}.luau", source="return 1",
                            instance_path=f"ReplicatedStorage.{name}", metadata=dict(instance_id=name),
                            sync_status="Bridge") for name in ("First", "Second")]
            snapshot = dict(request, snapshot_id="inventory")
            post("/snapshot/start", dict(snapshot, request_id="start", count=2))
            post("/snapshot/batch", dict(snapshot, request_id="batch", scripts=records))
            post("/snapshot/finish", dict(snapshot, request_id="finish"))
            for item in records:
                save(ws.work_file("main", item["path"]), "return 2")
                jobs.append(ws.queue_apply("main", item["path"])["id"])
            receipt.update(post("/heartbeat", delivery))
            self.assertEqual([job["id"] for job in receipt["operations"]], jobs[:1])
            child = self.children[0]
            child.kill()
            child.wait(timeout=5)
            child.stdin.close()
            self.children.remove(child)

        def recover(workspace, *, stopped):
            self.assertEqual(supervisor.core_status(workspace)["reason"], "rust_fallback")
            self.assertEqual(workspace.receive("/heartbeat", delivery), receipt)
            next_reply = workspace.receive("/heartbeat", dict(delivery, request_id="next"))
            self.assertEqual([job["id"] for job in next_reply["operations"]], jobs[1:])
            self.assertEqual(workspace.receive("/heartbeat", dict(delivery, request_id="empty"))["operations"], [])
            return True

        cancel = threading.Event()
        timeout = threading.Timer(120, cancel.set)
        timeout.start()
        try:
            with patch.object(supervisor, "_register", side_effect=start_then_crash) as launch, \
                    patch.object(supervisor, "_run_python", side_effect=recover) as fallback:
                self.assertTrue(supervisor.run(ws, stopped=cancel))
                self.assertEqual(launch.call_count, 3)
                fallback.assert_called_once()
        finally:
            timeout.cancel()

    def test_requested_stop_and_daemon_shutdown_are_distinguishable(self):
        second = self.workspace("second")
        self.register(self.ws)
        self.register(second)
        self.stop(self.ws)
        self.children[0].stdin.close()
        self.assertEqual(self.children[0].wait(timeout=10), 0)
        for workspace, reason in ((self.ws, "stop_requested"), (second, "shutdown")):
            status = json.loads((workspace.state / "supervisor.heartbeat").read_text())
            self.assertEqual((status["core"], status["state"], status["reason"]), ("rust", "stopped", reason))

    def test_two_workspaces_share_daemon_and_survive_a_listener_failure(self):
        first = self.register(self.ws)
        second = self.workspace("second")
        self.assertEqual(first, self.register(second))
        self.assertEqual(self.start.call_count, 1)
        self.assertEqual(self.http(second, key=self.ws.key)[0], 401)
        self.assertEqual(self.http(second)[1]["core"], "rust")
        self.assertIn("instances", self.http(second, "/health?status=0")[1]["routes"])
        collision = self.workspace("collision")
        collision.config["port"] = self.ws.config["port"]
        (collision.root / "studio-workflow.json").write_text(json.dumps(collision.config), encoding="utf-8")
        with self.assertRaises(supervisor.StartupError):
            supervisor._register(collision)
        self.assertFalse(bridge_ports.bridge_locked(collision))
        self.assertEqual(self.http(self.ws)[0], 200)
        self.stop(self.ws)
        self.assertEqual(self.http(second)[0], 200)
        self.assertEqual(first, self.register(self.ws))
        self.assertEqual(self.start.call_count, 1)

    def test_slow_close_keeps_the_shared_helper_serving_another_game(self):
        second = self.workspace("second")
        for ws in (self.ws, second):
            self.register(ws)
            self.assertEqual(self.http(ws)[0], 200)
        (self.ws.state / "slow-close").touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            stopped = pool.submit(self.stop, self.ws, timeout=60)
            closing = self.ws.state / "closing"
            deadline = time.monotonic() + 30
            while not closing.exists() and time.monotonic() < deadline:
                time.sleep(0.025)
            self.assertTrue(closing.exists())
            self.assertEqual(self.http(second)[0], 200)
            self.assertFalse(stopped.done())
            stopped.result(timeout=60)
        self.assertTrue((self.ws.state / "finished-close").exists())
        self.assertEqual(self.http(second)[0], 200)
        self.assertEqual(self.start.call_count, 1)

    def test_update_retires_only_an_idle_daemon_and_checks_again_at_registration(self):
        self.register(self.ws)
        other = self.workspace("later")
        with patch("studioworkflow.code_identity", return_value={"fingerprint": "different"}):
            with self.assertRaises(supervisor._DaemonOutdated):
                supervisor._register(other)
            with patch.object(supervisor, "_ensure_daemon"), self.assertRaises(supervisor._DaemonOutdated):
                supervisor._register(other)
        self.assertFalse(bridge_ports.bridge_locked(other))
        self.assertEqual(self.http(self.ws)[0], 200)
        self.stop(self.ws)
        self.package = self.temp / "updated"
        self.package.mkdir()
        instrument_package(self.package)
        supervisor._package_root.return_value = self.package
        self.register(other)
        self.assertEqual(self.children[0].wait(timeout=8), 0)
        self.assertEqual(self.start.call_count, 2)

    def test_changed_package_releases_only_the_stale_listener_for_python(self):
        self.register(self.ws)
        self.assertEqual(self.http(self.ws)[0], 200)
        other = self.workspace("other")
        self.listeners.append(other)
        selected, started = supervisor._select_core(other)
        self.assertEqual(selected, "rust")
        (self.package / "updated").touch()
        try:
            code, _ = self.http(other)
        except (ConnectionError, IncompleteRead):
            pass  # The listener can close before its response reaches the socket.
        else:
            self.assertEqual(code, 503)
        deadline = time.monotonic() + 5
        while installation._supervisor_running(other) and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertFalse(bridge_ports.bridge_locked(other))
        heartbeat = json.loads((other.state / "supervisor.heartbeat").read_text())
        self.assertEqual((heartbeat["state"], heartbeat["reason"]), ("stopped", "supervisor_error"))
        self.assertFalse(supervisor._requested_shutdown(other, started))
        self.assertEqual(supervisor._select_core(other, lost=started), ("python", None))
        self.assertEqual(supervisor.core_status(other)["reason"], "daemon_outdated")
        self.assertEqual(self.http(self.ws)[0], 200)
        self.assertEqual(self.start.call_count, 1)

    def test_lazy_helper_rejects_a_changed_place_binding(self):
        self.register(self.ws)
        path = self.ws.root / "studio-workflow.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["places"]["main"]["place_id"] = 2
        path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(self.http(self.ws, "/health?status=0")[0], 200)
        self.assertEqual(self.http(self.ws)[0], 409)
        with self.ws.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)

    def test_shared_studio_requires_a_target_and_fences_stale_clients(self):
        self.enterContext(patch("studioworkflow.studio.studio_mcp_command", return_value=None))
        other = self.workspace("other")
        self.register(self.ws)
        self.register(other)
        with supervisor.studio_proxy(self.ws) as first, supervisor.studio_proxy(other) as second:
            self.assertEqual(first._generation, second._generation)
            self.assertEqual(first.call_tool("read", {"studio_id": "one"}), {"studio_id": "one"})
            self.assertEqual(second.call_tool("read", {"studio_id": "two"}), {"studio_id": "two"})
            with supervisor.studio_proxy(self.ws) as bad:
                with self.assertRaises(RuntimeError):
                    bad.call_tool("read", {})
            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                first.call_tool("disconnect", {"studio_id": "one"})
            with supervisor.studio_proxy(self.ws) as replacement:
                self.assertNotEqual(second._generation, replacement._generation)
                with self.assertRaisesRegex(RuntimeError, "session changed"):
                    second.request("tools/list", {})
                self.assertEqual(replacement.request("tools/list", {}), {"tools": []})

    def test_delayed_registration_cannot_steal_a_python_workspace(self):
        supervisor._transition(self.ws, "python", 3, "rust_fallback")
        with self.assertRaises(supervisor.StartupError):
            supervisor._register(self.ws)
        self.assertFalse(bridge_ports.bridge_locked(self.ws))
        self.assertEqual(supervisor.core_status(self.ws)["core"], "python")

    def test_helper_exit_keeps_both_listeners_and_new_requests_can_start_a_helper(self):
        other = self.workspace("other")
        self.register(self.ws)
        self.register(other)
        self.assertEqual(self.http(other)[0], 200)
        (self.ws.state / "crash").touch()
        payload = {"place_id": 1, "session": "plugin", "epoch": 1, "mode": "Edit", "protocol_version": 3,
                   "request_id": "first", "count": 0, "snapshot_id": "inventory"}
        self.assertEqual(self.http(self.ws, "/snapshot/start", payload)[0], 503)
        self.assertEqual(self.http(other, "/health?status=0")[0], 200)
        self.assertEqual(self.http(other)[0], 200)
        self.assertEqual(self.http(self.ws)[0], 200)
        self.assertEqual(self.start.call_count, 1)
