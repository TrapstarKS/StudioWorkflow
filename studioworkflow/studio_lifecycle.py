"""The OS lock owns each Studio transition. Its record preserves uncertain saves across calls."""

from contextlib import contextmanager
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid

from . import mcp_jobs
from .bridge import atomic_write, is_link


_local = threading.local()
_memory_lock = threading.RLock()
_LABEL = re.compile(r"[a-zA-Z][a-zA-Z0-9_.:-]{0,63}")
_FIELDS = {"operation", "state", "phase", "code"}
_TIMES = {"started_at", "updated_at", "owner_started", "pending_until", "save_requested_at", "save_requested_before",
          "save_clock"}
_FLAGS = {"active", "unconfirmed_receipt", "needs_newer"}
# What a save without a receipt leaves for the one that settles it.
_REQUEST = ("receipt_via", "save_requested_at", "save_requested_before", "save_clock", "save_scripts", "needs_newer")
_RECEIPT_ROUTES = ("studio-mcp", "team-create")
_REQUIRED = {"operation", "state", "phase", "active", "op_id", "owner_pid", "started_at", "updated_at"}
_MAX_BYTES = 2048
_MISSING_RECEIPT = ("A previous save has no verified receipt, so nothing was sent. Do not resend, close or reconnect. "
                    "studio action=resolve_save reads the saved versions and settles it.")
# resolve_save found that only a newer version can settle the save, and none comes while edits wait.
NEEDS_NEWER = ("request_time_unknown", "version_time_uncertain", "saved_scripts_differ")


def uptime():
    """Seconds since this computer started, also those that it slept. time.monotonic() leaves them out off Windows."""
    if os.name == "nt":
        return time.monotonic()
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def clock():
    """When this computer started, on its own clock. It moves only when the clock is set or the computer restarts."""
    return time.time() - uptime()


def blocks_studio_save(record):
    # An absent window can settle a save of Studio, never an observer dispatch of unknown outcome.
    return bool(record.get("unconfirmed_receipt") and record.get("receipt_via") != "studio-mcp")


class Busy(BlockingIOError):
    def __init__(self, details):
        self.status = details
        phase = details.get("phase", "busy")
        super().__init__(_MISSING_RECEIPT if details.get("unconfirmed_receipt") else
                         f"Studio operation in progress ({phase}). Check status mode=health before retrying.")


class InvalidState(ValueError):
    def __init__(self):
        action = "Preserve the record and verify Studio and the saved version before recovery. Do not retry."
        self.details = {"state": "invalid", "code": "lifecycle_invalid", "action": action,
                        "pending": True, "unconfirmed_receipt": True, "retryable": False}
        super().__init__(f"Invalid Studio lifecycle record. {action}")


@lru_cache(maxsize=4)
def _owner_started(pid):
    if sys.platform == "darwin":
        from .mac_process import process_identity
        return (process_identity(pid) or (None, None))[1]
    if os.name == "nt":
        from .studio import _win32
        api = _win32()
        handle = api.kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            try:
                times = [api.wintypes.FILETIME() for _ in range(4)]
                if api.kernel32.GetProcessTimes(handle, *map(api.ctypes.byref, times)):
                    return ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 1e7 - 11644473600
            finally:
                api.kernel32.CloseHandle(handle)
    return None


def _paths(workspace, place):
    if not isinstance(place, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", place):
        raise ValueError("Invalid Studio place alias.")
    state = getattr(workspace, "state", None)
    if state is None:  # In-memory adapters have no shared workspace directory.
        return (id(workspace), place), None
    root = Path(state)
    if is_link(root):
        raise OSError("Cannot trust the Studio state directory.")
    root = root.resolve()
    # Share the lock with older CLI openers during an upgrade.
    return root / f"studio-open-{place}.lock", root / f"studio-{place}.state.json"


def _private(path):
    if is_link(path) or path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise OSError("Unsafe Studio state file.")


def _record(pairs):
    data = dict(pairs)
    if len(data) != len(pairs) or not _REQUIRED <= data.keys():
        raise InvalidState()
    for key, value in pairs:
        if not ((key in _FIELDS and isinstance(value, str) and _LABEL.fullmatch(value))
                or (key in _TIMES and type(value) in (float, int) and 0 < value < 1e11 and math.isfinite(value))
                or (key in _FLAGS and type(value) is bool)
                or (key == "receipt_via" and value in _RECEIPT_ROUTES and data.get("unconfirmed_receipt", True) is True)
                or (key == "op_id" and isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value))
                or (key == "save_scripts" and isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))
                or (key == "owner_pid" and type(value) is int and 0 < value < 2 ** 32)):
            raise InvalidState()
    return data


def _read(path):
    if path is None:
        return {}
    try:
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            return {}
        with stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) <= _MAX_BYTES:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_record)
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, RecursionError, OverflowError):
        pass
    # Neither decoder errors nor partial fields belong in diagnostics.
    raise InvalidState()


