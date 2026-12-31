from types import SimpleNamespace
import unittest
from unittest import mock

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

    def test_a_failure_without_an_asset_id_says_what_and_where(self):
        def row(asked="rbxasset://fonts/head.mesh", where="Workspace.Rig.Head", reason="request failed", **extra):
            return {"kind": "mesh", "asked": asked, "where": where, "reason": reason, **extra}

        def told(rows, failed, **extra):
            report = {"ok": False, "render_incomplete": True, "assets_failed": failed, "assets_failed_no_id": rows,
                      "visual": {"captures": [], "render_incomplete": True}, **extra}
            playtest._asset_report({"capture_dir": "x"}, report)
            return report
        report = told([row()], 1)
        self.assertIs(report["ok"], False)
        self.assertEqual(report["assets_failed_no_id"], [row()])
        self.assertIn("1 asset load failures. ", report["asset_note"])
        self.assertIn("None of them names an asset ID", report["asset_note"])
        self.assertNotIn("asset_auth", report["asset_note"])
        some = told([row()], 9, assets_failed_no_id_omitted=2)
        self.assertIn("At least 3 of them name no asset ID", some["asset_note"])
        self.assertIn('asset_auth="studio"', some["asset_note"])
        hidden = told([row("https://example.invalid/a?key=secret", "Workspace.https://example.invalid", "private words"),
                       row("rbxasset://textures/a.exe", "Workspace.Token", "http_403")], 2)
        self.assertEqual(hidden["assets_failed_no_id"], [
            row("(redacted)", "(redacted)", "unknown"), row("(redacted)", "(redacted)", "http_403")])
        for bad in ([], [row()] * 33, [row(extra=1)], [row(asked=7)], [row(where="a\nb")], [dict(row(), kind="font")], "x"):
            with self.subTest(bad=str(bad)[:60]), self.assertRaisesRegex(ValueError, "assets_failed_no_id"):
                told(bad, 1)
        with self.assertRaisesRegex(ValueError, "assets_failed_no_id"):
            told([row()], 1, assets_failed_no_id_omitted=-1)
        self.assertNotIn("assets_failed_no_id", told(None, 1)["asset_note"])

    def test_tries_of_one_asset_are_not_told_as_assets(self):
        rows = [{"id": 4, "reason": "HTTP 403", "tries": 1877}, {"id": 5, "reason": "HTTP 403"}]
        report = {"ok": True, "assets_failed": 1878, "asset_failures": rows, "asset_failures_truncated": False}
        playtest._asset_report({}, report)
        self.assertIn("2 assets failed to load in 1878 tries. ", report["asset_note"])
        with mock.patch.object(play_assets, "_save") as save:
            returned = play_assets.collect(report, SimpleNamespace(workspace="game"))
        self.assertEqual((returned, report["asset_failure_count"]), (rows, 2))
        # The rows of the log keep the form that from_run of an older version reads.
        _, _, saved, _, _, details = save.call_args.args
        self.assertEqual((saved, details), ([{"id": 4, "reason": "HTTP 403"}, {"id": 5, "reason": "HTTP 403"}], rows[:1]))
        for tries in (0, True, "2"):
            with self.assertRaises(ValueError):
                play_assets.collect({"asset_failures": [dict(rows[0], tries=tries)], "asset_failures_truncated": False}, None)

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
