import hashlib
import io
import stat
import unittest
from types import SimpleNamespace
from unittest import mock

from studioworkflow import performance


class PlayPerformanceTests(unittest.TestCase):
    def test_unusable_run_validates_all_devices_without_hashing_reference_keys(self):
        def device(name):
            return {"device": name, "ok": True, "perf": {
                "schema": 1, "frames": 60, "metrics": {"wall_ms": 7}, "estimated": [], "scripts": [],
            }}

        first, second = device("pc"), device("phone")
        result = {"ok": False, "runs": [first, second]}
        plan = SimpleNamespace(options=performance.DEFAULTS, repetitions=(), probe_required=False)
        job = SimpleNamespace(request={"device": ["pc", "phone"]}, result=result, cancelled=False, error=None)
        with mock.patch.object(performance, "_key", side_effect=AssertionError("unexpected hashing")):
            performance.finish(plan, job)
            self.assertEqual(result["perf_comparison"]["status"], "inconclusive")
            self.assertNotIn("perf_id", result)
            second["perf"]["metrics"]["wall_ms"] = None
            with self.assertRaisesRegex(RuntimeError, "Invalid perf metric"):
                performance.finish(plan, job)

    def test_fast_string_keys_match_existing_references(self):
        for name in ("", "A.b_c-7", '["quoted"]\n\\', "…界.Árvore:2", "\ud800"):
            with self.subTest(name=name):
                expected = hashlib.sha256(performance._encode(name)).hexdigest()[:32]
                self.assertEqual(performance._key(name), expected)

    def test_executable_digest_handles_short_reads_and_early_eof(self):
        info = SimpleNamespace(st_mode=stat.S_IFREG, st_size=5, st_dev=1, st_ino=2, st_mtime_ns=3, st_ctime_ns=0)
        for data, expected in ((b"abcde", hashlib.sha256(b"abcde").hexdigest()), (b"abcd", None)):
            source = io.BytesIO(data)
            path = mock.MagicMock()
            opened = path.open.return_value.__enter__.return_value
            opened.readinto.side_effect = lambda block: source.readinto(block[:2])
            with self.subTest(data=data), mock.patch.object(performance.os, "fstat", return_value=info):
                self.assertEqual(performance._executable_digest(path, info, mock.Mock()), expected)
