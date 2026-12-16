"""StudioWorkflow MCP server over stdio: script sync, the live Team Create DataModel, Studio and Open Cloud.

Run: python -m studioworkflow.mcp --root GAME_FOLDER (a projects catalog folder serves every registered game).
"""

from __future__ import annotations

import atexit
import contextlib
import functools
import http.client
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import binaries
from .config import read_config

PROTOCOL_VERSION = "2025-06-18"
REPOSITORY = Path(__file__).resolve().parent.parent
LIVE_STATES = ("live", "joining", "reconnecting", "starting")
TERMINAL_OPERATION_STATES = {"applied", "rejected", "expired", "uncertain"}
MAX_OUTPUT = 60_000
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Windows retries a refused loopback connect for about 2 s. A short connect timeout makes a dead bridge
# fail fast; a busy one still completes the handshake.
BRIDGE_CONNECT_SECONDS = 0.3
BRIDGE_REPLY_SECONDS = 2


class ToolError(Exception):
    pass


class NotLive(ToolError):
    def __init__(self, detail):
        self.detail = detail
        super().__init__(f"The Team Create observer is not live for this place ({detail}). Call connect first. While "
                         "Roblox Studio has the place open connect refuses (take_over would disconnect the user's "
                         "Studio): ask the user to close Studio, or work on a file instead (rbxl_query file=, "
                         'play_test file= or source="saved").')


# --- workspace access ---

class Game:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.config = read_config(self.root)
        self.state = self.root / ".studio-workflow"
        self._cloud = None
        self._studio = None
        self._studio_tools = None

    def place(self, name):
        places = list(self.config["places"])
        if not name:
            if len(places) != 1:
                raise ToolError(f"Choose a place: {', '.join(places)}")
            return places[0]
        if name not in self.config["places"]:
            raise ToolError(f"Unknown place {name!r}; configured: {', '.join(places)}")
        return name

    def place_id(self, place):
        return self.config["places"][place]["place_id"]

    def universe(self, place):
        place_id = self.place_id(place)
        cache = self.state / f"tc-universe-{place_id}"
        try:
            return int(cache.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pass
        from .studio import universe_of
        universe = universe_of(place_id)
        cache.write_text(str(universe), encoding="utf-8")
        return universe

    def cli(self, *arguments):
        return run_cli(self.root, *arguments)

    def key(self):
        return (self.state / "key").read_text(encoding="utf-8").strip()

    def bridge_health(self):
        headers = {"X-Studio-Workflow-Key": self.key()}
        connection = http.client.HTTPConnection("127.0.0.1", self.config["port"], timeout=BRIDGE_CONNECT_SECONDS)
        try:
            connection.connect()
            connection.sock.settimeout(BRIDGE_REPLY_SECONDS)
            connection.request("GET", "/health", headers=headers)
            response = connection.getresponse()
            return json.load(response) if response.status == 200 else None
        except (OSError, ValueError, http.client.HTTPException):
            return None
        finally:
            connection.close()

    def bridge_alive(self):
        return self.bridge_health() is not None

    def version_warnings(self, health):
        from . import code_fingerprint
        from .installation import plugin_state
        warnings = []
        code = (health or {}).get("code") or {}
        if health is not None and code.get("fingerprint") != code_fingerprint():
            warnings.append(f"The sync bridge runs other StudioWorkflow code ({code.get('module_directory', 'an older copy')}); "
                            "call update to restart it on this version")
        try:
            plugin = plugin_state(self.root)
        except (OSError, ValueError, KeyError):
            plugin = {"installed": False}
        if plugin["installed"] and not plugin["current"]:
            warnings.append("The Studio plugin is older than this StudioWorkflow; call update, then reopen the place in Studio")
        if observer_binary_stale():
            warnings.append("studioworkflow-tc is older than its source (new tools answer 'unknown op'); connect rebuilds "
                            f"it when no observer runs, or {binaries.build_hint(REPOSITORY)}")
        return warnings

    def ensure_bridge(self):
        if self.bridge_alive():
            return False
        with (self.state / "mcp-bridge.log").open("ab") as log:
            spawn([sys.executable, "-m", "studioworkflow", "--root", str(self.root), "run"], log)
        deadline = time.monotonic() + 20
        delays = backoff(0.5)
        while time.monotonic() < deadline:
            if self.bridge_alive():
                return True
            pause(delays, deadline)
        raise ToolError(f"The StudioWorkflow bridge did not start within 20 s; see {self.state / 'mcp-bridge.log'}, "
                        "fix what it reports, then call status")

    def observer_status(self, place):
        try:
            status = json.loads((self.state / f"tc-{place}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"state": "not-started"}
        if status.get("state") in LIVE_STATES and not process_matches(status):
            status["state"] = "exited"
        return status

    def live(self, place, operation, **fields):
        status = self.observer_status(place)
        if status.get("state") == "live" and not status.get("api_port"):
            raise ToolError(f"The Team Create observer is live but its instance API did not start (see "
                            f".studio-workflow/tc-{place}.log); call disconnect, then connect again.")
        if status.get("state") != "live":
            raise NotLive(", ".join(f"{key}: {status[key]}" for key in ("state", "last_error") if status.get(key)))
        body = json.dumps({"op": operation, **{k: v for k, v in fields.items() if v is not None}}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{status['api_port']}/", data=body, method="POST",
                                         headers={"X-Studio-Workflow-Key": self.key(), "Content-Type": "application/json"})
        try:
            with loopback_opener().open(request, timeout=70) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read()).get("error")
            except ValueError:
                message = None
            raise ToolError(message or f"observer API returned {error.code}") from error
        except OSError as error:
            raise ToolError(f"observer API unreachable: {error}. Call status (the observer may have exited), "
                            "then connect again") from error

    def cloud(self):
        if self._cloud is None:
            from .opencloud import OpenCloud
            self._cloud = OpenCloud(SimpleWorkspace(self))
        return self._cloud

    # --- Studio's own MCP server ---

    def studio(self):
        from .studio import StudioMCP, studio_mcp_command
        if self._studio is not None and self._studio.process.poll() is None:
            return self._studio
        command = studio_mcp_command()
        if command is None:
            raise ToolError("Roblox Studio's MCP server (StudioMCP, Windows) is not installed")
        self._studio = StudioMCP(command, timeout=120).__enter__()
        self._studio_tools = None
        return self._studio

    def studio_tools(self, refresh=False):
        if self._studio_tools is None or refresh:
            self._studio_tools = self.studio().request("tools/list", {}).get("tools", [])
        return self._studio_tools

    def close(self):
        if self._studio is not None:
            with contextlib.suppress(Exception):
                self._studio.__exit__()


@functools.lru_cache(maxsize=1)
def loopback_opener():
    """No proxies, or urlopen sends loopback calls to HTTP_PROXY. Cached because building an opener loads the
    system certificates, about 30 ms on Windows."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def run_cli(root, *arguments):
    from . import __main__ as cli
    try:
        args = cli.parser().parse_args(["--root", str(root), *map(str, arguments)])
    except SystemExit as error:
        raise ToolError(f"invalid arguments for {arguments[0]}") from error
    with contextlib.redirect_stdout(io.StringIO()):
        result = cli.execute(args)
    return result if result is not None else {}


class Catalog:
    """Routes tool calls to the workspaces registered in studio-workflows.json."""

    def __init__(self, root: Path):
        from .projects import Projects
        self.root = root.resolve()
        self.projects = Projects(self.root)
        self._games = {}

    def game(self, project):
        projects = self.projects.read()
        if project not in projects:
            raise ToolError(f"Unknown project {project!r}; registered: {', '.join(sorted(projects)) or 'none'}")
        if project not in self._games:
            self._games[project] = Game(Path(projects[project]["root"]))
        return self._games[project]

    def targets(self):
        pairs = []
        for project, entry in sorted(self.projects.read().items()):
            try:
                places = read_config(Path(entry["root"]))["places"]
            except Exception:
                continue
            pairs += [(project, alias) for alias in places]
        return pairs

    def route(self, place):
        """Accepts project/alias, a bare alias unique across projects, or a project name."""
        if place and "/" in place:
            project, alias = place.split("/", 1)
            return self.game(project), alias
        targets = self.targets()
        labels = ", ".join(f"{p}/{a}" for p, a in targets) or "none"
        if place:
            by_alias = [project for project, alias in targets if alias == place]
            if len(by_alias) > 1:
                raise ToolError(f"{place!r} is in several projects; use project/alias: {labels}")
            if by_alias:
                return self.game(by_alias[0]), place
            if place in {project for project, _ in targets}:
                return self.game(place), None
            raise ToolError(f"Unknown place {place!r}; available: {labels}")
        projects = {t[0] for t in targets}
        if len(projects) != 1:
            raise ToolError(f"Choose a place (project/alias): {labels}")
        return self.game(projects.pop()), None

    def close(self):
        for game in self._games.values():
            game.close()


def catalog_status(catalog, a):
    if a.get("place"):
        game, alias = catalog.route(a["place"])
        return tool_status(game, {"place": alias} if alias else {})
    result = {"catalog": str(catalog.root), "projects": {}}
    for project in sorted({p for p, _ in catalog.targets()}):
        try:
            result["projects"][project] = tool_status(catalog.game(project), {})
        except Exception as error:
            result["projects"][project] = {"error": f"{type(error).__name__}: {error}"}
    return result


def slug(text, default):
    value = re.sub(r"[^a-z0-9_-]+", "-", text.lower()).strip("-_")
    value = re.sub(r"^[^a-z]+", "", value)[:40].rstrip("-_")
    return value or default


def tool_setup(target, a):
    default = (target.start if isinstance(target, Unconfigured)
               else None if isinstance(target, Catalog) else target.root)
    folder = Path(a["folder"]).expanduser() if a.get("folder") else default
    if folder is None:
        raise ToolError("folder is required in a projects catalog (the game folder to set up)")
    folder = folder.resolve()
    places = [p.strip() for p in str(a.get("places") or "").split(",") if p.strip()]
    if a.get("place_id"):
        places.append(f"{slug(a.get('alias') or folder.name, 'main')}={int(a['place_id'])}")
    if not places and not (folder / "studio-workflow.json").is_file():
        raise ToolError("Give place_id (the number in roblox.com/games/<id>, or print(game.PlaceId) in Studio) "
                        "or places as alias=PLACE_ID,...")
    folder.mkdir(parents=True, exist_ok=True)
    arguments = ["init", "--agent", "none"]
    for place in places:
        arguments += ["--place", place]
    if a.get("key_file"):
        arguments += ["--package-key-file", str(Path(a["key_file"]).expanduser().resolve())]
    if a.get("startup"):
        arguments.append("--startup")
    result = run_cli(folder, *arguments)
    if isinstance(target, Catalog):
        name = slug(a.get("project") or folder.name, "game")
        result["project"] = run_cli(target.root, "projects", "add", name, folder)
    elif isinstance(target, Unconfigured):
        target.resolved = Game(folder)
        if folder != target.start:
            remember_workspace(target.start, folder)
    elif target.root == folder:
        target.config = read_config(folder)
    try:
        observer_binary()
        result["team_create_observer"] = "ready"
    except ToolError as error:
        result["team_create_observer"] = str(error)
    result["next"] = ("Call status, then connect to work without Studio. If Roblox Studio is running, restart it once so "
                      "the StudioWorkflow plugin loads (it syncs while Studio has the place open).")
    return result


def call_tool(target, name, arguments):
    if isinstance(target, Unconfigured) and target.resolved is not None:
        target = target.resolved
    function = TOOLS[name][0]
    if name == "setup":
        return function(target, arguments)
    if not isinstance(target, Catalog):
        return function(target, arguments)
    if name == "status":
        return catalog_status(target, arguments)
    game, alias = target.route(arguments.get("place"))
    arguments = {**arguments}
    if alias:
        arguments["place"] = alias
    else:
        arguments.pop("place", None)
    return function(game, arguments)


class SimpleWorkspace:
    def __init__(self, game):
        self.config = game.config
        self.root = game.root


def spawn(command, log):
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=flags, close_fds=True)
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    # Own WinDLL so these argtypes do not leak into other users of ctypes.windll.
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessId.argtypes = (wintypes.HANDLE,)
    _kernel32.GetProcessId.restype = wintypes.DWORD
    _kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL

    class _ProcessEntry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for _step in (_kernel32.Process32FirstW, _kernel32.Process32NextW):
        _step.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
        _step.restype = wintypes.BOOL


def _windows_pid_listed(pid):
    """The tasklist view, which leaves out exited processes still held open. About 15 ms, so only the rare path
    calls it."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == _INVALID_HANDLE:
        return True  # unknown; a false "gone" could start a second Team Create session
    try:
        entry = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry))
        found = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32ProcessID == pid:
                return True
            found = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        return False
    finally:
        _kernel32.CloseHandle(snapshot)


