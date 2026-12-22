"""Disposable snapshots, interrupted captures and CLI guardrails. No connected services."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import bridge, config, edit_owner, mcp, packages, performance, play_process, play_video
from studioworkflow import play_recovery, playtest, rbxl, saved_content, studio


def digest(data):
    return hashlib.sha256(data.encode()).hexdigest()


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = {"places": {"demo": {"place_id": 1}}}

    def command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = cli.main(["--root", str(self.root), *args])
        return result, json.loads(out.getvalue() or err.getvalue())


class Interrupted(Case):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.root / "play_test"))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.root / "play_test"))
        self.run = self.enterContext(mock.patch.object(play_process, "run"))
        self.encode = self.enterContext(mock.patch.object(play_video, "publish"))
        self.file = self.root / "fixture.rbxl"
        self.file.write_bytes(b"fixture")
        self.area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        self.steps = [{"wait": 1}, {"capture": True}, {"run": "fixture"}]

    def line(self, i, /, **kwargs):
        row = {"schema": 1, "run": self.area.run.name, "i": i, "partial": True, "step_ok": True,
               "simulation_tick": i, "frames": int(i >= 2), "action": ("wait", "capture", "run")[i - 1]}
        return json.dumps({**row, **kwargs}).encode() + b"\n"

    def launch(self, entries, *, code=0xC0000409, output="unstructured", **options):
        folder = self.area.new_run()

        def interrupted(*args, **kwargs):
            entries(folder / "report.jsonl")
            if code is None:
                raise subprocess.TimeoutExpired("fixture", 1)
            return subprocess.CompletedProcess([], code, output, "private failure")

        self.run.side_effect = interrupted
        return playtest.play_test({"file": str(self.file), "capture_dir": str(folder), "steps": self.steps, **options})

    def test_crash_keeps_only_complete_steps_and_never_replays(self):
        report = self.launch(lambda path: path.write_bytes(self.line(1) + self.line(2) + self.line(3)[:-1]))
        self.run.assert_called_once()
        self.assertFalse(report["ok"])
        self.assertTrue(report["crashed"])
        self.assertTrue(report["partial"])
        self.assertTrue(report["journal"]["truncated"])
        self.assertEqual(report["exit_code_hex"], "0xC0000409")
        self.assertEqual(report["last_step"], 2)
        self.assertEqual(report["steps"][0]["action"], "capture")
        self.assertEqual(report["steps_omitted"], 1)
        complete = json.loads(Path(report["log"]).read_text())
        self.assertEqual([row["i"] for row in complete["steps"]], [1, 2])
        self.assertNotIn("private failure", json.dumps(complete))
        self.assertNotIn("unstructured", json.dumps(complete))

    def test_crash_even_after_all_steps_cannot_publish_a_reference(self):
        sentinel = "SW_TEST_SECRET_OMITTED_STEP_VALUE"
        report = self.launch(lambda path: path.write_bytes(self.line(1) + self.line(2) + self.line(3, value=sentinel)),
                             output='{"ok":true}', report="full")
        self.assertFalse(report["ok"])
        self.assertEqual(report["last_step"], 3)
        self.assertTrue(report["steps"][-1]["value_omitted"])
        self.assertNotIn(sentinel, json.dumps(report))
        self.assertNotIn(sentinel, Path(report["log"]).read_text(encoding="utf-8"))
        with mock.patch.object(performance, "_save") as save:
            performance.finish(object(), SimpleNamespace(result=report, error=None, cancelled=False))
        self.assertEqual(report["perf_comparison"]["status"], "inconclusive")
        save.assert_not_called()

    def test_untrusted_rows_never_extend_a_valid_prefix(self):
        for field in ({"run": "other-run"}, {"i": 1}, {"step_ok": 1}, {"partial": False},
                      {"simulation_tick": 0}, {"frames": 2}, {"frames": 0}, {"action": "run"},
                      {"schema": True}, {"ok": True}, {"value": "x" * play_recovery.MAX_LINE}):
            with self.subTest(field=list(field)):
                report = self.launch(lambda p: p.write_bytes(self.line(1) + self.line(2, **field) + self.line(3)))
                self.assertEqual(report["last_step"], 1)
                self.assertTrue(report["journal"]["truncated"])
        report = self.launch(lambda p: p.write_bytes(self.line(1).replace(b"{", b'{"schema":1,', 1)))
        self.assertIsNone(report["last_step"])

    def test_failed_step_stops_recovery_unless_optional(self):
        def write(path):
            path.write_bytes(self.line(1, step_ok=False) + self.line(2))
        self.assertEqual(self.launch(write)["last_step"], 1)
        self.steps[0]["optional"] = True
        self.assertEqual(self.launch(write)["last_step"], 2)

    def test_video_timeout_preserves_progress_without_certifying_frames(self):
        self.steps[1]["capture"] = {"video": True, "fps": 60, "duration": 21.6}
        report = self.launch(lambda p: p.write_bytes(self.line(1)), code=None)
        self.assertFalse(report["ok"])
        self.assertTrue(report["timed_out"])
        self.assertFalse(report["crashed"])
        self.assertIsNone(report["exit_code"])
        self.assertFalse(report["video"]["ok"])
        self.assertEqual(report["video"]["requested_frames"], 1296)
        self.assertNotIn("path", report["video"])
        self.encode.assert_not_called()

    def test_empty_stdout_can_never_prove_a_crash_with_exit_zero(self):
        report = self.launch(lambda _: None, code=0, output="")
        self.assertFalse(report["crashed"])
        self.assertFalse(report["ok"])
        self.assertIsNone(report["last_step"])
        self.assertEqual(report["journal"]["reason"], "missing")

    def test_reject_stale_journal_before_launch(self):
        folder = self.area.new_run()
        (folder / "report.jsonl").write_bytes(self.line(1))
        with self.assertRaisesRegex(FileExistsError, "report.jsonl"):
            playtest.play_test({"file": str(self.file), "steps": self.steps, "capture_dir": str(folder)})
        self.run.assert_not_called()

    def test_reject_link_to_another_file(self):
        def link(path):
            other = self.root / "other"
            other.write_bytes(self.line(1))
            try:
                os.link(other, path)
            except OSError as error:
                self.skipTest(str(error))
        report = self.launch(link)
        self.assertIsNone(report["last_step"])
        self.assertNotIn("path", report["journal"])

    def test_structured_error_remains_an_error(self):
        with self.assertRaisesRegex(ValueError, "access revoked"):
            self.launch(lambda p: p.write_bytes(self.line(1)), code=1, output='{"error":"access revoked"}')
        self.assertFalse((self.area.run / "report.json").exists())

    def test_late_studio_verification_failure_keeps_completed_frame_evidence(self):
        message = "asset_auth: Studio account could not be verified"
        output = json.dumps({"error": message})
        with self.assertRaisesRegex(ValueError, "could not be verified"):
            self.launch(lambda p: p.write_bytes(self.line(1)), code=1, output=output, asset_auth="studio")
        report = self.launch(lambda p: p.write_bytes(self.line(1) + self.line(2)),
                             code=1, output=output, asset_auth="studio")
        self.assertFalse(report["ok"])
        self.assertFalse(report["crashed"])
        self.assertTrue(report["partial"])
        self.assertEqual(report["visual"]["frames_at_last_step"], 1)
        self.assertEqual(json.loads(Path(report["log"]).read_bytes())["error"], message)
        self.encode.assert_not_called()

    def test_short_report_keeps_small_probe_and_points_to_large_probe(self):
        for value in ("answer", "z" * 5000):
            output = json.dumps({"ok": True, "stopped": "completed", "steps": [], "visual": {"frames": 1},
                                 "probe": {"finished": True, "value": value}})
            reply = self.launch(lambda _: None, code=0, output=output, probe="fixture")
            self.assertEqual(json.loads(Path(reply["log"]).read_text())["probe"]["value"], value)
            if len(value) > 4096:
                self.assertTrue(reply["probe"]["omitted"])
            else:
                self.assertEqual(reply["probe"]["value"], value)


class SavedContent(Case):
    def setUp(self):
        super().setUp()
        self.files = self.root / "studio" / "demo" / "Files" / "Workspace"
        self.files.mkdir(parents=True)
        self.enterContext(mock.patch.object(config, "read_config", return_value=self.config))
        self.key = self.enterContext(mock.patch.object(packages, "read_key", return_value=object()))
        self.latest = self.enterContext(mock.patch.object(studio, "latest_saved_version", return_value=42))
        self.download = self.enterContext(mock.patch.object(studio, "download_place", return_value=b"<roblox!fixture"))
        self.enterContext(mock.patch.object(rbxl, "query_binary", return_value=self.root / "query"))
        self.reader = self.enterContext(mock.patch.object(rbxl, "Server")).return_value
        self.reader.ready.return_value = True
        self.reader.ask.side_effect = self.query
        self.source = "fixture"
        self.changes = {}

    def query(self, request, *, timeout):
        self.assertTrue(0 < timeout <= rbxl.REQUEST_SECONDS)
        self.assertEqual(Path(request["file"]).read_bytes(), b"<roblox!fixture")
        row = dict(request, name=request["path"].split(".")[-1], **{"class": "ModuleScript"})
        self.assertEqual(request["action"], "get")
        if request["properties"]:
            offset, count = request["offset"], request["max_chars"]
            piece = self.source[offset:offset+count]
            more = offset + count < len(self.source)
            cursor = offset + count if more else None
            page = dict(offset=offset, returned_chars=len(piece), total_chars=len(self.source),
                        truncated=more, next_offset=cursor)
            row.update(properties={"Source": piece}, source_length=len(self.source),
                       pages={"Source": page}, next_offset=cursor)
            if more:
                row["truncated"] = {"Source": len(self.source)}
            row.update(self.changes)
        return row

    def test_a_clock_that_has_not_moved_never_asks_for_more_than_the_limit(self):
        limit = rbxl.REQUEST_SECONDS
        now = next(t for t in (904 + n / 1000 for n in range(limit * 1000)) if t + limit - t > limit)
        (self.files / "A.luau").write_bytes(self.source.encode())
        with mock.patch.object(saved_content, "time", mock.Mock(wraps=saved_content.time, monotonic=lambda: now)):
            code, reply = self.command("studio-saved", "--place", "demo", "--path", "Workspace/A.luau")
        self.assertEqual((code, [s["contained"] for s in reply["scripts"]]), (0, [True]))

    def test_verify_only_selected_local_files_and_one_immutable_version(self):
        (self.files / "A.luau").write_bytes(self.source.encode())
        (self.files / "B.luau").write_bytes(b"changed")
        (self.files / "C.luau").write_bytes(b"unrelated")
        held = self.root / ".studio-workflow" / "play" / "demo-saved-v42.rbxl"
        held.parent.mkdir(parents=True)
        held.write_bytes(b"held")
        with held.open("rb") as reader:
            code, reply = self.command("studio-saved", "--place", "demo", "--path", "Workspace/A.luau",
                                       "--path", "Files/Workspace/B.luau")
            self.assertEqual(reader.read(), b"held")
        self.assertEqual(held.read_bytes(), b"held")
        self.assertEqual(code, 1)
        self.assertEqual(reply["version"], 42)
        self.assertEqual([s["contained"] for s in reply["scripts"]], [True, False])
        self.assertEqual(reply["scripts"][1]["local_sha"], digest("changed"))
        self.assertNotIn("safe_to_close", reply)
        self.assertNotIn("fixture", json.dumps(reply))
        reader = self.latest.call_args.kwargs["proof_reader"]
        self.assertIsInstance(reader, saved_content._ProofReader)
        self.download.assert_called_once_with(self.key.return_value, 1, 42, proof_reader=reader)
        self.reader.close.assert_called_once()
        self.assertEqual(self.reader.ask.call_count, 3)
        self.assertFalse(Path(self.reader.ask.call_args.args[0]["file"]).exists())

    def test_checked_full_hash_not_just_preview_or_timestamp(self):
        self.source = "é" * rbxl.MAX_CHARS + "\r\n<tail>&"
        args = ("studio-saved", "--place", "demo", "--version", "7", "--path", "Workspace/A.luau", "--sha256")
        code, reply = self.command(*args, digest(self.source))
        self.assertEqual(code, 0)
        self.assertEqual(self.reader.ask.call_args.args[0]["offset"], rbxl.MAX_CHARS)
        self.assertEqual(reply["scripts"][0]["saved_sha"], digest(self.source))
        self.assertNotIn("tail", json.dumps(reply))
        self.assertNotIn("local_sha", reply["scripts"][0])
        self.latest.assert_not_called()
        self.download.assert_called_once_with(self.key.return_value, 1, 7, proof_reader=mock.ANY)
        self.assertIsInstance(self.download.call_args.kwargs["proof_reader"], saved_content._ProofReader)
        self.assertEqual(self.command(*args, digest(self.source[:rbxl.MAX_CHARS]))[0], 1)

    def test_no_untrusted_source_disclosed_and_no_guess_for_missing_or_duplicate(self):
        for fields in ({"ambiguous": True}, {"class": "Script"}, {"source_length": 2001},
                       {"truncated": {"Source": 2001}}, {"file": "stale"}, {"error": "private"}):
            self.changes = fields
            result = saved_content.verify(self.root, "demo", ["Workspace/A.luau"], sha256=digest(self.source))
            self.assertFalse(result["ok"])
            self.assertIsNone(result["scripts"][0]["contained"])
            self.assertNotIn("private", json.dumps(result))

    def test_reject_repeated_second_page(self):
        self.source = "a" * (rbxl.MAX_CHARS + 1)

        def repeated(query, **kwargs):
            if query.get("offset"):
                query = dict(query, offset=0)
            return self.query(query, **kwargs)

        self.reader.ask.side_effect = repeated
        report = saved_content.verify(self.root, "demo", ["Workspace/A.luau"], sha256=digest(self.source))
        self.assertFalse(report["ok"])
        self.assertIsNone(report["scripts"][0]["saved_sha"])
        self.assertEqual(self.reader.ask.call_count, 3)

    def test_gap_or_stalled_cursor_never_hashes_just_the_first_page(self):
        self.source = "a" * rbxl.MAX_CHARS + "🌎"
        for cursor in (None, 0, rbxl.MAX_CHARS + 1):
            with self.subTest(cursor=cursor):
                self.reader.ask.reset_mock()
                self.changes = {"next_offset": cursor}
                result = saved_content.verify(self.root, "demo", ["Workspace/A.luau"], sha256=digest(self.source))
                self.assertFalse(result["ok"])
                self.assertIsNone(result["scripts"][0]["contained"])
                self.assertIsNone(result["scripts"][0]["saved_sha"])
                self.assertEqual(self.reader.ask.call_count, 2)

    def test_reader_loss_leaves_pending_paths_unknown_without_restarting(self):
        self.source = "a" * rbxl.MAX_CHARS + "🌎"
        paths = ["Workspace/A.luau", "Workspace/B.luau"]
        for name in ("A", "B"):
            (self.files / f"{name}.luau").write_bytes(self.source.encode())

        def interrupted(query, **kwargs):
            if query.get("offset"):
                if timeout:
                    raise TimeoutError
                return None
            return self.query(query, **kwargs)

        self.reader.ask.side_effect = interrupted
        for timeout in (True, False):
            with self.subTest(timeout=timeout):
                self.reader.reset_mock()
                self.download.reset_mock()
                result = saved_content.verify(self.root, "demo", paths)
                self.assertFalse(result["ok"])
                for row in result["scripts"]:
                    self.assertIsNone(row["contained"])
                    self.assertIsNone(row["saved_sha"])
                    self.assertEqual(row["reason"], "query_timeout" if timeout else "incomplete_query_response")
                self.assertEqual(self.reader.ask.call_count, 3)
                self.reader.ready.assert_called_once()
                self.reader.close.assert_called_once()
                self.download.assert_called_once()

    def test_script_extension_must_match_run_context_even_for_identical_source(self):
        self.changes = {"class": "Script", "properties": {"Source": self.source, "RunContext": "Enum.RunContext.Client"}}
        for suffix, expected in (("client", True), ("server", False)):
            result = saved_content.verify(self.root, "demo", [f"Workspace/A.{suffix}.luau"], sha256=digest(self.source))
            self.assertIs(result["ok"], expected)
            self.assertIn("RunContext", self.reader.ask.call_args.args[0]["properties"])

    def test_saved_copy_changed_during_query_is_never_verified(self):
        def change(query, **kwargs):
            answer = self.query(query, **kwargs)
            Path(query["file"]).write_bytes(b"<roblox!replaced")
            return answer

        self.reader.ask.side_effect = change
        with self.assertRaisesRegex(RuntimeError, "Cannot inspect"):
            saved_content.verify(self.root, "demo", ["Workspace/A.luau"], sha256=digest(self.source))

    def test_rbxl_cli_transmits_page_and_attribute_options(self):
        with mock.patch.object(rbxl, "rbxl_query", return_value={"properties": {}}) as query:
            self.command("rbxl", "--file", "fixture.rbxl", "--action", "get", "--path", "Workspace.A",
                         "--max-chars", "512", "--offset", "16", "--decode-attributes")
        sent = query.call_args.args[0]
        self.assertEqual((sent["offset"], sent["max_chars"]), (16, 512))
        self.assertIs(sent["decode_attributes"], True)

    def test_old_binary_cannot_claim_pagination_or_attribute_decoding(self):
        request = {"file": "fixture.rbxl", "action": "get", "path": "Workspace.A"}
        with mock.patch.object(rbxl, "KEEP_OPEN", True), mock.patch.object(rbxl, "served") as served:
            for field in ({"offset": 0}, {"max_chars": 2000}, {"decode_attributes": True}):
                served.return_value = {"properties": {"Source": "private"}}
                with self.assertRaisesRegex(RuntimeError, "Update"):
                    rbxl.rbxl_query(dict(request, **field))
            served.return_value = {"properties": {"Source": "private", "Name": "A"}}
            self.assertEqual(rbxl.rbxl_query(request)["properties"], {"Name": "A"})

    def test_invalid_page_parameters_fail_before_query(self):
        rbxl.query_binary.side_effect = AssertionError("invalid options must precede binary lookup")
        request = {"file": "fixture.rbxl", "action": "get", "path": "Workspace.A"}
        for options in ({"max_chars": 0}, {"max_chars": 16001}, {"max_chars": None}, {"max_chars": True},
                        {"max_chars": 1.0}, {"offset": False}, {"offset": -1}, {"offset": 2**31}, {"offset": None},
                        {"offset": "3"}, {"action": "export", "decode_attributes": True}, {"decode_attributes": "yes"},
                        {"decode_attributes": None}, {"decode_attributes": 1}, {"action": "find", "offset": 0}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                rbxl.rbxl_query(dict(request, **options))
        rbxl.query_binary.assert_not_called()

    def test_invalid_paths_and_options_rejected_before_download(self):
        for path in ("../A.luau", "Workspace/A~1.luau", "Workspace/A%2EB.luau", "Workspace/A.odd.luau"):
            with self.assertRaises(ValueError):
                saved_content.verify(self.root, "demo", [path], sha256=digest(self.source))
        for options in ({"version": True}, {"version": 0}, {"sha256": "abcd"}):
            with self.assertRaises(ValueError):
                saved_content.verify(self.root, "demo", ["Workspace/A.luau"], **options)
        self.key.assert_not_called()
        self.download.assert_not_called()

    def test_failure_sanitized_and_no_unverified_cache_fallback(self):
        self.download.side_effect = RuntimeError("sensitive detail")
        code, reply = self.command("studio-saved", "--place", "demo", "--version", "7", "--path",
                                   "Workspace/A.luau", "--sha256", digest(self.source))
        self.assertEqual(code, 1)
        self.assertNotIn("sensitive", json.dumps(reply))
        self.reader.ask.assert_not_called()


class OfflinePages(Case):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(rbxl, "query_binary", return_value=self.root / "query"))
        self.enterContext(mock.patch.object(rbxl, "KEEP_OPEN", False))
        self.run = self.enterContext(mock.patch.object(rbxl.subprocess, "run"))
        self.args = ("rbxl", "--file", str(self.root / "fixture.rbxl"), "--action", "get", "--path", "Workspace.A")

    def get(self, reply, *args):
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(reply), "")
        return self.command(*self.args, *args)

    @staticmethod
    def page(start, count, total):
        end = start + count
        return dict(offset=start, returned_chars=count, total_chars=total, truncated=end < total,
                    next_offset=end if end < total else None)

    def test_cli_default_unicode_page_and_limit_offsets(self):
        text = "🌎" + "é" * 1999
        first = dict(properties={"Source": text}, source_length=2001, pages={"Source": self.page(0, 2000, 2001)},
                     truncated={"Source": 2001}, next_offset=2000)
        args = ("--property", "Source", "--offset")
        self.assertEqual(self.get(first, *args, "0"), (0, first))
        sent = json.loads(self.run.call_args.kwargs["input"])
        self.assertEqual(sent["properties"], ["Source"])
        self.assertNotIn("max_chars", sent)
        self.assertNotIn("decode_attributes", sent)
        for offset, limit, tail in ((2000, 1, "🌎"), (2**31 - 1, 16000, "")):
            page = self.page(offset, len(tail), 2001)
            last = dict(properties={"Source": tail}, source_length=2001, pages={"Source": page}, next_offset=None)
            self.assertEqual(self.get(last, *args, str(offset), "--max-chars", str(limit)), (0, last))

    def test_attributes_continue_after_source_and_keep_types_and_partial_errors(self):
        args = ("--property", "Source", "--property", "AttributesSerialize", "--decode-attributes", "--max-chars", "2")
        for offset, source, label, cursor in ((0, "a", "🌎á", 2), (2, "", "bc", None)):
            items = {"Label": {"type": "String", "value": label}, "Visible": {"type": "Bool", "value": False},
                     "Broken": {"type": "BinaryString", "error": "invalid_utf8"}}
            reply = dict(properties={"Source": source, "Attributes": items}, stored_as={"AttributesSerialize": "Attributes"},
                         source_length=1, pages={"Source": self.page(offset, len(source), 1)}, next_offset=cursor,
                         attribute_status="partial", attribute_pages={"Label": self.page(offset, 2, 4)},
                         attribute_next_offset=cursor)
            self.assertEqual(self.get(reply, *args, "--offset", str(offset)), (0, reply))
            sent = json.loads(self.run.call_args.kwargs["input"])
            self.assertEqual(sent["properties"], ["Source", "AttributesSerialize"])
            self.assertIs(sent["decode_attributes"], True)

    def test_malformed_attribute_continuation_fails_without_returning_values(self):
        reply = dict(properties={"Attributes": {"Label": {"type": "String", "value": "ab"}}},
                     attribute_pages={"Label": self.page(0, 2, 4)}, attribute_status="ok",
                     attribute_next_offset=2, pages={}, next_offset=2)
        for change in ({"attribute_next_offset": None}, {"next_offset": 0}, {"attribute_pages": {}},
                       {"attribute_pages": {"Label": self.page(1, 2, 4)}}):
            code, result = self.get({**reply, **change}, "--decode-attributes", "--max-chars", "2")
            self.assertEqual(code, 1)
            self.assertNotIn("properties", result)
            self.assertIn("pages", result["error"])

    def test_unsupported_attributes_are_not_reported_as_missing(self):
        for status in ("invalid_or_unsupported", "limit_exceeded", "not_selected", "missing"):
            properties = {} if status in ("not_selected", "missing") else {"Attributes": None}
            reply = dict(properties=properties, attribute_status=status, next_offset=None, pages={})
            selected = ("--property", "Name") if status == "not_selected" else ()
            self.assertEqual(self.get(reply, "--decode-attributes", "--offset", "0", *selected), (0, reply))

    def test_unreadable_get_never_echoes_native_output(self):
        self.run.return_value = subprocess.CompletedProcess([], 101, '{"properties":{"Source":"fragment', "details")
        code, result = self.command(*self.args)
        self.assertEqual(code, 1)
        self.assertIn("101", result["error"])
        self.assertNotIn("details", result["error"])
        self.assertNotIn("fragment", result["error"])


class CliSafety(Case):
    def setUp(self):
        super().setUp()
        self.workspace = self.enterContext(mock.patch.object(cli, "Workspace"))
        self.index = self.workspace.return_value
        self.index.config = self.config
        self.enterContext(mock.patch.object(mcp, "read_config", return_value=self.config))
        self.live = self.enterContext(mock.patch.object(mcp.Game, "live"))

    def test_live_luau_requires_explicit_intent_without_connection_or_takeover(self):
        args = ("live-luau", "--code", "fixture")
        code, reply = self.command(*args)
        self.assertEqual(code, 1)
        self.assertIn("confirm: true", reply["error"])
        self.live.assert_not_called()
        self.live.return_value = {"ok": True, "read_only": True}
        self.assertEqual(self.command(*args, "--read-only")[0], 0)
        self.live.assert_called_once_with("demo", "run", code="fixture", read_only=True, timeout=None)
        self.workspace.assert_not_called()

    def test_replication_receives_exactly_the_same_public_keys_as_mcp(self):
        job = SimpleNamespace(wait=lambda _: True, result={"ok": True}, error=None)
        with mock.patch.object(mcp, "start_kiu_play", return_value=job) as launch:
            code, _ = self.command("play-test", "--file", "fixture.rbxl", "--steps", '[{"wait":0}]',
                                   "--replication", '{"mode":"isolated","clients":2}')
        self.assertEqual(code, 0)
        args = launch.call_args.args[1]
        self.assertEqual(set(args), {"file", "steps", "replication"})
        self.assertFalse(mcp.play_arguments(args)[1])

    def test_headless_device_and_timing_selection_preserves_user_intent(self):
        job = SimpleNamespace(wait=lambda _: True, result={"ok": True}, error=None)
        start = ("play-test", "--file", "fixture.rbxl", "--on", "client", "--devices", "pc", "phone")
        with mock.patch.object(mcp, "start_kiu_play", return_value=job) as launch:
            for speed in ("nan", "inf", "-1", "0", "1001"):
                self.assertEqual(self.command(*start, "--speed", speed)[0], 1)
            launch.assert_not_called()
            self.assertEqual(self.command(*start, "--speed", "2.5")[0], 0)
            self.assertEqual(launch.call_args.args[1], {"file": "fixture.rbxl", "on": "client",
                                                        "device": ["pc", "phone"], "speed": 2.5})

    def test_seed_file_cannot_escape_workspace_and_http_cannot_use_studio_assets(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "other.rbxl"
        outside.write_bytes(b"fixture")
        with mock.patch.object(mcp, "start_play") as start, mock.patch.object(playtest, "Job") as job:
            code, reply = self.command("seed-assets", "--file", str(outside), "--asset-account", "studio")
            self.assertEqual(code, 1)
            self.assertIn("inside this workspace", reply["error"])
            self.assertEqual(self.command("play-test", "--file", str(outside), "--allow-http",
                                          "--asset-auth", "studio")[0], 1)
            start.assert_not_called()
            job.assert_not_called()

    def test_live_stdin_uses_one_call_and_propagates_failure(self):
        self.live.return_value = {"ok": False, "error": "fixture failure"}
        with mock.patch.object(cli.sys, "stdin", io.StringIO("fixture")):
            status, reply = self.command("live_luau", "--stdin", "--confirm", "--timeout", "3")
        self.assertEqual(status, 1)
        self.assertEqual(reply["error"], "fixture failure")
        self.live.assert_called_once_with("demo", "run", code="fixture", read_only=False, timeout=3)

    def test_live_timeout_and_unconfirmed_scratch_reply_fail_closed(self):
        args = ("live-luau", "--code", "fixture", "--read-only")
        for value in ("nan", "inf", "0", "16"):
            self.assertEqual(self.command(*args, "--timeout", value)[0], 1)
        self.live.assert_not_called()
        self.live.return_value = {"ok": True}
        self.assertEqual(self.command(*args)[0], 1)

    def test_lock_after_enqueue_keeps_operation_id_and_never_repeats_apply(self):
        self.index.queue_apply.return_value = {"state": "queued", "id": "a1"}
        self.index.wait_operation.side_effect = sqlite3.OperationalError("database is locked")
        with mock.patch.object(edit_owner, "read", return_value=edit_owner.View("ready", edit_owner.PLUGIN)) as owner:
            status, reply = self.command("apply", "--place", "demo", "--path", "Workspace/A.luau")
        owner.assert_called_once_with(self.index, "demo")
        self.assertEqual(status, 1)
        self.assertEqual(reply["id"], "a1")
        self.assertEqual(reply["state"], "busy")
        self.assertEqual(reply["reason"], "database_locked")
        self.assertEqual(reply["retry_after"], 2)
        self.index.queue_apply.assert_called_once()
        self.index.wait_operation.assert_called_once()
        self.index.pool_connections.assert_called_once_with(size=1)
        self.index.close.assert_called_once()

    def test_rebase_lock_returns_structured_error_without_writing_again(self):
        self.index.rebase.side_effect = bridge.WorkspaceUnavailable("index busy", code="index_busy")
        status, reply = self.command("rebase", "--place", "demo", "--path", "Workspace/A.luau")
        self.assertEqual((status, reply["reason"], reply["retry_after"]), (1, "database_locked", 2))
        self.workspace.assert_called_once()
        self.index.rebase.assert_called_once()

    def test_locked_index_is_not_treated_as_missing(self):
        self.workspace.side_effect = bridge.WorkspaceUnavailable("busy", code="index_busy")
        status, reply = self.command("studio-saved", "--place", "demo")
        self.assertEqual(status, 1)
        self.assertEqual(reply["state"], "busy")
        self.workspace.assert_called_once_with(self.root, read_only=True)

    def test_unknown_base_or_held_action_cannot_report_success(self):
        for action in ("unbased", "pending_create", "local_only", "conflict"):
            self.index.rebase.return_value = {"action": action, "modified": False}
            self.assertEqual(self.command("rebase", "--place", "demo", "--path", "Workspace/A.luau")[0], 1)
