"""The same routing decision in status and at dispatch, without Studio or a network."""

import json
import unittest

import test_sw160_bridge as fixtures
from studioworkflow import capabilities, edit_owner


PLUGIN = edit_owner.View("ready", edit_owner.PLUGIN, ("plugin-unpublished", 3), instances=True)
TEAM = edit_owner.View("ready", edit_owner.OBSERVER, ("observer-unpublished", 1))
WINDOW = {"studio_id": "window", "playing": False, "targets": ["Edit"], "tools": ["execute_luau", "save_place"]}


class Negotiation(fixtures.PluginCase):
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


class LocalEvidence(unittest.TestCase):
    def test_an_unsettled_plugin_edit_precludes_direct_studio_edit_and_save(self):
        info = {"state": "ready", "instance_unsettled": True}
        ops = capabilities.describe(PLUGIN, studio=WINDOW, info=info)["operations"]
        for op in ("live_luau", "save"):
            self.assertEqual(ops[op], {"backend": None, "code": "instance_unsettled"})
        self.assertEqual(ops["read"]["backend"], "plugin")
        self.assertEqual(ops["sync"]["backend"], "plugin")

    def test_the_plugin_can_edit_without_a_studio_mcp_launcher(self):
        routes = capabilities.describe(PLUGIN, studio={"launcher": False})
        self.assertNotIn(PLUGIN.identity[0], json.dumps(routes))
        self.assertEqual(routes["authority"], "plugin")
        ops = routes["operations"]
        self.assertEqual(ops["read"], {"backend": "plugin", "fallback": ["saved"]})
        self.assertEqual(ops["write"], {"backend": "plugin", "if_properties": True})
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
            for name in ("write", "sync", "save", "live_luau", "undo"):
                self.assertEqual(ops[name]["backend"], None if read_only else "observer")
                self.assertNotIn("fallback", ops[name])

    def test_the_observers_paused_heartbeat_blocks_undo_and_code_but_not_an_export(self):
        report = capabilities.describe(TEAM, observer={"state": "live", "save_version": True}, port=4910,
                                       info={"state": "ready", "outbound_paused": True})
        ops = report["operations"]
        for name in ("read", "scratch", "live_export"):
            self.assertEqual(ops[name]["backend"], "observer")
        for name in ("write", "live_luau", "sync", "save", "undo"):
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
                for name in ("write", "sync", "save"):
                    self.assertEqual(ops[name], {"backend": None, "code": code})