def _view(record, held):
    data = dict(record)
    now = time.time()
    # Older records can show an interrupted dispatch without an explicit receipt flag.
    if ("receipt_via" in data or data.get("state") == "unconfirmed"
            or data.get("code") in ("save_unconfirmed", "invalid_save_receipt")
            or data.get("phase") == "confirming_saved_version"
            or data.get("phase") == "saving" and (data.get("active") or data.get("state") in ("saving", "error"))):
        data["unconfirmed_receipt"] = True
    if data.get("active") and not held:
        data.update(state="interrupted", code="operation_interrupted")
        if data.get("phase") in ("saving", "requesting_close", "waiting_for_exit", "confirming_saved_version"):
            data["pending_until"] = data.get("updated_at", 0) + 45
    elif held and not data.get("active"):
        data = {"state": "busy", "unconfirmed_receipt": True} if data.get("unconfirmed_receipt") else {"state": "busy"}
    data.setdefault("state", "idle")
    data["active"] = held
    data["since_s"] = round(max(0, now - data.get("started_at", now)), 1)
    data["pending"] = 0 < data.get("pending_until", 0) - now <= 180
    return data


def _current(key):
    return getattr(_local, "owned", {}).get((os.getpid(), key))


def status(workspace, place):
    """Last operation snapshot, never proof of presence, absence, Edit mode or a save."""
    from .studio import lock_file
    held = True
    try:
        key, path = _paths(workspace, place)
        active = _current(key)
        if active:
            active.verify_record()
            return _view(active.data, True)
        if path is None:
            return _view({}, False)
        _private(key)
        _private(path)
        try:
            stream = key.open("r+b")
        except FileNotFoundError:
            held = False
            return _view(_read(path), held)
        with stream:
            try:
                lock_file(stream, blocking=False)
            except BlockingIOError:
                pass
            else:
                held = False
            return _view(_read(path), held)
    except InvalidState as error:
        return {**error.details, "active": held}
    except OSError:
        return {"state": "unknown", "active": True, "code": "lifecycle_unavailable", "unconfirmed_receipt": True}


class _Operation:
    def __init__(self, path, action, previous, record):
        self.path = path
        self.previous = previous
        self._persisted = record
        self._observer_dispatch = False
        self.data = dict(operation=action, state="starting", phase="starting", active=True,
                         owner_pid=os.getpid(), op_id=mcp_jobs.op_id() or uuid.uuid4().hex, started_at=time.time())
        if previous.get("unconfirmed_receipt"):
            self.data["unconfirmed_receipt"] = True
            for key in _REQUEST:
                if key in previous:
                    self.data[key] = previous[key]
            if not previous.keys() & {"save_requested_at", "save_requested_before"}:
                # Written by a version without these fields. The operation that asked is still in the record while its
                # phase is saving. A later one only proves that the request came before it.
                if previous.get("phase") == "saving":
                    self.data["save_requested_at"] = previous["started_at"]
                    self.data["save_requested_before"] = previous["updated_at"]
                else:
                    self.data["save_requested_before"] = previous["started_at"]
        started = _owner_started(os.getpid())
        if started is not None:
            self.data["owner_started"] = started

    def verify_record(self):
        if self.path is not None:
            _private(self.path)
            if _read(self.path) != self._persisted:
                raise InvalidState()

    def _write(self, *, durable=False):
        self.data["updated_at"] = time.time()
        if self.path is not None:
            raw = json.dumps(self.data, allow_nan=False)
            for attempt in range(3):
                try:
                    self.verify_record()
                    atomic_write(self.path, raw, durable=durable)
                    self._persisted = self.data.copy()
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.01)

    def update(self, phase, *, via="studio-mcp", scripts=None, **fields):
        if not isinstance(phase, str) or not _LABEL.fullmatch(phase):
            raise ValueError("Expected a Studio phase name.")
        if phase == "saving":
            if via not in _RECEIPT_ROUTES:
                raise ValueError("Invalid save route.")
            if self.data.get("unconfirmed_receipt"):
                raise ValueError(_MISSING_RECEIPT)
        if phase == self.data["phase"] and "updated_at" in self.data:
            return
        self.data.update(phase=phase, state=phase)
        if phase == "launching":
            self.data["pending_until"] = time.time() + 180
        elif phase == "saving":
            # A crash after dispatch must not turn a subsequent close into a second save.
            self._observer_dispatch = via == "team-create"
            self.data.pop("needs_newer", None)
            self.data["receipt_via"] = via
            self.data["unconfirmed_receipt"] = True
            self.data["save_requested_at"] = time.time()
            self.data["save_clock"] = clock()
            if scripts:
                self.data["save_scripts"] = scripts
        elif phase in ("plugin_ready", "ready", "closed"):
            self.data.pop("pending_until", None)
        self._write(durable=phase in ("launching", "saving", "requesting_close"))

    def settle(self):
        """Only for a caller that read the saved versions and has the proof."""
        self.data.pop("unconfirmed_receipt", None)

    def finish(self, result):
        state = result.get("state", "done")
        if result.get("via") == "team-create" and result.get("code") != "previous_save_unconfirmed":
            if state == "unconfirmed":
                self.data["unconfirmed_receipt"] = True
                self.data["receipt_via"] = "team-create"
            elif self._observer_dispatch and (
                    state in ("blocked", "failed") or state == "saved" and result.get("receipt_confirmed") is True):
                self.data.pop("unconfirmed_receipt", None)
            self._observer_dispatch = False
        if (via := result.get("via")) in ("studio-mcp", "file_menu") and not blocks_studio_save(self.data):
            # The File menu gives no receipt. The newer version that ended its wait is all it can have.
            if state == "unconfirmed" or result.get("receipt_confirmed") is False and via != "file_menu":
                self.data["unconfirmed_receipt"] = True
                self.data["receipt_via"] = "studio-mcp"
            elif state in ("saved", "nothing_new") or (
                    state in ("failed", "busy", "needs_user_action") and not self.previous.get("unconfirmed_receipt")):
                self.data.pop("unconfirmed_receipt", None)
        if state in ("closed", "not_open") and self.data["operation"] == "close" and not blocks_studio_save(self.data):
            self.data.pop("unconfirmed_receipt", None)
        if not self.data.get("unconfirmed_receipt"):
            for key in _REQUEST:
                self.data.pop(key, None)
        elif result.get("code") in NEEDS_NEWER:
            self.data["needs_newer"] = True  # the code goes with the next operation
        if isinstance(state, str) and _LABEL.fullmatch(state):
            self.data["state"] = state
        code = result.get("code")
        if isinstance(code, str) and _LABEL.fullmatch(code):
            self.data["code"] = code
        if state in ("ready", "closed", "plugin_ready", "already_open", "not_open"):
            self.data.pop("pending_until", None)
        elif "pending_until" in self.data:
            self.data["pending_until"] = min(self.data["pending_until"], time.time() + 30)


