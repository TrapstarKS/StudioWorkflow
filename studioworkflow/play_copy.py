"""The one file that every export of a live place becomes, so that the process of its last Play finds it again."""

import contextlib
import os
import time

from . import bridge


class PlaceCopy:
    """The place file of one live or last run. <key>-last.rbxl belongs to one run at a time, in every server of the
    workspace. A run that finds it taken plays its own export, in a process that ends with it."""

    def __init__(self, last, exported=None):
        self.last = last
        self.exported = exported
        self.held = None

    def _hold(self):
        path = self.last.parent.parent / f"play-{self.last.stem.removesuffix('-last')}.lock"
        if self.held is not None or bridge.is_link(path):
            return
        stream = None
        with contextlib.suppress(OSError):
            stream = path.open("a+b")
            bridge.lock_file(stream, blocking=False)
            self.held, stream = stream, None
        if stream is not None:
            stream.close()

    def _publish(self):
        """False when a run that exported later published first, or while someone reads the older copy on a system that
        then refuses to replace it."""
        try:
            with contextlib.suppress(FileNotFoundError):
                # A time ahead of the clock says nothing, and would keep every later export out.
                if self.exported.stat().st_mtime_ns < self.last.stat().st_mtime_ns <= time.time_ns():
                    return False
            os.replace(self.exported, self.last)
        except OSError:
            return False
        self.exported = None
        return True

    def settle(self, job):
        """On the thread of the job, before its Play."""
        self._hold()
        if self.exported is None:
            return
        if self.held is not None and self._publish():
            job.request["file"] = str(self.last)
        else:
            job.one_use_place = True  # no later Play has this file, so no warm process may wait for it

    def close(self, cancelled=False):
        """After the run, or when it never started."""
        if self.exported is not None and not cancelled:
            self._hold()
            if self.held is not None:
                self._publish()
        if self.exported is not None:
            with contextlib.suppress(OSError):
                self.exported.unlink(missing_ok=True)
            self.exported = None
        held, self.held = self.held, None
        if held is not None:
            held.close()
