"""What keeps a call from writing in the wrong place, twice, or without saying so."""

import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError

from studioworkflow import bridge_recovery, detached, finish, mcp, mcp_batch, opencloud, studio_reply
import test_finish
import test_mcp_batch
import test_new_scripts


EXPIRED = 400, {"error": "Expired request or changed Team Create session; no operation started"}


class SessionTests(test_new_scripts.NewScriptCase):
    """The observer leaves and joins again as another session in the middle of a call."""

    def setUp(self):
        super().setUp()
        self.log = []

    def rejoin(self):
        self.post("/disconnect")
        self.join("tc2a1234-s2")

    def create(self, **arguments):
        return mcp.call_tool(self.game, "create_instance", {"parent": ["ReplicatedStorage"], "class": "Folder", **arguments})

    def test_the_rest_of_a_list_does_not_go_to_a_new_session(self):
        real = mcp_batch.kept

        def kept(*arguments):
            answer = real(*arguments)
            if len(self.log) == 1:
                self.rejoin()
            return answer
        self.place.fault = lambda asked: self.log.append((self.session, asked["name"])) or None
        with mock.patch.object(mcp_batch, "kept", kept):
            answer = self.create(edits=[{"name": "A"}, {"name": "B"}, {"name": "C"}])
        self.assertEqual(self.log, [("tc2a1234-s1", "A")])
        self.assertEqual(test_mcp_batch.statuses(answer), ["sent", "not_sent", "not_sent"])
        self.assertIn("session changed", answer["stopped"])
        # The new session has no step of A, and an undo there would take back somebody else's edit.
        self.assertIn("undo does not reach them", answer["note"])
        self.assertNotIn("undo", answer)
        self.place.requests.clear()
        self.place.fault = None
        self.place.history = lambda asked: {"undo": "set Workspace.OtherAgent", "redo": None}
        with self.assertRaisesRegex(mcp.ToolError, "which this connection did not make.*Nothing was sent"):
            mcp.call_tool(self.game, "undo", {})
        self.assertEqual([asked["op"] for asked in self.place.requests], ["history"])

    def test_one_edit_is_not_asked_again_in_a_new_session(self):
        def fault(asked):
            self.log.append((self.session, asked["name"]))
            if len(self.log) == 1:
                self.rejoin()
                return EXPIRED
        self.place.fault = fault
        with self.assertRaisesRegex(mcp.ToolError, "session changed.*Nothing was sent"):
            self.create(name="D")
        self.assertEqual(self.log, [("tc2a1234-s1", "D")])


class TargetTests(test_mcp_batch.ObserverCase):
    def refused(self, tool, said, **arguments):
        with self.assertRaisesRegex(mcp.ToolError, said):
            self.call(tool, **arguments)
        self.assertEqual(self.asked, [])

    def test_no_path_never_means_the_place_itself(self):
        wave = {"Attributes": {"Wave": 5}}
        self.refused("set_properties", "has no field paths", paths=["Workspace.A", "Workspace.B"], properties=wave)
        self.refused("set_properties", "path must name one instance", properties=wave)
        self.refused("set_properties", "path must name one instance", path=" ", properties=wave)
        self.refused("set_properties", "path must name one instance", path=[], properties=wave)
        self.refused("delete_instance", "path must name one instance", confirm=True)
        self.refused("create_instance", "parent must name one instance", **{"class": "Folder"})

    def test_a_reference_to_what_the_call_creates_is_refused(self):
        door = {"parent": "Workspace", "class": "Model", "name": "Door"}
        weld = {"parent": "Workspace.Door", "class": "WeldConstraint", "properties": {"Part0": "Workspace.Door.Hinge"}}
        self.refused("create_instance", r"edits\[1\].properties.Part0 names what edits\[0\] creates", edits=[door, weld])
        for path in (["Workspace", "Door", "Hinge"], "Workspace.Door~2.Hinge"):
            self.refused("create_instance", r"edits\[1\].properties.Part0 names", edits=[door, {**weld, "properties": {"Part0": path}}])
        self.call("create_instance", edits=[door, {**weld, "properties": {"Part0": "Workspace.Doors.Hinge"}}])
        self.assertEqual(len(self.asked), 2)

    def test_lists_take_the_same_paths_as_one_instance(self):
        self.game.live.side_effect = lambda place, operation, **fields: self.asked.append(fields) or test_mcp_batch.sent("x")
        self.call("set_properties", edits=[{"path": "game/Workspace/Map/Door", "properties": {"Name": "x"}}])
        self.call("delete_instance", paths=["Workspace/Map/Door"], confirm=True)
        self.assertEqual(len(self.asked), 2)
        for asked in self.asked:
            self.assertEqual(mcp_batch.steps(asked["path"]), mcp_batch.steps("Workspace.Map.Door"))


