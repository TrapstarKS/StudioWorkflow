"""Open, save, close and (only when asked) publish places in Roblox Studio; restart live servers."""

from __future__ import annotations

from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
import gzip
import json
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

from . import packages, publication, studio_session
from .bridge import closed_marker as _closed_marker, lock_file
from .progress import Progress

UNIVERSE_LOOKUP = "https://apis.roblox.com/universes/v1/places/{place_id}/universe"


def universe_of(place_id):
    response = packages.call(Request(UNIVERSE_LOOKUP.format(place_id=place_id)))
    universe = response.get("universeId")
    if type(universe) is not int:
        raise RuntimeError(f"Roblox did not return a universe for place {place_id}")
    return universe


def place_window_title(workspace, place_id):
    try:
        return window_title(packages.read_key(workspace), place_id)[0]
    except Exception:  # no key or an API error; callers fall back to the command line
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
            row = connection.execute("SELECT heartbeat FROM sessions WHERE place=?", (place,)).fetchone()
    except (AttributeError, OSError, sqlite3.Error):
        return False
    if not row or not row["heartbeat"]:
        return False
    try:
        closed_at = _closed_at(workspace, place)
    except (OSError, ValueError):
        closed_at = 0.0
    return row["heartbeat"] > closed_at and time.time() - row["heartbeat"] < PLUGIN_FRESH_SECONDS


def open_place(workspace, place, *, progress=None):
    """Does nothing when a Studio already has the place or is launching it. A second session on the same
    place makes Roblox end one of them (RCC-276 "multiple sessions detected")."""
    place_id = workspace.config["places"][place]["place_id"]
    with (workspace.state / f"studio-open-{place}.lock").open("a+b") as stream:
        try:
            lock_file(stream, blocking=False)
        except BlockingIOError:
            return {"place": place, "place_id": place_id, "state": "opening",
                    "note": "Another studio-open is already launching this place; not opening a second session",
                    "next": f"run wait-ready --place {place} before editing"}
        pids = studio_pids(place_id, place_window_title(workspace, place_id))
        if pids or plugin_connected(workspace, place):
            return {"place": place, "place_id": place_id, "state": "already_open", "pids": pids,
                    "note": "Studio already has this place open; not opening a second session (Roblox would end one "
                            "of them with RCC-276)", "next": f"run wait-ready --place {place} before editing"}
        return _launch_place(workspace, place, place_id, progress)


def _launch_place(workspace, place, place_id, progress):
    with Progress("studio-open", place, progress) as report:
        report.update("resolving_place")
        started = time.monotonic()
        universe = universe_of(place_id)
        timings = {"lookup_seconds": round(time.monotonic() - started, 3)}
        # Started directly, RobloxStudio is a protocol-handler shell that just exits.
        url = f"roblox-studio:1+launchmode:edit+task:EditPlace+placeId:{place_id}+universeId:{universe}"
        result = {"place": place, "place_id": place_id, "universe_id": universe, "state": "opening",
                  "next": f"run wait-ready --place {place} before editing", "timings": timings}
        report.update("launching")
        started = time.monotonic()
        if os.name == "nt":
            guard = FocusGuard()
            launch_minimized(url)
            timings["launch_seconds"] = round(time.monotonic() - started, 3)
            report.update("guarding_focus", limit_seconds=150, settle_seconds=20)
            started = time.monotonic()
            result["focus_guard"] = guard.watch(
                progress=lambda **fields: report.update("guarding_focus", **fields))
            timings["focus_guard_seconds"] = round(time.monotonic() - started, 3)
        else:
            launch_in_background(url)
            timings["launch_seconds"] = round(time.monotonic() - started, 3)
        report.update("opening")
        return result


