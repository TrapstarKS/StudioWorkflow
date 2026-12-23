import unittest
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import mock

from studioworkflow import mac_windows, studio


class RestartServersTest(unittest.TestCase):
    def setUp(self):
        self.workspace = SimpleNamespace(config={"places": {"main": {"place_id": 1}, "hub": {"place_id": 2}}})

    def test_unknown_place_is_rejected_before_any_call(self):
        with mock.patch.object(studio.packages, "read_key") as read_key:
            with self.assertRaises(ValueError):
                studio.restart_servers(self.workspace, ["main", "nope"])
            read_key.assert_not_called()

    def test_dry_run_sends_nothing_and_clamps_bleed(self):
        with mock.patch.object(studio.packages, "read_key", return_value="k"), \
                mock.patch.object(studio, "universe_of", return_value=9), \
                mock.patch.object(studio.packages, "call") as call:
            result = studio.restart_servers(self.workspace, ["main", "hub"], bleed_minutes=500)
        call.assert_not_called()
        self.assertEqual(result["state"], "dry_run")
        self.assertEqual(result["request"], {"placeIds": [1, 2], "closeAllVersions": False,
                                             "bleedOffServers": True, "bleedOffDurationMinutes": 60})

    def test_confirm_posts_to_the_universe(self):
        with mock.patch.object(studio.packages, "read_key", return_value="k"), \
                mock.patch.object(studio, "universe_of", return_value=9), \
                mock.patch.object(studio.packages, "call", return_value={}) as call:
            result = studio.restart_servers(self.workspace, ["main"], confirm=True)
        request = call.call_args.args[0]
        self.assertEqual(request.full_url, "https://apis.roblox.com/cloud/v2/universes/9:restartServers")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(result["state"], "restart_requested")


if __name__ == "__main__":
    unittest.main()


class KeyCheckTest(unittest.TestCase):
    workspace = SimpleNamespace(config={"places": {"main": {"place_id": 1}}})

    def test_missing_key_explains_how_to_create_one(self):
        with mock.patch.object(studio.packages, "read_key", side_effect=ValueError("Set package_api_key_file")):
            result = studio.key_check(self.workspace)
        self.assertFalse(result["ok"])
        self.assertIn("dashboard/credentials", result["fix"])

    def test_reports_missing_scope_and_place_access(self):
        scopes = {"name": "k", "enabled": True, "expired": False,
                  "scopes": [{"name": "asset", "operations": ["read", "write"]},
                             {"name": "universe-places", "operations": ["write"]},
                             {"name": "legacy-asset", "operations": ["manage"]},
                             {"name": "universe", "operations": ["write"], "universeIds": ["8"]}]}
        with mock.patch.object(studio.packages, "read_key", return_value="k"), \
                mock.patch.object(studio.packages, "call", return_value=scopes), \
                mock.patch.object(studio, "universe_of", return_value=9), \
                mock.patch.object(studio, "window_title", side_effect=RuntimeError("403")), \
                mock.patch.object(studio, "latest_saved_version", return_value=1):
            result = studio.key_check(self.workspace)
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing"], ["universe:write for universe 9 (servers-restart)", "access to place main"])
        self.assertIn('Edit the key "k"', result["fix"])


class PublishTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = SimpleNamespace(state=Path(directory.name),
                                         config={"places": {"main": {"place_id": 1}, "test": {"place_id": 2}}})

    def run_publish(self, safe=True, **kwargs):
        saved = {"latest_version": 40, "safe_to_close": safe}
        audit = {"state": "available", "paths": [], "snapshots": {}}
        history = {"places": {"main": {"last_publication": None, "last_known_cloud_version": None}}}
        kwargs.setdefault("only", [])
        with mock.patch.object(studio.packages, "read_key", return_value="k"), \
                mock.patch.object(studio.publication, "payload_diff", return_value=audit), \
                mock.patch.object(studio.publication, "publication_history", return_value=history), \
                mock.patch.object(studio.publication, "record_cloud_version"), \
                mock.patch.object(studio.publication, "record_publication", return_value={}), \
                mock.patch.object(studio, "universe_of", return_value=9), \
                mock.patch.object(studio, "save_status", return_value=saved) as status, \
                mock.patch.object(studio, "latest_saved_version", return_value=7), \
                mock.patch.object(studio, "studio_pids", return_value=[]), \
                mock.patch.object(studio, "download_place", return_value=b"<roblox!x") as download, \
                mock.patch.object(studio, "upload_place", return_value=8) as upload:
            return studio.publish_place(self.workspace, "main", **kwargs), status, download, upload

    def test_dry_run_does_not_download_or_upload(self):
        result, _, download, upload = self.run_publish(source="test")
        self.assertEqual(result["state"], "dry_run")
        download.assert_not_called()
        upload.assert_not_called()

    def test_promotes_saved_test_version_to_main(self):
        result, status, download, upload = self.run_publish(source="test", confirm=True)
        status.assert_called_once_with(self.workspace, "test")
        download.assert_called_once_with("k", 2, 40)
        upload.assert_called_once_with("k", 9, 1, b"<roblox!x")
        self.assertEqual((result["state"], result["published_version"], result["previous_published_version"]),
                         ("published", 8, 7))

    def test_refuses_unsaved_source(self):
        result, _, download, _ = self.run_publish(safe=False, confirm=True)
        self.assertEqual(result["state"], "not_saved")
        download.assert_not_called()


