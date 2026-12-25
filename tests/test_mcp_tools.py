"""The short tool list: the same tools, rules and confirmations under 13 names."""

import json
import os
from pathlib import Path
import queue
import re
import tempfile
import threading
import unittest
from unittest import mock

from studioworkflow import mcp, mcp_lanes, mcp_tools, mcp_transport, tool_texts


def request(name, /, **arguments):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def text(reply):
    return reply["content"][0]["text"]


class ShortListTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 7}}}):
            self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))

    def listed(self, mode):
        with mock.patch.dict(os.environ, {mcp_tools.LIST: mode}):
            return mcp.handle(self.game, {"method": "tools/list"})["tools"]

    def test_only_a_client_that_asks_sees_the_short_list(self):
        self.assertEqual([tool["name"] for tool in self.listed("")], list(mcp.TOOLS))
        short = self.listed("short")
        self.assertEqual([tool["name"] for tool in short], list(mcp_tools.SHORT))
        for tool in short:
            with self.subTest(tool=tool["name"]):
                self.assertLessEqual(len(tool["description"]), mcp_tools.DESCRIPTION_LIMIT)
                self.assertEqual(tool["inputSchema"]["type"], "object")
        size = len(json.dumps(short, separators=(",", ":")))
        self.assertLess(size, 16_000)
        self.assertLess(size * 3, len(json.dumps(self.listed(""), separators=(",", ":"))))

    def test_the_instructions_match_the_list(self):
        for mode, name in (("", "finish once"), ("short", "sync action=finish once")):
            with self.subTest(mode=mode), mock.patch.dict(os.environ, {mcp_tools.LIST: mode}):
                self.assertIn(name, mcp.handle(self.game, {"method": "initialize", "params": {}})["instructions"])

    def test_every_older_tool_is_reached_by_an_action_that_it_accepts(self):
        reached = {name for name, (_, _, actions) in mcp_tools.SHORT.items() if not actions}
        for name, (_, default, actions) in mcp_tools.SHORT.items():
            self.assertTrue(default is None or default in actions, name)
            for action, (tool, fixed) in actions.items():
                with self.subTest(tool=name, action=action):
                    reached.add(tool)
                    accepted = mcp.TOOLS[tool][2]
                    self.assertLessEqual(fixed.keys(), accepted.keys())
                    if "action" in fixed:
                        self.assertIn(fixed["action"], accepted["action"]["enum"])
        # read keeps its own older form, without an action.
        self.assertEqual(reached | {"read"}, set(mcp.TOOLS) | {"help"})

    def test_every_older_action_has_a_short_one(self):
        reached = {(tool, fixed.get("action")) for _, _, actions in mcp_tools.SHORT.values()
                   for tool, fixed in actions.values()}
        for tool, (_, _, fields) in mcp.TOOLS.items():
            for action in fields.get("action", {}).get("enum", ()):
                self.assertIn((tool, action), reached)

    def test_the_documentation_names_every_rule_to_redo(self):
        page = (Path(__file__).resolve().parents[1] / "docs/mcp.md").read_text(encoding="utf-8")
        section = page.split("#### Rules to redo for the short list", 1)[1].split("\n## ", 1)[0]
        rows = {row.split("|")[1].strip(" `"): set(re.findall(r"`(\w+)`", row.split("|")[2]))
                for row in section.splitlines() if row.startswith("| `")}
        moved = {name: {tool for tool, _ in actions.values()} | ({"read"} if name == "read" else set())
                 for name, (_, _, actions) in mcp_tools.SHORT.items() if actions}
        self.assertEqual(rows, moved)

    def test_the_documentation_lists_every_tool_once_and_counts_them(self):
        page = (Path(__file__).resolve().parents[1] / "docs/mcp.md").read_text(encoding="utf-8")
        table = page.split("\n## Tools\n\n", 1)[1].split("\n\n", 1)[0].splitlines()[2:]
        groups = [row.split("|")[1].split("](")[0].strip() for row in table]
        self.assertEqual(len(groups), len(set(groups)))
        self.assertEqual(set(mcp.TOOLS) - set(re.findall(r"`(\w+)`", "\n".join(table))), set())
        short = page.split("### The short list", 1)[1].split("\n####", 1)[0]
        self.assertEqual([int(count) for count in re.findall(r"(\d+) (?:tools|names|instead)", short)],
                         [len(mcp.TOOLS), len(mcp_tools.SHORT), len(mcp.TOOLS) - 1, len(mcp.TOOLS)])

    def test_an_older_call_is_never_changed(self):
        for name in mcp.TOOLS:
            for arguments in ({}, {"place": "main", "paths": ["A.luau"]}, {"place": "main", "wait": 0}):
                self.assertEqual(mcp_tools.resolve(name, arguments), (name, arguments))
        for name, arguments in (("studio", {"action": "save"}), ("rbxl_query", {"action": "get"}),
                                ("hold", {"action": "resume"}), ("status", {"mode": "health"})):
            self.assertEqual(mcp_tools.resolve(name, arguments), (name, arguments))

    def test_short_calls_become_the_older_ones_once(self):
        cases = (("sync", {"paths": ["A.luau"]}, "wait_synced", {"paths": ["A.luau"]}),
                 ("read", {"path": "A.luau", "start": 3}, "read_script", {"path": "A.luau", "start": 3}),
                 ("read", {"action": "search", "query": "x"}, "search", {"query": "x"}),
                 ("edit", {"action": "rebase", "path": "A.luau", "keep": "local"}, "hold",
                  {"action": "rebase", "path": "A.luau", "keep": "local"}),
                 ("edit", {"action": "pause", "paused": False}, "pause_sync", {"paused": True}),
                 ("instances", {}, "explorer", {}),
                 ("instances", {"action": "undo_history"}, "undo", {"action": "history"}),
                 ("studio", {"action": "call", "tool": "get_studio_state"}, "studio_call", {"tool": "get_studio_state"}),
                 ("place_file", {"file": "a.rbxl"}, "rbxl_query", {"action": "tree", "file": "a.rbxl"}),
                 ("cloud", {"action": "datastore.delete", "key": "k"}, "datastore", {"action": "delete", "key": "k"}))
        for name, arguments, tool, expected in cases:
            with self.subTest(name=name, arguments=arguments):
                once = mcp_tools.resolve(name, arguments)
                self.assertEqual(once, (tool, expected))
                self.assertEqual(mcp_tools.resolve(*once), once)

    def served(self, *messages):
        """The replies of the server's own loop, in the order of the messages."""
        inbox, replies = queue.Queue(), []
        for number, message in enumerate(messages):
            inbox.put({**message, "id": number})
        inbox.put(None)
        loop = threading.Thread(target=mcp.answer_requests, args=(self.game, inbox, replies.append), daemon=True)
        loop.start()
        loop.join(20)
        self.assertFalse(loop.is_alive())
        return [reply["result"] for reply in sorted(replies, key=lambda reply: reply["id"])]

    def test_a_short_call_without_a_valid_action_runs_nothing(self):
        with mock.patch.object(mcp, "call_tool", side_effect=AssertionError):
            for name, arguments, said in (("cloud", {}, "needs action"), ("luau", {"code": "x"}, "live, cloud"),
                                          ("sync", {"action": "force"}, "no action 'force'"),
                                          ("admin", {"action": ["update"]}, "no action")):
                with self.subTest(name=name):
                    reply = mcp.handle(self.game, request(name, **arguments))
                    self.assertTrue(reply["isError"])
                    self.assertIn(said, text(reply))
        with self.assertRaises(LookupError):
            mcp.handle(self.game, request("nothing"))

    def test_a_field_of_another_action_is_refused_and_not_ignored(self):
        cases = (("sync", {"paths": ["A.luau"], "save": True, "confirm": True}, "save goes with action=finish"),
                 ("instances", {"action": "find", "class": "Part", "path": "Workspace.Map"}, "path goes with action=tree, get"),
                 ("read", {"action": "changes", "path": "A.luau"}, "path goes with action=read"),
                 ("cloud", {"action": "game_passes.list", "store": "s"}, "store goes with action=datastore.list"))
        wrong = [request(name, **arguments) for name, arguments, _ in cases]
        with mock.patch.object(mcp, "call_tool", side_effect=AssertionError):
            # The server's loop reads each call twice: for its place in line and to run it.
            for replies in ([mcp.handle(self.game, message) for message in wrong], self.served(*wrong)):
                for (name, _, said), reply in zip(cases, replies, strict=True):
                    with self.subTest(name=name):
                        self.assertTrue(reply["isError"])
                        self.assertIn("Nothing was run", text(reply))
                        self.assertIn(said, text(reply))
        right = [request(name, **arguments) for name, arguments in (
            ("sync", {"paths": ["A.luau"], "save": False, "confirm": True}),
            ("sync", {"action": "finish", "paths": ["A.luau"], "save": True}),
            ("instances", {"action": "find", "under": "Workspace.Map", "class": "Part"}),
            ("wait_synced", {"paths": ["A.luau"], "save": True}), ("read", {"paths": ["A.luau"], "query": "x"}))]
        for answer in (lambda *calls: [mcp.handle(self.game, message) for message in calls], self.served):
            sent = []
            with mock.patch.object(mcp, "call_tool", side_effect=lambda game, *call: sent.append(call) or {}):
                self.assertFalse(any("isError" in reply for reply in answer(*right)))
            self.assertEqual(sorted(name for name, _ in sent),
                             ["find_instances", "finish", "read", "wait_synced", "wait_synced"])

    def test_help_takes_the_name_the_client_shows(self):
        for topic in ("play_test", "edit.apply"):
            self.assertEqual(mcp_tools.help_text(mcp.TOOLS, {"topic": f"mcp__plugin_game_studioworkflow__{topic}"}),
                             mcp_tools.help_text(mcp.TOOLS, {"topic": topic}))

    def test_a_field_that_differs_between_actions_keeps_its_types(self):
        fields = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.listed("short")}
        self.assertEqual(fields["read"]["limit"], {"type": "number"})
        self.assertEqual(fields["instances"]["properties"], {"type": ["array", "object"]})
        self.assertEqual(fields["play"]["perf"], {"type": ["boolean", "object"]})

    def test_confirmations_hold_under_the_new_names(self):
        for name, arguments in (("instances", {"action": "delete", "path": "Workspace.Part"}),
                                ("luau", {"action": "live", "code": "x()"}),
                                ("cloud", {"action": "datastore.delete", "store": "s", "key": "k"}),
                                ("cloud", {"action": "bans.ban", "user_id": "1"}),
                                ("cloud", {"action": "publish_message", "topic": "t", "message": "m"}),
                                ("cloud", {"action": "badges.create", "name": "n"}),
                                ("luau", {"action": "cloud", "script": "x()"}),
                                *(("cloud", {"action": f"{tool}.{action}", "id": "1", "name": "n", **extra})
                                  for tool, action in (("game_passes", "create"), ("game_passes", "update"),
                                                       ("developer_products", "create"), ("developer_products", "update"),
                                                       ("badges", "update")) for extra in ({}, {"confirm": "true"}))):
            with self.subTest(name=name, arguments=arguments):
                reply = mcp.handle(self.game, request(name, place="main", **arguments))
                self.assertTrue(reply["isError"])
                self.assertIn("confirm", text(reply))

    def test_a_confirmation_of_a_cloud_write_reaches_the_older_tool(self):
        self.assertEqual(mcp_tools.resolve("cloud", {"action": "badges.update", "id": "1", "confirm": True}),
                         ("badges", {"action": "update", "id": "1", "confirm": True}))
        self.assertIn("confirm", mcp_tools.help_text(mcp.TOOLS, {"topic": "cloud.game_passes.update"})["fields"])
        self.assertEqual(mcp_tools.resolve("cloud", {"action": "game_passes.list"}), ("game_passes", {"action": "list"}))

    def test_studio_opens_nothing_when_the_short_call_names_no_action(self):
        with mock.patch.dict(os.environ, {mcp_tools.LIST: "short"}), \
                self.assertRaisesRegex(ValueError, "studio needs action"):
            mcp_tools.resolve("studio", {"place": "main"})
        with mock.patch.dict(os.environ, {mcp_tools.LIST: ""}):
            self.assertEqual(mcp_tools.resolve("studio", {"place": "main"}), ("studio", {"place": "main"}))

    def test_order_and_retries_follow_the_older_tool(self):
        wait = mcp_tools.canonical(request("sync", paths=["A.luau"]))
        self.assertEqual(wait["params"]["name"], "wait_synced")
        self.assertTrue(mcp_transport.replayable(request("sync", paths=["A.luau"])))
        for name, arguments in (("edit", {"edits": []}), ("studio", {"action": "save"}), ("sync", {"action": "connect"}),
                                ("instances", {"action": "set"}), ("cloud", {})):
            self.assertFalse(mcp_transport.replayable(request(name, **arguments)), name)
        plans, inbox = [], queue.Queue()
        for message in (request("instances", action="set", path="Workspace.Part"), {**request("help"), "id": 2}, None):
            inbox.put(message)
        replies = []
        with mock.patch.object(mcp, "call_plan", side_effect=lambda game, message: plans.append(
                message["params"]["name"]) or mcp_lanes.Plan()), \
                mock.patch.object(mcp, "call_tool", return_value={}):
            loop = threading.Thread(target=mcp.answer_requests, args=(self.game, inbox, replies.append))
            loop.start()
            loop.join(20)
        self.assertFalse(loop.is_alive())
        self.assertEqual(plans, ["set_properties"])  # help waits for nothing
        self.assertEqual(len(replies), 2)

    def test_help_has_the_index_the_full_text_and_the_guides(self):
        def ask(topic=None, mode="short"):
            with mock.patch.dict(os.environ, {mcp_tools.LIST: mode}):
                reply = mcp.handle(self.game, request("help", **({"topic": topic} if topic else {})))
            self.assertFalse(reply.get("isError"), text(reply))
            return json.loads(text(reply))
        index = ask()
        self.assertEqual(index["older_names"]["wait_synced"], ["sync action=wait"])
        self.assertIn("pages/save", index["guides"])
        self.assertEqual(ask("play.run")["text"], tool_texts.TEXTS["play_test"])
        self.assertEqual(ask("play_test")["fields"]["steps"]["description"], tool_texts.FIELDS["play_test"]["steps"])
        self.assertEqual(ask("checkpoint")["text"], mcp.TOOLS["checkpoint"][1])
        self.assertIn("steps", ask("play.run")["fields"])
        self.assertEqual(ask("edit")["actions"]["apply"]["older_name"], "apply")
        self.assertEqual(ask("get_instance")["call"], ["instances action=get"])
        self.assertIn("# Save the place", ask("pages/save")["text"])
        # The other list has no actions, and its tools can share a name with one of these.
        self.assertEqual(ask(mode="")["tools"], list(mcp.TOOLS))
        self.assertEqual(ask("studio", mode=""), {"tool": "studio", "text": tool_texts.TEXTS["studio"],
                                                  "fields": ask("studio.save")["fields"]})
        self.assertNotIn("call", ask("get_instance", mode=""))
        self.assertTrue(mcp.handle(self.game, request("help", topic="../AGENTS"))["isError"])


if __name__ == "__main__":
    unittest.main()
