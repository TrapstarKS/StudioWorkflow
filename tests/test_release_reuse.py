from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_inputs, play_pool_scripts


class ScriptSnapshots(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = self.root / "studio" / "demo" / "Files"
        self.service = self.files / "Workspace"
        self.service.mkdir(parents=True)
        (self.service / "Main.luau").write_bytes(b"saved")

    def test_inventory_cannot_silently_omit_a_mixed_case_extension(self):
        (self.service / "Other.LuAu").write_bytes(b"local")
        with self.assertRaisesRegex(ValueError, "exact .luau extension"):
            play_inputs.script_hashes(str(self.files))

    def test_pool_rebuild_cannot_restart_the_snapshot_budget(self):
        job = SimpleNamespace(workspace=self.root, request={"local_scripts": str(self.files)},
                              result={"ok": True}, cancelled=False, raise_if_cancelled=lambda: None)
        self.enterContext(mock.patch.object(play_pool_scripts, "_slots", {}))
        self.enterContext(mock.patch.object(play_pool_scripts.threading, "Timer"))
        with play_pool_scripts.snapshot(job) as old:
            self.assertTrue(Path(old).exists())
        clock = self.enterContext(mock.patch.object(play_inputs.time, "monotonic", return_value=0))

        def expired(*args, **kwargs):
            clock.return_value = play_inputs.SNAPSHOT_SECONDS
            return False

        with mock.patch.object(play_pool_scripts, "_refresh", side_effect=expired):
            with self.assertRaisesRegex(RuntimeError, "snapshot timed out"), play_pool_scripts.snapshot(job):
                self.fail("Rebuilt a snapshot after the deadline")
        self.assertFalse(Path(old).exists())
        self.assertFalse(play_pool_scripts._slots)