def _windows_pid_alive(pid):
    handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # Access denied means a more privileged account's process, which may have exited but still be held open.
        return ctypes.get_last_error() == 5 and _windows_pid_listed(pid)
    try:
        if _kernel32.GetProcessId(handle) != pid:  # Windows ignores the low two PID bits, so 4 to 7 open one process
            return False
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True  # a false "gone" could start a second Team Create session
        return code.value == 259  # STILL_ACTIVE; an exited process stays openable while a handle is held
    finally:
        _kernel32.CloseHandle(handle)


def pid_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        return pid <= 0xFFFFFFFF and _windows_pid_alive(pid)  # tasklist costs about 0.4 s per call
    try:
        os.kill(pid, 0)
        return True
    except (OSError, OverflowError):  # a pid beyond pid_t comes from a corrupt state file
        return False


if os.name == "nt":
    _kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                     ctypes.POINTER(wintypes.DWORD))
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL


def _windows_identity(pid):
    handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None, None
    try:
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        name = (os.path.basename(buffer.value)
                if _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)) else None)
        times = [wintypes.FILETIME() for _ in range(4)]
        created = None
        if _kernel32.GetProcessTimes(handle, *map(ctypes.byref, times)):
            ticks = times[0].dwHighDateTime << 32 | times[0].dwLowDateTime  # 100 ns since 1601
            created = ticks / 1e7 - 11644473600
        return name, created
    finally:
        _kernel32.CloseHandle(handle)


def process_identity(pid):
    """(exe name, start time in Unix seconds), or None when not running. Either part may be None when unreadable."""
    if not pid_alive(pid):
        return None
    if os.name == "nt":
        return _windows_identity(pid)
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe")), None
    except OSError:
        return None, None


# Starting later than the recorded time by more than this means the PID was reused.
PROCESS_START_TOLERANCE_SECONDS = 5


def process_matches(record):
    """Windows reuses PIDs right away, so also match the exe name and start time when we have them."""
    identity = process_identity(record.get("pid"))
    if identity is None:
        return False
    name, created = identity
    exe = record.get("exe")
    if isinstance(exe, str) and exe and name and name.lower() != exe.lower():
        return False
    started = record.get("started")
    if (created is not None and isinstance(started, (int, float)) and not isinstance(started, bool)
            and created > started + PROCESS_START_TOLERANCE_SECONDS):
        return False
    return True


# --- shared observer leases ---
# Every MCP server that connected holds a lease. disconnect stops the observer only when no lease is left.

def lease_directory(game, place):
    return game.state / f"tc-{place}.users"


def hold_lease(game, place):
    """Returns how many live servers hold a lease now, this one included."""
    directory = lease_directory(game, place)
    directory.mkdir(parents=True, exist_ok=True)
    name, created = process_identity(os.getpid()) or (None, None)
    # Use the real exe name: on Linux sys.executable is often a symlink (python -> python3.11).
    record = {"pid": os.getpid(), "started": created if created is not None else time.time(),
              "exe": name or os.path.basename(sys.executable)}
    (directory / f"{os.getpid()}.json").write_text(json.dumps(record), encoding="utf-8")
    return len(live_leases(game, place))


def live_leases(game, place, *, exclude_self=False):
    """Also deletes the leases of servers that exited."""
    holders = []
    directory = lease_directory(game, place)
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = {}
        if not isinstance(record, dict) or not process_matches(record):
            path.unlink(missing_ok=True)
            continue
        if not (exclude_self and record.get("pid") == os.getpid()):
            holders.append(record)
    return holders


def release_lease(game, place):
    (lease_directory(game, place) / f"{os.getpid()}.json").unlink(missing_ok=True)


def clear_leases(game, place):
    directory = lease_directory(game, place)
    for path in directory.glob("*.json") if directory.is_dir() else []:
        path.unlink(missing_ok=True)


# --- observer binary freshness ---

OBSERVER_SOURCES = ("src/**/*.rs", "Cargo.toml", "Cargo.lock")


def observer_build_age():
    """(binary mtime, newest source mtime, last time known current), or None.
    cargo leaves the binary untouched when only another binary's source changed, so our build stamp counts too."""
    if os.environ.get("STUDIOWORKFLOW_TC") or binaries.prebuilt.installed("studioworkflow-tc.exe"):
        return None
    found = binaries.built("studioworkflow-tc", REPOSITORY)
    if found is None:
        return None
    tc = REPOSITORY / "tc"
    try:
        sources = [path.stat().st_mtime for pattern in OBSERVER_SOURCES for path in tc.glob(pattern)]
    except OSError:
        return None
    if not sources:
        return None
    return found[1], max(sources), max(found[1], binaries.checked(found[0], REPOSITORY))


def observer_binary_stale():
    age = observer_build_age()
    return bool(age and age[1] > age[2])


# A cold build takes about ten minutes and clients give up on a call after about one. cargo keeps running
# detached and a later connect picks up the result.
REBUILD_WAIT_SECONDS = 15
REBUILD = {}


def rebuild_observer(log_path, wait=REBUILD_WAIT_SECONDS):
    """Returns ("built", None), ("running", seconds so far) or ("failed", why)."""
    process = REBUILD.get("process")
    if process is None:
        cargo = shutil.which("cargo")
        if cargo is None:
            return "failed", "cargo is not installed"
        command = [cargo, "build", "--release", "--manifest-path", str(REPOSITORY / "tc" / "Cargo.toml")]
        try:
            with open(log_path, "wb") as log:
                process = spawn(command, log)
        except OSError as error:
            return "failed", str(error)
        REBUILD.update(process=process, log=Path(log_path), started=time.monotonic())
    deadline = time.monotonic() + max(0.0, wait)
    delays = backoff(1.0)
    while process.poll() is None:
        if time.monotonic() >= deadline:
            return "running", round(time.monotonic() - REBUILD["started"])
        pause(delays, deadline)
    log = REBUILD["log"]
    REBUILD.clear()
    if process.returncode != 0:
        try:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        errors = [line for line in lines if line.startswith("error")] or lines
        return "failed", " | ".join(errors[-3:]) or f"cargo exited with code {process.returncode}"
    binaries.stamp(REPOSITORY)
    return "built", None


def backoff(longest, first=0.1):
    delay = first
    while True:
        yield delay
        delay = min(longest, delay * 2)


def pause(delays, deadline, spent=0.0):
    """Sleeps at least as long as the last poll took (spent), so slow polls on a large place use at most half
    the time."""
    time.sleep(max(0.0, min(max(next(delays), spent), deadline - time.monotonic())))


def observer_binary():
    try:
        return binaries.cargo_binary("studioworkflow-tc", REPOSITORY, shutil.which)
    except RuntimeError as error:
        raise ToolError(str(error)) from error


def relative_path(path):
    if not isinstance(path, str) or not path:
        raise ToolError("path is required (relative to studio/<place>/Files)")
    path = path.replace("\\", "/")
    return path.split("/Files/", 1)[1] if "/Files/" in path else path


def require_confirm(arguments, what):
    if arguments.get("confirm") is not True:
        raise ToolError(f"{what} Repeat the call with confirm: true only after the user explicitly asked for it.")


# --- session tools ---

def summarize_observer(status):
    keys = ("state", "mode", "scripts", "instances", "collaborators", "last_write", "bridge_error", "last_error",
            "last_warning", "join_stage")
    return {key: status[key] for key in keys if status.get(key) not in (None, [], "")}


def tool_update(game, a):
    from .installation import update
    try:
        return update(game.root, restart=a.get("restart", True))
    except (OSError, ValueError) as error:
        raise ToolError(str(error)) from error


def reusable_status(health, places):
    """Reuse the status /health already computed, but only if the bridge runs this exact code and knows every
    place. None means ask for it again."""
    from . import code_fingerprint
    status = health.get("status") if isinstance(health, dict) else None
    code = health.get("code") if isinstance(health, dict) else None
    if (not isinstance(status, dict) or not isinstance(code, dict) or code.get("fingerprint") != code_fingerprint()
            or any(not isinstance(status.get(place), dict) for place in places)):
        return None
    return status


def tool_status(game, a):
    places = [game.place(a.get("place"))] if a.get("place") else list(game.config["places"])
    health = game.bridge_health()
    bridge_up = health is not None
    bridge = {}
    if bridge_up:
        bridge = reusable_status(health, places)
        if bridge is None:
            bridge = game.cli("status")
    result = {"bridge_running": bridge_up, "places": {}}
    warnings = game.version_warnings(health)
    if warnings:
        result["warnings"] = warnings
    if not bridge_up:
        result["next"] = ("The sync bridge is not running, so saved files are not sent: connect (or studio "
                          "action=open) starts it")
    for place in places:
        info = bridge.get(place, {}) if isinstance(bridge, dict) else {}
        issues = [i for i in info.get("sync_issues") or [] if i.get("direction") != "same_source"]
        observer = game.observer_status(place)
        outdated = observer_outdated(observer)
        heartbeat = info.get("heartbeat_age_seconds")
        fresh = isinstance(heartbeat, (int, float)) and heartbeat < game.config.get("heartbeat_timeout_seconds", 20)
        connection = ("team-create-observer" if observer.get("state") == "live"
                      else "studio-plugin" if fresh else "none")
        if observer.get("state") != "live":
            observer = {k: observer[k] for k in ("state", "last_error") if observer.get(k)}
        result["places"][place] = {
            "place_id": game.place_id(place),
            "connection": connection,
            "files": str(game.root / "studio" / place / "Files"),
            "sync": {k: info.get(k) for k in ("state", "reason", "scripts", "outbound_paused", "pause_reason") if info.get(k) not in (None, "")}
            if bridge_up else None,
            "sync_issues": [f"{i.get('path')}: {i.get('detail')}" for i in issues][:8],
            "observer": summarize_observer(observer),
        }
        if outdated:
            result["places"][place]["observer_outdated"] = outdated
        if info.get("ambiguous_scripts"):
            result["places"][place]["ambiguous_scripts"] = info["ambiguous_scripts"]
            result["places"][place]["ambiguous_hint"] = ("These scripts share a name with a sibling and do not sync; "
                                                         "verify_sync lists them with a rename suggestion")
    return result


