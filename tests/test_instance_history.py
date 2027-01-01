"""Recovery through both public interfaces, without a write, an engine or an editor."""

import io
import json
import time
from contextlib import redirect_stdout
from unittest.mock import patch

import test_sw160_bridge as fixtures
from studioworkflow import __main__ as cli, bridge_instances, edit_owner, mcp


class InstanceHistory(fixtures.PluginCase):
    def setUp(self):
        super().setUp()
        self.ws.instance_routes = True
        self.snapshot(capabilities=["instances"])
        self.view = edit_owner.read(self.ws, "main")
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)

    def submit(self, *, writing=True):
        key = dict(id=f"{next(self.requests):032x}", place="main", session=self.session, epoch=2,
                   inventory_id=self.view.identity[-1])
        payload = dict(place_id="1", op="create", parent="Workspace", name="Demo", source="private source",
                       writes=True, **{"class": "ModuleScript"}) if writing else dict(
                           place_id="1", op="get", writes=False, path="Workspace")
        result = bridge_instances.client(self.ws, "/instance/request",
                                         dict(key, payload=payload, timeout_seconds=20))
        self.assertEqual(result["state"], "queued")
        return key["id"]

    def finish(self, identifier, result=None):
        job = self.post("/heartbeat", instances=True)["instance_request"]
        self.assertEqual(job["id"], identifier)
        if result is not None:
            self.post("/instance/result", id=job["id"], reply={"ok": True, "result": result})

    def read(self, **args):
        return mcp.call_tool(self.game, "history", {"place": "main", **args})

    def command(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["--root", str(self.root), *args]), 0)
        return json.loads(output.getvalue())

    def test_a_receipt_survives_reply_compaction_but_never_claims_a_save(self):
        key = self.submit()
        self.assertEqual(self.read(operation=key)["outcome"], "pending")
        self.finish(key, {"path": "Workspace.Demo", "text": "private reply"})
        before = self.read(operation=key)
        with self.ws.connect() as db:
            bridge_instances.compact(db, time.time() + 999)
        after = self.command("operation", key)
        self.assertEqual(before, after)
        self.assertEqual((before["state"], before["outcome"]), ("completed", "applied_in_studio"))
        self.assertFalse(any(before[k] for k in ("retry_safe", "server_confirmed", "save_confirmed")))
        for secret in (self.session, self.view.identity[-1], "private", "Workspace.Demo"):
            self.assertNotIn(secret, json.dumps(after))
        with self.assertRaisesRegex(mcp.ToolError, "Unknown operation"):
            self.read(place="hub", operation=key)

    def test_status_warns_about_pending_and_uncertain_writes_in_this_inventory_only(self):
        def check(expected):
            for compact in (True, False):
                row = self.ws.status("main", compact=compact)["main"]
                self.assertEqual(row.get("instance_unsettled", False), expected)

        check(False)
        key = self.submit()
        check(True)
        self.finish(key, {"path": "Workspace.Demo"})
        check(False)
        self.finish(self.submit())
        with self.ws.connect() as db:
            bridge_instances.expire(db, "main", time.time() + 61)
        check(True)
        self.snapshot(capabilities=["instances"])
        check(False)

    def test_a_delivered_write_without_an_answer_stays_unknown(self):
        key = self.submit()
        self.finish(key)
        with patch.object(bridge_instances.time, "time", return_value=time.time() + 61):
            record = self.read(operation=key)
        self.assertEqual((record["state"], record["outcome"]), ("uncertain", "unknown"))
        self.assertIs(record["retry_safe"], False)
        self.assertNotIn("instance_request", self.post("/heartbeat", instances=True))

    def test_pages_exclude_reads_and_other_places_even_if_more_writes_arrive(self):
        oldest = self.submit()
        self.finish(oldest, {"path": "Workspace.Demo"})
        self.finish(self.submit(writing=False), {"path": "Workspace"})
        first = self.submit()
        self.finish(first, {"path": "Workspace.Other"})
        page = self.read(instances=True, limit=1)
        self.assertEqual(page, self.command("history", "--place", "main", "--instances", "--limit", "1"))
        self.assertEqual(page["next_before"], first)
        self.submit()
        later = self.read(instances=True, limit=1, before=first)
        self.assertEqual([r["id"] for r in later["requests"]], [oldest])
        self.assertNotIn("next_before", later)
        with self.assertRaisesRegex(ValueError, "cursor"):
            self.read(instances=True, place="hub", before=first)
        for extra in ({"limit": 101}, {"limit": 0}, {"limit": True}, {"before": "?"}, {"path": self.path}):
            with self.assertRaises((ValueError, mcp.ToolError)):
                self.read(instances=True, **extra)

    def test_studio_cannot_overtake_a_plugin_request(self):
        key = self.submit()
        for state in ("queued", "delivered", "uncertain"):
            with self.subTest(state=state):
                with self.assertRaisesRegex(mcp.ToolError, "pending or uncertain"):
                    with bridge_instances.studio_edit(self.game, "main", mcp.ToolError):
                        self.fail("An edit could cross to Studio MCP")
                with bridge_instances.studio_edit(self.game, "hub", mcp.ToolError):
                    pass
                if state == "queued":
                    self.finish(key)
                elif state == "delivered":
                    with self.ws.connect() as db:
                        bridge_instances.expire(db, "main", time.time() + 60)
        self.snapshot(capabilities=["instances"])
        with bridge_instances.studio_edit(self.game, "main", mcp.ToolError):
            self.assertEqual(self.read(operation=key)["outcome"], "unknown")

    def test_expired_snapshot_cannot_claim_an_undelivered_write_without_a_refusal(self):
        key = self.submit()
        with patch.object(bridge_instances.time, "time", return_value=time.time() + 61):
            self.assertEqual(self.read(operation=key)["outcome"], "unknown")
        with self.ws.connect() as db:
            bridge_instances.expire(db, "main", time.time() + 61)
        self.assertEqual(self.read(operation=key)["outcome"], "not_sent")

    def test_studio_cli_uses_the_same_gate_and_reports_only_a_return(self):
        from test_mcp_route import FakeStudio
        from studioworkflow import mcp_route
        window = FakeStudio(1)

        def studio(game):
            game._studio = window
            return window

        def answer(request):
            with self.assertRaisesRegex(mcp.ToolError, "busy"):
                with bridge_instances.studio_edit(self.game, "main", mcp.ToolError):
                    self.fail("Two Edit requests at once")
            key = dict(id="d" * 32, place="main", session=self.session, epoch=2,
                       inventory_id=self.view.identity[-1])
            payload = dict(place_id="1", op="delete", writes=True, path="Workspace.Demo", confirm=True)
            result = bridge_instances.client(self.ws, "/instance/request",
                                             dict(key, payload=payload, timeout_seconds=20))
            self.assertEqual(result["state"], "refused")
            self.assertIn("Studio MCP", result["error"])
            return "42"

        window.answer = answer
        with patch.object(mcp.Game, "studio", studio), patch.object(mcp_route, "studio_running", return_value=True):
            result = self.command("live-luau", "--backend", "studio", "--place", "main", "--code", "return 42", "--confirm")
        self.assertEqual(len(window.sent), 1)
        self.assertEqual(result["source"], "studio")
        self.assertEqual(result["delivery"], {"status": "returned", "retry_safe": False})
        self.assertFalse(result["server_confirmed"])

    def test_a_save_or_close_cannot_overtake_a_handed_out_write(self):
        from studioworkflow import studio_lifecycle
        key = self.submit()
        self.finish(key)
        for action in ("save", "save_place", "close", "close_place"):
            with self.subTest(action=action), studio_lifecycle.operation(self.game, "main", action):
                with self.assertRaisesRegex(ValueError, "pending or uncertain"):
                    edit_owner.studio_route(self.game, "main", closing=action.startswith("close"))
        self.post("/instance/result", id=key, reply={"ok": True, "result": {"path": "Workspace.Demo"}})
        with studio_lifecycle.operation(self.game, "main", "save"):
            self.assertEqual(edit_owner.studio_route(self.game, "main"), self.view)
            with self.assertRaisesRegex(mcp.ToolError, "saving or closing"):
                with bridge_instances.studio_edit(self.game, "main", mcp.ToolError):
                    self.fail("Edit started during save")