class FocusGuard:
    """Windows only. While a place opens, a Studio window that grabs the foreground on its own is minimized
    without activation, so focus returns to the user's app. Windows the user clicks or types into stay."""

    STUDIO = "robloxstudiobeta.exe"

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes, self.wintypes = ctypes, wintypes
        self.user32, self.kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.previous = self.user32.GetForegroundWindow()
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

    def place_window_open(self, pid):
        length = 512
        title = self.ctypes.create_unicode_buffer(length)
        found = []
        callback = self.ctypes.WINFUNCTYPE(self.wintypes.BOOL, self.wintypes.HWND, self.wintypes.LPARAM)

        def check(hwnd, _):
            if self.window_pid(hwnd) == pid and self.user32.IsWindowVisible(hwnd):
                self.user32.GetWindowTextW(hwnd, title, length)
                if title.value.endswith(" - Roblox Studio"):
                    found.append(hwnd)
            return True

        self.user32.EnumWindows(callback(check), 0)
        return bool(found)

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

    def watch(self, limit=150, settle=20, *, progress=None):
        minimized, kept, opened_at, next_scan = 0, 0, None, 0.0
        clicked = switched = chosen = None
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            time.sleep(self.POLL_SECONDS)
            now = time.monotonic()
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
            elif hwnd != chosen and not self.user32.IsIconic(hwnd):
                if self.user_chose(pid, now, clicked, switched):
                    chosen, kept = hwnd, kept + 1
                else:
                    self.user32.ShowWindow(hwnd, 7)  # SW_SHOWMINNOACTIVE: activation falls back to the previous window
                    if self.previous and self.user32.IsWindow(self.previous):
                        self.user32.SetForegroundWindow(self.previous)
                    minimized += 1
                    if progress:
                        progress(minimized=minimized, place_window=opened_at is not None)
            if opened_at is None and now >= next_scan:
                next_scan = now + 1.0
                fresh = [p for p in self.studio_pids() - self.existing if self.place_window_open(p)]
                if fresh:
                    opened_at = now
                    if progress:
                        progress(minimized=minimized, place_window=True, settle_seconds=settle)
            elif opened_at is not None and now - opened_at > settle:
                break
        return {"minimized": minimized, "kept_by_user": kept, "place_window": opened_at is not None}


def launch_in_background(url):
    """macOS. Through the roblox-studio: URL the protocol handler activates Studio, which steals focus when
    the place loads. open -n -j -g starts a new, hidden, background instance that never comes to the front."""
    subprocess.run(["open", "-n", "-g", "-j", "-b", "com.Roblox.RobloxStudio", "--args",
                    "-protocolString", url, "-protocolHandlerLaunch"], check=True)


def launch_minimized(url):
    try:
        import winreg
        command = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, r"roblox-studio\shell\open\command")
        executable = command.split('"')[1] if command.startswith('"') else command.split()[0]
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


def save_status(workspace, place):
    place_id = workspace.config["places"][place]["place_id"]
    key = packages.read_key(workspace)
    listing = packages.call(Request(f"{packages.ASSETS_API}/assets/{place_id}/versions?maxPageSize=1",
                                    headers={"x-api-key": key}))
    versions = listing.get("assetVersions") or []
    if not versions:
        raise RuntimeError("Roblox returned no saved versions for this place")
    latest = versions[0]
    saved_at = parse_time(latest["createTime"])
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
    return {"place": place, "latest_version": int(latest["path"].rsplit("/", 1)[-1]),
            "saved_seconds_ago": round(time.time() - saved_at), "last_script_edit_seconds_ago":
            round(time.time() - last_edit) if last_edit else None,
            "safe_to_close": safe, "script_edits": edits, "note": _SAVE_NOTES[edits]}


def latest_saved_version(key, place_id, published=False):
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


def window_title(key, place_id, universe=None):
    universe = universe or universe_of(place_id)
    info = packages.call(Request(f"https://apis.roblox.com/cloud/v2/universes/{universe}/places/{place_id}",
                                 headers={"x-api-key": key}))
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


_STATE_TEXT_LIMIT = 4096  # characters
_STATE_LINE_LIMIT = 32
_STATE_FIELD = re.compile(r"(?:[-*]\s*)?([A-Za-z][A-Za-z0-9 _/-]{0,47}?)\s*:\s*(.*)")
_STATE_MODE = frozenset(("currentstudiomode", "studiomode", "currentmode", "mode"))
_STATE_MODELS = frozenset(("availabledatamodels", "availabledatamodeltypes", "datamodels", "datamodeltypes"))
_ENVELOPE_KEYS = frozenset(("content", "isError", "structuredContent", "_meta"))


def _reply_shape(text):
    """Describes a reply without quoting it: script source and paths can be in there."""
    if not text.strip():
        return "empty reply"
    return f"text, {len(text)} characters on {len(text.splitlines())} lines"


