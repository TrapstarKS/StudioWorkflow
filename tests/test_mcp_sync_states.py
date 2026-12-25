"""1.3.0 wait_synced answers about files that no save sends, an inventory that is not current, an answer cut
short, a replaced script, a locked index and a held dependent, with the Studio answers that go with them. The
save, saved and close answers are in test_mcp_save. Disposable folders and mocks only."""

import itertools
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import bridge, mcp, tool_texts

from test_mcp_130 import call
from test_mcp_integrity import CURRENT, OFFLINE, PAUSE, READY, REBASE, STALE, Place, SyncCase, edited, sha


ABSENT = {"state": "absent", "age_seconds": None}
REFRESHING = {"state": "refreshing", "reason": "Receiving and activating the Studio inventory"}
PLAYING = {"state": "play", "reason": "Studio is playing. Return to Edit mode"}
RESTART = {"state": "restart_required", "reason": "Restart Studio to load the required observer protocol"}
SEEN = mcp.LAST_SEEN_NOTE.format(state="stale", age="140 s old")
TEXT = "return 1\n"
CONFIG = {"version": 1, "installation_id": "0123456789abcdef", "minimum_observer_protocol": 1, "port": 8647,
          "heartbeat_timeout_seconds": 20}
# What the bridge lists beside an edit: files that no save sends.
UNSENT = {"Ahead.luau": "place_ahead", "Gone.luau": "deleted_in_studio", "New.luau": "local_only",
          "Unbased.luau": "unbased"}
ROWS = [edited(path, state) for path, state in UNSENT.items()]


def states(result):
    return {item["path"]: item["state"] for item in result["files"]}


class StateCase(SyncCase):
    def arrives(self, game, **state):
        """After the first pause the place answers with this state."""
        def change(*spent):
            for field, value in state.items():
                setattr(game, field, value)

        self.pauses.side_effect = change


