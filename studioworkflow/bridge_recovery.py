"""Restore an observed Team Create handoff after a verified Studio exit."""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from .bridge import _observer_record, closed_after, is_link, lock_file
from .config import read_config


def windows_pids(*names):
    """Complete process snapshot by image name. Never collect command lines."""
    from .studio import _win32
    api = _win32()
    snapshot = api.kernel32.CreateToolhelp32Snapshot(2, 0)
    if not snapshot or snapshot == api.invalid_handle:
        raise OSError("Cannot inspect running processes")
    try:
        wanted = {name.casefold() for name in names}
        found = set()
        entry = api.ProcessEntry(dwSize=api.ctypes.sizeof(api.ProcessEntry))
        if not api.kernel32.Process32FirstW(snapshot, api.ctypes.byref(entry)):
            raise OSError("Empty process snapshot")
        while True:
            if entry.szExeFile.casefold() in wanted:
                found.add(entry.th32ProcessID)
            if not api.kernel32.Process32NextW(snapshot, api.ctypes.byref(entry)):
                if api.ctypes.get_last_error() != 18:
                    raise OSError("Incomplete process snapshot")
                return found
    finally:
        api.kernel32.CloseHandle(snapshot)


def _supported():
    return os.name == "nt" or sys.platform == "darwin"


def _studios():
    if sys.platform == "darwin":
        # ucomm is the kernel process name, without arguments or environment.
        listing = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ucomm="], capture_output=True,
                                 timeout=1, check=True)
        if not listing.stdout.strip() or listing.stderr:
            raise OSError("Cannot verify Studio process list")
        found = set()
        for line in listing.stdout.splitlines():
            fields = line.split(None, 1)
            if len(fields) != 2 or not fields[0].isdigit():
                raise OSError("Incomplete process list")
            if fields[1].lower().startswith(b"robloxstudio"):
                found.add(int(fields[0]))
        return found
    return windows_pids("RobloxStudioBeta.exe", "RobloxStudio.exe", "RobloxStudioLauncherBeta.exe",
                        "RobloxStudioLauncher.exe")


def _identity(pid):
    from .mcp import process_identity
    identity = process_identity(pid)
    if identity is None and os.name == "nt":
        from .studio import windows_alive, _StudioUnsafe
        try:
            if windows_alive(pid, strict=True):
                raise OSError("Inconsistent process identity")
        except _StudioUnsafe as error:
            raise OSError("Cannot verify process exit") from error
    return identity


def _record(ws, place):
    from .mcp import valid_process_record
    item = _observer_record(ws.state, place, ws.config["places"][place]["place_id"])
    if not item or not valid_process_record(item[2]):
        raise ValueError("Cannot verify observer")
    record = item[2]
    if record.get("mode") not in ("edit", "read-only") or record["session"].endswith("-s0"):
        raise ValueError("No previous Team Create session")
    return record


def _owner(record):
    return tuple(record.get(key) for key in ("session", "epoch", "pid", "started", "mode", "exe", "place_id"))


def _terminal(record):
    outcome = record.get("state"), record.get("exit_reason"), record.get("exit_code")
    if (outcome not in (("studio-open", "studio_open", 4), ("handed-over-to-studio", "duplicate_login", 3))
            or type(record.get("exit_code")) is not int
            or type(record.get("ended")) not in (int, float)
            or not record["started"] <= record["ended"] <= time.time()):
        raise ValueError("Unverified handoff")
    return outcome, record["ended"]


def _session(ws, place, connection=None):
    if connection is None:
        with ws.connect() as db:
            return _session(ws, place, db)
    return connection.execute("""SELECT session,epoch,mode,heartbeat,complete,last_snapshot,unloaded,
        expected,snapshot_id,inventory_id FROM sessions WHERE place=? AND protocol_version=3""", (place,)).fetchone()


