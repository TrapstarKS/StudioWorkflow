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

    def write(self, health, name="apply", **arguments):
        """The refusal of a write while the bridge of the game answers this, or None when it went on."""
        ran = mock.Mock(return_value={"state": "applied"})
        mcp_health._MATCHED.clear()
        with (mock.patch.object(installation, "probe_bridge", return_value=(health, None)) as self.probe,
              mock.patch.dict(mcp.TOOLS, {name: (ran, *mcp.TOOLS[name][1:])})):
            try:
                mcp.call_tool(self.game, name, {"place": "main", **arguments})
            except mcp.ToolError as error:
                ran.assert_not_called()
                self.assertIn("Nothing was sent", str(error))
                return error.details["code"]
        ran.assert_called_once()

    def test_a_write_never_crosses_two_versions(self):
        for code, refused in ((HERE, None), ({**HERE, "version": OLDER, "fingerprint": "old"}, "bridge_differs"),
                              ({**HERE, "fingerprint": "patched"}, "bridge_differs"), ({}, "bridge_differs"), (None, "bridge_differs"),
                              ({"version": NEWER, "fingerprint": "new", "python": "D:/new/python"}, "server_older")):
            with self.subTest(code=code):
                self.assertEqual(self.write({"ok": True, "code": code}), refused)
        other = {"ok": True, "code": {"version": OLDER, "fingerprint": "old"}}
        for name, arguments in (("change", {}), ("set_properties", {}), ("finish", {"save": True}), ("studio", {"action": "save"}),
                                ("studio", {"action": "close"}), ("studio_call", {"tool": "execute_luau"}), ("live_luau", {}), ("undo", {})):
            with self.subTest(name=name):
                self.assertEqual(self.write(other, name, **arguments), "bridge_differs")
        # What only reads, and what brings the versions together, goes on.
        for name, arguments in (("explorer", {}), ("finish", {}), ("studio", {"action": "saved"}), ("undo", {"action": "history"}),
                                ("studio_call", {"tool": "script_read"}), ("update", {}), ("connect", {})):
            with self.subTest(name=name):
                self.assertIsNone(self.write(other, name, **arguments))

    def test_a_server_whose_files_were_replaced_writes_nothing(self):
        with mock.patch.object(mcp_health, "LOADED", "old"):
            self.assertEqual(self.write({"ok": True, "code": HERE}), "server_outdated")
            self.probe.assert_not_called()
            self.assertIsNone(self.write({"ok": True, "code": HERE}, "explorer"))

    def test_without_an_answer_only_a_newer_copy_stops_a_write(self):
        self.assertIsNone(self.write(None))
        self.set_up_by(NEWER)
        self.assertEqual(self.write(None), "server_older")

    def test_each_project_is_checked_against_its_own_bridge(self):
        other = self.root.parent / "second"
        (other / ".studio-workflow").mkdir(parents=True)
        (other / config.CONFIG_NAME).write_text((self.root / config.CONFIG_NAME).read_text(encoding="utf-8"), encoding="utf-8")
        second = mcp.Game(other)
        self.addCleanup(second.close)
        answers = {self.game.root: {"ok": True, "code": HERE}, second.root: {"ok": True, "code": {"version": OLDER, "fingerprint": "old"}}}
        with mock.patch.object(installation, "probe_bridge", side_effect=lambda game, *_, **__: (answers[game.root], None)) as probe:
            mcp_health._MATCHED.clear()
            for _ in range(2):
                self.assertIsNone(mcp_health.mixed(self.game))  # the second time from memory
                self.assertEqual(mcp_health.mixed(second)[0], "bridge_differs")
            self.assertEqual(probe.call_count, 3)

    def test_the_parts_are_listed_with_version_hash_and_what_a_difference_stops(self):
        (self.game.state / "tc-main.json").write_text(json.dumps(
            {"alias": "main", "place_id": 1, "state": "live", "pid": 42, "started": 1, "epoch": 1, "session": "tc2a1234-s1",
             "lifetime_lock": True, "version": OLDER}), encoding="utf-8")
        health = {"ok": True, "code": {"version": OLDER, "fingerprint": "old", "module_directory": "D:/private/old"},
                  "status": {"main": {"plugin_version": OLDER, "restart_required": True}}}
        tool = {"path": "D:/private/tool", "source": "cargo", "stale": True, "available": True, "sha256": "ab" * 32, "reason": "older_release"}
        with (mock.patch("studioworkflow.binaries.binary_status", return_value={"play_test": tool}),
              mock.patch("studioworkflow.binaries.query_status", return_value={**tool, "stale": None}),
              mock.patch.object(installation, "plugin_state", return_value={"installed": True, "current": True, "version": __version__})):
            found = {(row["part"], row["source"]): row for row in mcp_health.parts(self.game, health, ["main"])}
            alone = {row["part"]: row for row in mcp_health.parts(self.game, None, [])}
        self.assertEqual({key: (row["version"], row["state"], row.get("stops")) for key, row in found.items() if key[0] != "package"}, {
            ("bridge", "another copy"): (OLDER, "differs", "edits and saves of an MCP server with other code"),
            ("plugin", "installed file"): (__version__, "same", None), ("plugin", "open in Studio"): (OLDER, "differs", "edits through Studio"),
            ("observer", "running"): (OLDER, "differs", "save"), ("play_test", "cargo"): (None, "differs", None),
            ("rbx_query", "cargo"): (None, "unknown", None)})
        self.assertEqual((found["play_test", "cargo"]["sha"], alone["package"]["state"], alone["package"]["sha"]),
                         ("ab" * 6, "same", code_fingerprint()))
        self.assertEqual(alone["bridge"]["state"], "not_running")
        self.assertNotIn("private", json.dumps(list(found.values())))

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