class UnsentStateTests(StateCase):
    def test_a_write_on_its_way_is_not_answered_as_place_ahead(self):
        # Once Studio answers a write its base moves first, so the file reads as place_ahead until the place is seen.
        row = {"path": "A.luau", "state": "place_ahead", "local_hash": sha(TEXT)}
        unseen = {"state": "applied", "observed": 0, "requested_sha256": sha(TEXT), "result": {}}
        result = self.wait(self.place(changes=[row], operations={"A.luau": unseen}), path="A.luau", timeout=0)
        self.assertEqual((result["state"], result["operation"], result["change"]),
                         ("pending", "op:A.luau", "place_ahead"))
        self.pauses.assert_not_called()
        game = self.place(changes=[row], operations={"A.luau": unseen})
        seen = {**unseen, "observed": 1, "current_identity_matches": True, "source_matches_requested": True}
        self.arrives(game, changes=[], operations={"A.luau": seen})
        result = self.wait(game, path="A.luau", timeout=30)
        self.assertEqual((result["state"], result["local_matches_place"]), ("applied", True))
        self.pauses.assert_called_once()

    def test_a_write_the_place_no_longer_holds_does_not_delay_place_ahead(self):
        row = {"path": "A.luau", "state": "place_ahead", "local_hash": sha(TEXT)}
        answered = {"state": "applied", "observed": 1, "result": {}}
        # The place moved on after that write, or the write was of an older save.
        earlier = ({**answered, "requested_sha256": sha(TEXT), "source_matches_requested": False},
                   {**answered, "requested_sha256": sha("return 0\n"), "source_matches_requested": True})
        for operation in earlier:
            with self.subTest(operation=operation):
                game = self.place(changes=[row], operations={"A.luau": operation})
                result = self.wait(game, path="A.luau", timeout=30)
                self.assertEqual(result, {"path": "A.luau", "state": "place_ahead",
                                          "note": mcp.UNSENT_FILES["place_ahead"], "inventory": CURRENT})
                self.assertEqual(game.commands, ["status", "changes", "history", "operation"])
        self.pauses.assert_not_called()

    def test_a_place_never_observed_answers_unknown(self):
        row = edited("A.luau", "unknown")
        result = self.wait(self.place(inventory=ABSENT, sync=OFFLINE, changes=[row]), path="A.luau", timeout=30)
        self.assertEqual(result, {"path": "A.luau", "state": "unknown", "note": mcp.UNSENT_FILES["unknown"],
                                  "inventory": ABSENT})
        self.pauses.assert_not_called()
        # A first inventory that is arriving is waited for, and its answer is the one given.
        game = self.place(inventory=ABSENT, sync=REFRESHING, changes=[row])
        self.arrives(game, inventory=CURRENT, sync=READY, changes=[edited("A.luau", "local_only")])
        result = self.wait(game, path="A.luau", timeout=30)
        self.assertEqual((result["state"], result["inventory"]), ("local_only", CURRENT))
        self.pauses.assert_called_once()
        result = self.wait(self.place(inventory=ABSENT, sync=REFRESHING, changes=[row]), paths=["A.luau"], timeout=0)
        self.assertEqual((states(result), result["all_synced"], result["inventory"]),
                         ({"A.luau": "unknown"}, False, ABSENT))

    def test_what_was_last_seen_is_answered_once_nothing_newer_can_arrive(self):
        for sync in (OFFLINE, PLAYING, RESTART):
            for path, state in UNSENT.items():
                with self.subTest(sync=sync["state"], state=state):
                    game = self.place(inventory=STALE, sync=sync, changes=[edited(path, state)])
                    result = self.wait(game, path=path, timeout=30)
                    self.assertEqual(result, {"path": path, "state": state, "note": SEEN + mcp.UNSENT_FILES[state],
                                              "inventory": STALE})
                    self.assertEqual(game.commands, ["status", "changes", "history"])
        self.pauses.assert_not_called()

    def test_an_inventory_on_its_way_is_waited_for(self):
        self.write("A.luau", TEXT)
        row = edited("A.luau", "local_only")
        game = self.place(inventory=STALE, sync=REFRESHING, changes=[row])
        self.arrives(game, inventory=CURRENT, sync=READY, changes=[])
        result = self.wait(game, path="A.luau", timeout=30)
        self.assertEqual((result["state"], result["sha256"]), ("in_sync", sha(TEXT)))
        self.pauses.assert_called_once()
        # At the deadline the answer is what was last seen, and says so.
        result = self.wait(self.place(inventory=STALE, sync=REFRESHING, changes=[row]), path="A.luau", timeout=0)
        self.assertEqual((result["state"], result["note"]), ("local_only", SEEN + mcp.UNSENT_FILES["local_only"]))

    def test_offline_wait_rides_the_gap_before_what_was_last_seen_is_answered(self):
        row = edited("A.luau", "local_only")
        game = self.place(inventory=STALE, sync=OFFLINE, changes=[row])
        self.arrives(game, inventory=CURRENT, sync=READY)
        result = self.wait(game, path="A.luau", offline_wait=30, timeout=30)
        self.assertEqual((result["state"], result["note"]), ("local_only", mcp.UNSENT_FILES["local_only"]))
        self.pauses.assert_called_once()
        game = self.place(inventory=STALE, sync=OFFLINE, changes=[row])
        result = self.wait(game, path="A.luau", offline_wait=60, timeout=0)
        self.assertEqual((result["state"], result["note"]), ("local_only", SEEN + mcp.UNSENT_FILES["local_only"]))


class ListedFilesTests(StateCase):
    """With neither path nor paths the call takes what the bridge lists, and each file keeps its own answer."""

    def test_each_listed_file_is_answered_by_its_own_state(self):
        game = self.place(changes=ROWS)
        result = self.wait(game, timeout=30)
        self.assertEqual(states(result), UNSENT)
        self.assertEqual([item["path"] for item in result["files"]], sorted(UNSENT))
        self.assertEqual((result["all_synced"], result["inventory"]), (False, CURRENT))
        for absent in ("nothing_pending", "waited_seconds", "offline", "busy"):
            self.assertNotIn(absent, result)
        self.assertEqual(game.commands, ["changes", "status", "changes", "history"])
        self.pauses.assert_not_called()
        result = self.wait(self.place(changes=[*ROWS, edited("Edited.luau")]), timeout=0)
        self.assertEqual(states(result), {**UNSENT, "Edited.luau": "pending"})
        self.assertIs(result["all_synced"], False)

    def test_an_inventory_that_is_not_current_dates_every_answer(self):
        game = self.place(inventory=STALE, sync=OFFLINE, changes=[*ROWS, edited("Edited.luau")])
        result = self.wait(game, timeout=30)
        self.assertEqual(states(result), {**UNSENT, "Edited.luau": "offline"})
        self.assertEqual((result["all_synced"], result["offline"], result["inventory"]), (False, True, STALE))
        for item in result["files"]:
            if item["path"] in UNSENT:
                self.assertEqual(item["note"], SEEN + mcp.UNSENT_FILES[item["state"]])
        self.pauses.assert_not_called()

    def test_a_mixed_request_during_play_tells_an_edit_from_what_no_save_sends(self):
        self.write("Equal.luau", TEXT)
        game = self.place(inventory=STALE, sync=PLAYING, changes=[edited("Edited.luau"), *ROWS])
        result = self.wait(game, paths=["Edited.luau", "Equal.luau", "Missing.luau", *UNSENT], timeout=30)
        self.assertEqual(states(result), {"Edited.luau": "pending", "Equal.luau": "unverified",
                                          "Missing.luau": "not_found", **UNSENT})
        self.assertEqual((result["files"][0]["blocked_by"], result["all_synced"]), ("play", False))
        self.assertNotIn("verify", game.commands)
        self.pauses.assert_not_called()


