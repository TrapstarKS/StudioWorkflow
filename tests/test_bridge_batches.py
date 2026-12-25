"""Several operations in one heartbeat, and the queue that outlives a Play session. No Studio."""

import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import test_sw160_bridge as fixtures
from studioworkflow import bridge


FIRST, SECOND, THIRD = (f"ReplicatedStorage/{name}.luau" for name in ("First", "Second", "Third"))


class BatchCase(fixtures.PluginCase):
    def setUp(self):
        super().setUp()
        self.ws.config.update(auto_sync=True, sync_debounce_seconds=0)
        self.sources = {FIRST: "return 1\n", SECOND: "return 2\n", THIRD: "return 3\n"}

    def script(self, path):
        record = self.record(self.sources[path], path=path)
        record["metadata"] = dict(record["metadata"], instance_id="identity-" + path)
        return record

    def open(self, **options):
        return self.snapshot(*map(self.script, self.sources), **{"capabilities": ["operation_batch", "poll"], **options})

    def save(self, path, source):
        bridge.atomic_write(self.ws.work_file("main", path), source)

    def edit(self, path, source=None, **options):
        self.save(path, source or f"return 'new {path}'\n")
        return self.ws.queue_apply("main", path, **options)["id"]

    def fetch(self, limit=16, **fields):
        return self.post("/heartbeat", operation_chunks=True, operation_limit=limit, **fields)["operations"]

    def row(self, operation):
        with self.ws.connect() as connection:
            row = dict(connection.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone())
        return dict(row, result=json.loads(row["result"]))

    def states(self, *operations):
        return [self.row(operation)["state"] for operation in operations]

    def echo(self, job):
        """Studio shows the new source."""
        self.sources[job["path"]] = job["source"]
        self.post("/changes", scripts=[self.script(job["path"])])


class Batches(BatchCase):
    def test_one_heartbeat_takes_the_queue_in_order(self):
        self.open()
        operations = [self.edit(path) for path in (THIRD, FIRST, SECOND)]
        jobs = self.fetch()
        self.assertEqual([job["id"] for job in jobs], operations)
        self.assertFalse(any("after" in job or "depends_on" in job for job in jobs))
        self.assertEqual(self.states(*operations), ["delivered"] * 3)
        self.assertEqual(self.fetch(), [])

    def test_a_plugin_that_does_not_ask_gets_one(self):
        self.open(capabilities=["poll"])
        first, second = self.edit(FIRST), self.edit(SECOND)
        self.assertEqual([job["id"] for job in self.post("/heartbeat")["operations"]], [first])
        self.assertEqual([job["id"] for job in self.post("/heartbeat")["operations"]], [second])

    def test_the_limit_is_checked(self):
        self.open()
        for limit in (0, 17, True, "4", 2.0):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "limit"):
                self.fetch(limit)

    def test_size_splits_a_batch_and_a_large_file_travels_alone(self):
        self.open()
        half = "-- " + "x" * 200_000 + "\n"
        small, middle, large = self.edit(FIRST, half), self.edit(SECOND, half * 2), self.edit(THIRD, half * 4)
        self.assertEqual([job["id"] for job in self.fetch()], [small])
        self.assertEqual([job["id"] for job in self.fetch()], [middle])
        job, = self.fetch()
        self.assertEqual((job["id"], "source" in job), (large, False))
        self.assertGreater(job["chunks"], 1)

    def test_results_settle_in_one_transaction_and_a_failure_leaves_the_others(self):
        self.open()
        operations = [self.edit(path) for path in (FIRST, SECOND, THIRD)]
        jobs = self.fetch()
        self.echo(jobs[0])
        self.echo(jobs[2])
        results = [dict(id=operations[0], outcome="applied"),
                   dict(id=operations[1], outcome="rejected", details={"message": "Studio source changed"}),
                   dict(id=operations[2], outcome="applied"), dict(id="unknown", outcome="applied")]
        answer = self.post("/operation/results", results=results, request_id="results")
        self.assertEqual([item["id"] for item in answer["results"]], [*operations, "unknown"])
        self.assertEqual((answer["terminal"], answer["snapshot_required"]), (True, False))
        self.assertEqual(self.states(*operations), ["applied", "rejected", "applied"])
        self.assertEqual(self.row(operations[0])["observed"], 1)
        self.assertEqual(self.post("/operation/results", results=results, request_id="results"), answer)

    def test_one_invalid_result_records_none(self):
        self.open()
        operation = self.edit(FIRST)
        self.fetch()
        for results in ([], {}, [1], [dict(id=operation, outcome="applied")] * 17,
                        [dict(id=operation, outcome="applied"), dict(id=operation, outcome="maybe")]):
            with self.subTest(results=str(results)[:40]), self.assertRaises(ValueError):
                self.post("/operation/results", results=results)
        self.assertEqual(self.states(operation), ["delivered"])

    def test_a_result_from_another_session_is_terminal(self):
        self.open()
        answer = self.post("/operation/results", session="someone", results=[dict(id="x", outcome="applied")])
        self.assertEqual((answer["terminal"], answer["snapshot_required"]), (True, True))

    def test_a_long_batch_does_not_make_its_tail_uncertain(self):
        self.open()
        first, second = self.edit(FIRST), self.edit(SECOND)
        self.fetch()
        with self.ws.connect() as connection:
            connection.execute("UPDATE operations SET activity_at=activity_at-?", (bridge.OPERATION_TIMEOUT_SECONDS - 1,))
        self.post("/operation/results", results=[dict(id=first, outcome="applied")])
        with self.ws.connect() as connection:
            self.ws.maintain_operations(connection, time.time() + 2, "main")
        self.assertEqual(self.states(second), ["delivered"])