def observer_outdated(status):
    age = observer_build_age()
    started = status.get("started")
    if (status.get("state") in LIVE_STATES and age and isinstance(started, (int, float))
            and started < age[0] - PROCESS_START_TOLERANCE_SECONDS):
        return ("The running observer started before studioworkflow-tc was rebuilt, so newer tools answer "
                "'unknown op'. Reconnect it (disconnect, then connect) only when no other session uses it (users).")
    return None


# Kept under the one-minute client timeout. The observer keeps joining after we stop waiting.
CONNECT_SECONDS = 45


def tool_connect(game, a):
    place = game.place(a.get("place"))
    current = game.observer_status(place)
    if current.get("state") in LIVE_STATES:
        result = {"already_running": True, "observer": summarize_observer(current), "users": hold_lease(game, place),
                  "note": "Shared with every session that connected: do not disconnect it while others work"}
        outdated = observer_outdated(current)
        if outdated:
            result["observer_outdated"] = outdated
        return result
    began = time.monotonic()
    rebuild = {}
    if a.get("rebuild", True) and observer_binary_stale():
        outcome, detail = rebuild_observer(game.state / "tc-build.log")
        if outcome == "running":
            return {"connected": False, "rebuilding": True, "build_seconds": detail,
                    "note": "studioworkflow-tc is older than its source and cargo is rebuilding it in the background "
                            "(up to ten minutes when nothing was built yet; progress in .studio-workflow/tc-build.log). "
                            "Call connect again in about a minute. rebuild=false joins now with the old binary "
                            "(its newer tools answer 'unknown op', and the build cannot replace a binary that runs)."}
        rebuild = {"observer_rebuilt": True} if outcome == "built" else {
            "observer_build_error": f"studioworkflow-tc is older than its source and could not be rebuilt ({detail}); "
                                    "connected with the old binary"}
    started_bridge = game.ensure_bridge()
    command = [str(observer_binary()), "--root", str(game.root), "--place", place]
    if a.get("read_only"):
        command.append("--read-only")
    if a.get("take_over"):
        command.append("--take-over")
    (game.state / f"tc-{place}.json").unlink(missing_ok=True)
    with (game.state / f"tc-{place}.log").open("ab") as log:
        process = spawn(command, log)
    started = time.monotonic()
    timeout = float(a.get("timeout", CONNECT_SECONDS))
    # Time spent building comes out of the wait (down to 20 s) so the whole call fits the client timeout.
    deadline = started + max(min(timeout, 20.0), timeout - (started - began))
    delays = backoff(1.0)
    status = {}
    while time.monotonic() < deadline:
        status = game.observer_status(place)
        if status.get("state") == "live" and status.get("scripts"):
            return {"connected": True, "bridge_started": started_bridge, "observer": summarize_observer(status),
                    "waited_seconds": round(time.monotonic() - started, 1), "users": hold_lease(game, place),
                    **rebuild}
        code = process.poll()
        if code is not None:
            log_file = f".studio-workflow/tc-{place}.log"
            hint = {4: "Roblox Studio has this place open: close it (studio action=close reconnect=true), or pass "
                       "take_over (disconnects Studio).",
                    2: f"Configuration error; see {log_file}"}.get(code, f"See {log_file}")
            raise ToolError(f"Team Create observer exited with code {code}. {hint}".strip())
        pause(delays, deadline)
    hold_lease(game, place)  # still joining, but this session uses it
    waited = round(time.monotonic() - started, 1)
    return {"connected": False, "note": f"Still joining after {waited:g} s (it goes on by itself); call status shortly.",
            "observer": summarize_observer(status), "waited_seconds": waited, **rebuild}


def tool_disconnect(game, a):
    place = game.place(a.get("place"))
    status = game.observer_status(place)
    release_lease(game, place)
    if status.get("state") not in LIVE_STATES:
        clear_leases(game, place)
        return {"stopped": False, "note": "The Team Create observer is not running"}
    others = live_leases(game, place)
    if others and not a.get("force"):
        # "reason", not "note": studio open takes a note to mean nothing was running.
        return {"stopped": False, "shared": True, "users": len(others),
                "reason": f"{len(others)} other session(s) still use this observer, so it keeps running for them. "
                          "Your use is released; pass force: true only if the user asked to stop it for everyone."}
    (game.state / f"tc-{place}.stop").write_text("stop", encoding="utf-8")
    started = time.monotonic()
    deadline = started + 30
    delays = backoff(0.5)
    while time.monotonic() < deadline and process_matches(status):
        pause(delays, deadline)
    result = {"stopped": not process_matches(status), "waited_seconds": round(time.monotonic() - started, 1)}
    if result["stopped"]:
        clear_leases(game, place)
    if not result["stopped"]:  # not "note", for the same reason as above
        result["error"] = "The observer still runs 30 s after the stop request; call disconnect again, then status"
    return result


def tool_studio(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "open")
    if action == "open":
        # Studio needs the place to itself, so an explicit open stops the observer for every session.
        observer = tool_disconnect(game, {"place": place, "force": True})
        if observer.get("stopped") is False and "note" not in observer:
            # The observer is a Team Create session too. Studio joining beside it makes Roblox end one (RCC-276).
            raise ToolError("The Team Create observer did not stop within 30 seconds, so Studio was not opened "
                            "(a second session would be ended with RCC-276). Call disconnect, then open again.")
        game.ensure_bridge()
        opened = game.cli("studio-open", "--place", place)
        return {"observer": observer, "studio": opened,
                "note": "Studio owns the connection now; its StudioWorkflow plugin keeps the files in sync. When done, "
                        "studio action=close reconnect=true saves, quits and rejoins Team Create without Studio."}
    if action == "save":
        return game.cli("studio-save", "--place", place, *(["--notes", a["notes"]] if a.get("notes") else []))
    if action == "saved":
        return game.cli("studio-saved", "--place", place)
    if action == "close":
        closed = game.cli("studio-close", "--place", place)
        if not a.get("reconnect"):
            return closed
        if closed.get("state") not in ("closed", "not_open"):
            return {"studio": closed, "reconnected": False,
                    "note": "Studio is still open, so the observer was not started; resolve the close result first."}
        try:
            return {"studio": closed, "reconnected": True, **tool_connect(game, {"place": place})}
        except ToolError as error:
            return {"studio": closed, "reconnected": False, "error": str(error)}
    raise ToolError("action must be open, save, saved or close")


# --- source tools ---

def tool_search(game, a):
    arguments = ["search", a["query"], "--limit", int(a.get("limit", 8))]
    if a.get("place"):
        arguments += ["--place", game.place(a["place"])]
    if a.get("observed"):
        arguments.append("--observed")
    return game.cli(*arguments)


def tool_read_script(game, a):
    return game.cli("read", "--place", game.place(a.get("place")), "--path", relative_path(a.get("path")),
                    "--start", int(a.get("start", 1)), "--lines", int(a.get("lines", 80)))


def tool_changes(game, a):
    return game.cli("changes", "--place", game.place(a.get("place"))).get("changes", [])


def tool_apply(game, a):
    arguments = ["apply", "--place", game.place(a.get("place")), "--path", relative_path(a.get("path")),
                 "--wait", float(a.get("wait", 30))]
    if a.get("force"):
        require_confirm(a, "force overwrites a script that changed in the place since your edit began.")
        arguments.append("--force")
    return game.cli(*arguments)


def tool_hold(game, a):
    action = a.get("action")
    if action not in ("checkout", "release", "rebase", "resume"):
        raise ToolError("action must be checkout, release, rebase or resume")
    arguments = [action, "--place", game.place(a.get("place")), "--path", relative_path(a.get("path"))]
    if a.get("keep"):
        if action != "rebase" or a["keep"] not in ("local", "studio"):
            raise ToolError("keep (local or studio) only goes with action=rebase")
        arguments += ["--keep", a["keep"]]
    return game.cli(*arguments)


def tool_wait_synced(game, a):
    place = game.place(a.get("place"))
    many = a.get("paths")
    if many is not None and not isinstance(many, list):
        raise ToolError("paths must be a list of file paths")
    paths = list(dict.fromkeys(relative_path(path) for path in ([a["path"]] if a.get("path") else []) + (many or [])))
    if not paths:  # no path given means every pending file
        many = paths = sorted({change["path"] for change in game.cli("changes", "--place", place).get("changes", [])
                               if change.get("path")})
        if not paths:
            return {"files": [], "all_synced": True}
    syntax = None
    if a.get("check_syntax"):
        arguments = ["syntax", "--place", place, "--limit", 50]
        for path in paths:
            arguments += ["--path", path]
        try:
            syntax = game.cli(*arguments)
        except (ToolError, RuntimeError, ValueError, OSError) as error:  # optional, must not block the sync wait
            syntax = {"ok": None, "error": str(error)}
    results, waited = wait_synced(game, a, place, paths)
    if many is None:
        result = results[0]
    else:
        result = {"files": results, "all_synced": all(item["state"] in ("in_sync", "applied") for item in results)}
        if any(item["state"] == "offline" for item in results):
            result["offline"] = True
        notes = {item["note"] for item in results if item.get("note")}
        if notes:
            result["note"] = " | ".join(sorted(notes))
    if waited is not None:
        result["waited_seconds"] = waited
    if syntax is not None:
        result["syntax"] = {key: syntax[key] for key in ("ok", "errors", "error") if key in syntax}
        if syntax.get("ok") is False:
            # Keep the sync note: a file that does not compile may also still be pending.
            result["note"] = " | ".join(filter(None, ("The file does not compile (loadstring would return nil): fix the "
                                                      "syntax error and save again", result.get("note"))))
    return result


