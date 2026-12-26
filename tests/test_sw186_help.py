"""Compact help uses the same routes as full help without starting any of the tools it describes."""

import json
import os
import unittest
from unittest import mock

from studioworkflow import mcp, mcp_tools


class CompactHelpTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(mcp, "call_tool", side_effect=AssertionError("help called a tool")))

    def ask(self, **arguments):
        params = {"name": "help", "arguments": arguments}
        reply = mcp.handle(None, {"method": "tools/call", "params": params})
        self.assertFalse(reply.get("isError"), reply)
        return json.loads(reply["content"][0]["text"])

    def test_play_examples_match_both_lists_and_carry_no_live_source(self):
        for mode in ("", "short"):
            with self.subTest(mode=mode), mock.patch.dict(os.environ, {mcp_tools.LIST: mode}):
                listed = mcp.handle(None, {"method": "tools/list"})["tools"]
                schema = next(item["inputSchema"] for item in listed if item["name"] == "help")
                self.assertEqual(schema["properties"]["compact"]["type"], "boolean")
                direct = self.ask(topic="play_test", compact=True)
                action = self.ask(topic="mcp__studioworkflow_connector__play.run", compact=True)
                self.assertEqual(direct["fields"], list(mcp.TOOLS["play_test"][2]))
                self.assertEqual(direct["fields"], action["fields"])
                self.assertIn("verdict", action["choices"]["report"])
                self.assertEqual(action["actions"], ["run"])
                self.assertEqual(mcp_tools.chosen(mcp.TOOLS, "play", action["example"]),
                                 ("play_test", direct["example"]))
                self.assertEqual(direct["example"]["file"], "sample.rbxl")
                self.assertEqual(direct["example"]["mode"], "check")
                self.assertLess(len(mcp.compact_json(action)), 1500)
                if mode == "short":
                    self.assertEqual(direct["call"], ["play action=run"])

    def test_compact_groups_and_fixed_fields_do_not_suggest_writes(self):
        group = self.ask(topic="cloud", compact=True)
        self.assertEqual(group["actions"], list(mcp_tools.SHORT["cloud"][2]))
        self.assertNotIn("fields", group)
        details = self.ask(topic="cloud.game_passes.update", compact=True)
        self.assertIn("confirm", details["fields"])
        self.assertNotIn("action", details["fields"])
        self.assertIn("approved", details["note"])
        self.assertNotIn("example", details)
        self.assertNotIn("paused", self.ask(topic="edit.pause", compact=True)["fields"])
        self.assertNotIn("example", self.ask(topic="place_file.export", compact=True))
        self.assertEqual(self.ask(topic="place_file.tree", compact=True)["example"]["action"], "tree")

    def test_a_shared_name_follows_the_selected_tool_list(self):
        with mock.patch.dict(os.environ, {mcp_tools.LIST: ""}):
            direct = self.ask(topic="studio", compact=True)
            self.assertEqual(direct["fields"], list(mcp.TOOLS["studio"][2]))
        with mock.patch.dict(os.environ, {mcp_tools.LIST: "short"}):
            group = self.ask(topic="studio", compact=True)
            self.assertIn("call", group["actions"])
            self.assertNotIn("fields", group)
            self.assertIn("paths", self.ask(topic="studio.saved", compact=True)["fields"])

    def test_compact_is_opt_in_and_only_changes_tool_help(self):
        for mode in ("", "short"):
            with self.subTest(mode=mode), mock.patch.dict(os.environ, {mcp_tools.LIST: mode}):
                self.assertEqual(self.ask(), self.ask(compact=True))
                self.assertEqual(self.ask(topic="pages/save"), self.ask(topic="pages/save", compact=True))
                whole = self.ask(topic="play.run")
                self.assertIn("description", whole["fields"]["steps"])
                self.assertEqual(whole, self.ask(topic="play.run", compact=False))
        for bad in (1, "true", None):
            with self.assertRaisesRegex(ValueError, "compact"):
                mcp_tools.help_text(mcp.TOOLS, {"topic": "play_test", "compact": bad})
        with self.assertRaisesRegex(ValueError, "No help"):
            mcp_tools.help_text(mcp.TOOLS, {"topic": "play.unknown", "compact": True})
