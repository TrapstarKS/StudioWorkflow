"""Synthetic observer identities, StudioMCP sessions and background builds."""

import json
import os
from contextlib import chdir
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import binaries, mac_process, mcp, studio


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = {"places": {"main": {"place_id": 7}, "other": {"place_id": "8"}}}
        with mock.patch.object(mcp, "read_config", return_value=config):
            self.game = mcp.Game(root)
        self.game.state.mkdir()
        self.calls = self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))


class ObserverIdentityTests(WorkspaceTest):
    def test_darwin_probes_directly_and_keeps_an_inaccessible_observer_and_lease(self):
        self.enterContext(mock.patch.object(mcp.sys, "platform", "darwin"))
        self.enterContext(mock.patch.object(mcp, "pid_alive", side_effect=AssertionError("unexpected PID probe")))
        probe = self.enterContext(mock.patch.object(mac_process, "process_identity", return_value=(None, None)))
        record = {"pid": os.getpid() + 1, "started": 100, "exe": "other"}
        status = self.game.state / "tc-main.json"
        status.write_text(json.dumps(dict(record, state="live")), encoding="utf-8")
        directory = mcp.lease_directory(self.game, "main")
        directory.mkdir()
        lease = directory / f"{record['pid']}.json"
        lease.write_text(json.dumps(record), encoding="utf-8")
        with (mock.patch.object(mcp, "observer_build_age", return_value=None), mock.patch.object(mcp, "spawn") as spawn,
              mock.patch.object(self.game, "bridge_alive", return_value=True)):
            joined = mcp.tool_connect(self.game, {"place": "main"})
            self.assertTrue(joined["already_running"])
            self.assertEqual(joined["users"], 2)
            self.assertTrue(mcp.tool_disconnect(self.game, {"place": "main"})["shared"])
            spawn.assert_not_called()
        self.assertTrue(lease.exists())
        self.assertFalse((self.game.state / "tc-main.stop").exists())
        probe.return_value = None
        self.assertEqual(self.game.observer_status("main")["state"], "exited")
        self.assertEqual(mcp.live_leases(self.game, "main"), [])
        self.assertFalse(lease.exists())

    def test_reuse_within_five_seconds_only_compares_precise_creation_times(self):
        with mock.patch.object(mcp, "process_identity", return_value=("Python", 100.125)) as identity:
            self.assertEqual(mcp.hold_lease(self.game, "main"), 1)
            lease, = mcp.live_leases(self.game, "main")
            self.assertEqual(lease["started"], 100.125)
            identity.return_value = (None, None)
            self.assertEqual(mcp.live_leases(self.game, "main"), [lease])
            identity.return_value = ("python", 100.25)
            self.assertFalse(mcp.process_matches(lease))
            self.assertEqual(mcp.live_leases(self.game, "main"), [])
            self.assertTrue(mcp.process_matches({"pid": 42}))
            self.assertTrue(mcp.process_matches({"pid": 42, "exe": "Python", "started": 112}))
            self.assertTrue(mcp.process_matches({"pid": 42, "started": 100}))
            self.assertFalse(mcp.process_matches({"pid": 42, "started": 90}))
            self.assertFalse(mcp.process_matches({"pid": 42, "exe": "other"}))

    def test_windows_checks_liveness_before_the_name_and_linux_reads_both_at_once(self):
        with mock.patch.object(mcp.sys, "platform", "win32"), mock.patch.object(mcp, "os") as system, \
                mock.patch.object(mcp, "_windows_identity", return_value=("tc.exe", 100)) as windows:
            system.name = "nt"
            with mock.patch.object(mcp, "_windows_pid_alive", side_effect=[False, True]):
                self.assertIsNone(mcp.process_identity(42))
                self.assertEqual(mcp.process_identity(42), ("tc.exe", 100))
                windows.assert_called_once_with(42)
        with mock.patch.object(mcp.sys, "platform", "linux"), mock.patch.object(mcp, "_pid_state") as probe, \
                mock.patch("studioworkflow.linux.process_identity", side_effect=[None, ("tc", 100.25)]) as native:
            self.assertIsNone(mcp.process_identity(42))
            self.assertEqual(mcp.process_identity(42), ("tc", 100.25))
            self.assertEqual(native.call_count, 2)
            probe.assert_not_called()

    def test_unreadable_state_is_not_evidence_of_exit(self):
        with mock.patch.object(Path, "read_text", side_effect=PermissionError()), mock.patch.object(mcp, "spawn") as spawn:
            with self.assertRaisesRegex(mcp.ToolError, "permissions"):
                mcp.tool_connect(self.game, {"place": "main"})
            spawn.assert_not_called()