def _state_fields(text):
    """Current Studio answers get_studio_state with "- Current Studio Mode: Play" and
    "- Available DataModels: Client, Server". Both must appear exactly once. Other labelled lines
    are passed on, so the session checks still see an identity or a Play flag they do not expect."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(text) > _STATE_TEXT_LIMIT or len(lines) > _STATE_LINE_LIMIT:
        raise ValueError("reply too long")
    if not all(line.isprintable() for line in lines):
        raise ValueError("unprintable characters")
    state, seen = {}, set()
    for line in lines:
        match = _STATE_FIELD.fullmatch(line)
        if not match:
            continue
        words = re.findall("[A-Za-z0-9]+", match[1])
        label, value = "".join(words).lower(), match[2].strip()
        if label in _STATE_MODE:
            key = "mode"
            if not re.fullmatch("[A-Za-z][A-Za-z ]{0,31}", value):
                raise ValueError("unrecognized Studio mode")
        elif label in _STATE_MODELS:
            key = "availableDataModels"
            value = [item.strip() for item in value.split(",")]
            if len(set(value)) != len(value) or any(item not in studio_session.MODELS for item in value):
                raise ValueError("unrecognized data model list")
        else:
            if words[0].lower() == "current" and len(words) > 1:
                words = words[1:]
            key = words[0].lower() + "".join(word[:1].upper() + word[1:] for word in words[1:])
            if value.lower() in ("true", "false"):
                value = value.lower() == "true"
            elif key == "pid" and re.fullmatch("[0-9]{1,10}", value):
                value = int(value)
        if key.lower() in seen:
            raise ValueError("repeated field")
        seen.add(key.lower())
        state[key] = value
    if "mode" not in state:
        raise ValueError("no Studio mode line")
    if "availableDataModels" not in state:
        raise ValueError("no data model line")
    return state


def tool_value(name, result):
    """One object from a tools/call result: structured content, JSON text, a result nested in the text,
    or the bulleted get_studio_state text. Anything else is refused without quoting the reply."""
    value, nested = result, False
    for _ in range(6):  # the result, its text, one nested result and that result's text, with room for a wrapper
        if isinstance(value, dict):
            if not nested or (isinstance(value.get("content"), list) and value.keys() <= _ENVELOPE_KEYS):
                if nested:
                    _validate_mcp_result("tools/call", value)
                text = "".join(part["text"] for part in value.get("content", []) if part.get("type") == "text")
                if value.get("isError"):
                    raise StudioMCPError(f"StudioMCP {name}: {text[:300]}")
                structured = value.get("structuredContent")
                value, nested = (structured if isinstance(structured, dict) else text), True
                continue
            if value.keys() == {"result"} and isinstance(value["result"], (str, dict)):
                # MCP servers wrap a tool that returns text in an object with this one key.
                value = value["result"]
                continue
            return value
        try:
            parsed = _json.loads(value)
        except (ValueError, RecursionError) as error:
            if name != "get_studio_state":
                raise RuntimeError(f"Invalid StudioMCP tool JSON for {name} ({_reply_shape(value)})") from error
            try:
                return _state_fields(value)
            except ValueError as reason:
                raise RuntimeError(
                    f"Cannot read get_studio_state ({reason}; {_reply_shape(value)}). Expected JSON or its "
                    "\"Current Studio Mode\" and \"Available DataModels\" lines. The Studio state was not "
                    "verified.") from None
        if not isinstance(parsed, (dict, str)):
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
                    message = _json.loads(line.decode("utf-8"))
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
                if "error" in message:
                    error = message["error"]
                    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
                        raise RuntimeError("Invalid StudioMCP error")
                    code = f" ({error['code']})" if type(error.get("code")) is int else ""
                    raise StudioMCPError(f"StudioMCP {method}{code}: {error['message'][:500]}")
                result = message["result"]
                _validate_mcp_result(method, result)
                self._remaining(deadline, method)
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


def _studio_rows(mcp):
    reply = mcp.call_tool("list_roblox_studios", {})
    rows = reply.get("studios") if _complete_listing(reply) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) and row for row in rows):
        raise _StudioBlocked("Invalid StudioMCP session list", "failed")
    seen = set()
    for row in rows:
        key = row.get("id")
        if (not isinstance(key, str) or not key or key.strip() != key or not key.isprintable()
                or key in seen):
            raise _StudioBlocked("Cannot identify one Studio session for this place")
        if "placeId" in row and row.get("state") == "Place is not open":
            raise _StudioBlocked(_CHANGED)
        seen.add(key)
        try:
            studio_session.check_identity(row, row, _cloud_id)
        except ValueError as error:
            raise _StudioBlocked(str(error)) from error
    return rows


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
        studio_session.validate(self.tools["list_roblox_studios"], {})
        for name in ("get_studio_state", "save_place"):
            if name in self.tools and "studio_id" not in studio_session.schema(self.tools[name])[0]:
                raise _StudioBlocked("StudioMCP cannot target this window explicitly. Check Studio.")

    def select(self):
        rows = _studio_rows(self.mcp)
        matches = [row for row in rows if not studio_session.start_page(row)
                   and _cloud_id(row.get("placeId")) == self.place_id]
        if not matches and self.studio_id is None:
            raise _StudioBlocked("The configured place is not open.", "not_open")
        if len(matches) != 1:
            raise _StudioBlocked("Cannot identify one Studio session for this place")
        row = matches[0]
        if self.studio_id is not None and row["id"] != self.studio_id:
            raise _StudioBlocked(_CHANGED)
        self.studio_id = row["id"]
        return row.copy()

    def bind(self, row, state):
        identity = {key: row.get(key, state.get(key)) for key in ("name", "universeId", "pid")
                    if key in row or key in state}
        if "name" in identity and (not isinstance(identity["name"], str) or not identity["name"].strip()):
            raise _StudioBlocked(_FIRST_SAVE)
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
            playing, models = studio_session.play_state(row if probe else {}, state)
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
        # A place can close or the ID can be reassigned during a state query.
        if self.select() != row:
            raise _StudioBlocked(_CHANGED)
        return {**row, **self.identity}


def _studio_access(stack, place_id):
    place_id = _cloud_id(place_id)
    command = studio_mcp_command()
    if command is None:
        return None
    return _StudioAccess(stack.enter_context(StudioMCP(command)), place_id)


def mcp_save(place, place_id, notes=None, *, progress=None, before_save=None, _access=None):
    """Return None only for a missing launcher or absent save capability."""
    result = {"place": place, "via": "studio-mcp"}
    attempted = False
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
        status = saved.get("status") if isinstance(saved, dict) else None
        if not isinstance(status, str) or status not in MCP_STATES:
            raise RuntimeError("Unrecognized StudioMCP save response")
        if status in ("Saved", "NotNeeded"):
            studio_session.check_identity(saved, row, _cloud_id)
    except (_StudioBlocked, OSError, RuntimeError, ValueError) as error:
        if not attempted:
            if isinstance(error, _StudioBlocked):
                return {**result, "state": error.state, "message": str(error)}
            return {**result, "state": "needs_user_action", "message": _CHECK_PLAY}
        if isinstance(error, StudioMCPError):
            return {**result, "state": "failed", "message": str(error)}
        return {**result, "state": "unconfirmed", "message": str(error),
                "note": "Studio may have saved. Check the saved version before retrying. No second save was sent."}
    result["state"] = MCP_STATES[status]
    for field in ("version", "message", "notesSaved", "notesError"):
        if saved.get(field) is not None:
            result[field] = saved[field]
    return result


def save_place(workspace, place, wait=90, notes=None, *, progress=None, _selection=None, autosave_wait=None):
    """Never publishes. Prefer StudioMCP, then the Mac file menu or a Team Create autosave.

    A Studio in Edit with save_place is asked once and that answer is final, even after a lost reply: no
    menu, autosave wait or second request follows. `wait` bounds the Mac menu save and never makes a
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
        report.update("connecting_studio_mcp")
        try:
            access = _selection.access if _selection else _studio_access(stack, place_id)
        except (_StudioBlocked, *_INSPECTION_ERRORS) as error:
            report.update("needs_user_action")
            return {"place": place, "via": "studio-mcp", "state": "needs_user_action",
                    "message": str(error) if isinstance(error, _StudioBlocked) else _CHECK_PLAY}
        saved = None
        if access is not None:
            guard = (lambda: _selection.verify(workspace, place)) if _selection else None
            saved = mcp_save(place, place_id, notes, progress=report.update, before_save=guard, _access=access)
        if saved is not None:
            report.update(saved["state"])
            return saved
        if platform.system() != "Darwin":
            # Waiting for a Team Create version is read-only. It never authorizes a close by itself.
            fallback = "StudioMCP not found" if access is None else "StudioMCP has no save_place tool"
            block = (max(wait, 300) if _selection else 0) if autosave_wait is None else autosave_wait
            if block:
                report.update("waiting_for_autosave", timeout_seconds=block)
            else:
                report.update("checking_saved_version")
            result = {**wait_for_autosave(workspace, place, block), "via": "autosave"}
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
        attempted = True
        if _mac_action("save", selection.window) != "clicked":
            raise RuntimeError("Unknown menu response")
        report.update("waiting_for_saved_version", previous_version=before, timeout_seconds=wait)
        deadline = time.monotonic() + wait
        while (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(3, remaining))
            after = latest_saved_version(key, place_id)
            if type(after) is int and after > before:
                access.verify()
                selection.verify(workspace, place)
                return {**result, "state": "saved", "version": after}
    except (_StudioUnsafe, *_INSPECTION_ERRORS) as error:
        if not attempted:
            return {**result, "state": "needs_user_action",
                    "note": str(error) if isinstance(error, _StudioUnsafe) else _INSPECTION_NOTE}
    return {**result, "state": "unconfirmed",
            "note": "Check Studio dialogs and the saved version before retrying. No second save was sent."}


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


