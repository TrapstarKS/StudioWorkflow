"""Several instances in one call, through a simulated observer, a simulated Studio and a saved copy."""

import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error

from studioworkflow import edit_owner, mcp, mcp_batch, mcp_jobs, mcp_route
import test_new_scripts
from test_mcp_route import PART, RouteCase, refused


FIXTURE = Path(__file__).with_name("studio_instances.luau")
LUNE = shutil.which("lune")


def sent(path, **more):
    return {"ok": False, "path": path, "local_ok": True, "server_confirmed": False, "save_confirmed": False,
            "warnings": ["Delivery and save are unconfirmed. Inspect server state before any retry."],
            "delivery": {"status": "unconfirmed", "batches": [{"batch": 1}], "retry_safe": False}, **more}


def lost():
    error = mcp.ToolError("observer API unreachable")
    error.__cause__ = ConnectionResetError()
    return error


def statuses(answer):
    return [result["status"] for result in answer["results"]]


class ObserverCase(RouteCase):
    """game.live answers from `self.answers`, by the path or name asked, and keeps every request."""

    def setUp(self):
        super().setUp()
        self.asked, self.answers = [], {}
        self.game.live.side_effect = self.live

    def live(self, place, operation, **fields):
        self.asked.append((operation, fields))
        key = fields.get("path") or fields.get("name")
        answer = self.answers.get(key, None)
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return answer
        if operation == "get":
            return {**PART, "path": key, "properties": {"Anchored": True}}
        if operation == "delete":
            return sent(None, deleted=key, descendants=2)
        parent = fields.get("parent")
        return sent(key if operation == "set" else
                    ".".join([parent] if isinstance(parent, str) else parent) + f".{fields['name']}")

    def paths(self):
        return [fields.get("path") or fields.get("name") for _, fields in self.asked]


