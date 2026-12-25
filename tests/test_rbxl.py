import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli, binaries, mcp, rbxl

OVERRIDE = binaries.OVERRIDES["rbx_query"]

MODEL = """<roblox version="4">
  <Item class="Model" referent="RBX0">
    <Properties><string name="Name">Map</string></Properties>
    <Item class="Part" referent="RBX1">
      <Properties>
        <string name="Name">Door</string>
        <bool name="Anchored">true</bool>
        <Vector3 name="size"><X>4</X><Y>7</Y><Z>0.5</Z></Vector3>
      </Properties>
    </Item>
    <Item class="Part" referent="RBX2"><Properties><string name="Name">Door</string></Properties></Item>
    <Item class="Script" referent="RBX3">
      <Properties><string name="Name">Logic</string><ProtectedString name="Source">print("hi")</ProtectedString></Properties>
    </Item>
  </Item>
</roblox>
"""


def completed(payload, returncode=0, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=json.dumps(payload), stderr=stderr)


def native_query_binary():
    candidate = os.environ.get(OVERRIDE)
    try:
        binary = rbxl.query_binary()
    except RuntimeError as error:
        if not candidate and str(error).startswith("rbx_query is not built;"):
            raise unittest.SkipTest("rbx_query is not built") from None
        raise
    if candidate and binary != Path(candidate):
        raise RuntimeError(f"The executable specified by {OVERRIDE} was not selected")
    if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
        source = OVERRIDE if candidate else "Discovered rbx_query"
        raise RuntimeError(f"{source} must point to an executable file")
    return binary


class RbxlQueryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_sends_the_request_as_json_and_drops_empty_fields(self):
        with mock.patch.object(rbxl, "query_binary", return_value=Path("rbx_query")), \
                mock.patch.object(rbxl.subprocess, "run", return_value=completed({"nodes": []})) as run:
            result = rbxl.rbxl_query({"file": "map.rbxl", "action": "find", "name": "door", "class": None})
        self.assertEqual(result, {"nodes": []})
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"file": "map.rbxl", "action": "find", "name": "door"})
        self.assertEqual(run.call_args.kwargs["timeout"], 120)

    def test_binary_errors_become_value_errors(self):
        with mock.patch.object(rbxl, "query_binary", return_value=Path("rbx_query")), \
                mock.patch.object(rbxl.subprocess, "run", return_value=completed({"error": "no instance named \"X\""}, 1)):
            with self.assertRaisesRegex(ValueError, "no instance"):
                rbxl.rbxl_query({"file": "map.rbxl", "action": "get", "path": "X"})
        with mock.patch.object(rbxl, "query_binary", return_value=Path("rbx_query")), \
                mock.patch.object(rbxl.subprocess, "run", return_value=SimpleNamespace(returncode=101, stdout="", stderr="panic")):
            with self.assertRaisesRegex(RuntimeError, "panic"):
                rbxl.rbxl_query({"file": "map.rbxl"})
        with self.assertRaises(ValueError):
            rbxl.rbxl_query({"file": "map.rbxl", "action": "delete"})

    def test_a_binary_from_before_scan_asks_for_an_update(self):
        old = {"error": 'unknown action "scan": use tree, find, get or export'}
        with mock.patch.object(rbxl, "query_binary", return_value=Path("rbx_query")), \
                mock.patch.object(rbxl.subprocess, "run", return_value=completed(old, 1)), \
                self.assertRaisesRegex(RuntimeError, "too old to scan. Update the binary"):
            rbxl.rbxl_query({"file": "map.rbxl", "action": "scan", "pattern": "x"})

    def test_run_checks_its_fields_and_keeps_what_was_printed_before_an_error(self):
        for fields, said in (({}, "one of them"), ({"code": "a", "script": "b"}, "one of them"),
                             ({"code": "a", "timeout": 51}, "timeout must be"), ({"code": "a", "args": [1]}, "args must be"),
                             ({"code": "a", "max_chars": 16001}, "max_chars must be"),
                             ({"action": "find", "code": "a"}, "require action=run"),
                             ({"code": "a", "decode_attributes": True}, "require action=get")):
            with self.subTest(fields=fields), mock.patch.object(rbxl.subprocess, "run") as run, \
                    self.assertRaisesRegex(ValueError, said):
                rbxl.rbxl_query({"file": "map.rbxl", "action": "run", **fields})
            run.assert_not_called()

        def answer(payload):
            with mock.patch.object(rbxl, "query_binary", return_value=Path("rbx_query")), \
                    mock.patch.object(rbxl.subprocess, "run", return_value=completed(payload, 1)):
                return rbxl.rbxl_query({"file": "map.rbxl", "action": "run", "code": "x", "offset": 0, "max_chars": 5})

        with self.assertRaisesRegex(ValueError, "script:2: no") as caught:
            answer({"error": "script:2: no", "output": "one\n", "output_chars": 4, "seconds": 1})
        self.assertEqual(caught.exception.details, {"output": "one\n", "output_chars": 4})
        with self.assertRaisesRegex(RuntimeError, "too old to run a script. Update the binary"):
            answer({"error": 'unknown action "run": use tree, find, scan, get or export'})

    def test_run_travels_from_the_cli_and_the_tool_to_the_reader(self):
        script = self.root / "count.luau"
        script.write_text("return 1", encoding="utf-8")
        base = ["--root", str(self.root), "rbxl", "--file", "m.rbxl"]
        for arguments, sent in ((["--run", str(script), "--arg", "Hit", "--arg=-1", "--timeout", "5"],
                                 {"script": str(script), "args": ["Hit", "-1"], "timeout": 5}),
                                (["--code", "return 1", "--max-chars", "9"], {"code": "return 1", "max_chars": 9}),
                                (["--action", "run", "--code=--x"], {"code": "--x"}),
                                (["--run", "-"], {"code": "return 2"})):
            with self.subTest(arguments=arguments), mock.patch.object(rbxl, "rbxl_query", return_value={}) as query, \
                    mock.patch.object(cli.sys, "stdin", io.StringIO("return 2")):
                cli.execute(cli.parser().parse_args(base + arguments))
            request = {key: value for key, value in query.call_args.args[0].items() if value is not None}
            self.assertEqual(request, {"file": str(Path("m.rbxl").resolve()), "action": "run", **sent})

        game = SimpleNamespace(root=self.root, calls=[])
        game.cli = lambda *arguments: game.calls.append(arguments) or {}
        mcp.tool_rbxl_query(game, {"file": "p.rbxl", "action": "run", "script": "count.luau", "args": ["-x"], "timeout": 9,
                                   "offset": 4})
        self.assertEqual(game.calls[-1][4:], ("run", "--offset", 4, f"--run={script}", "--timeout", 9, "--arg=-x"))
        mcp.tool_rbxl_query(game, {"file": "p.rbxl", "action": "run", "code": "--c"})
        self.assertEqual(game.calls[-1][4:], ("run", "--code=--c"))
        for fields in ({"action": "run"}, {"action": "run", "code": "a", "script": "b"}, {"code": "a"},
                       {"action": "run", "code": "a", "args": "b"}):
            with self.subTest(fields=fields), self.assertRaises(mcp.ToolError):
                mcp.tool_rbxl_query(game, {"file": "p.rbxl", **fields})
        self.assertEqual(len(game.calls), 2)

    def test_binary_lookup_honours_the_override_and_reports_a_build_hint(self):
        binary = self.root / "Versão local" / ("rbx_query.exe" if os.name == "nt" else "rbx_query")
        with mock.patch.dict(rbxl.os.environ, {"STUDIOWORKFLOW_RBX_QUERY": str(binary)}, clear=True), \
                mock.patch("studioworkflow.prebuilt.installed", side_effect=AssertionError("unexpected package lookup")):
            self.assertEqual(rbxl.query_binary(), binary)
        with mock.patch.dict(rbxl.os.environ, {"STUDIOWORKFLOW_RBX_QUERY": "", "CARGO_TARGET_DIR": str(self.root)}), \
                mock.patch("studioworkflow.prebuilt.installed", return_value=None), \
                mock.patch("studioworkflow.prebuilt.host_target", return_value=None), \
                mock.patch.object(rbxl, "REPOSITORY", self.root), mock.patch.object(rbxl, "on_path", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "cargo build --locked --release -j 1"):
                rbxl.query_binary()

    def test_only_a_missing_optional_binary_skips_native_queries(self):
        missing = "rbx_query is not built; run: cargo build"
        for env, reason, expected in (({}, missing, unittest.SkipTest), ({OVERRIDE: ""}, missing, unittest.SkipTest),
                                      ({OVERRIDE: str(self.root / "candidate")}, missing, RuntimeError),
                                      ({}, "Cannot verify rbx_query: SHA-256 mismatch", RuntimeError)):
            error = RuntimeError(reason)
            with self.subTest(env=env, reason=reason), mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(rbxl, "query_binary", side_effect=error):
                with self.assertRaises((RuntimeError, unittest.SkipTest)) as caught:
                    native_query_binary()
                self.assertIsInstance(caught.exception, expected)
                if expected is RuntimeError:
                    self.assertIs(caught.exception, error)

    def test_explicit_query_binary_must_be_selected_and_executable(self):
        candidate = self.root / binaries.file_name("rbx_query")
        with mock.patch.dict(os.environ, {OVERRIDE: str(candidate)}), mock.patch.object(os, "access") as access:
            with self.assertRaisesRegex(RuntimeError, OVERRIDE):
                native_query_binary()
            candidate.touch()
            access.return_value = False
            with self.assertRaisesRegex(RuntimeError, OVERRIDE):
                native_query_binary()
            access.return_value = True
            self.assertEqual(native_query_binary(), candidate)
            with mock.patch.object(rbxl, "query_binary", return_value=self.root / "old"), \
                    self.assertRaisesRegex(RuntimeError, "was not selected"):
                native_query_binary()
        with mock.patch.dict(os.environ, {OVERRIDE: "relative"}), self.assertRaisesRegex(RuntimeError, OVERRIDE):
            native_query_binary()

    def test_cli_maps_arguments_without_a_workspace(self):
        args = cli.parser().parse_args(["--root", str(self.root), "rbxl", "--file", "map.rbxl", "--action", "get",
                                        "--path", "Workspace.Map", "--property", "Size", "--property", "Color"])
        with mock.patch.object(rbxl, "rbxl_query", return_value={"ok": True}) as query:
            self.assertEqual(cli.execute(args), {"ok": True})
        request = query.call_args.args[0]
        self.assertEqual(request["action"], "get")
        self.assertEqual(request["properties"], ["Size", "Color"])
        self.assertTrue(Path(request["file"]).is_absolute())
        args = cli.parser().parse_args(["--root", str(self.root), "rbxl", "--file", "m.rbxl", "--action", "scan",
                                        "--property", "MeshId", "--pattern", "-1", "--group-by", "match", "--context", "0"])
        with mock.patch.object(rbxl, "rbxl_query", return_value={"ok": True}) as query:
            cli.execute(args)
        self.assertEqual({key: value for key, value in query.call_args.args[0].items() if value is not None and key != "file"},
                         {"action": "scan", "properties": ["MeshId"], "pattern": "-1", "group_by": "match", "context": 0})
        args = cli.parser().parse_args(["--root", str(self.root), "rbxl", "--file", "m.rbxl", "--action", "export"])
        with self.assertRaisesRegex(ValueError, "--out"):
            cli.execute(args)

    def test_mcp_tool_resolves_paths_against_the_game_root(self):
        game = SimpleNamespace(root=self.root, calls=[])
        game.cli = lambda *arguments: game.calls.append(arguments) or {"ok": True}
        mcp.tool_rbxl_query(game, {"file": "maps/city.rbxl", "action": "find", "name": "-door", "class": "Part",
                                   "limit": 5})
        self.assertEqual(game.calls[-1], ("rbxl", "--file", str(self.root / "maps/city.rbxl"), "--action", "find",
                                          "--name=-door", "--class=Part", "--limit", 5))
        mcp.tool_rbxl_query(game, {"file": "p.rbxl", "action": "scan", "class": "Sound", "properties": ["SoundId"],
                                   "pattern": "--x", "group_by": "value", "context": 0, "limit": 9})
        self.assertEqual(game.calls[-1][4:], ("scan", "--class=Sound", "--pattern=--x", "--group-by=value", "--limit", 9,
                                              "--context", 0, "--property=SoundId"))
        with self.assertRaisesRegex(mcp.ToolError, "list of property names"):
            mcp.tool_rbxl_query(game, {"file": "p.rbxl", "action": "scan", "properties": "SoundId"})
        absolute = str(self.root / "abs.rbxm")
        mcp.tool_rbxl_query(game, {"file": absolute, "action": "export", "path": "Workspace.Map", "out": "out/map.rbxm"})
        self.assertEqual(game.calls[-1], ("rbxl", "--file", absolute, "--action", "export", "--path=Workspace.Map",
                                          "--out", str(self.root / "out/map.rbxm")))
        with self.assertRaises(mcp.ToolError):
            mcp.tool_rbxl_query(game, {})
        with self.assertRaisesRegex(mcp.ToolError, "inside the game folder"):
            mcp.tool_rbxl_query(game, {"file": absolute, "action": "export", "path": "A", "out": "../escape.rbxm"})
        (self.root / "taken.rbxm").write_bytes(b"x")
        with self.assertRaisesRegex(mcp.ToolError, "overwrite"):
            mcp.tool_rbxl_query(game, {"file": absolute, "action": "export", "path": "A", "out": "taken.rbxm"})
        mcp.tool_rbxl_query(game, {"file": absolute, "action": "export", "path": "A", "out": "taken.rbxm", "overwrite": True})
        self.assertIn("rbxl_query", mcp.TOOLS)

    def test_mcp_tool_runs_through_the_cli_parser(self):
        game = SimpleNamespace(root=self.root, cli=lambda *arguments: mcp.run_cli(self.root, *arguments))
        with mock.patch.object(rbxl, "rbxl_query", return_value={"nodes": []}) as query:
            self.assertEqual(mcp.tool_rbxl_query(game, {"file": "a.rbxm", "depth": 3, "properties": ["Size"]}),
                             {"nodes": []})
        request = query.call_args.args[0]
        self.assertEqual((request["action"], request["depth"], request["properties"]), ("tree", 3, ["Size"]))

    def test_real_binary_when_built(self):
        native_query_binary()
        model = self.root / "map.rbxmx"
        model.write_text(MODEL, encoding="utf-8")
        tree = rbxl.rbxl_query({"file": str(model), "action": "tree", "depth": 2})
        self.assertEqual([n["path"] for n in tree["nodes"]], ["Map", "Map.Door", "Map.Door", "Map.Logic"])
        found = rbxl.rbxl_query({"file": str(model), "action": "find", "name": "DOOR"})
        self.assertEqual(found["total"], 2)
        door = rbxl.rbxl_query({"file": str(model), "action": "get", "path": "Map.Door"})
        self.assertTrue(door["ambiguous"])
        self.assertEqual(door["properties"]["Size"], [4, 7, 0.5])
        self.assertIs(door["properties"]["Anchored"], True)
        script = rbxl.rbxl_query({"file": str(model), "action": "get", "path": "Map.Logic", "properties": ["Source"]})
        self.assertEqual(script["properties"]["Source"], 'print("hi")')
        self.assertEqual(script["source_length"], 11)
        out = self.root / "door.rbxm"
        exported = rbxl.rbxl_query({"file": str(model), "action": "export", "path": "Map", "out": str(out)})
        self.assertEqual(exported["instances"], 4)
        self.assertEqual(rbxl.rbxl_query({"file": str(out), "action": "find", "class": "Script"})["matches"][0]["path"],
                         "Map.Logic")
        with self.assertRaisesRegex(ValueError, "Nope"):
            rbxl.rbxl_query({"file": str(model), "action": "get", "path": "Map.Nope"})

    def test_real_binary_scans(self):
        native_query_binary()
        model = self.root / "map.rbxmx"
        model.write_text(MODEL, encoding="utf-8")
        game = SimpleNamespace(root=self.root, cli=lambda *arguments: mcp.run_cli(self.root, *arguments))

        def scan(**arguments):
            return mcp.tool_rbxl_query(game, {"file": "map.rbxmx", "action": "scan", **arguments})

        try:
            size = scan(**{"class": "BasePart"}, properties=["Size", "Anchored"], pattern="7|true")
        except RuntimeError as error:
            if not os.environ.get(OVERRIDE) and "too old to scan" in str(error):
                self.skipTest("this rbx_query is from before scan")
            raise
        self.assertEqual((size["total"], size["scanned"], size["read"]), (1, 4, 2))
        self.assertEqual(size["matches"], [{"path": "Map.Door", "class": "Part",
                                            "values": {"Size": [4, 7, 0.5], "Anchored": True}}])
        source = scan(properties=["Source"], pattern="hi", context=1)["matches"][0]["values"]["Source"]
        self.assertEqual(source, {"chars": 11, "hits": 1, "excerpts": [{"line": 1, "text": '"hi"'}]})
        self.assertIn("Source", scan(pattern="hi")["not_read"])
        classes = scan(under="Map", group_by="class")
        self.assertEqual([(row["class"], row["count"]) for row in classes["groups"]], [("Part", 2), ("Script", 1)])
        self.assertIn("none matched", scan(properties=["Name"], pattern="Nope")["note"])
        with self.assertRaisesRegex(ValueError, "pattern is not valid"):
            scan(pattern="(")
        with self.assertRaisesRegex(ValueError, "require action=scan"):
            rbxl.rbxl_query({"file": str(model), "action": "tree", "pattern": "x"})


    def test_real_binary_runs_a_script(self):
        native_query_binary()
        (self.root / "map.rbxmx").write_text(MODEL, encoding="utf-8")
        (self.root / "count.luau").write_text(
            'local fs, process = require("@lune/fs"), require("@lune/process")\n'
            'local top = require("@lune/roblox").deserializeModel(fs.readFile(process.args[1]))\n'
            'print(#top[1]:GetDescendants(), process.args[2])\nreturn top[1].Door.Size\n', encoding="utf-8")
        game = SimpleNamespace(root=self.root, cli=lambda *arguments: mcp.run_cli(self.root, *arguments))

        def run(**arguments):
            return mcp.tool_rbxl_query(game, {"file": "map.rbxmx", "action": "run", **arguments})

        try:
            answer = run(script="count.luau", args=["é"])
        except RuntimeError as error:
            if not os.environ.get(OVERRIDE) and "too old to run" in str(error):
                self.skipTest("this rbx_query is from before run")
            raise
        self.assertEqual((answer["output"], answer["returned"], answer["truncated"]), ("3 é\n", [4, 7, 0.5], False))
        with self.assertRaisesRegex(ValueError, "script:2: Bogus is not a valid member of Part") as caught:
            run(code="print(1)\nreturn place.Map.Door.Bogus")
        self.assertEqual(caught.exception.details["output"], "1\n")
        reply = mcp.handle(game, {"method": "tools/call", "params": {"name": "rbxl_query", "arguments": {
            "file": "map.rbxmx", "action": "run", "code": "print('seen')\nreturn place.Map.Door.Bogus"}}})
        self.assertTrue(reply["isError"])
        self.assertIn("script:2: Bogus", reply["content"][0]["text"])
        self.assertIn("Printed before the error (5 characters):\nseen\n", reply["content"][0]["text"])


class KeptOpenTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(rbxl.SERVER, {"running": None, "without": None}))
        self.enterContext(mock.patch.object(rbxl, "KEEP_OPEN", True))
        self.addCleanup(rbxl.close_server)

    def first_query(self, binary, request):
        tree = rbxl.rbxl_query(request)
        server = rbxl.SERVER["running"]
        identity = rbxl.identity_of(binary)
        if not os.environ.get(OVERRIDE) and rbxl.SERVER["without"] == identity:
            self.skipTest("this rbx_query is from before --serve")
        self.assertIsNotNone(server, "rbx_query did not answer the first query through --serve")
        self.assertEqual(server.identity, identity)
        return tree, server

    def test_successful_one_off_query_cannot_qualify_an_unready_server(self):
        binary = self.root / binaries.file_name("rbx_query")
        for env, failure, expected in (({OVERRIDE: str(binary)}, OSError(), AssertionError),
                                       ({OVERRIDE: str(binary)}, None, AssertionError),
                                       ({OVERRIDE: ""}, None, unittest.SkipTest), ({}, None, unittest.SkipTest)):
            with self.subTest(env=env, failure=failure), mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.dict(rbxl.SERVER, {"without": None}), \
                    mock.patch.object(rbxl, "query_binary", return_value=binary), \
                    mock.patch.object(rbxl.Server, "__init__", return_value=None, side_effect=failure), \
                    mock.patch.object(rbxl.Server, "line", side_effect=TimeoutError) as line, \
                    mock.patch.object(rbxl.Server, "close"), \
                    mock.patch.object(rbxl.subprocess, "run", return_value=completed({"nodes": []})) as run:
                with self.assertRaises((AssertionError, unittest.SkipTest)) as caught:
                    self.first_query(binary, {"file": "map.rbxmx"})
                self.assertIsInstance(caught.exception, expected)
                self.assertIn("--serve", str(caught.exception))
                run.assert_called_once()
                if failure is None:
                    line.assert_called_once_with(rbxl.READY_SECONDS)

    def test_one_process_answers_query_after_query(self):
        binary = native_query_binary()
        model = self.root / "map.rbxmx"
        model.write_text(MODEL, encoding="utf-8")
        request = {"file": str(model), "action": "tree", "depth": 2}
        tree, server = self.first_query(binary, request)
        self.assertEqual([n["path"] for n in tree["nodes"]], ["Map", "Map.Door", "Map.Door", "Map.Logic"])
        self.assertEqual(rbxl.rbxl_query({"file": str(model), "action": "find", "name": "DOOR"})["total"], 2)
        with self.assertRaisesRegex(ValueError, "Nope"):
            rbxl.rbxl_query({"file": str(model), "action": "get", "path": "Map.Nope"})
        self.assertIs(rbxl.SERVER["running"], server, "a query that finds nothing does not cost the decoded place")
        self.assertIsNone(server.process.poll())
        with mock.patch.object(rbxl, "KEEP_OPEN", False):
            self.assertEqual(rbxl.rbxl_query(request), tree, "the same answer as a run of its own")

        model.write_text(MODEL.replace("Logic", "Brain"), encoding="utf-8")  # same size, so only the mtime shows the change
        moment = model.stat().st_mtime + 10
        os.utime(model, (moment, moment))
        found = rbxl.rbxl_query({"file": str(model), "action": "find", "class": "Script"})
        self.assertEqual(found["matches"][0]["path"], "Map.Brain", "a file saved again is read again")
        self.assertIs(rbxl.SERVER["running"], server)

        server.process.kill()
        server.process.wait(10)
        self.assertEqual([n["path"] for n in rbxl.rbxl_query(request)["nodes"]][-1], "Map.Brain")
        replaced = rbxl.SERVER["running"]
        self.assertIsNotNone(replaced, "the replacement must answer through --serve")
        self.assertEqual(replaced.identity, server.identity)
        self.assertIsNot(replaced, server, "a server that went away is started again")
        rbxl.expire(replaced)  # as the idle timer would
        self.assertIsNone(rbxl.SERVER["running"])
        self.assertIsNotNone(replaced.process.wait(10))

    def test_a_binary_from_before_serve_is_run_once_per_query(self):
        old = Path(sys.executable)  # has no --serve and never reports ready
        with mock.patch.object(rbxl, "query_binary", return_value=old), \
                mock.patch.object(rbxl.subprocess, "run", return_value=completed({"nodes": []})) as run:
            self.assertEqual(rbxl.rbxl_query({"file": "map.rbxl"}), {"nodes": []})
            self.assertEqual(rbxl.SERVER, {"running": None, "without": rbxl.identity_of(old)})
            with mock.patch.object(rbxl, "Server") as server:
                self.assertEqual(rbxl.rbxl_query({"file": "map.rbxl"}), {"nodes": []})
            server.assert_not_called()
        self.assertEqual(run.call_count, 2)

    def test_a_server_that_stops_answering_is_closed(self):
        binary, closed = self.root / "rbx_query", []

        class Silent:
            identity = rbxl.identity_of(binary)
            process = mock.Mock(poll=mock.Mock(return_value=None))

            def ask(self, request):
                raise TimeoutError

            def close(self):
                closed.append(True)

        rbxl.SERVER["running"] = Silent()
        with self.assertRaisesRegex(RuntimeError, "rbx_query did not answer within 120 s"):
            rbxl.served(binary, {"file": "map.rbxl"})
        self.assertEqual((rbxl.SERVER["running"], closed), (None, [True]))

    def test_outside_the_server_nothing_stays_running(self):
        with mock.patch.object(rbxl, "KEEP_OPEN", False), mock.patch.object(rbxl, "served") as served, \
                mock.patch.object(rbxl, "query_binary", return_value=Path("rbx_query")), \
                mock.patch.object(rbxl.subprocess, "run", return_value=completed({"nodes": []})):
            rbxl.rbxl_query({"file": "map.rbxl"})
        served.assert_not_called()


if __name__ == "__main__":
    unittest.main()