def download_place(key, place_id, version):
    """Open Cloud asset delivery; the key needs legacy-asset:manage."""
    info = packages.call(Request(f"https://apis.roblox.com/asset-delivery-api/v1/assetId/{place_id}/version/{version}",
                                 headers={"x-api-key": key}))
    with urlopen(info["location"], timeout=300, context=packages.tls_context()) as response:
        data = response.read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    if not data.startswith(b"<roblox"):
        raise RuntimeError(f"Place {place_id} v{version} did not download as a place file")
    return data


def upload_place(key, universe, place_id, data):
    """Goes live for players. The key needs universe-places:write."""
    kind = "application/octet-stream" if data.startswith(b"<roblox!") else "application/xml"
    response = packages.call(Request(
        f"https://apis.roblox.com/universes/v1/{universe}/places/{place_id}/versions?versionType=Published",
        data=data, method="POST", headers={"x-api-key": key, "content-type": kind}))
    return response["versionNumber"]


def publish_place(workspace, place, *, source=None, confirm=False, only=None):
    """Publishes the whole saved cloud version; an observed-script allowlist guards cross-place promotion."""
    source = source or place
    publication.validate_places(workspace, place, source)
    only = publication.expected_paths(only)
    if not confirm:
        return _publish_place(workspace, place, source=source, confirm=False, only=only)
    # Serialize this workspace's publishers without holding the bridge database over cloud requests.
    with (workspace.state / f"publish-{place}.lock").open("a+b") as stream:
        try:
            lock_file(stream, blocking=False)
        except BlockingIOError:
            return {"place": place, "source": source, "state": "busy",
                    "note": "Another publication to this place is running in this workspace"}
        return _publish_place(workspace, place, source=source, confirm=True, only=only)


