"""Cost bounds and invalidation for one edit in a large workspace."""

from contextlib import contextmanager
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_bridge_files as files
import test_bridge_live as live
from test_bridge_incremental import returned_text
from studioworkflow import bridge, bridge_files, bridge_live


class Inventory(live.LiveCase):
    def test_an_edit_does_not_fetch_unrelated_names_or_count_the_whole_list(self):
        self.open(self.record(), self.record(path="Other.luau"))
        with returned_text(self.ws) as values, patch.object(self.ws, "_script_count", side_effect=AssertionError):
            self.post("/changes", scripts=[self.record("return 2\n")])
        self.assertNotIn("Other.luau", values)
        self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 2\n")

    def test_ascii_and_unicode_aliases_fail_in_either_direction_before_the_first_write(self):
        names = "Straße.luau", "STRASSE.luau"
        for old, new in (names, names[::-1]):
            self.open(self.record(), self.record(path=old))
            with self.assertRaisesRegex(ValueError, "collision"):
                self.post("/changes", scripts=[self.record("return 2\n"), self.record(path=new)])
            with self.assertRaisesRegex(ValueError, "collision"):
                self.post("/changes", scripts=[self.record("return 2\n")], deleted=[new])
            self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 1\n")
            self.open(self.record())

    def test_a_collision_in_the_last_batch_stops_the_first_one(self):
        self.open()
        batch = [self.record(path=f"New/S{i}.luau") for i in range(129)]
        with self.assertRaisesRegex(ValueError, "collision"):
            self.post("/changes", scripts=batch + [self.record(path=self.path.lower())])
        self.assertFalse(self.ws.work_file("main", batch[0]["path"]).exists())

    def test_the_original_count_survives_an_addition_and_a_removal_together(self):
        self.open(self.record(), self.record(path="Old.luau"))
        self.post("/changes", scripts=[self.record(path="New.luau")], deleted=["Old.luau"])
        updating = self.info()["updating"]
        self.assertEqual((updating["before"], updating["scripts"]), (2, 2))

    def test_observed_package_search_fetches_only_hits_in_other_places(self):
        self.ws.config["package_owner"] = "hub"
        package = self.record("return 'rare'\n")
        package["metadata"]["package"] = {"root": "ReplicatedStorage"}
        self.open(package, self.record("return 'rare'\n", "Free.luau"), self.record(path="Unrelated.luau"))
        for full in (False, True):
            with returned_text(self.ws) as values:
                result = self.ws.query("rare", None, 5, full=full, observed=True)
            self.assertEqual([item["path"] for item in result["results"]], ["Free.luau"])
            self.assertNotIn("Unrelated.luau", values)