class ExitCodeTests(unittest.TestCase):
    """The observer that the recovery started below init, whose exit code only its record has."""

    def test_the_record_of_that_exact_process_tells_the_code(self):
        record = dict(pid=42, started=100.0, exit_code=5)
        joining = SimpleNamespace(child=SimpleNamespace(pid=42, returncode=detached.UNKNOWN), started=99.0)
        ws = SimpleNamespace(state=None, config={"places": {"main": {"place_id": 1}}})
        recovery = SimpleNamespace(workspace=ws)
        for change, code in (({}, 5), ({"pid": 43}, "unknown"), ({"started": 98.0}, "unknown"), ({"exit_code": None}, "unknown")):
            with self.subTest(change=change), \
                    mock.patch.object(bridge_recovery, "_observer_record", return_value=(0, 0, {**record, **change})):
                self.assertEqual(bridge_recovery.Recovery._exit_code(recovery, "main", joining), code)
        with mock.patch.object(bridge_recovery, "_observer_record", return_value=None):
            self.assertEqual(bridge_recovery.Recovery._exit_code(recovery, "main", joining), "unknown")
        joining.child.returncode = 4
        self.assertEqual(bridge_recovery.Recovery._exit_code(recovery, "main", joining), 4)


class LiveDataTests(unittest.TestCase):
    def test_a_wrong_field_name_changes_no_data(self):
        game = mock.Mock(spec=mcp.Game)
        for action, field in (("increment", {"value_by": 500}), ("set", {"data": {"Coins": 1}})):
            with self.subTest(action=action), self.assertRaisesRegex(mcp.ToolError, "has no field"):
                mcp.call_tool(game, "datastore", {"action": action, "store": "Coins", "key": "P1", "confirm": True, **field})
        with self.assertRaisesRegex(mcp.ToolError, "set needs value"):
            mcp.tool_datastore(game, {"action": "set", "store": "Coins", "key": "P1", "confirm": True})
        game.cloud.assert_not_called()

    def test_a_field_that_would_be_ignored_stops_what_asks_for_no_confirmation(self):
        for name, arguments in (
                ("luau", {"action": "cloud", "script": "return 1", "read_only": True}),
                ("cloud_luau", {"script": "return 1", "read_only": True}),
                ("game_passes", {"action": "update", "id": "5", "displayName": "VIP"}),
                ("developer_products", {"action": "create", "name": "Gems", "price": 5, "displayName": "Gems"}),
                ("pause_sync", {"place": "main", "pause": False}), ("pause_sync", {"places": "main"}),
                ("hold", {"path": "A.luau", "action": "rebase", "side": "studio"}), ("checkpoint", {"alias": "main"}),
                ("connect", {"readonly": True}), ("disconnect", {"alias": "main"}), ("setup", {"place_id": 1, "root": "x"})):
            game = mock.Mock(spec=mcp.Game)
            with self.subTest(name=name, arguments=arguments):
                with self.assertRaisesRegex(mcp.ToolError, "has no field .* Nothing was run"):
                    mcp.call_tool(game, *mcp.mcp_tools.resolve(name, arguments))
                self.assertEqual(game.mock_calls, [])

    def test_a_cloud_script_that_started_is_named_when_its_result_cannot_be_read(self):
        cloud = opencloud.OpenCloud.__new__(opencloud.OpenCloud)
        started = {"path": "tasks/7", "state": "QUEUED"}
        lost = opencloud.CloudError("Open Cloud returned 503.", retryable=True)
        for wait in (90, "5", None):
            with self.subTest(wait=wait), mock.patch.object(cloud, "call", side_effect=[started, lost]) as call, \
                    mock.patch.object(opencloud.time, "sleep"):
                answer = cloud.run_luau(1, 2, "return 1", wait_seconds=wait)
                self.assertEqual((answer["task"], answer["state"]), ("tasks/7", "UNKNOWN"))
                self.assertIn("Do not run it again", answer["note"])
                self.assertEqual([one.args[0] for one in call.call_args_list], ["POST", "GET"])

    def test_a_live_write_without_a_confirmation_is_shown_and_not_sent(self):
        for name, arguments, shown in (
                ("cloud_luau", {"script": "return 7"}, '"script":"return 7"'),
                ("luau", {"action": "cloud", "script": "return 7"}, '"script":"return 7"'),
                ("game_passes", {"action": "update", "id": "5", "price": 999}, '{"id":"5","price":999}'),
                ("game_passes", {"action": "create", "name": "VIP", "image": "a.png"}, '{"name":"VIP","image":"a.png"}'),
                ("cloud", {"action": "game_passes.update", "id": "5", "isForSale": False}, '{"id":"5","isForSale":false}'),
                ("developer_products", {"action": "update", "id": "7", "price": 0}, '{"id":"7","price":0}'),
                ("developer_products", {"action": "create", "name": "Gems"}, '{"name":"Gems"}'),
                ("badges", {"action": "update", "id": "3", "enabled": False}, '{"id":"3","enabled":false}'),
                ("badges", {"action": "create", "name": "First", "expected_cost": 100}, '"expected_cost":100'),
                ("datastore", {"action": "delete", "store": "S", "key": "k"}, '{"store":"S","key":"k"}'),
                ("bans", {"action": "ban", "user_id": "9"}, '"user_id":"9"'),
                ("publish_message", {"topic": "Event", "message": "x"}, '"topic":"Event"'),
                ("experience", {"action": "update_place", "displayName": "New"}, '{"displayName":"New"}')):
            for given in ({}, {"confirm": False}):
                game = mock.Mock(spec=mcp.Game, **{"place_id.return_value": 2})
                with self.subTest(name=name, arguments=arguments, given=given):
                    with self.assertRaisesRegex(mcp.ToolError, "Nothing was sent.*confirm: true") as refused:
                        mcp.call_tool(game, *mcp.mcp_tools.resolve(name, {**arguments, **given}))
                    self.assertIn(shown, str(refused.exception))
                    self.assertEqual(refused.exception.details["code"], "confirmation_required")
                    game.cloud.assert_not_called()
            mcp.call_tool(game, *mcp.mcp_tools.resolve(name, {**arguments, "confirm": True}))
            game.cloud.assert_called_once()
        for name, arguments in (("cloud_luau", {"task": "tasks/7"}), ("game_passes", {}), ("bans", {}),
                                ("developer_products", {"action": "get", "id": "7"}),
                                ("datastore", {"action": "get", "store": "S", "key": "k"})):
            game = mock.Mock(spec=mcp.Game)
            with self.subTest(name=name, arguments=arguments):
                mcp.call_tool(game, name, arguments)
                game.cloud.assert_called_once()

    def test_a_badge_is_created_as_asked_or_not_at_all(self):
        cloud, sent = object.__new__(opencloud.OpenCloud), []
        game = mock.Mock(spec=mcp.Game, **{"cloud.return_value": cloud, "universe.return_value": 1})
        with mock.patch.object(cloud, "call", side_effect=lambda *_, form, **__: sent.append(form) or {}):
            for name in ({}, {"name": None}, {"name": " "}, {"name": 5}):
                with self.subTest(name=name), self.assertRaisesRegex(mcp.ToolError, "needs name. Nothing was created"):
                    mcp.call_tool(game, "badges", {"action": "create", "confirm": True, **name})
            with self.assertRaisesRegex(opencloud.CloudError, "expected_cost must be a whole number"):
                mcp.call_tool(game, "badges", {"action": "create", "confirm": True, "name": "B", "expected_cost": 99.5})
            self.assertEqual(sent, [])
            for given, expected in (({}, ("", True, 0)),
                                    ({"description": None, "enabled": True, "expected_cost": None}, ("", True, 0)),
                                    ({"description": "d", "enabled": False, "expected_cost": 100}, ("d", False, 100))):
                mcp.call_tool(game, "badges", {"action": "create", "confirm": True, "name": "B", **given})
                form = sent.pop()
                self.assertEqual((form["name"], form["description"], form["isActive"], form["expectedCost"]), ("B", *expected))
        self.assertNotIn(b"None", opencloud._multipart({"name": "B", "description": None}, {})[0])

    def test_a_grace_period_that_cannot_be_given_restarts_nothing(self):
        game = mock.Mock(spec=mcp.Game, **{"place.return_value": "main"})
        restart = {"action": "restart_servers", "confirm": True}
        for minutes in (0.5, 0.9, "0.5", -3, 61):
            with self.subTest(minutes=minutes), self.assertRaisesRegex(mcp.ToolError, "whole number.*Nothing was restarted"):
                mcp.call_tool(game, "experience", {**restart, "bleed_minutes": minutes})
        game.cli.assert_not_called()
        for minutes, sent in ((5, ("--bleed-minutes", 5)), ("5.0", ("--bleed-minutes", 5)), (None, ())):
            mcp.call_tool(game, "experience", {**restart, "bleed_minutes": minutes})
            self.assertEqual(game.cli.call_args.args, ("servers-restart", "--place", "main", *sent, "--confirm"))

    def test_cloud_code_runs_on_the_version_asked_for(self):
        cloud = object.__new__(opencloud.OpenCloud)
        with mock.patch.object(cloud, "call", return_value={"path": "tasks/7", "state": "COMPLETE"}) as call:
            with self.assertRaisesRegex(opencloud.CloudError, "version must be a whole number"):
                cloud.run_luau(1, 2, "return 1", version=12.7)
            call.assert_not_called()
            cloud.run_luau(1, 2, "return 1", version="12")
        self.assertIn("/versions/12/", call.call_args_list[0].args[1])

    def test_a_blank_place_does_not_pause_every_place(self):
        game = mock.Mock(spec=mcp.Game, config={"places": {"lobby": {}, "arena": {}}})
        game.place.side_effect = lambda name: mcp.Game.place(game, name)
        with self.assertRaisesRegex(mcp.ToolError, "Choose a place"):
            mcp.call_tool(game, "pause_sync", {"place": ""})
        game.cli.assert_not_called()
        mcp.call_tool(game, "pause_sync", {})
        game.cli.assert_called_once_with("pause-outbound")

    def test_nor_does_a_blank_alias_in_a_catalog(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        catalog = mcp.Catalog(root)
        projects = {name: {"root": str(root)} for name in ("one", "two")}
        self.enterContext(mock.patch.object(mcp, "read_config", return_value={"places": {"lobby": {}, "arena": {}}}))
        cli = self.enterContext(mock.patch.object(mcp.Game, "cli", return_value={}))
        for listed in (["one"], ["one", "two"]):
            catalog.projects.read = lambda: {name: projects[name] for name in listed}
            for place in ("", " ", "one/", "one/ ", "/", 5):
                for paused in (True, False):
                    with self.subTest(place=place, paused=paused, projects=len(listed)), self.assertRaises(mcp.ToolError):
                        mcp.call_tool(catalog, "pause_sync", {"place": place, "paused": paused})
            cli.assert_not_called()
        for place, sent in (("one/arena", ["--place", "arena"]), ("one", [])):  # the project alone names all its places
            mcp.call_tool(catalog, "pause_sync", {"place": place, "paused": False})
            cli.assert_called_with("unpause-outbound", *sent)

    def test_confirm_true_is_no_reason_to_refuse(self):
        game = mock.Mock(spec=mcp.Game)
        mcp.call_tool(game, "cloud_luau", {"script": "return 1", "confirm": True})
        game.cloud.return_value.run_luau.assert_called_once()

    def test_a_field_that_would_be_ignored_or_defaulted_changes_nothing(self):
        game = mock.Mock(spec=mcp.Game)
        entry = {"store": "Coins", "key": "P1", "confirm": True}
        for tool, said, arguments in (
                ("developer_products", "has no field", {"action": "create", "name": "Gems", "prices": 5}),
                ("game_passes", "has no field", {"action": "update", "id": "7", "price": 5, "forSale": False}),
                ("pause_sync", "has no field", {"pause": False}),
                ("cloud_luau", "has no field", {"script": "return 1", "place_version": 3}),
                ("datastore", "increment needs amount", {"action": "increment", "value": 500, **entry}),
                ("datastore", "increment needs amount", {"action": "increment", "amount": 0, **entry}),
                ("datastore", "increment needs amount", {"action": "increment", "amount": 2.9, **entry}),
                ("bans", "duration_seconds must be", {"action": "ban", "user_id": "5", "duration_seconds": 0, "confirm": True}),
                ("publish_message", "needs topic and message", {"topic": "Event", "confirm": True}),
                ("badges", "Nothing was changed", {"action": "update", "id": "5", "image": "icon.png"})):
            with self.subTest(tool=tool, arguments=arguments), self.assertRaisesRegex(mcp.ToolError, said):
                mcp.call_tool(game, tool, arguments)
        game.cloud.assert_not_called()
        game.cli.assert_not_called()

    def test_an_address_that_means_something_else_sends_nothing(self):
        cloud = object.__new__(opencloud.OpenCloud)
        with mock.patch.object(cloud, "call") as call:
            for key in (".", ".."):
                with self.assertRaisesRegex(opencloud.CloudError, "cannot be"):
                    cloud.datastore(1, "delete", "Coins", key)
            with self.assertRaisesRegex(opencloud.CloudError, "takes no id"):
                cloud.monetization("game-passes", 1, "create", "7", {"name": "VIP"})
        call.assert_not_called()

    def test_a_write_that_the_server_failed_is_sent_once(self):
        cloud = object.__new__(opencloud.OpenCloud)
        cloud.key = ""
        for method, sent in (("POST", 1), ("PATCH", 1), ("DELETE", 1), ("GET", 2)):
            with self.subTest(method=method), mock.patch.object(opencloud, "tls_context"), \
                    mock.patch.object(opencloud.time, "sleep"), \
                    mock.patch.object(opencloud, "urlopen", side_effect=lambda *_, **__: (_ for _ in ()).throw(
                        HTTPError("", 502, "", {}, io.BytesIO()))) as urlopen, \
                    self.assertRaises(opencloud.CloudError) as caught:
                cloud.call(method, "/entry")
            self.assertEqual(urlopen.call_count, sent)
            self.assertEqual("may have been made" in str(caught.exception), method != "GET")


class ReplyTests(unittest.TestCase):
    def test_a_call_that_timed_out_was_not_refused(self):
        for text in ("Request timed out", "Internal error: Studio connection closed before a response"):
            message, details = studio_reply.refusal("generate_mesh", text)
            self.assertIn("may have been done", message)
            self.assertEqual(details["code"], "delivery_unknown")
            self.assertEqual(studio_reply.refusal("search_game_tree", text)[1]["code"], "studio_no_answer")
        self.assertEqual(studio_reply.refusal("generate_mesh", "prompt is required")[1]["code"], "studio_refused")


class FinishTests(test_finish.FinishCase):
    def save(self, game, **arguments):
        return self.finish(game, save=True, confirm=True, **arguments)

    def test_the_save_waits_for_the_bridge_to_close_its_rows(self):
        game, seen = self.desk(), []

        def health():
            seen.append(len(seen))
            self.assertNotIn("studio-save", game.commands)
            return {"status": {"lobby": {"sync_pending": 1 if len(seen) < 3 else 0}}}
        with mock.patch.object(game, "bridge_health", health):
            self.assertEqual(self.save(game, paths=["A.luau"])["verdict"], "saved")
        self.assertEqual(len(seen), 3)

    def test_a_file_edited_during_the_save_is_not_called_checked(self):
        game = self.desk()
        real = game.cli

        def cli(command, *arguments):
            answer = real(command, *arguments)
            if command == "studio-save":
                self.write("A.luau", "return return\n")
            return answer
        with mock.patch.object(game, "cli", cli):
            answer = self.save(game, paths=["A.luau", "B.luau"])
        self.assertEqual((answer["ok"], answer["verdict"]), (False, "saved_newer_text"))
        self.assertIn("without save", answer["next"])

    def test_without_a_compiler_nothing_is_saved(self):
        game = self.desk(syntax=mcp.ToolError("luau_check is missing"))
        answer = self.save(game, paths=["A.luau"])
        self.assertEqual((answer["ok"], answer["save"]), (False, "not_asked"))
        self.assertNotIn("studio-save", game.commands)

    def test_a_lost_team_create_save_names_the_call_that_settles_it(self):
        for receipt in (dict(place="lobby", via="team-create", state="blocked", code=finish.EARLIER, ok=False),
                        dict(place="lobby", via="team-create", state="unconfirmed", code="save_unconfirmed", ok=False)):
            for holds in (True, False):
                with self.subTest(code=receipt["code"], holds=holds):
                    answer = self.save(self.desk(receipt=receipt, holds=holds), paths=["A.luau"])
                    self.assertIn("resolve_save", answer["next"])
                    self.assertIn("Do not save again", answer["next"])


if __name__ == "__main__":
    unittest.main()
