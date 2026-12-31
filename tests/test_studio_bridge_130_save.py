"""A save that Studio makes, or that only the Team Create autosave can make. The clock, StudioMCP and the cloud
are simulated."""
from datetime import datetime, timezone
import json
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import test_studio_bridge_130_reply as replies
import test_workflow as fixtures
from studioworkflow import studio

STUDIO_MCP = studio.StudioMCP
OPEN = dict(replies.ROW, placeId=1)  # the fixture's main place


class Clock:
    """Stands in for the time module inside studio: a sleep only moves the clock."""

    def __init__(self):
        self.now = time.time()
        self.sleeps = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def __getattr__(self, name):
        return getattr(time, name)


class AutosaveCase(unittest.TestCase):
    post = fixtures.WorkflowTest.post
    record = fixtures.WorkflowTest.record
    snapshot = fixtures.WorkflowTest.snapshot
    local = fixtures.WorkflowTest.local

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.clock = Clock()
        self.saved = [(7, self.clock.now - 3600)]  # (version, created) per cloud reply; the last one repeats
        self.requests = []
        self.methods = []
        self.events = []
        self.enterContext(mock.patch.object(studio, "time", self.clock))
        self.enterContext(mock.patch.object(studio.platform, "system", return_value="Windows"))
        self.command = self.enterContext(mock.patch.object(studio, "studio_mcp_command", return_value=None))
        self.client = self.enterContext(mock.patch.object(studio, "StudioMCP"))
        self.launch = self.enterContext(mock.patch.object(studio, "_launch_place"))
        self.enterContext(mock.patch.object(studio.packages, "read_key", return_value="key"))
        self.enterContext(mock.patch.object(studio.packages, "call", side_effect=self.cloud))

    def cloud(self, request):
        self.requests.append(request.full_url)
        self.methods.append(request.get_method())
        version, created = self.saved[min(len(self.requests), len(self.saved)) - 1]
        stamp = datetime.fromtimestamp(created, timezone.utc).isoformat().replace("+00:00", "Z")
        return {"assetVersions": [{"path": f"assets/1/versions/{version}", "createTime": stamp}]}

    def queue(self):
        """One script edit sent from here that the place has not received yet."""
        self.snapshot()
        self.local("return 2\n")
        self.workspace.queue_apply("main", self.path)

    def edit(self):
        """One script edit that the place applied. The clock is left five seconds after it."""
        self.queue()
        job = self.post("/heartbeat")["operations"][0]
        self.post("/changes", scripts=[self.record(job["source"])])
        self.post("/operation/result", id=job["id"], outcome="applied")
        with self.workspace.connect() as connection:
            applied = connection.execute("SELECT max(completed_at) FROM operations WHERE state='applied'").fetchone()[0]
        self.clock.now = applied + 5
        return applied

    def open_studio(self, rows, state=replies.EDIT, tools=replies.TOOLS[:2], fail=None, saved=None):
        """StudioMCP answers with these sessions; by default its catalog has no save_place."""
        self.saves = []

        def request(method, params):
            if method == "tools/list":
                return {"tools": [dict(tool) for tool in tools]}
            if fail is not None:
                raise fail
            if params["name"] == "list_roblox_studios":
                return replies.text(json.dumps({"studios": rows}))
            if params["name"] == "save_place":
                self.saves.append(params["arguments"])
                if isinstance(saved, Exception):
                    raise saved
                return replies.text(json.dumps(saved))
            self.assertEqual(params["name"], "get_studio_state")
            return replies.text(state)

        client = STUDIO_MCP.__new__(STUDIO_MCP)
        client.request = request
        self.command.return_value = ["mcp"]
        self.client.return_value.__enter__.return_value = client

    def save(self, **options):
        return studio.save_place(self.workspace, "main", progress=self.events.append, **options)

    def phases(self):
        phases = [event["phase"] for event in self.events]
        return [phase for index, phase in enumerate(phases) if index == 0 or phase != phases[index - 1]]

    def footprint(self):
        with self.workspace.connect() as connection:
            return [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("operations", "events", "leases", "autosync", "file_bases")]


