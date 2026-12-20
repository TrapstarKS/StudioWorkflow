"""Asset reports and retention in a disposable workspace, without an engine or network."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_assets


class FailureLogs(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.area, self.folder = play_assets._location(self.root)

    def save(self, number):
        report = {"asset_failures": [{"id": number, "reason": "http_429"}], "asset_failures_truncated": False}
        play_assets.collect(report, None, captures=self.area)
        run = report["asset_failure_run"]
        path = self.folder / (run + ".json")
        os.utime(path, (number, number))
        return path

    def retry(self, path):
        return play_assets.selection(self.root, {"asset_auth": "studio", "from_run": path.stem})

    def test_count_limit_preserves_the_newest_signed_records_and_the_key(self):
        with mock.patch.object(play_assets, "KEEP_LOGS", 2):
            first, second, last = [self.save(n) for n in range(1, 4)]
        self.assertFalse(first.exists())
        with self.assertRaisesRegex(ValueError, "intact"):
            self.retry(first)
        self.assertEqual(self.retry(second), {"ids": [2]})
        self.assertEqual(self.retry(last), {"ids": [3]})
        self.assertEqual((self.folder / ".key").stat().st_size, 32)

    def test_byte_limit_never_removes_the_record_being_returned(self):
        first = self.save(1)
        with mock.patch.object(play_assets, "KEEP_BYTES", 1):
            last = self.save(2)
        self.assertFalse(first.exists())
        self.assertEqual(self.retry(last), {"ids": [2]})

    def test_prune_skips_tampering_and_unrelated_files(self):
        bad = self.save(1)
        bad.write_bytes(bad.read_bytes().replace(b"http_429", b"http_500"))
        unrelated = self.folder / "notes.json"
        unrelated.write_bytes(b"{}")
        renamed = self.folder / ("run-" + "0" * 24 + ".json")
        renamed.write_bytes(self.save(2).read_bytes())
        with mock.patch.object(play_assets, "KEEP_LOGS", 1):
            latest = self.save(3)
        for path in (bad, unrelated, renamed):
            self.assertTrue(path.exists())
        for path in (bad, renamed):
            with self.assertRaisesRegex(ValueError, "intact"):
                self.retry(path)
        self.assertEqual(self.retry(latest), {"ids": [3]})

    def test_retention_never_follows_or_retires_a_hardlink(self):
        old = self.save(1)
        linked = self.root / "link.json"
        try:
            os.link(old, linked)
        except OSError as error:
            self.skipTest(str(error))
        with mock.patch.object(play_assets, "KEEP_LOGS", 1):
            self.save(2)
        self.assertTrue(old.samefile(linked))
        with self.assertRaisesRegex(ValueError, "intact"):
            self.retry(old)

    def test_partial_inventory_and_cleanup_errors_do_not_break_publication(self):
        old = self.save(1)
        with mock.patch.object(play_assets, "KEEP_LOGS", 1), mock.patch.object(play_assets, "MAX_SCAN", 1):
            self.save(2)
        self.assertTrue(old.exists())
        with mock.patch.object(play_assets, "_prune", side_effect=PermissionError):
            latest = self.save(3)
        self.assertEqual(self.retry(latest), {"ids": [3]})


class BrokerReport(unittest.TestCase):
    def result(self):
        return {
            "asset_access": {"bytes": 0, "cache_hits": 0, "failed": 0, "total": 0, "authorized": 0},
            "asset_report": {
                "budget_bytes": 16, "used_bytes": 0, "cache_hits": 0, "failed": [],
                "by_tier": {"skipped": 0}, "broker": {"grant_requests": 3, "grant_hits": 2, "http_429": 1},
            },
        }

    def test_bounded_numeric_fields_only_and_legacy_compatibility(self):
        result = self.result()
        play_assets.validate_report(result, 16)
        self.assertEqual(result["asset_report"]["broker"], {"grant_requests": 3, "grant_hits": 2, "http_429": 1})
        del result["asset_report"]["broker"]
        play_assets.validate_report(result, 16)
        self.assertNotIn("broker", result["asset_report"])
        for key, value in (("grant_hits", True), ("http_429", -1), ("grant_requests", 2**32),
                           ("grant_hits", "unexpected"), ("url", "unexpected")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                result = self.result()
                result["asset_report"]["broker"][key] = value
                play_assets.validate_report(result, 16)
