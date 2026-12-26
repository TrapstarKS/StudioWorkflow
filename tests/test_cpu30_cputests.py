from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import impact
import run
from studioworkflow import installation, play_budget


class SchedulingTest(unittest.TestCase):
    def test_two_named_tests_in_one_module_schedule_one_discovery(self):
        self.assertEqual(run.modules_of(["test_run.ScanTest", "test_run.StallTest"]), ["test_run"])

    def test_a_partial_worker_reply_still_reports_the_crash(self):
        child = run.Child.__new__(run.Child)
        child.events = mock.Mock()
        child.process = mock.Mock(stdout=io.BytesIO(b'{"starting":"test_a"}\n{"test":'))
        child._read()
        self.assertEqual(child.events.put.call_args_list, [
            mock.call((child, {"starting": "test_a"})), mock.call((child, None))])

    def test_workers_follow_the_number_of_jobs_and_shared_fixtures_stay_together(self):
        shared = ["test_run.Shared.test_a", "test_run.Shared.test_b"]
        short = ["test_run.Quick.test_c"]
        sent = []

        class Child:
            def __init__(self, number, folder, events, stall):
                self.events, self.job = events, None

            def give(self, job):
                self.job = job
                if "module" in job:
                    self.events.put((self, {"module": job["module"], "groups": [short, shared], "entered": []}))
                    return
                sent.append(job)
                for test in job["tests"]:
                    self.events.put((self, {"test": test, "outcome": "passed", "entered": []}))
                self.events.put((self, {"done": True}))

            def printed(self):
                return ""

        memory = mock.Mock()
        memory.seconds.return_value = 1
        runner = run.Run(6, None, memory, repeat=2)
        with mock.patch.object(run, "Child", Child):
            self.assertEqual(runner.list_modules([]), [])
            self.assertEqual(runner.started, 0)
            groups = runner.list_modules(["test_run"])
            self.assertEqual(runner.started, 1)
            runner.tests(groups)
        self.assertEqual(runner.started, 4)
        self.assertEqual(memory.seconds.call_count, 3)
        self.assertEqual([job["tests"] for job in sent], [shared, shared, short, short])
        self.assertEqual(runner.runs, dict.fromkeys(shared + short, 2))

    def test_a_crashed_fixture_keeps_its_remaining_test_and_stall_window(self):
        first, second = "test_run.Shared.test_a", "test_run.Shared.test_b"
        sent = []

        def worker(number, folder, events, stall):
            child = mock.Mock(current=None)
            child.process.wait.return_value = 7
            child.printed.return_value = ""

            def give(job):
                sent.append(job)
                child.job = job
                events.put((child, None))

            child.give.side_effect = give
            return child

        memory = mock.Mock()
        memory.seconds.return_value = 2
        runner = run.Run(6, None, memory, stall=3)
        with mock.patch.object(run, "Child", worker), redirect_stdout(io.StringIO()):
            runner.tests([[first, second]])
        self.assertEqual(sent, [{"tests": [first, second], "seconds": 2}, {"tests": [second], "seconds": 2}])
        self.assertEqual(runner.failures, [first, second])
        self.assertEqual(runner.started, 2)

    def test_a_crash_during_cleanup_corrects_the_answer_without_counting_a_second_run(self):
        name = "test_run.Shared.test_a"

        def worker(number, folder, events, stall):
            child = mock.Mock(current=None)
            child.process.wait.return_value = 7
            child.printed.return_value = ""

            def give(job):
                child.job = job
                events.put((child, {"starting": name}))
                events.put((child, {"test": name, "seconds": 1, "outcome": "passed", "entered": None, "extra": []}))
                events.put((child, None))

            child.give.side_effect = give
            return child

        memory = mock.Mock()
        memory.seconds.return_value = 1
        runner = run.Run(1, None, memory)
        with mock.patch.object(run, "Child", worker), redirect_stdout(io.StringIO()):
            runner.tests([[name]])
        self.assertEqual(runner.runs, {name: 1})
        self.assertEqual(runner.failures, [name])
        self.assertEqual(runner.results[name]["outcome"], "error")
        self.assertIsNone(runner.results[name]["entered"])

    def test_a_windows_worker_keeps_play_out_of_the_registered_home(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.object(run.sys, "platform", "win32"), mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(installation, "user_home", side_effect=AssertionError("real profile")):
            run.isolate_home()
            self.assertEqual(play_budget.directory(), home / ".studio-workflow-core/play-queue")


class DependencyTest(unittest.TestCase):
    first = "test_sums.Sums.test_one"
    second = "test_sums.Sums.test_two"
    source = "studioworkflow/sums.py"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "tests").mkdir()
        (self.root / "studioworkflow").mkdir()
        self.path = self.root / "memory.json"
        self.write("tests/test_sums.py", "from studioworkflow import sums\n")
        self.write("tests/impact.py", "VERSION = 1\n")
        self.write(self.source, "def add(n):\n    return n + 1\n")
        self.enterContext(mock.patch.object(impact, "ROOT", self.root))

    def write(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def remember(self, *tests, extra=(), tree=None):
        results = {test: {"seconds": 1, "entered": [(self.source, 1)], "extra": extra} for test in tests}
        impact.Memory(self.path).save(tree or impact.Tree(), results, {}, {"test_sums": {self.first, self.second}})

    def test_first_changed_list_never_launches_a_worker(self):
        with mock.patch.object(run, "Child", side_effect=AssertionError("started")), redirect_stdout(io.StringIO()):
            self.assertEqual(run.main(["--changed", "--list", "--memory", str(self.path)]), 0)

    def test_an_unchanged_checkout_reports_zero_without_workers_another_parse_or_another_save(self):
        self.remember(self.first, self.second)
        report = self.root / "report.json"
        with mock.patch.object(impact, "Scan", side_effect=AssertionError("parsed")), \
                mock.patch.object(impact.Memory, "save", side_effect=AssertionError("saved")), \
                mock.patch.object(run, "Child", side_effect=AssertionError("started")), redirect_stdout(io.StringIO()):
            self.assertEqual(run.main(["--changed", "--memory", str(self.path), "--report", str(report)]), 0)
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["tests"], {})

    def test_a_named_run_cannot_certify_other_tests_of_the_same_function(self):
        self.remember(self.first, self.second)
        self.write(self.source, "def add(n):\n    return n + 2\n")
        self.remember(self.first)
        stale, relist, changed = impact.Memory(self.path).stale(impact.Tree())
        self.assertEqual((stale, relist, changed), ({self.second}, set(), [(self.source, "add")]))

    def test_a_named_run_leaves_untried_tests_for_changed(self):
        self.remember(self.first)
        self.assertEqual(impact.Memory(self.path).stale(impact.Tree())[1], {"test_sums"})

    def test_removing_a_skip_decorator_reaches_an_unentered_method(self):
        path = "tests/test_sums.py"
        source = "import unittest\nclass Sums(unittest.TestCase):\n    def test_one(self): pass\n"
        self.write(path, source.replace("    def", "    @unittest.skip('later')\n    def"))
        results = {self.first: {"seconds": 0, "entered": [], "extra": []}}
        impact.Memory(self.path).save(impact.Tree(), results, {}, {"test_sums": {self.first}})
        self.write(path, source)
        self.assertEqual(impact.Memory(self.path).stale(impact.Tree())[0], {self.first})

    def test_new_and_changed_module_fixtures_reach_every_test_in_the_file(self):
        path = "tests/test_sums.py"
        base = (self.root / path).read_text(encoding="utf-8")
        for hook in ("setUpModule", "tearDownModule"):
            self.write(path, base)
            for body in ("pass", "return None"):
                self.remember(self.first, self.second)
                self.write(path, base + f"def {hook}():\n    {body}\n")
                stale, _, changed = impact.Memory(self.path).stale(impact.Tree())
                self.assertEqual(stale, {self.first, self.second})
                self.assertEqual(changed, [(path, impact.MODULE)])

    def test_only_old_shared_fixtures_need_another_pass_even_after_an_unrelated_named_run(self):
        self.remember(self.first, self.second)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        del saved["scanner"], saved["verified"], saved["legacy"]
        self.path.write_text(json.dumps(saved), encoding="utf-8")
        impact.Memory(self.path).save(impact.Tree(), {}, {}, {})
        memory = impact.Memory(self.path)
        self.assertEqual(memory.stale(impact.Tree())[1], {"test_sums"})
        runner = run.Run(1, None, memory)

        def discover(waiting, answered):
            answered(mock.Mock(), {**waiting.popleft(), "groups": [[self.first], [self.second]],
                                   "entered": [], "shared": [0]})

        with mock.patch.object(run, "TESTS", self.root / "tests"), mock.patch.object(runner, "_loop", discover):
            runner.list_modules(["test_sums"])
        memory.save(impact.Tree(), {}, {}, runner.listed)
        self.assertEqual(impact.Memory(self.path).stale(impact.Tree()), ({self.first}, set(), []))

    def test_a_whole_file_dependency_still_sees_comments(self):
        self.remember(self.first, self.second, extra=[(self.source, impact.WHOLE)])
        self.write(self.source, "def add(n):\n    return n + 1\n# note\n")
        self.remember(self.first)
        stale, _, changed = impact.Memory(self.path).stale(impact.Tree())
        self.assertEqual((stale, changed), ({self.second}, [(self.source, impact.WHOLE)]))

    def test_a_scanner_edit_requires_a_new_parse(self):
        self.remember(self.first, self.second)
        self.write("tests/impact.py", "VERSION = 2\n")
        tree = impact.Tree()
        self.assertEqual(impact.Memory(self.path).stale(tree)[0], set())
        self.assertIn(self.source, tree.scans)

    def test_an_edit_during_a_run_still_leaves_its_results_unproven(self):
        before = impact.Tree()
        self.write(self.source, "def add(n):\n    return n + 2\n")
        self.remember(self.first, self.second, tree=before)
        self.assertEqual(impact.Memory(self.path).stale(impact.Tree())[0], {self.first, self.second})

    def test_a_python_child_depends_on_the_package_including_files_edited_during_the_run(self):
        other = "studioworkflow/other.py"
        self.write(other, "VALUE = 1\n")
        before = impact.Tree()
        self.write(other, "VALUE = 2\n")
        self.remember(self.first, extra=[("studioworkflow", impact.TREE)], tree=before)
        self.assertIsNone(impact.Memory(self.path).tests[self.first]["needs"])

    def test_a_python_child_sees_a_resource_move_even_when_its_filename_is_unchanged(self):
        package = self.root / "studioworkflow"
        pages = package / "pages"
        pages.mkdir()
        (pages / "play.md").write_bytes(b"help")
        self.remember(self.first, self.second, extra=[("studioworkflow", impact.TREE)])
        pages.rename(package / "reference")
        stale, _, changed = impact.Memory(self.path).stale(impact.Tree())
        self.assertEqual(stale, {self.first, self.second})
        self.assertEqual(changed, [("studioworkflow", impact.TREE)])
