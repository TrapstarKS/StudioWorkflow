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


def _start_stamp(lib, pid: int) -> tuple[int, int] | None:
    info = _BSDInfo()
    ctypes.set_errno(0)
    size = lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))  # PROC_PIDTBSDINFO
    if size != ctypes.sizeof(info):
        if ctypes.get_errno() == errno.ESRCH:
            raise ProcessLookupError
        raise OSError("Incomplete process information")
    if info.pid != pid:
        return None
    if info.status == 5:  # SZOMB
        raise ProcessLookupError
    if not info.seconds or info.microseconds >= 1_000_000:
        return None
    return info.seconds, info.microseconds


def process_identity(pid: int) -> tuple[str | None, float | None] | None:
    """None for an invalid/dead PID. Unknown fields preserve leases without proving identity."""
    if sys.platform != "darwin" or type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return None
    try:
        lib = _libproc()
        stamp = _start_stamp(lib, pid)
        if stamp is None:
            return None, None
        path = ctypes.create_string_buffer(4096)
        ctypes.set_errno(0)
        length = lib.proc_pidpath(pid, path, len(path))
        if length <= 0 and ctypes.get_errno() == errno.ESRCH:
            return None
        # A PID can change owners during proc_pidpath. Compare the native timestamps.
        if _start_stamp(lib, pid) != stamp:
            return None, None
        name = os.path.basename(os.fsdecode(path.value)) if length > 0 else None
        return name or None, stamp[0] + stamp[1] / 1_000_000
    except ProcessLookupError:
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
