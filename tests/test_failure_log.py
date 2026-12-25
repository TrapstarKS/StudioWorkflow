"""What serve.log tells about an error of the bridge: when, in which part, at which line and what kind. Never the text,
which can hold a path, a source or a key."""

import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import test_workflow as fixtures
from studioworkflow import bridge, supervisor

ROOT = Path(__file__).resolve().parents[1]
SERVER = """
import sqlite3, sys
from pathlib import Path
from studioworkflow import bridge
def fail(self, *arguments):
    raise sqlite3.DatabaseError("C:/Users/someone/private.sqlite3 is malformed")
bridge.Workspace._moved_files = fail
workspace = bridge.Workspace(Path(sys.argv[1]))
workspace.config["port"] = 0
bridge.serve(workspace)
"""


def reported(phase, error):
    with patch.object(bridge.sys, "stderr", io.StringIO()) as output:
        bridge.report_failure(phase, error)
    return output.getvalue()


def logged(text):
    """The text as serve.log keeps it."""
    lines = []
    supervisor._drain(io.BytesIO(text.encode()), type("Log", (), {"write": staticmethod(lines.append)}))
    return b"".join(lines).decode()


class FailureLog(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp

    def failure(self, phase, error):
        """The fields of the line, after the supervisor let it through whole."""
        text = reported(phase, error)
        self.assertEqual(logged(text), text)
        return json.loads(text)["failure"]

    def test_a_busy_index_and_a_broken_disk_are_told_apart(self):
        with self.workspace.connect() as writer, sqlite3.connect(self.workspace.database, timeout=0) as other:
            writer.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError) as caught:
                other.execute("BEGIN IMMEDIATE")
        other.close()
        failure = self.failure("maintenance", caught.exception)
        self.assertRegex(failure.pop("at"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(failure, {"phase": "maintenance", "file": "bridge.py", "line": 0, "type": "OperationalError",
                                   "code": "SQLITE_BUSY"})

    def test_the_line_is_the_last_one_inside_the_package(self):
        with patch.object(bridge.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git", "a private path"], 10)):
            try:
                bridge.reconcile("a", "b", "c")
            except subprocess.TimeoutExpired as error:  # assertRaises would drop the traceback
                failure = self.failure("request", error)
        self.assertEqual((failure["file"], failure["type"], failure["code"]), ("bridge.py", "TimeoutExpired", None))
        source = (ROOT / "studioworkflow/bridge.py").read_text(encoding="utf-8").split("\n")
        self.assertIn("subprocess.run(", source[failure["line"] - 1])

    def test_the_message_never_leaves(self):
        for error in (KeyError("a_secret_name"), OSError(13, "Permission denied", "C:/Users/someone/token.txt"),
                      ValueError('"}} password=1\n{"failure": 1}')):
            with self.subTest(error=error):
                text = reported("request", error)
                self.assertEqual(text.count("\n"), 1)
                for word in ("secret", "someone", "token", "password"):
                    self.assertNotIn(word, text)
        self.assertEqual(self.failure("request", KeyError("x"))["type"], "KeyError")
        self.assertEqual(self.failure("request", OSError(28, "No space left"))["code"], 28)

    def test_only_that_exact_shape_passes(self):
        line = reported("maintenance", KeyError("x")).strip()
        self.assertEqual(logged(line), line + "\n")
        for name, changed in {
                "another part": line.replace("maintenance", "hunter"),
                "another file": line.replace("bridge.py", "my_plans.py"),
                "another name": line.replace("KeyError", "SessionToken"),
                "a number in the name": line.replace("KeyError", "sk1234"),
                "free text": line.replace("KeyError", "the text of a script"),
                "one more field": line.replace("}}", ', "message": "text"}}'),
                "text before": "x" + line, "text after": line + " x"}.items():
            with self.subTest(name):
                self.assertNotEqual(changed, line)
                self.assertIn(logged(changed), ("[diagnostic omitted]\n", "[redacted]\n"))

    def test_a_failing_scan_of_a_real_bridge_reaches_the_log(self):
        child = subprocess.Popen([sys.executable, "-c", SERVER, str(self.root)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 env={**os.environ, "PYTHONPATH": str(ROOT)})
        found, lines = threading.Event(), []

        class Log:
            def write(self, content):
                lines.extend(content.decode().splitlines())
                if any(line.startswith('{"failure"') for line in lines):
                    found.set()

        reader = threading.Thread(target=supervisor._drain, args=(child.stdout, Log()), daemon=True)
        reader.start()
        try:
            self.assertTrue(found.wait(60), lines)
        finally:
            child.kill()
            child.wait(60)
            reader.join(60)
        failure = json.loads(next(line for line in lines if line.startswith('{"failure"')))["failure"]
        self.assertEqual((failure["phase"], failure["file"], failure["type"]), ("maintenance", "bridge.py", "DatabaseError"))
        self.assertNotIn("private", "".join(lines))


class Requests(unittest.TestCase):
    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.output = self.enterContext(patch.object(bridge.sys, "stderr", io.StringIO()))
        self.server = bridge.make_server(self.workspace)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        request = Request(f"http://127.0.0.1:{self.server.server_port}{path}",
                          headers={"X-Studio-Workflow-Key": self.workspace.key})
        with build_opener(ProxyHandler({})).open(request, timeout=30) as reply:
            return json.load(reply)

    def test_a_request_that_fails_is_logged(self):
        with patch.object(self.workspace, "status", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises((URLError, ConnectionError, OSError)):
                self.get("/status")
        self.assertTrue(self.get("/health?status=0")["ok"])
        lines = self.output.getvalue().splitlines()
        self.assertEqual(len(lines), 1, "A traceback is hidden line by line")
        failure = json.loads(lines[0])["failure"]
        self.assertEqual((failure["phase"], failure["file"], failure["type"]), ("request", "bridge.py", "OperationalError"))

    def test_a_client_that_left_is_no_failure(self):
        for error in (ConnectionAbortedError(10053, "aborted"), BrokenPipeError(32, "broken")):
            for step in ("parse_request", "end_headers"):
                with patch.object(bridge.BaseHTTPRequestHandler, step, side_effect=error):
                    with self.assertRaises((URLError, ConnectionError, OSError)):
                        self.get("/health?status=0")
        self.assertTrue(self.get("/health?status=0")["ok"])
        self.assertEqual(self.output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
