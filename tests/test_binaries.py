"""Binary lookup across target folders, observer staleness and the background rebuild."""

import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import binaries, mcp, playtest, rbxl, syntax

BUILD_FAILURE = "cargo exited with code 101 (E0425). Check .studio-workflow/tc-build.log locally."


def build(folder, name, age=0.0):
    release = Path(folder) / "release"
    release.mkdir(parents=True, exist_ok=True)
    binary = release / binaries.file_name(name)
    binary.write_bytes(b"binary")
    moment = time.time() - age
    os.utime(binary, (moment, moment))
    return binary


class Checkout(unittest.TestCase):
    """Like a machine that set CARGO_TARGET_DIR after its first build, so both folders hold builds."""

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # The lookup is the same on every system. Linux refuses the observer before it.
        self.enterContext(mock.patch.object(mcp, "studio_absent", return_value=None))
        self.installed = self.enterContext(mock.patch.object(binaries.prebuilt, "installed", return_value=None))
        self.enterContext(mock.patch.object(binaries.prebuilt, "host_target", return_value=None))
        self.enterContext(mock.patch.object(mcp.subprocess, "Popen", side_effect=AssertionError("unexpected process")))
        self.enterContext(mock.patch("urllib.request.urlopen", side_effect=AssertionError("unexpected download")))
        self.repository = self.base / "checkout"
        (self.repository / "tc" / "src").mkdir(parents=True)
        self.local = self.repository / "tc" / "target"
        self.tools = self.repository / "tools" / "target"
        self.core = self.repository / "core" / "target"
        self.shared = self.base / "shared-target"
        self.enterContext(mock.patch.dict(os.environ, {"PATH": "", "CARGO_TARGET_DIR": str(self.shared)}, clear=True))
        self.enterContext(mock.patch.object(mcp, "REPOSITORY", self.repository))
        self.enterContext(mock.patch.object(mcp, "REBUILD", {}))

    def source(self, age):
        source = self.repository / "tc" / "src" / "main.rs"
        source.write_text("fn main() {}\n", encoding="utf-8")
        moment = time.time() - age
        os.utime(source, (moment, moment))
        return source


