"""Run the observer's fixed clone body on Lune instances and check the host's one-shot boundary."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from studioworkflow import mcp, mcp_route, observer_clone
from test_mcp_batch import FIXTURE, LUNE


TOKEN = "1234567890abcdef"


class CloneBoundary(unittest.TestCase):
    def test_invalid_arguments_do_not_reach_the_run_operation(self):
        with mock.patch.object(mcp, "live_write") as write:
            for extra in ({"path": None}, {"path": "game"}, {"path": [1]}, {"path": "Workspace..Door"},
                          {"path": "Workspace/Config.luau"}, {"parent": []}, {"parent": "game"},
                          {"name": ""}, {"name": None}, {"name": 1}, {"name": "bad\x00name"}, {"name": "\ud800"},
                          {"code": "print(0)"}, {"read_only": True}, {"batch": []}, {"writes": False}):
                fields = {"path": "Workspace.Door", **extra}
                with self.subTest(fields=fields), self.assertRaisesRegex(mcp.ToolError, mcp_route.NOT_SENT):
                    observer_clone.run(mcp, None, "main", fields)
            write.assert_not_called()

    def test_a_lost_reply_does_not_repeat_the_run(self):
        error = mcp.unreadable_observer_reply(True)
        with mock.patch.object(mcp, "live_write", side_effect=error) as write:
            with self.assertRaises(mcp.ToolError) as raised:
                observer_clone.run(mcp, None, "main", {"path": "Workspace.Door"})
        self.assertIs(raised.exception, error)
        write.assert_called_once()
        self.assertEqual(write.call_args.args, (None, "main", "run"))
        self.assertIs(write.call_args.kwargs["read_only"], False)


@unittest.skipUnless(LUNE, "Lune is not installed")
class CloneLuau(unittest.TestCase):
    TREE = {"Workspace": [
        {"class": "Part", "name": "Door"},
        {"class": "Folder", "name": "Door", "children": [
            {"class": "Part", "name": "Knob", "attributes": {"Finish": "Brass"}, "tags": ["Lock"]}]},
        {"class": "Folder", "name": "A.B"},
        {"class": "Folder", "name": "A"},
        {"class": "Folder", "name": "Logic", "children": [{"name": "Main", "class": "ModuleScript"}]},
    ]}

    def execute(self, fields, *, setup="", failure=None):
        code = observer_clone.code(fields, TOKEN)
        source = setup + "\nlocal ok, result = pcall(function()\n" + code + "\nend)\nreturn {ok=ok, result=result}"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "request.json"
            path.write_text(json.dumps({"tree": self.TREE, "code": source, "metadata": True}), encoding="utf-8")
            done = subprocess.run([LUNE, "run", str(FIXTURE), str(path)], capture_output=True, text=True,
                                  encoding="utf-8", stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        after = json.loads(done.stdout)
        self.children = after["tree"]["Workspace"]
        reply = after["reply"]
        if failure:
            self.assertFalse(reply["ok"], reply)
            self.assertIn(failure, reply["result"])
            self.assertEqual(len(self.children), len(self.TREE["Workspace"]))
            return
        self.assertTrue(reply["ok"], reply)
        result = reply["result"]
        self.assertTrue(observer_clone.identified(result, TOKEN, fields), result)
        return result

    def test_default_parent_and_name_keep_ordinals_and_copy_descendants(self):
        result = self.execute({"path": "game.Workspace.Door~2"})
        self.assertEqual((result["cloned_from"], result["path"]), ("Workspace.Door~2", "Workspace.Door~3"))
        self.assertEqual((result["name"], result["class"], result["descendants"]), ("Door", "Folder", 1))
        self.assertEqual(self.children[1], self.children[-1])
        self.assertEqual(self.children[-1]["children"][0]["attributes"], {"Finish": "Brass"})

    def test_dots_in_a_name_do_not_merge_different_paths(self):
        result = self.execute({"path": ["Workspace", "A.B"], "parent": "Workspace.A", "name": "B"})
        self.assertEqual(result["cloned_from"], result["path"])
        self.assertEqual(result["cloned_from_segments"], ["Workspace", "A.B"])
        self.assertEqual(result["path_segments"], ["Workspace", "A", "B"])
        self.assertEqual(self.children[3]["children"][0]["name"], "B")

    def test_names_are_only_data_even_with_luau_text_or_an_ordinal_suffix(self):
        text = 'café☃"]; error("injected") --\n\\123~2'
        self.TREE = {"Workspace": [{"class": "Part", "name": text}]}
        fields = {"path": ["Workspace", text + "~1"], "name": text}
        self.assertNotIn("injected", observer_clone.code(fields, TOKEN))
        result = self.execute(fields)
        self.assertEqual(result["path_segments"], ["Workspace", text + "~2"])
        self.assertEqual([item["name"] for item in self.children], [text, text])
        self.assertFalse(observer_clone.identified(result, "0" * 16, fields))
        self.assertFalse(observer_clone.identified(result, TOKEN, {**fields, "name": "different"}))
        for changed in ({"delivery": {}}, {"ok": True}, {"children": False}, {"path_segments": ["elsewhere"]}):
            self.assertFalse(observer_clone.identified({**result, **changed}, TOKEN, fields))

    def test_rejects_incomplete_or_unsafe_trees_before_parenting(self):
        for fields, reason in (({"path": "Workspace"}, "service"),
                               ({"path": "Workspace.Missing"}, "no longer exists"),
                               ({"path": "Workspace.Logic"}, "script identity"),
                               ({"path": "Workspace.Logic.Main"}, "script identity"),
                               ({"path": "Workspace.Door~2", "parent": "Workspace.Door~2.Knob"}, "outside")):
            with self.subTest(fields=fields):
                self.execute(fields, failure=reason)
        self.execute({"path": "Workspace.Door~2"}, failure="Archivable",
                     setup='game:GetService("Workspace"):GetChildren()[2].Knob.Archivable = false')
