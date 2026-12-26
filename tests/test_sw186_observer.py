import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from studioworkflow import __main__ as cli
from studioworkflow import bridge, edit_owner, observer_recovery, studio_lifecycle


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
        with self.assertRaises(ValueError):
            self.recover("--confirm")
        self.assertEqual(self.path.read_bytes(), self.original)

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
        with self.assertRaises(ValueError):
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
