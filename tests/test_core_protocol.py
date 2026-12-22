"""The same HTTP contracts on disposable workspaces for both bridge implementations."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

import test_protocol_integration as fixtures
from studioworkflow.bridge import Workspace, WorkspaceUnavailable, atomic_write, make_server

PROJECT = Path(__file__).resolve().parents[1]
NAME = "sw_core.exe" if os.name == "nt" else "sw_core"
TARGET = Path(os.getenv("CARGO_TARGET_DIR", PROJECT / "core" / "target"))
CORE = os.getenv("SW_CORE_TEST_BINARY") or next(
    (str(TARGET / build / NAME) for build in ("debug", "edit", "release") if (TARGET / build / NAME).is_file()),
    None,
)


class URLContracts:
    post = fixtures.ProtocolIntegrationTest.post
    record = fixtures.ProtocolIntegrationTest.record
    snapshot = fixtures.ProtocolIntegrationTest.snapshot
    test_old_observer = fixtures.ProtocolIntegrationTest.test_old_plugin_mirrors_but_cannot_receive_writes_until_new_inventory
    test_epoch = fixtures.ProtocolIntegrationTest.test_play_then_edit_rejects_old_packets_and_waits_for_fresh_inventory
    test_echo = fixtures.ProtocolIntegrationTest.test_lost_result_recovers_from_exact_echo_and_does_not_block_other_place
    test_pause = fixtures.ProtocolIntegrationTest.test_persistent_pause_blocks_delivery_and_chunks_without_blocking_mirror
    test_lost = fixtures.ProtocolIntegrationTest.test_protocol_three_replays_a_lost_heartbeat_response
    test_missing_id = fixtures.ProtocolIntegrationTest.test_protocol_three_requires_request_identity
    test_missing_ack = fixtures.ProtocolIntegrationTest.test_unknown_ack_after_database_recovery_is_terminal_and_requests_inventory

    auto_sync = False

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            self.port = reserve.getsockname()[1]
        config = {"version": 1, "installation_id": "0123456789abcdef", "port": self.port,
                  "heartbeat_timeout_seconds": 20, "minimum_observer_protocol": 2,
                  "auto_sync": self.auto_sync, "sync_debounce_seconds": 0.05,
                  "places": {"main": {"place_id": 1}, "hub": {"place_id": 2}}}
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        self.workspace = Workspace(self.root)
        self.addCleanup(self.workspace.close)
        self.path = "ReplicatedStorage/Example.luau"
        self.request_sequence = 0
        self.client = build_opener(ProxyHandler({}))
        self.url = f"http://127.0.0.1:{self.port}"
        self.start_bridge()

    def request(self, path, payload=None, *, authenticated=True, conn=None):
        if conn is None:
            conn = HTTPConnection("127.0.0.1", self.port, timeout=6)
            self.addCleanup(conn.close)
        headers = {"X-Studio-Workflow-Key": self.workspace.key} if authenticated else {}
        body = None if payload is None else json.dumps(payload).encode()
        conn.request("GET" if body is None else "POST", path, body, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_auth_and_lock(self):
        self.assertEqual(self.request("/health", authenticated=False)[0], 401)
        self.assertEqual(self.request("/changes", {}, authenticated=False)[0], 401)
        self.assertEqual(self.request("/unknown")[0], 404)
        self.assertEqual(self.request("/wakeup")[0], 503)
        self.assertEqual(self.request("/console", {})[0], 400)
        with self.assertRaises(WorkspaceUnavailable):
            make_server(self.workspace)

    def test_heartbeat_receipt_loses_permission(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 42\n")
        job = self.workspace.queue_apply("main", self.path)
        request = {"protocol": 3, "request_id": "réception-🚲", "operation_chunks": True}
        self.assertEqual(self.post("/heartbeat", **request)["operations"][0]["id"], job["id"])
        self.workspace.set_outbound_paused(True, reason="testing")
        with self.assertRaises(HTTPError) as rejected:
            self.post("/heartbeat", **request)
        self.assertEqual(rejected.exception.code, 409)
        rejected.exception.close()
        self.post("/heartbeat", protocol=3, mode="Play", epoch=2)
        self.assertEqual(self.workspace.operation(job["id"])["state"], "uncertain")
        self.workspace.set_outbound_paused(False)
        self.assertEqual(self.post("/heartbeat", protocol=3, epoch=3)["operations"], [])

    def test_counter_replacements_and_console(self):
        self.snapshot(protocol=3)
        self.snapshot(place=2, protocol=3)
        ambiguous = self.record()
        ambiguous["metadata"] = {"ambiguous": True}
        self.post("/changes", protocol=3, scripts=[ambiguous])
        main = self.request("/health")[1]["status"]["main"]
        self.assertEqual((main["scripts"], main["ambiguous_scripts"], main["editable_scripts"]), (1, 1, 0))
        self.post("/changes", protocol=3, deleted=[self.path])
        status = self.request("/health")[1]["status"]
        self.assertEqual((status["main"]["scripts"], status["hub"]["scripts"]), (0, 1))
        code, result = self.request("/console", {"place_id": 2, "source": "edit",
                                     "lines": [{"text": "Olá", "level": "warning"}]})
        self.assertEqual(code, 200)
        self.assertGreater(result["seq"], 0)
        with self.workspace.connect() as db:
            line = db.execute("SELECT place,text FROM console WHERE seq=?", (result["seq"],)).fetchone()
            self.assertEqual(tuple(line), ("hub", "Olá"))


class PythonContracts(URLContracts, unittest.TestCase):
    def start_bridge(self):
        server = make_server(self.workspace)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)


class RustServer:
    package = PROJECT

    def start_bridge(self):
        self.server = subprocess.Popen(
            [CORE, "bridge", "--root", str(self.root), "--python", sys.executable,
             "--package", str(self.package), "--no-recovery", "--stop-on-eof"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=PROJECT,
        )
        self.addCleanup(self.stop_bridge)
        ready = queue.Queue()
        threading.Thread(target=lambda: ready.put(self.server.stdout.readline()), daemon=True).start()
        listening = json.loads(ready.get(timeout=10))
        self.assertEqual(listening["listening"], ["127.0.0.1", self.port])
        self.assertEqual(listening["pid"], self.server.pid)

    def stop_bridge(self):
        self.server.stdin.close()
        try:
            self.assertEqual(self.server.wait(timeout=10), 0)
        finally:
            if self.server.poll() is None:
                self.server.kill()
                self.server.wait()
            self.server.stdout.close()


@unittest.skipUnless(CORE, "Build sw_core or set SW_CORE_TEST_BINARY")
class RustContracts(RustServer, URLContracts, unittest.TestCase):
    def test_connection_and_wait(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        code, health = self.request("/health?status=0", conn=conn)
        self.assertEqual(code, 200)
        self.assertNotIn("status", health)
        self.assertIn("wait", health["routes"])
        sock = conn.sock
        self.assertIsNotNone(sock)
        self.assertEqual(self.request("/status?place=main&compact=1", conn=conn)[0], 200)
        self.assertIs(sock, conn.sock)
        wait = {"place": "main", "paths": [self.path], "timeout_seconds": 0}
        self.assertEqual(self.request("/wait", wait)[1]["files"][0]["state"], "waiting_for_editor")
        self.snapshot(protocol=3)
        self.assertTrue(self.request("/wait", wait)[1]["files"][0]["confirmed"])
        self.assertEqual(self.request("/wait", dict(wait, paths=["../escape.luau"]))[0], 400)
        self.assertEqual(self.request("/wait", dict(wait, timeout_seconds=26))[0], 400)

    def test_return_to_python_preserves_receipt(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 9")
        self.workspace.queue_apply("main", self.path)
        result = self.post("/heartbeat", protocol=3, request_id="switch")
        self.stop_bridge()
        payload = {"place_id": 1, "session": "observer-1", "mode": "Edit", "epoch": 1,
                   "protocol_version": 3, "request_id": "switch"}
        self.assertEqual(self.workspace.receive("/heartbeat", payload), result)
        self.assertEqual(self.workspace.receive("/heartbeat", dict(payload, request_id="new"))["operations"], [])


@unittest.skipUnless(CORE, "Build sw_core or set SW_CORE_TEST_BINARY")
class WatcherContracts(RustServer, unittest.TestCase):
    auto_sync = True
    setUp = URLContracts.setUp
    snapshot = URLContracts.snapshot
    post = URLContracts.post
    record = URLContracts.record
    request = URLContracts.request

    def test_watcher_and_wait_for_echo(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 2")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.workspace.connect() as db:
                if db.execute("SELECT 1 FROM operations WHERE state='queued'").fetchone():
                    break
            time.sleep(0.05)
        else:
            self.fail("No operation queued before safety scan")
        job = self.post("/heartbeat", protocol=3)["operations"][0]
        received = queue.Queue()
        wait = {"place": "main", "paths": [self.path], "timeout_seconds": 4}
        thread = threading.Thread(target=lambda: received.put(self.request("/wait", wait)), daemon=True)
        thread.start()
        self.post("/operation/result", protocol=3, id=job["id"], outcome="applied")
        self.assertFalse(self.request("/wait", dict(wait, timeout_seconds=0))[1]["done"])
        self.post("/changes", protocol=3, scripts=[self.record(job["source"])])
        code, body = received.get(timeout=5)
        thread.join(timeout=1)
        self.assertEqual(code, 200)
        self.assertTrue(body["done"])
        self.assertTrue(body["files"][0]["confirmed"])


def instrument_package(folder):
    package = folder / "studioworkflow"
    package.mkdir()
    # Deliberately break the real pipe after a committed request. No fault controls in the product.
    (package / "__init__.py").write_text(f"""
