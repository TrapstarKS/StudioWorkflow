"""Open, save, close and (only when asked) publish places in Roblox Studio; restart live servers."""

from __future__ import annotations

from collections import deque
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache, wraps
import gzip
import math
import ntpath
import os
import platform
import posixpath
import re
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import json as _json
from urllib.request import Request, urlopen
from urllib.parse import urlencode

from . import (bridge_ports, detached, edit_owner, mac_process, mac_windows, observer_save, packages, publication,
               studio_lifecycle, studio_session)
from .bridge import Workspace, atomic_write, closed_marker as _closed_marker, is_link, lock_file
from .cloud_http import stop_if_cancelled
from .packages import APIKeyError, CloudError, LostWrite
from .progress import Progress

UNIVERSE_LOOKUP = "https://apis.roblox.com/universes/v1/places/{place_id}/universe"


LOOKUP_SECONDS = 8
TITLE_TTL_SECONDS = 86400
MCP_TIMEOUT_SECONDS = 15


def universe_of(place_id, *, timeout=None):
    request = Request(UNIVERSE_LOOKUP.format(place_id=place_id))
    response = packages.call(request, timeout=timeout) if timeout else packages.call(request)
    universe = response.get("universeId") if isinstance(response, dict) else None
    if type(universe) is not int or universe < 1:
        raise RuntimeError(f"Roblox did not return a universe for place {place_id}")
    return universe


def _universe(workspace, place_id):
    path = workspace.state / f"tc-universe-{place_id}"
    if is_link(path) or path.exists() and path.stat().st_nlink != 1:
        raise OSError("Unsafe Studio universe cache path")
    try:
        with path.open("rb") as stream:
            value = stream.read(32).strip()
        if re.fullmatch(rb"[1-9][0-9]{0,19}", value):
            return int(value)
    except OSError:
        pass
    value = universe_of(place_id, timeout=LOOKUP_SECONDS)
    with suppress(OSError):
        atomic_write(path, str(value), durable=False)
    return value


def _cached_title(workspace, place_id):
    if not hasattr(workspace, "state"):
        return None
    path = workspace.state / f"studio-title-{place_id}"
    try:
        info = path.stat()
        if not is_link(path) and info.st_nlink == 1 and 0 <= time.time() - info.st_mtime < TITLE_TTL_SECONDS:
            with path.open(encoding="utf-8") as stream:
                title = stream.read(1025)
            if len(title) <= 1024 and title.isprintable() and title.endswith(" - Roblox Studio"):
                return title
    except (OSError, ValueError):
        pass
    return None


class _NoKey(ValueError):
    pass


def _api_key(workspace):
    try:
        return packages.read_key(workspace)
    except (ValueError, OSError):
        raise _NoKey("Cannot read the configured API key.") from None


def _refresh_title(workspace, place_id):
    key = _api_key(workspace)
    universe = _universe(workspace, place_id)
    title = window_title(key, place_id, universe, timeout=LOOKUP_SECONDS)[0]
    with suppress(OSError):
        path = workspace.state / f"studio-title-{place_id}"
        if not is_link(path) and (not path.exists() or path.stat().st_nlink == 1):
            atomic_write(path, title, durable=False)
    return title


def place_window_title(workspace, place_id):
    try:
        return _cached_title(workspace, place_id) or _refresh_title(workspace, place_id)
    except (ValueError, KeyError, OSError, RuntimeError):
        return None


# The plugin heartbeats every second while the place is open.
PLUGIN_FRESH_SECONDS = 5


def closed_marker(workspace, place):
    return _closed_marker(workspace.state, place)


def _closed_at(workspace, place):
    try:
        return float(closed_marker(workspace, place).read_text())
    except FileNotFoundError:
        return 0.0


def plugin_connected(workspace, place):
    """Sees an open place even when its process cannot be matched (opened by hand, or no Accessibility
    permission on macOS). Heartbeats from before the last studio-close do not count."""
    try:
        with workspace.connect() as connection:
            row = connection.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
    except (AttributeError, OSError, sqlite3.Error):
        return False
    if (not row or not row["heartbeat"]
            or "session" in row.keys() and (not row["session"] or row["session"].startswith("tc"))):
        return False
    try:
        closed_at = _closed_at(workspace, place)
    except (OSError, ValueError):
        closed_at = 0.0
    return row["heartbeat"] > closed_at and 0 <= time.time() - row["heartbeat"] < PLUGIN_FRESH_SECONDS


def _problem(error, phase):
    retryable = False
    refused = getattr(error, "details", None) or {}
    if isinstance(refused, dict) and refused.get("code") in edit_owner.REASONS:
        return dict(code=refused["code"], message=str(error), action=refused["action"], retryable=False, phase=phase)
    if isinstance(error, _StudioUnsafe) and isinstance(error.__cause__, (sqlite3.Error, CloudError, APIKeyError)):
        return _problem(error.__cause__, phase)
    if isinstance(error, CloudError):
        code, message, retryable = error.code, str(error), error.retryable
        action = "Retry the cloud read later." if retryable else "Check the API key and place permissions."
    elif isinstance(error, (_NoKey, APIKeyError)):
        code, message = "no_api_key", "Cannot read the configured API key."
        action = "Run setup with a private API key file."
    elif isinstance(error, sqlite3.Error):
        retryable = "locked" in str(error).lower() or "busy" in str(error).lower()
        code = "index_busy" if retryable else "index_unavailable"
        message = "Cannot read the workspace index."
        action = "Retry in 3 seconds." if retryable else "Check bridge health and index permissions."
    elif isinstance(error, TimeoutError):
        code, message, action = "studio_mcp_timeout", "StudioMCP timed out.", "Check the Studio MCP launcher."
        retryable = True
    elif isinstance(error, _ReceiptUnconfirmed):
        code, message = "save_unconfirmed", str(error)
        action = "studio action=resolve_save reads the saved versions and settles it. Do not resend the save or close."
    elif isinstance(error, _NeedsAccessibility):
        code, message = "accessibility_required", str(error)
        action = "Allow it in System Settings, or wait for the plugin to connect, then retry."
    elif isinstance(error, _StudioUnsafe):
        message = str(error)
        code = ("sync_pending" if isinstance(error, _Unsaved) else "play_state_unknown" if message == _CHECK_PLAY
                else "studio_session_changed" if message == _CHANGED else "studio_unverified")
        action = "Check Studio, the selected place and sync before retrying."
    elif isinstance(error, RuntimeError) and str(error).startswith("Cannot read get_studio_state ("):
        code, message, action = "play_state_unknown", str(error), "Inspect get_studio_state in the selected Studio."
    elif phase in ("connecting_studio_mcp", "locating_studio_mcp"):
        code, message = "studio_mcp_unavailable", "StudioMCP is unavailable."
        action = "Check the Studio MCP launcher and session."
    else:
        code, message = "studio_inspection_failed", _INSPECTION_NOTE
        action = "Check the bridge, Studio and local permissions."
    return dict(code=code, message=message, action=action, retryable=retryable, phase=phase,
                **({"pending": error.pending} if getattr(error, "pending", None) else {}))


def _serialized(action):
    def decorate(function):
        @wraps(function)
        def run(workspace, place, *args, **kwargs):
            try:
                with studio_lifecycle.operation(workspace, place, action) as current:
                    if action == "save" and current.data.get("unconfirmed_receipt"):
                        result = observer_save.previous_unconfirmed(place, current.data.get("receipt_via"))
                    elif action == "close" and studio_lifecycle.blocks_studio_save(current.data):
                        result = {"place": place, "pids": [], "state": "not_saved", "safe_to_close": False,
                                  **_problem(_ReceiptUnconfirmed("Previous save unconfirmed. No save or close sent."),
                                             "closing")}
                    else:
                        result = function(workspace, place, *args, **kwargs)
                    current.finish(result)
                    return result
            except studio_lifecycle.Busy as error:
                details = error.status
                opening = action == "open" and details.get("operation", "open") in ("open", "open_place")
                return {"place": place, "place_id": workspace.config["places"][place]["place_id"],
                        "state": "opening" if opening else "busy", "lifecycle": details,
                        "code": "studio_busy", "phase": details.get("phase", action),
                        "message": str(error), "retryable": not details.get("unconfirmed_receipt"),
                        "action": "Check studio lifecycle status.",
                        "next": _next(place) if opening else "Check studio lifecycle status."}
        return run
    return decorate


def _next(place):
    return f"wait_synced place={place} offline_wait=60 before editing"


def _plugin(workspace, place):
    if not hasattr(workspace, "connect"):
        return None
    with workspace.connect() as connection:
        return connection.execute(
            "SELECT session,heartbeat,mode,complete,protocol_version FROM sessions WHERE place=?", (place,)
        ).fetchone()


def _new_plugin(workspace, place, previous, launched):
    row = _plugin(workspace, place)
    if (not row or not row["session"] or row["session"] == previous or row["session"].startswith("tc")
            or row["mode"] != "Edit" or row["protocol_version"] < workspace.config.get("minimum_observer_protocol", 1)
            or not row["heartbeat"] or row["heartbeat"] <= max(launched, _closed_at(workspace, place))
            or not 0 <= time.time() - row["heartbeat"] < PLUGIN_FRESH_SECONDS):
        return None
    if row["complete"] and hasattr(workspace, "database"):
        owner = edit_owner.read(workspace, place)
        if (not owner.ready or owner.source != edit_owner.PLUGIN or owner.identity[0] != row["session"]
                or owner.identity[3] <= launched):
            return None
    return "ready" if row["complete"] else "plugin_ready"


def _opening_session(workspace, place, *, before_launch=False):
    if not hasattr(workspace, "database"):
        return None, None
    from . import mcp
    try:
        with closing(mcp.Game(workspace.root)) as game:
            if game.config != workspace.config:
                raise ValueError("Workspace configuration changed.")
            owner = mcp.open_guard(game, place)
            existing = mcp.existing_studio(game, place, owner) if before_launch else None
            if before_launch and not existing and owner.vacant:
                owner = mcp.open_guard(game, place)
            return owner, existing
    except mcp.ToolError as error:
        refused = ValueError(str(error))
        refused.details = getattr(error, "details", None)
        raise refused from error


@_serialized("open")
def open_place(workspace, place, *, progress=None):
    """A launch hint can block a duplicate open. It cannot authorize a save or close."""
    place_id = workspace.config["places"][place]["place_id"]
    try:
        studio_lifecycle.phase(workspace, place, "locating_studio")
        owner, _ = _opening_session(workspace, place)
        if owner and owner.ready:
            return {"place": place, "place_id": place_id, "pids": [], "state": "already_open", **owner.public()}
        if platform.system() == "Linux" and not plugin_connected(workspace, place):
            from .linux import NO_STUDIO
            return {"place": place, "place_id": place_id, "state": "failed", "code": "studio_unavailable",
                    "phase": "open", "message": NO_STUDIO, "retryable": False,
                    "action": "Use play_test, or Studio on another computer."}
        cached = _cached_title(workspace, place_id)
        title = place_window_title(workspace, place_id)
        pids = studio_pids(place_id, title)
        if not pids and cached and os.name == "nt" and windows_processes(FocusGuard.STUDIO):
            title = _refresh_title(workspace, place_id)
            pids = studio_pids(place_id, title)
        if pids or plugin_connected(workspace, place):
            return {"place": place, "place_id": place_id, "state": "already_open", "pids": pids,
                    "note": "Studio may already have this place open. No second session was launched.",
                    "next": _next(place)}
        return _launch_place(workspace, place, place_id, progress, title=title, owner=owner)
    except (_StudioUnsafe, *_INSPECTION_ERRORS) as error:
        phase = studio_lifecycle.status(workspace, place).get("phase", "open")
        return {"place": place, "place_id": place_id, "state": "failed", **_problem(error, phase)}


def _launch_place(workspace, place, place_id, progress, *, title=None, owner=None):
    with Progress("studio-open", place, progress) as report:
        def update(phase, **fields):
            studio_lifecycle.phase(workspace, place, phase)
            report.update(phase, **fields)

        update("resolving_place")
        started = time.monotonic()
        universe = _universe(workspace, place_id)
        timings = {"lookup_seconds": round(time.monotonic() - started, 3)}
        url = f"roblox-studio:1+launchmode:edit+task:EditPlace+placeId:{place_id}+universeId:{universe}"
        result = {"place": place, "place_id": place_id, "universe_id": universe, "state": "opening",
                  "next": _next(place), "timings": timings}
        guard = FocusGuard() if os.name == "nt" else None
        existing = set(_mac_commands(names_only=True)) if sys.platform == "darwin" else None
        previous = _plugin(workspace, place)
        if previous and previous["heartbeat"] and previous["heartbeat"] > _closed_at(workspace, place) and (
                time.time() - previous["heartbeat"] < workspace.config.get("heartbeat_timeout_seconds", 20)):
            return {**result, "state": "busy", "code": "session_active", "phase": "resolving_place",
                    "message": "A bridge session is still active.", "retryable": True, "action": "Check status."}
        if guard:
            guard.title = title
            guard.place_id = place_id
        if guard or owner is not None:
            if studio_pids(place_id, title):
                return {**result, "state": "already_open"}
        current, opened = _opening_session(workspace, place, before_launch=True)
        if opened:
            return opened
        if current and current.ready:
            return {**result, "state": "already_open", **current.public()}
        if current != owner:
            raise edit_owner.refusal(current, code="edit_owner_changed")
        update("launching")
        started = time.monotonic()
        launched = time.time()
        if guard:
            launch_minimized(url)
        else:
            launch_in_background(url)
        timings["launch_seconds"] = round(time.monotonic() - started, 3)
        update("loading")
        if guard or existing is not None:
            started = time.monotonic()

            def heartbeat():
                return _new_plugin(workspace, place, previous["session"] if previous else None, launched)

            if guard:
                details = guard.watch(heartbeat=heartbeat,
                                      progress=lambda **fields: report.update("guarding_focus", **fields))
                result["focus_guard"] = details
                timings["focus_guard_seconds"] = round(time.monotonic() - started, 3)
            else:
                details = _watch_mac_launch(existing, heartbeat=heartbeat,
                                            progress=lambda **fields: report.update("loading", **fields))
                result["launch_watch"] = details
                timings["launch_watch_seconds"] = round(time.monotonic() - started, 3)
            if details.get("plugin"):
                result["state"] = details["plugin"]
                if result["state"] == "ready":
                    result.pop("next", None)
            elif details.get("code"):
                code = details["code"]
                result.update(code=code, phase="loading", retryable=False,
                              message="No fresh Edit plugin heartbeat was confirmed.",
                              action="Inspect Studio and bridge status before requesting another launch.")
                if code in ("needs_login", "launch_failed"):
                    result["state"] = "needs_user_action" if code == "needs_login" else "failed"
        update(result["state"])
        return result


