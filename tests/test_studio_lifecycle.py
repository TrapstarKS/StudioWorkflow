from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import studio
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
            self.assertTrue(pulsed.wait(1), "No progress heartbeat while waiting")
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
                mock.patch.object(studio.subprocess, "run") as run:
            result = studio.open_place(self.workspace, "main", progress=lambda event: None)
        command = run.call_args.args[0]
        self.assertEqual(command[:5], ["open", "-n", "-g", "-j", "-b"])
        self.assertIn("roblox-studio:1+launchmode:edit+task:EditPlace+placeId:5+universeId:9", command)
        self.assertEqual(result["state"], "opening")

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
        with mock.patch.object(studio, "lock_file", side_effect=BlockingIOError), \
                mock.patch.object(studio, "studio_pids") as pids, \
                mock.patch.object(studio, "_launch_place") as launch:
            result = studio.open_place(self.workspace, "main")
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
        with mock.patch.object(studio, "mcp_save", return_value=None), \
                mock.patch.object(studio.platform, "system", return_value="Windows"), \
                mock.patch.object(studio, "wait_for_autosave", return_value={"state": "not_saved"}) as wait:
            result = studio.save_place(self.workspace, "main", progress=events.append)
        wait.assert_called_once_with(self.workspace, "main", 300)
        self.assertEqual(result["state"], "not_saved")
        self.assertIn("waiting_for_autosave", [event["phase"] for event in events])

    def test_unsaved_close_emits_progress_and_never_terminates(self):
        events = []
        status = {"safe_to_close": False, "latest_version": 1}
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio, "studio_pids", return_value=[42]), \
                mock.patch.object(studio, "save_status", return_value=status), \
                mock.patch.object(studio, "save_place") as save, \
                mock.patch.object(studio, "terminate") as terminate:
            result = studio.close_place(self.workspace, "main", progress=events.append)
        self.assertEqual(result["state"], "not_saved")
        save.assert_called_once_with(self.workspace, "main", progress=events.append)
        terminate.assert_not_called()
        self.assertEqual(events[-1]["phase"], "not_saved")

    def test_close_reports_waiting_and_closes_only_matching_pids(self):
        events = []
        running = [True]
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio, "studio_pids", return_value=[42]), \
                mock.patch.object(studio, "save_status", return_value={"safe_to_close": True, "latest_version": 7}), \
                mock.patch.object(studio, "alive", side_effect=lambda pid: running[0]), \
                mock.patch.object(studio, "terminate", side_effect=lambda pid: running.__setitem__(0, False)) as terminate:
            result = studio.close_place(self.workspace, "main", progress=events.append)
        terminate.assert_called_once_with(42)
        self.assertEqual(result["state"], "closed")
        self.assertIn("waiting_for_exit", [event["phase"] for event in events])
        self.assertEqual(events[-1]["phase"], "closed")

    def test_still_open_result_does_not_force_termination(self):
        events = []
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio, "studio_pids", return_value=[42]), \
                mock.patch.object(studio, "save_status", return_value={"safe_to_close": True, "latest_version": 7}), \
                mock.patch.object(studio, "alive", return_value=True), \
                mock.patch.object(studio, "terminate") as terminate:
            result = studio.close_place(self.workspace, "main", wait=0, progress=events.append)
        self.assertEqual(result["state"], "still_open")
        self.assertEqual(terminate.call_count, 2)
        self.assertEqual(events[-1]["phase"], "still_open")

    def test_macos_close_ends_studio_left_on_its_start_page(self):
        running = {42: True}
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio, "studio_pids", return_value=[42]), \
                mock.patch.object(studio, "save_status", return_value={"safe_to_close": True, "latest_version": 7}), \
                mock.patch.object(studio, "alive", side_effect=lambda pid: running[pid]), \
                mock.patch.object(studio, "terminate") as terminate, \
                mock.patch.object(studio, "mac_place_closed", return_value=True), \
                mock.patch.object(studio, "end_process", side_effect=lambda pid, force=False:
                                  running.__setitem__(pid, False)) as end:
            result = studio.close_place(self.workspace, "main", wait=0)
        terminate.assert_called_once_with(42)
        end.assert_called_once_with(42)
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["ended_empty_studio"], [42])
        self.assertTrue(studio.closed_marker(self.workspace, "main").exists())

    def test_macos_close_never_signals_studio_that_still_has_the_place(self):
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio, "studio_pids", return_value=[42]), \
                mock.patch.object(studio, "save_status", return_value={"safe_to_close": True, "latest_version": 7}), \
                mock.patch.object(studio, "alive", return_value=True), \
                mock.patch.object(studio, "terminate"), \
                mock.patch.object(studio, "mac_place_closed", return_value=False), \
                mock.patch.object(studio, "end_process") as end:
            result = studio.close_place(self.workspace, "main", wait=0)
        end.assert_not_called()
        self.assertEqual(result["state"], "still_open")
        self.assertIn("Accessibility", result["note"])

    def test_mac_place_closed_uses_window_then_plugin_heartbeat(self):
        with mock.patch.object(studio, "mac_studio_windows", return_value={42: ["Roblox Studio"]}):
            self.assertTrue(studio.mac_place_closed(42, "Game - Roblox Studio", False, self.workspace, "main"))
        with mock.patch.object(studio, "mac_studio_windows", return_value={42: ["Game - Roblox Studio"]}):
            self.assertFalse(studio.mac_place_closed(42, "Game - Roblox Studio", False, self.workspace, "main"))
        with mock.patch.object(studio, "mac_studio_windows", return_value=None), \
                mock.patch.object(studio, "plugin_connected", return_value=False):
            self.assertTrue(studio.mac_place_closed(42, "Game - Roblox Studio", True, self.workspace, "main"))
            self.assertFalse(studio.mac_place_closed(42, "Game - Roblox Studio", False, self.workspace, "main"))

    def test_open_does_not_start_a_second_session_while_the_plugin_is_connected(self):
        with mock.patch.object(studio, "place_window_title", return_value=None), \
                mock.patch.object(studio, "studio_pids", return_value=[]), \
                mock.patch.object(studio, "plugin_connected", return_value=True), \
                mock.patch.object(studio, "_launch_place") as launch:
            result = studio.open_place(self.workspace, "main")
        launch.assert_not_called()
        self.assertEqual(result["state"], "already_open")

    def test_plugin_connected_ignores_heartbeats_from_before_the_last_close(self):
        import sqlite3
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
