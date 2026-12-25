"""What a model reads: the list of tools, the long texts behind help, and the short form of the answers."""

import copy
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import mcp, mcp_brief, replication, tool_texts


def size(value):
    return len(mcp.compact_json(value))


def ask(name, game=None, /, **arguments):
    reply = mcp.handle(game, {"method": "tools/call", "params": {"name": name, "arguments": arguments}})
    text = reply["content"][0]["text"]
    if reply.get("isError"):
        raise AssertionError(text)
    return json.loads(text)


class ToolListTests(unittest.TestCase):
    def setUp(self):
        self.listed = {tool["name"]: tool for tool in mcp.handle(None, {"method": "tools/list"})["tools"]}

    def test_the_list_stays_small(self):
        self.assertLess(size(self.listed["play_test"]), 7_000)
        self.assertLess(size(list(self.listed.values())), 45_000)

    def test_help_is_listed_and_has_what_the_list_left_out(self):
        self.assertIn("help", self.listed)
        for name, long in tool_texts.TEXTS.items():
            with self.subTest(tool=name):
                answer = ask("help", topic=name)
                self.assertEqual(answer["text"], long)
                self.assertGreater(len(long), len(self.listed[name]["description"]))
                self.assertEqual(set(answer["fields"]), set(mcp.TOOLS[name][2]))
        self.assertIn("each edit of a list is one step", ask("help", topic="undo")["text"])
        for name in ("play_test", "studio"):
            self.assertIn(f"help topic={name}", self.listed[name]["description"])

    def test_each_long_field_belongs_to_its_tool(self):
        for name, fields in tool_texts.FIELDS.items():
            with self.subTest(tool=name):
                self.assertLessEqual(set(fields), set(mcp.TOOLS[name][2]))
                answered = ask("help", topic=name)["fields"]
                for field, text in fields.items():
                    self.assertEqual(answered[field]["description"], text)
                    short = mcp.TOOLS[name][2][field]
                    self.assertEqual({**answered[field], "description": None}, {**short, "description": None})
        said = tool_texts.FIELDS["play_test"]["replication"]
        self.assertIn(f"1 to {replication.MAX_STEPS} steps", said)

    def test_a_default_that_changes_the_result_is_in_the_list_itself(self):
        said = {("play_test", "mode"): "focus-only captures default to edit", ("play_test", "on"): "default server",
                ("play_test", "device"): "[portrait]", ("read_script", "paths"): "{path, start, lines}"}
        for (name, field), text in said.items():
            with self.subTest(tool=name, field=field):
                self.assertIn(text, self.listed[name]["inputSchema"]["properties"][field]["description"])

    def test_the_rules_that_keep_a_place_safe_are_in_the_list_itself(self):
        rules = {
            "connect": ("Never use take_over", "Leave active Play running"),
            "studio": ("Keep Play running", "separate user approval", "both save and close", "never force a quit",
                       "Never save or close during Play", "do not ask again", "never publishes"),
            "studio_call": ("Never replay an unconfirmed action", "separate user approval and confirm=true",
                            "Never save or close during Play", "Re-list sessions after transitions"),
            "set_properties": ("do not repeat the call",), "live_luau": ("must not be repeated", "confirm"),
            "delete_instance": ("confirm is needed every time",), "apply": ("never repeat", "do not apply again"),
            "change": ("requires separate approval and confirm=true", "Never publishes"),
            "update": ("after explicit approval", "Leave active Play running"),
            "wait_synced": ("Only in_sync and applied mean the place has the file", "never reconnects or takes over"),
            "play_test": ("never saves or publishes", "disposable"), "seed_assets": ("no access",),
            "status": ("does not identify the Edit owner",), "changes": ("An empty list proves no file either",),
        }
        for name, phrases in rules.items():
            for phrase in phrases:
                with self.subTest(tool=name, phrase=phrase):
                    self.assertIn(phrase, self.listed[name]["description"])
        for name, tool in self.listed.items():
            if "confirm" in tool["inputSchema"]["properties"] and name != "update":
                self.assertIn("only when the user asked", tool["inputSchema"]["properties"]["confirm"]["description"])


BINARY = {"path": "C:/game/bin/play_test.exe", "source": "prebuilt", "stale": False, "available": True, "mtime": 1.0,
          "age_seconds": 9, "sha256": "a" * 64, "reason": "verified_package"}
