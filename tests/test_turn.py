"""What the heavy commands of tests/ leave to the rest of the computer. Only children change their priority."""

import io
import os
from pathlib import Path
import runpy
import subprocess
import sys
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
    env = {name: value for name, value in os.environ.items() if name != "CI"} | options.pop("env", {})
    return subprocess.Popen([sys.executable, "-c", code, *arguments], cwd=TESTS, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", **options)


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


if __name__ == "__main__":
    unittest.main()
