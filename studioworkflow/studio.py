"""Open, save, close and (only when asked) publish places in Roblox Studio; restart live servers."""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import gzip
import json
import os
import platform
import queue
import re
import signal
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
import json as _json
from urllib.request import Request, urlopen
from urllib.parse import urlencode

from . import packages, publication
from .bridge import lock_file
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
    return workspace.state / f"studio-closed-{place}"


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
        closed_at = float(closed_marker(workspace, place).read_text())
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
        row = connection.execute("SELECT max(completed_at) AS at FROM operations WHERE place=? AND state='applied'",
                                 (place,)).fetchone()
    last_edit = row["at"] if row and row["at"] else None
    safe = last_edit is None or saved_at > last_edit
    return {"place": place, "latest_version": int(latest["path"].rsplit("/", 1)[-1]),
            "saved_seconds_ago": round(time.time() - saved_at), "last_script_edit_seconds_ago":
            round(time.time() - last_edit) if last_edit else None,
            "safe_to_close": safe,
            "note": "Covers script edits sent by StudioWorkflow; instance edits made in Studio are saved by the same autosave"
            if safe else "Wait for the next Team Create autosave (every few minutes) before closing Studio"}


SAVE_SCRIPT = """
on run arguments
    set windowTitle to item 1 of arguments
    set itemName to item 2 of arguments
    tell application "System Events"
        repeat with candidate in (every process whose name is "RobloxStudio")
            if exists (first window of candidate whose name is windowTitle) then
                tell candidate
                    set saveItem to menu item itemName of menu 1 of menu bar item "File" of menu bar 1
                    if name of saveItem is not itemName then error "unexpected menu item"
                    click saveItem
                end tell
                return "clicked"
            end if
        end repeat
    end tell
    return "not-open"
end run
"""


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


def click_file_menu(title, item):
    completed = subprocess.run(["osascript", "-", title, item], input=SAVE_SCRIPT, capture_output=True, text=True,
                               timeout=30)
    if completed.returncode != 0:
        raise RuntimeError(f"Could not click {item}: " + completed.stderr.strip()[-300:])
    return completed.stdout.strip() == "clicked"


def studio_mcp_command():
    """StudioMCP speaks JSON-RPC on stdio; its save_place saves without touching the window."""
    if os.name != "nt":
        return None
    from .installation import local_app_data
    for base in (str(local_app_data() or ""), os.environ.get("LOCALAPPDATA", "")):
        launcher = os.path.join(base, "Roblox", "mcp.bat")
        if base and os.path.isfile(launcher):
            return ["cmd", "/c", launcher]
    return None


class StudioMCP:
    def __init__(self, command, timeout=120):
        self.timeout = timeout
        self.lines = queue.Queue()
        self.next_id = 0
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", creationflags=flags)
        threading.Thread(target=self.read_lines, daemon=True).start()

    def read_lines(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message):
        self.process.stdin.write(_json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def request(self, method, params):
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                line = self.lines.get(timeout=max(deadline - time.monotonic(), 0.1))
            except queue.Empty:
                raise TimeoutError(f"StudioMCP did not answer {method} in {self.timeout}s") from None
            if line is None:
                raise RuntimeError("StudioMCP exited")
            try:
                message = _json.loads(line)
            except ValueError:
                continue
            if message.get("id") != self.next_id:
                continue
            if "error" in message:
                raise RuntimeError(f"StudioMCP {method}: {message['error'].get('message')}")
            return message["result"]

    def call_tool(self, name, arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        text = "".join(part.get("text", "") for part in result.get("content") or [] if part.get("type") == "text")
        if result.get("isError"):
            raise RuntimeError(f"StudioMCP {name}: {text[:300]}")
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        return _json.loads(text)

    def __enter__(self):
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "studioworkflow", "version": "1"}})
        self.send({"method": "notifications/initialized"})
        return self

    def __exit__(self, *_):
        self.process.terminate()


MCP_STATES = {"Saved": "saved", "NotNeeded": "nothing_new", "NeedsUserAction": "needs_user_action",
              "Busy": "busy", "Failed": "failed"}


def mcp_save(place, place_id, notes=None, *, progress=None):
    """None when StudioMCP is unavailable."""
    command = studio_mcp_command()
    if command is None:
        return None
    with StudioMCP(command) as mcp:
        if progress:
            progress("locating_studio", via="studio-mcp")
        studios = [s for s in mcp.call_tool("list_roblox_studios", {}).get("studios") or []
                   if s.get("placeId") == place_id]
        if not studios:
            return {"place": place, "state": "not_open", "via": "studio-mcp"}
        arguments = {"studio_id": studios[0]["id"]} | ({"notes": notes} if notes else {})
        if progress:
            progress("saving", via="studio-mcp")
        saved = mcp.call_tool("save_place", arguments)
    result = {"place": place, "state": MCP_STATES.get(saved.get("status"), "failed"), "via": "studio-mcp"}
    for field in ("version", "message", "notesSaved", "notesError"):
        if saved.get(field) is not None:
            result[field] = saved[field]
    return result


