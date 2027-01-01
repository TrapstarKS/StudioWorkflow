"""An observer write with a lost answer must not start a second edit."""

import http.client
import io
import json
from unittest import mock
import urllib.error

from studioworkflow import edit_owner, mcp, mcp_plugin, mcp_route, new_scripts
import test_new_scripts


class ObserverReplies(test_new_scripts.NewScriptCase):
    def setUp(self):
        super().setUp()
        self.send = self.enterContext(mock.patch.object(mcp, "loopback_opener")).return_value.open
        self.enterContext(mock.patch.object(mcp_route, "studio_running", side_effect=AssertionError))
        self.enterContext(mock.patch.object(mcp_route, "BUSY_PAUSE", 0))

    def create(self, **arguments):
        return mcp.call_tool(self.game, "create_instance", {"parent": "ReplicatedStorage", "class": "Folder", **arguments})

    def unknown(self, response):
        self.send.reset_mock()
        mcp.LIVE_EDITS.clear()
        self.send.side_effect = [response]
        with self.assertRaises(mcp.ToolError) as raised:
            self.create(name="A")
        error = raised.exception
        self.assertEqual(error.details["code"], "delivery_unknown")
        self.assertEqual(new_scripts.outcome(error, mcp), "unknown")
        self.assertIn((str(self.game.root), "main"), mcp.LIVE_EDITS)
        self.send.assert_called_once()

    def test_a_bad_answer_cannot_confirm_the_edit(self):
        for body in (b'null', b'[]', b'{}', b'{"ok":false,"ok":true}', b'{"ok":1}', b'{"ok":true,"delivery":null}',
                     b'{"ok":true,"save_confirmed":true}', b'{"ok":true,"server_confirmed":true}',
                     b'{"ok":true,"local_ok":false}', b'{"ok":true,"error":"write refused"}',
                     b'{"ok":true,"delivery":{"status":"sent","retry_safe":true}}',
                     b'{"delivery":{"status":"failed","status":"unconfirmed"}}', b'{"delivery":{"status":["sent"]}}',
                     b'{"ok":true,"value":NaN}', b'{"ok":true,"value":1e999}', b'[' * 2000 + b']' * 2000):
            with self.subTest(body=body[:80]):
                self.unknown(io.BytesIO(body))

    def test_an_unreadable_error_is_not_a_refusal(self):
        for body in (b'{"error":', b'{}', b'{"error":false}', b'{"error":"one","error":"two"}'):
            with self.subTest(body=body):
                self.unknown(urllib.error.HTTPError("http://127.0.0.1/", 400, "", {}, io.BytesIO(body)))
        for fault in (http.client.IncompleteRead(b"{", 42), ConnectionResetError(), TimeoutError()):
            with self.subTest(fault=fault):
                stream = mock.Mock()
                stream.read.side_effect = fault
                self.unknown(urllib.error.HTTPError("http://127.0.0.1/", 400, "", {}, stream))

    def test_bad_outgoing_counts_cannot_promote_an_edit_to_sent(self):
        for batch in (None, {"queued": 2}, {"left": 1}, {"queued": 1, "left": 2}, {"server_confirmed": True},
                      {"queued": True, "left": 1}, {"queued": 2, "left": "0"}):
            with self.subTest(batch=batch):
                delivery = {"status": "unconfirmed", "batches": [batch], "retry_safe": False}
                self.unknown(io.BytesIO(json.dumps({"local_ok": True, "delivery": delivery}).encode()))

    def test_only_the_queue_can_prove_a_503_started_nothing(self):
        for code, text in ((503, "delivery uncertain"), (500, "Request overlapped a Team Create save; no operation started"),
                           (504, "Expired request or changed Team Create session; no operation started")):
            with self.subTest(code=code):
                body = json.dumps({"error": text, "elapsed_ms": 3}).encode()
                self.unknown(urllib.error.HTTPError("http://127.0.0.1/", code, "", {}, io.BytesIO(body)))

    def test_a_name_in_a_refusal_is_not_an_instruction_to_repeat_the_edit(self):
        body = b'{"error":"No operation started is not a creatable class","elapsed_ms":3}'
        self.send.side_effect = [urllib.error.HTTPError("http://127.0.0.1/", 400, "", {}, io.BytesIO(body))]
        with self.assertRaisesRegex(mcp.ToolError, "not a creatable class") as raised:
            self.create(name="A")
        self.assertEqual(new_scripts.outcome(raised.exception, mcp), "refused")
        self.send.assert_called_once()
        self.assertEqual(mcp.LIVE_EDITS, {})

    def test_a_refusal_before_dispatch_still_allows_a_retry(self):
        message = "Sync bridge unavailable or refreshing. Check status and connect without take_over. No operation started."
        body = json.dumps({"error": message, "elapsed_ms": 3}).encode()
        self.send.side_effect = [urllib.error.HTTPError("http://127.0.0.1/", 400, "", {}, io.BytesIO(body)),
                                 io.BytesIO(b'{"path":"ReplicatedStorage.A"}')]
        self.assertEqual(self.create(name="A")["path"], "ReplicatedStorage.A")
        self.assertEqual(self.send.call_count, 2)

    def test_refusal_mixed_with_delivery_evidence_cannot_authorize_a_retry(self):
        for code, message in ((400, "Request overlapped a Team Create save; no operation started"),
                              (503, "Observer queue full or closed; no operation started")):
            for extra in ({"started": True}, {"delivery": {"status": "sent"}}, {"ok": True}, {"elapsed_ms": False}):
                with self.subTest(status=code, response=extra):
                    body = json.dumps({"error": message, **extra}).encode()
                    self.unknown(urllib.error.HTTPError("http://127.0.0.1/", code, "", {}, io.BytesIO(body)))

    def test_a_pause_between_choosing_the_observer_and_dispatch_blocks_the_write(self):
        key = self.game.key()
        self.send.side_effect = lambda *args, **kwargs: io.BytesIO(b'{"path":"ReplicatedStorage.A"}')

        def pause():
            self.ws.set_outbound_paused(True, place=scope)
            return key

        for scope in (None, "main"):
            with self.subTest(scope=scope), mock.patch.object(self.game, "key", side_effect=pause) as prepare:
                with self.assertRaisesRegex(mcp.ToolError, "outbound_paused"):
                    self.create(name="A")
                prepare.assert_called_once()
                self.send.assert_not_called()
                self.assertEqual(mcp.LIVE_EDITS, {})
            self.ws.set_outbound_paused(False, place=scope)

    def test_an_outbound_pause_preserves_reads(self):
        self.ws.set_outbound_paused(True)
        self.send.side_effect = [io.BytesIO(b'{"path":"ReplicatedStorage"}')]
        result = self.game.live("main", "get", path="ReplicatedStorage")
        self.assertEqual(result["path"], "ReplicatedStorage")
        self.send.assert_called_once()

    def test_the_rest_of_a_list_stays_unsent_when_an_answer_is_lost(self):
        self.send.side_effect = [io.BytesIO(b'{"path":"ReplicatedStorage.A","ok":true}'), io.BytesIO(b'null')]
        result = self.create(edits=[{"name": name} for name in "ABC"])
        self.assertEqual([row["status"] for row in result["results"]], ["unconfirmed", "unknown", "not_sent"])
        self.assertEqual(result["code"], "delivery_unknown")
        self.assertEqual(self.send.call_count, 2)


