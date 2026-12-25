"""1.3.0 studio action=save, saved and close. A save is one request to Studio's own save tool, the read that
stands in for it writes nothing, and neither a timing check nor a close answer shows an instance edit saved.
Mocks only: nothing here saves, closes or reads a place."""

import copy
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import mcp, tool_texts


def status(edits):
    """What the core reads of the saved version, by the state of the script edits sent from here. Its timing
    check is true for everything but an edit newer than that version."""
    return {"place": "lobby", "latest_version": 9, "saved_seconds_ago": 30,
            "last_script_edit_seconds_ago": {"none": None, "pending": 10}.get(edits, 120),
            "safe_to_close": edits != "pending", "script_edits": edits, "note": f"script edits: {edits}"}


def read_once(state, edits):
    """The core's answer when Studio has no save tool: one read of the saved version. Only saved names it."""
    answer = {"place": "lobby", "state": state, "save_status": status(edits), "via": "autosave",
              "note": "StudioMCP has no save_place tool, so this call saved nothing."}
    if state == "saved":
        answer["version"] = 9
    return answer


class StudioCase(unittest.TestCase):
    def setUp(self):
        self.game = SimpleNamespace(root=Path("disposable"), place=lambda name=None: "lobby", cli=mock.Mock())
        self.enterContext(mock.patch.dict(mcp.LIVE_EDITS, clear=True))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))

    def edited(self, seconds_ago, place="lobby"):
        """An instance edit sent through this server that long ago."""
        mcp.LIVE_EDITS[(str(self.game.root), place)] = time.time() - seconds_ago

    def studio(self, answer, **arguments):
        self.game.cli.reset_mock()
        self.game.cli.return_value = answer
        result = mcp.tool_studio(self.game, arguments)
        self.game.cli.assert_called_once()  # one request to the core, whatever it answered
        return result