MINE = {"id": "mine", "placeId": 5, "mode": "Edit"}
HOME = {"id": "home", "name": "", "mode": "Unavailable", "state": "Place is not open"}
LIST = {"name": "list_roblox_studios"}
SAVE = {"name": "save_place", "inputSchema": {"properties": {"studio_id": {}, "notes": {}}}}
STATE = {"name": "get_studio_state", "inputSchema": {"properties": {"studio_id": {}}}}
STOPPED = {"mode": "Edit", "availableDataModelTypes": ["Edit"]}


class FakeMCP:
    def __init__(self, studios, saved, state=None, catalog=None):
        self.studios, self.saved, self.calls = studios, saved, []
        self.state = state
        self.catalog = catalog if catalog is not None else {"tools": [LIST, SAVE] + ([STATE] if state is not None else [])}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def request(self, method, params):
        assert (method, params) == ("tools/list", {})
        return self.catalog

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "list_roblox_studios":
            return {"studios": self.studios() if callable(self.studios) else self.studios}
        result = {"get_studio_state": self.state, "save_place": self.saved}[name]
        if isinstance(result, Exception):
            raise result
        return result


class SaveTest(unittest.TestCase):
    workspace = SimpleNamespace(config={"places": {"main": {"place_id": 5}}})

    def setUp(self):
        self.enterContext(mock.patch.object(studio, "Progress"))

    def run_save(self, studios, saved, *, state=None, catalog=None, **kwargs):
        fake = FakeMCP(studios, saved, state, catalog)
        with mock.patch.object(studio, "studio_mcp_command", return_value=["mcp"]), \
                mock.patch.object(studio, "StudioMCP", return_value=fake), \
                mock.patch.object(studio, "_mac_action") as menu, \
                mock.patch.object(studio.packages, "read_key", side_effect=AssertionError("unexpected fallback")), \
                mock.patch.object(studio, "wait_for_autosave") as autosave:
            result = studio.save_place(self.workspace, "main", **kwargs)
        autosave.assert_not_called()
        menu.assert_not_called()
        return result, fake.calls

    def test_saves_the_studio_of_this_place(self):
        studios = [{"id": "other", "placeId": 9}, HOME, MINE]
        result, calls = self.run_save(studios, {"status": "Saved", "version": 41}, notes="rework")
        self.assertEqual(calls, [("list_roblox_studios", {}), ("list_roblox_studios", {}),
                                 ("save_place", {"studio_id": "mine", "notes": "rework"})])
        self.assertEqual((result["state"], result["version"], result["via"]), ("saved", 41, "studio-mcp"))

    def test_maps_statuses_and_keeps_the_message(self):
        result, _ = self.run_save([MINE], {"status": "Busy", "message": "playtest"})
        self.assertEqual((result["state"], result["message"]), ("busy", "playtest"))

    def test_not_open_does_not_save(self):
        result, calls = self.run_save([{"id": "other", "placeId": 9}], {"status": "Saved"})
        self.assertEqual(result["state"], "not_open")
        self.assertEqual([name for name, _ in calls], ["list_roblox_studios"])

    def test_only_an_unambiguous_start_page_can_be_skipped(self):
        self.assertEqual(self.run_save([HOME], {})[0]["state"], "not_open")
        for extra in (dict(HOME, id="mine"), dict(MINE, id="untrimmed "), dict(MINE, id="also"),
                      dict(MINE, id="also", placeId="005"), dict(MINE, id="also", file="local.rbxl")):
            with self.subTest(extra=extra):
                result, calls = self.run_save([MINE, extra], {"status": "Saved"})
                self.assertEqual(result["state"], "needs_user_action")
                self.assertEqual(calls, [("list_roblox_studios", {})])

    def test_an_unreadable_session_of_another_game_blocks_only_while_this_place_is_not_found(self):
        for extra in (dict(HOME, name="Local"), dict(HOME, state="Loading"), dict(HOME, placeId=0),
                      dict(HOME, file="local.rbxl"), dict(HOME, isPlaying=True), {"id": "unknown"},
                      {"id": "other", "placeId": True}, {"id": "other", "placeId": 9, "file": "local.rbxl"}):
            for rows in ([MINE, extra], [extra, MINE]):
                with self.subTest(rows=rows):
                    result, calls = self.run_save(rows, {"status": "Saved", "version": 3})
                    self.assertEqual(result["state"], "saved")
                    self.assertEqual(calls[-1], ("save_place", {"studio_id": "mine"}))
            with self.subTest(alone=extra):
                result, calls = self.run_save([{"id": "third", "placeId": 9}, extra], {"status": "Saved"})
                self.assertEqual(result["state"], "needs_user_action")
                self.assertEqual(calls, [("list_roblox_studios", {})])

    def test_local_or_unsaved_place_cannot_be_saved_by_cloud_id_or_name(self):
        for row in ({"id": "mine", "name": "main", "mode": "Edit"}, dict(MINE, placeId=0),
                    dict(MINE, persistedToCloud=False), dict(MINE, file="local.rbxl")):
            with self.subTest(row=row):
                result, calls = self.run_save([row], {"status": "Saved"})
                self.assertEqual(result["state"], "needs_user_action")
                self.assertIn("manually", result["message"])
                self.assertEqual(calls, [("list_roblox_studios", {})])

    def test_unavailable_activity_is_not_inferred_from_edit_datamodel(self):
        for fields in ({}, {"datamodel_type": "Edit"}, {"availableDataModelTypes": ["Edit"]},
                       {"mode": "Unavailable"}, {"mode": "Edit", "state": "Loading"}):
            with self.subTest(fields=fields):
                row = {"id": "mine", "placeId": 5, **fields}
                result, calls = self.run_save([row], {"status": "Saved"})
                self.assertEqual(result["state"], "needs_user_action")
                self.assertEqual(calls, [("list_roblox_studios", {})])

    def test_edit_available_during_play_never_authorizes_save(self):
        for signal in ({"mode": "Play"}, {"state": "Paused"}, {"playState": "Running"},
                       {"isPlaying": True}, {"available_datamodel_types": ["Edit", "Client", "Server"]}):
            with self.subTest(signal=signal):
                row = {**MINE, "datamodel_type": "Edit", **signal}
                result, calls = self.run_save([row], {"status": "Saved"}, state=STOPPED)
                self.assertIn(result["state"], ("busy", "needs_user_action"))
                self.assertNotIn("save_place", [name for name, _ in calls])

    def test_explicit_stopped_state_for_same_id_can_complete_a_sparse_listing(self):
        row = {"id": "mine", "placeId": "005"}
        state = {"studio_id": "mine", "placeId": 5, "playState": "Stopped", "availableDataModelTypes": ["Edit"]}
        result, calls = self.run_save([HOME, row], {"status": "NotNeeded"}, state=state)
        self.assertEqual(result["state"], "nothing_new")
        self.assertEqual(calls, [("list_roblox_studios", {}), ("get_studio_state", {"studio_id": "mine"}),
                                 ("list_roblox_studios", {}), ("save_place", {"studio_id": "mine"})])

    def test_advertised_state_must_be_conclusive_even_when_list_says_edit(self):
        for state in ({}, {"mode": "Edit"}, {"datamodel_type": "Edit"}, {"mode": "Edit", "state": "Playing"},
                      {"isPlaying": "false"}, {"isPlaying": False, "isPaused": True},
                      dict(STOPPED, studioId="other"), dict(STOPPED, placeId=6), dict(STOPPED, success=False),
                      {"mode": "Edit", "availableDataModelTypes": ["Edit", "Server"]},
                      TimeoutError(), studio.StudioMCPError("unavailable")):
            with self.subTest(state=state):
                result, calls = self.run_save([MINE], {"status": "Saved"}, state=state)
                self.assertIn(result["state"], ("busy", "needs_user_action"))
                self.assertEqual(calls, [("list_roblox_studios", {}), ("get_studio_state", {"studio_id": "mine"})])

    def test_recheck_rejects_switched_session_place_or_play_after_probe(self):
        for rows in ([], [HOME], [dict(MINE, id="new")], [dict(MINE, placeId=6)],
                     [dict(MINE, mode="Play")], [MINE, dict(MINE, id="also")]):
            with self.subTest(rows=rows):
                listing = mock.Mock(side_effect=[[MINE], rows])
                result, calls = self.run_save(listing, {"status": "Saved"}, state=STOPPED)
                self.assertIn(result["state"], ("busy", "needs_user_action"))
                self.assertEqual([name for name, _ in calls], ["list_roblox_studios", "get_studio_state",
                                                               "list_roblox_studios"])

    def test_unverified_catalog_cannot_authorize_a_default_session_or_fallback(self):
        for catalog in ({"tools": [LIST, SAVE, STATE, STATE]}, {"tools": [LIST, SAVE], "nextCursor": "more"},
                        {"tools": [LIST], "isError": True}, {"tools": [LIST, SAVE], "ok": 1},
                        {"tools": [LIST, SAVE, {"name": "get_studio_state"}]},
                        {"tools": [LIST, {"name": "save_place"}]}, {"tools": [SAVE]}):
            with self.subTest(catalog=catalog):
                result, calls = self.run_save([MINE], {"status": "Saved"}, catalog=catalog)
                self.assertEqual(result["state"], "needs_user_action")
                self.assertEqual(calls, [])

    def test_manual_save_request_and_conflicting_save_receipt_do_not_retry(self):
        for reply, expected in (({"status": "NeedsUserAction", "message": "Save once"}, "needs_user_action"),
                                ({"status": "Saved", "placeId": 6}, "unconfirmed")):
            with self.subTest(reply=reply):
                result, calls = self.run_save([MINE], reply)
                self.assertEqual(result["state"], expected)
                self.assertEqual(calls.count(("save_place", {"studio_id": "mine"})), 1)

    def test_ambiguous_missing_id_and_play_mode_do_not_save(self):
        mine = {**MINE, "id": "first"}
        for sessions, state in (([mine, {**mine, "id": "second"}], "needs_user_action"),
                                ([mine, {**mine, "placeId": 9}], "needs_user_action"),
                                ([mine, {}], "failed"),
                                ([{"placeId": 5}], "needs_user_action"),
                                ([{**mine, "datamodel_type": "Server"}], "busy")):
            with self.subTest(sessions=sessions):
                result, calls = self.run_save(sessions, {"status": "Saved"})
                self.assertEqual(result["state"], state)
                self.assertEqual(len(calls), 1)

    def test_no_second_save_after_lost_response_or_protocol_error(self):
        for platform in ("Windows", "Darwin"):
            for response, state in ((TimeoutError("lost"), "unconfirmed"), (BrokenPipeError(), "unconfirmed"),
                                    ({"status": "unexpected"}, "unconfirmed"),
                                    (studio.StudioMCPError("not allowed"), "failed")):
                with self.subTest(platform=platform, response=response), \
                        mock.patch.object(studio.platform, "system", return_value=platform):
                    result, calls = self.run_save([{**MINE, "placeId": "5"}], response)
                    self.assertEqual(result["state"], state)
                    self.assertEqual([name for name, _ in calls], ["list_roblox_studios"] * 2 + ["save_place"])

    def test_handshake_timeout_does_not_authorize_mac_menu(self):
        with mock.patch.object(studio, "studio_mcp_command", return_value=["mock"]), \
                mock.patch.object(studio, "StudioMCP") as client, \
                mock.patch.object(studio.platform, "system", return_value="Darwin"), \
                mock.patch.object(studio, "_mac_save", return_value={"state": "not_open"}) as menu:
            client.return_value.__enter__.side_effect = TimeoutError()
            result = studio.save_place(self.workspace, "main")
        menu.assert_not_called()
        self.assertEqual(result["state"], "needs_user_action")

    def test_session_enumeration_timeout_blocks_all_fallbacks(self):
        with mock.patch.object(studio, "studio_mcp_command", return_value=["mock"]), \
                mock.patch.object(studio, "StudioMCP") as client, \
                mock.patch.object(studio, "_mac_save") as menu, \
                mock.patch.object(studio, "wait_for_autosave") as autosave:
            call = client.return_value.__enter__.return_value.call_tool
            client.return_value.__enter__.return_value.request.return_value = {"tools": [LIST, SAVE]}
            call.side_effect = TimeoutError("list failed")
            result = studio.save_place(self.workspace, "main")
        self.assertEqual(result["state"], "needs_user_action")
        call.assert_called_once_with("list_roblox_studios", {})
        menu.assert_not_called()
        autosave.assert_not_called()

    def test_direct_mcp_save_rechecks_identity_after_the_window_guard(self):
        fake = FakeMCP([MINE], {"status": "Saved"}, state=STOPPED)

        def switch():
            fake.studios = [dict(MINE, placeId=7), dict(MINE, id="new")]

        with mock.patch.object(studio, "studio_mcp_command", return_value=["mock"]), \
                mock.patch.object(studio, "StudioMCP", return_value=fake):
            result = studio.mcp_save("main", 5, before_save=switch)
        self.assertEqual(result["state"], "needs_user_action")
        self.assertEqual([name for name, _ in fake.calls], ["list_roblox_studios", "get_studio_state",
                                                            "list_roblox_studios"])

    def test_pid_access_lost_during_studio_mcp_lookup_blocks_the_save(self):
        fake = FakeMCP([MINE], {"status": "Saved"})
        selected = mock.Mock()
        selected.access = studio._StudioAccess(fake, 5)
        selected.verify.side_effect = PermissionError()
        with mock.patch.object(studio, "studio_mcp_command", return_value=["mock"]), \
                mock.patch.object(studio, "StudioMCP", return_value=fake), \
                mock.patch.object(studio, "_mac_save") as menu, \
                mock.patch.object(studio, "wait_for_autosave") as autosave, \
                self.assertRaises(studio._StudioUnsafe):
            studio.save_place(self.workspace, "main", _selection=selected)
        self.assertEqual(fake.calls, [("list_roblox_studios", {})])
        menu.assert_not_called()
        autosave.assert_not_called()

    def test_falls_back_to_autosave_without_studio_mcp(self):
        report = studio.Progress.return_value.__enter__.return_value
        # The saved version is older than the last script edit, so nothing proves a save.
        older = {"safe_to_close": False, "latest_version": 4}
        clock = SimpleNamespace(monotonic=lambda: 100.0, sleep=mock.Mock())
        with mock.patch.object(studio, "studio_mcp_command", return_value=None), \
                mock.patch.object(studio.platform, "system", return_value="Windows"), \
                mock.patch.object(studio, "time", clock), \
                mock.patch.object(studio, "StudioMCP") as client, \
                mock.patch.object(studio, "_mac_action") as menu, \
                mock.patch.object(studio.packages, "call") as cloud, \
                mock.patch.object(studio, "save_status", return_value=older) as status, \
                mock.patch.object(studio, "wait_for_autosave", wraps=studio.wait_for_autosave) as autosave:
            result = studio.save_place(self.workspace, "main")
        autosave.assert_called_once_with(self.workspace, "main", 0)
        status.assert_called_once_with(self.workspace, "main")
        clock.sleep.assert_not_called()
        for write in (client, menu, cloud):
            write.assert_not_called()
        note = result.pop("note")
        self.assertEqual(result, {"place": "main", "via": "autosave", "state": "waiting_for_autosave",
                                  "save_status": older})
        self.assertIn("StudioMCP not found", note)
        self.assertIn("saved nothing and did not wait", note)
        self.assertEqual(report.update.call_args_list, [mock.call("connecting_studio_mcp"),
                                                        mock.call("checking_saved_version"),
                                                        mock.call("waiting_for_autosave")])
        # Asked for explicitly, the long wait and its result are what they were.
        report.update.reset_mock()
        with mock.patch.object(studio, "studio_mcp_command", return_value=None), \
                mock.patch.object(studio.platform, "system", return_value="Windows"), \
                mock.patch.object(studio, "wait_for_autosave", return_value={"state": "saved"}) as autosave:
            result = studio.save_place(self.workspace, "main", autosave_wait=300)
        autosave.assert_called_once_with(self.workspace, "main", 300)
        self.assertEqual(result["state"], "saved")
        self.assertIn("StudioMCP not found", result["note"])
        self.assertEqual(report.update.call_args_list, [mock.call("connecting_studio_mcp"),
                                                        mock.call("waiting_for_autosave", timeout_seconds=300),
                                                        mock.call("saved")])


