"""Only disposable local files and simulated network/process probes."""

from contextlib import ExitStack
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from studioworkflow import (__version__, binaries, bridge_ports, bridge_repair, installation, opencloud, playtest,
                            prebuilt, supervisor)


class TemporaryRoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / ".studio-workflow"
        self.state.mkdir()
        self.workspace = SimpleNamespace(root=self.root, state=self.state,
                                         config={"port": 30001, "installation_id": "0123456789abcdef"})


class InstalledPlugin(TemporaryRoot):
    def test_release_marker_is_verified_independently_of_the_launcher(self):
        config = self.workspace.config
        config["places"] = {"demo": {"place_id": 1}}
        plugin = self.root / installation._plugin_name(config["installation_id"])
        generated = installation._plugin_xml(config, "synthetic").encode()
        marker = f'local pluginVersion = "{__version__}"'.encode()
        self.assertIn(marker, generated)
        for source, version in ((generated, __version__), (generated.replace(marker, b""), None),
                                (generated.replace(marker, b'local pluginVersion = "invalid"'), None)):
            plugin.write_bytes(source)
            record = {"root": str(self.root), "installation_id": config["installation_id"],
                      "plugin": str(plugin), "plugin_directory": str(self.root),
                      "plugin_sha256": hashlib.sha256(source).hexdigest()}
            with patch.object(installation, "_read_record", return_value=record):
                status = installation.startup_status(self.workspace)
                self.assertEqual(status["package_version"], __version__)
                self.assertEqual(status["plugin_version"], version)
                self.assertIsNone(status["version"])
                self.assertNotIn("synthetic", json.dumps(status))
                plugin.write_bytes(generated + b" ")
                self.assertIsNone(installation.startup_status(self.workspace)["plugin_version"])


