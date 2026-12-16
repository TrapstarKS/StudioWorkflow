"""Binary lookup across target folders, observer staleness and the background rebuild."""

import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from studioworkflow import binaries, mcp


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
        self.enterContext(mock.patch("studioworkflow.prebuilt.installed", return_value=None))
        self.repository = self.base / "checkout"
        (self.repository / "tc" / "src").mkdir(parents=True)
        self.local = self.repository / "tc" / "target"
        self.tools = self.repository / "tools" / "target"
        self.shared = self.base / "shared-target"
        cleared = {variable: "" for variable in binaries.OVERRIDES.values()}
        self.enterContext(mock.patch.dict(os.environ, {**cleared, "CARGO_TARGET_DIR": str(self.shared)}))

    def source(self, age):
        source = self.repository / "tc" / "src" / "main.rs"
        source.write_text("fn main() {}\n", encoding="utf-8")
        moment = time.time() - age
        os.utime(source, (moment, moment))
        return source


class BinaryLookupTest(Checkout):
    def test_the_newest_build_wins_whichever_folder_holds_it(self):
        old = build(self.local, "play_test", age=500)
        new = build(self.shared, "play_test", age=20)
        self.assertEqual(binaries.cargo_binary("play_test", self.repository), new)
        os.utime(old, None)
        self.assertEqual(binaries.cargo_binary("play_test", self.repository), old)
        self.assertEqual(binaries.built("rbx_query", self.repository), None)

    def test_cargo_builds_into_the_configured_folder_or_the_target_of_the_crate(self):
        self.assertEqual(binaries.target_folders(self.repository), [self.local, self.tools, self.shared])
        self.assertEqual(binaries.build_folder(self.repository), self.shared / "release")
        self.assertEqual(binaries.build_folder(self.repository, "tools"), self.shared / "release")
        with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": ""}):
            self.assertEqual(binaries.target_folders(self.repository), [self.local, self.tools])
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
        with self.assertRaises(RuntimeError) as missing:
            binaries.cargo_binary("rbx_query", self.repository, search=lambda name: None)
        message = str(missing.exception)
        self.assertIn("rbx_query is not built", message)
        self.assertIn(f'--manifest-path "{self.repository / "tools" / "Cargo.toml"}"', message)
        self.assertIn(f"builds into {self.shared / 'release'}", message)
        self.assertNotIn("private repository", message)
        self.assertIn("--bin rbx_query", binaries.build_hint(self.repository, "rbx_query"))
        found = binaries.cargo_binary("rbx_query", self.repository, search=lambda name: self.base / name)
        self.assertEqual(found, self.base / binaries.file_name("rbx_query"))

    def test_a_missing_engine_binary_says_its_build_needs_the_private_engine(self):
        for name in ("studioworkflow-tc", "play_test"):
            with self.assertRaises(RuntimeError) as missing:
                binaries.cargo_binary(name, self.repository, search=lambda name: None)
            message = str(missing.exception)
            self.assertIn(f"{name} is not built", message)
            self.assertIn(f'--manifest-path "{self.repository / "tc" / "Cargo.toml"}"', message)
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
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(mcp, "REPOSITORY", self.repository))

    def test_release_observer_skips_cargo_but_respects_explicit_overrides(self):
        build(self.local, "studioworkflow-tc", age=500)
        self.source(age=100)
        release = self.base / "studioworkflow-tc.exe"
        with mock.patch("studioworkflow.prebuilt.installed", return_value=release):
            self.assertIsNone(mcp.observer_build_age())
            self.assertEqual(mcp.observer_binary(), release)
            with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_TC": "custom.exe"}):
                self.assertEqual(mcp.observer_binary(), Path("custom.exe"))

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
        self.assertIn(f'--manifest-path "{self.repository / "tc" / "Cargo.toml"}"', warnings[0])
        self.assertIn(str(self.shared / "release"), warnings[0])

    def test_no_binary_or_an_override_is_never_stale(self):
        self.source(age=100)
        self.assertFalse(mcp.observer_binary_stale())
        with self.assertRaisesRegex(mcp.ToolError, "studioworkflow-tc is not built"), \
                mock.patch.object(mcp.shutil, "which", return_value=None):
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
        self.enterContext(mock.patch.object(mcp, "REPOSITORY", self.repository))
        self.enterContext(mock.patch.dict(mcp.REBUILD, clear=True))
        self.enterContext(mock.patch.object(mcp.shutil, "which", return_value="cargo"))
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
        self.assertEqual(cargo.commands, [["cargo", "build", "--release", "--manifest-path",
                                           str(self.repository / "tc" / "Cargo.toml")]], "one cargo for the three calls")
        self.assertEqual(mcp.REBUILD, {})
        self.assertFalse(mcp.observer_binary_stale(), "cargo ran: the binary is current even if it was not rewritten")

    def test_a_failed_build_reports_the_compiler_errors(self):
        cargo = Cargo(b"   Compiling studioworkflow-tc v0.1.0\nerror[E0425]: cannot find value `x`\n  --> src/main.rs:3:5\n"
                      b"error: could not compile `studioworkflow-tc`\n")
        cargo.returncode = 101
        with mock.patch.object(mcp, "spawn", cargo.spawn):
            outcome, why = mcp.rebuild_observer(self.log, wait=0)
        self.assertEqual(outcome, "failed")
        self.assertEqual(why, "error[E0425]: cannot find value `x` | error: could not compile `studioworkflow-tc`")
        self.assertEqual(mcp.REBUILD, {}, "the next connect starts a new build")

    def test_without_cargo_nothing_is_started(self):
        with mock.patch.object(mcp.shutil, "which", return_value=None), mock.patch.object(mcp, "spawn") as spawn:
            self.assertEqual(mcp.rebuild_observer(self.log, wait=0), ("failed", "cargo is not installed"))
        spawn.assert_not_called()


class ConnectWhileRebuildingTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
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
        with mock.patch.object(mcp, "rebuild_observer", return_value=("failed", "error: no")), \
                mock.patch.object(mcp, "spawn"), mock.patch.object(mcp, "observer_binary", return_value=Path("tc.exe")), \
                mock.patch.object(mcp, "hold_lease", return_value=1):
            result = mcp.tool_connect(self.game, {})
        self.assertTrue(result["connected"])
        self.assertIn("could not be rebuilt (error: no)", result["observer_build_error"])


if __name__ == "__main__":
    unittest.main()