class Cut(Place):
    """A place whose answer about the changes is not the whole list."""

    def __init__(self, root, reply):
        super().__init__(root)
        self.reply = reply

    def cli(self, command, *arguments):
        if command != "changes":
            return super().cli(command, *arguments)
        self.commands.append(command)
        return self.reply


class CutAnswerTests(StateCase):
    PARTIAL = ({"inventory": CURRENT}, {"inventory": CURRENT, "changes": None},
               {"inventory": CURRENT, "changes": {"A.luau": {}}},
               {"inventory": CURRENT, "changes": [edited("B.luau"), "A.luau"]},
               {"inventory": CURRENT, "changes": [{"state": "modified"}]},
               {"inventory": CURRENT, "changes": [{"path": ""}]}, {"inventory": CURRENT, "changes": [{"path": 5}]},
               [], None)

    def test_an_answer_cut_short_never_reads_as_a_place_where_nothing_differs(self):
        self.write("A.luau", TEXT)
        for reply in self.PARTIAL:
            for root in (self.root, None):  # None: a caller without a workspace folder gets no shortcut either
                with self.subTest(reply=reply, workspace=root is not None):
                    result = self.wait(Cut(root, reply), path="A.luau", timeout=30)
                    self.assertEqual(result, {"path": "A.luau", "state": "unverified", "note": mcp.UNDATED_NOTE})
                    listed = self.wait(Cut(root, reply), timeout=30)
                    self.assertEqual(listed, {"files": [], "all_synced": False, "note": mcp.UNDATED_NOTE})
                    with self.assertRaisesRegex(mcp.ToolError, "Incomplete answer"):
                        mcp.tool_changes(Cut(root, reply), {})
        self.pauses.assert_not_called()

    def test_a_write_is_not_called_applied_from_an_answer_cut_short(self):
        # Whether the file still holds the text that was sent is only known from the whole list.
        self.write("A.luau", TEXT)
        answered = {"state": "applied", "requested_sha256": sha(TEXT), "result": {}}
        for operation in ({**answered, "observed": 1, "source_matches_requested": True}, answered):
            with self.subTest(operation=operation):
                game = Cut(self.root, {"inventory": CURRENT})
                game.operations = {"A.luau": operation}
                result = self.wait(game, paths=["A.luau"], timeout=30)
                self.assertEqual((states(result), result["all_synced"]), ({"A.luau": "unverified"}, False))
                self.assertEqual(result["note"], mcp.UNDATED_NOTE)
        failed = Cut(self.root, {"inventory": CURRENT})
        failed.operations = {"A.luau": {"state": "rejected", "observed": 0, "result": {"error": "conflict"}}}
        result = self.wait(failed, path="A.luau", timeout=30)
        self.assertEqual((result["state"], result["local_matches_place"]), ("rejected", False))
        self.pauses.assert_not_called()

    def test_a_workspace_is_never_answered_from_a_list_that_does_not_date_its_inventory(self):
        self.write("A.luau", TEXT)
        elsewhere = self.root / "elsewhere"  # a workspace whose Files folder does not exist yet
        elsewhere.mkdir()
        for root in (self.root, elsewhere):
            with self.subTest(files=root is self.root):
                config = {**CONFIG, "places": {"lobby": {"place_id": 1}}}
                (root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
                game = mcp.Game(root)
                undated = Place(None, inventory=None)
                with mock.patch.object(game, "cli", side_effect=undated.cli), \
                        mock.patch.object(game, "bridge_alive", return_value=True):
                    result = self.wait(game, path="A.luau", timeout=30)
                    listed = self.wait(game, timeout=30)
                self.assertEqual(result, {"path": "A.luau", "state": "unverified", "note": mcp.UNDATED_NOTE})
                self.assertEqual(listed, {"files": [], "all_synced": False, "note": mcp.UNDATED_NOTE})
        self.pauses.assert_not_called()


class ReplacedScriptTests(StateCase):
    REPLACED = {"path": "A.luau", "state": "blocked", "direction": "same_source", "identity_changed": True,
                "detail": "The script was replaced in the place by another instance with the same source",
                "hint": "rebase --place lobby --path A.luau"}

    def test_an_equal_text_under_another_instance_is_blocked_and_never_in_sync(self):
        self.write("A.luau", TEXT)
        result = self.wait(self.place(issues=[self.REPLACED]), path="A.luau", timeout=0)
        self.assertEqual((result["state"], result["detail"], result["next"]),
                         ("blocked", self.REPLACED["detail"], REBASE))
        with mock.patch.object(mcp, "SETTLE_SECONDS", 0):
            game = self.place(issues=[self.REPLACED])
            unlisted = self.wait(game, paths=["A.luau"], timeout=30)
            listed = self.wait(self.place(changes=[edited("A.luau")], issues=[self.REPLACED]), paths=["A.luau"],
                               timeout=30)
        for answer in (unlisted, listed):
            item = answer["files"][0]
            self.assertEqual((answer["all_synced"], item["state"], item["next"]), (False, "blocked", REBASE))
        self.assertNotIn("verify", game.commands)
        self.pauses.assert_not_called()

    def test_an_equal_text_under_the_same_instance_blocks_nothing(self):
        self.write("A.luau", TEXT)
        unnamed = {key: value for key, value in self.REPLACED.items() if key != "identity_changed"}
        for issue in ({**self.REPLACED, "identity_changed": False}, unnamed):
            with self.subTest(issue=issue):
                self.assertEqual(self.wait(self.place(issues=[issue]), path="A.luau")["state"], "in_sync")


class SentTextTests(StateCase):
    def test_applied_needs_the_listed_file_to_hold_the_text_that_was_sent(self):
        seen = {"state": "applied", "observed": 1, "current_identity_matches": True, "source_matches_requested": True,
                "result": {}}
        cases = ((sha(TEXT), sha(TEXT), "applied"), (sha("return 2\n"), sha(TEXT), "pending"),
                 (None, sha(TEXT), "pending"), (sha(TEXT), None, "pending"))
        for listed, requested, state in cases:
            with self.subTest(listed=listed, requested=requested):
                row = {"path": "A.luau", "state": "modified", "local_hash": listed}
                game = self.place(changes=[row], operations={"A.luau": {**seen, "requested_sha256": requested}})
                result = self.wait(game, paths=["A.luau"], timeout=0)
                self.assertEqual((states(result), result["all_synced"]), ({"A.luau": state}, state == "applied"))
        self.pauses.assert_not_called()


class Locked(Place):
    """A place whose index another process writes to: one read fails that many times."""

    def __init__(self, root, command, times, error=None, **state):
        super().__init__(root, **state)
        self.locked, self.times, self.error = command, times, error

    def cli(self, command, *arguments):
        if command != self.locked or not self.times:
            return super().cli(command, *arguments)
        self.times -= 1
        self.commands.append(command)
        if self.error:
            raise self.error
        raise mcp.ToolError("The local index stayed busy for 3 s") from sqlite3.OperationalError("database is locked")


ALWAYS = float("inf")


class BusyIndexTests(StateCase):
    def test_a_locked_index_ends_one_round_and_the_next_reads_again(self):
        self.write("A.luau", TEXT)
        for command, times, pauses in (("status", 1, 0), ("changes", 2, 2), ("history", 2, 2)):
            with self.subTest(locked=command):
                self.pauses.reset_mock()
                game = Locked(self.root, command, times)
                result = self.wait(game, path="A.luau", timeout=30)
                self.assertEqual((result["state"], result["sha256"]), ("in_sync", sha(TEXT)))
                self.assertEqual(self.pauses.call_count, pauses)
                self.assertLessEqual(set(game.commands), set(mcp.INDEX_READS))

    def test_an_index_that_stays_locked_is_answered_busy_and_never_as_synced(self):
        self.write("A.luau", TEXT)
        result = self.wait(Locked(self.root, "changes", ALWAYS), path="A.luau", timeout=0)
        self.assertEqual(result, {"path": "A.luau", **PAUSE, "operation": None, "note": mcp.BUSY_NOTE})
        game = Locked(self.root, "changes", ALWAYS)
        many = self.wait(game, paths=["A.luau", "Missing.luau"], timeout=0)
        self.assertEqual((states(many), many["all_synced"], many["busy"], many["note"]),
                         ({"A.luau": "busy", "Missing.luau": "busy"}, False, True, mcp.BUSY_NOTE))
        self.assertNotIn("inventory", many)
        self.assertEqual(game.commands, ["status", "changes"])
        self.pauses.assert_not_called()
        for said in ("only reads", "call it again after retry_after", "do not save or apply again"):
            self.assertIn(said, mcp.BUSY_NOTE)

    def test_without_paths_a_locked_index_is_a_refusal_with_its_pause(self):
        refused = call(Locked(self.root, "changes", ALWAYS), "wait_synced", place="lobby")
        self.assertIs(refused["isError"], True)
        self.assertEqual(json.loads(refused["content"][0]["text"].splitlines()[-1]), PAUSE)

    def test_a_lock_met_after_the_write_was_found_names_its_operation(self):
        row = {"path": "A.luau", "state": "modified", "local_hash": sha(TEXT)}
        queued = {"state": "pending", "requested_sha256": sha(TEXT), "observed": 0}
        game = Locked(self.root, "operation", ALWAYS, changes=[row], operations={"A.luau": queued})
        result = self.wait(game, path="A.luau", timeout=0)
        self.assertEqual((result["state"], result["operation"], result["retry_after"], result["inventory"]),
                         ("busy", "op:A.luau", 2, CURRENT))

    def test_what_one_round_settled_is_kept_when_the_next_read_is_locked(self):
        self.write("A.luau", TEXT)
        game = Locked(self.root, "history", 1, changes=[edited("New.luau", "local_only")])
        result = self.wait(game, paths=["New.luau", "A.luau"], timeout=30)
        self.assertEqual(states(result), {"New.luau": "local_only", "A.luau": "in_sync"})
        self.assertIs(result["all_synced"], False)
        self.assertNotIn("busy", result)
        self.assertEqual((game.commands.count("changes"), self.pauses.call_count), (2, 1))

    def test_another_failure_is_not_read_as_a_lock(self):
        for command in ("status", "changes", "history"):
            with self.subTest(failed=command):
                game = Locked(self.root, command, 1, error=mcp.ToolError("Unknown place 'lobby'"))
                with self.assertRaisesRegex(mcp.ToolError, "Unknown place"):
                    self.wait(game, path="A.luau", timeout=30)
        self.pauses.assert_not_called()


class HeldDependentTests(StateCase):
    """sync_hold_dependents: the bridge holds a file whose required module is not in the place, and says so in the
    place's sync issues. Nothing here sends either file."""

    HELD = {"path": "Uses.luau", "state": "blocked", "direction": "local_ahead", "identity_changed": False,
            "detail": "Requires Module.luau, which is not in the place. Sent alone, this file would require a "
                      "version the place does not have: settle Module.luau first"}

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(mcp, "SETTLE_SECONDS", 0))

    def test_the_dependent_is_blocked_beside_the_module_that_no_save_sends(self):
        changes = [edited("Module.luau", "local_only"), edited("Uses.luau")]
        game = self.place(changes=changes, issues=[self.HELD])
        result = self.wait(game, paths=["Uses.luau", "Module.luau"], timeout=30)
        dependent, module = result["files"]
        self.assertEqual((dependent["state"], dependent["detail"]), ("blocked", self.HELD["detail"]))
        self.assertEqual((module["state"], module["note"]), ("local_only", mcp.UNSENT_FILES["local_only"]))
        self.assertIs(result["all_synced"], False)
        self.assertEqual(game.commands, ["status", "changes", "history"])
        listed = self.place(changes=changes, issues=[self.HELD])
        self.assertEqual(states(self.wait(listed, timeout=30)), {"Module.luau": "local_only", "Uses.luau": "blocked"})
        self.assertEqual(listed.commands, ["changes", "status", "changes", "history"])
        self.pauses.assert_not_called()

    def test_a_held_file_is_answered_after_an_earlier_save_of_it_was_sent(self):
        row = {"path": "Uses.luau", "state": "modified", "local_hash": sha("return 2\n")}
        earlier = {"state": "applied", "observed": 1, "source_matches_requested": True,
                   "requested_sha256": sha(TEXT), "result": {}}
        game = self.place(changes=[row], issues=[self.HELD], operations={"Uses.luau": earlier})
        result = self.wait(game, path="Uses.luau", timeout=30)
        self.assertEqual((result["state"], result["detail"]), ("blocked", self.HELD["detail"]))
        self.assertEqual(game.commands, ["status", "changes", "history", "operation"])
        self.pauses.assert_not_called()

    def test_an_older_block_is_not_the_answer_while_this_text_is_on_its_way(self):
        row = {"path": "Uses.luau", "state": "modified", "local_hash": sha(TEXT)}
        queued = {"state": "pending", "requested_sha256": sha(TEXT), "observed": 0}
        game = self.place(changes=[row], issues=[self.HELD], operations={"Uses.luau": queued})
        result = self.wait(game, path="Uses.luau", timeout=0)
        self.assertEqual((result["state"], result["operation"]), ("pending", "op:Uses.luau"))


