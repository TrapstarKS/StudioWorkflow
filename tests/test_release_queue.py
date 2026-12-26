import io
from pathlib import Path
import unittest

from studioworkflow import play_budget, play_preflight, play_queue


class PlayPolicyTests(unittest.TestCase):
    def test_duplicate_fields_cannot_reopen_a_paused_queue(self):
        policy = b'{"paused":true,"paused":false,"limit":1,"projects":{}}'
        with self.assertRaises(ValueError):
            play_budget._decode_policy(Path("policy.json"), policy)

    def test_invalid_ticket_times_fail_during_the_initial_scan(self):
        policy = {"project": "a" * 64, "max_project_plays": 1}
        for queued, started in ((float("nan"), None), (0, float("inf")), (10**400, None), (1, 0)):
            with self.subTest(queued=queued, started=started), io.BytesIO() as ticket:
                play_queue._publish(ticket, policy, None, queued, started)
                with self.assertRaises(ValueError):
                    play_queue._read(ticket)


class CaptureValidationTests(unittest.TestCase):
    def check(self, **capture):
        return play_preflight.check({"source": "saved", "device": "4096x4096", "steps": [{"capture": capture}]})

    def test_camera_distance_uses_native_precision(self):
        for origin, target in ((0, .0009), (100000000, 100000001)):
            with self.subTest(origin=origin), self.assertRaisesRegex(ValueError, "must differ"):
                self.check(**{"from": [origin, 0, 0], "at": [target, 0, 0]})
        self.assertTrue(self.check(**{"from": [0, 0, 0], "at": [.001, 0, 0]})["ok"])

    def test_compare_counts_pixels_after_scaling_and_cropping(self):
        reference = {"run": "run-abc12345", "frame": 1}
        for options in ({}, {"region": [0, 0, 2048, 2049]}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "comparison pixel limit"):
                self.check(compare=reference, **options)
        for options in ({"region": [10, 10, 2048, 2048]}, {"scale": .5}, {"element": "Button"}):
            with self.subTest(options=options):
                self.assertTrue(self.check(compare=reference, **options)["ok"])
