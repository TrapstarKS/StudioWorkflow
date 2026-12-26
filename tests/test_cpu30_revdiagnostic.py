from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from studioworkflow import diagnostics, installation, mcp_health, studio


class DiagnosticReads(unittest.TestCase):
    def test_doctor_keeps_the_index_check_and_only_needs_local_launch_hints_without_bridge_status(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / diagnostics.CONFIG_NAME).write_text(json.dumps({
            "version": 1, "installation_id": "0123456789abcdef", "port": 30800, "places": {"main": {"place_id": 7}},
        }), encoding="utf-8")
        diagnostics.Workspace(root).close()
        places = {"main": {"state": "offline", "plugin_no_contact_seconds": 13}}
        health = {"ok": True, "code": {"fingerprint": mcp_health.LOADED}, "status": places}
        self.enterContext(patch.object(diagnostics.linux, "vulkan_problem", return_value=None))
        self.enterContext(patch.object(diagnostics.linux, "text_problem", return_value=None))
        self.enterContext(patch.object(diagnostics, "_check_reader"))
        self.enterContext(patch.object(installation, "plugin_state", return_value={"installed": False, "current": False}))
        probe = self.enterContext(patch.object(diagnostics, "probe_health", return_value=(health, 1, None)))
        listed = self.enterContext(patch.object(studio, "launch_ages", return_value={"7": 9}))
        self.assertEqual(diagnostics.doctor(root)["places"], places)
        with patch.object(diagnostics.Workspace, "_status", side_effect=diagnostics.sqlite3.OperationalError("busy")):
            report = diagnostics.doctor(root)
        self.assertEqual(report["places"], places)
        self.assertFalse(next(row for row in report["checks"] if row["name"] == "index")["ok"])
        listed.assert_not_called()
        for reply in (({**health, "status": None}, 2, None), (None, None, "not_running")):
            probe.return_value = reply
            self.assertEqual(diagnostics.doctor(root)["places"]["main"]["plugin_no_contact_seconds"], 9)
        self.assertEqual(listed.call_count, 2)

    def test_only_a_newer_bridge_with_a_python_path_supersedes_the_setup_record(self):
        code = {"version": "99.0.0"}
        with patch.object(installation, "other_copy", return_value=("98.0.0", "python")) as other:
            warning, = mcp_health.release_warnings(None, {"code": {**code, "python": "python"}})
            self.assertIn("sync bridge runs 99.0.0", warning)
            other.assert_not_called()
            warning, = mcp_health.release_warnings(None, {"code": code})
            self.assertIn("game is set up with 98.0.0", warning)
            other.assert_called_once()

    def test_session_queries_are_bounded_and_keep_requested_order_and_privacy(self):
        game = SimpleNamespace(state=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
        connect = sqlite3.connect
        with closing(connect(game.state / "index.sqlite3")) as db, db:
            db.execute("CREATE TABLE sessions(place TEXT PRIMARY KEY, session TEXT, complete INTEGER, heartbeat REAL)")
            db.executemany("INSERT INTO sessions VALUES(?,?,?,?)", [
                ("alpha", "plugin-a", 0, 0), ("zulu", "plugin-z", 1, 10), ("team", "tc-main", 1, 10),
                ("other", None, 0, 0), ("last", "plugin-l", 1, 20)])
        statements = []

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        places = ["zulu", "team", "alpha", *(f"missing{i}" for i in range(497)), "last"]
        with patch.object(sqlite3, "connect", side_effect=traced), patch.object(mcp_health.time, "time", return_value=15):
            sessions = mcp_health.plugin_sessions(game, places)
        self.assertEqual(sum(query.startswith("SELECT") for query in statements), 2)
        self.assertEqual(list(sessions), ["zulu", "alpha", "last"])
        self.assertEqual(sessions["zulu"], {"session": hashlib.sha256(b"plugin-z").hexdigest()[:12],
                                            "complete": True, "heartbeat_age_seconds": 5})
        self.assertIsNone(sessions["alpha"]["heartbeat_age_seconds"])
        self.assertEqual(sessions["last"]["heartbeat_age_seconds"], 0)
        self.assertEqual(mcp_health.plugin_sessions(game, ["zulu", "other"]), {})