LOGIN_TITLE = re.compile(r"\b(log ?in|sign in|entrar|iniciar sess[ãa]o)\b", re.I)
PLACE_TITLE = " - Roblox Studio"
HOME_TITLE = "Roblox Studio"


def _watch_mac_launch(existing, *, heartbeat, progress, limit=90, settle=20, appear=30):
    """Studio starts hidden there, so there is no focus to guard. Ends as soon as the plugin answers, the new
    process is gone or its window asks for a login. Without Accessibility the windows stay unread."""
    begun = time.monotonic()
    begun_waiting, next_scan, seen, opened_at, code = begun, begun + 1, False, None, None
    while code is None:
        plugin = heartbeat()
        now = time.monotonic()
        if plugin:
            return {"place_window": opened_at is not None, "plugin": plugin}
        if now - begun >= limit or opened_at is not None and now - opened_at > settle:
            code = "launch_unconfirmed" if opened_at is None else "plugin_timeout"
        elif now >= next_scan:
            next_scan = now + 2
            try:
                fresh = set(_mac_commands(names_only=True)) - existing
                updating = not fresh and mac_process.studio_updating()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                continue
            if not fresh:
                if updating:
                    seen, begun_waiting = False, now
                elif seen or now - begun_waiting > appear:
                    code = "launch_failed"
                continue
            seen = True
            titles = [title for pid in fresh for title in _readable_titles(pid)]
            if any(LOGIN_TITLE.search(title) for title in titles):
                code = "needs_login"
            elif opened_at is None and any(title.endswith(PLACE_TITLE) for title in titles):
                opened_at = now
                progress(place_window=True, settle_seconds=settle)
        else:
            time.sleep(0.35)
    return {"place_window": opened_at is not None, "code": code}


class FocusGuard:
    """Windows only. While a place opens, a Studio window that grabs the foreground on its own is minimized
    without activation, so focus returns to the user's app. Windows the user clicks or types into stay."""

    STUDIO = "robloxstudiobeta.exe"
    previous_pid = 0

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes, self.wintypes = ctypes, wintypes
        self.user32, self.kernel32 = _win32().user32, _win32().kernel32
        self.title = self.place_id = None
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.IsIconic.argtypes = self.user32.IsWindow.argtypes = [wintypes.HWND]
        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.previous = self.user32.GetForegroundWindow()
        self.previous_pid = self.window_pid(self.previous) if self.previous else 0
        self.existing = self.studio_pids()

    def image(self, pid):
        handle = self.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = self.wintypes.DWORD(1024)
            buffer = self.ctypes.create_unicode_buffer(size.value)
            ok = self.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, self.ctypes.byref(size))
            return os.path.basename(buffer.value).lower() if ok else ""
        finally:
            self.kernel32.CloseHandle(handle)

    def window_pid(self, hwnd):
        pid = self.wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, self.ctypes.byref(pid))
        return pid.value

    def studio_pids(self):
        pids = set()
        callback = self.ctypes.WINFUNCTYPE(self.wintypes.BOOL, self.wintypes.HWND, self.wintypes.LPARAM)

        def collect(hwnd, _):
            pid = self.window_pid(hwnd)
            if pid not in pids and self.image(pid) == self.STUDIO:
                pids.add(pid)
            return True

        self.user32.EnumWindows(callback(collect), 0)
        return pids

    def pressed(self, *keys):
        return any(self.user32.GetAsyncKeyState(key) & 0x8000 for key in keys)

    def buttons_down(self):
        return self.pressed(0x01, 0x02, 0x04)  # VK_LBUTTON, VK_RBUTTON, VK_MBUTTON

    def switch_keys_down(self):
        return self.pressed(0x12, 0x5B, 0x5C)  # VK_MENU (Alt+Tab), VK_LWIN/VK_RWIN (Win+number)

    def pointer_target(self):
        """(pid, window class) of the top-level window under the cursor."""
        point = self.wintypes.POINT()
        if not self.user32.GetCursorPos(self.ctypes.byref(point)):
            return 0, ""
        self.user32.WindowFromPoint.argtypes = [self.wintypes.POINT]
        self.user32.WindowFromPoint.restype = self.wintypes.HWND
        self.user32.GetAncestor.restype = self.wintypes.HWND
        hwnd = self.user32.GetAncestor(self.user32.WindowFromPoint(point), 2)  # GA_ROOT
        if not hwnd:
            return 0, ""
        name = self.ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, name, 256)
        return self.window_pid(hwnd), name.value

    def place_window_open(self, pid, hwnd=None):
        if not self.title:
            return False
        windows = _windows_windows([pid], strict=False)[pid]
        if hwnd is None:
            return any(title == self.title for _, title in windows)
        if windows != [(hwnd, self.title)] or not self.user32.IsWindowEnabled(hwnd):
            return False
        command = windows_command_line(_win32(), pid)
        return (set(re.findall(r"\bplaceId[:\s]+([0-9]+)\b", command[:32768], re.I)) == {str(self.place_id)}
                and self.user32.GetForegroundWindow() == hwnd and self.window_pid(hwnd) == pid)

    # windows the user clicks to bring Studio forward: the taskbar, its thumbnails and the Windows 11 taskbar island
    TASKBAR = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "TaskListThumbnailWnd", "XamlExplorerHostIslandWindow"}
    INTENT_SECONDS = 1.0
    POLL_SECONDS = 0.05

    def user_chose(self, pid, now, clicked, switched):
        """A click on Studio or the taskbar, or Alt+Tab/Win+number, in the last second. Typing in another
        app does not count, since that is when a focus grab hurts most."""
        if clicked and now - clicked[0] <= self.INTENT_SECONDS and (clicked[1] == pid or clicked[2] in self.TASKBAR):
            return True
        return switched is not None and now - switched <= self.INTENT_SECONDS

    def watch(self, limit=90, settle=20, *, progress=None, heartbeat=None):
        minimized, kept, opened_at, next_scan = 0, 0, None, 0.0
        plugin, reused, next_beat = None, False, 0.0
        clicked = switched = chosen = None
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            time.sleep(self.POLL_SECONDS)
            now = time.monotonic()
            if heartbeat and now >= next_beat:
                next_beat = now + 0.35
                plugin = heartbeat()
                if plugin:
                    break
            if self.buttons_down():
                clicked = (now, *self.pointer_target())
            if self.switch_keys_down():
                switched = now
            hwnd = self.user32.GetForegroundWindow()
            pid = self.window_pid(hwnd) if hwnd else 0
            new = bool(pid) and pid not in self.existing and self.image(pid) == self.STUDIO
            if not new:
                chosen = None
                if hwnd:
                    self.previous = hwnd  # focus goes back to what the user is using now, not what it was at launch
                    self.previous_pid = pid
            elif hwnd != chosen and not self.user32.IsIconic(hwnd):
                if self.user_chose(pid, now, clicked, switched):
                    chosen, kept = hwnd, kept + 1
                elif self.place_window_open(pid, hwnd):
                    self.user32.ShowWindow(hwnd, 7)  # SW_SHOWMINNOACTIVE: activation falls back to the previous window
                    if (self.previous and self.user32.IsWindow(self.previous)
                            and self.window_pid(self.previous) == self.previous_pid):
                        self.user32.SetForegroundWindow(self.previous)
                    minimized += 1
                    if progress:
                        progress(minimized=minimized, place_window=opened_at is not None)
            if opened_at is None and now >= next_scan:
                next_scan = now + 1.0
                fresh = [p for p in self.studio_pids() if self.place_window_open(p)]
                if fresh:
                    reused = len(fresh) == 1 and fresh[0] in self.existing
                    opened_at = now
                    if progress:
                        progress(minimized=minimized, place_window=True, settle_seconds=settle)
            elif opened_at is not None and now - opened_at > settle:
                break
        result = {"minimized": minimized, "kept_by_user": kept, "place_window": opened_at is not None}
        if reused:
            result["opened_in_existing_process"] = True
        if plugin:
            result["plugin"] = plugin
        elif heartbeat:
            code = "opened_in_existing_process" if reused else "plugin_timeout"
            if opened_at is None:
                candidates = [titles for pid, titles, cmd in windows_studio_processes()
                              if pid not in self.existing and re.search(rf"\bplaceId[:\s]+{self.place_id}\b", cmd, re.I)]
                if any(LOGIN_TITLE.search(title) for titles in candidates for title in titles):
                    code = "needs_login"
                elif not candidates and not self.studio_pids():
                    code = "launch_failed"
                else:
                    code = "launch_unconfirmed"
            result["code"] = code
        return result


def launch_in_background(url):
    """macOS. Through the roblox-studio: URL the protocol handler activates Studio, which steals focus when
    the place loads. open -n -j -g starts a new, hidden, background instance that never comes to the front."""
    try:
        subprocess.run(["open", "-n", "-g", "-j", "-b", mac_windows.BUNDLE, "--args",
                        "-protocolString", url, "-protocolHandlerLaunch"], check=True, timeout=30)
    except subprocess.CalledProcessError as error:
        raise _StudioUnsafe("macOS could not start Roblox Studio. Check that RobloxStudio.app is installed and "
                            "opens by hand.") from error


def launch_minimized(url):
    try:
        import winreg
        command = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, r"roblox-studio\shell\open\command")
        executable = command.split('"')[1] if command.startswith('"') else command.split()[0]
        if not detached.open_window([executable, url], 7):
            info = subprocess.STARTUPINFO()
            info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            info.wShowWindow = 7
            subprocess.Popen([executable, url], startupinfo=info)
    except (OSError, IndexError):
        os.startfile(url)


def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


# By script_edits. Instance edits are on no record here: only the Team Create autosave saves them.
_SAVE_NOTES = {
    "saved": "Covers script edits sent by StudioWorkflow only: this version is newer than the last one. "
             "It says nothing of instance edits",
    "pending": "Wait for the next Team Create autosave (every few minutes) before closing Studio",
    "unsettled": "A script edit sent by StudioWorkflow is still queued or unconfirmed in the place, so no saved "
                 "version can be shown to hold it. Check changes before closing Studio",
    "none": "No script edit sent by StudioWorkflow is on record, so nothing was compared with this version. "
            "It says nothing of instance edits",
}


def _newest_version(workspace, place, timeout):
    """(version, when it was saved), from Open Cloud."""
    place_id = workspace.config["places"][place]["place_id"]
    key = packages.read_key(workspace)
    request = Request(f"{packages.ASSETS_API}/assets/{place_id}/versions?maxPageSize=1", headers={"x-api-key": key})
    listing = packages.call(request, timeout=timeout) if timeout else packages.call(request)
    versions = listing.get("assetVersions") if isinstance(listing, dict) else None
    if not isinstance(versions, list) or len(versions) != 1 or not isinstance(versions[0], dict):
        raise RuntimeError("Roblox returned no saved versions for this place")
    latest = versions[0]
    path, created = latest.get("path"), latest.get("createTime")
    if (not isinstance(path, str) or not re.fullmatch(rf"assets/{place_id}/versions/[1-9][0-9]{{0,19}}", path)
            or not isinstance(created, str) or not re.search(r"(?:Z|[+-]\d\d:\d\d)$", created)):
        raise RuntimeError("Cannot verify the Roblox place version or its timestamp")
    version, saved_at = int(path.rsplit("/", 1)[-1]), parse_time(created)
    known = observer_save.known_version(workspace, place)
    if known and known["version"] > version:  # A list can be behind for a moment.
        return known["version"], known["saved_at"]
    observer_save.remember_version(workspace, place, version, saved_at)
    return version, saved_at


def save_status(workspace, place, *, proof=False, timeout=None, account=False):
    """`account` reads with the account of Roblox Studio when the workspace has no Open Cloud key."""
    if account and not workspace.config.get("package_api_key_file"):
        newest = observer_save.newest_saved(workspace, place, timeout or observer_save.LIST_SECONDS)
        version, saved_at = newest.number, newest.earliest
    else:
        version, saved_at = _newest_version(workspace, place, timeout)
    with workspace.connect() as connection:
        row = connection.execute(
            "SELECT (SELECT max(completed_at) FROM operations WHERE place=:place AND state='applied') AS at,"
            " EXISTS(SELECT 1 FROM operations WHERE place=:place AND state IN ('queued','delivered','uncertain'))"
            " AS unsettled", {"place": place}).fetchone()
    last_edit = row["at"] if row and row["at"] else None
    safe = last_edit is None or saved_at > last_edit
    # safe_to_close is the timing check alone, true even with nothing to compare. script_edits names its basis.
    if row and row["unsettled"]:
        edits = "unsettled"
    elif last_edit is None:
        edits = "none"
    else:
        edits = "saved" if safe else "pending"
    return {"place": place, "latest_version": version,
            **({"created_at": saved_at, "last_edit_at": last_edit} if proof else {}),
            "saved_seconds_ago": round(time.time() - saved_at), "last_script_edit_seconds_ago":
            round(time.time() - last_edit) if last_edit else None,
            "safe_to_close": safe, "script_edits": edits, "note": _SAVE_NOTES[edits]}


def latest_saved_version(key, place_id, published=False, *, proof_reader=None):
    if proof_reader is not None:
        if published:
            raise ValueError("Content inspection expects a saved version")
        listing = proof_reader.metadata(Request(f"{packages.ASSETS_API}/assets/{place_id}/versions?maxPageSize=1",
                                                headers={"x-api-key": key}))
        versions = listing.get("assetVersions")
        if not isinstance(versions, list) or len(versions) != 1 or not isinstance(versions[0], dict):
            raise ValueError("No unique latest version")
        path = versions[0].get("path")
        if not isinstance(path, str) or not re.fullmatch(rf"assets/{place_id}/versions/[1-9][0-9]{{0,15}}", path):
            raise ValueError("Saved version identity mismatch")
        return int(path.rsplit("/", 1)[1])
    params = {"maxPageSize": 50}
    seen = set()
    while True:
        listing = packages.call(Request(f"{packages.ASSETS_API}/assets/{place_id}/versions?{urlencode(params)}",
                                        headers={"x-api-key": key}))
        for version in listing.get("assetVersions") or []:
            if not published or version.get("published"):
                return int(version["path"].rsplit("/", 1)[-1])
        token = listing.get("nextPageToken")
        if not token:
            return None if published else 0
        if token in seen:
            raise RuntimeError("Roblox returned a repeated asset version page token")
        seen.add(token)
        params["pageToken"] = token


