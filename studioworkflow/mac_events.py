"""File change notices on macOS through FSEvents, so a saved script wakes the bridge without a scan."""

from __future__ import annotations

import ctypes
from functools import lru_cache
import os
from pathlib import Path
import threading

from .mac_windows import FRAMEWORKS, cf_string, core_foundation

LATENCY_SECONDS = 0.02
NO_DEFER = 0x2  # the first change after a pause is delivered at once
SINCE_NOW = 0xFFFFFFFFFFFFFFFF
CALLBACK = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                            ctypes.c_void_p, ctypes.c_void_p)
DRAIN = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


@lru_cache(maxsize=1)
def _services():
    lib = ctypes.CDLL(FRAMEWORKS + "CoreServices.framework/CoreServices")
    ref = ctypes.c_void_p
    lib.FSEventStreamCreate.argtypes = [ref, CALLBACK, ref, ref, ctypes.c_uint64, ctypes.c_double, ctypes.c_uint32]
    lib.FSEventStreamCreate.restype = ref
    lib.FSEventStreamSetDispatchQueue.argtypes, lib.FSEventStreamSetDispatchQueue.restype = [ref, ref], None
    lib.FSEventStreamStart.argtypes, lib.FSEventStreamStart.restype = [ref], ctypes.c_ubyte
    for name in ("FSEventStreamStop", "FSEventStreamInvalidate", "FSEventStreamRelease"):
        function = getattr(lib, name)
        function.argtypes, function.restype = [ref], None
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    system.dispatch_queue_create.argtypes, system.dispatch_queue_create.restype = [ctypes.c_char_p, ref], ref
    system.dispatch_release.argtypes, system.dispatch_release.restype = [ref], None
    system.dispatch_sync_f.argtypes, system.dispatch_sync_f.restype = [ref, ref, DRAIN], None
    return lib, system


class Stream:
    """One FSEvents stream over existing folders and everything below them."""

    def __init__(self, folders, changed):
        self._callback = CALLBACK(lambda *_: changed())  # kept alive until close
        self._stream = self._queue = None
        services, system = _services()
        foundation = core_foundation()
        texts = []
        try:
            for folder in folders:
                texts.append(cf_string(os.path.realpath(folder)))  # events only name real paths
            names = (ctypes.c_void_p * len(texts))(*texts)
            # kCFTypeArrayCallBacks retains the strings, so they can be released below.
            retain = ctypes.addressof(ctypes.c_char.in_dll(foundation, "kCFTypeArrayCallBacks"))
            paths = foundation.CFArrayCreate(None, names, len(texts), retain)
            if not paths:
                raise OSError("Cannot list the folders to watch")
            try:
                self._stream = services.FSEventStreamCreate(None, self._callback, None, paths, SINCE_NOW,
                                                            LATENCY_SECONDS, NO_DEFER)
            finally:
                foundation.CFRelease(paths)
        finally:
            for text in texts:
                foundation.CFRelease(text)
        if not self._stream:
            raise OSError("macOS refused the file change notices")
        self._queue = system.dispatch_queue_create(b"studioworkflow.files", None)
        services.FSEventStreamSetDispatchQueue(self._stream, self._queue)
        if not services.FSEventStreamStart(self._stream):
            self._release()
            raise OSError("macOS did not start the file change notices")

    def _release(self):
        services, system = _services()
        services.FSEventStreamInvalidate(self._stream)
        # Let a callback already running finish before its Python function can go away.
        system.dispatch_sync_f(self._queue, None, DRAIN(lambda _: None))
        services.FSEventStreamRelease(self._stream)
        system.dispatch_release(self._queue)
        self._stream = self._queue = None

    def close(self):
        if self._stream:
            _services()[0].FSEventStreamStop(self._stream)
            self._release()


def watch(folders, wake, stopped, *, settle=0.02, poll=1.0):
    """Set `wake` when something under the folders is written, until `stopped`. A folder created later is added."""
    stream, watched = None, []
    changed = threading.Event()
    try:
        while not stopped.is_set():
            present = [folder for folder in folders if Path(folder).is_dir()]
            if present != watched:
                if stream:
                    stream.close()
                stream, watched = Stream(present, changed.set) if present else None, present
                changed.set()  # nobody was told about what was written before this stream
            if changed.wait(poll):
                # Editors truncate and then write: let the second half land before the scan reads it.
                stopped.wait(settle)
                changed.clear()
                wake.set()
    finally:
        if stream:
            stream.close()
