import unittest
from unittest.mock import patch

import test_workflow as fixtures
from studioworkflow import bridge
from studioworkflow.bridge import atomic_write, read_text


class VerifyTest(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)

    def test_matching_place_is_in_sync(self):
        self.snapshot()
        result = self.workspace.verify("main")
        self.assertTrue(result["in_sync"])
        self.assertEqual((result["scripts"], result["matching"], result["differing_count"]), (1, 1, 0))

    def test_reports_differing_local_only_and_missing_files(self):
        other = "ServerScriptService/Other.server.luau"
        self.snapshot([self.record(), self.record("return 'other'\n", path=other)])
        self.local("return 2\n")
        self.workspace.work_file("main", other).unlink()
        atomic_write(self.workspace.work_file("main", "ServerScriptService/New.server.luau"), "return 3\n")
        result = self.workspace.verify("main")
        self.assertFalse(result["in_sync"])
        self.assertEqual([item["path"] for item in result["differing"]], [self.path])
        self.assertEqual(result["differing"][0]["sync"], "not_scanned")
        self.assertEqual(result["local_only"], ["ServerScriptService/New.server.luau"])
        self.assertEqual(result["missing_local"], [other])
        self.assertEqual(result["matching"], 0)

    def test_line_endings_are_listed_apart_and_only_an_edit_that_would_not_leave_counts(self):
        other = "ReplicatedStorage/Other.luau"
        self.snapshot([self.record("return 1\n-- end\n"), self.record("return 2\n", path=other)])
        self.local("return 1\r\n-- end\r\n")
        result = self.workspace.verify("main")
        self.assertTrue(result["in_sync"])
        self.assertEqual((result["matching"], result["differing_count"], result["line_endings_only_count"]), (1, 0, 1))
        self.assertEqual(result["line_endings_only"], [{"path": self.path, "sync": "not_scanned"}])
        with self.workspace.connect() as connection:
            connection.execute("INSERT INTO autosync VALUES('main',?,'x',0,'package','',NULL)", (self.path,))
        self.assertFalse(self.workspace.verify("main")["in_sync"], "A package is never sent")
        with self.workspace.connect() as connection:
            connection.execute("DELETE FROM autosync")
        atomic_write(self.workspace.work_file("main", other), "return 3\r\n")
        result = self.workspace.verify("main")
        self.assertFalse(result["in_sync"])
        self.assertEqual([item["path"] for item in result["differing"]], [other])
        self.assertEqual(result["line_endings_only_count"], 1)
        atomic_write(self.workspace.work_file("main", other), "return 2\n")
        with self.workspace.connect() as connection:
            connection.execute("DELETE FROM file_bases WHERE path=?", (self.path,))  # an index of an older bridge
        result = self.workspace.verify("main")
        self.assertFalse(result["in_sync"], "No later save of this file would be sent")
        self.assertEqual(result["line_endings_only"], [{"path": self.path, "sync": "unbased"}])
        self.assertEqual(self.workspace.rebase("main", self.path)["action"], "take_studio")
        self.assertTrue(self.workspace.verify("main")["in_sync"])

    def test_an_inventory_binds_a_file_with_other_line_endings_and_one_held_open_stops_nothing(self):
        other = "ReplicatedStorage/Other.luau"
        records = [self.record("return 1\n"), self.record("return 2\n", path=other)]
        file = self.workspace.work_file("main", self.path)

        def held_open(path, *arguments, **options):
            if path == file:
                raise PermissionError(13, "in use", str(path))
            atomic_write(path, *arguments, **options)

        self.local("return 1\r\n")
        with patch.object(bridge, "atomic_write", held_open):
            self.snapshot(records)
            result = self.workspace.verify("main")
            self.assertEqual((result["state"], result["in_sync"], result["matching"]), ("ready", False, 1))
            self.assertEqual(result["line_endings_only"], [{"path": self.path, "sync": "unbased"}])
            self.post("/changes", scripts=records[:1])
            self.assertEqual(self.workspace.verify("main")["line_endings_only"], [{"path": self.path, "sync": "unbased"}])
        self.assertEqual(read_text(file), "return 1\r\n")
        self.snapshot(records)
        self.assertEqual(read_text(file), "return 1\n")
        self.assertTrue(self.workspace.verify("main")["in_sync"])
        self.assertEqual(self.workspace.changes("main")["changes"], [])

    def test_groups_ambiguous_siblings_with_a_rename_suggestion(self):
        records = []
        for number in (1, 2):
            record = self.record(f"return {number}\n", path=f"ServerScriptService/Folder/Spawner~{number}.server.luau")
            record["metadata"] = {"instance_id": f"id-{number}", "ambiguous": True}
            records.append(record)
        nested = self.record("return 3\n", path="ReplicatedStorage/Shared~2/Util.luau")
        nested["metadata"] = {"instance_id": "id-3", "ambiguous": True}
        self.snapshot([self.record(), *records, nested])
        result = self.workspace.verify("main")
        self.assertEqual(result["ambiguous_scripts"], 3)
        self.assertEqual(result["ambiguous_groups"], len(result["ambiguous"]))
        self.assertNotIn("ambiguous_count", result)
        groups = {group["name"]: group for group in result["ambiguous"]}
        self.assertEqual(groups["Spawner"]["parent"], "ServerScriptService/Folder")
        self.assertEqual(len(groups["Spawner"]["scripts"]), 2)
        self.assertEqual(groups["Shared"]["parent"], "ReplicatedStorage")
        self.assertIn("Rename", groups["Shared"]["suggestion"])

    def test_limit_bounds_each_list(self):
        self.snapshot([self.record(path=f"ReplicatedStorage/M{number}.luau") for number in range(5)])
        for number in range(5):
            atomic_write(self.workspace.work_file("main", f"ReplicatedStorage/M{number}.luau"), "changed\n")
        result = self.workspace.verify("main", limit=2)
        self.assertEqual(len(result["differing"]), 2)
        self.assertEqual(result["differing_count"], 5)


if __name__ == "__main__":
    unittest.main()
