"""All processes, clocks, windows, bridge data, version checks and writes are simulated."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
import subprocess
import unittest
from unittest import mock

from studioworkflow import finish, mac_windows, mcp, studio


TITLE = "Ilha do Céu - Roblox Studio"
OTHER = "Other - Roblox Studio"
WINDOW = studio._Window(42, 10, 11, TITLE)
SESSION = studio._Session("original", 1, "snapshot", True, True, 99, (1, 98), False)
SAFE = {"safe_to_close": True, "latest_version": 7}
UNSAFE = {"safe_to_close": False, "latest_version": 6}
IDLE = {"id": "original", "placeId": 5, "mode": "Edit", "name": "Ilha do Céu", "pid": 42}
HOME = {"id": "home", "name": "", "mode": "Unavailable", "state": "Place is not open"}
STOPPED = {"mode": "Edit", "availableDataModelTypes": ["Edit"]}


class IsolatedTest(unittest.TestCase):
    def patch(self, name, *args, **kwargs):
        return self.enterContext(mock.patch.object(studio, name, *args, **kwargs))

    def setUp(self):
        self.system = self.patch("os", SimpleNamespace(name="posix", kill=mock.Mock()))
        self.patch("platform", SimpleNamespace(system=lambda: "Darwin"))
        self.elapsed = 0.0
        self.patch("time", SimpleNamespace(monotonic=lambda: self.elapsed, time=lambda: 100 + self.elapsed,
                                           sleep=self.advance))
        self.patch("Progress")
        self.patch("packages", mock.Mock())
        self.patch("place_window_title", return_value=TITLE)
        self.patch("window_title", return_value=(TITLE, 9))
        self.command = self.patch("studio_mcp_command", return_value=["mock"])
        self.client = self.patch("StudioMCP")
        self.proxy = self.client.return_value.__enter__.return_value
        self.proxy.timeout = 120
        self.proxy.request.return_value = {"tools": [
            {"name": "list_roblox_studios"},
            {"name": "get_studio_state", "inputSchema": {"properties": {"studio_id": {}}}},
        ]}
        self.rows = [IDLE]
        self.state = mock.Mock(return_value=STOPPED)
        self.proxy.call_tool.side_effect = self.tool
        self.patch("subprocess", mock.Mock())
        self.closed_at = self.patch("_closed_at", return_value=0)
        self.marker = self.patch("write_closed_marker")
        self.workspace = SimpleNamespace(config={"places": {"main": {"place_id": 5}}})
        self.addCleanup(self.system.kill.assert_not_called)

    def advance(self, seconds):
        self.elapsed += seconds

    def tool(self, name, arguments):
        if name == "list_roblox_studios":
            self.assertEqual(arguments, {})
            return {"studios": self.rows}
        self.assertEqual((name, arguments), ("get_studio_state", {"studio_id": "original"}))
        return self.state()


class CloseSafetyTest(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.session = self.patch("_session", return_value=SESSION)
        self.started = self.patch("_started", return_value=WINDOW.started)
        self.windows = self.patch("_studio_windows", return_value={42: (11, TITLE)})
        self.status = self.patch("save_status", return_value=SAFE)
        self.save_place = studio.save_place
        self.save = self.patch("save_place", return_value={"state": "saved"})
        self.alive = self.patch("alive", return_value=False)
        self.quit = self.patch("terminate")

    def close(self, wait=5):
        return studio.close_place(self.workspace, "main", wait)

    def assert_blocked(self, state="still_open"):
        response = self.close()
        self.assertEqual(response["state"], state)
        self.assertTrue(response["note"])
        self.quit.assert_not_called()
        self.marker.assert_not_called()
        return response

    def test_no_process_and_no_live_session_proves_absence(self):
        self.windows.return_value = {}
        self.assert_blocked()
        self.session.return_value = None
        self.assertEqual(self.close()["state"], "not_open")
        self.marker.assert_not_called()
        self.status.assert_not_called()

    def test_invalid_wait_cannot_start_close(self):
        for wait in (float("nan"), float("inf"), -1):
            with self.subTest(wait=wait), self.assertRaises(ValueError):
                self.close(wait)
        self.quit.assert_not_called()
        self.marker.assert_not_called()

    def test_enumeration_failure_and_permission_denied_never_imply_absence(self):
        for error in (PermissionError(), subprocess.TimeoutExpired("mock", 4), RuntimeError()):
            with self.subTest(error=error):
                self.windows.side_effect = error
                self.assert_blocked()
        self.windows.side_effect = None
        self.session.side_effect = PermissionError()
        self.assert_blocked()
        self.save.assert_not_called()

    def test_multiple_candidates_or_wrong_window_do_not_even_save(self):
        for windows in ({42: (11, TITLE), 43: (12, TITLE)}, {42: (11, OTHER)}):
            with self.subTest(windows=windows):
                self.windows.return_value = windows
                self.assert_blocked()
        self.status.assert_not_called()

    def test_active_or_unverifiable_play_blocks_close_even_when_cloud_is_current(self):
        for system in ("nt", "posix"):
            self.system.name = system
            for reply in ({"mode": "Play", "datamodel_type": "Edit"}, {"state": "Paused"},
                          {"availableDataModelTypes": ["Edit"]}, {"mode": "Edit", "isPlaying": True}, TimeoutError()):
                with self.subTest(system=system, reply=reply):
                    self.state.side_effect = [reply]
                    self.assert_blocked()
        self.status.assert_not_called()
        self.save.assert_not_called()

    def test_missing_studio_mcp_does_not_authorize_close_from_plugin_edit_alone(self):
        self.command.return_value = None
        self.assert_blocked()
        self.save.assert_not_called()
        self.client.assert_not_called()

    def test_activity_or_window_mismatch_prevents_save_before_close(self):
        self.status.return_value = UNSAFE
        for row in (dict(IDLE, mode="Play"), dict(IDLE, pid=43), dict(IDLE, name="Other")):
            with self.subTest(row=row):
                self.rows = [row]
                self.assert_blocked()
        self.save.assert_not_called()

    def test_play_starts_during_version_check_or_after_confirmed_save(self):
        for saved in (True, False):
            with self.subTest(saved=saved):
                self.status.side_effect = [SAFE] if saved else [UNSAFE, SAFE]
                self.state.side_effect = [STOPPED, {"state": "Playing", "datamodel_type": "Edit"}]
                self.assert_blocked()
                self.assertEqual(self.save.call_count, 0 if saved else 1)

    def test_a_title_alone_never_picks_between_two_open_studios(self):
        self.rows = [{key: value for key, value in IDLE.items() if key != "pid"}]
        self.patch("_mac_commands", return_value={42: "studio", 43: "studio"})
        elsewhere = self.patch("_has_other_place", return_value=False)
        self.patch("_exited", return_value=False)
        for status in (SAFE, UNSAFE):
            with self.subTest(status=status):
                self.status.return_value = status
                note = self.assert_blocked()["note"]
                self.assertIn("nothing proves", note)
                self.assertIn("(PID 43)", note)
        self.save.assert_not_called()
        self.assertEqual({call.args for call in elsewhere.call_args_list}, {(43, "5")})
        # The other Studio's own bridge says it has another place, so only this one is left.
        elsewhere.return_value = True
        self.status.return_value = SAFE
        self.windows.side_effect = [{42: (11, TITLE)}, {42: (11, TITLE)}, {43: (12, OTHER)}]
        self.assertEqual(self.close()["state"], "closed")

    def test_a_studio_that_has_just_closed_does_not_block_this_one(self):
        self.rows = [{key: value for key, value in IDLE.items() if key != "pid"}]
        self.patch("_mac_commands", return_value={42: "studio", 43: "studio"})
        self.patch("_has_other_place", return_value=False)
        gone = self.patch("_exited", return_value=True)
        self.windows.side_effect = [{42: (11, TITLE)}, {42: (11, TITLE)}, {}]
        self.assertEqual(self.close()["state"], "closed")
        self.assertEqual({call.args for call in gone.call_args_list}, {(43,)})

    def test_only_a_verified_exit_counts_as_closed(self):
        for identity, gone in ((None, True), (("RobloxStudio", 12.5), False), (("RobloxStudio", None), False),
                               (OSError(), False)):
            with self.subTest(identity=identity), mock.patch(
                    "studioworkflow.bridge_recovery._identity", side_effect=[identity]):
                self.assertIs(studio._exited(43), gone)

    def test_one_open_studio_without_a_pid_still_closes(self):
        self.rows = [{key: value for key, value in IDLE.items() if key != "pid"}]
        self.patch("_mac_commands", return_value={42: "studio"})
        self.windows.side_effect = [{42: (11, TITLE)}, {42: (11, TITLE)}, {}]
        self.assertEqual(self.close()["state"], "closed")

    def test_reassigned_studio_id_after_save_never_closes_either_window(self):
        self.status.side_effect = [UNSAFE, SAFE]

        def switch(*args, **kwargs):
            self.rows = [dict(IDLE, placeId=7), dict(IDLE, id="another")]
            return {"state": "saved"}

        self.save.side_effect = switch
        self.assert_blocked()
        self.client.assert_called_once()
        self.save.assert_called_once()

    def test_nested_save_checks_play_again_with_the_same_proxy_and_never_falls_back(self):
        self.status.return_value = UNSAFE
        self.save.side_effect = self.save_place
        self.proxy.request.return_value["tools"].append(
            {"name": "save_place", "inputSchema": {"properties": {"studio_id": {}}}})
        self.state.side_effect = [STOPPED, {"mode": "Play", "availableDataModelTypes": ["Edit", "Server"]}]
        menu = self.patch("_mac_save")
        wait = self.patch("wait_for_autosave")
        result = self.assert_blocked("not_saved")
        self.assertIn(result["save"]["state"], ("busy", "needs_user_action"))
        self.client.assert_called_once()
        self.assertEqual(self.state.call_count, 2)
        menu.assert_not_called()
        wait.assert_not_called()

    def test_only_state_reports_pid_and_it_does_not_match_the_native_window(self):
        self.rows = [{"id": "original", "placeId": 5}]
        self.state.return_value = dict(STOPPED, pid=43)
        self.assert_blocked()
        self.status.assert_not_called()

    def test_pid_reused_while_checking_version(self):
        self.started.side_effect = [10, 25]
        self.assert_blocked()

    def test_prior_close_or_process_newer_than_heartbeat_cannot_authorize_exit(self):
        self.closed_at.return_value = 99
        self.assert_blocked()
        self.closed_at.return_value = 0
        self.started.return_value = 99.5
        self.assert_blocked()

    def test_new_window_or_place_after_save(self):
        for new in ({42: (11, OTHER)}, {42: (12, TITLE)}, {44: (11, TITLE)}):
            with self.subTest(new=new):
                self.status.side_effect = [UNSAFE, SAFE]
                self.windows.side_effect = [{42: (11, TITLE)}, {42: (11, TITLE)}, new]
                self.assert_blocked()

    def test_changed_session_epoch_snapshot_mode_or_freshness(self):
        for change in ({"session": "another"}, {"epoch": 2}, {"snapshot": "new"}, {"edit": False},
                       {"complete": False}, {"heartbeat": 50}):
            with self.subTest(change=change):
                self.session.side_effect = [SESSION, SESSION, replace(SESSION, **change)]
                self.assert_blocked()

    def test_edit_during_save_stops_close_even_if_cloud_says_safe(self):
        for change in ({"pending": True}, {"operations": (2, 100)}):
            with self.subTest(change=change):
                self.status.side_effect = [UNSAFE, SAFE]
                self.session.side_effect = [SESSION, SESSION, SESSION, replace(SESSION, **change)]
                self.assert_blocked("not_saved")

    def test_no_second_save_or_quit_after_inconclusive_or_failed_save(self):
        self.status.return_value = UNSAFE
        for state in ("unconfirmed", "busy", "failed", "needs_user_action", "not_open", "not_saved"):
            with self.subTest(state=state):
                self.save.reset_mock()
                self.save.return_value = {"state": state}
                result = self.assert_blocked("not_saved")
                self.assertEqual(result["save"]["state"], state)
                self.save.assert_called_once()

    def test_revalidated_saved_close_preserves_other_places_and_records_cutoff(self):
        self.system.name = "nt"
        self.status.side_effect = [UNSAFE, SAFE]
        active = {42: (11, TITLE), 43: (12, OTHER)}
        self.windows.side_effect = [active, active, active, {43: (12, OTHER)}]
        self.alive.side_effect = [True, False, False]
        result = self.close()
        self.assertEqual(result, {"state": "closed", "pids": [42], "place": "main", "latest_version": 7})
        self.quit.assert_called_once_with(WINDOW)
        self.marker.assert_called_once_with(self.workspace, "main", cutoff=100.25)

    def test_post_exit_reuse_or_session_change_does_not_write_marker(self):
        active = {42: (11, TITLE)}
        self.windows.side_effect = [active, active, {42: (99, OTHER)}]
        self.assertEqual(self.close()["state"], "still_open")
        self.windows.side_effect = [active, active, {}]
        self.session.side_effect = [SESSION, SESSION, SESSION, replace(SESSION, session="new")]
        self.assertEqual(self.close()["state"], "still_open")
        self.marker.assert_not_called()

    def test_no_automatic_retry_after_timeout_or_heartbeat_loss(self):
        self.alive.return_value = True
        self.assertEqual(self.close(wait=7)["state"], "still_open")
        self.quit.assert_called_once_with(WINDOW)
        self.assertEqual(self.windows.call_count, 2)
        self.marker.assert_not_called()

    def test_mac_empty_shell_needs_positive_confirmation(self):
        disconnected = replace(SESSION, complete=False, heartbeat=0, snapshot="")
        active = {42: (11, TITLE)}
        home = {42: (11, "Roblox Studio")}
        for windows in ({}, {42: (11, OTHER)}, {42: (12, "Roblox Studio")}, {**home, 43: (21, OTHER)}):
            with self.subTest(windows=windows):
                self.elapsed = 0
                self.quit.reset_mock()
                self.alive.return_value = True
                self.session.side_effect = [SESSION, SESSION, SESSION, disconnected]
                self.windows.side_effect = [active, active, windows]
                self.assertEqual(self.close()["state"], "still_open")
                self.quit.assert_called_once_with(WINDOW)
                self.marker.assert_not_called()

    def test_mac_disconnected_same_app_gets_one_graceful_home_request(self):
        active = {42: (11, TITLE)}
        disconnected = replace(SESSION, complete=False, heartbeat=0, snapshot="")
        self.windows.side_effect = [active, active, {42: (11, "Roblox Studio")}, {}]
        self.session.side_effect = [SESSION, SESSION, SESSION, disconnected, disconnected, disconnected]
        self.alive.side_effect = lambda pid: self.quit.call_count < 2
        self.quit.side_effect = lambda target: setattr(self, "rows", [HOME])
        result = self.close()
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["ended_empty_studio"], [42])
        self.assertEqual(self.quit.call_args_list, [mock.call(WINDOW), mock.call(replace(WINDOW, title="Roblox Studio"))])
        self.marker.assert_called_once()

    def test_mac_start_window_title_alone_cannot_bypass_an_open_play_session(self):
        disconnected = replace(SESSION, complete=False, heartbeat=0, snapshot="")
        self.windows.side_effect = [{42: (11, TITLE)}, {42: (11, TITLE)}, {42: (11, "Roblox Studio")}]
        self.session.side_effect = [SESSION, SESSION, SESSION, disconnected]
        self.alive.return_value = True
        self.quit.side_effect = lambda target: setattr(self, "rows", [dict(IDLE, mode="Play")])
        self.assertEqual(self.close()["state"], "still_open")
        self.quit.assert_called_once_with(WINDOW)
        self.marker.assert_not_called()


class NativeBoundaryTest(IsolatedTest):
    def test_observer_lease_or_incomplete_edit_is_not_a_studio_session(self):
        self.workspace.connect = mock.MagicMock()
        row = {"session": "original", "epoch": 1, "mode": "Edit", "complete": 1, "heartbeat": 99,
               "protocol_version": 2, "snapshot_id": "snapshot", "pending": 0, "last_operation": 1, "last_edit": 98}
        query = self.workspace.connect.return_value.__enter__.return_value.execute
        query.return_value.fetchone.return_value = row
        query.return_value.fetchall.return_value = []
        self.assertEqual(studio._session(self.workspace, "main"), SESSION)
        for update in ({"session": "tc123-s1"}, {"complete": 0}, {"mode": "Server"}, {"pending": 1}):
            query.return_value.fetchone.return_value = row | update
            state = studio._session(self.workspace, "main")
            with self.subTest(update=update), self.assertRaises(studio._StudioUnsafe):
                studio._require_session(self.workspace, "main", state)

    def test_windows_access_failure_cannot_count_as_exit(self):
        self.system.name = "nt"
        api = self.patch("_win32").return_value
        api.kernel32.OpenProcess.return_value = 0
        api.ctypes.get_last_error.return_value = 5
        with self.assertRaises(studio._StudioUnsafe):
            studio.alive(42)
        api.ctypes.get_last_error.return_value = 87
        self.assertFalse(studio.alive(42))

    def test_win32_rechecks_creation_and_window_immediately_before_wm_close(self):
        self.system.name = "nt"
        api = self.patch("_win32").return_value
        api.wintypes.DWORD.return_value.value = 42
        handle = self.patch("_windows_studio", return_value=nullcontext(99))
        titles = self.patch("_windows_windows", return_value={42: [(11, TITLE)]})
        with self.assertRaises(studio._StudioUnsafe):
            studio.terminate(WINDOW)
        titles.assert_not_called()
        handle.return_value = nullcontext(10)
        for changed in ([(11, OTHER)], [(12, TITLE)], [(11, TITLE), (12, "Dialog")]):
            titles.return_value = {42: changed}
            with self.assertRaises(studio._StudioUnsafe):
                studio.terminate(WINDOW)
        api.user32.PostMessageW.assert_not_called()
        titles.return_value = {42: [(11, TITLE)]}
        studio.terminate(WINDOW)
        api.user32.PostMessageW.assert_called_once_with(11, 0x10, 0, 0)

    def test_mac_process_listing_requires_matching_accessibility_results(self):
        studio.subprocess.run.return_value = SimpleNamespace(
            stdout="42 /Applications/RobloxStudio.app/Contents/MacOS/RobloxStudio\n")
        self.enterContext(mock.patch.object(studio.mac_process, "studio_pids", side_effect=OSError))
        started = self.patch("_started", return_value=10)
        native = self.enterContext(mock.patch.object(mac_windows, "windows"))
        for answer in (mac_windows.NotTrusted(), OSError("busy"), []):
            with self.subTest(answer=answer):
                native.side_effect = [answer]
                with self.assertRaises(studio._StudioUnsafe):
                    studio._studio_windows()
        started.side_effect = studio._StudioUnsafe("unreadable")
        with mock.patch("studioworkflow.bridge_recovery._identity", return_value=("RobloxStudio", None)), \
                self.assertRaises(studio._StudioUnsafe):
            studio._studio_windows()
        for call in studio.subprocess.run.call_args_list:
            self.assertTrue(call.kwargs["check"])
            self.assertLessEqual(call.kwargs["timeout"], 6)


class MenuSafetyTest(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.session = self.patch("_session", return_value=SESSION)
        self.patch("_started", return_value=10)
        self.windows = self.patch("_studio_windows", return_value={42: (11, TITLE)})
        self.menu = self.patch("_mac_action", return_value="clicked")
        self.version = self.patch("latest_saved_version", return_value=5)

    def save(self):
        return studio.save_place(self.workspace, "main", wait=3)

    def test_no_menu_when_studio_activity_cannot_be_queried(self):
        self.command.return_value = None
        self.assertEqual(self.save()["state"], "needs_user_action")
        self.menu.assert_not_called()
        self.version.assert_not_called()

    def test_a_newer_version_after_the_menu_is_no_receipt(self):
        self.version.side_effect = lambda *_: 6 if self.elapsed else 5
        saved = studio.save_place(self.workspace, "main")
        self.assertEqual((saved["state"], saved["version"], saved["receipt_confirmed"]), ("saved", 6, False))
        self.assertIs(finish.receipt_confirmed(saved, "main"), False)
        answer = mcp.save_answer(SimpleNamespace(root="disposable"), "main", saved)
        self.assertEqual((answer["receipt_confirmed"], answer["safe_to_close"], answer["retryable"]), (False, False, False))
        self.assertIn("Do not ask again", answer["next"])
        self.menu.assert_called_once()

    def test_menu_never_performs_a_first_save(self):
        self.version.return_value = 0
        result = self.save()
        self.assertEqual(result["state"], "needs_user_action")
        self.assertIn("manually", result["note"])
        self.menu.assert_not_called()

    def test_menu_on_older_studio_rechecks_play_after_version_lookup(self):
        self.state.side_effect = [STOPPED, {"state": "Paused"}]
        self.assertEqual(self.save()["state"], "needs_user_action")
        self.version.assert_called_once()
        self.menu.assert_not_called()

    def test_studio_changed_before_menu_click_prevents_retargeting(self):
        def switch(*args):
            self.rows = [dict(IDLE, id="another")]
            return 5

        self.version.side_effect = switch
        self.assertEqual(self.save()["state"], "needs_user_action")
        self.menu.assert_not_called()

    def test_duplicate_titles_or_session_change_prevent_menu_click(self):
        self.windows.return_value = {42: (11, TITLE), 43: (12, TITLE)}
        self.assertEqual(self.save()["state"], "needs_user_action")
        self.windows.return_value = {42: (11, TITLE)}
        self.session.side_effect = [SESSION, replace(SESSION, epoch=9)]
        self.assertEqual(self.save()["state"], "needs_user_action")
        self.menu.assert_not_called()

    def test_ambiguous_menu_timeout_never_clicks_twice(self):
        self.menu.side_effect = subprocess.TimeoutExpired("mock", 6)
        self.assertEqual(self.save()["state"], "unconfirmed")
        self.menu.assert_called_once_with("save", WINDOW)
        self.version.assert_called_once()

    def test_a_menu_refused_before_the_press_is_not_an_unconfirmed_save(self):
        self.menu.side_effect = studio._StudioUnsafe("Dismiss the dialog.")
        result = self.save()
        self.assertEqual((result["state"], result["note"]), ("needs_user_action", "Dismiss the dialog."))
        self.menu.assert_called_once_with("save", WINDOW)

    def test_no_new_version_and_new_place_after_click_are_inconclusive(self):
        self.assertEqual(self.save()["state"], "unconfirmed")
        self.elapsed = 0
        self.version.side_effect = [5, 6]
        self.windows.side_effect = [{42: (11, TITLE)}, {42: (11, TITLE)}, {42: (11, OTHER)}]
        self.assertEqual(self.save()["state"], "unconfirmed")
        self.assertEqual(self.menu.call_count, 2)

    def test_menu_success_requires_new_version_and_same_session(self):
        self.version.side_effect = [5, 6]
        result = self.save()
        self.assertEqual((result["state"], result["version"]), ("saved", 6))
        self.menu.assert_called_once_with("save", WINDOW)
