import unittest
from types import SimpleNamespace
from unittest import mock

from studioworkflow import mcp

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
                self.sessions = {row["id"]: row for row in rows}
                return {"studios": rows}

            def request(self, method, params):
                if method != "tools/call" or params["name"] != "execute_luau":
                    raise AssertionError("Unexpected Studio action")
                calls.append(params)
                return {"content": [{"type": "text", "text": '{"ok": true}'}]}

        game = SimpleNamespace(place=lambda name: "main", place_id=lambda place: 7, studio=Studio,
                               config={"places": {"main": {"place_id": 7}}}, playing=False,
                               observer_status=lambda place: {"state": "stopped"},
                               studio_tools=lambda refresh=False: catalog, calls=calls, probes=probes)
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
            with self.assertRaisesRegex(mcp.ToolError, "No open Studio"):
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

    def test_collapses_repeated_console_lines(self):
        text = "start\n" + "ContentId failed\n" * 300 + "done"
        self.assertEqual(mcp.collapse_repeats(text), "start\nContentId failed  (x300)\ndone")
        self.assertEqual(mcp.collapse_repeats("a\nb"), "a\nb")


if __name__ == "__main__":
    unittest.main()
