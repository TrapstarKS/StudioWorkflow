"""The local release commands. No compiler, package build or upload."""

import contextlib
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import types
import unittest
from unittest import mock

import edit_cycle
import local_ci
import package
import turn
from studioworkflow import prebuilt

COMMIT = "a" * 40


class LocalCiTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {turn.MARK: "1"}))  # the turn of this computer is not for these

    def git(self, *arguments):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
                              cwd=self.root / "repo", check=True, capture_output=True, text=True).stdout.strip()

    def test_the_copy_has_the_commit_and_nothing_of_the_working_tree(self):
        repo, copy = self.root / "repo", self.root / "copy"
        repo.mkdir()
        self.git("init", "-q")
        (repo / "kept.txt").write_bytes(b"one\n")
        self.git("add", ".")
        self.git("commit", "-qm", "one")
        first = self.git("rev-parse", "HEAD")
        (repo / "new.txt").write_text("two")
        self.git("add", ".")
        self.git("commit", "-qm", "two")
        second = self.git("rev-parse", "HEAD")
        (repo / "kept.txt").write_text("edited")
        with mock.patch.object(local_ci, "ROOT", repo):
            local_ci.clean_copy(second, copy)
            self.assertEqual((copy / "kept.txt").read_bytes(), b"one\n", "the release ships the commit's line endings")
            dated = (copy / "kept.txt").stat().st_mtime_ns
            (copy / "left over.txt").write_text("from the last run")
            local_ci.clean_copy(first, copy)
        self.assertEqual({path.name for path in copy.iterdir()}, {".git", "kept.txt"})
        self.assertEqual((copy / "kept.txt").stat().st_mtime_ns, dated, "Cargo would build it again")

    def test_a_failed_step_shows_its_log_and_is_kept(self):
        report = local_ci.Report(self.root, COMMIT, "tree", "1.0.0", False)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaisesRegex(local_ci.Failed, "code 3"):
            with report.step("one thing") as run:
                run([os.sys.executable, "-c", "print('the reason'); raise SystemExit(3)"])
        report.save()
        self.assertIn("the reason", output.getvalue())
        saved = json.loads((self.root / f"{COMMIT}.json").read_text(encoding="utf-8"))
        self.assertEqual([(step["name"], step["passed"]) for step in saved["steps"]], [("one thing", False)])
        self.assertFalse(saved["passed"])

    def report(self, commit=COMMIT, *, engine=True, fresh=False):
        with redirect_stdout(io.StringIO()):
            return local_ci.Report(self.root, commit, "tree", "1.0.0", engine, fresh)

    def quiet(self, call, *arguments):
        with redirect_stdout(io.StringIO()):
            return call(*arguments)

    def test_another_run_continues_the_commit_and_drops_only_what_failed(self):
        first = self.report()
        for name, code in (("one", 0), ("two", 3)):
            with redirect_stdout(io.StringIO()), contextlib.suppress(local_ci.Failed), first.step(name) as run:
                run([os.sys.executable, "-c", f"raise SystemExit({code})"])
        # Nothing called save(): the run was stopped here.
        second = self.report()
        self.assertEqual([step["name"] for step in second.data["steps"]], ["one"])
        self.assertFalse(second.data["passed"])
        with redirect_stdout(io.StringIO()), second.step("one"):
            pass
        self.assertEqual([step["name"] for step in second.data["steps"]], ["one"])
        self.assertEqual(self.report(fresh=True).data["steps"], [])

    def test_a_crate_counts_again_only_with_the_same_sources_and_bytes(self):
        folder = self.root / "release"
        folder.mkdir()
        tool = folder / "tool.exe"
        tool.write_bytes(b"tested")
        found = {"key": "sources", "commit": COMMIT, "files": {"tool.exe": local_ci.digest(tool)}, "passed": 3}
        self.report().keep("tools", found)
        for commit in (COMMIT, "b" * 40):  # the same commit, and one that changed something else
            report = self.report(commit)
            self.assertEqual(report.data["rust"], {}, "nothing counts before it was compared")
            self.assertTrue(self.quiet(report.crate, "tools", "sources", folder))
            self.assertEqual(report.data["files"], found["files"])
        self.assertFalse(self.quiet(self.report("c" * 40).crate, "tools", "other sources", folder))
        self.assertFalse(self.quiet(self.report("c" * 40).crate, "core", "sources", folder))
        self.assertFalse(self.quiet(self.report("c" * 40, fresh=True).crate, "tools", "sources", folder))
        tool.write_bytes(b"built again")
        self.assertFalse(self.quiet(self.report("c" * 40).crate, "tools", "sources", folder))
        tool.unlink()
        self.assertFalse(self.quiet(self.report("c" * 40).crate, "tools", "sources", folder))

    def test_a_suite_counts_only_for_the_files_it_ran_with(self):
        first = self.report()
        first.data["python"] = {"3.11": {"files": {"a.whl": "1"}}, "3.14": {"files": {"a.whl": "2"}}}
        first.save()
        second = self.report()
        second.data["files"] = {"a.whl": "2"}
        second.suites()
        self.assertEqual(list(second.data["python"]), ["3.14"])
        self.assertEqual(self.report("b" * 40).data["python"], {}, "another commit")

    def test_the_sources_of_a_crate_include_what_its_tests_read(self):
        asked = []

        def git(*arguments, **options):
            asked.extend(arguments[1:])
            return "ids"

        with mock.patch.object(local_ci, "git", git), \
                mock.patch.object(local_ci.subprocess, "run", return_value=mock.Mock(stdout=b"rustc")):
            keys = {crate: local_ci.sources(COMMIT, crate) for crate in ("tools", "core", "tc")}
        self.assertEqual(asked, [f"{COMMIT}:{path}" for path in ("tools", "core", "studioworkflow", "tc", "tests/fixtures")])
        self.assertTrue(all(keys.values()))
        for crate, folders in local_ci.INPUTS.items():
            text = "".join(path.read_text(encoding="utf-8") for path in (local_ci.ROOT / crate / "src").rglob("*.rs"))
            for outside in re.findall(r'include_(?:str|bytes)!\("(?:\.\./)+([^"]+)"\)', text):
                self.assertTrue(outside.startswith(folders), f"{crate} reads {outside}")

    def test_a_download_with_other_bytes_is_refused(self):
        answer = mock.MagicMock()
        answer.__enter__.return_value.read.return_value = b"other"
        with mock.patch.object(local_ci.urllib.request, "urlopen", return_value=answer):
            with self.assertRaisesRegex(local_ci.Failed, "Unexpected bytes"):
                local_ci.fetch("lune", self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_one_cargo_command_builds_all_that_a_profile_needs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report = local_ci.Report(root, COMMIT, "tree", "9.8.7", True)
        self.enterContext(mock.patch.object(local_ci, "sources", return_value="key" * 20))
        self.enterContext(mock.patch.object(edit_cycle, "run_rust_tests", return_value=(3, 1)))
        self.enterContext(redirect_stdout(io.StringIO()))
        for crate, names, profiles in (("tools", ("luau_check", "rbx_query"), ["--release"]),
                                       ("tc", ("play_test",), ["--release", "--profile"])):
            target = root / crate
            (target / "release").mkdir(parents=True)
            for name in names:
                (target / "release" / local_ci.binaries.file_name(name)).write_bytes(b"built")
            with self.subTest(crate=crate), mock.patch.object(edit_cycle, "cargo_build", return_value=[]) as cargo:
                local_ci.rust(report, crate, root, target, {"RUSTC_WRAPPER": "sccache"}, names, 4)
                asked = [call.args[1] for call in cargo.call_args_list]
                self.assertEqual([options[0] for options in asked], profiles)
                # What ships never takes an object from a cache that other checkouts fill.
                self.assertEqual([call.args[2].get("RUSTC_WRAPPER") for call in cargo.call_args_list],
                                 ["", "sccache"][:len(profiles)])
                self.assertEqual([options.count("--bin") for options in asked], [len(names), 0][:len(profiles)])
                self.assertEqual(["--tests" in options for options in asked], [*[False] * (len(profiles) - 1), True])
                self.assertEqual(report.data["rust"][crate]["passed"], 3)

    def test_a_crate_built_again_after_a_failed_test_counts_with_its_new_bytes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(local_ci, "sources", return_value="key" * 20))
        self.enterContext(redirect_stdout(io.StringIO()))
        (root / "release").mkdir()
        tool = root / "release" / local_ci.binaries.file_name("luau_check")
        for content, tests in ((b"first", RuntimeError("one failed")), (b"second", [(3, 1)])):
            def cargo(*arguments, content=content):
                tool.write_bytes(content)
                return []

            report = local_ci.Report(root, COMMIT, "tree", "9.8.7", True)
            with mock.patch.object(edit_cycle, "cargo_build", side_effect=cargo), \
                    mock.patch.object(edit_cycle, "run_rust_tests", side_effect=tests), \
                    contextlib.suppress(local_ci.Failed):
                local_ci.rust(report, "tools", root, root, {}, ["luau_check"], 4)
        self.assertEqual(report.data["files"], {tool.name: local_ci.digest(tool)})

    def test_a_run_that_stops_in_the_engine_tests_keeps_the_release_build(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(local_ci, "sources", return_value="key" * 20))
        self.enterContext(redirect_stdout(io.StringIO()))
        (root / "release").mkdir()
        play = root / "release" / local_ci.binaries.file_name("play_test")
        play.write_bytes(b"built")

        def run(tests, fresh=False):
            report = local_ci.Report(root, COMMIT, "tree", "9.8.7", True, fresh)
            with mock.patch.object(edit_cycle, "cargo_build", return_value=[]) as cargo, \
                    mock.patch.object(edit_cycle, "run_rust_tests", side_effect=tests):
                with contextlib.suppress(local_ci.Failed):
                    local_ci.rust(report, "tc", root, root, {}, ["play_test"], 4)
            return [call.args[1][0] for call in cargo.call_args_list], "tc" in report.data["rust"]

        stopped, passed = RuntimeError("stopped"), [(3, 1)]
        self.assertEqual(run(stopped), (["--release", "--profile"], False))
        self.assertEqual(run(stopped), (["--profile"], False))
        play.write_bytes(b"another build")
        self.assertEqual(run(stopped), (["--release", "--profile"], False))
        self.assertEqual(run(passed), (["--profile"], True))
        self.assertEqual(run(passed), ([], True))
        self.assertEqual(run(passed, fresh=True), (["--release", "--profile"], True))

    def test_the_commit_that_pins_a_package_keeps_the_builds_for_other_systems(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        output, contents = root / "linux-x64", iter((b"first", b"second", b"third"))
        self.enterContext(redirect_stdout(io.StringIO()))

        def build(command, env, **_):
            self.assertEqual(env, {"RUSTC_WRAPPER": "", "CARGO_TARGET_DIR": str(local_ci.WORK / "target" / "linux-x64"),
                                   turn.MARK: "1"})
            output.mkdir()
            (output / "play_test").write_bytes(next(contents))
            return mock.Mock(returncode=0)

        def run(commit, code="same"):
            report = local_ci.Report(root / "results", commit, "tree", "9.8.7", True)
            with mock.patch.object(local_ci, "sources", side_effect=lambda _, crate: f"{crate} {code}"), \
                    mock.patch.object(local_ci.subprocess, "run", side_effect=build) as cargo:
                local_ci.cross(report, "linux-x64", root, output, {"RUSTC_WRAPPER": "sccache"})
            self.assertEqual(report.data["cross"], {"linux-x64": {"play_test": local_ci.digest(output / "play_test")}})
            self.assertEqual((report.data["rust"], report.data["files"]), ({}, {}), "nobody ran it here")
            return cargo.call_count

        self.assertEqual([run(COMMIT), run(COMMIT), run("b" * 40), run("b" * 40, "changed")], [1, 0, 0, 1])
        (output / "play_test").write_bytes(b"another build")
        self.assertEqual(run("b" * 40, "changed"), 1)

    def test_a_skip_in_the_suite_of_a_built_executable_is_not_a_pass(self):
        suites = edit_cycle.SUITES["rbx_query"]
        tests = {f"{suite}.A.test_one": ["passed", 0.1] for suite in suites}
        self.assertEqual(local_ci.unproved(tests, {"rbx_query": "path"}), [])
        self.assertEqual(local_ci.unproved({}, {"rbx_query": "path"}), sorted(suites))
        tests[f"{suites[0]}.A.test_two"] = ["skipped", 0]
        self.assertEqual(local_ci.unproved(tests, {"rbx_query": "path"}), [f"{suites[0]}.A.test_two"])
        self.assertEqual(local_ci.unproved(tests, {}), [], "it was not built, so the skip has a reason")
        tests = {f"{suite}.A.test_one": ["passed", 0.1] for suite in edit_cycle.SUITES["play_test"]}
        reasons = {"play_test is not built": 3, "requires explicit GPU capture": 2}
        self.assertEqual(local_ci.unproved(tests, {"play_test": "path"}, reasons), ["play_test is not built"])
        self.assertEqual(local_ci.unproved(tests, {}, reasons), [])

    def test_another_run_can_enter_between_two_heavy_steps(self):
        events = []

        @contextlib.contextmanager
        def hold():
            events.append("take")
            yield
            events.append("free")

        report = local_ci.Report(self.root, COMMIT, "tree", "9.8.7", True)
        (self.root / "release").mkdir()
        with mock.patch.object(turn, "hold", hold), mock.patch.object(local_ci, "sources", return_value="key" * 20), \
                mock.patch.object(edit_cycle, "cargo_build", side_effect=lambda *_: events.append("build") or []), \
                mock.patch.object(edit_cycle, "run_rust_tests",
                                  side_effect=lambda *_: events.append("tests") or (3, 1)), \
                redirect_stdout(io.StringIO()):
            local_ci.rust(report, "tc", self.root, self.root, {}, [], 4)
        self.assertEqual(events, ["take", "build", "free", "take", "build", "free", "take", "tests", "free"])

    def main(self, *arguments):
        """A run of its own folder and its own turn, without Git, Cargo, a download or a wheel."""
        answers = {"rev-parse": COMMIT, "status": "", "show": 'project.version = "9.8.7"'}
        for name, value in (("WORK", self.root / "work"), ("git", lambda name, *_: answers[name]),
                            ("clean_copy", lambda *_: None), ("unchanged", lambda *_: True), ("rust", lambda *_: {}),
                            ("sources", lambda *_: "key"), ("fetch", lambda *_: self.root),
                            ("CROSS", {"linux-x64": ["build.py"]})):
            self.enterContext(mock.patch.object(local_ci, name, value))
        self.enterContext(mock.patch.object(turn, "folder", lambda: self.root))
        for name in (turn.MARK, "CI"):
            os.environ.pop(name, None)
        output = io.StringIO()
        with redirect_stdout(output):
            return local_ci.main(arguments), output.getvalue()

    def test_a_whole_suite_inside_a_step_does_not_wait_for_that_step(self):
        # This checkout has no lock to ask for, so a run.py that does not know about the turn fails instead of waiting.
        tests = Path(local_ci.__file__).parent
        for name, text in {
                "source/studioworkflow/__init__.py": "", "source/studioworkflow/binaries.py": "OVERRIDES = {}\n",
                "source/tests/test_one.py": """
                    import unittest

                    class One(unittest.TestCase):
                        def test_one(self):
                            pass
                    """,
                "source/build.py": """
                    from pathlib import Path
                    import subprocess
                    import sys
                    subprocess.run([sys.executable, "tests/run.py", "-j", "1"], check=True)
                    Path(sys.argv[-1]).mkdir(parents=True)
                    """,
                "dist/one.whl": "", "dist/one.tar.gz": ""}.items():
            path = self.root / "work" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text), encoding="utf-8")
        for name in ("run.py", "impact.py", "turn.py"):
            shutil.copy(tests / name, self.root / "work/source/tests" / name)
        code, output = self.main("--native", "--cross", "linux-x64")
        self.assertEqual(code, 0, output)
        log, = (self.root / "work/results").glob("*/*-linux-x64-build.log")
        self.assertIn("Ran 1 tests", log.read_text(encoding="utf-8"))
        self.assertNotIn(turn.MARK, os.environ)

    def test_a_run_waits_for_its_turn_unless_told_not_to(self):
        (self.root / "work/dist").mkdir(parents=True)
        for name in ("one.whl", "one.tar.gz"):
            (self.root / "work/dist" / name).touch()
        with (self.root / "heavy.lock").open("a+b") as other, mock.patch.object(turn, "LIMIT", 0), \
                mock.patch("sys.stderr", io.StringIO()) as said:
            self.assertTrue(turn.locked(other))
            self.assertEqual(self.main("--native")[0], 1)
            self.assertIn("Stopped: Gave up", said.getvalue())
            self.assertEqual(self.main("--native", "--now")[0], 0)

    def test_the_local_run_covers_what_github_runs_on_windows(self):
        workflow = local_ci.ROOT / ".github/workflows/test.yml"
        if not workflow.is_file():
            self.skipTest("the workflow is not in the source archive")
        text = workflow.read_text(encoding="utf-8")
        self.assertEqual(json.loads(re.search(r"python: (\[.*\])", text)[1]), list(local_ci.PYTHONS))
        self.assertEqual(re.search(r"crate: \[(.*)\]", text)[1].split(", "), list(local_ci.CRATES))
        for command in ("tests/run.py", "tests/check_install.py", "tests/check_native.py", "studioworkflow --version"):
            self.assertIn(command, text)
        # A manual run for some stages of the mac job skips every other job, and only then.
        jobs = re.split(r"(?m)^  (\w+):\n", text[text.index("\njobs:") + 1:])[1:]
        for name, body in zip(jobs[::2], jobs[1::2]):
            self.assertIs("    if: ${{ !inputs.mac }}\n" in body, name != "mac", name)
        self.assertEqual(local_ci.STRICT, {suite for name in ("luau_check", "rbx_query", "sw_core")
                                           for suite in edit_cycle.SUITES[name]})


class PackageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(local_ci, "WORK", self.root))
        (self.root / "results").mkdir()
        self.report = {"commit": COMMIT, "passed": True, "engine": True, "steps": [{"name": "x", "passed": True}],
                       "python": {"3.11": {}, "3.14": {}}, "version": "9.8.7", "rust": dict.fromkeys(package.NATIVE, {})}

    def result_of(self, native=False, **changes):
        path = self.root / "results" / f"{COMMIT}.json"
        path.write_text(json.dumps({**self.report, **changes}), encoding="utf-8")
        return package.tested(COMMIT, native=native)

    def test_only_a_complete_pass_of_the_same_commit_can_be_packaged(self):
        with self.assertRaisesRegex(package.Refused, "never tested"):
            package.tested(COMMIT)
        self.assertEqual(self.result_of()["version"], "9.8.7")
        for changes, reason in (({"passed": False}, "did not pass"), ({"commit": "b" * 40}, "without every"),
                                ({"steps": [{"name": "x", "passed": False}]}, "did not pass"),
                                ({"engine": False}, "without every"), ({"python": {"3.14": {}}}, "Python 3.11")):
            with self.subTest(changes=changes), self.assertRaisesRegex(package.Refused, reason):
                self.result_of(**changes)
        # The pins need the tested executables only: without pins the suite itself cannot pass.
        self.assertEqual(self.result_of(native=True, passed=False, python={})["version"], "9.8.7")
        with self.assertRaisesRegex(package.Refused, "without every"):
            self.result_of(native=True, rust={"tools": {}, "core": {}})

    def test_only_the_tested_bytes_are_collected(self):
        built = self.root / "built"
        built.mkdir()
        (built / "tool").write_bytes(b"tested")
        files = {"tool": package.digest(built / "tool")}
        package.collect(files, [built, self.root / "missing"], self.root / "one")
        self.assertEqual((self.root / "one/tool").read_bytes(), b"tested")
        (built / "tool").write_bytes(b"built again")
        with self.assertRaisesRegex(package.Refused, "changed after its test"):
            package.collect(files, [built], self.root / "two")
        (built / "tool").unlink()
        with self.assertRaisesRegex(package.Refused, "Expected one tool"):
            package.collect(files, [built], self.root / "three")

    def test_an_executable_that_names_the_home_folder_is_refused(self):
        home = "C:\\Users\\Some One"
        for written in (rb"C:\Users\Some One\x\out/bindings.rs", rb"c:/users/some one/x", rb"C:\\Users\\Some One\\x",
                        "C:\\Users\\Some One\\x".encode("utf-16-le")):
            with self.subTest(written=written):
                self.assertTrue(package.personal(b"\0code\0" + written + b"\0", home))
        for written in (b"D:/build/ci/target/out/bindings.rs", b"https://example.com/users/someone/x", b"C:\\Users\\"):
            self.assertFalse(package.personal(b"\0" + written + b"\0", home))
        self.assertTrue(package.personal(rb"D:\Users\Another\checkout\ldo.cpp", home), "a shared cache brought it")
        built = self.root / "built"
        built.mkdir()
        (built / "tool").write_bytes(b"\0" + str(Path.home() / "ci").encode() + b"\0")
        with self.assertRaisesRegex(package.Refused, "STUDIOWORKFLOW_CI_FOLDER"):
            package.collect({"tool": package.digest(built / "tool")}, [built], self.root / "one")

    def test_new_checksums_enter_the_module_once_and_are_read_back(self):
        def manifest(target, value):
            return prebuilt.Manifest("9.8.7", target, value * 64,
                                     dict.fromkeys(prebuilt.tool_names(target), value * 64))

        before = package.PINS.read_text(encoding="utf-8")
        first = package.pinned(before, [manifest("windows-x64", "1"), manifest("linux-x64", "2")])
        wanted = [manifest("windows-x64", "3"), manifest("linux-x64", "2"), manifest("macos-arm64", "4")]
        text = package.pinned(first, wanted)
        self.assertEqual(package.pinned(text, wanted).count("LINUX_987 = "), 1)
        module = types.ModuleType("studioworkflow.again")
        module.__package__ = "studioworkflow"
        with mock.patch.dict(package.sys.modules, {module.__name__: module}):
            exec(compile(text, "again", "exec"), module.__dict__)
        self.assertEqual(len(module.RELEASES), len(prebuilt.RELEASES) + 3)
        for item in wanted:
            found = module.RELEASES["9.8.7", item.target]
            self.assertEqual((found.sha256, found.files), (item.sha256, item.files))
        self.assertLessEqual(max(map(len, text.splitlines())), max(120, *map(len, before.splitlines())))

    def test_the_suite_has_its_own_copy_of_the_windows_digest(self):
        text = package.TEST_PINS.read_text(encoding="utf-8")
        manifest = prebuilt.Manifest("9.8.7", "windows-x64", "7" * 64, {})
        found = package.test_pinned(text, manifest)
        self.assertIn(f'CURRENT_VERSION = "9.8.7"\nCURRENT_ZIP_SHA256 = "{"7" * 64}"', found)
        with self.assertRaises(package.Refused):
            package.test_pinned(text.replace("CURRENT_VERSION =", "VERSION ="), manifest)

    def test_a_dirty_checkout_or_an_untested_commit_makes_no_package(self):
        for status in (" M file", ""):
            with self.subTest(status=status), mock.patch.object(local_ci, "git", side_effect=[status, COMMIT]), \
                    mock.patch.object(package, "build") as build, redirect_stdout(io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as stopped:
                package.main(["--legal", str(self.root)])
            self.assertEqual(stopped.exception.code, 1)
            build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
