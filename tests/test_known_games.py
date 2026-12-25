"""A folder that is no game: which games the computer knows, and the command that links one of them."""

import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import config, installation, mcp, projects


class KnownGamesTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.hub, self.logins = self.base / "hub", self.base / "logins"
        self.hub.mkdir(), self.logins.mkdir()
        self.count = 0
        kind = {"win32": "vbs", "darwin": "plist"}.get(sys.platform, "service")
        self.enterContext(mock.patch.object(installation, "_startup_path", side_effect=lambda workspace: (
            self.logins / f"StudioWorkflow-{workspace.config['installation_id']}.{kind}")))
        self.memory = self.base / "memory.json"
        self.enterContext(mock.patch.dict(os.environ, {"STUDIOWORKFLOW_WORKSPACE_MEMORY": str(self.memory)}))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))

    def add(self, folder, alias="main"):
        self.count += 1
        folder.mkdir(parents=True)
        value = {"version": 1, "port": 32000 + self.count, "installation_id": f"{self.count:016x}", "auto_sync": True,
                 "minimum_observer_protocol": 3, "places": {alias: {"place_id": self.count}}}
        (folder / config.CONFIG_NAME).write_text(json.dumps(value), encoding="utf-8")
        return SimpleNamespace(root=folder, state=folder / ".studio-workflow", config=value)

    def login(self, workspace):
        installation._startup_path(workspace).write_bytes(installation._launcher_source(workspace).encode())

    def ask(self, target, name="changes", **arguments):
        return mcp.handle(target, {"method": "tools/call", "params": {"name": name, "arguments": arguments}})

    def found(self, remembered=()):
        return {game["name"]: (game["root"], game["places"]) for game in projects.known_games(self.hub, remembered)}

    def test_games_come_from_logins_links_catalogs_and_the_folders_inside(self):
        login = self.add(self.base / "far" / "Jogo do João 100%", "lobby")
        self.login(login)
        linked = self.add(self.base / "linked" / "Card Game")
        beside = self.add(self.hub / "Beside")
        listed = self.add(self.base / "other" / "2 Listed")
        projects.Projects(self.base / "linked").add("the-listed", listed.root)
        self.assertEqual(self.found([str(linked.root), str(self.base / "gone"), "relative", None]), {
            "beside": (beside.root, ["main"]), "card-game": (linked.root, ["main"]), "the-listed": (listed.root, ["main"]),
            "jogo-do-jo-o-100": (login.root, ["lobby"])})

    def test_damaged_sources_are_skipped_and_names_stay_apart(self):
        for folder in ("one", "two", "three"):
            self.login(self.add(self.base / folder / "Same"))
        for name, raw in (("a" * 16, b"\xff\xfe"), ("b" * 16, b"shell.Run"), ("c" * 16, b"")):
            installation._startup_path(SimpleNamespace(config={"installation_id": name})).write_bytes(raw)
        (self.hub / "broken").mkdir()
        (self.hub / "broken" / config.CONFIG_NAME).write_text("{", encoding="utf-8")
        (self.hub / "catalog").mkdir()
        (self.hub / "catalog" / projects.CATALOG_NAME).write_text("[]", encoding="utf-8")
        self.assertEqual(list(self.found()), ["same", "same-2", "same-3"])
        with mock.patch.object(projects, "KNOWN_GAMES", 2):
            self.assertEqual(len(self.found()), 2)
        with mock.patch.object(installation, "_startup_path", side_effect=OSError("denied")):
            self.assertEqual(self.found(), {})

    def test_a_network_share_is_never_asked_and_a_bad_link_hides_no_other(self):
        game, asked = self.add(self.base / "Alpha"), []
        real = projects.Projects.read

        def read(catalog):
            asked.append(str(catalog.root))
            return real(catalog)
        with mock.patch.object(projects.Projects, "read", read):
            self.assertEqual(self.found([r"\\gone.invalid\share\game", None, 7, str(game.root)]), {"alpha": (game.root, ["main"])})
        self.assertFalse([path for path in asked if "gone.invalid" in path])

    @unittest.skipUnless(sys.platform == "win32", "Windows known folders")
    def test_a_redirected_profile_does_not_hide_the_login_launchers(self):
        game = self.add(self.base / "Alpha")
        folder = self.base / "home/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"
        folder.mkdir(parents=True)
        (folder / f"StudioWorkflow-{'0' * 16}.vbs").write_bytes(installation._launcher_source(game).encode())
        with (mock.patch.object(installation, "_startup_path", side_effect=ValueError("Cannot resolve")),
              mock.patch.object(installation, "user_home", return_value=self.base / "home")):
            self.assertEqual(self.found(), {"alpha": (game.root, ["main"])})

    def test_the_refusal_gives_the_command_and_the_link_needs_no_restart(self):
        game = self.add(self.base / "games" / "My Game", "lobby")
        self.login(game)
        target = mcp.Unconfigured(self.hub)
        reply = self.ask(target)
        text, action = reply["content"][0]["text"], reply["_meta"]["action"]
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["_meta"]["code"], "workspace_missing")
        self.assertIn("- my-game (lobby): ", text)
        self.assertIn(action, text)
        self.assertEqual(list(self.hub.iterdir()), [])  # asking changes nothing
        parts = shlex.split(action)
        self.assertEqual(parts[1:3], ["-m", "studioworkflow"])
        linked = cli.execute(cli.parser().parse_args(parts[3:]))
        self.assertEqual((linked["project"], linked["root"]), ("my-game", str(game.root)))
        with mock.patch.object(mcp, "tool_status", return_value={"version": "fixture"}):
            answer = json.loads(self.ask(target, "status")["content"][0]["text"])
        self.assertEqual(answer["projects"], {"my-game": {"version": "fixture"}})
        self.assertIsInstance(target.resolved, mcp.Catalog)

    def test_several_games_ask_which_one_and_none_asks_for_setup(self):
        self.assertIn("Call the setup tool", str(mcp.no_workspace(self.hub)))
        for name in ("Alpha", "Beta"):
            self.login(self.add(self.base / name))
        refused = mcp.no_workspace(self.hub)
        self.assertIn("Ask which game is meant", refused.details["action"])
        self.assertEqual(str(refused).count("projects add"), 2)


if __name__ == "__main__":
    unittest.main()
