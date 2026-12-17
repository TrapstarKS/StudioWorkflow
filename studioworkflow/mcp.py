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
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import binaries, replication, studio_session
from .config import read_config

PROTOCOL_VERSION = "2025-06-18"
REPOSITORY = Path(__file__).resolve().parent.parent
LIVE_STATES = ("live", "joining", "reconnecting", "starting")
STOPPED_STATES = ("studio-open", "stopped", "handed-over-to-studio", "exited")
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
        super().__init__(f"The Team Create observer is not live for this place ({detail}). Use connect when authorized "
                         "and the place is closed. While Studio has it open, leave Play running "
                         "(take_over would disconnect the user's Studio). For separate work without connect use rbxl_query file=, "
                         'play_test file= or source="saved".')


# --- workspace access ---

class Game:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.config = read_config(self.root)
        self.state = self.root / ".studio-workflow"
        self._cloud = None
        self._studio = None
        self._studio_tools = None
        self._studio_listing = None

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
        if arguments and arguments[0] in ("studio-open", "studio-close"):
            self.close()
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
            warnings.append("The Studio plugin is older than this StudioWorkflow. Schedule an authorized update outside "
                            "Play. The updated plugin loads the next time the place opens in Studio.")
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
        path = self.state / f"tc-{place}.json"
        try:
            if path.is_symlink():
                raise ToolError("Cannot verify a linked observer status file.")
            status = read_observer_record(path)
        except FileNotFoundError:
            return {"state": "not-started"}
        except (OSError, ValueError, RecursionError) as error:
            raise ToolError("Cannot read observer status. Check its state file and permissions before reconnecting.") from error
        if (not isinstance(status, dict) or status.get("state") not in LIVE_STATES + STOPPED_STATES
                or status.get("alias", place) != place
                or ("place_id" in status and studio_place_id(status["place_id"]) != studio_place_id(self.place_id(place)))):
            raise ToolError("Invalid observer status. Check the state file before reconnecting.")
        if (status["state"] in LIVE_STATES or "pid" in status) and not valid_process_record(status):
            raise ToolError("Invalid observer process identity. Check the state file and PID before reconnecting.")
        if status["state"] in LIVE_STATES and not process_matches(status):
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
        if CALLS.gave_up():
            raise ToolError("StudioMCP request cancelled")
        if self._studio is not None and studio_healthy(self._studio):
            CALLS.on_give_up(self._studio.close)
            return self._studio
        self.close()
        recovery = ("Check the Roblox Studio installation and launch permissions on Windows (Roblox/mcp.bat) "
                    "or macOS (RobloxStudio.app in /Applications or ~/Applications).")
        try:
            command = studio_mcp_command()
            if CALLS.gave_up():
                raise ToolError("StudioMCP request cancelled")
            if not command:
                raise ToolError(f"Cannot find StudioMCP. {recovery}")
            proxy = StudioMCP(command, timeout=120)
            CALLS.on_give_up(proxy.close)
            self._studio = proxy.__enter__()
        except OSError as error:
            raise ToolError(f"Cannot start StudioMCP ({type(error).__name__}). {recovery}") from error
        require_studio(self._studio, self)
        return self._studio

    def studio_tools(self, refresh=False, *, proxy=None):
        if proxy is None:
            proxy = self.studio()
        require_studio(proxy, self)
        if self._studio_tools is None or refresh:
            self._studio_tools = None
            listing = proxy.request("tools/list", {})
            tools = listing["tools"]
            require_studio(proxy, self)
            if listing.get("nextCursor"):
                raise ToolError("Incomplete StudioMCP tool list. Check the editor before continuing.")
            if len({tool["name"] for tool in tools}) != len(tools):
                raise ToolError("StudioMCP returned duplicate tool names. Check the Studio session.")
            self._studio_tools = tools
        return self._studio_tools

    def close(self):
        proxy = self._studio
        self._studio = self._studio_tools = self._studio_listing = None
        if proxy is not None:
            with contextlib.suppress(Exception):
                proxy.close()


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

    @staticmethod
    def _entry(projects, project):
        if project not in projects:
            raise ToolError(f"Unknown project {project!r}; registered: {', '.join(sorted(projects)) or 'none'}")
        return projects[project]

    def game(self, project):
        root = Path(self._entry(self.projects.read(), project)["root"]).resolve()
        if project in self._games and self._games[project].root != root:
            self._games.pop(project).close()
        if project not in self._games:
            self._games[project] = Game(root)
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

    def route(self, place, *, studio=False):
        """Accepts project/alias, a bare alias unique across projects, or a project name."""
        project, alias = self._select(place, studio=studio)
        return self.game(project), alias

    def _select(self, place, *, studio=False):
        if place and "/" in place:
            project, alias = place.split("/", 1)
            return project, alias
        targets = self.targets()
        labels = ", ".join(f"{p}/{a}" for p, a in targets) or "none"
        if place:
            by_alias = [project for project, alias in targets if alias == place]
            if len(by_alias) > 1:
                raise ToolError(f"{place!r} is in several projects; use project/alias: {labels}")
            if by_alias:
                if studio and place != by_alias[0] and place in self.projects.read():
                    raise ToolError("A Studio place alias also names another project. Use project/alias.")
                return by_alias[0], place
            if place in {project for project, _ in targets}:
                return place, None
            raise ToolError(f"Unknown place {place!r}; available: {labels}")
        projects = {t[0] for t in targets}
        if len(projects) != 1:
            raise ToolError(f"Choose a place (project/alias): {labels}")
        return projects.pop(), None

    def last_play_project(self, arguments):
        # Select a candidate without replacing a cached Game or closing a Studio proxy.
        projects = self.projects.read()
        if "place" not in arguments:
            if len(projects) != 1:
                raise ToolError("Choose a workspace for last with project/alias.")
            project = next(iter(projects))
        else:
            place = arguments["place"]
            if not isinstance(place, str) or not place.strip():
                raise ToolError("Choose a place with project/alias.")
            project, _ = self._select(place)
            if place in projects and project != place:
                raise ToolError("This alias also names another project. Use project/alias.")
        root = Path(self._entry(projects, project)["root"])
        # Registered UNC roots are already absolute. Don't probe a share to look for a local job.
        return project, root if str(root).replace("\\", "/").startswith("//") else root.resolve()

    def isolated_workspace(self, arguments):
        # A bare name could resolve to a place alias in a different project.
        if "place" in arguments:
            route = arguments["place"]
            if not isinstance(route, str) or not re.fullmatch(ISOLATED_ROUTE["pattern"], route):
                raise ToolError('Isolated Play uses place="project/alias" only for catalog routing.')
            project, alias = route.split("/")
            entry = self._entry(self.projects.read(), project)
        else:
            projects = self.projects.read()
            if len(projects) != 1:
                raise ToolError('Choose a workspace for isolated Play with place="project/alias".')
            entry = next(iter(projects.values()))
            alias = None
        # Read current aliases without replacing a cached Game or closing its Studio proxy.
        if str(entry["root"]).replace("\\", "/").startswith("//"):
            raise ToolError("Isolated Play needs a local workspace.")
        game = Game(Path(entry["root"]))
        if game.config["installation_id"] != entry["installation_id"]:
            raise ToolError("The workspace installation changed. Register this project again.")
        if alias is not None:
            game.place(alias)
        return game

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
    if not isinstance(arguments, dict):
        raise ToolError("arguments must be an object")
    function = TOOLS[name][0]
    if name == "play_test":
        if isinstance(target, Catalog) and "replication" in arguments:
            payload = arguments.copy()
            payload.pop("place", None)
            payload, _ = play_arguments(payload)
            return function(target.isolated_workspace(arguments), payload)
        play_arguments(arguments)
    for field, schema in TOOLS[name][2].items():
        if schema.get("type") == "boolean" and field in arguments:
            flag(arguments, field)
    if isinstance(target, Unconfigured) and target.resolved is not None:
        target = target.resolved
    if name == "setup":
        return function(target, arguments)
    if not isinstance(target, Catalog):
        return function(target, arguments)
    if name == "status":
        return catalog_status(target, arguments)
    if name == "play_test" and "run_id" in arguments:
        # Keep the original route until we know which job "last" denotes.
        return function(target, arguments)
    if name in ("studio_call", "studio_tools") and "place" in arguments:
        place = arguments["place"]
        if not isinstance(place, str) or not place.strip() or place.endswith("/"):
            raise ToolError(f"Choose a project or project/alias for {name}.")
    game, alias = target.route(arguments.get("place"), studio=name in ("studio_call", "studio_tools"))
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
    options = {}
    if command[1:2] == ["build"] and Path(command[0]).stem.lower() == "cargo":
        command = [*command, "-j", "1"]
        options.update(cwd=REPOSITORY, env=dict(os.environ, CARGO_BUILD_JOBS="1", RAYON_NUM_THREADS="1"))
    if os.name == "nt":
        options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW
    else:
        options["start_new_session"] = True
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, **options)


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
    except PermissionError:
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
    if sys.platform == "darwin":
        from . import mac_process
        return mac_process.process_identity(pid)
    if not pid_alive(pid):
        return None
    if os.name == "nt":
        return _windows_identity(pid)
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe")), None
    except OSError:
        return None, None