class BinaryLookupTest(Checkout):
    def path_tool(self, folder, name):
        tool = build(self.base / folder, name)
        if os.name != "nt":
            tool.chmod(0o700)
        return tool

    def test_relative_target_directory_is_under_the_checkout(self):
        with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": "target local"}):
            binary = build(self.repository / "target local", "play_test")
            self.assertEqual(binaries.build_folder(self.repository), binary.parent)
            self.assertEqual(binaries.cargo_binary("play_test", self.repository), binary)

    def test_packaged_tools_precede_builds_and_path_but_not_overrides(self):
        tools = (("play_test", "STUDIOWORKFLOW_PLAY_TEST", playtest.play_binary),
                 ("rbx_query", "STUDIOWORKFLOW_RBX_QUERY", rbxl.query_binary),
                 ("luau_check", "STUDIOWORKFLOW_LUAU_CHECK", syntax.checker_binary),
                 ("studioworkflow-tc", "STUDIOWORKFLOW_TC", mcp.observer_binary))
        for module in (playtest, rbxl, syntax):
            self.enterContext(mock.patch.object(module, "REPOSITORY", self.repository))
        for system, suffix in (("nt", ".exe"), ("posix", "")):
            # Keep pathlib on the host OS while simulating the native filename convention.
            host = SimpleNamespace(name=system, environ=os.environ, pathsep=os.pathsep,
                                   access=os.access, X_OK=os.X_OK)
            for name, variable, lookup in tools:
                with self.subTest(system=system, tool=name), mock.patch.object(binaries, "os", host):
                    self.assert_lookup_order(name, name + suffix, variable, lookup)

    def assert_lookup_order(self, name, filename, variable, lookup):
        local = build(self.shared, name)
        on_path = self.path_tool("path", name)
        os.environ["PATH"] = str(on_path.parent)
        packaged = self.base / "Instalação local" / filename
        self.installed.reset_mock(side_effect=True)
        self.installed.return_value = packaged
        with mock.patch.dict(os.environ, {variable: ""}):
            self.assertEqual(lookup(), packaged)
        self.installed.assert_called_once_with(filename, fresh=True)

        self.installed.side_effect = RuntimeError("bad checksum")
        error = mcp.ToolError if name == "studioworkflow-tc" else RuntimeError
        with self.assertRaisesRegex(error, "bad checksum"):
            lookup()
        override = self.base / "Versão explícita" / filename
        self.installed.reset_mock()
        with mock.patch.dict(os.environ, {variable: str(override)}):
            self.assertEqual(lookup(), override)
        self.installed.assert_not_called()

        self.installed.side_effect = None
        self.installed.return_value = None
        self.assertEqual(lookup(), local)
        local.unlink()
        self.assertEqual(lookup(), on_path)

    def test_path_skips_denied_and_inaccessible_files_in_order(self):
        candidates = [self.path_tool(folder, "rbx_query")
                      for folder in ("denied", "inaccessible", "Versão válida", "later")]
        os.environ["PATH"] = os.pathsep.join(str(path.parent) for path in candidates)
        with mock.patch.object(os, "access", wraps=os.access,
                               side_effect=[False, PermissionError(), mock.DEFAULT]) as access:
            self.assertEqual(binaries.cargo_binary("rbx_query", self.repository), candidates[2])
            self.assertEqual(access.call_args_list, [mock.call(path, os.X_OK) for path in candidates[:3]])

    def test_path_without_an_accessible_candidate_reports_a_missing_tool(self):
        tool = self.path_tool("denied", "luau_check")
        os.environ["PATH"] = str(tool.parent)
        with mock.patch.object(os, "access", side_effect=PermissionError("private path")):
            self.assertIsNone(binaries.on_path(tool.name))
            with self.assertRaisesRegex(RuntimeError, "luau_check is not built") as error:
                binaries.cargo_binary("luau_check", self.repository)
        self.assertNotIn("private path", str(error.exception))

    @unittest.skipIf(os.name == "nt", "POSIX execute permissions")
    def test_path_requires_execute_permission_before_selecting_a_tool(self):
        denied = self.path_tool("denied", "studioworkflow-tc")
        denied.chmod(0o600)
        os.environ["PATH"] = str(denied.parent)
        self.assertIsNone(binaries.on_path(denied.name))
        usable = self.path_tool("usable", "studioworkflow-tc")
        os.environ["PATH"] += os.pathsep + str(usable.parent)
        self.assertEqual(mcp.observer_binary(), usable)

    def test_relative_overrides_stop_lookup_without_disclosing_the_value(self):
        search = mock.Mock()
        os.environ["HOME"] = str(self.base)
        foreign = "/opt/private/tool" if os.name == "nt" else "C:/private/tool.exe"
        values = ("private-tool", "Pasta privada/ação", r"C:private-tool.exe", r"\private\tool.exe",
                  "~/private-tool", "$HOME/private-tool", foreign)
        with mock.patch.object(binaries, "built") as built, \
                mock.patch.object(Path, "resolve", side_effect=AssertionError("unexpected resolution")), \
                mock.patch.object(Path, "expanduser", side_effect=AssertionError("unexpected expansion")):
            for name, variable in binaries.OVERRIDES.items():
                for value in values:
                    with self.subTest(name=name, value=value), mock.patch.dict(os.environ, {variable: value}):
                        with self.assertRaises(RuntimeError) as rejected:
                            binaries.cargo_binary(name, self.repository, search=search)
                        message = str(rejected.exception)
                        self.assertIn(variable, message)
                        self.assertIn("absolute path", message)
                        self.assertNotIn(value, message)
        self.installed.assert_not_called()
        built.assert_not_called()
        search.assert_not_called()

    def test_observer_ignores_implicit_current_directory_search(self):
        with mock.patch.dict(os.environ, {"PATH": "."}), \
                mock.patch.object(mcp.shutil, "which", return_value="planted") as which:
            with self.assertRaisesRegex(mcp.ToolError, "is not built"):
                mcp.observer_binary()
            which.assert_not_called()

    def test_the_optional_core_is_found_or_reported_missing_without_an_error(self):
        self.assertEqual(binaries.core_binary(self.repository), (None, "missing"))
        path = build(self.core, "sw_core")
        self.assertEqual(binaries.core_binary(self.repository), (path, "cargo"))
        packaged = self.base / "package" / binaries.file_name("sw_core")
        self.installed.return_value = packaged
        self.assertEqual(binaries.core_binary(self.repository), (packaged, "prebuilt"))
        self.installed.assert_called_with(binaries.file_name("sw_core"), fresh=True)
        self.installed.side_effect = RuntimeError("Cannot verify sw_core")
        with self.assertRaisesRegex(RuntimeError, "Cannot verify"):
            binaries.core_binary(self.repository)

    def test_the_newest_build_wins_whichever_folder_holds_it(self):
        old = build(self.local, "play_test", age=500)
        new = build(self.shared, "play_test", age=20)
        self.assertEqual(binaries.cargo_binary("play_test", self.repository), new)
        os.utime(old, None)
        self.assertEqual(binaries.cargo_binary("play_test", self.repository), old)
        self.assertEqual(binaries.built("rbx_query", self.repository), None)

    def test_cargo_builds_into_the_configured_folder_or_the_target_of_the_crate(self):
        self.assertEqual(binaries.target_folders(self.repository), [self.local, self.tools, self.core, self.shared])
        self.assertEqual(binaries.build_folder(self.repository), self.shared / "release")
        self.assertEqual(binaries.build_folder(self.repository, "tools"), self.shared / "release")
        with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": ""}):
            self.assertEqual(binaries.target_folders(self.repository), [self.local, self.tools, self.core])
            self.assertEqual(binaries.build_folder(self.repository), self.local / "release")
            self.assertEqual(binaries.build_folder(self.repository, "tools"), self.tools / "release")

    def test_a_binary_left_in_tc_target_from_before_the_split_runs_until_tools_is_built(self):
        with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": ""}):
            old = build(self.local, "rbx_query", age=500)
            self.assertEqual(binaries.cargo_binary("rbx_query", self.repository), old)
            new = build(self.tools, "rbx_query", age=20)
            self.assertEqual(binaries.cargo_binary("rbx_query", self.repository), new)

    def test_the_override_variable_comes_first(self):
        build(self.shared, "luau_check")
        with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_LUAU_CHECK": str(self.base / "mine.exe")}):
            self.assertEqual(binaries.cargo_binary("luau_check", self.repository), self.base / "mine.exe")

    def test_a_missing_binary_names_a_command_that_works_from_any_folder(self):
        with mock.patch.object(binaries.prebuilt, "host_target", return_value="windows-x64"), \
                self.assertRaises(RuntimeError) as missing:
            binaries.cargo_binary("rbx_query", self.repository, search=lambda name: None)
        message = str(missing.exception)
        self.assertIn("rbx_query is not built", message)
        self.assertIn("python -m studioworkflow.prebuilt", message)
        self.assertIn(f'cargo build --locked --release -j 1 --manifest-path "{self.repository / "tools" / "Cargo.toml"}" '
                      '--bin rbx_query', message)
        self.assertIn(f"builds into {self.shared / 'release'}", message)
        self.assertNotIn("private repository", message)
        found = binaries.cargo_binary("rbx_query", self.repository, search=lambda name: self.base / name)
        self.assertEqual(found, self.base / binaries.file_name("rbx_query"))

    def test_a_missing_engine_binary_says_its_build_needs_the_private_engine(self):
        for name in ("studioworkflow-tc", "play_test"):
            with self.assertRaises(RuntimeError) as missing:
                binaries.cargo_binary(name, self.repository, search=lambda name: None)
            message = str(missing.exception)
            self.assertIn(f"{name} is not built", message)
            self.assertIn(f'cargo build --locked --release -j 1 --manifest-path "{self.repository / "tc" / "Cargo.toml"}" '
                          f'--bin {name}', message)
            self.assertIn("private repository", message)
            self.assertIn("Roblox Studio with the plugin", message)

    def test_a_build_stamp_speaks_for_the_checkout_that_built(self):
        binary = build(self.shared, "studioworkflow-tc", age=300)
        self.assertEqual(binaries.checked(binary, self.repository), 0.0)
        binaries.stamp(self.repository)
        self.assertGreater(binaries.checked(binary, self.repository), binary.stat().st_mtime)
        # A stamp from another checkout sharing the folder says nothing about this one's sources.
        self.assertEqual(binaries.checked(binary, self.base / "other-checkout"), 0.0)


