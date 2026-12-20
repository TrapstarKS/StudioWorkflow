"""Conservative Windows handoff after a manually closed Studio."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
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


def _studios():
    return windows_pids("RobloxStudioBeta.exe", "RobloxStudio.exe", "RobloxStudioLauncherBeta.exe")


def _terminal(workspace, place):
    from .mcp import process_matches, valid_process_record
    item = _observer_record(workspace.state, place, workspace.config["places"][place]["place_id"])
    if not item:
        return None
    record = item[2]
    outcome = record.get("state"), record.get("exit_reason"), record.get("exit_code")
    if (outcome not in (("studio-open", "studio_open", 4), ("handed-over-to-studio", "duplicate_login", 3))
            or type(record.get("exit_code")) is not int
            or record.get("mode") not in ("edit", "read-only")
            or type(record.get("ended")) not in (int, float)
            or not record["started"] <= record["ended"] <= time.time()
            or not valid_process_record(record) or process_matches(record)):
        return None
    return record["session"], record["epoch"], record["ended"], record["mode"]


def _session(workspace, place):
    with workspace.connect() as connection:
        return connection.execute("""SELECT session,epoch,mode,heartbeat,complete,last_snapshot,unloaded
            FROM sessions WHERE place=? AND protocol_version=3""", (place,)).fetchone()


def _verified_observer():
    from . import binaries, prebuilt
    if os.environ.get("STUDIOWORKFLOW_TC"):
        raise RuntimeError("Automatic reconnect cannot verify a custom observer")
    path = prebuilt.installed(binaries.file_name("studioworkflow-tc"), fresh=True)
    if not path or not Path(path).is_absolute():
        raise RuntimeError("A verified observer package is required")
    return str(path)


class Recovery:
    """Only arm after observing the terminal handoff and a live local plugin together."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.watches = {}
        self.joining = {}
        self.started_at = time.time()

    def tick(self, place):
        ws = self.workspace
        if os.name != "nt" or ws.config.get("auto_reconnect", True) is not True:
            return
        try:
            self._tick(place)
        except (OSError, sqlite3.Error, TypeError, ValueError, RuntimeError, RecursionError, OverflowError, ImportError):
            if self.watches.pop(place, None):
                ws.reconnect_status[place] = {"state": "unverified", "at": time.time(),
                                              "action": "Check Studio and observer status."}

    def _tick(self, place):
        ws = self.workspace
        row = _session(ws, place)
        watch = self.watches.get(place)
        now = time.time()
        reported = ws.reconnect_status.get(place, {})
        if reported.get("state") in ("connected", "exited", "managed_close", "unverified"):
            if now - reported.get("at", now) > 300:
                ws.reconnect_status.pop(place, None)
        child = self.joining.get(place)
        if child and child.poll() is not None:
            self.joining.pop(place)
            ws.reconnect_status[place] = {"state": "exited", "at": time.time(), "exit_code": child.returncode}
        if not row or row["session"].startswith("tc"):
            if self.watches.pop(place, None):
                ws.reconnect_status.pop(place, None)
            if (row and row["complete"] and place in self.joining and row["mode"] == "Edit"
                    and 0 <= now - row["heartbeat"] < ws.config["heartbeat_timeout_seconds"]):
                record = _observer_record(ws.state, place, ws.config["places"][place]["place_id"])
                if (record and record[2]["session"] == row["session"] and record[2]["epoch"] == row["epoch"]
                        and record[2]["pid"] == child.pid):
                    self.joining.pop(place)
                    ws.reconnect_status[place] = dict(ws.reconnect_status[place], state="connected", at=time.time())
            return
        if place in self.joining:
            return
        if watch and watch["session"] != row["session"]:
            self.watches.pop(place)
            watch = None
            ws.reconnect_status.pop(place, None)
        heartbeat = row["heartbeat"]
        if not watch:
            if (not row["complete"] or row["mode"] != "Edit" or heartbeat < self.started_at
                    or not 0 <= now - heartbeat < 5 or not (ws.state / f"tc-{place}.json").is_file()):
                return
            terminal = _terminal(ws, place)
            if not terminal or terminal[2] > heartbeat:
                return
            pids = _studios()
            if len(pids) != 1:
                return
            from .mcp import process_identity
            pid, = pids
            identity = process_identity(pid)
            if (not identity or not identity[0] or identity[0].lower() != "robloxstudiobeta.exe"
                    or not identity[1] or identity[1] > min(row["last_snapshot"], terminal[2])):
                return
            self.watches[place] = dict(pid=pid, session=row["session"], epoch=row["epoch"],
                                       heartbeat=heartbeat, terminal=terminal, absent=None)
            ws.reconnect_status[place] = {"state": "monitoring"}
            return

        if (row["mode"] != "Edit" or row["epoch"] != watch["epoch"]
                or not row["unloaded"] and (not heartbeat or not row["complete"])):
            self.watches.pop(place)
            ws.reconnect_status.pop(place, None)
            return
        if heartbeat > watch["heartbeat"]:
            watch.update(heartbeat=heartbeat, absent=None)
            ws.reconnect_status[place] = {"state": "monitoring"}
        if not 0 <= now - watch["heartbeat"] <= 600:
            self.watches.pop(place)
            ws.reconnect_status[place] = {"state": "unverified", "at": now}
            return
        if heartbeat and 0 <= now - heartbeat < 3:
            return
        pids = _studios()
        if pids:
            watch["absent"] = None
            return
        if watch["absent"] is None:
            watch.update(absent=time.monotonic(), absent_at=now)
            ws.reconnect_status[place] = {"state": "verifying_exit", "at": now}
            return
        if (time.monotonic() - watch["absent"] < 20
                or now - watch["heartbeat"] < max(20, ws.config["heartbeat_timeout_seconds"])):
            return
        self._resume(place, watch)

    def _resume(self, place, watch):
        from . import mcp, studio_lifecycle
        ws = self.workspace
        status = studio_lifecycle.status(ws, place)
        if status.get("active") or status.get("pending"):
            return
        if (closed_after(ws.state, place, watch["heartbeat"])
                or status.get("operation") == "close" and status.get("updated_at", 0) >= watch["heartbeat"]):
            self.watches.pop(place)
            ws.reconnect_status[place] = {"state": "managed_close", "at": time.time()}
            return
        executable = _verified_observer()
        with studio_lifecycle.operation(ws, place, "auto_reconnect") as operation:
            guard = ws.state / f"tc-{place}.observer.lock"
            if is_link(guard) or not guard.is_file() or guard.stat().st_nlink != 1:
                raise ValueError("Missing observer lock")
            with ws.lock, guard.open("r+b") as stream:
                lock_file(stream, blocking=False)
                with ws.busy_activity_lock:
                    if any(key[0] == place for key in ws.active_requests):
                        raise ValueError("Observer request pending")
                row = _session(ws, place)
                if (not row or row["session"] != watch["session"] or row["epoch"] != watch["epoch"]
                        or row["mode"] != "Edit" or row["heartbeat"] not in (0, watch["heartbeat"])
                        or not row["unloaded"] and (not row["heartbeat"] or not row["complete"])
                        or ws.busy_request_keeps_session_alive(place, row, {}, time.time())
                        or read_config(ws.root) != ws.config or (ws.state / f"tc-{place}.stop").exists()
                        or (ws.state / "supervisor.stop").exists() or closed_after(ws.state, place, watch["heartbeat"])
                        or _terminal(ws, place) != watch["terminal"]
                        or mcp.process_identity(watch["pid"]) is not None or _studios()):
                    raise ValueError("Handoff no longer verified")
                command = [executable, "--root", str(ws.root), "--place", place]
                if watch["terminal"][3] == "read-only":
                    command.append("--read-only")
                # The observer takes this same lock non-blocking at startup. Keep the lifecycle lock.
                stream.close()
                self.joining[place] = mcp.spawn(command, subprocess.DEVNULL)
            self.watches.pop(place)
            ws.reconnect_status[place] = {"state": "joining", "at": time.time(),
                                          "studio_absent_since": watch["absent_at"], "started_at": time.time()}
            operation.finish({"state": "joining"})
