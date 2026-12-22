"""Disposable host contracts. No Studio, account, HTTP, native process or renderer."""

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import binaries, installation, mcp, play_assets, play_process, play_video, playtest


AUTH = {"asset_auth": "studio"}
OPTIONS = {"asset_paths": ["StarterGui/Menu", "ReplicatedStorage.UI"], "asset_rest": "skip",
           "asset_bytes": 2**31, "asset_timeout": 900, "asset_scope": "place", "asset_cache": "refresh",
           "follow_requires": 1, "preload_ui": True}


def reply(data, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(data), "")


def response():
    access = {"scope": "place", "bytes": 0, "authorized": 1, "cache_hits": 1, "downloaded": 0,
              "total": 1, "failed": 0, "reasons": {}, "truncated": False, "complete": True}
    empty = {"asked": 0, "loaded": 0, "failed": 0, "bytes": 0, "cache_hits": 0}
    report = {"budget_bytes": 2**31, "used_bytes": 0, "reserve_bytes": 0,
              "cache_hits": 1, "cache_bytes": 1024, "cache_evicted": 1, "cache": "refresh",
              "by_tier": {"paths": dict(empty, asked=1, loaded=1, cache_hits=1),
                          "visible": dict(empty), "lazy": dict(empty), "skipped": 0},
              "selection": {"instances": 8, "scripts": 2, "followed_modules": 1},
              "place_context": {"asked": 2, "authorized": 1}, "failed": [], "failed_truncated": False}
    return dict(AUTH, ok=True, asset_access=access, asset_report=report)