# Observer status and legacy leases can record wall time after launch.
PROCESS_START_TOLERANCE_SECONDS = 5


def read_observer_record(path):
    def unique_fields(pairs):
        record = dict(pairs)
        if len(record) != len(pairs):
            raise ValueError("Duplicate observer metadata")
        return record

    def invalid_number(_):
        raise ValueError("Invalid observer metadata number")

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields, parse_constant=invalid_number)


def valid_process_record(record):
    if not isinstance(record, dict):
        return False
    pid = record.get("pid")
    if type(pid) is not int or not 0 < pid <= (0xffffffff if os.name == "nt" else 0x7fffffff):
        return False
    for field in ("started", "process_started"):
        value = record.get(field)
        if value is not None and (type(value) not in (int, float) or not 0 < value < float("inf")):
            return False
    exe = record.get("exe")
    return exe is None or (isinstance(exe, str) and bool(exe.strip()) and not re.search(r"[/\\\x00]", exe))


def process_matches(record):
    """Windows reuses PIDs right away, so also match the exe name and start time when we have them."""
    identity = process_identity(record.get("pid"))
    if identity is None:
        return False
    name, created = identity
    exe = record.get("exe")
    if isinstance(exe, str) and exe and name and name.lower() != exe.lower():
        return False
    exact = record.get("process_started")
    if created is not None and type(exact) in (int, float) and exact > 0:
        return created == exact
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
    from .bridge import atomic_write
    directory = lease_directory(game, place)
    others = live_leases(game, place, exclude_self=True)
    name, created = process_identity(os.getpid()) or (None, None)
    # sys.executable may be a symlink and is not evidence of the native process name.
    record = {"pid": os.getpid(), "started": created if created is not None else time.time(), "exe": name}
    if created is not None:
        record["process_started"] = created
    atomic_write(directory / f"{os.getpid()}.json", json.dumps(record))
    return len(others) + 1


def lease_files(game, place):
    directory = lease_directory(game, place)
    try:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or (os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ToolError("Cannot verify the observer lease directory. Check the workspace before reconnecting.")
        return sorted(p for p in directory.iterdir() if p.name.lower().endswith(".json"))
    except FileNotFoundError:
        return []
    except OSError as error:
        raise ToolError("Cannot list observer leases. Check the workspace permissions.") from error


def live_leases(game, place, *, exclude_self=False, release_self=False):
    """Only a matching record with a known dead or reused PID can expire."""
    holders = []
    stale = []
    for path in lease_files(game, place):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ToolError("Cannot verify an observer lease. Check for links in the lease directory.")
            record = read_observer_record(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError) as error:
            raise ToolError("Cannot read an observer lease. Check the JSON file and permissions.") from error
        if not valid_process_record(record) or path.name != f"{record['pid']}.json":
            raise ToolError("Invalid observer lease. Check the process identity and PID filename before retrying.")
        own = record["pid"] == os.getpid()
        if (own and release_self) or not process_matches(record):
            stale.append((path, info))
        elif not (exclude_self and own):
            holders.append(record)
    for path, info in stale:
        try:
            current = path.lstat()
            if (not os.path.samestat(info, current) or current.st_size != info.st_size
                    or current.st_mtime_ns != info.st_mtime_ns):
                raise ToolError("An observer lease changed. Check status and retry.")
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ToolError("Cannot release an observer lease. Check the workspace permissions.") from error
    return holders


def clear_leases(game, place):
    for path in lease_files(game, place):
        path.unlink(missing_ok=True)


# --- observer binary freshness ---

OBSERVER_SOURCES = ("src/**/*.rs", "Cargo.toml", "Cargo.lock")


def observer_build_age():
    """(binary mtime, newest source mtime, last time known current), or None.
    cargo leaves the binary untouched when only another binary's source changed, so our build stamp counts too."""
    if os.environ.get("STUDIOWORKFLOW_TC") or binaries.prebuilt.installed(binaries.file_name("studioworkflow-tc")):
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
BUILD_LOG_TAIL_BYTES = 8192
REBUILD = {}


def rebuild_observer(log_path, wait=REBUILD_WAIT_SECONDS):
    """Returns ("built", None), ("running", seconds so far) or ("failed", why)."""
    from .bridge import lock_file
    target = binaries.build_folder(REPOSITORY).parent
    try:
        target.mkdir(parents=True, exist_ok=True)
        with (target / ".studioworkflow-build.lock").open("a+b") as gate:
            try:
                lock_file(gate, blocking=False)
            except BlockingIOError:
                return "running", 0
            return _rebuild_locked(log_path, wait, gate)
    except OSError as error:
        if REBUILD:
            raise ToolError("Cannot track the observer build. Check the target folder and build log.") from error
        return "failed", "Cannot start or monitor cargo. Check cargo and local write permissions."


def build_failure(log, returncode):
    try:
        with log.open("rb", buffering=0) as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - BUILD_LOG_TAIL_BYTES))
            tail = stream.read(BUILD_LOG_TAIL_BYTES)
    except OSError:
        tail = b""
    # Compiler messages can include private paths, source and authenticated URLs.
    codes = dict.fromkeys(re.findall(rb"(?m)^error\[(E[0-9]{4})\]:", tail))
    detail = ", ".join(code.decode("ascii") for code in list(codes)[-3:])
    return (f"cargo exited with code {returncode}" + (f" ({detail})" if detail else "")
            + ". Check .studio-workflow/tc-build.log locally.")


def cargo_executable() -> str | None:
    cargo = binaries.on_path(binaries.file_name("cargo"))
    return str(cargo) if cargo is not None else None


def _rebuild_locked(log_path, wait, gate):
    # The MCP server can exit before its detached cargo child, or wait between connect calls.
    gate.seek(0)
    try:
        owner = json.loads(gate.read(512) or b"{}")
    except ValueError:
        owner = {}
    process = REBUILD.get("process")
    if isinstance(owner, dict) and type(owner.get("pid")) is int and owner["pid"] != getattr(process, "pid", None):
        if process_matches(owner):
            started = owner.get("started")
            now = int(time.time())
            return "running", now - started if type(started) is int and 0 < started <= now else 0
    if process is None:
        cargo = cargo_executable()
        if cargo is None:
            return "failed", "cargo is not installed"
        command = [cargo, "build", "--locked", "--release", "--manifest-path", str(REPOSITORY / "tc" / "Cargo.toml")]
        with open(log_path, "wb") as log:
            process = spawn(command, log)
        REBUILD.update(process=process, log=Path(log_path), started=time.monotonic())
        pid = getattr(process, "pid", None)
        if type(pid) is int:
            _, created = process_identity(pid) or (None, None)
            gate.truncate(0)
            gate.write(json.dumps({"pid": pid, "started": int(time.time()), "process_started": created}).encode())
            gate.flush()
    deadline = time.monotonic() + max(0.0, wait)
    delays = backoff(1.0)
    while process.poll() is None:
        if time.monotonic() >= deadline:
            return "running", round(time.monotonic() - REBUILD["started"])
        pause(delays, deadline)
    gate.truncate(0)
    log = REBUILD["log"]
    REBUILD.clear()
    if process.returncode != 0:
        return "failed", build_failure(log, process.returncode)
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


def flag(arguments, field):
    value = arguments.get(field, False)
    if type(value) is not bool:
        raise ToolError(f"{field} must be a boolean (true or false)")
    return value


def require_confirm(arguments, what):
    if not flag(arguments, "confirm"):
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


def observer_stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ToolError("Cannot inspect observer status. Check the workspace permissions.") from error
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def ensure_observer_start(game, place, current):
    others = live_leases(game, place, exclude_self=True)
    if others and current.get("state") == "not-started":
        raise ToolError("Observer status is missing while another session holds a lease. Verify the observer before reconnecting.")


def tool_connect(game, a):
    place = game.place(a.get("place"))
    status_path = game.state / f"tc-{place}.json"
    stamp = observer_stamp(status_path)
    current = game.observer_status(place)
    if current.get("state") in LIVE_STATES:
        result = {"already_running": True, "observer": summarize_observer(current), "users": hold_lease(game, place),
                  "note": "Shared with every session that connected: do not disconnect it while others work"}
        outdated = observer_outdated(current)
        if outdated:
            result["observer_outdated"] = outdated
        return result
    ensure_observer_start(game, place, current)
    began = time.monotonic()
    rebuild = {}
    if a.get("rebuild", True) and (REBUILD or observer_binary_stale()):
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
    # Another session can join during a slow rebuild or bridge startup.
    ensure_observer_start(game, place, current)
    if observer_stamp(status_path) != stamp:
        raise ToolError("Observer status changed during startup. Check status before reconnecting.")
    if stamp is not None:
        status_path.unlink()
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
            hint = {4: "Roblox Studio has this place open. Keep Play running. take_over disconnects Studio and "
                       "requires explicit approval. Retry an authorized connect after verifying the place is closed.",
                    2: f"Configuration error; see {log_file}"}.get(code, f"See {log_file}")
            raise ToolError(f"Team Create observer exited with code {code}. {hint}".strip())
        pause(delays, deadline)
    hold_lease(game, place)  # still joining, but this session uses it
    waited = round(time.monotonic() - started, 1)
    return {"connected": False, "note": f"Still joining after {waited:g} s (it goes on by itself); call status shortly.",
            "observer": summarize_observer(status), "waited_seconds": waited, **rebuild}


