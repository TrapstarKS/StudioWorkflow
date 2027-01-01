"""Two games open at once. Synthetic clocks, process identities and windows; no Studio and no observer."""

import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_sw160_bridge as fixtures
import test_sw161_close_resume as resume
from studioworkflow import bridge, bridge_ports, bridge_recovery as recovery, mcp, studio, studio_registry
from studioworkflow.bridge import digest


STUDIO = "RobloxStudioBeta.exe"


class RegistryCase(fixtures.PluginCase):
    """Each plugin session calls from the Studio process in self.clients."""

    def setUp(self):
        super().setUp()
        self.use_registry()

    def use_registry(self):
        self.registry = Path(self.enterContext(tempfile.TemporaryDirectory())) / "studios"
        self.enterContext(patch.dict(os.environ, {"STUDIOWORKFLOW_STUDIO_REGISTRY": str(self.registry)}))
        self.clients = {}

    def post(self, route, **fields):
        payload = dict(place_id=1, session=self.session, epoch=2, mode="Edit", protocol_version=3,
                       request_id=str(next(self.requests))) | fields
        client = self.clients.get(self.session) if route in ("/snapshot/start", "/heartbeat") else None
        return self.ws.receive(route, payload, client)

    def row(self):
        with self.ws.connect() as connection:
            return dict(connection.execute("SELECT * FROM sessions WHERE place='main'").fetchone())


class ClientLookup(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(bridge_ports, "os", SimpleNamespace(name="nt")))
        self.rows = self.enterContext(patch.object(bridge_ports, "_loopback_rows"))
        self.identity = self.enterContext(patch.object(mcp, "process_identity", return_value=(STUDIO, 12.5)))

    def test_only_the_socket_between_both_ports_names_the_process(self):
        self.rows.return_value = [(8647, 0, 5), (50001, 8647, 17), (8647, 50001, 5), (50001, 9000, 18), (50002, 8647, 19)]
        self.assertEqual(bridge_ports.studio_client(50001, 8647), (17, 12.5, STUDIO))
        self.identity.assert_called_once_with(17)

    def test_no_guess_without_one_verified_studio(self):
        for rows in ([], [(50001, 8647, 0)], [(50001, 8647, 17), (50001, 8647, 18)]):
            self.rows.return_value = rows
            self.assertIsNone(bridge_ports.studio_client(50001, 8647))
        self.identity.assert_not_called()
        self.rows.return_value = [(50001, 8647, 17)]
        for identity in (None, (None, None), (STUDIO, None), ("python.exe", 12.5)):
            self.identity.return_value = identity
            self.assertIsNone(bridge_ports.studio_client(50001, 8647))
        self.rows.side_effect = OSError()
        self.assertIsNone(bridge_ports.studio_client(50001, 8647))