def wait_synced(game, a, place, paths):
    """One changes poll per round covers every path. Rounds back off from 0.1 s to 1 s and are never closer than a
    round takes, so a large place is not hammered. Returns (results, seconds waited or None if the first round did)."""
    timeout = float(a.get("timeout", 60))
    started = time.monotonic()
    deadline = started + timeout
    delays = backoff(1.0)
    paused = False
    operations = {}
    results = {}
    sync = game.cli("status", "--place", place).get(place, {})
    # Nothing is sent during Play, so make one pass instead of waiting out the timeout.
    playing = sync.get("state") == "play" or "playing" in str(sync.get("reason") or "")
    offline = None
    bridge_checked = False
    while True:  # one last round at the deadline, so a confirmation just before it still counts
        polled = time.monotonic()
        changes = game.cli("changes", "--place", place)
        pending = {change.get("path"): change.get("local_hash") for change in changes.get("changes", [])}
        sync = (changes.get("status") or {}).get(place) or sync
        for path in [path for path in paths if path not in results]:
            if path not in operations:
                for event in game.cli("history", "--place", place, "--path", path).get("events", []):
                    details = json.loads(event.get("details") or "{}")
                    if event.get("kind") == "queued" and details.get("operation"):
                        operations[path] = details["operation"]
                        break
            if path in operations:
                operation = game.cli("operation", operations[path])
                requested = operation.get("requested_sha256")
                if path in pending and requested and pending[path] and requested != pending[path]:
                    # That operation is from an earlier save; the current edit is not queued yet.
                    del operations[path]
                elif operation.get("state") in TERMINAL_OPERATION_STATES:
                    results[path] = {"path": path, "state": operation.get("state"), "result": operation.get("result"),
                                     "local_matches_place": path not in pending}
            elif path not in pending:
                results[path] = {"path": path, "state": "in_sync"}
        if len(results) < len(paths) and not playing:
            # Without a running bridge and a live sync nothing is delivered. Say so rather than wait out the timeout.
            if sync.get("state") == "offline":
                offline = f"The sync is offline ({sync.get('reason')})"
            elif not bridge_checked:
                bridge_checked = True
                if not game.bridge_alive():
                    offline = "The sync bridge is not running"
        if offline or playing or len(results) == len(paths) or time.monotonic() >= deadline:
            break
        pause(delays, deadline, time.monotonic() - polled)
        paused = True
    if offline:
        for path in paths:
            results.setdefault(path, {"path": path, "state": "offline", "operation": operations.get(path),
                                      "note": f"{offline}: the file is saved locally but NOT in the place. Call status "
                                              "and connect (or open Studio); do not report it as synced."})
    if len(results) < len(paths):
        note = f"Not confirmed within {timeout:g} s; call wait_synced again later (status shows why)"
        blocked = {}
        if sync.get("state") not in (None, "ready"):
            note = (f"The place is {sync.get('state')}: {sync.get('reason')}. The edit is sent once it is back in "
                    "Edit mode and ready; report it as pending instead of polling")
            blocked = {"blocked_by": "play" if playing else sync.get("state")}
        for path in paths:
            results.setdefault(path, {"path": path, "state": "pending", "operation": operations.get(path),
                                      "note": note, **blocked})
    return [results[path] for path in paths], round(time.monotonic() - started, 1) if paused else None


def tool_verify_sync(game, a):
    return game.cli("verify", "--place", game.place(a.get("place")), "--limit", int(a.get("limit", 20)))


CONSOLE_CURSORS = {}


def tool_console(game, a):
    place = game.place(a.get("place"))
    key = (str(getattr(game, "root", "")), place)
    since = a["since"] if a.get("since") is not None else CONSOLE_CURSORS.get(key)
    arguments = ["console", "--place", place, "--limit", int(a.get("limit", 100))]
    if since:
        arguments += ["--since", int(since)]
    levels = a.get("level") or []
    for level in [levels] if isinstance(levels, str) else levels:
        arguments += ["--level", level]
    for name in ("source", "contains"):
        if a.get(name):
            arguments.append(f"--{name}={a[name]}")
    result = game.cli(*arguments)
    if isinstance(result, dict) and result.get("next") is not None:
        CONSOLE_CURSORS[key] = result["next"]
    return result


def tool_check_syntax(game, a):
    arguments = ["syntax", "--place", game.place(a.get("place")), "--limit", int(a.get("limit", 50))]
    paths = a.get("paths") or ([a["path"]] if a.get("path") else [])
    for path in paths:
        arguments += ["--path", relative_path(path)]
    return game.cli(*arguments)


def tool_rbxl_query(game, a):
    if not a.get("file"):
        raise ToolError("file is required")
    action = a.get("action", "tree")

    def absolute(value):
        path = Path(str(value)).expanduser()
        return str(path if path.is_absolute() else Path(game.root) / path)

    arguments = ["rbxl", "--file", absolute(a["file"]), "--action", action]
    for key in ("path", "name", "class", "under"):
        if a.get(key):
            arguments.append(f"--{key}={a[key]}")  # "=" keeps names starting with "-" as values
    for key in ("depth", "limit"):
        if a.get(key) is not None:
            arguments += [f"--{key}", int(a[key])]
    for name in a.get("properties") or []:
        arguments.append(f"--property={name}")
    if a.get("out"):
        out = Path(absolute(a["out"])).resolve()
        if not out.is_relative_to(Path(game.root).resolve()):
            raise ToolError("out must be inside the game folder")
        if out.exists() and not a.get("overwrite"):
            raise ToolError(f"{out} exists; pass overwrite=true to replace it")
        arguments += ["--out", str(out)]
    return game.cli(*arguments)


def tool_history(game, a):
    if a.get("operation"):
        return game.cli("operation", a["operation"])
    return game.cli("history", "--place", game.place(a.get("place")), "--path", relative_path(a.get("path")))


def tool_pause_sync(game, a):
    command = "pause-outbound" if a.get("paused", True) else "unpause-outbound"
    arguments = [command] + (["--place", game.place(a["place"])] if a.get("place") else [])
    return game.cli(*arguments, *(["--reason", a["reason"]] if a.get("reason") else []))


def tool_checkpoint(game, a):
    return game.cli("checkpoint", "--place", game.place(a.get("place")))


# --- live DataModel tools ---

def tool_explorer(game, a):
    return game.live(game.place(a.get("place")), "tree", path=a.get("path"), depth=a.get("depth"),
                     limit=a.get("limit"), **{"class": a.get("class")})


def tool_get_instance(game, a):
    return game.live(game.place(a.get("place")), "get", path=a.get("path"), properties=a.get("properties"))


def tool_find_instances(game, a):
    return game.live(game.place(a.get("place")), "find", name=a.get("name"), under=a.get("under"),
                     exact=a.get("exact"), limit=a.get("limit"), **{"class": a.get("class")})


def tool_set_properties(game, a):
    return game.live(game.place(a.get("place")), "set", path=a.get("path"), properties=a.get("properties"))


def tool_create_instance(game, a):
    return game.live(game.place(a.get("place")), "create", parent=a.get("parent"), name=a.get("name"),
                     properties=a.get("properties"), source=a.get("source"), **{"class": a.get("class")})


def tool_undo(game, a):
    action = a.get("action", "undo")
    if action not in ("undo", "redo", "history"):
        raise ToolError("action must be undo, redo or history")
    return game.live(game.place(a.get("place")), action)


def tool_delete_instance(game, a):
    require_confirm(a, "Deleting replicates to every collaborator (undo works only while this observer stays connected).")
    return game.live(game.place(a.get("place")), "delete", path=a.get("path"))


def tool_live_luau(game, a):
    code = a.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ToolError("code is required")
    read_only = a.get("read_only") is True
    if not read_only:
        require_confirm(a, "The code runs on the live Team Create DataModel and its changes replicate to every "
                           "collaborator (undo reverts them while this observer stays connected); read_only=true "
                           "runs it on a scratch copy instead.")
    return game.live(game.place(a.get("place")), "run", code=code, read_only=read_only, timeout=a.get("timeout"))


# --- headless play test ---

# Clients give up on a call after about a minute, so a run lives on its own thread. The call waits this long,
# then returns a run_id that a later call uses to read the report or cancel.
PLAY_WAIT_SECONDS = 45
MAX_PLAY_WAIT_SECONDS = 600
PLAY_KEPT_SECONDS = 1800
PLAYS = {}
PLAY_SOURCES = ("live", "saved", "last")
# not_covered barely changes between runs, so each topic is shown once per session. These carry per-run
# numbers and are always shown.
PLAY_TOPICS_ALWAYS = ("assets", "web")
PLAY_TOPICS = set()


def play_request(a, path):
    from . import playtest
    request = {"file": str(path), "seconds": a.get("seconds"), "probe": a.get("probe"),
               "probe_target": a.get("probe_target"), "allow_http": a.get("allow_http") is True,
               "limit": a.get("limit"), "user": a.get("user")}
    for field in playtest.SCRIPTED + ("on",):
        if a.get(field) is not None:
            request[field] = a[field]
    return request


def saved_place(game, key, *, visual=False):
    """Returns (file, origin, download to run on the job thread or None)."""
    from . import packages, studio
    try:
        status = game.cli("studio-saved", "--place", key)
        api_key = packages.read_key(SimpleWorkspace(game))
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        raise ToolError(f"Could not read the saved versions of the place: {error}") from error
    version, place_id = status["latest_version"], game.config["places"][key]["place_id"]
    origin = {"from": "saved", "version": version, "saved_seconds_ago": status.get("saved_seconds_ago")}
    if not status.get("safe_to_close", True):
        origin["caution"] = (f"script edits sent {status.get('last_script_edit_seconds_ago')} s ago are newer than this "
                             "saved version (Studio autosaves a Team Create place every few minutes)")
    folder = game.state / ("captures/saved" if visual else "play")
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{key}-saved-v{version}"
    caches = (folder, game.state / "play") if visual else (folder,)
    for cache in caches:
        for kept in cache.glob(f"{key}-saved-v*"):
            if kept.stem == stem and kept.suffix in (".rbxl", ".rbxlx"):
                return kept, origin, None
    target = folder / f"{stem}.rbxl"

    def download(job):
        try:
            data = studio.download_place(api_key, place_id, version)
        except (ValueError, RuntimeError, OSError, KeyError) as error:
            raise RuntimeError(f"Could not download the saved place (v{version}): {error}") from error
        final = target if data.startswith(b"<roblox!") else target.with_suffix(".rbxlx")
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temporary:
            part = Path(temporary.name)
        try:
            part.write_bytes(data)
            # A concurrent reader may already have opened this immutable version on Windows.
            with contextlib.suppress(FileExistsError):
                os.rename(part, final)
            if not visual:
                for old in folder.glob(f"{key}-saved-v*"):
                    if old != final and old.suffix in (".rbxl", ".rbxlx"):
                        with contextlib.suppress(OSError):
                            old.unlink()
        finally:
            part.unlink(missing_ok=True)
        job.request["file"] = str(final)

    return target, origin, download


