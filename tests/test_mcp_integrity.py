"""1.3.0 MCP answers that must not read as success: proof of sync, files a save never sends, a busy index, saved
content, instance edits and a Studio window that does not respond. Disposable folders and mocks only."""

import hashlib
import itertools
import json
import sqlite3
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import __version__, bridge, mcp, observer_save, tool_texts

from test_mcp_130 import StatusGame, call


READY = {"state": "ready", "reason": "Complete inventory from an Edit-mode observer"}
OFFLINE = {"state": "offline", "reason": "Observer heartbeat expired"}
CURRENT = {"state": "current", "age_seconds": 1.5}
STALE = {"state": "stale", "age_seconds": 140.0}
REBASE = 'hold action=rebase path="A.luau" place="lobby"'
SETTLE = REBASE + " (if it conflicts, compare both versions, then repeat it with keep=local or keep=studio)"
CONFLICT = {"path": "A.luau", "state": "blocked", "direction": "conflict", "detail": "Studio and the file both changed",
            "hint": "rebase --place lobby --path A.luau" + mcp.CONFLICT_ADVICE}
PAUSE = {"state": "busy", "reason": "database_locked", "retry_after": 2}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def edited(path, state="modified"):
    return {"path": path, "state": state, "local_hash": "edited"}


class Place:
    """Answers the reads wait_synced makes about one place, whose Files folder is a disposable one."""

    def __init__(self, root, *, inventory=CURRENT, sync=READY, changes=(), issues=(), differing=(), operations=None):
        self.root = root
        self.inventory, self.sync = inventory, sync
        self.changes, self.issues, self.differing = list(changes), list(issues), list(differing)
        self.operations = operations or {}  # path -> what the core answers about the write queued for it
        self.line_endings, self.commands = [], []
        self.during_poll = self.verify_error = None

    def place(self, name=None):
        return "lobby"

    def bridge_alive(self):
        return True

    def cli(self, command, *arguments):
        self.commands.append(command)
        status = {"lobby": {**self.sync, "sync_issues": self.issues}}
        if command == "status":
            return status
        if command == "changes":
            if self.during_poll:
                self.during_poll()
            reply = {"status": status, "changes": self.changes}
            if self.inventory is not None:
                reply["inventory"] = self.inventory
            return reply
        if command == "history":
            path = arguments[arguments.index("--path") + 1]
            queued = {"kind": "queued", "details": json.dumps({"operation": "op:" + path})}
            return {"events": [queued] if path in self.operations else []}
        if command == "operation":
            return dict(self.operations[arguments[0].removeprefix("op:")])
        if command == "verify":
            if self.verify_error:
                raise self.verify_error
            return {"differing": self.differing, "line_endings_only": self.line_endings}
        raise AssertionError(command)


SAME = object()


class SyncCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = self.root / "studio" / "lobby" / "Files"
        self.files.mkdir(parents=True)
        self.pauses = self.enterContext(mock.patch.object(mcp, "pause"))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))

    def write(self, path, text, observed=SAME):
        """The file under Files/ and the bridge's copy of that script under Source/. observed=None: no copy."""
        copies = ((self.files, text), (self.files.parent / "Source", text if observed is SAME else observed))
        for folder, content in copies:
            if content is not None:
                (folder / path).parent.mkdir(parents=True, exist_ok=True)
                (folder / path).write_bytes(content.encode())

    def place(self, **state):
        return Place(self.root, **state)

    def wait(self, game, **arguments):
        return mcp.tool_wait_synced(game, {"place": "lobby", **arguments})