class ObserverLeaseTests(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.status = self.game.state / "tc-main.json"
        self.stop = self.game.state / "tc-main.stop"
        self.directory = mcp.lease_directory(self.game, "main")
        self.directory.mkdir()
        self.pid = os.getpid() + 1
        self.lease = self.directory / f"{self.pid}.json"
        self.own = self.directory / f"{os.getpid()}.json"
        self.identity = self.enterContext(mock.patch.object(mcp, "process_identity", return_value=(None, None)))
        self.spawn = self.enterContext(mock.patch.object(mcp, "spawn"))
        self.rebuild = self.enterContext(mock.patch.object(mcp, "rebuild_observer"))
        self.bridge = self.enterContext(mock.patch.object(self.game, "ensure_bridge"))
        self.probe = self.enterContext(mock.patch.object(self.game, "bridge_alive", return_value=False))
        self.cli = self.enterContext(mock.patch.object(self.game, "cli"))
        self.enterContext(mock.patch.object(mcp, "observer_binary_stale", return_value=True))
        self.enterContext(mock.patch.object(mcp, "observer_binary", return_value=Path("tc")))
        self.enterContext(mock.patch.object(mcp, "pause", side_effect=AssertionError("unexpected wait")))

    def assert_blocked(self):
        for action in (mcp.tool_connect, mcp.tool_disconnect):
            with self.assertRaises(mcp.ToolError):
                action(self.game, {"place": "main"})
        self.assertFalse(self.stop.exists())
        self.spawn.assert_not_called()
        self.rebuild.assert_not_called()
        self.probe.assert_not_called()
        self.bridge.assert_not_called()

    def test_invalid_observer_identity_never_becomes_an_exit(self):
        self.lease.write_text(json.dumps({"pid": self.pid}), encoding="utf-8")
        for state in ("{", "[]", "{}", '{"state":"unknown"}', '{"state":"live","pid":9,"alias":"other"}',
                      '{"state":"live","pid":99,"pid":9}', '{"state":"live","state":"stopped","pid":9}',
                      '{"state":"live","pid":9,"place_id":8}', '{"state":"live","pid":9,"started":NaN}',
                      *(json.dumps({"state": s}) for s in mcp.LIVE_STATES),
                      *(json.dumps({"state": "live", "pid": v}) for v in (None, True, -1, 0, 1.5, "9", 2**64))):
            with self.subTest(state=state):
                self.status.write_text(state, encoding="utf-8")
                self.assert_blocked()
                self.assertTrue(self.lease.exists())
                self.assertEqual(self.status.read_text(encoding="utf-8"), state)
        self.identity.assert_not_called()

    def test_uncertain_lease_blocks_a_new_observer_and_a_normal_stop(self):
        for raw in ("{", "[]", "{}", '{"pid":false}', '{"pid":0}', '{"pid":-1}', '{"pid":"1"}',
                    '{"pid":1,"pid":' + str(self.pid) + '}',
                    json.dumps({"pid": self.pid + 1}), json.dumps({"pid": self.pid, "exe": []}),
                    json.dumps({"pid": self.pid, "process_started": float("inf")})):
            with self.subTest(raw=raw):
                self.lease.write_text(raw, encoding="utf-8")
                self.status.unlink(missing_ok=True)
                self.assert_blocked()
                self.status.write_text('{"state":"live","pid":123}', encoding="utf-8")
                self.assert_blocked()
                self.assertEqual(self.lease.read_text(encoding="utf-8"), raw)
        self.assertEqual({call.args[0] for call in self.identity.call_args_list}, {123})

    def test_unreadable_lease_directory_does_not_look_empty(self):
        self.lease.write_text(json.dumps({"pid": self.pid}), encoding="utf-8")
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError()):
            self.assert_blocked()
            self.status.write_text('{"state":"live","pid":123}', encoding="utf-8")
            self.assert_blocked()
        self.assertTrue(self.lease.exists())

    def test_another_pid_in_our_file_is_neither_replaced_nor_released(self):
        raw = json.dumps({"pid": self.pid})
        self.own.write_text(raw, encoding="utf-8")
        self.status.write_text('{"state":"live","pid":123}', encoding="utf-8")
        self.assert_blocked()
        self.assertEqual(self.own.read_text(encoding="utf-8"), raw)

    def test_missing_status_does_not_clear_a_legacy_lease(self):
        self.lease.write_text(json.dumps({"pid": self.pid}), encoding="utf-8")
        self.assert_blocked()
        with self.assertRaisesRegex(mcp.ToolError, "status is missing"):
            mcp.tool_studio(self.game, {"place": "main", "action": "open"})
        self.bridge.assert_not_called()
        self.cli.assert_not_called()
        self.assertTrue(self.lease.exists())
        self.status.write_text('{"state":"stopped"}', encoding="utf-8")
        self.assertFalse(mcp.tool_disconnect(self.game, {"place": "main"})["stopped"])
        self.assertTrue(self.lease.exists())
        self.identity.return_value = None
        self.assertEqual(mcp.live_leases(self.game, "main"), [])
        self.assertFalse(self.lease.exists())

    def test_startup_never_overwrites_new_status_or_ignores_new_uncertainty(self):
        for path in (self.status, self.lease):
            with self.subTest(path=path.name):
                self.bridge.side_effect = lambda: path.write_text("{", encoding="utf-8")
                with self.assertRaises(mcp.ToolError):
                    mcp.tool_connect(self.game, {"place": "main", "rebuild": False})
                self.spawn.assert_not_called()
                self.assertEqual(path.read_text(encoding="utf-8"), "{")
                path.unlink()

    def test_lease_replaced_while_checking_expiry_survives(self):
        self.lease.write_text(json.dumps({"pid": self.pid}), encoding="utf-8")
        updated = json.dumps({"pid": self.pid, "process_started": 200})

        def replace(_):
            temp = self.directory / "lease.tmp"
            temp.write_text(updated, encoding="utf-8")
            temp.replace(self.lease)
            return None

        self.identity.side_effect = replace
        with self.assertRaisesRegex(mcp.ToolError, "changed"):
            mcp.tool_disconnect(self.game, {"place": "main"})
        self.assertEqual(self.lease.read_text(encoding="utf-8"), updated)

    def test_explicit_force_only_releases_uncertain_leases_after_verified_stop(self):
        self.status.write_text('{"state":"live","pid":123}', encoding="utf-8")
        self.lease.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(mcp.ToolError, "force"):
            mcp.tool_disconnect(self.game, {"place": "main", "force": "true"})
        self.assertFalse(self.stop.exists())
        with mock.patch.object(mcp.time, "monotonic", side_effect=[0, 31, 31]):
            self.assertFalse(mcp.tool_disconnect(self.game, {"place": "main", "force": True})["stopped"])
        self.assertTrue(self.lease.exists())
        self.identity.side_effect = [(None, None), None, None]
        self.assertTrue(mcp.tool_disconnect(self.game, {"place": "main", "force": True})["stopped"])
        self.assertFalse(self.lease.exists())


