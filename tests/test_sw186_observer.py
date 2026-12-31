import contextlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studioworkflow import __main__ as cli
from studioworkflow import bridge, diagnostics, edit_owner, mcp, observer_recovery, studio_lifecycle


class RecoverObserverTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = dict(version=1, installation_id="0123456789abcdef", port=30900, places={"main": {"place_id": 1}})
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        self.ws = bridge.Workspace(self.root)
        self.addCleanup(self.ws.close)
        self.path = self.ws.state / "tc-main.json"
        self.guard = self.ws.state / "tc-main.observer.lock"
        stamp = int(time.time()) - 10
        self.old = dict(alias="main", place_id=1, state="stopped", mode="edit", pid=42, exe="studioworkflow-tc",
                        started=stamp, updated=stamp + 3)
        self.session = f"tc2a{stamp * 1000 + 1:x}-s2"
        self.original = json.dumps(self.old, indent=4).encode() + b"\r\n"
        self.path.write_bytes(self.original)
        self.absent = self.enterContext(patch.object(bridge, "_observer_pid_absent", return_value=True))

    def index(self):
        with self.ws.connect() as db:
            db.execute("""INSERT INTO sessions(place,session,heartbeat,protocol_version,epoch,last_snapshot)
                          VALUES ('main',?,0,3,7,?)""", (self.session, self.old["started"] + 1))

    def recover(self, *flags):
        args = cli.parser().parse_args(["recover-observer", "--root", str(self.root), "--place", "main", *flags])
        return cli.execute(args)

    def test_preview_leaves_no_files_and_confirm_preserves_epoch_and_archive(self):
        self.index()
        self.assertEqual(edit_owner.read(self.ws, "main").why, "observer_record_invalid")
        self.assertTrue(self.recover()["confirm_required"])
        self.assertFalse(self.guard.exists())
        self.assertFalse((self.ws.state / "studio-open-main.lock").exists())
        self.assertEqual(self.path.read_bytes(), self.original)
        with self.ws.connect() as db:
            self.assertFalse(self.ws._retired(db, "main", self.session))
        result = self.recover("--confirm")
        self.assertEqual(result["state"], "recovered")
        self.assertEqual(Path(result["archive"]).read_bytes(), self.original)
        with self.ws.connect() as db:
            self.assertTrue(self.ws._retired(db, "main", self.session))
        view = edit_owner.read(self.ws, "main", for_connect=True)
        self.assertEqual(view.state, "stopped")
        self.assertEqual(view.identity[:2], (self.session, 7))
        with self.assertRaises(ValueError):
            self.recover("--confirm")

    def test_no_indexed_session_is_invented(self):
        result = self.recover("--confirm")
        self.assertIsNone(result["session"])
        self.assertEqual(Path(result["archive"]).read_bytes(), self.original)
        self.assertFalse(self.path.exists())
        self.assertEqual(edit_owner.read(self.ws, "main", for_connect=True).state, "idle")

    def test_refuses_wrong_or_incomplete_record(self):
        for changes in ({"state": "live"}, {"place_id": True}, {"alias": "other"}, {"pid": 0}, {"epoch": 0},
                        {"session": self.session}, {"lifetime_lock": True}, {"version": "1.8.5"}, {"updated": 1}):
            with self.subTest(changes=changes):
                raw = json.dumps({**self.old, **changes}).encode()
                self.path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    self.recover("--confirm")
                self.assertEqual(self.path.read_bytes(), raw)
        self.path.write_bytes(b'{"pid":42,' + self.original[1:])
        with self.assertRaises(ValueError):
            self.recover("--confirm")

    def test_requires_both_locks_and_absent_pid(self):
        with self.guard.open("w+b") as stream:
            bridge.lock_file(stream, blocking=False)
            with self.assertRaises(ValueError):
                self.recover("--confirm")
        with studio_lifecycle.operation(self.ws, "main", "connect"):
            with self.assertRaises(ValueError):
                self.recover("--confirm")
        self.absent.return_value = False
        with patch.object(mcp, "process_identity", return_value=(self.old["exe"], self.old["started"])) as identity:
            with self.assertRaises(ValueError):
                self.recover("--confirm")
            self.assertEqual(self.path.read_bytes(), self.original)
            identity.return_value = "other", self.old["started"] + 60
            self.assertTrue(self.recover()["confirm_required"])  # the number went to another program

    def test_unknown_save_and_pending_export_block_recovery(self):
        with patch.object(studio_lifecycle, "status", return_value={"unconfirmed_receipt": True}):
            with self.assertRaises(ValueError):
                self.recover("--confirm")
        with self.ws.connect() as db:
            db.execute("""INSERT INTO package_exports(id,place,package_id,state,created)
                          VALUES('job','main','1','delivered',0)""")
        with self.assertRaises(ValueError):
            self.recover("--confirm")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_refuses_stale_heartbeat_or_wrong_session(self):
        self.index()
        for session, heartbeat in ((self.session, 1), ("studio", 0), ("tc2a1234-s2", 0)):
            with self.ws.connect() as db:
                db.execute("UPDATE sessions SET session=?, heartbeat=?", (session, heartbeat))
            with self.assertRaises(ValueError):
                self.recover("--confirm")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_pending_handoff_must_have_a_proven_expiry(self):
        for expires in (None, time.time() + 300, "invalid"):
            with self.ws.connect() as db:
                db.execute("""INSERT OR REPLACE INTO studio_recovery(place,session,client_pid,client_started,expires)
                              VALUES('main','studio',100,1,?)""", (expires,))
            with self.assertRaises(ValueError):
                self.recover("--confirm")
        with self.ws.connect() as db:
            db.execute("UPDATE studio_recovery SET expires=1")
        self.assertTrue(self.recover()["confirm_required"])

    def test_pid_must_still_be_absent_after_acquiring_locks(self):
        self.index()
        self.absent.side_effect = (True, False)
        with (patch.object(mcp, "process_identity", return_value=(self.old["exe"], self.old["started"])),
              self.assertRaises(ValueError)):
            self.recover("--confirm")
        self.assertEqual(self.path.read_bytes(), self.original)
        with self.ws.connect() as db:
            self.assertFalse(self.ws._retired(db, "main", self.session))

    def test_linked_record_is_not_archived(self):
        try:
            os.link(self.path, self.ws.state / "link")
        except OSError:
            self.skipTest("No hard links")
        with self.assertRaises(ValueError):
            observer_recovery.recover(self.root, "main", confirm=True)
        self.assertEqual(self.path.read_bytes(), self.original)


