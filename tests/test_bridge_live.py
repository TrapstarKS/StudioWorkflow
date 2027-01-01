"""The long poll, /wait and the save watch. Loopback server and synthetic clocks; no Studio."""

import json
import socket
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import test_sw160_bridge as fixtures
from studioworkflow import bridge, bridge_files, bridge_live
from studioworkflow.bridge import digest


class LiveCase(fixtures.PluginCase):
    def setUp(self):
        super().setUp()
        self.ws.config.update(auto_sync=True, sync_debounce_seconds=1.5)

    def open(self, *scripts, **options):
        return self.snapshot(*(scripts or (self.record(),)), capabilities=["poll"], **options)

    def request(self, generation=0, **fields):
        return dict(place_id=1, session=self.session, epoch=2, mode="Edit", protocol_version=3,
                    request_id=str(next(self.requests)), generation=generation, wait_seconds=0) | fields

    def background(self, function, *arguments):
        """Starts it and returns a function that waits for (answer, seconds)."""
        result = {}

        def run():
            started = time.monotonic()
            try:
                result["answer"] = function(*arguments)
            except Exception as error:
                result["error"] = error
            result["seconds"] = time.monotonic() - started

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def join():
            thread.join(30)
            self.assertFalse(thread.is_alive())
            if "error" in result:
                raise result["error"]
            return result["answer"], result["seconds"]
        return join

    def confirm(self, job):
        self.post("/changes", scripts=[self.record(job["source"])])
        self.post("/operation/result", id=job["id"], outcome="applied")


class Capabilities(LiveCase):
    def test_clone_only_with_instance_transport_and_an_explicit_offer(self):
        self.ws.instance_routes = True
        offered = ["instances", "instance_clone"]
        self.assertNotIn("capabilities", self.snapshot(self.record(), capabilities=["instance_clone"]))
        self.snapshot(self.record(), capabilities=["instances"])
        self.assertEqual(self.info()["capabilities"], ["instances"])
        start = dict(count=0, snapshot_id="clone", capabilities=offered, request_id="offer")
        self.assertEqual(self.post("/snapshot/start", **start)["capabilities"], offered)
        self.ws.instance_routes = False
        self.assertFalse(self.post("/snapshot/start", **start).get("capabilities"))
        self.assertFalse(self.post("/snapshot/start", **{**start, "request_id": "new"}).get("capabilities"))

    def test_only_what_both_sides_know_is_granted_and_kept(self):
        identifier = "snapshot-1"
        start = self.post("/snapshot/start", count=0, snapshot_id=identifier, capabilities=["poll", "telepathy"])
        self.assertEqual(start["capabilities"], ["poll"])
        again = self.post("/snapshot/start", count=0, snapshot_id=identifier, capabilities=["poll"])
        self.assertEqual(again["capabilities"], ["poll"])
        self.assertEqual(self.info()["capabilities"], ["poll"])

    def test_an_old_plugin_gets_the_old_answers(self):
        self.assertNotIn("capabilities", self.snapshot(self.record()))
        self.assertNotIn("capabilities", self.info())
        with self.assertRaisesRegex(ValueError, "not negotiated"):
            self.ws.poll(self.request())
        self.local("return 2\n")
        self.ws.queue_apply("main", self.path)
        self.assertEqual(len(self.post("/heartbeat")["operations"]), 1)

    def test_a_new_snapshot_without_the_list_ends_the_agreement(self):
        self.open()
        self.snapshot(self.record())
        self.assertNotIn("capabilities", self.info())

    def test_the_team_create_observer_does_not_negotiate(self):
        self.session = "tc2a1234-s1"
        self.assertNotIn("capabilities", self.open())

    def test_a_list_of_another_type_is_ignored(self):
        self.assertNotIn("capabilities", self.snapshot(self.record(), capabilities="poll"))


