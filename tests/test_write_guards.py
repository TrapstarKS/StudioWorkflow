"""What keeps a call from writing in the wrong place."""

from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import bridge_recovery, detached, mcp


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


if __name__ == "__main__":
    unittest.main()