class ObserverEditTests(ObserverCase):
    EDITS = [{"path": f"Workspace.{name}", "properties": {"Anchored": True}} for name in "ABC"]

    def test_edits_leave_once_each_in_order_with_a_short_result_for_each(self):
        answer = self.call("set_properties", edits=self.EDITS)
        self.assertEqual(self.paths(), ["Workspace.A", "Workspace.B", "Workspace.C"])
        self.assertEqual(answer["results"], [{"status": "sent", "path": f"Workspace.{name}"} for name in "ABC"])
        self.assertEqual((answer["source"], answer["delivery"], answer["counts"], answer["ok"]),
                         ("observer", {"status": "sent", "retry_safe": False}, {"sent": 3}, False))
        self.assertNotIn("code", answer)
        self.assertIn((str(self.game.root), "main"), mcp.LIVE_EDITS)
        self.assertEqual(self.game.window.sent, [])

    def test_a_refused_edit_changes_nothing_and_the_others_still_go(self):
        self.answers["Workspace.B"] = refused('Workspace has no child named "B" Observer elapsed: 3 ms.')
        answer = self.call("set_properties", edits=self.EDITS)
        self.assertEqual(statuses(answer), ["sent", "refused", "sent"])
        self.assertEqual(answer["results"][1]["error"], 'Workspace has no child named "B"')
        self.assertEqual(answer["delivery"]["status"], "partial")

    def test_nothing_leaves_after_an_edit_whose_result_is_unknown(self):
        for error in (lost(), refused("Observer queue or operation timed out", 504), KeyError("surprise")):
            with self.subTest(error=str(error)):
                self.asked.clear()
                self.answers["Workspace.B"] = error
                response = mcp.handle(self.game, {"method": "tools/call", "params": {
                    "name": "set_properties", "arguments": {"edits": self.EDITS}}})
                answer = json.loads(response["content"][0]["text"])
                self.assertIs(response["isError"], True)
                self.assertEqual(self.paths(), ["Workspace.A", "Workspace.B"])
                self.assertEqual(statuses(answer), ["sent", "unknown", "not_sent"])
                self.assertEqual((answer["code"], answer["delivery"]["status"]), ("delivery_unknown", "unknown"))

    def test_an_edit_that_never_left_ends_the_list_as_not_sent(self):
        for error in (refused("Observer queue timed out.", 503), mcp.NotLive("state: stopped"),
                      mcp.ToolError("owner changed. Nothing was sent.")):
            with self.subTest(error=str(error)):
                self.asked.clear()
                self.answers["Workspace.B"] = error
                answer = self.call("set_properties", edits=self.EDITS)
                self.assertEqual(self.paths(), ["Workspace.A", "Workspace.B"])
                self.assertEqual(statuses(answer), ["sent", "not_sent", "not_sent"])
                self.assertIn(str(error)[:20], answer["stopped"])
        self.assertEqual(self.game.window.sent, [])  # an observer that leaves in the middle gives nothing to Studio

    def test_a_first_edit_that_never_left_is_an_error_like_in_a_call_with_one(self):
        self.answers["Workspace.A"] = refused("Observer queue timed out.", 503)
        with self.assertRaisesRegex(mcp.ToolError, "queue timed out"):
            self.call("set_properties", edits=self.EDITS)
        self.assertEqual(self.paths(), ["Workspace.A"])

    def test_a_session_that_ends_and_a_late_call_leave_the_rest_unsent(self):
        ended = sent("Workspace.B")
        said = {"not_left": ["set Workspace.B.Size"], "first_error": {"target": "Workspace.B", "reason": "x"}}
        ended["delivery"].update(status="session_ended", end_reason="timeout",
                                 batches=[{"batch": 1, "queued": 2, "left": 1, **said}])
        self.answers["Workspace.B"] = ended
        answer = self.call("set_properties", edits=self.EDITS)
        self.assertEqual(statuses(answer), ["sent", "session_ended", "not_sent"])
        self.assertEqual(answer["results"][1], {"status": "session_ended", "path": "Workspace.B",
                                                "end_reason": "timeout", **said})
        self.asked.clear()
        with mock.patch.object(mcp_route, "BATCH_SECONDS", 0):
            answer = self.call("set_properties", edits=self.EDITS)
        self.assertEqual((statuses(answer), len(self.asked)), (["sent", "not_sent", "not_sent"], 1))

    def test_an_edit_that_is_still_leaving_is_not_called_sent(self):
        late = sent("Workspace.B")
        late["delivery"]["batches"] = [{"batch": 1, "queued": 90, "left": 64}]
        self.answers["Workspace.B"] = late
        answer = self.call("set_properties", edits=self.EDITS)
        self.assertEqual(statuses(answer), ["sent", "unconfirmed", "sent"])
        self.assertEqual(answer["delivery"]["status"], "partial")
        self.assertIn("observer.copy.outgoing", answer["note"])

    def test_a_cancelled_call_sends_nothing_more(self):
        with mock.patch.object(self.game, "live", side_effect=[
                sent("Workspace.A"), edit_owner.refusal(None, mcp.ToolError, code="cancelled", note=mcp_route.NOT_SENT)]):
            answer = self.call("set_properties", edits=self.EDITS)
        self.assertEqual(statuses(answer), ["sent", "not_sent", "not_sent"])
        self.assertIn("cancelled", answer["stopped"])

    def test_what_stands_beside_edits_is_the_default_of_each(self):
        self.call("set_properties", properties={"AutoLocalize": False},
                  edits=[{"path": "StarterGui.A"}, {"path": "StarterGui.B", "properties": {"AutoLocalize": True}}])
        self.assertEqual([fields["properties"] for _, fields in self.asked], [{"AutoLocalize": False}, {"AutoLocalize": True}])

    def test_a_wrong_list_sends_nothing(self):
        cases = (([], "list of 1 to 100"), ([{}] * 101, "list of 1 to 100"), (["Workspace.A"], "list of 1 to 100"),
                 ([self.EDITS[0], {"path": "Workspace.B"}], r"edits\[1\] needs properties"),
                 ([{"path": "Workspace.B", "properties": {}, "Anchored": True}], "unknown fields: Anchored"),
                 ([{"path": 3, "properties": {}}], r"edits\[0\].path is not valid"),
                 ([{"path": "A", "properties": {"Name": "x" * mcp_batch.MAX_CHARS}}], "Split it"))
        for edits, text in cases:
            with self.subTest(text=text), self.assertRaisesRegex(mcp.ToolError, f"{text}.*Nothing was sent"):
                self.call("set_properties", edits=edits)
        with self.assertRaisesRegex(mcp.ToolError, "path goes inside each of edits.*Nothing was sent"):
            self.call("set_properties", path="Workspace.A", edits=self.EDITS)
        self.assertEqual(self.asked, [])

    def test_a_rename_before_an_edit_whose_path_it_changes_is_refused(self):
        def edit(path, **properties):
            return {"path": path, "properties": properties}

        wrong = ([edit("Workspace.Door~1", Name="A"), edit("Workspace.Door~2", Name="B")],
                 [edit("Workspace.Door", Name="A"), edit("Workspace.Door", Anchored=True)],
                 [edit("Workspace.Map", Parent="ServerStorage"), edit("Workspace.Map.Door", Anchored=True)],
                 [edit("Workspace.Old", Name="New"), edit("game.Workspace.New.Door", Anchored=True)],
                 [edit("Workspace.A", Name="B"), edit("Workspace.C", Parent="Workspace.A")],
                 [edit("Workspace.Kit.A", Name="B"), edit("Workspace.Kit", PrimaryPart="Workspace.Kit.A")],
                 [edit("Workspace.A", Parent="Lighting"), edit("Workspace.Weld", Part0=["Workspace", "A"])])
        for edits in wrong:
            with self.subTest(edits=edits), self.assertRaisesRegex(mcp.ToolError, "last.*Nothing was sent"):
                self.call("set_properties", edits=edits)
        self.assertEqual(self.asked, [])
        self.call("set_properties", edits=[edit("Workspace.Door~2", Name="B"), edit("Workspace.Door~1", Name="A"),
                                           edit("Workspace.Doors", Anchored=True)])
        self.assertEqual(len(self.asked), 3)

    def test_a_path_that_a_later_rename_changed_is_marked(self):
        self.answers["Workspace.Door~3"] = sent("Workspace.Gate")
        self.answers["Workspace.Door~2"] = sent("Workspace.Gate~1")
        answer = self.call("set_properties", edits=[
            {"path": "Workspace.Lamp", "properties": {"Anchored": True}},
            {"path": "Workspace.Door~3", "properties": {"Name": "Gate"}},
            {"path": "Workspace.Door~2", "properties": {"Name": "Gate"}}])
        self.assertEqual([result.get("path_changed") for result in answer["results"]], [None, True, None])
        self.assertIn("find those instances again", answer["note"])

    def test_a_refused_edit_whose_path_means_another_instance_now_is_marked(self):
        self.answers.update({f"Workspace.{name}": refused("not now") for name in ("Door~3", "Weld", "Lamp")})
        answer = self.call("set_properties", edits=[
            {"path": "Workspace.Door~3", "properties": {"Anchored": 3}},
            {"path": "Workspace.Weld", "properties": {"Part0": "Workspace.Door~2"}},
            {"path": "Workspace.Lamp", "properties": {"Anchored": 3}},
            {"path": "Workspace.Door~1", "properties": {"Name": "Gate"}}])
        self.assertEqual(statuses(answer), ["refused"] * 3 + ["sent"])
        self.assertEqual([result.get("path_changed") for result in answer["results"]], [True, True, None, None])
        self.assertIn("find those instances again", answer["note"])
        # Door~2 goes first, so that Door~1 means what it meant, and is refused. Then Door~2 is the third one.
        self.answers = {f"Workspace.{name}": refused("not now") for name in ("Door~2", "Map.Lamp", "Sky")}
        answer = self.call("delete_instance", confirm=True, paths=[
            "Workspace.Door~1", "Workspace.Door~2", "Workspace.Map.Lamp", "Workspace.Map", "Workspace.Sky"])
        self.assertEqual([(result["status"], result.get("path_changed")) for result in answer["results"]], [
            ("sent", None), ("refused", True), ("refused", True), ("sent", None), ("refused", None)])

    def test_an_edit_of_the_place_itself_sends_nothing(self):
        wave = {"Attributes": {"Wave": 5}}
        for path in ("game", " game. ", "game.", [""]):
            for tool, one, several in (
                    ("set_properties", {"path": path, "properties": wave}, {"edits": [{"path": path}], "properties": wave}),
                    ("create_instance", {"parent": path, "class": "Folder"}, {"edits": [{"parent": path, "class": "Folder"}]}),
                    ("delete_instance", {"path": path, "confirm": True}, {"paths": [path], "confirm": True})):
                for arguments in (one, several):
                    with self.subTest(tool=tool, arguments=arguments), self.assertRaisesRegex(
                            mcp.ToolError, "must name one instance.*Nothing was sent"):
                        self.call(tool, **arguments)
        self.assertEqual(self.asked, [])

    def test_an_edit_that_names_no_instance_sends_nothing(self):
        file = "ReplicatedStorage/Config.luau"  # a folder beside the script answers to its name too
        moves = [{"path": "Workspace.Kit", "properties": {"Parent": parent}} for parent in ("", "game", " game. ", None, file)]
        wrong = [("set_properties", edit) for edit in (*moves, {"path": file, "properties": {"Archivable": True}})]
        wrong += [("create_instance", {"parent": file, "class": "Folder"}),
                  ("create_instance", {"parent": "Workspace", "class": "Folder", "source": "return 1"})]
        for tool, edit in wrong:
            for arguments in (edit, {"edits": [edit]}):
                with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, "Nothing was sent"):
                    self.call(tool, **arguments)
        for arguments in ({"path": file}, {"paths": ["Workspace.A", file]}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, "script file.*Nothing was sent"):
                self.call("delete_instance", confirm=True, **arguments)
        self.assertEqual(self.asked, [])

    def test_a_reference_that_ends_with_a_space_needs_its_names(self):
        for arguments in ({"path": "Workspace.Kit", "properties": {"PrimaryPart": "Workspace.Kit.Door "}},
                          {"edits": [{"path": "Workspace.Kit", "properties": {"PrimaryPart": "Workspace.Kit.Door "}}]}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(
                    mcp.ToolError, r'PrimaryPart ends with a space.*"Door "\].*Nothing was sent'):
                self.call("set_properties", **arguments)
        self.assertEqual(self.asked, [])
        for properties in ({"PrimaryPart": ["Workspace", "Kit", "Door "]}, {"Text": "Workspace.Kit "}, {"Value": "Hello. "}):
            self.call("set_properties", path="Workspace.Kit", properties=properties)
        self.assertEqual([fields["properties"] for _, fields in self.asked][0]["PrimaryPart"][-1], "Door ")

    def test_an_object_that_no_editor_reads_as_a_value_sends_nothing(self):
        # Both editors took these for a CFrame without position and rotation, changed nothing and called it done.
        for value in ({"x": 1, "y": 2, "z": 3}, {"Position": [1, 2, 3]}, {"position": [1, 2, 3], "angle": 90}, {}):
            for arguments in ({"path": "Workspace.A", "properties": {"CFrame": value}},
                              {"edits": [{"path": "Workspace.A", "properties": {"CFrame": value}}]}):
                with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, "CFrame.*Nothing was sent"):
                    self.call("set_properties", **arguments)
        self.assertEqual(self.asked, [])
        self.call("set_properties", path="Workspace.A", properties={
            "CFrame": {"position": [1, 2, 3]}, "Size": {"x": 1, "y": 2, "z": 3}, "Attributes": {"Level": 3}})
        self.assertEqual(len(self.asked), 1)

    def test_a_reference_to_what_the_call_creates_is_refused_and_a_text_is_not(self):
        def create(kind, **properties):
            self.call("create_instance", edits=[{"parent": "Workspace", "class": "Folder", "name": "Kit"},
                                                {"parent": "Workspace", "class": kind, "name": "B", "properties": properties}])

        for value in ("Workspace.Kit", "game.Workspace.Kit.Leaf", ["Workspace", "Kit"]):
            with self.subTest(value=value), self.assertRaisesRegex(mcp.ToolError, "Value names what.*Nothing was sent"):
                create("ObjectValue", Value=value)
        self.assertEqual(self.asked, [])
        create("StringValue", Value="Workspace.Kit", Tags=["Workspace", "Kit"])
        create("TextLabel", Text="Workspace.Kit", Name="Workspace.Kit")
        self.assertEqual(len(self.asked), 4)

    def test_children_go_under_the_parent_made_in_the_same_call(self):
        # The place already had a Kit, so the new one is Kit~2.
        self.answers["Kit"] = sent("Workspace.Kit~2")
        answer = self.call("create_instance", parent="Workspace.Kit", edits=[
            {"parent": "Workspace", "class": "Folder", "name": "Kit"}, {"class": "Model", "name": "Tree"},
            {"class": "Part", "name": "Leaf", "parent": "Workspace.Kit.Tree"}, {"class": "Part", "name": "Sky", "parent": "Lighting"}])
        self.assertEqual([fields["parent"] for _, fields in self.asked],
                         ["Workspace", ["Workspace", "Kit~2"], ["Workspace", "Kit~2", "Tree"], "Lighting"])
        self.assertEqual(statuses(answer), ["sent"] * 4)

    def test_an_edit_still_to_be_sent_names_the_parent_that_was_made(self):
        # The place already had a Kit, so its path does not mean the new one in the next call.
        self.answers.update({"Kit": sent("Workspace.Kit~2"), "Leaf": refused("Anchored: expected a boolean"),
                             "Roof": refused("Observer queue timed out.", 503)})
        kit = {"parent": "Workspace", "class": "Model", "name": "Kit"}
        part = {"parent": "Workspace.Kit", "class": "Part"}
        answer = self.call("create_instance", edits=[
            kit, {**part, "name": "Leaf"}, {**part, "name": "Vein", "parent": "Workspace.Kit.Leaf"}, {**part, "name": "Roof"},
            {**part, "name": "Side"}, {**part, "name": "Lamp", "parent": "Workspace.Map"}])
        self.assertEqual(statuses(answer), ["sent", "refused", "refused"] + ["not_sent"] * 3)
        parent = ["Workspace", "Kit~2"]
        self.assertEqual([result.get("parent") for result in answer["results"]], [None, parent, None, parent, parent, None])
        self.assertEqual([result["path"] for result in answer["results"]], [
            "Workspace.Kit~2", "Workspace.Kit~2.Leaf", "Workspace.Kit.Leaf.Vein", "Workspace.Kit~2.Roof",
            "Workspace.Kit~2.Side", "Workspace.Map.Lamp"])
        self.assertEqual(answer["results"][2]["parent_edit"], 1)
        self.assertIn("send that edit with this parent and not with the one of this call", answer["note"])
        self.assertIn("send both in one list", answer["note"])
        self.answers["Kit"] = sent("Workspace.Kit")  # it is the only one, so its path still means it
        answer = self.call("create_instance", edits=[kit, {**part, "name": "Leaf"}])
        self.assertNotIn("parent", answer["results"][1])
        self.answers["Kit"] = lost()
        answer = self.call("create_instance", edits=[kit, {**part, "name": "Side"}])
        self.assertEqual((statuses(answer), answer["results"][1]["parent_edit"]), (["unknown", "not_sent"], 0))

    def test_a_name_among_the_properties_is_the_name_of_the_new_parent(self):
        # Both editors apply it after the name. An older Folder or New must not get the child.
        self.answers["Folder"] = sent("Workspace.New~2")
        answer = self.call("create_instance", edits=[
            {"parent": "Workspace", "class": "Folder", "name": "Folder", "properties": {"Name": "New"}},
            {"parent": "Workspace.New", "class": "Part", "name": "Leaf"}])
        self.assertEqual(self.asked[1][1]["parent"], ["Workspace", "New~2"])
        self.assertEqual(statuses(answer), ["sent"] * 2)

    def test_children_of_a_parent_that_was_refused_are_not_sent_to_an_older_one(self):
        self.answers["Kit"] = refused("Foldr is not a creatable class")
        answer = self.call("create_instance", edits=[
            {"parent": "Workspace", "class": "Foldr", "name": "Kit"},
            {"parent": "Workspace.Kit", "class": "Part", "name": "Leaf"},
            {"parent": "Workspace.Kit.Leaf", "class": "Decal", "name": "Face"},
            {"parent": "Workspace", "class": "Part", "name": "Other"}])
        self.assertEqual((statuses(answer), self.paths()), (["refused"] * 3 + ["sent"], ["Kit", "Other"]))
        self.assertIn("edits[0] was not made", answer["results"][1]["error"])

    def test_a_numbered_parent_beside_a_new_one_with_its_name_is_refused(self):
        def folder(parent, name):
            return {"parent": parent, "class": "Folder", "name": name}

        for name, parent in (("Wave", "Workspace.Wave~1"), ("Wave", "Workspace.Wave~2"), ("Wave", ["Workspace", "Wave~2", "Row"]),
                             ("Wave~2", "Workspace.Wave~2"), ("Wave~2", "Workspace.Wave~2~1")):
            with self.subTest(parent=parent), self.assertRaisesRegex(
                    mcp.ToolError, r"edits\[1\].parent names what edits\[0\] creates.*Nothing was sent"):
                self.call("create_instance", edits=[folder("Workspace", name), folder(parent, "Child")])
        self.assertEqual(self.asked, [])
        self.answers["Wave"] = sent("Workspace.Wave~3")
        self.call("create_instance", edits=[folder("Workspace.Wave~2", "Child"), folder("Workspace", "Wave"),
                                            folder("Workspace.Wave", "Child"), folder("Workspace.Waves~2", "Child")])
        self.assertEqual([fields["parent"] for _, fields in self.asked],
                         ["Workspace.Wave~2", "Workspace", ["Workspace", "Wave~3"], "Workspace.Waves~2"])

    def test_a_script_file_in_a_list_is_refused_like_in_a_call_with_one(self):
        file, folder = "Workspace/Map.server.luau", {"class": "Folder", "name": "X"}
        for tool, arguments in (("delete_instance", {"paths": ["Workspace.A", file], "confirm": True}),
                                ("set_properties", {"edits": [self.EDITS[0], {"path": file, "properties": {}}]}),
                                ("set_properties", {"edits": [{"path": "Workspace.A"}], "properties": {"Parent": file}}),
                                ("create_instance", {"edits": [{**folder, "parent": file}]}),
                                ("create_instance", {"edits": [folder], "parent": file})):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, "is a script file.*Nothing was sent"):
                self.call(tool, **arguments)
        self.assertEqual(self.asked, [])

    def test_a_deletion_keeps_the_meaning_of_every_path_and_asks_once(self):
        paths = ["Workspace.Door~1", "Workspace.Door~2", "Workspace.Door~3.Knob", "Workspace.Door~1.Knob", "Workspace.Map"]
        with self.assertRaisesRegex(mcp.ToolError, "confirm"):
            self.call("delete_instance", paths=paths)
        self.assertEqual(self.asked, [])
        answer = self.call("delete_instance", paths=paths, confirm=True)
        self.assertEqual(self.paths(), ["Workspace.Door~3.Knob", "Workspace.Door~2", "Workspace.Door~1.Knob",
                                        "Workspace.Door~1", "Workspace.Map"])
        self.assertEqual([result["path"] for result in answer["results"]], paths)
        for twice in (["Workspace.Door", "Workspace.Door~1"], ["Workspace.Map", "game.Workspace.Map"]):
            with self.subTest(twice=twice), self.assertRaisesRegex(mcp.ToolError, "same instance.*Nothing was sent"):
                self.call("delete_instance", paths=twice, confirm=True)


