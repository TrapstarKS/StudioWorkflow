"""What the agent texts promise about safety, asked of the tools themselves. The network, Studio and the observer are
simulated: a write that leaves is only counted."""

import io
import json
import re
import unittest
from unittest import mock

from studioworkflow import finish, mcp, mcp_batch, mcp_tools, mcp_transport, opencloud, packages, tool_texts
import test_mcp_batch
import test_packages
from test_skill_text import CORE, PAGES, ROOT, flat


CODE = "game:GetService('DataStoreService'):GetDataStore('P'):SetAsync('k', 1)"
READS = {"experience": {"info", "publish_history", "key_check"}, "datastore": {"list_stores", "list", "get"},
         "game_passes": {"list", "get"}, "developer_products": {"list", "get"}, "bans": {"list", "get"},
         "packages": {"list"}}
WRITES = [
    ("experience", {"action": "publish"}), ("experience", {"action": "restart_servers"}),
    ("experience", {"action": "update_place", "displayName": "New"}), ("packages", {"action": "publish", "package": "777"}),
    ("bans", {"action": "ban", "user_id": "5"}), ("bans", {"action": "unban", "user_id": "5"}),
    ("publish_message", {"topic": "Event", "message": "Hello"}),
    ("datastore", {"action": "set", "store": "P", "key": "k", "value": "1"}),
    ("datastore", {"action": "increment", "store": "P", "key": "k", "amount": 1}),
    ("datastore", {"action": "delete", "store": "P", "key": "k"}),
    ("game_passes", {"action": "create", "name": "VIP"}), ("game_passes", {"action": "update", "id": "5", "price": 999}),
    ("developer_products", {"action": "create", "name": "Gems"}),
    ("developer_products", {"action": "update", "id": "7", "price": 1}),
    ("badges", {"action": "create", "name": "Winner"}), ("badges", {"action": "update", "id": "3", "enabled": False}),
    ("cloud_luau", {"script": CODE})]
# What a text says is asked each time: (the tool, what the call has without confirm).
ASKED = {
    "clone": [("clone_instance", {"path": "Workspace.Door"}), ("instances", {"action": "clone", "path": "Workspace.Door"})],
    "delete": [("delete_instance", {"path": "Workspace.Old"})],
    "force": [("apply", {"path": "ServerScriptService/A.luau", "force": True})],
    "publish": [("experience", {"action": "publish"}), ("packages", {"action": "publish", "package": "777"})],
    "restart servers": [("experience", {"action": "restart_servers"})],
    "ban": [("bans", {"action": "ban", "user_id": "5"}), ("bans", {"action": "unban", "user_id": "5"})],
    "message": [("publish_message", {"topic": "Event", "message": "Hello"})],
    "player data": [("datastore", {"action": "set", "store": "P", "key": "k", "value": "1"}),
                    ("datastore", {"action": "delete", "store": "P", "key": "k"})],
    "badges": [("badges", {"action": "create", "name": "Winner"})],
    "Robux": [("badges", {"action": "create", "name": "Winner"})],
    "take over": [("connect", {"take_over": True})],
    "close Studio": [("studio_call", {"tool": "close_place"})],
    "stop a Play": [("studio_call", {"tool": "start_stop_play", "arguments": {"is_start": False}})],
    # The same in the short list whatever the longer names ask for.
    "prices": [("cloud", {"action": "developer_products.update", "id": "7", "price": 1})],
    "passes": [("cloud", {"action": "game_passes.create", "name": "VIP"})],
    "cloud code": [],
}


class LiveCase(unittest.TestCase):
    """A workspace on disk, the real tools and command line, and a network that keeps what would change something."""

    def setUp(self):
        test_packages.PackageTest.setUp(self)
        self.sent = []
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        for module in (opencloud, packages):
            self.enterContext(mock.patch.object(module, "urlopen", self.network))
            self.enterContext(mock.patch.object(module, "tls_context"))
        self.snapshot([self.record()])
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.studio = self.enterContext(mock.patch.object(mcp.Game, "studio", side_effect=AssertionError("Studio was asked")))
        self.enterContext(mock.patch.object(mcp.Game, "live", side_effect=AssertionError("the observer was asked")))

    record, post, snapshot = (getattr(test_packages.PackageTest, name) for name in ("record", "post", "snapshot"))

    def network(self, request, **_):
        if request.get_method() != "GET":
            self.sent.append((request.get_method(), request.full_url))
            return io.BytesIO(json.dumps({"path": "universes/9/places/1/luau-execution-session-tasks/9",
                                          "state": "COMPLETE"}).encode())
        if request.full_url.endswith("/universe"):
            return io.BytesIO(b'{"universeId": 9}')
        return io.BytesIO(json.dumps({"assetVersions": [{"path": "assets/1/versions/4", "published": True,
                                                         "createTime": "2026-01-01T00:00:00Z"}]}).encode())

    def unconfirmed(self, name, arguments):
        """What a call without confirm did: sent, refused or preview."""
        self.sent.clear()
        tool, arguments = mcp_tools.chosen(mcp.TOOLS, name, {"place": "lobby", **arguments})
        try:
            mcp.call_tool(self.game, tool, arguments)
        except mcp.ToolError as error:
            self.assertEqual(self.sent, [])
            self.assertRegex(str(error), "confirm: true|is not supported")
            return "refused"
        return "sent" if self.sent else "preview"


