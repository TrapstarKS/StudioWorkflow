"""finish: one call from the last saved file to a verdict, and at most one save. Disposable folders and mocks only."""

import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest import mock

from studioworkflow import bridge, finish, mcp, mcp_bridge, mcp_jobs, mcp_lanes, mcp_transport, observer_save
from studioworkflow import saved_content, studio_lifecycle, syntax

import test_bridge_live as live
from test_mcp_integrity import CURRENT, OFFLINE, STALE, Place, SyncCase, edited

TEXT = "return 1\n"
SAVED = {"place": "lobby", "via": "studio-mcp", "state": "saved", "version": 12}
WHOLE = {"place": "lobby", "state": "ready", "inventory": CURRENT, "in_sync": True, "matching": 3}


class Desk(Place):
    """A place that also compiles its files, saves and reads the saved version."""

    syntax, whole, receipt, holds = {"ok": True, "errors": []}, WHOLE, SAVED, True

    def bridge_health(self):
        return {"status": {"lobby": {"sync_pending": 0}}}

    def cli(self, command, *arguments):
        if command == "syntax":
            self.compiled = [value for flag, value in zip(arguments, arguments[1:]) if flag == "--path"]
        elif command == "studio-save":
            self.asked = arguments
        elif command != "studio-saved" and not (command == "verify" and self.whole):
            return super().cli(command, *arguments)
        self.commands.append(command)
        if command == "studio-saved":
            paths = [value.partition("=")[2] for value in arguments if str(value).startswith("--path=")]
            version = arguments[arguments.index("--version") + 1] if "--version" in arguments else 9
            return {"ok": self.holds, "place": "lobby", "version": version, "scripts": [
                {"path": path, "contained": self.holds, "version": version} for path in paths]}
        answer = {"syntax": self.syntax, "verify": self.whole, "studio-save": self.receipt}[command]
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)


class FinishCase(SyncCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(mcp.LIVE_EDITS, clear=True))
        self.lifecycle = self.enterContext(mock.patch.object(mcp, "studio_operation"))
        for name in ("A.luau", "B.luau"):
            self.write(name, TEXT)

    def desk(self, state=None, **answers):
        game = Desk(self.root, **(state or {}))
        for name, value in answers.items():
            setattr(game, name, value)
        return game

    def finish(self, game, **arguments):
        return mcp.tool_finish(game, {"place": "lobby", "paths": ["A.luau", "B.luau"], **arguments})


