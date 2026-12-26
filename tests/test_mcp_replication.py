"""Isolated play_test through MCP using a disposable file and simulated process replies."""

import copy
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from studioworkflow import mcp, playtest, replication


class IsolatedPlayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "Café 1.rbxlx"
        self.file.write_bytes(b"fixture")
        self.catalog = mcp.Catalog(self.root)
        self.projects = {"one": {"root": str(self.root), "installation_id": "a" * 16}}
        self.catalog.projects.read = lambda: self.projects
        self.configs = {self.root: {"places": {"demo": {}}, "installation_id": "a" * 16}}
        self.enterContext(mock.patch.object(mcp, "read_config", side_effect=self.configs.__getitem__))
        self.game = self.catalog.game("one")
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("STUDIOWORKFLOW_PLAY_TEST", None)  # an executable chosen there wins over the workspace's
        self.workspace = self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.root / "custom"))
        self.binary = self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.root / "play_test"))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.enterContext(mock.patch.object(playtest.play_process, "run", side_effect=AssertionError("unexpected process")))
        self.start = self.enterContext(mock.patch.object(mcp, "start_play", wraps=mcp.start_play))
        self.run = self.enterContext(mock.patch.object(playtest.Job, "run"))
        self.addCleanup(mcp.cancel_plays)
        self.args = {
            "file": self.file.name, "replication": {"mode": "isolated", "clients": 2, "latency_frames": 3},
            "steps": [{"run": "return 1"}, {"wait": 0.1}, {"run": "return 2", "on": "client", "as": 2}],
        }
        self.report = {
            "ok": True, "stopped": "steps done",
            "replication": {"mode": "isolated", "version": 1, "worlds": 3, "clients": 2, "latency_frames": 3,
                            "frames": 96, "delivered": 1, "pending": 2, "changes_delivered": 4, "changes_pending": 1},
            "steps": [{"i": 1, "ok": True, "on": "server", "value": 1}, {"i": 2, "ok": True, "wait": 0.1},
                      {"i": 3, "ok": True, "on": "client", "as": 2, "value": 2}],
            "not_covered": ["network: ownership"],
        }
        self.run.return_value = (0, json.dumps(self.report), "")

    def play(self, args):
        response = mcp.handle(self.catalog, {"method": "tools/call", "params": {"name": "play_test", "arguments": args}})
        text = response["content"][0]["text"]
        self.assertLessEqual(len(text), mcp.MAX_OUTPUT)
        if response.get("isError"):
            raise mcp.ToolError(text)
        return json.loads(text)

    def assert_pages(self, cursor, expected, **route):
        self.assertTrue(cursor["truncated"])
        self.assertEqual(cursor["next_offset"], 0)
        self.assertLess(len(mcp.compact_json(cursor)), 4096)
        poll = dict(route, run_id=cursor["run_id"])
        self.assertEqual(self.play(poll), cursor)
        pieces = []
        offset = 0
        while offset is not None:
            page = self.play(dict(poll, report_offset=offset))
            self.assertEqual(page["report_offset"], offset)
            self.assertEqual(page["run_id"], cursor["run_id"])
            pieces.append(page["report_json"])
            offset = page["next_offset"]
            if offset is not None:
                self.assertGreater(offset, page["report_offset"])
        text = "".join(pieces)
        self.assertEqual(len(text), cursor["total_chars"])
        self.assertEqual(json.loads(text), expected)
        self.assertFalse(mcp.PLAYS)

    def two_projects(self):
        other = self.root / "other"
        other.mkdir()
        self.projects["two"] = {"root": str(other), "installation_id": "b" * 16}
        self.configs[other] = {"places": {"demo": {}}, "installation_id": "b" * 16}
        return other

    def test_catalog_describes_only_the_public_option_and_its_steps(self):
        tools = mcp.handle(self.catalog, {"method": "tools/list"})["tools"]
        play = next(tool for tool in tools if tool["name"] == "play_test")
        self.assertIn("disposable", play["description"])
        self.assertNotIn("replication_v1", json.dumps(play))
        schema = play["inputSchema"]
        option = schema["properties"]["replication"]
        self.assertEqual(set(option["required"]), {"mode", "clients"})
        self.assertFalse(option["additionalProperties"])
        fields = option["properties"]
        self.assertEqual(fields["mode"]["enum"], ["isolated"])
        self.assertEqual(fields["clients"], {"type": "integer", "minimum": 1, "maximum": 8})
        self.assertEqual(fields["latency_frames"], {"type": "integer", "minimum": 0, "maximum": 120, "default": 0})
        self.assertEqual(schema["if"]["required"], ["replication"])
        isolated = schema["then"]
        self.assertFalse(isolated["additionalProperties"])
        self.assertEqual(set(isolated["properties"]), set(self.args) | {"place"})
        routing = isolated["properties"]["place"]
        self.assertRegex("two/demo", routing["pattern"])
        self.assertNotRegex("demo", routing["pattern"])
        direct = mcp.handle(self.game, {"method": "tools/list"})["tools"]
        local = next(tool["inputSchema"]["then"] for tool in direct if tool["name"] == "play_test")
        self.assertEqual(set(local["properties"]), set(self.args))
        self.assertEqual(set(isolated["required"]), set(self.args))
        steps = isolated["properties"]["steps"]
        self.assertEqual((steps["minItems"], steps["maxItems"]), (1, 200))
        actions = {item["required"][0]: item for item in steps["items"]["oneOf"]}
        self.assertEqual(set(actions), {"wait", "run"})
        self.assertEqual(set(actions["run"]["properties"]), {"run", "on", "as", "timeout"})
        self.assertEqual(actions["run"]["then"]["properties"]["on"]["enum"], ["client"])
        self.workspace.assert_not_called()

    def test_public_job_one_wire_envelope_and_all_evidence_on_every_run(self):
        original = copy.deepcopy(self.args)
        with mock.patch.object(mcp, "play_place", side_effect=AssertionError("shared source")):
            for _ in range(2):
                self.assertEqual(self.play(self.args), self.report)
        expected = replication.normalize(dict(original, file=str(self.file)))
        self.assertEqual(self.args, original)
        self.assertEqual(self.start.call_args_list, [mock.call(expected, workspace=self.game.root)] * 2)
        self.assertEqual(len(self.run.call_args_list), 2)
        for call in self.run.call_args_list:
            self.assertEqual(json.loads(call.args[1]), {"replication_v1": expected})
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(mcp.PLAY_TOPICS)
        self.assertFalse(self.game.state.exists())

    def test_workspace_executable_is_host_only(self):
        self.workspace.return_value.touch()
        with mock.patch.object(mcp, "os", mock.Mock(wraps=os, environ={})):
            self.assertEqual(self.play(self.args), self.report)
        self.binary.assert_not_called()
        command, text = self.run.call_args.args[:2]
        self.assertEqual(command, [str(self.workspace.return_value)])
        self.assertNotIn("_binary", text)

    def test_catalog_route_selects_relative_file_binary_and_job_only(self):
        other = self.two_projects()
        selected = other / self.file.name
        selected.write_bytes(b"other fixture")
        args = dict(self.args, place="two/demo")
        expected = replication.normalize(dict(self.args, file=str(selected)))
        with mock.patch.object(mcp, "play_place") as source, mock.patch.object(threading, "Thread") as thread, \
                mock.patch.object(mcp, "PLAY_WAIT_SECONDS", 0):
            started = self.play(args)
            self.assertEqual(args, dict(self.args, place="two/demo"))
            self.workspace.assert_called_once_with(other)
            self.start.assert_called_once_with(expected, workspace=other)
            run_id = started["run_id"]
            self.assertEqual(mcp.PLAYS[run_id].root, other)
            with self.assertRaisesRegex(mcp.ToolError, "project/alias"):
                self.play({"run_id": run_id, "cancel": True})
            with self.assertRaisesRegex(mcp.ToolError, "Unknown place"):
                self.play({"run_id": run_id, "place": "two/missing", "cancel": True})
            for cancel in (False, True):
                with self.assertRaisesRegex(mcp.ToolError, "No play test"):
                    self.play({"run_id": run_id, "place": "one/demo", "cancel": cancel})
            self.assertFalse(mcp.PLAYS[run_id].cancelled)
            thread.call_args.kwargs["target"]()
            self.assertEqual(self.play({"run_id": run_id, "place": "two/demo"}), self.report)
            source.assert_not_called()
        self.run.assert_called_once()
        self.assertEqual(json.loads(self.run.call_args.args[1]), {"replication_v1": expected})
        self.assertFalse(mcp.PLAYS)

    def test_last_and_exact_reject_invalid_routes_before_read_page_or_cancel(self):
        other = self.two_projects()
        self.configs[self.root]["places"]["unique"] = {}
        with mock.patch.object(threading, "Thread") as thread, mock.patch.object(mcp, "PLAY_WAIT_SECONDS", 0):
            run_id = self.play(dict(self.args, place="one/demo"))["run_id"]
            thread.call_args.kwargs["target"]()
        job = mcp.PLAYS[run_id]
        # "last" is refused while a workspace has several pending runs, so the others belong to the other project.
        older = mock.Mock(root=other, isolated=False, done=threading.Event())
        newer = mock.Mock(root=other, isolated=False, done=threading.Event())
        jobs = {"older": older, run_id: job, "newer": newer}
        mcp.PLAYS.clear()
        mcp.PLAYS.update(jobs)
        with mock.patch.object(mcp, "play_answer") as answer:
            for selector in ("last", run_id):
                for route, reason in (
                    ({}, "project/alias"), ({"place": "one"}, "project/alias"),
                    ({"place": "unique"}, "project/alias"), ({"place": "demo"}, "project/alias"),
                    ({"place": "missing/demo"}, "Unknown project"), ({"place": "one/missing"}, "Unknown place"),
                    ({"place": "one/"}, "project/alias"), ({"place": None}, "project/alias"),
                ):
                    for action in ({}, {"cancel": True}, {"report_offset": 0}):
                        with self.subTest(selector=selector, route=route, action=action), self.assertRaisesRegex(
                                mcp.ToolError, reason):
                            self.play({"run_id": selector, **route, **action})
            self.configs[other]["places"]["one"] = {}
            with self.assertRaisesRegex(mcp.ToolError, "project/alias"):
                self.play({"run_id": "last", "place": "one", "cancel": True})
            answer.assert_not_called()
            self.assertEqual(mcp.PLAYS, jobs)
            self.assertFalse(job.cancelled)
        self.assertEqual(self.play({"run_id": "last", "place": "one/demo"}), self.report)
        self.assertEqual(mcp.PLAYS, {"older": older, "newer": newer})
        older.cancel.assert_not_called()
        newer.cancel.assert_not_called()
        self.start.assert_called_once()
        self.run.assert_called_once()

    def test_last_rechecks_registration_alias_and_root_without_switching_jobs(self):
        other = self.two_projects()
        with mock.patch.object(threading, "Thread") as thread, mock.patch.object(mcp, "PLAY_WAIT_SECONDS", 0):
            run_id = self.play(dict(self.args, place="one/demo"))["run_id"]
            args = {"run_id": "last", "place": "one/demo", "cancel": True}
            with mock.patch.dict(self.configs[self.root]["places"], {"renamed": {}}, clear=True), \
                    self.assertRaisesRegex(mcp.ToolError, "Unknown place"):
                self.play(args)
            with mock.patch.dict(self.projects["one"], installation_id="b" * 16), \
                    self.assertRaisesRegex(mcp.ToolError, "installation changed"):
                self.play(args)
            with mock.patch.dict(self.projects["one"], root="//host/share"), \
                    mock.patch.object(Path, "resolve") as resolve, self.assertRaisesRegex(mcp.ToolError, "No play test last"):
                self.play(args)
            resolve.assert_not_called()
            foreign = mock.Mock(root=other, isolated=True, done=threading.Event())
            with mock.patch.dict(mcp.PLAYS, foreign=foreign), \
                    mock.patch.object(self.catalog, "isolated_workspace", return_value=self.catalog.game("two")), \
                    self.assertRaisesRegex(mcp.ToolError, "No play test last"):
                self.play(args)
            foreign.cancel.assert_not_called()
            self.assertFalse(mcp.PLAYS[run_id].cancelled)

            validate = self.catalog.isolated_workspace
            later = mock.Mock(root=self.root, isolated=False, done=threading.Event())

            def register_later(arguments):
                mcp.PLAYS["later"] = later
                return validate(arguments)

            with mock.patch.dict(mcp.PLAYS), mock.patch.object(self.catalog, "isolated_workspace", register_later):
                result = self.play(args)
                self.assertTrue(result["cancelling"])
                self.assertEqual(result["run_id"], run_id)
                self.assertIn("later", mcp.PLAYS)
                later.cancel.assert_not_called()
            thread.call_args.kwargs["target"]()
            self.assertTrue(self.play(dict(args, run_id=run_id, cancel=False))["cancelled"])
        self.start.assert_called_once()
        self.run.assert_not_called()

    def test_missing_local_file_never_uses_another_project_or_export(self):
        self.two_projects()
        with mock.patch.object(mcp, "play_place") as source, self.assertRaisesRegex(mcp.ToolError, "local place file"):
            self.play(dict(self.args, place="two/demo"))
        source.assert_not_called()
        self.run.assert_not_called()
        self.assertFalse(mcp.PLAYS)

    def test_ambiguous_or_unknown_catalog_route_never_starts_or_polls(self):
        self.two_projects()
        with mock.patch.object(mcp, "project_plays") as jobs, mock.patch.object(mcp, "play_place") as source, \
                mock.patch.object(playtest, "Job") as job:
            with mock.patch.object(self.catalog, "route") as route:
                with self.assertRaisesRegex(mcp.ToolError, "project/alias"):
                    self.play(self.args)
                route.assert_not_called()
            for place, reason in (("demo", "project/alias"), ("one", "project/alias"), ("unknown/demo", "Unknown project"),
                                  ("one/unknown", "Unknown place")):
                with self.subTest(place=place), self.assertRaisesRegex(mcp.ToolError, reason):
                    self.play(dict(self.args, place=place))
            jobs.assert_not_called()
            source.assert_not_called()
            job.assert_not_called()
        self.workspace.assert_not_called()
        self.start.assert_not_called()

    def test_catalog_route_is_not_a_workspace_or_host_argument(self):
        args = dict(self.args, place="one/demo")
        with self.assertRaisesRegex(mcp.ToolError, "exactly file"):
            mcp.call_tool(self.game, "play_test", args)
        with self.assertRaisesRegex(ValueError, "exactly file"):
            replication.normalize(args)
        self.workspace.assert_not_called()
        self.start.assert_not_called()

    def test_current_registration_and_alias_required_without_touching_studio(self):
        args = dict(self.args, place="one/demo")
        with mock.patch.object(self.game, "close") as close, mock.patch.object(mcp, "project_plays") as jobs:
            self.configs[self.root] = {"places": {"renamed": {}}, "installation_id": "a" * 16}
            with self.assertRaisesRegex(mcp.ToolError, "Unknown place"):
                self.play(args)
            self.projects["one"]["root"] = str(self.two_projects())
            with self.assertRaisesRegex(mcp.ToolError, "installation changed"):
                self.play(args)
            self.projects["one"]["root"] = "//host/share"
            with mock.patch.object(mcp, "Game") as game, self.assertRaisesRegex(mcp.ToolError, "local workspace"):
                self.play(args)
            game.assert_not_called()
            close.assert_not_called()
            jobs.assert_not_called()
        self.workspace.assert_not_called()
        self.start.assert_not_called()

    def test_invalid_inputs_have_no_routing_job_or_source_effects(self):
        bad = [
            {"replication_v1": self.args}, {"replication": self.args["replication"]},
            dict(self.args, file="https://example.invalid/place.rbxl"), dict(self.args, file="//host/share/p.rbxl"),
            dict(self.args, replication=None), dict(self.args, replication=False),
            dict(self.args, replication={"mode": "isolated", "clients": True}),
            dict(self.args, replication={"mode": "shared", "clients": 2}),
            dict(self.args, steps=[]), dict(self.args, steps=[{"capture": True}]),
            dict(self.args, steps=[{"wait": True}]), dict(self.args, steps=[{**self.args["steps"][2], "as": 3}]),
        ]
        for key, value in (("source", "live"), ("source", "saved"), ("source", "last"),
                           ("place_id", 1), ("studio_id", "studio"), ("datamodel_type", "Edit"), ("profile", "p"),
                           ("profile_dir", "folder"), ("reset_profile", False), ("seed_from_real", True), ("user", 1),
                           ("seed", []), ("local_scripts", False), ("allow_http", True), ("perf", False),
                           ("strict_apis", False), ("players", 2), ("report", "short"), ("wait", 0), ("run_id", "last"),
                           ("cancel", False), ("report_offset", 0), ("_binary", "override"), ("replication_v1", None)):
            bad.append({**self.args, key: value})
        bad.extend(dict(args, place="one/demo") for args in bad.copy())
        bad.extend(dict(self.args, place=place) for place in (None, False, 1, "", " ", "one/", "/demo", "one/demo/extra"))
        with mock.patch.object(self.catalog.projects, "read") as projects, mock.patch.object(self.catalog, "route") as route, \
                mock.patch.object(mcp, "project_plays") as jobs, \
                mock.patch.object(mcp, "play_place") as source, mock.patch.object(playtest, "Job") as job:
            for args in bad:
                with self.subTest(args=args):
                    with self.assertRaises(mcp.ToolError):
                        self.play(args)
                    with self.assertRaises(mcp.ToolError):
                        mcp.tool_play_test(self.game, args)
            for effect in (projects, route, jobs, source, self.start, job, self.workspace, self.binary):
                effect.assert_not_called()
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(self.game.state.exists())

    def test_old_or_shared_result_never_retries_without_isolation(self):
        for code, result, reason in ((1, {"error": "file is required"}, "older"),
                                     (0, {"ok": True, "stopped": "steps done"}, "replication")):
            with self.subTest(code=code):
                self.run.reset_mock()
                self.run.return_value = (code, json.dumps(result), "")
                with self.assertRaisesRegex(mcp.ToolError, reason):
                    self.play(self.args)
                self.run.assert_called_once()
                self.assertEqual(set(json.loads(self.run.call_args.args[1])), {"replication_v1"})
                self.assertFalse(mcp.PLAYS)

    def test_async_poll_or_cancel_never_starts_another_job(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), mock.patch.object(threading, "Thread") as thread, \
                    mock.patch.object(mcp, "PLAY_WAIT_SECONDS", 0):
                started = self.play(self.args)
                self.assertTrue(started["running"])
                poll = {"run_id": started["run_id"]}
                self.assertEqual(self.play({"run_id": "last"})["run_id"], poll["run_id"])
                direct = mcp.call_tool(self.game, "play_test", {"run_id": "last"})
                self.assertEqual(direct["run_id"], poll["run_id"])
                if cancel:
                    self.assertTrue(self.play(dict(poll, cancel=True))["cancelling"])
                thread.return_value.start.assert_called_once()
                thread.call_args.kwargs["target"]()
                result = self.play(poll)
                if cancel:
                    self.assertTrue(result["cancelled"])
                else:
                    self.assertEqual(result, self.report)
                self.assertFalse(mcp.PLAYS)
        self.assertEqual(self.start.call_count, 2)
        self.run.assert_called_once()

    def test_failed_run_keeps_evidence_in_cursor_and_complete_report_in_pages(self):
        failed = dict(copy.deepcopy(self.report), ok=False, error="client failed", stopped="step 3 failed", failed_step=3,
                      errors=[{"world": "client 2", "message": "x" * mcp.MAX_OUTPUT}])
        failed["steps"][-1] = {"i": 3, "ok": False, "on": "client", "as": 2, "why": "timeout"}
        self.run.return_value = (0, json.dumps(failed), "")
        reply = self.play(self.args)
        for key in ("ok", "failed_step", "stopped", "replication"):
            self.assertEqual(reply[key], failed[key])
        for key in ("error", "errors", "not_covered", "not_stopped", "errors_more", "errors_unsampled"):
            self.assertNotIn(key, reply)
        self.assert_pages(reply, failed)
        self.run.assert_called_once()

    def test_partial_failure_preserves_shutdown_and_interrupted_deliveries_without_free_text(self):
        self.two_projects()
        traffic = {"delivered": 0, "pending": 0, "undelivered": 2, "changes_undelivered": 1}
        omitted = [{"world": "server", "groups": 0, "count": 3, "groups_is_lower_bound": True},
                   {"world": "client 2", "groups": 2, "count": 19}]
        failed = {
            "ok": False, "error": "private message", "summary": "private details", "stopped": "private fault",
            "steps_skipped": 3, "log_incomplete": True, "not_stopped": ["server", "client 2"],
            "replication": traffic,
            "errors": [{"world": "client 1", "count": 2, "message": f"private {i}", "script": "private"}
                       for i in range(12)],
            "errors_more": 6,
            "errors_unsampled": omitted,
        }
        self.run.return_value = (0, json.dumps(failed), "")
        self.assertEqual(self.play(dict(self.args, place="one/demo")), failed)
        self.assertFalse(mcp.PLAYS)
        failed["replication"] = dict(traffic, extra={"private": "x" * 5000})
        failed["errors_unsampled"] = [dict(row, extra={"private": '"\\\n' * 6000}) for row in omitted]
        self.run.return_value = (0, json.dumps(failed), "")
        reply = self.play(dict(self.args, place="one/demo"))
        for key in ("ok", "steps_skipped", "log_incomplete", "not_stopped", "errors_more"):
            self.assertEqual(reply[key], failed[key])
        self.assertEqual(reply["replication"], traffic)
        self.assertEqual(reply["errors"], [{"world": "client 1", "count": 2}] * 12)
        self.assertEqual(reply["errors_unsampled"], omitted)
        self.assertNotIn("private", mcp.compact_json(reply))
        self.assert_pages(reply, failed, place="one/demo")
        self.assertEqual(self.run.call_count, 2)

    def test_unsampled_occurrences_without_global_cut_survive_small_and_paged_success(self):
        result = copy.deepcopy(self.report)
        row = {"world": "client 2", "count": 3, "groups": 0, "groups_is_lower_bound": True}
        result["errors_unsampled"] = [dict(row, extra_metric=1)]
        result["steps"][-1]["errors"] = 3
        self.run.return_value = (0, json.dumps(result), "")
        self.assertEqual(self.play(self.args), result)
        self.assertFalse(mcp.PLAYS)
        result["steps"][-1]["value"] = "x" * mcp.MAX_OUTPUT
        self.run.return_value = (0, json.dumps(result), "")
        reply = self.play(self.args)
        self.assertIs(reply["ok"], True)
        self.assertEqual(reply["errors_unsampled"], [row])
        self.assertNotIn("errors_more", reply)
        self.assert_pages(reply, result)

    def test_excessive_failure_lists_and_invalid_counters_cannot_overflow_or_invent_evidence(self):
        worlds = ["server"] + [f"client {i}" for i in range(1, 9)]
        maximum = 2**64 - 1
        group = {"world": "client 8", "count": maximum}
        omissions = [{"world": name, "groups": maximum, "count": maximum, "groups_is_lower_bound": False}
                     for name in worlds]
        failed = {
            "ok": False, "failed_step": True, "steps_skipped": -1, "log_incomplete": {"private": 1},
            "replication": {"clients": 8, "pending": False, "dropped": -1, "changes_pending": 2**64,
                            "undelivered": maximum, "changes_undelivered": {"private": 1}},
            "not_stopped": worlds * 200, "errors": [dict(group, message="private")] * 1000,
            "errors_more": True, "errors_unsampled": omissions * 100,
        }
        self.run.return_value = (0, json.dumps(failed), "")
        reply = self.play(dict(self.args, replication={"mode": "isolated", "clients": 8}))
        self.assertEqual(reply["not_stopped"], worlds)
        self.assertEqual(reply["errors"], [group] * 12)
        self.assertEqual(reply["errors_unsampled"], omissions)
        self.assertEqual(reply["replication"], {"clients": 8, "undelivered": maximum})
        for key in ("failed_step", "steps_skipped", "log_incomplete", "errors_more"):
            self.assertNotIn(key, reply)
        self.assert_pages(reply, failed)

    def test_partial_failure_cannot_turn_invalid_grouping_into_exact_counts(self):
        valid = {"world": "server", "groups": 1, "count": 2}
        failed = {
            "ok": False, "summary": "x" * mcp.MAX_OUTPUT,
            "not_stopped": ["server", "server", {}, "client 9", "private"],
            "errors_unsampled": [
                valid, dict(valid, count=3), dict(valid, world="client 1", groups=0),
                dict(valid, world="client 2", groups=0, groups_is_lower_bound=1),
                dict(valid, world="client 3", groups=3), dict(valid, world="client 4", count=True),
                dict(valid, world="private"), dict(valid, world=[]), None,
            ],
        }
        self.run.return_value = (0, json.dumps(failed), "")
        reply = self.play(self.args)
        self.assertEqual(reply["not_stopped"], ["server"])
        self.assertEqual(reply["errors_unsampled"], [valid])
        self.assertNotIn("replication", reply)
        self.assert_pages(reply, failed)

    def test_without_replication_still_uses_shared_play(self):
        self.run.return_value = (0, '{"ok":true}', "")
        with self.assertRaisesRegex(mcp.ToolError, "ignored its scripted fields"):
            self.play({"file": self.file.name, "players": 2})
        shared = {"ok": True, "stopped": "steps done"}
        self.run.return_value = (0, json.dumps(shared), "")
        self.assertEqual(self.play({"file": self.file.name, "players": 2}), shared)
        sent = json.loads(self.run.call_args.args[1])
        self.assertEqual(sent["players"], 2)
        self.assertNotIn("replication", sent)
        self.assertNotIn("replication_v1", sent)
