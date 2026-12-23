"""Synthetic Studio replies, disposable bridge state and loopback listeners."""
from http.client import HTTPConnection
import json
import socket
import threading
import unittest
from unittest.mock import Mock, patch

import test_workflow
from studioworkflow import bridge, diagnostics, studio, studio_session


EDIT = "- Current Studio Mode: Edit\r\n- Available DataModels: Edit"
PLAY = "- Current Studio Mode: Play\n- Available DataModels: Client, Server"
ROW = dict(id="a", name="Example (placeId: 7)", placeId=7, pid=42, mode="Edit", state=EDIT)


class StudioListing(unittest.TestCase):
    def test_multiline_matches_the_probe_without_modifying_the_row(self):
        for text, mode, models in ((EDIT, "Edit", {"Edit"}), (PLAY, "Play", {"Client", "Server"})):
            row = dict(ROW, state=text, mode=mode)
            self.assertEqual(studio_session.play_state(row, studio._state_fields(text)), (mode == "Play", models))
            self.assertEqual(row["state"], text)

    def test_refuses_incomplete_duplicate_oversized_or_conflicting_state(self):
        for state in (PLAY, EDIT + "\n- Mode: Edit", EDIT + "\n- Is Playing: true", EDIT + "\n- PID 7",
                      EDIT + "\n" + "x" * 4096, "- Current Studio Mode: Edit\n", "bad\nstate"):
            with self.subTest(state=state[:32]), self.assertRaises(ValueError):
                studio_session.play_state(dict(ROW, state=state), studio._state_fields(EDIT))
        with self.assertRaises(ValueError):
            studio_session.play_state(ROW, studio._state_fields(PLAY))

    def test_embedded_identity_cannot_shadow_the_listing(self):
        for field in ("PID: 43", "Place ID: 9", "Studio ID: b", "Name: Other", "Error: busy"):
            row = dict(ROW, state=EDIT + "\n- " + field)
            with self.subTest(field=field), self.assertRaises(ValueError):
                studio_session.check_identity(row, row, studio._cloud_id)

    def access(self, row):
        client = Mock()
        client.request.return_value = {"tools": [
            {"name": "list_roblox_studios", "inputSchema": {"properties": {}}},
            {"name": "get_studio_state", "inputSchema": {"properties": {"studio_id": {"type": "string"}}}},
        ]}
        client.call_tool.side_effect = [{"studios": [row]}, dict(studio._state_fields(EDIT), name="Example"),
                                        {"studios": [row]}]
        return studio._StudioAccess(client, 7)

    def test_suffix_keeps_pid_title_and_cloud_id_pinned(self):
        access = self.access(ROW)
        access.verify()
        access.check_window(studio._Window(42, 1, 2, "Example - Roblox Studio"))
        for pid, title in ((43, "Example"), (42, "Other")):
            with self.assertRaises(studio._StudioBlocked):
                access.check_window(studio._Window(pid, 1, 2, title + " - Roblox Studio"))
        for suffix in ("8", "07", "0", "7) (placeId: 7", "7 ", "７"):
            with self.subTest(suffix=suffix), self.assertRaises(studio._StudioBlocked):
                self.access(dict(ROW, name=f"Example (placeId: {suffix})")).verify()


class LocalBridge(unittest.TestCase):
    setUp = test_workflow.WorkflowTest.setUp

    def post(self, route, request_id, **fields):
        return self.workspace.receive(route, dict(place_id=1, session="a", mode="Edit", protocol_version=3,
                                                  epoch=0, request_id=request_id) | fields)

    @patch.object(studio, "launch_ages", return_value={})
    def test_diagnostics_are_bounded_and_session_scoped(self, ages):
        for request, code in (("one", ["x"]), ("two", "private-marker"), ("three", "timeout")):
            reply = self.post("/snapshot/start", request, count=0, snapshot_id=request, plugin_transport_error=code)
            info = self.workspace.status("main")["main"]
            self.assertEqual(reply.get("plugin_error_recorded"), True if code == "timeout" else None)
            self.assertNotIn("private-marker", json.dumps(info))
        self.post("/snapshot/start", "four", count=0, snapshot_id="four")
        self.assertEqual(self.workspace.status("main")["main"]["plugin_transport_error"], "timeout")
        self.post("/disconnect", "five")
        self.post("/snapshot/start", "six", session="b", count=0, snapshot_id="six")
        self.assertNotIn("plugin_transport_error", self.workspace.status("main")["main"])

    @patch.object(studio, "launch_ages", return_value={"1": 24})
    def test_launch_is_only_a_hint_and_never_enables_sync(self, ages):
        status = self.workspace.status()
        self.assertEqual(status["main"]["state"], "offline")
        self.assertEqual(status["main"]["plugin_no_contact_seconds"], 24)
        self.assertNotIn("plugin_no_contact_seconds", status["hub"])
        self.assertIn("localhost", diagnostics.studio_fix(self.root, status))

    @patch.object(studio, "launch_ages", return_value={})
    def test_both_loopbacks_share_port_authentication_and_lock(self, ages):
        with bridge.make_server(self.workspace) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            hosts = ["127.0.0.1"]
            if server.ipv6 is not None:
                self.assertEqual(server.ipv6.server_address[:2], ("::1", server.server_port))
                self.assertEqual(server.ipv6.socket.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY), 1)
                hosts.append("::1")
            with self.assertRaises(bridge.WorkspaceUnavailable):
                bridge.make_server(self.workspace)
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                for host in hosts:
                    for key, expected in (("wrong", 401), (self.workspace.key, 200)):
                        client = HTTPConnection(host, server.server_port, timeout=30)
                        try:
                            client.request("GET", "/health", headers={"X-Studio-Workflow-Key": key})
                            response = client.getresponse()
                            self.assertEqual(response.status, expected)
                            response.read()
                        finally:
                            client.close()
            finally:
                server.shutdown()
                thread.join(30)
            self.assertFalse(thread.is_alive())
