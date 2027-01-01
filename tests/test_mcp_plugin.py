"""Instance routing with a negotiated plugin and Studio MCP in the same place."""

from dataclasses import replace
from unittest import mock

from studioworkflow import bridge_instances, edit_owner, mcp, mcp_bridge, mcp_route
from test_mcp_route import PART, RouteCase, refused


VIEW = edit_owner.View("ready", edit_owner.PLUGIN, ("plugin-a", 1, "snapshot", 1, "a" * 32), instances=True)
NEXT = replace(VIEW, identity=("plugin-a", 2, "next", 2, "b" * 32))
EDIT = {"path": PART["path"], "properties": {"Anchored": True}}
APPLIED = {"ok": True, "result": {"path": PART["path"], "changed": ["Anchored"], "undo_step": True}}


class PluginCase(RouteCase):
    def setUp(self):
        super().setUp()
        self.owner.return_value = VIEW
        self.posts, self.polls = [], []
        self.reply = lambda payload: APPLIED
        self.routes = self.enterContext(mock.patch.object(mcp_bridge, "routes", return_value={"instances"}))
        self.http = self.enterContext(mock.patch.object(mcp_bridge, "request", side_effect=self.exchange))
        self.config = self.enterContext(mock.patch.object(mcp, "read_config", return_value=self.game.config))
        self.enterContext(mock.patch.object(mcp, "pause"))

    def exchange(self, game, method, path, body, **options):
        self.assertEqual(method, "POST")
        self.assertEqual((body["place"], body["session"], body["epoch"], body["inventory_id"]),
                         ("main", "plugin-a", 1, "a" * 32))
        self.assertRegex(body["id"], r"^[0-9a-f]{32}$")
        if path == "/instance/request":
            bridge_instances._payload(game, body)
            self.posts.append(body)
            return {"ok": True, "id": body["id"], "state": "queued"}
        self.assertEqual(path, "/instance/status")
        self.polls.append(body)
        self.assertNotIn("payload", body)
        self.assertEqual(body["id"], self.posts[-1]["id"])
        return {"ok": True, "id": body["id"], "state": "completed", "reply": self.reply(self.posts[-1]["payload"])}

    def unknown(self, **fields):
        with self.assertRaises(mcp.ToolError) as error:
            self.call("set_properties", **(fields or EDIT))
        details = error.exception.details
        self.assertEqual((details["code"], details["instance_request_id"]), ("delivery_unknown", self.posts[-1]["id"]))
        self.assertIn((str(self.game.root), "main"), mcp.LIVE_EDITS)
        self.assertEqual(self.game.window.sent, [])
        self.game.live.assert_not_called()