class ProcessBinding(RegistryCase):
    def test_only_the_connection_names_the_process(self):
        self.snapshot(client_pid=99, pid=99)
        self.assertIsNone(self.row()["client_pid"])
        self.assertNotIn("studio_process", self.info())
        self.clients["plugin-a"] = 17, 12.5, STUDIO
        self.snapshot()
        self.assertEqual((self.row()["client_pid"], self.row()["client_started"], self.row()["client_name"]),
                         (17, 12.5, STUDIO))
        self.assertEqual(self.info()["studio_process"], {"pid": 17, "started": 12.5})

    def test_a_failed_lookup_keeps_the_same_session_and_a_new_one_starts_clean(self):
        self.clients["plugin-a"] = 17, 12.5, STUDIO
        self.snapshot()
        self.clients.clear()
        self.snapshot()
        self.assertEqual(self.row()["client_pid"], 17)
        self.post("/disconnect")
        self.session = "plugin-b"
        self.snapshot()
        self.assertIsNone(self.row()["client_pid"])

    def test_lookup_runs_on_every_snapshot_and_once_per_session_otherwise(self):
        payload = dict(place_id=1, session="plugin-a", protocol_version=3)
        with patch.object(bridge_ports, "studio_client", return_value=(17, 12.5, STUDIO)) as lookup:
            for endpoint, changes in (("/changes", {}), ("/snapshot/start", {"session": "tc2a1234-s1"}),
                                      ("/heartbeat", {"protocol_version": 1}), ("/heartbeat", {"place_id": 77})):
                self.assertIsNone(self.ws.resolve_client(endpoint, payload | changes, 50001, 8647))
            lookup.assert_not_called()
            self.assertEqual(self.ws.resolve_client("/heartbeat", payload, 50001, 8647), (17, 12.5, STUDIO))
            self.clients["plugin-a"] = 17, 12.5, STUDIO
            self.snapshot()
            self.assertIsNone(self.ws.resolve_client("/heartbeat", payload, 50001, 8647))
            self.assertIsNotNone(self.ws.resolve_client("/snapshot/start", payload, 50001, 8647))
        self.assertEqual(lookup.call_count, 2)

    def test_a_lookup_that_failed_at_the_start_is_tried_again_less_and_less_often(self):
        payload = dict(place_id=1, session="plugin-a", protocol_version=3)
        self.clock = 100.0
        self.enterContext(patch.object(bridge, "time", SimpleNamespace(
            monotonic=lambda: self.clock, time=time.time, sleep=time.sleep)))
        self.snapshot()  # the first lookup found nothing
        with patch.object(bridge_ports, "studio_client", return_value=None) as lookup:
            for second in range(60):
                self.clock = 100.0 + second
                client = self.ws.resolve_client("/heartbeat", payload, 50001, 8647)
                self.ws._track_studio("/heartbeat", payload, client)
            self.assertLess(lookup.call_count, 8)
            self.assertGreater(lookup.call_count, 3)
            lookup.return_value = 17, 12.5, STUDIO
            self.clock += 61
            self.clients["plugin-a"] = self.ws.resolve_client("/heartbeat", payload, 50001, 8647)
        self.post("/heartbeat")
        self.assertEqual(self.row()["client_pid"], 17)
        self.assertIsNone(self.ws.resolve_client("/heartbeat", payload, 50001, 8647))

    def test_a_restarted_bridge_learns_the_process_from_the_next_heartbeat(self):
        self.snapshot()
        self.assertIsNone(self.row()["client_pid"])
        self.clients["plugin-a"] = 17, 12.5, STUDIO
        self.post("/heartbeat")
        self.assertEqual(self.row()["client_pid"], 17)
        self.assertEqual(studio_registry.place_of(17, 12.5), 1)

    def test_a_crashed_studio_releases_the_place_at_once_and_a_live_one_does_not(self):
        self.clients.update({"plugin-a": (17, 12.5, STUDIO), "plugin-b": (18, 90.0, STUDIO)})
        self.snapshot()
        self.session = "plugin-b"
        with patch.object(recovery, "_identity") as identity:
            for state in ((STUDIO, 12.5), (None, None)):
                identity.return_value = state
                with self.subTest(state=state), self.assertRaisesRegex(ValueError, "already active"):
                    self.snapshot()
            identity.side_effect = OSError()
            with self.assertRaisesRegex(ValueError, "already active"):
                self.snapshot()
            identity.side_effect = None
            identity.return_value = "other.exe", 80.0
            self.snapshot()
        self.assertEqual((self.info()["state"], self.row()["client_pid"]), ("ready", 18))


class Registry(RegistryCase):
    def test_the_bridge_reports_and_withdraws_its_own_studio(self):
        self.clients["plugin-a"] = 17, 12.5, STUDIO
        self.snapshot()
        self.assertEqual(studio_registry.place_of(17, 12.5), 1)
        self.assertIsNone(studio_registry.place_of(17, 13.5))
        self.assertIsNone(studio_registry.place_of(18, 12.5))
        self.post("/disconnect")
        self.assertIsNone(studio_registry.place_of(17, 12.5))

    def test_silence_or_a_damaged_entry_proves_nothing(self):
        studio_registry.announce(17, 12.5, 2)
        path, = self.registry.iterdir()
        old = time.time() - studio_registry.FRESH_SECONDS - 1
        os.utime(path, (old, old))
        self.assertIsNone(studio_registry.place_of(17, 12.5))
        studio_registry.refresh(17, 12.5)
        self.assertEqual(studio_registry.place_of(17, 12.5), 2)
        for content in ("", "[]", "{", json.dumps({"pid": 17, "started": 12.5, "place_id": True}),
                        json.dumps({"pid": 18, "started": 12.5, "place_id": 2}), " " * 2000):
            path.write_text(content)
            with self.subTest(content=content[:20]):
                self.assertIsNone(studio_registry.place_of(17, 12.5))

    def test_an_unwritable_registry_never_fails_the_request(self):
        self.clients["plugin-a"] = 17, 12.5, STUDIO
        with patch.object(studio_registry, "announce", side_effect=OSError()):
            self.snapshot()
        self.assertEqual(self.info()["state"], "ready")


