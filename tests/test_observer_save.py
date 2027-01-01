"""One already connected observer. Synthetic SQLite inventory and HTTP replies only."""

import io
import itertools
import json
import os
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from studioworkflow import __main__ as cli
from studioworkflow import bridge, change, edit_owner, mcp, mcp_bridge, mcp_health, observer_save, studio, studio_lifecycle, syntax

if __package__:
    from . import test_mcp_studio_session as sessions
else:
    import test_mcp_studio_session as sessions


SESSION = "tc2a1234-s1"
TARGET = dict(session=SESSION, epoch=0, place_id=1)
RECEIPT = dict(state="saved", via="team-create", receipt_confirmed=True, retryable=False, version=17)


def response(data, *, status=200, **extra):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json", **extra}
    return Mock(status=status, getheader=Mock(side_effect=headers.get), read=Mock(side_effect=io.BytesIO(raw).read))


class ReceiptTests(unittest.TestCase):
    def test_macos_identity_requires_the_observer_image(self):
        from studioworkflow import mac_process
        record = dict(pid=42, exe="studioworkflow-tc")
        with patch.object(studio, "os", Mock()) as system, patch.object(studio.sys, "platform", "darwin"), \
                patch.object(studio.bridge_ports, "_owner", return_value={"pid": 42}) as owner, \
                patch.object(mac_process, "process_identity", return_value=("RobloxStudio", 2)) as process:
            system.name = "posix"
            self.assertIsNone(studio._observer_started(record, 30901))
            process.return_value = ("studioworkflow-tc", 2)
            self.assertEqual(studio._observer_started(record, 30901), 2)
            process.assert_called_with(42)
            for other in ({"pid": 77}, {}):
                owner.return_value = other
                self.assertIsNone(studio._observer_started(record, 30901))

    def test_windows_port_and_observer_pid_must_match(self):
        record = dict(pid=42, exe="studioworkflow-tc.exe")
        with patch.object(studio, "os", Mock(name="os")) as system, \
                patch.object(studio.bridge_ports, "_owner", return_value={"pid": 77}) as owner, \
                patch.object(studio, "_windows_process", return_value=nullcontext(116444736010000000)) as process:
            system.name = "nt"
            self.assertIsNone(studio._observer_started(record, 30901))
            process.assert_not_called()
            owner.return_value = {"pid": 42}
            self.assertEqual(studio._observer_started(record, 30901), 1)
            process.assert_called_once_with(42, "studioworkflow-tc.exe")

    def test_only_one_unequivocal_receipt_matches(self):
        target = dict(TARGET, request_id="a" * 32)
        data = {**RECEIPT, **target}
        for field in data:
            with self.subTest(missing=field), self.assertRaises(ValueError):
                observer_save._receipt("main", response({k: v for k, v in data.items() if k != field}), target)
        for invalid in (dict(place_id=True), dict(epoch=False), dict(session="tc2a1234-s2"), dict(epoch=1),
                        dict(place_id=2), dict(request_id="a" * 31), dict(request_id="b" * 32),
                        dict(receipt_confirmed=1), dict(receipt_confirmed=False), dict(retryable=0),
                        dict(via="studio-mcp"), dict(state="Done"), dict(version=True), dict(version=0),
                        dict(version=17.0), dict(version="17"), dict(version=2**64), dict(state="failed"), dict(code="error"),
                        dict(url="invalid"), dict(ok=False), dict(error=True), dict(publish=False)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                observer_save._receipt("main", response({**data, **invalid}), target)

    def test_http_and_json_bounds(self):
        target = dict(TARGET, request_id="f" * 32)
        data = {**RECEIPT, **target}
        for reply in (response(data, status=201), response(data, status=307), response(data, status=503),
                      response(data, **{"Transfer-Encoding": "chunked"}), response(data, **{"Content-Length": "9000"}),
                      response(data, **{"Content-Length": "4096"}), response(data, **{"Content-Type": "text/html"}),
                      response(b'{"version":17,' + json.dumps(data)[1:].encode()), response(b'{}'), response(b'\xff')):
            with self.subTest(status=reply.status), self.assertRaises(ValueError):
                observer_save._receipt("main", reply, target)

    def test_bad_high_level_result_never_becomes_a_success(self):
        result = observer_save._answer("main", "saved", version=17)
        for change_fields in (dict(version=True), dict(ok=False), dict(place="other"), dict(safe_to_close=True),
                              dict(receipt_confirmed=False), dict(proof=change.CLOUD_VERSION_PROOF)):
            with self.subTest(change_fields=change_fields):
                answer = mcp.save_answer(None, "main", {**result, **change_fields})
                self.assertEqual(answer["state"], "unconfirmed")
                self.assertFalse(answer["ok"])
                self.assertNotIn("version", answer)


QUEUE_SECONDS, FRESH_SECONDS = observer_save._QUEUE_SECONDS, observer_save._FRESH_SECONDS


class ObserverCase(unittest.TestCase):
    def setUp(self):
        # A busy machine can stop for longer than these. Only the tests of a limit keep it.
        self.enterContext(patch.multiple(observer_save, _QUEUE_SECONDS=60, _FRESH_SECONDS=60, _SETTLE_SECONDS=0))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = dict(version=1, installation_id="0123456789abcdef", port=30900, places={"main": {"place_id": 1}})
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        with patch.object(bridge.secrets, "token_urlsafe", return_value="fixture"):
            self.ws = bridge.Workspace(self.root)
        self.addCleanup(self.ws.close)
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.enterContext(patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(patch.object(studio, "launch_ages", return_value={}))
        self.real_mcp_save = studio.mcp_save
        for name in ("_studio_access", "_mac_save", "wait_for_autosave", "latest_saved_version", "download_place",
                     "_launch_place", "mcp_save"):
            self.enterContext(patch.object(studio, name, side_effect=AssertionError(name)))
        for name in ("ensure_bridge", "studio", "live"):
            self.enterContext(patch.object(self.game, name, side_effect=AssertionError(name)))
        self.enterContext(patch.object(mcp, "tool_disconnect", side_effect=AssertionError))
        self.enterContext(patch.object(mcp, "tool_connect", side_effect=AssertionError))
        self.enterContext(patch.object(studio.packages, "read_key", side_effect=AssertionError))
        self.enterContext(patch.object(studio.packages, "call", side_effect=AssertionError))
        self.process = self.enterContext(patch.object(studio, "_observer_started", return_value=1.0))
        self.held = self.enterContext(patch.object(observer_save, "_held", return_value=True))
        self.enterContext(patch.object(mcp_health, "mixed", return_value=None))  # these answers name no version
        self.health = self.enterContext(patch.object(observer_save.installation, "probe_bridge"))
        self.connection = self.enterContext(patch.object(observer_save.http.client, "HTTPConnection"))
        self.transport = self.connection.return_value
        self.transport.getresponse.side_effect = self.reply
        self.requests = itertools.count()
        self.path = "ReplicatedStorage/ExampleConfig.luau"
        self.before = "return { Delay = 10 }\n"
        self.after = self.before.replace("10", "12")
        self.post("/snapshot/start", snapshot_id=SESSION + "-snap1", count=1)
        self.post("/snapshot/batch", snapshot_id=SESSION + "-snap1", scripts=[self.script(self.before)])
        self.post("/snapshot/finish", snapshot_id=SESSION + "-snap1")
        self.post("/heartbeat")
        self.health.return_value = ({"ok": True, "status": self.ws.status("main")}, None)
        self.record = self.ws.state / "tc-main.json"
        self.status = dict(TARGET, alias="main", state="live", mode="edit", pid=42, exe="studioworkflow-tc",
                           started=2.0, updated=time.time(), api_port=30901, lifetime_lock=True,
                           save_version=True, sync_issues=[])
        self.write_status()

    def script(self, source):
        return dict(path=self.path, source=source, metadata={"instance_id": "one"},
                    instance_path="ReplicatedStorage.ExampleConfig", sync_status="Bridge")

    def post(self, endpoint, **fields):
        self.ws.receive(endpoint, dict(TARGET, mode="Edit", request_id=str(next(self.requests)),
                                       protocol_version=3, **fields))

    def write_status(self, **overrides):
        self.record.write_text(json.dumps({**self.status, **overrides}), encoding="utf-8")

    def envelope(self):
        method, url, raw, headers = self.transport.request.call_args.args
        self.assertEqual((method, url), ("POST", "/"))
        self.assertEqual(set(headers), {"X-Studio-Workflow-Key", "Content-Type"})
        self.assertTrue(headers["X-Studio-Workflow-Key"] == "fixture")
        data = json.loads(raw)
        self.assertEqual(data.pop("op"), "save_version")
        self.assertRegex(data["request_id"], "^[0-9a-f]{32}$")
        self.assertEqual(data, dict(TARGET, request_id=data["request_id"]))
        return data

    def reply(self):
        return response({**self.envelope(), **RECEIPT})

    def save(self, **additional):
        return mcp.call_tool(self.game, "studio", dict(action="save", place="main", **additional))

    def finish(self):
        with (patch.object(syntax, "check_syntax", return_value={"ok": True, "errors": []}),
              patch.object(mcp_bridge, "routes", return_value=[]),
              patch.object(mcp, "saved_proof", return_value={"ok": True, "version": 17,
                                                             "scripts": [{"path": self.path, "contained": True}]})):
            return mcp.call_tool(self.game, "finish", dict(paths=[self.path], place="main", save=True, confirm=True))

    def assert_blocked(self, result):
        self.assertEqual(result["state"], "blocked")
        for key in ("ok", "retryable", "receipt_confirmed", "safe_to_close"):
            self.assertIs(result[key], False)
        self.assertNotIn("version", result)
        self.transport.request.assert_not_called()


class SaveTests(ObserverCase):
    def test_managed_save_one_existing_connection_no_proof_or_publication(self):
        result = self.save(notes="")
        self.assertEqual((result["state"], result["via"], result["version"]), ("saved", "team-create", 17))
        self.assertTrue(result["ok"] and result["receipt_confirmed"])
        self.assertFalse(result["safe_to_close"] or result["instance_edits_verified"] or result["retryable"])
        self.assertFalse(mcp.studio_closed(dict(state="closed", save=result), "main"))
        self.assertNotIn("saved_content", result)
        self.assertNotIn("session", result)
        self.connection.assert_called_once_with("127.0.0.1", 30901, timeout=0.5)
        self.assertIs(self.transport.auto_open, False)
        self.transport.request.assert_called_once()
        self.assertFalse(studio_lifecycle.status(self.ws, "main").get("unconfirmed_receipt"))
        self.assertTrue(mcp.summarize_observer(self.status)["save_version"])
        self.assertFalse(studio._session(self.ws, "main").edit)

    def test_arguments_cannot_select_a_different_effect(self):
        self.assert_blocked(self.save(notes="not supported"))
        for arg in ("publish", "url", "file", "script", "request_id", "session", "epoch", "save_backend",
                    "place_id", "op"):
            with self.subTest(arg=arg), self.assertRaises(mcp.ToolError):
                self.save(**{arg: True})
        with self.assertRaises(mcp.ToolError):
            mcp.Game.live(self.game, "main", "save_version", **TARGET)
        self.connection.assert_not_called()

    def test_old_observer_needs_update_and_cannot_select_another_route(self):
        self.status.pop("save_version")
        self.write_status()
        result = self.save()
        self.assert_blocked(result)
        self.assertIn("Update", result["action"])
        self.assertEqual(result["code"], "observer_update_required")

    @patch.object(observer_save, "_FRESH_SECONDS", FRESH_SECONDS)
    def test_a_sign_of_life_older_than_five_seconds_blocks_the_save(self):
        self.write_status(updated=time.time() - 5)
        result = self.save()
        self.assert_blocked(result)
        self.assertEqual(result["code"], "observer_not_ready")
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET heartbeat=heartbeat-5,last_snapshot=last_snapshot-5")
        self.write_status(updated=time.time())
        result = self.save()
        self.assert_blocked(result)
        self.assertEqual(result["code"], "session_changed")

    def test_unready_or_mismatched_status(self):
        for bad in (dict(place_id=True), dict(place_id=2), dict(alias="other"), dict(epoch=True), dict(epoch=-1),
                    dict(epoch=1), dict(pid=11), dict(process_started=2), dict(session="tc2a1234-s2"),
                    dict(updated=1.0), dict(state="joining"),
                    dict(state="exited"), dict(bridge_error="offline"), dict(sync_issues=["pending"]),
                    dict(mode="read-only"), dict(save_version=1), dict(api_port=30900), dict(api_port=0),
                    dict(api_port=True), dict(api_port=65536), dict(lifetime_lock=False)):
            with self.subTest(bad=bad):
                self.write_status(**bad)
                self.assert_blocked(self.save())
        self.connection.assert_not_called()

    def test_missing_record_does_not_route_an_active_tc_inventory_to_studio(self):
        self.record.unlink()
        self.held.return_value = False
        self.assert_blocked(self.save())
        self.connection.assert_not_called()

    def test_lock_process_and_health_are_all_required(self):
        self.held.return_value = False
        self.assert_blocked(self.save())
        self.held.return_value = True
        self.process.return_value = None
        self.assert_blocked(self.save())
        self.process.return_value = 1.0
        self.health.return_value = None, "not_running"
        self.assert_blocked(self.save())
        self.connection.assert_not_called()

    def test_bridge_edit_and_inventory_barriers(self):
        for column, value in (("epoch", 5), ("session", "plugin"), ("mode", "Play"), ("complete", 0),
                              ("heartbeat", 0), ("last_snapshot", 0), ("snapshot_id", ""), ("protocol_version", 2)):
            with self.subTest(column=column):
                with self.ws.connect() as db:
                    before = db.execute(f"SELECT {column} FROM sessions").fetchone()[0]
                    db.execute(f"UPDATE sessions SET {column}=?", (value,))
                self.assert_blocked(self.save())
                with self.ws.connect() as db:
                    db.execute(f"UPDATE sessions SET {column}=?", (before,))
        self.ws.set_outbound_paused(True)
        self.assert_blocked(self.save())

    def test_sync_and_unconfirmed_operation_barriers(self):
        with self.ws.connect() as db:
            db.execute("INSERT INTO autosync VALUES('main',?,NULL,0,'blocked','',NULL)", (self.path,))
        self.assert_blocked(self.save())
        with self.ws.connect() as db:
            db.execute("DELETE FROM autosync")
            db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                          VALUES('id','main',?,?,'one','','','queued',0)""", (SESSION, self.path))
        for state in ("queued", "delivered", "uncertain", "applied"):
            with self.ws.connect() as db:
                db.execute("UPDATE operations SET state=?,observed=0", (state,))
            self.assert_blocked(self.save())
        with self.ws.connect() as db:
            db.execute("DELETE FROM operations")
        self.assertEqual(self.save()["state"], "saved")

    def test_a_hold_that_refuses_a_save_is_named_with_the_call_that_ends_it(self):
        mcp.call_tool(self.game, "hold", dict(action="checkout", path=self.path, place="main"))
        for result in (self.save(), self.finish()):
            self.assertEqual((result["code"], [row["path"] for row in result["held"]]), ("file_held", [self.path]))
            self.assertIn(f'hold action=release path="{self.path}" place="main"', result.get("action") or result["next"])
        self.assertEqual((result["verdict"], result["save"]), ("not_saved", "blocked"))
        self.connection.assert_not_called()
        mcp.call_tool(self.game, "hold", dict(action="release", path=self.path, place="main"))
        self.assertEqual(self.save()["state"], "saved")

    def test_finish_tells_an_error_before_the_request_from_one_after_it(self):
        real, reached = mcp.run_cli, ["locating_studio"]  # Studio was asked, and its File menu leaves no receipt to miss

        def busy(root, *asked):
            if asked[0] != "studio-save":
                return real(root, *asked)
            for phase in reached:
                studio_lifecycle.phase(self.ws, "main", phase)
            raise mcp.index_busy_error("studio-save")

        with patch.object(mcp, "run_cli", side_effect=busy):
            self.assertEqual(self.finish()["verdict"], "save_unknown")
            reached.clear()
            result = self.finish()
        self.assertEqual((result["verdict"], result["save"]), ("not_saved", "not_asked"))
        self.assertIn("ask for the same save again", result["next"])
        self.connection.assert_not_called()
        with patch.object(mcp, "tool_studio", side_effect=mcp.ToolError("no record of this call")):
            self.assertEqual(self.finish()["verdict"], "save_unknown")  # the record is the one of the save before it
        self.assertEqual(self.finish()["verdict"], "saved")
        with patch.object(mcp, "save_answer", side_effect=ValueError("lost on the way back")):
            result = self.finish()
        self.assertEqual((result["verdict"], result["save"]), ("save_unknown", "unknown"))
        self.assertTrue(result["next"].startswith("Do not save again."))
        self.assertEqual(self.transport.request.call_count, 2)

    def test_where_a_save_can_be_handed_over_finish_keeps_it_in_its_own_job(self):
        self.assertTrue(mcp.CALLS.begin(1))
        self.addCleanup(mcp.CALLS.end)
        with patch.object(mcp, "SLOW_SAVE", True):
            self.assertEqual(self.finish()["verdict"], "saved")
        self.transport.request.assert_called_once()

    def test_finish_does_not_save_a_replacement_inventory_after_wait(self):
        studio_call = mcp.tool_studio

        def refresh(game, request):
            with self.ws.connect() as db:
                db.execute("UPDATE sessions SET inventory_id=?", ("a" * 32,))
            return studio_call(game, request)

        with patch.object(mcp, "tool_studio", side_effect=refresh):
            result = self.finish()
        self.assertFalse(result["ok"])
        self.transport.request.assert_not_called()
        self.assertEqual(self.save()["state"], "saved", "an independent save can use the new inventory")
        self.transport.request.assert_called_once()

    def test_finish_does_not_save_an_edit_that_arrived_after_the_syntax_check(self):
        studio_call = mcp.tool_studio

        def edit(game, request):
            self.post("/changes", scripts=[self.script(self.after)])
            self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), self.after)
            return studio_call(game, request)

        with patch.object(mcp, "tool_studio", side_effect=edit):
            result = self.finish()
        self.assertFalse(result["ok"])
        self.transport.request.assert_not_called()

    def test_a_pause_that_refuses_a_save_is_named_with_the_call_that_ends_it(self):
        for scope in ({"place": "main"}, {}):
            mcp.call_tool(self.game, "pause_sync", dict(scope, paused=True))
            result = self.save()
            self.assert_blocked(result)
            self.assertEqual(result["code"], "sync_paused")
            self.assertIn("pause_sync paused=false", result["action"])
            mcp.call_tool(self.game, "pause_sync", dict(scope, paused=False))
        self.assertEqual(self.save()["state"], "saved")

    def test_unindexed_file_change_blocks_before_debounce(self):
        self.ws.work_file("main", self.path).write_text(self.after, encoding="utf-8")
        self.assert_blocked(self.save())

    def test_missing_binding_is_not_a_clean_mirror(self):
        with self.ws.connect() as db:
            db.execute("DELETE FROM file_identities")
        self.assert_blocked(self.save())
        self.connection.assert_not_called()

    def test_inventory_count_must_agree_with_disk(self):
        for count in (True, 0, 2):
            with self.subTest(count=count):
                self.health.return_value[0]["status"]["main"]["scripts"] = count
                self.assert_blocked(self.save())
        self.connection.assert_not_called()

    def test_missing_base_and_file_cannot_disappear_from_the_scan(self):
        self.ws.work_file("main", self.path).unlink()
        with self.ws.connect() as db:
            db.execute("DELETE FROM file_bases")
        self.assert_blocked(self.save())
        self.connection.assert_not_called()

    def test_disk_changes_while_connecting_never_reach_post(self):
        path = self.ws.work_file("main", self.path)
        extra = path.with_name("Another.luau")
        for edit in (lambda: path.write_text(self.after + "\n", encoding="utf-8"), path.unlink,
                     lambda: extra.write_text(self.before, encoding="utf-8")):
            with self.subTest(edit=edit):
                self.transport.connect.side_effect = edit
                result = self.save()
                self.assert_blocked(result)
                self.assertEqual(result["code"], "sync_pending")
                self.assertFalse(studio_lifecycle.status(self.ws, "main").get("unconfirmed_receipt"))
                path.write_text(self.before, encoding="utf-8", newline="")
        self.assertEqual(self.transport.connect.call_count, 3)

    def test_pending_sql_during_connect_despite_clean_health(self):
        def insert():
            with self.ws.connect() as db:
                db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                              VALUES('late','main',?,?,'one','','','applied',0)""", (SESSION, self.path))
        self.transport.connect.side_effect = insert
        result = self.save()
        self.assert_blocked(result)
        self.assertEqual(result["code"], "sync_pending")
        self.assertEqual(result["pending"], [{"path": self.path, "kind": "operation_unconfirmed"}])
        self.assertEqual(observer_save.sync_fields(result), {"sync": result["sync"], "pending": result["pending"]})

    def test_a_blocked_save_names_the_files_that_wait(self):
        """The same in a save through Studio, whose error carries them."""
        self.ws.work_file("main", self.path).write_text(self.after, encoding="utf-8")
        with self.ws.connect() as db:
            for n in range(7):
                db.execute("INSERT INTO autosync(place,path,changed_at,state) VALUES('main',?,0,'pending')", (f"Workspace/{n}.luau",))
        waiting = [{"path": f"Workspace/{n}.luau", "kind": "bridge_pending"} for n in range(5)]
        result = self.save()
        self.assert_blocked(result)
        self.assertEqual(result["pending"], waiting)
        session = studio._session(self.ws, "main")
        session = studio.replace(session, edit=True)
        with patch.object(studio, "_session", return_value=session), self.assertRaises(studio._Unsaved) as raised:
            studio._require_session(self.ws, "main", session)
        self.assertEqual(studio._problem(raised.exception, "saving")["pending"], waiting)
        with self.ws.connect() as db:
            db.execute("DELETE FROM autosync")
        self.assertEqual(self.save()["pending"], [{"path": self.path, "kind": "local_change"}])

    def test_pid_reused_during_connect(self):
        self.transport.connect.side_effect = lambda: setattr(self.process, "return_value", 1.5)
        self.assert_blocked(self.save())

    @patch.object(observer_save, "_QUEUE_SECONDS", QUEUE_SECONDS)
    def test_elapsed_queue_budget_blocks_before_post(self):
        with patch.object(observer_save, "time", wraps=time) as clock:
            clock.monotonic.return_value = 100
            self.transport.connect.side_effect = lambda: setattr(clock.monotonic, "return_value", 101.5)
            result = self.save()
        self.assert_blocked(result)
        self.assertEqual(result["code"], "queue_expired")
        self.assertFalse(studio_lifecycle.status(self.ws, "main").get("unconfirmed_receipt"))

    @patch.object(observer_save, "_QUEUE_SECONDS", QUEUE_SECONDS)
    def test_send_uses_remaining_queue_budget_and_read_covers_native_http(self):
        with patch.object(time, "monotonic", return_value=100) as clock:
            self.transport.connect.side_effect = lambda: setattr(clock, "return_value", 100.25)
            result = self.save()
        self.assertTrue(result["receipt_confirmed"])
        send, read = self.transport.sock.settimeout.call_args_list
        self.assertEqual(send.args, (1.25,))
        self.assertEqual(read.args, (44.75,))
        self.transport.request.assert_called_once()

    def test_late_receipt_after_absolute_deadline_cannot_confirm_or_retry(self):
        with patch.object(time, "monotonic", return_value=100) as clock:
            def late():
                clock.return_value = 145
                return self.reply()
            self.transport.getresponse.side_effect = late
            result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.assertNotIn("version", result)
        self.assertEqual(self.save()["state"], "blocked")
        self.transport.request.assert_called_once()

    def test_connection_drift_before_dispatch(self):
        self.transport.connect.side_effect = lambda: self.write_status(api_port=30902)
        self.assert_blocked(self.save())

    def save_during_inventory_replacement(self, *, after_post):
        def session():
            with self.ws.connect() as db:
                return dict(db.execute("SELECT * FROM sessions WHERE place='main'").fetchone())

        expected = session()
        expected["inventory_id"] = "b" * 32 if expected["inventory_id"] == "a" * 32 else "a" * 32

        def replace():
            with self.ws.connect() as db:
                db.execute("UPDATE sessions SET inventory_id=? WHERE place='main'", (expected["inventory_id"],))
            if after_post:
                return self.reply()

        hook = self.transport.getresponse if after_post else self.transport.connect
        hook.side_effect = replace
        result = self.save()
        hook.assert_called_once()
        self.assertEqual(session(), expected)
        studio._studio_access.assert_not_called()
        studio.mcp_save.assert_not_called()
        self.assertNotIn("inventory_id", json.dumps(result))
        return result

    def test_reused_snapshot_during_connect_blocks_before_post(self):
        self.assert_blocked(self.save_during_inventory_replacement(after_post=False))
        self.assertFalse(studio_lifecycle.status(self.ws, "main").get("unconfirmed_receipt"))

    def test_reused_snapshot_after_post_cannot_confirm_the_receipt(self):
        result = self.save_during_inventory_replacement(after_post=True)
        self.assertEqual(result["state"], "unconfirmed")
        self.assertFalse(result["ok"] or result["receipt_confirmed"] or result["retryable"] or result["safe_to_close"])
        self.assertNotIn("version", result)
        self.assertIs(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"], True)
        self.transport.request.assert_called_once()

    def test_session_drift_after_post_drops_the_version(self):
        def lost():
            self.write_status(session="tc2a1234-s2")
            return self.reply()
        self.transport.getresponse.side_effect = lost
        result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.assertNotIn("version", result)
        self.transport.request.assert_called_once()

    def test_changed_snapshot_after_post_is_unconfirmed(self):
        def refresh():
            with self.ws.connect() as db:
                db.execute("UPDATE sessions SET snapshot_id=?", (SESSION + "-snap2",))
            return self.reply()
        self.transport.getresponse.side_effect = refresh
        result = self.save()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "unconfirmed")
        self.transport.request.assert_called_once()

    def test_timeout_does_not_authorize_another_write_or_close(self):
        self.transport.getresponse.side_effect = TimeoutError("private detail")
        result = self.save()
        self.assertEqual((result["state"], result["receipt_confirmed"]), ("unconfirmed", False))
        self.assertNotIn("private detail", json.dumps(result))
        self.assertTrue(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"])
        with self.assertRaisesRegex(ValueError, "unconfirmed"), studio_lifecycle.operation(self.ws, "main", "close_place"):
            self.fail("unexpected close")
        self.assertEqual(self.save()["state"], "blocked")
        self.transport.request.assert_called_once()

    def test_cli_rejects_redirect_without_repeating(self):
        self.transport.getresponse.side_effect = lambda: response(RECEIPT, status=307, Location="invalid")
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["studio-save", "--root", str(self.root), "--place", "main", "--no-progress"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())["state"], "unconfirmed")
        self.transport.request.assert_called_once()

    def test_mcp_carries_explicit_failure_and_no_unconfirmed_flag(self):
        def failed():
            return response(dict(self.envelope(), via="team-create", state="failed", code="save_refused",
                                 receipt_confirmed=False, retryable=False))
        self.transport.getresponse.side_effect = failed
        reply = mcp.handle(self.game, {"method": "tools/call", "params": {
            "name": "studio", "arguments": {"place": "main", "action": "save"}}})
        self.assertIs(reply["isError"], True)
        self.assertIn("save_refused", reply["content"][0]["text"])
        self.assertFalse(studio_lifecycle.status(self.ws, "main").get("unconfirmed_receipt"))
        self.transport.request.assert_called_once()

    def test_cancellation_during_dispatch_stops_the_wait(self):
        self.assertTrue(mcp.CALLS.begin(44))
        self.addCleanup(mcp.CALLS.end)
        self.transport.request.side_effect = lambda *args: mcp.CALLS.cancel(44)
        self.assertEqual(self.save()["state"], "unconfirmed")
        self.transport.sock.shutdown.assert_called_once()
        self.transport.request.assert_called_once()

    def test_partial_send_never_retries_or_uses_a_second_route(self):
        self.transport.request.side_effect = ConnectionResetError("private detail")
        result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.transport.request.assert_called_once()
        self.transport.getresponse.assert_not_called()
        self.assertFalse(result["retryable"])
        self.assertNotIn("private detail", str(result))

    def test_missing_key_does_not_recreate_it(self):
        self.ws.key_path.unlink()
        self.assert_blocked(self.save())
        self.assertFalse(self.ws.key_path.exists())

    def test_durable_marker_is_in_place_during_the_single_post(self):
        def inspect(*args):
            lifecycle = json.loads((self.ws.state / "studio-main.state.json").read_text())
            self.assertTrue(lifecycle["active"] and lifecycle["unconfirmed_receipt"])
            self.assertEqual(lifecycle["phase"], "saving")
            self.post("/heartbeat")
        self.transport.request.side_effect = inspect
        self.assertTrue(self.save()["receipt_confirmed"])
        self.transport.request.assert_called_once()

    def test_cancel_before_dispatch_does_not_send(self):
        self.assertTrue(mcp.CALLS.begin(45))
        self.addCleanup(mcp.CALLS.end)
        self.transport.connect.side_effect = lambda: mcp.CALLS.cancel(45)
        self.assert_blocked(self.save())

    def handoff_to_plugin(self):
        self.post("/disconnect")
        self.held.return_value = False
        self.write_status(state="handed-over-to-studio")
        plugin = dict(session="plugin", epoch=1, snapshot_id="plugin-snapshot")
        self.post("/snapshot/start", **plugin, count=1)
        self.post("/snapshot/batch", **plugin, scripts=[self.script(self.before)])
        self.post("/snapshot/finish", **plugin)
        self.post("/heartbeat", **plugin)
        owner = edit_owner.studio_route(self.ws, "main")
        self.assertTrue(owner.ready and owner.source == edit_owner.PLUGIN)

    def studio_sender(self):
        native = Mock(return_value={"status": "Saved", "version": 18})
        proxy = Mock()
        proxy.request.return_value = {"tools": [sessions.tool("list_roblox_studios"),
                                                sessions.tool("get_studio_state"),
                                                sessions.tool("save_place", "notes")]}

        def call(name, arguments):
            if name == "list_roblox_studios":
                return {"studios": [{"id": "first", "name": "Example", "placeId": 1}]}
            if name == "get_studio_state":
                self.assertEqual(arguments, {"studio_id": "first"})
                return dict(sessions.EDIT)
            self.assertEqual(name, "save_place")
            return native(arguments)

        proxy.call_tool.side_effect = call
        studio._studio_access.side_effect = lambda stack, place_id, *args: studio._StudioAccess(proxy, place_id)
        self.enterContext(patch.object(studio, "mcp_save", self.real_mcp_save))
        return native

    def cli_save(self, expected_exit):
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["studio-save", "--root", str(self.root), "--place", "main", "--no-progress"])
        self.assertEqual(code, expected_exit)
        return json.loads(output.getvalue())

    def test_observer_handoff_keeps_the_verified_studio_route(self):
        self.handoff_to_plugin()
        native = self.studio_sender()
        result = self.save(notes="title")
        self.assertEqual((result["via"], result["state"]), ("studio-mcp", "saved"))
        native.assert_called_once_with({"studio_id": "first", "notes": "title"})
        self.connection.assert_not_called()

    def test_cli_after_plugin_handoff_can_save_without_a_pending_receipt(self):
        self.handoff_to_plugin()
        native = self.studio_sender()
        result = self.cli_save(0)
        self.assertEqual((result["via"], result["state"], result["version"]), ("studio-mcp", "saved", 18))
        native.assert_called_once_with({"studio_id": "first"})
        self.connection.assert_not_called()

    def read_status_in_fresh_process(self):
        code = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from studioworkflow import studio_lifecycle
