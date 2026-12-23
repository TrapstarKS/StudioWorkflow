"""Recording contracts without a renderer, game, or real codec."""

from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_video, playtest


class Preview(unittest.TestCase):
    def test_defaults_and_explicit_cadence_match_the_native_plan(self):
        for options, every, fps in (({}, None, 15), ({"fps": 60, "scale": 1}, None, 60),
                                    ({}, .05, 20), ({"preview": False}, None, 30)):
            shot = {"video": True, "preview": True, "duration": 1, "wait_assets": True, **options}
            step = {"capture": shot}
            if every is not None:
                step["every"] = every
            steps = [step]
            clip = play_video.plan(steps, playtest.capture_plan({"file": "fixture.rbxl", "steps": steps}))
            self.assertEqual(clip.fps, fps)
            self.assertEqual(len(clip.frames), fps)
            self.assertEqual(play_video.native_steps(steps), steps)

    def test_bad_options_fail_before_source_or_encoder_resolution(self):
        with mock.patch.object(play_video, "encoder", side_effect=AssertionError):
            for bad in [None, 0, -1, 30.01, "true", {}, float("nan"), float("inf")]:
                with self.subTest(wait=bad), self.assertRaises(ValueError):
                    play_video.schedule({"capture": {"wait_assets": bad}})
            for shot in [{"preview": True}, {"preview": False}, {"video": True, "preview": 1},
                         {"video": True, "preview": None}, {"video": False, "preview": True}]:
                with self.subTest(shot=shot), self.assertRaises(ValueError):
                    play_video.schedule({"capture": shot})
            for wait in [True, False, .05, 30]:
                self.assertIsNone(play_video.schedule({"capture": {"wait_assets": wait}}))