class SyncProofTests(SyncCase):
    def test_in_sync_carries_the_age_of_the_inventory_and_the_hash_of_the_file(self):
        self.write("A.luau", "return 1\r\n")
        game = self.place()
        self.assertEqual(self.wait(game, path="A.luau"),
                         {"path": "A.luau", "state": "in_sync", "inventory_age_seconds": 1.5,
                          "sha256": sha("return 1\r\n"), "inventory": CURRENT})
        self.write("B.luau", "return 1\r\n", observed="return 1\n")
        other = self.wait(self.place(), path="B.luau", timeout=0)
        self.assertEqual((other["state"], other["line_endings_only"], other["sha256"]), ("in_sync", True, sha("return 1\r\n")))
        self.write("C.luau", "return 1\r\n", observed="return 2\n")
        self.assertEqual(self.wait(self.place(), path="C.luau", timeout=0)["state"], "unverified")
        self.assertNotIn("verify", game.commands)
        self.pauses.assert_not_called()

    def test_a_path_with_no_file_is_not_found(self):
        result = self.wait(self.place(), path="Missing.luau")
        self.assertEqual(result, {"path": "Missing.luau", "state": "not_found", "note": mcp.NOT_FOUND_NOTE,
                                  "inventory": CURRENT})
        self.assertIn("Nothing was synced", result["note"])

    def test_an_inventory_that_is_not_current_proves_nothing(self):
        self.write("A.luau", "return 1\n")
        result = self.wait(self.place(inventory=STALE, sync=OFFLINE), path="A.luau", timeout=30)
        self.assertEqual(result["state"], "unverified")
        for said in ("inventory stale, 140 s old", "not proven in sync"):
            self.assertIn(said, result["note"])
        self.pauses.assert_not_called()
        arriving = {"state": "refreshing", "reason": "Receiving the inventory"}
        game = self.place(inventory={"state": "absent", "age_seconds": None}, sync=arriving)
        result = self.wait(game, paths=["A.luau"], timeout=0)
        self.assertEqual((result["all_synced"], result["files"][0]["state"]), (False, "unverified"))
        self.assertIn("inventory absent, never received", result["note"])
        self.assertEqual(result["inventory"], {"state": "absent", "age_seconds": None})

    def test_no_listed_file_is_never_all_synced(self):
        answers = ((None, {"files": [], "all_synced": False, "note": mcp.UNDATED_NOTE}),
                   (CURRENT, {"files": [], "all_synced": False, "nothing_pending": True, "inventory": CURRENT,
                              "note": mcp.NOTHING_LISTED_NOTE}),
                   (STALE, {"files": [], "all_synced": False, "inventory": STALE, "note": mcp.STALE_INVENTORY_NOTE}))
        for inventory, expected in answers:
            with self.subTest(inventory=inventory):
                game = self.place(inventory=inventory)
                self.assertEqual(self.wait(game), expected)
                self.assertEqual(game.commands, ["changes"])
                self.assertEqual(self.wait(self.place(inventory=inventory), paths=[]), expected)
        for said in ("names no file that was compared", "pass the files you saved in paths"):
            self.assertIn(said, mcp.NOTHING_LISTED_NOTE)

    def test_what_a_save_never_sends_is_answered_at_once_and_never_as_synced(self):
        self.assertEqual(set(mcp.UNSENT_FILES),
                         {"local_only", "unbased", "deleted_in_studio", "place_ahead", "unknown"})
        for state in mcp.UNSENT_FILES:
            with self.subTest(state=state):
                game = self.place(changes=[edited("New.luau", state)])
                result = self.wait(game, path="New.luau", timeout=30)
                self.assertEqual(result, {"path": "New.luau", "state": state, "note": mcp.UNSENT_FILES[state],
                                          "inventory": CURRENT})
                # Only place_ahead can be a write on its way, so only it reads the history first.
                reads = ["status", "changes", "history"] if state == "place_ahead" else ["status", "changes"]
                self.assertEqual(game.commands, reads)
        self.pauses.assert_not_called()
        self.assertIn("never creates a script", mcp.UNSENT_FILES["local_only"])

    def test_a_new_file_seen_by_an_inventory_that_is_not_current_says_so(self):
        game = self.place(inventory=STALE, sync=OFFLINE, changes=[edited("New.luau", "local_only")])
        result = self.wait(game, path="New.luau", timeout=30)
        self.assertEqual((result["state"], result["inventory"]), ("local_only", STALE))
        self.assertEqual(result["note"], mcp.LAST_SEEN_NOTE.format(state="stale", age="140 s old")
                         + mcp.UNSENT_FILES["local_only"])
        for said in ("not observed now", "may be out of date"):
            self.assertIn(said, result["note"])
        self.pauses.assert_not_called()

    def test_a_mixed_request_is_synced_only_when_every_file_is(self):
        self.write("A.luau", "return 1\n")
        game = self.place(changes=[edited("New.luau", "local_only")])
        result = self.wait(game, paths=["A.luau", "New.luau", "Missing.luau"], timeout=30)
        states = {item["path"]: item["state"] for item in result["files"]}
        self.assertEqual(states, {"A.luau": "in_sync", "New.luau": "local_only", "Missing.luau": "not_found"})
        self.assertIs(result["all_synced"], False)
        self.assertEqual(result["inventory"], CURRENT)
        for note in (mcp.UNSENT_FILES["local_only"], mcp.NOT_FOUND_NOTE):
            self.assertIn(note, result["note"])
        self.write("B.luau", "return 2\n")
        both = self.wait(self.place(), paths=["A.luau", "B.luau"])
        self.assertIs(both["all_synced"], True)
        self.assertEqual([item["sha256"] for item in both["files"]], [sha("return 1\n"), sha("return 2\n")])

    def test_a_file_that_changes_while_it_is_compared_is_compared_again(self):
        self.write("A.luau", "return 1\n")
        game = self.place()

        def save_again():
            game.during_poll = None
            self.write("A.luau", "return 22\n")

        game.during_poll = save_again
        result = self.wait(game, path="A.luau", timeout=30)
        self.assertEqual((result["state"], result["sha256"]), ("in_sync", sha("return 22\n")))
        self.assertEqual((game.commands.count("changes"), self.pauses.call_count), (2, 1))

    def test_a_blocked_file_names_the_call_that_settles_it(self):
        game = self.place(changes=[edited("A.luau")], issues=[CONFLICT])
        result = self.wait(game, path="A.luau", timeout=0)
        self.assertEqual((result["state"], result["detail"], result["next"]), ("blocked", CONFLICT["detail"], SETTLE))
        self.assertIn("Do not report it as synced", result["note"])
        self.assertNotIn("verify", game.commands)
        with mock.patch.object(mcp, "SETTLE_SECONDS", 0):
            game = self.place(changes=[edited("A.luau")], issues=[CONFLICT])
            result = self.wait(game, paths=["A.luau"], timeout=30)
        self.assertEqual((result["all_synced"], result["files"][0]["state"]), (False, "blocked"))
        self.assertEqual(game.commands, ["status", "changes", "history"])
        self.pauses.assert_not_called()

    def test_an_issue_about_an_equal_source_blocks_nothing(self):
        game = self.place(changes=[edited("A.luau")], issues=[{**CONFLICT, "direction": "same_source"}])
        result = self.wait(game, path="A.luau", timeout=0)
        self.assertEqual((result["state"], result["change"]), ("pending", "modified"))
        self.assertNotIn("next", result)

    def test_a_file_its_own_sync_holds_back_says_why(self):
        waiting = {"path": "B.luau", "sync": "waiting",
                   "detail": "Waiting for A.luau, which this file requires, to reach the place first"}
        game = self.place(changes=[edited("B.luau")], differing=[waiting, {"path": "C.luau", "sync": "pending"}, "x"])
        result = self.wait(game, path="B.luau", timeout=0)
        self.assertEqual((result["state"], result["change"], result["sync"], result["detail"]),
                         ("pending", "modified", "waiting", waiting["detail"]))
        self.assertEqual(game.commands.count("verify"), 1)
        game = self.place(changes=[edited("B.luau")])
        game.line_endings = [{**waiting, "sync": "held"}]
        self.assertEqual(self.wait(game, path="B.luau", timeout=0)["sync"], "held")
        game = self.place(changes=[edited("B.luau")])
        game.verify_error = mcp.ToolError("The local index stayed busy")
        result = self.wait(game, path="B.luau", timeout=0)
        self.assertEqual((result["state"], result["change"]), ("pending", "modified"))
        self.assertNotIn("sync", result)

    def test_during_play_an_edit_is_pending_and_an_equal_file_is_not_certified(self):
        playing = {"state": "play", "reason": "Studio is playing"}
        self.write("B.luau", "return 1\n")
        game = self.place(inventory=STALE, sync=playing, changes=[edited("A.luau")])
        result = self.wait(game, paths=["A.luau", "B.luau", "Missing.luau"], timeout=30)
        first, second, third = result["files"]
        self.assertEqual((first["state"], first["blocked_by"], first["change"]), ("pending", "play", "modified"))
        self.assertEqual(second["state"], "unverified")
        self.assertIn("inventory stale, 140 s old", second["note"])
        self.assertEqual(third, {"path": "Missing.luau", "state": "not_found", "note": mcp.NOT_FOUND_NOTE})
        self.assertIs(result["all_synced"], False)
        self.assertNotIn("verify", game.commands)
        self.pauses.assert_not_called()

    def test_a_path_the_bridge_holds_no_copy_of_is_not_proven(self):
        self.write("NoCopy.luau", "return 1\n", observed=None)
        self.write("Notes.txt", "return 1\n", observed=None)
        self.write("Other.luau", "return 1\n", observed="return 2\n")
        for path in ("NoCopy.luau", "Notes.txt", "Other.luau"):
            with self.subTest(path=path):
                game = self.place()
                unproven = {"path": path, "state": "unverified", "note": mcp.UNPROVEN_NOTE}
                self.assertEqual(self.wait(game, path=path, timeout=0), {**unproven, "inventory": CURRENT})
                self.assertNotIn("verify", game.commands)
                with mock.patch.object(mcp, "SETTLE_SECONDS", 0):
                    many = self.wait(self.place(), paths=[path], timeout=30)
                self.assertEqual((many["all_synced"], many["files"]), (False, [unproven]))
        self.pauses.assert_not_called()
        for said in ("not proven in sync", "studio/<place>/Source", "verify_sync"):
            self.assertIn(said, mcp.UNPROVEN_NOTE)

    def test_a_copy_that_is_one_write_ahead_is_compared_again(self):
        self.write("A.luau", "return 1\n", observed="return 2\n")
        self.pauses.side_effect = lambda *spent: self.write("A.luau", "return 2\n")
        result = self.wait(self.place(), path="A.luau", timeout=30)
        self.assertEqual((result["state"], result["sha256"]), ("in_sync", sha("return 2\n")))
        self.pauses.assert_called_once()

    def test_a_folder_at_the_path_is_no_file(self):
        (self.files / "Folder.luau").mkdir()
        result = self.wait(self.place(), path="Folder.luau")
        self.assertEqual(result, {"path": "Folder.luau", "state": "not_found", "note": mcp.NOT_FOUND_NOTE,
                                  "inventory": CURRENT})

    def test_a_path_that_leaves_the_files_folder_names_no_file(self):
        self.write("A.luau", "return 1\n")
        outside = self.root / "Outside.luau"
        outside.write_bytes(b"return 1\n")
        for path in ("../Source/A.luau", "Sub/../A.luau", "./A.luau", "/A.luau", outside.as_posix(), "A.luau."):
            with self.subTest(path=path):
                result = self.wait(self.place(), path=path, timeout=0)
                self.assertEqual(result, {"path": path, "state": "not_found", "note": mcp.NOT_FOUND_NOTE,
                                          "inventory": CURRENT})
                stale = self.wait(self.place(inventory=STALE), paths=[path], timeout=0)
                self.assertEqual((stale["all_synced"], stale["files"][0]["state"]), (False, "not_found"))

    def test_another_spelling_of_an_edited_file_is_not_in_sync(self):
        self.write("A.luau", "return 2\n", observed="return 1\n")
        game = self.place(changes=[edited("A.luau")])
        result = self.wait(game, paths=["a.luau"], timeout=0)
        self.assertIs(result["all_synced"], False)
        self.assertIn(result["files"][0]["state"], ("unverified", "not_found"))  # by whether the disk folds case

    def test_a_link_is_no_file_of_the_place_even_to_an_equal_text(self):
        self.write("A.luau", "return 1\n")
        self.write("Link.luau", None, observed="return 1\n")
        try:
            (self.files / "Link.luau").symlink_to(self.files / "A.luau")
        except OSError:
            self.skipTest("this account cannot create links")
        self.assertEqual(self.wait(self.place(), path="Link.luau")["state"], "not_found")

    def test_one_proven_file_does_not_certify_the_rest_of_a_mixed_request(self):
        self.write("Proven.luau", "return 1\n")
        self.write("NoCopy.luau", "return 1\n", observed=None)
        self.write("Other.luau", "return 1\n", observed="return 2\n")
        sent = {"path": "Sent.luau", "state": "modified", "local_hash": sha("return 3\n")}
        changes = [edited("New.luau", "local_only"), edited("Unbased.luau", "unbased"), edited("Edited.luau"),
                   edited("Gone.luau", "deleted_in_studio"), edited("Ahead.luau", "place_ahead"), sent]
        # Studio answered that write under another session: the place was not seen holding it.
        unseen = {"state": "applied", "observed": 1, "current_identity_matches": False,
                  "source_matches_requested": False, "requested_sha256": sha("return 3\n"), "result": {}}
        expected = {"Proven.luau": "in_sync", "NoCopy.luau": "unverified", "Other.luau": "unverified",
                    "Missing.luau": "not_found", "New.luau": "local_only", "Unbased.luau": "unbased",
                    "Edited.luau": "pending", "Gone.luau": "deleted_in_studio", "Ahead.luau": "place_ahead",
                    "Sent.luau": "pending"}

        def answer(*paths):
            game = self.place(changes=changes, operations={"Sent.luau": unseen})
            return self.wait(game, paths=list(paths), timeout=0)

        result = answer(*expected)
        self.assertEqual({item["path"]: item["state"] for item in result["files"]}, expected)
        self.assertIs(result["all_synced"], False)
        for path, state in expected.items():
            with self.subTest(path=path):
                alone = answer(path)
                self.assertEqual((alone["files"][0]["state"], alone["all_synced"]), (state, path == "Proven.luau"))
                self.assertIs(answer("Proven.luau", path)["all_synced"], path == "Proven.luau")
        self.pauses.assert_not_called()

    def test_an_answer_that_does_not_date_its_inventory_proves_nothing_where_the_files_can_be_read(self):
        self.write("A.luau", "return 1\n")
        result = self.wait(self.place(inventory=None), paths=["A.luau", "Missing.luau"], timeout=30)
        self.assertEqual(result["files"], [{"path": "A.luau", "state": "unverified", "note": mcp.UNDATED_NOTE},
                                           {"path": "Missing.luau", "state": "not_found", "note": mcp.NOT_FOUND_NOTE}])
        self.assertIs(result["all_synced"], False)
        self.assertNotIn("inventory", result)
        self.pauses.assert_not_called()
        game = self.place(inventory=None, changes=[edited("A.luau", "local_only")], issues=[CONFLICT])
        result = self.wait(game, path="A.luau", timeout=0)
        self.assertEqual(result["state"], "pending")
        for absent in ("change", "next", "sync"):
            self.assertNotIn(absent, result)
        self.assertNotIn("verify", game.commands)

    def test_a_caller_without_a_workspace_folder_keeps_the_bare_answer(self):
        for root in (None, self.root / "elsewhere"):
            with self.subTest(root=root):
                game = Place(root, inventory=None)
                self.assertEqual(self.wait(game, path="A.luau"), {"path": "A.luau", "state": "in_sync"})
                self.assertEqual(self.wait(Place(root, inventory=None)), {"files": [], "all_synced": True})
        # A dated answer is never read that way: without the files nothing proves the path.
        result = self.wait(Place(None), path="A.luau", timeout=0)
        self.assertEqual(result, {"path": "A.luau", "state": "unverified", "note": mcp.UNPROVEN_NOTE,
                                  "inventory": CURRENT})

    def test_changes_dates_what_it_lists(self):
        rows = [edited("A.luau"), edited("New.luau", "local_only")]
        self.assertEqual(mcp.tool_changes(self.place(inventory=None, changes=rows), {}),
                         {"changes": rows, "note": mcp.UNDATED_NOTE})
        self.assertEqual(mcp.tool_changes(self.place(changes=rows), {}), {"inventory": CURRENT, "changes": rows})
        self.assertEqual(mcp.tool_changes(self.place(inventory=STALE, changes=rows), {}),
                         {"inventory": STALE, "changes": rows, "note": mcp.STALE_INVENTORY_NOTE})
        self.assertIn("Nothing here proves a file in sync", mcp.STALE_INVENTORY_NOTE)
        self.assertIn("inventory says whether the place is observed now", mcp.TOOLS["changes"][1])
        self.assertIn("Only in_sync and applied mean the place has the file", mcp.TOOLS["wait_synced"][1])

    def test_the_description_tells_sync_from_save(self):
        self.assertIn("A saved version is another question: studio action=saved", mcp.TOOLS["wait_synced"][1])
        said = tool_texts.TEXTS["wait_synced"]
        for phrase in ("the bridge's copy of the observed place holds the same text",
                       "applied when the place was seen holding the source that was sent",
                       "Neither says a saved version of the place holds it: studio action=saved does",
                       "or the path was not seen in it", "all_synced is false with any of them"):
            self.assertIn(phrase, said)


