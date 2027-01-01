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
from studioworkflow.bridge import Workspace, WorkspaceUnavailable, atomic_write, digest, lock_file, make_server

PROJECT = Path(__file__).resolve().parents[1]
NAME = "sw_core.exe" if os.name == "nt" else "sw_core"
TARGET = Path(os.getenv("CARGO_TARGET_DIR", PROJECT / "core" / "target"))
CORE = os.getenv("SW_CORE_TEST_BINARY") or next(
    (str(TARGET / build / NAME) for build in ("debug", "edit", "release") if (TARGET / build / NAME).is_file()),
    None,
)


def save(path, content):
    """Tries again like an editor: Windows does not replace a file that the core has open to read."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return atomic_write(path, content)
        except PermissionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.01)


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
        for path in ("/instance/request", "/instance/status", "/instance/result"):
            self.assertEqual(self.request(path, {}, authenticated=False)[0], 401)
            self.assertEqual(self.request(path, {})[0], 409 if path == "/instance/result" else 400)
        self.assertEqual(self.request("/unknown")[0], 404)
        self.assertEqual(self.request("/wakeup")[0], 503)
        self.assertEqual(self.request("/console", {})[0], 400)
        with self.assertRaises(WorkspaceUnavailable):
            make_server(self.workspace)

    def instance_identity(self, capabilities):
        self.assertIn("instances", self.request("/health?status=0")[1]["routes"])
        snapshot = dict(protocol=3, snapshot_id="edit")
        start = self.post("/snapshot/start", count=0, capabilities=capabilities, **snapshot)
        self.assertCountEqual(start["capabilities"], capabilities)
        self.post("/snapshot/finish", **snapshot)
        with self.workspace.connect() as db:
            inventory = db.execute("SELECT inventory_id FROM sessions WHERE place='main'").fetchone()[0]
        return dict(place="main", session="observer-1", epoch=1, inventory_id=inventory, id="a" * 32)

    def test_instance_delivery_and_receipt(self):
        identity = self.instance_identity(["instances", "poll"])
        edit = dict(op="set", path="Workspace.Door", properties={"Anchored": True}, place_id="1", writes=True)
        request = dict(identity, payload=edit, timeout_seconds=20)
        generation = self.post("/poll", protocol=3, generation=0, wait_seconds=0)["generation"]
        poll = dict(protocol=3, generation=generation, wait_seconds=0)
        self.assertFalse(self.post("/poll", **poll)["work"])
        self.assertEqual(self.request("/instance/request", request),
                         (200, dict(ok=True, id=identity["id"], state="queued")))
        self.assertTrue(self.post("/poll", **poll)["work"])
        self.assertNotIn("instance_request", self.post("/heartbeat", protocol=3))
        fetch = dict(protocol=3, instances=True, request_id="fetch")
        job = self.post("/heartbeat", **fetch)["instance_request"]
        self.assertEqual((job["id"], job["payload"]), (identity["id"], edit))
        self.assertNotIn("instance_request", self.post("/heartbeat", **fetch))
        self.assertEqual(self.request("/instance/status", identity)[1]["state"], "delivered")
        self.assertFalse(self.post("/poll", **poll)["work"])
        reply = dict(ok=True, result={"path": edit["path"], "changed": ["Anchored"]})
        result = dict(protocol=3, request_id="result", id=job["id"], reply=reply)
        ack = self.post("/instance/result", **result)
        self.assertEqual(self.post("/instance/result", **result), ack)
        self.assertEqual(self.request("/instance/status", identity),
                         (200, dict(ok=True, id=job["id"], state="completed", reply=reply)))
        self.assertNotIn("instance_request", self.post("/heartbeat", protocol=3, instances=True))

    def test_clone_uses_the_negotiated_instance_transport(self):
        identity = self.instance_identity(["instances", "instance_clone"])
        clone = dict(op="clone", writes=True, confirm=True, place_id="1", path="Workspace.Old", name="Copy")
        request = dict(identity, payload=clone, timeout_seconds=20)
        self.assertEqual(self.request("/instance/request", request)[1]["state"], "queued")
        self.assertNotIn("instance_request", self.post("/heartbeat", protocol=3, instances=True))
        heartbeat = dict(protocol=3, instances=True, instance_clone=True, request_id="fetch")
        job = self.post("/heartbeat", **heartbeat)["instance_request"]
        self.assertEqual((job["id"], job["payload"]), (identity["id"], clone))
        self.assertNotIn("instance_request", self.post("/heartbeat", **heartbeat))
        reply = {"ok": True, "result": {"name": "Copy", "class": "Folder", "path": "Workspace.Copy",
                                        "cloned_from": clone["path"], "descendants": 0}}
        self.post("/instance/result", protocol=3, id=job["id"], reply=reply)
        self.assertEqual(self.request("/instance/status", identity),
                         (200, dict(ok=True, id=job["id"], state="completed", reply=reply)))
        self.assertEqual(self.workspace.operation(job["id"])["outcome"], "applied_in_studio")

    def test_omitting_wait_paths_keeps_the_requested_details(self):
        self.snapshot(protocol=3)
        item = self.record()
        item["metadata"]["class"] = "ModuleScript"
        self.post("/changes", protocol=3, scripts=[item])
        save(self.workspace.work_file("main", self.path), "return 88")
        code, answer = self.request("/wait", dict(place="main", timeout_seconds=0, flush=False, details=True))
        self.assertEqual(code, 200)
        self.assertEqual([(file["path"], file["class"]) for file in answer["files"]], [(self.path, "ModuleScript")])

    def test_negotiated_inventory_and_ordered_receipts(self):
        caps = ["manifest", "operation_batch", "poll"]
        records, entries = [], []
        for index in range(16):
            name = f"Module{index}"
            item = dict(self.record(f"return {index}"), path=f"ReplicatedStorage/{name}.luau",
                        instance_path=f"ReplicatedStorage.{name}", metadata={"instance_id": name})
            records.append(item)
            entry = item.copy()
            entry["sha256"] = digest(entry.pop("source"))
            entries.append(entry)
        for cycle in range(2):
            fields = dict(protocol=3, snapshot_id=f"inventory-{cycle}")
            start = self.post("/snapshot/start", count=len(records), capabilities=caps + ["unknown"], **fields)
            self.assertEqual(start["capabilities"], caps)
            manifest = self.post("/snapshot/manifest", entries=entries, **fields)
            self.assertEqual(manifest["missing"], [] if cycle else [r["path"] for r in records])
            if not cycle:
                self.post("/snapshot/batch", scripts=records, **fields)
            self.assertEqual(self.post("/snapshot/finish", **fields)["scripts"], len(records))
        self.assertEqual(self.request("/health")[1]["status"]["main"]["capabilities"], caps)
        generation = self.post("/poll", protocol=3, generation=0, wait_seconds=0)["generation"]
        ids = []
        for record in records:
            path = record["path"]
            save(self.workspace.work_file("main", path), "return 100")
            ids.append(self.workspace.queue_apply("main", path)["id"])
        with self.workspace.connect() as db:
            db.execute("UPDATE operations SET depends_on=? WHERE id=?", (json.dumps(ids[:1]), ids[1]))
        self.assertTrue(self.post("/poll", protocol=3, generation=generation, wait_seconds=1)["work"])
        fetch = dict(protocol=3, operation_limit=16, request_id="delivery")
        jobs = self.post("/heartbeat", **fetch)["operations"]
        self.assertEqual([op["id"] for op in jobs], ids)
        self.assertEqual(jobs[1]["after"], ids[:1])
        self.assertFalse(any("depends_on" in op for op in jobs))
        self.assertEqual(self.post("/heartbeat", **fetch)["operations"], jobs)
        self.assertEqual(self.post("/heartbeat", protocol=3)["operations"], [])
        results = [dict(id=identifier, outcome="rejected") for identifier in ids]
        answer = self.post("/operation/results", protocol=3, results=results, request_id="settle")
        self.assertEqual(answer, self.post("/operation/results", protocol=3, results=results, request_id="settle"))
        self.assertEqual([r["id"] for r in answer["results"]], ids)

    def test_play_queue_is_rechecked_at_finish_and_cannot_cross_epochs(self):
        self.snapshot(protocol=3)
        save(self.workspace.work_file("main", self.path), "return 77")
        job = self.workspace.queue_apply("main", self.path)
        self.post("/heartbeat", protocol=3, mode="Play", epoch=2)
        self.post("/heartbeat", protocol=3, epoch=3)
        fields = dict(protocol=3, epoch=3, snapshot_id="resume")
        self.post("/snapshot/start", count=1, **fields)
        self.assertEqual(self.post("/heartbeat", protocol=3, epoch=3)["operations"], [])
        self.post("/snapshot/batch", scripts=[self.record()], **fields)
        self.post("/snapshot/finish", **fields)
        with self.assertRaises(HTTPError) as stale:
            self.post("/heartbeat", protocol=3, epoch=1)
        self.assertEqual(stale.exception.code, 409)
        stale.exception.close()
        jobs = self.post("/heartbeat", protocol=3, epoch=3)["operations"]
        self.assertEqual([(item["id"], item["epoch"]) for item in jobs], [(job["id"], 3)])

    def test_reverting_a_save_during_play_withdraws_the_queued_write(self):
        self.snapshot(protocol=3)
        file = self.workspace.work_file("main", self.path)
        save(file, "return 77")
        job = self.workspace.queue_apply("main", self.path)
        self.assertEqual(self.post("/heartbeat", protocol=3, mode="Play", epoch=2)["operations"], [])
        save(file, self.record()["source"])
        self.post("/heartbeat", protocol=3, epoch=3)
        self.snapshot(protocol=3, epoch=3)
        self.assertEqual(self.post("/heartbeat", protocol=3, epoch=3)["operations"], [])
        operation = self.workspace.operation(job["id"])
        self.assertEqual(operation["state"], "expired")
        self.assertIsNone(operation["delivered_at"])

    def test_heartbeat_receipt_loses_permission(self):
        self.snapshot(protocol=3)
        save(self.workspace.work_file("main", self.path), "return 42\n")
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
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)


class RustServer:
    package = PROJECT

    def resend(self, send, busy):
        """The core refuses, without running it, a request that meets a file scan. The plugin sends it again."""
        deadline = time.monotonic() + 5
        while busy(answer := send()) and time.monotonic() < deadline:
            time.sleep(0.05)
        return answer

    def post(self, route, **fields):
        if fields.get("protocol", 2) >= 3 and "request_id" not in fields:
            self.request_sequence += 1
            fields["request_id"] = "request-" + str(self.request_sequence)

        def send():
            try:
                return URLContracts.post(self, route, **fields)
            except HTTPError as error:
                if error.code != 503 or "Bridge busy" not in "".join(error.__notes__):
                    raise
                error.close()
                return error

        answer = self.resend(send, lambda reply: isinstance(reply, HTTPError) or reply.get("retry") is True)
        if isinstance(answer, HTTPError):
            raise answer
        return answer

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
    def test_watcher_archives_same_size_replacements_with_their_original_time_once(self):
        def wait_for_record(hashed):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with self.workspace.connect() as db:
                    if db.execute("SELECT 1 FROM local_files WHERE path=? AND hash=?", (self.path, hashed)).fetchone():
                        return
                time.sleep(0.025)
            self.fail("Native save did not update the file index")

        self.snapshot(protocol=3)
        wait_for_record(digest(self.record()["source"]))
        path = self.workspace.work_file("main", self.path)
        modified = path.stat().st_mtime_ns
        expected = []
        for text in ("return 2\n", "return 3\n"):
            replacement = self.root / "replacement"
            save(replacement, text)
            os.utime(replacement, ns=(modified, modified))
            deadline = time.monotonic() + 10
            while True:
                try:
                    replacement.replace(path)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            expected.append(digest(text))
            wait_for_record(expected[-1])
        events = self.workspace.history("main", self.path)["events"]
        self.assertEqual([json.loads(e["details"])["hash"] for e in reversed(events) if e["kind"] == "local_saved"],
                         expected)

    def test_connection_and_wait(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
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
        self.assertEqual(self.request("/wait", wait)[1]["files"][0]["state"], "missing")
        save(self.workspace.work_file("main", self.path), self.record()["source"])
        self.assertEqual(self.request("/wait", wait)[1]["files"][0]["state"], "waiting_for_editor")
        self.snapshot(protocol=3)
        self.assertTrue(self.request("/wait", wait)[1]["files"][0]["confirmed"])
        self.assertEqual(self.request("/wait", dict(wait, paths=["../escape.luau"]))[0], 400)
        self.assertEqual(self.request("/wait", dict(wait, timeout_seconds=26))[0], 400)

    def test_return_to_python_preserves_receipt(self):
        self.snapshot(protocol=3)
        save(self.workspace.work_file("main", self.path), "return 9")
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
    record = URLContracts.record
    request = URLContracts.request

    def test_watcher_and_wait_for_echo(self):
        self.snapshot(protocol=3)
        save(self.workspace.work_file("main", self.path), "return 2")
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
        code, body = received.get(timeout=30)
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
import atexit
import threading

_identity = code_identity
_timer = threading.Timer

def _drain_timer(seconds, target, *args, **kwargs):
    if target is os._exit and seconds == 150 and (Path.cwd() / "short-drain").exists():
        seconds = 1
    return _timer(seconds, target, *args, **kwargs)

threading.Timer = _drain_timer

def code_identity():
    identity = _identity()
    if (Path.cwd() / "updated").exists():
        identity["fingerprint"] = "replacement"
    return identity

_read = bridge.read_text
def _read_locked(path):
    if path.name == "Example.luau" and (Path.cwd() / "locked").exists():
        raise PermissionError("editor still writing")
    return _read(path)

bridge.read_text = _read_locked

def _linger():
    marker = Path.cwd() / "linger"
    if marker.exists():
        import time
        with (marker.parent / "exit.lock").open("a+b") as lock:
            bridge.lock_file(lock, blocking=False)
            (marker.parent / "exiting").touch()
            time.sleep(30)

atexit.register(_linger)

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
_snapshot = bridge.Workspace.apply_snapshot
_note = bridge.Workspace.note_busy_request
_changes = bridge.Workspace.changes
_answer = bridge.Workspace._wait_answer
_status = bridge.Workspace._status
_close = bridge.Workspace.close
_archive = bridge.Workspace.archive

def _full_disk(self, connection, source):
    if source == 'return 987' and (Path.cwd() / 'disk-full').exists():
        import sqlite3
        (Path.cwd() / 'archive-failed').touch()
        raise sqlite3.OperationalError('database or disk is full')
    return _archive(self, connection, source)

def _delayed_close(self):
    if (self.state / 'slow-close').exists():
        import time
        (self.state / 'closing').touch()
        time.sleep(5.5)
        (self.state / 'finished-close').touch()
    return _close(self)

def _select(self, place):
    if (self.state / 'many').exists():
        if (self.state / 'probed').exists():
            return dict(changes=[])
        return dict(changes=[dict(path=f'S/M{{i}}.luau') for i in range(201)])
    return _changes(self, place)

def _wait(self, place, paths, *options):
    answer = _answer(self, place, paths, *options)
    if (self.state / 'many').exists() and not (self.state / 'probed').exists():
        answer['done'] = False
        (self.state / 'probed').touch()
    return answer

def _published(self, *args, **kwargs):
    if (self.state / 'crash-on-status').exists():
        os._exit(78)
    if (self.state / 'joining').exists():
        from . import bridge_recovery
        bridge_recovery._all_elsewhere = lambda *a: (self.state / 'elsewhere').exists()
        self.reconnect_status['main'] = dict(state='joining', observer_pid=72, evidence=(1,))
    return _status(self, *args, **kwargs)

def _note_busy(self, action, payload):
    _note(self, action, payload)
    (self.state / ('busy-' + payload['session'])).touch()

def _apply(self, *args, **kwargs):
    if (self.state / 'delay').exists():
        import time
        time.sleep(float((self.state / 'delay').read_text()))
    return _snapshot(self, *args, **kwargs)

def _receive(self, action, payload, *args):
    if action == '/snapshot/finish' and (self.state / 'hold-finish').exists():
        import time
        (self.state / 'finishing').touch()
        until = time.monotonic() + 8
        while (self.state / 'hold-finish').exists() and time.monotonic() < until:
            time.sleep(0.01)
    result = _original(self, action, payload, *args)
    marker = self.state / 'crash'
    # A busy answer ran nothing: the next request is the one to lose.
    if marker.exists() and result and not result.get('retry'):
        marker.unlink()
        os._exit(77)
    return result

def _probe(self, payload, client=None):
    (self.state / 'waiting').touch()
    return None

def _closed(self, place, session, epoch):
    told = self.state / 'closed.part'
    told.write_text(f'{{place}} {{session}} {{epoch}}')
    told.replace(self.state / 'closed')

bridge.Workspace.try_receive = _receive
bridge.Workspace.close = _delayed_close
bridge.Workspace.archive = _full_disk
bridge.Workspace.apply_snapshot = _apply
bridge.Workspace.changes = _select
bridge.Workspace._wait_answer = _wait
bridge.Workspace._status = _published
bridge.Workspace.note_busy_request = _note_busy
bridge.Workspace.poll_probe = _probe
bridge.Workspace.poll_closed = _closed
""", encoding="utf-8")


