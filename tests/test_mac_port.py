"""macOS paths on any system: libproc, CoreFoundation, Accessibility and FSEvents are played by Python doubles.

The doubles write the same bytes and hand out the same references as the C APIs, so a wrong offset, a leaked
reference or a Windows-only branch fails here. They cannot show that a real macOS agrees."""

import ctypes
import errno
import hashlib
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from unittest.mock import patch

import test_two_studios as windows_case
from studioworkflow import (binaries, bridge_live, bridge_ports, bridge_recovery as recovery, bridge_repair,
                            mac_events, mac_process, mac_windows, mcp, play_guard, play_pool, play_process, playtest,
                            studio, studio_lifecycle, studio_registry, supervisor)

APP = "/Applications/RobloxStudio.app/Contents/MacOS/RobloxStudio"
TITLE = "Game - Roblox Studio"
V4, V6 = 1, 2
LOCAL = bytes(12) + b"\x7f\0\0\1"


def socket_info(local, remote, *, version=V4, address=LOCAL, peer=LOCAL, state=4, kind=2, family=2):
    """struct socket_fdinfo, at the offsets the Darwin headers give."""
    data = bytearray(792)
    struct.pack_into("=i", data, 184, family)
    struct.pack_into("=i", data, 256, kind)
    struct.pack_into("!H", data, 264, remote)
    struct.pack_into("!H", data, 268, local)
    data[288] = version
    data[296:312], data[312:328] = peer, address
    struct.pack_into("=i", data, 344, state)
    return bytes(data)


class LibProc:
    """processes: {pid: (path, start seconds, {fd: socket bytes, or None for a plain file})}"""

    def __init__(self, processes):
        self.processes = processes
        self.resident = {}
        self.closing, self.deleted = set(), {}
        self.others = {}  # {pid: user ID} of processes this user does not own

    def proc_listallpids(self, buffer, size):
        if buffer is not None:
            for position, pid in enumerate(self.processes):
                buffer[position] = pid
        return len(self.processes)

    def proc_pidpath(self, pid, buffer, size):
        if pid in self.deleted:
            ctypes.set_errno(self.deleted[pid])
            return 0
        buffer.value = self.processes[pid][0].encode() if pid in self.processes else b""
        return len(buffer.value)

    def proc_pidinfo(self, pid, flavor, argument, buffer, size):
        if pid not in self.processes:
            ctypes.set_errno(errno.ESRCH)
            return 0
        if flavor == 13:
            struct.pack_into("=I", buffer, 36, self.others.get(pid, 501))
            return size
        if pid in self.others:
            ctypes.set_errno(errno.EPERM)
            return 0
        if flavor == 3:
            info = buffer._obj
            info.pid, info.status, info.seconds, info.microseconds = pid, 2, self.processes[pid][1], 500000
            info.name = self.processes[pid][0].rpartition("/")[2].encode()
            return size
        if flavor == 4:
            struct.pack_into("=QQ", buffer, 0, 1 << 40, self.resident[pid])
            return size
        data = b"".join(struct.pack("=iI", fd, 1 if info is None else 2)
                        for fd, info in self.processes[pid][2].items())
        if buffer is not None:
            ctypes.memmove(buffer, data, len(data))
        return len(data)

    def proc_pidfdinfo(self, pid, descriptor, flavor, buffer, size):
        assert (flavor, size) == (3, 792)
        if descriptor in self.closing:
            return 0
        ctypes.memmove(buffer, self.processes[pid][2][descriptor], size)
        return size


class MacCase(unittest.TestCase):
    """The modules believe they run on macOS, with these processes."""

    def processes(self):
        return {40: (APP, 100, {}), 41: (APP, 200, {})}

    def setUp(self):
        self.lib = LibProc(self.processes())
        self.enterContext(patch.object(mac_process, "_libproc", return_value=self.lib))
        self.enterContext(patch.object(mac_process.os, "getuid", return_value=501, create=True))
        for module in (mac_process, bridge_ports, recovery, mcp, studio_lifecycle, studio):
            self.enterContext(patch.object(module, "sys", SimpleNamespace(platform="darwin")))
        for module in (bridge_ports, recovery, studio):
            self.enterContext(patch.object(module, "os", SimpleNamespace(name="posix", kill=mock.Mock())))


