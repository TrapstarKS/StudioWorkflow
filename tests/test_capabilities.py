"""The same routing decision in status and at dispatch, without Studio or a network."""

import json
import unittest
from dataclasses import replace

import test_sw160_bridge as fixtures
from studioworkflow import capabilities, edit_owner


PLUGIN = edit_owner.View("ready", edit_owner.PLUGIN, ("plugin-unpublished", 3), instances=True, instance_clone=True)
TEAM = edit_owner.View("ready", edit_owner.OBSERVER, ("observer-unpublished", 1))
WINDOW = {"studio_id": "window", "playing": False, "targets": ["Edit"], "tools": ["execute_luau", "save_place"]}


class Negotiation(fixtures.PluginCase):
    def test_an_unknown_inventory_mode_is_neither_edit_nor_play(self):
        self.ws.instance_routes = True
        self.snapshot(capabilities=["instances", "instance_clone"])
        with self.ws.connect() as db:
            db.execute("UPDATE sessions SET mode='unknown' WHERE place='main'")
        owner = edit_owner.read(self.ws, "main")
        self.assertEqual((owner.state, owner.why), ("unverified", "session_invalid"))
        self.assertFalse(owner.instances or owner.instance_clone)
        self.assertEqual(capabilities.plan(owner, "clone").code, "session_invalid")

    def test_status_cannot_join_a_previous_reply_to_a_new_inventory(self):
        self.ws.instance_routes = True
        self.snapshot(capabilities=["instances", "instance_clone"])
        current = edit_owner.read(self.ws, "main")
        info = self.info()
        self.assertEqual(capabilities.describe(current, info=info)["authority"], "plugin")
        for stale in (dict(info, last_full_snapshot=info["last_full_snapshot"] - 1),
                      dict(info, capabilities=["instances"]), dict(info, capabilities="instances")):
            report = capabilities.describe(current, info=stale)
            self.assertIsNone(report["authority"])
            for name in ("write", "clone", "live_luau", "save", "sync"):
                self.assertEqual(report["operations"][name], {"backend": None, "code": "edit_owner_changed"})

    def test_an_empty_index_cannot_retire_an_observer_still_listed_as_active(self):
        self.assertTrue(edit_owner.read(self.ws, "main").vacant)
        for state in ("live", *edit_owner.JOINING):
            with self.subTest(state=state):
                observer = {"state": state}
                owner = edit_owner.read(self.ws, "main", observer=observer)
                self.assertFalse(owner.vacant)
                self.assertFalse(capabilities.plan(owner, "clone").routes)
                report = capabilities.describe(owner, observer=observer, studio=WINDOW)
                self.assertIsNone(report["operations"]["write"]["backend"])

    def test_clone_requires_both_capabilities_in_this_inventory(self):
        self.ws.instance_routes = True
        for offered, clone in ((["instance_clone"], False), (["instances", "instance_clone"], True),
                               (["instances"], False), ([], False)):
            with self.subTest(capabilities=offered):
                self.snapshot(capabilities=offered)
                owner = edit_owner.read(self.ws, "main")
                self.assertTrue(owner.ready)
                self.assertIs(owner.instance_clone, clone)
                self.assertEqual(capabilities.plan(owner, "clone").routes, ("plugin" if clone else "studio",))
        self.snapshot(capabilities=["instances", "instance_clone"])
        self.post("/heartbeat", mode="Play", epoch=3)
        playing = edit_owner.read(self.ws, "main")
        self.assertFalse(playing.instance_clone)
        self.assertEqual(capabilities.plan(playing, "clone").code, "play")

    def test_an_agreement_lasts_one_complete_edit_inventory(self):
        self.ws.instance_routes = True

        def current():
            return edit_owner.read(self.ws, "main")

        self.snapshot(capabilities=["instances"])
        original = current()
        self.assertTrue(original.instances)
        self.assertEqual(capabilities.plan(original, "create").require(), ("plugin",))
        self.post("/snapshot/start", count=0, snapshot_id="replacement")
        self.assertFalse(current().instances)
        self.assertFalse(capabilities.plan(current(), "create").routes)
        self.post("/snapshot/finish", snapshot_id="replacement")
        self.assertFalse(current().instances)
        self.assertEqual(current().session, original.session)
        self.assertEqual(capabilities.plan(current(), "get").routes, ("studio", "saved"))
        self.assertEqual(capabilities.plan(current(), "create").require(), ("studio",))
        self.assertEqual(capabilities.plan(current(), "create", backend="plugin").code, "plugin_unavailable")
        self.snapshot(capabilities=["instances"])
        self.post("/heartbeat", mode="Play", epoch=3)
        self.assertFalse(current().instances)
        self.assertEqual(capabilities.plan(current(), "create").code, "play")


