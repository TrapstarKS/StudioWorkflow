"""Synthetic isolated Play messages only. No fixture, executable or workspace is needed."""

import copy
import json
import unittest

from studioworkflow import replication


def request():
    return {
        "file": "fixtures/Café 1.rbxlx",
        "replication": {"mode": "isolated", "clients": 2, "latency_frames": 1},
        "steps": [
            {"run": "return true", "on": "server", "timeout": 0.1},
            {"wait": 0.5},
            {"run": "return 2", "on": "client", "as": 2},
            {"run": "return 1", "on": "client"},
        ],
    }


def report():
    return {
        "ok": True, "stopped": "steps done",
        "replication": {"version": 1, "mode": "isolated", "clients": 2, "latency_frames": 1,
                        "worlds": 3, "frames": 32, "delivered": 0, "pending": 1},
        "steps": [
            {"i": 1, "ok": True, "on": "server", "value": True},
            {"i": 2, "ok": True, "wait": 0.5},
            {"i": 3, "ok": True, "on": "client", "as": 2, "value": 2},
            {"i": 4, "ok": True, "on": "client", "as": 1, "value": 1},
        ],
    }


class Requests(unittest.TestCase):
    def test_only_the_versioned_key_can_reach_stdin(self):
        args = request()
        del args["replication"]["latency_frames"]
        del args["steps"][0]["on"]
        original = copy.deepcopy(args)
        wrapped = replication.envelope(args)
        message = json.loads(json.dumps(wrapped, allow_nan=False))
        expected = request()
        expected["replication"]["latency_frames"] = 0
        expected["steps"][3]["as"] = 1
        self.assertEqual(message, {"replication_v1": expected})
        self.assertEqual(args, original)
        args["replication"]["clients"] = 5
        args["steps"][1]["wait"] = 9
        args["steps"][3]["as"] = 2
        self.assertEqual(wrapped["replication_v1"], expected)
        self.assertEqual(replication.normalize(expected), expected)
        with self.assertRaises(ValueError):
            replication.envelope(wrapped)

    def test_local_paths_and_boundaries(self):
        for file in ("place.rbxl", r"C:\Play files\ação.RBXLX", "/tmp/遊び 1.rbxl"):
            with self.subTest(file=file):
                args = request()
                args["file"] = file
                args["replication"].update(clients=8, latency_frames=120)
                args["steps"] = [{"run": "return 8", "on": "client", "as": 8, "timeout": 3600},
                                 {"wait": 3600}] + [{"wait": 0}] * 198
                self.assertEqual(replication.normalize(args), args)

    def test_missing_and_nonlocal_files(self):
        for file in (None, False, 1, [], "", "  ", ".rbxl", "a.rbxm", "a.rbxl/", "bad\0.rbxl",
                     "path.rbxl ", "a\ud800.rbxl", "https://host/a.rbxl", "file:///a.rbxl",
                     "a/../b.rbxl", "a/.. /b.rbxl", "COM¹.rbxl", "LPT4/b.rbxl", "CONOUT$.rbxl",
                     r"\\host\share\a.rbxl", "//host/share/a.rbxl", r"/\host\a.rbxl",
                     r"\\?\C:\a.rbxl", r"\\.\pipe\a.rbxl", "C:a.rbxl", "a:stream.rbxl", "NUL.rbxl"):
            with self.subTest(file=file), self.assertRaisesRegex(ValueError, "file"):
                replication.normalize(dict(request(), file=file))

    def test_rejects_other_origins_job_controls_or_side_effects_even_when_false_or_null(self):
        for key in ("source", "place", "profile", "profile_dir", "reset_profile", "user", "players",
                    "seed", "seed_from_real", "local_scripts", "allow_http", "capture_dir", "perf",
                    "strict_apis", "probe", "device", "mode", "on", "seconds", "real_seconds", "wait",
                    "run_id", "cancel", "report_offset", "binary", "_binary", "executable", "replication_v1",
                    "unknown"):
            for value in (None, False, "live"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    replication.envelope({**request(), key: value})

    def test_requires_every_field(self):
        for name in request():
            args = request()
            del args[name]
            with self.subTest(name=name), self.assertRaises(ValueError):
                replication.normalize(args)
        for args in (None, [], False, {}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                replication.normalize(args)

    def test_requires_isolated_mode_and_explicit_clients(self):
        for spec in (None, [], False, "isolated", {}, {"mode": "isolated"}, {"clients": 1},
                     {"mode": "shared", "clients": 2}, {"mode": "isolated", "clients": 1, "user": None}):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                replication.normalize(dict(request(), replication=spec))

    def test_strict_integer_options(self):
        for key, lo, hi in (("clients", 1, 8), ("latency_frames", 0, 120)):
            for value in (None, True, False, "2", 2.0, 1.5, lo - 1, hi + 1):
                args = request()
                args["replication"][key] = value
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    replication.normalize(args)

    def test_only_one_supported_action_per_step(self):
        run = {"run": "return true"}
        for steps in (None, {}, [], (run,), [run] * 201, [None], [{}], [{"run": ""}], [{"run": 1}],
                      [{"run": " \n"}], [{"run": "x\0y"}], [{"run": "\udfff"}], [{"capture": True}],
                      [{"wait": 1, "on": "server"}], [{"wait": 1, "as": 1}], [{"wait": 1, "timeout": 2}],
                      [dict(run, wait=0)], [dict(run, times=1)], [dict(run, optional=False)], [dict(run, typo=None)]):
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                replication.normalize(dict(request(), steps=steps))

    def test_client_identity_is_unambiguous(self):
        for fields in ({"on": "server", "as": 1}, {"as": 1}, {"on": "both"}, {"on": None},
                       *({"on": "client", "as": n} for n in (True, False, 2.0, 1.5, "1", 0, 3, None))):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                replication.normalize(dict(request(), steps=[{"run": "return true", **fields}]))

    def test_seconds_are_finite_numbers_in_range(self):
        for key, action, low in (("wait", {}, -0.01), ("timeout", {"run": "return 1"}, 0.099)):
            for value in (None, False, True, "2", float("nan"), float("inf"), -float("inf"), low, 3600.1, 10**500):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    replication.normalize(dict(request(), steps=[{**action, key: value}]))


class Reports(unittest.TestCase):
    def test_document_changes_and_drops_are_not_remote_deliveries(self):
        result = report()
        data = result["replication"]
        data.update(changes_pending=2, changes_delivered=3, dropped=1)
        self.assertIs(replication.require_report(request(), result), result)
        self.assertEqual((data["pending"], data["delivered"]), (1, 0))
        for key in ("changes_pending", "changes_delivered", "dropped"):
            for value in (False, 0.0, -1, "1", 2**64):
                with self.subTest(key=key, value=value), self.assertRaises(RuntimeError):
                    replication.require_report(request(), dict(result, replication={**data, key: value}))

    def test_pending_is_not_delivery(self):
        result = report()
        result["replication"].update(undelivered=0, changes_undelivered=0, extra_metric=1)
        result["not_stopped"] = []
        original = copy.deepcopy(result)
        self.assertIs(replication.require_report(request(), result), result)
        self.assertEqual(result, original)

    def test_success_cannot_include_interrupted_transfers(self):
        for key in ("undelivered", "changes_undelivered"):
            for value in (1, -1, False, 0.0, "0", None, 2**64):
                result = report()
                result["replication"][key] = value
                with self.subTest(key=key, value=value), self.assertRaisesRegex(RuntimeError, key):
                    replication.require_report(request(), result)

    def test_success_requires_every_world_to_have_stopped(self):
        for value in (["server"], ["client 2"], None, False, 0, "", {}):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "not_stopped"):
                replication.require_report(request(), dict(report(), not_stopped=value))

    def test_drops_can_precede_delivery_and_changes_also_need_latency(self):
        args = request()
        args["replication"]["latency_frames"] = 120
        result = report()
        data = result["replication"]
        data.update(latency_frames=120, dropped=2, changes_pending=1, changes_delivered=0)
        self.assertIs(replication.require_report(args, result), result)
        data.update(changes_pending=0, changes_delivered=1)
        with self.assertRaisesRegex(RuntimeError, "delivered"):
            replication.require_report(args, result)

    def test_pending_includes_the_final_send_even_at_zero_latency(self):
        args = request()
        args["replication"]["latency_frames"] = 0
        result = report()
        data = result["replication"]
        data.update(latency_frames=0, pending=1, changes_pending=65_535, changes_delivered=2,
                    delivered=65_537, dropped=1)
        self.assertIs(replication.require_report(args, result), result)
        data["changes_pending"] += 1
        with self.assertRaisesRegex(RuntimeError, "pending"):
            replication.require_report(args, result)
        data["changes_pending"] = 0
        data["delivered"] = 2 * data["frames"] * 65_536 - 1
        with self.assertRaisesRegex(RuntimeError, "delivered"):
            replication.require_report(args, result)

    def test_game_errors_can_be_caught_or_occur_outside_steps(self):
        result = report()
        result["errors"] = [{"world": "server", "message": "rejected", "count": 2, "t": 0.3},
                            {"world": "client 2", "message": "startup", "count": 1, "t": 0.1}]
        result["steps"][2].update(errors=1, value={"ok": False})
        original = copy.deepcopy(result)
        self.assertIs(replication.require_report(request(), result), result)
        self.assertEqual(result, original)

    def test_display_limits_do_not_change_step_error_totals(self):
        result = report()
        result["steps"][1]["errors"] = 20
        groups = [{"world": "server", "message": str(i), "count": 1, "t": 0.1} for i in range(12)]
        # Warnings may have used most of the per-world slots.
        result["errors"] = groups[:1]
        self.assertIs(replication.require_report(request(), result), result)
        result["errors_unsampled"] = [{"world": "server", "groups": 2, "count": 19}]
        self.assertIs(replication.require_report(request(), result), result)
        result.update(errors=groups, errors_more=3)
        result["errors_unsampled"].append({"world": "client 1", "groups": 1, "count": 2})
        self.assertIs(replication.require_report(request(), result), result)
        for more in (True, -1, 1.5, "3", 2**64):
            with self.subTest(more=more), self.assertRaisesRegex(RuntimeError, "errors_more"):
                replication.require_report(request(), dict(result, errors_more=more))

    def test_unsampled_errors_can_be_the_only_world_evidence(self):
        result = report()
        result["steps"][1]["errors"] = 2
        result["errors_unsampled"] = [{"world": "client 2", "groups": 0, "count": 3,
                                       "groups_is_lower_bound": True, "extra_metric": 1}]
        original = copy.deepcopy(result)
        self.assertIs(replication.require_report(request(), result), result)
        self.assertEqual(result, original)
        result["errors"] = []
        self.assertIs(replication.require_report(request(), result), result)

    def test_unsampled_totals_are_unique_and_bounded_by_occurrences(self):
        row = {"world": "server", "groups": 1, "count": 2}
        for rows in (None, {}, [None], [row, dict(row)], [dict(row, world="client 3")],
                     [{"world": "server", "count": 2}], [dict(row, groups=3, groups_is_lower_bound=True)],
                     [dict(row, groups_is_lower_bound=1)], [dict(row, groups_is_lower_bound=None)],
                     *([dict(row, count=n)] for n in (0, -1, True, 2.0, "2", 2**64)),
                     *([dict(row, groups=n)] for n in (0, -1, True, 1.0, "1", 3))):
            with self.subTest(rows=rows), self.assertRaisesRegex(RuntimeError, "errors_unsampled"):
                replication.require_report(request(), dict(report(), errors_unsampled=rows))
        result = dict(report(), errors=[{"world": "server", "count": 1, "message": "caught"}],
                      errors_unsampled=[dict(row, count=2**64 - 1)])
        with self.assertRaisesRegex(RuntimeError, "errors"):
            replication.require_report(request(), result)

    def test_malformed_world_errors_cannot_hide_behind_ok(self):
        group = {"world": "client 1", "message": "caught", "count": 1, "t": 0.5}
        for groups in (True, 2, {}, None, [None], [group] * 13, [dict(group, world="client 3")],
                       [group, dict(group, count=2**64 - 1)],
                       [dict(group, message=None)], [{"message": "caught", "world": "server"}],
                       *([dict(group, count=n)] for n in (0, -1, 1.0, True, "1", 2**64))):
            with self.subTest(groups=groups), self.assertRaisesRegex(RuntimeError, "errors"):
                replication.require_report(request(), dict(report(), errors=groups))
        with self.assertRaisesRegex(RuntimeError, "errors_more"):
            replication.require_report(request(), dict(report(), errors=[group], errors_more=1))
        for key in ("errors", "errors_unsampled"):
            result = report()
            result["replication"][key] = [group]
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "replication.errors"):
                replication.require_report(request(), result)

    def test_step_errors_need_a_count_and_world_evidence(self):
        result = report()
        result["steps"][1]["errors"] = 1
        with self.assertRaisesRegex(RuntimeError, "errors"):
            replication.require_report(request(), result)
        result["errors"] = [{"world": "server", "message": "caught", "count": 1, "t": 0.2}]
        for value in (None, True, [], -1, 1.0, "1", 2**64):
            result["steps"][1]["errors"] = value
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "step 2 errors"):
                replication.require_report(request(), result)

    def test_transport_failure_preserves_partial_evidence(self):
        result = report()
        result.update(ok=False, stopped="queue full", failed_step=1, steps_skipped=3, log_incomplete=True)
        result["errors_unsampled"] = [{"world": "server", "groups": 0, "count": 3, "groups_is_lower_bound": True}]
        result["steps"] = [{"i": 1, "on": "server", "ok": False, "why": "queue full", "errors": 1}]
        result["replication"].update(dropped=1, changes_delivered=0, changes_pending=65_535)
        original = copy.deepcopy(result)
        self.assertIs(replication.require_report(request(), result), result)
        self.assertEqual(result, original)

    def test_delivery_requires_the_latency_to_have_elapsed(self):
        args = request()
        args["replication"]["latency_frames"] = 40
        result = report()
        result["replication"].update(latency_frames=40, frames=39)
        self.assertIs(replication.require_report(args, result), result)
        result["replication"].update(delivered=1, pending=0)
        with self.assertRaisesRegex(RuntimeError, "delivered"):
            replication.require_report(args, result)
        result["replication"]["frames"] = 40
        self.assertIs(replication.require_report(args, result), result)

    def test_frames_cover_all_numeric_waits_including_a_subframe(self):
        args = request()
        result = report()
        args["steps"].append({"wait": 0.001})
        result["steps"].append({"i": 5, "ok": True, "wait": 0.001})
        result["replication"]["frames"] = 30
        with self.assertRaisesRegex(RuntimeError, "frames"):
            replication.require_report(args, result)
        result["replication"]["frames"] = 31
        self.assertIs(replication.require_report(args, result), result)

    def test_one_client_default_latency_and_no_traffic(self):
        args = {"file": "one.rbxl", "replication": {"mode": "isolated", "clients": 1}, "steps": [{"wait": 0}]}
        result = report()
        result["steps"] = [{"i": 1, "ok": True, "wait": 0}]
        result["replication"].update(clients=1, latency_frames=0, worlds=2, frames=0, pending=0)
        self.assertIs(replication.require_report(args, result), result)

    def test_preserves_explicit_failures_without_demanding_success_fields(self):
        for result in ({"error": "file is required"}, {"ok": False, "error": "unsupported"},
                       {"ok": False, "stopped": "broken link", "steps": [], "steps_skipped": 4,
                        "not_stopped": ["client 1"],
                        "replication": {"delivered": 0, "pending": 0, "undelivered": 2, "changes_undelivered": 1}},
                       {"ok": False, "stopped": "step failed", "steps": [{"i": 1, "ok": False, "why": "timeout"}]}):
            with self.subTest(result=result):
                original = copy.deepcopy(result)
                self.assertIs(replication.require_report(request(), result), result)
                self.assertEqual(result, original)

    def test_missing_or_contradictory_success(self):
        for result in (None, [], {}, {"ok": True}, {"error": ""}, {"ok": 0},
                       {"ok": True, "stopped": "steps done", "steps": report()["steps"]}):
            with self.subTest(result=result), self.assertRaises(RuntimeError):
                replication.require_report(request(), result)
        for flag in ({"ok": 1}, {"error": "unsupported"}, {"runs": []}, {"failed_step": 1}, {"steps_skipped": 1},
                     {"file": "different.rbxl"}, {"shared": True},
                     {"stopped": "time cap"}, {"cancelled": True}, {"kicked": [1]}, {"kicked_more": 1},
                     {"log_incomplete": {}}):
            with self.subTest(flag=flag), self.assertRaises(RuntimeError):
                replication.require_report(request(), {**report(), **flag})

    def test_all_evidence_required_and_strictly_typed(self):
        for key, value in report()["replication"].items():
            invalid = [None, "shared", True, False, -1, 2**64]
            if type(value) is int:
                invalid.extend((float(value), str(value)))
            for replacement in invalid:
                result = report()
                if replacement is None:
                    del result["replication"][key]
                else:
                    result["replication"][key] = replacement
                with self.subTest(key=key, replacement=replacement), self.assertRaises(RuntimeError):
                    replication.require_report(request(), result)

    def test_shared_or_different_scenario(self):
        for changes in ({"version": 2}, {"mode": "shared"}, {"worlds": 1}, {"worlds": 2},
                        {"status": "inconclusive"}, {"supported": False}, {"error": "no isolated worlds"},
                        {"clients": 1, "worlds": 2}, {"latency_frames": 0}, {"shared": True}, {"complete": False}):
            result = report()
            result["replication"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                replication.require_report(request(), result)

    def test_missing_extra_or_reordered_steps(self):
        steps = report()["steps"]
        for rows in (None, {}, [], steps[:-1], steps + steps[:1], steps[::-1], [None] * 4):
            with self.subTest(rows=rows), self.assertRaises(RuntimeError):
                replication.require_report(request(), dict(report(), steps=rows))

    def test_run_labels_must_match_when_present(self):
        args = request()
        result = report()
        code = args["steps"][0]["run"] = 'return "' + "é" * 90 + '"'
        for label in (True, code, code[:79] + "…"):
            result["steps"][0]["run"] = label
            self.assertIs(replication.require_report(args, result), result)
        result["steps"][0]["run"] = "return false"
        with self.assertRaisesRegex(RuntimeError, "step 1 run"):
            replication.require_report(args, result)

    def test_each_step_must_succeed_in_the_requested_world(self):
        for index, change in ((0, {"i": True}), (0, {"ok": 1}), (0, {"ok": False}), (0, {"times": 2}),
                              (0, {"done": False}), (0, {"why": "timeout"}), (0, {"as": 1}),
                              (0, {"capture": True}), (0, {"run": False}), (1, {"status": "unsupported"}),
                              (0, {"on": "client"}), (1, {"wait": 1}), (1, {"run": True}), (1, {"value": 1}),
                              (2, {"as": 1}), (2, {"as": 2.0}), (3, {"as": True}), (3, {"on": "server"})):
            result = report()
            result["steps"][index].update(change)
            with self.subTest(index=index, change=change), self.assertRaises(RuntimeError):
                replication.require_report(request(), result)
        for index, key in ((0, "i"), (0, "ok"), (0, "on"), (1, "wait"), (2, "as"), (3, "as")):
            result = report()
            del result["steps"][index][key]
            with self.subTest(index=index, key=key), self.assertRaises(RuntimeError):
                replication.require_report(request(), result)