class OwnerTests(test_new_scripts.NewScriptCase):
    """Through every check of an edit, with the index of the bridge and an observer that answers on a port."""

    def create(self):
        return mcp.call_tool(self.game, "create_instance", {"parent": ["ReplicatedStorage"], "class": "Folder", "edits": [
            {"name": "A"}, {"name": "B", "parent": ["ReplicatedStorage", "A"]}, {"name": "C"}]})

    def test_each_edit_reaches_the_observer_of_this_session(self):
        answer = self.create()
        self.assertEqual((statuses(answer), answer["counts"]), (["sent"] * 3, {"sent": 3}))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A", "ReplicatedStorage.A.B", "ReplicatedStorage.C"])

    def test_a_session_that_changes_during_an_edit_ends_the_list(self):
        joined = []

        def replace_session(request):
            if request["name"] == "B":
                self.post("/disconnect")
                self.join("tc2a1234-s2")
                joined.append(self.session)

        self.place.fault = replace_session
        answer = self.create()
        self.assertEqual(joined, ["tc2a1234-s2"])
        self.assertEqual((statuses(answer), answer["code"]), (["sent", "unknown", "not_sent"], "delivery_unknown"))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A", "ReplicatedStorage.A.B"])

    def test_a_configuration_that_changes_between_two_edits_ends_the_list(self):
        def fault(request):
            path = self.root / "studio-workflow.json"
            path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "auto_sync": False}), encoding="utf-8")
        self.place.fault = fault
        answer = self.create()
        self.assertEqual(statuses(answer), ["sent", "not_sent", "not_sent"])
        self.assertIn("workspace_changed", answer["stopped"])
        self.assertEqual(len(self.place.creates), 1)

    def test_nothing_goes_after_an_edit_that_is_still_on_its_way(self):
        # The list was handed over, or its client gave up, while the observer still works on B.
        base = {"parent": ["ReplicatedStorage"], "class": "Folder"}
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled), mock.patch.object(mcp_jobs, "_JOBS", {}):
                self.place.requests.clear()
                arrived, gate = threading.Event(), threading.Event()
                self.addCleanup(gate.set)
                self.place.fault = lambda request: request["name"] == "B" and (arrived.set(), gate.wait(30)) and None
                replies = []

                def ask(number, name, /, **arguments):
                    mcp.respond(self.game, {"id": number, "method": "tools/call", "params": {
                        "name": name, "arguments": arguments}}, replies.append)
                with mock.patch.object(mcp, "CALL_SECONDS", 30 if cancelled else 0):
                    first = threading.Thread(target=ask, args=(1, "create_instance"), kwargs={**base, "edits": [
                        {"name": "A"}, {"name": "B"}]})
                    first.start()
                    self.assertTrue(arrived.wait(30))
                    if cancelled:
                        mcp.CALLS.cancel(1)
                    first.join(30)
                    replies.clear()
                    ask(2, "create_instance", **base, name="Z")
                    ask(3, "undo")
                    ask(4, "live_luau", code="workspace.Name = 'x'", confirm=True)
                    ask(5, "disconnect")
                    ask(6, "studio", action="save")
                    ask(8, "studio", action="open")
                gate.set()
                mcp_jobs.drain(30)
                for reply in replies:
                    self.assertEqual(reply["result"]["_meta"]["code"], "studio_busy", reply)
                    self.assertIn("Nothing was sent", reply["result"]["content"][0]["text"])
                self.assertEqual((len(replies), [request["name"] for request in self.place.requests]), (6, ["A", "B"]))
                ask(7, "create_instance", **base, name="Z")
                self.assertEqual(self.place.requests[-1]["name"], "Z")

    def test_only_the_reads_with_another_source_give_up_early(self):
        # The export of a large place can take longer than any of them, and Play needs it.
        waits = {}

        def opened(request, timeout):
            waits[json.loads(request.data)["op"]] = timeout
            return io.BytesIO(b"{}")
        with mock.patch.object(mcp, "loopback_opener") as transport:
            transport.return_value.open.side_effect = opened
            for operation in ("tree", "get", "find", "export", "set", "run"):
                self.game.live("main", operation)
        self.assertEqual(waits, {"tree": 15, "get": 15, "find": 15, "export": 45, "set": 45, "run": 45})