class Assets(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "demo.rbxl"
        self.file.write_bytes(b"fixture")
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.root / "absent"))
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.root / "native"))
        self.run = self.enterContext(mock.patch.object(play_process, "run"))

    def test_invalid_before_resolution_and_no_source_identity_from_caller(self):
        invalid = [{"asset_paths": value} for value in ([], None, [False], [""], ["A. B"], ["A..B"],
                                                       ["A/B.C"], ["A/", "B"], ["A.B", "A/B"], ["é" * 257],
                                                       [str(i) for i in range(129)])]
        invalid.extend(({"asset_rest": "skip"}, {"asset_rest": "other"}, {"asset_bytes": True},
                        {"asset_bytes": 2**31 + 1}, {"asset_timeout": 0}, {"asset_timeout": 901},
                        {"asset_cache": None}, {"asset_scope": "world"}, {"preload_ui": 1},
                        {"follow_requires": False}, {"follow_requires": 2}, {"asset_place_id": 7}))
        game = SimpleNamespace(root=self.root)
        with mock.patch.object(mcp, "play_place") as resolve:
            for bad in invalid:
                for method in (mcp.tool_play_test, mcp.tool_seed_assets):
                    with self.subTest(bad=bad, tool=method.__name__), self.assertRaises(mcp.ToolError):
                        method(game, dict(AUTH, source="saved", **bad))
            resolve.assert_not_called()
        for field, value in OPTIONS.items():
            with self.assertRaises(mcp.ToolError):
                mcp.play_arguments({field: value})
            with self.assertRaises(mcp.ToolError):
                mcp.play_arguments(dict(AUTH, run_id="last", **{field: value}))
        self.run.assert_not_called()

    def test_cli_seed_and_mcp_play_forward_the_same_controls(self):
        self.run.side_effect = [reply({"error": "seed_assets requires only file and asset_auth studio"}, 1),
                                reply(dict(response(), seed_assets=True))]
        args = ["--root", str(self.root), "seed-assets", "--file", self.file.name, "--asset-account", "studio",
                "--asset-paths", json.dumps(OPTIONS["asset_paths"]), "--asset-rest", "skip", "--asset-bytes",
                str(2**31), "--asset-timeout", "900", "--asset-cache", "refresh", "--asset-scope", "place",
                "--follow-requires", "1", "--preload-ui"]
        result = cli.execute(cli.parser().parse_args(args))
        self.assertEqual(result["asset_report"], response()["asset_report"])
        self.assertEqual(self.run.call_args.kwargs["timeout"], 945)
        self.assertEqual(json.loads(self.run.call_args.kwargs["input"]), dict(AUTH, file=str(self.file), **OPTIONS))
        options, _ = mcp.play_arguments(dict(OPTIONS, asset_account="studio", file=self.file.name))
        wire = mcp.play_request(options, self.file)
        for key, value in OPTIONS.items():
            self.assertEqual(wire[key], value)
            self.assertIn(key, mcp.TOOLS["seed_assets"][2])
        self.assertNotIn("asset_place_id", wire)

    def test_seed_needs_an_active_cache_before_source_resolution(self):
        self.assertNotIn("off", mcp.TOOLS["seed_assets"][2]["asset_cache"]["enum"])
        self.assertIn("off", mcp.TOOLS["play_test"][2]["asset_cache"]["enum"])
        with mock.patch.object(mcp, "play_place") as resolve, self.assertRaisesRegex(mcp.ToolError, "asset_cache"):
            mcp.tool_seed_assets(SimpleNamespace(root=self.root), dict(AUTH, source="saved", asset_cache="off"))
        resolve.assert_not_called()
        self.run.assert_not_called()

    def test_retry_keeps_only_ids_and_rechecks_the_new_scope(self):
        rows = [{"id": n, "reason": why} for n, why in enumerate(
            ("outside", "not_selected", "byte_limit", "time_limit", "pending", "timeout", "http_403"), 1)]
        rows.extend([{"id": 3, "reason": "network"}, {"id": 8, "reason": "cached: HTTP 503"},
                     {"id": 9, "reason": "http_429"}, {"id": 10, "reason": "cache_busy"},
                     {"id": 11, "reason": "request failed"}, {"id": 7, "reason": "timeout"}])
        report = dict(asset_failures=rows, asset_failures_truncated=False)
        area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        play_assets.collect(report, None, captures=area)
        self.assertNotIn("asset_failures", report)
        options = dict(AUTH, from_run=report["asset_failure_run"], asset_limit=8, **OPTIONS)
        self.assertEqual(report["asset_failure_count"], len(rows))
        self.assertEqual(report["asset_retry_count"], 8)
        self.assertEqual(play_assets.selection(self.root, options), {"ids": [3, 4, 5, 6, 8, 9, 10, 11]})
        self.run.side_effect = [reply({"error": "seed_assets requires only file and asset_auth studio"}, 1),
                                reply(dict(response(), seed_assets=True))]
        args = ["--root", str(self.root), "seed-assets", "--file", self.file.name, "--asset-auth", "studio",
                "--from-run", report["asset_failure_run"], "--asset-limit", "8", "--asset-scope", "place",
                "--asset-paths", '["StarterGui.NewMenu"]', "--asset-rest", "skip", "--asset-bytes", str(2**31),
                "--asset-cache", "refresh"]
        cli.execute(cli.parser().parse_args(args))
        self.assertEqual(json.loads(self.run.call_args.kwargs["input"]), dict(
            AUTH, file=str(self.file), ids=[3, 4, 5, 6, 8, 9, 10, 11], asset_limit=8, asset_scope="place",
            asset_paths=["StarterGui.NewMenu"], asset_rest="skip", asset_bytes=2**31, asset_cache="refresh"))
        with self.assertRaisesRegex(ValueError, "asset_limit"):
            play_assets.selection(self.root, dict(options, asset_limit=7))
        mcp.play_hints(report)
        self.assertIn("from_run", str(report["hints"]))
        with self.assertRaises(ValueError):
            play_assets.selection(self.root, {"from_run": report["asset_failure_run"]})
        log = self.root / ".studio-workflow" / "asset-failures" / (report["asset_failure_run"] + ".json")
        log.write_bytes(log.read_bytes().replace(b"outside", b"timeout"))
        with self.assertRaises(ValueError):
            play_assets.selection(self.root, options)

    def test_final_refusals_never_start_a_seed_or_fetch_a_saved_source(self):
        reasons = ("outside", "not_selected", "http_403", "cached: HTTP 403", "HTTP 401", "cached_http_404",
                   "forbidden", "invalid", "empty", "redirect", "unknown", "other", "HTTP 501")
        report = dict(asset_failures=[{"id": n, "reason": why} for n, why in enumerate(reasons, 1)],
                      asset_failures_truncated=False, assets_failed_why={"HTTP 403": 1}, asset_retry_count=100)
        area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        play_assets.collect(report, None, captures=area)
        self.assertEqual(report["asset_retry_count"], 0)
        mcp.play_hints(report)
        self.assertNotIn("from_run", str(report["hints"]))
        with mock.patch.object(mcp, "play_place") as resolve, self.assertRaisesRegex(mcp.ToolError, "recoverable"):
            mcp.tool_seed_assets(SimpleNamespace(root=self.root),
                                 dict(AUTH, source="saved", from_run=report["asset_failure_run"]))
        resolve.assert_not_called()
        self.run.assert_not_called()

    def test_pending_assets_share_the_limit_and_stay_out_of_completed_tier_counts(self):
        result = response()
        result["asset_scope"] = dict(static=3, asked=1, outside=0, time_limit=0, byte_limit=0, mode="on_demand")
        result["asset_report"]["pending"] = 2
        result["player"] = {"from": "default", "user_id": -1}
        playtest._asset_report(dict(AUTH, **OPTIONS), result)
        self.assertEqual(result["asset_summary"],
                         "Assets · 3 requested · 1 ready · 2 pending · 0 refused · main reason pending.")
        for count in (-1, 3, True):
            result["asset_report"]["pending"] = count
            with self.assertRaises((ValueError, RuntimeError)):
                playtest._asset_access(result, request=OPTIONS)

    def test_runtime_references_share_the_limit_and_cannot_enter_a_seed(self):
        report = response()
        report["asset_scope"] = dict(static=0, runtime=1, asked=1, outside=0,
                                     time_limit=0, byte_limit=0, mode="on_demand")
        options = dict(OPTIONS, asset_rest="lazy", asset_limit=1)
        self.assertEqual(playtest._asset_access(report, request=options)["authorized"], 1)
        for count in (True, -1, 0, 2):
            report["asset_scope"]["runtime"] = count
            with self.assertRaises(RuntimeError):
                playtest._asset_access(report, request=options)
        report["asset_scope"]["runtime"] = 1
        with self.assertRaises(RuntimeError):
            playtest._asset_access(report, request=OPTIONS)
        report["asset_scope"]["mode"] = "batch"
        with self.assertRaises(RuntimeError):
            playtest._asset_access(report, request=options, seed=True)

    def test_limited_scope_requires_the_live_static_limit_and_warns(self):
        report = response()
        report["asset_scope"] = dict(static=1, limited=True, asked=1, outside=0,
                                     time_limit=0, byte_limit=0, mode="on_demand")
        playtest._asset_access(report, request=dict(OPTIONS, asset_limit=1))
        self.assertIn("asset_limit", report["asset_note"])
        with self.assertRaises(RuntimeError):
            playtest._asset_access(report, request=dict(OPTIONS, asset_limit=2))

    def test_complete_failure_details_are_checked_redacted_and_kept_out_of_previews(self):
        result = response()
        report = result["asset_report"]
        result["asset_access"].update(total=3, failed=2, reasons={"http_403": {"count": 2}})
        report["by_tier"]["lazy"].update(asked=2, failed=2)
        report["failed"] = [{"id": 5, "where": "Map.Arch", "reason": "http_403", "kind": "union"}]
        report["failed_truncated"] = True
        detail = {"id": 6, "related_id": 7, "where": "token", "reason": "http_403", "kind": "clothing", "tier": "lazy"}
        report["additional_failures"] = [detail]
        play_assets.validate_report(result, 2**31)
        self.assertEqual(detail["where"], "(redacted)")
        self.assertNotIn("additional_failures", play_assets.short_report(result["asset_report"]))
        self.assertEqual(result["asset_report"]["additional_failures"], [detail])
        for bad in ({"id": 5}, {"url": "private"}, {"related_id": False}, {"reason": "invalid"}, {"where": ""}):
            result["asset_report"]["additional_failures"] = [dict(detail, **bad)]
            with self.assertRaises(ValueError):
                play_assets.validate_report(result, 2**31)

    def test_failure_details_are_local_even_for_short_mcp_previews_and_report_pages(self):
        area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        detail = {"id": 49, "reason": "outside", "where": "Workspace.PrivateInstance"}
        report = response()
        report["asset_report"]["additional_failures"] = [detail]
        report.update(asset_failures=[{"id": 49, "reason": "outside"}], asset_failures_truncated=False)
        play_assets.validate_report(report, 2**31)
        play_assets.collect(report, None, captures=area)
        self.assertNotIn("additional_failures", report["asset_report"])
        for view in (report, play_assets.short_report(report["asset_report"]), mcp.play_preview(report)):
            self.assertNotIn("PrivateInstance", json.dumps(view))
        job = SimpleNamespace(cancelled=False, error=None, result=report, report_json=None,
                              root=self.root, isolated=False)
        report["padding"] = "x" * mcp.MAX_OUTPUT
        with mock.patch.dict(mcp.PLAYS, {"local": job}), mock.patch.object(mcp, "once_per_session"):
            preview = mcp.take_play_answer("local", job, True, None)
            self.assertTrue(preview["truncated"])
            self.assertNotIn("PrivateInstance", json.dumps(preview))
            offset = preview["next_offset"]
            while offset is not None:
                page = mcp.take_play_answer("local", job, True, offset)
                self.assertNotIn("PrivateInstance", page["report_json"])
                offset = page["next_offset"]
        run = report["asset_failure_run"]
        log = self.root / ".studio-workflow" / "asset-failures" / (run + ".json")
        self.assertEqual(json.loads(log.read_bytes())["asset_details"], [detail])
        with self.assertRaisesRegex(ValueError, "no recoverable"):
            play_assets.selection(self.root, dict(AUTH, from_run=run))
        log.write_bytes(log.read_bytes().replace(b"PrivateInstance", b"Different"))
        with self.assertRaisesRegex(ValueError, "intact"):
            play_assets.selection(self.root, dict(AUTH, from_run=run))

    def test_budget_and_report_must_match(self):
        for bad in ({"budget_bytes": 1}, {"used_bytes": False}, {"used_bytes": 2**31 + 1},
                    {"cache_hits": 0}, {"failed": [{"id": 1, "reason": "private"}]},
                    {"cache_bytes": True}, {"cache": "unknown"}, {"cache_evicted": -1}, {"failed_truncated": 0},
                    {"selection": {"instances": 1, "scripts": 1, "followed_modules": 513}},
                    {"place_context": {"asked": 1, "authorized": 2}}, {"reserve_bytes": 2**31 + 1},
                    {"by_tier": {"skipped": True}}, {"by_tier": {"visible": 5}}, {"by_tier": {"other": 0}}):
            report = response()
            report["asset_report"].update(bad)
            with self.assertRaises(ValueError):
                playtest._asset_access(report, request=OPTIONS)
        with self.assertRaises(RuntimeError):
            playtest._asset_access(response())

    def test_plain_play_keeps_the_terminal_account_error_and_safe_report_fields(self):
        for error in ("asset_auth: HTTP 401, Studio session no longer verified", "private message"):
            report = dict(response(), ok=False, error=error, player={"from": "default", "user_id": -1})
            report["asset_report"]["extra"] = "private message"
            self.run.return_value = reply(report, 1)
            result = playtest.play_test(dict(AUTH, file=str(self.file), **OPTIONS))
            self.assertFalse(result["ok"])
            self.assertEqual(result["asset_report"], response()["asset_report"])
            self.assertNotIn("private message", str(result))
            if error.startswith("asset_auth:"):
                self.assertEqual(result["error"], error)

    def test_partial_seed_preserves_tiers_and_distinct_reasons(self):
        report = dict(response(), seed_assets=True, ok=False)
        failures = ("http_403", "timeout", "time_limit", "byte_limit")
        reasons = {reason: {"count": 1, "samples": [{"id": n, "kind": "texture", "stage": "permission"}],
                            "truncated": False} for n, reason in enumerate(failures, 1)}
        report["asset_access"].update(failed=4, total=5, complete=False, reasons=reasons)
        report["asset_scope"] = dict(static=6, asked=5, outside=1, time_limit=1, byte_limit=1, mode="batch")
        tiers = report["asset_report"]["by_tier"]
        tiers["paths"].update(failed=4, asked=5)
        tiers["skipped"] = 1
        report["asset_report"]["failed"] = [
            {"id": n, "reason": reason, "kind": "texture", "tier": "paths", "where": "StarterGui.Menu.Icon"}
            for n, reason in enumerate(failures, 1)]
        report.update(asset_failures=[{"id": n, "reason": reason}
                                      for n, reason in enumerate((*failures, "outside", "not_selected"), 1)],
                      asset_failures_truncated=False)
        self.run.side_effect = [reply({"error": "seed_assets requires only file and asset_auth studio"}, 1),
                                reply(report)]
        result = playtest.seed_assets(dict(AUTH, file=str(self.file), **OPTIONS))
        self.assertEqual(result["asset_retry_count"], 3)
        self.assertNotIn("asset_failures", result)
        self.assertEqual(result["asset_report"], report["asset_report"])
        self.assertEqual(result["asset_access"]["scope"], "place")
        mcp.play_hints(result)
        for text in ("time_limit", "byte_limit", "timed out", "403 for 1", "outside", "not_selected"):
            self.assertIn(text, str(result["hints"]))
        self.assertNotIn("from_run", str(result["hints"]))
        self.assertEqual(mcp.refused_assets({"assets_failed_why": {"unrelated 403": 1}}), {"401": 0, "403": 0})

    def test_seed_error_does_not_echo_arbitrary_native_details(self):
        for prefix in ("asset_paths: ", "asset_auth: HTTP 403, ", "seed_assets: "):
            self.run.side_effect = [reply({"error": "seed_assets requires only file and asset_auth studio"}, 1),
                                    reply({"error": prefix + "https://example.invalid/private"}, 1)]
            with self.assertRaises(ValueError) as caught:
                playtest.seed_assets(dict(AUTH, file=str(self.file)))
            self.assertNotIn("example.invalid", str(caught.exception))
            if "403" in prefix:
                self.assertIn("403", str(caught.exception))

    def test_capture_keeps_final_error_and_gaps_without_perf(self):
        folder = playtest.CaptureArea(self.root / ".studio-workflow" / "captures").new_run()
        missing = [{"id": n, "where": "PlayerGui.Icon", "reason": "outside"} for n in (11, 12, 13, 14)]
        shot = {"missing_visible": missing, "waited_ms": 30, "wait_timed_out": True, "viewport_frames_not_rendered": 2}
        report = dict(response(), ok=False, error="asset_auth: Studio account could not be verified",
                      player={"from": "default", "user_id": -1}, stopped="steps done", steps=[{"ok": True, "i": 1}],
                      visual={"frames": 1, "captures": [shot], "first_frame_complete": False})
        self.run.return_value = reply(report, 1)
        result = playtest.play_test(dict(AUTH, file=str(self.file), capture_dir=str(folder),
                                         steps=[{"capture": {"wait_assets": True}}], **OPTIONS))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], report["error"])
        self.assertEqual(result["visual"]["captures"][0], shot)
        self.assertIn("13 (outside)", result["asset_note"])
        self.assertNotIn("14", result["asset_note"])
        for name in ("ViewportFrame", "GetAssetFetchStatus", "IsLoaded"):
            self.assertIn(name, str(result["engine_gaps"]))
        mcp.play_hints(result)
        self.assertNotIn("wait_assets=true", str(result["hints"]))
        self.assertEqual(json.loads(Path(result["log"]).read_text(encoding="utf-8"))["error"], result["error"])

    def test_long_capture_without_perf_keeps_per_frame_diagnostics_and_private_log(self):
        folder = playtest.CaptureArea(self.root / ".studio-workflow" / "captures").new_run()
        missing = [{"id": i, "where": "PlayerGui.Image", "reason": "pending"} for i in range(1, 36)]
        missing[0]["where"] = "https://example.invalid/private"
        shots = [{"frame": i, "missing_visible": missing if i == 1 else [], "waited_ms": i,
                  "wait_timed_out": i == 1, "viewport_frames_not_rendered": i} for i in range(1, 10)]
        report = dict(response(), player={"from": "default", "user_id": -1}, stopped="steps done",
                      visual={"frames": 9, "captures": shots}, steps=[{"ok": True, "i": 1}])
        self.run.return_value = reply(report)
        result = playtest.play_test(dict(AUTH, file=str(self.file), capture_dir=str(folder),
                                         steps=[{"capture": {"wait_assets": True}}], **OPTIONS))
        self.assertNotIn("perf", result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["visual"]["captures_omitted"], 7)
        first, last = result["visual"]["captures"]
        self.assertEqual(first["missing_visible_omitted"], 32)
        self.assertEqual(first["missing_visible"][0]["where"], "(redacted)")
        self.assertEqual(last, shots[-1])
        self.assertEqual(result["asset_report"], response()["asset_report"])
        self.assertIn("3 (pending)", result["asset_note"])
        preview = mcp.play_preview(result)
        self.assertEqual(preview["visual"]["missing_visible"], first["missing_visible"])
        self.assertIn("ViewportFrame", str(preview["engine_gaps"]))
        log = json.loads(Path(result["log"]).read_bytes())
        self.assertNotIn("example.invalid", str(log))
        self.assertEqual(len(log["visual"]["captures"][0]["missing_visible"]), 32)
        self.assertEqual(len(log["visual"]["captures"]), 9)

    def test_viewport_peak_survives_capture_compaction_and_paging_independently_of_perf(self):
        omitted = [{"class": "ViewportFrame", "visible": 3}]
        shots = [{"frame": i, "viewport_frames": 4, "viewport_frames_not_rendered": 3 if i == 4 else 1}
                 for i in range(1, 10)]
        for mode, perf in (("edit", False), ("play", False), ("play", True)):
            with self.subTest(mode=mode, perf=perf):
                folder = playtest.CaptureArea(self.root / ".studio-workflow" / "captures").new_run()
                total = 0 if mode == "edit" else 2
                gaps = {"total": total, "not_rendered": omitted}
                native = {"ok": True, "stopped": "steps done", "engine_gaps": gaps,
                          "visual": {"mode": mode, "frames": 9, "captures": shots}}
                if mode == "play":
                    gaps["items"] = [{"member": "fixture" * 300}]
                    native["steps"] = [{"i": 1, "ok": True, "times": 9}]
                if perf:
                    native["perf"] = {"schema": 1, "frames": 60, "metrics": {"wall_ms": 12},
                                      "estimated": [], "scripts": [], "gap_signature": "0123456789abcdef"}
                self.run.return_value = reply(native)
                result = playtest.play_test(dict(file=str(self.file), mode=mode, perf=perf, capture_dir=str(folder),
                                                 steps=[{"capture": {"focus": "Workspace.Part"}, "times": 9}]))
                full = json.loads(Path(result["log"]).read_bytes())
                self.assertTrue(result["ok"])
                self.assertEqual(full["visual"]["captures"], shots)
                self.assertEqual(result["visual"]["captures"], [shots[0], shots[-1]])
                self.assertEqual(result.get("perf"), native.get("perf"))
                self.assertEqual(full.get("perf"), native.get("perf"))
                self.assertEqual(full["engine_gaps"].get("items"), gaps.get("items"))
                for summary in (full, result, mcp.play_preview(result), mcp.play_preview(full)):
                    projected = summary["engine_gaps"]
                    self.assertEqual(projected["total"], total)
                    self.assertEqual(projected["not_rendered"], omitted)
                    if summary is not full:
                        self.assertNotIn("items", projected)
                    self.assertIn("3 visible ViewportFrames", projected["capture"][0])
                    self.assertEqual(summary["visual"]["viewport_frames_not_rendered"], 3)

    def test_viewport_gap_projection_is_bounded_and_never_relays_untrusted_notes(self):
        valid = {"class": "ViewportFrame", "visible": 1}
        invalid = [None, valid, [], [valid, valid], [dict(valid, source="private")],
                   [{"class": "private", "visible": 1}]]
        invalid.extend([dict(valid, visible=n)] for n in (True, 0, -1, 2**32, "1", 1.0))
        for rows in invalid:
            report = {"engine_gaps": {"total": 7, "not_rendered": rows, "capture": ["private"]}}
            with self.subTest(rows=rows):
                with self.assertRaisesRegex(ValueError, "not_rendered"):
                    playtest._asset_report({}, report)
                self.assertEqual(mcp.play_preview(report), {"engine_gaps": {"total": 7}})
        gaps = {"total": 0, "not_rendered": [valid], "capture": [{"private": True}], "other": "private"}
        self.assertEqual(mcp.play_preview({"engine_gaps": gaps})["engine_gaps"],
                         {"total": 0, "not_rendered": [valid]})
        with self.assertRaisesRegex(ValueError, "not_rendered"):
            play_assets.capture_details({"engine_gaps": gaps}, {"captures": [{"viewport_frames_not_rendered": 2}]}, {})
        invalid_visual = {"viewport_frames_not_rendered": "private", "first_frame_complete": {},
                          "waited_ms": True, "wait_timed_out": 1}
        self.assertNotIn("visual", mcp.play_preview({"visual": invalid_visual}))

    def test_older_and_partial_viewport_diagnostics_preserve_only_known_counts(self):
        rows = [{"class": "ViewportFrame", "visible": 1}]
        for source, shots in (({}, [{"viewport_frames_not_rendered": 1}]), ({"not_rendered": rows}, [])):
            report = {"engine_gaps": source, "visual": {"captures": shots}}
            playtest._asset_report({}, report)
            summary = mcp.play_preview(report)
            self.assertEqual(summary["engine_gaps"]["not_rendered"], rows)
            self.assertNotIn("total", summary["engine_gaps"])
            self.assertEqual(summary["visual"]["viewport_frames_not_rendered"], 1)
        drawn = {"viewport_frames": 2, "viewport_frames_not_rendered": 0}
        report = {"engine_gaps": {"total": 0}, "visual": {"captures": [drawn]}}
        playtest._asset_report({}, report)
        self.assertEqual(report["engine_gaps"], {"total": 0})

    def test_wait_diagnostic_follows_first_video_frame_even_when_sampled_out(self):
        png = {"frame": 1, "waited_ms": 123, "wait_timed_out": True}
        frames = [dict(frame=i + 1, video_index=i, video_step=2) for i in range(1, 10)]
        frames[0].update(waited_ms=0, wait_timed_out=False)
        visual = {"video_requested": 9, "first_frame_complete": False, "captures": [png, *frames]}
        request = {"steps": [{"capture": {"wait_assets": True}},
                             {"capture": {"video": True, "wait_assets": 0.5}, "times": 9}]}
        play_assets.capture_details({}, visual, request)
        report = {"visual": playtest._short_visual(visual, self.root)}
        self.assertEqual(report["visual"]["captures"], [png, frames[-1]])
        for brief in (visual, report["visual"], mcp.play_preview(report)["visual"]):
            self.assertIs(brief["wait_assets_requested"], True)
            self.assertEqual(brief["waited_ms"], 0)
            self.assertIs(brief["wait_timed_out"], False)
        mcp.play_hints(report)
        self.assertNotIn("wait_assets=true", str(report["hints"]))

    def test_wait_on_png_or_later_video_frame_does_not_apply_to_first_video_frame(self):
        request = {"steps": [{"capture": {"wait_assets": True}}, {"capture": {"video": True}},
                             {"capture": {"video": True, "wait_assets": True}}]}
        for first in ([], [{"video_index": 1}], [{"video_index": True, "waited_ms": 20}]):
            visual = {"video_requested": 2, "first_frame_complete": False,
                      "captures": [{"waited_ms": 11, "wait_timed_out": True}, *first,
                                   {"video_index": 2, "waited_ms": 1}]}
            report = {"visual": visual}
            play_assets.capture_details(report, visual, request)
            self.assertFalse({"wait_assets_requested", "waited_ms", "wait_timed_out"} & visual.keys())
            mcp.play_hints(report)
            self.assertIn("wait_assets=true", str(report["hints"]))

    def test_zero_wait_or_false_timeout_alone_counts_and_old_frames_use_request(self):
        for fields in ({"waited_ms": 0}, {"wait_timed_out": False}):
            clip = {"video_requested": 1, "captures": [{}, dict(fields, video_index=1)]}
            for details in (fields, {"captures": [fields]}, clip):
                report = {"visual": dict(details, first_frame_complete=False)}
                mcp.play_hints(report)
                self.assertIn("after waiting", str(report["hints"]))
                self.assertNotIn("wait_assets=true", str(report["hints"]))
        visual = {"video_requested": 1, "captures": [{}, {"video_index": 1}], "first_frame_complete": False}
        report = {"visual": visual}
        steps = [{"capture": True}, {"capture": {"video": True, "wait_assets": True}}]
        play_assets.capture_details(report, visual, {"steps": steps})
        mcp.play_hints(report)
        self.assertNotIn("wait_assets=true", str(report["hints"]))
        self.assertNotIn("waited_ms", visual)

    def test_capture_diagnostics_are_typed_and_legacy_frames_stay_unknown(self):
        for item in ({"waited_ms": True}, {"wait_timed_out": 1}, {"viewport_frames_not_rendered": -1},
                     {"viewport_frames": True}, {"viewport_frames": 2**32},
                     {"missing_ui": 1}, {"missing_ui": [self.ui_row()] * 33}, {"missing_ui_omitted": True},
                     {"missing_ui": [self.ui_row(kind="mesh")]}, {"missing_ui": [self.ui_row(others=-1)]},
                     {"missing_ui": [self.ui_row(others=True)]}, {"missing_ui": [self.ui_row(reason=None)]},
                     {"missing_ui": [self.ui_row(asked="a\nb")]}, {"missing_ui": [self.ui_row(where="x" * 257)]},
                     {"missing_ui": [self.ui_row(url="x")]}, {"missing_ui": [{"kind": "image"}]},
                     {"missing_visible": [{"id": 1, "where": "Hud", "reason": "arbitrary"}]},
                     {"missing_visible": [{"id": 1, "where": "Hud", "reason": "pending", "source": "private"}]}):
            with self.subTest(item=item), self.assertRaises(ValueError):
                play_assets.capture_details({}, {"captures": [item]}, {})
        old = {"captures": [{"frame": 1}]}
        play_assets.capture_details({}, old, {})
        self.assertEqual(old, {"captures": [{"frame": 1}]})

    @staticmethod
    def ui_row(**changes):
        return {"kind": "image", "asked": "rbxthumb://type=AvatarHeadShot&id=7&w=150&h=150", "screen": "PlayerGui.Hud",
                "where": "PlayerGui.Hud.Face", "reason": "HTTP 429", **changes}

    def test_what_the_interface_lacks_is_told_and_fails_nothing(self):
        font = self.ui_row(kind="font", asked="rbxassetid://9 700 italic", drawn="SourceSansPro-Bold", others=3)
        private = self.ui_row(asked="https://example.invalid/a?key=1", where="Hud.token", reason="cookie refused")
        shot = {"missing_ui": [self.ui_row(), font, private], "missing_ui_omitted": 2}
        report, visual = {}, {"captures": [shot]}
        play_assets.capture_details(report, visual, {})
        self.assertEqual(shot["missing_ui"][:2], [self.ui_row(), dict(font)])
        self.assertEqual(shot["missing_ui"][2], self.ui_row(asked="(redacted)", where="(redacted)", reason="unknown"))
        self.assertNotIn("render_incomplete", visual)
        self.assertEqual(report, {})

    def told(self, **changes):
        shot = {"missing_ui": [self.ui_row(**changes)]}
        play_assets.capture_details({}, {"captures": [shot]}, {})
        return shot["missing_ui"][0]

    def test_the_interface_rows_keep_only_text_known_to_be_public(self):
        long = "a1" * 16
        public = {
            "asked": ["15", "rbxassetid://15", "rbxassetid://15 (other text omitted)", "rbxassetid://9 700 italic",
                      "rbxthumb://type=AvatarHeadShot&id=11&id=12", "rbxthumb://id=7&w=150&h=150&filters=circular",
                      "rbxthumb://type=Avatar&id=7 (other text omitted)", "rbxasset://textures/ui/face.PNG",
                      "rbxasset://fonts/families/Arial.json 400", "a web address", "a web address 400 italic",
                      "(redacted) 400", "an EditableImage"],
            "reason": sorted(play_assets.UI_REASONS) + ["HTTP 429", "cached: HTTP 403", "timeout", "outside", "unknown"],
            "drawn": ["its public thumbnail", "a plain bar", "SourceSansPro-Bold", "rbxassetid://9", "(redacted)"],
            "where": ["PlayerGui.Hud.Row (2), new!", "PlayerGui.Loja épica.(redacted).Face", "PlayerGui",
                      "PlayerGui.Hud.v1.2 Panel.icon.png", "PlayerGui.Api.Key"],
        }
        for key, texts in public.items():
            for text in texts:
                with self.subTest(key=key, text=text):
                    self.assertEqual(self.told(**{key: text})[key], text)
        private = {
            "asked": ["//cdn.example.invalid/clip?signature=MARK", "https://example.invalid/clip?sig=MARK",
                      "cdn.example.invalid/face.png?key=MARK", "picture MARK", "rbxassetid://MARK",
                      "rbxassetid://15?signature=MARK", "rbxthumb://type=Avatar&id=7&signature=MARK",
                      "rbxthumb://type=MARK&id=7", "rbxthumb://type=Avatar&id=7MARK", "rbxasset://MARK",
                      "rbxasset://textures/ui/face.png?sig=MARK", f"rbxasset://textures/{long}.png",
                      "//example.invalid/family.json?sig=MARK 400", "see rbxassetid://15 MARK"],
            "drawn": ["//example.invalid/?sig=MARK", "Arial.ttf?sig=MARK", long, ""],
        }
        for key, texts in private.items():
            for text in texts:
                with self.subTest(key=key, text=text):
                    self.assertEqual(self.told(**{key: text})[key], "(redacted)")
        for text in ("MARK", "failed at //example.invalid/?sig=MARK", 'there is no font family "MARK"', "HTTP 403 MARK"):
            with self.subTest(reason=text):
                self.assertEqual(self.told(reason=text)["reason"], "unknown")

    PRIVATE_NAMES = ("clip?signature=v1.MARK", "?signature=v1.MARK", "clip.mp4?MARK", "clip.mp4?v1.MARK", "Bearer MARK",
                     "Bearer v1.MARK", "bearer.MARK", "signature v1.MARK", "a.b=c.MARK", "clip?signature=MARK",
                     "https://example.invalid/clip.MARK", "//cdn/clip?MARK", "https:MARK", "MARK@host", "MARK api_key",
                     "MARK." + "a1" * 16)

    def test_a_path_with_a_sign_of_an_address_or_a_key_is_hidden_whole(self):
        for name in self.PRIVATE_NAMES:
            for key in ("screen", "where"):
                with self.subTest(key=key, name=name):
                    row = self.told(**{key: f"PlayerGui.{name}.Face"})
                    self.assertEqual(row, self.ui_row(**{key: "(redacted)"}))

    def test_no_marked_text_of_the_interface_reaches_the_short_report_or_the_client(self):
        mark = "//example.invalid/clip?signature=MARK"
        rows = [self.ui_row(kind="video", asked=mark, screen=mark, where=mark, reason=mark, drawn=mark)]
        rows += [self.ui_row(screen=f"PlayerGui.{name}", where=f"PlayerGui.{name}.Face")
                 for name in self.PRIVATE_NAMES]
        for row in rows:
            with self.subTest(row=row):
                shots = [{"frame": n, **({"missing_ui": [dict(row)]} if n == 1 else {})} for n in range(1, 10)]
                visual = {"captures": shots}
                play_assets.capture_details({}, visual, {})
                short = playtest._short_visual(visual, "captures")
                preview = mcp.play_preview({"ok": True, "visual": short})
                self.assertEqual(preview["visual"]["missing_ui"], shots[0]["missing_ui"])
                told = shots[0]["missing_ui"][0]
                self.assertEqual((told["screen"], told["where"]), ("(redacted)", "(redacted)"))
                for report in (visual, short, preview):
                    self.assertNotIn("MARK", json.dumps(report))

    def test_a_long_capture_keeps_the_first_rows_of_what_the_interface_lacks(self):
        rows = [self.ui_row(where=f"PlayerGui.Hud.Face{n}") for n in range(5)]
        shots = [{"frame": n, "missing_ui": rows, "missing_ui_omitted": 1} if n == 1 else {"frame": n} for n in range(1, 10)]
        short = playtest._short_visual({"captures": shots}, "captures")
        self.assertEqual(short["captures"][0]["missing_ui"], rows[:3])
        self.assertEqual(short["captures"][0]["missing_ui_omitted"], 3)
        self.assertEqual(short["missing"]["missing_ui"], {"frames": 1, "samples": []})
        self.assertNotIn("missing_ui", short["captures"][1])
        self.assertEqual(mcp.play_preview({"ok": True, "visual": short})["visual"]["missing_ui"], rows[:3])

    def test_paged_asset_summary_keeps_budget_and_omits_large_samples(self):
        report = response()
        details = report["asset_report"]
        details["failed"] = [{"id": i, "where": "Hud." + "s" * 130, "reason": "timeout",
                              "tier": "paths", "kind": "texture"} for i in range(1, 33)]
        short = play_assets.short_report(details)
        self.assertEqual(len(short["failed"]), 8)
        self.assertTrue(short["failed_truncated"])
        brief = mcp.play_preview(report)["asset_report"]
        self.assertTrue(brief["failed_truncated"])
        self.assertEqual(brief["failed"], [])
        self.assertEqual(brief["by_tier"], details["by_tier"])
        self.assertEqual(len(details["failed"]), 32)