class PortAndSupervisor(TemporaryRoot):
    def test_localized_range_uses_numbers_and_a_bounded_subprocess(self):
        output = b"Inicio : 22000\r\nTamanho : 8192\r\n"
        with patch.dict(os.environ, SystemRoot=str(self.root)), \
                patch.object(bridge_ports.subprocess, "run", return_value=SimpleNamespace(stdout=output)) as run:
            self.assertEqual(bridge_ports._dynamic_range(), range(22000, 30192))
        self.assertEqual(run.call_args.kwargs["timeout"], 2)

    def test_allocation_avoids_dynamic_reserved_and_unbindable_ports(self):
        dynamic = range(20000, 39997)
        with patch.object(bridge_ports, "_dynamic_range", return_value=dynamic), \
                patch.object(bridge_ports, "probe", side_effect=[OSError(), None]) as probe:
            selected = bridge_ports.windows_port({39997, 40000})
        self.assertIn(selected, (39998, 39999))
        self.assertEqual({c.args[0] for c in probe.call_args_list}, {39998, 39999})

    def test_allocation_is_bounded(self):
        with patch.object(bridge_ports, "_dynamic_range", return_value=range(49152, 65536)), \
                patch.object(bridge_ports, "probe", side_effect=OSError()) as probe:
            with self.assertRaisesRegex(ValueError, "init --port"):
                bridge_ports.windows_port(set())
        self.assertEqual(probe.call_count, 128)

    def test_no_port_switch_and_no_health_secret_to_foreign_listener(self):
        for number in (10013, 10048):
            with self.subTest(number=number), ExitStack() as ctx:
                ctx.enter_context(patch.object(installation, "_read_record", return_value={}))
                ctx.enter_context(patch.object(installation, "_record_matches"))
                ctx.enter_context(patch.object(bridge_ports, "probe", side_effect=OSError(number, "detail")))
                ctx.enter_context(patch.object(bridge_ports, "_owner", return_value={"pid": 8, "name": "other.exe"}))
                health = ctx.enter_context(patch.object(installation, "bridge_health"))
                start = ctx.enter_context(patch.object(installation, "_start_direct"))
                result = installation.restart_bridge(self.workspace)
                self.assertEqual(result["code"], "bridge_bind_failed")
                self.assertEqual(result["port"], self.workspace.config["port"])
                self.assertEqual(result["owner"]["pid"], 8)
                self.assertIn("init --port", result["action"])
                self.assertNotIn("detail", json.dumps(result))
                health.assert_not_called()
                start.assert_not_called()

    def test_diagnostic_fenced_by_port_pid_installation_and_timestamp(self):
        report = bridge_ports.record_failure(self.workspace, OSError(errno.EADDRINUSE, "detail"))
        read = lambda **kwargs: bridge_ports.bind_failure(self.workspace, **kwargs)
        self.assertEqual(read(pid=os.getpid())["code"], "bridge_bind_failed")
        self.assertIsNone(read(pid=os.getpid() + 1))
        self.assertIsNone(read(since=report["at"] + 1))
        self.workspace.config["port"] += 1
        self.assertIsNone(read())
        self.workspace.config["port"] -= 1
        self.workspace.config["installation_id"] = "other"
        self.assertIsNone(read())

    def test_supervisor_records_reason_and_does_not_restart_bind_failure(self):
        def child(*args, **kwargs):
            bridge_ports.record_failure(self.workspace, OSError(errno.EACCES, "detail"))
            return Mock(pid=os.getpid(), poll=Mock(return_value=1), returncode=1, stdout=io.BytesIO())

        stopped = threading.Event()
        with patch.object(supervisor.subprocess, "Popen", side_effect=child) as spawn, \
                patch.object(supervisor.signal, "signal"), patch.object(stopped, "wait", return_value=False):
            with self.assertRaisesRegex(supervisor.StartupError, "bridge_bind_failed"):
                supervisor.run(self.workspace, stopped=stopped)
        spawn.assert_called_once()
        status = json.loads((self.state / "supervisor.heartbeat").read_text())
        self.assertEqual((status["state"], status["reason"]), ("stopped", "bridge_bind_failed"))
        self.assertIn("Supervisor exited", (self.state / "supervisor.log").read_text())

    def test_supervisor_bounds_unknown_launch_failures(self):
        stopped = threading.Event()
        with patch.object(supervisor.subprocess, "Popen", side_effect=OSError("private-detail")) as spawn, \
                patch.object(supervisor.signal, "signal"), patch.object(supervisor, "RESTART_DELAY", 0), \
                patch.object(stopped, "wait", return_value=False):
            with self.assertRaisesRegex(supervisor.StartupError, "three times"):
                supervisor.run(self.workspace, stopped=stopped)
        self.assertEqual(spawn.call_count, 3)
        self.assertNotIn("private-detail", (self.state / "supervisor.log").read_text())

    def test_drain_omits_payload_and_bounds_partial_lines(self):
        log = io.BytesIO()
        stream = io.BytesIO(b"token=omitted\nPermissionError: [WinError 10013] omitted\n" + b"x" * 90000)
        supervisor._drain(stream, log)
        self.assertIn(b"10013", log.getvalue())
        self.assertNotIn(b"token=", log.getvalue())
        self.assertNotIn(b"WinError 10013] omitted", log.getvalue())
        self.assertLess(len(log.getvalue()), 180)


