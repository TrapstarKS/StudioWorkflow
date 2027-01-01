"""Disposable index and mock transports only."""

import io
import json
import os
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import config, installation, mcp, mcp_health, mcp_jobs, mcp_transport, studio


def call(name, **args):
    return {"id": 1, "jsonrpc": "2.0", "method": "tools/call",
            "params": {"name": name, "arguments": args}}


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = {"version": 1, "installation_id": "0123456789abcdef", "port": 30800,
                       "minimum_observer_protocol": 2, "places": {"main": {"place_id": 1}}}
        (self.root / config.CONFIG_NAME).write_text(json.dumps(self.config), encoding="utf-8")
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch("studioworkflow.studio.studio_mcp_command", return_value=None))
        self.enterContext(mock.patch.object(self.game, "bridge_health", return_value=None))

    def test_health_uses_cached_information_and_reports_replaced_code(self):
        heartbeat = {"state": "running", "pid": 22, "at": time.time() - 90}
        self.game.state.mkdir()
        (self.game.state / "supervisor.heartbeat").write_text(json.dumps(heartbeat))
        with mock.patch.object(mcp_health, "fingerprint", return_value="other"), \
                mock.patch.object(self.game, "cli", side_effect=AssertionError), \
                mock.patch.object(self.game, "studio", side_effect=AssertionError):
            report = mcp.call_tool(self.game, "status", {"mode": "health"})
        self.assertTrue(report["versions"]["restart_required"])
        self.assertEqual(report["supervisor"]["state"], "stale")
        self.assertIn("Restart", report["next"])
        self.assertFalse(report["bridge"]["running"])

    def receipt_health(self, lifecycle, *, restart=False, online=True, info=None):
        health = {"code": {"fingerprint": mcp_health.LOADED}, "status": {"main": info or {"state": "ready"}}}
        self.game.bridge_health.return_value = health if online else None
        with (mock.patch.object(mcp_health, "versions", return_value={"restart_required": restart}),
              mock.patch.object(mcp_health, "pool_counts", return_value={}),
              mock.patch.object(mcp.studio_lifecycle, "status", return_value=lifecycle) as read,
              mock.patch.object(mcp.studio_lifecycle, "operation", side_effect=AssertionError),
              mock.patch.object(self.game, "cli", side_effect=AssertionError),
              mock.patch.object(self.game, "studio", side_effect=AssertionError),
              mock.patch.object(self.game, "cloud", side_effect=AssertionError),
              mock.patch.object(self.game, "ensure_bridge", side_effect=AssertionError),
              mock.patch.object(mcp, "tool_studio", side_effect=AssertionError),
              mock.patch.object(mcp, "tool_connect", side_effect=AssertionError)):
            result = mcp.call_tool(self.game, "status", {"mode": "health", "place": "main"})
        read.assert_called_once_with(self.game, "main")
        return result

    def test_health_distinguishes_a_lost_receipt_from_a_confirmed_save(self):
        for state in ("saved", "unconfirmed", "interrupted"):
            with self.subTest(state=state):
                record = {"state": state, "active": False, "pending": False, "unconfirmed_receipt": True}
                report = self.receipt_health(dict(record, extra="private-detail"))
                row = report["places"]["main"]
                self.assertEqual(row["lifecycle"], record)
                self.assertEqual(report["next"], row["next"])
                self.assertNotIn("private-detail", json.dumps(report))
                for phrase in ("receipt unconfirmed", "Do not repeat save, close Studio or reconnect",
                               "studio action=saved with paths", "script hashes only", "instance edits separately"):
                    self.assertIn(phrase, row["next"])

    def test_health_lets_a_place_with_a_team_create_receipt_be_joined(self):
        report = self.receipt_health({"state": "saved", "active": False, "pending": False, "unconfirmed_receipt": True,
                                      "receipt_via": "team-create"})
        self.assertIn("Do not repeat save or close Studio.", report["next"])
        self.assertNotIn("reconnect", report["next"])

    def test_receipt_advice_preserves_higher_priority_health_warnings(self):
        cases = (({"active": True}, {}, "Wait for the Studio operation"),
                 ({"pending": True}, {}, "Wait for the Studio operation"),
                 ({}, {"restart": True}, "Restart this session"),
                 ({}, {"online": False}, "Run doctor"),
                 ({}, {"info": {"state": "ready", "sync_pending": True}}, "Inspect changes"))
        for flags, options, priority in cases:
            with self.subTest(flags=flags, options=options):
                report = self.receipt_health({"state": "saved", "unconfirmed_receipt": True, **flags}, **options)
                self.assertIn(priority, report["next"])
                row = report["places"]["main"]
                self.assertIs(row["lifecycle"]["unconfirmed_receipt"], True)
                self.assertIn("studio action=saved", row["next"])
                self.assertIn("Do not repeat save", row["next"])

    def test_health_treats_unreliable_records_as_guards_not_running_operations(self):
        cases = (("lifecycle_invalid", "invalid", {"active": False, "pending": True}),
                 ("lifecycle_invalid", "invalid", {"active": True, "pending": True}),
                 ("lifecycle_unavailable", "unknown", {"active": True}))
        for code, state, flags in cases:
            with self.subTest(code=code, flags=flags):
                record = {"code": code, "unconfirmed_receipt": True, "retryable": True,
                          **dict.fromkeys(("state", "phase", "op_id", "action"), "private-detail"), **flags}
                report = self.receipt_health(record)
                row = report["places"]["main"]
                lifecycle = row["lifecycle"]
                self.assertEqual(lifecycle["code"], code)
                self.assertEqual(lifecycle["state"], state)
                self.assertIs(lifecycle["retryable"], False)
                self.assertIs(lifecycle["unconfirmed_receipt"], True)
                for key, flag in flags.items():
                    self.assertIs(lifecycle[key], flag)
                self.assertEqual(report["next"], row["next"])
                self.assertEqual(row["next"], lifecycle["action"])
                self.assertNotIn("private-detail", json.dumps(report))
                self.assertNotIn("wait", row["next"].lower())
                self.assertNotIn("receipt unconfirmed", row["next"])
                for phrase in ("Preserve the session", "Inspect Studio and the saved version",
                               "Do not retry, delete the record, close Studio or reconnect"):
                    self.assertIn(phrase, row["next"])

    def test_record_problem_stays_visible_alongside_independent_health_warnings(self):
        for options, priority in (({"restart": True}, "Restart this session"),
                                  ({"online": False}, "Run doctor"),
                                  ({"info": {"state": "ready", "sync_pending": True}}, "Inspect changes")):
            with self.subTest(options=options):
                report = self.receipt_health({"code": "lifecycle_invalid", "pending": True}, **options)
                self.assertIn(priority, report["next"])
                self.assertIn("Invalid Studio lifecycle record", report["places"]["main"]["next"])

    def test_record_errors_override_transient_hints_without_echoing_details(self):
        for code in ("lifecycle_invalid", "lifecycle_unavailable"):
            with self.subTest(code=code):
                detail = mcp_health.issue("private-detail network database is locked", "status",
                                          code=code, retry_safe=True)
                self.assertEqual(detail["code"], code)
                self.assertIs(detail["retryable"], False)
                self.assertIs(detail["retry_safe"], False)
                self.assertIn("Do not retry", detail["action"])
                self.assertNotIn("private-detail", json.dumps(detail))

    def test_invalid_record_blocks_managed_and_native_close_without_retry(self):
        for request in (call("studio", action="close"), call("studio_call", tool="close_place", confirm=True)):
            with (self.subTest(name=request["params"]["name"]),
                  mock.patch.object(mcp.studio_lifecycle, "operation",
                                    side_effect=mcp.studio_lifecycle.InvalidState()) as operation,
                  mock.patch.object(mcp, "studio_locked") as managed,
                  mock.patch.object(mcp, "dispatch_studio") as native):
                reply = mcp.handle(self.game, request)
                operation.assert_called_once()
                managed.assert_not_called()
                native.assert_not_called()
                self.assertTrue(reply["isError"])
                self.assertEqual(reply["_meta"]["code"], "lifecycle_invalid")
                self.assertIs(reply["_meta"]["retryable"], False)
                self.assertIs(reply["_meta"]["retry_safe"], False)
                self.assertIn("Do not retry", reply["_meta"]["action"])

    def test_health_only_reports_a_literal_unconfirmed_receipt_flag(self):
        for flags in ({}, {"unconfirmed_receipt": False}, {"unconfirmed_receipt": 1}):
            with self.subTest(flags=flags):
                report = self.receipt_health({"state": "saved", **flags})
                row = report["places"]["main"]
                self.assertNotIn("unconfirmed_receipt", row["lifecycle"])
                self.assertNotIn("next", row)
                self.assertEqual(report["next"], "Read the target scripts before editing.")

    def test_an_observer_cannot_use_the_configured_bridge_port(self):
        status = {"state": "live", "api_port": self.game.config["port"], "offline_reads": True}
        with mock.patch.object(self.game, "observer_status", return_value=status), \
                mock.patch.object(self.game, "key") as read, mock.patch.object(mcp, "loopback_opener") as send:
            with self.assertRaisesRegex(mcp.ToolError, "instance API"):
                self.game.live("main", "tree")
            read.assert_not_called()
            send.assert_not_called()

    def test_bad_listing_is_diagnostic_but_cannot_authorize_execute(self):
        bad = "- Current Studio Mode: Play (Client)\n- Available DataModels: Client"
        row = {"id": "window", "placeId": 1, "name": "Fixture", "state": bad}
        proxy = self.game._studio = mock.Mock(closed=False, process=None, failure=None)
        proxy.call_tool.return_value = {"studios": [row]}
        tools = [{"name": name, "inputSchema": {"type": "object", "properties": fields}} for name, fields in (
            ("list_roblox_studios", {}), ("get_studio_state", {"studio_id": {"type": "string"}}),
            ("execute_luau", {"studio_id": {"type": "string"}, "code": {"type": "string"}}))]
        proxy.request.return_value = {"content": [{"type": "text", "text": bad}]}
        with mock.patch.object(self.game, "studio_tools", return_value=tools):
            listing = mcp.tool_studio_call(self.game, {"tool": "list_roblox_studios"})
            self.assertIn("state_unparsed", listing["studios"][0])
            diagnostic = mcp.tool_studio_call(self.game, {"tool": "get_studio_state"})
            self.assertIn("state_unparsed", diagnostic)
            with self.assertRaises(mcp.ToolError):
                mcp.tool_studio_call(self.game, {"tool": "execute_luau", "arguments": {"code": ""}})
            proxy.request.assert_called_once()
            proxy.request.return_value = {"structuredContent": {"placeId": 2, "state": bad}}
            with self.assertRaises(mcp.ToolError):
                mcp.tool_studio_call(self.game, {"tool": "get_studio_state"})

    def native_proxy(self, rows=None):
        proxy = self.game._studio = mock.Mock(closed=False, process=None, failure=None)
        rows = rows if rows is not None else [{"id": "one", "placeId": 1, "pid": 27}]
        edit = {"playState": "Stopped", "availableDataModelTypes": ["Edit"]}
        proxy.call_tool.side_effect = lambda name, args: {"studios": rows} if name == "list_roblox_studios" else edit
        tools = [{"name": name, "inputSchema": {"properties": {} if name == "list_roblox_studios"
                                               else {"studio_id": {"type": "string"}}}}
                 for name in ("save_place", "close_place", "get_studio_state", "list_roblox_studios")]
        self.enterContext(mock.patch.object(self.game, "studio_tools", return_value=tools))
        self.enterContext(mock.patch.object(self.game, "observer_status", return_value={"state": "stopped"}))
        return proxy

    def native(self, tool="save_place", **options):
        return mcp.handle(self.game, call("studio_call", tool=tool, **{"confirm": True, **options}))

    def test_native_save_records_only_the_selected_alias_before_dispatch(self):
        self.game.config["places"]["other"] = {"place_id": 2}
        proxy = self.native_proxy([{"id": "one", "placeId": 1}, {"id": "two", "placeId": "002"}])
        record = self.game.state / "studio-other.state.json"
        receipt = {"status": "Saved", "version": 12, "studio_id": "two", "placeId": 2}
        observed = []

        def send(method, params):
            observed.append(json.loads(record.read_text(encoding="utf-8")))
            return {"structuredContent": receipt}

        proxy.request.side_effect = send
        with mock.patch.object(mcp.studio_lifecycle, "atomic_write",
                               wraps=mcp.studio_lifecycle.atomic_write) as write:
            response = self.native(arguments={"studio_id": "two"})
        self.assertNotIn("isError", response)
        self.assertEqual(json.loads(response["content"][0]["text"]), receipt)
        proxy.request.assert_called_once_with("tools/call", {"name": "save_place", "arguments": {"studio_id": "two"}})
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["phase"], "saving")
        self.assertIs(observed[0]["unconfirmed_receipt"], True)
        self.assertTrue(any(c.kwargs.get("durable") and json.loads(c.args[1]) == observed[0]
                            for c in write.call_args_list))
        final = mcp.studio_lifecycle.status(self.game, "other")
        self.assertEqual(final["state"], "saved")
        self.assertNotIn("unconfirmed_receipt", final)
        self.assertFalse((self.game.state / "studio-main.state.json").exists())
        self.assertFalse((self.game.state / "studio-open-main.lock").exists())

    def test_native_save_only_marks_after_selection_and_edit_guards(self):
        rows = [{"id": "one", "placeId": 1}, {"id": "two", "placeId": 1}]
        proxy = self.native_proxy(rows)
        self.assertTrue(self.native()["isError"])
        rows.pop()
        self.assertTrue(self.native(confirm=1)["isError"])
        self.assertTrue(self.native(arguments={"discard": True})["isError"])
        proxy.call_tool.side_effect = [{"studios": rows}, {"playState": "Playing",
                                                         "availableDataModelTypes": ["Edit", "Client"]}]
        self.assertTrue(self.native()["isError"])
        proxy.call_tool.side_effect = [{"studios": rows, "nextCursor": "page"}]
        self.assertTrue(self.native()["isError"])
        self.assertNotIn("unconfirmed_receipt", mcp.studio_lifecycle.status(self.game, "main"))
        proxy.request.assert_not_called()

    def test_lost_native_receipt_blocks_managed_and_native_close_after_restart(self):
        proxy = self.native_proxy()
        proxy.request.side_effect = TimeoutError("private-fixture")
        response = self.native()
        self.assertTrue(response["isError"])
        self.assertFalse(response["_meta"]["retry_safe"])
        self.assertEqual(response["_meta"]["code"], "save_unconfirmed")
        self.assertNotIn("private-fixture", json.dumps(response))
        fresh = mcp.Game(self.root)
        self.addCleanup(fresh.close)
        self.assertTrue(mcp.studio_lifecycle.status(fresh, "main")["unconfirmed_receipt"])
        with mock.patch.object(fresh, "studio", side_effect=AssertionError) as launch:
            with self.assertRaisesRegex(mcp.ToolError, "unconfirmed"):
                mcp.tool_studio_call(fresh, {"tool": "close_place", "confirm": True})
            launch.assert_not_called()
        title = "Fixture - Roblox Studio"
        with (mock.patch.object(studio, "_session"), mock.patch.object(studio, "_require_session"),
              mock.patch.object(studio, "_cached_title", return_value=None),
              mock.patch.object(studio, "place_window_title", return_value=title),
              mock.patch.object(studio, "_locate", return_value=studio._Window(27, 1, 17, title)),
              mock.patch.object(studio, "_studio_access", side_effect=AssertionError),
              mock.patch.object(studio, "terminate", side_effect=AssertionError),
              mock.patch.object(studio, "save_place", side_effect=AssertionError),
              mock.patch.object(studio, "save_status", side_effect=AssertionError),
              mock.patch.object(fresh, "cli", side_effect=lambda *args: studio.close_place(fresh, "main")),
              mock.patch.object(mcp, "tool_connect", side_effect=AssertionError)):
            outcome = mcp.tool_studio(fresh, {"action": "close", "reconnect": True})
        self.assertEqual(outcome["studio"]["state"], "not_saved")
        self.assertEqual(outcome["studio"]["code"], "save_unconfirmed")
        self.assertFalse(outcome["reconnected"])
        proxy.request.assert_called_once()

    def test_conflicting_or_temporal_native_receipts_never_clear_the_guard(self):
        proxy = self.native_proxy()
        valid = {"status": "Saved", "version": 8}
        replies = [{"structuredContent": valid | change} for change in (
            {"studio_id": "other"}, {"placeId": 2}, {"pid": 88}, {"version": True}, {"version": -1},
            {"receipt_confirmed": False}, {"proof": "cloud_version_after_script_edit"}, {"success": False},
            {"studio_id": "one", "extra": float("nan")})]
        replies += [{"structuredContent": {"status": "Saved"}},
                    {"structuredContent": valid, "content": [{"type": "text", "text": '{"status":"Failed"}'}]},
                    {"content": [{"type": "text", "text": '{"status":"Busy","status":"Saved","version":8}'}]}]
        record = self.game.state / "studio-main.state.json"
        for reply in replies:
            with self.subTest(reply=reply):
                record.unlink(missing_ok=True)
                proxy.request.reset_mock()
                proxy.request.return_value = reply
                self.assertTrue(self.native()["isError"])
                self.assertTrue(mcp.studio_lifecycle.status(self.game, "main")["unconfirmed_receipt"])
                self.assertTrue(self.native("close_place")["isError"])
                proxy.request.assert_called_once()
        proxy.request.reset_mock()
        proxy.request.return_value = {"content": [{"type": "text", "text": '{"status":"NotNeeded"}'}]}
        refused = self.native()  # A second save would hide what became of the first.
        self.assertIn("resolve_save", refused["content"][0]["text"])
        proxy.request.assert_not_called()
        record.unlink()
        self.assertNotIn("isError", self.native())
        self.assertNotIn("unconfirmed_receipt", mcp.studio_lifecycle.status(self.game, "main"))

    def test_unlabelled_receipt_cannot_follow_a_changed_window(self):
        rows = [{"id": "one", "placeId": 1, "pid": 27}]
        proxy = self.native_proxy(rows)

        def change_session(method, params):
            rows[0] = {"id": "one", "placeId": 1, "pid": 28}
            return {"structuredContent": {"status": "Saved", "version": 8}}

        proxy.request.side_effect = change_session
        self.assertTrue(self.native()["isError"])
        self.assertTrue(mcp.studio_lifecycle.status(self.game, "main")["unconfirmed_receipt"])
        proxy.request.assert_called_once()

    def test_native_local_save_is_bound_to_the_file_not_a_cloud_alias(self):
        local = self.root / "local.rbxl"
        local.touch()
        row = {"id": "local", "name": local.name}
        proxy = self.native_proxy([row])
        edit = {"playState": "Stopped", "availableDataModelTypes": ["Edit"], "filePath": str(local)}
        proxy.call_tool.side_effect = lambda name, args: {"studios": [row]} if name == "list_roblox_studios" else edit
        options = {"arguments": {"studio_id": "local"}, "local_file": str(local)}
        proxy.request.return_value = {"structuredContent": {"status": "Saved"}}
        self.assertNotIn("isError", self.native(**options))
        proxy.request.return_value = {"structuredContent": {"status": "Saved", "studio_id": "other"}}
        self.assertTrue(self.native(place="main", **options)["isError"])
        self.assertTrue(self.native("close_place", **options)["isError"])
        self.assertEqual(proxy.request.call_count, 2)
        self.assertEqual(mcp.studio_lifecycle.status(self.game, "main")["state"], "idle")

    def test_native_save_does_not_trust_a_replaced_proxy(self):
        proxy = self.native_proxy()
        replacement = mock.Mock(closed=False, process=None, failure=None)

        def replace(method, params):
            self.game._studio = replacement
            return {"structuredContent": {"status": "Saved", "version": 8}}

        proxy.request.side_effect = replace
        self.assertTrue(self.native()["isError"])
        self.assertTrue(mcp.studio_lifecycle.status(self.game, "main")["unconfirmed_receipt"])
        proxy.request.assert_called_once()
        replacement.request.assert_not_called()

    def test_alternate_proxy_errors_do_not_echo_bodies_or_release_a_save(self):
        proxy = self.native_proxy()
        marker = "private-fixture"
        failed = {"isError": True, "content": [{"type": "text", "text": "Studio is busy " + marker}]}
        stderr = self.enterContext(mock.patch("sys.stderr", new_callable=io.StringIO))
        for tool in ("get_studio_state", "save_place"):
            for answer in (failed, {"structuredContent": failed}, dict(failed, isError="true"),
                           studio.StudioMCPError(marker)):
                with self.subTest(tool=tool, answer=type(answer).__name__):
                    (self.game.state / "studio-main.state.json").unlink(missing_ok=True)
                    proxy.request.reset_mock()
                    proxy.request.side_effect = [answer]
                    report = self.native(tool)
                    self.assertTrue(report["isError"])
                    self.assertNotIn(marker, json.dumps(report))
                    self.assertNotIn(marker, stderr.getvalue())
                    proxy.request.assert_called_once()
                    if tool == "save_place":
                        self.assertTrue(mcp.studio_lifecycle.status(self.game, "main")["unconfirmed_receipt"])
                        record = self.game.state / "studio-main.state.json"
                        self.assertNotIn(marker, record.read_text(encoding="utf-8"))

    def test_only_disconnected_native_reads_can_reopen_the_proxy(self):
        retry = mock.Mock(side_effect=[OSError("broken pipe"), {"studios": []}])
        self.game._studio = mock.Mock(closed=True)
        result = mcp.call_local(self.game, "studio_call", retry, {"tool": "list_roblox_studios"})
        self.assertEqual(result, {"studios": []})
        self.assertEqual(retry.call_count, 2)
        for name in ("execute_luau", "save_place", "open_place", "close_place", "start_stop_play"):
            once = mock.Mock(side_effect=OSError("broken pipe"))
            with self.subTest(tool=name), self.assertRaises(OSError):
                mcp.call_local(self.game, "studio_call", once, {"tool": name, "confirm": True})
            once.assert_called_once()

    def test_error_is_actionable_without_repeating_writes(self):
        error = mcp.handle(self.game, call("change", edits=[], save=True, confirm=1))
        self.assertTrue(error["isError"])
        self.assertFalse(error["_meta"]["retry_safe"])
        self.assertTrue(error["_meta"]["action"])
        self.assertEqual(mcp_health.issue("database is locked", "status")["code"], "index_busy")
        result = mcp_health.key_result({"ok": False, "problem": "Roblox rejected the key: network unreachable"})
        self.assertTrue(result["retryable"])
        row = mcp_health.diagnostic_state({"state_raw": "Authorization header", "state_unparsed": "bad field"})
        self.assertEqual(row["state_raw"], "[redacted]")
        self.assertNotIn("rejected", result["problem"])
        self.assertEqual(mcp_health.clean_reason({"state": "ready", "reason":
                         "Complete. Last plugin transport error reported 89 min ago: transport_failed"})["reason"],
                         "Complete")

    def test_wait_does_not_launch_twice(self):
        gate, started = threading.Event(), threading.Event()
        def opened(game, args):
            mcp_jobs.callback()({"phase": "waiting_for_plugin"})
            started.set()
            gate.wait(30)
            return {"state": "ready"}
        with mock.patch.object(mcp, "studio_locked", side_effect=opened) as launch:
            result = mcp.tool_studio(self.game, {"action": "open", "background": True})
            try:
                self.assertTrue(started.wait(30))
                args = {"action": "wait", "job_id": result["job_id"], "wait": 0}
                self.assertEqual(mcp.tool_studio(self.game, args)["phase"], "waiting_for_plugin")
            finally:
                gate.set()
            done = mcp.tool_studio(self.game, {**args, "wait": 3})
            self.assertEqual(done["result"]["state"], "ready")
            self.assertEqual(mcp.tool_studio(self.game, args), done)
            launch.assert_called_once()

    def test_play_options_and_bounds(self):
        for field, bad in (("play_wait_seconds", 601), ("max_project_plays", 0), ("max_project_plays", True)):
            with self.assertRaises(ValueError):
                config.validate_config({**self.config, "play_test": {field: bad}})
        self.game.config["play_test"] = {"play_wait_seconds": 12, "max_project_plays": 7}
        self.assertEqual(mcp.play_wait({}, self.game), 12)
        options = {"file": "fixture.rbxl", "mode": "check", "report": "verdict", "force": True}
        request = mcp.play_request(mcp.play_arguments(options)[0], "fixture.rbxl")
        self.assertTrue(options.items() <= request.items())
        with self.assertRaises(mcp.ToolError):
            mcp.play_arguments({**options, "allow_http": True})
        args = cli.parser().parse_args(["play-test", "--file", "fixture.rbxl", "--mode", "check",
                                        "--report", "verdict", "--force"])
        self.assertEqual((args.mode, args.report, args.force), ("check", "verdict", True))

    def test_saved_preparation_gives_up_the_serial_turn(self):
        turn = threading.Event()
        def prepare(*args, **kwargs):
            self.assertTrue(turn.is_set())
            raise mcp.ToolError("end fixture")
        with mock.patch.object(mcp, "start_kiu_play", side_effect=prepare):
            mcp.CALLS.begin(3, turn)
            try:
                with self.assertRaisesRegex(mcp.ToolError, "end fixture"):
                    mcp.tool_play_test(self.game, {"source": "saved", "wait": 0})
            finally:
                mcp.CALLS.end()
        self.assertNotIn(self.root, mcp.PLAY_STARTING)


class BinaryUpdateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.game = mock.Mock(root=self.root)
        self.preview = self.enterContext(mock.patch.object(installation, "binary_update_plan"))
        self.native = self.enterContext(mock.patch.object(installation, "update_binaries", return_value={"ok": True}))
        self.regular = self.enterContext(mock.patch.object(installation, "update"))

    def test_preview_preserves_tool_error_and_exposes_only_safe_fields(self):
        row = {"source": "workspace", "path": "private-detail", "reason": "workspace_mismatch",
               "sha256": "private-detail", "stale": True}
        self.preview.return_value = {"action": "private-detail", "binaries": {"play_test": row}}
        with self.assertRaises(mcp.ToolError) as refused:
            mcp.tool_update(self.game, {"binaries": True})
        self.preview.assert_called_once_with(self.root)
        self.assertIn("workspace_mismatch", str(refused.exception))
        self.assertNotIn("private-detail", str(refused.exception))
        reply = mcp.handle(self.game, call("update", binaries=True, confirm=False))
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["_meta"]["code"], "confirmation_required")
        self.assertFalse(reply["_meta"]["retry_safe"])
        self.assertEqual(reply["_meta"]["binaries"]["play_test"]["reason"], "workspace_mismatch")
        self.assertIn("Finish active Play", reply["_meta"]["action"])
        self.assertIn("confirm=true", reply["content"][0]["text"])
        self.assertNotIn("private-detail", json.dumps(reply))
        self.native.assert_not_called()
        self.regular.assert_not_called()

    def test_override_advice_never_echoes_a_path_or_free_text(self):
        row = {"source": "override", "path": "private-detail", "reason": "private-detail"}
        self.preview.return_value = {"binaries": {"play_test": row}, "action": "private-detail"}
        reply = mcp.handle(self.game, call("update", binaries=True))
        self.assertIn("override", reply["_meta"]["action"])
        self.assertNotIn("private-detail", json.dumps(reply))
        self.native.assert_not_called()
        self.regular.assert_not_called()

    def test_unavailable_plan_keeps_confirmation_required(self):
        for problem in (OSError("private-detail"), RuntimeError("private-detail"), None, {"binaries": []}):
            with self.subTest(problem=problem):
                self.preview.side_effect = [problem]
                reply = mcp.handle(self.game, call("update", binaries=True))
                self.assertTrue(reply["isError"])
                self.assertEqual(reply["_meta"]["code"], "confirmation_required")
                self.assertIn("Check status", reply["_meta"]["action"])
                self.assertIn("confirm=true", reply["content"][0]["text"])
                self.assertNotIn("private-detail", json.dumps(reply))
        self.native.assert_not_called()
        self.regular.assert_not_called()

    def test_invalid_arguments_cannot_select_an_update_or_a_preview(self):
        for options in ({"binaries": False}, {"binaries": 1}, {"binaries": None}, {"binaries": "true"},
                        {"binaries": True, "confirm": 1}, {"binaries": True, "confirm": "true"},
                        {"binaries": True, "confirm": None}, {"binaries": True, "restart": False},
                        {"binaries": True, "restart": True, "confirm": True}, {"confirm": False},
                        {"confirm": True}, {"binary": True}, {"place": 1}, {"restart": "false"}):
            with self.subTest(options=options), self.assertRaises(mcp.ToolError):
                mcp.tool_update(self.game, options)
        self.preview.assert_not_called()
        self.native.assert_not_called()
        self.regular.assert_not_called()

    def test_explicit_approval_only_calls_the_matching_installer(self):
        self.assertTrue(mcp.tool_update(self.game, {"binaries": True, "confirm": True})["ok"])
        self.native.assert_called_once_with(self.root)
        self.regular.assert_not_called()
        mcp.tool_update(self.game, {"restart": False})
        self.regular.assert_called_once_with(self.root, restart=False)
        self.native.assert_called_once()
        self.preview.assert_not_called()

    def test_a_failed_native_update_is_never_repeated_or_replaced(self):
        self.native.side_effect = OSError("private-detail")
        reply = mcp.handle(self.game, call("update", binaries=True, confirm=True))
        self.assertTrue(reply["isError"])
        self.assertNotIn("private-detail", json.dumps(reply))
        self.native.assert_called_once_with(self.root)
        self.regular.assert_not_called()
        self.preview.assert_not_called()