class TwoStudios(resume.ResumeCase):
    use_registry = RegistryCase.use_registry
    post = RegistryCase.post

    def setUp(self):
        self.clients = {}
        super().setUp()
        self.use_registry()
        self.titles, self.launched = {}, {}
        self.enterContext(patch.object(recovery, "_titles", side_effect=lambda pids: {
            pid: self.titles.get(pid, []) for pid in pids}))
        self.enterContext(patch.object(recovery, "_launch_places", side_effect=lambda pid: self.launched.get(pid, set())))

    def open(self, session="plugin-a", pid=17, offset=0):
        """Studio opens this place and its plugin sends a complete inventory."""
        started = self.now + offset - 2
        self.images[pid] = STUDIO, started
        self.studios.return_value = self.studios.return_value | {pid}
        self.titles[pid] = ["Main - Roblox Studio"]
        self.clients[session] = pid, started, STUDIO
        self.at(offset)
        self.session = session
        self.snapshot()
        self.tick(offset)

    def other(self, pid=18, place=2):
        self.images[pid] = STUDIO, self.now - 100
        self.studios.return_value = self.studios.return_value | {pid}
        if place:
            self.titles[pid] = ["Other - Roblox Studio"]
            studio_registry.announce(pid, self.now - 100, place)

    def quit(self, pid=17):
        self.images.pop(pid)
        self.studios.return_value = self.studios.return_value - {pid}

    def reconnect(self):
        return self.ws.reconnect_status["main"]

    def seen(self):
        """What the observer reads right before it joins."""
        return self.info()["auto_reconnect"]

    def game(self):
        self.previous()
        self.terminal()
        self.open()
        self.assertEqual(self.reconnect()["state"], "monitoring")

    def test_closing_one_game_rejoins_it_while_the_other_stays_open(self):
        self.other()
        self.game()
        self.post("/disconnect", unloaded=True)
        self.quit()
        self.tick(0.1)
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0], ["verified", "--root", str(self.ws.root), "--place", "main"])
        seen = self.seen()
        self.assertEqual((seen["state"], seen["studio_elsewhere"]), ("joining", True))
        self.assertEqual((seen["observer_pid"], seen["studios_checked_at"]), (self.child.pid, self.now + 0.1))
        self.assertNotIn("Main", json.dumps(seen))

    def rejoin(self):
        """This game closes while the other stays open, and the observer has started but not joined yet."""
        self.other()
        self.game()
        self.post("/disconnect")
        self.quit()
        self.tick(0.1)
        self.spawn.assert_called_once()
        self.assertIs(self.seen()["studio_elsewhere"], True)

    def test_a_studio_that_opens_after_the_start_takes_the_exemption_back(self):
        for place in (None, 2):
            with self.subTest(place=place):
                self.setUp()
                self.rejoin()
                self.other(19, place)
                self.titles[19] = []  # still loading, so nobody can say where it is
                self.at(0.5)
                self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_a_studio_that_opens_during_the_look_takes_the_exemption_back(self):
        self.rejoin()
        self.studios.side_effect = [{18}, {18, 19}]
        self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_the_other_studio_changing_place_takes_the_exemption_back(self):
        self.rejoin()
        for titles in (["Roblox Studio"], ["Main - Roblox Studio"]):
            with self.subTest(titles=titles):
                self.titles[18] = titles
                self.assertIs(self.seen()["studio_elsewhere"], False)
        self.titles[18] = ["Other - Roblox Studio"]
        self.assertIs(self.seen()["studio_elsewhere"], True)
        studio_registry.withdraw(18, self.now - 100)
        self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_no_open_studio_exempts_nothing(self):
        self.game()
        self.post("/disconnect")
        self.quit()
        self.tick(0.1)
        self.spawn.assert_called_once()
        self.assertIs(self.seen()["studio_elsewhere"], False)
        self.other(place=1)
        self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_a_process_list_that_fails_exempts_nothing(self):
        self.rejoin()
        self.studios.side_effect = OSError
        self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_a_guess_about_the_other_studio_leaves_the_observer_its_own_check(self):
        for launched, titles in (({2}, ["Other - Roblox Studio"]), ({2}, [])):
            with self.subTest(titles=titles):
                self.setUp()
                self.game()
                self.other(place=None)
                self.launched[18], self.titles[18] = launched, titles
                self.post("/disconnect")
                self.quit()
                self.tick(0.1)
                self.spawn.assert_called_once()
                self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_a_report_the_window_contradicts_is_not_proof(self):
        self.other()
        self.titles[18] = ["Main - Roblox Studio"]
        self.game()
        self.post("/disconnect")
        self.quit()
        self.tick(0.1)
        self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_a_request_in_flight_postpones_the_start_and_keeps_the_place(self):
        self.game()
        self.post("/disconnect")
        self.quit()
        start = self.recovery._start

        def late(*arguments, **options):
            self.ws.active_requests.add(("main", "plugin-b", 0, "1"))
            return start(*arguments, **options)
        with patch.object(self.recovery, "_start", side_effect=late):
            self.tick(0.1)
        self.spawn.assert_not_called()
        self.assertIn("main", self.recovery.bound)
        self.ws.active_requests.clear()
        self.tick(10)
        self.spawn.assert_called_once()

    def test_the_other_game_opening_and_closing_changes_nothing_here(self):
        self.game()
        self.other()
        self.at(1)
        self.post("/heartbeat")
        self.tick(1)
        self.quit(18)
        self.tick(2)
        self.assertEqual(self.reconnect()["state"], "monitoring")
        self.assertIn("main", self.recovery.bound)
        self.spawn.assert_not_called()

    def test_an_unidentified_studio_delays_the_rejoin_and_never_cancels_it(self):
        self.game()
        self.other(place=None)
        self.post("/disconnect")
        self.quit()
        self.tick(0.1)
        self.assertEqual((self.reconnect()["state"], self.reconnect()["reason"]),
                         ("waiting_other_studio", "unidentified_studio"))
        self.tick(30)
        self.spawn.assert_not_called()
        studio_registry.announce(18, self.now - 100, 2)
        self.tick(61)
        self.spawn.assert_called_once()

    def assert_identification_stopped(self):
        self.assertEqual((self.reconnect()["state"], self.reconnect()["reason"]),
                         ("unverified", "studio_identification_timeout"))
        self.assertNotIn("next_check_monotonic", self.reconnect())
        self.assertNotIn("main", self.recovery.bound)
        self.assertEqual(self.recovery.dropped["main"], "plugin-a")
        self.spawn.assert_not_called()

    def restart_recovery(self):
        self.ws.reconnect_status.clear()
        self.recovery = recovery.Recovery(self.ws)

    def test_a_bridge_restart_cannot_extend_or_rearm_an_unknown_studio(self):
        self.game()
        self.other(place=None)
        self.launched[18] = {1}
        self.post("/disconnect")
        self.quit()
        self.tick(1)
        self.assertEqual(self.reconnect()["reason"], "unidentified_studio")
        with patch.object(recovery, "_leases", return_value=[(None, None, None, {})]), \
                patch.object(mcp, "process_matches", return_value=True):
            self.restart_recovery()
            self.tick(89)
            self.assertEqual(self.recovery.bound["main"].identify_by, 101 + recovery.IDENTIFY_SECONDS)
            self.tick(91)
            self.assert_identification_stopped()
            self.quit(18)
            self.restart_recovery()
            self.tick(200)
            self.assert_identification_stopped()
            self.open("plugin-b", 19, 201)
            self.assertEqual(self.recovery.bound["main"].session, "plugin-b")

    def test_an_unknown_window_and_an_unreadable_pid_share_one_deadline(self):
        self.game()
        self.other(place=None)
        self.launched[18] = {1}
        self.post("/disconnect")
        self.quit()
        self.tick(1)
        self.assertEqual(self.reconnect()["reason"], "unidentified_studio")
        self.images[18] = STUDIO, None
        self.tick(recovery.IDENTIFY_SECONDS)
        self.assertEqual(self.reconnect()["reason"], "unreadable_studio")
        self.assertEqual(self.reconnect()["next_check_monotonic"], 101 + recovery.IDENTIFY_SECONDS)
        self.tick(1 + recovery.IDENTIFY_SECONDS)
        self.assert_identification_stopped()
        self.quit(18)
        self.tick(200)
        self.assert_identification_stopped()
        self.open("plugin-b", 19, 201)
        self.assertEqual(self.recovery.bound["main"].session, "plugin-b")

    def test_the_original_studio_on_its_start_page_does_not_wait_forever(self):
        self.game()
        self.post("/disconnect", unloaded=True)
        self.titles[17] = ["Roblox Studio"]
        self.tick(1)
        self.assertEqual(self.reconnect()["reason"], "studio_running")
        self.tick(1 + recovery.IDENTIFY_SECONDS)
        self.assert_identification_stopped()
        self.quit()
        self.tick(200)
        self.spawn.assert_not_called()

    def test_unreadable_process_list_does_not_restart_the_clock(self):
        self.game()
        self.post("/disconnect")
        self.quit()
        self.studios.side_effect = OSError
        self.tick(1)
        self.assertEqual(self.reconnect()["reason"], "unreadable_studio")
        self.tick(30)
        self.studios.side_effect = None
        self.tick(1 + recovery.IDENTIFY_SECONDS)
        self.assert_identification_stopped()

    def test_a_new_heartbeat_clears_a_pending_identification_deadline(self):
        self.game()
        original = self.images[17]
        self.images[17] = STUDIO, None
        self.tick(4)
        self.assertEqual(self.reconnect()["reason"], "unreadable_studio")
        self.images[17] = original
        self.at(5)
        self.post("/heartbeat")
        self.tick(5)
        self.assertEqual(self.reconnect()["state"], "monitoring")
        self.assertIsNone(self.recovery.bound["main"].identify_by)
        self.quit()
        self.tick(5 + recovery.IDENTIFY_SECONDS)
        self.spawn.assert_called_once()

    def test_the_same_place_in_the_other_studio_blocks_the_rejoin(self):
        self.game()
        self.other(place=1)
        self.post("/disconnect")
        self.quit()
        for offset in (0.1, 100, 700):
            self.tick(offset)
            self.assertEqual(self.reconnect()["reason"], "place_open_in_another_studio")
        self.spawn.assert_not_called()

    def test_window_and_launch_evidence_for_a_game_without_a_bridge(self):
        cases = (([], None, False), ([], {1}, False), ([], {2}, True), (["Roblox Studio"], {2, 1}, False),
                 (["Main - Roblox Studio"], {2}, False), (["Other - Roblox Studio"], {1}, False),
                 (["Other - Roblox Studio"], {2}, True), (["Other - Roblox Studio"], None, True))
        for titles, launched, expected in cases:
            with self.subTest(titles=titles, launched=launched):
                self.assertIs(recovery._elsewhere(titles, launched, 1, "Main - Roblox Studio"), expected)
        for launched in (set(), {2}):
            self.assertIsNone(recovery._elsewhere(["Roblox Studio"], launched, 1, "Main - Roblox Studio"))
        self.assertFalse(recovery._elsewhere(["Other - Roblox Studio"], {2}, 1, None))

    def test_a_start_page_requires_new_evidence_even_after_a_minute(self):
        self.game()
        self.other(place=None)
        self.titles[18] = ["Roblox Studio"]
        self.post("/disconnect")
        self.quit()
        self.tick(0.1)
        self.assertEqual(self.reconnect()["reason"], "unidentified_studio")
        self.tick(61)
        self.assertEqual(self.reconnect()["reason"], "unidentified_studio")
        self.spawn.assert_not_called()
        studio_registry.announce(18, self.now - 100, 2)
        self.tick(80)
        self.spawn.assert_called_once()
        self.assertIs(self.seen()["studio_elsewhere"], False)

    def test_a_crash_is_noticed_by_its_process_and_frees_the_session(self):
        self.other()
        self.game()
        self.quit()
        self.tick(1)
        self.spawn.assert_not_called()
        self.tick(4)
        self.spawn.assert_called_once()
        self.session = "tc2b1234-s1"
        self.at(5)
        self.post("/snapshot/start", snapshot_id="new", count=0)

    def test_a_reused_pid_counts_as_an_exit(self):
        self.game()
        self.post("/disconnect")
        self.images[17] = "notepad.exe", self.now + 1
        self.studios.return_value = set()
        self.tick(2)
        self.spawn.assert_called_once()

    def test_a_studio_that_said_goodbye_and_still_runs_is_waited_for(self):
        self.game()
        self.post("/disconnect")
        for offset in (0.1, 30, 900):
            self.tick(offset)
            self.assertEqual((self.reconnect()["state"], self.reconnect()["reason"]), ("verifying_exit", "studio_running"))
        self.spawn.assert_not_called()
        self.quit()
        self.tick(901)
        self.spawn.assert_called_once()

    def test_a_managed_close_is_left_to_the_command_that_asked_for_it(self):
        self.game()
        self.post("/disconnect")
        self.quit()
        bridge.closed_marker(self.ws.state, "main").write_text(str(self.now + 0.05))
        self.tick(0.1)
        self.tick(100)
        self.assertEqual(self.reconnect()["state"], "managed_close")
        self.spawn.assert_not_called()

    def test_reopening_during_the_rejoin_does_not_end_recovery(self):
        self.other()
        self.game()
        self.post("/disconnect")
        self.quit()
        self.images[self.child.pid] = self.tc["exe"], self.now + 0.1
        self.tick(0.1)
        self.assertEqual(mcp.observer_launch(self.ws, "main")["pid"], self.child.pid)
        self.open("plugin-b", 19, 1)
        self.status(pid=43, session="tc2b1234-s0", started=self.now + 0.2, state="studio-open",
                    exit_reason="studio_open", exit_code=4, ended=self.now + 1)
        self.child.returncode = self.child.poll.return_value = 4
        self.images.pop(self.child.pid)
        self.tick(1.5)
        self.assertEqual(self.recovery.bound["main"].session, "plugin-b")
        self.at(2)
        self.post("/disconnect")
        self.quit(19)
        self.tick(2.5)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertFalse((self.ws.state / "tc-main.launch.json").exists())

    def test_an_observer_that_left_in_doubt_ends_the_attempt_and_not_the_next_one(self):
        self.game()
        self.post("/disconnect")
        self.quit()
        self.tick(0.1)
        self.spawn.assert_called_once()
        self.status(pid=43, session="tc2b1234-s0", started=self.now + 0.2, state="exited",
                    exit_reason="studio_unidentified", exit_code=5, ended=self.now + 1)
        self.child.returncode = self.child.poll.return_value = 5
        for offset in (1.5, 60):
            self.tick(offset)
            self.assertEqual((self.reconnect()["state"], self.reconnect()["reason"], self.reconnect()["exit_code"]),
                             ("unverified", "studio_identification_timeout", 5))
        self.spawn.assert_called_once()
        self.open("plugin-b", 19, 61)
        self.tick(61.5)
        self.assertEqual(self.recovery.bound["main"].session, "plugin-b")
        self.at(62)
        self.post("/disconnect")
        self.quit(19)
        self.tick(62.5)
        self.assertEqual(self.spawn.call_count, 2)

    def test_leaving_in_doubt_is_not_a_handoff_to_a_studio_nobody_bound(self):
        record = dict(state="exited", exit_reason="studio_unidentified", exit_code=5, started=1, ended=2)
        with self.assertRaises(ValueError):
            recovery._terminal(record)

    def unidentified_child(self):
        self.game()
        self.post("/disconnect")
        self.quit()
        self.tick(0.1)
        self.spawn.assert_called_once()
        child = dict(pid=43, session="tc2b1234-s0", epoch=0, started=self.now + 0.2, state="exited",
                     exit_reason="studio_unidentified", exit_code=5, ended=self.now + 1)
        self.status(**child)
        self.child.returncode = self.child.poll.return_value = 5
        self.tick(1.5)
        self.restart_recovery()
        self.tick(60)
        self.assertEqual(self.reconnect()["exit_code"], 5)
        self.assertEqual(self.reconnect()["reason"], "studio_identification_timeout")
        self.spawn.assert_called_once()
        self.open("plugin-b", 19, 61)
        self.at(62)
        self.post("/disconnect")
        self.quit(19)
        return child

    def test_restart_keeps_the_child_for_a_new_verified_plugin_only(self):
        with patch.object(recovery, "_leases", return_value=[(None, None, None, {})]), \
                patch.object(mcp, "process_matches", return_value=True):
            self.unidentified_child()
            self.tick(62.5)
            self.assertEqual(self.spawn.call_count, 2)

    def test_restart_does_not_mistake_a_reused_pid_for_the_child(self):
        child = self.unidentified_child()
        self.status(**(child | dict(session="tc2b5678-s0", started=self.now + 2, ended=self.now + 3)))
        self.tick(62.5)
        self.assertEqual(self.reconnect()["reason"], "no_previous_observer")
        self.spawn.assert_called_once()

    def test_an_observer_that_is_not_ours_and_never_joined_is_not_continued(self):
        self.game()
        self.status(pid=44, session="tc2c1234-s0", state="studio-open", exit_reason="studio_open", exit_code=4,
                    ended=self.now)
        self.post("/disconnect")
        self.quit()
        self.tick(1)
        self.tick(100)
        self.assertEqual(self.reconnect()["reason"], "no_previous_observer")
        self.spawn.assert_not_called()

    def test_without_a_known_process_two_studios_are_still_refused(self):
        self.previous()
        self.terminal()
        self.images[17] = STUDIO, self.now - 2
        self.studios.return_value = {17, 18}
        self.session = "plugin-a"
        self.at(0)
        self.snapshot()
        self.tick(0)
        self.assertEqual(self.reconnect()["reason"], "ambiguous_studio")


