"""Native round trips through the host's full report and shortened response."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import playtest

if __package__:
    from .test_playtest import disposable_studio, synthetic_sky
else:
    from test_playtest import disposable_studio, synthetic_sky


class _VisualFixture(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.studio_dir = disposable_studio(root)
        self.enterContext(mock.patch.dict(os.environ, {"KIUSTUDIO_STUDIO_DIR": self.studio_dir}))
        self.folder = root / ".studio-workflow" / "captures"
        self.folder.mkdir(parents=True)
        self.place = root / "empty.rbxlx"
        self.place.write_text('<roblox version="4"><Item class="Workspace" referent="W">'
                              '<Properties><string name="Name">Workspace</string></Properties>'
                              '</Item></roblox>', encoding="utf-8")

    def capture(self, mode, times=1, **options):
        folder = Path(tempfile.mkdtemp(dir=self.folder, prefix="run-"))
        shot = {"from": [0, 0, 10], "at": [0, 0, 0], "hud": False, "region": [4, 8, 16, 16], **options}
        result = playtest.play_test({"file": str(self.place), "capture_dir": str(folder),
                                     "mode": mode, "steps": [{"capture": shot, "times": times}], "device": "640x480"})
        frames = result["visual"]["captures"]
        for number, frame in enumerate(frames, 1):
            self.assertEqual(frame["run"], folder.name)
            self.assertEqual(Path(frame["path"]), folder / f"frame-{number:03}.png")
            self.assertTrue(Path(frame["path"]).is_file())
        saved = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["visual"]["captures"], frames)
        return result, frames


class CaptureEnvironmentTest(unittest.TestCase):
    def test_capture_preserves_the_disposable_studio_through_environment_filtering(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        selected = root / "play_test"
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=selected))
        discover = self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        run = self.enterContext(mock.patch.object(playtest.play_process, "run",
                                                  side_effect=RuntimeError("mock capture stopped")))
        key = "KIUSTUDIO_STUDIO_DIR"
        for mode, inherited in (("edit", None), ("play", disposable_studio(root))):
            with self.subTest(mode=mode), mock.patch.dict(os.environ):
                if inherited is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = inherited
                case = _VisualFixture()
                try:
                    case.setUp()
                    directory = Path(os.environ[key])
                    self.assertTrue(directory.is_absolute())
                    self.assertEqual(directory.parent, case.place.parent)
                    self.assertTrue((directory / "content" / "fonts").is_dir())
                    with self.assertRaisesRegex(RuntimeError, "mock capture stopped"):
                        case.capture(mode)
                    discover.assert_not_called()
                    self.assertEqual(run.call_args.args[0], [str(selected)])
                    self.assertEqual(run.call_args.kwargs["env"][key], str(directory))
                finally:
                    case.doCleanups()
                self.assertEqual(os.environ.get(key), inherited)
                self.assertFalse(directory.exists())


@unittest.skipUnless(os.environ.get("SW_TEST_GPU") == "1", "requires explicit GPU capture")
class VisualComparisonTest(_VisualFixture):
    def test_edit_reuses_static_crop_and_keeps_incompatible_candidate(self):
        synthetic_sky(self.studio_dir)
        before, first = self.capture("edit", times=2)
        self.assertTrue(before["ok"], before)
        self.assertEqual(len(first), 2)
        self.assertNotIn("comparison", first[0])
        reference = {"run": first[0]["run"], "frame": 1}
        after, second = self.capture("edit", times=2, compare=reference)
        self.assertTrue(after["ok"], after)
        self.assertEqual(len(second), 2)
        for number, frame in enumerate(second, 1):
            self.assertEqual(frame["comparison"]["status"], "pass")
            self.assertEqual(frame["comparison"]["changed_pixels"], 0)
            self.assertEqual(frame["comparison"]["reference"],
                             {**reference, "frame": number, "tolerance": 0, "max_changed_ratio": 0.0})
        moved, (third,) = self.capture("edit", compare=reference, region=[5, 8, 16, 16])
        self.assertFalse(moved["ok"])
        self.assertEqual(moved["failed_step"], 1)
        self.assertEqual(third["comparison"]["status"], "inconclusive")
        self.assertEqual(third["comparison"]["reason"], "view_mismatch")

    def test_play_missing_reference_fails_the_step_and_keeps_candidate(self):
        result, (frame,) = self.capture("play", times=2, compare={"run": "run-abc12345", "frame": 1})
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_step"], 1)
        self.assertEqual(result["steps"][0]["done"], 0)
        self.assertEqual(frame["comparison"]["status"], "inconclusive")