def _verified_observer():
    from . import binaries, prebuilt
    if os.environ.get("STUDIOWORKFLOW_TC"):
        raise RuntimeError("Automatic reconnect cannot verify a custom observer")
    path = prebuilt.installed(binaries.file_name("studioworkflow-tc"), fresh=True)
    if not path or not Path(path).is_absolute():
        raise RuntimeError("A verified observer package is required")
    return str(path)


def _leases(ws, place):
    from . import mcp
    # live_leases also prunes records. Recovery never owns an MCP lease.
    try:
        files = mcp.lease_files(ws, place)
    except mcp.ToolError as error:
        raise ValueError("Unverified observer leases") from error
    stamps = []
    for path in files:
        info = path.lstat()
        if is_link(path) or not path.is_file() or info.st_nlink != 1 or info.st_size > 4096:
            raise ValueError("Unsafe observer lease")
        record = mcp.read_observer_record(path)
        if not mcp.valid_process_record(record) or path.name != f"{record['pid']}.json":
            raise ValueError("Invalid observer lease")
        stamps.append((path, info.st_ino, info.st_mtime_ns, record))
    return stamps


def _blocked(ws, db, place):
    if ws.outbound_pause(db, place)["paused"]:
        return "paused"
    if db.execute("""SELECT 1 FROM operations WHERE place=? AND
            (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0)) LIMIT 1""",
            (place,)).fetchone() or db.execute("""SELECT 1 FROM package_exports WHERE place=?
            AND state IN ('requested','delivered') LIMIT 1""", (place,)).fetchone():
        return "operation_pending"
    if ws._sync_issues(db, place, limit=1):
        return "conflict"


@dataclass
class _Joining:
    child: subprocess.Popen
    started: float
    mode: str


@dataclass
class _Watch:
    owner: tuple
    previous_at: float
    leases: list
    session: str
    epoch: int
    pid: int
    identity: tuple
    first_contact: float
    snapshot: float
    heartbeat: float
    inventory_id: str
    terminal: tuple | None = None
    unloaded_at: float | None = None
    absent: float | None = None
    absent_at: float | None = None


def _timely(watch, terminal):
    ended = terminal[1]
    return ended >= max(watch.identity[1], watch.previous_at) and abs(watch.first_contact - ended) <= 120