class SeenWriteTests(SyncCase):
    """An applied operation counts only when the core saw the place holding its source, under the same session and
    instance. The core says so in observed and source_matches_requested."""

    TEXT = "return 1\n"
    UNSEEN = ({"observed": 0}, {"observed": 1, "source_matches_requested": False},
              {"observed": 1, "current_identity_matches": False, "source_matches_requested": False},
              {"observed": 0, "source_matches_requested": True})

    def applied(self, **fields):
        return {"state": "applied", "requested_sha256": sha(self.TEXT), "result": {"ok": True}, **fields}

    def test_an_applied_write_the_place_was_not_seen_holding_stays_pending(self):
        row = {"path": "A.luau", "state": "modified", "local_hash": sha(self.TEXT)}
        for fields in self.UNSEEN:
            with self.subTest(fields=fields):
                game = self.place(changes=[row], operations={"A.luau": self.applied(**fields)})
                result = self.wait(game, paths=["A.luau"], timeout=0)
                item = result["files"][0]
                self.assertEqual((result["all_synced"], item["state"], item["operation"], item["change"]),
                                 (False, "pending", "op:A.luau", "modified"))
        self.pauses.assert_not_called()

    def test_a_write_seen_in_the_place_is_applied(self):
        seen = self.applied(observed=1, current_identity_matches=True, source_matches_requested=True)
        game = self.place(operations={"A.luau": seen})
        self.assertEqual(self.wait(game, path="A.luau"), {"path": "A.luau", "state": "applied", "result": {"ok": True},
                                                           "local_matches_place": True, "inventory": CURRENT})
        both = self.wait(self.place(operations={"A.luau": seen}), paths=["A.luau", "Missing.luau"], timeout=0)
        self.assertEqual(([item["state"] for item in both["files"]], both["all_synced"]),
                         (["applied", "not_found"], False))

    def test_only_the_copy_of_the_place_settles_an_unseen_write(self):
        for fields in self.UNSEEN:
            with self.subTest(fields=fields):
                self.write("A.luau", self.TEXT)
                game = self.place(operations={"A.luau": self.applied(**fields)})
                self.assertEqual(self.wait(game, path="A.luau"),
                                 {"path": "A.luau", "state": "in_sync", "inventory_age_seconds": 1.5,
                                  "sha256": sha(self.TEXT), "inventory": CURRENT})
                self.write("B.luau", self.TEXT, observed="return 0\n")
                game = self.place(operations={"B.luau": self.applied(**fields)})
                result = self.wait(game, paths=["B.luau"], timeout=0)
                self.assertEqual((result["all_synced"], result["files"][0]["state"]), (False, "pending"))
                with mock.patch.object(mcp, "SETTLE_SECONDS", 0):
                    game = self.place(operations={"B.luau": self.applied(**fields)})
                    result = self.wait(game, path="B.luau", timeout=30)
                self.assertEqual(result, {"path": "B.luau", "state": "unverified", "note": mcp.UNPROVEN_NOTE,
                                          "inventory": CURRENT})
                game = self.place(inventory=STALE, operations={"A.luau": self.applied(**fields)})
                result = self.wait(game, paths=["A.luau"], timeout=0)
                self.assertEqual((result["all_synced"], result["files"][0]["state"]), (False, "pending"))
        self.pauses.assert_not_called()

    def test_a_write_that_did_not_end_applied_is_never_a_success(self):
        for state in ("rejected", "expired", "uncertain"):
            with self.subTest(state=state):
                self.write("A.luau", self.TEXT)
                failed = {"state": state, "requested_sha256": sha(self.TEXT), "result": {"error": state},
                          "observed": 0}
                result = self.wait(self.place(operations={"A.luau": failed}), paths=["A.luau"])
                self.assertEqual((result["all_synced"], result["files"][0]["state"]), (False, state))
        queued = {"state": "pending", "requested_sha256": sha(self.TEXT), "observed": 0}
        result = self.wait(self.place(operations={"A.luau": queued}), paths=["A.luau"], timeout=0)
        self.assertEqual((result["all_synced"], result["files"][0]["state"]), (False, "pending"))

    def test_an_answer_that_does_not_say_whether_the_write_was_observed_is_read_as_before(self):
        row = {"path": "A.luau", "state": "modified", "local_hash": sha(self.TEXT)}
        old = {"state": "applied", "requested_sha256": sha(self.TEXT), "result": {}}
        game = self.place(inventory=None, changes=[row], operations={"A.luau": old})
        self.assertEqual(self.wait(game, path="A.luau"),
                         {"path": "A.luau", "state": "applied", "result": {}, "local_matches_place": False})
        # An undated answer never settles a write the core says it did not see.
        unseen = self.applied(observed=0)
        for root in (self.root, None):
            with self.subTest(root=root):
                game = Place(root, inventory=None, operations={"A.luau": unseen})
                result = self.wait(game, paths=["A.luau"], timeout=0)
                self.assertIs(result["all_synced"], False)
                self.assertIn(result["files"][0]["state"], ("not_found", "unverified"))