class ReadSeveralTests(ObserverCase):
    PATHS = ["Workspace.A", "Workspace.B", "Workspace.C"]

    def test_the_observer_reads_each_path_and_a_missing_one_does_not_hide_the_others(self):
        self.answers["Workspace.B"] = refused('Workspace has no child named "B" Observer elapsed: 3 ms.')
        answer = self.call("get_instance", paths=self.PATHS, properties=["Anchored"])
        self.assertEqual((answer["source"], answer["age_seconds"]), ("observer", 0))
        self.assertEqual([result["path"] for result in answer["results"]], self.PATHS)
        self.assertEqual(answer["results"][1], {"path": "Workspace.B", "error": 'Workspace has no child named "B"'})
        self.assertEqual({tuple(fields["properties"]) for _, fields in self.asked}, {("Anchored",)})
        self.assertNotIn("not_read", answer)

    def test_a_long_answer_says_what_is_left_instead_of_being_cut(self):
        for path in self.PATHS:
            self.answers[path] = {"path": path, "properties": {"Text": "x" * 30_000}}
        answer = self.call("get_instance", paths=self.PATHS)
        self.assertEqual((len(answer["results"]), answer["not_read"]), (1, self.PATHS[1:]))
        self.assertLess(len(mcp.compact_json(answer)), mcp.MAX_OUTPUT)

    def test_an_observer_that_leaves_in_the_middle_gives_the_whole_read_to_the_next_source(self):
        self.answers["Workspace.B"] = lost()
        self.game.window.answer = lambda request: {"ok": True, "result": {"results": [
            {"ok": True, "result": {**PART, "path": item["path"], "properties": [], "missing": ["Nope"]}}
            if item["path"] != "Workspace.C" else {"ok": False, "error": "gone"} for item in request["batch"]]}}
        answer = self.call("get_instance", paths=self.PATHS, properties=["Nope"])
        self.assertEqual(answer["source"], "studio")
        self.assertEqual(answer["results"][0], {**PART, "path": "Workspace.A", "properties": {"Nope": None}})
        self.assertEqual(answer["results"][2], {"path": "Workspace.C", "error": "gone"})
        self.assertEqual(len(self.game.window.sent), 1)

    def test_a_closed_place_answers_from_the_saved_copy(self):
        self.game.live.side_effect = mcp.NotLive("state: stopped")
        self.running.return_value = False
        self.keep("main-last.rbxl", age=60)

        def query(request):
            if request["path"] == "Workspace.B":
                raise ValueError("no instance at Workspace.B")
            return {**PART, "path": request["path"], "properties": {"Anchored": True}}
        self.query.side_effect = query
        answer = self.call("get_instance", paths=self.PATHS, properties=["Anchored"])
        self.assertEqual((answer["source"], len(answer["results"])), ("last_export", 3))
        self.assertIn("no instance", answer["results"][1]["error"])

    def test_a_saved_copy_does_not_answer_with_another_instance_for_a_name_with_dots(self):
        self.game.live.side_effect = mcp.NotLive("state: stopped")
        self.running.return_value = False
        self.keep("main-last.rbxl", age=60)
        # The place has Workspace["A.B"] and Workspace.A.B, and the file reader takes the second.
        self.query.side_effect = lambda query: {**PART, "name": query["path"].split(".")[-1], "path": query["path"]}
        answer = self.call("get_instance", paths=[["Workspace", "A.B"], ["Workspace", "Door~1"]], properties=["Anchored"])
        self.assertIn("led to B, not to A.B", answer["results"][0]["error"])
        self.assertEqual(answer["results"][1]["name"], "Door")

    def test_path_and_paths_together_are_refused(self):
        for arguments in ({"path": "Workspace", "paths": self.PATHS}, {"paths": []}, {"paths": [""]}):
            with self.subTest(arguments=arguments), self.assertRaises(mcp.ToolError):
                self.call("get_instance", **arguments)
        self.assertEqual(self.asked, [])


