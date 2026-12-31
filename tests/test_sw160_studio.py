"""Disposable state and simulated Studio, Win32 and cloud replies only."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from studioworkflow import mcp, studio, studio_lifecycle as lifecycle, studio_session


EDIT = "- Current Studio Mode: Edit\n- Available DataModels: Edit"
ROW = {"id": "only", "placeId": 7, "mode": "Edit", "pid": 42, "name": "Example"}
SESSION = studio._Session("first", 3, "snapshot", True, True, 99, (1, 97), False)


class ReadingTest(unittest.TestCase):
    def test_unparsed_listing_keeps_the_row_and_exact_line_without_authorizing_a_mutation(self):
        for bad, line in (("- Mode: Play (Client)\n- Available DataModels: Client, Server", 1),
                          (EDIT + "\n- Mode: Play", 3), (EDIT + "\n- PID 42", 3),
                          (EDIT + "\n- Memory usage: 7\n- Memory usage: 9", 4)):
            with self.subTest(bad=bad):
                row = dict(ROW, state=bad)
                result = studio_session.read_identity(row, row, studio._cloud_id)
                self.assertEqual(result["state_raw"], bad)
                self.assertIn(f"line {line}", result["state_unparsed"])
                self.assertNotIn("state_unparsed", row)
                with self.assertRaises(ValueError):
                    studio_session.play_state(result, studio_session.state_fields(EDIT))
                with self.assertRaisesRegex(ValueError, f"line {line}"):
                    studio_session.session_fields(row)

    def test_tolerant_probe_is_explicit_and_bounded(self):
        text = "- Mode: Play (Client)\n- Available DataModels: Server, Client"
        for value in (text, text + "x" * 5000):
            reply = {"content": [{"type": "text", "text": value}]}
            with self.assertRaises(RuntimeError):
                studio.tool_value("get_studio_state", reply)
            result = studio.tool_value("get_studio_state", reply, tolerant=True)
            self.assertLessEqual(len(result["state_raw"]), 4096)
            self.assertEqual(result["state_raw"], text if value == text else "- Mode: Play (Client)\n[redacted]")
            self.assertIn("state_unparsed", result)
            with self.assertRaises(ValueError):
                studio_session.check_identity(result, ROW, studio._cloud_id)
            with self.assertRaises(RuntimeError):
                studio.tool_value("save_place", reply, tolerant=True)
        with self.assertRaises(studio.StudioMCPError):
            studio.tool_value("get_studio_state", {"isError": True}, tolerant=True)

    def test_bad_text_does_not_override_separate_place_or_process_ids(self):
        for change in ({"placeId": 8}, {"id": "different"}, {"pid": 43}):
            with self.assertRaises(ValueError):
                studio_session.read_identity(dict(ROW, state="bad\nstate") | change, ROW, studio._cloud_id)
        for line in ("- Place ID: 8", "- PID: 43", "- Studio ID: different", "- Persisted To Cloud: false"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                studio_session.read_identity("- Mode: Play (Client)\n" + line, ROW, studio._cloud_id)

    def test_unknown_or_supplied_diagnostic_bodies_are_not_returned(self):
        marker = "private-fixture"
        long = ("- Unknown: " + marker + "\n") * 600
        for source in ({"state": long}, {"state": {"nested": long}}, {"state_raw": long, "state_unparsed": marker},
                       {"state": "- Mode: Play (Client)\n- Unknown: " + marker, "details": long}):
            reply = {"structuredContent": source}
            state = studio.tool_value("get_studio_state", reply, tolerant=True)
            diagnostic = studio_session.read_identity(state, ROW, studio._cloud_id)
            self.assertNotIn(marker, json.dumps(diagnostic))
            self.assertNotIn("state", diagnostic)
            self.assertTrue(diagnostic["state_unparsed"])
            self.assertLessEqual(len(diagnostic["state_raw"]), 4096)
            self.assertLessEqual(len(diagnostic["state_raw"].splitlines()), 32)
            with self.assertRaises(ValueError):
                studio_session.session_fields(diagnostic)
        for source in (EDIT + "\n- Unknown: " + marker, {"state": EDIT + "\n- Unknown: " + marker},
                       dict(ROW, details={"nested": long})):
            self.assertNotIn(marker, json.dumps(studio_session.read_identity(source, ROW, studio._cloud_id)))

    def test_state_error_bodies_are_private_even_in_nested_envelopes(self):
        failed = {"isError": True, "content": [{"type": "text", "text": "Studio is busy private-fixture"}]}
        nested = {"content": [{"type": "text", "text": json.dumps(failed)}]}
        for name in ("get_studio_state", "list_roblox_studios"):
            for reply in (failed, nested):
                for tolerant in (True, False):
                    with self.assertRaises(studio.StudioMCPError) as caught:
                        studio.tool_value(name, reply, tolerant=tolerant)
                    self.assertNotIn("private-fixture", str(caught.exception))


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ws = SimpleNamespace(state=self.state, config={"places": {"a": {"place_id": 7}}})


class LifecycleTest(WorkspaceCase):
    def test_no_lock_distinguishes_first_use_from_an_unreadable_record(self):
        self.assertEqual(lifecycle.status(self.ws, "a")["state"], "idle")
        self.assertFalse(list(self.state.iterdir()))
        record = self.state / "studio-b.state.json"
        record.write_bytes(b"{")
        self.assertEqual(lifecycle.status(self.ws, "b")["code"], "lifecycle_invalid")
        with self.assertRaises(lifecycle.InvalidState), lifecycle.operation(self.ws, "b", "connect"):
            self.fail("invalid lifecycle accepted")
        self.assertEqual(list(self.state.iterdir()), [record])
        self.assertEqual(record.read_bytes(), b"{")
        with lifecycle.operation(self.ws, "a", "open") as entry:
            self.assertEqual(entry.previous["state"], "idle")
        self.assertEqual(lifecycle.status(self.ws, "a")["state"], "done")

    def test_damage_during_operation_blocks_reentry_and_final_write(self):
        record = self.state / "studio-a.state.json"
        rejected = None
        with self.assertRaises(lifecycle.InvalidState), lifecycle.operation(self.ws, "a", "save") as entry:
            entry.update("saving")
            record.write_bytes(b'{"phase":"private-fixture"')
            status = lifecycle.status(self.ws, "a")
            try:
                with lifecycle.operation(self.ws, "a", "close_place"):
                    pass
            except ValueError as error:
                rejected = error
        self.assertIsInstance(rejected, lifecycle.InvalidState)
        self.assertTrue(status["active"])
        self.assertEqual(status["code"], "lifecycle_invalid")
        self.assertEqual(record.read_bytes(), b'{"phase":"private-fixture"')

    def test_read_denied_is_not_first_use_and_does_not_expose_the_io_error(self):
        record = self.state.resolve() / "studio-a.state.json"
        with lifecycle.operation(self.ws, "a", "save") as entry:
            entry.update("saving")
        previous = record.read_bytes()
        original = Path.open

        def denied(path, *args, **kwargs):
            if path == record:
                raise PermissionError("private-fixture")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", denied), patch.object(lifecycle, "atomic_write") as write:
            status = lifecycle.status(self.ws, "a")
            self.assertEqual(status["code"], "lifecycle_invalid")
            self.assertNotIn("private-fixture", json.dumps(status))
            with self.assertRaises(lifecycle.InvalidState) as refused, lifecycle.operation(self.ws, "a", "save"):
                self.fail("save accepted without reading the previous record")
            self.assertNotIn("private-fixture", str(refused.exception))
            write.assert_not_called()
        self.assertEqual(record.read_bytes(), previous)

    def recover_interrupted_save(self, *, legacy):
        self.enterContext(patch.object(lifecycle, "_owner_started", return_value=None))
        record = self.state / "studio-a.state.json"
        with lifecycle.operation(self.ws, "a", "save") as entry:
            entry.update("saving")
            orphan = json.loads(record.read_bytes())
        orphan.pop("unconfirmed_receipt")
        if legacy:
            orphan.pop("receipt_via")
        orphan.update(started_at=1, updated_at=1)
        record.write_text(json.dumps(orphan), encoding="utf-8")
        with lifecycle.operation(self.ws, "a", "connect") as recovered:
            self.assertEqual(recovered.previous["state"], "interrupted")
            self.assertFalse(recovered.previous["pending"])
            self.assertTrue(recovered.previous["unconfirmed_receipt"])
        with self.assertRaisesRegex(ValueError, "unconfirmed"), lifecycle.operation(self.ws, "a", "close_place"):
            self.fail("expired grace period treated as a receipt")
        return record

    def test_interrupted_studio_save_retains_its_origin_without_the_flag(self):
        self.recover_interrupted_save(legacy=False)
        status = lifecycle.status(self.ws, "a")
        self.assertIs(status["unconfirmed_receipt"], True)
        self.assertEqual(status["receipt_via"], "studio-mcp")

    def test_recovering_an_older_interrupted_save_keeps_the_receipt_guard(self):
        record = self.recover_interrupted_save(legacy=True)
        self.assertNotIn("receipt_via", lifecycle.status(self.ws, "a"))
        with self.assertRaises(ValueError) as refused, lifecycle.operation(self.ws, "a", "save_place"):
            self.fail("native save accepted without a receipt")
        self.assertNotIsInstance(refused.exception, lifecycle.InvalidState)

        with (patch.object(studio, "_studio_access", side_effect=AssertionError("Studio access")),
              patch.object(studio, "_session", side_effect=AssertionError("Studio inspection")),
              patch.object(studio, "mcp_save") as send,
              patch.object(studio, "terminate") as terminate):
            for managed, state, code in (
                (studio.save_place, "blocked", "previous_save_unconfirmed"),
                (studio.close_place, "not_saved", "save_unconfirmed"),
            ):
                with self.subTest(action=managed.__name__):
                    result = managed(self.ws, "a")
                    self.assertEqual((result["state"], result["code"]), (state, code))
                    self.assertIs(result["retryable"], False)
                    self.assertIs(result["safe_to_close"], False)
                    self.assertNotIn("version", result)
                    persisted = json.loads(record.read_bytes())
                    self.assertIs(persisted["unconfirmed_receipt"], True)
                    self.assertNotIn("receipt_via", persisted)
            send.assert_not_called()
            terminate.assert_not_called()

    def test_thread_reentry_with_a_second_adapter_and_other_alias(self):
        with lifecycle.operation(self.ws, "a", "close") as entry:
            entry.update("closing", ignored="private-value")
            with lifecycle.operation(SimpleNamespace(state=self.ws.state), "a", "save") as nested:
                self.assertIs(nested, entry)
                self.assertTrue(lifecycle.status(self.ws, "a")["active"])
            with lifecycle.operation(self.ws, "b", "open") as other:
                self.assertIsNot(other, entry)
            entry.finish({"state": "closed", "message": "private-value"})
        status = lifecycle.status(self.ws, "a")
        self.assertEqual((status["state"], status["active"]), ("closed", False))
        self.assertNotIn("private-value", (self.state / "studio-a.state.json").read_text())

    def test_concurrent_thread_cannot_start_a_second_open_or_save(self):
        replies = []

        def other():
            replies.append(studio.open_place(self.ws, "a"))
            replies.append(studio.save_place(self.ws, "a"))

        with lifecycle.operation(self.ws, "a", "open") as entry, \
                patch.object(studio, "studio_pids", side_effect=AssertionError("second launch")), \
                patch.object(studio, "_studio_access", side_effect=AssertionError("overlapping save")):
            entry.update("loading")
            worker = threading.Thread(target=other)
            worker.start()
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual([r["state"] for r in replies], ["opening", "busy"])
            self.assertEqual(replies[0]["lifecycle"]["phase"], "loading")

    def test_os_lock_blocks_a_separate_python_process(self):
        code = """