class Repair(TemporaryRoot):
    def setUp(self):
        super().setUp()
        self.play = self.root / "local" / "play_test.exe"
        self.play.parent.mkdir()
        self.play.write_bytes(b"old")
        self.folder = self.root / "verified"
        self.folder.mkdir()
        self.source = self.folder / self.play.name
        self.source.write_bytes(b"new")
        self.digest = hashlib.sha256(b"new").hexdigest()
        self.release = SimpleNamespace(files={self.play.name: self.digest})
        self.enterContext(patch.object(sys, "prefix", str(self.root)))
        self.enterContext(patch.object(playtest, "workspace_binary", return_value=self.play))
        self.enterContext(patch.object(prebuilt, "configured_archive", return_value=None))
        self.enterContext(patch.object(prebuilt, "host_target", return_value="windows-x64"))
        self.enterContext(patch.object(prebuilt, "selected", return_value=self.release))
        self.enterContext(patch.object(prebuilt, "installed", return_value=self.source))
        self.install = self.enterContext(patch.object(prebuilt, "install", return_value=self.folder))
        self.enterContext(patch.object(binaries, "file_name", side_effect=lambda name: name + ".exe"))
        self.status = self.enterContext(patch.object(binaries, "binary_status", side_effect=self.inspect))
        self.idle = self.enterContext(patch.object(bridge_repair, "_idle"))

    def inspect(self, root):
        current = prebuilt._file_hash(self.play)
        return {"play_test": dict(source="workspace", available=True, stale=current != self.digest,
                                  path=str(self.play), sha256=current),
                "studioworkflow-tc": dict(source="prebuilt", available=True, stale=False,
                                          path=str(self.folder / "studioworkflow-tc.exe"))}

    def test_preview_never_installs(self):
        plan = installation.binary_update_plan(self.root)
        self.assertEqual(plan["binaries"]["play_test"]["path"], str(self.play))
        self.assertEqual(self.play.read_bytes(), b"old")
        self.install.assert_not_called()

    def test_success_is_backed_up_and_idempotent(self):
        result = installation.update_binaries(self.root)
        self.assertTrue(result["ok"])
        copy, = result["replaced"]
        self.assertEqual(Path(copy["backup"]).read_bytes(), b"old")
        self.assertEqual(self.play.read_bytes(), b"new")
        again = installation.update_binaries(self.root)
        self.assertEqual(again["replaced"], [])
        self.assertEqual(len(list(self.play.parent.glob("*.bak"))), 1)

    def test_recheck_while_play_is_active_keeps_old_file(self):
        self.idle.side_effect = [None, bridge_repair.InUse()]
        result = installation.update_binaries(self.root)
        self.assertEqual(result["code"], "binary_in_use")
        self.assertEqual(list(self.play.parent.iterdir()).count(self.play), 1)
        self.assertEqual(self.play.read_bytes(), b"old")
        self.assertFalse(list(self.play.parent.glob("*.tmp")))

    def test_play_with_an_extra_hardlink_is_preserved(self):
        second = self.root / "another.exe"
        try:
            os.link(self.play, second)
        except OSError:
            self.skipTest("Hard links unavailable")
        self.assertFalse(installation.update_binaries(self.root)["ok"])
        self.assertEqual(self.play.read_bytes(), b"old")
        self.assertEqual(second.read_bytes(), b"old")
        self.idle.assert_not_called()

    def test_tampered_package_never_replaces_copy(self):
        self.source.write_bytes(b"different")
        self.assertFalse(installation.update_binaries(self.root)["ok"])
        self.assertEqual(self.play.read_bytes(), b"old")

    def test_failed_post_install_validation_restores_original(self):
        self.status.side_effect = [self.inspect(self.root), RuntimeError("unverified")]
        result = installation.update_binaries(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "binary_update_failed")
        self.assertEqual(self.play.read_bytes(), b"old")
        self.assertFalse(list(self.play.parent.glob("*.bak")))

    def test_rollback_never_overwrites_an_intervening_change(self):
        def race(root):
            if self.play.read_bytes() == b"new":
                self.play.write_bytes(b"local change")
                raise ValueError("concurrent replacement")
            return self.inspect(root)

        self.status.side_effect = race
        result = installation.update_binaries(self.root)
        self.assertEqual(result["code"], "binary_rollback_failed")
        self.assertEqual(Path(result["backup"]).read_bytes(), b"old")
        self.assertEqual(self.play.read_bytes(), b"local change")

    def update_during_recheck(self, change, *, fail=False):
        def race(root):
            rows = self.inspect(root)
            if self.status.call_count == 2:
                self.assertEqual(rows["play_test"]["sha256"], self.digest)
                change()
                if fail:
                    raise ValueError("post-install verification failed")
            return rows

        self.status.side_effect = race
        result = installation.update_binaries(self.root)
        self.assertEqual(self.status.call_count, 2)
        self.assertFalse(result["ok"])
        return result

    def overwrite_in_place(self, path):
        before = path.stat()
        path.write_bytes(b"alt")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertTrue(os.path.samestat(before, after))
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))

    def unchanged_ctime(self):
        # Simulate creation-time ctime on all hosts so only the fresh hash reveals the edit.
        original = bridge_repair._file_identity

        def stamp(info):
            common, _, created = original(info)
            return common, 1, created

        return patch.object(bridge_repair, "_file_identity", stamp)

    def assert_preserved(self, result, target=b"new", backup=b"old"):
        self.assertEqual(result["code"], "binary_rollback_failed")
        saved, = self.play.parent.glob("*.bak")
        self.assertEqual(Path(result["backup"]), saved)
        self.assertEqual(saved.read_bytes(), backup)
        self.assertEqual(self.play.read_bytes(), target)

    def test_rollback_preserves_same_size_edit_with_restored_mtime(self):
        with self.unchanged_ctime():
            result = self.update_during_recheck(lambda: self.overwrite_in_place(self.play), fail=True)
        self.assert_preserved(result, target=b"alt")

    def test_successful_status_cannot_hide_a_later_edit(self):
        with self.unchanged_ctime():
            result = self.update_during_recheck(lambda: self.overwrite_in_place(self.play))
        self.assert_preserved(result, target=b"alt")

    def test_idempotent_update_rechecks_after_status_without_creating_a_backup(self):
        self.play.write_bytes(b"new")
        with self.unchanged_ctime():
            result = self.update_during_recheck(lambda: self.overwrite_in_place(self.play))
        self.assertEqual(result["code"], "binary_update_failed")
        self.assertEqual(self.play.read_bytes(), b"alt")
        self.assertFalse(list(self.play.parent.glob("*.bak")))
        self.idle.assert_not_called()

    def test_rollback_refuses_an_edited_backup_with_restored_mtime(self):
        def change():
            saved, = self.play.parent.glob("*.bak")
            self.overwrite_in_place(saved)

        with self.unchanged_ctime():
            result = self.update_during_recheck(change, fail=True)
        self.assert_preserved(result, backup=b"alt")

    def test_success_requires_the_original_backup_even_if_replaced_with_identical_bytes(self):
        def change():
            saved, = self.play.parent.glob("*.bak")
            info = saved.stat()
            other = self.root / "alternate"
            other.write_bytes(saved.read_bytes())
            os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
            other.replace(saved)
            self.assertFalse(os.path.samestat(saved.stat(), info))

        self.assert_preserved(self.update_during_recheck(change))

    def test_play_starting_before_rollback_preserves_both_files(self):
        def started():
            self.idle.side_effect = bridge_repair.InUse("Play started")

        self.assert_preserved(self.update_during_recheck(started, fail=True))

    def test_uncertain_process_state_prevents_rollback(self):
        def unavailable():
            self.idle.side_effect = OSError("process probe unavailable")

        self.assert_preserved(self.update_during_recheck(unavailable, fail=True))

    def edit_during_idle(self, step, pattern):
        edited = []

        def probe():
            if self.idle.call_count == step:
                self.assertEqual(self.status.call_count, step - 1)
                self.assertEqual(self.play.read_bytes(), b"old" if step == 2 else b"new")
                path, = self.play.parent.glob(pattern)
                self.overwrite_in_place(path)
                edited.append(path)

        self.idle.side_effect = probe
        # Allow a concurrent writer even on Windows to isolate the post-probe hash check.
        with self.unchanged_ctime(), patch.object(bridge_repair, "_reader", lambda path, exclusive: path.open("rb")), \
                patch.object(os, "replace", wraps=os.replace) as replace:
            if step == 3:
                result = self.update_during_recheck(lambda: None, fail=True)
            else:
                result = installation.update_binaries(self.root)
            self.assertEqual(replace.call_count, step - 2)
        self.assertEqual(self.idle.call_count, step)
        self.assertEqual(self.status.call_count, step - 1)
        path, = edited
        self.assertEqual(path.read_bytes(), b"alt")
        return result

    def test_target_edited_during_pre_swap_probe_is_not_overwritten(self):
        result = self.edit_during_idle(2, self.play.name)
        self.assertEqual(result["code"], "binary_update_failed")
        saved, = self.play.parent.glob("*.bak")
        self.assertEqual(saved.read_bytes(), b"old")

    def test_staged_file_edited_during_pre_swap_probe_is_neither_installed_nor_deleted(self):
        result = self.edit_during_idle(2, "*.tmp")
        self.assertEqual(result["code"], "binary_update_failed")
        self.assertEqual(self.play.read_bytes(), b"old")

    def test_backup_edited_during_pre_swap_probe_is_not_deleted(self):
        result = self.edit_during_idle(2, "*.bak")
        self.assertEqual(result["code"], "binary_update_failed")
        self.assertEqual(self.play.read_bytes(), b"old")

    def test_rollback_probe_edit_to_target_preserves_both_files(self):
        self.assert_preserved(self.edit_during_idle(3, self.play.name), target=b"alt")

    def test_rollback_probe_edit_to_backup_preserves_both_files(self):
        self.assert_preserved(self.edit_during_idle(3, "*.bak"), backup=b"alt")

    def test_cleanup_preserves_a_different_file_with_identical_contents(self):
        discard = bridge_repair._discard
        replaced = []

        def race(path, stamp, digest, *required):
            other = self.root / "other"
            other.write_bytes(path.read_bytes())
            os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            other.replace(path)
            self.assertFalse(os.path.samestat(stamp, path.stat()))
            replaced.append(path)
            discard(path, stamp, digest, *required)

        self.idle.side_effect = [None, bridge_repair.InUse()]
        with patch.object(bridge_repair, "_discard", race):
            result = installation.update_binaries(self.root)
        self.assertEqual(result["code"], "binary_update_failed")
        self.assertEqual({path.suffix: path.read_bytes() for path in replaced}, {".tmp": b"new", ".bak": b"old"})
        self.assertEqual(self.play.read_bytes(), b"old")

    def test_reused_staging_name_survives_successful_update(self):
        move = os.replace
        reused = []

        def race(source, target):
            move(source, target)
            Path(source).write_bytes(b"alt")
            reused.append(Path(source))

        with patch.object(os, "replace", race):
            result = installation.update_binaries(self.root)
        self.assertTrue(result["ok"])
        path, = reused
        self.assertEqual(path.read_bytes(), b"alt")
        self.assertEqual(self.play.read_bytes(), b"new")

    @unittest.skipUnless(os.name == "nt", "Windows sharing modes")
    def test_windows_blocks_writers_during_both_process_probes(self):
        guarded = []

        def probe():
            if self.idle.call_count > 1:
                for path in self.play.parent.iterdir():
                    if path.suffix in (".exe", ".bak", ".tmp"):
                        with self.assertRaises(PermissionError), path.open("r+b"):
                            self.fail("unexpected write access")
                        guarded.append((self.idle.call_count, path.suffix))

        self.idle.side_effect = probe
        result = self.update_during_recheck(lambda: None, fail=True)
        self.assertEqual(result["code"], "binary_update_failed")
        self.assertCountEqual(guarded, [(2, ".exe"), (2, ".bak"), (2, ".tmp"), (3, ".exe"), (3, ".bak")])
        self.assertEqual(self.play.read_bytes(), b"old")
        self.assertFalse(list(self.play.parent.glob("*.bak")))

    def test_override_is_never_modified(self):
        rows = self.inspect(self.root)
        rows["play_test"]["source"] = "override"
        self.status.side_effect = [rows]
        result = installation.update_binaries(self.root)
        self.assertFalse(result["ok"])
        self.assertIn(str(self.play), result["action"])
        self.assertEqual(self.play.read_bytes(), b"old")
        self.idle.assert_not_called()


class Transport(unittest.TestCase):
    def test_connectivity_is_distinct_from_http_denial(self):
        cloud = object.__new__(opencloud.OpenCloud)
        cloud.key = ""
        denied = HTTPError("", 403, "detail", {}, io.BytesIO(b"detail"))
        self.addCleanup(denied.close)
        for error, code, retry in ((URLError("detail"), "cloud_unreachable", True),
                                    (TimeoutError("detail"), "cloud_unreachable", True),
                                    (denied, "key_rejected", False)):
            with self.subTest(code=code), patch.object(opencloud, "tls_context"), \
                    patch.object(opencloud, "urlopen", side_effect=error), self.assertRaises(opencloud.CloudError) as caught:
                cloud.call("GET", "/detail")
            self.assertEqual((caught.exception.code, caught.exception.retryable), (code, retry))
            self.assertNotIn("detail", str(caught.exception))
