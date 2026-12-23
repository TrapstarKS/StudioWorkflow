"""Repair only the effective, user-local Play copy from a verified package."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile

from . import binaries, linux, mac_process, prebuilt
from .bridge import is_link, lock_file
from .bridge_ports import _file_identity, _matches_descriptor
from .bridge_recovery import windows_pids


class InUse(RuntimeError):
    pass


class RollbackFailed(RuntimeError):
    def __init__(self, path):
        self.backup = str(path)
        super().__init__("Workspace Play changed during repair. Inspect the backup before retrying.")


def _plain(path):
    info = prebuilt._stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= prebuilt.MEMBER_LIMIT:
        raise ValueError("Unexpected Play binary")
    return info


def _reader(path, exclusive):
    if os.name != "nt":
        return path.open("rb")
    import ctypes
    from ctypes import wintypes
    import msvcrt

    # Deny writers and renames. Before a swap also deny new readers, including Play launches.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    handle = open_file(str(path), 0x80000000, 0 if exclusive else 1, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    return os.fdopen(fd, "rb")


def _verify(*files, replacing=False):
    """Hold all files across the process snapshot and subsequent uncached reads."""
    with ExitStack() as stack:
        handles = []
        for path, original, expected in files:
            identity = _file_identity(original)
            if _file_identity(_plain(path)) != identity:
                raise ValueError("Play file changed")
            stream = stack.enter_context(_reader(path, replacing))
            opened = _file_identity(os.fstat(stream.fileno()))
            if not _matches_descriptor(identity, opened):
                raise ValueError("Play file changed at open")
            handles.append((stream, opened, original.st_size, expected))
        if replacing:
            _idle()
        for stream, _, remaining, expected in handles:
            digest = hashlib.sha256()
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("Truncated Play file")
                digest.update(chunk)
                remaining -= len(chunk)
            if digest.hexdigest() != expected:
                raise ValueError("Play file hash mismatch")
        for stream, opened, _, _ in handles:
            if _file_identity(os.fstat(stream.fileno())) != opened:
                raise ValueError("Play file changed during verification")
    # Windows requires closing the handles before replace.
    for path, original, _ in files:
        if _file_identity(_plain(path)) != _file_identity(original):
            raise ValueError("Play file changed after verification")


def _discard(path, original, expected, *required):
    _verify(*required, (path, original, expected))
    path.unlink()


def _copy(path, folder, suffix, expected):
    _plain(path)
    with tempfile.NamedTemporaryFile(dir=folder, prefix="play_test-", suffix=suffix, delete=False) as dest:
        target = Path(dest.name)
        created = os.fstat(dest.fileno())
        with path.open("rb") as source:
            actual = prebuilt._copy(source, dest, prebuilt.MEMBER_LIMIT)
        dest.flush()
        os.fsync(dest.fileno())
        if os.name != "nt":
            os.fchmod(dest.fileno(), 0o755)
    # Only a finished copy with known identity and contents may be discarded.
    saved = _plain(target)
    if not os.path.samestat(created, saved):
        raise ValueError("Play copy changed during staging")
    if actual != expected:
        _discard(target, saved, actual)
        raise ValueError("Play copy hash mismatch")
    return target, saved


def _idle():
    if os.name != "nt" and sys.platform not in ("darwin", "linux"):
        raise ValueError("Automatic repair cannot list the processes of this system")
    try:
        if sys.platform == "darwin":
            pids = set(mac_process.named_pids("play_test"))
        elif sys.platform == "linux":
            pids = linux.named_pids("play_test")
        else:
            pids = windows_pids("play_test.exe")
        if not isinstance(pids, set):
            raise InUse("Cannot verify Play process state")
        if pids:
            raise InUse("A Play process is active")
    except (OSError, AttributeError, ImportError):
        raise InUse("Cannot verify Play process state") from None


@contextmanager
def replace_play(root, row, source, expected):
    from .playtest import workspace_binary
    target = workspace_binary(root)
    lock = target.with_name("play_test.update.lock")
    if (str(target) != row.get("path") or target.name != binaries.file_name("play_test") or target.drive.startswith("\\\\")
            or target.resolve(strict=True) != target
            or any(is_link(folder) for folder in target.parents) or is_link(lock)
            or lock.exists() and (not lock.is_file() or lock.stat().st_nlink != 1)):
        raise ValueError("Unsafe workspace Play destination")
    with lock.open("a+b") as stream:
        lock_file(stream, blocking=False)
        before = _plain(target)
        previous = row["sha256"]
        if previous == expected:
            _verify((target, before, expected))
            yield []
            _verify((target, before, expected))
            return
        _idle()
        with ExitStack() as cleanup:
            temporary, staged = _copy(source, target.parent, ".tmp", expected)
            cleanup.callback(_discard, temporary, staged, expected)
            if temporary.parent != target.parent:
                raise ValueError("Wrong staging folder")
            backup, saved = _copy(target, target.parent, ".bak", previous)
            # A changed destination can leave the backup as the only original copy.
            cleanup.callback(_discard, backup, saved, previous, (target, before, previous))
            if os.path.samestat(staged, saved):
                raise ValueError("Unexpected backup identity")
            _verify((temporary, staged, expected), (backup, saved, previous), (target, before, previous),
                    replacing=True)
            os.replace(temporary, target)
            cleanup.pop_all()
            confirmed = False
            installed = None
            try:
                # Rename may change ctime. Pin the destination's full stamp after the move.
                current = _plain(target)
                if (not os.path.samestat(current, staged) or current.st_size != staged.st_size
                        or current.st_mtime_ns != staged.st_mtime_ns):
                    raise ValueError("Replaced copy did not verify")
                installed = current
                _verify((target, installed, expected))
                yield [{"from": str(target), "backup": str(backup), "sha256": expected,
                        "previous_sha256": previous}]
                confirmed = True
            finally:
                if installed is None:
                    raise RollbackFailed(backup) from None
                try:
                    _verify((backup, saved, previous), (target, installed, expected), replacing=not confirmed)
                    if not confirmed:
                        os.replace(backup, target)
                except (ValueError, OSError, RuntimeError):
                    raise RollbackFailed(backup) from None
