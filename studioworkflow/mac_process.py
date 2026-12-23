"""macOS process facts from libproc and sysctl: identity, loopback sockets, launch arguments and memory.

Nothing here starts a program or needs a permission. Other users' processes answer less, never wrongly."""

import ctypes
import errno
from functools import lru_cache
import os
import struct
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


# Same header, same values on arm64 and x86_64. Offsets are within struct socket_fdinfo.
FD_ENTRY = struct.Struct("=iI")  # proc_fd, proc_fdtype
FD_SOCKET = 2
SOCKET_INFO_BYTES = 792
FAMILY, KIND, REMOTE_PORT, LOCAL_PORT = 184, 256, 264, 268
VERSION, REMOTE_ADDRESS, LOCAL_ADDRESS, TCP_STATE = 288, 296, 312, 344
KIND_TCP = 2
LISTENING = 1
TASK_INFO_BYTES = 96
SHORT_INFO_BYTES, OWNER = 64, 36  # struct proc_bsdshortinfo and its pbsi_uid
MAX_FDS = 65536
MAX_ARGUMENTS = 1024 * 1024
STUDIO = "RobloxStudio"


@lru_cache(maxsize=1)
def _libproc():
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    lib.proc_pidinfo.restype = ctypes.c_int
    lib.proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    lib.proc_pidpath.restype = ctypes.c_int
    lib.proc_pidfdinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
    lib.proc_pidfdinfo.restype = ctypes.c_int
    lib.proc_listallpids.argtypes = (ctypes.c_void_p, ctypes.c_int)
    lib.proc_listallpids.restype = ctypes.c_int
    return lib


@lru_cache(maxsize=1)
def _libc():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.sysctl.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                           ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t)
    lib.sysctl.restype = ctypes.c_int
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


def _kernel_name(lib, pid):
    """The name a process started with. Its file can be gone, as when Studio updates itself while another is open."""
    info = _BSDInfo()
    if (lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info)
            or info.pid != pid):
        return None
    return os.fsdecode(info.name) or None


def process_identity(pid: int) -> tuple[str | None, float | None] | None:
    """None for an invalid/dead PID. Unknown fields preserve leases without proving identity."""
    if sys.platform != "darwin" or type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return None
    try:
        lib = _libproc()
        stamp = _start_stamp(lib, pid)
        if stamp is None:
            return None, None
        # proc_pidpath also answers ESRCH for a live process whose file cannot be found. Only the start time tells.
        path = ctypes.create_string_buffer(4096)
        length = lib.proc_pidpath(pid, path, len(path))
        name = os.path.basename(os.fsdecode(path.value)) if length > 0 else _kernel_name(lib, pid)
        # A PID can change owners during proc_pidpath. Compare the native timestamps.
        if _start_stamp(lib, pid) != stamp:
            return None, None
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


def pids():
    """Every process ID on this Mac."""
    lib = _libproc()
    count = lib.proc_listallpids(None, 0)
    for _ in range(4):
        if count <= 0:
            break
        room = count + 64  # processes can start between the two calls
        buffer = (ctypes.c_int * room)()
        count = lib.proc_listallpids(buffer, ctypes.sizeof(buffer))
        if 0 < count < room:
            return [pid for pid in buffer[:count] if pid > 0]
    raise OSError(ctypes.get_errno(), "Could not list the running processes")


def _name(lib, pid):
    path = ctypes.create_string_buffer(4096)
    ctypes.set_errno(0)
    if lib.proc_pidpath(pid, path, len(path)) > 0:
        return os.path.basename(os.fsdecode(path.value))
    if ctypes.get_errno() == errno.EPERM:  # only a sandbox refuses this, and then no name here means anything
        raise PermissionError(errno.EPERM, "macOS does not let this program see the other processes")
    return _kernel_name(lib, pid)


def owner(pid):
    """The user ID a process runs as, or None. macOS tells it for the processes of other users too."""
    info = ctypes.create_string_buffer(SHORT_INFO_BYTES)
    if _libproc().proc_pidinfo(pid, 13, 0, info, SHORT_INFO_BYTES) != SHORT_INFO_BYTES:  # PROC_PIDT_SHORTBSDINFO
        return None
    return struct.unpack_from("=I", info.raw, OWNER)[0]


