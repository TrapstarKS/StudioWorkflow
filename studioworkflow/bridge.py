#!/usr/bin/env python3
"""Exact Studio source files, local search and conflict-checked script updates."""

from __future__ import annotations

from collections import deque
from contextlib import closing, contextmanager, suppress
import base64
import binascii
import bisect
import errno
import functools
import hashlib
import hmac
from itertools import chain, islice
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import select
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from urllib.parse import parse_qs, urlparse

from . import bridge_files, bridge_instances, sync_requires
from .bridge_live import FolderWatch, LiveSync, ROUTES, SaveClock
from .turns import yield_turns
from .websocket_wakeup import Wakeups
from .config import read_config
from .config import RESERVED_NAMES

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None


PROJECT = Path.cwd()
MAX_BODY = 768 * 1024
REFUSED_BODY_SECONDS = 1.0  # time a refused request gets to send the body it announced
OPERATION_CHUNK_CHARACTERS = 32000
MAINTENANCE_BATCH_SIZE = 16
INHERITED_BATCH = 40  # files per scan, ten times that while no Studio waits for a save
REQUIRE_SCAN_CHARACTERS = 2_000_000  # a larger source is not searched for requires
SNAPSHOT_WRITERS = 8
OPERATION_TIMEOUT_SECONDS = 30
HANDOFF_RETRY_SECONDS = 2
RECOVERY_INTERVAL = 5
RECOVERY_MIN_INTERVAL = 0.25
RECOVERY_EXTRA_TICKS = 8
MAX_RECORD_BYTES = 16_000_000
MAX_RECORD_CHUNKS = 100
RECORD_CHUNK_BYTES = 200_000
MAX_OPERATION_CHUNKS = 1000
MAX_PACKAGE_CHUNKS = 64
PACKAGE_CHUNK_CHARACTERS = 600_000
PACKAGE_EXPORT_TIMEOUT_SECONDS = 120
CLIENT_RETRY_SECONDS, CLIENT_RETRY_LIMIT_SECONDS = 1, 60  # looking up the Studio process behind a session
# Refusals that prove Studio wrote nothing and that a later attempt can clear.
RETRYABLE_REJECTIONS = ("play_mode", "snapshot_incomplete", "session_changed", "transfer_interrupted",
                        "transport_interrupted", "outbound_paused", "dependency_failed")
OPERATION_BATCH, OPERATION_BATCH_BYTES = 16, 600_000  # operations in one heartbeat, and their serialized size


class WorkspaceUnavailable(ValueError):
    """A temporary delivery gate, not a source conflict."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class ApplyConflict(ValueError):

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class _RecordTooLarge(ValueError):
    """The serialized script record exceeds the bridge limit."""


class DeliveryNeedsSync(Exception):
    """Handing out a queued operation or export must commit durably; receive() retries."""


class IndexBusy(sqlite3.OperationalError):
    """Another process holds the index write lock; nothing of the request was recorded."""


def index_busy(error):
    code = getattr(error, "sqlite_errorcode", 0) or 0
    return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or str(error) == "database is locked"


FAILURE_PHASES = ("serve", "maintenance", "checkpoint", "request")


def report_failure(phase, error):
    """One line for serve.log about an error of the bridge. The supervisor lets only this shape through, so it has no
    message: that can hold a path, a source or a key."""
    package = Path(__file__).parent
    file, line, trace = "bridge.py", 0, error.__traceback__
    while trace is not None:
        module = Path(trace.tb_frame.f_code.co_filename)
        if module.parent == package:
            file, line = module.name, trace.tb_lineno
        trace = trace.tb_next
    codes = (getattr(error, name, None) for name in ("sqlite_errorname", "winerror", "errno"))
    failure = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "phase": phase, "file": file, "line": line,
               "type": type(error).__name__, "code": next((code for code in codes if code), None)}
    with suppress(OSError, ValueError, AttributeError):  # nobody reads it, or there is no output
        if sys.stderr.isatty():
            sys.stderr.write(f"{phase}: {error}\n")
        sys.stderr.write(json.dumps({"failure": failure}) + "\n")  # one write: other threads report too
        sys.stderr.flush()


def closed_marker(state, place):
    """Written by studio-close once the place has verifiably left Studio."""
    return state / f"studio-closed-{place}"


def closed_after(state, place, heartbeat):
    path = closed_marker(state, place)
    try:
        if not heartbeat or is_link(path) or not path.is_file() or path.stat().st_nlink != 1:
            return False
        with path.open("rb") as stream:
            raw = stream.read(65)
        return len(raw) <= 64 and heartbeat <= float(raw) <= time.time()
    except (OSError, ValueError):
        return False


MISSING_SCRIPT = ("Script missing or unbased. For a file that has no script in the place yet use apply with create=true "
                  "and paths (CLI: call apply). For an unbased file use rebase")
UNSAVED_EDIT = ("Studio took this edit and was closed without saving the place, which now has an older text. The file keeps "
                "the edit: apply sends it again, and rebase with keep=studio takes the text of the place")
HELD_FIRST = "Checkout took this file before it was sent"


def _span(seconds):
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= 2 * size:
            return f"{int(seconds // size)} {unit}"
    return f"{int(seconds)} s"


def source_diagnostic(base, local, studio, *, identity_changed=False):
    """Compare content to the recorded edit base; identity alone cannot date it."""
    if None in (base, local, studio):
        direction = "unknown"
        detail = "A source version is missing; inspect Studio and the local file before continuing"
    elif local == studio:
        direction = "same_source"
        detail = "The local and Studio sources match"
    elif local == base:
        direction = "place_ahead"
        detail = "The place is ahead of the local copy; run rebase before applying"
    elif studio == base:
        direction = "local_ahead"
        detail = "Only the local source differs from the recorded base"
    else:
        direction = "diverged"
        detail = "The place and local copy both differ from the recorded base; run rebase and review the merge"
    if identity_changed:
        detail = "Studio script identity changed. " + detail
        if direction in ("same_source", "local_ahead"):
            detail += "; identity alone does not establish which version is newer; run rebase to bind the current instance"
    return {"direction": direction, "identity_changed": identity_changed,
            "base_sha256": digest(base) if base is not None else None,
            "local_sha256": digest(local) if local is not None else None,
            "studio_sha256": digest(studio) if studio is not None else None,
            "detail": detail}


def lock_file(stream, *, blocking=True):
    if fcntl is not None:
        operation = fcntl.LOCK_EX
        if not blocking:
            operation |= fcntl.LOCK_NB
        fcntl.flock(stream, operation)
        return

    if msvcrt is None:
        raise RuntimeError("No supported file-lock implementation")

    # Windows can lock byte 0 even past the end of an empty file; writing a placeholder byte
    # first races another handle's lock (PermissionError). LK_LOCK gives up after ten 1 s
    # retries, so a blocking lock polls instead.
    stream.seek(0)
    delay = 0.001
    while True:
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as error:
            if not blocking:
                raise BlockingIOError(str(error)) from error
            if error.errno != errno.EACCES:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.05)


def digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


NONPORTABLE_CHARACTER = re.compile(r'[\x00-\x1f:<>"|?*]')


def safe_relative(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError("Invalid relative path")
    segments = value.split("/")
    # A leading "/" leaves an empty first segment, so accepted values are already normal POSIX paths.
    if any(part in ("", ".", "..") for part in segments):
        raise ValueError("Path must stay inside its configured directory")
    for segment in segments:
        if segment.endswith((" ", ".")) or segment.split(".")[0].lower() in RESERVED_NAMES:
            raise ValueError("Path contains a Windows reserved or aliased filename")
        if NONPORTABLE_CHARACTER.search(segment):
            raise ValueError("Path contains a nonportable filename character")
    return value


def path_collision_key(path: str) -> str:
    # Canonical caseless comparison only. Disk and database paths keep their spelling.
    if path.isascii():
        return path.casefold()
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", path).casefold())


def _script_guid(path, metadata):
    guid = metadata.get("script_guid")
    if "~g" not in path and "script_guid" not in metadata:
        return None
    match = re.fullmatch(r"[^~]+~g([0-9a-f]{32})\.(?:(?:local|legacy|server|client|plugin)\.)?luau", path)
    if (not match or guid != match[1] or guid == "0" * 32 or metadata.get("ambiguous") is not False
            or not isinstance(metadata.get("instance_id"), str) or not metadata["instance_id"]
            or "package" in metadata):
        raise ValueError("Unverified script GUID or filename")
    return guid


def _supports_guids(session):
    return session["protocol_version"] >= 3 and (session["session"].startswith("tc") or session["script_guids"] == 1)


def _delivery_guid(connection, operation):
    if "~g" not in operation["path"]:
        return None
    record = connection.execute("SELECT metadata,source FROM scripts WHERE place=? AND path=?",
                                (operation["place"], operation["path"])).fetchone()
    metadata = json.loads(record["metadata"]) if record else {}
    if not record or metadata.get("instance_id") != operation["instance_id"] or record["source"] != operation["baseline"]:
        raise ValueError("Script identity or baseline changed before delivery")
    return _script_guid(operation["path"], metadata)


def inside(root: Path, relative: str, directories: dict | None = None) -> Path:
    """Refused when a symlink or junction resolves it outside root.

    `directories` caches, per batch, whether a directory resolves inside root and holds any
    link; a file in a directory with links is still resolved on its own.
    """
    relative = safe_relative(relative)
    path = root / relative
    if directories is None:
        contained = path.resolve().is_relative_to(root.resolve())
    else:
        contained, linked = directory_state(root, relative.rpartition("/")[0], directories)
        if linked and is_link(path):
            contained = path.resolve().is_relative_to(root.resolve())
    if not contained:
        raise ValueError("Symlink escapes configured directory")
    return path


def directory_state(root: Path, relative: str, directories: dict) -> tuple[bool, bool]:
    """Whether a directory resolves inside root and whether it holds any link."""
    base = str(root)
    state = directories.get((base, relative))
    if state is not None:
        return state
    if (base, "") not in directories:
        directories[base, ""] = (True, contains_link(root))
    state, directory = directories[base, ""], root
    end = 0
    while relative and end != -1:
        end = relative.find("/", end + 1)
        prefix = relative if end == -1 else relative[:end]
        directory = root / prefix
        known = directories.get((base, prefix))
        if known is None:
            # A directory of a contained one without links is not a link, so it is contained too.
            contained = state == (True, False) or directory.resolve().is_relative_to(root.resolve())
            known = directories[base, prefix] = (contained, contains_link(directory))
        state = known
    return state


def contains_link(directory: Path) -> bool:
    """Junctions and other reparse points count; unknown counts as yes."""
    try:
        with os.scandir(directory) as entries:
            return any(entry.is_symlink() or (os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes
                                              & stat.FILE_ATTRIBUTE_REPARSE_POINT) for entry in entries)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def is_link(path: Path) -> bool:
    """Junctions and other reparse points count; unknown counts as a link."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class FileChanged(OSError):
    """The file changed after it was read, so the write was abandoned."""


UNREAD = object()


def _exclusive_rename(folder, temporary, name):
    """Publish a complete file on a volume without hard links. A check followed by replace could lose an edit."""
    import ctypes
    function, flag = (("renameatx_np", 4) if sys.platform == "darwin" else  # RENAME_EXCL
                      ("renameat2", 1))  # RENAME_NOREPLACE
    rename = getattr(ctypes.CDLL(None, use_errno=True), function, None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "Initial inventory needs hard links or exclusive rename", name)
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(folder, os.fsencode(temporary), folder, os.fsencode(name), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), name)


def atomic_write(path: Path, content: str, mode: int = 0o600, *, durable: bool = True, previous=UNREAD,
                 new_parent=None) -> None:
    """durable=False skips fsync; use it only for copies the next refresh compares and rewrites
    (the Source mirror). `previous` is the content the caller decided on, None for no file;
    if the file differs by then, FileChanged is raised instead.
    """
    if new_parent is not None:
        # First inventory. Keep POSIX writes relative to the checked, open directory.
        folder, info = new_parent
        temporary = ".workflow-" + secrets.token_hex(12)
        if folder is None:
            if not os.path.samestat(info, path.parent.lstat()):
                raise FileChanged(f"Folder changed while creating {path}")
            temporary = path.with_name(temporary)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                             0o600, dir_fd=folder)
    else:
        folder = None
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".workflow-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content.encode("utf-8"))
            if folder is not None:
                os.fchmod(descriptor, mode)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        if new_parent is not None:
            try:
                if os.name == "nt":
                    if not os.path.samestat(info, path.parent.lstat()):
                        raise FileChanged(f"Folder changed while creating {path}")
                    os.rename(temporary, path)  # on Windows rename refuses an existing file
                    temporary = None
                    if not mode & stat.S_IWRITE:
                        os.chmod(path, mode)
                else:
                    try:
                        os.link(temporary, path.name, src_dir_fd=folder, dst_dir_fd=folder)
                    except OSError as error:
                        if error.errno not in (errno.ENOTSUP, errno.EPERM, errno.ENOSYS):
                            raise
                        _exclusive_rename(folder, temporary, path.name)
                        temporary = None
                return
            except FileExistsError as error:
                raise FileChanged(f"{path} changed while it was being refreshed") from error
        os.chmod(temporary, mode if os.name != "nt" else 0o600)
        if previous is not UNREAD and read_text(path) != previous:
            raise FileChanged(f"{path} changed while it was being refreshed")
        if os.name == "nt" and path.exists():
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.replace(temporary, path)
        temporary = None
        # Whoever waited for this file may have taken it away already.
        if os.name == "nt" and not mode & stat.S_IWRITE:
            os.chmod(path, mode)
    finally:
        if temporary is not None:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=folder)


def finish_write(write, refused=None):
    """`refused` answers, in place of the error, for a file that another program holds open."""
    try:
        write()
    except PermissionError:
        if refused is None:
            raise
        refused()


def write_now(*arguments, refused=None, **options):
    finish_write(functools.partial(atomic_write, *arguments, **options), refused)


