"""StudioMCP and Darwin process identity with synthetic streams and mocked OS calls."""

import ctypes
import errno
import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import installation, mac_process, studio


class DiscoveryTest(unittest.TestCase):
    def test_system_then_user_app_only_and_executable(self):
        app = "/Applications/RobloxStudio.app/Contents/MacOS/StudioMCP"
        home = "/Users/João da Silva"
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(studio.posixpath, "expanduser", return_value=home + "/Applications"), \
                mock.patch.object(studio.posixpath, "realpath", side_effect=lambda path: path) as resolve, \
                mock.patch.object(os.path, "isfile", return_value=True) as exists, \
                mock.patch.object(os, "access", return_value=True) as access:
            self.assertEqual(studio.studio_mcp_command(), [app])
            access.assert_called_once_with(app, os.X_OK)
            access.side_effect = lambda path, mode: path.startswith(home)
            self.assertEqual(studio.studio_mcp_command(), [home + app])
            resolve.side_effect = lambda path: "/game/tool" if path.endswith("StudioMCP") else path
            self.assertIsNone(studio.studio_mcp_command())
            exists.return_value = False
            self.assertIsNone(studio.studio_mcp_command())
            self.assertEqual({call.args[0] for call in exists.call_args_list}, {app, home + app})

    def test_windows_uses_registered_absolute_launcher_and_no_shell_path_interpolation(self):
        local = r"C:\Users\José & Ana\AppData\Local"
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows", "LOCALAPPDATA": "."}), \
                mock.patch.object(installation, "local_app_data", return_value=local), \
                mock.patch.object(os.path, "isfile", return_value=True) as exists, \
                mock.patch.object(studio, "_cancel_windows_io"), \
                mock.patch.object(subprocess, "Popen") as launch:
            command = studio.studio_mcp_command()
            self.assertEqual(command[-1], local + r"\Roblox\mcp.bat")
            launch.return_value.stdout = io.BytesIO()
            client = studio.StudioMCP(command)
            client.close()
            self.assertEqual(launch.call_args.args[0], [r"C:\Windows\System32\cmd.exe", "/d", "/c", r".\mcp.bat"])
            self.assertEqual(launch.call_args.kwargs["cwd"], local + r"\Roblox")
            exists.return_value = False
            self.assertIsNone(studio.studio_mcp_command())
            self.assertEqual(exists.call_count, 2)