class ObserverQueue(BatchCase):
    """The Team Create observer takes one operation in each heartbeat and asks again right after it."""

    def setUp(self):
        super().setUp()
        self.session = "tc2a1234-s1"
        self.sources[SECOND] = "return require(script.Parent.First)\n"
        self.snapshot(*map(self.script, self.sources))

    def take(self):
        return self.post("/heartbeat", operation_chunks=True, package_exports=False)["operations"]

    def settle(self, job):
        self.echo(job)
        self.post("/operation/result", id=job["id"], outcome="applied")

    def called(self):
        call = self.ws.state / "tc-main.call"
        return call.stat().st_mtime_ns if call.exists() else None

    def test_files_saved_together_wait_in_the_queue_together(self):
        self.save(SECOND, "return require(script.Parent.First).value\n")
        self.save(FIRST, "return { value = 1 }\n")
        self.save(THIRD, "return 'independent'\n")
        self.ws.auto_sync()
        taken = []
        for _ in self.sources:  # no scan runs between these heartbeats
            job, = self.take()
            self.assertNotIn("after", job)
            taken.append(job["path"])
            self.settle(job)
        self.assertEqual(self.take(), [])
        self.assertEqual(set(taken), set(self.sources))
        self.assertLess(taken.index(FIRST), taken.index(SECOND))

    def test_a_file_is_not_handed_out_before_the_module_it_requires_is_applied(self):
        self.save(SECOND, "return require(script.Parent.First).value\n")
        self.save(FIRST, "return { value = 1 }\n")
        self.ws.auto_sync()
        module, = self.take()
        self.assertEqual((module["path"], self.take()), (FIRST, []))
        self.post("/operation/result", id=module["id"], outcome="rejected", details={"message": "Studio source changed"})
        self.assertEqual(self.take(), [])

    def queue(self, *paths):
        for path in paths:
            self.save(path, f"return 'new {path}'\n")
        self.ws.auto_sync()
        with self.ws.connect() as connection:
            return {row["path"]: row["id"] for row in connection.execute("SELECT id,path FROM operations WHERE state='queued'")}

    def test_a_file_put_on_hold_while_it_waits_in_the_queue_does_not_leave(self):
        queued = self.queue(FIRST, THIRD)
        self.assertEqual(set(queued), {FIRST, THIRD})
        self.ws.checkout("main", FIRST)
        self.assertEqual(self.row(queued[FIRST])["result"]["delivery"], "not_delivered")
        job, = self.take()
        self.assertEqual((job["path"], self.take()), (THIRD, []))
        self.settle(job)
        self.ws.auto_sync()
        self.assertEqual(self.take(), [])
        kept = self.ws.queue_apply("main", FIRST)["id"]
        self.ws.checkout("main", FIRST)  # it was on hold already, and this edit was sent on purpose
        job, = self.take()
        self.assertEqual((job["id"], job["source"]), (kept, f"return 'new {FIRST}'\n"))

    def test_a_file_that_waited_too_long_in_the_queue_is_queued_again(self):
        queued = self.queue(FIRST, THIRD)
        job, = self.take()
        late, = {FIRST, THIRD} - {job["path"]}
        self.settle(job)
        with self.ws.connect() as connection:
            connection.execute("UPDATE operations SET created=created-? WHERE state='queued'", (bridge.OPERATION_TIMEOUT_SECONDS + 1,))
        self.assertEqual((self.take(), self.states(queued[late])), ([], ["expired"]))
        self.ws.auto_sync()
        job, = self.take()
        self.assertEqual((job["path"], job["source"]), (late, f"return 'new {late}'\n"))

    def test_a_file_saved_again_while_it_waits_ends_with_the_last_text(self):
        self.queue(FIRST, THIRD)
        self.save(THIRD, "return 'last'\n")
        for _ in range(3):
            self.ws.auto_sync()
            for job in self.take():
                self.settle(job)
        self.assertEqual(self.sources[THIRD], "return 'last'\n")
        self.assertIs(self.ws.verify("main")["in_sync"], True)

    def test_an_edit_undone_or_deleted_while_it_waits_in_the_queue_is_never_written(self):
        for change, state in ((lambda file: bridge.atomic_write(file, self.sources[FIRST]), "synced"), (Path.unlink, "blocked")):
            with self.subTest(state=state):
                queued = self.queue(FIRST, THIRD)
                change(self.ws.work_file("main", FIRST))  # no scan has seen it when the heartbeat comes
                job, = self.take()
                self.assertEqual((job["path"], self.take()), (THIRD, []))
                self.assertEqual(self.row(queued[FIRST])["result"]["delivery"], "not_delivered")
                self.settle(job)
                self.ws.auto_sync()
                self.assertEqual((self.take(), self.sources[FIRST]), ([], "return 1\n"))
                self.assertEqual(self.sync(FIRST), state)
                self.edit(THIRD, "return 3\n")
                self.settle(*self.take())

    def test_a_file_saved_again_in_the_queue_is_written_once(self):
        self.save(SECOND, "return require(script.Parent.First).value\n")
        self.queue(FIRST)
        self.save(FIRST, "return { value = 'last' }\n")
        self.assertEqual(self.take(), [])
        self.ws.auto_sync()
        written = []
        while jobs := self.take():
            written += [(job["path"], job["source"]) for job in jobs]
            self.settle(*jobs)
        self.assertEqual(written, [(FIRST, "return { value = 'last' }\n"), (SECOND, "return require(script.Parent.First).value\n")])

    def test_a_queued_file_that_another_program_holds_open_waits(self):
        queued, read = self.queue(FIRST, THIRD), bridge.read_text

        def refuse(path):
            if path == self.ws.work_file("main", FIRST):
                raise PermissionError(13, "in use")
            return read(path)

        with patch.object(bridge, "read_text", refuse):
            job, = self.take()
            self.assertEqual((job["path"], self.take()), (THIRD, []))
        self.assertEqual(self.states(queued[FIRST]), ["queued"])
        self.assertEqual([job["id"] for job in self.take()], [queued[FIRST]])

    def test_a_refused_write_says_why_and_leaves_the_rest_of_the_queue(self):
        self.queue(FIRST, THIRD)
        job, = self.take()
        self.post("/operation/result", id=job["id"], outcome="rejected",
                  details={"message": "The Team Create server did not confirm the write in time", "write_attempted": True})
        self.settle(*self.take())
        self.ws.auto_sync()
        with self.ws.connect() as connection:
            rows = {row["path"]: (row["state"], row["detail"]) for row in connection.execute("SELECT * FROM autosync")}
        self.assertEqual(rows[THIRD], ("synced", ""))
        self.assertEqual(rows[FIRST][0], "blocked")
        self.assertIn("rejected (The Team Create server did not confirm the write in time)", rows[FIRST][1])

    def test_an_edit_sent_by_hand_leaves_as_it_was_sent(self):
        self.ws.checkout("main", FIRST)
        held = self.edit(FIRST, "return 'sent'\n")
        self.save(FIRST, "return 'unfinished'\n")
        job, = self.take()
        self.assertEqual((job["id"], job["source"]), (held, "return 'sent'\n"))
        self.settle(job)
        self.ws.config["auto_sync"] = False
        manual = self.edit(THIRD, "return 'sent'\n")
        self.save(THIRD, "return 'unfinished'\n")
        self.assertEqual([job["id"] for job in self.take()], [manual])

    def sync(self, path):
        with self.ws.connect() as connection:
            return connection.execute("SELECT state FROM autosync WHERE place='main' AND path=?", (path,)).fetchone()["state"]

    def test_each_queued_write_calls_the_observer_and_nothing_else_does(self):
        self.take()
        self.assertIsNone(self.called())
        self.edit(FIRST)
        first = self.called()
        self.assertIsNotNone(first)
        job, = self.take()
        self.settle(job)
        self.assertEqual(self.called(), first)
        os.utime(self.ws.state / "tc-main.call", (1, 1))
        self.edit(THIRD)
        self.assertGreater(self.called(), 10 ** 12)

    def test_the_plugin_is_not_called(self):
        self.post("/disconnect")
        self.session = "plugin-a"
        self.open()
        self.edit(FIRST)
        self.assertIsNone(self.called())


