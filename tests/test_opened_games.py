"""A game whose bridge ran once on this computer is in the list of projects, without being registered."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import bridge, installation, projects, workspace_memory

from test_cli_ux import unused_port


class OpenedGameTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.memory = self.base / "user" / "workspaces.json"
        self.enterContext(mock.patch.dict(os.environ, {"STUDIOWORKFLOW_WORKSPACE_MEMORY": str(self.memory)}))
        self.enterContext(mock.patch.object(projects, "_login_roots", return_value=[]))

    def configure(self, root, place_id=5):
        return installation.configure(root, {"lobby": {"place_id": place_id}}, port=unused_port(), plugins_dir=self.base / "plugins")[0]

    def listed(self, catalog):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--root", str(catalog), "projects", "list"]), 0)
        return json.loads(out.getvalue())

    def test_a_game_that_ran_once_is_listed_with_the_command_that_adds_it(self):
        workspace = self.configure(self.base / "far" / "my game")
        catalog = self.base / "hub"
        with mock.patch("studioworkflow.supervisor.run", return_value=True):
            self.assertEqual(cli.main(["--root", str(workspace.root), "run"]), 0)
        listed = self.listed(catalog)
        self.assertEqual((listed["total"], listed["projects"]), (0, []))
        [game] = listed["unregistered"]
        self.assertEqual((game["root"], game["places"]), (str(workspace.root), ["lobby"]))
        self.assertIn(f"projects add {game['name']}", game["add"])
        self.assertFalse(catalog.exists())
        projects.Projects(catalog).add(game["name"], workspace.root)
        listed = self.listed(catalog)
        self.assertEqual(listed["total"], 1)
        self.assertNotIn("unregistered", listed)

    def test_the_memory_keeps_the_links_of_setup_and_is_written_once(self):
        workspace = self.configure(self.base / "game")
        workspace_memory.remember_workspace(self.base / "hub", workspace.root)
        workspace_memory.remember_game(workspace.root)
        self.assertEqual(json.loads(self.memory.read_text(encoding="utf-8")),
                         {str(self.base / "hub"): str(workspace.root), str(workspace.root): str(workspace.root)})
        with mock.patch.object(workspace_memory, "remember_workspace") as remember:
            workspace_memory.remember_game(workspace.root)
        remember.assert_not_called()

    def test_a_bridge_never_replaces_a_memory_it_cannot_read(self):
        self.memory.parent.mkdir()
        for text in ("", '{"C:/hub": "C:/ga', "[]"):
            self.memory.write_text(text, encoding="utf-8")
            workspace_memory.remember_game(self.base / "game")
            self.assertEqual(self.memory.read_text(encoding="utf-8"), text)
        workspace_memory.remember_workspace(self.base / "hub", self.base / "game")  # setup repairs it
        self.assertEqual(workspace_memory.workspace_memory(), {str(self.base / "hub"): str(self.base / "game")})

    def test_a_game_that_is_listed_gets_a_name_the_catalog_takes(self):
        catalog = projects.Projects(self.base / "hub")
        for place_id, name in enumerate(("game", "game-3"), 6):
            catalog.add(name, self.configure(self.base / name / "one", place_id).root)
        workspace_memory.remember_game(self.configure(self.base / "far" / "game").root)
        [game] = self.listed(catalog.root)["unregistered"]
        self.assertEqual(game["name"], "game-2")
        catalog.add(game["name"], game["root"])

    def test_a_bridge_starts_when_the_memory_cannot_be_written(self):
        for failure in (OSError("denied"), RuntimeError("no home folder")):
            with mock.patch.object(workspace_memory, "workspace_memory_file", side_effect=failure):
                workspace_memory.remember_game(self.base / "game")
        self.memory.parent.mkdir()
        with (self.memory.parent / ".workspaces.json.lock").open("a+b") as held:  # another process writes: no wait
            bridge.lock_file(held)
            workspace_memory.remember_game(self.base / "game")
        self.assertFalse(self.memory.exists())

    def test_a_game_in_the_temporary_folder_is_not_kept(self):
        with mock.patch.dict(os.environ), mock.patch.object(workspace_memory, "remember_workspace") as remember:
            del os.environ["STUDIOWORKFLOW_WORKSPACE_MEMORY"]
            workspace_memory.remember_game(self.base / "game")
        remember.assert_not_called()


if __name__ == "__main__":
    unittest.main()
