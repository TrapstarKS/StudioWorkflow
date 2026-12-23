"""Studio took an edit and left without saving the place. Its next session shows the text from before that edit."""

import unittest

import test_bridge_live as fixtures
from studioworkflow import bridge

OLD, EDIT, NEWER = "return 1\n", "return 2\n", "return 3\n"


class UnsavedPlace(fixtures.LiveCase):
    def setUp(self):
        super().setUp()
        self.open(self.record(OLD))

    def text(self):
        return bridge.read_text(self.ws.work_file("main", self.path))

    def deliver(self, source):
        self.local(source)
        self.ws.queue_apply("main", self.path)
        job, = self.post("/heartbeat")["operations"]
        self.confirm(job)
        self.assertEqual(self.text(), source)

    def crash(self):
        with self.ws.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=heartbeat-1000")

    def reopen(self, source, session="plugin-b"):
        self.session = session
        self.open(self.record(source))

    def sent(self, *saved):
        for later in (0, 60):  # the first look only takes note of the file
            self.ws.auto_sync(now=bridge.time.time() + later, only={("main", path) for path in saved})
        return [job["source"] for job in self.post("/heartbeat")["operations"]]

    def issues(self):
        return self.info()["sync_issues"]

    def test_after_a_crash_the_edit_stays_in_the_file_and_is_sent_again(self):
        for edits in ([EDIT], [EDIT, NEWER]):
            with self.subTest(edits=edits):
                self.setUp()
                for edit in edits:
                    self.deliver(edit)
                self.crash()
                self.reopen(OLD)
                self.assertEqual(self.text(), edits[-1])
                self.assertEqual(self.sent(), edits[-1:])
                self.assertEqual(self.issues(), [])

    def test_a_place_closed_without_saving_does_not_get_the_edit_back_by_itself(self):
        self.deliver(EDIT)
        self.post("/disconnect")
        self.reopen(OLD)
        self.assertEqual(self.text(), EDIT)
        self.assertEqual(self.sent(), [])
        issue, = self.issues()
        self.assertIn("without saving", issue["detail"])
        self.assertEqual(issue.get("hint"), f"apply --place main --path {self.path}")
        self.ws.auto_sync()  # nothing changed, so it says the same
        self.assertEqual(self.issues(), [issue])

    def test_the_edit_that_waits_is_sent_or_dropped_when_asked(self):
        for keep in ("local", "studio"):
            with self.subTest(keep=keep):
                self.setUp()
                self.deliver(EDIT)
                self.post("/disconnect")
                self.reopen(OLD)
                self.ws.auto_sync()
                if keep == "local":
                    self.ws.queue_apply("main", self.path)
                    job, = self.post("/heartbeat")["operations"]
                    self.assertEqual((job["baseline"], job["source"]), (OLD, EDIT))
                    self.confirm(job)
                else:
                    self.ws.rebase("main", self.path, keep="studio")
                    self.assertEqual(self.text(), OLD)
                self.ws.auto_sync()
                self.assertEqual((self.sent(), self.issues()), ([], []))

    def test_a_new_save_of_the_file_goes_as_any_other(self):
        self.deliver(EDIT)
        self.post("/disconnect")
        self.reopen(OLD)
        self.ws.auto_sync()
        self.local(NEWER)
        self.assertEqual(self.sent(self.path), [NEWER])
        self.assertEqual(self.issues(), [])

    def test_a_file_saved_again_after_studio_left_is_sent_whole(self):
        for leave in (self.crash, lambda: self.post("/disconnect")):
            with self.subTest(crash=leave == self.crash):
                self.setUp()
                self.deliver(EDIT)
                leave()
                self.local(EDIT + NEWER)
                self.reopen(OLD)
                self.assertEqual(self.sent(self.path), [EDIT + NEWER])
                self.assertEqual((self.text(), self.issues()), (EDIT + NEWER, []))

    def test_a_held_file_stays_held_and_a_rebase_does_not_undo_the_edit(self):
        self.deliver(EDIT)
        self.ws.checkout("main", self.path)
        self.local("-- mine\n" + EDIT)
        self.crash()
        self.reopen(OLD)
        self.assertEqual(self.sent(self.path), [])
        self.assertEqual(self.ws.rebase("main", self.path)["action"], "keep_local")
        self.assertEqual(self.text(), "-- mine\n" + EDIT)
        self.ws.queue_apply("main", self.path)
        job, = self.post("/heartbeat")["operations"]
        self.assertEqual((job["baseline"], job["source"]), (OLD, "-- mine\n" + EDIT))

    def test_the_file_still_follows_what_was_changed_in_the_place(self):
        self.deliver(EDIT)
        self.post("/changes", scripts=[self.record(OLD)])  # undone in the same session
        self.assertEqual(self.text(), OLD)
        self.crash()
        self.reopen("return 'someone else'\n")
        self.assertEqual(self.text(), "return 'someone else'\n")
        self.deliver(EDIT)
        self.crash()
        self.reopen("return 'someone else, again'\n", "plugin-d")
        self.assertEqual(self.text(), "return 'someone else, again'\n")
        self.post("/changes", scripts=[self.record(NEWER)])  # typed in Studio, never here
        self.crash()
        self.reopen("return 'someone else'\n", "plugin-c")
        self.assertEqual(self.text(), "return 'someone else'\n")

    def test_an_edit_undone_in_the_open_studio_stays_undone_after_a_new_inventory(self):
        for leave in (self.crash, lambda: self.post("/disconnect")):
            with self.subTest(crash=leave == self.crash):
                self.setUp()
                self.deliver(EDIT)
                leave()
                self.reopen(EDIT)  # it was saved
                self.open(self.record(OLD))  # the same Studio, after changes that nobody reported
                self.assertEqual(self.text(), OLD)
                self.assertEqual((self.sent(), self.issues()), ([], []))

    def test_team_create_keeps_edits_by_itself_so_an_older_text_is_a_decision(self):
        self.session = "tc2a1234-s1"
        self.crash()
        self.open(self.record(OLD))
        self.deliver(EDIT)
        self.crash()
        self.reopen(OLD, "tc2a1234-s2")
        self.assertEqual((self.text(), self.sent()), (EDIT, []))
        self.assertEqual(len(self.issues()), 1)

    def test_a_long_history_is_not_read_for_each_file(self):
        self.deliver(EDIT)
        self.deliver(NEWER)
        self.crash()
        asked = []
        with self.ws.connect() as connection:
            session = connection.execute("SELECT session FROM sessions").fetchone()[0]
            connection.set_trace_callback(asked.append)
            self.assertTrue(self.ws._edit_never_saved(connection, "main", session + "-next", self.record(OLD), NEWER))
            connection.set_trace_callback(None)
            plans = [row[3] for query in asked for row in connection.execute("EXPLAIN QUERY PLAN " + query)]
        self.assertEqual(len(asked), 2)
        self.assertFalse([plan for plan in plans if plan.startswith("SCAN") and "VIRTUAL" not in plan], plans)


if __name__ == "__main__":
    unittest.main()
