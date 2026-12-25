"""Login, upgrade and endpoint contracts using synthetic local files only."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from studioworkflow import __version__, detached, installation, supervisor


class StartupTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = self.home / "Demo & Test"
        self.state = root / ".studio-workflow"
        self.state.mkdir(parents=True)
        self.identity = "0123456789abcdef"
        self.ws = SimpleNamespace(root=root, state=self.state, config={"installation_id": self.identity})
        self.record = self.state / "installation.json"
        self.folder = self.home / "real" / "Startup"
        self.folder.mkdir(parents=True)
        self.checkout = self.home / "host"
        self.modules = self.checkout / ".venv/Lib/site-packages"
        self.python = self.checkout / ".venv/Scripts/python.exe"
        for directory, version in [(self.modules, __version__), (self.checkout, "1.3.0")]:
            package = directory / "studioworkflow"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text(
                f'__version__ = "{version}"\nraise AssertionError("must never import")\n', encoding="utf-8")
        self.enterContext(patch.object(sys, "platform", "win32"))
        self.enterContext(patch.object(sys, "executable", str(self.python)))
        self.enterContext(patch.object(installation, "PACKAGE_ROOT", self.modules / "studioworkflow"))
        self.known = self.enterContext(patch.object(installation, "_windows_startup_folder", return_value=self.folder))
        self.launch = self.enterContext(patch.object(subprocess, "run"))
        self.direct = self.enterContext(patch.object(subprocess, "Popen"))
        self.enterContext(patch.object(detached, "OUTSIDE", True))  # off Windows a start would go through run
        self.request_stop = supervisor.request_stop
        self.stop = self.enterContext(patch.object(supervisor, "request_stop"))
        self.health = self.enterContext(patch.object(installation, "bridge_health", return_value={"code": {}}))
        self.enterContext(patch.object(installation, "_supervisor_running", return_value=False))
        self.real = self.folder / f"StudioWorkflow-{self.identity}.vbs"
        self.legacy = self.home / "sandbox/Microsoft/Windows/Start Menu/Programs/Startup" / self.real.name

    def previous_install(self):
        self.legacy.parent.mkdir(parents=True)
        self.legacy.write_bytes(installation._launcher_source(self.ws).encode())
        self.real.write_bytes(installation._launcher_source(self.ws, python_path=self.checkout).encode())
        self.record.write_text(json.dumps({
            "root": str(self.ws.root), "installation_id": self.identity, "startup_platform": "win32",
            "startup": str(self.legacy), "startup_sha256": hashlib.sha256(self.legacy.read_bytes()).hexdigest(),
            "module_directory": str(self.modules), "python_executable": str(self.python),
        }), encoding="utf-8")

    def snapshot(self):
        return {p: p.read_bytes() for p in (self.legacy, self.real, self.record)}

    def test_status_reads_real_module_without_import_or_migration(self):
        self.previous_install()
        before = self.snapshot()
        status = installation.startup_status(self.ws)
        self.assertEqual(status["version"], "1.3.0")
        self.assertEqual(status["path"], str(self.real))
        self.assertEqual(status["python_path"], str(self.checkout))
        self.assertIn("warning", status)
        self.assertEqual(before, self.snapshot())
        self.launch.assert_not_called()
        self.direct.assert_not_called()

    def test_migrate_exact_generated_pair_and_ignore_process_appdata(self):
        self.previous_install()
        for appdata in ("one", "two"):
            with patch.dict(os.environ, {"APPDATA": str(self.home / appdata), "PYTHONPATH": "private-environment"}):
                self.assertEqual(installation.install_startup(self.ws), self.real)
                status = installation.startup_status(self.ws)
                self.assertTrue(status["current"])
                self.assertEqual(status["version"], __version__)
                self.assertEqual(status["python_path"], str(self.modules))
                self.assertNotIn("private-environment", self.real.read_text())
                self.assertFalse(self.legacy.exists())

    def test_edited_copy_on_either_side_blocks_stop(self):
        self.previous_install()
        for path in (self.real, self.legacy):
            original = path.read_bytes()
            path.write_bytes(original + b"' user edit")
            before = self.snapshot()
            result = installation.restart_bridge(self.ws)
            self.assertEqual(result["status"], "kept")
            self.assertIn("error", result)
            self.assertEqual(before, self.snapshot())
            path.write_bytes(original)
        self.stop.assert_not_called()
        self.launch.assert_not_called()
        self.direct.assert_not_called()

    def test_missing_login_launcher_is_not_recreated_by_update(self):
        installation.install_startup(self.ws)
        self.real.unlink()
        result = installation.restart_bridge(self.ws)
        self.assertEqual(result["status"], "kept")
        self.assertFalse(self.real.exists())
        self.stop.assert_not_called()

    def test_no_login_still_restarts_directly_and_checks_health(self):
        self.health.side_effect = [{"ok": True}, None, {"ok": True, "code": {"fingerprint": "old"}}]
        result = installation.restart_bridge(self.ws)
        self.assertEqual(result, {"restarted": True, "current": False, "status": "restarted"})
        self.direct.assert_called_once()
        self.launch.assert_not_called()

    def test_correct_filename_and_hash_alone_do_not_prove_legacy_ownership(self):
        self.previous_install()
        self.legacy.write_bytes(b"unrelated")
        record = json.loads(self.record.read_text())
        record["startup_sha256"] = hashlib.sha256(self.legacy.read_bytes()).hexdigest()
        self.record.write_text(json.dumps(record))
        before = self.snapshot()
        self.assertEqual(installation.restart_bridge(self.ws)["status"], "kept")
        self.stop.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_no_record_cannot_claim_matching_file(self):
        self.real.write_bytes(installation._launcher_source(self.ws).encode())
        with self.assertRaisesRegex(ValueError, "unowned"):
            installation.install_startup(self.ws)
        self.assertFalse(self.record.exists())

    def test_lookup_failure_does_not_fall_back_to_environment(self):
        self.previous_install()
        self.known.side_effect = OSError("do not expose")
        result = installation.restart_bridge(self.ws)
        self.assertEqual(result["status"], "kept")
        self.assertNotIn("do not expose", str(result))
        self.assertIn("warning", installation.startup_status(self.ws))
        self.stop.assert_not_called()

    def test_write_failure_precedes_stop(self):
        self.previous_install()
        before = self.snapshot()
        write = installation.atomic_write

        def fail(path, *args, **kwargs):
            if path == self.record:
                raise PermissionError
            write(path, *args, **kwargs)

        with patch.object(installation, "atomic_write", side_effect=fail):
            result = installation.restart_bridge(self.ws)
        self.assertEqual(result["status"], "kept")
        self.stop.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_launch_failure_rolls_back_both_files_and_recovers_directly(self):
        self.previous_install()
        before = self.snapshot()
        self.health.side_effect = [{"ok": True}, None, {"ok": True, "code": {"fingerprint": "fresh"}}]
        self.launch.side_effect = subprocess.CalledProcessError(7, ["sensitive argument"])
        with patch("studioworkflow.code_fingerprint", return_value="fresh"):
            result = installation.restart_bridge(self.ws)
        self.stop.assert_called_once_with(self.state / "supervisor.stop", self.identity, command="update")
        self.direct.assert_called_once()
        self.assertEqual(result["status"], "restarted_without_startup")
        self.assertTrue(result["restarted"] and result["current"])
        self.assertIn("exit code 7", result["error"])
        self.assertNotIn("sensitive argument", str(result))
        self.assertEqual(before, self.snapshot())

    def test_silent_launch_failure_needs_health_and_respects_concurrent_edit(self):
        self.previous_install()
        self.health.side_effect = [{}, None, None, None]
        self.launch.side_effect = lambda *a, **kw: self.real.write_bytes(b"user replacement")
        result = installation.restart_bridge(self.ws, timeout=0)
        self.assertEqual(result["status"], "recovery_failed")
        self.assertIn("incomplete rollback", result["error"])
        self.assertIn("health", result["recovery_error"])
        self.assertFalse(result["restarted"])
        self.assertEqual(self.real.read_bytes(), b"user replacement")

    def test_never_start_second_supervisor_during_unconfirmed_stop(self):
        self.previous_install()
        before = self.snapshot()
        result = installation.restart_bridge(self.ws, timeout=0)
        self.assertEqual(result["status"], "stop_unconfirmed")
        self.assertEqual(before, self.snapshot())
        self.direct.assert_not_called()
        self.launch.assert_not_called()

    def test_log_only_accepts_known_command_and_matching_marker(self):
        path = self.state / "supervisor.stop"
        log = Mock()
        with patch.object(sys, "argv", ["not-for-log"]):
            self.request_stop(path, self.identity, command="update")
            self.assertEqual(path.read_bytes(), self.identity.encode())
            marker = supervisor._matching_stop(path, self.identity)
            origin = path.with_suffix(".origin")
            supervisor._log_stop(log, path, marker)
            self.assertRegex(log.write.call_args.args[0], rf"^\d{{4}}-.*Z Accepted stop request pid={os.getpid()} command=update\.\n$")
            for content in (f"{marker[0]} {marker[1]} 123 private", "0 0 123 update"):
                origin.write_text(content)
                supervisor._log_stop(log, path, marker)
                self.assertIn("pid=unknown command=unknown", log.write.call_args.args[0])


class PluginTest(unittest.TestCase):
    def test_old_and_new_endpoints_reserve_their_place_and_port(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = {"installation_id": "0123456789abcdef", "places": {"demo": {"place_id": 1}}, "port": 12123}
        path = directory / installation._plugin_name(config["installation_id"])
        source = installation._plugin_xml(config, "synthetic")
        self.assertIn("http://localhost:12123", source)
        for host in ("localhost", "127.0.0.1", "localhost.invalid", "127.0.0.2", "localhost@external"):
            model = ET.fromstring(source.replace("http://localhost:12123", f"http://{host}:12123"))
            script = model.find(".//ProtectedString").text
            metadata = installation._plugin_metadata(config, script)
            model.insert(0, ET.Comment(installation.PLUGIN_METADATA_PREFIX + json.dumps(metadata)))
            path.write_bytes(ET.tostring(model, encoding="utf-8"))
            result = installation._installed_plugin_metadata(path)
            if host in ("localhost", "127.0.0.1"):
                self.assertEqual(result, metadata)
                self.assertNotIn("synthetic", str(result))
            else:
                self.assertIsNone(result)
