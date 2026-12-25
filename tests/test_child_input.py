"""The MCP server always has a read pending on its standard input. On Windows a program that inherits it stops there
before its first line, and no timeout frees the call."""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest

import test_workflow as fixtures

ROOT = Path(__file__).resolve().parents[1]
SERVER = """
import json, queue, subprocess, sys, threading
from pathlib import Path
from studioworkflow import bridge, mcp
threading.Thread(target=mcp.read_messages, args=(sys.stdin, queue.Queue()), daemon=True).start()
# One program that does not share the input gives the read time to be pending.
subprocess.run(["git", "--version"], stdin=subprocess.DEVNULL, capture_output=True)
if sys.argv[1] == "rebase":
    answer = bridge.reconcile("a\\nb\\nc\\n", "A\\nb\\nc\\n", "a\\nb\\nC\\n")
else:
    workspace = bridge.Workspace(Path(sys.argv[2]))
    workspace.config["heartbeat_timeout_seconds"] = 3600
    answer = {"scripts": workspace.checkpoint("main")["scripts"]}
print(json.dumps(answer), flush=True)
"""


class PendingRead(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot

    def answer(self, *arguments):
        child = subprocess.Popen([sys.executable, "-c", SERVER, *map(str, arguments)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(ROOT)})
        gave_up = threading.Event()

        def end_input():
            gave_up.set()
            child.stdin.close()

        limit = threading.Timer(60, end_input)
        limit.start()
        try:
            line = child.stdout.readline()
        finally:
            limit.cancel()
            limit.join()
            child.stdin.close()
            child.wait(60)
            child.stdout.close()
        self.assertFalse(gave_up.is_set(), "It went on only when the client ended its input")
        self.assertTrue(line, "It failed")
        return json.loads(line)

    def test_a_merge_answers(self):
        self.assertEqual(self.answer("rebase"), {"action": "merge", "content": "A\nb\nC\n"})

    def test_a_checkpoint_answers(self):
        self.snapshot()
        self.assertEqual(self.answer("checkpoint", self.root), {"scripts": 1})


class EveryLaunch(unittest.TestCase):
    def test_a_program_with_its_output_redirected_never_inherits_the_input(self):
        """With no stream redirected, Windows hands over none of them."""
        shared = []
        for path in sorted((ROOT / "studioworkflow").glob("*.py")):
            for call in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and ast.unparse(call.func) in ("subprocess.run", "subprocess.Popen", "subprocess.check_output")):
                    continue
                names = {keyword.arg for keyword in call.keywords}
                if names & {"capture_output", "stdout", "stderr"} and not names & {"stdin", "input"}:
                    shared.append(f"{path.name}:{call.lineno}")
        self.assertEqual(shared, [])


if __name__ == "__main__":
    unittest.main()