class Processes(MacCase):
    def processes(self):
        away = bytes(12) + b"\1\1\1\1"
        return {
            1: ("/sbin/launchd", 10, {}),
            40: (APP, 100, {3: None, 4: socket_info(50001, 8647), 5: socket_info(50002, 443, peer=away)}),
            41: (APP, 200, {4: socket_info(50003, 9000)}),
            50: ("/venv/bin/python3.13", 90, {6: socket_info(8647, 0, peer=bytes(16), state=1),
                                              7: socket_info(8647, 50001)}),
            60: ("/usr/bin/curl", 95, {8: socket_info(50009, 8647)}),
        }

    def test_the_socket_names_the_studio_of_each_game(self):
        self.assertEqual(bridge_ports.studio_client(50001, 8647), (40, 100.5, "RobloxStudio"))
        self.assertEqual(bridge_ports.studio_client(50003, 9000), (41, 200.5, "RobloxStudio"))
        # Another program, the server's own end and a pair that does not exist are never Studio.
        for ports in ((50009, 8647), (8647, 50001), (50001, 9000)):
            self.assertIsNone(bridge_ports.studio_client(*ports))

    def test_a_socket_shared_by_two_studios_names_none(self):
        self.lib.processes[41][2][9] = socket_info(50001, 8647)
        self.assertIsNone(bridge_ports.studio_client(50001, 8647))

    def test_a_helper_that_inherited_the_socket_does_not_hide_its_studio(self):
        self.lib.processes[61] = ("/Applications/RobloxStudio.app/Contents/MacOS/StudioMCP", 101,
                                  {4: socket_info(50001, 8647)})
        self.assertEqual(bridge_ports.studio_client(50001, 8647)[0], 40)

    def test_ipv6_loopback_and_a_descriptor_closed_meanwhile(self):
        v6, link_local = bytes(15) + b"\1", b"\xfe\x80" + bytes(14)
        self.lib.processes[40] = (APP, 100, {
            4: socket_info(50001, 8647),
            5: socket_info(50005, 8647, version=V6, address=v6, peer=v6, family=30),
            6: socket_info(50006, 8647, version=V6, address=v6, peer=link_local, family=30),
            7: socket_info(50007, 8647, kind=3)})
        self.lib.closing = {4}
        self.assertEqual(list(mac_process.loopback_rows(40)), [(50005, 8647, False)])

    def test_the_owner_of_a_busy_port_is_reported(self):
        self.assertEqual(bridge_ports._owner(8647), {"pid": 50, "name": "python3.13"})
        self.assertEqual(bridge_ports._owner(50001), {})
        self.lib.proc_listallpids = lambda *_: -1
        self.assertEqual(bridge_ports._owner(8647), {})
        self.assertIsNone(bridge_ports.studio_client(50001, 8647))

    def test_a_studio_whose_file_was_replaced_by_an_update_is_still_open(self):
        for error in (errno.ENOENT, errno.ESRCH):  # macOS gives both for a live process whose file is gone
            self.lib.deleted = {40: error}
            with self.subTest(error=error):
                self.assertEqual(mac_process.studio_pids(), [40, 41])
                self.assertEqual(mac_process.process_identity(40), ("RobloxStudio", 100.5))
                self.assertEqual(studio._started(40), 100.5)
        self.assertIsNone(mac_process.process_identity(999))

    def test_a_studio_of_another_user_is_not_this_users(self):
        self.lib.others = {41: 502}
        self.assertEqual(mac_process.studio_pids(), [40])
        for answer, identity in ((PermissionError, (None, None)), (ProcessLookupError, None)):
            with patch.object(mac_process.os, "kill", side_effect=answer):
                self.assertEqual(mac_process.process_identity(41), identity)
        with patch.object(mac_process, "owner", return_value=None):  # not told: it may be this user's
            self.assertEqual(mac_process.studio_pids(), [40, 41])

    def test_a_sandbox_that_hides_the_processes_is_not_an_empty_list(self):
        self.lib.deleted = dict.fromkeys(self.lib.processes, errno.EPERM)
        with self.assertRaises(PermissionError):
            mac_process.studio_pids()
        with patch.object(studio.subprocess, "run", side_effect=PermissionError), self.assertRaises(PermissionError):
            studio._mac_commands()

    def test_open_studios_are_listed_without_starting_a_process(self):
        line = APP + " -protocolString roblox-studio:1+placeId:77"
        with patch.object(studio.subprocess, "run") as run, \
                patch.object(mac_process, "command_line", side_effect=lambda pid: line if pid == 40 else ""):
            self.assertEqual(set(studio._mac_commands(names_only=True)), {40, 41})
            self.assertEqual(studio._mac_commands(), {40: line, 41: ""})
            run.assert_not_called()
            self.lib.proc_listallpids = lambda *_: -1
            run.return_value.stdout = f"  40 {APP}\n  50 /usr/bin/curl\n"
            self.assertEqual(set(studio._mac_commands(names_only=True)), {40})

    def test_lifecycle_records_when_this_server_started(self):
        studio_lifecycle._owner_started.cache_clear()
        self.addCleanup(studio_lifecycle._owner_started.cache_clear)
        self.assertEqual(studio_lifecycle._owner_started(50), 90.5)

    def test_a_large_play_worker_is_recycled(self):
        path = SimpleNamespace(isfile=lambda name: False)
        self.enterContext(patch.object(play_pool, "os", SimpleNamespace(name="posix", path=path)))
        self.enterContext(patch.object(play_pool, "sys", SimpleNamespace(platform="darwin")))
        for size, large in ((1 << 20, False), (play_pool.MAX_RESIDENT + 1, True)):
            self.lib.resident[60] = size
            self.assertIs(play_pool._large(SimpleNamespace(pid=60)), large)
        self.assertTrue(play_pool._large(SimpleNamespace(pid=999)))