class ReadTests(PluginCase):
    def test_auto_uses_the_plugin_without_an_mcp_launcher(self):
        self.running.side_effect = AssertionError("Studio MCP was probed")
        self.reply = lambda request: {"ok": True, "result": {**PART, "properties": [], "missing": ["Missing"]}}
        answer = self.call("get_instance", path=PART["path"], properties=["Missing"])
        self.assertEqual((answer["source"], answer["edit_session"], answer["age_seconds"]), ("plugin", VIEW.session, 0))
        self.assertEqual(answer["properties"], {"Missing": None})
        self.assertEqual(self.posts[0]["payload"], {"op": "get", "writes": False, "place_id": "7",
                                                    "properties": ["Missing"], "path": PART["path"]})
        self.game.live.assert_not_called()
        self.saved.assert_not_called()

    def test_a_plugin_refusal_and_a_studio_refusal_are_final(self):
        self.reply = lambda request: {"ok": False, "error": "access refused"}
        with self.assertRaisesRegex(mcp.ToolError, "Plugin: access refused"):
            self.call("explorer")
        self.assertEqual(self.game.window.sent, [])
        self.routes.return_value = set()
        with mock.patch.object(mcp, "send_studio", side_effect=mcp.StudioRefusal("request denied")):
            with self.assertRaisesRegex(mcp.ToolError, "request denied"):
                self.call("explorer")
        self.saved.assert_not_called()

    def test_an_instance_name_cannot_make_an_observer_refusal_look_like_a_timeout(self):
        self.owner.return_value = edit_owner.View("ready", edit_owner.OBSERVER, ("tc-a", 1))
        self.game.live.side_effect = refused('game has no child named "expired request, no operation started"')
        with self.assertRaisesRegex(mcp.ToolError, "no child named"):
            self.call("explorer", path="expired request, no operation started")
        self.game.live.assert_called_once()
        self.assertEqual(self.game.window.sent, [])
        self.saved.assert_not_called()

    def test_a_missing_route_gives_way_only_for_automatic_reads(self):
        self.routes.return_value = set()
        self.assertEqual(self.call("explorer")["source"], "studio")
        with self.assertRaisesRegex(mcp.ToolError, "bridge"):
            self.call("explorer", backend="plugin")
        with self.assertRaisesRegex(mcp.ToolError, "Nothing was sent"):
            self.call("set_properties", **EDIT)
        self.assertEqual(len(self.game.window.sent), 1)
        self.http.assert_not_called()

    def test_pinned_saved_and_observer_reads_never_try_live_studio(self):
        self.keep("main-last.rbxl", age=10)
        self.query.side_effect = lambda request: {"matches": [PART], "truncated": False}
        found = self.call("find_instances", name="Part", backend="saved")
        self.assertEqual(found["source"], "last_export")
        self.game.live.assert_not_called()
        with self.assertRaisesRegex(mcp.ToolError, "studio_owns_edit"):
            self.call("explorer", backend="observer")
        self.game.live.assert_not_called()
        self.assertEqual(self.game.window.sent, [])
        self.http.assert_not_called()

    def test_find_uses_the_same_plugin_for_all_properties(self):
        def reply(request):
            if request["op"] == "find":
                return {"ok": True, "result": {"results": [dict(PART) for _ in range(101)]}}
            return {"ok": True, "result": {"results": [
                {"ok": True, "result": {**PART, "properties": {"Anchored": True}}} for _ in request["batch"]]}}

        self.reply = reply
        answer = self.call("find_instances", name="Part", properties=["Anchored"], limit=101)
        self.assertEqual([post["payload"]["op"] for post in self.posts], ["find", "get"])
        self.assertEqual([item["properties"] for item in answer["results"]], [{"Anchored": True}] * 101)
        self.owner.side_effect = [VIEW, VIEW, VIEW, NEXT]
        found = self.call("find_instances", name="Part", properties=["Anchored"], limit=101)
        self.assertIn("edit_owner_changed", found["properties_error"])
        self.assertEqual(len(self.posts), 3)

    def test_runtime_reads_require_the_chosen_window_and_never_fall_back(self):
        self.game.window.playing = True
        self.game.window.rows.append({"id": "another", "placeId": 7, "name": "Test"})
        for target in ("Client", "Server"):
            self.game.window.answer = lambda request: {"ok": True, "result": {"seen": request["datamodel_type"]}}
            answer = self.call("explorer", target=target, studio_id="window")
            self.assertEqual((answer["source"], answer["target"], answer["seen"], answer["temporary"]),
                             ("studio", target, target, True))
            sent = self.game.window.sent[-1]
            self.assertEqual((sent["studio_id"], sent["datamodel_type"]), ("window", target))
            with self.assertRaises(mcp.ToolError):
                self.call("explorer", target=target, backend="plugin")
            with self.assertRaises(mcp.ToolError):
                self.call("explorer", target=target, studio_id="other")
        self.game.window.playing = False
        with self.assertRaises(mcp.ToolError):
            self.call("get_instance", path=PART["path"], target="Server", studio_id="window")
        self.assertEqual(len(self.game.window.sent), 2)
        self.game.live.assert_not_called()
        self.http.assert_not_called()
        self.saved.assert_not_called()


