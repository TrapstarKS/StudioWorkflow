"""Search and status from what the index already knows. A record that is out of date must never hide an edit."""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_bridge_live as fixtures
from studioworkflow import bridge, bridge_files, bridge_live, mcp, mcp_bridge, mcp_health, studio
from test_bridge_performance import link_directory

FIRST, SECOND, THIRD = (f"ReplicatedStorage/{name}.luau" for name in ("First", "Second", "Third"))
OLD = 60  # seconds


class FilesCase(fixtures.LiveCase):
    def setUp(self):
        super().setUp()
        if os.name != "nt":  # age() cannot set the change time back, and that time tells every write apart
            self.enterContext(patch.object(bridge_files, "RACY_NS", 0))
        self.sources = {FIRST: "local alpha = 1\nreturn alpha\n", SECOND: "local beta = 2\n", THIRD: "local gamma = 3\n"}
        self.open(*(self.record(source, path) for path, source in self.sources.items()))
        for path in self.sources:
            self.age(path)
        self.fingerprints = {}
        self.scan()

    def file(self, path):
        return self.ws.work_file("main", path)

    def age(self, path):
        """A file saved long enough ago for its time to tell the next save."""
        past = time.time() - OLD
        os.utime(self.file(path), (past, past))

    def scan(self, ws=None):
        return {path for _, path in (ws or self.ws).archive_local_changes(self.fingerprints if ws is None else {})}

    def found(self, query, ws=None):
        return [item["path"] for item in (ws or self.ws).query(query, "main", 50)["results"]]

    def opened(self, query, ws=None):
        """(results, how many files the search opened)."""
        ws, opened = ws or self.ws, []
        work_file = ws.work_file
        with patch.object(ws, "work_file", side_effect=lambda *names: opened.append(names) or work_file(*names)):
            return self.found(query, ws), len(opened)


class Verify(FilesCase):
    def verify(self):
        """(answer, the files it opened)."""
        opened, work_file = [], self.ws.work_file
        with patch.object(self.ws, "work_file", side_effect=lambda *names: opened.append(names[1]) or work_file(*names)):
            return self.ws.verify("main"), opened

    def test_without_the_folder_watch_windows_opens_every_file(self):
        """A tool that writes the same length and puts the old date back leaves nothing else to tell it by."""
        info = self.file(FIRST).stat()
        with self.file(FIRST).open("r+b") as stream:
            stream.write(self.sources[FIRST].encode().replace(b"alpha", b"later"))
        os.utime(self.file(FIRST), ns=(info.st_atime_ns, info.st_mtime_ns))
        result, opened = self.verify()
        self.assertEqual(([row["path"] for row in result["differing"]], result["in_sync"]), ([FIRST], False))
        self.assertEqual(len(opened), 3 if os.name == "nt" else 1)

    def test_the_rest_of_the_place_is_told_only_from_files_the_watch_heard_or_this_bridge_read(self):
        info = self.file(FIRST).stat()
        with self.file(FIRST).open("r+b") as stream:
            stream.write(self.sources[FIRST].encode().replace(b"alpha", b"later"))
        os.utime(self.file(FIRST), ns=(info.st_atime_ns, info.st_mtime_ns))
        left = {"count": 1, "files": [{"path": FIRST, "state": "modified"}]}
        self.assertEqual(self.ws._other_files("main", {SECOND}), left)
        with patch.object(bridge_live, "OTHERS_OPENED", 2):
            self.assertEqual(self.ws._other_files("main", {SECOND}), None if os.name == "nt" else left)
        self.enterContext(patch.object(type(self.ws.local_files), "watching", True))
        if os.name != "nt":
            return
        self.ws.known_fingerprints()  # what a bridge that starts takes from the record of the one before it
        self.assertEqual(self.ws._other_files("main", {SECOND}), left)
        self.ws.verify_inherited()
        self.assertEqual(self.ws._other_files("main", {SECOND}), left, "handed to the next scan, which did not run yet")

    def test_only_a_file_that_its_record_does_not_prove_is_opened(self):
        self.enterContext(patch.object(type(self.ws.local_files), "watching", True))
        result, opened = self.verify()
        self.assertEqual((result["in_sync"], result["matching"], opened), (True, 3, []))
        self.file(FIRST).write_text("local fresh = 1\n", encoding="utf-8")
        result, opened = self.verify()
        self.assertEqual((opened, [row["path"] for row in result["differing"]]), ([FIRST], [FIRST]))
        self.assertEqual((result["in_sync"], result["matching"]), (False, 2))
        self.scan()
        self.age(FIRST)
        self.assertEqual([row["path"] for row in self.verify()[0]["differing"]], [FIRST])

    def test_a_script_changed_in_the_place_a_deleted_and_a_new_file_are_listed(self):
        with self.ws.connect() as connection:
            connection.execute("UPDATE scripts SET source='return 9\n',hash=? WHERE path=?", (bridge.digest("return 9\n"), FIRST))
        self.file(SECOND).unlink()
        self.file("ReplicatedStorage/New.luau").write_text("return 1\n", encoding="utf-8")
        result, _ = self.verify()
        self.assertEqual([row["path"] for row in result["differing"]], [FIRST])
        self.assertEqual((result["missing_local"], result["local_only"]), ([SECOND], ["ReplicatedStorage/New.luau"]))
        self.assertEqual(result["matching"], 1)

    def test_a_file_written_again_under_the_same_size_and_time_is_opened(self):
        info = self.file(FIRST).stat()
        self.file(FIRST).write_bytes(self.sources[FIRST].encode().replace(b"alpha", b"later"))
        os.utime(self.file(FIRST), ns=(info.st_mtime_ns, info.st_mtime_ns))
        self.ws.local_files.touch("main", [FIRST])  # what the folder watch does with each name it hears
        self.assertEqual([row["path"] for row in self.verify()[0]["differing"]], [FIRST])


