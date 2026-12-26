"""Offline checks use disposable metadata and never prepare a Play source."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import mcp, mcp_bridge, mcp_lanes, play_preflight, playtest


class PreflightTests(unittest.TestCase):
    def test_counts_are_per_device_and_wait_can_follow_an_action(self):
        request = {"device": ["phone portrait", "800x600 touch"], "players": [None, "Guest_2"],
                   "steps": [{"click": [10, 20], "as": 2, "times": 3, "wait": .5},
                             {"text": "", "into": "Search"}, {"wait": "true"},
                             {"fire": "Select", "args": [2, {"name": "Sword"}], "optional": True}]}
        original = json.loads(json.dumps(request))
        report = play_preflight.check(request)
        self.assertEqual(request, original)
        self.assertTrue(report["ok"])
        self.assertEqual((report["mode"], report["players"], report["devices"]), ("play", 2, 2))
        self.assertEqual((report["steps"], report["repetitions"], report["captures"]), (4, 6, 0))

    def test_action_errors_identify_the_offending_step(self):
        for step in ({}, {"clik": "Start"}, {"click": "Start", "run": "return 1"},
                     {"click": [True, 1]}, {"click": [1, float("inf")]}, {"key": "E", "hold": 61},
                     {"click": "Start", "args": []}, {"fire": "Select", "args": [float("nan")]},
                     {"prompt": "Open", "into": "Box"}, {"layout": False}, {"wait": -1},
                     {"run": "return 1", "as": 2}, {"text": "OK", "optional": "yes"}):
            with self.subTest(step=step), self.assertRaisesRegex(ValueError, "step 2"):
                play_preflight.check({"steps": [{"wait": 0}, step]})

    def test_drive_relative_file_cannot_resolve_against_a_hidden_working_directory(self):
        with self.assertRaisesRegex(ValueError, "drive-relative"):
            play_preflight.check({"file": "C:sample.rbxl"})

    def test_limits_accept_the_boundary_and_reject_excess(self):
        request = {"steps": [{"wait": 0}] * 200, "watch": ["true"] * 20, "players": 8,
                   "device": ["pc", "tablet", "phone", "console", "laptop", "100x8192 touch"]}
        report = play_preflight.check(request)
        for field, limit in (("steps", 200), ("watch", 20), ("devices", 6), ("players", 8)):
            self.assertEqual(report["limits"][field], limit)
        for key, value in (("steps", request["steps"] + [{"wait": 0}]), ("watch", ["true"] * 21),
                           ("device", ["pc"] * 7), ("device", []), ("device", "phone sideways"),
                           ("device", "99x600"), ("device", "8193x600"), ("players", 9),
                           ("players", True), ("players", ["Guest", "guest"]), ("players", [1, "1"]),
                           ("steps", [{"wait": 0, "times": False}]), ("speed", float("nan"))):
            with self.subTest(field=key, value=value), self.assertRaises(ValueError):
                play_preflight.check({key: value})

    def test_edit_and_video_frames_use_different_schedules(self):
        edit = play_preflight.check({"source": "saved", "steps": [{"capture": {"focus": "Model"}, "times": 2}]})
        self.assertEqual((edit["mode"], edit["captures"]), ("edit", 2))
        clip = {"video": True, "duration": .5, "fps": 20}
        video = play_preflight.check({"source": "live", "steps": [{"wait": 1}, {"capture": clip}]})
        self.assertEqual((video["mode"], video["captures"], video["repetitions"]), ("play", 10, 11))

    def test_capture_bounds_use_the_visible_phone_viewport(self):
        request = {"source": "saved", "device": "phone portrait"}
        edge = {"capture": {"region": [389, 762, 1, 1]}}
        self.assertEqual(play_preflight.check({**request, "steps": [edge]})["captures"], 1)
        for region in ([389, 762, 2, 1], [389, 762, 1, 2], [0, 0, 0, 10]):
            with self.subTest(region=region), self.assertRaisesRegex(ValueError, "region"):
                play_preflight.check({**request, "steps": [{"capture": {"region": region}}]})
        with self.assertRaises(ValueError):
            play_preflight.check({"source": "saved", "device": ["pc", "phone"], "steps": [edge]})


class ValidateOnlyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "local.rbxl").touch()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 1}}}):
            self.game = mcp.Game(self.root)
        self.enterContext(mock.patch.object(mcp_bridge, "AUTO_START", True))
        for target, name in ((mcp_bridge, "due"), (mcp_bridge, "ensure"), (mcp, "play_slot"),
                             (mcp, "play_place"), (mcp, "select_play"), (mcp, "start_kiu_play"),
                             (self.game, "cli"), (self.game, "live"), (self.game, "universe"), (self.game, "cloud"),
                             (playtest, "resolve_user_id"), (playtest, "read_real_seed"), (playtest, "Job")):
            blocked = self.enterContext(mock.patch.object(target, name, side_effect=AssertionError(name)))
            self.addCleanup(blocked.assert_not_called)

    def validate(self, **request):
        return mcp.call_tool(self.game, "play_test", {"validate_only": True, **request})

    def test_live_saved_and_local_use_neither_bridge_nor_play_slots(self):
        self.assertEqual(mcp.TOOLS["play_test"][2]["validate_only"]["type"], "boolean")
        for source in ({"source": "live"}, {"source": "saved"}, {"file": "local.rbxl"}):
            with self.subTest(source=source):
                result = self.validate(**source, steps=[{"run": "return 'private value'"}, {"capture": True}],
                                       queue_wait=600, worker="dedicated", save_report=True, sheet=True)
                self.assertTrue(result["ok"])
                self.assertIs(result["validate_only"], True)
                self.assertEqual(result["captures"], 1)
                self.assertFalse({"run_id", "report_id", "sheet"} & result.keys())
                self.assertNotIn("private value", json.dumps(result))
        self.assertEqual(list(self.root.iterdir()), [self.root / "local.rbxl"])

    def test_seed_validation_needs_entries_but_never_reads_player_data(self):
        request = {"source": "saved", "seed_from_real": True, "profile": "local", "user": "Guest_2"}
        with self.assertRaisesRegex(mcp.ToolError, "seed"):
            self.validate(**request)
        entries = [{"store": "Sample", "key": "private_{user_id}"}]
        result = self.validate(**request, seed=entries)
        self.assertTrue(result["ok"])
        self.assertNotIn("private_", json.dumps(result))
        self.assertFalse(self.game.state.exists())

    def test_validation_needs_no_place_lane_or_play_waiter(self):
        locate = mock.Mock()
        request = {"validate_only": True, "place": "project/main", "source": "live"}
        plan = mcp_lanes.plan("play_test", request, locate)
        self.assertEqual(plan, mcp_lanes.Plan(project="project"))
        locate.assert_not_called()
        message = {"method": "tools/call", "params": {"name": "play_test", "arguments": request}}
        self.assertFalse(mcp.waits_for_play(message))
        request["validate_only"] = False
        self.assertTrue(mcp.waits_for_play(message))

    def test_invalid_flags_and_non_start_requests_cannot_reach_a_job(self):
        for value in (None, 0, 1, "true"):
            with self.subTest(value=value), self.assertRaises(mcp.ToolError):
                mcp.call_tool(self.game, "play_test", {"validate_only": value})
        isolated = {"file": "local.rbxl", "replication": {"mode": "isolated", "clients": 2}, "steps": [{"wait": 1}]}
        for request in ({"run_id": "last"}, {"cancel": True}, {"report_offset": 0}, isolated,
                        {"executable": "other"}, {"worker": "unexpected"}, {"steps": [{"click": [1]}]}):
            with self.subTest(request=request), self.assertRaises(mcp.ToolError):
                self.validate(**request)

    def test_file_place_and_overlay_checks_are_local(self):
        (self.root / "directory.rbxl").mkdir()
        (self.root / "invalid.txt").touch()
        (self.root / "studio/main/Files").mkdir(parents=True)
        for request in ({"file": "missing.rbxl"}, {"file": "directory.rbxl"}, {"file": "invalid.txt"},
                        {"file": "local.rbxl", "source": "saved"}, {"source": "last"},
                        {"place": "other", "source": "live"}, {"file": "local.rbxl", "local_scripts": True},
                        {"place": "main", "local_scripts": ["Workspace/Missing.server.luau"]}):
            with self.subTest(request=request), self.assertRaises(mcp.ToolError):
                self.validate(**request)
        self.assertFalse(self.game.state.exists())
        last = self.game.state / "play/main-last.rbxl"
        last.parent.mkdir(parents=True)
        last.touch()
        self.assertTrue(self.validate(source="last", place="main")["ok"])

    def test_hard_link_cannot_disguise_a_place_file(self):
        try:
            os.link(self.root / "local.rbxl", self.root / "other.rbxl")
        except OSError as error:
            self.skipTest(f"Hard links unavailable: {error}")
        for name in ("local.rbxl", "other.rbxl"):
            with self.subTest(file=name), self.assertRaises(mcp.ToolError):
                self.validate(file=name)

    def test_cli_returns_the_same_report_without_workspace_configuration(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        steps = [{"click": "Start", "times": 2}, {"wait": .25}]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["play-test", "--root", str(self.root), "--file", "local.rbxl",
                             "--validate-only", "--steps", json.dumps(steps)])
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        self.assertEqual(json.loads(stdout.getvalue()), self.validate(file="local.rbxl", steps=steps))
        self.assertFalse(self.game.state.exists())