def save_place(workspace, place, wait=90, notes=None, *, progress=None):
    """Never publishes. Uses StudioMCP on Windows (no focus change), File > Save to Roblox on macOS,
    and otherwise waits for the Team Create autosave."""
    with Progress("studio-save", place, progress) as report:
        place_id = workspace.config["places"][place]["place_id"]
        report.update("connecting_studio_mcp")
        try:
            saved = mcp_save(place, place_id, notes, progress=report.update)
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            saved = None
            fallback = f"StudioMCP unavailable ({error}); waited for the Team Create autosave instead"
        else:
            fallback = "StudioMCP not found; waited for the Team Create autosave instead"
        if saved is not None:
            report.update(saved["state"])
            return saved
        if platform.system() != "Darwin":
            report.update("waiting_for_autosave", timeout_seconds=max(wait, 300))
            result = wait_for_autosave(workspace, place, max(wait, 300)) | {"note": fallback}
            report.update(result["state"])
            return result
        report.update("locating_studio", via="file_menu")
        key = packages.read_key(workspace)
        title, _ = window_title(key, place_id)
        before = latest_saved_version(key, place_id)
        report.update("saving", via="file_menu")
        if not click_file_menu(title, "Save to Roblox"):
            return {"place": place, "state": "not_open", "window": title}
        report.update("waiting_for_saved_version", previous_version=before, timeout_seconds=wait)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            time.sleep(3)
            after = latest_saved_version(key, place_id)
            if after > before:
                report.update("saved", version=after)
                return {"place": place, "state": "saved", "version": after, "previous_version": before}
        report.update("nothing_new")
        return {"place": place, "state": "nothing_new", "previous_version": before,
                "note": "No new version: Team Create had already autosaved every change, or a Studio dialog is waiting"}


