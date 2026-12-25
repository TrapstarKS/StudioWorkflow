"""Synthetic Windows events and network replies. No Studio process or HTTP connection."""

import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from studioworkflow import packages, studio, studio_registry


TITLE = "Example - Roblox Studio"
TARGET = studio._Window(42, 1, 19, TITLE)


class WindowsTest(unittest.TestCase):
    def setUp(self):
        self.ws = SimpleNamespace(state=Path(self.enterContext(tempfile.TemporaryDirectory())),
                                  config={"places": {"a": {"place_id": 7}}})
        self.clock = 100.0
        self.enterContext(patch.object(studio, "time", SimpleNamespace(
            time=lambda: self.clock, monotonic=lambda: self.clock, sleep=self.advance)))
        self.enterContext(patch.object(studio, "os", SimpleNamespace(name="nt")))

    def advance(self, seconds):
        self.clock += seconds

    def test_splash_does_not_hide_launch_but_another_loaded_place_does(self):
        processes = [(1, ["Roblox Studio"], "placeId:7"), (2, [TITLE], "placeId:8"),
                     (3, ["Other - Roblox Studio"], "placeId:7"), (4, [], "placeId:77")]
        with patch.object(studio, "windows_studio_processes", return_value=processes):
            self.assertEqual(studio.studio_pids(7, TITLE), [1, 2])
            self.assertEqual(studio.studio_pids(7), [1, 3])

    def test_fresh_session_heartbeat_after_launch_is_required(self):
        row = {"session": "new", "heartbeat": 99, "protocol_version": 3, "mode": "Edit", "complete": 0}
        with patch.object(studio, "_plugin") as read:
            for change in ({"session": "old"}, {"heartbeat": 98}, {"heartbeat": 101},
                           {"session": "tc-other"}, {"mode": "Play"}, {"protocol_version": 0}):
                with self.subTest(change=change):
                    read.return_value = row | change
                    self.assertIsNone(studio._new_plugin(self.ws, "a", "old", 98))
            read.return_value = row
            self.assertEqual(studio._new_plugin(self.ws, "a", "old", 98), "plugin_ready")
            read.return_value = dict(row, complete=1)
            self.assertEqual(studio._new_plugin(self.ws, "a", "old", 98), "ready")
            studio.closed_marker(self.ws, "a").write_text("99")
            self.assertIsNone(studio._new_plugin(self.ws, "a", "old", 98))

    def guard(self):
        guard = studio.FocusGuard.__new__(studio.FocusGuard)
        guard.existing = set()
        guard.title, guard.place_id = TITLE, 7
        guard.buttons_down = guard.switch_keys_down = Mock(return_value=False)
        guard.image = Mock(return_value=studio.FocusGuard.STUDIO)
        guard.window_pid = Mock(return_value=42)
        guard.studio_pids = Mock(return_value={42})
        guard.user32 = Mock()
        guard.user32.GetForegroundWindow.return_value = 19
        guard.user32.IsIconic.return_value = False
        return guard

    def test_reused_pid_and_first_heartbeat_end_wait_without_minimizing(self):
        guard = self.guard()
        guard.existing.add(42)
        guard.place_window_open = Mock(return_value=True)
        result = guard.watch(heartbeat=Mock(side_effect=[None, "ready"]))
        self.assertTrue(result["opened_in_existing_process"])
        self.assertEqual(result["plugin"], "ready")
        self.assertLess(self.clock, 101)
        guard.user32.ShowWindow.assert_not_called()

    def test_login_and_other_windows_are_never_minimized(self):
        guard = self.guard()
        with patch.object(studio, "_windows_windows", return_value={42: [(19, "Sign In")]}), \
                patch.object(studio, "windows_studio_processes", return_value=[(42, ["Sign In"], "placeId:7")]):
            result = guard.watch(limit=0.5, heartbeat=lambda: None)
        self.assertEqual(result["code"], "needs_login")
        guard.user32.ShowWindow.assert_not_called()

    def test_only_the_target_receives_a_strict_inspection(self):
        windows = {42: [(19, TITLE)], 45: [(29, "Other - Roblox Studio"), (30, "Floating panel")]}
        with patch.object(studio, "windows_processes", return_value={42: "editor", 45: "editor"}), \
                patch.object(studio, "_windows_windows", side_effect=[windows, {42: windows[42]}]) as inspect, \
                patch.object(studio, "_started", return_value=1):
            self.assertEqual(studio._locate(TITLE), TARGET)
        self.assertEqual(inspect.call_args.args, ([42],))
        self.assertIs(inspect.call_args.kwargs["strict"], True)

    def locate(self, windows, commands=None, **options):
        commands = commands or {pid: "editor" for pid in windows}
        def inspect(pids, *, strict, dialog_owner=None):
            return {pid: windows[pid] for pid in pids}
        with patch.object(studio, "windows_processes", return_value=commands), \
                patch.object(studio, "_windows_windows", side_effect=inspect), \
                patch.object(studio, "_started", return_value=1):
            return studio._locate(TITLE, **options)

    def test_another_game_loading_or_elevated_does_not_hide_the_target(self):
        target = [(19, TITLE)]
        self.assertEqual(self.locate({42: target, 45: []}), TARGET)
        self.assertEqual(self.locate({45: [], 42: target}), TARGET)
        self.assertEqual(self.locate({45: [(29, "")], 42: target}), TARGET)
        self.assertEqual(self.locate({42: target, 45: [(29, "Other - Roblox Studio")]}, {42: "editor", 45: ""}), TARGET)

    def test_a_loading_window_is_never_proof_that_the_place_is_closed(self):
        for commands in ({45: "editor"}, {45: ""}, {45: "placeId:7"}, {45: "placeId:8 placeId:7"}):
            for items in ([], [(29, "")], [(29, "Floating panel"), (30, "")]):
                with self.subTest(commands=commands, items=items), self.assertRaises(studio._StudioUnsafe):
                    self.locate({45: items}, commands, place_id=7)
        with self.assertRaises(studio._StudioUnsafe):
            self.locate({42: [(19, TITLE), (20, "")]})
        with self.assertRaises(studio._StudioUnsafe):
            self.locate({42: [(19, TITLE)]}, {42: ""})
        self.assertIsNone(self.locate({45: []}, {45: "placeId:8"}, place_id=7))
        with self.assertRaises(studio._StudioUnsafe):
            self.locate({45: []}, {45: "placeId:8"})

    def test_absence_needs_every_other_window_reported_by_its_own_bridge(self):
        windows = {45: [(29, "Other - Roblox Studio")], 46: [(30, "Third - Roblox Studio")]}
        reported = {45: 8, 46: 9}
        with patch("studioworkflow.mcp.process_identity", side_effect=lambda pid: ("RobloxStudioBeta.exe", float(pid))), \
                patch.object(studio_registry, "place_of", side_effect=lambda pid, started: reported.get(pid)):
            self.assertIsNone(self.locate(windows, place_id=7))
            for change in ({46: None}, {46: 7}):
                with self.subTest(change=change), patch.dict(reported, change), \
                        self.assertRaises(studio._StudioUnsafe):
                    self.locate(windows, place_id=7)

    def test_the_recorded_process_settles_two_windows_with_one_title(self):
        windows = {42: [(19, TITLE)], 45: [(29, TITLE)]}
        born = 1 / 1e7 - 11644473600
        with self.assertRaises(studio._StudioUnsafe):
            self.locate(windows)
        for client in ((42, born + 5), (77, born)):
            with self.subTest(client=client), self.assertRaises(studio._StudioUnsafe):
                self.locate(windows, client=client)
        self.assertEqual(self.locate(windows, client=(42, born)), TARGET)

    def test_the_only_window_with_the_title_has_to_be_the_recorded_process(self):
        born = 1 / 1e7 - 11644473600
        for windows in ({42: [(19, TITLE)]}, {42: [(19, TITLE)], 45: []}):
            with self.subTest(windows=windows), self.assertRaises(studio._StudioUnsafe):
                self.locate(windows, client=(45, born))
        self.assertEqual(self.locate({42: [(19, TITLE)]}, client=(42, born)), TARGET)
        self.assertEqual(self.locate({42: [(19, TITLE)]}), TARGET)

    def test_the_recorded_process_still_loading_is_not_an_absent_place(self):
        # Its launch arguments name the place it had first, so the list of windows leaves it out.
        identity = ("RobloxStudioBeta.exe", 5.0)
        with patch("studioworkflow.mcp.process_identity", side_effect=lambda pid: identity):
            for windows in ({45: []}, {45: [], 46: [(30, TITLE)]}):
                with self.subTest(windows=windows), self.assertRaisesRegex(studio._StudioUnsafe, "still running"):
                    self.locate(windows, {pid: "placeId:8" for pid in windows}, client=(45, 5.0), place_id=7)
            for identity in (None, ("RobloxStudioBeta.exe", 9.0)):  # it exited, and its PID may be in use again
                with self.subTest(identity=identity):
                    self.assertIsNone(self.locate({46: []}, {46: "placeId:8"}, client=(45, 5.0), place_id=7))

    def test_owned_dialog_prevents_close_marker_and_no_second_quit_is_sent(self):
        original = studio._Session("s", 1, "snapshot", True, True, 99, (5, 98), False)
        with patch.object(studio, "_session", return_value=original), \
                patch.object(studio, "place_window_title", return_value=TITLE), \
                patch.object(studio, "_locate", return_value=TARGET), \
                patch.object(studio, "_studio_access"), patch.object(studio, "_started", return_value=1), \
                patch.object(studio, "save_status", return_value={"safe_to_close": True, "latest_version": 9}), \
                patch.object(studio, "alive", return_value=True), patch.object(studio, "terminate") as quit_request, \
                patch.object(studio, "_windows_windows", return_value={42: [(20, "Save changes?")]}) as inspect:
            result = studio.close_place(self.ws, "a")
        self.assertEqual((result["state"], result["dialog_title"]), ("dialog_open", "Save changes?"))
        self.assertEqual(result["phase"], "waiting_for_exit")
        self.assertLessEqual(self.clock, 103.5)
        self.assertFalse(studio.closed_marker(self.ws, "a").exists())
        inspect.assert_called_once_with([42], strict=False, dialog_owner=19)
        quit_request.assert_called_once_with(TARGET)

    def test_pid_reuse_after_close_is_never_reported_as_a_dialog(self):
        with patch.object(studio, "_started", return_value=10), patch.object(studio, "_windows_windows") as inspect:
            with self.assertRaises(studio._StudioUnsafe):
                studio._check_dialog(TARGET)
        inspect.assert_not_called()

    def test_preexisting_universe_and_cached_title_no_second_lookup(self):
        (self.ws.state / "tc-universe-7").write_text("10")
        with patch.object(studio, "time", time), patch.object(packages, "read_key", return_value="unused"), \
                patch.object(packages, "call", return_value={"displayName": "Example"}) as api:
            self.assertEqual(studio.place_window_title(self.ws, 7), TITLE)
            past = time.time() - 5  # the disk's clock can be some milliseconds ahead of time.time()
            os.utime(self.ws.state / "studio-title-7", (past, past))
            self.assertEqual(studio.place_window_title(self.ws, 7), TITLE)
        self.assertEqual(api.call_count, 1)
        self.assertLessEqual(api.call_args.kwargs["timeout"], 10)


