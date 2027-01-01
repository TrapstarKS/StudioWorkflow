"""Studio editor routing through the public MCP entry point, without Studio or its plugin."""

import base64
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import mcp


HOME = {"id": "home", "name": "", "mode": "Unavailable", "state": "Place is not open"}
PROJECT = {"id": "game", "name": "Test", "placeId": 7}
PLAY = {"playState": "Playing", "availableDataModelTypes": ["Edit", "Server", "Client"]}
EDIT = {"playState": "Stopped", "availableDataModelTypes": ["Edit"]}


def tool(name, *fields):
    props = {key: {} for key in fields}
    if name != "list_roblox_studios":
        props["studio_id"] = {"type": "string"}
    return {"name": name, "inputSchema": {"properties": props}}


class StudioSessionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 7}}}):
            self.game = mcp.Game(root)
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch("studioworkflow.studio.studio_mcp_command", side_effect=AssertionError))
        self.proxy = self.game._studio = mock.Mock(process=None, failure=None, closed=False)
        self.addCleanup(self.game.close)
        self.proxy.call_tool.side_effect = self.read
        self.proxy.request.side_effect = self.request
        self.tools = {t["name"]: t for t in (
            tool("list_roblox_studios"), tool("get_studio_state"), tool("start_stop_play", "is_start"),
            tool("execute_luau", "code", "datamodel_type"), tool("multi_edit", "file_path", "edits", "datamodel_type"),
            tool("list_place", "source", "query"), tool("open_place", "file_path", "universe_id", "place_id"),
            tool("save_place", "notes"), tool("close_place"), tool("get_permissions", "experience_id"),
            tool("request_permission_change", "experience_id", "allowed", "changes"),
            tool("list_plugin_actions"), tool("list_plugin_guis"), tool("capture_plugin_gui", "plugin_gui_id"),
            tool("open_plugin", "data_model", "plugin_id", "open"), tool("script_read", "target_file"),
            tool("search_game_tree", "datamodel_type"), tool("inspect_instance"),
        )}
        self.rows = [dict(HOME), dict(PROJECT)]
        self.state = deepcopy(PLAY)
        self.sent = []
        self.reply = {"structuredContent": {"ok": True}}

    def read(self, name, args):
        if name == "list_roblox_studios":
            self.assertEqual(args, {})
            return {"studios": deepcopy(self.rows)}
        self.assertEqual(name, "get_studio_state")
        self.assertEqual(set(args), {"studio_id"})
        return deepcopy(self.state)

    def request(self, method, params):
        if method == "tools/list":
            return {"tools": deepcopy(list(self.tools.values()))}
        self.assertEqual(method, "tools/call")
        self.sent.append((params["name"], params["arguments"]))
        if callable(self.reply):
            return self.reply(params["arguments"])
        return self.reply

    def invoke(self, name, args=None, **options):
        payload = {"tool": name, "arguments": args or {}, **options}
        return mcp.handle(self.game, {"method": "tools/call", "params": {"name": "studio_call", "arguments": payload}})

    def call(self, name, args=None, **options):
        response = self.invoke(name, args, **options)
        self.assertFalse(response.get("isError"), response)
        return json.loads(response["content"][0]["text"])

    def blocked(self, name, args=None, **options):
        before = list(self.sent)
        response = self.invoke(name, args, **options)
        self.assertEqual(self.sent, before)
        self.assertIs(response.get("isError"), True)
        self.assertIn("ToolError:", response["content"][0]["text"])
        return response["content"][0]["text"]

    def test_an_incomplete_tool_descriptor_cannot_be_cached_or_start_a_call(self):
        for reply in (None, {}, {"tools": None}, {"tools": [{}]}, {"tools": [{"name": []}]},
                      {"tools": [{"name": " "}]}, {"tools": [tool("get_studio_state"), None]}):
            with self.subTest(reply=reply):
                self.proxy.request.side_effect = [reply]
                self.assertIn("Invalid StudioMCP tool list", self.blocked("get_studio_state"))
                self.assertIsNone(self.game._studio_tools)
        self.proxy.call_tool.assert_not_called()

    def test_play_edit_is_one_edit_without_stop_save_or_runtime_copy(self):
        args = {"studio_id": "game", "file_path": "game.Workspace.Example", "edits": [{}]}
        self.blocked("multi_edit", args)
        for wrong in ("Server", "Client", "edit", None, ""):
            self.blocked("multi_edit", dict(args, datamodel_type=wrong))
        args["datamodel_type"] = "Edit"
        self.assertEqual(self.call("multi_edit", args), {"ok": True})
        self.assertEqual(self.sent, [("multi_edit", args)])
        self.proxy.call_tool.assert_has_calls([mock.call("list_roblox_studios", {}),
                                               mock.call("get_studio_state", {"studio_id": "game"}),
                                               mock.call("list_roblox_studios", {})])

    def test_execute_chooses_only_the_requested_available_target(self):
        args = {"code": "mock"}
        self.blocked("execute_luau", args)
        for model in ("Server", "Client", "Edit"):
            self.call("execute_luau", dict(args, datamodel_type=model))
            self.assertEqual(self.sent[-1], ("execute_luau", dict(args, studio_id="game", datamodel_type=model)))
        self.state["availableDataModelTypes"].remove("Client")
        self.blocked("execute_luau", dict(args, datamodel_type="Client"))
        self.state = EDIT
        self.blocked("execute_luau", args, datamodel_type="Server")
        self.call("execute_luau", args)
        self.assertEqual(self.sent[-1][1]["datamodel_type"], "Edit")
        self.assertEqual(args, {"code": "mock"})
        self.blocked("execute_luau", dict(args, datamodel_type="Server"))

    def test_change_and_read_back_each_model_in_one_running_session(self):
        self.rows.append(dict(PROJECT, id="other"))
        values = {"Edit": "original", "Server": "original", "Client": "original"}

        def simulate(args):
            model = args["datamodel_type"]
            if args["code"] != "probe":
                values[model] = args["code"]
            return {"structuredContent": {"value": values[model]}}

        self.reply = simulate
        expected = []
        for model, marker in (("Server", "alpha"), ("Client", "beta"), ("Edit", "gamma")):
            for code, result in (("probe", "original"), (marker, marker), ("probe", marker)):
                args = {"studio_id": "game", "datamodel_type": model, "code": code}
                expected.append(("execute_luau", args.copy()))
                self.assertEqual(self.call("execute_luau", args), {"value": result})
                self.assertEqual(self.sent, expected)
        self.assertEqual(values, {"Edit": "gamma", "Server": "alpha", "Client": "beta"})
        self.assertEqual(self.proxy.call_tool.call_args_list, [
            mock.call("list_roblox_studios", {}), mock.call("get_studio_state", {"studio_id": "game"}),
            mock.call("list_roblox_studios", {}),
        ] * len(expected))

    def test_search_and_execute_recheck_the_same_runtime_target(self):
        target = {"studio_id": "game", "datamodel_type": "Client"}
        self.reply = {"content": [{"type": "text", "text": '[{"name":"Marker"}]'}]}
        self.assertEqual(self.call("search_game_tree", target), [{"name": "Marker"}])
        probe = dict(target, code="probe")
        self.reply = {"structuredContent": {"value": 42}}
        self.assertEqual(self.call("execute_luau", probe), {"value": 42})
        self.assertEqual(self.sent, [("search_game_tree", target), ("execute_luau", probe)])
        self.state["availableDataModelTypes"].remove("Client")
        self.blocked("search_game_tree", target)
        self.blocked("execute_luau", probe)
        self.state = PLAY
        del self.tools["list_roblox_studios"]
        self.blocked("search_game_tree", target)

    def test_reads_without_a_selector_never_substitute_the_default_model(self):
        for name, args in (("script_read", {"target_file": "game.Workspace.Example"}), ("inspect_instance", {})):
            args["studio_id"] = "game"
            for model in ("Client", "Server", "Edit"):
                self.assertIn("studio_tools", self.blocked(name, dict(args, datamodel_type=model)))
            self.call(name, args)
            self.assertEqual(self.sent[-1], (name, args))
        self.assertEqual(len(self.sent), 2)
        self.call("search_game_tree", {"datamodel_type": "Server"})
        del self.tools["search_game_tree"]["inputSchema"]["properties"]["datamodel_type"]
        self.blocked("search_game_tree", {"datamodel_type": "Server"})

    def test_ambiguous_windows_and_models_never_fall_back_to_edit(self):
        self.rows.append(dict(PROJECT, id="other"))
        self.blocked("execute_luau", {"datamodel_type": "Client", "code": "probe"})
        self.blocked("search_game_tree", {"datamodel_type": "Client"})
        self.rows.pop()
        self.state["availableDataModelTypes"].append("Client")
        for name, args in (("execute_luau", {"code": "probe"}), ("search_game_tree", {})):
            self.blocked(name, args)
            self.blocked(name, dict(args, datamodel_type="Client", data_model="Edit"))
            self.assertIn("Ambiguous", self.blocked(name, dict(args, datamodel_type="Client")))
        server = {"studio_id": "game", "datamodel_type": "Server", "code": "probe"}
        self.call("execute_luau", server)
        self.assertEqual(self.sent, [("execute_luau", server)])

    def test_runtime_denial_is_returned_once_even_when_the_model_is_listed(self):
        self.reply = {"isError": True, "content": [{"type": "text", "text": "access denied"}]}
        args = {"studio_id": "game", "datamodel_type": "Client", "code": "probe"}
        response = self.invoke("execute_luau", args)
        self.assertTrue(response["isError"])
        self.assertIn("access denied", response["content"][0]["text"])
        self.assertEqual(self.sent, [("execute_luau", args)])

    def test_stale_or_foreign_window_cannot_be_selected_for_an_edit(self):
        args = {"studio_id": "game", "datamodel_type": "Edit"}
        for row in (dict(PROJECT, id="changed"), dict(PROJECT, placeId=8), dict(PROJECT, mode="Edit")):
            self.rows = [HOME, row]
            self.blocked("multi_edit", args)
        self.rows = [PROJECT]
        with mock.patch.object(self.game, "observer_status", return_value={"state": "live"}):
            self.blocked("multi_edit", args)
        self.rows = [dict(PROJECT, availableDataModelTypes=["Edit"])]
        self.state = {"playState": "Stopped"}
        self.blocked("multi_edit", args)

    def test_live_schema_and_play_evidence_are_required(self):
        args = {"datamodel_type": "Edit", "code": "mock"}
        self.call("execute_luau", args)
        for state in ({}, {"isPlaying": False}, {"availableDataModelTypes": ["Edit"]},
                      dict(PLAY, isPlaying=False), dict(EDIT, isPaused=True), dict(EDIT, isPlaying=0),
                      dict(EDIT, placeId=8), dict(EDIT, studio_id="other"), dict(EDIT, persistedToCloud=False)):
            with self.subTest(state=state):
                self.state = state
                self.blocked("execute_luau", args)
        self.state = PLAY
        spec = self.tools["execute_luau"]["inputSchema"]
        spec["properties"]["datamodel_type"] = {"enum": ["Client"]}
        self.blocked("execute_luau", args)
        del spec["properties"]["datamodel_type"]
        self.blocked("execute_luau", args)
        del self.tools["get_studio_state"]
        self.blocked("multi_edit", {"datamodel_type": "Edit"})
        del self.tools["execute_luau"]
        self.assertIn("no tool", self.blocked("execute_luau", args))

    def test_place_changes_during_state_lookup(self):
        for new in ([HOME], [dict(PROJECT, placeId=8)], [dict(PROJECT, id="other")],
                    [PROJECT, dict(PROJECT, id="other")], [dict(PROJECT, name="changed")]):
            self.proxy.call_tool.side_effect = [{"studios": [PROJECT]}, PLAY, {"studios": new}]
            self.blocked("multi_edit", {"datamodel_type": "Edit"})

    def test_home_is_explicit_and_only_allows_discovery_and_opening(self):
        self.assertEqual(self.call("list_roblox_studios")["studios"], self.rows)
        home = {"studio_id": "home"}
        self.reply = {"structuredContent": {"mode": "Unavailable", "state": "Place is not open"}}
        self.assertEqual(self.call("get_studio_state", home)["mode"], "Unavailable")
        self.call("list_place", dict(home, source="Recent"))
        self.blocked("list_place")
        self.blocked("list_place", {"studio_id": "game"})
        for name in ("script_read", "multi_edit", "execute_luau", "save_place", "close_place",
                     "list_plugin_guis", "request_permission_change"):
            self.blocked(name, home, confirm=True)
        self.assertEqual([name for name, _ in self.sent], ["get_studio_state", "list_place"])

    def test_disagreeing_process_mode_or_responsiveness_blocks_dispatch(self):
        args = {"studio_id": "game", "code": "mock", "datamodel_type": "Edit"}
        self.rows = [dict(PROJECT, PID=123)]
        for fields in ({"pid": 321}, {"pid": 123, "PID": 321}, {"currentStudioMode": "Play"},
                       {"Current Studio Mode": "Play"}, {"responsive": False}, {"responsive": "false"},
                       {"Responsive": False}, {"responsive": 1}):
            with self.subTest(fields=fields):
                self.state = dict(EDIT, **fields)
                self.blocked("execute_luau", args)
        self.state = dict(EDIT, pid=123)
        self.call("execute_luau", args)
        self.assertEqual(self.sent, [("execute_luau", args)])

    def test_mutating_state_probes_are_not_used_as_proof(self):
        self.state = EDIT
        for probe in ("get_studio_state", "list_roblox_studios"):
            self.tools[probe]["annotations"] = {"destructiveHint": True}
            self.blocked("execute_luau", {"studio_id": "game", "code": "mock"})
            self.assertNotIn(probe, [call.args[0] for call in self.proxy.call_tool.call_args_list])
            self.proxy.call_tool.reset_mock()
            self.tools[probe].pop("annotations")

    def test_no_place_id_does_not_identify_the_start_page(self):
        for row in ({"id": "home"}, dict(HOME, mode="Edit"), dict(HOME, name="local.rbxl"),
                    dict(HOME, currentStudioMode="Play"), dict(HOME, responsive="false"),
                    dict(HOME, persistedToCloud=True), dict(HOME, filePath="x"), dict(HOME, isPlaying=True)):
            self.rows = [row]
            self.blocked("list_place", {"studio_id": "home"})
            self.blocked("open_place", {"studio_id": "home", "place_id": 7}, confirm=True)

    def test_open_requires_project_authorization_and_observer_exclusivity(self):
        args = {"studio_id": "home", "place_id": 7}
        self.blocked("open_place", args, confirm=True)
        self.rows = [HOME]
        self.blocked("open_place", args)
        self.blocked("open_place", args, confirm=1)
        self.blocked("open_place", dict(args, place_id=8), confirm=True)
        self.blocked("open_place", dict(args, place_id=True), confirm=True)
        self.blocked("open_place", dict(args, universe_id=1), confirm=True)
        with mock.patch.object(self.game, "observer_status", return_value={"state": "joining"}), \
                mock.patch.object(mcp, "tool_disconnect") as disconnect:
            self.blocked("open_place", args, confirm=True)
            disconnect.assert_not_called()
        self.call("open_place", args, confirm=True)
        self.assertEqual(self.sent, [("open_place", args)])
        self.assertIsNone(self.game._studio_tools)
        self.rows = [PROJECT]
        self.blocked("open_place", args, confirm=True)

    def test_open_is_not_sent_while_another_window_may_be_changing_places(self):
        other = dict(PROJECT, id="other", placeId=8, name="Other")
        lists = []
        self.proxy.call_tool.side_effect = lambda *args: {"studios": lists.pop(0)}
        for busy in (0, 1):
            lists[:] = [[HOME, dict(other, responsive=i != busy)] for i in range(2)]
            self.assertIn(mcp.STUDIO_BUSY, self.blocked("open_place", {"studio_id": "home", "place_id": 7}, confirm=True))
        for first in (dict(other, placeId=7), {"id": "other", "name": "Loading"}):
            lists[:] = [[HOME, first], [HOME, other]]
            self.blocked("open_place", {"studio_id": "home", "place_id": 7}, confirm=True)

    def test_another_game_may_change_while_a_place_opens_but_not_the_windows(self):
        args = {"studio_id": "home", "place_id": 7}
        other = dict(PROJECT, id="other", placeId=8, name="Other")
        listings = []
        self.proxy.call_tool.side_effect = lambda name, arguments: {"studios": deepcopy(listings.pop(0))}
        for after, said in (([HOME, dict(other, placeId=7)], "already open"), ([HOME], "changed before opening"),
                            ([HOME, other, dict(other, id="new")], "changed before opening"),
                            ([dict(PROJECT, id="home"), other], "changed before opening")):
            with self.subTest(after=after):
                listings[:] = [[HOME, other], after]
                self.assertIn(said, self.blocked("open_place", args, confirm=True))
        listings[:] = [[HOME, dict(other, serverMemoryUsage="1 GB")],
                       [HOME, dict(other, serverMemoryUsage="2 GB", mode="Play")]]
        self.call("open_place", args, confirm=True)
        self.assertEqual(self.sent, [("open_place", args)])

    def test_template_must_come_from_the_same_start_page(self):
        self.rows = [HOME, dict(HOME, id="second")]
        args = {"studio_id": "home", "place_id": 91}
        self.blocked("open_place", args, template=True, confirm=True)
        self.reply = {"structuredContent": {"templates": [{"placeId": "91"}]}}
        self.call("list_place", {"studio_id": "home", "source": "Templates"})
        self.blocked("open_place", args, confirm=True)
        self.blocked("open_place", dict(args, studio_id="second"), template=True, confirm=True)
        self.call("open_place", args, template=True, confirm=True)
        self.assertEqual(self.sent[-1], ("open_place", args))
        self.blocked("open_place", args, template=True, confirm=True)

    def test_universe_must_be_listed_with_the_configured_place(self):
        self.rows = [HOME]
        self.reply = {"structuredContent": {"places": [{"placeId": 7, "universeId": 10},
                                                        {"placeId": 8, "universeId": 11}]}}
        self.call("list_place", {"studio_id": "home", "source": "Recent"})
        args = {"studio_id": "home", "place_id": "7", "universe_id": "10"}
        self.blocked("open_place", dict(args, universe_id="11"), confirm=True)
        self.blocked("open_place", dict(args, place_id="8", universe_id="11"), confirm=True)
        self.call("open_place", args, confirm=True)
        self.assertEqual(self.sent[-1], ("open_place", args))

    def test_template_evidence_expires_and_cannot_survive_a_window_change(self):
        self.rows = [HOME]
        args = {"studio_id": "home", "place_id": 91}
        self.reply = {"structuredContent": {"templates": [{"templateId": 91}]}}
        for changed in (False, True):
            self.call("list_place", {"studio_id": "home", "source": "Templates"})
            if changed:
                self.rows = [dict(PROJECT, id="home")]
                self.call("list_roblox_studios")
                self.rows = [HOME]
                self.blocked("open_place", args, template=True, confirm=True)
            else:
                with mock.patch.object(mcp.time, "monotonic", return_value=self.game._studio_listing[3] + 121):
                    self.blocked("open_place", args, template=True, confirm=True)

    def test_local_file_needs_a_verified_absolute_workspace_path(self):
        self.rows = [HOME]
        file = self.game.root / "Área.rbxlx"
        file.touch()
        args = {"studio_id": "home", "file_path": str(file)}
        with tempfile.TemporaryDirectory() as other:
            outside = Path(other) / file.name
            outside.touch()
            for bad in (file.name, str(outside), str(file.with_suffix(".txt")), str(file / ".." / file.name)):
                self.blocked("open_place", dict(args, file_path=bad), confirm=True)
        self.blocked("open_place", dict(args, place_id=7), confirm=True)
        self.call("open_place", args, confirm=True)
        self.rows = [{"id": "local", "name": file.name}]
        local = {"studio_id": "local"}
        self.state = EDIT
        self.blocked("save_place", local, confirm=True)
        self.blocked("save_place", local, local_file=str(file), confirm=True)
        self.state = dict(EDIT, filePath=str(file))
        self.reply = {"structuredContent": {"status": "Saved"}}
        self.call("save_place", local, local_file=str(file), confirm=True)
        self.assertEqual(self.sent[-1], ("save_place", local))

    def test_edit_available_in_play_does_not_allow_save_or_close(self):
        for name in ("save_place", "close_place"):
            for state in (PLAY, dict(PLAY, playState="Paused"), dict(EDIT, isPlaying=True), {}):
                self.state = state
                self.blocked(name, confirm=True)
            self.state = EDIT
            self.blocked(name)
            self.blocked(name, {"discard": True}, confirm=True)
            self.reply = {"structuredContent": {"status": "Saved", "version": 7}}
            self.call(name, confirm=True)
            self.assertIsNone(self.game._studio_tools)
        self.assertEqual([name for name, _ in self.sent], ["save_place", "close_place"])
        self.rows = [HOME]
        self.blocked("save_place", {"studio_id": "game"}, confirm=True)

    def test_transitions_are_explicit(self):
        self.blocked("start_stop_play", {"is_start": False})
        self.blocked("start_stop_play", {"is_start": 0}, confirm=True)
        self.blocked("start_stop_play", {"is_start": True}, confirm=True)
        self.call("start_stop_play", {"is_start": False}, confirm=True)
        self.assertIsNone(self.game._studio_tools)

    def test_unknown_or_mismatched_save_receipts_do_not_confirm_a_save(self):
        self.state = EDIT
        for receipt in ({},
                        {"status": "Saved", "version": 7, "ok": False}):
            self.reply = {"structuredContent": receipt}
            before = len(self.sent)
            result = self.invoke("save_place", confirm=True)
            self.assertTrue(result["isError"])
            self.assertIn("unconfirmed", result["content"][0]["text"])
            self.assertEqual(len(self.sent), before + 1)
            self.assertIn("nothing was sent", self.invoke("save_place", confirm=True)["content"][0]["text"])
            self.assertEqual(len(self.sent), before + 1)
            for record in Path(self.game.state).glob("studio-*.state.json"):
                record.unlink()  # as if settled

    def test_permission_changes_need_user_approval_and_matching_experience(self):
        self.state = dict(EDIT, universeId=14)
        args = {"allowed": True, "experience_id": "14"}
        for confirm in (False, None, 1, "true"):
            self.blocked("request_permission_change", args, confirm=confirm)
        self.blocked("request_permission_change", dict(args, experience_id="99"), confirm=True)
        self.blocked("request_permission_change", dict(args, changes=[{"experience_id": "99"}]), confirm=True)
        self.call("request_permission_change", args, confirm=True)
        self.assertEqual(self.sent, [("request_permission_change", dict(args, studio_id="game"))])

    def test_schema_discovery_does_not_authorize_dangerous_shortcuts(self):
        for name in ("publish_place", "publish_plugin", "install_plugin", "open_cloud", "delete_place"):
            self.tools[name] = tool(name)
            message = {"method": "tools/call", "params": {"name": "studio_tools", "arguments": {"tool": name}}}
            response = mcp.handle(self.game, message)
            self.assertEqual(json.loads(response["content"][0]["text"])["tools"], [self.tools[name]])
            self.blocked(name, confirm=True)
        self.assertIn("no tool", self.blocked("reload_plugin", confirm=True))

    def test_guarded_call_needs_live_session_and_targeting_capabilities(self):
        args = {"studio_id": "game", "datamodel_type": "Edit"}
        self.call("multi_edit", args)
        del self.tools["get_studio_state"]["inputSchema"]["properties"]["studio_id"]
        self.blocked("multi_edit", args)
        self.tools["get_studio_state"] = tool("get_studio_state")
        del self.tools["list_roblox_studios"]
        self.blocked("multi_edit", args)
        self.assertEqual(self.sent, [("multi_edit", args)])

    def test_plugin_actions_need_approval_and_keep_the_advertised_model_field(self):
        self.tools["invoke_plugin_action"] = tool("invoke_plugin_action", "action_id")
        args = {"plugin_id": "panel", "open": True}
        self.blocked("open_plugin", args, confirm=True)
        args["data_model"] = "Edit"
        self.blocked("open_plugin", args)
        self.call("open_plugin", args, confirm=True)
        self.blocked("invoke_plugin_action", {"action_id": "demo"})
        self.call("invoke_plugin_action", {"action_id": "demo"}, confirm=True)
        self.assertEqual(self.sent, [("open_plugin", dict(args, studio_id="game")),
                                     ("invoke_plugin_action", {"action_id": "demo", "studio_id": "game"})])

    def test_plugin_capture_is_explicit_bounded_and_preserves_text(self):
        self.call("list_plugin_actions")
        self.call("list_plugin_guis")
        data = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
        image = {"type": "image", "data": data, "mimeType": "image/png"}
        self.reply = {"content": [image, image], "structuredContent": {"width": 1}}
        args = {"plugin_gui_id": "panel"}
        content = self.invoke("capture_plugin_gui", args)["content"]
        self.assertEqual(json.loads(content[0]["text"]), {"width": 1})
        self.assertEqual(content[1:], [image])
        for bad in ("!" * 8, "A" * 700001):
            self.reply["content"] = [dict(image, data=bad)]
            omitted = self.invoke("capture_plugin_gui", args)["content"]
            self.assertEqual(len(omitted), 1)
            self.assertIn("omitted", omitted[0]["text"])
            self.assertNotIn(bad, omitted[0]["text"])
