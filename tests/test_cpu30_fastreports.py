import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_assets, play_baseline, play_history, playtest


class RepeatedEvidence(unittest.TestCase):
    def test_private_groups_are_hashed_once_per_report_and_keep_device_counts(self):
        missing = {"kind": "image", "asked": "private", "where": "Hud", "reason": "missing"}
        run = {"ok": False, "errors": [{"message": "private 1"}, {"message": "private 23", "count": 3}],
               "assets_failed_no_id": [missing] * play_baseline.MAX_GROUPS}
        report = {"ok": False, "runs": [run, run],
                  "asset_failures": [{"id": 42, "reason": "denied", "count": 2}] * 3}
        with mock.patch.object(play_baseline, "_digest", wraps=play_baseline._digest) as digest:
            summary = play_baseline.summarize(report)
            self.assertEqual(digest.call_count, 5)  # Scenario, two devices and two asset groups.
            self.assertEqual(play_baseline.summarize(report), summary)
            self.assertEqual(digest.call_count, 10)
        self.assertTrue(summary["complete"])
        self.assertEqual(summary["errors"], {play_baseline._digest([i, "", "", "private #"]): 4 for i in (0, 1)})
        self.assertEqual(summary["assets"], {
            play_baseline._digest([42, "denied"]): 6,
            play_baseline._digest(list(missing.values())): 2 * play_baseline.MAX_GROUPS,
        })
        self.assertNotIn("private", json.dumps(summary))

    def test_a_repeated_group_still_checks_count_and_overflow(self):
        for bad in (1, True, 0):
            rows = [{"message": "boom", "count": play_baseline.MAX_COUNT}, {"message": "boom", "count": bad}]
            with self.subTest(count=bad):
                summary = play_baseline.summarize({"ok": False, "errors": rows})
                self.assertFalse(summary["complete"])
                self.assertEqual(list(summary["errors"].values()), [play_baseline.MAX_COUNT])

    def test_samples_prioritize_late_regressions_in_digest_order(self):
        keys = [f"{i:016x}" + "0" * 48 for i in range(20)]
        old = {k: 1 for k in keys[:18]}
        current = {k: 1 for k in reversed(keys[1:])}
        current[keys[16]] = 2
        result = play_baseline._difference(current, old)
        self.assertEqual([sample["id"] for sample in result["samples"]],
                         [keys[i][:16] for i in (16, 18, 19, 0, 1, 2, 3, 4)])
        self.assertEqual((result["new"], result["worsened"], result["resolved"], result["recurring"],
                          result["omitted"]), (2, 1, 1, 16, 12))


class ReportHistory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.area, self.folder = play_history._location(self.root)

    def path(self, report_id):
        return self.folder / (report_id + ".json")

    def test_one_serialization_and_exact_signed_bytes(self):
        with mock.patch.object(play_assets, "_record_bytes", wraps=play_assets._record_bytes) as encode:
            report_id = play_history.save(self.root, {"ok": False, "errors": [{"message": "private"}]})
            self.assertEqual(encode.call_count, 1)
            saved = play_history.load(self.root, report_id)
            self.assertEqual(encode.call_count, 2)
        path = self.path(report_id)
        raw = path.read_bytes()
        record = json.loads(raw)
        tag = record.pop("integrity")
        self.assertEqual(tag, play_assets._tag(self.area, self.folder, report_id, play_assets._record_bytes(record)))
        self.assertEqual(raw, play_assets._record_bytes(dict(record, integrity=tag)))
        path.write_bytes(play_assets._record_bytes({"integrity": tag, **record}))
        self.assertEqual(play_history.load(self.root, report_id), saved)
        for invalid in (b" " + raw, raw[:-1] + b',"ok":false}'):
            path.write_bytes(invalid)
            with self.assertRaises(ValueError):
                play_history.load(self.root, report_id)

    def test_below_retention_checks_directories_without_statting_reports(self):
        play_history.save(self.root, {"ok": True})
        current = play_history.save(self.root, {"ok": False})
        with mock.patch.object(playtest, "_plain", wraps=playtest._plain) as plain:
            play_history._prune(self.area, self.folder, current)
            self.assertTrue(all(call.kwargs.get("directory") for call in plain.call_args_list))

    def test_retention_caps_verification_and_skips_an_edited_newest_record(self):
        recent = sorted((play_history.save(self.root, {"ok": True}) for _ in range(5)), reverse=True)
        current = play_history.save(self.root, {"ok": True})
        edited = self.path(recent[0])
        edited.write_bytes(edited.read_bytes().replace(b'"ok":true', b'"ok":false', 1))
        for report_id in recent:
            os.utime(self.path(report_id), (1600000000, 1600000000))
        with mock.patch.multiple(play_history, KEEP_REPORTS=3, MAX_PRUNE=1):
            with mock.patch.object(play_history, "_verified", wraps=play_history._verified) as verify:
                play_history._prune(self.area, self.folder, current)
                self.assertEqual(verify.call_count, 1)  # Too few candidates left to retire any.
        with mock.patch.multiple(play_history, KEEP_REPORTS=2, MAX_PRUNE=2):
            with mock.patch.object(play_history, "MAX_SCAN", 2):
                play_history._prune(self.area, self.folder, current)
                self.assertTrue(all(self.path(key).exists() for key in recent))
            with mock.patch.object(play_history, "_compact") as compact:
                play_history._prune(self.area, self.folder, current)
                compact.assert_not_called()
        self.assertTrue(self.path(current).exists())
        self.assertEqual([self.path(key).exists() for key in recent], [True, True, False, True, True])