class PlayRepair(unittest.TestCase):
    """`update --binaries` replaces a workspace copy of play_test only while no Play runs."""

    def setUp(self):
        self.lib = LibProc({40: (APP, 100, {}), 60: ("/usr/bin/curl", 95, {})})
        self.enterContext(patch.object(mac_process, "_libproc", return_value=self.lib))
        self.enterContext(patch.object(mac_process.os, "getuid", return_value=501, create=True))
        self.enterContext(patch.object(bridge_repair, "sys", SimpleNamespace(platform="darwin")))
        self.enterContext(patch.object(binaries, "file_name", side_effect=str))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target, self.source = folder / "play_test", folder / "new"
        self.target.write_bytes(b"old")
        self.source.write_bytes(b"new")
        self.enterContext(patch.object(playtest, "workspace_binary", return_value=self.target))

    def replace(self):
        old, new = (hashlib.sha256(text).hexdigest() for text in (b"old", b"new"))
        with bridge_repair.replace_play(self.target.parent, {"path": str(self.target), "sha256": old},
                                        self.source, new) as copies:
            return copies

    def test_an_idle_copy_is_replaced_and_can_run(self):
        copy, = self.replace()
        self.assertEqual((self.target.read_bytes(), Path(copy["backup"]).read_bytes()), (b"new", b"old"))
        if os.name != "nt":
            self.assertTrue(os.access(self.target, os.X_OK))

    def test_a_running_play_or_an_unreadable_process_list_keeps_the_old_copy(self):
        self.lib.processes[70] = (str(self.target), 100, {})
        with self.assertRaises(bridge_repair.InUse):
            self.replace()
        self.lib.proc_listallpids = lambda *_: -1
        with self.assertRaises(bridge_repair.InUse):
            self.replace()
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual({path.name for path in self.target.parent.iterdir()},
                         {"play_test", "new", "play_test.update.lock"})


    def test_a_system_whose_processes_nobody_reads_is_refused(self):
        with (patch.object(bridge_repair, "sys", SimpleNamespace(platform="freebsd14")),
              patch.object(bridge_repair, "os", SimpleNamespace(name="posix")),
              self.assertRaisesRegex(ValueError, "Automatic repair")):
            bridge_repair._idle()


class CommandLine(unittest.TestCase):
    def answer(self, data, status=0):
        def sysctl(name, count, buffer, size, *_):
            self.assertEqual((list(name), count), ([1, 49, 40], 3))
            ctypes.memmove(buffer, data, len(data))
            size._obj.value = len(data)
            return status
        with patch.object(mac_process, "_libc", return_value=SimpleNamespace(sysctl=sysctl)):
            return mac_process.command_line(40)

    def test_arguments_without_the_environment(self):
        url = "roblox-studio:1+launchmode:edit+placeId:77+universeId:9"
        line = self.answer(struct.pack("=i", 3) + APP.encode() + bytes(5) + APP.encode() + b"\0-protocolString\0"
                           + url.encode() + b"\0SECRET=never\0")
        self.assertEqual(line, f"{APP} -protocolString {url}")
        self.assertEqual(studio.launch_places(line), {77})

    def test_unreadable_or_damaged_answers_are_empty(self):
        for data, status in ((b"", 1), (struct.pack("=i", 3), 0), (struct.pack("=i", -1) + b"/a\0/a\0", 0),
                             (struct.pack("=i", 1) + b"/no-terminator", 0)):
            with self.subTest(data=data):
                self.assertEqual(self.answer(data, status), "")


class References:
    """CoreFoundation and Accessibility values as integer handles with reference counts."""

    STRING, ARRAY, BOOLEAN, OTHER = 1, 2, 3, 9

    def __init__(self):
        self.values, self.counts, self.applications, self.errors = {}, {}, {}, {}
        self.items = set()
        self.pressed, self.press_status = [], 0
        self.next = 1000
        self.allowed = True
        self.longest_wait = 6

    def add(self, value):
        self.next += 1
        self.values[self.next], self.counts[self.next] = value, 1
        return self.next

    def live(self, handle):
        assert self.counts[handle] > 0, "used after its release"
        return self.values[handle]

    def CFRelease(self, handle):
        assert self.counts[handle] > 0, "released twice"
        assert handle not in self.items, "an array item belongs to its array"
        self.counts[handle] -= 1
        if not self.counts[handle] and isinstance(self.values[handle], list):
            for item in self.values[handle]:
                self.counts[item] = 0

    def CFStringCreateWithCString(self, allocator, text, encoding):
        return self.add(text.decode())

    def CFGetTypeID(self, handle):
        kinds = {str: self.STRING, list: self.ARRAY, bool: self.BOOLEAN}
        return kinds.get(type(self.live(handle)), self.OTHER)

    def CFStringGetTypeID(self):
        return self.STRING

    def CFArrayGetTypeID(self):
        return self.ARRAY

    def CFBooleanGetTypeID(self):
        return self.BOOLEAN

    def CFBooleanGetValue(self, handle):
        return self.live(handle)

    def CFStringGetLength(self, handle):
        return len(self.live(handle))

    def CFStringGetMaximumSizeForEncoding(self, length, encoding):
        return length * 3

    def CFArrayGetCount(self, handle):
        return len(self.live(handle))

    def CFArrayGetValueAtIndex(self, handle, position):
        return self.live(handle)[position]

    def CFStringGetCString(self, handle, buffer, size, encoding):
        data = self.live(handle).encode()
        if len(data) >= size:
            return 0
        buffer.value = data
        return 1

    def AXIsProcessTrusted(self):
        return self.allowed

    def AXUIElementCreateApplication(self, pid):
        return self.add(self.applications.get(pid, {}))

    def AXUIElementCreateSystemWide(self):
        return self.add(self)

    def AXUIElementSetMessagingTimeout(self, element, seconds):
        if self.live(element) is self:
            self.longest_wait = seconds
        return 0

    def AXUIElementCopyAttributeValue(self, element, name, out):
        assert self.longest_wait <= 2, "a stuck Studio would hold every question for 6 s"
        attribute = self.live(name)
        if attribute in self.errors:
            return self.errors[attribute]
        value = self.live(element).get(attribute)
        if value is None:
            return -25212
        if isinstance(value, list):
            value = [self.add(item) for item in value]
            self.items.update(value)
        out._obj.value = self.add(value)
        return 0


    def AXUIElementPerformAction(self, element, action):
        assert self.live(action) == "AXPress"
        self.pressed.append(self.live(element)["AXTitle"])
        return self.press_status