import os
from pathlib import Path
__path__ = [{str(PROJECT / 'studioworkflow')!r}]
__file__ = str(Path(__path__[0]) / '__init__.py')
exec(Path(__file__).read_bytes())
from . import bridge, studio

class _FakeStudio:
    def __init__(self, command, timeout):
        self.process = self
        self.closed = self.failure = False

    def __enter__(self):
        return self

    def poll(self):
        return None

    def close(self):
        self.closed = True

    def request(self, method, params):
        if method == 'tools/list':
            return dict(tools=[])
        if params['name'] == 'disconnect':
            raise OSError()
        return dict(structuredContent=params['arguments'], content=[])

studio.StudioMCP = _FakeStudio
studio.studio_mcp_command = lambda: ['mock']

_original = bridge.Workspace.try_receive
_note = bridge.Workspace.note_busy_request

def _note_busy(self, action, payload):
    _note(self, action, payload)
    (self.state / 'busy').write_text(payload['session'])

def _receive(self, action, payload, *args):
    if action == '/snapshot/finish' and (self.state / 'delay').exists():
        import time
        time.sleep(float((self.state / 'delay').read_text()))
    if action == '/snapshot/finish' and (self.state / 'hold-finish').exists():
        import time
        (self.state / 'finishing').touch()
        until = time.monotonic() + 8
        while (self.state / 'hold-finish').exists() and time.monotonic() < until:
            time.sleep(0.01)
    result = _original(self, action, payload, *args)
    marker = self.state / 'crash'
    if marker.exists():
        marker.unlink()
        os._exit(77)
    return result

