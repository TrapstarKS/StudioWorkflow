import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import instance_paths, mcp


class PathForms(unittest.TestCase):
    def test_a_script_file_path_becomes_the_names_it_stands_for(self):
        for given, expected in (
                ("ReplicatedStorage/Shared/Config", ["ReplicatedStorage", "Shared", "Config"]),
                ("ReplicatedStorage/Shared/Config.luau", ["ReplicatedStorage", "Shared", "Config"]),
                ("ServerScriptService/Main.server.luau", ["ServerScriptService", "Main"]),
                ("StarterPlayer/StarterPlayerScripts/Run.legacy.luau", ["StarterPlayer", "StarterPlayerScripts", "Run"]),
                ("ReplicatedStorage/Tiers %28new%29/v1%2E2.luau", ["ReplicatedStorage", "Tiers (new)", "v1.2"]),
                ("ReplicatedStorage/100%25/Door", ["ReplicatedStorage", "100%25", "Door"]),
                ("game/Workspace/v1.2/Door", ["Workspace", "v1.2", "Door"]),
                ("workspace/Map", ["Workspace", "Map"]),
                ("workspace.Map.Door", "Workspace.Map.Door"),
                ("workspace", "Workspace"),
                ('game:GetService("ReplicatedStorage").Shared', "ReplicatedStorage.Shared"),
                (" Workspace.Map", "Workspace.Map"), (" Workspace ", "Workspace"),
                ("Workspace.Map ", ["Workspace", "Map "]), ("Workspace/Map ", ["Workspace", "Map "]),
                ("ReplicatedStorage/Shared/Config.luau ", ["ReplicatedStorage", "Shared", "Config"])):
            with self.subTest(given=given):
                self.assertEqual(instance_paths.normal(given), expected)
        self.assertEqual(instance_paths.dotted("Workspace/v1.2/Door"), "Workspace.v1.2.Door")

    def test_a_path_that_can_exist_as_written_is_left_alone(self):
        for given in ("Workspace.Map.Door~2", "Rig.Torso.Meshes/chest.SurfaceAppearance", "Workspace.Map.a/b", "Meshes/chest",
                      "workspaces.Map", "game.Workspace", "", "Workspace//Map", ["Workspace", "a/b"], None):
            with self.subTest(given=given):
                self.assertEqual(instance_paths.normal(given), given)

    def test_close_names_come_first(self):
        names = ["Door", "DoorFrame", "Window", "doorf", "WindowSill"]
        self.assertEqual(instance_paths.near("DoorF", names)[:3], ["doorf", "Door", "DoorFrame"])
        self.assertEqual(instance_paths.near("Zebra", names), [])

    def test_a_hint_is_short_and_a_failed_look_gives_none(self):
        said = 'Workspace.Map has no child named "Door"'
        many = [f"Part{number}" for number in range(40)]
        text = instance_paths.explained(said, lambda parent: (many, False))
        self.assertIn("Workspace.Map has: Part0, Part1", text)
        self.assertTrue(text.endswith("and 28 more."))
        self.assertIn("has no children", instance_paths.explained(said, lambda parent: ([], False)))
        self.assertIsNone(instance_paths.explained(said, mock.Mock(side_effect=OSError)))
        self.assertIsNone(instance_paths.explained("Studio is in Play", mock.Mock(side_effect=AssertionError)))
        self.assertIn("Close names there: ServerStorage", instance_paths.explained(
            'game has no child named "ServerStorag"', mock.Mock(side_effect=AssertionError)))


