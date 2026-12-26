"""Play can shorten a report after suppressing previously explained limits."""

import json
import unittest
from unittest import mock

from studioworkflow import play_brief


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


class FastBrief(unittest.TestCase):
    def test_repeated_limits_do_not_reencode_a_large_report(self):
        limits = ["visuals: not drawn", "web: 1 refused"]
        steps = [{"ok": True, "wait": 1}, {"ok": True, "capture": True, "value": 3},
                 {"ok": True, "run": "return 0", "value": 0}, {"ok": True, "capture": True, "value": False},
                 {"ok": True, "capture": True, "value": 3, "detail": "partial"},
                 {"ok": True, "why": "retry"}, {"ok": False, "why": "step timed out"}]
        report = {"ok": False, "steps": steps, "output": ["x" * 4096], "not_covered": limits[1:]}
        total = size(dict(report, not_covered=limits))
        with mock.patch.object(play_brief.json, "dumps", wraps=json.dumps) as encode:
            answer, omitted = play_brief.brief(report, self.fail, size=total, original_limits=limits)
        for call in encode.call_args_list:
            self.assertNotIn("output", call.args[0])
        self.assertEqual(answer, dict(report, steps=steps[2:]))
        self.assertEqual(omitted, ["steps"])

    def test_boundary_uses_characters_after_removing_some_or_all_limits(self):
        for kept in ([], ["assets: 1 refused"]):
            limits = ['visuals: "\u00e1" \\\n\x01', *kept]
            for delta in (-1, 0, 1):
                with self.subTest(kept=kept, delta=delta):
                    report = {"summary": "", "warnings": ["[kiustudio] notice 1"]}
                    if kept:
                        report["not_covered"] = kept
                    report["summary"] = "\u00e9" * (play_brief.SMALL + delta - size(report))
                    total = size(dict(report, not_covered=limits))
                    told = mock.Mock(return_value=True)
                    answer, omitted = play_brief.brief(report, told, size=total, original_limits=limits)
                    if delta <= 0:
                        self.assertIs(answer, report)
                        self.assertEqual(omitted, [])
                        told.assert_not_called()
                    else:
                        self.assertNotIn("warnings", answer)
                        self.assertEqual(omitted, ["warnings"])
                        told.assert_called_once_with(("warnings", "[kiustudio] notice #"))

    def test_only_resample_when_the_complete_capture_evidence_changes(self):
        shots = [{"frame": i, "missing": {"assets": {"mesh": {"http_403": [1, 2, 3, last]}}}, "complete": False}
                 for i, last in enumerate((4, 4, 5, 5), 1)]
        report = {"summary": "x" * play_brief.SMALL, "visual": {"captures": shots}}
        with mock.patch.object(play_brief, "_missing", wraps=play_brief._missing) as sample:
            answer, omitted = play_brief.brief(report, self.fail)
        self.assertEqual(sample.call_count, 2)
        self.assertEqual(omitted, ["visual"])
        one, two, three, four = answer["visual"]["captures"]
        self.assertEqual(one["missing"], three["missing"])
        self.assertEqual((two["missing"], four["missing"]), ("as in frame 1", "as in frame 3"))
        self.assertEqual(list(two), ["frame", "complete", "missing"])
        self.assertEqual(shots[3]["missing"]["assets"]["mesh"]["http_403"], [1, 2, 3, 5])