class StudioMCPTest(unittest.TestCase):
    def test_reads_tool_result_from_text_content(self):
        client = studio.StudioMCP.__new__(studio.StudioMCP)
        client.request = mock.Mock(return_value={"content": [{"type": "text", "text": '{"status": "NotNeeded"}'}]})
        self.assertEqual(client.call_tool("save_place", {}), {"status": "NotNeeded"})

    def test_tool_error_raises(self):
        client = studio.StudioMCP.__new__(studio.StudioMCP)
        client.request = mock.Mock(return_value={"isError": True, "content": [{"type": "text", "text": "no studio"}]})
        with self.assertRaises(RuntimeError):
            client.call_tool("save_place", {})


class WindowsPidTest(unittest.TestCase):
    def test_matches_command_line_or_window_title(self):
        processes = [(11, ["Other - Roblox Studio"], "RobloxStudioBeta.exe -task EditPlace -placeId 99"),
                     (12, [], "RobloxStudioBeta.exe --protocolString roblox-studio:1+task:EditPlace+placeId:5+universeId:3"),
                     (13, ["Output", "Game - Roblox Studio"], "RobloxStudioBeta.exe"),
                     (14, [], "RobloxStudioBeta.exe -placeId 55"),
                     (16, ["Other - Roblox Studio"], "RobloxStudioBeta.exe -placeId 5"),
                     (15, [], "")]  # another user's elevated Studio: no readable command line
        with mock.patch.object(studio.os, "name", "nt"), \
                mock.patch.object(studio, "windows_studio_processes", return_value=processes), \
                mock.patch.object(studio.subprocess, "run") as run:
            self.assertEqual(studio.studio_pids(5, "Game - Roblox Studio"), [12, 13])
            self.assertEqual(studio.studio_pids(5), [12, 16])
        run.assert_not_called()