class Search(FilesCase):
    def test_a_known_file_is_found_without_being_opened(self):
        self.assertEqual(self.opened("alpha"), ([FIRST], 0))
        self.assertEqual(self.opened("absentWord"), ([], 0))

    def test_an_edit_made_outside_is_found_and_the_old_text_is_not(self):
        self.file(FIRST).write_text("local fresh = 1\n", encoding="utf-8")
        self.assertEqual(self.opened("fresh"), ([FIRST], 1))
        self.assertEqual(self.found("alpha"), [])
        self.scan()
        self.assertEqual((self.found("fresh"), self.found("alpha")), ([FIRST], []))

    def test_a_deleted_a_renamed_and_a_restored_file(self):
        self.file(FIRST).unlink()
        self.assertEqual(self.found("alpha"), [])
        os.rename(self.file(SECOND), self.file(FIRST))
        self.assertEqual((self.found("beta"), self.found("alpha")), ([FIRST], []))
        self.scan()
        self.assertEqual(self.found("beta"), [FIRST])

    def test_a_file_read_right_after_its_save_is_not_trusted_yet(self):
        same = self.sources[FIRST].encode()  # what the place has, so only the time could send a search to the file
        self.file(FIRST).write_bytes(same)
        self.scan()
        info = self.file(FIRST).stat()
        # The same size, and the time that a coarse clock would leave behind.
        self.file(FIRST).write_bytes(same.replace(b"alpha", b"later"))
        os.utime(self.file(FIRST), ns=(info.st_mtime_ns, info.st_mtime_ns))
        self.assertEqual((self.found("later"), self.found("alpha")), ([FIRST], []))

    def test_one_file_that_cannot_be_read_does_not_end_the_search(self):
        self.file(FIRST).write_bytes(b"return '\xff'\n")
        answer = self.ws.query("beta", "main", 5)
        self.assertEqual([item["path"] for item in answer["results"]], [SECOND])
        self.assertEqual(answer["unread"]["paths"], [f"studio/main/Files/{FIRST}"])
        self.scan()
        self.assertEqual(self.ws.query("beta", "main", 5)["unread"]["count"], 1)

    def test_a_few_changed_files_are_read_without_starting_threads(self):
        paths = [f"ReplicatedStorage/Few{number:02}.luau" for number in range(bridge_files.FEW_FILES + 1)]
        self.snapshot(*(self.record("return 1\n", path) for path in paths))
        for path in paths:
            self.age(path)
        self.scan()

        def edit(path):
            self.file(path).write_text("local fresh = 1\n", encoding="utf-8")

        for path in paths[1:]:
            edit(path)
        with patch("concurrent.futures.ThreadPoolExecutor", side_effect=RuntimeError("a pool")):
            self.assertEqual(self.found("fresh"), paths[1:])
            edit(paths[0])
            with self.assertRaisesRegex(RuntimeError, "a pool"):
                self.found("fresh")
        self.assertEqual(self.found("fresh"), paths)

    def test_the_answers_are_those_of_reading_every_file(self):
        words = ["alpha", "Beta", "ação", "AÇÃO", "_alpha", "alpha_beta", "x1", "ﬁm", "ßeta", "Kelvin", "\ue000icon", "e\u0301a"]
        choose = random.Random(5)
        records = []
        for number in range(60):
            lines = [" ".join(choose.choices(words, k=choose.randint(0, 5))) for _ in range(choose.randint(0, 6))]
            source = choose.choice(["\n", "\r\n", "\r"]).join(lines)
            records.append(self.record(source, f"Folder{number % 7}/{choose.choice(words[:2])}{number}.luau"))
        self.open(*records)
        for record in records:
            self.age(record["path"])
        self.scan()
        texts = {record["path"]: self.file(record["path"]).read_bytes().decode() for record in records}
        for number in range(150):
            terms = choose.sample([*words, "Folder3", "a", "absent"], choose.randint(1, 3))
            expected = []
            patterns = [re.compile(r"\b" + re.escape(term), re.I) for query in terms for term in re.findall(r"\w+", query)]
            for path, text in sorted(texts.items()):
                if all(pattern.search(path) or pattern.search(text) for pattern in patterns):
                    expected.append(path)
            with self.subTest(terms=terms):
                self.assertEqual(self.found(" ".join(terms)), expected[:50])  # the most a search answers


