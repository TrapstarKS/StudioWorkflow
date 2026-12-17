import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import playtest

if __package__:
    from .test_play_binary import native_play_binary
    from .test_playtest import completed, disposable_studio
else:
    from test_play_binary import native_play_binary
    from test_playtest import completed, disposable_studio


SOURCE = Path(__file__).parent / "fixtures" / "api_parity" / "compare.py"
SPEC = importlib.util.spec_from_file_location("api_parity", SOURCE)
parity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parity)


TRACE = {"order": "start,spawn,return,defer,heartbeat"}
HITS = {"before": "Near", "after": "Far"}
ACTIVATION = {"front": 1, "back": 0}


def full_report(actions, values, status="pass"):
    entries = []
    for i, action in enumerate(actions, 1):
        entry = {"i": i, "ok": True}
        if "run" in action:
            code = action["run"]
            entry["run"] = code[:79] + "…" if len(code) > 80 else code
        else:
            entry["click"] = list(map(float, action["click"]))
        if action.get("as") == 2:
            entry["as"] = 2
        if i in values:
            entry["value"] = values[i]
        entries.append(entry)
    diagnostics = {"status": status, "complete": True, "coverage": "partial", "fired_names": 0,
                   "failures": int(status == "fail"), "uncertain": int(status == "inconclusive"), "invalid_rows": 0}
    report = {"ok": status == "pass", "steps": entries, "stopped": "steps done",
              "problems": {"errors": 0}, "api_diagnostics": diagnostics}
    if any("as" in action for action in actions):
        report["players"] = ["role-a", "role-b"]
    return report