def play_place(game, a, *, visual=False):
    """Returns (place file, profile key, origin or None, export to keep or drop afterwards, prepare step or None)."""
    source = a.get("source")
    if a.get("file"):
        if source:
            raise ToolError("Give file or source, not both")
        path = Path(str(a["file"])).expanduser()
        path = path if path.is_absolute() else Path(game.root) / path
        if not path.is_file():
            raise ToolError(f"No place file {path}")
        key = game.place(a["place"]) if a.get("place") else ("file-" + slug(path.stem, "place"))[:40].rstrip("-_")
        return path, key, None, None, None
    source = source or "live"
    if source not in PLAY_SOURCES:
        raise ToolError("source must be live, saved or last")
    key = game.place(a.get("place"))
    if source == "saved":
        path, origin, download = saved_place(game, key, visual=visual)
        return path, key, origin, None, download
    folder = game.state / "play"
    last = folder / f"{key}-last.rbxl"
    if source == "last":
        if not last.is_file():
            raise ToolError('No earlier export of this place is kept (a live play_test leaves one); use source="saved" '
                            "or file=")
        return last, key, {"from": "last", "exported_seconds_ago": round(time.time() - last.stat().st_mtime)}, None, None
    folder.mkdir(parents=True, exist_ok=True)
    exported = folder / f"{key}-{os.getpid()}-{time.time_ns()}.rbxl"
    try:
        game.live(key, "export", path=str(exported))
    except NotLive as error:
        exported.unlink(missing_ok=True)
        kept = ', source="last" the copy a play_test last exported' if last.is_file() else ""
        raise ToolError(f"play_test plays the live place and no observer is live for it ({error.detail}). Without "
                        'connect (Roblox Studio may keep the place open): source="saved" plays the version last saved '
                        f"to Roblox{kept}, file= a local .rbxl.") from error
    except BaseException:
        exported.unlink(missing_ok=True)
        raise
    return exported, key, None, exported, None


def local_scripts(game, a, key):
    if a.get("file") and not a.get("place"):
        raise ToolError("local_scripts needs place: whose script files play over this file")
    folder = game.root / "studio" / key / "Files"
    if not folder.is_dir():
        raise ToolError(f"No script files of {key} in this workspace ({folder})")
    return folder


def keep_export(exported, key):
    """Kept as <key>-last.rbxl for source="last"."""
    try:
        os.replace(exported, exported.with_name(f"{key}-last.rbxl"))
    except OSError:
        exported.unlink(missing_ok=True)


def forget_old_plays():
    now = time.monotonic()
    for run_id, job in list(PLAYS.items()):
        if job.ended is not None and now - job.ended > PLAY_KEPT_SECONDS:
            del PLAYS[run_id]


def cancel_plays():
    jobs = list(PLAYS.values())
    for job in jobs:
        job.cancel()
    for job in jobs:
        if job.process is not None:
            job.wait(5)


atexit.register(cancel_plays)


def play_wait(a):
    wait = a.get("wait")
    wait = PLAY_WAIT_SECONDS if wait is None else float(wait)
    if not 0 <= wait <= MAX_PLAY_WAIT_SECONDS:
        raise ToolError(f"wait must be between 0 and {MAX_PLAY_WAIT_SECONDS}")
    return wait


def wait_for_play(job, seconds):
    """Also stops early when the client cancelled this call."""
    deadline = time.monotonic() + seconds
    while not job.done.is_set():
        left = deadline - time.monotonic()
        if left <= 0 or CALLS.gave_up():
            break
        job.done.wait(min(0.25, left))
    return job.done.is_set()


def once_per_session(result, full):
    items = result.get("not_covered")
    if not isinstance(items, list):
        return
    fresh, repeated = [], 0
    for item in items:
        topic = str(item).split(":", 1)[0]
        if full or topic in PLAY_TOPICS_ALWAYS or topic not in PLAY_TOPICS:
            fresh.append(item)
        else:
            repeated += 1
        PLAY_TOPICS.add(topic)
    if repeated:
        fresh.append(f'+{repeated} more, as in an earlier report of this session (report="full" repeats them)')
    result["not_covered"] = fresh


def play_answer(run_id, job, wait, full):
    if not wait_for_play(job, wait):
        return {"running": True, "run_id": run_id, "elapsed_seconds": round(job.elapsed()),
                "note": f'Still playing. Call play_test again with run_id="{run_id}" for the report (it waits again), '
                        "or with cancel=true to stop it."}
    PLAYS.pop(run_id, None)
    if job.error is not None:
        if isinstance(job.error, (ValueError, RuntimeError, subprocess.TimeoutExpired, OSError)):
            raise ToolError(str(job.error)) from job.error
        raise job.error
    once_per_session(job.result, full)
    return job.result


def tool_play_test(game, a):
    from . import playtest
    forget_old_plays()
    wait = play_wait(a)
    if a.get("run_id"):
        run_id = str(a["run_id"])
        if run_id == "last" and PLAYS:
            run_id = list(PLAYS)[-1]
        job = PLAYS.get(run_id)
        if job is None:
            raise ToolError(f"No play test {run_id} is running or waiting to be read in this session (a report is "
                            "given once, and kept for 30 minutes)")
        if a.get("cancel"):
            job.cancel()
            job.wait(10)
            PLAYS.pop(run_id, None)
            return {"cancelled": True, "run_id": run_id, "elapsed_seconds": round(job.elapsed())}
        return play_answer(run_id, job, wait, a.get("report") == "full")
    if a.get("cancel"):
        raise ToolError("cancel needs run_id")
    steps = a.get("steps")
    visual = isinstance(steps, list) and any(isinstance(step, dict) and "capture" in step for step in steps)
    if visual:
        if not a.get("file") and a.get("source") != "saved":
            raise ToolError('captures need file or source="saved"')
        if any(a.get(k) for k in ("allow_http", "seed_from_real", "profile", "user", "players")):
            raise ToolError("captures require a signed-out player without HTTP, profiles or seeds")
    path, key, origin, exported, prepare = play_place(game, a, visual=visual)
    job = None
    try:
        request = play_request(a, path)
        if a.get("local_scripts"):
            request["local_scripts"] = str(local_scripts(game, a, key))
            if origin:
                origin.pop("caution", None)  # the local files carry the edits the saved version lacks
        elif origin and "caution" in origin:
            origin["caution"] += "; local_scripts=true plays the local script files over it"
        if a.get("profile"):
            request["profile_dir"] = str(playtest.profile_folder(game.root, key, a["profile"]))
            request["reset_profile"] = a.get("reset_profile") is True
        elif a.get("reset_profile"):
            raise ToolError("reset_profile needs profile")
        seed_report = None
        if a.get("seed_from_real"):
            if not a.get("profile") or not a.get("user"):
                raise ToolError("seed_from_real needs profile and user (the player whose save is copied)")
            entries = a.get("seed") or (game.config.get("play_test") or {}).get("seed")
            if not entries:
                raise ToolError('Give seed=[{"store": "...", "key": "..._{user_id}"}] or set play_test.seed in '
                                "studio-workflow.json: which data store entries hold a player's save in this game")
            universe = game.universe(game.place(a.get("place")))
            cloud = game.cloud()
            user_id = playtest.resolve_user_id(a["user"])
            request["user"] = user_id
            # Open Cloud get never takes the session lock or changes the real entry.
            request["seed"], seed_report = playtest.read_real_seed(
                lambda store, entry_key, scope: cloud.datastore(universe, "get", store, entry_key, scope),
                entries, user_id)
            if not request["seed"]:
                raise ToolError(f"Nothing copied from the real data stores: {seed_report}")
        playtest.time_limit({name: value for name, value in request.items() if value is not None})  # validate before starting the thread

        def finish(job):
            if exported is not None:
                keep_export(exported, key)
            if job.result is not None:
                if seed_report is not None:
                    job.result["seeded_from_real"] = seed_report
                if origin is not None:
                    job.result["place_source"] = origin

        binary = playtest.workspace_binary(game.root)
        if binary.is_file() and not os.environ.get("STUDIOWORKFLOW_PLAY_TEST"):
            request["_binary"] = str(binary)
        if visual:
            folder = game.state / "captures"
            folder.mkdir(parents=True, exist_ok=True)
            request["capture_dir"] = tempfile.mkdtemp(dir=folder, prefix="run-")
        job = playtest.Job(request, finish, prepare)
    except (ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        raise ToolError(str(error)) from error
    finally:
        if job is None and exported is not None:
            exported.unlink(missing_ok=True)
    run_id = f"run-{os.urandom(3).hex()}"
    PLAYS[run_id] = job
    CALLS.on_give_up(job.cancel)  # a client that cancels this call never saw the run_id
    return play_answer(run_id, job, wait, a.get("report") == "full")


# --- Studio MCP proxy ---

def tool_studio_tools(game, a):
    tools = game.studio_tools(refresh=True)
    if not tools:
        return {"tools": [], "note": "Studio is not running or not connected to StudioMCP. Use studio(action=open) first."}
    if a.get("names_only"):
        return {"tools": [t["name"] for t in tools]}
    return {"tools": [{"name": t["name"], "description": (t.get("description") or "")[:300],
                       "arguments": list((t.get("inputSchema") or {}).get("properties", {}))} for t in tools]}


def collapse_repeats(text: str) -> str:
    """Asset load errors can repeat one line hundreds of times and push useful output past Studio's length limit."""
    lines, counts = [], {}
    for line in text.split("\n"):
        if line in counts:
            counts[line] += 1
        else:
            counts[line] = 1
            lines.append(line)
    if len(text.split("\n")) - len(lines) < 20:  # leave ordinary output untouched
        return text
    return "\n".join(f"{line}  (x{counts[line]})" if counts[line] > 1 and line.strip() else line for line in lines)


FRESH_REQUIRE = ("local function freshRequire(module: ModuleScript): any local clone = module:Clone() "
                 "clone.Parent = module.Parent local ok, result = pcall(require, clone) clone:Destroy() "
                 "if not ok then error(result, 2) end return result end ")


def tool_studio_call(game, a):
    name = a.get("tool")
    arguments = dict(a.get("arguments") or {})
    tools = {t["name"]: t for t in game.studio_tools()}
    if name not in tools:
        tools = {t["name"]: t for t in game.studio_tools(refresh=True)}
    if name not in tools:
        raise ToolError(f"Studio has no tool {name!r}. Available: {', '.join(tools) or 'none (open Studio first)'}")
    properties = (tools[name].get("inputSchema") or {}).get("properties", {})
    if "datamodel_type" in properties and not arguments.get("datamodel_type"):
        arguments["datamodel_type"] = "Edit"  # Play tests pass Server or Client explicitly
    if isinstance(arguments.get("code"), str) and "freshRequire" in arguments["code"]:
        # FRESH_REQUIRE has no newline, so error line numbers stay right.
        arguments["code"] = FRESH_REQUIRE + arguments["code"]
    if "studio_id" in properties and "studio_id" not in arguments:
        place_id = game.place_id(game.place(a.get("place")))
        deadline = None  # Studio may list the place a moment late after opening or leaving Play
        delays = backoff(0.5, first=0.25)
        while True:
            studios = game.studio().call_tool("list_roblox_studios", {}).get("studios") or []
            match = [s for s in studios if s.get("placeId") == place_id]
            if deadline is None:  # counted after the first listing, which can itself be slow
                deadline = time.monotonic() + 1.5
            if match or time.monotonic() >= deadline:
                break
            pause(delays, deadline)
        if not match:
            raise ToolError("No open Studio has this place; use studio(action=open)")
        arguments["studio_id"] = match[0]["id"]
    result = game.studio().request("tools/call", {"name": name, "arguments": arguments})
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    text = collapse_repeats("".join(part.get("text", "") for part in result.get("content") or []
                                    if part.get("type") == "text"))
    if result.get("isError"):
        raise ToolError(text[:2000])
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text}


