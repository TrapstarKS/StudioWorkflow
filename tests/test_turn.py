"""What the heavy commands of tests/ leave to the rest of the computer. Only children change their priority."""

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import turn

TESTS = Path(__file__).resolve().parent
SHOW = """import os
if os.name == "nt":
    import ctypes
    kernel = ctypes.WinDLL("kernel32")
    print(kernel.GetPriorityClass(ctypes.c_void_p(kernel.GetCurrentProcess())))
else:
    print(os.nice(0))
"""


def python(code, *arguments, **options):
    """A child as a plain terminal starts it, whatever runs this suite."""
    env = {name: value for name, value in os.environ.items() if name not in ("CI", turn.MARK)}
    env |= {"PYTHONPATH": str(TESTS.parent), **options.pop("env", {})}
    return subprocess.Popen([sys.executable, "-c", code, *arguments], cwd=TESTS, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", **options)


class PriorityTest(unittest.TestCase):
    def after(self, lower, given, **options):
        """The priority of a process started by one that was `given` a priority and ran `lower`."""
        if os.name == "nt":
            options["creationflags"] = given
        else:
            lower = f"import os; os.nice({given} - os.nice(0)); {lower}"
        code = f"{lower}; import subprocess, sys; subprocess.run([sys.executable, '-c', {SHOW!r}])"
        with python(code, **options) as child:
            return int(child.communicate(timeout=60)[0])

    def test_a_normal_process_goes_below_with_its_children_and_any_other_priority_stays(self):
        normal, below, idle = ((subprocess.NORMAL_PRIORITY_CLASS, subprocess.BELOW_NORMAL_PRIORITY_CLASS,
                                subprocess.IDLE_PRIORITY_CLASS) if os.name == "nt" else (0, 10, 15))
        if os.name != "nt" and os.nice(0):
            self.skipTest("this process cannot start one at normal priority")
        lower = "import turn; turn.lower_priority()"
        self.assertEqual(self.after(lower, normal), below)
        self.assertEqual(self.after(f"{lower}; turn.lower_priority()", normal), below, "a command inside another")
        self.assertEqual(self.after(lower, idle), idle)
        self.assertEqual(self.after(lower, normal, env={"CI": "true"}), normal)

    def test_only_the_command_line_lowers_the_process(self):
        for name in ("run.py", "edit_cycle.py", "local_ci.py"):
            for called, times in (("__main__", 1), ("imported", 0)):
                with self.subTest(name, called=called), mock.patch.object(turn, "lower_priority") as lower, \
                        mock.patch.object(sys, "argv", [name, "--help"]), mock.patch.object(sys, "path", [*sys.path]), \
                        mock.patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO())):
                    try:
                        runpy.run_path(str(TESTS / name), run_name=called)
                    except SystemExit as end:
                        self.assertEqual(end.code, 0)
                    self.assertEqual(lower.call_count, times)


# A command of as many steps as its input has lines, each with a turn of its own. sys.argv: folder of the locks.
STEPS = """import os, pathlib, sys, turn
turn.folder = lambda: pathlib.Path(sys.argv[1])
print(os.getpid(), flush=True)
step = "\\n"
while step:
    with turn.hold():
        print("in", flush=True)
        step = sys.stdin.readline()
"""


class HoldTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.enterContext(mock.patch.object(turn, "folder", lambda: self.root))
        self.enterContext(mock.patch.dict(os.environ))
        for name in (turn.MARK, "CI"):
            os.environ.pop(name, None)

    def start(self):
        child = self.enterContext(python(STEPS, str(self.root), stdin=subprocess.PIPE))
        self.addCleanup(child.kill)
        return child, child.stdout.readline().strip()  # in a venv, the process that python.exe started

    def test_the_second_waits_and_starts_when_the_first_is_killed(self):
        first, holder = self.start()
        self.assertEqual(first.stdout.readline(), "in\n")
        second, _ = self.start()
        self.assertRegex(second.stdout.readline(), rf"^Waiting for .* in .*tests, process {holder}, since .*--now")
        first.kill()
        self.assertRegex(second.stdout.readline(), r"^Waited \d+s$")
        self.assertEqual(second.stdout.readline(), "in\n")

    def test_a_command_of_many_steps_lets_the_one_that_waits_in(self):
        steps, _ = self.start()
        self.assertEqual(steps.stdout.readline(), "in\n")
        other, holder = self.start()
        self.assertIn("Waiting", other.stdout.readline())
        steps.stdin.write("\n")
        steps.stdin.flush()
        self.assertIn(f"process {holder},", steps.stdout.readline())
        self.assertIn("Waited", other.stdout.readline())
        self.assertEqual(other.stdout.readline(), "in\n")
        other.stdin.close()
        self.assertIn("Waited", steps.stdout.readline())
        self.assertEqual(steps.stdout.readline(), "in\n")

    def test_the_wait_has_an_end_and_now_and_ci_and_children_do_not_wait(self):
        output = self.enterContext(redirect_stdout(io.StringIO()))
        command = ["--", sys.executable, "-c", "import sys; sys.exit(7)"]
        with (self.root / "heavy.lock").open("a+b") as other, mock.patch.object(turn, "LIMIT", 0):
            self.assertTrue(turn.locked(other))
            with self.assertRaisesRegex(SystemExit, "Gave up after .* --now"):
                turn.main(command)
            for name in ("CI", turn.MARK):
                with mock.patch.dict(os.environ, {name: "1"}):
                    self.assertEqual(turn.main(command), 7)
            self.assertEqual(turn.main(["--now", *command]), 7)
        self.assertEqual(output.getvalue(), "")

    def test_the_output_is_only_that_of_the_command(self):
        first, _ = self.start()
        self.assertEqual(first.stdout.readline(), "in\n")
        code = "import pathlib, sys, turn; root = pathlib.Path(sys.argv.pop(1)); turn.folder = lambda: root; " \
               "sys.exit(turn.main())"
        env = {name: value for name, value in os.environ.items() if name not in ("CI", turn.MARK)}
        second = self.enterContext(subprocess.Popen(
            [sys.executable, "-c", code, str(self.root), "--", sys.executable, "-c", "print(5)"], cwd=TESTS,
            env={**env, "PYTHONPATH": str(TESTS.parent)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        self.addCleanup(second.kill)
        self.assertIn("Waiting", second.stderr.readline())
        first.kill()
        output, said = second.communicate(timeout=60)
        self.assertEqual((output, second.returncode), ("5\n", 0))
        self.assertIn("Waited", said)

    def test_a_command_runs_without_a_turn_where_the_lock_cannot_be_kept(self):
        with mock.patch.object(turn, "folder", side_effect=PermissionError("read-only home")), \
                mock.patch.object(sys, "stderr", io.StringIO()) as said:
            self.assertEqual(turn.main(["--", sys.executable, "-c", "import sys; sys.exit(7)"]), 7)
        self.assertIn("read-only home", said.getvalue())

    def test_a_command_runs_inside_a_turn_and_its_children_know(self):
        inside = f"import os, sys; sys.exit(int(os.environ['{turn.MARK}'] != sys.argv[1]))"
        self.assertEqual(turn.main(["--", sys.executable, "-c", inside, str(os.getpid())]), 0)
        self.assertNotIn(turn.MARK, os.environ)
        with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()) as said, \
                self.assertRaises(SystemExit):
            turn.main(["--", "no-program-has-this-name"])
        self.assertIn("cannot find", said.getvalue())


if __name__ == "__main__":
    unittest.main()
