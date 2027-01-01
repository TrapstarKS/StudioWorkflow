"""File notifications and the SQLite snapshot used to prove local edits."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_bridge_files as files
from studioworkflow import bridge_files, bridge_live


class Watch(files.FilesCase):
    def setUp(self):
        super().setUp()
        self.local = self.ws.local_files
        self.watch = self.local.watch = Mock(active=True, mac=False)
        self.watch.take.return_value = set()
        self.watch.settle.return_value = True

    def edit(self):
        self.file(files.FIRST).write_bytes(self.sources[files.FIRST].replace("alpha", "fresh").encode())

    def archive_during_read(self):
        self.edit()
        self.local.touch("main", [files.FIRST])
        inventory = self.ws._inventory

        def scan(*args, **kwargs):
            result = inventory(*args, **kwargs)
            self.assertEqual(self.scan(), {files.FIRST})
            self.assertEqual(self.local.read_again(), {})
            return result

        return patch.object(self.ws, "_inventory", side_effect=scan)

    def test_verify_keeps_the_notice_until_its_snapshot_can_see_the_new_record(self):
        with self.archive_during_read():
            result = self.ws.verify("main")
        self.assertFalse(result["in_sync"])
        self.assertEqual([row["path"] for row in result["differing"]], [files.FIRST])

    def test_changes_keeps_the_notice_until_its_snapshot_can_see_the_new_record(self):
        with self.archive_during_read():
            _, changes = self.ws.differing_files("main", prove=True)
        self.assertEqual([row["path"] for row in changes], [files.FIRST])

    def test_an_uppercase_extension_in_a_notice_can_refer_to_a_known_script(self):
        self.edit()
        self.watch.take.return_value = {files.FIRST.upper()}
        # On a case-insensitive disk this name still opens the file.
        with patch.object(bridge_files.os, "lstat", return_value=self.file(files.FIRST).stat()):
            self.local.look(["main"])
        self.watch.take.return_value = set()
        self.assertEqual(self.found("fresh"), [files.FIRST])

    def test_the_temporary_prefix_does_not_hide_a_script(self):
        folder = self.local.folder("main")
        watch = bridge_live.FolderWatch([folder], Mock())
        watch.changed[str(folder)] = set()
        path = r"ReplicatedStorage\.workflow-init.luau"
        for name in (path, r"ReplicatedStorage\.workflow-remove-tmp", r"ReplicatedStorage\.workflow-tmp"):
            watch._sort([(1, "main\\Files\\" + name)])
        self.assertEqual(watch.take(folder), {path})

    def test_moving_a_folder_with_a_script_suffix_removes_the_names_below_it(self):
        folder = "ReplicatedStorage/Tools.luau"
        name = folder + "/Child.luau"
        self.file(folder).mkdir()
        self.file(name).write_bytes(b"return 1\n")
        self.assertIn(name, self.local.look(["main"], fresh=True)["main"])
        self.file(folder).rename(self.root / "elsewhere")
        self.watch.take.return_value = {folder}
        self.assertNotIn(name, self.local.look(["main"])["main"])

    def test_an_editor_temporary_file_reuses_the_whole_listing(self):
        previous = self.local.places["main"]
        temporary = "ReplicatedStorage/.editing.tmp"
        self.file(temporary).touch()
        self.watch.take.return_value = {temporary}
        with patch.object(bridge_files, "spelled", side_effect=AssertionError):
            self.assertIs(self.local.look(["main"])["main"], previous)

    def test_a_temporarily_locked_file_is_retried_without_another_notice(self):
        self.edit()
        self.watch.take.return_value = {files.FIRST}
        with patch.object(bridge_files.os, "lstat", side_effect=PermissionError):
            seen = self.local.look(["main"])["main"]
        self.assertEqual(seen[files.FIRST], bridge_files.HIDDEN)
        self.watch.take.return_value = set()
        self.assertEqual(self.scan(), {files.FIRST})
        self.assertEqual(self.scan(), set())
        self.assertEqual(self.found("fresh"), [files.FIRST])

    def test_a_missed_notice_is_still_checked_if_the_windows_watch_has_just_stopped(self):
        self.edit()
        self.watch.active = False
        self.watch.take.return_value = None
        with patch.object(bridge_files, "os", SimpleNamespace(name="nt")), \
                patch.object(bridge_files, "listing", return_value=self.local.places["main"]):
            self.assertEqual(self.found("fresh"), [files.FIRST])
            self.assertEqual(self.scan(), {files.FIRST})
            self.assertEqual(self.local.read_again(), {})
            self.assertEqual(self.scan(), set())
            self.assertEqual(self.local.read_again(), {})

    def test_later_edits_after_a_windows_watch_failure_are_read_without_rescanning_each_tick(self):
        self.watch.active = False

        def unchanged(folder):
            return self.local.places[folder.parent.name]

        with patch.object(bridge_files, "os", SimpleNamespace(name="nt")), \
                patch.object(bridge_files, "listing", side_effect=unchanged):
            self.assertEqual(self.scan(), set())
            self.edit()
            self.assertEqual(self.found("fresh"), [files.FIRST])
            self.assertEqual(self.found("alpha"), [])
            _, changes = self.ws.differing_files("main")
            self.assertEqual([change["path"] for change in changes], [files.FIRST])
            self.assertEqual(self.local.read_again(), {})

    def test_listing_never_starts_outside_a_configured_place(self):
        with patch.object(self.local, "look", side_effect=AssertionError):
            for call in (self.ws.verify, self.ws.differing_files, lambda name: self.ws.query("alpha", name, 5)):
                with self.assertRaisesRegex(ValueError, "Unknown place"):
                    call("../other")

    def test_ascii_fast_path_preserves_the_word_index_exceptions(self):
        for source in ("", "local a = 1\n", "local\x00b", "ação", "e\u0301", "k\ue000"):
            expected = 0 if bridge_files.UNEVEN.search(source) else bridge_files.WORDS
            record = bridge_files.record(Mock(), "main", files.FIRST, (0, 0, 0), source, "hash", 1)
            self.assertEqual(record.words, expected)