# --- Open Cloud tools ---

def tool_cloud_luau(game, a):
    place = game.place(a.get("place"))
    if a.get("task"):
        return game.cloud().poll_luau(a["task"])
    script = a.get("script")
    if not script and a.get("file"):
        script = Path(a["file"]).read_text(encoding="utf-8")
    if not script:
        raise ToolError("give script (Luau source) or file")
    return game.cloud().run_luau(game.universe(place), game.place_id(place), script, version=a.get("version"),
                                 timeout_seconds=a.get("timeout", 60), wait_seconds=a.get("wait", 90))


def monetization(kind):
    def tool(game, a):
        place = game.place(a.get("place"))
        fields = {k: a.get(k) for k in ("name", "description", "price", "isForSale", "isManagedPricingEnabled")}
        if kind == "game-passes":
            fields["isTrialEnabled"] = a.get("isTrialEnabled")
        return game.cloud().monetization(kind, game.universe(place), a.get("action", "list"), a.get("id"), fields,
                                         a.get("image"), a.get("page_token"), a.get("for_sale"))
    return tool


def tool_datastore(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "list_stores")
    if action in ("set", "delete", "increment"):
        require_confirm(a, f"{action} changes live player data.")
    return game.cloud().datastore(game.universe(place), action, a.get("store"), a.get("key"), a.get("scope"),
                                  a.get("value"), a.get("prefix"), a.get("page_token"), a.get("limit"), a.get("amount"))


def tool_messaging(game, a):
    place = game.place(a.get("place"))
    require_confirm(a, "Publishing reaches every live server of the experience.")
    return game.cloud().publish_message(game.universe(place), a.get("topic"), a.get("message"))


def tool_experience(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "info")
    cloud = game.cloud() if action in ("info", "update_place") else None
    if action == "info":
        universe = game.universe(place)
        return {"universe_id": universe, "universe": cloud.universe(universe), "place": cloud.place(universe, game.place_id(place))}
    if action == "update_place":
        require_confirm(a, "This changes the public place page.")
        fields = {k: a.get(k) for k in ("displayName", "description", "serverSize")}
        return cloud.update_place(game.universe(place), game.place_id(place), fields)
    if action == "restart_servers":
        arguments = ["servers-restart", "--place", place]
        if a.get("bleed_minutes"):
            arguments += ["--bleed-minutes", int(a["bleed_minutes"])]
        if a.get("confirm"):
            arguments.append("--confirm")
        return game.cli(*arguments)
    if action == "publish":
        source = a.get("from")
        arguments = ["studio-publish", "--place", place] + (["--from", source] if source else [])
        if a.get("only") is not None:
            arguments += ["--only", *a["only"]]
        if a.get("confirm"):
            arguments.append("--confirm")
        return game.cli(*arguments)
    if action == "publish_history":
        return game.cli("publish-history", "--place", place)
    if action == "key_check":
        return game.cli("key-check")
    raise ToolError("action must be info, update_place, restart_servers, publish, publish_history or key_check")


def tool_badges(game, a):
    place = game.place(a.get("place"))
    action = a.get("action")
    if action == "create":
        require_confirm(a, "Creating a badge can spend Robux.")
        return game.cloud().create_badge(game.universe(place), a.get("name"), a.get("description", ""), a.get("image"),
                                         int(a.get("expected_cost", 0)))
    if action == "update":
        return game.cloud().update_badge(a.get("id"), {k: a.get(k) for k in ("name", "description", "enabled")})
    raise ToolError("action must be create or update")


def tool_bans(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "list")
    if action in ("ban", "unban"):
        require_confirm(a, f"{action} affects a real player.")
    return game.cloud().restrictions(game.universe(place), action, a.get("user_id"), a.get("duration_seconds"),
                                     a.get("display_reason"), a.get("private_reason"), a.get("exclude_alts", False),
                                     a.get("page_token"))


def tool_packages(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "list")
    if action == "list":
        return game.cli("packages", "--place", place)
    if action == "publish":
        arguments = ["package-publish", "--place", place, "--package", str(a.get("package"))]
        if a.get("offline"):
            arguments.append("--offline")
        if a.get("confirm"):
            arguments.append("--confirm")
        return game.cli(*arguments)
    raise ToolError("action must be list or publish")


# --- tool catalog ---

S, N, B, O, A = ({"type": "string"}, {"type": "number"}, {"type": "boolean"}, {"type": "object"}, {"type": "array"})
PLACE = {"place": {**S, "description": "place alias (optional with one place); with a projects catalog: project/alias"}}
CONFIRM = {"confirm": {**B, "description": "true only when the user explicitly asked for this action"}}
PATH = {"path": {**S, "description": "dotted instance path, e.g. Workspace.Map.Door (~2 picks a duplicate name)"}}
FILE = {"path": {**S, "description": "script file path relative to studio/<place>/Files"}}

