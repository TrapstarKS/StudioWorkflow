import hashlib
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
import io
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
import xml.etree.ElementTree as ET

from studioworkflow import bridge_ports, installation, supervisor
from studioworkflow.__main__ import main
from studioworkflow.bridge import atomic_write, lock_file


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.root = self.directory / "workspace"
        self.plugins = self.directory / "plugins"
        self.resources = self.directory / "resources"
        self.resources.mkdir()
        (self.resources / "observer.luau").write_text("local config = __WORKFLOW_CONFIGURATION__\n", encoding="utf-8")
        (self.resources / "skill").mkdir()
        (self.resources / "skill/SKILL.md").write_text("# StudioWorkflow\nUse the recorded command.\n", encoding="utf-8")
        (self.resources / "skill/pages").mkdir()
        (self.resources / "skill/pages/edit.md").write_text("# Edit scripts\n", encoding="utf-8")
        resource_patch = patch.object(installation, "PACKAGE_ROOT", self.resources)
        resource_patch.start()
        self.addCleanup(resource_patch.stop)
        self.places = installation.parse_places(["lobby=123", "arena=456"])

    def configure(self, **options):
        return installation.configure(self.root, self.places, plugins_dir=self.plugins, **options)

    def test_explicit_place_does_not_prompt_for_an_optional_key_in_a_terminal(self):
        with patch("sys.stdin.isatty", return_value=True), patch("studioworkflow.__main__.ask_key") as ask, \
                redirect_stdout(io.StringIO()):
            ask.return_value = None
            code = main(["--root", str(self.root), "init", "--place", "lobby=123", "--plugins-dir", str(self.plugins)])
        self.assertEqual(code, 0)
        ask.assert_not_called()

    def test_setup_asks_nothing_when_its_input_is_the_null_device(self):
        self.configure()
        port = json.loads((self.root / "studio-workflow.json").read_text())["port"] + 1
        for root, code, words in ((self.root, 0, str(port)), (self.directory / "new", 1, "needs --place")):
            with self.subTest(root=root.name), open(os.devnull) as nothing, patch("sys.stdin", nothing), \
                    redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as problem:
                self.assertEqual(main(["--root", str(root), "init", "--port", str(port), "--plugins-dir",
                                       str(self.plugins)]), code)
            self.assertIn(words, output.getvalue() + problem.getvalue())

    def test_plugin_state_detects_an_outdated_plugin_and_update_refreshes_it(self):
        self.configure()
        self.assertEqual(installation.plugin_state(self.root)["current"], True)
        (self.resources / "observer.luau").write_text("-- newer\nlocal config = __WORKFLOW_CONFIGURATION__\n", encoding="utf-8")
        self.assertEqual(installation.plugin_state(self.root)["current"], False)
        with patch.object(installation, "plugin_directory", return_value=self.plugins):
            result = installation.update(self.root, restart=False)
        self.assertTrue(result["plugin_updated"])
        self.assertIn("Reopen", result["next"])
        self.assertEqual(installation.plugin_state(self.root)["current"], True)
        self.assertIn("-- newer", (self.plugins / installation._plugin_name(
            json.loads((self.root / "studio-workflow.json").read_text())["installation_id"])).read_text())

    def test_restart_bridge_leaves_a_stopped_bridge_alone(self):
        workspace, _ = self.configure()
        self.assertEqual(installation.restart_bridge(workspace)["restarted"], False)

    def test_an_update_killed_with_the_bridge_stopped_starts_it_when_repeated(self):
        workspace, _ = self.configure()
        heartbeat, identity = workspace.state / "supervisor.heartbeat", workspace.config["installation_id"]
        started = []
        with patch.object(installation, "_start_direct", started.append), \
                patch.object(installation, "bridge_health", lambda *_: {"ok": True} if started else None):
            for command, state, reason, expected in (
                    ("stop", "stopped", "stop_requested", False), ("update", "running", None, False),
                    ("update", "stopped", "repeated_start_failure", False), ("update", "stopped", "stop_requested", True)):
                supervisor.request_stop(workspace.state / "supervisor.stop", identity, command=command)
                (workspace.state / "supervisor.stop").unlink()
                heartbeat.write_text(json.dumps({"at": 1, "pid": 1, "state": state, "reason": reason}), encoding="utf-8")
                with self.subTest(command=command, state=state, reason=reason):
                    self.assertEqual(installation.restart_bridge(workspace)["restarted"], expected)
                    self.assertEqual(len(started), expected)

    def test_parse_places_rejects_unsafe_or_duplicate_values(self):
        self.assertEqual(self.places, {"lobby": {"place_id": 123}, "arena": {"place_id": 456}})
        for values in ([], ["../other=123"], ["Lobby=123"], ["nul=123"], ["arena=0"],
                       ["arena=9007199254740992"], ["arena=1", "arena=2"],
                       ["arena=1", "lobby=1"], ["arena=１２３"], ["arena=-3"]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                installation.parse_places(values)

    def test_configuration_preserves_identity_key_and_custom_settings(self):
        workspace, plugin = self.configure(port=12001, auto_sync=False, debounce=2.5)
        config_path = self.root / "studio-workflow.json"
        config = json.loads(config_path.read_text())
        config["heartbeat_timeout_seconds"] = 29
        config["minimum_observer_protocol"] = 1
        atomic_write(config_path, json.dumps(config))
        second, second_plugin = self.configure()
        self.assertEqual(second.key, workspace.key)
        self.assertEqual(second_plugin, plugin)
        self.assertEqual(second.config["installation_id"], workspace.config["installation_id"])
        self.assertEqual(second.config["port"], 12001)
        self.assertFalse(second.config["auto_sync"])
        self.assertEqual(second.config["sync_debounce_seconds"], 2.5)
        self.assertEqual(second.config["heartbeat_timeout_seconds"], 29)
        self.assertEqual(second.config["minimum_observer_protocol"], 3)
        record = json.loads((workspace.state / "installation.json").read_text())
        self.assertEqual(record["command"][-2:], ["--root", str(self.root)])
        self.assertEqual(record["module_directory"], str(self.resources.parent))

    def test_validation_precedes_all_mutations(self):
        for options in ({"port": 1}, {"port": True}, {"auto_sync": 1}, {"debounce": float("nan")}, {"agent": "other"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.configure(**options)
            self.assertFalse(self.root.exists())
            self.assertFalse(self.plugins.exists())
        self.plugins.write_text("not a directory")
        with self.assertRaises(ValueError):
            self.configure()
        self.assertFalse(self.root.exists())

    def test_rejects_place_changes_without_touching_config(self):
        workspace, plugin = self.configure()
        paths = [self.root / "studio-workflow.json", plugin, workspace.state / "installation.json", workspace.key_path]
        before = {path: path.read_bytes() for path in paths}
        for places in ({"lobby": {"place_id": 789}}, {"renamed": {"place_id": 123}}):
            with self.subTest(places=places), self.assertRaises(ValueError):
                installation.configure(self.root, places, plugins_dir=self.plugins)
            self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_adding_places_preserves_existing_mappings_settings_and_state(self):
        workspace, plugin = self.configure(auto_sync=False, debounce=2.5)
        workspace.set_outbound_paused(True, "Keep review hold", "lobby")
        requested = {"trade-hub": {"place_id": 789}}
        expected = {**self.places, **requested}
        expanded, expanded_plugin = installation.configure(self.root, requested, plugins_dir=self.plugins)
        self.assertEqual(expanded.config["places"], expected)
        self.assertEqual(requested, {"trade-hub": {"place_id": 789}})
        self.assertEqual(expanded_plugin, plugin)
        self.assertEqual(expanded.key, workspace.key)
        self.assertEqual(expanded.config["installation_id"], workspace.config["installation_id"])
        self.assertEqual(expanded.config["port"], workspace.config["port"])
        self.assertFalse(expanded.config["auto_sync"])
        self.assertEqual(expanded.config["sync_debounce_seconds"], 2.5)
        with expanded.connect() as connection:
            self.assertEqual(expanded.outbound_pause(connection, "lobby"),
                             {"paused": True, "reason": "Keep review hold"})
        self.assertEqual(installation._installed_plugin_metadata(plugin)["place_ids"], [123, 456, 789])
        refreshed, _ = self.configure()
        self.assertEqual(refreshed.config["places"], expected)

    def test_adding_another_workspaces_place_preserves_both_installations(self):
        workspace, plugin = self.configure()
        other, other_plugin = installation.configure(self.directory / "other", {"lobby": {"place_id": 789}},
                                                      plugins_dir=self.plugins)
        paths = [self.root / "studio-workflow.json", plugin, workspace.state / "installation.json",
                 other.root / "studio-workflow.json", other_plugin, other.state / "installation.json"]
        before = {path: path.read_bytes() for path in paths}
        with self.assertRaisesRegex(ValueError, "Place ID.*789"):
            installation.configure(self.root, {"trade-hub": {"place_id": 789}}, plugins_dir=self.plugins)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_failed_place_addition_restores_original_mapping_and_plugin(self):
        workspace, plugin = self.configure()
        paths = [self.root / "studio-workflow.json", plugin, workspace.state / "installation.json", workspace.key_path]
        before = {path: path.read_bytes() for path in paths}
        with patch.object(installation, "Workspace", side_effect=OSError("database failure")), self.assertRaises(OSError):
            installation.configure(self.root, {"trade-hub": {"place_id": 789}}, plugins_dir=self.plugins)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_init_reports_all_place_ids_after_incremental_setup(self):
        workspace, _ = self.configure()
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO()), redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(["--root", str(self.root), "init", "--place", "trade-hub=789"])
        self.assertEqual((result, stderr.getvalue()), (0, ""))
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["place_ids"], {"lobby": 123, "arena": 456, "trade-hub": 789})
        self.assertEqual(output["places"], ["lobby", "arena", "trade-hub"])
        self.assertEqual(output["port"], workspace.config["port"])
        self.assertIn("restart", output["next"])
        self.assertNotIn(workspace.key, stdout.getvalue() + stderr.getvalue())

    def test_three_games_share_tooling_with_distinct_ports_plugins_and_places(self):
        first, _ = self.configure()
        workspaces = [first]
        for index in range(2):
            workspace, _ = installation.configure(self.directory / f"game-{index}",
                                                   {"lobby": {"place_id": 789 + index}}, plugins_dir=self.plugins)
            workspaces.append(workspace)
        self.assertEqual(len({workspace.config["port"] for workspace in workspaces}), 3)
        self.assertEqual(len({workspace.config["installation_id"] for workspace in workspaces}), 3)
        self.assertEqual(len({workspace.key for workspace in workspaces}), 3)
        self.assertEqual(len(list(self.plugins.glob("StudioWorkflow-*.rbxmx"))), 3)

    def test_xml_escapes_and_luau_delimiter_preserve_embedded_values(self):
        workspace, plugin = self.configure(port=12345)
        key = 'key<&" ]==] ]===] '
        atomic_write(workspace.key_path, key)
        workspace, plugin = self.configure()
        source = ET.parse(plugin).find(".//ProtectedString[@name='Source']").text
        match = re.search(r"JSONDecode\(\[(=*)\[(.*?)\]\1\]\)", source, re.S)
        self.assertIsNotNone(match)
        embedded = json.loads(match.group(2))
        self.assertEqual(embedded["key"], key.strip())
        self.assertEqual(embedded["places"], {"123": "lobby", "456": "arena"})
        self.assertEqual(embedded["endpoint"], "http://localhost:12345")
        self.assertEqual(embedded["controller_key"], "StudioWorkflow_" + workspace.config["installation_id"])
        self.assertNotIn("__WORKFLOW_CONFIGURATION__", source)
        self.assertNotIn("websocket_wakeup", embedded)
        metadata = installation._installed_plugin_metadata(plugin)
        self.assertEqual(metadata["installation_id"], workspace.config["installation_id"])
        self.assertEqual(metadata["port"], 12345)
        self.assertEqual(metadata["place_ids"], [123, 456])
        self.assertEqual(metadata["source_sha256"], hashlib.sha256(source.encode("utf-8")).hexdigest())
        self.assertNotIn("key", metadata)
        self.assertNotIn(key.strip(), json.dumps(metadata))

    def test_second_workspace_cannot_claim_an_installed_place(self):
        workspace, plugin = self.configure(port=12001)
        paths = [plugin, workspace.key_path, self.root / "studio-workflow.json", workspace.state / "installation.json"]
        before = {path: path.read_bytes() for path in paths}
        other = self.directory / "other"
        with self.assertRaisesRegex(ValueError, "Place ID.*123"):
            installation.configure(other, {"different_alias": {"place_id": 123}},
                                   port=12002, plugins_dir=self.plugins)
        self.assertFalse(other.exists())
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_second_workspace_cannot_reuse_a_configured_port_while_stopped(self):
        workspace, plugin = self.configure(port=12001)
        before = plugin.read_bytes()
        other = self.directory / "other"
        with self.assertRaisesRegex(ValueError, "Port 12001.*already configured"):
            installation.configure(other, {"other": {"place_id": 789}},
                                   port=12001, plugins_dir=self.plugins)
        self.assertFalse(other.exists())
        self.assertEqual(plugin.read_bytes(), before)

    def test_automatic_port_skips_ports_reserved_by_stopped_plugins(self):
        self.configure(port=12001)
        sockets = [MagicMock(), MagicMock()]
        for candidate, port in zip(sockets, (12001, 12002)):
            candidate.__enter__.return_value = candidate
            candidate.getsockname.return_value = ("127.0.0.1", port)
        sockets[1].bind.side_effect = lambda address: sockets[0].__exit__.assert_not_called()
        with patch.object(installation, "os", SimpleNamespace(name="posix")), \
                patch.object(installation.socket, "socket", side_effect=sockets) as allocate, \
                patch.object(installation, "windows_port", side_effect=AssertionError):
            workspace, plugin = installation.configure(self.directory / "other", {"other": {"place_id": 789}},
                                                        plugins_dir=self.plugins)
        self.assertEqual(workspace.config["port"], 12002)
        self.assertEqual(installation._installed_plugin_metadata(plugin)["port"], 12002)
        self.assertEqual(allocate.call_count, 2)
        for candidate in sockets:
            candidate.bind.assert_called_once_with(("127.0.0.1", 0))
            candidate.__exit__.assert_called_once()

    def test_windows_automatic_port_skips_stopped_plugins_before_probing(self):
        self.configure(port=39999)
        # Only 39999 and 40000 are outside the simulated dynamic range in the preferred band.
        with patch.object(installation, "os", SimpleNamespace(name="nt")), \
                patch.object(installation.socket, "socket", side_effect=AssertionError), \
                patch.object(installation, "windows_port", wraps=bridge_ports.windows_port) as select, \
                patch.object(bridge_ports, "_dynamic_range", return_value=range(20000, 39999)), \
                patch.object(bridge_ports, "random") as random, \
                patch.object(bridge_ports, "probe") as probe:
            sample = random.SystemRandom.return_value.sample
            sample.side_effect = lambda candidates, count: candidates[:count]
            workspace, plugin = installation.configure(self.directory / "other", {"other": {"place_id": 789}},
                                                        plugins_dir=self.plugins)
        select.assert_called_once_with({39999})
        sample.assert_called_once_with([40000], 1)
        probe.assert_called_once_with(40000)
        self.assertEqual(workspace.config["port"], 40000)
        self.assertEqual(installation._installed_plugin_metadata(plugin)["port"], 40000)

    def test_refresh_with_other_projects_preserves_identity_and_distinct_startup_names(self):
        first, first_plugin = self.configure(port=12001)
        second, second_plugin = installation.configure(self.directory / "other", {"other": {"place_id": 789}},
                                                       port=12002, plugins_dir=self.plugins)
        before = {path: path.read_bytes() for path in (first_plugin, second_plugin)}
        refreshed, refreshed_plugin = self.configure()
        self.assertEqual(refreshed_plugin, first_plugin)
        self.assertEqual(refreshed.key, first.key)
        self.assertEqual(refreshed.config["port"], 12001)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertNotEqual(first_plugin, second_plugin)
        with patch.object(installation.sys, "platform", "darwin"), patch.object(Path, "home", return_value=self.directory):
            self.assertNotEqual(installation._startup_path(first), installation._startup_path(second))

    def test_legacy_plugin_claims_are_detected_and_owned_refresh_adds_metadata(self):
        workspace, plugin = self.configure(port=12001)
        # The old format is the same generated XML without the metadata comment.
        legacy = ET.tostring(ET.parse(plugin).getroot(), encoding="unicode")
        self.assertNotIn(installation.PLUGIN_METADATA_PREFIX, legacy)
        atomic_write(plugin, legacy)
        record_path = workspace.state / "installation.json"
        record = json.loads(record_path.read_text())
        record["plugin_sha256"] = hashlib.sha256(plugin.read_bytes()).hexdigest()
        atomic_write(record_path, json.dumps(record))
        other = self.directory / "other"
        for places, port, error in (({"other": {"place_id": 123}}, 12002, "Place ID"),
                                    ({"other": {"place_id": 789}}, 12001, "Port 12001")):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                installation.configure(other, places, port=port, plugins_dir=self.plugins)
            self.assertFalse(other.exists())
        refreshed, refreshed_plugin = self.configure()
        self.assertEqual(refreshed_plugin, plugin)
        self.assertEqual(refreshed.key, workspace.key)
        self.assertIn(installation.PLUGIN_METADATA_PREFIX, plugin.read_text())

    def test_unrelated_plugins_with_similar_names_are_ignored_and_preserved(self):
        self.plugins.mkdir()
        unrelated = {
            self.plugins / "StudioWorkflow-0123456789abcdef.rbxmx":
                b'<roblox><Item class="Script"><Properties><string name="Name">StudioWorkflow</string>'
                b'<ProtectedString name="Source">return 1</ProtectedString></Properties></Item></roblox>',
            self.plugins / "StudioWorkflow-ffffffffffffffff.rbxmx": b"not an XML plugin",
            self.plugins / "Unrelated.rbxmx": b"unrelated data",
        }
        for path, content in unrelated.items():
            path.write_bytes(content)
        self.configure(port=12001)
        self.assertEqual({path: path.read_bytes() for path in unrelated}, unrelated)

    def test_managed_metadata_must_match_source_without_exposing_key(self):
        workspace, plugin = self.configure(port=12001)
        model = ET.fromstring(plugin.read_bytes(), parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
        metadata_node = next(node for node in model if node.tag is ET.Comment)
        metadata = json.loads(metadata_node.text[len(installation.PLUGIN_METADATA_PREFIX):])
        metadata["port"] = 12002
        metadata_node.text = installation.PLUGIN_METADATA_PREFIX + json.dumps(metadata)
        plugin.write_text(ET.tostring(model, encoding="unicode"))
        before = plugin.read_bytes()
        other = self.directory / "other"
        with self.assertRaisesRegex(ValueError, "metadata differs from its source") as error:
            installation.configure(other, {"other": {"place_id": 789}}, port=12003, plugins_dir=self.plugins)
        self.assertNotIn(workspace.key, str(error.exception))
        self.assertFalse(other.exists())
        self.assertEqual(plugin.read_bytes(), before)

    def test_configuration_locks_shared_directory_before_inspecting_claims(self):
        self.configure(port=12001)
        reached_lock = threading.Event()
        finished = threading.Event()
        errors = []
        other = self.directory / "other"
        def locked(stream, **options):
            reached_lock.set()
            return lock_file(stream, **options)
        def configure_other():
            try:
                installation.configure(other, {"other": {"place_id": 123}}, port=12002, plugins_dir=self.plugins)
            except BaseException as error:
                errors.append(error)
            finally:
                finished.set()
        with (self.plugins / installation.PLUGIN_LOCK_NAME).open("a+b") as held:
            lock_file(held)
            with patch.object(installation, "lock_file", side_effect=locked), \
                    patch.object(installation, "_installed_plugin_metadata", wraps=installation._installed_plugin_metadata) as inspect:
                worker = threading.Thread(target=configure_other, daemon=True)
                worker.start()
                try:
                    self.assertTrue(reached_lock.wait(timeout=30))
                    self.assertFalse(finished.is_set())
                    inspect.assert_not_called()
                finally:
                    held.close()
                    worker.join(timeout=30)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertIn("Place ID", str(errors[0]))
        self.assertFalse(other.exists())

    def test_failed_installation_does_not_leave_place_or_port_reserved(self):
        first, first_plugin = self.configure(port=12001)
        before = first_plugin.read_bytes()
        other = self.directory / "other"
        places = {"other": {"place_id": 789}}
        with patch.object(installation, "Workspace", side_effect=OSError("database failure")), self.assertRaises(OSError):
            installation.configure(other, places, port=12002, plugins_dir=self.plugins)
        self.assertEqual(list(self.plugins.glob("StudioWorkflow-*.rbxmx")), [first_plugin])
        workspace, plugin = installation.configure(other, places, port=12002, plugins_dir=self.plugins)
        self.assertEqual(workspace.config["port"], 12002)
        self.assertEqual(installation._installed_plugin_metadata(plugin)["place_ids"], [789])
        self.assertEqual(first_plugin.read_bytes(), before)

    def test_move_to_directory_with_conflicting_plugin_preserves_old_installation(self):
        workspace, plugin = self.configure(port=12001)
        destination = self.directory / "other-plugins"
        installation.configure(self.directory / "other", {"other": {"place_id": 123}},
                               port=12002, plugins_dir=destination)
        paths = [plugin, self.root / "studio-workflow.json", workspace.state / "installation.json"]
        before = {path: path.read_bytes() for path in paths}
        with self.assertRaisesRegex(ValueError, "Place ID.*123"):
            installation.configure(self.root, self.places, plugins_dir=destination)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.assertFalse((destination / plugin.name).exists())

    def test_write_failure_rolls_back_new_config_key_and_plugin(self):
        def fail_plugin(path, content, mode=0o600):
            if path.suffix == ".rbxmx":
                raise OSError("simulated plugin failure")
            atomic_write(path, content, mode)
        with patch.object(installation, "atomic_write", side_effect=fail_plugin), self.assertRaises(OSError):
            self.configure()
        self.assertFalse((self.root / "studio-workflow.json").exists())
        self.assertFalse((self.root / ".gitignore").exists())
        self.assertFalse((self.root / ".studio-workflow/key").exists())
        self.assertFalse((self.root / ".studio-workflow/installation.json").exists())

    def test_database_failure_restores_previous_installation(self):
        workspace, plugin = self.configure()
        paths = [self.root / "studio-workflow.json", self.root / ".gitignore", workspace.key_path, plugin, workspace.state / "installation.json"]
        before = {path: path.read_bytes() for path in paths}
        with patch.object(installation, "Workspace", side_effect=OSError("database failure")), self.assertRaises(OSError):
            self.configure(port=12003)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def killed(self, action, writes):
        """Run `action` and end it after so many written files, with no rollback, as a killed process. True if it got there."""
        real, unlink, done = installation.atomic_write, Path.unlink, []

        def write(path, *arguments, **options):
            if len(done) == writes:
                raise SystemExit
            real(path, *arguments, **options)
            done.append(path)

        def remove(path, **options):
            if len(done) == writes:
                raise SystemExit
            unlink(path, **options)
        with patch.object(installation, "atomic_write", write), patch.object(Path, "unlink", remove):
            try:
                action()
            except SystemExit:
                return True
        return False

    def test_an_update_killed_after_any_write_can_be_repeated(self):
        self.configure(agent="both")
        for writes in range(40):
            for name in ("observer.luau", "skill/SKILL.md", "skill/pages/edit.md"):
                path = self.resources / name
                path.write_text(f"-- release {writes}\n" + path.read_text(encoding="utf-8").split("\n", writes > 0)[-1],
                                encoding="utf-8")
            killed = self.killed(lambda: installation.update(self.root, restart=False), writes)
            with self.subTest(writes=writes):
                installation.update(self.root, restart=False)
                self.assertTrue(installation.plugin_state(self.root)["current"])
            if not killed:
                break
        self.assertFalse(killed)
        self.assertGreater(writes, 8)

    def test_a_first_setup_killed_after_any_write_can_be_repeated(self):
        for writes in range(40):
            self.root, self.plugins = self.directory / f"workspace {writes}", self.directory / f"plugins {writes}"
            killed = self.killed(lambda: self.configure(agent="both"), writes)
            with self.subTest(writes=writes):
                self.configure(agent="both")
                self.assertTrue(installation.plugin_state(self.root)["current"])
            if not killed:
                break
        self.assertFalse(killed)
        self.assertGreater(writes, 8)

    def test_a_setup_that_failed_can_be_repeated_and_an_unrelated_skill_is_kept(self):
        with patch.object(installation, "Workspace", side_effect=OSError("database failure")), self.assertRaises(OSError):
            self.configure(agent="both")
        self.configure(agent="both")
        self.assertTrue((self.root / ".claude/skills/studioworkflow/SKILL.md").is_file())
        (self.root / ".claude/skills/studioworkflow/.studioworkflow-owned").unlink()
        with self.assertRaisesRegex(ValueError, "unrelated skill"):
            self.configure(agent="both")

    def test_a_startup_change_killed_after_any_write_can_be_repeated(self):
        workspace, _ = self.configure()
        with patch.object(installation.sys, "platform", "win32"), patch.object(installation.subprocess, "run"), \
                patch.object(installation, "_windows_startup_folder", return_value=self.directory / "Startup"):
            for first, writes in ((True, 1), (False, 1), (False, 2)):
                executable = str(self.directory / f"python {first} {writes}.exe")
                with self.subTest(first=first, writes=writes), patch.object(installation.sys, "executable", executable):
                    killed = self.killed(lambda: installation.install_startup(
                        workspace, before_launch=None if first else lambda: None), writes)
                    self.assertEqual(killed, writes == 1)
                    path = installation.install_startup(workspace, before_launch=None if first else lambda: None)
                    self.assertIn(executable, path.read_text())
                    self.assertTrue(installation.startup_status(workspace)["configured"])

    def test_uninstall_preserves_workspace_and_refuses_changed_plugin(self):
        workspace, plugin = self.configure()
        source = self.root / "studio/lobby/Files/example.luau"
        source.parent.mkdir(parents=True)
        source.write_text("return 1\n")
        plugin.write_text("unrelated replacement")
        with self.assertRaises(ValueError):
            installation.uninstall(workspace)
        self.assertEqual(plugin.read_text(), "unrelated replacement")
        plugin.unlink()
        installation.uninstall(workspace)
        self.assertTrue(source.exists())
        self.assertTrue(workspace.key_path.exists())
        self.assertTrue(workspace.database.exists())
        self.assertTrue((self.root / "studio-workflow.json").exists())

    def test_uninstall_rejects_recorded_path_outside_intended_directory(self):
        workspace, plugin = self.configure()
        outsider = self.directory / plugin.name
        outsider.write_bytes(plugin.read_bytes())
        record_path = workspace.state / "installation.json"
        record = json.loads(record_path.read_text())
        record["plugin"] = str(outsider)
        atomic_write(record_path, json.dumps(record))
        with self.assertRaises(ValueError):
            installation.uninstall(workspace)
        self.assertTrue(plugin.exists())
        self.assertTrue(outsider.exists())

    def test_uninstall_tolerates_missing_record(self):
        workspace, plugin = self.configure()
        (workspace.state / "installation.json").unlink()
        installation.uninstall(workspace)
        self.assertTrue(plugin.exists())
        self.assertTrue(workspace.key_path.exists())

    def test_agent_installation_is_explicit_idempotent_and_preserves_instructions(self):
        self.root.mkdir()
        instructions = self.root / "AGENTS.md"
        instructions.write_text("# Existing rules\nKeep these.\n")
        self.configure()
        self.assertFalse((self.root / ".agents/skills/studioworkflow").exists())
        self.configure(agent="both")
        first = instructions.read_text()
        self.configure(agent="both")
        self.assertEqual(instructions.read_text(), first)
        self.assertIn("Keep these.", first)
        self.assertEqual(first.count(installation.INSTRUCTIONS_START), 1)
        for directory in (".agents", ".claude"):
            for name in ("SKILL.md", "pages/edit.md"):
                self.assertEqual((self.root / directory / "skills/studioworkflow" / name).read_text(),
                                 (self.resources / "skill" / name).read_text())

    def test_agent_installation_refuses_unrelated_skill_before_configuring(self):
        directory = self.root / ".agents/skills/studioworkflow"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text("# Unrelated skill\n")
        with self.assertRaises(ValueError):
            self.configure(agent="codex")
        self.assertEqual((directory / "SKILL.md").read_text(), "# Unrelated skill\n")
        self.assertFalse((self.root / "studio-workflow.json").exists())

    def test_macos_startup_uses_module_and_clone_environment(self):
        workspace, plugin = self.configure()
        def launchctl(arguments, **options):
            return SimpleNamespace(returncode=0 if arguments[1] == "bootstrap" else 1)

        with patch.object(installation.sys, "platform", "darwin"), patch.object(Path, "home", return_value=self.directory), \
                patch.object(installation.os, "getuid", return_value=501, create=True), \
                patch.object(installation.subprocess, "run", side_effect=launchctl) as execute:
            path = installation.install_startup(workspace)
            definition = plistlib.loads(path.read_bytes())
            self.assertEqual(definition["ProgramArguments"], [installation.sys.executable, "-m", "studioworkflow", "--root", str(self.root), "run"])
            self.assertEqual(definition["WorkingDirectory"], str(self.root))
            self.assertIn(str(self.resources.parent), definition["EnvironmentVariables"]["PYTHONPATH"])
            self.assertEqual(execute.call_args.args[0][:2], ["launchctl", "bootstrap"])
            # A crash restarts the supervisor. A stop request ends it with exit code 0 and must hold.
            self.assertEqual((definition["RunAtLoad"], definition["KeepAlive"]), (True, {"SuccessfulExit": False}))
            self.assertEqual(definition["ProcessType"], "Interactive")
            installation.remove_startup(workspace)
            self.assertFalse(path.exists())
        self.assertTrue(plugin.exists())

    def test_macos_refresh_waits_for_bootout_before_bootstrap(self):
        workspace, _ = self.configure()
        loaded = iter([0, 0, 1])
        commands = []

        def launchctl(arguments, **options):
            commands.append(arguments[1])
            return SimpleNamespace(returncode=next(loaded) if arguments[1] == "print" else 0)

        with patch.object(installation.sys, "platform", "darwin"), patch.object(Path, "home", return_value=self.directory), \
                patch.object(installation.os, "getuid", return_value=501, create=True), \
                patch.object(installation.subprocess, "run", side_effect=launchctl), \
                patch.object(installation.time, "sleep"):
            installation.install_startup(workspace)
        self.assertEqual(commands, ["print", "bootout", "print", "print", "bootstrap"])

    def test_macos_bootout_waits_while_the_supervisor_still_closes_the_bridge(self):
        service = "gui/501/local.studioworkflow.x"
        for answer, loaded, removed in ((36, [0, 0, 0, 1], True), (3, [0, 1], True), (0, [1], True),
                                        (5, [0, 0], False), (36, [0] * 400, False)):
            clock, tried, printed = [0.0], [], iter(loaded)

            def launchctl(arguments, **options):
                tried.append(arguments[1])
                return SimpleNamespace(returncode=next(printed) if arguments[1] == "print" else answer)

            with self.subTest(answer=answer, loaded=len(loaded)), \
                    patch.object(installation.subprocess, "run", side_effect=launchctl), \
                    patch.object(installation.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(installation.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
                self.assertIs(installation._unloaded(service), removed)
                self.assertEqual(tried.count("bootout"), int(loaded[0] == 0))
                self.assertLess(clock[0], 31)

    def test_macos_bootstrap_is_repeated_only_while_launchd_removes_the_old_service(self):
        workspace, _ = self.configure()
        for codes, tried, installed in (([125], 1, False), ([5, 5, 5], 3, False), ([5, 37, 0], 3, True)):
            with self.subTest(codes=codes):
                answers = iter(codes)
                commands = []

                def launchctl(arguments, **options):
                    commands.append(arguments[1])
                    return SimpleNamespace(returncode=next(answers) if arguments[1] == "bootstrap" else 1)

                with patch.object(installation.sys, "platform", "darwin"), \
                        patch.object(Path, "home", return_value=self.directory), \
                        patch.object(installation.os, "getuid", return_value=501, create=True), \
                        patch.object(installation.subprocess, "run", side_effect=launchctl), \
                        patch.object(installation.time, "sleep"):
                    if installed:
                        self.assertTrue(installation.install_startup(workspace).is_file())
                    else:
                        with self.assertRaises(subprocess.CalledProcessError):
                            installation.install_startup(workspace)
                self.assertEqual(commands.count("bootstrap"), tried)

    def test_launchd_tries_again_only_while_a_bridge_has_no_supervisor(self):
        from studioworkflow import __main__ as cli
        workspace, _ = self.configure()
        for service, supervised, locked, expected in (
                ("local.studioworkflow.x", False, True, True), ("local.studioworkflow.x", True, True, False),
                ("local.studioworkflow.x", False, False, False), ("0", False, True, False)):
            with self.subTest(service=service, supervised=supervised, locked=locked), \
                    patch.dict(os.environ, {"XPC_SERVICE_NAME": service}), \
                    patch.object(installation, "_supervisor_running", return_value=supervised), \
                    patch.object(bridge_ports, "bridge_locked", return_value=locked):
                self.assertIs(cli._left_by_a_crash(workspace), expected)

    def test_macos_launcher_of_an_older_version_is_recognized_and_asks_for_an_update(self):
        workspace, _ = self.configure()
        older = partial(installation._launcher_source, keep_alive=True)

        def launchctl(arguments, **options):
            return SimpleNamespace(returncode=0 if arguments[1] == "bootstrap" else 1)

        with patch.object(installation.sys, "platform", "darwin"), patch.object(Path, "home", return_value=self.directory), \
                patch.object(installation.os, "getuid", return_value=501, create=True), \
                patch.object(installation.subprocess, "run", side_effect=launchctl):
            with patch.object(installation, "_launcher_source", older):
                path = installation.install_startup(workspace)
            released = plistlib.loads(path.read_bytes())
            self.assertEqual((released["KeepAlive"], "ProcessType" in released), (True, False))
            status = installation.startup_status(workspace)
            self.assertEqual(status["python_path"], str(installation.PACKAGE_ROOT.parent))
            self.assertIn("different", status["warning"])
            installation.install_startup(workspace, before_launch=lambda: None)
            self.assertEqual(plistlib.loads(path.read_bytes())["KeepAlive"], installation.MAC_KEEP_ALIVE)

    def test_startup_failure_rolls_back_files_and_record(self):
        workspace, plugin = self.configure()
        record_path = workspace.state / "installation.json"
        before = record_path.read_bytes()
        def fail_bootstrap(arguments, **options):
            if arguments[1] == "bootstrap":
                raise subprocess.CalledProcessError(1, arguments)
            return SimpleNamespace(returncode=1)
        with patch.object(installation.sys, "platform", "darwin"), patch.object(Path, "home", return_value=self.directory), \
                patch.object(installation.os, "getuid", return_value=501, create=True), \
                patch.object(installation.subprocess, "run", side_effect=fail_bootstrap), self.assertRaises(subprocess.CalledProcessError):
            installation.install_startup(workspace)
        self.assertEqual(record_path.read_bytes(), before)
        self.assertEqual(list((self.directory / "Library/LaunchAgents").glob("*.plist")), [])

    def test_windows_startup_escapes_command_and_preserves_workspace(self):
        self.root = self.directory / "workspace with space & name"
        workspace, plugin = self.configure()
        with patch.object(installation.sys, "platform", "win32"), patch.dict(installation.os.environ, {"APPDATA": str(self.directory / "app data")}), \
                patch.object(installation, "_windows_startup_folder", return_value=self.directory / "Startup"), \
                patch.object(installation.subprocess, "run") as execute:
            path = installation.install_startup(workspace)
            launcher = path.read_text()
            self.assertIn('shell.CurrentDirectory = "' + str(self.root).replace('"', '""') + '"', launcher)
            command = subprocess.list2cmdline([installation.sys.executable, "-m", "studioworkflow", "--root", str(self.root), "run"])
            self.assertIn('shell.Run "' + command.replace('"', '""') + '", 0, False', launcher)
            self.assertIn('("PYTHONPATH")', launcher)
            execute.assert_called_once_with(["wscript.exe", "//B", str(path)], check=True, timeout=10)
            installation.uninstall(workspace)
            self.assertFalse(path.exists())
            self.assertFalse(plugin.exists())
            self.assertTrue(workspace.key_path.exists())

    def test_windows_launcher_handles_unicode_and_control_characters_as_ascii(self):
        value = 'a"é\n😀'
        literal = installation._vbs_string(value)
        self.assertTrue(literal.isascii())
        self.assertEqual(literal, '"a""" & ChrW(233) & ChrW(10) & ChrW(55357) & ChrW(56832)')

    def test_gitignore_preserves_existing_content_and_is_idempotent(self):
        self.root.mkdir()
        path = self.root / ".gitignore"
        original = b"# Game ignores\r\n*.tmp\r\n!important.tmp\r\n\r\n"
        path.write_bytes(original)
        workspace, plugin = self.configure()
        first = path.read_bytes()
        self.configure()
        self.assertEqual(path.read_bytes(), first)
        self.assertTrue(first.startswith(original))
        content = first.decode()
        self.assertEqual(content.count(installation.GITIGNORE_START), 1)
        self.assertIn("/studio-workflow.json\n/.studio-workflow/\n/studio/\n", content)
        self.assertNotIn(plugin.name, content)

    def test_gitignore_covers_local_plugin_with_literal_path(self):
        directory = self.root / "Plugins with [brackets]#!"
        workspace, plugin = installation.configure(self.root, self.places, plugins_dir=directory)
        expected = "/Plugins\\ with\\ \\[brackets\\]\\#\\!/" + plugin.name
        self.assertIn(expected, (self.root / ".gitignore").read_text().splitlines())

    def test_gitignore_validation_precedes_installation(self):
        self.root.mkdir()
        path = self.root / ".gitignore"
        path.mkdir()
        with self.assertRaises(ValueError):
            self.configure()
        self.assertFalse((self.root / "studio-workflow.json").exists())
        self.assertFalse((self.root / ".studio-workflow").exists())
        self.assertFalse(self.plugins.exists())

    def test_gitignore_symlink_is_rejected_without_changing_its_target(self):
        self.root.mkdir()
        target = self.directory / "outside.gitignore"
        target.write_text("# Preserve this\n")
        try:
            (self.root / ".gitignore").symlink_to(target)
        except (NotImplementedError, OSError):
            self.skipTest("This runner cannot create symlinks")
        with self.assertRaises(ValueError):
            self.configure()
        self.assertEqual(target.read_text(), "# Preserve this\n")
        self.assertFalse((self.root / "studio-workflow.json").exists())

    def test_gitignore_existing_bytes_are_restored_when_plugin_write_fails(self):
        self.root.mkdir()
        path = self.root / ".gitignore"
        original = b"# Game rules\r\n*.tmp\r\n# Last rule without newline"
        path.write_bytes(original)
        def fail_plugin(destination, content, mode=0o600):
            if destination.suffix == ".rbxmx":
                raise OSError("simulated plugin failure")
            atomic_write(destination, content, mode)
        with patch.object(installation, "atomic_write", side_effect=fail_plugin), self.assertRaises(OSError):
            self.configure()
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.root / "studio-workflow.json").exists())

    def test_gitignore_incomplete_owned_block_is_rejected(self):
        self.root.mkdir()
        path = self.root / ".gitignore"
        original = installation.GITIGNORE_START + "\n# incomplete\n"
        path.write_text(original)
        with self.assertRaises(ValueError):
            self.configure()
        self.assertEqual(path.read_text(), original)
        self.assertFalse((self.root / "studio-workflow.json").exists())


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.state = self.root / ".studio-workflow"
        self.state.mkdir()
        self.installation_id = "0123456789abcdef"
        self.workspace = SimpleNamespace(root=self.root, state=self.state, config={"installation_id": self.installation_id})
        self.stop_path = self.state / "supervisor.stop"

    def test_lock_prevents_a_second_supervisor(self):
        with (self.state / "supervisor.lock").open("a+b") as stream:
            lock_file(stream, blocking=False)
            with patch.object(supervisor.subprocess, "Popen") as spawn:
                self.assertFalse(supervisor.run(self.workspace))
            spawn.assert_not_called()

    def test_stop_file_terminates_child_and_restores_signals(self):
        child = Mock(pid=76543, stdout=io.BytesIO(b"server output\n"))
        child.poll.return_value = None
        child.wait.return_value = 0
        stopped = threading.Event()
        other = "fedcba9876543210"
        requests = iter((other, self.installation_id))

        def publish(timeout):
            self.assertEqual(timeout, supervisor.POLL_INTERVAL)
            identity = next(requests, None)
            self.assertIsNotNone(identity, "The supervisor ignored its own stop request")
            if identity == self.installation_id:
                self.assertEqual(self.stop_path.read_text(encoding="ascii"), other)
            supervisor.request_stop(self.stop_path, identity)
            return False

        with patch.object(supervisor.subprocess, "Popen", return_value=child) as start, \
                patch.object(stopped, "wait", side_effect=publish) as wait, \
                patch.object(supervisor, "terminate") as terminate, patch.object(supervisor.signal, "signal") as signals:
            self.assertTrue(supervisor.run(self.workspace, stopped=stopped))
        self.assertEqual(wait.call_count, 2, "A different installation's request must not stop this bridge")
        self.assertFalse(stopped.is_set(), "An individual stop must leave the shared event unset")
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0], [supervisor.sys.executable, "-m", "studioworkflow", "--root", str(self.root), "serve"])
        self.assertIn("PYTHONPATH", start.call_args.kwargs["env"])
        self.assertEqual(start.call_args.kwargs["cwd"], self.root)
        terminate.assert_called_once_with(child)
        child.wait.assert_called_once_with(timeout=8)
        self.assertEqual(signals.call_count, 4)
        self.assertFalse(self.stop_path.exists())
        self.assertEqual((self.state / "serve.log").read_bytes(), b"server output\n")

    def test_rotating_logs_stay_bounded(self):
        path = self.state / "serve.log"
        with patch.object(supervisor, "MAX_LOG_BYTES", 16):
            log = supervisor.RotatingLog(path)
            log.write(b"1234567890")
            log.write(b"abcdefghij")
            log.write(b"x" * 40)
            self.assertLessEqual(path.stat().st_size, 16)
            self.assertLessEqual(path.with_name("serve.previous.log").stat().st_size, 16)
        self.assertEqual(len(list(self.state.glob("*.log"))), 2)

    def test_drain_logs_short_diagnostics_before_pipe_closes(self):
        read_descriptor, write_descriptor = os.pipe()
        reader = os.fdopen(read_descriptor, "rb")
        writer = os.fdopen(write_descriptor, "wb")
        observed = threading.Event()
        received = []
        def record(content):
            received.append(content)
            observed.set()
        log = SimpleNamespace(write=record)
        thread = threading.Thread(target=supervisor._drain, args=(reader, log), daemon=True)
        thread.start()
        try:
            writer.write(b"short diagnostic\n")
            writer.flush()
            self.assertTrue(observed.wait(timeout=30), "Diagnostic stayed buffered until EOF")
            self.assertFalse(writer.closed)
            self.assertEqual(b"".join(received), b"short diagnostic\n")
        finally:
            writer.close()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertTrue(reader.closed)

    def test_child_exit_waits_before_restart(self):
        first = Mock(pid=76543, stdout=io.BytesIO())
        first.poll.return_value = 1
        first.returncode = 1
        second = Mock(pid=76544, stdout=io.BytesIO())
        second.poll.return_value = None
        second.wait.return_value = 0
        stopped = threading.Event()
        clock = 0
        starts = []

        def spawn(*arguments, **options):
            starts.append(clock)
            if len(starts) == 2:
                supervisor.request_stop(self.stop_path, self.installation_id)
                return second
            return first

        def wait(timeout):
            nonlocal clock
            self.assertEqual(timeout, 0.5)
            clock += timeout
            self.assertLessEqual(clock, 6, "The replacement failed to start or ignored the stop request")
            return False

        with patch.object(supervisor.subprocess, "Popen", side_effect=spawn), \
                patch.object(supervisor, "terminate") as terminate, \
                patch.object(supervisor.signal, "signal"), \
                patch.object(supervisor, "time", SimpleNamespace(monotonic=lambda: clock)), \
                patch.object(stopped, "wait", side_effect=wait):
            self.assertTrue(supervisor.run(self.workspace, stopped=stopped))
        self.assertEqual(starts, [0, 5.5], "Exit detected at the first poll, then a five-second delay")
        terminate.assert_called_once_with(second)
        second.wait.assert_called_once_with(timeout=8)
        self.assertTrue(first.stdout.closed and second.stdout.closed)
        self.assertFalse(self.stop_path.exists())

    def test_forced_windows_termination_cleans_process_tree(self):
        child = Mock(pid=76543)
        child.poll.return_value = None
        with patch.object(supervisor.os, "name", "nt"), patch.object(supervisor.subprocess, "run") as execute:
            supervisor.terminate(child, force=True)
        self.assertEqual(execute.call_args.args[0], ["taskkill", "/PID", "76543", "/T", "/F"])
        child.kill.assert_called_once_with()

    def test_posix_termination_targets_process_group(self):
        child = Mock(pid=76543)
        child.poll.return_value = None
        posix = SimpleNamespace(name="posix", getpgid=Mock(return_value=child.pid),
                                getsid=Mock(return_value=child.pid), killpg=Mock())
        with patch.object(supervisor, "os", posix), \
                patch.object(supervisor, "signal", SimpleNamespace(SIGTERM=15, SIGKILL=9)):
            supervisor.terminate(child)
            supervisor.terminate(child, force=True)
        self.assertEqual([call.args for call in posix.killpg.call_args_list], [(child.pid, 15), (child.pid, 9)])


if __name__ == "__main__":
    unittest.main()