class ParityTest(unittest.TestCase):
    def test_mock_recording_uses_disposable_places_and_client_input(self):
        def play(request):
            path = Path(request["file"])
            self.assertEqual(path.read_text(encoding="utf-8"), parity.PLACE)
            self.assertIs(request["allow_http"], False)
            self.assertIs(request["strict_apis"], True)
            self.assertEqual(request["report"], "full")
            self.assertNotIn("profile_dir", request)
            self.assertEqual(request["steps"][0]["on"], "client")
            self.assertEqual(request["steps"][1], {"click": [120, 120]})
            return full_report(request["steps"], {3: ACTIVATION})

        runner = mock.Mock(side_effect=play)
        observed = parity.record(runner, "mock", ["input"])
        self.assertFalse(Path(runner.call_args.args[0]["file"]).exists())
        self.assertEqual(observed["cases"]["input"], {"front": 1, "back": 0})
        self.assertEqual(observed["diagnostics"]["input"], "pass")

    def test_each_observation_is_compared_even_when_another_case_regresses(self):
        # Synthetic comparator inputs only.
        reference = {"source": "studio", "version": "mock", "cases": {
            "scheduler": TRACE, "can_query": HITS,
            "input": {"front": 1, "back": 0}, "streaming": {"enabled": True, "accepted": True},
        }}
        candidate = {"source": "play_test", "version": "mock", "cases": {
            **reference["cases"], "scheduler": {"order": "start,defer,return,spawn,heartbeat"},
            "input": {"front": True, "back": 0},
            "memory_store": {"present": True, "expired": False},
        }, "diagnostics": dict.fromkeys(parity.FIELDS, "pass")}
        report = parity.compare(reference, candidate, parity.FIELDS)
        self.assertEqual(report["status"], "fail")
        rows = report["cases"]
        self.assertEqual(rows["scheduler"]["differences"], {"order": {
            "expected": TRACE["order"], "actual": candidate["cases"]["scheduler"]["order"]}})
        self.assertEqual(rows["can_query"]["status"], "pass")
        self.assertEqual(rows["input"]["status"], "inconclusive")
        self.assertEqual(rows["deferred"]["status"], "inconclusive")
        self.assertEqual(rows["streaming"]["reason"], "delivery_not_observed")
        self.assertEqual(rows["memory_store"]["reference"], "contract")
        self.assertIn("expired", rows["memory_store"]["differences"])
        self.assertEqual(parity.compare(reference, candidate, ["can_query"])["status"], "pass")

    def test_missing_diagnostics_and_untagged_references_cannot_pass(self):
        observations = {"scheduler": TRACE}
        reference = {"source": "studio", "version": "mock", "cases": observations}
        candidate = {"source": "play_test", "version": "mock", "cases": observations}
        self.assertEqual(parity.compare(reference, candidate, ["scheduler"])["status"], "inconclusive")
        candidate["diagnostics"] = {"scheduler": "fail"}
        self.assertEqual(parity.compare(reference, candidate, ["scheduler"])["status"], "fail")
        with self.assertRaises(ValueError):
            parity.compare(candidate, candidate, ["scheduler"])

    def test_errored_step_is_not_a_recording(self):
        play = mock.Mock(return_value={"ok": False, "steps": [{"ok": False}]})
        observed = parity.record(play, "mock", ["deferred"])
        self.assertEqual(observed["cases"], {})
        self.assertEqual(observed["diagnostics"], {"deferred": "execution_error"})

    def test_interruption_overrides_success_at_record_and_compare_time(self):
        sample = TRACE
        reference = {"source": "studio", "version": "mock", "cases": {"scheduler": sample}}
        candidate = {"source": "play_test", "version": "mock", "cases": {"scheduler": sample},
                     "diagnostics": {"scheduler": "pass"}}
        report = full_report(parity.steps("scheduler"), {1: sample})
        for flag in ({"log_incomplete": {}}, {"log_incomplete": {"sequence_gap": True}},
                     {"probe": None}, {"probe": {"finished": False, "value": True}},
                     {"probe": {"finished": True}}, {"probe": {"finished": True, "error": None, "value": 0}}):
            with self.subTest(flag=flag):
                recorded = parity.record(mock.Mock(return_value={**report, **flag}), "mock", ["scheduler"])
                self.assertEqual(recorded["cases"], {})
                self.assertEqual(recorded["diagnostics"]["scheduler"], "execution_error")
                for a, b in ((reference, {**candidate, **flag}), ({**reference, **flag}, candidate)):
                    self.assertEqual(parity.compare(a, b, ["scheduler"])["status"], "inconclusive")
        for extra in ({"stopped": "time cap"}, {"api_diagnostics": {"complete": False, "status": "pass"}},
                      {"steps_skipped": 1}, {"problems": {"errors": 1}},
                      {"steps": [{**report["steps"][0], "errors": 1}]}):
            recorded = parity.record(mock.Mock(return_value={**report, **extra}), "mock", ["scheduler"])
            self.assertEqual(recorded["cases"], {})
        report.update(log_incomplete={}, api_diagnostics={"status": "fail", "complete": False})
        recorded = parity.record(mock.Mock(return_value=report), "mock", ["scheduler"])
        self.assertEqual(parity.compare(reference, recorded, ["scheduler"])["status"], "fail")

    def test_display_limits_and_null_return_are_compatible_with_a_complete_run(self):
        report = full_report(parity.steps("scheduler"), {1: TRACE})
        report.update(output_dropped=20, probe={"finished": True, "value": None},
                      problems={"errors": 0, "more": 3})
        recorded = parity.record(mock.Mock(return_value=report), "mock", ["scheduler"])
        self.assertEqual(recorded["diagnostics"]["scheduler"], "pass")

    def test_truncated_or_malformed_full_report_cannot_default_to_success(self):
        actions = parity.steps("scheduler")
        report = full_report(actions, {1: TRACE})
        for key in ("ok", "stopped", "api_diagnostics", "problems", "steps"):
            partial = report.copy()
            del partial[key]
            self.assertEqual(parity.observation("scheduler", actions, partial), ("execution_error", None), key)
        for change in ({"cancelled": True},
                       {"ok": 1}, {"ok": False}, {"failed_step": 1}, {"steps_skipped": False},
                       {"problems": {}}, {"problems": None}, {"runs": []}, {"kicked": [{}]},
                       {"steps": []}, {"steps": report["steps"] * 2}):
            self.assertEqual(parity.observation("scheduler", actions, {**report, **change}),
                             ("execution_error", None), change)
        for count in (False, None, 0.0, "0", [], -1, 1):
            broken = {**report, "problems": {"errors": count}}
            self.assertEqual(parity.observation("scheduler", actions, broken), ("execution_error", None), count)

    def test_strict_pass_needs_complete_evidence_even_if_the_sample_is_empty(self):
        actions = parity.steps("scheduler")
        report = full_report(actions, {1: TRACE})
        api = report["api_diagnostics"]
        api.update(fired_names=5, items=[])
        self.assertEqual(parity.observation("scheduler", actions, report), ("pass", TRACE))
        invalid = [{**api, "reason": "missing_snapshot"}]
        for field, bad in (("complete", 1), ("coverage", "unavailable"), ("fired_names", False),
                           ("fired_names", -1), ("failures", 1), ("uncertain", True), ("invalid_rows", 1)):
            invalid.append({k: v for k, v in api.items() if k != field})
            invalid.append({**api, field: bad})
        for diagnostic in invalid:
            broken = {**report, "api_diagnostics": diagnostic}
            self.assertEqual(parity.observation("scheduler", actions, broken), ("execution_error", None), diagnostic)

    def test_run_label_clips_only_beyond_eighty_unicode_characters(self):
        prefix = "⚙" * 78 + "📋"
        full = prefix + "α"
        clipped = prefix + "…"
        for text, label, wrong in ((full, full, clipped), (full + "β", clipped, full)):
            entry = {"i": 1, "ok": True, "run": label}
            self.assertTrue(parity.matches_step(1, {"run": text}, entry))
            self.assertFalse(parity.matches_step(1, {"run": text}, {**entry, "run": wrong}))

    def test_input_checks_the_actual_setup_click_and_readout_in_order(self):
        actions = parity.steps("input")
        entries = full_report(actions, {3: ACTIVATION})["steps"]
        self.assertEqual(entries[0]["run"][:40], entries[2]["run"][:40])
        self.assertNotEqual(entries[0]["run"], entries[2]["run"])
        for i, change in (
                (0, {"run": entries[2]["run"]}), (0, {"run": entries[0]["run"][:-1]}),
                (0, {"run": actions[0]["run"]}), (0, {"value": ACTIVATION}), (0, {"as": True}),
                (1, {"click": [121, 120]}), (1, {"click": [120, "120"]}), (1, {"click": [120]}),
                (1, {"click": [120, 120, 0]}), (1, {"click": "120,120"}), (1, {"as": 2}),
                (1, {"run": entries[0]["run"]}), (1, {"done": 0}), (1, {"times": 2}),
                (2, {"run": entries[0]["run"]}), (2, {"i": 2}), (2, {"errors": 1})):
            with self.subTest(i=i, change=change):
                report = full_report(actions, {3: ACTIVATION})
                report["steps"][i].update(change)
                self.assertEqual(parity.observation("input", actions, report), ("execution_error", None))
        report = full_report(actions, {3: ACTIVATION})
        report["steps"][1] = {"ok": True, "i": 2, "wait": 1}
        self.assertEqual(parity.observation("input", actions, report), ("execution_error", None))

    def test_complete_strict_results_survive_but_incomplete_failures_have_no_value(self):
        actions = parity.steps("scheduler")
        for status in ("fail", "inconclusive"):
            report = full_report(actions, {1: TRACE}, status)
            self.assertIs(report["ok"], False)
            self.assertEqual(parity.observation("scheduler", actions, report), (status, TRACE))
            del report["stopped"]
            failure = "fail" if status == "fail" else "execution_error"
            self.assertEqual(parity.observation("scheduler", actions, report), (failure, None))

    def test_placeholder_build_labels_are_not_recordings(self):
        reference = {"source": "studio", "version": "mock", "cases": {"input": ACTIVATION}}
        candidate = {**reference, "source": "play_test", "diagnostics": {"input": "pass"}}
        runner = mock.Mock()
        for label in ("", "  ", None, " REPLACE_WITH_STUDIO_BUILD ", "BUILD"):
            with self.assertRaises(ValueError):
                parity.compare({**reference, "version": label}, candidate, ["input"])
            with self.assertRaises(ValueError):
                parity.compare(reference, {**candidate, "version": label}, ["input"])
            with self.assertRaises(ValueError):
                parity.record(runner, label, ["input"])
        runner.assert_not_called()