class StoredEdits(fixtures.PluginCase):
    """An apply made with no editor is stored, then sent once with the base it was written against."""

    def setUp(self):
        super().setUp()
        self.snapshot(self.record())
        self.post("/disconnect")

    def store(self, source="return 2\n"):
        self.local(source)
        return self.ws.defer_apply("main", self.path)

    def reopen(self, source="return 1\n", session="plugin-b"):
        self.session = session
        self.snapshot(self.record(source))

    def operations(self):
        with self.ws.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM operations ORDER BY created")]

    def test_reopening_studio_delivers_the_edit_once(self):
        result = self.store()
        self.assertEqual((result["state"], result["base_sha256"]), ("waiting_for_editor", digest("return 1\n")))
        self.assertEqual((self.info()["waiting_edits"], self.info()["waiting_edit_paths"]), (1, [self.path]))
        self.assertEqual(self.ws.deliver_deferred(), set())
        self.assertEqual(self.operations(), [])
        self.reopen()
        self.assertEqual(self.ws.deliver_deferred(), {"main"})
        self.assertEqual(self.ws.deliver_deferred(), set())
        job, = self.post("/heartbeat")["operations"]
        self.assertEqual((job["source"], self.ws.deliver_deferred()), ("return 2\n", set()))
        self.post("/changes", scripts=[self.record("return 2\n")])
        self.ws.deliver_deferred()
        self.assertEqual(self.ws.deferred("main"), [])
        self.assertNotIn("waiting_edits", self.info())
        self.assertEqual(len(self.operations()), 1)

    def test_an_edit_made_in_studio_meanwhile_becomes_a_conflict(self):
        self.store()
        self.reopen("return 'studio'\n")
        for _ in range(2):
            self.assertEqual(self.ws.deliver_deferred(), set())
        self.assertEqual(self.operations(), [])
        self.assertEqual(self.ws.deferred("main")[0]["state"], "conflict")
        self.assertEqual(self.info()["sync_issues"][0]["path"], self.path)
        self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 2\n")
        self.ws.rebase("main", self.path, keep="local")
        self.assertEqual(self.ws.deferred("main"), [])
        self.assertEqual(self.ws.queue_apply("main", self.path)["state"], "queued")

    def test_a_newer_edit_replaces_the_stored_one(self):
        self.store()
        self.store("return 3\n")
        self.reopen()
        self.ws.deliver_deferred()
        self.assertEqual([row["source"] for row in self.operations()], ["return 3\n"])

    def test_reverting_the_file_forgets_the_edit(self):
        self.store()
        self.assertEqual(self.store("return 1\n")["state"], "no_local_change")
        self.assertEqual(self.ws.deferred("main"), [])

    def test_an_old_uncertain_write_does_not_turn_an_unchanged_file_into_an_edit(self):
        self.store()
        self.reopen()
        self.ws.deliver_deferred()
        self.post("/heartbeat")
        self.post("/disconnect")
        self.reopen(session="plugin-c")
        self.post("/disconnect")
        self.assertEqual([row["state"] for row in self.operations()], ["uncertain"])
        self.assertEqual(self.store("return 1\n")["state"], "no_local_change")

    def lose_the_echo(self):
        """Studio takes a write and closes before the bridge sees it."""
        self.reopen()
        self.local("return 2\n")
        operation = self.ws.queue_apply("main", self.path)["id"]
        self.post("/heartbeat")
        self.post("/disconnect")
        self.assertEqual(self.ws.operation(operation)["state"], "uncertain")
        return operation

    def test_an_undo_made_with_studio_closed_survives_the_write_it_undoes(self):
        for stored in (False, True):
            with self.subTest(stored=stored):
                self.setUp()
                operation = self.lose_the_echo()
                self.local("return 1\n")
                if stored:
                    self.assertEqual(self.ws.defer_apply("main", self.path)["state"], "waiting_for_editor")
                self.reopen("return 2\n", session="plugin-c")
                self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 1\n")
                self.assertEqual(self.ws.operation(operation)["state"], "superseded")
                if stored:
                    self.assertEqual(self.ws.deliver_deferred(), {"main"})
                else:
                    self.ws.queue_apply("main", self.path)
                job, = self.post("/heartbeat")["operations"]
                self.assertEqual((job["baseline"], job["source"]), ("return 2\n", "return 1\n"))

    def test_an_edit_over_shared_source_still_conflicts_after_a_reconnect(self):
        self.reopen()
        self.ws.queue_apply("main", self.path, source="return 'shared'\n")
        self.post("/heartbeat")
        self.post("/disconnect")
        self.local("return 'mine'\n")
        self.reopen("return 'shared'\n", session="plugin-c")
        self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 'mine'\n")
        with self.assertRaises(ValueError):
            self.ws.queue_apply("main", self.path)
        self.assertEqual(self.post("/heartbeat")["operations"], [])

    def test_a_file_changed_after_the_command_is_not_sent_in_its_name(self):
        for auto_sync in (False, True):
            with self.subTest(auto_sync=auto_sync):
                self.setUp()
                self.ws.config.update(auto_sync=auto_sync)
                self.store()
                self.local("return 'unfinished'\n")
                self.reopen()
                self.assertEqual(self.ws.deliver_deferred(), set())
                self.assertEqual(self.operations(), [])
                if auto_sync:  # it follows the newer file itself
                    self.assertEqual(self.ws.deferred("main"), [])
                else:
                    stored, = self.ws.deferred("main")
                    self.assertEqual(stored["state"], "conflict")
                    self.assertIn("apply it again", stored["detail"])

    def test_an_uncertain_write_is_never_sent_again(self):
        self.store()
        self.reopen()
        self.ws.deliver_deferred()
        self.post("/heartbeat")
        with self.ws.connect() as connection:
            connection.execute("UPDATE operations SET state='uncertain'")
        for _ in range(3):
            self.assertEqual(self.ws.deliver_deferred(), set())
        self.assertEqual([row["state"] for row in self.operations()], ["uncertain"])

    def test_only_a_refusal_that_wrote_nothing_is_tried_again(self):
        for result, sent in (({"write_attempted": False, "code": "play_mode"}, 2),
                             ({"write_attempted": True, "code": "play_mode", "error": "no"}, 1),
                             ({"write_attempted": False, "code": "source_changed", "error": "no"}, 1)):
            with self.subTest(result=result):
                with self.ws.connect() as connection:
                    for table in ("operations", "deferred_edits"):
                        connection.execute(f"DELETE FROM {table}")
                    connection.execute("UPDATE sessions SET heartbeat=0")
                self.store()
                self.reopen(session=f"plugin-{result['code']}-{result['write_attempted']}")
                self.ws.deliver_deferred()
                with self.ws.connect() as connection:
                    connection.execute("UPDATE operations SET state='rejected',result=?", (json.dumps(result),))
                self.ws.deliver_deferred()
                self.assertEqual(len(self.operations()), sent)

    def intercept(self, meanwhile):
        """Runs `meanwhile` between reading the stored edit and the transaction that would queue it."""
        queue = self.ws.queue_apply

        def late(*arguments, **options):
            meanwhile()
            return queue(*arguments, **options)
        with patch.object(self.ws, "queue_apply", side_effect=late):
            return self.ws.deliver_deferred()

    def test_an_edit_dropped_while_it_was_being_sent_is_not_queued(self):
        self.store()
        self.reopen()
        self.assertEqual(self.intercept(lambda: self.ws.drop_deferred("main", self.path)), set())
        self.assertEqual(self.operations(), [])

    def test_a_dropped_edit_that_was_already_queued_does_not_leave(self):
        self.store()
        self.reopen()
        self.assertEqual(self.ws.deliver_deferred(), {"main"})
        self.assertTrue(self.ws.drop_deferred("main", self.path))
        self.assertEqual(self.post("/heartbeat")["operations"], [])
        self.assertEqual([row["state"] for row in self.operations()], ["expired"])

    def test_a_rebase_while_it_was_being_sent_does_not_lend_it_the_new_base(self):
        self.store()
        self.reopen()

        def rebase():
            self.post("/changes", scripts=[self.record("return 'studio'\n")])
            self.ws.rebase("main", self.path, keep="local")
        self.assertEqual(self.intercept(rebase), set())
        self.assertEqual(self.operations(), [])

    def test_an_owner_that_stopped_being_writable_receives_nothing(self):
        self.store()
        self.reopen()
        self.assertEqual(self.intercept(lambda: self.post("/heartbeat", mode="Play", epoch=3)), set())
        self.assertEqual(self.operations(), [])
        self.assertEqual(self.ws.deferred("main")[0]["state"], "waiting")

    def test_a_crash_right_after_queueing_keeps_the_link_to_the_operation(self):
        self.store()
        self.reopen()
        with self.ws.connect() as connection:
            row, = self.ws._deferred(connection, "main")
        _, _, operation = self.ws._deliver_edit(row)  # nothing after its commit ran
        self.assertEqual(self.ws.deferred("main")[0]["operation_id"], operation)
        with self.ws.connect() as connection:
            connection.execute("UPDATE operations SET state='rejected',result=?",
                               (json.dumps({"write_attempted": True, "error": "no"}),))
        for _ in range(2):
            self.assertEqual(self.ws.deliver_deferred(), set())
        self.assertEqual(len(self.operations()), 1)
        self.assertEqual(self.ws.deferred("main")[0]["state"], "conflict")

    def test_an_apply_of_the_same_text_is_the_delivery_of_the_stored_edit(self):
        self.store()
        self.reopen()
        operation = self.ws.queue_apply("main", self.path)["id"]
        self.assertEqual(self.ws.deferred("main")[0]["operation_id"], operation)
        with self.ws.connect() as connection:
            connection.execute("DELETE FROM operations")
        self.assertEqual(self.ws.deliver_deferred(), set())
        self.assertIn("missing", self.ws.deferred("main")[0]["detail"])

    def test_closing_studio_waits_for_a_stored_edit(self):
        self.reopen()
        self.assertFalse(studio._session(self.ws, "main").pending)
        self.post("/disconnect")
        self.store()
        self.reopen(session="plugin-c")
        self.assertTrue(studio._session(self.ws, "main").pending)
        with self.ws.connect() as connection:
            connection.execute("DROP TABLE deferred_edits")
        self.assertFalse(studio._session(self.ws, "main").pending)

    def test_the_stored_edit_survives_a_bridge_restart(self):
        self.store()
        self.ws.close()
        self.ws = self.workspace = bridge.Workspace(self.root)
        self.addCleanup(self.ws.close)
        self.reopen()
        self.assertEqual(self.ws.deliver_deferred(), {"main"})

    def test_nothing_is_stored_for_a_file_without_a_base_or_while_paused(self):
        with self.assertRaisesRegex(ValueError, "unbased"):
            self.ws.defer_apply("main", "ReplicatedStorage/Missing.luau")
        self.local("return 2\n")
        self.ws.set_outbound_paused(True, "test", "main")
        with self.assertRaisesRegex(ValueError, "paused"):
            self.ws.defer_apply("main", self.path)

    def test_dropping_a_stored_edit_leaves_the_file_alone(self):
        self.store()
        self.assertTrue(self.ws.drop_deferred("main", self.path))
        self.assertFalse(self.ws.drop_deferred("main", self.path))
        self.assertEqual(bridge.read_text(self.ws.work_file("main", self.path)), "return 2\n")


if __name__ == "__main__":
    unittest.main()