class CloudTest(unittest.TestCase):
    def test_http_status_controls_rejection_network_is_retryable(self):
        for status, expected, retry in ((401, "key_rejected", False), (403, "key_rejected", False),
                                        (429, "cloud_rate_limited", True), (503, "cloud_http_error", True),
                                        (None, "cloud_unreachable", True)):
            failure = HTTPError("https://example.invalid/", status, "private", {}, None) if status else URLError("private")
            with self.subTest(status=status), patch.object(packages, "urlopen", side_effect=failure), \
                    patch.object(packages, "tls_context"), patch.object(packages, "read_key", return_value="unused"):
                info = studio.key_check(SimpleNamespace())
                self.assertEqual((info["code"], info["retryable"]), (expected, retry))
                self.assertNotIn("private", info["problem"])
                self.assertEqual("rejected" in info["problem"], status in (401, 403))

    def test_busy_index_is_not_play(self):
        failure = sqlite3.OperationalError("database is locked")
        issue = studio._problem(failure, "locating_studio")
        self.assertEqual((issue["code"], issue["retryable"]), ("index_busy", True))
        self.assertIn("3", issue["action"])

    def test_wrong_asset_and_timezone_free_timestamps_are_not_save_evidence(self):
        ws = SimpleNamespace(config={"places": {"a": {"place_id": 7}}})
        for path, created in (("assets/8/versions/12", "2000-01-01T00:00:00Z"),
                              ("assets/7/versions/12", "2000-01-01T00:00:00")):
            with patch.object(packages, "read_key", return_value="unused"), \
                    patch.object(packages, "call", return_value={"assetVersions": [{"path": path, "createTime": created}]}):
                with self.assertRaises(RuntimeError):
                    studio.save_status(ws, "a", proof=True)