class OptionalParityTest(unittest.TestCase):
    # Synthetic traces test the recording format. They are never written to a reference file.
    event = {"server": "ABE", "client1": "E", "client2": "ABE"}
    function = {"server": "request", "client2": True}
    initial = {"marker": "server", "child": False}
    written = {"marker": "client1", "child": True}
    visibility = {"before1": initial, "before2": initial, "client1": written, "server": initial, "client2": initial}
    lifecycle = {"copied": True, "skipped": True, "detached": True, "locked": True, "survived": True}

    def compare(self, case, expected, actual, diagnostic="pass"):
        a = {"source": "studio", "version": "synthetic", "cases": {case: expected}}
        b = {"source": "play_test", "version": "synthetic", "cases": {case: actual},
             "diagnostics": {case: diagnostic}}
        return parity.compare(a, b, [case])["cases"][case]

    def test_all_ten_cases_need_matching_action_labels_and_integer_positions(self):
        samples = {
            "scheduler": {1: TRACE}, "deferred": {1: {"synchronous": 0, "order": ""}},
            "can_query": {1: HITS}, "input": {3: ACTIVATION},
            "streaming": {1: {"enabled": True, "accepted": True}},
            "memory_store": {1: {"present": True, "expired": False}},
            "remote_event": {5: "ABE", 6: "ABE", 7: "E"},
            "remote_function": {2: True, 3: "request"},
            "visibility": {2: self.initial, 3: self.initial, 5: self.written, 6: self.initial, 7: self.initial},
            "lifecycle": {1: self.lifecycle},
        }
        self.assertEqual(samples.keys(), parity.FIELDS.keys())
        for case, values in samples.items():
            actions = parity.steps(case)
            report = full_report(actions, values)
            self.assertEqual(parity.observation(case, actions, report)[0], "pass", case)
            for change in ({"i": True}, {"i": 1.0}, {"i": 2}, {"ok": 1}, {"times": True}, {"done": False},
                           {"run": None}, {"wait": 0}, {"log_incomplete": None}, {"errors": False}):
                with self.subTest(case=case, change=change):
                    broken = full_report(actions, values)
                    broken["steps"][0].update(change)
                    self.assertEqual(parity.observation(case, actions, broken), ("execution_error", None))
            for entry in report["steps"]:
                for field in ("i", "ok", "run" if "run" in entry else "click"):
                    original = entry.pop(field)
                    self.assertEqual(parity.observation(case, actions, report), ("execution_error", None),
                                     (case, field))
                    entry[field] = original

    def test_invalid_controls_do_not_mask_measured_differences(self):
        for case, control, other in (
                ("input", ACTIVATION, {"front": 0, "back": 0}),
                ("input", ACTIVATION, {"front": 1, "back": 1}),
                ("scheduler", TRACE, {"order": "start,return,heartbeat"}),
                ("scheduler", TRACE, {"order": "start,spawn,return,heartbeat"}),
                ("scheduler", TRACE, {"order": "start,defer,return,spawn,spawn,heartbeat"}),
                ("deferred", {"synchronous": 0, "order": ""}, {"synchronous": 1, "order": "destroy"}),
                ("deferred", {"synchronous": 0, "order": ""}, {"synchronous": 0, "order": "destroy,destroy"}),
                ("can_query", HITS, {"before": "miss", "after": "miss"}),
                ("can_query", HITS, {"before": "Near", "after": "Near"}),
                ("streaming", {"enabled": True, "accepted": True}, {"enabled": False, "accepted": True})):
            with self.subTest(case=case, other=other):
                self.assertEqual(self.compare(case, other, other)["reason"], "invalid_reference_controls")
                self.assertEqual(self.compare(case, other, control)["status"], "inconclusive")
                mismatch = self.compare(case, control, other, "inconclusive")
                self.assertEqual(mismatch["status"], "fail")
                self.assertTrue(mismatch["differences"])
                self.assertEqual(self.compare(case, other, other, "fail")["status"], "fail")

    def test_unrepresentable_observations_cannot_match(self):
        for case, bad in (("input", {"front": -1, "back": 2}), ("input", {"front": 1.0, "back": 0}),
                          ("scheduler", {"order": ""}), ("scheduler", {"order": "start,heartbeat"}),
                          ("scheduler", {"order": "start,return,unknown,heartbeat"}),
                          ("deferred", {"synchronous": -1, "order": ""}),
                          ("deferred", {"synchronous": 1, "order": ""}),
                          ("deferred", {"synchronous": 0, "order": "unknown"}),
                          ("can_query", {"before": "", "after": "Far"})):
            self.assertEqual(self.compare(case, bad, bad)["status"], "inconclusive", bad)

    def test_order_and_recipient_come_from_the_independent_observation(self):
        for case, control in (("scheduler", {"order": "start,return,defer,spawn,heartbeat"}),
                              ("deferred", {"synchronous": 0, "order": ""}),
                              ("deferred", {"synchronous": 0, "order": "destroy,disconnect"}),
                              ("deferred", {"synchronous": 0, "order": "disconnect,destroy"}),
                              ("input", {"front": 0, "back": 1})):
            self.assertEqual(self.compare(case, control, control)["status"], "pass", control)

    def test_routing_requires_the_right_recipient_order_and_exact_tuple(self):
        match = self.compare("remote_event", self.event, self.event)
        self.assertEqual((match["status"], match["scope"]), ("pass", "routing_only"))
        for key, trace in (("client1", "AE"), ("client2", "BAE"), ("server", "?BE"),
                           ("client2", "A?E"), ("server", "AABE"), ("client2", "E")):
            with self.subTest(key=key, trace=trace):
                row = self.compare("remote_event", self.event, {**self.event, key: trace})
                self.assertEqual(row["status"], "fail")
                self.assertEqual(row["differences"], {key: {"expected": self.event[key], "actual": trace}})

    def test_missing_or_inactive_listeners_and_invalid_controls_cannot_match(self):
        for bad in (None, {}, {"server": "ABE", "client2": "ABE"}, {**self.event, "client1": ""},
                    {**self.event, "client2": "AB"}, {**self.event, "server": ["A", "B", "E"]},
                    {**self.event, "client1": "ABE"}, {**self.event, "latency": 0}):
            with self.subTest(bad=bad):
                self.assertEqual(self.compare("remote_event", bad, self.event)["status"], "inconclusive")
                self.assertEqual(self.compare("remote_event", bad, bad)["status"], "inconclusive")
        self.assertEqual(self.compare("remote_event", self.event, self.event, "inconclusive")["status"],
                         "inconclusive")
        with self.assertRaises(ValueError):
            parity.steps("../replication")

    def test_function_checks_both_request_and_reply_and_rejects_integer_boolean(self):
        self.assertEqual(self.compare("remote_function", self.function, self.function)["scope"], "routing_only")
        for change, expected in (({"client2": False}, "fail"), ({"client2": 1}, "inconclusive"),
                                 ({"server": "wrong_sender"}, "fail"), ({"server": "duplicate"}, "fail"),
                                 ({"server": "wrong_arguments"}, "fail"), ({"server": None}, "inconclusive")):
            row = self.compare("remote_function", self.function, {**self.function, **change})
            self.assertEqual(row["status"], expected)

    def test_equal_visibility_cannot_certify_isolation_and_leaks_are_localized(self):
        match = self.compare("visibility", self.visibility, self.visibility)
        self.assertEqual((match["status"], match["reason"]), ("inconclusive", "shared_data_model"))
        leaked = {**self.visibility, "server": self.written, "client2": self.written}
        row = self.compare("visibility", self.visibility, leaked)
        self.assertEqual(row["status"], "fail")
        self.assertEqual(set(row["differences"]), {"client2", "server"})
        self.assertEqual(self.compare("visibility", leaked, leaked)["status"], "inconclusive")
        for bad in (None, {"marker": "server", "child": 0}, {"marker": "server"}):
            candidate = {**self.visibility, "before2": bad}
            self.assertEqual(self.compare("visibility", self.visibility, candidate)["status"], "inconclusive")

    def test_lifecycle_is_discrete_and_requires_an_independent_reference(self):
        for expected, observed, status in ((None, self.lifecycle, "inconclusive"),
                                           (self.lifecycle, {**self.lifecycle, "copied": 1}, "inconclusive"),
                                           (self.lifecycle, {**self.lifecycle, "locked": False}, "fail"),
                                           (self.lifecycle, self.lifecycle, "pass")):
            self.assertEqual(self.compare("lifecycle", expected, observed)["status"], status)

    def test_record_serial_disposable_cases_with_explicit_actors_and_no_identity_output(self):
        self.assertEqual(parity.DEFAULT_CASES, ("scheduler", "deferred", "can_query", "input",
                                                "memory_store", "streaming"))
        paths = []
        plans = [
            ([0, 1, 2, 1, 0, 2, 1], {5: "ABE", 6: "ABE", 7: "E"}),
            ([0, 2, 0], {2: True, 3: "request"}),
            ([0, 1, 2, 1, 1, 0, 2], {2: self.initial, 3: self.initial, 5: self.written, 6: self.initial,
                                     7: self.initial}),
        ]

        def play(request):
            actors, values = plans[len(paths)]
            path = Path(request["file"])
            self.assertTrue(all(not prior.exists() for prior in paths))
            self.assertEqual(path.read_text(encoding="utf-8"), parity.PLACE)
            paths.append(path)
            self.assertEqual(request["players"], 2)
            self.assertIs(request["allow_http"], False)
            self.assertIs(request["strict_apis"], True)
            self.assertFalse({"profile", "profile_dir", "user", "capture_dir", "replication"} & request.keys())
            self.assertEqual([action["as"] if action["on"] == "client" else 0 for action in request["steps"]],
                             actors)
            self.assertTrue(all(action["run"] and 0 < action["timeout"] <= 4 for action in request["steps"]))
            return full_report(request["steps"], values)

        cases = {"remote_event": self.event, "remote_function": self.function, "visibility": self.visibility}
        recorded = parity.record(play, "mock", cases)
        self.assertEqual(recorded, {"source": "play_test", "version": "mock", "cases": cases,
                                    "diagnostics": dict.fromkeys(cases, "pass")})
        self.assertFalse(paths[-1].exists())

    def test_only_the_second_client_needs_an_explicit_actor_in_the_report(self):
        actions = parity.steps("remote_event")
        report = full_report(actions, {5: "ABE", 6: "ABE", 7: "E"})
        entries = report["steps"]
        self.assertEqual([step.get("as") for step in entries], [None, None, 2, None, None, 2, None])
        self.assertEqual(parity.observation("remote_event", actions, report), ("pass", self.event))
        for i in (2, 5):
            del entries[i]["as"]
            self.assertEqual(parity.observation("remote_event", actions, report), ("execution_error", None))
            entries[i]["as"] = 2

    def test_missing_second_client_or_misaligned_step_discards_observation(self):
        def invalid(request):
            report = full_report(request["steps"], {2: True, 3: "request"})
            report["steps"][1].update(fields)
            report.update(extra)
            return report

        for fields, extra in (({"as": 1}, {}), ({"as": 2.0}, {}), ({"i": 3}, {}), ({"ok": False}, {}),
                              ({"run": "unexpected side"}, {}), ({"probe": {"finished": False}}, {}),
                              ({"value": None}, {}), ({}, {"players": ["only"]}), ({}, {"log_incomplete": {}})):
            with self.subTest(fields=fields, extra=extra):
                recorded = parity.record(invalid, "mock", ["remote_function"])
                self.assertEqual(recorded["cases"], {})
                self.assertNotEqual(recorded["diagnostics"]["remote_function"], "pass")

    def test_process_failure_is_local_to_one_case_and_does_not_leak_output(self):
        play = mock.Mock(side_effect=[TimeoutError("discard this detail"),
                                      full_report(parity.steps("lifecycle"), {1: self.lifecycle})])
        recorded = parity.record(play, "mock", ["remote_function", "lifecycle"])
        self.assertEqual(recorded["cases"], {"lifecycle": self.lifecycle})
        self.assertEqual(recorded["diagnostics"], {"remote_function": "execution_error", "lifecycle": "pass"})
        self.assertNotIn("players", play.call_args.args[0])


