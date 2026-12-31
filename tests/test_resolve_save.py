"""A save asked through Team Create whose receipt was lost, settled by the newest saved version."""

from contextlib import redirect_stdout
from datetime import datetime, timezone
from email.utils import formatdate
import io
import json
from pathlib import Path
import subprocess
import threading
import time
import unittest
from unittest.mock import Mock, patch

from studioworkflow import __main__ as cli
from studioworkflow import bridge, change, mcp, new_scripts, observer_save, packages, studio, studio_lifecycle

try:
    from tests import test_observer_save as base
except ImportError:
    import test_observer_save as base


class ResolveTests(base.ObserverCase):
    def setUp(self):
        super().setUp()
        self.transport.getresponse.side_effect = TimeoutError
        self.assertEqual(self.save()["state"], "unconfirmed")
        self.asked = studio_lifecycle.status(self.ws, "main")["save_requested_at"]
        self.transport.reset_mock()
        self.told = []
        self.transport.getresponse.side_effect = self.settled
        self.old = {self.path: bridge.digest(self.before)}
        self.versions = {17: (self.asked - 600, self.old), 18: (self.asked + 3, self.old)}
        self.reader = self.enterContext(patch.object(observer_save, "_saved_versions", side_effect=self.listed))
        self.content = self.enterContext(patch.object(observer_save, "_scripts_of",
                                                      side_effect=lambda ws, place, version: self.versions[version][1]))
        self.enterContext(patch.object(observer_save, "_LANDED_SECONDS", 0))

    def listed(self, ws, place, since, unsure=0.2):
        self.assertLessEqual(since, self.asked + 61)
        return [observer_save._Version(number, at - unsure, at + unsure)
                for number, (at, _) in sorted(self.versions.items(), reverse=True)]

    def edit(self, source):
        """Somebody edits the script of the place after the save was asked."""
        self.post("/changes", scripts=[self.script(source)], deleted=[])
        return {self.path: bridge.digest(source)}

    def settled(self, state="settled", **fields):
        data = json.loads(self.transport.request.call_args.args[2])
        self.told.append(data)
        return base.response({**{k: v for k, v in data.items() if k != "op"}, "state": state, "via": "team-create",
                              "receipt_confirmed": False, "retryable": False, **fields})

    def resolve(self):
        return mcp.call_tool(self.game, "studio", dict(action="resolve_save", place="main"))

    def rewrite(self, *drop, **changes):
        path = self.ws.state / "studio-main.state.json"
        record = {**json.loads(path.read_text(encoding="utf-8")), **changes}
        path.write_text(json.dumps({k: v for k, v in record.items() if k not in drop}), encoding="utf-8")
        return record

    def waiting(self):
        return bool(studio_lifecycle.status(self.ws, "main").get("unconfirmed_receipt"))

    def assert_still_blocked(self, code):
        result = self.resolve()
        self.assertEqual((result["state"], result["ok"], result["code"]), ("blocked", False, code))
        self.assertTrue(self.waiting())
        self.assertEqual(studio_lifecycle.status(self.ws, "main")["save_requested_at"], self.asked)

    def test_a_later_version_with_every_script_settles_the_save(self):
        result = self.resolve()
        self.assertEqual((result["state"], result["version"], result["observer"]), ("saved", 18, "settled"))
        self.assertIs(result["ok"], True)
        self.assertFalse(result["receipt_confirmed"] or result["instance_edits_verified"])
        self.assertFalse(self.waiting())
        self.assertFalse(studio_lifecycle.status(self.ws, "main").keys() & set(studio_lifecycle._REQUEST))
        self.assertEqual([row["op"] for row in self.told], ["save_settled"])
        self.assertEqual({k: self.told[0][k] for k in base.TARGET}, base.TARGET)
        self.assertEqual(self.resolve()["state"], "nothing_to_resolve")
        self.reader.assert_called_once()

    def test_a_damaged_observer_record_does_not_keep_the_receipt_open(self):
        """recover-observer asks for the receipt first, so the receipt cannot ask for the record."""
        (self.ws.state / "tc-main.json").write_bytes(bytes(670))
        with patch.object(observer_save, "_held", return_value=True):  # the process that waits for that receipt runs
            self.assertEqual(observer_save._settle_observer(self.ws, "main", studio._observer_started), "restart_required")
        with patch.object(observer_save, "_held", return_value=False):
            result = self.resolve()
        self.assertEqual((result["state"], result["version"], result["observer"]), ("saved", 18, "not_running"))
        self.assertFalse(self.waiting())

    def test_no_version_since_the_request_allows_a_new_save_without_the_content(self):
        del self.versions[18]  # Same scripts, but an instance edit may be what was never saved.
        result = self.resolve()
        self.assertEqual((result["state"], result["reason"]), ("not_saved", "no_version_since_the_request"))
        self.assertFalse(self.waiting())
        self.content.assert_not_called()

    def test_an_edit_after_the_save_does_not_hide_that_it_was_saved(self):
        self.edit(self.after)
        result = self.resolve()
        self.assertEqual((result["state"], result["version"], result["different"]), ("saved", 18, 1))
        self.assertEqual(result["paths"], [self.path])
        self.assertIn("changed since", result["next"])

    def test_a_later_save_of_the_place_as_it_is_now_settles_it_too(self):
        self.versions[18] = (self.asked + 3, {self.path: "0" * 64})
        self.versions[19] = (self.asked + 90, self.edit(self.after))
        result = self.resolve()
        self.assertEqual((result["state"], result["version"], result["different"]), ("saved", 19, 0))

    def test_versions_with_other_scripts_prove_nothing(self):
        for scripts in ({self.path: "0" * 64}, {**self.old, "ReplicatedStorage/Gone.luau": "1" * 64}, {}):
            with self.subTest(scripts=scripts):
                self.versions[18] = (self.asked + 3, scripts)
                self.assert_still_blocked("saved_scripts_differ")
        self.assertEqual(self.told, [])

    def test_the_clocks_can_be_too_close_to_tell(self):
        for apart in (-0.1, 0.1):
            self.versions[18] = (self.asked + apart, self.old)
            self.assert_still_blocked("version_time_uncertain")
        self.versions[18] = (self.asked - 0.3, self.old)
        self.assertEqual(self.resolve()["state"], "not_saved")

    def test_a_clock_set_after_the_request_never_dates_a_version_wrong(self):
        for moved, at, expected in ((-120, -60, "version_time_uncertain"), (-120, 3, "saved"), (-120, -130, "not_saved"),
                                    (30, 3, "version_time_uncertain"), (30, 33, "saved"), (30, -1, "too_soon")):
            with self.subTest(moved=moved, at=at), patch.object(studio_lifecycle._Operation, "settle"), \
                    patch.object(studio_lifecycle, "clock", return_value=self.rewrite()["save_clock"] + moved):
                self.versions[18] = (self.asked + at, self.old)
                result = self.resolve()
                self.assertEqual(result.get("code", result["state"]), expected)

    def test_after_a_restart_only_a_version_well_apart_from_the_request_is_proof(self):
        for at, expected in ((3, "version_time_uncertain"), (-3, "version_time_uncertain"), (70, "saved"), (-70, "not_saved")):
            with self.subTest(at=at), patch.object(studio_lifecycle._Operation, "settle"), \
                    patch.object(studio_lifecycle, "clock", return_value=self.asked + 300), \
                    patch.object(observer_save.time, "time", return_value=self.asked + 400), \
                    patch.object(studio_lifecycle, "uptime", return_value=0.0):
                self.versions[18] = (self.asked + at, self.old)
                result = self.resolve()
                self.assertEqual(result.get("code", result["state"]), expected)

    def test_a_recent_request_may_still_land_but_a_version_of_it_is_proof_at_once(self):
        with patch.object(observer_save, "_LANDED_SECONDS", 180):
            landed = self.versions.pop(18)
            self.assert_still_blocked("too_soon")
            self.versions[18] = landed
            self.assertEqual(self.resolve()["state"], "saved")

    def test_without_proof_the_block_stays(self):
        self.reader.side_effect = observer_save._Blocked("saved_versions_refused")
        self.assert_still_blocked("saved_versions_refused")
        for error in (ValueError, OSError, RuntimeError, KeyError, subprocess.TimeoutExpired("x", 1)):
            self.reader.side_effect = error
            self.assert_still_blocked("saved_version_unreadable")
        self.assertEqual(self.told, [])
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")

    def test_a_place_that_was_left_is_settled_by_what_the_request_recorded(self):
        self.post("/disconnect")
        with self.ws.connect() as db:
            self.assertEqual(db.execute("SELECT complete FROM sessions").fetchone()["complete"], 0)
        good, self.versions[18] = self.versions[18], (self.asked + 3, {self.path: "0" * 64})
        self.assertIn("connect", self.resolve()["next"])  # Another version would settle nothing: the place would.
        self.assert_still_blocked("sync_pending")
        self.versions[18] = good
        self.assertEqual(self.resolve()["state"], "saved")

    def test_an_observer_in_the_middle_of_something_gets_the_message_again(self):
        answers = iter([dict(state="blocked", code="bridge_busy"), dict(state="blocked", code="expired"), {}])
        self.transport.getresponse.side_effect = lambda: self.settled(**{"state": "settled", **next(answers)})
        with patch.object(observer_save.time, "sleep") as slept:
            self.assertEqual(self.resolve()["observer"], "settled")
        self.assertEqual((len(self.told), slept.call_count), (3, 2))

    def test_the_inventory_of_an_observer_that_was_killed_is_not_the_place_now(self):
        self.versions[18] = (self.asked + 3, {self.path: "0" * 64})
        self.assert_still_blocked("saved_scripts_differ")
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET heartbeat=heartbeat-3600")
        self.assert_still_blocked("sync_pending")

    def test_an_older_record_without_the_scripts_needs_the_place(self):
        self.rewrite("save_scripts")
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET complete=0")
        self.assert_still_blocked("sync_pending")
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET complete=1")
            db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                          VALUES('id','main',?,?,'one','','','uncertain',0)""", (base.SESSION, self.path))
        self.assert_still_blocked("sync_pending")

    def test_an_observer_still_waiting_for_team_create_keeps_the_block(self):
        self.transport.getresponse.side_effect = lambda: self.settled("blocked", code="save_state_busy")
        self.assert_still_blocked("observer_busy")
        self.transport.getresponse.side_effect = lambda: self.settled("blocked", code="session_unavailable")
        self.assertEqual(self.resolve()["observer"], "restart_required")  # Read-only or paused: it takes no message.

    def test_an_older_observer_must_restart(self):
        self.transport.getresponse.side_effect = lambda: base.response({"error": "unknown op save_settled"}, status=400)
        result = self.resolve()
        self.assertEqual((result["state"], result["observer"]), ("saved", "restart_required"))
        self.assertIn("disconnect and connect", result["next"])
        # The message goes again, and nobody asks for the versions twice.
        self.assertIn("disconnect and connect", self.resolve()["next"])
        self.transport.getresponse.side_effect = self.settled
        self.assertEqual((self.resolve()["observer"], self.reader.call_count), ("settled", 1))

    def test_an_observer_that_reconnects_keeps_the_block(self):
        self.write_status(state="reconnecting")
        self.assert_still_blocked("observer_busy")

    def test_the_key_never_goes_to_a_port_of_another_process(self):
        self.process.return_value = None
        self.assertEqual(observer_save._settle_observer(self.ws, "main", studio._observer_started), "restart_required")
        self.transport.request.assert_not_called()

    def test_without_an_observer_the_version_still_settles_it(self):
        self.record.unlink()
        result = self.resolve()
        self.assertEqual((result["state"], result["observer"]), ("saved", "not_running"))
        self.transport.request.assert_not_called()

    def test_a_record_of_an_older_version_dates_the_request_by_its_operation(self):
        record = self.rewrite("save_requested_at", "save_clock", "save_scripts")
        self.assertEqual((record["phase"], record["started_at"] <= self.asked <= record["updated_at"]), ("saving", True))
        path = self.ws.state / "studio-main.state.json"
        kept = json.dumps({**json.loads(path.read_text(encoding="utf-8")), "updated_at": record["started_at"] + 20})
        for at, expected in ((10, "version_time_uncertain"), (-1, "too_soon"), (21, "saved")):
            path.write_text(kept, encoding="utf-8")
            self.versions[18] = (record["started_at"] + at, self.old)
            result = self.resolve()
            self.assertEqual(result.get("code", result["state"]), expected)

    def test_a_request_without_a_time_is_settled_only_by_a_version_after_it(self):
        self.rewrite("save_requested_at", "save_clock", state="blocked", phase="checking_observer",
                     code="previous_save_unconfirmed", started_at=self.asked + 60, updated_at=self.asked + 61)
        result = self.resolve()  # Version 18 may be of the request or from before it.
        self.assertEqual((result["state"], result["code"]), ("blocked", "request_time_unknown"))
        self.assertTrue(self.waiting())
        self.versions[19] = (self.asked + 90, self.old)
        self.assertEqual((self.resolve()["state"], self.reader.call_count), ("saved", 2))

    def test_an_instance_edit_after_the_version_is_named(self):
        mcp.LIVE_EDITS[(str(self.game.root), "main")] = self.asked + 30
        self.addCleanup(mcp.LIVE_EDITS.clear)
        result = self.resolve()
        self.assertIs(result["instance_edits_from_this_server"]["pending_save"], True)
        self.assertIn("may not hold it", result["note"])
        self.assertNotIn("No other save", json.dumps(result))

    def test_a_refused_save_keeps_the_time_of_the_first(self):
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")
        self.assertEqual(studio_lifecycle.status(self.ws, "main")["save_requested_at"], self.asked)
        self.assertEqual(self.resolve()["state"], "saved")

    def test_a_save_that_studio_was_asked_for_tells_no_observer(self):
        self.rewrite(receipt_via="studio-mcp")
        result = self.resolve()
        self.assertEqual((result["state"], result["version"]), ("saved", 18))
        self.assertNotIn("observer", result)
        self.assertFalse(self.waiting() or self.told)

    def test_a_version_with_other_scripts_is_named_and_never_accepted(self):
        for via in ("team-create", "studio-mcp"):
            with self.subTest(via=via):
                self.rewrite(receipt_via=via)
                self.versions[18] = (self.asked + 3, {self.path: "0" * 64})
                result = self.resolve()
                self.assertEqual((result["code"], result["newest_version"]), ("saved_scripts_differ", 18))
                self.assertNotIn("version", result)
                self.assertTrue(self.waiting())

    def test_a_version_between_the_request_and_the_newest_is_not_called_the_newest(self):
        self.versions[19] = (self.asked + 60, {self.path: "0" * 64})
        result = self.resolve()
        self.assertEqual((result["state"], result["version"], result["newest_version"]), ("saved", 18, 19))
        self.assertIn("Version 19 is newer", result["next"])

    def local_edit(self):
        file = self.ws.work_file("main", self.path)
        file.write_text(self.after, encoding="utf-8", newline="")
        return bridge.digest(self.after)

    def queued(self):
        with self.ws.connect() as db:
            return db.execute("SELECT count(*) FROM operations").fetchone()[0]

    def test_an_edit_waits_for_the_lost_answer_and_goes_once_it_is_settled(self):
        wanted = self.local_edit()
        with self.assertRaises(bridge.ApplyConflict) as refused:
            self.ws.queue_apply("main", self.path)
        self.assertEqual(refused.exception.details["code"], "save_unconfirmed")
        self.assertIn("resolve_save", str(refused.exception))
        self.ws.config["auto_sync"] = True
        self.assertEqual(self.ws.queue_apply("main", self.path, automatic=True, expected_hash=wanted), {"state": "waiting"})
        file, = self.ws._wait_answer("main", [self.path])["files"]
        self.assertEqual((file["state"], "resolve_save" in file["detail"]), ("blocked", True))
        def changed():
            with self.ws.connect() as db:
                change.source(self.ws, db, "main", self.path)
        for refuse in (changed, lambda: mcp.refuse_unsettled_save(self.game, "main"),
                       lambda: new_scripts.plan(self.ws, "main", ["ReplicatedStorage/New.luau"])):
            with self.assertRaisesRegex((ValueError, mcp.ToolError), "resolve_save"):
                refuse()
        self.assertEqual(self.queued(), 0)
        self.assertEqual(self.resolve()["state"], "saved")
        self.assertEqual(self.ws.queue_apply("main", self.path, automatic=True, expected_hash=wanted)["state"], "queued")

    def test_edits_go_again_where_only_a_newer_version_can_settle_the_save(self):
        self.local_edit()
        self.versions[18] = (self.asked + 3, {self.path: "0" * 64})
        self.assert_still_blocked("saved_scripts_differ")
        self.assertEqual(self.ws.queue_apply("main", self.path)["state"], "queued")
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")
        self.assertTrue(self.waiting())

    def test_a_save_that_a_call_still_waits_for_holds_only_the_automatic_edits(self):
        self.resolve()
        asked, ended = threading.Event(), threading.Event()

        def other():
            with studio_lifecycle.operation(self.ws, "main", "save") as operation:
                operation.update("saving", via="team-create")
                asked.set()
                ended.wait(10)
                operation.finish({"via": "team-create", "state": "saved", "receipt_confirmed": True})
        saving = threading.Thread(target=other)
        saving.start()
        self.assertTrue(asked.wait(10))
        seen = [studio_lifecycle.holds_edits(self.ws, "main", going=going) for going in (True, False)]
        ended.set()
        saving.join(10)
        self.assertEqual(seen, [True, False])
        self.assertFalse(studio_lifecycle.holds_edits(self.ws, "main", going=True))

    def test_edits_stay_free_after_the_next_refused_save_when_only_a_newer_version_settles(self):
        self.assertTrue(studio_lifecycle.holds_edits(self.ws, "main", going=True))
        self.versions[18] = (self.asked + 3, {self.path: "0" * 64})
        self.assertEqual(self.resolve()["code"], "saved_scripts_differ")
        self.assertFalse(studio_lifecycle.holds_edits(self.ws, "main", going=True))
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")
        self.assertTrue(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"])
        self.assertFalse(studio_lifecycle.holds_edits(self.ws, "main", going=True))
        with studio_lifecycle.operation(self.ws, "main", "change"):
            self.assertFalse(studio_lifecycle.holds_edits(self.ws, "main", going=True))
        # a new save starts without what the settled one left
        with studio_lifecycle.operation(self.ws, "main", "save") as operation:
            operation.settle()
            operation.update("saving", via="team-create")
            self.assertTrue(studio_lifecycle.holds_edits(self.ws, "main", going=True))
            operation.finish({"via": "team-create", "state": "unconfirmed"})
        self.assertTrue(studio_lifecycle.holds_edits(self.ws, "main", going=True))

    def test_a_damaged_record_holds_no_edit_that_nothing_could_release(self):
        (self.ws.state / "studio-main.state.json").write_bytes(b"\0" * 64)
        self.assertFalse(studio_lifecycle.holds_edits(self.ws, "main"))
        with self.assertRaises(studio_lifecycle.InvalidState):
            studio.save_place(self.ws, "main")

    def test_the_cli_reports_a_block_as_a_failure(self):
        self.reader.side_effect = observer_save._Blocked("studio_account_unavailable")
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["studio-resolve-save", "--root", str(self.root), "--place", "main", "--no-progress"])
        self.assertEqual((code, json.loads(output.getvalue())["code"]), (1, "studio_account_unavailable"))


class ReadSavedTests(unittest.TestCase):
    LIST = dict(place_id=1, versions=[{"version": 17, "created": "2026-12-25T02:00:00Z"},
                                      {"version": 18, "created": "2026-12-25T02:12:58.5Z"}],
                clock=[[999.0, "Fri, 25 Dec 2026 02:19:59 GMT", 999.2], [999.4, "Fri, 25 Dec 2026 02:20:00 GMT", 999.5]])
    CONTENT = dict(place_id=1, version=18, created="2026-12-25T02:12:58.5Z", scripts={"ReplicatedStorage/A.luau": "a" * 64})

    def read(self, output, code=0, version=None):
        ws = Mock(root=Path("game"), config={"places": {"main": {"place_id": 1}}})
        raw = output if isinstance(output, bytes) else json.dumps(output).encode()
        with patch.object(observer_save.binaries, "cargo_binary", return_value="studioworkflow-tc"), \
                patch.object(observer_save.subprocess, "run", return_value=Mock(stdout=raw, returncode=code)) as run:
            result = (observer_save._scripts_of(ws, "main", version) if version else observer_save._saved_versions(ws, "main", 1798164780.0))
        self.assertEqual(run.call_args.args[0][5:], ["--read-saved", *(["--version", str(version)] if version else ["--back-to", "2026-12-25T01:58:00"])])
        return result

    def test_the_turn_of_a_second_dates_the_versions_closely(self):
        newest, older = self.read(self.LIST)
        # 02:20:00 began between 999.0, when 02:19:59 was still to be told, and 999.5.
        self.assertEqual((newest.number, older.number), (18, 17))
        self.assertAlmostEqual(newest.earliest, 999.0 - 421.5, 3)
        self.assertAlmostEqual(newest.latest, 999.5 - 421.5, 3)

    def test_one_answer_leaves_a_second_open(self):
        newest = self.read({**self.LIST, "clock": self.LIST["clock"][1:]})[0]
        self.assertAlmostEqual(newest.latest - newest.earliest, 1.1, 3)

    def test_a_clock_set_between_the_questions_keeps_the_last_one(self):
        newest = self.read({**self.LIST, "clock": [[10.0, "Fri, 25 Dec 2026 02:19:59 GMT", 10.1], *self.LIST["clock"][1:]]})[0]
        self.assertAlmostEqual(newest.latest, 999.5 - 421.5, 3)

    def test_the_scripts_of_a_version(self):
        self.assertEqual(self.read(self.CONTENT, version=18), self.CONTENT["scripts"])
        for wrong in (dict(place_id=2), dict(version=17), dict(scripts=[]), dict(scripts={"A.luau": "a"})):
            with self.subTest(wrong=wrong), self.assertRaises((ValueError, TypeError)):
                self.read({**self.CONTENT, **wrong}, version=18)

    def test_nothing_else_is_a_list(self):
        for output, code, expected in ((b"", 2, "observer_update_required"),
                                       ({"place_id": 1, "error": "saved_versions_refused"}, 1, "saved_versions_refused"),
                                       ({"error": "Not a code"}, 1, "saved_version_unreadable"),
                                       (self.LIST, 1, "saved_version_unreadable")):
            with self.subTest(expected=expected), self.assertRaisesRegex(observer_save._Blocked, f"^{expected}$"):
                self.read(output, code)
        for wrong in (dict(place_id=2), dict(versions=[]), dict(versions=[{"version": True, "created": "2026-12-25T02:00:00Z"}]),
                      dict(versions=[{"version": 1, "created": "yesterday"}]), dict(clock=[]), dict(clock=[["1", "now", 2]])):
            with self.subTest(wrong=wrong), self.assertRaises((ValueError, TypeError)):
                self.read({**self.LIST, **wrong})


class WithoutKeyTests(base.ObserverCase):
    """studio action=saved in a workspace without package_api_key_file."""

    def setUp(self):
        super().setUp()
        packages.read_key.side_effect = packages.APIKeyError("Set package_api_key_file with init --package-key-file PATH")
        self.ask = self.enterContext(patch.object(observer_save, "_ask_versions", side_effect=self.reader))
        self.versions = {17: 7200, 18: 600}
        self.scripts = {self.path: bridge.digest(self.before)}

    def reader(self, ws, place, *options, timeout=None):
        self.limit = timeout
        if options[0] == "--version":
            return {"version": int(options[1]), "scripts": self.scripts}
        now = time.time()
        stamp = lambda ago: datetime.fromtimestamp(now - ago, timezone.utc).isoformat()
        return dict(versions=[{"version": number, "created": stamp(ago)} for number, ago in self.versions.items()],
                    clock=[[now, formatdate(now, usegmt=True), now]])

    def saved(self, **more):
        return mcp.call_tool(self.game, "studio", dict(action="saved", place="main", **more))

    def fails(self, error, **more):
        self.ask.side_effect = error
        with self.assertRaises(RuntimeError) as raised:
            self.saved(**more)
        self.ask.side_effect = self.reader
        return raised.exception

    def test_the_account_of_studio_dates_the_newest_version(self):
        result = self.saved()
        self.assertEqual((result["latest_version"], result["script_edits"]), (18, "none"))
        self.assertAlmostEqual(result["saved_seconds_ago"], 600, delta=3)
        self.assertEqual(self.limit, observer_save.LIST_SECONDS)
        self.assertLess(self.limit, 50)

    def test_a_failure_says_what_is_missing_and_shows_the_last_known_version_as_no_proof(self):
        first = self.fails(observer_save._Blocked("studio_account_unavailable"))
        self.assertEqual(first.details["code"], "studio_account_unavailable")
        self.assertIn("no package_api_key_file", str(first))
        self.assertIn("Sign in to Studio", str(first))
        self.assertNotIn("Last known", str(first))
        self.saved()
        for error, code in ((observer_save._Blocked("observer_update_required"), "observer_update_required"),
                            (RuntimeError("studioworkflow-tc is not built"), "reader_unavailable"),
                            (subprocess.TimeoutExpired("reader", 40), "saved_version_timeout"),
                            (ValueError("private"), "saved_version_unreadable")):
            failure = self.fails(error)
            self.assertEqual((failure.details["code"], failure.details["last_known"]["version"]), (code, 18))
            self.assertAlmostEqual(failure.details["last_known"]["saved_seconds_ago"], 600, delta=4)
            self.assertRegex(str(failure), r"Last known: version 18, saved 60\d s ago and read \d s ago. That is not a proof")
            self.assertNotIn("private", str(failure))

    def test_scripts_are_compared_by_hash_in_one_version(self):
        self.assertEqual(self.saved(paths=[self.path])["scripts"][0]["contained"], True)
        old = self.saved(paths=[self.path], version=17)
        self.assertEqual((old["ok"], old["version"], old["newer_version"]), (True, 17, 18))
        self.assertIn("Version 18 is newer and was not compared", old["scope"])
        name = self.path.rpartition("/")[2].partition(".")[0]
        for scripts, contained, reason in (({self.path: "0" * 64}, False, None), ({}, None, "path_or_source_unavailable"),
                                           ({**self.scripts, f"ReplicatedStorage/{name}~g{'a' * 32}.luau": "0" * 64}, None,
                                            "ambiguous_path"),
                                           ({**self.scripts, "ReplicatedStorage~2/Other.luau": "0" * 64}, None, "ambiguous_path")):
            self.scripts = scripts
            result = self.saved(paths=[self.path])
            row = result["scripts"][0]
            self.assertEqual((result["ok"], row["contained"], row.get("reason")), (False, contained, reason))
        self.assertIn("Set package_api_key_file", str(self.fails(self.reader, targets=[
            {"path": ["Workspace", "Door"], "class": "Part", "property": "Anchored", "type": "Bool", "expected": True}])))

    def test_an_older_version_is_never_taken_for_the_newest_one(self):
        self.saved()
        del self.versions[18]
        failure = self.fails(self.reader)
        self.assertEqual((failure.details["code"], failure.details["last_known"]["version"]), ("saved_versions_older", 18))
        self.assertIn("Version 18", self.saved(paths=[self.path], version=17)["scope"])
        listing = {"assetVersions": [{"path": "assets/1/versions/17", "createTime": "2020-01-01T00:00:00Z"}]}
        with patch.object(packages, "read_key", return_value="key"), patch.object(packages, "call", return_value=listing) as call:
            self.assertEqual(studio.save_status(self.ws, "main", timeout=3)["latest_version"], 18)
            listing["assetVersions"][0]["path"] = "assets/1/versions/19"
            self.assertEqual(studio.save_status(self.ws, "main", timeout=3)["latest_version"], 19)
        self.assertEqual(call.call_args.kwargs, {"timeout": 3})
        self.assertEqual(observer_save.known_version(self.ws, "main")["version"], 19)
        self.ws.config["places"]["main"]["place_id"] = 2  # another place under the same name
        self.assertIsNone(observer_save.known_version(self.ws, "main"))

    def test_the_receipt_of_a_save_is_known_too(self):
        self.assertEqual(self.save()["version"], 17)
        self.assertEqual(observer_save.known_version(self.ws, "main")["version"], 17)


if __name__ == "__main__":
    unittest.main()