class Scan(FilesCase):
    """What one save costs. The index has thousands of scripts, and only the saved one is news."""

    def looked_at(self, ws=None):
        """(the changed files, the files the scan looked at)"""
        looked, file_key = [], self.ws._file_key
        with patch.object(self.ws, "_file_key", side_effect=lambda *names: looked.append(names[1]) or file_key(*names)):
            return self.scan(), {name for name in looked if name}

    def test_a_save_looks_only_at_the_saved_file(self):
        self.scan()
        self.assertEqual(self.looked_at(), (set(), set()))
        self.file(FIRST).write_text("local saved = 1\n", encoding="utf-8")
        self.assertEqual(self.looked_at(), ({FIRST}, {FIRST}))
        self.file(SECOND).write_text("local other = 1\n", encoding="utf-8")
        self.file(THIRD).unlink()
        self.assertEqual(self.looked_at(), ({SECOND}, {SECOND, THIRD}))
        self.assertEqual(self.looked_at(), (set(), set()))

    def test_a_script_changed_in_the_place_has_its_files_looked_at_again(self):
        self.scan()
        self.post("/changes", scripts=[self.record("local studio = 1\n", FIRST)])
        self.assertEqual(self.looked_at()[1], set(self.sources))
        self.assertEqual(self.looked_at(), (set(), set()))

    def test_a_file_that_did_not_open_is_tried_again(self):
        self.scan()
        self.file(FIRST).write_text("local saved = 1\n", encoding="utf-8")
        with patch.object(bridge, "read_text", side_effect=PermissionError("held")):
            self.assertEqual(self.scan(), {FIRST})
        self.assertEqual(self.ws.unread_files({("main", FIRST)}, self.fingerprints), {("main", FIRST)})
        self.assertEqual(self.scan(), {FIRST})
        self.assertEqual(self.ws.unread_files({("main", FIRST)}, self.fingerprints), set())
        self.assertEqual(self.scan(), set())

    def test_edits_that_wait_for_a_closed_studio_are_not_read_at_every_scan(self):
        self.file(FIRST).write_bytes(b"local saved = 1\n")
        with self.ws.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=0")
        self.ws.auto_sync(only={("main", FIRST)})
        with patch.object(self.ws, "work_file", side_effect=AssertionError("read again")):
            self.ws.auto_sync(only=set())
        self.open(*(self.record(source, path) for path, source in self.sources.items()))
        self.ws.ready_saves["main", FIRST] = bridge.digest("local saved = 1\n")
        self.ws.auto_sync(only=set())
        self.assertEqual([job["path"] for job in self.post("/heartbeat")["operations"]], [FIRST])


class Workers(unittest.TestCase):
    """The threads that answer requests."""

    def setUp(self):
        self.workers = bridge._Workers()
        self.addCleanup(self.workers.close)

    def test_the_thread_that_accepts_never_starts_one(self):
        started_by, start = set(), threading.Thread.start

        def record(thread):
            started_by.add(threading.current_thread().name)
            start(thread)

        self.workers.start()
        together = threading.Barrier(41)
        with patch.object(threading.Thread, "start", record):
            for _ in range(40):  # each one holds its thread until all of them run
                self.workers.submit(lambda: together.wait(30))
            together.wait(30)
        self.assertEqual(started_by, {"request threads"})

    def test_the_next_request_uses_a_thread_that_is_ready(self):
        self.workers.start()
        threads, done = set(), threading.Semaphore(0)
        for _ in range(60):
            self.workers.submit(lambda: (threads.add(threading.get_ident()), done.release()))
            self.assertTrue(done.acquire(timeout=30))
        self.assertLessEqual(len(threads), self.workers.KEPT)

    def test_closing_ends_every_thread(self):
        started, start = [], threading.Thread.start
        with patch.object(threading.Thread, "start", lambda thread: (started.append(thread), start(thread))):
            self.workers.start()
            done = threading.Semaphore(0)
            for _ in range(10):
                self.workers.submit(done.release)
            for _ in range(10):
                self.assertTrue(done.acquire(timeout=30))
            self.workers.close()
            started[0].join(30)  # the one that starts the others
        self.assertGreater(len(started), self.workers.READY)
        for thread in started:
            thread.join(30)
            self.assertFalse(thread.is_alive())


@unittest.skipUnless(os.name == "nt", "Windows priority classes")
class Turns(unittest.TestCase):
    def test_the_bridge_goes_a_little_above_normal_and_what_it_starts_does_not(self):
        code = """import ctypes, subprocess, sys
kernel = ctypes.WinDLL("kernel32"); kernel.GetCurrentProcess.restype = ctypes.c_void_p
kernel.GetPriorityClass.argtypes = (ctypes.c_void_p,)
kernel.SetPriorityClass.argtypes = ctypes.c_void_p, ctypes.c_uint32
if len(sys.argv) < 2:
    from studioworkflow.turns import ask_for_turns
    ask_for_turns()
    subprocess.run([sys.executable, "-c", sys.stdin.read(), "child"], check=True)
elif sys.argv[1] == "most":
    kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x8000)
print(hex(kernel.GetPriorityClass(kernel.GetCurrentProcess())))"""
        def run(given, *arguments):
            done = subprocess.run([sys.executable, "-c", code, *arguments], input=code, capture_output=True, text=True,
                                  timeout=60, creationflags=given, cwd=Path(bridge.__file__).parents[1])
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.split()

        normal, below, above = (subprocess.NORMAL_PRIORITY_CLASS, subprocess.BELOW_NORMAL_PRIORITY_CLASS,
                                subprocess.ABOVE_NORMAL_PRIORITY_CLASS)
        # A job object can hold every process inside it to one priority. Nothing here can go above it then. The process
        # asks by itself: the python.exe of a venv starts another one, which is normal even when the first is above it.
        ceiling, = run(normal, "most")
        held = ceiling != hex(above)
        self.assertEqual(run(normal), [ceiling, ceiling] if held else [hex(normal), hex(above)])
        self.assertEqual(run(below), [ceiling, ceiling] if held else [hex(below), hex(below)])


