from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from studioworkflow import __main__ as cli, rbxl, rbxl_batch


class RbxlBatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "city.rbxl"
        self.file.touch()
        self.enterContext(mock.patch.object(rbxl, "KEEP_OPEN", False))
        self.query = self.enterContext(mock.patch.object(rbxl, "rbxl_query", return_value={}))
        self.close = self.enterContext(mock.patch.object(rbxl, "close_server"))

    def invoke(self, plan, data=b""):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), io.TextIOWrapper(io.BytesIO(data), "cp1252") as stream, \
                mock.patch("sys.stdin", stream):
            code = cli.main(["--root", str(self.root), "rbxl-batch", "--file", str(self.file), str(plan)])
        return code, out.getvalue(), err.getvalue()

    def test_cli_reads_utf8_from_stdin_and_prints_one_compact_ascii_line(self):
        name = "Port\u00e3o"
        self.query.return_value = {"matches": [{"name": name}], "truncated": True}
        plan = [{"action": "find", "name": name}]
        code, out, err = self.invoke("-", json.dumps(plan, ensure_ascii=False).encode("utf-8-sig"))
        self.assertEqual((code, err), (0, ""))
        self.query.assert_called_once_with({"file": str(self.file), **plan[0]}, keep_open=True)
        expected = {"ok": True, "results": [self.query.return_value]}
        self.assertEqual(out, json.dumps(expected, separators=(",", ":")) + "\n")

    def test_cli_plan_file_preserves_prints_and_prior_results_on_script_error(self):
        plan = self.root / "reads.json"
        plan.write_text('[{}, {"action":"run","code":"error(1)"}, {}]', encoding="utf-16")
        error = ValueError("script:1: 1")
        error.details = {"output": "one\n", "output_chars": 8, "next_offset": 4}
        first = {"nodes": []}
        self.query.side_effect = [first, error]
        code, out, err = self.invoke(plan)
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out), {"ok": False, "failed": 2, "error": str(error),
                                           "results": [first], **error.details})
        self.assertEqual(self.query.call_count, 2)
        self.close.assert_called_once_with()

    def test_cli_reports_plan_errors_on_stderr_before_querying(self):
        for data, message in ((b'[{"depth":1,"depth":2}]', "Duplicate JSON field"),
                              (b'[{},{"file":"other.rbxl"}]', "request 2:"),
                              (b'[{},{"action":"scan","group_by":"size"}]', "request 2: group_by"),
                              (b"[{}]" + b" " * (1024 * 1024), "1 MiB")):
            with self.subTest(message=message):
                code, out, err = self.invoke("-", data)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(message, json.loads(err)["error"])
        self.query.assert_not_called()

    def test_cli_reports_initial_stat_failure_as_the_first_failed_read(self):
        with mock.patch.object(rbxl_batch, "_stamp", side_effect=PermissionError("cannot stat city.rbxl")):
            code, out, err = self.invoke("-", b"[{}, {}]")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out), {"ok": False, "failed": 1, "error": "cannot stat city.rbxl", "results": []})
        self.query.assert_not_called()
        self.close.assert_called_once_with()

    def test_reader_error_is_truncated_only_after_4096_characters(self):
        prefix = "\u00e7" * 4096
        for tail, suffix in (("", ""), ("x", " [error truncated]")):
            with self.subTest(tail=tail):
                error = ValueError(prefix + tail)
                error.details = {"output": "before\n"}
                self.query.side_effect = [{}, error]
                result = rbxl_batch.read(self.file, [{}, {"action": "run", "code": "error(1)"}])
                self.assertEqual(result, {"ok": False, "failed": 2, "error": prefix + suffix,
                                          "results": [{}], "output": "before\n"})

    def test_request_count(self):
        for plan in (None, {}, [], [{}] * 65):
            with self.subTest(plan=plan), self.assertRaisesRegex(ValueError, "1 to 64"):
                rbxl_batch.read(self.file, plan)
        self.query.assert_not_called()
        self.assertEqual(rbxl_batch.read(self.file, [{}] * 64), {"ok": True, "results": [{}] * 64})
        self.assertEqual(self.query.call_count, 64)

    def test_checks_the_whole_plan_before_opening_the_reader(self):
        for item in (None, {"action": []}, {"action": "export", "path": "A", "out": "a.rbxm"},
                     {"file": "other.rbxl"}, {"file": str(self.file)}, {"out": "a.rbxm"}, {"pattern": "x"},
                     {"depth": True}, {"depth": 1001}, {"limit": 0}, {"limit": 1001}, {"action": "find"},
                     {"action": "find", "name": ""}, {"action": "scan", "context": 501},
                     {"action": "scan", "group_by": []}, {"action": "scan", "path": "A"},
                     {"action": "scan", "properties": [1]}, {"action": "scan", "properties": None},
                     {"action": "get"}, {"action": "get", "path": "A", "offset": -1},
                     {"action": "get", "path": "A", "decode_attributes": 1}, {"action": "run"},
                     {"action": "run", "script": "-"}, {"action": "run", "code": "x", "script": "x"},
                     {"action": "run", "code": "x", "timeout": 51}, {"action": "run", "code": "x", "args": ""},
                     {"action": "run", "code": "x", "args": [1]}, {"action": "run", "code": "x", "max_chars": 16001}):
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, "^request 2:"):
                rbxl_batch.read(self.file, [{}, item])
        self.query.assert_not_called()
        self.close.assert_not_called()

    def test_mixed_reads_share_one_file_in_plan_order_and_close_once(self):
        reader = mock.Mock()
        reader.attach_mock(self.query, "read")
        reader.attach_mock(self.close, "close")
        plan = [{"depth": 1, "limit": 1000},
                {"action": "find", "class": "Part", "under": "Map"},
                {"action": "scan", "pattern": "door", "context": 0, "group_by": "class"},
                {"action": "get", "path": "A", "properties": ["Source"], "offset": 0, "max_chars": 1},
                {"action": "run", "script": "read.luau", "args": ["-x"], "timeout": 50}]
        answers = [{"nodes": []}, {"matches": []}, {"groups": []}, {"next_offset": 1}, {"returned": 0}]
        self.query.side_effect = answers
        result = rbxl_batch.read(self.file, plan)
        self.assertEqual(result, {"ok": True, "results": answers})
        self.assertEqual(plan[-1]["script"], "read.luau")
        expected = [*plan[:-1], {**plan[-1], "script": str(Path("read.luau").resolve())}]
        reads = [mock.call.read({"file": str(self.file), "action": "tree", **item}, keep_open=True) for item in expected]
        self.assertEqual(reader.mock_calls, [*reads, mock.call.close()])
        self.assertFalse(rbxl.KEEP_OPEN)

    def test_leaves_an_existing_mcp_reader_open_even_on_failure(self):
        self.query.side_effect = [{}, RuntimeError("bad response")]
        with mock.patch.object(rbxl, "KEEP_OPEN", True):
            result = rbxl_batch.read(self.file, [{}, {}])
        self.assertEqual(result, {"ok": False, "failed": 2, "error": "bad response", "results": [{}]})
        self.close.assert_not_called()

    def test_timeout_stops_before_the_next_read_and_closes_the_reader(self):
        for error in (TimeoutError("no response"), subprocess.TimeoutExpired("rbx_query", 120)):
            with self.subTest(error=error):
                self.query.reset_mock()
                self.close.reset_mock()
                self.query.side_effect = [{}, error]
                result = rbxl_batch.read(self.file, [{}, {}, {}])
                self.assertEqual(result, {"ok": False, "failed": 2, "error": str(error), "results": [{}]})
                self.assertEqual(self.query.call_count, 2)
                self.close.assert_called_once_with()

    def test_cli_interrupt_closes_the_reader_without_returning_a_partial_answer(self):
        self.query.side_effect = [{}, KeyboardInterrupt()]
        self.assertEqual(self.invoke("-", b"[{}, {}, {}]"), (130, "", ""))
        self.close.assert_called_once_with()

    def test_discards_the_read_during_which_the_file_changed_even_with_the_same_mtime(self):
        def read(request, *, keep_open):
            if request["depth"] == 2:
                stat = self.file.stat()
                self.file.write_bytes(b"changed")
                os.utime(self.file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            return {"depth": request["depth"]}

        self.query.side_effect = read
        result = rbxl_batch.read(self.file, [{"depth": i} for i in (1, 2, 3)])
        self.assertFalse(result["ok"])
        self.assertEqual((result["failed"], result["results"]), (2, [{"depth": 1}]))
        self.assertIn("file changed", result["error"])
        self.assertEqual(self.query.call_count, 2)
        self.close.assert_called_once_with()

    def test_counts_compact_ascii_bytes_across_results_and_accepts_the_exact_limit(self):
        answers = [{"x": 1}, {"k": "\u00e7"}, {}, {}]
        self.query.side_effect = answers
        with mock.patch.object(rbxl_batch, "MAX_BYTES", len(r'{"x":1}{"k":"\u00e7"}')):
            result = rbxl_batch.read(self.file, [{}, {}, {}, {}])
        self.assertFalse(result["ok"])
        self.assertEqual((result["failed"], result["results"]), (3, answers[:2]))
        self.assertIn("combined results", result["error"])
        self.assertEqual(self.query.call_count, 3)
        self.close.assert_called_once_with()