class LiveTools(unittest.TestCase):
    def setUp(self):
        self.game = mock.Mock(root=Path("."))
        self.game.place.return_value = "lobby"
        self.enterContext(mock.patch.object(mcp, "LIVE_EDITS", {}))

    def test_every_live_tool_takes_a_file_path(self):
        self.game.live.return_value = {"ok": True}
        names = ["ReplicatedStorage", "Shared"]
        for tool, given, field in ((mcp.tool_explorer, "path", "path"), (mcp.tool_get_instance, "path", "path"),
                                   (mcp.tool_find_instances, "under", "under"), (mcp.tool_set_properties, "path", "path"),
                                   (mcp.tool_create_instance, "parent", "parent")):
            with self.subTest(tool=tool.__name__):
                tool(self.game, {given: "ReplicatedStorage/Shared"})
                self.assertEqual(self.game.live.call_args.kwargs[field], names)
        mcp.tool_set_properties(self.game, {"path": "Workspace.A", "properties": {"Parent": "ReplicatedStorage/Shared",
                                                                                "Name": "a/b"}})
        self.assertEqual(self.game.live.call_args.kwargs["properties"], {"Parent": names, "Name": "a/b"})

    def test_an_edit_does_not_take_a_script_file_for_its_instance(self):
        self.game.live.return_value = {"ok": True}
        file = "ReplicatedStorage/Shared/Config.luau"
        for tool, arguments in ((mcp.tool_delete_instance, {"path": file, "confirm": True}),
                                (mcp.tool_set_properties, {"path": file, "properties": {"Name": "New"}}),
                                (mcp.tool_set_properties, {"path": "Workspace.A", "properties": {"Parent": file}}),
                                (mcp.tool_create_instance, {"parent": file, "class": "Folder"})):
            with self.subTest(tool=tool.__name__), self.assertRaisesRegex(
                    mcp.ToolError, "names the instance: ReplicatedStorage.Shared.Config. A folder.*Nothing was sent"):
                tool(self.game, arguments)
        self.game.live.assert_not_called()
        mcp.tool_get_instance(self.game, {"path": file})
        self.assertEqual(self.game.live.call_args.kwargs["path"], ["ReplicatedStorage", "Shared", "Config"])

    def test_a_missing_name_is_answered_with_the_ones_that_are_there(self):
        def live(place, operation, **fields):
            asked.append(operation)
            if operation == "tree" and fields.get("depth") == 1 and fields.get("path") == "Workspace.Map":
                return {"items": [{"name": "Doors"}, {"name": "Lamp"}], "truncated": False}
            raise mcp.ToolError('Workspace.Map has no child named "Door"')

        for tool, arguments in ((mcp.tool_get_instance, {"path": "Workspace.Map.Door"}),
                                (mcp.tool_set_properties, {"path": "Workspace.Map.Door", "properties": {}}),
                                (mcp.tool_create_instance, {"parent": "Workspace.Map.Door", "class": "Part"})):
            asked = []
            self.game.live.side_effect = live
            with self.subTest(tool=tool.__name__), self.assertRaises(mcp.ToolError) as refused:
                tool(self.game, arguments)
            self.assertEqual(str(refused.exception),
                             'Workspace.Map has no child named "Door". Close names there: Doors.')
            self.assertEqual(len(asked), 2)  # an edit is never sent again: the second call only lists

    def test_a_saved_copy_is_explained_too(self):
        said = 'Saved copy: no instance named "Door" under Workspace.Map. Observer: not live. Studio: not running.'
        self.assertEqual(instance_paths.explained(said, lambda parent: ([f"{parent}!", "Doors"], False)),
                         said + " Close names there: Doors.")


class PlaceFiles(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "place-v12.rbxl"
        self.file.write_bytes(b"")
        self.game = SimpleNamespace(root=self.root, cli=mock.Mock())

    def query(self, **arguments):
        return mcp.tool_rbxl_query(self.game, {"file": "place-v12.rbxl", **arguments})

    def refusal(self, **arguments):
        with self.assertRaises(mcp.ToolError) as refused:
            self.query(**arguments)
        return str(refused.exception)

    def test_a_file_that_is_not_there_names_the_close_ones(self):
        (self.root / "notes.txt").write_text("")
        self.game.cli.side_effect = ValueError("cannot open the file: os error 2")
        self.assertIn("Close names in that folder: place-v12.rbxl.", self.refusal(file="place-v11.rbxl"))
        self.assertIn("Newest in that folder: place-v12.rbxl.", self.refusal(file="zzz.rbxm"))
        self.assertIn(f"{self.root} is the last one that exists", self.refusal(file="none/deeper/a.rbxl"))
        self.assertEqual(self.game.cli.call_count, 3)

    def test_a_missing_name_in_a_file_is_explained(self):
        self.game.cli.side_effect = [ValueError('no instance named "Unit" under ServerStorage'),
                                     {"nodes": [{"name": "Units"}, {"name": "Maps"}], "truncated": False}]
        self.assertEqual(self.refusal(action="tree", path="ServerStorage/Unit"),
                         'no instance named "Unit" under ServerStorage. Close names there: Units.')
        first, second = (call.args for call in self.game.cli.call_args_list)
        self.assertIn("--path=ServerStorage.Unit", first)
        self.assertIn("--path=ServerStorage", second)
        self.game.cli.side_effect = ValueError("cannot decode binary place or model")
        with self.assertRaisesRegex(ValueError, "cannot decode"):
            self.query(action="tree")

    def test_find_without_a_filter_says_what_to_call(self):
        self.assertIn("action=tree", self.refusal(action="find", under="Workspace"))
        self.game.cli.assert_not_called()

    def test_an_export_makes_its_folder_inside_the_game(self):
        self.query(action="export", path="Workspace", out="exports/new/a.rbxm")
        self.assertTrue((self.root / "exports/new").is_dir())
        outside = os.path.join(self.root.parent, "elsewhere-export", "a.rbxm")
        self.assertIn("inside the game folder", self.refusal(action="export", path="Workspace", out=outside))
        self.assertFalse(os.path.exists(os.path.dirname(outside)))


if __name__ == "__main__":
    unittest.main()