class DamagedRecordTests(unittest.TestCase):
    """The computer stopped while the record was being written: the file is there and holds no JSON object."""

    def setUp(self):
        RecoverObserverTests.setUp(self)
        self.original = bytes(670)
        self.path.write_bytes(self.original)
        self.guard.touch()
        self.identity = self.enterContext(patch.object(mcp, "process_identity", return_value=None))
        self.clock = self.enterContext(patch.object(studio_lifecycle, "clock", return_value=0))
        with self.ws.connect() as db:
            db.execute("""INSERT INTO sessions(place,session,heartbeat,protocol_version,epoch,last_snapshot,complete)
                          VALUES ('main',?,?,3,7,?,1)""", (self.session, self.old["updated"], self.old["started"] + 1))

    recover = RecoverObserverTests.recover

    def sql(self, statement, *values):
        with self.ws.connect() as db:
            return db.execute(statement, values).fetchall()

    def operation(self, session, state="uncertain"):
        self.sql("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                    VALUES(?,'main',?,'A.luau','a','','',?,1)""", f"{session}-{state}", session, state)

    def lacks(self, code, *flags):
        with self.assertRaises(ValueError) as raised:
            self.recover(*(flags or ("--confirm",)))
        self.assertEqual(raised.exception.details["code"], code)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_a_record_without_json_has_its_own_reason_everywhere(self):
        for raw in (self.original, b"", b'{"alias": "main", "place_', b"\xff\xfe\x00"):
            with self.subTest(raw=raw[:12]):
                self.path.write_bytes(raw)
                for for_connect in (False, True):
                    self.assertEqual(edit_owner.read(self.ws, "main", for_connect=for_connect).why, "observer_record_damaged")
                self.assertEqual(edit_owner.read(self.ws, "main", observer={"state": "unknown"}).why, "observer_record_damaged")
                with contextlib.closing(mcp.Game(self.root)) as game, self.assertRaises(mcp.ToolError) as raised:
                    game.observer_status("main")
                self.assertEqual(raised.exception.details["code"], "observer_record_damaged")
                with contextlib.closing(mcp.Game(self.root)) as game, patch.object(game, "bridge_health", return_value=None):
                    health = mcp.tool_status(game, {"mode": "health"})["places"]["main"]["observer"]
                    full = mcp.tool_status(game, {"mode": "full"})["places"]["main"]["edit_refusal"]
                self.assertEqual(health, {"state": "unknown", "code": "observer_record_damaged"})
                self.assertEqual(full["code"], "observer_record_damaged")
                found = []
                diagnostics._check_observers(self.ws, lambda name, ok, detail, fix, **extra: found.append((fix, extra)))
                self.assertEqual(found[0][1], {"place": "main", "code": "observer_record_damaged"})
                self.assertIn("recover-observer --place main", found[0][0])
                self.assertEqual(self.recover()["record"], "damaged")
        self.path.write_text(json.dumps({**self.old, "alias": "other"}), encoding="utf-8")
        self.assertEqual(edit_owner.read(self.ws, "main").why, "observer_record_invalid")

    def test_preview_changes_nothing_and_confirm_keeps_the_original_and_frees_the_place(self):
        self.operation("tc2b1234-s1")
        self.sql("INSERT INTO retired_sessions VALUES('main','tc2b1234-s1')")
        preview = self.recover()
        self.assertEqual({k: preview[k] for k in ("state", "confirm_required", "pid", "session", "proof", "earlier_operations")},
                         {"state": "preview", "confirm_required": True, "pid": 42, "session": self.session,
                          "proof": {"computer_restarted": False, "process": "ended"}, "earlier_operations": 1})
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.sql("SELECT count(*) FROM retired_sessions WHERE session=?", self.session)[0][0], 0)
        self.assertFalse(list(self.ws.state.glob("*.bak")))
        result = self.recover("--confirm")
        self.assertEqual(Path(result["archive"]).read_bytes(), self.original)
        view = edit_owner.read(self.ws, "main", for_connect=True)
        self.assertEqual((view.state, view.identity[:2]), ("stopped", (self.session, 7)))
        with self.assertRaises(ValueError) as raised:
            self.recover("--confirm")
        self.assertEqual(raised.exception.details["code"], "observer_record_readable")

    def test_every_missing_proof_is_named(self):
        started = self.old["started"]
        # A process with that number and no later start can be the observer, whatever its image is called.
        for name, created in (("studioworkflow-tc", started), ("other", started), ("other", None), (None, None)):
            self.identity.return_value = name, created
            self.lacks("observer_process_running")
        self.identity.return_value = None
        with self.guard.open("r+b") as stream:
            bridge.lock_file(stream, blocking=False)
            self.lacks("observer_lock_held")
        self.guard.unlink()
        self.lacks("observer_lock_missing")
        self.guard.touch()
        for name, code in (("tc-main.stop", "observer_stopping"), ("supervisor.stop", "bridge_stopping")):
            (self.ws.state / name).touch()
            self.lacks(code)
            (self.ws.state / name).unlink()
        with studio_lifecycle.operation(self.ws, "main", "connect"):
            self.lacks("studio_operation")
        with patch.object(studio_lifecycle, "status", return_value={"unconfirmed_receipt": True}):
            self.lacks("receipt_unconfirmed")
        for session, state in ((self.session, "delivered"), (self.session, "uncertain"), ("studio", "uncertain")):
            self.operation(session, state)
            self.lacks("pending_operation")
            self.sql("DELETE FROM operations")
        self.sql("INSERT INTO package_exports(id,place,package_id,state,created) VALUES('job','main','1','delivered',0)")
        self.lacks("pending_operation")
        self.sql("DELETE FROM package_exports")
        self.sql("INSERT INTO studio_recovery(place,session,client_pid,client_started,expires) VALUES('main','studio',1,1,?)",
                 time.time() + 300)
        self.lacks("handoff_pending")
        self.sql("DELETE FROM studio_recovery")
        os.utime(self.path, (started - 600, started - 600))
        self.lacks("session_mismatch")
        self.sql("UPDATE sessions SET session='tc2a-s1'")
        self.lacks("session_invalid")
        self.sql("DELETE FROM sessions")
        self.lacks("observer_identity_unknown")
        self.assertFalse(list(self.ws.state.glob("*.bak")))

    def test_a_reused_pid_is_not_the_observer(self):
        self.identity.return_value = "studioworkflow-tc", time.time()
        self.assertEqual(self.recover("--confirm")["proof"], {"computer_restarted": False, "process": "pid_reused"})

    def test_a_restart_proves_the_end_of_an_observer_that_nothing_names(self):
        self.sql("DELETE FROM sessions")
        self.clock.return_value = time.time() + 30
        self.lacks("observer_identity_unknown")
        self.clock.return_value = time.time() + 120
        result = self.recover("--confirm")
        self.assertEqual((result["pid"], result["session"], result["proof"]), (None, None, {"computer_restarted": True}))
        self.assertFalse(self.path.exists())
        self.assertEqual(Path(result["archive"]).read_bytes(), self.original)
        self.assertEqual(edit_owner.read(self.ws, "main", for_connect=True).state, "idle")

    def test_an_observer_that_only_the_log_names_must_have_ended_too(self):
        later = int(time.time() * 1000) - 2000
        self.path.with_suffix(".log").write_text(f"[1 00:00:00 UTC] pid=43 session=tc2b{later:x}-s0 starting\n", encoding="ascii")
        self.identity.side_effect = lambda pid: ("studioworkflow-tc", later / 1000) if pid == 43 else None
        self.lacks("observer_process_running")
        self.identity.side_effect = None
        self.assertEqual(self.recover()["pid"], 43)

    def test_one_of_two_recoveries_wins(self):
        ready, answers = threading.Barrier(2), []

        def run():
            ready.wait()
            try:
                answers.append(self.recover("--confirm")["state"])
            except ValueError as error:
                answers.append(error.details["code"])

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(answers.count("recovered"), 1, answers)
        self.assertIn(next(a for a in answers if a != "recovered"),
                      ("studio_operation", "observer_changed", "observer_lock_held", "observer_record_readable", "index_busy"))
        self.assertEqual(edit_owner.read(self.ws, "main", for_connect=True).state, "stopped")

    def test_an_interrupted_recovery_is_finished_by_the_next_one(self):
        for broken in ((observer_recovery.os, "replace"), (bridge.Workspace, "_end_session"), (bridge, "atomic_write")):
            with self.subTest(step=broken[1]):
                self.path.write_bytes(self.original)
                self.sql("UPDATE sessions SET heartbeat=?,complete=1", self.old["updated"])
                self.sql("DELETE FROM retired_sessions")
                with patch.object(*broken, side_effect=OSError), self.assertRaises(ValueError):
                    self.recover("--confirm")
                self.assertEqual(self.path.read_bytes(), self.original)
                self.assertNotEqual(edit_owner.read(self.ws, "main", for_connect=True).state, "stopped")
                self.assertEqual(self.recover("--confirm")["state"], "recovered")
                self.assertEqual(edit_owner.read(self.ws, "main", for_connect=True).state, "stopped")
        self.assertEqual(len(list(self.ws.state.glob("tc-main.damaged-*"))), 1)