class UnansweringStudioTests(unittest.TestCase):
    ROW = {"id": "s1", "name": "Game", "placeId": "1"}
    CHANGED = "Studio session changed during the request. Inspect list_roblox_studios."

    def setUp(self):
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))

    def preflight(self, row, listed):
        """The checks before a call, when the list read after them holds `listed`."""
        tools = {"get_studio_state": {}}
        proxy = SimpleNamespace(call_tool=lambda name, arguments: {"mode": "Edit"})
        session = mcp.studio_session
        with mock.patch.object(session, "validate"), mock.patch.object(session, "check_identity"), \
                mock.patch.object(session, "schema", return_value=({}, [])), \
                mock.patch.object(session, "play_state", return_value=(False, ["Edit"])), \
                mock.patch.object(session, "target"), mock.patch.object(mcp, "studio_sessions", return_value=listed):
            return mcp.studio_preflight(SimpleNamespace(), proxy, tools, "get_studio_state", {}, row, None, "s1", False)

    def refusal(self, row, listed):
        with self.assertRaises(mcp.ToolError) as refused:
            self.preflight(row, listed)
        return str(refused.exception)

    def test_a_window_that_stops_answering_during_the_checks_is_busy_not_another_session(self):
        silent = {**self.ROW, "responsive": False}
        for row in (self.ROW, {**self.ROW, "responsive": True}):
            with self.subTest(row=row):
                self.assertEqual(self.refusal(row, {"s1": silent}), mcp.STUDIO_BUSY)
                self.assertEqual(self.refusal(row, {"s1": {**silent, "placeId": "2"}}), mcp.STUDIO_BUSY)
                self.assertEqual(self.preflight(row, {"s1": dict(row)}), {"mode": "Edit"})

    def test_a_window_that_answers_as_another_one_is_a_changed_session(self):
        for listed in ({"s1": {**self.ROW, "placeId": "2"}}, {"s1": {**self.ROW, "name": "Other"}}, {},
                       {"s2": dict(self.ROW)}):
            with self.subTest(listed=listed):
                self.assertEqual(self.refusal(self.ROW, listed), self.CHANGED)
        # A window that already did not answer is read for its state only, and another row is still a change.
        silent = {**self.ROW, "responsive": False}
        self.assertEqual(self.preflight(silent, {"s1": dict(silent)}), {"mode": "Edit"})
        self.assertEqual(self.refusal(silent, {"s1": {**silent, "name": "Other"}}), self.CHANGED)

    def test_nothing_is_opened_beside_a_window_that_lists_another_place_without_answering(self):
        ticks = itertools.count()
        clock = SimpleNamespace(monotonic=lambda: float(next(ticks)), time=time.time, sleep=lambda seconds: None)
        rows = [{"id": "s2", "name": "Other", "placeId": "2", "responsive": False}]
        proxy = SimpleNamespace(call_tool=lambda name, arguments: {"studios": rows})
        with mock.patch.object(mcp, "time", clock), mock.patch.object(mcp, "pause"), \
                self.assertRaises(mcp.ToolError) as refused:
            mcp.select_studio(SimpleNamespace(), proxy, {"1"}, None, "execute_luau", False)
        said = str(refused.exception)
        for phrase in ("not responding", "list one it is leaving", "Nothing was sent and nothing should be opened"):
            self.assertIn(phrase, said)
        self.assertNotIn("action=open", said)