class EditTests(PluginCase):
    def test_script_and_path_aliases_are_refused_before_any_batch_edit(self):
        for name in ("Source", "source", "Source\0", "ScriptGuid", "LinkedSource", "parent", "name"):
            with self.subTest(name=name), self.assertRaisesRegex(mcp.ToolError, "Nothing was sent"):
                self.call("set_properties", edits=[EDIT, {"path": "Workspace.Script", "properties": {name: None}}])
        self.game.live.assert_not_called()
        self.http.assert_not_called()

    def test_both_studio_transports_accept_the_same_guard_and_undo(self):
        guard = {"Attributes": {"Count": 0}, "Anchored": False}
        received = []
        self.game.window.answer = self.reply = lambda request: received.append(request) or APPLIED
        for backend in ("plugin", "studio"):
            answer = self.call("set_properties", backend=backend, if_properties=guard, expect=VIEW.session, **EDIT)
            self.assertEqual((answer["source"], answer["ok"], answer["server_confirmed"]), (backend, True, False))
            self.assertEqual(answer["delivery"], {"status": "applied_in_studio", "retry_safe": False})
            self.assertIn("Ctrl+Z", answer["note"])
            self.assertIs(answer["undo_step"], True)
            if backend == "plugin":
                self.assertEqual(answer["instance_request_id"], self.posts[0]["id"])
        self.assertEqual(received[0], received[1])
        self.assertEqual(received[0]["if_properties"], guard)
        self.game.live.assert_not_called()

    def test_a_guard_is_never_lost_or_forwarded_to_an_older_observer(self):
        for guard in (None, [], {}, {"a": [None]}, {"b": 2**53}, {"Source": "x"}, {"ScriptGuid": "x"}):
            with self.subTest(guard=guard), self.assertRaises(mcp.ToolError):
                self.call("set_properties", if_properties=guard, **EDIT)
        for args in ({"edits": [EDIT], "if_properties": {"Name": "Part"}},
                     {"edits": [{**EDIT, "if_properties": None}]}):
            with self.assertRaises(mcp.ToolError):
                self.call("set_properties", **args)
        self.owner.return_value = edit_owner.View("ready", edit_owner.OBSERVER, ("tc1", 1))
        for backend in ("auto", "observer", "studio", "saved"):
            with self.assertRaises(mcp.ToolError):
                self.call("set_properties", backend=backend, if_properties={"Anchored": False}, **EDIT)
        self.game.live.assert_not_called()
        self.http.assert_not_called()
        self.assertEqual(self.game.window.sent, [])

    def test_expect_and_backend_are_checked_before_any_edit(self):
        for fields in ({"expect": "observer"}, {"expect": NEXT.session}, {"backend": "observer"},
                       {"backend": "saved"}, {"backend": "other"}):
            with self.subTest(fields=fields), self.assertRaises(mcp.ToolError):
                self.call("set_properties", edits=[EDIT], **fields)
        with self.assertRaises(mcp.ToolError):
            self.call("live_luau", backend="plugin", code="return 1", confirm=True)
        with self.assertRaises(mcp.ToolError):
            self.call("delete_instance", path=PART["path"])
        self.game.live.assert_not_called()
        self.http.assert_not_called()
        self.assertEqual(self.game.window.sent, [])
        self.game.window.answer = lambda code: "42"
        answer = self.call("live_luau", code="return 42", confirm=True)
        self.assertEqual(answer["delivery"], {"status": "returned", "retry_safe": False})
        self.assertEqual((answer["source"], answer["server_confirmed"]), ("studio", False))

    def test_delete_and_create_are_one_ordered_batch_each(self):
        paths = ["Workspace.A", "Workspace.A.B"]
        self.reply = lambda payload: {"ok": True, "result": {"undo_step": True, "results": [
            {"ok": True, "result": {"deleted": edit["path"]}} for edit in payload["batch"]]}}
        deleted = self.call("delete_instance", paths=paths, confirm=True)
        payload = self.posts[0]["payload"]
        self.assertIs(payload["confirm"], True)
        self.assertEqual([item["path"] for item in payload["batch"]], paths[::-1])
        self.assertEqual([item["path"] for item in deleted["results"]], paths)
        self.assertEqual(deleted["instance_request_id"], self.posts[0]["id"])
        self.reply = lambda payload: {"ok": True, "result": {"undo_step": True, "results": [
            {"ok": True, "result": {"path": paths[0]}},
            {"ok": False, "error": "Bad class", "restored": True}]}}
        made = self.call("create_instance", edits=[{"class": "Folder", "name": "A", "parent": "Workspace"},
                                                  {"class": "Bad", "name": "B", "parent": paths[0]}])
        self.assertEqual(self.posts[1]["payload"]["batch"][1]["under"], 0)
        self.assertEqual((made["source"], made["delivery"]["status"]), ("plugin", "partial"))
        self.assertEqual(made["counts"], {"applied_in_studio": 1, "refused": 1})
        self.assertIn("Ctrl+Z", made["note"])
        self.assertIs(made["undo_step"], True)
        self.assertEqual(len(self.posts), 2)

    def test_invalid_receipts_and_failed_rollbacks_are_unknown(self):
        for reply in ({"ok": True, "result": {}}, {"ok": False, "error": "partial", "restored": False},
                      {"ok": True, "result": {"path": False}}, {"ok": "yes"}, None):
            with self.subTest(reply=reply):
                self.reply = lambda request: reply
                self.unknown()
        self.reply = lambda request: {"ok": True, "result": {"results": [{"ok": True, "result": {}}]}}
        self.unknown(edits=[EDIT])
        self.assertEqual(len(self.posts), 6)

    def test_the_preflight_and_the_reply_belong_to_one_session(self):
        for backend in ("plugin", "studio"):
            with self.subTest(backend=backend):
                self.owner.return_value = VIEW
                self.game.window.answer = self.reply = lambda request: setattr(self.owner, "return_value", NEXT) or APPLIED
                with self.assertRaises(mcp.ToolError) as error:
                    self.call("set_properties", backend=backend, **EDIT)
                self.assertEqual(error.exception.details["code"], "delivery_unknown")
        self.assertEqual((len(self.posts), len(self.game.window.sent)), (1, 1))

    def test_studio_changes_owner_during_preflight(self):
        probe = self.game.window.call_tool

        def replaced(name, arguments):
            if name == "get_studio_state":
                self.owner.return_value = NEXT
            return probe(name, arguments)

        self.game.window.call_tool = replaced
        with self.assertRaises(mcp.ToolError) as error:
            self.call("set_properties", backend="studio", **EDIT)
        self.assertEqual(error.exception.details["code"], "edit_owner_changed")
        self.assertEqual(self.game.window.sent, [])
        self.assertFalse(mcp.LIVE_EDITS)
        self.http.assert_not_called()

    def test_a_config_change_is_detected_before_queueing(self):
        self.config.return_value = {}
        with self.assertRaises(mcp.ToolError) as error:
            self.call("set_properties", **EDIT)
        self.assertEqual(error.exception.details["code"], "workspace_changed")
        self.http.assert_not_called()

    def test_cancellation_only_withdraws_an_undelivered_request(self):
        def cancel(game, method, path, body, **options):
            if path == "/instance/request":
                mcp.CALLS.cancel(1)
                return self.exchange(game, method, path, body, **options)
            self.assertTrue(body["cancel"])
            return {"ok": True, "id": body["id"], "state": "refused", "error": "cancelled"}

        self.http.side_effect = cancel
        mcp.CALLS.begin(1)
        self.addCleanup(mcp.CALLS.end)
        with self.assertRaisesRegex(mcp.ToolError, "cancelled.*Nothing was sent"):
            mcp_route.write(mcp, self.game, "main", "set", EDIT)
        self.assertEqual((len(self.posts), self.http.call_count), (1, 2))
        self.assertFalse(mcp.LIVE_EDITS)

    def test_a_contradictory_answer_cannot_prove_nothing_was_sent(self):
        def inconsistent(game, method, path, body, **options):
            reply = self.exchange(game, method, path, body, **options)
            reply["state"] = "delivered" if path == "/instance/request" else "refused"
            return reply

        self.http.side_effect = inconsistent
        self.unknown()
        self.assertEqual(self.http.call_count, 2)
