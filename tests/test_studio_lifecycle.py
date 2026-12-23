from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import progress, studio
from studioworkflow.__main__ import main
from studioworkflow.progress import Progress, emit_progress


class ProgressTest(unittest.TestCase):
    def test_heartbeat_runs_while_main_operation_is_blocked_and_stops_on_exit(self):
        events = []
        pulsed = threading.Event()

        def receive(event):
            events.append(event)
            if len(events) >= 3:
                pulsed.set()

        with Progress("studio-save", "main", receive, interval=0.01) as report:
            report.update("waiting_for_saved_version")
            self.assertTrue(pulsed.wait(30), "No progress heartbeat while waiting")
        self.assertFalse(report.thread.is_alive())
        self.assertEqual(events[-1]["phase"], "waiting_for_saved_version")
        self.assertGreaterEqual(events[-1]["elapsed_seconds"], 0)

    def test_no_background_thread_when_progress_is_disabled(self):
        with Progress("studio-close", "main") as report:
            report.update("waiting_for_exit")
        self.assertIsNone(report.thread)

    def test_progress_is_a_json_line_on_stderr_only(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            emit_progress({"action": "studio-save", "phase": "saving", "place": "main"})
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(json.loads(stderr.getvalue())["event"], "progress")


class LifecycleProgressTest(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = SimpleNamespace(config={"places": {"main": {"place_id": 5}}}, state=state)
        self.now = 100.0
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, sleep=self.advance)
        self.enterContext(mock.patch.object(studio, "time", clock))
        self.enterContext(mock.patch.object(progress, "time", clock))
        self.enterContext(mock.patch.object(studio, "os", SimpleNamespace(name="posix", kill=mock.Mock())))
        self.enterContext(mock.patch.object(studio, "platform", SimpleNamespace(system=lambda: "Darwin")))
        self.enterContext(mock.patch.object(studio, "subprocess", SimpleNamespace(run=mock.Mock(), Popen=mock.Mock())))
        self.addCleanup(studio.os.kill.assert_not_called)
        self.addCleanup(studio.subprocess.Popen.assert_not_called)
        self.addCleanup(studio.subprocess.run.assert_not_called)
        self.enterContext(mock.patch.object(studio, "lock_file"))
        self.enterContext(mock.patch.object(studio, "place_window_title", return_value="Game - Roblox Studio"))
        self.enterContext(mock.patch.object(studio, "packages", mock.Mock()))
        self.enterContext(mock.patch.object(studio, "studio_mcp_command", return_value=["mock"]))
        proxy = self.enterContext(mock.patch.object(studio, "StudioMCP")).return_value.__enter__.return_value
        proxy.request.return_value = {"tools": [
            {"name": "list_roblox_studios"},
            {"name": "save_place", "inputSchema": {"properties": {"studio_id": {}}}},
        ]}
        proxy.timeout = 120
        proxy.call_tool.side_effect = self.studio_list

    def studio_list(self, name, arguments):
        self.assertEqual((name, arguments), ("list_roblox_studios", {}))
        if self.windows[42].title == "Roblox Studio":
            return {"studios": [{"id": "home", "name": "", "mode": "Unavailable", "state": "Place is not open"}]}
        return {"studios": [{"id": "selected", "placeId": 5, "mode": "Edit"}]}

    def advance(self, seconds):
        self.now += seconds

    def test_open_reports_launch_focus_guard_and_separate_timing(self):
        events = []
        guard = mock.Mock()

        def watch(**kwargs):
            kwargs["progress"](place_window=True, minimized=1, settle_seconds=20)
            return {"place_window": True, "minimized": 1}

        guard.watch.side_effect = watch
        with mock.patch.object(studio.os, "name", "nt"), \
                mock.patch.object(studio, "universe_of", return_value=9), \
                mock.patch.object(studio, "FocusGuard", return_value=guard), \
                mock.patch.object(studio, "studio_pids", return_value=[]), \
                mock.patch.object(studio, "place_window_title", return_value=None), \
                mock.patch.object(studio, "launch_minimized") as launch:
            result = studio.open_place(self.workspace, "main", progress=events.append)
        launch.assert_called_once()
        self.assertEqual(result["state"], "opening")
        self.assertEqual(set(result["timings"]), {"lookup_seconds", "launch_seconds", "focus_guard_seconds"})
        self.assertTrue(any(event.get("place_window") for event in events))
        self.assertEqual(events[-1]["phase"], "opening")

    def make_guard(self, foreground):
        """foreground(t) gives the hwnd at time t. hwnd 42 is the new Studio (pid 10), hwnd 7 the user's editor."""
        guard = studio.FocusGuard.__new__(studio.FocusGuard)
        guard.existing = set()
        guard.previous = 7
        guard.user32 = mock.Mock()
        clock, iconic = [0.0], set()

        def current():
            hwnd = foreground(clock[0])
            if hwnd != 42:
                iconic.clear()  # Studio restores itself before its next grab
            return hwnd

        guard.user32.GetForegroundWindow.side_effect = current
        guard.user32.ShowWindow.side_effect = lambda hwnd, show: iconic.add(hwnd)
        guard.user32.IsIconic.side_effect = lambda hwnd: hwnd in iconic
        guard.window_pid = mock.Mock(side_effect=lambda hwnd: 10 if hwnd == 42 else 20)
        guard.image = mock.Mock(side_effect=lambda pid: studio.FocusGuard.STUDIO if pid == 10 else "code.exe")
        guard.buttons_down = mock.Mock(return_value=False)
        guard.switch_keys_down = mock.Mock(return_value=False)
        guard.pointer_target = mock.Mock(return_value=(20, "Chrome_WidgetWin_1"))
        guard.studio_pids = mock.Mock(return_value={10})
        guard.place_window_open = mock.Mock(return_value=True)

        def tick(seconds):
            clock[0] += seconds

        patches = [mock.patch.object(studio.time, "monotonic", side_effect=lambda: clock[0]),
                   mock.patch.object(studio.time, "sleep", side_effect=tick)]
        for patch in patches:
            self.enterContext(patch)
        return guard, clock

    def test_focus_guard_reports_detected_window_and_still_waits_for_settle(self):
        guard, clock = self.make_guard(lambda t: 42)
        events = []
        result = guard.watch(limit=3, settle=0.5, progress=lambda **event: events.append(event))
        self.assertTrue(result["place_window"])
        self.assertTrue(any(event.get("place_window") for event in events))
        self.assertGreaterEqual(clock[0], 0.5)
        guard.user32.ShowWindow.assert_called_with(42, 7)

    def test_focus_guard_minimizes_every_grab_while_user_types_elsewhere(self):
        # Studio grabs focus at 0.2s and again at 1.5s; the user keeps typing in the editor (no click on Studio)
        guard, _ = self.make_guard(lambda t: 42 if 0.2 <= t < 0.3 or 1.5 <= t < 1.6 else 7)
        result = guard.watch(limit=3, settle=10)
        self.assertEqual(result["minimized"], 2)
        self.assertEqual(result["kept_by_user"], 0)
        guard.user32.SetForegroundWindow.assert_called_with(7)

    def test_focus_guard_leaves_studio_the_user_clicked(self):
        guard, clock = self.make_guard(lambda t: 42 if t >= 0.5 else 7)
        guard.buttons_down.side_effect = lambda: 0.4 <= clock[0] < 0.5
        guard.pointer_target.return_value = (10, "Qt5QWindowIcon")
        result = guard.watch(limit=2, settle=10)
        self.assertEqual(result, {"minimized": 0, "kept_by_user": 1, "place_window": True})
        guard.user32.ShowWindow.assert_not_called()

    def test_focus_guard_leaves_studio_brought_up_from_the_taskbar_or_alt_tab(self):
        for click, alt in (((20, "Shell_TrayWnd"), False), ((20, "Chrome_WidgetWin_1"), True)):
            with self.subTest(click=click, alt=alt):
                guard, clock = self.make_guard(lambda t: 42 if t >= 0.5 else 7)
                guard.buttons_down.side_effect = lambda: 0.4 <= clock[0] < 0.5
                guard.switch_keys_down.side_effect = lambda: alt and 0.4 <= clock[0] < 0.5
                guard.pointer_target.return_value = click
                result = guard.watch(limit=2, settle=10)
                self.assertEqual(result["minimized"], 0)
                self.assertEqual(result["kept_by_user"], 1)

    def test_focus_guard_ignores_old_clicks(self):
        guard, clock = self.make_guard(lambda t: 42 if t >= 2.0 else 7)
        guard.buttons_down.side_effect = lambda: 0.1 <= clock[0] < 0.2
        guard.pointer_target.return_value = (10, "Qt5QWindowIcon")
        self.assertEqual(guard.watch(limit=3, settle=10)["minimized"], 1)

    def test_open_on_macos_launches_studio_hidden_without_activation(self):
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio, "universe_of", return_value=9), \
                mock.patch.object(studio, "studio_pids", return_value=[]), \
                mock.patch.object(studio, "_mac_commands", return_value={}), \
                mock.patch.object(studio, "_watch_mac_launch", return_value={}), \
                mock.patch.object(studio.subprocess, "run") as run:
            result = studio.open_place(self.workspace, "main", progress=lambda event: None)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[:5], ["open", "-n", "-g", "-j", "-b"])
        self.assertIn("roblox-studio:1+launchmode:edit+task:EditPlace+placeId:5+universeId:9", command)
        self.assertEqual(result["state"], "opening")

    def test_open_on_a_mac_without_studio_says_so(self):
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio, "universe_of", return_value=9), \
                mock.patch.object(studio, "studio_pids", return_value=[]), \
                mock.patch.object(studio, "_mac_commands", return_value={}), \
                mock.patch.object(studio, "launch_in_background", side_effect=studio._StudioUnsafe("no Studio")):
            result = studio.open_place(self.workspace, "main", progress=lambda event: None)
        self.assertEqual((result["state"], result["code"], result["message"]),
                         ("failed", "studio_unverified", "no Studio"))

    def test_open_does_not_start_a_second_session_when_studio_already_has_the_place(self):
        with mock.patch.object(studio, "place_window_title", return_value="Game - Roblox Studio"), \
                mock.patch.object(studio, "studio_pids", return_value=[321]) as pids, \
                mock.patch.object(studio, "_launch_place") as launch:
            result = studio.open_place(self.workspace, "main")
        pids.assert_called_once_with(5, "Game - Roblox Studio")
        launch.assert_not_called()
        self.assertEqual(result["state"], "already_open")
        self.assertEqual(result["pids"], [321])

    def test_concurrent_open_of_the_same_place_launches_once(self):
        with mock.patch.object(studio, "lock_file", side_effect=BlockingIOError) as lock, \
                mock.patch.object(studio, "studio_pids") as pids, \
                mock.patch.object(studio, "_launch_place") as launch:
            result = studio.open_place(self.workspace, "main")
        lock.assert_called_once_with(mock.ANY, blocking=False)
        pids.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(result["state"], "opening")

    def test_save_reports_mcp_and_terminal_state(self):
        events = []
        with mock.patch.object(studio, "mcp_save", return_value={"state": "saved", "version": 3}):
            result = studio.save_place(self.workspace, "main", progress=events.append)
        self.assertEqual(result["version"], 3)
        self.assertIn("connecting_studio_mcp", [event["phase"] for event in events])
        self.assertEqual(events[-1]["phase"], "saved")

    def test_save_reports_autosave_fallback_without_changing_its_result(self):
        events = []
        proxy = studio.StudioMCP.return_value.__enter__.return_value
        # The saved version is older than the last script edit, so nothing proves a save.
        older = {"safe_to_close": False, "latest_version": 1}
        with mock.patch.object(studio, "mcp_save", return_value=None), \
                mock.patch.object(studio.platform, "system", return_value="Windows"), \
                mock.patch.object(studio, "save_status", return_value=older) as status, \
                mock.patch.object(studio, "wait_for_autosave", wraps=studio.wait_for_autosave) as wait:
            result = studio.save_place(self.workspace, "main", progress=events.append)
        wait.assert_called_once_with(self.workspace, "main", 0)
        status.assert_called_once_with(self.workspace, "main")
        self.assertEqual(self.now, 100.0)
        proxy.call_tool.assert_not_called()
        self.assertEqual(studio.packages.mock_calls, [])
        note = result.pop("note")
        self.assertEqual(result, {"place": "main", "via": "autosave", "state": "waiting_for_autosave",
                                  "save_status": older})
        self.assertIn("StudioMCP has no save_place tool", note)
        phases = [event["phase"] for event in events]
        self.assertIn("waiting_for_autosave", phases)
        self.assertEqual(phases[-2:], ["checking_saved_version", result["state"]])
        self.assertFalse(any("timeout_seconds" in event for event in events))
        # Asked for explicitly, the long wait is announced and its result is reported as it is.
        events.clear()
        with mock.patch.object(studio, "mcp_save", return_value=None), \
                mock.patch.object(studio.platform, "system", return_value="Windows"), \
                mock.patch.object(studio, "wait_for_autosave", return_value={"state": "not_saved"}) as wait:
            result = studio.save_place(self.workspace, "main", progress=events.append, autosave_wait=300)
        wait.assert_called_once_with(self.workspace, "main", 300)
        self.assertEqual(result["state"], "not_saved")
        self.assertIn("waiting_for_autosave", [event["phase"] for event in events])
        self.assertEqual([event.get("timeout_seconds") for event in events if event["phase"] == "waiting_for_autosave"],
                         [300])
        self.assertEqual(events[-1]["phase"], "not_saved")

    def prepare_close(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE sessions(place,session,epoch,snapshot_id,mode,complete,heartbeat,protocol_version);
            CREATE TABLE operations(place,state,completed_at,observed);
            CREATE TABLE autosync(place,state);
            INSERT INTO sessions VALUES ('main','session-a',3,'snapshot-a','Edit',1,99,2);
            INSERT INTO operations VALUES ('main','applied',90,1);
            INSERT INTO autosync VALUES ('other','pending');
        """)
        self.workspace.connect = lambda: self.db
        self.marker = studio.closed_marker(self.workspace, "main")
        self.target = studio._Window(42, 10, 11, "Game - Roblox Studio")
        self.windows = {42: self.target}
        self.events = []
        self.quit = mock.Mock()
        self.enterContext(mock.patch.object(studio, "_mac_commands", side_effect=lambda *, names_only: self.windows))
        self.action = self.enterContext(mock.patch.object(studio, "_mac_action", side_effect=self.mac_action))
        self.enterContext(mock.patch.object(studio, "_started", side_effect=lambda pid: self.windows[pid].started))
        self.enterContext(mock.patch.object(studio, "alive", side_effect=lambda pid: pid in self.windows))
        self.status = self.enterContext(mock.patch.object(
            studio, "save_status", return_value={"safe_to_close": True, "latest_version": 7}))
        self.mcp_save = self.enterContext(mock.patch.object(
            studio, "mcp_save", return_value={"state": "saved", "version": 7}))

    def mac_action(self, action, target=None):
        if action == "inspect":
            return [[w.pid, w.token, [w.title], False] for w in self.windows.values()]
        self.assertEqual(action, "quit")
        self.assertEqual(target, self.windows[target.pid])
        self.quit(target)
        return "requested"

    def close(self, wait=5):
        result = studio.close_place(self.workspace, "main", wait=wait, progress=self.events.append)
        self.assertEqual(self.events[-1]["phase"], result["state"])
        self.assertTrue(all(event["place"] == "main" for event in self.events))
        if result["state"] != "closed":
            self.assertFalse(self.marker.exists())
        return result

    def phases(self):
        return [event["phase"] for event in self.events if event["action"] == "studio-close"]

    def test_unsaved_close_emits_progress_and_never_terminates(self):
        self.prepare_close()
        self.status.return_value = {"safe_to_close": False, "latest_version": 1}
        with mock.patch.object(studio, "save_place", wraps=studio.save_place) as save:
            result = self.close()
        self.assertEqual(result["state"], "not_saved")
        save.assert_called_once_with(self.workspace, "main", progress=self.events.append, _selection=mock.ANY)
        self.assertEqual(save.call_args.kwargs["_selection"].window, self.target)
        self.mcp_save.assert_called_once()
        self.assertEqual(self.status.call_count, 2)
        self.assertIn("saving_before_close", self.phases())
        self.assertIn("saved", [e["phase"] for e in self.events if e["action"] == "studio-save"])
        self.assertNotIn("requesting_close", self.phases())
        self.quit.assert_not_called()

    SENT = [{"studio_id": "selected"}]  # one save_place request, for the session the close selected
    # The timing check passes with nothing compared: no script edit sent from here is on record.
    UNRECORDED = {"safe_to_close": True, "latest_version": 7, "script_edits": "none"}

    def direct_close(self, reply, *statuses):
        """A close whose save runs the real StudioMCP path and never waits for an autosave. self.saves holds
        the save_place requests. A callable status runs when the saved version is read."""
        direct = studio.mcp_save
        self.prepare_close()
        self.mcp_save.side_effect = direct
        self.quit.side_effect = lambda target: self.windows.pop(target.pid)
        self.saves = []
        unread = list(statuses)

        def status(*_):
            item = unread.pop(0)
            return item() if callable(item) else item

        def tool(name, arguments):
            if name != "save_place":
                return self.studio_list(name, arguments)
            self.saves.append(arguments)
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.status.side_effect = status
        studio.StudioMCP.return_value.__enter__.return_value.call_tool.side_effect = tool
        with mock.patch.object(studio, "wait_for_autosave") as autosave:
            result = self.close()
        autosave.assert_not_called()
        self.assertEqual(unread, [])
        return result

    def test_close_saves_once_through_save_place_and_never_waits_for_an_autosave(self):
        older, newer = {"safe_to_close": False, "latest_version": 7}, {"safe_to_close": True, "latest_version": 8}
        result = self.direct_close({"status": "Saved", "version": 8}, older, newer)
        self.assertEqual((result["state"], result["latest_version"], self.saves), ("closed", 8, self.SENT))
        self.assertNotIn("save", result)
        self.assertEqual([e["phase"] for e in self.events if e["action"] == "studio-save"][-2:], ["saving", "saved"])
        self.quit.assert_called_once_with(self.target)

    def test_close_accepts_nothing_new_from_studio_when_the_saved_version_follows(self):
        older, newer = {"safe_to_close": False, "latest_version": 7}, {"safe_to_close": True, "latest_version": 8}
        result = self.direct_close({"status": "NotNeeded"}, older, newer)
        self.assertEqual((result["state"], self.saves), ("closed", self.SENT))
        self.quit.assert_called_once_with(self.target)

    def lost_save_stays_open(self, status):
        result = self.direct_close(TimeoutError("lost"), status)
        self.assertEqual((result["state"], result["save"]["state"], result["save"]["via"], self.saves),
                         ("not_saved", "unconfirmed", "studio-mcp", self.SENT))
        self.assertEqual({call.args[0] for call in self.action.call_args_list}, {"inspect"})
        self.quit.assert_not_called()

    def test_close_never_repeats_a_save_whose_reply_was_lost(self):
        self.lost_save_stays_open({"safe_to_close": False, "latest_version": 7})

    def test_close_with_no_script_edit_on_record_never_repeats_a_lost_save(self):
        self.lost_save_stays_open(self.UNRECORDED)

    def test_close_with_no_script_edit_on_record_asks_studio_to_save_once(self):
        result = self.direct_close({"status": "Saved", "version": 8}, self.UNRECORDED,
                                   dict(self.UNRECORDED, latest_version=8))
        self.assertEqual((result["state"], result["latest_version"], self.saves), ("closed", 8, self.SENT))
        self.assertIn("saving_before_close", self.phases())
        self.quit.assert_called_once_with(self.target)

    def test_close_with_no_script_edit_on_record_takes_nothing_new_from_studio(self):
        result = self.direct_close({"status": "NotNeeded"}, self.UNRECORDED, self.UNRECORDED)
        self.assertEqual((result["state"], result["latest_version"], self.saves), ("closed", 7, self.SENT))

    def test_close_with_no_script_edit_on_record_and_no_save_tool_stays_open_and_writes_nothing(self):
        proxy = studio.StudioMCP.return_value.__enter__.return_value
        proxy.request.return_value = {"tools": [{"name": "list_roblox_studios"}]}
        with mock.patch.object(studio, "save_place") as save:
            result = self.direct_close({"status": "Saved"}, self.UNRECORDED)
        self.assertEqual((result["state"], result["save_status"], self.saves), ("not_saved", self.UNRECORDED, []))
        self.assertIn("no save_place tool", result["note"])
        self.assertNotIn("save", result)
        # No direct save, menu save or quit: the windows were only listed.
        save.assert_not_called()
        self.assertEqual({call.args[0] for call in self.action.call_args_list}, {"inspect"})
        self.assertNotIn("saving_before_close", self.phases())

    def test_close_with_no_script_edit_on_record_sends_no_save_after_the_session_changed(self):
        def switched():
            self.db.execute("UPDATE sessions SET session='session-b'")
            return self.UNRECORDED

        result = self.direct_close({"status": "Saved", "version": 8}, switched)
        self.assertEqual((result["state"], self.saves), ("still_open", []))
        self.assertNotIn("requesting_close", self.phases())
        self.quit.assert_not_called()

    def test_close_with_a_saved_version_after_the_last_script_edit_sends_no_save(self):
        proven = {"safe_to_close": True, "latest_version": 7, "script_edits": "saved"}
        result = self.direct_close({"status": "Saved", "version": 8}, proven)
        self.assertEqual((result["state"], result["latest_version"], self.saves), ("closed", 7, []))
        self.mcp_save.assert_not_called()
        self.assertNotIn("saving_before_close", self.phases())

    def test_close_reports_waiting_and_closes_only_matching_pids(self):
        self.prepare_close()
        other = studio._Window(43, 20, 21, "Other - Roblox Studio")
        self.windows[other.pid] = other
        # PID 43 can be a real process of the machine running the test.
        self.enterContext(mock.patch.object(studio, "_has_other_place", side_effect=lambda pid, _: pid == other.pid))
        self.quit.side_effect = lambda target: self.windows.pop(target.pid)
        self.assertTrue(studio.plugin_connected(self.workspace, "main"))
        result = self.close()
        self.quit.assert_called_once_with(self.target)
        self.assertEqual(self.windows, {other.pid: other})
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["pids"], [42])
        phases = self.phases()
        self.assertLess(phases.index("requesting_close"), phases.index("waiting_for_exit"))
        self.assertLess(phases.index("waiting_for_exit"), phases.index("closed"))
        self.assertEqual(float(self.marker.read_text()), self.now)
        self.assertFalse(studio.plugin_connected(self.workspace, "main"))
        self.advance(1)
        self.db.execute("UPDATE sessions SET session='session-b', heartbeat=?", (self.now,))
        with mock.patch.object(studio, "studio_pids", return_value=[]), \
                mock.patch.object(studio, "_launch_place") as launch:
            self.assertEqual(studio.open_place(self.workspace, "main")["state"], "already_open")
        launch.assert_not_called()

    def test_still_open_result_does_not_force_termination(self):
        self.prepare_close()
        result = self.close(wait=1)
        self.assertEqual(result["state"], "still_open")
        self.quit.assert_called_once_with(self.target)
        self.assertEqual(self.windows, {42: self.target})
        self.assertEqual(self.events[-1]["elapsed_seconds"], 1)
        self.assertIn("waiting_for_exit", self.phases())
        self.assertNotIn("ending_empty_studio", self.phases())

    def test_macos_close_ends_studio_left_on_its_start_page(self):
        self.prepare_close()
        home = replace(self.target, title="Roblox Studio")

        def quit_window(target):
            self.assertFalse(self.marker.exists())
            if target == self.target:
                self.db.execute("UPDATE sessions SET heartbeat=0, complete=0, snapshot_id=''")
                self.windows[42] = home
            else:
                self.assertEqual(target, home)
                self.assertEqual(self.phases()[-1], "ending_empty_studio")
                self.windows.clear()

        self.quit.side_effect = quit_window
        result = self.close()
        self.assertEqual(self.quit.call_args_list, [mock.call(self.target), mock.call(home)])
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["ended_empty_studio"], [42])
        self.assertEqual(float(self.marker.read_text()), self.now)

    def test_macos_close_never_signals_studio_that_still_has_the_place(self):
        self.prepare_close()
        self.quit.side_effect = lambda target: self.db.execute("UPDATE sessions SET heartbeat=0, complete=0")
        result = self.close()
        self.assertEqual(result["state"], "still_open")
        self.assertIn("start page", result["note"])
        self.quit.assert_called_once_with(self.target)
        self.assertNotIn("ended_empty_studio", result)

    def test_lost_heartbeat_and_missing_title_do_not_prove_an_empty_studio(self):
        self.prepare_close()
        self.quit.side_effect = lambda target: self.windows.update({42: replace(target, title="Roblox Studio")})
        result = self.close(wait=7)
        self.assertFalse(studio.plugin_connected(self.workspace, "main"))
        self.assertEqual(result["state"], "still_open")
        self.assertIn("Accessibility", result["note"])
        self.assertNotIn("ending_empty_studio", self.phases())
        self.quit.assert_called_once_with(self.target)

    def test_accessibility_lost_after_disconnect_prevents_another_quit(self):
        self.prepare_close()

        def lose_access(target):
            self.db.execute("UPDATE sessions SET heartbeat=0, complete=0, snapshot_id=''")
            self.action.side_effect = PermissionError()

        self.quit.side_effect = lose_access
        result = self.close()
        self.assertEqual(result["state"], "still_open")
        self.assertIn("Accessibility", result["note"])
        self.assertEqual(self.action.call_args, mock.call("inspect"))
        self.quit.assert_called_once_with(self.target)

    def test_duplicate_window_during_version_lookup_blocks_the_first_request(self):
        self.prepare_close()

        def ambiguous(*args):
            self.windows[43] = replace(self.target, pid=43, token=22)
            return {"safe_to_close": True, "latest_version": 7}

        self.status.side_effect = ambiguous
        self.assertEqual(self.close()["state"], "still_open")
        self.quit.assert_not_called()
        self.mcp_save.assert_not_called()
        self.assertNotIn("waiting_for_exit", self.phases())

    def test_autosync_edit_during_save_stops_close_before_exit_progress(self):
        self.prepare_close()
        self.status.side_effect = [{"safe_to_close": False}, {"safe_to_close": True, "latest_version": 7}]

        def edit(*args, **kwargs):
            self.db.execute("INSERT INTO autosync VALUES ('main','waiting')")
            return {"state": "saved", "version": 7}

        self.mcp_save.side_effect = edit
        self.assertEqual(self.close()["state"], "not_saved")
        self.assertIn("saving_before_close", self.phases())
        self.assertNotIn("waiting_for_exit", self.phases())
        self.quit.assert_not_called()

    def test_open_does_not_start_a_second_session_while_the_plugin_is_connected(self):
        with mock.patch.object(studio, "place_window_title", return_value=None), \
                mock.patch.object(studio, "studio_pids", return_value=[]), \
                mock.patch.object(studio, "plugin_connected", return_value=True), \
                mock.patch.object(studio, "_launch_place") as launch:
            result = studio.open_place(self.workspace, "main")
        launch.assert_not_called()
        self.assertEqual(result["state"], "already_open")

    def test_plugin_connected_ignores_heartbeats_from_before_the_last_close(self):
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.row_factory = sqlite3.Row
        database.execute("CREATE TABLE sessions (place TEXT, heartbeat REAL)")
        database.execute("INSERT INTO sessions VALUES ('main', ?)", (studio.time.time() - 1,))
        self.workspace.connect = lambda: database
        self.assertTrue(studio.plugin_connected(self.workspace, "main"))
        studio.write_closed_marker(self.workspace, "main")
        self.assertFalse(studio.plugin_connected(self.workspace, "main"))
        database.execute("UPDATE sessions SET heartbeat=?", (studio.time.time() - 60,))
        studio.closed_marker(self.workspace, "main").unlink()
        self.assertFalse(studio.plugin_connected(self.workspace, "main"))

    def test_cli_progress_keeps_stdout_a_single_final_json(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("studioworkflow.__main__.Workspace", return_value=self.workspace), \
                mock.patch.object(studio, "mcp_save", return_value={"state": "saved", "version": 3}), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["studio-save", "--place", "main", "--progress"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["state"], "saved")
        self.assertTrue(all(json.loads(line)["event"] == "progress" for line in stderr.getvalue().splitlines()))
        self.assertGreater(len(stderr.getvalue().splitlines()), 1)

    def test_cli_progress_can_be_disabled(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("studioworkflow.__main__.Workspace", return_value=self.workspace), \
                mock.patch.object(studio, "mcp_save", return_value={"state": "saved"}), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["studio-save", "--place", "main", "--no-progress"])
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
