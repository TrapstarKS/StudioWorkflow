"""The macOS modules against a real macOS. test_mac_port.py runs the same code on any system with doubles.

No Studio, no permission prompt and nothing outside a temporary folder."""

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studioworkflow import bridge_ports, mac_events, mac_process, mac_windows, studio

SLEEPER = "import time; time.sleep(60)"


@unittest.skipUnless(sys.platform == "darwin", "Needs macOS")
class NativeCase(unittest.TestCase):
    def child(self, *arguments):
        process = subprocess.Popen([sys.executable, "-c", SLEEPER, *arguments], stdout=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process


class Processes(NativeCase):
    def setUp(self):
        self.server = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        self.port = self.server.getsockname()[1]
        self.client = self.enterContext(socket.create_connection(("127.0.0.1", self.port)))
        self.accepted = self.enterContext(self.server.accept()[0])
        self.client_port = self.client.getsockname()[1]

    def test_loopback_sockets_of_this_process(self):
        rows = list(mac_process.loopback_rows(os.getpid()))
        self.assertIn((self.client_port, self.port, False), rows)
        self.assertIn((self.port, self.client_port, False), rows)
        self.assertIn((self.port, 0, True), rows)

    def test_the_connection_names_its_process(self):
        name = mac_process.process_identity(os.getpid())[0]
        with patch.object(mac_process, "STUDIO", name):
            self.assertEqual(mac_process.studio_connection(self.client_port, self.port), {os.getpid()})
        self.assertEqual(mac_process.studio_connection(self.client_port, self.port), set())

    def test_the_listener_of_a_port(self):
        self.assertEqual(mac_process.listener(self.port)[0], os.getpid())
        self.assertEqual(bridge_ports._owner(self.port)["pid"], os.getpid())

    def test_every_process_is_listed_and_others_are_skipped_without_an_error(self):
        pids = mac_process.pids()
        self.assertIn(os.getpid(), pids)
        self.assertIn(1, pids)
        self.assertIn(1, mac_process.named_pids("launchd"))
        started = time.monotonic()
        self.assertIsInstance(studio._mac_commands(names_only=True), dict)
        print(f"Studio lookup: {(time.monotonic() - started) * 1000:.0f} ms", file=sys.stderr)
        self.assertEqual(list(mac_process.loopback_rows(1)), [])

    def test_the_kernel_keeps_the_name_of_a_deleted_program(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / "RobloxStudio"
            shutil.copy("/bin/sleep", program)
            # An arm64 copy of a system program runs only with a signature of its own.
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", program], check=True, capture_output=True)
            child = subprocess.Popen([program, "30"])
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            for _ in range(1500):
                if child.pid in mac_process.studio_pids():
                    break
                time.sleep(0.02)
        self.assertIn(child.pid, mac_process.studio_pids())
        self.assertEqual(mac_process.process_identity(child.pid)[0], "RobloxStudio")

    def test_arguments_and_memory(self):
        child = self.child("roblox-studio:1+placeId:77+universeId:9")
        for _ in range(1500):  # the new program replaces the forked one
            line = mac_process.command_line(child.pid)
            if "placeId:77" in line:
                break
            time.sleep(0.02)
        self.assertEqual(studio.launch_places(line), {77})
        self.assertNotIn("PATH=", line)
        self.assertGreater(mac_process.resident_bytes(os.getpid()), 1 << 20)
        self.assertIsNone(mac_process.resident_bytes(2 ** 30))


class Windows(NativeCase):
    def test_permission_is_read_without_a_prompt_and_windows_never_look_empty_without_it(self):
        if not mac_windows.trusted():
            with self.assertRaises(mac_windows.NotTrusted):
                mac_windows.windows(os.getpid())
            return
        finder = subprocess.run(["/usr/bin/pgrep", "-x", "Finder"], capture_output=True, text=True).stdout.split()
        if finder:
            pid = int(finder[0])
            self.assertTrue(all(isinstance(window.title, str) for window in mac_windows.windows(pid)))
            with mac_windows._application(pid) as application:
                bar = mac_windows._copy(application, "AXMenuBar")
                roles = mac_windows._each(bar, "AXChildren", lambda item: mac_windows._text(item, "AXRole"))
                mac_windows.core_foundation().CFRelease(bar)
            self.assertIn("AXMenuBarItem", roles)
            self.assertFalse(mac_windows.press_menu_item(pid, "File", "No such item"))

    def test_quit_refuses_what_is_not_studio(self):
        child = self.child()
        try:
            self.assertFalse(mac_windows.quit_application(child.pid))
        except OSError:
            pass  # a framework Python can be registered as an application of its own
        time.sleep(0.3)
        self.assertIsNone(child.poll())


class Files(NativeCase):
    def test_a_save_wakes_quickly_and_the_stream_closes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "Files/ServerScriptService").mkdir(parents=True)
        wake, stopped = threading.Event(), threading.Event()
        thread = threading.Thread(target=mac_events.watch, args=([str(root / "Files")], wake, stopped), daemon=True)
        thread.start()
        self.addCleanup(stopped.set)
        time.sleep(0.5)
        wake.clear()
        for attempt in range(30):  # a busy Mac can start the stream after the first save
            started = time.monotonic()
            (root / "Files/ServerScriptService/Main.server.luau").write_text(f"return {attempt}\n")
            if wake.wait(1):
                break
        self.assertTrue(wake.is_set(), "no notice for a saved file")
        print(f"FSEvents notice: {(time.monotonic() - started) * 1000:.0f} ms", file=sys.stderr)
        stopped.set()
        thread.join(30)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
