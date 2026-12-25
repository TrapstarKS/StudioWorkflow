"""What a new MCP server does before its first answer. The client waits for all of it each time a chat opens."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import venv

from studioworkflow import mcp_health, mcp_transport, prebuilt

ROOT = Path(__file__).resolve().parents[1]
INITIALIZE = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}) + "\n"


def python(*arguments, **options):
    return subprocess.run([sys.executable, *arguments], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                          timeout=60, **options)


class Loading(unittest.TestCase):
    def test_a_status_does_not_load_the_arithmetic_of_a_recording(self):
        with tempfile.TemporaryDirectory() as folder:
            run = python("-c", "import sys; from studioworkflow import play_video; play_video.encoder_status(sys.argv[1]); "
                               "print(sorted({'fractions', 'decimal'} & set(sys.modules)))", folder)
        self.assertEqual((run.returncode, run.stdout.strip()), (0, "[]"), run.stderr)

    def test_the_process_that_relays_does_not_load_the_server(self):
        with tempfile.TemporaryDirectory() as folder:
            run = python("-X", "importtime", "-m", "studioworkflow.mcp", "--root", folder, input="")
        loaded = {line.rsplit("|", 1)[1].strip() for line in run.stderr.splitlines() if line.startswith("import time:")}
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        self.assertIn("studioworkflow.mcp_transport", loaded)
        self.assertEqual({name for name in loaded if name.startswith("studioworkflow")},
                         {"studioworkflow", "studioworkflow.mcp_tools", "studioworkflow.mcp_transport",
                          "studioworkflow.turns"})
        self.assertFalse(loaded & {"http.client", "sqlite3", "hashlib"})

    def test_the_server_loads_no_module_that_a_first_status_does_not_use(self):
        run = python("-c", "import sys, studioworkflow.mcp; print(*sys.modules, sep='\\n')")
        loaded = set(run.stdout.split())
        self.assertIn("studioworkflow.mcp", loaded, run.stderr[-2000:])
        if sys.platform == "linux":  # there uuid.py of Python 3.11 and 3.12 imports it
            loaded.discard("platform")
        self.assertFalse(loaded & {"argparse", "gettext", "zipfile", "platform", "plistlib", "logging",
                                   "concurrent.futures", "importlib.metadata"})

    def test_the_code_in_memory_is_the_one_the_first_status_compares_with(self):
        run = python("-c", "from studioworkflow import mcp_health as h; h.code_fingerprint.__wrapped__ = None; "
                           "print(h.LOADED == h.fingerprint() is not None)")
        self.assertEqual(run.stdout.strip(), "True", run.stderr[-2000:])


class InstalledVersion(unittest.TestCase):
    def setUp(self):
        self.site = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(mcp_health, "PACKAGE_ROOT", self.site / "studioworkflow"))
        self.read = self.enterContext(patch("importlib.metadata.version", return_value="9.9.9"))

    def test_it_comes_from_the_name_of_the_folder_pip_leaves(self):
        (self.site / "studioworkflow-1.8.4.dist-info").mkdir()
        (self.site / "studioworkflowish-3.0.dist-info").mkdir()
        self.assertEqual(mcp_health.installed_version(), "1.8.4")
        self.read.assert_not_called()

    def test_none_or_two_are_left_to_the_library(self):
        import importlib.metadata
        self.assertEqual(mcp_health.installed_version(), "9.9.9")
        for version in ("1.8.3", "1.8.4"):  # an update that was interrupted
            (self.site / f"studioworkflow-{version}.dist-info").mkdir()
        self.assertEqual(mcp_health.installed_version(), "9.9.9")
        self.read.side_effect = importlib.metadata.PackageNotFoundError
        self.assertIsNone(mcp_health.installed_version())


class InstalledTools(unittest.TestCase):
    def test_two_callers_read_the_same_tool_once(self):
        with tempfile.TemporaryDirectory() as folder:
            tool = Path(folder) / "tool"
            tool.write_bytes(b"x" * 1000)
            reading, release = threading.Event(), threading.Event()
            original = prebuilt._file_hash

            def slow(path):
                reading.set()
                release.wait(10)
                return original(path)

            answers = []
            with patch.object(prebuilt, "_file_hash", side_effect=slow) as read:
                callers = [threading.Thread(target=lambda: answers.append(prebuilt.probe_hash(tool, tool.stat())))
                           for _ in range(2)]
                callers[0].start()
                self.assertTrue(reading.wait(10))
                callers[1].start()
                callers[1].join(0.2)
                release.set()
                for caller in callers:
                    caller.join(10)
            self.assertEqual(read.call_count, 1)
        self.assertEqual(answers, [prebuilt.hashlib.sha256(b"x" * 1000).hexdigest()] * 2)

    def test_a_tool_longer_than_one_piece_has_the_same_hash(self):
        data = os.urandom(1000)
        with tempfile.TemporaryDirectory() as folder, patch.object(prebuilt, "READ_BYTES", 64):
            tool = Path(folder) / "tool"
            tool.write_bytes(data)
            self.assertEqual(prebuilt._file_hash(tool), prebuilt.hashlib.sha256(data).hexdigest())

    @unittest.skipUnless(os.name == "nt", "WMI")
    def test_the_architecture_of_windows_does_not_come_from_wmi(self):
        import platform
        prebuilt._machine.cache_clear()
        with patch.object(platform, "machine", side_effect=AssertionError("asked WMI")):
            found = prebuilt._machine()
        self.assertIn(found, ("amd64", "arm64", "x86"))  # platform.machine() itself is empty when WMI is busy


@unittest.skipUnless(os.name == "nt", "Windows")
class WindowsProcesses(unittest.TestCase):
    def test_the_worker_of_a_venv_is_one_process_and_still_in_the_venv(self):
        with tempfile.TemporaryDirectory() as folder:
            venv.create(folder, with_pip=False)
            scripts = Path(folder) / "Scripts/python.exe"
            code = ("from studioworkflow import mcp_transport as t; import subprocess, sys; p = t.Proxy(None, None); "
                    "print(subprocess.run([p.command[0], '-c', 'import os, sys; print(os.getppid(), sys.prefix, "
                    "sys.executable, sep=chr(10))'], env=p.environment, capture_output=True, text=True).stdout, "
                    "__import__('os').getpid(), p.command[0], sep=chr(10))")
            run = subprocess.run([scripts, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60,
                                 env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"}, encoding="utf-8")
            parent, prefix, executable, _, relay, started = run.stdout.splitlines()
            self.assertEqual(parent, relay, run.stderr)
            self.assertTrue(os.path.samefile(prefix, folder))
            self.assertTrue(os.path.samefile(executable, scripts))
            self.assertFalse(os.path.samefile(started, scripts))

    def test_the_server_of_the_plugin_is_one_process_and_still_in_the_venv(self):
        with tempfile.TemporaryDirectory() as folder:
            venv.create(folder, with_pip=False)
            scripts = Path(folder) / "Scripts/python.exe"
            environment = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"}
            code = "import sys; from studioworkflow.installation import claude_plugin as p; print(p(sys.argv[1])['plugin'])"
            made = subprocess.run([scripts, "-c", code, Path(folder) / "market"], cwd=ROOT, capture_output=True,
                                  text=True, timeout=60, env=environment, encoding="utf-8")
            self.assertEqual(made.returncode, 0, made.stderr)
            registered = json.loads((Path(made.stdout.strip()) / ".mcp.json").read_text(encoding="utf-8"))
            server = registered["mcpServers"]["studioworkflow"]
            code = ("import os, sys; from studioworkflow.mcp_transport import Proxy; print(os.getpid(), sys.prefix, "
                    "sys.executable, Proxy(None, None).command[0], os.environ.get('__PYVENV_LAUNCHER__'), sep=chr(10))")
            with subprocess.Popen([server["command"], "-c", code], cwd=ROOT, stdout=subprocess.PIPE, text=True,
                                  env={**environment, **server.get("env", {})}, encoding="utf-8") as process:
                pid, prefix, executable, worker, inherited = process.communicate(timeout=60)[0].splitlines()
            self.assertEqual(int(pid), process.pid)
            self.assertTrue(os.path.samefile(prefix, folder))
            self.assertTrue(os.path.samefile(executable, scripts))
            self.assertTrue(os.path.samefile(worker, server["command"]), "its worker has no launcher either")
            self.assertEqual(inherited, "None")

    def test_both_processes_ask_for_turns(self):
        import ctypes
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetPriorityClass.argtypes = (ctypes.c_void_p,)
        python = sys._base_executable  # the python.exe of a venv only starts this one and waits: it asks for nothing
        with subprocess.Popen([python, "-c", "input()"], stdin=subprocess.PIPE,
                              creationflags=subprocess.ABOVE_NORMAL_PRIORITY_CLASS) as process:
            highest = kernel.GetPriorityClass(int(process._handle))  # a job object may hold every process of a run lower
            process.communicate(b"\n")
        self.assertIn(highest, (subprocess.ABOVE_NORMAL_PRIORITY_CLASS, subprocess.NORMAL_PRIORITY_CLASS,
                                subprocess.BELOW_NORMAL_PRIORITY_CLASS, subprocess.IDLE_PRIORITY_CLASS))
        for worker in ([], ["--worker"]):
            with self.subTest(worker=worker), tempfile.TemporaryDirectory() as folder:
                process = subprocess.Popen([python, "-m", "studioworkflow.mcp", *worker, "--root", folder], cwd=ROOT,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                           creationflags=subprocess.NORMAL_PRIORITY_CLASS, text=True, encoding="utf-8")
                with process:
                    process.stdin.write(INITIALIZE)
                    process.stdin.flush()
                    self.assertEqual(json.loads(process.stdout.readline())["id"], 1)
                    self.assertEqual(kernel.GetPriorityClass(int(process._handle)), highest)
                    process.stdin.close()
                    process.wait(30)


class Arguments(unittest.TestCase):
    def test_the_worker_gets_the_root_and_the_tool_list(self):
        with patch.dict(os.environ), patch.object(mcp_transport, "serve") as serve, \
                patch.object(mcp_transport, "ask_for_turns"):
            mcp_transport.main(["--root", "folder", "--tools", "short"])
            serve.assert_called_once_with("folder")
            proxy = mcp_transport.Proxy("folder", None)
            self.assertEqual(proxy.command[-3:], ["--worker", "--root", "folder"])
            self.assertEqual((proxy.environment or os.environ).get(mcp_transport.mcp_tools.LIST), "short")


if __name__ == "__main__":
    unittest.main()