class NextCallTests(unittest.TestCase):
    def setUp(self):
        self.game = SimpleNamespace(place=lambda name=None: "lobby", cli=mock.Mock())

    def refused(self, name, **arguments):
        response = call(self.game, name, **arguments)
        self.assertIs(response["isError"], True)
        return response["content"][0]["text"]

    def test_a_hint_of_the_core_reads_as_a_call_of_this_server(self):
        calls = {"rebase --place lobby --path A.luau": REBASE,
                 "rebase --place lobby --path A.luau" + mcp.CONFLICT_ADVICE: SETTLE,
                 "apply --place lobby --path Folder/My Script.luau": 'apply path="Folder/My Script.luau" place="lobby"',
                 "changes --place lobby": 'changes place="lobby"',
                 "operation a1b2": 'history operation="a1b2"',
                 "Read operation a1b2 before repeating apply.": 'history operation="a1b2"'}
        for hint, expected in calls.items():
            with self.subTest(hint=hint):
                self.assertEqual(mcp.mcp_call(hint), expected)
        for hint in ("wait-ready --place lobby", "rebase", "rebase --place", "delete --place lobby --path A.luau",
                     "operation a1 b2", "", None, 5, ["rebase --place lobby"]):
            with self.subTest(hint=hint):
                self.assertIsNone(mcp.mcp_call(hint))

    def test_a_busy_index_gives_its_pause_on_a_last_line_and_repeats_nothing(self):
        busy = bridge.WorkspaceUnavailable("The local index is busy (database is locked): another process is writing "
                                           "to it. Nothing was changed; retry in a few seconds",
                                           code="index_busy", retry_after_seconds=2)
        writes = (("apply", {"path": "A.luau"}), ("hold", {"action": "checkout", "path": "A.luau"}),
                  ("pause_sync", {"paused": True}))
        for name, arguments in writes:
            with self.subTest(tool=name):
                self.game.cli = mock.Mock(side_effect=busy)
                lines = self.refused(name, **arguments).splitlines()
                self.assertEqual(len(lines), 2)
                self.assertTrue(lines[0].startswith("ToolError: The local index is busy"), lines[0])
                self.assertEqual(json.loads(lines[1]), PAUSE)
                self.game.cli.assert_called_once()

    def test_a_raw_lock_reads_the_same_and_another_refusal_has_no_pause(self):
        self.game.cli.side_effect = sqlite3.OperationalError("database is locked")
        lines = self.refused("apply", path="A.luau").splitlines()
        self.assertIn("apply stopped there and was not repeated", lines[0])
        self.assertEqual(json.loads(lines[-1]), PAUSE)
        self.game.cli.assert_called_once()
        self.game.cli.side_effect = ValueError("Script not found")
        self.assertEqual(self.refused("apply", path="A.luau"), "ToolError: Script not found")

    def test_a_refusal_ends_with_the_call_its_hint_names(self):
        said = "Studio changed A.luau since the edit began"
        self.game.cli.side_effect = bridge.ApplyConflict(said, code="conflict", hint=CONFLICT["hint"])
        self.assertEqual(self.refused("apply", path="A.luau"), f"ToolError: {said}. Next: {SETTLE}")
        self.game.cli.side_effect = bridge.ApplyConflict("Requires B.luau, which is not in the place yet.",
                                                         code="required_module_pending", module="B.luau",
                                                         hint="apply --place lobby --path B.luau")
        self.assertEqual(self.refused("apply", path="A.luau"), "ToolError: Requires B.luau, which is not in the place "
                                                               'yet. Next: apply path="B.luau" place="lobby"')
        # A hold wraps the refusal of the core, so the hint is one cause down.
        self.game.cli.side_effect = bridge.WorkspaceUnavailable("Another edit is queued", code="queued",
                                                                hint="changes --place lobby")
        self.assertEqual(self.refused("hold", action="release", path="A.luau"),
                         'ToolError: Another edit is queued. Next: changes place="lobby"')
        self.game.cli.side_effect = bridge.WorkspaceUnavailable("Studio offline", code="bridge_not_ready",
                                                                hint="wait-ready --place lobby")
        self.assertEqual(self.refused("apply", path="A.luau"), "ToolError: Studio offline")

    def test_apply_tells_a_write_seen_in_the_place_from_one_only_answered(self):
        seen = {"id": "a1", "state": "applied", "observed": 1, "source_matches_requested": True}
        self.game.cli.return_value = dict(seen)
        self.assertEqual(mcp.tool_apply(self.game, {"path": "A.luau"}), seen)
        self.game.cli.assert_called_once_with("apply", "--place", "lobby", "--path", "A.luau", "--wait", 30.0)
        for unseen in ({"observed": 0, "source_matches_requested": True},
                       {"observed": 1, "source_matches_requested": False}, {}):
            with self.subTest(unseen=unseen):
                self.game.cli.return_value = {"id": "a1", "state": "applied", **unseen}
                result = mcp.tool_apply(self.game, {"path": "A.luau"})
                self.assertIs(result["confirmed"], False)
                for said in ("not confirmed", "history operation=id", "do not apply again"):
                    self.assertIn(said, result["note"])
        self.game.cli.return_value = {"state": "unchanged"}
        self.assertEqual(mcp.tool_apply(self.game, {"path": "A.luau"}), {"state": "unchanged"})
        self.assertIn("confirmed=false", mcp.TOOLS["apply"][1])

    def test_apply_that_met_a_lock_after_queueing_points_to_its_operation(self):
        self.game.cli.return_value = {"id": "a1", "path": "A.luau", "code": "index_busy", **PAUSE,
                                      "hint": "Read operation a1 before repeating apply."}
        result = mcp.tool_apply(self.game, {"path": "A.luau"})
        self.assertEqual((result["state"], result["retry_after"]), ("busy", 2))
        self.assertEqual(result["next"], 'history operation="a1"')
        self.assertNotIn("confirmed", result)
        self.game.cli.assert_called_once()
        with self.assertRaisesRegex(mcp.ToolError, "confirm: true"):
            mcp.tool_apply(self.game, {"path": "A.luau", "force": True})
        self.game.cli.assert_called_once()

    def test_apply_has_no_way_past_a_module_the_place_does_not_hold(self):
        self.assertEqual(set(mcp.TOOLS["apply"][2]), {"place", "path", "paths", "create", "wait", "force", "confirm"})
        self.assertEqual(set(mcp.TOOLS["hold"][2]), {"place", "path", "action", "keep"})
        held = bridge.ApplyConflict("Requires B.luau, which is blocked.", code="required_module_blocked",
                                    module="B.luau", hint="changes --place lobby")
        for arguments in ({"path": "A.luau"}, {"path": "A.luau", "force": True, "confirm": True}):
            with self.subTest(arguments=arguments):
                self.game.cli = mock.Mock(side_effect=held)
                self.assertEqual(self.refused("apply", **arguments),
                                 'ToolError: Requires B.luau, which is blocked. Next: changes place="lobby"')
                self.game.cli.assert_called_once()
                sent = self.game.cli.call_args.args
                self.assertEqual(sent[:5], ("apply", "--place", "lobby", "--path", "A.luau"))
                # force answers a change in the place. Nothing sent from here lifts the hold of a dependent.
                self.assertEqual(set(sent[5:]) - {"--wait", 30.0}, {"--force"} if "force" in arguments else set())

    def test_a_rebase_answer_says_what_to_call_next(self):
        self.game.cli.return_value = {"action": "conflict", "file": "A.conflict.luau", "modified": False}
        result = mcp.tool_hold(self.game, {"action": "rebase", "path": "A.luau"})
        self.assertTrue(result["next"].startswith("Nothing was changed."), result["next"])
        for said in ('hold action=rebase path="A.luau" keep=local (and apply) or keep=studio', "stays in history"):
            self.assertIn(said, result["next"])
        self.assertIs(result["modified"], False)
        self.game.cli.return_value = {"action": "kept_local", "next": "apply --place lobby --path A.luau"}
        result = mcp.tool_hold(self.game, {"action": "rebase", "path": "A.luau", "keep": "local"})
        self.assertEqual(result, {"action": "kept_local", "next": 'apply path="A.luau" place="lobby"'})
        self.game.cli.assert_called_with("rebase", "--place", "lobby", "--path", "A.luau", "--keep", "local")