class Destination(unittest.TestCase):
    def test_the_expected_session_must_also_belong_to_the_selected_editor(self):
        for owner, route, other in ((TEAM, "observer", "studio"), (PLUGIN, "studio", "observer")):
            edit_owner.require_expected(owner, route, owner.session, ValueError, "")
            for expected in (owner.session, other):
                with self.assertRaisesRegex(ValueError, "editor_differs"):
                    edit_owner.require_expected(owner, other, expected, ValueError, "")
        self.assertFalse(capabilities.plan(PLUGIN, "run", read_only=True).routes)

    def test_clone_cannot_promote_partial_plugin_support_to_a_write(self):
        for instances, clone in ((False, False), (False, True), (True, False)):
            view = replace(PLUGIN, instances=instances, instance_clone=clone)
            plan = capabilities.plan(view, "clone", backend="plugin")
            self.assertEqual(plan.code, "plugin_unavailable")
            self.assertFalse(plan.routes)
            self.assertEqual(capabilities.plan(view, "clone").routes, ("studio",))
            ops = capabilities.describe(view, studio=WINDOW)["operations"]
            self.assertEqual(ops["clone"], {"backend": "studio"})
            self.assertEqual(ops["write"]["backend"], "plugin" if instances else "studio")
        self.assertEqual(capabilities.plan(PLUGIN, "clone", backend="plugin").routes, ("plugin",))
        self.assertFalse(capabilities.plan(PLUGIN, "clone", conditional=True).routes)

    def test_only_unpinned_edit_reads_can_fall_back(self):
        for op in capabilities.READS:
            self.assertEqual(capabilities.plan(PLUGIN, op).routes, ("plugin", "studio", "saved"))
            self.assertEqual(capabilities.plan(TEAM, op).routes, ("observer", "studio", "saved"))
            for backend in ("plugin", "studio", "saved"):
                self.assertEqual(capabilities.plan(PLUGIN, op, backend=backend).routes, (backend,))
            self.assertEqual(capabilities.plan(PLUGIN, op, studio_id="window").routes, ("studio",))
            for target in ("Client", "Server"):
                self.assertEqual(capabilities.plan(None, op, target=target).routes, ("studio",))
                for backend in ("saved", "observer", "plugin"):
                    self.assertFalse(capabilities.plan(PLUGIN, op, backend=backend, target=target).routes)
        self.assertFalse(capabilities.plan(TEAM, "get", backend="saved", studio_id="window").routes)

    def test_a_write_cannot_pick_a_different_owner_or_a_copy(self):
        for op in (*capabilities.EDITS, "run"):
            with self.subTest(op=op):
                self.assertEqual(capabilities.plan(TEAM, op).routes, ("observer",))
                self.assertEqual(capabilities.plan(PLUGIN, op).routes, ("studio" if op == "run" else "plugin",))
                self.assertEqual(capabilities.plan(PLUGIN, op, backend="studio").routes, ("studio",))
                self.assertEqual(capabilities.plan(TEAM, op, backend="studio").code, "observer_owns_edit")
                self.assertEqual(capabilities.plan(PLUGIN, op, backend="observer").code, "studio_owns_edit")
                self.assertFalse(capabilities.plan(TEAM, op, target="Server").routes)
                if op != "run":
                    self.assertFalse(capabilities.plan(PLUGIN, op, read_only=True).routes)
                with self.assertRaises(ValueError) as error:
                    capabilities.plan(TEAM, op, backend="saved").require()
                self.assertEqual(error.exception.details["code"], "backend_unsupported")
        self.assertFalse(capabilities.plan(PLUGIN, "run", backend="plugin").routes)
        self.assertFalse(capabilities.plan(TEAM, "set", conditional=True).routes)
        self.assertEqual(capabilities.plan(PLUGIN, "set", conditional=True).routes, ("plugin",))
        self.assertEqual(capabilities.plan(TEAM, "run", read_only=True).routes, ("observer",))
        self.assertFalse(capabilities.plan(PLUGIN, "run", backend="studio", read_only=True).routes)

    def test_no_implicit_defaults_for_an_unknown_destination(self):
        for invalid in ("", None, [], "auto ", 1):
            self.assertEqual(capabilities.plan(TEAM, "get", backend=invalid).code, "invalid_backend")
            self.assertEqual(capabilities.plan(TEAM, "set", target=invalid).code, "invalid_target")
        self.assertFalse(capabilities.plan(PLUGIN, "save_version").routes)
        self.assertFalse(capabilities.plan(TEAM, "run", read_only=1).routes)


