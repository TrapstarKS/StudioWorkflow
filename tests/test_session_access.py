"""StudioMCP discovery, concurrent session changes and observer recovery in disposable workspaces."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_sw161_close_resume as resume
from studioworkflow import bridge, bridge_recovery, edit_owner, mcp, studio, studio_lifecycle


class Access(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = dict(version=1, installation_id="0123456789abcdef", port=30900, places={"main": {"place_id": 7}})
        (root / "studio-workflow.json").write_text(json.dumps(config))
        self.game = mcp.Game(root)
        self.addCleanup(self.game.close)
        self.game.state.mkdir()
        self.row = {"id": "one", "placeId": 7, "name": "Example", "pid": 42, "responsive": True}
        self.state = {"mode": "Edit", "availableDataModels": ["Edit"]}
        self.calls = []
        self.tools = [{"name": "list_roblox_studios"}] + [
            {"name": name, "inputSchema": {"properties": {"studio_id": {"type": "string"}}}}
            for name in ("get_studio_state", "script_read", "save_place", "multi_edit", "execute_luau")]
        for tool in self.tools[-2:]:
            tool["inputSchema"]["properties"]["datamodel_type"] = {"type": "string"}
        self.proxy = SimpleNamespace(request=Mock(return_value={"tools": self.tools}), call_tool=self.probe,
                                     close=Mock(), timeout=120)
        self.game._studio = self.proxy
        self.enterContext(patch.object(mcp, "CALLS", mcp.Calls()))
        for obj, name in ((mcp, "spawn"), (mcp, "observer_binary_stale"), (self.game, "ensure_bridge"),
                          (self.game, "cli"), (self.game, "key"), (studio, "_launch_place")):
            self.enterContext(patch.object(obj, name, side_effect=AssertionError(name)))

    def probe(self, name, args):
        self.calls.append(name)
        if name == "list_roblox_studios":
            self.assertEqual(args, {})
            return {"studios": [self.row.copy()]}
        self.assertEqual((name, args), ("get_studio_state", {"studio_id": "one"}))
        return self.state

    def test_existing_window_has_access_without_claiming_file_sync_or_an_observer(self):
        for playing in (False, True):
            self.calls.clear()
            if playing:
                self.state = {"mode": "Play", "availableDataModels": ["Server", "Client", "Edit"]}
            result = mcp.tool_connect(self.game, {})
            self.assertEqual(self.calls, ["list_roblox_studios", "get_studio_state", "list_roblox_studios"])
            self.assertEqual((result["connected"], result["connection"]), (True, "studio-mcp"))
            self.assertEqual(result["edit_state"], "play" if playing else "idle")
            self.assertFalse(result["instance_api"])
            self.assertNotIn("edit_session", result)
            self.assertEqual(result["studio"]["studio_id"], "one")
            self.assertEqual(result["studio"]["playing"], playing)
            self.assertEqual(result["studio"]["targets"], sorted(self.state["availableDataModels"]))
            self.assertIsNone(result["routes"]["authority"])
            self.assertIsNone(result["routes"]["operations"]["sync"]["backend"])
            if playing:
                self.assertIsNone(result["routes"]["operations"]["write"]["backend"])
            else:
                self.assertEqual(result["routes"]["operations"]["write"]["backend"], "studio")
            self.assertFalse(hasattr(self.proxy, "deadline"))
            self.assertEqual(mcp.lease_files(self.game, "main"), [])
            opened = mcp.tool_studio(self.game, {"action": "open"})["studio"]
            self.assertEqual((opened["state"], opened["studio_id"]), ("already_open", "one"))
            self.proxy.close.assert_not_called()

    def test_play_and_refresh_during_another_connect_are_not_observer_leases(self):
        with closing(bridge.Workspace(self.game.root)) as ws:
            ws.receive("/snapshot/start", dict(session="plugin", epoch=1, protocol_version=3, mode="Edit", place_id=7,
                                                count=0, snapshot_id="new", request_id="1"))
            record = {"operation": "connect", "active": True, "op_id": "1" * 32}
            with (patch.object(mcp, "studio_operation", side_effect=studio_lifecycle.Busy(record)),
                  patch.object(studio_lifecycle, "status", return_value=record)):
                for mode, state in (("Edit", "refreshing"), ("Play", "play")):
                    with ws.connect() as db:
                        db.execute("UPDATE sessions SET mode=?", (mode,))
                    result = mcp.tool_connect(self.game, {"timeout": 0})
                    self.assertEqual((result["connected"], result["edit_state"]), (True, state))
                    self.assertEqual(mcp.lease_files(self.game, "main"), [])
                    self.assertEqual(self.calls, [])

    def test_connect_keeps_the_outbound_pause_of_a_ready_plugin(self):
        with closing(bridge.Workspace(self.game.root)) as ws, patch.object(self.game, "bridge_alive", return_value=True):
            inventory = dict(session="plugin", epoch=1, protocol_version=3, mode="Edit", place_id=7, snapshot_id="one")
            ws.receive("/snapshot/start", dict(inventory, count=0, request_id="start"))
            ws.receive("/snapshot/finish", dict(inventory, request_id="finish"))
            ws.set_outbound_paused(True, "review")
            result = mcp.tool_connect(self.game, {})
            self.assertEqual(result["connection"], "studio-plugin")
            self.assertEqual(result["routes"]["operations"]["sync"]["code"], "outbound_paused")
            self.assertEqual(result["edit_refusal"]["code"], "outbound_paused")
            self.assertTrue(ws.status("main")["main"]["outbound_paused"])

    def test_missing_or_changed_identity_does_not_start_an_observer_or_launch(self):
        for tool in (mcp.tool_connect, mcp.tool_studio):
            for after, state in (([], self.state), ([dict(self.row, placeId=8)], self.state),
                                 ([dict(self.row, pid=43)], self.state), ([dict(self.row, responsive=False)], self.state),
                                 ([self.row, dict(self.row, id="two")], self.state),
                                 ([self.row], dict(self.state, availableDataModels=["Edit", "Edit"])),
                                 ([self.row], {"mode": "Play", "availableDataModels": ["Client", "Client"]}),
                                 ([self.row], {"mode": "Edit"}), ([self.row], dict(self.state, placeId=8)),
                                 ([self.row], dict(self.state, isPlaying=True)), ([self.row], TimeoutError("private"))):
                with self.subTest(tool=tool.__name__, after=after, state=state):
                    self.proxy.call_tool = Mock(side_effect=[{"studios": [self.row]}, state, {"studios": after}])
                    with self.assertRaisesRegex(mcp.ToolError, "studio_unverified") as caught:
                        tool(self.game, {})
                    self.assertNotIn("private", str(caught.exception))
                    self.assertFalse(hasattr(self.proxy, "deadline"))
                    self.assertEqual(mcp.lease_files(self.game, "main"), [])

    def test_discovery_restores_a_shorter_deadline_and_never_renegotiates_access(self):
        self.proxy.deadline = mcp.time.monotonic() + 2
        previous = self.proxy.deadline
        self.tools[1]["annotations"] = {"destructiveHint": True}
        with self.assertRaisesRegex(mcp.ToolError, "studio_unverified"):
            mcp.tool_connect(self.game, {})
        self.assertEqual(self.proxy.deadline, previous)
        self.assertEqual(self.calls, [])

    def test_cli_checks_an_existing_window_before_launch_with_a_bounded_proxy(self):
        with (closing(bridge.Workspace(self.game.root)) as ws, patch.object(mcp.mcp_route, "studio_running", return_value=True),
              patch.object(studio, "studio_mcp_command", return_value=["proxy"]),
              patch.object(studio, "StudioMCP") as launcher):
            launcher.return_value.__enter__.return_value = self.proxy
            _, result = studio._opening_session(ws, "main", before_launch=True)
            launcher.assert_called_once_with(["proxy"], timeout=5)
            self.assertEqual((result["state"], result["studio_id"]), ("already_open", "one"))
            self.proxy.close.assert_called_once_with()

    def test_an_unconfirmed_receipt_still_blocks_writes_through_the_open_window(self):
        with studio_lifecycle.operation(self.game, "main", "save") as save:
            save.update("saving")
        result = mcp.tool_connect(self.game, {})
        self.assertTrue(result["connected"])
        for operation in ("write", "save", "sync", "live_luau"):
            self.assertEqual(result["routes"]["operations"][operation]["code"], "receipt_unconfirmed")
        self.assertTrue(studio_lifecycle.status(self.game, "main")["unconfirmed_receipt"])
        with self.assertRaisesRegex(mcp.ToolError, "receipt_unconfirmed"):
            mcp.tool_studio(self.game, {"action": "open"})

    def test_connect_reuses_its_own_lease_and_disconnect_cannot_race_it(self):
        self.assertEqual(mcp.hold_lease(self.game, "main"), 1)
        lease, = mcp.lease_files(self.game, "main")
        with patch.object(bridge, "atomic_write", side_effect=AssertionError("changed lease")):
            self.assertEqual(mcp.hold_lease(self.game, "main"), 1)
        entered, leave = threading.Event(), threading.Event()

        def connecting():
            with studio_lifecycle.operation(self.game, "main", "connect"):
                entered.set()
                leave.wait(10)

        other = threading.Thread(target=connecting)
        other.start()
        try:
            self.assertTrue(entered.wait(5))
            for force in (False, True):
                with self.assertRaises(studio_lifecycle.Busy):
                    mcp.tool_disconnect(self.game, {"force": force})
                self.assertTrue(lease.exists())
                self.assertFalse((self.game.state / "tc-main.stop").exists())
        finally:
            leave.set()
            other.join(5)

    def test_a_lost_receipt_or_changed_generation_keeps_the_observer_running(self):
        status = {"state": "live", "pid": 7, "session": "tc-a", "epoch": 2, "lifetime_lock": True}
        mcp.hold_lease(self.game, "main")
        for force in (False, True):
            with patch.object(self.game, "observer_status", side_effect=[status, dict(status, epoch=3)]):
                with self.assertRaisesRegex(mcp.ToolError, "observer_changed"):
                    mcp.tool_disconnect(self.game, {"force": force})
        with studio_lifecycle.operation(self.game, "main", "save") as save:
            save.update("saving", via="team-create")
        with patch.object(self.game, "observer_status", return_value=status):
            with self.assertRaisesRegex(mcp.ToolError, "receipt_unconfirmed"):
                mcp.tool_disconnect(self.game, {"force": True})
        self.assertTrue(mcp.lease_files(self.game, "main"))
        self.assertFalse((self.game.state / "tc-main.stop").exists())

    def test_unchanged_plugin_identity_cannot_hide_a_new_observer_lock(self):
        first = edit_owner.View("recovering", edit_owner.PLUGIN, ("same", 1), why="studio_exit_unproven")
        later = edit_owner.View("recovering", edit_owner.PLUGIN, ("same", 1), why="observer_lock_held")
        self.assertEqual(first, later)
        with (patch.object(mcp, "studio_access", return_value=None),
              patch.object(self.game, "ensure_bridge", return_value=False),
              patch.object(edit_owner, "read", side_effect=[first, later, later]),
              patch.object(mcp, "observer_binary", side_effect=AssertionError("launch")),
              self.assertRaisesRegex(mcp.ToolError, "observer_lock_held")):
            mcp.tool_connect(self.game, {"rebuild": False})


class Recovery(resume.ResumeCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(bridge_recovery, "_titles", return_value={}))
        self.enterContext(patch.object(bridge_recovery, "_launch_places", return_value=set()))
        self.previous()
        self.terminal()
        self.plugin()
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET client_pid=17,client_started=? WHERE place='main'", (self.now - 2,))
        self.tick(0)

    def test_play_and_incomplete_edit_never_auto_join_even_after_a_process_exit(self):
        self.post("/heartbeat", mode="Play", epoch=3)
        self.exit()
        self.tick(5)
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "waiting_for_edit")
        self.post("/heartbeat", mode="Edit", epoch=4)
        self.tick(10)
        self.post("/disconnect", unloaded=True, epoch=4)
        self.tick(15)
        self.spawn.assert_not_called()

    def test_change_of_epoch_during_process_checks_does_not_retire_the_new_session(self):
        self.exit()

        def inspect(*args):
            self.post("/heartbeat", mode="Play", epoch=3)

        with patch.object(self.recovery, "_other_studios", side_effect=inspect):
            self.tick(4)
        self.spawn.assert_not_called()
        row = bridge_recovery._session(self.ws, "main")
        self.assertEqual(row["mode"], "Play")
        self.assertNotEqual(row["heartbeat"], 0)

    def test_lost_process_identity_at_last_check_cannot_release_the_session(self):
        self.exit()
        with patch.object(self.recovery, "_other_studios", side_effect=lambda *_: self.images.update({17: (None, None)})):
            self.tick(4)
        self.spawn.assert_not_called()
        self.assertEqual(self.ws.reconnect_status["main"]["reason"], "unreadable_studio")
        self.assertNotEqual(bridge_recovery._session(self.ws, "main")["heartbeat"], 0)
