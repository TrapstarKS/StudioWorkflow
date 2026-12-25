"""Several copies of StudioWorkflow on one computer: which one may start the bridge, and how to bring them together."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from studioworkflow import __version__, bridge_ports, code_fingerprint, config, installation, mcp, mcp_bridge, mcp_health

NEWER, OLDER = "99.0.0", "1.0.0"
HERE = {"version": __version__, "fingerprint": code_fingerprint(), "python": sys.executable}


def unquoted(text):
    return text.replace('"', "").replace("'", "")


class ServerVersionTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.copy = base / "game", base / "other copy"
        self.root.mkdir()
        (self.root / config.CONFIG_NAME).write_text(json.dumps(
            {"version": 1, "port": 32123, "installation_id": "0123456789abcdef", "auto_sync": True,
             "minimum_observer_protocol": 3, "places": {"main": {"place_id": 1}}}), encoding="utf-8")
        self.game = mcp.Game(self.root)
        self.game.state.mkdir()
        (self.game.state / "key").write_text("fixture", encoding="utf-8")
        self.python = self.copy / "python.exe"
        self.addCleanup(self.game.close)
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(mcp, "observer_binary_stale", return_value=False))
        self.enterContext(mock.patch.object(mcp_bridge, "WATCHES", {}))
        self.alive = self.enterContext(mock.patch.object(self.game, "bridge_alive", return_value=False))
        self.spawn = self.enterContext(mock.patch.object(mcp, "spawn"))
        self.enterContext(mock.patch("studioworkflow.studio.studio_mcp_command", return_value=None))

    def set_up_by(self, version, **changes):
        package = self.copy / "studioworkflow"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text(f'"""Copy."""\n\n__version__ = "{version}"\n', encoding="utf-8")
        self.python.touch()
        record = {"root": str(self.root), "installation_id": "0123456789abcdef", "module_directory": str(self.copy),
                  "python_executable": str(self.python), **changes}
        (self.game.state / "installation.json").write_text(json.dumps(record), encoding="utf-8")

    def health(self, code):
        with mock.patch.object(self.game, "bridge_health", return_value={"code": code, "status": {"main": {"state": "ready"}}}):
            return mcp.call_tool(self.game, "status", {"mode": "health"})

    def test_an_older_server_never_starts_the_bridge_of_a_newer_game(self):
        self.set_up_by(NEWER)
        with self.assertRaisesRegex(mcp.ToolError, "did not start the sync bridge") as refused:
            self.game.ensure_bridge()
        self.assertEqual(refused.exception.details["code"], "server_older")
        self.assertIn(f"{self.python.as_posix()} -m studioworkflow claude-plugin --install",
                      unquoted(refused.exception.details["action"]))
        (self.game.state / "bridge.lock").touch()
        with (mock.patch.object(mcp_bridge, "AUTO_START", True), mock.patch.object(bridge_ports, "bridge_locked", return_value=False),
              mock.patch.object(mcp_bridge, "_start", side_effect=AssertionError)):
            answer = mcp_bridge.ensure(self.game)
        self.assertEqual(answer["state"], "stopped")
        self.assertIn(NEWER, answer["reason"])
        self.assertIn("claude-plugin --install", answer["note"])
        self.assertNotIn("connect starts it", answer["note"])
        self.spawn.assert_not_called()
        self.alive.return_value = True
        self.assertFalse(self.game.ensure_bridge())  # a bridge that runs is used as it is

    def test_a_newer_server_starts_the_bridge_and_says_so(self):
        self.set_up_by(OLDER)
        self.alive.side_effect = [False, True]
        self.assertTrue(self.game.ensure_bridge())
        self.spawn.assert_called_once()
        (self.game.state / "bridge.lock").touch()
        with (mock.patch.object(mcp_bridge, "AUTO_START", True), mock.patch.object(bridge_ports, "bridge_locked", return_value=False),
              mock.patch.object(mcp_bridge, "_start", return_value=("running", None))):
            versions = mcp_bridge.ensure(self.game)["versions"]
        self.assertIn(OLDER, versions)
        self.assertIn(__version__, versions)
        self.assertIn(f"--root {self.root.as_posix()} update", unquoted(versions))
        with (mock.patch.object(mcp, "connect_locked", return_value={"connected": True, "bridge_started": True})):
            self.assertEqual(mcp.call_tool(self.game, "connect", {})["versions"], versions)
        with (mock.patch.object(mcp, "connect_locked", return_value={"connected": True, "bridge_started": False})):
            self.assertNotIn("versions", mcp.call_tool(self.game, "connect", {}))

    def test_a_record_that_proves_no_usable_copy_changes_nothing(self):
        for changes in ({"installation_id": "f" * 16}, {"python_executable": str(self.copy / "gone.exe")},
                        {"module_directory": str(self.copy / "gone")}, {"module_directory": "relative"},
                        {"module_directory": str(installation.PACKAGE_ROOT.parent)}, {"python_executable": None}):
            self.set_up_by(NEWER, **changes)
            with self.subTest(changes=changes):
                self.assertIsNone(installation.other_copy(self.game))
                self.assertIsNone(mcp_health.older_server(self.game))
                self.assertIsNone(mcp_health.newer_server(self.game))
        (self.game.state / "installation.json").write_text("{", encoding="utf-8")
        self.assertIsNone(installation.other_copy(self.game))

    def test_status_names_each_version_and_the_command_that_joins_them(self):
        report = self.health({"version": OLDER, "fingerprint": "old", "module_directory": "D:/old", "python": "D:/old/python"})
        warning, = report["warnings"]
        for part in (OLDER, __version__, "D:/old", "call update, or", Path(sys.executable).as_posix(), "update: it restarts"):
            self.assertIn(part, warning)
        self.assertEqual((report["versions"]["loaded"], report["versions"]["bridge"]), (__version__, OLDER))
        self.assertIn("warnings", report["next"])
        with mock.patch.object(installation, "plugin_state", return_value={"installed": True, "current": False, "version": OLDER}):
            warning, = self.health(HERE)["warnings"]
        self.assertIn(f"Studio plugin ({OLDER})", warning)
        self.assertIn("outside Play", warning)
        self.assertNotIn("warnings", self.health(HERE))

    def test_the_same_number_with_other_code_leaves_the_choice_to_the_user(self):
        warning, = self.health({**HERE, "fingerprint": "other", "module_directory": "D:/patched"})["warnings"]
        self.assertIn("Same number, other code: ask the user which copy should stay", warning)
        self.assertIn("D:/patched", warning)

    def test_an_older_server_is_told_not_to_call_update(self):
        self.set_up_by(NEWER)
        for code in (HERE, {"version": NEWER, "fingerprint": "new", "module_directory": "D:/new", "python": "D:/new/python"}):
            warning, = self.health(code)["warnings"]
            with self.subTest(code=code["version"]):
                self.assertIn("Do not call update from this session", warning)
                self.assertIn(NEWER, warning)
                self.assertIn("claude-plugin --install", warning)
        self.assertIn("D:/new/python -m studioworkflow", warning)


if __name__ == "__main__":
    unittest.main()