STATUS = {
    "version": "1.0.0",
    "versions": {"loaded": "1.0.0", "installed": "1.0.0", "bridge": "1.0.0", "loaded_fingerprint": "b" * 12,
                 "restart_required": False},
    "supervisor": {"state": "recent", "age_seconds": 0, "pid": 7}, "bridge_running": True,
    "places": {"lobby": {"place_id": 1, "connection": "none", "sync": {"state": "offline"}, "sync_issues": [],
                         "next": "Call connect."}},
    "binaries": {"play_test": BINARY, "studioworkflow-tc": BINARY},
    "encoder": {"found": True, "source": "PATH", "status": "found"},
    "startup": {"path": None, "configured": False}}


class StatusTests(unittest.TestCase):
    def answer(self, value, **arguments):
        with mock.patch.object(mcp, "call_tool", return_value=copy.deepcopy(value)):
            return ask("status", **arguments)

    def test_a_healthy_status_keeps_the_places_and_names_the_rest(self):
        short = self.answer(STATUS)
        self.assertEqual({key: short[key] for key in ("version", "bridge_running", "places")},
                         {key: STATUS[key] for key in ("version", "bridge_running", "places")})
        self.assertEqual(short["more"], "mode=full: versions, supervisor, binaries, encoder, startup")
        self.assertLess(size(short) * 2, size(STATUS))
        self.assertEqual(self.answer(STATUS, mode="full"), STATUS)

    def test_what_is_wrong_is_never_left_out(self):
        wrong = copy.deepcopy(STATUS)
        wrong["warnings"] = ["play_test is stale."]
        wrong["versions"]["bridge"] = "0.9.0"
        wrong["supervisor"] = {"state": "stale", "age_seconds": 90}
        said = {"path": BINARY["path"], "source": "workspace", "stale": True, "available": True,
                "reason": "changed_source", "action": "Use update with binaries=true."}
        wrong["binaries"]["play_test"] = {**BINARY, **said}
        wrong["encoder"] = {"found": False, "status": "missing"}
        wrong["startup"] = {"path": None, "warning": "old launcher"}
        short = self.answer(wrong)
        for key in ("warnings", "versions", "supervisor", "encoder", "startup"):
            self.assertEqual(short[key], wrong[key])
        self.assertEqual(short["binaries"], {"play_test": said})
        self.assertNotIn("more", short)
        wrong["encoder"] = {"found": True, "source": "PATH", "status": "found", "video_ffmpeg": "ignored"}
        self.assertEqual(self.answer(wrong)["encoder"], wrong["encoder"])

    def test_unknown_staleness_and_a_required_restart_are_shown(self):
        odd = copy.deepcopy(STATUS)
        odd["binaries"]["play_test"]["stale"] = None
        odd["versions"]["restart_required"] = True
        short = self.answer(odd)
        self.assertIn("play_test", short["binaries"])
        self.assertIn("versions", short)

    def test_each_project_of_a_catalog_is_short_too(self):
        catalog = {"catalog": "C:/games", "projects": {"one": STATUS, "two": {"error": "ToolError: gone"}}}
        short = self.answer(catalog)
        self.assertEqual((short["catalog"], short["projects"]["two"]), ("C:/games", {"error": "ToolError: gone"}))
        self.assertEqual(short["projects"]["one"], self.answer(STATUS))
        self.assertEqual(self.answer(catalog, mode="full"), catalog)


