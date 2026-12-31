"""Play's short report retains evidence while sampling repeated asset refusals."""

from copy import deepcopy
import json
import unittest

from studioworkflow import playtest
from studioworkflow.play_brief import brief


def refused():
    rows = [{"id": n, "where": f"Workspace.Sign{n}.Decal", "reason": "http_403"} for n in range(1, 9)]
    samples = [{"id": row["id"], "kind": "image", "stage": "permission"} for row in rows]
    frames = [{"frame": n, "path": f"frame-{n}.png", "complete": False,
               "missing_visible": deepcopy(rows), "missing_visible_omitted": 2,
               "missing_ui": [{"kind": "image", "where": "Hud.Icon", "asked": "rbxassetid://1", "reason": "http_403"}]}
              for n in range(1, 6)]
    return {"ok": False, "steps_ok": True, "render_incomplete": True, "asset_auth": "studio",
            "assets_failed": 29, "asset_retry_count": 0, "asset_failure_run": "run-12345678",
            "log": "report.json", "visual": {"captures": frames},
            "asset_access": {"failed": 29, "complete": False, "truncated": True, "reasons": {
                "http_403": {"count": 29, "samples": samples, "truncated": True}}},
            "asset_report": {"failed": rows, "failed_truncated": True}}


class BriefAssets(unittest.TestCase):
    def test_repeated_refusals_keep_counts_and_refer_to_the_first_frame(self):
        report = refused()
        original = deepcopy(report)
        short, omitted = brief(report, lambda _: False)
        self.assertEqual(report, original)
        self.assertEqual(set(omitted), {"visual", "asset_access", "asset_report"})
        self.assertLess(len(json.dumps(short)), len(json.dumps(report)) // 2)
        self.assertFalse(short["ok"])
        self.assertTrue(short["steps_ok"])
        self.assertTrue(short["render_incomplete"])
        self.assertEqual(short["asset_failure_run"], report["asset_failure_run"])
        self.assertEqual(short["log"], "report.json")
        reason = short["asset_access"]["reasons"]["http_403"]
        self.assertEqual((reason["count"], len(reason["samples"]), reason["truncated"]), (29, 3, True))
        self.assertEqual(len(short["asset_report"]["failed"]), 3)
        first, *others = short["visual"]["captures"]
        self.assertEqual(first["missing_visible_omitted"], 5)
        for frame in others:
            self.assertFalse(frame["complete"])
            self.assertEqual(frame["missing_visible_as_frame"], 1)
            self.assertEqual(frame["missing_ui_as_frame"], 1)
            self.assertNotIn("missing_visible", frame)
            self.assertNotIn("missing_visible_omitted", frame)

    def test_compare_before_sampling_and_independently_for_each_list(self):
        report = refused()
        shots = report["visual"]["captures"]
        shots[1]["missing_visible"][-1]["reason"] = "timeout"
        shots[2]["missing_visible_omitted"] += 1
        shots[3]["missing_ui"][0]["where"] = "Different"
        short, _ = brief(report, lambda _: False)
        first, second, third, fourth, fifth = short["visual"]["captures"]
        self.assertEqual(first["missing_visible"], second["missing_visible"])
        self.assertEqual(second["missing_ui_as_frame"], 1)
        self.assertEqual(third["missing_visible_omitted"], 6)
        self.assertEqual(fourth["missing_ui"][0]["where"], "Different")
        self.assertEqual(fifth["missing_visible_as_frame"], 4)

    def test_new_omissions_and_changes_of_reason_stay_visible(self):
        report = refused()
        details = report["asset_access"]["reasons"]
        details["timeout"] = {"count": 4, "samples": details["http_403"]["samples"][:4], "truncated": False}
        report["assets_failed_no_id"] = [
            {"kind": "mesh", "where": f"Workspace.Head{n}", "asked": "rbxasset://fonts/head.mesh", "reason": "timeout"}
            for n in range(7)]
        report["assets_failed_no_id_omitted"] = 2
        seen = set()

        def told(topic):
            known = topic in seen
            seen.add(topic)
            return known

        short, _ = brief(report, told)
        self.assertTrue(short["asset_access"]["reasons"]["timeout"]["truncated"])
        self.assertFalse(details["timeout"]["truncated"])
        self.assertEqual(short["assets_failed_no_id_omitted"], 4)
        report["assets_failed_no_id"][0]["reason"] = "http_403"
        later, _ = brief(report, told)
        self.assertEqual([row["reason"] for row in later["assets_failed_no_id"]], ["http_403", "timeout", "timeout"])
        self.assertEqual(later["assets_failed_no_id_omitted"], 6)

    def test_verdict_retains_status_and_phase_times_without_repeat_lists(self):
        phases = {"load": 15, "engine": 23, "warmup": 0, "scenario": 200, "finish": 6}
        report = dict(refused(), worker_fallback="profile", time={"real": 0.244, "phases_ms": phases},
                      local_scripts={"changed": 1, "skipped": ["A.luau is new, but its parent is missing"]},
                      asset_failures_truncated=True, problems={"errors": 14, "groups": [{"message": "broken"}]})
        answer = playtest.verdict(report)
        for key in ("ok", "steps_ok", "render_incomplete", "asset_auth", "assets_failed", "worker_fallback",
                    "asset_failures_truncated", "asset_failure_run", "log"):
            self.assertEqual(answer[key], report[key])
        self.assertEqual(answer["time"], {"phases_ms": phases})
        self.assertEqual(answer["error_count"], 14)
        self.assertEqual(answer["errors"][0]["message"], "broken")
        self.assertEqual(answer["scripts_skipped"], ["A.luau is new, but its parent is missing"])
        self.assertFalse(answer.keys() & {"asset_report", "asset_access", "visual"})
        self.assertLess(len(json.dumps(answer)), 1000)


if __name__ == "__main__":
    unittest.main()