def tool_disconnect(game, a):
    place = game.place(a.get("place"))
    force = flag(a, "force")
    status = game.observer_status(place)
    missing = status.get("state") == "not-started"
    others = live_leases(game, place, release_self=True) if missing or not force else []
    if status.get("state") not in LIVE_STATES:
        if missing and others:
            raise ToolError("Observer status is missing. Other sessions still hold leases. Verify the observer before retrying.")
        if force and not missing:
            clear_leases(game, place)
        return {"stopped": False, "note": "The Team Create observer is not running"}
    if others:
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
    if result["stopped"] and force:
        clear_leases(game, place)
    if not result["stopped"]:  # not "note", for the same reason as above
        result["error"] = "The observer still runs 30 s after the stop request; call disconnect again, then status"
    return result


def tool_studio(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "open")
    if action in ("open", "save", "close") and isinstance(game, Game):
        game._studio_listing = game._studio_tools = None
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
                "note": "Studio owns the connection now. Its StudioWorkflow plugin handles sync. Keep Play running "
                        "during edits and checks. Saving, closing and reconnecting each need separate user approval."}
    if action == "save":
        return game.cli("studio-save", "--place", place, *(["--notes", a["notes"]] if a.get("notes") else []))
    if action == "saved":
        return game.cli("studio-saved", "--place", place)
    if action == "close":
        reconnect = flag(a, "reconnect")
        closed = game.cli("studio-close", "--place", place)
        if not reconnect:
            return closed
        if CALLS.gave_up() or not studio_closed(closed, place):
            return {"studio": closed, "reconnected": False,
                    "note": "Observer reconnect skipped. Check the close result and Studio session before connecting."}
        try:
            result = tool_connect(game, {"place": place})
            connected = result.get("connected") is True or result.get("already_running") is True
            return {"studio": closed, "reconnected": connected, **result}
        except ToolError as error:
            return {"studio": closed, "reconnected": False, "error": str(error)}
    raise ToolError("action must be open, save, saved or close")


def studio_closed(result, place):
    if (not isinstance(result, dict) or result.get("place", place) != place or result.get("error")
            or result.get("state") not in ("closed", "not_open")):
        return False
    if "save" in result:
        saved = result["save"]
        if not isinstance(saved, dict) or saved.get("state") not in ("saved", "nothing_new"):
            return False
    if "save_status" in result:
        status = result["save_status"]
        if not isinstance(status, dict) or status.get("safe_to_close") is not True:
            return False
    return True


# --- source tools ---

def tool_search(game, a):
    arguments = ["search", "--limit", int(a.get("limit", 8))]
    if a.get("place"):
        arguments += ["--place", game.place(a["place"])]
    if a.get("observed"):
        arguments.append("--observed")
    return game.cli(*arguments, "--", a["query"])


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
MAX_PROJECT_PLAYS = 4
MAX_SESSION_PLAYS = 16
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
    if a.get("strict_apis") is True:
        request["strict_apis"] = True
    for field in playtest.SCRIPTED + ("on",):
        if a.get(field) is not None:
            request[field] = a[field]
    return request


def saved_place(game, key, *, captures=None):
    """Returns (file, origin, download to run on the job thread or None)."""
    from . import packages, playtest, studio
    if captures and (not isinstance(key, str) or not playtest.NAME.fullmatch(key)):
        raise ToolError("Invalid capture place alias")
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
    folder = captures.saved if captures else game.state / "play"
    if captures:
        if type(version) is not int or version < 1:
            raise ToolError("Invalid saved place version for capture")
        captures.inspect(saved=True, assets=False)
    else:
        folder.mkdir(parents=True, exist_ok=True)
    stem = f"{key}-saved-v{version}"
    caches = (folder, game.state / "play") if captures else (folder,)
    for cache in caches:
        for suffix in (".rbxl", ".rbxlx"):
            kept = cache / f"{stem}{suffix}"
            available = captures.cached(kept) if captures else kept.is_file()
            if available:
                return kept, origin, None
    target = folder / f"{stem}.rbxl"

    def download(job):
        job.raise_if_cancelled()
        if captures:
            with captures.directory(folder, create=True):
                captures.inspect(saved=True, assets=False)
            job.raise_if_cancelled()
        try:
            data = studio.download_place(api_key, place_id, version)
        except (ValueError, RuntimeError, OSError, KeyError) as error:
            raise RuntimeError(f"Could not download the saved place (v{version}): {error}") from error
        job.raise_if_cancelled()
        final = target if data.startswith(b"<roblox!") else target.with_suffix(".rbxlx")
        if captures:
            with contextlib.suppress(FileExistsError):
                captures.publish(final, data, job)
            if not captures.cached(final):
                raise RuntimeError("Saved capture file is unavailable")
            job.request["file"] = str(final)
            return
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temporary:
            part = Path(temporary.name)
        try:
            part.write_bytes(data)
            job.raise_if_cancelled()
            # A concurrent reader may already have opened this immutable version on Windows.
            with contextlib.suppress(FileExistsError):
                os.rename(part, final)
            for old in folder.glob(f"{key}-saved-v*"):
                if old != final and old.suffix in (".rbxl", ".rbxlx"):
                    with contextlib.suppress(OSError):
                        old.unlink()
        finally:
            part.unlink(missing_ok=True)
        job.request["file"] = str(final)

    return target, origin, download


def play_place(game, a, *, captures=None):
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
        path, origin, download = saved_place(game, key, captures=captures)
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


def pending_plays():
    now = time.monotonic()
    for run_id, job in list(PLAYS.items()):
        if job.done.is_set() and (job.abandoned or now - job.ended > PLAY_KEPT_SECONDS):
            del PLAYS[run_id]
    return PLAYS


def project_plays(root):
    return {run_id: job for run_id, job in pending_plays().items() if job.root == root}


def cancel_plays():
    jobs = list(PLAYS.values())
    for job in jobs:
        job.cancel()
    deadline = time.monotonic() + 5
    for job in jobs:
        if not job.done.is_set():
            job.wait(deadline - time.monotonic())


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


def once_per_session(root, result, full):
    items = result.get("not_covered")
    if not isinstance(items, list):
        return
    fresh, repeated = [], 0
    for item in items:
        topic = str(item).split(":", 1)[0]
        if full or topic in PLAY_TOPICS_ALWAYS or (root, topic) not in PLAY_TOPICS:
            fresh.append(item)
        else:
            repeated += 1
        PLAY_TOPICS.add((root, topic))
    if repeated:
        fresh.append(f'+{repeated} more, as in an earlier report of this session (report="full" repeats them)')
    result["not_covered"] = fresh


def isolated_play_preview(report):
    """Failed runs can be partial. Only copy bounded diagnostic fields into the cursor."""
    def count(value, low=0, high=2**64 - 1):
        return type(value) is int and low <= value <= high

    preview = {}
    evidence = report.get("replication")
    traffic = {}
    if isinstance(evidence, dict):
        if evidence.get("mode") == "isolated":
            traffic["mode"] = "isolated"
        for key, low, high in (("version", 1, 1), ("clients", 1, replication.MAX_CLIENTS),
                               ("worlds", 1, replication.MAX_CLIENTS + 1), ("latency_frames", 0, replication.MAX_LATENCY)):
            if count(evidence.get(key), low, high):
                traffic[key] = evidence[key]
        for key in ("frames", "delivered", "pending", "dropped", "undelivered",
                    "changes_delivered", "changes_pending", "changes_undelivered"):
            if count(evidence.get(key)):
                traffic[key] = evidence[key]
        if traffic:
            preview["replication"] = traffic

    for key, low in (("failed_step", 1), ("steps_skipped", 0)):
        if count(report.get(key), low, replication.MAX_STEPS):
            preview[key] = report[key]
    if type(report.get("log_incomplete")) is bool:
        preview["log_incomplete"] = report["log_incomplete"]
    stopped = report.get("stopped")
    if (stopped in ("steps done", "steps done (incomplete log)", "lost output or replies", "real-time budget (100 s)")
            or ("failed_step" in preview and stopped == f"step {preview['failed_step']} failed")):
        preview["stopped"] = stopped

    clients = traffic.get("clients", replication.MAX_CLIENTS)
    worlds = ["server"] + [f"client {i}" for i in range(1, clients + 1)]
    open_worlds = report.get("not_stopped")
    if isinstance(open_worlds, list):
        names = list(dict.fromkeys(name for name in open_worlds[:len(worlds)] if name in worlds))
        if names or not open_worlds:
            preview["not_stopped"] = names

    # The global cut counts sampled groups. Per-world omissions count occurrences separately.
    if count(report.get("errors_more")):
        preview["errors_more"] = report["errors_more"]
    for key, limit in (("errors", 12), ("errors_unsampled", len(worlds))):
        rows = report.get(key)
        if not isinstance(rows, list):
            continue
        selected = []
        available = worlds.copy()
        for row in rows[:limit]:
            if not isinstance(row, dict) or row.get("world") not in available or not count(row.get("count"), 1):
                continue
            item = {"world": row["world"], "count": row["count"]}
            if key == "errors_unsampled":
                lower = row.get("groups_is_lower_bound", False)
                if type(lower) is not bool or not count(row.get("groups"), 0 if lower else 1, row["count"]):
                    continue
                item["groups"] = row["groups"]
                if "groups_is_lower_bound" in row:
                    item["groups_is_lower_bound"] = lower
                available.remove(row["world"])
            selected.append(item)
        if selected or not rows:
            preview[key] = selected
    return preview