class Observer(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"demo": {"place_id": 1}}}):
            self.game = mcp.Game(root)
        self.live = {"state": "live", "pid": 2, "bridge_error": "bridge_unreachable", "api_port": 1}
        self.enterContext(mock.patch.object(self.game, "observer_status", return_value=self.live))
        self.enterContext(mock.patch.object(mcp, "observer_build_age", return_value=None))

    def test_connect_restores_only_bridge(self):
        with (mock.patch.object(self.game, "bridge_alive", return_value=False),
              mock.patch.object(self.game, "ensure_bridge", return_value=True) as ensure,
              mock.patch.object(mcp, "hold_lease", return_value=2), mock.patch.object(mcp, "spawn") as spawn):
            result = mcp.tool_connect(self.game, {})
            ensure.assert_called_once_with()
            spawn.assert_not_called()
            self.assertTrue(result["already_running"])
            self.assertTrue(result["bridge_started"])

    def test_bridge_error_never_queues_a_write(self):
        with mock.patch.object(mcp, "loopback_opener") as opener:
            with self.assertRaisesRegex(mcp.ToolError, "bridge_error.*0 ms.*connect"):
                self.game.live("demo", "set")
            opener.assert_not_called()

    def test_observer_transport_cannot_forward_requests(self):
        with mock.patch.object(mcp.urllib.request, "build_opener") as build:
            mcp.loopback_opener.__wrapped__()
        proxy, redirects = build.call_args.args
        self.assertEqual(proxy.proxies, {})
        self.assertIsInstance(redirects, mcp.urllib.request.HTTPRedirectHandler)
        self.assertIsNone(redirects.redirect_request(None, None, 302, "", {}, "http://invalid.example/"))

    def test_startup_diagnostic_is_read_only(self):
        launcher = {"warning": "Different version", "version": "old"}
        with (mock.patch.object(self.game, "bridge_health", return_value=None),
              mock.patch.object(self.game, "version_warnings", return_value=[]),
              mock.patch.object(installation, "startup_status", return_value=launcher),
              mock.patch.object(play_video, "encoder_status", return_value={"found": True}),
              mock.patch.object(binaries, "binary_status", return_value={}),
              mock.patch.object(mcp, "spawn") as spawn):
            status = mcp.tool_status(self.game, {})
            self.assertEqual(status["startup"], launcher)
            self.assertIn(launcher["warning"], status["warnings"])
            spawn.assert_not_called()


