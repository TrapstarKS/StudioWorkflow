"""Synthetic capture reports and disposable directories only."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import mcp, packages, playtest, studio


BASE = "run-abc12345"
LOG_GAP = {"sequence_gap": True, "signals_lost": 0, "kicks_seen": 0, "kicks_incomplete": 0,
           "ungrouped": 0, "errors_seen": 0, "warnings_seen": 1}


def compare(frame=1, *, run=BASE, **options):
    return {"capture": {"compare": {"run": run, "frame": frame, **options}}}


def api_pass():
    return {"status": "pass", "coverage": "partial", "complete": True, "failures": 0,
            "uncertain": 0, "invalid_rows": 0, "fired_names": 0}


def report(request):
    folder = Path(request["capture_dir"])
    shots, steps = [], []
    edit = request.get("mode") == "edit"
    result = {"ok": True, "stopped": "done", "output": ["full details"]}
    if not edit:
        result.update(assets_failed=0, steps=steps)
    visual = result["visual"] = {"captures": shots, "mode": "edit" if edit else "play"}
    requested = 0
    for i, action in enumerate(request["steps"], 1):
        entry = {"i": i, "ok": True}
        if "capture" in action:
            entry["capture"] = True
            options = action["capture"]
            ref = options.get("compare") if isinstance(options, dict) else None
            if "times" in action:
                entry["times"] = action["times"]
            for offset in range(action.get("times", 1)):
                n = len(shots) + 1
                path = folder / f"frame-{n:03}.png"
                path.write_bytes(b"synthetic")
                shot = {"run": folder.name, "frame": n, "path": str(path), "game_time": None if edit else n / 60,
                        "width": 10, "height": 10, "origin": [4, 8]}
                if ref:
                    requested += 1
                    shot.update(step=i, ms={"compare": 1}, comparison={
                        "status": "pass", "reference": {"tolerance": 0, "max_changed_ratio": 0.0, **ref,
                                                         "frame": ref["frame"] + offset},
                        "changed_pixels": 0, "total_pixels": 100, "changed_ratio": 0.0,
                        "max_delta_rgba": [0, 0, 0, 0], "bounds": None,
                    })
                shots.append(shot)
        entry["frames"] = len(shots)
        steps.append(entry)
    visual["frames"] = len(shots)
    if requested:
        visual["comparisons_requested"] = requested
    return result


class VisualContractTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.catalog = mcp.Catalog(self.root)
        projects = {}
        for project in ("one", "two"):
            root = self.root / ("Área de teste " + project)
            root.mkdir()
            (root / "p.rbxl").write_bytes(b"fixture")
            projects[project] = {"root": str(root)}
        self.catalog.projects.read = lambda: projects
        self.enterContext(mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 1}}}))
        self.game = self.catalog.game("one")
        self.captures = self.game.state / "captures"
        self.cli = self.enterContext(mock.patch.object(self.game, "cli", return_value={"latest_version": 7}))
        self.live = self.enterContext(mock.patch.object(self.game, "live"))
        self.enterContext(mock.patch.object(packages, "read_key", return_value="fixture"))
        self.download = self.enterContext(mock.patch.object(studio, "download_place", return_value=b"<roblox!fixture"))
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.root / "absent"))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.binary = self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.root / "play_test"))
        self.direct = self.enterContext(mock.patch.object(playtest.play_process, "run"))
        self.reply = report

        def run(command, text, timeout, environment):
            result = self.reply(json.loads(text))
            return 0, result if isinstance(result, str) else json.dumps(result), ""

        self.run_job = self.enterContext(mock.patch.object(playtest.Job, "run", side_effect=run))
        self.addCleanup(mcp.cancel_plays)

    def call(self, project="one", **fields):
        args = {"place": f"{project}/main", **fields}
        return mcp.call_tool(self.catalog, "play_test", args)

    def play(self, *steps, **fields):
        return self.call(file="p.rbxl", steps=list(steps) or [compare()], **fields)

    def test_catalog_identifies_the_baseline_and_the_polling_token(self):
        description = mcp.TOOLS["play_test"][2]["steps"]["description"]
        for word in ("capture.compare", "visual.captures[].run", "run_id", "times", "tolerance", "max_changed_ratio"):
            self.assertIn(word, description)

    def test_bad_requests_precede_routing_source_and_threads(self):
        invalid = [None, False, [], "run", {}, {"run": BASE}, {"frame": 1}, {"run": BASE, "frame": 1, "path": "x"}]
        for key, values in (
            ("run", (None, True, "../" + BASE, "run-" + "a" * 24, "run-Abc12345", "run-abcd123/")),
            ("frame", (None, True, False, 1.0, 0, 101, "1")),
            ("tolerance", (None, True, -1, 256, 2.0, "0")),
            ("max_changed_ratio", (None, False, -0.1, 1.01, "0", float("nan"), float("inf"))),
        ):
            invalid += [{"run": BASE, "frame": 1, key: value} for value in values]
        steps = [{"capture": {"compare": value}} for value in invalid]
        steps += [{**compare(), "times": n} for n in (None, True, -1, 0, 1.5, 1.0, 101, "2")]
        steps += [{**compare(100), "times": 2}, {**compare(), "optional": True}, {"compare": {}},
                  {"capture": True, "compare": {}}, {"capture": {"extra": 1, "compare": {}}},
                  {**compare(), "every": float("inf")}, {**compare(), "timeout": False}]
        with mock.patch.object(self.catalog, "route") as route, mock.patch.object(playtest.threading, "Thread") as thread:
            for step in steps:
                with self.subTest(step=step):
                    with self.assertRaises(mcp.ToolError):
                        self.call(source="saved", steps=[step])
                    with self.assertRaises(ValueError):
                        playtest.Job({"file": "p.rbxl", "steps": [step]})
                    with self.assertRaises(ValueError):
                        playtest.play_test({"file": "p.rbxl", "steps": [step]})
            for field in ("_binary", "capture_dir", "profile_dir", "data_dir", "compare", "capture.compare"):
                with self.assertRaises(mcp.ToolError):
                    self.call(source="saved", **{field: "internal"})
            with self.assertRaises(mcp.ToolError):
                self.play({"capture": True, "times": 100}, compare())
            route.assert_not_called()
            thread.assert_not_called()
        for hook in (self.cli, self.live, self.download, self.binary, self.direct, self.run_job):
            hook.assert_not_called()
        self.assertFalse(self.game.state.exists())

    def test_mixed_steps_and_repetitions_keep_candidate_and_reference_numbers(self):
        def respond(request):
            self.assertEqual(request["report"], "full")
            self.assertIs(request["strict_apis"], True)
            return {**report(request), "stopped": "steps done", "api_diagnostics": api_pass()}

        self.reply = respond
        for detail in ("short", "full"):
            reply = self.play({"capture": True}, {"wait": 1}, {**compare(2, tolerance=255), "times": 2},
                              compare(4, run="run-xy_98765"), report=detail, strict_apis=True)
            self.assertIs(reply["ok"], True)
            self.assertEqual(reply["api_diagnostics"], api_pass())
            self.assertEqual(reply["steps"][2]["times"], 2)
            self.assertEqual(reply["visual"]["comparisons_requested"], 3)
            shots = reply["visual"]["captures"]
            self.assertNotIn("comparison", shots[0])
            self.assertEqual([s["step"] for s in shots[1:]], [3, 3, 4])
            self.assertEqual([s["comparison"]["status"] for s in shots[1:]], ["pass"] * 3)
            refs = [s["comparison"]["reference"] for s in shots[1:]]
            self.assertEqual([ref["frame"] for ref in refs], [2, 3, 4])
            self.assertEqual(refs[1], {"run": BASE, "frame": 3, "tolerance": 255, "max_changed_ratio": 0.0})
            saved = json.loads(Path(reply["log"]).read_text(encoding="utf-8"))
            self.assertIs(saved["ok"], True)
            self.assertEqual(saved["api_diagnostics"], api_pass())
            self.assertEqual(saved["visual"], reply["visual"])
            self.assertEqual(saved["output"], ["full details"])
            self.assertEqual("output" in reply, detail == "full")

    def test_edit_can_start_later_and_accept_the_threshold(self):
        def respond(request):
            response = report(request)
            for shot in response["visual"]["captures"]:
                shot["comparison"].update(changed_pixels=1, changed_ratio=.01, max_delta_rgba=[1, 0, 0, 0],
                                          bounds=[4, 8, 1, 1])
            return response

        self.reply = respond
        step = compare(99, max_changed_ratio=.01)
        step["capture"]["focus"] = "Workspace.Sign"
        reply = self.play({**step, "times": 2}, mode="edit")
        self.assertTrue(reply["ok"])
        last = reply["visual"]["captures"][-1]
        self.assertEqual(last["frame"], 2)
        self.assertEqual(last["comparison"]["reference"]["frame"], 100)
        with self.assertRaises(mcp.ToolError):
            self.play({**step, "optional": True}, mode="edit")

    def test_optional_plain_step_can_stop_before_a_compared_frame(self):
        def respond(request):
            response = report({**request, "steps": request["steps"][1:]})
            shot, = response["visual"]["captures"]
            shot.update(step=2)
            response["steps"][0]["i"] = 2
            response["steps"].insert(0, {"i": 1, "ok": False, "capture": True, "frames": 0, "optional": True})
            return response

        self.reply = respond
        reply = self.play({"capture": True, "optional": True}, compare())
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["visual"]["captures"][0]["step"], 2)

    def profiled_report(self, request):
        self.assertEqual(request["mode"], "play")
        self.assertIs(request["strict_apis"], True)
        return {**report(request), "stopped": "steps done", "api_diagnostics": api_pass(), "problems": {"errors": 0},
                "perf": {"schema": 1, "frames": 60, "metrics": {"wall_ms": 12}, "estimated": [], "scripts": []}}

    def test_play_requires_same_reference_frame_and_keeps_perf_and_strict_fields(self):
        self.binary.return_value.write_bytes(b"fixture binary")
        self.reply = self.profiled_report
        reply = self.play(compare(), perf=True, strict_apis=True)
        self.assertIs(reply["ok"], True)
        self.assertEqual(reply["api_diagnostics"], api_pass())
        self.assertEqual(reply["perf"]["schema"], 1)
        self.assertRegex(reply["perf_id"], r"^perf-[0-9a-f]{32}$")
        shot, = reply["visual"]["captures"]
        self.assertEqual(shot["comparison"]["status"], "pass")
        self.assertEqual(shot["comparison"]["reference"]["frame"], shot["frame"])
        saved = json.loads(Path(reply["log"]).read_text(encoding="utf-8"))
        self.assertIs(saved["ok"], True)
        for field in ("visual", "api_diagnostics", "perf"):
            self.assertEqual(saved[field], reply[field])
        with self.assertRaisesRegex(mcp.ToolError, "Play frame"):
            self.play(compare(2), perf=True, strict_apis=True)

    def test_visual_pass_cannot_replace_missing_strict_api_evidence(self):
        self.binary.return_value.write_bytes(b"fixture binary")
        self.reply = lambda request: dict(self.profiled_report(request), api_diagnostics={"status": "pass"})
        for detail in ("short", "full"):
            with self.subTest(detail=detail):
                reply = self.play(compare(), report=detail, perf=True, strict_apis=True)
                saved = json.loads(Path(reply["log"]).read_text(encoding="utf-8"))
                for result in (reply, saved):
                    self.assertIs(result["ok"], False)
                    self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
                    self.assertEqual(result["api_diagnostics"]["reason"], "invalid_api_diagnostics")
                    self.assertNotIn("perf_id", result)
                self.assertEqual(reply["perf_comparison"]["status"], "inconclusive")
                self.assertEqual(reply["perf"]["metrics"], {"wall_ms": 12})
                self.assertEqual(saved["output"], ["full details"])
                self.assertEqual("output" in reply, detail == "full")
                for field in ("visual", "api_diagnostics", "perf", "steps"):
                    self.assertEqual(saved[field], reply[field])
                shot, = reply["visual"]["captures"]
                self.assertIs(reply["steps"][0]["ok"], True)
                self.assertEqual(shot["comparison"]["status"], "pass")
                self.assertEqual(shot["comparison"]["reference"]["run"], BASE)
                self.assertEqual(shot["comparison"]["changed_pixels"], 0)
                self.assertEqual(Path(shot["path"]).read_bytes(), b"synthetic")

    def test_older_truncated_or_swapped_success_never_approves(self):
        def mutate(request):
            response = report(request)
            shots = response["visual"]["captures"]
            change(response, shots, shots[1]["comparison"])
            return response

        self.reply = mutate
        for change in (
            lambda r, s, c: r.pop("visual"),
            lambda r, s, c: s.pop(),
            lambda r, s, c: r.update(log_incomplete=LOG_GAP, visual={**r["visual"], "captures": s[:1]}),
            lambda r, s, c: s.reverse(),
            lambda r, s, c: s[1].pop("comparison"),
            lambda r, s, c: s[1].update(step=True),
            lambda r, s, c: s[1].update(frame=1),
            lambda r, s, c: s[1].update(game_time=0),
            lambda r, s, c: s[1].update(ms={"compare": False}),
            lambda r, s, c: s[1].update(path="elsewhere.png"),
            lambda r, s, c: r["steps"].clear(),
            lambda r, s, c: s[1].update(run=BASE),
            lambda r, s, c: c["reference"].update(run="run-00000000"),
            lambda r, s, c: c["reference"].update(frame=1),
            lambda r, s, c: c["reference"].pop("tolerance"),
            lambda r, s, c: c["reference"].update(tolerance=False),
            lambda r, s, c: c["reference"].update(max_changed_ratio=.2),
            lambda r, s, c: r["visual"].update(comparisons_requested=1),
            lambda r, s, c: r["visual"].update(mode="edit"),
            lambda r, s, c: r.update(assets_failed=1),
            lambda r, s, c: c.update(status="fail"),
            lambda r, s, c: c.update(status="inconclusive"),
            lambda r, s, c: c.update(changed_pixels=False),
            lambda r, s, c: c.update(total_pixels=99),
            lambda r, s, c: c.update(changed_ratio=float("nan")),
            lambda r, s, c: c.update(max_delta_rgba=[1, 0, 0, 0]),
            lambda r, s, c: c.update(bounds=[4, 8, 1, 1]),
            lambda r, s, c: c.pop("bounds"),
        ):
            with self.subTest(line=change.__code__.co_firstlineno), self.assertRaisesRegex(mcp.ToolError, "capture.compare"):
                self.play({**compare(), "times": 2})
        self.reply = lambda request: '{"ok":true,"visual":'
        with self.assertRaisesRegex(mcp.ToolError, "capture.compare"):
            self.play()
        self.assertFalse(list(self.captures.glob("*/report.json")))

    def test_failed_or_inconclusive_preserves_png_and_complete_report(self):
        def respond(request):
            response = report(request)
            response.update(ok=False, failed_step=1, assets_failed=failed)
            response["steps"][0].update(ok=False, why="comparison", done=0, frames=1)
            shot, other = response["visual"]["captures"]
            response["visual"].update(captures=[shot], frames=1)
            Path(other["path"]).unlink()
            comparison = shot["comparison"]
            if status == "fail":
                comparison.update(status=status, changed_pixels=1, changed_ratio=.01,
                                  max_delta_rgba=[255, 0, 0, 0], bounds=[13, 17, 1, 1])
            else:
                shot["comparison"] = {"status": status, "reason": reason, "reference": comparison["reference"]}
            return response

        self.reply = respond
        for status, reason, failed in (("fail", None, 0), ("inconclusive", "candidate_assets", 2),
                                       ("inconclusive", "capture_schedule", 0)):
            reply = self.play({**compare(3 if reason == "capture_schedule" else 1), "times": 2})
            self.assertFalse(reply["ok"])
            shot, = reply["visual"]["captures"]
            self.assertEqual(shot["comparison"]["status"], status)
            self.assertEqual(Path(shot["path"]).read_bytes(), b"synthetic")
            saved = json.loads(Path(reply["log"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["visual"], reply["visual"])
            self.assertEqual(saved["output"], ["full details"])

    def test_plain_capture_preserves_log_evidence_even_without_perf_or_compare(self):
        self.reply = lambda request: dict(report(request), ok=False, log_incomplete=LOG_GAP,
                                          stopped="steps done (incomplete log)")
        for mode in ("short", "full"):
            with self.subTest(mode=mode):
                result = self.play({"capture": True}, report=mode)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["log_incomplete"], LOG_GAP)
                self.assertEqual(result["stopped"], "steps done (incomplete log)")
                self.assertEqual("output" in result, mode == "full")
                saved = json.loads(Path(result["log"]).read_text(encoding="utf-8"))
                self.assertEqual(saved["log_incomplete"], LOG_GAP)
                self.assertEqual(saved["output"], ["full details"])

    def test_incomplete_comparison_keeps_the_png_reason_and_partial_perf(self):
        partial = {"schema": 1, "frames": 20, "metrics": {"physics_ms": 2}, "estimated": [],
                   "scripts_unavailable": "interrupted", "not_measured": ["fixture"]}

        def respond(request):
            result = report(request)
            result.update(ok=False, failed_step=1, log_incomplete=LOG_GAP, perf=partial)
            result["steps"][0].update(ok=False, why="visual comparison inconclusive: incomplete_log")
            shot, = result["visual"]["captures"]
            shot["comparison"] = {"reference": shot["comparison"]["reference"], "status": "inconclusive",
                                  "reason": "incomplete_log"}
            return result

        self.reply = respond
        result = self.play(perf=True, report="short")
        self.assertIs(result["ok"], False)
        self.assertEqual(result["log_incomplete"], LOG_GAP)
        self.assertEqual(result["perf"], partial)
        self.assertNotIn("perf_id", result)
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        shot, = result["visual"]["captures"]
        self.assertEqual(shot["comparison"]["reason"], "incomplete_log")
        self.assertEqual(Path(shot["path"]).read_bytes(), b"synthetic")
        saved = json.loads(Path(result["log"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["visual"], result["visual"])
        self.assertEqual(saved["perf"], partial)

    def test_contradictory_success_cannot_approve_frames_with_lost_evidence(self):
        self.reply = lambda request: dict(report(request), log_incomplete=LOG_GAP)
        result = self.play({**compare(), "times": 2})
        for reply in (result, json.loads(Path(result["log"]).read_text(encoding="utf-8"))):
            self.assertIs(reply["ok"], False)
            self.assertEqual(reply["log_incomplete"], LOG_GAP)
            self.assertIs(reply["steps"][0]["ok"], False)
            self.assertEqual(reply["steps"][0]["done"], 0)
            shots = reply["visual"]["captures"]
            self.assertEqual(len(shots), 2)
            for frame, shot in enumerate(shots, 1):
                self.assertEqual(shot["comparison"], {
                    "status": "inconclusive", "reason": "incomplete_log",
                    "reference": {"run": BASE, "frame": frame, "tolerance": 0, "max_changed_ratio": 0},
                })

    def test_early_failure_keeps_original_reason_without_fabricating_a_frame(self):
        for early in ({"ok": False, "error": "initialization failed"},
                      {"ok": False, "failed_step": 1, "stopped": "composition failed",
                       "visual": {"frames": 1, "mode": "play", "captures": [], "comparisons_requested": 1}}):
            self.reply = lambda request: early
            reply = self.play()
            for key, value in early.items():
                self.assertEqual(reply[key], value)
            self.assertFalse(reply.get("visual", {}).get("captures"))

    def test_action_interrupted_before_comparison_keeps_the_earlier_plain_frame(self):
        def respond(request):
            response = report({**request, "steps": request["steps"][:2]})
            response.update(ok=False, failed_step=2, stopped="step failed", steps_skipped=1)
            response["steps"][-1].update(ok=False, why="no target")
            return response

        self.reply = respond
        reply = self.play({"capture": True}, {"click": "button"}, compare(2))
        self.assertEqual(reply["steps"][-1]["why"], "no target")
        self.assertEqual(reply["steps_skipped"], 1)
        shot, = reply["visual"]["captures"]
        self.assertNotIn("comparison", shot)

    def test_paginated_failure_is_recoverable_only_in_its_workspace(self):
        def respond(request):
            response = report(request)
            response.update(ok=False, failed_step=1, log_incomplete=LOG_GAP, output=["x" * (mcp.MAX_OUTPUT + 1)])
            response["steps"][0]["ok"] = False
            shot, = response["visual"]["captures"]
            ref = shot["comparison"]["reference"]
            shot["comparison"] = {"reference": ref, "status": "inconclusive", "reason": "reference_unavailable"}
            return response

        self.reply = respond
        pending = self.play(report="full")
        self.assertFalse(pending["ok"])
        key = pending["run_id"]
        with self.assertRaises(mcp.ToolError):
            self.call("two", run_id=key, report_offset=0)
        with self.assertRaises(mcp.ToolError):
            self.call(run_id=key, cancel=True, steps=[compare()])
        parts = []
        offset = 0
        while offset is not None:
            page = self.call(run_id=key, report_offset=offset)
            parts.append(page["report_json"])
            offset = page["next_offset"]
        recovered = json.loads("".join(parts))
        self.assertIs(recovered["ok"], False)
        self.assertEqual(recovered["log_incomplete"], LOG_GAP)
        shot, = recovered["visual"]["captures"]
        self.assertNotEqual(shot["run"], key)
        self.assertEqual(shot["comparison"]["reason"], "reference_unavailable")
        self.assertEqual(Path(recovered["log"]).parent.parent, self.captures)
        self.run_job.assert_called_once()

    def test_direct_python_keeps_trusted_paths_and_no_replace(self):
        run = self.captures / "run-fixture1"
        run.mkdir(parents=True)
        request = {"file": str(self.game.root / "p.rbxl"), "capture_dir": str(run), "_binary": "trusted",
                   "steps": [compare()]}
        self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(report(request)), "")
        reply = playtest.play_test(request)
        self.assertTrue(reply["ok"])
        self.assertEqual(self.direct.call_args.args[0], ["trusted"])
        self.assertNotIn("_binary", json.loads(self.direct.call_args.kwargs["input"]))
        self.binary.assert_not_called()
        before = (run / "report.json").read_bytes()
        with self.assertRaisesRegex(FileExistsError, "report.json"):
            playtest.play_test(request)
        self.direct.assert_called_once()
        self.assertEqual((run / "report.json").read_bytes(), before)

    def test_late_destination_conflict_preserves_other_file_and_removes_only_stage(self):
        def respond(request):
            response = report(request)
            (Path(request["capture_dir"]) / "report.json").write_bytes(b"existing")
            return response

        self.reply = respond
        with self.assertRaisesRegex(mcp.ToolError, "report.json"):
            self.play({"capture": True})
        run, = self.captures.glob("run-*")
        self.assertEqual((run / "report.json").read_bytes(), b"existing")
        self.assertEqual({f.name for f in run.iterdir()}, {"report.json", "frame-001.png"})

    def test_failed_publication_exposes_no_partial_report(self):
        operation = "rename" if os.name == "nt" else "link"
        with mock.patch.object(os, operation, side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(mcp.ToolError, "denied"):
                self.play()
        run, = self.captures.glob("run-*")
        self.assertEqual([f.name for f in run.iterdir()], ["frame-001.png"])

    def test_junction_flag_on_workspace_state_precedes_any_source(self):
        self.game.state.mkdir()
        lstat = os.lstat

        def junction(path, *args, **kwargs):
            info = lstat(path, *args, **kwargs)
            if path == self.game.state:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        with mock.patch.object(os, "lstat", side_effect=junction):
            with self.assertRaisesRegex(mcp.ToolError, "junction"):
                self.call(source="saved", steps=[compare()])
        self.cli.assert_not_called()
        self.download.assert_not_called()
        self.assertFalse(self.captures.exists())

    def link(self, path, target, *, directory=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.symlink_to(target, target_is_directory=directory)
        except OSError as error:
            self.skipTest(f"Symlinks unavailable: {error}")

    def test_links_in_state_saved_fallback_and_assets_precede_remote_access(self):
        outside = self.root / "outside"
        outside.mkdir()
        for folder in (self.game.state, self.game.state / "play", self.captures, self.captures / "saved",
                       self.captures / "assets", self.captures / "assets" / "textures" / "nested"):
            with self.subTest(folder=folder):
                self.link(folder, outside)
                try:
                    for step in ({"capture": True}, compare()):
                        with self.assertRaisesRegex(mcp.ToolError, "Unsafe capture"):
                            self.call(source="saved", steps=[step])
                finally:
                    folder.unlink()
        self.cli.assert_not_called()
        self.download.assert_not_called()
        self.run_job.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])

    def test_link_or_hard_link_to_saved_file_is_never_used(self):
        target = self.root / "outside.rbxl"
        target.write_bytes(b"untouched")
        cache = self.captures / "saved" / "main-saved-v7.rbxl"
        cache.parent.mkdir(parents=True)
        os.link(target, cache)
        with self.assertRaisesRegex(mcp.ToolError, "Unsafe capture"):
            self.call(source="saved", steps=[compare()])
        cache.unlink()
        self.link(self.game.state / "play" / cache.name, target, directory=False)
        with self.assertRaisesRegex(mcp.ToolError, "Unsafe capture"):
            self.call(source="saved", steps=[{"capture": True}])
        self.download.assert_not_called()
        self.run_job.assert_not_called()
        self.assertEqual(target.read_bytes(), b"untouched")

    def test_run_or_dangling_report_link_blocks_direct_python(self):
        outside = self.root / "outside"
        outside.mkdir()
        run = self.captures / "run-fixture1"
        request = {"file": "p.rbxl", "capture_dir": str(run), "steps": [compare()]}
        self.link(run, outside)
        with self.assertRaisesRegex(ValueError, "Unsafe capture"):
            playtest.play_test(request)
        run.unlink()
        self.link(run / "report.json", outside / "missing", directory=False)
        with self.assertRaises(FileExistsError):
            playtest.play_test(request)
        self.direct.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])

    def test_cached_version_cannot_change_directory_during_download(self):
        def moved(*args):
            saved = self.captures / "saved"
            saved.rename(self.captures / "previous")
            saved.mkdir()
            return b"<roblox!fixture"

        self.download.side_effect = moved
        with self.assertRaisesRegex(mcp.ToolError, "changed"):
            self.call(source="saved", steps=[compare()])
        self.assertEqual(list((self.captures / "saved").iterdir()), [])
        self.run_job.assert_not_called()

    def test_distinct_workspaces_never_share_saved_capture_or_candidate(self):
        with mock.patch.object(self.catalog.game("two"), "cli", return_value={"latest_version": 7}):
            for project in ("one", "two", "one"):
                result = self.call(project, source="saved", steps=[compare()])
                captures = self.catalog.game(project).state / "captures"
                self.assertEqual(Path(result["log"]).parent.parent, captures)
                request = json.loads(self.run_job.call_args.args[1])
                self.assertEqual(Path(request["file"]), captures / "saved" / "main-saved-v7.rbxl")
                self.assertEqual(Path(request["file"]).read_bytes(), b"<roblox!fixture")
        self.assertEqual(self.download.call_count, 2)