class SaveRequestTests(StudioCase):
    def save(self, answer, **arguments):
        return self.studio(answer, action="save", **arguments)

    def test_a_save_studio_made_is_passed_on_as_it_is(self):
        self.edited(10)  # Studio saved the whole place, so nothing is added about an instance edit
        made = ({"place": "lobby", "via": "studio-mcp", "state": "saved", "version": 12},
                {"place": "lobby", "via": "studio-mcp", "state": "nothing_new"},
                {"place": "lobby", "via": "file_menu", "state": "saved", "version": 12, "previous_version": 11})
        for answer in made:
            with self.subTest(answer=answer):
                self.assertEqual(self.save(dict(answer)), answer)
                self.game.cli.assert_called_once_with("studio-save", "--place", "lobby")

    def test_notes_go_with_the_one_request(self):
        saved = {"place": "lobby", "via": "studio-mcp", "state": "saved", "version": 12, "notesSaved": True}
        self.assertEqual(self.save(dict(saved), notes="Checkpoint"), saved)
        self.game.cli.assert_called_once_with("studio-save", "--place", "lobby", "--notes", "Checkpoint")

    def test_a_lost_answer_is_never_followed_by_a_second_request(self):
        lost = ({"place": "lobby", "via": "studio-mcp", "state": "unconfirmed", "message": "No reply",
                 "note": "Studio may have saved. Check the saved version before retrying. No second save was sent."},
                {"place": "lobby", "via": "file_menu", "state": "unconfirmed", "previous_version": 11,
                 "note": "Check Studio dialogs and the saved version before retrying. No second save was sent."})
        for answer in lost:
            with self.subTest(via=answer["via"]):
                self.assertEqual(self.save(dict(answer)), {**answer, "next": mcp.SAVE_NEXT["unconfirmed"]})
        for said in ("may have saved", "Do not ask again", "studio action=saved"):
            self.assertIn(said, mcp.SAVE_NEXT["unconfirmed"])

    def test_a_later_cloud_version_is_only_timing_evidence(self):
        self.edited(12)
        answer = {"place": "lobby", "state": "saved", "via": "studio-mcp", "version": 12,
                  "previous_version": 11, "receipt_confirmed": False, "proof": "cloud_version_after_script_edit"}
        result = self.save(dict(answer), notes="Checkpoint")
        self.game.cli.assert_called_once_with("studio-save", "--place", "lobby", "--notes", "Checkpoint")
        for key, value in answer.items():
            self.assertEqual(result[key], value)
        self.assertNotIn("notesSaved", result)
        self.assertNotIn("saved_content", result)
        self.assertIs(result["instance_edits_verified"], False)
        self.assertIs(result["safe_to_close"], False)
        self.assertIs(result["retryable"], False)
        self.assertEqual(set(result["instance_edits_from_this_server"]), {"last_seconds_ago"})
        for phrase in ("receipt is unconfirmed", "Do not ask again", "studio action=saved", "SHA-256"):
            self.assertIn(phrase, result["next"])

    def test_a_refusal_is_passed_on_and_not_asked_again(self):
        refused = (("needs_user_action", "Cannot verify that Play has stopped."), ("busy", "Studio is busy"),
                   ("failed", "Save failed"))
        for state, message in refused:
            with self.subTest(state=state):
                answer = {"place": "lobby", "via": "studio-mcp", "state": state, "message": message}
                self.assertEqual(self.save(dict(answer)), answer)
        not_open = {"place": "lobby", "via": "file_menu", "state": "not_open", "window": "Game"}
        self.assertEqual(self.save(dict(not_open)), not_open)

    def test_the_read_that_stands_in_for_a_save_says_it_wrote_nothing(self):
        waiting = mcp.SAVE_NEXT["waiting_for_autosave"]
        reads = (("saved", "saved", mcp.FOLLOWS_NEXT), ("unverified", "none", mcp.SAVE_NEXT["unverified"]),
                 ("waiting_for_autosave", "pending", waiting), ("waiting_for_autosave", "unsettled", waiting),
                 ("not_saved", "pending", waiting))
        for state, edits, following in reads:
            with self.subTest(state=state, script_edits=edits):
                result = self.save(read_once(state, edits))
                self.assertEqual(result, {**read_once(state, edits), "read_only": True, "next": following})
                # Only saved names a version at the top. The latest one seen stays in save_status.
                self.assertEqual(("version" in result, result["save_status"]["latest_version"]),
                                 (state == "saved", 9))
                self.game.cli.assert_called_once_with("studio-save", "--place", "lobby")
        self.assertIn("do not report the place as saved", mcp.SAVE_NEXT["unverified"])
        for said in ("This call saved nothing", "neither an instance edit nor the content of a file", "with paths"):
            self.assertIn(said, mcp.FOLLOWS_NEXT)

    def test_the_read_names_an_instance_edit_no_saved_version_is_shown_to_hold(self):
        self.edited(10)
        for state, edits in (("saved", "saved"), ("unverified", "none"), ("waiting_for_autosave", "pending")):
            with self.subTest(state=state):
                result = self.save(read_once(state, edits))
                edit = result["instance_edits_from_this_server"]
                self.assertIs(edit["pending_save"], True)
                self.assertTrue(10 <= edit["last_seconds_ago"] <= 12, edit)
                self.assertTrue(result["note"].startswith("An instance edit sent through this server"), result["note"])
                self.assertTrue(result["note"].endswith(read_once(state, edits)["note"]), result["note"])
                self.assertEqual((result["state"], result["read_only"]), (state, True))

    def test_an_instance_edit_the_saved_version_follows_adds_nothing(self):
        expected = {**read_once("saved", "saved"), "read_only": True, "next": mcp.FOLLOWS_NEXT}
        self.assertEqual(self.save(read_once("saved", "saved")), expected)
        self.edited(500)
        self.assertEqual(self.save(read_once("saved", "saved")), expected)
        self.edited(10)
        undated = read_once("saved", "saved")
        undated["save_status"]["saved_seconds_ago"] = None  # no age to compare the edit with
        self.assertNotIn("instance_edits_from_this_server", self.save(undated))

    def test_the_catalog_tells_a_save_from_the_read_of_the_saved_version(self):
        # studio-save takes no wait for the autosave, so save_place(autosave_wait=) is not reachable from here.
        self.assertEqual(set(mcp.TOOLS["studio"][2]),
                         {"place", "action", "notes", "paths", "targets", "version", "sha256", "reconnect",
                          "background", "job_id", "wait"})
        fields = mcp.TOOLS["studio"][2]
        self.assertEqual(fields["action"]["enum"], ["open", "save", "resolve_save", "saved", "close", "wait"])
        self.assertEqual(fields["background"]["type"], "boolean")
        self.assertEqual(fields["job_id"]["type"], "string")
        self.assertEqual((fields["wait"]["minimum"], fields["wait"]["maximum"]), (0, 50))
        for phrase in ("An unconfirmed answer may have saved: do not ask again", "never publishes", "job_id",
                       "safe_to_close proves no saved place when it is unsettled or none"):
            self.assertIn(phrase, mcp.TOOLS["studio"][1])
        said = tool_texts.TEXTS["studio"]
        self.assertIn(f"takes more than {mcp.CALL_SECONDS} s", said)
        for phrase in ("save asks Studio's own save tool (save_place) once in a verified Edit session and never "
                       "waits for the autosave", "An unconfirmed answer may have saved: do not ask again",
                       "(via=autosave, read_only=true), which writes nothing, never waits and takes over no session",
                       "unverified that no such edit is on record (not a success)",
                       "safe_to_close proves no saved place when it is unsettled or none",
                       "shows neither an instance edit nor the content of a file",
                       "instance_edits_from_this_server", "receipt_confirmed=false",
                       "proof=cloud_version_after_script_edit", "SHA-256 proof of scripts only",
                       "background=true", "action=wait", "job_id"):
            self.assertIn(phrase, said)

    def test_action_specific_options_are_checked_before_starting_work(self):
        invalid = (
            {"action": "save", "background": True}, {"action": "saved", "background": False},
            {"action": "save", "reconnect": True}, {"action": "open", "reconnect": True},
            {"action": "close", "reconnect": 1, "background": True}, {"action": "open", "background": 1},
            {"action": "open", "notes": "wrong action"}, {"action": "save", "notes": 1},
            {"action": "open", "paths": ["A.luau"], "background": True},
            {"action": "save", "targets": []}, {"action": "close", "targets": []}, {"targets": []},
            {"action": "wait", "job_id": "job", "targets": []},
            {"action": "close", "version": 1}, {"action": "close", "job_id": "job"},
            {"action": "save", "wait": 0}, {"action": "wait"}, {"action": "wait", "job_id": " "},
            {"action": "wait", "job_id": "job", "reconnect": True},
            {"action": "wait", "job_id": "job", "background": True},
            {"action": "wait", "job_id": "job", "paths": ["A.luau"]},
            {"action": "wait", "job_id": "job", "wait": True},
            {"action": "wait", "job_id": "job", "wait": 51},
        )
        with mock.patch.object(mcp.mcp_jobs, "start") as start, mock.patch.object(mcp, "studio_locked") as run:
            for args in invalid:
                with self.subTest(args=args), self.assertRaises((mcp.ToolError, ValueError)):
                    mcp.tool_studio(self.game, args)
            start.assert_not_called()
            run.assert_not_called()
        self.game.cli.assert_not_called()


