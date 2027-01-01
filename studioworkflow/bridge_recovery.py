"""Restore an observed Team Create handoff after a verified Studio exit.

A plugin session whose Studio process is known (sessions.client_pid) depends on that process alone, however
many Studios are open. Without that proof the older rule applies: one Studio on the machine, or refuse."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from . import detached
from . import bridge_instances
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


LOADED_TITLE = " - Roblox Studio"
IDENTIFY_SECONDS = 90
TITLE_SECONDS = 60


def _titles(pids):
    """Window titles by PID. "" stands for a window whose title cannot be read."""
    if sys.platform == "darwin":
        from . import mac_windows
        titles = {}
        for pid in pids:
            try:
                # A window on another Space is not listed, so an empty answer is not proof of no window.
                titles[pid] = [window.title for window in mac_windows.windows(pid)] or [""]
            except OSError:
                titles[pid] = [""]
        return titles
    from .studio import windows_window_titles
    return windows_window_titles(pids) if pids else {}


def _launch_places(pid):
    """Place IDs in the launch arguments, or None when they cannot be read. Never log the rest of the line."""
    from . import studio
    if sys.platform == "darwin":
        from . import mac_process
        command = mac_process.command_line(pid)
    else:
        command = studio.windows_command_line(studio._win32(), pid)
    return studio.launch_places(command) if command else None


def _elsewhere(titles, launched, place_id, own_title):
    """What windows and launch arguments suggest. True: another place. False: it may have this one. None: a
    start page, or still loading. None of it is proof, so the observer keeps its own Studio check."""
    if launched and place_id in launched:
        return False
    loaded = [title for title in titles if title.endswith(LOADED_TITLE)]
    if loaded:
        return bool(own_title) and own_title not in loaded
    if launched is None:
        return False
    # A start page may have closed the place it was launched with and be opening this one.
    return True if launched and not titles else None


def _all_elsewhere(place_id, own_title):
    """Whether every open Studio certainly has another place: its bridge heard from it in the last seconds and
    its window shows a loaded place that is not this one. No open Studio proves nothing: one may be opening."""
    from . import studio_registry
    pids = _studios()
    if not pids or not own_title:
        return False
    titles = _titles(pids)
    for pid in pids:
        identity = _identity(pid)
        if not identity or not identity[0] or not identity[1]:
            return False
        loaded = [title for title in titles.get(pid, []) if title.endswith(LOADED_TITLE)]
        if (studio_registry.place_of(pid, identity[1]) in (None, place_id)
                or not loaded or own_title in loaded):
            return False
    return _studios() == pids


def published(status):
    """What the bridge status shows of a reconnect. The observer reads it right before it joins, so the evidence
    about the other Studios is collected for that answer: a Studio may have opened since the observer started."""
    evidence = status.get("evidence")
    shown = {key: value for key, value in status.copy().items() if key not in ("next_check_monotonic", "evidence")}
    if evidence and shown.get("state") == "joining":
        try:
            shown["studio_elsewhere"] = _all_elsewhere(*evidence)
        except Exception:
            shown["studio_elsewhere"] = False
        shown["studios_checked_at"] = time.time()
    return shown


def _supported():
    return os.name == "nt" or sys.platform == "darwin"


def _studios():
    if sys.platform == "darwin":
        # ucomm is the kernel process name, without arguments or environment. Without -a: only this user's.
        listing = subprocess.run(["/bin/ps", "-xww", "-o", "pid=,ucomm="], stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=1, check=True)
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


HANDOFFS = (("studio-open", "studio_open", 4), ("handed-over-to-studio", "duplicate_login", 3))
UNIDENTIFIED = "exited", "studio_unidentified", 5


def _terminal(record, outcomes=HANDOFFS):
    outcome = record.get("state"), record.get("exit_reason"), record.get("exit_code")
    if (outcome not in outcomes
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
        expected,snapshot_id,inventory_id,client_pid,client_started,plugin_transport_error
        FROM sessions WHERE place=? AND protocol_version=3""", (place,)).fetchone()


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


