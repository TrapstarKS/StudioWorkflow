import json
from pathlib import Path
import unittest
from unittest import mock

from studioworkflow import rbxl, rbxl_batch, syntax


class ReaderValidationTest(unittest.TestCase):
    def test_scan_structure_rejected_before_first_read(self):
        for fields in ({"group_by": "match", "properties": ["Name"]}, {"group_by": "value"},
                       {"group_by": "property", "properties": []}, {"properties": [""]},
                       {"pattern": "\u00e7" * 501}):
            with self.subTest(fields=fields), mock.patch.object(rbxl, "rbxl_query") as query:
                with self.assertRaisesRegex(ValueError, "request 2:"):
                    rbxl_batch.read(Path("example.rbxl"), [{}, {"action": "scan", **fields}])
                query.assert_not_called()

    def test_invalid_run_fields_never_start_the_reader(self):
        for fields in ({"code": 1}, {"script": False}, {"code": ""}, {"code": "return", "args": {}},
                       {"code": "return", "args": False}, {"code": "return", "args": ""}):
            with self.subTest(fields=fields), mock.patch.object(rbxl, "query_binary") as binary:
                with self.assertRaises(ValueError):
                    rbxl.rbxl_query({"file": "example.rbxl", "action": "run", **fields}, keep_open=False)
                binary.assert_not_called()

    def test_single_use_checker_cannot_report_success_after_a_partial_read(self):
        for report in ({"checked": 0, "errors": []}, {"checked": True, "errors": []},
                       {"checked": 1, "errors": {}}, None):
            with self.subTest(report=report), mock.patch.object(syntax.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=json.dumps(report))
                with self.assertRaisesRegex(RuntimeError, "complete report"):
                    syntax._once("checker", ["a.luau"])

    def test_single_use_checker_cannot_split_one_path_into_two(self):
        with mock.patch.object(syntax.subprocess, "run") as run:
            for path in ("a\nb.luau", "a.luau\r"):
                with self.assertRaisesRegex(ValueError, "line breaks"):
                    syntax._once("checker", [path])
            run.assert_not_called()
