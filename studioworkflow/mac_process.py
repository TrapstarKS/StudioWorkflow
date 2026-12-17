"""Single-PID identity lookup for macOS observer leases."""

import ctypes
import errno
from functools import lru_cache
import os
import sys


class _BSDInfo(ctypes.Structure):
    # Darwin sys/proc_info.h, struct proc_bsdinfo (arm64 and x86_64).
    _fields_ = [
        ("flags", ctypes.c_uint32), ("status", ctypes.c_uint32),
        ("xstatus", ctypes.c_uint32), ("pid", ctypes.c_uint32),
        ("parent_and_ids", ctypes.c_uint32 * 8),
        ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
        ("files_group_tty_nice", ctypes.c_uint32 * 6),
        ("seconds", ctypes.c_uint64), ("microseconds", ctypes.c_uint64),
    ]


@lru_cache(maxsize=1)
def _libproc():
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    lib.proc_pidinfo.restype = ctypes.c_int
    lib.proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    lib.proc_pidpath.restype = ctypes.c_int
    return lib


def process_identity(pid: int) -> tuple[str | None, float | None] | None:
    """None for an invalid/dead PID. An inaccessible live process keeps its lease."""
    if sys.platform != "darwin" or type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return None
    try:
        lib = _libproc()
        info = _BSDInfo()
        ctypes.set_errno(0)
        size = lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))  # PROC_PIDTBSDINFO
        if size == ctypes.sizeof(info):
            if info.pid != pid or info.status == 5:  # SZOMB
                return None
            started = info.seconds + info.microseconds / 1_000_000 if info.seconds else None
            path = ctypes.create_string_buffer(4096)
            ctypes.set_errno(0)
            if lib.proc_pidpath(pid, path, len(path)) > 0:
                return os.path.basename(os.fsdecode(path.value)) or None, started
            if ctypes.get_errno() == errno.ESRCH:
                return None
            return None, started
        if ctypes.get_errno() == errno.ESRCH:
            return None
    except (OSError, AttributeError):
        pass
    try:
        os.kill(pid, 0)  # Existence probe only.
    except ProcessLookupError:
        return None
    except OSError:
        pass
    return None, None