TOOLS = {
    "setup": (tool_setup, "Set up a game folder for StudioWorkflow (default: the folder the agent was opened in): writes "
              "studio-workflow.json, installs the Roblox Studio plugin and starts using it. Also adds places to a configured "
              "game. In a projects catalog it registers the game as a project.",
              {"place_id": {**N, "description": "Place ID (roblox.com/games/<id>, or print(game.PlaceId) in Studio; not the Universe ID)"},
               "alias": {**S, "description": "short lowercase name for the place (default: folder name)"},
               "places": {**S, "description": "several places: alias=PLACE_ID,alias2=PLACE_ID"},
               "folder": {**S, "description": "game folder (default: the current workspace)"},
               "project": {**S, "description": "project name in a catalog (default: folder name)"},
               "key_file": {**S, "description": "file holding an Open Cloud API key (optional; Open Cloud tools need it)"},
               "startup": {**B, "description": "also start the sync bridge at login"}}),
    "update": (tool_update, "After StudioWorkflow itself changed (status warns): reinstall this game's Studio plugin and "
               "skill copy from this version and restart the sync bridge on it. Reopen the place in Studio afterwards if "
               "the plugin changed.", {**PLACE, "restart": B}),
    "status": (tool_status, "Start here. Per place: connection (Team Create observer / Studio plugin / none), sync state, "
               "collaborators with the script and line each is editing, last write, sync issues.", {**PLACE}),
    "connect": (tool_connect, "Join the place's Team Create session WITHOUT Roblox Studio (light observer): scripts sync to "
                "local files and the live DataModel tools work. Uses the account signed in to Studio. Refuses while Roblox "
                "Studio has the place open: take_over=true DISCONNECTS that Studio (the user loses their session there), so "
                "pass it only when the user asked; otherwise ask the user to close Studio, or work without connect "
                '(play_test source="saved", rbxl_query on a file). Waits up to timeout s for the join, which goes on by '
                "itself afterwards (status tells). An observer binary older than its source is rebuilt first, in the "
                "background: rebuilding=true in the answer means call connect again in about a minute.",
                {**PLACE, "read_only": B,
                 "take_over": {**B, "description": "disconnects the Roblox Studio that has the place open; only when the user asked"},
                 "timeout": {**N, "description": "seconds to wait for the join (default 45)"},
                 "rebuild": {**B, "description": "false joins with the stale binary instead of rebuilding it"}}),
    "disconnect": (tool_disconnect, "Release this session's use of the Team Create observer. The observer is shared: it "
                   "only stops when no other session that connected still uses it (force=true stops it for everyone; "
                   "only when the user asked).",
                   {**PLACE, "force": {**B, "description": "stop it even while other sessions use it"}}),
    "studio": (tool_studio, "Roblox Studio control: open (hands the place to Studio, stopping the observer), save (never "
               "publishes), saved (autosave check), close (saves first, never forced; reconnect=true then rejoins Team "
               "Create without Studio). Open Studio only for play tests, terrain, assets or anything the other tools "
               "cannot do: code every change first, then open once, test, and close with reconnect.",
               {**PLACE, "action": {**S, "enum": ["open", "save", "saved", "close"]}, "notes": S,
                "reconnect": {**B, "description": "with action=close: start the Team Create observer again once Studio quit"}}),
    "search": (tool_search, "Search current script files (including unsent edits); observed=true searches the last "
               "place snapshot.", {"query": S, **PLACE, "limit": N, "observed": B}),
    "read_script": (tool_read_script, "Bounded, numbered read of a script file.", {**PLACE, **FILE, "start": N, "lines": N}),
    "changes": (tool_changes, "Local script edits not yet in the place.", {**PLACE}),
    "apply": (tool_apply, "Send one held or pending script file now and wait for confirmation (auto-sync normally does "
              "this). force overwrites a place-side change and needs confirm.", {**PLACE, **FILE, "wait": N, "force": B, **CONFIRM}),
    "hold": (tool_hold, "checkout holds a script (no auto-send) for long edits; release drops the hold; rebase merges "
             "place changes into the local file (keep=local|studio settles a conflict with one whole version; the other "
             "stays in history; after keep=local call apply); resume retries a blocked file.",
             {**PLACE, **FILE, "action": {**S, "enum": ["checkout", "release", "rebase", "resume"]},
              "keep": {**S, "enum": ["local", "studio"]}}),
    "wait_synced": (tool_wait_synced, "After saving script files: wait until the edits are applied to the live place or "
                    "rejected for a conflict. Saved several files? Pass them all in paths (one call waits for every file "
                    "at once; do not call it once per file or in parallel); with neither path nor paths it waits for "
                    "every pending file. During Play it returns at once with blocked_by=play (edits are sent after Play). check_syntax=true also compiles the files "
                    "like loadstring and reports syntax errors (use it after larger edits).",
                    {**PLACE, **FILE, "paths": {"type": "array", "items": S,
                                                "description": "several saved files, waited together"},
                     "timeout": N, "check_syntax": B}),
    "verify_sync": (tool_verify_sync, "Check that the local files match the place: compares every file in "
                    "studio/<place>/Files with the last observed place source and lists differing files (with their sync "
                    "state), local-only files, scripts without a local file, and ambiguous scripts (siblings with the same "
                    "name, which never sync; ambiguous_groups names, ambiguous_scripts scripts in them) with a rename "
                    "suggestion. Read-only; use it instead of comparing by hand.",
                    {**PLACE, "limit": {**N, "description": "max paths per list (default 20)"}}),
    "console": (tool_console, "Studio's Output (print, warn, errors with stack) from Edit, the Play server and the Play client, "
                "forwarded by the StudioWorkflow plugin. Each call returns only lines new since your previous call "
                "(since=0 reads everything kept); repeated lines come once with a count. Use it after execute_luau or "
                "during a Play test instead of screenshots.",
                {**PLACE, "level": {"type": "array", "items": {**S, "enum": ["output", "info", "warning", "error"]},
                                    "description": "only these levels (e.g. [\"error\", \"warning\"])"},
                 "source": {**S, "enum": ["edit", "server", "client"]},
                 "contains": {**S, "description": "case-insensitive text filter"},
                 "since": {**N, "description": "seq cursor; default: where your last console call stopped"},
                 "limit": {**N, "description": "max distinct lines (default 100, newest kept)"}}),
    "check_syntax": (tool_check_syntax, "Syntax check: compiles every script file in studio/<place>/Files like "
                     "loadstring(source) (nothing runs) and lists the files that do not compile, with line and message. "
                     "Offline, no Studio needed. For one edited file prefer wait_synced with check_syntax=true.",
                     {**PLACE, **FILE, "paths": {"type": "array", "items": S,
                                                 "description": "only these files (default: every file)"},
                      "limit": {**N, "description": "max errors listed (default 50)"}}),
    "rbxl_query": (tool_rbxl_query, "Inspect a .rbxl/.rbxm/.rbxlx/.rbxmx file offline: tree, find, get properties, "
                   "export a subtree as .rbxm. Use instead of writing Lune scripts. Paths are dotted names from the "
                   "file's top-level instances (Workspace.Map.Door); duplicate names pick the first and report ambiguous. "
                   "Enums come by name (Enum.Material.Neon); a property the file keeps under another name is found "
                   "anyway (ClockTime is stored as TimeOfDay, Position inside CFrame: stored_as says which). The file "
                   "stays decoded between calls, so only the first query of a big place is slow.",
                   {"file": {**S, "description": "place/model file; relative paths resolve against the game folder"},
                    "action": {**S, "enum": ["tree", "find", "get", "export"], "description": "default tree"},
                    "path": {**S, "description": "tree: start (default: top level); get/export: the instance"},
                    "name": {**S, "description": "find: case-insensitive substring of the name"},
                    "class": {**S, "description": "find: exact ClassName"},
                    "under": {**S, "description": "find: only below this path"},
                    "depth": {**N, "description": "tree: levels (default 2)"},
                    "limit": {**N, "description": "tree: max nodes (200); find: max matches (100)"},
                    "properties": {"type": "array", "items": S, "description": "get: only these properties"},
                    "out": {**S, "description": "export: .rbxm file to write, inside the game folder"},
                    "overwrite": {**B, "description": "export: replace an existing out file"},
                    **PLACE}),
    "history": (tool_history,"Sync events for a script file, or one operation by id.", {**PLACE, **FILE, "operation": S}),
    "pause_sync": (tool_pause_sync, "Pause (paused=true) or resume outbound sync.", {**PLACE, "paused": B, "reason": S}),
    "checkpoint": (tool_checkpoint, "Commit the current place scripts to the workspace's local git history.", {**PLACE}),
    "explorer": (tool_explorer, "Live DataModel tree (needs connect): children of path down to depth (1-6); class filters "
                 "by IsA.", {**PLACE, **PATH, "depth": N, "class": S, "limit": N}),
    "get_instance": (tool_get_instance, "Live instance details: set properties (or the listed ones with defaults), "
                     "attributes, tags, script file.", {**PLACE, **PATH, "properties": {**A, "items": S}}),
    "find_instances": (tool_find_instances, "Find live instances by name (substring unless exact) and/or class (IsA).",
                       {**PLACE, "name": S, "class": S, "under": S, "exact": B, "limit": N}),
    "set_properties": (tool_set_properties, "Change live instance properties, replicated to collaborators. Values: numbers, "
                       "strings, booleans, [x,y,z], [r,g,b] or \"#rrggbb\", UDim2 [xs,xo,ys,yo], enum item names, "
                       "instance paths for refs; Name, Parent (path), Attributes {k: v|null}, Tags [..]. Edit script source through its file.",
                       {**PLACE, **PATH, "properties": O}),
    "create_instance": (tool_create_instance, "Create a live instance under parent (scripts take source and appear as "
                        "files).", {**PLACE, "parent": S, "class": S, "name": S, "properties": O, "source": S}),
    "delete_instance": (tool_delete_instance, "Delete a live instance and its descendants (undo can restore it while connected).", {**PLACE, **PATH, **CONFIRM}),
    "live_luau": (tool_live_luau, "Run Luau like Studio's command bar (Edit) on the live Team Create DataModel without "
                  "Studio (needs connect): returns output, error with line, and the return value. Changes replicate to "
                  "collaborators (confirm; undo reverts); read_only=true runs on a scratch copy. timeout s (default 10, max 15).",
                  {**PLACE, "code": S, "read_only": B, "timeout": N, **CONFIRM}),
    "play_test": (tool_play_test, "Headless Play test without Studio (kiu-engine). Plays the live place (needs connect), or "
                  'with source="saved" the version last saved to Roblox (no connect: works while Roblox Studio has the '
                  'place open), source="last" the copy the last live run exported, or file = a local place file. '
                  "local_scripts=true plays the workspace's script files (studio/<place>/Files) over that place's own "
                  'scripts: with source="saved" it tests script edits Roblox has not saved yet, without connect (only '
                  "scripts; instances and properties stay as that version has them; local_scripts in the report lists "
                  "what changed). "
                  "PLAIN RUN: plays seconds of game time at real speed (default 10, max 300); the time the place takes to "
                  "start is not counted (real_seconds in the report; stopped when a slow place used up the real time "
                  "allowed before playing them). probe (Luau returning a value) starts "
                  "with the run and its return ENDS the run: to look at the game later, wait inside it (task.wait). "
                  "Returns grouped problems, output, engine gaps (APIs not emulated) and the probe result. Isolated per "
                  "run: local DataStores only, HTTP off unless allow_http (public internet only), never saves or "
                  "publishes. profile keeps one player's local saves between runs (reset_profile wipes it; another user "
                  "needs another profile); user = Roblox username or UserId. seed_from_real (with profile + user) first "
                  "copies that player's real save into the profile, read-only (Open Cloud get; never writes or locks the "
                  "real data, the player's live session is untouched; the copy's ProfileStore/Lapis session lock is "
                  "cleared); which entries: seed or play_test.seed in studio-workflow.json. "
                  'VISUAL: use file or source="saved" with {"capture":true} steps for viewport PNGs in visual.captures. '
                  '{"capture":{"focus":"Workspace.Map.Sign"}} alone skips Play. Set mode="play" for runtime targets. '
                  'Use click_3d with the player camera and expect before the next capture. No window. Without captures the GPU stays off. '
                  "SCRIPTED RUN (any of the fields below): acts as the player, stepped at 60 Hz faster than real time "
                  "(the game's clocks follow). steps = actions in order, one per object, stopping at the first that "
                  'fails: {"click": button text/name/path} {"prompt": ActionText/name} {"fire": remote, "args": [..]} '
                  '{"key": "E", "hold": s} {"action": bound action} {"text": "..", "into": TextBox} '
                  '{"wait": s | Luau condition} {"run": Luau}; options: times, every (s), expect (Luau condition), '
                  "timeout (s), on, optional. A step waits for its target or condition up to timeout (default 5 s of "
                  "game time) before it fails, optional or not: give a short timeout to a target that may not exist. "
                  "seconds = game-time cap (default 300, max 3600); real_seconds = real-time cap. watch = {name: Luau} "
                  "says what changed. Luau sees player, gui, character; here probe runs after the steps. "
                  'until = Luau stop condition; speed = "max" or game seconds per real second (time.speed_achieved '
                  "says what a heavy place really reached). "
                  "device = phone|tablet|pc|laptop|console|WxH [portrait] or a list (one run each), with a GUI audit outside visual runs: "
                  'cut off screen, text that does not fit, overlaps ({"layout": true} audits at a step). '
                  'players = how many or which users; "as": 2 in a step acts as the second, Luau sees p1..pN. '
                  "LONG RUNS: the call waits up to wait s and then answers running + run_id while the run goes on; call "
                  'again with only run_id for the report (run_id="last" = the latest run), with cancel=true to stop it. '
                  "Short reply: ok (false when a step failed or the game kicked a player: kicked), summary, each step "
                  "(why and similar names when it failed), watch from/to, errors (the game's own; assets_failed and "
                  "http_off count assets that did not load and web calls refused), not_covered (what still needs "
                  'Studio; each topic once per session); report="full" adds output and details.',
                  {**PLACE, "file": S,
                   "source": {**S, "enum": ["live", "saved", "last"],
                              "description": "live (default, needs connect), saved (downloads the version last saved to "
                                             "Roblox; needs the Open Cloud key), last (the last live export kept)"},
                   "local_scripts": {**B, "description": "play the local script files over the place's own scripts "
                                                         "(file = needs place too)"},
                   "seconds": {**N, "description": "plain run: game seconds played at real speed (default 10, max 300); scripted run: game-time cap (default 300, max 3600)"},
                   "probe": S, "probe_target": {**S, "enum": ["server", "client"]},
                   "allow_http": B, "profile": S, "reset_profile": B, "user": S, "limit": N, "seed_from_real": B,
                   "seed": {"type": "array", "items": O,
                            "description": 'entries to copy, e.g. [{"store": "PlayerData", "key": "Player_{user_id}"}]'},
                   "mode": {**S, "enum": ["edit", "play"], "description": "Focus-only captures default to Edit. Use play for runtime targets."},
                   "steps": {"type": "array", "items": O, "description": 'Ordered actions, including click (text, path or [x,y]), click_3d (Workspace path), '
                             'capture: true or {focus, yaw, pitch, padding, from, at, hud, region:[x,y,w,h], element, scale}. '
                             'Captures need file or source=saved. Assert outcomes with expect before capture.'},
                   "watch": {"description": 'values to follow: {"trait": "player:GetAttribute(\'Trait\')"}'},
                   "until": {**S, "description": "Luau condition that ends the run, e.g. workspace:GetAttribute('Wave') >= 5"},
                   "speed": {"description": '"max" (default) or game seconds per real second (1 = real time)'},
                   "real_seconds": {**N, "description": "scripted run: the most real time each run takes (default 45, max 600); "
                                                        "the report then comes by run_id when it outlasts wait"},
                   "wait": {**N, "description": "seconds this call waits for the report before answering run_id (default 45; "
                                                "MCP clients drop a call after about 60)"},
                   "run_id": {**S, "description": 'read (or cancel) a run started earlier in this session; "last" = the latest'},
                   "cancel": {**B, "description": "with run_id: stop that run"},
                   "device": {"description": '"phone", "tablet", "pc", "laptop", "console", "800x600", "phone portrait", or a list'},
                   "players": {"description": "how many players (2) or their usernames/UserIds, the first included"},
                   "report": {**S, "enum": ["short", "full"]},
                   "on": {**S, "enum": ["server", "client"], "description": "where Luau conditions run (default server)"}}),
    "undo": (tool_undo, "Undo or redo this session's set_properties/create_instance/delete_instance/live_luau calls (one step per call; "
             "skips what a collaborator changed since); history shows the next labels.",
             {**PLACE, "action": {**S, "enum": ["undo", "redo", "history"]}}),
    "studio_tools": (tool_studio_tools, "List the tools of Roblox Studio's own MCP (only while Studio is open); "
                     "names_only=true lists just their names.",
                     {"names_only": {**B, "description": "names without descriptions and arguments"}}),
    "studio_call": (tool_studio_call, "Call a Roblox Studio MCP tool (e.g. run code, play tests, screenshots); studio_id is "
                    "filled in for the place and datamodel_type defaults to Edit. In execute_luau code, "
                    "freshRequire(moduleScript) requires a fresh copy (not the cached old module).", {**PLACE, "tool": S, "arguments": O}),
    "cloud_luau": (tool_cloud_luau, "Run Luau on a Roblox cloud server against the saved place (no Studio; DataModel "
                   "changes are not saved; DataStores work). Returns return values and logs. task polls a running task.",
                   {**PLACE, "script": S, "file": S, "version": N, "timeout": N, "wait": N, "task": S}),
    "game_passes": (monetization("game-passes"), "Game passes via Open Cloud: list, get, create, update (name, "
                    "description, price, isForSale, image file).",
                    {**PLACE, "action": {**S, "enum": ["list", "get", "create", "update"]}, "id": S, "name": S,
                     "description": S, "price": N, "isForSale": B, "isManagedPricingEnabled": B, "isTrialEnabled": B,
                     "image": S, "for_sale": B, "page_token": S}),
    "developer_products": (monetization("developer-products"), "Developer products via Open Cloud: list, get, create, update.",
                           {**PLACE, "action": {**S, "enum": ["list", "get", "create", "update"]}, "id": S, "name": S,
                            "description": S, "price": N, "isForSale": B, "isManagedPricingEnabled": B, "image": S,
                            "for_sale": B, "page_token": S}),
    "datastore": (tool_datastore, "Standard data stores: list_stores, list (keys), get; set, increment and delete change "
                  "live data and need confirm.",
                  {**PLACE, "action": {**S, "enum": ["list_stores", "list", "get", "set", "increment", "delete"]},
                   "store": S, "key": S, "scope": S, "value": {}, "amount": N, "prefix": S, "limit": N, "page_token": S, **CONFIRM}),
    "publish_message": (tool_messaging, "MessagingService publish to every live server.", {**PLACE, "topic": S, "message": S, **CONFIRM}),
    "experience": (tool_experience, "Experience: info (universe and place), update_place (displayName, description, "
                   "serverSize), restart_servers, publish (whole saved place; preview without confirm), publish_history, "
                   "key_check (Open Cloud key scopes).",
                   {**PLACE, "action": {**S, "enum": ["info", "update_place", "restart_servers", "publish", "publish_history", "key_check"]},
                    "displayName": S, "description": S, "serverSize": N, "bleed_minutes": N, "from": S,
                    "only": {**A, "items": S}, **CONFIRM}),
    "badges": (tool_badges, "Badges: create (may spend Robux; confirm) or update (name, description, enabled).",
               {**PLACE, "action": {**S, "enum": ["create", "update"]}, "id": S, "name": S, "description": S,
                "enabled": B, "image": S, "expected_cost": N, **CONFIRM}),
    "bans": (tool_bans, "Experience bans: list, get, ban, unban (ban/unban need confirm).",
             {**PLACE, "action": {**S, "enum": ["list", "get", "ban", "unban"]}, "user_id": S, "duration_seconds": N,
              "display_reason": S, "private_reason": S, "exclude_alts": B, "page_token": S, **CONFIRM}),
    "packages": (tool_packages, "Packages with scripts: list, or publish a version (preview without confirm; offline "
                 "builds it without Studio).", {**PLACE, "action": {**S, "enum": ["list", "publish"]}, "package": S,
                                                    "offline": B, **CONFIRM}),
}


