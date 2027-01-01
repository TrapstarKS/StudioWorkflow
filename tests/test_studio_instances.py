"""The same Luau body as an embedded plugin function and as an execute_luau request."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from studioworkflow import mcp_route
from test_mcp_batch import FIXTURE, LUNE


@unittest.skipUnless(LUNE, "Lune is not installed")
class ExecutorTests(unittest.TestCase):
    TREE = {"Workspace": [
        {"name": "Door", "class": "Part", "attributes": {"Level": 1.23456, "Open": False}, "tags": ["Room"]},
        {"name": "Door", "class": "Part"},
        {"name": "Rig", "class": "Humanoid"},
        {"name": "Code", "class": "ModuleScript", "source": "return 1"},
    ]}
    SET = {"path": "Workspace.Door", "properties": {"Anchored": True}}

    def execute(self, op, fields, *, plugin=True, target="Edit", override=None, **options):
        if plugin:
            code = mcp_route.SCRIPT.read_text(encoding="utf-8")
            options["payload"] = mcp_route.studio_request(op, fields, 7) | (override or {})
        else:
            code = mcp_route.studio_code(op, fields, 7, target=target)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "request.json"
            path.write_text(json.dumps({"code": code, "tree": self.TREE, **options}), encoding="utf-8")
            done = subprocess.run([LUNE, "run", str(FIXTURE), str(path)], capture_output=True, text=True,
                                  encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        after = json.loads(done.stdout)
        self.children = after["tree"]["Workspace"]
        self.recordings = after["recordings"]
        if plugin:
            return after["reply"]
        self.assertTrue(after["reply"].startswith(mcp_route.MARK))
        return json.loads(after["reply"].removeprefix(mcp_route.MARK))

    def test_tree_budget_includes_the_ancestors_of_a_match(self):
        self.TREE = {"Workspace": [{"name": "Root", "class": "Folder", "children": self.TREE["Workspace"]}]}
        for plugin in (True, False):
            for limit in (1, 2):
                with self.subTest(plugin=plugin, limit=limit):
                    query = {"path": "Workspace", "depth": 4, "limit": limit}
                    reply = self.execute("tree", query, plugin=plugin)
                    self.assertTrue(reply["ok"], reply)
                    result = reply["result"]
                    self.assertTrue(result["truncated"])
                    self.assertEqual(len(result["items"]), 1)
                    self.assertEqual(len(result["items"][0].get("items", [])), limit - 1)

    def test_condition_uses_the_complete_displayed_value_including_false_and_rounded_numbers(self):
        names = ["Tags", "Attributes", "Anchored", "Size", "ClassName", "CFrame"]
        read = self.execute("get", {"path": "Workspace.Door", "properties": names})
        expected = read["result"]["properties"]
        self.assertEqual(set(expected), set(names))
        self.assertEqual(expected["Attributes"], {"Level": 1.235, "Open": False})
        self.assertEqual(expected["Tags"], ["Room"])
        for plugin in (True, False):
            with self.subTest(plugin=plugin):
                result = self.execute("set", dict(self.SET, if_properties=expected), plugin=plugin)
                self.assertTrue(result["ok"], result)
                self.assertEqual([item["anchored"] for item in self.children[:2]], [True, False])
                self.assertTrue(result["result"]["undo_step"])

    def test_a_missing_or_different_property_refuses_all_changes_without_echoing_its_value(self):
        for expected in ({"Attributes": {"Level": 1.235}}, {"Attributes": {"Level": 1.235, "Open": 0}},
                         {"Anchored": 0}, {"Tags": ["Room", "Other"]}, {"Missing": "private value"}):
            with self.subTest(expected=expected):
                reply = self.execute("set", dict(self.SET, if_properties=expected))
                self.assertFalse(reply["ok"])
                self.assertTrue(reply["restored"])
                self.assertIn("if_properties", reply["error"])
                self.assertNotIn("private value", reply["error"])
                self.assertFalse(self.children[0]["anchored"])
                self.assertEqual(self.recordings[0]["finish"], "Cancel")

    def test_a_condition_inside_a_batch_blocks_even_earlier_edits(self):
        fields = {"batch": [self.SET, dict(self.SET, if_properties={"Anchored": False})]}
        reply = self.execute("set", fields)
        self.assertTrue(reply["restored"])
        self.assertFalse(self.recordings)
        self.assertFalse(self.children[0]["anchored"])

    def test_clearing_a_single_attribute_and_replacing_tags_preserves_the_other_attributes(self):
        properties = {"Tags": ["New"], "Attributes": {"Level": None, "Weight": 10}}
        reply = self.execute("set", {"path": "Workspace.Door", "properties": properties}, metadata=True)
        self.assertTrue(reply["ok"], reply)
        self.assertFalse(reply["result"].get("unverified_properties"))
        self.assertEqual(self.children[0]["attributes"], {"Open": False, "Weight": 10})
        self.assertEqual(self.children[0]["tags"], ["New"])

    def test_a_malformed_clear_list_cannot_detach_an_instance(self):
        reply = self.execute("set", self.SET, override={"cleared": {"name": "Parent"}})
        self.assertTrue(reply["restored"])
        self.assertEqual(len(self.children), 4)
        self.assertFalse(self.children[0]["anchored"])

    def test_an_unavailable_recording_blocks_the_plugin_and_mcp_never_promises_undo(self):
        for recording in ("busy", "unavailable"):
            with self.subTest(recording=recording):
                reply = self.execute("set", self.SET, recording=recording)
                self.assertTrue(reply["restored"])
                self.assertFalse(self.children[0]["anchored"])
                reply = self.execute("set", self.SET, recording=recording, plugin=False)
                self.assertFalse(reply["result"]["undo_step"])
                self.assertTrue(self.children[0]["anchored"])

    def test_setting_an_existing_value_never_suggests_undoing_an_earlier_edit(self):
        same = {"path": "Workspace.Door", "properties": {"Anchored": False}}
        for fields in (same, {"batch": [same, same]}):
            with self.subTest(fields=fields):
                reply = self.execute("set", fields)
                self.assertFalse(reply["result"]["undo_step"])
                self.assertEqual(self.recordings[0]["finish"], "Cancel")

    def test_mcp_rechecks_edit_after_starting_and_does_not_claim_a_failed_commit(self):
        reply = self.execute("set", self.SET, recording="interrupted", plugin=False)
        self.assertTrue(reply["restored"])
        self.assertFalse(self.children[0]["anchored"])
        self.assertEqual(self.recordings[0]["finish"], "Cancel")
        reply = self.execute("set", self.SET, recording="broken", plugin=False)
        self.assertFalse(reply["ok"] or reply["restored"])
        self.assertTrue(self.children[0]["anchored"])

    def test_a_lost_lease_after_a_write_stops_the_batch_and_never_proves_restoration(self):
        expires = {"path": "Workspace.Rig", "properties": {"Expires": 2}}
        reply = self.execute("set", {"batch": [expires, self.SET]})
        self.assertFalse(reply["ok"] or reply["restored"])
        self.assertFalse(self.children[0]["anchored"])
        self.assertEqual(self.recordings[0]["finish"], "Cancel")

    def test_runtime_reads_only_on_the_named_model_and_never_writes(self):
        for runtime, other in (("Server", "Client"), ("Client", "Server")):
            with self.subTest(runtime=runtime):
                read = {"path": "Workspace.Door", "properties": ["Anchored"]}
                reply = self.execute("get", read, plugin=False, runtime=runtime, target=runtime)
                self.assertIs(reply["result"]["properties"]["Anchored"], False)
                self.assertFalse(self.execute("get", read, plugin=False, runtime=runtime, target=other)["ok"])
                self.assertFalse(self.execute("get", read, plugin=False, runtime=runtime)["ok"])
                self.assertFalse(self.execute("set", self.SET, plugin=False, runtime=runtime, target=runtime)["ok"])
                self.assertFalse(self.recordings)
                self.assertFalse(self.children[0]["anchored"])
        self.assertFalse(self.execute("set", self.SET, plugin=False, play=True)["ok"])
        self.assertFalse(self.recordings)

    def test_invalid_envelopes_cannot_select_a_write_or_delete_without_confirmation(self):
        for op, fields, override in (("set", self.SET, {"writes": False}), ("set", self.SET, {"place_id": "8"}),
                                     ("set", self.SET, {"datamodel_type": "Client"}),
                                     ("delete", {"path": "Workspace.Door"}, {"confirm": 1})):
            with self.subTest(override=override):
                reply = self.execute(op, fields, override=override)
                self.assertTrue(reply["restored"])
                self.assertFalse(self.recordings)
                self.assertFalse(self.children[0]["anchored"])
                self.assertEqual(len(self.children), 4)

    def test_a_long_place_number_must_match_every_digit(self):
        place = 125367368550847
        for intended in (place, place + 1):
            reply = self.execute("set", self.SET, place=place, override={"place_id": str(intended)})
            self.assertEqual(reply["ok"], intended == place)
            self.assertEqual(self.children[0]["anchored"], intended == place)

    def test_scripts_and_parents_cannot_be_cleared_or_changed_through_an_alias(self):
        edits = [{"path": "Workspace.Code", "properties": {name: value, "Name": "Changed"}}
                 for name, value in (("Source", None), ("source", "return 2"), ("Source\0", "return 3"),
                                     ("ScriptGuid", "new"), ("LinkedSource", None), ("parent", None),
                                     ("Parent", None), ("Parent", "game"))]
        reply = self.execute("set", {"batch": edits})
        self.assertEqual([item["restored"] for item in reply["result"]["results"]], [True] * len(edits))
        self.assertEqual((self.children[3]["source"], self.children[3]["name"]), ("return 1", "Code"))

    def test_a_script_created_by_apply_can_set_its_initial_source_and_run_context(self):
        fields = {"class": "Script", "name": "New", "parent": "Workspace", "source": "return 7",
                  "properties": {"RunContext": "Server"}}
        reply = self.execute("create", fields)
        self.assertTrue(reply["ok"], reply)
        self.assertFalse(reply["result"].get("unverified_properties"))
        self.assertEqual((self.children[-1]["name"], self.children[-1]["source"]), ("New", "return 7"))

    def test_readback_checks_instance_identity_and_exact_rollback_even_when_numbers_are_close(self):
        fields = {"path": "Workspace.Rig", "properties": {"IgnoredReference": "Workspace.Door~2", "Almost": 6000000}}
        reply = self.execute("set", fields, reference=True)
        self.assertCountEqual(reply["result"]["unverified_properties"], ["IgnoredReference", "Almost"])
        reply = self.execute("set", {"path": "Workspace.Rig", "properties": {"Almost": 5}})
        self.assertFalse(reply["ok"] or reply["restored"])

    def test_clone_preserves_the_tree_and_names_both_siblings_after_parenting(self):
        leaf = {"class": "Part", "name": "Leaf", "tags": ["Marked"], "attributes": {"Count": 2}}
        model = {"class": "Model", "name": "Model", "children": [leaf]}
        self.TREE = {"Workspace": [{"class": "Folder", "name": "Kit", "children": [model, leaf]}]}
        for plugin in (True, False):
            with self.subTest(plugin=plugin):
                reply = self.execute("clone", {"path": "Workspace.Kit", "confirm": True}, plugin=plugin, metadata=True)
                self.assertTrue(reply["ok"], reply)
                self.assertEqual(reply["result"], {
                    "path": "Workspace.Kit~2", "path_segments": ["Workspace", "Kit~2"],
                    "cloned_from": "Workspace.Kit~1", "cloned_from_segments": ["Workspace", "Kit~1"],
                    "children": 2, "descendants": 3, "name": "Kit", "class": "Folder", "undo_step": True,
                })
                original, copy = self.children
                self.assertEqual(original, copy)
                self.assertEqual(copy["children"][0]["children"][0]["tags"], ["Marked"])
                self.assertEqual(self.recordings, [{"name": "StudioWorkflow clone", "finish": "Commit"}])

    def test_clone_uses_the_named_duplicate_and_reports_literal_dots_in_paths(self):
        reply = self.execute("clone", {"path": "Workspace.Door~2", "name": "Copy", "confirm": True}, metadata=True)
        self.assertEqual(reply["result"]["cloned_from"], "Workspace.Door~2")
        self.assertFalse(self.children[-1]["tags"])
        self.TREE = {"Workspace": [{"class": "Part", "name": "A.B"}, {"class": "Folder", "name": "A"}]}
        found = self.execute("find", {"name": "A.B"})["result"]["results"][0]
        self.assertEqual(found["path_segments"], ["Workspace", "A.B"])
        reply = self.execute("clone", {"path": found["path_segments"], "parent": "Workspace.A",
                                       "name": "B", "confirm": True})
        result = reply["result"]
        self.assertEqual(result["path"], result["cloned_from"])
        self.assertEqual(result["path_segments"], ["Workspace", "A", "B"])
        self.assertEqual(result["cloned_from_segments"], ["Workspace", "A.B"])
        self.assertEqual(self.children[1]["children"][0]["name"], "B")

    def test_clone_refuses_the_wrong_scope_before_touching_the_tree(self):
        self.TREE = {"Workspace": [{"name": "Kit", "class": "Folder",
                                    "children": [{"name": "Child", "class": "Part"}]}],
                     "CoreGui": [{"name": "Private", "class": "Frame"}]}
        clone = {"path": "Workspace.Kit", "confirm": True}
        for update in ({"path": "Workspace"}, {"path": "game"}, {"path": "CoreGui.Private"}, {"parent": "game"},
                       {"parent": "CoreGui"}, {"parent": "Workspace.Kit"}, {"parent": "Workspace.Kit.Child"},
                       {"confirm": 1}, {"properties": {}}, {"name": ""}, {"name": "bad\0name"}, {"source": "code"}):
            with self.subTest(update=update):
                reply = self.execute("clone", clone | update)
                self.assertTrue(reply["restored"], reply)
                self.assertEqual(len(self.children), 1)
                self.assertEqual(len(self.children[0]["children"]), 1)
        self.assertTrue(self.execute("clone", {"batch": [clone]}, override={"confirm": True})["restored"])
        self.assertTrue(self.execute("clone", clone, plugin=False, runtime="Server", target="Server")["restored"])
        self.assertFalse(self.recordings)

    def test_clone_refuses_any_non_archivable_descendant(self):
        leaf = {"class": "Part", "name": "Hidden", "archivable": False}
        for item in (leaf, {"class": "Folder", "name": "Kit", "children": [leaf]}):
            self.TREE = {"Workspace": [item]}
            reply = self.execute("clone", {"path": "Workspace." + item["name"], "confirm": True})
            self.assertIn("Archivable", reply["error"])
            self.assertTrue(reply["restored"])
            self.assertEqual(len(self.children), 1)

    def test_clone_refuses_an_unsaved_editor_or_reused_script_identity_without_exposing_source(self):
        guid = "{12345678-1234-1234-1234-123456789abc}"
        script = {"name": "Logic", "class": "ModuleScript", "source": "return 'private source'"}
        # Lune's native clone keeps the ScriptGuid. The plugin lifecycle fixture also models a fresh one.
        for extra, reason in (({"guid": guid, "editor": "private draft"}, "editor"), ({"guid": guid}, "ScriptGuid"),
                              ({}, "ScriptGuid")):
            self.TREE = {"Workspace": [{"class": "Folder", "name": "Kit", "children": [script | extra]}]}
            reply = self.execute("clone", {"path": "Workspace.Kit", "confirm": True})
            self.assertIn(reason, reply["error"])
            self.assertNotIn("private", reply["error"])
            self.assertNotIn(guid, reply["error"])
            self.assertTrue(reply["restored"])
            self.assertEqual(len(self.children), 1)
            self.assertEqual(self.recordings[0]["finish"], "Cancel")

    def test_clone_checks_children_after_parenting_and_reports_ones_that_escaped_cleanup(self):
        self.TREE = {"Workspace": [{"name": "Kit", "class": "Folder",
                                    "children": [{"name": "Leaf", "class": "Part"}]}]}
        for mode, restored in (("detach", True), ("move", False)):
            reply = self.execute("clone", {"path": "Workspace.Kit", "confirm": True}, onAttach=mode)
            self.assertFalse(reply["ok"])
            self.assertIs(reply["restored"], restored)
            self.assertEqual([item["name"] for item in self.children], ["Kit"] if restored else ["Kit", "Leaf"])
            self.assertEqual(self.recordings[0]["finish"], "Cancel")

    def test_clone_cannot_report_a_path_when_the_destination_left_the_place(self):
        self.TREE = {"Workspace": [{"name": "Kit", "class": "Folder"}, {"name": "Target", "class": "Folder"}]}
        reply = self.execute("clone", {"path": "Workspace.Kit", "parent": "Workspace.Target", "confirm": True},
                             onAttach="detachTarget")
        self.assertFalse(reply["ok"] or reply["restored"])
        self.assertIn("left the place", reply["error"])
        self.assertEqual(self.recordings[0]["finish"], "Cancel")
