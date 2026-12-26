import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studioworkflow import __main__ as cli
from studioworkflow import config, mcp, mcp_bridge, mcp_health, studio


PIN = "STUDIOWORKFLOW_EXPECT_PLACE_ID"


class ExpectedPlaceTests(unittest.TestCase):
    def test_optional_positive_decimal_id(self):
        with patch.dict(os.environ):
            os.environ.pop(PIN, None)
            self.assertIsNone(config.expected_place_id())
            for value in (1, config.MAX_PLACE_ID):
                os.environ[PIN] = str(value)
                self.assertEqual(config.expected_place_id(), value)
            invalid = ("", "0", "-1", "+7", "07", "7 ", "7\n", "\uff17", "7.0", "1e2", str(config.MAX_PLACE_ID + 1))
            for raw in invalid:
                os.environ[PIN] = raw
                with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, PIN):
                    config.expected_place_id()

    @patch.dict(os.environ, {PIN: "7"})
    def test_omitted_alias_requires_a_single_matching_place(self):
        settings = {"places": {"main": {"place_id": 7}}}
        config.require_expected_place(settings, None)
        os.environ[PIN] = "8"
        with self.assertRaisesRegex(ValueError, PIN):
            config.require_expected_place(settings, None)


class WorkspaceIdentityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {PIN: "7"}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "private-parent" / "game"
        self.root.mkdir(parents=True)
        self.file = self.root / config.CONFIG_NAME
        self.settings = {"version": 1, "installation_id": "0123456789abcdef", "port": 30800,
                         "places": {"main": {"place_id": 7}, "arena": {"place_id": 8}}}
        self.file.write_text(json.dumps(self.settings), encoding="utf-8")
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.enterContext(patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(patch.object(mcp_bridge, "AUTO_START", True))
        self.ensure = self.enterContext(patch.object(mcp_bridge, "ensure", return_value=None))

    def test_unpinned_identity_distinguishes_equal_folder_names_without_disclosing_parents(self):
        del os.environ[PIN]
        other = self.root.parent.parent / "other" / self.root.name
        other.mkdir(parents=True)
        (other / config.CONFIG_NAME).write_text(json.dumps(self.settings), encoding="utf-8")
        game = mcp.Game(other)
        self.addCleanup(game.close)
        with patch.object(mcp_health, "read_config", side_effect=AssertionError):
            first = mcp_health.workspace_identity(self.game, ["main"])
            self.assertEqual(first, mcp_health.workspace_identity(self.game, ["arena"]))
            second = mcp_health.workspace_identity(game, ["main"])
        self.assertEqual(first["root_name"], "game")
        self.assertRegex(first["root_id"], r"^[0-9a-f]{16}$")
        self.assertNotEqual(first["root_id"], second["root_id"])
        self.assertNotIn("guard", first)
        self.assertNotIn("private-parent", json.dumps(first))
        self.assertNotIn(self.settings["installation_id"], json.dumps(first))

    def test_health_remains_available_for_wrong_alias_or_invalid_pin_without_starting_bridge(self):
        with (patch.object(self.game, "bridge_health", return_value=None),
              patch.object(studio, "studio_mcp_command", return_value=None),
              patch.object(mcp_health, "versions", return_value={"restart_required": False}),
              patch.object(mcp_health, "release_warnings", return_value=[])):
            matched = mcp.call_tool(self.game, "status", {"mode": "health"})["workspace"]
            self.assertEqual(matched["guard"], "matched")
            self.assertEqual(matched["expected_place_id"], 7)
            self.assertEqual(matched["expected_alias"], "main")
            for raw, state in (("7", "mismatch"), ("private-invalid-input", "invalid")):
                with self.subTest(state=state):
                    os.environ[PIN] = raw
                    report = mcp.call_tool(self.game, "status", {"mode": "health", "place": "arena"})
                    self.assertEqual(report["workspace"]["guard"], state)
                    self.assertNotIn("expected_alias", report["workspace"])
                    self.assertTrue(any(PIN in warning for warning in report["warnings"]))
                    self.assertNotIn("private-invalid-input", json.dumps(report))
        self.ensure.assert_not_called()

    def test_mcp_checks_alias_before_bridge_start_or_write(self):
        with patch.object(mcp, "run_local", return_value={"ok": True}) as dispatch:
            for args in ({}, {"place": "arena"}, {"place": "missing"}, {"place": ""}):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, PIN):
                    mcp.call_tool(self.game, "apply", {**args, "path": "Test.lua"})
            self.ensure.assert_not_called()
            dispatch.assert_not_called()
            result = mcp.call_tool(self.game, "apply", {"place": "main", "path": "Test.lua"})
            self.assertTrue(result["ok"])
            dispatch.assert_called_once()

    def test_unpinned_write_keeps_the_existing_bridge_path_without_rereading_config(self):
        del os.environ[PIN]
        with (patch.object(mcp, "read_config", side_effect=AssertionError),
              patch.object(mcp, "run_local", return_value={"ok": True}) as dispatch):
            mcp.call_tool(self.game, "apply", {"place": "arena", "path": "Test.lua"})
        self.ensure.assert_called_once_with(self.game)
        dispatch.assert_called_once()

    def test_pinned_studio_write_cannot_redirect_to_an_unconfigured_file_or_template(self):
        with patch.object(mcp, "run_local") as dispatch:
            for options in ({"local_file": "other.rbxl"}, {"arguments": {"file_path": "other.rbxl"}},
                            {"template": True}):
                with self.subTest(options=options), self.assertRaisesRegex(mcp.ToolError, PIN):
                    mcp.call_tool(self.game, "studio_call", {"tool": "open_place", "place": "main", **options})
            dispatch.assert_not_called()

    def test_replaced_or_unreadable_configuration_blocks_even_a_cached_match(self):
        changed = json.dumps({**self.settings, "installation_id": "fedcba9876543210"})
        with patch.object(mcp, "run_local") as dispatch:
            for contents, state in ((changed, "workspace_changed"), ("{", "workspace_unavailable")):
                with self.subTest(state=state):
                    self.file.write_text(contents, encoding="utf-8")
                    identity = mcp_health.workspace_identity(self.game, ["main"])
                    self.assertEqual(identity["guard"], state)
                    self.assertNotIn("expected_alias", identity)
                    with self.assertRaisesRegex(mcp.ToolError, PIN):
                        mcp.call_tool(self.game, "apply", {"place": "main", "path": "Test.lua"})
            self.ensure.assert_not_called()
            dispatch.assert_not_called()

    def test_cli_checks_every_destination_before_opening_the_index(self):
        commands = (["studio-save", "--place", "arena"], ["pause-outbound"],
                    ["apply", "--places", "main,arena", "--path", "Test.lua"],
                    ["servers-restart", "--place", "main", "--place", "arena"])
        with patch.object(cli, "Workspace", side_effect=AssertionError) as workspace:
            for command in commands:
                args = cli.parser().parse_args(["--root", str(self.root), *command])
                with self.subTest(command=command), self.assertRaisesRegex(ValueError, PIN):
                    cli.execute(args)
            workspace.assert_not_called()

    def test_cli_rechecks_the_workspace_opened_after_preflight(self):
        args = cli.parser().parse_args(["pause-outbound", "--place", "main", "--root", str(self.root)])
        with patch.object(cli, "Workspace") as workspace:
            workspace.return_value.config = {"places": {"main": {"place_id": 8}}}
            with self.assertRaisesRegex(ValueError, PIN):
                cli.execute(args)
            workspace.assert_called_once()
            workspace.return_value.set_outbound_paused.assert_not_called()
