"""One instance call with the place in the observer, open in Studio, or closed. No Studio, network or binary."""

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error

from studioworkflow import edit_owner, mcp, mcp_route, rbxl, studio_lifecycle


CLOSED = edit_owner.View("closed")
PART = {"name": "Part", "class": "Part", "path": "Workspace.Part", "children": 0}


def refused(message, code=400):
    error = mcp.ToolError(message)
    error.__cause__ = urllib.error.HTTPError("http://127.0.0.1/", code, "Bad Request", {}, None)
    return error


class FakeStudio:
    """StudioMCP with one window. `answer` gets the decoded request of studio_instances.luau."""

    def __init__(self, place_id, answer=None):
        self.rows = [{"id": "window", "name": "Test", "placeId": place_id}]
        self.answer = answer or (lambda request: {"ok": True, "result": {"path": "game", "items": []}})
        self.sent = []
        self.process = self.failure = None
        self.closed = self.playing = False

    def call_tool(self, name, arguments):
        if name == "list_roblox_studios":
            return {"studios": [dict(row) for row in self.rows]}
        if self.playing:
            return {"playState": "Playing", "availableDataModelTypes": ["Edit", "Client", "Server"]}
        return {"playState": "Stopped", "availableDataModelTypes": ["Edit"]}

    def request(self, method, params):
        if method == "tools/list":
            window = {"studio_id": {"type": "string"}}
            return {"tools": [
                {"name": "list_roblox_studios", "inputSchema": {"properties": {}}},
                {"name": "get_studio_state", "inputSchema": {"properties": window}},
                {"name": "execute_luau", "inputSchema": {"properties": {**window, "code": {}, "datamodel_type": {}}}}]}
        arguments = params["arguments"]
        self.sent.append(arguments)
        first = arguments["code"].split("\n", 1)[0]
        prefix = "local REQUEST = "
        request = json.loads(json.loads(first[len(prefix):])) if first.startswith(prefix) else arguments["code"]
        answer = self.answer(request)
        if isinstance(answer, Exception):
            raise answer
        text = answer if isinstance(answer, str) else mcp_route.MARK + json.dumps(answer)
        return {"content": [{"type": "text", "text": text}]}

    def close(self):
        self.closed = True


class RouteCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.dict(mcp.LIVE_EDITS, clear=True))
        self.enterContext(mock.patch.dict(mcp_route.CHECKED, clear=True))
        self.running = self.enterContext(mock.patch.object(mcp_route, "studio_running", return_value=True))
        self.owner = self.enterContext(mock.patch.object(edit_owner, "read", return_value=CLOSED))
        self.saved = self.enterContext(mock.patch.object(mcp, "saved_place", side_effect=mcp.ToolError("no key")))
        self.query = self.enterContext(mock.patch.object(rbxl, "rbxl_query", side_effect=AssertionError))
        self.game = self.new_game(7)

    def new_game(self, place_id, answer=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": place_id}}}):
            game = mcp.Game(root)
        self.addCleanup(game.close)
        game._studio = game.window = FakeStudio(place_id, answer)
        game.live = mock.Mock(side_effect=mcp.NotLive("state: stopped"))
        (game.state / "play").mkdir(parents=True)
        return game

    def call(self, name, /, game=None, **arguments):
        return mcp.call_tool(game or self.game, name, arguments)

    def keep(self, name, *, age, game=None):
        file = (game or self.game).state / "play" / name
        file.write_bytes(b"<roblox!")
        os.utime(file, (time.time() - age,) * 2)
        return file


class ReadRouteTests(RouteCase):
    CASES = (("explorer", {"path": "Workspace"}, "tree"), ("get_instance", {"path": "Workspace.Part"}, "get"),
             ("find_instances", {"name": "Part"}, "find"))

    def test_the_observer_answers_first_and_nothing_else_is_asked(self):
        self.game.live.side_effect = None
        for tool, arguments, operation in self.CASES:
            with self.subTest(tool=tool):
                self.game.live.return_value = {"from": operation}
                self.assertEqual(self.call(tool, **arguments),
                                 {"source": "observer", "age_seconds": 0, "from": operation})
        self.assertEqual(self.game.window.sent, [])
        self.saved.assert_not_called()

    def test_without_an_observer_the_window_of_this_place_answers(self):
        for tool, arguments, operation in self.CASES:
            with self.subTest(tool=tool):
                seen = []
                self.game.window.answer = lambda request: seen.append(request) or {"ok": True, "result": {"op": operation}}
                answer = self.call(tool, **arguments)
                self.assertEqual((answer["source"], answer["age_seconds"], answer["op"]), ("studio", 0, operation))
                self.assertEqual((seen[0]["op"], seen[0]["place_id"], seen[0]["writes"]), (operation, "7", False))
                self.assertEqual(self.game.window.sent[-1]["datamodel_type"], "Edit")
        self.saved.assert_not_called()

    def test_a_property_the_instance_does_not_have_reads_null_as_in_the_observer(self):
        self.game.window.answer = lambda request: {"ok": True, "result": {**PART, "properties": [], "missing": ["Nope"]}}
        answer = self.call("get_instance", path="Workspace.Part", properties=["Nope"])
        self.assertEqual(answer["properties"], {"Nope": None})
        self.assertNotIn("missing", answer)

    def test_a_closed_place_answers_from_the_saved_version_with_its_age(self):
        self.running.return_value = False
        file = self.keep("main-saved-v12.rbxl", age=5)
        self.saved.side_effect = None
        self.saved.return_value = (file, {"version": 12, "saved_seconds_ago": 86400}, None)
        self.query.side_effect = [
            {"path": "Workspace", "class": "Workspace", "children": 1, "truncated": False, "nodes": [
                {**PART, "depth": 1}]},
            {**PART, "properties": {"Anchored": True, "Attributes": {"Level": {"type": "Float64", "value": 3}}}},
            {"matches": [PART], "total": 1, "truncated": False}]
        answers = [self.call(tool, **arguments) for tool, arguments, _ in self.CASES]
        for answer in answers:
            self.assertEqual((answer["source"], answer["version"]), ("saved_version", 12))
            self.assertAlmostEqual(answer["age_seconds"], 86400, delta=5)
            self.assertIn("Studio: not running", answer["live"])
            self.assertIn("newer edits are missing", answer["note"])
        self.assertEqual(answers[0]["items"], [PART])
        self.assertEqual((answers[1]["properties"], answers[1]["attributes"]), ({"Anchored": True}, {"Level": 3}))
        self.assertEqual(answers[2]["results"], [PART])
        self.saved.assert_called_once()  # a version found this recently is not looked up again
        self.assertEqual(self.game.window.sent, [])

    def test_an_old_local_copy_answers_without_roblox_and_says_how_old_it_is(self):
        self.running.return_value = False
        self.query.side_effect = lambda query: {"matches": [], "total": 0, "truncated": False, "file": query["file"]}
        self.keep("main-saved-v3.rbxl", age=10)
        unknown = self.call("find_instances", name="Part")
        self.assertEqual((unknown["source"], unknown["age_seconds"], unknown["version"]), ("saved_version", None, 3))
        self.assertIn("age is unknown", unknown["note"])
        self.assertIn("no key", unknown["not_latest"])

        mcp_route.CHECKED.clear()
        mcp_route.record_saved(self.game.state / "play", "main", 3, 3 * 86400)
        self.assertAlmostEqual(self.call("find_instances", name="Part")["age_seconds"], 3 * 86400, delta=5)

        mcp_route.CHECKED.clear()
        export = self.keep("main-last.rbxl", age=7200)
        answer = self.call("find_instances", name="Part")
        self.assertEqual(answer["source"], "last_export")
        self.assertAlmostEqual(answer["age_seconds"], 7200, delta=5)
        self.assertEqual(self.query.call_args.args[0]["file"], str(export))

    def test_studio_that_closes_after_it_was_chosen_gives_way_to_the_saved_copy(self):
        self.keep("main-last.rbxl", age=60)
        self.query.side_effect = lambda query: {"matches": [PART], "total": 1, "truncated": False}
        self.game.window.answer = lambda request: OSError("pipe closed")
        answer = self.call("find_instances", name="Part")
        self.assertEqual((answer["source"], answer["results"]), ("last_export", [PART]))
        self.assertIn("StudioMCP disconnected", answer["live"])
        self.assertEqual(len(self.game.window.sent), 1)

    def test_an_observer_that_dies_in_the_middle_of_a_read_gives_way_too(self):
        silent = mcp.ToolError("observer API unreachable")
        silent.__cause__ = ConnectionResetError()
        for error in (silent, refused("observer stopping. no operation started")):
            with self.subTest(error=str(error)):
                self.game.live.side_effect = error
                self.assertEqual(self.call("explorer")["source"], "studio")

    def test_a_refusal_is_an_answer_and_no_other_source_is_asked(self):
        self.game.live.side_effect = refused("game has no child named \"Nope\"")
        with self.assertRaisesRegex(mcp.ToolError, "no child named"):
            self.call("explorer", path="Nope")
        self.assertEqual(self.game.window.sent, [])
        self.game.live.side_effect = mcp.NotLive("state: stopped")
        self.game.window.answer = lambda request: {"ok": False, "error": "game has no child named \"Nope\""}
        with self.assertRaisesRegex(mcp.ToolError, "^Studio: .*no child named"):
            self.call("explorer", path="Nope")
        self.saved.assert_not_called()

    def test_a_window_with_another_place_is_never_read(self):
        self.game.window.rows = [{"id": "window", "name": "Other", "placeId": 99}]
        with self.assertRaisesRegex(mcp.ToolError, "No open Studio has this place.*no key"):
            self.call("explorer")
        self.assertEqual(self.game.window.sent, [])

    def test_a_window_that_changed_places_during_a_read_gives_way_to_the_saved_copy(self):
        self.keep("main-last.rbxl", age=60)
        self.query.side_effect = lambda query: {"matches": [], "total": 0, "truncated": False}
        self.game.window.answer = lambda request: {
            "ok": False, "error": f"{mcp_route.OTHER_PLACE} 99 open, not 7", "restored": True}
        answer = self.call("find_instances", name="Part")
        self.assertEqual(answer["source"], "last_export")
        self.assertIn("has place 99 open", answer["live"])
        self.assertIn(f"`{mcp_route.OTHER_PLACE} ", mcp_route.SCRIPT.read_text(encoding="utf-8"))

    def test_a_read_gives_studio_seconds_and_an_edit_keeps_the_usual_time(self):
        seen, window = [], self.game.window
        window.answer = lambda request: seen.append(getattr(window, "deadline", None)) or {
            "ok": True, "result": {"path": "Workspace.Part", "items": []}}
        before = time.monotonic()
        self.call("explorer")
        self.call("set_properties", path="Workspace.Part", properties={"Anchored": True})
        self.assertLessEqual(seen[0] - before, mcp_route.READ_SECONDS + 5)
        self.assertIsNone(seen[1])

    def test_two_games_in_different_states_answer_side_by_side(self):
        other = self.new_game(8)
        other.live.side_effect = None
        other.live.return_value = {"path": "observer of 8"}
        self.game.window.answer = lambda request: {"ok": True, "result": {"path": f"window of {request['place_id']}"}}
        gate, answers = threading.Barrier(2), {}

        def ask(name, game):
            gate.wait(5)
            answers[name] = [self.call("explorer", game=game) for _ in range(5)]

        threads = [threading.Thread(target=ask, args=item) for item in (("seven", self.game), ("eight", other))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual({(a["source"], a["path"]) for a in answers["seven"]}, {("studio", "window of 7")})
        self.assertEqual({(a["source"], a["path"]) for a in answers["eight"]}, {("observer", "observer of 8")})
        self.assertEqual(other.window.sent, [])
        self.assertIsNot(mcp_route.studio_turn(self.game), mcp_route.studio_turn(other))

    def test_a_busy_studio_does_not_hold_a_read_for_ever(self):
        self.keep("main-last.rbxl", age=60)
        self.query.side_effect = lambda query: {"matches": [], "total": 0, "truncated": False}
        taken, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hold():
            with mcp_route.studio_turn(self.game):
                taken.set()
                release.wait(10)

        threading.Thread(target=hold, daemon=True).start()
        taken.wait(5)
        with mock.patch.object(mcp_route, "STUDIO_TURN_SECONDS", 0.05):
            answer = self.call("find_instances", name="Part")
        self.assertEqual(answer["source"], "last_export")
        self.assertIn("another call is using it", answer["live"])


class BusyObserverTests(RouteCase):
    BUSY = "Observer queue timed out. Check the sync bridge and observer status before retrying."

    def test_a_read_that_never_started_is_asked_again(self):
        self.game.live.side_effect = [refused(self.BUSY, 503), {"results": []}]
        self.assertEqual(self.call("find_instances", name="Part")["source"], "observer")
        self.assertEqual(self.game.live.call_count, 2)

    def test_an_observer_that_stays_busy_gives_way(self):
        self.game.live.side_effect = lambda *a, **k: (_ for _ in ()).throw(refused(self.BUSY, 503))
        with mock.patch.object(mcp_route, "BUSY_SECONDS", 0.3):
            self.assertEqual(self.call("find_instances", name="Part")["source"], "studio")

    def test_a_saved_copy_older_than_an_edit_says_so(self):
        # A busy observer gives way right after an edit. The old value must not look like a lost edit.
        self.game.live.side_effect = refused("Observer queue or operation timed out.", 504)
        self.running.return_value = False
        self.keep("main-last.rbxl", age=60)
        self.query.side_effect = lambda request: {**PART, "properties": {"Anchored": False}}
        key = str(self.game.root), "main"
        for edited, told in ((time.time(), True), (time.time() - 600, False)):
            with self.subTest(told=told), mock.patch.dict(mcp.LIVE_EDITS, {key: edited}):
                answer = self.call("get_instance", path="Workspace.Part")
                self.assertEqual((answer["source"], "An edit from here is newer" in answer["note"]), ("last_export", told))

    def test_a_read_that_the_observer_did_not_finish_gives_way(self):
        self.game.live.side_effect = refused("Observer queue or operation timed out.", 504)
        self.assertEqual(self.call("find_instances", name="Part")["source"], "studio")
        self.assertEqual(self.game.live.call_count, 1)

    def test_only_an_edit_that_the_observer_refused_to_start_goes_again(self):
        part = {"path": "Workspace.Part", "properties": {"Anchored": True}}
        for text in ("Sync bridge refreshing. No operation started.",
                     "This Team Create observer is read-only or the bridge has not confirmed a writable session"):
            with self.subTest(text=text):
                self.game.live = mock.Mock(side_effect=[refused(text), refused(text), {"path": "Workspace.Part"}])
                self.assertEqual(self.call("set_properties", **part)["source"], "observer")
                self.game.live = mock.Mock(side_effect=refused(text))
                with mock.patch.object(mcp_route, "BUSY_SECONDS", 0.3), self.assertRaisesRegex(mcp.ToolError, text):
                    self.call("set_properties", **part)
        for error in (refused(self.BUSY, 503), refused("Anchored: expected a boolean")):
            with self.subTest(error=str(error)), self.assertRaises(mcp.ToolError):
                self.game.live = mock.Mock(side_effect=error)
                self.call("set_properties", **part)
            self.game.live.assert_called_once()
        self.assertEqual(self.game.window.sent, [])

    def test_an_edit_that_the_observer_did_not_finish_is_unknown(self):
        self.game.live.side_effect = refused("Observer queue or operation timed out. Delivery unknown.", 504)
        with self.assertRaises(mcp.ToolError) as raised:
            self.call("set_properties", path="Workspace.Part", properties={"Anchored": True})
        self.assertEqual(raised.exception.details["code"], "delivery_unknown")
        self.assertIn((str(self.game.root), "main"), mcp.LIVE_EDITS)


class SavedFileShapeTests(unittest.TestCase):
    def query(self, answer, operation, **fields):
        with mock.patch.object(rbxl, "rbxl_query", side_effect=answer) as asked:
            return mcp_route.query_saved(Path("place.rbxl"), operation, fields), asked

    def test_a_flat_tree_nests_and_a_class_keeps_the_way_to_its_matches(self):
        def node(path, kind, depth):
            return {"name": path.split(".")[-1], "class": kind, "path": path, "children": 0, "depth": depth}
        nodes = [node("Workspace.Map", "Model", 1), node("Workspace.Map.Door", "MeshPart", 2),
                 node("Workspace.Map.Note", "StringValue", 2), node("Workspace.Empty", "Folder", 1)]
        reply = {"path": "Workspace", "class": "Workspace", "nodes": nodes, "truncated": False}
        result, _ = self.query([dict(reply)], "tree", path="game.Workspace", depth=2)
        self.assertEqual([item["name"] for item in result["items"]], ["Map", "Empty"])
        self.assertEqual([item["name"] for item in result["items"][0]["items"]], ["Door", "Note"])
        self.assertNotIn("items", result["items"][1])
        result, asked = self.query([dict(reply)], "tree", path="Workspace", depth=2, **{"class": "BasePart"})
        self.assertEqual([item["name"] for item in result["items"]], ["Map"])
        self.assertEqual([item["name"] for item in result["items"][0]["items"]], ["Door"])
        self.assertEqual(asked.call_args.args[0]["path"], "Workspace")

    def test_a_base_class_asks_for_each_class_under_it(self):
        def answer(query):
            found = [{"name": "S", "class": query["class"], "path": "S"}] if query["class"] == "LocalScript" else []
            return {"matches": found, "total": len(found), "truncated": False}
        result, asked = self.query(answer, "find", **{"class": "LuaSourceContainer"})
        self.assertEqual([item["class"] for item in result["results"]], ["LocalScript"])
        self.assertEqual(asked.call_count, 3)
        self.assertNotIn("note", result)
        result, _ = self.query(answer, "find", **{"class": "Instance"})
        self.assertEqual(result["note"], mcp_route.CLASS_NOTE)

    def test_a_path_the_file_cannot_tell_apart_is_refused(self):
        self.assertEqual(mcp_route.saved_path(["Workspace", "Door~1"]), "Workspace.Door")
        self.assertEqual(mcp_route.saved_path("game"), "")
        self.assertEqual(mcp_route.saved_path("gameplay.Door"), "gameplay.Door")
        with self.assertRaisesRegex(mcp_route.Answered, "same-named siblings"):
            mcp_route.saved_path("Workspace.Door~2.Knob")


class WriteRouteTests(RouteCase):
    EDIT = {"path": "Workspace.Part", "properties": {"Anchored": True, "Attributes": {"Old": None, "New": 1}}}

    def recorded(self, game=None):
        return (str((game or self.game).root), "main") in mcp.LIVE_EDITS

    def test_the_open_studio_gets_the_edit_when_no_observer_has_the_place(self):
        seen = []
        self.game.window.answer = lambda request: seen.append(request) or {
            "ok": True, "result": {"path": "Workspace.Part", "changed": ["Anchored"], "unverified_properties": [],
                                   "undo_step": True}}
        answer = self.call("set_properties", **self.EDIT)
        self.assertEqual((answer["source"], answer["ok"], answer["server_confirmed"]), ("studio", True, False))
        self.assertIs(answer["delivery"]["retry_safe"], False)
        self.assertIn("not saved yet", answer["note"])
        self.assertEqual((seen[0]["writes"], seen[0]["properties"], seen[0]["cleared_attributes"]),
                         (True, {"Anchored": True, "Attributes": {"New": 1}}, ["Old"]))
        self.assertTrue(self.recorded())

    def test_studio_takes_only_an_edit_that_expects_it(self):
        plugin = edit_owner.View("ready", edit_owner.PLUGIN, ("plugin-a", 1))
        self.owner.return_value = plugin
        self.game.window.answer = lambda request: {"ok": True, "result": {
            "path": "Workspace.Part", "changed": ["Anchored"], "unverified_properties": [], "undo_step": True}}
        for wanted in ("observer", "observer-" + plugin.session[-12:], "studio-" + "0" * 12):
            with self.subTest(wanted=wanted), self.assertRaisesRegex(mcp.ToolError, r"\[editor_differs\].*Nothing was sent"):
                self.call("set_properties", expect=wanted, **self.EDIT)
        self.assertEqual(self.game.window.sent, [])
        for wanted in ("studio", plugin.session):
            self.assertEqual(self.call("set_properties", expect=wanted, **self.EDIT)["source"], "studio")
        self.owner.return_value = CLOSED  # a window without the plugin has no session to name
        self.assertEqual(self.call("set_properties", expect="studio", **self.EDIT)["source"], "studio")
        with self.assertRaisesRegex(mcp.ToolError, "without a synced session"):
            self.call("set_properties", expect=plugin.session, **self.EDIT)

    def test_an_editor_that_changes_while_the_edit_waits_its_turn_gets_nothing(self):
        self.owner.side_effect = [CLOSED, edit_owner.View("ready", edit_owner.OBSERVER, ("tc2a1234-s1", 1))]
        with self.assertRaisesRegex(mcp.ToolError, r"\[edit_owner_changed\].*Nothing was sent"):
            self.call("set_properties", **self.EDIT)
        self.assertEqual((self.game.window.sent, self.game.live.call_count), ([], 1))
        self.assertTrue(mcp_route.studio_turn(self.game).acquire(blocking=False))

    def test_a_property_that_reads_back_differently_is_not_reported_as_done(self):
        self.game.window.answer = lambda request: {"ok": True, "result": {
            "path": "Workspace.Part", "changed": [], "unverified_properties": ["Size"], "undo_step": True}}
        answer = self.call("set_properties", path="Workspace.Part", properties={"Size": [1, 2, 3]})
        self.assertIs(answer["ok"], False)
        self.assertEqual(answer["unverified_properties"], ["Size"])

    def test_an_edit_without_an_answer_is_unknown_and_is_never_repeated(self):
        for lost in (OSError("pipe closed"), "StudioWorkflow:{\"ok\":tr", "something else"):
            with self.subTest(lost=lost):
                self.setUp()
                self.game.window.answer = lambda request: lost
                response = mcp.handle(self.game, {"method": "tools/call", "params": {
                    "name": "set_properties", "arguments": self.EDIT}})
                self.assertIs(response["isError"], True)
                self.assertIn("may have been made", response["content"][0]["text"])
                self.assertEqual((response["_meta"]["code"], response["_meta"]["retry_safe"]), ("delivery_unknown", False))
                self.assertEqual(len(self.game.window.sent), 1)
                self.assertEqual(self.game.live.call_count, 1)
                self.assertTrue(self.recorded())
                self.saved.assert_not_called()

    def test_an_observer_edit_without_an_answer_does_not_go_to_studio(self):
        silent = mcp.ToolError("observer API unreachable")
        silent.__cause__ = ConnectionResetError()
        self.game.live.side_effect = silent
        with self.assertRaises(mcp.ToolError) as raised:
            self.call("set_properties", **self.EDIT)
        self.assertEqual(raised.exception.details["code"], "delivery_unknown")
        self.game.live.assert_called_once()
        self.assertEqual(self.game.window.sent, [])
        self.assertTrue(self.recorded())

    def test_a_refusal_says_that_nothing_changed(self):
        self.game.window.answer = lambda request: {"ok": False, "error": "Size: expected [x, y, z]", "restored": True}
        with self.assertRaisesRegex(mcp.ToolError, "Size: expected.*Nothing was changed"):
            self.call("set_properties", **self.EDIT)
        self.assertFalse(self.recorded())

    def test_an_edit_that_could_not_be_taken_back_never_says_that_nothing_changed(self):
        for reply in ({"ok": False, "error": "Color: locked", "restored": False}, {"ok": False, "error": "Color: locked"}):
            with self.subTest(reply=reply):
                self.game.window.answer = lambda request: reply
                with self.assertRaises(mcp.ToolError) as raised:
                    self.call("set_properties", **self.EDIT)
                self.assertEqual(raised.exception.details["code"], "delivery_unknown")
                self.assertIn("Color: locked", str(raised.exception))
                self.assertNotIn("Nothing was changed", str(raised.exception))
        self.assertTrue(self.recorded())

    def test_nothing_leaves_without_an_editor_or_while_one_is_changing(self):
        cases = ((CLOSED, False, "No editor has this place open"),
                 (edit_owner.View("play", edit_owner.PLUGIN), True, "Studio is in Play"),
                 (edit_owner.View("recovering", why="observer_lock_held"), True, "still holds the lock"),
                 (edit_owner.View("unverified"), True, "state cannot be read"),
                 (edit_owner.View("ready", edit_owner.OBSERVER), True, "owner of this place changed"))
        for view, running, text in cases:
            with self.subTest(view=view):
                self.owner.return_value, self.running.return_value = view, running
                with self.assertRaisesRegex(mcp.ToolError, f"{text}.*Nothing was sent"):
                    self.call("set_properties", **self.EDIT)
        self.assertEqual(self.game.window.sent, [])
        self.assertFalse(self.recorded())

    def test_no_edit_reaches_a_window_that_is_closing(self):
        luau = {"tool": "execute_luau", "arguments": {"studio_id": "window", "code": "return 1"}}
        with studio_lifecycle.operation(self.game, "main", "close"):
            for tool, arguments in (("set_properties", self.EDIT), ("studio_call", luau),
                                    ("live_luau", {"code": "return 1", "confirm": True})):
                with self.subTest(tool=tool), self.assertRaisesRegex(mcp.ToolError, "is closing.*Nothing was sent") as refused:
                    self.call(tool, **arguments)
                self.assertEqual(refused.exception.details["code"], "studio_busy")
            self.assertEqual(self.game.window.sent, [])
            self.assertFalse(self.recorded())
            self.assertEqual(self.call("explorer")["source"], "studio")
        with studio_lifecycle.operation(self.game, "main", "open"):
            self.call("studio_call", **luau)

    def test_no_edit_leaves_during_a_play_that_only_studio_knows_about(self):
        self.game.window.playing = True
        edits = (("set_properties", self.EDIT), ("create_instance", {"parent": "Workspace", "class": "Part"}),
                 ("delete_instance", {"path": "Workspace.Part", "confirm": True}),
                 ("live_luau", {"code": "return 1", "confirm": True}))
        for view in (CLOSED, edit_owner.View("offline"), edit_owner.View("ready", edit_owner.PLUGIN)):
            self.owner.return_value = view
            for tool, arguments in edits:
                with self.subTest(view=view.state, tool=tool), \
                        self.assertRaisesRegex(mcp.ToolError, "Studio is in Play.*Nothing was sent"):
                    self.call(tool, **arguments)
        self.assertEqual(self.game.window.sent, [])
        self.assertFalse(self.recorded())
        self.assertEqual(self.call("explorer")["source"], "studio")  # reading does not disturb the test

    def test_studio_that_closed_before_the_edit_left_is_not_an_unknown_result(self):
        self.game.window.rows = []
        with mock.patch.object(mcp, "studio_sessions", return_value={}), \
                self.assertRaisesRegex(mcp.ToolError, "Nothing was sent"):
            self.call("set_properties", **self.EDIT)
        self.assertFalse(self.recorded())

    def test_code_runs_once_in_studio_and_a_scratch_run_needs_the_observer(self):
        self.game.window.answer = lambda request: "42"
        with self.assertRaisesRegex(mcp.ToolError, "confirm"):
            self.call("live_luau", code="return 42")
        with self.assertRaisesRegex(mcp.ToolError, "scratch copy.*Nothing was sent"):
            self.call("live_luau", code="return 42", read_only=True)
        self.assertEqual(self.game.window.sent, [])
        answer = self.call("live_luau", code="return 42", confirm=True)
        self.assertEqual((answer["source"], answer["result"]), ("studio", 42))
        code, = [sent["code"] for sent in self.game.window.sent]
        self.assertRegex(code, r"^if game\.PlaceId ~= 7 then return [^\n]* end return 42$")

    def test_code_never_runs_in_a_window_that_opened_another_place(self):
        self.game.window.answer = lambda code: code.split('"')[1]  # what the guard returns there
        with self.assertRaisesRegex(mcp.ToolError, "another place open now.*Nothing was changed"):
            self.call("live_luau", code="workspace:ClearAllChildren()", confirm=True)
        self.assertEqual(len(self.game.window.sent), 1)
        self.assertFalse(self.recorded())

    def test_a_delete_needs_confirmation_wherever_it_goes(self):
        with self.assertRaisesRegex(mcp.ToolError, "confirm"):
            self.call("delete_instance", path="Workspace.Part")
        self.game.window.answer = lambda request: {"ok": True, "result": {"deleted": request["path"], "undo_step": True}}
        self.assertEqual(self.call("delete_instance", path="Workspace.Part", confirm=True)["deleted"], "Workspace.Part")


class StudioScriptTests(unittest.TestCase):
    def test_any_text_stays_inside_the_request(self):
        fields = {"path": "Workspace.\"]] \\ é\n\u2028", "properties": {"Name": "a\\\"b\nc"}}
        first = mcp_route.studio_code("set", fields, 7).split("\n", 1)[0]
        request = json.loads(json.loads(first.removeprefix("local REQUEST = ")))
        self.assertEqual((request["path"], request["properties"]), (fields["path"], fields["properties"]))

    def test_the_answer_is_found_however_studio_wraps_it(self):
        text = mcp_route.MARK + json.dumps({"ok": True, "result": {"path": "game"}})
        for reply in (text, {"text": text}, {"text": json.dumps(text)}, {"result": f"> {text}\n"}):
            with self.subTest(reply=reply):
                self.assertEqual(mcp_route.studio_answer(reply), {"path": "game"})
        for reply in ({}, {"text": text[:-3]}, {"text": "nil"}, None):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                mcp_route.studio_answer(reply)


if __name__ == "__main__":
    unittest.main()