class CatalogTests(unittest.TestCase):
    def test_the_descriptions_name_every_answer_that_is_not_a_sync(self):
        for state in ("pending", "offline", "busy", "blocked", "unverified", "not_found", "unknown", "local_only",
                      "unbased", "deleted_in_studio", "place_ahead", "nothing_pending=true"):
            self.assertIn(state, mcp.TOOLS["wait_synced"][1])
        waited = tool_texts.TEXTS["wait_synced"]
        for phrase in ("nothing_pending=true with all_synced=false, since no file was compared",
                       "place_ahead and unknown (no inventory yet)",
                       "these are what the bridge last saw, and the note says so",
                       "also an equal text whose script was replaced in the place",
                       "busy (the local index was locked and nothing was read: call again after retry_after)",
                       "inventory (state, age_seconds) comes with every dated answer"):
            self.assertIn(phrase, waited)
        self.assertIn("An empty list proves no file either", mcp.TOOLS["changes"][1])


class ObservedListTests(unittest.TestCase):
    """The same answers against the bridge's own index, in a disposable workspace nothing serves."""

    SESSION = {"place_id": 1, "mode": "Edit", "session": "fixture"}
    KEPT = "ReplicatedStorage/Kept.luau"
    NEW = "ReplicatedStorage/New.luau"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        config = {**CONFIG, "places": {"demo": {"place_id": 1}}}
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        self.workspace = bridge.Workspace(self.root)
        self.game = mcp.Game(self.root)
        self.enterContext(mock.patch.object(self.game, "bridge_alive", return_value=True))

    def observe(self):
        script = {"path": self.KEPT, "source": TEXT, "instance_path": "ReplicatedStorage.Kept",
                  "metadata": {"instance_id": "fixture-1"}, "sync_status": "Bridge"}
        self.workspace.receive("/snapshot/start", dict(self.SESSION, count=1))
        self.workspace.receive("/snapshot/batch", dict(self.SESSION, scripts=[script]))
        self.workspace.receive("/snapshot/finish", self.SESSION)

    def save(self, path, text):
        file = self.workspace.work_file("demo", path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(text.encode())

    def wait(self, *paths):
        chosen = {"paths": list(paths)} if paths else {}
        return mcp.tool_wait_synced(self.game, {"place": "demo", "timeout": 0, **chosen})

    def test_without_paths_a_new_file_and_an_edit_are_listed_and_nothing_is_all_synced(self):
        self.observe()
        self.save(self.NEW, TEXT)
        result = self.wait()
        self.assertEqual((states(result), result["all_synced"]), ({self.NEW: "local_only"}, False))
        self.assertEqual(result["inventory"]["state"], "current")
        self.assertNotIn("nothing_pending", result)
        self.save(self.KEPT, "return 2\n")
        result = self.wait()
        self.assertEqual(sorted(states(result)), [self.KEPT, self.NEW])
        self.assertNotIn(states(result)[self.KEPT], ("in_sync", "applied"))
        self.assertEqual((states(result)[self.NEW], result["all_synced"]), ("local_only", False))

    def test_a_place_never_observed_proves_no_file(self):
        self.save(self.NEW, TEXT)
        for paths in ((self.NEW,), ()):
            with self.subTest(paths=paths):
                result = self.wait(*paths)
                self.assertEqual((states(result), result["all_synced"]), ({self.NEW: "unknown"}, False))
                self.assertEqual(result["inventory"], ABSENT)
        self.assertEqual(self.wait("ReplicatedStorage/Missing.luau")["files"][0]["state"], "not_found")


if __name__ == "__main__":
    unittest.main()