class Recovery:
    def __init__(self, workspace):
        self.workspace = workspace
        self.watches = {}
        self.suspended = {}
        self.joining = {}
        self.previous = {}
        self.consumed = set()
        self.started_at = time.time()

    def _report(self, place, state, **details):
        self.workspace.reconnect_status[place] = dict(state=state, at=time.time(), **details)

    def _cancel(self, place, reason):
        self.watches.pop(place, None)
        self.suspended.pop(place, None)
        self.previous.pop(place, None)
        self.consumed.add(place)
        self._report(place, "unverified", reason=reason, action="Check Studio and observer status.")

    def tick(self, place):
        ws = self.workspace
        if ws.read_only or ws.config.get("auto_reconnect", True) is not True:
            self.watches.pop(place, None)
            self.suspended.pop(place, None)
            self.previous.pop(place, None)
            self.consumed.add(place)
            ws.reconnect_status.pop(place, None)
            return
        if not _supported():
            if place not in ws.reconnect_status:
                self._report(place, "unverified", reason="unsupported_platform")
            return
        try:
            self._tick(place)
        except (OSError, sqlite3.Error, TypeError, ValueError, RuntimeError, RecursionError,
                OverflowError, ImportError, subprocess.SubprocessError):
            self._cancel(place, "verification_failed")

    def _observe_tc(self, place, row, now):
        ws = self.workspace
        if self.watches.pop(place, None) or self.suspended.pop(place, None):
            ws.reconnect_status.pop(place, None)
        key = row["session"], row["epoch"]
        previous = self.previous.get(place)
        if previous and previous[0][:2] == key:
            return
        self.previous.pop(place, None)
        if (not row["complete"] or row["mode"] != "Edit" or row["heartbeat"] < self.started_at
                or not 0 <= now - row["heartbeat"] < ws.config["heartbeat_timeout_seconds"]):
            return
        record = _record(ws, place)
        owner = _owner(record)
        if (owner[:2] != key or record.get("state") != "live"
                or not record["started"] <= row["last_snapshot"] <= row["heartbeat"]):
            return
        identity = _identity(record["pid"])
        if (not identity or not identity[0] or not identity[1] or not 0 < identity[1] <= record["started"] + 1
                or identity[0].casefold() not in ("studioworkflow-tc.exe", "studioworkflow-tc")
                or record.get("exe") and record["exe"].casefold() != identity[0].casefold()):
            return
        joining = self.joining.get(place)
        if joining:
            if (joining.child.pid != record["pid"] or record["mode"] != joining.mode
                    or not joining.started <= record["started"] <= row["last_snapshot"]):
                return self._cancel(place, "observer_changed")
            self.joining.pop(place)
            self._report(place, "connected")
        else:
            ws.reconnect_status.pop(place, None)
        self.previous[place] = owner, row["heartbeat"]
        self.consumed.discard(place)

    def _arm(self, place, row, now):
        ws = self.workspace
        snapshot = row["last_snapshot"]
        contact = snapshot or row["heartbeat"]
        if place in self.consumed or row["mode"] != "Edit":
            return
        if row["unloaded"]:
            if place in self.previous:
                self._cancel(place, "studio_not_observed")
            return
        if not row["inventory_id"]:
            return self._cancel(place, "unverified_refresh")
        if not self.started_at <= contact <= now or not snapshot and row["expected"] < 0:
            return
        self.consumed.add(place)
        previous = self.previous.pop(place, None)
        if not previous and not (ws.state / f"tc-{place}.json").is_file():
            return
        record = _record(ws, place)
        owner = _owner(record)
        if previous is None:
            # Both snapshots can arrive between ticks. Only trust a receipt from this bridge run.
            with ws.connect() as db:
                previous_at = db.execute("""SELECT MAX(created) FROM request_results
                    WHERE place=? AND session=? AND epoch=? AND endpoint='/snapshot/finish'
                    AND json_type(response,'$.ok')='true' AND json_type(response,'$.complete') IS NULL
                    AND created BETWEEN ? AND ?""",
                    (place, *owner[:2], max(record["started"], self.started_at), contact)).fetchone()[0]
            if not previous_at:
                return self._cancel(place, "no_previous_observer")
        elif previous[0] != owner:
            return self._cancel(place, "observer_changed")
        else:
            previous_at = previous[1]
        heartbeat = row["heartbeat"]
        if not contact <= heartbeat <= now or now - heartbeat >= 5:
            return self._cancel(place, "stale_plugin")
        pids = _studios()
        if len(pids) != 1:
            return self._cancel(place, "ambiguous_studio")
        pid, = pids
        identity = _identity(pid)
        name = "robloxstudio" if sys.platform == "darwin" else "robloxstudiobeta.exe"
        if (not identity or not identity[0] or identity[0].casefold() != name
                or not identity[1] or not 0 < identity[1] <= contact):
            return self._cancel(place, "unknown_studio")
        watch = _Watch(owner, previous_at, _leases(ws, place), row["session"], row["epoch"],
                       pid, identity, contact, snapshot, heartbeat, row["inventory_id"])
        if record.get("state") not in ("live", "reconnecting"):
            watch.terminal = _terminal(record)
            if not _timely(watch, watch.terminal):
                return self._cancel(place, "stale_handoff")
        self.watches[place] = watch
        self._report(place, "monitoring")
        return watch

    def _refresh(self, place, watch, row, now):
        ws = self.workspace
        heartbeat = row["heartbeat"]
        # Returning from Play requires a later epoch. Keep only the binding and proof thresholds.
        epoch = row["epoch"] + int(row["mode"] == "Play")
        if (not watch.snapshot or watch.unloaded_at is not None or watch.absent is not None
                or row["unloaded"] or row["mode"] not in ("Play", "Edit") or epoch < watch.epoch
                or not watch.heartbeat <= heartbeat <= now or now - heartbeat >= ws.config["heartbeat_timeout_seconds"]):
            return self._cancel(place, "unverified_refresh")
        if row["mode"] == "Play" or not row["complete"]:
            self.watches.pop(place, None)
            self.suspended[place] = replace(watch, epoch=epoch, heartbeat=heartbeat)
            self._report(place, "monitoring", reason="waiting_for_edit")
            return
        snapshot = row["last_snapshot"]
        inventory_id = row["inventory_id"]
        if (not inventory_id or inventory_id == watch.inventory_id
                or not row["snapshot_id"] or row["expected"] < 0 or snapshot <= watch.snapshot
                or not watch.heartbeat <= snapshot <= heartbeat or now - heartbeat >= 5):
            return self._cancel(place, "unverified_refresh")
        if _studios() != {watch.pid} or _identity(watch.pid) != watch.identity:
            return self._cancel(place, "studio_identity_changed")
        record = _record(ws, place)
        if _owner(record) != watch.owner or _leases(ws, place) != watch.leases:
            return self._cancel(place, "handoff_changed")
        terminal = _terminal(record)
        if not _timely(watch, terminal) or watch.terminal is not None and watch.terminal != terminal:
            return self._cancel(place, "stale_handoff")
        # The client can reuse a snapshot ID even within the same clock tick and epoch.
        with ws.connect() as db:
            proof = db.execute("""SELECT s.heartbeat FROM sessions s JOIN request_results r USING(place,session,epoch)
                WHERE s.place=? AND s.session=? AND s.epoch=? AND s.protocol_version=3 AND s.mode='Edit'
                AND s.complete=1 AND s.unloaded=0 AND s.expected>=0 AND s.inventory_id=?
                AND s.snapshot_id=? AND s.last_snapshot=?
                AND s.heartbeat>=? AND r.endpoint='/snapshot/finish' AND r.created BETWEEN s.last_snapshot AND ?
                AND json_type(r.response,'$.ok')='true' AND json_type(r.response,'$.complete') IS NULL
                AND json_type(r.response,'$.epoch')='integer' AND json_extract(r.response,'$.epoch')=s.epoch
                AND json_type(r.response,'$.scripts')='integer' AND json_extract(r.response,'$.scripts')=s.expected
                AND json_type(r.response,'$.snapshot_id')='text' AND json_extract(r.response,'$.snapshot_id')=s.snapshot_id
                AND json_type(r.response,'$._inventory_id')='text'
                AND json_extract(r.response,'$._inventory_id')=s.inventory_id LIMIT 1""",
                (place, watch.session, epoch, inventory_id, row["snapshot_id"], snapshot, heartbeat, heartbeat)).fetchone()
        if not proof or not 0 <= time.time() - proof["heartbeat"] < 5:
            return self._cancel(place, "unverified_refresh")
        self.suspended.pop(place, None)
        self.watches[place] = replace(watch, epoch=epoch, snapshot=snapshot, inventory_id=inventory_id,
                                      heartbeat=proof["heartbeat"], terminal=terminal)
        self._report(place, "monitoring")

    def _tick(self, place):
        ws = self.workspace
        reported = ws.reconnect_status.get(place, {})
        if reported.get("state") in ("connected", "exited", "managed_close", "unverified"):
            now = time.time()
            if now - reported.get("at", now) > 300:
                ws.reconnect_status.pop(place, None)
        joining = self.joining.get(place)
        if joining and joining.child.poll() is not None:
            self.joining.pop(place)
            self._report(place, "exited", exit_code=joining.child.returncode)
        row = _session(ws, place)
        # A request can commit while opening the read connection.
        now = time.time()
        if not row:
            if place in self.watches or place in self.suspended or place in self.previous:
                self._cancel(place, "session_missing")
            return
        if row["session"].startswith("tc"):
            return self._observe_tc(place, row, now)
        if place in self.joining:
            return
        watch = self.watches.get(place) or self.suspended.get(place) or self._arm(place, row, now)
        if not watch:
            return
        if row["session"] != watch.session:
            return self._cancel(place, "session_changed")
        if (place in self.suspended or row["epoch"] != watch.epoch or row["mode"] != "Edit"
                or row["inventory_id"] != watch.inventory_id
                or watch.snapshot and not row["unloaded"] and (not row["complete"] or row["last_snapshot"] != watch.snapshot)):
            return self._refresh(place, watch, row, now)
        heartbeat = row["heartbeat"]
        if not watch.snapshot:
            if not row["last_snapshot"]:
                if row["expected"] < 0 or not heartbeat or not 0 <= now - heartbeat <= 600:
                    return self._cancel(place, "snapshot_incomplete")
                return
            if row["last_snapshot"] < watch.first_contact:
                return self._cancel(place, "snapshot_changed")
            watch.snapshot = watch.heartbeat = row["last_snapshot"]
        if row["last_snapshot"] != watch.snapshot:
            return self._cancel(place, "snapshot_changed")
        if row["unloaded"]:
            if heartbeat or row["complete"]:
                return self._cancel(place, "invalid_unload")
            if watch.unloaded_at is None:
                with ws.connect() as db:
                    receipt = db.execute("""SELECT MAX(created) FROM request_results WHERE place=?
                        AND session=? AND epoch=? AND endpoint='/disconnect'
                        AND json_type(response,'$.ok')='true' AND json_type(response,'$.ignored') IS NULL""",
                        (place, watch.session, watch.epoch)).fetchone()[0]
                sampled = time.monotonic()
                now = time.time()
                if not receipt or not watch.heartbeat <= receipt <= now:
                    return self._cancel(place, "unverified_unload")
                watch.unloaded_at = sampled - (now - receipt)
            if time.monotonic() - watch.unloaded_at >= 10:
                return self._cancel(place, "stale_unload")
        else:
            if (not row["complete"] or not heartbeat or heartbeat < watch.heartbeat
                    or watch.unloaded_at is not None or watch.absent is not None and heartbeat != watch.heartbeat):
                return self._cancel(place, "session_changed")
            watch.heartbeat = heartbeat
        if not 0 <= now - watch.heartbeat <= 600:
            return self._cancel(place, "stale_plugin")
        if heartbeat and now - heartbeat < 3:
            return

        current = _identity(watch.pid)
        if current is not None:
            if current != watch.identity or watch.absent is not None:
                return self._cancel(place, "studio_identity_changed")
            if watch.unloaded_at is not None:
                elapsed = time.monotonic() - watch.unloaded_at
                delay = min(3, 0.4 + elapsed)
                self._report(place, "verifying_exit", next_check_monotonic=time.monotonic() + delay)
            return
        if heartbeat and now - heartbeat < ws.config["heartbeat_timeout_seconds"] - 20:
            return
        if (watch.absent is None or heartbeat) and _studios():
            return self._cancel(place, "another_studio")
        if watch.absent is None:
            watch.absent = time.monotonic()
            watch.absent_at = now
            self._report(place, "verifying_exit")
        if not row["unloaded"] and (time.monotonic() - watch.absent < 20
                                    or now - watch.heartbeat < max(20, ws.config["heartbeat_timeout_seconds"])):
            return
        record = _record(ws, place)
        if _owner(record) != watch.owner:
            return self._cancel(place, "observer_changed")
        if record.get("state") in ("live", "reconnecting") or _identity(record["pid"]) is not None:
            elapsed = time.monotonic() - watch.absent
            if elapsed >= 5:
                return self._cancel(place, "observer_still_active")
            self._report(place, "verifying_exit", next_check_monotonic=time.monotonic() + 0.5 + elapsed)
            return
        terminal = _terminal(record)
        if watch.terminal is not None and watch.terminal != terminal or not _timely(watch, terminal):
            return self._cancel(place, "stale_handoff")
        watch.terminal = terminal
        self._resume(place, watch)

    def _resume(self, place, watch):
        from . import mcp, studio_lifecycle
        ws = self.workspace
        status = studio_lifecycle.status(ws, place)
        if (closed_after(ws.state, place, watch.first_contact)
                or status.get("operation") in ("close", "close_place", "disconnect")
                and (status.get("active") or status.get("updated_at", 0) >= watch.first_contact)):
            self.watches.pop(place)
            self._report(place, "managed_close")
            return
        if status.get("active") or status.get("pending") or status.get("unconfirmed_receipt"):
            return self._cancel(place, "lifecycle_busy")
        if (status.get("operation") in ("connect", "open", "open_place")
                and status.get("started_at", 0) >= watch.first_contact):
            return self._cancel(place, "lifecycle_changed")
        if _leases(ws, place) != watch.leases:
            return self._cancel(place, "leases_changed")
        executable = _verified_observer()
        with studio_lifecycle.operation(ws, place, "auto_reconnect") as operation:
            if operation.previous.get("unconfirmed_receipt") or operation.previous.get("op_id") != status.get("op_id"):
                raise ValueError("Studio lifecycle changed")
            guard = ws.state / f"tc-{place}.observer.lock"
            if is_link(guard) or not guard.is_file() or guard.stat().st_nlink != 1:
                raise ValueError("Missing observer lock")
            with guard.open("r+b") as stream, ws.lock, ws.connect() as db:
                lock_file(stream, blocking=False)
                db.execute("BEGIN IMMEDIATE")
                row = _session(ws, place, db)
                if (not row or row["session"] != watch.session or row["epoch"] != watch.epoch
                        or row["mode"] != "Edit" or row["last_snapshot"] != watch.snapshot
                        or row["inventory_id"] != watch.inventory_id
                        or bool(row["unloaded"]) != (watch.unloaded_at is not None)
                        or row["heartbeat"] != (0 if row["unloaded"] else watch.heartbeat)
                        or bool(row["complete"]) == bool(row["unloaded"])
                        or ws.busy_request_keeps_session_alive(place, row, {}, time.time())):
                    raise ValueError("Handoff no longer verified")
                blocked = _blocked(ws, db, place)
                if blocked:
                    return self._cancel(place, blocked)
                record = _record(ws, place)
                if (read_config(ws.root) != ws.config or ws.config.get("auto_reconnect", True) is not True
                        or closed_after(ws.state, place, watch.first_contact) or _leases(ws, place) != watch.leases
                        or _owner(record) != watch.owner or _terminal(record) != watch.terminal
                        or _identity(record["pid"]) is not None or _identity(watch.pid) is not None or _studios()):
                    raise ValueError("Handoff no longer verified")
                command = [executable, "--root", str(ws.root), "--place", place]
                if record["mode"] == "read-only":
                    command.append("--read-only")
                operation.verify_record()
                with ws.busy_activity_lock:
                    cutoff = time.time() - ws.config["heartbeat_timeout_seconds"]
                    if (any(key[0] == place for key in ws.active_requests)
                            or any(key[0] == place and entry["last"] >= cutoff
                                   for key, entry in ws.busy_activity.items())):
                        raise ValueError("Observer request pending")
                    for stop in (ws.state / f"tc-{place}.stop", ws.state / "supervisor.stop"):
                        if is_link(stop) or stop.exists():
                            raise ValueError("Stop requested")
                    if watch.unloaded_at is not None and time.monotonic() - watch.unloaded_at >= 10:
                        raise ValueError("Stale Studio unload")
                    if is_link(guard) or not os.path.samestat(guard.stat(), os.fstat(stream.fileno())):
                        raise ValueError("Observer lock changed")
                    # The observer acquires the same lock at startup. Keep the lifecycle lock.
                    stream.close()
                    self.watches.pop(place)
                    started = time.time()
                    child = mcp.spawn(command, subprocess.DEVNULL)
                    self.joining[place] = _Joining(child, started, record["mode"])
                    self._report(place, "joining", studio_absent_since=watch.absent_at, started_at=started)
            operation.finish({"state": "joining"})
