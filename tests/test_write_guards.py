"""What keeps a call from writing in the wrong place."""

import io
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError

from studioworkflow import bridge_recovery, detached, mcp, opencloud


class TargetTests(unittest.TestCase):
    def test_no_path_never_means_the_place_itself(self):
        game, wave = mock.Mock(spec=mcp.Game), {"Attributes": {"Wave": 5}}
        cases = (("set_properties", "has no field paths", dict(paths=["Workspace.A", "Workspace.B"], properties=wave)),
                 ("set_properties", "path must name one instance", dict(properties=wave)),
                 ("set_properties", "path must name one instance", dict(path=" ", properties=wave)),
                 ("set_properties", "path must name one instance", dict(path=[], properties=wave)),
                 ("delete_instance", "path must name one instance", dict(confirm=True)),
                 ("create_instance", "parent must name one instance", {"class": "Folder"}))
        for tool, said, arguments in cases:
            with self.subTest(tool=tool, arguments=arguments), mock.patch.object(mcp.mcp_route, "write") as write, \
                    self.assertRaisesRegex(mcp.ToolError, said):
                mcp.call_tool(game, tool, arguments)
            write.assert_not_called()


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


if __name__ == "__main__":
    unittest.main()