def menu_bar(*items, menu="File"):
    """One menu next to the Apple one. items: (title, enabled)."""
    entries = [{"AXRole": "AXMenuItem", "AXTitle": title, "AXEnabled": enabled} for title, enabled in items]
    return {"AXChildren": [
        {"AXRole": "AXMenuBarItem", "AXTitle": title, "AXChildren": [{"AXRole": "AXMenu", "AXChildren": children}]}
        for title, children in (("Apple", []), (menu, entries))]}


def window(title, *, subrole="AXStandardWindow", modal=False, children=()):
    return {"AXTitle": title, "AXSubrole": subrole, "AXModal": modal,
            "AXChildren": [{"AXRole": role} for role in children]}


class Accessibility(unittest.TestCase):
    def setUp(self):
        self.api = References()
        self.enterContext(patch.object(mac_windows, "core_foundation", return_value=self.api))
        self.enterContext(patch.object(mac_windows, "_accessibility", return_value=self.api))

    def windows(self, *shown):
        self.api.applications = {40: {"AXWindows": list(shown)}}
        return mac_windows.windows(40)

    def assert_released(self):
        self.assertEqual({handle for handle, count in self.api.counts.items() if count} - self.api.items, set())

    def test_titles_and_references(self):
        self.assertEqual(self.windows(window("Ilha do Céu - Roblox Studio", children=("AXGroup",))),
                         [mac_windows.Window("Ilha do Céu - Roblox Studio", False)])
        self.assertEqual(self.windows(), [])
        self.assert_released()

    def test_dialogs_sheets_and_modal_windows_block_every_window(self):
        for extra in (window("Save?", subrole="AXDialog"), window("", modal=True),
                      window("Other", children=("AXSheet",))):
            with self.subTest(extra=extra):
                self.assertEqual([w.blocked for w in self.windows(window(TITLE), extra)], [True, True])
        self.assert_released()

    def test_no_permission_and_no_answer_are_errors_and_never_an_empty_list(self):
        for attribute in ("AXWindows", "AXTitle", "AXChildren"):
            self.api.errors = {attribute: -25204}
            with self.subTest(attribute=attribute), self.assertRaises(OSError):
                self.windows(window(TITLE))
        self.assert_released()
        self.api.allowed = False
        with self.assertRaises(mac_windows.NotTrusted):
            self.windows(window(TITLE))

    def press(self, bar, status=0):
        self.api.pressed, self.api.press_status = [], status
        self.api.applications = {40: {"AXMenuBar": bar}}
        return mac_windows.press_menu_item(40, "File", "Save to Roblox")

    def test_the_menu_item_is_pressed_once(self):
        save = "Save to Roblox", True
        self.assertIs(self.press(menu_bar(("Save to File", True), save)), True)
        self.assertEqual(self.api.pressed, ["Save to Roblox"])
        # No answer in time: Studio can have received it, so it counts as sent.
        self.assertIs(self.press(menu_bar(save), status=-25204), True)
        with self.assertRaises(OSError):
            self.press(menu_bar(save), status=-25200)
        self.assertEqual(self.api.pressed, ["Save to Roblox"])
        self.assert_released()

    def test_nothing_is_pressed_without_one_enabled_item(self):
        save = "Save to Roblox", True
        for bar in (None, menu_bar(("Save to Roblox", False)), menu_bar(("Save to File", True)), menu_bar(save, save),
                    menu_bar(save, menu="Edit")):
            with self.subTest(bar=bar):
                self.assertIs(self.press(bar), False)
                self.assertEqual(self.api.pressed, [])
        self.api.errors = {"AXEnabled": -25204}
        self.assertIs(self.press(menu_bar(save)), False)
        self.assertEqual(self.api.pressed, [])
        self.assert_released()

    def test_a_missing_framework_means_no_permission(self):
        with patch.object(mac_windows, "_accessibility", side_effect=OSError()):
            self.assertFalse(mac_windows.trusted())


