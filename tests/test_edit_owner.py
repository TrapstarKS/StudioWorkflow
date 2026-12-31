"""Coexistence in one MCP process with a synthetic bridge and no Studio or game."""

import itertools
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from studioworkflow import bridge, bridge_recovery, diagnostics, edit_owner, mcp, observer_save, studio, studio_lifecycle

# The fixture answers for these; a test about the exact process puts them back.
PROCESS_IDENTITY, PROCESS_MATCHES = mcp.process_identity, mcp.process_matches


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

    def left_in_doubt(self):
        self.held = False
        (self.ws.state / "tc-main.observer.lock").touch()
        now = time.time()
        record = dict(alias="main", place_id=1, pid=43, lifetime_lock=True, mode="edit",
                      state="exited", exit_reason="studio_unidentified", exit_code=5,
                      started=now, ended=now, session="tc2b1234-s0", epoch=0)
        self.record.write_text(json.dumps(record), encoding="utf-8")
        return self.enterContext(patch.object(bridge, "_observer_pid_absent", return_value=True))

    def test_new_connect_after_exit_five_rechecks_the_retired_generation(self):
        self.team()
        self.ws.receive("/disconnect", dict(place_id=1, session="tc2a1234-s1", epoch=1, mode="Edit",
                                            protocol_version=3, request_id=str(next(self.requests))))
        absent = self.left_in_doubt()
        self.assertEqual(edit_owner.read(self.game, "main").state, "recovering")
        with (patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              patch.object(studio, "studio_pids", return_value=[]) as studios,
              patch.object(mcp, "spawn") as spawn):
            absent.return_value = False
            with self.assertRaises(mcp.ToolError):
                self.connect(rebuild=False)
            absent.return_value = True
            self.held = True
            with self.assertRaises(mcp.ToolError):
                self.connect(rebuild=False)
            self.held = False
            studios.side_effect = lambda *_: self.update(epoch=2) or []
            with self.assertRaises(mcp.ToolError):
                self.connect(rebuild=False)
            spawn.assert_not_called()
            self.update(epoch=1)
            studios.side_effect = None
            result = self.connect(rebuild=False, timeout=0)
            self.assertFalse(result["connected"])
            spawn.assert_called_once()
            self.assertEqual(edit_owner.read(self.game, "main").state, "recovering")

    def test_exit_five_does_not_retire_a_silent_session(self):
        self.team()
        self.update(heartbeat=0, complete=0)
        self.left_in_doubt()
        with self.assertRaises(mcp.ToolError):
            self.connect(rebuild=False)

    def test_connect_after_exit_five_reconciles_without_redelivering(self):
        path = "ReplicatedStorage/Example.luau"

        def post(route, session, **fields):
            return self.ws.receive(route, dict(place_id=1, session=session, epoch=1, mode="Edit",
                                               protocol_version=3, request_id=str(next(self.requests)), **fields))

        def inventory(session, source):
            record = dict(path=path, instance_path="ReplicatedStorage.Example", source=source,
                          metadata={"instance_id": "one"}, sync_status="Bridge")
            snapshot_id = session + "-snap1"
            post("/snapshot/start", session, count=1, snapshot_id=snapshot_id)
            post("/snapshot/batch", session, scripts=[record], snapshot_id=snapshot_id)
            post("/snapshot/finish", session, snapshot_id=snapshot_id)

        first, second, third = "tc2a1234-s1", "tc2c1234-s1", "tc2d1234-s1"
        inventory(first, "return 1\n")
        local = self.ws.work_file("main", path)
        bridge.atomic_write(local, "return 2\n")
        job = self.ws.queue_apply("main", path)["id"]
        with self.ws.connect() as db:
            db.execute("""INSERT INTO package_exports(id,place,package_id,state,created)
                          VALUES('export','main','7','requested',?)""", (time.time(),))
        delivery = post("/heartbeat", first, package_exports=True)
        self.assertEqual([item["id"] for item in delivery["operations"]], [job])
        self.assertEqual([item["id"] for item in delivery["package_exports"]], ["export"])
        post("/disconnect", first)
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        self.left_in_doubt()
        with (patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              patch.object(studio, "studio_pids", return_value=[]),
              patch.object(mcp, "spawn") as spawn):
            self.connect(rebuild=False, timeout=0)
            spawn.assert_called_once()
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        inventory(second, "return 1\n")
        following = post("/heartbeat", second, package_exports=True)
        self.assertEqual(following["operations"], [])
        self.assertEqual(following["package_exports"], [])
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        self.assertEqual(bridge.read_text(local), "return 2\n")
        with self.assertRaises(bridge.ApplyConflict):
            self.ws.queue_apply("main", path)
        post("/disconnect", second)
        inventory(third, "return 2\n")
        self.assertEqual(post("/heartbeat", third)["operations"], [])
        self.assertEqual(self.ws.operation(job)["state"], "superseded")

    def test_connect_after_exit_five_accepts_only_a_current_close_without_a_plugin_pid(self):
        self.snapshot()
        self.ws.receive("/disconnect", dict(place_id=1, session="plugin-a", epoch=1, mode="Edit",
                                            protocol_version=3, unloaded=True, request_id=str(next(self.requests))))
        self.left_in_doubt()
        marker = bridge.closed_marker(self.ws.state, "main")
        with (patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              patch.object(studio, "studio_pids", return_value=[]),
              patch.object(mcp, "spawn") as spawn):
            for stamp in (time.time() - 3600, time.time() + 3600):
                marker.write_text(repr(stamp), encoding="ascii")
                with self.assertRaises(mcp.ToolError):
                    self.connect(rebuild=False)
            spawn.assert_not_called()
            marker.write_text(repr(time.time()), encoding="ascii")
            self.connect(rebuild=False, timeout=0)
            spawn.assert_called_once()

    def test_new_connect_after_exit_five_needs_the_bound_studio_to_be_gone(self):
        self.snapshot()
        self.update(client_pid=17, client_started=10)
        self.ws.receive("/disconnect", dict(place_id=1, session="plugin-a", epoch=1, mode="Edit",
                                            protocol_version=3, unloaded=True, request_id=str(next(self.requests))))
        self.left_in_doubt()
        with (patch.object(bridge.Workspace, "_studio_gone", return_value=False) as gone,
              patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              patch.object(studio, "studio_pids", return_value=[]),
              patch.object(mcp, "spawn") as spawn):
            with self.assertRaises(mcp.ToolError):
                self.connect(rebuild=False)
            spawn.assert_not_called()
            gone.return_value = True
            self.connect(rebuild=False, timeout=0)
            spawn.assert_called_once()

    def closed_by_hand(self):
        """The plugin said goodbye. Returns the identity its PID has now."""
        self.snapshot()
        self.update(client_pid=17, client_started=10.0)
        self.ws.receive("/disconnect", dict(place_id=1, session="plugin-a", epoch=1, mode="Edit",
                                            protocol_version=3, unloaded=True, request_id=str(next(self.requests))))
        return self.enterContext(patch.object(bridge_recovery, "_identity", return_value=("studio", 10.0)))

    def joining(self, studios=()):
        self.enterContext(patch.object(mcp, "observer_binary", return_value=Path("synthetic")))
        return (self.enterContext(patch.object(studio, "studio_pids", return_value=list(studios))),
                self.enterContext(patch.object(mcp, "spawn")))

    def test_first_connect_after_a_manual_close_needs_that_studio_to_be_gone(self):
        identity = self.closed_by_hand()
        studios, spawn = self.joining()
        for answer in (("studio", 10.0), ("studio", None), OSError("denied")):
            identity.side_effect = [answer] * 9 if isinstance(answer, tuple) else answer
            with self.subTest(answer=answer):
                self.assertEqual(edit_owner.read(self.game, "main").state, "recovering")
                with self.assertRaises(mcp.ToolError):
                    self.connect(rebuild=False)
        spawn.assert_not_called()
        identity.side_effect = None
        # The PID now belongs to another process, or to none.
        for answer in (("other", 99.0), None):
            identity.return_value = answer
            with self.subTest(answer=answer):
                self.assertEqual(edit_owner.read(self.game, "main").state, "closed")
        studios.return_value = [77]
        with self.assertRaises(mcp.ToolError):
            self.connect(rebuild=False)
        spawn.assert_not_called()
        studios.return_value = []
        self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()

    def test_a_manual_close_stays_unproven_without_the_process_or_with_an_observer(self):
        self.closed_by_hand().return_value = None
        self.assertEqual(edit_owner.read(self.game, "main").state, "closed")
        self.held = True
        self.assertEqual(edit_owner.read(self.game, "main").state, "recovering")
        self.held = False
        record = dict(alias="main", place_id=1, state="live", mode="edit", pid=42, lifetime_lock=True,
                      session="tc2a1234-s1", epoch=1, started=1.0, updated=time.time(), api_port=30901)
        self.record.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(edit_owner.read(self.game, "main").state, "recovering")
        self.record.write_text("{", encoding="utf-8")
        self.assertNotEqual(edit_owner.read(self.game, "main").state, "closed")
        self.record.unlink()
        for state in (dict(client_pid=None), dict(client_pid=17, client_started=None),
                      dict(client_started=10.0, mode="Play"), dict(mode="Edit", protocol_version=2),
                      dict(protocol_version=3, complete=1), dict(complete=0, heartbeat=time.time())):
            self.update(**state)
            with self.subTest(state=state):
                self.assertFalse(edit_owner.read(self.game, "main").vacant)

    def test_an_unconfirmed_save_still_blocks_a_connect_after_a_manual_close(self):
        self.closed_by_hand().return_value = None
        _, spawn = self.joining()
        with patch.object(studio_lifecycle, "status", return_value={"unconfirmed_receipt": True}):
            with self.assertRaises(mcp.ToolError):
                self.connect(rebuild=False)
        spawn.assert_not_called()

    def test_close_after_a_manual_close_answers_not_open_and_reconnects(self):
        identity = self.closed_by_hand()
        _, spawn = self.joining()
        self.enterContext(patch.object(studio, "place_window_title", return_value="Game - Roblox Studio"))
        self.enterContext(patch.object(studio, "_cached_title", return_value="Game - Roblox Studio"))
        windows = self.enterContext(patch.object(studio, "_studio_windows", return_value={}))
        self.assertEqual(studio.close_place(self.ws, "main")["state"], "still_open")
        identity.return_value = None
        # Another Studio with this title is not the one that left.
        windows.return_value = {77: (5, "Game - Roblox Studio")}
        self.assertEqual(studio.close_place(self.ws, "main")["state"], "still_open")
        windows.return_value = {}
        self.assertEqual(studio.close_place(self.ws, "main"), {"place": "main", "state": "not_open"})
        self.assertFalse(bridge.closed_marker(self.ws.state, "main").exists())
        spawn.assert_not_called()
        with patch.object(mcp, "CONNECT_SECONDS", 0), patch.object(mcp, "observer_binary_stale", return_value=False):
            answer = mcp.tool_studio(self.game, {"action": "close", "place": "main", "reconnect": True})
        self.assertEqual(answer["studio"]["state"], "not_open")
        spawn.assert_called_once()

    def test_connect_after_a_manual_close_keeps_an_uncertain_edit_and_never_sends_it_twice(self):
        path = "ReplicatedStorage/Example.luau"

        def post(route, session, **fields):
            return self.ws.receive(route, dict(place_id=1, session=session, epoch=1, mode="Edit",
                                               protocol_version=3, request_id=str(next(self.requests)), **fields))

        def inventory(session, source):
            record = dict(path=path, instance_path="ReplicatedStorage.Example", source=source,
                          metadata={"instance_id": "one"}, sync_status="Bridge")
            snapshot_id = session + "-snap1"
            post("/snapshot/start", session, count=1, snapshot_id=snapshot_id)
            post("/snapshot/batch", session, scripts=[record], snapshot_id=snapshot_id)
            post("/snapshot/finish", session, snapshot_id=snapshot_id)

        inventory("plugin-a", "return 1\n")
        self.update(client_pid=17, client_started=10.0)
        local = self.ws.work_file("main", path)
        bridge.atomic_write(local, "return 2\n")
        job = self.ws.queue_apply("main", path)["id"]
        self.assertEqual([item["id"] for item in post("/heartbeat", "plugin-a")["operations"]], [job])
        post("/disconnect", "plugin-a", unloaded=True)
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        _, spawn = self.joining()
        with patch.object(bridge_recovery, "_identity", return_value=None):
            self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()
        inventory("tc2c1234-s1", "return 1\n")
        self.assertEqual(post("/heartbeat", "tc2c1234-s1")["operations"], [])
        self.assertEqual(self.ws.operation(job)["state"], "uncertain")
        self.assertEqual(bridge.read_text(local), "return 2\n")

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

    def test_a_studio_that_hides_its_title_is_left_to_the_check_of_the_observer(self):
        studios, spawn = self.joining()
        for error in (studio._NeedsAccessibility, studio._HiddenPlace):
            studios.side_effect = error("hidden (PID 40)")
            self.connect(rebuild=False, timeout=0)
            spawn.assert_called_once()
            self.assertNotIn("--take-over", spawn.call_args.args[0])
            spawn.reset_mock()
        studios.side_effect = studio._StudioUnsafe("cannot tell (PID 40)")
        with self.assertRaisesRegex(mcp.ToolError, r"cannot tell \(PID 40\)"):
            self.connect(rebuild=False)
        spawn.assert_not_called()

    def test_the_window_title_can_veto_a_join_on_macos(self):
        title = "Game - Roblox Studio"
        with (patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              patch.object(studio, "_cached_title", return_value=title),
              patch.object(mcp, "os", SimpleNamespace(**{**vars(os), "name": "posix"})),
              patch.object(studio, "studio_pids", return_value=[123]) as pids):
            for platform, expected in (("darwin", title), ("linux", None)):
                with self.subTest(platform=platform), \
                        patch.object(mcp, "sys", SimpleNamespace(**{**vars(sys), "platform": platform})):
                    with self.assertRaises(mcp.ToolError):
                        self.connect(rebuild=False)
                    pids.assert_called_with(1, expected)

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

    def died(self, **fields):
        """A Team Create observer that ended without a goodbye, as the bridge records it."""
        self.team()
        self.held = False
        (self.ws.state / "tc-main.observer.lock").touch()
        now = time.time()
        self.update(heartbeat=now - 300)
        record = dict(alias="main", place_id=1, pid=42, lifetime_lock=True, mode="edit", exe="studioworkflow-tc.exe",
                      state="exited", exit_reason="unrecorded", last_error="observer_exited_without_reason",
                      started=now - 900, updated=now - 290, exit_detected_at=now - 200,
                      session="tc2a1234-s1", epoch=1, bridge_error="bridge_unreachable")
        record.update(fields)
        self.record.write_text(json.dumps({k: v for k, v in record.items() if v is not None}), encoding="utf-8")
        self.enterContext(patch.object(mcp, "process_matches", PROCESS_MATCHES))
        return self.enterContext(patch.object(mcp, "process_identity", return_value=None))

    def refused(self, spawn):
        with self.assertRaises(mcp.ToolError):
            self.connect(rebuild=False)
        spawn.assert_not_called()

    def test_connect_follows_an_observer_that_died_once_its_process_is_gone(self):
        identity = self.died()
        _, spawn = self.joining()
        # Alive, unreadable, or perhaps the same process: none of them proves an exit.
        started = json.loads(self.record.read_text(encoding="utf-8"))["started"]
        for answer in (("studioworkflow-tc.exe", started - 1), (None, None), ("studioworkflow-tc.exe", None)):
            identity.return_value = answer
            with self.subTest(answer=answer):
                self.refused(spawn)
        # The PID now belongs to another process, or to none.
        for answer in (("studioworkflow-tc.exe", started + 60), ("notepad.exe", started + 60), None):
            identity.return_value = answer
            with self.subTest(answer=answer):
                self.assertEqual(edit_owner.read(self.game, "main").state, "recovering")
                self.assertEqual(edit_owner.read(self.game, "main", for_connect=True).state, "stopped")
        with self.assertRaises(mcp.ToolError):
            self.opened()
        self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()

    def test_an_observer_that_died_still_refuses_while_its_lock_or_a_studio_has_the_place(self):
        self.died()
        studios, spawn = self.joining([77])
        self.refused(spawn)
        studios.return_value = []
        self.held = True
        self.refused(spawn)
        self.held = False
        (self.ws.state / "tc-main.observer.lock").unlink()
        self.refused(spawn)
        (self.ws.state / "tc-main.observer.lock").touch()
        for name in ("tc-main.stop", "supervisor.stop"):
            (self.ws.state / name).touch()
            with self.subTest(name=name):
                self.refused(spawn)
            (self.ws.state / name).unlink()
        for record in ({}, {"receipt_via": "studio-mcp"}):
            with patch.object(studio_lifecycle, "status", return_value={"unconfirmed_receipt": True, **record}):
                self.refused(spawn)
        # Joining saves nothing, and settling a Team Create save can need the inventory of a joined place.
        with patch.object(studio_lifecycle, "status", return_value={"unconfirmed_receipt": True, "receipt_via": "team-create"}):
            self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()

    def test_an_observer_that_died_must_be_the_indexed_session(self):
        self.died()
        _, spawn = self.joining()
        for change in (dict(epoch=2), dict(epoch=1, session="tc2b1234-s1"), dict(session="tc2a1234-s2"),
                       dict(session="tc2a1234-s1", mode="Play"), dict(mode="Edit", protocol_version=2),
                       dict(protocol_version=3, heartbeat=time.time())):
            self.update(**change)
            with self.subTest(change=change):
                self.refused(spawn)
        self.update(heartbeat=time.time() - 300)
        self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()

    def test_an_incomplete_record_of_a_dead_observer_refuses(self):
        self.died()
        _, spawn = self.joining()
        whole = json.loads(self.record.read_text(encoding="utf-8"))
        for change in (dict(exe=None), dict(updated=None), dict(exit_detected_at=None), dict(mode=None), dict(pid=None),
                       dict(exit_reason=None), dict(exit_reason="panic"), dict(exit_code=101), dict(started="1"),
                       dict(exit_detected_at=time.time() + 3600), dict(updated=whole["started"] - 1),
                       dict(lifetime_lock=None), dict(state="live"), dict(session="tc2a1234-s0")):
            record = {k: v for k, v in {**whole, **change}.items() if v is not None}
            self.record.write_text(json.dumps(record), encoding="utf-8")
            with self.subTest(change=change):
                self.assertFalse(edit_owner.read(self.game, "main", for_connect=True).vacant)
        self.record.write_text(json.dumps(whole)[:-9], encoding="utf-8")
        self.refused(spawn)

    def test_unanswered_work_of_a_dead_observer_refuses(self):
        self.died()
        _, spawn = self.joining()
        with self.ws.connect() as db:
            columns = [row["name"] for row in db.execute("PRAGMA table_info(operations)") if row["notnull"]]
            values = dict.fromkeys(columns, "") | dict(id="job", place="main", created=time.time())
            for state, observed in (("queued", 0), ("delivered", 0), ("uncertain", 0), ("applied", 0)):
                row = values | dict(state=state, observed=observed)
                db.execute(f"INSERT OR REPLACE INTO operations({','.join(row)}) VALUES({','.join('?' * len(row))})",
                           tuple(row.values()))
                db.commit()
                with self.subTest(state=state):
                    self.refused(spawn)
            db.execute("UPDATE operations SET state='applied',observed=1")
            db.execute("""INSERT INTO package_exports(id,place,package_id,state,created)
                          VALUES('export','main','7','delivered',?)""", (time.time(),))
            db.commit()
            self.refused(spawn)
            db.execute("DELETE FROM package_exports")
            db.execute("""INSERT INTO studio_recovery(place,session,client_pid,client_started,expires)
                          VALUES('main','plugin-a',17,10,?)""", (time.time() + 60,))
            db.commit()
            self.refused(spawn)
            db.execute("UPDATE studio_recovery SET expires=?", (time.time() - 1,))
        self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()

    def running(self):
        """A live record of a process of this test, and its session."""
        self.died()
        self.enterContext(patch.object(mcp, "process_identity", PROCESS_IDENTITY))
        child = subprocess.Popen([sys.executable, "-c", "print(flush=True); input()"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()  # Python of a macOS framework starts as one program and goes on as another.
        exe, created = PROCESS_IDENTITY(child.pid)
        session = f"tc{child.pid:x}1234-s1"
        self.update(session=session, heartbeat=created, last_snapshot=created)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        for key in ("exit_reason", "last_error", "exit_detected_at"):
            del record[key]
        self.record.write_text(json.dumps(record | dict(
            state="live", pid=child.pid, exe=exe, session=session, started=created, updated=created)), encoding="utf-8")
        return child, session

    def test_one_connect_follows_an_observer_and_a_bridge_that_died_together(self):
        child, session = self.running()
        _, spawn = self.joining()
        spawn.return_value.poll.return_value = None
        self.game.bridge_alive.return_value = False
        self.ensure.return_value = True
        self.assertFalse(mcp.record_death(self.game, "main", self.game.observer_status("main")))
        self.assertNotIn("exit_reason", json.loads(self.record.read_text(encoding="utf-8")))
        child.kill()
        child.wait()
        self.held = True  # another observer took the lock in between
        self.refused(spawn)
        self.held = False
        self.connect(rebuild=False, timeout=0)
        self.ensure.assert_called_once_with()
        spawn.assert_called_once()
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual((record["state"], record["exit_reason"], record["session"]), ("exited", "unrecorded", session))
        self.assertIn("exit_reason=unrecorded (detected)", self.record.with_suffix(".log").read_text(encoding="ascii"))

    def test_status_records_the_end_of_an_observer_without_a_bridge(self):
        child, _ = self.running()
        child.kill()
        child.wait()
        self.enterContext(patch.object(self.game, "bridge_health", return_value=None))
        self.enterContext(patch.object(self.game, "version_warnings", return_value=[]))
        place = mcp.tool_status(self.game, {})["places"]["main"]
        self.assertEqual(place["observer"]["exit_reason"], "unrecorded")
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["state"], "exited")

    def test_a_killed_process_frees_the_place_and_the_bridge_takes_the_next_session(self):
        child, session = self.running()
        _, spawn = self.joining()
        bridge._record_unexpected_exit(self.ws.state, "main", 1)
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["state"], "live")
        self.assertNotEqual(edit_owner.read(self.game, "main", for_connect=True).state, "stopped")
        child.kill()
        child.wait()
        bridge._record_unexpected_exit(self.ws.state, "main", 1)
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["exit_reason"], "unrecorded")
        self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()
        self.update(heartbeat=time.time() - 300)
        self.snapshot("tc2c1234-s1")
        with self.ws.connect() as db:
            self.assertTrue(self.ws._retired(db, "main", session))
            self.assertEqual(db.execute("SELECT session FROM sessions WHERE place='main'").fetchone()[0], "tc2c1234-s1")

    SEEN = dict(verdict="open", by="processes", studios=[
        dict(pid=7, age_seconds=90, matched="nothing", showing="no_place", title="Secret - Roblox Studio"),
        dict(pid=8, age_seconds=300, matched="place", **{"from": "own_log"}, showing="no_place", path="/Users/someone")])

    def refused_join(self, **seen):
        """An observer that looked at the open Studios and never joined. Its PID is 43, and any other one still runs."""
        self.left_in_doubt().side_effect = lambda pid: pid == 43
        record = json.loads(self.record.read_text(encoding="utf-8"))
        record.update(state="studio-open", exit_reason="studio_open", exit_code=4)
        if seen:
            record["studio_check"] = dict(seen, at=time.time() - 5)
        self.record.write_text(json.dumps(record), encoding="utf-8")

    def places(self):
        ready = {"code": {"fingerprint": "other"}, "status": {"main": {"state": "offline"}}}
        with (patch.object(self.game, "bridge_health", return_value=ready),
              patch.object(self.game, "version_warnings", return_value=[]),
              patch("studioworkflow.studio.studio_mcp_command", return_value=None)):
            return [mcp.call_tool(self.game, "status", mode)["places"]["main"] for mode in ({"mode": "health"}, {})]

    def test_a_join_that_an_open_studio_stopped_can_be_asked_again(self):
        _, spawn = self.joining()
        for joined_before in (False, True):
            if joined_before:
                self.team()
                self.ws.receive("/disconnect", dict(place_id=1, session="tc2a1234-s1", epoch=1, mode="Edit",
                                                    protocol_version=3, request_id=str(next(self.requests))))
            self.refused_join()
            with self.subTest(joined_before=joined_before):
                self.held = True
                self.refused(spawn)
                self.held = False
                self.connect(rebuild=False, timeout=0)  # the new observer looks at the open Studios itself
                spawn.assert_called_once()
            spawn.reset_mock()

    def test_exit_four_does_not_retire_a_session_that_never_ended(self):
        self.team()
        self.update(heartbeat=0, complete=0)
        self.refused_join()
        _, spawn = self.joining()
        self.refused(spawn)

    def test_status_names_the_studio_that_stopped_the_join(self):
        self.refused_join(**self.SEEN)
        with patch.object(bridge, "_observer_pid_absent", side_effect=lambda pid: pid == 43) as absent:
            health, full = self.places()
            refusal = health["edit_refusal"]
            self.assertEqual(refusal, full["edit_refusal"])
            self.assertEqual((refusal["code"], full["next"]), ("studio_may_have_place", refusal["next"]))
            self.assertIn("PID 8 had this place (its own log) and nothing proves", refusal["reason"])
            self.assertIn("close that Studio", refusal["next"])
            self.assertEqual(refusal["studio_check"]["studios"][0], {
                "pid": 8, "age_seconds": 300, "matched": "place", "from": "own_log", "showing": "no_place"})
            self.assertGreaterEqual(refusal["studio_check"]["seconds_ago"], 5)
            self.assertIn("read, search", refusal["works"])
            self.assertIn("sending Files/", refusal["blocked"])
            self.assertNotIn("Secret", json.dumps([health, full]))
            self.assertNotIn("someone", json.dumps([health["edit_refusal"], full["edit_refusal"]]))
            checks = []
            diagnostics._check_observers(self.ws, lambda *said, **more: checks.append((*said, more)))
            (name, ok, detail, fix, more), = checks
            self.assertEqual((name, ok, fix, more["code"]), ("observer", False, refusal["next"], refusal["code"]))
            self.assertIn("PID 8", detail)
            # A session that came after that look makes it old news.
            identity = self.closed_by_hand()
            later = self.places()[0]["edit_refusal"]
            self.assertEqual((later["code"], "studio_check" in later), ("studio_exit_unproven", False))
            self.assertIn("(PID 17)", later["reason"])
            with self.assertRaisesRegex(mcp.ToolError, "PID 17.*studio_exit_unproven"):
                self.connect(rebuild=False)
            identity.return_value = None
            self.assertNotIn("edit_refusal", self.places()[0])
            self.assertTrue(edit_owner.read(self.game, "main", for_connect=True, observer=json.loads(
                self.record.read_text(encoding="utf-8"))).vacant)
            with self.ws.connect() as db:
                db.execute("DELETE FROM sessions")
            absent.side_effect = None
            absent.return_value = True
            self.assertIn("closed since", self.places()[0]["edit_refusal"]["next"])

    def test_each_kind_of_doubt_has_its_own_next_step(self):
        studio_9 = dict(pid=9, matched="unknown")
        cases = ((dict(verdict="unknown", by="timeout"), "studio_unverified", "in time", "once more"),
                 (dict(verdict="unknown", by="processes", studios=[dict(matched="unknown")]), "studio_unverified",
                  "could not be listed", "once more"),
                 (dict(verdict="unknown", by="processes", studios=[dict(studio_9, age_seconds=12, showing="no_place")]),
                  "studio_unverified", "PID 9 started 12 s", "in a minute"),
                 (dict(verdict="unknown", by="processes", studios=[dict(studio_9, age_seconds=700)]), "studio_unverified",
                  "Nothing tells which place Studio PID 9", "open another place"),
                 (dict(verdict="open", by="plugin", plugin=dict(pid=9, state="ready", heartbeat_age_seconds=14.0)),
                  "studio_owns_edit", "called in 14.0 s", "Call status"),
                 (dict(verdict="open", by="processes", studios=[dict(pid=9, matched="universe", **{"from": "possible_log"})]),
                  "studio_may_have_place", "PID 9 may have another place of this experience", "close that Studio"))
        with patch.object(bridge, "_observer_pid_absent", return_value=False):
            for seen, code, why, step in cases:
                with self.subTest(seen=seen):
                    told = edit_owner.join_check({"studio_check": dict(seen, at=time.time())})
                    self.assertEqual(told["code"], code)
                    self.assertIn(why, told["reason"])
                    self.assertIn(step, told["next"])
        # An observer of an earlier version, or a damaged record, tells nothing.
        for old in (None, {}, {"studio_check": None}, {"studio_check": []}, {"studio_check": {"verdict": "free", "at": 1.0}},
                    {"studio_check": {"verdict": "open"}}):
            self.assertIsNone(edit_owner.join_check(old))
        self.assertTrue(edit_owner.join_check({"studio_check": dict(verdict="open", at=1.0, studios=["x"], plugin=3)}))

    def test_connect_says_which_studio_stopped_it_and_what_still_works(self):
        _, spawn = self.joining()

        def stopped(*_):
            self.refused_join(**self.SEEN)
            return SimpleNamespace(pid=43, poll=lambda: 4)
        spawn.side_effect = stopped
        with self.assertRaises(mcp.ToolError) as raised:
            self.connect(rebuild=False)
        text = str(raised.exception)
        self.assertRegex(text, r"code 4\. Studio PID 8 had this place .*\[studio_may_have_place\]\. Next: Ask the user")
        self.assertRegex(text, r"Works now: read, search.* Blocked: sending Files/")
        self.assertEqual(raised.exception.details["code"], "studio_may_have_place")

    def test_local_reads_go_on_while_no_edit_can(self):
        self.snapshot(finish=False)
        script = dict(path="ReplicatedStorage/Example.luau", instance_path="ReplicatedStorage.Example",
                      source="return 1\n", metadata={"instance_id": "one"}, sync_status="Bridge")
        payload = dict(place_id=1, session="plugin-a", epoch=1, mode="Edit", protocol_version=3)
        for route, more in (("start", dict(count=1)), ("batch", dict(scripts=[script])), ("finish", {})):
            self.ws.receive("/snapshot/" + route, dict(payload, snapshot_id="plugin-a-snap2", request_id=str(next(self.requests)), **more))
        self.ws.receive("/heartbeat", dict(payload, request_id=str(next(self.requests))))
        states = {"play": lambda: self.update(mode="Play"),
                  "refreshing": lambda: self.update(mode="Edit", complete=0),
                  "recovering": lambda: self.update(heartbeat=0, unloaded=1)}
        self.enterContext(patch.object(bridge_recovery, "_identity", return_value=("studio", 10.0)))
        for state, enter in states.items():
            enter()
            with self.subTest(state=state):
                self.assertEqual(edit_owner.read(self.game, "main").state, state)
                self.assertIn("Example.luau", json.dumps(mcp.call_tool(self.game, "search", {"query": "return"})))
                for tool in ("read_script", "history"):
                    mcp.call_tool(self.game, tool, {"place": "main", "path": script["path"]})
                self.assertEqual(mcp.call_tool(self.game, "changes", {"place": "main"})["changes"], [])
                with self.assertRaises(mcp.ToolError) as raised:
                    self.connect(rebuild=False)
                self.assertRegex(str(raised.exception), "Works now: read, .* Blocked: .*instance edits")

    def test_a_pause_says_what_it_blocks(self):
        self.snapshot()
        self.assertNotIn("edit_refusal", self.places()[1])
        self.ws.set_outbound_paused(True, "a move of folders")
        paused = self.places()[1]
        self.assertEqual((paused["connection"], paused["edit_refusal"]["code"]), ("studio-plugin", "outbound_paused"))
        self.assertIn("pause_sync paused=false", paused["edit_refusal"]["next"])
        self.assertIn("An instance edit goes to an open Studio", paused["edit_refusal"]["works"])
        team = edit_owner.View("ready", edit_owner.OBSERVER, ("tc2a1234-s1", 1))
        self.assertIn("instance edits", edit_owner.standing(self.game, "main", team, paused=True)["blocked"])

    def running_connect(self):
        """Another session's connect of this place, until the event is set. Returns its ID."""
        entered, leave, ids = threading.Event(), threading.Event(), []

        def other():
            with studio_lifecycle.operation(self.ws, "main", "connect") as operation:
                ids.append(operation.data["op_id"])
                entered.set()
                leave.wait(30)
                operation.finish({"state": "joining"})
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)
        self.addCleanup(leave.set)
        self.assertTrue(entered.wait(30))
        return ids[0], lambda: (leave.set(), thread.join(30))

    def test_a_second_connect_joins_the_one_that_runs(self):
        op, end = self.running_connect()
        self.enterContext(patch.object(mcp, "observer_binary", side_effect=AssertionError))  # and spawn is one already
        with patch.object(mcp, "hold_lease", return_value=2) as lease:
            waiting = self.connect(timeout=0)
        lease.assert_called_once()
        self.assertEqual((waiting["connected"], waiting["state"], waiting["job_id"]), (False, "joining", "studio-" + op))
        asked = lambda: mcp.call_tool(self.game, "studio", dict(action="wait", place="main", job_id="studio-" + op, wait=0))
        self.assertEqual((asked()["state"], asked()["recorded"]), ("running", True))
        self.team()
        for answer in (self.connect(timeout=0), asked()["result"]):
            self.assertEqual((answer["connected"], answer["connection"]), (True, "team-create-observer"))
        end()
        self.assertEqual(asked()["state"], "finished")
        with self.assertRaisesRegex(mcp.ToolError, "Unknown Studio job"):
            mcp.call_tool(self.game, "studio", dict(action="wait", place="main", job_id="studio-" + "0" * 32, wait=0))

    def test_a_second_connect_says_why_the_first_one_was_refused(self):
        _, end = self.running_connect()
        self.refused_join(**self.SEEN)
        self.enterContext(patch.object(mcp, "pause", side_effect=lambda *_: end()))
        with patch.object(bridge, "_observer_pid_absent", side_effect=lambda pid: pid == 43):
            answer = self.connect()
        self.assertEqual((answer["connected"], answer["state"]), (False, "refused"))
        self.assertIn("PID 8", answer["edit_refusal"]["reason"])

    def test_a_connect_does_not_join_another_kind_of_operation(self):
        with studio_lifecycle.operation(self.ws, "main", "close") as operation:
            record = dict(operation.data)
        with patch.object(mcp, "studio_operation", side_effect=studio_lifecycle.Busy(dict(record, active=True))):
            with self.assertRaises(studio_lifecycle.Busy):
                self.connect()

    def test_an_edit_goes_only_to_the_editor_that_it_expects(self):
        self.team()
        session = edit_owner.read(self.game, "main").public()["edit_session"]
        self.assertRegex(session, "^observer-[0-9a-f]{12}$")
        edit = {"path": "Workspace.Part", "properties": {"Anchored": True}, "place": "main"}
        with (patch.object(mcp, "loopback_opener") as transport,
              patch.object(self.game, "key", return_value="fixture")):
            send = transport.return_value.open
            send.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'
            for wanted in ("studio", "studio-" + session[-12:], "observer-" + "0" * 12):
                for call in (edit, dict(place="main", edits=[edit])):
                    call = {key: value for key, value in call.items() if call is edit or key != "place"} | {"place": "main"}
                    if "edits" in call:
                        call["edits"] = [{k: v for k, v in edit.items() if k != "place"}]
                    with self.subTest(wanted=wanted, several="edits" in call), \
                            self.assertRaisesRegex(mcp.ToolError, r"\[editor_differs\].*Nothing was sent"):
                        mcp.call_tool(self.game, "set_properties", dict(call, expect=wanted))
            with self.assertRaisesRegex(mcp.ToolError, "expect takes"):
                mcp.call_tool(self.game, "set_properties", dict(edit, expect="Studio"))
            send.assert_not_called()
            for wanted in ("observer", session):
                self.assertEqual(mcp.call_tool(self.game, "set_properties", dict(edit, expect=wanted))["source"], "observer")
            self.assertNotIn(b"expect", transport.mock_calls[1].args[0].data)
        self.update(epoch=2)
        self.assertNotIn("edit_session", edit_owner.read(self.game, "main").public())

    def lacks(self, code, tool="connect"):
        """The refusal names this proof, offers one step and speaks of Play only in Play."""
        with self.assertRaises(mcp.ToolError) as raised:
            self.connect(rebuild=False) if tool == "connect" else self.opened()
        text = str(raised.exception)
        self.assertIn(f"[{code}]", text)
        self.assertEqual(raised.exception.details, {"code": code, "action": edit_owner.REASONS[code][1]})
        self.assertEqual(text.count("Next: "), 1)
        self.assertEqual("Play" in text, code == "play")

    def test_every_refusal_of_a_dead_observer_names_the_proof_it_lacks(self):
        identity = self.died()
        studios, spawn = self.joining()
        lock = self.ws.state / "tc-main.observer.lock"
        whole = json.loads(self.record.read_text(encoding="utf-8"))
        identity.return_value = (whole["exe"], whole["started"] - 1)
        self.lacks("observer_process_running")
        identity.return_value = None
        lock.unlink()
        self.lacks("observer_lock_missing")
        lock.touch()
        for name, code in (("tc-main.stop", "observer_stopping"), ("supervisor.stop", "bridge_stopping")):
            (self.ws.state / name).touch()
            self.lacks(code)
            (self.ws.state / name).unlink()
        self.held = True
        self.lacks("observer_lock_held")
        self.held = False
        for change, code in ((dict(exit_reason="panic"), "observer_exit_unproven"),
                             (dict(updated=None), "observer_record_invalid"),
                             (dict(epoch=2), "session_mismatch"), (dict(lifetime_lock=None), "observer_record_invalid")):
            self.record.write_text(json.dumps({**whole, **change}), encoding="utf-8")
            with self.subTest(change=change):
                self.lacks(code)
        self.record.write_text(json.dumps(whole), encoding="utf-8")
        with self.ws.connect() as db:
            columns = [row["name"] for row in db.execute("PRAGMA table_info(operations)") if row["notnull"]]
            row = dict.fromkeys(columns, "") | dict(id="job", place="main", created=time.time(), state="delivered", observed=0)
            db.execute(f"INSERT INTO operations({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
            db.commit()
            self.lacks("pending_operation")
            db.execute("DELETE FROM operations")
            db.execute("""INSERT INTO studio_recovery(place,session,client_pid,client_started,expires)
                          VALUES('main','plugin-a',17,10,?)""", (time.time() + 60,))
            db.commit()
            self.lacks("handoff_pending")
            db.execute("DELETE FROM studio_recovery")
        with patch.object(studio_lifecycle, "status", return_value={"unconfirmed_receipt": True}):
            self.lacks("receipt_unconfirmed")
        studios.return_value = [77]
        self.lacks("studio_may_have_place")
        studios.side_effect = OSError("denied")
        self.lacks("studio_unverified")
        spawn.assert_not_called()

    def test_every_refusal_of_a_studio_session_names_what_happened_to_it(self):
        self.snapshot()
        _, spawn = self.joining()
        for change, code in ((dict(mode="Play"), "play"), (dict(mode="Edit", complete=0), "inventory_incomplete"),
                             (dict(complete=1, plugin_transport_error="transport_failed"), "plugin_transport_error"),
                             (dict(plugin_transport_error=None, heartbeat=time.time() - 3600), "studio_silent"),
                             (dict(heartbeat=0, unloaded=1, complete=0), "studio_exit_unproven")):
            self.update(**change)
            for tool in ("connect", "open"):
                with self.subTest(change=change, tool=tool):
                    self.lacks(code, tool)
        self.update(session="", unloaded=0)
        self.lacks("session_invalid")
        spawn.assert_not_called()

    def test_a_join_over_an_older_session_is_named_as_a_join(self):
        self.held = True
        joining = dict(self.team(), state="joining", session="tc2a9999-s0", epoch=0)
        self.record.write_text(json.dumps(joining), encoding="utf-8")
        for observer in (None, joining):
            with self.subTest(observer=observer):
                view = edit_owner.read(self.game, "main", observer=observer)
                self.assertEqual((view.state, view.why), ("recovering", "observer_joining"))
        self.update(session="plugin-a")
        self.assertEqual(edit_owner.read(self.game, "main", observer=joining).why, "observer_joining")
        self.assertEqual(edit_owner.read(self.game, "main", observer=dict(joining, state="live")).why, "observer_running")

    def test_a_lost_or_damaged_observer_record_is_not_a_question_of_permissions(self):
        self.team()
        self.record.write_text("{", encoding="utf-8")
        damaged = edit_owner.read(self.game, "main")
        self.record.unlink()
        for view in (damaged, edit_owner.read(self.game, "main")):
            self.assertEqual((view.state, view.source, view.identity, view.why),
                             ("unverified", "none", (), "observer_record_invalid"))

    def test_an_unreadable_index_is_named_with_its_error(self):
        for error, code, detail in ((sqlite3.OperationalError("database is locked"), "index_busy", "OperationalError"),
                                    (PermissionError("secret path"), "state_unreadable", "PermissionError"),
                                    (ValueError("observer_lock_invalid"), "observer_lock_invalid", "")):
            with self.subTest(code=code), patch.object(edit_owner, "_session", side_effect=error):
                view = edit_owner.read(self.game, "main")
                self.assertEqual((view.state, view.why, view.detail), ("unverified", code, detail))
                self.assertNotIn("secret", str(edit_owner.refusal(view)))

    def test_the_missing_proof_is_no_part_of_the_owner(self):
        view = edit_owner.View("recovering", edit_owner.OBSERVER, ("tc", 1), why="observer_exited")
        self.assertEqual(view, edit_owner.View("recovering", edit_owner.OBSERVER, ("tc", 1), why="session_mismatch"))
        self.assertNotIn("why", view.public())
        for code, (reason, step) in edit_owner.REASONS.items():
            with self.subTest(code=code):
                self.assertEqual("Play" in reason + step, code == "play")
        for state in ("play", "offline", "refreshing", "ready", "idle", "closed", "stopped", "recovering", "unverified"):
            self.assertIn(edit_owner.View(state).lacks()["code"], edit_owner.REASONS)

    def test_status_and_health_show_the_reason_that_connect_would_give(self):
        identity = self.died()
        _, spawn = self.joining()
        alive = json.loads(self.record.read_text(encoding="utf-8"))
        ready = {"code": {"fingerprint": "other"}, "status": {"main": {"state": "offline"}}}
        with (patch.object(self.game, "bridge_health", return_value=ready),
              patch.object(self.game, "version_warnings", return_value=[]),
              patch("studioworkflow.studio.studio_mcp_command", return_value=None)):
            for answer, code in (((alive["exe"], alive["started"] - 1), "observer_process_running"), (None, "observer_exited")):
                identity.return_value = answer
                health = mcp.call_tool(self.game, "status", {"mode": "health"})["places"]["main"]
                full = mcp.call_tool(self.game, "status", {})["places"]["main"]
                with self.subTest(code=code):
                    self.assertEqual(health["edit_state"], "recovering")
                    self.assertEqual(health["edit_refusal"]["code"], code)
                    self.assertEqual(full["edit_refusal"], health["edit_refusal"])
                    self.assertEqual(full["next"], health["edit_refusal"]["next"])
                    self.assertNotIn("Play", json.dumps(health))
                if answer:
                    self.lacks(code)
        self.connect(rebuild=False, timeout=0)
        spawn.assert_called_once()

    def test_writes_and_cli_commands_name_the_missing_proof_too(self):
        self.team()
        with (patch.object(mcp, "loopback_opener", side_effect=AssertionError),
              patch.object(self.game, "key", return_value="fixture")):
            self.update(epoch=2)
            with self.assertRaisesRegex(mcp.ToolError, r"\[session_mismatch\].*Nothing was sent"):
                self.game.live("main", "set")
            self.update(epoch=1)
            self.team(mode="read-only")
            with self.assertRaisesRegex(mcp.ToolError, r"\[observer_read_only\].*Nothing was sent"):
                self.game.live("main", "set")
        closed = studio.close_place(self.ws, "main")
        self.assertEqual((closed["state"], closed["code"]), ("still_open", "observer_owns_edit"))
        with self.assertRaisesRegex(ValueError, r"\[observer_read_only\]"):
            self.game.cli("apply", "--place", "main", "--path", "A.luau")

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