# --- JSON-RPC over stdio ---

def describe():
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": properties}}
            for name, (_, description, properties) in TOOLS.items()]


def render(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT] + f"... [truncated {len(text) - MAX_OUTPUT} chars; narrow the request]"
    return text


INSTRUCTIONS = ("Roblox game workspace (outside one, call setup with the place_id first). Scripts are local .luau files under studio/<place>/Files: read and edit them with "
                "normal file tools, then call wait_synced once with every saved path (paths). studio/<place>/Source is a read-only "
                "mirror of the place: never edit it and leave it out of searches. Call status first (if it warns about versions, call update); connect joins Team Create without Studio, "
                "which also enables explorer/get_instance/set_properties/create_instance/live_luau. play_test runs a headless Play without "
                "Studio (source=\"saved\" when Studio has the place open: never take_over a Studio the user works in). Open Studio (studio action=open) only for real play tests, terrain or assets, and close it with reconnect=true. verify_sync checks that files and place match. "
                "Never pass confirm=true unless the user asked for that action. These tools are already registered: the client "
                "prefixes their names (Claude Code plugin: mcp__plugin_studioworkflow_studioworkflow__<tool>; Synara connector: "
                "mcp__studioworkflow_connector__<tool>). Call them by that full name; do not register the server again or fall back to the CLI.")


def handle(game, message):
    method = message.get("method")
    if method == "initialize":
        return {"protocolVersion": message.get("params", {}).get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "studioworkflow", "version": "2.0.0"},
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": describe()}
    if method == "tools/call":
        params = message.get("params", {})
        name = params.get("name")
        if name not in TOOLS:
            raise LookupError(f"Unknown tool {name}")
        try:
            value = call_tool(game, name, params.get("arguments") or {})
            return {"content": [{"type": "text", "text": render(value)}]}
        except Exception as error:
            # Refusals read the same whichever layer raised them. Any other type is named, since it is a bug.
            refusal = isinstance(error, ToolError) or type(error) in (ValueError, RuntimeError)
            kind = "ToolError" if refusal else type(error).__name__
            return {"content": [{"type": "text", "text": f"{kind}: {error}"}], "isError": True}
    raise LookupError(f"Method not found: {method}")


def find_workspace(start: Path):
    for directory in (start, *start.parents):
        if (directory / "studio-workflow.json").is_file():
            return directory
    return None


def find_target(start: Path):
    from .projects import CATALOG_NAME
    for directory in (start, *start.parents):
        if (directory / "studio-workflow.json").is_file():
            return Game(directory)
        if (directory / CATALOG_NAME).is_file():
            return Catalog(directory)
    return Unconfigured(start)


def workspace_memory_file() -> Path:
    if os.environ.get("STUDIOWORKFLOW_WORKSPACE_MEMORY"):
        return Path(os.environ["STUDIOWORKFLOW_WORKSPACE_MEMORY"])
    from .installation import user_home
    return user_home() / ".studioworkflow" / "workspaces.json"


def remembered_workspace(start: Path):
    """Lets a restarted server started from a non-game folder (a hub) find the game that setup bound to it."""
    try:
        folder = json.loads(workspace_memory_file().read_text(encoding="utf-8")).get(str(start))
    except (OSError, ValueError, AttributeError):
        return None
    return Path(folder) if folder and (Path(folder) / "studio-workflow.json").is_file() else None


def remember_workspace(start: Path, folder: Path):
    memory = workspace_memory_file()
    try:
        known = json.loads(memory.read_text(encoding="utf-8"))
        known = known if isinstance(known, dict) else {}
    except (OSError, ValueError):
        known = {}
    known[str(start)] = str(folder)
    try:
        memory.parent.mkdir(parents=True, exist_ok=True)
        memory.write_text(json.dumps(known, indent=1, sort_keys=True), encoding="utf-8")
    except OSError:
        pass  # setup still works for this session


class Unconfigured:
    """Stands in for Game outside a workspace so tools/list still works."""

    def __init__(self, start):
        self.start = start
        folder = remembered_workspace(start)
        self.resolved = Game(folder) if folder else None

    def __getattr__(self, name):
        raise ToolError(f"No studio-workflow.json in {self.start} or its parents. Call the setup tool with the game's "
                        "place_id to configure this folder (or open the agent in a configured game or projects catalog folder).")

    def close(self):
        if self.resolved is not None:
            self.resolved.close()


class Calls:
    """Tracks notifications/cancelled. Requests run one at a time, so a long tool only learns it was cancelled
    through the reader thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.current = None
        self.stop = None
        self.abandoned = set()

    def begin(self, request_id):
        """False when the request was cancelled while queued."""
        with self.lock:
            if request_id in self.abandoned:
                self.abandoned.discard(request_id)
                return False
            self.current, self.stop = request_id, None
            return True

    def end(self):
        with self.lock:
            wanted = self.current not in self.abandoned
            self.abandoned.discard(self.current)
            self.current, self.stop = None, None
            return wanted

    def on_give_up(self, stop):
        with self.lock:
            if self.current is None:
                return
            self.stop = stop
            abandoned = self.current in self.abandoned
        if abandoned:
            stop()

    def gave_up(self):
        with self.lock:
            return self.current is not None and self.current in self.abandoned

    def cancel(self, request_id):
        with self.lock:
            self.abandoned.add(request_id)
            stop = self.stop if request_id == self.current else None
        if stop is not None:
            stop()


CALLS = Calls()


def read_messages(stream, inbox, calls=None):
    """Cancellations are applied at once instead of waiting behind queued requests."""
    calls = calls or CALLS
    try:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("method") == "notifications/cancelled":
                params = message.get("params")
                if isinstance(params, dict) and params.get("requestId") is not None:
                    calls.cancel(params["requestId"])
            elif "id" in message:
                inbox.put(message)
    finally:
        inbox.put(None)


def answer(game, message):
    try:
        return {"jsonrpc": "2.0", "id": message["id"], "result": handle(game, message)}
    except LookupError as error:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": str(error)}}
    except Exception as error:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32603, "message": str(error)}}


def serve(root: Path | None):
    from . import rbxl
    # Keep the real stdout for JSON-RPC. Stray prints from commands or children go to stderr.
    channel = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    start = Path(os.environ.get("STUDIOWORKFLOW_ROOT") or root or os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    game = find_target(start.resolve())
    rbxl.KEEP_OPEN = True  # decode a place file once per session, not per query
    inbox = queue.Queue()
    threading.Thread(target=read_messages, args=(sys.stdin, inbox), name="stdin", daemon=True).start()
    try:
        while True:
            message = inbox.get()
            if message is None:
                break
            if not CALLS.begin(message["id"]):
                continue
            try:
                reply = answer(game, message)
            finally:
                wanted = CALLS.end()
            if wanted:
                channel.write(json.dumps(reply, ensure_ascii=False) + "\n")
                channel.flush()
    finally:
        cancel_plays()
        rbxl.close_server()
        game.close()


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    root = Path(arguments[arguments.index("--root") + 1]) if "--root" in arguments else None
    sys.stdin.reconfigure(encoding="utf-8")
    serve(root)


if __name__ == "__main__":
    main()
