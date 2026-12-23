"""File change notices on macOS through FSEvents: which files were written, so that a save needs no scan."""

from __future__ import annotations

import ctypes
from functools import lru_cache
import os

from .mac_windows import FRAMEWORKS, cf_string, core_foundation

LATENCY_SECONDS = 0.005
NO_DEFER = 0x2  # the first change after a pause is delivered at once
WATCH_ROOT = 0x4
FILE_EVENTS = 0x10
# Events were dropped, the numbers started again, the folder itself moved, or a disk came or went below it.
LOST = 0x1 | 0x2 | 0x4 | 0x8 | 0x20 | 0x40 | 0x80
CREATED, REMOVED, RENAMED, IS_DIR = 0x100, 0x200, 0x800, 0x20000
MNT_LOCAL = 0x1000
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


def locate(folder):
    """The folder as macOS names it in a notice, without links and in the case of the disk, and which folder it is.
    (None, None) when it is absent."""
    import fcntl
    try:
        descriptor = os.open(folder, os.O_EVTONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None, None
    try:
        info = os.fstat(descriptor)
        path = os.fsdecode(fcntl.fcntl(descriptor, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        return path, (info.st_dev, info.st_ino)
    except OSError:
        return None, None
    finally:
        os.close(descriptor)


def disk(folder):
    """(kind, whether it is a disk of this Mac). Nobody tells this Mac what another computer writes on a network one."""
    system = _services()[1]
    try:
        statfs = system["statfs$INODE64"]  # Intel keeps the old layout under the plain name
    except AttributeError:
        statfs = system["statfs"]
    statfs.argtypes, statfs.restype = [ctypes.c_char_p, ctypes.c_void_p], ctypes.c_int
    found = ctypes.create_string_buffer(4096)  # struct statfs has 2168 bytes: f_flags at 64, f_fstypename at 72
    if statfs(os.fsencode(folder), found):
        return "", False
    return found.raw[72:88].split(b"\0", 1)[0].decode(), bool(int.from_bytes(found.raw[64:68], "little") & MNT_LOCAL)


class Stream:
    """One FSEvents stream over existing folders and everything below them. `notice` gets [(path, flags)], or None when
    they could not be read, on a thread of the system."""

    def __init__(self, folders, notice):
        def told(_stream, _info, count, paths, flags, _numbers):
            try:
                names = ctypes.cast(paths, ctypes.POINTER(ctypes.c_char_p))
                marks = ctypes.cast(flags, ctypes.POINTER(ctypes.c_uint32))
                events = [(os.fsdecode(names[i]).rstrip("/"), marks[i]) for i in range(count)]
            except Exception:
                events = None
            notice(events)

        self._callback = CALLBACK(told)  # kept alive until close
        self._stream = self._queue = None
        services, system = _services()
        foundation = core_foundation()
        texts = []
        try:
            for folder in folders:
                texts.append(cf_string(folder))
            names = (ctypes.c_void_p * len(texts))(*texts)
            # kCFTypeArrayCallBacks retains the strings, so they can be released below.
            retain = ctypes.addressof(ctypes.c_char.in_dll(foundation, "kCFTypeArrayCallBacks"))
            paths = foundation.CFArrayCreate(None, names, len(texts), retain)
            if not paths:
                raise OSError("Cannot list the folders to watch")
            try:
                self._stream = services.FSEventStreamCreate(None, self._callback, None, paths, SINCE_NOW,
                                                            LATENCY_SECONDS, NO_DEFER | WATCH_ROOT | FILE_EVENTS)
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
