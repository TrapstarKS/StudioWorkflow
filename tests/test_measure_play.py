import copy
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location("measure_play", Path(__file__).with_name("measure_play.py"))
measure = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(measure)

HOST = {"platform": "darwin", "arch": "arm64", "release": "24", "python": "3.11.0", "series_sha256": "e" * 64}
LIMITS = {"RAYON_NUM_THREADS": "1", "CARGO_BUILD_JOBS": "1"}


def reply(slot):
    stores = {"mode": "local" if slot.startswith("base-") else "memory"}
    result = {"ok": True, "player": {"from": "default", "user_id": -1}, "datastores": stores,
              "http": "off", "seeded": [], "assets_failed": 0, "problems": {"errors": 0, "warnings": 0},
              "engine_gaps": {"total": 0, "items": []}, "output": ["synthetic output"]}
    if slot.endswith("-plain"):
        result.update(played_seconds=1.02, real_seconds=1.1)
    else:
        result.update(played_seconds=1.6, time={"played": 1.6, "real": 0.1}, stopped="steps done",
                      watch={"rolls": {"from": 0, "to": 2, "changes": 2, "values": [0, 1, 2]}},
                      steps=[{"i": 1, "ok": True, "t": 1.6, "click": "Reroll", "times": 2,
                              "target": "Hud.RerollButton", "changed": {"rolls": 2}}])
    if slot == "candidate-perf":
        result["perf"] = {
            "schema": 1, "frames": 96, "estimated": ["remote_bytes_estimated"], "not_measured": ["synthetic limit"],
            "scripts": [{"site": "synthetic site", "wall_ms": 4, "calls": 6}],
            "metrics": {"virtual_seconds": 1.6, "step_wall_ms": 16, "step_batches": 7, "observations": 2,
                        "script_wall_ms": 4, "script_resumes": 6, "script_sites": 1,
                        "remote_messages_to_server": 2, "remote_bytes_estimated": 0,
                        "physics_frames": 90, "physics_ms": 0.8},
            "trends": {"frames": [63, 96], "suspects": [], "series": {
                "server_heap_bytes": {"values": [100, 105]}, "client_tasks": {"values": [0, 1]}}},
        }
    return result


