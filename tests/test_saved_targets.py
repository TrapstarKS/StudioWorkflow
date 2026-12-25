"""Synthetic Open Cloud responses and a disposable rbx_query protocol double."""

import contextlib
import gzip
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

from studioworkflow import __main__ as cli
from studioworkflow import config, mcp, packages, rbxl, saved_content, studio


BASE = {"path": ["Workspace", "Door"], "class": "Part"}
FLAG = {**BASE, "property": "Anchored", "type": "Bool", "expected": True}
LABEL = {**BASE, "attribute": "Label", "type": "String", "expected": "private-é"}
SOURCE = "synthetic source"


def page(text):
    return dict(offset=0, total_chars=len(text), returned_chars=len(text), truncated=False, next_offset=None)


class SavedTargets(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = {"places": {"demo": {"place_id": 1}}}
        self.enterContext(mock.patch.object(config, "read_config", return_value=project))
        self.enterContext(mock.patch.object(mcp, "read_config", return_value=project))
        self.game = mcp.Game(self.root)
        for name in ("open_place", "close_place", "save_place", "save_status", "upload_place"):
            self.enterContext(mock.patch.object(studio, name, side_effect=AssertionError))
        self.enterContext(mock.patch.object(self.game, "studio", side_effect=AssertionError))
        self.enterContext(mock.patch.object(self.game, "live", side_effect=AssertionError))
        self.enterContext(mock.patch.object(saved_content, "build_opener", side_effect=AssertionError))
        self.key = self.enterContext(mock.patch.object(packages, "read_key", return_value=object()))
        self.latest = self.enterContext(mock.patch.object(studio, "latest_saved_version", return_value=17))
        self.fetch = self.enterContext(mock.patch.object(studio, "download_place", return_value=b"<roblox!fixture"))
        self.enterContext(mock.patch.object(rbxl, "query_binary", return_value=self.root / "query"))
        self.server = self.enterContext(mock.patch.object(rbxl, "Server"))
        self.reader = self.server.return_value
        self.reader.ready.return_value = True
        self.reader.ask.side_effect = self.ask
        self.patch = {}
        self.parent = {}
        self.attr = {"Label": {"type": "String", "value": LABEL["expected"]},
                     "Switch": {"type": "Bool", "value": False},
                     "Count": {"type": "Int32", "value": 2},
                     "Points": {"type": "Float64", "value": 4.0}}

    def test_a_version_that_was_not_read_says_which_cause_it_was(self):
        def answered(status):
            return HTTPError("https://example.invalid/private", status, "private", {}, None)

        missing = packages.APIKeyError("Set package_api_key_file with init --package-key-file PATH")
        for source, failure, said in (
                (self.key, missing, "Set package_api_key_file with init --package-key-file PATH. "),
                (self.fetch, answered(403), "Roblox refused the Open Cloud key (403). Run key-check. "),
                (self.fetch, answered(404), "Roblox found no version 17 of this place (404). Check the number and that the key can "
                                            "read this place. "),
                (self.latest, answered(404), "Roblox found no saved version of this place (404). Check the number and that the key "
                                             "can read this place. "),
                (self.fetch, answered(503), "Roblox answered 503. Try again later. "),
                (self.fetch, URLError("private"), "Roblox did not answer. Check the network and try again. "),
                (self.fetch, ValueError("private"), "Check the version number and Open Cloud access. ")):
            source.side_effect = failure
            with self.subTest(failure=failure), self.assertRaises(RuntimeError) as refused:
                saved_content.verify(self.root, "demo", targets=[FLAG])
            source.side_effect = None
            self.assertEqual(str(refused.exception), f"Cannot read this saved version. {said}Nothing was compared.")

    def ask(self, query, *, timeout):
        self.assertEqual(query["action"], "get")
        self.assertTrue(0 < timeout <= rbxl.REQUEST_SECONDS)
        self.assertEqual(Path(query["file"]).read_bytes(), b"<roblox!fixture")
        answer = {key: query[key] for key in ("file", "path", "action")}
        answer["name"] = query["path"].split(".")[-1]
        if not query["properties"]:
            return {**answer, **self.parent}
        self.assertEqual(query["offset"], 0)
        if query["properties"] == ["Source"]:
            return {**answer, "class": "ModuleScript", "properties": {"Source": SOURCE},
                    "source_length": len(SOURCE), "pages": {"Source": page(SOURCE)}, "next_offset": None}
        values = {}
        answer.update({"class": "Part", "properties": values, "pages": {}, "next_offset": None})
        if "Anchored" in query["properties"]:
            values["Anchored"] = True
        if "Attributes" in query["properties"]:
            self.assertIs(query["decode_attributes"], True)
            values["Attributes"] = self.attr
            answer.update(attribute_status="ok", attribute_count=len(self.attr),
                          attribute_pages={"Label": page(LABEL["expected"])}, attribute_next_offset=None)
        return {**answer, **self.patch}

    def inspect(self, *targets, **options):
        return mcp.call_tool(self.game, "studio", {"action": "saved", "targets": list(targets), **options})

    def command(self, text, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(text)):
            code = cli.main(["--root", str(self.root), "studio-saved", "--place", "demo", "--targets", "-", *args])
        return code, json.loads(out.getvalue() or err.getvalue())

    def test_one_file_one_reader_and_one_query_for_all_fields_of_an_instance(self):
        extra = [{**BASE, "attribute": name, "type": kind, "expected": value}
                 for name, kind, value in (("Switch", "Bool", False), ("Count", "Int32", 2), ("Points", "Float64", 4))]
        digest = hashlib.sha256(SOURCE.encode()).hexdigest()
        output = self.inspect(FLAG, LABEL, *extra, paths=["Workspace/Logic.luau"], version=7, sha256=digest)
        self.latest.assert_not_called()
        self.fetch.assert_called_once()
        self.assertEqual(self.fetch.call_args.args, (self.key.return_value, 1, 7))
        self.server.assert_called_once()
        self.reader.close.assert_called_once()
        requests = [call.args[0] for call in self.reader.ask.call_args_list]
        self.assertEqual([q["properties"] for q in requests], [[], ["Source"], ["Anchored", "Attributes"]])
        self.assertEqual(len({q["file"] for q in requests}), 1)
        self.assertFalse(Path(requests[0]["file"]).exists())
        self.assertIs(output["ok"], True)
        self.assertTrue(output["read_only"])
        self.assertNotIn("safe_to_close", output)
        self.assertNotIn("receipt_confirmed", output)
        self.assertEqual(output["scripts"][0]["saved_sha"], digest)
        self.assertEqual(output["scripts"][0]["version"], 7)
        self.assertEqual(output["targets"], [{"index": i, "version": 7, "contained": True} for i in range(5)])
        for private in (SOURCE, LABEL["expected"], "Switch", "Door"):
            self.assertNotIn(private, json.dumps(output, ensure_ascii=False))

    def test_targets_only_stdin_and_latest_once(self):
        code, result = self.command(json.dumps([LABEL]))
        self.assertEqual(code, 0)
        self.assertEqual(result["scripts"], [])
        self.assertEqual(result["targets"], [{"index": 0, "version": 17, "contained": True}])
        self.assertNotIn("private", json.dumps(result))
        self.latest.assert_called_once()
        self.fetch.assert_called_once()
        self.assertIs(self.latest.call_args.kwargs["proof_reader"], self.fetch.call_args.kwargs["proof_reader"])
        self.assertEqual(self.fetch.call_args.args[2], 17)
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_mixed_selection_also_takes_a_local_snapshot_without_a_digest(self):
        path = self.root / "studio" / "demo" / "Files" / "Workspace" / "Logic.luau"
        path.parent.mkdir(parents=True)
        path.write_bytes(SOURCE.encode())
        result = self.inspect(FLAG, paths=["studio/demo/Files/Workspace/Logic.luau"])
        self.assertIs(result["ok"], True)
        self.assertEqual(result["scripts"][0]["local_sha"], hashlib.sha256(SOURCE.encode()).hexdigest())
        self.assertEqual(result["targets"][0]["version"], result["scripts"][0]["version"])
        self.fetch.assert_called_once()

    def test_absence_and_divergence_are_distinct_and_do_not_echo_values(self):
        targets = [{**FLAG, "expected": False}, {**LABEL, "expected": "secret"},
                   {**LABEL, "attribute": "Unknown", "expected": ""},
                   {**LABEL, "attribute": "Count", "type": "Float64", "expected": 2}]
        code, result = self.command(json.dumps(targets))
        self.assertEqual(code, 1)
        self.assertEqual([row["contained"] for row in result["targets"]], [False, False, None, False])
        self.assertEqual(result["targets"][2]["reason"], "attribute_unavailable")
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("private", json.dumps(result))

    def test_combined_proof_needs_every_hash_and_target(self):
        for digest, anchored in (("a" * 64, True), (hashlib.sha256(SOURCE.encode()).hexdigest(), False)):
            report = self.inspect({**FLAG, "expected": anchored}, paths=["Workspace/Logic.luau"], sha256=digest)
            self.assertFalse(report["ok"])
            self.assertIs(report["scripts"][0]["contained"], not anchored)
            self.assertIs(report["targets"][0]["contained"], anchored)

    def test_ambiguous_prefix_dotted_join_and_wrong_leaf_never_prove(self):
        for parent in ({"ambiguous": True}, {"name": "Root.Workspace"}, {"error": "private"}):
            self.parent = parent
            result = self.inspect(FLAG)
            self.assertIsNone(result["targets"][0]["contained"])
            self.assertNotIn("private", str(result))
        self.parent = {}
        for patch in ({"ambiguous": True}, {"class": "MeshPart"}, {"name": "Other"}, {"path": "other"},
                      {"file": "other"}, {"action": "find"}, {"stored_as": {"Anchored": "Other"}},
                      {"properties": {}, "missing": ["Anchored"]}, {"missing": ["Anchored"]}, {"defaults": ["Anchored"]},
                      {"properties": {"Anchored": 1}}, {"pages": None}, {"next_offset": False}):
            self.patch = patch
            with self.subTest(patch=patch):
                self.assertIsNone(self.inspect(FLAG)["targets"][0]["contained"])

    def test_no_proof_from_partial_or_untyped_attributes(self):
        for patch in ({"attribute_status": "partial"}, {"attribute_status": "limit_exceeded"},
                      {"attribute_status": "invalid_or_unsupported"}, {"attribute_count": 3},
                      {"attribute_pages": {}}, {"attribute_next_offset": 1},
                      {"attribute_pages": {"Label": {**page(LABEL["expected"]), "truncated": True}}},
                      {"properties": {"Attributes": {"Label": {"error": "private"}}}}):
            self.patch = patch
            result = self.inspect(LABEL)
            self.assertIsNone(result["targets"][0]["contained"])
            self.assertNotIn("private", str(result))
        self.patch = {}
        for bad in (False, float("nan"), "4.0"):
            self.attr["Points"]["value"] = bad
            row = self.inspect({**LABEL, "attribute": "Points", "type": "Float64", "expected": 4})["targets"][0]
            self.assertIsNone(row["contained"])

    def test_even_a_consistent_first_page_is_not_an_exact_string(self):
        prefix = "x" * saved_content.MAX_TEXT
        self.attr["Label"]["value"] = prefix
        self.patch = {"attribute_pages": {"Label": {**page(prefix), "total_chars": len(prefix) + 1,
                                                   "truncated": True, "next_offset": len(prefix)}},
                      "next_offset": len(prefix), "attribute_next_offset": len(prefix)}
        row = self.inspect({**LABEL, "expected": prefix})["targets"][0]
        self.assertIsNone(row["contained"])
        self.assertEqual(self.reader.ask.call_count, 2)

    def test_lost_reader_does_not_restart_or_download_again(self):
        self.reader.ask.side_effect = TimeoutError
        result = self.inspect(FLAG, {**FLAG, "path": ["Workspace", "Second"]})
        self.assertFalse(result["ok"])
        self.assertEqual([r["reason"] for r in result["targets"]], ["query_timeout"] * 2)
        self.reader.ask.assert_called_once()
        self.reader.close.assert_called_once()
        self.fetch.assert_called_once()

    def test_invalid_targets_refused_before_access(self):
        rejected = [None, [], [FLAG, FLAG], [FLAG] * 33, [FLAG, {**LABEL, "class": "Model"}]]
        rejected.extend([[{**FLAG, "path": p}] for p in
                         ("Workspace.Door", [], ["A", ""], ["A.B"], ["Door~2"], [" Door"], ["A"] * 33)])
        rejected.extend([[{**FLAG, **bad}] for bad in ({"class": ""}, {"attribute": "Data"}, {"expected": 1},
                                                       {"type": "Int32", "expected": 1}, {"property": "Source"},
                                                       {"extra": "secret"})])
        rejected.extend([[{**LABEL, "type": kind, "expected": value}] for kind, value in
                         (("String", "x" * 1025), ("Int32", True), ("Int32", 2**31), ("Float64", 2**53),
                          ("Float64", 1.5), ("CFrame", []))])
        for targets in rejected:
            with self.assertRaises(mcp.ToolError):
                self.inspect(targets=targets)
        for options in ({"version": 0}, {"version": True}, {"sha256": "a" * 64},
                        {"paths": ["studio/other/Files/Workspace/X.luau"]}):
            with self.assertRaises(mcp.ToolError):
                self.inspect(FLAG, **options)
        for invalid in ("null", "-", '{"secret":1,"secret":2}', "x" * 65537):
            code, reply = self.command(invalid)
            self.assertEqual(code, 1)
            self.assertNotIn("secret", str(reply))
        self.key.assert_not_called()
        self.fetch.assert_not_called()

    def test_mcp_rejects_incomplete_or_wrong_version_target_reports(self):
        row = {"index": 0, "contained": True, "version": 7}
        for bad in ([], [{**row, "index": False}], [{**row, "version": 8}], [{**row, "contained": 1}],
                    [{**row, "expected": "private"}]):
            report = {"place": "demo", "ok": True, "scripts": [], "version": 7, "targets": bad, "read_only": True}
            with mock.patch.object(self.game, "cli", return_value=report), self.assertRaises(mcp.ToolError):
                self.inspect(FLAG, version=7)


class BoundedReads(unittest.TestCase):
    def setUp(self):
        self.reader = saved_content._ProofReader()
        self.enterContext(mock.patch.object(packages, "tls_context", return_value=None))
        self.opener = self.enterContext(mock.patch.object(saved_content, "build_opener")).return_value
        self.enterContext(mock.patch.object(studio, "urlopen", side_effect=AssertionError))
        self.enterContext(mock.patch.object(packages, "call", side_effect=AssertionError))

    @staticmethod
    def reply(data):
        response = io.BytesIO(data)
        response.status = 200
        response.getheader = lambda name: str(len(data)) if name == "Content-Length" else None
        return response

    def test_identity_mismatch_and_empty_page_cannot_poll_for_a_replacement(self):
        for listing in ({"assetVersions": [{"path": "assets/2/versions/7"}]},
                        {"assetVersions": [], "nextPageToken": "unused"}):
            self.opener.open.reset_mock()
            self.opener.open.return_value = self.reply(json.dumps(listing).encode())
            with self.assertRaises(ValueError):
                studio.latest_saved_version("synthetic", 1, proof_reader=self.reader)
            self.opener.open.assert_called_once()

    def test_delivery_is_pinned_and_the_second_request_carries_no_key(self):
        url = "https://example.rbxcdn.com/fixture"
        self.opener.open.side_effect = [self.reply(json.dumps({"location": url}).encode()),
                                        self.reply(gzip.compress(b"<roblox!synthetic"))]
        data = studio.download_place("synthetic", 1, 17, proof_reader=self.reader)
        self.assertEqual(data, b"<roblox!synthetic")
        first, second = self.opener.open.call_args_list
        self.assertTrue(first.args[0].full_url.endswith("/assetId/1/version/17"))
        self.assertEqual(second.args, (url,))
        self.assertIsNone(saved_content._NoRedirect().redirect_request(None))

    def test_metadata_size_and_duplicate_keys_are_checked_before_delivery(self):
        for raw in (b'{"location":"one","location":"two"}', b" " * 65537):
            self.opener.open.reset_mock()
            self.opener.open.return_value = self.reply(raw)
            with self.assertRaises(ValueError):
                studio.download_place("synthetic", 1, 17, proof_reader=self.reader)
            self.opener.open.assert_called_once()

    def test_refuse_foreign_locations_and_bound_decompression(self):
        for url in ("file:///example", "http://t.rbxcdn.com/test", "https://t.rbxcdn.com.invalid/test",
                    "https://t.rbxcdn.com@invalid/test"):
            with self.assertRaises(ValueError):
                self.reader.place(url)
        self.opener.open.assert_not_called()
        for raw in (b"X" * 100, gzip.compress(b"X" * 100)):
            self.opener.open.return_value = self.reply(raw)
            with mock.patch.object(saved_content, "MAX_PLACE", 64), self.assertRaises(ValueError):
                self.reader.place("https://t.rbxcdn.com/fixture")