class ObserverFreshnessTest(Checkout):
    def test_release_observer_skips_cargo_but_respects_explicit_overrides(self):
        build(self.local, "studioworkflow-tc", age=500)
        self.source(age=100)
        release = self.base / binaries.file_name("studioworkflow-tc")
        self.installed.return_value = release
        self.assertIsNone(mcp.observer_build_age())
        self.assertEqual(mcp.observer_binary(), release)
        override = self.base / "custom" / release.name
        with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_TC": str(override)}):
            self.assertEqual(mcp.observer_binary(), override)

    def test_the_build_in_the_configured_folder_is_the_one_checked_and_run(self):
        build(self.local, "studioworkflow-tc", age=5000)  # leftover from before CARGO_TARGET_DIR was set
        self.source(age=1000)
        self.assertTrue(mcp.observer_binary_stale(), "only the leftover exists: older than the source")
        current = build(self.shared, "studioworkflow-tc", age=100)
        self.assertFalse(mcp.observer_binary_stale())
        self.assertEqual(mcp.observer_binary(), current)
        self.assertEqual(mcp.observer_build_age()[0], current.stat().st_mtime)

    def test_a_build_that_left_the_binary_untouched_still_makes_it_current(self):
        build(self.shared, "studioworkflow-tc", age=1000)
        self.source(age=100)  # as if another binary's source changed, so cargo leaves this one alone
        self.assertTrue(mcp.observer_binary_stale())
        binaries.stamp(self.repository)
        self.assertFalse(mcp.observer_binary_stale())
        (self.shared / "release" / binaries.STAMP).write_text(str(self.base / "other-checkout") + "\n", encoding="utf-8")
        self.assertTrue(mcp.observer_binary_stale(), "a build of another checkout does not count")

    def test_the_status_warning_gives_the_command_and_where_it_builds(self):
        build(self.shared, "studioworkflow-tc", age=1000)
        self.source(age=100)
        game = mock.Mock(root=self.base / "game")
        with mock.patch("studioworkflow.installation.plugin_state", return_value={"installed": False}):
            warnings = mcp.Game.version_warnings(game, None)
        self.assertEqual(len(warnings), 1)
        self.assertIn(f'cargo build --locked --release -j 1 --manifest-path "{self.repository / "tc" / "Cargo.toml"}"',
                      warnings[0])
        self.assertIn(str(self.shared / "release"), warnings[0])

    def test_no_binary_or_an_override_is_never_stale(self):
        self.source(age=100)
        self.assertFalse(mcp.observer_binary_stale())
        with self.assertRaisesRegex(mcp.ToolError, "studioworkflow-tc is not built"), \
                mock.patch.dict(os.environ, {"PATH": ""}):
            mcp.observer_binary()
        build(self.shared, "studioworkflow-tc", age=1000)
        with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_TC": str(self.base / "tc.exe")}):
            self.assertFalse(mcp.observer_binary_stale())
            self.assertEqual(mcp.observer_binary(), self.base / "tc.exe")


