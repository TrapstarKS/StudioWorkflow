import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from studioworkflow.bridge import Workspace, WorkspaceUnavailable, atomic_write, make_server, read_text


class MultiWorkspaceTest(unittest.TestCase):
    path = "ReplicatedStorage/Fixture.luau"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.client = build_opener(ProxyHandler({}))
        self.request_sequence = 0

    def workspace(self, name, place_id=1):
        root = self.root / name
        root.mkdir()
        (root / "studio-workflow.json").write_text(json.dumps({
            "version": 1, "installation_id": f"{place_id:016x}", "port": 8647,
            "places": {"main": {"place_id": place_id}},
        }), encoding="utf-8")
        workspace = Workspace(root)
        workspace.config["port"] = 0
        return workspace

    def server(self, workspace, *, start=False):
        server = make_server(workspace)
        self.addCleanup(server.server_close)
        if start:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(server.shutdown)
        return server

    def http(self, server, workspace, route, payload=None, *, key=None):
        headers = {"X-Studio-Workflow-Key": workspace.key if key is None else key}
        body = json.dumps(payload).encode() if payload is not None else None
        url = f"http://127.0.0.1:{server.server_port}{route}"
        with self.client.open(Request(url, data=body, headers=headers), timeout=30) as response:
            return json.load(response)

    def post(self, server, workspace, route, **fields):
        self.request_sequence += 1
        payload = {
            "place_id": workspace.config["places"]["main"]["place_id"],
            "session": "same-observer-session", "epoch": 0, "mode": "Edit",
            "protocol_version": 3, "request_id": f"request-{self.request_sequence}",
            **fields,
        }
        return self.http(server, workspace, route, payload)

    def record(self, source):
        return {"path": self.path, "source": source, "instance_path": "ReplicatedStorage.Fixture",
                "metadata": {"instance_id": "same-script-identity"}, "sync_status": "Bridge"}

    def snapshot(self, server, workspace, source):
        self.post(server, workspace, "/snapshot/start", count=1, snapshot_id="same-snapshot")
        self.post(server, workspace, "/snapshot/batch", scripts=[self.record(source)], snapshot_id="same-snapshot")
        self.post(server, workspace, "/snapshot/finish", snapshot_id="same-snapshot")

    def test_http_workspaces_isolate_sources_credentials_and_operation_queues(self):
        first = self.workspace("first", 1)
        second = self.workspace("second", 2)
        first_server = self.server(first, start=True)
        second_server = self.server(second, start=True)
        self.assertNotEqual(first.key, second.key)
        self.snapshot(first_server, first, "return 'first'\n")
        self.snapshot(second_server, second, "return 'second'\n")
        self.assertEqual(read_text(first.work_file("main", self.path)), "return 'first'\n")
        self.assertEqual(read_text(second.work_file("main", self.path)), "return 'second'\n")

        atomic_write(first.work_file("main", self.path), "return 'first edit'\n")
        atomic_write(second.work_file("main", self.path), "return 'second edit'\n")
        first_operation = first.queue_apply("main", self.path)
        second_operation = second.queue_apply("main", self.path)
        for target, workspace, foreign_key in (
            (first_server, first, second.key), (second_server, second, first.key),
        ):
            for route, payload in (("/health", None), ("/heartbeat", {
                "place_id": workspace.config["places"]["main"]["place_id"],
                "session": "same-observer-session", "epoch": 0, "mode": "Edit",
                "protocol_version": 3, "request_id": "foreign-key",
            })):
                with self.assertRaises(HTTPError) as error:
                    self.http(target, workspace, route, payload, key=foreign_key)
                self.assertEqual(error.exception.code, 401)
                error.exception.close()
        self.assertEqual(first.operation(first_operation["id"])["state"], "queued")
        self.assertEqual(second.operation(second_operation["id"])["state"], "queued")

        first_jobs = self.post(first_server, first, "/heartbeat", request_id="same-heartbeat")["operations"]
        self.assertEqual([job["id"] for job in first_jobs], [first_operation["id"]])
        self.assertEqual(first_jobs[0]["source"], "return 'first edit'\n")
        self.assertEqual(second.operation(second_operation["id"])["state"], "queued")
        foreign_result = self.post(second_server, second, "/operation/result",
                                   id=first_operation["id"], outcome="applied")
        self.assertTrue(foreign_result["terminal"])
        self.assertEqual(first.operation(first_operation["id"])["state"], "delivered")

        second_jobs = self.post(second_server, second, "/heartbeat", request_id="same-heartbeat")["operations"]
        self.assertEqual([job["id"] for job in second_jobs], [second_operation["id"]])
        self.assertEqual(second_jobs[0]["source"], "return 'second edit'\n")
        self.post(first_server, first, "/changes", scripts=[self.record("return 'first edit'\n")])
        self.post(first_server, first, "/operation/result", id=first_operation["id"], outcome="applied")
        self.assertEqual(first.operation(first_operation["id"])["state"], "applied")
        self.assertEqual(second.operation(second_operation["id"])["state"], "delivered")
        self.assertEqual(read_text(second.root / "studio/main/Source" / self.path), "return 'second'\n")
        self.assertEqual(self.post(first_server, first, "/heartbeat")["operations"], [])

    def test_workspace_lock_blocks_another_port_until_server_close(self):
        workspace = self.workspace("one")
        server = self.server(workspace)
        duplicate = Workspace(workspace.root)
        duplicate.config["port"] = 0
        with self.assertRaisesRegex(WorkspaceUnavailable, "already running for workspace"):
            make_server(duplicate)
        server.server_close()
        replacement = self.server(duplicate)
        server.server_close()
        with self.assertRaises(WorkspaceUnavailable):
            make_server(workspace)
        self.assertGreater(replacement.server_port, 0)

    def test_starting_a_server_does_not_look_up_the_hosts_name(self):
        workspace = self.workspace("one")
        with patch("socket.getfqdn", side_effect=AssertionError("looked up the host's name")):
            server = self.server(workspace, start=True)
        self.assertGreater(server.server_port, 0)
        self.assertTrue(self.http(server, workspace, "/health")["ok"])

    def test_workspace_lock_is_shared_with_another_process(self):
        workspace = self.workspace("one")
        server = self.server(workspace)
        script = """
import sys
from pathlib import Path
from studioworkflow.bridge import Workspace, WorkspaceUnavailable, make_server
workspace = Workspace(Path(sys.argv[1]))
workspace.config['port'] = 0
try:
    server = make_server(workspace)
except WorkspaceUnavailable:
    print('locked')
else:
    server.server_close()
    print('available')
"""
        def probe():
            result = subprocess.run([sys.executable, "-c", script, str(workspace.root)],
                                    cwd=Path(__file__).resolve().parents[1],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout.strip()

        self.assertEqual(probe(), "locked")
        server.server_close()
        self.assertEqual(probe(), "available")

    def test_bind_failure_releases_the_workspace_lock(self):
        first = self.workspace("first", 1)
        occupied = self.server(first)
        second = self.workspace("second", 2)
        second.config["port"] = occupied.server_port
        with self.assertRaises(OSError):
            make_server(second)
        second.config["port"] = 0
        self.assertGreater(self.server(second).server_port, 0)

    def test_compact_status_avoids_metadata_parsing_and_keeps_default_shape(self):
        workspace = self.workspace("one")
        server = self.server(workspace, start=True)
        self.snapshot(server, workspace, "return 'fixture'\n")
        with patch("studioworkflow.bridge.json.loads", wraps=json.loads) as decode:
            status = workspace.status(compact=True)
            # Only the short record of how the list of scripts moved, never the metadata of a script.
            self.assertEqual([call for call in decode.call_args_list if len(call.args[0]) > 200], [])
        self.assertEqual(status, {"main": {"state": "ready"}})
        self.assertEqual(workspace.status("main", compact=True), status)
        self.assertEqual(workspace.status()["main"]["scripts"], 1)


if __name__ == "__main__":
    unittest.main()
