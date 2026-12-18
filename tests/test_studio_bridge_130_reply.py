"""StudioMCP replies as Studio sends them today, read without Studio: get_studio_state is bulleted text."""

import json
import unittest

from studioworkflow import studio, studio_session


EDIT = "- Current Studio Mode: Edit\n- Available DataModels: Edit"
PLAY = "- Current Studio Mode: Play\n- Available DataModels: Client, Server"
EDIT_STATE = {"mode": "Edit", "availableDataModels": ["Edit"]}
PLAY_STATE = {"mode": "Play", "availableDataModels": ["Client", "Server"]}
MARKER = "game.ServerStorage.PrivateName"
ROW = {"id": "studio-1", "name": "Test Place", "mode": "Edit", "placeId": 7, "persistedToCloud": True}


def text(value):
    return {"content": [{"type": "text", "text": value}]}


def state(value):
    return studio.tool_value("get_studio_state", text(value))


class ReplyShapeTest(unittest.TestCase):
    def test_structured_content_and_json_text_are_unchanged(self):
        self.assertEqual(studio.tool_value("save_place", {"structuredContent": {"status": "Saved"}}), {"status": "Saved"})
        self.assertEqual(studio.tool_value("save_place", text('{"status": "NotNeeded"}')), {"status": "NotNeeded"})
        self.assertEqual(studio.tool_value("get_studio_state", text('{"playState": "Stopped"}')), {"playState": "Stopped"})
        both = {"structuredContent": {"status": "Saved"}, "content": [{"type": "text", "text": "ignored"}]}
        self.assertEqual(studio.tool_value("save_place", both), {"status": "Saved"})

    def test_a_result_nested_in_the_text_is_unwrapped(self):
        inner = {"content": [{"type": "text", "text": '{"studios": []}'}], "isError": False}
        self.assertEqual(studio.tool_value("list_roblox_studios", text(json.dumps(inner))), {"studios": []})
        self.assertEqual(studio.tool_value("list_roblox_studios", {"structuredContent": inner}), {"studios": []})
        self.assertEqual(state(json.dumps(text(PLAY))), PLAY_STATE)
        structured = {"content": [], "structuredContent": {"status": "Saved"}}
        self.assertEqual(studio.tool_value("save_place", text(json.dumps(structured))), {"status": "Saved"})

    def test_the_single_result_key_and_a_json_string_hold_the_same_text(self):
        self.assertEqual(studio.tool_value("get_studio_state", {"structuredContent": {"result": EDIT}}), EDIT_STATE)
        self.assertEqual(studio.tool_value("save_place", {"structuredContent": {"result": {"status": "Saved"}}}),
                         {"status": "Saved"})
        self.assertEqual(state(json.dumps(EDIT)), EDIT_STATE)

    def test_an_error_nested_in_the_text_is_still_an_error(self):
        failed = {"isError": True, "content": [{"type": "text", "text": "Studio is busy"}]}
        for reply in (failed, text(json.dumps(failed))):
            with self.subTest(reply=reply), self.assertRaisesRegex(studio.StudioMCPError, "Studio is busy"):
                studio.tool_value("get_studio_state", reply)
        with self.assertRaisesRegex(RuntimeError, "error flag"):
            studio.tool_value("get_studio_state", text(json.dumps({"content": [], "isError": "no"})))
        with self.assertRaisesRegex(RuntimeError, "tool content"):
            studio.tool_value("get_studio_state", text(json.dumps({"content": [7]})))

    def test_other_tools_still_need_an_object_and_the_reply_is_not_quoted(self):
        with self.assertRaisesRegex(RuntimeError, "Invalid StudioMCP tool JSON for save_place") as caught:
            studio.tool_value("save_place", text("Saved " + MARKER))
        self.assertNotIn(MARKER, str(caught.exception))
        # the state text is read for get_studio_state alone
        with self.assertRaisesRegex(RuntimeError, "Invalid StudioMCP tool JSON for list_roblox_studios"):
            studio.tool_value("list_roblox_studios", text(EDIT))
        for value in ("[1]", "7", "true", "null"):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "Expected a StudioMCP object"):
                studio.tool_value("list_roblox_studios", text(value))
        with self.assertRaisesRegex(RuntimeError, "empty reply"):
            studio.tool_value("save_place", {"content": []})

    def test_nesting_is_bounded(self):
        value = json.dumps({"status": "Saved"})
        for _ in range(6):
            value = json.dumps(value)
        with self.assertRaisesRegex(RuntimeError, "nested too deeply"):
            studio.tool_value("save_place", text(value))

    def test_call_tool_reads_the_same_replies(self):
        client = studio.StudioMCP.__new__(studio.StudioMCP)
        client.request = lambda method, params: text(PLAY)
        self.assertEqual(client.call_tool("get_studio_state", {"studio_id": "studio-1"}), PLAY_STATE)


