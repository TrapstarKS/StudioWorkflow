"""A save asked through Team Create whose receipt was lost, settled by the newest saved version."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from studioworkflow import __main__ as cli
from studioworkflow import bridge, mcp, observer_save, studio, studio_lifecycle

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
        self.saved = {self.path: bridge.digest(self.before)}
        self.created = self.asked + 3
        self.reader = self.enterContext(patch.object(observer_save, "_read_saved", side_effect=lambda ws, place: (
            18, self.created, self.saved)))
        self.enterContext(patch.object(observer_save, "_LANDED_SECONDS", 0))

    def settled(self, state="settled"):
        data = json.loads(self.transport.request.call_args.args[2])
        self.told.append(data)
        return base.response({**{k: v for k, v in data.items() if k != "op"}, "state": state, "via": "team-create",
                              "receipt_confirmed": False, "retryable": False})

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
        self.assertNotIn("save_requested_at", studio_lifecycle.status(self.ws, "main"))
        self.assertEqual([row["op"] for row in self.told], ["save_settled"])
        self.assertEqual({k: self.told[0][k] for k in base.TARGET}, base.TARGET)
        self.assertEqual(self.resolve()["state"], "nothing_to_resolve")
        self.reader.assert_called_once()

    def test_no_version_since_the_request_allows_a_new_save(self):
        self.created = self.asked - 60  # Same scripts, but an instance edit may be what was never saved.
        result = self.resolve()
        self.assertEqual((result["state"], result["reason"]), ("not_saved", "no_version_since_the_request"))
        self.assertFalse(self.waiting())

    def test_a_version_that_differs_from_the_place_is_not_the_save(self):
        for saved in ({self.path: "0" * 64}, {**self.saved, "ReplicatedStorage/Gone.luau": "1" * 64},
                      {"ReplicatedStorage/Other.luau": self.saved[self.path]}):
            with self.subTest(saved=saved), patch.object(self, "saved", saved), \
                    patch.object(studio_lifecycle._Operation, "settle") as settle:
                result = self.resolve()
                self.assertEqual((result["state"], result["reason"]), ("not_saved", "scripts_differ"))
                self.assertGreaterEqual(result["different"], 1)
                settle.assert_called_once_with()

    def test_a_recent_request_may_still_land(self):
        with patch.object(observer_save, "_LANDED_SECONDS", 180):
            self.assert_still_blocked("too_soon")
        self.reader.assert_not_called()

    def test_without_proof_the_block_stays(self):
        self.reader.side_effect = observer_save._Blocked("saved_versions_refused")
        self.assert_still_blocked("saved_versions_refused")
        for error in (ValueError, OSError, RuntimeError, KeyError, subprocess.TimeoutExpired("x", 1)):
            self.reader.side_effect = error
            self.assert_still_blocked("saved_version_unreadable")
        self.assertEqual(self.told, [])
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")

    def test_an_edit_in_flight_or_an_incomplete_inventory_proves_nothing(self):
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET complete=0")
        self.assert_still_blocked("sync_pending")
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET complete=1")
            db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                          VALUES('id','main',?,?,'one','','','uncertain',0)""", (base.SESSION, self.path))
        self.assert_still_blocked("sync_pending")

    def test_an_observer_still_waiting_for_team_create_keeps_the_block(self):
        self.transport.getresponse.side_effect = lambda: self.settled("blocked")
        self.assert_still_blocked("observer_busy")

    def test_an_older_observer_must_restart(self):
        self.transport.getresponse.side_effect = lambda: base.response({"error": "unknown op save_settled"}, status=400)
        result = self.resolve()
        self.assertEqual((result["state"], result["observer"]), ("saved", "restart_required"))
        self.assertIn("disconnect and connect", result["next"])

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
        self.created = self.rewrite("save_requested_at")["started_at"] + 1
        self.assertEqual(self.resolve()["state"], "saved")

    def test_a_later_refusal_in_an_older_record_leaves_the_time_unknown(self):
        self.rewrite("save_requested_at", state="blocked", code="previous_save_unconfirmed")
        result = self.resolve()
        self.assertEqual((result["state"], result["reason"]), ("not_saved", "no_version_since_the_request"))

    def test_a_refused_save_keeps_the_time_of_the_first(self):
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")
        self.assertEqual(studio_lifecycle.status(self.ws, "main")["save_requested_at"], self.asked)
        self.assertEqual(self.resolve()["state"], "saved")

    def test_a_studio_receipt_keeps_its_own_rules(self):
        self.rewrite(receipt_via="studio-mcp")
        result = self.resolve()
        self.assertEqual((result["state"], result["code"]), ("blocked", "studio_receipt"))
        self.assertTrue(self.waiting())
        self.reader.assert_not_called()

    def test_the_cli_reports_a_block_as_a_failure(self):
        self.reader.side_effect = observer_save._Blocked("studio_account_unavailable")
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["studio-resolve-save", "--root", str(self.root), "--place", "main", "--no-progress"])
        self.assertEqual((code, json.loads(output.getvalue())["code"]), (1, "studio_account_unavailable"))


class ReadSavedTests(unittest.TestCase):
    ANSWER = dict(place_id=1, version=18, created="2026-12-25T02:12:58.5Z", server_time="Fri, 25 Dec 2026 02:20:00 GMT",
                  local_time=1000.0, versions=[], scripts={"ReplicatedStorage/A.luau": "a" * 64})

    def read(self, output, code=0):
        ws = Mock(root=Path("game"), config={"places": {"main": {"place_id": 1}}})
        raw = output if isinstance(output, bytes) else json.dumps(output).encode()
        with patch.object(observer_save.binaries, "cargo_binary", return_value="studioworkflow-tc"), \
                patch.object(observer_save.subprocess, "run", return_value=Mock(stdout=raw, returncode=code)) as run:
            result = observer_save._read_saved(ws, "main")
        self.assertEqual(run.call_args.args[0][-1], "--read-saved")
        return result

    def test_the_clock_of_this_computer_dates_the_version(self):
        version, created, scripts = self.read(self.ANSWER)
        # 421.5 s before the server answered, and one more for the fraction that its header drops.
        self.assertEqual((version, created, scripts), (18, 1000.0 - 421.5 - 1, self.ANSWER["scripts"]))

    def test_nothing_else_is_a_version(self):
        for output, code, expected in ((b"", 2, "observer_update_required"),
                                       ({"place_id": 1, "error": "saved_version_refused"}, 1, "saved_version_refused"),
                                       ({"error": "Not a code"}, 1, "saved_version_unreadable"),
                                       (self.ANSWER, 1, "saved_version_unreadable")):
            with self.subTest(expected=expected), self.assertRaisesRegex(observer_save._Blocked, f"^{expected}$"):
                self.read(output, code)
        for wrong in (dict(place_id=2), dict(version=0), dict(version=True), dict(version="18"), dict(scripts=[]),
                      dict(scripts={"A.luau": "a"}), dict(created="yesterday"), dict(server_time="now"),
                      dict(local_time="1")):
            with self.subTest(wrong=wrong), self.assertRaises((ValueError, TypeError)):
                self.read({**self.ANSWER, **wrong})


if __name__ == "__main__":
    unittest.main()
