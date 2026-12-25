"""The parallel runner and its map of what each test depends on, in a small checkout of its own."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import impact
import run
import turn

TESTS = Path(__file__).resolve().parent
SOURCE = """\
import os

LIMIT = 3

def alone():
    return LIMIT

class Box:
    def open(self):
        return 1
"""


def scan(source):
    return impact.Scan("studioworkflow/box.py", source.encode())


class ScanTest(unittest.TestCase):
    def changed(self, after, before=SOURCE):
        old, new = scan(before).blocks, scan(after).blocks
        return {name for name in {*old, *new} if old.get(name) != new.get(name)}

    def test_an_edit_reaches_its_own_function_and_moving_one_reaches_nothing(self):
        self.assertEqual(self.changed(SOURCE.replace("return 1", "return 2")), {"Box.open"})
        self.assertEqual(self.changed(SOURCE.replace("LIMIT = 3", "LIMIT = 4")), {impact.MODULE})
        helper = "# a note\n\ndef helper():\n    return 9\n\n\n"
        self.assertEqual(self.changed(SOURCE.replace("def alone", helper + "def alone")), {"helper"})

    def test_a_new_method_reaches_its_class_and_a_second_definition_reaches_the_module(self):
        self.assertEqual(self.changed(SOURCE + "    def close(self):\n        return 0\n"), {"Box.", "Box.close"})
        again = SOURCE + "def alone():\n    return 0\n"
        self.assertEqual(self.changed(again), {impact.MODULE, "alone#2"})

    def test_a_line_belongs_to_the_outermost_function(self):
        found = scan("@wrap\ndef outer():\n    def inner():\n        pass\n    return inner\nX = 1\n")
        self.assertEqual([found.at(line) for line in range(1, 7)], ["outer"] * 5 + [impact.MODULE])

    def test_imports_are_kept_by_the_block_that_runs_them(self):
        found = scan("from . import a\nfrom .b import c\ndef late():\n    import studioworkflow.d\n")
        self.assertEqual(found.imports[impact.MODULE], {("studioworkflow", ("a",)), ("studioworkflow.b", ("c",))})
        self.assertEqual(found.imports["late"], {("studioworkflow.d", ())})


class StallTest(unittest.TestCase):
    def setUp(self):
        self.real = 100.0
        for owner, name, clock in ((time, "time", lambda: self.real), (time, "monotonic", lambda: self.real),
                                   (run, "perf_counter", lambda: self.real), (run.random, "random", lambda: 0.5)):
            self.enterContext(mock.patch.object(owner, name, clock))
        self.stall = run.Stall(3)
        self.stall.within = 4

    def ahead(self, after):
        self.real += after
        return time.monotonic() - self.real

    def test_the_clocks_jump_together_once_in_each_test(self):
        self.assertEqual(self.ahead(50), 0, "no test yet")
        for _ in range(2):
            self.stall.begin()
            self.assertEqual([self.ahead(after) for after in (0, 1.75, 0.5, 60)], [0, 0, 3, 3])
            self.assertEqual(time.time(), time.monotonic())

    def test_a_test_that_looks_late_still_sees_the_jump(self):
        self.stall.begin()
        self.assertEqual([self.ahead(after) for after in (2, 0.75, 0.5)], [0, 0, 3], "within the time left")
        self.stall.begin()
        self.assertEqual([self.ahead(after) for after in (10, 0)], [0, 3], "no time left")


class TurnTest(unittest.TestCase):
    def test_only_a_run_of_every_test_takes_a_turn(self):
        held = []

        @contextmanager
        def hold():
            held.append(True)
            yield
            held.pop()

        self.enterContext(mock.patch.object(turn, "hold", hold))
        execute = self.enterContext(mock.patch.object(run, "execute", side_effect=lambda args: len(held)))
        for arguments in ([], ["-j", "2", "--slowest", "3"], ["--repeat", "2"]):
            self.assertEqual(run.main(arguments), 1, arguments)
        for arguments in (["test_run"], ["--changed"], ["--changed", "--list"], ["--now"]):
            self.assertEqual(run.main(arguments), 0, arguments)
        self.assertEqual(execute.call_count, 7)


class RunTest(unittest.TestCase):
    """Each step starts the real command, because its worker processes are what can go wrong."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {turn.MARK: "1"}))  # the turn of this computer is not for these
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "área"
        (self.root / "tests").mkdir(parents=True)
        for name in ("run.py", "impact.py", "turn.py"):
            shutil.copy(TESTS / name, self.root / "tests" / name)
        self.write("studioworkflow/__init__.py", "")
        self.write("studioworkflow/binaries.py", "OVERRIDES = {}\n")
        self.write("studioworkflow/sums.py", """
            def add(a, b):
                return a + b

            def twice(a):
                return a * 2
            """)
        self.write("data.txt", "4")
        self.write("tests/test_sums.py", """
            from pathlib import Path
            import tempfile
            import unittest
            from studioworkflow import sums

            class Sums(unittest.TestCase):
                def test_add(self):
                    self.assertEqual(sums.add(1, 2), 3)

                def test_twice(self):
                    print("noise that must not reach the answers")
                    self.assertEqual(sums.twice(2), int(Path(__file__).parent.with_name("data.txt").read_text()))

                def test_own_temporary_folder(self):
                    self.assertRegex(tempfile.gettempdir(), r"swt[^\\\\/]*[\\\\/]w\\d$")

            class Shared(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    cls.value = sums.add(2, 2)

                def test_a(self):
                    self.assertEqual(self.value, 4)

                def test_b(self):
                    self.skipTest("not here")
            """)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")

    def run_tests(self, *arguments, code=0):
        report = self.root / "report.json"
        report.unlink(missing_ok=True)
        done = subprocess.run([sys.executable, "tests/run.py", "-j", "2", "--report", str(report), *arguments],
                              cwd=self.root, capture_output=True, text=True, errors="replace", timeout=120)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        found = json.loads(report.read_text(encoding="utf-8"))["tests"] if report.is_file() else {}
        return {name.split(".", 1)[1]: outcome for name, (outcome, _) in found.items()}, done.stdout

    def test_a_failure_is_shown_on_a_console_that_lacks_its_characters(self):
        self.write("tests/test_crab.py", """
            import unittest

            class Crab(unittest.TestCase):
                def test_name(self):
                    self.fail("coração 🦀")
            """)
        done = subprocess.run([sys.executable, "tests/run.py", "-j", "1", "Crab"], cwd=self.root, capture_output=True,
                              env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"}, timeout=120)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("coração \\U0001f980".encode("cp1252"), done.stdout)
        self.assertIn(b"FAILED (failures=1", done.stdout)

    def test_a_clock_that_jumps_finds_the_test_that_a_busy_machine_can_fail(self):
        self.write("tests/test_clock.py", """
            from pathlib import Path
            import time
            import unittest

            class Clock(unittest.TestCase):
                def passes(self, limit):
                    wait = float(Path(__file__).with_name("wait.txt").read_text())
                    real, began, ahead = time.perf_counter(), time.monotonic(), 0
                    # perf_counter never jumps, so the time that the machine took is left out.
                    while ahead < 1 and time.perf_counter() - real < wait:
                        time.sleep(0.01)
                        ahead = time.monotonic() - began - (time.perf_counter() - real)
                    self.assertLess(ahead, limit)

                def test_with_room(self):
                    self.passes(30)

                def test_without_room(self):
                    self.passes(2)
            """)
        both = {"Clock.test_with_room": "passed", "Clock.test_without_room": "passed"}
        self.write("tests/wait.txt", "0.6")  # past the time assumed for a new test
        self.assertEqual(self.run_tests("Clock")[0], both)
        self.write("tests/wait.txt", "60")  # it ends at the jump
        self.assertEqual(self.run_tests("Clock", "--stall", "3", code=1)[0], {**both, "Clock.test_without_room": "failed"})
        self.write("tests/wait.txt", "0.6")
        self.assertEqual(self.run_tests("Clock")[0], both)

    def test_everything_then_only_what_an_edit_can_reach(self):
        everything = {"Sums.test_add": "passed", "Sums.test_twice": "passed", "Shared.test_a": "passed",
                      "Sums.test_own_temporary_folder": "passed", "Shared.test_b": "skipped"}
        ran, output = self.run_tests()
        self.assertEqual(ran, everything)
        self.assertIn("skipped 1: not here", output)
        self.assertEqual(self.run_tests("test_add", "Shared")[0].keys(),
                         {"Sums.test_add", "Shared.test_a", "Shared.test_b"})
        if not impact.Recorder.available:
            self.skipTest("the map of each test needs Python 3.12")
        self.assertEqual(self.run_tests("--changed")[0], {})
        source = (self.root / "studioworkflow/sums.py").read_text(encoding="utf-8")
        self.write("studioworkflow/sums.py", "# moved down\n" + source.replace("a * 2", "2 * a"))
        self.assertEqual(self.run_tests("--changed")[0], {"Sums.test_twice": "passed"})
        self.write("studioworkflow/sums.py", source.replace("a + b", "b + a"))
        self.assertEqual(self.run_tests("--changed")[0].keys(),
                         {"Sums.test_add", "Sums.test_twice", "Shared.test_a", "Shared.test_b"})
        self.write("data.txt", "5")
        failed, output = self.run_tests("--changed", code=1)
        self.assertEqual(failed, {"Sums.test_twice": "failed"})
        self.assertIn("4 != 5", output)
        self.assertEqual(self.run_tests("--changed", code=1)[0], {"Sums.test_twice": "failed"}, "until it passes")
        self.write("data.txt", "4")
        self.assertEqual(self.run_tests("--changed")[0], {"Sums.test_twice": "passed"})
        self.write("tests/test_new.py", """
            import unittest

            class New(unittest.TestCase):
                def test_new(self):
                    pass
            """)
        self.assertEqual(self.run_tests("--changed")[0], {"New.test_new": "passed"})

    @unittest.skipUnless(impact.Recorder.available, "the map of each test needs Python 3.12")
    def test_a_test_skipped_for_a_missing_executable_runs_once_it_is_built(self):
        self.write("studioworkflow/binaries.py", """
            from pathlib import Path

            OVERRIDES = {"tool": "NO_SUCH_VARIABLE"}

            def built(name):
                path = Path(__file__).parents[1] / "target" / name
                return (path,) if path.is_file() else None
            """)
        self.write("tests/test_sums.py", """
            import unittest
            from studioworkflow import binaries

            @unittest.skipUnless(binaries.built("tool"), "tool is not built")
            class Tool(unittest.TestCase):
                def test_tool(self):
                    pass
            """)
        self.assertEqual(self.run_tests()[0], {"Tool.test_tool": "skipped"})
        self.assertEqual(self.run_tests("--changed")[0], {})
        self.write("target/tool", "built")
        self.assertEqual(self.run_tests("--changed")[0], {"Tool.test_tool": "passed"})

    def test_a_crash_a_bad_module_and_a_broken_fixture_are_failures_and_the_rest_still_runs(self):
        self.write("tests/test_bad.py", "import nothing_with_this_name\n")
        self.write("tests/test_crash.py", """
            import os
            import unittest

            class Crash(unittest.TestCase):
                def test_crash(self):
                    os._exit(7)

            class Fatal(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    os._exit(8)

                def test_one(self):
                    pass

                def test_two(self):
                    pass

            class Broken(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise RuntimeError("no fixture")

                def test_one(self):
                    pass

                def test_two(self):
                    pass
            """)
        ran, output = self.run_tests(code=1)
        self.assertEqual({name for name, outcome in ran.items() if outcome == "error"},
                         {"Crash.test_crash", "Fatal.test_one", "Fatal.test_two", "Broken.test_one", "Broken.test_two",
                          "unittest.loader._FailedTest.test_bad"})
        self.assertEqual(len(ran), 11)
        self.assertEqual(json.loads((self.root / "report.json").read_text(encoding="utf-8"))["crashes"], 3)
        self.assertIn("ended with code 7", output)
        self.assertIn("nothing_with_this_name", output)

    def test_settings_of_this_machine_stay_out(self):
        self.write("tests/test_sums.py", """
            import os
            import unittest

            class Settings(unittest.TestCase):
                def test_none(self):
                    self.assertEqual([name for name in os.environ if name.startswith("STUDIOWORKFLOW_")], [])
            """)
        # run.py hands over STUDIOWORKFLOW_TEST_*, and whoever runs this suite may have set some.
        clean = {name: value for name, value in os.environ.items() if not name.startswith("STUDIOWORKFLOW_")}
        self.enterContext(mock.patch.dict(os.environ, {**clean, "STUDIOWORKFLOW_FFMPEG": "C:/machine/ffmpeg.exe"},
                                          clear=True))
        self.assertEqual(self.run_tests()[0], {"Settings.test_none": "passed"})


if __name__ == "__main__":
    unittest.main()
