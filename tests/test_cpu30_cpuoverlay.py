import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_inputs as inputs, play_pool_scripts as scripts


class ScriptCopies(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "studio" / "demo" / "Files"
        self.service = self.source / "Service"
        self.service.mkdir(parents=True)
        self.job = SimpleNamespace(workspace=self.root, options={}, raise_if_cancelled=lambda: None)

    def copy(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        return Path(inputs.snapshot_scripts(str(self.source), scratch, self.job))

    def test_siblings_share_one_destination_setup_and_keep_binary_contents(self):
        self.job.options = {"script_root": "studio/demo/Files", "create_folders": True}
        payload = b"line\r\n\x1a\x00tail"
        (self.service / "First.luau").write_bytes(payload)
        (self.service / "Empty.luau").touch()
        (self.service / "Ignored.txt").touch()
        (self.service / "Unused").mkdir()
        (self.source / "Root.luau").write_bytes(b"root")
        mkdir, read = Path.mkdir, os.read
        created, sizes = [], []

        def record(folder, *args, **kwargs):
            created.append(folder)
            return mkdir(folder, *args, **kwargs)

        def short_read(fd, size):
            sizes.append(size)
            return read(fd, min(3, size))

        with mock.patch.object(Path, "mkdir", record), mock.patch.object(os, "read", short_read):
            target = self.copy()
        self.assertEqual(created, [target, target / "Service"])
        self.assertLessEqual(max(sizes), len(payload) + 1)
        self.assertEqual((target / "Service/First.luau").read_bytes(), payload)
        self.assertEqual((target / "Service/Empty.luau").read_bytes(), b"")
        self.assertFalse((target / "Service/Ignored.txt").exists())
        self.assertFalse((target / "Service/Unused").exists())
        self.assertEqual((target / "Root.luau").read_bytes(), b"root")
        self.assertEqual((target / inputs.FOLDER_MARKER).read_bytes(), b"1\n")
        self.assertFalse((self.source / inputs.FOLDER_MARKER).exists())

    def test_rejects_a_short_or_growing_stream_even_if_metadata_stays_the_same(self):
        (self.service / "Main.luau").write_bytes(b"abc")
        for chunks, message in (([b"a", b""], "changed during snapshot"), ([b"abcd"], "grew during snapshot")):
            with self.subTest(message=message), mock.patch.object(os, "read", side_effect=chunks):
                with self.assertRaisesRegex(ValueError, message):
                    self.copy()

    def test_refresh_compares_the_last_block_and_exact_directory_case(self):
        folder = self.service / "Nested"
        folder.mkdir()
        (folder / "Main.luau").write_bytes(b"abc1234")
        target = self.copy()
        cached = target / "Service/Nested/Main.luau"
        before = cached.stat()
        cached.write_bytes(b"abc1235")
        os.utime(cached, ns=(before.st_atime_ns, before.st_mtime_ns))
        with mock.patch.object(inputs, "_BLOCK", 3):
            self.assertTrue(scripts._refresh(self.source, target, self.job))
        self.assertEqual(cached.read_bytes(), b"abc1234")
        moved = cached.parent.rename(target / "Service/Other")
        moved.rename(target / "Service/nested")
        self.assertFalse(scripts._refresh(self.source, target, self.job))

    def test_short_reads_in_the_copy_do_not_trigger_a_delta(self):
        (self.service / "Main.luau").write_bytes(b"abcdefgh")
        target = self.copy()
        read = os.read
        source = None

        def partial(fd, size):
            nonlocal source
            if source is None:
                source = fd
            return read(fd, size if fd == source else min(size, 2))

        with mock.patch.object(os, "read", partial), mock.patch.object(inputs, "snapshot_scripts") as copy:
            self.assertTrue(scripts._refresh(self.source, target, self.job))
        copy.assert_not_called()

    def test_refresh_rechecks_paths_after_the_comparison(self):
        (self.service / "Main.luau").write_bytes(b"abc")
        target = self.copy()
        same = scripts._same

        def edit(*args):
            result = same(*args)
            (target / "Service/Main.luau").write_bytes(b"edited")
            return result

        with mock.patch.object(scripts, "_same", edit), self.assertRaisesRegex(ValueError, "changed during snapshot"):
            scripts._refresh(self.source, target, self.job)

    def test_refresh_rejects_a_hard_link_in_the_copy(self):
        (self.service / "Main.luau").write_bytes(b"abc")
        target = self.copy()
        try:
            (target.parent / "alias").hardlink_to(target / "Service/Main.luau")
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"Cannot create a hard link here: {error}")
        with self.assertRaisesRegex(ValueError, "unlinked files"):
            scripts._refresh(self.source, target, self.job)

    def test_refresh_closes_both_descriptors_when_cancelled_mid_comparison(self):
        (self.service / "Main.luau").write_bytes(b"abc")
        target = self.copy()
        opened = []
        original = os.open

        def track(path, flags):
            fd = original(path, flags)
            opened.append(fd)
            return fd

        def cancel():
            if len(opened) == 2:
                raise RuntimeError("cancelled")

        self.job.raise_if_cancelled = cancel
        with mock.patch.object(os, "open", track), mock.patch.object(os, "close", wraps=os.close) as close:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                scripts._refresh(self.source, target, self.job)
        self.assertCountEqual([call.args[0] for call in close.call_args_list], opened)