def proxy_with(*properties, name="action"):
    proxy = mock.MagicMock(closed=False, failure=None)
    proxy.process.poll.return_value = None
    proxy.__enter__.return_value = proxy
    proxy.close.side_effect = lambda: setattr(proxy, "closed", True)
    schema = {"name": name, "inputSchema": {"properties": {key: {} for key in properties}}}
    proxy.call_tool.return_value = {"studios": [{"placeId": "007", "id": "one"}]}

    def request(method, params):
        if method == "tools/list":
            return {"tools": [schema]}
        return {"structuredContent": params["arguments"]}

    proxy.request.side_effect = request
    return proxy


class StudioProxyTests(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.proxy = proxy_with("studio_id", "datamodel_type")
        self.discover = self.enterContext(mock.patch.object(studio, "studio_mcp_command", return_value=["launcher"]))
        self.launch = self.enterContext(mock.patch.object(studio, "StudioMCP", return_value=self.proxy))
        self.addCleanup(self.game.close)

    def call(self, **arguments):
        return mcp.call_tool(self.game, "studio_call", {"place": "main", "tool": "action", "arguments": arguments})

    def assert_no_action(self, proxy):
        self.assertFalse(any(call.args[0] == "tools/call" for call in proxy.request.call_args_list))

    def test_discovery_and_permissions_give_recovery_for_both_platforms(self):
        self.discover.return_value = None
        for absent, message in ((None, "Windows.*macOS"), ("no Linux version", "no Linux version")):
            with mock.patch.object(mcp, "studio_absent", return_value=absent), \
                    self.assertRaisesRegex(mcp.ToolError, message):
                self.game.studio_tools()
        self.launch.assert_not_called()
        self.discover.return_value = ["launcher"]
        self.launch.side_effect = PermissionError()
        with self.assertRaisesRegex(mcp.ToolError, "permissions"):
            self.call()
        self.assertIsNone(self.game._studio)
        self.assertIsNone(self.game._studio_tools)

    def test_closed_failed_or_exited_proxy_reloads_the_schema_even_without_refresh(self):
        for failure in ("closed", "EOF", "exit"):
            with self.subTest(failure=failure):
                old, new = proxy_with(name="old"), proxy_with("studio_id")
                self.launch.side_effect = [old, new]
                self.assertEqual(self.game.studio_tools()[0]["name"], "old")
                if failure == "exit":
                    old.process.poll.return_value = 0
                elif failure == "closed":
                    old.closed = True
                else:
                    old.failure = "EOF"
                self.assertEqual(self.call(), {"studio_id": "one"})
                old.close.assert_called_once()
                self.assert_no_action(old)
                new.call_tool.assert_called_once_with("list_roblox_studios", {})
                self.game.close()
                self.game.close()
                new.close.assert_called_once()
                self.assertIsNone(self.game._studio_tools)

    def test_eof_after_listing_never_forwards_an_old_id_to_the_next_proxy(self):
        def disconnect(*_):
            self.proxy.failure = "EOF"
            return {"studios": [{"placeId": 7, "id": "old"}]}

        self.proxy.call_tool.side_effect = disconnect
        with self.assertRaisesRegex(mcp.ToolError, "disconnected"):
            self.call()
        self.launch.assert_called_once_with(["launcher"], timeout=120)
        self.assert_no_action(self.proxy)
        self.launch.return_value = proxy_with("studio_id")
        self.assertEqual(self.call(), {"studio_id": "one"})

    def test_eof_during_discovery_discards_the_schema_without_automatic_reconnect(self):
        def disconnected(method, params):
            self.assertEqual(method, "tools/list")
            self.proxy.failure = "EOF"
            return {"tools": [{"name": "action"}]}

        self.proxy.request.side_effect = disconnected
        with self.assertRaisesRegex(mcp.ToolError, "disconnected"):
            self.call()
        self.assertIsNone(self.game._studio_tools)
        self.assert_no_action(self.proxy)
        self.launch.assert_called_once()
        self.launch.return_value = proxy_with("studio_id")
        self.assertEqual(self.call(), {"studio_id": "one"})
        self.proxy.close.assert_called_once()

    def test_failed_refresh_cannot_silently_restore_the_old_catalog(self):
        self.game.studio_tools()
        self.proxy.request.side_effect = studio.StudioMCPError("permission denied")
        with self.assertRaisesRegex(studio.StudioMCPError, "permission denied"):
            self.game.studio_tools(refresh=True)
        self.assertIsNone(self.game._studio_tools)
        with self.assertRaises(studio.StudioMCPError):
            self.call()
        self.proxy.call_tool.assert_not_called()
        self.assert_no_action(self.proxy)

    def test_tools_without_a_session_skip_listing_and_keep_their_arguments(self):
        other = self.launch.return_value = proxy_with()
        self.assertEqual(self.call(example=True), {"example": True})
        other.call_tool.assert_not_called()

    def test_unique_selection_and_explicit_context(self):
        self.assertEqual(self.call(), {"studio_id": "one", "datamodel_type": "Edit"})
        self.proxy.call_tool.return_value = {"studios": [{"id": "one", "placeId": 7}, {"id": "two", "placeId": "7"}]}
        with self.assertRaisesRegex(mcp.ToolError, "arguments.studio_id"):
            self.call()
        for context in ("Server", "Client"):
            self.assertEqual(self.call(studio_id="two", datamodel_type=context),
                             {"studio_id": "two", "datamodel_type": context})
        # A current explicit session needs no implicit choice between aliases.
        result = mcp.tool_studio_call(self.game, {"tool": "action", "arguments": {"studio_id": "one"}})
        self.assertEqual(result["studio_id"], "one")
        self.launch.assert_called_once()

    def test_explicit_window_without_alias_must_belong_to_this_game(self):
        self.proxy.call_tool.return_value = {"studios": [
            {"id": "foreign", "placeId": 9}, {"id": "one", "placeId": "007"},
            {"id": "other-a", "placeId": 8}, {"id": "other-b", "placeId": "008"},
        ]}
        with self.assertRaisesRegex(mcp.ToolError, "project"):
            mcp.call_tool(self.game, "studio_call", {"tool": "action", "arguments": {"studio_id": "foreign"}})
        with self.assertRaisesRegex(mcp.ToolError, "Choose a place"):
            mcp.call_tool(self.game, "studio_call", {"tool": "action"})
        with self.assertRaisesRegex(mcp.ToolError, "another place"):
            self.call(studio_id="other-b")
        self.assert_no_action(self.proxy)
        args = {"tool": "action", "arguments": {"studio_id": "other-b"}}
        self.assertEqual(mcp.call_tool(self.game, "studio_call", args),
                         {"studio_id": "other-b", "datamodel_type": "Edit"})

    def test_project_name_in_catalog_never_grants_access_to_foreign_window(self):
        catalog = mcp.Catalog(self.game.root)
        self.addCleanup(catalog.close)
        roots = {"alpha": self.game.root, "beta": self.game.root / "another"}
        roots["beta"].mkdir()
        configs = {roots["alpha"]: self.game.config, roots["beta"]: {"places": {"main": {"place_id": 9}}}}
        catalog.projects.read = lambda: {p: {"root": str(root)} for p, root in roots.items()}
        self.enterContext(mock.patch.object(mcp, "read_config", side_effect=lambda root: configs[root]))
        other = proxy_with("studio_id", "datamodel_type")
        self.launch.side_effect = [self.proxy, other]
        listing = {"studios": [{"id": "beta-window", "placeId": 9}, {"id": "alpha-window", "placeId": 8}]}
        self.proxy.call_tool.return_value = other.call_tool.return_value = listing

        def call(place, selected):
            args = {"tool": "action", "arguments": {"studio_id": selected}}
            if place is not None:
                args["place"] = place
            return mcp.call_tool(catalog, "studio_call", args)

        for place, selected in (("alpha", "beta-window"), ("alpha/main", "alpha-window"), ("beta", "alpha-window"),
                                ("main", "alpha-window"), (None, "alpha-window"), ("alpha/", "alpha-window")):
            with self.subTest(place=place, selected=selected), self.assertRaises(mcp.ToolError):
                call(place, selected)
        with mock.patch.dict(configs[roots["beta"]]["places"], {"alpha": {"place_id": 9}}, clear=True):
            with self.assertRaisesRegex(mcp.ToolError, "project/alias"):
                call("alpha", "beta-window")
        with mock.patch.dict(roots, {"alpha": self.game.root}, clear=True):
            with self.assertRaisesRegex(mcp.ToolError, "project"):
                call(None, "beta-window")
        self.assert_no_action(self.proxy)
        self.assert_no_action(other)
        self.assertEqual(call("alpha", "alpha-window")["studio_id"], "alpha-window")
        self.assertEqual(call("other", "alpha-window")["studio_id"], "alpha-window")
        self.assertEqual(call("beta/main", "beta-window")["studio_id"], "beta-window")

    def test_insufficient_or_ambiguous_project_cannot_authorize_explicit_id(self):
        for places in (None, {}, [], {"main": {}}, {"main": None}, {"main": {"place_id": True}},
                       {"main": {"place_id": "007"}, "duplicate": {"place_id": 7}}):
            with self.subTest(places=places):
                self.game.config["places"] = places
                with self.assertRaises(mcp.ToolError):
                    mcp.tool_studio_call(self.game, {"tool": "action", "arguments": {"studio_id": "one"}})
                with self.assertRaises(mcp.ToolError):
                    self.call(studio_id="one")
        self.proxy.call_tool.assert_not_called()
        self.assert_no_action(self.proxy)

    def test_unknown_mismatched_or_invalid_explicit_id_never_sends_the_action(self):
        for value in (True, 7, "", " ", " one", "one\n", None):
            with self.subTest(value=value), self.assertRaisesRegex(mcp.ToolError, "studio_id"):
                self.call(studio_id=value)
        self.launch.assert_not_called()
        self.proxy.call_tool.return_value = {"studios": [{"id": "one", "placeId": 8}]}
        with self.assertRaisesRegex(mcp.ToolError, "another place"):
            self.call(studio_id="one")
        with self.assertRaisesRegex(mcp.ToolError, "no longer"):
            self.call(studio_id="stale")
        self.assert_no_action(self.proxy)

    def test_invalid_or_duplicate_rows_cannot_hide_ambiguity(self):
        row = {"placeId": 7, "id": "one"}
        invalid = [None, {}, {"placeId": 7}, row, dict(row, placeId=8)]
        invalid.extend({"id": "two", "placeId": value} for value in (False, 7.0, None, "", " 7", "+7", 0, -1))
        invalid.extend(dict(row, id=value) for value in (False, 7, "", " ", None))
        for listing in [None, {}, {"studios": {}}, *({"studios": [row, bad]} for bad in invalid)]:
            with self.subTest(listing=listing), self.assertRaises(mcp.ToolError):
                self.proxy.call_tool.return_value = listing
                self.call(studio_id="one")
        # A window with no place yet is ambiguous only for a call that names no window.
        self.proxy.call_tool.return_value = {"studios": [row, {"id": "two"}]}
        with self.assertRaisesRegex(mcp.ToolError, "without a placeId"):
            self.call()
        with self.assertRaisesRegex(mcp.ToolError, "without a placeId"):
            self.call(studio_id="two")
        self.assert_no_action(self.proxy)

    def test_invalid_configured_id_is_not_coerced_to_another_place(self):
        self.game.config["places"]["main"]["place_id"] = True
        with self.assertRaisesRegex(mcp.ToolError, "placeId"):
            self.call()
        self.proxy.call_tool.assert_not_called()
        self.assert_no_action(self.proxy)

    def test_timeout_on_action_is_unconfirmed_and_never_replayed(self):
        self.game.studio_tools()
        self.proxy.request.reset_mock()
        self.proxy.request.side_effect = TimeoutError()
        with self.assertRaisesRegex(mcp.ToolError, "unconfirmed"):
            self.call()
        self.proxy.request.assert_called_once()
        self.proxy.close.assert_called_once()
        self.launch.assert_called_once()
        self.assertIsNone(self.game._studio_tools)

    def test_cancel_while_listing_closes_only_that_proxy_and_stops_the_action(self):
        self.calls.begin(33)

        def cancel(*_):
            self.calls.cancel(33)
            return {"studios": [{"placeId": 7, "id": "one"}]}

        self.proxy.call_tool.side_effect = cancel
        with self.assertRaisesRegex(mcp.ToolError, "cancelled"):
            self.call()
        self.assertFalse(self.calls.end())
        self.proxy.close.assert_called_once()
        self.assert_no_action(self.proxy)
        self.launch.assert_called_once()

    def test_no_reconnect_after_ambiguous_close(self):
        with mock.patch.object(mcp, "tool_connect") as connect, mock.patch.object(mcp, "run_cli") as cli:
            for closed in (None, {"state": "still_open"}, {"state": "unconfirmed"}, {"state": "not_saved"},
                           {"state": "closed", "place": "other"}, {"state": "closed", "save": {"state": "unconfirmed"}},
                           {"state": "closed", "save_status": {"safe_to_close": False}}):
                cli.return_value = closed
                self.assertFalse(mcp.tool_studio(self.game, {"place": "main", "action": "close",
                                                            "reconnect": True})["reconnected"])
            connect.assert_not_called()

    def test_cancellation_during_close_suppresses_reconnect(self):
        self.game.studio_tools()
        self.calls.begin(34)

        def cancelled(*_):
            self.calls.cancel(34)
            return {"place": "main", "state": "closed"}

        with mock.patch.object(mcp, "run_cli", side_effect=cancelled), mock.patch.object(mcp, "tool_connect") as connect:
            result = mcp.tool_studio(self.game, {"place": "main", "action": "close", "reconnect": True})
            # A call that was given up is answered at once. The close ends by itself, and is what must not reconnect.
            mcp.mcp_jobs.drain(30)
            if result.get("state") == "running":
                result = mcp.mcp_jobs.wait(self.game.root, "main", result["job_id"], 0, self.calls)["result"]
        self.assertFalse(result["reconnected"])
        self.assertFalse(self.calls.end())
        self.assertIsNone(self.game._studio_tools)
        connect.assert_not_called()

    def test_rebuild_after_a_confirmed_close_is_not_a_connection_yet(self):
        with mock.patch.object(mcp, "run_cli", return_value={"state": "not_open", "place": "main"}), \
                mock.patch.object(mcp, "tool_connect", return_value={"connected": False, "rebuilding": True}):
            result = mcp.tool_studio(self.game, {"place": "main", "action": "close", "reconnect": True})
        self.assertFalse(result["reconnected"])
        self.assertTrue(result["rebuilding"])


class ObserverBuildTests(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.repo = self.game.root / "Área do checkout"
        self.repo.mkdir()
        self.log = self.game.state / "tc-build.log"
        self.enterContext(mock.patch.object(mcp, "REPOSITORY", self.repo))
        self.enterContext(mock.patch.object(mcp, "REBUILD", {}))
        self.cargo_name = "cargo.exe" if os.name == "nt" else "cargo"
        self.cargo_path = self.tool(self.game.root / "Ferramentas do usuário")
        self.enterContext(mock.patch.dict(os.environ, {"PATH": str(self.cargo_path.parent),
                                                       "CARGO_TARGET_DIR": "shared target", "CARGO_BUILD_JOBS": "6",
                                                       "RAYON_NUM_THREADS": "3"}, clear=True))
        self.probe_package = binaries.prebuilt.installed
        self.installed = self.enterContext(mock.patch.object(binaries.prebuilt, "installed", return_value=None))
        self.identity = self.enterContext(mock.patch.object(mcp, "process_identity", return_value=("cargo", 100.1)))
        self.popen = self.enterContext(mock.patch.object(mcp.subprocess, "Popen"))
        self.cargo = self.popen.return_value
        self.cargo.pid = 42
        self.cargo.poll.return_value = None

    def tool(self, directory, name=None):
        directory.mkdir(exist_ok=True)
        path = directory / (name or self.cargo_name)
        path.touch()
        if os.name != "nt":
            path.chmod(0o700)
        return path

    def test_cargo_uses_the_shared_path_lookup_and_returns_a_string_or_none(self):
        with mock.patch.object(binaries, "on_path", side_effect=[self.cargo_path, None]) as search:
            self.assertEqual(mcp.cargo_executable(), str(self.cargo_path))
            self.assertIsNone(mcp.cargo_executable())
        self.assertEqual(search.call_args_list, [mock.call(self.cargo_name)] * 2)
        self.popen.assert_not_called()

    def test_cargo_uses_only_native_files_in_explicit_absolute_path_order(self):
        root = self.game.root
        self.tool(root)
        self.tool(root / "relative")
        self.tool(root / "wrong", "cargo.cmd")
        self.tool(root / "wrong", "cargo" if os.name == "nt" else "cargo.exe")
        (root / "directory" / self.cargo_name).mkdir(parents=True)
        other = self.tool(root / "other")
        os.environ["PATHEXT"] = ".CMD;.EXE"
        with chdir(root):
            for first, second in ((self.cargo_path, other), (other, self.cargo_path)):
                os.environ["PATH"] = os.pathsep.join(("", ".", "relative", str(root / "wrong"),
                                                       str(root / "directory"), str(first.parent), str(second.parent)))
                self.assertEqual(mcp.cargo_executable(), str(first))
        self.popen.assert_not_called()

    def test_missing_or_empty_path_never_uses_a_system_default(self):
        with mock.patch.object(mcp.shutil, "which", return_value=str(self.cargo_path)) as which, \
                mock.patch.object(Path, "is_file", side_effect=AssertionError("unexpected file lookup")):
            del os.environ["PATH"]
            self.assertIsNone(mcp.cargo_executable())
            os.environ["PATH"] = ""
            self.assertIsNone(mcp.cargo_executable())
            which.assert_not_called()
        self.assertEqual(mcp.rebuild_observer(self.log, wait=0), ("failed", "cargo is not installed"))
        self.assertFalse(self.log.exists())
        self.assertFalse(mcp.REBUILD)
        self.popen.assert_not_called()

    def test_cargo_skips_an_inaccessible_candidate_without_exposing_the_error(self):
        other = self.tool(self.game.root / "next")
        os.environ["PATH"] += os.pathsep + str(other.parent)
        with mock.patch.object(Path, "is_file", side_effect=[PermissionError("private-path"), True]), \
                mock.patch.object(os, "access", return_value=True) as access:
            self.assertEqual(mcp.cargo_executable(), str(other))
            access.assert_called_once_with(other, os.X_OK)
        self.popen.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX execute permissions")
    def test_cargo_skips_a_non_executable_file_and_keeps_searching(self):
        self.cargo_path.chmod(0o600)
        self.assertIsNone(mcp.cargo_executable())
        executable = self.tool(self.game.root / "next")
        os.environ["PATH"] += os.pathsep + str(executable.parent)
        self.assertEqual(mcp.cargo_executable(), str(executable))
        self.popen.assert_not_called()

    def test_rustup_link_keeps_the_cargo_name_and_job_limit(self):
        proxy = self.tool(self.game.root / "rustup", "rustup.exe" if os.name == "nt" else "rustup")
        link = proxy.with_name(self.cargo_name)
        try:
            link.symlink_to(proxy.name)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("Creating symbolic links requires permission on this Windows host")
            raise
        os.environ["PATH"] = str(link.parent)
        self.assertEqual(mcp.cargo_executable(), str(link))
        self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
        command, = self.popen.call_args.args
        self.assertEqual(command[0], str(link))
        self.assertEqual(command[-2:], ["-j", "1"])

    def test_native_prebuilt_and_override_bypass_source_and_rebuild(self):
        with mock.patch.object(binaries, "built", side_effect=AssertionError("unexpected source probe")), \
                mock.patch.object(binaries, "file_name", return_value="studioworkflow-tc") as native:
            self.installed.return_value = self.repo / "packaged"
            self.assertFalse(mcp.observer_binary_stale())
            native.assert_called_once_with("studioworkflow-tc")
            self.installed.assert_called_once_with("studioworkflow-tc")
            self.installed.reset_mock()
            os.environ["STUDIOWORKFLOW_TC"] = str(self.repo / "explicit")
            self.assertIsNone(mcp.observer_build_age())
            self.installed.assert_not_called()
        self.popen.assert_not_called()

    def test_status_with_stale_sources_is_read_only(self):
        self.game.bridge_health = lambda: None
        with mock.patch("studioworkflow.installation.plugin_state", return_value={"installed": False}), \
                mock.patch.object(mcp, "cargo_executable", side_effect=AssertionError("unexpected Cargo lookup")), \
                mock.patch.object(mcp, "observer_build_age", return_value=(100, 200, 100)):
            self.assertTrue(mcp.tool_status(self.game, {})["warnings"])
        self.popen.assert_not_called()
        self.assertFalse(binaries.build_folder(self.repo).parent.exists())

    def test_status_reports_corrupt_packaged_observer_without_fallback_or_repair(self):
        prebuilt = binaries.prebuilt
        name = binaries.file_name("studioworkflow-tc")
        target = "windows-x64" if os.name == "nt" else "macos-arm64"
        release = prebuilt.Manifest(prebuilt.__version__, target, "a" * 64, None)
        folder = self.repo / "native"
        folder.mkdir()
        self.installed.side_effect = self.probe_package
        self.enterContext(mock.patch.object(prebuilt, "host_target", return_value=target))
        self.enterContext(mock.patch.object(prebuilt, "selected", return_value=release))
        self.enterContext(mock.patch.object(prebuilt, "directory", return_value=folder))
        mismatch = ValueError(f"Installed SHA-256 mismatch for {name}")
        verify = self.enterContext(mock.patch.object(prebuilt, "_verify", side_effect=mismatch))
        self.game.bridge_health = lambda: None
        self.enterContext(mock.patch("studioworkflow.installation.plugin_state", return_value={"installed": False}))
        blocked = [self.enterContext(mock.patch.object(owner, method)) for owner, method in (
            (binaries, "built"), (binaries, "on_path"), (mcp.shutil, "which"), (mcp, "cargo_executable"),
            (mcp, "rebuild_observer"), (mcp, "spawn"), (prebuilt, "install"), (self.game, "cli"))]
        before = set(self.game.root.rglob("*"))

        reply = mcp.handle(self.game, {"method": "tools/call", "params": {"name": "status", "arguments": {}}})

        self.installed.assert_called_once_with(name)
        verify.assert_called_once_with(folder, release, [name], fresh=False)
        self.assertIs(reply["isError"], True)
        item, = reply["content"]
        self.assertEqual(item["type"], "text")
        self.assertIn(f"ToolError: Cannot verify {name}", item["text"])
        self.assertIn("SHA-256 mismatch", item["text"])
        self.assertIn("docs/prebuilt.md", item["text"])
        self.assertIn("recovery", item["text"])
        self.assertNotIn("bridge_running", item["text"])
        self.assertNotIn("cargo build", item["text"])
        for action in (*blocked, self.popen, self.identity):
            action.assert_not_called()
        self.assertEqual(set(self.game.root.rglob("*")), before)

    def test_limits_are_child_only_and_the_detached_job_is_shared(self):
        self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
        command, = self.popen.call_args.args
        self.assertEqual(command, [str(self.cargo_path), "build", "--locked", "--release", "--manifest-path",
                                   str(self.repo / "tc" / "Cargo.toml"), "-j", "1"])
        env = self.popen.call_args.kwargs["env"]
        self.assertEqual((env["CARGO_BUILD_JOBS"], env["RAYON_NUM_THREADS"]), ("1", "1"))
        self.assertEqual((os.environ["CARGO_BUILD_JOBS"], os.environ["RAYON_NUM_THREADS"]), ("6", "3"))
        self.assertEqual(self.popen.call_args.kwargs["cwd"], self.repo)
        self.assertEqual(env["CARGO_TARGET_DIR"], "shared target")
        with mock.patch.object(mcp, "cargo_executable", side_effect=AssertionError("duplicate Cargo lookup")):
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
            with mock.patch.object(mcp, "REBUILD", {}), mock.patch.object(mcp, "process_identity", return_value=(None, None)):
                self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
        self.popen.assert_called_once()
        self.cargo.returncode = self.cargo.poll.return_value = 0
        with mock.patch.object(binaries, "stamp") as stamp:
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0), ("built", None))
            stamp.assert_called_once_with(self.repo)
        self.assertEqual(mcp.REBUILD, {})

    def test_lock_contention_skips_even_opening_the_log(self):
        with mock.patch("studioworkflow.bridge.lock_file", side_effect=BlockingIOError()):
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0), ("running", 0))
        self.popen.assert_not_called()
        self.assertFalse(self.log.exists())

    def test_reused_cargo_pid_does_not_block_a_later_build(self):
        self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
        self.identity.return_value = ("cargo", 100.2)
        with mock.patch.object(mcp, "REBUILD", {}):
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
        self.assertEqual(self.popen.call_count, 2)

    def test_pending_build_is_polled_even_if_the_binary_already_changed(self):
        self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
        with mock.patch.object(mcp, "observer_binary_stale", return_value=False), \
                mock.patch.object(mcp, "rebuild_observer", return_value=("running", 3)) as poll:
            result = mcp.tool_connect(self.game, {"place": "main"})
        poll.assert_called_once_with(self.log)
        self.assertTrue(result["rebuilding"])
        self.popen.assert_called_once()

    def test_failed_build_only_reports_bounded_rust_codes(self):
        self.assertEqual(mcp.rebuild_observer(self.log, wait=0)[0], "running")
        self.log.write_bytes(b"error[E9999]: old\nerror: " + b"x" * (2 * mcp.BUILD_LOG_TAIL_BYTES)
                             + b"\nerror[E1000]: example\nerror[E0425]: private-symbol\n"
                               b"error[E0425]: private-file\nerror[E1234]: \xff\nerror[E0007]: private-path\n"
                               b"error: private-repository\n")
        self.cargo.poll.return_value = self.cargo.returncode = 101
        outcome, detail = mcp.rebuild_observer(self.log, wait=0)
        self.assertEqual(outcome, "failed")
        self.assertEqual(detail, "cargo exited with code 101 (E0425, E1234, E0007). "
                                 "Check .studio-workflow/tc-build.log locally.")
        self.assertFalse(mcp.REBUILD)
        self.popen.assert_called_once()

    def test_log_reader_seeks_and_reads_only_the_tail_in_bytes(self):
        with mock.patch.object(Path, "open") as opened:
            stream = opened.return_value.__enter__.return_value
            stream.seek.return_value = 1000000
            stream.read.return_value = b"error: " + b"x" * (mcp.BUILD_LOG_TAIL_BYTES - 7)
            detail = mcp.build_failure(self.log, 1)
        opened.assert_called_once_with("rb", buffering=0)
        self.assertEqual(stream.seek.call_args_list, [mock.call(0, os.SEEK_END),
                                                      mock.call(1000000 - mcp.BUILD_LOG_TAIL_BYTES)])
        stream.read.assert_called_once_with(mcp.BUILD_LOG_TAIL_BYTES)
        self.assertEqual(detail, "cargo exited with code 1. Check .studio-workflow/tc-build.log locally.")

    def test_log_and_start_errors_cannot_expose_local_paths(self):
        with mock.patch.object(Path, "open", side_effect=PermissionError("private-path")):
            self.assertNotIn("private-path", mcp.build_failure(self.log, 1))
        self.popen.side_effect = PermissionError("private-path")
        outcome, detail = mcp.rebuild_observer(self.log, wait=0)
        self.assertEqual(outcome, "failed")
        self.assertNotIn("private-path", detail)
        self.assertIn("permissions", detail)