class OfflineReads(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(mcp, "read_config", return_value={"places": {"demo": {"place_id": 1}}}):
            self.game = mcp.Game(root)
        self.record = dict(state="live", alias="demo", place_id=1, pid=2, started=100, exe="observer",
                           api_port=43210, offline_reads=True, bridge_error="bridge_unreachable")
        self.enterContext(mock.patch.object(mcp, "read_observer_record", side_effect=lambda path: dict(self.record)))
        self.identity = self.enterContext(mock.patch.object(mcp, "process_identity", return_value=("observer", 100)))
        self.enterContext(mock.patch.dict(mcp.LIVE_EDITS, clear=True))
        self.key = self.enterContext(mock.patch.object(self.game, "key", return_value="synthetic"))
        self.restore = self.enterContext(mock.patch.object(self.game, "ensure_bridge"))
        self.health = self.enterContext(mock.patch.object(self.game, "bridge_health", return_value=None))
        self.opener = self.enterContext(mock.patch.object(mcp, "loopback_opener"))
        self.send = self.opener.return_value.open
        self.response = self.send.return_value.__enter__.return_value
        self.response.read.return_value = b'{"ok":true}'

    def assert_not_queued(self):
        self.key.assert_not_called()
        self.opener.assert_not_called()
        self.restore.assert_not_called()
        self.assertEqual(mcp.LIVE_EDITS, {})

    def test_local_requests_match_the_observer_allowlist(self):
        cases = (("explorer", {"path": "Workspace"}, {"op": "tree", "path": "Workspace"}),
                 ("get_instance", {"path": "Workspace"}, {"op": "get", "path": "Workspace"}),
                 ("find_instances", {"name": "Part"}, {"op": "find", "name": "Part"}),
                 ("undo", {"action": "history"}, {"op": "history"}),
                 ("live_luau", {"code": "return 1", "read_only": True},
                  {"op": "run", "code": "return 1", "read_only": True}))
        for tool, arguments, body in cases:
            with self.subTest(tool=tool):
                expected = {"ok": True, "read_only": True} if body["op"] == "run" else {"ok": True}
                self.response.read.return_value = json.dumps(expected).encode()
                answer = mcp.call_tool(self.game, tool, arguments)
                self.assertEqual(answer.pop("source"), "observer")
                self.assertEqual(answer.pop("age_seconds", 0), 0)
                self.assertEqual(answer, expected)
                request = self.send.call_args.args[0]
                self.assertEqual(request.full_url, "http://127.0.0.1:43210/")
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.get_header("X-studio-workflow-key"), "synthetic")
                self.assertEqual(json.loads(request.data), body)
        self.assertEqual(self.identity.call_count, len(cases))
        self.assertEqual(self.send.call_count, len(cases))
        self.restore.assert_not_called()
        self.assertEqual(mcp.LIVE_EDITS, {})

    def test_neither_read_only_nor_confirmation_authorizes_an_offline_write(self):
        for op in ("set", "create", "delete", "undo", "redo", "export", "unknown"):
            with self.subTest(op=op), self.assertRaisesRegex(mcp.ToolError, "bridge_error.*0 ms"):
                self.game.live("demo", op, read_only=True)
        for tool, args in (("delete_instance", {"path": "Workspace.Part", "confirm": True}),
                           ("undo", {}), ("undo", {"action": "redo"}),
                           ("live_luau", {"code": "return 1", "confirm": True})):
            with self.subTest(tool=tool), self.assertRaisesRegex(mcp.ToolError, "bridge_error.*0 ms"):
                mcp.call_tool(self.game, tool, args)
        with self.assertRaises(mcp.ToolError):
            self.game.live("demo", "tree", op="delete")
        self.assert_not_queued()

    def test_run_needs_literal_true_even_with_confirmation(self):
        with self.assertRaisesRegex(mcp.ToolError, "bridge_error"):
            self.game.live("demo", "run")
        for flag in (None, False, 0, 1, "true", [], {}):
            with self.subTest(flag=flag):
                with self.assertRaisesRegex(mcp.ToolError, "bridge_error"):
                    self.game.live("demo", "run", read_only=flag)
                with self.assertRaises(mcp.ToolError):
                    mcp.call_tool(self.game, "live_luau", {"code": "return 1", "confirm": True, "read_only": flag})
        self.assert_not_queued()

    def test_legacy_or_invalid_capability_fails_closed(self):
        del self.record["offline_reads"]
        for override in [{}] + [{"offline_reads": flag} for flag in (None, False, 1, "true", [True])]:
            with self.subTest(override=override), mock.patch.dict(self.record, override):
                self.assertFalse(mcp.summarize_observer(self.record).get("offline_reads"))
                for op in ("tree", "run"):
                    with self.assertRaisesRegex(mcp.ToolError, "bridge_error.*0 ms"):
                        self.game.live("demo", op, read_only=True)
        self.assert_not_queued()

    def test_live_identity_and_loopback_port_are_still_required(self):
        for changes in (dict(alias="elsewhere"), dict(place_id=2), dict(pid=True), dict(exe="other"),
                        dict(started=50), dict(state="joining"), dict(state="stopped")):
            with self.subTest(changes=changes), mock.patch.dict(self.record, changes), self.assertRaises(mcp.ToolError):
                self.game.live("demo", "get")
        for port in (None, False, True, 0, -1, 65536, 1.0, "123", "1@invalid.example"):
            with self.subTest(port=port), mock.patch.dict(self.record, api_port=port):
                self.assertFalse(mcp.summarize_observer(self.record)["offline_reads"])
                with self.assertRaisesRegex(mcp.ToolError, "instance API"):
                    self.game.live("demo", "find")
        self.assert_not_queued()

    def test_local_read_does_not_restore_sync_or_unblock_writes(self):
        self.game.live("demo", "tree")
        with (mock.patch.object(self.game, "version_warnings", return_value=[]),
              mock.patch.object(mcp, "observer_build_age", return_value=None),
              mock.patch.object(installation, "startup_status", return_value={}),
              mock.patch.object(play_video, "encoder_status", return_value={"found": True}),
              mock.patch.object(binaries, "binary_status", return_value={}),
              mock.patch.object(self.game, "cli", return_value={"demo": {"state": "play"}})):
            status = mcp.tool_status(self.game, {})
            place = status["places"]["demo"]
            self.assertFalse(status["bridge_running"])
            self.assertIsNone(place["sync"])
            self.assertIs(place["observer"]["offline_reads"], True)
            self.assertEqual(place["observer"]["bridge_error"], "bridge_unreachable")
            self.assertIn("read_only=true", place["next"])
            self.health.return_value = {}
            place = mcp.tool_status(self.game, {})["places"]["demo"]
            self.assertEqual(place["sync"]["state"], "play")
            self.assertIn("Edit mode", place["next"])
            self.assertIn("Writes and exports are blocked", place["next"])
            with self.assertRaisesRegex(mcp.ToolError, "bridge_error.*0 ms"):
                mcp.tool_set_properties(self.game, {"path": "Workspace.Part", "properties": {"Anchored": True}})
            self.restore.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(mcp.LIVE_EDITS, {})

    def test_scratch_response_still_needs_confirmation(self):
        self.response.read.return_value = b'{"ok":true,"scratch_confirmed":true,"read_only":1}'
        result = mcp.tool_live_luau(self.game, {"code": "return 1", "read_only": True})
        self.assertIs(result["scratch_confirmed"], False)
        self.assertIn((str(self.game.root), "demo"), mcp.LIVE_EDITS)

    def test_healthy_legacy_observer_does_not_need_offline_capability(self):
        del self.record["offline_reads"]
        self.record["bridge_error"] = None
        self.assertEqual(self.game.live("demo", "tree"), {"ok": True})
        self.send.assert_called_once()