class Poll(LiveCase):
    def current(self):
        return self.ws.poll(self.request())["generation"]

    @patch.object(bridge_live, "POLL_SECONDS", 60)
    def test_a_queued_edit_answers_an_open_poll(self):
        self.open()
        waiting = self.background(self.ws.poll, self.request(self.current(), wait_seconds=60))
        time.sleep(0.1)
        self.local("return 2\n")
        self.ws.queue_apply("main", self.path)
        answer, seconds = waiting()
        self.assertTrue(answer["work"])
        self.assertLess(seconds, 20)  # not the end of its wait
        # The poll announces; only the heartbeat hands the operation out.
        with self.ws.connect() as connection:
            self.assertEqual(connection.execute("SELECT state FROM operations").fetchone()[0], "queued")
        self.assertEqual(len(self.post("/heartbeat")["operations"]), 1)
        self.assertFalse(self.ws.poll(self.request(answer["generation"]))["work"])

    def test_the_first_poll_after_a_restart_finds_the_edit_queued_meanwhile(self):
        self.open()
        self.ws.first_generation = 1
        generation = self.current()
        self.local("return 2\n")
        with patch.object(bridge_live.secrets, "randbelow", return_value=7):
            restarted = bridge.Workspace(self.root)
        restarted.queue_apply("main", self.path)
        self.assertTrue(restarted.poll(self.request(generation))["work"])
        self.assertTrue(restarted.poll(self.request(generation + 1))["work"])

    def test_the_first_poll_after_a_restart_does_not_trust_an_equal_number(self):
        self.open()
        generation = self.current()
        self.local("return 2\n")
        with patch.object(bridge_live.secrets, "randbelow", return_value=generation - 2):
            restarted = bridge.Workspace(self.root)
        restarted.queue_apply("main", self.path)
        answer = restarted.poll(self.request(generation))
        self.assertEqual((answer["work"], answer["generation"]), (True, generation), "the numbers meet by chance")
        self.assertFalse(restarted.poll(self.request(generation))["work"])
        self.assertIsNone(restarted.poll_probe(self.request(generation)))

    def test_the_first_poll_of_each_session_is_answered_at_once(self):
        self.open()
        generation = self.current()
        self.assertIsNone(self.ws.poll_probe(self.request(generation)))
        self.post("/disconnect")
        self.session = "plugin-again"
        self.open()
        with self.ws.connect() as connection:
            generation = self.ws.work_generation(connection, "main")
        self.assertTrue(self.ws.poll_probe(self.request(generation))["work"])
        self.assertIsNone(self.ws.poll_probe(self.request(generation)))

    @patch.object(bridge_live, "POLL_SECONDS", 60)
    def test_a_commit_from_another_process_is_noticed(self):
        self.open()
        waiting = self.background(self.ws.poll, self.request(self.current(), wait_seconds=60))
        time.sleep(0.1)
        self.local("return 2\n")
        bridge.Workspace(self.root).queue_apply("main", self.path)
        answer, seconds = waiting()
        self.assertTrue(answer["work"])
        self.assertLess(seconds, 20)  # not the end of its wait

    def test_pause_export_and_invalidation_are_work_and_a_heartbeat_is_not(self):
        self.open()
        generation = self.current()

        def raised():
            nonlocal generation
            answer = self.ws.poll(self.request(generation))
            generation = answer["generation"]
            return answer["work"]

        self.post("/heartbeat")
        self.assertFalse(raised())
        self.ws.set_outbound_paused(True, "test", "main")
        self.assertTrue(raised())
        self.ws.set_outbound_paused(False, "", "main")
        self.assertTrue(raised())
        with self.ws.connect() as connection:
            connection.execute("INSERT INTO package_exports(id,place,package_id,state,created,source) "
                               "VALUES('e','main','1','requested',?,'place')", (time.time(),))
        self.assertTrue(raised())
        with self.ws.connect() as connection:
            self.ws.invalidate_inventory(connection, "main", "test")
        self.assertTrue(raised())
        self.assertFalse(raised())

    def test_two_places_do_not_wake_each_other(self):
        self.open()
        with self.ws.connect() as connection:
            before = self.ws.work_generation(connection, "hub")
        self.local("return 2\n")
        self.ws.queue_apply("main", self.path)
        with self.ws.connect() as connection:
            self.assertEqual(self.ws.work_generation(connection, "hub"), before)

    def test_another_session_epoch_or_an_expired_one_is_stale(self):
        self.open()
        for changes in ({"session": "plugin-b"}, {"epoch": 3}):
            with self.subTest(changes):
                self.assertIs(self.ws.poll(self.request(**changes))["stale"], True)
        with self.ws.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=heartbeat-60")
        self.assertIs(self.ws.poll(self.request())["stale"], True)

    def test_it_writes_nothing_and_renews_nothing(self):
        self.open()
        with self.ws.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=heartbeat-5")
            before = [tuple(connection.execute(f"SELECT * FROM {table}").fetchall()[0])
                      for table in ("sessions", "request_results")]
        self.ws.poll(self.request())
        with self.ws.connect() as connection:
            after = [tuple(connection.execute(f"SELECT * FROM {table}").fetchall()[0])
                     for table in ("sessions", "request_results")]
        self.assertEqual(before, after)

    def test_a_dropped_poll_only_makes_recovery_look_sooner(self):
        self.open()
        generation = self.current()
        self.ws.recovery_events.clear()
        self.assertIsNone(self.ws.poll(self.request(generation, wait_seconds=6), lambda: True))
        self.assertEqual(self.ws.recovery_events, {"main"})
        self.assertEqual(self.info()["state"], "ready")
        self.ws.recovery_events.clear()
        self.ws.poll_closed("main", "plugin-b", 2)
        self.assertFalse(self.ws.recovery_events)

    def test_invalid_requests(self):
        self.open()
        for changes in ({"wait_seconds": 7}, {"wait_seconds": float("nan")}, {"generation": "1"}, {"mode": "Play"},
                        {"protocol_version": 2}, {"epoch": -1}, {"place_id": 99}):
            with self.subTest(changes), self.assertRaises(ValueError):
                self.ws.poll(self.request(**changes))

    def test_the_probe_says_nothing_when_there_is_nothing(self):
        self.open()
        generation = self.current()
        self.assertIsNone(self.ws.poll_probe(self.request(generation)))
        self.assertTrue(self.ws.poll_probe(self.request(generation + 1))["work"])