def phase(workspace, place, name, **fields):
    active = _current(_paths(workspace, place)[0])
    if active:
        active.update(name, **fields)


def owned(workspace, place):
    """Whether this thread already runs an operation of this place, which no other thread can enter."""
    return _current(_paths(workspace, place)[0]) is not None


def holds_edits(workspace, place, *, going=False):
    """Whether edits wait for a save without a receipt. `going` counts one that a call still waits for too."""
    from . import edit_owner
    try:
        found = _read(_paths(workspace, place)[1])
    except (OSError, ValueError):  # Every save and close refuses a damaged record. resolve_save could not settle it.
        return False
    record = _view(found, False)
    if not record.get("unconfirmed_receipt") or record.get("needs_newer"):
        return False
    if going or not found.get("active"):
        return True
    with edit_owner.PROBE:
        return not status(workspace, place)["active"]


def existing_proxy(workspace, place):
    active = _current(_paths(workspace, place)[0])
    if active and getattr(active.owner, "_studio", None) is not None:
        return active.owner.studio()


@contextmanager
def _acquire(key, path):
    if path is None:
        if not _memory_lock.acquire(blocking=False):
            raise Busy(_view({}, True))
        try:
            yield
        finally:
            _memory_lock.release()
        return
    from .studio import lock_file
    key.parent.mkdir(parents=True, exist_ok=True)
    _private(key)
    _private(path)
    if not key.exists():
        _read(path)  # Leave a damaged record alone even when the lock file is missing.
    with key.open("a+b") as stream:
        try:
            lock_file(stream, blocking=False)
        except BlockingIOError:
            raise Busy(_view(_read(path), True)) from None
        yield


def _guard_native(action, state):
    if action == "save_place" and state.get("unconfirmed_receipt"):
        raise ValueError(_MISSING_RECEIPT)
    if action == "close_place" and state.get("unconfirmed_receipt"):
        raise ValueError("Previous save unconfirmed. Do not close or resend. studio action=resolve_save settles it.")


@contextmanager
def operation(workspace, place, action):
    """Reentrant in one thread, including separate Game and Workspace objects for the same directory."""
    if not isinstance(action, str) or not _LABEL.fullmatch(action):
        raise ValueError("Invalid Studio action.")
    key, path = _paths(workspace, place)
    if current := _current(key):
        current.verify_record()
        _guard_native(action, current.data)
        yield current
        return
    with _acquire(key, path):
        record = _read(path)
        previous = _view(record, False)
        if previous["pending"]:
            from . import edit_owner
            # The launch lock has already been released. Only its new Edit inventory ends the grace period.
            if previous.get("operation") != "open" or previous.get("unconfirmed_receipt"):
                raise Busy(previous)
            view = edit_owner.read(workspace, place)
            if (not view.ready or view.source != edit_owner.PLUGIN
                    or view.identity[3] <= previous.get("started_at", float("inf"))):
                raise Busy(previous)
        _guard_native(action, previous)
        current = _Operation(path, action, previous, record)
        current.owner = workspace
        current.update("starting")
        if not hasattr(_local, "owned"):
            _local.owned = {}
        owner = os.getpid(), key
        _local.owned[owner] = current
        try:
            yield current
            if current.data["state"] == "starting":
                current.finish({"state": "done"})
        except BaseException:
            current.finish({"state": "error", "code": "operation_failed"})
            raise
        finally:
            del _local.owned[owner]
            current.data["active"] = False
            try:
                current._write(durable=True)
            except OSError:
                # A progress failure after a send must never invite a second mutation.
                pass