class StudioWindows(MacCase):
    """Which window belongs to a place, with one or more Studios open."""

    CLIENT = 40, 100.5
    TARGET = studio._Window(40, 100.5, 100.5, TITLE)

    def setUp(self):
        super().setUp()
        self.shown = {40: [mac_windows.Window(TITLE, False)], 41: [mac_windows.Window("Other - Roblox Studio", False)]}
        self.trusted = self.enterContext(patch.object(mac_windows, "trusted", return_value=True))
        self.enterContext(patch.object(mac_windows, "windows", side_effect=self.windows))
        self.enterContext(patch.object(studio, "_mac_commands", side_effect=lambda **_: {
            pid: self.launched.get(pid, APP) for pid in self.lib.processes}))
        self.launched = {}
        self.enterContext(patch.object(mac_process, "command_line", side_effect=lambda pid: self.launched.get(pid, APP)))
        self.elsewhere = self.enterContext(patch.object(studio_registry, "place_of", return_value=None))

    def windows(self, pid):
        if not self.trusted.return_value:
            raise mac_windows.NotTrusted()
        if isinstance(self.shown[pid], Exception):
            raise self.shown[pid]
        return self.shown[pid]

    def refused(self, client=None):
        with self.assertRaises(studio._StudioUnsafe) as error:
            studio._locate(TITLE, client, 77)
        return error.exception

    def test_the_title_finds_the_window_next_to_another_game(self):
        self.assertEqual(studio._locate(TITLE, place_id=77), self.TARGET)
        # The other game loading, frozen or behind a dialog does not matter once this one is found.
        for other in ([], OSError("busy"), [mac_windows.Window("Other - Roblox Studio", True)]):
            self.shown[41] = other
            self.assertEqual(studio._locate(TITLE, place_id=77), self.TARGET)

    def test_an_undocked_widget_is_not_a_second_place(self):
        self.shown[40].append(mac_windows.Window("Output", False))
        self.assertEqual(studio._locate(TITLE, place_id=77), self.TARGET)

    def test_two_windows_with_the_title_or_a_dialog_are_refused(self):
        self.shown[41] = [mac_windows.Window(TITLE, False)]
        self.refused()
        self.shown[41] = []
        self.shown[40] = [mac_windows.Window(TITLE, True)]
        self.refused()

    def test_an_unreadable_studio_needs_evidence_that_it_has_another_place(self):
        self.shown = {40: [], 41: []}
        self.refused()
        self.launched = {40: APP + " placeId:5", 41: APP + " placeId:6"}
        self.assertIsNone(studio._locate(TITLE, place_id=77))
        self.launched[41] = APP + " placeId:77"
        self.refused()

    def test_the_plugin_connection_replaces_the_accessibility_permission(self):
        self.trusted.return_value = False
        problem = studio._problem(self.refused(), "locating_studio")
        self.assertEqual(problem["code"], "accessibility_required")
        self.assertIn("Privacy & Security", problem["message"])
        self.assertEqual(studio._locate(TITLE, self.CLIENT, 77), self.TARGET)

    def test_a_reused_pid_or_another_title_is_not_the_reported_studio(self):
        self.shown[40] = [mac_windows.Window("Another - Roblox Studio", False)]
        self.refused(self.CLIENT)
        self.lib.processes[40] = (APP, 300, {})
        self.trusted.return_value = False
        self.refused(self.CLIENT)

    def test_another_studio_with_the_same_title_never_replaces_one_that_closed(self):
        del self.lib.processes[40]
        self.shown[41] = [mac_windows.Window(TITLE, False)]
        self.assertIn("not the Studio that reported this place", str(self.refused(self.CLIENT)))
        # The PID in use again by a Studio with this very title.
        self.lib.processes[40] = (APP, 300, {})
        del self.lib.processes[41]
        self.assertIn("not the Studio that reported this place", str(self.refused(self.CLIENT)))

    def test_launch_hints_count_a_loading_studio_and_one_opened_by_hand(self):
        loading = APP + " -protocolString roblox-studio:1+placeId:77"
        self.launched = {40: loading}
        for shown, expected in (([], [40]), ([mac_windows.Window("Roblox Studio", False)], [40]), (OSError("busy"), [40]),
                                ([mac_windows.Window("Another - Roblox Studio", False)], [])):
            self.shown[40] = shown
            with self.subTest(shown=shown):
                self.assertEqual(studio.studio_pids(77, TITLE), expected)
        self.launched = {}
        self.shown[40] = [mac_windows.Window(TITLE, False)]
        self.assertEqual(studio.studio_pids(77, TITLE), [40])
        self.assertEqual(studio.studio_pids(77), [])

    def test_a_studio_that_may_have_the_place_without_showing_it_stops_a_second_copy(self):
        self.launched = {41: APP + " -protocolString roblox-studio:1+placeId:88"}
        for trusted, shown, error in ((False, [], studio._NeedsAccessibility), (True, [], studio._StudioUnsafe),
                                      (True, OSError("busy"), studio._StudioUnsafe)):
            self.trusted.return_value, self.shown[40] = trusted, shown
            with self.subTest(trusted=trusted, shown=shown), self.assertRaises(error) as caught:
                studio.studio_pids(77, TITLE)
            self.assertIn("(PID 40)", str(caught.exception))
        self.trusted.return_value = False
        with patch.object(studio, "_has_other_place", side_effect=lambda pid, place: pid == 40):
            self.assertEqual(studio.studio_pids(77, TITLE), [])  # its own bridge says that it has another place
        self.launched[40] = APP + " -protocolString roblox-studio:1+placeId:77"
        self.assertEqual(studio.studio_pids(77, TITLE), [40])

    def test_a_studio_that_closed_during_the_lookup_stops_nothing(self):
        self.trusted.return_value = False
        with patch.object(studio, "_mac_commands", return_value={99: APP}):
            self.assertEqual(studio.studio_pids(77, TITLE), [])

    def test_the_menu_saves_only_the_identified_place(self):
        with patch.object(mac_windows, "press_menu_item", return_value=True) as press:
            self.shown[40].append(mac_windows.Window("Output", False))
            self.assertEqual(studio._mac_action("save", self.TARGET), "clicked")
            press.assert_called_once_with(40, "File", "Save to Roblox")
            press.reset_mock()
            for shown in ([], OSError("busy"), [mac_windows.Window(TITLE, True)],
                          [mac_windows.Window("Another - Roblox Studio", False)],
                          [mac_windows.Window(TITLE, False), mac_windows.Window("Another - Roblox Studio", False)]):
                self.shown[40] = shown
                with self.subTest(shown=shown), self.assertRaises(studio._StudioUnsafe):
                    studio._mac_action("save", self.TARGET)
            self.shown[40] = [mac_windows.Window(TITLE, False)]
            with self.assertRaisesRegex(studio._StudioUnsafe, "process changed"):
                studio._mac_action("save", studio._Window(40, 99.5, 99.5, TITLE))
            self.trusted.return_value = False
            with self.assertRaises(studio._NeedsAccessibility):
                studio._mac_action("save", self.TARGET)
            press.assert_not_called()
            self.trusted.return_value = True
            press.return_value = False
            with self.assertRaisesRegex(studio._StudioUnsafe, "offers no File"):
                studio._mac_action("save", self.TARGET)

    def test_quit_goes_once_to_the_identified_process(self):
        with patch.object(mac_windows, "quit_application", return_value=True) as quit_application:
            studio.terminate(self.TARGET)
            quit_application.assert_called_once_with(40)
            quit_application.reset_mock()
            for title, blocked in ((TITLE, True), ("Another - Roblox Studio", False)):
                self.shown[40] = [mac_windows.Window(title, blocked)]
                with self.subTest(title=title, blocked=blocked), self.assertRaises(studio._StudioUnsafe):
                    studio.terminate(self.TARGET)
            self.shown[40] = [mac_windows.Window(TITLE, False)]
            self.lib.processes[40] = (APP, 300, {})
            with self.assertRaises(studio._StudioUnsafe):
                studio.terminate(self.TARGET)
            quit_application.assert_not_called()

    def test_a_pid_reused_while_its_windows_are_read_is_not_closed(self):
        def replaced(pid):
            self.lib.processes[40] = (APP, 300, {})
            return self.shown[pid]

        mac_windows.windows.side_effect = replaced
        with patch.object(mac_windows, "quit_application") as quit_application, \
                self.assertRaises(studio._StudioUnsafe):
            studio.terminate(self.TARGET)
        quit_application.assert_not_called()

    def test_a_dialog_after_the_request_is_reported_with_its_title(self):
        self.enterContext(patch.object(studio, "alive", return_value=True))
        self.shown[40] = [mac_windows.Window(TITLE, True), mac_windows.Window("Unsaved changes", True)]
        with self.assertRaises(studio._DialogOpen) as opened:
            studio._check_mac_dialog(self.TARGET)
        self.assertEqual(opened.exception.title, "Unsaved changes")
        self.shown[40] = OSError("closing")
        studio._check_mac_dialog(self.TARGET)

    def test_start_page_with_a_second_studio_open(self):
        home = {"id": "home", "name": "", "mode": "Unavailable", "state": "Place is not open"}
        other = {"id": "b", "placeId": 9, "mode": "Edit", "name": "Other", "pid": 41}
        target = studio._Window(40, 100.5, 100.5, studio.HOME_TITLE)
        self.shown[40] = [mac_windows.Window(studio.HOME_TITLE, False)]
        for rows, empty in (([dict(home, pid=40), other], True), ([home], True), ([home, other], False),
                            ([dict(home, pid=41)], False), ([dict(other, pid=40)], False)):
            with self.subTest(rows=rows), patch.object(studio, "_studio_rows", return_value=rows):
                self.assertIs(studio._mac_start_page(target, None, self.CLIENT), empty)
        self.shown[40] = [mac_windows.Window(TITLE, False)]
        with patch.object(studio, "_studio_rows", return_value=[dict(home, pid=40)]):
            self.assertFalse(studio._mac_start_page(target, None, self.CLIENT))


