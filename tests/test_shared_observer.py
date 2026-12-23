"""Shared observer: process identity beyond the PID, leases, sync waits and stale binaries."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studioworkflow import mcp


class FakeGame:
    def __init__(self, root):
        self.root = Path(root)
        self.state = self.root / ".studio-workflow"
        self.state.mkdir(exist_ok=True)
        self.config = {"places": {"lobby": {"place_id": 1}}, "port": 1}
        self.bridge_up = True

    place = mcp.Game.place
    place_id = mcp.Game.place_id
    observer_status = mcp.Game.observer_status

    def bridge_alive(self):
        return self.bridge_up


def own_record(**changes):
    _, created = mcp.process_identity(os.getpid())
    return {"pid": os.getpid(), "started": (created or time.time()) + 1, **changes}


class ProcessIdentityTests(unittest.TestCase):
    def test_a_running_pid_must_also_match_the_recorded_start_and_executable(self):
        self.assertTrue(mcp.process_matches(own_record()))
        self.assertTrue(mcp.process_matches({"pid": os.getpid()}))  # old state files have only the PID
        self.assertFalse(mcp.process_matches({"pid": 2**31 - 7}))
        name, created = mcp.process_identity(os.getpid())
        if created is not None:
            # Started long after the record, so the PID was reused.
            self.assertFalse(mcp.process_matches(own_record(started=created - 3600)))
        if name is not None:
            self.assertTrue(mcp.process_matches(own_record(exe=name.upper())))
            self.assertFalse(mcp.process_matches(own_record(exe="studioworkflow-tc.exe")))

    def test_observer_status_reports_a_reused_pid_as_exited(self):
        name, created = mcp.process_identity(os.getpid())
        if name is None:
            self.skipTest("process names are not readable here")
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            path = game.state / "tc-lobby.json"
            path.write_text(json.dumps({"state": "live", **own_record(exe=name)}), encoding="utf-8")
            self.assertEqual(game.observer_status("lobby")["state"], "live")
            path.write_text(json.dumps({"state": "live", **own_record(exe="studioworkflow-tc.exe")}), encoding="utf-8")
            self.assertEqual(game.observer_status("lobby")["state"], "exited")


class SharedObserverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.game = FakeGame(directory.name)
        self.status_file = self.game.state / "tc-lobby.json"
        self.stop_file = self.game.state / "tc-lobby.stop"

    def other_session(self):
        """A real live process stands in for another MCP server holding a lease."""
        child = subprocess.Popen([sys.executable, "-c", "import time; print(flush=True); time.sleep(60)"],
                                 stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()  # On a Mac python3 replaces itself with Python.app, and the name of the process changes.
        name, created = mcp.process_identity(child.pid) or (None, None)
        record = {"pid": child.pid, "started": created or time.time(), "exe": name}
        directory = mcp.lease_directory(self.game, "lobby")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{child.pid}.json").write_text(json.dumps(record), encoding="utf-8")
        return child

    def test_connect_to_a_running_observer_joins_it_as_another_user(self):
        self.status_file.write_text(json.dumps({"state": "live", **own_record()}), encoding="utf-8")
        result = mcp.tool_connect(self.game, {"place": "lobby"})
        self.assertTrue(result["already_running"])
        self.assertEqual(result["users"], 1)
        self.other_session()
        self.assertEqual(mcp.tool_connect(self.game, {"place": "lobby"})["users"], 2)

    def test_disconnect_keeps_the_observer_while_another_session_uses_it(self):
        self.status_file.write_text(json.dumps({"state": "live", **own_record()}), encoding="utf-8")
        mcp.hold_lease(self.game, "lobby")
        self.other_session()
        result = mcp.tool_disconnect(self.game, {"place": "lobby"})
        self.assertEqual((result["stopped"], result["shared"], result["users"]), (False, True, 1))
        self.assertFalse(self.stop_file.exists())
        self.assertFalse((mcp.lease_directory(self.game, "lobby") / f"{os.getpid()}.json").exists())

    def test_disconnect_stops_when_the_other_sessions_have_exited_or_with_force(self):
        exited = {"state": "live", "pid": 2**31 - 7}  # already gone, so the stop wait ends at once
        child = self.other_session()
        child.kill()
        child.wait()
        self.status_file.write_text(json.dumps(exited), encoding="utf-8")
        # Live until the stop file appears; the only other lease belongs to an exited server.
        with mock.patch.object(mcp, "process_matches", side_effect=lambda record: record.get("pid") == 2**31 - 7
                               and not self.stop_file.exists()):
            result = mcp.tool_disconnect(self.game, {"place": "lobby"})
        self.assertTrue(result["stopped"])
        self.assertTrue(self.stop_file.exists())
        self.assertEqual(list(mcp.lease_directory(self.game, "lobby").glob("*.json")), [])

        self.stop_file.unlink()
        self.status_file.write_text(json.dumps({"state": "live", **own_record()}), encoding="utf-8")
        self.other_session()
        # force stops it even though another session still holds a lease.
        with mock.patch.object(mcp, "pause"), mock.patch.object(mcp, "live_leases", return_value=[{"pid": 1}]), \
                mock.patch.object(mcp, "process_matches", side_effect=[True, True, False, False]):
            result = mcp.tool_disconnect(self.game, {"place": "lobby", "force": True})
        self.assertTrue(result["stopped"])
        self.assertTrue(self.stop_file.exists())

    def test_studio_open_never_stops_a_shared_observer(self):
        with (mock.patch.object(mcp, "tool_disconnect", side_effect=AssertionError),
              mock.patch.object(mcp, "live_leases", return_value=[{"pid": 42}]),
              mock.patch.object(FakeGame, "ensure_bridge", create=True, side_effect=AssertionError),
              mock.patch.object(FakeGame, "cli", create=True, side_effect=AssertionError)):
            for state in ("live", "stopped", "not-started"):
                with (self.subTest(state=state), mock.patch.object(self.game, "observer_status", return_value={"state": state}),
                      self.assertRaises(mcp.ToolError)):
                    mcp.tool_studio(self.game, {"place": "lobby", "action": "open"})
        self.assertFalse(self.stop_file.exists())


class Stub:
    """game.cli with one pending file, its history and its operation."""

    def __init__(self, *, state="ready", local_hash="new", requested="new", operation_state="applied"):
        self.state, self.local_hash, self.requested, self.operation_state = state, local_hash, requested, operation_state

    def __call__(self, command, *arguments):
        if command == "status":
            return {"lobby": {"state": self.state, "reason": "Observer heartbeat expired"}}
        if command == "changes":
            return {"status": {"lobby": {"state": self.state, "reason": "Observer heartbeat expired"}},
                    "changes": [{"path": "A.luau", "local_hash": self.local_hash}]}
        if command == "history":
            return {"events": [{"kind": "queued", "details": json.dumps({"operation": "op-1"})}]}
        if command == "operation":
            return {"state": self.operation_state, "requested_sha256": self.requested, "result": {}}
        raise AssertionError(command)


class WaitSyncedTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.game = FakeGame(directory.name)

    def wait(self, stub, **arguments):
        self.game.cli = stub
        with mock.patch.object(mcp, "pause", side_effect=AssertionError("offline must answer without waiting")):
            return mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau", **arguments})

    def test_an_offline_sync_is_reported_at_once_not_as_applied(self):
        result = self.wait(Stub(state="offline", requested="old"))
        self.assertEqual(result["state"], "offline")
        self.assertIn("NOT in the place", result["note"])

    def test_a_stopped_bridge_is_reported_offline(self):
        self.game.bridge_up = False
        result = self.wait(Stub(requested="old"))
        self.assertEqual(result["state"], "offline")
        self.assertIn("bridge is not running", result["note"])
        many = self.wait(Stub(requested="old"), paths=["A.luau"])
        self.assertEqual((many["all_synced"], many["offline"]), (False, True))

    def test_an_earlier_saves_operation_does_not_confirm_the_current_edit(self):
        self.game.cli = Stub(requested="old")
        with mock.patch.object(mcp, "pause"):
            result = mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau", "timeout": 0})
        self.assertEqual(result["state"], "pending")
        self.assertEqual(self.wait(Stub(requested="new"))["state"], "applied")


class StaleBinaryTests(unittest.TestCase):
    def test_a_binary_older_than_its_source_is_stale(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("studioworkflow.prebuilt.installed", return_value=None), \
                mock.patch.dict(os.environ, {"STUDIOWORKFLOW_TC": "", "CARGO_TARGET_DIR": ""}), \
                mock.patch.object(mcp, "REPOSITORY", Path(directory)):
            tc = Path(directory) / "tc"
            binary = tc / "target" / "release" / ("studioworkflow-tc.exe" if os.name == "nt" else "studioworkflow-tc")
            binary.parent.mkdir(parents=True)
            (tc / "src").mkdir()
            source = tc / "src" / "main.rs"
            for path in (binary, source):
                path.write_text("x")
            os.utime(source, (1000, 1000))
            os.utime(binary, (2000, 2000))
            self.assertFalse(mcp.observer_binary_stale())
            os.utime(source, (3000, 3000))
            self.assertTrue(mcp.observer_binary_stale())
            status = {"state": "live", "started": 1500}
            self.assertIsNotNone(mcp.observer_outdated(status))  # started before the binary was built
            self.assertIsNone(mcp.observer_outdated({**status, "started": 2500}))


if __name__ == "__main__":
    unittest.main()