def _probe(self, payload, client=None):
    (self.state / 'waiting').touch()
    return None

def _closed(self, place, session, epoch):
    (self.state / 'closed').write_text(f'{{place}} {{session}} {{epoch}}')

bridge.Workspace.try_receive = _receive
bridge.Workspace.note_busy_request = _note_busy
bridge.Workspace.poll_probe = _probe
bridge.Workspace.poll_closed = _closed
""", encoding="utf-8")


@unittest.skipUnless(CORE, "Build sw_core or set SW_CORE_TEST_BINARY")
class HelperContracts(RustServer, unittest.TestCase):
    auto_sync = False
    request = URLContracts.request
    snapshot = URLContracts.snapshot
    post = URLContracts.post
    record = URLContracts.record

    def setUp(self):
        self.package = Path(self.enterContext(tempfile.TemporaryDirectory()))
        instrument_package(self.package)
        URLContracts.setUp(self)

    def test_slow_snapshot_cannot_queue_a_second_places_heartbeat_behind_it(self):
        self.snapshot(place=2, protocol=3)
        hold = self.workspace.state / "hold-finish"
        hold.touch()
        with ThreadPoolExecutor(max_workers=1) as executor:
            finish = executor.submit(self.snapshot, place=1, protocol=3)
            try:
                self.marker("finishing")
                fields = dict(place=2, protocol=3, capabilities=[], request_id="during-finish")
                self.assertEqual(self.post("/heartbeat", **fields),
                                 {"ok": True, "retry": True, "retry_after_seconds": 0.2})
                self.assertFalse(finish.done())
                self.assertEqual(self.marker("busy").read_text(), "observer-2")
                with self.workspace.connect() as db:
                    self.assertIsNone(db.execute(
                        "SELECT 1 FROM request_results WHERE request_id='during-finish'").fetchone())
            finally:
                hold.unlink(missing_ok=True)
            finish.result(timeout=5)
        self.assertEqual(self.post("/heartbeat", **fields)["operations"], [])

    def test_snapshot_finish_outlives_both_old_deadlines(self):
        for epoch, seconds in enumerate((12, 20), 1):
            with self.subTest(seconds=seconds):
                self.post("/snapshot/start", epoch=epoch, protocol=3, count=0, snapshot_id="slow")
                (self.workspace.state / "delay").write_text(str(seconds))
                payload = dict(place_id=1, session="observer-1", protocol_version=3, mode="Edit",
                               epoch=epoch, request_id="finish", snapshot_id="slow")
                conn = HTTPConnection("127.0.0.1", self.port, timeout=35)
                try:
                    status, answer = self.request("/snapshot/finish", payload, conn=conn)
                finally:
                    conn.close()
                self.assertEqual(status, 200)
                self.assertEqual(answer["scripts"], 0)

    def test_lost_helper_reply_does_not_reissue_operation(self):
        self.snapshot(protocol=3)
        atomic_write(self.workspace.work_file("main", self.path), "return 9")
        job = self.workspace.queue_apply("main", self.path)
        (self.workspace.state / "crash").touch()
        payload = {"place_id": 1, "session": "observer-1", "mode": "Edit", "epoch": 1,
                   "protocol_version": 3, "request_id": "once", "operation_limit": 2}
        self.assertEqual(self.request("/heartbeat", payload)[0], 503)
        self.assertEqual(self.request("/health?status=0")[0], 200)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM operations WHERE id=?", (job["id"],)).fetchone()[0],
                             "delivered")
        self.assertEqual(self.request("/heartbeat", dict(payload, request_id="second"))[1]["operations"], [])
        self.assertEqual(self.request("/heartbeat", payload)[1]["operations"][0]["id"], job["id"])

    def marker(self, name):
        path = self.workspace.state / name
        deadline = time.monotonic() + 3
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists(), name)
        return path

    def test_poll_socket_disconnect_wakes_only_the_bound_session(self):
        payload = {"place_id": 1, "session": "observer-1", "mode": "Edit", "epoch": 1,
                   "protocol_version": 3, "request_id": "poll-1", "generation": 0, "wait_seconds": 6}
        conn = HTTPConnection("127.0.0.1", self.port, timeout=6)
        try:
            conn.request("POST", "/poll", json.dumps(payload), {"X-Studio-Workflow-Key": self.workspace.key})
            self.marker("waiting")
        finally:
            conn.close()
        self.assertEqual(self.marker("closed").read_text(), "main observer-1 1")
