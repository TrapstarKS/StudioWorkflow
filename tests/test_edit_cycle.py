"""Tests of the checkout-only development command. No real child processes."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib
import unittest
from unittest import mock

import turn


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
        # check_native.py refuses skips in these, on GitHub and in local_ci.py.
        self.assertEqual({suite for name in ("luau_check", "rbx_query", "sw_core") for suite in edit.SUITES[name]}, needed)


class EditCycleTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "local edição"
        self.enterContext(mock.patch.object(edit, "ROOT", self.root))
        self.enterContext(mock.patch.dict(os.environ, {
            "STUDIOWORKFLOW_TC": "old", "STUDIOWORKFLOW_PLAY_TEST": "old",
            "CARGO_TARGET_DIR": "shared target", "CARGO_BUILD_JOBS": "8", "SW_TEST_GPU": "1", turn.MARK: "1",
        }, clear=True))
        self.enterContext(mock.patch.object(turn, "waited", 0.0))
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
        return {"reason": "compiler-artifact", "target": {"kind": ["bin"], "name": name}, "profile": {"test": False},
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
        self.popen.assert_called_once()  # another Cargo command could compile everything again
        cargo, python = self.popen.call_args, self.run_child.call_args
        for call in (cargo, python):
            env = call.kwargs["env"]
            self.assertEqual(env["CARGO_BUILD_JOBS"], "6")
            for key in ("RAYON_NUM_THREADS", "RUST_TEST_THREADS"):
                self.assertEqual(env[key], "1")
            self.assertEqual(env["SW_TEST_GPU"], "0")
        args = cargo.args[0]
        self.assertEqual(args[1:7], ["build", "--profile", "edit", "--locked", "-j", "6"])
        self.assertEqual(args[args.index("--target-dir") + 1], str(self.root / "shared target"))
        self.assertNotIn("--release", args)
        self.assertNotIn("STUDIOWORKFLOW_TC", cargo.kwargs["env"])
        self.assertNotIn("STUDIOWORKFLOW_TC", self.rust.call_args.args[2])
        self.assertEqual(self.rust.call_args.args[1], self.root / "tc")
        self.assertEqual(python.kwargs["env"]["STUDIOWORKFLOW_PLAY_TEST"], play["executable"])
        self.assertEqual(python.kwargs["env"]["STUDIOWORKFLOW_TC"], observer["executable"])
        self.assertEqual(os.environ["STUDIOWORKFLOW_TC"], "old")
        self.assertIn("play_test fresh", self.output.getvalue())
        self.assertIn("studioworkflow-tc compiled", self.output.getvalue())

    def test_the_build_and_its_rust_tests_take_a_turn_and_the_python_suites_do_not(self):
        events = []

        @contextmanager
        def hold():
            events.append("take")
            yield
            events.append("free")
            turn.waited = 700.0

        def note(event):
            return lambda *arguments, **options: events.append(event) or mock.DEFAULT

        self.process.stdout = [json.dumps(self.artifact("rbx_query"))]
        self.popen.side_effect, self.rust.side_effect = note("cargo"), note("rust tests")
        self.run_child.side_effect = note("python")
        with mock.patch.object(turn, "hold", hold), mock.patch.object(edit, "monotonic", side_effect=[0, *[9] * 6, 710]):
            self.assertEqual(edit.main(["query", "--rust-tests"]), 0)
        self.assertEqual(events, ["take", "cargo", "rust tests", "free", "python"])
        self.assertIn("total 10.00s, within 600s", self.output.getvalue(), "the wait is not part of the budget")

    def test_now_does_not_wait_for_the_turn_of_another_command(self):
        self.root.mkdir()
        os.environ.pop(turn.MARK)
        with (self.root / "heavy.lock").open("a+b") as other, mock.patch.object(turn, "LIMIT", 0), \
                mock.patch.object(turn, "folder", lambda: self.root):
            self.assertTrue(turn.locked(other))
            for arguments, code in ((["query"], 1), (["query", "--now"], 0)):
                self.process.stdout = [json.dumps(self.artifact("rbx_query"))]
                self.assertEqual(edit.main(arguments), code)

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

    def test_rust_tests_are_those_of_the_library_and_of_the_binaries_asked_for(self):
        def harness(name, kind):
            return {"reason": "compiler-artifact", "target": {"kind": [kind], "name": name}, "profile": {"test": True},
                    "executable": f"{name}-{kind}"}

        built = [harness("studioworkflow_tc", "lib"), harness("studioworkflow-tc", "bin")]
        for scope, tested in (("tc", built), ("play", built[:1])):
            self.popen.reset_mock()
            self.process.stdout = [json.dumps(item) for item in
                                   (*built, *(self.artifact(name) for name in edit.SCOPES[scope]))]
            with self.subTest(scope=scope):
                self.assertEqual(edit.main([scope, "--rust-tests"]), 0)
                self.popen.assert_called_once()
                command = self.popen.call_args.args[0]
                self.assertEqual((command.count("--bin"), command.count("--tests")), (len(edit.SCOPES[scope]), 1))
                self.assertEqual(self.rust.call_args.args[0],
                                 [(item["target"]["name"], item["executable"]) for item in tested])
        self.process.stdout = [json.dumps(self.artifact("play_test"))]
        self.assertEqual(edit.main(["play"]), 0)
        self.assertNotIn("--tests", self.popen.call_args.args[0])

    def test_a_colour_or_network_variable_does_not_reach_the_compiler_cache(self):
        self.process.stdout = [json.dumps(self.artifact("sw_core"))]
        self.assertEqual(edit.main(["core"]), 0)
        plain = self.popen.call_args
        self.assertNotIn("--config", plain.args[0])
        self.process.stdout = [json.dumps(self.artifact("sw_core"))]
        with mock.patch.dict(os.environ, {"CARGO_TERM_COLOR": "never", "CARGO_NET_GIT_FETCH_WITH_CLI": "true",
                                          "CARGO_NET_OFFLINE": "", "CARGO_HTTP_TIMEOUT": "9"}):
            self.assertEqual(edit.main(["core"]), 0)
        call = self.popen.call_args
        self.assertEqual(call.args[0], [*plain.args[0][:2], "--config", "net.git-fetch-with-cli=true", *plain.args[0][2:]])
        self.assertEqual(call.kwargs["env"], {**plain.kwargs["env"], "CARGO_HTTP_TIMEOUT": "9"})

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
        self.run_child.assert_not_called()

    def test_budget_and_failure_are_independent(self):
        self.run_child.side_effect = edit.subprocess.CalledProcessError(1, "unittest")
        with mock.patch.object(edit, "monotonic", side_effect=[0, 1, 601, 602]):
            self.assertEqual(edit.main(["python"]), 1)
        self.assertIn("elapsed 600.00s", self.output.getvalue())
        self.assertIn("incomplete, total 602.00s, exceeded 600s", self.output.getvalue())


class HarnessTest(unittest.TestCase):
    def test_an_executable_without_a_harness_has_no_test(self):
        for crate in ("tc", "tools", "core"):
            folder = Path(__file__).resolve().parents[1] / crate
            for item in tomllib.loads((folder / "Cargo.toml").read_text(encoding="utf-8")).get("bin", []):
                if item.get("test") is False:
                    code = (folder / item.get("path", f"src/bin/{item['name']}.rs")).read_text(encoding="utf-8")
                    self.assertNotRegex(code, r"#\[(\w+::)?test\]|cfg\(test\)|(?m:^\s*(pub )?mod )", item["name"])


class RustTestsTest(unittest.TestCase):
    """The harness of a crate, with answers in the words of Rust's own test runner."""

    def setUp(self):
        self.names = {"lib": [f"a::t{number}" for number in range(40)] + ["b::slow"], "tool": ["a::one"]}
        self.failing, self.crashing, self.lost = set(), set(), set()
        self.calls = []
        self.enterContext(mock.patch.object(edit.subprocess, "run", self.listed))
        self.enterContext(mock.patch.object(edit.subprocess, "Popen", self.child))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def listed(self, command, **options):
        names = self.names[command[0]]
        if "--ignored" in command:
            names = [name for name in names if name == "b::slow"]
        return mock.Mock(stdout="".join(f"{name}: test\n" for name in names))

    def child(self, command, *, env, **options):
        executable, exact, threads, *tests = command
        self.assertEqual((exact, threads), ("--exact", "--test-threads=1"))
        self.assertTrue(Path(env["TEMP"]).is_dir())
        self.calls.append((executable, env["TEMP"], tests))
        lines, failed = [f"running {len(tests)} tests"], []
        for name in tests:
            if name in self.crashing:
                return mock.Mock(stdout=[line.encode() + b"\n" for line in lines], wait=lambda: 7)
            failed += [name] if name in self.failing else []
            lines.append(f"test {name} ... {'FAILED' if name in self.failing else 'ok'}")
        if failed:
            lines += ["", "failures:", "", "---- stdout ----", "panicked here", "", "failures:",
                      *(f"    {name}" for name in failed)]
        passed = len(tests) - len(failed) - len(self.lost & set(tests))
        lines += ["", f"test result: {'FAILED' if failed else 'ok'}. {passed} passed; {len(failed)} failed; 0 ignored; "
                      "0 measured; 9 filtered out"]
        return mock.Mock(stdout=[line.encode() + b"\n" for line in lines], wait=lambda: 101 if failed else 0)

    def run_all(self):
        return edit.run_rust_tests([("lib", "lib"), ("tool", "tool")], Path("crate"), {}, jobs=2)

    def test_every_test_runs_once_in_a_few_processes_and_ignored_ones_stay_out(self):
        self.assertEqual(self.run_all(), (41, 1))
        ran = [(executable, name) for executable, _, tests in self.calls for name in tests]
        self.assertCountEqual(ran, [("lib", f"a::t{number}") for number in range(40)] + [("tool", "a::one")])
        self.assertLessEqual(len(self.calls), 17)
        self.assertEqual(len({scratch for _, scratch, _ in self.calls}), len(self.calls))
        self.assertIn("41 passed; 0 failed; 1 ignored", self.output.getvalue())

    def test_only_the_tests_that_failed_are_named(self):
        self.failing = {"a::t3", "a::t4"}
        with self.assertRaisesRegex(RuntimeError, "Failed Rust tests: lib::a::t3, lib::a::t4$"):
            self.run_all()
        self.assertIn("panicked here", self.output.getvalue())
        self.assertIn("39 passed; 2 failed", self.output.getvalue())

    def test_a_crash_is_traced_to_its_test_and_the_rest_of_the_batch_still_runs(self):
        self.crashing = {"a::t5"}
        with self.assertRaisesRegex(RuntimeError, "Failed Rust tests: lib::a::t5$"):
            self.run_all()
        self.assertIn("Ended with code 7", self.output.getvalue())
        alone = {tests[0] for _, _, tests in self.calls if len(tests) == 1}
        batch, = (tests for _, _, tests in self.calls if "a::t5" in tests and len(tests) > 1)
        self.assertLessEqual(set(batch), alone)

    def test_a_test_missing_from_the_count_is_not_a_pass(self):
        self.lost = {"a::t6"}
        with self.assertRaisesRegex(RuntimeError, "Failed Rust tests: lib::a::t6$"):
            self.run_all()

    def test_a_harness_without_tests_is_not_a_pass(self):
        self.names = {"lib": ["b::slow"], "tool": []}
        with self.assertRaisesRegex(RuntimeError, "no Rust test"):
            self.run_all()