class MeasurementTest(unittest.TestCase):
    def setUp(self):
        self.spawn = self.enterContext(mock.patch.object(measure.subprocess, "Popen",
                                                         side_effect=AssertionError("unmocked process")))

    def test_fixed_requests(self):
        plain = {"allow_http": False, "seconds": 1}
        scripted = {"allow_http": False, "seconds": 5, "real_seconds": 8, "report": "full", "mode": "play",
                    "steps": [{"click": "Reroll", "times": 2}],
                    "on": "server", "watch": {"rolls": "player:GetAttribute('Rolls')"}}
        for build in ("base", "candidate"):
            self.assertEqual(measure.options(build + "-plain"), plain)
            self.assertEqual(measure.options(build + "-scripted"), scripted)
        self.assertEqual(measure.options("candidate-perf"), {**scripted, "perf": measure.PERF})
        with self.assertRaises(measure.Invalid):
            measure.options("base-perf")
        with self.assertRaises(measure.Invalid):
            measure.main(["sample", "base-plain", "binary", "hash", "series", "extra"])
        self.spawn.assert_not_called()

    def test_literal_extracted_without_importing_the_suite(self):
        literal = '<roblox version="4"></roblox>'
        with mock.patch.object(Path, "read_text", return_value=f"raise AssertionError\nSCRIPTED_PLACE = {literal!r}"):
            self.assertEqual(measure.literal_place(), literal.encode())
            with self.assertRaisesRegex(measure.Invalid, "unexpected player settings"):
                measure.fixture()
        with mock.patch.object(Path, "read_text", return_value="SCRIPTED_PLACE = make_place()"):
            with self.assertRaises(measure.Invalid):
                measure.fixture()
        self.spawn.assert_not_called()

    def test_every_slot_uses_the_same_offline_place_without_avatar_assets(self):
        literal = measure.literal_place()
        setting = b'<bool name="CharacterAutoLoads">false</bool>'
        self.assertEqual(measure.fixture().count(setting), 1)
        self.assertEqual(measure.fixture().replace(setting, b""), literal)
        with mock.patch.object(measure, "literal_place", return_value=measure.fixture()):
            with self.assertRaisesRegex(measure.Invalid, "unexpected player settings"):
                measure.fixture()

    def test_series_is_machine_specific_without_names(self):
        identity = SimpleNamespace(nodename="synthetic-machine", machine="arm64", release="24")
        with mock.patch.object(measure.sys, "platform", "darwin"), \
                mock.patch.object(measure.os, "uname", create=True, return_value=identity):
            first = measure.host("b" * 32)
            self.assertNotIn(b"synthetic-machine", measure.encoded(first))
            self.assertNotEqual(first, measure.host("c" * 32))
            identity.nodename = "second-machine"
            self.assertNotEqual(first, measure.host("b" * 32))
            with self.assertRaises(measure.Invalid):
                measure.host("label")

    def test_explicit_local_binary_hash_and_native_format(self):
        windows = measure.sys.platform == "win32"
        path = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / ("play_test.exe" if windows else "play_test")
        data = b"MZ12" if windows else bytes.fromhex("cffaedfe")
        path.write_bytes(data)
        expected = measure.digest(data)
        with mock.patch.object(measure.os, "access", return_value=True):
            self.assertEqual(measure.verified(path, expected), expected)
            for wrong, value in ((Path(path.name), expected), (path, "0" * 64), (path, "bad"), (path.parent, expected)):
                with self.subTest(wrong=wrong), self.assertRaises(measure.Invalid):
                    measure.verified(wrong, value)
            path.write_bytes(b"fake")
            with self.assertRaises(measure.Invalid):
                measure.verified(path, measure.digest(b"fake"))
        self.spawn.assert_not_called()

    def test_candidate_does_not_report_saved_files_without_a_profile(self):
        for stores in ({"mode": "local"}, {"mode": "memory", "folder": "unexpected"}):
            with self.assertRaises(measure.Invalid):
                measure.workload("candidate-plain", {**reply("candidate-plain"), "datastores": stores})

    def test_protocol_refuses_incomplete_work_or_changed_mode(self):
        for slot in sorted(measure.SLOTS):
            valid = reply(slot)
            self.assertEqual(measure.workload(slot, valid)["gap_count"], 0)
            for fields in ({"ok": False}, {"http": "on"}, {"profile": {}}, {"problems": {"errors": 1, "warnings": 0}},
                           {"steps_skipped": 1}, {"assets_failed": 1}, {"played_seconds": 0.2}, {"stopped": "timeout"},
                           {"engine_gaps": None}, {"player": {"from": "profile", "user_id": -1}}, {"perf": None}):
                with self.subTest(slot=slot, fields=fields), self.assertRaises(measure.Invalid):
                    measure.workload(slot, {**valid, **fields})
        for change in ({"ok": False}, {"times": 1}, {"done": 1}, {"t": 1}, {"target": "wrong"}, {"as": 2}):
            raw = reply("candidate-scripted")
            raw["steps"][0].update(change)
            with self.subTest(change=change), self.assertRaises(measure.Invalid):
                measure.workload("candidate-scripted", raw)

    def test_log_loss_overrides_ok_but_display_cuts_do_not(self):
        for slot in sorted(measure.SLOTS):
            raw = reply(slot)
            work = measure.workload(slot, raw)
            raw.update(output_dropped=4, not_covered=["synthetic limit"])
            self.assertEqual(measure.workload(slot, raw), work)
            with self.subTest(slot=slot), self.assertRaises(measure.Invalid):
                measure.workload(slot, {**raw, "log_incomplete": {"sequence_gap": True}})
            raw["problems"]["distinct_is_lower_bound"] = True
            with self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)

    def test_two_click_clock_and_default_player(self):
        slot = "base-scripted"
        for played in (1.5, 1.61, 1.601):
            raw = reply(slot)
            raw["played_seconds"] = raw["time"]["played"] = raw["steps"][0]["t"] = played
            with self.subTest(played=played), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)
        for identity in (-1.0, -2, 1):
            raw = reply(slot)
            raw["player"]["user_id"] = identity
            with self.subTest(identity=identity), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)

    def test_server_effect_required_only_in_scripted_play(self):
        for slot in sorted(measure.SLOTS):
            raw = reply(slot)
            if slot.endswith("-plain"):
                with self.subTest(slot=slot), self.assertRaises(measure.Invalid):
                    measure.workload(slot, {**raw, "watch": reply("base-scripted")["watch"]})
                continue
            self.assertIs(measure.workload(slot, raw)["server_effect_verified"], True)
            del raw["watch"]
            with self.subTest(slot=slot), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)
            raw = reply(slot)
            del raw["steps"][0]["changed"]
            with self.subTest(slot=slot), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)

    def test_two_deliveries_cannot_replace_a_complete_server_trace(self):
        slot = "candidate-perf"
        for change in ({"from": False}, {"from": 1}, {"to": 3}, {"changes": True}, {"changes": 2.0},
                       {"changes": 1}, {"values": [0, 2]}, {"values": [0, True, 2]}, {"values": [0, 0, 2]},
                       {"values": [0, 1, 2, 3]}, {"more": 1}):
            raw = reply(slot)
            raw["watch"]["rolls"].update(change)
            with self.subTest(change=change), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)
        raw = reply(slot)
        trace = raw["watch"]["rolls"]
        trace["seen"] = trace.pop("values")
        with self.assertRaises(measure.Invalid):
            measure.workload(slot, raw)
        for changes in (True, 1, 2.0, [0, 2]):
            raw = reply(slot)
            raw["steps"][0]["changed"]["rolls"] = changes
            with self.subTest(changes=changes), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)

    def test_old_or_partial_profiler_cannot_count_as_collection(self):
        with self.assertRaises(measure.Invalid):
            measure.workload("candidate-perf", reply("candidate-scripted"))
        for change in ({"schema": True}, {"frames": 95}, {"metrics": {}}, {"scripts": None}, {"scripts": []}):
            raw = reply("candidate-perf")
            raw["perf"].update(change)
            with self.subTest(change=change), self.assertRaises(measure.Invalid):
                measure.workload("candidate-perf", raw)
        raw = reply("candidate-perf")
        raw["perf"]["metrics"]["step_wall_ms"] = float("nan")
        with self.assertRaises(measure.Invalid):
            measure.workload("candidate-perf", raw)

    def test_unavailability_and_missing_observations_override_other_metrics(self):
        slot = "candidate-perf"
        for reason in ("busy", "foreign", "interrupted", None):
            raw = reply(slot)
            raw["perf"]["scripts_unavailable"] = reason
            with self.subTest(reason=reason), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)
        for section, key, value in (("metrics", "observations", 3), ("metrics", "step_batches", 0),
                                    ("metrics", "remote_messages_to_server", 1), ("metrics", "script_resumes", 7),
                                    ("trends", "frames", [63, 95]), ("trends", "suspects", None),
                                    ("trends", "series", {"instances": {"values": [10, 10]}})):
            raw = reply(slot)
            raw["perf"][section][key] = value
            with self.subTest(key=key), self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)
        raw = reply(slot)
        raw["perf"]["trends"]["series"]["client_tasks"]["values"][0] = None
        with self.assertRaises(measure.Invalid):
            measure.workload(slot, raw)

    def test_partial_physics_window_optional_counters_and_script_top(self):
        slot = "candidate-perf"
        raw = reply(slot)
        perf = raw["perf"]
        metrics = perf["metrics"]
        del metrics["remote_messages_to_server"], metrics["physics_ms"], metrics["physics_frames"]
        metrics.update(script_sites=6, physics_awake_parts_last=0)
        perf["scripts"] = [{"site": str(i), "calls": 1, "wall_ms": 0.8} for i in range(5)]
        evidence = measure.workload(slot, raw)["collection"]
        self.assertIsNone(evidence["physics_frames"])
        self.assertEqual(evidence["script_resumes"], 6)
        del metrics["physics_awake_parts_last"]
        with self.assertRaises(measure.Invalid):
            measure.workload(slot, raw)
        perf["physics"] = {"top_awake": [{"part": "synthetic part"}]}
        self.assertIsNone(measure.workload(slot, raw)["collection"]["physics_frames"])

    def record(self, slot, **counters):
        def fake_invoke(binary, folder, request, meter):
            self.assertIn(" ", folder.name)
            self.assertFalse(folder.name.isascii())
            self.assertEqual(request, {**measure.options(slot), "file": str(folder / "fixture.rbxlx")})
            self.assertEqual(Path(request["file"]).read_bytes(), b"synthetic fixture")
            return {**reply(slot), "file": request["file"]}, {"wall_ms": 100, **counters}, LIMITS.copy()

        sha = ("a" if slot.startswith("base") else "b") * 64
        with mock.patch.object(measure, "verified", return_value=sha), mock.patch.object(measure, "Windows"), \
                mock.patch.object(measure, "fixture", return_value=b"synthetic fixture"), \
                mock.patch.object(measure, "host", return_value=HOST.copy()), \
                mock.patch.object(measure, "invoke", side_effect=fake_invoke) as run:
            record = measure.sample(slot, Path("binary"), sha, "f" * 32)
        run.assert_called_once()
        self.assertFalse(run.call_args.args[1].exists())
        self.assertEqual(record["child_limits"], LIMITS)
        workload = measure.options(slot)
        workload.pop("perf", None)
        identity = measure.encoded({"request": workload, "child_limits": LIMITS})
        self.assertEqual(record["scenario_sha256"], measure.digest(b"synthetic fixture\0" + identity))
        report = measure.encoded(record)
        for field in (b"fixture", b"synthetic", b"GetAttribute", b"rolls", b"Reroll", b'"values"'):
            self.assertNotIn(field, report)
        self.spawn.assert_not_called()
        return record

    def test_pairs_and_missing_counters(self):
        for first, last in sorted(measure.PAIRS):
            before = self.record(first, user_ms=0, system_ms=5)
            after = self.record(last, user_ms=2, wall_ms=125)
            result = measure.compare(before, after)
            self.assertEqual(result["changes"]["wall_ms"], {"before": 100, "after": 125, "delta": 25, "pct": 25})
            self.assertEqual(result["changes"]["user_ms"], {"before": 0, "after": 2, "delta": 2})
            self.assertNotIn("system_ms", result["changes"])
            self.assertTrue({"gpu", "system_ms", "physical_disk_bytes", "cpu_utilization_pct", "thread_count"}
                            <= set(result["not_compared"]))

    def test_comparison_requires_known_child_limits_even_when_both_records_match(self):
        before, after = self.record("base-plain"), self.record("candidate-plain")
        for limits in (None, {}, {"RAYON_NUM_THREADS": "1"}, {**LIMITS, "RAYON_NUM_THREADS": "4"},
                       {**LIMITS, "CARGO_BUILD_JOBS": 1}, {**LIMITS, "EXTRA": "1"}):
            changed = {**after, "child_limits": limits}
            with self.subTest(limits=limits), self.assertRaisesRegex(measure.Invalid, "child limits"):
                measure.compare(before, changed)
            with self.subTest(both=limits), self.assertRaisesRegex(measure.Invalid, "child limits"):
                measure.compare({**before, "child_limits": limits}, changed)
        for sample in (before, after):
            del sample["child_limits"]
        with self.assertRaises(measure.Invalid):
            measure.compare(before, after)
        with self.assertRaisesRegex(measure.Invalid, "obsolete"):
            measure.compare({**before, "schema": 3}, {**after, "schema": 3})

    def test_reject_unrelated_samples_and_bad_statistics(self):
        before, after = self.record("candidate-scripted"), self.record("candidate-perf")
        for left, right in ((self.record("base-plain"), before), (self.record("base-scripted"), after), (before, before)):
            with self.assertRaises(measure.Invalid):
                measure.compare(left, right)
        for section, field, value in (("host", "series_sha256", "c" * 64), ("host", "arch", "x86_64"),
                                      ("host", "platform", "win32"), ("options", "allow_http", True),
                                      ("work", "gap_count", 1), ("work", "played_s", 1.7),
                                      ("stats", "wall_ms", True), ("stats", "wall_ms", float("inf")),
                                      ("collection", "frames", 12), ("collection", "observation_frames", [96]),
                                      ("collection", "observation_frames", [63, 65, 96]),
                                      ("collection", "scripts_unavailable", "busy"), (None, "schema", 1),
                                      (None, "log_incomplete", {}), (None, "binary_sha256", "a" * 64),
                                      (None, "scenario_sha256", "c" * 64)):
            changed = copy.deepcopy(after)
            (changed[section] if section else changed)[field] = value
            with self.subTest(field=field), self.assertRaises(measure.Invalid):
                measure.compare(before, changed)

    def test_matching_old_or_unverified_records_are_not_comparable(self):
        before, after = self.record("base-scripted"), self.record("candidate-scripted")
        for sample in (before, after):
            del sample["work"]["server_effect_verified"]
        with self.assertRaisesRegex(measure.Invalid, "unverified"):
            measure.compare(before, after)
        for sample in (before, after):
            sample["work"]["server_effect_verified"] = 1
        with self.assertRaisesRegex(measure.Invalid, "unverified"):
            measure.compare(before, after)
        for sample in (before, after):
            sample["work"]["server_effect_verified"] = True
            sample["schema"] = 2
        with self.assertRaisesRegex(measure.Invalid, "obsolete"):
            measure.compare(before, after)

    def test_complete_gap_list_required_even_when_only_perf_has_a_signature(self):
        rows = [{"class": "Synthetic", "member": str(i), "kind": "stub", "count": 1} for i in range(30)]
        for slot in sorted(measure.SLOTS):
            raw = reply(slot)
            if "perf" in raw:
                raw["perf"]["gap_signature"] = "c" * 16
            raw["engine_gaps"] = {"total": 30, "items": rows}
            signature = measure.workload(slot, raw)["gaps_sha256"]
            raw["engine_gaps"]["items"] = rows[::-1]
            self.assertEqual(measure.workload(slot, raw)["gaps_sha256"], signature)
            for gaps in ({"total": 31, "items": rows, "more": 1}, {"total": 31, "items": rows},
                         {"total": 30, "items": rows, "more": 1}, {"total": 29, "items": rows},
                         {"total": 0}, {"total": False, "items": []},
                         {"total": 1, "items": [{**rows[0], "count": True}]},
                         {"total": 1, "items": [{**rows[0], "count": 0}]}):
                with self.subTest(slot=slot, total=gaps["total"]), self.assertRaises(measure.Invalid):
                    measure.workload(slot, {**raw, "engine_gaps": gaps})

    def test_unknown_or_contradictory_profiler_coverage(self):
        slot = "candidate-perf"
        raw = reply(slot)
        for signature in (None, "a" * 16):
            raw["perf"]["gap_signature"] = signature
            with self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)
        raw = reply(slot)
        raw["engine_gaps"] = {"total": 1, "items": [{"class": "A", "member": "B", "kind": "stub", "count": 1}]}
        with self.assertRaises(measure.Invalid):
            measure.workload(slot, raw)
        for signature in (None, False, "bad"):
            raw["perf"]["gap_signature"] = signature
            with self.assertRaises(measure.Invalid):
                measure.workload(slot, raw)

    def test_same_gap_count_different_coverage(self):
        raw = reply("base-plain")
        row = {"class": "Synthetic", "member": "A", "kind": "stub", "count": 2}
        raw["engine_gaps"] = {"total": 1, "items": [row]}
        first, last = self.record("base-plain"), self.record("candidate-plain")
        first["work"] = measure.workload(first["slot"], raw)
        row["member"] = "B"
        raw["datastores"] = reply(last["slot"])["datastores"]
        last["work"] = measure.workload(last["slot"], raw)
        self.assertNotIn(b"Synthetic", measure.encoded(first))
        with self.assertRaisesRegex(measure.Invalid, "workload mismatch"):
            measure.compare(first, last)

    def test_compare_only_reads_bounded_records(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first, last = folder / "first.json", folder / "last.json"
        first.write_bytes(measure.encoded(self.record("base-plain")))
        last.write_bytes(measure.encoded(self.record("candidate-plain")))
        with mock.patch("builtins.print") as output:
            measure.main(["compare", str(first), str(last)])
        self.assertEqual(json.loads(output.call_args.args[0])["pair"], ["base-plain", "candidate-plain"])
        last.write_bytes(b" " * 8193)
        with self.assertRaises(measure.Invalid):
            measure.load_record(last)
        self.spawn.assert_not_called()


class ChildTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="SW Play ç ")))
        self.binary = self.folder / "never executed"
        self.child = mock.Mock(returncode=None, stdout=io.BytesIO(), stderr=io.BytesIO())
        self.spawn = self.enterContext(mock.patch.object(measure.subprocess, "Popen", return_value=self.child))
        self.clock = self.enterContext(mock.patch.object(measure, "time"))
        self.clock.monotonic.side_effect = lambda: 10.125 if self.spawn.called else 10
        self.clock.sleep.side_effect = [None]
        self.meter = mock.Mock()
        self.meter.read.side_effect = lambda pipe, size: pipe.read(size)
        self.meter.poll.return_value = None

    def invoke(self):
        return measure.invoke(self.binary, self.folder, {"allow_http": False}, self.meter)

    def test_same_private_limits_and_unicode_paths_for_all_slots_on_both_platforms(self):
        paths = ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA",
                 "LOCALAPPDATA", "XDG_CACHE_HOME", "KIUSTUDIO_STUDIO_DIR")
        for platform in ("darwin", "win32"):
            for slot in sorted(measure.SLOTS):
                inherited = {} if slot.startswith("base-") else {"RAYON_NUM_THREADS": "16", "CARGO_BUILD_JOBS": "8"}
                parent = {"SystemRoot": "synthetic root", "PATH": "unused", "SYNTHETIC_TOKEN": "unused",
                          "KIU_REAL_STORES": "1", "HOME": "parent", **inherited}
                original = parent.copy()
                with self.subTest(platform=platform, slot=slot), \
                        mock.patch.object(measure, "sys", SimpleNamespace(platform=platform)), \
                        mock.patch.object(measure, "os", SimpleNamespace(environ=parent)):
                    self.spawn.reset_mock()
                    self.spawn.return_value = SimpleNamespace(returncode=0, stdout=io.BytesIO(b"{}"), stderr=io.BytesIO())
                    self.meter.poll.return_value = {}
                    _, _, limits = measure.invoke(self.binary, self.folder, measure.options(slot), self.meter)
                    self.spawn.assert_called_once()
                    expected = {key: str(self.folder) for key in paths}
                    expected.update(LIMITS, KIU_LOCAL_STORES="1")
                    if platform == "win32":
                        expected["SystemRoot"] = original["SystemRoot"]
                    self.assertEqual(self.spawn.call_args.kwargs["env"], expected)
                    self.assertEqual(limits, LIMITS)
                    self.assertEqual(parent, original)

    def test_missing_or_conflicting_limits_prevent_spawn(self):
        for env in ({}, {**LIMITS, "RAYON_NUM_THREADS": "0"}, {**LIMITS, "CARGO_BUILD_JOBS": "2"}):
            with self.subTest(env=env), mock.patch.object(measure, "environment", return_value=env), \
                    self.assertRaisesRegex(measure.Invalid, "child limits"):
                self.invoke()
        self.spawn.assert_not_called()

    def test_one_child_minimal_environment_and_last_output(self):
        parent = {"SystemRoot": "synthetic root", "EXTRA": "synthetic", "KIU_REAL_STORES": "1", "KIU_PLACE_ID": "5",
                  "RAYON_NUM_THREADS": "12", "CARGO_BUILD_JOBS": "4", "SYNTHETIC_TOKEN": "unused"}
        original = parent.copy()

        def start(command, **opts):
            self.assertEqual(command, [str(self.binary)])
            self.assertEqual(opts["cwd"], self.folder)
            self.assertIs(opts["shell"], False)
            self.assertTrue(opts["close_fds"])
            self.assertEqual(json.load(opts["stdin"]), {"allow_http": False})
            env = opts["env"]
            self.assertFalse({"PATH", "KIU_REAL_STORES", "KIU_PLACE_ID", "EXTRA", "SYNTHETIC_TOKEN"} & env.keys())
            self.assertEqual({key: env[key] for key in LIMITS}, LIMITS)
            self.assertEqual(parent, original)
            self.assertEqual(env["KIU_LOCAL_STORES"], "1")
            for key in ("HOME", "TEMP", "APPDATA", "TMPDIR", "KIUSTUDIO_STUDIO_DIR"):
                self.assertEqual(env[key], str(self.folder))
            return self.child

        def poll(child):
            if not self.clock.sleep.called:
                return None
            child.returncode = 0
            child.stdout = io.BytesIO(b'{"ok":true}')
            child.stderr = io.BytesIO(b"discard")
            return {"system_ms": 3}

        self.spawn.side_effect = start
        self.meter.poll.side_effect = poll
        with mock.patch.object(measure, "os", SimpleNamespace(environ=parent)):
            self.assertEqual(self.invoke(), ({"ok": True}, {"wall_ms": 125, "system_ms": 3}, LIMITS))
        self.assertEqual(parent, original)
        self.spawn.assert_called_once()
        self.clock.sleep.assert_called_once_with(measure.POLL)
        self.child.kill.assert_not_called()
        self.assertTrue(self.child.stdout.closed and self.child.stderr.closed)

    def assert_reaped(self):
        self.spawn.assert_called_once()
        self.child.kill.assert_called_once_with()
        self.child.wait.assert_called_once_with(timeout=2)
        self.assertTrue(self.child.stdout.closed and self.child.stderr.closed)

    def test_timeout(self):
        self.clock.monotonic.side_effect = [0, measure.TIMEOUT + 1]
        with self.assertRaisesRegex(measure.Invalid, "timeout"):
            self.invoke()
        self.assert_reaped()

    def test_cancel_during_poll(self):
        self.meter.poll.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.invoke()
        self.assert_reaped()

    def test_cancel_during_spawn(self):
        def start(*args, **kwargs):
            measure.interrupt()
            return self.child

        self.spawn.side_effect = start
        with mock.patch.object(measure, "cancelled", False), self.assertRaises(KeyboardInterrupt):
            self.invoke()
        self.assert_reaped()

    def test_setup_failure(self):
        self.meter.setup.side_effect = OSError
        with self.assertRaises(OSError):
            self.invoke()
        self.assert_reaped()

    def test_stdout_limit(self):
        self.child.stdout = io.BytesIO(b"x" * (measure.STDOUT + 100))
        with self.assertRaisesRegex(measure.Invalid, "limit"):
            self.invoke()
        self.assertEqual(self.meter.read.call_args.args[1], 1)
        self.assert_reaped()

    def test_stderr_limit(self):
        self.child.stderr = io.BytesIO(b"x" * (measure.STDERR + 100))
        with self.assertRaisesRegex(measure.Invalid, "limit"):
            self.invoke()
        self.assertEqual(self.meter.read.call_args.args[1], 1)
        self.assert_reaped()

    def test_bad_json_on_success(self):
        self.child.returncode = 0
        self.meter.poll.return_value = {}
        self.child.stdout = io.BytesIO(b"{")
        with self.assertRaises(json.JSONDecodeError):
            self.invoke()
        self.child.kill.assert_not_called()
        self.assertTrue(self.child.stdout.closed and self.child.stderr.closed)

    def test_nonzero_exit_discards_output(self):
        self.child.returncode = 1
        self.meter.poll.return_value = {}
        self.child.stdout = io.BytesIO(b'{"ok":true}')
        self.child.stderr = io.BytesIO(b"opaque")
        with self.assertRaisesRegex(measure.Invalid, "^play_test failed$"):
            self.invoke()
        self.child.kill.assert_not_called()


