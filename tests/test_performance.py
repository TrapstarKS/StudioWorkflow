import hashlib
import json
import sqlite3
import stat
import tempfile
import threading
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import performance as perf


def script(site, wall=1.0, calls=1):
    return {"site": site, "wall_ms": wall, "calls": calls}


def report(device=None, *, frames=60, metrics=None, scripts=None, estimated=(), **extra):
    result = {"ok": True, "stopped": "steps done", "perf": {
        "schema": 1, "frames": frames, "metrics": {"wall_ms": 10} if metrics is None else metrics,
        "scripts": scripts or [], "estimated": list(estimated), "not_measured": [],
    }, **extra}
    if device:
        result["device"] = device
    return result


def partial(cause, device=None, **fields):
    result = report(device, metrics={"step_wall_ms": 12, "physics_ms": 2, "server_heap_bytes_last": 400}, **fields)
    del result["perf"]["scripts"]
    result["perf"].update(scripts_unavailable=cause, not_measured=["fixture note"])
    return result


def job(plan, result, **args):
    request = {"mode": "play", "perf": plan.options, "device": args.get("device"), "steps": args.get("steps"),
               "strict_apis": args.get("strict_apis", False), "probe": args.get("probe")}
    return SimpleNamespace(result=result, request=request, error=None, cancelled=False, lock=threading.Lock(),
                           perf_binary_sha256="a" * 64)


def binary_stat(**fields):
    return SimpleNamespace(**{"st_mode": stat.S_IFREG, "st_size": 5, "st_dev": 1, "st_ino": 2,
                              "st_mtime_ns": 3, "st_ctime_ns": 4, **fields})