class IndexRows(FilesCase):
    """A script changed or removed in Studio takes its own row out of the word index, found by its path."""
    ALIKE = ("Shop/A.luau", "Shop/A B.luau", "Shop/B/A.luau", "Shop/-- -.luau", "Shop/Ação.luau", "Shop/it's.luau", "+/-.luau")

    def rows(self):
        with self.ws.connect() as connection:
            return sorted(tuple(row) for row in connection.execute("SELECT place,path,source FROM search"))

    def test_only_the_row_of_the_script_leaves(self):
        with self.ws.lock, self.ws.connect() as connection:
            connection.executemany("INSERT INTO search VALUES(?,?,?)",
                                   [(place, path, "text") for place in ("main", "other") for path in self.ALIKE])
        for path in self.ALIKE:
            before = self.rows()
            with self.ws.lock, self.ws.connect() as connection:
                self.ws._unindex(connection, "main", path)
            before.remove(("main", path, "text"))
            self.assertEqual(self.rows(), before, path)

    def test_a_change_and_a_removal_do_not_read_every_script(self):
        def scans(connection):
            """The statements that FTS5 can only answer by reading the whole table."""
            seen = []
            for query in statements:
                if re.match(r"(DELETE|SELECT|UPDATE)\b.*\bsearch\b", query, re.S):
                    plan = " ".join(row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + query))
                    if re.search(r"SCAN search VIRTUAL TABLE INDEX 0:(?!=|M)", plan):
                        seen.append(query)
            return seen

        statements = []
        with self.ws.lock, self.ws.connect() as connection:
            connection.set_trace_callback(statements.append)
            self.ws.apply_changes(connection, "main", [self.record("local changed = 1\n", FIRST)], [SECOND])
            connection.set_trace_callback(None)
            self.assertEqual(scans(connection), [])
            statements[:] = ["DELETE FROM search WHERE place='main' AND path='x'"]
            self.assertEqual(len(scans(connection)), 1)
        self.assertEqual((self.found("changed"), self.found("alpha"), self.found("beta")), ([FIRST], [], []))
        self.assertEqual([row[1] for row in self.rows()], [FIRST, THIRD])


