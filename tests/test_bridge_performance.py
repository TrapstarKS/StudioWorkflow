"""Connection reuse, overlapped snapshot writes, batched path checks and Windows file locks."""

import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import test_workflow as fixtures
import studioworkflow.bridge as bridge
from studioworkflow.bridge import (DeliveryNeedsSync, FileChanged, Workspace, atomic_write, inside, lock_file,
                                   maintenance_timeout, read_text, safe_relative)


def link_directory(link: Path, target: Path):
    """Falls back to a junction where Windows refuses unprivileged symlinks."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if os.name != "nt" or getattr(error, "winerror", None) != 1314:
            raise
        import _winapi
        _winapi.CreateJunction(str(target), str(link))


class WorkspaceCase(unittest.TestCase):
    record = fixtures.WorkflowTest.record
    post = fixtures.WorkflowTest.post
    snapshot = fixtures.WorkflowTest.snapshot
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.root = self.workspace.root  # resolved (/private/var on macOS, 8.3 names on Windows)

    def records(self, count, source="return {}\n"):
        return [self.record(source.format(index), f"Folder{index % 3}/Script{index}.luau") for index in range(count)]


class ConnectionPoolTest(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.workspace.pool_connections()
        self.addCleanup(self.workspace.close)

    def test_nested_connects_get_distinct_connections_and_are_reused(self):
        with self.workspace.connect() as outer, self.workspace.connect() as inner:
            self.assertIsNot(outer, inner)
        self.assertEqual(len(self.workspace.idle_connections), 2)
        with self.workspace.connect() as again:
            self.assertIn(again, (outer, inner))

    def test_exception_rolls_back_and_returns_a_clean_connection(self):
        with self.assertRaises(RuntimeError):
            with self.workspace.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("INSERT INTO leases VALUES('main','x.luau',1)")
                raise RuntimeError("rejected request")
        self.assertFalse(connection.in_transaction)
        with self.workspace.connect() as reused:
            self.assertIs(reused, connection)
            reused.execute("BEGIN IMMEDIATE")  # no transaction left open by the failed block
            self.assertIsNone(reused.execute("SELECT 1 FROM leases").fetchone())

    def test_block_commits_implicit_transactions_for_other_connections(self):
        with self.workspace.connect() as connection:
            connection.execute("INSERT INTO leases VALUES('main','x.luau',1)")
        reader = sqlite3.connect(self.workspace.database)
        self.addCleanup(reader.close)
        self.assertEqual(reader.execute("SELECT path FROM leases").fetchall(), [("x.luau",)])

    def test_durability_is_chosen_per_block_on_a_reused_connection(self):
        with self.workspace.connect(durable=False) as connection:
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 1)
        with self.workspace.connect() as reused:
            self.assertIs(reused, connection)
            self.assertEqual(reused.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_threads_use_exclusive_connections(self):
        with self.workspace.connect() as connection:
            connection.execute("INSERT INTO outbound_control VALUES('counter',0,'',0)")
        errors = []

        def increment():
            try:
                for _ in range(25):
                    with self.workspace.connect() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        value = connection.execute("SELECT updated FROM outbound_control WHERE scope='counter'").fetchone()[0]
                        connection.execute("UPDATE outbound_control SET updated=? WHERE scope='counter'", (value + 1,))
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=increment) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(errors, [])
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT updated FROM outbound_control WHERE scope='counter'").fetchone()[0], 150)
        self.assertLessEqual(len(self.workspace.idle_connections), self.workspace.pool_size)

    def test_close_lets_the_workspace_directory_be_removed(self):
        self.snapshot()
        self.post("/heartbeat")
        self.assertTrue(self.workspace.idle_connections)
        self.workspace.close()
        self.assertEqual(self.workspace.idle_connections, [])
        with self.workspace.connect():
            pass  # still usable, without pooling
        self.assertEqual(self.workspace.idle_connections, [])
        shutil.rmtree(self.workspace.state)  # Windows refuses to delete a database that is still open

    def test_read_only_workspace_reuses_reader_connections(self):
        self.snapshot()
        reader = Workspace(self.root, read_only=True)
        reader.pool_connections()
        self.addCleanup(reader.close)
        self.assertEqual(reader.status()["main"]["state"], "ready")
        self.assertEqual(reader.status()["main"]["scripts"], 1)
        self.assertEqual(len(reader.idle_connections), 1)
        with self.assertRaises(sqlite3.OperationalError):
            with reader.connect() as connection:
                connection.execute("DELETE FROM scripts")
        self.assertEqual(reader.status()["main"]["scripts"], 1)


class OneShotWorkspaceTest(WorkspaceCase):
    def test_workspace_without_a_pool_keeps_no_connection_open(self):
        self.snapshot()
        self.post("/heartbeat")
        self.assertEqual(self.workspace.idle_connections, [])
        shutil.rmtree(self.workspace.state)


class DurableDeliveryTest(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.snapshot()

    def test_plain_heartbeat_commits_without_a_wal_sync(self):
        with patch.object(self.workspace, "receive_transaction", wraps=self.workspace.receive_transaction) as transaction:
            self.post("/heartbeat")
        self.assertEqual([call.kwargs.get("durable") for call in transaction.call_args_list], [False])

    def test_heartbeat_that_hands_out_an_operation_commits_durably_once(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)
        with patch.object(self.workspace, "receive_transaction", wraps=self.workspace.receive_transaction) as transaction:
            reply = self.post("/heartbeat")
        self.assertEqual([call.kwargs.get("durable", True) for call in transaction.call_args_list], [False, True])
        self.assertEqual([job["id"] for job in reply["operations"]], [operation["id"]])
        self.assertEqual(self.workspace.operation(operation["id"])["state"], "delivered")
        self.assertEqual(self.post("/heartbeat")["operations"], [])

    def test_heartbeat_that_hands_out_a_package_export_commits_durably_once(self):
        with self.workspace.connect() as connection:
            connection.execute("INSERT INTO package_exports(id,place,package_id,state,created) VALUES('export','main','7','requested',?)",
                               (time.time(),))
        with patch.object(self.workspace, "receive_transaction", wraps=self.workspace.receive_transaction) as transaction:
            reply = self.post("/heartbeat", package_exports=True)
        self.assertEqual([call.kwargs.get("durable", True) for call in transaction.call_args_list], [False, True])
        self.assertEqual([export["id"] for export in reply["package_exports"]], ["export"])
        self.assertEqual(self.post("/heartbeat", package_exports=True)["package_exports"], [])

    def test_fast_transaction_refuses_to_hand_out_an_operation(self):
        self.local("return 2\n")
        operation = self.workspace.queue_apply("main", self.path)
        with self.assertRaises(DeliveryNeedsSync):
            self.workspace.receive_transaction("/heartbeat", {"place_id": 1, "session": "a", "mode": "Edit"}, durable=False)
        self.assertEqual(self.workspace.operation(operation["id"])["state"], "queued")


class SnapshotWriteTest(WorkspaceCase):
    def mirror(self, path):
        return self.root / "studio/main/Source" / path

    def test_files_copies_are_synced_and_source_mirror_is_not(self):
        records = self.records(12)
        with patch("os.fsync", wraps=os.fsync) as fsync:
            self.snapshot(records)
        self.assertEqual(fsync.call_count, len(records))
        for record in records:
            self.assertEqual(read_text(self.workspace.work_file("main", record["path"])), record["source"])
            self.assertEqual(read_text(self.mirror(record["path"])), record["source"])

    def test_snapshot_rewrites_a_corrupted_or_torn_mirror(self):
        records = self.records(3)
        self.snapshot(records)
        same_size, truncated = (self.mirror(record["path"]) for record in records[:2])
        for path, content in ((same_size, "x" * len(records[0]["source"])), (truncated, "")):
            path.chmod(0o600)
            path.write_text(content, encoding="utf-8")
        self.snapshot(records)
        for record in records:
            self.assertEqual(read_text(self.mirror(record["path"])), record["source"])
            self.assertEqual(read_text(self.workspace.work_file("main", record["path"])), record["source"])

    def test_mirror_torn_inside_a_character_is_rewritten(self):
        records = self.records(2, "return '€{}'\n")
        self.snapshot(records)
        for record in records:
            path = self.mirror(record["path"])
            path.chmod(0o600)
            path.write_bytes(record["source"].encode()[:9])  # cut inside the three-byte euro sign
        self.post("/changes", scripts=[records[0]])  # applied alone
        self.assertEqual(read_text(self.mirror(records[0]["path"])), records[0]["source"])
        self.snapshot(records)  # applied overlapped
        for record in records:
            self.assertEqual(read_text(self.mirror(record["path"])), record["source"])

    def test_unchanged_reconnect_rewrites_identities_but_not_bases(self):
        records = self.records(5)
        self.snapshot(records)
        with self.workspace.connect() as connection:
            connection.executescript("""
                CREATE TABLE writes(target TEXT);
                CREATE TRIGGER base_written AFTER INSERT ON file_bases BEGIN INSERT INTO writes VALUES('base'); END;
                CREATE TRIGGER identity_written AFTER INSERT ON file_identities BEGIN INSERT INTO writes VALUES('identity'); END;
            """)
            observed = dict(connection.execute("SELECT path,updated FROM scripts").fetchall())
        time.sleep(0.01)
        self.snapshot(records)
        self.post("/disconnect")
        self.snapshot(records, session="b")
        with self.workspace.connect() as connection:
            writes = [row[0] for row in connection.execute("SELECT target FROM writes")]
            refreshed = dict(connection.execute("SELECT path,updated FROM scripts").fetchall())
            identities = {row[0] for row in connection.execute("SELECT session FROM file_identities")}
        self.assertEqual(writes, ["identity"] * len(records))
        self.assertEqual(identities, {"b"})
        self.assertTrue(all(refreshed[path] > observed[path] for path in observed))  # updated still tracks the last observation
        self.assertEqual(self.workspace.status()["main"]["state"], "ready")

    def test_search_index_keeps_one_row_per_script(self):
        records = self.records(4)
        self.snapshot(records)
        self.post("/changes", scripts=[self.record("return 'edited'\n", records[0]["path"])])
        self.snapshot(records[1:] + [self.record("return 'new'\n", "Folder9/New.luau")])
        with self.workspace.connect() as connection:
            indexed = sorted(row[0] for row in connection.execute("SELECT path FROM search WHERE place='main'"))
            scripts = sorted(row[0] for row in connection.execute("SELECT path FROM scripts WHERE place='main'"))
        self.assertEqual(indexed, scripts)
        self.assertEqual(len(self.workspace.query("new", "main", 10, observed=True)["results"]), 1)

    def test_failed_write_rolls_back_the_snapshot(self):
        records = self.records(6)
        failing = self.workspace.work_file("main", records[3]["path"])

        def write(path, *arguments, **options):
            if path == failing:
                raise PermissionError("locked by another program")
            return atomic_write(path, *arguments, **options)

        with patch("studioworkflow.bridge.atomic_write", side_effect=write), self.assertRaises(PermissionError):
            self.snapshot(records)
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM scripts").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT expected FROM sessions").fetchone()[0], -1)
        self.assertNotEqual(self.workspace.status()["main"]["state"], "ready")
        self.snapshot(records)
        self.assertEqual(self.workspace.status()["main"]["state"], "ready")

    def test_local_save_during_the_refresh_is_not_overwritten(self):
        self.snapshot()
        target = self.workspace.work_file("main", self.path)

        def save_then_write(path, *arguments, **options):
            if path == target:
                path.write_text("return 'saved meanwhile'\n", encoding="utf-8", newline="")
            return atomic_write(path, *arguments, **options)

        with patch("studioworkflow.bridge.atomic_write", side_effect=save_then_write), self.assertRaises(FileChanged):
            self.snapshot([self.record("return 'collaborator'\n")])
        self.assertEqual(read_text(target), "return 'saved meanwhile'\n")
        self.snapshot([self.record("return 'collaborator'\n")])
        self.assertEqual(read_text(target), "return 'saved meanwhile'\n")  # kept as a local edit over the new base
        with self.workspace.connect() as connection:
            base = connection.execute("SELECT source FROM file_bases WHERE path=?", (self.path,)).fetchone()[0]
        self.assertEqual(base, "return 1\n")

    def test_a_file_taken_away_as_soon_as_it_appears_was_written(self):
        target, replace, taken = self.workspace.state / "request.json", os.replace, []

        def take(temporary, path):
            replace(temporary, path)
            taken.append((read_text(path), stat.S_IMODE(path.stat().st_mode)))
            path.unlink()
        with patch("studioworkflow.bridge.os.replace", side_effect=take):
            atomic_write(target, "{}")
        (text, mode), = taken
        self.assertEqual(text, "{}")
        if os.name != "nt":
            self.assertEqual(mode, 0o600)

    def test_a_mirror_file_stays_read_only(self):
        target = self.workspace.state / "mirror.luau"
        for text in ("return 1\n", "return 2\n"):
            atomic_write(target, text, mode=0o444)
            self.assertEqual((read_text(target), target.stat().st_mode & 0o222), (text, 0))
        target.chmod(0o600)

    def test_names_that_one_file_system_may_equate_are_applied_in_order(self):
        records = [self.record("return 1\n", "Folder/i.luau"), self.record("return 2\n", "Folder/ı.luau")]
        with patch.object(self.workspace, "apply_snapshot") as overlapped:
            self.snapshot(records)
        overlapped.assert_not_called()
        with patch.object(self.workspace, "apply_snapshot", wraps=self.workspace.apply_snapshot) as overlapped:
            self.snapshot(self.records(3))
        overlapped.assert_called_once()


class PathBatchTest(WorkspaceCase):
    def test_linked_directory_is_rejected_inside_and_outside_a_batch(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        files = self.root / "studio/main/Files"
        files.mkdir(parents=True)
        link_directory(files / "Linked", outside)
        self.addCleanup(os.rmdir if os.name == "nt" else os.unlink, files / "Linked")
        with self.assertRaisesRegex(ValueError, "Symlink"):
            self.workspace.work_file("main", "Linked/Script.luau")
        with self.workspace.path_batch():
            self.assertEqual(self.workspace.work_file("main", "Plain/Script.luau"), files / "Plain/Script.luau")
            with self.assertRaisesRegex(ValueError, "Symlink"):
                self.workspace.work_file("main", "Linked/Script.luau")
        with self.assertRaisesRegex(ValueError, "Symlink"):
            self.snapshot([self.record("return 1\n", "Linked/Script.luau")])
        self.assertEqual(list(outside.iterdir()), [])

    def test_linked_entry_is_resolved_alone_in_a_directory_with_links(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        folder = self.root / "studio/main/Files/Folder"
        folder.mkdir(parents=True)
        link_directory(folder / "Escape.luau", outside)
        self.addCleanup(os.rmdir if os.name == "nt" else os.unlink, folder / "Escape.luau")
        with self.workspace.path_batch():
            self.assertEqual(self.workspace.work_file("main", "Folder/Plain.luau"), folder / "Plain.luau")
            with self.assertRaisesRegex(ValueError, "Symlink"):
                self.workspace.work_file("main", "Folder/Escape.luau")

    def test_directories_below_a_link_are_not_taken_for_contained(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "Deep/Deeper").mkdir(parents=True)
        files = self.root / "studio/main/Files"
        (files / "Real/Inner").mkdir(parents=True)
        (files / "Group").mkdir()
        remove = os.rmdir if os.name == "nt" else os.unlink
        for name, target in (("Out", outside), ("In", files / "Real")):
            link_directory(files / "Group" / name, target)
            self.addCleanup(remove, files / "Group" / name)
        for _ in range(2):
            with self.workspace.path_batch():
                for path in ("Group/Out/Deep/Deeper/A.luau", "Group/Out/A.luau", "Group/Out/New/A.luau"):
                    for _ in range(2):
                        with self.assertRaisesRegex(ValueError, "Symlink"):
                            self.workspace.work_file("main", path)
                for path in ("Group/In/Inner/A.luau", "Real/Inner/A.luau", "Group/Plain/A.luau", "A.luau"):
                    self.assertEqual(self.workspace.work_file("main", path), files / path)

    def test_an_opening_place_checks_each_directory_once(self):
        records = [self.record(f"return {number}\n", f"Folder{number % 3}/Inner/S{number}.luau") for number in range(30)]
        self.snapshot(records)
        with patch.object(bridge, "contains_link", side_effect=bridge.contains_link) as looked, \
                patch.object(bridge.Path, "resolve", autospec=True, side_effect=bridge.Path.resolve) as resolved:
            self.snapshot(records)
        self.assertEqual(looked.call_count, 2 * (1 + 3 + 3))
        self.assertLess(resolved.call_count, 10)

    def test_batch_cache_is_scoped_to_the_block_and_thread(self):
        seen = []
        with self.workspace.path_batch():
            outer = self.workspace.batch.directories
            with self.workspace.path_batch():
                self.assertIs(self.workspace.batch.directories, outer)
            thread = threading.Thread(target=lambda: seen.append(getattr(self.workspace.batch, "directories", None)))
            thread.start()
            thread.join()
            self.workspace.work_file("main", self.path)
            self.assertTrue(outer)
        self.assertIsNone(self.workspace.batch.directories)
        self.assertEqual(seen, [None])

    def test_module_level_check_still_resolves_every_path(self):
        self.assertEqual(inside(self.root, "a/b.luau"), self.root / "a/b.luau")
        self.assertEqual(inside(self.root, "a/b.luau", {}), self.root / "a/b.luau")

    def test_relative_path_rules_are_unchanged(self):
        for value in ("a/b.luau", "A b/c.luau", "café/\U0001F3B2.luau"):
            self.assertEqual(safe_relative(value), value)
        for value, message in (("", "Invalid"), ("a\\b", "Invalid"), ("a\x00b", "Invalid"), ("/a", "inside"),
                               ("a//b", "inside"), ("a/./b", "inside"), ("a/../b", "inside"), ("a/", "inside"),
                               ("con.luau", "reserved"), ("a /b", "reserved"), ("a./b", "reserved"),
                               ("a:b", "nonportable"), ("a\x1fb", "nonportable"), ('a"b', "nonportable")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                safe_relative(value)

    def test_read_text_of_missing_file_or_folder_is_none(self):
        self.assertIsNone(read_text(self.root / "missing.luau"))
        (self.root / "file").write_text("x")
        self.assertIsNone(read_text(self.root / "missing/child.luau"))
        self.assertIsNone(read_text(self.root / "file" / "child.luau"))


class MaintenanceTest(WorkspaceCase):
    def test_auto_sync_reports_when_a_save_settles(self):
        self.workspace.config.update(auto_sync=True, sync_debounce_seconds=1.5)
        self.snapshot()
        self.local("return 2\n")
        now = time.time()
        self.assertEqual(self.workspace.auto_sync(now), now + 1.5)
        self.assertIsNone(self.workspace.auto_sync(now + 2))
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT state FROM operations").fetchone()[0], "queued")

    def test_maintenance_wakes_for_a_settling_save_without_spinning(self):
        self.assertEqual(maintenance_timeout(False, 100.5, 100), bridge.IDLE_TICK_SECONDS)
        self.assertEqual(maintenance_timeout(True, None, 100), 1)
        self.assertAlmostEqual(maintenance_timeout(True, 100.4, 100), 0.4)
        self.assertEqual(maintenance_timeout(True, 99, 100), 0.25)
        self.assertEqual(maintenance_timeout(True, 100.1, 100), 0.25)
        self.assertEqual(maintenance_timeout(True, 105, 100), 1)

    def test_a_save_that_a_failed_scan_left_overdue_does_not_spin(self):
        self.assertEqual(bridge.next_scan_at(100, 1, float("inf")), 101)
        self.assertEqual(bridge.next_scan_at(100, 1, 100.1), 100.1)
        for due in (100, 99, 0):
            self.assertEqual(bridge.next_scan_at(100, 1, due), 100.25)


class LockFileTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_contended_lock_of_a_new_empty_file_stays_exclusive(self):
        errors, holders, overlaps = [], [], []
        for round_number in range(15):
            path = self.root / f"round-{round_number}.lock"
            barrier = threading.Barrier(4)

            def contend():
                try:
                    with path.open("a+b") as stream:
                        barrier.wait()
                        lock_file(stream)
                        holders.append(1)
                        if len(holders) > 1:
                            overlaps.append(round_number)
                        time.sleep(0.002)
                        holders.pop()
                except BaseException as error:
                    errors.append(error)

            threads = [threading.Thread(target=contend) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(overlaps, [])

    def test_non_blocking_lock_reports_a_holder_without_writing(self):
        path = self.root / "bridge.lock"
        with path.open("a+b") as holder:
            lock_file(holder, blocking=False)
            with path.open("a+b") as other, self.assertRaises(BlockingIOError):
                lock_file(other, blocking=False)
            self.assertEqual(path.stat().st_size, 0)
        with path.open("a+b") as other:
            lock_file(other, blocking=False)

    def test_blocking_lock_waits_for_the_holder(self):
        path = self.root / "wait.lock"
        acquired = threading.Event()
        release = threading.Event()

        def hold():
            with path.open("a+b") as stream:
                lock_file(stream)
                acquired.set()
                release.wait(10)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(acquired.wait(10))
        threading.Timer(0.3, release.set).start()
        started = time.monotonic()
        with path.open("a+b") as stream:
            lock_file(stream)
            waited = time.monotonic() - started
        thread.join(10)
        self.assertGreaterEqual(waited, 0.2)
        self.assertLess(waited, 5)


if __name__ == "__main__":
    unittest.main()
