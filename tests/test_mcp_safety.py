import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from studioworkflow import mcp, packages, playtest, studio


def call(game, name, **arguments):
    reply = mcp.handle(game, {"method": "tools/call", "params": {"name": name, "arguments": arguments}})
    text = reply["content"][0]["text"]
    if reply.get("isError"):
        raise mcp.ToolError(text)
    if len(text) > mcp.MAX_OUTPUT or "structuredContent" in reply:
        raise AssertionError("oversized or duplicated response")
    return json.loads(text)


class DispatchSafetyTests(unittest.TestCase):
    def setUp(self):
        self.game = mock.Mock()
        self.game.place.return_value = "lobby"
        self.game.cli.return_value = {}

    def test_only_literal_true_confirms_a_preview(self):
        for name, args, command in (
            ("experience", {"action": "publish", "only": ["Main.luau"]}, "studio-publish"),
            ("experience", {"action": "restart_servers"}, "servers-restart"),
            ("packages", {"action": "publish", "package": "Map"}, "package-publish"),
        ):
            for fields in ({}, {"confirm": False}, {"confirm": True}):
                with self.subTest(command=command, fields=fields):
                    self.game.cli.reset_mock()
                    call(self.game, name, **args, **fields)
                    self.game.cli.assert_called_once()
                    sent = self.game.cli.call_args.args
                    self.assertEqual(sent[0], command)
                    self.assertEqual(sent.count("--confirm"), int(fields.get("confirm") is True))
            for value in ("true", "false", "", 1, 0, None, [], {}):
                with self.subTest(command=command, value=value):
                    self.game.cli.reset_mock()
                    with self.assertRaisesRegex(mcp.ToolError, "confirm must be a boolean"):
                        call(self.game, name, **args, confirm=value)
                    self.game.cli.assert_not_called()

    def test_data_cannot_add_control_flags(self):
        for paths in (["A", "--confirm"], ["--conf"], ["--root=elsewhere"], "--confirm", [1], None):
            with self.assertRaisesRegex(mcp.ToolError, "only"):
                call(self.game, "experience", action="publish", only=paths)
        self.game.cli.assert_not_called()
        call(self.game, "experience", action="publish", **{"from": "--confirm"})
        self.assertIn("--from=--confirm", self.game.cli.call_args.args)
        self.assertNotIn("--confirm", self.game.cli.call_args.args)
        call(self.game, "packages", action="publish", package="--confirm")
        self.assertIn("--package=--confirm", self.game.cli.call_args.args)
        self.assertNotIn("--confirm", self.game.cli.call_args.args)
        call(self.game, "search", query="--observed")
        self.assertEqual(self.game.cli.call_args.args[-2:], ("--", "--observed"))

    def test_invalid_flags_are_rejected_before_routing(self):
        for name, field in (("connect", "take_over"), ("disconnect", "force"), ("play_test", "cancel"),
                            ("apply", "confirm"), ("datastore", "confirm"), ("live_luau", "read_only")):
            with self.assertRaisesRegex(mcp.ToolError, field):
                call(self.game, name, **{field: "false"})
        self.assertEqual(self.game.mock_calls, [])

    def test_studio_refusal_beats_structured_content(self):
        self.game.studio_tools.return_value = [{"name": "read"}]
        self.game.studio.return_value.configure_mock(closed=False, failure=None, process=None)
        response = {"isError": True, "structuredContent": {"ok": True}}
        self.game.studio.return_value.request.return_value = response
        for content in ([], [{"type": "text", "text": "refused"}]):
            with self.subTest(content=content):
                if content:
                    response["content"] = content
                with self.assertRaises(mcp.ToolError) as rejected:
                    call(self.game, "studio_call", tool="read")
                self.assertEqual(str(rejected.exception), "ToolError: Studio refused read: refused" if content else
                                 "ToolError: Studio rejected the request. Inspect the selected Studio and its dialogs.")
        response["isError"] = False
        self.assertEqual(call(self.game, "studio_call", tool="read"), {"ok": True})

    def test_large_read_is_bounded_valid_json(self):
        self.game.cli.return_value = {"matches": ['"\\\n🙂' * mcp.MAX_OUTPUT]}
        answer = call(self.game, "search", query="needle")
        self.assertTrue(answer["truncated"])
        self.assertGreater(answer["total_chars"], mcp.MAX_OUTPUT)
        self.assertIn("limit", answer["note"])


class PlaySafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.catalog = mcp.Catalog(self.root)
        self.projects = {}
        for project in ("one", "two"):
            folder = self.root / project
            folder.mkdir()
            (folder / "p.rbxl").write_bytes(b"fixture")
            self.projects[project] = {"root": str(folder)}
        self.catalog.projects.read = lambda: self.projects
        self.enterContext(mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 1}}}))
        self.game = self.catalog.game("one")
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.workspace_binary = self.enterContext(mock.patch.object(playtest, "workspace_binary",
                                                                   return_value=self.root / "absent"))
        self.addCleanup(mcp.cancel_plays)

    def play(self, project="one", **arguments):
        return call(self.catalog, "play_test", place=f"{project}/main", **arguments)

    def test_bad_poll_cannot_start_a_new_run(self):
        with mock.patch.object(mcp, "play_place") as prepare:
            for fields in ({"run_id": ""}, {"run_id": None}, {"run_id": 0}, {"report_offset": 0}):
                with self.assertRaisesRegex(mcp.ToolError, "run_id"):
                    self.play(**fields)
            prepare.assert_not_called()

    def test_catalog_scopes_last_read_cancel_and_topics_by_resolved_root(self):
        release = threading.Event()

        def run(request, job):
            release.wait(10)
            return {"project": Path(request["file"]).parent.name, "not_covered": ["network: shared"]}

        with mock.patch.object(playtest, "play_test", run):
            try:
                first = self.play(file="p.rbxl", wait=0)["run_id"]
                with self.assertRaisesRegex(mcp.ToolError, "No play test"):
                    self.play("two", run_id="last", wait=0)
                second = self.play("two", file="p.rbxl", wait=0)["run_id"]
                self.assertEqual(self.play(run_id="last", wait=0)["run_id"], first)
                self.assertEqual(call(self.catalog, "play_test", place="one", run_id="last", wait=0)["run_id"], first)
                with mock.patch.object(self.catalog, "targets", return_value=[("one", "unique"), ("two", "main")]):
                    reply = call(self.catalog, "play_test", place="unique", run_id="last", wait=0)
                    self.assertEqual(reply["run_id"], first)
                for cancel in (False, True):
                    with self.assertRaisesRegex(mcp.ToolError, "No play test"):
                        self.play("two", run_id=first, cancel=cancel, wait=0)
                self.assertFalse(mcp.PLAYS[first].cancelled)
                self.assertEqual(self.play("two", run_id="last", wait=0)["run_id"], second)
                self.projects["two"] = self.projects["one"]
                self.assertEqual(self.play("two", run_id="last", wait=0)["run_id"], first)
                self.projects["two"] = {"root": str(self.root / "two")}
            finally:
                release.set()
            for project in ("one", "two"):
                self.assertEqual(self.play(project, run_id="last"),
                                 {"project": project, "not_covered": ["network: shared"]})
        self.assertFalse(mcp.PLAYS)

    def test_limits_before_prepare_and_expiry_of_completed_jobs_only(self):
        release = threading.Event()

        def run(request, job):
            release.wait(10)
            return {"ok": True}

        with mock.patch.object(playtest, "play_test", run), \
                mock.patch.object(mcp, "MAX_PROJECT_PLAYS", 1), mock.patch.object(mcp, "MAX_SESSION_PLAYS", 2):
            try:
                first = self.play(file="p.rbxl", wait=0)["run_id"]
                with mock.patch.object(mcp, "play_place") as prepare:
                    with self.assertRaisesRegex(mcp.ToolError, "Too many"):
                        self.play(source="saved")
                    prepare.assert_not_called()
                second = self.play("two", file="p.rbxl", wait=0)["run_id"]
                with mock.patch.object(mcp, "MAX_PROJECT_PLAYS", 3), mock.patch.object(mcp, "play_place") as prepare:
                    with self.assertRaisesRegex(mcp.ToolError, "Too many"):
                        self.play(source="live")
                    prepare.assert_not_called()
            finally:
                release.set()
            for run_id in (first, second):
                self.assertTrue(mcp.PLAYS[run_id].wait(30))
            mcp.PLAYS[first].ended = time.monotonic() - mcp.PLAY_KEPT_SECONDS - 1
            with self.assertRaisesRegex(mcp.ToolError, "No play test"):
                self.play(run_id="last")
            self.assertTrue(self.play("two", run_id=second)["ok"])

    def test_cancelling_an_inflight_download_keeps_the_job_until_it_stops(self):
        entered, release = threading.Event(), threading.Event()

        def download(*args):
            entered.set()
            release.wait(10)
            return b"<roblox!fixture"

        with mock.patch.object(self.game, "cli", return_value={"latest_version": 5}), \
                mock.patch.object(packages, "read_key", return_value="fixture"), \
                mock.patch.object(studio, "download_place", download), mock.patch.object(playtest, "play_test") as run:
            try:
                run_id = self.play(source="saved", wait=0)["run_id"]
                self.assertTrue(entered.wait(30))
                pending = self.play(run_id=run_id, cancel=True, wait=0)
                self.assertTrue(pending["cancelling"])
                self.assertFalse(pending.get("cancelled"))
                self.assertFalse(mcp.PLAYS[run_id].done.is_set())
                self.assertTrue(self.play(run_id="last", wait=0)["running"])
            finally:
                release.set()
            self.assertTrue(self.play(run_id=run_id)["cancelled"])
            self.assertNotIn(run_id, mcp.PLAYS)
            self.assertEqual(list((self.game.state / "play").iterdir()), [])
            run.assert_not_called()

    def test_abandoned_request_does_not_start_late(self):
        def export(place, op, path):
            Path(path).write_bytes(b"fixture")
            mcp.CALLS.cancel(7)

        with mock.patch.object(self.game, "live", export), mock.patch.object(playtest, "play_test") as run:
            mcp.CALLS.begin(7)
            with self.assertRaisesRegex(mcp.ToolError, "cancelled"):
                self.play()
            self.assertFalse(mcp.CALLS.end())
            self.assertEqual(list((self.game.state / "play").iterdir()), [])
            prepare = mock.Mock()
            job = playtest.Job({}, prepare=prepare, before_start=lambda pending: pending.cancel())
            self.assertTrue(job.wait(30))
            self.assertIsInstance(job.error, playtest.Cancelled)
            prepare.assert_not_called()
            run.assert_not_called()

    def test_abandoned_seed_does_not_read_the_next_entry(self):
        cloud = mock.Mock()

        def read(*args):
            mcp.CALLS.cancel(11)
            return {"value": {}}

        cloud.datastore.side_effect = read
        with mock.patch.object(self.game, "universe", return_value=1), mock.patch.object(self.game, "cloud", return_value=cloud), \
                mock.patch.object(playtest, "resolve_user_id", return_value=1), mock.patch.object(playtest, "play_test") as run:
            mcp.CALLS.begin(11)
            with self.assertRaisesRegex(mcp.ToolError, "cancelled"):
                self.play(file="p.rbxl", user="1", profile="test", seed_from_real=True,
                          seed=[{"store": "fixture", "key": "a"}, {"store": "fixture", "key": "b"}])
            self.assertFalse(mcp.CALLS.end())
            cloud.datastore.assert_called_once_with(1, "get", "fixture", "a", "global")
            run.assert_not_called()

    def test_large_report_can_be_recovered_without_another_run(self):
        result = {"ok": False, "output": ['"\\\n🙂' * mcp.MAX_OUTPUT]}
        with mock.patch.object(playtest, "play_test", return_value=result) as run:
            reply = self.play(file="p.rbxl")
            self.assertTrue(reply["truncated"])
            self.assertIs(reply["ok"], False)
            run_id = reply["run_id"]
            self.assertEqual(reply["next_offset"], 0)
            with self.assertRaisesRegex(mcp.ToolError, "No play test"):
                self.play("two", run_id=run_id, report_offset=0)
            for offset in (-1, True, 1.5, reply["total_chars"]):
                with self.assertRaisesRegex(mcp.ToolError, "report_offset"):
                    self.play(run_id=run_id, report_offset=offset)
            pieces = []
            while reply["next_offset"] is not None:
                offset = reply["next_offset"]
                reply = self.play(run_id=run_id, report_offset=offset)
                self.assertEqual(reply["report_offset"], offset)
                pieces.append(reply["report_json"])
                if reply["next_offset"] is not None:
                    self.assertGreater(reply["next_offset"], offset)
            self.assertEqual(json.loads("".join(pieces)), result)
            run.assert_called_once()
            self.assertNotIn(run_id, mcp.PLAYS)

    def test_strict_apis_keeps_plain_and_scripted_modes(self):
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.object(playtest, "studio_folder", return_value=None), \
                mock.patch.object(playtest.Job, "run") as run:
            for fields in ({}, {"strict_apis": False}):
                run.return_value = (0, '{"ok":true}', "")
                self.assertTrue(self.play(file="p.rbxl", **fields)["ok"])
                self.assertNotIn("strict_apis", json.loads(run.call_args.args[1]))
            for fields in ({}, {"steps": []}, {"steps": [{"capture": True}]}):
                reply = {"ok": True, "api_diagnostics": {"status": "pass", "coverage": "partial", "complete": True,
                                                        "failures": 0, "uncertain": 0, "invalid_rows": 0, "fired_names": 0}}
                if "steps" in fields:
                    reply["stopped"] = "steps done" if fields["steps"] else "ran its 10 s"
                else:
                    reply["played_seconds"] = 10
                if fields.get("steps"):
                    reply["visual"] = {"mode": "play", "frames": 1}
                    reply["steps"] = [{"i": 1, "capture": True, "frames": 1, "ok": True}]
                run.return_value = (0, json.dumps(reply), "")
                answer = self.play(file="p.rbxl", strict_apis=True, **fields)
                self.assertIs(answer["ok"], True)
                self.assertEqual(answer["api_diagnostics"], reply["api_diagnostics"])
                sent = json.loads(run.call_args.args[1])
                self.assertIs(sent["strict_apis"], True)
                self.assertEqual(bool(set(playtest.SCRIPTED) & sent.keys()), "steps" in fields)
                if fields.get("steps"):
                    self.assertEqual(answer["steps"], reply["steps"])
                    del reply["steps"]
                    run.return_value = (0, json.dumps(reply), "")
                    missing = self.play(file="p.rbxl", strict_apis=True, **fields)
                    self.assertIs(missing["ok"], False)
                    self.assertEqual(missing["api_diagnostics"]["status"], "inconclusive")
            run.return_value = (0, '{"ok":true,"runs":[{"api_diagnostics":{}}]}', "")
            with self.assertRaisesRegex(mcp.ToolError, "older.*api_diagnostics"):
                self.play(file="p.rbxl", device=["phone", "pc"], strict_apis=True)
        with mock.patch.object(mcp, "play_place") as prepare:
            for value in (None, 1, "false"):
                with self.assertRaisesRegex(mcp.ToolError, "strict_apis"):
                    self.play(strict_apis=value)
                with self.assertRaisesRegex(ValueError, "strict_apis"):
                    playtest.play_test({"file": "p.rbxl", "strict_apis": value})
            prepare.assert_not_called()

    def test_catalog_offers_isolated_replication_separately_from_strict_apis(self):
        tools = mcp.handle(self.catalog, {"method": "tools/list"})["tools"]
        play = next(tool for tool in tools if tool["name"] == "play_test")
        schema = play["inputSchema"]
        self.assertIn("replication", schema["properties"])
        self.assertIn("replication", play["description"].lower())
        self.assertIn("strict_apis", schema["properties"])
        self.assertEqual(schema["if"]["required"], ["replication"])
        self.assertIn("place", schema["then"]["properties"])
        self.assertNotIn("strict_apis", schema["then"]["properties"])
        self.assertFalse(schema["then"]["additionalProperties"])

    def test_invalid_replication_is_refused_before_routing_preparing_or_polling(self):
        spec = {"mode": "isolated", "clients": 2, "latency_frames": 1}
        launch = {"replication": spec, "file": "p.rbxl", "steps": [{"wait": 0}]}
        with mock.patch.object(self.catalog, "route") as route, \
                mock.patch.object(self.catalog, "isolated_workspace") as isolated, \
                mock.patch.object(mcp, "project_plays") as jobs, \
                mock.patch.object(mcp, "play_place") as prepare, mock.patch.object(playtest, "Job") as job:
            for fields in (
                {"replication": spec}, {"replication": spec, "file": "p.rbxl", "wait": 5},
                {"replication": spec, "source": "saved", "profile": "s", "seed_from_real": True},
                {"replication": spec, "run_id": "last", "cancel": True},
                {"replication": None, "source": "live"}, {"replication": False}, {"replication": {}},
                dict(launch, source="saved", profile="s", seed_from_real=True),
                dict(launch, run_id="last", cancel=True), dict(launch, strict_apis=True),
            ):
                with self.subTest(fields=fields):
                    with self.assertRaisesRegex(mcp.ToolError, "exactly file, replication and steps"):
                        self.play(**fields)
                    with self.assertRaisesRegex(mcp.ToolError, "exactly file, replication and steps"):
                        mcp.tool_play_test(self.game, fields)
            route.assert_not_called()
            isolated.assert_not_called()
            jobs.assert_not_called()
            prepare.assert_not_called()
            job.assert_not_called()
            self.workspace_binary.assert_not_called()

    def test_replication_cannot_fall_back_to_a_shared_play_in_python(self):
        prepare = mock.Mock()
        invalid_mode = "replication requires mode=isolated"
        with mock.patch.object(playtest, "play_binary") as binary, mock.patch.object(playtest, "studio_folder") as folder, \
                mock.patch.object(playtest, "_replication_file") as inspect, \
                mock.patch.object(playtest, "_invoke") as invoke, mock.patch.object(threading, "Thread") as thread:
            for spec, reason in (({"mode": "isolated"}, r"replication\.clients must be an integer"),
                                 (None, invalid_mode), (False, invalid_mode), ({}, invalid_mode)):
                request = {"file": "p.rbxl", "replication": spec}
                with self.subTest(spec=spec):
                    with self.assertRaisesRegex(ValueError, "exactly file, replication and steps"):
                        playtest.play_test(request)
                    with self.assertRaisesRegex(ValueError, "cannot prepare a remote source"):
                        playtest.Job(request, prepare=prepare)
                    with self.assertRaisesRegex(ValueError, reason):
                        playtest.play_test(dict(request, steps=[{"wait": 0}]))
            inspect.assert_not_called()
            thread.assert_not_called()
            prepare.assert_not_called()
            binary.assert_not_called()
            folder.assert_not_called()
            invoke.assert_not_called()