class SavedQueryTests(StudioCase):
    def test_hash_answer_must_match_the_selected_place_and_version(self):
        reply = {"place": "lobby", "version": 12, "ok": True, "scripts": [{"path": "A.luau", "contained": True}]}
        for invalid in ({"version": 13}, {"place": "other"}, {"version": True},
                        {"scripts": [{"path": "A.luau", "version": 13, "contained": True}]}):
            with self.subTest(invalid=invalid):
                self.game.cli.reset_mock()
                self.game.cli.return_value = {**reply, **invalid}
                with self.assertRaisesRegex(mcp.ToolError, "nothing is proven"):
                    mcp.tool_studio(self.game, {"action": "saved", "paths": ["A.luau"], "version": 12})
                self.game.cli.assert_called_once_with("studio-saved", "--place", "lobby", "--path=A.luau",
                                                      "--version", 12)

    def saved(self, answer):
        result = self.studio(answer, action="saved")
        self.game.cli.assert_called_once_with("studio-saved", "--place", "lobby")  # a query: Studio is asked nothing
        return result

    def test_the_query_says_what_was_compared(self):
        self.assertEqual(set(mcp.SAVED_NEXT), {"saved", "pending", "unsettled", "none"})
        for edits, following in mcp.SAVED_NEXT.items():
            with self.subTest(script_edits=edits):
                self.assertEqual(self.saved(status(edits)), {**status(edits), "next": following})
        said = (("saved", "Times only"), ("saved", "No instance edit is shown by it"),
                ("pending", "Do not report the place as saved"), ("unsettled", "safe_to_close does not count it"),
                ("none", "safe_to_close does not show a saved place"))
        for edits, phrase in said:
            with self.subTest(script_edits=edits, phrase=phrase):
                self.assertIn(phrase, mcp.SAVED_NEXT[edits])

    def test_an_answer_that_does_not_say_what_it_compared_is_passed_on(self):
        unnamed = ({"place": "lobby", "latest_version": 9, "safe_to_close": True},
                   {**status("saved"), "script_edits": "later"}, {**status("saved"), "script_edits": ["saved"]},
                   {**status("saved"), "script_edits": None})
        for answer in unnamed:
            with self.subTest(answer=answer):
                self.assertEqual(self.saved(dict(answer)), answer)

    def test_a_version_that_follows_the_script_edits_does_not_cover_an_instance_edit(self):
        self.edited(10)
        result = self.saved(status("saved"))
        self.assertIs(result["safe_to_close"], True)  # the core's timing check of script edits, as it came
        self.assertIs(result["instance_edits_from_this_server"]["pending_save"], True)
        self.assertEqual(result["next"], mcp.SAVED_NEXT["saved"])
        self.assertTrue(result["note"].startswith("An instance edit sent through this server"), result["note"])
        self.assertIn("safe_to_close counts script edits only", result["note"])


