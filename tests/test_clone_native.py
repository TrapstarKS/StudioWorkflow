"""Run the observer's exact clone program in the installed engine on a disposable local Play model."""

from studioworkflow import observer_clone, playtest
import test_playtest


PLACE = """<roblox version="4">
  <Item class="Workspace" referent="W"><Properties><string name="Name">Workspace</string></Properties></Item>
  <Item class="Players" referent="P"><Properties><string name="Name">Players</string></Properties></Item>
  <Item class="ReplicatedStorage" referent="R"><Properties><string name="Name">ReplicatedStorage</string></Properties></Item>
</roblox>"""
TOKEN = "abcdef0123456789"
SETUP = """
local source = Instance.new("Folder")
source.Name = "Original"
local child = Instance.new("Folder")
child.Name = "Child"
child:SetAttribute("Marker", 42)
child.Parent = source
source.Parent = workspace
"""


class NativeClone(test_playtest._NativePlay):
    def probe(self, code):
        place = self.root / "clone.rbxlx"
        place.write_text(PLACE, encoding="utf-8")
        report = playtest.play_test({"file": str(place), "_binary": self.binary, "user": -3,
                                     "seconds": 4, "probe": SETUP + code})
        self.assertEqual(report["http"], "off")
        self.assertEqual(report["datastores"], {"mode": "memory"})
        self.assertTrue(report["probe"].get("finished"), report.get("problems"))
        return report["probe"]["value"]

    def test_program_preserves_children_and_attributes_and_proves_destination(self):
        fields = {"path": "Workspace.Original", "parent": "ReplicatedStorage", "name": "Copy.01"}
        code = observer_clone.code(fields, TOKEN)
        result = self.probe("local answer = (function()\n" + code + """
end)()
local copy = game:GetService("ReplicatedStorage"):FindFirstChild("Copy.01")
assert(copy and copy ~= source and copy.Child ~= child)
assert(copy.Child:GetAttribute("Marker") == 42)
copy.Child:SetAttribute("Marker", 7)
assert(child:GetAttribute("Marker") == 42)
return answer
""")
        self.assertTrue(observer_clone.identified(result, TOKEN, fields), result)
        self.assertEqual(result["descendants"], 1)
        self.assertEqual(result["path_segments"], ["ReplicatedStorage", "Copy.01"])

    def test_program_refuses_a_partial_tree_without_creating_a_copy(self):
        fields = {"path": "Workspace.Original", "name": "Copy"}
        result = self.probe("child.Archivable = false\nlocal ok, err = pcall(function()\n"
                            + observer_clone.code(fields, TOKEN) + """
end)
assert(not ok and tostring(err):find("Archivable"))
return workspace:FindFirstChild("Copy") == nil and child.Parent == source
""")
        self.assertIs(result, True)
