"""Process evidence at the observer boundary, using synthetic OS replies only."""

import ctypes
from ctypes import wintypes
import errno
import json
import ntpath
import os
import posixpath
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import test_sw160_bridge as fixtures
from studioworkflow import bridge, bridge_recovery as recovery, mac_process, mcp, studio


PID = 44
IMAGE = "RobloxStudioBeta.exe"


class _Entry(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_uint32), ("th32ProcessID", ctypes.c_uint32),
                ("szExeFile", ctypes.c_wchar * 260)]


def windows(test):
    kernel = Mock()
    kernel.CreateToolhelp32Snapshot.return_value = 91
    kernel.Process32FirstW.return_value = kernel.Process32NextW.return_value = False
    kernel.OpenProcess.return_value = 0
    kernel.GetProcessId.return_value = PID
    kernel.QueryFullProcessImageNameW.return_value = False
    kernel.GetProcessTimes.return_value = False
    api = SimpleNamespace(kernel32=kernel, user32=Mock(), wintypes=wintypes, ProcessEntry=_Entry,
                          invalid_handle=-1, enum_proc=lambda callback: callback,
                          ctypes=SimpleNamespace(byref=ctypes.byref, sizeof=ctypes.sizeof,
                                                 create_unicode_buffer=ctypes.create_unicode_buffer,
                                                 get_last_error=Mock(return_value=5)))
    test.enterContext(patch.object(studio, "_win32", return_value=api))
    for name, symbol in (("_kernel32", kernel), ("ctypes", api.ctypes), ("wintypes", wintypes),
                         ("_INVALID_HANDLE", -1), ("_ProcessEntry", _Entry)):
        test.enterContext(patch.object(mcp, name, symbol, create=True))
    for module in (mcp, recovery):
        test.enterContext(patch.object(module, "sys", SimpleNamespace(platform="win32")))
        test.enterContext(patch.object(module, "os", SimpleNamespace(name="nt", path=ntpath, getpid=lambda: 88)))
    return api


def listing(api, rows, error=18):
    entries = iter(rows)

    def step(handle, pointer):
        item = next(entries, None)
        if item is None:
            api.ctypes.get_last_error.return_value = error
            return False
        entry = ctypes.cast(pointer, ctypes.POINTER(_Entry)).contents
        entry.th32ProcessID, entry.szExeFile = item
        return True

    api.kernel32.Process32FirstW.side_effect = step
    api.kernel32.Process32NextW.side_effect = step


def exit_code(value):
    def reply(handle, pointer):
        ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD)).contents.value = value
        return True
    return reply