class InPlaceTests(FinishCase):
    def test_one_call_compiles_waits_and_proves_the_files(self):
        game = self.desk()
        result = self.finish(game)
        self.assertEqual((result["ok"], result["verdict"], result["checked"]), (True, "in_place", 2))
        self.assertEqual(game.compiled, ["A.luau", "B.luau"])
        self.assertNotIn("studio-save", game.commands)
        self.assertLess(len(json.dumps(result)), 300)

    def test_a_file_that_does_not_compile_is_answered_without_waiting(self):
        error = {"path": "A.luau", "line": 3, "message": "Expected 'end'"}
        game = self.desk(syntax={"ok": False, "errors": [error]})
        result = self.finish(game, save=True, confirm=True)
        self.assertEqual((result["ok"], result["verdict"], result["errors"], result["save"]),
                         (False, "syntax_error", [error], "not_asked"))
        self.assertEqual(game.commands, ["syntax"])

    def test_without_the_compiler_the_delivery_is_answered_and_says_so(self):
        result = self.finish(self.desk(syntax=RuntimeError("luau_check is not built")))
        self.assertEqual((result["ok"], result["syntax"], result["syntax_note"]),
                         (True, "not_checked", "luau_check is not built"))
        self.assertIn("nothing compiled them", result["next"])

    def test_without_the_compiler_nothing_is_saved(self):
        for paths in (["A.luau"], None):
            game = self.desk(syntax=RuntimeError("luau_check is not built"))
            result = self.finish(game, paths=paths, save=True, confirm=True)
            self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "in_place", "not_asked"))
            self.assertNotIn("studio-save", game.commands)

    def test_an_edit_on_its_way_is_pending_and_names_only_the_files_left(self):
        game = self.desk({"changes": [edited("A.luau", "modified")]})
        result = self.finish(game, timeout=0)
        self.assertEqual((result["ok"], result["verdict"], result["in_place"], result["not_in_place"]), (False, "pending", 1, 1))
        self.assertEqual([(row["path"], row["state"]) for row in result["files"]], [("A.luau", "pending")])
        self.assertIn("finish again", result["next"])

    def test_a_confirmed_write_of_an_older_text_is_pending(self):
        rows = [{"path": "A.luau", "state": "applied", "local_matches_place": False}, {"path": "B.luau", "state": "in_sync"}]
        with mock.patch.object(mcp, "tool_wait_synced", return_value={"files": rows}):
            result = self.finish(self.desk(), save=True, confirm=True)
        self.assertEqual((result["ok"], result["verdict"], result["not_in_place"], result["save"]), (False, "pending", 1, "not_asked"))

    def test_an_incomplete_wait_cannot_authorize_a_save(self):
        first, second = ({"path": name + ".luau", "state": "in_sync"} for name in ("A", "B"))
        for rows in ([], [first], [first, first], [first, {**second, "state": "applied"}]):
            game = self.desk()
            with self.subTest(rows=rows), mock.patch.object(mcp, "tool_wait_synced", return_value={"files": rows}):
                result = self.finish(game, save=True, confirm=True)
                self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "pending", "not_asked"))
                self.assertNotIn("studio-save", game.commands)

    def test_what_no_save_sends_is_not_in_place(self):
        game = self.desk({"changes": [edited("A.luau", "local_only")]})
        result = self.finish(game)
        self.assertEqual((result["verdict"], result["files"]), ("not_in_place", [{"path": "A.luau", "state": "local_only"}]))
        self.assertIn("create=true", result["note"])

    def test_a_file_that_needs_a_decision_is_listed_before_those_on_their_way(self):
        rows = [{"path": f"M{index}.luau", "state": "pending"} for index in range(30)]
        rows += [{"path": "Held.luau", "state": "pending", "sync": "held"}, {"path": "New.luau", "state": "local_only"}]
        with mock.patch.object(mcp, "tool_wait_synced", return_value={"files": rows}):
            result = self.finish(self.desk())
        self.assertEqual((result["verdict"], result["not_in_place"], len(result["files"])), ("not_in_place", 32, finish.LISTED))
        self.assertEqual([row["path"] for row in result["files"][:3]], ["Held.luau", "New.luau", "M0.luau"])

    def test_a_long_list_is_one_wait_and_an_unseen_file_proves_nothing(self):
        paths = [f"M{index}.luau" for index in range(401)]
        for path in paths:
            self.write(path, TEXT)
        asked = []

        def answer(game, a, **options):
            asked.append((a["paths"], options))
            return {"files": [{"path": path, "state": "unverified" if path == paths[300] else "in_sync"} for path in a["paths"]],
                    "inventory": STALE, "spent_ms": {"queue": 90, "delivery": 40}}

        with mock.patch.object(mcp, "tool_wait_synced", side_effect=answer):
            result = self.finish(self.desk(), paths=paths)
        self.assertEqual(asked, [(paths, {"rows_only": True})])
        self.assertEqual((result["ok"], result["verdict"], result["in_place"], result["not_in_place"], result["spent_ms"]),
                         (False, "offline", 400, 1, {"queue": 90, "delivery": 40}))
        self.assertEqual(self.finish(self.desk(), paths=paths)["checked"], len(paths))

    def test_a_list_cut_short_says_how_many_there_are(self):
        error = {"path": "A.luau", "line": 3, "message": "Expected 'end'"}
        result = self.finish(self.desk(syntax={"ok": False, "errors": [error] * 20, "error_count": 31, "truncated": True}))
        self.assertEqual((len(result["errors"]), result["error_count"]), (20, 31))

    def test_an_offline_place_proves_nothing(self):
        result = self.finish(self.desk({"changes": [edited("A.luau", "modified")], "sync": OFFLINE, "inventory": STALE}),
                             save=True, confirm=True)
        self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "offline", "not_asked"))

    def test_what_the_bridge_last_saw_is_not_a_decision_about_a_file(self):
        for inventory, state in ((STALE, "place_ahead"), ({"state": "absent", "age_seconds": None}, "unknown"), (STALE, None)):
            changes = [edited("A.luau", state)] if state else []
            result = self.finish(self.desk({"changes": changes, "sync": OFFLINE, "inventory": inventory}))
            self.assertEqual((result["ok"], result["verdict"]), (False, "offline"), (inventory, state))

    def test_a_file_saved_again_during_the_check_is_not_reported(self):
        game = self.desk()
        original = game.cli

        def later(command, *arguments):
            answer = original(command, *arguments)
            if command == "syntax":  # the compiled text is no longer the one that is delivered
                self.write("A.luau", "return 22222\n")
            return answer

        with mock.patch.object(game, "cli", side_effect=later):
            result = self.finish(game, save=True, confirm=True)
        self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "pending", "not_asked"))
        self.assertIn("changed while", result["next"])

    def test_replacing_the_compiled_file_with_the_same_size_and_time_blocks_a_save(self):
        game = self.desk()
        original = game.cli
        file, replacement = self.files / "A.luau", self.files / "new.tmp"
        stamp = file.stat().st_mtime_ns

        def later(command, *arguments):
            answer = original(command, *arguments)
            if command == "syntax":
                replacement.write_bytes(b"return 2\n")
                os.utime(replacement, ns=(stamp, stamp))
                replacement.replace(file)
                (self.files.parent / "Source" / file.name).write_bytes(file.read_bytes())
            return answer

        with mock.patch.object(game, "cli", side_effect=later):
            result = self.finish(game, save=True, confirm=True)
        self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "pending", "not_asked"))
        self.assertNotIn("studio-save", game.commands)

    def test_without_paths_an_edit_of_any_file_during_the_check_is_not_reported(self):
        game = self.desk()
        original = game.cli

        def later(command, *arguments):
            if command == "verify":  # sent and confirmed meanwhile, but this text was never compiled
                self.write("B.luau", "return return\n")
            return original(command, *arguments)

        with mock.patch.object(game, "cli", side_effect=later):
            result = self.finish(game, paths=None, save=True, confirm=True)
        self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "pending", "not_asked"))

    def test_without_paths_the_whole_place_is_compiled_and_compared(self):
        game = self.desk()
        result = self.finish(game, paths=None)
        self.assertEqual((result["verdict"], result["checked"], game.compiled), ("in_place", 3, []))
        self.assertIn("verify", game.commands)
        ahead = {**WHOLE, "in_sync": False, "local_only_count": 1, "local_only": ["New.luau"], "differing_count": 0}
        result = self.finish(self.desk(whole=ahead), paths=None)
        self.assertEqual((result["ok"], result["verdict"], result["local_only"]), (False, "not_in_place", ["New.luau"]))
        self.assertNotIn("differing_count", result)
        for state, verdict in (("delivered", "pending"), ("uncertain", "not_in_place")):
            going = {**WHOLE, "in_sync": False, "pending_writes_count": 1, "pending_writes": [{"path": "A.luau", "state": state}]}
            result = self.finish(self.desk(whole=going), paths=None)
            self.assertEqual((result["ok"], result["verdict"], result["pending_writes"]),
                             (False, verdict, going["pending_writes"]))
        for state, verdict in (("offline", "offline"), ("refreshing", "pending"), ("play", "pending")):
            for in_sync in (False, True):  # equal to what was last seen proves nothing of the place as it is now
                report = {**WHOLE, "state": state, "in_sync": in_sync, "inventory": STALE}
                self.assertEqual(self.finish(self.desk(whole=report), paths=None)["verdict"], verdict)