def _publish_place(workspace, place, *, source, confirm, only):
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
    if not confirm:
        note = ("Publishing releases this version to players. Repeat with --confirm only on an explicit order naming "
                "source and destination; then restart servers with servers-restart if asked.")
        if source != place:
            note += " Cross-place confirmation also requires --only with every expected differing script path."
        note += " The script audit does not verify the saved cloud payload or non-script changes."
        if source != place and studio_pids(target_id):
            note += f" {place} is open in Studio: close it first so Team Create does not keep editing the old copy."
        return {**result, "state": "dry_run", "note": note}
    if source != place and only is None:
        return {**result, "state": "audit_required",
                "note": "Review payload-diff, then pass --only PATH ... for the expected script differences; "
                        "an empty --only explicitly expects none. The whole saved place will still be published."}
    if only is not None and guard["state"] != "passed":
        return {**result, "state": "audit_blocked",
                "note": "The observed script audit is unavailable or contains unexpected paths; review payload-diff."}
    data = download_place(key, source_id, saved["latest_version"])
    if only is not None:
        checked = publication.payload_diff(workspace, place, source)
        if checked["state"] != "available" or publication.audit_identity(checked) != publication.audit_identity(audit):
            return {**result, "state": "audit_changed", "payload_diff": checked,
                    "publication_guard": publication.publication_guard(checked, only),
                    "note": "Observed scripts changed during the download; review the new audit and retry."}
    result = {**result, "state": "published", "published_version": upload_place(key, universe, target_id, data),
              "previous_published_version": result["published_version"], "bytes": len(data)}
    try:
        result["publication"] = publication.record_publication(workspace, result, data)
        result["history_recorded"] = True
    except (OSError, sqlite3.Error) as error:
        # The upload itself succeeded; reporting a failure here would invite an unsafe retry.
        result.update(history_recorded=False, history_error=str(error),
                      note="Published successfully, but local publication history could not be recorded.")
    return result


def restart_servers(workspace, places, *, confirm=False, all_versions=False, bleed_minutes=0):
    """Dry run unless confirm. The places must share one universe."""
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
    if bleed_minutes:
        body |= {"bleedOffServers": True, "bleedOffDurationMinutes": min(max(int(bleed_minutes), 1), 60)}
    result = {"places": places, "place_ids": ids, "universe_id": universe, "request": body}
    if not confirm:
        return {**result, "state": "dry_run",
                "note": "Kicks live players on these places. Repeat with --confirm only on an explicit owner order. "
                        "Without --all-versions Roblox only restarts servers running an older version."}
    packages.call(Request(f"https://apis.roblox.com/cloud/v2/universes/{universe}:restartServers",
                          data=_json.dumps(body).encode(), method="POST",
                          headers={"x-api-key": key, "content-type": "application/json"}))
    return {**result, "state": "restart_requested"}


def studio_pids(place_id, title=None):
    """Read-only launch hints. A command line alone never authorizes a save or quit."""
    place_argument = re.compile(rf"\bplaceId[:\s]+{place_id}\b", re.I)
    if os.name == "nt":
        return [pid for pid, titles, command in windows_studio_processes()
                if (title in titles if title and titles else place_argument.search(command))]
    windows = mac_studio_windows() if title else None
    return [pid for pid, command in _mac_commands().items()
            if (title in windows[pid] if windows and pid in windows else place_argument.search(command))]