class WindowsEvidence(unittest.TestCase):
    def setUp(self):
        self.api = windows(self)
        self.kernel = self.api.kernel32

    def test_denied_pid_absent_only_after_normal_end(self):
        listing(self.api, [(80, "other.exe")])
        self.assertIsNone(mcp.process_identity(PID))
        self.kernel.CloseHandle.assert_called_once_with(91)

    def test_denied_but_listed_means_unknown_identity(self):
        listing(self.api, [(80, "other.exe"), (PID, IMAGE)])
        self.assertEqual(mcp.process_identity(PID), (None, None))
        self.kernel.CloseHandle.assert_called_once_with(91)

    def test_failed_snapshot_keeps_denied_pid(self):
        self.kernel.CreateToolhelp32Snapshot.return_value = -1
        self.assertEqual(mcp.process_identity(PID), (None, None))
        self.kernel.CloseHandle.assert_not_called()
        with self.assertRaises(OSError):
            recovery._studios()

    def test_failed_first_read_keeps_denied_pid(self):
        listing(self.api, [], error=5)
        self.assertTrue(mcp._windows_pid_listed(PID))
        self.kernel.CloseHandle.assert_called_once_with(91)

    def test_partial_list_keeps_denied_pid(self):
        listing(self.api, [(80, "other.exe")], error=299)
        self.assertEqual(mcp.process_identity(PID), (None, None))
        self.kernel.CloseHandle.assert_called_once_with(91)

    def test_partial_list_discards_even_a_studio_match(self):
        listing(self.api, [(PID, IMAGE)], error=299)
        with self.assertRaises(OSError):
            recovery._studios()
        self.kernel.CloseHandle.assert_called_once_with(91)

    def test_complete_list_distinguishes_studios_and_unrelated_names(self):
        listing(self.api, [(PID, IMAGE.upper()), (48, "RobloxStudio.exe"), (52, "RobloxStudioBeta.exe.old")])
        self.assertEqual(recovery._studios(), {PID, 48})
        self.kernel.CloseHandle.assert_called_once_with(91)

    def test_open_resource_failure_is_unknown(self):
        self.api.ctypes.get_last_error.return_value = 8
        self.assertEqual(mcp.process_identity(PID), (None, None))

    def test_get_process_id_failure_is_unknown(self):
        self.kernel.OpenProcess.return_value = 93
        self.kernel.GetProcessId.return_value = 0
        self.assertEqual(mcp.process_identity(PID), (None, None))

    def test_invalid_parameter_confirms_absent_pid(self):
        self.api.ctypes.get_last_error.return_value = 87
        self.assertIsNone(recovery._identity(PID))
        self.kernel.CreateToolhelp32Snapshot.assert_not_called()

    def test_exit_code_and_signalled_handle_confirm_exit(self):
        self.kernel.OpenProcess.side_effect = [93, 94]
        self.kernel.GetExitCodeProcess.side_effect = exit_code(0)
        self.kernel.WaitForSingleObject.return_value = 0
        self.assertIsNone(recovery._identity(PID))
        self.kernel.WaitForSingleObject.assert_called_once_with(94, 0)
        self.assertEqual(self.kernel.CloseHandle.call_args_list, [call(93), call(94)])

    def test_exit_code_without_a_signalled_handle_is_not_exit_proof(self):
        for wait in (studio.WAIT_TIMEOUT, 0xffffffff):
            with self.subTest(wait=wait):
                self.kernel.OpenProcess.side_effect = [93, 94]
                self.kernel.GetExitCodeProcess.side_effect = exit_code(0)
                self.kernel.WaitForSingleObject.return_value = wait
                with self.assertRaises(OSError):
                    recovery._identity(PID)
                self.kernel.CloseHandle.assert_called_with(94)

    def test_strict_probe_denied_after_clean_list_still_blocks_recovery(self):
        listing(self.api, [(80, "other.exe")])

        def denied(*args):
            self.api.ctypes.get_last_error.return_value = 5
            return 0

        self.kernel.OpenProcess.side_effect = denied
        with self.assertRaises(OSError):
            recovery._identity(PID)

    def test_unreadable_exit_code_does_not_expire_lease(self):
        self.kernel.OpenProcess.return_value = 93
        self.kernel.GetExitCodeProcess.return_value = False
        self.assertTrue(mcp.process_matches(dict(pid=PID, exe=IMAGE, process_started=100)))

    def test_reused_pid_same_image_different_filetime(self):
        self.kernel.OpenProcess.return_value = 93
        self.kernel.GetExitCodeProcess.side_effect = exit_code(259)

        def image(handle, flags, buffer, size):
            buffer.value = "C:\\Studio\\" + IMAGE
            return True

        def times(handle, created, *unused):
            ticks = 116444736000000000 + 1002500000
            stamp = ctypes.cast(created, ctypes.POINTER(wintypes.FILETIME)).contents
            stamp.dwHighDateTime, stamp.dwLowDateTime = ticks >> 32, ticks & 0xffffffff
            return True

        self.kernel.QueryFullProcessImageNameW.side_effect = image
        self.kernel.GetProcessTimes.side_effect = times
        self.assertEqual(recovery._identity(PID), (IMAGE, 100.25))
        self.assertFalse(mcp.process_matches(dict(pid=PID, exe=IMAGE, process_started=100.125)))
        self.assertTrue(mcp.process_matches(dict(pid=PID, exe=IMAGE, process_started=100.25)))

    def test_two_visible_windows_can_share_one_pid(self):
        user = self.api.user32
        titles = {1: "Alpha", 2: "Beta", 3: "Other"}

        def owner(hwnd, pointer):
            ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD)).contents.value = 80 if hwnd == 3 else PID
            return 1

        def title(hwnd, buffer, length):
            buffer.value = titles[hwnd]
            return len(buffer.value)

        user.EnumWindows.side_effect = lambda callback, arg: all(callback(hwnd, arg) for hwnd in titles)
        user.GetWindowThreadProcessId.side_effect = owner
        user.GetWindow.return_value = 0
        user.IsWindowVisible.return_value = user.IsWindowEnabled.return_value = True
        user.GetWindowTextLengthW.side_effect = lambda hwnd: len(titles[hwnd])
        user.GetWindowTextW.side_effect = title
        self.assertEqual(studio._windows_windows([PID], strict=True), {PID: [(1, "Alpha"), (2, "Beta")]})
        user.GetWindowTextLengthW.side_effect = [5, 0]
        with self.assertRaises(RuntimeError):
            studio._windows_windows([PID], strict=True)