class Pipe:
    """Lines from one thread to another, and the worker behind them when it is one."""

    def __init__(self, closing=lambda: None):
        self.lines, self.closing, self.received, self.gone = queue.Queue(), closing, [], threading.Event()
        self.stdin = self.stdout = self

    def readline(self, _limit=None):
        return self.lines.get(timeout=10)

    def write(self, data):
        self.received.append(json.loads(data))
        if "id" in self.received[-1]:
            self.lines.put(json.dumps({"id": self.received[-1]["id"], "result": len(self.received)}))

    def flush(self):
        pass

    def close(self):
        if not self.gone.is_set():
            self.closing()
            self.gone.set()
            self.lines.put("")

    def wait(self, timeout=None):
        pass


class RestTests(unittest.TestCase):
    LIST, PING = {"id": 1, "method": "tools/list"}, {"id": 2, "method": "ping"}
    READY = {"method": "notifications/initialized"}
    CALL = {**call("status"), "id": 3}

    def setUp(self):
        self.client, self.replies, self.workers, self.closing = Pipe(), queue.Queue(), [], lambda: None
        self.enterContext(mock.patch.object(mcp_transport.subprocess, "Popen", side_effect=self.popen))
        self.enterContext(mock.patch.object(mcp_transport, "REST_SECONDS", 0))
        self.proxy = mcp_transport.Proxy(None, self.replies.put)

    def popen(self, *_, **__):
        self.workers.append(Pipe(lambda: self.closing()))
        self.addCleanup(self.workers[-1].close)
        return self.workers[-1]

    def run_proxy(self):
        thread = threading.Thread(target=self.proxy.run, args=(self.client,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(self.client.lines.put, "")

    def send(self, *messages):
        for message in messages:
            self.client.lines.put(json.dumps(message))

    def answered(self):
        return self.replies.get(timeout=10)["id"]

    def test_a_worker_that_only_listed_tools_goes_and_the_first_call_starts_one(self):
        self.run_proxy()
        self.send(self.LIST)
        self.assertEqual(self.answered(), 1)
        self.assertTrue(self.workers[0].gone.wait(10))
        self.send(self.READY, self.PING)
        self.assertEqual(self.answered(), 2)
        self.assertEqual(len(self.workers), 1, "neither needs a worker")
        self.send(self.CALL)
        self.assertEqual(self.answered(), 3)
        self.assertEqual([worker.received for worker in self.workers], [[self.LIST], [self.CALL]])

    def test_a_chat_that_rested_across_an_upgrade_is_told_to_restart(self):
        self.assertEqual(self.proxy.environment["STUDIOWORKFLOW_RELAY_VERSION"], mcp_health.__version__)
        self.enterContext(mock.patch.object(mcp_health, "fingerprint", return_value=mcp_health.LOADED))
        self.enterContext(mock.patch.object(mcp_health, "installed_version", return_value=mcp_health.__version__))
        for relay, warned in ((mcp_health.__version__, 0), ("1.0.0", 1)):
            warnings = []
            with mock.patch.dict(os.environ, STUDIOWORKFLOW_RELAY_VERSION=relay):
                found = mcp_health.versions(None, warnings)
            self.assertEqual((found["loaded"], found["restart_required"], len(warnings)), (relay, bool(warned), warned))

    def test_a_later_list_starts_a_worker_that_goes_too(self):
        self.run_proxy()
        for number in range(2):
            self.send(self.LIST)
            self.assertEqual(self.answered(), 1)
            self.assertTrue(self.workers[number].gone.wait(10))

    def test_messages_that_arrive_while_the_worker_goes_reach_the_next_one(self):
        cancel = {"method": "notifications/cancelled", "params": {"requestId": 5}}
        self.closing = lambda: self.send(self.CALL, cancel, {**self.CALL, "id": 5}, {**self.CALL, "id": 6})
        self.run_proxy()
        self.send(self.LIST)
        self.assertEqual([self.answered() for _ in range(3)], [1, 3, 6])
        self.closing = lambda: None
        self.assertEqual([message["id"] for message in self.workers[1].received], [3, 6])
        self.assertEqual(self.workers[0].received, [self.LIST])

    def test_a_worker_with_a_call_or_a_pending_request_stays(self):
        self.assertIsNone(self.proxy.rest())
        self.proxy.request(self.LIST)
        self.assertIsNone(self.proxy.rest(), "the answer is on its way")
        self.proxy.forget(1)
        self.assertEqual(self.proxy.rest(), 0)
        with mock.patch.object(mcp_transport, "REST_SECONDS", 100):
            self.assertGreater(self.proxy.rest(), 90)
        self.proxy.request(self.CALL)
        self.proxy.request({"method": "notifications/cancelled", "params": {"requestId": 3}})
        self.assertFalse(self.proxy.pending)
        self.assertIsNone(self.proxy.rest(), "a cancelled call may still hold a job")
        self.proxy.lost(True)
        self.proxy.request(self.LIST)
        self.proxy.forget(1)
        self.assertIsNone(self.proxy.rest())


class TransportTests(unittest.TestCase):
    def test_unknown_delivery_is_never_replayed(self):
        for event in (call("studio", action="save"), call("studio_call", tool="execute_luau"),
                      call("live_luau"), call("change"), call("play_test"), call("connect")):
            self.assertFalse(mcp_transport.replayable(event))
        replies = []
        proxy = mcp_transport.Proxy(None, replies.append)
        first, second = mock.Mock(stdin=io.BytesIO()), mock.Mock(stdin=io.BytesIO())
        proxy.worker = first
        proxy.request(call("status"))
        proxy.request({**call("studio", action="save"), "id": 2})
        with mock.patch.object(proxy, "start", side_effect=lambda: setattr(proxy, "worker", second)):
            proxy.lost(True)
            self.assertEqual(json.loads(second.stdin.getvalue()), call("status"))
            self.assertEqual(replies[0]["id"], 2)
            self.assertFalse(replies[0]["error"]["data"]["retry_safe"])
            proxy.lost(True)
            self.assertEqual([r["id"] for r in replies], [2, 1])

    def test_early_cancellation_drops_one_arrival_without_starting_a_worker(self):
        for request in ({"id": 3, "method": "tools/list"}, call("change"), call("studio", action="save"),
                        call("studio_call", tool="execute_luau"), call("read")):
            with self.subTest(request=request):
                proxy = mcp_transport.Proxy(None, self.fail)
                child = mock.Mock(stdin=io.BytesIO())
                with mock.patch.object(proxy, "start", side_effect=lambda: setattr(proxy, "worker", child)) as start:
                    notice = {"method": "notifications/cancelled", "params": {"requestId": request["id"]}}
                    proxy.request(notice)
                    proxy.request(notice)
                    proxy.request(request)
                    start.assert_not_called()
                    self.assertFalse(proxy.pending)
                    self.assertFalse(proxy.cancelled)
                    self.assertEqual(proxy.retained, 0)
                    proxy.lost(True)
                    start.assert_not_called()
                    later = {**call("status"), "id": request["id"]}
                    proxy.request(later)
                    self.assertEqual(json.loads(child.stdin.getvalue()), later)

    def test_cancellations_survive_reconnection_and_only_safe_reads_resume(self):
        proxy = mcp_transport.Proxy(None, self.fail)
        first, second = mock.Mock(stdin=io.BytesIO()), mock.Mock(stdin=io.BytesIO())
        proxy.worker = first
        proxy.request({"method": "notifications/cancelled", "params": {"requestId": "1"}})
        proxy.request({"method": "notifications/cancelled", "params": {"requestId": 3}})
        read = call("read")
        proxy.request(read)
        self.assertEqual(json.loads(first.stdin.getvalue()), read)
        with mock.patch.object(proxy, "start", side_effect=lambda: setattr(proxy, "worker", second)):
            proxy.lost(True)
            proxy.request({**call("studio", action="save"), "id": "1"})
            proxy.request({"id": 3, "method": "tools/list"})
            self.assertEqual(json.loads(second.stdin.getvalue()), read)
            self.assertEqual(proxy.pending, {1: (b"", True)})
            self.assertEqual(proxy.retained, 0)
            self.assertFalse(proxy.cancelled)

    def test_cancellation_limit_cannot_evict_an_earlier_cancelled_write(self):
        replies = []
        proxy = mcp_transport.Proxy(None, replies.append)
        with mock.patch.object(mcp_transport, "MAX_CANCELLED", 2), mock.patch.object(proxy, "start") as start:
            for identifier in (True, [], None, 1, 1, "x" * 5000):
                proxy.request({"method": "notifications/cancelled", "params": {"requestId": identifier}})
            self.assertEqual(len(proxy.cancelled), 2)
            self.assertFalse(proxy.cancelled.overflow)
            proxy.request({"method": "notifications/cancelled", "params": {"requestId": 2}})
            self.assertTrue(proxy.cancelled.overflow)
            self.assertEqual(len(proxy.cancelled), 2)
            proxy.request(call("change"))
            self.assertFalse(replies)
            proxy.request({**call("studio", action="save"), "id": 2})
            self.assertEqual(replies[0]["error"]["data"]["code"], "cancellation_limit")
            self.assertFalse(proxy.pending)
            start.assert_not_called()

    def test_worker_refuses_overflow_without_dispatching_a_mutation(self):
        calls, replies, turn = mcp.Calls(), [], threading.Event()
        with mock.patch.object(mcp, "CALLS", calls), mock.patch.object(mcp_transport, "MAX_CANCELLED", 1), \
                mock.patch.object(mcp, "handle") as handle:
            calls.cancel(1)
            calls.cancel(2)
            mcp.respond(None, call("change"), replies.append, turn)
            self.assertTrue(turn.is_set())
            self.assertFalse(replies)
            mcp.respond(None, {**call("studio", action="save"), "id": 2}, replies.append)
            self.assertEqual(replies[0]["error"]["data"]["code"], "cancellation_limit")
            self.assertFalse(calls.active)
            handle.assert_not_called()

    def test_cancelled_read_is_not_replayed(self):
        proxy = mcp_transport.Proxy(None, self.fail)
        proxy.worker = mock.Mock(stdin=io.BytesIO())
        proxy.request(call("read"))
        proxy.request({"method": "notifications/cancelled", "params": {"requestId": 1}})
        proxy.lost(True)
        self.assertFalse(proxy.pending)