class Holds(BatchCase):
    """Whatever was applied before a hold never ends it: the saves after it are unfinished work."""

    def setUp(self):
        super().setUp()
        self.reopen()

    def reopen(self):
        self.session = f"plugin-{next(self.requests)}"
        self.open()

    def held(self):
        with self.ws.connect() as connection:
            return connection.execute("SELECT 1 FROM leases WHERE path=?", (FIRST,)).fetchone() is not None

    def scan(self, times=2):
        for _ in range(times):
            self.ws.deliver_deferred()
            self.ws.auto_sync()

    def finish(self, job):
        self.echo(job)
        self.post("/operation/result", id=job["id"], outcome="applied")

    def written(self):
        jobs = self.fetch()
        for job in jobs:
            self.finish(job)
        return [job["source"] for job in jobs]

    def still_held(self):
        text = f"return 'unfinished {next(self.requests)}'\n"
        self.save(FIRST, text)
        self.scan(3)
        self.assertEqual((self.written(), self.held()), ([], True))
        return text

    def store(self, source="return 'applied while closed'\n"):
        self.post("/disconnect", unloaded=True)
        self.save(FIRST, source)
        self.ws.defer_apply("main", FIRST)
        self.reopen()

    def test_a_hold_keeps_an_edit_that_was_stored_before_it(self):
        for paused, again in ((False, False), (True, False), (False, True)):
            with self.subTest(paused=paused, again=again):
                before = self.sources[FIRST]
                if again:  # stored under a hold that it would end, until the file is held once more
                    self.ws.checkout("main", FIRST)
                self.store(f"return 'stored, {paused} {again}'\n")
                self.ws.set_outbound_paused(paused, place="main")
                self.scan()  # queued unless paused, and no heartbeat has come yet
                self.assertIs(self.ws.checkout("main", FIRST)["held"], True)
                self.ws.set_outbound_paused(False, place="main")
                self.scan()
                self.assertEqual((self.written(), self.held()), ([], True))
                self.assertEqual(self.ws.wait_probe({"place": "main", "paths": [FIRST]})["files"][0]["state"], "held")
                last = self.still_held()
                self.assertEqual(self.sources[FIRST], before)
                self.ws.release("main", FIRST)
                self.scan()
                self.assertEqual(self.written(), [last])

    def test_without_auto_sync_a_stored_edit_waits_for_the_release_too(self):
        self.ws.config["auto_sync"] = False
        for edited in (False, True):
            with self.subTest(edited=edited):
                stored = f"return 'stored, edited {edited}'\n"
                self.store(stored)
                self.scan()
                self.ws.checkout("main", FIRST)
                if edited:
                    self.save(FIRST, "return 'more'\n")
                self.scan()
                self.assertEqual((self.fetch(), [row["state"] for row in self.ws.deferred("main")]), ([], ["waiting"]))
                self.ws.release("main", FIRST)
                self.scan()
                self.assertEqual(self.written(), [] if edited else [stored])
                self.scan()
                self.assertEqual([row["state"] for row in self.ws.deferred("main")], ["conflict"] if edited else [])

    def test_an_apply_after_the_hold_ends_it(self):
        self.store()
        self.scan()
        self.ws.checkout("main", FIRST)
        first = self.ws.queue_apply("main", FIRST)["id"]
        self.post("/disconnect")
        self.assertEqual(self.states(first), ["expired"])
        self.reopen()
        self.scan()  # asked for by hand, so it is still sent
        self.assertEqual((self.written(), self.held()), (["return 'applied while closed'\n"], False))
        self.ws.checkout("main", FIRST)
        self.store("return 'applied under the hold'\n")
        self.scan()
        self.assertEqual((self.written(), self.held()), (["return 'applied under the hold'\n"], False))

    def test_a_hold_taken_again_outlives_the_edit_applied_before_it(self):
        for again, handed_out in (("checkout", False), ("checkout", True), ("rebase", True)):
            with self.subTest(again, handed_out=handed_out):
                self.ws.checkout("main", FIRST)
                sent = f"return 'sent, {again} {handed_out}'\n"
                self.edit(FIRST, sent)
                jobs = self.fetch() if handed_out else []
                answer = self.ws.checkout("main", FIRST) if again == "checkout" else self.ws.rebase("main", FIRST, keep="local")
                self.assertIs(answer["held"], True)
                job, = jobs or self.fetch()
                self.finish(job)
                self.assertEqual((self.sources[FIRST], self.held()), (sent, True))
                self.still_held()

    def test_taking_the_text_of_the_place_leaves_the_hold_and_says_so(self):
        for deleted in (True, False):
            for held in (True, False):
                with self.subTest(deleted=deleted, held=held):
                    if held:
                        self.ws.checkout("main", FIRST)
                    self.save(FIRST, "return 'mine'\n")
                    if deleted:
                        self.ws.work_file("main", FIRST).unlink()
                    answer = self.ws.rebase("main", FIRST, keep="studio")
                    self.assertEqual(answer["discarded_sha256"], None if deleted else bridge.digest("return 'mine'\n"))
                    self.assertEqual((answer["held"], self.held()), (held, held))
                    self.assertEqual(bridge.read_text(self.ws.work_file("main", FIRST)), self.sources[FIRST])
                    self.ws.release("main", FIRST)

    def test_the_clock_does_not_put_a_hold_before_the_edit_it_follows(self):
        for back in (0, 60):
            with self.subTest(back=back):
                self.edit(FIRST, f"return 'sent {back}'\n")
                job, = self.fetch()
                with self.ws.connect() as connection, patch.object(
                        bridge.time, "time", return_value=self.row(job["id"])["created"] - back):
                    self.ws._hold(connection, "main", FIRST)
                self.finish(job)
                self.assertIs(self.held(), True)
                self.still_held()
                self.ws.release("main", FIRST)
                self.scan()
                self.written()

    def test_a_queued_edit_that_a_later_hold_stops_says_so(self):
        self.ws.checkout("main", FIRST)
        operation = self.edit(FIRST, "return 'sent'\n")
        self.ws.checkout("main", FIRST)
        self.post("/heartbeat", mode="Play", epoch=3)
        identifier = str(next(self.requests))
        fields = dict(epoch=4, snapshot_id=identifier)
        self.post("/snapshot/start", count=len(self.sources), capabilities=["operation_batch"], **fields)
        self.post("/snapshot/batch", scripts=list(map(self.script, self.sources)), **fields)
        self.post("/snapshot/finish", **fields)
        self.assertEqual((self.fetch(epoch=4), self.held()), ([], True))
        self.assertEqual(self.row(operation)["result"], {"delivery": "not_delivered", "error": bridge.HELD_FIRST})