def window_title(key, place_id, universe=None, *, timeout=None):
    universe = universe or universe_of(place_id)
    request = Request(f"https://apis.roblox.com/cloud/v2/universes/{universe}/places/{place_id}",
                      headers={"x-api-key": key})
    info = packages.call(request, timeout=timeout) if timeout else packages.call(request)
    if (not isinstance(info, dict) or not isinstance(info.get("displayName"), str)
            or not info["displayName"].strip() or not info["displayName"].isprintable()):
        raise RuntimeError("Invalid Roblox place title")
    return f"{info['displayName']} - Roblox Studio", universe


def studio_mcp_command():
    """Use only the installed Studio launcher or app bundle."""
    if sys.platform == "darwin":
        for base in ("/Applications", posixpath.expanduser("~/Applications")):
            if not posixpath.isabs(base):
                continue
            app = posixpath.join(posixpath.realpath(base), "RobloxStudio.app")
            launcher = posixpath.join(app, "Contents", "MacOS", "StudioMCP")
            if (os.path.isfile(launcher) and os.access(launcher, os.X_OK)
                    and posixpath.realpath(launcher).startswith(app + "/")):
                return [launcher]
    elif sys.platform == "win32":
        from .installation import local_app_data
        system = os.environ.get("SystemRoot", "")
        if not ntpath.isabs(system) or not ntpath.splitdrive(system)[0]:
            return None
        for base in (str(local_app_data() or ""), os.environ.get("LOCALAPPDATA", "")):
            launcher = ntpath.join(base, "Roblox", "mcp.bat")
            if ntpath.isabs(base) and ntpath.splitdrive(base)[0] and os.path.isfile(launcher):
                return [ntpath.join(system, "System32", "cmd.exe"), "/d", "/c", launcher]
    return None


class StudioMCPError(RuntimeError):
    """An explicit JSON-RPC or tool error from Studio."""


