"""video.ffmpeg discovery and the capture fields the host reads. No renderer, codec, Studio or account."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from studioworkflow import config, play_assets, play_video


def workspace_config(**extra):
    return {"version": 1, "installation_id": "0123456789abcdef", "port": 8647,
            "places": {"lobby": {"place_id": 123}}, **extra}


class ConfiguredEncoder(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = folder / "workspace"
        self.suffix = ".exe" if os.name == "nt" else ""
        self.name = "ffmpeg" + self.suffix
        self.tools = folder / "tools"
        self.bin = folder / "bin"
        for directory in (self.root, self.tools, self.bin):
            directory.mkdir()
        self.chosen = self.executable(self.tools / self.name)
        self.standard = self.executable(self.bin / self.name)
        self.enterContext(mock.patch.dict(os.environ, {"PATH": str(self.bin)}))
        os.environ.pop("STUDIOWORKFLOW_FFMPEG", None)
        self.run = self.enterContext(mock.patch.object(play_video.play_process, "run"))

    @staticmethod
    def executable(path):
        path.write_bytes(b"fixture")
        path.chmod(0o700)
        return path

    def configure(self, video):
        text = json.dumps(workspace_config(video=video))
        (self.root / config.CONFIG_NAME).write_text(text, encoding="utf-8")

    def test_environment_then_configuration_then_path(self):
        self.assertEqual(play_video._locate(self.root, "ffmpeg"), (self.standard, "PATH", False))
        self.configure({"ffmpeg": str(self.chosen)})
        self.assertEqual(play_video._locate(self.root, "ffmpeg"), (self.chosen, "video.ffmpeg", False))
        status = play_video.encoder_status(self.root)
        self.assertEqual((status["found"], status["source"], status["status"]), (True, "video.ffmpeg", "found"))
        self.assertIsNone(status["libx264"])
        self.assertNotIn("video_ffmpeg", status)
        self.assertNotIn(str(self.chosen), str(status))
        custom = self.executable(self.tools / ("encoder" + self.suffix))
        os.environ["STUDIOWORKFLOW_FFMPEG"] = str(custom)
        self.assertEqual(play_video._locate(self.root, "ffmpeg"), (custom, "STUDIOWORKFLOW_FFMPEG", False))
        os.environ["STUDIOWORKFLOW_FFMPEG"] = str(custom) + ".missing"
        self.assertEqual(play_video.encoder_status(self.root)["status"], "invalid_override")
        self.assertIsNone(play_video.encoder(self.root))
        self.run.assert_not_called()

    def test_project_cannot_select_its_own_or_a_renamed_binary(self):
        nested = self.root / "tools"
        nested.mkdir()
        renamed = self.executable(self.tools / ("encoder" + self.suffix))
        for bad in (str(self.executable(self.root / self.name)), str(self.executable(nested / self.name)),
                    str(renamed), self.name, str(self.tools), str(self.chosen) + ".missing",
                    str(self.root / ".." / "tools" / self.name), "//host/share/" + self.name):
            with self.subTest(path=bad):
                self.configure({"ffmpeg": bad})
                self.assertEqual(play_video._locate(self.root, "ffmpeg"), (self.standard, "PATH", True))
                status = play_video.encoder_status(self.root)
                self.assertEqual((status["status"], status["source"], status["video_ffmpeg"]),
                                 ("found", "PATH", "ignored"))
        os.environ["PATH"] = ""
        self.assertEqual(play_video.encoder_status(self.root)["status"], "invalid_config")
        self.assertIsNone(play_video.encoder(self.root))
        self.run.assert_not_called()

    def test_link_into_the_workspace_is_ignored(self):
        target = self.executable(self.root / self.name)
        links = self.tools / "links"
        links.mkdir()
        try:
            (links / self.name).symlink_to(target)
        except OSError:
            self.skipTest("Cannot create a symlink here")
        self.configure({"ffmpeg": str(links / self.name)})
        self.assertEqual(play_video._locate(self.root, "ffmpeg"), (self.standard, "PATH", True))
        self.run.assert_not_called()

    def test_malformed_entries_are_reported_and_never_run(self):
        for video in (None, [], "ffmpeg", {"ffmpeg": 1}, {"ffmpeg": ""}, {"ffmpeg": " " + str(self.chosen)},
                      {"ffmpeg": str(self.chosen) + "\n"}, {"ffmpeg": "x" * 1025},
                      {"ffmpeg": str(self.chosen), "ffprobe": str(self.chosen)}):
            with self.subTest(video=video):
                self.configure(video)
                self.assertEqual(config.configured_ffmpeg(self.root), (True, None))
                self.assertEqual(play_video._locate(self.root, "ffmpeg"), (self.standard, "PATH", True))
                with self.assertRaises(ValueError):
                    config.read_config(self.root)
        self.configure({})
        self.assertEqual(config.configured_ffmpeg(self.root), (False, None))
        self.assertEqual(config.read_config(self.root)["video"], {})
        for text in ("{", "[]", ""):
            (self.root / config.CONFIG_NAME).write_text(text, encoding="utf-8")
            self.assertEqual(config.configured_ffmpeg(self.root), (False, None))
            self.assertEqual(play_video._locate(self.root, "ffmpeg"), (self.standard, "PATH", False))
        self.run.assert_not_called()

    def test_probe_and_codec_check_follow_the_configured_encoder(self):
        probe = self.executable(self.tools / ("ffprobe" + self.suffix))
        self.configure({"ffmpeg": str(self.chosen)})
        self.assertEqual(play_video._find(self.root, "ffprobe", self.chosen), probe)
        self.run.return_value = subprocess.CompletedProcess([], 0, "Encoders:\n V....D libx264 Test\n", "")
        self.assertEqual(play_video.encoder(self.root), self.chosen)
        args, kwargs = self.run.call_args
        self.assertEqual(args[0][0], str(self.chosen))
        self.assertNotIn("PATH", kwargs["env"])
        self.assertLessEqual(kwargs["timeout"], 5)


class CaptureFields(unittest.TestCase):
    # Every reason tc/src/visual_assets.rs can name for an image a capture shows.
    REASONS = ("outside", "not_selected", "byte_limit", "time_limit", "timeout", "pending", "http_401",
               "http_403", "http_404", "http_429", "network", "cache_busy", "empty", "invalid", "redirect",
               "HTTP 403", "cached: HTTP 404", "request failed", "forbidden", "unknown")

    def test_every_native_reason_is_accepted_and_three_are_quoted(self):
        rows = [{"id": n, "where": "Players.Player1.PlayerGui.Hud.Icon", "reason": why}
                for n, why in enumerate(self.REASONS, 1)]
        shot = {"missing_visible": rows, "missing_visible_omitted": 4, "waited_ms": 30000,
                "wait_timed_out": True, "viewport_frames": 1, "viewport_frames_not_rendered": 0,
                "missing": {"meshes": 0, "textures": 2, "loading": 0, "pending": 0, "lost": 2,
                            "reasons": {"outside": 2}}}
        report, visual = {}, {"captures": [shot], "first_frame_complete": False}
        play_assets.capture_details(report, visual, {"steps": [{"capture": {"wait_assets": True}}]})
        self.assertEqual((len(shot["missing_visible"]), shot["missing_visible_omitted"]), (len(rows), 4))
        self.assertTrue(visual["wait_assets_requested"])
        self.assertEqual((visual["waited_ms"], visual["wait_timed_out"]), (30000, True))
        self.assertIn("1 (outside), 2 (not_selected), 3 (byte_limit)", report["asset_note"])
        self.assertNotIn("4 (", report["asset_note"])
        self.assertTrue(visual["render_incomplete"])
        self.assertNotIn("viewport_frames_not_rendered", visual)
        self.assertNotIn("ViewportFrame", str(report["engine_gaps"]))

    def test_unrendered_viewports_reach_the_gaps_and_bad_rows_fail(self):
        report, visual = {}, {"captures": [{"viewport_frames_not_rendered": 0}, {"viewport_frames_not_rendered": 2}]}
        play_assets.capture_details(report, visual, {})
        self.assertEqual(visual["viewport_frames_not_rendered"], 2)
        self.assertIn("ViewportFrame", report["engine_gaps"]["capture"][0])
        self.assertNotIn("asset_note", report)
        for bad in ({"missing_visible": [{"id": 1, "reason": "outside"}]},
                    {"missing_visible": [{"id": 1, "where": "a\nb", "reason": "outside"}]},
                    {"missing_visible": [{"id": 1, "where": "a", "reason": "https://example.invalid/asset"}]},
                    {"missing_visible": [{"id": 0, "where": "a", "reason": "outside"}]},
                    {"missing_visible": [{"id": 1, "where": "a", "reason": "outside", "url": "x"}]},
                    {"waited_ms": -1}, {"wait_timed_out": 1}, {"viewport_frames_not_rendered": True}):
            with self.subTest(shot=bad), self.assertRaises(ValueError):
                play_assets.capture_details({}, {"captures": [bad]}, {})


if __name__ == "__main__":
    unittest.main()