class Launch(MacCase):
    def setUp(self):
        super().setUp()
        self.now = 0.0
        self.step = lambda: None
        self.enterContext(patch.object(studio, "time", SimpleNamespace(monotonic=lambda: self.now, sleep=self.pause)))
        self.running, self.titles, self.events = {}, [], []
        self.enterContext(patch.object(studio, "_mac_commands", side_effect=lambda **_: self.running))
        self.enterContext(patch.object(studio, "_readable_titles", side_effect=lambda pid: self.titles))

    def pause(self, seconds):
        self.now += seconds
        self.step()

    def watch(self, heartbeat=lambda: None):
        self.now = 0.0
        return studio._watch_mac_launch({7}, heartbeat=heartbeat, progress=lambda **fields: self.events.append(fields))

    def test_returns_as_soon_as_the_plugin_answers(self):
        self.running = {7: APP, 40: APP}
        details = self.watch(lambda: "ready" if self.now >= 6 else None)
        self.assertEqual(details, {"place_window": False, "plugin": "ready"})
        self.assertLess(self.now, 7)

    def test_a_studio_that_never_starts_or_exits_ends_early(self):
        self.running = {7: APP}
        self.assertEqual(self.watch()["code"], "launch_failed")
        self.assertLess(self.now, 35)

        def exits():
            self.running = {7: APP, 40: APP} if self.now < 5 else {7: APP}

        self.step = exits
        self.assertEqual(self.watch()["code"], "launch_failed")
        self.assertLess(self.now, 10)

    def test_an_update_at_launch_is_not_a_failed_launch(self):
        def update():
            """Studio runs for 4 s, its installer for 40 s, then the new Studio."""
            self.running = {7: APP, 40: APP} if self.now < 4 else {7: APP, 50: APP} if self.now > 46 else {7: APP}
            self.lib.processes = {1: ("/sbin/launchd", 1, {})}
            if 4 <= self.now < 44:
                self.lib.processes[45] = APP + "Installer", 1, {}

        self.step = update
        self.assertEqual(self.watch(lambda: "ready" if self.now > 50 else None)["plugin"], "ready")
        # The new Studio never comes.
        self.step = lambda: (update(), self.running.pop(50, None))
        self.assertEqual(self.watch()["code"], "launch_failed")
        self.assertLess(self.now, 80)

    def test_login_and_a_silent_plugin(self):
        self.running = {7: APP, 40: APP}
        self.titles = ["Log In"]
        self.assertEqual(self.watch()["code"], "needs_login")
        self.titles = [TITLE]
        self.assertEqual(self.watch(), {"place_window": True, "code": "plugin_timeout"})
        self.assertLess(self.now, 30)
        self.assertTrue(self.events)
        self.titles = []
        self.assertEqual(self.watch()["code"], "launch_unconfirmed")
        self.assertLess(self.now, 95)

    def test_a_missing_application_says_so(self):
        with patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, "open")), \
                self.assertRaisesRegex(studio._StudioUnsafe, "RobloxStudio.app"):
            studio.launch_in_background("roblox-studio:1")