class LostCreate(test_new_scripts.NewScriptCase):
    def test_a_timeout_cannot_make_apply_send_a_create_again(self):
        paths = [self.save(f"ReplicatedStorage/{name}.luau") for name in "AB"]

        self.place.fault = lambda request: request["op"] == "create" and (504, {"error": "No operation started"})
        with mock.patch.object(mcp, "pause", side_effect=self.expire):
            answer = self.apply(*paths)
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])
        self.assertEqual(list(self.states(answer).values()), ["unknown", "refused"])

    def expire(self, *_):
        self.late = 1000

    def test_only_the_requested_missing_child_is_permission_to_create(self):
        def response(request):
            if request.get("path", [])[-1:] == ["A"]:
                return status, {"error": message}

        self.place.fault = response
        for status, message in ((500, 'ReplicatedStorage has no child named "A"'),
                                (400, 'ReplicatedStorage has no child named "B"'),
                                (400, 'game has no child named "ReplicatedStorage"')):
            with self.subTest(status=status, message=message):
                answer = self.apply(self.save("ReplicatedStorage/A.luau"))
                self.assertEqual(answer["counts"], {"refused": 1})
                self.assertEqual(self.place.creates, [])


class PluginCreate(test_new_scripts.NewScriptCase):
    def connect(self):
        self.session = "plugin-a"
        self.ws.instance_routes = True
        self.held.side_effect = lambda path: False
        self.snapshot_at(1)
        self.enterContext(mock.patch.object(mcp_route, "studio_running", side_effect=AssertionError))
        self.enterContext(mock.patch.object(self.game, "live", side_effect=AssertionError))
        self.enterContext(mock.patch.object(mcp_plugin, "exchange", side_effect=self.exchange))
        self.path = self.save("ServerScriptService/Main.server.luau")

    def snapshot_at(self, epoch, *, snapshot=None):
        snapshot = snapshot or f"plugin-snap{epoch}"
        self.post("/snapshot/start", count=0, epoch=epoch, snapshot_id=snapshot,
                  capabilities=["instances"])
        self.post("/snapshot/finish", epoch=epoch, snapshot_id=snapshot)

    def exchange(self, host, game, place, view, request, *, request_id=None):
        self.place.requests.append(request)
        self.assertEqual(view.identity[:2], (self.session, 1))
        self.assertEqual(request_id is not None, request["writes"])
        try:
            return {"ok": True, "result": getattr(self.place, request["op"])(request)}
        except LookupError as error:
            return {"ok": False, "error": str(error), "restored": True}

    def test_a_script_and_its_context_go_to_the_same_plugin_that_checked_the_parent(self):
        result = self.apply(self.path)
        self.assertEqual((result["source"], result["ok"]), ("plugin", True))
        self.assertEqual([request["op"] for request in self.place.requests], ["get", "get", "create"])
        create, = self.place.creates
        self.assertEqual((create["class"], create["properties"], create["source"]),
                         ("Script", {"RunContext": "Server"}, "return 1\n"))
        self.assertIsNone(self.game.expected)

    def unverified(self, *fields):
        create = self.place.create
        self.enterContext(mock.patch.object(self.place, "create", side_effect=lambda request: {
            **create(request), "unverified_properties": list(fields)}))

    def test_confirmed_source_does_not_verify_run_context_or_allow_more_creates(self):
        self.unverified("RunContext", "Source")
        result = self.apply(self.path, self.save("ServerScriptService/Other.server.luau"))
        first, second = result["files"]
        self.assertFalse(result["ok"])
        self.assertTrue(first["confirmed"])
        self.assertEqual(first["unverified_properties"], ["RunContext"])
        self.assertIn("unverified_properties", first["warnings"][0])
        self.assertEqual(second["state"], "refused")
        self.assertEqual(self.place.made(), ["ServerScriptService.Main"])

    def test_the_bridge_can_verify_source_after_creation(self):
        self.unverified("Source")
        result = self.apply(self.path)
        self.assertTrue(result["ok"])
        self.assertTrue(result["files"][0]["confirmed"])
        self.assertNotIn("unverified_properties", result["files"][0])
        self.assertNotIn("stopped", result)

    def test_an_epoch_change_at_dispatch_never_switches_editors(self):
        write = mcp_route.write

        def rejoin(*args, **kwargs):
            self.snapshot_at(2)
            self.assertEqual(edit_owner.read(self.game, "main").identity[:2], (self.session, 2))
            return write(*args, **kwargs)

        with mock.patch.object(mcp_route, "write", side_effect=rejoin) as send:
            answer = self.apply(self.path)
        send.assert_called_once()
        self.assertEqual(answer["counts"], {"refused": 1})
        self.assertIn("editor_differs", answer["stopped"])
        self.assertEqual(self.place.creates, [])

    def test_a_new_inventory_at_dispatch_invalidates_the_previous_parent_lookup(self):
        write = mcp_route.write

        def refresh(*args, **kwargs):
            self.snapshot_at(1, snapshot="plugin-replacement")
            new = edit_owner.read(self.game, "main")
            self.assertEqual(new.identity[:2], (self.session, 1))
            self.assertNotEqual(new.identity[4], kwargs["expected_view"].identity[4])
            return write(*args, **kwargs)

        with mock.patch.object(mcp_route, "write", side_effect=refresh) as send:
            answer = self.apply(self.path)
        send.assert_called_once()
        self.assertEqual(answer["counts"], {"refused": 1})
        self.assertIn("edit_owner_changed", answer["stopped"])
        self.assertEqual(self.place.creates, [])
