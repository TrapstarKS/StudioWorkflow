"""studio_call with the replies current Studio sends: a JSON session list and a text get_studio_state.

Only StudioMCP's transport is replaced, so the proxy reads every reply the way it does with Studio."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import mcp, studio


EDIT = "- Current Studio Mode: Edit\n- Available DataModels: Edit"
PLAY = "- Current Studio Mode: Play\n- Available DataModels: Client, Server"
MARKER = "game.ServerStorage.PrivateName"
ROW = {"id": "studio-1", "name": "Test Place", "mode": "Edit", "placeId": 7, "universeId": 70,
       "persistedToCloud": True}
LUAU = {"code": "return 1"}
PATCH = {"file_path": "game.ServerScriptService.Example", "edits": [{"old_string": "a", "new_string": "b"}]}


def tool(name, required=(), **properties):
    if name != "list_roblox_studios":
        properties["studio_id"] = {"type": "string"}
        required = (*required, "studio_id")
    return {"name": name, "inputSchema": {"type": "object", "properties": properties, "required": list(required)}}


# The schemas Studio advertises for these tools, without their descriptions.
CATALOG = [
    tool("list_roblox_studios"),
    tool("get_studio_state"),
    tool("execute_luau", ("code", "datamodel_type"), code={"type": "string"},
         datamodel_type={"type": "string", "enum": ["Edit", "Client", "Server"]}),
    tool("multi_edit", ("file_path", "edits", "datamodel_type"), file_path={"type": "string"},
         edits={"type": "array"}, className={"type": "string"}, datamodel_type={"type": "string", "enum": ["Edit"]}),
    tool("start_stop_play", ("is_start",), is_start={"type": "boolean"}),
    tool("save_place", notes={"type": "string"}),
]


def text(value):
    return {"content": [{"type": "text", "text": value}]}


class TextStateCallTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 7}}}):
            self.game = mcp.Game(self.root)
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch("studioworkflow.studio.studio_mcp_command", side_effect=AssertionError))
        self.proxy = studio.StudioMCP.__new__(studio.StudioMCP)
        self.proxy.process, self.proxy.failure, self.proxy.closed = None, None, False
        self.proxy.request = self.request
        self.proxy.close = mock.Mock()
        self.game._studio = self.proxy
        self.addCleanup(self.game.close)
        self.rows = [dict(ROW)]
        self.listings = None
        self.state = EDIT
        self.reply = {"structuredContent": {"ok": True}}
        self.probes, self.sent = [], []

    def play(self):
        self.rows, self.state = [dict(ROW, mode="Play")], PLAY

    def request(self, method, params):
        if method == "tools/list":
            return {"tools": deepcopy(CATALOG)}
        self.assertEqual(method, "tools/call")
        name, arguments = params["name"], params["arguments"]
        if name == "list_roblox_studios":
            self.assertEqual(arguments, {})
            rows = self.listings.pop(0) if self.listings else self.rows
            return text(json.dumps({"studios": rows}))
        if name == "get_studio_state":
            self.probes.append(arguments)
            return text(self.state)
        self.sent.append((name, arguments))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def invoke(self, name, arguments, **options):
        payload = {"tool": name, "arguments": arguments, **options}
        return mcp.handle(self.game, {"method": "tools/call", "params": {"name": "studio_call", "arguments": payload}})

    def call(self, name, arguments, **options):
        response = self.invoke(name, arguments, **options)
        self.assertFalse(response.get("isError"), response)
        return json.loads(response["content"][0]["text"])

    def blocked(self, name, arguments, **options):
        before = list(self.sent)
        response = self.invoke(name, arguments, **options)
        self.assertEqual(self.sent, before)
        self.assertIs(response.get("isError"), True)
        message = response["content"][0]["text"]
        self.assertTrue(message.startswith("ToolError:"), message)
        self.assertNotIn(MARKER, message)
        return message

    def test_execute_luau_in_edit(self):
        self.assertEqual(self.call("execute_luau", dict(LUAU, datamodel_type="Edit")), {"ok": True})
        self.assertEqual(self.call("execute_luau", dict(LUAU)), {"ok": True})  # Edit is the default outside Play
        target = dict(LUAU, datamodel_type="Edit", studio_id="studio-1")
        self.assertEqual(self.sent, [("execute_luau", target)] * 2)
        self.assertEqual(self.probes, [{"studio_id": "studio-1"}] * 2)
        for model in ("Server", "Client"):
            self.assertIn(model, self.blocked("execute_luau", dict(LUAU, datamodel_type=model)))

    def test_multi_edit_in_edit(self):
        self.assertEqual(self.call("multi_edit", dict(PATCH, datamodel_type="Edit")), {"ok": True})
        self.assertEqual(self.sent, [("multi_edit", dict(PATCH, datamodel_type="Edit", studio_id="studio-1"))])
        for model in ("Server", "Client", "edit", None):
            self.blocked("multi_edit", dict(PATCH, datamodel_type=model))

    def test_execute_luau_in_play_runs_only_where_studio_says_it_can(self):
        self.play()
        for model in ("Server", "Client"):
            self.assertEqual(self.call("execute_luau", dict(LUAU, datamodel_type=model)), {"ok": True})
            self.assertEqual(self.sent[-1], ("execute_luau", dict(LUAU, datamodel_type=model, studio_id="studio-1")))
        self.blocked("execute_luau", dict(LUAU))  # no default target during Play
        self.assertIn("Edit", self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit")))
        self.state = "- Current Studio Mode: Play\n- Available DataModels: Server"
        self.blocked("execute_luau", dict(LUAU, datamodel_type="Client"))
        self.assertEqual(len(self.sent), 2)

    def test_multi_edit_in_play_is_refused_while_studio_lists_no_edit_model(self):
        self.play()
        self.assertIn("Edit", self.blocked("multi_edit", dict(PATCH, datamodel_type="Edit")))
        for model in ("Server", "Client"):
            self.blocked("multi_edit", dict(PATCH, datamodel_type=model))
        self.blocked("multi_edit", dict(PATCH))
        # a build that keeps the Edit model during Play takes the edit there, and only there
        self.state = "- Current Studio Mode: Play\n- Available DataModels: Edit, Client, Server"
        self.assertEqual(self.call("multi_edit", dict(PATCH, datamodel_type="Edit")), {"ok": True})
        self.assertEqual(self.sent, [("multi_edit", dict(PATCH, datamodel_type="Edit", studio_id="studio-1"))])

    def test_an_unreadable_or_contradictory_state_sends_nothing(self):
        states = ("", "Studio is busy " + MARKER, "- Current Studio Mode: Edit",
                  EDIT + "\n- Current Studio Mode: Play", EDIT + "\n" + MARKER + ": Play\n- Is Playing: true",
                  PLAY,  # the session list still says Edit
                  "- Current Studio Mode: Edit\n- Available DataModels: Edit, Server",
                  "- Current Studio Mode: Edit\n- Available DataModels: Plugin",
                  EDIT + "\n- Studio ID: studio-2", EDIT + "\n- Place ID: 8", EDIT + "\n- Error: " + MARKER)
        for state in states:
            for name, arguments in (("execute_luau", LUAU), ("multi_edit", PATCH)):
                with self.subTest(state=state, tool=name):
                    self.state = state
                    self.blocked(name, dict(arguments, datamodel_type="Edit"))
        self.assertIn("get_studio_state", self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit")))

    def test_the_session_is_checked_again_after_the_state(self):
        moved = [dict(ROW, id="studio-2")]
        for name, arguments in (("execute_luau", LUAU), ("multi_edit", PATCH)):
            with self.subTest(tool=name):
                self.listings = [self.rows, moved]
                self.blocked(name, dict(arguments, datamodel_type="Edit"))
        self.listings = [self.rows, [dict(ROW, mode="Play")]]  # Play started between the two looks
        self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit"))

    def test_memory_that_moves_between_two_lists_is_the_same_session(self):
        def listed(server, client, **fields):
            row = {k: v for k, v in dict(ROW, **fields).items() if k != "mode"}
            return [dict(row, state=EDIT + f"\n- Server memory usage: {server} MB\n- Client memory usage: {client} MB")]

        for name, arguments in (("execute_luau", LUAU), ("multi_edit", PATCH)):
            with self.subTest(tool=name):
                self.sent.clear()
                self.listings = [listed(1201, 900), listed(1207.5, 899)]
                self.assertEqual(self.call(name, dict(arguments, datamodel_type="Edit")), {"ok": True})
                self.assertEqual(len(self.sent), 1)
        # Flat fields and one that no version of this tool knows yet.
        self.listings = [[dict(ROW, serverMemoryUsage="1 GB", frameTime=8)],
                         [dict(ROW, serverMemoryUsage="2 GB", frameTime=17, responsive=True)]]
        self.assertEqual(self.call("execute_luau", dict(LUAU, datamodel_type="Edit")), {"ok": True})

    def test_a_session_that_really_changed_is_refused_whatever_its_memory_says(self):
        first = dict(ROW, serverMemoryUsage="1 GB")
        for change in ({"id": "studio-2"}, {"name": "Another"}, {"placeId": 8}, {"pid": 99}, {"mode": "Play"},
                       {"isPlaying": True}):
            with self.subTest(change=change):
                self.listings = [[first], [dict(first, serverMemoryUsage="2 GB", **change)]]
                message = self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit"))
                self.assertIn("Studio session changed during the request", message)
        self.listings = [[first], []]
        self.assertIn("changed", self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit")))
        self.listings = [[first], [dict(first), dict(first, id="studio-2")]]
        self.assertIn("changed", self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit")))
        self.listings = [[first], [dict(first, responsive=False)]]
        self.assertIn("not responding", self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit")))

    def test_a_repeated_field_that_disagrees_in_the_second_list_sends_nothing(self):
        first = dict(ROW, serverMemoryUsage="1 GB", isPlaying=False, is_playing=False)
        for change in ({"isPlaying": True}, {"is_playing": True}, {"isPlaying": 0}, {"is_playing": 0},
                       {"place_id": 8}, {"MODE": "Play"}):
            with self.subTest(change=change):
                self.listings = [[first], [dict(first, serverMemoryUsage="2 GB", **change)]]
                self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit"))
        for same in ({}, {"place_id": "7"}, {"MODE": "Edit"}):
            with self.subTest(same=same):
                row = dict(first, **same)
                self.listings = [[row], [dict(row, serverMemoryUsage="2 GB")]]
                self.assertEqual(self.call("execute_luau", dict(LUAU, datamodel_type="Edit")), {"ok": True})

    def test_the_type_of_a_session_field_is_part_of_it(self):
        self.assertNotEqual(mcp.session_key(dict(ROW, isRunning=False)), mcp.session_key(dict(ROW, isRunning=0)))
        self.assertEqual(mcp.session_key(dict(ROW, placeId="7")), mcp.session_key(ROW))
        with self.assertRaisesRegex(ValueError, "Conflicting Studio session fields"):
            mcp.session_key(dict(ROW, isRunning=False, is_running=0))

    def test_another_session_place_or_observer_is_not_a_target(self):
        self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit", studio_id="studio-9"))
        self.rows = [dict(ROW), dict(ROW, id="foreign", placeId=8, universeId=80)]
        self.blocked("multi_edit", dict(PATCH, datamodel_type="Edit", studio_id="foreign"))
        self.rows = [dict(ROW), dict(ROW, id="studio-2")]
        self.blocked("execute_luau", dict(LUAU, datamodel_type="Edit"))  # two windows, none chosen
        self.rows = [dict(ROW)]
        leases = self.root / ".studio-workflow" / "tc-main.users"
        leases.mkdir(parents=True)
        (leases / "1.json").write_text("{}")
        for name, arguments in (("execute_luau", LUAU), ("multi_edit", PATCH)):
            self.blocked(name, dict(arguments, datamodel_type="Edit"))  # a Team Create observer is in use

    def test_play_transitions_still_need_confirm_and_the_state(self):
        self.play()
        self.blocked("start_stop_play", {"is_start": False})
        self.assertEqual(self.probes, [])
        self.blocked("start_stop_play", {"is_start": True}, confirm=True)  # already playing
        self.blocked("start_stop_play", {"is_start": False}, confirm="true")
        self.blocked("save_place", {}, confirm=True)  # never during Play
        self.assertEqual(self.call("start_stop_play", {"is_start": False}, confirm=True), {"ok": True})
        self.assertEqual(self.sent, [("start_stop_play", {"is_start": False, "studio_id": "studio-1"})])

    def test_an_edit_is_sent_once_whatever_studio_answers(self):
        self.reply = text("Edited " + MARKER)  # tools answer in prose as well
        self.assertEqual(self.call("multi_edit", dict(PATCH, datamodel_type="Edit")), {"text": "Edited " + MARKER})
        self.assertEqual(len(self.sent), 1)
        self.reply = RuntimeError("StudioMCP exited (EOF)")
        response = self.invoke("execute_luau", dict(LUAU, datamodel_type="Edit"))
        self.assertIs(response.get("isError"), True)
        self.assertIn("unconfirmed", response["content"][0]["text"])
        self.assertEqual(len(self.sent), 2)
        self.proxy.close.assert_called()


if __name__ == "__main__":
    unittest.main()
