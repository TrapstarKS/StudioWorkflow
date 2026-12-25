import io
import json
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
import os
from unittest import mock
from pathlib import Path

import loopback
from studioworkflow import mcp, mcp_transport
from studioworkflow.installation import _plugin_disabled, claude_plugin


class FakeGame:
    def __init__(self, root):
        self.root = Path(root)
        self.state = self.root / ".studio-workflow"
        self.state.mkdir(exist_ok=True)
        self.config = {"places": {"lobby": {"place_id": 1}, "arena": {"place_id": 2}}, "port": 1}

    place = mcp.Game.place
    place_id = mcp.Game.place_id
    observer_status = mcp.Game.observer_status
    live = mcp.Game.live


class ClaudePluginTests(unittest.TestCase):
    def test_generates_marketplace_plugin_server_and_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            result = claude_plugin(Path(directory))
            root = Path(result["marketplace"])
            marketplace = json.loads((root / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
            self.assertEqual(marketplace["plugins"][0]["source"], "./plugins/studioworkflow")
            plugin = Path(result["plugin"])
            self.assertEqual(json.loads((plugin / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["name"], "studioworkflow")
            server = json.loads((plugin / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["studioworkflow"]
            # Saved deny rules name the longer tools, so nothing here may turn the short list on.
            python, extra = mcp_transport.interpreter()
            self.assertEqual(server, {"command": python, "args": ["-m", "studioworkflow.mcp"],
                                      **({"env": extra} if extra else {})})
            self.assertIn("name: studioworkflow", (plugin / "skills/studioworkflow/SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("delivery_unknown", (plugin / "skills/studioworkflow/pages/instances.md").read_text(encoding="utf-8"))
            self.assertIn("studioworkflow@studioworkflow-local", result["next"][1])

    def test_server_finds_the_workspace_from_a_subfolder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "studio-workflow.json").write_text("{}", encoding="utf-8")
            nested = root / "studio" / "lobby"
            nested.mkdir(parents=True)
            self.assertEqual(mcp.find_workspace(nested), root)
            self.assertIsNone(mcp.find_workspace(Path(tempfile.gettempdir()).resolve() / "no-such-place-xyz"))

    def test_outside_a_workspace_tools_explain_how_to_set_up(self):
        game = mcp.Unconfigured(Path("C:/elsewhere"))
        self.assertEqual(len(mcp.handle(game, {"method": "tools/list"})["tools"]), len(mcp.TOOLS))
        with mock.patch("studioworkflow.projects.known_games", return_value=[]):
            reply = mcp.handle(game, {"method": "tools/call", "params": {"name": "status", "arguments": {}}})
        self.assertTrue(reply["isError"])
        self.assertIn("studio-workflow.json", reply["content"][0]["text"])


class McpProtocolTests(unittest.TestCase):
    def test_initialize_and_tool_list(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            init = mcp.handle(game, {"method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
            self.assertEqual(init["capabilities"], {"tools": {}})
            names = [tool["name"] for tool in mcp.handle(game, {"method": "tools/list"})["tools"]]
            for expected in ("status", "connect", "studio", "explorer", "set_properties", "cloud_luau", "game_passes", "datastore"):
                self.assertIn(expected, names)
            self.assertEqual(len(names), len(set(names)))
            with self.assertRaises(LookupError):
                mcp.handle(game, {"method": "resources/list"})

    def test_place_selection_and_tool_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            self.assertEqual(game.place("arena"), "arena")
            with self.assertRaises(mcp.ToolError):
                game.place(None)
            reply = mcp.handle(game, {"method": "tools/call", "params": {"name": "disconnect", "arguments": {"place": "nope"}}})
            self.assertTrue(reply["isError"])

    def test_destructive_tools_need_confirm(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            for name, arguments in (("delete_instance", {"place": "lobby", "path": "Workspace.Part"}),
                                    ("datastore", {"place": "lobby", "action": "delete", "store": "s", "key": "k"}),
                                    ("bans", {"place": "lobby", "action": "ban", "user_id": "1"}),
                                    ("publish_message", {"place": "lobby", "topic": "t", "message": "m"})):
                reply = mcp.handle(game, {"method": "tools/call", "params": {"name": name, "arguments": arguments}})
                self.assertTrue(reply["isError"], name)
                self.assertIn("confirm", reply["content"][0]["text"])

    def test_live_tools_need_a_running_observer(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            reply = mcp.handle(game, {"method": "tools/call", "params": {"name": "explorer", "arguments": {"place": "lobby"}}})
            self.assertTrue(reply["isError"])
            self.assertIn("connect", reply["content"][0]["text"])
            self.assertIn("state: not-started", reply["content"][0]["text"])
            (game.state / "tc-lobby.json").write_text(json.dumps({"state": "live", "pid": os.getpid()}), encoding="utf-8")
            with self.assertRaisesRegex(mcp.ToolError, "instance API did not start .*tc-lobby.log"):
                game.live("lobby", "tree")

    def test_live_calls_the_observer_directly_even_with_a_proxy_configured(self):
        from http.server import BaseHTTPRequestHandler

        class Observer(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                ok = request["op"] == "tree"
                body = json.dumps({"op": request["op"]} if ok else {"error": "unknown op"}).encode()
                self.send_response(200 if ok else 400)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments):
                pass

        server = loopback.Server(("127.0.0.1", 0), Observer)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            game.key = lambda: "secret"
            (game.state / "tc-lobby.json").write_text(json.dumps(
                {"state": "live", "pid": os.getpid(), "api_port": server.server_address[1]}), encoding="utf-8")
            # Nothing listens on port 9: a call sent through the proxy would fail.
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9",
                                              "NO_PROXY": "", "no_proxy": ""}):
                self.assertEqual(game.live("lobby", "tree", path="Workspace"), {"op": "tree"})
                with self.assertRaisesRegex(mcp.ToolError, "unknown op"):
                    game.live("lobby", "nope")

    def test_output_is_compact_and_bounded(self):
        self.assertEqual(mcp.render({"a": [1, 2]}), "{\"a\":[1,2]}")
        self.assertIn("truncated", mcp.render("x" * (mcp.MAX_OUTPUT + 10)))

    def test_status_warns_when_the_bridge_or_plugin_runs_other_code(self):
        from studioworkflow import code_fingerprint, installation
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            game.version_warnings = mcp.Game.version_warnings.__get__(game)
            original = installation.plugin_state
            installation.plugin_state = lambda root: {"installed": True, "current": False}
            stale = mcp.observer_binary_stale
            mcp.observer_binary_stale = lambda: False  # this checkout's own build state is not under test
            try:
                warnings = game.version_warnings({"code": {"fingerprint": "old", "module_directory": "D:/old"}})
                self.assertEqual(len(warnings), 2)
                self.assertIn("D:/old", warnings[0])
                installation.plugin_state = lambda root: {"installed": True, "current": True}
                self.assertEqual(game.version_warnings({"code": {"fingerprint": code_fingerprint()}}), [])
                self.assertEqual(game.version_warnings(None), [])
            finally:
                installation.plugin_state = original
                mcp.observer_binary_stale = stale

    def test_hold_passes_keep_only_with_rebase(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            calls = []
            game.cli = lambda *arguments: calls.append(arguments) or {}
            mcp.tool_hold(game, {"place": "lobby", "path": "A.luau", "action": "rebase", "keep": "local"})
            self.assertEqual(calls[-1][-2:], ("--keep", "local"))
            with self.assertRaises(mcp.ToolError):
                mcp.tool_hold(game, {"place": "lobby", "path": "A.luau", "action": "release", "keep": "local"})

    def test_verify_sync_calls_the_read_only_verify_command(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            calls = []
            game.cli = lambda *arguments: calls.append(arguments) or {"in_sync": True}
            self.assertEqual(mcp.tool_verify_sync(game, {"place": "arena", "limit": 5}), {"in_sync": True})
            self.assertEqual(calls[-1], ("verify", "--place", "arena", "--limit", 5))

    def test_studio_close_reconnects_the_observer_only_when_studio_quit(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            original = mcp.tool_connect
            connects = []
            mcp.tool_connect = lambda g, a: connects.append(a) or {"connected": True}
            try:
                game.cli = lambda *arguments: {"state": "closed"}
                self.assertEqual(mcp.tool_studio(game, {"place": "lobby", "action": "close"}), {"state": "closed"})
                self.assertEqual(connects, [])
                result = mcp.tool_studio(game, {"place": "lobby", "action": "close", "reconnect": True})
                self.assertTrue(result["reconnected"])
                self.assertEqual(connects, [{"place": "lobby"}])
                game.cli = lambda *arguments: {"state": "not_saved"}
                result = mcp.tool_studio(game, {"place": "lobby", "action": "close", "reconnect": True})
                self.assertFalse(result["reconnected"])
                self.assertEqual(len(connects), 1)
                game.cli = lambda *arguments: {"state": "closed"}
                mcp.tool_connect = lambda g, a: (_ for _ in ()).throw(mcp.ToolError("observer exited with code 4"))
                result = mcp.tool_studio(game, {"place": "lobby", "action": "close", "reconnect": True})
                self.assertFalse(result["reconnected"])
                self.assertIn("code 4", result["error"])
            finally:
                mcp.tool_connect = original

    def test_studio_open_refuses_while_the_observer_session_is_still_running(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            calls = []
            game.cli = lambda *arguments: calls.append(arguments) or {"state": "opening"}
            game.ensure_bridge = lambda: False
            with mock.patch.object(game, "observer_status", return_value={"state": "live"}), \
                    mock.patch.object(mcp, "tool_disconnect", side_effect=AssertionError):
                with self.assertRaisesRegex(mcp.ToolError, "RCC-276"):
                    mcp.tool_studio(game, {"place": "lobby", "action": "open"})
            self.assertEqual(calls, [])
            with mock.patch.object(mcp, "tool_disconnect", side_effect=AssertionError):
                opened = mcp.tool_studio(game, {"place": "lobby", "action": "open"})
                self.assertIs(opened["observer"]["stopped"], False)
                self.assertIn("separate user approval", opened["note"])
                self.assertNotIn("action=close reconnect=true", opened["note"])
            self.assertEqual(calls, [("studio-open", "--place", "lobby")])

    def test_instructions_name_both_tool_prefixes(self):
        for prefix in ("mcp__plugin_studioworkflow_studioworkflow__", "mcp__studioworkflow_connector__"):
            self.assertIn(prefix, mcp.INSTRUCTIONS)
        self.assertIn("verify_sync", mcp.INSTRUCTIONS)

    def test_studio_guidance_keeps_play_running_and_separates_recovery(self):
        instructions = mcp.handle(None, {"method": "initialize"})["instructions"]
        tools = {item["name"]: item for item in mcp.handle(None, {"method": "tools/list"})["tools"]}
        studio = tools["studio"]
        call = tools["studio_call"]["description"]
        for text in (instructions, studio["description"], call):
            self.assertIn("keep play running", text.lower())
            self.assertIn("separate user approval", text)
            self.assertNotIn("close with reconnect", text)
            self.assertNotIn("close it with reconnect", text)
        for text in (instructions, call):
            self.assertIn("arguments.studio_id", text)
            self.assertIn("arguments.datamodel_type", text)
        self.assertIn("stop Play, save, close or reconnect", instructions)
        self.assertIn("both save and close", studio["description"])
        reconnect = studio["inputSchema"]["properties"]["reconnect"]["description"]
        for phrase in ("separately requested", "not_open", "reconnected"):
            self.assertIn(phrase, reconnect)

    def test_status_points_ambiguous_scripts_to_verify_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            game.bridge_health = lambda: {"code": {}}
            game.version_warnings = lambda health: []
            game.cli = lambda *arguments: {"lobby": {"state": "ready", "ambiguous_scripts": 8, "sync_issues": [
                {"path": "A.luau", "direction": "same_source", "detail": "match"}]}}
            place = mcp.tool_status(game, {"place": "lobby"})["places"]["lobby"]
            self.assertEqual(place["ambiguous_scripts"], 8)
            self.assertIn("verify_sync", place["ambiguous_hint"])
            self.assertEqual(place["sync_issues"], [])

    def test_stale_observer_status_reports_exited(self):
        with tempfile.TemporaryDirectory() as directory:
            game = FakeGame(directory)
            self.assertEqual(game.observer_status("lobby"), {"state": "not-started"})
            (game.state / "tc-lobby.json").write_text(json.dumps({"state": "live", "pid": 2**31 - 7}), encoding="utf-8")
            self.assertEqual(game.observer_status("lobby")["state"], "exited")


if __name__ == "__main__":
    unittest.main()


class CatalogRoutingTests(unittest.TestCase):
    def catalog(self, directory):
        catalog = mcp.Catalog(Path(directory))
        games = {"alpha": FakeGame(Path(directory) / "a"), "beta": FakeGame(Path(directory) / "b")}
        games["beta"].config = {"places": {"main": {"place_id": 3}, "arena": {"place_id": 4}}, "port": 2}
        catalog.game = games.__getitem__
        catalog.targets = lambda: [(p, a) for p in sorted(games) for a in games[p].config["places"]]
        return catalog, games

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        for name in ("a", "b"):
            (Path(self.directory.name) / name).mkdir()

    def tearDown(self):
        self.directory.cleanup()

    def test_routes_project_alias_unique_alias_and_project(self):
        catalog, games = self.catalog(self.directory.name)
        self.assertEqual(catalog.route("beta/arena"), (games["beta"], "arena"))
        self.assertEqual(catalog.route("lobby"), (games["alpha"], "lobby"))
        self.assertEqual(catalog.route("beta"), (games["beta"], None))

    def test_ambiguous_or_missing_place_lists_choices(self):
        catalog, _ = self.catalog(self.directory.name)
        for place, message in (("arena", "several projects"), (None, "Choose a place"), ("nope", "Unknown place")):
            with self.assertRaises(mcp.ToolError) as error:
                catalog.route(place)
            self.assertIn(message, str(error.exception))
            self.assertIn("beta/main", str(error.exception))

    def test_tool_calls_receive_the_bare_alias(self):
        catalog, games = self.catalog(self.directory.name)
        reply = mcp.handle(catalog, {"method": "tools/call", "params": {"name": "explorer", "arguments": {"place": "beta/main"}}})
        self.assertTrue(reply["isError"])
        self.assertIn("not live for this place", reply["content"][0]["text"])

    def test_server_prefers_the_nearest_workspace_or_catalog(self):
        root = Path(self.directory.name).resolve()
        (root / "studio-workflows.json").write_text('{"version": 1, "projects": {}}', encoding="utf-8")
        self.assertIsInstance(mcp.find_target(root / "a"), mcp.Catalog)
        self.assertIsInstance(mcp.find_target(Path(tempfile.gettempdir()).resolve() / "no-such-place-xyz"), mcp.Unconfigured)


class SetupToolTests(unittest.TestCase):
    def test_setup_configures_the_open_folder_and_switches_to_it(self):
        calls = []
        original_cli, original_game = mcp.run_cli, mcp.Game
        mcp.run_cli = lambda root, *arguments: calls.append((Path(root), arguments)) or {"workspace": str(root)}
        mcp.Game = FakeGame
        try:
            with tempfile.TemporaryDirectory() as directory:
                folder = Path(directory).resolve() / "My Cool Game"
                folder.mkdir()
                target = mcp.Unconfigured(folder)
                missing = mcp.handle(target, {"method": "tools/call", "params": {"name": "setup", "arguments": {}}})
                self.assertIn("place_id", missing["content"][0]["text"])
                reply = mcp.handle(target, {"method": "tools/call", "params": {"name": "setup", "arguments": {"place_id": 123}}})
                self.assertFalse(reply.get("isError"), reply)
                self.assertEqual(calls[0][1], ("init", "--agent", "none", "--place", "my-cool-game=123"))
                self.assertIsInstance(target.resolved, FakeGame)
                status = mcp.handle(target, {"method": "tools/call", "params": {"name": "explorer", "arguments": {"place": "nope"}}})
                self.assertIn("Unknown place", status["content"][0]["text"])
        finally:
            mcp.run_cli, mcp.Game = original_cli, original_game

    def test_setup_from_another_folder_is_remembered_after_a_restart(self):
        original_cli, original_game = mcp.run_cli, mcp.Game
        mcp.run_cli = lambda root, *arguments: {"workspace": str(root)}
        mcp.Game = FakeGame
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                hub, folder = root / "hub", root / "game"
                hub.mkdir(), folder.mkdir()
                (folder / "studio-workflow.json").write_text("{}", encoding="utf-8")
                with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_WORKSPACE_MEMORY": str(root / "memory.json")}):
                    self.assertIsNone(mcp.Unconfigured(hub).resolved)
                    target = mcp.Unconfigured(hub)
                    mcp.handle(target, {"method": "tools/call", "params": {"name": "setup", "arguments": {"folder": str(folder)}}})
                    restarted = mcp.Unconfigured(hub)  # a new MCP session in the same hub folder
                    self.assertIsInstance(restarted.resolved, FakeGame)
                    self.assertEqual(restarted.resolved.root, folder)
                    (folder / "studio-workflow.json").unlink()  # game folder moved away
                    self.assertIsNone(mcp.Unconfigured(hub).resolved)
        finally:
            mcp.run_cli, mcp.Game = original_cli, original_game

    def test_plugin_ships_setup_command_and_content_version(self):
        with tempfile.TemporaryDirectory() as directory:
            result = claude_plugin(Path(directory))
            plugin = Path(result["plugin"])
            self.assertIn("setup", (plugin / "commands/setup.md").read_text(encoding="utf-8"))
            self.assertRegex(result["version"], r"^\d+\.\d+\.\d+\+[0-9a-f]{10}$")
            self.assertEqual(json.loads((plugin / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"], result["version"])

    @unittest.skipUnless(os.name == "nt", "the python.exe of a venv is another program only on Windows")
    def test_each_run_names_the_base_interpreter_that_exists_now(self):
        def server():
            plugin = Path(claude_plugin(Path(directory) / "market")["plugin"])
            return json.loads((plugin / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["studioworkflow"]

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(sys, "prefix", directory), \
                mock.patch.object(sys, "_base_executable", str(Path(directory) / "python.exe")):
            Path(sys._base_executable).touch()
            found = server()
            self.assertEqual((found["command"], found["env"]),
                             (sys._base_executable, {"__PYVENV_LAUNCHER__": sys.executable}))
            Path(sys._base_executable).unlink()
            self.assertEqual(server(), {"command": sys.executable, "args": found["args"]})
            with mock.patch.object(sys, "_base_executable", None):
                self.assertEqual(server()["command"], sys.executable)

    def test_plugin_disabled_reads_the_status_of_its_own_entry(self):
        listing = ("Installed plugins:\n\n"
                   "  ❯ other@market\n    Version: 1.0.0\n    Status: ✘ disabled\n\n"
                   "  ❯ studioworkflow@studioworkflow-local\n    Version: 1.0.0+abc\n    Scope: user\n    Status: ✘ disabled\n")
        self.assertTrue(_plugin_disabled(listing, "studioworkflow@studioworkflow-local"))
        # Only this plugin is enabled; the other entry's disabled status must not leak into it.
        enabled_here = listing.rsplit("Status: ✘ disabled", 1)[0] + "Status: ✔ enabled\n"
        self.assertFalse(_plugin_disabled(enabled_here, "studioworkflow@studioworkflow-local"))
        self.assertFalse(_plugin_disabled("No plugins installed", "studioworkflow@studioworkflow-local"))


def call(game, name, **arguments):
    reply = mcp.handle(game, {"method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return reply.get("isError", False), reply["content"][0]["text"]


class ToolAnswerTests(unittest.TestCase):
    def test_a_refusal_reads_the_same_whichever_layer_refused(self):
        def tool(game, a):
            raise a["error"]

        with mock.patch.object(mcp, "call_tool", lambda game, name, arguments: tool(game, arguments)):
            for error, text in ((mcp.ToolError("no place"), "ToolError: no place"),
                                (ValueError("bad line"), "ToolError: bad line"),
                                (RuntimeError("binary failed"), "ToolError: binary failed"),
                                (mcp.NotLive("state: exited"), "ToolError: The Team Create observer is not live"),
                                (KeyError("scripts"), "KeyError: 'scripts'"),
                                (FileNotFoundError("gone"), "FileNotFoundError: gone")):
                failed, answer = call(None, "status", error=error)
                self.assertTrue(failed)
                self.assertTrue(answer.startswith(text), answer)

    def test_the_not_live_error_does_not_send_the_agent_to_take_over_or_studio_call(self):
        with tempfile.TemporaryDirectory() as directory:
            failed, answer = call(FakeGame(directory), "explorer", place="lobby")
        self.assertTrue(failed)
        self.assertIn("take_over would disconnect the user's Studio", answer)
        self.assertIn('source="saved"', answer)
        self.assertNotIn("studio_call", answer)

    def test_studio_tools_can_list_the_names_alone(self):
        tools = [{"name": "run_code", "description": "Runs Luau " * 80, "inputSchema": {"properties": {"code": {}}}},
                 {"name": "insert_model", "description": "Inserts", "inputSchema": {}}]
        game = mock.Mock(studio_tools=mock.Mock(return_value=tools))
        self.assertEqual(mcp.tool_studio_tools(game, {"names_only": True}), {"tools": ["run_code", "insert_model"]})
        described = mcp.tool_studio_tools(game, {})["tools"]
        self.assertEqual((described[0]["name"], described[0]["arguments"], len(described[0]["description"])),
                         ("run_code", ["code"], 300))
        game.studio_tools.return_value = []
        for absent, note in ((None, "not running"), ("no Linux version", "no Linux version")):
            with mock.patch.object(mcp, "studio_absent", return_value=absent):
                self.assertIn(note, mcp.tool_studio_tools(game, {"names_only": True})["note"])

    def test_descriptions_say_what_the_feedback_found_missing(self):
        described = {tool["name"]: tool for tool in mcp.describe()}
        connect, play = described["connect"], described["play_test"]
        self.assertIn("Never use take_over", connect["description"])
        self.assertIn("Only false is accepted", connect["inputSchema"]["properties"]["take_over"]["description"])
        with self.assertRaisesRegex(mcp.ToolError, "take_over is not supported"):
            mcp.tool_connect(None, {"take_over": True})
        self.assertIn("rebuild", connect["inputSchema"]["properties"])
        for field in ("source", "wait", "run_id", "cancel"):
            self.assertIn(field, play["inputSchema"]["properties"])
        for said in ("run_id", "kicked", "assets_failed", "help topic=play_test"):
            self.assertIn(said, play["description"])
        self.assertIn("names_only", described["studio_tools"]["inputSchema"]["properties"])
        self.assertIn('source="saved"', mcp.INSTRUCTIONS)


class CancelledCallTests(unittest.TestCase):
    def test_a_request_cancelled_while_it_waits_its_turn_is_skipped(self):
        calls = mcp.Calls()
        calls.cancel(5)
        self.assertFalse(calls.begin(5), "nobody reads its answer")
        self.assertTrue(calls.begin(6))
        self.assertFalse(calls.gave_up())
        self.assertTrue(calls.end())
        self.assertTrue(calls.begin(5), "an id is skipped once")
        self.assertTrue(calls.end())

    def test_cancelling_the_request_being_answered_stops_its_work(self):
        calls, stopped = mcp.Calls(), []
        calls.on_give_up(lambda: stopped.append("no request"))  # ignored outside a request
        calls.begin(1)
        calls.on_give_up(lambda: stopped.append(1))
        calls.cancel(2)  # a different request
        self.assertEqual((stopped, calls.gave_up()), ([], False))
        calls.cancel(1)
        self.assertEqual((stopped, calls.gave_up()), ([1], True))
        self.assertFalse(calls.end(), "the answer is not written")
        calls.begin(3)
        self.assertEqual(calls.gave_up(), False)
        calls.cancel(3)  # before on_give_up, which then stops at once
        calls.on_give_up(lambda: stopped.append(3))
        self.assertEqual(stopped, [1, 3])
        self.assertFalse(calls.end())
        self.assertFalse(calls.begin(2), "the one cancelled while it waited")

    def test_the_reader_takes_a_cancellation_ahead_of_the_queue(self):
        calls, inbox = mcp.Calls(), queue.Queue()
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2, "reason": "timeout"}},
                 {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        stream = io.StringIO("\n".join(json.dumps(line) for line in lines) + "\nnot json\n[1]\n\n")
        mcp.read_messages(stream, inbox, calls)
        queued = [inbox.get_nowait() for _ in range(3)]
        self.assertEqual([message and message["id"] for message in queued], [1, 2, None], "None: the client closed")
        self.assertTrue(calls.begin(1))
        calls.end()
        self.assertFalse(calls.begin(2))

    def test_the_server_answers_in_order_and_drops_a_cancelled_request(self):
        with tempfile.TemporaryDirectory() as directory:
            lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                     {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 3}},
                     {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                     {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                     {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "status", "arguments": {}}},
                     {"jsonrpc": "2.0", "id": 5, "method": "nothing/known"}]
            environment = {key: value for key, value in os.environ.items()
                           if key not in ("STUDIOWORKFLOW_ROOT", "CLAUDE_PROJECT_DIR")}
            environment["STUDIOWORKFLOW_WORKSPACE_MEMORY"] = str(Path(directory) / "memory.json")
            done = subprocess.run([sys.executable, "-m", "studioworkflow.mcp", "--root", directory],
                                  input="".join(json.dumps(line) + "\n" for line in lines), capture_output=True,
                                  text=True, encoding="utf-8", timeout=120, env=environment,
                                  cwd=Path(mcp.__file__).resolve().parent.parent,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(done.returncode, 0, done.stderr)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 4, 5], "3 was cancelled before its turn")
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "studioworkflow")
        self.assertEqual(replies[1]["result"], {})
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertIn("studio-workflow.json", replies[2]["result"]["content"][0]["text"])
        self.assertEqual(replies[3]["error"]["code"], -32601)
