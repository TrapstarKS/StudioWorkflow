import unittest
from types import SimpleNamespace
from unittest import mock

from studioworkflow import mcp, studio, studio_reply

SCHEMA = {"name": "execute_luau", "inputSchema": {"properties": {"code": {}, "datamodel_type": {}, "studio_id": {}}}}


class StudioCallTest(unittest.TestCase):
    def game(self, studios, listing=None):
        calls, probes = [], []
        catalog = [SCHEMA, {"name": "list_roblox_studios", "inputSchema": {"properties": {}}},
                   {"name": "get_studio_state", "inputSchema": {"properties": {"studio_id": {}}}}]

        class Studio:
            def call_tool(self, name, arguments):
                if name == "get_studio_state":
                    probes.append(arguments.copy())
                    row = self.sessions[arguments["studio_id"]]
                    return {"studio_id": row["id"], "placeId": row["placeId"], "isPlaying": game.playing,
                            "availableDataModelTypes": ["Edit", "Server", "Client"] if game.playing else ["Edit"]}
                if name != "list_roblox_studios" or arguments:
                    raise AssertionError("Unexpected Studio query")
                rows = listing() if listing else (studios.pop(0) if len(studios) > 1 else studios[0])
                self.sessions = {row.get("id"): row for row in reversed(rows)}
                return {"studios": rows}

            def request(self, method, params):
                if method != "tools/call" or params["name"] != "execute_luau":
                    raise AssertionError("Unexpected Studio action")
                calls.append(params)
                return {"content": [{"type": "text", "text": '{"ok": true}'}]}

        game = SimpleNamespace(place=lambda name: "main", place_id=lambda place: 7, studio=Studio,
                               config={"places": {"main": {"place_id": 7}}}, playing=False,
                               observer_status=lambda place: {"state": "stopped"},
                               studio_tools=lambda refresh=False: catalog, calls=calls, probes=probes, window=Studio)
        return game

    def assert_dispatches(self, game, studio_id, *models):
        self.assertEqual(game.probes, [{"studio_id": studio_id} for _ in models])
        targets = [(call["arguments"]["studio_id"], call["arguments"]["datamodel_type"]) for call in game.calls]
        self.assertEqual(targets, [(studio_id, model) for model in models])

    def test_defaults_to_edit_and_injects_fresh_require_on_the_same_line(self):
        game = self.game([[{"placeId": 7, "id": "s1"}]])
        mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return freshRequire(x)"}})
        self.assert_dispatches(game, "s1", "Edit")
        arguments = game.calls[0]["arguments"]
        self.assertNotIn("\n", arguments["code"])
        self.assertTrue(arguments["code"].endswith("return freshRequire(x)"))
        game.playing = True
        mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return 1", "datamodel_type": "Server"}})
        self.assert_dispatches(game, "s1", "Edit", "Server")
        self.assertEqual(game.calls[-1]["arguments"], {"code": "return 1", "datamodel_type": "Server", "studio_id": "s1"})

    def test_retries_once_when_studio_is_not_listed_yet(self):
        game = self.game([[], [{"placeId": 7, "id": "s2"}]])
        with mock.patch.object(mcp.time, "sleep") as sleep:
            mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return 1"}})
        sleep.assert_called_once()
        self.assert_dispatches(game, "s2", "Edit")

    def test_gives_up_after_the_same_retry_window_when_the_place_is_not_open(self):
        game = self.game([[{"placeId": 8, "id": "other"}]])
        now, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds
        with mock.patch.object(mcp.time, "monotonic", lambda: now[0]), mock.patch.object(mcp.time, "sleep", sleep):
            with self.assertRaisesRegex(mcp.ToolError, "No open Studio.* without Studio.*live_luau.*user's approval"):
                mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return 1"}})
        self.assertEqual(sleeps[0], 0.25)  # first retry comes early, so a slightly late listing is found fast
        self.assertAlmostEqual(sum(sleeps), 1.5)
        self.assertEqual(game.probes, [])
        self.assertEqual(game.calls, [])

    def test_the_retry_window_starts_after_a_slow_first_listing(self):
        now, listed = [0.0], []

        def listing():  # each listing takes 0.8 s; Studio lists the place from 1.9 s on
            listed.append(now[0])
            now[0] += 0.8
            return [{"placeId": 7, "id": "late"}] if listed[-1] >= 1.9 else []

        def sleep(seconds):
            now[0] += seconds
        game = self.game([], listing)
        with mock.patch.object(mcp.time, "monotonic", lambda: now[0]), mock.patch.object(mcp.time, "sleep", sleep):
            mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return 1"}})
        # The last retry is 1.5 s after the first listing returned, at 2.3 s.
        self.assertAlmostEqual(listed[-2], 2.3)
        self.assertAlmostEqual(listed[-1], 3.1)  # recheck the selected ID after the state query
        self.assert_dispatches(game, "late", "Edit")

    def refusal(self, game, text, tool="execute_luau", **arguments):
        studio = game.window()
        studio.request = lambda method, params: {"isError": True, "content": [{"type": "text", "text": text}]}
        game.studio = lambda: studio
        with self.assertRaises(mcp.ToolError) as refused:
            mcp.tool_studio_call(game, {"tool": tool, "arguments": arguments or {"code": "return 1"}})
        return refused.exception

    def test_code_that_failed_says_why(self):
        game = self.game([[{"placeId": 7, "id": "s1"}]])
        frame = "sabuiltin_Assistant.rbxm.Assistant.Packages._Index.AssistantUI.AssistantUI."
        said = 'MeshID is not a valid member of MeshPart "ReplicatedStorage.Models.Head"'
        error = self.refusal(game, f"{frame}Tools.ExecuteLuauTool:101: {frame}Util.CommandExecution:54: {said}")
        self.assertTrue(str(error).startswith(f"The code failed in Studio: {said}\n"), error)
        self.assertNotIn("sabuiltin", str(error))
        self.assertIn("stays done", str(error))
        self.assertEqual(error.details["code"], "studio_script_error")
        self.assertTrue(error.sent)

    def test_a_call_that_never_ran_is_not_blamed_on_its_code(self):
        game = self.game([[{"placeId": 7, "id": "s1"}]])
        for said in ("Edit datamodel is not available in Play mode", "Invalid datamodel_type: edit"):
            error = self.refusal(game, said)
            self.assertEqual(str(error), f"Studio refused execute_luau: {said}")
            self.assertEqual(error.details["code"], "studio_refused")
            self.assertTrue(error.details["action"].startswith("Read back what it may have changed"))

    def test_a_refusal_is_bounded_and_keeps_no_credential(self):
        game = self.game([[{"placeId": 7, "id": "s1"}]])
        error = str(self.refusal(game, "first\nx-api-key: abc123\nlast\x00\n" + "y" * 5000))
        self.assertIn("first\n[redacted]\nlast\n", error)
        self.assertNotIn("abc123", error)
        self.assertLess(len(error), 900)
        self.assertEqual(str(self.refusal(game, "")),
                         "Studio rejected the request. Inspect the selected Studio and its dialogs.")
        self.assertEqual(str(self.refusal(game, "access denied")), "Studio access denied.")

    def test_a_credential_is_left_out_however_it_is_written(self):
        for line in ('{"x-api-key": "abc123"}', "{'token': 'abc123'}", "to\x00ken: abc123",
                     "failed for _|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this|_abc123"):
            with self.subTest(line=line):
                self.assertEqual(studio_reply.reason(f"before\n{line}\nafter"), "before\n[redacted]\nafter")

    def test_no_answer_is_not_a_refusal(self):
        late = ("Request timed out", "Studio did not respond within 30 seconds", "No response from Studio",
                "The window is not\nresponding", "x" * 900 + " timed out", "token: abc123 timed out")
        for text in late:
            for name in ("multi_edit", "user_keyboard_input", "start_stop_play"):
                with self.subTest(name=name, text=text):
                    message, details = studio_reply.refusal(name, text)
                    self.assertIn("It may have been done", message)
                    self.assertEqual(details["code"], "delivery_unknown")
            with self.subTest(name="script_read", text=text):
                message, details = studio_reply.refusal("script_read", text)
                self.assertTrue(message.startswith("Studio did not answer script_read"), message)
                self.assertEqual(details["code"], "studio_no_answer")
            for name in ("save_place", "close_place"):
                with self.subTest(name=name, text=text):
                    message, details = studio_reply.refusal(name, text)
                    self.assertIn(f"did not answer {name}, which may have been done", message)
                    self.assertNotIn("rejected", message)
        self.assertEqual(studio_reply.refusal("script_read", "No such script")[1]["code"], "studio_refused")
        self.assertEqual(studio_reply.refusal("save_place", None)[0],
                         "Studio rejected the request. Inspect the selected Studio and its dialogs.")

    def test_a_refused_data_model_lists_the_ones_there_are(self):
        game = self.game([[{"placeId": 7, "id": "s1"}]])
        game.playing = True
        with self.assertRaisesRegex(mcp.ToolError, "Studio offers Client, Edit, Server now"):
            mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return 1"}})
        with self.assertRaisesRegex(mcp.ToolError, "datamodel_type is Edit, Server or Client, spelled so"):
            mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return 1", "datamodel_type": "edit"}})
        self.assertEqual(game.calls, [])

    def test_a_protocol_error_says_what_studio_refused(self):
        for raised, said in (("StudioMCP tools/call (-32602): Missing required argument: is_start",
                              "Studio refused screen_capture: Missing required argument: is_start"),
                             ("StudioMCP rejected this request",
                              "Studio rejected the request. Inspect the selected Studio and its dialogs.")):
            proxy = mock.Mock(request=mock.Mock(side_effect=studio.StudioMCPError(raised)))
            with self.subTest(raised=raised), self.assertRaises(mcp.ToolError) as refused:
                mcp.send_studio(mock.Mock(), proxy, "screen_capture", {})
            self.assertEqual(str(refused.exception), said)
            proxy.close.assert_not_called()
        for name in ("save_place", "close_place"):
            self.assertIn("Inspect the selected Studio", studio_reply.refusal(name, "private")[0])

    @mock.patch.object(mcp, "STUDIO_PATIENCE", 0)
    def test_a_window_that_cannot_be_identified_does_not_hide_the_others(self):
        mine = {"placeId": 7, "id": "s1", "name": "Main"}
        for odd, why, passed in (
                ({"id": "s2"}, "without a placeId", True), ({"id": "s2", "responsive": False}, "not responding", True),
                ({"id": "s2", "placeId": 9, "name": " "}, "Contradictory", False),
                ({"id": "s2", "placeId": 9, "persistedToCloud": False}, "Cannot verify the saved Roblox place", False),
                ({"placeId": 9}, "Missing or invalid studio_id", False), (dict(mine), "Duplicate studio_id", False)):
            with self.subTest(odd=odd):
                game = self.game([[mine, odd]])
                listed = mcp.tool_studio_call(game, {"tool": "list_roblox_studios"})
                self.assertEqual(listed["studios"][0], mine)
                self.assertIn(why, listed["studios"][1]["unidentified"])
                self.assertLessEqual(listed["studios"][1].keys(), {"id", "responsive", "unidentified"})
                self.assertIn("arguments.studio_id", listed["note"])
                run = {"tool": "execute_luau", "arguments": {"code": "return 1"}}
                with self.assertRaisesRegex(mcp.ToolError, why):  # it could be another window of this place
                    mcp.tool_studio_call(game, run)
                self.assertEqual(game.calls, [])
                run["arguments"]["studio_id"] = "s1"
                if passed:
                    self.assertEqual(mcp.tool_studio_call(game, run), {"ok": True})
                else:  # a list that contradicts itself proves nothing about any window
                    with self.assertRaisesRegex(mcp.ToolError, why):
                        mcp.tool_studio_call(game, run)
        self.assertNotIn("note", mcp.tool_studio_call(self.game([[mine]]), {"tool": "list_roblox_studios"}))

    def waiting(self, listing, tool="execute_luau", **options):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds
        game = self.game([], lambda: listing(now[0]))
        with mock.patch.object(mcp.time, "monotonic", lambda: now[0]), mock.patch.object(mcp.time, "sleep", sleep):
            try:
                answer = mcp.tool_studio_call(game, {"tool": tool, "arguments": {"code": "return 1", "studio_id": "s1"},
                                                     **options})
            except mcp.ToolError as error:
                answer = str(error)
        return answer, now[0], game

    def test_a_window_that_is_busy_for_a_moment_is_waited_for_before_anything_is_sent(self):
        awake = {"placeId": 7, "id": "s1", "name": "Main"}
        for busy in ({**awake, "responsive": False}, {"id": "s1", "responsive": False},
                     {"id": "s1", "name": "Main", "responsive": False}):
            with self.subTest(busy=busy):
                answer, waited, game = self.waiting(lambda now: [busy if now < 3 else awake])
                self.assertEqual((answer, len(game.calls)), ({"ok": True}, 1))
                self.assertLess(waited, 4)
        answer, waited, game = self.waiting(lambda now: [{**awake, "responsive": False}])
        self.assertEqual((answer, game.calls), (mcp.STUDIO_BUSY, []))
        self.assertAlmostEqual(waited, mcp.STUDIO_PATIENCE)

    def test_only_a_busy_window_is_waited_for(self):
        for rows, said in (([{"id": "s1"}], "without a placeId"), ([{"id": "s1", "placeId": 9}], "another place"),
                           ([], "no longer open")):
            with self.subTest(rows=rows):
                answer, waited, game = self.waiting(lambda now: rows)
                self.assertIn(said, answer)
                self.assertEqual((waited, game.calls), (0, []))
        busy = mock.Mock(side_effect=mcp.StudioBusy("busy"))
        for name in ("open_place", "close_place", "save_place", "start_stop_play", "list_place"):
            busy.reset_mock()
            with self.assertRaises(mcp.StudioBusy):
                mcp.awake_studio(60, name, busy)
            busy.assert_called_once()

    def test_the_named_window_itself_must_be_identified(self):
        game = self.game([[{"placeId": 7, "id": "s1"}, {"id": "s2"}]])
        with self.assertRaisesRegex(mcp.ToolError, "without a placeId"):
            mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {"code": "return 1", "studio_id": "s2"}})
        self.assertEqual(game.calls, [])

    def test_opening_and_closing_depend_on_every_window(self):
        for name in ("open_place", "close_place", "save_place", "start_stop_play", "list_place"):
            self.assertIsNone(mcp.pinned_window(name, "s1"))
        self.assertEqual(mcp.pinned_window("execute_luau", "s1"), "s1")

    def test_wrong_arguments_are_named_and_a_picture_needs_no_label(self):
        game = self.game([[{"placeId": 7, "id": "s1"}]])
        shot = {"name": "screen_capture", "inputSchema": {"required": ["capture_id", "studio_id"], "properties": {
            "capture_id": {"type": "string"}, "studio_id": {"type": "string"}, "look_at": {}, "datamodel_type": {}}}}
        code = {**SCHEMA, "inputSchema": {**SCHEMA["inputSchema"], "required": ["code"]}}
        catalog = [shot, code] + game.studio_tools()[1:]
        game.studio_tools = lambda refresh=False: catalog
        studio, sent = game.window(), []
        studio.request = lambda method, params: sent.append(params["arguments"]) or {
            "content": [{"type": "text", "text": '{"ok": true}'}]}
        game.studio = lambda: studio
        with self.assertRaises(mcp.ToolError) as refused:
            mcp.tool_studio_call(game, {"tool": "screen_capture", "arguments": {"lookat": 1}})
        self.assertIn("screen_capture does not take lookat. It takes capture_id, datamodel_type, look_at, studio_id.",
                      str(refused.exception))
        with self.assertRaisesRegex(mcp.ToolError, "Missing in arguments: code"):
            mcp.tool_studio_call(game, {"tool": "execute_luau", "arguments": {}})
        self.assertEqual(sent, [])
        mcp.tool_studio_call(game, {"tool": "screen_capture", "arguments": {}})
        self.assertRegex(sent[0]["capture_id"], r"\AScreenCapture_[0-9]+\Z")
        mcp.tool_studio_call(game, {"tool": "screen_capture", "arguments": {"capture_id": "mine"}})
        self.assertEqual(sent[1]["capture_id"], "mine")

    def test_collapses_repeated_console_lines(self):
        text = "start\n" + "ContentId failed\n" * 300 + "done"
        self.assertEqual(mcp.collapse_repeats(text), "start\nContentId failed  (x300)\ndone")
        self.assertEqual(mcp.collapse_repeats("a\nb"), "a\nb")


if __name__ == "__main__":
    unittest.main()
