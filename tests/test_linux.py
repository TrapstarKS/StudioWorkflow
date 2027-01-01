"""Linux process identity, login service and picture requirements. Only synthetic files and processes of this test."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import (binaries, bridge_repair, diagnostics, installation, linux, mcp, playtest, studio,
                            supervisor)

ON_LINUX = unittest.skipUnless(sys.platform == "linux", "reads the /proc of a Linux kernel")


@ON_LINUX
class ProcessIdentityTest(unittest.TestCase):
    def process(self, *command):
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def running(self, program):
        """A process of a new executable at this path, which runs until it is killed."""
        # Not `sleep`: Ubuntu 26.04 has one executable for all of coreutils, which acts on the name it is given.
        shutil.copy2(shutil.which("sh"), program)
        child = self.process(str(program), "-c", "echo ready; read line")
        self.assertEqual(child.stdout.readline(), b"ready\n")
        return child

    def test_name_and_start_time_belong_to_the_process_and_do_not_change(self):
        name, started = linux.process_identity(os.getpid())
        self.assertEqual(name, os.path.basename(os.path.realpath(sys.executable)))
        self.assertTrue(0 < time.time() - started < 86400)
        self.assertEqual(linux.process_identity(os.getpid()), (name, started))

    def test_a_dead_process_and_an_unreaped_one_have_no_identity(self):
        child = self.process(sys.executable, "-c", "pass")
        child.stdout.read()
        deadline = time.monotonic() + 10
        while linux.process_identity(child.pid) is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNone(linux.process_identity(child.pid))
        child.wait()
        self.assertIsNone(linux.process_identity(child.pid))
        for invalid in (0, -1, None, "1", True, 2 ** 40):
            self.assertIsNone(linux.process_identity(invalid))

    def test_a_process_of_another_user_keeps_its_start_time(self):
        # PID 1 can be our own process in a container. Deny only the executable lookup.
        pid = os.getpid()
        before = linux.process_identity(pid)
        with mock.patch.object(linux.os, "readlink", side_effect=PermissionError) as denied:
            name, started = linux.process_identity(pid)
        denied.assert_called_once_with(f"/proc/{pid}/exe")
        self.assertIsNone(name)
        self.assertEqual(started, before[1])
        self.assertGreater(started, 0)

    def test_a_program_replaced_by_an_update_keeps_its_name(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        program = folder / "studioworkflow-tc (1)"
        child = self.running(program)
        before = linux.process_identity(child.pid)
        self.assertEqual(before[0], program.name)
        program.unlink()
        self.assertEqual(linux.process_identity(child.pid), before)
        self.assertIsNone(child.poll())

    def test_a_running_play_keeps_the_workspace_copy_until_it_ends(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target, source = folder / "play_test", folder / "new"
        child = self.running(target)
        source.write_bytes(b"new")
        old, new = (hashlib.sha256(path.read_bytes()).hexdigest() for path in (target, source))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=target))

        def replace():
            with bridge_repair.replace_play(folder, {"path": str(target), "sha256": old}, source, new) as copies:
                return copies
        self.assertNotIn(os.getpid(), linux.named_pids(target.name))
        self.assertIn(child.pid, linux.named_pids(target.name))
        with self.assertRaises(bridge_repair.InUse):
            replace()
        self.assertIsNone(child.poll())
        self.assertNotEqual(target.read_bytes(), b"new")
        child.kill()
        child.wait()
        copy, = replace()
        self.assertEqual(target.read_bytes(), b"new")
        self.assertTrue(os.access(target, os.X_OK))
        self.assertEqual(hashlib.sha256(Path(copy["backup"]).read_bytes()).hexdigest(), old)


class UnitSourceTest(unittest.TestCase):
    def test_special_characters_stay_literal(self):
        source = linux.unit_source("/home/a/Jogo 100% ação", [
            '/home/a/d\'água $x "y"/python', "-m", "studioworkflow", "--root", "/home/a/Jogo 100% $HOME ação", "run"],
            {"PYTHONPATH": "/home/a/100% $x\\y"})
        # systemd takes no quote in the path of the program, so the shell receives it as an argument.
        self.assertIn('ExecStart=/bin/sh -c "exec \\"$$0\\" \\"$$@\\"" "/home/a/d\'água $$x \\"y\\"/python" '
                      '"-m" "studioworkflow" "--root" "/home/a/Jogo 100%% $$HOME ação" "run"\n', source)
        self.assertIn("WorkingDirectory=/home/a/Jogo 100%% ação\n", source)
        self.assertIn('Environment="PYTHONPATH=/home/a/100%% $x\\\\y"\n', source)

    def test_a_stop_holds_and_a_crash_restarts(self):
        source = linux.unit_source("/home/a", ["/usr/bin/python3"], {})
        self.assertIn("Restart=on-failure\n", source)
        self.assertNotIn("KillMode", source)

    def test_a_path_cannot_add_lines_to_the_unit(self):
        for path in ("/home/a\nExecStartPre=/bin/x", "/home/a\x1b"):
            with self.assertRaisesRegex(ValueError, "control characters"):
                linux.unit_source(path, ["/usr/bin/python3", "--root", path], {})


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = self.home / "Meu Jogo ção"
        state = root / ".studio-workflow"
        state.mkdir(parents=True)
        self.workspace = SimpleNamespace(root=root, state=state, config={"installation_id": "0123456789abcdef"})
        self.record = state / "installation.json"
        self.record.write_text(json.dumps({"root": str(root), "installation_id": "0123456789abcdef"}), encoding="utf-8")
        self.enterContext(mock.patch.object(installation.sys, "platform", "linux"))
        self.enterContext(mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "config"),
                                                       "XDG_DATA_HOME": str(self.home / "data")}))
        for name in ("XDG_SESSION_TYPE", "XDG_RUNTIME_DIR"):
            os.environ.pop(name, None)
        self.stop = self.enterContext(mock.patch.object(supervisor, "request_stop"))
        self.enterContext(mock.patch.object(linux.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"))
        self.enterContext(mock.patch.object(linux.os, "getuid", return_value=1000, create=True))
        self.run = self.enterContext(mock.patch.object(linux.subprocess, "run", side_effect=self.system))
        self.lingering, self.may_linger, self.failing = False, True, None
        self.unit = self.home / "config/systemd/user/studioworkflow-0123456789abcdef.service"
        self.mark = self.home / "data/studioworkflow/linger-enabled"

    def system(self, command, **options):
        if command[0] == "loginctl":
            if command[-1].endswith("-linger") and self.may_linger:
                self.lingering = command[-1] == "enable-linger"
            return SimpleNamespace(returncode=0, stdout="yes\n" if self.lingering else "no\n", stderr="")
        self.assertEqual(command[:2], ["systemctl", "--user"])
        self.assertEqual(options["env"]["XDG_RUNTIME_DIR"], "/run/user/1000")
        return SimpleNamespace(returncode=int(command[2] == self.failing), stdout="", stderr="no such unit")

    def actions(self):
        return [call.args[0][2] for call in self.run.call_args_list if call.args[0][0] == "systemctl"]

    def test_install_starts_the_service_and_uninstall_leaves_nothing(self):
        self.assertEqual(installation.install_startup(self.workspace), self.unit)
        self.assertEqual(self.actions(), ["daemon-reload", "enable", "restart"])
        self.assertTrue(self.lingering)
        self.assertTrue(self.mark.exists())
        self.stop.assert_not_called()
        self.assertTrue(installation.startup_status(self.workspace)["configured"])
        self.assertIsNone(linux.service_note())
        installation.remove_startup(self.workspace)
        self.assertFalse(self.unit.exists())
        self.assertIn("disable", self.actions())
        self.assertFalse(self.lingering or self.mark.exists())
        self.assertEqual({key for key in json.loads(self.record.read_text(encoding="utf-8")) if "startup" in key}, set())

    def test_uninstall_keeps_lingering_the_user_already_had_or_another_service_needs(self):
        self.lingering = True
        installation.install_startup(self.workspace)
        installation.remove_startup(self.workspace)
        self.assertTrue(self.lingering)
        self.lingering = False
        installation.install_startup(self.workspace)
        wanted = self.unit.parent / "default.target.wants/other.service"
        wanted.parent.mkdir()
        wanted.write_text("", encoding="utf-8")
        installation.remove_startup(self.workspace)
        self.assertTrue(self.lingering)

    def test_lingering_lasts_until_the_last_game_is_removed(self):
        installation.install_startup(self.workspace)
        other = self.unit.with_name("studioworkflow-fedcba9876543210.service")
        other.write_text("", encoding="utf-8")
        installation.remove_startup(self.workspace)
        self.assertTrue(self.lingering and self.mark.exists())
        linux.deactivate(other)
        self.assertFalse(self.lingering or self.mark.exists())

    def test_a_bridge_already_running_stops_before_the_service_starts(self):
        running = [True, True, False]
        with mock.patch.object(installation, "_supervisor_running", side_effect=lambda _: running.pop(0)), \
                mock.patch.object(installation.time, "sleep"):
            installation.install_startup(self.workspace)
        self.stop.assert_called_once_with(self.workspace.state / "supervisor.stop", "0123456789abcdef")
        self.assertEqual((running, self.actions()), ([], ["daemon-reload", "enable", "restart"]))

    def test_a_linked_configuration_folder_is_followed(self):
        (self.home / "dotfiles").mkdir()
        try:
            (self.home / "config").symlink_to(self.home / "dotfiles", target_is_directory=True)
        except OSError:
            self.skipTest("this account cannot create links")
        unit = installation.install_startup(self.workspace)
        self.assertEqual(unit, self.home / "dotfiles/systemd/user" / self.unit.name)

    def test_a_service_that_does_not_start_leaves_no_file(self):
        before = self.record.read_bytes()
        self.failing = "restart"
        with self.assertRaisesRegex(ValueError, "restart failed: no such unit"):
            installation.install_startup(self.workspace)
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.actions(), ["daemon-reload", "enable", "restart", "disable"])
        self.assertEqual(self.record.read_bytes(), before)

    def test_without_permission_to_linger_the_note_names_the_command(self):
        self.may_linger = False
        installation.install_startup(self.workspace)
        self.assertFalse(self.mark.exists())
        self.assertIn("loginctl enable-linger", linux.service_note())


class StudioTest(unittest.TestCase):
    def test_open_explains_that_no_studio_exists_unless_one_is_connected_from_another_computer(self):
        workspace = SimpleNamespace(config={"places": {"main": {"place_id": 5}}})
        with mock.patch.object(studio.platform, "system", return_value="Linux"), \
                mock.patch.object(studio.studio_lifecycle, "phase"), \
                mock.patch.object(studio, "plugin_connected", return_value=False), \
                mock.patch.object(studio, "place_window_title", side_effect=AssertionError("no cloud read")):
            result = studio.open_place.__wrapped__(workspace, "main")
        self.assertEqual((result["state"], result["code"], result["retryable"]), ("failed", "studio_unavailable", False))
        self.assertIn("no Linux version", result["message"])


    def test_the_observer_is_refused_before_its_executable_is_looked_up(self):
        with mock.patch.object(mcp.sys, "platform", "linux"), mock.patch.object(binaries, "cargo_binary") as lookup, \
                self.assertRaisesRegex(mcp.ToolError, "signed in on this computer.*no Linux version"):
            mcp.observer_binary()
        lookup.assert_not_called()

    def test_the_doctor_passes_without_studio_and_warns_about_pictures(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / ".studio-workflow").mkdir()
        (root / "plugin.rbxmx").write_text("", encoding="utf-8")
        (root / ".studio-workflow/installation.json").write_text(json.dumps({"plugin": str(root / "plugin.rbxmx")}))
        index = SimpleNamespace(status=lambda: {"main": {"state": "waiting", "heartbeat_age_seconds": None}})
        with mock.patch.object(diagnostics.sys, "platform", "linux"), \
                mock.patch.object(diagnostics.shutil, "which", return_value="/usr/bin/git"), \
                mock.patch.object(diagnostics, "read_config", return_value={"places": {"main": {"place_id": 5}}, "port": 1}), \
                mock.patch.object(diagnostics, "Workspace", return_value=index), \
                mock.patch.object(diagnostics, "probe_health", return_value=(None, None, "offline")), \
                mock.patch.object(diagnostics, "service_problem", return_value=("offline", "run")), \
                mock.patch.object(linux, "vulkan_problem", return_value="Install: x"):
            result = diagnostics.doctor(root)
        checks = {item["name"]: item for item in result["checks"]}
        self.assertTrue(checks["platform"]["ok"] and checks["studio"]["ok"])
        self.assertEqual((result["pictures"], result["warnings"]), ("Install: x", []))
        self.assertEqual({name for name, item in checks.items() if not item["ok"]}, {"service", "plugin_version"})


class PictureTest(unittest.TestCase):
    def test_a_play_without_a_driver_is_told_the_package_and_not_to_wait_for_assets(self):
        # The text is gpu_failure's, in tc/src/visual.rs.
        step = {"ok": False, "error": "GPU unavailable. No Vulkan driver works here. No graphics card is required: ..."}
        for problem, hint in (("Install: x", "Install: x"), (None, "driver does not start here")):
            report = {"failed_step": 1, "steps": [step], "visual": {"first_frame_complete": False, "captures": []}}
            with self.subTest(problem=problem), mock.patch.object(linux, "vulkan_problem", return_value=problem):
                mcp.play_hints(report)
                self.assertEqual(len(report["hints"]), 1)
                self.assertIn(hint, report["hints"][0])

    def test_the_message_names_the_package_of_each_family(self):
        for release, command in (("ID=ubuntu\nID_LIKE=debian\n", "apt-get install libvulkan1 mesa-vulkan-drivers"),
                                 ('ID="rocky"\nID_LIKE="rhel centos fedora"\n', "dnf install vulkan-loader"),
                                 ("ID=arch\n", "pacman -S vulkan-icd-loader"), ("ID=other\n", "lavapipe")):
            with self.subTest(release=release), mock.patch("ctypes.CDLL", side_effect=OSError), \
                    mock.patch.object(Path, "read_text", return_value=release):
                self.assertIn(command, linux.vulkan_problem())
                self.assertIn("No graphics card is required", linux.vulkan_problem())


if __name__ == "__main__":
    unittest.main()