class UnreadableFile(BatchCase):
    """One bad file is reported and never holds the others."""

    def scan(self):
        changed = self.ws.archive_local_changes(self.fingerprints)
        self.ws.auto_sync(only=changed)
        return {path for _, path in changed}

    def prepare(self):
        self.open()
        self.fingerprints = {}
        self.scan()
        self.save(THIRD, "return 'good'\n")

    def sync(self, path):
        with self.ws.connect() as connection:
            row = connection.execute("SELECT state FROM autosync WHERE place='main' AND path=?", (path,)).fetchone()
        return row and row["state"]

    def test_an_invalid_file_is_blocked_while_the_others_are_sent(self):
        self.prepare()
        self.ws.work_file("main", FIRST).write_bytes(b"return '\xff'\n")
        self.assertEqual(self.scan(), {FIRST, THIRD})
        self.assertEqual([job["path"] for job in self.fetch()], [THIRD])
        self.assertEqual(self.sync(FIRST), "blocked")
        self.assertEqual(self.scan(), set())
        self.save(FIRST, "return 'fixed'\n")
        self.assertEqual(self.scan(), {FIRST})
        self.assertEqual([job["path"] for job in self.fetch()], [FIRST])

    def test_an_invalid_file_does_not_stop_the_inventory(self):
        self.prepare()
        damaged = self.ws.work_file("main", FIRST)
        damaged.write_bytes(b"return '\xff'\n")
        self.sources.update({FIRST: "return 'studio'\n", SECOND: "return 'studio'\n"})
        self.open()
        self.assertEqual(self.info()["state"], "ready")
        self.assertEqual(damaged.read_bytes(), b"return '\xff'\n")
        self.assertEqual(bridge.read_text(self.ws.work_file("main", SECOND)), "return 'studio'\n")
        del self.sources[FIRST]
        self.open()
        self.assertEqual(self.info()["state"], "ready")
        self.assertEqual(damaged.read_bytes(), b"return '\xff'\n")

    def test_a_locked_file_is_read_again_until_it_opens(self):
        self.prepare()
        self.save(FIRST, "return 'locked'\n")
        locked, read = self.ws.work_file("main", FIRST), bridge.read_text

        def refuse(path):
            if path == locked:
                raise PermissionError(13, "in use")
            return read(path)
        with patch.object(bridge, "read_text", side_effect=refuse):
            for _ in range(2):
                changed = self.scan()
                self.assertIn(FIRST, changed)
                self.assertEqual(self.ws.unread_files({("main", path) for path in changed}, self.fingerprints), {("main", FIRST)})
            self.assertEqual([job["path"] for job in self.fetch()], [THIRD])
        self.assertEqual(self.scan(), {FIRST})
        self.assertEqual(self.ws.unread_files({("main", FIRST)}, self.fingerprints), set())
        self.assertEqual([job["path"] for job in self.fetch()], [FIRST])
        self.assertEqual(self.scan(), set())

    def test_a_file_that_refuses_even_its_date_is_unread_and_a_missing_one_is_not(self):
        self.prepare()
        self.scan()
        self.save(FIRST, "return 'locked'\n")
        held, stat = self.ws.work_file("main", FIRST), os.stat
        for error, expected in ((PermissionError(13, "in use"), {FIRST}), (FileNotFoundError(2, "gone"), set())):
            def refuse(path, *arguments, **options):
                if not isinstance(path, int) and Path(path) == held:
                    raise error
                return stat(path, *arguments, **options)
            with self.subTest(error=type(error).__name__), patch.object(bridge.os, "stat", side_effect=refuse):
                changed = {("main", path) for path in self.scan()}
                self.assertEqual(changed, {("main", path) for path in expected})
                self.assertEqual(self.ws.unread_files(changed, self.fingerprints), changed)
        # No new write: the file only opened.
        self.assertEqual(self.scan(), {FIRST})
        self.assertEqual(self.ws.unread_files({("main", FIRST)}, self.fingerprints), set())
        self.assertEqual(self.scan(), set())