@unittest.skipUnless(CORE, "Build sw_core or set SW_CORE_TEST_BINARY")
class LegacyHelperContracts(RustServer, unittest.TestCase):
    auto_sync = False
    request = URLContracts.request

    def test_older_python_package_cannot_offer_instance_routes(self):
        self.package = Path(self.enterContext(tempfile.TemporaryDirectory()))
        instrument_package(self.package)
        with (self.package / "studioworkflow/__init__.py").open("a", encoding="utf-8") as init:
            init.write('bridge.ROUTES = ["poll", "wait", "wake"]\n')
        URLContracts.setUp(self)
        self.assertNotIn("instances", self.request("/health?status=0")[1]["routes"])
        start = self.post("/snapshot/start", protocol=3, snapshot_id="edit", count=0,
                          capabilities=["poll", "instances", "instance_clone"])
        self.assertEqual(start["capabilities"], ["poll"])
        self.assertEqual(self.request("/instance/request", {})[0], 409)


@unittest.skipUnless(CORE, "Build sw_core or set SW_CORE_TEST_BINARY")
class LockedSaveContracts(RustServer, unittest.TestCase):
    auto_sync = True
    request = URLContracts.request
    snapshot = URLContracts.snapshot
    record = URLContracts.record

    def test_disk_full_during_archive_retries_the_save_once_space_returns(self):
        self.package = Path(self.enterContext(tempfile.TemporaryDirectory()))
        instrument_package(self.package)
        URLContracts.setUp(self)
        self.snapshot(protocol=3)
        full = self.package / "disk-full"
        full.touch()
        save(self.workspace.work_file("main", self.path), "return 987")
        deadline = time.monotonic() + 5
        while not (self.package / "archive-failed").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((self.package / "archive-failed").exists())
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM operations").fetchone()[0], 0)
        full.unlink()
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            with self.workspace.connect() as db:
                if db.execute("SELECT 1 FROM operations WHERE state='queued'").fetchone():
                    break
            time.sleep(0.02)
        else:
            self.fail("save never queued after disk recovery")
        self.assertEqual([op["source"] for op in self.post("/heartbeat", protocol=3)["operations"]], ["return 987"])
        self.assertEqual(self.post("/heartbeat", protocol=3)["operations"], [])

    def test_editor_unlock_without_a_second_save_retries_before_the_safety_scan(self):
        self.package = Path(self.enterContext(tempfile.TemporaryDirectory()))
        instrument_package(self.package)
        URLContracts.setUp(self)
        self.snapshot(protocol=3)
        lock = self.package / "locked"
        lock.touch()
        save(self.workspace.work_file("main", self.path), "return 123")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.workspace.connect() as db:
                if db.execute("SELECT 1 FROM autosync WHERE place='main' AND path=? AND state='blocked'",
                              (self.path,)).fetchone():
                    break
            time.sleep(0.02)
        else:
            self.fail("the helper did not observe the locked file")
        lock.unlink()  # Outside the watched workspace.
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            with self.workspace.connect() as db:
                if db.execute("SELECT 1 FROM operations WHERE state='queued'").fetchone():
                    break
            time.sleep(0.02)
        else:
            self.fail("no retry before the safety scan")
        self.assertEqual([op["source"] for op in self.post("/heartbeat", protocol=3)["operations"]], ["return 123"])


