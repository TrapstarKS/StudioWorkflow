"""Bound the work of a search or poll without skipping a local change or an outstanding write."""

from contextlib import closing
import sqlite3
import unittest
from unittest.mock import Mock, patch

import test_bridge_files as files
import test_bridge_live as live
from studioworkflow import bridge_files


class SearchIndex(unittest.TestCase):
    def test_dense_search_stops_early_and_sparse_search_reads_paths_in_batches(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.executescript("""
            CREATE TABLE scripts(path TEXT);
            CREATE VIRTUAL TABLE search USING fts5(place UNINDEXED,path,source);
        """)
        count = 129
        db.executemany("INSERT INTO search VALUES(?,?,?)", (
            ("main" if i else "hub", f"{i}.luau", "common rare" if i < count else "common")
            for i in range(count * bridge_files.DENSE)))
        db.execute("INSERT INTO scripts SELECT path FROM search")
        index, connection = bridge_files.FileSearch(), Mock(wraps=db)
        self.assertIsNone(index._hits(connection, ["common"], ["main"]))
        sql, parameters = connection.execute.call_args.args
        self.assertIn("LIMIT", sql)
        self.assertEqual(parameters[-1], count + 1)

        connection.reset_mock()
        hits = index._hits(connection, ["rare"], ["main"])
        self.assertEqual(hits, {"main": {f"{i}.luau" for i in range(1, count)}})
        self.assertLessEqual(connection.execute.call_count, 5)


class FileSearch(files.FilesCase):
    def test_one_match_does_not_schedule_the_whole_batch_of_changed_files(self):
        self.ws.local_files.touch("main", self.sources)
        self.enterContext(patch.object(bridge_files, "FEW_FILES", 0))
        self.enterContext(patch.object(bridge_files, "READERS", 1))
        with patch.object(self.ws, "work_file", wraps=self.ws.work_file) as opened:
            answer = self.ws.query("local", "main", 1)
        self.assertEqual([row["path"] for row in answer["results"]], [files.FIRST])
        self.assertLessEqual(opened.call_count, 2)

    def test_disk_misses_need_no_script_row_but_empty_excerpts_and_read_errors_do(self):
        self.file(files.FIRST).write_bytes(b"\r\nreturn 'changed'\n")
        self.file(files.SECOND).write_bytes(b"\xff")
        self.file(files.THIRD).write_bytes(b"return 'changed'\n")
        asked, unread = [], []
        with self.ws.connect() as db:
            db.set_trace_callback(asked.append)
            matches = list(self.ws._file_matches(db, ["first"], ["main", "hub"], unread))
            db.set_trace_callback(None)
        self.assertEqual(sum("FROM inventory_versions" in sql for sql in asked), 1)
        self.assertFalse(any("search MATCH" in sql for sql in asked))
        self.assertEqual([(row["path"], text) for row, text in matches], [(files.FIRST, "")])
        self.assertEqual([(row["path"], key) for row, key in unread], [(files.SECOND, ("main", files.SECOND))])
        details = [query for query in asked if query.startswith("SELECT place,path,instance_path")]
        self.assertEqual(len(details), 2)


class Sync(live.LiveCase):
    def test_each_poll_reads_its_session_once_and_notices_invalidation(self):
        self.open()
        asked = []
        with self.ws.connect() as db:
            first = self.ws.work_generation(db, "main")
            db.set_trace_callback(asked.append)
            self.ws._poll_answer(db, "main", self.session, 2, first)
            db.execute("UPDATE sessions SET expected=-1 WHERE place='main'")
            answer = self.ws._poll_answer(db, "main", self.session, 2, first)
            db.set_trace_callback(None)
        self.assertEqual(sum("FROM sessions" in sql for sql in asked), 2)
        self.assertTrue(answer["work"])
        self.assertEqual(answer["generation"], first + 1)

    def test_wait_keeps_the_newest_outstanding_operation_for_this_file_only(self):
        self.open()
        with self.ws.connect() as db:
            db.executemany("""INSERT INTO operations
                (id,place,session,path,instance_id,baseline,source,state,created,observed)
                VALUES(?,'main','plugin-a',?,'x','','',?,?,?)""", [
                    ("old", self.path, "queued", 1, 0), ("sent", self.path, "applied", 2, 0),
                    ("done", self.path, "applied", 3, 1), ("other", "Other.luau", "uncertain", 4, 0)])
        body = {"place": "main", "paths": [self.path], "flush": False}
        item, = self.ws.wait_probe(body)["files"]
        self.assertEqual((item["operation_id"], item["state"]), ("sent", "pending"))
        with self.ws.connect() as db:
            db.execute("UPDATE operations SET state='uncertain' WHERE id='sent'")
        item, = self.ws.wait_probe(body)["files"]
        self.assertEqual((item["operation_id"], item["state"]), ("sent", "blocked"))


if __name__ == "__main__":
    unittest.main()