class StateTextTest(unittest.TestCase):
    def test_edit_and_play_as_studio_writes_them(self):
        self.assertEqual(state(EDIT), EDIT_STATE)
        self.assertEqual(state(PLAY), PLAY_STATE)

    def test_bullets_spacing_and_line_endings_do_not_matter(self):
        for value in ("Current Studio Mode: Play\r\nAvailable DataModels: Client, Server\r\n",
                      "* Current Studio Mode : Play\n* Available DataModels:Client , Server",
                      "\n  - Current Studio Mode:   Play  \n\n  - Available DataModels:  Client,Server\n"):
            with self.subTest(value=value):
                self.assertEqual(state(value), PLAY_STATE)

    def test_other_labelled_lines_reach_the_session_checks_and_prose_is_ignored(self):
        value = (PLAY + "\n- Studio ID: studio-1\n- PID: 4242\n- Is Playing: true\n- Current Play State: Playing\n"
                 "Use start_stop_play to change it.")
        self.assertEqual(state(value), {**PLAY_STATE, "studioID": "studio-1", "pid": 4242, "isPlaying": True,
                                        "playState": "Playing"})

    def test_anything_ambiguous_is_refused_without_quoting_it(self):
        cases = {
            "": "no Studio mode line",
            "   \n\t": "no Studio mode line",
            "Studio is not responding": "no Studio mode line",
            "Error: Studio is not responding": "no Studio mode line",
            "- Current Studio Mode: Play": "no data model line",
            "- Available DataModels: Client, Server": "no Studio mode line",
            EDIT + "\n- Current Studio Mode: Play": "repeated field",
            PLAY + "\n- Mode: Play": "repeated field",
            PLAY + "\n- Available DataModels: Edit": "repeated field",
            PLAY + "\n- PID: 1\n- pid: 2": "repeated field",
            "- Current Studio Mode: Play\n- Available DataModels: Client, Plugin": "unrecognized data model list",
            "- Current Studio Mode: Play\n- Available DataModels: Client, Client": "unrecognized data model list",
            "- Current Studio Mode: Play\n- Available DataModels: client": "unrecognized data model list",
            "- Current Studio Mode: Play\n- Available DataModels:": "unrecognized data model list",
            "- Current Studio Mode: Play\n- Available DataModels: [Client, Server]": "unrecognized data model list",
            "- Current Studio Mode: Play (paused)\n- Available DataModels: Client, Server": "unrecognized Studio mode",
            "- Current Studio Mode:\n- Available DataModels: Edit": "unrecognized Studio mode",
            PLAY + "\n" + "x" * 5000: "reply too long",
            PLAY + "\nnote" * 40: "reply too long",
            PLAY + "\n\x07": "unprintable characters",
        }
        for value, reason in cases.items():
            value = value and value + "\n" + MARKER if "too long" not in reason else value
            with self.subTest(reason=reason, value=value[:60]):
                with self.assertRaisesRegex(RuntimeError, "Cannot read get_studio_state") as caught:
                    state(value)
                self.assertIn(reason, str(caught.exception))
                self.assertIn("not verified", str(caught.exception))
                self.assertNotIn(MARKER, str(caught.exception))
                self.assertIs(type(caught.exception), RuntimeError)  # the MCP layer shows only this type as a refusal

    def test_the_session_checks_accept_only_a_consistent_state(self):
        self.assertEqual(studio_session.play_state(ROW, state(EDIT)), (False, {"Edit"}))
        playing = dict(ROW, mode="Play")
        self.assertEqual(studio_session.play_state(playing, state(PLAY)), (True, {"Client", "Server"}))
        studio_session.check_identity(state(PLAY + "\n- Studio ID: studio-1"), playing, studio._cloud_id)
        for row, value in ((ROW, PLAY),  # the listing still says Edit
                           (playing, EDIT),
                           (ROW, EDIT + "\n- Is Playing: true"),
                           (ROW, EDIT + "\n- Play State: Paused"),
                           (ROW, EDIT + "\n- Is Playing: yes"),
                           (ROW, "- Current Studio Mode: Edit\n- Available DataModels: Edit, Server"),
                           (ROW, "- Current Studio Mode: Testing\n- Available DataModels: Edit")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                studio_session.play_state(row, state(value))
        for value in (PLAY + "\n- Studio ID: other", PLAY + "\n- Place ID: 8", PLAY + "\n- Error: timeout",
                      PLAY + "\n- PID: 0", PLAY + "\n- Name: Another Place"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                studio_session.check_identity(state(value), playing, studio._cloud_id)


TOOLS = [{"name": "list_roblox_studios", "inputSchema": {"properties": {}}},
         {"name": "get_studio_state", "inputSchema": {"properties": {"studio_id": {"type": "string"}}}},
         {"name": "save_place", "inputSchema": {"properties": {"studio_id": {"type": "string"},
                                                                "notes": {"type": "string"}}}}]


class SaveWithTextStateTest(unittest.TestCase):
    def setUp(self):
        self.rows = [dict(ROW)]
        self.state = EDIT
        self.saved = text('{"status": "Saved", "version": 12}')
        self.saves = []
        self.client = studio.StudioMCP.__new__(studio.StudioMCP)
        self.client.request = self.request

    def request(self, method, params):
        if method == "tools/list":
            return {"tools": [dict(tool) for tool in TOOLS]}
        self.assertEqual(method, "tools/call")
        name = params["name"]
        if name == "list_roblox_studios":
            return text(json.dumps({"studios": self.rows}))
        if name == "get_studio_state":
            self.assertEqual(params["arguments"], {"studio_id": "studio-1"})
            return text(self.state)
        self.assertEqual(name, "save_place")
        self.saves.append(params["arguments"])
        return self.saved

    def save(self):
        return studio.mcp_save("main", 7, _access=studio._StudioAccess(self.client, 7))

    def test_saves_once_in_verified_edit_mode(self):
        result = self.save()
        self.assertEqual((result["state"], result["version"]), ("saved", 12))
        self.assertEqual(self.saves, [{"studio_id": "studio-1"}])

    def test_play_or_an_unreadable_state_sends_no_save(self):
        cases = ((PLAY, "Edit", "needs_user_action"),  # the listing and the state disagree
                 (PLAY, "Play", "busy"),
                 ("- Current Studio Mode: Edit\n- Available DataModels: Edit, Server", "Edit", "needs_user_action"),
                 ("- Current Studio Mode: Edit", "Edit", "needs_user_action"),
                 (EDIT + "\n- Studio ID: other", "Edit", "needs_user_action"),
                 ("Studio is busy " + MARKER, "Edit", "needs_user_action"))
        for value, listed, expected in cases:
            with self.subTest(value=value, listed=listed):
                self.state, self.rows = value, [dict(ROW, mode=listed)]
                result = self.save()
                self.assertEqual(result["state"], expected)
                self.assertNotIn(MARKER, json.dumps(result))
                self.assertEqual(self.saves, [])

    def test_an_unreadable_save_reply_is_unconfirmed_and_not_repeated(self):
        self.saved = text("Saved " + MARKER)
        result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.assertIn("No second save", result["note"])
        self.assertNotIn(MARKER, json.dumps(result))
        self.assertEqual(len(self.saves), 1)


if __name__ == "__main__":
    unittest.main()