@unittest.skipUnless(CORE, "Build sw_core or set SW_CORE_TEST_BINARY")
class HelperContracts(RustServer, unittest.TestCase):
    auto_sync = False
    request = URLContracts.request
    snapshot = URLContracts.snapshot
    record = URLContracts.record

    def setUp(self):
        self.package = Path(self.enterContext(tempfile.TemporaryDirectory()))
        instrument_package(self.package)
        URLContracts.setUp(self)

    def test_helper_ignoring_eof_is_reaped_before_exit(self):
        (self.package / "linger").touch()
        self.assertEqual(self.request("/health")[0], 200)
        self.stop_bridge()
        self.assertTrue((self.package / "exiting").exists())
        # Windows can free the locks of a killed process a moment later. A helper left behind keeps this one for 30 s.
        deadline = time.monotonic() + 5
        with (self.package / "exit.lock").open("r+b") as lock:
            while True:
                try:
                    lock_file(lock, blocking=False)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)

    def test_omitted_wait_paths_are_frozen_before_truncation(self):
        (self.workspace.state / "many").touch()
        with ThreadPoolExecutor(max_workers=1) as executor:
            wait = executor.submit(self.request, "/wait", dict(place="main", flush=False, timeout_seconds=4))
            self.marker("probed")
            self.request("/wake", {"place": "main"})
            code, body = wait.result(timeout=30)
        self.assertEqual(code, 200)
        self.assertNotIn("_wait_paths", body)
        self.assertEqual((len(body["files"]), body["files_omitted"]), (200, 1))
        self.assertEqual(body["counts"]["blocked"], 201)

    def test_health_checks_other_editors_again_at_each_read(self):
        (self.workspace.state / "joining").touch()
        for elsewhere in (False, True):
            if elsewhere:
                (self.workspace.state / "elsewhere").touch()
            before = time.time()
            info = self.request("/health")[1]["status"]["main"]["auto_reconnect"]
            self.assertEqual((info["observer_pid"], info["studio_elsewhere"]), (72, elsewhere))
            self.assertGreaterEqual(info["studios_checked_at"], before)
            self.assertNotIn("evidence", info)

    def test_slow_snapshot_cannot_queue_a_second_places_heartbeat_behind_it(self):
        self.snapshot(place=2, protocol=3)
        hold = self.workspace.state / "hold-finish"
        hold.touch()
        with ThreadPoolExecutor(max_workers=1) as executor:
            finish = executor.submit(self.snapshot, place=1, protocol=3)
            try:
                self.marker("finishing")
                fields = dict(place=2, protocol=3, capabilities=[], request_id="during-finish")
                self.assertEqual(URLContracts.post(self, "/heartbeat", **fields),
                                 {"ok": True, "retry": True, "retry_after_seconds": 0.2})
                self.assertFalse(finish.done())
                self.marker("busy-observer-2")
                with self.workspace.connect() as db:
                    self.assertIsNone(db.execute(
                        "SELECT 1 FROM request_results WHERE request_id='during-finish'").fetchone())
            finally:
                hold.unlink(missing_ok=True)
            finish.result(timeout=30)
        self.assertEqual(self.post("/heartbeat", **fields)["operations"], [])

    def test_snapshot_finish_outlives_both_old_deadlines(self):
        self.post("/snapshot/start", epoch=1, protocol=3, count=0, snapshot_id="slow")
        (self.workspace.state / "delay").write_text("17")  # they were 10 s in the worker and 15 s in the helper
        payload = dict(place_id=1, session="observer-1", protocol_version=3, mode="Edit",
                       epoch=1, request_id="finish", snapshot_id="slow")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=35)
        try:
            status, answer = self.request("/snapshot/finish", payload, conn=conn)
        finally:
            conn.close()
        self.assertEqual(status, 200)
        self.assertEqual(answer["scripts"], 0)

    def test_lost_helper_reply_does_not_reissue_operation(self):
        self.snapshot(protocol=3)
        save(self.workspace.work_file("main", self.path), "return 9")
        job = self.workspace.queue_apply("main", self.path)
        (self.workspace.state / "crash").touch()
        payload = {"place_id": 1, "session": "observer-1", "mode": "Edit", "epoch": 1,
                   "protocol_version": 3, "request_id": "once", "operation_limit": 2}

        def heartbeat(**fields):
            return self.resend(lambda: self.request("/heartbeat", dict(payload, **fields)),
                               lambda reply: reply[1].get("retry") is True)

        self.assertEqual(heartbeat()[0], 503)
        self.assertEqual(self.request("/health?status=0")[0], 200)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM operations WHERE id=?", (job["id"],)).fetchone()[0],
                             "delivered")
        self.assertEqual(heartbeat(request_id="second")[1]["operations"], [])
        self.assertEqual(heartbeat()[1]["operations"][0]["id"], job["id"])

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
