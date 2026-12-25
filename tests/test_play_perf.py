import hashlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from studioworkflow import binaries, mcp, packages, performance, playtest, studio


def measured(**fields):
    return {"ok": True, "stopped": "steps done", "perf": {
        "schema": 1, "frames": 60, "metrics": {"wall_ms": 12}, "estimated": [], "scripts": [],
    }, **fields}


def without_scripts(cause, **fields):
    return measured(perf={"schema": 1, "frames": 60, "metrics": {"physics_ms": 1.5, "server_heap_bytes_last": 420},
                          "estimated": [], "not_measured": ["fixture"], "scripts_unavailable": cause}, **fields)


def api_pass(**fields):
    return {"status": "pass", "coverage": "partial", "complete": True, "failures": 0,
            "uncertain": 0, "invalid_rows": 0, "fired_names": 0, **fields}


def aggregate_pass(**fields):
    return {"status": "pass", "coverage": "partial", "failed_runs": 0, "inconclusive_runs": 0, **fields}


class PlayPerformanceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.catalog = mcp.Catalog(root)
        projects = {}
        for name in ("one", "two"):
            folder = root / name
            folder.mkdir()
            (folder / "p.rbxl").write_bytes(b"fixture")
            projects[name] = {"root": str(folder)}
        self.catalog.projects.read = lambda: projects
        self.enterContext(mock.patch.object(mcp, "read_config", return_value={"places": {"main": {"place_id": 1}}}))
        self.game = self.catalog.game("one")
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.dict(os.environ, {"STUDIOWORKFLOW_PLAY_TEST": ""}))
        self.workspace = self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=root / "absent"))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.lookup = playtest.play_binary
        self.binary = self.enterContext(mock.patch.object(playtest, "play_binary", return_value=root / "play_test"))
        self.binary.return_value.write_bytes(b"fixture binary")
        self.enterContext(mock.patch.object(self.game, "live", side_effect=self.export))
        self.reply = measured()
        self.sent = []

        def run(job, command, text, timeout, environment):
            self.sent.append((json.loads(text), timeout))
            return 0, json.dumps(self.reply), ""

        self.enterContext(mock.patch.object(playtest.Job, "run", run))
        self.direct = self.enterContext(mock.patch.object(playtest.play_process, "run"))
        self.addCleanup(mcp.cancel_plays)

    @staticmethod
    def export(place, operation, path):
        Path(path).write_bytes(b"fixture")

    def play(self, project="one", **fields):
        args = {"place": f"{project}/main", **fields}
        response = mcp.handle(self.catalog, {"method": "tools/call", "params": {"name": "play_test", "arguments": args}})
        text = response["content"][0]["text"]
        self.assertLessEqual(len(text), mcp.MAX_OUTPUT)
        if response.get("isError"):
            raise mcp.ToolError(text)
        return json.loads(text)

    def test_catalog_exposes_the_two_forms_and_limits(self):
        tools = mcp.handle(self.catalog, {"method": "tools/list"})["tools"]
        play = next(tool for tool in tools if tool["name"] == "play_test")
        schema = play["inputSchema"]["properties"]["perf"]
        self.assertIs(schema["default"], False)
        flag, obj = schema["oneOf"]
        self.assertEqual(flag["type"], "boolean")
        self.assertEqual(obj["type"], "object")
        self.assertIs(obj["additionalProperties"], False)
        props = obj["properties"]
        self.assertEqual({k: v["default"] for k, v in props.items() if k != "baseline"}, performance.DEFAULTS)
        self.assertEqual(props["baseline"]["type"], "string")
        for name, limits in (("top", (1, 50)), ("samples", (4, 32))):
            self.assertEqual((props[name]["minimum"], props[name]["maximum"]), limits)

    def test_off_preserves_plain_clock_and_never_opens_the_store(self):
        self.reply = {"ok": True}
        self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
        with mock.patch.object(performance, "track_executable") as track, \
                mock.patch.object(performance, "prepare") as prepare, mock.patch.object(performance, "normalize") as normalize, \
                mock.patch.object(performance, "finish") as finish, mock.patch.object(performance, "require_report") as require:
            for fields in ({}, {"perf": False}):
                self.assertEqual(self.play(file="p.rbxl", **fields), self.reply)
                request, timeout = self.sent[-1]
                self.assertFalse({"mode", "perf", "capture_dir", "profile_dir"} & request.keys())
                self.assertEqual(timeout, playtest.time_limit({"seconds": 10}))
                self.assertEqual(playtest.play_test({"file": "p.rbxl", **fields}), self.reply)
                self.assertEqual(json.loads(self.direct.call_args.kwargs["input"]), {"file": "p.rbxl"})
            for hook in (track, prepare, normalize, finish, require):
                hook.assert_not_called()
        self.assertFalse(self.game.state.exists())

    def test_enabled_forces_scripted_play_in_both_interfaces(self):
        self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
        for value in (True, {}, {"top": 1, "samples": 4, "memory": False},
                      {"top": 50, "samples": 32, "scripts": False, "physics": False}):
            expected = {**performance.DEFAULTS, **({} if value is True else value)}
            args = {"file": "p.rbxl", "seconds": 301, "perf": value}
            result = self.play(**args)
            self.assertRegex(result["perf_id"], performance.REFERENCE)
            sent, timeout = self.sent[-1]
            self.assertEqual((sent["mode"], sent["perf"], timeout), ("play", expected, 225))
            self.assertFalse({"capture_dir", "profile_dir"} & sent.keys())
            self.assertEqual(playtest.play_test(args), self.reply)
            self.assertEqual(json.loads(self.direct.call_args.kwargs["input"]), {**args, "mode": "play", "perf": expected})
            self.assertNotIn("mode", args)
            self.assertIs(args["perf"], value)

    def test_invalid_options_never_prepare_or_launch(self):
        invalid = (None, 0, 1, "", [], {"top": True}, {"top": 0}, {"top": 51}, {"samples": 3}, {"samples": 33},
                   {"scripts": 0}, {"physics": "true"}, {"memory": None}, {"unknown": 1}, {"baseline": "../path"})
        with mock.patch.object(mcp, "play_place") as source, mock.patch.object(playtest, "profile_folder") as profile, \
                mock.patch.object(playtest, "read_real_seed") as seed, mock.patch.object(threading, "Thread") as thread:
            for fields in [*({"perf": value} for value in invalid), {"perf": {}, "mode": "edit"}]:
                with self.subTest(fields=fields):
                    with self.assertRaisesRegex(mcp.ToolError, "perf"):
                        self.play(source="saved", profile="a", user="1", seed_from_real=True, **fields)
                    with self.assertRaisesRegex(ValueError, "perf"):
                        playtest.play_test({"file": "p.rbxl", **fields})
                    with self.assertRaisesRegex(ValueError, "perf"):
                        playtest.Job({"file": "p.rbxl", **fields})
            for hook in (source, profile, seed, thread, self.binary, self.direct):
                hook.assert_not_called()
        self.assertFalse(self.game.state.exists())

    def test_baseline_is_local_to_project_and_scenario_and_never_sent(self):
        self.reply = measured(profile_note="Save snapshot fixture")
        args = {"source": "live", "profile": "saved"}
        before = self.play(perf=True, **args)
        perf = {"baseline": before["perf_id"]}
        after = self.play(perf=perf, **args)
        self.assertEqual(after["perf_comparison"]["baseline"], before["perf_id"])
        self.assertEqual(after["profile_note"], before["profile_note"])
        self.assertNotEqual(after["perf_id"], before["perf_id"])
        request, _ = self.sent[-1]
        self.assertTrue(request["profile_dir"].endswith("saved"))
        self.assertNotIn("baseline", request["perf"])
        with mock.patch.object(mcp, "play_place") as source:
            with self.assertRaisesRegex(mcp.ToolError, "baseline"):
                self.play("two", perf=perf, **args)
            with self.assertRaisesRegex(mcp.ToolError, "baseline"):
                self.play(perf=perf, source="last", profile="saved")
            source.assert_not_called()
        for caller in (playtest.play_test, playtest.Job):
            with self.assertRaisesRegex(ValueError, "baseline.*workspace"):
                caller({"file": "p.rbxl", "perf": perf})
        self.direct.assert_not_called()
        self.assertEqual(len(self.sent), 2)

    def test_same_path_replaced_binary_is_a_new_reference_not_a_game_regression(self):
        binary = self.binary.return_value
        self.reply = measured(binary="unchanged", binary_sha256="a" * 64)
        baseline = self.play(file="p.rbxl", perf=True)["perf_id"]
        stamp = binary.stat()
        replacement = binary.with_name("replacement")
        replacement.write_bytes(b"changed binary")
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        replacement.replace(binary)
        self.reply["perf"]["metrics"]["wall_ms"] = 120
        changed = self.play(file="p.rbxl", perf={"baseline": baseline})
        comparison = changed["perf_comparison"]
        self.assertEqual(comparison["status"], "inconclusive")
        self.assertIn("executable changed", comparison["reason"])
        self.assertNotIn("possible_regression", comparison)
        self.assertEqual(changed["perf"], self.reply["perf"])
        again = self.play(file="p.rbxl", perf={"baseline": changed["perf_id"]})
        self.assertEqual(again["perf_comparison"]["status"], "equal")

    def test_host_tracks_selected_workspace_binary_and_explicit_override_by_content(self):
        self.binary.side_effect = self.lookup
        self.enterContext(mock.patch.object(binaries.prebuilt, "installed", side_effect=AssertionError("unexpected lookup")))
        workspace = self.workspace.return_value
        workspace.write_bytes(b"workspace fixture")
        baseline = self.play(file="p.rbxl", perf=True)["perf_id"]
        self.binary.assert_not_called()
        override = self.binary.return_value
        with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_PLAY_TEST": str(override)}):
            changed = self.play(file="p.rbxl", perf={"baseline": baseline})
            self.assertIn("executable changed", changed["perf_comparison"]["reason"])
            override.write_bytes(workspace.read_bytes())
            same = self.play(file="p.rbxl", perf={"baseline": baseline})
            self.assertEqual(same["perf_comparison"]["status"], "equal")
        self.assertNotIn(str(override).encode(), (self.game.state / performance.DATABASE).read_bytes())
        self.assertNotIn("binary_sha256", self.sent[-1][0])

    def test_switch_from_packaged_binary_to_path_uses_the_selected_file(self):
        self.binary.side_effect = self.lookup
        packaged = self.binary.return_value
        fallback = packaged.with_name("other fixture")
        fallback.write_bytes(b"path fixture")
        with mock.patch.object(binaries.prebuilt, "installed", side_effect=[packaged, None]) as installed, \
                mock.patch.object(binaries, "built", return_value=None) as built, \
                mock.patch.object(playtest, "on_path", return_value=fallback) as search:
            baseline = self.play(file="p.rbxl", perf=True)["perf_id"]
            built.assert_not_called()
            search.assert_not_called()
            after = self.play(file="p.rbxl", perf={"baseline": baseline})
        name = binaries.file_name("play_test")
        self.assertEqual(installed.call_args_list, [mock.call(name, fresh=True)] * 2)
        search.assert_called_once_with(name)
        self.assertIn("executable changed", after["perf_comparison"]["reason"])

    def test_executable_changed_during_launch_or_unreadable_cannot_support_equality(self):
        binary = self.binary.return_value
        baseline = self.play(file="p.rbxl", perf=True)["perf_id"]

        def replace_during_run(*args):
            binary.write_bytes(b"different fixture size")
            return 0, json.dumps(self.reply), ""

        with mock.patch.object(playtest.Job, "run", replace_during_run):
            changed = self.play(file="p.rbxl", perf={"baseline": baseline})
        with mock.patch.object(performance, "_executable_digest", side_effect=PermissionError("private path")):
            missing = self.play(file="p.rbxl", perf={"baseline": baseline})
        reused = self.play(file="p.rbxl", perf={"baseline": missing["perf_id"]})
        for result in (changed, missing, reused):
            comparison = result["perf_comparison"]
            self.assertEqual(comparison["status"], "inconclusive")
            self.assertIn("identity unavailable", comparison["reason"])
            self.assertNotIn("private path", json.dumps(result))
            self.assertEqual(result["perf"], self.reply["perf"])

    def test_digest_reads_in_chunks_and_observes_cancellation_before_launch(self):
        binary = self.binary.return_value
        payload = b"fixture" * 100000
        binary.write_bytes(payload)
        task = mock.Mock()
        with mock.patch.dict(performance._DIGESTS, clear=True):
            task.raise_if_cancelled.side_effect = [None, None, playtest.Cancelled("fixture")]
            with mock.patch.object(performance.hashlib, "sha256") as digest:
                with self.assertRaises(playtest.Cancelled), performance.track_executable(task, binary):
                    self.fail("cancelled before launch")
                update = digest.return_value.update
                update.assert_called_once()
                self.assertLess(len(update.call_args.args[0]), len(payload))
            self.assertIsNone(task.perf_binary_sha256)
            task.raise_if_cancelled.side_effect = None
            with performance.track_executable(task, binary):
                pass
            self.assertEqual(task.perf_binary_sha256, hashlib.sha256(payload).hexdigest())

    def test_identity_deadline_preserves_measurements_and_transport_timeout(self):
        with mock.patch.dict(performance._DIGESTS, clear=True), mock.patch.object(performance, "_HASH_SECONDS", 0):
            result = self.play(file="p.rbxl", perf=True, seconds=301)
        self.assertEqual(self.sent[-1][1], 225)
        self.assertEqual(result["perf"], self.reply["perf"])
        self.assertIn("identity unavailable", result["perf_comparison"]["reason"])

    def test_compact_capture_compares_full_gap_signature_independent_of_display_limit(self):
        self.reply = measured(steps=[{"i": 1, "ok": True}], visual={"frames": 1},
                              engine_gaps={"total": 2, "items": ["a", "b"]})
        self.reply["perf"]["gap_signature"] = "a" * 16
        args = dict(file="p.rbxl", steps=[{"capture": True}])
        before = self.play(**args, report="full", limit=20, perf=True)
        compared = {"baseline": before["perf_id"]}
        same = self.play(**args, report="short", limit=1, perf=compared)
        self.assertEqual(same["engine_gaps"], {"total": 2})
        self.assertEqual(same["perf_comparison"]["status"], "equal")
        self.reply["perf"].update(gap_signature="b" * 16, metrics={"wall_ms": 100})
        self.reply["engine_gaps"]["items"] = ["a", "c"]
        changed = self.play(**args, report="short", limit=1, perf=compared)
        self.assertEqual(changed["perf"], self.reply["perf"])
        self.assertEqual(changed["perf_comparison"]["status"], "inconclusive")
        self.assertNotIn("possible_regression", changed["perf_comparison"])
        self.assertIn("perf_id", changed)

    def test_binary_must_report_each_requested_device_before_compaction(self):
        for fields, payload in (
            ({}, {"ok": True}),
            ({"steps": [{"capture": True}]}, {"ok": True, "stopped": "done", "visual": {}}),
            ({"device": "pc"}, measured(device="pc", perf={"schema": 2})),
            ({"device": ["pc", "phone"]}, {"ok": True, "runs": [measured(device="pc")]}),
            ({"device": ["pc", "phone"]}, {"ok": True, "runs": [measured(device="pc"), {"ok": True}]}),
        ):
            self.reply = payload
            with self.subTest(fields=fields), self.assertRaisesRegex(mcp.ToolError, "perf"):
                self.play(file="p.rbxl", perf={}, **fields)
        self.assertFalse(list(self.game.state.rglob("report.json")))
        self.assertFalse((self.game.state / performance.DATABASE).exists())
        self.reply = {"ok": True, "api_diagnostics": aggregate_pass(), "runs": [
            measured(device=name, stopped="ran its 1 s", api_diagnostics=api_pass(fired_names=2))
            for name in ("pc 1920x1080", "phone 750x390 touch")
        ]}
        reply = self.play(file="p.rbxl", seconds=1, perf=True, device=["pc", "phone"], strict_apis=True)
        self.assertIs(reply["ok"], True)
        self.assertEqual(reply["api_diagnostics"], self.reply["api_diagnostics"])
        self.assertIn("perf_id", reply)
        self.assertEqual(reply["runs"], self.reply["runs"])
        self.assertIs(self.sent[-1][0]["strict_apis"], True)

    def test_empty_strict_summary_and_absent_device_diagnostics_cannot_issue_an_id(self):
        self.reply = {"ok": True, "api_diagnostics": {}, "runs": [measured(device="pc"), measured(device="phone")]}
        result = self.play(file="p.rbxl", perf=True, device=["pc", "phone"], strict_apis=True)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
        for received, raw in zip(result["runs"], self.reply["runs"], strict=True):
            self.assertIs(received["ok"], False)
            self.assertEqual(received["perf"], raw["perf"])
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        self.assertNotIn("perf_id", result)
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_strict_summary_cannot_cover_an_individual_run(self):
        args = dict(file="p.rbxl", device=["pc", "phone"], strict_apis=True)
        pc = measured(device="pc", api_diagnostics=api_pass())
        failure = api_pass(status="fail", failures=1, reason="fixture")
        unavailable = {"status": "inconclusive", "coverage": "unavailable", "reason": "missing_snapshot"}
        for evidence in (None, failure, unavailable, api_pass(complete=False), api_pass(complete=1), aggregate_pass()):
            with self.subTest(evidence=evidence):
                phone = measured(device="phone")
                if evidence is not None:
                    phone["api_diagnostics"] = evidence
                self.reply = {"ok": True, "api_diagnostics": aggregate_pass(), "runs": [pc, phone]}
                self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
                via_mcp = self.play(**args, perf=True, report="full")
                for result in (playtest.play_test(args), via_mcp):
                    self.assertIs(result["ok"], False)
                    self.assertNotEqual(result["api_diagnostics"]["status"], "pass")
                    self.assertEqual(result["api_diagnostics"]["failed_runs"], int(evidence == failure))
                    self.assertEqual(result["api_diagnostics"]["inconclusive_runs"], int(evidence != failure))
                    valid, invalid = result["runs"]
                    self.assertEqual(valid, pc)
                    self.assertIs(invalid["ok"], False)
                    self.assertEqual(invalid["perf"], phone["perf"])
                    if evidence in (failure, unavailable):
                        self.assertEqual(invalid["api_diagnostics"], evidence)
                    else:
                        self.assertEqual(invalid["api_diagnostics"]["status"], "inconclusive")
                    self.assertNotIn("perf_id", result)
                self.assertEqual(via_mcp["perf_comparison"]["status"], "inconclusive")
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_strict_summary_checks_its_own_counts_and_requested_run_count_without_steps(self):
        runs = [measured(device=name, api_diagnostics=api_pass()) for name in ("pc", "phone")]
        for diagnostics, reported in (({}, runs), (api_pass(), runs), (aggregate_pass(failed_runs=1), runs),
                                      (aggregate_pass(inconclusive_runs=False), runs),
                                      (aggregate_pass(inconclusive_runs=1), runs), (aggregate_pass(), runs[:1])):
            with self.subTest(diagnostics=diagnostics, count=len(reported)):
                self.reply = {"ok": True, "api_diagnostics": diagnostics, "runs": reported}
                result = self.play(file="p.rbxl", device=["pc", "phone"], strict_apis=True)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
                self.assertEqual(result["runs"], reported)

    def test_plain_and_scripted_strict_pass_require_complete_consistent_evidence(self):
        missing = api_pass()
        del missing["complete"]
        for diagnostics in (None, {}, [], "pass", {"status": "pass", "complete": True, "coverage": "partial"},
                            api_pass(status="other"), api_pass(reason="missing_snapshot"), missing, api_pass(complete=1),
                            api_pass(complete=False), api_pass(coverage="unavailable"), api_pass(failures=1),
                            api_pass(uncertain=1), api_pass(invalid_rows=1), api_pass(uncertain=False),
                            api_pass(fired_names=None), api_pass(fired_names=-1), api_pass(fired_names=True)):
            with self.subTest(diagnostics=diagnostics):
                self.reply = {"ok": True, "api_diagnostics": diagnostics, "played_seconds": 10}
                self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
                plain = playtest.play_test({"file": "p.rbxl", "strict_apis": True})
                self.reply = measured(api_diagnostics=diagnostics, steps=[{"i": 1, "wait": 1, "ok": True}])
                scripted = self.play(file="p.rbxl", perf=True, steps=[{"wait": 1}], strict_apis=True)
                for result in (plain, scripted):
                    self.assertIs(result["ok"], False)
                    self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
                    self.assertNotIn("perf_id", result)
                self.assertEqual(scripted["perf"], self.reply["perf"])
                self.assertEqual(scripted["perf_comparison"]["status"], "inconclusive")
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_strict_capture_verdict_survives_compaction_and_edit_has_no_play(self):
        for detail in ("short", "full"):
            self.reply = measured(api_diagnostics=api_pass(fired_names=None), visual={"mode": "play", "frames": 1},
                                  steps=[{"i": 1, "capture": True, "frames": 1, "ok": True}])
            result = self.play(file="p.rbxl", steps=[{"capture": True}], perf=True, strict_apis=True, report=detail)
            saved = json.loads(Path(result["log"]).read_text(encoding="utf-8"))
            for actual in (result, saved):
                self.assertIs(actual["ok"], False)
                self.assertEqual(actual["api_diagnostics"]["status"], "inconclusive")
                self.assertEqual(actual["perf"], self.reply["perf"])
                self.assertEqual(actual["visual"], self.reply["visual"])
                self.assertNotIn("perf_id", actual)
            self.assertEqual(saved["api_diagnostics"], result["api_diagnostics"])
        no_play = {"status": "inconclusive", "coverage": "unavailable", "reason": "edit_without_play"}
        for diagnostics in (no_play, api_pass()):
            self.reply = {"ok": diagnostics != no_play, "stopped": "Edit captures complete",
                          "visual": {"mode": "edit", "frames": 1}, "api_diagnostics": diagnostics}
            result = self.play(file="p.rbxl", steps=[{"capture": {"focus": "Workspace.Sign"}}], strict_apis=True)
            self.assertIs(result["ok"], False)
            self.assertEqual(result["api_diagnostics"]["reason"], "edit_without_play")
            self.assertEqual(result["api_diagnostics"]["coverage"], "unavailable")
            self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")

    def test_known_causes_preserve_measurements_through_direct_play_and_mcp(self):
        with mock.patch.object(performance, "_store") as store:
            for cause in ("busy", "foreign", "interrupted"):
                with self.subTest(cause=cause):
                    self.reply = without_scripts(cause)
                    self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
                    request = {"file": "p.rbxl", "perf": True}
                    self.assertEqual(playtest.play_test(request), self.reply)
                    result = self.play(**request)
                    self.assertIs(result["ok"], True)
                    self.assertEqual(result["perf"], self.reply["perf"])
                    self.assertNotIn("perf_id", result)
                    self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
                    self.assertIn(cause, result["perf_comparison"]["reason"])
            store.assert_not_called()

    def test_partial_device_keeps_the_save_profile_and_does_not_replace_the_baseline(self):
        args = {"source": "live", "profile": "saved", "device": ["pc", "phone"]}
        self.reply = {"ok": True, "runs": [measured(device="pc"), measured(device="phone")]}
        baseline = self.play(perf=True, **args)["perf_id"]
        saved = (self.game.state / performance.DATABASE).read_bytes()
        self.reply.update(profile_note="Save snapshot fixture", perf_id="untrusted", perf_comparison={"status": "equal"})
        self.reply["runs"][1] = without_scripts("foreign", device="phone")
        result = self.play(perf={"baseline": baseline}, **args)
        sent, _ = self.sent[-1]
        self.assertEqual(Path(sent["profile_dir"]).name, "saved")
        self.assertNotIn("baseline", sent["perf"])
        self.assertEqual(result["profile_note"], self.reply["profile_note"])
        self.assertEqual(result["runs"], self.reply["runs"])
        self.assertIs(result["ok"], True)
        self.assertNotIn("perf_id", result)
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        self.assertEqual((self.game.state / performance.DATABASE).read_bytes(), saved)

    def test_partial_device_cannot_hide_a_protocol_error_in_another_run(self):
        missing = without_scripts("busy", device="phone")
        del missing["perf"]["scripts_unavailable"]
        missing["perf"]["not_measured"] = ["scripts unavailable (busy)"]
        invalid = without_scripts("busy", device="phone")
        invalid["perf"]["metrics"]["physics_ms"] = "missing"
        for malformed in (missing, invalid, without_scripts(None, device="phone"),
                          without_scripts("unknown", device="phone")):
            self.reply = {"ok": True, "runs": [without_scripts("interrupted", device="pc"), malformed]}
            with self.subTest(run=malformed), self.assertRaisesRegex(mcp.ToolError, "perf"):
                self.play(file="p.rbxl", perf=True, device=["pc", "phone"])
        self.reply = without_scripts("busy")
        with self.assertRaisesRegex(mcp.ToolError, "perf"):
            self.play(file="p.rbxl", perf={"scripts": False})
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_disabled_script_profiling_without_a_marker_still_saves_and_compares(self):
        del self.reply["perf"]["scripts"]
        before = self.play(file="p.rbxl", perf={"scripts": False})
        after = self.play(file="p.rbxl", perf={"scripts": False, "baseline": before["perf_id"]})
        self.assertNotIn("scripts_unavailable", after["perf"])
        self.assertEqual(after["perf_comparison"]["status"], "equal")
        self.assertNotEqual(before["perf_id"], after["perf_id"])

    def test_short_capture_keeps_partial_measurements_and_strict_diagnostics(self):
        self.reply = without_scripts("interrupted", device="pc", visual={"frames": 1},
                                     steps=[{"i": 1, "ok": True, "capture": True, "frames": 1}], api_diagnostics=api_pass())
        result = self.play(file="p.rbxl", perf={}, device="pc", report="short",
                           steps=[{"capture": True}], strict_apis=True)
        self.assertEqual(result["api_diagnostics"], self.reply["api_diagnostics"])
        self.assertEqual(result["perf"], self.reply["perf"])
        self.assertEqual(json.loads(Path(result["log"]).read_text(encoding="utf-8"))["perf"], self.reply["perf"])
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        self.assertNotIn("perf_id", result)
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_short_perf_capture_retains_missing_signal_and_measurements(self):
        self.reply = measured(ok=False, log_incomplete={"signals_lost": 1}, steps=[{"i": 1, "ok": True}],
                              visual={"frames": 1}, output_dropped=2)
        result = self.play(file="p.rbxl", perf=True, steps=[{"capture": True}])
        self.assertIs(result["ok"], False)
        self.assertEqual(result["log_incomplete"], self.reply["log_incomplete"])
        self.assertEqual(result["perf"], self.reply["perf"])
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        self.assertNotIn("perf_id", result)
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_lost_device_evidence_blocks_pass_in_direct_play_and_mcp(self):
        pc = measured(device="pc", api_diagnostics=api_pass())
        phone = measured(device="phone", api_diagnostics=api_pass(),
                         log_incomplete={"ungrouped": 1, "warnings_seen": 1})
        self.reply = {"ok": True, "runs": [pc, phone], "perf_id": "untrusted",
                      "api_diagnostics": aggregate_pass()}
        self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
        args = {"file": "p.rbxl", "device": ["pc", "phone"], "strict_apis": True}
        direct = playtest.play_test(args)
        result = self.play(**args, perf=True)
        for reply in (direct, result):
            self.assertIs(reply["ok"], False)
            self.assertEqual(reply["api_diagnostics"]["status"], "inconclusive")
            self.assertEqual(reply["api_diagnostics"]["inconclusive_runs"], 1)
            valid, incomplete = reply["runs"]
            self.assertEqual(valid, pc)
            self.assertIs(incomplete["ok"], False)
            self.assertIs(incomplete["api_diagnostics"]["complete"], False)
            self.assertEqual(incomplete["api_diagnostics"]["status"], "inconclusive")
            self.assertEqual(incomplete["log_incomplete"], phone["log_incomplete"])
            self.assertEqual(incomplete["perf"], phone["perf"])
            self.assertNotIn("perf_id", reply)
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_dropped_output_and_clipped_display_text_do_not_fail_play(self):
        baseline = self.play(file="p.rbxl", perf=True)["perf_id"]
        self.reply.update(output_dropped=5, output=[{"level": "print", "text": "x" * 2000 + "…"}])
        result = self.play(file="p.rbxl", perf={"baseline": baseline}, report="full")
        self.assertIs(result["ok"], True)
        self.assertNotIn("log_incomplete", result)
        self.assertEqual(result["output_dropped"], 5)
        self.assertEqual(result["perf_comparison"]["status"], "equal")
        self.assertIn("perf_id", result)

    def test_claimed_completion_needs_every_action_and_repetition_with_or_without_perf(self):
        first = {"i": 1, "ok": True, "wait": 1}
        for actions, detail in (([{"wait": 1}, {"wait": 1}], "short"), ([{"wait": 1, "times": 2}], "full")):
            for enabled in (False, True):
                with self.subTest(detail=detail, perf=enabled):
                    args = dict(file="p.rbxl", steps=actions, report=detail, strict_apis=True, perf=enabled)
                    self.reply = measured(steps=[first], api_diagnostics=api_pass())
                    if not enabled:
                        del self.reply["perf"]
                    self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
                    via_mcp = self.play(**args)
                    for result in (playtest.play_test(args), via_mcp):
                        self.assertIs(result["ok"], False)
                        self.assertEqual(result["steps"], [first])
                        self.assertEqual(result["stopped"], "steps done")
                        self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
                        self.assertIs(result["api_diagnostics"]["complete"], False)
                        self.assertNotIn("perf_id", result)
                        self.assertEqual(result.get("perf"), self.reply.get("perf"))
                    if enabled:
                        self.assertEqual(via_mcp["perf_comparison"]["status"], "inconclusive")
                    else:
                        self.assertNotIn("perf_comparison", via_mcp)
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_only_the_device_missing_step_evidence_and_the_aggregate_lose_the_pass(self):
        args = dict(file="p.rbxl", device=["pc", "phone"], strict_apis=True, steps=[{"wait": 1}, {"wait": 2}])
        steps = [{"i": 1, "ok": True}, {"i": 2, "ok": True}]
        pc = measured(device="pc", steps=steps, api_diagnostics=api_pass())
        phone = dict(pc, device="phone")
        self.reply = {"ok": True, "runs": [pc, phone], "api_diagnostics": aggregate_pass()}
        good = self.play(**args, perf=True)
        self.assertIs(good["ok"], True)
        self.assertNotIn("steps", good)
        self.assertEqual(good["api_diagnostics"]["status"], "pass")
        phone["steps"] = steps[::-1]
        with mock.patch.object(performance, "_save") as save:
            bad = self.play(**args, perf={"baseline": good["perf_id"]})
            save.assert_not_called()
        self.assertIs(bad["ok"], False)
        self.assertEqual(bad["api_diagnostics"]["inconclusive_runs"], 1)
        self.assertEqual(bad["api_diagnostics"]["status"], "inconclusive")
        self.assertEqual(bad["runs"][0], pc)
        self.assertIs(bad["runs"][1]["ok"], False)
        self.assertEqual(bad["runs"][1]["api_diagnostics"]["status"], "inconclusive")
        self.assertEqual(bad["runs"][1]["perf"], phone["perf"])
        self.assertNotIn("perf_id", bad)
        self.assertEqual(bad["perf_comparison"]["status"], "inconclusive")

    def test_missing_device_cannot_vouch_for_its_actions_without_perf(self):
        run = {"ok": True, "device": "pc", "steps": [{"i": 1, "ok": True}], "stopped": "steps done"}
        for runs in ([], [run], [run, None], [run, dict(run, device="phone", ok=1)]):
            self.reply = {"ok": True, "runs": runs}
            result = self.play(file="p.rbxl", steps=[{"wait": 1}], device=["pc", "phone"])
            self.assertIs(result["ok"], False)
            if len(runs) == 2 and runs[1] is not None:
                self.assertEqual(result["runs"], [run, dict(runs[1], ok=False)])
            else:
                self.assertEqual(result["runs"], runs)

    def test_only_edit_can_render_a_view_without_play_steps(self):
        args = dict(file="p.rbxl", steps=[{"capture": {"focus": "Workspace.Sign"}}])
        self.reply = {"ok": True, "stopped": "Edit captures complete", "failed_step": None,
                      "visual": {"mode": "edit", "frames": 1}}
        self.assertIs(self.play(**args)["ok"], True)
        self.assertIs(self.play(**args, mode="edit", report="full")["ok"], True)
        for detail, fields in (("short", {"steps": [None]}), ("short", {"steps": None}), ("full", {})):
            self.reply = {"ok": True, "stopped": "steps done", "visual": {"mode": "play", "frames": 1}, **fields}
            result = self.play(**args, mode="play", report=detail)
            saved = json.loads(Path(result["log"]).read_text(encoding="utf-8"))
            for evidence in (result, saved):
                self.assertIs(evidence["ok"], False)
                self.assertEqual(evidence["visual"], self.reply["visual"])

    def test_optional_failure_does_not_hide_required_work_or_qualify_for_a_reference(self):
        steps = [{"click": "Button", "optional": True}, {"wait": 1, "times": 2.75}]
        optional = {"i": 1, "click": "Button", "ok": False, "optional": True, "why": "fixture"}
        self.reply = measured(steps=[optional, {"i": 2, "ok": True, "times": 2}], api_diagnostics=api_pass())
        args = dict(file="p.rbxl", strict_apis=True, steps=steps, perf=True)
        result = self.play(**args)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["api_diagnostics"]["status"], "pass")
        self.assertEqual(result["perf_comparison"]["reason"], "optional step failed")
        self.assertNotIn("perf_id", result)
        self.reply["steps"] = [optional]
        self.assertIs(self.play(**args)["ok"], False)

    def test_legacy_time_cap_cannot_approve_two_clicks_or_save_a_reference(self):
        steps = [{"click": "Button", "times": 2}]
        played = [{"i": 1, "ok": True, "times": 2}]
        args = dict(file="p.rbxl", seconds=1, steps=steps, strict_apis=True)
        for stopped, mode in (("time cap", "short"), ("time cap (1 s)", "full")):
            self.reply = measured(steps=played, stopped=stopped, api_diagnostics=api_pass())
            with self.subTest(stopped=stopped):
                self.direct.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.reply), "")
                mcp_result = self.play(**args, perf=True, report=mode)
                for result in (playtest.play_test(args), mcp_result):
                    self.assertIs(result["ok"], False)
                    self.assertIs(result["api_diagnostics"]["complete"], False)
                    self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
                    self.assertEqual(result["stopped"], stopped)
                    self.assertEqual(result["steps"], played)
                    self.assertNotIn("perf_id", result)
                self.assertIn("time cap", mcp_result["perf_comparison"]["reason"])
                self.assertEqual(mcp_result["perf"], self.reply["perf"])
        self.assertFalse((self.game.state / performance.DATABASE).exists())

    def test_time_cap_on_one_device_blocks_aggregate_pass_and_preserves_other_runs(self):
        pc = measured(device="pc", steps=[{"i": 1, "ok": True}, {"i": 2, "ok": True}],
                      api_diagnostics=api_pass())
        for ending in ({"stopped": "time cap (1 s)"}, {"ok": False, "failed_step": 1, "steps_skipped": 1,
                       "stopped": "step 1 failed", "steps": [{"i": 1, "ok": False, "why": "fixture"}],
                       "api_diagnostics": {"status": "fail", "reason": "fixture"}}):
            phone = {**pc, "device": "phone", **ending}
            self.reply = {"ok": True, "runs": [pc, phone],
                          "api_diagnostics": aggregate_pass()}
            result = self.play(file="p.rbxl", device=["pc", "phone"], strict_apis=True,
                               steps=[{"click": [10, 10]}, {"click": [10, 10]}], seconds=1, perf=True)
            self.assertIs(result["ok"], False)
            self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
            self.assertEqual(result["runs"][0], pc)
            self.assertIs(result["runs"][1]["ok"], False)
            self.assertEqual(result["runs"][1]["perf"], phone["perf"])
            if "failed_step" in ending:
                self.assertEqual(result["runs"][1], phone)
            self.assertNotIn("perf_id", result)

    def test_capture_retains_structured_step_failure_or_legacy_cap_and_partial_measurements(self):
        for mode in ("short", "full"):
            for ending in ({"stopped": "time cap (1 s)", "steps": [{"i": 1, "ok": True, "times": 2}]},
                           {"ok": False, "failed_step": 1, "steps_skipped": 1, "stopped": "step 1 failed",
                            "steps": [{"i": 1, "ok": False, "times": 2, "done": 1, "why": "fixture"}]}):
                self.reply = measured(**ending, visual={"frames": 0})
                result = self.play(file="p.rbxl", seconds=1, perf=True, report=mode,
                                   steps=[{"click": "Button", "times": 2}, {"capture": True}])
                saved = json.loads(Path(result["log"]).read_text(encoding="utf-8"))
                for evidence in (result, saved):
                    self.assertIs(evidence["ok"], False)
                    self.assertEqual(evidence["perf"], self.reply["perf"])
                    for key, value in ending.items():
                        self.assertEqual(evidence[key], value)
                self.assertNotIn("perf_id", result)
                self.assertEqual(result["perf_comparison"]["status"], "inconclusive")

    def test_idle_duration_and_steps_with_margin_can_be_references(self):
        for stopped in ("ran its 1 s", "time cap (1 s)"):
            self.reply = measured(stopped=stopped, time={"played": 1})
            result = self.play(file="p.rbxl", seconds=1, steps=[], perf=True)
            self.assertIs(result["ok"], True)
            self.assertIn("perf_id", result)
        self.reply = measured(steps=[{"i": 1, "times": 2, "ok": True}], time={"played": 1.5})
        result = self.play(file="p.rbxl", seconds=2, steps=[{"click": "Button", "times": 2}], perf=True)
        self.assertIs(result["ok"], True)
        self.assertIn("perf_id", result)

    def test_short_capture_keeps_diagnostics_and_incomplete_work(self):
        fields = {"device": "pc", "api_diagnostics": api_pass(), "visual": {"frames": 1},
                  "probe": {"finished": True, "value": 1}, "engine_gaps": {"total": 1, "items": ["fixture"]},
                  "steps": [{"i": 1, "ok": True}], "output": ["details"]}
        for failure in ({"problems": {"errors": 1, "groups": ["fixture"]}}, {"steps_skipped": 1},
                        {"probe": {"finished": False}, "ok": False,
                         "api_diagnostics": api_pass(status="inconclusive", complete=False)}, {"errors": ["fixture"]},
                        {"steps": [{"i": 1, "optional": True, "ok": False, "why": "fixture", "value": "x" * 800}]}):
            self.reply = measured(**{**fields, **failure})
            reply = self.play(file="p.rbxl", device="pc", steps=[{"capture": True, "optional": True}],
                              strict_apis=True, perf={}, report="short")
            self.assertEqual(self.sent[-1][0]["report"], "full")
            self.assertEqual(self.sent[-1][0]["mode"], "play")
            self.assertNotIn("output", reply)
            self.assertEqual(reply["engine_gaps"], {"total": 1})
            self.assertEqual(json.loads(Path(reply["log"]).read_text(encoding="utf-8"))["output"], fields["output"])
            for key in ("perf", "device", "probe", "errors", "steps_skipped"):
                self.assertEqual(reply.get(key), self.reply.get(key))
            if "steps_skipped" in failure:
                self.assertIs(reply["ok"], False)
                self.assertEqual(reply["api_diagnostics"]["status"], "inconclusive")
            else:
                self.assertEqual(reply["api_diagnostics"], self.reply["api_diagnostics"])
            if "problems" in failure:
                self.assertEqual(reply["problems"], {"errors": 1})
            if "steps" in failure:
                self.assertIs(reply["steps"][0]["ok"], False)
                self.assertIs(reply["steps"][0]["optional"], True)
                self.assertEqual(reply["steps"][0]["value"], "(see report.json)")
            self.assertNotIn("perf_id", reply)
            self.assertEqual(reply["perf_comparison"]["status"], "inconclusive")

    def test_saved_capture_profiles_play_before_adding_source_details(self):
        self.reply = measured(device="pc", steps=[{"i": 1, "ok": True}], visual={"frames": 1}, problems={"errors": 0})
        finish = performance.finish

        def observe(plan, job):
            self.assertNotIn("place_source", job.result)
            finish(plan, job)

        with mock.patch.object(self.game, "cli", return_value={"latest_version": 7}), \
                mock.patch.object(packages, "read_key", return_value="fixture"), \
                mock.patch.object(studio, "download_place", return_value=b"<roblox/>") as download, \
                mock.patch.object(performance, "finish", side_effect=observe) as callback:
            reply = self.play(source="saved", perf=True, device="pc", steps=[{"capture": {"focus": "Workspace.Sign"}}])
        download.assert_called_once()
        callback.assert_called_once()
        request, _ = self.sent[-1]
        self.assertEqual(request["mode"], "play")
        self.assertEqual(Path(request["file"]).suffix, ".rbxlx")
        self.assertEqual(reply["place_source"]["version"], 7)
        self.assertIn("perf_id", reply)

    def test_poll_cannot_restart_collection_or_consume_a_paged_report(self):
        baseline = self.play(file="p.rbxl", perf=True)["perf_id"]
        self.reply = measured(output=["Synthetic report " * 5000])
        entered, release = threading.Event(), threading.Event()
        finish = performance.finish

        def hold(plan, job):
            entered.set()
            release.wait(10)
            finish(plan, job)

        with mock.patch.object(performance, "finish", side_effect=hold) as callback:
            try:
                run = self.play(file="p.rbxl", perf={"baseline": baseline}, report="full", wait=0)["run_id"]
                self.assertTrue(entered.wait(30))
                for fields in ({"perf": {}}, {"perf": True, "cancel": True}, {"perf": None}, {"strict_apis": True}):
                    with self.assertRaisesRegex(mcp.ToolError, "new play_test"):
                        self.play(run_id=run, **fields)
                self.assertTrue(self.play(run_id="last", perf=False, wait=0)["running"])
            finally:
                release.set()
            cursor = self.play(run_id=run)
            self.assertTrue(cursor["truncated"])
            with self.assertRaisesRegex(mcp.ToolError, "perf"):
                self.play(run_id=run, report_offset=0, perf={})
            with self.assertRaisesRegex(mcp.ToolError, "No play test"):
                self.play("two", run_id=run, report_offset=0)
            pieces = []
            offset = cursor["next_offset"]
            while offset is not None:
                page = self.play(run_id=run, report_offset=offset)
                pieces.append(page["report_json"])
                offset = page["next_offset"]
            recovered = json.loads("".join(pieces))
            self.assertEqual(recovered["perf_id"], cursor["perf_id"])
            self.assertEqual(recovered["perf_comparison"]["baseline"], baseline)
            self.assertEqual(recovered["output"], self.reply["output"])
            callback.assert_called_once()
            self.assertNotIn(run, mcp.PLAYS)

    def test_failed_storage_keeps_the_run_without_an_id_or_private_error(self):
        self.reply = measured(profile_note="Snapshot fixture", perf_id="untrusted", perf_comparison={"status": "equal"})
        with mock.patch.object(performance, "_save", side_effect=OSError("private path")):
            result = self.play(source="live", profile="saved", perf=True)
        self.assertEqual(result["profile_note"], self.reply["profile_note"])
        self.assertEqual(result["perf"], self.reply["perf"])
        self.assertNotIn("perf_id", result)
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        self.assertNotIn("private path", json.dumps(result))
        self.assertEqual([p.name for p in (self.game.state / "play").iterdir()], ["main-last.rbxl"])

    def test_comparison_error_also_cleans_the_unique_export(self):
        with mock.patch.object(performance, "finish", side_effect=RuntimeError("invalid perf metric")):
            with self.assertRaisesRegex(mcp.ToolError, "invalid perf metric"):
                self.play(source="live", perf=True)
        self.assertEqual([p.name for p in (self.game.state / "play").iterdir()], ["main-last.rbxl"])
        self.assertFalse(mcp.PLAYS)

    def test_cancel_before_and_after_the_reference_commit(self):
        finish = performance.finish
        for committed in (False, True):
            entered, release = threading.Event(), threading.Event()

            def hold(plan, job):
                if committed:
                    finish(plan, job)
                entered.set()
                release.wait(10)
                if not committed:
                    finish(plan, job)

            with self.subTest(committed=committed), mock.patch.object(performance, "finish", side_effect=hold):
                try:
                    run = self.play(source="live", perf=True, wait=0)["run_id"]
                    self.assertTrue(entered.wait(30))
                    pending = self.play(run_id=run, cancel=True, wait=0)
                    self.assertTrue(pending["running"])
                    self.assertEqual(pending.get("cancelling", False), not committed)
                finally:
                    release.set()
                answer = self.play(run_id=run)
                if committed:
                    self.assertIn("perf_id", answer)
                    self.assertNotIn("cancelled", answer)
                else:
                    self.assertTrue(answer["cancelled"])
                    self.assertFalse((self.game.state / performance.DATABASE).exists())
                    self.assertEqual([p.name for p in (self.game.state / "play").iterdir()], ["main-last.rbxl"])

    def test_discard_after_completion_does_not_claim_a_saved_reference_was_cancelled(self):
        self.reply = measured(output=["x" * mcp.MAX_OUTPUT])
        cursor = self.play(file="p.rbxl", perf=True)
        discarded = self.play(run_id=cursor["run_id"], cancel=True)
        self.assertTrue(discarded["discarded"])
        self.assertFalse(discarded["cancelled"])
        self.assertEqual(discarded["perf_id"], cursor["perf_id"])
        self.assertFalse(mcp.PLAYS)
