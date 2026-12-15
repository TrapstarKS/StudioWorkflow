"""Optional, source-free progress events for long-running CLI operations."""

from __future__ import annotations

import json
import sys
import threading
import time


def emit_progress(event):
    """stderr, because stdout carries only the command's final JSON result."""
    print(json.dumps({"event": "progress", **event}, ensure_ascii=False), file=sys.stderr, flush=True)


class Progress:
    """The heartbeat runs on its own thread so it keeps going during blocking OS calls."""

    def __init__(self, action, place, callback=None, interval=5):
        self.action, self.place, self.callback = action, place, callback
        self.interval = interval
        self.started = time.monotonic()
        self.fields = {"phase": "starting"}
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.thread = None

    def emit(self):
        if self.callback is not None:
            with self.lock:
                self.callback({"action": self.action, "place": self.place,
                               "elapsed_seconds": round(time.monotonic() - self.started, 1), **self.fields})

    def update(self, phase, **fields):
        with self.lock:
            self.fields = {"phase": phase, **fields}
            self.emit()

    def pulse(self):
        while not self.stopped.wait(self.interval):
            self.emit()

    def __enter__(self):
        if self.callback is not None:
            self.emit()
            self.thread = threading.Thread(target=self.pulse, daemon=True)
            self.thread.start()
        return self

    def __exit__(self, *_):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join()