class SaveTests(FinishCase):
    def save(self, game, **arguments):
        return self.finish(game, save=True, confirm=True, **arguments)

    def test_it_saves_only_with_both_flags(self):
        game = self.desk()
        for arguments in ({"save": True}, {"notes": "x"}, {"save": "yes", "confirm": True}, {"save": True, "confirm": 1}):
            with self.subTest(arguments=arguments), self.assertRaises(mcp.ToolError):
                self.finish(game, **arguments)
        self.assertEqual(game.commands, [])
        self.finish(game, confirm=True)
        self.assertNotIn("studio-save", game.commands)

    def test_a_save_is_asked_once_and_its_own_version_is_compared(self):
        game = self.desk()
        result = self.save(game, notes="Checkpoint")
        self.assertEqual((result["ok"], result["verdict"], result["version"], result["receipt_confirmed"], result["saved_content"]),
                         (True, "saved", 12, True, "sha256"))
        self.assertEqual(result["saved_files"], 2)
        self.assertIn("--notes=Checkpoint", game.asked)
        self.assertEqual([name for name in game.commands if name.startswith("studio")], ["studio-save", "studio-saved"])

    def test_an_unknown_save_is_never_repeated(self):
        lost = {"place": "lobby", "via": "studio-mcp", "state": "unconfirmed", "message": "No reply"}
        for receipt, holds, verdict, ok in ((lost, False, "save_unknown", False), (lost, True, "content_saved", True),
                                            (OSError("connection reset"), True, "save_unknown", False), ({}, True, "save_unknown", False)):
            with self.subTest(receipt=receipt, holds=holds):
                game = self.desk(receipt=receipt, holds=holds)
                result = self.save(game)
                self.assertEqual((result["ok"], result["verdict"]), (ok, verdict))
                self.assertTrue(result["next"].startswith("Do not save again."))
                self.assertIsNot(result.get("receipt_confirmed"), True)
                self.assertEqual(game.commands.count("studio-save"), 1)

    def test_an_unknown_save_state_is_not_a_refusal(self):
        game = self.desk(receipt={"place": "lobby", "via": "studio-mcp", "state": "delivery_unknown"})
        result = self.save(game)
        self.assertEqual((result["ok"], result["verdict"]), (False, "save_unknown"))
        self.assertTrue(result["next"].startswith(finish.NEVER_AGAIN))
        self.assertEqual(game.commands.count("studio-save"), 1)

    def test_a_receipt_that_names_no_version_confirms_no_save(self):
        result = self.save(self.desk(receipt={key: value for key, value in SAVED.items() if key != "version"}))
        self.assertEqual((result["verdict"], result["receipt_confirmed"]), ("content_saved", False))
        self.assertEqual(self.save(self.desk(receipt={**SAVED, "state": "nothing_new", "version": None}))["verdict"], "saved")

    def test_invalid_or_read_only_receipt_does_not_confirm_a_save(self):
        for fields in ({"version": 0}, {"version": -1}, {"version": True}, {"read_only": True}):
            with self.subTest(fields=fields):
                game = self.desk(receipt={**SAVED, **fields})
                result = self.save(game, paths=None)
                self.assertEqual((result["ok"], result["verdict"], result["receipt_confirmed"]),
                                 (False, "save_unknown", False))
                self.assertEqual(game.commands.count("studio-save"), 1)

    def test_a_mismatched_saved_comparison_is_not_content_proof(self):
        for wrong_path, ok in (("A.luau", True), ("Other.luau", True), ("B.luau", False)):
            with self.subTest(path=wrong_path, ok=ok):
                game = self.desk()
                original = game.cli

                def wrong(command, *arguments):
                    answer = original(command, *arguments)
                    if command == "studio-saved":
                        answer["scripts"][1]["path"] = wrong_path
                        answer["ok"] = ok
                    return answer

                with mock.patch.object(game, "cli", side_effect=wrong):
                    result = self.save(game)
                self.assertEqual((result["ok"], result["verdict"]), (False, "saved_not_compared"))
                self.assertTrue(result["next"].startswith(finish.NEVER_AGAIN))
                self.assertEqual(game.commands.count("studio-save"), 1)

    def test_save_says_saved_only_with_a_receipt(self):
        later = {**SAVED, "receipt_confirmed": False, "proof": "cloud_version_after_script_edit"}
        for receipt in (later, {**SAVED, "via": "file_menu"}, {**SAVED, "place": "other"}, {**SAVED, "state": "nothing_new", "error": "lost"}):
            for paths in (["A.luau"], None):
                with self.subTest(receipt=receipt, paths=paths):
                    result = self.save(self.desk(receipt=receipt), paths=paths)
                    self.assertEqual((result["save"], result["receipt_confirmed"], result["version"]), ("unconfirmed", False, 12))
        self.assertEqual(self.save(self.desk())["save"], "saved")

    def test_a_save_held_back_by_an_older_one_without_an_answer_is_unknown(self):
        game = self.desk(receipt=observer_save.previous_unconfirmed("lobby"))
        result = self.save(game)
        self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "save_unknown", "not_asked"))
        self.assertTrue(result["next"].startswith("Do not save again."))
        self.assertNotIn("studio-saved", game.commands)

    def test_a_save_that_was_not_made_is_said(self):
        for receipt in ({"place": "lobby", "via": "autosave", "state": "waiting_for_autosave"},
                        {"place": "lobby", "state": "needs_user_action", "message": "Check that Play has stopped."},
                        {"place": "lobby", "via": "studio-mcp", "state": "needs_user_action", "error": "Two Studios"}):
            game = self.desk(receipt=receipt)
            result = self.save(game)
            self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "not_saved", receipt["state"]))
            self.assertTrue(result["next"])
            self.assertIn(receipt.get("message", ""), result["next"])
            self.assertNotIn("studio-saved", game.commands)

    def test_a_save_that_the_observer_refused_says_what_ends_the_refusal(self):
        for code, needed in (("save_state_busy", "resolve_save"), ("prior_save_uncertain", "resolve_save"),
                             ("sync_paused", "pause_sync paused=false"), ("unsupported_notes", "without notes")):
            result = self.save(self.desk(receipt=observer_save._answer("lobby", "blocked", code)))
            self.assertEqual((result["verdict"], result["save"], result["code"]), ("not_saved", "blocked", code))
            self.assertIn(needed, result["next"])

    def test_a_version_that_lacks_a_file_is_not_a_finished_task(self):
        result = self.save(self.desk(holds=False))
        self.assertEqual((result["ok"], result["verdict"], result["version"]), (False, "saved_differs", 12))
        self.assertEqual(result["files"][0], {"path": "A.luau", "contained": False})

    def test_many_files_that_a_version_lacks_are_counted(self):
        paths = [f"M{index}.luau" for index in range(40)]
        for path in paths:
            self.write(path, TEXT)
        result = self.save(self.desk(holds=False), paths=paths)
        self.assertEqual((result["verdict"], len(result["files"]), result["file_count"]), ("saved_differs", 20, 40))

    def test_a_busy_place_is_not_asked(self):
        for unconfirmed, verdict in ((False, "not_saved"), (True, "save_unknown")):
            self.lifecycle.side_effect = studio_lifecycle.Busy({"phase": "saving", "unconfirmed_receipt": unconfirmed})
            game = self.desk()
            result = self.save(game)
            self.assertEqual((result["verdict"], result["save"]), (verdict, "not_asked"))
            self.assertEqual("Ask for the save again after it ends" in result["next"], not unconfirmed)
            self.assertNotIn("studio-save", game.commands)

    def test_many_files_are_compared_in_the_same_version(self):
        paths = [f"M{index}.luau" for index in range(40)]
        for path in paths:
            self.write(path, TEXT)
        game = self.desk()
        result = self.save(game, paths=paths)
        self.assertEqual((result["verdict"], result["version"]), ("saved", 12))
        self.assertEqual(game.commands.count("studio-saved"), 2)

    def test_a_sync_that_does_not_end_is_answered_by_the_call_that_asked_for_the_save(self):
        game = self.desk({"changes": [edited("A.luau", "modified")]})
        call = mock.Mock(abandoned=False)
        with mock.patch.object(mcp, "CALL_SECONDS", 5.05), mock.patch.object(mcp.Calls, "current", return_value=call):
            result = self.save(game, timeout=600)
        self.assertEqual((result.get("verdict"), result.get("save")), ("pending", "not_asked"))
        self.assertLess(result["seconds"], 4)
        self.assertNotIn("studio-save", game.commands)

    def test_a_cancelled_call_saves_nothing(self):
        game = self.desk()
        with mock.patch.object(mcp.Calls, "gave_up", return_value=True):
            result = self.save(game)
        self.assertEqual((result["verdict"], result["save"]), ("not_saved", "not_asked"))
        self.assertNotIn("studio-save", game.commands)

    def test_a_call_cancelled_while_the_sync_settles_asked_no_save(self):
        game, cancelled = self.desk(), []
        game.bridge_health = lambda: cancelled.append(True) or {"status": {"lobby": {"sync_pending": 1}}}
        with mock.patch.object(mcp.Calls, "gave_up", side_effect=lambda: bool(cancelled)):
            result = self.save(game)
        self.assertEqual((result["verdict"], result["save"]), ("not_saved", "not_asked"))
        self.assertNotIn("studio-save", game.commands)

    def test_a_file_saved_again_while_the_sync_settles_is_neither_waited_for_nor_saved(self):
        for arguments in ({}, {"paths": None}):
            with self.subTest(arguments=arguments):
                game, asked = self.desk(), []

                def health():  # the bridge starts to send a text that nobody compiled
                    asked.append(self.write("B.luau", f"return return {len(asked)}\n"))
                    return {"status": {"lobby": {"sync_pending": 1}}}

                game.bridge_health = health
                result = self.save(game, **arguments)
                self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "pending", "not_asked"))
                self.assertEqual((result["next"], len(asked)), (finish.CHANGED, 1))
                self.assertNotIn("studio-save", game.commands)

    def test_a_lost_team_create_answer_always_names_what_settles_it(self):
        lost = observer_save.answer("lobby", {"via": observer_save.VIA})
        for paths, holds, verdict in ((None, True, "save_unknown"), (["A.luau"], True, "content_saved"),
                                      (["A.luau"], False, "save_unknown")):
            result = self.save(self.desk(receipt=lost, holds=holds), paths=paths)
            self.assertEqual(result["verdict"], verdict)
            self.assertTrue(result["next"].startswith(finish.SETTLE), result["next"])
        game = self.desk(receipt=lost)
        original = game.cli
        game.cli = lambda command, *rest: (command == "studio-save" and self.write("A.luau", "return 22\n"),
                                           original(command, *rest))[1]
        result = self.save(game)
        self.assertEqual((result["ok"], result["verdict"]), (False, "saved_newer_text"))
        self.assertTrue(result["next"].startswith(finish.SETTLE), result["next"])

    def test_the_read_that_stands_in_for_a_save_is_no_save(self):
        read = {"place": "lobby", "via": "autosave", "state": "saved", "version": 12}
        for paths, holds, ok, verdict in ((["A.luau"], True, True, "content_saved"), (["A.luau"], False, False, "not_saved"),
                                          (None, True, False, "not_saved")):
            with self.subTest(paths=paths, holds=holds):
                result = self.save(self.desk(receipt=read, holds=holds), paths=paths)
                self.assertEqual((result["ok"], result["verdict"], result["save"]), (ok, verdict, "not_asked"))
                self.assertIn("saved nothing", result["next"])

    def test_a_file_that_could_not_be_compared_is_not_said_to_differ(self):
        result = self.save(self.desk(holds=None))
        self.assertEqual((result["ok"], result["verdict"], result["version"], result["saved_content"]),
                         (False, "saved_not_compared", 12, "not_compared"))
        self.assertEqual(result["files"][0], {"path": "A.luau", "contained": None})

    def test_deep_folders_fit_the_limit_of_one_read(self):
        paths = [f"ServerStorage/{'/'.join('abcdefghi')}/M{index}.luau" for index in range(32)]
        game, asked = self.desk(), []
        for path in paths:
            self.write(path, TEXT)
        original = game.cli
        game.cli = lambda command, *rest: (command == "studio-saved" and asked.append(
            [value.partition("=")[2] for value in rest if str(value).startswith("--path=")]), original(command, *rest))[1]
        self.assertEqual(self.save(game, paths=paths)["saved_files"], 32)
        self.assertEqual(sum(asked, []), paths)
        config = {"version": 1, "port": 1024, "installation_id": "0" * 16, "places": {"lobby": {"place_id": 7}}}
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        with mock.patch.object(saved_content.observer_save, "saved_hashes", return_value={}) as reader:
            for read in asked:  # the reader takes the paths
                self.assertEqual(len(saved_content.verify(self.root, "lobby", read, version=12)["scripts"]), len(read))
        self.assertEqual(reader.call_count, len(asked))

    def test_a_name_that_no_read_compares_leaves_the_other_files_compared(self):
        odd = ["ServerStorage/Shop%2Espec.luau", "ServerStorage/Shop~2.luau"]
        for path in ("ServerStorage/Shop.luau", *odd):
            self.write(path, TEXT)
        for path in odd:
            with self.assertRaisesRegex(ValueError, "canonical"):
                saved_content._target(Path(path))
        for paths, reads in ((["ServerStorage/Shop.luau", *odd], 1), (odd, 0)):
            game = self.desk()
            result = self.save(game, paths=paths)
            self.assertEqual((result["ok"], result["verdict"], result["version"]), (False, "saved_not_compared", 12))
            self.assertEqual([(row["path"], row["contained"]) for row in result["files"]], [(path, None) for path in odd])
            self.assertEqual(game.commands.count("studio-saved"), reads)

    def test_a_long_list_of_files_says_how_many_are_left(self):
        paths = [f"M{index}.luau" for index in range(40)]
        for path in paths:
            self.write(path, TEXT)
        result = self.save(self.desk(holds=False), paths=paths)
        self.assertEqual((len(result["files"]), result["not_proven"]), (finish.LISTED, 40))

    def test_a_save_that_goes_on_alone_shares_no_studio_connection(self):
        game, seen = self.desk(), []
        game._studio = object()
        original = game.cli
        with mock.patch.object(mcp, "tool_studio", side_effect=lambda own, a: seen.append(own._studio) or dict(SAVED)), \
                mock.patch.object(mcp.Calls, "current", return_value=mock.Mock(abandoned=False)):
            self.assertEqual(self.save(game)["verdict"], "saved")
        self.assertEqual(seen, [None])
        self.assertIsNotNone(game._studio)

    def test_a_save_longer_than_a_call_answers_its_handle_and_goes_on(self):
        self.enterContext(mock.patch.object(finish, "SAVE_MARGIN", 0))
        game, release = self.desk(), threading.Event()
        original = game.cli
        game.cli = lambda command, *rest: (command == "studio-save" and release.wait(30), original(command, *rest))[1]
        call = mock.Mock(abandoned=False)
        with mock.patch.object(mcp, "CALL_SECONDS", 0.05), mock.patch.object(mcp.Calls, "current", return_value=call):
            seen = self.save(game)
            self.assertEqual((seen["state"], seen["action"]), ("running", "finish"))
            with self.assertRaisesRegex(ValueError, "in progress"):
                self.save(game)
            release.set()
            ended = mcp_jobs.wait(game.root, "lobby", seen["job_id"], 30, mock.Mock(gave_up=lambda: False))
        self.assertEqual((ended["state"], ended["result"]["verdict"]), ("finished", "saved"))
        self.assertEqual(game.commands.count("studio-save"), 1)