class MacEvidence(unittest.TestCase):
    def setUp(self):
        for module in (mcp, recovery, mac_process):
            self.enterContext(patch.object(module, "sys", SimpleNamespace(platform="darwin")))
        self.enterContext(patch.object(mcp, "os", SimpleNamespace(name="posix", path=posixpath, getpid=lambda: 88)))
        self.enterContext(patch.object(recovery, "os", SimpleNamespace(name="posix")))
        self.probe = Mock(return_value=None)
        self.enterContext(patch.object(mac_process, "os", SimpleNamespace(
            kill=self.probe, path=posixpath, fsdecode=os.fsdecode)))
        self.lib = self.enterContext(patch.object(mac_process, "_libproc")).return_value
        self.run = self.enterContext(patch.object(subprocess, "run"))
        self.addCleanup(ctypes.set_errno, ctypes.get_errno())

    def info(self, pid=PID, status=2, seconds=100):
        def fill(requested, flavor, arg, pointer, size):
            info = ctypes.cast(pointer, ctypes.POINTER(mac_process._BSDInfo)).contents
            info.pid, info.status, info.seconds, info.microseconds = pid, status, seconds, 125000
            return size
        self.lib.proc_pidinfo.side_effect = fill

    def test_short_info_and_denied_fallback_keep_observer(self):
        self.lib.proc_pidinfo.return_value = ctypes.sizeof(mac_process._BSDInfo) - 1
        self.probe.side_effect = PermissionError()
        self.assertEqual(recovery._identity(PID), (None, None))
        self.probe.assert_called_once_with(PID, 0)
        self.lib.proc_pidpath.assert_not_called()

    def test_mismatched_pid_in_full_reply_is_not_confirmed_exit(self):
        self.info(pid=PID + 1)
        self.assertEqual(recovery._identity(PID), (None, None))
        self.lib.proc_pidpath.assert_not_called()

    def test_zombie_and_disappearance_during_path_read(self):
        self.info(status=5)
        self.assertIsNone(recovery._identity(PID))
        self.lib.proc_pidpath.assert_not_called()
        self.info()

        def no_path(*args):
            ctypes.set_errno(errno.ESRCH)
            return 0

        def gone(*args):
            self.lib.proc_pidinfo.side_effect = no_path
            return no_path()

        self.lib.proc_pidpath.side_effect = no_path  # macOS answers the same for a live process whose file is gone
        self.assertEqual(recovery._identity(PID), (None, 100.125))
        self.lib.proc_pidpath.side_effect = gone
        self.assertIsNone(recovery._identity(PID))

    def test_permission_error_reading_path_keeps_creation_time(self):
        self.info()

        def denied(*args):
            ctypes.set_errno(errno.EPERM)
            return 0

        self.lib.proc_pidpath.side_effect = denied
        self.assertEqual(recovery._identity(PID), (None, 100.125))
        self.assertTrue(mcp.process_matches(dict(pid=PID, exe="RobloxStudio", process_started=100.125)))
        self.assertFalse(mcp.process_matches(dict(pid=PID, exe="RobloxStudio", process_started=99.125)))

    def test_pid_reused_between_info_and_path_cannot_mix_identities(self):
        self.info(seconds=100)

        def replaced(pid, buffer, size):
            self.info(seconds=101)
            buffer.value = b"/Applications/RobloxStudio.app/Contents/MacOS/RobloxStudio"
            return len(buffer.value)

        self.lib.proc_pidpath.side_effect = replaced
        identity = recovery._identity(PID)
        self.assertIn(identity, ((None, None), (None, 101.125), ("RobloxStudio", 101.125)))

    def test_missing_start_time_keeps_lease_but_cannot_identify_studio(self):
        self.info(seconds=0)
        self.lib.proc_pidpath.return_value = 0
        self.assertTrue(mcp.process_matches(dict(pid=PID, exe="RobloxStudio", process_started=100.125)))
        with patch.object(studio, "os", SimpleNamespace(name="posix")), self.assertRaises(studio._StudioUnsafe):
            studio._started(PID)
        self.lib.proc_pidpath.assert_not_called()

    def test_path_requires_one_matching_pid_and_start_recheck(self):
        for pid, status, micros, expected in (
            (PID, 2, 125000, ("RobloxStudio", 100.125)),
            (PID, 2, 125001, (None, None)),
            (PID + 1, 5, 125000, (None, None)),
            (PID, 5, 125000, None),
        ):
            with self.subTest(pid=pid, status=status, micros=micros):
                self.lib.reset_mock()
                self.info()

                def recheck(requested, flavor, arg, pointer, size):
                    info = ctypes.cast(pointer, ctypes.POINTER(mac_process._BSDInfo)).contents
                    info.pid, info.status, info.seconds, info.microseconds = pid, status, 100, micros
                    return size

                def path(requested, buffer, size):
                    self.lib.proc_pidinfo.side_effect = recheck
                    buffer.value = b"/bin/RobloxStudio"
                    return len(buffer.value)

                self.lib.proc_pidpath.side_effect = path
                self.assertEqual(recovery._identity(PID), expected)
                self.assertEqual(self.lib.proc_pidinfo.call_count, 2)
                self.lib.proc_pidpath.assert_called_once()
                self.probe.assert_not_called()

    def test_partial_recheck_preserves_lease_until_confirmed_exit(self):
        self.probe.side_effect = PermissionError()

        def partial(pid, buffer, size):
            self.lib.proc_pidinfo.side_effect = None
            self.lib.proc_pidinfo.return_value = ctypes.sizeof(mac_process._BSDInfo) - 1
            buffer.value = b"/bin/Other"
            return len(buffer.value)

        self.lib.proc_pidpath.side_effect = partial
        self.info()
        lease = dict(pid=PID, exe="RobloxStudio", process_started=100.125)
        self.assertTrue(mcp.process_matches(lease))
        self.probe.assert_called_once_with(PID, 0)
        self.probe.side_effect = ProcessLookupError()
        self.info()
        self.assertFalse(mcp.process_matches(lease))

    def test_ps_timeout_and_failed_partial_listing_propagate(self):
        partial = b"1 launchd\n44 RobloxStudio\n"
        for error in (subprocess.TimeoutExpired("ps", 1, output=partial),
                      subprocess.CalledProcessError(1, "ps", output=partial)):
            with self.subTest(error=type(error).__name__):
                self.run.side_effect = error
                with self.assertRaises(type(error)):
                    recovery._studios()

    def test_ps_two_studios_do_not_collapse_to_one(self):
        self.run.return_value = SimpleNamespace(stdout=b"1 launchd\n44 RobloxStudio\n45 RobloxStudio\n", stderr=b"")
        self.assertEqual(recovery._studios(), {44, 45})