class CloseAnswerTests(StudioCase):
    CLOSED = {"place": "lobby", "pids": [4242], "state": "closed", "latest_version": 9}

    def close(self, answer, **arguments):
        result = self.studio(answer, action="close", **arguments)
        self.game.cli.assert_called_once_with("studio-close", "--place", "lobby")
        return result

    def test_a_close_is_one_request_and_its_answer_is_passed_on(self):
        unproven = {"place": "lobby", "pids": [4242], "state": "not_saved", "save_status": status("none"),
                    "note": "Not closed: nothing proves this place is saved."}
        unsaved = {"place": "lobby", "pids": [4242], "state": "not_saved", "save": read_once("not_saved", "pending"),
                   "note": "Save not confirmed. Inspect the saved version and Studio before retrying."}
        answers = (self.CLOSED, {"place": "lobby", "state": "not_open"}, unproven, unsaved,
                   {"place": "lobby", "pids": [4242], "state": "still_open", "note": "Studio session changed."})
        self.edited(10, place="other")
        for answer in answers:
            with self.subTest(state=answer["state"]):
                self.assertEqual(self.close(copy.deepcopy(answer)), answer)

    def test_a_close_names_an_instance_edit_that_its_answer_does_not_cover(self):
        self.edited(10)
        result = self.close(copy.deepcopy(self.CLOSED))
        edit, following = result.pop("instance_edits_from_this_server"), result.pop("next")
        self.assertEqual(result, self.CLOSED)
        self.assertEqual(set(edit), {"last_seconds_ago"})  # no claim either way: the answer dates no saved version
        self.assertTrue(10 <= edit["last_seconds_ago"] <= 12, edit)
        for said in ("shows nothing about the instance edit", "studio action=saved"):
            self.assertIn(said, following)
        # An answer that closed nothing is left to say why.
        for state in ("not_saved", "still_open", "not_open"):
            with self.subTest(state=state):
                answer = {"place": "lobby", "state": state}
                self.assertEqual(self.close(dict(answer)), answer)

    def test_close_preserves_observed_version_without_confirming_a_receipt(self):
        save = {"state": "unconfirmed", "observed_version": 12, "proof": "cloud_version_after_script_edit",
                "receipt_confirmed": False, "via": "studio-mcp"}
        with mock.patch.object(mcp, "tool_connect") as connect:
            result = self.close({"state": "not_saved", "save": save}, reconnect=True)
        self.assertFalse(result["reconnected"])
        nested = result["studio"]["save"]
        self.assertEqual(nested["observed_version"], 12)
        self.assertFalse(nested["instance_edits_verified"])
        self.assertFalse(nested["safe_to_close"])
        self.assertIn("Do not ask again", nested["next"])
        connect.assert_not_called()

    def test_reconnect_needs_more_than_safe_to_close(self):
        closed = {"place": "lobby", "state": "closed"}
        failed = ("unverified", "waiting_for_autosave", "not_saved", "unconfirmed", "failed", "needs_user_action")
        allowed = (closed, {"place": "lobby", "state": "not_open"}, {**closed, "save_status": status("saved")},
                   {**closed, "save_status": {"safe_to_close": True}}, {**closed, "save": {"state": "saved"}},
                   {**closed, "save": {"state": "nothing_new"}, "save_status": status("none")})
        refused = ({**closed, "save_status": status("unsettled")}, {**closed, "save_status": status("pending")},
                   {**closed, "save_status": {"safe_to_close": True, "script_edits": "pending"}},
                   {**closed, "save_status": status("none")}, {**closed, "save_status": {"script_edits": "saved"}},
                   {**closed, "save_status": None}, *({**closed, "save": {"state": state}} for state in failed),
                   {"place": "lobby", "state": "not_saved"}, {"place": "lobby", "state": "still_open"},
                   {**closed, "save": {"state": "saved", "receipt_confirmed": False,
                                      "proof": "cloud_version_after_script_edit"}, "save_status": status("none")},
                   {**closed, "place": "other"}, {**closed, "error": "lost"}, None)
        for answer in allowed:
            with self.subTest(allowed=answer):
                self.assertIs(mcp.studio_closed(answer, "lobby"), True)
        for answer in refused:
            with self.subTest(refused=answer):
                self.assertIs(mcp.studio_closed(answer, "lobby"), False)

    def test_a_close_that_leaves_doubt_reconnects_nothing(self):
        doubtful = {**self.CLOSED, "save_status": status("unsettled")}
        with (mock.patch.object(mcp, "tool_connect", return_value={"connected": True}) as connect,
              mock.patch.object(mcp.edit_owner, "read", return_value=mcp.edit_owner.View("closed"))):
            result = self.close(copy.deepcopy(doubtful), reconnect=True)
            self.assertEqual((result["studio"], result["reconnected"]), (doubtful, False))
            self.assertIn("Observer reconnect skipped", result["note"])
            connect.assert_not_called()
            result = self.close(copy.deepcopy(self.CLOSED), reconnect=True)
            self.assertIs(result["reconnected"], True)
            connect.assert_called_once_with(self.game, {"place": "lobby"})


if __name__ == "__main__":
    unittest.main()
