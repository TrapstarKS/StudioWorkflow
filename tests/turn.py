"""How run.py, edit_cycle.py and local_ci.py leave the computer usable meanwhile. See CONTRIBUTING.md."""

import os
import subprocess


def lower_priority():
    """For this process and what it starts from now on. A priority that somebody chose stays."""
    if os.environ.get("CI"):
        return
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32")
        process = ctypes.c_void_p(kernel.GetCurrentProcess())
        if kernel.GetPriorityClass(process) == subprocess.NORMAL_PRIORITY_CLASS:
            kernel.SetPriorityClass(process, subprocess.BELOW_NORMAL_PRIORITY_CLASS)
    elif os.nice(0) == 0:
        os.nice(10)