class Encoder(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = folder / "workspace"
        self.root.mkdir()
        self.suffix = ".exe" if os.name == "nt" else ""
        self.custom = self.executable(folder / ("ffmpeg-custom" + self.suffix))
        self.standard = self.executable(folder / ("ffmpeg" + self.suffix))
        self.enterContext(mock.patch.dict(os.environ, {"PATH": str(folder)}))
        os.environ.pop("STUDIOWORKFLOW_FFMPEG", None)
        self.run = self.enterContext(mock.patch.object(play_video.play_process, "run"))

    @staticmethod
    def executable(path):
        path.write_bytes(b"fixture")
        path.chmod(0o700)
        return path

    def test_discovery_never_starts_media_or_returns_the_installation_path(self):
        self.assertEqual(play_video._find(self.root, "ffmpeg"), self.standard)
        os.environ["STUDIOWORKFLOW_FFMPEG"] = str(self.custom)
        self.assertEqual(play_video._find(self.root, "ffmpeg"), self.custom)
        status = play_video.encoder_status(self.root)
        self.assertTrue(status["found"])
        self.assertEqual(status["status"], "found")
        self.assertIsNone(status["libx264"])
        self.assertNotIn(str(self.custom), str(status))
        os.environ.pop("STUDIOWORKFLOW_FFMPEG")
        os.environ["PATH"] = ""
        self.assertEqual(play_video.encoder_status(self.root)["status"], "missing")
        self.run.assert_not_called()

    def test_macos_finds_a_package_manager_encoder_that_a_short_path_hides(self):
        os.environ["PATH"] = ""
        folders = (str(self.root), str(self.standard.parent))
        self.executable(self.root / self.standard.name)
        with mock.patch.object(play_video, "MAC_PACKAGE_FOLDERS", folders):
            for platform, found in (("darwin", self.standard), ("linux", None)):
                with self.subTest(platform=platform), \
                        mock.patch.object(play_video, "sys", mock.Mock(platform=platform)):
                    self.assertEqual(play_video._find(self.root, "ffmpeg"), found)
            os.environ["STUDIOWORKFLOW_FFMPEG"] = ""
            with mock.patch.object(play_video, "sys", mock.Mock(platform="darwin")):
                self.assertIsNone(play_video._find(self.root, "ffmpeg"))

    def test_bad_override_never_falls_back_to_path(self):
        local = self.executable(self.root / self.standard.name)
        for invalid in ["", self.standard.name, str(local), str(self.custom.parent), str(self.custom) + ".missing",
                        str(self.root / ".." / self.standard.name), "//invalid/share/ffmpeg.exe"]:
            with self.subTest(path=invalid):
                os.environ["STUDIOWORKFLOW_FFMPEG"] = invalid
                self.assertEqual(play_video.encoder_status(self.root)["status"], "invalid_override")
                self.assertIsNone(play_video.encoder(self.root))
        self.run.assert_not_called()

    def test_symlink_into_workspace_is_rejected(self):
        target = self.executable(self.root / self.standard.name)
        link = self.root.parent / ("redirect" + self.suffix)
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("Cannot create a symlink here")
        os.environ["STUDIOWORKFLOW_FFMPEG"] = str(link)
        self.assertIsNone(play_video.encoder(self.root))
        self.run.assert_not_called()

    def test_exact_video_codec_is_required_in_a_bounded_clean_process(self):
        os.environ["STUDIOWORKFLOW_FFMPEG"] = str(self.custom)
        for text, code in [(" V....D libx264rgb Test", 0), (" A....D libx264 Test", 0),
                           (" V....D other libx264", 0), (" V....D libx264 Test", 1)]:
            self.run.return_value = subprocess.CompletedProcess([], code, text, "")
            with self.assertRaisesRegex(play_video.ScheduleError, "libx264"):
                play_video.encoder(self.root)
        self.run.return_value = subprocess.CompletedProcess([], 0, "Encoders:\n V....D libx264 Test\n", "")
        self.assertEqual(play_video.encoder(self.root), self.custom)
        args, kwargs = self.run.call_args
        self.assertEqual(args[0][0], str(self.custom))
        self.assertIn("-encoders", args[0])
        self.assertNotIn("PATH", kwargs["env"])
        self.assertNotIn("STUDIOWORKFLOW_FFMPEG", kwargs["env"])
        self.assertLessEqual(kwargs["timeout"], 5)
        self.assertLessEqual(kwargs["stdout_limit"], 2 * 1024 * 1024)
        self.assertEqual(kwargs["input"], b"")

    def test_missing_or_timed_out_encoder_preserves_pngs_and_offers_only_video_frames(self):
        area = mock.Mock(root=self.root, run=self.root)
        area.directory.side_effect = lambda _: nullcontext()
        steps = [{"capture": True}, {"capture": {"video": True, "fps": 24}, "times": 3}, {"capture": True}]
        clip = play_video.plan(steps, {1: (1, None), 2: (3, None), 3: (1, None)})
        png = self.root / "frame-002.png"
        png.write_bytes(b"preserve")
        self.run.side_effect = subprocess.TimeoutExpired("ffmpeg", 5)
        with mock.patch.object(play_video, "_frames", return_value=([], (101, 99))), \
                mock.patch.object(play_video, "_intervals"):
            for path in ("", str(self.standard.parent)):
                os.environ["PATH"] = path
                result = play_video.publish(area, {"video_frames": 3}, clip, None, steps)
                self.assertFalse(result["ok"])
                self.assertIn("PNGs kept", result["error"])
                argv = result["recovery"]["argv"]
                self.assertIn("-n", argv)
                self.assertIn("-vf", argv)
                self.assertNotIn(str(self.root), str(argv))
                for flag, value in [("-start_number", "2"), ("-frames:v", "3"), ("-framerate", "24"),
                                    ("-i", "frame-%03d.png"), ("-fps_mode", "passthrough")]:
                    self.assertEqual(argv[argv.index(flag) + 1], value)
                self.assertEqual(png.read_bytes(), b"preserve")
        self.run.assert_called_once()
        area.publish.assert_not_called()
