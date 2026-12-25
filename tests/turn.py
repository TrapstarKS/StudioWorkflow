"""How run.py, edit_cycle.py and local_ci.py leave the computer usable meanwhile. See CONTRIBUTING.md.

    python tests/turn.py -- COMMAND      any other heavy command, in its turn and below normal priority
"""

import argparse
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LIMIT = 1800  # seconds of waiting. One step of a release can take ten minutes.
MARK = "HEAVY_TURN"  # says to children that they are part of a turn. local_ci.py drops SW_* and STUDIOWORKFLOW_*.
NOW = "neither wait for another heavy command on this computer nor make one wait"
waited = 0.0  # seconds, in this process


class Now(argparse.Action):
    """The option of a command that takes several turns."""

    def __init__(self, *arguments, **options):
        super().__init__(*arguments, nargs=0, help=NOW, **options)

    def __call__(self, *_):
        os.environ[MARK] = "now"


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


def folder():
    """The same for every checkout. Windows also finds it when a host redirects the home folder."""
    from studioworkflow import supervisor
    return supervisor._private_dir()


def locked(stream):
    """Takes the lock if it is free. The system frees it when the file closes or the process ends in any way."""
    from studioworkflow.bridge import lock_file
    try:
        lock_file(stream, blocking=False)
        return True
    except BlockingIOError:
        return False


def say(text):
    """Not to the output, which may be the result of the command."""
    print(text, file=sys.stderr, flush=True)


@contextmanager
def hold():
    """One heavy command of this user at a time. Raises TimeoutError after LIMIT."""
    global waited
    if os.environ.get(MARK) or os.environ.get("CI"):
        yield
        return
    began, told = time.monotonic(), False
    try:
        place = folder()
        # Only byte 0 of the file is locked. Who holds the turn is written after it.
        lock, door = (place / "heavy.lock").open("a+b"), (place / "heavy-next.lock").open("a+b")
    except (OSError, RuntimeError, ValueError) as error:  # such as a home folder that a sandbox keeps read-only
        say(f"No turn among the heavy commands of this computer: {error}")
        lock = None
    if lock is None:
        yield
        return
    with lock:
        # Whoever is next keeps the door, or a command of many steps would take every turn before the others look.
        with door:
            for stream in (door, lock):
                while not locked(stream):
                    lock.seek(1)
                    who = lock.read().decode("utf-8", "replace")  # empty for a moment between two turns
                    if time.monotonic() - began >= LIMIT:
                        raise TimeoutError(f"Gave up after {LIMIT // 60} minutes behind another heavy command: {who}. "
                                           "Run this again later, or with --now to run beside it")
                    if who and not told:
                        told = True
                        say(f"Waiting for another heavy command: {who}. --now does not wait")
                    time.sleep(0.5)
            lock.truncate(0)
            lock.write(f" {textwrap.shorten(subprocess.list2cmdline(sys.argv), 150)} in {os.getcwd()}, "
                       f"process {os.getpid()}, since {time.strftime('%H:%M')}".encode("utf-8", "replace"))
            lock.flush()
        if told:
            say(f"Waited {time.monotonic() - began:.0f}s")
        waited += time.monotonic() - began
        os.environ[MARK] = str(os.getpid())
        try:
            yield
        finally:
            os.environ.pop(MARK, None)
            with suppress(OSError):
                lock.truncate(0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--now", action=Now)
    parser.add_argument("command", nargs="+", metavar="COMMAND")
    args = parser.parse_args(argv)
    program = shutil.which(args.command[0]) or parser.error(f"cannot find {args.command[0]}")
    try:
        with hold():
            return subprocess.run([program, *args.command[1:]]).returncode
    except TimeoutError as error:
        raise SystemExit(str(error))


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(errors="backslashreplace")  # a command line may have what this console cannot print
    lower_priority()
    sys.exit(main())
