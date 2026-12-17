"""Timing of the MCP layer: process checks, bridge-down detection, status reuse and polling."""

import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from studioworkflow import code_fingerprint, mcp


class FakeGame:
    def __init__(self, root, port=1):
        self.root = Path(root)
        self.state = self.root / ".studio-workflow"
        self.state.mkdir(exist_ok=True)
        (self.state / "key").write_text("secret\n", encoding="utf-8")
        self.config = {"places": {"lobby": {"place_id": 1}, "arena": {"place_id": 2}}, "port": port}

    place = mcp.Game.place
    place_id = mcp.Game.place_id
    key = mcp.Game.key
    bridge_health = mcp.Game.bridge_health
    bridge_alive = mcp.Game.bridge_alive
    ensure_bridge = mcp.Game.ensure_bridge
    observer_status = mcp.Game.observer_status


class Clock:
    """sleep advances the fake monotonic clock, so polling loops run instantly with exact timing."""

    def __init__(self):
        self.start = self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 3))
        self.now += seconds

    def elapsed(self):
        return round(self.now - self.start, 3)

    @contextlib.contextmanager
    def installed(self):
        with mock.patch.object(mcp.time, "monotonic", self.monotonic), mock.patch.object(mcp.time, "sleep", self.sleep):
            yield self


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class PidAliveTests(unittest.TestCase):
    def test_running_exited_and_invalid_pids(self):
        self.assertTrue(mcp.pid_alive(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertFalse(mcp.pid_alive(child.pid))
        for pid in (None, 0, -4, "1234", True, 4.0, 2**31 - 7, 2**40):
            self.assertFalse(mcp.pid_alive(pid), pid)

    @unittest.skipUnless(os.name == "nt", "Windows process API")
    def test_windows_check_runs_in_process(self):
        with mock.patch.object(mcp.subprocess, "run", side_effect=AssertionError("no tasklist")):
            started = time.perf_counter()
            for _ in range(200):
                self.assertTrue(mcp.pid_alive(os.getpid()))
            self.assertLess(time.perf_counter() - started, 1.0)  # tasklist costs about 0.4 s per call
            # Windows ignores the low two PID bits when opening, so pid + 1 opens this process too.
            self.assertFalse(mcp.pid_alive(os.getpid() + 1))
            # The System process denies a normal user access, which still means it exists.
            self.assertTrue(mcp.pid_alive(4))
            self.assertFalse(mcp.pid_alive(5))

    @unittest.skipUnless(os.name == "nt", "Windows process API")
    def test_windows_access_denied_counts_only_if_the_process_is_still_running(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()  # exited, but Popen's open handle keeps the process object alive
        # A Windows process snapshot can lag the signaled handle by a few milliseconds.
        deadline = time.monotonic() + 1
        while mcp._windows_pid_listed(child.pid) and time.monotonic() < deadline:
            time.sleep(0.015)
        self.assertFalse(mcp._windows_pid_listed(child.pid))
        self.assertTrue(mcp._windows_pid_listed(os.getpid()))
        # Same as OpenProcess on another account's process, running or exited.
        with mock.patch.object(mcp._kernel32, "OpenProcess", return_value=None), \
                mock.patch.object(mcp.ctypes, "get_last_error", return_value=5):
            self.assertFalse(mcp.pid_alive(child.pid))  # not listed either
            self.assertTrue(mcp.pid_alive(os.getpid()))


class Health(BaseHTTPRequestHandler):
    delay = 0.0
    body = b'{"ok": true}'

    def do_GET(self):
        time.sleep(self.delay)
        if self.headers.get("X-Studio-Workflow-Key") != "secret":
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *arguments):
        pass


class BridgeHealthTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def serve(self, **handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (Health,), handler))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return FakeGame(self.directory.name, server.server_address[1])

    def test_a_stopped_bridge_is_detected_without_the_windows_connect_retry(self):
        game = FakeGame(self.directory.name, free_port())
        started = time.perf_counter()
        self.assertIsNone(game.bridge_health())
        self.assertFalse(game.bridge_alive())
        self.assertLess(time.perf_counter() - started, 1.5)  # Windows' connect retry alone takes 2 s

    def test_a_slow_bridge_still_counts_as_running(self):
        game = self.serve(delay=mcp.BRIDGE_CONNECT_SECONDS + 0.7)
        self.assertEqual(game.bridge_health(), {"ok": True})

    def test_wrong_key_or_invalid_reply_is_not_a_bridge(self):
        game = self.serve(body=b"not json")
        self.assertIsNone(game.bridge_health())
        (game.state / "key").write_text("other", encoding="utf-8")
        self.assertIsNone(game.bridge_health())


class StatusReuseTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.game = FakeGame(self.directory.name)
        self.game.version_warnings = lambda health: []
        self.calls = []
        self.game.cli = lambda *arguments: self.calls.append(arguments) or {
            "lobby": {"state": "offline"}, "arena": {"state": "offline"}}

    def health(self, fingerprint, places=("lobby", "arena")):
        return {"code": {"fingerprint": fingerprint}, "status": {place: {"state": "ready", "scripts": 3} for place in places}}

    def test_status_uses_what_health_already_computed(self):
        self.game.bridge_health = lambda: self.health(code_fingerprint())
        result = mcp.tool_status(self.game, {})
        self.assertEqual(self.calls, [])
        self.assertEqual(result["places"]["lobby"]["sync"], {"state": "ready", "scripts": 3})
        self.assertTrue(result["bridge_running"])
        self.assertNotIn("next", result)

    def test_status_reads_again_for_other_bridge_code_or_a_place_the_bridge_lacks(self):
        for health in (self.health("older-code"), self.health(code_fingerprint(), places=("lobby",)), {"ok": True}):
            self.game.bridge_health = lambda: health
            self.calls.clear()
            result = mcp.tool_status(self.game, {})
            self.assertEqual(self.calls, [("status",)])
            self.assertEqual(result["places"]["arena"]["sync"], {"state": "offline"})

    def test_stopped_bridge_says_what_to_call(self):
        self.game.bridge_health = lambda: None
        result = mcp.tool_status(self.game, {"place": "lobby"})
        self.assertEqual(self.calls, [])
        self.assertFalse(result["bridge_running"])
        self.assertIn("connect", result["next"])


class SyncStub:
    """The file stays pending until confirmed_after seconds; each changes poll costs `cost` seconds."""

    def __init__(self, clock, confirmed_after, cost=0.0):
        self.clock, self.confirmed_after, self.cost = clock, confirmed_after, cost
        self.polls = 0

    def __call__(self, *arguments):
        if arguments[0] == "status":
            return {"lobby": {"state": "ready"}}
        if arguments[0] == "history":
            return {"events": []}
        if arguments[0] == "changes":
            self.polls += 1
            self.clock.now += self.cost
            return {"changes": [{"path": "A.luau"}] if self.clock.elapsed() < self.confirmed_after else []}
        return {}


class PollingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.game = FakeGame(self.directory.name)
        self.game.bridge_alive = lambda: True  # offline answers are tested elsewhere

    def test_backoff_starts_short_and_settles_on_the_old_interval(self):
        delays = mcp.backoff(1.0)
        self.assertEqual([next(delays) for _ in range(6)], [0.1, 0.2, 0.4, 0.8, 1.0, 1.0])
        with Clock().installed() as clock:
            delays = mcp.backoff(1.0)
            mcp.pause(delays, clock.now + 10, spent=0.6)  # a slow poll waits at least as long as it took
            mcp.pause(delays, clock.now + 0.05)
            mcp.pause(delays, clock.now - 1)
        self.assertEqual(clock.sleeps, [0.6, 0.05, 0])

    def test_wait_synced_returns_soon_after_the_edit_is_confirmed(self):
        with Clock().installed() as clock:
            self.game.cli = stub = SyncStub(clock, confirmed_after=0.3)
            result = mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau"})
        self.assertEqual(result["state"], "in_sync")
        self.assertEqual(result["waited_seconds"], 0.3)
        self.assertEqual(stub.polls, 3)
        for cost in (0, 1.0):  # already in sync gives no waited_seconds, even after one slow poll
            with Clock().installed() as clock:
                self.game.cli = SyncStub(clock, confirmed_after=0, cost=cost)
                self.assertEqual(mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau"}),
                                 {"path": "A.luau", "state": "in_sync"})
                self.assertEqual(clock.sleeps, [])

    def test_wait_synced_does_not_hammer_a_slow_place(self):
        with Clock().installed() as clock:
            self.game.cli = SyncStub(clock, confirmed_after=3.0, cost=0.7)
            result = mcp.tool_wait_synced(self.game, {"place": "lobby", "paths": ["A.luau"]})
        self.assertTrue(result["all_synced"])
        self.assertTrue(all(sleep >= 0.7 for sleep in clock.sleeps), clock.sleeps)

    def test_wait_synced_timeout_polls_at_the_deadline_and_says_what_to_do(self):
        with Clock().installed() as clock:
            self.game.cli = stub = SyncStub(clock, confirmed_after=99)
            result = mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau", "timeout": 2})
        self.assertEqual(result["state"], "pending")
        self.assertEqual(result["waited_seconds"], 2.0)
        self.assertEqual(clock.elapsed(), 2.0)
        self.assertEqual(stub.polls, 6)  # 0, 0.1, 0.3, 0.7, 1.5 and the deadline
        self.assertIn("wait_synced again", result["note"])

    def test_wait_synced_keeps_the_sync_note_when_the_syntax_check_fails(self):
        with Clock().installed() as clock:
            stub = SyncStub(clock, confirmed_after=99)
            self.game.cli = lambda *arguments: {"ok": False, "errors": []} if arguments[0] == "syntax" else stub(*arguments)
            result = mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau", "timeout": 1,
                                                      "check_syntax": True})
        self.assertIn("does not compile", result["note"])
        self.assertIn("wait_synced again", result["note"])

    def test_wait_synced_real_time(self):
        started = time.monotonic()
        self.game.cli = lambda *arguments: {"changes": [{"path": "A.luau"}] if time.monotonic() - started < 0.3 else []}
        result = mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau", "timeout": 10})
        self.assertEqual(result["state"], "in_sync")
        self.assertLess(time.monotonic() - started, 0.95)

    def test_ensure_bridge_returns_as_soon_as_the_bridge_answers(self):
        with Clock().installed() as clock, mock.patch.object(mcp, "spawn") as spawn:
            spawned = []
            self.game.bridge_alive = lambda: bool(spawned) and clock.elapsed() >= 0.3
            spawn.side_effect = lambda command, log: spawned.append(command)
            self.assertTrue(self.game.ensure_bridge())
            self.assertEqual(clock.elapsed(), 0.3)
            self.game.bridge_alive = lambda: False
            with self.assertRaisesRegex(mcp.ToolError, "mcp-bridge.log"):
                self.game.ensure_bridge()

    def write_observer(self):
        (self.game.state / "tc-lobby.json").write_text(json.dumps({"state": "live", "pid": 1234}), encoding="utf-8")

    def test_disconnect_returns_soon_after_the_observer_exits(self):
        self.write_observer()
        with Clock().installed() as clock, mock.patch.object(
                mcp, "process_identity", lambda pid: (None, None) if clock.elapsed() < 0.25 else None):
            result = mcp.tool_disconnect(self.game, {"place": "lobby"})
        self.assertEqual(result, {"stopped": True, "waited_seconds": 0.3})
        self.assertTrue((self.game.state / "tc-lobby.stop").is_file())

    def test_disconnect_timeout_is_not_mistaken_for_nothing_running(self):
        self.write_observer()
        with Clock().installed(), mock.patch.object(mcp, "process_identity", return_value=(None, None)):
            result = mcp.tool_disconnect(self.game, {"place": "lobby"})
        self.assertFalse(result["stopped"])
        self.assertEqual(result["waited_seconds"], 30.0)
        self.assertNotIn("note", result)  # studio open takes a note to mean nothing was running
        self.assertIn("disconnect again", result["error"])

    def test_connect_reports_the_wait(self):
        process = mock.Mock(poll=mock.Mock(return_value=None))
        with Clock().installed() as clock, mock.patch.object(mcp, "spawn", return_value=process), \
                mock.patch.object(mcp, "observer_binary", return_value=Path("tc.exe")), \
                mock.patch.object(mcp, "observer_binary_stale", return_value=False), \
                mock.patch.object(mcp, "process_identity", return_value=(None, None)):
            self.game.ensure_bridge = lambda: False
            calls = []

            def status(place):  # not-started on the first look, then joining until live_after
                calls.append(clock.now)
                if len(calls) == 1:
                    return {"state": "not-started"}
                return {"state": "live", "scripts": 5} if clock.now - calls[0] >= live_after else {"state": "joining"}
            self.game.observer_status = status
            live_after = 1.2
            result = mcp.tool_connect(self.game, {"place": "lobby"})
            self.assertTrue(result["connected"])
            self.assertEqual(result["waited_seconds"], 1.5)  # polls at 0, 0.1, 0.3, 0.7, 1.5
            calls.clear()
            live_after = 99
            result = mcp.tool_connect(self.game, {"place": "lobby", "timeout": 5})
            self.assertFalse(result["connected"])
            self.assertEqual(result["waited_seconds"], 5.0)
            self.assertIn("5 s", result["note"])
            calls.clear()
            process.poll.return_value = 1
            with self.assertRaisesRegex(mcp.ToolError, r"code 1\. See \.studio-workflow/tc-lobby\.log"):
                mcp.tool_connect(self.game, {"place": "lobby"})


if __name__ == "__main__":
    unittest.main()
