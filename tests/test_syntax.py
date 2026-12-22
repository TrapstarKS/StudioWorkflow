import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import os
from unittest import mock

from studioworkflow import mcp, mcp_route, syntax


class SyntaxCheckTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.files = self.root / "studio" / "main" / "Files"
        (self.files / "Server").mkdir(parents=True)
        (self.files / "Server" / "Good.server.luau").write_text("local x: number = 1\nreturn x\n", encoding="utf-8")
        (self.files / "Server" / "Bad.luau").write_text("local function f(\nreturn 1\n", encoding="utf-8")

    def run_checker(self, report):
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(report), stderr="")
        return mock.patch.object(syntax.subprocess, "run", return_value=completed)

    def test_reports_files_that_do_not_compile_with_relative_paths(self):
        bad = str((self.files / "Server" / "Bad.luau").resolve())
        report = {"checked": 2, "errors": [{"path": bad, "line": 2, "message": "Expected identifier"}]}
        with mock.patch.object(syntax, "checker_binary", return_value=Path("luau_check")), \
                self.run_checker(report) as run:
            result = syntax.check_syntax(self.root, "main")
        sent = run.call_args.kwargs["input"].splitlines()
        self.assertEqual(len(sent), 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"], [{"path": "Server/Bad.luau", "line": 2, "message": "Expected identifier",
                                             "edit_file": "studio/main/Files/Server/Bad.luau"}])

    def test_checks_only_requested_paths_and_refuses_paths_outside_files(self):
        with mock.patch.object(syntax, "checker_binary", return_value=Path("luau_check")), \
                self.run_checker({"checked": 1, "errors": []}) as run:
            result = syntax.check_syntax(self.root, "main", ["Server/Good.server.luau"])
        self.assertTrue(result["ok"])
        self.assertEqual(len(run.call_args.kwargs["input"].splitlines()), 1)
        with self.assertRaises(ValueError):
            syntax.check_syntax(self.root, "main", ["../../../secret.luau"])

    def require_checker(self):
        try:
            syntax.checker_binary()
        except RuntimeError:
            self.skipTest("luau_check is not built")

    def test_the_studio_script_compiles_with_a_request_in_front(self):
        self.require_checker()
        code = mcp_route.studio_code("tree", {"path": 'Workspace.["a\nb"]'}, 7)
        (self.files / "Request.luau").write_text(code, encoding="utf-8")
        result = syntax.check_syntax(self.root, "main", ["Request.luau"])
        self.assertEqual((result["checked"], result["errors"]), (1, []))

    def test_real_checker_when_built(self):
        self.require_checker()
        result = syntax.check_syntax(self.root, "main")
        self.assertEqual(result["checked"], 2)
        self.assertEqual([e["path"] for e in result["errors"]], ["Server/Bad.luau"])
        self.assertIsInstance(result["errors"][0]["line"], int)

    def test_mcp_tool_calls_the_read_only_syntax_command(self):
        game = SimpleNamespace(place=lambda name: name or "main", calls=[])
        game.cli = lambda *arguments: game.calls.append(arguments) or {"ok": True}
        self.assertEqual(mcp.tool_check_syntax(game, {"place": "main", "path": "studio/main/Files/A.luau"}), {"ok": True})
        self.assertEqual(game.calls[-1], ("syntax", "--place", "main", "--limit", 50, "--path", "A.luau"))

    def test_wait_synced_checks_syntax_only_when_asked(self):
        def cli(*arguments):
            game.calls.append(arguments)
            if arguments[0] == "syntax":
                return {"ok": False, "errors": [{"path": "A.luau", "line": 3, "message": "Expected 'end'"}]}
            return {"changes": []} if arguments[0] == "changes" else {"events": []}

        game = SimpleNamespace(place=lambda name: "main", calls=[], cli=cli)
        self.assertEqual(mcp.tool_wait_synced(game, {"path": "A.luau"}), {"path": "A.luau", "state": "in_sync"})
        self.assertNotIn("syntax", [call[0] for call in game.calls])
        result = mcp.tool_wait_synced(game, {"path": "A.luau", "check_syntax": True})
        self.assertEqual(result["state"], "in_sync")
        self.assertFalse(result["syntax"]["ok"])
        self.assertEqual(result["syntax"]["errors"][0]["line"], 3)
        self.assertIn("does not compile", result["note"])

    def test_wait_synced_still_waits_when_the_checker_is_missing(self):
        def cli(*arguments):
            if arguments[0] == "syntax":
                raise RuntimeError("luau_check is not built")
            return {"changes": []} if arguments[0] == "changes" else {"events": []}

        game = SimpleNamespace(place=lambda name: "main", cli=cli)
        result = mcp.tool_wait_synced(game, {"path": "A.luau", "check_syntax": True})
        self.assertEqual(result["state"], "in_sync")
        self.assertIsNone(result["syntax"]["ok"])


    def test_wait_synced_waits_for_several_files_in_one_loop(self):
        polls = []

        def cli(*arguments):
            if arguments[0] == "changes":
                polls.append(arguments)
                return {"changes": [{"path": "B.luau"}]} if len(polls) == 1 else {"changes": []}
            if arguments[0] == "history":
                return {"events": [{"kind": "queued", "details": '{"operation": "op-c"}'}]} if arguments[-1] == "C.luau" else {"events": []}
            if arguments[0] == "operation":
                return {"state": "applied", "result": {}}
            if arguments[0] == "syntax":
                game.syntax = arguments
                return {"ok": True, "errors": []}
            if arguments[0] == "status":
                return {"main": {"state": "ready"}}
            raise AssertionError(arguments)

        game = SimpleNamespace(place=lambda name: "main", cli=cli, syntax=None, bridge_alive=lambda: True)
        with mock.patch.object(mcp.time, "sleep"):
            result = mcp.tool_wait_synced(game, {"paths": ["A.luau", "B.luau", "C.luau", "A.luau"], "check_syntax": True})
        self.assertTrue(result["all_synced"])
        self.assertEqual([item["path"] for item in result["files"]], ["A.luau", "B.luau", "C.luau"])
        self.assertEqual(result["files"][2]["state"], "applied")
        self.assertEqual(len(polls), 2)
        self.assertEqual(game.syntax.count("--path"), 3)
        self.assertTrue(result["syntax"]["ok"])

    def test_wait_synced_reports_files_still_pending(self):
        def cli(*arguments):
            if arguments[0] == "changes":
                return {"changes": [{"path": "B.luau"}]}
            if arguments[0] == "status":
                return {"main": {"state": "play", "reason": "Play test"}}
            return {"events": []}

        game = SimpleNamespace(place=lambda name: "main", cli=cli)
        with mock.patch.object(mcp.time, "sleep") as sleep:  # during Play, one pass and no waiting
            result = mcp.tool_wait_synced(game, {"paths": ["A.luau", "B.luau"]})
            everything = mcp.tool_wait_synced(game, {})  # no path means every pending file
        sleep.assert_not_called()
        self.assertFalse(result["all_synced"])
        self.assertEqual([item["state"] for item in result["files"]], ["in_sync", "pending"])
        self.assertEqual(result["files"][1]["blocked_by"], "play")
        self.assertIn("play", result["note"])
        self.assertEqual([item["path"] for item in everything["files"]], ["B.luau"])
        game.cli = lambda *arguments: {"changes": []} if arguments[0] == "changes" else {}
        self.assertEqual(mcp.tool_wait_synced(game, {}), {"files": [], "all_synced": True})

    def test_path_lookup_skips_the_current_folder(self):
        from studioworkflow.syntax import on_path
        with tempfile.TemporaryDirectory() as directory:
            planted = Path(directory) / ("luau_check.exe" if os.name == "nt" else "luau_check")
            planted.write_bytes(b"")
            if os.name != "nt":
                planted.chmod(0o700)
            with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", directory])}), \
                    mock.patch("os.getcwd", return_value=directory):
                self.assertEqual(on_path(planted.name), planted)  # found only via the absolute entry
            with mock.patch.dict(os.environ, {"PATH": "."}):
                self.assertIsNone(on_path(planted.name))


if __name__ == "__main__":
    unittest.main()
