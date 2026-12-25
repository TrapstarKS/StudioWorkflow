"""Documented recovery routes, using only disposable inputs and local readers."""
import hashlib
import json
from pathlib import Path
import re
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli, mcp
from studioworkflow.bridge import Workspace


DOCS = Path(__file__).resolve().parents[1] / "docs"


def section(page, title):
    text = (DOCS / f"{page}.md").read_text(encoding="utf-8")
    start = re.search(rf"^#{{2,3}} {re.escape(title)}$", text, re.M)
    if not start:
        raise AssertionError(f"Missing {title} in {page}.md")
    return re.split(r"^#{2,3} ", text[start.end():], maxsplit=1, flags=re.M)[0]


class RecoveryTest(unittest.TestCase):
    def test_recovery_commands_only_inspect_the_selected_workspace(self):
        guide = section("workflow", "Recover without interrupting other sessions")
        lines = re.findall(r"^studioworkflow (--root .*)$", guide, re.M)
        parser = cli.parser()
        commands = [parser.parse_args(shlex.split(args)) for args in lines]
        self.assertEqual([c.command for c in commands], ["doctor", "status", "changes", "verify"])
        for command in commands:
            self.assertEqual(cli.workspace_root(command), Path("WORKSPACE"))
            if command.command != "doctor":
                self.assertEqual(command.place, "demo")
        self.assertEqual(commands[-1].limit, 20)

    def test_rebase_examples_select_the_same_path_without_keep(self):
        guide = section("workflow", "Resolve a conflict")
        request = json.loads(re.search(r"```json\n(.*?)\n```", guide, re.S)[1])
        command = shlex.split(re.search(r"^studioworkflow (.*)$", guide, re.M)[1])
        game = SimpleNamespace(place=lambda place: place, cli=mock.Mock())
        mcp.tool_hold(game, request)
        game.cli.assert_called_once()
        parser = cli.parser()
        args = parser.parse_args(command)
        self.assertEqual(args.command, "rebase")
        self.assertIsNone(args.keep)
        self.assertEqual(args, parser.parse_args(["--root", "WORKSPACE", *game.cli.call_args.args]))

    def test_offline_retry_is_bounded_and_explicit(self):
        guide = section("mcp", "Waiting for a save")
        request = json.loads(re.search(r"`(\{.*?\"offline_wait\".*?\})`", guide)[1])
        options = mcp.TOOLS["wait_synced"][2]
        self.assertTrue(request.keys() <= options.keys())
        self.assertEqual(options["offline_wait"]["default"], 0)
        self.assertLessEqual(request["offline_wait"], request["timeout"])
        for invalid in (True, -1, 121, "5"):
            game = mock.Mock()
            with self.subTest(value=invalid), self.assertRaises(mcp.ToolError):
                mcp.tool_wait_synced(game, dict(request, offline_wait=invalid))
            game.cli.assert_not_called()

    def test_offline_asset_query_preserves_the_selected_properties(self):
        guide = section("mcp", "Inspect an asset reference")
        request = json.loads(re.search(r"`(\{.*?\})`", guide)[1])
        args = shlex.split(re.search(r"^studioworkflow (.*)$", guide, re.M)[1])
        parser = cli.parser()
        example = parser.parse_args(args)
        root = Path.cwd() / "sample work"
        game = SimpleNamespace(root=root, cli=mock.Mock(return_value={}))
        mcp.tool_rbxl_query(game, request)
        game.cli.assert_called_once()
        mapped = parser.parse_args(game.cli.call_args.args)
        self.assertEqual(mapped.file, root / example.file)
        self.assertEqual((mapped.command, mapped.action), ("rbxl", "get"))
        self.assertEqual((mapped.path, mapped.property), (example.path, example.property))
        self.assertEqual(mapped.property, ["MeshId", "TextureID"])
        self.assertIsNone(mapped.out)

    def test_save_examples_inspect_without_resending_after_a_lost_reply(self):
        guide = section("mcp", "Save or inspect a cloud version")
        save, scripts, targets, inspect = [json.loads(item) for item in re.findall(r"`(\{.*?\})`", guide)]
        self.assertEqual([save, inspect], [{"action": action, "place": "demo"} for action in ("save", "saved")])
        self.assertEqual(scripts, {**inspect, "version": 42, "paths": ["ReplicatedStorage/Inventory.luau"]})
        self.assertEqual(targets, {**inspect, "version": 42, "targets": [
            {"path": ["Workspace", "Door"], "class": "Part", "property": "Anchored", "type": "Bool", "expected": True}
        ]})
        uncertain = {"via": "studio-mcp", "state": "unconfirmed"}
        status = {"script_edits": "none", "safe_to_close": True, "latest_version": 42}
        game = SimpleNamespace(place=lambda place: place, cli=mock.Mock(side_effect=[uncertain, status]))
        self.assertEqual(mcp.tool_studio(game, save)["state"], "unconfirmed")
        self.assertEqual(mcp.tool_studio(game, inspect)["script_edits"], "none")
        self.assertEqual(game.cli.call_args_list, [
            mock.call("studio-save", "--place", "demo"),
            mock.call("studio-saved", "--place", "demo"),
        ])

    def test_saved_content_example_pins_the_intended_version_and_local_source(self):
        guide = section("workflow", "Verify a saved script")
        command = shlex.split(re.search(r"^studioworkflow (.*)$", guide, re.M)[1])
        args = cli.parser().parse_args(command)
        self.assertEqual(cli.workspace_root(args), Path("WORKSPACE"))
        self.assertEqual((args.command, args.place, args.version), ("studio-saved", "demo", 42))
        self.assertEqual(args.path, ["ReplicatedStorage/Inventory.luau"])
        self.assertIsNone(args.sha256)

        request = json.loads(re.search(r"```json\n(.*?)\n```", guide, re.S)[1])
        self.assertEqual(request["action"], "saved")
        self.assertTrue(request.keys() <= mcp.TOOLS["studio"][2].keys())
        reply = {"ok": True, "version": 42, "scripts": [{"path": args.path[0], "contained": True}]}
        game = SimpleNamespace(place=lambda place: place, cli=mock.Mock(return_value=reply))
        self.assertEqual(mcp.tool_studio(game, request), reply)
        game.cli.assert_called_once()
        mapped = cli.parser().parse_args(["--root", "WORKSPACE", *map(str, game.cli.call_args.args)])
        self.assertEqual(mapped, args)

    def test_offline_page_examples_forward_zero_offset_and_opt_in_to_attribute_decoding(self):
        guide = section("mcp", "Read long text and attributes")
        parser = cli.parser()
        lines = re.findall(r"^studioworkflow (.*)$", guide, re.M)
        self.assertEqual(len(lines), 2)
        requests = [json.loads(body) for body in re.findall(r"```json\n(.*?)\n```", guide, re.S)]
        self.assertEqual(len(requests), len(lines))
        with mock.patch("studioworkflow.rbxl.rbxl_query") as query:
            for line, request in zip(lines, requests):
                args = parser.parse_args(shlex.split(line))
                self.assertEqual((args.command, args.action), ("rbxl", "get"))
                self.assertIsNone(args.out)
                self.assertTrue(request.keys() <= mcp.TOOLS["rbxl_query"][2].keys())
                game = SimpleNamespace(root=Path.cwd(), cli=mock.Mock(return_value={}))
                mcp.tool_rbxl_query(game, request)
                game.cli.assert_called_once()
                mapped = parser.parse_args(list(map(str, game.cli.call_args.args)))
                args.file = game.root / args.file
                self.assertEqual(mapped, args)
                cli.rbxl_command(args)
        source, attributes = [call.args[0] for call in query.call_args_list]
        self.assertEqual((source["offset"], attributes["offset"]), (0, 0))
        self.assertEqual(source["file"], attributes["file"])
        self.assertEqual(source["properties"], ["Source"])
        self.assertEqual(source["max_chars"], 2000)
        self.assertNotIn("decode_attributes", source)
        self.assertEqual(attributes["properties"], ["Attributes", "AttributesSerialize"])
        self.assertIs(attributes["decode_attributes"], True)

    def test_capture_requires_one_player_and_an_explicit_copy(self):
        request = {"steps": [{"capture": True}]}
        for source in ({}, {"source": "last"}):
            with self.subTest(source=source), self.assertRaisesRegex(mcp.ToolError, "file.*saved.*live"):
                mcp.play_arguments({**request, **source})
        for players in (1, 2):
            with self.subTest(players=players), self.assertRaisesRegex(mcp.ToolError, "player"):
                mcp.play_arguments(dict(request, file="sample.rbxl", players=players))
        for source in ({"file": "sample.rbxl"}, {"source": "saved", "place": "demo"}, {"source": "live", "place": "demo"}):
            with self.subTest(source=source):
                args, visual = mcp.play_arguments({**request, **source, "user": "-2"})
                self.assertTrue(visual)
                self.assertNotIn("asset_auth", args)

    def test_wait_cannot_certify_an_unobserved_path_in_a_mixed_request(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = {"version": 1, "installation_id": "0123456789abcdef", "minimum_observer_protocol": 1,
                      "port": 8647, "heartbeat_timeout_seconds": 20, "places": {"demo": {"place_id": 1}}}
            (root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
            workspace = Workspace(root)
            session = {"place_id": 1, "mode": "Edit", "session": "fixture"}
            present = "ReplicatedStorage/Observed.luau"
            script = {"path": present, "source": "", "instance_path": "ReplicatedStorage.Observed",
                      "metadata": {"instance_id": "fixture-1"}, "sync_status": "Bridge"}
            workspace.receive("/snapshot/start", dict(session, count=1))
            workspace.receive("/snapshot/batch", dict(session, scripts=[script]))
            workspace.receive("/snapshot/finish", session)
            game = mcp.Game(root)
            with mock.patch.object(game, "bridge_alive", return_value=True):
                unlisted = mcp.tool_wait_synced(game, {"place": "demo", "timeout": 0})
                self.assertTrue(unlisted["nothing_pending"])
                self.assertFalse(unlisted["all_synced"])
                self.assertEqual(unlisted["files"], [])
                for local in (False, True):
                    missing = "ReplicatedStorage/New.luau"
                    if local:
                        workspace.work_file("demo", missing).touch()
                    with self.subTest(local=local):
                        inventory = mcp.tool_verify_sync(game, {"place": "demo"})
                        self.assertEqual(inventory["inventory"]["state"], "current")
                        self.assertEqual(inventory["local_only"], [missing] if local else [])
                        result = mcp.tool_wait_synced(game, {"place": "demo", "paths": [present, missing],
                                                             "timeout": 0})
                        self.assertFalse(result["all_synced"])
                        rows = {item["path"]: item for item in result["files"]}
                        self.assertEqual(rows[present]["state"], "in_sync")
                        self.assertEqual(rows[present]["sha256"], hashlib.sha256(b"").hexdigest())
                        self.assertEqual(rows[present]["inventory_age_seconds"], result["inventory"]["age_seconds"])
                        self.assertEqual(rows[missing]["state"], "local_only" if local else "not_found")
                        self.assertNotIn("sha256", rows[missing])