class Options(unittest.TestCase):
    def test_disabled_does_not_touch_game_job_or_storage(self):
        for args in ({}, {"perf": False, "mode": "edit"}):
            self.assertIsNone(perf.prepare(None, args))
            perf.finish(None, None)
            perf.require_report(args, {})
        self.assertEqual(perf.normalize(), (None, None))

    def test_defaults_and_python_only_baseline(self):
        expected = dict(top=10, samples=8, scripts=True, memory=True, physics=True)
        self.assertEqual(perf.normalize(True), (expected, None))
        self.assertEqual(perf.normalize({}), (expected, None))
        for top, samples in ((1, 4), (50, 32)):
            value = dict(top=top, samples=samples, memory=False, baseline="perf-" + "a" * 32)
            options, baseline = perf.normalize(value)
            self.assertEqual(options, dict(expected, top=top, samples=samples, memory=False))
            self.assertEqual(baseline, value["baseline"])

    def test_errors_before_source_resolution(self):
        for value in (None, 0, 1, "", [], {"profile": True}, {"top": 0}, {"top": 51}, {"top": True},
                      {"samples": 3}, {"samples": 33}, {"samples": 8.0}, {"scripts": 1},
                      {"physics": None}, {"memory": "true"}, {"baseline": False}, {"baseline": None},
                      {"baseline": "../file"}, {"baseline": "perf-" + "1" * 32 + "\n"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                perf.prepare(None, {"perf": value})
        with self.assertRaisesRegex(ValueError, "mode"):
            perf.prepare(None, {"perf": True, "mode": "edit"})

    def test_old_binary_missing_all_or_part_of_the_report(self):
        for request, result in [
            ({"perf": True}, {"ok": True}), ({"perf": {}}, {"perf": {"schema": True}}),
            ({"perf": True, "device": "pc"}, report()),
            ({"perf": True, "device": ["pc", "phone"]}, {"runs": [report("pc")]}),
            ({"perf": True, "device": ["pc", "phone"]}, {"runs": [report("pc"), {"ok": True}]}),
        ]:
            with self.subTest(request=request), self.assertRaisesRegex(RuntimeError, "perf"):
                perf.require_report(request, result)


class Performance(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.state = self.root / ".studio-workflow"
        self.game = SimpleNamespace(root=self.root, state=self.state, place=lambda name: name or "fixture")

    def play(self, result=None, *, baseline=None, options=None, **args):
        value = dict(options or {})
        if baseline:
            value["baseline"] = baseline
        plan = perf.prepare(self.game, dict(args, perf=value))
        run = job(plan, report() if result is None else result, **args)
        perf.finish(plan, run)
        return run.result

    def compare(self, before, after, **args):
        reference = self.play(before, **args)["perf_id"]
        return self.play(after, baseline=reference, **args)["perf_comparison"]

    def test_equal_ignores_transport_decorations_and_source_version(self):
        before = self.play(report(place_source={"version": 1}), source="saved", wait=0, report="short")
        after = self.play(report(place_source={"version": 2}), baseline=before["perf_id"], source="saved",
                          seconds=10.0, speed="max", players=1, wait=10, limit=3, report="full")
        self.assertEqual(after["perf_comparison"]["status"], "equal")
        self.assertNotEqual(before["perf_id"], after["perf_id"])
        self.assertNotIn("metrics", after["perf_comparison"]["runs"][0])

    def test_disabled_script_collection_needs_no_list(self):
        before, after = report(), report()
        del before["perf"]["scripts"]
        del after["perf"]["scripts"]
        self.assertEqual(self.compare(before, after, options={"scripts": False})["status"], "equal")

    def test_known_unavailability_keeps_the_run_and_never_creates_a_store(self):
        with mock.patch.object(perf, "_save") as save, mock.patch.object(perf, "_compare") as compare:
            for cause in ("busy", "foreign", "interrupted"):
                with self.subTest(cause=cause):
                    result = partial(cause, perf_id="untrusted", perf_comparison={"status": "equal"})
                    raw = deepcopy(result["perf"])
                    self.assertIsNone(perf._snapshot(result, perf.DEFAULTS))
                    self.play(result)
                    self.assertIs(result["ok"], True)
                    self.assertEqual(result["perf"], raw)
                    self.assertNotIn("perf_id", result)
                    self.assertEqual(result["perf_comparison"], {"status": "inconclusive",
                                                                 "reason": f"scripts unavailable ({cause})"})
            save.assert_not_called()
            compare.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_any_unavailable_device_keeps_the_previous_reference_unchanged(self):
        args = {"device": ["pc", "phone"], "profile": "local"}
        before = {"ok": True, "runs": [report("pc"), report("phone")]}
        baseline = self.play(before, **args)["perf_id"]
        stored = (self.state / perf.DATABASE).read_bytes()
        with mock.patch.object(perf, "_save") as save, mock.patch.object(perf, "_compare") as compare:
            for cause in ("busy", "foreign", "interrupted"):
                for index in (0, 1):
                    with self.subTest(cause=cause, index=index):
                        runs = [report("pc"), report("phone")]
                        runs[index] = partial(cause, args["device"][index])
                        original = deepcopy(runs)
                        result = self.play({"ok": True, "runs": runs}, baseline=baseline, **args)
                        self.assertIs(result["ok"], True)
                        self.assertEqual(result["runs"], original)
                        self.assertNotIn("perf_id", result)
                        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
                        self.assertIn(cause, result["perf_comparison"]["reason"])
            save.assert_not_called()
            compare.assert_not_called()
        self.assertEqual((self.state / perf.DATABASE).read_bytes(), stored)
        after = self.play({"ok": True, "runs": [report("pc"), report("phone")]}, baseline=baseline, **args)
        self.assertEqual(after["perf_comparison"]["status"], "equal")

    def test_measured_empty_list_is_comparable_and_notes_never_substitute_for_a_marker(self):
        first, second = report(scripts=[]), report(scripts=[])
        for result in (first, second):
            result["perf"]["not_measured"] = ["scripts unavailable (busy)"]
        comparison = self.compare(first, second)
        self.assertEqual(comparison["status"], "equal")
        self.assertEqual(comparison["runs"][0]["sites_compared"], 0)
        del second["perf"]["scripts"]
        with self.assertRaisesRegex(RuntimeError, "perf.scripts"):
            self.play(second)

    def test_marker_requires_enabled_scripts_an_exact_reason_and_no_script_data(self):
        for cause in (None, False, 1, [], {}, "", "Busy", "foreign ", "missing", "interrupted\n"):
            with self.subTest(cause=cause), self.assertRaisesRegex(RuntimeError, "perf"):
                self.play(partial(cause))
        with self.assertRaisesRegex(RuntimeError, "perf"):
            self.play(partial("busy"), options={"scripts": False})
        for fields in ({"scripts": []}, {"scripts": None}, {"scripts": [script("fixture")]},
                       {"apis": []}, {"created": []}, {"remotes": []},
                       {"estimated": ["remote_bytes_estimated"]},
                       *({"metrics": {name: 0}} for name in ("script_wall_ms", "harness_resumes", "api_calls",
                                                            "instance_new", "remotes", "remote_messages_to_server"))):
            with self.subTest(fields=fields), self.assertRaisesRegex(RuntimeError, "perf"):
                result = partial("foreign")
                result["perf"].update(fields)
                self.play(result)
        self.assertFalse(self.state.exists())

    def test_partial_profile_still_requires_valid_metrics_limits_and_coverage(self):
        for fields in ({"schema": True}, {"schema": 2}, {"frames": True}, {"metrics": None},
                       {"metrics": {"physics_ms": float("nan")}},
                       {"metrics": {"step_wall_ms": False}}, {"estimated": None}, {"not_measured": [None]}):
            with self.subTest(fields=fields), self.assertRaisesRegex(RuntimeError, "perf"):
                result = partial("interrupted")
                result["perf"].update(fields)
                self.play(result)
        with self.assertRaisesRegex(RuntimeError, "perf"):
            self.play(partial("busy", engine_gaps={"total": -1}))
        self.assertFalse(self.state.exists())

    def test_wrong_script_types_without_a_marker_never_mean_unavailable(self):
        for value in (None, 0, False, "busy", {}):
            result = report()
            result["perf"]["scripts"] = value
            with self.subTest(value=value):
                with self.assertRaisesRegex(RuntimeError, "perf"):
                    perf.require_report({"perf": True}, result)
                with self.assertRaisesRegex(RuntimeError, "perf"):
                    self.play(result)
        self.assertFalse(self.state.exists())

    def test_inconclusive_device_does_not_mask_another_invalid_device(self):
        for first in (partial("busy", "pc"), report("pc", frames=0), report("pc", ok=False)):
            for second in (report("phone", metrics={"step_wall_ms": None}), partial(None, "phone"),
                           report("phone", scripts=[script("fixture", calls=True)]), {"device": "phone", "ok": True}):
                with self.subTest(first=first, second=second), self.assertRaisesRegex(RuntimeError, "perf"):
                    self.play({"ok": True, "runs": [first, second]}, device=["pc", "phone"])
        self.assertFalse(self.state.exists())

    def test_multiple_causes_are_bounded_and_a_failed_play_stays_failed(self):
        result = self.play({"ok": True, "runs": [partial("foreign", "pc"), partial("busy", "phone")]},
                           device=["pc", "phone"])
        self.assertEqual(result["perf_comparison"], {"status": "inconclusive",
                                                     "reason": "scripts unavailable (busy, foreign)"})
        failed = self.play(partial("busy", ok=False, failed_step=1))
        self.assertIs(failed["ok"], False)
        self.assertEqual(failed["failed_step"], 1)
        self.assertEqual(failed["perf_comparison"]["reason"], "run failed or incomplete")
        self.assertFalse(self.state.exists())

    def test_scenario_includes_source_players_profile_and_work(self):
        baseline = self.play()["perf_id"]
        for change in (dict(place="another"), dict(file="other.rbxl"), dict(local_scripts=True), dict(seconds=2),
                       dict(speed=1), dict(players=2), dict(user="a"), dict(probe="return 2"), dict(real_seconds=1),
                       dict(steps=[{"wait": 1}]), dict(device="phone"), dict(profile="local"), dict(allow_http=True),
                       dict(until="true"), dict(watch={"x": "2"}), dict(strict_apis=True)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "baseline"):
                perf.prepare(self.game, dict(change, perf={"baseline": baseline}))
        for key, value in (("scripts", False), ("physics", False), ("memory", False), ("samples", 10)):
            with self.assertRaisesRegex(ValueError, "baseline"):
                perf.prepare(self.game, {"perf": {"baseline": baseline, key: value}})

    def test_file_identity_uses_path_not_file_metadata(self):
        path = self.root / "scenario.rbxl"
        path.write_bytes(b"first")
        baseline = self.play(file=path.name)["perf_id"]
        path.write_bytes(b"second version")
        self.assertEqual(self.play(baseline=baseline, file=str(path))["perf_comparison"]["status"], "equal")
        with self.assertRaises(ValueError):
            self.play(baseline=baseline, file="other/scenario.rbxl")

    def track_fixture(self, path_stats, descriptor_stats, *, platform="nt", task=None):
        binary = self.root / "play_test"
        binary.write_bytes(b"first")
        path = mock.Mock(wraps=binary)
        path.stat.side_effect = path_stats
        host = SimpleNamespace(name=platform, fstat=mock.Mock(side_effect=descriptor_stats))
        if task is None:
            task = mock.Mock()
        task.raise_if_cancelled = mock.Mock()
        with mock.patch.object(perf, "os", host), mock.patch.object(perf, "Path", return_value=path), \
                mock.patch.object(perf, "_DIGESTS", {}):
            with perf.track_executable(task, binary):
                self.assertIsNone(task.perf_binary_sha256)
            if platform == "nt":
                self.assertEqual(perf._DIGESTS, {})
        return task.perf_binary_sha256

    def test_windows_hashes_stable_binary_with_different_stat_and_fstat_ctimes(self):
        created = {"st_birthtime_ns": 4}
        for on_path, on_descriptor in (({}, {}), (created, created), (created, {}), ({}, created)):
            with self.subTest(path=on_path, descriptor=on_descriptor):
                info = binary_stat(**on_path)
                opened = binary_stat(st_ctime_ns=5, **on_descriptor)
                digest = self.track_fixture([info] * 3, [opened] * 2)
                self.assertEqual(digest, hashlib.sha256(b"first").hexdigest())

    def test_windows_repeat_compares_equal_unless_descriptor_ctime_changes_during_read(self):
        info = binary_stat(st_birthtime_ns=4)
        opened = binary_stat(st_birthtime_ns=4, st_ctime_ns=5)

        def measure(after_read, **options):
            plan = perf.prepare(self.game, {"perf": options})
            run = job(plan, report())
            self.track_fixture([info] * 3, [opened, after_read], task=run)
            perf.finish(plan, run)
            return run.result

        baseline = measure(opened)["perf_id"]
        same = measure(opened, baseline=baseline)
        self.assertEqual(same["perf_comparison"]["status"], "equal")
        # The final descriptor ctime now matches the path, but differs from its own earlier value.
        changed = measure(info, baseline=baseline)
        self.assertEqual(changed["perf"], report()["perf"])
        self.assertEqual(changed["perf_comparison"]["status"], "inconclusive")
        self.assertIn("identity unavailable", changed["perf_comparison"]["reason"])
        self.assertNotIn("possible_regression", changed["perf_comparison"])

    def test_cross_source_identity_requires_matching_metadata(self):
        info = binary_stat(st_birthtime_ns=4)
        opened = binary_stat(st_birthtime_ns=4, st_ctime_ns=5)
        self.assertIsNone(self.track_fixture([info] * 3, [opened] * 2, platform="posix"))
        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_birthtime_ns"):
            with self.subTest(field=field):
                other = SimpleNamespace(**{**vars(opened), field: 9})
                self.assertIsNone(self.track_fixture([info] * 3, [other] * 2))
        invalid = binary_stat(st_ino=0)
        self.assertIsNone(self.track_fixture([invalid] * 3, [invalid] * 2))

    def test_windows_each_source_must_remain_stable_across_its_own_observations(self):
        info = binary_stat(st_birthtime_ns=4)
        opened = binary_stat(st_birthtime_ns=4, st_ctime_ns=5)
        for field in ("st_ctime_ns", "st_ino", "st_mtime_ns", "st_birthtime_ns"):
            changed_path = SimpleNamespace(**{**vars(info), field: 9})
            changed_descriptor = SimpleNamespace(**{**vars(opened), field: 9})
            with self.subTest(field=field, when="during read"):
                self.assertIsNone(self.track_fixture([info] * 3, [opened, changed_descriptor]))
            with self.subTest(field=field, when="after read"):
                self.assertIsNone(self.track_fixture([info, changed_path, info], [opened] * 2))
            with self.subTest(field=field, when="after launch"):
                self.assertIsNone(self.track_fixture([info, info, changed_path], [opened] * 2))

    def test_executable_cache_requires_stable_file_identity_and_change_time(self):
        path = self.root / "fixture"
        path.write_bytes(b"first")
        info = SimpleNamespace(st_mode=path.stat().st_mode, st_size=5, st_dev=1, st_ino=2,
                               st_mtime_ns=3, st_ctime_ns=4)
        host = SimpleNamespace(name="posix", fstat=lambda fd: info)
        task = mock.Mock()
        with mock.patch.dict(perf._DIGESTS, clear=True), mock.patch.object(perf, "os", host):
            first = perf._executable_digest(path, info, task)
            self.assertIsNotNone(first)
            with mock.patch.object(Path, "open", side_effect=AssertionError("unexpected second read")):
                self.assertEqual(perf._executable_digest(path, info, task), first)
            path.write_bytes(b"other")
            info.st_ctime_ns += 1
            self.assertNotEqual(perf._executable_digest(path, info, task), first)
            info.st_ctime_ns -= 1
            info.st_ino += 1
            self.assertNotEqual(perf._executable_digest(path, info, task), first)
            info.st_ino -= 1
            host.name = "nt"
            self.assertNotEqual(perf._executable_digest(path, info, task), first)
            host.name = "posix"
            for inode in range(10, 16):
                info.st_ino = inode
                perf._executable_digest(path, info, task)
            self.assertLessEqual(len(perf._DIGESTS), 4)

    def test_profile_access_and_reset_are_distinct_from_baseline(self):
        baseline = self.play(profile="saved")["perf_id"]
        with self.assertRaises(ValueError):
            self.play(baseline=baseline, profile="saved", reset_profile=True)
        for snapshot in (report(profile_note="copy"), report(profile={"mode": "snapshot"})):
            comparison = self.play(snapshot, profile="saved", baseline=baseline)["perf_comparison"]
            self.assertEqual(comparison["status"], "inconclusive")
            self.assertNotIn("runs", comparison)

    def test_changes_zero_estimates_and_noise(self):
        before = {"wall_ms": 10, "count": 0, "physics_ms": 10, "heap_bytes": 4, "small_ms": 0.01}
        after = {"wall_ms": 12, "count": 3, "physics_ms": 10.3, "heap_bytes": 6, "small_ms": 0.05}
        comparison = self.compare(*(report(metrics=data, estimated=["heap_bytes"]) for data in (before, after)))
        self.assertEqual(comparison["status"], "changed")
        self.assertEqual(comparison["noise"], {"timing_ms_floor": 0.1, "timing_percent": 5})
        changes = comparison["runs"][0]["metrics"]
        self.assertEqual(changes["wall_ms"], dict(before=10, after=12, delta=2, pct=20, signal="possible_regression"))
        self.assertNotIn("pct", changes["count"])
        self.assertEqual(changes["count"]["signal"], "increase")
        self.assertTrue(changes["heap_bytes"]["estimated"])
        self.assertEqual(changes["heap_bytes"]["signal"], "increase")
        self.assertEqual(changes["physics_ms"]["signal"], "within_noise")
        self.assertEqual(changes["small_ms"]["signal"], "within_noise")

    def test_noise_floor_includes_boundary_and_changed_coverage_is_explicit(self):
        before, after = report(metrics={"wall_ms": 1}), report(metrics={"wall_ms": 1.1})
        after["perf"]["not_measured"] = ["heap unavailable"]
        comparison = self.compare(before, after)
        self.assertEqual(comparison["status"], "inconclusive")
        self.assertNotIn("possible_regression", comparison)
        self.assertEqual(comparison["runs"][0]["metrics"]["wall_ms"]["signal"], "within_noise")

    def test_top_churn_preserves_aggregate_and_matches_sites_by_identity(self):
        before = report(metrics={"script_wall_ms": 100}, scripts=[script("gone", 80), script("same", 8)])
        after = report(metrics={"script_wall_ms": 120}, scripts=[script("same", 6, 2)])
        reference = self.play(before, options={"top": 2})["perf_id"]
        comparison = self.play(after, baseline=reference, options={"top": 1})["perf_comparison"]
        row = comparison["runs"][0]
        self.assertEqual(row["status"], "inconclusive")
        self.assertTrue(comparison["possible_regression"])
        self.assertEqual(row["metrics"]["script_wall_ms"]["signal"], "possible_regression")
        self.assertEqual(row["sites_unmatched"], {"before": 1, "after": 0})
        self.assertEqual(len(row["scripts"]), 1)
        self.assertEqual(row["scripts"][0]["rank"], 1)
        self.assertEqual(row["scripts"][0]["wall_ms"]["delta"], -2)
        self.assertEqual(row["scripts"][0]["calls"]["delta"], 1)

    def test_fixed_top_boundary_churn_keeps_unchanged_totals_without_a_regression(self):
        totals = {"script_wall_ms": 12, "script_resumes": 3, "step_wall_ms": 20}

        def sample(last, reverse=False):
            sites = [script("common", 4), script(last, 4)]
            return report(metrics=totals, scripts=sites[::-1] if reverse else sites)

        options = {"top": 2}
        baseline = self.play(sample("a"), options=options)["perf_id"]
        comparison = self.play(sample("b"), options=options, baseline=baseline)["perf_comparison"]
        row = comparison["runs"][0]
        self.assertEqual(comparison["status"], "inconclusive")
        self.assertEqual(row["status"], "inconclusive")
        self.assertIn("script sites", row["reason"])
        self.assertEqual(row["sites_unmatched"], {"before": 1, "after": 1})
        self.assertEqual(row["sites_compared"], 1)
        self.assertNotIn("scripts", row)
        for name, value in totals.items():
            change = row["metrics"][name]
            self.assertEqual((change["before"], change["after"], change["delta"]), (value, value, 0))
            self.assertEqual(change["signal"], "unchanged")
        for entry in (comparison, row):
            self.assertNotIn("possible_regression", entry)
        reordered = self.play(sample("a", reverse=True), options=options, baseline=baseline)["perf_comparison"]
        self.assertEqual(reordered["status"], "equal")
        self.assertNotIn("metrics", reordered["runs"][0])
        self.assertNotIn("sites_unmatched", reordered["runs"][0])

    def test_script_rank_follows_current_report_and_calls_are_neutral(self):
        before = report(scripts=[script("a", 8), script("b", 3)])
        after = report(scripts=[script("b", 9), script("a", 8, 3)])
        comparison = self.compare(before, after)
        changes = comparison["runs"][0]["scripts"]
        self.assertEqual(changes[0]["rank"], 1)
        self.assertEqual(changes[0]["wall_ms"]["delta"], 6)
        self.assertEqual(changes[1]["rank"], 2)
        self.assertEqual(changes[1]["calls"]["signal"], "increase")
        self.assertNotIn("wall_ms", changes[1])

    def test_all_devices_at_the_report_limits(self):
        devices = [f"{i}00x600" for i in range(1, 7)]
        metrics = {f"m{i}_ms": 2**63 for i in range(128)}
        scripts = [script(str(i), 1234.567, 2**63) for i in range(50)]

        def batch():
            return {"ok": True, "runs": [report(d, metrics=metrics, scripts=scripts) for d in devices]}

        comparison = self.compare(batch(), batch(), device=devices, options={"top": 50})
        self.assertEqual(comparison["status"], "equal")
        self.assertEqual(len(comparison["runs"]), 6)
        self.assertEqual(comparison["runs"][0]["sites_compared"], 50)

    def test_missing_or_changed_measurement_basis_is_not_equal_or_zero(self):
        for before, after in ((report(), report(metrics={})), (report(metrics={}), report(metrics={})),
                              (report(), report(estimated=["wall_ms"])), (report(), report(frames=59))):
            row = self.compare(before, after)["runs"][0]
            self.assertEqual(row["status"], "inconclusive")
            self.assertNotIn("metrics", row)

    def test_expanded_devices_match_across_reordering(self):
        pc, phone = "pc 1920x1080", "phone 750x390 touch"
        before = {"ok": True, "runs": [report(pc), report(phone, metrics={"wall_ms": 20})]}
        after = {"ok": True, "runs": [report(phone, metrics={"wall_ms": 21}), report(pc)]}
        baseline = self.play(before, device=["pc", "phone"])["perf_id"]
        comparison = self.play(after, baseline=baseline, device=["phone", "pc"])["perf_comparison"]
        self.assertEqual(comparison["runs"][0]["metrics"]["wall_ms"]["delta"], 1)
        self.assertEqual(comparison["runs"][1]["status"], "equal")
        self.assertEqual(self.compare(report(pc), report(phone), device="pc")["status"], "inconclusive")

    def test_cancelled_and_failed_jobs_leave_no_reference(self):
        plan = perf.prepare(self.game, {"perf": True})
        for attr, value in (("cancelled", True), ("abandoned", True), ("error", RuntimeError()), ("result", None)):
            task = job(plan, report())
            setattr(task, attr, value)
            perf.finish(plan, task)
            if task.result is not None:
                self.assertNotIn("perf_id", task.result)
                self.assertEqual(task.result["perf_comparison"]["status"], "inconclusive")
        for result in (report(ok=False), report(probe={"finished": False}), report(probe={"finished": True, "error": {}}),
                       report(kicked=[{}]), report(failed_step=2)):
            self.assertNotIn("perf_id", self.play(result))
            self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
        for second in (report("pc", ok=False), report("phone")):
            batch = {"ok": True, "runs": [report("phone"), second]}
            self.assertNotIn("perf_id", self.play(batch, device=["phone", "pc"]))
        self.assertFalse(self.state.exists())

    def test_strict_finish_rechecks_each_device_without_overwriting_evidence(self):
        args = {"strict_apis": True, "device": ["pc", "phone"]}
        valid = {"status": "pass", "complete": True, "coverage": "partial", "failures": 0,
                 "invalid_rows": 0, "uncertain": 0, "fired_names": 0}
        summary = {"status": "pass", "coverage": "partial", "failed_runs": 0, "inconclusive_runs": 0}
        pc = report("pc", api_diagnostics=valid)
        failed = dict(valid, status="fail", failures=1, reason="fixture")
        for diagnostics in ({}, dict(valid, complete=False), failed):
            with self.subTest(diagnostics=diagnostics), mock.patch.object(perf, "_save") as save:
                phone = partial("busy", "phone", api_diagnostics=diagnostics)
                result = {"ok": True, "runs": [deepcopy(pc), deepcopy(phone)], "api_diagnostics": dict(summary),
                          "perf_id": "untrusted", "perf_comparison": {"status": "equal"}}
                self.play(result, **args)
                once = deepcopy(result)
                self.play(result, **args)
                self.assertEqual(result, once)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["runs"][0], pc)
                self.assertIs(result["runs"][1]["ok"], False)
                self.assertEqual(result["runs"][1]["perf"], phone["perf"])
                if diagnostics == failed:
                    self.assertEqual(result["runs"][1]["api_diagnostics"], failed)
                self.assertNotIn("perf_id", result)
                self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
                save.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_strict_finish_requires_a_completed_probe_but_ignores_display_cuts(self):
        diagnostics = {"status": "pass", "complete": True, "coverage": "partial", "failures": 0,
                       "invalid_rows": 0, "uncertain": 0, "fired_names": 3}
        for fields in ({}, {"probe": {"finished": 1, "value": None}}, {"probe": {"finished": False}},
                       {"probe": {"finished": True, "value": None, "error": None}}):
            result = self.play(report(api_diagnostics=diagnostics, **fields), strict_apis=True, probe="fixture")
            self.assertIs(result["ok"], False)
            self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
            self.assertNotIn("perf_id", result)
        result = self.play(report(api_diagnostics=diagnostics, output_dropped=5, probe={"finished": True, "value": None}),
                           strict_apis=True, probe="fixture")
        self.assertIs(result["ok"], True)
        self.assertIn("perf_id", result)
        unchecked = self.play(report(api_diagnostics={}), strict_apis=False)
        self.assertIs(unchecked["ok"], True)
        self.assertIn("perf_id", unchecked)

    def test_root_cap_and_unfinished_required_repetition_override_success(self):
        step = {"i": 1, "ok": True, "times": 2}
        steps = [{"click": "Button", "times": 2}]
        batch = {"ok": True, "stopped": "time cap", "runs": [report(d, steps=[step]) for d in ("pc", "phone")]}
        for result, args in ((batch, {"device": ["pc", "phone"]}), (report(steps=[dict(step, done=1)]), {})):
            self.play(result, steps=steps, seconds=1, **args)
            self.assertIs(result["ok"], False)
            self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
            self.assertNotIn("perf_id", result)
        self.assertFalse(self.state.exists())

    def test_malformed_required_step_cannot_qualify_for_play_or_a_reference(self):
        step = {"i": 1, "ok": True}
        repeated = dict(step, times=2)
        cases = (
            (1, None), (1, {}), (1, []), (1, [None]), (1, [step, step]),
            (1, [{"ok": True}]), (1, [dict(step, i=True)]), (1, [dict(step, i=1.0)]),
            (1, [dict(step, i=2)]), (1, [{"i": 1}]), (1, [dict(step, ok=1)]),
            (1, [dict(step, ok=False, optional=True)]), (1, [dict(step, times=True)]),
            (1, [dict(step, done=True)]), (1, [dict(step, times=2)]),
            (2, [step]), (2, [dict(step, done=2)]), (2, [dict(repeated, times=2.0)]),
            (2, [dict(repeated, done=2.0)]), (2, [dict(repeated, done=3)]),
        )
        with mock.patch.object(perf, "_save") as save:
            for count, steps in cases:
                with self.subTest(count=count, steps=steps):
                    result = report(steps=steps, api_diagnostics={"status": "pass"})
                    self.play(result, steps=[{"wait": 1, "times": count}])
                    self.assertIs(result["ok"], False)
                    self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
                    self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
                    self.assertIs(result["steps"], steps)
                    self.assertNotIn("perf_id", result)
            save.assert_not_called()

    def test_missing_required_step_preserves_prior_failure_on_reconciliation(self):
        args = {"steps": [{"wait": 1}, {"wait": 2}]}
        result = report(ok=False, steps=[{"i": 1, "ok": False, "why": "fixture"}],
                        stopped="step 1 failed", api_diagnostics={"status": "fail", "reason": "fixture"})
        original = deepcopy(result)
        self.play(result, **args)
        reconciled = deepcopy(result)
        self.play(result, **args)
        self.assertEqual(result, reconciled)
        self.assertEqual(result.pop("perf_comparison")["status"], "inconclusive")
        self.assertEqual(result, original)
        self.assertFalse(self.state.exists())

    def test_ordinary_step_counts_follow_the_binary_normalization(self):
        actions = [{"wait": 1, "times": value} for value in (None, 1.75, 2.75, 3.0)]
        steps = [{"i": 1, "ok": True}, {"i": 2, "ok": True}, {"i": 3, "ok": True, "times": 2},
                 {"i": 4, "ok": True, "times": 3}]
        result = self.play(report(steps=steps), steps=actions)
        self.assertIs(result["ok"], True)
        self.assertIn("perf_id", result)
        with self.assertRaisesRegex(ValueError, "step times"):
            self.play(report(steps=steps[:1]), steps=[{"wait": 1, "times": True}])

    def test_log_loss_precludes_references_independent_of_reported_success(self):
        gap = {"kicks_incomplete": 1, "kicks_seen": 33}
        with mock.patch.object(perf, "_save") as save:
            for root, args in [
                (report(log_incomplete=gap), {}),
                ({"ok": True, "runs": [report("pc"), report("phone", log_incomplete=gap)]},
                 {"device": ["pc", "phone"]}),
                ({"ok": True, "log_incomplete": gap, "runs": [report("pc"), report("phone")]},
                 {"device": ["pc", "phone"]}),
            ]:
                result = self.play(root, **args)
                self.assertIs(result["ok"], False)
                self.assertNotIn("perf_id", result)
                self.assertEqual(result["perf_comparison"], {"status": "inconclusive", "reason": "incomplete log"})
            invalid = {"ok": True, "runs": [report("pc", log_incomplete=gap), report("phone", metrics={"x": None})]}
            with self.assertRaisesRegex(RuntimeError, "perf"):
                self.play(invalid, device=["pc", "phone"])
            save.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_script_errors_in_short_full_and_per_device_reports_keep_raw_data(self):
        baseline = self.play()["perf_id"]
        for fields in ({"errors": [{"message": "fixture"}]}, {"errors_more": 1},
                       {"errors": [], "errors_more": 2}, {"problems": {"errors": 1}},
                       {"problems": {}}, {"problems": {"errors": False}}):
            with self.subTest(fields=fields):
                result = report(metrics={"wall_ms": 1}, **fields)
                original = result["perf"]
                self.play(result, baseline=baseline)
                self.assertIs(result["ok"], True)
                self.assertIs(result["perf"], original)
                self.assertNotIn("perf_id", result)
                self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
                self.assertNotIn("runs", result["perf_comparison"])
        batch = {"ok": True, "runs": [report("pc"), report("phone", problems={"errors": 1})]}
        self.play(batch, device=["pc", "phone"])
        self.assertNotIn("perf_id", batch)
        self.assertEqual(batch["perf_comparison"]["reason"], "script errors")

    def test_clean_a_a_with_optional_action_repeats_and_probe(self):
        args = {"steps": [{"wait": 1, "optional": True}, {"wait": 1, "times": 3}], "probe": "fixture"}
        steps = [{"i": 1, "ok": True}, {"i": 2, "ok": True, "times": 3}]
        short = report(steps=steps, probe={"finished": True, "value": None}, warnings=["fixture"])
        full = report(steps=steps, probe={"finished": True, "value": None}, assets_failed=0,
                      engine_gaps={"total": 0}, problems={"errors": 0, "warnings": 1})
        baseline = self.play(short, **args)["perf_id"]
        self.play(full, baseline=baseline, **args)
        self.assertEqual(full["perf_comparison"]["status"], "equal")
        idle = self.compare(report(stopped="ran its 1 s"), report(stopped="ran its 1 s"))
        self.assertEqual(idle["status"], "equal")

    def test_partial_or_failed_steps_cannot_look_faster(self):
        args = {"steps": [{"wait": 1, "optional": True, "times": 3}]}
        complete = {"i": 1, "ok": True, "times": 3}
        baseline = self.play(report(steps=[complete]), **args)["perf_id"]
        for partial in (None, [], [None], [dict(complete, i=2)], [dict(complete, times=2)],
                        [dict(complete, ok=False, optional=True, done=1)], [dict(complete, ok=False)],
                        [dict(complete, errors=1)], [dict(complete, done=1)], [dict(complete, done=True)]):
            with self.subTest(steps=partial):
                result = report(metrics={"wall_ms": 1})
                if partial is not None:
                    result["steps"] = partial
                self.play(result, baseline=baseline, **args)
                self.assertIs(result["ok"], True)
                self.assertNotIn("perf_id", result)
                self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
                self.assertNotIn("runs", result["perf_comparison"])

    def test_invalid_or_missing_probe_and_zero_frames(self):
        for result in (report(), report(probe=None), report(probe="fixture"), report(probe={"finished": True}),
                       report(probe={"finished": 1, "value": None}), report(probe={"finished": False}),
                       report(probe={"finished": True, "error": None, "value": None})):
            self.play(result, probe="fixture")
            self.assertNotIn("perf_id", result)
            self.assertEqual(result["perf_comparison"]["reason"], "probe failed or incomplete")
        result = self.play(report(frames=0))
        self.assertNotIn("perf_id", result)
        self.assertFalse(self.state.exists())

    def test_sandbox_counts_are_separate_from_script_errors(self):
        for fields in ({"assets_failed": 2}, {"http_off": 1}, {"http_refused": 3}, {"engine_gaps": {"total": 4}}):
            with self.subTest(fields=fields):
                before = report(**fields)
                if "engine_gaps" in fields:
                    before["perf"]["gap_signature"] = "a" * 16
                self.assertEqual(self.compare(deepcopy(before), deepcopy(before))["status"], "equal")
                changed = self.compare(before, report(metrics={"wall_ms": 1}))
                self.assertEqual(changed["status"], "inconclusive")
                self.assertNotIn("metrics", changed["runs"][0])
                self.assertNotIn("possible_regression", changed)

    def test_uncertain_gap_coverage_on_either_side_prevents_equality_and_regressions(self):
        def gaps(**fields):
            result = report(engine_gaps={"total": 1})
            result["perf"].update(fields)
            return result

        known = gaps(gap_signature="0123456789abcdef")
        for signature in (False, 1, "A" * 16, "a" * 15, "b" * 17):
            with self.subTest(signature=signature):
                self.assertIsNone(perf._snapshot(gaps(gap_signature=signature), perf.DEFAULTS)["coverage"])
        for unknown in (gaps(), gaps(gap_signature=None)):
            with self.subTest(signature=unknown["perf"].get("gap_signature")):
                reference = self.play(unknown)
                self.assertEqual(reference["perf_comparison"]["status"], "inconclusive")
                for current in (deepcopy(unknown), deepcopy(known)):
                    result = self.play(current, baseline=reference["perf_id"])
                    comparison = result["perf_comparison"]
                    self.assertEqual(comparison["status"], "inconclusive")
                    self.assertIn("signature unavailable", comparison["runs"][0]["reason"])
                candidate = deepcopy(unknown)
                candidate["perf"]["metrics"]["wall_ms"] = 100
                comparison = self.compare(deepcopy(known), candidate)
                self.assertEqual(comparison["status"], "inconclusive")
                self.assertNotIn("possible_regression", comparison)
        self.assertEqual(self.compare(report(), report(engine_gaps={"total": 0}))["status"], "equal")
        for signature in (None, "a" * 16):
            inconsistent = report(engine_gaps={"total": 0})
            inconsistent["perf"]["gap_signature"] = signature
            self.assertEqual(self.compare(report(), inconsistent)["status"], "inconclusive")

    def test_gap_signature_matches_each_device_across_reordering(self):
        def device(name, signature, wall=10):
            run = report(name, engine_gaps={"total": 4}, metrics={"wall_ms": wall})
            run["perf"]["gap_signature"] = signature * 16
            return run

        before = {"ok": True, "runs": [device("pc", "a"), device("phone", "b")]}
        after = {"ok": True, "runs": [device("phone", "a", 90), device("pc", "a")]}
        comparison = self.compare(before, after, device=["pc", "phone"])
        phone, pc = comparison["runs"]
        self.assertEqual(comparison["status"], "inconclusive")
        self.assertEqual(pc["status"], "equal")
        self.assertIn("coverage changed", phone["reason"])
        self.assertNotIn("metrics", phone)
        self.assertNotIn("possible_regression", comparison)
        partial = {"ok": True, "runs": [device("phone", "b"), device("pc", "a", 100)]}
        del partial["runs"][0]["perf"]["gap_signature"]
        mixed = self.compare(before, partial, device=["pc", "phone"])
        self.assertEqual(mixed["status"], "inconclusive")
        self.assertNotIn("possible_regression", mixed)
        self.assertTrue(mixed["runs"][1]["possible_regression"])

    def test_counts_or_estimates_alone_do_not_establish_timing_equality(self):
        for fields in ({"metrics": {"calls": 3}}, {"metrics": {"wall_ms": 0}}, {"estimated": ["wall_ms"]}):
            self.assertEqual(self.compare(report(**fields), report(**fields))["status"], "inconclusive")

    def test_invalid_numbers_duplicate_sites_and_size_bounds(self):
        for result in (report(frames=False), report(metrics={"counter": True}), report(metrics={"ms": float("nan")}),
                       report(scripts=[script("x", float("inf"))]), report(scripts=[script("x", calls=True)]),
                       report(scripts=[script("x"), script("x")]), report(scripts=[script(str(i)) for i in range(11)]),
                       report(metrics={f"m{i}": i for i in range(129)})):
            with self.assertRaisesRegex(RuntimeError, "perf"):
                self.play(result)
        with mock.patch.object(perf, "MAX_BYTES", 12), self.assertRaises(ValueError):
            self.play()
        self.assertFalse(self.state.exists())

    def test_reference_is_private_and_workspace_local(self):
        marker = "PrivateFixtureValue"
        result = report(scripts=[script(marker)], output=[marker], log=str(self.root), player={"name": marker},
                        steps=[{"i": 1, "ok": True, "target": marker}], probe={"finished": True, "value": marker})
        result["perf"]["extra"] = marker * 10000
        baseline = self.play(result, file=marker + ".rbxl", steps=[{"fire": marker, "args": [marker]}],
                             profile=marker, user=marker, probe=marker)["perf_id"]
        self.assertRegex(baseline, perf.REFERENCE)
        data = (self.state / perf.DATABASE).read_bytes()
        for forbidden in (marker, self.root.name, "output", "player", ".rbxl"):
            self.assertNotIn(forbidden.encode(), data)
        self.game.state = self.root / "elsewhere"
        with self.assertRaisesRegex(ValueError, "workspace"):
            perf.prepare(self.game, {"perf": {"baseline": baseline}})
        self.assertFalse(self.game.state.exists())

    def test_expiration_retention_and_other_files(self):
        with mock.patch.object(perf, "MAX_REFERENCES", 2), mock.patch.object(perf.time, "time", return_value=10):
            first = self.play()["perf_id"]
            other = self.state / "notes"
            other.write_text("keep")
            self.play()
            latest = self.play()["perf_id"]
            with self.assertRaisesRegex(ValueError, "baseline"):
                self.play(baseline=first)
            perf.prepare(self.game, {"perf": {"baseline": latest}})
        with mock.patch.object(perf.time, "time", return_value=11 + perf.MAX_AGE):
            with self.assertRaisesRegex(ValueError, "expired"):
                self.play(baseline=latest)
            self.play()
        with closing(sqlite3.connect(self.state / perf.DATABASE)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM refs").fetchone(), (1,))
        self.assertEqual(other.read_text(), "keep")

    def test_rollback_does_not_lose_old_reference(self):
        baseline = self.play()["perf_id"]
        with mock.patch.object(perf, "_identifier", return_value=baseline), self.assertRaises(ValueError):
            self.play(report(metrics={"x": 3}))
        self.assertEqual(self.play(baseline=baseline)["perf_comparison"]["status"], "equal")

    def test_legacy_reference_with_no_host_identity_cannot_support_comparison(self):
        baseline = self.play()["perf_id"]
        with closing(sqlite3.connect(self.state / perf.DATABASE)) as db:
            original, = db.execute("SELECT data FROM refs WHERE id=?", (baseline,)).fetchone()
            record = json.loads(original)
            del record["executable"]
            data = perf._encode(record)
            legacy = perf._identifier(data)
            with db:
                db.execute("UPDATE refs SET id=?, data=? WHERE id=?", (legacy, data, baseline))
        result = self.play(report(metrics={"wall_ms": 150}), baseline=legacy)
        comparison = result["perf_comparison"]
        self.assertEqual(comparison["status"], "inconclusive")
        self.assertIn("identity unavailable", comparison["reason"])
        self.assertNotIn("possible_regression", comparison)
        new = self.play(report(metrics={"wall_ms": 150}), baseline=result["perf_id"])
        self.assertEqual(new["perf_comparison"]["status"], "equal")

    def test_invalid_reference_rejected_before_place_lookup_even_with_matching_id(self):
        baseline = self.play(report(scripts=[script("fixture")]))["perf_id"]
        self.game.place = mock.Mock(side_effect=AssertionError("source resolution"))
        with mock.patch.object(perf, "_store", side_effect=PermissionError("PrivateFixture")):
            with self.assertRaisesRegex(ValueError, "perf.baseline") as raised:
                perf.prepare(self.game, {"perf": {"baseline": baseline}})
            self.assertNotIn("PrivateFixture", str(raised.exception))
        with closing(sqlite3.connect(self.state / perf.DATABASE)) as db:
            original, = db.execute("SELECT data FROM refs WHERE id=?", (baseline,)).fetchone()

            def reject(data, *, identifier=None):
                identifier = identifier or perf._identifier(data)
                with db:
                    db.execute("UPDATE refs SET id=?, data=?", (identifier, data))
                with self.assertRaisesRegex(ValueError, "perf.baseline") as raised:
                    perf.prepare(self.game, {"perf": {"baseline": identifier}})
                self.assertNotIn("PrivateFixture", str(raised.exception))

            reject(original[:-1], identifier=baseline)
            for data in (b"", b"null", b"[]", b"{}", b"PrivateFixture", b"\xff", original[:-1],
                         b"[" * 2000 + b"]" * 2000, b" " * (perf.MAX_BYTES + 1),
                         b'{"snapshot":false,' + original[1:]):
                reject(data)
            for field, value in (("nonce", None), ("snapshot", 1), ("scenario", "PrivateFixture"),
                                 ("executable", None), ("executable", "A" * 32), ("executable", "short"),
                                 ("extra", 1), ("runs", []), ("runs", {}), ("runs", {"bad": {}})):
                record = json.loads(original)
                record[field] = value
                reject(perf._encode(record))
            for field, value in (("frames", 0), ("frames", True), ("frames", 2**64), ("limits", []),
                                 ("coverage", "short"), ("extra", "PrivateFixture"), ("metrics", []),
                                 ("scripts", {"PrivateFixture": [1, 2]})):
                record = json.loads(original)
                run = next(iter(record["runs"].values()))
                run[field] = value
                reject(perf._encode(record))
            for group, pairs in (("metrics", [None, [], [True, False], [1, 0], [float("inf"), False]]),
                                 ("scripts", [[-1, 1], [3, True], [3, 1.5], [3, 2**64], [3, 1, 0]])):
                for pair in pairs:
                    record = json.loads(original)
                    run = next(iter(record["runs"].values()))
                    run[group] = {"a" * 32: pair}
                    reject(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
            for field, count in (("runs", 7), ("metrics", 129), ("scripts", 51)):
                record = json.loads(original)
                parent = record if field == "runs" else next(iter(record["runs"].values()))
                item = next(iter(parent[field].values()))
                parent[field] = {f"{i:032x}": item for i in range(count)}
                reject(perf._encode(record))
        self.game.place.assert_not_called()

    def test_unexpected_table_or_excess_records_are_not_modified(self):
        for change in ("extra table", "too many rows"):
            self.game.state = self.root / change
            baseline = self.play()["perf_id"]
            with closing(sqlite3.connect(self.game.state / perf.DATABASE)) as db:
                with db:
                    if change == "extra table":
                        db.execute("CREATE TABLE unrelated (data TEXT)")
                    else:
                        db.executemany("INSERT INTO refs VALUES (?,0,?)",
                                       [(str(i), b"fixture") for i in range(perf.MAX_REFERENCES)])
                count = db.execute("SELECT count(*) FROM refs").fetchone()
                with self.assertRaises(ValueError):
                    perf.prepare(self.game, {"perf": {"baseline": baseline}})
                with self.assertRaises(ValueError):
                    self.play()
                self.assertEqual(db.execute("SELECT count(*) FROM refs").fetchone(), count)

    def test_unrelated_database_is_untouched(self):
        self.state.mkdir()
        with closing(sqlite3.connect(self.state / perf.DATABASE)) as db:
            db.execute("CREATE TABLE unrelated (data TEXT)")
            with self.assertRaisesRegex(ValueError, "Unrecognized"):
                self.play()
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [("unrelated",)])