class StatusNextTests(unittest.TestCase):
    def place(self, sync, observer=None):
        with tempfile.TemporaryDirectory() as folder:
            result = mcp.tool_status(StatusGame(folder, observer or {"state": "live"}, sync), {})
        self.assertEqual(result["version"], __version__)
        return result["places"]["lobby"]

    def test_a_connected_sync_that_sends_nothing_says_why(self):
        silent = (({"state": "play", "reason": "Studio is playing"}, "do not stop Play"),
                  ({"state": "refreshing"}, "inventory is still being received"),
                  ({"state": "restart_required"}, "ask before closing or reopening"),
                  ({"state": "ready", "outbound_paused": True}, "pause_sync paused=false"),
                  ({"state": "ready", "sync_issue_count": 3}, "3 file(s) are blocked"))
        for sync, said in silent:
            with self.subTest(sync=sync):
                self.assertIn(said, self.place(sync)["next"])
        self.assertNotIn("next", self.place({"state": "ready", "sync_issue_count": 0}))

    def test_a_blocked_file_comes_with_the_call_that_settles_it(self):
        held = {"path": "B.luau", "detail": "Held by a checkout", "hint": "wait-ready --place lobby"}
        equal = {"path": "C.luau", "direction": "same_source", "detail": "match"}
        place = self.place({"state": "ready", "sync_issues": [CONFLICT, held, equal]})
        self.assertEqual(place["sync_issues"], [f"A.luau: {CONFLICT['detail']}. Next: {SETTLE}",
                                                "B.luau: Held by a checkout"])
        for said in ("2 file(s) are blocked", "verify_sync", "hold action=rebase"):
            self.assertIn(said, place["next"])
        self.assertNotIn("next", self.place({"state": "ready", "sync_issues": [equal]}))

    def test_an_offline_sync_keeps_its_own_advice(self):
        sync = {"state": "offline", "reason": "No observer session", "outbound_paused": True, "sync_issue_count": 2}
        advice = self.place(sync, {"state": "not-started"})["next"]
        self.assertIn("Nothing is connected", advice)
        self.assertNotIn("pause_sync", advice)