def play_answer(run_id, job, wait, full, offset=None):
    if not wait_for_play(job, wait):
        if job.cancelled:
            return {"running": True, "cancelling": True, "run_id": run_id,
                    "elapsed_seconds": round(job.elapsed()), "note": "Cancellation pending. Poll this run_id again."}
        return {"running": True, "run_id": run_id, "elapsed_seconds": round(job.elapsed()),
                "note": f'Still playing. Call play_test again with run_id="{run_id}" for the report (it waits again), '
                        "or with cancel=true to stop it."}
    if job.cancelled:
        PLAYS.pop(run_id, None)
        return {"cancelled": True, "run_id": run_id, "elapsed_seconds": round(job.elapsed())}
    if CALLS.gave_up():
        raise ToolError("Poll cancelled. Read this run_id again to retrieve the report.")
    if job.error is not None:
        PLAYS.pop(run_id, None)
        if isinstance(job.error, (ValueError, RuntimeError, subprocess.TimeoutExpired, OSError)):
            raise ToolError(str(job.error)) from job.error
        raise job.error
    if job.report_json is None:
        report = job.result
        if not job.isolated:
            once_per_session(job.root, report, full)
        text = compact_json(report)
        if len(text) <= MAX_OUTPUT:
            PLAYS.pop(run_id, None)
            return report
        # The client gets a cursor before the single-use report can be consumed.
        job.report_json = text
        ok = report.get("ok")
        perf_id = report.get("perf_id")
        job.result = {"truncated": True, "run_id": run_id, "total_chars": len(text), "next_offset": 0,
                      "note": "Call play_test with this run_id and report_offset=0, then each next_offset. "
                              "Join report_json chunks and parse once. The report expires after 30 minutes."}
        if type(ok) is bool:
            job.result["ok"] = ok
        if job.isolated:
            job.result.update(isolated_play_preview(report))
            job.result["note"] += (" Read all pages for messages and details. errors_more counts sampled groups beyond "
                                   "the first 12. In errors_unsampled, count is the exact number of occurrences. "
                                   "groups_is_lower_bound applies only to groups.")
        elif perf_id:
            job.result["perf_id"] = perf_id
    if offset is None:
        return job.result
    text = job.report_json
    if offset >= len(text):
        raise ToolError("report_offset must be less than total_chars")
    end = min(offset + (MAX_OUTPUT - 500) // 2, len(text))  # quotes and backslashes can double
    if end == len(text):
        PLAYS.pop(run_id, None)
    return {"run_id": run_id, "report_offset": offset, "report_json": text[offset:end],
            "next_offset": end if end < len(text) else None, "total_chars": len(text)}


def play_arguments(a):
    from . import playtest
    if any(isinstance(key, str) and key.startswith("replication_v") for key in a):
        raise ToolError("replication_v1 is internal. Use replication with a local file and steps.")
    if "replication" in a:
        try:
            return replication.normalize(a), False
        except ValueError as error:
            raise ToolError(str(error)) from error
    if any(k in a for k in ("binary", "_binary", "executable")):
        raise ToolError("play_test does not accept an executable argument")
    unknown = a.keys() - TOOLS["play_test"][2].keys()
    if unknown:
        raise ToolError(f"Unsupported play_test field: {next(iter(unknown))}")
    try:
        captures = playtest.capture_plan(a)
    except ValueError as error:
        raise ToolError(str(error)) from error
    if "run_id" in a or "report_offset" in a or a.get("cancel") is True:
        if captures:
            raise ToolError("capture steps are only available when starting a new play_test")
        for field in ("perf", "strict_apis"):
            if a.get(field, False) is not False:
                raise ToolError(f"{field} is only available when starting a new play_test")
    return a, bool(captures)


def select_play(target, a):
    selector = a["run_id"]
    if not isinstance(selector, str) or not selector:
        raise ToolError("run_id must be a nonempty string")
    project = None
    if selector == "last":
        if isinstance(target, Catalog):
            project, root = target.last_play_project(a)
        else:
            root = Path(target.root).resolve()
        run_id, job = next(reversed(project_plays(root).items()), (selector, None))
    else:
        run_id, job = selector, pending_plays().get(selector)
    if job is not None and isinstance(target, Catalog):
        if job.isolated:
            target = target.isolated_workspace(a)
        elif project is not None:
            target = target.game(project)
        else:
            target, _ = target.route(a.get("place"))
    if job is None or job.root != Path(target.root).resolve():
        raise ToolError(f"No play test {selector} is running or waiting to be read in this project and session (a report is "
                        "given once, and kept for 30 minutes)")
    return run_id, job


def tool_play_test(game, a):
    a, visual = play_arguments(a)
    wait = play_wait(a)
    cancel = flag(a, "cancel")
    offset = a.get("report_offset")
    if "report_offset" in a and (type(offset) is not int or offset < 0 or not a.get("run_id") or cancel):
        raise ToolError("report_offset needs a run_id and a nonnegative integer, without cancel")
    if "run_id" in a:
        run_id, job = select_play(game, a)
        if cancel:
            if job.done.is_set() and job.result and "perf_id" in job.result:
                PLAYS.pop(run_id, None)
                return {"run_id": run_id, "cancelled": False, "discarded": True, "perf_id": job.result["perf_id"],
                        "note": "Play already finished. The report was discarded. Its performance reference is still saved."}
            job.cancel()
            wait = min(10, wait)
        return play_answer(run_id, job, wait, a.get("report") == "full", offset)
    if cancel:
        raise ToolError("cancel needs run_id")
    root = Path(game.root).resolve()
    jobs = project_plays(root)
    if len(jobs) >= MAX_PROJECT_PLAYS or len(PLAYS) >= MAX_SESSION_PLAYS:
        raise ToolError("Too many pending play tests. Read or cancel an earlier run_id before starting another.")
    if CALLS.gave_up():
        raise ToolError("play_test was cancelled")
    flag(a, "strict_apis")
    job = start_kiu_play(game, a, visual=visual)
    job.root = root
    job.isolated = "replication" in a
    job.report_json = None
    run_id = f"run-{os.urandom(12).hex()}"
    PLAYS[run_id] = job
    return play_answer(run_id, job, wait, a.get("report") == "full")


def use_workspace_binary(root, request):
    from . import playtest
    binary = playtest.workspace_binary(root)
    if binary.is_file() and not os.environ.get("STUDIOWORKFLOW_PLAY_TEST"):
        request["_binary"] = str(binary)


def start_play(request, finish=None, prepare=None, *, captures=None):
    from . import playtest
    # A cancellation during export or seeding must reach the job before its thread starts.
    return playtest.Job(request, finish, prepare, captures=captures, before_start=lambda job: CALLS.on_give_up(job.abandon))


def start_kiu_play(game, a, *, visual=None):
    from . import playtest
    if visual is None:
        a, visual = play_arguments(a)
    captures = None
    if visual:
        if not a.get("file") and a.get("source") != "saved":
            raise ToolError('captures need file or source="saved"')
        if (any(a.get(k) for k in ("allow_http", "seed_from_real", "profile", "reset_profile", "seed"))
                or any(a.get(k) is not None for k in ("user", "players"))):
            raise ToolError("captures require a signed-out player without HTTP, profiles or seeds")
        if game.state != Path(game.root) / ".studio-workflow":
            raise ToolError("Capture state must belong to this workspace")
        captures = playtest.CaptureArea(game.state / "captures")
        try:
            captures.inspect(saved=a.get("source") == "saved")
        except (ValueError, OSError) as error:
            raise ToolError(f"Cannot use capture directories: {error}") from error
    plan = None
    if a.get("perf", False) is not False:
        from . import performance
        try:
            plan = performance.prepare(game, a)
        except ValueError as error:
            raise ToolError(str(error)) from error
        except OSError:
            raise ToolError("Could not read the performance reference in this workspace") from None
        if CALLS.gave_up():
            raise ToolError("play_test was cancelled")
    job = exported = None
    try:
        if "replication" in a:
            # The host checks the path without following links and owns the wire envelope.
            path = Path(game.root) / Path(a["file"]).expanduser()
            request = {**a, "file": str(path)}
            use_workspace_binary(game.root, request)
            if CALLS.gave_up():
                raise ToolError("play_test was cancelled")
            return start_play(request)
        path, key, origin, exported, prepare = play_place(game, a, captures=captures)
        if CALLS.gave_up():
            raise ToolError("play_test was cancelled")
        request = play_request(a, path)
        if plan is not None:
            request.update(mode="play", perf=plan.options)
        playtest.time_limit({name: value for name, value in request.items() if value is not None})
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
            if CALLS.gave_up():
                raise ToolError("play_test was cancelled")
            user_id = playtest.resolve_user_id(a["user"])
            request["user"] = user_id

            def read_entry(store, entry_key, scope):
                if CALLS.gave_up():
                    raise playtest.Cancelled("play_test was cancelled")
                return cloud.datastore(universe, "get", store, entry_key, scope)

            request["seed"], seed_report = playtest.read_real_seed(read_entry, entries, user_id)
            if not request["seed"]:
                raise ToolError(f"Nothing copied from the real data stores: {seed_report}")

        def finish(job):
            try:
                if plan is not None:
                    performance.finish(plan, job)
            except (ValueError, OSError):
                if job.result is None:
                    raise
                job.result["perf_comparison"] = {"status": "inconclusive",
                                                 "reason": "Could not save a performance reference in this workspace."}
            finally:
                if exported is not None:
                    if job.cancelled:
                        exported.unlink(missing_ok=True)
                    else:
                        keep_export(exported, key)
            if job.result is not None:
                if seed_report is not None:
                    job.result["seeded_from_real"] = seed_report
                if origin is not None:
                    job.result["place_source"] = origin

        use_workspace_binary(game.root, request)
        if captures:
            request["capture_dir"] = str(captures.new_run())
        job = start_play(request, finish, prepare, captures=captures)
        return job
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        raise ToolError(str(error)) from error
    finally:
        if job is None and exported is not None:
            exported.unlink(missing_ok=True)


# --- Studio MCP proxy ---

def studio_healthy(proxy):
    process = getattr(proxy, "process", None)
    return (not getattr(proxy, "closed", False) and not getattr(proxy, "failure", None)
            and (process is None or process.poll() is None))


def require_studio(proxy, game):
    if CALLS.gave_up():
        raise ToolError("StudioMCP request cancelled")
    if isinstance(game, Game) and game._studio is not proxy:
        raise ToolError("StudioMCP session changed. Refresh studio_tools before trying again.")
    if not studio_healthy(proxy):
        if isinstance(game, Game):
            game.close()
        raise ToolError("StudioMCP disconnected. Check Studio and refresh studio_tools before trying again.")


def tool_studio_tools(game, a):
    tools = game.studio_tools(refresh=True)
    if "tool" in a:
        if a.get("names_only"):
            raise ToolError("Choose tool for details or names_only for discovery.")
        for tool in tools:
            if tool["name"] == a["tool"]:
                return {"tools": [tool]}
        raise ToolError("Studio does not advertise this tool. Refresh studio_tools with names_only.")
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


def studio_place_id(value):
    if type(value) in (str, int) and re.fullmatch("[0-9]+", str(value)):
        digits = str(value).lstrip("0")
        if digits:
            return digits
    raise ToolError("Invalid placeId. Expected a positive decimal place ID.")


def studio_session_id(value):
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        raise ToolError("Missing or invalid studio_id. Check list_roblox_studios.")
    return value


def studio_place_scope(game, a, selected):
    place = a.get("place")
    if "place" in a and (not isinstance(place, str) or not place.strip()):
        raise ToolError("Choose a valid place alias for studio_call.")
    if selected is None:
        try:
            return {studio_place_id(game.place_id(game.place(place)))}
        except (KeyError, TypeError) as error:
            raise ToolError("Cannot verify the configured place. Check its alias and place ID.") from error

    config = getattr(game, "config", None)
    places = config.get("places") if isinstance(config, dict) else None
    if not isinstance(places, dict) or not places:
        raise ToolError("Cannot verify studio_id without the project's configured places.")
    ids = {}
    for alias, definition in places.items():
        if not isinstance(alias, str) or not alias.strip() or not isinstance(definition, dict):
            raise ToolError("Invalid project place configuration. Check the aliases and place IDs.")
        ids[alias] = studio_place_id(definition.get("place_id"))
    allowed = set(ids.values())
    if len(ids) != len(allowed):
        raise ToolError("Ambiguous project configuration. Multiple aliases have the same place ID.")
    return {ids[game.place(place)]} if place is not None else allowed


def studio_sessions(game, proxy):
    require_studio(proxy, game)
    listing = proxy.call_tool("list_roblox_studios", {})
    require_studio(proxy, game)
    studios = listing.get("studios") if isinstance(listing, dict) else None
    if (not isinstance(studios, list) or not all(isinstance(row, dict) for row in studios)
            or listing.get("error") or listing.get("success", True) is not True
            or listing.get("ok", True) is not True or listing.get("isError", False) is not False):
        raise ToolError("Invalid StudioMCP session list. Check list_roblox_studios.")
    sessions = {}
    for row in studios:
        key = studio_session_id(row.get("id"))
        if key in sessions:
            raise ToolError("Duplicate studio_id in StudioMCP session list. Check Studio before retrying.")
        studio_session.check_identity(row, row, studio_place_id)
        if "placeId" in row:
            studio_place_id(row["placeId"])
            if (row.get("state") == "Place is not open"
                    or "name" in row and (not isinstance(row["name"], str) or not row["name"].strip())):
                raise ToolError("Contradictory Studio place identity.")
        elif not studio_session.start_page(row) and not (isinstance(row.get("name"), str) and row["name"].strip()):
            raise ToolError("Cannot identify a Studio session without a placeId.")
        sessions[key] = row
    page = getattr(game, "_studio_listing", None)
    if isinstance(game, Game) and page and not studio_session.start_page(sessions.get(page[0], {})):
        game._studio_listing = None
    return sessions


def select_studio(game, proxy, place_ids, selected, name, local):
    deadline = None
    delays = backoff(0.5, first=0.25)
    while True:
        sessions = studio_sessions(game, proxy)
        if selected is not None:
            if selected not in sessions:
                raise ToolError("The selected studio_id is no longer open. Check list_roblox_studios.")
            row = sessions[selected]
            if studio_session.start_page(row):
                if local or name not in studio_session.START | {"get_studio_state"}:
                    raise ToolError("This Studio is on the start page. Open a place first.")
            elif name in studio_session.START:
                raise ToolError("Select the Studio start page. No place was closed.")
            elif local:
                if "placeId" in row or row.get("state") == "Place is not open":
                    raise ToolError("This Studio is not the requested local file.")
            elif "placeId" not in row or studio_place_id(row["placeId"]) not in place_ids:
                raise ToolError("The selected studio_id belongs to another place or project.")
            return row, sessions
        matches = [row for row in sessions.values() if "placeId" in row and studio_place_id(row["placeId"]) in place_ids]
        if len(matches) > 1:
            raise ToolError("Several Studio sessions have this place. Check list_roblox_studios and pass arguments.studio_id.")
        if matches:
            return matches[0], sessions
        if deadline is None:  # Studio may list the place late. Count from the first response.
            deadline = time.monotonic() + 1.5
        if time.monotonic() >= deadline:
            raise ToolError("No open Studio has this place; use studio(action=open)")
        pause(delays, deadline)


def require_no_observer(game, place_id):
    aliases = [alias for alias in game.config["places"] if studio_place_id(game.place_id(alias)) == place_id]
    if len(aliases) != 1:
        raise ToolError("Cannot identify the project's observer for this place.")
    place = aliases[0]
    status = game.observer_status(place)
    if status.get("state") not in STOPPED_STATES + ("not-started",) or (
            status.get("state") == "not-started" and lease_files(game, place)):
        raise ToolError("Check the Team Create observer and its users. Disconnect it explicitly before continuing.")


def remember_studio_places(game, a, args, result):
    # Keep only the IDs from the last explicit page on this connection.
    templates = str(args.get("source", "")).lower() in ("template", "templates")
    entries = result
    if isinstance(result, dict):
        if (result.get("error") or result.get("success", True) is not True or result.get("ok", True) is not True
                or result.get("isError", False) is not False
                or any(result.get(key, args["studio_id"]) != args["studio_id"] for key in ("studio_id", "studioId"))
                or templates and str(result.get("source", args["source"])).lower() not in ("template", "templates")):
            return
        entries = result.get("places", result.get("items"))
        if templates:
            entries = result.get("templates", entries)
    if not isinstance(entries, list):
        return
    choices = set()
    for item in entries[:200]:
        if not isinstance(item, dict):
            continue
        try:
            fields = ("placeId", "place_id", "templateId", "template_id") if templates else ("placeId", "place_id")
            ids = {studio_place_id(item[field]) for field in fields if field in item}
            if not ids and templates and "id" in item:
                ids.add(studio_place_id(item["id"]))
            if len(ids) != 1:
                continue
            universe = item.get("universeId", item.get("universe_id"))
            choices.add((ids.pop(), studio_place_id(universe) if universe is not None else None))
        except ToolError:
            continue
    game._studio_listing = (args["studio_id"], a.get("place"), templates, time.monotonic(), choices)


def studio_destination(game, a, args, place_ids, sessions):
    if ("place_id" in args) == ("file_path" in args):
        raise ToolError("Choose exactly one place_id or absolute workspace file_path.")
    template = flag(a, "template")
    if "file_path" in args:
        if template or "universe_id" in args:
            raise ToolError("A local file cannot select a template or universe.")
        studio_session.local_path(game.root, args["file_path"])
        return
    place = studio_place_id(args["place_id"])
    if template and any(studio_place_id(game.place_id(alias)) == place for alias in game.config["places"]):
        raise ToolError("A configured project place cannot be opened as a template.")
    if not template and place not in place_ids:
        raise ToolError("open_place requires the configured place ID for this project.")
    if template or "universe_id" in args:
        listing = game._studio_listing
        universe = studio_place_id(args["universe_id"]) if "universe_id" in args else None
        if (not listing or listing[:3] != (args["studio_id"], a.get("place"), template)
                or time.monotonic() - listing[3] > 120
                or not any(p == place and (universe is None or universe == u) for p, u in listing[4])):
            raise ToolError("Verify the exact destination with list_place on this start page first.")
    if any("placeId" in row and studio_place_id(row["placeId"]) == place for row in sessions.values()):
        raise ToolError("This place is already open. Inspect list_roblox_studios.")
    if place in place_ids:
        require_no_observer(game, place)


def studio_preflight(game, proxy, tools, name, args, row, local, selected, plugin_action):
    if "get_studio_state" not in tools:
        raise ToolError("Studio must advertise get_studio_state to verify this action.")
    probe = {"studio_id": row["id"]}
    studio_session.validate(tools["get_studio_state"], probe)
    require_studio(proxy, game)
    state = proxy.call_tool("get_studio_state", probe)
    require_studio(proxy, game)
    studio_session.check_identity(state, row, studio_place_id)
    props, _ = studio_session.schema(tools[name])
    requested = None
    if studio_session.MODEL_FIELDS & props.keys():
        requested = args.get("datamodel_type", args.get("data_model", "Edit"))
    playing, models = studio_session.play_state(row, state, requested=requested)
    studio_session.target(name, args, props, playing, models)
    if local:
        studio_session.check_local(game.root, row, state, local)
        if name in studio_session.PERMISSIONS or plugin_action:
            raise ToolError("Use a configured Roblox place for this action.")
    if name in studio_session.PERMISSIONS:
        ids = {studio_place_id(v) for source in (row, state) for k, v in source.items()
               if studio_session.normalized(k) in ("experienceid", "universeid")}
        if len(ids) > 1 or any(ids != {studio_place_id(v)} for v in studio_session.permission_ids(args)):
            raise ToolError("Studio did not verify this experience_id for the selected place.")
    current = studio_sessions(game, proxy)
    if current.get(row["id"]) != row or (selected is None and sum(
            "placeId" in entry and studio_place_id(entry["placeId"]) == studio_place_id(row["placeId"])
            for entry in current.values()) != 1):
        raise ToolError("Studio session changed during the request. Inspect list_roblox_studios.")
    if not local and (plugin_action or name in studio_session.GUARDED - studio_session.PERMISSIONS):
        require_no_observer(game, studio_place_id(row["placeId"]))


def tool_studio_call(game, a):
    try:
        return dispatch_studio(game, a)
    except ValueError as error:
        raise ToolError(str(error)) from error


def dispatch_studio(game, a):
    if a.keys() - {"tool", "place", "arguments", "local_file", "template", "confirm"}:
        raise ToolError("Send Studio tool arguments inside arguments, including studio_id and datamodel_type.")
    name = a.get("tool")
    if not isinstance(name, str) or not name.strip():
        raise ToolError("tool must be a nonempty Studio tool name")
    if not isinstance(a.get("arguments", {}), dict):
        raise ToolError("Studio tool arguments must be an object")
    arguments = dict(a.get("arguments", {}))
    selected = studio_session_id(arguments["studio_id"]) if "studio_id" in arguments else None
    if name in studio_session.START and not selected:
        raise ToolError("Select a start page explicitly with arguments.studio_id from list_roblox_studios.")
    if "template" in a and name != "open_place":
        raise ToolError("template is only for open_place.")
    local = None
    if "local_file" in a:
        if not selected or name in studio_session.START or name == "list_roblox_studios":
            raise ToolError("local_file requires a specific open Studio session.")
        local = studio_session.local_path(game.root, a["local_file"])
    proxy = game.studio()
    catalog = game.studio_tools
    if isinstance(game, Game):
        catalog = functools.partial(catalog, proxy=proxy)
    live = (name in studio_session.SCOPED or name == "list_roblox_studios" or "plugin" in name or local
            or isinstance(game, Game) and any(t["name"] == "list_roblox_studios" for t in game._studio_tools or []))
    for refresh in (True,) if live else (False, True):
        tools = {t["name"]: t for t in catalog(refresh=refresh)}
        require_studio(proxy, game)
        if name in tools:
            break
    else:
        raise ToolError(f"Studio has no tool {name!r}. Available: {', '.join(tools) or 'none (open Studio first)'}")
    properties, required = studio_session.schema(tools[name])
    plugin_action = studio_session.policy(tools[name])
    selectors = studio_session.MODEL_FIELDS & arguments.keys()
    if len(selectors) > 1:
        raise ToolError("Choose only one data model field. No action was sent.")
    if selectors - properties.keys():
        raise ToolError(f"Unsupported data model selector. Check studio_tools(tool={name!r}). No action was sent.")
    if "list_roblox_studios" in tools:
        studio_session.validate(tools["list_roblox_studios"], {})
    transition = name in studio_session.TRANSITIONS | {"save_place", "request_permission_change", "open_plugin"}
    if transition or plugin_action:
        require_confirm(a, f"Studio {name} requires explicit authorization.")
    if name == "list_roblox_studios":
        if arguments:
            raise ToolError("list_roblox_studios takes no arguments.")
        return {"studios": list(studio_sessions(game, proxy).values())}
    scoped = name in studio_session.SCOPED or plugin_action or local is not None or "list_roblox_studios" in tools
    if (scoped or selected) and "studio_id" not in properties:
        raise ToolError("Studio does not advertise studio_id for this tool. No action was sent.")
    if scoped and "list_roblox_studios" not in tools:
        raise ToolError("Studio does not advertise list_roblox_studios. Cannot verify this session.")
    if "studio_id" in properties or "studio_id" in required:
        place_ids = studio_place_scope(game, a, selected)
        row, sessions = select_studio(game, proxy, place_ids, selected, name, local)
        arguments["studio_id"] = row["id"]
        if name == "open_place":
            if studio_sessions(game, proxy) != sessions:
                raise ToolError("Studio sessions changed before opening. Check list_roblox_studios.")
            studio_destination(game, a, arguments, place_ids, sessions)
        elif name == "list_place":
            game._studio_listing = None
        elif name != "get_studio_state" and (local or name in studio_session.GUARDED or plugin_action
                                             or scoped and studio_session.MODEL_FIELDS & properties.keys()):
            studio_preflight(game, proxy, tools, name, arguments, row, local, selected, plugin_action)
    if not scoped and "datamodel_type" in properties:
        arguments.setdefault("datamodel_type", "Edit")
    if scoped:
        studio_session.validate(tools[name], arguments)
    if name == "execute_luau" and isinstance(arguments.get("code"), str) and "freshRequire" in arguments["code"]:
        # FRESH_REQUIRE has no newline, so error line numbers stay right.
        arguments["code"] = FRESH_REQUIRE + arguments["code"]
    require_studio(proxy, game)
    try:
        result = send_studio(game, proxy, name, arguments)
    finally:
        if transition or plugin_action:
            game._studio_listing = game._studio_tools = None
    if name == "list_place":
        remember_studio_places(game, a, arguments, result)
    if name == "get_studio_state":
        if isinstance(result, dict):
            studio_session.check_identity(result, row, studio_place_id)
        if local:
            studio_session.check_local(game.root, row, result, local)
    if name == "save_place" and result["status"] in ("Saved", "NotNeeded"):
        try:
            studio_session.check_identity(result, row, studio_place_id)
            if local and {"filePath", "file_path", "file"} & result.keys():
                studio_session.check_local(game.root, row, result, local)
        except (ValueError, ToolError) as error:
            raise ToolError("Studio save unconfirmed. Verify the receipt and session before retrying.") from error
    return result


def send_studio(game, proxy, name, arguments):
    from .studio import MCP_STATES, StudioMCPError
    try:
        result = proxy.request("tools/call", {"name": name, "arguments": arguments})
    except StudioMCPError:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        if isinstance(game, Game) and game._studio is proxy:
            game.close()
        else:
            with contextlib.suppress(Exception):
                proxy.close()
        raise ToolError("StudioMCP response unconfirmed. Check Studio before retrying the action.") from error
    content = result.get("content") or []
    text = "".join(part.get("text", "") for part in content if part.get("type") == "text")
    if result.get("isError"):
        raise ToolError(collapse_repeats(text)[:2000] or f"Studio tool {name} failed")
    value = result.get("structuredContent")
    if not isinstance(value, dict):
        try:
            value = json.loads(text)
        except ValueError:
            value = {"text": collapse_repeats(text)}
    if name in studio_session.CAPTURES and any(part.get("type") == "image" for part in content):
        return studio_session.Capture(value, studio_session.capture_image(content))
    if name == "save_place" and (not isinstance(value, dict) or not isinstance(value.get("status"), str)
                                 or value["status"] not in MCP_STATES):
        raise ToolError("Studio save unconfirmed. Inspect the saved version before considering a retry.")
    return value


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
        if flag(a, "confirm"):
            arguments.append("--confirm")
        return game.cli(*arguments)
    if action == "publish":
        source = a.get("from")
        arguments = ["studio-publish", "--place", place] + ([f"--from={source}"] if source else [])
        if "only" in a:
            paths = a["only"]
            # argparse accepts flags (including abbreviations) among the values of --only.
            if not isinstance(paths, list) or any(not isinstance(p, str) or p.startswith("-") for p in paths):
                raise ToolError("only must be a list of paths that do not start with '-'")
            arguments += ["--only", *paths]
        if flag(a, "confirm"):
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
        arguments = ["package-publish", "--place", place, f"--package={a.get('package')}"]
        if a.get("offline"):
            arguments.append("--offline")
        if flag(a, "confirm"):
            arguments.append("--confirm")
        return game.cli(*arguments)
    raise ToolError("action must be list or publish")


# --- tool catalog ---

S, N, B, O, A = ({"type": "string"}, {"type": "number"}, {"type": "boolean"}, {"type": "object"}, {"type": "array"})
PLACE = {"place": {**S, "description": "place alias (optional with one place); with a projects catalog: project/alias"}}
CONFIRM = {"confirm": {**B, "description": "true only when the user explicitly asked for this action"}}
PATH = {"path": {**S, "description": "dotted instance path, e.g. Workspace.Map.Door (~2 picks a duplicate name)"}}
FILE = {"path": {**S, "description": "script file path relative to studio/<place>/Files"}}
REPLICATION = {
    **O, "required": ["mode", "clients"], "additionalProperties": False,
    "description": "Start with file, replication and steps. Only a catalog accepts place for workspace routing. "
                   "Use a trusted disposable local .rbxl or .rbxlx without links or .. components. No source, profile, perf, players, "
                   "HTTP or top-level wait. latency_frames applies each way at 60 Hz. "
                   f"Use 1 to {replication.MAX_STEPS} steps. Each takes either wait (0 to {replication.MAX_SECONDS} seconds) "
                   "or run (Luau text) with optional on (server by default or client), as (client only, 1 through "
                   f"clients, default 1) and timeout (0.1 to {replication.MAX_SECONDS} simulated seconds). "
                   "Poll with run_id in the same workspace, repeating the catalog route. Check delivered and pending separately.",
    "properties": {
        "mode": {**S, "enum": ["isolated"]},
        "clients": {"type": "integer", "minimum": 1, "maximum": replication.MAX_CLIENTS},
        "latency_frames": {"type": "integer", "minimum": 0, "maximum": replication.MAX_LATENCY, "default": 0},
    },
}
ISOLATED_STEPS = {
    **A, "minItems": 1, "maxItems": replication.MAX_STEPS,
    "items": {"oneOf": [
        {**O, "required": ["wait"], "additionalProperties": False,
         "properties": {"wait": {**N, "minimum": 0, "maximum": replication.MAX_SECONDS}}},
        {**O, "required": ["run"], "additionalProperties": False,
         "properties": {
             "run": {**S, "minLength": 1},
             "on": {**S, "enum": ["server", "client"], "default": "server"},
             "as": {"type": "integer", "minimum": 1, "maximum": replication.MAX_CLIENTS},
             "timeout": {**N, "minimum": 0.1, "maximum": replication.MAX_SECONDS, "default": 5},
         },
         "if": {"required": ["as"]},
         "then": {"required": ["on"], "properties": {"on": {"enum": ["client"]}}}},
    ]},
}
ISOLATED_ROUTE = {
    **S, "pattern": "^[a-z][a-z0-9_-]{0,63}/[a-z][a-z0-9_-]{0,31}$",
    "description": "Use project/alias to select the workspace in a catalog. Required with multiple projects. "
                   "Relative files use that project's root. Only the local file supplies the world.",
}
PERF = {
    "default": False,
    "description": "Set true or {} on a new run to measure scripted Play with the probe at the end. "
                   "Independent of save profiles. Set baseline to an earlier perf_id from the same scenario to get perf_comparison.",
    "oneOf": [B, {**O, "additionalProperties": False, "properties": {
        "top": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
        "samples": {"type": "integer", "minimum": 4, "maximum": 32, "default": 8},
        "scripts": {**B, "default": True},
        "memory": {**B, "default": True},
        "physics": {**B, "default": True},
        "baseline": {**S, "description": "Opaque perf_id from this workspace"},
    }}],
}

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
    "update": (tool_update, "After a version warning, an authorized update reinstalls this game's Studio plugin and "
               "skill copy and restarts the sync bridge. A changed plugin loads on the next place open. "
               "Leave active Play running.", {**PLACE, "restart": B}),
    "status": (tool_status, "Start here. Per place: connection (Team Create observer / Studio plugin / none), sync state, "
               "collaborators with the script and line each is editing, last write, sync issues.", {**PLACE}),
    "connect": (tool_connect, "Join the place's Team Create session WITHOUT Roblox Studio (light observer): scripts sync to "
                "local files and the live DataModel tools work. Uses the account signed in to Studio. Refuses while Roblox "
                "Studio has the place open: take_over=true DISCONNECTS that Studio (the user loses their session there), so "
                "pass it only when explicitly requested. Leave active Play running. For separate work without connect use "
                'play_test source="saved" or rbxl_query on a file. Waits up to timeout s for the join, which goes on by '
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
    "studio": (tool_studio, "Keep Play running during edits and checks. Use studio_call with an explicit target. "
               "Get separate user approval for each action. Opening Studio stops the shared observer for everyone. "
               "The save action never publishes. Use saved to check the latest saved version. The close action can save "
               "before quitting, so get approval for both save and close. Never force a quit. Never save or close during Play. "
               "Set reconnect=true only if the user also asked to reconnect the Team Create observer.",
               {**PLACE, "action": {**S, "enum": ["open", "save", "saved", "close"]}, "notes": S,
                "reconnect": {**B, "description": "Only when separately requested with action=close. Rejoin Team Create "
                              "after closed or verified not_open. Check the close result and reconnected separately."}}),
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
    "play_test": (tool_play_test, "Headless Play without Studio. Players share one DataModel by default. "
                  'For separate server and client worlds use file (a disposable local fixture), replication '
                  '({"mode":"isolated","clients":2}) and steps (run or numeric wait only). Only in a projects catalog, '
                  'add place="project/alias" to route the launch and polls to the same workspace. Requires a compatible '
                  "binary. No fallback to shared Play. Check replication counters, steps, errors and not_covered. "
                  "Shared Play uses the live place (needs connect), or "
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
                  '{"capture":{"focus":"Workspace.Map.Sign"}} alone skips Play unless perf is enabled. Set mode="play" for runtime targets. '
                  'Use click_3d with the player camera and expect before the next capture. No window. Without captures the GPU stays off. '
                  "SCRIPTED RUN (also used with perf enabled): acts as the player, stepped at 60 Hz faster than real time "
                  "(the game's clocks follow). steps = actions in order, one per object, stopping at the first that "
                  'fails: {"click": button text/name/path} {"prompt": ActionText/name} {"fire": remote, "args": [..]} '
                  '{"key": "E", "hold": s} {"action": bound action} {"text": "..", "into": TextBox} '
                  '{"wait": s | Luau condition} {"run": Luau}; options: times, every (s), expect (Luau condition), '
                  "timeout (s), on, optional. A step waits for its target or condition up to timeout (default 5 s of "
                  "game time) before it fails, optional or not: give a short timeout to a target that may not exist. "
                  "seconds = game-time cap (default 300 with steps or until, otherwise 10, max 3600). "
                  "real_seconds = real-time cap. watch = {name: Luau} "
                  "says what changed. Luau sees player, gui, character; here probe runs after the steps. "
                  'until = Luau stop condition; speed = "max" or game seconds per real second (time.speed_achieved '
                  "says what a heavy place really reached). "
                  "device = phone|tablet|pc|laptop|console|WxH [portrait] or a list (one run each), with a GUI audit outside visual runs: "
                  'cut off screen, text that does not fit, overlaps ({"layout": true} audits at a step). '
                  'players = how many or which users; "as": 2 in a step acts as the second, Luau sees p1..pN. '
                  "LONG RUNS: the call waits up to wait s and then answers running + run_id while the run goes on; call "
                  'again with the exact run_id and the same catalog route if any. Add cancel=true to stop it. '
                  "Short reply: ok (false when a step failed or the game kicked a player: kicked), summary, each step "
                  "(why and similar names when it failed), watch from/to, errors (the game's own; assets_failed and "
                  "http_off count assets that did not load and web calls refused), not_covered (what still needs "
                  'Studio; each topic once per session); report="full" adds output and details.',
                  {**PLACE, "file": S, "replication": REPLICATION, "perf": PERF,
                   "strict_apis": {**B, "default": False,
                                   "description": "Require api_diagnostics in plain or scripted runs."},
                   "source": {**S, "enum": ["live", "saved", "last"],
                              "description": "live (default, needs connect), saved (downloads the version last saved to "
                                             "Roblox; needs the Open Cloud key), last (the last live export kept)"},
                   "local_scripts": {**B, "description": "play the local script files over the place's own scripts "
                                                         "(file = needs place too)"},
                   "seconds": {**N, "description": "Game seconds. Defaults to 10, or 300 with steps or until. "
                                                   "Maximum 300 for plain runs and 3600 for scripted runs."},
                   "probe": S, "probe_target": {**S, "enum": ["server", "client"]},
                   "allow_http": B, "profile": S, "reset_profile": B, "user": S, "limit": N, "seed_from_real": B,
                   "seed": {"type": "array", "items": O,
                            "description": 'entries to copy, e.g. [{"store": "PlayerData", "key": "Player_{user_id}"}]'},
                   "mode": {**S, "enum": ["edit", "play"], "description": "Focus-only captures default to Edit. Enabling perf requires Play."},
                   "steps": {"type": "array", "items": O, "description": 'With replication, use only run or numeric wait as described there. '
                             'Shared Play actions include click (text, path or [x,y]), click_3d (Workspace path), '
                             'capture: true or {focus, yaw, pitch, padding, from, at, hud, region:[x,y,w,h], element, scale, compare}. '
                             'Use file or source=saved, up to 100 frames. capture.compare requires run (visual.captures[].run '
                             'matching run-[a-z0-9_]{8} in this workspace, distinct from polling run_id) and integer frame 1–100. Optional tolerance '
                             '(integer 0–255) and max_changed_ratio (0–1) default to zero. Positive integer times advances '
                             'the reference frame each time. No optional steps for comparisons. Match frame and time in Play. '
                             'Assert outcomes with expect before capture.'},
                   "watch": {"description": 'values to follow: {"trait": "player:GetAttribute(\'Trait\')"}'},
                   "until": {**S, "description": "Luau condition that ends the run, e.g. workspace:GetAttribute('Wave') >= 5"},
                   "speed": {"description": '"max" (default) or game seconds per real second (1 = real time)'},
                   "real_seconds": {**N, "description": "scripted run: the most real time each run takes (default 45, max 600); "
                                                        "the report then comes by run_id when it outlasts wait"},
                   "wait": {**N, "minimum": 0, "maximum": MAX_PLAY_WAIT_SECONDS, "default": PLAY_WAIT_SECONDS,
                            "description": "seconds this call waits for the report before answering run_id (default 45; "
                                                "MCP clients drop a call after about 60)"},
                   "run_id": {**S, "description": 'Use the exact ID to read or cancel a specific run. "last" selects the newest '
                                                  'pending or unread run in this workspace and session, shared or isolated. '
                                                  'Isolated runs require project/alias in a multi-project catalog either way.'},
                   "report_offset": {"type": "integer", "minimum": 0,
                                     "description": "with run_id, fetch a large report from next_offset in characters"},
                   "cancel": {**B, "description": "with run_id: stop that run"},
                   "device": {"description": '"phone", "tablet", "pc", "laptop", "console", "800x600", "phone portrait", or a list'},
                   "players": {"description": "how many players (2) or their usernames/UserIds, the first included"},
                   "report": {**S, "enum": ["short", "full"]},
                   "on": {**S, "enum": ["server", "client"], "description": "where Luau conditions run (default server)"}}),
    "undo": (tool_undo, "Undo or redo this session's set_properties/create_instance/delete_instance/live_luau calls (one step per call; "
             "skips what a collaborator changed since); history shows the next labels.",
             {**PLACE, "action": {**S, "enum": ["undo", "redo", "history"]}}),
    "studio_tools": (tool_studio_tools, "List live Studio MCP tools. Use names_only=true or tool for its full schema.",
                     {**PLACE, "names_only": B, "tool": S}),
    "studio_call": (tool_studio_call, "Call one advertised Studio tool. Check list_roblox_studios and get_studio_state. "
                    "Pin arguments.studio_id during Play, for ambiguous sessions, local files and the start page (list_place/open_place). "
                    "Keep Play running while editing or verifying. Explicitly choose "
                    "arguments.datamodel_type on tools that support it. multi_edit uses Edit and survives Stop without "
                    "guaranteed hot reload. execute_luau accepts available Edit (default outside Play), Server or Client "
                    "(temporary). Verify effects with a separate read on the same studio_id and target. Use search_game_tree "
                    "with that target only when advertised. freshRequire(moduleScript) bypasses that module's cache. Never save or close during Play. "
                    "Opening, closing, saving, starting/stopping Play, plugin actions and permission changes each need "
                    "separate user approval and confirm=true. "
                    "Re-list sessions after transitions. Never replay an unconfirmed action.",
                    {**PLACE, "tool": S, "arguments": O, **CONFIRM,
                     "template": {**B, "description": "open_place with a template ID from the last list_place template page"},
                     "local_file": {**S, "description": "absolute workspace file path for an already open local Studio"}}),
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

def describe(*, catalog=False):
    fields = {"file": {**S, "minLength": 1}, "replication": O, "steps": ISOLATED_STEPS}
    if catalog:
        fields["place"] = ISOLATED_ROUTE
    isolated = {"if": {"required": ["replication"]},
                "then": {"required": ["file", "replication", "steps"], "additionalProperties": False,
                         "properties": fields}}
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": properties,
                             **(isolated if name == "play_test" else {})}}
            for name, (_, description, properties) in TOOLS.items()]


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str, allow_nan=False)