class Files(unittest.TestCase):
    """The folder watch, with the FSEvents stream played by a double."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.streams, self.opened = [], threading.Semaphore(0)
        case = self

        class Stream:
            def __init__(self, folders, changed):
                self.folders, self.changed, self.open = folders, changed, True
                case.streams.append(self)
                case.opened.release()

            def close(self):
                self.open = False

        self.enterContext(patch.object(mac_events, "Stream", Stream))
        self.services = self.enterContext(patch.object(mac_events, "_services"))
        self.folders = [root / "a", root / "b"]
        self.folders[0].mkdir()
        self.wake, self.stopped = threading.Event(), threading.Event()

    def test_a_change_wakes_the_bridge_and_a_new_folder_joins(self):
        names = [str(folder) for folder in self.folders]
        thread = threading.Thread(target=mac_events.watch, args=(names, self.wake, self.stopped),
                                  kwargs={"settle": 0, "poll": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(self.stopped.set)
        self.assertTrue(self.opened.acquire(timeout=30))
        self.assertEqual(self.streams[0].folders, names[:1])
        self.assertTrue(self.wake.wait(30), "saves made before the stream need a scan")
        self.wake.clear()
        self.streams[0].changed()
        self.assertTrue(self.wake.wait(30))
        self.wake.clear()
        self.folders[1].mkdir()
        self.assertTrue(self.opened.acquire(timeout=30))
        self.assertTrue(self.wake.wait(30), "saves made in the new folder before its stream need a scan")
        self.assertEqual((self.streams[0].open, self.streams[1].folders), (False, names))
        self.stopped.set()
        thread.join(30)
        self.assertEqual((thread.is_alive(), self.streams[1].open), (False, False))

    def test_the_bridge_uses_it_on_macos_and_scans_without_it(self):
        self.enterContext(patch.object(bridge_live, "sys", SimpleNamespace(platform="darwin")))
        self.enterContext(patch.object(bridge_live, "os", SimpleNamespace(name="posix")))
        watch = bridge_live.FolderWatch(self.folders, self.wake)
        self.addCleanup(watch.stopped.set)
        self.services.side_effect = OSError()
        self.assertFalse(watch.start())
        self.assertFalse(watch.active)
        self.services.side_effect = None
        self.assertTrue(watch.start())
        self.assertTrue(self.opened.acquire(timeout=30))


class PlayGuard(unittest.TestCase):
    """A Play must not outlive the server that started it."""

    def setUp(self):
        self.spawn = self.enterContext(patch.object(subprocess, "Popen", side_effect=self.helper))
        self.helpers = []
        self.guard = play_process._Guard()

    def helper(self, command, **options):
        self.assertTrue(options["start_new_session"])
        helper = mock.Mock(sent=b"", poll=mock.Mock(return_value=None))
        helper.stdin.write.side_effect = lambda text: setattr(helper, "sent", helper.sent + text)
        self.helpers.append(helper)
        return helper

    def test_the_helper_ends_only_what_was_still_running(self):
        killed = mock.Mock(side_effect=[ProcessLookupError(), None])
        with patch.object(play_guard.signal, "SIGKILL", 9, create=True):
            play_guard.watch([b"+300\n", b"+200\n", b"+100\n", b"-200\n", b"+1\n", b"+x\n", b"\n", b"+0"], killed)
        self.assertEqual(killed.call_args_list, [mock.call(100, 9), mock.call(300, 9)])

    def test_one_helper_serves_every_play_and_is_replaced_if_it_dies(self):
        for pid in (300, 200):
            self.guard.add(pid)
        self.guard.remove(300)
        self.assertEqual([helper.sent for helper in self.helpers], [b"+300\n+200\n-300\n"])
        self.helpers[0].poll.return_value = -9
        self.guard.add(100)
        self.assertEqual(self.helpers[1].sent, b"+100\n+200\n")
        self.guard.close()
        self.helpers[1].stdin.close.assert_called_once_with()

    def test_a_play_is_known_to_the_helper_from_its_start_until_it_was_killed(self):
        process = SimpleNamespace(pid=300)
        with patch.object(play_process, "_guard", self.guard), patch.object(play_process, "_kill_group") as kill:
            kill.side_effect = lambda _: self.assertEqual(self.helpers[0].sent, b"+300\n")
            close = play_process.own_group(process)
            self.assertEqual(self.helpers[0].sent, b"+300\n")
            close()
        kill.assert_called_once_with(process)
        self.assertEqual(self.helpers[0].sent, b"+300\n-300\n")

    def test_a_play_still_runs_when_the_helper_cannot_start(self):
        self.spawn.side_effect = OSError()
        self.guard.add(300)
        self.guard.remove(300)
        self.guard.close()


class OrphanBridge(unittest.TestCase):
    """A killed supervisor must not leave a bridge that holds the lock and that nobody supervises."""

    def end(self, *, started_by, parents, group=900):
        ended = threading.Event()
        signals = mock.Mock(killpg=mock.Mock(side_effect=lambda *_: ended.set()),
                            kill=mock.Mock(side_effect=lambda *_: ended.set()))
        system = SimpleNamespace(name="posix", environ=started_by, getpid=lambda: 900, getpgrp=lambda: group,
                                 getppid=mock.Mock(side_effect=parents), killpg=signals.killpg, kill=signals.kill)
        with patch.object(supervisor, "os", system), patch.object(supervisor.time, "sleep"):
            supervisor.end_with_supervisor()
            ended.wait(2 if parents else 0.05)
        self.assertEqual(started_by, {})  # nothing the bridge starts takes itself for a bridge
        return signals.mock_calls

    def test_it_ends_its_own_group_once_the_supervisor_is_gone(self):
        ours = {supervisor.SUPERVISOR_PID: "500"}
        self.assertEqual(self.end(started_by=dict(ours), parents=[500, 500, 1]), [mock.call.killpg(900, signal.SIGTERM)])
        self.assertEqual(self.end(started_by=dict(ours), parents=[1]), [mock.call.killpg(900, signal.SIGTERM)])
        # Without a group of its own, nothing else in that group is touched.
        self.assertEqual(self.end(started_by=dict(ours), parents=[1], group=77), [mock.call.kill(900, signal.SIGTERM)])

    def test_a_bridge_started_by_hand_follows_nobody(self):
        self.assertEqual(self.end(started_by={}, parents=[]), [])


@unittest.skipIf(os.name == "nt", "POSIX parents")
class OrphanBridgeProcess(unittest.TestCase):
    def test_killing_the_supervisor_ends_the_bridge(self):
        bridge = ("import os, time; from studioworkflow import supervisor; supervisor.end_with_supervisor(); "
                  "print(os.getpid(), flush=True); time.sleep(60)")
        host = ("import os, subprocess, sys, time\n"
                "from studioworkflow import supervisor\n"
                f"subprocess.Popen([sys.executable, '-c', {bridge!r}], start_new_session=True,\n"
                "                 env={**os.environ, supervisor.SUPERVISOR_PID: str(os.getpid())})\n"
                "time.sleep(60)\n")
        root = Path(play_process.__file__).resolve().parents[1]
        with subprocess.Popen([sys.executable, "-c", host], cwd=root, stdout=subprocess.PIPE) as server:
            child = int(server.stdout.readline())
            os.kill(child, 0)
            server.kill()
        for _ in range(600):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(child, signal.SIGKILL)
        self.fail("the bridge outlived its supervisor")


@unittest.skipIf(os.name == "nt", "Windows uses a job object")
class PlayGuardProcess(unittest.TestCase):
    def test_killing_the_server_ends_its_play(self):
        host = ("import subprocess, sys, time\n"
                "from studioworkflow import play_process\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
                "play_process.own_group(child)\n"
                "print(child.pid, flush=True)\n"
                "time.sleep(60)\n")
        root = Path(play_process.__file__).resolve().parents[1]
        with subprocess.Popen([sys.executable, "-c", host], cwd=root, stdout=subprocess.PIPE) as server:
            child = int(server.stdout.readline())
            os.kill(child, 0)
            server.kill()
        for _ in range(600):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(child, 9)
        self.fail("the Play outlived its server")


class TwoStudios(windows_case.TwoStudios):
    """Every two-game case again, with the names and the platform of macOS."""

    def setUp(self):
        self.enterContext(patch.object(windows_case, "STUDIO", "RobloxStudio"))
        super().setUp()
        self.platform.platform = "darwin"


if __name__ == "__main__":
    unittest.main()