class OtherProcesses(FilesCase):
    def other(self, **options):
        workspace = bridge.Workspace(self.root, **options)
        self.addCleanup(workspace.close)
        return workspace

    def test_a_reader_uses_what_the_bridge_recorded(self):
        self.assertEqual(self.opened("alpha", self.other(read_only=True)), ([FIRST], 0))

    def test_two_processes_that_record_the_same_edit(self):
        other = self.other()
        self.file(FIRST).write_text("local fresh = 1\n", encoding="utf-8")
        self.age(FIRST)
        workers = [threading.Thread(target=self.scan, args=(ws,)) for ws in (self.ws, other)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(20)
        self.assertEqual(self.opened("fresh"), ([FIRST], 0 if not self.stale(FIRST) else 1))
        self.assertEqual(self.found("alpha", other), [])

    def stale(self, path):
        with self.ws.connect() as connection:
            row = connection.execute("""SELECT 1 FROM local_files l JOIN scripts s ON s.place=l.place AND s.path=l.path
                WHERE l.path=? AND l.hash=s.hash""", (path,)).fetchone()
        return row is None

    def test_a_scan_that_dies_before_its_commit_records_nothing(self):
        self.file(FIRST).write_text("local fresh = 1\n", encoding="utf-8")
        self.age(FIRST)
        with patch.object(self.ws, "_record_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.scan()
        later = self.other()
        self.assertEqual((self.found("fresh", later), self.found("alpha", later)), ([FIRST], []))
        fingerprints = later.known_fingerprints()
        self.assertIn(("main", FIRST), later.archive_local_changes(fingerprints))

    def test_a_release_that_does_not_know_the_record_leaves_nothing_false_behind(self):
        source = "local older = 4\n"
        with self.ws.connect() as connection:  # what 1.7.2 writes for a change that comes from the place
            connection.execute("UPDATE scripts SET source=?,hash=? WHERE path=?", (source, bridge.digest(source), FIRST))
            connection.execute("UPDATE file_bases SET source=? WHERE path=?", (source, FIRST))
            connection.execute("DELETE FROM search WHERE path=?", (FIRST,))
            connection.execute("INSERT INTO search VALUES('main',?,?)", (FIRST, source))
        self.assertEqual(self.found("alpha"), [FIRST])  # the file itself still has the old text
        bridge.atomic_write(self.file(FIRST), source)
        later = self.other()
        self.assertEqual((self.found("older", later), self.found("alpha", later)), ([FIRST], []))

    def test_a_word_index_with_missing_rows_is_not_asked(self):
        with self.ws.connect() as connection:
            connection.execute("DELETE FROM search WHERE path=?", (FIRST,))
        self.assertEqual(self.found("alpha"), [FIRST])

    def test_an_index_of_another_release_has_no_record(self):
        with self.ws.connect() as connection:
            connection.execute("DROP TABLE local_files")
            connection.execute("DROP TABLE inventory_summaries")
        reader = self.other(read_only=True)
        self.assertEqual(self.found("alpha", reader), [FIRST])
        self.assertEqual(reader.status("main")["main"]["scripts"], 3)

    def test_status_after_a_restart_reads_no_script(self):
        self.info()
        later = self.other()
        with patch.object(later, "_differing", wraps=later._differing) as read:
            self.assertEqual(later.status("main")["main"]["scripts"], 3)
            read.assert_not_called()
            self.post("/changes", deleted=[THIRD])
            self.assertEqual(later.status("main")["main"]["scripts"], 2)
            read.assert_called_once()

    def test_a_restart_reads_the_inherited_files_little_by_little_and_repairs_a_wrong_record(self):
        info = self.file(FIRST).stat()
        with self.file(FIRST).open("r+", encoding="utf-8", newline="") as stream:
            stream.write("local omega")  # in place, with the same size and the time put back
        os.utime(self.file(FIRST), ns=(info.st_mtime_ns, info.st_mtime_ns))
        later = self.other()
        fingerprints = later.known_fingerprints()
        self.assertEqual({path for _, path in later.inherited} - {FIRST}, {SECOND, THIRD})
        changed = set()
        for _ in range(3):
            later.verify_inherited(1)
            changed |= later.archive_local_changes(fingerprints)
        self.assertEqual(changed, {("main", FIRST)})
        self.assertEqual(self.found("omega", later), [FIRST])


@unittest.skipUnless(os.name == "nt" or sys.platform == "darwin", "Only Windows and macOS name the files that changed")
class Watched(FilesCase):
    def setUp(self):
        super().setUp()
        self.wake = threading.Event()
        self.watch = bridge_live.FolderWatch([self.root / "studio" / place / "Files" for place in ("main", "hub")], self.wake)
        self.watch.LOOK_AGAIN_SECONDS = float("inf")
        self.assertTrue(self.watch.start())
        self.addCleanup(self.end_watch)
        for _ in range(100):
            if self.watch.changed:
                break
            time.sleep(0.02)
        self.ws.local_files.watch = self.watch
        self.scan()
        self.scan()

    def end_watch(self):
        """The handle closes before the folder is removed."""
        self.watch.stopped.set()
        (self.root / "studio/ended").touch()  # any change ends its wait
        for _ in range(150):
            if not self.watch.active:
                return
            time.sleep(0.01)
        self.fail("The watch did not end")

    def test_each_kind_of_change_is_seen_at_once(self):
        settle = self.watch.settle
        self.watch.settle = lambda: settle(30)  # a computer that stops for a second is not a lost change
        listing = bridge_files.listing
        with patch.object(bridge_files, "listing", side_effect=listing) as listed:
            for number in range(200):
                self.file(FIRST).write_text(f"local fresh{number}x = 1\n", encoding="utf-8")
                self.assertEqual(self.found(f"fresh{number}x"), [FIRST], number)
            bridge.atomic_write(self.file(SECOND), "local replaced = 1\n")
            self.assertEqual(self.found("replaced"), [SECOND])
            self.file(THIRD).unlink()
            self.assertEqual(self.found("gamma"), [])
            listed.assert_not_called()
            shutil.move(self.root / "studio/main/Files/ReplicatedStorage", self.root / "outside")
            self.assertEqual(self.found("replaced"), [])
            shutil.move(self.root / "outside", self.root / "studio/main/Files/ReplicatedStorage")
            self.assertEqual(self.found("replaced"), [SECOND])

    def test_an_edit_that_keeps_size_and_time_is_found_and_sent(self):
        info = self.file(FIRST).stat()
        with self.file(FIRST).open("r+", encoding="utf-8", newline="") as stream:
            stream.write("local omega")
        os.utime(self.file(FIRST), ns=(info.st_mtime_ns, info.st_mtime_ns))
        self.assertEqual((self.found("omega"), self.found("alpha")), ([FIRST], [FIRST]))  # "return alpha" is still there
        self.assertEqual(self.scan(), {FIRST})
        self.assertEqual(self.scan(), set())
        self.assertEqual(self.found("omega", bridge.Workspace(self.root, read_only=True)), [FIRST])

    def test_nothing_is_read_while_nothing_changes(self):
        with patch.object(bridge.os, "stat", side_effect=AssertionError), \
                patch.object(self.ws, "work_file", side_effect=AssertionError):
            self.assertEqual(self.scan(), set())
        self.assertIsNotNone(self.ws.quiet_scan)
        with patch.object(self.ws, "_unsettled", side_effect=AssertionError):
            self.ws.auto_sync()  # the full pass
        self.post("/changes", scripts=[self.record("local delta = 4\n", FIRST)])
        self.assertEqual(self.found("delta"), [FIRST])
        self.scan()
        self.assertEqual(bridge.read_text(self.file(FIRST)), "local delta = 4\n")

    def test_an_equal_list_of_files_is_compared_only_once(self):
        files = self.ws.local_files.places
        self.assertEqual(self.scan(), set())
        files["main"] = dict(files["main"])  # what a write that changes no script leaves
        self.assertEqual(self.scan(), set())
        self.assertIs(self.ws.quiet_scan[2]["main"], files["main"])
        self.file(FIRST).write_text("local fresh = 1\n", encoding="utf-8")
        self.assertTrue(self.watch.settle())  # its notice wakes the scan of the bridge
        self.assertEqual(self.scan(), {FIRST})

    def test_an_idle_scan_does_not_read_the_finished_operations(self):
        asked = []
        self.ws.pool_size = 1  # as in the bridge: one connection, used again
        self.addCleanup(self.ws.close)
        with self.ws.connect() as connection:
            connection.set_trace_callback(asked.append)
        self.ws.auto_sync(only=set())
        with self.ws.connect() as connection:
            connection.set_trace_callback(None)
            plans = [row[3] for query in asked if "FROM operations" in query
                     for row in connection.execute("EXPLAIN QUERY PLAN " + query)]
        self.assertTrue([plan for plan in plans if "operations_state" in plan], plans)
        self.assertNotIn("SCAN operations", plans)

    def test_a_blocked_edit_goes_when_studio_takes_its_change_back(self):
        self.post("/changes", scripts=[self.record("local theirs = 1\n", FIRST)])
        self.file(FIRST).write_bytes(b"local mine = 1\n")
        with self.ws.connect() as connection:  # both sides changed since this text
            connection.execute("UPDATE file_bases SET source=? WHERE path=?", (self.sources[FIRST], FIRST))
        self.ws.auto_sync(only={("main", FIRST)})
        self.assertEqual(self.ws.blocked_files(), {("main", FIRST)})
        self.post("/changes", scripts=[self.record(self.sources[FIRST], FIRST)])
        self.ws.auto_sync(now=time.time() + 60, only=self.ws.blocked_files())
        self.assertEqual([job["source"] for job in self.post("/heartbeat")["operations"]], ["local mine = 1\n"])
        self.assertEqual(self.ws.blocked_files(), set())

    def test_a_caller_that_forgets_the_files_has_them_read_again(self):
        self.assertEqual(self.scan(), set())
        self.assertIsNotNone(self.ws.quiet_scan)
        self.fingerprints.clear()
        self.assertEqual(self.scan(), set(self.sources))

    def test_a_full_pass_still_finds_the_edit_nobody_reported(self):
        self.file(FIRST).write_text("local fresh = 1\n", encoding="utf-8")
        self.ws.auto_sync()
        with self.ws.connect() as connection:
            row = connection.execute("SELECT state FROM autosync WHERE path=?", (FIRST,)).fetchone()
        self.assertEqual(row["state"], "waiting")

    def test_a_watch_that_stops_answering_is_not_believed(self):
        with patch.object(self.watch, "settle", return_value=False), patch.object(self.watch, "take", return_value=set()):
            self.file(FIRST).write_text("local fresh = 1\n", encoding="utf-8")
            self.assertEqual(self.found("fresh"), [FIRST])


class Report(unittest.TestCase):
    def test_a_save_about_to_be_sent_goes_before_the_report(self):
        never = float("inf")
        self.assertTrue(bridge.report_due(100, 99.9, {1}, never))
        self.assertTrue(bridge.report_due(100, 99, set(), never))
        self.assertFalse(bridge.report_due(100, 99.5, set(), never))
        self.assertFalse(bridge.report_due(100, 98.5, {1}, 100.3))
        self.assertTrue(bridge.report_due(100, 97, {1}, 100.3))

    def test_everything_is_looked_at_seldom_while_the_watch_names_each_change(self):
        workspace = Mock(**{"blocked_files.return_value": {"stuck"}})
        for watching, seconds in ((False, 30), (True, 120)):
            scope = bridge._ScanScope()
            looks = {now: scope.next(workspace, {"saved"}, now, watching) for now in range(500, 500 + seconds + 1)}
            self.assertEqual([now - 500 for now, look in looks.items() if look is None], [0, seconds])
            self.assertEqual([now - 500 for now, look in looks.items() if look == {"saved", "stuck"}],
                             [30, 60, 90] if watching else [])
            self.assertEqual(looks[501], {"saved"})
            scope.forget()
            self.assertIsNone(scope.next(workspace, set(), 501 + seconds, watching))


class IdleReport(FilesCase):
    launch_ages = staticmethod(studio.launch_ages)  # the fixture replaces it

    def test_the_programs_of_the_pc_are_not_listed_for_each_report(self):
        self.ws.config["places"]["closed"] = {"place_id": 2}
        clock = Mock(return_value=1000.0)
        self.enterContext(patch.object(studio, "time", Mock(monotonic=clock)))
        self.enterContext(patch.object(studio, "launch_ages", self.launch_ages))
        self.enterContext(patch.object(studio, "_launches", (-float("inf"), {})))
        listed = self.enterContext(patch.object(studio, "_launch_ages", return_value={"2": 40}))
        self.assertEqual(self.ws.status()["closed"]["plugin_no_contact_seconds"], 40)
        for clock.return_value in range(1001, 1015):
            self.ws.write_sync_status()
        self.assertEqual(listed.call_count, 1)
        self.ws.status()  # somebody asked
        self.assertEqual(listed.call_count, 2)
        clock.return_value = 1014 + bridge.REPORT_LAUNCH_SECONDS
        self.ws.write_sync_status()
        self.assertEqual(listed.call_count, 3)


class Checkpoint(FilesCase):
    def setUp(self):
        super().setUp()
        self.known = {}
        self.first = self.ws.checkpoint("main", self.known)
        self.copy = Path(self.first["repository"])

    def test_only_the_scripts_that_changed_are_compared(self):
        self.assertEqual((self.first["scripts"], set(self.known)), (3, set(self.sources)))
        with patch.object(bridge.subprocess, "run", side_effect=AssertionError):
            self.assertIsNone(self.ws.checkpoint("main", self.known))
        self.post("/changes", scripts=[self.record("local fresh = 1\n", FIRST)], deleted=[THIRD])
        with patch.object(bridge, "atomic_write", wraps=bridge.atomic_write) as written:
            second = self.ws.checkpoint("main", self.known)
        self.assertEqual([call.args[0].name for call in written.call_args_list], ["First.luau"])
        self.assertNotEqual(second["commit"], self.first["commit"])
        self.assertEqual((second["scripts"], (self.copy / FIRST).read_text(), (self.copy / THIRD).exists()),
                         (2, "local fresh = 1\n", False))

    def test_the_first_one_of_a_bridge_does_not_resolve_the_path_of_each_copy(self):
        with patch.object(Path, "resolve", autospec=True, side_effect=AssertionError):
            again = self.ws.checkpoint("main", {})
        self.assertEqual(again["commit"], self.first["commit"])

    def test_a_folder_of_the_copy_that_leads_outside_is_refused(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = (self.copy / FIRST).parent
        shutil.rmtree(folder)
        link_directory(folder, outside)
        self.addCleanup(lambda: folder.unlink() if folder.is_symlink() else os.rmdir(folder))
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.ws.checkpoint("main", {})
        self.assertEqual(list(outside.iterdir()), [])

    def test_one_that_failed_is_made_again(self):
        self.post("/changes", scripts=[self.record("local fresh = 1\n", FIRST)])
        with patch.object(bridge, "atomic_write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.ws.checkpoint("main", self.known)
        again = self.ws.checkpoint("main", self.known)
        self.assertIsNotNone(again, "The copy that failed was taken for a finished one")
        self.assertNotEqual(again["commit"], self.first["commit"])

    def test_the_maintenance_thread_does_not_wait_for_it(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        checkpoints = bridge._Checkpoints(self.ws)
        with patch.object(self.ws, "checkpoint", side_effect=lambda *_: (entered.set(), release.wait(6))) as made:
            checkpoints.start(["main"])
            self.assertTrue(entered.wait(30))
            checkpoints.start(["main"])  # one at a time
            self.assertEqual(made.call_count, 1)
            release.set()
            checkpoints.thread.join(5)
        self.assertFalse(checkpoints.thread.is_alive())


class PackageOnDisk(unittest.TestCase):
    def test_the_package_is_hashed_again_only_after_it_changed(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "skill").mkdir()
        (root / "skill/page.md").write_text("one", encoding="utf-8")
        hashed = self.enterContext(patch.object(mcp_health.code_fingerprint, "__wrapped__", side_effect=["a", "b", "c"]))
        self.enterContext(patch.object(mcp_health, "PACKAGE_ROOT", root))
        self.enterContext(patch.object(mcp_health, "_hashed", (None, None)))
        self.assertEqual([mcp_health.fingerprint() for _ in range(3)], ["a"] * 3)
        (root / "skill/page.md").write_text("other", encoding="utf-8")
        self.assertEqual([mcp_health.fingerprint() for _ in range(2)], ["b"] * 2)
        (root / "new.py").touch()
        self.assertEqual(mcp_health.fingerprint(), "c")
        self.assertEqual(hashed.call_count, 3)


class Route(fixtures.Routes):
    def test_search_over_http_and_the_client_that_falls_back(self):
        self.open()
        self.assertEqual([item["path"] for item in self.http("/search?query=return&place=main")["results"]], [self.path])
        self.ws.config["port"] = self.server.server_port
        with patch.object(mcp_bridge.bridge_ports, "health_owner", return_value="owner"):
            answer = mcp_bridge.search(self.ws, "return", "main", 5, False)
            self.assertEqual([item["path"] for item in answer["results"]], [self.path])
            self.assertIsNone(mcp_bridge.search(self.ws, "return", "nowhere", 5, False))
        with patch.object(mcp_bridge.bridge_ports, "health_owner", return_value=None):
            self.assertIsNone(mcp_bridge.search(self.ws, "return", "main", 5, False))


class WrongRequests(FilesCase):
    """An agent reads these answers, so each one names what was wrong and what to do."""

    def call(self, name, **arguments):
        game = mcp.Game(self.root)
        self.addCleanup(game.close)
        reply = mcp.handle(game, {"method": "tools/call", "params": {"name": name, "arguments": arguments}})
        return bool(reply.get("isError")), reply["content"][0]["text"]

    def test_a_search_without_a_word(self):
        for arguments in ({}, {"query": ""}, {"query": "::("}, {"query": None}):
            with self.subTest(arguments=arguments):
                failed, text = self.call("search", **arguments)
                self.assertTrue(failed)
                self.assertIn("at least one word", text)
        self.assertIn(FIRST, self.call("search", query="alpha", limit="2")[1])

    def test_a_number_that_is_not_one(self):
        failed, text = self.call("search", query="alpha", limit="many")
        self.assertTrue(failed)
        self.assertIn('limit must be a number, not "many"', text)

    def test_a_script_that_is_not_there(self):
        for name, arguments in (("read_script", {"path": "Nowhere.luau"}), ("read", {"paths": [FIRST, "Nowhere.luau"]})):
            with self.subTest(name=name):
                failed, text = self.call(name, place="main", **arguments)
                self.assertTrue(failed)
                self.assertIn("Nowhere.luau in main", text)
                self.assertIn("search finds the path", text)
                self.assertNotIn(str(self.root), text)

    def test_many_changed_files_come_in_pages_and_a_shared_note_comes_once(self):
        paths = [f"ReplicatedStorage/Many{number:03}.luau" for number in range(230)]
        self.post("/changes", scripts=[self.record("return 0\n", path) for path in paths[:120]])
        self.post("/changes", scripts=[self.record("return 0\n", path) for path in paths[120:]])
        self.scan()
        few = json.loads(self.call("changes", place="main")[1])
        self.assertEqual(few["changes"], [])
        for path in paths[:3]:
            self.file(path).write_text("return 1\n", encoding="utf-8")
        few = json.loads(self.call("changes", place="main")[1])
        self.assertEqual([len(few["changes"]), "total" in few], [3, False])
        self.assertIn("local_hash", few["changes"][0])
        for path in paths:
            self.file(path).write_text("return 1\n", encoding="utf-8")
        self.file(paths[-1]).write_bytes(b"return 0\r\n")
        first = json.loads(self.call("changes", place="main")[1])
        rest = json.loads(self.call("changes", place="main", offset=first["next_offset"])[1])
        self.assertEqual((first["total"], first["by_state"]), (230, {"modified": 230}))
        self.assertEqual([row["path"] for row in first["changes"] + rest["changes"]], paths)
        self.assertNotIn("next_offset", rest)
        self.assertEqual([row["path"] for row in rest["changes"] if row.get("line_endings_only")], paths[-1:])
        with self.ws.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=1")
        failed, text = self.call("wait_synced", place="main", paths=paths[:120], timeout=1)
        answer = json.loads(text)
        self.assertFalse(failed or answer["all_synced"])
        self.assertEqual({item["state"] for item in answer["files"]}, {"offline"})
        self.assertEqual(text.count("NOT in the place"), 1)
        self.assertLess(len(text), 20_000)

    def test_a_script_that_the_place_does_not_have_yet(self):
        self.file("ReplicatedStorage/New.luau").write_text("return 1\n", encoding="utf-8")
        failed, text = self.call("read_script", place="main", path="ReplicatedStorage/New.luau")
        self.assertTrue(failed)
        self.assertIn("studio/main/Files/ReplicatedStorage/New.luau, so read it there", text)


class NamedPlace(unittest.TestCase):
    """A full path says which place it is in, and the same script exists in both places."""
    SAME = "ServerStorage/Same.luau"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace(self.root)
        self.game = mcp.Game(self.root)
        self.asked = []
        self.game.cli = lambda *arguments: self.asked.append(arguments) or {}

    def workspace(self, root):
        (root / "studio-workflow.json").write_text(json.dumps(
            {"version": 1, "installation_id": "0" * 16, "port": 47999,
             "places": {"lobby": {"place_id": 1}, "arena": {"place_id": 2}}}), encoding="utf-8")
        bridge.Workspace(root).close()
        for place in ("lobby", "arena"):
            for path in (self.SAME, "ServerStorage/Files/Config.luau"):
                file = root / "studio" / place / "Files" / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(f"return '{place}'\n", encoding="utf-8")

    def tools(self, path, **arguments):
        """Every tool that takes a script file, with the place and path it asked the bridge for."""
        waited = []
        with patch.object(mcp, "wait_synced", side_effect=lambda game, a, place, paths: waited.append((place, paths)) or ([], 0, None)):
            for tool, extra in ((mcp.tool_read_script, {"path": path}), (mcp.tool_apply, {"path": path}),
                                (mcp.tool_hold, {"path": path, "action": "checkout"}), (mcp.tool_history, {"path": path}),
                                (mcp.tool_check_syntax, {"paths": [path]}), (mcp.tool_wait_synced, {"paths": [path]}),
                                (mcp.tool_read_script, {"paths": [path]})):
                self.asked.clear()
                waited.clear()
                try:
                    tool(self.game, {**arguments, **extra})
                except (mcp.ToolError, ValueError) as error:
                    # The batch reads by itself, and no place was ever observed here.
                    unread = re.search(r"inventory: (\S+) in (\w+)\.", str(error))
                    yield tool.__name__, (unread[2], unread[1]) if unread else str(error)
                    continue
                if waited:
                    [(place, [found])] = waited
                else:
                    named = dict(zip(self.asked[0][1::2], self.asked[0][2::2]))
                    place, found = named["--place"], named["--path"]
                yield tool.__name__, (place, found)

    def test_the_place_comes_from_the_path(self):
        for path in (f"studio/arena/Files/{self.SAME}", f"arena/Files/{self.SAME}", f"studio\\arena\\Files\\{self.SAME}",
                     str(self.root / "studio/arena/Files" / self.SAME)):
            for arguments in ({}, {"place": "arena"}):
                for tool, asked in self.tools(path, **arguments):
                    self.assertEqual(asked, ("arena", self.SAME), (tool, path, arguments))

    def test_a_path_of_another_place_is_refused_and_runs_nothing(self):
        for tool, answer in self.tools(f"studio/arena/Files/{self.SAME}", place="lobby"):
            self.assertIn("is in place arena, not lobby. Nothing was run", answer, tool)
            self.assertEqual(self.asked, [], tool)
        with self.assertRaisesRegex(ValueError, "several places .lobby, arena."):
            mcp.tool_wait_synced(self.game, {"paths": [f"studio/{place}/Files/{self.SAME}" for place in ("lobby", "arena")]})
        for path in (f"studio/gone/Files/{self.SAME}", self.SAME):
            for tool, answer in self.tools(path):
                self.assertRegex(answer, "Unknown place 'gone'|Choose a place: lobby, arena", tool)

    def test_a_path_of_another_workspace_is_refused(self):
        other = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace(other)
        for tool, answer in self.tools(str(other / "studio/arena/Files" / self.SAME)):
            self.assertIn("is in another workspace", answer, tool)

    def test_a_folder_named_files_is_part_of_the_path(self):
        inner = "ServerStorage/Files/Config.luau"
        for path in (inner, f"studio/lobby/Files/{inner}"):
            for tool, asked in self.tools(path, place="lobby"):
                self.assertEqual(asked, ("lobby", inner), tool)


def load_tests(loader, tests, pattern):
    """The classes written here, without the cases of the base classes that come with the import."""
    own = [kind for kind in globals().values()
           if isinstance(kind, type) and issubclass(kind, unittest.TestCase) and kind.__module__ == __name__]
    return unittest.TestSuite(kind(name) for kind in own for name in loader.getTestCaseNames(kind)
                              if name in vars(kind))


if __name__ == "__main__":
    unittest.main()