class Local(files.FilesCase):
    def test_windows_lost_events_or_failed_marker_force_text_checks_even_when_dates_match(self):
        local = self.ws.local_files
        folder = local.folder("main")
        watch = local.watch = bridge_live.FolderWatch([folder], Mock())
        watch.mac, watch.active = False, True
        watch.changed = {str(local.folder(name)): set() for name in self.ws.config["places"]}
        watch.settle = Mock(return_value=True)
        windows = SimpleNamespace(name="nt")
        for failure, word in (("overflow", "fresh"), ("marker", "later")):
            with self.subTest(failure=failure):
                previous = local.places["main"]
                self.file(files.FIRST).write_bytes(self.sources[files.FIRST].replace("alpha", word).encode())
                if failure == "overflow":
                    watch._sort(None)
                else:
                    watch.settle.return_value = False
                with patch.object(bridge_files, "os", windows), patch.object(bridge_files, "listing", return_value=previous):
                    self.assertFalse(self.ws.verify("main")["in_sync"])
                    watch.settle.return_value = True
                    self.assertEqual(self.ws._other_files("main", {files.SECOND})["count"], 1)
                    self.assertEqual(self.found(word), [files.FIRST])
                    self.assertEqual(self.scan(), {files.FIRST})
                    self.assertEqual(self.scan(), set())
                    self.file(files.FIRST).write_bytes(self.sources[files.FIRST].encode())
                    local.touch("main", [files.FIRST])
                    self.assertEqual(self.scan(), {files.FIRST})

    def test_verify_caches_script_facts_but_observes_pending_writes_and_new_metadata(self):
        self.enterContext(patch.object(type(self.ws.local_files), "watching", True))
        self.assertTrue(self.ws.verify("main")["in_sync"])
        with self.ws.connect() as writer:
            writer.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                VALUES('writing','main','plugin-a',?,'id','base','new','uncertain',1)""", (files.FIRST,))
        with returned_text(self.ws) as values:
            pending = self.ws.verify("main")
        self.assertNotIn(files.SECOND, values)
        self.assertEqual(pending["pending_writes"], [{"path": files.FIRST, "state": "uncertain"}])
        with self.ws.connect() as writer:
            writer.execute("""UPDATE scripts SET metadata='{"ambiguous": true}' WHERE path=?""", (files.SECOND,))
        self.assertEqual(self.ws.verify("main")["ambiguous_scripts"], 1)

    def test_an_idle_search_and_proof_reuse_the_same_files_without_a_watch(self):
        self.assertEqual(self.found("absent"), [])
        self.assertEqual(self.ws.differing_files("main")[1], [])
        with returned_text(self.ws) as values:
            self.assertEqual(self.found("absent"), [])
            self.assertEqual(self.ws.differing_files("main")[1], [])
        self.assertNotIn(files.SECOND, values)
        self.file(files.FIRST).write_bytes(b"return 'fresh'\n")
        with returned_text(self.ws) as values:
            self.assertEqual(self.found("fresh"), [files.FIRST])
        self.assertNotIn(files.SECOND, values)

    def test_a_committed_record_from_another_writer_invalidates_search_even_during_a_read(self):
        self.ws.local_files.watch = Mock(**{"settle.return_value": True, "take.return_value": set()})
        self.assertEqual(self.opened("alpha"), ([files.FIRST], 0))
        with self.ws.connect() as snapshot:
            snapshot.execute("BEGIN")
            self.assertIn(files.FIRST, self.ws.known_files(snapshot, "main"))
            with self.ws.connect() as writer:
                writer.execute("DELETE FROM local_files WHERE path=?", (files.FIRST,))
            self.assertEqual(self.opened("alpha"), ([files.FIRST], 1))
            self.assertIn(files.FIRST, self.ws.known_files(snapshot, "main"))
        self.assertEqual(self.opened("alpha"), ([files.FIRST], 1))

    def test_a_new_identity_or_session_invalidates_the_whole_place_proof(self):
        self.assertEqual(self.ws._other_files("main", {files.FIRST})["count"], 0)
        with self.ws.connect() as writer:
            writer.execute("UPDATE file_identities SET instance_id='replaced' WHERE path=?", (files.SECOND,))
        self.assertEqual(self.ws._other_files("main", {files.FIRST})["files"],
                         [{"path": files.SECOND, "state": "waiting"}])
        with self.ws.connect() as writer:
            writer.execute("UPDATE sessions SET session='other' WHERE place='main'")
        self.assertEqual(self.ws._other_files("main", {files.FIRST})["count"], 2)

    def test_a_wait_never_confirms_the_whole_place_across_two_inventories(self):
        compare = self.ws.differing_files
        request = {"place": "main", "paths": [files.FIRST], "others": True, "flush": False}

        def switch(*args, **kwargs):
            result = compare(*args, **kwargs)
            with self.ws.connect() as writer:
                writer.execute("UPDATE sessions SET inventory_id='new' WHERE place='main'")
            return result

        with patch.object(self.ws, "differing_files", side_effect=switch):
            self.assertEqual(self.ws.wait_probe(request)["others"], {"unknown": "changed"})
        self.assertEqual(self.ws.wait_probe(request)["others"], {"count": 0, "files": []})

    def test_a_writer_reading_its_own_uncommitted_records_cannot_publish_them(self):
        self.assertEqual(self.opened("alpha"), ([files.FIRST], 0))
        with self.assertRaises(RuntimeError), self.ws.connect() as writer:
            writer.execute("DELETE FROM local_files WHERE path=?", (files.FIRST,))
            self.assertNotIn(files.FIRST, self.ws.known_files(writer, "main"))
            raise RuntimeError
        with self.ws.connect() as writer:
            writer.execute("DELETE FROM local_files WHERE path=?", (files.SECOND,))
        self.assertEqual(self.opened("alpha"), ([files.FIRST], 1))
        with patch.object(self.ws, "work_file", wraps=self.ws.work_file) as opened:
            self.found("alpha")
        self.assertEqual([call.args[1] for call in opened.call_args_list], [files.SECOND])

    def test_same_length_and_date_with_a_new_stamp_is_archived_once(self):
        target = self.file(files.FIRST)
        info = target.stat()
        before = bridge_files.seen_file(info)
        target.write_bytes(self.sources[files.FIRST].replace("alpha", "fresh").encode())
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        original = bridge_files.seen_file

        def stamp(stat):
            if stat.st_ino == info.st_ino:
                return (*before[:2], before[2] + 1)
            return original(stat)

        with patch.object(bridge_files, "seen_file", stamp):
            self.assertEqual(self.scan(), {files.FIRST})
            self.assertEqual(self.scan(), set())
        events = self.ws.history("main", files.FIRST)["events"]
        self.assertEqual(sum(event["kind"] == "local_saved" for event in events), 1)

    def test_a_failed_commit_keeps_the_previous_settling_state(self):
        self.enterContext(patch.object(bridge_files, "RACY_NS", 10 ** 18))
        self.file(files.SECOND).write_bytes(b"return 123\n")
        before = dict(self.ws.unsettled_files)
        connect = self.ws.connect

        @contextmanager
        def refuse():
            with connect() as connection:
                yield connection
                if connection.in_transaction:
                    raise sqlite3.OperationalError("commit failed")

        with patch.object(self.ws, "connect", refuse), self.assertRaises(sqlite3.OperationalError):
            self.scan()
        self.assertEqual(self.ws.unsettled_files, before)
        self.assertEqual(self.scan(), {files.SECOND})

    def test_verify_compares_each_text_before_advancing_its_read_window(self):
        self.ws.local_files.touch("main", self.sources)
        compared = []
        check = bridge.same_but_line_endings

        def opened(pool, identities, **options):
            for index, (_, path) in enumerate(identities):
                self.assertEqual(len(compared), index)
                yield self.sources[path].replace("\n", "\r\n")

        def compare(local, source):
            compared.append(local)
            return check(local, source)

        with patch.object(self.ws, "_texts", opened), patch.object(bridge, "same_but_line_endings", compare):
            result = self.ws.verify("main")
        self.assertEqual((result["line_endings_only_count"], result["in_sync"]), (3, True))