class MacPidTest(unittest.TestCase):
    def test_batch_open_distinguishes_places_with_shared_id_prefix(self):
        studio_app = "/Applications/RobloxStudio.app/Contents/MacOS/RobloxStudio"
        listing = f"101 {studio_app} +placeId:50\n102 {studio_app} +placeId:5\n"
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio.mac_process, "studio_pids", side_effect=OSError), \
                mock.patch.object(studio, "mac_studio_windows", return_value=None), \
                mock.patch.object(studio.subprocess, "run", return_value=SimpleNamespace(stdout=listing)):
            self.assertEqual(studio.studio_pids(5), [102])

    def test_window_title_wins_over_launch_arguments(self):
        studio_app = "/Applications/RobloxStudio.app/Contents/MacOS/RobloxStudio"
        # 101 was launched for place 5 but now shows another place. 102 was opened by hand and shows place 5.
        # 103 has no readable windows, so its launch argument decides.
        listing = f"101 {studio_app} -protocolString roblox-studio:1+placeId:5\n102 {studio_app}\n" \
                  f"103 {studio_app} +placeId:5\n104 /usr/bin/other +placeId:5\n"
        windows = {101: ["Other - Roblox Studio"], 102: ["Game - Roblox Studio"]}
        with mock.patch.object(studio.os, "name", "posix"), \
                mock.patch.object(studio.mac_process, "studio_pids", side_effect=OSError), \
                mock.patch.object(studio, "mac_studio_windows", return_value=windows), \
                mock.patch.object(studio.subprocess, "run", return_value=SimpleNamespace(stdout=listing)):
            self.assertEqual(studio.studio_pids(5, "Game - Roblox Studio"), [102, 103])

    def test_reads_studio_windows_through_accessibility(self):
        shown = {11: [mac_windows.Window("Game - Roblox Studio", False), mac_windows.Window("", False)], 12: []}

        def windows(pid):
            if pid == 13:
                raise OSError("busy")
            return shown[pid]

        with mock.patch.object(studio, "_mac_commands", return_value={11: "", 12: "", 13: ""}), \
                mock.patch.object(mac_windows, "windows", side_effect=windows), \
                mock.patch.object(mac_windows, "trusted", return_value=True) as trusted:
            self.assertEqual(studio.mac_studio_windows(), {11: ["Game - Roblox Studio"], 12: []})
            trusted.return_value = False
            self.assertIsNone(studio.mac_studio_windows())