class CountersTest(unittest.TestCase):
    def test_windows_reads_only_available_bytes(self):
        def peek(handle, buf, size, read, available, left):
            available._obj.value = 3
            return True

        meter = measure.Windows.__new__(measure.Windows)
        meter.handle = mock.Mock(return_value=37)
        meter.api = mock.Mock()
        meter.api.PeekNamedPipe.side_effect = peek
        pipe = mock.Mock()
        meter.read(pipe, 10)
        meter.read(pipe, 1)
        self.assertEqual(pipe.read.call_args_list, [mock.call(3), mock.call(1)])
        meter.api.PeekNamedPipe.side_effect = None
        meter.api.PeekNamedPipe.return_value = False
        with mock.patch.object(measure.ctypes, "get_last_error", create=True, side_effect=[109, 5]):
            self.assertIsNone(meter.read(pipe, 10))
            with self.assertRaises(measure.Invalid):
                meter.read(pipe, 10)

    def test_macos_wait4_reaps_one_pid_with_rss_in_bytes(self):
        child = SimpleNamespace(pid=42, returncode=None)
        usage = SimpleNamespace(ru_utime=0.125, ru_stime=0.25, ru_maxrss=8192, ru_inblock=3, ru_oublock=1)
        meter = measure.Darwin()
        with mock.patch.object(measure.os, "WNOHANG", 1, create=True), \
                mock.patch.object(measure.os, "wait4", create=True, side_effect=[(0, 0, None), (42, 0, usage)]) as wait, \
                mock.patch.object(measure.os, "waitstatus_to_exitcode", create=True, return_value=0):
            self.assertIsNone(meter.poll(child))
            self.assertEqual(meter.poll(child), {"user_ms": 125, "system_ms": 250, "peak_rss_bytes": 8192,
                                                 "block_in_ops": 3, "block_out_ops": 1})
        self.assertEqual(child.returncode, 0)
        self.assertEqual(wait.call_args_list, [mock.call(42, 1), mock.call(42, 1)])

    def test_windows_handle_times_transfers_and_observed_high_water(self):
        def times(handle, created, ended, kernel, user):
            self.assertEqual(handle, 37)
            kernel._obj.value, user._obj.value = 20000, 32500
            return True

        def transfers(handle, counters):
            counters[3], counters[4] = 512, 64
            return True

        child = mock.Mock(_handle=37)
        child.poll.side_effect = [None, 0, 0]
        meter = measure.Windows.__new__(measure.Windows)
        meter.api = mock.Mock()
        meter.api.GetProcessTimes.side_effect = times
        meter.api.GetProcessIoCounters.side_effect = transfers
        meter.api.K32GetProcessMemoryInfo.side_effect = [True, False, False]
        meter.setup(child)
        meter.memory.peak = 4096
        self.assertIsNone(meter.poll(child))
        self.assertEqual(meter.poll(child), {"user_ms": 3.25, "system_ms": 2, "peak_working_set_observed_bytes": 4096,
                                            "read_transfer_bytes": 512, "write_transfer_bytes": 64})
        meter.setup(child)
        meter.api.GetProcessTimes = meter.api.GetProcessIoCounters = mock.Mock(return_value=False)
        self.assertEqual(meter.poll(child), {})