class Wait(LiveCase):
    def ask(self, *paths, **fields):
        body = {"place": "main", "timeout_seconds": 0} | fields
        if paths:
            body["paths"] = list(paths)
        return self.ws.wait(body)

    def state(self, **fields):
        item, = self.ask(self.path, **fields)["files"]
        return item["state"]

    def test_flush_skips_the_debounce_and_the_answer_waits_for_the_place(self):
        self.open()
        self.local("return 2\n")
        waiting = self.background(lambda: self.ask(self.path, timeout_seconds=10))
        deadline = time.monotonic() + 3
        while not (jobs := self.post("/heartbeat")["operations"]) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual([job["source"] for job in jobs], ["return 2\n"])
        self.confirm(jobs[0])
        answer, seconds = waiting()
        self.assertLess(seconds, 4)
        self.assertEqual((answer["done"], answer["timed_out"], answer["state"]), (True, False, "ready"))
        self.assertEqual(answer["files"], [{
            "path": self.path, "state": "synced", "detail": "", "operation_id": None,
            "local_sha256": digest("return 2\n"), "studio_sha256": digest("return 2\n"), "confirmed": True}])
        self.assertEqual(answer["counts"], {"synced": 1, "waiting": 0, "blocked": 0})
        with self.ws.connect() as connection:
            current = connection.execute("SELECT inventory_id FROM sessions WHERE place='main'").fetchone()[0]
        self.assertEqual(answer["inventory_id"], current)

    def test_a_write_still_on_its_way_is_left_even_when_its_file_went_back(self):
        other = "ReplicatedStorage/Other.luau"
        self.open(self.record(), self.record("return 5\n", other))
        self.ws.archive_local_changes({})
        self.assertEqual(self.ask(self.path, others=True)["others"], {"count": 0, "files": []})
        for state, count in (("queued", 1), ("delivered", 1), ("uncertain", 1), ("applied", 1), ("applied", 0)):
            with self.subTest(state=state, count=count), self.ws.connect() as connection:
                connection.execute("DELETE FROM operations")
                session = connection.execute("SELECT session FROM sessions WHERE place='main'").fetchone()[0]
                connection.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created,observed)
                    VALUES('one','main',?,?,'x','return 5\n','half',?,?,?)""", (session, other, state, time.time(), not count))
                connection.commit()
                said = self.ws._other_files("main", {self.path})
                left = "uncertain" if state == "uncertain" else "pending"  # that one is never sent again by itself
                self.assertEqual(said, {"count": count, "files": [{"path": other, "state": left}] * count})
                self.assertEqual(self.ws._other_files("main", {other}) == {"unknown": "changed"}, bool(count))
                checked = self.ws.verify("main")
                self.assertEqual((checked["in_sync"], checked["differing_count"], checked.get("pending_writes", [])),
                                 (not count, 0, [{"path": other, "state": state}] * count))

    def test_a_write_that_arrives_while_the_others_are_compared_is_left(self):
        other = "ReplicatedStorage/Other.luau"
        self.open(self.record(), self.record("return 5\n", other))
        self.ws.archive_local_changes({})
        bridge.atomic_write(self.ws.work_file("main", other), "return 6\n")
        operation = self.ws.queue_apply("main", other)["id"]
        self.post("/heartbeat")
        bridge.atomic_write(self.ws.work_file("main", other), "return 5\n")
        compare = self.ws.differing_files

        def arrives(*arguments, **options):
            answer = compare(*arguments, **options)
            self.post("/operation/result", id=operation, outcome="applied")
            self.post("/changes", scripts=[self.record("return 6\n", other)])
            return answer

        with patch.object(self.ws, "differing_files", side_effect=arrives):
            self.assertEqual(self.ws._other_files("main", {self.path})["count"], 1)

    def test_equal_text_that_still_needs_a_decision_is_left(self):
        other = "ReplicatedStorage/Other.luau"
        self.open(self.record(), self.record("return 5\n", other))
        self.ws.archive_local_changes({})
        self.ws.checkout("main", other)
        replaced = self.record("return 5\n", other)
        replaced["metadata"] = {"instance_id": "another"}
        self.post("/changes", scripts=[replaced])
        for state in ("waiting", "blocked"):  # before and after a scan noted it
            with self.subTest(state=state):
                self.assertEqual(self.ws._other_files("main", {self.path}),
                                 {"count": 1, "files": [{"path": other, "state": state}]})
                self.assertIs(self.ask(other, flush=False)["files"][0]["confirmed"], False)
                self.ws.auto_sync()
        self.assertEqual(self.ws.status("main", compact=True)["main"]["sync_issue_count"], 1)
        with patch.object(bridge_live, "OTHERS_SECONDS", 0):
            self.assertEqual(self.ws._other_files("main", {self.path}), {"unknown": "reading"})
        self.ws.rebase("main", other, keep="studio")
        self.ws.auto_sync()
        self.assertEqual(self.ws._other_files("main", {self.path}), {"count": 0, "files": []})
        with self.ws.connect() as connection:  # an edit stored while closed that met another one
            connection.execute("INSERT INTO deferred_edits VALUES('main',?,'a','b',0,'conflict','Rebase it',NULL)", (other,))
        self.assertEqual(self.ws._other_files("main", {self.path}), {"count": 1, "files": [{"path": other, "state": "blocked"}]})

    def test_a_write_of_a_script_that_is_gone_leaves_nothing(self):
        other = "ReplicatedStorage/Other.luau"
        self.open(self.record(), self.record("return 5\n", other))
        self.ws.archive_local_changes({})
        bridge.atomic_write(self.ws.work_file("main", other), "return 6\n")
        self.ws.queue_apply("main", other)
        self.post("/heartbeat")
        self.post("/disconnect")
        self.session = "plugin-b"
        self.open()  # a teammate removed the script, and the answer about the write never came
        self.assertEqual(self.ws._other_files("main", {self.path})["count"], 1, "the file is still here")
        self.ws.work_file("main", other).unlink()
        self.assertEqual(self.ws.rebase("main", other)["action"], "forgotten")
        self.assertEqual(self.ws.writes_going(self.enterContext(self.ws.connect()), "main"), {other: "uncertain"})
        self.assertEqual(self.ws._other_files("main", {self.path}), {"count": 0, "files": []})
        self.assertIs(self.ws.verify("main")["in_sync"], True)

    def test_a_conflict_settled_in_the_file_leaves_nothing_behind(self):
        other = "ReplicatedStorage/Other.luau"
        self.open(self.record(), self.record("return 5\n", other))
        self.ws.archive_local_changes({})
        self.ws.config["sync_debounce_seconds"] = 0
        for held in (False, True):
            with self.subTest(held=held):
                if held:
                    self.ws.checkout("main", other)
                theirs = f"return 'theirs {held}'\n"
                bridge.atomic_write(self.ws.work_file("main", other), "return 'mine'\n")
                self.post("/changes", scripts=[self.record(theirs, other)])
                self.ws.auto_sync()
                self.assertEqual(self.ws._other_files("main", {self.path})["count"], 1)
                bridge.atomic_write(self.ws.work_file("main", other), theirs)
                self.assertEqual(self.ws._other_files("main", {self.path}), {"count": 0, "files": []}, "before any scan")
                self.ws.auto_sync()
                self.assertEqual(self.ws._other_files("main", {self.path}), {"count": 0, "files": []})
                self.assertEqual((self.ws.changes("main")["changes"], self.info()["sync_issues"]), ([], []))
                bridge.atomic_write(self.ws.work_file("main", other), "return 'theirs and mine'\n")
                self.ws.auto_sync()
                self.ws.auto_sync()
                jobs = self.post("/heartbeat")["operations"]
                self.assertEqual([job["source"] for job in jobs], [] if held else ["return 'theirs and mine'\n"])
                for job in jobs:
                    self.post("/changes", scripts=[self.record(job["source"], other)])
                    self.post("/operation/result", id=job["id"], outcome="applied")

    def test_a_wait_that_ends_well_says_what_else_is_left(self):
        other, new, gone = (f"ReplicatedStorage/{name}.luau" for name in ("Other", "New", "Gone"))
        self.open(self.record(), self.record("return 5\n", other), self.record("return 6\n", gone))
        self.assertNotIn("others", self.ask(self.path), "only for a caller that asks")
        self.assertEqual(self.ask(self.path, others=True)["others"], {"unknown": "starting"}, "no file was looked at yet")
        self.ws.archive_local_changes({})
        with patch.object(bridge_live, "OTHERS_SECONDS", 0):
            self.assertEqual(self.ask(self.path, others=True)["others"], {"unknown": "reading"}, "files have to be opened")
        self.assertEqual(self.ask(self.path, others=True)["others"], {"count": 0, "files": []})
        bridge.atomic_write(self.ws.work_file("main", other), "return 7\n")
        bridge.atomic_write(self.ws.work_file("main", new), "return 8\n")
        with self.ws.connect() as connection:
            connection.execute("DELETE FROM file_bases WHERE path=?", (gone,))
        self.ws.work_file("main", gone).unlink()
        self.assertEqual(self.ask(self.path, others=True, flush=False)["others"], {"count": 3, "files": [
            {"path": other, "state": "modified"}, {"path": new, "state": "local_only"},
            {"path": gone, "state": "missing_local"}]})
        with patch.object(bridge_live, "OTHERS_SHOWN", 1):
            others = self.ask(self.path, others=True, flush=False)["others"]
        self.assertEqual((others["count"], len(others["files"])), (3, 1))
        self.assertNotIn("others", self.ask(self.path, new, others=True, flush=False), "one of them did not arrive")
        self.ws.work_file("main", other).write_bytes(b"return '\xff'\n")
        answer = self.ask(self.path, others=True, flush=False)
        self.assertEqual((answer["done"], answer["others"]), (True, {"unknown": "unreadable"}), "nobody can read the other file")

    def test_a_clock_that_went_back_leaves_no_silent_observer_connected(self):
        self.open()
        self.ws.archive_local_changes({})
        with self.ws.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=heartbeat+3600")
        checked = self.ws.verify("main")
        self.assertEqual((checked["state"], checked["in_sync"], checked["inventory"]["state"]), ("offline", False, "stale"))
        self.assertEqual((self.state(), self.info()["heartbeat_age_seconds"]), ("waiting_for_editor", None))
        self.assertEqual(self.ws._other_files("main", {"ReplicatedStorage/Other.luau"}), {"unknown": "not_observed"})
        self.post("/heartbeat")  # an observer that lives needs no new session
        self.assertIs(self.ws.verify("main")["in_sync"], True)

    def test_a_list_of_scripts_that_is_still_arriving_is_never_called_complete(self):
        """An editor sends one round of changes in several requests, the deletions first. Between two of them the files
        that are here can all equal a shorter list."""
        gone, new = "ReplicatedStorage/Gone.luau", "ReplicatedStorage/New.luau"
        self.open(self.record(), self.record("return 5\n", gone))
        self.ws.archive_local_changes({})
        whole = self.ws.verify("main")
        self.assertEqual((whole["in_sync"], whole["inventory"]["state"], whole["matching"]), (True, "current", 2))
        self.post("/changes", deleted=[gone])
        half = self.ws.verify("main")
        self.assertEqual((half["in_sync"], half["matching"], half["scripts"], half["differing_count"]), (False, 1, 1, 0))
        inventory = half["inventory"]
        self.assertEqual((inventory["state"], inventory["updating"]["scripts"], inventory["updating"]["before"]), ("updating", 1, 2))
        self.assertNotEqual(inventory["revision"], whole["inventory"]["revision"])
        self.assertIn("still arriving", half["note"])
        self.assertEqual(self.ws.changes("main")["inventory"]["state"], "updating")
        for status in (self.info(), self.ws.status("main", compact=True)["main"]):
            self.assertEqual((status["state"], status["updating"]["scripts"], status["updating"]["revision"]),
                             ("ready", 1, inventory["revision"]))
        bridge.atomic_write(self.ws.work_file("main", new), "return 7\n")
        answer = self.ask(self.path, others=True, flush=False)
        self.assertEqual((answer["done"], answer["others"]), (True, {"unknown": "updating"}))
        self.assertEqual(self.ask(new, flush=False)["files"][0]["state"], "waiting", "the editor may be about to send it")
        for _ in range(2):  # no request but a heartbeat ends the round
            self.post("/changes", scripts=[self.record("return 7\n", new)])
            updating = self.ws.verify("main")["inventory"]["updating"]
            self.assertEqual((updating["scripts"], updating["before"]), (2, 2))
        self.post("/heartbeat")
        done = self.ws.verify("main")
        self.assertEqual((done["in_sync"], done["inventory"]["state"], done["scripts"]), (True, "current", 2))
        self.assertLess(done["inventory"]["list_changed_seconds_ago"], 60)
        self.ws.archive_local_changes({})
        self.assertEqual(self.ask(self.path, others=True)["others"], {"count": 0, "files": []})

    def test_an_edit_of_a_known_script_leaves_the_list_complete(self):
        self.open()
        self.post("/changes", scripts=[self.record("return 2\n")])
        inventory = self.ws.verify("main")["inventory"]
        self.assertEqual((inventory["state"], "list_changed_seconds_ago" in inventory), ("current", True), "the first list just came")
        self.assertNotIn("updating", self.info())

    def test_an_inventory_on_its_way_counts_what_came_and_since_when(self):
        self.open()
        self.post("/snapshot/start", count=3, snapshot_id="next")
        self.post("/snapshot/batch", snapshot_id="next", scripts=[self.record()])
        inventory = self.ws.changes("main")["inventory"]
        self.assertEqual((inventory["state"], self.info()["state"]), ("stale", "refreshing"))
        self.assertEqual({key: inventory["updating"][key] for key in ("scripts", "of", "before")}, {"scripts": 1, "of": 3, "before": 1})
        self.assertGreaterEqual(inventory["updating"]["seconds"], 0)

    def test_the_answer_of_the_rust_bridge_tells_about_the_others_too(self):
        self.open()
        self.ws.archive_local_changes({})
        body = {"place": "main", "paths": [self.path], "others": True, "flush": False}
        self.assertEqual(self.ws.wait_probe(body)["others"], {"count": 0, "files": []})

    def test_files_of_an_earlier_process_are_read_once_for_the_others(self):
        other = "ReplicatedStorage/Other.luau"
        self.open(self.record(), self.record("return 5\n", other))
        self.enterContext(patch.object(bridge_files, "RACY_NS", -10 ** 9))  # the clock of Windows is coarser than its file times
        # Without its folder watch Windows opens every file again.
        self.enterContext(patch.object(type(self.ws.local_files), "watching", True))
        self.ws.archive_local_changes({})
        self.ws.inherited.extend([("main", self.path), ("main", other)])
        self.assertEqual(self.ws._other_files("main", {self.path}), {"count": 0, "files": []})
        with patch.object(bridge_live, "OTHERS_SECONDS", 0):
            self.assertEqual(self.ws._other_files("main", {self.path}), {"count": 0, "files": []}, "nothing is left to open")

    def test_line_endings_alone_are_in_place_and_are_not_sent(self):
        self.open(self.record("return 1\n-- end\n"))
        self.ws.config["sync_debounce_seconds"] = 0
        file = self.ws.work_file("main", self.path)
        file.write_bytes(b"return 1\r\n-- end\r\n")
        row = self.ask(self.path)["files"][0]
        self.assertEqual((row["state"], row["confirmed"], row["line_endings_only"]), ("synced", True, True))
        self.assertEqual((self.ws.auto_sync(), self.post("/heartbeat")["operations"]), (None, []))
        self.assertEqual((self.ws.changes("main")["changes"], self.ws.changes("main")["line_endings_only"]), ([], 1))
        self.post("/changes", scripts=[self.record("return 1\n-- end\n")])
        self.assertEqual(file.read_bytes(), b"return 1\r\n-- end\r\n", "the editor of this file keeps its line endings")
        file.write_bytes(b"return 2\r\n-- end\r\n")
        self.assertEqual(self.ask(self.path)["files"][0]["state"], "pending", "an edit is still an edit")

    def test_a_wait_says_the_class_and_where_its_time_went(self):
        record = self.record()
        record["metadata"]["class"] = "ModuleScript"
        self.open(record)
        answer = self.ask(self.path, details=True)
        self.assertEqual(answer["files"][0]["class"], "ModuleScript")
        self.assertEqual(answer["inventory"]["revision"], self.ws.changes("main")["inventory"]["revision"])
        self.assertNotIn("class", self.ask(self.path)["files"][0], "only on request")
        self.local("return 2\n")
        self.post("/heartbeat")
        self.ws.queue_apply("main", self.path)
        spent = self.ask(self.path, timeout_seconds=0.2, flush=False)["spent_ms"]
        self.assertGreaterEqual(spent["queue"], 100, "nobody took it")
        self.post("/heartbeat")
        spent = self.ask(self.path, timeout_seconds=0.2, flush=False)["spent_ms"]
        self.assertGreaterEqual(spent["delivery"], 100, "the editor has it")

    def test_line_endings_of_another_file_count_only_when_verify_counts_them(self):
        other = "ReplicatedStorage/Other.luau"
        self.open(self.record(), self.record("return 5\n", other))
        bridge.atomic_write(self.ws.work_file("main", other), "return 5\r\n")
        self.ws.archive_local_changes({})
        for state, count in ((None, 0), ("package", 1)):
            with self.subTest(state=state), self.ws.connect() as connection:
                if state:
                    connection.execute("INSERT OR REPLACE INTO autosync VALUES('main',?,'x',0,?,'',NULL)", (other, state))
                    connection.commit()
                self.assertEqual(self.ask(self.path, others=True, flush=False)["others"]["count"], count)
                self.assertIs(self.ws.verify("main")["in_sync"], not count)

    def test_an_echo_between_reads_does_not_confirm_an_undo(self):
        self.open()
        self.local("return 2\n")
        self.ws.queue_apply("main", self.path)
        job, = self.post("/heartbeat")["operations"]
        self.local(job["baseline"])
        original = self.ws._file_sync
        echoed = []

        def interleave(connection, *args):
            # Pending writes have been read. The script hash must still come from that same snapshot.
            self.confirm(job)
            echoed.append(job["id"])
            return original(connection, *args)

        with patch.object(self.ws, "_file_sync", interleave):
            item, = self.ask(self.path, flush=False)["files"]
            self.assertEqual(item["state"], "pending")
            self.assertEqual(item["studio_sha256"], bridge.digest(job["baseline"]))
        self.assertEqual(echoed, [job["id"]])
        self.assertEqual(self.state(flush=False), "waiting")

    def test_without_flush_the_debounce_still_holds(self):
        self.open()
        self.local("return 2\n")
        self.assertEqual(self.state(flush=False), "waiting")
        self.ws.auto_sync()
        self.assertFalse(self.post("/heartbeat")["operations"])

    def test_a_flushed_text_does_not_carry_over_to_the_next_save(self):
        self.open()
        self.local("return 2\n")
        self.ws.mark_saved({("main", self.path)})
        self.local("return 3\n")
        self.ws.auto_sync()
        self.assertFalse(self.post("/heartbeat")["operations"])

    def test_every_state_that_ends_the_wait(self):
        self.assertEqual(self.state(), "waiting_for_editor" if self.ws.work_file("main", self.path).exists() else "missing")
        self.open()
        self.assertEqual(self.ask("ReplicatedStorage/Nothing.luau")["files"][0]["state"], "missing")
        extra = self.ws.work_file("main", "ReplicatedStorage/Extra.luau")
        extra.write_text("return 1\n", encoding="utf-8")
        self.assertEqual(self.ask("ReplicatedStorage/Extra.luau")["files"][0]["state"], "local_only")
        self.assertEqual(self.state(), "synced")
        self.local("return 2\n")
        self.ws.checkout("main", self.path)
        self.assertEqual(self.state(), "held")
        with self.ws.connect() as connection:
            connection.execute("DELETE FROM leases")
        self.ws.set_outbound_paused(True, "maintenance", "main")
        self.assertIn("maintenance", self.ask(self.path)["files"][0]["detail"])
        self.ws.set_outbound_paused(False, "", "main")
        self.ws.config["auto_sync"] = False
        self.assertEqual(self.state(), "blocked")
        self.ws.config["auto_sync"] = True
        self.post("/disconnect")
        answer = self.ask(self.path, timeout_seconds=20)
        self.assertEqual((answer["done"], answer["files"][0]["state"], answer["files"][0]["confirmed"]),
                         (True, "waiting_for_editor", False))
        self.assertLess(answer["elapsed_ms"], 2000)

    def test_an_uncertain_delivery_is_reported_and_not_sent_again(self):
        self.open()
        self.local("return 2\n")
        self.state()
        self.assertEqual(len(self.post("/heartbeat")["operations"]), 1)
        self.assertEqual(self.state(), "pending")
        with self.ws.connect() as connection:
            connection.execute("UPDATE operations SET state='uncertain'")
        item, = self.ask(self.path)["files"]
        self.assertEqual((item["state"], bool(item["operation_id"])), ("blocked", True))
        self.assertFalse(self.post("/heartbeat")["operations"])

    def test_play_is_waited_for_and_never_confirmed(self):
        self.open()
        self.post("/heartbeat", mode="Play", epoch=3)
        answer = self.ask(self.path)
        self.assertEqual((answer["done"], answer["timed_out"], answer["files"][0]["confirmed"]), (False, True, False))

    def test_without_paths_it_covers_what_differs(self):
        self.open()
        self.assertEqual((self.ask()["done"], self.ask()["files"]), (True, []))
        self.local("return 2\n")
        self.assertEqual([item["path"] for item in self.ask()["files"]], [self.path])

    def test_invalid_requests(self):
        self.open()
        for body in ({}, {"place": "nowhere"}, {"place": "main", "paths": []}, {"place": "main", "paths": [1]},
                     {"place": "main", "paths": ["../x.luau"]}, {"place": "main", "timeout_seconds": 26},
                     {"place": "main", "flush": 1}, {"place": "main", "paths": ["a.luau"] * 201}):
            with self.subTest(body), self.assertRaises(ValueError):
                self.ws.wait(body)

    def test_flushing_one_place_does_not_read_another_places_pending_files(self):
        self.open()
        self.local("return 2\n")
        self.ws.auto_sync()
        with patch.object(self.ws, "work_file", wraps=self.ws.work_file) as work_file:
            self.ws.wait({"place": "hub", "paths": [self.path], "timeout_seconds": 0})
            self.assertEqual({call.args[0] for call in work_file.call_args_list}, {"hub"})
        self.ws.auto_sync(now=time.time() + 2, only=set())
        self.assertEqual([job["source"] for job in self.post("/heartbeat")["operations"]], ["return 2\n"])

    def test_two_places_waiting_at_once_each_get_their_own_answer(self):
        """Each place has its own plugin session; one delivery cannot settle the other."""
        self.open()
        main, self.session = self.session, "plugin-hub"
        identifier = "hub-1"
        self.post("/snapshot/start", place_id=2, count=1, snapshot_id=identifier, capabilities=["poll"])
        self.post("/snapshot/batch", place_id=2, snapshot_id=identifier, scripts=[self.record()])
        self.post("/snapshot/finish", place_id=2, snapshot_id=identifier)
        self.local("return 'main'\n")
        self.ws.work_file("hub", self.path).write_bytes(b"return 'hub'\n")
        answers = [self.background(lambda place=place: self.ws.wait(
            {"place": place, "paths": [self.path], "timeout_seconds": 10})) for place in ("main", "hub")]
        for place, number, session in (("main", 1, main), ("hub", 2, "plugin-hub")):
            self.session = session
            deadline = time.monotonic() + 3
            while not (jobs := self.post("/heartbeat", place_id=number)["operations"]) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual([job["source"] for job in jobs], [f"return '{place}'\n"])
            self.post("/changes", place_id=number, scripts=[self.record(jobs[0]["source"])])
            self.post("/operation/result", place_id=number, id=jobs[0]["id"], outcome="applied")
        for answer, _ in (join() for join in answers):
            self.assertEqual((answer["done"], answer["files"][0]["state"]), (True, "synced"))


class SaveTiming(LiveCase):
    def setUp(self):
        super().setUp()
        self.clock = bridge_live.SaveClock(self.ws)
        self.identity = "main", self.path

    def marked(self, changed, now):
        self.ws.ready_saves.clear()
        self.clock.tick(changed, now)
        return self.ws.ready_saves == {self.identity: digest("return 2\n")}

    def waiting(self):
        self.open()
        self.local("return 2\n")
        self.ws.auto_sync()

    def test_a_lone_save_is_ready_after_a_short_quiet(self):
        self.waiting()
        self.clock.tick({self.identity}, 0)  # the first scan reports every file
        self.assertFalse(self.marked({self.identity}, 100))
        self.assertAlmostEqual(self.clock.due(), 100.3)
        self.assertFalse(self.marked(set(), 100.2))
        self.assertTrue(self.marked(set(), 100.3))
        self.assertEqual(self.clock.due(), float("inf"))

    def test_a_second_save_within_the_debounce_keeps_the_full_wait(self):
        self.waiting()
        self.clock.tick(set(), 0)
        self.marked({self.identity}, 100)
        self.marked(set(), 100.4)
        self.marked({self.identity}, 101)
        self.assertEqual(self.clock.due(), float("inf"))
        self.assertFalse(self.marked(set(), 103))
        self.marked({self.identity}, 104)
        self.assertAlmostEqual(self.clock.due(), 104.3)

    def test_a_write_in_two_halves_is_one_save(self):
        self.waiting()
        self.clock.tick(set(), 0)
        self.marked({self.identity}, 100)
        self.marked({self.identity}, 100.1)
        self.assertAlmostEqual(self.clock.due(), 100.4)

    def test_a_file_that_was_locked_for_an_instant_is_a_lone_save(self):
        self.waiting()
        self.clock.tick(set(), 0)
        self.clock.tick({self.identity}, 100, {self.identity})
        self.assertAlmostEqual(self.clock.due(), 100.3)
        self.assertFalse(self.marked({self.identity}, 100.4))
        self.assertAlmostEqual(self.clock.due(), 100.7)
        self.assertTrue(self.marked(set(), 100.8))
        self.assertEqual(self.clock.due(), float("inf"))

    def test_a_file_that_stays_locked_is_not_tried_in_a_hurry_forever(self):
        self.clock.tick(set(), 0)
        for now in (100, 100.3, 101.4):
            self.clock.tick({self.identity}, now, {self.identity})
            self.assertAlmostEqual(self.clock.due(), now + 0.3)
        self.clock.tick({self.identity}, 101.6, {self.identity})
        self.assertEqual(self.clock.due(), float("inf"))

    def test_a_longer_debounce_is_a_request_to_wait(self):
        self.ws.config["sync_debounce_seconds"] = 2
        self.clock.tick(set(), 0)
        self.marked({self.identity}, 100)
        self.assertEqual(self.clock.due(), float("inf"))

    def test_the_mark_sends_the_file_on_the_next_scan(self):
        self.waiting()
        self.clock.tick(set(), 0)
        self.clock.tick({self.identity}, 100)
        self.clock.tick(set(), 100.3)
        self.ws.auto_sync(only=set())
        self.assertEqual([job["source"] for job in self.post("/heartbeat")["operations"]], ["return 2\n"])

    def test_half_of_the_next_save_is_not_taken_for_the_finished_one(self):
        self.waiting()
        self.clock.tick(set(), 0)
        self.clock.tick({self.identity}, 100)
        self.local("return")  # the next save, cut in the middle
        self.assertTrue(self.marked(set(), 100.3))
        self.ws.auto_sync(only=set())
        self.assertEqual(self.post("/heartbeat")["operations"], [])


class Summary(LiveCase):
    """The status reads every script again only after a write to the inventory."""

    def counted(self):
        with patch.object(self.ws, "_differing", wraps=self.ws._differing) as read:
            info = self.info()
        return info, read.call_count

    def test_an_idle_status_reads_no_script(self):
        self.open()
        first, reads = self.counted()
        self.assertEqual((first["scripts"], first["editable_scripts"], reads), (1, 1, 1))
        self.post("/heartbeat")
        again, reads = self.counted()
        self.assertEqual((again["scripts"], reads), (1, 0))
        self.assertEqual(self.ws.counters("main"), {"scripts": 1, "editable": 1, "guid": 0})

    def test_every_write_to_the_inventory_is_seen(self):
        self.open()
        other = "ReplicatedStorage/Other.luau"
        steps = [
            (lambda: self.post("/changes", scripts=[self.record(path=other)]), 2),
            (lambda: self.post("/changes", scripts=[self.record("return 5\n")]), 2),
            (lambda: self.post("/changes", scripts=[dict(self.record(path=other), metadata={"ambiguous": True})]), 2),
            (lambda: self.post("/changes", deleted=[other]), 1)]
        for index, (write, scripts) in enumerate(steps):
            self.counted()
            write()
            with self.subTest(index=index):
                info, reads = self.counted()
                self.assertEqual((info["scripts"], reads), (scripts, 1))

    def test_a_conflict_written_by_another_process_appears(self):
        self.open()
        self.counted()
        other = bridge.Workspace(self.root)
        self.addCleanup(other.close)
        with other.connect() as connection:
            connection.execute("INSERT OR REPLACE INTO file_bases VALUES('main',?,'return 0\n')", (self.path,))
        info, reads = self.counted()
        self.assertEqual((reads, [issue["path"] for issue in info["sync_issues"]]), (1, [self.path]))

    def test_a_write_that_rolls_back_is_not_remembered(self):
        self.open()
        with self.assertRaises(ZeroDivisionError), self.ws.connect() as connection:
            connection.execute("DELETE FROM scripts")
            self.assertEqual(self.ws.counters("main", connection)["scripts"], 0)
            1 / 0
        self.post("/changes", scripts=[self.record("return 6\n")])
        self.assertEqual(self.ws.counters("main")["scripts"], 1)

    def test_an_index_without_versions_is_read_every_time(self):
        self.open()
        with self.ws.connect() as connection:
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                connection.execute(f"DROP TRIGGER {name}")
            connection.execute("DROP TABLE inventory_versions")
        self.assertEqual([self.counted()[1] for _ in range(2)], [1, 1])


@unittest.skipUnless(bridge.sys.platform in ("win32", "darwin"), "Needs change notifications")
class Folders(LiveCase):
    def test_a_save_in_a_subfolder_wakes_the_bridge(self):
        self.open()
        wake = threading.Event()
        watch = bridge_live.FolderWatch([self.root / "studio/main/Files", self.root / "studio/absent/Files"], wake)
        self.assertTrue(watch.start())
        self.addCleanup(time.sleep, 1.2)  # the handles close before the folder is removed
        self.addCleanup(watch.stopped.set)
        self.assertTrue(wake.wait(30))  # set once the folders are watched
        time.sleep(0.2)
        wake.clear()
        self.local("return 2\n")
        self.assertTrue(wake.wait(30))


class Routes(LiveCase):
    def setUp(self):
        super().setUp()
        self.ws.config["port"] = 0
        self.server = bridge.make_server(self.ws)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = build_opener(ProxyHandler({}))

    def http(self, route, body=None, key=None):
        request = Request(f"http://127.0.0.1:{self.server.server_port}{route}",
                          data=None if body is None else json.dumps(body).encode(),
                          headers={"X-Studio-Workflow-Key": key or self.ws.key})
        with self.client.open(request, timeout=15) as response:
            return json.load(response)

    def test_health_without_status_does_not_read_the_index(self):
        with patch.object(self.ws, "status", side_effect=AssertionError):
            health = self.http("/health?status=0")
        self.assertEqual(health["routes"], ["poll", "wait", "wake", "instances"])
        self.assertNotIn("status", health)
        self.assertIn("main", self.http("/health")["status"])

    def test_status_of_one_place(self):
        self.open()
        self.assertEqual(self.http("/status?place=main&compact=1"), {"ok": True, "status": {"main": {"state": "ready"}}})
        with self.assertRaises(HTTPError) as raised:
            self.http("/status?place=nowhere")
        self.assertEqual(raised.exception.code, 400)
        raised.exception.close()

    def test_new_routes_need_the_key_and_a_valid_body(self):
        for route in ("/poll", "/wait", "/wake", "/instance/request", "/instance/status"):
            for key, code in (("wrong", 401), (None, 400)):
                with self.subTest(route=route, code=code), self.assertRaises(HTTPError) as raised:
                    self.http(route, {"place": "nowhere"}, key)
                self.assertEqual(raised.exception.code, code)
                raised.exception.close()

    def test_a_poll_whose_socket_closes_is_released(self):
        self.open()
        generation = self.http("/poll", self.request())["generation"]
        self.ws.recovery_events.clear()
        body = json.dumps(self.request(generation, wait_seconds=6)).encode()
        with socket.create_connection(("127.0.0.1", self.server.server_port), 5) as connection:
            connection.sendall((f"POST /poll HTTP/1.1\r\nHost: x\r\nX-Studio-Workflow-Key: {self.ws.key}\r\n"
                                f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
            time.sleep(0.4)
            self.assertFalse(self.ws.recovery_events)
        deadline = time.monotonic() + 3
        while not self.ws.recovery_events and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.ws.recovery_events, {"main"})

    def test_an_open_wait_does_not_block_the_plugin(self):
        self.open()
        self.post("/heartbeat", mode="Play", epoch=3)
        waiting = self.background(self.http, "/wait", {"place": "main", "paths": [self.path], "timeout_seconds": 1})
        started = time.monotonic()
        self.http("/heartbeat", self.request(epoch=3, mode="Play"))
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertTrue(waiting()[0]["timed_out"])

    def test_only_the_heartbeat_that_finds_studio_away_starts_a_scan(self):
        self.open()
        self.server.shutdown()
        self.server.server_close()
        self.server = bridge.make_server(self.ws, self.ws.maintenance_wake)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        for live, route, wakes in ((False, "/heartbeat", True), (True, "/heartbeat", False), (True, "/changes", True)):
            with self.subTest(live=live, route=route):
                self.ws.scans_live = live
                self.ws.maintenance_wake.clear()
                self.http(route, self.request())
                self.assertEqual(self.ws.maintenance_wake.is_set(), wakes)

    def test_a_scan_pauses_for_as_long_as_it_costs(self):
        self.assertEqual(bridge.scan_pause(0.01), 0.04)
        self.assertEqual(bridge.scan_pause(9), bridge.SCAN_PAUSE_SECONDS)

    def test_wake_starts_a_scan(self):
        self.ws.maintenance_wake.clear()
        self.assertEqual(self.http("/wake", {"place": "main"}), {"ok": True})
        self.assertTrue(self.ws.maintenance_wake.is_set())


if __name__ == "__main__":
    unittest.main()