class MacObserverWrites(fixtures.PluginCase):
    def setUp(self):
        with patch.object(bridge.secrets, "token_urlsafe", return_value="fixture"):
            super().setUp()
        self.addCleanup(self.ws.close)
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.enterContext(patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(patch.object(mcp, "LIVE_EDITS", {}))
        self.enterContext(patch.object(mcp, "sys", SimpleNamespace(platform="darwin")))
        self.enterContext(patch.object(mcp, "os", SimpleNamespace(name="posix", path=posixpath, getpid=lambda: 88)))
        self.clock = Mock(wraps=bridge.time)
        self.clock.time.return_value = 1000.0
        for module in (bridge, mcp, mcp.edit_owner):
            self.enterContext(patch.object(module, "time", self.clock))
        self.identity = ("studioworkflow-tc", 998.75)
        self.enterContext(patch.object(mac_process, "process_identity",
                                       side_effect=lambda pid: self.identity if pid == PID else (None, None)))
        self.send = self.enterContext(patch.object(mcp, "loopback_opener")).return_value.open
        self.send.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'

        self.session = "tc2c1234-s1"
        snapshot = self.session + "-snap1"
        self.post("/snapshot/start", count=0, snapshot_id=snapshot)
        self.post("/snapshot/finish", snapshot_id=snapshot)
        self.post("/heartbeat", snapshot_id=snapshot)
        self.status = dict(alias="main", place_id=1, state="live", mode="edit", pid=PID, lifetime_lock=True,
                           session=self.session, epoch=2, started=999.0, updated=1000.0, api_port=8648,
                           exe="studioworkflow-tc")
        (self.ws.state / "tc-main.json").write_text(json.dumps(self.status), encoding="utf-8")
        guard = self.enterContext((self.ws.state / "tc-main.observer.lock").open("w+b"))
        bridge.lock_file(guard, blocking=False)
        self.assertTrue(mcp.edit_owner.read(self.game, "main", observer=self.status).ready)

    def write(self):
        return self.game.live("main", "set", path="Workspace.Part", properties={"Anchored": True})

    def expect_blocked_after_selection(self, identity):
        # Request headers are prepared after the initial Edit owner is selected.
        def prepare_key():
            self.clock.time.return_value = 1001.0
            self.identity = identity
            return "fixture"

        with patch.object(self.game, "key", side_effect=prepare_key), self.assertRaises(mcp.ToolError):
            self.write()
        self.assertEqual(self.identity, identity)
        self.send.assert_not_called()
        self.assertTrue(mcp.edit_owner.read(self.game, "main", observer=self.status).ready)

    def test_lost_identity_blocks_post_but_preserves_observer_and_client_lease(self):
        directory = mcp.lease_directory(self.game, "main")
        directory.mkdir()
        lease = dict(pid=82, exe="Python", process_started=900.0)
        (directory / "82.json").write_text(json.dumps(lease), encoding="utf-8")
        self.expect_blocked_after_selection((None, None))
        self.assertEqual(self.game.observer_status("main"), self.status)
        self.assertEqual(mcp.live_leases(self.game, "main"), [lease])

    def test_reused_pid_with_same_image_inside_lease_tolerance_blocks_post(self):
        self.expect_blocked_after_selection(("studioworkflow-tc", 1000.25))

    def test_known_start_without_readable_image_cannot_authorize_post(self):
        self.expect_blocked_after_selection((None, 998.75))

    def test_verified_observer_receives_exactly_one_mutation(self):
        with patch.object(self.game, "key", return_value="fixture"):
            self.assertEqual(self.write(), {"ok": True})
        self.send.assert_called_once()
        request = self.send.call_args.args[0]
        self.assertEqual((request.get_method(), request.full_url), ("POST", "http://127.0.0.1:8648/"))
        self.assertEqual(json.loads(request.data), {"op": "set", "path": "Workspace.Part",
                                                   "properties": {"Anchored": True}})


class BridgeEvidence(fixtures.PluginCase):
    def setUp(self):
        super().setUp()
        self.api = windows(self)
        self.enterContext(patch.object(bridge, "sys", SimpleNamespace(platform="win32")))
        self.session = "tc2c1234-s1"
        self.clock = self.enterContext(patch.object(bridge, "time"))
        self.clock.time.return_value = 1000.0
        self.clock.monotonic.return_value = 10.0
        self.record_path = self.ws.state / "tc-main.json"
        self.guard = self.ws.state / "tc-main.observer.lock"
        self.guard.touch()
        self.live = dict(alias="main", place_id=1, pid=PID, session=self.session, epoch=2, lifetime_lock=True,
                         mode="edit", exe="studioworkflow-tc.exe", started=950, state="live")

    def test_partial_windows_list_cannot_retire_observer_record(self):
        self.record_path.write_text(json.dumps(self.live))
        listing(self.api, [(80, "other.exe")], error=299)
        bridge._record_unexpected_exit(self.ws.state, "main", 1)
        self.assertEqual(json.loads(self.record_path.read_text()), self.live)

    def test_failed_enumeration_cannot_prune_an_mcp_lease(self):
        path = self.ws.state / f"{PID}.json"
        record = dict(pid=PID, exe="python.exe", process_started=950)
        path.write_text(json.dumps(record))
        listing(self.api, [(80, "other.exe")], error=299)
        with patch.object(mcp, "lease_files", return_value=[path]):
            holders = mcp.live_leases(self.ws, "main")
        self.assertTrue(path.exists())
        self.assertEqual(holders, [record])

    def pending_owner(self):
        self.snapshot()
        before = recovery._session(self.ws, "main")
        self.assertEqual(before["complete"], 1)
        self.assertGreater(before["heartbeat"], 0)
        response = self.post("/snapshot/start", session="plugin-a", count=0, snapshot_id="incoming")
        self.assertTrue(response["retry"])
        self.clock.time.return_value = 1002.0
        terminal = dict(self.live, ended=1001, state="handed-over-to-studio",
                        exit_reason="duplicate_login", exit_code=3)
        self.record_path.write_text(json.dumps(terminal))
        self.lock = self.enterContext(patch.object(bridge, "lock_file", return_value=None))
        self.kernel = self.api.kernel32
        query = studio.PROCESS_QUERY_LIMITED_INFORMATION
        self.strict = call(query | studio.SYNCHRONIZE, False, PID)
        self.query = call(query, False, PID)
        return before

    def test_incomplete_enumeration_does_not_release_edit(self):
        before = self.pending_owner()
        kernel = self.kernel
        with self.subTest(probe="strict access denied"):
            self.api.ctypes.get_last_error.return_value = 5
            self.ws._verify_handoff("main")
            self.assertEqual(kernel.OpenProcess.call_args_list, [self.strict])
            self.api.ctypes.get_last_error.assert_called()
            kernel.CreateToolhelp32Snapshot.assert_not_called()
            self.lock.assert_not_called()
            self.assertEqual(recovery._session(self.ws, "main"), before)

        # The old handle signalled exit. A fresh PID lookup can now encounter a protected process.
        kernel.reset_mock()
        errors = []

        def open_process(access, inherit, pid):
            if access & studio.SYNCHRONIZE:
                return 92
            self.api.ctypes.get_last_error.return_value = 5
            return 0

        def last_error():
            error = self.api.ctypes.get_last_error.return_value
            errors.append(error)
            return error

        kernel.OpenProcess.side_effect = open_process
        kernel.WaitForSingleObject.return_value = 0
        self.api.ctypes.get_last_error.side_effect = last_error
        listing(self.api, [(80, "other.exe")], error=299)
        self.ws._verify_handoff("main")
        self.assertEqual(kernel.OpenProcess.call_args_list, [self.strict, self.query])
        kernel.WaitForSingleObject.assert_called_once_with(92, 0)
        kernel.CreateToolhelp32Snapshot.assert_called_once_with(2, 0)
        kernel.Process32FirstW.assert_called_once()
        kernel.Process32NextW.assert_called_once()
        self.assertEqual(errors, [5, 299])
        self.assertEqual(kernel.CloseHandle.call_args_list, [call(92), call(91)])
        self.lock.assert_not_called()
        self.assertEqual(recovery._session(self.ws, "main"), before)

    def test_pid_reappearing_during_lock_acquisition_does_not_release_edit(self):
        before = self.pending_owner()
        self.api.ctypes.get_last_error.return_value = 87
        kernel = self.kernel

        def reused(stream, *, blocking):
            self.assertFalse(blocking)
            self.assertEqual(kernel.OpenProcess.call_args_list, [self.strict, self.query])
            kernel.OpenProcess.return_value = 93

        def still_running(handle, timeout):
            self.assertFalse(self.lock.call_args.args[0].closed)
            return studio.WAIT_TIMEOUT

        self.lock.side_effect = reused
        kernel.WaitForSingleObject.side_effect = still_running
        self.ws._verify_handoff("main")
        self.lock.assert_called_once()
        self.assertEqual(kernel.OpenProcess.call_args_list, [self.strict, self.query, self.strict])
        kernel.WaitForSingleObject.assert_called_once_with(93, 0)
        kernel.CloseHandle.assert_called_once_with(93)
        kernel.GetExitCodeProcess.assert_not_called()
        self.assertEqual(recovery._session(self.ws, "main"), before)

    def test_stable_absence_allows_terminal_handoff(self):
        self.pending_owner()
        self.api.ctypes.get_last_error.return_value = 87
        self.ws._verify_handoff("main")
        self.lock.assert_called_once()
        self.assertEqual(self.kernel.OpenProcess.call_args_list, [self.strict, self.query] * 2)
        self.kernel.WaitForSingleObject.assert_not_called()
        row = recovery._session(self.ws, "main")
        self.assertEqual((row["heartbeat"], row["complete"]), (0, 0))