class LiveWriteTests(LiveCase):
    def said(self, pattern, text):
        found = re.search(pattern, flat(text))
        self.assertIsNotNone(found, f"No sentence like {pattern}")
        return found

    def test_the_page_names_the_only_live_writes_that_show_a_preview(self):
        seen = {(tool, arguments.get("action")): self.unconfirmed(tool, arguments) for tool, arguments in WRITES}
        listed = {(tool, action) for tool in {tool for tool, _ in seen}
                  for action in mcp.TOOLS[tool][2].get("action", {}).get("enum", [None]) if action not in READS.get(tool, ())}
        self.assertEqual(listed, set(seen))  # a new action has to be tried here too
        named, tool = set(), None
        sentence = self.said(r"Without `confirm: true` only (.+?) answer a preview", PAGES["instances.md"])[1]
        for word in re.findall(r"`(\w+)`", sentence):
            tool, action = (word, None) if word in mcp.TOOLS else (tool, word)
            if action:
                named.add((tool, action))
        self.assertEqual(named, {call for call, did in seen.items() if did == "preview"})

    def test_a_deletion_is_told_with_its_confirmation(self):
        self.assertEqual(self.unconfirmed("delete_instance", {"paths": ["Workspace.Old", "Workspace.Older"]}), "refused")
        self.assertRegex(PAGES["instances.md"], r"`delete_instance` \([^)]*`confirm: true`\)")
        self.assertRegex(mcp.TOOLS["delete_instance"][1], "confirm is needed every time")

    def test_the_studio_page_names_calls_that_studio_call_holds_back(self):
        line = next(line for line in PAGES["studio.md"].split("\n") if "a top-level `confirm: true`" in line)
        names = {*re.findall(r"`(\w+_\w+)`", line), "run_plugin_action"}
        self.assertLessEqual({"close_place", "save_place", "start_stop_play"}, names)
        listed = [{"name": name, "inputSchema": {"properties": {"studio_id": {}}}} for name in (*names, "list_roblox_studios")]
        proxy = mock.Mock(**{"request.return_value": {"tools": listed}})
        self.game._studio, self.studio.side_effect, self.studio.return_value = proxy, None, proxy
        with mock.patch.object(mcp, "studio_healthy", return_value=True):
            for name in names:
                with self.subTest(tool=name):
                    self.assertEqual(self.unconfirmed("studio_call", {"tool": name, "arguments": {"studio_id": "s1"}}), "refused")
        self.assertEqual({call.args[0] for call in proxy.request.call_args_list}, {"tools/list"})

    def test_reading_a_cloud_task_does_not_run_its_script_again(self):
        self.assertIn("never with the script again", PAGES["instances.md"])
        task = "universes/9/places/1/luau-execution-session-tasks/9"
        self.assertEqual(self.unconfirmed("cloud_luau", {"task": task}), "preview")
        self.unconfirmed("cloud_luau", {"task": task, "script": CODE})
        self.assertEqual(self.sent, [])

    def test_a_preview_or_a_refusal_is_all_that_the_short_cloud_tool_gives_without_confirm(self):
        for tool, arguments in WRITES:
            if tool == "cloud_luau":
                continue
            action = ".".join(filter(None, (tool, arguments.get("action"))))
            with self.subTest(action=action):
                try:
                    self.assertNotEqual(self.unconfirmed("cloud", {**arguments, "action": action}), "sent")
                except ValueError as error:
                    self.assertRegex(str(error), "Nothing was sent")
                self.assertEqual(self.sent, [])

    def test_what_is_asked_each_time_is_what_the_tools_hold_back(self):
        for name, text in (("skill", CORE), ("long list", mcp.INSTRUCTIONS), ("short list", mcp_tools.INSTRUCTIONS),
                           ("mcp.md", (ROOT / "docs/mcp.md").read_text(encoding="utf-8"))):
            found = self.said(r"(?:Ask|is asked) \**each time(.+?)\. ", text)
            each, before = found[1], flat(text)[:found.start()]
            lasting = [part for part in before.split(". ") if "approval" in part or "permission" in part][-1]
            with self.subTest(text=name):
                self.assertIn("exact target", each)
                self.assertRegex(lasting, "connect.+sav")
                self.assertEqual({kind for kind in ASKED if kind not in each}, set())
                self.assertEqual({kind for kind in ASKED if kind in lasting}, set())
        for kind, calls in ASKED.items():
            for tool, arguments in calls:
                with self.subTest(kind=kind, tool=tool):
                    try:
                        self.assertNotEqual(self.unconfirmed(tool, arguments), "sent")
                    except ValueError as error:
                        self.assertIn("Nothing was sent", str(error))
        # save and live code have a line of their own, update a page, and pause_sync says it in its description.
        gated = {tool for tool, spec in mcp.TOOLS.items() if "confirm" in spec[2]}
        tried = {tool for calls in ASKED.values() for tool, _ in calls} | {"game_passes", "developer_products", "cloud_luau"}
        self.assertEqual(gated - tried, {"change", "finish", "live_luau", "pause_sync", "update"})