def render(value):
    text = compact_json(value)
    if len(text) > MAX_OUTPUT:
        return compact_json({"truncated": True, "total_chars": len(text), "preview": text[:(MAX_OUTPUT - 500) // 2],
                             "note": "Narrow the read with filters or a lower limit. Check state before retrying a write."})
    return text


INSTRUCTIONS = ("In a Roblox game workspace, call status first. Outside one, call setup with the place_id first. "
                "For edits or checks in a running Studio playtest, keep Play running and leave Files/ untouched. "
                "Check studio_tools. Use studio_call with list_roblox_studios and get_studio_state. Pin arguments.studio_id "
                "and explicitly choose arguments.datamodel_type where supported. Read back in the same window and target. "
                "Do not stop Play, save, close or reconnect as part of an edit or check. Get separate user approval for each action and target. "
                "For file sync outside Play, read and edit local .luau files under studio/<place>/Files with "
                "normal file tools, then call wait_synced once with every saved path (paths). studio/<place>/Source is a read-only "
                "mirror of the place: never edit it and leave it out of searches. If status warns about versions, use update "
                "when authorized outside Play. connect joins Team Create without Studio, "
                "which also enables explorer/get_instance/set_properties/create_instance/live_luau. play_test runs a headless Play without "
                "Studio (source=\"saved\" when Studio has the place open: never take_over a Studio the user works in). "
                "Open Studio only when authorized for work that requires it. verify_sync checks that files and place match. "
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
        return {"tools": describe(catalog=isinstance(game, Catalog))}
    if method == "tools/call":
        params = message.get("params", {})
        name = params.get("name")
        if name not in TOOLS:
            raise LookupError(f"Unknown tool {name}")
        try:
            value = call_tool(game, name, params.get("arguments", {}))
            if isinstance(value, studio_session.Capture):
                if value.image:
                    return {"content": [{"type": "text", "text": render(value.details)}, value.image]}
                value = {"note": "Image omitted. Expected one PNG or JPEG up to 512 KiB.", "details": value.details}
            return {"content": [{"type": "text", "text": render(value)}]}
        except Exception as error:
            # Refusals read the same whichever layer raised them. Any other type is named, since it is a bug.
            refusal = isinstance(error, ToolError) or type(error) in (ValueError, RuntimeError)
            kind = "ToolError" if refusal else type(error).__name__
            text = f"{kind}: {error}"
            return {"content": [{"type": "text", "text": render({"error": text}) if len(text) > MAX_OUTPUT else text}],
                    "isError": True}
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
