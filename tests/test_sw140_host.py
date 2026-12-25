"""Host contracts using disposable files and process doubles only."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import binaries, detached, installation, mcp, packages, play_assets, play_process, play_video, playtest


def reply(data, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(data), "")


PROBE = reply({"error": "seed_assets requires only file and asset_auth studio"}, 1)
AUTH = {"asset_auth": "studio"}
ACCESS = {"scope": "saved_static", "total": 1, "failed": 0, "complete": True, "authorized": 1,
          "cache_hits": 1, "downloaded": 0, "bytes": 512, "truncated": False, "reasons": {}}
SEED = reply({"ok": True, "seed_assets": True, "asset_access": ACCESS, **AUTH})
REFUSALS = [{"id": 7, "reason": "http_403"}, {"id": 8, "reason": "HTTP 401"}]
FAILURES = {"asset_failures": [{"id": 9, "reason": "timeout"}, {"id": 10, "reason": "HTTP 503"}],
            "asset_failures_truncated": False}


class Host(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "demo-saved-v1.rbxl"
        self.file.write_bytes(b"fixture")
        self.enterContext(mock.patch.object(mcp, "read_config", return_value={"places": {"demo": {"place_id": 3}}}))
        self.game = mcp.Game(self.root)
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.root / "absent"))
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.root / "native"))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.run = self.enterContext(mock.patch.object(play_process, "run"))
        self.addCleanup(mcp.cancel_plays)

    def seed(self, **opts):
        return mcp.tool_seed_assets(self.game, {"file": self.file.name, **AUTH, **opts})

    def payload(self):
        return json.loads(self.run.call_args.kwargs["input"])

    def test_guest_refusals_stay_private_and_never_start_a_seed(self):
        self.run.return_value = reply({"ok": True, "assets_failed_why": {"HTTP 403": 1, "HTTP 401": 1},
                                       "asset_failures": REFUSALS, "asset_failures_truncated": False})
        with mock.patch.dict(os.environ, {"ROBLOX_COOKIE": "SW_TEST_COOKIE_SENTINEL"}):
            report = mcp.tool_play_test(self.game, {"file": self.file.name})
            self.assertNotIn("asset_failures", report)
            self.assertEqual(report["asset_failure_count"], 2)
            self.assertEqual(report["asset_retry_count"], 0)
            self.assertIn(mcp.ASSET_GUEST_HINT, report["hints"])
            self.assertNotIn("from_run", str(report["hints"]))
            run = report["asset_failure_run"]
            log = self.game.state / "asset-failures" / (run + ".json")
            self.assertEqual(json.loads(log.read_bytes())["asset_failures"], REFUSALS)
            with mock.patch.object(mcp, "play_place") as source:
                with self.assertRaisesRegex(mcp.ToolError, "no recoverable asset failures"):
                    self.seed(from_run=run)
                source.assert_not_called()
        self.run.assert_called_once()
        self.assertNotIn("SW_TEST_COOKIE_SENTINEL", str(report))
        self.assertNotIn("SW_TEST_COOKIE_SENTINEL", str(self.run.call_args_list))

    def test_guest_failures_are_private_and_retry_resolves_only_ids(self):
        rows = REFUSALS + FAILURES["asset_failures"]
        guest = reply({"ok": True, "assets_failed_why": {"HTTP 403": 1, "HTTP 401": 1, "timeout": 1, "HTTP 503": 1},
                       "asset_failures": rows, "asset_failures_truncated": False})
        access = dict(ACCESS, total=2, authorized=2, downloaded=1)
        self.run.side_effect = [guest, PROBE, reply({"ok": True, "seed_assets": True, "asset_access": access, **AUTH})]
        with mock.patch.dict(os.environ, {"ROBLOX_COOKIE": "SW_TEST_COOKIE_SENTINEL"}):
            report = mcp.tool_play_test(self.game, {"file": self.file.name})
            self.assertNotIn("asset_failures", report)
            self.assertEqual(report["asset_failure_count"], 4)
            self.assertEqual(report["asset_retry_count"], 2)
            self.assertIn("from_run", str(report["hints"]))
            run = report["asset_failure_run"]
            with self.assertRaisesRegex(mcp.ToolError, "explicit asset_auth"):
                mcp.tool_seed_assets(self.game, {"file": self.file.name, "from_run": run})
            self.run.assert_called_once()
            self.assertTrue(self.seed(from_run=run)["ok"])
        self.assertEqual(self.payload(), {"file": str(self.file), **AUTH, "ids": [9, 10]})
        self.assertNotIn("SW_TEST_COOKIE_SENTINEL", str(report))
        self.assertNotIn("SW_TEST_COOKIE_SENTINEL", str(self.run.call_args_list))

    def retry_record(self):
        report = dict(FAILURES)
        play_assets.collect(report, SimpleNamespace(workspace=self.root, raise_if_cancelled=lambda: None))
        run = report["asset_failure_run"]
        self.assertEqual(play_assets.selection(self.root, dict(AUTH, from_run=run)), {"ids": [9, 10]})
        return run, self.game.state / "asset-failures" / (run + ".json")

    def test_failure_record_is_workspace_bound_and_tamper_evident(self):
        run, path = self.retry_record()
        with self.assertRaisesRegex(mcp.ToolError, "exceeds asset_limit"):
            self.seed(from_run=run, asset_limit=1)
        other = "run-" + "e" * 24
        path.with_name(other + ".json").write_bytes(path.read_bytes())
        with self.assertRaisesRegex(mcp.ToolError, "intact local failure log"):
            self.seed(from_run=other)
        record = json.loads(path.read_bytes())
        record["asset_failures"][0]["id"] = 123
        path.write_text(json.dumps(record), encoding="ascii")
        with self.assertRaisesRegex(mcp.ToolError, "intact local failure log"):
            self.seed(from_run=run)
        self.run.assert_not_called()

    def test_moving_the_whole_failure_folder_does_not_transfer_access(self):
        run, path = self.retry_record()
        other = self.root / "other"
        state = other / ".studio-workflow"
        state.mkdir(parents=True)
        path.parent.rename(state / "asset-failures")
        with self.assertRaisesRegex(ValueError, "intact local failure log"):
            play_assets.selection(other, dict(AUTH, from_run=run))
        self.run.assert_not_called()

    def test_even_valid_logs_cannot_be_linked(self):
        run, path = self.retry_record()
        try:
            os.link(path, self.root / "alias")
        except OSError:
            self.skipTest("hard links unavailable")
        with self.assertRaisesRegex(mcp.ToolError, "intact local failure log"):
            self.seed(from_run=run)
        self.run.assert_not_called()

    def test_even_valid_logs_cannot_use_a_linked_directory(self):
        run, path = self.retry_record()
        folder = path.parent
        other = self.root / "other"
        folder.rename(other)
        try:
            folder.symlink_to(other, target_is_directory=True)
        except OSError:
            self.skipTest("directory links unavailable")
        with self.assertRaisesRegex(mcp.ToolError, "intact local failure log"):
            self.seed(from_run=run)
        self.run.assert_not_called()

    def test_invalid_filters_and_internal_place_ids_stop_before_source(self):
        with mock.patch.object(mcp, "play_place") as source:
            for bad in ([], [0], [-1], [True], ["3"], [1.0], [2**63], [2**64], None, "7", [1] * 16385):
                with self.assertRaises(mcp.ToolError):
                    self.seed(ids=bad)
            for bad in (None, "", "../run-" + "a" * 24, "run-abcdefgh", "last", "run-" + "1" * 24):
                with self.assertRaises(mcp.ToolError):
                    self.seed(from_run=bad)
            with self.assertRaises(mcp.ToolError):
                self.seed(ids=[1], from_run="run-" + "1" * 24)
            for key, value in (("asset_limit", True), ("asset_limit", 1.0), ("asset_limit", 0),
                               ("asset_limit", 16385), ("reset_failed_assets", 1), ("reset_failed_assets", None),
                               ("asset_place_id", 3)):
                with self.assertRaises(mcp.ToolError):
                    self.seed(**{key: value})
                with self.assertRaises(mcp.ToolError):
                    mcp.tool_play_test(self.game, {"source": "saved", **AUTH, key: value})
        source.assert_not_called()
        self.run.assert_not_called()

    def test_malformed_failures_are_never_logged_or_echoed(self):
        for row in ({"id": False, "reason": "http_403"}, {"id": 0, "reason": "http_401"},
                    {"id": 2**63, "reason": "http_429"},
                    {"id": 1, "reason": "http_401", "extra": 1}, {"id": 3, "reason": "SW_TEST_PRIVATE_SENTINEL"}):
            with self.assertRaisesRegex(ValueError, "^Invalid asset failure entry$"):
                play_assets.collect(dict(FAILURES, asset_failures=[row]), None)
        for bad in (None, "false", 0):
            with self.assertRaises(ValueError):
                play_assets.collect(dict(FAILURES, asset_failures_truncated=bad), None)

    def test_seed_cli_selects_ids_without_trusting_file_name(self):
        self.run.side_effect = [PROBE, SEED]
        args = cli.parser().parse_args(["--root", str(self.root), "seed-assets", "--asset-auth", "studio",
                                        "--file", self.file.name, "--ids", "[7]", "--asset-limit", "16384"])
        self.assertTrue(cli.execute(args)["ok"])
        self.assertEqual(self.payload(), {"file": str(self.file), **AUTH, "ids": [7], "asset_limit": 16384})

    def test_saved_place_partition_uses_config_not_version(self):
        folder = self.game.state / "captures" / "saved"
        folder.mkdir(parents=True)
        self.run.side_effect = [PROBE, SEED, PROBE, SEED]
        with mock.patch.object(packages, "read_key", return_value="SW_TEST_HOST_ONLY"), \
                mock.patch.object(self.game, "cli") as version:
            for number in (1, 2):
                version.return_value = {"latest_version": number}
                (folder / f"demo-saved-v{number}.rbxl").write_bytes(b"fixture")
                mcp.tool_seed_assets(self.game, {"source": "saved", **AUTH})
                self.assertEqual(self.payload()["asset_place_id"], 3)
        self.assertNotIn("SW_TEST_HOST_ONLY", str(self.run.call_args_list))

    def test_coverage_and_rate_limits(self):
        access = dict(ACCESS, total=16384, authorized=16383, cache_hits=16383, complete=False, failed=1,
                      reasons={"http_429": {"count": 1, "truncated": False,
                                            "samples": [{"kind": "mesh", "id": 1, "stage": "permission"}]}})
        report = {"ok": False, "asset_access": access, **AUTH}
        playtest._asset_access(report)
        mcp.play_hints(report)
        self.assertIn("429", str(report["hints"]))
        with self.assertRaises(RuntimeError):
            playtest._asset_access(report, limit=16383)
        with self.assertRaises(RuntimeError):
            playtest._asset_access(dict(report, asset_access=dict(access, authorized=16384, cache_hits=16384, total=16385)))

    def test_scope_limits_and_reset_reach_cli_seed_and_play_preview(self):
        samples = [{"id": i, "kind": "sound", "stage": "cdn"} for i in (1, 2)]
        access = dict(ACCESS, total=3, failed=2, complete=False,
                      reasons={"network": {"count": 2, "truncated": False, "samples": samples}})
        scope = {"static": 4, "asked": 3, "outside": 0, "time_limit": 1, "byte_limit": 1, "mode": "batch"}
        report = {"ok": False, "asset_access": access, "asset_failures_reset": 0, **AUTH}
        self.run.side_effect = [PROBE, reply(dict(report, seed_assets=True, asset_scope=scope)),
                                reply(dict(report, player={"from": "default", "user_id": -1},
                                           asset_scope=dict(scope, mode="on_demand"))),
                                reply({"ok": True, "asset_failures_reset": 3})]
        args = cli.parser().parse_args(["--root", str(self.root), "seed-assets", "--asset-auth", "studio",
                                        "--file", self.file.name, "--reset-failed-assets"])
        seed = cli.execute(args)
        self.assertFalse(seed["ok"])
        self.assertEqual(seed["asset_scope"], scope)
        self.assertEqual(seed["asset_access"], access)
        self.assertEqual(seed["asset_failures_reset"], 0)
        options = {"file": self.file.name, "reset_failed_assets": True}
        play = mcp.tool_play_test(self.game, dict(options, **AUTH))
        preview = mcp.play_preview(play)
        self.assertEqual(preview["asset_scope"], dict(scope, mode="on_demand"))
        self.assertEqual(preview["asset_failures_reset"], 0)
        public = mcp.tool_play_test(self.game, options)
        self.assertEqual(public["asset_failures_reset"], 3)
        self.assertNotIn("asset_scope", public)

    def test_scope_and_reset_reject_untrusted_or_contradictory_counters(self):
        scope = {"static": 1, "asked": 1, "outside": 0, "time_limit": 0, "byte_limit": 0, "mode": "batch"}
        report = {"ok": True, "asset_access": ACCESS, **AUTH}
        for bad in (None, [], {}, dict(scope, static=0), dict(scope, asked=True), dict(scope, outside=-1),
                    dict(scope, outside=[]), dict(scope, mode="on_demand"), dict(scope, time_limit=1),
                    dict(scope, byte_limit=1), dict(scope, account="private")):
            with self.subTest(scope=bad), self.assertRaisesRegex(RuntimeError, "asset_scope"):
                playtest._asset_access(dict(report, asset_scope=bad), seed=True)
        with self.assertRaises(RuntimeError):
            playtest._asset_report({}, {"asset_scope": scope})
        for bad in (-1, 1, False, "0", [], None):
            with self.subTest(reset=bad), self.assertRaisesRegex(RuntimeError, "reset_failed_assets"):
                playtest._asset_report(dict(AUTH, reset_failed_assets=True), dict(report, asset_failures_reset=bad))
        with self.assertRaises(RuntimeError):
            playtest._asset_report({}, {"asset_failures_reset": 1})
        self.assertTrue(play_assets.positive_id(2**63 - 1))
        self.assertFalse(play_assets.positive_id(2**63))

    def host_limit(self, **request):
        (self.root / "pictures").mkdir(exist_ok=True)
        self.run.side_effect = subprocess.TimeoutExpired("play_test", 0)
        with self.assertRaises(subprocess.TimeoutExpired):
            playtest.play_test({"file": str(self.file), "mode": "play", "capture_dir": str(self.root / "pictures"), **request})
        limit = self.run.call_args.kwargs["timeout"]
        self.run.side_effect = None
        return limit

    def test_the_host_outlasts_the_guest_of_a_picture(self):
        # The guest counts its time after it loads the place.
        loading = 60
        guest = loading + playtest.REAL_SECONDS + playtest.DOWNLOAD_SECONDS
        plain, waits = [{"capture": True}], [{"capture": {"wait_assets": True}}]
        self.assertGreater(self.host_limit(steps=plain), guest)
        self.assertGreater(self.host_limit(steps=waits), guest + 30)
        self.assertGreater(self.host_limit(steps=waits, asset_timeout=5, **AUTH), guest + 30)
        # A limit of the request leaves the guest no more time for downloads, and a hung guest still ends.
        self.assertEqual(self.host_limit(steps=waits, real_seconds=45), 55)
        devices = {"steps": [{"wait": 1}], "device": ["pc", "phone"]}
        self.assertGreater(playtest.time_limit(devices), 2 * guest - loading)

    def test_capture_plan_budget_and_compact_summary(self):
        shot = {"video": True, "preview": True, "duration": 2, "wait_assets": True}
        options = {"file": self.file.name, "steps": [{"capture": shot}]}
        self.assertEqual(mcp.video_request(options)["requested_frames"], 30)
        shot.update(fps=60, scale=1)
        self.assertEqual(mcp.video_request(options)["requested_frames"], 120)
        self.assertEqual(playtest.default_real_seconds(options), 600)
        options["steps"] = [{"capture": {"wait_assets": True}}]
        self.assertEqual(playtest.default_real_seconds(options), 75)
        self.assertEqual(playtest.time_limit(options), 75 + 180)
        # What the host really gives the guest of a picture.
        self.assertGreater(self.host_limit(steps=options["steps"]), 75 + playtest.DOWNLOAD_SECONDS)
        for invalid in ({"wait_assets": None}, {"wait_assets": 0}, {"wait_assets": 31}, {"preview": True},
                        {"video": True, "preview": 1}):
            with self.assertRaises(mcp.ToolError):
                mcp.play_arguments(dict(options, steps=[{"capture": invalid}]))
        visual = {"first_frame_complete": False, "video_cost_ms": {"scene": 12}, "captures": [{}] * 50}
        small = mcp.play_preview({"visual": playtest._short_visual(visual, self.root)})["visual"]
        self.assertFalse(small["first_frame_complete"])
        self.assertEqual(small["video_cost_ms"], {"scene": 12})

    def test_binary_update_has_its_own_strict_confirmation(self):
        with mock.patch.object(installation, "update") as regular, \
                mock.patch.object(installation, "update_binaries", return_value={"ok": True}) as native:
            for args in ({"binaries": 1}, {"binaries": True}, {"binaries": True, "confirm": "true"},
                         {"confirm": True}, {"binaries": True, "confirm": True, "restart": True}):
                with self.assertRaises(mcp.ToolError):
                    mcp.tool_update(self.game, args)
            native.assert_not_called()
            self.assertTrue(mcp.tool_update(self.game, {"binaries": True, "confirm": True})["ok"])
            native.assert_called_once_with(self.root)
            regular.assert_not_called()

    def test_cli_binary_update_never_falls_back_to_regular_update(self):
        with mock.patch.object(installation, "update") as regular, \
                mock.patch.object(installation, "update_binaries", return_value={"ok": True}) as native:
            args = ["--root", str(self.root), "update", "--binaries"]
            with self.assertRaises(ValueError):
                cli.execute(cli.parser().parse_args(args))
            native.assert_not_called()
            self.assertTrue(cli.execute(cli.parser().parse_args([*args, "--confirm"]))["ok"])
            native.assert_called_once_with(self.root)
            regular.assert_not_called()

    def test_filtered_seed_and_polling_are_disjoint(self):
        with self.assertRaises(mcp.ToolError):
            mcp.tool_seed_assets(self.game, {"run_id": "last", "ids": [7]})
        with self.assertRaises(mcp.ToolError):
            mcp.tool_play_test(self.game, {"run_id": "last", "reset_failed_assets": False})
        with self.assertRaises(mcp.ToolError):
            mcp.tool_seed_assets(self.game, {"file": self.file.name, "from_run": "run-" + "1" * 24})
        self.run.assert_not_called()

    def test_status_warns_about_dead_observer_and_stale_play_without_launch(self):
        self.game.state.mkdir()
        (self.game.state / "tc-demo.json").write_text('{"state":"live","pid":1}', encoding="ascii")
        with (mock.patch.object(self.game, "bridge_health", return_value=None),
              mock.patch.object(self.game, "version_warnings", return_value=[]),
              mock.patch.object(mcp, "process_matches", return_value=False),
              mock.patch.object(mcp, "observer_build_age", return_value=None),
              mock.patch.object(binaries, "binary_status", return_value={"play_test": {"stale": True}}),
              mock.patch.object(play_video, "encoder_status", return_value={"found": False})):
            status = mcp.tool_status(self.game, {})
        self.assertIn("play_test", str(status["warnings"]))
        self.assertIn("without recording a reason", str(status["warnings"]))
        self.assertFalse(status["encoder"]["found"])
        self.run.assert_not_called()

    def test_windows_job_denial_falls_back_once(self):
        denied = PermissionError()
        denied.winerror = 5
        with (mock.patch.object(detached, "os", SimpleNamespace(name="nt")),
              mock.patch.object(detached, "_below_shell", return_value=None, create=True),
              mock.patch.object(mcp, "windows_breakaway_allowed", return_value=True),
              mock.patch.object(subprocess, "DETACHED_PROCESS", 8, create=True),
              mock.patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
              mock.patch.object(subprocess, "Popen", side_effect=[denied, "child"]) as launch):
            self.assertEqual(mcp.spawn(["observer"], None), "child")
        first, second = (call.kwargs["creationflags"] for call in launch.call_args_list)
        self.assertEqual(first ^ second, 0x01000000)
        self.assertFalse(second & 0x01000000)