@unittest.skipUnless(LUNE, "Lune is not installed")
class StudioBatchTests(RouteCase):
    """The real script of the Studio route, in a place that Lune keeps in memory."""
    TREE = {"Workspace": [{"name": "Door", "class": "Part"}, {"name": "Door", "class": "WedgePart"},
                          {"name": "Door", "class": "MeshPart"}, {"name": "Kit", "class": "Folder"}]}

    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.game.window.answer = self.run_script

    def run_script(self, request):
        file = self.folder / "input.json"
        file.write_text(json.dumps({"code": self.game.window.sent[-1]["code"], "tree": self.TREE}), encoding="utf-8")
        done = subprocess.run([LUNE, "run", str(FIXTURE), str(file)], capture_output=True, text=True, encoding="utf-8",
                              stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.after = json.loads(done.stdout)
        return self.after["reply"]

    def children(self):
        return [(child["name"], child["class"]) for child in self.after["tree"]["Workspace"]]

    def test_all_edits_are_one_script_and_one_undo_step(self):
        answer = self.call("set_properties", edits=[
            {"path": "Workspace.Door~2", "properties": {"Anchored": True}},
            {"path": "Workspace.Nope", "properties": {"Anchored": True}},
            {"path": "Workspace.Door", "properties": {"Anchored": 3}},
            {"path": "Workspace.Door", "properties": {"Anchored": True, "Name": "Gate"}}])
        self.assertEqual(statuses(answer), ["applied_in_studio", "refused", "refused", "applied_in_studio"])
        self.assertEqual((answer["source"], answer["ok"], answer["delivery"]["status"]), ("studio", False, "partial"))
        self.assertIn("One Ctrl+Z", answer["note"])
        self.assertTrue(answer["undo_step"])
        self.assertEqual(answer["results"][3]["path"], "Workspace.Gate")
        self.assertEqual([child.get("anchored") for child in self.after["tree"]["Workspace"]], [True, True, False, None])
        self.assertEqual(self.after["recordings"], [{"name": "StudioWorkflow set", "finish": "Commit"}])
        self.assertEqual(len(self.game.window.sent), 1)
        self.assertIn((str(self.game.root), "main"), mcp.LIVE_EDITS)

    def test_a_list_that_changed_nothing_leaves_no_undo_step(self):
        answer = self.call("set_properties", edits=[{"path": "Workspace.Nope", "properties": {"Anchored": True}}] * 2)
        self.assertEqual((statuses(answer), answer["delivery"]["status"]), (["refused"] * 2, "failed"))
        self.assertEqual(self.after["recordings"][0]["finish"], "Cancel")
        self.assertNotIn("Ctrl+Z", answer["note"])
        self.assertFalse(answer["undo_step"])
        self.assertNotIn((str(self.game.root), "main"), mcp.LIVE_EDITS)

    def test_a_new_parent_gets_its_children_even_when_the_place_has_an_older_one(self):
        answer = self.call("create_instance", edits=[
            {"parent": "Workspace", "class": "Folder", "name": "Kit"},
            {"parent": "Workspace.Kit", "class": "Part", "name": "Leaf", "properties": {"Anchored": True}},
            {"parent": "Workspace", "class": "Nope", "name": "Bad"},
            {"parent": "Workspace.Bad", "class": "Part", "name": "Lost"}])
        self.assertEqual(statuses(answer), ["applied_in_studio", "applied_in_studio", "refused", "refused"])
        self.assertEqual(answer["results"][1]["path"], "Workspace.Kit~2.Leaf")
        old, new = self.after["tree"]["Workspace"][3:]
        self.assertFalse(old["children"])
        self.assertEqual([child["name"] for child in new["children"]], ["Leaf"])
        self.assertIn("edits[2] was not made", answer["results"][3]["error"])

    def test_what_the_answer_says_to_send_again_reaches_the_new_parent(self):
        leaf = {"parent": "Workspace.Kit", "class": "Part", "name": "Leaf"}
        answer = self.call("create_instance", edits=[
            {"parent": "Workspace", "class": "Folder", "name": "Kit"}, {**leaf, "properties": {"Anchored": "yes"}}])
        self.assertEqual(statuses(answer), ["applied_in_studio", "refused"])
        self.TREE = self.after["tree"]
        again = self.call("create_instance", edits=[{**leaf, "parent": answer["results"][1]["parent"]}])
        self.assertEqual(again["results"][0]["path"], answer["results"][1]["path"])
        self.assertEqual([[child["name"] for child in kit["children"] or ()] for kit in self.after["tree"]["Workspace"][3:]],
                         [[], ["Leaf"]])

    def test_a_refused_edit_before_a_rename_is_marked_in_studio_too(self):
        answer = self.call("set_properties", edits=[{"path": "Workspace.Door~3", "properties": {"Anchored": "yes"}},
                                                    {"path": "Workspace.Door~2", "properties": {"Anchored": True}},
                                                    {"path": "Workspace.Door~1", "properties": {"Name": "Gate"}}])
        self.assertEqual([(result["status"], result["path"], result.get("path_changed")) for result in answer["results"]], [
            ("refused", "Workspace.Door~3", True), ("applied_in_studio", "Workspace.Door~1", None),
            ("applied_in_studio", "Workspace.Gate", None)])
        self.assertIn("find those instances again", answer["note"])

    def test_paths_of_a_deletion_are_the_ones_from_before_it(self):
        answer = self.call("delete_instance", paths=["Workspace.Door~1", "Workspace.Door~2"], confirm=True)
        self.assertEqual((statuses(answer), answer["ok"]), (["applied_in_studio"] * 2, True))
        self.assertEqual(self.children(), [("Door", "MeshPart"), ("Kit", "Folder")])

    def test_each_path_is_the_one_after_the_last_rename(self):
        answer = self.call("set_properties", edits=[
            {"path": f"Workspace.Door~{number}", "properties": {"Name": "Gate"}} for number in (3, 2, 1)])
        self.assertEqual([result["path"] for result in answer["results"]], [f"Workspace.Gate~{n}" for n in (3, 2, 1)])
        self.assertIs(answer["ok"], True)

    def test_an_edit_that_fails_in_the_middle_keeps_the_order_of_the_siblings(self):
        # After it, Door~1 must still be the same instance: the caller is told to correct the edit and send it again.
        answer = self.call("set_properties", edits=[{"path": "Workspace.Door~1", "properties": {
            "Parent": "Workspace.Kit", "Anchored": True, "Attributes": {"no such name!": 1}}}])
        self.assertEqual(statuses(answer), ["refused"])
        self.assertEqual(self.children(), [(child["name"], child["class"]) for child in self.TREE["Workspace"]])
        self.assertIs(self.after["tree"]["Workspace"][0]["anchored"], False)

    def test_studio_knows_a_cframe_by_its_type(self):
        with mock.patch.object(mcp_batch, "check_target"):
            answer = self.call("set_properties", edits=[{"path": "Workspace.Door", "properties": {"CFrame": value}}
                                                        for value in ({"x": 1, "y": 2, "z": 3}, {}, {"position": [1, 2, 3]})])
        self.assertEqual(statuses(answer), ["refused", "refused", "applied_in_studio"])

    def test_the_script_does_not_change_the_place_itself(self):
        wave = {"Attributes": {"Wave": 5}, "Tags": ["Boss"]}
        with mock.patch.object(mcp_batch, "check_target"):
            answer = self.call("set_properties", properties=wave, edits=[
                {"path": path} for path in ("game", "game.", "game.game", "Workspace.Door")])
            with self.assertRaisesRegex(mcp.ToolError, "path must name one instance.*Nothing was changed"):
                self.call("set_properties", path="game", properties=wave)
        self.assertEqual(statuses(answer), ["refused"] * 3 + ["applied_in_studio"])
        # As in the observer, only the first game is the place.
        self.assertIn('no child named "game"', answer["results"][2]["error"])

    def test_a_path_that_ends_with_a_space_is_not_its_sibling_without_it(self):
        self.TREE = {"Workspace": [{"name": "Map", "class": "Folder"}, {"name": "Map ", "class": "Part"}]}
        path = self.call("find_instances", name="Map")["results"][1]["path"]
        self.assertEqual(path, "Workspace.Map ")
        self.assertEqual(self.call("get_instance", path=path)["class"], "Part")
        for arguments in ({"path": path, "properties": {"Anchored": True}},
                          {"edits": [{"path": path, "properties": {"Anchored": True}}]}):
            with self.subTest(arguments=arguments):
                self.assertIs(self.call("set_properties", **arguments)["ok"], True)
                self.assertEqual([child.get("anchored") for child in self.after["tree"]["Workspace"]], [None, True])
        for arguments in ({"path": path}, {"paths": [path]}):
            with self.subTest(arguments=arguments):
                self.call("delete_instance", confirm=True, **arguments)
                self.assertEqual(self.children(), [("Map", "Folder")])
        with self.assertRaisesRegex(mcp.ToolError, 'no child named "Map  ".*Close names there: Map'):
            self.call("delete_instance", path=path + " ", confirm=True)

    def test_a_reference_never_means_the_place_itself(self):
        answer = self.call("create_instance", edits=[
            {"parent": "Workspace", "class": "ObjectValue", "properties": {"Value": value}} for value in ("", "game")])
        self.assertEqual((statuses(answer), len(self.children())), (["refused"] * 2, 4))

    def test_a_clamped_number_is_not_verified_and_a_whole_enum_name_is_taken(self):
        answer = self.call("create_instance", edits=[
            {"parent": "Workspace", "class": "Humanoid", "properties": {"Slope": 89.1}},
            {"parent": "Workspace", "class": "Humanoid", "properties": {"Slope": 45.5}},
            {"parent": "Workspace", "class": "Part", "properties": {"Material": "Enum.Material.Neon"}},
            {"parent": "Workspace", "class": "Part", "properties": {"Material": "Enum.Font.Neon"}}])
        self.assertEqual(statuses(answer), ["applied_in_studio"] * 3 + ["refused"])
        self.assertEqual([result.get("unverified_properties") for result in answer["results"]],
                         [["Slope"], None, None, None])

    def rig(self, **properties):
        """The one result of an edit of a Humanoid whose own properties behave like those of Studio."""
        self.TREE = {"Workspace": [{"name": "Rig", "class": "Humanoid"}]}
        return self.call("set_properties", edits=[{"path": "Workspace.Rig", "properties": properties}])["results"][0]

    def test_a_size_that_studio_clamped_is_not_verified(self):
        for size, clamped in (([2052, 1, 2052], True), ([0.0001, 1, 1], True), ([3000, 1, 1], True), ([2047.9, 0.001, 0.3], False)):
            with self.subTest(size=size):
                self.assertEqual(self.rig(Extent=size).get("unverified_properties"), ["Extent"] if clamped else None)

    def test_what_studio_always_does_to_a_color_and_a_rotation_is_no_difference(self):
        turned = {"position": [100, 0, 0], "rotation": [[0.707, 0, 0.707], [0, 1, 0], [-0.707, 0, 0.707]]}
        for color in ([0.5, 0.999, 0.1234], "#7f7f7f"):
            self.assertIsNone(self.rig(Tone=color).get("unverified_properties"))
        self.assertIsNone(self.rig(Pose=turned).get("unverified_properties"))
        # 9 studs off, which is less than 0.2 percent there.
        self.assertEqual(self.rig(Pose={**turned, "position": [5000, 0, 0]})["unverified_properties"], ["Pose"])

    def test_a_value_that_did_not_come_back_whole_is_not_restored(self):
        self.assertEqual(self.rig(Shaky=5)["status"], "refused")
        self.assertEqual(self.rig(Drifting=[5, 1, 1])["status"], "unknown")

    def test_a_name_that_ends_like_a_sibling_number_has_its_own_path(self):
        self.TREE = {"Workspace": [{"name": name, "class": "Part"} for name in ("Door", "Door", "Door~2")]}
        paths = [match["path"] for match in self.call("find_instances", name="Door")["results"]]
        self.assertEqual(paths, ["Workspace.Door~1", "Workspace.Door~2", "Workspace.Door~2~1"])
        self.call("set_properties", path=paths[2], properties={"Anchored": True})
        self.assertEqual([part["anchored"] for part in self.after["tree"]["Workspace"]], [False, False, True])

    def test_a_long_id_reads_whole(self):
        self.TREE = {"Workspace": [{"name": "Rig", "class": "Humanoid"}]}
        answer = self.call("get_instance", path="Workspace.Rig", properties=["LongId", "Slope"])
        self.assertEqual(answer["properties"], {"LongId": 125367368550847, "Slope": 89})

    def test_several_reads_come_in_order_and_within_the_reply(self):
        paths = ["Workspace.Door~2", "Workspace.Nope", "Workspace.Kit"]
        answer = self.call("get_instance", paths=paths, properties=["Anchored"])
        self.assertEqual([result.get("class") for result in answer["results"]], ["WedgePart", None, "Folder"])
        self.assertEqual(answer["results"][2]["properties"], {"Anchored": None})
        self.assertIn('no child named "Nope"', answer["results"][1]["error"])
        self.assertFalse(self.after["recordings"])
        with mock.patch.object(mcp_route, "REPLY_CHARS", 10):
            self.assertEqual(self.call("get_instance", paths=paths, properties=["Anchored"])["not_read"], paths[1:])


class FindPropertiesTests(ObserverCase):
    MATCHES = [{**PART, "path": f"Workspace.{name}"} for name in "ABC"]

    def live(self, place, operation, **fields):
        if operation == "find":
            return {"results": [dict(match) for match in self.MATCHES], "truncated": False}
        return super().live(place, operation, **fields)

    def test_each_match_comes_with_the_properties_asked(self):
        self.answers["Workspace.B"] = refused("Workspace has no child named \"B\"")
        self.answers["Workspace.C"] = {**PART, "class": "Model", "path": "Workspace.C", "properties": {}}
        answer = self.call("find_instances", **{"class": "Part"}, properties=["Anchored"])
        self.assertEqual(answer["results"][0], {**self.MATCHES[0], "properties": {"Anchored": True}})
        self.assertIn("no child", answer["results"][1]["error"])
        self.assertIn("changed meanwhile", answer["results"][2]["error"])
        # Workspace["A.B"] was found, and its dotted path leads to B inside A.
        self.answers["Workspace.A"] = {**PART, "name": "B", "path": "Workspace.A", "properties": {}}
        self.assertIn("changed meanwhile", self.call("find_instances", name="Part", properties=["Anchored"])
                      ["results"][0]["error"])
        self.assertEqual(self.asked[0], ("get", {"path": "Workspace.A", "properties": ["Anchored"]}))
        with self.assertRaisesRegex(mcp.ToolError, "list of property names"):
            self.call("find_instances", name="Part", properties="Anchored")

    def test_a_long_answer_keeps_every_match_and_counts_those_without_properties(self):
        with mock.patch.object(mcp_route, "REPLY_CHARS", 10):
            answer = self.call("find_instances", name="Part", properties=["Anchored"])
        self.assertEqual((len(answer["results"]), answer["without_properties"]), (3, 2))
        self.assertNotIn("properties", answer["results"][1])

    def test_a_source_that_leaves_between_both_reads_does_not_mix(self):
        self.answers["Workspace.A"] = lost()
        self.game.window.answer = lambda request: {"ok": True, "result": {"results": [
            {"ok": True, "result": dict(PART)} for _ in request["batch"]]}}
        answer = self.call("find_instances", name="Part", properties=["Anchored"])
        self.assertEqual((answer["source"], answer["results"]), ("observer", self.MATCHES))
        self.assertIn("Another source", answer["properties_error"])

    def test_same_named_siblings_of_a_saved_file_get_no_values(self):
        self.game.live.side_effect = mcp.NotLive("state: stopped")
        self.running.return_value = False
        self.keep("main-last.rbxl", age=60)
        self.query.side_effect = lambda query: ({"matches": [dict(PART), dict(PART)], "truncated": False}
                                                if query["action"] == "find" else
                                                {**PART, "ambiguous": True, "properties": {"Anchored": True}})
        answer = self.call("find_instances", name="Part", properties=["Anchored"])
        self.assertEqual([match["error"] for match in answer["results"]],
                         ["a saved file cannot tell same-named siblings apart"] * 2)


class StudioReplyTests(RouteCase):
    EDITS = ObserverEditTests.EDITS

    def test_an_edit_that_could_not_be_put_back_ends_the_list_as_unknown(self):
        self.game.window.answer = lambda request: {"ok": True, "result": {"undo_step": True, "results": [
            {"ok": True, "result": {"path": "Workspace.A"}}, {"ok": False, "error": "locked", "restored": False}]}}
        answer = self.call("set_properties", edits=self.EDITS)
        self.assertEqual(statuses(answer), ["applied_in_studio", "unknown", "not_sent"])
        self.assertEqual((answer["code"], answer["ok"]), ("delivery_unknown", False))

    def test_an_answer_that_is_lost_or_short_is_unknown_and_never_repeated(self):
        short = {"ok": True, "result": {"results": [{"ok": True, "result": {"path": "Workspace.A"}}]}}
        for reply in (OSError("pipe closed"), short, {"ok": True, "result": {}}, {"ok": True, "result": {"results": []}}):
            with self.subTest(reply=reply):
                self.setUp()
                self.game.window.answer = lambda request: reply
                with self.assertRaises(mcp.ToolError) as raised:
                    self.call("set_properties", edits=self.EDITS)
                self.assertEqual(raised.exception.details["code"], "delivery_unknown")
                self.assertEqual(len(self.game.window.sent), 1)
                self.assertIn((str(self.game.root), "main"), mcp.LIVE_EDITS)

    def test_every_edit_uses_the_one_studio_connection_of_the_game(self):
        window = self.game.window
        window.answer = lambda request: {"ok": True, "result": {"path": "Workspace.A"} if "batch" not in request else {
            "results": [{"ok": True, "result": {"path": edit["path"]}} for edit in request["batch"]]}}
        self.game._studio = None
        with (mock.patch("studioworkflow.studio.studio_mcp_command", return_value=["studio-mcp"]),
              mock.patch("studioworkflow.studio.StudioMCP") as started):
            started.return_value.__enter__.return_value = window
            self.call("set_properties", path="Workspace.A", properties={"Anchored": True})
            self.call("set_properties", edits=self.EDITS)
            self.assertIs(self.game._studio, window)
        self.assertEqual((started.call_count, len(window.sent)), (1, 2))

    def test_one_edit_that_studio_holds_is_handed_over_like_a_list(self):
        replies = []

        def ask(name, /, **arguments):
            replies.clear()
            mcp.respond(self.game, {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                        replies.append)
            return replies[0]["result"]

        for name, arguments in (("set_properties", {"path": "Workspace.A", "properties": {"Anchored": True}}),
                                ("create_instance", {"parent": "Workspace", "class": "Folder"}),
                                ("delete_instance", {"path": "Workspace.A", "confirm": True}),
                                ("live_luau", {"code": "workspace.Name = 'x'", "confirm": True})):
            with self.subTest(tool=name), mock.patch.object(mcp_jobs, "_JOBS", {}):
                arrived, gate = threading.Event(), threading.Event()
                self.addCleanup(gate.set)
                self.game.window.sent.clear()
                self.game.window.answer = lambda request: arrived.set() or gate.wait(30) and {
                    "ok": True, "result": {"deleted" if name == "delete_instance" else "path": "Workspace.A"}}
                with (mock.patch.object(mcp, "CALL_SECONDS", 0), mock.patch.object(mcp_route, "STUDIO_TURN_SECONDS", 0.05)):
                    job = json.loads(ask(name, **arguments)["content"][0]["text"])
                    self.assertEqual((job["state"], job["action"]), ("running", name))
                    self.assertTrue(arrived.wait(30))
                    for other, more in (("set_properties", {"path": "Workspace.B", "properties": {}}), ("undo", {}),
                                        ("studio_call", {"tool": "execute_luau", "place": "main", "arguments": {}}),
                                        ("studio_tools", {}), ("studio", {"action": "save"})):
                        with self.subTest(other=other):
                            reply = ask(other, **more)
                            self.assertEqual(reply["_meta"]["code"], "studio_busy", reply)
                            self.assertIn("Nothing was sent", reply["content"][0]["text"])
                            self.assertIn(f"job_id={job['job_id']}", reply["_meta"]["action"])
                gate.set()
                done = json.loads(ask("studio", action="wait", job_id=job["job_id"], wait=30)["content"][0]["text"])
                self.assertEqual((done["state"], done["result"]["source"]), ("finished", "studio"))
                self.assertEqual(len(self.game.window.sent), 1)

    def test_nothing_leaves_while_studio_is_in_play(self):
        self.game.window.playing = True
        with self.assertRaisesRegex(mcp.ToolError, "Studio is in Play.*Nothing was sent"):
            self.call("set_properties", edits=self.EDITS)
        self.assertEqual(self.game.window.sent, [])


if __name__ == "__main__":
    unittest.main()