class SavedProofTests(unittest.TestCase):
    def setUp(self):
        self.game = SimpleNamespace(root=Path("disposable"), place=lambda name=None: "lobby", cli=mock.Mock())
        self.enterContext(mock.patch.dict(mcp.LIVE_EDITS, clear=True))
        self.key = (str(self.game.root), "lobby")

    def saved(self, **arguments):
        return mcp.tool_studio(self.game, {"action": "saved", **arguments})

    def answer(self, *contained, ok=True):
        rows = [{"path": f"{name}.luau", "contained": held, "reason": None if held else "source differs"}
                for name, held in zip("ABC", contained)]
        self.game.cli.return_value = {"ok": ok, "place": "lobby", "version": 42, "scripts": rows}

    def test_the_chosen_files_and_version_go_to_the_core_once(self):
        self.answer(True, True)
        result = self.saved(paths=["A.luau", "studio/lobby/Files/B.luau", "A.luau"], version=42)
        self.assertIs(result["ok"], True)
        self.assertNotIn("note", result)
        self.game.cli.assert_called_once_with("studio-saved", "--place", "lobby", "--path=A.luau", "--path=B.luau",
                                              "--version", 42)
        self.game.cli.reset_mock()
        self.answer(True)
        self.game.cli.return_value["scripts"][0]["path"] = "-A.luau"
        digest = "A" * 64
        self.assertIs(self.saved(paths=["-A.luau"], sha256=digest)["ok"], True)
        self.game.cli.assert_called_once_with("studio-saved", "--place", "lobby", "--path=-A.luau",
                                              f"--sha256={digest}")

    def test_a_version_that_does_not_hold_every_file_is_not_ok(self):
        self.answer(True, False, None, ok=False)
        result = self.saved(paths=["A.luau", "B.luau", "C.luau"])
        self.assertIs(result["ok"], False)
        for said in ("Saved version 42 is NOT proven", "1 differ", "1 could not be compared", "do not report them"):
            self.assertIn(said, result["note"])
        # ok is not taken on trust: every row has to say contained.
        self.answer(True, None)
        result = self.saved(paths=["A.luau", "B.luau"])
        self.assertIs(result["ok"], False)
        self.assertIn("0 differ", result["note"])

    def test_an_incomplete_answer_proves_nothing(self):
        partial = ({"ok": True, "version": 42, "scripts": [{"path": "A.luau", "contained": True}]},
                   {"ok": True, "version": 42}, {"ok": True, "scripts": [{"contained": True}, "B.luau"]}, {}, None)
        for reply in partial:
            with self.subTest(reply=reply):
                self.game.cli.return_value = reply
                with self.assertRaisesRegex(mcp.ToolError, "nothing is proven"):
                    self.saved(paths=["A.luau", "B.luau"])

    def test_a_request_that_cannot_be_compared_is_refused_before_anything_is_read(self):
        digest = "a" * 64
        many = [f"{index}.luau" for index in range(mcp.MAX_SAVED_PATHS + 1)]
        refused = ({"paths": []}, {"paths": "A.luau"}, {"paths": ["A.luau", 5]}, {"paths": [""]}, {"paths": many},
                   {"version": 42}, {"sha256": digest}, {"paths": ["A.luau"], "version": 0},
                   {"paths": ["A.luau"], "version": "42"}, {"paths": ["A.luau"], "version": True},
                   {"paths": ["A.luau"], "version": 42.0}, {"paths": ["A.luau"], "sha256": "abc"},
                   {"paths": ["A.luau"], "sha256": 5}, {"paths": ["A.luau", "B.luau"], "sha256": digest})
        for arguments in refused:
            with self.subTest(arguments=arguments), self.assertRaises(mcp.ToolError):
                self.saved(**arguments)
        # Also for the default action, which would open Studio.
        for other in ({"action": "open"}, {"action": "save"}, {"action": "close"}, {}):
            with self.subTest(other=other), self.assertRaisesRegex(mcp.ToolError, "only go with action=saved"):
                mcp.tool_studio(self.game, {**other, "paths": ["A.luau"]})
        self.game.cli.assert_not_called()
        self.assertEqual(mcp.TOOLS["studio"][2]["paths"]["maxItems"], mcp.MAX_SAVED_PATHS)

    def test_a_save_that_only_waits_for_the_autosave_says_nothing_was_saved(self):
        self.game.cli.return_value = {"place": "lobby", "state": "waiting_for_autosave"}
        result = mcp.tool_studio(self.game, {"action": "save"})
        self.assertTrue(result["next"].startswith("Nothing was saved by this call."), result["next"])
        self.assertIn("studio action=saved", result["next"])
        self.game.cli.assert_called_once_with("studio-save", "--place", "lobby")

    def test_an_instance_edit_not_older_than_the_saved_version_is_named(self):
        status = {"place": "lobby", "latest_version": 9, "saved_seconds_ago": 30, "safe_to_close": True,
                  "note": "Script edits are saved."}

        def read(edited_seconds_ago=None, place="lobby"):
            if edited_seconds_ago is not None:
                mcp.LIVE_EDITS[(str(self.game.root), place)] = time.time() - edited_seconds_ago
            self.game.cli.return_value = dict(status)
            return self.saved()

        self.assertEqual(read(), status)
        self.game.cli.assert_called_once_with("studio-saved", "--place", "lobby", "--timeout", observer_save.LIST_SECONDS)
        self.assertEqual(read(10, place="other"), status)
        for seconds in (10, 50):  # edited after the version, and less than the margin before it
            with self.subTest(edited_seconds_ago=seconds):
                result = read(seconds)
                edit = result["instance_edits_from_this_server"]
                self.assertIs(edit["pending_save"], True)
                self.assertTrue(seconds <= edit["last_seconds_ago"] <= seconds + 2, edit)
                self.assertTrue(result["note"].startswith("An instance edit sent through this server"), result["note"])
                self.assertTrue(result["note"].endswith(status["note"]), result["note"])
                self.assertIs(result["safe_to_close"], True)
        result = read(500)
        self.assertIs(result["instance_edits_from_this_server"]["pending_save"], False)
        self.assertEqual(result["note"], status["note"])
        self.game.cli.return_value = {"place": "lobby", "latest_version": None}
        self.assertEqual(self.saved(), {"place": "lobby", "latest_version": None})


def delivery(status, **fields):
    return {"path": "Workspace.Part", "ok": status == "not_needed", "local_ok": status != "failed",
            "server_confirmed": False, "save_confirmed": False,
            "delivery": {"status": status, "batches": 1, "retry_safe": False}, "warnings": [], **fields}


