import hmac
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_assets


class AssetCost(unittest.TestCase):
    def test_log_encodes_rows_once_and_preserves_signed_bytes_and_limit(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        area, folder = play_assets._location(root)
        rows = [{"id": 9, "reason": "HTTP 503"}]
        details = [{"id": 12, "reason": "outside", "where": "Map.Café[2]"}]
        report = {"asset_failures": rows, "asset_failures_truncated": False,
                  "asset_report": {"additional_failures": details}}
        with mock.patch.object(play_assets, "_record_bytes", wraps=play_assets._record_bytes) as encode:
            play_assets.collect(report, None, captures=area)
            encode.assert_called_once()
        run = report["asset_failure_run"]
        unsigned = {"asset_failures": rows, "asset_failures_truncated": False, "asset_details": details}
        prefix = os.fsencode(os.path.normcase(str(root))) + b"\0" + run.encode("ascii") + b"\0"
        tag = hmac.digest((folder / ".key").read_bytes(), prefix + play_assets._record_bytes(unsigned), "sha256")
        expected = play_assets._record_bytes(dict(unsigned, integrity=tag.hex()))
        self.assertEqual((folder / (run + ".json")).read_bytes(), expected)
        self.assertEqual(play_assets.selection(root, {"asset_auth": "studio", "from_run": run}), {"ids": [9]})
        with mock.patch.object(play_assets, "MAX_LOG", len(expected) - 1):
            with self.assertRaisesRegex(ValueError, "Oversized asset log"):
                play_assets._save(root, "run-" + "a" * 24, rows, False, None, details)

    def test_repeated_reasons_keep_id_order_and_refusals_in_either_order(self):
        rows = [{"id": i, "reason": reason} for i, reason in (
            (9, "cached: HTTP 503"), (5, "http_403"), (7, "timeout"), (9, "timeout"),
            (7, "cached: HTTP 403"), (5, "timeout"), (3, "timeout"), (9, "cached: HTTP 503"),
        )]
        with mock.patch.object(play_assets, "_reason_key", wraps=play_assets._reason_key) as normalize:
            self.assertEqual(play_assets._retry_ids(rows), [9, 3])
            self.assertEqual(normalize.call_count, len({row["reason"] for row in rows}))

    def test_visible_samples_validate_past_the_display_limit(self):
        row = {"id": 1, "reason": "http_403", "where": "Map.ApiKey"}
        for invalid in ({"id": True}, {"kind": "image"}, {"where": "x" * 513}, {"reason": "unexpected"}):
            visual = {"missing_visible": [dict(row) for _ in range(32)] + [dict(row, **invalid)]}
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                play_assets.capture_details({}, visual, {})
        visual = {"missing_visible": [dict(row) for _ in range(33)]}
        play_assets.capture_details({}, visual, {})
        self.assertEqual(visual["missing_visible_omitted"], 1)
        self.assertEqual(visual["missing_visible"], [dict(row, where="(redacted)")] * 32)