def wait_for_autosave(workspace, place, wait=300):
    deadline = time.monotonic() + wait
    status = save_status(workspace, place)
    while not status["safe_to_close"] and time.monotonic() < deadline:
        time.sleep(15)
        status = save_status(workspace, place)
    return {"place": place, "state": "saved" if status["safe_to_close"] else "not_saved",
            "version": status["latest_version"], "save_status": status}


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
    place_argument = re.compile(rf"\bplaceId[:\s]+{place_id}\b", re.I)
    if os.name == "nt":
        return [pid for pid, titles, command in windows_studio_processes()
                if place_argument.search(command) or (title and title in titles)]
    listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    # A Studio opened by hand has no placeId argument, and one launched for a place can open another
    # from its start page, so the window title decides which place it has.
    windows = mac_studio_windows() if title else None
    pids = []
    for line in listing.splitlines():
        fields = line.split(None, 1)
        if len(fields) < 2 or not fields[0].isdigit():
            continue
        pid, command = int(fields[0]), fields[1]
        if not MAC_STUDIO_BINARY.search(command) or "StudioMCP" in command or "CrashHandler" in command:
            continue
        if pid in (windows or {}):
            if title in windows[pid]:
                pids.append(pid)
        elif place_argument.search(command):
            pids.append(pid)
    return pids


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
            (kernel32.WaitForSingleObject, [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            (kernel32.CreateToolhelp32Snapshot, [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            (kernel32.Process32FirstW, [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
            (kernel32.Process32NextW, [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
            (ntdll.NtQueryInformationProcess, [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                                               ctypes.POINTER(wintypes.ULONG)], wintypes.LONG),
            (user32.EnumWindows, [enum_proc, wintypes.LPARAM], wintypes.BOOL),
            (user32.GetWindowThreadProcessId, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            (user32.IsWindowVisible, [wintypes.HWND], wintypes.BOOL),
            (user32.GetWindow, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (user32.GetWindowTextLengthW, [wintypes.HWND], ctypes.c_int),
            (user32.GetWindowTextW, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int)):
        function.argtypes, function.restype = arguments, result
    return SimpleNamespace(ctypes=ctypes, wintypes=wintypes, kernel32=kernel32, user32=user32, ntdll=ntdll,
                           ProcessEntry=ProcessEntry, UnicodeString=UnicodeString, enum_proc=enum_proc,
                           invalid_handle=ctypes.c_void_p(-1).value)


def windows_alive(pid):
    """An exited process whose handle is still held somewhere counts as gone."""
    api = _win32()
    handle = api.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
    if not handle:
        # Access denied: it exists, in an elevated or protected session.
        return api.ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        return api.kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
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
        while found:
            if entry.szExeFile.lower() == image.lower():
                pids.append(entry.th32ProcessID)
            found = api.kernel32.Process32NextW(snapshot, api.ctypes.byref(entry))
    finally:
        api.kernel32.CloseHandle(snapshot)
    return {pid: windows_command_line(api, pid) for pid in pids}


def windows_window_titles(pids):
    """{pid: [titles]} of visible unowned top-level windows, the ones Get-Process takes MainWindowTitle from."""
    api = _win32()
    titles = {pid: [] for pid in pids}

    def collect(hwnd, _):
        pid = api.wintypes.DWORD()
        api.user32.GetWindowThreadProcessId(hwnd, api.ctypes.byref(pid))
        if pid.value in titles and api.user32.IsWindowVisible(hwnd) and not api.user32.GetWindow(hwnd, GW_OWNER):
            length = api.user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buffer = api.ctypes.create_unicode_buffer(length + 1)
                api.user32.GetWindowTextW(hwnd, buffer, length + 1)
                if buffer.value:
                    titles[pid.value].append(buffer.value)
        return True

    if titles:
        api.user32.EnumWindows(api.enum_proc(collect), 0)
    return titles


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
        completed = subprocess.run(["osascript", "-"], input=MAC_WINDOWS_SCRIPT, capture_output=True, text=True,
                                   timeout=20)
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


def terminate(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True, timeout=15)
        return
    script = f'ObjC.import("AppKit"); $.NSRunningApplication.runningApplicationWithProcessIdentifier({pid}).terminate'
    subprocess.run(["osascript", "-l", "JavaScript", "-e", script], capture_output=True, timeout=15)


def end_process(pid, force=False):
    """Only for a Studio whose place already closed. SIGTERM, or SIGKILL when force."""
    try:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def mac_place_closed(pid, title, was_connected, workspace, place):
    """Its window is gone or its plugin stopped heartbeating. On macOS Studio answers a quit by closing the
    place and staying on its start page, still using RAM and CPU."""
    windows = mac_studio_windows() if title else None
    if windows is not None and pid in windows:
        return title not in windows[pid]
    return was_connected and not plugin_connected(workspace, place)


def alive(pid):
    if os.name == "nt":
        return windows_alive(pid)
    try:
        os.kill(pid, 0)  # signal 0 only checks that the process exists
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists but belongs to another user
    return True


CLOSE_POLL_SECONDS = 0.25  # alive() is a cheap system call


def close_place(workspace, place, wait=45, *, progress=None):
    """Quits only this place's Studio. A signal (macOS) is sent only after the place has closed in it,
    never while the place is open."""
    with Progress("studio-close", place, progress) as report:
        report.update("locating_studio")
        place_id = workspace.config["places"][place]["place_id"]
        title = place_window_title(workspace, place_id)
        pids = studio_pids(place_id, title)
        if not pids:
            return {"place": place, "state": "not_open"}
        was_connected = plugin_connected(workspace, place)
        report.update("checking_saved_version")
        status = save_status(workspace, place)
        if not status["safe_to_close"]:
            report.update("saving_before_close")
            save_place(workspace, place, progress=progress)
            report.update("checking_saved_version")
            status = save_status(workspace, place)
            if not status["safe_to_close"]:
                report.update("not_saved")
                return {"place": place, "state": "not_saved", "pids": pids, "save_status": status,
                        "note": "Not closed: the last script edit is newer than the saved version"}
        ended = {}  # macOS, pid to the time it was signalled

        def end_empty_studios():
            if os.name == "nt":
                return
            now = time.monotonic()
            for pid in pids:
                if not alive(pid):
                    continue
                if pid in ended:
                    if now - ended[pid] >= 10:
                        end_process(pid, force=True)  # the place is already closed: nothing left to save
                elif mac_place_closed(pid, title, was_connected, workspace, place):
                    report.update("ending_empty_studio", pid=pid)
                    end_process(pid)
                    ended[pid] = now

        for attempt in range(2):  # the second one closes the empty "Roblox Studio" shell left behind
            report.update("requesting_close", attempt=attempt + 1)
            for pid in pids:
                if alive(pid) and pid not in ended:
                    terminate(pid)
            report.update("waiting_for_exit", attempt=attempt + 1, timeout_seconds=wait)
            deadline = time.monotonic() + wait
            next_check = time.monotonic() + 3
            while time.monotonic() < deadline and any(alive(p) for p in pids):
                time.sleep(CLOSE_POLL_SECONDS)
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + 3
                    end_empty_studios()
            if any(alive(p) for p in pids):
                end_empty_studios()
                if ended:
                    time.sleep(1)
            if not any(alive(p) for p in pids):
                report.update("closed")
                write_closed_marker(workspace, place)
                result = {"place": place, "state": "closed", "pids": pids, "latest_version": status["latest_version"]}
                if ended:
                    result["ended_empty_studio"] = sorted(ended)
                return result
        report.update("still_open")
        return {"place": place, "state": "still_open", "pids": [p for p in pids if alive(p)],
                "note": "Studio is probably showing a dialog; check it instead of forcing"
                        + ("" if os.name == "nt" else ". On macOS, allow the terminal in System Settings > Privacy & "
                           "Security > Accessibility so studio-close can tell when only the start page is left")}


def write_closed_marker(workspace, place):
    """Heartbeats older than this marker no longer mean the place is open (see plugin_connected)."""
    try:
        closed_marker(workspace, place).write_text(repr(time.time()))
    except OSError:
        pass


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