class SharedObserverTests(test_mcp_batch.ObserverCase):
    def setUp(self):
        super().setUp()
        self.stack = []
        self.game.live.side_effect = self.shared

    def shared(self, place, operation, **fields):
        """The observer has one list of undo steps, whoever sent the edit."""
        following = self.stack[-1] if self.stack else None
        if operation == "history":
            return {"undo": following, "redo": None}
        if operation == "undo":
            return {**test_mcp_batch.sent(None), "undone": self.stack.pop(), "next_undo": self.stack[-1] if self.stack else None}
        self.stack.append(f"set {fields['path']}")
        return test_mcp_batch.sent(fields["path"])

    def test_undo_is_told_as_the_undo_of_every_agent(self):
        """A text that offers undo either says whose steps they can be or names an undo of that call alone."""
        shared = r"(another|other|every|any) agent|whoever made|another call|no others|nothing else|does not reach"
        for agent in "AB":
            answer = self.call("set_properties", edits=[{"path": f"Workspace.{agent}{index}", "properties": {"Anchored": True}}
                                                        for index in (1, 2)])
        self.assertEqual(self.call("undo", action="history")["undo"], "set Workspace.B2")  # what A reads before it undoes
        self.call("undo")
        self.assertEqual(self.stack, ["set Workspace.A1", "set Workspace.A2", "set Workspace.B1"])
        page = next(line for line in PAGES["instances.md"].split("\n") if line.startswith("- `undo`"))
        for name, text in (("note", answer["note"]), ("tool", tool_texts.whole("undo", *mcp.TOOLS["undo"][1:])[0]), ("page", page),
                           ("short list", mcp_tools.SHORT["instances"][0])):
            with self.subTest(text=name):
                if name != "note" or "undo" in text:
                    self.assertRegex(text, shared)
                if name != "note":
                    self.assertRegex(text, "history|that call")

    def test_an_edit_that_left_is_never_told_to_go_again(self):
        answer = self.call("set_properties", path="Workspace.A", properties={"Anchored": True})
        self.assertIs(answer["delivery"]["retry_safe"], False)
        for name in ("set_properties", "create_instance", "clone_instance", "delete_instance", "live_luau", "undo"):
            self.assertFalse(mcp_transport.retry_safe(name, {}))
        for name, text in (("note", answer["note"]), ("tool", mcp.TOOLS["set_properties"][1]),
                           ("help", tool_texts.TEXTS["set_properties"]), ("live_luau", mcp.TOOLS["live_luau"][1]),
                           ("batch", mcp_batch.UNKNOWN_NOTE), ("page", PAGES["instances.md"]),
                           ("lost session", PAGES["recovery.md"].split("| `session_lost`")[1].split("\n")[0])):
            with self.subTest(text=name):
                self.assertRegex(flat(text), r"(do not|never|must not be) (repeat|send it)|Never send it|must not be repeated")


class SaveRuleTests(unittest.TestCase):
    def test_done_for_a_save_is_what_finish_calls_a_confirmed_save(self):
        """An agent without `finish` judges the answer of studio action=save by the sentence of the skill."""
        rule = re.search(r"`state` is ((?:`\w+`(?: or )?)+) without (.+?)\. ", CORE.split("6. **Save.**")[1])
        states = re.findall(r"\w+", rule[1].replace(" or ", " "))
        spoils = {name: json.loads(value) for name, value in re.findall(r"`(\w+): (\w+)`", rule[2])}
        base = {"place": "lobby", "state": "saved", "version": 12}
        receipts = [
            ({**base, "via": "studio-mcp"}, True), ({"place": "lobby", "state": "nothing_new", "via": "studio-mcp"}, True),
            ({**base, "via": "studio-mcp", "proof": "cloud_version_after_script_edit", "receipt_confirmed": False}, False),
            ({**base, "via": "file_menu", "previous_version": 11}, False),
            ({**base, "via": "autosave", "save_status": {"script_edits": "saved"}}, False),
            ({"place": "lobby", "state": "unconfirmed", "via": "studio-mcp"}, False),
            ({**base, "via": "team-create", "ok": True, "receipt_confirmed": True, "retryable": False, "safe_to_close": False,
              "instance_edits_verified": False}, True)]
        game = mock.Mock(root="disposable")
        for receipt, confirmed in receipts:
            with self.subTest(via=receipt["via"], state=receipt["state"]):
                answer = mcp.save_answer(game, "lobby", dict(receipt))
                done = answer["state"] in states and all(answer.get(name) is not value for name, value in spoils.items())
                self.assertEqual((done, finish.receipt_confirmed(answer, "lobby")), (confirmed, confirmed))


if __name__ == "__main__":
    unittest.main()
