"""The plugin's one-shot queue. All sessions and clocks are disposable."""

from contextlib import closing
import sqlite3
import time
from unittest.mock import patch

import test_sw160_bridge as fixtures
from studioworkflow import bridge, bridge_instances, bridge_recovery, edit_owner


EDIT = dict(op="set", place_id="1", writes=True, path="Workspace.Door", properties={"Anchored": True},
            cleared=[], cleared_attributes=[], if_properties={"Anchored": False})
READ = dict(op="get", place_id="1", writes=False, path="Workspace.Door")
OK = {"ok": True, "result": {"path": READ["path"], "changed": ["Anchored"]}}
CLONE = dict(op="clone", place_id="1", path=["Workspace", "Model"], writes=True, confirm=True)
CLONED = {"ok": True, "result": {"class": "Model", "name": "Copy", "descendants": 3,
                                  "path": "Workspace.Copy", "cloned_from": "Workspace.Model"}}


class InstanceQueue(fixtures.PluginCase):
    def setUp(self):
        super().setUp()
        self.ws.instance_routes = True
        self.open()

    def open(self, *extra):
        self.snapshot(self.record(), capabilities=["poll", "instances", *extra])
        self.inventory = edit_owner.read(self.ws, "main").identity[-1]

    def key(self, **fields):
        return dict(place="main", session=self.session, epoch=2, inventory_id=self.inventory,
                    id=f"{next(self.requests):032x}") | fields

    def put(self, key, payload=EDIT, seconds=20):
        return bridge_instances.client(self.ws, "/instance/request", dict(key, payload=payload, timeout_seconds=seconds))

    def status(self, key, **fields):
        return bridge_instances.client(self.ws, "/instance/status", dict(key, **fields))

    def beat(self, **fields):
        return self.post("/heartbeat", instances=True, **fields).get("instance_request")

    def result(self, key, reply=OK, **fields):
        return self.post("/instance/result", id=key["id"], reply=reply, **fields)

    def test_old_listener_does_not_grant_capability_even_with_new_python_package(self):
        start = dict(capabilities=["poll", "instances"], count=0, snapshot_id="replacement")
        self.post("/snapshot/start", **start, request_id="first")
        self.ws.instance_routes = False
        for request in ("first", "second"):
            self.assertEqual(self.post("/snapshot/start", **start, request_id=request)["capabilities"], ["poll"])
        self.open()
        self.assertEqual(self.info()["capabilities"], ["poll"])
        self.assertFalse(edit_owner.read(self.ws, "main").instances)
        self.assertEqual(self.put(self.key())["state"], "refused")

    def test_an_index_missing_history_columns_keeps_prior_writes_unknown(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE instance_requests(id TEXT PRIMARY KEY, place TEXT, session TEXT,
                epoch INTEGER, inventory_id TEXT, writes INTEGER, request_hash TEXT, state TEXT, expires REAL,
                payload TEXT, reply TEXT, error TEXT)""")
            db.execute("CREATE TABLE sessions(place TEXT, inventory_id TEXT)")
            db.execute("INSERT INTO sessions VALUES('main','present')")
            db.execute("""INSERT INTO instance_requests(id,place,inventory_id,writes,state,expires)
                VALUES('old','main','present',1,'completed',0)""")
            bridge_instances.install(db)
            self.assertEqual(bridge_instances.receipt(db, "old")["outcome"], "unknown")
            self.assertTrue(bridge_instances.pending_write(db, "main"))
            db.execute("UPDATE sessions SET inventory_id='new'")
            self.assertFalse(bridge_instances.pending_write(db, "main"))

    def test_plugin_must_negotiate_and_echo_its_capability(self):
        self.assertTrue(edit_owner.read(self.ws, "main").instances)
        key = self.key()
        self.assertEqual(self.put(key)["state"], "queued")
        self.assertNotIn("instance_request", self.post("/heartbeat"))
        self.assertNotIn("instance_request", self.post("/heartbeat", instances=1))
        self.assertIsNone(self.beat(protocol_version=2))
        self.assertEqual(self.beat()["payload"], EDIT)
        self.snapshot(self.record())
        self.inventory = edit_owner.read(self.ws, "main").identity[-1]
        self.assertEqual(self.put(self.key())["state"], "refused")

    def test_clone_requires_both_capabilities_and_an_explicit_heartbeat(self):
        self.assertEqual(self.put(self.key(), CLONE)["state"], "refused")
        self.open("instance_clone")
        key = self.key()
        payload = dict(CLONE, parent="Workspace", name="Copy")
        self.assertEqual(self.put(key, payload)["state"], "queued")
        self.assertIsNone(self.beat())
        self.assertIsNone(self.beat(instance_clone=1))
        self.assertEqual(self.status(key)["state"], "queued")
        job = self.beat(instance_clone=True, request_id="clone")
        self.assertEqual(job["payload"], payload)
        self.assertIsNone(self.beat(instance_clone=True, request_id="clone"))
        self.result(key, CLONED)
        self.assertEqual(self.status(key)["reply"], CLONED)
        self.assertEqual(self.ws.operation(key["id"])["outcome"], "applied_in_studio")

    def test_clone_rechecks_negotiation_at_delivery(self):
        self.open("instance_clone")
        key = self.key()
        self.assertEqual(self.put(key, CLONE)["state"], "queued")
        with self.ws.connect() as db:
            db.execute("""UPDATE sessions SET capabilities='["instances"]' WHERE place='main'""")
        self.assertIsNone(self.beat(instance_clone=True))
        self.assertEqual(self.status(key)["state"], "refused")

    def test_late_clone_ack_must_identify_the_requested_source_parent_and_name(self):
        for changes in ({}, {"cloned_from": "Workspace.Other"}, {"path": "ReplicatedStorage.Copy"},
                        {"name": "Another", "path": "Workspace.Another"}):
            with self.subTest(changes=changes):
                self.open("instance_clone")
                key = self.key()
                self.put(key, dict(CLONE, name="Copy"), seconds=2)
                self.beat(instance_clone=True)
                with patch.object(time, "time", return_value=time.time() + 4):
                    self.assertEqual(self.status(key)["state"], "uncertain")
                    self.result(key, dict(CLONED, result=CLONED["result"] | changes))
                    expected = "unknown" if changes else "applied_in_studio"
                    self.assertEqual(self.ws.operation(key["id"])["outcome"], expected)
                    with self.ws.connect() as db:
                        row = db.execute("SELECT payload FROM instance_requests WHERE id=?", (key["id"],)).fetchone()
                    self.assertIsNone(row["payload"])

    def test_clone_must_name_one_instance_and_cannot_carry_code_or_a_batch(self):
        self.open("instance_clone")
        for options in (dict(path=None), dict(path=[]), dict(path=["Workspace", ""]), dict(parent=True),
                        dict(path="Workspace..Door"), dict(path="Workspace/Script.luau"), dict(parent="Foo~9007199254740992"),
                        dict(parent="game"), dict(name=""), dict(name="ab\x00c"), dict(batch=[READ]),
                        dict(properties={}), dict(source="return 1"), dict(confirm=1), dict(writes=False)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.put(self.key(), CLONE | options)
        with self.assertRaises(ValueError):
            self.put(self.key(), {k: v for k, v in CLONE.items() if k != "confirm"})
        self.assertIsNone(self.beat(instance_clone=True))

    def test_poll_notifies_even_after_a_busy_heartbeat_and_never_delivers(self):
        poll = dict(place_id=1, session=self.session, mode="Edit", epoch=2, protocol_version=3,
                    request_id="poll", generation=0, wait_seconds=0)
        poll["generation"] = self.ws.poll(poll)["generation"]
        self.assertFalse(self.ws.poll(poll)["work"])
        key = self.key()
        self.put(key)
        self.assertTrue(self.ws.poll(poll)["work"])
        self.assertTrue(self.ws.poll(poll)["work"])
        self.assertEqual(self.status(key)["state"], "queued")
        self.assertEqual(self.beat()["id"], key["id"])
        self.assertFalse(self.ws.poll(poll)["work"])

    def test_lost_heartbeat_and_restarted_bridge_only_replay_the_receipt(self):
        key = self.key()
        self.put(key)
        first = self.beat(request_id="heartbeat")
        self.assertEqual((first["place_id"], first["session"], first["epoch"]), (1, self.session, 2))
        self.assertEqual(first["payload"], EDIT)
        self.assertGreater(first["expires_at"], time.time())
        self.ws = bridge.Workspace(self.root)
        self.ws.instance_routes = True
        self.assertIsNone(self.beat(request_id="heartbeat"))
        self.assertIsNone(self.beat())
        self.assertEqual(self.put(key)["state"], "delivered")
        self.assertEqual(self.status(key, cancel=True)["state"], "delivered")
        self.result(key, request_id="result")
        self.assertTrue(self.result(key, request_id="result")["ok"])
        other = dict(ok=False, error="different answer", restored=True)
        self.assertTrue(self.result(key, other)["ignored"])
        self.assertEqual(self.put(key), dict(ok=True, id=key["id"], state="completed", reply=OK))
        self.assertIsNone(self.beat())

    def test_unknown_id_is_never_a_refusal_and_changed_arguments_are_not_a_retry(self):
        key = self.key()
        self.assertEqual(self.status(key)["state"], "unknown")
        self.put(key)
        with self.assertRaisesRegex(ValueError, "another request"):
            self.put(key, READ)
        for different in (dict(place="hub"), dict(epoch=3), dict(session="other"), dict(inventory_id="b" * 32)):
            with self.assertRaisesRegex(ValueError, "another request"):
                self.status(key | different)
            payload = dict(EDIT, place_id="2") if "place" in different else EDIT
            self.assertEqual(self.put(self.key(**different), payload)["state"], "refused")
        self.assertEqual(self.beat()["id"], key["id"])

    def test_a_committed_result_is_recoverable_while_another_client_holds_the_writer_lock(self):
        key = self.key()
        self.put(key)
        self.beat()
        self.result(key)
        with self.ws.connect() as db:
            self.ws._begin(db)
            self.assertEqual(self.status(key, cancel=True)["reply"], OK)
            self.assertEqual(self.put(key)["reply"], OK)
            with self.assertRaisesRegex(ValueError, "another request"):
                self.put(key, READ)

    def test_cancellation_and_enqueue_are_mutually_exclusive(self):
        key = self.key()
        with self.assertRaisesRegex(ValueError, "/instance/status"):
            self.put(dict(key, cancel=True))
        self.assertIsNone(self.beat())

    def test_cancellation_that_wins_the_race_stops_a_late_post_without_claiming_a_refusal(self):
        key = self.key()
        self.assertEqual(self.status(key, cancel=True)["state"], "unknown")
        self.ws.compact_index(time.time() + 300)
        self.assertEqual(self.put(key)["state"], "unknown")
        self.assertIsNone(self.beat())
        self.assertEqual(bridge_instances.history(self.ws, "main")["requests"], [])
        self.open()
        self.ws.compact_index(time.time() + 300)
        with self.ws.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM instance_requests WHERE id=?", (key["id"],)).fetchone())
        self.assertEqual(self.put(key)["state"], "refused")

    def test_another_snapshot_without_changing_epoch_cannot_answer_or_inherit_work(self):
        first, second = self.key(), self.key()
        self.put(first)
        self.put(second)
        self.assertEqual(self.beat()["id"], first["id"])
        self.open()
        self.assertTrue(self.result(first)["ignored"])
        self.assertIsNone(self.beat())
        self.assertEqual(self.status(first)["state"], "uncertain")
        self.assertEqual(self.status(second)["state"], "refused")
        self.assertEqual(self.put(self.key(inventory_id=first["inventory_id"]))["state"], "refused")

    def test_script_delivery_keeps_its_own_heartbeat_and_receipt(self):
        self.local("return 2\n")
        script = self.ws.queue_apply("main", self.path)
        key = self.key()
        self.put(key)
        answer = self.post("/heartbeat", instances=True, request_id="script")
        self.assertEqual(answer["operations"][0]["id"], script["id"])
        self.assertNotIn("instance_request", answer)
        self.assertEqual(self.post("/heartbeat", instances=True, request_id="script"), answer)
        self.post("/operation/result", id=script["id"], outcome="applied")
        self.assertEqual(self.beat()["id"], key["id"])

    def test_answers_cannot_arrive_before_delivery_or_settle_another_request(self):
        first, second = self.key(), self.key()
        self.put(first)
        self.put(second, READ)
        self.assertTrue(self.result(first)["ignored"])
        self.beat()
        self.assertTrue(self.result(second)["ignored"])
        self.assertIsNone(self.beat())
        with self.assertRaisesRegex(ValueError, "instance result"):
            self.result(first, {"ok": True, "result": 3})
        self.assertEqual(self.status(first)["state"], "delivered")
        refusal = {"ok": False, "error": "property changed", "restored": True}
        self.result(first, refusal)
        self.assertEqual(self.status(first)["reply"], refusal)
        self.assertEqual(self.beat()["id"], second["id"])

    def test_a_pause_halts_writes_but_allows_readback_and_settlement(self):
        first, second, read = self.key(), self.key(), self.key()
        self.put(first)
        self.put(second)
        self.beat()
        self.ws.set_outbound_paused(True, place="main")
        self.assertEqual(self.status(second)["state"], "refused")
        self.assertEqual(self.put(self.key())["state"], "refused")
        self.put(read, READ)
        self.result(first)
        self.assertEqual(self.status(first)["reply"], OK)
        self.assertEqual(self.beat()["id"], read["id"])

    def test_intervening_unconfirmed_save_blocks_delivery(self):
        key = self.key()
        self.put(key)
        with patch.object(self.ws, "waits_for_save", return_value=True):
            self.assertIsNone(self.beat())
            self.assertEqual(self.put(self.key())["state"], "refused")
        self.assertEqual(self.status(key)["state"], "refused")
        self.assertIsNone(self.beat())

    def test_dead_client_blocks_later_writes_but_a_read_can_continue(self):
        first, second, read = self.key(), self.key(), self.key()
        self.put(first, seconds=3)
        self.put(second)
        self.put(read, READ)
        self.beat()
        with patch.object(time, "time", return_value=time.time() + 5):
            self.assertEqual(self.beat()["id"], read["id"])
            self.assertEqual(self.status(first)["state"], "uncertain")
            self.assertEqual(self.status(second)["state"], "refused")
            with self.ws.connect() as db:
                self.assertEqual(bridge_recovery._blocked(self.ws, db, "main"), "instance_delivery_unknown")
            self.open()
            self.assertTrue(self.result(first)["ignored"])
            with self.ws.connect() as db:
                self.assertIsNone(bridge_recovery._blocked(self.ws, db, "main"))

    def test_a_late_ack_can_settle_only_its_write_and_never_revives_other_requests(self):
        first, second = self.key(), self.key()
        self.put(first, seconds=3)
        self.put(second, dict(EDIT, path="Workspace.Other"))
        self.beat()
        with patch.object(time, "time", return_value=time.time() + 5):
            self.assertEqual(self.status(first)["state"], "uncertain")
            self.assertEqual(self.status(second)["state"], "refused")
            late = self.result(first, request_id="late")
            self.assertNotIn("ignored", late)
            self.assertEqual(self.result(first, request_id="late"), late)
            conflict = {"ok": False, "restored": True, "error": "refused"}
            with self.assertRaisesRegex(ValueError, "reused"):
                self.result(first, conflict, request_id="late")
            self.assertTrue(self.result(first, conflict)["ignored"])
            self.assertEqual(self.status(first), dict(ok=True, id=first["id"], state="completed", reply=OK))
            self.assertEqual(self.status(second)["state"], "refused")
            self.assertIsNone(self.beat())

    def test_no_late_ack_after_retention_or_compaction(self):
        key = self.key()
        self.put(key, seconds=3)
        self.beat()
        self.ws.config["heartbeat_timeout_seconds"] = 500
        with patch.object(time, "time", return_value=time.time() + 4 + bridge_instances.KEEP_SECONDS):
            self.assertTrue(self.result(key)["ignored"])
            self.ws.compact_index(time.time())
            self.assertTrue(self.result(key)["ignored"])
            self.assertEqual(self.status(key)["state"], "uncertain")

    def test_same_edit_with_new_id_stays_blocked_until_a_late_confirmation(self):
        first = self.key()
        self.put(first, seconds=2)
        self.beat()
        with patch.object(time, "time", return_value=time.time() + 4):
            self.assertEqual(self.put(self.key(), dict(reversed(list(EDIT.items()))))["state"], "refused")
            self.assertEqual(self.put(self.key(), dict(EDIT, path="Workspace.Other"))["state"], "queued")
            self.result(first)
            self.assertEqual(self.put(self.key())["state"], "queued")

    def test_compact_unknown_reply_cannot_be_replaced_or_repeated_in_this_generation(self):
        self.open("instance_clone")
        key = self.key()
        self.put(key, CLONE)
        self.beat(instance_clone=True)
        self.result(key, {"ok": True, "result": {"path": "Workspace.Copy"}})
        self.assertEqual(self.ws.operation(key["id"])["outcome"], "unknown")
        self.assertTrue(self.result(key, CLONED)["ignored"])
        self.ws.compact_index(time.time() + 300)
        self.assertEqual(self.put(self.key(), CLONE)["state"], "refused")
        self.open("instance_clone")
        self.assertEqual(self.put(self.key(), CLONE)["state"], "queued")

    def test_an_expired_queue_entry_may_be_a_delivery_awaiting_commit(self):
        key = self.key()
        self.put(key, seconds=2)
        with self.ws.connect() as db:
            db.execute("UPDATE instance_requests SET state='delivered' WHERE id=?", (key["id"],))
            with patch.object(time, "time", return_value=time.time() + 5):
                with self.assertRaisesRegex(ValueError, "busy|pending"):
                    with bridge_instances.studio_edit(self.ws, "main", ValueError):
                        self.fail("Studio MCP started while an instance delivery was committing")

    def test_gate_checks_that_outlast_the_request_do_not_publish_an_expired_write(self):
        key = self.key()
        self.put(key, seconds=2)
        now = time.time()

        def stall(*args, **kwargs):
            clock.return_value = now + 5
            return False

        with patch.object(time, "time", return_value=now) as clock, patch.object(self.ws, "waits_for_save", side_effect=stall):
            self.assertIsNone(self.beat())
        self.assertEqual(self.status(key)["state"], "refused")

    def test_capacity_cancellation_expiry_and_receipt_cleanup(self):
        first, second, third = self.key(), self.key(), self.key()
        with patch.object(bridge_instances, "MAX_PENDING", 2):
            self.put(first)
            self.put(second)
            self.assertEqual(self.put(third)["state"], "refused")
            self.assertEqual(self.status(first, cancel=True)["state"], "refused")
            self.assertEqual(self.put(first)["state"], "refused")
            self.assertEqual(self.beat()["id"], second["id"])
            self.result(second)
        read = self.key()
        self.put(read, READ)
        self.ws.auto_sync(now=time.time() + 31)
        self.assertEqual(self.status(read)["state"], "refused")
        self.ws.compact_index(time.time() + 300)
        self.assertEqual(self.status(read)["state"], "unknown")
        self.assertEqual(self.put(second)["state"], "unknown")
        self.assertIsNone(self.beat())

    def test_listener_switch_waits_only_for_live_queued_or_unconfirmed_writes(self):
        key = self.key()
        self.put(key)
        with self.ws.connect() as db:
            self.assertFalse(bridge_instances.pending_write(db, "main"))
            self.assertTrue(bridge_instances.pending_write(db, "main", include_queued=True))
            with patch.object(time, "time", return_value=time.time() + 31):
                self.assertFalse(bridge_instances.pending_write(db, "main", include_queued=True))
        self.beat()
        with self.ws.connect() as db:
            self.assertTrue(bridge_instances.pending_write(db, "main"))
        self.result(key)
        with self.ws.connect() as db:
            self.assertFalse(bridge_instances.pending_write(db, "main", include_queued=True))

    def test_history_survives_compaction_without_the_request_or_the_reply(self):
        refused = dict(ok=False, error="unchanged", restored=True)
        lost = dict(ok=False, error="lost", restored=False)
        unverified = dict(ok=True, result=dict(path="Workspace.B", unverified_properties=["Anchored"]))
        deletion = dict(READ, op="delete", writes=True, confirm=True)
        batch = dict(op="set", writes=True, place_id="1", reply_chars=50000,
                     batch=[dict(path="Workspace.A"), dict(path="Workspace.B")])

        def results(*entries):
            return {"ok": True, "result": {"results": list(entries)}}

        for payload, reply, expected in (
                (EDIT, OK, "applied_in_studio"),
                (deletion, dict(ok=True, result={"deleted": "Workspace.Door"}), "applied_in_studio"),
                (EDIT, refused, "refused"), (EDIT, lost, "unknown"),
                (EDIT, dict(OK, error="contradiction"), "unknown"),
                (EDIT, dict(refused, result=OK["result"]), "unknown"),
                (EDIT, dict(ok=True, result={}), "unknown"),
                (EDIT, unverified, "partial"),
                (EDIT, dict(ok=True, result=dict(path="Workspace.Door", unverified_properties=True)), "unknown"),
                (batch, results(OK, OK), "applied_in_studio"),
                (batch, results(OK, unverified), "partial"),
                (batch, results(refused, refused), "refused"),
                (batch, results(OK, refused), "partial"),
                (batch, results(OK, dict(OK, restored=True)), "unknown"),
                (batch, results(OK, dict(refused, error=12)), "unknown"),
                (batch, results(OK, lost), "unknown"),
                (batch, results(OK), "unknown")):
            with self.subTest(reply=reply):
                self.open()
                key = self.key()
                self.put(key, payload)
                self.assertEqual(self.beat()["id"], key["id"])
                self.result(key, reply)
                self.ws.compact_index(time.time() + 300)
                with self.ws.connect() as db:
                    row = db.execute("SELECT * FROM instance_requests WHERE id=?", (key["id"],)).fetchone()
                self.assertEqual(row["operation"], payload["op"])
                self.assertEqual(row["outcome"], expected)
                self.assertEqual(row["batch_size"], len(payload.get("batch", [])))
                self.assertIsNone(row["reply"])
                self.assertIsNone(row["payload"])

    def test_a_plugin_error_without_rollback_stops_pending_writes_and_automatic_recovery(self):
        key, other = self.key(), self.key()
        self.put(key)
        self.put(other)
        self.beat()
        self.result(key, dict(ok=False, error="interrupted", restored=False))
        self.assertEqual(self.status(other)["state"], "refused")
        self.assertIsNone(self.beat())
        with self.ws.connect() as db:
            self.assertEqual(bridge_recovery._blocked(self.ws, db, "main"), "instance_delivery_unknown")

    def test_runnable_code_and_unchecked_or_misdirected_writes_are_not_transportable(self):
        for message in (dict(EDIT, op="run", code="return 1"), dict(EDIT, code="return 1"), dict(EDIT, writes=False),
                        dict(EDIT, place_id="2"), dict(EDIT, if_properties={"Size": [1, None, 2]}),
                        dict(READ, op="delete", writes=True), dict(READ, op="delete", writes=True, confirm=1),
                        dict(READ, op="delete", writes=True, confirm=True, batch=[{"code": "return 1"}]),
                        dict(READ, payload={}), dict(READ, op="get", writes=0)):
            with self.subTest(message=message), self.assertRaises(ValueError):
                self.put(self.key(), message)
        self.assertIsNone(self.beat())
