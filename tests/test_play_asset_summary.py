import unittest

from studioworkflow import play_assets, playtest


class AssetSummary(unittest.TestCase):
    def test_native_guest_totals_take_precedence_over_repeated_frame_errors(self):
        report = {"ok": False, "asset_counts": {"requested": 10, "ready": 6, "pending": 1, "refused": 3,
                                                "reasons": {"http_403": 2, "http_404": 1}},
                  "assets_failed": 12, "visual": {"captures": [{"assets_pending": 8}] * 4}}
        playtest._asset_report({}, report)
        self.assertEqual(report["asset_summary"],
                         'Assets · 10 requested · 6 ready · 1 pending · 3 refused · main reason HTTP 403. '
                         'Use asset_auth="studio" with an authorized Studio account.')
        self.assertEqual(playtest.verdict(report)["asset_summary"], report["asset_summary"])

    def test_legacy_guest_reports_do_not_invent_totals_or_repeat_the_same_loss(self):
        report = {"assets_failed_why": {"cached: HTTP 401": 1, "HTTP 401": 1},
                  "asset_failures": [{"id": 4, "reason": "http_401"}, {"id": 7, "reason": "cached_http_401"}],
                  "visual": {"captures": [{"assets_pending": 9}, {"assets_pending": 1,
                                         "missing": {"reasons": {"HTTP 401": 2, "pending": 1}}}]}}
        play_assets.add_summary(report)
        self.assertIn("? requested · ? ready · 1 pending · 2 refused · main reason HTTP 401.", report["asset_summary"])
        self.assertIn('asset_auth="studio"', report["asset_summary"])

    def test_plain_materials_are_told_and_never_fail_a_guest(self):
        def run(request, missing, **extra):
            report = {"ok": True, "visual": {"captures": [{"missing": {"textures": 0, **missing}}], **extra}}
            playtest._asset_report(request, report)
            return report
        plain = run({}, {"plain_materials": [9]})
        self.assertTrue(plain["ok"])
        self.assertNotIn("render_incomplete", plain)
        self.assertEqual(plain["asset_note"], playtest.PLAIN_MATERIALS)
        lost = run({}, {"plain_materials": [9], "textures": 1}, render_incomplete=True)
        self.assertFalse(lost["ok"])
        self.assertTrue(lost["asset_note"].startswith("WARNING: Some content failed to load"))
        self.assertTrue(lost["asset_note"].endswith(playtest.PLAIN_MATERIALS))
        self.assertNotIn("asset_note", run({}, {}))

    def test_account_refusals_use_validated_counts_without_the_guest_hint(self):
        report = {"ok": True, "asset_auth": "studio", "player": {"from": "default", "user_id": -1},
                  "asset_access": {"scope": "saved_static", "authorized": 2, "downloaded": 1,
                                   "cache_hits": 1, "total": 3, "failed": 1, "bytes": 8,
                                   "complete": False, "truncated": False, "reasons": {
                                       "http_403": {"count": 1, "truncated": False,
                                                    "samples": [{"id": 4, "kind": "mesh", "stage": "permission"}]}}}}
        playtest._asset_report({"asset_auth": "studio"}, report)
        self.assertEqual(report["asset_summary"],
                         "Assets · 3 requested · 2 ready · 0 pending · 1 refused · main reason HTTP 403.")

    def test_temporary_losses_are_pending_and_keep_their_retry_evidence(self):
        report = {"asset_access": {"total": 5, "authorized": 1, "failed": 4, "reasons": {
            "network": {"count": 2}, "time_limit": {"count": 1}, "http_403": {"count": 1}}},
            "asset_report": {"pending": 2}}
        play_assets.add_summary(report)
        self.assertEqual(report["asset_summary"],
                         "Assets · 7 requested · 1 ready · 5 pending · 1 refused · main reason network.")
        self.assertEqual(report["asset_access"]["failed"], 4)
        guest = {"asset_counts": {"requested": 4, "ready": 1, "pending": 1, "refused": 2,
                                  "reasons": {"http_429": 1, "timeout": 1}}}
        play_assets.add_summary(guest)
        self.assertIn("1 ready · 3 pending · 0 refused", guest["asset_summary"])
        self.assertEqual(guest["asset_counts"]["refused"], 2)
        legacy = {"assets_failed": 2, "assets_failed_why": {"HTTP 503": 1, "HTTP 403": 1}}
        play_assets.add_summary(legacy)
        self.assertIn("1 pending · 1 refused", legacy["asset_summary"])
        self.assertIn('asset_auth="studio"', legacy["asset_summary"])

    def test_plain_runs_are_unchanged_and_arbitrary_text_cannot_enter_the_summary(self):
        report = {"ok": True, "asset_summary": "untrusted"}
        play_assets.add_summary(report)
        self.assertEqual(report, {"ok": True})
        report["asset_counts"] = {"requested": 1, "ready": 0, "pending": 0, "refused": 1,
                                  "reasons": {"HTTP 403\nextra": 1}, "extra": "untrusted"}
        play_assets.add_summary(report)
        self.assertNotIn("extra", str(report))
        self.assertNotIn("asset_auth", report["asset_summary"])
        self.assertTrue(report["asset_summary"].endswith("main reason unknown."))

    def test_guest_counts_reject_impossible_totals(self):
        for pending in (-1, True, 2):
            with self.assertRaises(ValueError):
                play_assets.add_summary({"asset_counts": {"requested": 1, "ready": 0,
                                                          "pending": pending, "refused": 0}})

    def test_device_failures_are_counted_once(self):
        report = {"runs": [{"assets_failed": 1, "assets_failed_why": {"HTTP 404": 1}}] * 2}
        play_assets.add_summary(report)
        self.assertIn("2 refused · main reason HTTP 404.", report["asset_summary"])
        self.assertNotIn("asset_auth", report["asset_summary"])


if __name__ == "__main__":
    unittest.main()
