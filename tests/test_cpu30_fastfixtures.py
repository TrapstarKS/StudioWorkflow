"""Shared fixture results must survive a round trip through --changed."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest import mock

import impact
import run


class FixtureTest(unittest.TestCase):
    first = "test_targets.First.test_a"
    second = "test_targets.Second.test_b"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "tests").mkdir()
        (self.root / "tests/test_targets.py").write_text("FLAG = 0\n", encoding="utf-8")
        self.path = self.root / "memory.json"
        self.enterContext(mock.patch.object(impact, "ROOT", self.root))

    def exercise(self, *failures):
        module = ModuleType("test_targets")
        recorder = mock.Mock(available=True)
        recorder.seen.return_value = ([], [])

        def fixture(step):
            if step in failures:
                raise RuntimeError(step)

        def finish():
            recorder.seen.return_value = ([], [("cleanup.txt", impact.WHOLE)])
            fixture("tearDownModule")

        module.setUpModule = lambda: fixture("setUpModule")
        module.tearDownModule = finish

        class First(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                fixture("setUpClass")
                cls.addClassCleanup(fixture, "cleanup")

            @classmethod
            def tearDownClass(cls):
                fixture("tearDownClass")

            def test_a(self):
                pass

        class Second(unittest.TestCase):
            def test_b(self):
                pass

        for kind in (First, Second):
            kind.__module__, kind.__qualname__ = module.__name__, kind.__name__
        cases = [First("test_a"), Second("test_b")]
        worker = run.Worker.__new__(run.Worker)
        worker.stall, worker.recorder = None, recorder
        worker.cases, worker.names, worker.shared = {}, {}, set()
        memory = impact.Memory(self.path)
        runner = run.Run(1, None, memory)

        def loop(waiting, answered):
            child = mock.Mock(job=waiting.popleft())
            child.printed.return_value = ""
            worker.jobs = [json.dumps(child.job)]
            worker.answer = lambda **message: answered(child, message)
            worker.run()

        with mock.patch.dict(sys.modules, {module.__name__: module}), mock.patch.object(run, "isolate_home"), \
                mock.patch.object(run, "faulthandler"), mock.patch.object(runner, "_loop", loop), \
                mock.patch.object(unittest.TestLoader, "discover", return_value=cases), redirect_stdout(io.StringIO()):
            runner.tests(worker.load(module.__name__))
        self.assertEqual(runner.runs, {self.first: 1, self.second: 1})
        memory.save(impact.Tree(), runner.results, {}, {module.__name__: {self.first, self.second}})
        return runner

    def test_a_fixture_failure_marks_its_real_tests_until_it_passes(self):
        for actions in (("setUpClass",), ("tearDownClass", "cleanup"), ("cleanup",), ("setUpModule",), ("tearDownModule",)):
            with self.subTest(actions=actions):
                expected = {self.first, self.second} if actions[0].endswith("Module") else {self.first}
                runner = self.exercise(*actions)
                self.assertCountEqual(runner.failures, expected)
                self.assertEqual(impact.Memory(self.path).stale(impact.Tree())[0], expected)
        self.assertFalse(self.exercise().failures)
        self.assertEqual(impact.Memory(self.path).stale(impact.Tree())[0], set())
        (self.root / "cleanup.txt").write_text("changed", encoding="utf-8")
        self.assertEqual(impact.Memory(self.path).stale(impact.Tree())[0], {self.first, self.second})

    def test_an_old_named_run_relists_but_keeps_successful_tests(self):
        self.exercise()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        del saved["scanner"], saved["verified"], saved["tests"][self.second]
        self.path.write_text(json.dumps(saved), encoding="utf-8")
        memory = impact.Memory(self.path)
        self.assertEqual(memory.stale(impact.Tree()), (set(), {"test_targets"}, []))
        self.assertIn(self.first, memory.tests)
        saved["tests"]["tearDownClass (test_targets.First)"] = {"seconds": 0, "needs": None}
        self.path.write_text(json.dumps(saved), encoding="utf-8")
        self.assertIn(self.first, impact.Memory(self.path).stale(impact.Tree())[0])