class VerifyTests(unittest.TestCase):
    def verify(self, groups=(), **found):
        value = {"place": "lobby", "state": "ready", "inventory": {"state": "current", "age_seconds": 1},
                 "in_sync": not found, "scripts": 9, "matching": 9, "note": "How to read it.", "category_note": "Location.",
                 "guid_identified_scripts": 9, "ambiguous": list(groups), "ambiguous_groups": len(groups),
                 "ambiguous_scripts": len(groups), "ambiguous_by_category": {
                     name: {"groups": sum(group["category"] == name for group in groups), "scripts": 1}
                     for name in ("active_code", "storage", "other")}}
        for name in ("differing", "line_endings_only", "local_only", "missing_local"):
            value[name] = found.get(name, [])
            value[f"{name}_count"] = len(value[name])
        return value

    def answer(self, value, **arguments):
        with mock.patch.object(mcp, "call_tool", return_value=copy.deepcopy(value)):
            return ask("verify_sync", **arguments)

    def test_a_place_in_sync_answers_with_the_counts(self):
        short = self.answer(self.verify())
        self.assertEqual(short, {"place": "lobby", "state": "ready", "inventory": {"state": "current", "age_seconds": 1},
                                 "in_sync": True, "scripts": 9, "matching": 9, "differing_count": 0,
                                 "line_endings_only_count": 0, "local_only_count": 0, "missing_local_count": 0,
                                 "guid_identified_scripts": 9})

    def test_a_difference_comes_whole_with_the_note(self):
        rows = [{"path": "A.luau", "sync": "blocked", "detail": "conflict"}]
        short = self.answer(self.verify(differing=rows, local_only=["B.luau"]))
        self.assertEqual((short["in_sync"], short["differing"], short["local_only"], short["note"]),
                         (False, rows, ["B.luau"], "How to read it."))

    def test_same_named_siblings_say_once_what_to_do(self):
        groups = [{"name": f"Module{index}", "parent": "ServerStorage/Old", "category": "storage", "script_count": 1,
                   "scripts": [f"ServerStorage/Old/Module{index}~2.luau"], "suggestion": "Rename the siblings " * 8}
                  for index in range(12)]
        groups.append({**groups[0], "name": "Main", "parent": "ServerScriptService", "category": "active_code"})
        value = self.verify(groups)
        short = self.answer(value)
        self.assertEqual(short["ambiguous"], [{"parent": "ServerScriptService", "name": "Main", "script_count": 1}])
        self.assertEqual((short["ambiguous_groups"], set(short["ambiguous_by_category"])), (13, {"active_code", "storage"}))
        self.assertIn("rename them in Studio", short["ambiguous_note"])
        self.assertLess(size(short) * 4, size(value))
        self.assertEqual(self.answer(value, full=True), value)

    def test_same_named_siblings_beyond_the_limit_are_told(self):
        group = {"name": "Main", "parent": "ServerScriptService", "category": "active_code", "script_count": 2,
                 "scripts": []}
        whole = self.answer(self.verify([group] * 20))
        self.assertIn("full=true lists all", whole["ambiguous_note"])
        self.assertNotIn("cut", whole["ambiguous_note"])
        cut = self.verify([group] * 64)
        cut["ambiguous"] = cut["ambiguous"][:20]
        self.assertIn("cut by limit", self.answer(cut)["ambiguous_note"])
        self.assertIn("full=true limit=64 lists all", self.answer(cut)["ambiguous_note"])

    def test_full_goes_through_the_real_call(self):
        value = self.verify()
        game = SimpleNamespace(place=lambda name: "lobby", cli=lambda *arguments: copy.deepcopy(value),
                               root=Path("game"), config={"places": {"lobby": {"place_id": 1}}})
        self.assertEqual(ask("verify_sync", game, full=True), value)
        self.assertNotIn("category_note", ask("verify_sync", game))
        with self.assertRaisesRegex(AssertionError, "full must be a boolean"):
            ask("verify_sync", game, full="true")