print(json.dumps(studio_lifecycle.status(SimpleNamespace(state=Path(sys.argv[2])), "main")))
"""
        package_root = Path(studio_lifecycle.__file__).resolve().parents[1]
        child = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", code, str(package_root), str(self.ws.state)],
            cwd=self.root, env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
            capture_output=True, timeout=15)
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout)

    def test_cli_after_plugin_handoff_cannot_repeat_a_timed_out_mcp_save(self):
        self.transport.getresponse.side_effect = TimeoutError
        lost = self.save()
        self.assertEqual((lost["via"], lost["state"], lost["code"]),
                         ("team-create", "unconfirmed", "save_unconfirmed"))
        self.transport.getresponse.assert_called_once()
        self.envelope()
        previous = self.read_status_in_fresh_process()
        self.assertIs(previous["unconfirmed_receipt"], True)
        self.assertEqual(previous["receipt_via"], "team-create")
        self.assertFalse(previous["active"] or previous["pending"])
        self.handoff_to_plugin()
        native = self.studio_sender()
        result = self.cli_save(1)
        self.assertEqual((result["state"], result["code"]), ("blocked", "previous_save_unconfirmed"))
        for answer in (lost, result):
            for key in ("ok", "receipt_confirmed", "retryable", "safe_to_close"):
                self.assertIs(answer[key], False)
            self.assertNotIn("version", answer)
        record = json.loads((self.ws.state / "studio-main.state.json").read_text(encoding="utf-8"))
        self.assertIs(record["unconfirmed_receipt"], True)
        self.assertIs(record["active"], False)
        self.assertNotEqual(record["op_id"], previous["op_id"])
        self.assertEqual(record["code"], "previous_save_unconfirmed")
        self.assertEqual(record["receipt_via"], "team-create")
        with self.assertRaisesRegex(ValueError, "Previous save unconfirmed"), \
                studio_lifecycle.operation(self.ws, "main", "close_place"):
            self.fail("unexpected close")
        with (patch.object(studio, "place_window_title", side_effect=AssertionError("unexpected Studio lookup")),
              patch.object(studio, "terminate", side_effect=AssertionError("unexpected close"))):
            closed = studio.close_place(self.ws, "main", wait=0)
        self.assertEqual((closed["state"], closed["code"]), ("not_saved", "save_unconfirmed"))
        self.assertIs(closed["safe_to_close"], False)
        self.assertIs(closed["retryable"], False)
        self.assertIs(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"], True)
        native.assert_not_called()
        studio._studio_access.assert_not_called()
        self.transport.request.assert_called_once()

    def test_plugin_disappears_after_native_dispatch_no_observer_fallback(self):
        self.handoff_to_plugin()
        native = self.studio_sender()

        def send(arguments):
            with self.ws.connect() as db:
                db.execute("UPDATE sessions SET epoch=epoch+1,complete=0,heartbeat=0")
            return {"status": "Saved", "version": 18}

        native.side_effect = send
        result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.assertFalse(result["receipt_confirmed"])
        self.assertFalse(result["retryable"])
        self.assertNotIn("version", result)
        self.assertTrue(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"])
        native.assert_called_once()
        self.connection.assert_not_called()


class ChangeTests(ObserverCase):
    def setUp(self):
        super().setUp()
        self.compiler = self.enterContext(patch.object(change.syntax, "check_syntax",
                                                       return_value={"ok": True, "checked": 1}))
        self.wait = self.enterContext(patch.object(mcp, "wait_for_change", side_effect=self.observe))
        self.real_proof = mcp.saved_proof
        self.proof = self.enterContext(patch.object(mcp, "saved_proof"))
        digest = bridge.digest(self.after)
        self.script_row = dict(path=self.path, version=17, saved_sha=digest, expected_sha=digest, contained=True)
        self.proof.return_value = dict(place="main", version=17, ok=True, read_only=True, scripts=[self.script_row])

    def observe(self, game, request):
        self.assertTrue(change.locked(game, "main", self.path))
        self.transport.request.assert_not_called()
        self.post("/changes", scripts=[self.script(self.after)])
        return {"all_synced": True}

    def invoke(self, **options):
        args = {"edits": [dict(path=self.path, old="10", new="12")], "save": True, "confirm": True}
        return mcp.call_tool(self.game, "change", {**args, **options})

    def test_save_requires_separate_boolean_confirmation_and_sync(self):
        for invalid in (dict(confirm=False), dict(confirm=1), dict(sync=False), dict(publish=True)):
            with self.subTest(invalid=invalid), self.assertRaises((mcp.ToolError, ValueError)):
                self.invoke(**invalid)
        self.compiler.assert_not_called()
        self.transport.request.assert_not_called()
        self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), self.before)

    def test_change_orders_delivery_then_receipt_then_exact_content(self):
        report = self.invoke()
        self.assertEqual((report["delivery"], report["save"], report["save_via"]),
                         ("observed", "saved", "team-create"))
        self.assertTrue(report["ok"] and report["receipt_confirmed"] and report["saved_content"])
        self.assertEqual(report["version"], report["save_version"])
        self.assertFalse(report["instance_edits_verified"])
        self.proof.assert_called_once_with(self.game, "main", {"paths": [self.path], "version": 17})
        self.transport.request.assert_called_once()

    def test_missing_sync_proof_never_reaches_save(self):
        self.wait.side_effect = None
        self.wait.return_value = {"all_synced": True}
        result = self.invoke()
        self.assertFalse(result["ok"])
        self.assertEqual(result["phase"], "sync")
        self.transport.request.assert_not_called()
        self.proof.assert_not_called()

    def test_edited_script_replaced_between_sync_and_save(self):
        self.transport.connect.side_effect = lambda: self.post("/changes", scripts=[self.script(self.before)])
        report = self.invoke()
        self.assertEqual(report["delivery"], "observed")
        self.assertEqual(report["save"], "blocked")
        self.assertFalse(report["ok"])
        self.transport.request.assert_not_called()
        self.proof.assert_not_called()

    def test_lost_receipt_never_queries_latest_or_rewrites_anything(self):
        self.transport.getresponse.side_effect = TimeoutError
        result = self.invoke()
        self.assertEqual(result["delivery"], "observed")
        self.assertEqual(result["save"], "unconfirmed")
        self.assertFalse(result["ok"] or result["receipt_confirmed"] or result["retryable"])
        self.assertNotIn("saved_content", result)
        self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), self.after)
        self.assertIs(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"], True)
        self.transport.request.assert_called_once()
        self.proof.assert_not_called()

    def test_refusal_never_falls_back_to_a_matching_copy(self):
        self.transport.getresponse.side_effect = lambda: response(dict(
            self.envelope(), via="team-create", state="blocked", code="expired",
            receipt_confirmed=False, retryable=False))
        result = self.invoke()
        self.assertEqual((result["phase"], result["save"], result["code"]), ("save", "blocked", "expired"))
        self.assertFalse(result["ok"])
        self.transport.request.assert_called_once()
        self.proof.assert_not_called()

    def test_native_failure_after_acceptance_is_unconfirmed(self):
        self.transport.getresponse.side_effect = lambda: response(dict(
            self.envelope(), via="team-create", state="unconfirmed", code="save_failed",
            receipt_confirmed=False, retryable=False))
        result = self.invoke()
        self.assertEqual((result["delivery"], result["save"], result["code"]),
                         ("observed", "unconfirmed", "save_failed"))
        self.assertFalse(result["ok"] or result["receipt_confirmed"] or result["retryable"])
        self.assertNotIn("save_version", result)
        self.assertTrue(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"])
        self.assertEqual(self.save()["state"], "blocked")
        self.transport.request.assert_called_once()
        self.proof.assert_not_called()

    def assert_proof_failed(self, contained, *, version=17):
        result = self.invoke()
        self.assertFalse(result["ok"])
        self.assertEqual((result["phase"], result["delivery"], result["save"]), ("proof", "observed", "saved"))
        self.assertTrue(result["receipt_confirmed"])
        self.assertEqual(result["save_version"], version)
        self.assertIs(result["saved_content"], contained)
        self.assertNotIn("private detail", str(result))
        self.assertNotIn("rollback", result)
        self.transport.request.assert_called_once()
        self.proof.assert_called_once()

    def test_newer_version_is_not_content_proof(self):
        self.proof.return_value["version"] = 18
        self.script_row["version"] = 18
        self.assert_proof_failed(None)

    def test_receipt_above_proof_limit_never_queries_latest(self):
        version = 2**53
        self.transport.getresponse.side_effect = lambda: response({**self.envelope(), **RECEIPT, "version": version})
        self.proof.side_effect = self.real_proof
        with patch.object(self.game, "cli", wraps=self.game.cli) as command:
            self.assert_proof_failed(None, version=version)
        self.proof.assert_called_once_with(self.game, "main", {"paths": [self.path], "version": version})
        self.assertNotIn("studio-saved", [call.args[0] for call in command.call_args_list])
        studio.latest_saved_version.assert_not_called()
        studio.download_place.assert_not_called()

    def test_unavailable_proof_does_not_invalidate_receipt(self):
        self.proof.side_effect = ValueError("private detail")
        self.assert_proof_failed(None)

    def test_divergence_is_distinct_from_unavailable(self):
        self.script_row.update(saved_sha=bridge.digest(self.before), contained=False)
        self.proof.return_value["ok"] = False
        self.assert_proof_failed(False)

    def test_wrong_expected_hash_even_on_success_is_unusable(self):
        self.script_row["expected_sha"] = bridge.digest(self.before)
        self.assert_proof_failed(None)
