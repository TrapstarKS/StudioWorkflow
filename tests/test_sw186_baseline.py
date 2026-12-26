import copy
import json
from types import SimpleNamespace
import unittest

from studioworkflow import play_baseline


def saved(report):
    return {"baseline_data": play_baseline.summarize(report)}


def attached(request, report=None, source="example.rbxl"):
    job = SimpleNamespace(request=request, scenario_source=source,
                          result={"ok": True} if report is None else report)
    play_baseline.attach(job)
    return job.result


def console(*rows):
    errors = sum(row["count"] for row in rows if row["level"] == "error")
    return {"ok": not errors, "problems": {"errors": errors, "distinct": len(rows), "groups": list(rows)}}


def error(message, count=1, source="server", script="Shop"):
    return {"level": "error", "message": message, "source": source, "script": script, "count": count}


class PlayBaseline(unittest.TestCase):
    def test_regressions_count_groups_and_keep_the_strict_verdict(self):
        old = saved(console(error("Shop:10: missing item 7", 2), error("stale", 4), error("removed")))
        current = console(error("stale", 2), error("Shop:18: missing item 45", 5), error("added"),
                          dict(error("slow"), level="warning"))
        original = copy.deepcopy(current)
        result = play_baseline.compare(current, old)
        self.assertEqual(current, original)
        self.assertFalse(current["ok"])
        self.assertEqual(result["status"], "ok")
        errors = result["errors"]
        for status in ("new", "worsened", "recurring", "resolved"):
            self.assertEqual(errors[status], 1)
        self.assertEqual({row["status"]: (row["before"], row["after"]) for row in errors["samples"]},
                         {"new": (0, 1), "worsened": (2, 5), "recurring": (4, 2), "resolved": (1, 0)})
        self.assertNotIn("missing item", json.dumps([old, result]))

    def test_identical_text_from_another_script_or_source_is_new(self):
        old = saved(console(error("boom")))
        for row in (error("boom", source="client"), error("boom", script="Lobby")):
            with self.subTest(row=row):
                counts = play_baseline.compare(console(row), old)["errors"]
                self.assertEqual((counts["new"], counts["resolved"], counts["recurring"]), (1, 1, 0))

    def test_asset_identity_includes_id_and_failure_reason(self):
        def failures(*pairs):
            return {"ok": False, "assets_failed": len(pairs),
                    "asset_failures": [{"id": asset, "reason": reason} for asset, reason in pairs]}

        old = saved(failures((11, "HTTP 403"), (12, "HTTP 403"), (13, "HTTP 404")))
        current = failures((11, "HTTP 403"), (12, "HTTP 404"), (14, "HTTP 404"))
        result = play_baseline.compare(current, old)
        assets = result["assets"]
        self.assertEqual((assets["new"], assets["resolved"], assets["recurring"]), (2, 2, 1))
        self.assertEqual(result["errors"]["new"], 0)

    def test_sample_limit_preserves_totals_and_prioritizes_new_errors(self):
        previous = [error(letter) for letter in "abcdefghij"]
        current = console(*previous, error("new"))
        errors = play_baseline.compare(current, saved(console(*previous)))["errors"]
        self.assertEqual((errors["recurring"], errors["new"]), (10, 1))
        self.assertEqual(errors["samples"][0]["status"], "new")
        self.assertEqual((len(errors["samples"]), errors["omitted"]), (8, 3))

    def test_incomplete_evidence_on_either_side_cannot_show_a_fix_or_regression(self):
        known = console(error("boom"))
        for incomplete in (
            {"partial": True}, {"timed_out": True}, {"steps_skipped": 1},
            {"log_incomplete": {"sequence_gap": True}}, {"errors_more": 1},
            {"problems": {"more": 1}}, {"problems": {"distinct_is_lower_bound": True}},
            {"problems": {"errors": 2, "groups": [error("one")]}},
            {"error_count": 1, "errors": [{"message": "x" * 239 + "\u2026"}]},
            {"asset_failures_truncated": True}, {"assets_failed": 1},
            {"assets_failed_no_id_omitted": 1}, {"assets_failed_why_dropped": 1},
            {"runs": [{"ok": True}, {"ok": False, "log_incomplete": True}]},
        ):
            broken = dict(incomplete, ok=False)
            with self.subTest(incomplete=incomplete):
                for current, previous in ((broken, known), (known, broken)):
                    result = play_baseline.compare(current, saved(previous))
                    self.assertEqual(result["status"], "insufficient")
                    self.assertNotIn("errors", result)
                    self.assertNotIn("assets", result)

    def test_missing_or_invalid_history_never_becomes_a_clean_baseline(self):
        current = console(error("boom"))
        data = play_baseline.summarize(current)
        key = next(iter(data["errors"]))
        for invalid in (None, {}, dict(data, version=True), dict(data, complete=1),
                        dict(data, signature="invalid"), dict(data, errors={"raw text": 1}),
                        dict(data, errors={key: True}), dict(data, errors={key: -1})):
            with self.subTest(invalid=invalid):
                result = play_baseline.compare(current, {"baseline_data": invalid})
                self.assertEqual(result["status"], "insufficient")
        self.assertEqual(play_baseline.compare(current, {})["status"], "insufficient")

    def test_scenario_changes_are_incompatible(self):
        request = {"mode": "play", "steps": [{"wait": 1}], "report": "short"}
        old = attached(request)
        for changed in ({"steps": [{"wait": 2}]}, {"device": "phone"}, {"players": 2},
                        {"asset_auth": "studio"}, {"report": "full"}):
            with self.subTest(changed=changed):
                result = play_baseline.compare(attached({**request, **changed}), old)
                self.assertEqual(result["status"], "incompatible")
        moved = attached(request, source="other.rbxl")
        self.assertEqual(play_baseline.compare(moved, old)["status"], "incompatible")

    def test_plain_seconds_and_scripted_seconds_are_not_comparable(self):
        old = attached({"seconds": 3})
        new = attached({"seconds": 3, "report": "short"})
        self.assertEqual(play_baseline.compare(new, old)["status"], "incompatible")

    def test_ephemeral_paths_and_job_controls_do_not_change_the_scenario(self):
        request = {"mode": "play", "steps": [{"capture": True}]}
        old = attached(dict(request, file="temp-a.rbxl", capture_dir="first", save_report=True))
        new = attached(dict(request, file="temp-b.rbxl", capture_dir="second", worker="dedicated"))
        self.assertEqual(play_baseline.compare(new, old)["status"], "ok")

    def test_device_runs_must_all_be_present_and_errors_stay_separate(self):
        request = {"mode": "play", "device": ["phone", "pc"]}
        old = attached(request, {"ok": False, "runs": [console(error("boom")), console()]})
        moved = attached(request, {"ok": False, "runs": [console(), console(error("boom"))]})
        errors = play_baseline.compare(moved, old)["errors"]
        self.assertEqual((errors["new"], errors["resolved"], errors["recurring"]), (1, 1, 0))
        current = attached(request, {"ok": True, "runs": [{"ok": True}]})
        self.assertEqual(play_baseline.compare(current, old)["status"], "insufficient")


if __name__ == "__main__":
    unittest.main()
