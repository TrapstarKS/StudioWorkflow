"""Tests of the checkout-only development command. No real child processes."""

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).with_name("edit_cycle.py")
if not SCRIPT.exists() and (SCRIPT.parents[1] / "PKG-INFO").is_file():
    raise unittest.SkipTest("edit_cycle.py is a Git checkout tool")
SPEC = importlib.util.spec_from_file_location("edit_cycle", SCRIPT)
edit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(edit)


class SuiteListTest(unittest.TestCase):
    def test_a_suite_that_skips_without_a_public_binary_runs_where_it_is_built(self):
        # unittest exits with 0 after a skip, so a suite missing from these lists would never run and never say so.
        skips = re.compile(r"[sS]kip(?:Unless|Test)\(.*(?:uild sw_core|uild tools/|(?:rbx_query|luau_check) is not built)")
        tests = SCRIPT.parent
        needed = {path.stem for path in tests.glob("test_*.py") if skips.search(path.read_text(encoding="utf-8"))}
        self.assertIn("test_core_supervisor", needed)
        workflow = (tests.parent / ".github/workflows/test.yml").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'"(test_\w+)\.py"', workflow)), needed)
        self.assertEqual({suite for name in ("luau_check", "rbx_query", "sw_core") for suite in edit.SUITES[name]}, needed)


class EditCycleTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "local edição"
        self.enterContext(mock.patch.object(edit, "ROOT", self.root))
        self.enterContext(mock.patch.dict(os.environ, {
            "STUDIOWORKFLOW_TC": "old", "STUDIOWORKFLOW_PLAY_TEST": "old",
            "CARGO_TARGET_DIR": "shared target", "CARGO_BUILD_JOBS": "8", "SW_TEST_GPU": "1",
        }, clear=True))
        self.cargo = self.enterContext(mock.patch.object(edit.binaries, "on_path", return_value=self.root / "cargo"))
        self.popen = self.enterContext(mock.patch.object(edit.subprocess, "Popen"))
        self.process = self.popen.return_value.__enter__.return_value
        self.process.wait.return_value = 0
        self.run_child = self.enterContext(mock.patch.object(edit.subprocess, "run"))
        self.run_child.return_value.stdout = b""
        self.rust = self.enterContext(mock.patch.object(edit, "run_rust_tests"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def python(self, *suites):
        return [str(self.root / "tests" / "run.py"), *suites]

    def artifact(self, name, fresh=True):
        crate = edit.binaries.CRATES[name]
        path = self.root / "shared target" / "edit" / edit.binaries.file_name(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o700)
        return {"reason": "compiler-artifact", "target": {"kind": ["bin"], "name": name},
                "manifest_path": str(self.root / crate / "Cargo.toml"), "executable": str(path), "fresh": fresh}

    def test_python_only_never_asks_for_cargo_or_inherits_overrides(self):
        self.assertEqual(edit.main(["python"]), 0)
        self.cargo.assert_not_called()
        self.popen.assert_not_called()
        command = self.run_child.call_args
        self.assertEqual(command.args[0][1:], self.python("test_protocol_integration"))
        self.assertTrue(set(edit.binaries.OVERRIDES.values()).isdisjoint(command.kwargs["env"]))
        self.assertIn("Partial", self.output.getvalue())

    def test_tc_uses_both_cargo_outputs_only_in_python(self):
        play = self.artifact("play_test")
        observer = self.artifact("studioworkflow-tc", False)
        self.process.stdout = [json.dumps(play), json.dumps(observer)]
        self.assertEqual(edit.main(["tc", "--rust-tests"]), 0)
        rust, python = self.run_child.call_args_list
        for call in (self.popen.call_args, rust, python):
            env = call.kwargs["env"]
            self.assertEqual(env["CARGO_BUILD_JOBS"], "6")
            for key in ("RAYON_NUM_THREADS", "RUST_TEST_THREADS"):
                self.assertEqual(env[key], "1")
            self.assertEqual(env["SW_TEST_GPU"], "0")
        for call in (self.popen.call_args, rust):
            args = [part for part in call.args[0] if part != "--no-run"]
            self.assertEqual(args[2:7], ["--profile", "edit", "--locked", "-j", "6"])
            self.assertEqual(args[args.index("--target-dir") + 1], str(self.root / "shared target"))
            self.assertNotIn("--release", args)
            self.assertNotIn("STUDIOWORKFLOW_TC", call.kwargs["env"])
        self.assertEqual(rust.args[0][1:3], ["test", "--no-run"])
        self.assertNotIn("STUDIOWORKFLOW_TC", self.rust.call_args.args[2])
        self.assertEqual(self.rust.call_args.args[1], self.root / "tc")
        self.assertEqual(python.kwargs["env"]["STUDIOWORKFLOW_PLAY_TEST"], play["executable"])
        self.assertEqual(python.kwargs["env"]["STUDIOWORKFLOW_TC"], observer["executable"])
        self.assertEqual(os.environ["STUDIOWORKFLOW_TC"], "old")
        self.assertIn("play_test fresh", self.output.getvalue())
        self.assertIn("studioworkflow-tc compiled", self.output.getvalue())

    def test_core_runs_its_protocol_suite_on_the_binary_just_built(self):
        core = self.artifact("sw_core", False)
        self.process.stdout = [json.dumps(core)]
        with mock.patch.dict(os.environ, {"SW_CORE_TEST_BINARY": "old", "STUDIOWORKFLOW_CORE": "old"}):
            self.assertEqual(edit.main(["core"]), 0)
        cargo, python = self.popen.call_args, self.run_child.call_args
        self.assertIn(str(self.root / "core" / "Cargo.toml"), cargo.args[0])
        for key in ("SW_CORE_TEST_BINARY", "STUDIOWORKFLOW_CORE"):
            self.assertNotIn(key, cargo.kwargs["env"])
            self.assertEqual(python.kwargs["env"][key], core["executable"])
        self.assertEqual(python.args[0][1:], self.python("test_protocol_integration", "test_core_protocol",
                                                         "test_core_supervisor"))

    def test_rust_tests_include_the_library_of_a_crate_that_has_one(self):
        source = self.root / "tc" / "src"
        source.mkdir(parents=True)
        for expected in (False, True):
            if expected:
                (source / "lib.rs").touch()
            self.run_child.reset_mock()
            self.process.stdout = [json.dumps(self.artifact(name)) for name in edit.SCOPES["tc"]]
            with self.subTest(library=expected):
                self.assertEqual(edit.main(["tc", "--rust-tests"]), 0)
                rust = self.run_child.call_args_list[0].args[0]
                self.assertEqual("--lib" in rust, expected)
                self.assertEqual(rust.count("--bin"), 2)
                self.assertNotIn("--lib", self.popen.call_args.args[0])

    def test_a_local_engine_applies_to_tc_only_and_never_touches_the_committed_lock(self):
        config = self.root.parent / "engine.toml"

        def names_lock(path):
            config.write_text(f'[resolver]\nlockfile-path = "{path.as_posix()}"\n', encoding="utf-8")

        names_lock(self.root.parent / "engine" / "Cargo.lock")
        reports = [self.artifact(name) for name in edit.SCOPES["all"]]
        crates = {name: edit.binaries.CRATES[name] for name in edit.SCOPES["all"]}

        def cargo(command, **options):
            crate = Path(command[command.index("--manifest-path") + 1]).parent.name
            self.process.stdout = [json.dumps(r) for r in reports if crates[r["target"]["name"]] == crate]
            return mock.DEFAULT

        self.popen.side_effect = cargo
        self.assertEqual(edit.main(["all", "--engine-config", str(config)]), 0)
        for call in self.popen.call_args_list:
            command = call.args[0]
            local = str(self.root / "tc" / "Cargo.toml") in command
            self.assertEqual("--config" in command, local)
            self.assertEqual("--locked" in command, not local)
            if local:
                self.assertEqual(command[command.index("--config") + 1], str(config))
        self.assertEqual(self.popen.call_count, 3)

        self.popen.reset_mock()
        self.root.mkdir(exist_ok=True)
        inside = self.root / "engine.toml"
        inside.write_bytes(config.read_bytes())
        for path in (inside, self.root / "missing.toml"):
            with self.subTest(path=path.name), self.assertRaises(SystemExit):
                edit.main(["tc", "--engine-config", str(path)])
        for lock in (Path("engine/Cargo.lock"), self.root / "tc" / "Cargo.lock"):
            names_lock(lock)
            with self.subTest(lock=lock.name), self.assertRaises(SystemExit):
                edit.main(["tc", "--engine-config", str(config)])
        config.write_text("[resolver]\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            edit.main(["tc", "--engine-config", str(config)])
        self.popen.assert_not_called()

    def test_a_committed_lock_that_cargo_changes_is_restored_and_stops_the_cycle(self):
        config = self.root.parent / "engine.toml"
        lock = self.root.parent / "engine" / "Cargo.lock"
        config.write_text(f'[resolver]\nlockfile-path = "{lock.as_posix()}"\n', encoding="utf-8")
        committed = self.root / "tc" / "Cargo.lock"
        committed.parent.mkdir(parents=True, exist_ok=True)
        committed.write_bytes(b"committed\r\n")
        reports = [json.dumps(self.artifact(name)) for name in edit.SCOPES["tc"]]
        for failed in (0, 101):
            def cargo(command, **options):
                self.process.stdout = reports
                committed.write_bytes(b"local paths\n")
                return mock.DEFAULT

            self.popen.side_effect = cargo
            self.process.wait.return_value = failed
            with self.subTest(cargo=failed):
                self.assertEqual(edit.main(["tc", "--engine-config", str(config)]), 1)
                self.assertEqual(committed.read_bytes(), b"committed\r\n")
                self.run_child.assert_not_called()

    def test_query_rechecks_cargo_even_with_a_warm_cache(self):
        query = self.artifact("rbx_query")
        self.process.stdout = [json.dumps(query)]
        for _ in range(2):
            self.assertEqual(edit.main(["query"]), 0)
            (Path(query["executable"]).parent / "deps").mkdir(exist_ok=True)
        self.assertEqual(self.popen.call_count, 2)
        args = self.popen.call_args.args[0]
        self.assertEqual(args.count("--bin"), 1)
        self.assertEqual(args[args.index("--bin") + 1], "rbx_query")
        self.assertIn("cold edit cache", self.output.getvalue())
        self.assertIn("existing edit cache", self.output.getvalue())

    def test_unverified_or_failed_build_never_launches_python(self):
        play = self.artifact("play_test")
        for reports in ([], [play, play], [dict(play, fresh=1)], [dict(play, manifest_path="other")],
                        [dict(play, executable=play["executable"].replace("edit", "release"))]):
            with self.subTest(reports=reports):
                self.process.stdout = list(map(json.dumps, reports))
                self.assertEqual(edit.main(["play"]), 1)
        self.process.stdout = [json.dumps(play)]
        self.process.wait.return_value = 1
        self.assertEqual(edit.main(["play"]), 1)
        self.run_child.assert_not_called()

    def test_failed_rust_tests_stop_the_cycle_before_python(self):
        self.process.stdout = [json.dumps(self.artifact("rbx_query"))]
        self.rust.side_effect = RuntimeError("Failed Rust tests: query::one")
        self.assertEqual(edit.main(["query", "--rust-tests"]), 1)
        self.run_child.assert_called_once()

    def test_budget_and_failure_are_independent(self):
        self.run_child.side_effect = edit.subprocess.CalledProcessError(1, "unittest")
        with mock.patch.object(edit, "monotonic", side_effect=[0, 1, 601, 602]):
            self.assertEqual(edit.main(["python"]), 1)
        self.assertIn("elapsed 600.00s", self.output.getvalue())
        self.assertIn("incomplete, total 602.00s, exceeded 600s", self.output.getvalue())


class RustTestsTest(unittest.TestCase):
    """The harness of a crate, with answers in the words of Rust's own test runner."""

    def setUp(self):
        self.names = {"lib": ["a::one", "b::two", "b::slow"], "tool": ["a::one"]}
        self.answers = {}
        self.calls = []
        self.enterContext(mock.patch.object(edit.subprocess, "run", self.child))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def child(self, command, *, env, **options):
        executable, first, *rest = command
        if first == "--list":
            names = ["b::slow"] if "--ignored" in rest and executable == "lib" else \
                [] if "--ignored" in rest else self.names[executable]
            return mock.Mock(stdout="".join(f"{name}: test\n" for name in names))
        self.assertTrue(Path(env["TEMP"]).is_dir())
        self.calls.append((executable, first, env["TEMP"], tuple(rest)))
        answer = self.answers.get((executable, first), (0, b"test result: ok. 1 passed; 0 failed; 0 ignored"))
        if isinstance(answer, Exception):
            raise answer
        return mock.Mock(returncode=answer[0], stdout=answer[1])

    def tests(self):
        return edit.run_rust_tests([("lib", "lib"), ("tool", "tool")], Path("crate"), {})

    def test_every_test_runs_alone_and_ignored_ones_stay_out(self):
        self.assertEqual(self.tests(), (3, 1))
        self.assertEqual({call[:2] for call in self.calls}, {("lib", "a::one"), ("lib", "b::two"), ("tool", "a::one")})
        self.assertEqual(len({call[2] for call in self.calls}), 3)
        self.assertEqual({call[3] for call in self.calls}, {("--exact", "--test-threads=1")})
        self.assertIn("3 passed; 0 failed; 1 ignored", self.output.getvalue())

    def test_a_failure_a_limit_and_a_test_that_did_not_run_are_all_failures(self):
        self.answers = {("lib", "a::one"): (101, b"panicked at one"),
                        ("lib", "b::two"): edit.subprocess.TimeoutExpired("lib", 1, output=b"half"),
                        ("tool", "a::one"): (0, b"test result: ok. 0 passed; 0 failed; 1 filtered out")}
        with self.assertRaisesRegex(RuntimeError, "lib::a::one, lib::b::two, tool::a::one"):
            self.tests()
        self.assertIn("panicked at one", self.output.getvalue())
        self.assertIn("half\nStopped after", self.output.getvalue())

    def test_a_harness_without_tests_is_not_a_pass(self):
        self.names = {"lib": [], "tool": []}
        self.names["lib"] = ["b::slow"]
        with self.assertRaisesRegex(RuntimeError, "no Rust test"):
            self.tests()
