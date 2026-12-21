"""Coexistence in one MCP process with a synthetic bridge and no Studio or game."""

import itertools
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from studioworkflow import bridge, edit_owner, mcp, observer_save, studio, studio_lifecycle


class OwnerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = dict(version=1, installation_id="0123456789abcdef", port=30900,
                      places={"main": {"place_id": 1}, "other": {"place_id": 2}})
        (root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        with patch.object(bridge.secrets, "token_urlsafe", return_value="fixture"):
            self.ws = bridge.Workspace(root)
        self.addCleanup(self.ws.close)
        self.game = mcp.Game(root)
        self.addCleanup(self.game.close)
        self.requests = itertools.count()
        self.enterContext(patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(patch.object(mcp, "LIVE_EDITS", {}))
        self.enterContext(patch.object(mcp, "process_matches", return_value=True))
        self.enterContext(patch.object(mcp, "observer_build_age", return_value=None))
        self.enterContext(patch.object(mcp, "observer_binary_stale", side_effect=AssertionError))
        self.enterContext(patch.object(mcp, "hold_lease", return_value=2))
        self.enterContext(patch.object(self.game, "bridge_alive", return_value=True))
        self.ensure = self.enterContext(patch.object(self.game, "ensure_bridge", return_value=False))
        self.record = self.ws.state / "tc-main.json"
        self.held = False
        self.enterContext(patch.object(observer_save, "_held",
                                       side_effect=lambda path: self.held and path.name == "tc-main.observer.lock"))
        for obj, name in ((mcp, "spawn"), (mcp, "tool_disconnect"), (studio, "_launch_place"),
                          (studio, "place_window_title"), (studio, "terminate"), (self.game, "studio")):
            self.enterContext(patch.object(obj, name, side_effect=AssertionError(name)))

    def snapshot(self, session="plugin-a", place=1, epoch=1, *, finish=True):
        payload = dict(place_id=place, session=session, epoch=epoch, mode="Edit", protocol_version=3,
                       snapshot_id=session + "-snap1")
        self.ws.receive("/snapshot/start", dict(payload, count=0, request_id=str(next(self.requests))))
        if finish:
            self.ws.receive("/snapshot/finish", dict(payload, request_id=str(next(self.requests))))
            self.ws.receive("/heartbeat", dict(payload, request_id=str(next(self.requests))))

    def team(self, *, mode="edit"):
        self.held = True
        self.snapshot("tc2a1234-s1")
        status = dict(alias="main", place_id=1, state="live", mode=mode, pid=42, lifetime_lock=True,
                      session="tc2a1234-s1", epoch=1, started=1.0, updated=time.time(), api_port=30901)
        self.record.write_text(json.dumps(status), encoding="utf-8")
        return status

    def update(self, **fields):
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET " + ",".join(key + "=?" for key in fields) +
                       " WHERE place='main'", tuple(fields.values()))

    def connect(self, place="main", **kwargs):
        return mcp.call_tool(self.game, "connect", dict(place=place, **kwargs))

    def opened(self):
        return mcp.tool_studio(self.game, {"action": "open", "place": "main"})

    def test_inventory_replacement_changes_only_private_edit_identity(self):
        self.snapshot()
        self.update(inventory_id="a" * 32)
        before = edit_owner.read(self.game, "main")
        self.assertTrue(before.ready)
        self.assertEqual(before, edit_owner.read(self.game, "main"))

        self.update(inventory_id="b" * 32)
        after = edit_owner.read(self.game, "main")
        self.assertTrue(after.ready)
        self.assertNotEqual(before.identity, after.identity)
        self.assertNotEqual(before, after)
        self.assertEqual(before.public(), after.public())
        public = json.dumps([after.public(), self.ws.status("main")])
        self.assertNotIn("inventory_id", public)
        self.assertNotIn("b" * 32, public)

    def test_open_studio_before_connect_plugin_sync_has_no_observer_api(self):
        self.snapshot()
        for result in (self.connect(), self.opened()["studio"], studio.open_place(self.ws, "main"),
                       self.game.cli("status", "--place", "main")["main"],
                       self.game.cli("wait-ready", "--place", "main", "--timeout", "0")):
            self.assertEqual((result["connection"], result["edit_state"]), ("studio-plugin", "ready"))
            self.assertFalse(result["instance_api"])
        with self.assertRaises(mcp.NotLive):
            self.game.live("main", "tree")
        with self.assertRaises(mcp.ToolError):
            self.connect(take_over=True)

    def test_other_place_open_does_not_replace_the_observer(self):
        self.team()
        self.snapshot("plugin-other", 2)
        self.assertEqual(self.connect("other")["connection"], "studio-plugin")
        for _ in range(2):
            result = self.connect()
            self.assertEqual(result["connection"], "team-create-observer")
            self.assertTrue(result["instance_api"])
            self.assertEqual(result["users"], 2)
        with self.assertRaises(mcp.ToolError):
            self.opened()
        self.assertEqual(studio.open_place(self.ws, "main")["state"], "failed")
        self.assertNotEqual(studio.close_place(self.ws, "main")["state"], "closed")
        self.assertFalse((self.ws.state / "tc-main.stop").exists())

    def test_stale_heartbeat_unload_or_play_cannot_start_a_connection(self):
        self.snapshot()
        for state in (dict(mode="Play"), dict(mode="Edit", complete=0),
                      dict(complete=1, heartbeat=time.time() - 3600),
                      dict(heartbeat=0, unloaded=1)):
            self.update(**state)
            with self.subTest(state=state), self.assertRaises(mcp.ToolError):
                self.connect()
            with self.assertRaises(mcp.ToolError):
                self.opened()
        self.assertFalse(self.record.exists())

    def test_manual_close_then_recovered_observer_then_reopened_plugin(self):
        self.snapshot()
        self.assertTrue(self.connect()["connected"])
        self.update(heartbeat=0, unloaded=1)
        with self.assertRaises(mcp.ToolError):
            self.connect()
        status = self.team()
        self.assertTrue(self.connect()["instance_api"])
        self.update(heartbeat=0)
        self.snapshot("plugin-b", epoch=2, finish=False)
        with self.assertRaises(mcp.ToolError):
            self.connect()
        self.record.write_text(json.dumps(dict(status, state="handed-over-to-studio")), encoding="utf-8")
        self.held = False
        with self.assertRaises(mcp.ToolError):
            self.connect()
        self.snapshot("plugin-b", epoch=2)
        self.assertEqual(self.connect()["connection"], "studio-plugin")

    def test_pending_launch_resolved_by_new_complete_plugin_inventory(self):
        with studio_lifecycle.operation(self.game, "main", "open") as request:
            request.update("launching")
            request.finish({"state": "opening"})
        self.snapshot(finish=False)
        with self.assertRaises(studio_lifecycle.Busy):
            self.connect()
        self.snapshot()
        with self.ws.connect() as db:
            started = studio_lifecycle.status(self.game, "main")["started_at"]
            db.execute("UPDATE sessions SET last_snapshot=? WHERE place='main'", (started - 1,))
        with self.assertRaises(studio_lifecycle.Busy):
            self.connect()
        self.update(last_snapshot=started + 0.5, heartbeat=started + 0.5)
        with patch.object(studio_lifecycle.time, "time", return_value=started + 1):
            self.assertEqual(self.connect()["connection"], "studio-plugin")

    def test_heartbeat_after_managed_close_needs_new_snapshot(self):
        self.snapshot()
        closed = time.time() - 2
        bridge.closed_marker(self.ws.state, "main").write_text(str(closed), encoding="utf-8")
        self.update(last_snapshot=closed - 1, heartbeat=closed + 1)
        with self.assertRaises(mcp.ToolError):
            self.connect()
        self.update(session="plugin-b", epoch=2, snapshot_id="new", last_snapshot=closed + 1)
        self.assertEqual(self.connect()["connection"], "studio-plugin")

    def test_plugin_activated_during_bridge_start_never_spawns_observer(self):
        self.ensure.side_effect = lambda: self.snapshot() or True
        with patch.object(mcp, "observer_binary", side_effect=AssertionError):
            result = self.connect(rebuild=False)
        self.assertTrue(result["connected"])
        self.assertEqual(result["connection"], "studio-plugin")

    def test_launch_hint_blocks_join_but_does_not_select_an_owner(self):
        with (patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              patch.object(studio, "studio_pids", return_value=[123]) as pids,
              self.assertRaises(mcp.ToolError)):
            self.connect(rebuild=False)
        pids.assert_called_once_with(1, None)
        self.assertEqual(edit_owner.read(self.game, "main").public()["connection"], "none")

    def test_switch_during_process_probe_reuses_verified_inventory(self):
        with (patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              patch.object(studio, "studio_pids", side_effect=lambda *_: self.snapshot() or [123])):
            result = self.connect(rebuild=False)
        self.assertEqual(result["connection"], "studio-plugin")
        self.assertIs(result["instance_api"], False)

    def test_reconnect_suppressed_if_new_plugin_session_already_owns_edit(self):
        self.snapshot()
        with (patch.object(self.game, "cli", return_value={"state": "closed", "place": "main"}),
              patch.object(mcp, "tool_connect", side_effect=AssertionError)):
            result = mcp.tool_studio(self.game, {"action": "close", "place": "main", "reconnect": True})
        self.assertFalse(result["reconnected"])

    def test_changed_session_or_epoch_blocks_instance_write_before_dispatch(self):
        self.team()
        with (patch.object(mcp, "loopback_opener", side_effect=AssertionError),
              patch.object(self.game, "key", return_value="fixture")):
            for change in (dict(epoch=2), dict(epoch=1, session="plugin-b")):
                self.update(**change)
                with self.assertRaises(mcp.ToolError):
                    self.game.live("main", "set")

    def test_read_only_observer_cannot_write(self):
        self.team(mode="read-only")
        self.assertTrue(edit_owner.read(self.game, "main").read_only)
        with patch.object(mcp, "loopback_opener", side_effect=AssertionError), self.assertRaises(mcp.ToolError):
            self.game.live("main", "set")

    def test_handoff_during_instance_write_never_dispatches_twice(self):
        self.team()
        with (patch.object(mcp, "loopback_opener") as transport,
              patch.object(self.game, "key", return_value="fixture")):
            send = transport.return_value.open
            send.return_value.__enter__.return_value.read.side_effect = lambda: self.update(epoch=2) or b'{}'
            with self.assertRaisesRegex(mcp.ToolError, "Delivery unknown"):
                self.game.live("main", "set")
            send.assert_called_once()

    def test_no_stale_confirmation_when_owner_changes_inside_sync_round(self):
        self.snapshot()

        def answer(command, *args):
            if command == "status":
                return {"main": {"state": "ready"}}
            if command == "changes":
                return {"changes": [], "inventory": {"state": "current"}}
            if command == "history":
                return {"events": [{"kind": "queued", "details": '{"operation":"first"}'}]}
            if command == "operation":
                self.update(epoch=2, complete=0)
                return {"state": "applied", "observed": True, "source_matches_requested": True}
            raise AssertionError(command)

        with patch.object(self.game, "cli", side_effect=answer):
            result = mcp.tool_wait_synced(self.game, {"place": "main", "paths": ["A.luau"], "timeout": 0})
        self.assertFalse(result["all_synced"])
        self.assertNotIn(result["files"][0]["state"], ("applied", "in_sync"))
