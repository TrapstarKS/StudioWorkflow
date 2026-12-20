"""Workspace health probes with disposable files, no listener and no stored key."""

import errno
import http.client
import io
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, mock_open, patch

from studioworkflow import bridge_ports, diagnostics, installation
from studioworkflow.config import CONFIG_NAME, read_config


def file_info(**changes):
    return SimpleNamespace(**{"st_mode": stat.S_IFREG | 0o600, "st_dev": 1, "st_ino": 2, "st_nlink": 1,
                              "st_size": 7, "st_mtime_ns": 3, "st_ctime_ns": 4, **changes})


class HealthFileIdentity(unittest.TestCase):
    def setUp(self):
        self.system = SimpleNamespace(name="nt", fstat=Mock())
        self.enterContext(patch.object(bridge_ports, "os", self.system))
        self.enterContext(patch.object(bridge_ports, "is_link", return_value=False))
        self.lock = self.enterContext(patch.object(bridge_ports, "lock_file"))
        contention = BlockingIOError()
        contention.__cause__ = OSError(errno.EACCES, "contention")
        self.lock.side_effect = contention
        self.state = MagicMock(spec=Path)
        self.workspace = SimpleNamespace(state=self.state)
        self.path = self.state.__truediv__.return_value
        self.path.open = mock_open(read_data=b"sample\n")

    def observe(self, path, opened, *, after_path=None, after_fd=None):
        self.path.lstat.side_effect = [path, after_path or path]
        self.system.fstat.side_effect = [opened, after_fd or opened]

    def assert_accepted(self, path, opened):
        self.observe(path, opened)
        self.assertIs(bridge_ports.bridge_locked(self.workspace), True)
        self.lock.assert_called_with(self.path.open.return_value, blocking=False)
        self.observe(path, opened)
        self.assertEqual(bridge_ports.health_key(self.state), "sample")
        self.path.open.return_value.read.assert_called_with(1027)

    def assert_rejected(self, path, opened, **changes):
        self.observe(path, opened, **changes)
        self.assertIs(bridge_ports.bridge_locked(self.workspace), False)
        self.observe(path, opened, **changes)
        with self.assertRaises(ValueError):
            bridge_ports.health_key(self.state)

    def test_windows_accepts_stable_different_ctimes_with_optional_creation_times(self):
        birth = {"st_birthtime_ns": 6}
        for on_path, on_fd in ((birth, birth), (birth, {}), ({}, birth), ({}, {})):
            with self.subTest(path=on_path, descriptor=on_fd):
                self.assert_accepted(file_info(**on_path), file_info(st_ctime_ns=5, **on_fd))

    def test_posix_requires_matching_ctimes(self):
        self.system.name = "posix"
        self.lock.side_effect = BlockingIOError(errno.EAGAIN, "contention")
        self.assert_accepted(file_info(), file_info())
        self.assert_rejected(file_info(), file_info(st_ctime_ns=5))
        self.assert_rejected(file_info(), file_info(), after_path=file_info(st_ctime_ns=5))
        self.assert_rejected(file_info(), file_info(), after_fd=file_info(st_ctime_ns=5))

    def test_windows_rejects_mismatched_common_fields_before_lock_or_read(self):
        path = file_info(st_birthtime_ns=6)
        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_birthtime_ns"):
            with self.subTest(field=field):
                opened = SimpleNamespace(**{**vars(path), "st_ctime_ns": 5, field: 9})
                self.assert_rejected(path, opened)
        self.lock.assert_not_called()
        self.path.open.return_value.read.assert_not_called()

    def test_windows_rechecks_each_source_against_its_own_initial_identity(self):
        path = file_info(st_birthtime_ns=6)
        opened = file_info(st_ctime_ns=5, st_birthtime_ns=6)
        for field in ("st_ctime_ns", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_birthtime_ns"):
            # A changed ctime must fail even if it now equals the other source's value.
            with self.subTest(field=field, source="path"):
                changed = SimpleNamespace(**{**vars(path), field: 5 if field == "st_ctime_ns" else 9})
                self.assert_rejected(path, opened, after_path=changed)
            with self.subTest(field=field, source="descriptor"):
                changed = SimpleNamespace(**{**vars(opened), field: 4 if field == "st_ctime_ns" else 9})
                self.assert_rejected(path, opened, after_fd=changed)

    def test_windows_rejects_unsafe_descriptors_even_with_matching_file_numbers(self):
        for change in ({"st_mode": stat.S_IFDIR}, {"st_nlink": 2}, {"st_ino": 0},
                       {"st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT}):
            with self.subTest(change=change):
                self.observe(file_info(), file_info(st_ctime_ns=5, **change))
                with self.assertRaises(ValueError):
                    bridge_ports.bridge_locked(self.workspace)
                self.observe(file_info(), file_info(st_ctime_ns=5, **change))
                with self.assertRaises(ValueError):
                    bridge_ports.health_key(self.state)
        self.lock.assert_not_called()
        self.path.open.return_value.read.assert_not_called()

    def test_windows_unrelated_lock_error_or_success_cannot_prove_contention(self):
        failure = BlockingIOError()
        failure.__cause__ = OSError(errno.EIO, "I/O failure")
        for outcome in (failure, None):
            with self.subTest(outcome=outcome):
                self.lock.reset_mock()
                self.lock.side_effect = outcome
                self.observe(file_info(), file_info(st_ctime_ns=5))
                self.assertIs(bridge_ports.bridge_locked(self.workspace), False)
                self.lock.assert_called_once_with(self.path.open.return_value, blocking=False)


class HealthOwnership(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / ".studio-workflow"
        self.state.mkdir()
        self.config = self.root / CONFIG_NAME
        self.config.write_text(json.dumps({"port": 23812, "version": 1, "installation_id": "0123456789abcdef",
                                           "places": {"main": {"place_id": 1}}}), encoding="utf-8")
        self.workspace = SimpleNamespace(root=self.root, state=self.state, config=read_config(self.root))
        self.lock = self.state / "bridge.lock"
        self.lock.touch()
        self.listen = self.enterContext(patch.object(installation, "port_listening", return_value=True))
        self.original_lock = bridge_ports.bridge_locked
        self.held = self.enterContext(patch.object(bridge_ports, "bridge_locked", return_value=True))
        self.key = self.enterContext(patch.object(bridge_ports, "health_key", return_value="fixture"))
        self.http = self.enterContext(patch.object(http.client, "HTTPConnection"))
        self.connection = self.http.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.response.length = None
        self.response.read.return_value = b'{"ok": true}'
        self.enterContext(patch.object(diagnostics.shutil, "which", return_value="git"))
        self.enterContext(patch("urllib.request.build_opener", side_effect=AssertionError("unexpected opener")))
        original = Path.open

        def guard(path, *args, **kwargs):
            if path == self.state / "key":
                raise AssertionError("unexpected key access outside the verified probe")
            return original(path, *args, **kwargs)

        self.enterContext(patch.object(Path, "open", guard))

    def doctor(self):
        result = diagnostics.doctor(self.root)
        return next(row for row in result["checks"] if row["name"] == "service")

    def assert_unowned(self):
        service = self.doctor()
        self.assertFalse(service["ok"])
        self.assertEqual(service["problem"], "unverified_owner")
        self.assertIn("--port", service["fix"])
        self.assertIsNone(installation.bridge_health(self.workspace))
        self.http.assert_not_called()
        self.key.assert_not_called()

    def test_unknown_or_unlocked_owner_does_not_open_a_socket_or_read_a_key(self):
        for result in (None, False, 1, PermissionError(), RuntimeError()):
            with self.subTest(result=result):
                self.held.side_effect = [result, result]
                self.assert_unowned()

    def test_missing_lock_never_authorizes_authentication(self):
        self.lock.unlink()
        self.assert_unowned()
        self.held.assert_not_called()

    def test_reconfigured_workspace_invalidates_an_old_installer_snapshot(self):
        self.config.write_text(json.dumps(dict(self.workspace.config, port=23813)), encoding="utf-8")
        self.assertIsNone(installation.bridge_health(self.workspace))
        self.key.assert_not_called()
        self.http.assert_not_called()

    def test_directory_and_multiply_linked_lock_are_rejected(self):
        with tempfile.TemporaryDirectory(dir=self.state) as directory:
            self.lock.unlink()
            self.lock.mkdir()
            self.assert_unowned()
            self.lock.rmdir()
            self.lock.touch()
            os.link(self.lock, Path(directory) / "alias")
            self.assert_unowned()
        self.held.assert_not_called()

    def test_windows_locking_error_other_than_contention_does_not_count_as_ownership(self):
        error = BlockingIOError()
        error.__cause__ = OSError(errno.EIO, "untrusted")
        with patch.object(bridge_ports, "lock_file", side_effect=error):
            with patch.object(bridge_ports, "bridge_locked", self.original_lock):
                self.assert_unowned()

    def test_closed_port_is_distinct_and_does_not_read_a_key(self):
        self.listen.return_value = False
        self.assertEqual(self.doctor()["problem"], "not_running")
        self.assertIsNone(installation.bridge_health(self.workspace))
        self.key.assert_not_called()
        self.http.assert_not_called()

    def test_connection_and_key_read_are_fenced_separately(self):
        for sequence in ([True, False], [True, PermissionError()], [True, True, False], [True, True, OSError()]):
            with self.subTest(steps=len(sequence)):
                self.connection.reset_mock()
                self.key.reset_mock()
                self.held.side_effect = sequence
                self.assertEqual(self.doctor()["problem"], "owner_changed")
                self.connection.connect.assert_called_once_with()
                self.assertFalse(self.connection.auto_open)
                self.assertEqual(self.key.call_count, len(sequence) - 2)
                self.connection.request.assert_not_called()
                self.connection.close.assert_called_once_with()

    def replace_lock(self, *_):
        replacement = self.state / "replacement"
        replacement.touch()
        replacement.replace(self.lock)
        return "fixture"

    def test_lock_replaced_during_connect_prevents_key_access(self):
        self.connection.connect.side_effect = self.replace_lock
        self.assertIsNone(installation.bridge_health(self.workspace))
        self.key.assert_not_called()
        self.connection.request.assert_not_called()
        self.connection.close.assert_called_once_with()

    def test_lock_replaced_during_key_lookup_prevents_request(self):
        self.key.side_effect = self.replace_lock
        self.assertEqual(self.doctor()["problem"], "owner_changed")
        self.key.assert_called_once_with(self.state)
        self.connection.request.assert_not_called()

    def test_port_changes_on_disk_during_connect(self):
        self.connection.connect.side_effect = lambda: self.config.write_text(
            json.dumps(dict(self.workspace.config, port=23813)), encoding="utf-8")
        self.assertEqual(self.doctor()["problem"], "owner_changed")
        self.key.assert_not_called()
        self.connection.request.assert_not_called()

    def test_port_changes_in_memory_before_send(self):
        def change(_):
            self.workspace.config["port"] += 1
            return "fixture"

        self.key.side_effect = change
        self.assertIsNone(installation.bridge_health(self.workspace))
        self.connection.request.assert_not_called()

    def test_lost_socket_cannot_auto_reconnect(self):
        def disappear(_):
            self.connection.sock = None
            return "fixture"

        self.key.side_effect = disappear
        self.assertIsNone(installation.bridge_health(self.workspace))
        self.assertFalse(self.connection.auto_open)
        self.connection.connect.assert_called_once_with()
        self.connection.request.assert_not_called()

    def test_lost_lock_discards_even_a_successful_reply(self):
        self.held.side_effect = [True, True, True, False]
        self.assertEqual(self.doctor()["problem"], "owner_changed")
        self.connection.request.assert_called_once()
        self.response.close.assert_called_once_with()
        self.key.assert_called_once()

    def test_lost_lock_after_health_prevents_a_second_read_for_plugin_comparison(self):
        self.held.side_effect = [True, True, True, True, False]
        result = diagnostics.doctor(self.root)
        rows = {item["name"]: item for item in result["checks"]}
        self.assertTrue(rows["service"]["ok"])
        self.assertFalse(rows["plugin_version"]["ok"])
        self.assertIn("ownership", rows["plugin_version"]["detail"])
        self.key.assert_called_once_with(self.state)

    def test_replacement_lock_after_health_does_not_authorize_plugin_key_read(self):
        original = installation.plugin_state

        def changed(*args, **kwargs):
            self.replace_lock()
            return original(*args, **kwargs)

        with patch.object(installation, "plugin_state", side_effect=changed) as compare:
            result = diagnostics.doctor(self.root)
        compare.assert_called_once()
        rows = {item["name"]: item for item in result["checks"]}
        self.assertTrue(rows["service"]["ok"])
        self.assertFalse(rows["plugin_version"]["ok"])
        self.key.assert_called_once_with(self.state)

    def test_redirect_or_http_error_never_reads_body_or_follows_location(self):
        for status in (301, 302, 303, 307, 308, 401, 503):
            with self.subTest(status=status):
                self.http.reset_mock()
                self.response.status = status
                self.response.reason = "untrusted-reason"
                self.response.getheader.return_value = "untrusted-location"
                self.response.read.side_effect = AssertionError("unexpected error body")
                service = self.doctor()
                self.assertFalse(service["ok"])
                self.assertIn(f"HTTP {status}", service["detail"])
                self.assertNotIn("untrusted", json.dumps(service))
                self.assertNotIn("fixture", json.dumps(service))
                self.http.assert_called_once()
                self.connection.connect.assert_called_once_with()
                self.connection.request.assert_called_once()
                self.response.read.assert_not_called()
                self.response.getheader.assert_not_called()
                self.response.close.assert_called_once_with()
                self.connection.close.assert_called_once_with()

    def test_missing_or_unreadable_key_prevents_get_and_hides_error(self):
        for failure in (FileNotFoundError("untrusted"), PermissionError("untrusted"), ValueError("untrusted")):
            with self.subTest(failure=type(failure)):
                self.key.side_effect = failure
                service = self.doctor()
                self.assertEqual(service["problem"], "key_unavailable")
                self.assertNotIn("untrusted", json.dumps(service))
                self.connection.request.assert_not_called()

    def test_invalid_or_oversized_reply_is_not_a_bridge(self):
        self.response.length = installation.HEALTH_LIMIT + 1
        self.assertEqual(self.doctor()["problem"], "invalid_response")
        self.response.read.assert_not_called()
        self.response.length = None
        for payload in (b"[]", b'{"ok":1}', b'{"ok":true,"status":{"main":null}}',
                        b'{"ok":true,"error":"untrusted"}',
                        b'{"ok":true,"code":"untrusted"}', b'{"ok":false,"error":"untrusted"}',
                        b'{"ok":true}' + b" " * installation.HEALTH_LIMIT):
            self.response.read.return_value = payload
            service = self.doctor()
            self.assertEqual(service["problem"], "invalid_response")
            self.assertNotIn("untrusted", json.dumps(service))
            self.response.read.assert_called_with(installation.HEALTH_LIMIT + 1)

    def test_direct_success_reads_only_a_bounded_response(self):
        health, elapsed, problem = diagnostics.probe_health(self.workspace)
        self.assertIsNone(problem)
        self.assertGreaterEqual(elapsed, 0)
        self.assertEqual(health, {"ok": True})
        self.assertEqual(self.http.call_args.args, ("127.0.0.1", 23812))
        self.assertTrue(0 < self.http.call_args.kwargs["timeout"] <= diagnostics.HEALTH_TIMEOUT)
        self.connection.connect.assert_called_once_with()
        self.assertFalse(self.connection.auto_open)
        self.assertEqual(self.connection.request.call_args.args, ("GET", "/health"))
        self.assertEqual(set(self.connection.request.call_args.kwargs["headers"]), {"X-Studio-Workflow-Key"})
        self.response.read.assert_called_once_with(installation.HEALTH_LIMIT + 1)
        self.connection.close.assert_called_once_with()
        self.assertEqual(installation.bridge_health(self.workspace), health)

    def test_response_parser_reads_http_10_and_applies_an_absolute_deadline(self):
        sock = Mock()
        packet = b'HTTP/1.0 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}'
        sock.makefile.side_effect = lambda *args, **kwargs: io.BytesIO(packet)
        with patch.object(installation.time, "monotonic", return_value=1):
            with installation._health_response(sock, 2, method="GET") as response:
                response.begin()
                self.assertEqual(response.read(12), b'{"ok":true}')
            sock.settimeout.assert_called_once_with(1)
            with installation._health_response(sock, 1, method="GET") as response:
                with self.assertRaises(TimeoutError):
                    response.begin()
