"""Loopback allocation and bounded diagnostics shared by serve, run and update."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import random
import re
import socket
import stat
import subprocess
import sys
import time

from .bridge import atomic_write, is_link, lock_file
from .config import CONFIG_NAME, read_config


def _dynamic_range():
    try:
        netsh = Path(os.environ["SystemRoot"]) / "System32/netsh.exe"
        if not netsh.is_absolute() or netsh.drive.startswith("\\\\"):
            raise ValueError("Unsafe system directory")
        result = subprocess.run([str(netsh), "int", "ipv4", "show", "dynamicport", "tcp"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=2,
                                creationflags=0x08000000, check=True)
        start, size = map(int, re.findall(rb":[ \t]*(\d{1,5})[ \t]*\r?$", result.stdout, re.M))
        if 0 < start < start + size <= 65536:
            return range(start, start + size)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    return range(49152, 65536)


def probe(port):
    with socket.socket() as v4:
        if os.name == "nt":
            v4.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            v4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        v4.bind(("127.0.0.1", port))
        v4.listen(1)
        if not socket.has_ipv6:
            return
        try:
            with socket.socket(socket.AF_INET6) as v6:
                v6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                if os.name == "nt":
                    v6.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    v6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                v6.bind(("::1", port))
                v6.listen(1)
        except OSError as error:
            if error.errno not in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT):
                raise


def windows_port(excluded):
    dynamic = _dynamic_range()
    candidates = [port for port in range(20000, 40001) if port not in dynamic and port not in excluded]
    if not candidates:
        candidates = [port for port in range(1024, 49152) if port not in dynamic and port not in excluded]
    for port in random.SystemRandom().sample(candidates, min(128, len(candidates))):
        try:
            probe(port)
        except OSError:
            continue
        return port
    raise ValueError("No free loopback port found outside the Windows dynamic range. Run init --port N.")


def _process_name(pid):
    import ctypes
    from ctypes import wintypes as w

    api = ctypes.WinDLL("kernel32")
    api.OpenProcess.restype = w.HANDLE
    handle = api.OpenProcess(0x1000, False, w.DWORD(pid))
    if handle:
        try:
            size = w.DWORD(32768)
            path = ctypes.create_unicode_buffer(size.value)
            if api.QueryFullProcessImageNameW(w.HANDLE(handle), 0, path, ctypes.byref(size)):
                name = Path(path.value).name
                if re.fullmatch(r"[\w .()-]{1,128}", name):
                    return name
        finally:
            api.CloseHandle(w.HANDLE(handle))


def _loopback_rows():
    """(local port, remote port, pid) of loopback TCP sockets. A listener on every interface counts."""
    import ctypes
    from ctypes import wintypes as w

    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    # Offsets of the local address, local port, remote address, remote port in MIB_TCP(6)ROW_OWNER_PID.
    for family, stride, width, offsets, own in (
            (socket.AF_INET, 24, 4, (4, 8, 12, 16), b"\x7f\0\0\1"),
            (socket.AF_INET6, 56, 16, (0, 20, 24, 44), bytes(15) + b"\1")):
        size = w.DWORD(4096)
        for _ in range(4):
            if not 4 <= size.value <= 4_194_304:
                break
            buf = ctypes.create_string_buffer(size.value)
            result = table(buf, ctypes.byref(size), False, family, 5, 0)  # TCP_TABLE_OWNER_PID_ALL
            if result == 122:
                continue
            if result:
                break
            count = min(w.DWORD.from_buffer(buf).value, (len(buf) - 4) // stride)
            data = buf.raw
            for row in range(4, 4 + count * stride, stride):
                local, local_port, remote, remote_port = (row + offset for offset in offsets)
                if (data[local:local + width] not in (bytes(width), own)
                        or data[remote:remote + width] not in (bytes(width), own)):
                    continue
                yield (int.from_bytes(data[local_port:local_port + 2], "big"),
                       int.from_bytes(data[remote_port:remote_port + 2], "big"),
                       int.from_bytes(data[row + stride - 4:row + stride], "little"))
            break


def _mac():
    return os.name != "nt" and sys.platform == "darwin"


def _owner(port):
    if _mac():
        from . import mac_process
        try:
            pid, name = mac_process.listener(port) or (None, None)
        except (OSError, ValueError, AttributeError):
            return {}
        return {"pid": pid, "name": name} if pid else {}
    if os.name != "nt":
        return {}
    try:
        for local, _, pid in _loopback_rows():
            if local == port and pid:
                return {"pid": pid, "name": _process_name(pid)}
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def studio_client(port, server_port):
    """(pid, creation time, exe name) of the Studio process behind an open loopback request, or None.

    Call it while the request is being answered: the row disappears with the connection."""
    mac = _mac()
    if os.name != "nt" and not mac:
        return None
    from .mcp import process_identity
    try:
        if mac:
            from . import mac_process
            found = mac_process.studio_connection(port, server_port)
        else:
            found = {pid for local, remote, pid in _loopback_rows() if (local, remote) == (port, server_port) and pid}
        if len(found) != 1:
            return None
        pid, = found
        identity = process_identity(pid)
    except (OSError, ValueError, AttributeError):
        return None
    image = "robloxstudio" if mac else "robloxstudiobeta.exe"
    if not identity or not identity[0] or not identity[1] or identity[0].casefold() != image:
        return None
    return pid, identity[1], identity[0]


def _report(port, number, at):
    return {"code": "bridge_bind_failed", "port": port, "errno": number, "at": at,
            "action": "Free the configured port or run init --port N with an unused port, then update.",
            "error": f"Cannot bind loopback port {port} (OS error {number}).", "retryable": False}


def record_failure(workspace, error):
    number = getattr(error, "winerror", None) or error.errno
    if number not in (10013, 10048, errno.EACCES, errno.EADDRINUSE):
        return None
    report = _report(workspace.config["port"], number, time.time())
    try:
        path = workspace.state / "bridge_bind_failed.json"
        if not is_link(path) and (not path.exists() or path.stat().st_nlink == 1):
            atomic_write(path, json.dumps(dict(report, pid=os.getpid(),
                                               installation_id=workspace.config["installation_id"])))
    except OSError:
        pass
    return report


def bind_failure(workspace, *, pid=None, since=0):
    path = workspace.state / "bridge_bind_failed.json"
    try:
        if is_link(path) or not path.is_file() or path.stat().st_nlink != 1:
            return None
        with path.open("rb") as stream:
            data = json.loads(stream.read(4097))
        if (not isinstance(data, dict) or not workspace.config.get("installation_id")
                or data.get("installation_id") != workspace.config["installation_id"]
                or data.get("port") != workspace.config.get("port") or type(data.get("port")) is not int
                or type(data.get("at")) not in (float, int) or not since <= data["at"] <= time.time() + 1
                or type(data.get("errno")) is not int or not 0 < data["errno"] <= 65535
                or pid is not None and data.get("pid") != pid):
            return None
        report = _report(data["port"], data["errno"], data["at"])
        if pid is None:
            report["owner"] = _owner(data["port"])
        return report
    except (OSError, ValueError, RecursionError):
        return None


def _file_identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Expected a private regular workspace file")
    common = info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size
    return common, info.st_ctime_ns, getattr(info, "st_birthtime_ns", None)


def _matches_descriptor(path_identity, descriptor_identity):
    if os.name != "nt":
        return path_identity == descriptor_identity
    # Windows lstat and fstat can report different kinds of ctime. Keep it within each source.
    path_key, _, path_created = path_identity
    descriptor_key, _, descriptor_created = descriptor_identity
    return path_key == descriptor_key and (
        path_created is None or descriptor_created is None or path_created == descriptor_created
    )


def bridge_locked(workspace):
    path = workspace.state / "bridge.lock"
    if is_link(workspace.state) or is_link(path):
        return False
    try:
        identity = _file_identity(path.lstat())
        with path.open("r+b") as lock:
            opened = _file_identity(os.fstat(lock.fileno()))
            if not _matches_descriptor(identity, opened):
                return False
            try:
                lock_file(lock, blocking=False)
            except BlockingIOError as error:
                # On Windows the nonblocking adapter also wraps unrelated OS errors.
                cause = error.__cause__ or error
                if cause.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    return False
                return (_file_identity(os.fstat(lock.fileno())) == opened
                        and _file_identity(path.lstat()) == identity)
    except FileNotFoundError:
        pass
    return False


def health_owner(workspace, port):
    """Identify one held workspace lock and its configured endpoint across the entire request."""
    try:
        root, state = workspace.root, workspace.state
        if (state != root / ".studio-workflow" or is_link(state) or root.resolve() != root
                or type(workspace.config.get("port")) is not int or workspace.config["port"] != port):
            return None
        lock = state / "bridge.lock"
        config = root / CONFIG_NAME
        lock_id = _file_identity(lock.lstat())
        config_id = _file_identity(config.lstat())
        current = read_config(root)
        identity = current["installation_id"]
        if (current["port"] != port or workspace.config.get("installation_id") != identity
                or bridge_locked(workspace) is not True or lock_id != _file_identity(lock.lstat())
                or config_id != _file_identity(config.lstat()) or workspace.config.get("port") != port
                or workspace.config.get("installation_id") != identity
                or workspace.state != state or workspace.root != root or is_link(state)):
            return None
        return state, identity, config_id, lock_id
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError):
        return None


def health_key(state):
    path = state / "key"
    info = path.lstat()
    identity = _file_identity(info)
    if is_link(state) or not 0 < info.st_size <= 1026:
        raise ValueError("Invalid workspace key file")
    with path.open("rb") as stream:
        opened = _file_identity(os.fstat(stream.fileno()))
        if not _matches_descriptor(identity, opened):
            raise ValueError("Workspace key changed")
        data = stream.read(1027)
        if _file_identity(os.fstat(stream.fileno())) != opened:
            raise ValueError("Workspace key changed")
    key = data.decode("ascii").strip()
    if (not 0 < len(key) <= 1024 or not key.isprintable() or len(data) != info.st_size
            or _file_identity(path.lstat()) != identity):
        raise ValueError("Invalid workspace key")
    return key


def preflight(workspace):
    if bridge_locked(workspace):
        return None
    try:
        probe(workspace.config["port"])
    except OSError as error:
        if bridge_locked(workspace):
            return None
        report = record_failure(workspace, error)
        if report:
            report["owner"] = _owner(report["port"])
            return report
        raise