class Cargo:
    """Fake cargo process that runs until the test sets its return code."""

    def __init__(self, output=b""):
        self.returncode = None
        self.output = output
        self.commands = []

    def spawn(self, command, log):
        self.commands.append(command)
        log.write(self.output)
        return self

    def poll(self):
        return self.returncode


class BackgroundRebuildTest(Checkout):
    def setUp(self):
        super().setUp()
        self.cargo_path = str(self.base / "Compilação local" / binaries.file_name("cargo"))
        self.find_cargo = self.enterContext(mock.patch.object(mcp, "cargo_executable", return_value=self.cargo_path))
        self.log = self.base / "tc-build.log"

    def test_the_build_goes_on_between_calls_and_is_stamped_when_done(self):
        cargo = Cargo()
        build(self.shared, "studioworkflow-tc", age=1000)
        self.source(age=100)
        with mock.patch.object(mcp, "spawn", cargo.spawn):
            outcome, seconds = mcp.rebuild_observer(self.log, wait=0)
            self.assertEqual((outcome, seconds), ("running", 0))
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0.05)[0], "running")
            cargo.returncode = 0
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0), ("built", None))
        self.find_cargo.assert_called_once_with()
        self.assertEqual(cargo.commands, [[self.cargo_path, "build", "--locked", "--release", "--manifest-path",
                                           str(self.repository / "tc" / "Cargo.toml")]], "one cargo for the three calls")
        self.assertEqual(mcp.REBUILD, {})
        self.assertFalse(mcp.observer_binary_stale(), "cargo ran: the binary is current even if it was not rewritten")

    def test_a_failed_build_reports_the_compiler_errors(self):
        build(self.shared, "studioworkflow-tc", age=1000)
        self.source(age=100)
        cargo = Cargo(b"error[E0425]: cannot find value `private_symbol`\n"
                      b"  --> private-checkout/src/main.rs:3:5\n3 | let private_line = private_symbol;\n"
                      b"error: could not compile `studioworkflow-tc`\n")
        cargo.returncode = 101
        with mock.patch.object(mcp, "spawn", cargo.spawn):
            outcome, why = mcp.rebuild_observer(self.log, wait=0)
        self.assertEqual(outcome, "failed")
        self.assertEqual(why, BUILD_FAILURE)
        self.assertEqual(self.log.read_bytes(), cargo.output)
        self.assertEqual(mcp.REBUILD, {}, "the next connect starts a new build")
        self.assertTrue(mcp.observer_binary_stale(), "a failed build must not stamp the old observer")

        retry = Cargo(b"Finished\n")
        retry.returncode = 0
        with mock.patch.object(mcp, "spawn", retry.spawn):
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0), ("built", None))
        self.assertEqual(len(cargo.commands), 1)
        self.assertEqual(retry.commands, cargo.commands)
        self.assertEqual(self.log.read_bytes(), retry.output)
        self.assertEqual(mcp.REBUILD, {})
        self.assertFalse(mcp.observer_binary_stale())

    def test_without_cargo_nothing_is_started(self):
        self.find_cargo.return_value = None
        with mock.patch.object(mcp, "spawn") as spawn:
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0), ("failed", "cargo is not installed"))
        self.find_cargo.assert_called_once_with()
        spawn.assert_not_called()