class AutosaveFallbackTest(AutosaveCase):
    def test_an_edit_newer_than_the_saved_version_answers_waiting_at_once(self):
        applied = self.edit()
        self.saved = [(7, applied - 600)]
        before = self.footprint()
        result = self.save()
        self.assertEqual((result["place"], result["via"], result["state"]), ("main", "autosave", "waiting_for_autosave"))
        self.assertNotIn("version", result)
        status = result["save_status"]
        self.assertEqual((status["safe_to_close"], status["script_edits"], status["latest_version"],
                          status["last_script_edit_seconds_ago"]), (False, "pending", 7, 5))
        # The version listed is the previous one: it was saved before the edit, not after it.
        self.assertGreater(status["saved_seconds_ago"], status["last_script_edit_seconds_ago"])
        self.assertIn("StudioMCP not found, so this call saved nothing and did not wait", result["note"])
        self.assertIn("studio-saved", result["note"])
        self.assertIn("Version 7 is only the latest one seen", result["note"])
        self.assertEqual((self.clock.sleeps, len(self.requests), self.methods), ([], 1, ["GET"]))
        self.assertIn("/assets/1/versions", self.requests[0])
        self.assertEqual(self.phases()[-2:], ["checking_saved_version", result["state"]])
        self.assertFalse(any("timeout_seconds" in event for event in self.events))
        # Read-only: no Studio was started or asked, and the index is as it was.
        self.assertEqual(self.footprint(), before)
        self.client.assert_not_called()
        self.launch.assert_not_called()
        # Only autosave_wait asks for the long wait: zero or a save wait alone still answers at once.
        for options in ({"autosave_wait": 0}, {"wait": 600}):
            with self.subTest(options=options):
                self.assertEqual(self.save(**options)["state"], "waiting_for_autosave")
        self.assertEqual(self.clock.sleeps, [])

    def test_a_saved_version_newer_than_the_last_edit_is_saved_without_waiting(self):
        applied = self.edit()
        self.saved = [(8, applied + 2)]
        result = self.save()
        self.assertEqual((result["state"], result["version"], result["via"]), ("saved", 8, "autosave"))
        # The proof: the version reported is the latest one and it was saved after the edit.
        status = result["save_status"]
        self.assertEqual((status["safe_to_close"], status["script_edits"], status["latest_version"]),
                         (True, "saved", result["version"]))
        self.assertLess(status["saved_seconds_ago"], status["last_script_edit_seconds_ago"])
        self.assertEqual(result["note"], "StudioMCP not found, so this call saved nothing: the saved version "
                                         "already follows the last script edit sent from here. It says nothing "
                                         "of instance changes.")
        self.assertEqual((self.clock.sleeps, len(self.requests)), ([], 1))
        self.assertEqual(self.phases()[-1], "saved")

    def test_a_version_saved_at_the_instant_of_the_edit_is_not_proof(self):
        instant = float(int(self.edit()))
        with self.workspace.connect() as connection:
            connection.execute("UPDATE operations SET completed_at=?", (instant,))
        self.clock.now = instant + 5
        self.saved = [(7, instant)]
        result = self.save()
        self.assertEqual(result["state"], "waiting_for_autosave")
        self.assertNotIn("version", result)
        self.saved = [(8, instant + 1)]
        result = self.save()
        self.assertEqual((result["state"], result["version"]), ("saved", 8))
        self.assertEqual(self.clock.sleeps, [])

    def test_an_explicit_autosave_wait_blocks_until_the_version_arrives(self):
        applied = self.edit()
        self.saved = [(7, applied - 600), (7, applied - 600), (8, applied + 20)]
        result = self.save(autosave_wait=300)
        self.assertEqual((result["state"], result["version"]), ("saved", 8))
        self.assertEqual(result["note"], "StudioMCP not found. Waited for the Team Create autosave instead.")
        self.assertEqual((self.clock.sleeps, len(self.requests)), ([15, 15], 3))
        waiting = next(event for event in self.events if event["phase"] == "waiting_for_autosave")
        self.assertEqual(waiting["timeout_seconds"], 300)

    def test_an_explicit_wait_that_runs_out_is_not_saved(self):
        applied = self.edit()
        self.saved = [(7, applied - 600)]
        result = self.save(autosave_wait=40)
        # Version 7 stays where it was read, as the latest one seen: the answer names no saved version.
        self.assertEqual((result["state"], result["save_status"]["latest_version"]), ("not_saved", 7))
        self.assertNotIn("version", result)
        self.assertEqual(result["note"], "StudioMCP not found. Waited for the Team Create autosave instead. Version 7 "
                                         "is only the latest one seen: it does not follow the last script edit sent "
                                         "from here.")
        self.assertEqual((len(self.clock.sleeps), sum(self.clock.sleeps)), (3, 40))
        self.assertEqual(self.phases()[-2:], ["waiting_for_autosave", "not_saved"])

    def test_no_script_edit_on_record_is_unverified_and_never_saved(self):
        before = self.footprint()
        for options in ({}, {"autosave_wait": 300}):
            with self.subTest(options=options):
                result = self.save(**options)
                self.assertEqual((result["state"], result["via"]), ("unverified", "autosave"))
                self.assertNotIn("version", result)
                status = result["save_status"]
                # The timing check has nothing to compare and still passes: it is not what the answer rests on.
                self.assertEqual((status["script_edits"], status["safe_to_close"], status["last_script_edit_seconds_ago"],
                                  status["latest_version"]), ("none", True, None, 7))
                self.assertIn("StudioMCP not found, so this call saved nothing. No script edit sent from here is on "
                              "record", result["note"])
                self.assertIn("instance changes", result["note"])
                self.assertEqual(self.phases()[-1], "unverified")
        # With nothing to wait for, the explicit wait does not block either.
        self.assertEqual((self.clock.sleeps, self.methods, self.footprint()), ([], ["GET", "GET"], before))

    def test_an_edit_the_place_has_not_confirmed_is_never_saved(self):
        self.queue()
        result = self.save()
        status = result["save_status"]
        # No applied edit exists yet, so the timing check alone would have called this saved.
        self.assertEqual((result["state"], status["script_edits"], status["safe_to_close"]),
                         ("waiting_for_autosave", "unsettled", True))
        self.assertNotIn("version", result)
        self.assertIn("still queued or unconfirmed in the place", result["note"])
        self.assertEqual(self.clock.sleeps, [])
        result = self.save(autosave_wait=40)
        self.assertEqual((result["state"], sum(self.clock.sleeps)), ("not_saved", 40))
        self.assertNotIn("version", result)
        self.assertIn("still queued or unconfirmed in the place", result["note"])

    def test_a_studio_in_edit_with_save_place_saves_once_and_never_waits(self):
        self.edit()  # newer than the saved version, so an autosave fallback would have had something to wait for
        replies_and_states = (({"status": "Saved", "version": 9}, "saved"), ({"status": "NotNeeded"}, "nothing_new"),
                              (TimeoutError("lost"), "unconfirmed"), ({"status": "unexpected"}, "unconfirmed"))
        for reply, expected in replies_and_states:
            for options in ({}, {"autosave_wait": 300}, {"wait": 600}):
                with self.subTest(reply=reply, options=options):
                    self.events.clear()
                    # A lost answer blocks the next save, and each case is the first one.
                    (self.workspace.state / "studio-main.state.json").unlink(missing_ok=True)
                    self.open_studio([OPEN], tools=replies.TOOLS, saved=reply)
                    result = self.save(**options)
                    self.assertEqual((result["state"], result["via"]), (expected, "studio-mcp"))
                    self.assertEqual(self.saves, [{"studio_id": OPEN["id"]}])
                    self.assertNotIn("save_status", result)
                    self.assertEqual(self.phases()[-2:], ["saving", expected])
                    self.assertNotIn("waiting_for_autosave", self.phases())
        # Studio's answer was final each time: the saved version was never read and nothing waited.
        self.assertEqual((self.requests, self.clock.sleeps), ([], []))

    def test_a_close_still_waits_five_minutes_for_the_autosave(self):
        access = SimpleNamespace(tools={}, verify=lambda before_save=None: {"id": "studio-1"})
        selection = SimpleNamespace(access=access, verify=mock.Mock())
        with mock.patch.object(studio, "wait_for_autosave", return_value={"place": "main", "state": "not_saved"}) as wait:
            result = self.save(_selection=selection)
        wait.assert_called_once_with(self.workspace, "main", 300)
        self.assertEqual((result["state"], result["note"]), (
            "not_saved", "StudioMCP has no save_place tool. Waited for the Team Create autosave instead."))
        # As before, a longer save wait lengthens it and a shorter one does not shorten it.
        for seconds, expected in ((600, 600), (3, 300)):
            with self.subTest(wait=seconds), mock.patch.object(
                    studio, "wait_for_autosave", return_value={"place": "main", "state": "not_saved"}) as wait:
                self.save(_selection=selection, wait=seconds)
                wait.assert_called_once_with(self.workspace, "main", expected)

    def test_a_studio_without_a_save_tool_answers_waiting_too(self):
        applied = self.edit()
        self.saved = [(7, applied - 600)]
        self.open_studio([OPEN])
        result = self.save()
        self.assertEqual(result["state"], "waiting_for_autosave")
        self.assertIn("StudioMCP has no save_place tool, so this call saved nothing", result["note"])
        self.assertEqual((self.clock.sleeps, len(self.requests)), ([], 1))

    def test_another_place_play_or_an_unreadable_studio_is_not_a_wait(self):
        twice = [OPEN, dict(OPEN, id="studio-2")]
        cases = (("not_open", dict(rows=[])),
                 ("not_open", dict(rows=[dict(OPEN, placeId=9)])),
                 ("busy", dict(rows=[dict(OPEN, mode="Play")], state=replies.PLAY)),
                 ("needs_user_action", dict(rows=twice)),
                 ("needs_user_action", dict(rows=[OPEN], state="Studio is busy")),
                 ("needs_user_action", dict(rows=[OPEN], fail=TimeoutError("no answer"))))
        self.edit()
        for expected, studio_state in cases:
            with self.subTest(expected=expected, studio=studio_state):
                self.open_studio(**studio_state)
                result = self.save(autosave_wait=300)
                self.assertEqual((result["state"], result["via"]), (expected, "studio-mcp"))
                self.assertNotIn("save_status", result)
        # None of them looked for an autosave or waited for one.
        self.assertEqual((self.requests, self.clock.sleeps), ([], []))

    def test_a_cloud_error_is_an_error_and_never_a_wait(self):
        self.edit()
        for name, error in (("call", RuntimeError("Roblox Assets API returned 403: denied")),
                            ("read_key", ValueError("API key file not found"))):
            with self.subTest(name=name):
                self.events.clear()
                with mock.patch.object(studio.packages, name, side_effect=error), \
                        self.assertRaises(type(error)) as caught:
                    self.save()
                self.assertIs(caught.exception, error)
                self.assertEqual(self.phases()[-1], "checking_saved_version")
        self.assertEqual(self.clock.sleeps, [])

    def test_the_autosave_wait_must_be_finite_and_not_negative(self):
        for value in (-1, float("inf"), float("nan")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "autosave wait"):
                self.save(autosave_wait=value)
        self.assertEqual((self.requests, self.events), ([], []))

    def test_on_macos_a_missing_studio_mcp_still_needs_the_user(self):
        with mock.patch.object(studio.platform, "system", return_value="Darwin"):
            result = self.save(autosave_wait=300)
        self.assertEqual(result["state"], "needs_user_action")
        self.assertEqual((self.requests, self.clock.sleeps), ([], []))


if __name__ == "__main__":
    unittest.main()
