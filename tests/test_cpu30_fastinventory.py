import contextlib
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import play_inputs, saved_inventory


class ScriptHashes(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = root / "studio" / "demo" / "Files"
        self.folder = self.files / "Workspace" / "Folder"
        self.folder.mkdir(parents=True)
        self.script = self.folder / "Main.luau"

    def test_each_script_is_read_once_as_bytes_without_a_temporary_tree(self):
        payload = b"line\r\n\x1a\xff\x00end"
        self.script.write_bytes(payload)
        empty = self.folder / "Empty.server.luau"
        empty.touch()
        (self.folder / "Notes.txt").write_bytes(b"ignore")
        with (mock.patch.object(tempfile, "TemporaryDirectory", side_effect=AssertionError),
              mock.patch.object(play_inputs, "_BLOCK", 3),
              mock.patch.object(os, "open", wraps=os.open) as opened):
            scripts = saved_inventory._snapshot(self.files)
        self.assertCountEqual([Path(call.args[0]) for call in opened.call_args_list], [self.script, empty])
        self.assertEqual(scripts, {"Workspace/Folder/Main.luau": hashlib.sha256(payload).hexdigest(),
                                   "Workspace/Folder/Empty.server.luau": hashlib.sha256(b"").hexdigest()})

    def test_same_size_and_mtime_cannot_reuse_an_old_digest(self):
        self.script.write_bytes(b"abc")
        before = self.script.stat()
        first = saved_inventory._snapshot(self.files)
        self.script.write_bytes(b"abd")
        os.utime(self.script, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertNotEqual(saved_inventory._snapshot(self.files), first)

    def test_limits_are_checked_before_opening_a_script(self):
        self.script.write_bytes(b"abc")
        for limit in ("MAX_BYTES", "MAX_ENTRIES"):
            with (self.subTest(limit=limit), mock.patch.object(play_inputs, limit, 1),
                  mock.patch.object(play_inputs, "_script_reader", side_effect=AssertionError),
                  self.assertRaisesRegex(ValueError, "exceeds")):
                saved_inventory._snapshot(self.files)

    def test_a_short_or_growing_stream_cannot_produce_a_digest(self):
        self.script.write_bytes(b"abc")
        for chunks in ([b"a", b""], [b"abc", b"d"]):
            with self.subTest(chunks=chunks), mock.patch.object(os, "read", side_effect=chunks):
                with self.assertRaisesRegex(ValueError, "during snapshot"):
                    saved_inventory._snapshot(self.files)

    def test_recheck_catches_an_edit_after_the_handle_closed(self):
        self.script.write_bytes(b"abc")
        reader = play_inputs._script_reader

        @contextlib.contextmanager
        def edit_after_read(*args):
            with reader(*args) as handle:
                yield handle
            self.script.write_bytes(b"changed")

        with mock.patch.object(play_inputs, "_script_reader", edit_after_read):
            with self.assertRaisesRegex(ValueError, "changed during snapshot"):
                saved_inventory._snapshot(self.files)

    def test_a_hard_link_is_not_a_standalone_script(self):
        self.script.write_bytes(b"abc")
        try:
            (self.files.parent / "alias").hardlink_to(self.script)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"Hard links unavailable: {error}")
        with self.assertRaisesRegex(ValueError, "unlinked files"):
            saved_inventory._snapshot(self.files)


class SavedDifferences(unittest.TestCase):
    def test_truncation_preserves_sorted_paths_and_all_counts(self):
        local, saved = {}, {}
        for index in reversed(range(40)):
            prefix = f"Workspace/{index:02}"
            local[prefix + "Same.luau"] = saved[prefix + "Same.luau"] = "a" * 64
            local[prefix + "Changed.luau"] = local[prefix + "Added.luau"] = "b" * 64
            saved[prefix + "Changed.luau"] = saved[prefix + "Deleted.luau"] = "c" * 64
        report = saved_inventory._compare(local, saved)
        self.assertTrue(report["truncated"])
        for field in ("matched_count", "changed_count", "only_local_count", "only_saved_count"):
            self.assertEqual(report[field], 40)
        paths = sorted(p for p in local.keys() | saved.keys() if local.get(p) != saved.get(p))
        expected = [dict(path=p, local_sha=local.get(p), saved_sha=saved.get(p)) for p in paths[:32]]
        self.assertEqual(report["differences"], expected)