def _cancel_windows_io(thread):
    """A launcher can exit while a descendant still has a pipe open."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.CancelSynchronousIo.argtypes = kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenThread(1, False, thread.native_id)
    if handle:
        try:
            if thread.is_alive():
                kernel.CancelSynchronousIo(handle)
        finally:
            kernel.CloseHandle(handle)


def _validate_mcp_result(method, result):
    if not isinstance(result, dict):
        raise RuntimeError(f"Invalid StudioMCP result for {method}")
    if method == "initialize" and not isinstance(result.get("protocolVersion"), str):
        raise RuntimeError("Invalid StudioMCP initialize response")
    if method == "tools/list":
        tools = result.get("tools")
        if not isinstance(tools, list) or not all(isinstance(tool, dict) and isinstance(tool.get("name"), str)
                                                  and isinstance(tool.get("inputSchema", {}), dict) for tool in tools):
            raise RuntimeError("Invalid StudioMCP tools list")
    if method == "tools/call":
        content = result.get("content", [])
        if not isinstance(content, list) or not all(isinstance(part, dict) and
                (part.get("type") != "text" or isinstance(part.get("text"), str)) for part in content):
            raise RuntimeError("Invalid StudioMCP tool content")
        if not isinstance(result.get("isError", False), bool):
            raise RuntimeError("Invalid StudioMCP tool error flag")


_state_fields = studio_session.state_fields
_ENVELOPE_KEYS = frozenset(("content", "isError", "structuredContent", "_meta"))
_STATE_READS = {"get_studio_state", "list_roblox_studios"}


def state_error(text):
    """Studio may put arbitrary script content in an error, even on a read."""
    if text in ("Studio is busy", "Studio is not ready", "Studio is not responding", "not ready"):
        return text
    return "Studio state unavailable. Check the selected Studio and its dialogs."


def _reply_shape(text):
    """Describes a reply without quoting it: script source and paths can be in there."""
    if not text.strip():
        return "empty reply"
    return f"text, {len(text)} characters on {len(text.splitlines())} lines"


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate StudioMCP field")
    return data


def _invalid_number(_):
    raise ValueError("Invalid StudioMCP number")


_MCP_JSON = _json.JSONDecoder(object_pairs_hook=_unique_fields, parse_constant=_invalid_number)


def tool_value(name, result, *, tolerant=False):
    """One object from a tools/call result: structured content, JSON text, a result nested in the text,
    or the bulleted get_studio_state text. Anything else is refused without quoting the reply."""
    value, nested = result, False
    for _ in range(6):  # the result, its text, one nested result and that result's text, with room for a wrapper
        if isinstance(value, dict):
            if not nested or (isinstance(value.get("content"), list) and value.keys() <= _ENVELOPE_KEYS):
                _validate_mcp_result("tools/call", value)
                text = "".join(part["text"] for part in value.get("content", []) if part.get("type") == "text")
                if value.get("isError"):
                    detail = state_error(text) if name in _STATE_READS else text[:300]
                    raise StudioMCPError(f"StudioMCP {name}: {detail}")
                structured = value.get("structuredContent")
                value, nested = (structured if isinstance(structured, dict) else text), True
                continue
            if value.keys() == {"result"} and isinstance(value["result"], (str, dict)):
                # MCP servers wrap a tool that returns text in an object with this one key.
                value = value["result"]
                continue
            return studio_session.read_state(value) if tolerant and name == "get_studio_state" else value
        try:
            parsed = _MCP_JSON.decode(value)
        except (ValueError, RecursionError) as error:
            if name != "get_studio_state":
                raise RuntimeError(f"Invalid StudioMCP tool JSON for {name} ({_reply_shape(value)})") from error
            if tolerant:
                return studio_session.read_state(value)
            try:
                return _state_fields(value)
            except ValueError as reason:
                raise RuntimeError(
                    f"Cannot read get_studio_state ({reason}; {_reply_shape(value)}). Expected JSON or its "
                    "\"Current Studio Mode\" and \"Available DataModels\" lines. The Studio state was not "
                    "verified.") from None
        if not isinstance(parsed, (dict, str)):
            if tolerant and name == "get_studio_state":
                return studio_session.read_state({"state": parsed})
            raise RuntimeError(f"Expected a StudioMCP object for {name}")
        value = parsed
    raise RuntimeError(f"Invalid StudioMCP tool JSON for {name} (nested too deeply)")


class StudioMCP:
    MAX_LINE = 2 * 1024 * 1024
    MAX_QUEUE = 64
    MAX_BYTES = 8 * 1024 * 1024
    MAX_LINES = 1024
    CLOSE_WAIT = 0.3

    def __init__(self, command, timeout=120):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("StudioMCP needs a positive finite timeout")
        self.timeout = timeout
        self.lines = deque()
        self.queued_bytes = 0
        self.ready = threading.Condition()
        self.failure = None
        self.closed = False
        self.next_id = 0
        self.writer = None
        self.reader = threading.Thread(target=self.read_lines, name="StudioMCP stdout", daemon=True)
        cwd = None
        if sys.platform == "win32" and ntpath.basename(command[-1]).lower() == "mcp.bat":
            # Do not interpolate a user profile path into cmd syntax.
            cwd = ntpath.dirname(command[-1])
            command = [*command[:-1], r".\mcp.bat"]
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=cwd,
                                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            self.reader.start()
        except BaseException:
            self.close()
            raise

    def read_lines(self):
        reason = None
        try:
            while not self.closed:
                line = self.process.stdout.readline(self.MAX_LINE + 1)
                if not line:
                    break
                if len(line) > self.MAX_LINE or not line.endswith(b"\n"):
                    reason = "StudioMCP line too long or truncated"
                    break
                with self.ready:
                    if self.closed:
                        break
                    if len(self.lines) >= self.MAX_QUEUE or self.queued_bytes + len(line) > self.MAX_BYTES:
                        reason = "StudioMCP response queue limit exceeded"
                        break
                    self.lines.append(line)
                    self.queued_bytes += len(line)
                    self.ready.notify()
        except (OSError, ValueError):
            reason = "StudioMCP stdout read failed"
        finally:
            with self.ready:
                if reason:
                    self.lines.clear()
                    self.queued_bytes = 0
                self.failure = reason or "StudioMCP exited (EOF)"
                self.ready.notify_all()
            with suppress(OSError):
                self.process.stdout.close()

    def _remaining(self, deadline, method):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"StudioMCP did not answer {method} in {self.timeout}s")
        return remaining

    def send(self, message, deadline):
        if self.closed:
            raise RuntimeError("StudioMCP is closed")
        data = (_json.dumps({"jsonrpc": "2.0", **message}, allow_nan=False) + "\n").encode("utf-8")
        if len(data) > self.MAX_LINE:
            raise ValueError("StudioMCP request too long")
        errors = []

        def write():
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                errors.append(error)
            finally:
                if self.closed:
                    with suppress(OSError):
                        self.process.stdin.close()

        # A launcher that never reads stdin can fill a pipe before any reply is awaited.
        method = message["method"]
        self._remaining(deadline, method)
        self.writer = threading.Thread(target=write, name="StudioMCP stdin", daemon=True)
        self.writer.start()
        self.writer.join(self._remaining(deadline, method))
        if self.writer.is_alive():
            raise TimeoutError(f"StudioMCP timed out sending {method}")
        if errors:
            raise RuntimeError(f"StudioMCP failed to send {method}") from errors[0]

    def request(self, method, params):
        deadline = time.monotonic() + self.timeout
        if hasattr(self, "deadline"):
            deadline = min(deadline, self.deadline)
        self.next_id += 1
        try:
            with self.ready:
                if self.failure and not self.lines:
                    raise RuntimeError(self.failure)
            self.send({"id": self.next_id, "method": method, "params": params}, deadline)
            total = 0
            for _ in range(self.MAX_LINES):
                with self.ready:
                    while not self.lines and not self.failure and not self.closed:
                        self.ready.wait(self._remaining(deadline, method))
                    self._remaining(deadline, method)
                    if not self.lines:
                        raise RuntimeError(self.failure or "StudioMCP is closed")
                    line = self.lines.popleft()
                    self.queued_bytes -= len(line)
                total += len(line)
                if total > self.MAX_BYTES:
                    raise RuntimeError("StudioMCP request response byte limit exceeded")
                try:
                    message = _MCP_JSON.decode(line.decode("utf-8"))
                except (ValueError, RecursionError) as error:
                    raise RuntimeError("StudioMCP sent invalid JSON") from error
                self._remaining(deadline, method)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise RuntimeError("Invalid StudioMCP JSON-RPC message")
                if "method" in message:
                    if not isinstance(message["method"], str) or "result" in message or "error" in message:
                        raise RuntimeError("Invalid StudioMCP notification")
                    continue
                if "id" not in message or ("error" in message) == ("result" in message):
                    raise RuntimeError("Invalid StudioMCP response")
                if type(message["id"]) is not int or message["id"] != self.next_id:
                    continue
                state_read = method == "tools/call" and isinstance(params, dict) and params.get("name") in _STATE_READS
                if "error" in message:
                    error = message["error"]
                    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
                        raise RuntimeError("Invalid StudioMCP error")
                    code = f" ({error['code']})" if type(error.get("code")) is int else ""
                    diagnostic = state_read or method in ("initialize", "tools/list")
                    detail = state_error(error["message"]) if diagnostic else error["message"][:500]
                    raise StudioMCPError(f"StudioMCP {method}{code}: {detail}")
                result = message["result"]
                _validate_mcp_result(method, result)
                self._remaining(deadline, method)
                if state_read and result.get("isError"):
                    # Native studio_call also consumes the transport envelope directly.
                    text = "".join(p["text"] for p in result.get("content", []) if p.get("type") == "text")
                    return {"isError": True, "content": [{"type": "text", "text": state_error(text)}]}
                return result
            raise RuntimeError("StudioMCP response line limit exceeded")
        except StudioMCPError:
            raise
        except BaseException:
            self.close()
            raise

    def call_tool(self, name, arguments):
        return tool_value(name, self.request("tools/call", {"name": name, "arguments": arguments}))

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        try:
            self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "studioworkflow", "version": "1"}})
            self.send({"method": "notifications/initialized"}, deadline)
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        with self.ready:
            if self.closed:
                return
            self.closed = True
            self.lines.clear()
            self.queued_bytes = 0
            self.ready.notify_all()
        writing = self.writer and self.writer.is_alive()
        if not writing:
            with suppress(OSError):
                self.process.stdin.close()
        # Give the batch launcher and proxy time to observe EOF. Signal only our Popen child.
        for action in (None, self.process.terminate, self.process.kill):
            if action:
                with suppress(OSError):
                    action()
            try:
                self.process.wait(timeout=self.CLOSE_WAIT)
                break
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                break
        for thread in (self.writer, self.reader):
            if thread and thread.ident is not None:
                if os.name == "nt" and thread.is_alive():
                    with suppress(OSError, AttributeError):
                        _cancel_windows_io(thread)
                thread.join(self.CLOSE_WAIT)
        if writing and not self.writer.is_alive():
            with suppress(OSError):
                self.process.stdin.close()
        if not self.reader.is_alive():
            with suppress(OSError):
                self.process.stdout.close()

    def __exit__(self, *_):
        self.close()


MCP_STATES = {"Saved": "saved", "NotNeeded": "nothing_new", "NeedsUserAction": "needs_user_action",
              "Busy": "busy", "Failed": "failed"}


class _StudioUnsafe(Exception):
    """A session, window or process cannot be positively identified."""


class _StudioBlocked(_StudioUnsafe):
    def __init__(self, message, state="needs_user_action"):
        super().__init__(message)
        self.state = state


_CHECK_PLAY = "Cannot verify that Play has stopped. Check Studio and return to Edit before saving or closing."
_CHANGED = "Studio session changed. Verify the place and window before retrying."
_FIRST_SAVE = "Cannot identify a saved cloud place. Save new places manually first and check the open sessions."


def _cloud_id(value):
    if type(value) in (str, int) and re.fullmatch("[0-9]+", str(value)):
        digits = str(value).lstrip("0")
        if digits:
            return digits
    raise _StudioBlocked(_FIRST_SAVE)


def _complete_listing(reply):
    return (isinstance(reply, dict) and not reply.get("nextCursor") and not reply.get("error")
            and reply.get("isError", False) is False and reply.get("ok", True) is True
            and reply.get("success", True) is True)


def _check_row(row, repeated):
    key = row.get("id")
    if not isinstance(key, str) or not key or key.strip() != key or not key.isprintable() or repeated:
        raise _StudioBlocked("Cannot identify one Studio session for this place")
    if "placeId" in row and row.get("state") == "Place is not open":
        raise _StudioBlocked(_CHANGED)
    try:
        studio_session.check_identity(row, row, _cloud_id)
    except ValueError as error:
        raise _StudioBlocked(str(error)) from error


def _studio_rows(mcp, place_id=None):
    """With place_id, a session that cannot be read is left out once this place is identified without it:
    another game loading, a start page or a local file. Every session that names this place must be sound."""
    reply = mcp.call_tool("list_roblox_studios", {})
    rows = reply.get("studios") if _complete_listing(reply) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) and row for row in rows):
        raise _StudioBlocked("Invalid StudioMCP session list", "failed")
    keys = [row.get("id") for row in rows]
    known, unread = [], None
    for row in rows:
        try:
            # A repeated ID can belong to this place, whatever else the row says.
            _check_row(row, keys.count(row.get("id")) > 1)
            if place_id is not None and "placeId" not in row and not studio_session.start_page(row):
                raise _StudioBlocked(_FIRST_SAVE)
        except _StudioBlocked as error:
            if place_id is None or keys.count(row.get("id")) > 1 or str(row.get("placeId")).lstrip("0") == place_id:
                raise
            unread = unread or error
        else:
            known.append(row)
    if unread and not any(_names_place(row, place_id) for row in known):
        raise unread
    return known


def _names_place(row, place_id):
    return not studio_session.start_page(row) and "placeId" in row and _cloud_id(row["placeId"]) == place_id


class _StudioAccess:
    """Pin one MCP session for the operation, including a save before a native close."""

    def __init__(self, mcp, place_id):
        self.mcp = mcp
        self.place_id = _cloud_id(place_id)
        self.studio_id = None
        self.identity = None
        catalog = mcp.request("tools/list", {})
        _validate_mcp_result("tools/list", catalog)
        tools = catalog["tools"]
        self.tools = {tool["name"]: tool for tool in tools}
        if len(self.tools) != len(tools) or "list_roblox_studios" not in self.tools or not _complete_listing(catalog):
            raise _StudioBlocked("Cannot verify the StudioMCP tool list. Check Studio before retrying.")
        for name in ("list_roblox_studios", "get_studio_state"):
            if name in self.tools:
                studio_session.policy(self.tools[name])
        studio_session.validate(self.tools["list_roblox_studios"], {})
        for name in ("get_studio_state", "save_place"):
            if name in self.tools and "studio_id" not in studio_session.schema(self.tools[name])[0]:
                raise _StudioBlocked("StudioMCP cannot target this window explicitly. Check Studio.")

    def select(self):
        matches = [row for row in _studio_rows(self.mcp, self.place_id) if _names_place(row, self.place_id)]
        if not matches and self.studio_id is None:
            raise _StudioBlocked("The configured place is not open.", "not_open")
        if len(matches) != 1:
            raise _StudioBlocked("Cannot identify one Studio session for this place")
        row = matches[0]
        if self.studio_id is not None and row["id"] != self.studio_id:
            raise _StudioBlocked(_CHANGED)
        self.studio_id = row["id"]
        if row.get("responsive", True) is not True:
            raise _StudioBlocked("The selected Studio is not responding.", "busy")
        # The second listing can report different memory usage even in the same Edit session.
        return {k: v for k, v in studio_session.session_fields(row).items()
                if studio_session.normalized(k) not in ("servermemoryusage", "clientmemoryusage")}

    def bind(self, row, state):
        state = studio_session.session_fields(state)
        identity = {key: row.get(key, state.get(key)) for key in ("name", "universeId", "pid")
                    if key in row or key in state}
        if "name" in identity and (not isinstance(identity["name"], str) or not identity["name"].strip()):
            raise _StudioBlocked(_FIRST_SAVE)
        if "name" in identity:
            identity["name"] = studio_session.window_name(identity["name"], self.place_id)
        if self.identity is not None and self.identity != identity:
            raise _StudioBlocked(_CHANGED)
        self.identity = identity

    def check_window(self, window):
        name, pid = self.identity.get("name"), self.identity.get("pid")
        if ((pid is not None and window.pid != pid)
                or (name and window.title != f"{name} - Roblox Studio")):
            raise _StudioBlocked(_CHANGED)

    def verify(self, *, before_save=None):
        row = self.select()
        if row.get("datamodel_type") in ("Server", "Client") or row.get("mode") == "Play":
            raise _StudioBlocked(_CHECK_PLAY, "busy")
        probe = "get_studio_state" in self.tools
        if probe:
            args = {"studio_id": row["id"]}
            studio_session.validate(self.tools["get_studio_state"], args)
            state = self.mcp.call_tool("get_studio_state", args)
            studio_session.check_identity(state, row, _cloud_id)
        else:
            # Older catalogs can report the actual session mode in the listing alone.
            state = row
            if row.get("mode") != "Edit":
                raise _StudioBlocked(_CHECK_PLAY)
        try:
            playing, models = studio_session.play_state(row if probe else {}, state, requested="Edit")
        except ValueError as error:
            raise _StudioBlocked(_CHECK_PLAY) from error
        if playing:
            raise _StudioBlocked(_CHECK_PLAY, "busy")
        if probe and models != {"Edit"}:
            raise _StudioBlocked(_CHECK_PLAY)
        self.bind(row, state)
        if before_save and "save_place" in self.tools:
            try:
                before_save()
            except _INSPECTION_ERRORS as error:
                raise _StudioUnsafe(_INSPECTION_NOTE) from error
        # A place can close or its ID can change during the state or window checks.
        if self.select() != row:
            raise _StudioBlocked(_CHANGED)
        return {**row, **self.identity}


def _studio_access(stack, place_id, workspace=None, place=None, *, deadline=None):
    place_id = _cloud_id(place_id)
    proxy = studio_lifecycle.existing_proxy(workspace, place) if workspace is not None else None
    if proxy is not None:
        stack.callback(setattr, proxy, "timeout", proxy.timeout)
        proxy.timeout = min(proxy.timeout, MCP_TIMEOUT_SECONDS)
        if hasattr(proxy, "deadline"):
            stack.callback(setattr, proxy, "deadline", proxy.deadline)
            proxy.deadline = min(proxy.deadline, time.monotonic() + 40)
        else:
            stack.callback(delattr, proxy, "deadline")
            proxy.deadline = time.monotonic() + 40
        return _StudioAccess(proxy, place_id)
    command = studio_mcp_command()
    if command is None:
        return None
    deadline = deadline or time.monotonic() + 40
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("StudioMCP request budget expired")
    client = stack.enter_context(StudioMCP(command, timeout=min(MCP_TIMEOUT_SECONDS, remaining)))
    client.deadline = deadline
    return _StudioAccess(client, place_id)


def mcp_save(place, place_id, notes=None, *, progress=None, before_save=None, _access=None):
    """Return None only for a missing launcher or absent save capability."""
    result = {"place": place, "via": "studio-mcp"}
    attempted = received = False
    try:
        with ExitStack() as stack:
            access = _access or _studio_access(stack, place_id)
            if access is None:
                return None
            if progress:
                progress("locating_studio", via="studio-mcp")
            row = access.verify(before_save=before_save)
            if "save_place" not in access.tools:
                return None
            arguments = {"studio_id": row["id"]} | ({"notes": notes} if notes else {})
            studio_session.validate(access.tools["save_place"], arguments)
            if progress:
                progress("saving", via="studio-mcp")
            attempted = True
            saved = access.mcp.call_tool("save_place", arguments)
            received = True
        status = saved.get("status") if isinstance(saved, dict) else None
        if not isinstance(status, str) or status not in MCP_STATES:
            raise RuntimeError("Unrecognized StudioMCP save response")
        if status in ("Saved", "NotNeeded"):
            studio_session.check_identity(saved, row, _cloud_id)
            if (saved.get("receipt_confirmed", True) is not True or saved.get("unconfirmed_receipt", False) is not False
                    or saved.get("safe_to_close", True) is not True or saved.get("proof")
                    or saved.get("via", "studio-mcp") != "studio-mcp"):
                raise RuntimeError("Unconfirmed Studio save receipt")
            if saved.get("version") is not None and (type(saved["version"]) is not int or saved["version"] <= 0):
                raise RuntimeError("Invalid Studio save version")
            if status == "Saved" and saved.get("version") is None:
                received = False
                raise RuntimeError("Missing Studio save version")
    except (_StudioBlocked, OSError, RuntimeError, ValueError) as error:
        if not attempted:
            return {**result, "state": error.state if isinstance(error, _StudioBlocked) else "needs_user_action",
                    **_problem(error, "locating_studio_mcp")}
        if isinstance(error, StudioMCPError):
            return {**result, "state": "failed", "message": "Studio rejected the save.", "code": "save_failed",
                    "action": "Inspect Studio and its dialogs.", "phase": "saving", "retryable": False}
        return {**result, "state": "unconfirmed", "message": "Studio did not provide a verified save receipt.",
                "code": "invalid_save_receipt" if received else "save_unconfirmed", "phase": "saving",
                "action": observer_save.SETTLE, "retryable": False,
                "note": "Studio may have saved. No second save was sent."}
    result["state"] = MCP_STATES[status]
    if status not in ("Saved", "NotNeeded"):
        result.update(code="save_" + result["state"], action="Check the selected Studio and its dialogs.",
                      retryable=status == "Busy", phase="saving")
    for field in ("version", "message", "notesSaved", "notesError"):
        if saved.get(field) is not None:
            result[field] = saved[field]
    return result


def _baseline(workspace, place, access, selection):
    if ("save_place" not in access.tools or not workspace.config.get("package_api_key_file")
            or not callable(getattr(workspace, "connect", None))):
        return None
    try:
        original = selection.session if selection else _session(workspace, place)
        _require_session(workspace, place, original)
        if not original.operations[1]:
            return None
        status = selection.baseline if selection else None
        if status is None:
            status = save_status(workspace, place, proof=True, timeout=5)
        if status["last_edit_at"] == original.operations[1] and status["script_edits"] != "unsettled":
            return original, status
    except (_StudioUnsafe, *_INSPECTION_ERRORS):
        # The API key is optional for a direct Studio receipt.
        return None


def resolve_save(workspace, place, *, progress=None):
    with Progress("studio-resolve-save", place, progress) as report:
        try:
            result = observer_save.resolve(workspace, place, report, _observer_started)
        except studio_lifecycle.Busy as error:
            result = {"place": place, "state": "busy", "ok": False, "code": "studio_busy", "message": str(error),
                      "lifecycle": error.status}
        report.update(result["state"])
        return result


def _lost_save_route(workspace, place):
    if not hasattr(workspace, "database"):
        return None
    try:
        # The active lifecycle operation pins the Edit inventory across read-only probes.
        observer_save.require_studio_route(workspace, place)
    except (_StudioUnsafe, *_INSPECTION_ERRORS, AttributeError, IndexError, TypeError):
        return {"place": place, "via": "studio-mcp", "state": "unconfirmed", "code": "save_unconfirmed",
                "receipt_confirmed": False, "safe_to_close": False, "retryable": False, "action": observer_save.SETTLE,
                "note": "Cannot verify the original Edit session. Do not repeat the save or close Studio."}
    return None


def _confirm_save(workspace, place, result, proof, sent, access, selection, wait, advance):
    original, before = proof
    if result["state"] in ("saved", "nothing_new"):
        version = result.get("version")
        try:
            _require_session(workspace, place, original)
            minimum = before["latest_version"] + (1 if result["state"] == "saved" else 0)
            if ((result["state"] == "saved" and version is None)
                    or version is not None and (type(version) is not int or version < minimum)):
                raise _StudioUnsafe("Inconsistent save version.")
        except (_StudioUnsafe, *_INSPECTION_ERRORS):
            result = {"place": place, "state": "unconfirmed", "via": "studio-mcp", "code": "invalid_save_receipt",
                      "message": "Cannot verify the receipt against the original session and version.",
                      "phase": "saving", "retryable": False, "action": observer_save.SETTLE}
        return _lost_save_route(workspace, place) or result
    if (result.get("code") != "save_unconfirmed" or before["script_edits"] != "pending"
            or before["created_at"] > sent or before["last_edit_at"] > sent):
        return result
    deadline = time.monotonic() + min(wait, 18)
    budget = getattr(access.mcp, "deadline", None)
    if type(budget) in (float, int):
        deadline = min(deadline, budget)
        access.mcp.deadline = deadline
    try:
        advance("confirming_saved_version")
        for delay in (0, 0.6, 1.2, 2, 3, 4, 5):
            if time.monotonic() + delay >= deadline:
                break
            if delay:
                time.sleep(delay)
            if lost := _lost_save_route(workspace, place):
                return lost
            remaining = deadline - time.monotonic()
            if remaining < 0.1:
                break
            after = save_status(workspace, place, proof=True, timeout=min(4, remaining))
            if lost := _lost_save_route(workspace, place):
                return lost
            if (after["last_edit_at"] != before["last_edit_at"] or after["script_edits"] == "unsettled"
                    or type(after["latest_version"]) is not int):
                break
            if after["latest_version"] == before["latest_version"]:
                if after["created_at"] != before["created_at"] or after["script_edits"] != "pending":
                    break
                continue
            if (after["latest_version"] != before["latest_version"] + 1
                    or after["script_edits"] != "saved" or after["safe_to_close"] is not True
                    or not sent < after["created_at"] <= time.time() or time.monotonic() > deadline):
                break
            if getattr(access.mcp, "closed", False) is True:
                # A transport timeout closes the proxy. Reconnect for reads only, pinned to the original session.
                if selection:
                    break
                with ExitStack() as stack:
                    probe = _studio_access(stack, access.place_id, deadline=deadline)
                    if probe is None:
                        break
                    probe.studio_id, probe.identity = access.studio_id, access.identity
                    probe.verify()
            else:
                access.verify()
            if selection:
                selection.verify(workspace, place)
            else:
                _require_session(workspace, place, original)
                if lost := _lost_save_route(workspace, place):
                    return lost
                remaining = deadline - time.monotonic()
                if remaining < 0.1:
                    break
                latest = save_status(workspace, place, proof=True, timeout=min(4, remaining))
                if (latest["safe_to_close"] is not True or type(latest["latest_version"]) is not int
                        or any(latest[k] != after[k] for k in
                               ("latest_version", "last_edit_at", "created_at", "script_edits"))):
                    break
                _require_session(workspace, place, original)
            if lost := _lost_save_route(workspace, place):
                return lost
            if time.monotonic() > deadline:
                break
            evidence = {"previous_version": before["latest_version"], "receipt_confirmed": False,
                        "proof": "cloud_version_after_script_edit", "safe_to_close": False, "retryable": False,
                        "note": "A newer cloud version follows the script edits. The writer, notes, instance changes "
                                "and exact contents are unverified. No second save was sent. Do not close on this basis."}
            if selection:
                return {**result, **evidence, "observed_version": after["latest_version"]}
            return {"place": place, "state": "saved", "via": "studio-mcp", "version": after["latest_version"],
                    **evidence}
    except (_StudioUnsafe, *_INSPECTION_ERRORS) as error:
        issue = _problem(error, "confirming_saved_version")
        result = {**result, "phase": issue["phase"], "proof_error": issue["code"]}
    return _lost_save_route(workspace, place) or result


def _observer_started(record, port):
    pid = record["pid"]
    if os.name == "nt":
        image = "studioworkflow-tc.exe"
        if str(record.get("exe")).lower() != image or bridge_ports._owner(port).get("pid") != pid:
            return None
        try:
            with _windows_process(pid, image) as ticks:
                return ticks / 1e7 - 11644473600
        except _StudioUnsafe:
            return None
    if sys.platform in ("darwin", "linux"):
        if sys.platform == "darwin":
            from .mac_process import process_identity
        else:
            from .linux import process_identity
        name, created = process_identity(pid) or (None, None)
        if name == record.get("exe") == "studioworkflow-tc" and bridge_ports._owner(port).get("pid") == pid:
            return created
    return None


@_serialized("save")
def save_place(workspace, place, wait=90, notes=None, *, progress=None, _selection=None, autosave_wait=None,
               calls=None):
    """Never publishes. An active Team Create observer owns its own save, with no Studio fallback.

    A Studio in Edit with save_place is asked once. A missing receipt permits only read-only
    version checks. `wait` bounds the Mac menu save and never makes a
    standalone save wait for an autosave. `autosave_wait` is how many seconds to block when only the Team
    Create autosave can save. Without it the saved version is read once; a close, which passes its
    selection, blocks max(wait, 300) s. That fallback writes nothing and compares script edits sent from
    here only: saved when a saved version follows the last one, waiting_for_autosave (not_saved after a
    block) while one is newer or unsettled, unverified when none is on record. It never covers instance
    changes."""
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("Studio save needs a finite, non-negative wait")
    if autosave_wait is not None and (not math.isfinite(autosave_wait) or autosave_wait < 0):
        raise ValueError("Studio save needs a finite, non-negative autosave wait")
    with Progress("studio-save", place, progress) as report, ExitStack() as stack:
        place_id = workspace.config["places"][place]["place_id"]
        if _selection is None and hasattr(workspace, "database"):
            result = observer_save.try_save(workspace, place, notes, report, _observer_started, calls)
            if result is not None:
                with suppress(OSError, ValueError):
                    report.update(result["state"], via=observer_save.VIA)
                return result
        studio_lifecycle.phase(workspace, place, "connecting_studio_mcp")
        report.update("connecting_studio_mcp")
        try:
            access = _selection.access if _selection else _studio_access(stack, place_id, workspace, place)
        except (_StudioBlocked, *_INSPECTION_ERRORS) as error:
            report.update("needs_user_action")
            return {"place": place, "via": "studio-mcp", "state": "needs_user_action",
                    **_problem(error, "connecting_studio_mcp")}
        saved = None
        if access is not None:
            proof = _baseline(workspace, place, access, _selection) if wait else None
            def guard():
                if _selection:
                    _selection.verify(workspace, place)
                elif proof:
                    _require_session(workspace, place, proof[0])
                if hasattr(workspace, "database"):
                    observer_save.require_studio_route(workspace, place)
                if calls and calls.gave_up():
                    raise _StudioUnsafe("Save cancelled.")
            sent = None

            def advance(phase, **fields):
                nonlocal sent
                if phase == "saving" and hasattr(workspace, "database"):
                    observer_save.require_studio_route(workspace, place)
                studio_lifecycle.phase(workspace, place, phase, **(
                    {"scripts": observer_save.asked_scripts(workspace, place)} if phase == "saving" else {}))
                report.update(phase, **fields)
                if phase == "saving":
                    sent = time.time()

            try:
                saved = mcp_save(place, place_id, notes, progress=advance, before_save=guard, _access=access)
                if sent is not None or (saved and saved.get("state") in ("saved", "nothing_new", "unconfirmed")):
                    if lost := _lost_save_route(workspace, place):
                        return lost
            except _StudioUnsafe as error:
                if _selection:
                    raise
                saved = {"place": place, "state": "needs_user_action", "via": "studio-mcp",
                         **_problem(error, "locating_studio")}
            if saved and proof and sent is not None:
                saved = _confirm_save(workspace, place, saved, proof, sent, access, _selection, wait, advance)
        if saved is not None:
            report.update(saved["state"])
            return saved
        if platform.system() != "Darwin":
            # Waiting for a Team Create version is read-only. It never authorizes a close by itself.
            fallback = "StudioMCP not found" if access is None else "StudioMCP has no save_place tool"
            block = (max(wait, 300) if _selection else 0) if autosave_wait is None else autosave_wait
            if block:
                studio_lifecycle.phase(workspace, place, "waiting_for_autosave")
                report.update("waiting_for_autosave", timeout_seconds=block)
            else:
                report.update("checking_saved_version")
            try:
                result = {**wait_for_autosave(workspace, place, block), "via": "autosave"}
            except (APIKeyError, CloudError, sqlite3.Error, OSError) as error:
                return {"place": place, "via": "autosave", "state": "unverified",
                        **_problem(error, "checking_saved_version")}
            status = result.get("save_status") or {}
            if result["state"] == "saved":
                note = (". Waited for the Team Create autosave instead." if block else
                        ", so this call saved nothing: the saved version already follows the last script edit "
                        "sent from here. It says nothing of instance changes.")
            elif result["state"] == "unverified":
                note = (", so this call saved nothing. No script edit sent from here is on record, so the saved "
                        "version proves nothing: instance changes are on no record here and only the Team Create "
                        "autosave saves them.")
            else:
                # Nothing was written. The version listed is only the latest one seen, so it is not reported as saved.
                result.pop("version", None)
                if block:
                    note = ". Waited for the Team Create autosave instead."
                else:
                    result["state"] = "waiting_for_autosave"
                    note = (", so this call saved nothing and did not wait. Team Create saves the place by itself "
                            "every few minutes: check with studio-saved before closing or publishing.")
                if status.get("script_edits") == "unsettled":
                    note += (" A script edit sent from here is still queued or unconfirmed in the place: check "
                             "changes first.")
                elif type(status.get("latest_version")) is int:
                    note += (f" Version {status['latest_version']} is only the latest one seen: it does not "
                             "follow the last script edit sent from here.")
            result["note"] = fallback + note
        elif access is None:
            result = {"place": place, "state": "needs_user_action", "message": _CHECK_PLAY}
        else:
            result = _mac_save(workspace, place, place_id, wait, _selection, report, access)
            if _selection is None and result["state"] == "saved":
                result["receipt_confirmed"] = False  # a newer version proves the time, not what wrote it
        report.update(result["state"])
        return result


def _mac_save(workspace, place, place_id, wait, selection, report, access):
    result = {"place": place, "via": "file_menu"}
    attempted = False
    try:
        report.update("locating_studio", via="file_menu")
        original = selection.session if selection else _session(workspace, place)
        key = packages.read_key(workspace)
        if not selection:
            title, _ = window_title(key, place_id)
            target = _locate(title)
            if not target:
                _require_absence(workspace, place, original)
                return {**result, "state": "not_open", "window": title}
            selection = _Selection(target, original, access)
        before = latest_saved_version(key, place_id)
        if type(before) is not int or before < 1:
            raise _StudioUnsafe(_FIRST_SAVE)
        result["previous_version"] = before
        report.update("saving", via="file_menu")
        access.verify()
        selection.verify(workspace, place)
        if hasattr(workspace, "database"):
            observer_save.require_studio_route(workspace, place)
        studio_lifecycle.phase(workspace, place, "saving", scripts=observer_save.asked_scripts(workspace, place))
        attempted = True
        try:
            if _mac_action("save", selection.window) != "clicked":
                raise RuntimeError("Unknown menu response")
        except _StudioUnsafe:
            attempted = False  # refused before the menu was pressed
            raise
        report.update("waiting_for_saved_version", previous_version=before, timeout_seconds=wait)
        deadline = time.monotonic() + wait
        while (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(3, remaining))
            after = latest_saved_version(key, place_id)
            if type(after) is int and after > before:
                access.verify()
                selection.verify(workspace, place)
                if hasattr(workspace, "database"):
                    observer_save.require_studio_route(workspace, place)
                return {**result, "state": "saved", "version": after}
    except (_StudioUnsafe, *_INSPECTION_ERRORS) as error:
        if not attempted:
            return {**result, "state": "needs_user_action",
                    "note": str(error) if isinstance(error, _StudioUnsafe) else _INSPECTION_NOTE}
    return {**result, "state": "unconfirmed",
            "note": f"Check Studio dialogs. No second save was sent. {observer_save.SETTLE}"}


def _script_edits(status):
    # A status without the field carries the timing check alone.
    return status.get("script_edits") or ("saved" if status["safe_to_close"] else "pending")


def wait_for_autosave(workspace, place, wait=300):
    """Read-only. Blocks up to `wait` seconds while a script edit sent from here has no saved version after
    it; 0 reads the saved version once. With no such edit on record there is nothing to wait for or to
    prove: unverified. Only saved names a version."""
    deadline = time.monotonic() + wait
    status = save_status(workspace, place)
    while _script_edits(status) in ("pending", "unsettled") and (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(15, remaining))
        status = save_status(workspace, place)
    edits = _script_edits(status)
    result = {"place": place, "state": {"saved": "saved", "none": "unverified"}.get(edits, "not_saved"),
              "save_status": status}
    if edits == "saved":
        result["version"] = status["latest_version"]
    return result


def download_place(key, place_id, version, *, proof_reader=None):
    """Open Cloud asset delivery; the key needs legacy-asset:manage."""
    request = Request(f"https://apis.roblox.com/asset-delivery-api/v1/assetId/{place_id}/version/{version}",
                      headers={"x-api-key": key})
    if proof_reader is not None:
        return proof_reader.place(proof_reader.metadata(request)["location"])
    info = packages.call(request)
    with urlopen(info["location"], timeout=300, context=packages.tls_context()) as response:
        data = response.read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    if not data.startswith(b"<roblox"):
        raise RuntimeError(f"Place {place_id} v{version} did not download as a place file")
    return data


PUBLISH_LOST = ("The new version may be live for players. Do not publish again before a preview (no confirm): its "
                "published_version tells whether one was added.")
RESTART_LOST = "The servers may be restarting already. Look at the live servers before asking again."


def _publish_refusal(body):
    text = body.decode("utf-8-sig").strip()
    reply = _json.loads(text) if text.startswith(("{", '"')) else text
    if isinstance(reply, dict):
        errors = reply.get("errors")
        if isinstance(errors, list) and errors:
            reply = errors[0]
    message = reply.get("message") if isinstance(reply, dict) else reply
    if not isinstance(message, str) or not re.match(r"Save failed\.\s+Server is busy\b", message.strip(), re.I):
        return None
    action = "Wait a couple of minutes, then preview the saved and published versions before confirming again."
    error = CloudError(400)
    error.code = "publish_server_busy"
    error.args = (f"Roblox refused the publish (HTTP 400). The save server is busy. {action}",)
    error.details = {"code": error.code, "action": action}
    return error


def upload_place(key, universe, place_id, data):
    """Goes live for players. The key needs universe-places:write."""
    kind = "application/octet-stream" if data.startswith(b"<roblox!") else "application/xml"
    response = packages.call(Request(
        f"https://apis.roblox.com/universes/v1/{universe}/places/{place_id}/versions?versionType=Published",
        data=data, method="POST", headers={"x-api-key": key, "content-type": kind}),
        lost=PUBLISH_LOST, bad_request=_publish_refusal)
    version = response.get("versionNumber") if isinstance(response, dict) else None
    if type(version) is not int or version < 1:
        raise LostWrite("Roblox took the place without naming its version", PUBLISH_LOST)
    return version


def publish_place(workspace, place, *, source=None, confirm=False, only=None, calls=None):
    """Publishes the whole saved cloud version; an observed-script allowlist guards cross-place promotion."""
    source = source or place
    publication.validate_places(workspace, place, source)
    only = publication.expected_paths(only)
    if confirm is not True:
        return _publish_place(workspace, place, source=source, confirm=False, only=only)
    # Serialize this workspace's publishers without holding the bridge database over cloud requests.
    with (workspace.state / f"publish-{place}.lock").open("a+b") as stream:
        try:
            lock_file(stream, blocking=False)
        except BlockingIOError:
            return {"place": place, "source": source, "state": "busy",
                    "note": "Another publication to this place is running in this workspace"}
        return _publish_place(workspace, place, source=source, confirm=True, only=only, calls=calls)


def _publish_place(workspace, place, *, source, confirm, only, calls=None):
    places = workspace.config["places"]
    audit = publication.payload_diff(workspace, place, source)
    guard = publication.publication_guard(audit, only)
    previous = publication.publication_history(workspace, place, limit=1)["places"][place]
    key = packages.read_key(workspace)
    target_id, source_id = places[place]["place_id"], places[source]["place_id"]
    universe = universe_of(target_id)
    saved = save_status(workspace, source)
    published_version = latest_saved_version(key, target_id, published=True)
    publication.record_cloud_version(workspace, place, published_version)
    last_publication = previous["last_publication"]
    last_check = previous["last_known_cloud_version"]
    result = {"source": source, "source_place_id": source_id, "source_version": saved["latest_version"],
              "place": place, "place_id": target_id, "universe_id": universe,
              "published_version": published_version, "payload_diff": audit, "publication_guard": guard,
              "last_publication": last_publication, "previous_cloud_observation": last_check,
              "published_since_local_record": (published_version != last_publication["version"]
                                               if published_version is not None and last_publication else None),
              "published_since_last_check": (published_version != last_check["version"]
                                             if published_version is not None and last_check
                                             and last_check["version"] is not None else None)}
    if not saved["safe_to_close"]:
        return {**result, "state": "not_saved", "save_status": saved,
                "note": f"The last script edit in {source} is newer than its saved version; run studio-save first"}
    if confirm is not True:
        note = ("Publishing releases this version to players. Repeat with --confirm only on an explicit order naming "
                "source and destination; then restart servers with servers-restart if asked.")
        if source != place:
            note += " Cross-place confirmation also requires --only with every expected differing script path."
        note += " The script audit does not verify the saved cloud payload or non-script changes."
        if source != place and studio_pids(target_id):
            note += f" {place} is open in Studio: close it first so Team Create does not keep editing the old copy."
        owner = edit_owner.read(workspace, place)
        if owner.ready and owner.source == edit_owner.OBSERVER:
            note += " A Team Create observer is connected to the destination. Publishing leaves it connected."
        return {**result, "state": "dry_run", "note": note}
    if source != place and only is None:
        return {**result, "state": "audit_required",
                "note": "Review payload-diff, then pass --only PATH ... for the expected script differences; "
                        "an empty --only explicitly expects none. The whole saved place will still be published."}
    if only is not None and guard["state"] != "passed":
        return {**result, "state": "audit_blocked",
                "note": "The observed script audit is unavailable or contains unexpected paths; review payload-diff."}
    stop_if_cancelled(calls)
    data = download_place(key, source_id, saved["latest_version"])
    if only is not None:
        checked = publication.payload_diff(workspace, place, source)
        if checked["state"] != "available" or publication.audit_identity(checked) != publication.audit_identity(audit):
            return {**result, "state": "audit_changed", "payload_diff": checked,
                    "publication_guard": publication.publication_guard(checked, only),
                    "note": "Observed scripts changed during the download; review the new audit and retry."}
    stop_if_cancelled(calls)
    try:
        version = upload_place(key, universe, target_id, data)
    except LostWrite as error:
        error.args = (f"{error} Before this call it was {published_version}.",)
        raise
    result = {**result, "state": "published", "published_version": version,
              "previous_published_version": result["published_version"], "bytes": len(data)}
    try:
        result["publication"] = publication.record_publication(workspace, result, data)
        result["history_recorded"] = True
    except (OSError, sqlite3.Error) as error:
        # The upload itself succeeded; reporting a failure here would invite an unsafe retry.
        result.update(history_recorded=False, history_error=str(error),
                      note="Published successfully, but local publication history could not be recorded.")
    return result


def restart_servers(workspace, places, *, confirm=False, all_versions=False, bleed_minutes=0, calls=None):
    """Dry run unless confirm. The places must share one universe. bleed_minutes 0 disconnects the players at once."""
    minutes = str(bleed_minutes).strip()
    if isinstance(bleed_minutes, bool) or not re.fullmatch(r"[0-9]+(\.0+)?", minutes) or float(minutes) > 60:
        raise ValueError(f"The bleed-off takes a whole number of minutes from 1 to 60 (0: at once), not {minutes[:40]}. "
                         "Nothing was restarted.")
    minutes = int(float(minutes))
    unknown = [p for p in places if p not in workspace.config["places"]]
    if unknown:
        raise ValueError(f"Unknown place: {', '.join(unknown)}; configured places: {', '.join(workspace.config['places'])}")
    key = packages.read_key(workspace)
    ids = [workspace.config["places"][p]["place_id"] for p in places]
    universes = {universe_of(i) for i in ids}
    if len(universes) != 1:
        raise ValueError("servers-restart takes places from one universe per call")
    universe = universes.pop()
    body = {"placeIds": ids, "closeAllVersions": all_versions}
    if minutes:
        body |= {"bleedOffServers": True, "bleedOffDurationMinutes": minutes}
    result = {"places": places, "place_ids": ids, "universe_id": universe, "request": body}
    if confirm is not True:
        return {**result, "state": "dry_run",
                "note": "Kicks live players on these places. Repeat with --confirm only on an explicit owner order. "
                        "Without --all-versions Roblox only restarts servers running an older version."}
    stop_if_cancelled(calls)
    packages.call(Request(f"https://apis.roblox.com/cloud/v2/universes/{universe}:restartServers",
                          data=_json.dumps(body).encode(), method="POST",
                          headers={"x-api-key": key, "content-type": "application/json"}), lost=RESTART_LOST)
    return {**result, "state": "restart_requested"}


_launches = -math.inf, {}  # (when they were read, their ages)


def launch_ages(oldest=2):
    """Diagnostic hints only. Never use a launch argument to select or control a window. Reading every process of
    the PC costs 40 ms, so an answer up to `oldest` seconds old is given again."""
    global _launches
    if time.monotonic() - _launches[0] >= oldest:
        _launches = time.monotonic(), _launch_ages()
    return _launches[1].copy()


def _launch_ages():
    ages = {}
    try:
        if os.name == "nt":
            commands = windows_processes(FocusGuard.STUDIO)
        elif sys.platform == "darwin":
            commands = _mac_commands(timeout=0.4)
        else:
            return ages
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return ages
    for pid, command in list(commands.items())[:32]:
        ids = set(re.findall(r"\bplaceId[:\s]+([1-9][0-9]{0,19})\b", command[:32768], re.I))
        if len(ids) != 1:
            continue
        try:
            started = _started(pid)
        except (OSError, _StudioUnsafe, RuntimeError, ValueError, subprocess.SubprocessError):
            continue
        if os.name == "nt":
            started = started / 1e7 - 11644473600
        age = time.time() - started
        if 0 <= age < 365 * 86400:
            key = ids.pop()
            ages[key] = min(int(age), ages.get(key, int(age)))
    return ages


def launch_places(command):
    """Place IDs in a launch command line. They go stale once Studio loads a place and opens another."""
    return {int(value) for value in re.findall(r"\bplaceId[:\s]+([1-9][0-9]{0,18})\b", command[:32768], re.I)}


def studio_pids(place_id, title=None):
    """Read-only launch hints. A command line alone never authorizes a save or quit.

    macOS can hide the titles. It refuses to answer while an open Studio may have this place without showing it."""
    place_argument = re.compile(rf"\bplaceId[:\s]+{place_id}\b", re.I)

    def matches(titles, command):
        # The launch argument outlives a place switch, but it is useful during splash and login.
        if title and any(t.endswith(PLACE_TITLE) for t in titles):
            return title in titles
        return bool(place_argument.search(command))

    if os.name == "nt":
        return [pid for pid, titles, command in windows_studio_processes() if matches(titles, command)]
    windows, commands = mac_studio_windows(), _mac_commands()
    titles = windows or {}
    found = [pid for pid, command in commands.items() if matches(titles.get(pid, ()), command)]
    hidden = [] if found else [pid for pid, command in commands.items() if not titles.get(pid)
                               and not _elsewhere(pid, int(place_id), command) and not _exited(pid)]
    if hidden:
        message = (f"An open Studio does not show which place it has (PID {', '.join(map(str, hidden))}), and a second "
                   "copy of the same place would end one of the sessions. ")
        if windows is None:
            raise _NeedsAccessibility(message + "Allow Accessibility for this program in System Settings > Privacy & "
                                      "Security, or close that Studio.")
        raise _HiddenPlace(message + "Bring its window to this Space and let it load, or close it.")
    return found


def _mac_commands(*, names_only=False, timeout=4):
    """{pid: command line, or just a name} of every open Studio. An instance read asks this first, so it starts no
    process unless libproc fails."""
    with suppress(OSError, AttributeError):
        return {pid: "" if names_only else mac_process.command_line(pid) for pid in mac_process.studio_pids()}
    columns = "pid=,comm=" if names_only else "pid=,command="
    # Without -a: another user's Studio is not this user's.
    listing = subprocess.run(["/bin/ps", "-xww", "-o", columns], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=timeout, check=True).stdout
    commands = {}
    for line in listing.splitlines():
        fields = line.split(None, 1)
        if len(fields) < 2 or not fields[0].isdigit():
            if names_only:
                raise RuntimeError("Incomplete process listing")
            continue
        pid, command = int(fields[0]), fields[1]
        if MAC_STUDIO_BINARY.search(command) or (names_only and posixpath.basename(command) == "RobloxStudio"):
            commands[pid] = command
    if not listing.strip():
        raise RuntimeError("Empty process listing")
    return commands


# Win32 API instead of tasklist (about 0.7 s a call) or Get-CimInstance (about 3 s), since studio-close polls these.
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
ERROR_ACCESS_DENIED = 5
WAIT_TIMEOUT = 0x102
PROCESS_COMMAND_LINE_INFORMATION = 60
GW_OWNER = 4


@lru_cache(maxsize=1)
def _win32():
    """Own library objects, so these prototypes never clash with ones other code sets on ctypes.windll."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    class UnicodeString(ctypes.Structure):  # UNICODE_STRING
        _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    for function, arguments, result in (
            (kernel32.OpenProcess, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            (kernel32.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
            (kernel32.GetProcessTimes, [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL),
            (kernel32.QueryFullProcessImageNameW, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (kernel32.WaitForSingleObject, [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            (kernel32.CreateToolhelp32Snapshot, [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            (kernel32.Process32FirstW, [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
            (kernel32.Process32NextW, [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
            (ntdll.NtQueryInformationProcess, [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                                               ctypes.POINTER(wintypes.ULONG)], wintypes.LONG),
            (user32.EnumWindows, [enum_proc, wintypes.LPARAM], wintypes.BOOL),
            (user32.GetWindowThreadProcessId, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            (user32.IsWindowVisible, [wintypes.HWND], wintypes.BOOL),
            (user32.IsWindowEnabled, [wintypes.HWND], wintypes.BOOL),
            (user32.GetWindowLongW, [wintypes.HWND, ctypes.c_int], wintypes.LONG),
            (user32.GetClassNameW, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            (user32.PostMessageW, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
            (user32.GetWindow, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (user32.GetWindowTextLengthW, [wintypes.HWND], ctypes.c_int),
            (user32.GetWindowTextW, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int)):
        function.argtypes, function.restype = arguments, result
    return SimpleNamespace(ctypes=ctypes, wintypes=wintypes, kernel32=kernel32, user32=user32, ntdll=ntdll,
                           ProcessEntry=ProcessEntry, UnicodeString=UnicodeString, enum_proc=enum_proc,
                           invalid_handle=ctypes.c_void_p(-1).value)


def windows_alive(pid, *, strict=False, wait=0):
    """An exited process whose handle is still held somewhere counts as gone."""
    api = _win32()
    handle = api.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
    if not handle:
        # Access denied: it exists, in an elevated or protected session.
        if strict and api.ctypes.get_last_error() != 87:  # ERROR_INVALID_PARAMETER for an absent PID
            raise _StudioUnsafe("Lost access to the original Studio process. Check permissions.")
        return api.ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        state = api.kernel32.WaitForSingleObject(handle, int(wait * 1000))
        if strict and state not in (0, WAIT_TIMEOUT):
            raise _StudioUnsafe("Cannot verify that Studio exited. Check the running process.")
        return state == WAIT_TIMEOUT
    finally:
        api.kernel32.CloseHandle(handle)


def windows_command_line(api, pid):
    """"" when unreadable (exited, or another user's elevated process)."""
    handle = api.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = api.wintypes.ULONG(0)
        for _ in range(3):  # the command line can grow between the size query and the read
            buffer = api.ctypes.create_string_buffer(max(size.value, api.ctypes.sizeof(api.UnicodeString)))
            status = api.ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION, buffer,
                                                         len(buffer), api.ctypes.byref(size))
            if status >= 0:
                text = api.UnicodeString.from_buffer(buffer)
                return api.ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ""
            if size.value <= len(buffer):
                return ""
        return ""
    finally:
        api.kernel32.CloseHandle(handle)


def windows_processes(image):
    """{pid: command line} for processes whose executable is named image, ignoring case."""
    api = _win32()
    snapshot = api.kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == api.invalid_handle:
        raise OSError(api.ctypes.get_last_error(), "Could not list the running processes")
    pids = []
    try:
        entry = api.ProcessEntry(dwSize=api.ctypes.sizeof(api.ProcessEntry))
        found = api.kernel32.Process32FirstW(snapshot, api.ctypes.byref(entry))
        if not found:
            raise OSError(api.ctypes.get_last_error(), "Empty process snapshot")
        while found:
            if entry.szExeFile.lower() == image.lower():
                pids.append(entry.th32ProcessID)
            found = api.kernel32.Process32NextW(snapshot, api.ctypes.byref(entry))
        if api.ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise OSError(api.ctypes.get_last_error(), "Incomplete process snapshot")
    finally:
        api.kernel32.CloseHandle(snapshot)
    return {pid: windows_command_line(api, pid) for pid in pids}


def _modal(api, hwnd, owner):
    if not api.user32.IsWindowEnabled(owner):
        return True
    name = api.ctypes.create_unicode_buffer(128)
    if not api.user32.GetClassNameW(hwnd, name, 128):
        return True
    api.ctypes.set_last_error(0)
    style = api.user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
    return (name.value == "#32770" or bool(style & 1)  # WS_EX_DLGMODALFRAME
            or (not style and bool(api.ctypes.get_last_error())))


def _windows_windows(pids, *, strict, dialog_owner=None):
    api = _win32()
    windows = {pid: [] for pid in pids}
    errors = []

    def collect(hwnd, _):
        pid = api.wintypes.DWORD()
        try:
            if not api.user32.GetWindowThreadProcessId(hwnd, api.ctypes.byref(pid)):
                return not strict
            if pid.value not in windows or not api.user32.IsWindowVisible(hwnd):
                return True
            owner = api.user32.GetWindow(hwnd, GW_OWNER)
            if dialog_owner is not None:
                if owner != dialog_owner or not _modal(api, hwnd, owner):
                    return True
            elif owner:
                return strict is not True or not _modal(api, hwnd, owner)
            elif strict is True and not api.user32.IsWindowEnabled(hwnd):
                return False
            length = api.user32.GetWindowTextLengthW(hwnd)
            if not 0 < length <= 4096:
                if dialog_owner is not None:
                    windows[pid.value].append((hwnd, "Studio dialog"))
                    return True
                if strict == "titles":  # a window that is still opening, kept as an unknown title
                    windows[pid.value].append((hwnd, ""))
                    return True
                return not strict
            buffer = api.ctypes.create_unicode_buffer(length + 2)
            if api.user32.GetWindowTextW(hwnd, buffer, length + 2) != length:
                return not strict
            windows[pid.value].append((hwnd, buffer.value))
        except Exception as error:  # ctypes would swallow an exception escaping the callback.
            errors.append(error)
            return False
        return True

    if windows and not api.user32.EnumWindows(api.enum_proc(collect), 0):
        raise RuntimeError("Could not verify Studio windows. Resolve any dialogs.") from (errors[0] if errors else None)
    return windows


def windows_window_titles(pids):
    return {pid: [title for _, title in windows]
            for pid, windows in _windows_windows(pids, strict=False).items()}


def windows_studio_processes():
    """[(pid, window titles, command line)], sorted by pid."""
    commands = windows_processes(FocusGuard.STUDIO)
    titles = windows_window_titles(commands)
    return [(pid, titles[pid], commands[pid]) for pid in sorted(commands)]


MAC_STUDIO_BINARY = re.compile(r"RobloxStudio\.app/Contents/MacOS/RobloxStudio(\s|$)")


def _readable_titles(pid):
    """Titles of one macOS Studio, or none when they cannot be read."""
    try:
        return [window.title for window in mac_windows.windows(pid) if window.title]
    except OSError:
        return []


def mac_studio_windows():
    """{pid: [window titles]}, or None without Accessibility. A Studio that does not answer is left out."""
    if not mac_windows.trusted():
        return None
    windows = {}
    for pid in _mac_commands(names_only=True):
        with suppress(OSError):
            windows[pid] = [window.title for window in mac_windows.windows(pid) if window.title]
    return windows


class _NeedsAccessibility(_StudioUnsafe):
    pass


class _HiddenPlace(_StudioUnsafe):
    pass


class _Unsaved(_StudioUnsafe):
    pass


class _ReceiptUnconfirmed(_Unsaved):
    pass


@dataclass(frozen=True)
class _Window:
    pid: int
    started: int | float
    token: int | float  # HWND. On macOS the start time again: the process is the identity there.
    title: str


def _windows_studio(pid):
    return _windows_process(pid, FocusGuard.STUDIO)


@contextmanager
def _windows_process(pid, image):
    api = _win32()
    handle = api.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
    if not handle:
        raise _StudioUnsafe("Cannot access the Studio process. Check its permissions.")
    try:
        size = api.wintypes.DWORD(32768)
        path = api.ctypes.create_unicode_buffer(size.value)
        times = [api.wintypes.FILETIME() for _ in range(4)]
        if (not api.kernel32.QueryFullProcessImageNameW(handle, 0, path, api.ctypes.byref(size))
                or ntpath.basename(path.value).lower() != image
                or not api.kernel32.GetProcessTimes(handle, *map(api.ctypes.byref, times))
                or api.kernel32.WaitForSingleObject(handle, 0) != WAIT_TIMEOUT):
            raise _StudioUnsafe("Studio process changed or is inaccessible. Check the open place.")
        created = times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
        if not created:
            raise _StudioUnsafe("Cannot verify the Studio process start time.")
        yield created
    finally:
        api.kernel32.CloseHandle(handle)


def _started(pid):
    if os.name == "nt":
        with _windows_studio(pid) as started:
            return started
    from .mac_process import process_identity
    identity = process_identity(pid)
    if not identity or identity[0] != "RobloxStudio" or not identity[1]:
        raise _StudioUnsafe("Cannot verify the original RobloxStudio process on macOS.")
    return identity[1]


_BLOCKED = "Studio changed or is busy. Check the window and dismiss any dialogs."


def _mac_main_titles(windows):
    """The titles that say which place is open. Undocked widgets have their own windows and names."""
    main = [window.title for window in windows if window.title == HOME_TITLE or window.title.endswith(PLACE_TITLE)]
    return main or [window.title for window in windows if window.title]


def _mac_windows(pid):
    try:
        return mac_windows.windows(pid)
    except mac_windows.NotTrusted as error:
        raise _NeedsAccessibility(str(error)) from error


def _mac_action(action, target=None):
    """inspect: [pid, start time, titles, blocked] of every Studio. quit and save: one request to one window."""
    if action == "inspect":
        rows = []
        for pid in _mac_commands(names_only=True):
            try:
                started = _started(pid)
            except _StudioUnsafe:
                if _exited(pid):
                    continue
                raise
            try:
                windows = _mac_windows(pid)
            except OSError:  # starting, closing or frozen
                windows = [mac_windows.Window("", True)]
            rows.append([pid, started, _mac_main_titles(windows), any(window.blocked for window in windows)])
        return rows
    if action == "quit":
        # Without Accessibility only a process named by its own plugin session gets here.
        if mac_windows.trusted():
            windows = _mac_windows(target.pid)
            if any(window.blocked for window in windows) or _mac_main_titles(windows) not in ([], [target.title]):
                raise _StudioUnsafe(_BLOCKED)
        if _started(target.pid) != target.started:
            raise _StudioUnsafe("Studio process changed before closing. Check the place.")
        return "requested" if mac_windows.quit_application(target.pid) else "refused"
    # The menu belongs to the whole application, so a dialog or another place blocks the press.
    try:
        windows = _mac_windows(target.pid)
    except OSError as error:
        raise _StudioUnsafe(_BLOCKED) from error
    if any(window.blocked for window in windows) or _mac_main_titles(windows) != [target.title]:
        raise _StudioUnsafe(_BLOCKED)
    if _started(target.pid) != target.started:
        raise _StudioUnsafe("Studio process changed before saving. Check the place.")
    if not mac_windows.press_menu_item(target.pid, "File", "Save to Roblox"):
        raise _StudioUnsafe("Studio offers no File > Save to Roblox right now. Save this place in Studio.")
    return "clicked"


def _studio_windows(title=None, place_id=None):
    if os.name == "nt":
        commands = windows_processes(FocusGuard.STUDIO)
        windows = _windows_windows(commands, strict="titles")
        found = title is not None and any(name == title for items in windows.values() for _, name in items)
        result = {}
        for pid, items in windows.items():
            target = any(name == title for _, name in items)
            loading = not items or any(not name for _, name in items)
            if found and not target:
                # Another game loading or running elevated cannot be this place.
                if not loading:
                    result[pid] = items[0]
                continue
            if not commands[pid]:
                raise _StudioUnsafe("An inaccessible Studio process may own this place. Check permissions.")
            if loading and not target:
                launched = launch_places(commands[pid])
                if place_id is not None and launched and int(place_id) not in launched:
                    continue
                raise _StudioUnsafe("Cannot identify a loading Studio. Check the open windows.")
            if target:
                strict = _windows_windows([pid], strict=True)[pid]
                if len(items) != 1 or strict != items:
                    raise _StudioUnsafe("Cannot identify a single Studio window. Check dialogs and loading places.")
            result[pid] = items[0]
        return result

    rows = _mac_action("inspect")
    found = title is not None and any(title in titles for _, _, titles, _ in rows)
    result = {}
    for pid, started, titles, blocked in rows:
        if found and title not in titles:
            if titles:
                result[pid] = started, titles[0]
            continue
        # Loading, or on another Space. Its own bridge or its launch can say that it has another place.
        if not titles and place_id is not None and _elsewhere(pid, int(place_id)):
            continue
        if len(titles) != 1 or blocked:
            raise _StudioUnsafe("Cannot identify a single Studio window. Check dialogs and loading places, and leave "
                                "fullscreen.")
        result[pid] = started, titles[0]
    return result


def _elsewhere(pid, place_id, command=None):
    launched = launch_places(mac_process.command_line(pid) if command is None else command)
    return bool(launched) and place_id not in launched or _has_other_place(pid, place_id)


def _has_other_place(pid, place_id):
    """True when the bridge of another place heard from this Studio process seconds ago."""
    from . import studio_registry
    from .mcp import process_identity
    identity = process_identity(pid)
    if not identity or not identity[1]:
        return False
    return studio_registry.place_of(pid, identity[1]) not in (None, int(place_id))


def _exited(pid):
    """Whether a process is verifiably gone. One that has just closed can still be in a process list."""
    from .bridge_recovery import _identity
    try:
        return _identity(pid) is None
    except OSError:
        return False


def _mac_client_window(title, client):
    """The window of the Studio process that the plugin called from, or None once that process is gone.

    The loopback connection proves the process, so a title that cannot be read (no Accessibility, or a window on
    another Space) does not matter. One that can be read has to agree."""
    pid, started = client
    if _exited(pid) or _started(pid) != started:
        return None
    if mac_windows.trusted():
        windows = _mac_windows(pid)
        if any(window.blocked for window in windows) or _mac_main_titles(windows) not in ([], [title]):
            raise _StudioUnsafe("The Studio that reported this place shows a dialog or another window. "
                                "Check it before retrying.")
    return _Window(pid, started, started, title)


def _still_running(client):
    """False only when the Studio process recorded for the plugin session verifiably exited."""
    from .mcp import process_identity
    identity = process_identity(client[0])
    return identity is not None and (not identity[1] or identity[1] == client[1])


def _locate(title, client=None, place_id=None):
    """`client` is the (pid, creation time) recorded for the plugin session. When it is known, the window has
    to belong to that process: another game can have the same title."""
    if client and title and os.name != "nt" and (window := _mac_client_window(title, client)):
        return window
    windows = _studio_windows(title, place_id)
    if client and os.name == "nt" and client[0] not in windows and _still_running(client):
        raise _StudioUnsafe("The Studio that reported this place is still running and its window cannot be read. "
                            "Wait for it to finish loading or closing.")
    if not windows:
        return None
    matches = [(pid, token) for pid, (token, name) in windows.items() if title and name == title]
    if (not matches and place_id is not None
            and all(_has_other_place(pid, place_id) for pid in windows)):
        return None
    if matches and client:
        # On macOS _mac_client_window has just found that process gone, so a match is always another Studio.
        matches = [match for match in matches if match[0] == client[0] and os.name == "nt"]
        if not matches or abs(_started(client[0]) / 1e7 - 11644473600 - client[1]) >= 0.001:
            raise _StudioUnsafe("The window with this title is not the Studio that reported this place. "
                                "Check other sessions and wait for the plugin to connect.")
    if len(matches) != 1:
        raise _StudioUnsafe("Expected one matching Studio window. Check the place name, other sessions and dialogs.")
    pid, token = matches[0]
    return _Window(pid, _started(pid), token, title)


def terminate(target):
    """One graceful request to the identified window. Never signal a PID."""
    if os.name == "nt":
        with _windows_studio(target.pid) as started:
            if started != target.started or _windows_windows([target.pid], strict=True)[target.pid] != [
                    (target.token, target.title)]:
                raise _StudioUnsafe("Studio or its window changed before closing. Check the place.")
            api = _win32()
            pid = api.wintypes.DWORD()
            api.user32.GetWindowThreadProcessId(target.token, api.ctypes.byref(pid))
            if pid.value != target.pid or not api.user32.PostMessageW(target.token, 0x0010, 0, 0):  # WM_CLOSE
                raise _StudioUnsafe("Cannot send the window close request. Check Studio permissions.")
    elif _started(target.pid) != target.started or _mac_action("quit", target) != "requested":
        raise _StudioUnsafe("Studio did not acknowledge the quit request. Inspect the original window.")


def alive(pid):
    if os.name == "nt":
        return windows_alive(pid, strict=True)
    try:
        os.kill(pid, 0)  # signal 0 only checks that the process exists
    except ProcessLookupError:
        return False
    return True


CLOSE_POLL_SECONDS = 0.25
_INSPECTION_ERRORS = (OSError, subprocess.SubprocessError, sqlite3.Error, RuntimeError, ValueError, KeyError)
_INSPECTION_NOTE = ("Could not verify the Studio session. Check the bridge, place name and permissions "
                    "(Accessibility on macOS), then inspect Studio before retrying.")


@dataclass(frozen=True)
class _Session:
    session: str
    epoch: int
    snapshot: str
    edit: bool
    complete: bool
    heartbeat: float
    operations: tuple
    pending: bool
    client: tuple | None = None  # (pid, creation time) of the Studio that owns the plugin session
    waiting: tuple = field(default=(), compare=False)  # some of the files that make it pending


def _session(workspace, place):
    if not callable(getattr(workspace, "connect", None)):
        raise _StudioUnsafe(_INSPECTION_NOTE)
    with workspace.connect() as connection:
        row = connection.execute("""
            SELECT s.*,
                (SELECT max(rowid) FROM operations WHERE place=s.place) AS last_operation,
                (SELECT max(completed_at) FROM operations WHERE place=s.place AND state='applied') AS last_edit,
                EXISTS(SELECT 1 FROM operations WHERE place=s.place AND
                    (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0)))
                OR EXISTS(SELECT 1 FROM autosync WHERE place=s.place AND state NOT IN ('synced','package')) AS pending
            FROM sessions s WHERE place=?""", (place,)).fetchone()
        stored = Workspace._deferred(connection, place)
        waiting = [("edit_waiting", edit["path"]) for edit in stored]
        if row and row["pending"]:
            with suppress(sqlite3.OperationalError):  # The names only explain. An older index can lack a table.
                waiting = [*observer_save.pending_work(connection, place, packages=False), *waiting]
    if not row:
        return None
    edit = (row["mode"] == "Edit" and row["protocol_version"] >= workspace.config.get("minimum_observer_protocol", 1)
            and not row["session"].startswith("tc"))
    # A read-only command can meet an index from a bridge that does not record the process yet.
    client = ((row["client_pid"], row["client_started"])
              if "client_pid" in row.keys() and row["client_pid"] and row["client_started"] else None)
    return _Session(row["session"], row["epoch"], row["snapshot_id"], edit, bool(row["complete"]),
                    row["heartbeat"], (row["last_operation"], row["last_edit"]), bool(row["pending"] or stored), client,
                    tuple(observer_save.shown(waiting[:observer_save.PENDING_SHOWN])))


def _require_absence(workspace, place, original):
    current = _session(workspace, place)
    if current != original or (current and current.heartbeat > _closed_at(workspace, place)
                               and time.time() - current.heartbeat < PLUGIN_FRESH_SECONDS):
        raise _StudioUnsafe("The bridge still reports a session. Check Studio before reconnecting.")


def _require_session(workspace, place, original, *, exiting=False):
    current = _session(workspace, place)
    if (not original or not current or not original.session or not original.edit or not original.complete
            or not current.edit or (current.session, current.epoch) != (original.session, original.epoch)):
        raise _StudioUnsafe("Studio session changed or is unavailable. Wait for this place in Edit mode.")
    if original.pending or current.pending or current.operations != original.operations:
        error = _Unsaved("A script edit is pending or changed during the request. Resolve sync and check the save.")
        error.pending = list(current.waiting or original.waiting)
        raise error
    if exiting and current.heartbeat == 0 and not current.complete:
        return current
    if not current.complete or current.snapshot != original.snapshot:
        raise _StudioUnsafe("Studio is refreshing. Wait for the original Edit session before retrying.")
    if not exiting:
        timeout = min(PLUGIN_FRESH_SECONDS, workspace.config.get("heartbeat_timeout_seconds", PLUGIN_FRESH_SECONDS))
        if not (current.heartbeat > _closed_at(workspace, place) and 0 <= time.time() - current.heartbeat < timeout):
            raise _StudioUnsafe("No fresh Studio plugin session. Check the bridge before retrying.")
    return current


@dataclass(frozen=True)
class _Selection:
    window: _Window
    session: _Session
    access: _StudioAccess
    baseline: dict | None = None

    def _require_owner(self, client):
        """A title never proves which Studio has the place. The process of the plugin session does, or the PID
        StudioMCP reports for it, or every other open Studio having another place."""
        if client or self.access.identity.get("pid") is not None:
            return  # _locate and check_window compared that process with this window
        running = windows_processes(FocusGuard.STUDIO) if os.name == "nt" else _mac_commands(names_only=True)
        unknown = [pid for pid in sorted(set(running) - {self.window.pid})
                   if not _has_other_place(pid, self.access.place_id) and not _exited(pid)]
        if unknown:
            raise _StudioUnsafe("More than one Studio is open and nothing proves which one has this place "
                                f"(PID {', '.join(map(str, unknown))}). Wait for the plugin to connect, or save "
                                "and close the other Studio by hand.")

    def verify(self, workspace, place):
        self.access.check_window(self.window)
        if _locate(self.window.title, self.session.client, self.access.place_id) != self.window:
            raise _StudioUnsafe("The original Studio process or window changed. Check the place before retrying.")
        state = _require_session(workspace, place, self.session)
        # The process can become known after the window was chosen, and it may be another one.
        if state.client != self.session.client and (
                self.session.client or _locate(self.window.title, state.client, self.access.place_id) != self.window):
            raise _StudioUnsafe("Another Studio process reports this place now. Check the place before retrying.")
        self._require_owner(state.client)
        birth = self.window.started
        if os.name == "nt":
            birth = birth / 1e7 - 11644473600  # FILETIME to Unix seconds
        if state.heartbeat < birth:
            raise _StudioUnsafe("Studio started after the last plugin heartbeat. Wait for this place to reconnect.")


class _DialogOpen(_StudioUnsafe):
    def __init__(self, title):
        self.title = title if title.isprintable() and len(title) <= 120 else "Studio dialog"
        super().__init__("Studio is waiting for a response to a dialog.")


def _check_dialog(target):
    if _started(target.pid) != target.started:
        raise _StudioUnsafe("Studio process changed after the close request.")
    dialogs = _windows_windows([target.pid], strict=False, dialog_owner=target.token)[target.pid]
    if dialogs:
        raise _DialogOpen(dialogs[0][1])


def _check_mac_dialog(target):
    if not mac_windows.trusted():
        return
    try:
        windows = mac_windows.windows(target.pid)
    except OSError:
        return  # closing, so it no longer answers
    if any(window.blocked for window in windows) and alive(target.pid):
        titles = [window.title for window in windows if window.title not in ("", target.title, HOME_TITLE)]
        raise _DialogOpen(titles[0] if titles else "Studio dialog")


def _mac_start_page(target, mcp, client):
    """Whether the process shows nothing but the Studio start page, by its own window and by StudioMCP."""
    if client is None:
        # Nothing but its window names the process, so it has to be the only Studio.
        if _studio_windows() != {target.pid: (target.token, target.title)}:
            return False
    elif mac_windows.trusted() and _mac_main_titles(_mac_windows(target.pid)) != [target.title]:
        return False
    rows = _studio_rows(mcp)
    mine = [row for row in rows if row.get("pid") == target.pid]
    if not mine and len(rows) == 1 and "pid" not in rows[0]:
        mine = rows
    return (len(mine) == 1 and studio_session.start_page(mine[0])
            and studio_session.session_fields(mine[0]).get("responsive", True) is True)


def _wait_for_exit(workspace, place, selection, wait, report):
    target = selection.window
    deadline = time.monotonic() + wait
    inspect_at = time.monotonic() + 3
    ended_empty = False
    while alive(target.pid):
        now = time.monotonic()
        if now >= deadline:
            raise _StudioUnsafe("Studio has not exited. Check the window and any dialogs. "
                                "On macOS check Accessibility. No forced quit was sent.")
        if os.name == "nt" and now >= inspect_at:
            _check_dialog(target)
            if not windows_alive(target.pid, strict=True, wait=min(1, max(0, deadline - time.monotonic()))):
                break
            continue
        if os.name != "nt" and now >= inspect_at:
            _check_mac_dialog(target)
        if os.name != "nt" and not ended_empty and now >= inspect_at:
            # Only an explicit disconnect plus the original app's sole start window permits a second quit.
            state = _require_session(workspace, place, selection.session, exiting=True)
            if state.heartbeat == 0 and not state.complete:
                report.update("ending_empty_studio", pid=target.pid)
                home = replace(target, title=HOME_TITLE)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _StudioUnsafe("Timed out checking the Studio start page.")
                selection.access.mcp.timeout = min(remaining, selection.access.mcp.timeout)
                if not _mac_start_page(home, selection.access.mcp, selection.session.client):
                    raise _StudioUnsafe("Could not confirm an empty Studio start page. Inspect the open windows.")
                state = _require_session(workspace, place, selection.session, exiting=True)
                if state.heartbeat or state.complete or time.monotonic() >= deadline:
                    raise _StudioUnsafe("Studio changed or timed out. Inspect the open window.")
                terminate(home)
                ended_empty = True
            inspect_at = time.monotonic() + 3
        time.sleep(min(CLOSE_POLL_SECONDS, max(0, deadline - time.monotonic())))

    cutoff = time.time()
    windows = _studio_windows(target.title, selection.access.place_id)
    if target.pid in windows or any(name == target.title for _, name in windows.values()) or alive(target.pid):
        raise _StudioUnsafe("Studio reopened or the process identifier was reused. Check the active session.")
    final = _require_session(workspace, place, selection.session, exiting=True)
    if final.heartbeat > cutoff:
        raise _StudioUnsafe("The plugin is still active. Check Studio before reconnecting.")
    write_closed_marker(workspace, place, cutoff=cutoff)
    return ended_empty


_UNPROVEN_CLOSE = ("Not closed: nothing proves this place is saved. No script edit sent from here is on record, so the "
                   "saved version was compared with nothing, and this Studio has no save_place tool to ask. Save "
                   "it in Studio and close Studio by hand, or update Studio and close again.")


@_serialized("close")
def close_place(workspace, place, wait=45, *, progress=None):
    """Only closed and not_open authorize an observer reconnect.

    A saved version that follows the last script edit sent from here closes without a save. With no such
    edit on record that version proves nothing: save_place is asked once, and without it nothing closes."""
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("Studio close needs a finite, non-negative wait")
    result = {"place": place, "pids": []}
    with Progress("studio-close", place, progress) as report, ExitStack() as stack:
        phase = "closing"

        def advance(name, **fields):
            nonlocal phase
            phase = name
            studio_lifecycle.phase(workspace, place, name)
            report.update(name, **fields)

        try:
            advance("locating_studio")
            place_id = workspace.config["places"][place]["place_id"]
            if hasattr(workspace, "database"):
                owner = edit_owner.studio_route(workspace, place, closing=True)
                with studio_lifecycle.operation(workspace, place, "close") as operation:
                    operation.studio_view = owner
            original = _session(workspace, place)
            cached = _cached_title(workspace, place_id)
            title = place_window_title(workspace, place_id)
            try:
                target = _locate(title, original and original.client, place_id)
            except _StudioUnsafe:
                if not cached and title:
                    raise
                title = _refresh_title(workspace, place_id)
                target = _locate(title, original and original.client, place_id)
            if target is None:
                _require_absence(workspace, place, original)
                return {"place": place, "state": "not_open"}
            result["pids"] = [target.pid]
            _require_session(workspace, place, original)
            if studio_lifecycle.status(workspace, place).get("unconfirmed_receipt"):
                raise _ReceiptUnconfirmed("A previous Studio save has no confirmed receipt. "
                                          "No save or close request was sent.")
            advance("connecting_studio_mcp")
            access = _studio_access(stack, place_id, workspace, place)
            if access is None:
                raise RuntimeError("Missing StudioMCP launcher")
            access.verify()
            access.check_window(target)
            if cached and "pid" not in access.identity and "name" not in access.identity:
                if _refresh_title(workspace, place_id) != target.title:
                    raise _StudioUnsafe(_CHANGED)
            advance("checking_saved_version")
            options = {"timeout": LOOKUP_SECONDS, "proof": True} if workspace.config.get("package_api_key_file") else {}
            status = save_status(workspace, place, **options)
            if options and status.get("last_edit_at") != original.operations[1]:
                raise _Unsaved("A script edit changed while checking the saved version.")
            selection = _Selection(target, original, access, status if options else None)
            edits = _script_edits(status) if status.get("safe_to_close") is True else "pending"
            if edits == "none" and "save_place" not in access.tools:
                # No autosave or menu save is started here: there is no edit whose saved version could be awaited.
                result["save_status"] = {k: v for k, v in status.items() if k not in ("created_at", "last_edit_at")}
                raise _Unsaved(_UNPROVEN_CLOSE)
            if edits != "saved":
                advance("saving_before_close")
                selection.verify(workspace, place)
                saved = save_place(workspace, place, progress=progress, _selection=selection)
                if isinstance(saved, dict) and (saved.get("state") == "unconfirmed"
                                                or saved.get("receipt_confirmed", True) is not True
                                                or saved.get("via") == "studio-mcp" and saved.get("state") == "saved"
                                                and type(saved.get("version")) is not int
                                                or saved.get("proof") == "cloud_version_after_script_edit"):
                    result["save"] = saved
                    raise _ReceiptUnconfirmed("Studio did not confirm this save. The window remains open.")
                if (not isinstance(saved, dict) or saved.get("state") not in ("saved", "nothing_new")
                        or saved.get("safe_to_close", True) is not True):
                    result["save"] = saved
                    raise _Unsaved("Save not confirmed. Inspect the saved version and Studio before retrying.")
                advance("checking_saved_version")
                status = save_status(workspace, place, **options)
                if (status.get("safe_to_close") is not True or status.get("script_edits") in ("pending", "unsettled")
                        or options and status.get("last_edit_at") != original.operations[1]
                        or "version" in saved and (type(saved["version"]) is not int
                                                   or status.get("latest_version") != saved["version"])):
                    result["save_status"] = {k: v for k, v in status.items() if k not in ("created_at", "last_edit_at")}
                    raise _Unsaved("The saved version does not match the receipt or the last script edit.")
            version = status["latest_version"]
            if type(version) is not int or version < 1:
                raise _Unsaved("Cannot verify the saved version. Check the place in Studio.")
            advance("requesting_close", attempt=1)
            if edits != "saved" and saved.get("via") in ("file_menu", "autosave"):
                access.mcp.deadline = time.monotonic() + MCP_TIMEOUT_SECONDS
            access.verify()
            selection.verify(workspace, place)
            if hasattr(workspace, "database") and (latest := edit_owner.studio_route(workspace, place)) != owner:
                raise edit_owner.refusal(latest, _StudioUnsafe, code="edit_owner_changed")
            terminate(target)
            advance("waiting_for_exit", attempt=1, timeout_seconds=wait)
            if _wait_for_exit(workspace, place, selection, wait, report):
                result["ended_empty_studio"] = [target.pid]
            result.update(state="closed", latest_version=version)
        except _DialogOpen as error:
            action = "Answer the dialog in Studio, then check the place before requesting close again."
            result.update(state="dialog_open", dialog_title=error.title, code="dialog_open", message=str(error),
                          note=str(error), action=action, next=action, phase=phase, retryable=False)
        except (_StudioUnsafe, *_INSPECTION_ERRORS) as error:
            issue = _problem(error, phase)
            if phase == "waiting_for_exit":
                issue["retryable"] = False
            result.update(state="not_saved" if isinstance(error, _Unsaved) else "still_open",
                          note=issue["message"], **issue)
        report.update(result["state"])
        return result


def write_closed_marker(workspace, place, *, cutoff=None):
    """Never mask a new session that connected during exit verification."""
    try:
        closed_marker(workspace, place).write_text(repr(time.time() if cutoff is None else cutoff))
    except OSError:
        if cutoff is not None:
            raise


KEY_HELP = ("Create a key at https://create.roblox.com/dashboard/credentials (owned by the account or group that owns "
            "the game) with: asset read+write (packages, place versions), universe write (servers-restart), "
            "universe-places write (studio-publish) and legacy-asset manage (download place versions for "
            "studio-publish) for this experience. Save only the key in a private file (chmod 600), then run: "
            "studioworkflow --root GAME_FOLDER init --package-key-file PATH")


def _key_failure(error, phase):
    issue = _problem(error, phase)
    if issue["code"] == "key_rejected":
        issue["message"] = "Roblox rejected the key or denied access."
        issue["action"] = KEY_HELP
    elif isinstance(error, RuntimeError) and not isinstance(error, CloudError):
        if "unreachable" in str(error).lower():
            issue = _problem(CloudError(), phase)
        else:
            issue.update(code="cloud_invalid_reply", message="Cannot verify the Roblox API response.",
                         action="Check the Roblox API and retry.")
    return {"ok": False, **issue, "problem": issue["message"], "fix": issue["action"]}


def key_check(workspace):
    try:
        key = packages.read_key(workspace)
    except (ValueError, OSError):
        return {**_key_failure(_NoKey(), "reading_key"), "fix": KEY_HELP}
    try:
        info = packages.call(Request("https://apis.roblox.com/api-keys/v1/introspect", method="POST",
                                     data=_json.dumps({"apiKey": key}).encode(),
                                     headers={"Content-Type": "application/json"}), lost=None)
    except (RuntimeError, OSError, ValueError) as error:
        return _key_failure(error, "checking_key")
    scopes = {f"{s['name']}:{op}" for s in info.get("scopes") or [] for op in s.get("operations") or []}
    result = {"key_name": info.get("name"), "enabled": info.get("enabled"), "expired": info.get("expired"),
              "scopes": sorted(scopes), "places": {}, "missing": []}
    if not info.get("enabled") or info.get("expired"):
        result["missing"].append("key is disabled or expired")
    for scope, use in (("asset:read", "studio-close/studio-publish/packages"), ("asset:write", "package publishing"),
                       ("universe-places:write", "studio-publish"), ("legacy-asset:manage", "studio-publish")):
        if scope not in scopes:
            result["missing"].append(f"{scope} ({use})")
    # universe:write is granted per experience and must cover the configured places' universe.
    allowed = {u for s in info.get("scopes") or [] if s["name"] == "universe" and "write" in (s.get("operations") or [])
               for u in (s.get("universeIds") or ["*"])}
    try:
        universe_ids = {name: universe_of(place["place_id"]) for name, place in workspace.config["places"].items()}
    except (RuntimeError, OSError, ValueError) as error:
        return _key_failure(error, "resolving_place")
    universes = {str(universe) for universe in universe_ids.values()}
    if "*" not in allowed and not universes <= allowed:
        result["missing"].append(f"universe:write for universe {', '.join(sorted(universes - allowed))} (servers-restart)")
    for name, place in workspace.config["places"].items():
        try:
            window_title(key, place["place_id"], universe_ids[name])
            latest_saved_version(key, place["place_id"])
            result["places"][name] = "ok"
        except CloudError as error:
            return _key_failure(error, "checking_place_access")
        except RuntimeError:
            result["places"][name] = "Cannot verify place access."
            result["missing"].append(f"access to place {name}")
    result["ok"] = not result["missing"]
    if result["missing"]:
        result["fix"] = (f"Edit the key \"{info.get('name')}\" at https://create.roblox.com/dashboard/credentials and fix: "
                         + "; ".join(result["missing"]) + ". Keep the same file; run key-check again afterwards.")
    return result