class LocalEvidence(unittest.TestCase):
    def test_observer_api_requires_a_valid_port_and_confirmed_bridge(self):
        self.assertTrue(TEAM.public(port=4910)["instance_api"])
        self.assertFalse(TEAM.public(port=4910, bridge_ready="false")["instance_api"])
        for port in (None, False, 0, 65536, "4910"):
            self.assertFalse(TEAM.public(port=port)["instance_api"])
            ops = capabilities.describe(TEAM, observer={"state": "live"}, port=port)["operations"]
            self.assertIsNone(ops["clone"]["backend"])

    def test_a_pause_from_the_index_does_not_require_a_second_status_record(self):
        for owner in (replace(TEAM, paused=True), replace(PLUGIN, paused=True)):
            observer = {"state": "live"} if owner.source == edit_owner.OBSERVER else {}
            report = capabilities.describe(owner, observer=observer, port=4910, studio=WINDOW)
            self.assertEqual(edit_owner.standing(None, "main", owner)["code"], "outbound_paused")
            self.assertEqual(capabilities.plan(owner, "clone").code, "outbound_paused")
            for name in ("write", "clone", "sync", "save"):
                self.assertEqual(report["operations"][name], {"backend": None, "code": "outbound_paused"})
            self.assertIsNotNone(report["operations"]["read"]["backend"])

    def test_an_unreadable_observer_record_prevents_studio_mcp_dispatch(self):
        view = edit_owner.View("recovering", why="observer_record_invalid")
        report = capabilities.describe(view, observer={"state": "unknown"}, studio=WINDOW)
        self.assertEqual(report["backends"]["studio"], "observer_record_invalid")
        self.assertEqual(report["operations"]["read"], {"backend": "saved", "check": "check_copy"})

    def test_ambiguous_targets_do_not_override_a_fresh_play_report(self):
        playing = dict(WINDOW, playing=True, targets=["Client", "Client"])
        report = capabilities.describe(PLUGIN, studio=playing)
        self.assertIsNone(report["authority"])
        for name in ("write", "clone", "sync", "save"):
            self.assertEqual(report["operations"][name], {"backend": None, "code": "play"})
        self.assertEqual(report["operations"]["runtime_read"]["code"], "studio_unverified")
        cached = capabilities.describe(PLUGIN, studio=dict(playing, cached_at=123))
        self.assertEqual(cached["operations"]["clone"], {"backend": "plugin"})
        for targets in (["Edit", "Unexpected"], ["Edit", "Client", "Client"]):
            ops = capabilities.describe(edit_owner.View("idle"), studio=dict(WINDOW, targets=targets))["operations"]
            self.assertEqual(ops["clone"]["code"], "studio_unverified")
            self.assertEqual(ops["save"]["code"], "studio_unverified")

    def test_an_unsettled_plugin_edit_precludes_direct_studio_edit_and_save(self):
        info = {"state": "ready", "instance_unsettled": True}
        ops = capabilities.describe(PLUGIN, studio=WINDOW, info=info)["operations"]
        for op in ("live_luau", "save"):
            self.assertEqual(ops[op], {"backend": None, "code": "instance_unsettled"})
        self.assertEqual(ops["read"]["backend"], "plugin")
        self.assertEqual(ops["sync"]["backend"], "plugin")
        self.assertEqual(ops["clone"], {"backend": "plugin"})
        previous = replace(PLUGIN, instance_clone=False)
        ops = capabilities.describe(previous, studio=WINDOW, info=info)["operations"]
        self.assertEqual(ops["clone"], {"backend": None, "code": "instance_unsettled"})

    def test_the_plugin_can_edit_without_a_studio_mcp_launcher(self):
        routes = capabilities.describe(PLUGIN, studio={"launcher": False})
        self.assertNotIn(PLUGIN.identity[0], json.dumps(routes))
        self.assertEqual(routes["authority"], "plugin")
        ops = routes["operations"]
        self.assertEqual(ops["read"], {"backend": "plugin", "fallback": ["saved"]})
        self.assertEqual(ops["write"], {"backend": "plugin", "if_properties": True})
        self.assertEqual(ops["clone"], {"backend": "plugin"})
        self.assertEqual(ops["sync"]["backend"], "plugin")
        for name in ("runtime_read", "live_luau", "save", "scratch"):
            self.assertIsNone(ops[name]["backend"])

    def test_a_cached_window_has_to_be_verified_again(self):
        cached = dict(WINDOW, cached_at=2345)
        routes = capabilities.describe(edit_owner.View("idle"), studio=cached)
        self.assertIsNone(routes["authority"])
        ops = routes["operations"]
        self.assertEqual(ops["write"]["check"], "check_session")
        self.assertEqual(ops["runtime_read"]["check"], "check_session")
        self.assertIsNone(ops["sync"]["backend"])
        playing = dict(WINDOW, playing=True, targets=["Client", "Server"])
        ops = capabilities.describe(edit_owner.View("play"), studio=playing)["operations"]
        self.assertEqual(ops["runtime_read"], {"backend": "studio", "targets": ["Server", "Client"]})
        self.assertEqual(ops["read"]["backend"], "saved")
        for name in ("write", "live_luau", "sync", "save"):
            self.assertEqual(ops[name]["code"], "play")

    def test_a_window_does_not_end_an_observer_handoff(self):
        self.assertIn("instance edits", edit_owner.meanwhile(edit_owner.View("offline", edit_owner.OBSERVER))["blocked"])
        for view in (edit_owner.View("offline", edit_owner.OBSERVER), edit_owner.View("unverified"),
                     edit_owner.View("recovering", why="observer_joining"), edit_owner.View("refreshing")):
            ops = capabilities.describe(view, studio=WINDOW)["operations"]
            self.assertEqual(ops["read"]["backend"], "studio")
            self.assertEqual(ops["write"]["code"], view.lacks()["code"])
            self.assertIsNone(ops["save"]["backend"])
        ops = capabilities.describe(edit_owner.View("idle"), studio=dict(WINDOW, tools=["save_place"]))["operations"]
        self.assertEqual(ops["write"]["code"], "execute_luau_unavailable")
        self.assertEqual(ops["save"]["backend"], "studio")

    def test_a_live_observer_excludes_studio_mcp_even_as_a_read_fallback(self):
        live = {"state": "live", "save_version": True}
        routes = capabilities.describe(TEAM, observer=live, port=4910, studio=WINDOW)
        self.assertEqual(routes["backends"]["studio"], "observer_in_use")
        ops = routes["operations"]
        self.assertEqual(ops["read"], {"backend": "observer", "fallback": ["saved"]})
        self.assertEqual(ops["runtime_read"]["code"], "observer_in_use")
        self.assertEqual(ops["write"]["backend"], "observer")
        self.assertEqual(ops["save"]["backend"], "observer")

    def test_discovering_a_window_while_joining_does_not_enable_execute_luau(self):
        playing = dict(WINDOW, playing=True, targets=["Edit", "Client"])
        for state in ("starting", "joining", "reconnecting"):
            waiting = {"state": state, "join_stage": "waiting_studio"}
            ops = capabilities.describe(edit_owner.View("play"), observer=waiting, studio=playing)["operations"]
            self.assertEqual(ops["read"]["backend"], "saved")
            self.assertEqual(ops["runtime_read"], {"backend": None, "code": "observer_in_use"})
            ops = capabilities.describe(edit_owner.View("idle"), observer=waiting, studio=WINDOW)["operations"]
            for name in ("write", "live_luau", "save"):
                self.assertIsNone(ops[name]["backend"])
        stopped = capabilities.describe(edit_owner.View("play"), observer={"state": "stopped"}, studio=playing)
        self.assertEqual(stopped["operations"]["runtime_read"]["targets"], ["Client"])

    def test_a_window_in_play_can_offer_edit_before_the_bridge_observes_play(self):
        window = dict(WINDOW, playing=True, targets=["Edit", "Client", "Server", "Client"])
        routes = capabilities.describe(PLUGIN, studio=window)
        self.assertIsNone(routes["authority"])
        ops = routes["operations"]
        self.assertEqual(ops["runtime_read"]["targets"], ["Server"])
        self.assertEqual(ops["read"]["backend"], "studio")
        for name in ("write", "live_luau", "sync", "save"):
            self.assertEqual(ops[name]["code"], "play")

    def test_sync_and_the_observer_api_require_different_evidence(self):
        live = {"state": "live", "save_version": True}
        ops = capabilities.describe(TEAM, observer=live)["operations"]
        self.assertEqual(ops["sync"]["backend"], "observer")
        self.assertIsNone(ops["write"]["backend"])
        for read_only in (False, True):
            view = edit_owner.View("ready", edit_owner.OBSERVER, read_only=read_only)
            ops = capabilities.describe(view, observer=live, port=4910)["operations"]
            for name in ("read", "scratch", "live_export"):
                self.assertEqual(ops[name]["backend"], "observer")
            for name in ("write", "clone", "sync", "save", "live_luau", "undo"):
                self.assertEqual(ops[name]["backend"], None if read_only else "observer")
                self.assertNotIn("fallback", ops[name])

    def test_the_observers_paused_heartbeat_blocks_undo_and_code_but_not_an_export(self):
        report = capabilities.describe(TEAM, observer={"state": "live", "save_version": True}, port=4910,
                                       info={"state": "ready", "outbound_paused": True})
        ops = report["operations"]
        for name in ("read", "scratch", "live_export"):
            self.assertEqual(ops[name]["backend"], "observer")
        for name in ("write", "clone", "live_luau", "sync", "save", "undo"):
            self.assertEqual(ops[name], {"backend": None, "code": "outbound_paused"})

    def test_offline_reads_are_not_a_synced_editor(self):
        view = edit_owner.View("recovering", edit_owner.OBSERVER, why="bridge_unreachable")
        for offline in (True, False, 1):
            live = {"state": "live", "offline_reads": offline, "bridge_error": "offline"}
            routes = capabilities.describe(view, observer=live, port=4910, studio={"launcher": False})
            self.assertIsNone(routes["authority"])
            ops = routes["operations"]
            self.assertEqual(ops["read"]["backend"], "observer" if offline is True else "saved")
            self.assertEqual(ops["scratch"]["backend"], "observer" if offline is True else None)
            for name in ("write", "live_luau", "sync", "save", "undo", "live_export"):
                self.assertIsNone(ops[name]["backend"])

    def test_neither_a_file_nor_local_play_is_the_live_place(self):
        idle = edit_owner.View("idle")
        tools = {"play_test": {"available": True}, "rbx_query": {"available": False}}
        routes = capabilities.describe(idle, binaries=tools, studio={"launcher": False})
        self.assertEqual(routes["backends"]["play_test"], "installed")
        self.assertIsNone(routes["authority"])
        self.assertTrue(all(item["backend"] is None for item in routes["operations"].values()))

    def test_sync_and_lifecycle_barriers_remain_visible_with_a_ready_inventory(self):
        for arguments, code in ((dict(info={}), "bridge_unreachable"),
                                (dict(lifecycle={"unconfirmed_receipt": True}), "receipt_unconfirmed"),
                                (dict(lifecycle={"active": True}), "studio_operation"),
                                (dict(info={"state": "ready", "outbound_paused": True}), "outbound_paused")):
            with self.subTest(code=code):
                ops = capabilities.describe(PLUGIN, studio=WINDOW, **arguments)["operations"]
                self.assertIsNotNone(ops["read"]["backend"])
                for name in ("write", "clone", "sync", "save"):
                    self.assertEqual(ops[name], {"backend": None, "code": code})