class ListedAnswerTests(unittest.TestCase):
    def answer(self, name, value, **arguments):
        with mock.patch.object(mcp, "call_tool", return_value=copy.deepcopy(value)):
            return ask(name, **arguments)

    def test_a_studio_tool_keeps_its_fields_without_the_long_enum(self):
        keys = [f"Key{index}" for index in range(250)]
        tool = {"name": "press", "title": "Press", "description": "Sends keys. " * 30,
                "inputSchema": {"type": "object", "required": ["key"], "properties": {
                    "key": {"type": "string", "enum": keys}, "mode": {"type": "string", "enum": ["down", "up"]}}},
                "annotations": {"title": "Press", "readOnlyHint": False, "destructiveHint": False}}
        short = self.answer("studio_tools", {"tools": [tool]}, tool="press")["tools"][0]
        self.assertEqual(set(short), {"name", "description", "inputSchema"})
        self.assertEqual(short["description"], tool["description"])
        self.assertEqual(short["inputSchema"]["required"], ["key"])
        self.assertEqual(short["inputSchema"]["properties"]["mode"], tool["inputSchema"]["properties"]["mode"])
        self.assertIn("250 names, such as Key0", short["inputSchema"]["properties"]["key"]["values"])
        self.assertEqual(self.answer("studio_tools", {"tools": [tool]}, tool="press", full=True)["tools"], [tool])
        harmful = {**tool, "annotations": {"destructiveHint": True}}
        self.assertTrue(self.answer("studio_tools", {"tools": [harmful]}, tool="press")["tools"][0]["annotations"]
                        ["destructiveHint"])
        listed = self.answer("studio_tools", {"tools": [{"name": "press", "description": tool["description"],
                                                         "arguments": ["key"]}]})["tools"][0]
        self.assertLessEqual(len(listed["description"]), mcp_brief.SHOWN_TEXT)
        self.assertEqual(listed["arguments"], ["key"])
        self.assertEqual(self.answer("studio_tools", {"tools": ["press"]}, names_only=True), {"tools": ["press"]})

    def test_a_list_of_products_has_what_tells_them_apart(self):
        row = {"productId": 5, "name": "Crate", "description": "Long text " * 9, "iconImageAssetId": 8, "universeId": 3,
               "isForSale": True, "priceInformation": {"defaultPriceInRobux": 39, "enabledFeatures": []},
               "isImmutable": False, "createdTimestamp": "2026-01-01T00:00:00Z", "isManagedPricingEnabled": False}
        value = {"developerProducts": [row] * 40, "nextPageToken": "next"}
        short = self.answer("developer_products", value)
        self.assertEqual(short["developerProducts"][0], {"productId": 5, "name": "Crate", "isForSale": True,
                                                         "priceInformation": {"defaultPriceInRobux": 39},
                                                         "iconImageAssetId": 8})
        self.assertEqual((len(short["developerProducts"]), short["nextPageToken"]), (40, "next"))
        self.assertLess(size(short) * 2, size(value))
        self.assertEqual(self.answer("developer_products", value, full=True), value)
        fixed = self.answer("developer_products", {"developerProducts": [{**row, "isImmutable": True}]})
        self.assertIs(fixed["developerProducts"][0]["isImmutable"], True)
        # The note says that only the description and the dates are left out.
        on_trial = {"gamePassId": 6, "name": "Pass", "isTrialEnabled": True, "newField": "x"}
        self.assertEqual(self.answer("game_passes", {"gamePasses": [on_trial]})["gamePasses"], [on_trial])
        plain = self.answer("game_passes", {"gamePasses": [{**on_trial, "isTrialEnabled": False}]})["gamePasses"][0]
        self.assertNotIn("isTrialEnabled", plain)
        self.assertEqual(self.answer("developer_products", row, action="get", id="5"), row)
        changed = {"updated": True, "current": row}
        self.assertEqual(self.answer("developer_products", changed, action="update", id="5", price=39), changed)

    def test_the_tree_names_a_path_only_where_it_cannot_be_derived(self):
        tree = {"path": "Workspace", "class": "Workspace", "source": "observer", "age_seconds": 0, "items": [
            {"name": "Map", "class": "Folder", "path": "Workspace.Map", "children": 2, "items": [
                {"name": "Door", "class": "Part", "path": "Workspace.Map.Door", "children": 0},
                {"name": "Door", "class": "Part", "path": "Workspace.Map.Door~2", "children": 3}]}], "truncated": False}
        short = self.answer("explorer", tree)
        self.assertEqual((short["path"], short["source"], short["age_seconds"], short["truncated"]),
                         ("Workspace", "observer", 0, False))
        folder = short["items"][0]
        self.assertEqual((set(folder), folder["children"]), ({"name", "class", "children", "items"}, 2))
        self.assertEqual(folder["items"], [{"name": "Door", "class": "Part"},
                                           {"name": "Door", "class": "Part", "path": "Workspace.Map.Door~2", "children": 3}])
        self.assertEqual(self.answer("explorer", tree, full=True), tree)

    def test_the_note_of_a_sent_edit_is_short(self):
        # It comes with every edit of a session.
        note = mcp.DELIVERY_NOTES["sent"]
        self.assertLess(len(note), 260)
        for said in ("no failure", "Read it back", "do not repeat the call", "studio action=saved"):
            self.assertIn(said, note)

    def test_a_shape_that_nobody_expects_passes_through(self):
        for name in mcp_brief.SHORT:
            for value in ({"error": "x"}, {"tools": None, "places": [], "in_sync": True, "ambiguous": [None],
                                           "developerProducts": [None], "gamePasses": 3, "items": [None]}):
                with self.subTest(tool=name, value=value):
                    self.assertIsInstance(mcp_brief.shorten(name, {}, copy.deepcopy(value)), dict)
        self.assertEqual(mcp_brief.shorten("wait_synced", {}, {"files": []}), {"files": []})


if __name__ == "__main__":
    unittest.main()