class RealBridgeTests(live.LiveCase):
    """The real index, HTTP bridge, wait and comparison. Only the editor is played by the test."""

    def setUp(self):
        super().setUp()
        self.ws.config["port"] = 0
        server = bridge.make_server(self.ws)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        settings = self.root / "studio-workflow.json"
        config = {**json.loads(settings.read_text(encoding="utf-8")), "port": server.server_port}
        settings.write_text(json.dumps(config), encoding="utf-8")
        self.ws.config["port"] = server.server_port
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.check = self.enterContext(mock.patch.object(syntax, "check_syntax", return_value={"ok": True, "errors": []}))
        self.open()

    def finish(self, **arguments):
        return mcp.call_tool(self.game, "finish", {"place": "main", **arguments})

    def test_the_place_and_its_files_are_proven_by_the_bridge(self):
        self.local("return 1\n")
        for arguments in ({"paths": [self.path]}, {"paths": [f"studio/main/Files/{self.path}"]}, {}):
            result = self.finish(**arguments)
            self.assertEqual((result["ok"], result["verdict"], result["checked"]), (True, "in_place", 1), result)

    def test_a_hold_on_a_file_that_equals_the_place_is_shown(self):
        """It refuses every Team Create save, and no list of differences has the file."""
        self.local("return 1\n")
        for action, held in (("checkout", True), ("release", False)):
            mcp.call_tool(self.game, "hold", {"action": action, "path": self.path, "place": "main"})
            listed = mcp.call_tool(self.game, "status", {"place": "main"})["places"]["main"].get("held", [])
            self.assertEqual([row["path"] for row in listed], [self.path] if held else [])
            waited = mcp.call_tool(self.game, "wait_synced", {"paths": [self.path], "place": "main"})
            self.assertEqual((waited["files"][0]["state"], waited["files"][0].get("held", False)), ("in_sync", held))

    def test_a_blocked_file_comes_with_the_call_that_settles_it(self):
        """Each `next` is carried out as it is written, and then the same file is in place."""
        file = self.root / "studio/main/Files" / self.path

        def blocked(call):
            result = self.finish(paths=[self.path], timeout=0)
            self.assertEqual((result["verdict"], result["files"][0]["state"]), ("not_in_place", "blocked"))
            for said in (result["next"], result["files"][0]["next"]):
                self.assertIn(call.format(path=self.path), said)

        def settled():
            self.ws.auto_sync()
            self.assertEqual(self.finish(paths=[self.path])["verdict"], "in_place")

        def hold(**fields):
            mcp.call_tool(self.game, "hold", {"action": "rebase", "path": self.path, "place": "main", **fields})

        self.local("return 1\n")
        self.local("return 5\n")
        self.post("/changes", scripts=[self.record("return 9\n")])
        blocked('hold action=rebase path="{path}" place="main"')
        hold(keep="studio")
        settled()
        file.unlink()
        blocked('hold action=rebase path="{path}" place="main" keep=studio')
        hold(keep="studio")
        settled()
        for scope in ({"place": "main"}, {}):
            mcp.call_tool(self.game, "pause_sync", {"paused": True, **scope})
            self.local("return 5\n")
            blocked("pause_sync paused=false")
            mcp.call_tool(self.game, "pause_sync", {"paused": False, "confirm": True, **scope})
            self.local("return 9\n")
            settled()

    def test_files_prepared_during_a_pause_are_read_and_checked_but_sent_only_when_released(self):
        def call(tool, **arguments):
            return mcp.call_tool(self.game, tool, {"place": "main", **arguments})

        def sent():
            for later in (0, 60):
                self.ws.auto_sync(time.time() + later)
            with self.ws.connect() as connection:
                return [row["source"] for row in connection.execute("SELECT source FROM operations")]

        self.local("return 1\n")
        for scope in ({"place": "main"}, {}):
            mcp.call_tool(self.game, "pause_sync", {"paused": True, **scope})
        self.local("return 5\n")
        changes, checked = call("changes"), call("verify_sync")
        self.assertEqual(([row["path"] for row in changes["changes"]], changes["inventory"]["state"], checked["in_sync"]),
                         ([self.path], "current", False))
        self.assertIs(changes["outbound_paused"] and checked["outbound_paused"], True)
        self.assertIn("nothing listed here leaves the files", checked["note"])
        self.assertTrue(call("check_syntax", path=self.path)["ok"])
        self.assertEqual(call("read_script", path=self.path)["lines"][0]["text"], "return 5\n")
        for observed, tree, text in ((False, "Files", "5"), (True, "Source", "1")):
            found = call("search", query="return", observed=observed)
            self.assertEqual((found["search_tree"], text in found["results"][0]["excerpt"]), (tree, True))
        self.assertEqual(sent(), [])
        self.post("/disconnect")
        self.session = "observer-2"
        self.open()
        self.assertEqual(sent(), [], "a new session")

        call("pause_sync", paused=False)  # the pause of every place goes on
        with self.assertRaisesRegex(ValueError, f"1 saved file.*main/{self.path}.*confirm=true"):
            mcp.call_tool(self.game, "pause_sync", {"paused": False})
        self.assertEqual(sent(), [])
        call("hold", action="checkout", path=self.path)
        self.assertIs(mcp.call_tool(self.game, "pause_sync", {"paused": False})["outbound_paused"], False)
        self.assertEqual(sent(), [], "a file on hold stays")
        call("hold", action="release", path=self.path)
        call("pause_sync", paused=True)
        self.assertEqual(sent(), [])
        self.assertIs(call("pause_sync", paused=False, confirm=True)["outbound_paused"], False)
        self.assertEqual(sent(), ["return 5\n"])

    def test_a_list_of_several_requests_is_proven_by_the_real_bridge(self):
        records = [{**self.record("return 1\n"), "path": f"ReplicatedStorage/Many/Part{number}.luau",
                    "metadata": {"instance_id": f"many-{number}", "class": "ModuleScript"},
                    "instance_path": f"ReplicatedStorage.Many.Part{number}"} for number in range(450)]
        self.open(*records)
        paths = [record["path"] for record in records]

        def wait(**arguments):
            return mcp.call_tool(self.game, "wait_synced", {"place": "main", "paths": paths + paths[:3], "timeout": 0, **arguments})

        self.ws.archive_local_changes({})  # a bridge lists the files as it starts
        self.ws.auto_sync()
        whole = wait()
        self.assertEqual((whole["count"], whole["by_state"], whole["files"], whole["all_synced"], whole["place_in_sync"]),
                         (450, {"in_sync": 450}, [], True, True), whole)
        rows = wait(details=True)["files"]
        self.assertEqual((rows[0]["path"], rows[0]["class"], rows[0]["parent"]), (paths[0], "ModuleScript", "ReplicatedStorage/Many"))
        file = self.root / "studio/main/Files" / paths[320]
        file.write_text("return 2\n", encoding="utf-8", newline="")
        late = wait()
        self.assertEqual(([row["path"] for row in late["files"]], late["all_synced"], late["place_in_sync"]), ([paths[320]], False, False))

    def test_a_script_that_the_place_lost_is_made_again_not_rebased(self):
        self.local("return 1\n")
        self.ws.checkout("main", self.path)
        self.local("return 5\n")
        self.open(self.record(path="ReplicatedStorage/Other.luau"))
        self.ws.auto_sync()
        self.assertIn(f'apply create=true paths=["{self.path}"]', self.finish(paths=[self.path], timeout=0)["next"])
        self.assertNotIn("hint", self.ws.status("main")["main"]["sync_issues"][0])

    def test_with_automatic_sync_off_a_file_is_sent_by_name(self):
        settings = self.root / "studio-workflow.json"
        settings.write_text(json.dumps({**json.loads(settings.read_text(encoding="utf-8")), "auto_sync": False}), encoding="utf-8")
        self.ws.config["auto_sync"] = False
        self.local("return 5\n")
        result = mcp.call_tool(mcp.Game(self.root), "finish", {"place": "main", "paths": [self.path], "timeout": 0})
        self.assertEqual(result["next"], f'apply path="{self.path}" place="main"')

    def test_a_stopped_bridge_is_started_first(self):
        self.local("return 1\n")
        with (mock.patch.object(mcp_bridge, "AUTO_START", True), mock.patch.object(mcp_bridge, "due", return_value=False),
              mock.patch.object(mcp_bridge, "ensure", return_value=None) as ensure):
            self.assertEqual(self.finish(paths=[self.path])["verdict"], "in_place")
        ensure.assert_called_once_with(self.game)

    def test_a_save_held_back_by_another_one_names_what_tells_its_outcome(self):
        self.local("return 1\n")
        record = self.ws.state / "studio-main.state.json"
        for via in ("team-create", "studio-mcp"):
            asked, ended = threading.Event(), threading.Event()

            def other():
                with studio_lifecycle.operation(self.ws, "main", "save") as operation:
                    operation.update("saving", via=via)
                    asked.set()
                    ended.wait(30)

            waiting = self.background(other)
            self.assertTrue(asked.wait(10))
            cut = record.read_bytes()
            during = self.finish(paths=[self.path], save=True, confirm=True)
            ended.set()
            waiting()
            record.write_bytes(cut)  # as a process that died during its save leaves it
            after = self.finish(paths=[self.path], save=True, confirm=True)
            record.unlink()
            for result in (during, after):
                self.assertEqual((result["ok"], result["verdict"], result["save"]), (False, "save_unknown", "not_asked"), result)
                self.assertTrue(result["next"].startswith("Do not save again."))
            self.assertNotIn("resolve_save", during["next"])
            self.assertIn("resolve_save", after["next"], via)

    def test_an_edit_is_finished_when_the_editor_confirms_it(self):
        self.local("return 2\n")
        waiting = self.background(lambda: self.finish(paths=[self.path], timeout=20))
        deadline = time.monotonic() + 20
        while not (jobs := self.post("/heartbeat")["operations"]) and time.monotonic() < deadline:
            self.ws.auto_sync()
            time.sleep(0.05)
        self.confirm(jobs[0])
        self.assertEqual(waiting()[0]["verdict"], "in_place")
        self.local("return 3\n")
        left = self.finish(paths=[self.path], timeout=0)
        self.assertEqual((left["ok"], left["verdict"], left["files"][0]["path"]), (False, "pending", self.path))

    def sent(self, text):
        self.local(text)
        deadline = time.monotonic() + 20
        while not (jobs := self.post("/heartbeat")["operations"]) and time.monotonic() < deadline:
            self.ws.auto_sync()
            time.sleep(0.05)
        return jobs[0]

    def test_an_edit_taken_back_while_it_travels_is_not_in_place(self):
        self.local("return 1\n")
        job = self.sent("return 2\n")
        self.local("return 1\n")  # equal to the place, which is about to receive the other text
        with mock.patch.object(finish, "SYNC_SETTLES", 0.2):
            for arguments in ({"paths": [self.path], "timeout": 0}, {}, {"save": True, "confirm": True}):
                result = self.finish(**arguments)
                self.assertEqual((result["ok"], result["verdict"]), (False, "pending"), arguments)
            self.assertEqual(result["save"], "not_asked")
        self.confirm(job)
        self.assertEqual(self.ws.verify("main")["differing_count"], 1)

    def test_a_write_whose_answer_was_lost_is_told_with_and_without_paths(self):
        self.local("return 1\n")
        self.sent("return 2\n")
        self.local("return 1\n")
        self.open()  # a new inventory: the write of the old one never answered
        self.ws.auto_sync()
        for arguments in ({"paths": [self.path]}, {}):
            result = self.finish(**arguments)
            self.assertEqual((result["ok"], result["verdict"], result["files"][0]["state"]), (False, "not_in_place", "uncertain"))

    def test_without_paths_a_place_nobody_observes_says_so_and_counts_no_file(self):
        self.local("return 1\n")
        self.post("/heartbeat", mode="Play", epoch=3)
        result = self.finish()
        self.assertEqual((result["ok"], result["verdict"], result["next"]), (False, "pending", finish.NEXT["play"]))
        self.assertNotIn("in_place", result)
        self.post("/disconnect", mode="Play", epoch=3)
        result = self.finish()
        self.assertEqual((result["ok"], result["verdict"], result["next"]), (False, "offline", finish.NEXT["offline"]))
        self.assertNotIn("in_place", result)


class OrderTests(unittest.TestCase):
    def plan(self, name, **arguments):
        return mcp_lanes.plan(name, arguments, lambda place, studio=False: ("alpha", "main", ("main",)))

    def test_it_waits_as_wait_synced_and_saves_as_studio(self):
        self.assertEqual(self.plan("finish"), self.plan("wait_synced"))
        self.assertEqual(self.plan("finish", save=True, confirm=True), self.plan("studio", action="save"))

    def test_only_a_call_that_saves_nothing_is_sent_again_to_a_new_worker(self):
        self.assertTrue(mcp_transport.retry_safe("finish", {"paths": ["A.luau"]}))
        for save in (True, "true", None, 1):
            self.assertFalse(mcp_transport.retry_safe("finish", {"save": save}))


if __name__ == "__main__":
    unittest.main()