class Requires(BatchCase):
    def setUp(self):
        super().setUp()
        self.sources[SECOND] = "return require(script.Parent.First)\n"

    def saved_together(self):
        self.open()
        self.save(SECOND, "return require(script.Parent.First).value\n")
        self.save(FIRST, "return { value = 1 }\n")
        self.save(THIRD, "return 'independent'\n")
        self.ws.auto_sync()
        self.ws.auto_sync()

    def test_files_saved_together_travel_together_with_the_module_first(self):
        self.saved_together()
        jobs = {job["path"]: job for job in self.fetch()}
        self.assertEqual(set(jobs), {FIRST, SECOND, THIRD})
        self.assertLess(list(jobs).index(FIRST), list(jobs).index(SECOND))
        self.assertEqual(jobs[SECOND]["after"], [jobs[FIRST]["id"]])
        self.assertNotIn("after", jobs[THIRD])

    def test_a_locked_module_holds_only_its_dependent_until_it_opens(self):
        self.open()
        self.save(FIRST, "return { value = 1 }\n")
        self.save(SECOND, "return require(script.Parent.First).value\n")
        self.save(THIRD, "return 'independent'\n")
        locked, read = self.ws.work_file("main", FIRST), bridge.read_text

        def refuse(path):
            if path == locked:
                raise PermissionError(13, "in use")
            return read(path)

        with patch.object(bridge, "read_text", side_effect=refuse):
            self.ws.auto_sync()
            self.assertEqual([job["path"] for job in self.fetch()], [THIRD])
        self.ws.auto_sync(only={("main", FIRST)})
        jobs = self.fetch()
        self.assertEqual([job["path"] for job in jobs], [FIRST, SECOND])
        self.assertEqual(jobs[1]["after"], [jobs[0]["id"]])

    def test_without_batches_the_dependent_waits_as_before(self):
        self.sources[SECOND] = "return require(script.Parent.First)\n"
        self.open(capabilities=["poll"])
        self.save(SECOND, "return require(script.Parent.First).value\n")
        self.save(FIRST, "return { value = 1 }\n")
        self.ws.auto_sync()
        self.ws.auto_sync()
        self.assertEqual([job["path"] for job in self.fetch(1)], [FIRST])
        self.ws.auto_sync()
        self.assertEqual(self.fetch(1), [])

    def test_a_dependent_is_not_handed_out_after_its_module_failed(self):
        self.saved_together()
        module, = self.fetch(1)
        self.assertEqual(module["path"], FIRST)
        self.assertEqual([job["path"] for job in self.fetch()], [THIRD])
        self.post("/operation/results", results=[dict(id=module["id"], outcome="rejected",
                                                      details={"message": "Studio source changed"})])
        self.assertEqual([job["path"] for job in self.fetch() if job["path"] == SECOND], [])
        with self.ws.connect() as connection:
            row = connection.execute("SELECT state,result,delivered_at FROM operations WHERE path=?", (SECOND,)).fetchone()
        result = json.loads(row["result"])
        self.assertEqual((row["state"], result["code"], result["write_attempted"], row["delivered_at"]),
                         ("rejected", "dependency_failed", False, None))
        # It is held by the module's problem, not by a rejection of its own.
        self.ws.auto_sync()
        self.assertIn(FIRST, self.sync(SECOND)["detail"])

    def test_the_dependency_and_the_separators_count_in_the_size_of_a_batch(self):
        self.saved_together()
        with self.ws.connect() as connection:
            rows = [dict(row) for row in connection.execute("SELECT * FROM operations")]
        for row in rows:
            row.pop("depends_on")
        limit = sum(len(json.dumps(row, ensure_ascii=False).encode()) for row in rows) + 10
        with patch.object(bridge, "OPERATION_BATCH_BYTES", limit):
            jobs = self.fetch()
        self.assertEqual({job["path"] for job in jobs}, {FIRST, THIRD})
        self.assertLessEqual(len(json.dumps(jobs, ensure_ascii=False).encode()), limit)
        self.post("/operation/results", results=[dict(id=job["id"], outcome="applied") for job in jobs])
        self.assertEqual([job["path"] for job in self.fetch()], [SECOND])

    def test_a_dependent_goes_again_once_its_module_is_in_place(self):
        self.saved_together()
        jobs = {job["path"]: job for job in self.fetch()}
        self.post("/operation/results", results=[
            dict(id=jobs[FIRST]["id"], outcome="applied"),
            dict(id=jobs[SECOND]["id"], outcome="rejected", details={"write_attempted": False, "code": "dependency_failed"})])
        self.echo(jobs[FIRST])
        self.ws.auto_sync()
        self.assertEqual([job["path"] for job in self.fetch() if job["path"] == SECOND], [SECOND])

    def test_an_uncertain_module_holds_its_dependent(self):
        self.saved_together()
        self.assertEqual([job["path"] for job in self.fetch(1)], [FIRST])
        with self.ws.connect() as connection:
            connection.execute("UPDATE operations SET state='uncertain' WHERE path=?", (FIRST,))
        self.assertEqual([job["path"] for job in self.fetch()], [THIRD])

    def sync(self, path):
        with self.ws.connect() as connection:
            return connection.execute("SELECT * FROM autosync WHERE place='main' AND path=?", (path,)).fetchone()