from pathlib import Path
import sys
from types import SimpleNamespace
from studioworkflow import studio_lifecycle as lifecycle
try:
    with lifecycle.operation(SimpleNamespace(state=Path(sys.argv[1])), "a", "connect"):
        raise SystemExit(2)
except lifecycle.Busy as error:
    assert error.status["phase"] == "closing"
"""
        with lifecycle.operation(self.ws, "a", "close") as entry:
            entry.update("closing")
            child = subprocess.run([sys.executable, "-c", code, str(self.state)], capture_output=True,
                                   cwd=Path(__file__).resolve().parents[1], timeout=15)
            self.assertEqual(child.returncode, 0, child.stderr)

    def test_orphan_recovers_without_breaking_a_live_lock_or_replaying_a_launch(self):
        record = self.state / "studio-a.state.json"
        with lifecycle.operation(self.ws, "a", "open") as entry:
            entry.update("launching")
            orphan = record.read_text()
        record.write_text(orphan)
        status = lifecycle.status(self.ws, "a")
        self.assertEqual(status["state"], "interrupted")
        with self.assertRaises(lifecycle.Busy), lifecycle.operation(self.ws, "a", "open"):
            self.fail("replayed launch")
        record.write_text(json.dumps(dict(json.loads(orphan), pending_until=1)))
        with lifecycle.operation(self.ws, "a", "connect") as recovered:
            self.assertEqual(recovered.previous["state"], "interrupted")
            recovered.finish({"state": "joining"})
        self.assertEqual(lifecycle.status(self.ws, "a")["state"], "joining")

    def test_failed_context_releases_lock_and_keeps_errors_out_of_json(self):
        with self.assertRaisesRegex(ValueError, "details"), lifecycle.operation(self.ws, "a", "save"):
            raise ValueError("private details")
        self.assertNotIn("details", (self.state / "studio-a.state.json").read_text())
        with lifecycle.operation(self.ws, "a", "save") as entry:
            self.assertEqual(entry.previous["state"], "error")
        with self.assertRaises(ValueError), lifecycle.operation(self.ws, "../bad", "open"):
            self.fail("unsafe alias")

    def test_interrupted_dispatch_survives_other_operations_until_receipt_or_verified_absence(self):
        for action, resolved in (("save", {"state": "saved", "via": "studio-mcp", "version": 9}),
                                 ("close", {"state": "not_open"})):
            with self.subTest(action=action):
                with self.assertRaises(TimeoutError), lifecycle.operation(self.ws, "a", "save") as active:
                    active.update("saving")
                    raise TimeoutError()
                with lifecycle.operation(self.ws, "a", "save") as active:
                    active.finish({"state": "saved", "via": "autosave"})
                self.assertTrue(lifecycle.status(self.ws, "a")["unconfirmed_receipt"])
                with lifecycle.operation(self.ws, "a", action) as active:
                    active.finish(resolved)
                self.assertNotIn("unconfirmed_receipt", lifecycle.status(self.ws, "a"))


class SaveTest(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.ws.config["package_api_key_file"] = "unused"
        self.ws.connect = Mock(side_effect=AssertionError("no live index"))
        self.session = self.enterContext(patch.object(studio, "_session", return_value=SESSION))
        self.clock = 100
        self.enterContext(patch.object(studio, "time", SimpleNamespace(
            time=lambda: self.clock, monotonic=lambda: self.clock, sleep=self.advance)))
        self.enterContext(patch.object(studio, "studio_mcp_command", return_value=["simulated"]))
        self.proxy = self.enterContext(patch.object(studio, "StudioMCP")).return_value.__enter__.return_value
        self.proxy.request.return_value = {"tools": [
            {"name": name, "inputSchema": {"properties": {} if name == "list_roblox_studios" else {"studio_id": {}}}}
            for name in ("list_roblox_studios", "get_studio_state", "save_place")]}
        self.reads = self.saves = 0
        self.proxy.call_tool.side_effect = self.call
        self.before = {"latest_version": 8, "script_edits": "pending", "last_edit_at": 97,
                       "created_at": 95, "safe_to_close": False}
        self.after = dict(self.before, latest_version=9, script_edits="saved", created_at=100.5, safe_to_close=True)
        self.reply = RuntimeError("Invalid StudioMCP tool JSON for save_place")
        self.status = self.enterContext(patch.object(studio, "save_status"))
        self.enterContext(patch.object(studio, "wait_for_autosave", side_effect=AssertionError("fallback")))
        self.enterContext(patch.object(studio, "_mac_save", side_effect=AssertionError("save twice")))

    def advance(self, seconds):
        self.clock += seconds

    def call(self, name, args):
        if name == "list_roblox_studios":
            self.reads += 1
            return {"studios": [dict(ROW, state=EDIT + f"\n- Server memory usage: {self.reads} MB")]}
        if name == "get_studio_state":
            return studio_session.state_fields(EDIT)
        self.assertEqual((name, args), ("save_place", {"studio_id": "only"}))
        self.saves += 1
        self.advance(1)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def save(self):
        if not lifecycle.owned(self.ws, "a"):  # each case without the block of the one before
            (self.state / "studio-a.state.json").unlink(missing_ok=True)
        result = studio.save_place(self.ws, "a")
        self.assertEqual(self.saves, 1)
        return result

    def test_a_lost_answer_blocks_the_next_save_until_it_is_settled(self):
        self.status.return_value = self.before
        self.assertEqual(self.save()["state"], "unconfirmed")
        again = studio.save_place(self.ws, "a")
        self.assertEqual((again["state"], again["code"], again["via"]), ("blocked", "previous_save_unconfirmed", "studio-mcp"))
        self.assertIn("resolve_save", again["action"])
        self.assertEqual(self.saves, 1)

    def test_new_version_after_the_edit_confirms_only_the_timing_in_one_call(self):
        self.status.side_effect = [self.before, self.before, self.after, self.after]
        result = self.save()
        self.assertEqual((result["state"], result["version"], result["previous_version"]), ("saved", 9, 8))
        self.assertFalse(result["receipt_confirmed"])
        self.assertFalse(result["safe_to_close"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["proof"], "cloud_version_after_script_edit")
        self.assertEqual(self.status.call_count, 4)
        self.assertEqual(lifecycle.status(self.ws, "a")["state"], "saved")
        self.assertTrue(lifecycle.status(self.ws, "a")["unconfirmed_receipt"])

    def test_damaged_receipt_record_blocks_managed_and_native_close_and_save(self):
        self.status.side_effect = [self.before, self.after, self.after]
        self.assertFalse(self.save()["receipt_confirmed"])
        record = self.state / "studio-a.state.json"
        raw = record.read_bytes()
        previous = json.loads(raw)
        self.assertIs(previous["unconfirmed_receipt"], True)
        previous["operation"] = "private-fixture"
        invalid = {
            "empty": b"", "truncated": raw[:-1], "encoding": b"\xff", "array": b"[]", "object": b"{}",
            "oversized": raw.ljust(2049, b" "),
            "duplicate": raw[:-1] + b',"unconfirmed_receipt":false}',
            "missing": json.dumps({k: v for k, v in previous.items() if k != "phase"}).encode(),
        }
        for field, value in (("active", 0), ("unconfirmed_receipt", 1), ("unconfirmed_receipt", None),
                             ("phase", []), ("owner_pid", True), ("op_id", 2), ("updated_at", float("nan"))):
            invalid[f"{field}-{value}"] = json.dumps(previous | {field: value}).encode()
        self.session.reset_mock()
        self.session.side_effect = AssertionError("managed close reached Studio")
        with patch.object(mcp, "dispatch_studio") as dispatch, patch.object(studio, "terminate") as quit_request, \
                patch.object(lifecycle, "atomic_write", side_effect=AssertionError("rewritten record")) as write:
            for case, damaged in invalid.items():
                with self.subTest(case=case):
                    record.write_bytes(damaged)
                    status = lifecycle.status(self.ws, "a")
                    self.assertEqual((status["state"], status["code"]), ("invalid", "lifecycle_invalid"))
                    self.assertTrue(status["pending"])
                    self.assertTrue(status["unconfirmed_receipt"])
                    self.assertFalse(status["retryable"])
                    self.assertNotIn("private-fixture", json.dumps(status))
                    self.assertNotIn("op_id", status)
                    for managed in (studio.close_place, studio.save_place):
                        with self.assertRaises(lifecycle.InvalidState) as refused:
                            managed(self.ws, "a")
                        self.assertEqual(refused.exception.details["code"], status["code"])
                        self.assertNotIn("private-fixture", str(refused.exception))
                    for tool in ("close_place", "save_place"):
                        with self.assertRaisesRegex(mcp.ToolError, "Invalid Studio lifecycle") as refused:
                            mcp.tool_studio_call(self.ws, {"tool": tool, "confirm": True})
                        self.assertNotIn("private-fixture", str(refused.exception))
                    self.assertEqual(record.read_bytes(), damaged)
            write.assert_not_called()
            dispatch.assert_not_called()
            quit_request.assert_not_called()
            self.session.assert_not_called()
            self.assertEqual(self.saves, 1)

    def test_stale_or_unrelated_version_never_confirms(self):
        for change in ({"created_at": 100}, {"created_at": 200}, {"last_edit_at": 98}, {"latest_version": 7},
                       {"safe_to_close": False}, {"script_edits": "unsettled"}, {"latest_version": 10}):
            with self.subTest(change=change):
                self.clock, self.saves = 100, 0
                self.status.side_effect = [self.before, self.after | change]
                self.assertEqual(self.save()["state"], "unconfirmed")

    def test_no_advancement_has_a_bounded_read_only_wait(self):
        self.status.return_value = self.before
        result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.assertFalse(result["retryable"])
        self.assertLessEqual(self.clock, 119)
        self.assertLessEqual(self.status.call_count, 8)

    def test_epoch_change_during_the_read_blocks_confirmation(self):
        def versions(*args, **kwargs):
            if self.saves:
                self.session.return_value = replace(SESSION, epoch=4)
                return self.after
            return self.before

        self.status.side_effect = versions
        self.assertEqual(self.save()["state"], "unconfirmed")

    def test_lost_transport_reconnect_is_read_only_and_checks_the_same_studio_id(self):
        self.status.side_effect = [self.before, self.after, self.after]
        self.reply = TimeoutError()
        self.proxy.closed = True
        replacement = SimpleNamespace(request=self.proxy.request, call_tool=self.proxy.call_tool)
        studio.StudioMCP.return_value.__enter__.side_effect = [self.proxy, replacement]
        result = self.save()
        self.assertEqual((result["state"], result["version"]), ("saved", 9))
        self.assertEqual(self.reads, 4)

    def test_changed_version_or_edit_during_revalidation_is_inconclusive(self):
        for change in ({"latest_version": 10}, {"created_at": 100.6}, {"last_edit_at": 98},
                       {"script_edits": "unsettled"}, {"safe_to_close": False}):
            with self.subTest(change=change):
                self.clock, self.saves = 100, 0
                self.status.side_effect = [self.before, self.after, self.after | change]
                result = self.save()
                self.assertEqual(result["state"], "unconfirmed")
                self.assertNotIn("version", result)

    def test_changed_plugin_after_a_direct_reply_cannot_confirm_the_original_edit(self):
        for change in ({"session": "second"}, {"epoch": 4}, {"edit": False}, {"operations": (2, 98)}):
            with self.subTest(change=change):
                self.session.return_value = SESSION
                self.clock, self.saves = 100, 0
                self.status.return_value = self.before
                self.reply = {"status": "Saved", "version": 9}

                def call(name, args):
                    result = self.call(name, args)
                    if name == "save_place":
                        self.session.return_value = replace(SESSION, **change)
                    return result

                self.proxy.call_tool.side_effect = call
                self.assertEqual(self.save()["state"], "unconfirmed")

    def close_blocked(self):
        title = "Example - Roblox Studio"
        target = studio._Window(42, 1, 17, title)
        with patch.object(studio, "_cached_title", return_value=None), \
                patch.object(studio, "place_window_title", return_value=title), \
                patch.object(studio, "_locate", return_value=target), \
                patch.object(studio, "terminate") as quit_request, \
                patch.object(studio, "_wait_for_exit") as wait:
            result = studio.close_place(self.ws, "a")
        self.assertEqual(result["state"], "not_saved")
        quit_request.assert_not_called()
        wait.assert_not_called()
        self.assertFalse(studio.closed_marker(self.ws, "a").exists())
        return result

    def test_close_losing_the_receipt_reports_timing_but_never_quits_or_saves_twice(self):
        self.status.side_effect = [self.before, self.after]
        result = self.close_blocked()
        self.assertEqual(result["save"]["state"], "unconfirmed")
        self.assertEqual(result["code"], "save_unconfirmed")
        self.assertFalse(result["retryable"])
        self.assertEqual(result["save"]["observed_version"], 9)
        self.assertFalse(result["save"]["receipt_confirmed"])
        self.assertFalse(result["save"]["safe_to_close"])
        self.assertEqual(self.saves, 1)
        self.status.reset_mock(side_effect=True)
        self.status.return_value = self.after
        with lifecycle.operation(self.ws, "a", "connect"):
            with self.assertRaisesRegex(ValueError, "unconfirmed"), lifecycle.operation(self.ws, "a", "close_place"):
                self.fail("nested native close allowed after receipt loss")
        self.close_blocked()
        self.assertEqual(self.saves, 1)
        self.status.assert_not_called()
        with self.assertRaisesRegex(ValueError, "unconfirmed"), lifecycle.operation(self.ws, "a", "close_place"):
            self.fail("native close allowed after receipt loss")

    def test_a_new_close_cannot_act_on_a_standalone_timing_report(self):
        self.status.side_effect = [self.before, self.after, self.after]
        self.assertFalse(self.save()["receipt_confirmed"])
        self.session.return_value = replace(SESSION, epoch=4, operations=(2, 98))
        self.close_blocked()
        self.assertEqual(self.saves, 1)

    def test_session_drift_during_lost_receipt_close_cannot_even_establish_timing(self):
        for change in ({"session": "second"}, {"epoch": 4}, {"edit": False}, {"operations": (2, 98)}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as fresh:
                self.ws.state = Path(fresh)
                self.clock, self.saves = 100, 0
                self.session.return_value = SESSION

                def versions(*args, **kwargs):
                    if self.saves:
                        self.session.return_value = replace(SESSION, **change)
                        return self.after
                    return self.before

                self.status.side_effect = versions
                result = self.close_blocked()
                self.assertEqual(result["save"]["state"], "unconfirmed")
                self.assertNotIn("observed_version", result["save"])
                self.assertNotIn("proof", result["save"])
                self.assertEqual(self.saves, 1)

    def test_close_independently_rejects_a_timing_only_answer(self):
        self.status.return_value = self.before
        for answer in ({"state": "saved", "version": 9, "receipt_confirmed": False},
                       {"state": "saved", "version": 9, "proof": "cloud_version_after_script_edit"},
                       {"state": "saved", "via": "studio-mcp"}):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as fresh, \
                    patch.object(studio, "save_place", return_value=answer) as save:
                self.ws.state = Path(fresh)
                self.status.reset_mock()
                self.assertEqual(self.close_blocked()["save"], answer)
                retry = self.close_blocked()
                self.assertEqual(retry["code"], "save_unconfirmed")
                self.assertNotIn("save", retry)
                save.assert_called_once()
                self.status.assert_called_once()

    def test_unchanged_session_and_matching_direct_receipt_allow_one_close(self):
        self.reply = {"status": "Saved", "version": 9}
        self.status.side_effect = [self.before, self.after]
        title = "Example - Roblox Studio"
        target = studio._Window(42, 1, 17, title)
        with patch.object(studio, "_cached_title", return_value=None), \
                patch.object(studio, "place_window_title", return_value=title), \
                patch.object(studio, "_locate", return_value=target), \
                patch.object(studio, "terminate") as quit_request, \
                patch.object(studio, "_wait_for_exit", return_value=False):
            result = studio.close_place(self.ws, "a")
        self.assertEqual((result["state"], result["latest_version"], self.saves), ("closed", 9, 1))
        quit_request.assert_called_once_with(target)
        self.assertNotIn("unconfirmed_receipt", lifecycle.status(self.ws, "a"))

    def test_close_needs_the_same_receipt_version_and_edits(self):
        for receipt in ({"status": "Saved", "version": 9}, {"status": "NotNeeded", "version": 9}):
            for change in ({"latest_version": 10}, {"latest_version": 8}, {"last_edit_at": 98}):
                with self.subTest(receipt=receipt, change=change):
                    self.clock, self.saves, self.reply = 100, 0, receipt
                    self.status.side_effect = [self.before, self.after | change]
                    self.close_blocked()
                    self.assertEqual(self.saves, 1)

    def test_contradictory_receipt_is_never_repaired_by_another_version(self):
        for receipt in ({"status": "Saved", "version": True}, {"status": "Saved", "version": 9, "placeId": 8},
                        {"status": "Saved", "version": 8}, {"status": "unexpected"}):
            with self.subTest(receipt=receipt):
                self.clock, self.saves, self.reply = 100, 0, receipt
                self.status.side_effect = [self.before]
                self.assertEqual(self.save()["state"], "unconfirmed")

    def test_direct_receipt_uses_existing_proxy_without_keeping_the_short_deadline(self):
        self.status.side_effect = [self.before]
        self.reply = {"status": "Saved", "version": 9}
        proxy = SimpleNamespace(timeout=120, request=self.proxy.request, call_tool=self.proxy.call_tool)
        owner = SimpleNamespace(state=self.state, _studio=proxy, studio=lambda: proxy)
        with lifecycle.operation(owner, "a", "save"), patch.object(studio, "StudioMCP") as spawn:
            self.assertEqual(self.save()["version"], 9)
            spawn.assert_not_called()
        self.assertEqual(proxy.timeout, 120)
        self.assertFalse(hasattr(proxy, "deadline"))

    def test_unrecorded_edit_never_confirms_from_latest_version_alone(self):
        self.session.return_value = replace(SESSION, operations=(None, None))
        self.assertEqual(self.save()["state"], "unconfirmed")
        self.status.assert_not_called()