def named_pids(name):
    """Processes whose executable file has exactly this name, except those known to belong to another user."""
    lib = _libproc()
    return [pid for pid in pids() if _name(lib, pid) == name and owner(pid) in (os.getuid(), None)]


def studio_pids():
    return named_pids(STUDIO)


def studio_updating():
    """Whether Studio's installer runs. It closes Studio, replaces it and opens it again."""
    return bool(named_pids(STUDIO + "Installer"))


def _loopback(version, raw):
    # An IPv4 address sits in the last 4 of the 16 bytes. A socket on every interface counts.
    if version & 1:
        return raw[12:] in (bytes(4), b"\x7f\0\0\1")
    return raw in (bytes(16), bytes(15) + b"\1", bytes(10) + b"\xff\xff\x7f\0\0\1")


def loopback_rows(pid):
    """(local port, remote port, listening) of the loopback TCP sockets one process has open."""
    lib = _libproc()
    entries = b""
    size = lib.proc_pidinfo(pid, 1, 0, None, 0)  # PROC_PIDLISTFDS
    for _ in range(4):
        if not 0 < size <= MAX_FDS * FD_ENTRY.size:
            return
        room = size + 32 * FD_ENTRY.size
        buffer = ctypes.create_string_buffer(room)
        size = lib.proc_pidinfo(pid, 1, 0, buffer, room)
        if 0 < size < room:
            entries = buffer.raw[:size - size % FD_ENTRY.size]
            break
    info = ctypes.create_string_buffer(SOCKET_INFO_BYTES)
    for descriptor, kind in FD_ENTRY.iter_unpack(entries):
        if kind != FD_SOCKET:
            continue
        # PROC_PIDFDSOCKETINFO. A descriptor closed meanwhile answers with another size.
        if lib.proc_pidfdinfo(pid, descriptor, 3, info, SOCKET_INFO_BYTES) != SOCKET_INFO_BYTES:
            continue
        data = info.raw
        family, = struct.unpack_from("=i", data, FAMILY)
        kind, = struct.unpack_from("=i", data, KIND)
        if kind != KIND_TCP or family not in (2, 30):  # AF_INET, AF_INET6
            continue
        version = data[VERSION]
        state, = struct.unpack_from("=i", data, TCP_STATE)
        remote = data[REMOTE_ADDRESS:REMOTE_ADDRESS + 16]
        if not _loopback(version, data[LOCAL_ADDRESS:LOCAL_ADDRESS + 16]) or not _loopback(version, remote):
            continue
        # The ports keep network byte order inside a C int.
        yield (struct.unpack_from("!H", data, LOCAL_PORT)[0], struct.unpack_from("!H", data, REMOTE_PORT)[0],
               state == LISTENING)


def studio_connection(port, server_port):
    """PIDs of the Studio processes that hold the client end of this loopback connection."""
    return {pid for pid in studio_pids()
            if any(row[:2] == (port, server_port) for row in loopback_rows(pid))}


def listener(port):
    """(pid, name) of a process listening on this loopback port, or None. Another user's stays unknown."""
    lib = _libproc()
    for pid in pids():
        if any(local == port and listening for local, _, listening in loopback_rows(pid)):
            return pid, _name(lib, pid)
    return None


def command_line(pid):
    """Launch arguments of one of this user's processes, joined by spaces. "" when unreadable.

    The kernel returns the environment after the arguments: it is cut off here and never leaves."""
    name = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(MAX_ARGUMENTS)
    buffer = ctypes.create_string_buffer(size.value)
    if _libc().sysctl(name, 3, buffer, ctypes.byref(size), None, 0) or size.value <= 4:
        return ""
    data = buffer.raw[:min(size.value, len(buffer))]
    count, = struct.unpack_from("=i", data)
    path_end = data.find(b"\0", 4)
    if path_end < 0 or not 0 < count <= 4096:
        return ""
    start = path_end
    while start < len(data) and data[start] == 0:
        start += 1
    return b" ".join(data[start:].split(b"\0", count)[:count]).decode("utf-8", "replace")


def resident_bytes(pid):
    """Memory in use by a process, or None."""
    info = ctypes.create_string_buffer(TASK_INFO_BYTES)
    if _libproc().proc_pidinfo(pid, 4, 0, info, TASK_INFO_BYTES) != TASK_INFO_BYTES:  # PROC_PIDTASKINFO
        return None
    return struct.unpack_from("=Q", info.raw, 8)[0]
