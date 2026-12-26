"""Reject a camera with no direction before inspecting the Play source."""

import unittest
from unittest import mock

from studioworkflow import play_preflight, playtest


class CameraPreflightTests(unittest.TestCase):
    def test_identical_camera_points_fail_before_file_inspection(self):
        shot = {"from": [1, 2, 0], "at": [1.0, 2, -0.0]}
        request = {"file": "sample.rbxl", "steps": [{"wait": 0}, {"capture": shot}]}
        with mock.patch.object(playtest, "_replication_file", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, r"step 2 capture\.from and capture\.at must differ"):
                play_preflight.check(request)

    def test_nearby_distinct_points_and_implicit_cameras_still_validate(self):
        for shot, mode in (({"from": [0, 0, 0], "at": [0, .001, 0]}, "edit"),
                           ({"from": None, "at": None}, "play"), (True, "play")):
            with self.subTest(shot=shot):
                report = play_preflight.check({"source": "saved", "steps": [{"capture": shot}]})
                self.assertEqual((report["mode"], report["captures"]), (mode, 1))
