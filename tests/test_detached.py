"""Only processes of this test: a stand-in for the desktop shell, a caller and a service that sleeps."""

import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from studioworkflow import detached, installation, mcp, studio, supervisor

PACKAGE = str(Path(__file__).resolve().parents[1])
SLEEP = "import time; time.sleep(60)"
REAL = getattr(sys, "_base_executable", sys.executable)  # python.exe of a venv is one more process
CALLER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from studioworkflow import detached
detached._shell_pid = lambda: int(sys.argv[3])
start = detached._direct if sys.argv[2] == "child" else lambda command, *rest: detached.start(command)
print(start([sys.argv[4], "-c", sys.argv[5]], -3, None, None).pid, flush=True)
time.sleep(60)
"""


def parents():
    """PID -> parent PID of every process, as a client reads them."""
    if os.name != "nt":
        lines = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, check=True,
                               stdin=subprocess.DEVNULL).stdout.splitlines()
        return dict(map(int, line.split()) for line in lines)
    snapshot = mcp._kernel32.CreateToolhelp32Snapshot(0x2, 0)
    entry, found = mcp._ProcessEntry(dwSize=ctypes.sizeof(mcp._ProcessEntry)), {}
    try:
        more = mcp._kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[entry.th32ProcessID] = entry.th32ParentProcessID
            more = mcp._kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        mcp._kernel32.CloseHandle(snapshot)
    return found


def below(root):
    tree, found = parents(), {root}
    while more := {pid for pid, parent in tree.items() if parent in found and pid not in found}:
        found |= more
    return found - {root}


class DetachedTest(unittest.TestCase):
    def setUp(self):
        # Windows can take a moment to let go of the log of a process that ended.
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.folder = Path(self.enterContext(folder)).resolve()
        self.enterContext(patch.object(detached, "OUTSIDE", False))  # a supervisor tested in this process sets it
        self.shell = self.process([REAL, "-c", SLEEP])

    def process(self, command, **options):
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, **options)
        self.addCleanup(lambda: (child.kill(), child.wait(), child.stdout and child.stdout.close()))
        return child

    def end(self, pid):
        if mcp.process_identity(pid) is not None:
            os.kill(pid, signal.SIGTERM)

    def gone(self, pid):
        deadline = time.monotonic() + 10
        while mcp.process_identity(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        return mcp.process_identity(pid) is None

    def caller(self, kind, **options):
        caller = self.process([REAL, "-c", CALLER, PACKAGE, kind, str(self.shell.pid), REAL, SLEEP],
                              stdout=subprocess.PIPE, **options)
        pid = int(caller.stdout.readline())
        self.addCleanup(self.end, pid)
        return caller, pid

    def test_the_tree_of_the_caller_never_reaches_a_service(self):
        caller, child = self.caller("child")
        self.assertIn(child, below(caller.pid))
        caller, service = self.caller("service")
        self.assertNotIn(service, below(caller.pid))
        self.assertEqual(parents()[service], self.shell.pid if os.name == "nt" else parents()[service])

    @unittest.skipUnless(os.name == "nt", "taskkill")
    def test_a_client_that_kills_its_whole_tree_leaves_the_service(self):
        for kind, survives in (("child", False), ("service", True)):
            with self.subTest(kind=kind):
                caller, pid = self.caller(kind)
                subprocess.run(["taskkill", "/PID", str(caller.pid), "/T", "/F"], check=True, timeout=30,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                caller.wait(10)
                self.assertEqual(mcp.process_identity(pid) is not None if survives else not self.gone(pid), survives)

    @unittest.skipUnless(os.name == "nt", "Job objects")
    def test_a_job_that_closes_with_the_client_leaves_the_service(self):
        from studioworkflow import play_process
        for kind, survives in (("child", False), ("service", True)):
            with self.subTest(kind=kind):
                gate = self.folder / kind
                wait = f"import os,time\nwhile not os.path.exists({str(gate)!r}): time.sleep(0.01)\n"
                caller = self.process([REAL, "-c", wait + CALLER, PACKAGE, kind, str(self.shell.pid), REAL, SLEEP],
                                      stdout=subprocess.PIPE)
                end_job = play_process._windows_job(caller)
                gate.touch()
                pid = int(caller.stdout.readline())
                self.addCleanup(self.end, pid)
                end_job()
                caller.wait(10)
                self.assertEqual(mcp.process_identity(pid) is not None if survives else not self.gone(pid), survives)

    def test_a_service_gets_its_output_folder_environment_and_exit_code(self):
        code = ("import os,sys\nprint(os.getcwd(), os.environ['PLACE'], sys.stdin.read() == '', flush=True)\n"
                "print('problem', file=sys.stderr, flush=True)\nsys.exit(4)")
        path = self.folder / "service.log"
        with patch.object(detached, "_shell_pid", return_value=self.shell.pid, create=True), path.open("ab") as log:
            service = detached.start([REAL, "-c", code], log=log, cwd=self.folder,
                                     env=dict(os.environ, PLACE="a=b \u00e9", PYTHONIOENCODING="utf-8"))
        deadline = time.monotonic() + 10
        while service.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(service.returncode, 4 if os.name == "nt" else detached.UNKNOWN)
        self.assertEqual(path.read_text(encoding="utf-8").split("\n")[:2],
                         [f"{self.folder} a=b \u00e9 True", "problem"])

    def test_a_service_handed_over_has_no_parent_left(self):
        path = self.folder / "service.log"
        code = "import time; print('up', flush=True); time.sleep(60)"
        with path.open("ab") as log:
            service = detached._below_init([REAL, "-c", code], log, self.folder, None)
        self.addCleanup(self.end, service.pid)
        parent = parents()[service.pid]
        if os.name == "nt":  # an exited handover can still be in the process snapshot
            self.assertTrue(self.gone(parent), path.read_text(errors="replace"))
            deadline = time.monotonic() + 10
            while parent in parents() and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertNotIn(service.pid, below(os.getpid()))
        deadline = time.monotonic() + 10
        while not path.read_bytes().endswith(b"\n") and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(path.read_text().strip(), "up")
        self.assertIsNone(service.poll())
        self.end(service.pid)
        self.assertTrue(self.gone(service.pid))
        self.assertEqual((service.poll(), service.returncode), (detached.UNKNOWN,) * 2)
        with self.assertRaises(FileNotFoundError):
            detached._below_init([str(self.folder / "missing")], subprocess.DEVNULL, None, None)

    def test_a_later_process_with_the_same_pid_is_not_the_service(self):
        service = detached.Orphan(4321)
        now = time.time()
        for identity, code in ((("tc", now), None), ((None, None), None), (("other", now + 60), detached.UNKNOWN)):
            with self.subTest(identity=identity), patch.object(mcp, "process_identity", return_value=identity):
                self.assertEqual(service.poll(), code)

    @unittest.skipUnless(os.name == "nt", "Windows windows")
    def test_a_window_the_user_works_in_outlives_the_session_that_opened_it(self):
        quiet = Path(REAL).with_name("pythonw.exe")  # no console on the screen of whoever runs this
        if not quiet.is_file():
            self.skipTest("pythonw.exe is not installed")
        path = self.folder / "window.txt"
        code = ("import os,sys,subprocess,ctypes,time\n"
                f"sys.path.insert(0, {PACKAGE!r})\n"
                "from studioworkflow.detached import _StartupInfo\n"
                "info = _StartupInfo(); ctypes.windll.kernel32.GetStartupInfoW(ctypes.byref(info))\n"
                f"with open({str(path)!r}, 'w') as file:\n"
                "    print(os.getpid(), os.getppid(), info.flags & 1, info.show, file=file)\n"
                "time.sleep(60)")
        with patch.object(detached, "_shell_pid", return_value=self.shell.pid):
            self.assertTrue(detached.open_window([str(quiet), "-c", code], 7))
        deadline = time.monotonic() + 20
        while not (path.exists() and path.read_text().endswith("\n")) and time.monotonic() < deadline:
            time.sleep(0.02)
        pid, *found = map(int, path.read_text().split())
        self.addCleanup(self.end, pid)
        self.assertEqual(found, [self.shell.pid, 1, 7])

    def test_studio_opens_as_a_window_of_the_user_or_as_before(self):
        registry = SimpleNamespace(HKEY_CLASSES_ROOT=0, QueryValue=lambda root, key: '"C:\\Studio.exe" %1')
        for opened in (True, False):
            with self.subTest(opened=opened), patch.dict(sys.modules, winreg=registry), \
                    patch.object(detached, "open_window", return_value=opened) as window, \
                    patch.object(studio, "subprocess", Mock(STARTF_USESHOWWINDOW=1)) as processes:
                processes.STARTUPINFO.return_value.dwFlags = 0
                studio.launch_minimized("roblox-studio:1")
                window.assert_called_once_with(["C:\\Studio.exe", "roblox-studio:1"], 7)
                self.assertEqual(processes.Popen.call_count, not opened)

    def test_a_program_that_is_missing_raises(self):
        with patch.object(detached, "_shell_pid", return_value=self.shell.pid, create=True), \
                self.assertRaises(FileNotFoundError):
            detached.start([str(self.folder / "missing")])

    @unittest.skipUnless(os.name == "nt", "Windows tokens")
    def test_without_a_shell_of_the_same_rights_the_service_starts_as_before(self):
        mine = detached._rights(detached._kernel32.GetCurrentProcess())
        self.assertEqual([len(part) for part in mine], [8, 4])
        other = (0x2000 if mine[1] == (0x3000).to_bytes(4, "little") else 0x3000).to_bytes(4, "little")
        for name, changes in (("no shell", dict(_shell_pid=lambda: 0)),
                              ("other rights", dict(_shell_pid=lambda: self.shell.pid,
                                                    _rights=iter([mine, (mine[0], other)]).__next__)),
                              ("restricted", dict(_shell_pid=lambda: self.shell.pid, _rights=lambda process: None))):
            if "_rights" in changes and name == "other rights":
                step = changes["_rights"]
                changes["_rights"] = lambda process: step()
            with self.subTest(name), patch.multiple(detached, **changes), \
                    patch.object(detached, "_direct", return_value="child") as direct, \
                    patch.object(detached._kernel32, "CreateProcessW", side_effect=AssertionError):
                self.assertEqual(detached.start(["service"]), "child")
                direct.assert_called_once_with(["service"], subprocess.DEVNULL, None, None)

    def test_every_service_starts_here(self):
        with patch.object(detached, "start", return_value="service") as start, \
                patch.object(subprocess, "Popen", side_effect=AssertionError):
            self.assertEqual(mcp.spawn(["observer", "--root", "x"], None), "service")
            workspace = type("Workspace", (), {"root": self.folder})
            self.assertEqual(installation._start_direct(workspace), "service")
            with patch("studioworkflow.binaries.core_binary", return_value=(REAL, "prebuilt")):
                self.assertEqual(supervisor._spawn_daemon(self.folder), "service")
        self.assertEqual(start.call_args_list[1].kwargs["cwd"], self.folder)
        self.assertEqual(start.call_count, 3)


if __name__ == "__main__":
    unittest.main()