class ConnectWhileRebuildingTest(Checkout):
    def setUp(self):
        super().setUp()
        self.root = self.base / "game"
        self.root.mkdir()
        self.game = mock.Mock(root=self.root, state=self.root, config={"places": {"lobby": {"place_id": 1}}})
        self.game.place = lambda place=None: "lobby"
        self.game.observer_status.return_value = {"state": "not-started"}
        self.enterContext(mock.patch.object(mcp, "observer_binary_stale", return_value=True))

    def test_connect_answers_at_once_while_cargo_builds(self):
        with mock.patch.object(mcp, "rebuild_observer", return_value=("running", 12)) as rebuild, \
                mock.patch.object(mcp, "spawn") as spawn:
            result = mcp.tool_connect(self.game, {})
        self.assertEqual((result["connected"], result["rebuilding"], result["build_seconds"]), (False, True, 12))
        self.assertIn("Call connect again", result["note"])
        self.assertEqual(rebuild.call_args.args, (self.root / "tc-build.log",))
        spawn.assert_not_called()
        self.game.ensure_bridge.assert_not_called()

    def test_rebuild_false_joins_with_the_binary_there_is(self):
        self.game.observer_status.side_effect = [{"state": "not-started"}, {"state": "live", "scripts": 3}]
        with mock.patch.object(mcp, "rebuild_observer") as rebuild, mock.patch.object(mcp, "spawn") as spawn, \
                mock.patch.object(mcp, "observer_binary", return_value=Path("tc.exe")), \
                mock.patch.object(mcp, "hold_lease", return_value=1):
            result = mcp.tool_connect(self.game, {"rebuild": False})
        rebuild.assert_not_called()
        self.assertTrue(result["connected"])
        self.assertNotIn("observer_rebuilt", result)
        self.assertEqual(spawn.call_args.args[0][:1], ["tc.exe"])

    def test_a_build_that_failed_still_connects_and_says_so(self):
        self.game.observer_status.side_effect = [{"state": "not-started"}, {"state": "live", "scripts": 3}]
        with mock.patch.object(mcp, "rebuild_observer", return_value=("failed", BUILD_FAILURE)), \
                mock.patch.object(mcp, "spawn"), mock.patch.object(mcp, "observer_binary", return_value=Path("tc.exe")), \
                mock.patch.object(mcp, "hold_lease", return_value=1):
            result = mcp.tool_connect(self.game, {})
        self.assertTrue(result["connected"])
        self.assertIn(f"could not be rebuilt ({BUILD_FAILURE})", result["observer_build_error"])
        self.assertIn("connected with the old binary", result["observer_build_error"])


if __name__ == "__main__":
    unittest.main()
