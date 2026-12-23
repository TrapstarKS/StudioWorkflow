"""The macOS modules against a real macOS. test_mac_port.py runs the same code on any system with doubles.

No Studio, no permission prompt and nothing outside a temporary folder."""

import ctypes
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
        # launchd belongs to root. Its name and its owner are told to everybody, so it is never this user's process.
        self.assertEqual(mac_process._name(mac_process._libproc(), 1), "launchd")
        self.assertEqual(mac_process.owner(1), 0)
        self.assertEqual(1 in mac_process.named_pids("launchd"), os.getuid() == 0)
        self.assertIsNotNone(mac_process.process_identity(1))
        started = time.monotonic()
        self.assertIsInstance(studio._mac_commands(names_only=True), dict)
        print(f"Studio lookup: {(time.monotonic() - started) * 1000:.0f} ms", file=sys.stderr)
        self.assertEqual(list(mac_process.loopback_rows(1)), [])

    def waiting_program(self, program):
        """Start `program`, a small file that only waits. macOS can refuse a copy of its own programs."""
        def compiled():
            source = program.with_suffix(".c")
            source.write_text("#include <unistd.h>\nint main(void) { return (int)sleep(60); }\n")
            subprocess.run(["/usr/bin/cc", "-o", program, source], check=True, capture_output=True)

        def copied():
            shutil.copy("/bin/sleep", program)

        def signed():
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", program], check=True, capture_output=True)

        # Without the command line tools, cc only asks the person to install them.
        tools = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True).returncode == 0
        for prepare in ((compiled,) if tools else ()) + (copied, signed):
            try:
                prepare()
                child = subprocess.Popen([program, "60"], stderr=subprocess.DEVNULL)
            except (OSError, subprocess.CalledProcessError):
                continue
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            for _ in range(1500):
                if child.pid in mac_process.studio_pids():
                    return child
                if child.poll() is not None:
                    break
                time.sleep(0.02)
        self.skipTest("macOS runs no small program here: install the command line tools with xcode-select --install")

    def test_the_kernel_keeps_the_name_of_a_deleted_program(self):
        with tempfile.TemporaryDirectory() as folder:
            child = self.waiting_program(Path(folder) / "RobloxStudio")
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
        self.assertEqual(mac_process.owner(os.getpid()), os.getuid())
        self.assertGreater(mac_process.resident_bytes(os.getpid()), 1 << 20)
        self.assertIsNone(mac_process.resident_bytes(2 ** 30))


class Certificates(NativeCase):
    def test_a_python_without_certificates_finds_those_of_macos(self):
        """As the one of python.org before its Install Certificates runs."""
        code = ("import ssl; from studioworkflow.packages import tls_context; "
                "print(len(ssl.create_default_context().get_ca_certs()), len(tls_context().get_ca_certs()))")
        answer = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True, env={
            **os.environ, "PYTHONPATH": str(Path(studio.__file__).parents[1]), "SSL_CERT_FILE": "/missing", "SSL_CERT_DIR": "/missing"})
        own, found = map(int, answer.stdout.split())
        self.assertEqual(own, 0)
        self.assertGreater(found, 50)


class Windows(NativeCase):
    def test_permission_is_read_without_a_prompt_and_windows_never_look_empty_without_it(self):
        if not mac_windows.trusted():
            with self.assertRaises(mac_windows.NotTrusted):
                mac_windows.windows(os.getpid())
            return
        finder = subprocess.run(["/usr/bin/pgrep", "-x", "Finder"], capture_output=True, text=True).stdout.split()
        if not finder:
            self.skipTest("Finder is not running: there is no login session on the screen")
        pid = int(finder[0])
        lib = mac_windows._accessibility()
        with mac_windows._application(pid) as application:
            key, bar = mac_windows.cf_string("AXMenuBar"), ctypes.c_void_p()
            status = lib.AXUIElementCopyAttributeValue(application, key, ctypes.byref(bar))
            mac_windows.core_foundation().CFRelease(key)
            # cannot complete, not implemented and disabled: Finder or the session answers nobody.
            if status in (-25204, -25208, -25211):
                self.skipTest(f"Finder does not answer Accessibility in this session ({status})")
            self.assertEqual(status, 0)
            try:
                roles = mac_windows._each(bar.value, "AXChildren", lambda item: mac_windows._text(item, "AXRole"))
                self.assertIn("AXMenuBarItem", roles)
                self.assertTrue(all(isinstance(window.title, str) for window in mac_windows.windows(pid)))
                self.assertFalse(mac_windows.press_menu_item(pid, "File", "No such item"))
            except OSError as error:
                if "-25204" not in str(error):
                    raise
                self.skipTest(f"Finder stopped answering Accessibility within a second ({error})")
            finally:
                mac_windows.core_foundation().CFRelease(bar)

    def test_quit_refuses_what_is_not_studio(self):
        child = self.child()
        try:
            self.assertFalse(mac_windows.quit_application(child.pid))
        except OSError:
            pass  # a framework Python can be registered as an application of its own
        time.sleep(0.3)
        self.assertIsNone(child.poll())


class Files(NativeCase):
    def notice(self, root, watched, seconds):
        """Milliseconds from a save under `root` to the notice for the folder `watched`, or None."""
        wake, stopped = threading.Event(), threading.Event()
        thread = threading.Thread(target=mac_events.watch, args=([str(watched)], wake, stopped), daemon=True)
        thread.start()
        self.addCleanup(stopped.set)
        self.assertTrue(wake.wait(30), "the stream did not start")
        time.sleep(0.5)  # the folders created before can still be reported
        wake.clear()
        started = time.monotonic()
        (root / "Files/ServerScriptService/Main.server.luau").write_text("return 1\n")
        found = round((time.monotonic() - started) * 1000) if wake.wait(seconds) else None
        stopped.set()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        return found

    def test_a_save_wakes_quickly_and_the_stream_closes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "Files/ServerScriptService").mkdir(parents=True)
        found = self.notice(root, root / "Files", 30)
        self.assertIsNotNone(found, "no notice for a saved file")
        print(f"FSEvents notice: {found} ms", file=sys.stderr)
        if (root / "files").is_dir():  # a disk that ignores case. Without a notice the bridge still finds it by a scan.
            print(f"FSEvents notice with another case in the path: {self.notice(root, root / 'files', 5)} ms",
                  file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