def line(**message):
    return (json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode()


INIT = line(id=1, result={"protocolVersion": "2025-06-18"})
NOTICE = line(method="notifications/progress", params={})


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.launch = self.enterContext(mock.patch.object(subprocess, "Popen"))
        self.process = self.launch.return_value
        self.process.wait.return_value = 0
        self.enterContext(mock.patch.object(studio, "_cancel_windows_io"))

    def client(self, data):
        self.process.stdout = io.BytesIO(data)
        client = studio.StudioMCP(["mock"])
        self.addCleanup(client.close)
        client.reader.join(1)
        self.assertFalse(client.reader.is_alive())
        return client

    def test_normal_handshake_notifications_unrelated_id_and_idempotent_exit(self):
        client = self.client(INIT + NOTICE + line(id=9, result={}) +
                             line(id=2, result={"structuredContent": {"studios": []}}))
        with client as proxy:
            self.assertEqual(proxy.call_tool("list_roblox_studios", {}), {"studios": []})
        client.close()
        methods = [json.loads(call.args[0])["method"] for call in self.process.stdin.write.call_args_list]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/call"])
        self.assertTrue(self.process.stdout.closed)
        self.process.stdin.close.assert_called_once()
        self.process.wait.assert_called_once_with(timeout=client.CLOSE_WAIT)
        self.process.terminate.assert_not_called()

    def test_handshake_error_reaps_only_its_child(self):
        client = self.client(line(id=1, error={"code": -32603, "message": "not ready"}))
        self.process.wait.side_effect = [subprocess.TimeoutExpired("mock", 1),
                                         subprocess.TimeoutExpired("mock", 1), -1]
        with self.assertRaisesRegex(studio.StudioMCPError, "not ready"):
            client.__enter__()
        self.assertTrue(client.closed)
        self.assertEqual(self.process.wait.call_count, 3)
        self.process.terminate.assert_called_once_with()
        self.process.kill.assert_called_once_with()

    def test_initialized_write_failure_cleans_up(self):
        client = self.client(INIT)
        self.process.stdin.flush.side_effect = [None, BrokenPipeError()]
        with self.assertRaisesRegex(RuntimeError, "failed to send"):
            client.__enter__()
        self.process.wait.assert_called_once()
        self.assertFalse(client.writer.is_alive())

    def test_total_deadline_even_with_messages_ready(self):
        client = self.client((NOTICE + line(id=9, result={})) * 5)
        clock = SimpleNamespace(monotonic=lambda: 10 - len(client.lines))
        client.timeout = 2
        with mock.patch.object(studio, "time", clock), mock.patch.object(client, "send"), \
                self.assertRaisesRegex(TimeoutError, "tools/list"):
            client.request("tools/list", {})
        self.assertTrue(client.closed)
        self.process.wait.assert_called_once()

    def test_blocked_stdin_has_a_deadline_and_shutdown_waits_are_bounded(self):
        client = self.client(NOTICE)
        writer = mock.Mock(ident=123)
        writer.is_alive.return_value = True
        with mock.patch.object(studio.threading, "Thread", return_value=writer), \
                self.assertRaisesRegex(TimeoutError, "sending"):
            client.request("tools/list", {})
        self.assertTrue(client.closed)
        self.assertEqual(writer.join.call_count, 2)
        self.assertEqual(writer.join.call_args.args, (client.CLOSE_WAIT,))
        self.process.wait.assert_called_once()
        self.process.stdin.close.assert_not_called()

    def test_reader_start_failure_closes_both_pipes(self):
        self.process.stdout = io.BytesIO()
        with mock.patch.object(studio.threading.Thread, "start", side_effect=RuntimeError("cannot start")), \
                self.assertRaisesRegex(RuntimeError, "cannot start"):
            studio.StudioMCP(["mock"])
        self.process.stdin.close.assert_called_once()
        self.assertTrue(self.process.stdout.closed)
        self.process.wait.assert_called_once()

    def test_eof_invalid_framing_json_and_result(self):
        for data, message in ((b"", "EOF"), (b"{", "truncated"), (b"\xff\n", "invalid JSON"),
                              (b"[]\n", "JSON-RPC"), (line(id=1), "Invalid StudioMCP response"),
                              (line(id=1, result=[]), "Invalid StudioMCP result"),
                              (line(id=1, result={"tools": [42]}), "tools list")):
            with self.subTest(message=message):
                client = self.client(data)
                with self.assertRaisesRegex(RuntimeError, message):
                    client.request("tools/list", {})
                self.assertTrue(client.closed)

    def test_oversize_line_queue_and_request_limits(self):
        cases = (("MAX_LINE", 4, NOTICE, "line too long"),
                 ("MAX_QUEUE", 2, NOTICE * 3, "queue limit"),
                 ("MAX_BYTES", len(NOTICE), NOTICE * 2, "queue limit"),
                 ("MAX_LINES", 2, NOTICE * 3, "line limit"))
        for field, limit, data, message in cases:
            with self.subTest(field=field), mock.patch.object(studio.StudioMCP, field, limit):
                client = self.client(data)
                self.assertLessEqual(client.queued_bytes, client.MAX_BYTES)
                self.assertLessEqual(len(client.lines), client.MAX_QUEUE)
                with mock.patch.object(client, "send"), self.assertRaisesRegex(RuntimeError, message):
                    client.request("tools/list", {})
                self.assertTrue(client.closed)

    def test_bad_tool_content_does_not_escape_as_attribute_error(self):
        client = self.client(line(id=1, result={"content": [None]}))
        with self.assertRaisesRegex(RuntimeError, "tool content"):
            client.call_tool("list_roblox_studios", {})


class MacIdentityTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(sys, "platform", "darwin"))
        self.probe = self.enterContext(mock.patch.object(os, "kill"))
        self.lib = self.enterContext(mock.patch.object(mac_process, "_libproc")).return_value
        self.addCleanup(ctypes.set_errno, ctypes.get_errno())

    def info(self, status=2):
        def fill(pid, flavor, arg, pointer, size):
            self.assertEqual((pid, flavor, arg, size), (123, 3, 0, 136))
            info = ctypes.cast(pointer, ctypes.POINTER(mac_process._BSDInfo)).contents
            info.pid, info.status = pid, status
            info.seconds, info.microseconds = 1700000000, 250000
            return size
        self.lib.proc_pidinfo.side_effect = fill

    def test_name_and_unix_start_time_without_a_process_scan(self):
        self.info()

        def path(pid, buffer, size):
            buffer.value = "/Applications/á b/studioworkflow-tc".encode()
            return len(buffer.value)

        self.lib.proc_pidpath.side_effect = path
        self.assertEqual(mac_process.process_identity(123), ("studioworkflow-tc", 1700000000.25))
        self.probe.assert_not_called()
        self.lib.proc_pidpath.side_effect = None
        self.lib.proc_pidpath.return_value = 0
        self.assertEqual(mac_process.process_identity(123), (None, 1700000000.25))

    def test_dead_zombie_and_invalid_pid(self):
        for pid in (0, -1, True, "123", 2 ** 32):
            self.assertIsNone(mac_process.process_identity(pid))
        self.lib.proc_pidinfo.assert_not_called()
        self.info(status=5)
        self.assertIsNone(mac_process.process_identity(123))

        def missing(*args):
            ctypes.set_errno(errno.ESRCH)
            return 0

        self.lib.proc_pidinfo.side_effect = missing
        self.assertIsNone(mac_process.process_identity(123))
        self.probe.assert_not_called()

    def test_denied_identity_keeps_lease_and_missing_process_releases_it(self):
        self.lib.proc_pidinfo.return_value = 0
        self.probe.side_effect = PermissionError()
        self.assertEqual(mac_process.process_identity(123), (None, None))
        self.probe.assert_called_once_with(123, 0)
        self.probe.side_effect = ProcessLookupError()
        self.assertIsNone(mac_process.process_identity(123))
        self.lib.proc_pidpath.assert_not_called()
