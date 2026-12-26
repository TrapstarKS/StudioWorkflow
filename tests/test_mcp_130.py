"""1.3.0 MCP surface: asset preparation, compact reports with hints, the Studio state reader, an offline sync and
a busy index. Disposable folders and mocked hosts only."""

import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import deque
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import __main__ as cli, bridge, mcp, packages, playtest, studio, tool_texts

from test_mcp_concurrency import PlayCase, until


STUDIO = {"asset_auth": "studio"}
ACCESS = {"scope": "saved_static", "total": 3, "authorized": 3, "failed": 0, "complete": True, "cache_hits": 1,
          "downloaded": 2, "bytes": 4096, "reasons": {}, "truncated": False}


def call(game, name, **arguments):
    return mcp.handle(game, {"method": "tools/call", "params": {"name": name, "arguments": arguments}})


class Seeder:
    """Stands in for the host's preparation. It records what it was given and can hold a call open."""

    def __init__(self):
        self.requests = []
        self.gate = threading.Event()
        self.gate.set()
        self.failure = None
        self.report = {"ok": True, "seed_assets": True, "asset_auth": "studio", "asset_access": deepcopy(ACCESS)}

    def __call__(self, request, job=None):
        self.requests.append(dict(request))
        while not self.gate.wait(0.01):
            if job is not None and job.cancelled:
                raise playtest.Cancelled("play_test was cancelled")
        if self.failure is not None:
            raise self.failure
        return deepcopy(self.report)


class SeedCase(PlayCase):
    def setUp(self):
        for table in (mcp.SAVED_DOWNLOADS, mcp.SAVED_OURS, mcp.SAVED_HELD):
            self.enterContext(mock.patch.dict(table, clear=True))
        super().setUp()
        self.seeder = Seeder()
        self.enterContext(mock.patch.object(playtest, "seed_assets", self.seeder))

    def seed(self, **arguments):
        return mcp.tool_seed_assets(self.game, arguments)

    def nothing_started(self):
        self.assertFalse(self.seeder.requests)
        self.assertFalse(self.stage.requests)
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(mcp.PLAY_STARTING)
        self.assertFalse(mcp.SAVED_HELD)


class AssetAliasTests(PlayCase):
    def test_asset_account_is_another_name_for_asset_auth(self):
        options, visual = mcp.play_arguments({"file": "p.rbxl", "asset_account": "studio"})
        self.assertEqual((options["asset_auth"], visual), ("studio", False))
        self.assertNotIn("asset_account", options)
        self.stage.release(1, 2)
        for seconds, fields in ((1, {"asset_account": "studio"}), (2, {"asset_account": "studio", **STUDIO})):
            self.assertTrue(self.play(file="p.rbxl", seconds=seconds, wait=10, **fields)["ok"])
        for sent in self.stage.requests:
            self.assertEqual(sent["asset_auth"], "studio")
            self.assertNotIn("asset_account", sent)

    def test_a_conflicting_or_unknown_account_is_refused_before_any_access(self):
        game = mock.Mock(root=self.root, state=self.root / ".studio-workflow")
        with mock.patch.object(mcp, "play_place") as place, mock.patch.object(mcp, "start_play") as start:
            for fields in ({"asset_account": "guest"}, {"asset_account": True}, {"asset_account": None},
                           {"asset_account": "studio", "asset_auth": "guest"},
                           {"asset_account": "studio", "asset_auth": None}):
                with self.subTest(fields=fields), self.assertRaisesRegex(mcp.ToolError, "asset_account must be"):
                    mcp.tool_play_test(game, {"file": "p.rbxl", **fields})
            with self.assertRaisesRegex(mcp.ToolError, "without seeds or game HTTP"):
                mcp.tool_play_test(game, {"file": "p.rbxl", "asset_account": "studio", "allow_http": True})
            with self.assertRaisesRegex(mcp.ToolError, "only available when starting"):
                mcp.tool_play_test(game, {"run_id": "run-unknown", "asset_account": "studio"})
            place.assert_not_called()
            start.assert_not_called()
        self.assertEqual(game.mock_calls, [])
        self.assertFalse(self.stage.requests)

    def test_both_tools_describe_one_option_under_two_names(self):
        tools = {tool["name"]: tool for tool in mcp.describe()}
        for name in ("play_test", "seed_assets"):
            fields = tools[name]["inputSchema"]["properties"]
            for option in ("asset_auth", "asset_account"):
                self.assertEqual(fields[option]["enum"], ["studio"])
                self.assertNotIn("default", fields[option])
            self.assertNotIn("required", tools[name]["inputSchema"])
        steps = tool_texts.TEXTS["play_test"]
        for said in ("video.path", "video.error", "report.json", "report_offset pages the whole JSON", "A list of paths"):
            self.assertIn(said, steps)


