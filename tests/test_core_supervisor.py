"""No installed services, real user state, Studio or task scheduler."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from studioworkflow import bridge, bridge_ports, config, installation, supervisor
from test_core_protocol import CORE, PROJECT, instrument_package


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
    def test_default_keeps_existing_launcher(self):
        del self.ws.config["core"]
        with patch.object(supervisor, "_run_python", return_value=True) as run:
            self.assertTrue(supervisor.run(self.ws))
            run.assert_called_once_with(self.ws, stopped=None)
        for bad in (None, False, "auto", "Rust", []):
            with self.assertRaisesRegex(ValueError, "core"):
                config.validate_config(dict(self.ws.config, core=bad))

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

    def test_startup_failures_reset_after_healthy_shutdown(self):
        with patch.object(supervisor, "_register", side_effect=[OSError(), None, None]) as register:
            supervisor.run(self.ws)
            self.assertEqual(register.call_count, 2)
            (self.ws.state / "supervisor.heartbeat").write_text(json.dumps(
                {"state": "stopped", "core": "rust", "at": time.time()}))
            supervisor.run(self.ws)
            self.assertEqual(supervisor.core_status(self.ws)["failures"], 0)

    def test_rapid_crashes_count_even_if_registration_succeeded(self):
        with patch.object(supervisor, "_register") as register, patch.object(supervisor, "_run_python") as python:
            for _ in range(3):
                supervisor.run(self.ws)
                (self.ws.state / "supervisor.heartbeat").write_text(json.dumps(
                    {"state": "running", "core": "rust", "at": time.time()}))
            supervisor.run(self.ws)
            self.assertEqual(register.call_count, 3)
            python.assert_called_once()
            self.assertEqual(supervisor.core_status(self.ws)["reason"], "rust_fallback")

    def pending(self, state):
        with self.ws.connect() as db:
            db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                          VALUES('job','main','session','Example.luau','instance','old','new',?,?)""",
                       (state, time.time()))

    def test_possible_write_blocks_both_transitions(self):
        with patch.object(supervisor, "_register") as register, patch.object(supervisor, "_run_python") as python:
            for state in ("queued", "delivered", "uncertain", "applied"):
                with self.subTest(state=state):
                    self.pending(state)
                    with self.assertRaises(supervisor.StartupError):
                        supervisor.run(self.ws)
                    self.assertEqual(supervisor.core_status(self.ws)["reason"], "edits_pending")
                    register.assert_not_called()
                    with self.ws.connect() as db:
                        self.assertEqual(db.execute("SELECT state FROM operations").fetchone()[0], state)
                        db.execute("DELETE FROM operations")
            supervisor.run(self.ws)
            self.pending("uncertain")
            self.ws.config["core"] = "python"
            with self.assertRaises(supervisor.StartupError):
                supervisor.run(self.ws)
            self.assertEqual(supervisor.core_status(self.ws)["core"], "rust")
            python.assert_not_called()

    def test_concurrent_callers_start_exactly_one_launcher(self):
        barrier = threading.Barrier(2)
        active = threading.Event()

        def launch(workspace):
            time.sleep(0.05)
            active.set()
            return Mock()

        def caller():
            barrier.wait(timeout=2)
            return supervisor.ensure_bridge(self.ws)

        with patch.object(installation, "_start_direct", side_effect=launch) as start, \
                patch.object(installation, "probe_bridge", return_value=({"ok": True}, None)), \
                patch.object(bridge_ports, "bridge_locked", side_effect=lambda ws: active.is_set()), \
                ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(caller) for _ in range(2)]
            self.assertEqual([f.result(timeout=5)["state"] for f in futures], ["online", "online"])
            start.assert_called_once_with(self.ws)

    def test_stop_and_unverified_owner_are_not_overridden(self):
        marker = self.ws.state / "supervisor.stop"
        marker.write_text(self.ws.config["installation_id"])
        with patch.object(installation, "_start_direct") as start:
            self.assertEqual(supervisor.ensure_bridge(self.ws)["reason"], "stopping")
            marker.unlink()
            with patch.object(bridge_ports, "bridge_locked", return_value=True), \
                    patch.object(installation, "probe_bridge", return_value=(None, "owner_changed")):
                self.assertEqual(supervisor.ensure_bridge(self.ws)["state"], "blocked")
            start.assert_not_called()