class DiagnosticsEnvironmentTest(unittest.TestCase):
    def test_host_and_child_use_only_the_disposable_studio(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        selected = root / "play_test"
        self.enterContext(mock.patch(__name__ + ".native_play_binary", return_value=selected))
        self.enterContext(mock.patch.object(playtest, "play_binary", side_effect=AssertionError("unexpected lookup")))
        discover = self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        run = self.enterContext(mock.patch.object(playtest.play_process, "run", return_value=completed({"ok": True})))
        key = "KIUSTUDIO_STUDIO_DIR"
        for inherited in (None, disposable_studio(root)):
            with self.subTest(inherited=inherited), mock.patch.dict(os.environ):
                if inherited is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = inherited
                case = BinaryDiagnosticsTest()
                try:
                    case.setUp()
                    directory = Path(os.environ[key])
                    self.assertTrue(directory.is_absolute())
                    self.assertEqual(directory.parent, case.root)
                    self.assertTrue((directory / "content" / "fonts").is_dir())
                    case.play()
                    discover.assert_not_called()
                    self.assertEqual(run.call_args.args[0], [str(selected)])
                    self.assertEqual(run.call_args.kwargs["env"][key], str(directory))
                finally:
                    case.doCleanups()
                self.assertEqual(os.environ.get(key), inherited)
                self.assertFalse(directory.exists())


class BinaryDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.binary = native_play_binary()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"KIUSTUDIO_STUDIO_DIR": disposable_studio(self.root)}))
        self.place = self.root / "blank.rbxlx"
        self.place.write_text(parity.PLACE, encoding="utf-8")

    def play(self, **fields):
        return playtest.play_test({"file": str(self.place), "seconds": 3, **fields, "_binary": self.binary})

    def test_plain_probe_keeps_plain_report_and_fails_on_unemulated_read(self):
        result = self.play(probe="return game.Genre", strict_apis=True)
        self.assertNotIn("steps", result)
        self.assertIn("played_seconds", result)
        self.assertTrue(result["probe"]["finished"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["api_diagnostics"]["status"], "fail")
        self.assertIn("Genre", [row["member"] for row in result["engine_gaps"]["items"]])
        item = next(row for row in result["api_diagnostics"]["items"] if row["member"] == "Genre")
        self.assertEqual(item["kind"], "default-only")
        self.assertEqual(item["reason"], "unemulated")
        self.assertGreaterEqual(item["count"], 1)
        self.assertNotIn("side", item)

    def test_false_preserves_default_and_invalid_flag_precedes_profile_creation(self):
        plain = self.play(probe="return game.Genre", strict_apis=False)
        self.assertTrue(plain["ok"])
        self.assertNotIn("api_diagnostics", plain)
        profile = self.root / "unused"
        for extra in ({}, {"steps": []}):
            with self.assertRaisesRegex(ValueError, "strict_apis"):
                self.play(strict_apis="true", profile_dir=str(profile), **extra)
        self.assertFalse(profile.exists())

    def test_clean_api_result_is_scoped_to_recorded_gaps(self):
        clean = self.play(probe="return 1", strict_apis=True)
        self.assertTrue(clean["ok"], clean)
        self.assertEqual(clean["api_diagnostics"]["status"], "pass")
        self.assertEqual(clean["api_diagnostics"]["coverage"], "partial")

    def test_scripted_short_and_full_multi_device_reports(self):
        step = {"run": "return game.Genre"}
        short = self.play(steps=[step], strict_apis=True, limit=1)
        self.assertFalse(short["ok"])
        self.assertEqual(short["api_diagnostics"]["status"], "fail")
        self.assertIn("top", short["engine_gaps"])
        full = self.play(steps=[step], strict_apis=True, report="full", device=["phone", "pc"])
        self.assertFalse(full["ok"])
        self.assertEqual(full["api_diagnostics"]["failed_runs"], 2)
        self.assertEqual(full["api_diagnostics"]["status"], "fail")
        self.assertEqual(len(full["runs"]), 2)
        for run in full["runs"]:
            self.assertFalse(run["ok"])
            self.assertTrue(run["steps"][0]["ok"])
            self.assertIn("items", run["engine_gaps"])
            self.assertEqual(run["api_diagnostics"]["status"], "fail")

    def test_unstimulated_gamepad_listener_is_inconclusive(self):
        result = self.play(strict_apis=True, steps=[{
            "on": "client",
            "run": 'local UserInputService = game:GetService("UserInputService")\n'
                   'UserInputService.GamepadConnected:Connect(function() end)',
        }])
        self.assertTrue(result["steps"][0]["ok"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["api_diagnostics"]["status"], "inconclusive")
        listener = next(item for item in result["api_diagnostics"]["items"] if item["member"] == "GamepadConnected")
        self.assertEqual(listener["kind"], "event-unwired")
        self.assertEqual(listener["reason"], "stimulus_unknown")

    def test_disposable_probes_collect_typed_observations(self):
        data = parity.record(lambda request: self.play(**request), "local", parity.DEFAULT_CASES)
        for case in parity.DEFAULT_CASES:
            with self.subTest(case=case):
                self.assertTrue(parity.valid(case, data["cases"].get(case)), data)
        self.assertEqual(data["cases"]["can_query"], {"before": "Near", "after": "Far"})
        self.assertEqual(data["cases"]["input"], {"back": 0, "front": 1})