def operation_pending(db, place):
    """Work an observer may have taken without its result being seen in the place."""
    return bool(db.execute("""SELECT 1 FROM operations WHERE place=? AND
            (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0)) LIMIT 1""",
            (place,)).fetchone() or db.execute("""SELECT 1 FROM package_exports WHERE place=?
            AND state IN ('requested','delivered') LIMIT 1""", (place,)).fetchone())


def _blocked(ws, db, place):
    if ws.outbound_pause(db, place)["paused"]:
        return "paused"
    if bridge_instances.pending_write(db, place):
        return "instance_delivery_unknown"
    if operation_pending(db, place):
        return "operation_pending"
    if ws._sync_issues(db, place, limit=1):
        return "conflict"


@dataclass
class _Joining:
    child: subprocess.Popen
    started: float
    mode: str
    plugin: str | None = None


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


@dataclass
class _Bound:
    """A plugin session tied to one Studio process by the loopback connection it called from."""
    session: str
    pid: int
    started: float
    contact: float
    title: str | None = None
    title_at: float = 0
    silent: float | None = None
    gone: float | None = None
    gone_at: float | None = None
    next_check: float = 0
    identify_by: float | None = None
    edit_generation: tuple | None = None

    def save(self, db, place, *, decision=None, deadline=None):
        """Only the current plugin can consume its attempt. A fresh snapshot can replace the sessions row."""
        expires = time.time() + (deadline - time.monotonic()) if deadline is not None else None
        changed = db.execute("""
            INSERT INTO studio_recovery(place,session,client_pid,client_started,identify_by,expires,decision)
            SELECT place,session,client_pid,client_started,?,?,? FROM sessions
            WHERE place=? AND session=? AND client_pid=? AND client_started=?
            ON CONFLICT(place) DO UPDATE SET
                session=excluded.session, client_pid=excluded.client_pid, client_started=excluded.client_started,
                identify_by=excluded.identify_by, expires=excluded.expires, decision=excluded.decision,
                child=CASE WHEN excluded.decision='launched' THEN NULL ELSE studio_recovery.child END
            WHERE studio_recovery.session<>excluded.session OR studio_recovery.decision IS NULL
        """, (deadline, expires, decision, place, self.session, self.pid, self.started))
        if changed.rowcount != 1:
            raise ValueError("Recovery generation changed")

    def deadline(self, ws, place, until):
        if self.identify_by != until:
            with ws.connect() as db:
                self.save(db, place, deadline=until)
            self.identify_by = until

    def restore(self, ws, place):
        with ws.connect() as db:
            saved = db.execute("SELECT * FROM studio_recovery WHERE place=? AND session=?",
                               (place, self.session)).fetchone()
        if not saved:
            return None
        if (saved["client_pid"], saved["client_started"]) != (self.pid, self.started):
            return "identity_changed"
        if saved["decision"] is not None:
            return saved["decision"]
        if saved["identify_by"] is not None:
            # A reboot can reset the monotonic clock. Neither clock may extend the original budget.
            now = time.monotonic()
            remaining = min(saved["identify_by"] - now, saved["expires"] - time.time())
            self.identify_by = now + (remaining if 0 < remaining <= IDENTIFY_SECONDS else 0)
        return None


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
        self.bound = {}
        self.dropped = {}
        self.leased = {}
        self.started_at = time.time()

    def _report(self, place, state, **details):
        self.workspace.reconnect_status[place] = dict(state=state, at=time.time(), **details)

    def _cancel(self, place, reason):
        self.watches.pop(place, None)
        self.suspended.pop(place, None)
        self.previous.pop(place, None)
        self.bound.pop(place, None)
        self.consumed.add(place)
        self._report(place, "unverified", reason=reason, action="Check Studio and observer status.")

    def _wait(self, place, state, reason=None, delay=None):
        """Report a condition that later ticks check again. The timestamp moves only when the condition does."""
        status = self.workspace.reconnect_status
        current = status.get(place)
        if not current or (current.get("state"), current.get("reason")) != (state, reason):
            self._report(place, state, **({"reason": reason} if reason else {}))
            current = status[place]
        current = {key: value for key, value in current.items() if key != "next_check_monotonic"}
        if delay is not None:
            current["next_check_monotonic"] = time.monotonic() + delay
        status[place] = current

    def _drop(self, place, bound, reason=None, *, db=None):
        """No further attempt for this plugin session."""
        if db is None:
            with self.workspace.connect() as connection:
                return self._drop(place, bound, reason, db=connection)
        bound.save(db, place, decision=reason or "closed")
        db.commit()
        self.bound.pop(place, None)
        self.dropped[place] = bound.session
        if reason:
            self._report(place, "unverified", reason=reason, action="Check Studio and observer status.")
        else:
            self.workspace.reconnect_status.pop(place, None)

    def tick(self, place):
        ws = self.workspace
        if ws.read_only or ws.config.get("auto_reconnect", True) is not True:
            self.watches.pop(place, None)
            self.suspended.pop(place, None)
            self.previous.pop(place, None)
            self.bound.pop(place, None)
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
            bound = self.bound.get(place)
            if bound is None:
                self._cancel(place, "verification_failed")
            else:
                # A busy index or an unreadable process says nothing about the place. Look again.
                bound.next_check = time.monotonic() + 5
                self._wait(place, "verifying_exit", "verification_failed")

    def _observe_tc(self, place, row, now):
        ws = self.workspace
        if self.watches.pop(place, None) or self.suspended.pop(place, None) or self.bound.pop(place, None):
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
        self.dropped.pop(place, None)
        try:
            self.leased[place] = bool(_leases(ws, place))
        except (OSError, ValueError):
            self.leased[place] = True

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

    def _child_exit(self, place, joining, code):
        if joining.plugin is None:
            return
        ws = self.workspace
        proof = None
        try:
            item = _observer_record(ws.state, place, ws.config["places"][place]["place_id"])
            if item:
                record = item[2]
                if (record["pid"] == joining.child.pid and record["session"].endswith("-s0")
                        and record.get("mode") == joining.mode and record.get("exit_code") == code
                        and joining.started <= record["started"]):
                    proof = json.dumps((_owner(record), _terminal(record, (*HANDOFFS, UNIDENTIFIED))))
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        with ws.connect() as db:
            db.execute("""UPDATE studio_recovery SET decision=?, child=?
                          WHERE place=? AND session=? AND decision='launched'""",
                       ("exit5" if code == UNIDENTIFIED[2] else "exited", proof, place, joining.plugin))

    def _exit_code(self, place, joining):
        """A service below init has another parent, which alone could read its code. Its own record has it too."""
        code = joining.child.returncode
        if code == detached.UNKNOWN:
            try:
                record = _observer_record(self.workspace.state, place, self.workspace.config["places"][place]["place_id"])[2]
                if (record["pid"] == joining.child.pid and joining.started <= record["started"]
                        and type(record.get("exit_code")) is int):
                    return record["exit_code"]
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                pass
        return code

    def _tick(self, place):
        ws = self.workspace
        reported = ws.reconnect_status.get(place, {})
        if reported.get("state") in ("connected", "exited", "managed_close", "unverified"):
            now = time.time()
            if now - reported.get("at", now) > 300:
                ws.reconnect_status.pop(place, None)
        joining = self.joining.get(place)
        if joining and joining.child.poll() is not None:
            code = self._exit_code(place, joining)
            self._child_exit(place, joining, code)
            self.joining.pop(place)
            if code == UNIDENTIFIED[2]:
                # The observer waited for the same answer this bridge did, so both end in the same way.
                self._report(place, "unverified", reason="studio_identification_timeout", exit_code=code,
                             action="Check Studio and observer status.")
            else:
                self._report(place, "exited", exit_code=code)
        row = _session(ws, place)
        # A request can commit while opening the read connection.
        now = time.time()
        if not row:
            if (place in self.watches or place in self.suspended or place in self.previous
                    or place in self.bound):
                self._cancel(place, "session_missing")
            return
        if row["session"].startswith("tc"):
            return self._observe_tc(place, row, now)
        if place in self.joining:
            return
        if _supported() and row["client_pid"] and row["client_started"]:
            return self._tick_bound(place, row, now)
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

    def _wait_identity(self, place, bound, state, reason, delay):
        now = time.monotonic()
        if bound.identify_by is None:
            bound.deadline(self.workspace, place, now + IDENTIFY_SECONDS)
        delay = min(delay, bound.identify_by - now)
        if delay <= 0:
            return self._drop(place, bound, "studio_identification_timeout")
        bound.next_check = now + delay
        self._wait(place, state, reason, delay)

    def _tick_bound(self, place, row, now):
        ws = self.workspace
        session, pid, started = row["session"], row["client_pid"], row["client_started"]
        bound = self.bound.get(place)
        if bound is None or (bound.session, bound.pid, bound.started) != (session, pid, started):
            if self.dropped.get(place) == session:
                return
            for known in (self.watches, self.suspended, self.previous):
                known.pop(place, None)
            self.consumed.add(place)
            bound = _Bound(session, pid, started, row["last_snapshot"] or row["heartbeat"] or now)
            decision = bound.restore(ws, place)
            if decision is not None:
                self.bound.pop(place, None)
                self.dropped[place] = session
                if decision in ("exit5", "studio_identification_timeout"):
                    details = {"exit_code": 5} if decision == "exit5" else {}
                    self._report(place, "unverified", reason="studio_identification_timeout",
                                 action="Check Studio and observer status.", **details)
                else:
                    self._report(place, "unverified", reason="attempt_ended", action="Check Studio and observer status.")
                return
            self.bound[place] = bound
            if (ws.state / f"tc-{place}.json").is_file():
                self._report(place, "monitoring")
            else:
                ws.reconnect_status.pop(place, None)
        generation = row["epoch"], row["inventory_id"], row["last_snapshot"]
        if (row["mode"] != "Edit" or not row["last_snapshot"] or not row["inventory_id"]
                or row["plugin_transport_error"] or row["heartbeat"] and not row["complete"]):
            bound.edit_generation = None
            return self._wait(place, "monitoring", "waiting_for_edit")
        if not row["heartbeat"] and bound.edit_generation != generation:
            # A goodbye clears complete, even when the last inventory never finished.
            with ws.connect() as db:
                receipt = db.execute("""SELECT 1 FROM request_results WHERE place=? AND session=? AND epoch=?
                    AND endpoint='/snapshot/finish' AND created>=? AND json_type(response,'$.ok')='true'
                    AND json_extract(response,'$._inventory_id')=? LIMIT 1""",
                    (place, session, row["epoch"], row["last_snapshot"], row["inventory_id"])).fetchone()
            if not receipt:
                return self._drop(place, bound, "unverified_refresh")
        bound.edit_generation = generation
        if ws.reconnect_status.get(place, {}).get("reason") == "waiting_for_edit":
            self._wait(place, "monitoring")
        if row["heartbeat"] and now - row["heartbeat"] < 3:
            if bound.silent is not None or bound.gone is not None or bound.identify_by is not None:
                bound.deadline(ws, place, None)
                bound.silent = bound.gone = bound.gone_at = None
                bound.next_check = 0
                self._wait(place, "monitoring")
            return self._read_title(bound)
        if bound.identify_by is not None and time.monotonic() >= bound.identify_by:
            return self._drop(place, bound, "studio_identification_timeout")
        if time.monotonic() < bound.next_check:
            return
        try:
            identity = _identity(pid)
        except (OSError, RuntimeError):
            return self._wait_identity(place, bound, "verifying_exit", "unreadable_studio", 5)
        if identity is not None and not identity[1]:
            return self._wait_identity(place, bound, "verifying_exit", "unreadable_studio", 5)
        if identity is not None and identity[1] == started:
            if not row["heartbeat"] or now - row["heartbeat"] >= ws.config["heartbeat_timeout_seconds"]:
                # The plugin said goodbye and Studio is still closing, or went back to its start page.
                if bound.silent is None:
                    bound.silent = time.monotonic()
                    bound.title_at = 0
                elapsed = time.monotonic() - bound.silent
                if bound.identify_by is not None or time.monotonic() >= bound.title_at:
                    try:
                        titles = _titles([pid]).get(pid, [])
                    except (OSError, RuntimeError):
                        titles = []
                    if not bound.title or titles != [bound.title]:
                        return self._wait_identity(place, bound, "verifying_exit", "studio_running",
                                                   min(5, 0.4 + elapsed))
                    bound.deadline(ws, place, None)
                    bound.title_at = time.monotonic() + TITLE_SECONDS
                self._wait(place, "verifying_exit", "studio_running", 0.4 + elapsed if elapsed < 5 else None)
            return
        # Gone, even when its PID already belongs to another process.
        if bound.gone is None:
            bound.gone, bound.gone_at = time.monotonic(), now
        waiting = self._rejoin(place, bound, row)
        if waiting:
            delay = min(30, 0.5 + (time.monotonic() - bound.gone) / 4)
            if waiting[1] in ("unidentified_studio", "unreadable_studio"):
                return self._wait_identity(place, bound, *waiting, delay)
            if waiting[1] == "place_open_in_another_studio":
                bound.deadline(ws, place, None)
            bound.next_check = time.monotonic() + delay
            self._wait(place, *waiting, delay)

    def _read_title(self, bound):
        now = time.monotonic()
        if now < bound.title_at:
            return
        try:
            titles = [title for title in _titles([bound.pid]).get(bound.pid, []) if title.endswith(LOADED_TITLE)]
        except (OSError, RuntimeError):
            titles = []
        bound.title_at = now + (TITLE_SECONDS if titles else 5)
        if len(titles) == 1:
            bound.title = titles[0]

    def _other_studios(self, place, bound):
        """Why another running Studio may still have this place, or None when each one seems to be elsewhere."""
        try:
            return self._inspect_studios(place, bound)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return "unreadable_studio"

    def _inspect_studios(self, place, bound):
        from . import studio, studio_registry
        ws = self.workspace
        place_id = ws.config["places"][place]["place_id"]
        pids = _studios()
        titles = _titles(pids)
        own_title = bound.title or studio._cached_title(ws, place_id)
        reason = None
        for pid in sorted(pids):
            identity = _identity(pid)
            if identity is None:
                continue
            if not identity[0] or not identity[1]:
                reason = "unreadable_studio"
                continue
            reported = studio_registry.place_of(pid, identity[1])
            if reported is not None:
                if reported == place_id:
                    reason = "place_open_in_another_studio"
                continue
            elsewhere = _elsewhere(titles.get(pid, []), _launch_places(pid), place_id, own_title)
            if not elsewhere:
                reason = reason or "unidentified_studio"
        return reason

    def _handoff(self, place):
        """(record, None) when the last observer verifiably left because Studio opened the place.

        Otherwise (None, reason), where a reason ending in "active" can still change."""
        from .mcp import process_matches, valid_process_record
        ws = self.workspace
        item = _observer_record(ws.state, place, ws.config["places"][place]["place_id"])
        if not item or not valid_process_record(item[2]) or item[2].get("mode") not in ("edit", "read-only"):
            return None, "unverified_handoff"
        record = item[2]
        if _identity(record["pid"]) is not None and process_matches(record):
            return None, "observer_active"
        try:
            terminal = _terminal(record, (*HANDOFFS, UNIDENTIFIED))
        except ValueError:
            return None, "unverified_handoff"
        with ws.connect() as db:
            if terminal[0] == UNIDENTIFIED:
                # Doubt alone cannot transfer ownership. Require a later plugin snapshot for this place.
                current = _session(ws, place, db)
                if (not current or current["session"].startswith("tc") or not current["client_pid"]
                        or not current["client_started"] or current["last_snapshot"] < record["started"]):
                    return None, "unverified_handoff"
            if record["session"].endswith("-s0"):
                # A PID can be reused. Require the same child and its exact terminal record.
                proof = json.dumps((_owner(record), terminal))
                proven = db.execute("SELECT 1 FROM studio_recovery WHERE place=? AND child=?",
                                    (place, proof)).fetchone()
            else:
                proven = ws._retired(db, place, record["session"])
        if not proven:
            return None, "no_previous_observer"
        return record, None

    def _rejoin(self, place, bound, sampled):
        """Start the observer again. Returns (state, reason) while something still has to change first."""
        from . import mcp, studio, studio_lifecycle
        ws = self.workspace
        if not (ws.state / f"tc-{place}.json").is_file():
            return self._drop(place, bound)
        status = studio_lifecycle.status(ws, place)
        action = status.get("operation")
        recent = status.get("updated_at", 0) >= bound.contact
        failed = status.get("state") in ("still_open", "not_saved", "dialog_open", "error", "interrupted")
        active = status.get("active") or status.get("pending")
        if (closed_after(ws.state, place, bound.contact)
                or not active and recent and (action == "disconnect" and status.get("state") != "shared"
                                              or action in ("close", "close_place") and not failed)):
            self._drop(place, bound)
            return self._report(place, "managed_close")
        if active:
            return "verifying_exit", "lifecycle_busy"
        if status.get("unconfirmed_receipt"):
            return "verifying_exit", "save_unconfirmed"
        stops = ws.state / f"tc-{place}.stop", ws.state / "supervisor.stop"
        if any(is_link(stop) or stop.exists() for stop in stops):
            return "verifying_exit", "stop_requested"
        record, reason = self._handoff(place)
        if reason == "observer_active":
            return "verifying_exit", reason
        if reason:
            return self._drop(place, bound, reason)
        leases = _leases(ws, place)
        if (leases or self.leased.get(place, True)) and not any(mcp.process_matches(lease[3]) for lease in leases):
            return "verifying_exit", "no_active_agent"
        with ws.connect() as db:
            if ws.outbound_pause(db, place)["paused"]:
                return "verifying_exit", "paused"
        reason = self._other_studios(place, bound)
        if reason:
            return "waiting_other_studio", reason
        try:
            executable = _verified_observer()
        except RuntimeError:
            return self._drop(place, bound, "unverified_observer")
        with studio_lifecycle.operation(ws, place, "auto_reconnect") as operation:
            if operation.previous.get("unconfirmed_receipt") or operation.previous.get("op_id") != status.get("op_id"):
                return "verifying_exit", "lifecycle_busy"
            guard = ws.state / f"tc-{place}.observer.lock"
            if is_link(guard) or not guard.is_file() or guard.stat().st_nlink != 1:
                return self._drop(place, bound, "unverified_handoff")
            with guard.open("r+b") as stream, ws.lock, ws.connect() as db:
                try:
                    lock_file(stream, blocking=False)
                except BlockingIOError:
                    return "verifying_exit", "observer_active"
                db.execute("BEGIN IMMEDIATE")
                if _session(ws, place, db) != sampled:
                    return "verifying_exit", "session_changed"
                row = db.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
                if _leases(ws, place) != leases:
                    return "verifying_exit", "leases_changed"
                config = read_config(ws.root)
                if config.get("auto_reconnect", True) is not True:
                    return self._drop(place, bound, "disabled", db=db)
                if config != ws.config:
                    return "verifying_exit", "config_changed"
                with ws.busy_activity_lock:
                    if any(key[0] == place for key in ws.active_requests):
                        return "verifying_exit", "request_pending"
                reason = self._other_studios(place, bound)
                if reason:
                    return "waiting_other_studio", reason
                if bound.identify_by is not None and time.monotonic() >= bound.identify_by:
                    return self._drop(place, bound, "studio_identification_timeout", db=db)
                identity = _identity(bound.pid)
                if identity is not None and (not identity[1] or identity[1] == bound.started):
                    return "verifying_exit", "unreadable_studio" if not identity[1] else "studio_running"
                if _leases(ws, place) != leases:
                    return "verifying_exit", "leases_changed"
                if (closed_after(ws.state, place, bound.contact) or self._handoff(place) != (record, None)
                        or ws.outbound_pause(db, place)["paused"] or read_config(ws.root) != config):
                    return "verifying_exit", "handoff_changed"
                if leases and not any(mcp.process_matches(lease[3]) for lease in leases):
                    return "verifying_exit", "no_active_agent"
                if bridge_instances.pending_write(db, place):
                    return self._drop(place, bound, "instance_delivery_unknown", db=db)
                if row["heartbeat"]:
                    # A crashed Studio never said goodbye, and its session would refuse the observer.
                    ws._end_session(db, place, row)

                def verify():
                    if any(key[0] == place for key in ws.active_requests):
                        raise ValueError("Observer request pending")
                    # Consume before spawn so a crash cannot replay this attempt.
                    bound.save(db, place, decision="launched")
                    db.commit()
                    self.bound.pop(place, None)
                    self.dropped[place] = bound.session

                place_id = ws.config["places"][place]["place_id"]
                self._start(place, executable, record["mode"], operation, guard, stream, absent_at=bound.gone_at,
                            verify=verify, plugin=bound.session,
                            evidence=(place_id, bound.title or studio._cached_title(ws, place_id)))
            operation.finish({"state": "joining"})

    def _start(self, place, executable, mode, operation, guard, stream, *, absent_at, verify=None,
               evidence=None, plugin=None):
        """Launch the observer. The caller holds the observer lock, the lifecycle record and the index.
        `evidence` lets `published` answer for the process named beside it only, so an observer started by
        anything else keeps its own Studio check."""
        from . import mcp
        ws = self.workspace
        command = [executable, "--root", str(ws.root), "--place", place]
        if mode == "read-only":
            command.append("--read-only")

        def check_guard():
            for stop in (ws.state / f"tc-{place}.stop", ws.state / "supervisor.stop"):
                if is_link(stop) or stop.exists():
                    raise ValueError("Stop requested")
            if is_link(guard) or not os.path.samestat(guard.stat(), os.fstat(stream.fileno())):
                raise ValueError("Observer lock changed")

        operation.verify_record()
        try:
            if mcp.observer_launch(ws, place):
                raise ValueError("Another observer is starting")
        except mcp.ToolError as error:
            raise ValueError("Unverified observer launch") from error
        with ws.busy_activity_lock:
            if plugin is not None:
                check_guard()
            if verify is not None:
                verify()
            check_guard()
            # The observer acquires the same lock at startup. Keep the lifecycle lock.
            stream.close()
            started = time.time()
            self._report(place, "joining", studio_absent_since=absent_at, started_at=started)
            child = mcp.spawn(command, subprocess.DEVNULL)
            self.joining[place] = _Joining(child, started, mode, plugin)
            mcp.record_observer_launch(ws, place, child.pid)
            self._report(place, "joining", studio_absent_since=absent_at, started_at=started,
                         observer_pid=child.pid, **({"evidence": evidence} if evidence else {}))

    def _resume(self, place, watch):
        from . import studio_lifecycle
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

                def verify():
                    if _leases(ws, place) != watch.leases or _record(ws, place) != record:
                        raise ValueError("Handoff changed")
                    cutoff = time.time() - ws.config["heartbeat_timeout_seconds"]
                    if (any(key[0] == place for key in ws.active_requests)
                            or any(key[0] == place and entry["last"] >= cutoff
                                   for key, entry in ws.busy_activity.items())):
                        raise ValueError("Observer request pending")
                    if watch.unloaded_at is not None and time.monotonic() - watch.unloaded_at >= 10:
                        raise ValueError("Stale Studio unload")

                self.watches.pop(place)
                self._start(place, executable, record["mode"], operation, guard, stream,
                            absent_at=watch.absent_at, verify=verify)
            operation.finish({"state": "joining"})
