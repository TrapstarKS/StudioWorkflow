"""Studio selection and window absence cannot settle a lost Team Create receipt."""

import json
import time
from unittest.mock import Mock, patch

import test_mcp_studio_session as sessions
import test_observer_save as observer
from studioworkflow import edit_owner, mcp, observer_save, studio, studio_lifecycle


class PendingClose(observer.ObserverCase):
    handoff_to_plugin = observer.SaveTests.handoff_to_plugin

    def setUp(self):
        self.enterContext(patch.object(studio_lifecycle, "_owner_started", return_value=None))
        super().setUp()
        self.clock = self.enterContext(patch.object(time, "time", return_value=time.time()))
        places = {"other": {"place_id": 2}, **self.ws.config["places"]}
        self.ws.config["places"] = self.game.config["places"] = places
        (self.root / "studio-workflow.json").write_text(json.dumps(self.ws.config), encoding="utf-8")
        self.enterContext(patch.object(studio, "studio_mcp_command", side_effect=AssertionError))
        self.enterContext(patch.object(studio, "place_window_title", return_value="Example - Roblox Studio"))
        self.windows = self.enterContext(patch.object(studio, "_studio_windows", return_value={}))
        self.terminate = self.enterContext(patch.object(studio, "terminate"))
        self.native = mcp.Game(self.root)
        self.addCleanup(self.native.close)
        self.proxy = self.native._studio = Mock(process=None, failure=None, closed=False)
        self.proxy.call_tool.side_effect = self.read_studio
        self.proxy.request.side_effect = self.request
        self.sent = Mock(return_value={"structuredContent": {"status": "Saved", "version": 18}})

    def read_studio(self, name, arguments):
        if name == "list_roblox_studios":
            return {"studios": [{"id": "second", "name": "Other", "placeId": 2},
                                {"id": "first", "name": "Example", "placeId": 1}]}
        self.assertEqual(name, "get_studio_state")
        return dict(sessions.EDIT)

    def request(self, method, params):
        if method == "tools/list":
            return {"tools": [sessions.tool(name) for name in
                              ("list_roblox_studios", "get_studio_state", "save_place", "close_place")]}
        self.assertEqual(method, "tools/call")
        return self.sent(params["name"], params["arguments"])

    def direct(self, tool, studio_id):
        return mcp.call_tool(self.native, "studio_call", {
            "tool": tool, "arguments": {"studio_id": studio_id}, "confirm": True})

    def assert_pending(self, via):
        status = studio_lifecycle.status(self.ws, "main")
        self.assertIs(status["unconfirmed_receipt"], True)
        self.assertEqual(status.get("receipt_via"), via)
        self.assertFalse(status["active"] or status["pending"])
        self.terminate.assert_not_called()

    def lose_tc_reply(self):
        self.transport.getresponse.side_effect = TimeoutError
        result = self.save()
        self.assertEqual((result["via"], result["state"]), ("team-create", "unconfirmed"))
        self.transport.getresponse.assert_called_once()
        self.envelope()
        self.handoff_to_plugin()
        self.assertIs(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"], True)

    def test_native_mutations_respect_the_receipt_for_the_selected_studio_id(self):
        self.lose_tc_reply()
        for tool in ("close_place", "save_place"):
            with self.subTest(tool=tool):
                self.proxy.call_tool.reset_mock()
                with self.assertRaises(mcp.ToolError):
                    self.direct(tool, "first")
                self.proxy.call_tool.assert_any_call("list_roblox_studios", {})
                self.sent.assert_not_called()
                self.transport.request.assert_called_once()
                self.assert_pending("team-create")

        self.assertEqual(self.direct("save_place", "second")["status"], "Saved")
        self.sent.assert_called_once_with("save_place", {"studio_id": "second"})
        self.transport.request.assert_called_once()
        self.assert_pending("team-create")

    def close_without_window(self):
        # The bridge still trusts this inventory when Studio's shorter presence window expires.
        self.clock.return_value += studio.PLUGIN_FRESH_SECONDS + 1
        self.assertTrue(edit_owner.studio_route(self.ws, "main").ready)
        return studio.close_place(self.ws, "main", wait=0)

    def test_managed_close_cannot_clear_a_lost_tc_receipt_as_not_open(self):
        self.lose_tc_reply()
        result = self.close_without_window()
        self.assertFalse(mcp.studio_closed(result, "main"))
        self.assertEqual(result["state"], "not_saved")
        self.assertIs(result["safe_to_close"], False)
        self.assertFalse(result["retryable"] or result.get("receipt_confirmed"))
        self.windows.assert_not_called()
        self.sent.assert_not_called()
        self.transport.request.assert_called_once()
        self.assert_pending("team-create")

    def test_verified_absence_can_still_reconcile_a_lost_studio_receipt(self):
        self.handoff_to_plugin()
        self.sent.side_effect = TimeoutError
        with self.assertRaises(mcp.ToolError):
            self.direct("save_place", "first")
        self.assert_pending("studio-mcp")
        self.assertEqual(self.close_without_window()["state"], "not_open")
        self.windows.assert_called_once()
        self.assertFalse(studio_lifecycle.status(self.ws, "main").get("unconfirmed_receipt"))
        self.sent.assert_called_once_with("save_place", {"studio_id": "first"})
        self.transport.request.assert_not_called()
        self.terminate.assert_not_called()

    def lose_studio_reply(self):
        self.handoff_to_plugin()
        self.sent.side_effect = TimeoutError
        with self.assertRaisesRegex(mcp.ToolError, "resolve_save"):
            self.direct("save_place", "first")
        self.assert_pending("studio-mcp")
        with self.ws.connect() as db:
            self.scripts = observer_save._scripts(db, "main")
        self.assertTrue(self.scripts)
        self.native._studio = self.proxy  # a lost answer closes the connection
        asked = studio_lifecycle.status(self.ws, "main")["save_requested_at"]
        self.versions = {17: (asked - 600, self.scripts)}
        self.enterContext(patch.object(observer_save, "_LANDED_SECONDS", 0))
        self.enterContext(patch.object(observer_save, "_saved_versions", side_effect=lambda *_: [
            observer_save._Version(number, at, at) for number, (at, _) in sorted(self.versions.items(), reverse=True)]))
        self.enterContext(patch.object(observer_save, "_scripts_of", side_effect=lambda ws, place, n: self.versions[n][1]))
        return asked

    def resolve(self):
        return mcp.call_tool(self.native, "studio", {"action": "resolve_save", "place": "main"})

    def test_a_studio_save_whose_answer_was_lost_after_it_is_found_by_its_content(self):
        asked = self.lose_studio_reply()
        with self.assertRaisesRegex(mcp.ToolError, "nothing was sent"):
            self.direct("save_place", "first")
        self.versions[18] = (asked + 3, self.scripts)
        result = self.resolve()
        self.assertEqual((result["state"], result["version"], result["receipt_confirmed"]), ("saved", 18, False))
        self.assertEqual(self.resolve()["state"], "nothing_to_resolve")
        self.sent.assert_called_once_with("save_place", {"studio_id": "first"})
        self.transport.request.assert_not_called()

    def test_a_studio_save_that_never_landed_allows_one_more(self):
        self.lose_studio_reply()
        result = self.resolve()
        self.assertEqual((result["state"], result["reason"]), ("not_saved", "no_version_since_the_request"))
        self.assertIn("dialog in Studio", result["next"])
        self.sent.assert_called_once()
        self.sent.side_effect = None
        self.assertEqual(self.direct("save_place", "first")["status"], "Saved")

    def test_a_newer_version_with_other_scripts_does_not_settle_a_studio_save(self):
        asked = self.lose_studio_reply()
        self.versions[18] = (asked + 3, {path: "0" * 64 for path in self.scripts})
        result = self.resolve()
        self.assertEqual((result["code"], result["newest_version"]), ("saved_scripts_differ", 18))
        self.assert_pending("studio-mcp")
        for tool in ("save_place", "close_place"):
            with self.assertRaisesRegex(mcp.ToolError, "resolve_save"):
                self.direct(tool, "first")
        self.sent.assert_called_once()
