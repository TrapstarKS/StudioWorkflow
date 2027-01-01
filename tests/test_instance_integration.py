"""Real MCP tools, HTTP bridge and index. Only the editors are simulated."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import http.client
from http.server import BaseHTTPRequestHandler
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import loopback
from studioworkflow import bridge, bridge_ports, mcp, mcp_plugin, mcp_route, studio_lifecycle


LIMIT = 30
PATH = "Workspace.Door"
EDIT = {"path": PATH, "properties": {"Anchored": True}}
CHANGED = {"path": PATH, "changed": ["Anchored"], "unverified_properties": [], "undo_step": True}


def message(tool, **arguments):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": {"place": "main", **arguments}}}


class EditorCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        settings = self.root / "studio-workflow.json"
        config = {"version": 1, "installation_id": "0123456789abcdef", "port": 30900,
                  "minimum_observer_protocol": 3, "auto_sync": True, "places": {"main": {"place_id": 1}}}
        settings.write_text(json.dumps(config), encoding="utf-8")
        self.ws = bridge.Workspace(self.root)
        self.addCleanup(self.ws.close)
        self.ws.config["port"] = 0
        self.server = bridge.make_server(self.ws)
        self.ws.config["port"] = self.server.server_port
        settings.write_text(json.dumps({**config, "port": self.server.server_port}), encoding="utf-8")
        self.requests = []
        self.submitted = threading.Condition()
        self.drop = lambda path, answer: False
        handler = self.server.RequestHandlerClass
        send = handler.respond

        def respond(client, code, answer):
            if client.path == "/instance/request":
                with self.submitted:
                    self.requests.append(answer)
                    self.submitted.notify_all()
            if self.drop(client.path, answer):
                return False
            return send(client, code, answer)

        handler.respond = respond
        self.serve(self.server)
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.numbers = itertools.count(1)
        self.session, self.epoch = "plugin-a", 1
        self.enterContext(patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(patch.dict(mcp.LIVE_EDITS, clear=True))
        self.enterContext(patch.object(bridge_ports, "studio_client", return_value=None))
        self.enterContext(patch.object(mcp_route, "studio_running", return_value=False))
        for module, name in ((mcp, "spawn"), (mcp, "saved_place"), (mcp.Game, "studio")):
            blocked = self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))
            self.addCleanup(blocked.assert_not_called)
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=2))

    def serve(self, server):
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def post(self, route, *, status=200, **fields):
        body = dict(place_id=1, session=self.session, epoch=self.epoch, mode="Edit",
                    protocol_version=3, request_id=str(next(self.numbers))) | fields
        headers = {"X-Studio-Workflow-Key": self.ws.key, "Content-Type": "application/json"}
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=LIMIT)) as client:
            client.request("POST", route, json.dumps(body), headers)
            response = client.getresponse()
            answer = json.load(response)
        self.assertEqual(response.status, status, answer)
        if status == 200:
            self.assertIs(answer.get("ok"), True, answer)
            self.assertNotIn("retry", answer)
        return answer

    def snapshot(self, *, instances=True, clone=False):
        snapshot = f"{self.session}-snap{next(self.numbers)}"
        requested = ["instances", "poll"] if instances else []
        if clone:
            requested.append("instance_clone")
        capabilities = {"capabilities": requested} if requested else {}
        result = self.post("/snapshot/start", snapshot_id=snapshot, count=0, **capabilities)
        accepted = result.get("capabilities", [])
        self.assertIs("instances" in accepted, instances)
        self.assertIs("instance_clone" in accepted, instances and clone)
        self.clone = "instance_clone" in accepted
        self.post("/snapshot/finish", snapshot_id=snapshot)

    def heartbeat(self, **fields):
        if self.clone:
            fields.setdefault("instance_clone", True)
        reply = self.post("/heartbeat", instances=True, **fields)
        job = reply.get("instance_request")
        if job:
            self.assertIs(reply["complete"], True)
            self.assertEqual((reply["epoch"], job["session"], job["epoch"]), (self.epoch, self.session, self.epoch))
            self.assertEqual((job["place_id"], job["payload"]["place_id"]), (1, "1"))
            if job["payload"]["writes"]:
                self.assertIs(reply["outbound_paused"], False)
        return job

    def finish(self, job, result=CHANGED):
        self.post("/instance/result", id=job["id"], reply={"ok": True, "result": result})

    def call(self, tool, **arguments):
        return mcp.handle(self.game, message(tool, **arguments))

    def worker(self, tool, **arguments):
        # Each client has a separate MCP process and reuses the same JSON-RPC id.
        command = [sys.executable, "-m", "studioworkflow.mcp", "--worker", "--root", str(self.root)]
        answer = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=LIMIT,
                                input=json.dumps(message(tool, **arguments)) + "\n", text=True, encoding="utf-8",
                                env={**os.environ, "STUDIOWORKFLOW_ROOT": str(self.root)})
        self.assertEqual(answer.returncode, 0, answer.stderr)
        return json.loads(answer.stdout)["result"]

    def start(self, tool, *, isolated=False, **arguments):
        expected = len(self.requests) + 1
        future = self.pool.submit(self.worker if isolated else self.call, tool, **arguments)

        def ended(_):
            with self.submitted:
                self.submitted.notify_all()

        future.add_done_callback(ended)
        self.queued(future, expected)
        return future

    def queued(self, future, count):
        with self.submitted:
            self.assertTrue(self.submitted.wait_for(lambda: len(self.requests) >= count or future.done(), LIMIT))
        if len(self.requests) < count:
            self.fail(f"Request {count} did not reach the plugin queue: {future.result(LIMIT)}")
        self.assertEqual(self.requests[count - 1].get("state"), "queued", self.requests)

    def answer(self, reply):
        self.assertFalse(reply.get("isError"), reply)
        return json.loads(reply["content"][0]["text"])

    def refused(self, reply, code):
        self.assertTrue(reply.get("isError"), reply)
        self.assertEqual(reply["_meta"]["code"], code, reply)
        if code == "delivery_unknown":
            self.assertIs(reply["_meta"]["retry_safe"], False)

    def unsent(self, reply):
        self.assertTrue(reply.get("isError"), reply)
        self.assertIn("Nothing was sent.", reply["content"][0]["text"])

    def connect(self, connection):
        result = self.answer(self.call("connect", rebuild=False))
        self.assertTrue(result["connected"] and result["already_running"], result)
        self.assertEqual(result["connection"], connection)
        backend = "plugin" if connection == "studio-plugin" else "observer"
        self.assertEqual(result["routes"]["operations"]["write"]["backend"], backend)
        self.assertIs(result["instance_api"], backend == "observer")
        return result["edit_session"]

    @contextmanager
    def observer(self, respond, number=1):
        observed, errors = [], []

        class Observer(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                observed.append(request)
                try:
                    answer = respond(request)
                except Exception as error:
                    errors.append(error)  # an exception on this thread could look like a lost reply
                    return
                if answer is None:
                    return
                body = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = loopback.Server(("127.0.0.1", 0), Observer)
        self.serve(server)
        status = self.ws.state / "tc-main.json"
        lock = self.ws.state / "tc-main.observer.lock"
        with lock.open("a+b") as handle, patch.object(mcp, "process_matches", return_value=True):
            bridge.lock_file(handle)
            self.session = f"tc2a1234-s{number}"
            record = dict(alias="main", place_id=1, state="live", mode="edit", pid=42, lifetime_lock=True,
                          session=self.session, epoch=self.epoch, started=1.0, updated=time.time(),
                          api_port=server.server_port)
            status.write_text(json.dumps(record), encoding="utf-8")
            self.snapshot(instances=False)
            yield observed
            if errors:
                raise errors[0]
            self.post("/disconnect")
            status.write_text(json.dumps({**record, "state": "handed-over-to-studio"}), encoding="utf-8")


class InstanceIntegration(EditorCase):
    def test_one_connection_follows_the_observer_to_studio_and_back(self):
        def written(_):
            return {"path": PATH, "local_ok": True, "server_confirmed": False,
                    "delivery": {"status": "sent", "retry_safe": False}}

        with self.observer(written) as before:
            first = self.connect("team-create-observer")
            self.assertEqual(self.answer(self.call("set_properties", expect=first, **EDIT))["source"], "observer")
        self.session = "plugin-a"
        self.snapshot()
        studio = self.connect("studio-plugin")
        self.refused(self.call("set_properties", expect=first, **EDIT), "editor_differs")
        self.assertEqual(self.requests, [])
        pending = self.start("set_properties", expect=studio, **EDIT)
        self.finish(self.heartbeat())
        self.assertEqual(self.answer(pending.result(LIMIT))["source"], "plugin")
        self.post("/disconnect", unloaded=True)
        with self.observer(written, number=2) as after:
            latest = self.connect("team-create-observer")
            self.assertNotEqual(first, latest)
            for former in (studio, first):
                self.refused(self.call("set_properties", expect=former, **EDIT), "editor_differs")
            self.assertEqual(self.answer(self.call("set_properties", **EDIT))["source"], "observer")
        self.assertEqual([request["op"] for request in before + after], ["set", "set"])
        self.assertEqual(len(self.requests), 1)

    def test_play_retires_a_queued_edit_until_a_fresh_inventory(self):
        self.snapshot()
        first = self.connect("studio-plugin")
        pending = self.start("set_properties", **EDIT)
        for self.epoch, mode, state in ((2, "Play", "play"), (3, "Edit", "refreshing")):
            self.assertIsNone(self.heartbeat(mode=mode))
            result = self.answer(self.call("connect", rebuild=False))
            self.assertEqual((result["connected"], result["edit_state"]), (True, state))
            self.assertNotIn("edit_session", result)
            self.refused(self.call("set_properties", **EDIT), result["edit_refusal"]["code"])
        self.unsent(pending.result(LIMIT))
        self.snapshot()
        self.assertIsNone(self.heartbeat())
        self.refused(self.call("set_properties", expect=first, **EDIT), "editor_differs")
        self.assertEqual(len(self.requests), 1)
        renewed = self.connect("studio-plugin")
        self.assertNotEqual(first, renewed)
        pending = self.start("set_properties", expect=renewed, **EDIT)
        self.finish(self.heartbeat())
        self.assertEqual(self.answer(pending.result(LIMIT))["delivery"]["status"], "applied_in_studio")

    def test_a_delivered_edit_cannot_cross_a_disconnect_even_when_the_old_reply_arrives(self):
        self.snapshot()
        pending = self.start("set_properties", **EDIT)
        job = self.heartbeat()
        self.post("/disconnect")
        self.session = "plugin-b"
        self.snapshot()
        self.post("/instance/result", session="plugin-a", id=job["id"], reply={"ok": True, "result": CHANGED},
                  status=409)
        self.refused(pending.result(LIMIT), "delivery_unknown")
        self.assertIsNone(self.heartbeat())
        self.assertEqual(len(self.requests), 1)
        pending = self.start("instances", action="get", path=PATH, properties=["Anchored", "Missing"])
        job = self.heartbeat()
        self.assertEqual((job["session"], job["payload"]["op"], job["payload"]["writes"]), ("plugin-b", "get", False))
        self.finish(job, {"path": PATH, "properties": {"Anchored": True}, "missing": ["Missing"]})
        result = self.answer(pending.result(LIMIT))
        self.assertEqual((result["source"], result["age_seconds"]), ("plugin", 0))
        self.assertEqual(result["properties"], {"Anchored": True, "Missing": None})

    def test_pinned_plugin_is_unavailable_after_a_legacy_snapshot(self):
        self.snapshot()
        self.snapshot(instances=False)
        with patch.object(mcp_route, "studio_running", return_value=True):
            for name, fields in (("get_instance", {"path": PATH}), ("set_properties", EDIT)):
                self.refused(self.call(name, backend="plugin", **fields), "plugin_unavailable")
        self.assertFalse(self.requests)
        self.assertIsNone(self.heartbeat())

    def test_a_close_that_starts_while_an_edit_is_queued_prevents_delivery(self):
        self.snapshot()
        pending = self.start("set_properties", **EDIT)
        with studio_lifecycle.operation(self.game, "main", "close"):
            job = self.heartbeat()
        if job:
            self.finish(job)
            self.fail("The plugin received an edit during close")
        self.unsent(pending.result(LIMIT))
        self.assertIsNone(self.heartbeat())

    def test_a_completed_reply_from_the_previous_inventory_cannot_confirm_an_edit(self):
        self.snapshot()
        seen, release = threading.Event(), threading.Event()

        def hold_status(path, answer):
            if path == "/instance/status" and answer.get("state") == "completed":
                seen.set()
                release.wait(LIMIT)
            return False

        self.drop = hold_status
        with patch.object(mcp_plugin, "POLL_SECONDS", LIMIT):
            pending = self.start("set_properties", **EDIT)
            self.finish(self.heartbeat())
            try:
                self.assertTrue(seen.wait(LIMIT))
                self.snapshot()  # Same session and epoch, new inventory.
            finally:
                release.set()
            self.refused(pending.result(LIMIT), "delivery_unknown")
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.heartbeat())

    def test_losing_the_queue_ack_uses_status_without_a_second_enqueue(self):
        self.snapshot()
        self.drop = lambda path, answer: path == "/instance/request"
        pending = self.start("set_properties", **EDIT)
        self.finish(self.heartbeat())
        self.assertEqual(self.answer(pending.result(LIMIT))["source"], "plugin")
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.heartbeat())

    def test_losing_the_completed_reply_is_unknown_without_a_second_write(self):
        self.snapshot()
        self.drop = lambda path, answer: path == "/instance/status" and answer.get("state") == "completed"
        with patch.object(mcp_route, "studio_running", return_value=True):
            pending = self.start("set_properties", **EDIT)
            job = self.heartbeat()
            self.finish(job)
            reply = pending.result(LIMIT)
        self.refused(reply, "delivery_unknown")
        self.assertEqual(reply["_meta"]["instance_request_id"], job["id"])
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.heartbeat())

    def test_a_batch_missing_the_changed_path_is_unknown(self):
        self.snapshot()
        pending = self.start("set_properties", edits=[EDIT])
        job = self.heartbeat()
        self.finish(job, {"results": [{"ok": True, "result": {}}]})
        reply = pending.result(LIMIT)
        self.refused(reply, "delivery_unknown")
        self.assertEqual(reply["_meta"]["instance_request_id"], job["id"])
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.heartbeat())

    def test_two_mcp_processes_share_one_queue_but_never_an_answer(self):
        self.snapshot()
        session = self.connect("studio-plugin")
        edits = [dict(path=PATH, properties={"Anchored": value}, if_properties={"Anchored": False})
                 for value in (True, False)]
        first, second = [self.start("set_properties", isolated=True, backend="plugin", expect=session, **edit)
                         for edit in edits]
        job = self.heartbeat()
        self.assertEqual(job["payload"]["properties"], edits[0]["properties"])
        self.assertIsNone(self.heartbeat())
        self.finish(job)
        other = self.heartbeat()
        self.assertNotEqual(job["id"], other["id"])
        self.assertEqual(other["payload"]["properties"], edits[1]["properties"])
        self.assertEqual(other["payload"]["if_properties"], {"Anchored": False})
        declined = {"ok": False, "error": "Anchored changed", "restored": True}
        self.post("/instance/result", id=other["id"], reply=declined)
        self.assertEqual(self.answer(first.result(LIMIT))["source"], "plugin")
        refusal = second.result(LIMIT)
        self.assertTrue(refusal["isError"])
        self.assertIn("Anchored changed", refusal["content"][0]["text"])
        self.assertEqual(len(self.requests), 2)
        self.assertIsNone(self.heartbeat())

    def test_apply_creates_once_and_confirms_the_observed_source(self):
        self.snapshot()
        path, source = "ReplicatedStorage/A.luau", "return 'á'\n"
        bridge.atomic_write(self.ws.work_file("main", path), source)
        pending = self.start("apply", paths=[path], create=True)
        parent = self.heartbeat()
        self.assertEqual((parent["payload"]["op"], parent["payload"]["path"]), ("get", ["ReplicatedStorage"]))
        self.finish(parent, {"path": "ReplicatedStorage", "name": "ReplicatedStorage", "class": "ReplicatedStorage",
                             "properties": {}})
        self.queued(pending, 2)
        child = self.heartbeat()
        self.assertEqual((child["payload"]["op"], child["payload"]["path"]), ("get", ["ReplicatedStorage", "A"]))
        self.post("/instance/result", id=child["id"], reply={
            "ok": False, "error": 'ReplicatedStorage has no child named "A"', "restored": True})
        self.queued(pending, 3)
        job = self.heartbeat()
        payload = job["payload"]
        self.assertEqual((payload["op"], payload["writes"], payload["source"]), ("create", True, source))
        self.finish(job, {"path": "ReplicatedStorage.A", "name": "A", "class": "ModuleScript", "undo_step": True})
        self.post("/changes", scripts=[{"path": path, "source": source, "instance_path": "ReplicatedStorage.A",
                                       "sync_status": "Bridge", "metadata": {"instance_id": "fixture-1",
                                                                           "class": "ModuleScript"}}])
        result = self.answer(pending.result(LIMIT))
        self.assertEqual((result["ok"], result["source"], result["counts"]), (True, "plugin", {"created": 1}))
        file, = result["files"]
        self.assertEqual((file["path"], file["state"], file["confirmed"]), (path, "created", True))
        self.assertEqual(len(self.requests), 3)
        self.assertIsNone(self.heartbeat())


if __name__ == "__main__":
    unittest.main()