def remove_clean_file(path, previous):
    """Check the file actually taken from Files/. Never replace a new save to put a concurrent edit back."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or is_link(path):
        return False
    folder = Path(tempfile.mkdtemp(prefix=".workflow-remove-", dir=path.parent))
    saved = folder / "saved"  # no .luau suffix, even if a crash leaves the file here
    created = folder.lstat()
    if (folder.parent != path.parent or not stat.S_ISDIR(created.st_mode)
            or is_link(folder) or os.path.lexists(saved)):
        raise FileChanged(f"Unsafe temporary directory for removing {path}")
    try:
        try:
            path.rename(saved)
        except FileNotFoundError:
            return False
        try:
            taken = saved.lstat()
            if not stat.S_ISREG(taken.st_mode) or is_link(saved) or not os.path.samestat(created, folder.lstat()):
                raise FileChanged("Unexpected replacement")
            clean = (os.path.samestat(before, taken) and read_local(saved) == previous
                     and bridge_files.seen_file(taken) == bridge_files.seen_file(saved.lstat()))
            if not clean:
                os.link(saved, path)  # fails if an editor has already recreated the file
            saved.unlink()
            return clean and not os.path.lexists(path)
        except (OSError, NotImplementedError) as error:
            raise FileChanged(f"Could not finish removing {path}. Inspect the file preserved at {saved}.") from error
    finally:
        with suppress(OSError):
            if os.path.samestat(created, folder.lstat()):
                folder.rmdir()  # never discard a file left for recovery


def prune_empty_directories(directory: Path, stop: Path) -> None:
    """Stops below `stop`, which is never removed."""
    try:
        stop = stop.resolve()
        current = directory.resolve()
    except OSError:
        return
    while current != stop and current.is_relative_to(stop):
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def read_text(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            return stream.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


UNREADABLE = object()  # equal to no source


def read_local(path: Path):
    """read_text for an inventory, where a file with invalid UTF-8 is an edit to keep and not a failure."""
    try:
        return read_text(path)
    except UnicodeDecodeError:
        return UNREADABLE


def read_mirror(path: Path) -> str | None:
    """None when missing or torn into invalid UTF-8; either way it counts as different."""
    try:
        return read_text(path)
    except UnicodeDecodeError:
        return None


_TC_EXITS = {"stop_requested", "signal", "duplicate_login", "studio_open", "studio_unidentified",
             "universe_lookup_failed", "panic", "unrecorded"}
_TC_ERRORS = {"join_failed", "join_timeout", "session_lost", "studio_unidentified", "panic", "universe_lookup_failed",
              "observer_exited_without_reason", "studio_place_or_universe_conflict"}
_TC_BRIDGE_ERRORS = {"bridge_unreachable", "record_too_large", "bridge_protocol_error", "script_path_collision"}
_PLUGIN_ERRORS = {"private_ip_blocked", "timeout", "connect_failed", "http_disabled",
                  "transport_failed", "authentication_failed", "http_error", "invalid_response"}


def _observer_record(state, alias, place_id):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate observer field")
        return result

    path = state / f"tc-{alias}.json"
    if is_link(state) or is_link(path):
        return None
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1_048_576:
        return None
    raw = read_text(path)
    record = json.loads(raw, object_pairs_hook=unique_fields) if raw else None
    if (not isinstance(record, dict) or record.get("alias") != alias or record.get("place_id") != place_id
            or type(record.get("place_id")) is not int or record.get("lifetime_lock") is not True
            or type(record.get("pid")) is not int or not 0 < record["pid"] <= 0xffffffff
            or type(record.get("started")) not in (int, float) or not 0 < record["started"] < math.inf
            or type(record.get("epoch")) is not int or record["epoch"] < 0
            or not isinstance(record.get("session"), str)
            or not re.fullmatch(rf"tc{record['pid']:x}[0-9a-f]{{1,16}}-s[0-9]{{1,20}}", record["session"])):
        return None
    return path, raw, record


def observer_record_damaged(path):
    """Cut, empty or NUL bytes: a plain file that holds no JSON object. A field that is wrong is another problem."""
    try:
        if is_link(path) or not path.is_file() or path.stat().st_size > 1_048_576:
            return False
        return not isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except OSError:
        return False
    except (ValueError, RecursionError):
        return True


def _observer_pid_absent(pid):
    from .mcp import process_identity
    if sys.platform == "win32":
        from . import studio
        try:
            if studio.windows_alive(pid, strict=True):
                return False
        except studio._StudioUnsafe:
            return False
    return process_identity(pid) is None


def _observer_gone(record):
    """Nothing has its PID, or a process with another image or a later start got that number."""
    from .mcp import process_matches
    return _observer_pid_absent(record["pid"]) or not process_matches(record)


def _observer_diagnostics(state, alias, place_id, session):
    if not session or not session["session"].startswith("tc"):
        return {}
    try:
        found = _observer_record(state, alias, place_id)
        if found:
            record = found[2]
            if record["session"] == session["session"] and record["epoch"] == session["epoch"]:
                details = {key: record[key] for key, choices in (("last_error", _TC_ERRORS), ("exit_reason", _TC_EXITS),
                                                                ("bridge_error", _TC_BRIDGE_ERRORS))
                           if isinstance(record.get(key), str) and record[key] in choices}
                if _observer_version(record):
                    details["observer_version"] = record["version"]
                return details
    except (OSError, ValueError, RecursionError, OverflowError):
        pass
    return {}


def _release_version(version):
    return isinstance(version, str) and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", version)


def _observer_version(record):
    return _release_version(record.get("version"))


def _record_unexpected_exit(state, alias, place_id):
    """A stale heartbeat alone cannot establish that the observer exited."""
    guard = state / f"tc-{alias}.observer.lock"
    if is_link(state) or is_link(guard) or not guard.is_file() or not (state / f"tc-{alias}.json").is_file():
        return
    with guard.open("r+b") as stream:
        try:
            lock_file(stream, blocking=False)
        except BlockingIOError:
            return
        found = _observer_record(state, alias, place_id)
        if not found:
            return
        path, raw, record = found
        if record.get("state") not in ("live", "joining", "starting", "reconnecting"):
            return
        from .mcp import process_matches, valid_process_record
        if not valid_process_record(record) or process_matches(record):
            return
        detected = time.time()
        terminal = {key: record[key] for key in ("alias", "place_id", "pid", "started", "exe", "mode",
                                                "session", "epoch", "lifetime_lock", "updated") if key in record}
        if _observer_version(record):
            terminal["version"] = record["version"]
        if isinstance(record.get("bridge_error"), str) and record["bridge_error"] in _TC_BRIDGE_ERRORS:
            terminal["bridge_error"] = record["bridge_error"]
        terminal.update(state="exited", exit_reason="unrecorded", last_error="observer_exited_without_reason",
                        exit_detected_at=detected)
        atomic_write(path, json.dumps(terminal, indent=2), previous=raw)
        stamp = time.strftime("%H:%M:%S UTC", time.gmtime(detected))
        line = (f"[{int(detected)} {stamp}] pid={record['pid']} session={record['session']} "
                "exit_reason=unrecorded (detected)\n").encode("ascii")
        for log in (path.with_suffix(".log"), path.with_suffix(".recent.log")):
            if is_link(log):
                continue
            try:
                if log.exists():
                    info = log.stat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        continue
                    if info.st_size + len(line) > 1_048_576:
                        log.replace(log.with_suffix(".previous.log"))
                with log.open("ab") as target:
                    target.write(line)
                break
            except OSError:
                continue


def read_ahead(pool, reads, window=64):
    """Results in input order, with at most `window` reads in flight."""
    reads = iter(reads)
    pending = deque(pool.submit(*read) for read in islice(reads, window))
    while pending:
        content = pending.popleft().result()
        pending.extend(pool.submit(*read) for read in islice(reads, 1))
        yield content


def same_but_line_endings(one, other):
    """Whether two texts differ, and only in CRLF against LF. A long string of Luau, for one, always holds LF."""
    return (isinstance(one, str) and isinstance(other, str) and one != other
            and one.replace("\r\n", "\n") == other.replace("\r\n", "\n"))


def same_code(one, other):
    return one == other or same_but_line_endings(one, other)


def with_endings_of(text, other):
    lines = text.replace("\r\n", "\n")
    return lines.replace("\n", "\r\n") if "\r\n" in other else lines


def reconcile(base: str | None, local: str | None, remote: str | None) -> dict:
    if local == remote:
        return {"action": "equal", "content": local}
    # Line endings alone are no edit of either side.
    if same_code(local, base) or same_but_line_endings(local, remote):
        return {"action": "take_studio", "content": remote}
    if same_code(remote, base):
        return {"action": "keep_local", "content": local}
    if None in (base, local, remote):
        return {"action": "conflict", "reason": "Concurrent creation, deletion or edit"}
    if len({"\r\n" in text for text in (base, local, remote)}) > 1:  # else every line would differ
        base, local, remote = (with_endings_of(text, remote) for text in (base, local, remote))
    with tempfile.TemporaryDirectory(prefix="studioworkflow-merge-") as directory:
        paths = [Path(directory) / name for name in ("local", "base", "studio")]
        for path, content in zip(paths, (local, base, remote)):
            path.write_text(content, encoding="utf-8", newline="")
        process = subprocess.run(
            ["git", "merge-file", "-p", "-L", "local", "-L", "baseline", "-L", "Studio",
             *(str(path) for path in paths)], stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        )
    if process.returncode == 0:
        return {"action": "merge", "content": process.stdout.decode("utf-8")}
    if 0 < process.returncode < 128:
        return {"action": "conflict", "reason": "Overlapping edits", "proposal": process.stdout.decode("utf-8")}
    raise RuntimeError(process.stderr.decode("utf-8").strip() or "Three-way merge failed")


LIST_MOVED_SECONDS = 60  # how long an answer says that the list of scripts just changed


def _list_growth(session):
    """How the list of scripts last moved: {before, since, moved}, with `beat` while the rest can still come. An editor sends
    one round of changes in several requests, and a heartbeat only after the last of them. `beat` is the heartbeat that the
    last request of changes left, so any other one ends it, whichever bridge records that."""
    text = session["list_growth"] if session and "list_growth" in session.keys() else None
    growth = json.loads(text) if text else {}
    if "beat" in growth and growth["beat"] != session["heartbeat"]:
        del growth["beat"]
    return growth


def batch_paths(method):
    @functools.wraps(method)
    def batched(self, *arguments, **keywords):
        with self.path_batch():
            return method(self, *arguments, **keywords)
    return batched


class Workspace(LiveSync, bridge_files.FileSearch):
    def __init__(self, root: Path = PROJECT, *, read_only: bool = False):
        self.root = root.resolve()
        self.config = read_config(self.root)
        self.state = self.root / ".studio-workflow"
        self.lock = threading.RLock()
        self.busy_activity_lock = threading.Lock()
        self.busy_activity = {}
        self.reconnect_status = {}
        self.after_crash = {}  # place -> the session that follows one that never said goodbye
        self.inventory_summaries = {}
        self.maintenance_wake = threading.Event()
        self.recovery_lock = threading.Lock()
        self.recovery_events = set()
        self.handoffs = {}
        self.compact_cursor = 0
        self.active_requests = set()
        self.studio_clients = {}
        self.operation_hashes = {}
        self.require_cache = {}
        self.require_lock = threading.Lock()
        self.operation_columns = None
        self.read_only = read_only
        self.database = self.state / "index.sqlite3"
        self.key_path = self.state / "key"
        self.pool_lock = threading.Lock()
        self.pool_size = 0
        self.idle_connections = []
        self.batch = threading.local()
        self.local_files = bridge_files.LocalFiles(self.root)
        self.unsettled_files = {}
        self.comparisons = {}
        self.verifications = {}
        self.quiet_scan = None
        self.scans_live = False  # whether scans already come every second because Studio is connected
        self.shelves = {}
        self.file_records = {}
        self.inherited = deque()
        self.heard = set()  # those of `inherited` that a wait already read
        self._start_live()

        if self.read_only:
            if not self.state.is_dir() or not self.database.is_file():
                raise WorkspaceUnavailable("Studio workflow index is unavailable; start or repair the local service")
            self.key = ""
            return

        self.state.mkdir(mode=0o700, exist_ok=True)
        self.state.chmod(0o700)
        if not self.key_path.exists():
            atomic_write(self.key_path, secrets.token_urlsafe(32))
        self.key = self.key_path.read_text().strip()
        self.ensure_schema()

    def ensure_schema(self):
        with self.connect() as connection:
            if connection.execute("PRAGMA page_count").fetchone()[0] == 0:
                connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions (
                    place TEXT PRIMARY KEY, session TEXT NOT NULL, heartbeat REAL NOT NULL,
                    complete INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'Edit',
                    expected INTEGER NOT NULL DEFAULT 0, last_snapshot REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS retired_sessions (
                    place TEXT NOT NULL, session TEXT NOT NULL,
                    PRIMARY KEY(place,session)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS studio_recovery (
                    place TEXT PRIMARY KEY, session TEXT NOT NULL, client_pid INTEGER NOT NULL,
                    client_started REAL NOT NULL, identify_by REAL, expires REAL,
                    decision TEXT, child TEXT
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS scripts (
                    place TEXT NOT NULL, path TEXT NOT NULL, instance_path TEXT NOT NULL,
                    source TEXT NOT NULL, hash TEXT NOT NULL, metadata TEXT NOT NULL,
                    native_path TEXT, sync_status TEXT NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY (place, path)
                );
                CREATE TABLE IF NOT EXISTS staging (
                    place TEXT NOT NULL, session TEXT NOT NULL, path TEXT NOT NULL,
                    record TEXT NOT NULL, PRIMARY KEY(place, session, path)
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    place TEXT NOT NULL, session TEXT NOT NULL, transfer TEXT NOT NULL,
                    position INTEGER NOT NULL, total INTEGER NOT NULL, endpoint TEXT NOT NULL,
                    text TEXT NOT NULL, PRIMARY KEY(place,session,transfer,position)
                );
                CREATE TABLE IF NOT EXISTS baselines (
                    place TEXT NOT NULL, path TEXT NOT NULL, hash TEXT NOT NULL,
                    source TEXT NOT NULL, native_path TEXT NOT NULL, verified REAL NOT NULL,
                    PRIMARY KEY(place, path)
                );
                CREATE TABLE IF NOT EXISTS history (
                    hash TEXT PRIMARY KEY, source TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, place TEXT NOT NULL, path TEXT,
                    kind TEXT NOT NULL, at REAL NOT NULL, details TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS file_bases (
                    place TEXT NOT NULL, path TEXT NOT NULL, source TEXT NOT NULL,
                    PRIMARY KEY(place,path)
                );
                CREATE TABLE IF NOT EXISTS leases (
                    place TEXT NOT NULL, path TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY(place,path)
                );
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, place TEXT NOT NULL, session TEXT NOT NULL,
                    path TEXT NOT NULL, instance_id TEXT NOT NULL, baseline TEXT NOT NULL,
                    source TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
                    result TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS autosync (
                    place TEXT NOT NULL, path TEXT NOT NULL, observed_hash TEXT,
                    changed_at REAL NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                    operation_id TEXT, PRIMARY KEY(place,path)
                );
                CREATE TABLE IF NOT EXISTS deferred_edits (
                    place TEXT NOT NULL, path TEXT NOT NULL, base_hash TEXT NOT NULL, source_hash TEXT NOT NULL,
                    created REAL NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                    operation_id TEXT, PRIMARY KEY(place,path)
                );
                CREATE TABLE IF NOT EXISTS outbound_control (
                    scope TEXT PRIMARY KEY, paused INTEGER NOT NULL,
                    reason TEXT NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS file_identities (
                    place TEXT NOT NULL, path TEXT NOT NULL, session TEXT NOT NULL,
                    instance_id TEXT NOT NULL, PRIMARY KEY(place,path)
                );
                CREATE TABLE IF NOT EXISTS request_results (
                    place TEXT NOT NULL, session TEXT NOT NULL, epoch INTEGER NOT NULL,
                    request_id TEXT NOT NULL, endpoint TEXT NOT NULL, request_hash TEXT NOT NULL,
                    response TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY(place,session,epoch,request_id)
                );
                CREATE TABLE IF NOT EXISTS package_exports (
                    id TEXT PRIMARY KEY, place TEXT NOT NULL, package_id TEXT NOT NULL,
                    state TEXT NOT NULL, created REAL NOT NULL, completed REAL,
                    detail TEXT NOT NULL DEFAULT '', file TEXT, sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS package_chunks (
                    id TEXT NOT NULL, position INTEGER NOT NULL, total INTEGER NOT NULL,
                    text TEXT NOT NULL, PRIMARY KEY(id, position)
                );
                CREATE TABLE IF NOT EXISTS package_publishes (
                    package_id TEXT NOT NULL, revision INTEGER NOT NULL, place TEXT NOT NULL,
                    sha256 TEXT NOT NULL, manifest TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY(package_id, revision)
                );
                CREATE TABLE IF NOT EXISTS console (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, place TEXT NOT NULL, at REAL NOT NULL,
                    source TEXT NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
                    place UNINDEXED, path, source, tokenize='unicode61'
                );
            """)
            connection.execute("BEGIN IMMEDIATE")
            for table, additions in {
                "sessions": {"protocol_version": "INTEGER NOT NULL DEFAULT 1", "epoch": "INTEGER NOT NULL DEFAULT 0",
                             "inventory_id": "TEXT NOT NULL DEFAULT ''",
                             "snapshot_id": "TEXT NOT NULL DEFAULT ''", "plugin_transport_error": "TEXT",
                             "plugin_error_reported": "REAL", "script_guids": "INTEGER NOT NULL DEFAULT 0",
                             "unloaded": "INTEGER NOT NULL DEFAULT 0", "plugin_version": "TEXT",
                             "client_pid": "INTEGER", "client_started": "REAL", "client_name": "TEXT",
                             "capabilities": "TEXT NOT NULL DEFAULT '[]'", "list_growth": "TEXT"},
                "operations": {"delivered_at": "REAL", "activity_at": "REAL", "completed_at": "REAL",
                               "observed": "INTEGER NOT NULL DEFAULT 0", "epoch": "INTEGER NOT NULL DEFAULT 0",
                               "local_base_hash": "TEXT", "source_hash": "TEXT",
                               "depends_on": "TEXT NOT NULL DEFAULT '[]'"},
                "package_exports": {"base_version": "INTEGER", "source": "TEXT NOT NULL DEFAULT 'place'"},
            }.items():
                columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
                for name, definition in additions.items():
                    if name not in columns:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                        if table == "sessions" and name == "inventory_id":
                            connection.execute("UPDATE sessions SET inventory_id=lower(hex(randomblob(16)))")
            connection.execute("CREATE INDEX IF NOT EXISTS operations_pending ON operations(place,state,path)")
            connection.execute("CREATE INDEX IF NOT EXISTS operations_completed ON operations(completed_at)")
            # Each scan asks for the unfinished ones, and every row holds two whole sources.
            connection.execute("CREATE INDEX IF NOT EXISTS operations_state ON operations(state,observed)")
            connection.execute("CREATE INDEX IF NOT EXISTS autosync_operation ON autosync(operation_id)")
            connection.execute("CREATE INDEX IF NOT EXISTS console_recent ON console(place,seq)")
            # Events are never deleted, and a reopened place asks about each file it shows with an older text.
            connection.execute("CREATE INDEX IF NOT EXISTS events_path ON events(place,path)")
            # apply_record checks every incoming path for a case-insensitive collision.
            connection.execute("CREATE INDEX IF NOT EXISTS scripts_path_nocase ON scripts(place,path COLLATE NOCASE)")
            # SQLite NOCASE only folds ASCII. Canonical Unicode aliases still need Python's comparison.
            connection.execute("""CREATE INDEX IF NOT EXISTS scripts_unicode ON scripts(place,path)
                WHERE length(path)<>length(CAST(path AS BLOB))""")
            connection.execute("""CREATE INDEX IF NOT EXISTS scripts_guid ON scripts(place,substr(path,instr(path,'~g')+2,32),path)
                WHERE instr(path,'~g')>0""")
            connection.execute("CREATE INDEX IF NOT EXISTS request_results_created ON request_results(created)")
            connection.execute(bridge_files.SCHEMA)
            bridge_instances.install(connection)
            # File records can change without the observed inventory changing, also from another process.
            connection.execute("CREATE TABLE IF NOT EXISTS local_file_versions (place TEXT PRIMARY KEY, version INTEGER NOT NULL)")
            connection.executemany("INSERT OR IGNORE INTO local_file_versions VALUES(?,?)",
                                   [(place, secrets.randbits(48)) for place in self.config["places"]])
            for event, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
                connection.execute(f"""CREATE TRIGGER IF NOT EXISTS local_files_{event}_version AFTER {event} ON local_files
                    BEGIN UPDATE local_file_versions SET version=version+1 WHERE place={row}.place; END""")
            connection.execute("""CREATE TABLE IF NOT EXISTS inventory_summaries (
                place TEXT PRIMARY KEY, version INTEGER NOT NULL, session TEXT, summary TEXT NOT NULL)""")
            # A version that rises with every write to the inventory, whichever process or release makes it.
            connection.execute("CREATE TABLE IF NOT EXISTS inventory_versions (place TEXT PRIMARY KEY, version INTEGER NOT NULL)")
            # A random start: an index created again never repeats a version that a running process still keeps.
            connection.executemany("INSERT OR IGNORE INTO inventory_versions VALUES(?,?)",
                                   [(place, secrets.randbits(48)) for place in self.config["places"]])
            for table, update in (("scripts", "UPDATE OF source,metadata"), ("file_bases", "UPDATE"), ("file_identities", "UPDATE")):
                for name, event, row in (("insert", "INSERT", "NEW"), ("update", update, "NEW"), ("delete", "DELETE", "OLD")):
                    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS {table}_{name}_version AFTER {event} ON {table}
                        BEGIN UPDATE inventory_versions SET version=version+1 WHERE place={row}.place; END""")

    @contextmanager
    def connect(self, *, durable=True):
        """durable=False commits without syncing the WAL (synchronous=NORMAL). A crash loses
        nothing, a power loss can drop the latest commits, so use it only for observations the
        next full snapshot re-establishes. Files are still synced before their transaction commits.
        """
        with self.pool_lock:
            connection = self.idle_connections.pop() if self.idle_connections else None
        if connection is None:
            if self.read_only:
                connection = sqlite3.connect(self.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=10,
                                             check_same_thread=False)
            else:
                connection = sqlite3.connect(self.database, timeout=10, check_same_thread=False)
                # Pooled connections keep the WAL open, so it is never deleted. Truncate it after a
                # checkpoint, or it stays at the size of the largest transaction.
                connection.execute("PRAGMA journal_size_limit=16777216")
            connection.row_factory = sqlite3.Row
            timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
            if timeout > 3000:
                connection.execute("PRAGMA busy_timeout=3000")
        written = connection.total_changes
        try:
            connection.execute("PRAGMA synchronous=" + ("FULL" if durable else "NORMAL"))
            with connection:
                yield connection
            if connection.total_changes != written:
                self.signal_work()
        finally:
            with self.pool_lock:
                # A connection still inside a transaction (failed rollback) is never reused.
                pooled = not connection.in_transaction and len(self.idle_connections) < self.pool_size
                if pooled:
                    self.idle_connections.append(connection)
            if not pooled:
                connection.close()

    @staticmethod
    def _begin(connection):
        """Takes the index write lock before a command reads or changes anything, so a busy index
        refuses the whole command and a retry cannot repeat part of it."""
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if not index_busy(error):
                raise
            raise WorkspaceUnavailable(
                "The local index is busy: another StudioWorkflow process is holding its write lock. "
                "Nothing was changed; retry in a few seconds",
                code="index_busy", retry_after_seconds=2) from error

    def pool_connections(self, size=4):
        """For long-lived processes such as serve(); a new connection reparses the index.

        Pooled connections keep index.sqlite3 open, so close() before removing the workspace
        (Windows cannot delete an open file). Fetch rows inside the connect() block, or an
        unfinished statement keeps an old read snapshot alive in the pool.
        """
        with self.pool_lock:
            self.pool_size = size

    def close(self):
        """Stops pooling. A connection in use closes when released."""
        with self.pool_lock:
            idle, self.idle_connections, self.pool_size = self.idle_connections, [], 0
        for connection in idle:
            connection.close()

    @contextmanager
    def path_batch(self):
        """Resolves each directory once per batch on this thread. Linked directories and files are
        still refused. A batch spans one request or maintenance pass; nested batches share the outer one.
        """
        if getattr(self.batch, "directories", None) is not None:
            yield
            return
        self.batch.directories = {}
        try:
            yield
        finally:
            self.batch.directories = None

    def place_name(self, place_id: int) -> str:
        for name, config in self.config["places"].items():
            if config["place_id"] == place_id:
                return name
        raise ValueError("Place is not allowlisted")

    def work_file(self, place: str, relative: str) -> Path:
        if place not in self.config["places"]:
            raise ValueError("Unknown place")
        return self._place_file(place, "Files", relative)

    def source_file(self, place: str, relative: str) -> Path:
        return self._place_file(place, "Source", relative)

    def _place_file(self, place: str, folder: str, relative: str) -> Path:
        directories = getattr(self.batch, "directories", None)
        if directories is None or not isinstance(relative, str):
            return inside(self.root.joinpath("studio", place, folder), relative)
        key = (place, folder, relative)
        path = directories.get(key)
        if path is None:
            root = self.root.joinpath("studio", place, folder)
            path = inside(root, relative, directories)
            if not directory_state(root, relative.rpartition("/")[0], directories)[1]:
                directories[key] = path
        return path

    def package_owner_conflict(self, place, metadata):
        owner = self.config.get("package_owner")
        package = metadata.get("package")
        if owner and owner != place and isinstance(package, dict):
            return f"Packaged script ({package.get('root')}); edit it in place '{owner}' and publish the package"
        return None

    def package_delivery_block(self, place, metadata):
        package = metadata.get("package")
        if isinstance(package, dict) and self.config.get("package_mode") == "offline":
            return (f"Packaged script ({package.get('root')}); offline package mode publishes it with "
                    "package-publish --offline and Studio receives it through PackageLink auto-update")
        return self.package_owner_conflict(place, metadata)

    def outbound_pause(self, connection, place):
        rows = connection.execute(
            "SELECT scope,reason FROM outbound_control WHERE scope IN ('',?) AND paused=1 ORDER BY scope",
            (place,),
        ).fetchall()
        return {"paused": bool(rows), "reason": "; ".join(row["reason"] for row in rows if row["reason"])}

    def set_outbound_paused(self, paused: bool, reason: str = "", place: str | None = None):
        """Global or per-place send barrier; inbound snapshots still work.

        The SQLite write lock orders it against queueing, heartbeat delivery and chunk reads,
        in any process. Bytes already handed out cannot be recalled. Clearing the global pause
        leaves per-place pauses in place.
        """
        if type(paused) is not bool or not isinstance(reason, str):
            raise ValueError("Pause requires a boolean and a text reason")
        if place is not None and place not in self.config["places"]:
            raise ValueError("Unknown place")
        with self.lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR REPLACE INTO outbound_control VALUES(?,?,?,?)",
                               (place or "", int(paused), reason, time.time()))
            if paused:
                bridge_instances.refuse_writes(connection, place, "Outbound delivery is paused")
        return {"scope": place, "outbound_paused": paused, "reason": reason}

    def resume_outbound(self, place: str | None = None, reason: str = "", send: bool = False):
        """Ends a pause. Saved files that would leave with it are named first: without `send` the pause stays."""
        waiting = []
        for name in ([place] if place is not None else self.config["places"]) if self.config.get("auto_sync") and not send else ():
            with self.connect() as connection:
                paused = {row["scope"] for row in connection.execute(
                    "SELECT scope FROM outbound_control WHERE scope IN ('',?) AND paused=1", (name,))}
                held = {row["path"] for row in connection.execute("SELECT path FROM leases WHERE place=?", (name,))}
            if paused == {place or ""}:  # else no pause ends here, or another one goes on
                waiting += [f"{name}/{change['path']}" for change in self.differing_files(name)[1]
                            if change["state"] == "modified" and change["local_hash"] and change["studio_changed"] is not True
                            and "line_endings_only" not in change and change["path"] not in held]
        if waiting:
            more = f" and {len(waiting) - 5} more" if len(waiting) > 5 else ""
            raise ValueError(f"The pause stays: {len(waiting)} saved file(s) would be sent as it ends ({', '.join(waiting[:5])}{more}). "
                             "Once the user releases them, repeat with confirm=true (--send in the CLI). A file on hold "
                             "(hold action=checkout) stays here.")
        return self.set_outbound_paused(False, reason, place)

    def invalidate_sessions(self, place: str | None = None, reason: str = "Fresh snapshot required"):
        """Call set_outbound_paused(True) first. The next /snapshot/start, batch and finish build a
        new inventory while delivery stays paused. Source files are not touched. Operations already
        delivered stay uncertain until an exact source and identity observation or a result arrives.
        """
        places = [place] if place is not None else list(self.config["places"])
        if any(name not in self.config["places"] for name in places):
            raise ValueError("Unknown place")
        with self.lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if any(not self.outbound_pause(connection, name)["paused"] for name in places):
                raise ValueError("Pause outbound delivery before invalidating sessions")
            for name in places:
                self.invalidate_inventory(connection, name, reason)
                connection.execute("UPDATE sessions SET heartbeat=0 WHERE place=?", (name,))
        return {"invalidated": places, "outbound_paused": True}

    def invalidate_inventory(self, connection, place, reason, *, keep_queue=False):
        """`keep_queue` leaves what was never handed out for `_requeue`, when the same session goes on."""
        bridge_instances.invalidate(connection, place, reason)
        connection.execute("UPDATE sessions SET complete=0,expected=-1,snapshot_id='' WHERE place=?", (place,))
        connection.execute("DELETE FROM staging WHERE place=?", (place,))
        connection.execute("DELETE FROM chunks WHERE place=?", (place,))
        if not keep_queue:
            connection.execute("UPDATE operations SET state='expired',completed_at=?,result=? WHERE place=? AND state='queued'",
                               (time.time(), json.dumps({"error": reason, "delivery": "not_delivered"}), place))
        connection.execute("UPDATE operations SET state='uncertain',result=? WHERE place=? AND state='delivered'",
                           (json.dumps({"error": reason, "delivery": "uncertain"}), place))

    def _withdraw(self, connection, place, path, reason, unchanged=""):
        """Ends the work queued for one file. Nothing queued was ever handed to Studio. Source shared from another
        game stays when `unchanged` is the hash of the file it was queued over."""
        connection.execute("""UPDATE operations SET state='expired',completed_at=?,result=?
            WHERE place=? AND path=? AND state='queued' AND local_base_hash IS NOT ?""",
                           (time.time(), json.dumps({"error": reason, "delivery": "not_delivered"}), place, path, unchanged))

    def _outdated(self, connection, row, current):
        """Why work queued before this inventory may no longer go to Studio, or None. The script, the permission
        to edit it and the local file are proven again: a Play session leaves time for any of them to change."""
        record = connection.execute("""SELECT s.source,s.metadata,l.created AS held FROM scripts s
            LEFT JOIN leases l ON l.place=s.place AND l.path=s.path WHERE s.place=? AND s.path=?""",
                                    (row["place"], row["path"])).fetchone()
        metadata = json.loads(record["metadata"]) if record else {}
        if (not record or row["session"] != current["session"] or metadata.get("ambiguous")
                or metadata.get("instance_id") != row["instance_id"] or record["source"] != row["baseline"]
                # A duplicate-name identity is verified again after every epoch.
                or ("~g" in row["path"] and row["epoch"] != current["epoch"])):
            return "The script changed before this edit was sent"
        if record["held"] and record["held"] > row["created"]:
            return HELD_FIRST
        blocked = self.package_delivery_block(row["place"], metadata)
        if blocked:
            return blocked
        try:
            local = read_text(self.work_file(row["place"], row["path"]))
        except (OSError, UnicodeError, ValueError):
            local = None
        # Shared source is queued before the local file holds it.
        if local is None or digest(local) not in (row["source_hash"], row["local_base_hash"]):
            return "The local file changed before this edit was sent"
        return None

    def _file_moved_on(self, connection, row):
        """Whether auto-sync follows this file and it no longer holds what was queued. The next scan sends what it
        holds now. A held file, or one sent without auto-sync, leaves as it was sent."""
        if not self.config.get("auto_sync", False) or connection.execute(
                "SELECT 1 FROM leases WHERE place=? AND path=?", (row["place"], row["path"])).fetchone():
            return False
        try:
            local = read_text(self.work_file(row["place"], row["path"]))
        except ValueError:
            return True
        return local is None or digest(local) not in (row["source_hash"], row["local_base_hash"])

    def _requeue(self, connection, place, current):
        """Moves the work queued before this snapshot to its epoch, or ends it."""
        for row in connection.execute("SELECT * FROM operations WHERE place=? AND state='queued' ORDER BY created,rowid",
                                      (place,)).fetchall():
            reason = self._outdated(connection, row, current)
            if reason:
                self._withdraw(connection, place, row["path"], reason)
            else:
                connection.execute("UPDATE operations SET epoch=?,created=? WHERE id=?",
                                   (current["epoch"], time.time(), row["id"]))

    @staticmethod
    def _retired(connection, place, session):
        return connection.execute("SELECT 1 FROM retired_sessions WHERE place=? AND session=?",
                                  (place, session)).fetchone() is not None

    def _end_session(self, connection, place, current, *, unloaded=False):
        self.invalidate_inventory(connection, place, "Observer disconnected")
        if current["protocol_version"] == 3:
            connection.execute("INSERT OR IGNORE INTO retired_sessions VALUES(?,?)", (place, current["session"]))
        connection.execute("UPDATE sessions SET heartbeat=0,unloaded=? WHERE place=?", (unloaded, place))

    def _signal_recovery(self, place):
        with self.recovery_lock:
            self.recovery_events.add(place)
        self.maintenance_wake.set()

    def _wait_for_handoff(self, place, current, identity):
        # A contender cannot refresh the owner, restart the grace period or reserve the next session.
        now = time.monotonic()
        owner = current["session"], current["epoch"]
        with self.recovery_lock:
            pending = self.handoffs.get(place)
            if not pending or pending["owner"] != owner:
                pending = self.handoffs[place] = dict(owner=owner, request=identity,
                                                       until=now + HANDOFF_RETRY_SECONDS, probe=now)
            retry = pending["request"] == identity and now < pending["until"]
            if now >= pending["probe"] and (retry or now >= pending["until"]):
                pending["probe"] = now + (RECOVERY_MIN_INTERVAL if retry else RECOVERY_INTERVAL)
                self.recovery_events.add(place)
                self.maintenance_wake.set()
        return retry

    def _verify_handoff(self, place):
        """Run only in maintenance. A terminal record alone is not proof of process exit."""
        with self.recovery_lock:
            pending = self.handoffs.get(place)
            if not pending or time.monotonic() > pending["probe"] + RECOVERY_INTERVAL:
                return
        place_id = self.config["places"][place]["place_id"]
        found = _observer_record(self.state, place, place_id)
        if not found:
            return
        record = found[2]
        if ((record["session"], record["epoch"]) != pending["owner"]
                or record.get("mode") not in ("edit", "read-only")
                or type(record.get("exit_code")) is not int
                or (record.get("state"), record.get("exit_reason"), record["exit_code"]) not in (
                    ("studio-open", "studio_open", 4), ("handed-over-to-studio", "duplicate_login", 3))
                or type(record.get("ended")) not in (int, float)
                or not record["started"] <= record["ended"] <= time.time()):
            return
        from .mcp import valid_process_record
        if not valid_process_record(record) or not _observer_pid_absent(record["pid"]):
            return
        guard = self.state / f"tc-{place}.observer.lock"
        if is_link(guard) or not guard.is_file() or guard.stat().st_nlink != 1:
            return
        with self.lock, self.connect() as connection:
            # Never hold the observer's startup lock while waiting on another writer.
            timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
            connection.execute("PRAGMA busy_timeout=0")
            try:
                connection.execute("BEGIN IMMEDIATE")
            finally:
                connection.execute(f"PRAGMA busy_timeout={timeout}")
            row = connection.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
            if (not row or (row["session"], row["epoch"]) != pending["owner"]
                    or row["protocol_version"] != 3 or row["mode"] != "Edit"
                    or not record["started"] <= row["heartbeat"] <= record["ended"]):
                return
            with guard.open("r+b") as stream:
                lock_file(stream, blocking=False)
                if (_observer_record(self.state, place, place_id) != found
                        or not os.path.samestat(os.fstat(stream.fileno()), guard.stat())
                        or not _observer_pid_absent(record["pid"])):
                    return
                self._end_session(connection, place, row)
                connection.commit()
            with self.recovery_lock:
                self.handoffs.pop(place, None)

    def maintain_operations(self, connection, now, place=None):
        connection.execute("""UPDATE operations SET state='uncertain',result=?
            WHERE state='delivered' AND COALESCE(activity_at,delivered_at,created) < ?
            AND (? IS NULL OR place=?)""",
            (json.dumps({"error": "Delivery has no confirmation; waiting for a fresh observation or result",
                         "delivery": "uncertain"}), now - OPERATION_TIMEOUT_SECONDS, place, place))

    def compact_index(self, now):
        """Keep every operation receipt, the saved-version watermark, events and source history."""
        with self.lock, self.connect() as connection:
            self._begin(connection)
            bridge_instances.compact(connection, now)
            for table in ("staging", "chunks"):
                connection.execute(f"""DELETE FROM {table} WHERE rowid IN (
                    SELECT t.rowid FROM {table} t LEFT JOIN sessions s ON s.place=t.place AND s.session=t.session
                    WHERE s.session IS NULL OR s.heartbeat=0 LIMIT 32)""")
            connection.execute("""DELETE FROM request_results WHERE rowid IN (
                SELECT rowid FROM request_results WHERE created<? ORDER BY created LIMIT 128)""", (now - 120,))
            # Only discard a duplicate payload if its exact bytes remain recoverable by hash.
            rows = connection.execute("""SELECT rowid FROM operations WHERE rowid>? ORDER BY rowid LIMIT 16""",
                                      (self.compact_cursor,)).fetchall()
            if rows:
                connection.execute("""UPDATE operations SET source='' WHERE rowid>? AND rowid<=?
                    AND completed_at<? AND source<>''
                    AND (state='rejected' OR (state='applied' AND observed=1))
                    AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.place=operations.place AND s.session=operations.session)
                    AND NOT EXISTS (SELECT 1 FROM autosync a WHERE a.operation_id=operations.id)
                    AND EXISTS (SELECT 1 FROM history h WHERE h.hash=operations.source_hash AND h.source=operations.source)
                    """, (self.compact_cursor, rows[-1][0], now - 7 * 86400))
            self.compact_cursor = rows[-1][0] if len(rows) == 16 else 0
            if connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
                connection.execute("PRAGMA incremental_vacuum(16)").fetchall()

    def observe_liveness(self, endpoint, payload):
        place = self.place_name(payload["place_id"])
        mode = payload.get("mode", "Edit")
        epoch = payload.get("epoch", 0)
        if type(epoch) is not int or epoch < 0:
            raise ValueError("Invalid observer epoch")
        if endpoint == "/disconnect":
            # A goodbye must match the existing epoch. Never advance or revive one here.
            return
        # Liveness is only an observation; after a power loss the observer is gone and sends a fresh snapshot.
        with self.lock, self.connect(durable=False) as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute("SELECT * FROM sessions WHERE place=? AND session=?",
                                         (place, payload["session"])).fetchone()
            if not current:
                return
            if current["unloaded"] or (not current["heartbeat"] and self._retired(connection, place, current["session"])):
                raise ValueError("Observer session ended. Start a fresh session")
            if epoch < current["epoch"]:
                raise ValueError("Stale observer epoch; start a fresh snapshot")
            now = time.time()
            expired = now - current["heartbeat"] >= self.config["heartbeat_timeout_seconds"]
            if expired and self.busy_request_keeps_session_alive(place, current, payload, now):
                expired = False
            keep_queue = current["protocol_version"] == 3 and not expired
            if epoch > current["epoch"]:
                self.invalidate_inventory(connection, place, "Observer epoch advanced", keep_queue=keep_queue)
                connection.execute("UPDATE file_identities SET session='' WHERE place=? AND path LIKE '%~g%'", (place,))
                connection.execute("UPDATE sessions SET epoch=? WHERE place=?", (epoch, place))
            self.maintain_operations(connection, now, place)
            if endpoint == "/heartbeat" and self.instance_routes and payload.get("instances") is True:
                bridge_instances.expire(connection, place, now)
            incomplete_hint = payload.get("snapshot_incomplete") is True
            if (endpoint == "/heartbeat" and mode == current["mode"] == "Edit" and current["complete"]
                    and epoch == current["epoch"] and not expired and not incomplete_hint
                    and not current["plugin_transport_error"]):
                # The receipt transaction will flush liveness. Mode or epoch fences always commit separately.
                return
            if (expired or (mode != "Edit" and (current["complete"] or current["expected"] >= 0))
                    or (incomplete_hint and current["complete"])):
                self.invalidate_inventory(connection, place, "Observer went offline, entered Play or requested a fresh snapshot",
                                          keep_queue=keep_queue)
            connection.execute("UPDATE sessions SET heartbeat=?,mode=? WHERE place=?",
                               (now, mode, place))
            if endpoint != "/heartbeat":
                self._keep_open(connection, place, _list_growth(current), now)
        if epoch > current["epoch"] or mode != current["mode"]:
            self._signal_recovery(place)

    @staticmethod
    def _keep_open(connection, place, growth, heartbeat):
        """This request ended no round of changes, so the list of scripts stays open under its heartbeat."""
        if "beat" in growth:
            connection.execute("UPDATE sessions SET list_growth=? WHERE place=?",
                               (json.dumps({**growth, "beat": heartbeat}), place))

    def note_busy_request(self, endpoint, payload):
        identity = self.request_identity(endpoint, payload)
        if not identity:
            return
        now = time.time()
        key = (identity["place"], identity["session"], identity["epoch"])
        with self.busy_activity_lock:
            previous = self.busy_activity.get(key)
            timeout = self.config["heartbeat_timeout_seconds"]
            continuous = previous and now - previous["last"] < timeout
            self.busy_activity[key] = {
                "first": previous["first"] if continuous else now,
                "last": now,
            }
            cutoff = now - 300
            self.busy_activity = {
                activity_key: activity
                for activity_key, activity in self.busy_activity.items()
                if activity["last"] >= cutoff
            }

    def busy_request_keeps_session_alive(self, place, current, payload, now):
        key = (place, current["session"], current["epoch"])
        with self.busy_activity_lock:
            activity = self.busy_activity.get(key)
        if not activity:
            return False
        timeout = self.config["heartbeat_timeout_seconds"]
        return activity["first"] <= current["heartbeat"] + timeout and now - activity["last"] < timeout

    def busy_heartbeat_response(self, endpoint, payload):
        self.note_busy_request(endpoint, payload)
        if endpoint != "/heartbeat" or payload.get("protocol_version") != 3:
            return None
        place = self.place_name(payload["place_id"])
        session_id = payload.get("session")
        epoch = payload.get("epoch", 0)
        mode = payload.get("mode", "Edit")
        if mode != "Edit" or payload.get("snapshot_incomplete") is True:
            return None
        now = time.time()
        with self.connect() as connection:
            # Only receive() under the workspace lock may replay a result or reject a reused ID.
            current = connection.execute("""SELECT s.* FROM sessions s
                WHERE s.place=? AND s.session=? AND NOT EXISTS (
                    SELECT 1 FROM request_results r WHERE r.place=s.place AND r.session=s.session
                    AND r.epoch=s.epoch AND r.request_id=?
                )""", (place, session_id, payload["request_id"])).fetchone()
            if (not current or current["epoch"] != epoch or not current["complete"]
                    or current["mode"] != "Edit" or current["unloaded"]):
                return None
            expired = now - current["heartbeat"] >= self.config["heartbeat_timeout_seconds"]
            if expired and not self.busy_request_keeps_session_alive(place, current, payload, now):
                return None
            pause = self.outbound_pause(connection, place)
            # An empty answer would send the plugin away from the edit it was woken for. A lock held for longer
            # goes back to empty answers, because the plugin gives up a request after 55 s.
            if not pause["paused"] and connection.execute("""SELECT 1 FROM operations WHERE place=? AND session=?
                    AND epoch=? AND state='queued' AND created>? LIMIT 1""",
                                                          (place, session_id, epoch, now - BUSY_RETRY_SECONDS)).fetchone():
                return None
            restart_required = current["protocol_version"] < self.config.get("minimum_observer_protocol", 1)
            issues = [row["path"] + ": " + row["detail"] for row in connection.execute(
                "SELECT path,detail FROM autosync WHERE place=? AND state='blocked' ORDER BY path LIMIT 3", (place,))]
        return {
            "ok": True,
            "complete": True,
            "busy": True,  # The rest of a heartbeat was not looked at: this says nothing about pending edits.
            "operations": [],
            "snapshot_required": False,
            "restart_required": restart_required,
            "outbound_paused": pause["paused"],
            "pause_reason": pause["reason"],
            "sync_issues": issues,
            "epoch": epoch,
        }

    def _request_key(self, payload):
        protocol_version = payload.get("protocol_version", 1)
        if type(protocol_version) is not int or protocol_version < 1:
            raise ValueError("Invalid observer protocol version")
        if protocol_version == 3 and type(payload["place_id"]) is not int:
            raise ValueError("Invalid observer place")
        request_id = payload.get("request_id")
        if request_id in (None, ""):
            if protocol_version >= 3:
                raise ValueError("Observer protocol requires a request identity")
            return None
        if not isinstance(request_id, str) or len(request_id) > 100:
            raise ValueError("Invalid request identity")
        session_id = payload.get("session")
        epoch = payload.get("epoch", 0)
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 100:
            raise ValueError("Invalid observer session")
        if type(epoch) is not int or epoch < 0:
            raise ValueError("Invalid observer epoch")
        return self.place_name(payload["place_id"]), session_id, epoch, request_id

    def request_identity(self, endpoint, payload):
        key = self._request_key(payload)
        if key is None:
            return None
        place, session_id, epoch, request_id = key
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return {
            "place": place,
            "session": session_id,
            "epoch": epoch,
            "request_id": request_id,
            "endpoint": endpoint,
            "request_hash": digest(endpoint + "\n" + serialized),
        }

    def cached_response(self, endpoint, payload):
        identity = self.request_identity(endpoint, payload)
        if not identity:
            return None
        with self.connect() as connection:
            row = connection.execute("""SELECT endpoint,request_hash,response,created FROM request_results
                WHERE place=? AND session=? AND epoch=? AND request_id=?""", (
                    identity["place"], identity["session"], identity["epoch"], identity["request_id"],
                )).fetchone()
            if not row:
                return None
            if row["endpoint"] != identity["endpoint"] or row["request_hash"] != identity["request_hash"]:
                raise ValueError("Request identity was reused with different content")
            response = json.loads(row["response"])
            if not isinstance(response, dict):
                raise RuntimeError("Cached workflow response is invalid")
            response.pop("instance_request", None)
            if not self.instance_routes and endpoint == "/snapshot/start" and "capabilities" in response:
                from .bridge_live import INSTANCE_CAPABILITIES
                response["capabilities"] = [name for name in response["capabilities"] if name not in INSTANCE_CAPABILITIES]
            inventory_id = response.pop("_inventory_id", None)
            if endpoint in ("/operation/chunk", "/heartbeat"):
                # Order replay against pauses and inventory changes in other processes.
                connection.execute("BEGIN IMMEDIATE")
                self._check_cached_delivery(connection, identity, row["created"], inventory_id, response)
            elif endpoint not in ("/disconnect", "/operation/result", "/operation/results"):
                current = connection.execute("""SELECT snapshot_id,expected,inventory_id FROM sessions
                    WHERE place=:place AND session=:session AND epoch=:epoch AND unloaded=0 AND NOT EXISTS (
                        SELECT 1 FROM retired_sessions WHERE place=:place AND session=:session)""", identity).fetchone()
                if not current or ("snapshot_id" in response and (
                        current["expected"] < 0 or not inventory_id or current["inventory_id"] != inventory_id
                        or current["snapshot_id"] != response["snapshot_id"])):
                    raise ValueError("Cached response belongs to a stale observer session or snapshot")
        return response

    def _check_cached_delivery(self, connection, identity, created, inventory_id, response):
        # The receipt could have been evicted while acquiring the SQLite write lock.
        current = connection.execute("""SELECT s.* FROM sessions s JOIN request_results r
            ON r.place=s.place AND r.session=s.session AND r.epoch=s.epoch
            WHERE s.place=:place AND s.session=:session AND s.epoch=:epoch
            AND s.unloaded=0 AND NOT EXISTS (SELECT 1 FROM retired_sessions WHERE place=s.place AND session=s.session)
            AND r.request_id=:request_id AND r.endpoint=:endpoint
            AND r.request_hash=:request_hash AND r.created=:created""", {**identity, "created": created}).fetchone()
        place = identity["place"]
        now = time.time()
        if not current:
            raise ValueError("Cached delivery requires a current, complete snapshot in Edit mode")
        operations = [response] if identity["endpoint"] == "/operation/chunk" else response["operations"]
        valid_inventory = (current["complete"] and current["mode"] == "Edit" and current["expected"] >= 0
                           and inventory_id and current["inventory_id"] == inventory_id)
        live = current["heartbeat"] > 0 and 0 <= now - current["heartbeat"] < self.config["heartbeat_timeout_seconds"]
        restart = current["protocol_version"] < self.config.get("minimum_observer_protocol", 1)
        pause = self.outbound_pause(connection, place)
        if identity["endpoint"] == "/heartbeat":
            # A receipt can lose readiness, never gain it or pick up newly queued work.
            if pause["paused"]:
                response.update(outbound_paused=True, pause_reason=pause["reason"])
            if restart:
                response["restart_required"] = True
            if not operations and not response.get("package_exports"):
                if not valid_inventory or not live:
                    response.update(complete=False, snapshot_required=True)
                return
        if not valid_inventory:
            raise ValueError("Cached delivery requires a current, complete snapshot in Edit mode")
        if restart:
            raise ValueError("Restart Studio to load the required observer protocol")
        if not live:
            raise ValueError("Observer heartbeat expired")
        if operations and pause["paused"]:
            raise ValueError("Outbound delivery is paused")
        for job in operations:
            valid = connection.execute("""SELECT place,path,instance_id,
                    CASE WHEN path LIKE '%~g%' THEN baseline END AS baseline FROM operations
                WHERE id=? AND place=? AND session=? AND epoch=? AND state='delivered'
                AND COALESCE(activity_at,delivered_at,created)>=?""", (
                    job["id"], place, current["session"], current["epoch"], now - OPERATION_TIMEOUT_SECONDS,
                )).fetchone()
            if not valid:
                raise ValueError("Unknown or expired operation transfer")
            _delivery_guid(connection, valid)
        # As on the first heartbeat, the write pause does not block read-only exports.
        for export in response.get("package_exports", ()):
            valid = connection.execute("""SELECT 1 FROM package_exports
                WHERE id=? AND place=? AND state='delivered' AND created>=?""",
                                       (export["id"], place, now - PACKAGE_EXPORT_TIMEOUT_SECONDS)).fetchone()
            if not valid:
                raise ValueError("Unknown or expired package export")

    def set_file_base(self, connection, place, path, source, session, instance_id, *, current=(None, None)):
        """`current` holds the base and identity rows already read, so an unchanged one is not
        rewritten (a base row holds a full source)."""
        base, identity = current
        if not base or base["source"] != source:
            connection.execute("INSERT OR REPLACE INTO file_bases VALUES(?,?,?)", (place, path, source))
        if not identity or (identity["session"], identity["instance_id"]) != (session, instance_id or ""):
            connection.execute("INSERT OR REPLACE INTO file_identities VALUES(?,?,?,?)",
                               (place, path, session, instance_id or ""))

    @staticmethod
    def _unbind(connection, place, path):
        for table in ("file_bases", "file_identities"):
            connection.execute(f"DELETE FROM {table} WHERE place=? AND path=?", (place, path))

    def advance_operation_base(self, connection, operation, *, observed=False):
        try:
            local = read_text(self.work_file(operation["place"], operation["path"]))
        except (OSError, UnicodeError, ValueError):
            local = None
        # Shared-source delivery leaves Files alone until the echo arrives. apply_record needs the
        # unchanged local base to install that echo; newer local saves keep their own contents.
        external_unchanged = (operation["local_base_hash"] is not None and local is not None
                              and digest(local) == operation["local_base_hash"] and local != operation["source"])
        base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?",
                                  (operation["place"], operation["path"])).fetchone()
        identity = connection.execute("SELECT * FROM file_identities WHERE place=? AND path=?",
                                      (operation["place"], operation["path"])).fetchone()
        # A new epoch clears the session of a duplicate name. The base still advances, and the name stays unowned.
        session = identity["session"] if identity else operation["session"]
        same_identity = not identity or (session in ("", operation["session"]) and identity["instance_id"] == operation["instance_id"])
        if not external_unchanged and same_identity and base and base["source"] in (operation["baseline"], operation["source"]):
            self.set_file_base(connection, operation["place"], operation["path"], operation["source"],
                               session, operation["instance_id"])
            # A newer edit stored meanwhile was written on top of this one, not against another's change. Shared
            # source never was in the file, so an edit stored over it stays a conflict.
            if operation["local_base_hash"] in (None, operation["source_hash"]):
                connection.execute("""UPDATE deferred_edits SET base_hash=? WHERE place=? AND path=? AND base_hash=?
                    AND source_hash<>? AND state='waiting'""", (digest(operation["source"]), operation["place"],
                                   operation["path"], digest(operation["baseline"]), operation["source_hash"]))
        if local == operation["source"] or (external_unchanged and observed):
            connection.execute("DELETE FROM leases WHERE place=? AND path=? AND created<=?",
                               (operation["place"], operation["path"], operation["created"]))

    def observe_operations(self, connection, place, record, snapshot=False):
        session = connection.execute("SELECT session,epoch,protocol_version FROM sessions WHERE place=?", (place,)).fetchone()
        if not session or record["metadata"].get("ambiguous") or not record["metadata"].get("instance_id"):
            return
        if snapshot and session["protocol_version"] >= 2:
            missed = connection.execute("""SELECT * FROM operations WHERE place=? AND path=? AND (session<>? OR epoch<>?)
                AND (state='uncertain' OR (state='applied' AND observed=0)) ORDER BY rowid""",
                (place, record["path"], session["session"], session["epoch"])).fetchall()
            local = read_local(self.work_file(place, record["path"])) if missed else None
            for operation in missed:
                # Studio took this write. The file held it too, so what the file holds now is a later edit, even
                # when that is the text from before. Shared source never was in the file.
                taken = (operation["source"] == record["source"]
                         and operation["local_base_hash"] in (None, operation["source_hash"]))
                if taken and local != record["source"]:
                    self.advance_operation_base(connection, operation)
                # The same source does not tell who a duplicate name is after a reconnect.
                if (record["metadata"].get("script_guid") or operation["session"] == session["session"]
                        or not (taken or local == record["source"])):
                    continue
                reconciled = "new_session_matching_" + ("local_and_studio" if local == record["source"] else "studio")
                connection.execute("""UPDATE operations SET state=CASE WHEN state='applied' THEN state ELSE 'superseded' END,
                    observed=1,completed_at=COALESCE(completed_at,?),result=? WHERE id=?""",
                    (time.time(), json.dumps({"reconciled_by": reconciled}), operation["id"]))
        operations = connection.execute("""SELECT * FROM operations WHERE place=? AND path=? AND session=?
            AND instance_id=? AND (state IN ('delivered','uncertain','expired') OR (state='applied' AND observed=0)) ORDER BY created""",
            (place, record["path"], session["session"], record["metadata"].get("instance_id", ""))).fetchall()
        for operation in operations:
            if record["metadata"].get("script_guid") and operation["epoch"] != session["epoch"]:
                continue
            if operation["state"] == "expired" and json.loads(operation["result"]).get("delivery") in ("not_delivered", "epoch_fenced"):
                continue
            if record["source"] == operation["source"]:
                self.advance_operation_base(connection, operation, observed=True)
                result = json.loads(operation["result"]) if operation["state"] == "applied" else {"confirmed_by": "source_and_identity"}
                result.update({"observed_sha256": operation["source_hash"] or digest(record["source"]),
                               "observed_at": time.time()})
                connection.execute("UPDATE operations SET state='applied',observed=1,completed_at=COALESCE(completed_at,?),result=? WHERE id=?",
                                   (time.time(), json.dumps(result), operation["id"]))
            elif (snapshot and operation["state"] == "uncertain" and session["protocol_version"] >= 2
                  and session["epoch"] > operation["epoch"] and record["source"] == operation["baseline"]):
                # After a complete inventory a v2 observer cannot run an earlier epoch. The exact
                # baseline and identity allow a new CAS attempt, but the abandoned operation
                # must never be delivered again.
                connection.execute("UPDATE operations SET state='expired',completed_at=?,result=? WHERE id=?",
                                   (time.time(), json.dumps({"delivery": "epoch_fenced", "verified_epoch": session["epoch"]}), operation["id"]))
            elif snapshot and operation["state"] == "applied":
                # The acknowledgment fixes the base. The fresh inventory may already hold a later
                # Team Create edit, which must still conflict.
                connection.execute("UPDATE operations SET observed=1 WHERE id=?", (operation["id"],))

    def event(self, connection, place: str, path: str | None, kind: str, details: dict):
        connection.execute("INSERT INTO events(place,path,kind,at,details) VALUES(?,?,?,?,?)",
                           (place, path, kind, time.time(), json.dumps(details)))

    def archive(self, connection, source: str):
        source_hash = digest(source)
        connection.execute("INSERT OR IGNORE INTO history VALUES(?,?,?)",
                           (source_hash, source, time.time()))
        return source_hash

    @staticmethod
    def _check_record_size(record):
        if len(json.dumps(record, ensure_ascii=False).encode("utf-8")) > MAX_RECORD_BYTES:
            raise _RecordTooLarge("Script record exceeds the 16 MB bridge limit; edit or split it in Studio")

    def normalize(self, record: dict) -> dict:
        if not isinstance(record, dict) or not isinstance(record.get("metadata", {}), dict):
            raise ValueError("Expected a script record with object metadata")
        self._check_record_size(record)
        if not isinstance(record.get("instance_path"), str):
            raise ValueError("Expected an instance path")
        path = safe_relative(record["path"])
        if not path.endswith(".luau") or not isinstance(record["source"], str):
            raise ValueError("Expected a Luau source record")
        metadata = record.get("metadata", {})
        if "~" in path and not _script_guid(path, metadata) and not metadata.get("ambiguous"):
            raise ValueError("Ordinal paths must remain ambiguous")
        if "script_guid" in metadata and "~" not in path:
            raise ValueError("Script GUID requires an identified filename")
        native = record.get("native_path")
        return {
            "path": path, "source": record["source"],
            "instance_path": record["instance_path"],
            "metadata": record.get("metadata", {}),
            "native_path": safe_relative(native) if native else None,
            "sync_status": str(record.get("sync_status", "NotSynced")),
        }

    def _validated_record(self, raw):
        record = self.normalize(raw)
        if record != raw:
            self._check_record_size(record)
        return record

    @staticmethod
    def _edit_never_saved(connection, place, session, record, base):
        """Whether the base is an edit that an earlier session took, and this one opened with a text the place had
        before. Studio left without saving the place."""
        if record["source"] == base:
            return False
        taken = connection.execute("""SELECT baseline FROM operations WHERE place=? AND path=? AND session<>?
            AND state='applied' AND source_hash=? AND (local_base_hash IS NULL OR local_base_hash=source_hash)
            ORDER BY rowid DESC LIMIT 1""", (place, record["path"], session, digest(base))).fetchone()
        return bool(taken) and (taken["baseline"] == record["source"] or connection.execute(
            """SELECT 1 FROM events WHERE place=? AND path=? AND kind IN ('added','changed')
               AND json_extract(details,'$.hash')=? LIMIT 1""",
            (place, record["path"], digest(record["source"]))).fetchone() is not None)

    def _keep_unsaved_edit(self, connection, place, session, record, local, newer):
        """The edit is pending again. After a crash it is sent by itself. Whoever closed the place without saving may
        have wanted to drop it, so then it waits for an answer. A file held or saved again since (`newer`) follows its
        own rule: only the base was wrong, and a merge against it would undo the edit."""
        path, now, source_hash = record["path"], time.time(), digest(local)
        self.set_file_base(connection, place, path, record["source"], session, record["metadata"].get("instance_id"))
        resend = newer or self.after_crash.get(place) == session
        connection.execute("INSERT OR REPLACE INTO autosync VALUES(?,?,?,?,?,?,NULL)",
                           (place, path, source_hash, now, "waiting" if resend else "blocked", "" if resend else UNSAVED_EDIT))
        if not resend:
            connection.execute("""INSERT OR REPLACE INTO deferred_edits(place,path,base_hash,source_hash,created,state,detail)
                VALUES(?,?,?,?,?,'conflict',?)""", (place, path, digest(record["source"]), source_hash, now, UNSAVED_EDIT))
        self.event(connection, place, path, "edit_not_saved", {"hash": source_hash, "sent_again": resend})

    @staticmethod
    def _waits_for_answer(connection, place, path, source_hash):
        return connection.execute("""SELECT 1 FROM deferred_edits WHERE place=? AND path=? AND source_hash=?
            AND state='conflict' AND detail=?""", (place, path, source_hash, UNSAVED_EDIT)).fetchone() is not None

    def apply_record(self, connection, place: str, record: dict, *, snapshot=False, observed=True, prevalidated=False,
                     write=write_now, local=UNREAD, mirrored=UNREAD, initial_session=UNREAD):
        """apply_snapshot passes `write` to overlap file writes, plus the local file and Source mirror
        contents it has already read. True when the script is new in the list of the place."""
        if not prevalidated:
            record = self._validated_record(record)
        if initial_session is UNREAD:
            key = (place, record["path"])
            collision = connection.execute("SELECT path FROM scripts WHERE place=? AND path=? COLLATE NOCASE", key).fetchone()
            if collision and collision["path"] != record["path"]:
                raise ValueError("Case-insensitive file collision; change blocked")
            old = connection.execute("SELECT instance_path,hash,metadata,native_path,sync_status FROM scripts "
                                     "WHERE place=? AND path=?", key).fetchone()
        else:
            # _first_snapshot already checked every incoming path and the empty tables in this transaction.
            old = None
        source_hash = self.archive(connection, record["source"])
        work_file = self.work_file(place, record["path"])
        if observed:
            self.observe_operations(connection, place, record, snapshot)
        # Here and not at the hand-out, which the Rust bridge also does.
        blocked = self.package_delivery_block(place, record["metadata"])
        if blocked:
            self._withdraw(connection, place, record["path"], blocked)
        if initial_session is UNREAD:
            base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?", key).fetchone()
            session = connection.execute("SELECT session FROM sessions WHERE place=?", (place,)).fetchone()
            identity = connection.execute("SELECT * FROM file_identities WHERE place=? AND path=?", key).fetchone()
            held = connection.execute("SELECT 1 FROM leases WHERE place=? AND path=?", key).fetchone()
        else:
            base = identity = held = None
            session = initial_session
        if local is UNREAD:
            local = read_local(work_file)
        edited = bool(base) and not same_code(local, base["source"])
        replaced_identity = bool(identity and session and identity["session"] == session["session"]
                                 and identity["instance_id"] != record["metadata"].get("instance_id", "")
                                 and (held or edited))
        if record["metadata"].get("script_guid") and (held or edited):
            # Even identical sources cannot establish a pending edit's owner after reconnect.
            replaced_identity = (not identity or not session or identity["session"] != session["session"]
                                 or identity["instance_id"] != record["metadata"]["instance_id"])
        if isinstance(local, str) and local != record["source"]:
            self.archive(connection, local)
        # Only the first inventory of a session: what it shows later was changed in Studio while it was open.
        reopened = identity and session and identity["session"] not in ("", session["session"])
        if (snapshot and base and reopened and not replaced_identity
                and isinstance(local, str) and not same_code(local, record["source"])
                and self._edit_never_saved(connection, place, session["session"], record, base["source"])):
            self._keep_unsaved_edit(connection, place, session["session"], record, local, bool(held) or edited)
        elif not replaced_identity and ((not held and (not edited if base else local is None)) or local == record["source"]
                                        or (base and same_code(local, record["source"]))):
            # A file with the code of the place and other line endings stays as its editor saved it.
            if not same_code(local, record["source"]) or base and not held and local == base["source"] != record["source"]:
                write(work_file, record["source"], 0o644, previous=local)
            self.set_file_base(connection, place, record["path"], record["source"],
                               session["session"] if session else "", record["metadata"].get("instance_id"),
                               current=(base, identity))
        elif not replaced_identity and not held and base is None and same_but_line_endings(local, record["source"]):
            # Without a base no later save would be sent, and line endings alone are no edit to keep. A file that is
            # open elsewhere waits for the next inventory: it must not hold up the scripts that came with it.
            self.set_file_base(connection, place, record["path"], record["source"],
                               session["session"] if session else "", record["metadata"].get("instance_id"),
                               current=(base, identity))
            write(work_file, record["source"], 0o644, previous=local,
                  refused=functools.partial(self._unbind, connection, place, record["path"]))
        elif not replaced_identity and base and same_code(base["source"], record["source"]) and session:
            # Instance IDs are local to an observer session. On an unchanged full reconnect the
            # preserved source base can be bound to the new identity.
            self.set_file_base(connection, place, record["path"], record["source"],
                               session["session"], record["metadata"].get("instance_id"), current=(base, identity))
        source_file = self.source_file(place, record["path"])
        if not old or old["hash"] != source_hash or (read_mirror(source_file) if mirrored is UNREAD else mirrored) != record["source"]:
            if old:  # search rows match scripts rows one to one
                self._unindex(connection, place, record["path"])
            connection.execute("INSERT INTO search VALUES(?,?,?)", (place, record["path"], record["source"]))
            # A mirror copy torn by a power loss differs, so it gets rewritten here.
            write(source_file, record["source"], 0o444, durable=False)
            self.event(connection, place, record["path"], "changed" if old else "added", {"hash": source_hash})
        metadata = json.dumps(record["metadata"], sort_keys=True)
        if old and (old["instance_path"], old["hash"], old["metadata"], old["native_path"], old["sync_status"]) == (
                record["instance_path"], source_hash, metadata, record["native_path"], record["sync_status"]):
            connection.execute("UPDATE scripts SET updated=? WHERE place=? AND path=?", (time.time(), place, record["path"]))
        else:
            connection.execute("INSERT OR REPLACE INTO scripts VALUES(?,?,?,?,?,?,?,?,?)", (
                place, record["path"], record["instance_path"], record["source"], source_hash,
                metadata, record["native_path"], record["sync_status"], time.time(),
            ))
        return old is None

    def _first_snapshot(self, connection, place, records, pool):
        """An empty index and two absent trees. Record the same bases, identities and history, then create
        the files in bounded groups without opening thousands of missing paths or interleaving SQLite calls."""
        root = self.root / "studio" / place
        if (not records or not connection.in_transaction or os.path.lexists(root / "Files")
                or os.path.lexists(root / "Source") or is_link(root.parent) or is_link(root)):
            return False
        for table in ("scripts", "file_bases", "file_identities", "leases", "operations"):
            if connection.execute(f"SELECT 1 FROM {table} WHERE place=? LIMIT 1", (place,)).fetchone():
                return False
        session = connection.execute("SELECT session FROM sessions WHERE place=?", (place,)).fetchone()
        directories, writes = {self.root: self.root.stat()}, {}

        def plan(path, source, mode, *, durable=True, previous=UNREAD):
            parent = path.parent
            if parent not in directories:
                if not parent.is_relative_to(self.root):
                    raise FileChanged(f"Unexpected path during initial inventory: {path}")
                missing = []
                while parent not in directories:
                    missing.append(parent)
                    parent = parent.parent
                for directory in reversed(missing):
                    if not os.path.samestat(directories[directory.parent], directory.parent.lstat()):
                        raise FileChanged(f"Folder changed while creating {directory}")
                    directory.mkdir(exist_ok=True)
                    info = directory.lstat()
                    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        raise FileChanged(f"Linked folder during initial inventory: {directory}")
                    directories[directory] = info
            writes.setdefault(path.parent, []).append((path, source, mode, durable, previous))

        def create(group):
            parent, entries = group
            info = directories[parent]
            folder = None if os.name == "nt" else os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if folder is not None and not os.path.samestat(info, os.fstat(folder)):
                    raise FileChanged(f"Folder changed during initial inventory: {parent}")
                for path, source, mode, durable, previous in entries:
                    atomic_write(path, source, mode, durable=durable, previous=previous, new_parent=(folder, info))
                if not os.path.samestat(info, parent.lstat()):
                    raise FileChanged(f"Folder changed during initial inventory: {parent}")
            finally:
                if folder is not None:
                    os.close(folder)

        scripts = iter(records)
        while batch := list(islice(scripts, 16 * SNAPSHOT_WRITERS)):
            for record in batch:
                self.apply_record(connection, place, record, snapshot=True, prevalidated=True, observed=False,
                                  write=plan, local=None, mirrored=None, initial_session=session)
            groups = ((parent, entries[i:i + 8]) for parent, entries in writes.items() for i in range(0, len(entries), 8))
            for _ in pool.map(create, groups):
                pass
            writes.clear()
        return True

    def apply_snapshot(self, connection, place, records, *, prevalidated=False):
        """Overlaps file reads and synced writes on a thread pool. Each record reads its own files before
        writing them, so no two paths may name the same file. All writes finish before the transaction commits."""
        if not prevalidated:
            records = self.validate_records(connection, place, records, snapshot=True)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=SNAPSHOT_WRITERS) as pool:
            if self._first_snapshot(connection, place, records, pool):
                return
            writes = deque()

            def write(*arguments, refused=None, **options):
                if len(writes) >= 4 * SNAPSHOT_WRITERS:
                    pending, on_refusal = writes.popleft()
                    finish_write(pending.result, on_refusal)
                writes.append((pool.submit(atomic_write, *arguments, **options), refused))

            def read(pair):
                return read_local(pair[0]), read_mirror(pair[1])

            observed = not connection.in_transaction or connection.execute(
                "SELECT 1 FROM operations WHERE place=? LIMIT 1", (place,)).fetchone() is not None
            scripts = iter(records)
            while batch := list(islice(scripts, 32)):
                pairs = ((self.work_file(place, r["path"]), self.source_file(place, r["path"])) for r in batch)
                contents = list(pool.map(read, pairs))
                for record, (local, mirrored) in zip(batch, contents):
                    self.apply_record(connection, place, record, snapshot=True, prevalidated=True, observed=observed,
                                      write=write, local=local, mirrored=mirrored)
                del contents
            for pending, refused in writes:
                finish_write(pending.result, refused)

    @staticmethod
    def _unindex(connection, place, path):
        """Finds the row by the words of its path: comparing the columns reads every script of the game."""
        phrase = 'path:"' + path.replace('"', '""') + '"'
        rows = [row[0] for row in connection.execute("SELECT rowid,place,path FROM search WHERE search MATCH ?", (phrase,))
                if (row[1], row[2]) == (place, path)]
        if rows:
            connection.executemany("DELETE FROM search WHERE rowid=?", [(row,) for row in rows])
        else:  # a path without any word
            connection.execute("DELETE FROM search WHERE place=? AND path=?", (place, path))

    def remove_record(self, connection, place, path):
        """True when the list of the place had this script."""
        old = connection.execute("SELECT source FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
        if not old:
            return False
        self._withdraw(connection, place, path, "Script removed before this edit was sent")
        self.archive(connection, old["source"])
        work_file = self.work_file(place, path)
        local = read_local(work_file)
        base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?", (place, path)).fetchone()
        held = connection.execute("SELECT 1 FROM leases WHERE place=? AND path=?", (place, path)).fetchone()
        if isinstance(local, str):
            self.archive(connection, local)
        if (not held and base and same_code(local, base["source"])
                and not connection.execute("""SELECT 1 FROM operations WHERE place=? AND path=?
                    AND state='applied' AND observed=0 LIMIT 1""", (place, path)).fetchone()
                and remove_clean_file(work_file, local)):
            prune_empty_directories(work_file.parent, self.root / "studio" / place / "Files")
            connection.execute("DELETE FROM file_bases WHERE place=? AND path=?", (place, path))
            connection.execute("DELETE FROM file_identities WHERE place=? AND path=?", (place, path))
            connection.execute("DELETE FROM autosync WHERE place=? AND path=?", (place, path))
        connection.execute("DELETE FROM scripts WHERE place=? AND path=?", (place, path))
        self._unindex(connection, place, path)
        snapshot = self.source_file(place, path)
        if os.name == "nt" and snapshot.exists():
            snapshot.chmod(stat.S_IWRITE | stat.S_IREAD)
        snapshot.unlink(missing_ok=True)
        prune_empty_directories(snapshot.parent, self.root / "studio" / place / "Source")
        self.event(connection, place, path, "removed", {})
        return True

    def receive_console(self, payload: dict) -> dict:
        """Lines from the Edit, Play server and Play client DataModels. Kept outside the sync transaction
        and its lock so logging never delays a script write."""
        place = self.place_name(payload.get("place_id"))
        source = payload.get("source")
        lines = payload.get("lines")
        if source not in CONSOLE_SOURCES or not isinstance(lines, list) or len(lines) > CONSOLE_BATCH_LIMIT:
            raise ValueError("Invalid console batch")
        rows = []
        for line in lines:
            if not isinstance(line, dict) or not isinstance(line.get("text"), str):
                raise ValueError("Invalid console line")
            at = line.get("at")
            level = line.get("level") if line.get("level") in CONSOLE_LEVELS else "output"
            rows.append((place, float(at) if isinstance(at, (int, float)) else time.time(), source, level,
                         line["text"][:CONSOLE_TEXT_LIMIT]))
        dropped = payload.get("dropped")
        if isinstance(dropped, int) and dropped > 0:
            rows.append((place, time.time(), source, "warning",
                         f"[StudioWorkflow] {dropped} console lines were dropped (Studio printed faster than they could be sent)"))
        with self.connect(durable=False) as connection:
            connection.executemany("INSERT INTO console(place,at,source,level,text) VALUES(?,?,?,?,?)", rows)
            last = connection.execute("SELECT MAX(seq) FROM console").fetchone()[0] or 0
            connection.execute("DELETE FROM console WHERE place=? AND seq <= (SELECT seq FROM console WHERE place=? "
                               "ORDER BY seq DESC LIMIT 1 OFFSET ?)", (place, place, CONSOLE_KEEP))
        return {"ok": True, "seq": last}

    def console(self, place: str, since: int | None = None, levels=None, source: str | None = None,
                contains: str | None = None, limit: int = 100) -> dict:
        """`since` is a previous answer's `next`. Repeated lines are folded into one with a count."""
        if place not in self.config["places"]:
            raise ValueError("Unknown place")
        query = "SELECT seq,at,source,level,text FROM console WHERE place=? AND seq>?"
        since = since or 0
        arguments = [place, since]
        if levels:
            query += f" AND level IN ({','.join('?' * len(levels))})"
            arguments += list(levels)
        if source:
            query += " AND source=?"
            arguments.append(source)
        if contains:
            query += " AND instr(lower(text), lower(?)) > 0"
            arguments.append(contains)
        try:
            with self.connect() as connection:
                last = connection.execute("SELECT MAX(seq) FROM console WHERE place=?", (place,)).fetchone()[0] or 0
                if since > last:  # the index was recreated and its numbers started again
                    arguments[1] = since = 0
                rows = connection.execute(query + " ORDER BY seq", arguments).fetchall()
                edit = [row["at"] for row in rows if row["source"] == "edit"]
                played = connection.execute(
                    "SELECT at,level,text FROM console WHERE place=? AND source IN ('server','client') AND at>=? AND at<=?",
                    (place, min(edit) - CONSOLE_ECHO_SECONDS, max(edit) + CONSOLE_ECHO_SECONDS)).fetchall() if edit else []
        except sqlite3.OperationalError as error:  # read-only open of a database not yet migrated
            if "no such table" not in str(error):
                raise
            rows, last, played = [], 0, []
        if played:
            # During Play the Edit Output also shows Play lines, so the Edit side forwards each one again.
            # Keep the line under the DataModel that printed it.
            moments = {}
            for row in played:
                moments.setdefault((row["level"], row["text"]), []).append(row["at"])
            for times in moments.values():
                times.sort()

            def echo(row):
                times = moments.get((row["level"], row["text"]))
                if row["source"] != "edit" or not times:
                    return False
                index = bisect.bisect_left(times, row["at"] - CONSOLE_ECHO_SECONDS)
                return index < len(times) and times[index] <= row["at"] + CONSOLE_ECHO_SECONDS

            rows = [row for row in rows if not echo(row)]
        folded, index = [], {}
        for row in rows:
            key = (row["source"], row["level"], row["text"])
            if key in index:
                index[key]["count"] += 1
                index[key]["last_at"] = row["at"]
                continue
            entry = {"seq": row["seq"], "at": row["at"], "source": row["source"], "level": row["level"],
                     "text": row["text"], "count": 1}
            index[key] = entry
            folded.append(entry)
        result = {"place": place, "lines": folded[-limit:] if limit else folded, "total": len(rows),
                  "next": max(last, rows[-1]["seq"] if rows else 0)}
        if limit and len(folded) > limit:
            result["omitted"] = len(folded) - limit
            result["note"] = f"{len(folded) - limit} older distinct lines omitted; filter by level or contains"
        if not rows and not last:
            result["note"] = ("No console output recorded yet. Output is forwarded by the StudioWorkflow plugin "
                              "while Studio has the place open (Edit and Play).")
        for entry in folded:
            if entry["count"] == 1:
                del entry["count"]
        return result

    def resolve_client(self, endpoint, payload, port, server_port):
        """The Studio process behind this open loopback request: (pid, creation time, exe name) or None.

        Looked up on every snapshot start, and on heartbeats until it succeeds once for the session, less
        and less often. The request body never supplies a PID."""
        session = payload.get("session")
        if (endpoint not in ("/snapshot/start", "/heartbeat") or payload.get("protocol_version") != 3
                or not isinstance(session, str) or session.startswith("tc")):
            return None
        try:
            known = self.studio_clients.get(self.place_name(payload.get("place_id")))
        except ValueError:
            return None
        if (endpoint == "/heartbeat" and known and known["session"] == session
                and (known["client"] or time.monotonic() < known["retry"])):
            return None
        from .bridge_ports import studio_client
        return studio_client(port, server_port)

    def _track_studio(self, endpoint, payload, client):
        """Keep the shared registry current. It only informs other workspaces, so a failure changes nothing here."""
        session = payload["session"]
        if payload.get("protocol_version") != 3 or session.startswith("tc"):
            return
        from . import studio_registry
        place = self.place_name(payload["place_id"])
        place_id = int(self.config["places"][place]["place_id"])
        known = self.studio_clients.get(place)
        now = time.monotonic()
        try:
            if endpoint == "/disconnect":
                if known and known["session"] == session:
                    del self.studio_clients[place]
                    if known["client"]:
                        studio_registry.withdraw(*known["client"][:2])
                return
            if endpoint not in ("/snapshot/start", "/heartbeat"):
                return
            if known is None or known["session"] != session or client and client != known["client"]:
                known = self.studio_clients[place] = {
                    "session": session, "client": client, "refresh": now + studio_registry.REFRESH_SECONDS,
                    "retry": now + CLIENT_RETRY_SECONDS, "delay": CLIENT_RETRY_SECONDS}
                if client:
                    studio_registry.announce(*client[:2], place_id)
            elif not known["client"]:
                if now >= known["retry"]:
                    known["delay"] = min(known["delay"] * 2, CLIENT_RETRY_LIMIT_SECONDS)
                    known["retry"] = now + known["delay"]
            elif now >= known["refresh"]:
                known["refresh"] = now + studio_registry.REFRESH_SECONDS
                try:
                    studio_registry.refresh(*known["client"][:2])
                except FileNotFoundError:
                    studio_registry.announce(*known["client"][:2], place_id)
        except (OSError, ValueError, ImportError):
            pass

    @staticmethod
    def _studio_gone(row):
        """True only when the Studio process recorded for this session has verifiably exited."""
        if row["session"].startswith("tc") or not row["client_pid"] or not row["client_started"]:
            return False
        from .bridge_recovery import _identity
        try:
            identity = _identity(row["client_pid"])
        except (OSError, RuntimeError, ValueError, ImportError):
            return False
        return identity is None or bool(identity[1]) and identity[1] != row["client_started"]

    def try_receive(self, endpoint, payload, client=None):
        """Return None when the HTTP client must retry the same request."""
        key = self._request_key(payload) if payload["protocol_version"] == 3 else None
        if key is not None:
            with self.busy_activity_lock:
                if key in self.active_requests:
                    return None
                self.active_requests.add(key)
        try:
            if not self.lock.acquire(timeout=0.05):
                return self.busy_heartbeat_response(endpoint, payload)
            try:
                return self.receive(endpoint, payload, client)
            except IndexBusy:
                return None
            finally:
                self.lock.release()
        finally:
            # A successful delivery is visible in request_results before this reservation ends.
            if key is not None:
                with self.busy_activity_lock:
                    self.active_requests.remove(key)

    def receive(self, endpoint: str, payload: dict, client=None) -> dict:
        """`client` is what resolve_client() proved about the caller, never something the caller sent."""
        with self.lock:
            try:
                cached = self.cached_response(endpoint, payload)
                if cached is not None:
                    return cached
                # Committed on its own, so rejecting a stale request cannot roll back the fact that the
                # previous inventory is no longer usable.
                self.observe_liveness(endpoint, payload)
            except sqlite3.OperationalError as error:
                if not index_busy(error):
                    raise
                # The observer did call in. Remember it, or a heartbeat that expires while another
                # process holds the index would discard a current inventory on the next request.
                self.note_busy_request(endpoint, payload)
                raise IndexBusy("The local index is busy (database is locked); retry the request") from error
            try:
                try:
                    result = self.receive_transaction(endpoint, payload, durable=endpoint == "/instance/result", client=client)
                except DeliveryNeedsSync:
                    result = self.receive_transaction(endpoint, payload, client=client)
                if (endpoint in ("/snapshot/start", "/snapshot/finish", "/disconnect")
                        and not result.get("retry") and "complete" not in result and not result.get("ignored")):
                    place = self.place_name(payload["place_id"])
                    if endpoint != "/snapshot/finish":
                        with self.recovery_lock:
                            pending = self.handoffs.get(place)
                            owner = payload["session"], payload.get("epoch", 0)
                            if pending and (endpoint == "/disconnect" or pending["owner"] != owner):
                                self.handoffs.pop(place)
                    self._signal_recovery(place)
                if not result.get("retry") and not result.get("ignored"):
                    self._track_studio(endpoint, payload, client)
                return result
            except (OSError, sqlite3.Error):
                if endpoint in ("/changes", "/record/chunk", "/snapshot/finish"):
                    place = self.place_name(payload["place_id"])
                    with self.connect() as connection:
                        current = connection.execute("SELECT session,epoch FROM sessions WHERE place=?", (place,)).fetchone()
                        if current and (current["session"], current["epoch"]) == (payload["session"], payload.get("epoch", 0)):
                            self.invalidate_inventory(connection, place, "Inbound update failed; full snapshot required")
                raise

    @staticmethod
    def _existing_names(connection, place, incoming, guids):
        """Existing paths that can collide with this batch. A non-ASCII name can fold to an ASCII one in either direction."""
        for row in connection.execute("""SELECT path FROM scripts WHERE place=?
                AND length(path)<>length(CAST(path AS BLOB))""", (place,)):
            yield row[0]
        for keys, condition in (
            ((key for key in incoming if key.isascii()), "path COLLATE NOCASE"),
            (iter(guids), "instr(path,'~g')>0 AND substr(path,instr(path,'~g')+2,32)"),
        ):
            while batch := list(islice(keys, 128)):
                values = ",".join("?" for _ in batch)
                for row in connection.execute(f"SELECT path FROM scripts WHERE place=? AND {condition} IN ({values})",
                                              (place, *batch)):
                    yield row[0]

    def validate_records(self, connection, place, records, deleted=(), snapshot=False):
        # SQLite rollback cannot undo file writes if a later record grows past the limit.
        normalized = [self._validated_record(record) for record in records]
        guids = set()
        for record in normalized:
            guid = record["metadata"].get("script_guid")
            if guid:
                if guid in guids:
                    raise ValueError("Duplicate script GUID")
                guids.add(guid)
        if guids:
            session = connection.execute("SELECT session,protocol_version,script_guids FROM sessions WHERE place=?", (place,)).fetchone()
            if not session or not _supports_guids(session):
                raise ValueError("Identified scripts require a GUID-aware observer")
        incoming = {}
        for path in chain((record["path"] for record in normalized), deleted):
            key = path_collision_key(path)
            if key in incoming:
                if incoming[key] == path:
                    raise ValueError("Duplicate script path; batch not activated")
                raise ValueError("Case-insensitive file collision; batch not activated")
            incoming[key] = path
            self.work_file(place, path)
            self.source_file(place, path)
        if incoming and not snapshot:
            for path in self._existing_names(connection, place, incoming, guids):
                replacement = incoming.get(path_collision_key(path))
                if replacement is not None and replacement != path:
                    raise ValueError("Case-insensitive file collision; batch not activated")
                if guids and replacement is None and "~g" in path and path.split("~g", 1)[1].split(".", 1)[0] in guids:
                    raise ValueError("Duplicate script GUID")
        return normalized

    @staticmethod
    def _script_count(connection, place):
        return connection.execute("SELECT count(*) FROM scripts WHERE place=?", (place,)).fetchone()[0]

    def apply_changes(self, connection, place, records, deleted=(), growth=None):
        """Takes and returns the record of _list_growth. A script that enters or leaves the list opens it."""
        growth = growth or {}
        since = time.time()
        added = sum(self.apply_record(connection, place, record, prevalidated=True)
                    for record in self.validate_records(connection, place, records, deleted))
        removed = sum(self.remove_record(connection, place, path) for path in deleted)
        if not (added or removed):
            return growth
        if "beat" not in growth:
            growth = {"before": self._script_count(connection, place) - added + removed, "since": since}
        return {**growth, "moved": time.time(), "beat": None}

    def receive_transaction(self, endpoint: str, payload: dict, *, durable=True, client=None) -> dict:
        """durable=False is fine for observations, since a power loss also ends the observer and its next
        snapshot rebuilds the inventory. Handing out an operation or package export raises DeliveryNeedsSync
        instead, so the delivery record survives a power loss and retries can recover the same receipt.
        """
        place = self.place_name(payload["place_id"])
        request_identity = self.request_identity(endpoint, payload)
        session_id = payload["session"]
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 100:
            raise ValueError("Invalid observer session")
        with self.lock, self.connect(durable=durable) as connection, self.path_batch():
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
            mode = payload.get("mode", "Edit")
            protocol_version = payload.get("protocol_version", 1)
            epoch = payload.get("epoch", 0)
            snapshot_id = payload.get("snapshot_id", "")
            inventory_id = current["inventory_id"] if current else None
            if not isinstance(snapshot_id, str) or len(snapshot_id) > 100:
                raise ValueError("Invalid snapshot identity")
            if current and current["session"] == session_id and epoch != current["epoch"]:
                raise ValueError("Stale observer epoch; start a fresh snapshot")
            growth = _list_growth(current) if current and current["session"] == session_id else {}

            def reply(body):
                now = time.time()
                if endpoint != "/disconnect":
                    connection.execute("UPDATE sessions SET heartbeat=? WHERE place=? AND session=? AND epoch=?", (
                        now, place, session_id, epoch,
                    ))
                    if endpoint != "/heartbeat":
                        self._keep_open(connection, place, growth, now)
                    if client:
                        connection.execute("""UPDATE sessions SET client_pid=?,client_started=?,client_name=?
                            WHERE place=? AND session=? AND epoch=?""", (*client, place, session_id, epoch))
                    code = payload.get("plugin_transport_error")
                    if (protocol_version == 3 and not session_id.startswith("tc")
                            and isinstance(code, str) and code in _PLUGIN_ERRORS):
                        saved = connection.execute("""
                            UPDATE sessions SET plugin_transport_error=?,plugin_error_reported=?
                            WHERE place=? AND session=? AND epoch=?
                        """, (code, now, place, session_id, epoch))
                        if saved.rowcount:
                            body["plugin_error_recorded"] = True
                    elif not session_id.startswith("tc") and endpoint in ("/heartbeat", "/snapshot/finish", "/changes"):
                        connection.execute("""UPDATE sessions SET plugin_transport_error=NULL,plugin_error_reported=NULL
                            WHERE place=? AND session=? AND epoch=? AND complete=1 AND plugin_transport_error IS NOT NULL""",
                            (place, session_id, epoch))
                body["epoch"] = epoch
                if endpoint.startswith("/snapshot/") or (endpoint == "/record/chunk" and payload.get("endpoint") == "/snapshot/batch"):
                    body["snapshot_id"] = snapshot_id
                if request_identity:
                    receipt = body
                    if endpoint in ("/heartbeat", "/operation/chunk") or "snapshot_id" in body:
                        receipt = dict(body, _inventory_id=inventory_id)
                    connection.execute("""DELETE FROM request_results WHERE rowid IN
                        (SELECT rowid FROM request_results WHERE created<? ORDER BY created LIMIT 64)""", (now - 120,))
                    connection.execute("INSERT OR REPLACE INTO request_results VALUES(?,?,?,?,?,?,?,?)", (
                        request_identity["place"], request_identity["session"], request_identity["epoch"],
                        request_identity["request_id"], request_identity["endpoint"], request_identity["request_hash"],
                        json.dumps(receipt, ensure_ascii=False, sort_keys=True), now,
                    ))
                return body

            if mode != "Edit" and endpoint in ("/snapshot/start", "/snapshot/manifest", "/snapshot/batch", "/snapshot/finish",
                                               "/changes", "/record/chunk"):
                raise ValueError("Source inventory requires Edit mode")
            if endpoint == "/snapshot/start":
                count = payload["count"]
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid snapshot count")
                if (current and current["session"] != session_id and protocol_version == 3
                        and ("epoch" not in payload or "mode" not in payload)):
                    raise ValueError("Changing observer requires an explicit epoch and Edit mode")
                if self._retired(connection, place, session_id):
                    raise ValueError("Observer session ended. Start a fresh session")
                if current and current["session"] != session_id and current["heartbeat"]:
                    now = time.time()
                    active = (now - current["heartbeat"] < self.config["heartbeat_timeout_seconds"]
                              or self.busy_request_keeps_session_alive(place, current, payload, now))
                    from_tc = current["session"].startswith("tc") and current["protocol_version"] == 3
                    to_plugin = not session_id.startswith("tc")
                    if from_tc and to_plugin:
                        if (protocol_version == 3 and current["mode"] == "Edit" and snapshot_id
                                and self._wait_for_handoff(place, current, request_identity)):
                            return {"ok": True, "retry": True, "retry_after_seconds": RECOVERY_MIN_INTERVAL}
                        raise ValueError("Another observer session is already active or its exit is unverified")
                    if active and self._studio_gone(current):
                        active = False  # a crashed Studio never said goodbye
                    if active and not (re.fullmatch(r"tc[0-9a-f]{2,24}-s[0-9]{1,20}", session_id)
                                       and protocol_version == 3 and not current["session"].startswith("tc")
                                       and closed_after(self.state, place, current["heartbeat"])):
                        raise ValueError("Another observer session is already active for this place")
                if snapshot_id and current and current["session"] == session_id and current["snapshot_id"] == snapshot_id:
                    if count != current["expected"]:
                        raise ValueError("Snapshot identity already has a different count")
                    answer = {"ok": True, "place": place, "complete": bool(current["complete"])}
                    if current["script_guids"]:
                        answer["script_guids"] = True
                    if accepted := self.accepted_capabilities({**payload, "capabilities": self.session_capabilities(current)}):
                        answer["capabilities"] = accepted
                    return reply(answer)
                if current and current["session"] != session_id:
                    self.after_crash.pop(place, None)
                    if current["heartbeat"] and not (current["session"] + session_id).startswith("tc"):
                        self.after_crash[place] = session_id
                if current and current["protocol_version"] == 3 and current["session"] != session_id:
                    connection.execute("INSERT OR IGNORE INTO retired_sessions VALUES(?,?)", (place, current["session"]))
                self.invalidate_inventory(connection, place, "Observer started a fresh snapshot", keep_queue=bool(
                    current and current["session"] == session_id and current["protocol_version"] == protocol_version == 3))
                # A client snapshot ID can be absent or reused after a reset in the same epoch.
                inventory_id = secrets.token_hex(16)
                growth = {"before": self._script_count(connection, place), "since": time.time()}
                connection.execute("""INSERT OR REPLACE INTO sessions(
                    place,session,heartbeat,complete,mode,expected,last_snapshot,protocol_version,epoch,snapshot_id,inventory_id,
                    list_growth) VALUES(?,?,?,0,?,?,0,?,?,?,?,?)""", (
                    place, session_id, time.time(), mode, count, protocol_version, epoch, snapshot_id, inventory_id,
                    json.dumps(growth),
                ))
                if current and current["session"] == session_id and current["plugin_transport_error"] in _PLUGIN_ERRORS:
                    connection.execute("UPDATE sessions SET plugin_transport_error=?,plugin_error_reported=? WHERE place=?",
                                       (current["plugin_transport_error"], current["plugin_error_reported"], place))
                if current and current["session"] == session_id and current["client_pid"] and not client:
                    connection.execute("UPDATE sessions SET client_pid=?,client_started=?,client_name=? WHERE place=?",
                                       (current["client_pid"], current["client_started"], current["client_name"], place))
                answer = {"ok": True, "place": place}
                if (protocol_version == 3 and not session_id.startswith("tc")
                        and _release_version(payload.get("plugin_version"))):
                    connection.execute("UPDATE sessions SET plugin_version=? WHERE place=?",
                                       (payload["plugin_version"], place))
                if protocol_version == 3 and payload.get("script_guids") is True and not session_id.startswith("tc"):
                    connection.execute("UPDATE sessions SET script_guids=1 WHERE place=?", (place,))
                    answer["script_guids"] = True
                if accepted := self.accepted_capabilities(payload):
                    connection.execute("UPDATE sessions SET capabilities=? WHERE place=?", (json.dumps(accepted), place))
                    answer["capabilities"] = accepted
                return reply(answer)
            if endpoint == "/disconnect":
                if protocol_version == 3 and ("epoch" not in payload or payload.get("mode") not in ("Edit", "Play")):
                    raise ValueError("Invalid observer disconnect")
                if not current or current["session"] != session_id:
                    if protocol_version == 3:
                        # Unload can arrive before an in-flight snapshot start.
                        connection.execute("INSERT OR IGNORE INTO retired_sessions VALUES(?,?)", (place, session_id))
                        return reply({"ok": True, "ignored": True})
                    raise ValueError("Observer must start a new complete snapshot")
                if current["protocol_version"] == 3 and protocol_version != 3:
                    raise ValueError("Invalid observer disconnect protocol")
                if current["unloaded"] or self._retired(connection, place, session_id):
                    return reply({"ok": True, "ignored": True})
                unloaded = (protocol_version == current["protocol_version"] == 3 and payload.get("unloaded") is True
                            and mode == current["mode"] == "Edit" and not session_id.startswith("tc"))
                self._end_session(connection, place, current, unloaded=unloaded)
                return reply({"ok": True})
            if not current or current["session"] != session_id:
                if endpoint in ("/operation/result", "/operation/results"):
                    return reply({"ok": True, "terminal": True, "snapshot_required": True})
                raise ValueError("Observer must start a new complete snapshot")
            if current["unloaded"] or (not current["heartbeat"] and self._retired(connection, place, session_id)):
                raise ValueError("Observer session ended. Start a fresh session")
            connection.execute("UPDATE sessions SET heartbeat=?, mode=? WHERE place=?",
                               (time.time(), payload.get("mode", "Edit"), place))
            if current["expected"] < 0 and endpoint in ("/snapshot/manifest", "/snapshot/batch", "/snapshot/finish",
                                                        "/record/chunk", "/changes"):
                raise ValueError("Observer must start a new complete snapshot")
            snapshot_request = endpoint in ("/snapshot/manifest", "/snapshot/batch", "/snapshot/finish") or (endpoint == "/record/chunk" and payload.get("endpoint") == "/snapshot/batch")
            if snapshot_request and current["snapshot_id"] != snapshot_id:
                raise ValueError("Stale snapshot identity; batch not activated")
            if snapshot_request and current["complete"]:
                answer = {"ok": True, "scripts": current["expected"], "complete": True}
                return reply(dict(answer, missing=[]) if endpoint == "/snapshot/manifest" else answer)
            if endpoint == "/record/chunk":
                position, total = payload["position"], payload["total"]
                target = payload["endpoint"]
                text = payload["text"]
                if (type(position) is not int or type(total) is not int
                        or not 1 <= position <= total <= MAX_RECORD_CHUNKS
                        or target not in ("/snapshot/batch", "/changes")
                        or not isinstance(text, str) or len(text.encode("utf-8")) > RECORD_CHUNK_BYTES):
                    raise ValueError("Invalid chunk")
                if target == "/changes" and not current["complete"]:
                    raise ValueError("Snapshot incomplete")
                transfer = (place, session_id, payload["transfer"])
                if connection.execute("""SELECT 1 FROM chunks WHERE place=? AND session=? AND transfer=?
                        AND (total<>? OR endpoint<>?) LIMIT 1""", (*transfer, total, target)).fetchone():
                    raise ValueError("Inconsistent chunks")
                connection.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,?,?,?)",
                                   (*transfer, position, total, target, text))
                # The primary key counts each validated position only once, including retries.
                received = connection.execute("SELECT count(*) FROM chunks WHERE place=? AND session=? AND transfer=?",
                                              transfer).fetchone()[0]
                if received == total:
                    chunks = connection.execute("SELECT text FROM chunks WHERE place=? AND session=? AND transfer=? ORDER BY position",
                                                transfer)
                    raw = json.loads("".join(item["text"] for item in chunks))
                    if target == "/snapshot/batch":
                        record = self.normalize(raw)
                        connection.execute("INSERT OR REPLACE INTO staging VALUES(?,?,?,?)", (place, session_id, record["path"], json.dumps(record)))
                    else:
                        growth = self.apply_changes(connection, place, [raw], growth=growth)
                    connection.execute("DELETE FROM chunks WHERE place=? AND session=? AND transfer=?", transfer)
                return reply({"ok": True, "received": received})
            if endpoint == "/snapshot/manifest":
                if "manifest" not in self.session_capabilities(current):
                    raise ValueError("Manifest was not negotiated")
                return reply({"ok": True, "missing": self._stage_manifest(connection, place, session_id, payload["entries"])})
            if endpoint == "/snapshot/batch":
                for raw in payload["scripts"]:
                    record = self.normalize(raw)
                    connection.execute("INSERT OR REPLACE INTO staging VALUES(?,?,?,?)",
                                       (place, session_id, record["path"], json.dumps(record)))
                return reply({"ok": True})
            if endpoint == "/snapshot/finish":
                if connection.execute("""SELECT 1 FROM chunks WHERE place=? AND session=?
                        AND endpoint='/snapshot/batch' LIMIT 1""", (place, session_id)).fetchone():
                    raise ValueError("Incomplete snapshot: record transfer still in progress")
                received = connection.execute("SELECT count(*) FROM staging WHERE place=? AND session=?",
                                              (place, session_id)).fetchone()[0]
                if received != current["expected"]:
                    raise ValueError(f"Incomplete snapshot: {received} / {current['expected']}")
                with closing(connection.execute("SELECT record FROM staging WHERE place=? AND session=?",
                                                (place, session_id))) as rows:
                    normalized = self.validate_records(
                        connection, place, (self._staged_record(connection, row["record"]) for row in rows), snapshot=True)
                paths = {record["path"] for record in normalized}
                before = {row["path"] for row in connection.execute("SELECT path FROM scripts WHERE place=?", (place,))}
                removed = sorted(before - paths)
                if removed:
                    replacements = {path_collision_key(path): path for path in paths}
                    for path in removed:
                        replacement = replacements.get(path_collision_key(path))
                        # Full inventories allow case-only renames, but never migrate Unicode spellings.
                        if replacement is not None and (replacement.casefold() != path.casefold() or
                                unicodedata.normalize("NFC", replacement) == unicodedata.normalize("NFC", path)):
                            raise ValueError("Unicode file collision; snapshot not activated")
                    for path in removed:
                        self.remove_record(connection, place, path)
                # Overlapped file access needs paths that cannot name the same file. A case-insensitive
                # file system may fold names that casefold keeps apart (dotless i and i), so those go in order.
                if len({unicodedata.normalize("NFC", path).upper() for path in paths}) == len(paths):
                    self.apply_snapshot(connection, place, normalized, prevalidated=True)
                else:
                    for record in normalized:
                        self.apply_record(connection, place, record, snapshot=True, prevalidated=True)
                self._requeue(connection, place, current)
                now = time.time()
                connection.execute("UPDATE sessions SET complete=1,last_snapshot=?,list_growth=? WHERE place=?", (
                    now, json.dumps({**growth, "moved": now}) if before != paths else None, place))
                connection.execute("DELETE FROM staging WHERE place=?", (place,))
                self.event(connection, place, None, "snapshot", {"scripts": received})
                return reply({"ok": True, "scripts": received})
            if endpoint == "/changes":
                if not current["complete"]:
                    raise ValueError("Complete the initial snapshot before sending changes")
                deleted = [safe_relative(path) for path in payload.get("deleted", [])]
                growth = self.apply_changes(connection, place, payload.get("scripts", []), deleted, growth)
                return reply({"ok": True})
            if endpoint == "/heartbeat":
                if not current["complete"] and current["expected"] < 0 and mode == "Edit" and protocol_version < 2 and "snapshot_incomplete" not in payload:
                    # Legacy observers start recovery only on an HTTP error.
                    raise ValueError("Observer must start a new complete snapshot")
                jobs = []
                transport_issues = []
                pause = self.outbound_pause(connection, place)
                restart_required = current["protocol_version"] < self.config.get("minimum_observer_protocol", 1)
                if current["complete"] and mode == "Edit" and not pause["paused"] and not restart_required:
                    jobs, transport_issues = self._hand_out(connection, place, current, payload, durable)
                exports = []
                if current["complete"] and mode == "Edit" and not restart_required and payload.get("package_exports") is True:
                    now = time.time()
                    connection.execute("""UPDATE package_exports SET state='failed',completed=?,detail=?
                        WHERE place=? AND state IN ('requested','delivered') AND created<?""",
                        (now, "Studio did not finish the export in time", place, now - PACKAGE_EXPORT_TIMEOUT_SECONDS))
                    request = connection.execute("SELECT id,package_id,source FROM package_exports WHERE place=? AND state='requested' ORDER BY created LIMIT 1",
                                                 (place,)).fetchone()
                    if request and not durable:
                        raise DeliveryNeedsSync()
                    if request:
                        exports.append(dict(request))
                        connection.execute("UPDATE package_exports SET state='delivered' WHERE id=?", (request["id"],))
                issues = [row["path"] + ": " + row["detail"] for row in connection.execute(
                    "SELECT path,detail FROM autosync WHERE place=? AND state='blocked' ORDER BY path LIMIT 3", (place,))]
                answer = reply({"ok": True, "complete": bool(current["complete"]), "operations": jobs, "package_exports": exports,
                        "snapshot_required": not bool(current["complete"]), "restart_required": restart_required,
                        "outbound_paused": pause["paused"], "pause_reason": pause["reason"],
                        "sync_issues": issues + transport_issues})
                # An instance request leaves once. Its payload must never enter a replayable heartbeat receipt.
                if self.instance_routes and current["complete"] and not jobs and not exports and not restart_required:
                    if item := bridge_instances.hand_out(self, connection, place, payload, durable):
                        answer["instance_request"] = item
                return answer
            if endpoint == "/instance/result":
                return reply(bridge_instances.settle(self, connection, place, current, payload))
            if endpoint == "/operation/chunk":
                if self.outbound_pause(connection, place)["paused"]:
                    raise ValueError("Outbound delivery is paused")
                if not current["complete"] or payload.get("mode", "Edit") != "Edit":
                    raise ValueError("Operation transfer requires a complete snapshot in Edit mode")
                if current["protocol_version"] < self.config.get("minimum_observer_protocol", 1):
                    raise ValueError("Restart Studio to load the required observer protocol")
                operation = connection.execute("SELECT * FROM operations WHERE id=? AND place=? AND session=? AND epoch=? AND state='delivered'",
                                               (payload["id"], place, session_id, current["epoch"])).fetchone()
                if not operation:
                    raise ValueError("Unknown or expired operation transfer")
                _delivery_guid(connection, operation)
                serialized = json.dumps({key: operation[key] for key in ("baseline", "source")}, ensure_ascii=False)
                total = (len(serialized) + OPERATION_CHUNK_CHARACTERS - 1) // OPERATION_CHUNK_CHARACTERS
                position = payload["position"]
                if type(position) is not int or not 1 <= position <= total:
                    raise ValueError("Invalid operation chunk position")
                connection.execute("UPDATE operations SET activity_at=? WHERE id=?", (time.time(), payload["id"]))
                offset = (position - 1) * OPERATION_CHUNK_CHARACTERS
                return reply({"id": payload["id"], "position": position, "total": total,
                        "text": serialized[offset:offset + OPERATION_CHUNK_CHARACTERS]})
            if endpoint == "/operation/result":
                return reply(self._settle_operation(connection, place, current, payload))
            if endpoint == "/operation/results":
                results = payload["results"]
                if (not isinstance(results, list) or not 1 <= len(results) <= OPERATION_BATCH
                        or not all(isinstance(result, dict) for result in results)):
                    raise ValueError("Invalid operation results")
                settled = [dict(self._settle_operation(connection, place, current, result), id=result["id"])
                           for result in results]
                return reply({"ok": True, "terminal": True, "results": settled,
                              "snapshot_required": any(answer.get("snapshot_required") for answer in settled)})
            if endpoint == "/package/chunk":
                export = connection.execute("SELECT * FROM package_exports WHERE id=? AND place=?", (payload.get("id"), place)).fetchone()
                if not export or export["state"] != "delivered":
                    return reply({"ok": True, "terminal": True})
                if "error" in payload:
                    connection.execute("UPDATE package_exports SET state='failed',completed=?,detail=? WHERE id=?",
                                       (time.time(), str(payload["error"])[:500], export["id"]))
                    connection.execute("DELETE FROM package_chunks WHERE id=?", (export["id"],))
                    return reply({"ok": True})
                if payload.get("source", "place") != export["source"]:
                    connection.execute("UPDATE package_exports SET state='failed',completed=?,detail=? WHERE id=?",
                                       (time.time(), "Studio plugin is outdated; run init again and reopen Studio", export["id"]))
                    connection.execute("DELETE FROM package_chunks WHERE id=?", (export["id"],))
                    return reply({"ok": True, "terminal": True})
                position, total, text = payload.get("position"), payload.get("total"), payload.get("text")
                if (type(position) is not int or type(total) is not int or not 1 <= position <= total <= MAX_PACKAGE_CHUNKS
                        or not isinstance(text, str) or len(text) > PACKAGE_CHUNK_CHARACTERS):
                    raise ValueError("Invalid package chunk")
                if connection.execute("SELECT 1 FROM package_chunks WHERE id=? AND total<>? LIMIT 1",
                                      (export["id"], total)).fetchone():
                    raise ValueError("Inconsistent package chunks")
                connection.execute("INSERT OR REPLACE INTO package_chunks VALUES(?,?,?,?)", (export["id"], position, total, text))
                received = connection.execute("SELECT count(*) FROM package_chunks WHERE id=?", (export["id"],)).fetchone()[0]
                if received == total:
                    chunks = connection.execute("SELECT text FROM package_chunks WHERE id=? ORDER BY position", (export["id"],))
                    try:
                        data = base64.b64decode("".join(chunk["text"] for chunk in chunks), validate=True)
                    except binascii.Error as error:
                        raise ValueError("Package export is not valid base64") from error
                    if not data.startswith(b"<roblox!"):
                        raise ValueError("Package export is not a binary Roblox model")
                    sha = hashlib.sha256(data).hexdigest()
                    output = self.state / "packages" / export["package_id"] / f"{sha}.rbxm"
                    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if not output.exists():
                        output.write_bytes(data)
                        output.chmod(0o600)
                    base_version = payload.get("base_version")
                    connection.execute("UPDATE package_exports SET state='done',completed=?,file=?,sha256=?,base_version=? WHERE id=?",
                                       (time.time(), str(output), sha, base_version if type(base_version) is int else None,
                                        export["id"]))
                    connection.execute("DELETE FROM package_chunks WHERE id=?", (export["id"],))
                return reply({"ok": True, "received": received})
            raise ValueError("Unknown endpoint")

    def _stage_manifest(self, connection, place, session, entries):
        """Stages scripts by the hash of their source and returns the paths whose source was never seen here."""
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise ValueError("Invalid snapshot manifest")
        missing = []
        for entry in entries:
            source_hash = entry.get("sha256")
            if "source" in entry or not isinstance(source_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", source_hash):
                raise ValueError("Invalid snapshot manifest")
            record = self.normalize(dict(entry, source=""))
            del record["source"]
            connection.execute("INSERT OR REPLACE INTO staging VALUES(?,?,?,?)",
                               (place, session, record["path"], json.dumps(dict(record, source_sha256=source_hash))))
            if not connection.execute("SELECT 1 FROM history WHERE hash=?", (source_hash,)).fetchone():
                missing.append(entry["path"])
        return missing

    @staticmethod
    def _staged_record(connection, text):
        """A staged record with its source, which a manifest entry leaves in the history."""
        record = json.loads(text)
        source_hash = record.pop("source_sha256", None)
        if source_hash is not None:
            row = connection.execute("SELECT source FROM history WHERE hash=?", (source_hash,)).fetchone()
            if not row:
                raise ValueError("Incomplete snapshot: the source of " + record["path"] + " was not sent")
            record["source"] = row["source"]
        return record

    def _hand_out(self, connection, place, current, payload, durable):
        """The queued operations this heartbeat takes, in order and recorded as delivered, and the reasons
        some cannot leave."""
        limit = payload.get("operation_limit", 1)
        if type(limit) is not int or not 1 <= limit <= OPERATION_BATCH:
            raise ValueError("Invalid operation limit")
        queued = connection.execute("""SELECT id FROM operations WHERE place=? AND session=? AND epoch=? AND state='queued'
            ORDER BY created,rowid LIMIT 64""", (place, current["session"], current["epoch"])).fetchall()
        if queued and not durable:
            raise DeliveryNeedsSync()
        jobs, issues, size = [], [], 0

        def close(row, state, result):
            connection.execute("UPDATE operations SET state=?,completed_at=?,result=? WHERE id=?",
                               (state, time.time(), json.dumps(result), row["id"]))

        for identifier, in queued:
            if len(jobs) == limit:
                break
            row = connection.execute("SELECT * FROM operations WHERE id=?", (identifier,)).fetchone()
            try:
                guid = _delivery_guid(connection, row)
            except ValueError:
                close(row, "rejected", {"write_attempted": False, "message": "Script identity or baseline changed"})
                continue
            job = dict(row)
            depends_on = json.loads(job.pop("depends_on"))
            handed = {earlier["id"] for earlier in jobs}
            after = [earlier for earlier in depends_on if earlier in handed]
            extra = {"script_guid": guid, "session": current["session"], "epoch": current["epoch"]} if guid else {}
            if after:
                extra["after"] = after
            job.update(extra)
            length = len(json.dumps(job, ensure_ascii=False).encode()) + 2  # and its separator in the list
            large = length > OPERATION_BATCH_BYTES
            if large and payload.get("operation_chunks") is not True:
                issues.append(row["path"] + ": Reopen Studio to load the installed plugin with large-source support")
                continue
            if row["created"] < time.time() - OPERATION_TIMEOUT_SECONDS:
                close(row, "expired", {"delivery": "not_delivered", "error": "Queue deadline elapsed"})
                continue
            states = {self._operation_state(connection, earlier) for earlier in depends_on if earlier not in handed}
            if states - {"applied", "queued", "delivered", "uncertain"}:
                close(row, "rejected", {"write_attempted": False, "code": "dependency_failed",
                                        "message": "A required module was not applied"})
                continue
            if states - {"applied"}:
                continue
            try:
                moved_on = self._file_moved_on(connection, row)
            except OSError:  # open elsewhere for a moment
                continue
            if moved_on:
                close(row, "expired", {"delivery": "not_delivered", "error": "The local file changed before this edit was sent"})
                continue
            if jobs and size + length > OPERATION_BATCH_BYTES:
                break
            if large:
                serialized = json.dumps({"baseline": row["baseline"], "source": row["source"]}, ensure_ascii=False)
                job = {key: row[key] for key in ("id", "path", "instance_id")} | extra
                job["chunks"] = (len(serialized) + OPERATION_CHUNK_CHARACTERS - 1) // OPERATION_CHUNK_CHARACTERS
            jobs.append(job)
            size += length
            connection.execute("UPDATE operations SET state='delivered',delivered_at=?,activity_at=? WHERE id=?",
                               (time.time(), time.time(), row["id"]))
        return jobs, issues

    @staticmethod
    def _operation_state(connection, identifier):
        row = connection.execute("SELECT state FROM operations WHERE id=?", (identifier,)).fetchone()
        return row["state"] if row else "missing"

    def _settle_operation(self, connection, place, current, reported):
        """Records what the observer reports about one operation, and returns the answer for it."""
        operation = connection.execute("SELECT * FROM operations WHERE id=? AND place=? AND session=?",
                                       (reported["id"], place, current["session"])).fetchone()
        if not operation or operation["state"] not in ("delivered", "uncertain", "applied", "rejected", "expired"):
            return {"ok": True, "terminal": True, "snapshot_required": not bool(current["complete"])}
        if "~g" in operation["path"] and operation["epoch"] != current["epoch"]:
            return {"ok": True, "terminal": True, "snapshot_required": True}
        if operation["state"] == "expired" and (json.loads(operation["result"]).get("delivery") in ("not_delivered", "epoch_fenced")
                                                or not operation["delivered_at"]):
            return {"ok": True, "terminal": True, "snapshot_required": not bool(current["complete"])}
        outcome = reported["outcome"]
        if outcome not in ("applied", "rejected"):
            raise ValueError("Invalid operation outcome")
        if operation["state"] in ("applied", "rejected"):
            if operation["state"] != outcome:
                self.invalidate_inventory(connection, place, "Conflicting terminal result needs a fresh snapshot")
                return {"ok": True, "terminal": True, "state": operation["state"], "snapshot_required": True}
            return {"ok": True}
        details = reported.get("details", {})
        if not isinstance(details, dict):
            raise ValueError("Operation details must be an object")
        now = time.time()
        connection.execute("UPDATE operations SET state=?,result=?,completed_at=? WHERE id=?",
                           (outcome, json.dumps(details), now, operation["id"]))
        # The rest of the same batch is still being applied, one file after the other.
        connection.execute("UPDATE operations SET activity_at=? WHERE place=? AND session=? AND epoch=? AND state='delivered'",
                           (now, place, current["session"], current["epoch"]))
        if outcome == "applied":
            self.advance_operation_base(connection, operation)
            remote = connection.execute("SELECT source,metadata FROM scripts WHERE place=? AND path=?", (place, operation["path"])).fetchone()
            metadata = json.loads(remote["metadata"]) if remote else {}
            if (remote and remote["source"] == operation["source"] and not metadata.get("ambiguous")
                    and metadata.get("instance_id") == operation["instance_id"]):
                details.update({"observed_sha256": operation["source_hash"] or digest(operation["source"]),
                                "observed_at": time.time()})
                connection.execute("UPDATE operations SET observed=1,result=? WHERE id=?", (json.dumps(details), operation["id"]))
        self.event(connection, place, operation["path"], outcome, {"operation": operation["id"]})
        return {"ok": True}

    def _readiness(self, connection, place):
        session = connection.execute("""
            SELECT s.*, CASE WHEN complete=0 AND expected>=0 THEN
                (SELECT count(*) FROM staging WHERE place=s.place AND session=s.session)
            END AS staged FROM sessions AS s WHERE place=?
        """, (place,)).fetchone()
        age = time.time() - session["heartbeat"] if session else None
        timeout = self.config["heartbeat_timeout_seconds"]
        ahead = age is not None and age <= -timeout  # the clock went back, and an observer that lives writes a new one
        if age is None or ahead or age >= timeout:
            state = "offline"
            reason = ("No observer session" if age is None else "The clock of this computer went back since the last "
                      "observer heartbeat, so nothing dates it" if ahead else self._offline_reason(place, session, age))
            if ahead or session and not session["heartbeat"]:
                age = None  # an ended session has no last heartbeat to date
        elif not session["complete"]:
            state = "refreshing"
            if session["mode"] != "Edit":
                reason = "Studio is playing. Return to Edit mode for a fresh snapshot"
            elif session["expected"] < 0:
                reason = "Waiting for a fresh snapshot"
            else:
                reason = "Receiving and activating the Studio inventory"
        elif session["mode"] != "Edit":
            state, reason = "play", "Studio is playing. Return to Edit mode"
        elif session["protocol_version"] < self.config.get("minimum_observer_protocol", 1):
            state, reason = "restart_required", "Restart Studio to load the required observer protocol"
        else:
            state, reason = "ready", "Complete inventory from an Edit-mode observer"
        info = {"place": place, "state": state, "reason": reason,
                "heartbeat_age_seconds": round(age, 1) if age is not None else None}
        if session and session["staged"] is not None:
            info["snapshot_progress"] = {"received_scripts": session["staged"],
                                         "expected_scripts": session["expected"]}
        if updating := self._updating(connection, place, session, state):
            info["updating"] = updating
        return session, info

    def _updating(self, connection, place, session, state):
        """How much of the list of scripts arrived, while the rest can still come."""
        growth = _list_growth(session)
        if state == "refreshing" and session["staged"] is not None:
            arrived = {"scripts": session["staged"], "of": session["expected"]}
        elif state == "ready" and "beat" in growth:
            arrived = {"scripts": self._script_count(connection, place)}
        else:
            return None
        if "since" in growth:
            arrived.update(before=growth["before"], seconds=round(max(0.0, time.time() - growth["since"]), 1))
        return {**arrived, **self._revision(connection, place, session)}

    def _revision(self, connection, place, session):
        """A name for the inventory as it is now. Another list, text or base never has the same one."""
        version = self._inventory_versions(connection).get(place)
        if version is None or not session or "inventory_id" not in session.keys():
            return {}
        return {"revision": digest(f"{session['inventory_id']}:{version}")[:12]}

    def _offline_reason(self, place, session, age):
        """Says who was last connected and how its session ended, not what Studio is doing now."""
        observer = "Team Create observer" if str(session["session"]).startswith("tc") else "Studio plugin"
        if not session["heartbeat"]:
            return f"Observer disconnected ({observer} session ended or was reset)"
        with self.busy_activity_lock:
            activity = self.busy_activity.get((place, session["session"], session["epoch"]))
        if activity and time.time() - activity["last"] < self.config["heartbeat_timeout_seconds"]:
            return (f"Observer heartbeat expired ({observer} is calling in, but the local index is busy and "
                    "its heartbeat cannot be recorded)")
        mode = session["mode"] if session["mode"] in ("Edit", "Play") else "unknown"
        detail = f"{observer} last seen {_span(age)} ago in {mode} mode"
        if observer == "Studio plugin" and closed_after(self.state, place, session["heartbeat"]):
            detail += "; studio-close confirmed that Studio left the place"
        return f"Observer heartbeat expired ({detail})"

    @staticmethod
    def _not_ready(info, **extra):
        return WorkspaceUnavailable(f"Studio {info['state']}: {info['reason']}",
                                    code="bridge_not_ready", hint=f"wait-ready --place {info['place']}",
                                    **info, **extra)

    def wait_ready(self, place, timeout=120, progress=None):
        if place not in self.config["places"]:
            raise ValueError("Unknown place alias; use a name from studio-workflow.json")
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Readiness timeout must be finite and nonnegative")
        deadline = time.monotonic() + timeout
        next_progress = 0
        with self.connect() as connection:
            while True:
                _, info = self._readiness(connection, place)
                if info["state"] == "ready":
                    return info
                now = time.monotonic()
                if now >= deadline:
                    raise self._not_ready(info, timed_out=True, timeout_seconds=timeout)
                if progress and now >= next_progress:
                    progress({"command": "wait-ready", **info})
                    next_progress = now + 2
                time.sleep(min(0.25, deadline - now))

    @staticmethod
    def _differing(connection, place, limit):
        """Known conflicts only, so status works with auto-sync off without opening every local file."""
        return [row["path"] for row in connection.execute("""SELECT b.path FROM file_bases b
            JOIN scripts s ON s.place=b.place AND s.path=b.path
            LEFT JOIN file_identities i ON i.place=b.place AND i.path=b.path
            LEFT JOIN sessions c ON c.place=b.place
            WHERE b.place=? AND (b.source<>s.source OR (i.session IS NOT NULL AND
                (i.session<>c.session OR i.instance_id<>COALESCE(json_extract(s.metadata,'$.instance_id'),''))))
            ORDER BY b.path LIMIT ?""", (place, limit))]

    def _inventory_summary(self, connection, place, session):
        """Script counts and known conflicts. It reads every script, so the answer is kept, in the index too,
        until a write raises the version of this place."""
        version = None
        if not connection.in_transaction:  # a rollback would give the same version to other contents
            try:
                row = connection.execute("SELECT version FROM inventory_versions WHERE place=?", (place,)).fetchone()
                version = row["version"] if row else None
            except sqlite3.OperationalError as error:  # read-only open of an index not yet migrated
                if "no such table" not in str(error):
                    raise
        key = version, session["session"] if session else None
        kept = self.inventory_summaries.get(place)
        if version is not None and kept and kept[0] == key:
            return kept[1]
        if version is not None and (summary := self._stored_summary(connection, place, key)):
            self.inventory_summaries[place] = key, summary
            return summary
        scripts = editable = guid = 0
        for row in connection.execute("SELECT metadata FROM scripts WHERE place=?", (place,)):
            metadata = json.loads(row["metadata"])
            scripts += 1
            if metadata.get("instance_id") and not metadata.get("ambiguous"):
                editable += 1
                guid += bool(metadata.get("script_guid"))
        summary = {"scripts": scripts, "editable": editable, "guid": guid, "differing": self._differing(connection, place, 20)}
        if version is not None:
            self.inventory_summaries[place] = key, summary
            self._store_summary(place, key, summary)
        return summary

    @staticmethod
    def _stored_summary(connection, place, key):
        try:
            row = connection.execute("SELECT summary FROM inventory_summaries WHERE place=? AND version=? AND session IS ?",
                                     (place, *key)).fetchone()
            summary = json.loads(row["summary"]) if row else None
        except sqlite3.OperationalError as error:  # read-only open of an index not yet migrated
            if "no such table" not in str(error):
                raise
            return None
        except ValueError:
            return None
        return summary if isinstance(summary, dict) and summary.keys() == {"scripts", "editable", "guid", "differing"} else None

    def _store_summary(self, place, key, summary):
        """Only a saving of time for the next process, so it never waits for the index."""
        if self.read_only:
            return
        try:
            with self.connect(durable=False) as connection:
                connection.execute("PRAGMA busy_timeout=0")
                try:
                    connection.execute("INSERT OR REPLACE INTO inventory_summaries VALUES(?,?,?,?)",
                                       (place, *key, json.dumps(summary)))
                    connection.commit()
                finally:
                    connection.execute("PRAGMA busy_timeout=3000")
        except sqlite3.OperationalError:
            pass

    def counters(self, place, connection=None):
        """How many scripts this place has, how many can receive edits and how many are identified by a GUID."""
        if connection is None:
            with self.connect() as connection:
                return self.counters(place, connection)
        session = connection.execute("SELECT session FROM sessions WHERE place=?", (place,)).fetchone()
        summary = self._inventory_summary(connection, place, session)
        return {name: summary[name] for name in ("scripts", "editable", "guid")}

    def _sync_issues(self, connection, place, limit=20, differing=None):
        issues = {row["path"]: dict(row) for row in connection.execute(
            "SELECT path,state,detail FROM autosync WHERE place=? AND state='blocked' ORDER BY path LIMIT ?",
            (place, limit))}
        for path in self._differing(connection, place, limit) if differing is None else differing:
            if len(issues) >= limit:
                break
            issues.setdefault(path, {"path": path, "state": "blocked", "detail": ""})
        for path, issue in issues.items():
            row = connection.execute("""SELECT b.source AS base,s.source AS studio,s.metadata,
                i.session AS file_session,i.instance_id,c.session FROM file_bases b
                LEFT JOIN scripts s ON s.place=b.place AND s.path=b.path
                LEFT JOIN file_identities i ON i.place=b.place AND i.path=b.path
                LEFT JOIN sessions c ON c.place=b.place WHERE b.place=? AND b.path=?""", (place, path)).fetchone()
            if not row:
                continue
            try:
                local = read_text(self.work_file(place, path))
            except (OSError, UnicodeError, ValueError):
                continue
            metadata = json.loads(row["metadata"]) if row["metadata"] else {}
            changed_identity = bool(row["file_session"] is not None and row["session"] is not None and
                                    (row["file_session"] != row["session"] or row["instance_id"] != metadata.get("instance_id", "")))
            diagnostic = source_diagnostic(row["base"], local, row["studio"], identity_changed=changed_identity)
            if not issue["detail"] or "identity changed" in issue["detail"] or "Studio and local versions changed" in issue["detail"]:
                issue["detail"] = diagnostic["detail"]
            if row["studio"] is not None and (changed_identity or row["base"] != row["studio"]):  # rebase makes no script
                issue["hint"] = f"rebase --place {place} --path {path}"
                if diagnostic["direction"] == "diverged":
                    issue["hint"] += " (if it conflicts, compare both versions, then rebase --keep local or --keep studio)"
            elif issue["detail"] == UNSAVED_EDIT:
                issue["hint"] = f"apply --place {place} --path {path}"
            issue.update({key: value for key, value in diagnostic.items() if key != "detail"})
        for row in self._deferred(connection, place):
            if row["state"] == "conflict" and len(issues) < limit:
                issues.setdefault(row["path"], {
                    "path": row["path"], "state": "blocked", "detail": row["detail"],
                    "hint": f"rebase --place {place} --path {row['path']}"})
        return list(issues.values())

    @staticmethod
    def _deferred(connection, place):
        try:
            return connection.execute("SELECT * FROM deferred_edits WHERE place=? ORDER BY created,path",
                                      (place,)).fetchall()
        except sqlite3.OperationalError as error:
            if index_busy(error):
                raise
            return []  # a read-only client can meet an index that no bridge has migrated yet

    def _status(self, connection, place: str | None = None, *, compact: bool = False) -> dict:
        result = {}
        for name in ([place] if place else self.config["places"]):
            session, readiness = self._readiness(connection, name)
            age = readiness["heartbeat_age_seconds"]
            state = readiness["state"]
            restart_required = bool(session and session["protocol_version"] < self.config.get("minimum_observer_protocol", 1))
            pause = self.outbound_pause(connection, name)
            sync_pending = connection.execute(
                "SELECT count(*) FROM autosync WHERE place=? AND state NOT IN ('synced','blocked')", (name,)).fetchone()[0]
            deferred = self._deferred(connection, name)
            waiting = {"waiting_edits": len(deferred),
                       "waiting_edit_paths": [row["path"] for row in deferred[:3]]} if deferred else {}
            if ("instances" in self.session_capabilities(session)
                    and bridge_instances.pending_write(connection, name, include_queued=True)):
                waiting["instance_unsettled"] = True

            if compact:
                item = {"state": state, **{key: readiness[key] for key in ("snapshot_progress", "updating") if key in readiness}}
                if state in ("offline", "refreshing", "play") and age is not None:
                    item["heartbeat_age_seconds"] = round(age, 1)
                if restart_required:
                    item["restart_required"] = True
                if pause["paused"]:
                    item["outbound_paused"] = True
                    if pause["reason"]:
                        item["pause_reason"] = pause["reason"]
                if sync_pending:
                    item["sync_pending"] = sync_pending
                blocked_count = connection.execute(
                    "SELECT count(*) FROM autosync WHERE place=? AND state='blocked'", (name,)).fetchone()[0]
                if blocked_count:
                    item["sync_issue_count"] = blocked_count
                    item["sync_issue_paths"] = [row["path"] for row in connection.execute(
                        "SELECT path FROM autosync WHERE place=? AND state='blocked' ORDER BY path LIMIT 3", (name,))]
                item.update(waiting)
                result[name] = item
                continue

            summary = self._inventory_summary(connection, name, session)
            scripts, eligible, identified = summary["scripts"], summary["editable"], summary["guid"]
            result[name] = {
                **readiness, "scripts": scripts, "transport": "local-plugin",
                **_observer_diagnostics(self.state, name, self.config["places"][name]["place_id"], session),
                "editable_scripts": eligible if state == "ready" and not pause["paused"] else 0,
                "ambiguous_scripts": scripts - eligible,
                "guid_identified_scripts": identified,
                "last_full_snapshot": session["last_snapshot"] if session else None,
                "auto_sync": self.config.get("auto_sync", False),
                "outbound_paused": pause["paused"], "pause_reason": pause["reason"],
                "restart_required": restart_required,
                "protocol_version": session["protocol_version"] if session else None,
                "sync_issues": self._sync_issues(connection, name, differing=summary["differing"]),
                "sync_pending": sync_pending, **waiting,
            }
            if (session and "client_pid" in session.keys() and session["client_pid"]
                    and not session["session"].startswith("tc")):
                result[name]["studio_process"] = {"pid": session["client_pid"], "started": session["client_started"]}
            reconnect = self.reconnect_status.get(name)
            if reconnect is not None:
                from .bridge_recovery import published
                result[name]["auto_reconnect"] = published(reconnect)
            if session and not session["session"].startswith("tc") and "plugin_transport_error" in session.keys():
                if "plugin_version" in session.keys() and _release_version(session["plugin_version"]):
                    result[name]["plugin_version"] = session["plugin_version"]
                if accepted := self.session_capabilities(session):
                    result[name]["capabilities"] = accepted
                if eligible < scripts:
                    result[name]["identity_warning"] = (
                        f"{scripts - eligible} scripts lack an unambiguous identity and cannot receive edits. "
                        "Check verify_sync.")
                code, reported = session["plugin_transport_error"], session["plugin_error_reported"]
                if state != "ready" and code in _PLUGIN_ERRORS and type(reported) in (int, float) and 0 < reported <= time.time():
                    result[name]["plugin_transport_error"] = code
                    since = int(time.time() - reported)
                    result[name]["plugin_error_reported_seconds_ago"] = since
                    result[name]["reason"] += f". Last plugin transport error reported {_span(since)} ago: {code}"
        return result

    def status(self, place: str | None = None, *, compact: bool = False, launches: float = 2) -> dict:
        """`launches`: how old, in seconds, the list of open Studio programs may be."""
        with self.connect() as connection:
            result = self._status(connection, place, compact=compact)
        if not compact and any(item["state"] == "offline" for item in result.values()):
            from .studio import launch_ages
            ages = launch_ages(launches)
            for name, item in result.items():
                age = ages.get(str(self.config["places"][name]["place_id"]))
                if item["state"] == "offline" and age is not None:
                    silence = min(age, int(item.get("heartbeat_age_seconds") or age))
                    item["plugin_no_contact_seconds"] = silence
                    item["reason"] += (f". Studio launch detected for this place, no recent plugin contact ({silence} s). "
                                       "Check plugin HTTP permissions and localhost. Leave any active Studio session intact.")
        return result

    def query(self, query: str, place: str | None, limit: int, *, full: bool = False, observed: bool = False) -> dict:
        terms = re.findall(r"[\w]+", query)
        if not observed:
            return self.query_files(terms, place, limit, full=full)
        with self.connect() as connection:
            status = self._status(connection, place, compact=not full)
            if not terms:
                return {"status": status, "results": []}
            owner = self.config.get("package_owner") if place is None else None
            if owner:
                connection.execute("BEGIN")
            expression = " AND ".join('"' + term.replace('"', '""') + '"*' for term in terms)
            if full:
                rows = connection.execute("""SELECT search.place,search.path,
                    snippet(search,2,'[',']',' … ',24) AS excerpt, scripts.native_path,
                    scripts.instance_path,scripts.hash FROM search JOIN scripts
                    ON scripts.place=search.place AND scripts.path=search.path
                    WHERE search MATCH ? AND (? IS NULL OR search.place=?)
                    ORDER BY bm25(search) LIMIT ?""", (expression, place, place, max(1, min(limit, 50)))).fetchall()
            else:
                rows = connection.execute("""SELECT search.place,search.path,
                    snippet(search,2,'[',']',' … ',24) AS excerpt FROM search
                    WHERE search MATCH ? AND (? IS NULL OR search.place=?)
                    ORDER BY bm25(search) LIMIT ?""", (expression, place, place, max(1, min(limit, 50)))).fetchall()
            if owner:
                def duplicate(row):
                    if row["place"] == owner:
                        return False
                    script = connection.execute("SELECT metadata FROM scripts WHERE place=? AND path=?",
                                                (row["place"], row["path"])).fetchone()
                    return script and self.package_owner_conflict(row["place"], json.loads(script[0]))

                rows = [row for row in rows if not duplicate(row)]
        results = []
        for row in rows:
            item = dict(row)
            item["excerpt"] = item["excerpt"][:500]
            if full:
                item["source_file"] = str(self.root / "studio" / row["place"] / "Source" / row["path"])
                item["edit_file"] = str(self.work_file(row["place"], row["path"]))
            else:
                item["source_file"] = f"studio/{row['place']}/Source/{row['path']}"
                item["edit_file"] = f"studio/{row['place']}/Files/{row['path']}"
            results.append(item)
        return {"status": status, "search_tree": "Source", "results": results}

    @batch_paths
    def query_files(self, terms, place, limit, *, full=False):
        results, unread, wanted = [], [], max(1, min(limit, 50))
        with self.connect() as connection:
            status = self._status(connection, place, compact=not full)
            places = [place] if place is not None else list(self.config["places"])
            owned = place is None and self.config.get("package_owner")

            def hidden(row):
                return owned and self.package_owner_conflict(row["place"], json.loads(row["metadata"]))

            for row, excerpt in self._file_matches(connection, terms, places, unread) if terms else ():
                if hidden(row):
                    continue
                item = {"place": row["place"], "path": row["path"], "excerpt": excerpt}
                if full:
                    item.update({key: row[key] for key in ("instance_path", "hash", "native_path")})
                    item["source_file"] = str(self.root / "studio" / row["place"] / "Source" / row["path"])
                    item["edit_file"] = str(self.work_file(row["place"], row["path"]))
                else:
                    item["source_file"] = f"studio/{row['place']}/Source/{row['path']}"
                    item["edit_file"] = f"studio/{row['place']}/Files/{row['path']}"
                results.append(item)
                if len(results) >= wanted:
                    break
            unread = [identity for row, identity in unread if not hidden(row)]
        answer = {"status": status, "search_tree": "Files", "results": results}
        if unread:
            answer["unread"] = {"count": len(unread), "paths": [f"studio/{name}/Files/{path}" for name, path in
                                                                unread[:bridge_files.SHOWN_UNREAD]],
                                "reason": "Not searched: in use by another program, or not valid UTF-8"}
        return answer

    def read_source(self, place, path, start=1, lines=60, max_chars=16000):
        path = safe_relative(path)
        if place not in self.config["places"]:
            raise ValueError("Unknown place")
        if type(start) is not int or start < 1:
            raise ValueError("start must be a positive line number")
        if type(lines) is not int or not 1 <= lines <= 200:
            raise ValueError("lines must be between 1 and 200")
        if type(max_chars) is not int or not 1 <= max_chars <= 64000:
            raise ValueError("max_chars must be between 1 and 64000")
        with self.connect() as connection:
            record = connection.execute("SELECT hash FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
            if not record:
                raise ValueError(self._no_script(place, path))
            status = self._status(connection, place, compact=True)
        output = []
        characters = 0
        truncated = False
        next_line = None
        partial_line = None
        with self.work_file(place, path).open(encoding="utf-8", newline="") as stream:
            for number, line in enumerate(stream, 1):
                if number < start:
                    continue
                if len(output) >= lines or characters >= max_chars:
                    truncated = True
                    next_line = number
                    break
                remaining = max_chars - characters
                output.append({"line": number, "text": line[:remaining]})
                characters += min(len(line), remaining)
                if len(line) > remaining:
                    truncated = True
                    partial_line = number
                    next_line = number
                    break
        result = {"status": status, "edit_file": f"studio/{place}/Files/{path}",
                  "observed_hash": record["hash"], "lines": output, "truncated": truncated}
        if next_line is not None:
            result["next_line"] = next_line
        if partial_line is not None:
            result["partial_line"] = partial_line
        return result

    def _no_script(self, place, path):
        """Starts with the sentence that callers of earlier releases look for."""
        text = f"Script not found in the observed inventory: {path[:200]} in {place}. "
        try:
            there = self.work_file(place, path).is_file()
        except (OSError, ValueError):
            there = False
        if there:
            return text + (f"The file is at studio/{place}/Files/{path[:200]}, so read it there. The place does not have "
                           "this script yet.")
        return text + ("Paths are relative to Files/ and keep the ending of the file, such as "
                       "ReplicatedStorage/Inventory.luau. search finds the path.")

    def require_ready(self, connection, place):
        session, info = self._readiness(connection, place)
        if info["state"] != "ready":
            raise self._not_ready(info)
        return session

    def checkout(self, place, path):
        path = safe_relative(path)
        with self.lock, self.connect() as connection:
            self._begin(connection)
            self.require_ready(connection, place)
            record = connection.execute("SELECT hash FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
            if not record:
                raise ValueError("Script not found")
            stored = connection.execute("SELECT 1 FROM deferred_edits WHERE place=? AND path=?", (place, path)).fetchone()
            # What waits in the queue of a file held already was sent on purpose. It leaves, unless it is stored and can wait.
            if self._hold(connection, place, path) or stored:
                self._withdraw(connection, place, path, HELD_FIRST)
        return {"file": str(self.work_file(place, path)), "studio_hash": record["hash"],
                "held": True, "note": "Automatic refresh preserves this file until apply or release"}

    @staticmethod
    def _held_since(connection, place, path):
        """When the hold of this file was last taken, or 0."""
        row = connection.execute("SELECT created FROM leases WHERE place=? AND path=?", (place, path)).fetchone()
        return row["created"] if row else 0

    def _hold(self, connection, place, path):
        """True when nothing held the file yet. An edit ends the hold that it was applied under. Every hold is newer
        than all edits so far, also within one tick of the clock or after it went back, so none of them ends this one."""
        newest = connection.execute("""SELECT max(created) FROM (
            SELECT created FROM operations WHERE place=?1 AND path=?2
                AND state IN ('queued','delivered','uncertain','applied','expired')
            UNION ALL SELECT created FROM deferred_edits WHERE place=?1 AND path=?2)""", (place, path)).fetchone()[0] or 0
        first = not self._held_since(connection, place, path)
        connection.execute("INSERT OR REPLACE INTO leases VALUES(?,?,?)",
                           (place, path, max(time.time(), math.nextafter(newest, math.inf))))
        return first

    def release(self, place, path):
        path = safe_relative(path)
        with self.lock, self.connect() as connection:
            self._begin(connection)
            local = read_text(self.work_file(place, path))
            if local is not None:
                self.archive(connection, local)
            connection.execute("DELETE FROM leases WHERE place=? AND path=?", (place, path))
            record = connection.execute("SELECT * FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
            if record:
                self.apply_record(connection, place, {**dict(record), "metadata": json.loads(record["metadata"])}, observed=False)
        return {"released": path, "local_edits_preserved": True}

    def rebase(self, place, path, keep=None):
        """keep="local" or "studio" settles a conflict explicitly."""
        path = safe_relative(path)
        if keep not in (None, "local", "studio"):
            raise ValueError("keep must be local or studio")
        with self.lock, self.connect() as connection:
            self._begin(connection)
            session = self.require_ready(connection, place)
            base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?", (place, path)).fetchone()
            remote = connection.execute("SELECT source,metadata FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
            local = read_text(self.work_file(place, path))
            for source in (local, base["source"] if base else None, remote["source"] if remote else None):
                if source is not None:
                    self.archive(connection, source)
            if remote is None and local is None:
                # Gone from both sides, so drop the tracking rather than report a block forever.
                # The last base stays in history (export-version).
                for table in ("file_bases", "file_identities", "autosync", "leases", "deferred_edits"):
                    connection.execute(f"DELETE FROM {table} WHERE place=? AND path=?", (place, path))
                return {"action": "forgotten", "modified": False,
                        "discarded_sha256": digest(base["source"]) if base else None}
            if keep is not None:
                if not remote:
                    return {"action": "deleted_in_studio", "modified": False}
                # Both versions stay in history; export-version recovers the discarded one.
                content = local if keep == "local" else remote["source"]
                if keep == "local":
                    self._hold(connection, place, path)
                if content != local:
                    atomic_write(self.work_file(place, path), content, 0o644, previous=local)
                self.set_file_base(connection, place, path, remote["source"], session["session"],
                                   json.loads(remote["metadata"]).get("instance_id"))
                self._withdraw(connection, place, path, "Rebased before this edit was sent")
                for table in ("autosync", "deferred_edits"):
                    connection.execute(f"DELETE FROM {table} WHERE place=? AND path=?", (place, path))
                discarded = remote["source"] if keep == "local" else local
                result = {"action": f"kept_{keep}", "file": str(self.work_file(place, path)),
                          "held": self._held_since(connection, place, path) > 0,
                          "discarded_sha256": None if discarded is None else digest(discarded)}
                if keep == "local":
                    result["next"] = f"apply --place {place} --path {path}"
                return result
            resolution = reconcile(base["source"] if base else None, local, remote["source"] if remote else None)
            if resolution["action"] == "conflict":
                output = self.state / "conflicts" / f"{place}-{time.time_ns()}.json"
                atomic_write(output, json.dumps({"place": place, "path": path, "base": base["source"] if base else None,
                                               "local": local, "studio": remote["source"] if remote else None, **resolution}, indent=2))
                return {"action": "conflict", "file": str(output), "modified": False}
            if not remote:
                return {"action": "deleted_in_studio", "modified": False}
            content = resolution["content"]
            if content is None:
                return {"action": "local_delete_requires_explicit_studio_action", "modified": False}
            self._hold(connection, place, path)
            atomic_write(self.work_file(place, path), content, 0o644, previous=local)
            self.set_file_base(connection, place, path, remote["source"], session["session"], json.loads(remote["metadata"]).get("instance_id"))
            self._withdraw(connection, place, path, "Rebased before this edit was sent")
            for table in ("autosync", "deferred_edits"):
                connection.execute(f"DELETE FROM {table} WHERE place=? AND path=?", (place, path))
            return {"action": resolution["action"], "file": str(self.work_file(place, path)), "applied_to_studio": False, "held": True}

    def waits_for_save(self, place, *, going=False):
        from . import studio_lifecycle
        return studio_lifecycle.holds_edits(self, place, going=going)

    def queue_apply(self, place, path, automatic=False, expected_hash=None, *, source=None, force=False,
                    expected_studio_hash=None, expected_instance=None, expected_owner=None, ignore_requires=False, deferred=None):
        """`ignore_requires` sends a file whose required module is not settled in the place. `force`
        does not: it only overrides a source conflict of the file itself. `deferred` is the stored edit this
        delivers: it queues only while that row, its base and a writable owner are all still there."""
        path = safe_relative(path)
        if source is not None and not isinstance(source, str):
            raise ValueError("Source must be text")
        if automatic and (source is not None or force or ignore_requires):
            raise ValueError("Automatic delivery cannot override source, conflict or require checks")
        with self.lock, self.connect() as connection:
            self._begin(connection)
            self.maintain_operations(connection, time.time(), place)
            if self.outbound_pause(connection, place)["paused"]:
                if automatic:
                    return {"state": "paused"}
                raise ValueError("Outbound delivery is paused")
            if self.waits_for_save(place, going=automatic):
                if automatic:
                    return {"state": "waiting"}
                from . import observer_save
                raise ApplyConflict(f"Not sent. {observer_save.EDITS_WAIT} {observer_save.SETTLE}",
                                    code="save_unconfirmed", place=place, path=path)
            if automatic and not self.config.get("auto_sync", False):
                return {"state": "disabled"}
            try:
                session = self.require_ready(connection, place)
            except WorkspaceUnavailable:
                if automatic:
                    return {"state": "waiting"}
                raise
            if expected_owner is not None:
                from . import edit_owner
                owner = edit_owner.read(self, place, db=connection)
                if not owner.ready or owner.read_only or owner != expected_owner:
                    raise edit_owner.refusal(owner)
            if automatic:
                held = connection.execute("SELECT 1 FROM leases WHERE place=? AND path=?", (place, path)).fetchone()
                pending = connection.execute("SELECT count(*) FROM operations WHERE place=? AND state IN ('queued','delivered')",
                                             (place,)).fetchone()[0]
                blocked = connection.execute("SELECT 1 FROM autosync WHERE place=? AND path=? AND state='blocked'", (place, path)).fetchone()
                if held or blocked or pending >= (OPERATION_BATCH if self._batches(session) else 1):
                    return {"state": "waiting"}
            existing = self._pending_operations(connection, place, (path,)).get(path)
            if existing:
                if automatic:
                    return {"state": "waiting"}
                raise ApplyConflict("An operation for this file is pending or uncertain; inspect its status before retrying",
                                    code="operation_pending", operation_id=existing["id"],
                                    state=existing["state"], observed=existing["observed"], place=place, path=path,
                                    hint=f"operation {existing['id']}")
            record = connection.execute("SELECT * FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
            base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?", (place, path)).fetchone()
            if deferred is not None and not self._still_deferred(connection, deferred, base):
                return {"state": "withdrawn"}
            if not record or not base:
                raise ValueError(MISSING_SCRIPT)
            if expected_studio_hash is not None and record["hash"] != expected_studio_hash:
                raise ApplyConflict("Studio source changed while preparing this delivery; inspect and retry from the current source",
                                    code="source_changed", place=place, path=path,
                                    expected_sha256=expected_studio_hash, studio_sha256=record["hash"],
                                    hint=f"rebase --place {place} --path {path}")
            metadata = json.loads(record["metadata"])
            if metadata.get("ambiguous") or not metadata.get("instance_id"):
                raise ValueError("Ambiguous or unidentified instance; refresh or inspect in Studio")
            if (expected_instance is not None and expected_instance[0] == session["session"]
                    and expected_instance[1] != metadata["instance_id"]):
                raise ApplyConflict("Script replaced while preparing this delivery. Inspect the new instance.",
                                    code="identity_changed", place=place, path=path)
            package_conflict = self.package_delivery_block(place, metadata)
            if package_conflict:
                raise ValueError(package_conflict)
            local = read_text(self.work_file(place, path))
            content = local if source is None else source
            if local is None:
                raise ValueError("Local file deleted; no implicit Studio deletion")
            if not automatic and expected_hash is not None and digest(local) != expected_hash:
                raise ApplyConflict("Source file changed while waiting for Studio; review it and retry",
                                    code="local_source_changed", place=place, path=path)
            if source is not None and not (same_code(local, base["source"]) or same_code(local, source)):
                raise ApplyConflict("Target has a different local edit; preserve it and rebase before applying shared source",
                                    code="local_source_conflict", place=place, path=path,
                                    **source_diagnostic(base["source"], local, record["source"]),
                                    hint=f"rebase --place {place} --path {path}")
            identity = connection.execute("SELECT * FROM file_identities WHERE place=? AND path=?", (place, path)).fetchone()
            identity_changed = bool(identity and (identity["session"] != session["session"] or identity["instance_id"] != metadata["instance_id"]))
            if "~" in path:
                if (not _script_guid(path, metadata) or not identity or identity_changed
                        or not _supports_guids(session)):
                    raise ValueError("Script identity changed; verify the duplicate and rebase explicitly")
            source_changed = base["source"] != record["source"]
            if (identity_changed or source_changed) and not force:
                diagnostic = source_diagnostic(base["source"], local, record["source"], identity_changed=identity_changed)
                message = diagnostic["detail"] if identity_changed else "Studio changed since this local edit began. " + diagnostic["detail"]
                raise ApplyConflict(message, code="studio_source_conflict", place=place, path=path,
                                    **diagnostic, hint=f"rebase --place {place} --path {path}")
            if automatic and content is not None and digest(content) != expected_hash:
                return {"state": "changed"}
            if content == record["source"]:
                if source is not None and local != content:
                    self.archive(connection, local)
                    atomic_write(self.work_file(place, path), content, 0o644, previous=local)
                if force:
                    self.set_file_base(connection, place, path, record["source"], session["session"], metadata["instance_id"])
                for table in ("leases", "deferred_edits"):
                    connection.execute(f"DELETE FROM {table} WHERE place=? AND path=?", (place, path))
                return {"state": "unchanged", "confirmed_sha256": record["hash"]}
            depends_on = []
            if not ignore_requires and self.config.get("sync_hold_dependents", True):
                # Read in this transaction, so the answer and the queued operation see one index state.
                hold = self._required_hold(connection, place, path, source=content)
                if hold and automatic:
                    if hold[0] == "waiting" and self._batches(session):
                        depends_on = self._queued_modules(connection, session, path, content)
                    if not depends_on:
                        return {"state": "held", "module": hold[1]}
                elif hold:
                    pending = hold[0] == "waiting"
                    reason = (f"This file requires {hold[1]}, whose local edit has not reached the place yet: apply "
                              f"{hold[1]}, wait for its confirmation and apply this file again" if pending
                              else self._blocked_detail(hold) + ", then apply this file again")
                    raise ApplyConflict(
                        f"Not sent. {reason}. Nothing was queued and no other file was sent",
                        code="required_module_pending" if pending else "required_module_blocked",
                        place=place, path=path, module=hold[1],
                        hint=f"apply --place {place} --path {hold[1]}" if pending else f"changes --place {place}")
            # The observer must be able to report the resulting inventory record.
            try:
                self._validated_record({
                    "path": path, "instance_path": record["instance_path"], "source": content,
                    "metadata": metadata, "native_path": record["native_path"], "sync_status": record["sync_status"],
                })
            except _RecordTooLarge:
                raise ValueError("Script record exceeds the 16 MB bridge limit. Reduce the local edit.") from None
            content_hash = digest(content)
            baseline = record["source"] if force else base["source"]
            serialized = json.dumps({"baseline": baseline, "source": content}, ensure_ascii=False)
            if len(serialized) > MAX_OPERATION_CHUNKS * OPERATION_CHUNK_CHARACTERS:
                raise ValueError("Operation exceeds the 1000-chunk bridge limit. Reduce the local edit.")
            operation = secrets.token_hex(16)
            self.archive(connection, content)
            event = {"hash": content_hash, "baseline_hash": record["hash"], "operation": operation}
            if force:
                self.archive(connection, base["source"])
                self.archive(connection, record["source"])
                event.update({"forced": True, "previous_base_hash": digest(base["source"]), "identity_changed": identity_changed})
                self.set_file_base(connection, place, path, local if source is not None else baseline,
                                   session["session"], metadata["instance_id"])
            self.event(connection, place, path, "queued", event)
            connection.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created,epoch,
                    local_base_hash,source_hash,depends_on) VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?)""",
                               (operation, place, session["session"], path, metadata["instance_id"], baseline, content, time.time(), session["epoch"],
                                digest(local) if source is not None else None, content_hash, json.dumps(depends_on)))
            connection.execute("INSERT OR REPLACE INTO autosync VALUES(?,?,?,?,?,?,?)",
                               (place, path, content_hash, time.time(), "queued", "Awaiting Studio confirmation", operation))
            # The same edit stays stored until the place shows it. Anything else stored for the file is obsolete.
            connection.execute("""DELETE FROM deferred_edits WHERE place=? AND path=?
                AND (state='conflict' OR source_hash<>?)""", (place, path, content_hash))
            # Whoever queued it: without this link a refused write would look like one never sent. Applied by hand, it
            # belongs after the hold it was applied under.
            by_hand = None if automatic or deferred is not None else max(time.time(), self._held_since(connection, place, path))
            connection.execute("UPDATE deferred_edits SET operation_id=?,created=COALESCE(?,created) WHERE place=? AND path=?",
                               (operation, by_hand, place, path))
        if session["session"].startswith("tc"):
            self._call_observer(place)
        return {"id": operation, "state": "queued"}

    def defer_apply(self, place, path):
        """Store the local edit with its base while no editor is ready; deliver_deferred() sends it.

        Studio receives nothing here, so there is nothing to force. A newer edit of the file replaces this one."""
        path = safe_relative(path)
        with self.lock, self.connect() as connection:
            self._begin(connection)
            if self.outbound_pause(connection, place)["paused"]:
                raise ValueError("Outbound delivery is paused")
            reason = self._readiness(connection, place)[1]["reason"]
            base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?", (place, path)).fetchone()
            if not base:
                raise ValueError(MISSING_SCRIPT)
            local = read_text(self.work_file(place, path))
            if local is None:
                raise ValueError("Local file deleted; no implicit Studio deletion")
            record = connection.execute("SELECT metadata FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
            blocked = self.package_delivery_block(place, json.loads(record["metadata"])) if record else None
            if blocked:
                raise ValueError(blocked)
            self._withdraw(connection, place, path, "Replaced before this edit was sent", digest(local))
            # A write Studio may have received moves the base once it is confirmed, so undoing it is an edit too.
            # The file that shared source found here is not: it only waits for the echo.
            unsettled = connection.execute("""SELECT 1 FROM operations JOIN sessions USING(place,session)
                WHERE place=? AND path=? AND source_hash<>? AND (local_base_hash IS NULL OR local_base_hash<>?)
                AND (state IN ('delivered','uncertain') OR (state='applied' AND observed=0))""",
                                           (place, path, digest(local), digest(local))).fetchone()
            if local == base["source"] and not unsettled:
                connection.execute("DELETE FROM deferred_edits WHERE place=? AND path=?", (place, path))
                return {"state": "no_local_change", "deferred": False, "place": place, "path": path, "reason": reason}
            for content in (base["source"], local):
                self.archive(connection, content)
            base_hash, source_hash = digest(base["source"]), digest(local)
            created = max(time.time(), self._held_since(connection, place, path))  # this one was applied under the hold
            connection.execute("""INSERT OR REPLACE INTO deferred_edits(place,path,base_hash,source_hash,created,state)
                VALUES(?,?,?,?,?,'waiting')""", (place, path, base_hash, source_hash, created))
            self.event(connection, place, path, "deferred", {"hash": source_hash, "baseline_hash": base_hash})
        return {"state": "waiting_for_editor", "deferred": True, "place": place, "path": path,
                "base_sha256": base_hash, "requested_sha256": source_hash, "reason": reason,
                "note": "Stored, not sent. The bridge sends it when this place has a ready editor."}

    def deferred(self, place):
        with self.connect() as connection:
            return [dict(row) for row in self._deferred(connection, place)]

    def drop_deferred(self, place, path):
        path = safe_relative(path)
        with self.lock, self.connect() as connection:
            self._begin(connection)
            self._withdraw(connection, place, path, "Dropped before this edit was sent")
            return bool(connection.execute("DELETE FROM deferred_edits WHERE place=? AND path=?",
                                           (place, path)).rowcount)

    def deliver_deferred(self):
        """Send the edits stored for each place that has a ready editor again. Returns those places."""
        from . import edit_owner
        sent = set()
        with self.connect() as connection:
            ready = [row["place"] for row in connection.execute(
                "SELECT DISTINCT place FROM deferred_edits WHERE state='waiting'").fetchall()
                if row["place"] in self.config["places"]]
            owners = {place: edit_owner.read(self, place, db=connection) for place in ready}
            ready = [place for place in ready if owners[place].ready and not owners[place].read_only
                     and not self.outbound_pause(connection, place)["paused"]
                     and not self.waits_for_save(place, going=True)]
            edits = [row for place in ready for row in self._deferred(connection, place) if row["state"] == "waiting"]
        for edit in edits:
            place, path = edit["place"], edit["path"]
            settled = detail = operation = None
            try:
                settled, detail, operation = self._deliver_edit(edit)
            except WorkspaceUnavailable:
                continue
            except ApplyConflict as error:
                if error.details.get("code") in ("operation_pending", "required_module_pending",
                                                 "required_module_blocked", "local_source_changed", "save_unconfirmed"):
                    continue
                detail = str(error)
            except (OSError, UnicodeError):
                continue
            except ValueError as error:
                with self.connect() as connection:
                    if self.outbound_pause(connection, place)["paused"]:
                        continue
                detail = str(error)
            if operation:
                sent.add(place)
            if not (settled or detail):
                continue
            with self.lock, self.connect() as connection:
                self._begin(connection)
                # An apply that replaced or sent this edit meanwhile keeps its own row.
                key = place, path, edit["source_hash"], edit["created"], edit["operation_id"]
                same = "place=? AND path=? AND source_hash=? AND created=? AND operation_id IS ?"
                if settled:
                    connection.execute(f"DELETE FROM deferred_edits WHERE {same}", key)
                else:
                    connection.execute(f"UPDATE deferred_edits SET state='conflict',detail=? WHERE {same}", (detail, *key))
        return sent

    def _still_deferred(self, connection, edit, base):
        """Whether a stored edit may be queued now, asked inside the transaction that queues it. A drop, a hold, a
        rebase or another apply can land between reading the row and this point. An edit stored before the hold of its
        file waits for the release."""
        from . import edit_owner
        row = connection.execute("SELECT * FROM deferred_edits WHERE place=? AND path=?",
                                 (edit["place"], edit["path"])).fetchone()
        if row is None or tuple(row) != tuple(edit) or row["state"] != "waiting":
            return False
        if self._held_since(connection, edit["place"], edit["path"]) > row["created"]:
            return False
        if base is None or digest(base["source"]) != row["base_hash"]:
            return False
        owner = edit_owner.read(self, edit["place"], db=connection)
        return owner.ready and not owner.read_only

    def _deliver_edit(self, edit):
        """(settled, conflict detail, operation id) for one stored edit. All None means wait."""
        place, path = edit["place"], edit["path"]
        with self.connect() as connection:
            script = connection.execute("SELECT hash FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
            base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?", (place, path)).fetchone()
            operation = connection.execute("SELECT state,result,observed FROM operations WHERE id=?",
                                           (edit["operation_id"],)).fetchone() if edit["operation_id"] else None
            held = self._held_since(connection, place, path) > edit["created"]
        if script and script["hash"] == edit["source_hash"]:
            return True, None, None
        if edit["operation_id"] and not operation:
            return None, "The record of this delivery is missing; compare with Studio, rebase and apply it again", None
        if operation:
            state, result = operation["state"], json.loads(operation["result"])
            if state == "superseded" or state == "applied" and operation["observed"]:
                return True, None, None
            if state in ("queued", "delivered", "uncertain", "applied"):
                return None, None, None
            retry = (result.get("delivery") in ("not_delivered", "epoch_fenced") if state == "expired"
                     else result.get("write_attempted") is False and result.get("code") in RETRYABLE_REJECTIONS)
            if not retry:
                return None, result.get("error") or "Studio rejected this edit; rebase and apply it again", None
        local = read_text(self.work_file(place, path))
        changed = local is None or digest(local) != edit["source_hash"]
        if changed and self.config.get("auto_sync", False):
            return True, None, None  # auto-sync tracks the newer file
        if held:
            return None, None, None
        if changed:
            return None, "The local file changed after this edit was stored; apply it again", None
        if not base or digest(base["source"]) != edit["base_hash"]:
            return None, "The recorded base changed after this edit was stored; rebase and apply it again", None
        result = self.queue_apply(place, path, expected_hash=edit["source_hash"], deferred=edit)
        return result["state"] == "unchanged" or None, None, result.get("id")

    def resume(self, place, path):
        path = safe_relative(path)
        with self.lock, self.connect() as connection:
            self.require_ready(connection, place)
            pending = connection.execute("""SELECT 1 FROM operations WHERE place=? AND path=? AND
                (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0))""", (place, path)).fetchone()
            if pending:
                raise ValueError("Delivery is still pending or uncertain; inspect Studio before resuming")
            connection.execute("DELETE FROM autosync WHERE place=? AND path=?", (place, path))
        return {"resumed": path, "note": "Normal conflict checks still apply; held checkouts remain paused"}

    def blocked_files(self):
        with self.connect() as connection:
            return {(row["place"], row["path"]) for row in connection.execute(
                "SELECT place,path FROM autosync WHERE state IN ('blocked','package')")}

    def _sync_paths(self, connection, only, pending_place=None):
        if only is None:
            return connection.execute("SELECT place,path FROM file_bases ORDER BY place,path").fetchall()

        active = set(only)
        # A save that waits for a closed Studio stays as recorded until its file changes or Studio calls in.
        active.update(tuple(row) for row in connection.execute("""
            SELECT place,path FROM autosync a WHERE state NOT IN ('synced','blocked','package')
                AND (:scope IS NULL OR place=:scope)
                AND (state<>'waiting' OR EXISTS(SELECT 1 FROM sessions s WHERE s.place=a.place AND s.heartbeat>:alive))
            UNION ALL SELECT place,path FROM operations
            WHERE (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0))
                AND (:scope IS NULL OR place=:scope)""",
            {"scope": pending_place, "alive": time.time() - self.config["heartbeat_timeout_seconds"]}))
        paths = []
        pending = iter(sorted(active))
        while batch := list(islice(pending, MAINTENANCE_BATCH_SIZE)):
            # CROSS JOIN keeps the small batch on the outside of the (place,path) index lookup.
            values = ",".join(["(?,?)"] * len(batch))
            paths.extend(connection.execute(f"""
                WITH wanted(place,path) AS (VALUES {values})
                SELECT b.place,b.path FROM wanted w CROSS JOIN file_bases b
                WHERE b.place=w.place AND b.path=w.path ORDER BY b.place,b.path""",
                tuple(chain.from_iterable(batch))))
        return paths

    def _unsettled(self, connection, place, path):
        """False when auto_sync has nothing to record for a file: no status row, no delivery in flight,
        and the file, its base and the place hold one source under one identity."""
        row = connection.execute("""SELECT b.source,s.source AS remote,s.metadata,
                EXISTS(SELECT 1 FROM autosync a WHERE a.place=b.place AND a.path=b.path) AS noted,
                EXISTS(SELECT 1 FROM operations o WHERE o.place=b.place AND o.path=b.path AND
                    (o.state IN ('queued','delivered','uncertain') OR (o.state='applied' AND o.observed=0))) AS pending
            FROM file_bases b LEFT JOIN scripts s ON b.place=s.place AND b.path=s.path
            WHERE b.place=? AND b.path=?""", (place, path)).fetchone()
        if row is None:
            return False
        if row["noted"] or row["pending"]:
            return True
        try:
            local = read_text(self.work_file(place, path))
        except (OSError, UnicodeError, ValueError):
            return True
        if local is None or row["source"] != row["remote"] or not same_code(local, row["remote"]):
            return True
        session = connection.execute("SELECT session FROM sessions WHERE place=?", (place,)).fetchone()
        bound = connection.execute("SELECT session,instance_id FROM file_identities WHERE place=? AND path=?",
                                   (place, path)).fetchone()
        metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        return bool(bound and session and (bound["session"] != session["session"]
                                           or bound["instance_id"] != metadata.get("instance_id", "")))

    def _spelled(self, place, path):
        """Whether a local file has exactly this spelling. A file system may ignore case; Studio does not."""
        folder = self.root / "studio" / place / "Files"
        for part in path.split("/"):
            try:
                if part not in os.listdir(folder):
                    return False
            except OSError:
                return False
            folder = folder / part
        return True

    def _inventory(self, connection, place, session, readiness):
        """Whether the recorded place sources are being observed now. If not, `age_seconds` counts from
        the last heartbeat of a complete inventory, else from the last full snapshot. `updating`: scripts that the
        editor already has can still be on their way here."""
        named = self._revision(connection, place, session)
        if "updating" in readiness:
            named["updating"] = {key: value for key, value in readiness["updating"].items() if key != "revision"}
        if readiness["state"] == "ready":
            moved = time.time() - _list_growth(session).get("moved", 0)
            if 0 <= moved < LIST_MOVED_SECONDS:
                named["list_changed_seconds_ago"] = round(moved, 1)
            return {"state": "updating" if "updating" in readiness else "current",
                    "age_seconds": readiness["heartbeat_age_seconds"], **named}
        seen = ((session["heartbeat"] if session["complete"] else 0) or session["last_snapshot"]) if session else 0
        if not seen and not connection.execute("SELECT 1 FROM scripts WHERE place=? LIMIT 1", (place,)).fetchone():
            return {"state": "absent", "age_seconds": None, **named}
        return {"state": "stale", "age_seconds": round(max(time.time() - seen, 0), 1) if seen else None, **named}

    def _requires(self, place, path, source=None):
        """Files that a script requires statically, read from `source` or else from its local copy;
        none when that cannot be read."""
        if source is None:
            try:
                source = read_text(self.work_file(place, path))
            except (OSError, UnicodeError, ValueError):
                return ()
        if source is None or len(source) > REQUIRE_SCAN_CHARACTERS:
            return ()
        version = digest(source)
        with self.require_lock:
            cached = self.require_cache.get((place, path))
        if not cached or cached[0] != version:
            cached = (version, sync_requires.targets(path, source))
            with self.require_lock:
                if len(self.require_cache) >= 512:
                    self.require_cache.pop(next(iter(self.require_cache)))
                self.require_cache[place, path] = cached
        return cached[1]

    def _pending_module(self, connection, place, target):
        """None for an unknown target or no local edit. Otherwise "" while saving or sending, or the
        reason the module is blocked."""
        try:
            local = read_text(self.work_file(place, target))
        except (OSError, UnicodeError, ValueError) as error:
            if not connection.execute("SELECT 1 FROM file_bases WHERE place=? AND path=?", (place, target)).fetchone():
                return None
            return "" if isinstance(error, OSError) else "cannot be read"
        if local is None:
            return None
        row = connection.execute("""SELECT s.source AS remote,b.source AS base,a.state,a.detail
            FROM (SELECT ? AS place,? AS path) w
            LEFT JOIN scripts s ON s.place=w.place AND s.path=w.path
            LEFT JOIN file_bases b ON b.place=w.place AND b.path=w.path
            LEFT JOIN autosync a ON a.place=w.place AND a.path=w.path""", (place, target)).fetchone()
        if row["remote"] is None:
            if not self._spelled(place, target):
                return None
            return "is no longer in the place" if row["base"] is not None else "exists only as a local file"
        if same_code(local, row["remote"]) or same_code(local, row["base"]):
            return None
        if row["base"] is None:
            return "differs from the place and has no recorded base"
        if row["state"] in ("blocked", "held", "package"):
            return f"is {row['state']}" + (f" ({row['detail'][:160]})" if row["detail"] else "")
        return ""

    def _requires_back(self, connection, place, start, goal):
        """Whether `start` requires `goal`, directly or through modules whose edits are on their way too.
        Past 64 modules the answer is yes, so a long cycle cannot leave every file waiting for another."""
        seen, pending = {start}, [start]
        while pending:
            for target in self._requires(place, pending.pop()):
                if target == goal:
                    return True
                if target not in seen and self._pending_module(connection, place, target) == "":
                    if len(seen) >= 64:
                        return True
                    seen.add(target)
                    pending.append(target)
        return False

    def _required_hold(self, connection, place, path, trail=(), source=None):
        """("blocked", module, why) when a required module cannot reach the place, ("waiting", module, "")
        when one is on its way, else None. `trail` is the chain of files being asked about; `source`
        is the text about to be sent for `path`, when it is not its local file."""
        waiting = None
        for target in self._requires(place, path, source):
            why = self._pending_module(connection, place, target)
            if why == "" and target not in trail and len(trail) < 16:
                inner = self._required_hold(connection, place, target, (*trail, path))
                if inner and inner[0] == "blocked":
                    why = f"requires {inner[1]}, which {inner[2]}"
            if why:
                return "blocked", target, why
            # In a require cycle the first path goes first; the others follow it.
            if why == "" and waiting is None and not (
                    path < target and self._requires_back(connection, place, target, path)):
                waiting = target
        return ("waiting", waiting, "") if waiting else None

    def _batches(self, session):
        """Whether several files may wait in the queue. A Team Create observer takes them one by one, without a pause."""
        return session["session"].startswith("tc") or "operation_batch" in self.session_capabilities(session)

    def _call_observer(self, place):
        """The observer sees this file change within its next turn, well before its one-second heartbeat."""
        with suppress(OSError):
            (self.state / f"tc-{place}.call").touch(mode=0o600)

    def _queued_modules(self, connection, session, path, source):
        """The operations that carry every module edit `path` waits for; none while one is not on its way."""
        place, found = session["place"], []
        for target in self._requires(place, path, source):
            why = self._pending_module(connection, place, target)
            if why is None:
                continue
            if why:
                return []
            if path < target and self._requires_back(connection, place, target, path):
                continue  # as in _required_hold, this file goes first
            row = connection.execute("""SELECT id,source FROM operations WHERE place=? AND path=? AND session=? AND epoch=?
                AND (state IN ('queued','delivered') OR (state='applied' AND observed=0)) ORDER BY rowid DESC LIMIT 1""",
                                     (place, target, session["session"], session["epoch"])).fetchone()
            try:
                if not row or row["source"] != read_text(self.work_file(place, target)):
                    return []
            except (OSError, UnicodeError, ValueError):
                return []
            found.append(row["id"])
        return found

    @staticmethod
    def _blocked_detail(hold):
        return (f"Requires {hold[1]}, which {hold[2]}. Sent alone, this file would require a version the place "
                f"does not have: settle {hold[1]} first")

    def _required_holds(self, candidates):
        """The candidates that statically require a module whose local edit is not in the place, with the
        state and detail recorded for each. This orders deliveries; each delivery is still one file."""
        holds = {}
        if not candidates or not self.config.get("sync_hold_dependents", True):
            return holds
        with self.connect() as connection:
            for place, path, _ in candidates:
                hold = self._required_hold(connection, place, path)
                if hold and hold[0] == "blocked":
                    holds[place, path] = "blocked", self._blocked_detail(hold)
                elif hold:
                    holds[place, path] = "waiting", (f"Waiting for {hold[1]}, which this file requires, to reach "
                                                     "the place first")
        if holds:
            with self.lock, self.connect() as connection:
                connection.executemany("UPDATE autosync SET state=?,detail=? WHERE place=? AND path=?",
                                       [(*hold, *identity) for identity, hold in holds.items()])
        return holds

    @batch_paths
    def auto_sync(self, now=None, only=None, *, pending_place=None):
        """`only` limits the scan to those (place, path) pairs plus files still in progress; None scans
        everything. A /wait flush includes unfinished files only from its own place.
        A blocked file waits for a file change, an explicit action or the periodic full scan.
        Returns when a still-settling save's debounce ends, so the caller can scan again then."""
        now = time.time() if now is None else now
        with self.connect() as connection:
            # An UPDATE takes the index write lock even when it matches nothing, so look first.
            overdue = connection.execute("""SELECT 1 FROM operations WHERE state='delivered'
                AND COALESCE(activity_at,delivered_at,created) < ? LIMIT 1""", (now - OPERATION_TIMEOUT_SECONDS,)).fetchone()
            expired = bridge_instances.overdue(connection, now) if self.instance_routes else ()
        if overdue or expired:
            with self.lock, self.connect() as connection:
                if overdue:
                    self.maintain_operations(connection, now)
                for place in expired:
                    bridge_instances.expire(connection, place, now)
        if not self.config.get("auto_sync", False):
            return None
        candidates = []
        settling = None
        debounce = self.config.get("sync_debounce_seconds", 1.5)
        with self.connect() as connection:
            paths = self._sync_paths(connection, only, pending_place)
            # Only where every write leaves a trace: a working watch, or the change time of POSIX.
            if only is None and (os.name != "nt" or self.local_files.watching):
                clean = self._clean_files(connection)
                paths = [identity for identity in paths if tuple(identity) not in clean]
        for offset in range(0, len(paths), MAINTENANCE_BATCH_SIZE):
            # A settled file needs no write, so scanning an idle workspace never takes the index write lock.
            with self.connect() as connection:
                unsettled = [identity for identity in paths[offset:offset + MAINTENANCE_BATCH_SIZE]
                             if self._unsettled(connection, identity["place"], identity["path"])]
            if not unsettled:
                time.sleep(0)
                continue
            with self.lock, self.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                for identity in unsettled:
                    row = connection.execute("SELECT b.place,b.path,b.source,s.source AS remote,s.metadata FROM file_bases b LEFT JOIN scripts s ON b.place=s.place AND b.path=s.path WHERE b.place=? AND b.path=?", (identity["place"], identity["path"])).fetchone()
                    if row is None:
                        continue
                    place, path = row["place"], row["path"]
                    previous = connection.execute("SELECT * FROM autosync WHERE place=? AND path=?", (place, path)).fetchone()
                    operation = connection.execute("""SELECT * FROM operations WHERE place=? AND path=? AND
                        (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0)) ORDER BY created DESC LIMIT 1""",
                        (place, path)).fetchone()
                    if operation is None and previous and previous["operation_id"]:
                        operation = connection.execute("SELECT * FROM operations WHERE id=?", (previous["operation_id"],)).fetchone()
                    try:
                        local = read_text(self.work_file(place, path))
                    except (OSError, UnicodeError, ValueError) as error:
                        # A locked file must not clear a previous rejection.
                        connection.execute("INSERT OR REPLACE INTO autosync VALUES(?,?,?,?,?,?,?)",
                                           (place, path, None, now, "blocked", str(error), operation["id"] if operation else None))
                        continue
                    observed_hash = digest(local) if local is not None else None
                    changed_at = previous["changed_at"] if previous and previous["observed_hash"] == observed_hash else now
                    state, detail = "waiting", "Waiting for a stable save and an available Studio"
                    if local is not None and local != row["source"]:
                        self.archive(connection, local)
                    base = row["source"]
                    if operation and operation["state"] == "expired" and json.loads(operation["result"]).get("delivery") in ("not_delivered", "epoch_fenced"):
                        operation = None
                    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
                    session = connection.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
                    file_identity = connection.execute("SELECT * FROM file_identities WHERE place=? AND path=?", (place, path)).fetchone()
                    identity_changed = bool(file_identity and session and
                        (file_identity["session"] != session["session"] or file_identity["instance_id"] != metadata.get("instance_id", "")))
                    if operation and operation["state"] == "rejected":
                        details = json.loads(operation["result"])
                        if details.get("write_attempted") is False and details.get("code") == "dependency_failed":
                            operation = None  # the module decides again whether this file can go
                    if operation and operation["state"] == "rejected":
                        retryable = details.get("write_attempted") is False and details.get("code") in RETRYABLE_REJECTIONS
                        if retryable and session and session["complete"] and session["last_snapshot"] >= (operation["completed_at"] or now) and row["remote"] == operation["baseline"] and metadata.get("instance_id") == operation["instance_id"]:
                            operation = None
                    if operation and operation["state"] == "uncertain":
                        state, detail = "blocked", "Delivery is uncertain; waiting for a fresh source observation or confirmation"
                    elif operation and operation["state"] in ("queued", "delivered"):
                        state, detail = "pending", "Awaiting Studio confirmation; never resend an uncertain delivery"
                    elif local is None and row["remote"] is None and not connection.execute(
                            "SELECT 1 FROM leases WHERE place=? AND path=?", (place, path)).fetchone():
                        # Deleted on both sides and kept in history; forget it, as rebase does, instead
                        # of reporting a deletion that waits for an action forever.
                        self.archive(connection, base)
                        for table in ("file_bases", "file_identities", "autosync"):
                            connection.execute(f"DELETE FROM {table} WHERE place=? AND path=?", (place, path))
                        continue
                    elif local is None or row["remote"] is None:
                        state, detail = "blocked", "File or Studio script was deleted; structural changes require an explicit action"
                    elif identity_changed and session and not session["complete"]:
                        # A reconnect opens a new session before its snapshot rebinds the scripts. Wait
                        # instead of sending, or every file warns about the same source until it finishes.
                        state, detail = "waiting", "Waiting for the place snapshot to rebind this script"
                    elif identity_changed:
                        state, detail = "blocked", source_diagnostic(base, local, row["remote"], identity_changed=True)["detail"]
                    elif operation and operation["state"] == "applied" and not operation["observed"]:
                        state, detail = "pending", "Applied; awaiting fresh Studio source observation"
                        if session and session["complete"] and now - (operation["completed_at"] or operation["created"]) > OPERATION_TIMEOUT_SECONDS:
                            self.invalidate_inventory(connection, place, "Applied result needs a fresh source inventory")
                    elif local is not None and same_code(local, row["remote"]):
                        if base != row["remote"]:
                            # A conflict was settled in the file. Over the old base its next edit would be one again.
                            connection.execute("INSERT OR REPLACE INTO file_bases VALUES(?,?,?)", (place, path, row["remote"]))
                        if previous is None:
                            continue
                        state, detail = "synced", ""
                        operation = None
                    elif operation and operation["state"] in ("rejected", "expired"):
                        result = json.loads(operation["result"])
                        reason = str(result.get("message") or result.get("error") or "no reason recorded")[:300]
                        state, detail = "blocked", (f"Previous delivery was {operation['state']} ({reason}); "
                                                    "inspect and rebase/resume explicitly")
                    elif connection.execute("SELECT 1 FROM leases WHERE place=? AND path=?", (place,path)).fetchone():
                        state, detail = "held", "Checkout is holding this file; apply or release when ready"
                    elif row["remote"] != base:
                        state, detail = "blocked", source_diagnostic(base, local, row["remote"])["detail"]
                    elif self._waits_for_answer(connection, place, path, observed_hash):
                        state, detail = "blocked", UNSAVED_EDIT
                    elif metadata.get("ambiguous") or not metadata.get("instance_id"):
                        state, detail = "blocked", "Ambiguous or unidentified instance; refresh or inspect in Studio"
                    elif self.package_delivery_block(place, metadata):
                        offline = self.config.get("package_mode") == "offline" and isinstance(metadata.get("package"), dict)
                        state, detail = ("package" if offline else "blocked"), self.package_delivery_block(place, metadata)
                    elif now - changed_at >= debounce or self.ready_saves.get((place, path)) == observed_hash:
                        candidates.append((place,path,observed_hash))
                    else:
                        settling = min(settling or math.inf, changed_at + debounce)
                    if state not in ("waiting", "pending"):
                        self.ready_saves.pop((place, path), None)
                    values = (place,path,observed_hash,changed_at,state,detail,operation["id"] if operation else None)
                    if previous is None or tuple(previous) != values:
                        connection.execute("INSERT OR REPLACE INTO autosync VALUES(?,?,?,?,?,?,?)", values)
            # Lets heartbeat and checkout writers in during a large scan.
            time.sleep(0)
        busy_places = set()
        holds = self._required_holds(candidates)
        batching = set()
        if candidates:
            with self.connect() as connection:
                batching = {row["place"] for row in connection.execute("SELECT * FROM sessions") if self._batches(row)}

        def send(files):
            queued = set()
            for place,path,observed_hash in files:
                if place in busy_places:
                    continue
                try:
                    state = self.queue_apply(place,path,automatic=True,expected_hash=observed_hash)["state"]
                    if state == "queued":
                        queued.add((place, path))
                    if state in ("waiting", "disabled", "paused") or state == "queued" and place not in batching:
                        busy_places.add(place)
                except WorkspaceUnavailable:
                    continue
                except ValueError as error:
                    with self.lock, self.connect() as connection:
                        connection.execute("UPDATE autosync SET state='blocked',detail=? WHERE place=? AND path=?", (str(error),place,path))
            return queued

        send([file for file in candidates if file[:2] not in holds])
        # A file can travel with the modules it requires once their operations exist, so each round can free more.
        waiting = [file for file in candidates if file[0] in batching and holds.get(file[:2], ("",))[0] == "waiting"][:64]
        while waiting and (sent := send(waiting)):
            waiting = [file for file in waiting if file[:2] not in sent]
        return settling

    def _file_key(self, place, path):
        return os.path.join(self.root, "studio", place, "Files", path.replace("/", os.sep))

    @batch_paths
    def archive_local_changes(self, fingerprints):
        """Returns the (place, path) pairs whose file changed since the last call. A file that cannot be read
        holds no other: auto_sync reports it as blocked, and a locked one counts as changed until it opens."""
        seen = self.local_files.look(self.config["places"], settle=False)
        doubtful = self.local_files.read_again()
        now = time.time_ns()
        overdue = {identity for identity, since in self.unsettled_files.items() if now - since > bridge_files.RACY_NS}
        with self.connect() as connection:
            versions = self._inventory_versions(connection)
            whole, moved = self._moved_files(fingerprints, versions, seen)
            moved.update(identity for identity in overdue.union(doubtful) if identity[0] not in whole)
            if not whole and not moved:
                if self.quiet_scan is not None:  # equal lists: kept, the next look tells them apart by identity alone
                    self.quiet_scan = fingerprints, versions, seen, len(fingerprints)
                return set()
            self.quiet_scan = None
            paths = []
            for place in sorted(whole):
                paths += connection.execute("SELECT place,path FROM file_bases WHERE place=? ORDER BY path", (place,))
            for identity in sorted(moved):
                paths += connection.execute("SELECT place,path FROM file_bases WHERE place=? AND path=?", identity)
        unfollowed = False  # a file that no listing or watch shows, or that did not open: every scan looks at it
        changed = []
        again = []
        locked = set()
        for place, name in paths:  # the database is reopened only on a change
            key = self._file_key(place, name)
            file = seen.get(place, {}).get(name)
            try:
                if file is None:  # not there, behind a link, or spelled in another case
                    file = bridge_files.seen_file(os.stat(key))
                    unfollowed = True
                elif file == bridge_files.HIDDEN:  # it is there, and whatever holds it may be saving it
                    raise PermissionError
            except (FileNotFoundError, NotADirectoryError):
                fingerprints.pop(key, None)
                self.unsettled_files.pop((place, name), None)
                self.local_files.trusted((place, name), doubtful.get((place, name)))
                continue
            except OSError:
                fingerprints.pop(key, None)
                locked.add((place, name))
                continue
            previous = fingerprints.get(key)
            if previous != file and previous != file[:2]:
                changed.append((place, name, key, file))
            elif (place, name) in doubtful or (place, name) in overdue:
                again.append((place, name, key, file))
        if whole:
            folders = tuple(self._file_key(place, "") for place in whole)
            for key in {key for key in fingerprints if key.startswith(folders)}.difference(
                    self._file_key(*row) for row in paths):
                del fingerprints[key]
        changed = self._rewritten(again, doubtful) + changed
        for offset in range(0, len(changed), MAINTENANCE_BATCH_SIZE):
            archived, recorded = {}, []
            with self.lock, self.connect() as connection:
                for place, name, key, file in changed[offset:offset + MAINTENANCE_BATCH_SIZE]:
                    try:
                        checked = time.time_ns()
                        source = read_text(self.work_file(place, name))
                    except UnicodeDecodeError:
                        connection.execute("DELETE FROM local_files WHERE place=? AND path=?", (place, name))
                        archived[key] = file
                        continue
                    except (OSError, ValueError):
                        source = None
                    if source is not None:
                        hashed = self.archive(connection, source)
                        base = connection.execute("SELECT source FROM file_bases WHERE place=? AND path=?", (place, name)).fetchone()
                        if base and source != base["source"]:
                            self.event(connection, place, name, "local_saved", {"hash": hashed})
                        recorded.append(self._record_file(connection, place, name, file, source, hashed, checked))
                        archived[key] = file
                    else:
                        fingerprints.pop(key, None)
                        unfollowed = True
            self._remember_files(recorded)
            fingerprints.update(archived)
            for place, name, key, _ in changed[offset:offset + MAINTENANCE_BATCH_SIZE]:
                if key in archived:
                    self.local_files.trusted((place, name), doubtful.get((place, name)))
            time.sleep(0)
        self._forget_files(paths, doubtful, overdue)
        if not (locked or unfollowed):
            self.quiet_scan = fingerprints, versions, seen, len(fingerprints)
        return locked.union((place, name) for place, name, _, _ in changed)

    def _moved_files(self, fingerprints, versions, seen):
        """(places to scan whole, {(place, path)} to look at in the others) since the last scan that left nothing
        open. Every change of a base raises the version of its place."""
        if (self.quiet_scan is None or self.quiet_scan[0] is not fingerprints
                or self.quiet_scan[3] != len(fingerprints)):
            return set(seen), set()
        _, before, files, _ = self.quiet_scan
        whole = {place for place in seen if versions.get(place) is None or versions[place] != before.get(place)
                 or place not in files}
        return whole, {(place, name) for place in seen.keys() - whole if files[place] is not seen[place]
                       for name, _ in files[place].items() ^ seen[place].items()}

    def _forget_files(self, paths, doubtful, overdue):
        """Files without a base are not scanned, so nothing recorded about them may be believed."""
        if not (doubtful or overdue):
            return
        based = {tuple(row) for row in paths}
        if gone := [identity for identity in doubtful if identity not in based]:
            with self.lock, self.connect() as connection:
                connection.executemany("DELETE FROM local_files WHERE place=? AND path=?", gone)
            for identity in gone:
                self.local_files.trusted(identity, doubtful[identity])
        for identity in overdue - based:
            self.unsettled_files.pop(identity, None)

    @staticmethod
    def _inventory_versions(connection):
        try:
            return dict(connection.execute("SELECT place,version FROM inventory_versions").fetchall())
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
            return {}

    def _clean_files(self, connection):
        """{(place, path): seen_file} of the files that hold the source of their base and of the place, with nothing
        recorded or on its way. Told by the record of each file, without opening one."""
        seen = self.local_files.look(self.config["places"])
        doubtful = self.local_files.read_again()
        connection.execute("BEGIN")
        clean = {}
        for place, files in seen.items():
            comparison = self._comparison(connection, place)
            known = self.known_files(connection, place, version=self._file_version(connection, place))
            for path, source_hash in comparison.based.items():
                file = known.get(path)
                if path not in comparison.replaced and self._recorded(file, files.get(path), source_hash):
                    clean[place, path] = file.seen
        for row in connection.execute("""SELECT place,path FROM autosync UNION SELECT place,path FROM operations
                WHERE state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0)"""):
            clean.pop(tuple(row), None)
        for identity in doubtful:
            clean.pop(identity, None)
        return clean

    def known_fingerprints(self):
        """What archive_local_changes would hold after reading every file that is as this index last saw it. The
        contents are still read once, a few at a time: see `inherited`."""
        with self.connect() as connection:
            clean = self._clean_files(connection)
        self.inherited, self.heard = deque(clean), set()
        return {self._file_key(*identity): file for identity, file in clean.items()}

    def verify_inherited(self, count=INHERITED_BATCH):
        """Has the next scan read some of the files taken from the record of an earlier process."""
        for _ in range(min(count, len(self.inherited))):
            place, path = self.inherited[0]
            self.local_files.touch(place, [path])  # first, so that the file is in one of the two at any moment
            self.inherited.popleft()

    def _record_file(self, connection, place, name, file, source, hashed, checked):
        known = bridge_files.record(connection, place, name, file, source, hashed, checked)
        return (place, name), None if known.settled or known.written > checked else known.written

    def _remember_files(self, recorded):
        """Only after commit: a failed scan cannot settle a file."""
        for identity, written in recorded:
            if written is None:
                self.unsettled_files.pop(identity, None)
            else:
                self.unsettled_files[identity] = written

    def _rewritten(self, files, doubtful):
        """Of these files, reported as written or read right after their save, the ones that hold another text
        under the same time and size."""
        rewritten = []
        for offset in range(0, len(files), MAINTENANCE_BATCH_SIZE):
            same = []
            with self.lock, self.connect() as connection:
                for place, name, key, file in files[offset:offset + MAINTENANCE_BATCH_SIZE]:
                    checked = time.time_ns()
                    try:
                        source = read_text(self.work_file(place, name))
                    except (OSError, ValueError):
                        source = None
                    row = connection.execute("SELECT hash FROM local_files WHERE place=? AND path=?", (place, name)).fetchone()
                    if source is None or not row or row["hash"] != digest(source):
                        rewritten.append((place, name, key, file))
                        continue
                    same.append(self._record_file(connection, place, name, file, source, row["hash"], checked))
            self._remember_files(same)
            for identity, _ in same:
                self.local_files.trusted(identity, doubtful.get(identity))
        return rewritten

    def unread_files(self, changed, fingerprints):
        """The files archive_local_changes returned without reading them."""
        return {(place, name) for place, name in changed
                if str(self.root / "studio" / place / "Files" / name) not in fingerprints}

    def write_sync_status(self):
        report = self.status(launches=REPORT_LAUNCH_SECONDS)
        for entry in report.values():
            entry.pop("heartbeat_age_seconds", None)
        destination = self.root / "studio/sync-status.json"
        try:
            previous = json.loads(read_text(destination) or "{}")
        except ValueError:
            previous = {}
        last_update = previous.pop("_updated_at", 0)
        if previous != report or time.time() - last_update >= 5:
            report["_updated_at"] = time.time()
            output = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
            atomic_write(destination, output, 0o444, durable=False)  # regenerated every few seconds

    def operation(self, operation_id):
        with self.connect() as connection:
            if self.operation_columns is None:
                self.operation_columns = {row["name"] for row in connection.execute("PRAGMA table_info(operations)")}
            hash_column = "source_hash" if "source_hash" in self.operation_columns else "NULL AS source_hash"
            epoch_column = "epoch" if "epoch" in self.operation_columns else "NULL AS epoch"
            row = connection.execute("SELECT id,place,path,state,result,delivered_at,activity_at,completed_at,observed,session,instance_id,"
                                     + epoch_column + "," + hash_column + " FROM operations WHERE id=?", (operation_id,)).fetchone()
            if not row:
                return bridge_instances.receipt(connection, operation_id)
            result = dict(row)
            requested_hash = result.pop("source_hash") or self.operation_hashes.get(operation_id)
            if requested_hash is None:
                # Legacy operations need one source read, not a full transfer and SHA-256 on every poll.
                requested_hash = digest(connection.execute("SELECT source FROM operations WHERE id=?", (operation_id,)).fetchone()[0])
                if len(self.operation_hashes) >= 128:
                    self.operation_hashes.pop(next(iter(self.operation_hashes)))
                self.operation_hashes[operation_id] = requested_hash
            result["requested_sha256"] = requested_hash
            session, instance_id = result.pop("session"), result.pop("instance_id")
            operation_epoch = result.pop("epoch")
            result["result"] = json.loads(result["result"])
            if result["state"] == "applied" and result["observed"]:
                epoch = ",c.epoch" if "~g" in result["path"] else ""
                remote = connection.execute(f"""SELECT s.hash,s.updated,s.metadata,c.session{epoch} FROM scripts s
                    LEFT JOIN sessions c ON c.place=s.place WHERE s.place=? AND s.path=?""",
                                            (result["place"], result["path"])).fetchone()
                metadata = json.loads(remote["metadata"]) if remote else {}
                if remote:
                    result["current_sha256"] = remote["hash"]
                    result["current_observed_at"] = remote["updated"]
                same_identity = bool(remote and remote["session"] == session and
                                     (not epoch or remote["epoch"] == operation_epoch) and
                                     not metadata.get("ambiguous") and metadata.get("instance_id") == instance_id)
                result["current_identity_matches"] = same_identity
                if same_identity:
                    result["confirmed_sha256"] = remote["hash"]
                    result["observed_at"] = remote["updated"]
                if result["result"].get("observed_sha256"):
                    result["historical_confirmed_sha256"] = result["result"]["observed_sha256"]
                result["source_matches_requested"] = bool(same_identity and remote["hash"] == requested_hash)
            return result

    def wait_operation(self, operation_id, timeout):
        """Holds no database lock while waiting."""
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Operation timeout must be a finite nonnegative number")
        deadline = time.monotonic() + timeout
        while True:
            result = self.operation(operation_id)
            if result["state"] == "applied" and result["observed"]:
                return result
            if result["state"] not in ("queued", "delivered", "applied"):
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {**result, "timed_out": True, "timeout_seconds": timeout,
                        "hint": f"operation {operation_id}"}
            time.sleep(min(0.2, remaining))

    def changes(self, place):
        """Every file whose local copy is not known to equal the place. `state` says why: modified (differs
        from its base), place_ahead or deleted_in_studio (the place moved, the file did not), unbased (differs
        from the place and no base dates either), local_only (not in the place) or unknown (no inventory yet).
        `inventory` says whether the place side is being observed now; when it is not, nothing here is current.
        `line_endings_only` counts the files whose code is that of the place. They are no change, so only one without a
        base, whose edits would not be sent, is listed."""
        inventory, changes = self.differing_files(place)
        listed = [change for change in changes if "line_endings_only" not in change or change["state"] == "unbased"]
        with self.connect() as connection:
            paused = self.outbound_pause(connection, place)["paused"]
        return {"status": self.status(place), "inventory": inventory, "changes": listed, "outbound_paused": paused,
                "line_endings_only": sum("line_endings_only" in change for change in changes)}

    @batch_paths
    def differing_files(self, place, *, prove=False, until=math.inf):
        """(inventory, changes). The changes are None when files are left to open at `until`, on the monotonic clock. With
        prove, a file is also opened when its size and time are all that says it is the recorded one: Windows tells no
        change that keeps both, unless the folder watch heard every write since this bridge read the file."""
        changes = []

        def add(change, local, remote):
            if same_but_line_endings(local, remote):
                change["line_endings_only"] = True
            changes.append(change)

        if place not in self.config["places"]:
            raise ValueError("Unknown place alias; use a name from studio-workflow.json")
        # A committed scan can clear its notices after our SQLite snapshot starts.
        seen = self.local_files.look([place])[place]
        unheard = set(self.inherited) - self.heard if prove else set()
        doubtful = unheard.union(self.local_files.read_again())
        with self.connect() as connection:
            connection.execute("BEGIN")  # one revision for the whole list
            session, readiness = self._readiness(connection, place)
            inventory = self._inventory(connection, place, session, readiness)
            current = inventory["state"] in ("current", "updating")
            comparison = self._comparison(connection, place)
            trusted = (os.name != "nt" or self.local_files.watching) if prove else not self.local_files.lost_watch
            known = self.known_files(connection, place, version=self._file_version(connection, place)) if trusted else {}
            for path, same in comparison.based.items():
                file = known.get(path)
                if same and self._recorded(file, seen.get(path), same) and (place, path) not in doubtful:
                    continue
                row = connection.execute("""SELECT b.path,b.source,s.source AS remote FROM file_bases b LEFT JOIN scripts s
                    ON b.place=s.place AND b.path=s.path WHERE b.place=? AND b.path=?""", (place, path)).fetchone()
                if row is None:
                    continue
                if time.monotonic() >= until:
                    return inventory, None
                local = read_text(self.work_file(place, path))
                if local is not None and local == row["remote"]:
                    if (place, path) in unheard:  # the next answer goes on from here
                        self.heard.add((place, path))
                    continue  # whatever base is recorded
                if local != row["source"]:
                    state = "modified"
                else:
                    state = "place_ahead" if row["remote"] is not None else "deleted_in_studio"
                add({"path": row["path"], "state": state, "local_hash": digest(local) if local is not None else None,
                     "baseline_hash": digest(row["source"]),
                     "studio_changed": (row["remote"] != row["source"]) if current else "unknown"}, local, row["remote"])
            unbased = set(comparison.unbased)
            for path in sorted(seen.keys() - comparison.based.keys()):
                if time.monotonic() >= until:
                    return inventory, None
                try:
                    local = read_text(self.work_file(place, path))
                except (OSError, UnicodeError, ValueError):
                    local = None
                change = {"path": path, "state": "local_only", "local_hash": digest(local) if local is not None else None}
                remote = None
                if path in unbased:
                    remote = connection.execute("SELECT source FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
                    if remote is None or local == remote["source"]:
                        continue
                    change.update(state="unbased", studio_hash=digest(remote["source"]))
                elif inventory["state"] == "absent":
                    change["state"] = "unknown"
                add(change, local, remote["source"] if remote else None)
        return inventory, changes

    @staticmethod
    def _pending_operations(connection, place, paths=None):
        """An operation guards its original path. A rename in the same session and epoch also guards the
        destination until the write settles. Look for destinations only among the paths the caller needs."""
        # Two searches, since with OR SQLite walks every write the index keeps.
        pending, moved = {}, {}
        for row in connection.execute("""WITH active AS (
                SELECT id,path,state,observed,session,epoch,instance_id,created FROM operations
                    WHERE state='applied' AND observed=0 AND +place=?1 UNION ALL
                SELECT id,path,state,observed,session,epoch,instance_id,created FROM operations
                    WHERE place=?1 AND state IN ('queued','delivered','uncertain'))
            SELECT o.id,o.path,o.state,o.observed,CASE WHEN o.state<>'queued' AND o.session=c.session AND o.epoch=c.epoch
                AND o.instance_id IS NOT json_extract(s.metadata,'$.instance_id') THEN o.instance_id END AS moved
            FROM active o LEFT JOIN sessions c ON c.place=?1 LEFT JOIN scripts s ON s.place=?1 AND s.path=o.path
            ORDER BY o.created""", (place,)):
            pending[row["path"]] = row
            if row["moved"]:
                moved[row["moved"]] = row
        if moved:
            query = "SELECT path,json_extract(metadata,'$.instance_id') FROM scripts WHERE place=?"
            targets = (connection.execute(query, (place,)) if paths is None else
                       chain.from_iterable(connection.execute(query + " AND path=?", (place, path)) for path in paths))
            for path, instance in targets:
                if instance in moved:
                    pending.setdefault(path, moved[instance])
        return pending

    @classmethod
    def writes_going(cls, connection, place):
        """{path: state} of the writes that left a file and were not yet observed in the place."""
        return {path: row["state"] for path, row in cls._pending_operations(connection, place).items()}

    @staticmethod
    def _recorded(file, seen, source_hash):
        """Whether the record of a file proves that it holds this text without opening it."""
        return file is not None and file.hash == source_hash and file.settled and file.seen == seen

    def _opened(self, place, paths):
        identities = ((place, path) for path in paths)
        if len(paths) <= bridge_files.FEW_FILES:
            yield from self._texts(None, identities)
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=bridge_files.READERS) as pool:
            yield from self._texts(pool, identities, window=2 * bridge_files.READERS)

    def _verify_scripts(self, connection, place, version):
        """Only script facts, never the state of files or pending writes."""
        kept = self.verifications.get(place)
        if kept and version is not None and kept[0] == version:
            return kept[1]
        hashes, groups, identified = {}, {}, 0
        for path, hashed, raw in connection.execute(
                "SELECT path,hash,metadata FROM scripts WHERE place=? ORDER BY path", (place,)):
            hashes[path] = hashed
            metadata = json.loads(raw) if raw else {}
            if metadata.get("script_guid"):
                identified += 1
            if metadata.get("ambiguous"):
                parts = path.split("/")
                index = next((i for i, part in enumerate(parts) if re.search(r"~\d+(\.|$)", part)), len(parts) - 1)
                parent = "/".join(parts[:index]) or "(root)"
                name = re.sub(r"~\d+(\..*)?$", "", parts[index])
                root = parts[0].split("~", 1)[0]
                category = ("active_code" if root in {"ReplicatedStorage", "ServerScriptService", "ReplicatedFirst",
                                                       "StarterPlayer", "StarterGui", "StarterPack", "Workspace"}
                            else "storage" if root == "ServerStorage" else "other")
                group = groups.setdefault((parent, name), {"name": name, "parent": parent, "category": category,
                                                          "scripts": []})
                group["scripts"].append(path)
        result = hashes, groups, identified
        if version is not None:
            self.verifications[place] = version, result
        return result

    @batch_paths
    def verify(self, place, limit=20):
        """Read-only. Ambiguous paths (siblings sharing a name) come with a rename suggestion. A file that differs from
        the place only in its line endings holds the same code: it is listed apart, and is out of sync only while no
        later edit of it would be sent. A file whose size and time are those of its record is compared by the hash
        recorded for it, and only the others are opened. Windows tells no change that keeps both, so without the watch
        of the folder every file is opened there."""
        began = time.monotonic()
        if place not in self.config["places"]:
            raise ValueError("Unknown place alias; use a name from studio-workflow.json")
        seen = self.local_files.look([place])[place]
        doubtful = {path for name, path in self.local_files.read_again() if name == place}
        with self.connect() as connection:
            connection.execute("BEGIN")
            status = self._status(connection, place, compact=True)[place]
            inventory = self._inventory(connection, place, *self._readiness(connection, place))
            version = self._inventory_versions(connection).get(place)
            hashes, groups, identified = self._verify_scripts(connection, place, version)
            sync = {row["path"]: (row["state"], row["detail"]) for row in connection.execute(
                "SELECT path,state,detail FROM autosync WHERE place=?", (place,))}
            going = self.writes_going(connection, place)
            if os.name == "nt" and not self.local_files.watching:
                unread = list(hashes)
            else:
                shelf = self._shelf(connection, place, seen, version, hashes)
                doubtful.update(path for path, (state, _) in sync.items() if state != "synced")
                unread = sorted(shelf.stale | (doubtful & hashes.keys()))
            differences, based = {}, set()
            with closing(self._opened(place, unread)) as files:
                for path, local in zip(unread, files):
                    if local is None or local is False:
                        differences[path] = "missing"
                        continue
                    text = connection.execute("SELECT source FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()[0]
                    if local != text:
                        differences[path] = "endings" if same_but_line_endings(local, text) else "modified"
                        if connection.execute("SELECT 1 FROM file_bases WHERE place=? AND path=?", (place, path)).fetchone():
                            based.add(path)
        differing, line_endings, missing_local, unsent = [], [], [], False
        for path, difference in differences.items():
            if difference == "missing":
                missing_local.append(path)
            else:
                state, detail = sync.get(path, (None, None))
                # Without a base nothing is ever sent or refreshed: only an explicit rebase binds the file.
                state = state or ("not_scanned" if path in based else "unbased")
                listed = differing
                if difference == "endings":
                    listed = line_endings
                    unsent = unsent or path not in based or state in ("blocked", "package")
                listed.append({"path": path, "sync": state, **({"detail": detail} if detail else {})})
        pending = [{"path": path, "state": going[path]} for path in sorted(hashes.keys() & going.keys())]
        local_only = sorted(path for path in seen if path not in hashes)
        categories = {category: {"groups": 0, "scripts": 0} for category in ("active_code", "storage", "other")}
        ambiguous = []
        for category, totals in categories.items():
            for group in groups.values():
                if category != group["category"]:
                    continue
                totals["groups"] += 1
                totals["scripts"] += len(group["scripts"])
                if len(ambiguous) < limit:
                    ambiguous.append({**group, "scripts": group["scripts"][:limit], "script_count": len(group["scripts"]),
                                      "suggestion": f"Rename the siblings named {group['name']!r} under {group['parent']} "
                                      "in Studio after checking their references. Ordinal paths cannot receive edits."})
        return {
            "place": place, "state": status.get("state"), "inventory": inventory,
            **({"outbound_paused": True} if status.get("outbound_paused") else {}),
            "in_sync": (inventory["state"] == "current" and not differing and not local_only and not missing_local
                        and not unsent and not pending),
            "scripts": len(hashes), "matching": len(hashes) - len(differences),
            "spent_ms": {"proof": round((time.monotonic() - began) * 1000)},
            **({"pending_writes": pending[:limit], "pending_writes_count": len(pending)} if pending else {}),
            "differing": differing[:limit], "differing_count": len(differing),
            "line_endings_only": line_endings[:limit], "line_endings_only_count": len(line_endings),
            "local_only": local_only[:limit], "local_only_count": len(local_only),
            "missing_local": missing_local[:limit], "missing_local_count": len(missing_local),
            # The list has one entry per group of same-named siblings, hence two counts.
            "ambiguous": ambiguous, "ambiguous_groups": len(groups),
            "ambiguous_scripts": sum(len(group["scripts"]) for group in groups.values()),
            "ambiguous_by_category": categories, "guid_identified_scripts": identified,
            "category_note": "Location suggests review priority only. Active code may be unused. ServerStorage can "
                             "contain live dependencies as well as possible backups.",
            "note": ("The list of scripts is still arriving: these counts are of the part received so far. "
                     if "updating" in inventory else "") +
                    ("The sync is paused: nothing listed here leaves the files. " if status.get("outbound_paused") else "") +
                    "Compared with the last observed place source; differing files that are waiting or pending are "
                    "still being sent (wait_synced), blocked ones need rebase or resume. Unbased files are never "
                    "sent until a rebase binds them, and local_only files are not in the place at all. "
                    "pending_writes already left their files and can still reach the place, or did and were not "
                    "observed there yet, whatever the files hold now. "
                    "line_endings_only files hold the code of the place with CRLF for LF, or the other way round.",
        }

    def history(self, place, path):
        with self.connect() as connection:
            rows = connection.execute("SELECT kind,at,details FROM events WHERE place=? AND path=? ORDER BY id DESC LIMIT 30", (place, safe_relative(path))).fetchall()
        return {"events": [dict(row) for row in rows]}

    def export_version(self, source_hash, output):
        with self.connect() as connection:
            row = connection.execute("SELECT source FROM history WHERE hash=?", (source_hash,)).fetchone()
        if not row:
            raise ValueError("Unknown version hash")
        output = output.resolve()
        if output.exists():
            raise ValueError("Recovery output already exists; choose a new filename")
        atomic_write(output, row["source"])
        return {"exported": str(output), "hash": source_hash}

    def checkpoint(self, place, known=None):
        """`known` is {path: hash} of the last checkpoint this process made, updated here. With it only the scripts
        that changed are compared, and None is returned when there is none."""
        if place not in self.config["places"]:
            raise ValueError("Unknown place")
        with (self.state / f"checkpoint-{place}.lock").open("a+b") as lockfile:
            lock_file(lockfile)
            with self.connect() as connection:
                self.require_ready(connection, place)
                connection.execute("BEGIN")
                current = dict(connection.execute("SELECT path,hash FROM scripts WHERE place=? ORDER BY path", (place,)).fetchall())
                if known and known == current:
                    return None
                changed = [path for path, source_hash in current.items() if not known or known.get(path) != source_hash]
                rows = [connection.execute("SELECT path,source FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
                        for path in changed]
            repository = self.state / "git" / place
            repository.mkdir(parents=True, exist_ok=True)
            hooks = self.state / "git-empty-hooks"
            hooks.mkdir(exist_ok=True)
            attributes = self.state / "git-empty-attributes"
            if not attributes.exists():
                atomic_write(attributes, "", 0o600)

            def git(*arguments, check=True):
                return subprocess.run(["git", "-c", f"core.hooksPath={hooks.as_posix()}", "-c", "core.autocrlf=false",
                                       "-c", f"core.attributesFile={attributes.as_posix()}", *arguments],
                                      cwd=repository, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                      check=check, timeout=55)

            if not (repository / ".git").exists():
                git("init", "-q")
            directories = {}
            for path in git("ls-files", "-z").stdout.split("\0"):
                if path and path not in current:
                    inside(repository, path, directories).unlink(missing_ok=True)
            for row in rows:
                path = inside(repository, row["path"], directories)
                if read_text(path) != row["source"]:
                    # The next process compares every copy again.
                    atomic_write(path, row["source"], 0o600, durable=False)
            git("add", "--all", "--", ".")
            if git("diff", "--cached", "--quiet", check=False).returncode:
                git("-c", "user.name=Studio Workflow", "-c", "user.email=studio-workflow@localhost", "commit", "-q", "-m", "Studio source checkpoint")
            head = git("rev-parse", "HEAD", check=False)
            if known is not None:
                known.clear()
                known.update(current)
            return {"repository": str(repository), "commit": head.stdout.strip() if head.returncode == 0 else None, "scripts": len(current)}


class _Workers:
    """Threads that answer requests, kept for the next one. On a busy PC a new thread can take a second or more to
    get its first turn, and a server that starts one per request accepts nothing meanwhile."""
    READY = 4
    KEPT = 16

    def __init__(self):
        self.lock = threading.Lock()
        self.requests = queue.SimpleQueue()
        self.free = 0  # threads without a request, less the requests without a thread
        self.short = threading.Semaphore(0)
        self.closed = False

    def start(self):
        threading.Thread(target=self._grow, daemon=True, name="request threads").start()

    def submit(self, answer):
        with self.lock:
            self.free -= 1
            short = self.free < 1
        self.requests.put(answer)
        if short:
            self.short.release()

    def _grow(self):
        for _ in range(self.READY):
            threading.Thread(target=self._run, daemon=True, name="request").start()
        while True:
            self.short.acquire()
            if self.closed:
                return
            threading.Thread(target=self._run, daemon=True, name="request").start()

    def _run(self):
        while True:
            with self.lock:
                if self.free >= self.KEPT:
                    return
                self.free += 1
            answer = self.requests.get()
            if answer is None:
                self.requests.put(None)  # for the next thread
                return
            answer()

    def close(self):
        self.closed = True
        self.short.release()
        self.requests.put(None)


def make_server(workspace: Workspace, wake=None):
    wakeups = Wakeups(workspace)
    workers = _Workers()
    from . import code_identity
    code = code_identity()

    class Loopback(ThreadingHTTPServer):
        allow_reuse_address = os.name != "nt"

        def server_bind(self):
            if self.address_family == socket.AF_INET6:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            if os.name == "nt":
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            # HTTPServer.server_bind also resolves the host's name, and that reverse lookup can take
            # half a minute. Nothing reads server_name.
            TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

        def process_request(self, request, client_address):
            workers.submit(functools.partial(self.process_request_thread, request, client_address))

        def handle_error(self, request, client_address):
            error = sys.exc_info()[1]
            if not isinstance(error, ConnectionError):  # the client left before its request ended
                report_failure("request", error)

    class IPv6Loopback(Loopback):
        address_family = socket.AF_INET6

    class Server(Loopback):
        ipv6 = None

        def __init__(self, address, handler):
            self.listeners_stopped = threading.Event()
            self.workspace_lock = (workspace.state / "bridge.lock").open("a+b")
            try:
                try:
                    lock_file(self.workspace_lock, blocking=False)
                except BlockingIOError as error:
                    raise WorkspaceUnavailable(
                        f"StudioWorkflow bridge is already running for workspace {workspace.root}"
                    ) from error
                try:
                    super().__init__(address, handler)
                    if socket.has_ipv6:
                        try:
                            self.ipv6 = IPv6Loopback(("::1", self.server_port), handler)
                        except OSError as error:
                            if error.errno not in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT):
                                raise
                except OSError as error:
                    from .bridge_ports import record_failure
                    if report := record_failure(workspace, error):
                        error.add_note(report["error"] + " " + report["action"])
                    raise
                try:
                    (workspace.state / "bridge_bind_failed.json").unlink(missing_ok=True)
                except OSError:
                    pass
            except BaseException:
                if hasattr(self, "socket"):
                    self.server_close()
                else:
                    self.workspace_lock.close()
                raise

        def serve_forever(self, poll_interval=0.5):
            workers.start()
            if self.ipv6 is None:
                return super().serve_forever(poll_interval)
            worker = threading.Thread(target=self.ipv6.serve_forever, args=(poll_interval,), daemon=True)
            worker.start()
            try:
                super().serve_forever(poll_interval)
            finally:
                self.ipv6.shutdown()
                worker.join()
                self.listeners_stopped.set()

        def shutdown(self):
            super().shutdown()
            if self.ipv6 is not None:
                self.listeners_stopped.wait()

        def server_close(self):
            wakeups.stopped.set()
            workers.close()
            try:
                if self.ipv6 is not None:
                    self.ipv6.server_close()
                super().server_close()
            finally:
                self.workspace_lock.close()

    class Handler(BaseHTTPRequestHandler):
        def respond(self, code, body):
            data = json.dumps(body, ensure_ascii=False).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return True
            except ConnectionError:  # the client left before its answer
                return False

        def authenticated(self):
            return hmac.compare_digest(self.headers.get("X-Studio-Workflow-Key", ""), workspace.key)

        def do_GET(self):
            if not self.authenticated():
                self.respond(401, {"error": "Authentication required"})
                return
            if urlparse(self.path).path == "/wakeup":
                wakeups.handle(self)
                return
            url = urlparse(self.path)
            query = {name: values[-1] for name, values in parse_qs(url.query).items()}
            if url.path == "/health":
                body = {"ok": True, "wakeup": wakeups.status(), "code": code, "routes": ROUTES}
                if query.get("status") != "0":
                    body["status"] = workspace.status()
                self.respond(200, body)
            elif url.path == "/status":
                place = query.get("place")
                if place is not None and place not in workspace.config["places"]:
                    self.respond(400, {"error": "Unknown place"})
                else:
                    self.respond(200, {"ok": True, "status": workspace.status(place, compact=query.get("compact") == "1")})
            elif url.path == "/search":
                try:
                    limit = int(query.get("limit", "8"))
                    text, place = query.get("query", ""), query.get("place")
                    if place is not None and place not in workspace.config["places"]:
                        raise ValueError("Unknown place")
                    self.respond(200, workspace.query(text, place, limit, observed=query.get("observed") == "1"))
                except ValueError as error:
                    self.respond(400, {"error": str(error)})
                except (OSError, sqlite3.Error) as error:
                    report_failure("request", error)
                    self.respond(500, {"error": type(error).__name__ + ": " + str(error)})
            else:
                self.respond(404, {"error": "Not found"})

        def take_body(self):
            """Windows resets a connection closed with unread data, and the client gets the reset
            instead of the refusal."""
            try:
                left = min(int(self.headers.get("Content-Length", "0")), MAX_BODY)
                self.connection.settimeout(REFUSED_BODY_SECONDS)
                while left > 0:
                    taken = self.rfile.read(min(left, 65536))
                    if not taken:
                        break
                    left -= len(taken)
            except (ValueError, OSError):
                pass

        def dropped(self):
            """Whether the other side closed this request. A closed socket is readable and has nothing to read."""
            try:
                readable, _, _ = select.select([self.connection], [], [], 0)
                return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
            except (OSError, ValueError):
                return True

        def do_POST(self):
            if not self.authenticated():
                self.take_body()
                self.respond(401, {"error": "Authentication required"})
                return
            path = urlparse(self.path).path
            if path in OPEN_ROUTES:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_BODY:
                        raise ValueError("Batch must be between 1 and 768 KiB")
                    payload = json.loads(self.rfile.read(length))
                    if path == "/console":
                        answer = workspace.receive_console(payload)
                    elif not isinstance(payload, dict):
                        raise ValueError("Expected an object payload")
                    elif path == "/poll":
                        answer = workspace.poll(payload, self.dropped, wakeups.stopped.is_set)
                    elif path == "/wait":
                        answer = workspace.wait(payload, wakeups.stopped.is_set)
                    elif path in ("/instance/request", "/instance/status"):
                        answer = bridge_instances.client(workspace, path, payload)
                    else:
                        answer = workspace.wake(payload)
                    if answer is not None:
                        self.respond(200, answer)
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
                    self.respond(400, {"error": str(error)})
                except (OSError, sqlite3.Error) as error:
                    report_failure("request", error)
                    self.respond(500, {"error": type(error).__name__ + ": " + str(error)})
                return
            # A heartbeat brings nothing to scan for, except the first one after a time without Studio.
            if wake is not None and not (path == "/heartbeat" and workspace.scans_live):
                wake.set()
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    self.respond(413, {"error": "Batch must be between 1 and 768 KiB"})
                    return
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Expected an object payload")
                version = payload.get("protocol_version", 1)
                endpoint = urlparse(self.path).path
                if type(version) is int and version >= 2:
                    client = workspace.resolve_client(endpoint, payload, self.client_address[1],
                                                      self.server.server_port)
                    result = workspace.try_receive(endpoint, payload, client)
                    if result is None:
                        result = {"ok": True, "retry": True, "retry_after_seconds": 0.2}
                else:
                    result = workspace.receive(endpoint, payload)
                self.respond(200, result)
            except (ValueError, KeyError, TypeError) as error:
                self.respond(409, {"error": str(error)})
            except Exception as error:
                report_failure("request", error)
                self.respond(500, {"error": type(error).__name__ + ": " + str(error)})

        def log_message(self, *args):
            pass

    server = Server(("127.0.0.1", workspace.config["port"]), Handler)
    workspace.instance_routes = True
    return server


CONSOLE_SOURCES = ("edit", "server", "client")
CONSOLE_LEVELS = ("output", "info", "warning", "error")
CONSOLE_BATCH_LIMIT = 500
CONSOLE_TEXT_LIMIT = 4000
CONSOLE_KEEP = 5000  # newest lines kept per place
CONSOLE_ECHO_SECONDS = 1.0  # max stamp gap between a Play line and its Edit copy
FULL_SCAN_SECONDS = 30
WATCHED_FULL_SCAN_SECONDS = 120  # the watch names each change, and says when it lost one
REPORT_LAUNCH_SECONDS = 15
IDLE_TICK_SECONDS = 10
SCAN_PAUSE_SECONDS = 0.25
REPORT_DELAY_SECONDS = 3
BUSY_RETRY_SECONDS = 5
UNWATCHED_TICK_SECONDS = 0.5  # nothing but the scan notices a save there
OPEN_ROUTES = frozenset({"/console", "/poll", "/wait", "/wake", "/instance/request", "/instance/status"})  # no observer receipt


def maintenance_timeout(live, settling, now, tick=1):
    """Seconds. The floor keeps a burst of saves from causing many stat scans per second."""
    if not live:
        return IDLE_TICK_SECONDS
    return tick if settling is None else min(tick, max(settling - now, SCAN_PAUSE_SECONDS))


def scan_pause(spent):
    """Before a save can start another scan. A burst never keeps the scans busy more than a fifth of the time."""
    return min(SCAN_PAUSE_SECONDS, 4 * spent)


def next_scan_at(now, timeout, due):
    """`due` is when the next save is ready. One already in the past was missed by a scan that failed, so it
    waits for the shortest pause instead of repeating that scan without rest."""
    return min(now + timeout, due if due > now else now + SCAN_PAUSE_SECONDS)


class _ScanScope:
    """Which files a scan goes over while Studio is connected. Looking at every script takes 0.3 s on a large game."""

    def __init__(self):
        self.forget()

    def forget(self):
        """The next scan goes over every file."""
        self.whole = self.blocked = -math.inf

    def next(self, workspace, changed, now, watching):
        """None for every file. A blocked one can be free again after a change in Studio, which wakes no scan."""
        if now - self.whole >= (WATCHED_FULL_SCAN_SECONDS if watching else FULL_SCAN_SECONDS):
            self.whole = self.blocked = now
            return None
        if now - self.blocked >= FULL_SCAN_SECONDS:
            self.blocked = now
            return changed | workspace.blocked_files()
        return changed


def report_due(now, last, changed, save_due):
    """It reads every script's metadata, so scans closer than a second share one report, and a save about to be
    sent goes first. Saves that never stop hold it for REPORT_DELAY_SECONDS at most."""
    if save_due < math.inf and now - last < REPORT_DELAY_SECONDS:
        return False
    return bool(changed) or now - last >= 1


class _Checkpoints:
    """Copies the places to their local Git history on a thread of its own: it takes seconds on a large place, and
    saves wait for the maintenance thread."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.known = {}
        self.thread = None

    def start(self, places):
        if places and not (self.thread and self.thread.is_alive()):
            self.thread = threading.Thread(target=self._run, args=(places,), daemon=True, name="checkpoint")
            self.thread.start()

    def _run(self, places):
        yield_turns()
        for place in places:
            try:
                self.workspace.checkpoint(place, self.known.setdefault(place, {}))
            except Exception as error:
                report_failure("checkpoint", error)


class _RecoverySchedule:
    """Coalesce committed changes per place. Optional short checks never drive disk scans."""

    def __init__(self, workspace, recovery):
        self.ws = workspace
        self.recovery = recovery
        self.regular = 0
        self.due = {}
        self.extra = {}

    def tick(self):
        ws = self.ws
        now = time.monotonic()
        with ws.recovery_lock:
            places, ws.recovery_events = ws.recovery_events, set()
        regular = now >= self.regular
        if regular:
            self.regular = now + RECOVERY_INTERVAL
            self.extra.clear()
            places.update(ws.config["places"])
        else:
            for place, deadline in self.due.items():
                if deadline <= now and place not in places:
                    places.add(place)
                    self.extra[place] = self.extra.get(place, 0) + 1
        for place in places:
            self.due.pop(place, None)
            try:
                if regular:
                    _record_unexpected_exit(ws.state, place, ws.config["places"][place]["place_id"])
                ws._verify_handoff(place)
            except (OSError, sqlite3.Error, ValueError, RuntimeError, ImportError, OverflowError, RecursionError):
                pass
            try:
                self.recovery.tick(place)
                deadline = ws.reconnect_status.get(place, {}).get("next_check_monotonic")
                if (type(deadline) is float and math.isfinite(deadline)
                        and self.extra.get(place, 0) < RECOVERY_EXTRA_TICKS):
                    self.due[place] = max(deadline, time.monotonic() + RECOVERY_MIN_INTERVAL)
            except (OSError, sqlite3.Error, ValueError, RuntimeError, ImportError, OverflowError, RecursionError):
                pass

    def timeout(self, scan):
        return max(0, min(scan, min(self.due.values(), default=math.inf)) - time.monotonic())


def serve(workspace: Workspace):
    from .bridge_recovery import Recovery
    recovery = _RecoverySchedule(workspace, Recovery(workspace))
    wake = workspace.maintenance_wake
    server = make_server(workspace, wake)
    workspace.pool_connections()
    watch = FolderWatch([workspace.root / "studio" / place / "Files" for place in workspace.config["places"]], wake)
    if watch.start():
        workspace.local_files.watch = watch

    def maintenance():
        fingerprints = {}
        try:
            fingerprints = workspace.known_fingerprints()
        except (OSError, sqlite3.Error) as error:
            report_failure("maintenance", error)
        saves = SaveClock(workspace)
        checkpoints = _Checkpoints(workspace)
        next_scan = earliest_scan = 0
        last_checkpoint = 0
        scope = _ScanScope()
        last_report = 0
        live = False
        while True:
            if wake.is_set():
                wake.clear()
                next_scan = earliest_scan
            recovery.tick()
            if time.monotonic() < next_scan:
                wake.wait(recovery.timeout(next_scan))
                continue
            settling, started = None, time.monotonic()
            try:
                if saves.due() == math.inf:
                    workspace.verify_inherited(INHERITED_BATCH if live else 10 * INHERITED_BATCH)
                changed = workspace.archive_local_changes(fingerprints)
                saves.tick(changed, time.monotonic(), workspace.unread_files(changed, fingerprints))
                workspace.deliver_deferred()
                only = scope.next(workspace, changed, time.monotonic(), watch.active) if live else changed
                if only is None:
                    workspace.quiet_scan = None  # the next look goes over every file too
                settling = workspace.auto_sync(only=only)
                if report_due(time.monotonic(), last_report, changed, saves.due()):
                    workspace.write_sync_status()
                    last_report = time.monotonic()
                if time.monotonic() - last_checkpoint > 300:
                    last_checkpoint = time.monotonic()
                    workspace.compact_index(time.time())
                    checkpoints.start([place for place, status in workspace.status().items() if status["state"] == "ready"])
                # Nothing can be delivered without Studio, so tick slowly until the plugin calls in.
                with workspace.connect() as connection:
                    live = bool(connection.execute("SELECT 1 FROM sessions WHERE heartbeat > ?",
                                                   (time.time() - workspace.config["heartbeat_timeout_seconds"],)).fetchone())
                workspace.scans_live = live
            except Exception as error:
                report_failure("maintenance", error)
            if not live:
                scope.forget()  # full scan as soon as Studio reconnects
            now = time.monotonic()
            earliest_scan = now + scan_pause(now - started)
            tick = 1 if watch.active else UNWATCHED_TICK_SECONDS
            next_scan = next_scan_at(now, maintenance_timeout(live, settling, time.time(), tick), saves.due())
            wake.wait(recovery.timeout(next_scan))
    threading.Thread(target=maintenance, daemon=True).start()
    print(json.dumps({"listening": server.server_address, "pid": os.getpid()}), flush=True)
    try:
        server.serve_forever()
    finally:
        watch.stopped.set()
        server.server_close()
        workspace.close()
