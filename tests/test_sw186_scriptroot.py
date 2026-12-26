import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import mcp, play_pool_scripts, play_retention, play_script_root, playtest


MARKER = ".sw-create-folders"


class ScriptRoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "workspace"
        self.source = self.root / "studio" / "demo" / "Files"
        self.name = Path("ServerScriptService/New/Main.server.luau")
        self.script = self.source / self.name
        self.script.parent.mkdir(parents=True)
        self.script.write_bytes(b"first")
        self.job = SimpleNamespace(request={"local_scripts": str(self.source)}, workspace=self.root,
                                   options={}, cancelled=False, raise_if_cancelled=mock.Mock(), result={"ok": True})
        self.enterContext(mock.patch.object(play_pool_scripts, "_slots", {}))
        self.enterContext(mock.patch.object(play_pool_scripts.threading, "Timer"))
        self.addCleanup(self.expire)

    def expire(self):
        for key, slot in list(play_pool_scripts._slots.items()):
            if slot is not None:
                play_pool_scripts._expire(key, *slot)

    def link(self, path, target):
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"Cannot create a symlink here: {error}")

    def test_mcp_custom_tree_reaches_cold_play_only_as_a_private_copy(self):
        (self.root / "map.rbxl").touch()
        custom = self.root / "src" / "scripts"
        custom.parent.mkdir()
        self.source.rename(custom)
        args = {"file": "map.rbxl", "script_root": r"src\scripts", "create_folders": True}
        with mock.patch.object(mcp, "start_play") as start, mock.patch.object(play_retention, "start"):
            mcp.start_kiu_play(SimpleNamespace(root=self.root), args)
        request = start.call_args.args[0]
        self.assertEqual(Path(request["local_scripts"]), custom)
        with mock.patch.object(playtest.threading, "Thread"):
            job = playtest.Job(request, workspace=start.call_args.kwargs["workspace"])
        self.assertTrue(job.options["create_folders"])
        self.assertIn("script_root", job.options)
        snapshots = []

        def reply(command, text, timeout, environment):
            wire = json.loads(text)
            self.assertFalse(wire.keys() & {"script_root", "create_folders"})
            snapshot = Path(wire["local_scripts"])
            snapshots.append(snapshot)
            self.assertNotEqual(snapshot, custom)
            self.assertEqual((snapshot / self.name).read_bytes(), b"first")
            self.assertEqual((snapshot / MARKER).read_bytes(), b"1\n")
            self.assertFalse((custom / MARKER).exists())
            return 0, {"ok": True, "local_scripts": {"create_folders": True}}, ""

        with mock.patch.object(job, "run", side_effect=reply), \
                mock.patch.object(playtest, "play_binary", return_value="play_test"):
            self.assertTrue(playtest.play_test(job.request, job=job)["ok"])
        self.assertFalse(snapshots[0].exists())
        self.assertFalse((custom / MARKER).exists())

    def test_root_must_be_an_existing_workspace_subdirectory(self):
        relative = "studio/demo/Files"
        self.assertEqual(play_script_root.resolve(self.root, relative), self.source)
        self.assertEqual(play_script_root.resolve(self.root, str(self.source)), self.source)
        for value in (".", str(self.root), str(self.root.parent), "missing", str(self.script),
                      "../workspace/" + relative, "studio/../" + relative, r"C:relative", "src:stream"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "script_root"):
                play_script_root.resolve(self.root, value)

    def test_recheck_redirected_ancestor_before_snapshot(self):
        custom = self.root / "src" / "scripts"
        custom.mkdir(parents=True)
        self.job.options = {"script_root": "src/scripts", "create_folders": True}
        self.job.request["local_scripts"] = str(play_script_root.resolve(self.root, "src/scripts"))
        outside = self.root.parent / "outside"
        custom.parent.rename(outside)
        self.link(custom.parent, outside)
        with self.assertRaisesRegex(ValueError, "script_root"), play_pool_scripts.snapshot(self.job):
            self.fail("Followed a redirected parent")
        self.assertFalse((outside / "scripts" / MARKER).exists())

    def test_snapshot_rejects_a_different_tree_than_the_one_requested(self):
        (self.root / "src").mkdir()
        self.job.options = {"script_root": "src"}
        with self.assertRaisesRegex(ValueError, "script_root"), play_pool_scripts.snapshot(self.job):
            self.fail("Copied the wrong script tree")

    def test_marker_symlink_cannot_redirect_a_write(self):
        outside = self.root.parent / "outside"
        outside.write_bytes(b"preserve")
        self.link(self.source / MARKER, outside)
        self.job.options = {"create_folders": True}
        with self.assertRaises(ValueError), play_pool_scripts.snapshot(self.job):
            self.fail("Accepted a linked marker")
        self.assertEqual(outside.read_bytes(), b"preserve")

    def test_private_snapshots_bypass_the_pool_and_ignore_source_metadata(self):
        marker = self.source / MARKER
        marker.write_bytes(b"1\n")
        with play_pool_scripts.snapshot(self.job) as pooled:
            self.assertFalse((Path(pooled) / MARKER).exists())
        self.assertTrue(Path(pooled).exists())
        marker.write_bytes(b"untrusted")
        self.script.write_bytes(b"second")
        for options in ({"create_folders": True}, {"script_root": "studio/demo/Files"}):
            self.job.options = options
            with self.subTest(options=options):
                with play_pool_scripts.snapshot(self.job) as private:
                    self.assertNotEqual(private, pooled)
                    self.assertEqual((Path(private) / self.name).read_bytes(), b"second")
                    self.assertEqual((Path(private) / MARKER).exists(), bool(options.get("create_folders")))
                    self.assertEqual(marker.read_bytes(), b"untrusted")
                self.assertFalse(Path(private).exists())
        self.job.options = {}
        with play_pool_scripts.snapshot(self.job) as plain:
            self.assertFalse((Path(plain) / MARKER).exists())
            self.assertEqual((Path(plain) / self.name).read_bytes(), b"second")

    def test_folder_creation_preserves_an_explicit_file_selection(self):
        self.script.with_name("Other.server.luau").write_bytes(b"other")
        self.job.request["local_script_paths"] = [self.name.as_posix()]
        self.job.options = {"create_folders": True}
        with play_pool_scripts.snapshot(self.job) as folder:
            self.assertEqual(list(Path(folder).rglob("*.luau")), [Path(folder) / self.name])
            self.assertEqual((Path(folder) / MARKER).read_bytes(), b"1\n")
        self.assertFalse(Path(folder).exists())
        self.assertFalse((self.source / MARKER).exists())

    def test_stale_marker_forces_a_clean_snapshot(self):
        with play_pool_scripts.snapshot(self.job) as first:
            (Path(first) / MARKER).write_bytes(b"1\n")
        with play_pool_scripts.snapshot(self.job) as second:
            self.assertNotEqual(first, second)
            self.assertFalse((Path(second) / MARKER).exists())
        self.assertFalse(Path(first).exists())

    def test_missing_or_mismatched_folder_acknowledgement_fails_closed(self):
        self.job.run = mock.Mock()
        for enabled, overlay in ((True, {}), (True, {"create_folders": False}), (True, {"create_folders": 1}),
                                 (False, {"create_folders": True})):
            self.job.options = {"create_folders": enabled}
            self.job.run.return_value = 0, {"ok": True, "local_scripts": overlay}, ""
            with self.subTest(enabled=enabled, overlay=overlay), self.assertRaisesRegex(RuntimeError, "create_folders"):
                playtest._invoke(self.job, ["play_test"], self.job.request, 1, {})
