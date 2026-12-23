import json
from pathlib import Path
import socket
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_workflow as fixtures
from studioworkflow import mcp
from studioworkflow.bridge import make_server


class ConsoleTest(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp

    def send(self, lines, source="server", **extra):
        return self.workspace.receive_console({"place_id": 1, "source": source, "lines": lines, **extra})

    def test_lines_fold_repeats_and_follow_the_cursor(self):
        self.send([{"at": 1, "level": "output", "text": "loaded"}] +
                  [{"at": 2, "level": "error", "text": "ContentId failed"}] * 300 +
                  [{"at": 3, "level": "warning", "text": "slow"}])
        first = self.workspace.console("main")
        self.assertEqual([(line["text"], line.get("count")) for line in first["lines"]],
                         [("loaded", None), ("ContentId failed", 300), ("slow", None)])
        self.assertEqual(first["total"], 302)
        self.send([{"at": 4, "level": "error", "text": "boom"}], source="client")
        after = self.workspace.console("main", since=first["next"])
        self.assertEqual([(line["text"], line["source"]) for line in after["lines"]], [("boom", "client")])
        # A cursor from an index that was recreated is ahead of every line of the new one.
        self.assertEqual(self.workspace.console("main", since=first["next"] + 500), self.workspace.console("main"))
        errors = self.workspace.console("main", levels=["error"], source="server")
        self.assertEqual([line["text"] for line in errors["lines"]], ["ContentId failed"])
        self.assertEqual([line["text"] for line in self.workspace.console("main", contains="BOO")["lines"]], ["boom"])
        self.assertEqual(self.workspace.console("hub")["lines"], [])

    def test_rejects_bad_batches_and_reports_dropped_lines(self):
        for payload in ({"place_id": 99, "source": "server", "lines": []},
                        {"place_id": 1, "source": "nowhere", "lines": []},
                        {"place_id": 1, "source": "edit", "lines": [{"text": 5}]}):
            with self.assertRaises(ValueError):
                self.workspace.receive_console(payload)
        self.send([{"text": "x" * 10000, "level": "bogus"}], dropped=7)
        lines = self.workspace.console("main")["lines"]
        self.assertEqual((len(lines[0]["text"]), lines[0]["level"]), (4000, "output"))
        self.assertIn("7 console lines were dropped", lines[1]["text"])

    def test_keeps_only_the_newest_lines(self):
        from studioworkflow import bridge
        original, bridge.CONSOLE_KEEP = bridge.CONSOLE_KEEP, 10
        try:
            self.send([{"text": f"line {index}"} for index in range(25)])
        finally:
            bridge.CONSOLE_KEEP = original
        texts = [line["text"] for line in self.workspace.console("main")["lines"]]
        self.assertEqual(texts, [f"line {index}" for index in range(15, 25)])

    def test_the_edit_copy_of_a_play_line_is_dropped(self):
        # During Play, Studio's Output also shows the Play lines, so the plugin's Edit side forwards them again.
        self.send([{"at": 100.0, "level": "output", "text": "round started"},
                   {"at": 100.2, "level": "error", "text": "Script:3: boom"},
                   {"at": 200.5, "level": "output", "text": "tick"},
                   {"at": 200.6, "level": "output", "text": "tick"}], source="server")
        self.send([{"at": 100.4, "level": "warning", "text": "low fps"}], source="client")
        self.send([{"at": 100.05, "level": "output", "text": "round started"},
                   {"at": 100.3, "level": "error", "text": "Script:3: boom"},
                   {"at": 100.5, "level": "warning", "text": "low fps"},
                   {"at": 200.1, "level": "output", "text": "tick"},  # stamped before the line itself
                   {"at": 200.7, "level": "output", "text": "tick"},
                   {"at": 100.6, "level": "output", "text": "plugin loaded"},  # the Edit side's own line
                   {"at": 300.0, "level": "output", "text": "round started"},  # long after, so a separate print
                   {"at": 100.2, "level": "warning", "text": "Script:3: boom"}],  # different level, different line
                  source="edit")
        everything = self.workspace.console("main")
        self.assertEqual([(line["source"], line["text"], line.get("count")) for line in everything["lines"]], [
            ("server", "round started", None), ("server", "Script:3: boom", None), ("server", "tick", 2),
            ("client", "low fps", None), ("edit", "plugin loaded", None), ("edit", "round started", None),
            ("edit", "Script:3: boom", None)])
        self.assertEqual(everything["total"], 8)
        # The Play copy still drops when its original is from another source or was read by an earlier call.
        edit = self.workspace.console("main", source="edit")
        self.assertEqual([line["text"] for line in edit["lines"]], ["plugin loaded", "round started", "Script:3: boom"])
        self.send([{"at": 500.0, "text": "late line"}], source="server")
        cursor = self.workspace.console("main")["next"]
        self.send([{"at": 500.3, "text": "late line"}, {"at": 500.4, "text": "edit only"}], source="edit")
        after = self.workspace.console("main", since=cursor)
        self.assertEqual([line["text"] for line in after["lines"]], ["edit only"])
        self.assertEqual(after["next"], cursor + 2, "the cursor passes the dropped copy too")

    def test_http_endpoint_needs_the_key(self):
        server = make_server(self.workspace)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        url = f"http://127.0.0.1:{server.server_port}/console"
        body = json.dumps({"place_id": 1, "source": "edit", "lines": [{"text": "hi"}]}).encode()
        with self.assertRaises(HTTPError) as denied:
            client.open(Request(url, data=body, headers={"X-Studio-Workflow-Key": "wrong"}), timeout=30)
        self.assertEqual(denied.exception.code, 401)
        with client.open(Request(url, data=body, headers={"X-Studio-Workflow-Key": self.workspace.key}), timeout=30) as reply:
            self.assertTrue(json.load(reply)["ok"])
        self.assertEqual(self.workspace.console("main")["lines"][0]["text"], "hi")

    def served(self):
        server = make_server(self.workspace)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_a_refused_request_always_gets_its_answer(self):
        # If the server closes with the body unread, Windows resets the connection and the client can miss the 401.
        url = f"http://127.0.0.1:{self.served()}/console"
        client = build_opener(ProxyHandler({}))
        body = json.dumps({"place_id": 1, "source": "edit", "lines": [{"text": "x" * 3000}] * 90}).encode()
        answers = set()
        for _ in range(150):
            with self.assertRaises(HTTPError) as denied:
                client.open(Request(url, data=body, headers={"X-Studio-Workflow-Key": "wrong"}), timeout=30)
            answers.add(denied.exception.code)
            denied.exception.close()
        self.assertEqual(answers, {401})
        self.assertEqual(self.workspace.console("main")["lines"], [], "nothing of a refused body is kept")

    def test_a_refused_request_does_not_wait_long_for_its_body(self):
        port = self.served()
        for length in (b"50", b"many", b"-5"):
            with self.subTest(length=length), patch("studioworkflow.bridge.REFUSED_BODY_SECONDS", 0.2), \
                    socket.create_connection(("127.0.0.1", port), timeout=30) as held:
                held.sendall(b"POST /console HTTP/1.0\r\nX-Studio-Workflow-Key: wrong\r\nContent-Length: " + length
                             + b"\r\n\r\n")
                answer = held.recv(200)
                self.assertTrue(answer.startswith(b"HTTP/1.0 401"), answer)

    def test_mcp_tool_remembers_the_cursor(self):
        calls = []

        def cli(*arguments):
            calls.append(arguments)
            return {"lines": [], "next": 41 if len(calls) == 1 else 50}

        game = SimpleNamespace(root=self.root, place=lambda name: "main", cli=cli)
        mcp.tool_console(game, {"level": ["error", "warning"]})
        mcp.tool_console(game, {"contains": "-x"})
        mcp.tool_console(game, {"since": 0})
        self.assertEqual(calls[0], ("console", "--place", "main", "--limit", 100, "--level", "error", "--level", "warning"))
        self.assertEqual(calls[1], ("console", "--place", "main", "--limit", 100, "--since", 41, "--contains=-x"))
        self.assertEqual(calls[2], ("console", "--place", "main", "--limit", 100))
        self.assertIn("console", mcp.TOOLS)


if __name__ == "__main__":
    unittest.main()