class LiveWriteTests(unittest.TestCase):
    def setUp(self):
        self.game = SimpleNamespace(root=Path("disposable"), place=lambda name=None: "lobby", live=mock.Mock())
        self.enterContext(mock.patch.dict(mcp.LIVE_EDITS, clear=True))
        self.key = (str(self.game.root), "lobby")

    def set(self):
        return mcp.tool_set_properties(self.game, {"path": "Workspace.Part", "properties": {"Anchored": True}})

    def test_an_edit_the_server_did_not_confirm_leads_with_its_verdict(self):
        self.game.live.return_value = delivery("unconfirmed")
        result = self.set()
        self.assertEqual(list(result)[:7], ["ok", "delivery", "local_ok", "server_confirmed", "save_confirmed",
                                            "warnings", "note"])
        self.assertEqual((result["ok"], result["local_ok"], result["server_confirmed"]), (False, True, False))
        self.assertEqual(next(iter(result["delivery"].items())), ("status", "sent"))
        self.assertEqual(result["note"], mcp.DELIVERY_NOTES["sent"])
        for said in ("Read it back", "do not repeat the call", "studio action=saved"):
            self.assertIn(said, result["note"])
        self.game.live.assert_called_once_with("lobby", "set", path="Workspace.Part", properties={"Anchored": True})
        self.assertIn("do not repeat the call", mcp.TOOLS["set_properties"][1])

    def test_the_verdict_survives_an_answer_too_long_to_show(self):
        self.game.live.return_value = delivery("partial", scripts=["x" * 100] * 1000, note="2 scripts were not sent.")
        response = call(self.game, "set_properties", path="Workspace.Part", properties={"Anchored": True})
        shown = json.loads(response["content"][0]["text"])
        self.assertIs(shown["truncated"], True)
        for said in ('"ok":false', '"status":"partial"', "would apply the rest twice", "2 scripts were not sent."):
            self.assertIn(said, shown["preview"])

    def test_each_delivery_state_reads_as_what_it_is(self):
        states = (("sent", True), ("partial", True), ("session_ended", True), ("failed", False), ("not_needed", False))
        for status, recorded in states:
            with self.subTest(status=status):
                mcp.LIVE_EDITS.clear()
                answer = delivery(status)
                self.game.live.return_value = dict(answer)
                expected = {**answer, "source": "observer"}
                if status != "not_needed":
                    expected["note"] = mcp.DELIVERY_NOTES[status]
                self.assertEqual(self.set(), expected)
                self.assertEqual(self.key in mcp.LIVE_EDITS, recorded)
        # An observer older than these fields says nothing about delivery, so the edit counts as made.
        mcp.LIVE_EDITS.clear()
        self.game.live.return_value = {"ok": True, "path": "Workspace.Part"}
        self.assertEqual(self.set(), {"ok": True, "path": "Workspace.Part", "source": "observer"})
        self.assertIn(self.key, mcp.LIVE_EDITS)

    def test_sent_is_only_an_edit_that_left_whole(self):
        batch = {"batch": 1, "events": 3, "status": "unconfirmed"}
        gone, waiting = dict(batch, queued=70, left=70), dict(batch, queued=70, left=64)
        for fields, status, batch in (({}, "sent", batch), ({"local_ok": False}, "partial", batch),
                                      ({"not_replicated": ["SurfaceAppearance.ColorMap"]}, "partial", batch),
                                      ({}, "sent", gone), ({}, "unconfirmed", waiting), ({"local_ok": False}, "partial", waiting)):
            with self.subTest(fields=fields, batch=batch):
                answer = delivery("unconfirmed", **fields)
                answer["delivery"]["batches"] = [dict(batch)]
                self.game.live.return_value = answer
                result = self.set()
                self.assertEqual((result["ok"], result["delivery"]["status"]), (False, status))
                self.assertEqual(result["delivery"]["batches"], [{**batch, "status": status}])
                self.assertIs(result["delivery"]["retry_safe"], False)
                self.assertEqual(result["note"], mcp.DELIVERY_NOTES[status])

    def test_the_status_says_how_settled_the_copy_is_and_why_the_last_session_ended(self):
        copy = {"session": "tc1a-s2", "outgoing": 0, "still_s": 41.5, "idle_s": 12.0}
        end = {"reason": "timeout", "stage": "live", "at": 5, "after_s": 9.5, "not_left": 2}
        unsent = {"count": 1, "first": ["Workspace.Door.Name: not replicated"]}
        shown = mcp.summarize_observer({"state": "live", "copy": copy, "last_end": end, "unsent": unsent})
        self.assertEqual((shown["copy"], shown["last_end"], shown["unsent"]), (copy, end, unsent))
        # An older observer says nothing of them, and nothing is what a client reads.
        self.assertEqual(mcp.summarize_observer({"state": "live", "copy": None}), {"state": "live"})

    def test_a_call_that_got_no_reply_may_have_edited_the_place(self):
        silent = mcp.ToolError("observer API unreachable: timed out")
        silent.__cause__ = TimeoutError("timed out")
        refused = mcp.ToolError("Instance not found")
        refused.__cause__ = urllib.error.HTTPError("http://127.0.0.1/", 400, "Bad Request", {}, None)
        cut = mcp.ToolError("The observer's answer was cut")
        cut.__cause__ = ValueError("Expecting value")
        unheard = mcp.ToolError("observer API unreachable")
        unheard.__cause__ = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        for error, recorded in ((silent, True), (cut, True), (refused, False), (unheard, False),
                                (mcp.NotLive("state: stopped"), False)):
            with self.subTest(error=error):
                mcp.LIVE_EDITS.clear()
                self.game.live.side_effect = error
                with self.assertRaises(mcp.ToolError) as raised:
                    self.set()
                self.assertIs(raised.exception, error)
                self.assertEqual(self.key in mcp.LIVE_EDITS, recorded)
                self.assertEqual(getattr(error, "details", {}).get("code"), "delivery_unknown" if recorded else None)
                self.game.live.assert_called_once()
                self.game.live.reset_mock()

    def test_a_scratch_run_counts_as_one_only_when_the_observer_says_so(self):
        scratch = {"ok": True, "read_only": True, "result": 1}
        self.game.live.return_value = dict(scratch)
        self.assertEqual(mcp.tool_live_luau(self.game, {"code": "return 1", "read_only": True}),
                         {**scratch, "source": "observer"})
        self.game.live.assert_called_once_with("lobby", "run", code="return 1", read_only=True, timeout=None)
        self.assertNotIn(self.key, mcp.LIVE_EDITS)
        self.game.live.return_value = {"ok": True, "result": 1}
        result = mcp.tool_live_luau(self.game, {"code": "return 1", "read_only": True})
        self.assertEqual(result, {"scratch_confirmed": False, "note": mcp.SCRATCH_NOTE, "ok": True, "result": 1,
                                  "source": "observer"})
        self.assertEqual(list(result)[:2], ["scratch_confirmed", "note"])
        self.assertIn(self.key, mcp.LIVE_EDITS)
        self.game.live.return_value = delivery("unconfirmed")
        result = mcp.tool_live_luau(self.game, {"code": "return 1", "read_only": True})
        self.assertIs(result["scratch_confirmed"], False)
        self.assertEqual(result["note"], f"{mcp.SCRATCH_NOTE} {mcp.DELIVERY_NOTES['sent']}")
        self.assertIn("scratch_confirmed=false", mcp.TOOLS["live_luau"][1])

    def test_a_delete_and_code_on_the_live_place_need_confirm_every_time(self):
        self.game.live.return_value = delivery("unconfirmed", path="Workspace.Mine")
        mcp.tool_create_instance(self.game, {"class": "Folder", "parent": "Workspace", "name": "Mine"})
        self.game.live.assert_called_once_with("lobby", "create", parent="Workspace", name="Mine", properties=None,
                                               source=None, **{"class": "Folder"})
        # Having created the instance in this session does not stand for the confirmation.
        for arguments in ({"path": "Workspace.Mine"}, {"path": "Workspace.Mine", "confirm": False}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, "confirm: true"):
                mcp.tool_delete_instance(self.game, arguments)
        with self.assertRaisesRegex(mcp.ToolError, "confirm must be a boolean"):
            mcp.tool_delete_instance(self.game, {"path": "Workspace.Mine", "confirm": "true"})
        for arguments in ({"code": "workspace:ClearAllChildren()"}, {"code": "return 1", "read_only": "true"}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, "confirm: true"):
                mcp.tool_live_luau(self.game, arguments)
        self.game.live.assert_called_once()
        mcp.tool_delete_instance(self.game, {"path": "Workspace.Mine", "confirm": True})
        self.game.live.assert_called_with("lobby", "delete", path="Workspace.Mine")
        self.assertIn("every time", mcp.TOOLS["delete_instance"][1])

    def test_reading_the_undo_history_is_not_an_edit(self):
        self.game.observer_status = lambda place: {"state": "live", "session": "s1", "epoch": 1}
        self.game.live.return_value = {"undo": [], "redo": []}
        self.assertEqual(mcp.tool_undo(self.game, {"action": "history"}), {"undo": [], "redo": [], "source": "observer"})
        self.game.live.assert_called_once_with("lobby", "history")
        self.assertNotIn(self.key, mcp.LIVE_EDITS)
        self.game.live.side_effect = lambda place, operation, **fields: (
            {"undo": "set Workspace.Part", "redo": None} if operation == "history" else delivery("unconfirmed"))
        undone = mcp.tool_undo(self.game, {"label": "set Workspace.Part"})
        self.assertEqual((undone["note"], undone["source"]), (mcp.DELIVERY_NOTES["sent"], "observer"))
        self.game.live.assert_called_with("lobby", "undo")
        self.assertIn(self.key, mcp.LIVE_EDITS)


class BusyStudioTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.rows = []
        self.proxy = SimpleNamespace(call_tool=lambda name, arguments: {"studios": self.rows})

    def select(self, rows, selected, name="execute_luau"):
        self.rows = rows
        return mcp.select_studio(SimpleNamespace(), self.proxy, {"1"}, selected, name, False)

    def refusal(self, rows, selected, name="execute_luau"):
        with self.assertRaises(mcp.ToolError) as refused:
            self.select(rows, selected, name)
        return str(refused.exception)

    def test_a_window_that_does_not_respond_is_not_another_project(self):
        self.assertEqual(self.refusal([{"id": "s1", "name": "Game", "responsive": False}], "s1"), mcp.STUDIO_BUSY)
        self.assertEqual(self.refusal([{"id": "s1", "responsive": False}], "s1"), mcp.STUDIO_BUSY)
        for said in ("nothing was sent", "keep the same studio_id", "do not switch to another window"):
            self.assertIn(said, mcp.STUDIO_BUSY)
        self.assertNotIn("another place", mcp.STUDIO_BUSY)
        # A window that answers and names another place is another place. One that does not answer can list a
        # place it is leaving, so even the state read is told that Studio is not responding.
        other = {"id": "s1", "name": "Game", "placeId": "2", "responsive": False}
        for name in ("execute_luau", "get_studio_state"):
            with self.subTest(tool=name):
                self.assertEqual(self.refusal([other], "s1", name), mcp.STUDIO_BUSY_ELSEWHERE)
                answering = self.refusal([{**other, "responsive": True}], "s1", name)
                self.assertEqual(answering, "The selected studio_id belongs to another place or project.")
        for said in ("not responding", "Nothing was sent", "keep the same studio_id"):
            self.assertIn(said, mcp.STUDIO_BUSY_ELSEWHERE)
        self.assertNotIn("belongs to another", mcp.STUDIO_BUSY_ELSEWHERE)
        self.assertIn("reports no place ID", self.refusal([{"id": "s1", "name": "Game"}], "s1"))
        self.assertIn("Cannot identify a Studio session without a placeId", self.refusal([{"id": "s1"}], "s1"))

    def test_a_busy_window_of_this_place_gets_only_the_state_read(self):
        row = {"id": "s1", "name": "Game", "placeId": "1", "responsive": False}
        for selected in ("s1", None):
            with self.subTest(selected=selected):
                self.assertEqual(self.refusal([row], selected), mcp.STUDIO_BUSY)
                self.assertEqual(self.select([row], selected, "get_studio_state"), (row, {"s1": row}))
        awake = {**row, "responsive": True}
        self.assertEqual(self.select([awake], None), (awake, {"s1": awake}))

    def test_nothing_is_opened_beside_a_window_that_may_hide_this_place(self):
        ticks = itertools.count()
        clock = SimpleNamespace(monotonic=lambda: float(next(ticks)), time=time.time, sleep=lambda seconds: None)
        with mock.patch.object(mcp, "time", clock), mock.patch.object(mcp, "pause"):
            hidden = self.refusal([{"id": "s1", "name": "Game", "responsive": False}], None)
            absent = self.refusal([{"id": "s2", "name": "Other", "placeId": "2"}], None)
        for said in ("not responding", "Nothing was sent and nothing should be opened"):
            self.assertIn(said, hidden)
        self.assertNotIn("action=open", hidden)
        self.assertEqual(absent, "No open Studio has this place")


class PartialRunTests(unittest.TestCase):
    def report(self):
        return {"ok": False, "partial": True, "crashed": True, "exit_code": 3221225477, "exit_code_hex": "0xC0000005",
                "timed_out": False, "last_step": {"index": 3, "kind": "wait"}, "steps_omitted": 2,
                "summary": "Play ended without a complete report",
                "steps": [{"ok": True, "value": "x" * 500}] * 200,
                "visual": {"directory": "frames", "png_pattern": "frame-%04d.png", "frames_at_last_step": 12}}

    def test_the_preview_of_a_run_that_crashed_says_so(self):
        report = self.report()
        preview = mcp.play_preview(report)
        for field in ("partial", "crashed", "exit_code", "exit_code_hex", "timed_out", "last_step", "steps_omitted",
                      "summary", "visual"):
            with self.subTest(field=field):
                self.assertEqual(preview[field], report[field])
        self.assertNotIn("steps", preview)

    def test_a_long_partial_report_is_never_shown_as_a_success(self):
        report = self.report()
        job = SimpleNamespace(cancelled=False, error=None, report_json=None, result=report, isolated=False,
                              root=Path("disposable"), preload_steps=())
        with mock.patch.dict(mcp.PLAYS, {"run1": job}, clear=True), mock.patch.object(mcp, "CALLS", mcp.Calls()):
            answer = mcp.take_play_answer("run1", job, False, None)
            self.assertIs(mcp.PLAYS.get("run1"), job)
        expected = {"truncated": True, "run_id": "run1", "ok": False, "partial": True, "crashed": True,
                    "exit_code": 3221225477, "last_step": {"index": 3, "kind": "wait"}}
        self.assertEqual({field: answer.get(field) for field in expected}, expected)
        self.assertEqual(answer["next_offset"], 0)


class ObservedPlaceTests(unittest.TestCase):
    """The proof of sync against the bridge's own index and folders, in a disposable workspace nothing serves."""

    SESSION = {"place_id": 1, "mode": "Edit", "session": "fixture"}

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        config = {"version": 1, "installation_id": "0123456789abcdef", "minimum_observer_protocol": 1,
                  "port": 8647, "heartbeat_timeout_seconds": 20, "places": {"demo": {"place_id": 1}}}
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        self.workspace = bridge.Workspace(self.root)
        self.game = mcp.Game(self.root)
        self.enterContext(mock.patch.object(self.game, "bridge_alive", return_value=True))

    def observe(self, path, source):
        script = {"path": path, "source": source, "instance_path": path.removesuffix(".luau").replace("/", "."),
                  "metadata": {"instance_id": "fixture-1"}, "sync_status": "Bridge"}
        self.workspace.receive("/snapshot/start", dict(self.SESSION, count=1))
        self.workspace.receive("/snapshot/batch", dict(self.SESSION, scripts=[script]))
        self.workspace.receive("/snapshot/finish", self.SESSION)

    def wait(self, *paths):
        return mcp.tool_wait_synced(self.game, {"place": "demo", "paths": list(paths), "timeout": 0})

    def test_a_script_is_in_sync_only_while_its_file_holds_the_text_the_place_was_seen_with(self):
        path, text = "ReplicatedStorage/Kept.luau", "local kept = 1\nreturn kept -- é\n"
        self.observe(path, text)
        result = self.wait(path)
        self.assertEqual((result["all_synced"], result["files"][0]["state"], result["files"][0]["sha256"]),
                         (True, "in_sync", sha(text)))
        # A file the bridge never scans is absent from its list of changes, which proves nothing about it.
        notes = "ReplicatedStorage/Notes.txt"
        self.workspace.work_file("demo", notes).write_bytes(text.encode())
        for other, state in ((notes, "unverified"), ("ReplicatedStorage/Missing.luau", "not_found")):
            with self.subTest(path=other):
                mixed = self.wait(path, other)
                self.assertIs(mixed["all_synced"], False)
                self.assertEqual([item["state"] for item in mixed["files"]], ["in_sync", state])
        self.workspace.work_file("demo", path).write_bytes(b"return 2\n")
        result = self.wait(path)
        self.assertIs(result["all_synced"], False)
        self.assertNotIn(result["files"][0]["state"], ("in_sync", "applied"))


if __name__ == "__main__":
    unittest.main()