class SeedAssetsTests(SeedCase):
    def test_a_project_file_is_prepared_without_a_play(self):
        for option in ("asset_auth", "asset_account"):
            with self.subTest(option=option):
                self.assertEqual(self.seed(file="p.rbxl", wait=10, **{option: "studio"}), self.seeder.report)
        self.assertEqual(self.seeder.requests, [{"file": str(self.root / "p.rbxl"), "asset_auth": "studio"}] * 2)
        self.assertFalse(self.stage.requests)
        self.assertFalse(mcp.PLAYS)

    def test_nothing_is_read_without_the_explicit_option_and_one_project_source(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "other.rbxl"
        outside.write_bytes(b"fixture")
        refused = (
            ({"file": "p.rbxl"}, "explicit asset_auth"),
            ({"file": "p.rbxl", "asset_auth": "guest"}, "explicit asset_auth"),
            ({"file": "p.rbxl", "asset_auth": True}, "explicit asset_auth"),
            ({"file": "p.rbxl", "asset_auth": None}, "explicit asset_auth"),
            ({"file": "p.rbxl", "asset_account": "guest"}, "asset_account must be"),
            ({"file": "p.rbxl", "asset_account": "studio", "asset_auth": "guest"}, "asset_account must be"),
            ({**STUDIO}, "one source"),
            ({**STUDIO, "file": "p.rbxl", "source": "saved"}, "one source"),
            ({**STUDIO, "source": "live"}, "one source"),
            ({**STUDIO, "source": "last"}, "one source"),
            ({**STUDIO, "file": ""}, "inside this workspace"),
            ({**STUDIO, "file": 7}, "inside this workspace"),
            ({**STUDIO, "file": "missing.rbxl"}, "no place file"),
            ({**STUDIO, "file": str(outside)}, "inside this workspace"),
            ({**STUDIO, "file": os.path.relpath(outside, self.root)}, "inside this workspace"),
            ({**STUDIO, "file": "p.rbxl", "cancel": True}, "cancel needs run_id"),
            ({**STUDIO, "file": "p.rbxl", "cancel": "yes"}, "must be a boolean"),
            ({**STUDIO, "file": "p.rbxl", "wait": mcp.MAX_PLAY_WAIT_SECONDS + 1}, "wait must be between"),
        )
        for arguments, why in refused:
            with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, why):
                self.seed(**arguments)
        self.nothing_started()

    def test_it_takes_no_player_step_script_or_asset_id(self):
        for field, value in (("user", "-2"), ("players", 2), ("steps", [{"wait": 1}]), ("local_scripts", True),
                             ("probe", "return 1"), ("seconds", 3), ("allow_http", True), ("seed", []),
                             ("seed_from_real", True), ("profile", "main"), ("assets", [1]), ("asset_ids", [1]),
                             ("binary", "x"), ("_binary", "x"), ("report", "full"), ("mode", "play")):
            with self.subTest(field=field), self.assertRaisesRegex(mcp.ToolError, "Unsupported seed_assets field"):
                self.seed(file="p.rbxl", **STUDIO, **{field: value})
        self.nothing_started()

    def test_a_link_that_leaves_the_workspace_is_refused(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "other.rbxl"
        outside.write_bytes(b"fixture")
        try:
            (self.root / "linked.rbxl").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("links cannot be created here")
        with self.assertRaisesRegex(mcp.ToolError, "inside this workspace"):
            self.seed(file="linked.rbxl", **STUDIO)
        self.nothing_started()

    def test_the_saved_version_is_prepared_as_the_copy_a_capture_plays(self):
        saved = self.game.state / "captures" / "saved" / "demo-saved-v7.rbxl"
        origin = {"from": "saved", "version": 7}
        seen = []

        def place(game, options, *, captures=None, hold=None):
            self.assertEqual(options, {"source": "saved", "place": "demo"})
            self.assertEqual(captures.saved, saved.parent)
            mcp.hold_saved(saved, hold)

            def prepare(job):
                seen.append((dict(job.request), dict(mcp.SAVED_HELD)))
                job.request["file"] = str(saved.with_suffix(".rbxlx"))

            return saved, "demo", origin, None, prepare

        with mock.patch.object(mcp, "play_place", side_effect=place):
            report = self.seed(source="saved", place="demo", asset_account="studio", wait=10)
        self.assertEqual(report, {**self.seeder.report, "place_source": origin})
        self.assertEqual(seen, [({"file": str(saved), "asset_auth": "studio"}, {str(saved): 1})])
        self.assertEqual(self.seeder.requests, [{"file": str(saved.with_suffix(".rbxlx")), "asset_auth": "studio"}])
        self.assertFalse(self.stage.requests)
        self.assertFalse(mcp.SAVED_HELD)

    def test_a_saved_copy_is_released_when_the_preparation_cannot_start(self):
        saved = self.game.state / "captures" / "saved" / "demo-saved-v7.rbxl"

        def place(game, options, *, captures=None, hold=None):
            mcp.hold_saved(saved, hold)
            return saved, "demo", None, None, None

        with mock.patch.object(mcp, "play_place", side_effect=place), \
                mock.patch.object(mcp, "start_play", side_effect=ValueError("seed_assets requires a local file")):
            with self.assertRaisesRegex(mcp.ToolError, "requires a local file"):
                self.seed(source="saved", place="demo", **STUDIO)
        self.nothing_started()

    def test_a_long_preparation_answers_a_run_id_that_seed_assets_reads(self):
        self.seeder.gate.clear()
        started = self.seed(file="p.rbxl", wait=0, **STUDIO)
        self.assertTrue(started["running"])
        self.assertIn("Call seed_assets again", started["note"])
        run_id = started["run_id"]
        self.assertTrue(self.seed(run_id=run_id, wait=0)["running"])
        for extra in ({"file": "p.rbxl"}, STUDIO, {"source": "saved"}):
            with self.subTest(extra=extra), self.assertRaisesRegex(mcp.ToolError, "only available when starting"):
                self.seed(run_id=run_id, **extra)
        self.seeder.gate.set()
        self.assertEqual(self.seed(run_id=run_id, wait=10), self.seeder.report)
        with self.assertRaisesRegex(mcp.ToolError, "No play test"):
            self.seed(run_id=run_id)
        self.assertEqual(len(self.seeder.requests), 1)

    def test_seed_assets_neither_reads_nor_cancels_a_play(self):
        play = self.launch(1)
        for arguments in ({}, {"cancel": True}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, "No play test"):
                self.seed(run_id=play, **arguments)
        self.stage.release(1)
        self.assertEqual(self.play(run_id=play, wait=10), {"ok": True, "label": 1})

    def test_a_preparation_can_be_cancelled(self):
        self.seeder.gate.clear()
        run_id = self.seed(file="p.rbxl", wait=0, **STUDIO)["run_id"]
        until(lambda: self.seeder.requests)
        reply = self.seed(run_id=run_id, cancel=True)
        self.assertEqual((reply["cancelled"], reply["run_id"]), (True, run_id))
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(self.stage.requests)

    def test_preparations_take_a_place_among_the_running_plays(self):
        self.seeder.gate.clear()
        runs = [self.seed(file="p.rbxl", wait=0, **STUDIO)["run_id"] for _ in range(mcp.MAX_PROJECT_PLAYS)]
        with self.assertRaisesRegex(mcp.ToolError, "Too many pending play tests"):
            self.seed(file="p.rbxl", wait=0, **STUDIO)
        with self.assertRaisesRegex(mcp.ToolError, "Too many pending play tests"):
            self.play(file="p.rbxl", seconds=1, wait=0)
        self.seeder.gate.set()
        for run_id in runs:
            self.assertTrue(self.seed(run_id=run_id, wait=10)["ok"])
        self.assertFalse(self.stage.requests)

    def test_a_waiting_preparation_does_not_hold_up_other_requests(self):
        self.seeder.gate.clear()
        client = self.client()
        waiting = client.request("tools/call", name="seed_assets", arguments={"file": "p.rbxl", "wait": 30, **STUDIO})
        until(lambda: self.seeder.requests)
        self.assertEqual(client.reply(client.request("ping"))["result"], {})
        self.assertNotIn(waiting, client.replies)
        self.seeder.gate.set()
        self.assertEqual(client.answer(waiting), self.seeder.report)

    def test_refused_assets_come_with_bounded_samples_and_what_to_do(self):
        samples = [{"id": 100 + i, "kind": "texture", "stage": "permission"} for i in range(8)]
        access = {**ACCESS, "total": 20, "authorized": 6, "failed": 14, "complete": False, "truncated": True,
                  "reasons": {"http_403": {"count": 12, "samples": samples, "truncated": True},
                              "http_401": {"count": 2, "samples": samples[:2], "truncated": False}}}
        self.seeder.report = {"ok": False, "seed_assets": True, "asset_auth": "studio", "asset_access": access,
                              "asset_note": "WARNING: 14 of 20 saved assets unavailable."}
        report = self.seed(file="p.rbxl", wait=10, **STUDIO)
        self.assertIs(report["ok"], False)
        self.assertEqual(report["asset_access"], access)
        self.assertEqual(report["asset_note"], self.seeder.report["asset_note"])
        forbidden, expired = report["hints"]
        for said in ("403 for 12 saved assets", "up to 8", "owner must grant"):
            self.assertIn(said, forbidden)
        for said in ("401 for 2 saved assets", "Sign in to Studio again", "Do not switch accounts"):
            self.assertIn(said, expired)

    def test_a_failed_preparation_is_an_error_and_never_becomes_a_play(self):
        self.seeder.failure = RuntimeError("play_test did not confirm seed_assets without Play. Update the binary.")
        with self.assertRaisesRegex(mcp.ToolError, "did not confirm seed_assets"):
            self.seed(file="p.rbxl", wait=10, **STUDIO)
        self.assertEqual(len(self.seeder.requests), 1)
        self.assertFalse(self.stage.requests)
        self.assertFalse(mcp.PLAYS)

    def test_the_call_waits_beside_the_request_loop_like_a_play(self):
        for name, beside in (("seed_assets", True), ("play_test", True), ("status", False)):
            message = {"method": "tools/call", "params": {"name": name, "arguments": {}}}
            self.assertIs(mcp.waits_for_play(message), beside)


class HintTests(unittest.TestCase):
    def test_server_invoke_hint_is_specific_to_a_timeout_in_the_matching_step(self):
        steps = [{"run": "return f:Invoke()"}, {"run": "return f:InvokeServer()"},
                 {"run": "return f:Invoke()", "on": "client"}, {"run": "return f : Invoke ()", "on": "server"}]
        invokes = mcp._server_invokes(steps, "server")
        self.assertEqual(invokes, (1, 4))
        self.assertEqual(mcp._server_invokes(steps, "client"), (4,))
        for i, why, expected in ((1, "it was still running after 5 s", True), (1, "unknown global", False),
                                 (2, "it was still running after 5 s", False)):
            report = {"failed_step": i, "steps": [{"i": i, "ok": False, "why": why}]}
            mcp.play_hints(report, invoke_steps=invokes)
            self.assertEqual("OnInvoke" in str(report.get("hints")), expected)

    def hints(self, report, preload=()):
        mcp.play_hints(report, preload)
        return report.get("hints", [])

    def test_reading_script_source_in_play_is_explained_once(self):
        denied = "The current thread cannot read 'Source' (lacking capability PluginOrOpenCloud)"
        for report in ({"probe": {"error": denied}}, {"errors": [{"message": denied, "count": 1}]}, {"errors": [denied]},
                       {"steps": [{"ok": False, "why": denied}]}):
            with self.subTest(report=report):
                self.assertEqual(self.hints(report), [mcp.SCRIPT_SOURCE_HINT])
        self.assertEqual(self.hints({"probe": {"error": denied}, "probe_note": "Script.Source requires it."}), [])
        self.assertEqual(self.hints({"steps": [{"ok": True, "value": denied}], "output": [denied]}), [])
        for way in ("read_script", "rbxl_query"):
            self.assertIn(way, mcp.SCRIPT_SOURCE_HINT)

    def test_a_preload_step_that_fails_is_explained(self):
        timed_out = {"ok": False, "why": "timed out after 5 s"}
        self.assertEqual(self.hints({"failed_step": 2, "steps": [{"ok": True}, timed_out]}, (2,)), [mcp.PRELOAD_HINT])
        named = {"ok": False, "why": "ContentProvider:PreloadAsync did not return"}
        self.assertEqual(self.hints({"steps": [named]}), [mcp.PRELOAD_HINT])
        self.assertEqual(self.hints({"failed_step": 1, "steps": [timed_out, {"ok": True}]}, (2,)), [])
        self.assertEqual(self.hints({"steps": [{"ok": True, "value": "PreloadAsync"}]}, (1,)), [])
        self.assertEqual(self.hints({"errors": ["PreloadAsync failed in the game's own loader"]}), [])
        for said in ("timeout", "optional", "assets_failed"):
            self.assertIn(said, mcp.PRELOAD_HINT)

    def test_assets_refused_without_an_account_point_to_the_studio_option(self):
        refused = {"assets_failed": 693, "assets_failed_why": {"HTTP 403": 604, "HTTP 401": 89, "HTTP 4031": 5}}
        self.assertEqual(mcp.refused_assets(refused), {"401": 89, "403": 604})
        for report in (refused, {"render_incomplete": True}, {"assets_failed": 3, "visual": {"frames": 1}}):
            with self.subTest(report=report):
                self.assertEqual(self.hints(report), [mcp.ASSET_GUEST_HINT])
        for report in ({"assets_failed": 3}, {"assets_failed": 0, "visual": {"frames": 1}}, {"render_incomplete": False},
                       {"assets_failed": 3, "assets_failed_why": {"HTTP 404": 3}}):
            with self.subTest(report=report):
                self.assertEqual(self.hints(report), [])
        for said in ('asset_auth="studio"', "seed_assets", "the player stays a guest"):
            self.assertIn(said, mcp.ASSET_GUEST_HINT)

    def test_an_incomplete_picture_is_not_reported_as_a_failed_step(self):
        report = {"ok": False, "steps_ok": True, "render_incomplete": True, "asset_auth": "studio"}
        self.assertEqual(self.hints(dict(report)), [mcp.PICTURE_ONLY_HINT])
        self.assertEqual(self.hints(dict(report, steps_ok=False)), [])
        self.assertEqual(self.hints({"ok": True, "steps_ok": True, "asset_auth": "studio"}), [])
        for told in (mcp.play_preview(dict(report)), playtest.verdict(dict(report))):
            self.assertIs(told["steps_ok"], True)
            self.assertIs(told["render_incomplete"], True)

    def test_an_authorized_run_reads_its_own_access_report(self):
        reasons = {"http_403": {"count": 5, "samples": [], "truncated": False}}
        report = {"asset_auth": "studio", "asset_access": {"reasons": reasons}, "render_incomplete": True,
                  "assets_failed_why": {"HTTP 401": 9}}
        forbidden, = self.hints(report)
        self.assertIn("403 for 5 saved assets", forbidden)
        complete = {"asset_auth": "studio", "asset_access": {"reasons": {}}, "assets_failed_why": {"HTTP 403": 2}}
        self.assertEqual(self.hints(complete), [])


class PlayHintTests(PlayCase):
    def test_the_report_names_the_preload_step_that_ran_into_its_timeout(self):
        steps = [{"wait": 1}, {"run": "game:GetService('ContentProvider'):PreloadAsync({workspace})", "timeout": 5}]
        self.stage.results[1] = {"ok": False, "failed_step": 2, "stopped": "step 2 failed",
                                 "steps": [{"ok": True}, {"ok": False, "why": "timed out after 5 s"}]}
        self.stage.results[2] = {"ok": False, "failed_step": 1, "stopped": "step 1 failed",
                                 "steps": [{"ok": False, "why": "no button"}]}
        self.stage.release(1, 2)
        self.assertEqual(self.play(file="p.rbxl", seconds=1, steps=steps, wait=10)["hints"], [mcp.PRELOAD_HINT])
        self.assertNotIn("hints", self.play(file="p.rbxl", seconds=2, steps=steps, wait=10))


class LargeReportTests(PlayCase):
    def report(self, frames=90):
        folder = self.game.state / "captures" / "run-0a1b2c3d"
        shots = [{"run": folder.name, "frame": frame, "game_time": round(frame * 0.13, 2),
                  "path": str(folder / f"frame-{frame:03d}.png"), "width": 1280, "height": 720,
                  "missing": {"meshes": [], "textures": []}} for frame in range(1, frames + 1)]
        return {"ok": True, "summary": "1 step passed", "stopped": "steps done", "steps": [{"ok": True}],
                "visual": {"frames": frames, "captures": shots},
                "video": {"ok": True, "path": str(folder / "video.mp4"), "frames": frames, "fps": 60},
                "log": str(folder / "report.json"),
                "output": [f"line {line} " + "x" * 700 for line in range(120)]}

    def start(self, report, seconds=1):
        self.stage.results[seconds] = report
        self.stage.release(seconds)
        return self.play(file="p.rbxl", seconds=seconds, wait=10, report="full")

    def test_ninety_captures_answer_compactly_and_page_the_whole_report(self):
        report = self.report()
        first = self.start(report)
        self.assertIs(first["truncated"], True)
        self.assertEqual((first["ok"], first["summary"], first["stopped"]), (True, "1 step passed", "steps done"))
        self.assertEqual((first["log"], first["video"]), (report["log"], report["video"]))
        shots = report["visual"]["captures"]
        self.assertEqual(first["visual"], {"frames": 90, "capture_count": 90,
                                           "first_and_last": [shots[0]["path"], shots[-1]["path"]]})
        text = mcp.render(first)
        self.assertLess(len(text), 4000)
        self.assertEqual(json.loads(text), first)
        pages, offset = [], first["next_offset"]
        while offset is not None:
            page = self.play(run_id=first["run_id"], report_offset=offset)
            text = mcp.render(page)
            self.assertLessEqual(len(text), mcp.MAX_OUTPUT)
            self.assertEqual(json.loads(text), page)
            pages.append(page["report_json"])
            offset = page["next_offset"]
        self.assertGreater(len(pages), 1)
        self.assertEqual(json.loads("".join(pages)), report)
        with self.assertRaisesRegex(mcp.ToolError, "No play test"):
            self.play(run_id=first["run_id"])

    def test_the_preview_leaves_a_long_value_out_instead_of_cutting_it(self):
        report = self.report()
        report["summary"] = "s" * (mcp.PREVIEW_VALUE + 1)
        report["asset_note"] = "WARNING: 3 asset load failures."
        report["assets_failed"] = 3
        first = self.start(report)
        self.assertNotIn("summary", first)
        self.assertEqual((first["asset_note"], first["assets_failed"]), (report["asset_note"], 3))
        self.assertEqual(first["hints"], [mcp.ASSET_GUEST_HINT, mcp.VIDEO_ASSETS_HINT])
        for value in first.values():
            self.assertLessEqual(len(mcp.compact_json(value)), max(mcp.PREVIEW_VALUE, 2000))

    def test_a_host_shortened_capture_report_is_answered_whole(self):
        full = self.report()
        shots = full["visual"]["captures"]
        short = {key: full[key] for key in ("ok", "summary", "stopped", "steps", "video", "log")}
        short["visual"] = {"frames": 90, "captures": [shots[0], shots[-1]], "captures_omitted": 88, "missing": {},
                           "directory": str(Path(full["log"]).parent), "png_pattern": "frame-%03d.png"}
        self.assertEqual(self.start(deepcopy(short)), short)
        self.assertFalse(mcp.PLAYS)
        self.assertEqual(mcp.play_preview(short)["visual"]["capture_count"], 90)

    def test_the_preview_says_why_a_worker_ended_and_which_assets_had_no_id(self):
        told = {"worker_retired": "memory 1600 MB", "assets_failed_no_id_omitted": 2,
                "assets_failed_no_id": [{"kind": "image", "asked": "rbxasset://a.png", "where": "Hud.Icon", "reason": "missing"}]}
        self.assertEqual(mcp.play_preview({"ok": False, **told}), mcp.play_preview({"ok": False}) | told)


EDIT = "- Current Studio Mode: Edit\n- Available DataModels: Edit"
MARKER = "game.ServerStorage.PrivateName"
ROW = {"id": "studio-1", "name": "Test Place", "mode": "Edit", "placeId": 7, "universeId": 70, "persistedToCloud": True}
STATE = {"mode": "Edit", "availableDataModels": ["Edit"]}


def studio_tool(name, **properties):
    required = []
    if name != "list_roblox_studios":
        properties["studio_id"] = {"type": "string"}
        required = ["studio_id"]
    return {"name": name, "inputSchema": {"type": "object", "properties": properties, "required": required}}


class StudioStateTests(unittest.TestCase):
    """Only StudioMCP's transport is replaced, as in test_studio_bridge_130_call."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 7}}}):
            self.game = mcp.Game(self.root)
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch("studioworkflow.studio.studio_mcp_command", side_effect=AssertionError))
        self.proxy = studio.StudioMCP.__new__(studio.StudioMCP)
        self.proxy.process, self.proxy.failure, self.proxy.closed = None, None, False
        self.proxy.request = self.request
        self.proxy.close = mock.Mock()
        self.game._studio = self.proxy
        self.addCleanup(self.game.close)
        self.state = {"content": [{"type": "text", "text": EDIT}]}
        self.probes, self.sent = [], []

    def request(self, method, params):
        if method == "tools/list":
            return {"tools": [studio_tool("list_roblox_studios"), studio_tool("get_studio_state"),
                              studio_tool("execute_luau", code={"type": "string"}, datamodel_type={"type": "string"}),
                              studio_tool("save_place"), studio_tool("close_place")]}
        self.assertEqual(method, "tools/call")
        name, arguments = params["name"], params["arguments"]
        if name == "list_roblox_studios":
            return {"content": [{"type": "text", "text": json.dumps({"studios": [dict(ROW)]})}]}
        if name == "get_studio_state":
            self.probes.append(arguments)
            return self.state
        self.sent.append((name, arguments))
        return {"structuredContent": {"ok": True}}

    def read(self):
        return call(self.game, "studio_call", tool="get_studio_state", arguments={})

    def test_a_direct_read_takes_labelled_text_and_json_alike(self):
        replies = ({"content": [{"type": "text", "text": EDIT}]},
                   {"content": [{"type": "text", "text": json.dumps(STATE)}]},
                   {"content": [], "structuredContent": dict(STATE)})
        for reply in replies:
            with self.subTest(reply=reply):
                self.state = reply
                response = self.read()
                self.assertNotIn("isError", response)
                self.assertEqual(json.loads(response["content"][0]["text"]), STATE)
        self.assertEqual(self.probes, [{"studio_id": "studio-1"}] * len(replies))
        self.assertEqual(self.sent, [])

    def test_an_ambiguous_state_is_display_only_and_every_guard_reprobes(self):
        states = ("", "Studio is busy " + MARKER, "- Current Studio Mode: Edit", EDIT + "\n- Current Studio Mode: Play",
                  "- Current Studio Mode: Edit\n- Available DataModels: Plugin", MARKER + ": Edit",
                  "- Current Studio Mode: Play (Client)\n- Available DataModels: Client",
                  EDIT + "\n" + MARKER * 300)
        stderr = self.enterContext(mock.patch("sys.stderr", new_callable=io.StringIO))
        for i, state in enumerate(states):
            with self.subTest(case=i):
                self.state = {"content": [{"type": "text", "text": state}]}
                before = len(self.probes)
                response = self.read()
                self.assertNotIn("isError", response)
                diagnostic = json.loads(response["content"][0]["text"])
                self.assertTrue(diagnostic["state_unparsed"])
                self.assertLessEqual(len(diagnostic["state_raw"]), 4096)
                self.assertNotIn(MARKER, json.dumps(response))
                self.assertEqual(len(self.probes), before + 1)
                for tool in ("execute_luau", "save_place", "close_place"):
                    args = {"code": "mock", "datamodel_type": "Edit"} if tool == "execute_luau" else {}
                    before = len(self.probes)
                    blocked = call(self.game, "studio_call", tool=tool, arguments=args, confirm=True)
                    self.assertIs(blocked.get("isError"), True)
                    message = blocked["content"][0]["text"]
                    self.assertTrue(message.startswith("ToolError: Cannot read get_studio_state"), message)
                    self.assertIn("was not verified", message)
                    self.assertNotIn(MARKER, json.dumps(blocked))
                    self.assertEqual(len(self.probes), before + 1)
        self.assertNotIn(MARKER, stderr.getvalue())
        self.assertEqual(self.sent, [])

    def test_a_state_of_another_place_is_refused(self):
        for reply in ({"content": [{"type": "text", "text": EDIT + "\n- Place ID: 8"}]},
                      {"content": [{"type": "text", "text": "- Mode: Play (Client)\n- Place ID: 8"}]},
                      {"structuredContent": {"placeId": 8, "state": MARKER}}):
            with self.subTest(reply=reply):
                self.state = reply
                response = self.read()
                self.assertIs(response.get("isError"), True)
                self.assertTrue(response["content"][0]["text"].startswith("ToolError:"))
                self.assertNotIn(MARKER, json.dumps(response))
        self.assertEqual((len(self.probes), self.sent), (3, []))

    def test_a_studio_error_is_reported_as_one(self):
        self.state = {"content": [{"type": "text", "text": "Studio is not ready"}], "isError": True}
        response = self.read()
        self.assertIs(response.get("isError"), True)
        message = response["content"][0]["text"]
        self.assertTrue(message.startswith("ToolError:"), message)
        self.assertIn("Studio is not ready", message)
        self.assertEqual((len(self.probes), self.sent), (1, []))

    def test_state_transport_errors_do_not_echo_response_bodies_to_mcp_or_logs(self):
        stderr = self.enterContext(mock.patch("sys.stderr", new_callable=io.StringIO))
        self.proxy.send = mock.Mock()
        self.proxy.ready = threading.Condition()
        self.proxy.timeout = 1

        def request(method, params):
            if params.get("name") == "get_studio_state":
                return studio.StudioMCP.request(self.proxy, method, params)
            return self.request(method, params)

        self.proxy.request = request
        failed = {"isError": True, "content": [{"type": "text", "text": "Studio is busy " + MARKER}]}
        for body in ({"result": failed}, {"error": {"code": -32603, "message": MARKER}},
                     {"result": {"content": [{"type": "text", "text": json.dumps(failed)}]}}):
            with self.subTest(body=body):
                line = json.dumps({"jsonrpc": "2.0", "id": 1, **body}).encode()
                self.proxy.next_id, self.proxy.queued_bytes = 0, len(line)
                self.proxy.lines = deque([line])
                response = self.read()
                self.assertTrue(response["isError"])
                self.assertNotIn(MARKER, json.dumps(response))
        self.assertEqual(self.proxy.send.call_count, 3)
        self.assertNotIn(MARKER, stderr.getvalue())
        self.assertEqual(self.sent, [])


class StatusGame:
    def __init__(self, root, observer, sync):
        self.root = Path(root)
        self.config = {"places": {"lobby": {"place_id": 1}}, "heartbeat_timeout_seconds": 20}
        self.observer, self.sync = observer, sync
        self.health = {"ok": True}

    place = mcp.Game.place
    place_id = mcp.Game.place_id

    def bridge_health(self):
        return self.health

    def version_warnings(self, health):
        return []

    def observer_status(self, place):
        return dict(self.observer)

    def cli(self, *arguments):
        if arguments != ("status",):
            raise AssertionError(arguments)
        return {"lobby": dict(self.sync)}


class StatusAdviceTests(unittest.TestCase):
    def place(self, observer, sync):
        with tempfile.TemporaryDirectory() as folder:
            result = mcp.tool_status(StatusGame(folder, observer, sync), {})
        self.assertNotIn("next", result)
        return result["places"]["lobby"]

    def test_a_live_observer_the_bridge_cannot_hear_is_told_apart(self):
        reason = "Observer heartbeat expired (Team Create observer last seen 2 min ago in Edit mode)"
        sync = {"state": "offline", "reason": reason, "heartbeat_age_seconds": 140.0}
        place = self.place({"state": "live", "mode": "edit", "scripts": 12}, sync)
        self.assertEqual(place["connection"], "none")
        self.assertFalse(place["instance_api"])
        self.assertEqual(place["sync"], sync)
        for said in ("observer process is live", "has not heard from it", "Keep the observer running",
                     "Never use take_over"):
            self.assertIn(said, place["next"])
        self.assertNotIn("It reports", place["next"])
        failing = self.place({"state": "live", "bridge_error": "connection refused"}, sync)
        self.assertIn("It reports: connection refused.", failing["next"])

    def test_a_busy_index_is_not_a_reason_to_reconnect(self):
        reason = ("Observer heartbeat expired (Team Create observer is calling in, but the local index is busy and "
                  "its heartbeat cannot be recorded)")
        place = self.place({"state": "live"}, {"state": "offline", "reason": reason, "heartbeat_age_seconds": 31.5})
        self.assertIn("Do not reconnect", place["next"])
        self.assertNotIn("disconnect", place["next"])

    def test_a_closed_studio_leaves_nothing_connected_whatever_the_old_state_says(self):
        reason = "Observer heartbeat expired (Studio plugin last seen 16 h ago in Edit mode)"
        sync = {"state": "offline", "reason": reason, "heartbeat_age_seconds": 57600.0}
        place = self.place({"state": "studio-open", "last_error": "Roblox Studio has the place open"}, sync)
        self.assertEqual((place["connection"], place["sync"]["heartbeat_age_seconds"]), ("none", 57600.0))
        self.assertEqual(place["observer"], {"state": "studio-open", "last_error": "Roblox Studio has the place open"})
        for said in ("Nothing is connected", "studio-open was recorded when the observer stopped", "connect joins",
                     "studio action=open", "Ask before either"):
            self.assertIn(said, place["next"])
        self.assertNotIn("take_over", place["next"])

    def test_a_ready_sync_needs_no_advice(self):
        place = self.place({"state": "live"}, {"state": "ready", "scripts": 3, "heartbeat_age_seconds": 1.2})
        self.assertNotIn("next", place)
        self.assertEqual(place["sync"], {"state": "ready", "scripts": 3})

    def test_a_stopped_bridge_keeps_its_own_advice(self):
        with tempfile.TemporaryDirectory() as folder:
            game = StatusGame(folder, {"state": "studio-open"}, {"state": "offline"})
            game.health = None
            game.cli = mock.Mock(side_effect=AssertionError("the index is not read"))
            result = mcp.tool_status(game, {})
        self.assertIn("bridge is not running", result["next"])
        self.assertIsNone(result["places"]["lobby"]["sync"])
        self.assertNotIn("next", result["places"]["lobby"])

    def test_the_advice_for_each_observer_state(self):
        offline = {"state": "offline", "reason": "No observer session"}
        self.assertIn("is joining, not live yet", mcp.offline_advice({"state": "joining"}, offline))
        idle = mcp.offline_advice({"state": "not-started"}, offline)
        self.assertIn("Nothing is connected", idle)
        self.assertNotIn("was recorded", idle)
        for sync in ({"state": "ready"}, {"state": "play"}, {"state": "refreshing"}, {}):
            self.assertIsNone(mcp.offline_advice({"state": "live"}, sync))
        described = next(tool for tool in mcp.describe() if tool["name"] == "status")["description"]
        for said in ("next", "heartbeat_age_seconds", "live while the sync is offline"):
            self.assertIn(said, described)


class SyncStub:
    """Answers the reads wait_synced makes. states: what each changes poll sees, the last one repeating."""

    def __init__(self, *states):
        self.states = states
        self.polls = 0
        self.commands = []

    def __call__(self, command, *arguments):
        self.commands.append(command)
        state = self.states[min(self.polls, len(self.states) - 1)]
        reason = "Observer heartbeat expired" if state == "offline" else "Complete inventory from an Edit-mode observer"
        sync = {"lobby": {"state": state, "reason": reason}}
        if command == "status":
            return sync
        if command == "changes":
            self.polls += 1
            return {"status": sync, "changes": [] if state == "ready" else [{"path": "A.luau", "local_hash": "new"}]}
        if command == "history":
            return {"events": []}
        raise AssertionError(command)


class OfflineWaitTests(unittest.TestCase):
    def setUp(self):
        self.game = SimpleNamespace(place=lambda name=None: "lobby", bridge_alive=lambda: True)
        self.pauses = self.enterContext(mock.patch.object(mcp, "pause"))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))

    def wait(self, stub, **arguments):
        self.game.cli = stub
        return mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau", **arguments})

    def test_without_it_an_offline_sync_still_answers_at_once(self):
        stub = SyncStub("offline", "ready")
        result = self.wait(stub, timeout=30)
        self.assertEqual((result["state"], stub.polls), ("offline", 1))
        self.pauses.assert_not_called()
        for said in ("NOT in the place", "offline_wait"):
            self.assertIn(said, result["note"])
        self.assertNotIn("waited_seconds", result)

    def test_it_rides_out_a_short_gap_without_reconnecting_anything(self):
        stub = SyncStub("offline", "offline", "ready")
        result = self.wait(stub, offline_wait=30, timeout=30)
        self.assertEqual((result["state"], stub.polls, self.pauses.call_count), ("in_sync", 3, 2))
        self.assertEqual(set(stub.commands), {"status", "changes", "history"})

    def test_a_sync_that_stays_offline_is_reported_after_the_wait(self):
        stub = SyncStub("offline")
        self.pauses.side_effect = lambda *arguments: time.sleep(0.02)
        started = time.monotonic()
        result = self.wait(stub, offline_wait=0.1, timeout=30)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(result["state"], "offline")
        self.assertGreater(stub.polls, 1)
        self.assertGreaterEqual(result["waited_seconds"], 0.1)
        for said in ("NOT in the place", "stayed offline for 0.1 s"):
            self.assertIn(said, result["note"])

    def test_it_never_outlasts_the_timeout(self):
        stub = SyncStub("offline")
        result = self.wait(stub, offline_wait=60, timeout=0)
        self.assertEqual((result["state"], stub.polls), ("offline", 1))
        self.pauses.assert_not_called()

    def test_a_stopped_bridge_is_not_waited_for(self):
        self.game.bridge_alive = lambda: False
        stub = SyncStub("offline")
        result = self.wait(stub, offline_wait=60, timeout=30, paths=["A.luau"])
        self.assertEqual((result["all_synced"], result["offline"], stub.polls), (False, True, 1))
        self.assertIn("bridge is not running", result["note"])
        self.assertNotIn("stayed offline", result["note"])
        self.pauses.assert_not_called()

    def test_it_is_a_bounded_number_checked_before_anything_is_read(self):
        self.game.cli = mock.Mock(side_effect=AssertionError("nothing is read"))
        self.game.place = mock.Mock(side_effect=AssertionError("nothing is read"))
        for value in (-1, -0.5, mcp.MAX_OFFLINE_WAIT_SECONDS + 1, "5", True, None, [5], float("nan"), float("inf")):
            with self.subTest(offline_wait=value), self.assertRaisesRegex(mcp.ToolError, "offline_wait must be"):
                mcp.tool_wait_synced(self.game, {"place": "lobby", "path": "A.luau", "offline_wait": value})
        field = mcp.TOOLS["wait_synced"][2]["offline_wait"]
        self.assertEqual((field["minimum"], field["maximum"], field["default"]), (0, mcp.MAX_OFFLINE_WAIT_SECONDS, 0))
        self.assertIn("never reconnects or takes over", mcp.TOOLS["wait_synced"][1])


class HoldOfflineTests(unittest.TestCase):
    def setUp(self):
        self.game = SimpleNamespace(place=lambda name=None: "lobby", cli=mock.Mock())
        reason = "Observer heartbeat expired (Studio plugin last seen 16 h ago in Edit mode)"
        self.offline = bridge.WorkspaceUnavailable(f"Studio offline: {reason}", code="bridge_not_ready",
                                                   hint="wait-ready --place lobby", place="lobby", state="offline",
                                                   reason=reason, heartbeat_age_seconds=57600.0)

    def test_a_checkout_stays_refused_offline_and_says_what_protects_the_edit(self):
        self.game.cli.side_effect = self.offline
        with self.assertRaises(mcp.ToolError) as refused:
            mcp.tool_hold(self.game, {"action": "checkout", "path": "A.luau"})
        message = str(refused.exception)
        for said in ("Studio offline: Observer heartbeat expired", "checkout needs the place connected and ready",
                     "nothing was held or changed", "pause_sync paused=true", "status says"):
            self.assertIn(said, message)
        self.game.cli.assert_called_once_with("checkout", "--place", "lobby", "--path", "A.luau")

    def test_the_refusal_reads_as_one_through_the_server(self):
        self.game.cli.side_effect = self.offline
        response = call(self.game, "hold", action="resume", path="A.luau")
        self.assertIs(response["isError"], True)
        message = response["content"][0]["text"]
        self.assertTrue(message.startswith("ToolError: Studio offline"), message)
        self.assertIn("resume needs the place connected and ready", message)
        self.assertNotIn("pause_sync", message)
        self.game.cli.assert_called_once()

    def test_other_refusals_and_answers_are_left_as_they_are(self):
        self.game.cli.side_effect = bridge.WorkspaceUnavailable("Studio workflow index is unavailable; start or "
                                                                "repair the local service")
        with self.assertRaisesRegex(mcp.ToolError, "index is unavailable") as refused:
            mcp.tool_hold(self.game, {"action": "checkout", "path": "A.luau"})
        self.assertNotIn("needs the place connected", str(refused.exception))
        self.game.cli.side_effect = ValueError("Script not found")
        with self.assertRaisesRegex(ValueError, "Script not found") as missing:
            mcp.tool_hold(self.game, {"action": "checkout", "path": "A.luau"})
        self.assertNotIsInstance(missing.exception, mcp.ToolError)
        self.game.cli.side_effect = None
        self.game.cli.return_value = {"held": True}
        self.assertEqual(mcp.tool_hold(self.game, {"action": "checkout", "path": "A.luau"}), {"held": True})
        self.assertIn("pause_sync works offline", mcp.TOOLS["hold"][1])


class BusyIndexTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.pauses = self.enterContext(mock.patch.object(mcp, "pause"))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.locked = sqlite3.OperationalError("database is locked")

    def test_a_read_waits_for_the_index_and_then_answers(self):
        busy = bridge.IndexBusy("The local index is busy (database is locked); retry the request")
        ready = {"lobby": {"state": "ready"}}
        with mock.patch.object(cli, "execute", side_effect=[self.locked, busy, ready]) as execute:
            self.assertEqual(mcp.run_cli(self.root, "status", "--place", "lobby"), ready)
        self.assertEqual((execute.call_count, self.pauses.call_count), (3, 2))

    def test_a_read_gives_up_after_a_bounded_wait(self):
        now = [0]
        self.pauses.side_effect = lambda *arguments: now.append(len(now))
        with mock.patch.object(mcp, "time", SimpleNamespace(monotonic=lambda: now[-1])), \
                mock.patch.object(cli, "execute", side_effect=self.locked) as execute:
            with self.assertRaisesRegex(mcp.ToolError, "only reads, so nothing changed"):
                mcp.run_cli(self.root, "changes", "--place", "lobby")
        # One attempt per second, the last when the time is up.
        self.assertEqual((now[-1], execute.call_count), (mcp.INDEX_BUSY_SECONDS, mcp.INDEX_BUSY_SECONDS + 1))

    def test_a_cancelled_read_stops_waiting(self):
        gave_up = mock.Mock(gave_up=mock.Mock(return_value=True))
        with mock.patch.object(mcp, "CALLS", gave_up), mock.patch.object(cli, "execute", side_effect=self.locked) as execute:
            with self.assertRaisesRegex(mcp.ToolError, "stayed busy"):
                mcp.run_cli(self.root, "status")
        execute.assert_called_once()
        self.pauses.assert_not_called()

    def test_a_command_that_changes_something_is_never_repeated(self):
        with mock.patch.object(cli, "execute", side_effect=self.locked) as execute:
            with self.assertRaisesRegex(mcp.ToolError, "checkout stopped there and was not repeated"):
                mcp.run_cli(self.root, "checkout", "--place", "lobby", "--path", "A.luau")
        execute.assert_called_once()
        self.pauses.assert_not_called()

    def test_another_database_error_is_not_mistaken_for_a_busy_index(self):
        for error in (sqlite3.OperationalError("disk I/O error"), sqlite3.DatabaseError("database is locked")):
            with self.subTest(error=error), mock.patch.object(cli, "execute", side_effect=error) as execute:
                with self.assertRaises(sqlite3.DatabaseError) as raised:
                    mcp.run_cli(self.root, "status")
                self.assertIs(raised.exception, error)
                execute.assert_called_once()
        self.pauses.assert_not_called()

    def test_a_busy_index_reads_as_a_refusal_and_the_play_is_not_started_again(self):
        game = SimpleNamespace(root=self.root, state=self.root / ".studio-workflow")
        with mock.patch.dict(mcp.PLAYS, clear=True), mock.patch.dict(mcp.PLAY_STARTING, clear=True), \
                mock.patch.object(mcp, "start_kiu_play", side_effect=self.locked) as start:
            response = call(game, "play_test", file="p.rbxl")
            self.assertFalse(mcp.PLAYS)
            self.assertFalse(mcp.PLAY_STARTING)
        start.assert_called_once()
        self.assertIs(response["isError"], True)
        message = response["content"][0]["text"]
        self.assertTrue(message.startswith("ToolError: The local index is busy (database is locked)"), message)
        self.assertIn("play_test stopped there and was not repeated", message)


class SavedLookupTests(PlayCase):
    def test_a_saved_lookup_that_stays_busy_starts_no_play(self):
        busy = RuntimeError("The local index is busy (database is locked). Retry the saved version lookup after the "
                            "bridge finishes syncing. No Play was started.")
        self.game = SimpleNamespace(root=self.root, state=self.root / ".studio-workflow",
                                    config={"places": {"demo": {"place_id": 1}}}, place=lambda name=None: "demo",
                                    cli=mock.Mock(side_effect=busy))
        with mock.patch.object(packages, "read_key", return_value="fixture"), \
                mock.patch.object(studio, "download_place", side_effect=AssertionError("nothing is downloaded")):
            with self.assertRaisesRegex(mcp.ToolError, "index is busy.*No Play was started"):
                self.play(source="saved", seconds=1, wait=0)
        self.game.cli.assert_called_once_with("studio-saved", "--place", "demo")
        self.assertFalse(self.stage.requests)
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(mcp.PLAY_STARTING)

    def test_a_capture_without_a_named_copy_says_which_one_to_use(self):
        for source in ({}, {"source": "last"}):
            with self.subTest(source=source), self.assertRaises(mcp.ToolError) as refused:
                self.play(steps=[{"capture": True}], **source)
            self.assertIn('captures need file, source="saved" or source="live"', str(refused.exception))
            self.assertIn("local_scripts", str(refused.exception))
        self.assertFalse(self.stage.requests)


if __name__ == "__main__":
    unittest.main()