class QueueDuringPlay(BatchCase):
    def play(self):
        self.assertEqual(self.post("/heartbeat", mode="Play", epoch=3)["operations"], [])

    def back_to_edit(self, **options):
        """The plugin starts another epoch for Edit and sends its inventory again."""
        identifier = str(next(self.requests))
        fields = dict(epoch=4, snapshot_id=identifier)
        self.post("/snapshot/start", count=len(self.sources), capabilities=["operation_batch"], **fields, **options)
        self.post("/snapshot/batch", scripts=list(map(self.script, self.sources)), **fields)
        self.post("/snapshot/finish", **fields)

    def test_an_edit_queued_before_play_arrives_after_it(self):
        self.open()
        operation = self.edit(FIRST)
        with self.ws.connect() as connection:  # Play lasted longer than any queue deadline
            connection.execute("UPDATE operations SET created=created-600")
        self.play()
        self.assertEqual(self.states(operation), ["queued"])
        self.back_to_edit()
        job, = self.fetch(epoch=4)
        self.assertEqual((job["id"], job["baseline"]), (operation, "return 1\n"))
        self.assertEqual(self.fetch(epoch=4), [])

    def test_a_script_changed_during_play_is_not_overwritten(self):
        self.open()
        changed, moved, kept = self.edit(FIRST), self.edit(SECOND), self.edit(THIRD)
        self.play()
        self.sources[FIRST] = "return 'teammate'\n"
        del self.sources[SECOND]
        self.back_to_edit()
        self.assertEqual([job["id"] for job in self.fetch(epoch=4)], [kept])
        self.assertEqual(self.states(changed, moved), ["expired", "expired"])
        self.assertEqual(self.row(changed)["result"]["delivery"], "not_delivered")
        self.assertEqual(bridge.read_text(self.ws.work_file("main", FIRST)), f"return 'new {FIRST}'\n")

    def test_an_edit_undone_or_deleted_during_play_never_reaches_the_game(self):
        self.open()
        undone, deleted, kept = self.edit(FIRST), self.edit(SECOND), self.edit(THIRD)
        self.play()
        self.save(FIRST, "return 1\n")
        self.ws.work_file("main", SECOND).unlink()
        self.back_to_edit()
        self.assertEqual([job["id"] for job in self.fetch(epoch=4)], [kept])
        for _ in range(2):
            self.ws.auto_sync()
            self.assertEqual(self.fetch(epoch=4), [])
        self.assertEqual(self.states(undone, deleted), ["expired", "expired"])
        for operation in (undone, deleted):
            self.assertEqual(self.row(operation)["result"]["delivery"], "not_delivered")
            self.assertIn("local file", self.row(operation)["result"]["error"])

    def test_an_edit_replaced_during_play_arrives_only_in_its_last_version(self):
        self.open()
        operation = self.edit(FIRST, "return 'first'\n")
        self.play()
        self.save(FIRST, "return 'second'\n")
        self.back_to_edit()
        self.assertEqual(self.fetch(epoch=4), [])
        self.assertEqual(self.states(operation), ["expired"])
        self.ws.auto_sync()
        self.ws.auto_sync()
        job, = self.fetch(epoch=4)
        self.assertEqual((job["baseline"], job["source"]), ("return 1\n", "return 'second'\n"))

    def test_an_apply_during_play_ends_the_one_queued_before_it(self):
        for source, state in (("return 1\n", "no_local_change"), ("return 'second'\n", "waiting_for_editor")):
            with self.subTest(state=state):
                self.setUp()
                self.ws.config.update(auto_sync=False)
                self.open()
                operation = self.edit(FIRST, "return 'first'\n")
                self.play()
                self.save(FIRST, source)
                self.assertEqual(self.ws.defer_apply("main", FIRST)["state"], state)
                self.assertEqual(self.row(operation)["result"]["delivery"], "not_delivered")
                self.save(FIRST, "return 'first'\n")  # saved again, and not applied
                self.back_to_edit()
                self.ws.deliver_deferred()
                self.assertEqual(self.fetch(epoch=4), [])

    def test_an_edit_applied_during_play_goes_after_it(self):
        self.ws.config.update(auto_sync=False)
        self.open()
        self.edit(FIRST, "return 'first'\n")
        self.play()
        self.save(FIRST, "return 'second'\n")
        self.ws.defer_apply("main", FIRST)
        self.back_to_edit()
        self.assertEqual(self.ws.deliver_deferred(), {"main"})
        self.assertEqual([job["source"] for job in self.fetch(epoch=4)], ["return 'second'\n"])

    def apply_over_a_delivered_write(self, source):
        """Studio takes one edit right before Play, and another apply of the same file comes during it."""
        self.ws.config.update(auto_sync=False)
        self.open()
        self.edit(FIRST, "return 'first'\n")
        job, = self.fetch()
        self.play()
        self.save(FIRST, source)
        self.assertEqual(self.ws.defer_apply("main", FIRST)["state"], "waiting_for_editor")
        self.sources[FIRST] = job["source"]
        self.back_to_edit()
        self.assertEqual(self.ws.deliver_deferred(), {"main"})
        job, = self.fetch(epoch=4)
        self.assertEqual((job["baseline"], job["source"]), ("return 'first'\n", source))

    def test_undoing_a_write_studio_already_took_is_sent_after_play(self):
        self.apply_over_a_delivered_write("return 1\n")

    def test_replacing_a_write_studio_already_took_is_not_a_conflict(self):
        self.apply_over_a_delivered_write("return 'second'\n")

    def share_before_play(self):
        """Studio takes source from the other game right before Play, and the echo comes only after it."""
        self.ws.config.update(auto_sync=False)
        self.open()
        self.ws.queue_apply("main", FIRST, source="return 'shared'\n")
        job, = self.fetch()
        self.play()
        return job["source"]

    def test_an_edit_stored_over_unseen_shared_source_becomes_a_conflict(self):
        shared = self.share_before_play()
        self.save(FIRST, "return 'mine'\n")  # written over the old text
        self.assertEqual(self.ws.defer_apply("main", FIRST)["state"], "waiting_for_editor")
        self.sources[FIRST] = shared
        self.back_to_edit()
        for _ in range(2):
            self.assertEqual(self.ws.deliver_deferred(), set())
        self.assertEqual(self.fetch(epoch=4), [])
        self.assertEqual(self.ws.deferred("main")[0]["state"], "conflict")
        self.assertEqual(bridge.read_text(self.ws.work_file("main", FIRST)), "return 'mine'\n")

    def test_an_unchanged_file_is_not_an_edit_while_shared_source_waits_for_its_echo(self):
        shared = self.share_before_play()
        self.assertEqual(self.ws.defer_apply("main", FIRST)["state"], "no_local_change")
        self.sources[FIRST] = shared
        self.back_to_edit()
        self.assertEqual(self.ws.deliver_deferred(), set())
        self.assertEqual(self.fetch(epoch=4), [])
        self.assertEqual(self.ws.deferred("main"), [])
        self.assertEqual(bridge.read_text(self.ws.work_file("main", FIRST)), shared)

    def test_an_apply_without_a_change_keeps_the_shared_source_in_the_queue(self):
        for auto_sync in (False, True):
            with self.subTest(auto_sync=auto_sync):
                self.setUp()
                self.ws.config.update(auto_sync=auto_sync)
                self.open()
                operation = self.ws.queue_apply("main", FIRST, source="return 'shared'\n")["id"]
                self.play()
                self.assertEqual(self.ws.defer_apply("main", FIRST)["state"], "no_local_change")
                self.back_to_edit()
                self.assertEqual(self.ws.deliver_deferred(), set())
                job, = self.fetch(epoch=4)
                self.assertEqual((job["id"], job["source"]), (operation, "return 'shared'\n"))
                self.sources[FIRST] = job["source"]
                self.post("/changes", scripts=[self.script(FIRST)], epoch=4)
                self.ws.auto_sync()
                self.assertEqual(self.fetch(epoch=4), [])
                self.assertEqual(bridge.read_text(self.ws.work_file("main", FIRST)), job["source"])

    def packaged(self, path):
        """The same script and source, now under a package another place owns."""
        self.ws.config["package_owner"] = "hub"
        script = self.script
        return patch.object(self, "script", side_effect=lambda name: dict(script(name), metadata=dict(
            script(name)["metadata"], **({"package": {"root": "ReplicatedStorage/Kit"}} if name == path else {}))))

    def test_a_script_that_joined_a_package_during_play_is_not_written(self):
        self.open()
        packaged, kept = self.edit(FIRST), self.edit(SECOND)
        self.play()
        with self.packaged(FIRST):
            self.back_to_edit()
        self.assertEqual([job["id"] for job in self.fetch(epoch=4)], [kept])
        self.assertEqual(self.states(packaged), ["expired"])
        self.assertEqual(self.row(packaged)["result"]["delivery"], "not_delivered")
        self.assertIn("package", self.row(packaged)["result"]["error"])

    def test_a_script_that_joins_a_package_while_its_edit_is_queued_is_not_written(self):
        self.open()
        packaged, kept = self.edit(FIRST), self.edit(SECOND)
        with self.packaged(FIRST):
            self.post("/changes", scripts=[self.script(FIRST)])
        self.assertEqual(self.row(packaged)["result"]["delivery"], "not_delivered")
        self.assertEqual([job["id"] for job in self.fetch()], [kept])

    def test_a_bridge_that_reopens_with_another_package_rule_checks_the_queue_again(self):
        self.open()
        packaged = self.edit(FIRST)
        with self.packaged(FIRST):
            self.ws.config.pop("package_owner")
            self.post("/changes", scripts=[self.script(FIRST)])
            self.assertEqual(self.states(packaged), ["queued"])
            self.ws.config["package_owner"] = "hub"
            self.play()
            self.back_to_edit()
        self.assertEqual(self.states(packaged), ["expired"])

    def test_keeping_the_studio_version_ends_the_queued_edit(self):
        self.open()
        operation = self.edit(FIRST)
        self.ws.rebase("main", FIRST, keep="studio")
        self.assertEqual(self.fetch(), [])
        self.assertEqual(self.states(operation), ["expired"])

    def test_another_instance_with_the_same_path_is_not_the_target(self):
        self.open()
        operation = self.edit(FIRST)
        self.play()
        record = self.script
        with patch.object(self, "script", side_effect=lambda path: dict(record(path), metadata=dict(
                record(path)["metadata"], instance_id="replacement-" + path))):
            self.back_to_edit()
        self.assertEqual(self.states(operation), ["expired"])

    def test_a_file_held_meanwhile_stays_here(self):
        self.open()
        operation = self.edit(FIRST)
        with self.ws.connect() as connection:
            connection.execute("INSERT INTO leases VALUES('main',?,?)", (FIRST, time.time() + 1))
        self.play()
        self.back_to_edit()
        self.assertEqual(self.states(operation), ["expired"])

    def test_a_delivered_edit_becomes_uncertain_and_is_never_sent_again(self):
        self.open()
        operation = self.edit(FIRST)
        self.fetch()
        self.play()
        self.assertEqual(self.states(operation), ["uncertain"])
        self.back_to_edit()
        # The inventory of a later epoch still has the baseline: that write can no longer happen, and a new one may.
        self.assertEqual(self.states(operation), ["expired"])
        self.assertEqual(self.row(operation)["result"]["delivery"], "epoch_fenced")
        sent = []
        for _ in range(3):
            self.ws.auto_sync()
            sent += self.fetch(epoch=4)
        self.assertEqual([(job["id"] == operation, job["baseline"]) for job in sent], [(False, "return 1\n")])

    def test_a_delivered_edit_stays_uncertain_when_the_script_is_another_after_play(self):
        self.open()
        operation = self.edit(FIRST)
        self.fetch()
        self.play()
        self.sources[FIRST] = "return 'teammate'\n"
        self.back_to_edit()
        for _ in range(3):
            self.ws.auto_sync()
            self.assertEqual(self.fetch(epoch=4), [])
        self.assertEqual(self.states(operation), ["uncertain"])
        with self.ws.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM operations").fetchone()[0], 1)

    def test_another_session_or_a_silent_one_ends_the_queue(self):
        self.open()
        operation = self.edit(FIRST)
        with self.ws.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=heartbeat-3600")
        self.play()
        self.assertEqual(self.states(operation), ["expired"])
        self.back_to_edit()
        operation = self.edit(SECOND)
        self.post("/disconnect", epoch=4)
        self.assertEqual(self.states(operation), ["expired"])

    def test_a_save_during_play_is_sent_after_it(self):
        self.open()
        self.play()
        self.save(FIRST, "return 'during play'\n")
        self.ws.auto_sync()
        self.back_to_edit()
        self.ws.auto_sync()
        self.ws.auto_sync()
        self.assertEqual([job["source"] for job in self.fetch(epoch=4)], ["return 'during play'\n"])


if __name__ == "__main__":
    unittest.main()