def _mac_commands(*, names_only=False):
    columns = "pid=,comm=" if names_only else "pid=,command="
    listing = subprocess.run(["/bin/ps", "-axww", "-o", columns], capture_output=True, text=True,
                             timeout=4, check=True).stdout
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
            (user32.PostMessageW, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
            (user32.GetWindow, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (user32.GetWindowTextLengthW, [wintypes.HWND], ctypes.c_int),
            (user32.GetWindowTextW, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int)):
        function.argtypes, function.restype = arguments, result
    return SimpleNamespace(ctypes=ctypes, wintypes=wintypes, kernel32=kernel32, user32=user32, ntdll=ntdll,
                           ProcessEntry=ProcessEntry, UnicodeString=UnicodeString, enum_proc=enum_proc,
                           invalid_handle=ctypes.c_void_p(-1).value)


def windows_alive(pid, *, strict=False):
    """An exited process whose handle is still held somewhere counts as gone."""
    api = _win32()
    handle = api.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
    if not handle:
        # Access denied: it exists, in an elevated or protected session.
        if strict and api.ctypes.get_last_error() != 87:  # ERROR_INVALID_PARAMETER for an absent PID
            raise _StudioUnsafe("Lost access to the original Studio process. Check permissions.")
        return api.ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        state = api.kernel32.WaitForSingleObject(handle, 0)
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


def _windows_windows(pids, *, strict):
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
            if api.user32.GetWindow(hwnd, GW_OWNER):
                return not strict
            if strict and not api.user32.IsWindowEnabled(hwnd):
                return False
            length = api.user32.GetWindowTextLengthW(hwnd)
            if not 0 < length <= 4096:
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

MAC_WINDOWS_SCRIPT = """
set output to ""
tell application "System Events"
    repeat with candidate in (every process whose name is "RobloxStudio")
        set processId to unix id of candidate
        set output to output & processId & tab & linefeed
        repeat with candidateWindow in (every window of candidate)
            try
                set output to output & processId & tab & ((name of candidateWindow) as text) & linefeed
            end try
        end repeat
    end repeat
end tell
return output
"""


def mac_studio_windows():
    """{pid: [window titles]} through System Events, which needs Accessibility for the terminal (as studio-save
    does). None when it cannot be read."""
    try:
        completed = subprocess.run(["/usr/bin/osascript", "-"], input=MAC_WINDOWS_SCRIPT, capture_output=True,
                                   text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    windows = {}
    for line in completed.stdout.splitlines():
        pid, _, title = line.partition("\t")
        if pid.strip().isdigit():
            titles = windows.setdefault(int(pid), [])
            if title.strip() and title != "missing value":
                titles.append(title)
    return windows


class _Unsaved(_StudioUnsafe):
    pass


@dataclass(frozen=True)
class _Window:
    pid: int
    started: int | float
    token: int | float  # HWND or NSRunningApplication.launchDate
    title: str


@contextmanager
def _windows_studio(pid):
    api = _win32()
    handle = api.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
    if not handle:
        raise _StudioUnsafe("Cannot access the Studio process. Check its permissions.")
    try:
        size = api.wintypes.DWORD(32768)
        path = api.ctypes.create_unicode_buffer(size.value)
        times = [api.wintypes.FILETIME() for _ in range(4)]
        if (not api.kernel32.QueryFullProcessImageNameW(handle, 0, path, api.ctypes.byref(size))
                or ntpath.basename(path.value).lower() != FocusGuard.STUDIO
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


# Both the menu and quit operate on an application, so reject extra windows and sheets.
MAC_ACTION_SCRIPT = """
ObjC.import("AppKit")
function run(argv) {
    const action = argv[0]
    const processes = Application("System Events").applicationProcesses.whose({name: "RobloxStudio"})()
    if (action === "quit" && argv[3] === "Roblox Studio" && processes.length !== 1) return "blocked"
    const rows = []
    let chosen = null
    function windowTitle(p) {
        const windows = p.windows()
        if (windows.length !== 1 || windows[0].subrole() !== "AXStandardWindow" ||
            windows[0].sheets().length !== 0) throw Error("Ambiguous Studio windows")
        return windows[0].name()
    }
    for (const p of processes) {
        const pid = p.unixId()
        const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(pid)
        if (ObjC.unwrap(app.bundleIdentifier) !== "com.Roblox.RobloxStudio") throw Error("Wrong app")
        const launch = app.launchDate.timeIntervalSince1970
        const title = windowTitle(p)
        rows.push([pid, launch, title])
        if (title === argv[3]) {
            if (chosen || pid !== Number(argv[1]) || launch !== Number(argv[2])) return "blocked"
            chosen = {app, p}
        }
    }
    if (action === "inspect") return JSON.stringify(rows)
    if (!chosen) return "blocked"
    const {app, p} = chosen
    let save
    if (action === "save") {
        const file = p.menuBars[0].menuBarItems.byName("File").menus[0]
        const items = file.menuItems.whose({name: "Save to Roblox"})()
        if (items.length !== 1 || !items[0].enabled()) return "blocked"
        save = items[0]
    }
    if (p.unixId() !== Number(argv[1]) || windowTitle(p) !== argv[3] || app.isTerminated) return "blocked"
    if (action === "quit") return app.terminate ? "requested" : "blocked"
    if (action !== "save" || save.name() !== "Save to Roblox") return "blocked"
    save.click()
    return "clicked"
}
"""


def _mac_action(action, target=None):
    arguments = [] if target is None else [str(target.pid), str(target.token), target.title]
    reply = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-", action, *arguments],
                           input=MAC_ACTION_SCRIPT, text=True, capture_output=True, timeout=6, check=True)
    value = reply.stdout.strip()
    if value == "blocked":
        raise _StudioUnsafe("Studio changed or is busy. Check the window and dismiss any dialogs.")
    return value


def _studio_windows():
    if os.name == "nt":
        commands = windows_processes(FocusGuard.STUDIO)
        if not all(commands.values()):
            raise _StudioUnsafe("An inaccessible Studio process may own this place. Check permissions.")
        windows = _windows_windows(commands, strict=True)
        if any(len(items) != 1 for items in windows.values()):
            raise _StudioUnsafe("Cannot identify a single window per Studio. Check dialogs and loading places.")
        return {pid: items[0] for pid, items in windows.items()}

    pids = _mac_commands(names_only=True)
    if not pids:
        return {}
    rows = json.loads(_mac_action("inspect"))
    if not isinstance(rows, list) or len(rows) != len(pids):
        raise _StudioUnsafe("Studio enumeration changed. Check macOS Accessibility and try again.")
    windows = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise _StudioUnsafe("Incomplete Studio window details.")
        pid, launch, title = row
        if (type(pid) is not int or pid not in pids or pid in windows or type(launch) not in (int, float)
                or not math.isfinite(launch) or launch <= 0 or not isinstance(title, str) or not title):
            raise _StudioUnsafe("Cannot identify Studio windows. Check macOS Accessibility.")
        windows[pid] = (launch, title)
    return windows


def _locate(title):
    windows = _studio_windows()
    if not windows:
        return None
    matches = [(pid, token) for pid, (token, name) in windows.items() if title and name == title]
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


def _session(workspace, place):
    if not callable(getattr(workspace, "connect", None)):
        raise _StudioUnsafe(_INSPECTION_NOTE)
    with workspace.connect() as connection:
        row = connection.execute("""
            SELECT session,epoch,snapshot_id,mode,complete,heartbeat,protocol_version,
                (SELECT max(rowid) FROM operations WHERE place=s.place) AS last_operation,
                (SELECT max(completed_at) FROM operations WHERE place=s.place AND state='applied') AS last_edit,
                EXISTS(SELECT 1 FROM operations WHERE place=s.place AND
                    (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0)))
                OR EXISTS(SELECT 1 FROM autosync WHERE place=s.place AND state NOT IN ('synced','package')) AS pending
            FROM sessions s WHERE place=?""", (place,)).fetchone()
    if not row:
        return None
    edit = (row["mode"] == "Edit" and row["protocol_version"] >= workspace.config.get("minimum_observer_protocol", 1)
            and not row["session"].startswith("tc"))
    return _Session(row["session"], row["epoch"], row["snapshot_id"], edit, bool(row["complete"]),
                    row["heartbeat"], (row["last_operation"], row["last_edit"]), bool(row["pending"]))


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
        raise _Unsaved("A script edit is pending or changed during the request. Resolve sync and check the save.")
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

    def verify(self, workspace, place):
        self.access.check_window(self.window)
        if _locate(self.window.title) != self.window:
            raise _StudioUnsafe("The original Studio process or window changed. Check the place before retrying.")
        state = _require_session(workspace, place, self.session)
        birth = self.window.started
        if os.name == "nt":
            birth = birth / 1e7 - 11644473600  # FILETIME to Unix seconds
        if state.heartbeat < birth:
            raise _StudioUnsafe("Studio started after the last plugin heartbeat. Wait for this place to reconnect.")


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
        if os.name != "nt" and not ended_empty and now >= inspect_at:
            # Only an explicit disconnect plus the original app's sole start window permits a second quit.
            state = _require_session(workspace, place, selection.session, exiting=True)
            if state.heartbeat == 0 and not state.complete:
                report.update("ending_empty_studio", pid=target.pid)
                home = replace(target, title="Roblox Studio")
                if _studio_windows() != {target.pid: (home.token, home.title)}:
                    raise _StudioUnsafe("Could not confirm an empty Studio start page. Inspect the open windows.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _StudioUnsafe("Timed out checking the Studio start page.")
                selection.access.mcp.timeout = min(remaining, selection.access.mcp.timeout)
                rows = _studio_rows(selection.access.mcp)
                if (len(rows) != 1 or not studio_session.start_page(rows[0])
                        or rows[0].get("pid", home.pid) != home.pid):
                    raise _StudioUnsafe("StudioMCP did not confirm a single empty start page. Check Studio.")
                state = _require_session(workspace, place, selection.session, exiting=True)
                if state.heartbeat or state.complete or time.monotonic() >= deadline:
                    raise _StudioUnsafe("Studio changed or timed out. Inspect the open window.")
                terminate(home)
                ended_empty = True
            inspect_at = time.monotonic() + 3
        time.sleep(min(CLOSE_POLL_SECONDS, max(0, deadline - time.monotonic())))

    cutoff = time.time()
    windows = _studio_windows()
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


def close_place(workspace, place, wait=45, *, progress=None):
    """Only closed and not_open authorize an observer reconnect.

    A saved version that follows the last script edit sent from here closes without a save. With no such
    edit on record that version proves nothing: save_place is asked once, and without it nothing closes."""
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("Studio close needs a finite, non-negative wait")
    result = {"place": place, "pids": []}
    with Progress("studio-close", place, progress) as report, ExitStack() as stack:
        try:
            report.update("locating_studio")
            place_id = workspace.config["places"][place]["place_id"]
            original = _session(workspace, place)
            title = place_window_title(workspace, place_id)
            target = _locate(title)
            if target is None:
                _require_absence(workspace, place, original)
                return {"place": place, "state": "not_open"}
            result["pids"] = [target.pid]
            _require_session(workspace, place, original)
            access = _studio_access(stack, place_id)
            if access is None:
                raise _StudioUnsafe(_CHECK_PLAY)
            access.verify()
            access.check_window(target)
            selection = _Selection(target, original, access)
            report.update("checking_saved_version")
            status = save_status(workspace, place)
            edits = _script_edits(status) if status.get("safe_to_close") is True else "pending"
            if edits == "none" and "save_place" not in access.tools:
                # No autosave or menu save is started here: there is no edit whose saved version could be awaited.
                result["save_status"] = status
                raise _Unsaved(_UNPROVEN_CLOSE)
            if edits != "saved":
                report.update("saving_before_close")
                selection.verify(workspace, place)
                saved = save_place(workspace, place, progress=progress, _selection=selection)
                if not isinstance(saved, dict) or saved.get("state") not in ("saved", "nothing_new"):
                    result["save"] = saved
                    raise _Unsaved("Save not confirmed. Inspect the saved version and Studio before retrying.")
                report.update("checking_saved_version")
                status = save_status(workspace, place)
                if status.get("safe_to_close") is not True:
                    result["save_status"] = status
                    raise _Unsaved("The last script edit is newer than the saved version.")
            version = status["latest_version"]
            if type(version) is not int or version < 1:
                raise _Unsaved("Cannot verify the saved version. Check the place in Studio.")
            report.update("requesting_close", attempt=1)
            access.verify()
            selection.verify(workspace, place)
            terminate(target)
            report.update("waiting_for_exit", attempt=1, timeout_seconds=wait)
            if _wait_for_exit(workspace, place, selection, wait, report):
                result["ended_empty_studio"] = [target.pid]
            result.update(state="closed", latest_version=version)
        except _StudioUnsafe as error:
            result.update(state="not_saved" if isinstance(error, _Unsaved) else "still_open", note=str(error))
        except _INSPECTION_ERRORS:
            result.update(state="still_open", note=_INSPECTION_NOTE)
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


def key_check(workspace):
    try:
        key = packages.read_key(workspace)
    except ValueError as error:
        return {"ok": False, "problem": str(error), "fix": KEY_HELP}
    try:
        info = packages.call(Request("https://apis.roblox.com/api-keys/v1/introspect", method="POST",
                                     data=_json.dumps({"apiKey": key}).encode(),
                                     headers={"Content-Type": "application/json"}))
    except RuntimeError as error:
        return {"ok": False, "problem": f"Roblox rejected the key: {error}", "fix": KEY_HELP}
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
    universe_ids = {name: universe_of(place["place_id"]) for name, place in workspace.config["places"].items()}
    universes = {str(universe) for universe in universe_ids.values()}
    if "*" not in allowed and not universes <= allowed:
        result["missing"].append(f"universe:write for universe {', '.join(sorted(universes - allowed))} (servers-restart)")
    for name, place in workspace.config["places"].items():
        try:
            window_title(key, place["place_id"], universe_ids[name])
            latest_saved_version(key, place["place_id"])
            result["places"][name] = "ok"
        except RuntimeError as error:
            result["places"][name] = str(error)[:200]
            result["missing"].append(f"access to place {name}")
    result["ok"] = not result["missing"]
    if result["missing"]:
        result["fix"] = (f"Edit the key \"{info.get('name')}\" at https://create.roblox.com/dashboard/credentials and fix: "
                         + "; ".join(result["missing"]) + ". Keep the same file; run key-check again afterwards.")
    return result
