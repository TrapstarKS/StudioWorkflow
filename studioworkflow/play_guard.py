"""Ends Play process groups when the server that started them dies, as a Windows job object does.

Runs alone as `python -I -S play_guard.py`. The server writes +PID and -PID lines. The kernel closes the pipe when
the server ends for any reason, and whatever is still listed is killed."""

import os
import signal
import sys


def watch(lines, kill):
    groups = set()
    for line in lines:
        sign, number = line[:1], line[1:].strip()
        if not number.isdigit() or int(number) <= 1:
            continue
        if sign == b"+":
            groups.add(int(number))
        elif sign == b"-":
            groups.discard(int(number))
    for group in sorted(groups):
        try:
            kill(group, signal.SIGKILL)
        except OSError:
            pass  # already gone


if __name__ == "__main__":
    watch(iter(sys.stdin.buffer.readline, b""), os.killpg)
