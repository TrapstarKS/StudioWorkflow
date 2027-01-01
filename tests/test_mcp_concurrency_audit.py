"""The same Studio MCP process serves several places and independent client calls."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading
from unittest.mock import patch

from studioworkflow import mcp, mcp_jobs, mcp_route
from test_mcp_plugin import EDIT, PluginCase
from test_mcp_route import RouteCase
from test_new_scripts import NewScriptCase


class SharedStudio(RouteCase):
    def test_cancelling_a_join_after_window_discovery_leaves_the_next_call_alone(self):
        self.game.config["places"]["other"] = {"place_id": 8}
        self.assertTrue(mcp.CALLS.begin(1))
        self.addCleanup(mcp.CALLS.end)
        self.assertIsNone(mcp.studio_access(self.game, "other"))

        def during_edit(request):
            mcp.CALLS.cancel(1)
            if self.game.window.closed:
                raise OSError("proxy closed while editing")
            return {"ok": True, "result": {"path": request["path"]}}

        self.game.window.answer = during_edit

        def edit():
            self.assertTrue(mcp.CALLS.begin(2))
            try:
                return self.call("set_properties", place="main", path="Workspace.Part",
                                 properties={"Anchored": True}, backend="studio")
            finally:
                self.assertTrue(mcp.CALLS.end())

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(edit).result(10)
        self.assertTrue(mcp.CALLS.gave_up())
        self.assertEqual(result["delivery"]["status"], "applied_in_studio")
        self.assertFalse(self.game.window.closed)

    def test_another_place_cannot_close_an_inflight_edit_proxy(self):
        self.game.config["places"]["other"] = {"place_id": 8}
        entered, release = threading.Event(), threading.Event()

        def hold(request):
            entered.set()
            self.assertTrue(release.wait(10))
            return {"ok": True, "result": {"path": request["path"]}}

        self.game.window.answer = hold
        self.assertTrue(mcp.CALLS.begin(1))
        self.addCleanup(mcp.CALLS.end)
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(self.call, "set_properties", place="main", backend="studio", **EDIT)
            try:
                self.assertTrue(entered.wait(10))
                with (patch.object(mcp_route, "STUDIO_TURN_SECONDS", 0),
                      patch.object(mcp_jobs, "start") as start, patch.object(mcp_jobs, "answer") as answer,
                      patch.object(mcp, "run_cli") as cli):
                    for background in (True, False):
                        with self.assertRaisesRegex(mcp.ToolError, "Another call"):
                            mcp.tool_studio(self.game, {"action": "open", "place": "other", "background": background})
                    with self.assertRaisesRegex(mcp.ToolError, "Another call"):
                        self.game.cli("studio-close", "--place", "other")
                    start.assert_not_called()
                    answer.assert_not_called()
                    cli.assert_not_called()
                    self.assertFalse(self.game.window.closed)
            finally:
                release.set()
            self.assertTrue(job.result(10)["ok"])


class ObserverDispatch(NewScriptCase):
    def test_invalid_clone_selectors_cannot_default_to_the_only_place_or_editor(self):
        catalog = mcp.Catalog(self.root / "catalog")
        self.addCleanup(catalog.close)
        catalog.projects.add("project", self.root)
        clone = {"path": "Workspace.Door", "confirm": True}
        with patch.object(mcp_route, "write", return_value={"ok": True}) as write:
            for target, bad in ((catalog, {"place": "project/"}), (self.game, {"place": ""}),
                                (self.game, {"place": False}), (self.game, {"place": None}),
                                (self.game, {"expect": None})):
                with self.subTest(bad=bad):
                    fields = {**clone, **bad}
                    reply = mcp.handle(target, {"method": "tools/call",
                                                "params": {"name": "clone_instance", "arguments": fields}})
                    self.assertTrue(reply.get("isError"), reply)
                    with self.assertRaises(mcp.ToolError):
                        mcp.run_cli(target.root, "call", "instances", json.dumps(dict(fields, action="clone")))
                    write.assert_not_called()
            self.assertTrue(mcp.run_cli(catalog.root, "call", "clone_instance", json.dumps(clone))["ok"])
            self.assertTrue(mcp.run_cli(self.root, "live-luau", "--code", "return 1", "--confirm")["ok"])
            self.assertEqual([call.args[2:4] for call in write.call_args_list], [("main", "clone"), ("main", "run")])

    def test_cancel_during_the_last_process_check_prevents_the_write(self):
        self.assertTrue(mcp.CALLS.begin(1))
        self.addCleanup(mcp.CALLS.end)
        status = self.game.observer_status

        def check(place, *, write_target=None):
            if write_target:
                mcp.CALLS.cancel(1)
            return status(place, write_target=write_target)

        with patch.object(self.game, "observer_status", side_effect=check):
            with self.assertRaisesRegex(mcp.ToolError, "cancelled"):
                self.game.live("main", "create", parent=["ReplicatedStorage"], name="A", **{"class": "Folder"})
        self.assertEqual(self.place.requests, [])


class PluginJob(PluginCase):
    def test_lost_answer_keeps_the_receipt_id_after_handover(self):
        release = threading.Event()

        def lose_reply(_):
            self.assertTrue(release.wait(10))
            return None

        self.reply = lose_reply
        self.assertTrue(mcp.CALLS.begin(1))
        self.addCleanup(mcp.CALLS.end)
        with patch.object(mcp_jobs, "_JOBS", {}), patch.object(mcp, "CALL_SECONDS", 0):
            try:
                job = self.call("set_properties", backend="plugin", **EDIT)
            finally:
                release.set()
            self.assertEqual(job["state"], "running")
            result = self.call("studio", action="wait", job_id=job["job_id"], wait=10)["result"]
            self.assertEqual(result["code"], "delivery_unknown")
            self.assertEqual(result["instance_request_id"], self.posts[0]["id"])
