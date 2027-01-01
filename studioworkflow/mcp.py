"""StudioWorkflow MCP server over stdio: script sync, the live Team Create DataModel, Studio and Open Cloud.

Run: python -m studioworkflow.mcp --root GAME_FOLDER (a projects catalog folder serves every registered game).
"""

from __future__ import annotations

import sys

if __name__ == "__main__":
    if "--worker" not in sys.argv:
        # The client starts this process, which only relays to a worker: it needs none of what is below.
        from . import mcp_transport
        mcp_transport.main()
        sys.exit()
    import threading
    from . import prebuilt, turns
    turns.ask_for_turns()
    threading.Thread(target=prebuilt.probe_installed, name="installed tools", daemon=True).start()

import atexit
import collections
import contextlib
import copy
import functools
import http.client
import importlib
import json
import math
import os
import queue
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import binaries, detached, edit_owner, observer_save, play_assets, play_options, replication, studio_session
from .observer_save import observer_port
from . import change, mcp_bridge, mcp_brief, mcp_health, mcp_jobs, mcp_lanes, mcp_reads, mcp_route, mcp_tools, mcp_transport
from . import instance_paths, studio_lifecycle, studio_reply
from .config import EXPECT_PLACE, read_config, require_expected_place
from .workspace_memory import remember_workspace, remembered_workspace, workspace_memory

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
LOCAL_POLL_SECONDS = 0.1  # a look at a local lock, process or state file, which costs 1 to 4 ms
# Guards short swaps of state that calls share: a Game's Studio fields, the catalog's games and the console cursors.
# Never held during a request, a subprocess or a wait.
STATE_LOCK = threading.RLock()
BRIDGE_STARTS = {}  # workspace root -> lock, so that two calls never start two bridges


class ToolError(Exception):
    pass


class StudioRefusal(ToolError):
    """Studio received the request and explicitly declined it."""


class NotLive(ToolError):
    def __init__(self, detail):
        self.detail = detail
        super().__init__(f"The Team Create observer is not live for this place ({detail}). Use connect when authorized "
                         "and the place is closed. While Studio has it open, leave that session alone "
                         "(take_over would disconnect the user's Studio). For separate work without connect use rbxl_query file=, "
                         'play_test file= or source="saved".')


# --- workspace access ---

def no_bridge(status):
    reason = str(status["bridge_error"] or "unavailable").splitlines()[0][:160]
    if reason == "script_path_collision":
        return ToolError("Observer bridge_error: script_path_collision. Request not queued (0 ms). "
                         "Ask the editor to distinguish the colliding script or folder names, then wait for sync.")
    return ToolError(f"Observer bridge_error: {reason}. Request not queued (0 ms). "
                     "Call connect without take_over to restore the bridge, then check status.")


def offline_read(operation, fields):
    """Keep this allowlist in step with tc/src/api.rs::offline_read."""
    return operation in ("tree", "get", "find", "history") or (operation == "run" and fields.get("read_only") is True)


class Game:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.config = read_config(self.root)
        self.state = self.root / ".studio-workflow"
        self._studio = None
        self._studio_tools = None
        self._studio_listing = None
        self._session_summary = {}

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
            with studio_turn(self):
                if CALLS.gave_up():
                    raise ToolError("Studio request cancelled")
                self.close()
        return run_cli(self.root, *arguments)

    def key(self):
        return (self.state / "key").read_text(encoding="utf-8").strip()

    def bridge_health(self):
        from .installation import probe_bridge
        return probe_bridge(self, BRIDGE_REPLY_SECONDS, connect_timeout=BRIDGE_CONNECT_SECONDS)[0]

    def bridge_alive(self):
        return self.bridge_health() is not None

    def version_warnings(self, health):
        warnings = mcp_health.release_warnings(self, health)
        if observer_binary_stale():
            warnings.append("studioworkflow-tc is older than its source (new tools answer 'unknown op'); connect rebuilds "
                            f"it when no observer runs, or {binaries.build_hint(REPOSITORY)}")
        return warnings

    def ensure_bridge(self):
        with STATE_LOCK:
            gate = BRIDGE_STARTS.setdefault(str(self.root), threading.Lock())
        with gate:
            if self.bridge_alive():
                return False
            if older := mcp_health.older_server(self):
                error = ToolError("{}. {}".format(*older))
                error.details = {"code": "server_older", "action": older[1]}
                raise error
            from .bridge_ports import bind_failure
            launched = time.time()
            with (self.state / "mcp-bridge.log").open("ab") as log:
                spawn([sys.executable, "-m", "studioworkflow", "--root", str(self.root), "run"], log)
            deadline = time.monotonic() + 20
            delays = backoff(LOCAL_POLL_SECONDS)
            while time.monotonic() < deadline:
                if self.bridge_alive():
                    return True
                if failure := bind_failure(self, since=launched):
                    error = ToolError(f"{failure['error']} {failure['action']}")
                    error.details = failure
                    raise error
                pause(delays, deadline)
            raise ToolError(f"The StudioWorkflow bridge did not start within 20 s; see {self.state / 'mcp-bridge.log'}, "
                            "fix what it reports, then call status")

    def observer_status(self, place, *, write_target=None):
        path = self.state / f"tc-{place}.json"
        try:
            if path.is_symlink():
                raise ToolError("Cannot verify a linked observer status file.")
            status = read_observer_record(path)
        except FileNotFoundError:
            return observer_launch(self, place) or {"state": "not-started"}
        except (OSError, ValueError, RecursionError) as error:
            if edit_owner.bridge.observer_record_damaged(path):
                raise edit_owner.refusal(kind=ToolError, code="observer_record_damaged") from error
            raise ToolError("Cannot read observer status. Check its state file and permissions before reconnecting.") from error
        if (not isinstance(status, dict) or status.get("state") not in LIVE_STATES + STOPPED_STATES
                or status.get("alias", place) != place
                or ("place_id" in status and studio_place_id(status["place_id"]) != studio_place_id(self.place_id(place)))):
            raise ToolError("Invalid observer status. Check the state file before reconnecting.")
        if (status["state"] in LIVE_STATES or "pid" in status) and not valid_process_record(status):
            raise ToolError("Invalid observer process identity. Check the state file and PID before reconnecting.")
        if status["state"] in LIVE_STATES:
            if write_target is not None and (os.name == "nt" or sys.platform in ("darwin", "linux")):
                fields = ("pid", "started", "process_started", "exe", "api_port")
                if (any(write_target.get(k) != status.get(k) for k in fields)
                        or not process_matches(status, require_identity=True)):
                    raise ToolError("Cannot verify the observer process. No edit sent. Check status.")
            elif not process_matches(status):
                status["state"] = "exited"
        if status["state"] not in LIVE_STATES:
            return observer_launch(self, place) or status
        return status

    pinned = None  # in the copy that one call edits with: the Team Create session of its first edit
    shared = None  # and the Game it was copied from, whose Studio connection it uses
    call = None  # and the id of that call in the undo history of the observer
    expected = None  # and the route or edit_session that the call named

    def live(self, place, operation, **fields):
        if operation == "save_version":
            raise ToolError("A Team Create save requires studio action=save and its lifecycle guards.")
        status = self.observer_status(place)
        if status.get("state") != "live":
            raise NotLive(", ".join(f"{key}: {status[key]}" for key in ("state", "last_error") if status.get(key)))
        port = observer_port(status, self.config.get("port"))
        # The observer's offline API is separate. Never send its POST to the bridge port.
        if port is None:
            raise ToolError(f"The Team Create observer is live but its instance API did not start with a valid port (see "
                            f".studio-workflow/tc-{place}.log); check status before reconnecting.")
        if "op" in fields:
            raise ToolError("Cannot override the observer operation.")
        if status.get("bridge_error") is not None and not (
                status.get("offline_reads") is True and offline_read(operation, fields)):
            raise no_bridge(status)
        writing = operation in ("set", "delete", "create", "undo", "redo", "run") and not offline_read(operation, fields)
        if writing and self.pinned is not None:
            seen = status.get("session"), status.get("epoch")
            if self.pinned and self.pinned[0] != seen:
                raise ToolError("The Team Create session changed during this call. Read the instances back first. "
                                f"{mcp_route.NOT_SENT}")
            self.pinned[:] = [seen]
        owner = edit_owner.read(self, place, observer=status)
        if writing and (not owner.ready or owner.source != edit_owner.OBSERVER or owner.read_only):
            raise edit_owner.refusal(owner, ToolError, note=mcp_route.NOT_SENT)
        if writing:
            edit_owner.require_expected(owner, mcp_route.OBSERVER, self.expected, ToolError, mcp_route.NOT_SENT)
        if owner.source == edit_owner.PLUGIN:
            raise NotLive("Studio plugin session, no observer instance API")
        if writing:
            refuse_unsettled_save(self, place)
        body = json.dumps({"op": operation, **{k: v for k, v in fields.items() if v is not None}}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/", data=body, method="POST",
                                         headers=observer_save.headers(self.key()))
        if writing:
            if (cancelled := CALLS.gave_up()) or read_config(self.root) != self.config:
                raise edit_owner.refusal(None, ToolError, code="cancelled" if cancelled else "workspace_changed",
                                         note=mcp_route.NOT_SENT)
            latest = edit_owner.read(self, place, observer=self.observer_status(place, write_target=status),
                                     for_connect=True)
            if latest != owner:
                raise edit_owner.refusal(latest, ToolError, code="edit_owner_changed", note=mcp_route.NOT_SENT)
            if latest.paused:
                raise edit_owner.refusal(latest, ToolError, code="outbound_paused", note=mcp_route.NOT_SENT)
        started = time.monotonic()
        try:
            opener = loopback_opener()
            if writing and CALLS.gave_up():
                raise edit_owner.refusal(None, ToolError, code="cancelled", note=mcp_route.NOT_SENT)
            # The observer answers within 41 s. These reads have other sources, so they do not wait that long.
            with opener.open(request, timeout=15 if operation in ("tree", "get", "find") else 45) as response:
                raw = response.read()
                result = observer_json(raw)
                if writing and edit_owner.read(self, place, observer=status) != owner:
                    LIVE_EDITS[(str(self.root), place)] = time.time()
                    error = ToolError("Observer changed during the edit. Delivery unknown. Do not repeat the write.")
                    error.details = mcp_route.UNKNOWN_DETAILS
                    raise error
                return result
        except urllib.error.HTTPError as error:
            try:
                with error:
                    detail = observer_json(error.read())
                message = detail.get("error") if isinstance(detail, dict) else None
                if not isinstance(message, str) or not message.strip():
                    raise ValueError("missing observer error")
                if (writing and (detail.keys() - {"error", "elapsed_ms"} or type(detail.get("elapsed_ms", 0)) is not int
                                 or detail.get("elapsed_ms", 0) < 0)):
                    raise ValueError("unrecognized observer refusal")
                if type(detail.get("elapsed_ms")) is int:
                    message += f" Observer elapsed: {detail['elapsed_ms']} ms."
            except (ValueError, RecursionError, OSError, http.client.HTTPException) as fault:
                raise unreadable_observer_reply(writing) from fault
            raise ToolError(message) from error
        except OSError as error:
            if isinstance(getattr(error, "reason", error), TimeoutError):
                elapsed = round((time.monotonic() - started) * 1000)
                raise ToolError(f"Observer queue or operation timed out after {elapsed} ms. Delivery unknown. "
                                "Check status and inspect the target before retrying.") from error
            if writing and not never_sent(error):
                raise ToolError(f"observer API unreachable: {error}. {mcp_route.LOST}") from error
            raise ToolError(f"observer API unreachable: {error}. Call status (the observer may have exited), "
                            "then connect again") from error
        except (ValueError, RecursionError, http.client.HTTPException) as error:
            raise unreadable_observer_reply(writing) from error

    def cloud(self):
        from .opencloud import OpenCloud
        return OpenCloud(SimpleWorkspace(self), CALLS)  # each call reads the key file, which can hold a new key

    # --- Studio's own MCP server ---

    def studio(self, *, timeout=120):
        from .studio import StudioMCP, studio_mcp_command

        def cancel_with(proxy):
            guard = getattr(self, "_studio_guard", None)

            def close():
                with guard:
                    if self._studio_guard is guard:
                        proxy.close()

            CALLS.on_give_up(close if guard else proxy.close)

        if CALLS.gave_up():
            raise ToolError("StudioMCP request cancelled")
        if self._studio is not None and studio_healthy(self._studio):
            cancel_with(self._studio)
            return self._studio
        self.close()
        recovery = ("Check the Roblox Studio installation and launch permissions on Windows (Roblox/mcp.bat) "
                    "or macOS (RobloxStudio.app in /Applications or ~/Applications).")
        try:
            command = studio_mcp_command()
            if CALLS.gave_up():
                raise ToolError("StudioMCP request cancelled")
            if not command:
                raise ToolError(studio_absent() or f"Cannot find StudioMCP. {recovery}")
            proxy = StudioMCP(command, timeout=timeout)
            cancel_with(proxy)
            self._studio = proxy.__enter__()
            proxy.timeout = 120
        except OSError as error:
            raise ToolError(f"Cannot start StudioMCP ({type(error).__name__}). {recovery}") from error
        require_studio(self._studio, self)
        return self._studio

    def studio_tools(self, refresh=False, *, proxy=None):
        if proxy is None:
            proxy = self.studio()
        require_studio(proxy, self)
        tools = self._studio_tools
        if tools is None or refresh:
            self._studio_tools = None
            listing = proxy.request("tools/list", {})
            require_studio(proxy, self)
            tools = listing.get("tools") if isinstance(listing, dict) else None
            if not isinstance(tools, list) or any(
                    not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"].strip()
                    for tool in tools):
                raise ToolError("Invalid StudioMCP tool list. Refresh studio_tools before continuing.")
            if listing.get("nextCursor"):
                raise ToolError("Incomplete StudioMCP tool list. Check the editor before continuing.")
            if len({tool["name"] for tool in tools}) != len(tools):
                raise ToolError("StudioMCP returned duplicate tool names. Check the Studio session.")
            self._studio_tools = tools
        return tools

    def close(self):
        with STATE_LOCK:
            proxy = self._studio
            self._studio = self._studio_tools = self._studio_listing = None
            self._session_summary = {}
        if proxy is not None:
            with contextlib.suppress(Exception):
                proxy.close()


class _NoObserverRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@functools.lru_cache(maxsize=1)
def loopback_opener():
    """No proxies, or urlopen sends loopback calls to HTTP_PROXY. Cached because building an opener loads the
    system certificates, about 30 ms on Windows."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoObserverRedirect())


# CLI commands that open the index read-only. Only these are repeated while another process writes to it.
INDEX_READS = ("status", "changes", "history", "operation", "verify", "search", "read", "syntax", "console")
INDEX_BUSY_SECONDS = 3


def index_is_busy(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    from .bridge import IndexBusy, index_busy
    return isinstance(error, IndexBusy) or index_busy(error)


def index_busy_error(what):
    return ToolError(f"The local index is busy (database is locked): another process is writing to it. {what} stopped "
                     "there and was not repeated, because it may change something. Call status or changes to see what "
                     "took effect before calling it again.")


def busy_fields(error):
    """What the core says about a busy index anywhere in the chain of causes, for the caller to pace its own
    retry. Nothing here repeats a call."""
    from . import __main__ as cli
    busy = cli.busy_details(error)
    return {key: busy[key] for key in ("state", "reason", "retry_after") if key in busy}


CONFLICT_ADVICE = " (if it conflicts, compare both versions, then rebase --keep local or --keep studio)"


def mcp_call(hint):
    """The core words its hints as CLI commands. This is the same call as a tool of this server, or None."""
    if not isinstance(hint, str):
        return None
    settle = hint.endswith(CONFLICT_ADVICE)
    if settle:
        hint = hint[:-len(CONFLICT_ADVICE)]
    match = re.fullmatch(r"(rebase|apply|changes) --place (\S+)(?: --path (.+))?", hint)
    if match:
        command, place, path = match.groups()
        target = (f' path="{path}"' if path else "") + f' place="{place}"'
        if command != "rebase":
            return command + target
        return f"hold action=rebase{target}" + (
            " (if it conflicts, compare both versions, then repeat it with keep=local or keep=studio)" if settle else "")
    match = re.fullmatch(r"operation (\S+)|Read operation (\S+) before repeating apply\.", hint)
    return f'history operation="{match[1] or match[2]}"' if match else None


def next_call(error):
    """The tool call that the first hint in the chain of causes names."""
    for _ in range(8):
        details = getattr(error, "details", None)
        if isinstance(details, dict) and details.get("hint"):
            return mcp_call(details["hint"])
        error = error.__cause__
        if error is None:
            break
    return None


def run_cli(root, *arguments):
    from . import __main__ as cli
    deadline = time.monotonic() + INDEX_BUSY_SECONDS
    delays = backoff(0.5)
    while True:
        try:
            args = cli.parser().parse_args(["--root", str(root), *map(str, arguments)])
        except SystemExit as error:
            raise ToolError(f"invalid arguments for {arguments[0]}") from error
        try:
            # serve() reserves a dedicated descriptor for JSON-RPC. redirect_stdout is process-global.
            args.operation_progress = mcp_jobs.callback()
            args.operation_calls = CALLS
            result = cli.execute(args)
            return result if result is not None else {}
        except sqlite3.OperationalError as error:
            if not index_is_busy(error):
                raise
            if arguments[0] not in INDEX_READS:
                raise index_busy_error(arguments[0]) from error
            if time.monotonic() >= deadline or CALLS.gave_up():
                raise ToolError(f"The local index stayed busy for {INDEX_BUSY_SECONDS} s (database is locked) while "
                                f"another process wrote to it. {arguments[0]} only reads, so nothing changed: call it "
                                "again.") from error
        pause(delays, deadline)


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
        moved = None
        with STATE_LOCK:
            game = self._games.get(project)
            if game is None or game.root != root:
                moved, game = game, Game(root)
                self._games[project] = game
        if moved is not None:
            moved.close()
        return game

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
        for game in list(self._games.values()):
            game.close()


def catalog_status(catalog, a):
    if a.get("place"):
        game, alias = catalog.route(a["place"])
        return tool_status(game, {**a, "place": alias})
    result = {"catalog": str(catalog.root), "projects": {}}
    for project in sorted({p for p, _ in catalog.targets()}):
        try:
            result["projects"][project] = tool_status(catalog.game(project), a)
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
    if not studio_absent():
        result["next"] = ("Call status, then connect to work without Studio. If Roblox Studio is running, restart it once "
                          "so the StudioWorkflow plugin loads (it syncs while Studio has the place open).")
    return result


def is_number(value):
    """Also a number written as text, which was always accepted, and null, which each tool answers for itself."""
    if value is None or isinstance(value, bool):
        return value is None
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


INSTANCE_WRITES = ("set_properties", "create_instance", "undo")
# The rest that changes something without a confirm field. An ignored field could be the one that names the place.
UNCONFIRMED_WRITES = ("setup", "connect", "disconnect", "hold", "checkpoint")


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
    known = TOOLS[name][2]
    strict = "confirm" in known or "backend" in known or name in INSTANCE_WRITES or name in UNCONFIRMED_WRITES
    if name in UNCONFIRMED_WRITES and arguments.get("confirm") is True:
        arguments = {field: value for field, value in arguments.items() if field != "confirm"}  # asks for nothing less
    if strict and (unknown := sorted(arguments.keys() - known.keys())):
        raise ToolError(f"{name} has no field {', '.join(unknown)}. It takes {', '.join(known)}. Nothing was run.")
    if "backend" in known or name == "undo":
        if "place" in arguments:
            place = arguments["place"]
            if not isinstance(place, str) or not place.strip() or place.endswith("/"):
                raise ToolError(f"Choose a place alias or project/alias for {name}. Nothing was sent.")
        if "expect" in arguments and arguments["expect"] is None:
            raise ToolError("expect needs an editor or edit_session. Nothing was sent.")
    for field, schema in known.items():
        if schema.get("type") == "boolean" and field in arguments:
            flag(arguments, field)
        elif schema.get("type") == "number" and field in arguments and not is_number(arguments[field]):
            raise ToolError(f"{field} must be a number, not "
                            f"{json.dumps(arguments[field], ensure_ascii=False, default=str)[:80]}. Nothing was run.")
    if isinstance(target, Unconfigured) and target.refresh() is not None:
        target = target.resolved
    if name == "setup":
        return function(target, arguments)
    if not isinstance(target, Catalog):
        return call_local(target, name, function, arguments)
    if name == "status":
        return catalog_status(target, arguments)
    if name in ("play_test", "seed_assets") and "run_id" in arguments:
        # Keep the original route until we know which job "last" denotes.
        return function(target, arguments)
    if "place" in arguments and (name in ("studio_call", "studio_tools")
                                 # Without a place it takes every one, and a blank alias would reach it as none.
                                 or name == "pause_sync" and arguments["place"] is not None):
        place = arguments["place"]
        if not isinstance(place, str) or not place.strip() or place.endswith("/"):
            raise ToolError(f"Choose a project or project/alias for {name}.")
    game, alias = planned_route(target, arguments.get("place"), name in ("studio_call", "studio_tools"))
    arguments = {**arguments}
    if alias:
        arguments["place"] = alias
    else:
        arguments.pop("place", None)
    return call_local(game, name, function, arguments)


ROUTE_MOVED = ("The configured projects or places changed while this call was being put in line, so it could have run "
               "beside another one. Nothing was run. Check status, then call it again.")


def planned_route(target, place, studio):
    """Catalog.route, held to the project and place whose line this call waited in."""
    plan = CALLS.plan()
    if plan is None or plan.route is None and plan is not mcp_lanes.LOST:
        return target.route(place, studio=studio)
    if plan is mcp_lanes.LOST:
        target.route(place, studio=studio)  # says what is wrong, if it still is
        raise ToolError(ROUTE_MOVED)
    project, alias, aliases = plan.route
    game = target.game(project)
    if alias is None and not aliases.issuperset(game.config["places"]):
        raise ToolError(ROUTE_MOVED)
    return game, alias


# These answer from what the bridge does now, so they wait for a stopped one to start. The rest go on meanwhile.
BRIDGE_TOOLS = {"status", "wait_synced", "finish", "apply", "hold", "change", "changes", "verify_sync", "checkpoint"}
# These start, stop or replace the bridge themselves.
BRIDGE_OWNERS = {"setup", "update", "connect", "disconnect", "studio"}


def guard_place(game, name, arguments):
    """Check the routed alias before starting a bridge or invoking a place operation."""
    if (name in mcp_lanes.READS or name in mcp_lanes.OBSERVER_READS
            or name in ("play_test", "seed_assets", "rbxl_query", "studio_tools", "help")
            or name == "studio_call" and arguments.get("tool") in mcp_lanes.STUDIO_READS):
        return False
    require_expected_place(game.config, arguments.get("place"))
    if name == "studio_call":
        destination = arguments.get("arguments")
        if ("local_file" in arguments or arguments.get("template")
                or isinstance(destination, dict) and "file_path" in destination):
            raise ToolError(f"{EXPECT_PLACE} requires a configured destination in Studio.")
    try:
        current = read_config(game.root)
    except (OSError, ValueError, RecursionError):
        raise ToolError(f"{EXPECT_PLACE} cannot verify the workspace configuration.") from None
    if current != game.config:
        raise ToolError(f"{EXPECT_PLACE} cannot verify a changed workspace. Restart this connector.")
    return True


def edits_place(name, arguments):
    """Whether a call can change the place or what the bridge sends to it."""
    if name in ("apply", "hold", "change", "checkpoint", "set_properties", "create_instance", "clone_instance",
                "delete_instance"):
        return True
    action = arguments.get("action")
    return (name == "undo" and action != "history" or name == "live_luau" and arguments.get("read_only") is not True
            or name == "finish" and bool(arguments.get("save")) or name == "studio" and action in ("save", "close")
            or name == "studio_call" and arguments.get("tool") not in mcp_lanes.STUDIO_READS)


def call_local(game, name, function, arguments):
    started = None
    start = EXPECT_PLACE not in os.environ or guard_place(game, name, arguments)
    if name == "play_test" and arguments.get("validate_only") is True:
        start = False
    if start and mcp_bridge.AUTO_START and isinstance(game, Game) and name not in BRIDGE_OWNERS:
        if name in BRIDGE_TOOLS:
            started = mcp_bridge.ensure(game)
        elif mcp_bridge.due(game):
            if CALLS.current() is None:  # the command line ends before a thread would
                mcp_bridge.ensure(game, LOCAL_POLL_SECONDS)
            else:
                threading.Thread(target=mcp_bridge.ensure, args=(game,), name="bridge start", daemon=True).start()
    if isinstance(game, Game) and edits_place(name, arguments) and (differs := mcp_health.mixed(game)):
        code, reason, step = differs
        error = ToolError(f"{reason}. {mcp_route.NOT_SENT} Next: {step}")
        error.details = {"code": code, "action": step}
        raise error
    value = run_local(game, name, function, arguments)
    return {**value, "bridge_start": started} if started and isinstance(value, dict) else value


def run_local(game, name, function, arguments):
    if not (isinstance(game, Game) and name in ("studio_call", "studio_tools")
            and mcp_transport.retry_safe(name, arguments)):
        return function(game, arguments)
    try:
        return function(game, arguments)
    except (ToolError, RuntimeError, OSError) as error:
        from .studio import StudioMCPError
        if isinstance(error, StudioMCPError) or CALLS.gave_up():
            raise
        if game._studio is not None and studio_healthy(game._studio):
            raise
        if isinstance(error, ToolError) and not isinstance(error.__cause__, (RuntimeError, OSError)) and (
                "StudioMCP disconnected" not in str(error)):
            raise
        game.close()
    return function(game, arguments)


class SimpleWorkspace:
    def __init__(self, game):
        self.config = game.config
        self.root = game.root


def windows_breakaway_allowed():
    if os.name != "nt":
        return False
    try:
        class Limits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("minimum", ctypes.c_size_t), ("maximum", ctypes.c_size_t),
                        ("processes", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                        ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

        member = wintypes.BOOL()
        if not _kernel32.IsProcessInJob(_kernel32.GetCurrentProcess(), None, ctypes.byref(member)) or not member.value:
            return False
        limits = Limits()
        # JobObjectBasicLimitInformation. Silent breakaway needs no creation flag.
        if _kernel32.QueryInformationJobObject(None, 2, ctypes.byref(limits), ctypes.sizeof(limits), None):
            return bool(limits.flags & 0x0800) and not limits.flags & 0x1000
    except (AttributeError, OSError):
        pass
    return False


def spawn(command, log):
    if command[1:2] != ["build"] or Path(command[0]).stem.lower() != "cargo":
        return detached.start(command, log=log)
    options = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW
    else:
        options["start_new_session"] = True
    return subprocess.Popen([*command, "-j", "1"], cwd=REPOSITORY, close_fds=True, stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log,
                            env=dict(os.environ, CARGO_BUILD_JOBS="1", RAYON_NUM_THREADS="1"), **options)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    # Own WinDLL so these argtypes do not leak into other users of ctypes.windll.
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    _kernel32.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                                    ctypes.POINTER(wintypes.DWORD))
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
    """Only a complete process snapshot can rule out a PID after access denial."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == _INVALID_HANDLE:
        return True  # unknown; a false "gone" could start a second Team Create session
    try:
        entry = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry))
        if not _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return True
        while True:
            if entry.th32ProcessID == pid:
                return True
            if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                return ctypes.get_last_error() != 18  # ERROR_NO_MORE_FILES, before CloseHandle
    finally:
        _kernel32.CloseHandle(snapshot)


def _windows_pid_alive(pid):
    """None means the process may exist but its identity cannot be trusted."""
    handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER
            return False
        if error == 5 and not _windows_pid_listed(pid):  # ERROR_ACCESS_DENIED
            return False
        return None
    try:
        actual = _kernel32.GetProcessId(handle)
        if not actual:
            return None
        if actual != pid:  # Windows ignores the low two PID bits, so 4 to 7 open one process
            return False
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value == 259  # STILL_ACTIVE; an exited process stays openable while a handle is held
    finally:
        _kernel32.CloseHandle(handle)


def _pid_state(pid):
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


def pid_alive(pid):
    """Keep reservations when the OS cannot answer."""
    return _pid_state(pid) is not False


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
        code = wintypes.DWORD()
        if (_kernel32.GetProcessId(handle) != pid or
                not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259):
            return None, None
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        name = (os.path.basename(buffer.value)
                if _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)) else None)
        times = [wintypes.FILETIME() for _ in range(4)]
        created = None
        if _kernel32.GetProcessTimes(handle, *map(ctypes.byref, times)):
            ticks = times[0].dwHighDateTime << 32 | times[0].dwLowDateTime  # 100 ns since 1601
            if ticks:
                created = ticks / 1e7 - 11644473600
        return name, created
    finally:
        _kernel32.CloseHandle(handle)


def process_identity(pid):
    """(exe name, start time in Unix seconds), or None when not running. Either part may be None when unreadable."""
    if sys.platform == "darwin":
        from . import mac_process
        return mac_process.process_identity(pid)
    if sys.platform == "linux":
        from . import linux
        return linux.process_identity(pid)
    alive = _pid_state(pid)
    if alive is None:
        return None, None
    if not alive:
        return None
    return _windows_identity(pid) if os.name == "nt" else (None, None)


# Observer status and legacy leases can record wall time after launch.
PROCESS_START_TOLERANCE_SECONDS = 5


def read_observer_record(path):
    if path.exists():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1_048_576
                or edit_owner.bridge.is_link(path)):
            raise ValueError("Cannot verify a linked or invalid observer record.")
    return observer_json(path.read_text(encoding="utf-8"))


def observer_json(raw):
    def unique_fields(pairs):
        record = dict(pairs)
        if len(record) != len(pairs):
            raise ValueError("Duplicate observer metadata")
        return record

    def finite(token):
        number = float(token)
        if not math.isfinite(number):
            raise ValueError("Invalid observer metadata number")
        return number

    return json.loads(raw, object_pairs_hook=unique_fields, parse_constant=finite, parse_float=finite)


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


def process_matches(record, *, require_identity=False):
    """An inconclusive probe preserves a reservation but cannot authorize an observer write."""
    identity = process_identity(record.get("pid"))
    if identity is None:
        return False
    name, created = identity
    exe = record.get("exe")
    if (os.name == "nt" or require_identity) and (not name or created is None or created <= 0):
        return not require_identity
    if require_identity and (not exe or not record.get("started") or created > record["started"]):
        return False
    if require_identity and sys.platform in ("darwin", "linux") and name != exe:
        return False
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
    with edit_owner.PROBE:
        return _hold_lease(game, place)


def _hold_lease(game, place):
    from .bridge import atomic_write
    directory = lease_directory(game, place)
    holders = live_leases(game, place)
    if any(record["pid"] == os.getpid() for record in holders):
        # Replacing our own lease would invalidate a handoff that recorded its identity.
        return len(holders)
    name, created = process_identity(os.getpid()) or (None, None)
    # sys.executable may be a symlink and is not evidence of the native process name.
    record = {"pid": os.getpid(), "started": created if created is not None else time.time(), "exe": name}
    if created is not None:
        record["process_started"] = created
    atomic_write(directory / f"{os.getpid()}.json", json.dumps(record))
    return len(holders) + 1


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
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096 or edit_owner.bridge.is_link(path):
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


def _lease_stamps(game, place):
    return {path: observer_stamp(path) for path in lease_files(game, place)}


def _release_unchanged(game, place, expected):
    for path in lease_files(game, place):
        if expected.get(path) and observer_stamp(path) == expected[path]:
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
    if studio_absent():  # The observer signs in with the session that Studio keeps on the same computer.
        raise ToolError(f"The Team Create observer needs Studio signed in on this computer. {studio_absent()}")
    try:
        return binaries.cargo_binary("studioworkflow-tc", REPOSITORY, shutil.which)
    except RuntimeError as error:
        raise ToolError(str(error)) from error


def flag(arguments, field):
    value = arguments.get(field, False)
    if type(value) is not bool:
        raise ToolError(f"{field} must be a boolean (true or false)")
    return value


def require_confirm(arguments, what, **sends):
    """sends: what the call would send, for the user to see in the refusal."""
    if not flag(arguments, "confirm"):
        shown = compact_json({name: value for name, value in sends.items() if value is not None}) if sends else ""
        shown = shown and f" It would send {shown[:600]}{'...' if len(shown) > 600 else ''}. Nothing was sent."
        error = ToolError(f"{what}{shown} Repeat the call with confirm: true only after the user explicitly asked for it.")
        error.details = {"code": "confirmation_required", "action": "Show the user what it does and ask before confirm: true."}
        raise error


# --- session tools ---

def summarize_observer(status):
    keys = ("state", "mode", "scripts", "instances", "collaborators", "last_write", "bridge_error", "last_error",
            "last_warning", "last_warning_class", "join_stage", "exit_reason", "copy", "unsent", "last_end")
    summary = {key: status[key] for key in keys if status.get(key) not in (None, [], "")}
    if "offline_reads" in status:
        summary["offline_reads"] = status["offline_reads"] is True and observer_port(status) is not None
    if "save_version" in status:
        summary["save_version"] = status["save_version"] is True
    return summary


_BINARY_SOURCES = {"override", "workspace", "prebuilt", "cargo", "path", "missing"}
_BINARY_REASONS = {
    "verified_package", "release_hash", "older_release", "workspace_mismatch", "other_checkout", "changed_output",
    "build_stamp", "changed_source", "unknown_version", "source_mtime", "missing", "not_executable",
    "invalid_override", "verification_failed", "unreadable",
}


def _binary_confirmation(game):
    from . import installation
    # Plan actions can include local paths. Only expose known status fields and fixed instructions.
    summary = {}
    try:
        rows = installation.binary_update_plan(game.root)["binaries"]
        for name in binaries.TC_TOOLS:
            row = rows.get(name)
            if not isinstance(row, dict):
                continue
            reason, source = row.get("reason"), row.get("source")
            summary[name] = {
                "reason": reason if type(reason) is str and reason in _BINARY_REASONS else "unknown",
                "source": source if type(source) is str and source in _BINARY_SOURCES else "unknown",
                "stale": row.get("stale") if type(row.get("stale")) is bool else None,
            }
    except Exception:
        summary.clear()
    action = "After explicit approval use update with binaries=true and confirm=true."
    if any(row["source"] == "override" for row in summary.values()):
        action = "Review and remove the native binary override before updating. " + action
    elif any(row["source"] == "workspace" and row["stale"] is not False for row in summary.values()):
        action = "The workspace copy takes precedence. Finish active Play runs first. " + action
    elif not summary:
        action = "Check status and local file permissions. " + action
    reason = ", ".join(f"{name} ({row['source']}): {row['reason']}" for name, row in summary.items())
    error = ToolError("Updating the native binaries may download or build executables. No update was attempted. "
                      + (reason or "Binary diagnosis unavailable") + ". " + action)
    error.details = {"code": "confirmation_required", "action": action, "binaries": summary}
    return error


def tool_update(game, a):
    from . import installation
    if not isinstance(a, dict) or a.keys() - {"place", "binaries", "confirm", "restart"}:
        raise ToolError("Unsupported update option. Check the update tool schema.")
    for field in ("binaries", "confirm", "restart"):
        if field in a:
            flag(a, field)
    if "place" in a:
        if not isinstance(a["place"], str) or not a["place"].strip():
            raise ToolError("place must be a configured alias.")
        game.place(a["place"])
    if "binaries" in a:
        if not a["binaries"] or "restart" in a:
            raise ToolError("For binaries only, set binaries=true and omit restart. Omit binaries for a regular update.")
        if a.get("confirm") is not True:
            raise _binary_confirmation(game)
        try:
            return installation.update_binaries(game.root)
        except (OSError, ValueError, RuntimeError):
            raise ToolError("Native update failed. Check status, local permissions and the selected package.") from None
    if "confirm" in a:
        raise ToolError("For binaries only, set binaries=true and confirm=true.")
    try:
        return installation.update(game.root, restart=a.get("restart", True))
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


def offline_advice(observer, info):
    """For a sync that is offline: whether the observer process still lives, and what to call. The observer's
    own state file and the bridge's heartbeat are separate sources, so they can disagree."""
    if info.get("state") != "offline":
        return None
    state = observer.get("state")
    reason = str(info.get("reason") or "")
    if state == "live":
        if "index is busy" in reason:
            return ("The Team Create observer is live and calling in, but the local index is busy and its heartbeat "
                    "cannot be recorded. Call status again in a few seconds. Do not reconnect.")
        detail = observer.get("bridge_error") or observer.get("last_error")
        said = f" It reports: {str(detail)[:300]}." if detail else ""
        return ("The Team Create observer process is live, but the sync bridge has not heard from it within the "
                f"heartbeat timeout, so saved files are not sent.{said} Call status again in a few seconds: a short "
                "gap can heal by itself. Keep the observer running. Never use take_over for this.")
    if state in LIVE_STATES:
        return (f"The Team Create observer is {state}, not live yet, so nothing syncs. Call status again in a few "
                "seconds.")
    stale = ""
    if state in STOPPED_STATES:
        stale = (f" The observer state {state} was recorded when the observer stopped. It does not say what Studio "
                 "is doing now.")
    return (f"Nothing is connected to this place, so saved files stay local.{stale} connect joins Team Create "
            "when no editor has this place, or uses an existing Studio session. studio action=open opens it "
            "in Studio, where the plugin syncs. Ask before either.")


def sync_advice(info, issues):
    """For a sync that is connected but sends nothing: why, and what to call. None when it is sending."""
    state = info.get("state")
    if state == "play":
        return ("Studio is playing, so saved files are not sent and wait_synced answers pending (blocked_by play). "
                "They are sent once Studio is back in Edit mode: do not stop Play for this.")
    if state == "refreshing":
        return ("The place inventory is still being received, so no file can be told in sync yet. Call status again "
                "in a few seconds.")
    if state == "restart_required":
        return ("Studio runs a plugin older than this bridge accepts, so nothing is sent. The updated plugin loads "
                "the next time the place opens in Studio: ask before closing or reopening it.")
    if info.get("outbound_paused"):
        return f"Outbound sync is paused, so saved files stay local. {observer_save.RESUME}"
    blocked = len(issues) or info.get("sync_issue_count")  # the count comes alone in a status reused from /health
    if type(blocked) is int and blocked > 0:
        return (f"{blocked} file(s) are blocked and are not sent until someone settles them: verify_sync lists them "
                "with the reason, and hold action=rebase path=... settles one (keep=local or keep=studio for a "
                "conflict).")
    return None


def issue_line(issue):
    line = f"{issue.get('path')}: {issue.get('detail')}"
    call = mcp_call(issue.get("hint"))
    return f"{line}. Next: {call}" if call else line


def tool_status(game, a):
    from . import __version__, installation, play_video, studio
    places = [game.place(a.get("place"))] if a.get("place") else list(game.config["places"])
    if a.get("mode", "full") not in ("full", "health"):
        raise ToolError("status mode must be health or full")
    started = time.monotonic()
    health = game.bridge_health()
    latency = round((time.monotonic() - started) * 1000)
    warnings = list(mcp_health.release_warnings(game, health) if a.get("mode") == "health"
                    else game.version_warnings(health))
    versions = mcp_health.versions(health, warnings)
    versions["bridge"] = ((health or {}).get("code") or {}).get("version")
    supervisor = mcp_health.supervisor(game.state) if isinstance(getattr(game, "state", None), Path) else {}
    if supervisor.get("state") == "stale":
        warnings.append(f"Supervisor heartbeat stopped {supervisor['age_seconds']} s ago. Check supervisor.log.")
    if a.get("mode") == "health":
        result = mcp_health.summary(game, places, health, latency, versions, supervisor, warnings, ToolError)
        root = Path(game.root).resolve()
        pool = mcp_health.pool_counts(root)
        with PLAY_LOCK:
            running = sum(not job.done.is_set() for job in project_plays(root).values())
            result["play"] = {**pool, "running": running, "preparing": PLAY_STARTING.get(root, 0),
                              "limit": play_setting(game, "max_project_plays", MAX_PROJECT_PLAYS)}
        return result
    launcher = bool(studio.studio_mcp_command())
    bridge_up = health is not None
    bridge = {}
    if bridge_up:
        bridge = reusable_status(health, places)
        if bridge is None:
            bridge = game.cli("status")
    result = {"version": __version__, "versions": versions, "supervisor": supervisor,
              "bridge_running": bridge_up, "places": {},
              "binaries": binaries.binary_status(game.root), "encoder": play_video.encoder_status(game.root)}
    if hasattr(game, "state"):
        result["startup"] = installation.startup_status(game)
        if result["startup"].get("warning"):
            warnings.append(result["startup"]["warning"])
    for name, info in result["binaries"].items():
        if info.get("stale") is True:
            warnings.append(f"{name} is stale. After approval use update with binaries=true and confirm=true.")
    if result["encoder"].get("found") is False:
        warnings.append("Video encoder unavailable. Configure a trusted local FFmpeg with libx264 via video.ffmpeg "
                        "or STUDIOWORKFLOW_FFMPEG.")
    tools = {**result["binaries"], "rbx_query": binaries.query_status()}
    if differ := [part for part in mcp_health.parts(game, health, places, tools) if part["state"] == "differs"]:
        versions["differ"] = differ
    if warnings:
        result["warnings"] = warnings
    if not bridge_up:
        result["next"] = ("The sync bridge is not running, so saved files are not sent: connect (or studio "
                          "action=open) starts it")
    for place in places:
        info = mcp_health.clean_reason(bridge.get(place, {})) if isinstance(bridge, dict) else {}
        issues = [i for i in info.get("sync_issues") or [] if i.get("direction") != "same_source"]
        try:
            observer = game.observer_status(place)
            if record_death(game, place, observer):
                observer = game.observer_status(place)
        except ToolError:
            observer = {"state": "unknown"}
        outdated = observer_outdated(observer)
        heartbeat = info.get("heartbeat_age_seconds")
        owner = edit_owner.read(game, place, observer=observer)
        route = owner.public(bridge_ready=info.get("state") == "ready",
                             port=observer_port(observer, game.config.get("port")))
        summary = summarize_observer(observer)
        advice = sync_advice(info, issues) if bridge_up else None
        if summary.get("offline_reads") and observer.get("bridge_error") is not None:
            local = ("Only local observer reads are available: explorer, get_instance, find_instances, undo "
                     "action=history and live_luau read_only=true on a scratch copy. Writes and exports are blocked. "
                     "A local read does not confirm sync. Check the bridge and inventory before editing.")
            advice = f"{local} {advice}" if advice else local
        elif bridge_up:
            advice = offline_advice(observer, info) or advice
        if observer.get("state") != "live":
            if observer.get("state") == "exited" and not observer.get("exit_reason"):
                result.setdefault("warnings", []).append(f"{place}: the observer exited without recording a reason.")
            summary = {k: summary[k] for k in ("state", "last_error", "exit_reason", "last_end") if summary.get(k)}
        sync = {k: info.get(k) for k in ("state", "reason", "scripts", "updating", "outbound_paused", "pause_reason")
                if info.get(k) not in (None, "")}
        if info.get("state") == "offline" and isinstance(heartbeat, (int, float)):
            sync["heartbeat_age_seconds"] = heartbeat  # how long ago anything last called in
        result["places"][place] = {
            "place_id": game.place_id(place),
            **route,
            "routes": mcp_health.place_routes(
                game, owner, info, observer, launcher, binaries=tools,
                studio=getattr(game, "_session_summary", {}).get(str(game.place_id(place))),
                lifecycle=mcp_health._lifecycle_summary(game, place) if isinstance(game, Game) else None),
            "files": str(game.root / "studio" / place / "Files"),
            "sync": sync if bridge_up else None,
            "sync_issues": [issue_line(issue) for issue in issues[:8]],
            "observer": summary,
        }
        if held := observer_save.held_files(game, place):
            result["places"][place]["held"] = held
        if info.get("instance_unsettled"):
            result["places"][place]["instance_unsettled"] = True
            advice = mcp_health.INSTANCE_ADVICE
        for field in ("auto_reconnect", "waiting_edits", "waiting_edit_paths"):
            if info.get(field):
                result["places"][place][field] = info[field]
        refused = edit_owner.standing(game, place, owner, observer, paused=info.get("outbound_paused") is True)
        if refused:
            result["places"][place]["edit_refusal"] = refused
            if (observer["state"] == "unknown" or "studio_check" in refused
                    or owner.state in ("recovering", "unverified", "offline", "refreshing")
                    and owner.identity and not summary.get("offline_reads")):
                advice = refused["next"]
        if advice:
            result["places"][place]["next"] = advice
        if outdated:
            result["places"][place]["observer_outdated"] = outdated
        if info.get("ambiguous_scripts"):
            result["places"][place]["ambiguous_scripts"] = info["ambiguous_scripts"]
            result["places"][place]["ambiguous_hint"] = ("These scripts share a name with a sibling and do not sync; "
                                                         "verify_sync lists them with a rename suggestion")
    return result


def connection_routes(game, owner, observer, lifecycle, studio=None):
    from .studio import studio_mcp_command
    if lifecycle.get("operation") in ("connect", "auto_reconnect"):
        lifecycle = {**lifecycle, "active": False}
    info = {"state": owner.state, "outbound_paused": owner.paused}
    return mcp_health.place_routes(game, owner, info, observer, bool(studio) or bool(studio_mcp_command()),
                                   studio=studio, lifecycle=lifecycle)


def observer_outdated(status):
    age = observer_build_age()
    started = status.get("started")
    if (status.get("state") in LIVE_STATES and age and isinstance(started, (int, float))
            and started < age[0] - PROCESS_START_TOLERANCE_SECONDS):
        return ("The running observer started before studioworkflow-tc was rebuilt, so newer tools answer "
                "'unknown op'. Reconnect it (disconnect, then connect) only when no other session uses it (users).")
    return None


# Clients drop a request after a minute and its answer is lost. What a call waits for goes on after it.
CALL_SECONDS = 50
CONNECT_SECONDS = 45
STUDIO_DRAIN_SECONDS = 360  # a close can wait 300 s for the autosave


def call_seconds(seconds):
    """A call made outside the request loop, as the command line does, has no such client."""
    return seconds if CALLS.current() is None else min(seconds, CALL_SECONDS)


def observer_stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ToolError("Cannot inspect observer status. Check the workspace permissions.") from error
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def record_observer_launch(game, place, pid):
    """The detached child can outlive the caller before it has written its first status."""
    if type(pid) is not int:
        return
    started = time.time()
    identity = process_identity(pid)
    if identity is None:
        return
    exe, created = identity
    record = {"pid": pid, "started": started, "exe": exe, "process_started": created}
    path = game.state / f"tc-{place}.launch.json"
    edit_owner.bridge.atomic_write(path, json.dumps(record), previous=None)


def observer_launch(game, place):
    """A launch reserves the place. It cannot identify a writable session or authorize a stop."""
    path = game.state / f"tc-{place}.launch.json"
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096
                or edit_owner.bridge.is_link(path)):
            raise ValueError
        record = read_observer_record(path)
        if not valid_process_record(record) or not record.get("started"):
            raise ValueError
        active = process_matches(record)
        if observer_stamp(path) != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
            raise ValueError
        if active:
            return {"state": "starting", "pid": record["pid"], "launch_pending": True}
        if studio_lifecycle.owned(game, place):
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        raise edit_owner.refusal(kind=ToolError, code="observer_record_invalid") from error


def ensure_observer_start(game, place, current):
    others = live_leases(game, place, exclude_self=True)
    if others and current.get("state") == "not-started":
        raise ToolError("Observer status is missing while another session holds a lease. Verify the observer before reconnecting.")


def record_death(game, place, status):
    """Whether to read the status again. Records the end of an observer that died, with the proof the bridge asks
    for, so that a join does not wait for a bridge that died with it."""
    if not isinstance(game, Game) or status.get("state") != "exited" or status.get("exit_reason"):
        return False
    from .bridge import _record_unexpected_exit
    with contextlib.suppress(OSError, ValueError, RecursionError, OverflowError), edit_owner.PROBE:
        _record_unexpected_exit(game.state, place, game.place_id(place))
    return True


@contextlib.contextmanager
def studio_operation(game, place, action):
    """studio_lifecycle.operation, entered while no other call of this server probes its lock."""
    with contextlib.ExitStack() as stack:
        with edit_owner.PROBE:
            operation = stack.enter_context(studio_lifecycle.operation(game, place, action))
        if action == "save" and (bind := getattr(game, "_finish_save", None)):
            bind(operation)
        yield operation


def tool_connect(game, a):
    if flag(a, "take_over"):
        raise ToolError("take_over is not supported. Keep the existing Studio and Play sessions running.")
    place = game.place(a.get("place"))
    try:
        with studio_operation(game, place, "connect") as operation:
            result = connect_locked(game, a, operation)
            if result.get("bridge_started") and (note := mcp_health.newer_server(game)):
                result["versions"] = note
            state = "connected" if result.get("connected") else "joining" if not result.get("rebuilding") else "rebuilding"
            operation.finish({"state": state})
            if state == "joining" and operation.data["operation"] == "connect":
                result["job_id"] = "studio-" + operation.data["op_id"]
            return result
    except studio_lifecycle.Busy as error:
        running = error.status
        if (running.get("operation") not in ("connect", "auto_reconnect") or running.get("active") is not True
                or running.get("unconfirmed_receipt")):
            raise
        timeout = join_timeout(a)
        CALLS.yield_turn()
        result = connect_state(game, place, running["op_id"], timeout)
        if result.get("state") != "joining" and result.get("connection") != edit_owner.OBSERVER:
            return result

        def verify():
            if CALLS.gave_up() or studio_lifecycle.status(game, place).get("op_id") != running["op_id"]:
                raise edit_owner.refusal(kind=ToolError, code="cancelled" if CALLS.gave_up() else "edit_owner_changed")

        # A disconnect can take the lock between our checks. Undo only a lease created by this call.
        with edit_owner.PROBE:
            verify()
            own = lease_directory(game, place) / f"{os.getpid()}.json"
            had_lease = observer_stamp(own) is not None
            users = hold_lease(game, place)
            claimed = {} if had_lease else {own: observer_stamp(own)}
            try:
                verify()
            except ToolError:
                _release_unchanged(game, place, claimed)
                raise
        return {**result, "users": users}
    except ToolError as error:
        if (getattr(error, "details", None) or {}).get("code") in edit_owner.REASONS:
            now = edit_owner.meanwhile(edit_owner.read(game, place))
            error.args = (f"{error} Works now: {now['works']}. Blocked: {now['blocked']}.",)
        raise


def connect_state(game, place, op, seconds):
    """What became of a connect that another call started. It never starts one."""
    deadline = time.monotonic() + seconds
    delays = backoff(2 * LOCAL_POLL_SECONDS)
    while True:
        with edit_owner.PROBE:
            record = studio_lifecycle.status(game, place)
        if record.get("op_id") != op:
            raise edit_owner.refusal(kind=ToolError, code="edit_owner_changed")
        observer = game.observer_status(place)
        owner = edit_owner.read(game, place, observer=observer, for_connect=True)
        going = record.get("active") is True or observer.get("state") in LIVE_STATES
        if _plugin_present(owner):
            return plugin_connection(game, place, False, record)
        if owner.ready or not going or time.monotonic() >= deadline or CALLS.gave_up():
            break
        pause(delays, deadline)
    result = {**owner.public(port=observer_port(observer, game.config.get("port"))), "connected": owner.ready,
              "observer": summarize_observer(observer), "routes": connection_routes(game, owner, observer, record)}
    if owner.ready:
        return {**result, "already_running": True}
    if record.get("state") == "connected" and not CALLS.gave_up():
        if access := studio_connection(game, place, owner, observer, record):
            return access
    if going:
        return {**result, "state": "joining", "job_id": f"studio-{op}",
                "note": "Another call is joining this place, and this one started nothing. "
                        f"Next: studio action=wait place={place} job_id=studio-{op}"}
    refused = edit_owner.standing(game, place, owner, observer)
    return {**result, "state": "refused", **({"edit_refusal": refused} if refused else {}),
            "note": "The other connect ended without a session. Read edit_refusal and status before a new one."}


def recorded_job(game, place, job_id, seconds):
    """A Studio operation that this server has no job for: the record of its place keeps the ID and the end."""
    deadline = time.monotonic() + seconds
    delays = backoff(2 * LOCAL_POLL_SECONDS)
    CALLS.yield_turn()
    while True:
        with edit_owner.PROBE:
            record = studio_lifecycle.status(game, place)
        if "studio-" + str(record.get("op_id")) != job_id:
            raise ToolError("Unknown Studio job for this workspace. Check status mode=health before retrying.")
        joining = record.get("operation") == "connect"
        if joining or not record["active"] or time.monotonic() >= deadline or CALLS.gave_up():
            break
        pause(delays, deadline)
    job = {"job_id": job_id, "action": record.get("operation"), "place": place, "phase": record.get("phase"), "recorded": True}
    if joining:
        result = connect_state(game, place, record["op_id"], max(0, deadline - time.monotonic()))
        going = result.get("state") == "joining"
    else:
        going = record["active"]
        result = {k: record[k] for k in ("state", "code", "unconfirmed_receipt", "receipt_via") if k in record}
        result["next"] = "Call status mode=health for the place as it is now. Do not repeat the operation before that."
    if going:
        return {**job, "state": "running", "next": f"studio action=wait place={place} job_id={job_id}"}
    return {**job, "state": "finished", "result": result}


def _plugin_present(owner):
    return owner.source == edit_owner.PLUGIN and owner.state in ("ready", "play", "refreshing")


def plugin_connection(game, place, started_bridge, lifecycle):
    observer = game.observer_status(place)
    current = edit_owner.read(game, place, observer=observer, for_connect=True)
    if isinstance(game, Game) and read_config(game.root) != game.config:
        raise edit_owner.refusal(kind=ToolError, code="workspace_changed")
    if current.source == edit_owner.PLUGIN and (current.state in ("play", "refreshing") or current.paused):
        waits = edit_owner.standing(game, place, current, observer, paused=current.paused)
        return {**current.public(), "connected": True, "already_running": True, "bridge_started": started_bridge,
                "observer": summarize_observer(observer), "edit_refusal": waits,
                "routes": connection_routes(game, current, observer, lifecycle),
                "note": "Studio has this place, so do not start an observer. Bridge writes wait. {reason}. {next}".format(**waits)}
    if not current.ready or current.source != edit_owner.PLUGIN or observer["state"] in LIVE_STATES:
        raise edit_owner.refusal(current, ToolError, code="edit_owner_changed")
    return {**current.public(), "connected": True, "already_running": True, "bridge_started": started_bridge,
            "observer": summarize_observer(observer), "routes": connection_routes(game, current, observer, lifecycle),
            "note": "Studio already owns Edit. Use script sync or change. Check the available instance routes."}


def studio_access(game, place, *, opening=False):
    """Identify the existing window with read-only calls. No window is a normal result, an unclear answer is not."""
    from .studio import studio_mcp_command

    if not isinstance(game, Game):
        return None
    try:
        if game._studio is None or not studio_healthy(game._studio):
            if not mcp_route.studio_running():
                return None
            if not studio_mcp_command():
                if opening:
                    raise StudioBusy(STUDIO_BUSY)
                return None
        with studio_turn(game), contextlib.ExitStack() as stack:
            deadline = time.monotonic() + 5
            proxy = game.studio(timeout=5)
            if "deadline" in vars(proxy):
                stack.callback(setattr, proxy, "deadline", proxy.deadline)
                deadline = min(deadline, proxy.deadline)
            else:
                stack.callback(delattr, proxy, "deadline")
            proxy.deadline = deadline
            tools = {tool["name"]: tool for tool in game.studio_tools(refresh=True, proxy=proxy)}
            for name in ("list_roblox_studios", "get_studio_state"):
                studio_session.policy(tools[name])
            studio_session.validate(tools["list_roblox_studios"], {})
            ids = studio_place_scope(game, {"place": place}, None)
            sessions = studio_sessions(game, proxy)
            matches = [row for row in sessions.values() if "placeId" in row and studio_place_id(row["placeId"]) in ids]
            if not matches:
                if any(row.get("responsive", True) is not True or
                       "placeId" not in row and not studio_session.start_page(row) for row in sessions.values()):
                    raise StudioBusy(STUDIO_BUSY)
                if opening:
                    current = studio_sessions(game, proxy)
                    if (not current and mcp_route.studio_running() or current.keys() != sessions.keys()
                            or any(session_key(current[key]) != session_key(row) for key, row in sessions.items())):
                        raise StudioBusy(STUDIO_BUSY)
                return None
            if len(matches) != 1 or matches[0].get("responsive", True) is not True:
                raise StudioBusy(STUDIO_BUSY)
            row, = matches
            state = studio_preflight(game, proxy, tools, "get_studio_state", {}, row, None, None, False)
            playing, targets = studio_session.play_state(row, state)
            if not targets or state.get("responsive", True) is not True:
                raise ValueError
            for target in targets:
                studio_session.play_state(row, state, requested=target)
            offered = []
            for name in ("script_read", "inspect_instance", "search_game_tree", "execute_luau", "multi_edit", "save_place"):
                if name in tools:
                    props, _ = studio_session.schema(tools[name])
                    if "studio_id" in props and (name not in studio_session.EDITS or "datamodel_type" in props):
                        offered.append(name)
            return {"studio_id": row["id"], "place_id": studio_place_id(row["placeId"]), "playing": playing,
                    "targets": sorted(targets), "tools": offered}
    except (OSError, RuntimeError, ValueError, ToolError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        code = "cancelled" if CALLS.gave_up() else "studio_unverified"
        raise edit_owner.refusal(kind=ToolError, code=code) from None


def studio_connection(game, place, owner, observer, record):
    """Access through StudioMCP never grants a bridge session or starts another editor."""
    if observer.get("state") in LIVE_STATES and not edit_owner.waiting(observer):
        return None
    if not (owner.vacant or owner.why in ("studio_exit_unproven", "studio_silent", "studio_has_place")
            or edit_owner.waiting(observer)):
        return None
    studio = studio_access(game, place)
    if studio is None:
        return None
    if observer.get("state") == "not-started":
        ensure_observer_start(game, place, observer)
    if CALLS.gave_up() or read_config(game.root) != game.config:
        raise edit_owner.refusal(kind=ToolError, code="cancelled" if CALLS.gave_up() else "workspace_changed")
    latest = game.observer_status(place)
    current = edit_owner.read(game, place, observer=latest, for_connect=True)
    if _plugin_present(current):
        return plugin_connection(game, place, False, record)
    if (current != owner or current.why != owner.why
            or any(observer.get(k) != latest.get(k) for k in ("state", "pid", "started", "session", "epoch", "join_stage"))):
        raise edit_owner.refusal(kind=ToolError, code="edit_owner_changed")
    if studio["playing"]:
        current = edit_owner.View("play")
    refusal = current.lacks("studio_mcp_only")
    return {**current.public(), "connection": "studio-mcp", "connected": True, "already_running": True,
            "bridge_started": False, "studio": studio, "observer": summarize_observer(latest),
            "routes": connection_routes(game, current, latest, record, studio),
            "edit_refusal": refusal, "note": "StudioMCP verified this window. File sync is unavailable. "
            + ("Leave Play running. " if studio["playing"] else "") + "Pin studio_id for Studio calls."}


def existing_studio(game, place, owner):
    if not owner.vacant or not (session := studio_access(game, place, opening=True)):
        return None
    if read_config(game.root) != game.config:
        raise edit_owner.refusal(kind=ToolError, code="workspace_changed")
    return {"state": "already_open", "place": place, "place_id": game.place_id(place), "connection": "studio-mcp",
            "edit_state": "play" if session["playing"] else owner.state, "instance_api": False,
            "studio_id": session["studio_id"], "targets": session["targets"], "playing": session["playing"]}


def open_guard(game, place):
    observer = game.observer_status(place)
    owner = edit_owner.read(game, place, observer=observer)
    if observer["state"] in LIVE_STATES:
        raise ToolError("Studio was not launched. A second session risks RCC-276. Keep the observer running.")
    if owner.ready and owner.source == edit_owner.PLUGIN:
        if isinstance(game, Game) and read_config(game.root) != game.config:
            raise edit_owner.refusal(owner, ToolError, code="workspace_changed")
        return owner
    ensure_observer_start(game, place, observer)
    if not owner.vacant or live_leases(game, place, exclude_self=True):
        raise edit_owner.refusal(owner, ToolError, code="observer_in_use",
                                 note="Cannot verify exclusive access for Studio.")
    with edit_owner.PROBE:
        if studio_lifecycle.status(game, place).get("unconfirmed_receipt"):
            raise edit_owner.refusal(kind=ToolError, code="receipt_unconfirmed")
    return owner


def join_can_settle(lifecycle):
    """Joining saves nothing, and settling a Team Create save can need the inventory that only a joined place has."""
    return not lifecycle.get("unconfirmed_receipt") or lifecycle.get("receipt_via") == "team-create"


def join_timeout(a):
    timeout = a.get("timeout", CONNECT_SECONDS)
    if type(timeout) not in (int, float) or not 0 <= timeout < float("inf"):
        raise ToolError("Choose a finite, nonnegative join timeout.")
    return call_seconds(timeout)


def connect_locked(game, a, operation):
    lifecycle = operation.data
    place = game.place(a.get("place"))
    timeout = join_timeout(a)
    status_path = game.state / f"tc-{place}.json"
    stamp = observer_stamp(status_path)
    current = game.observer_status(place)
    if record_death(game, place, current):
        stamp = observer_stamp(status_path)
        current = game.observer_status(place)
    owner = edit_owner.read(game, place, observer=current, for_connect=True)
    if access := studio_connection(game, place, owner, current, lifecycle):
        return access
    # After a goodbye that Studio can be on its start page. The observer looks at it, and waits while it has the place.
    settled = owner.vacant or owner.why == "studio_exit_unproven"
    if owner.source == edit_owner.PLUGIN and not settled:
        if current["state"] in LIVE_STATES:
            raise edit_owner.refusal(owner, ToolError)
        started_bridge = False if game.bridge_alive() is True else game.ensure_bridge()
        return plugin_connection(game, place, started_bridge, lifecycle)
    ensure_observer_start(game, place, current)
    if current.get("state") in LIVE_STATES:
        started_bridge = False if current.get("launch_pending") or game.bridge_alive() is True else game.ensure_bridge()
        if started_bridge:
            refreshed = game.observer_status(place)
            if (refreshed.get("state") not in LIVE_STATES
                    or any(refreshed.get(k) != current.get(k) for k in ("pid", "started", "exe"))):
                raise ToolError("Observer changed while restoring the bridge. Check status before reconnecting.")
            current = refreshed
        owner = edit_owner.read(game, place, observer=current, for_connect=True)
        route = owner.public(port=observer_port(current, game.config.get("port")))
        result = {**route, "connected": owner.ready and owner.source == edit_owner.OBSERVER,
                  "already_running": True, "bridge_started": started_bridge, "routes": connection_routes(game, owner, current, lifecycle),
                  "observer": summarize_observer(current), "users": hold_lease(game, place),
                  "note": "Shared with every session that connected: do not disconnect it while others work"}
        if not result["connected"] or owner.paused:
            result["edit_refusal"] = (edit_owner.standing(game, place, owner, current, paused=owner.paused)
                                      or owner.lacks("observer_joining" if owner.vacant else None))
            result["note"] = "{reason}. {next}".format(**result["edit_refusal"])
        outdated = observer_outdated(current)
        if outdated:
            result["observer_outdated"] = outdated
        return result
    with edit_owner.PROBE:
        lifecycle = studio_lifecycle.status(game, place)
    if not settled or not join_can_settle(lifecycle):
        raise edit_owner.refusal(owner, ToolError, code="receipt_unconfirmed")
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
    # Another session can join during a slow rebuild or bridge startup.
    ensure_observer_start(game, place, current)
    latest = edit_owner.read(game, place, observer=current, for_connect=True)
    if CALLS.gave_up():
        raise ToolError("Connection cancelled.")
    if _plugin_present(latest):
        return plugin_connection(game, place, started_bridge, lifecycle)
    if latest != owner or latest.why != owner.why:
        raise edit_owner.refusal(latest, ToolError, code="edit_owner_changed")
    if observer_stamp(status_path) != stamp:
        raise ToolError("Observer status changed during startup. Check status before reconnecting.")
    if isinstance(game, Game) and read_config(game.root) != game.config:
        raise ToolError("Workspace changed during startup. Inspect status.")
    command = [str(observer_binary()), "--root", str(game.root), "--place", place]
    if a.get("read_only"):
        command.append("--read-only")
    if isinstance(game, Game):
        # The observer looks at every open Studio itself. While one may have this place it waits, and then joins.
        final = edit_owner.read(game, place, observer=current, for_connect=True)
        if _plugin_present(final):
            return plugin_connection(game, place, started_bridge, lifecycle)
        changed = ("edit_owner_changed" if final != owner or final.why != owner.why
                   else "cancelled" if CALLS.gave_up() else "observer_changed" if observer_stamp(status_path) != stamp
                   else "workspace_changed" if read_config(game.root) != game.config else None)
        if changed:
            raise edit_owner.refusal(final, ToolError, code=changed)
        ensure_observer_start(game, place, current)
    with (game.state / f"tc-{place}.log").open("ab") as log:
        operation.verify_record()
        process = spawn(command, log)
    started = time.monotonic()
    # Time spent building comes out of the wait (down to 20 s) so the whole call fits the client timeout.
    deadline = min(started + max(min(timeout, 20.0), timeout - (started - began)), began + call_seconds(math.inf))
    delays = backoff(2 * LOCAL_POLL_SECONDS)
    status = {}
    while time.monotonic() < deadline:
        status = game.observer_status(place)
        joined = edit_owner.read(game, place, observer=status, for_connect=True)
        if _plugin_present(joined):
            return plugin_connection(game, place, started_bridge, lifecycle)
        legacy = (joined.source == "none" and joined.why == "observer_exit_unrecorded" and "session" not in status
                  and type(status.get("scripts")) is int and status["scripts"] > 0)
        if status.get("state") == "live" and (joined.ready and joined.source == edit_owner.OBSERVER or legacy):
            return {**joined.public(port=observer_port(status, game.config.get("port"))),
                    "connected": True, "bridge_started": started_bridge, "observer": summarize_observer(status),
                    "routes": connection_routes(game, joined, status, lifecycle),
                    **({} if joined.ready else {"note": "Legacy observer connected. Edit snapshot not verified."}),
                    "waited_seconds": round(time.monotonic() - started, 1), "users": hold_lease(game, place),
                    **rebuild}
        code = process.poll()
        if code == detached.UNKNOWN:  # its own record can still name it
            ended = game.observer_status(place)
            code = ended.get("exit_code", code) if ended.get("pid") == process.pid else code
        if code is not None:
            log_file = f".studio-workflow/tc-{place}.log"
            hint = {4: "Roblox Studio may have this place or another place in its universe open. Next: "
                       + edit_owner.REASONS["studio_may_have_place"][1],
                    5: "An open Studio could not be identified in time, so the observer did not join. Leave Studio "
                       "running and keep editing Files/; play_test with source=\"saved\" still works. Call connect again "
                       "after that Studio opens a place or closes. Do not retry in a loop.",
                    2: f"Configuration error; see {log_file}"}.get(code, f"See {log_file}")
            ended = game.observer_status(place)
            seen = edit_owner.join_check(ended) if code in (4, 5) and ended.get("pid") == process.pid else None
            if seen:
                hint = f"{seen['reason']} [{seen['code']}]. Next: {seen['next']}"
            error = ToolError(f"Team Create observer exited with code {code}. {hint}".strip())
            if seen:
                error.details = {"code": seen["code"], "action": seen["next"]}
            raise error
        if CALLS.gave_up() or edit_owner.waiting(status) and status.get("pid") == process.pid:
            break
        pause(delays, deadline)
    if isinstance(game, Game) and (status.get("state") not in LIVE_STATES or status.get("pid") != process.pid):
        record_observer_launch(game, place, process.pid)
    hold_lease(game, place)  # still joining, but this session uses it
    waited = round(time.monotonic() - started, 1)
    if edit_owner.waiting(status) and (seen := edit_owner.join_check(status)):
        return {"connected": False, "waiting": seen, "note": "{reason}. {next}".format(**seen),
                "observer": summarize_observer(status), "waited_seconds": waited, **rebuild}
    return {"connected": False, "note": f"Still joining after {waited:g} s (it goes on by itself). Ask with studio "
                                        "action=wait and job_id, or status.",
            "observer": summarize_observer(status), "waited_seconds": waited, **rebuild}


def tool_disconnect(game, a):
    place = game.place(a.get("place"))
    force = flag(a, "force")
    refuse_during_edits(game, place)
    with studio_operation(game, place, "disconnect") as operation:
        if operation.data["operation"] != "disconnect":
            raise studio_lifecycle.Busy(operation.data)
        result = disconnect_locked(game, place, force, operation)
        state = ("shared" if result.get("shared") else "stopped" if result["stopped"]
                 else "stopping" if result.get("error") else "released")
        operation.finish({"state": state})
        return result


def disconnect_locked(game, place, force, operation):
    path = game.state / f"tc-{place}.json"
    stamp = observer_stamp(path)
    status = game.observer_status(place)
    if status.get("launch_pending"):
        raise edit_owner.refusal(kind=ToolError, code="observer_joining")
    missing = status.get("state") == "not-started"
    others = live_leases(game, place, exclude_self=True) if missing or not force else []
    if status.get("state") not in LIVE_STATES:
        if missing and others:
            raise ToolError("Observer status is missing. Other sessions still hold leases. Verify the observer before retrying.")
        remaining = live_leases(game, place, release_self=True)
        return {"stopped": False, "note": "The Team Create observer is not running",
                **({"shared": True, "users": len(remaining)} if remaining else {})}

    def shared():
        remaining = live_leases(game, place, release_self=True)
        return {"stopped": False, "shared": True, "users": len(remaining),
                "reason": f"{len(remaining)} other session(s) still use this observer, so it keeps running for them. "
                          "Your use is released; pass force: true only if the user asked to stop it for everyone."}

    if others:
        return shared()
    if operation.data.get("unconfirmed_receipt"):
        raise edit_owner.refusal(kind=ToolError, code="receipt_unconfirmed")

    def verify_observer():
        latest = game.observer_status(place, write_target=status)
        fields = ("pid", "started", "session", "epoch", "mode", "lifetime_lock")
        if latest.get("state") not in LIVE_STATES or any(
                type(latest.get(k)) is not type(status.get(k)) or latest.get(k) != status.get(k) for k in fields):
            raise edit_owner.refusal(kind=ToolError, code="observer_changed")

    modern = "session" in status or status.get("lifetime_lock")
    if modern:
        verify_observer()
        with edit_owner.PROBE:
            held = observer_save._held(game.state / f"tc-{place}.observer.lock")
        if not held or status.get("lifetime_lock") is not True:
            raise edit_owner.refusal(kind=ToolError, code="observer_lock_missing")
        if isinstance(game, Game) and read_config(game.root) != game.config:
            raise edit_owner.refusal(kind=ToolError, code="workspace_changed")
    if not force and live_leases(game, place, exclude_self=True):
        return shared()
    leases = _lease_stamps(game, place)
    own = lease_directory(game, place) / f"{os.getpid()}.json"
    if not force and leases.keys() - {own}:
        return shared()
    operation.verify_record()
    if observer_stamp(path) != stamp:
        if not modern:
            raise edit_owner.refusal(kind=ToolError, code="observer_changed")
        verify_observer()
    if CALLS.gave_up():
        raise edit_owner.refusal(kind=ToolError, code="cancelled")
    stop = game.state / f"tc-{place}.stop"
    try:
        with stop.open("x", encoding="utf-8") as stream:
            stream.write("stop")
    except FileExistsError:
        if edit_owner.bridge.is_link(stop) or not stop.is_file() or stop.stat().st_nlink != 1:
            raise ToolError("Cannot verify the observer stop request. Check the workspace.") from None
    started = time.monotonic()
    deadline = started + 30
    delays = backoff(LOCAL_POLL_SECONDS)
    while time.monotonic() < deadline and process_matches(status):
        pause(delays, deadline)
    result = {"stopped": not process_matches(status), "waited_seconds": round(time.monotonic() - started, 1)}
    if result["stopped"]:
        if observer_stamp(path) != stamp:
            latest = game.observer_status(place)
            if latest.get("state") in LIVE_STATES or any(
                    key in latest and latest[key] != status.get(key) for key in ("pid", "started", "session", "epoch")):
                return {**result, "note": "The original observer stopped. Its replacement keeps its leases."}
        if not force:
            leases = {own: leases.get(own)}
        _release_unchanged(game, place, leases)
    else:
        result["error"] = "The stop request has no confirmation after 30 s. Check status before calling disconnect again."
    return result


# The File menu waits 90 s for a newer version. The other routes give their request 45 s at most.
SLOW_SAVE = sys.platform == "darwin"


def hands_over(game, place, action):
    """Whether a call past its limit leaves this action to a job. finish and change have a save inside their own work."""
    return action in ("open", "resolve_save", "close") or (
        action == "save" and SLOW_SAVE and mcp_jobs.callback() is None and not studio_lifecycle.owned(game, place))


def tool_studio(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "open")
    if a.keys() - TOOLS["studio"][2].keys():
        raise ToolError("Unsupported studio option. Check the studio tool schema.")
    if action == "wait":
        if (a.keys() - {"place", "action", "job_id", "wait"}
                or not isinstance(a.get("job_id"), str) or not a["job_id"].strip()):
            raise ToolError("studio wait requires job_id and accepts only place and wait with it")
        try:
            return mcp_jobs.wait(game.root, place, a.get("job_id"), a.get("wait", 15), CALLS)
        except mcp_jobs.Unknown:
            return recorded_job(game, place, a["job_id"], a.get("wait", 15))
    if "job_id" in a or "wait" in a:
        raise ToolError("job_id and wait require action=wait")
    if action != "saved" and a.keys() & {"paths", "targets", "version", "sha256"}:
        raise ToolError("paths, targets, version and sha256 only go with action=saved")
    if "notes" in a and (action != "save" or not isinstance(a["notes"], str)):
        raise ToolError("notes must be text and only go with action=save")
    if "reconnect" in a:
        if action != "close":
            raise ToolError("reconnect requires action=close and separate approval")
        flag(a, "reconnect")
    if "background" in a and action not in ("open", "close"):
        raise ToolError("background requires open or close")
    if action in ("open", "save", "resolve_save", "close"):
        refuse_during_edits(game, place)  # before anything closes the connection that the edits use
    background = flag(a, "background")
    call = CALLS.current()
    handover = call is not None and isinstance(game, Game) and hands_over(game, place, action)
    if background or handover:
        # Other places can still have an instance edit in flight on the shared proxy.
        with studio_turn(game):
            if CALLS.gave_up():
                raise ToolError("Studio request cancelled")
            game.close()
            if handover and not background:
                own = copy.copy(game)
    if background:
        config = game.config

        def task():
            with contextlib.closing(Game(game.root)) as fresh:
                if fresh.config != config:
                    raise ToolError("Workspace changed before Studio operation. Check status.")
                return tool_studio(fresh, {**a, "background": False})
        return mcp_jobs.start(game.root, place, action, task)
    if handover:
        def answered():
            with CALLS.lent(call), contextlib.closing(own), studio_operation(own, place, action):
                return studio_locked(own, a)
        return mcp_jobs.answer(game.root, place, action, answered, CALL_SECONDS, CALLS)
    if action in ("open", "save", "resolve_save", "close"):
        with studio_operation(game, place, action):
            return studio_locked(game, a)
    return studio_locked(game, a)


def studio_locked(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "open")
    if action in ("open", "save", "close") and isinstance(game, Game):
        game._studio_listing = game._studio_tools = None
    if action == "open":
        original = open_guard(game, place)
        opened = existing_studio(game, place, original)
        started = False
        if opened is None:
            started = game.ensure_bridge()
            owner = open_guard(game, place)
            if owner.ready:
                opened = {"state": "already_open", "place": place, "place_id": game.place_id(place), **owner.public()}
            elif owner != original or CALLS.gave_up():
                raise edit_owner.refusal(owner, ToolError, code="edit_owner_changed" if owner != original else "cancelled")
            else:
                opened = game.cli("studio-open", "--place", place)
        versions = mcp_health.newer_server(game) if started is True else None
        return {"observer": {"stopped": False, "note": "No disconnect requested."}, "studio": opened,
                **({"versions": versions} if versions else {}),
                "note": "Check status for a complete Edit inventory. Keep Play running "
                        "during edits and checks. Saving, closing and reconnecting each need separate user approval."}
    if action == "save":
        # One request. Whatever it answers, nothing here asks again.
        if CALLS.gave_up():
            raise ToolError("Save cancelled.")
        # Joined, or a note that starts with a dash is read as an option.
        saved = game.cli("studio-save", "--place", place, *([f"--notes={a['notes']}"] if a.get("notes") else []))
        return save_answer(game, place, saved)
    if action == "resolve_save":
        return unsaved_instance_edits(game, place, game.cli("studio-resolve-save", "--place", place))
    if action == "saved":
        if "targets" in a or any(a.get(field) is not None for field in ("paths", "version", "sha256")):
            return saved_proof(game, place, a)
        return unsaved_instance_edits(game, place, game.cli("studio-saved", "--place", place,
                                                            "--timeout", observer_save.LIST_SECONDS))
    if action == "close":
        reconnect = flag(a, "reconnect")
        closed = close_answer(game, place, game.cli("studio-close", "--place", place))
        if not reconnect:
            return closed
        if CALLS.gave_up() or not studio_closed(closed, place):
            return {"studio": closed, "reconnected": False,
                    "note": "Observer reconnect skipped. Check the close result and Studio session before connecting."}
        try:
            present = edit_owner.read(game, place)
            if not present.vacant:
                raise edit_owner.refusal(present, ToolError, code="studio_owns_edit",
                                         note="A new or unverified session is present.")
            result = tool_connect(game, {"place": place})
            connected = (result.get("connected", result.get("already_running")) is True
                         and result.get("connection") not in (edit_owner.PLUGIN, "studio-mcp"))
            return {"studio": closed, "reconnected": connected, **result}
        except ToolError as error:
            return {"studio": closed, "reconnected": False, "error": str(error)}
    raise ToolError("action must be open, save, resolve_save, saved, close or wait")


MAX_SAVED_PATHS = 32


def saved_proof(game, place, a):
    """Compare script bytes and explicit targets in one saved version. Read-only."""
    paths = a.get("paths")
    if "paths" not in a and "targets" in a:
        paths = []
    elif (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_SAVED_PATHS
            or not all(isinstance(path, str) and path for path in paths)):
        raise ToolError(f"action=saved compares 1 to {MAX_SAVED_PATHS} script files: give them in paths")
    if "targets" in a:
        from . import play_inputs, saved_content
        try:
            encoded = saved_content.validate_targets(a["targets"])
            if paths:
                paths = [p.as_posix() for p in play_inputs.script_paths(list(dict.fromkeys(paths)), place)]
        except ValueError as error:
            raise ToolError(str(error)) from None
    else:
        paths = list(dict.fromkeys(mcp_reads.scripts(game, {"place": place}, paths)[1]))
    arguments = ["studio-saved", "--place", place, *(f"--path={path}" for path in paths)]
    if "targets" in a:
        arguments.append("--targets=" + encoded)
    version, expected = a.get("version"), a.get("sha256")
    if version is not None:
        if type(version) is not int or not 1 <= version <= 2**53 - 1:
            raise ToolError("version must be the number of a saved version")
        arguments += ["--version", version]
    if expected is not None:
        if not isinstance(expected, str) or not re.fullmatch("[0-9a-fA-F]{64}", expected) or len(paths) != 1:
            raise ToolError("sha256 must be a full SHA-256 digest, for a single path")
        arguments.append(f"--sha256={expected}")
    result = game.cli(*arguments)
    rows = result.get("scripts") if isinstance(result, dict) else None
    if not isinstance(rows, list) or len(rows) != len(paths) or not all(isinstance(row, dict) for row in rows):
        raise ToolError("Incomplete saved-content answer, so nothing is proven. Check rbx_query and the Open Cloud key.")
    actual = result.get("version")
    if (result.get("place", place) != place or type(actual) is not int or actual < 1
            or [row.get("path") for row in rows] != paths
            or version is not None and actual != version
            or any(type(row.get("version", actual)) is not int or row.get("version", actual) != actual for row in rows)):
        raise ToolError("Saved-content path, place or version mismatch, so nothing is proven.")
    if "targets" in a:
        targets = result.get("targets")
        if (result.get("place") != place or result.get("read_only") is not True or actual > 2**53 - 1
                or result.keys() - {"ok", "read_only", "version", "place", "scripts", "targets", "scope", "newer_version"}
                or not isinstance(targets, list) or len(targets) != len(a["targets"])
                or any(not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != index
                       or row.keys() - {"index", "version", "contained", "reason"}
                       or "contained" not in row or type(row["contained"]) not in (bool, type(None))
                       or (row["contained"] is None) != ("reason" in row)
                       for index, row in enumerate(targets))
                or any(type(row.get("version")) is not int or row["version"] != actual for row in targets + rows)):
            raise ToolError("Incomplete or mismatched saved targets. No content proof.")
        result["ok"] = result.get("ok") is True and all(row.get("contained") is True for row in targets + rows)
        return result
    held = sum(row.get("contained") is True for row in rows)
    if result.get("ok") is not True or held != len(rows):
        differ = sum(row.get("contained") is False for row in rows)
        result["ok"] = False
        result["note"] = (f"Saved version {result.get('version')} is NOT proven to hold these files: {differ} differ "
                          f"from it (contained false) and {len(rows) - held - differ} could not be compared (contained "
                          "null, with a reason). Team Create saves by itself every few minutes: ask again later, and "
                          "do not report them as saved.")
    return result


# A saved version is dated by Roblox and an edit by this computer, and a push takes a moment to arrive.
SAVE_MARGIN_SECONDS = 60
LIVE_EDITS = {}  # (workspace root, place) -> time.time() of the last instance edit sent through this server


def instance_edit(game, place, saved):
    """The last instance edit sent through this server and whether a version saved `saved` seconds ago may lack
    it. None when there is no such edit or no saved time to compare it with."""
    edited = LIVE_EDITS.get((str(getattr(game, "root", "")), place))
    if edited is None or type(saved) not in (int, float):
        return None
    ago = max(0, round(time.time() - edited))
    return {"last_seconds_ago": ago, "pending_save": saved > ago - SAVE_MARGIN_SECONDS}


# What a save answer leaves to do. A lost answer never authorizes a second request.
SAVE_NEXT = {
    "unconfirmed": ("The save was asked once and its answer was lost, so Studio may have saved. Do not ask again: "
                    "studio action=resolve_save reads the saved versions and settles it. After it studio action=saved "
                    "with paths shows which files a version holds."),
    "waiting_for_autosave": ("Nothing was saved by this call. studio action=saved says when a saved version follows "
                             "the last script edit, and with paths it proves by hash that the version holds them."),
    "unverified": ("Nothing was saved by this call and nothing was compared, so do not report the place as saved. "
                   "studio action=saved with paths proves by hash which script files a saved version holds. "
                   "Instance edits are saved only by Studio's own save or by the Team Create autosave."),
}
SAVE_NEXT["not_saved"] = SAVE_NEXT["waiting_for_autosave"]
# The read that stands in for a save can answer saved without having saved anything.
FOLLOWS_NEXT = ("This call saved nothing: the version named already follows the last script edit sent from here. "
                "That shows neither an instance edit nor the content of a file: studio action=saved with paths "
                "proves script files by hash.")
# The saved query by what it compared. Only saved compared anything, and it compared times, not contents.
SAVED_NEXT = {
    "saved": ("Times only: with paths this action proves by hash which script files the version holds. No instance "
              "edit is shown by it."),
    "pending": ("Not saved yet. Ask again after the next Team Create autosave, or with approval to save call studio "
                "action=save, which asks Studio's own save tool once. Do not report the place as saved."),
    "unsettled": ("A script edit is still queued or unconfirmed in the place and safe_to_close does not count it: "
                  "settle it with wait_synced (or changes), then ask again."),
    "none": ("Nothing was compared: no script edit sent from here is on record, so safe_to_close does not show a "
             "saved place. With paths this action compares script files by hash; instance edits are on no record."),
}


def save_answer(game, place, result):
    """Tells a save that Studio made from the read of the saved version that stands in for one when Studio has
    no save tool. That read writes nothing, so none of its states says that this call saved."""
    if not isinstance(result, dict):
        return result
    state = result.get("state")
    if result.get("via") == observer_save.VIA:
        return observer_save.answer(place, result)
    # The File menu of macOS gives no receipt: any newer version, also one of an autosave, ends its wait as saved.
    if result.get("proof") == change.CLOUD_VERSION_PROOF or state == "saved" and (
            result.get("via") == "file_menu" or result.get("receipt_confirmed", True) is not True):
        result.update(receipt_confirmed=False, instance_edits_verified=False, safe_to_close=False, retryable=False)
        result["next"] = ("The save receipt is unconfirmed. Do not ask again"
                          + (". " if result.get("via") == "file_menu" else ": studio action=resolve_save settles it. ")
                          + "A later cloud version alone "
                          "cannot identify the writer or confirm notes, instance edits or script contents. "
                          "Use studio action=saved with paths and version to compare scripts by SHA-256.")
        edited = LIVE_EDITS.get((str(getattr(game, "root", "")), place))
        if edited is not None:
            result["instance_edits_from_this_server"] = {"last_seconds_ago": max(0, round(time.time() - edited))}
        return result
    if result.get("via") == "autosave":
        result["read_only"] = True
        if state == "saved":
            result["next"] = FOLLOWS_NEXT
    if isinstance(state, str) and state in SAVE_NEXT:
        result["next"] = SAVE_NEXT[state]
    # Only that read carries save_status.
    status = result.get("save_status")
    edit = instance_edit(game, place, status.get("saved_seconds_ago")) if isinstance(status, dict) else None
    if edit and edit["pending_save"]:
        result["instance_edits_from_this_server"] = edit
        result["note"] = (f"An instance edit sent through this server {edit['last_seconds_ago']} s ago is not "
                          "older than the latest saved version, so no saved version is shown to hold it and "
                          "this call saved nothing. " + str(result.get("note") or "")).rstrip()
    return result


def close_answer(game, place, closed):
    """A close compares script edits. Nothing in its answer shows an instance edit saved, so one sent through
    this server is named with the call that dates it against the saved version."""
    if isinstance(closed, dict) and isinstance(closed.get("save"), dict):
        saved = closed["save"]
        if saved.get("proof") == change.CLOUD_VERSION_PROOF:
            closed["save"] = save_answer(game, place, saved)
    edited = LIVE_EDITS.get((str(getattr(game, "root", "")), place))
    if edited is None or not isinstance(closed, dict) or closed.get("state") != "closed":
        return closed
    ago = max(0, round(time.time() - edited))
    closed["instance_edits_from_this_server"] = {"last_seconds_ago": ago}
    closed["next"] = (f"This answer shows nothing about the instance edit sent through this server {ago} s ago: "
                      "studio action=saved says whether a saved version follows it.")
    return closed


def unsaved_instance_edits(game, place, status):
    """The answer of the saved query. safe_to_close is a timing check of script edits sent by the bridge: next
    says what it compared, and this adds what this server knows of its own instance edits, which no other
    session can see."""
    if not isinstance(status, dict):
        return status
    edits = status.get("script_edits")
    if isinstance(edits, str) and edits in SAVED_NEXT:
        status["next"] = SAVED_NEXT[edits]
    saved = status.get("saved_seconds_ago")
    edit = instance_edit(game, place, saved)
    if edit is None:
        return status
    ago, pending = edit["last_seconds_ago"], edit["pending_save"]
    status["instance_edits_from_this_server"] = edit
    if pending:
        status["note"] = (f"An instance edit sent through this server {ago} s ago is not older than the latest saved "
                          f"version ({saved} s ago), so that version may not hold it: safe_to_close counts script "
                          "edits only. Wait for the next Team Create autosave and ask again. "
                          + str(status.get("note") or ""))
    return status


def studio_closed(result, place):
    if (not isinstance(result, dict) or result.get("place", place) != place or result.get("error")
            or result.get("state") not in ("closed", "not_open")):
        return False
    if "save" in result:
        saved = result["save"]
        if (not isinstance(saved, dict) or saved.get("state") not in ("saved", "nothing_new")
                or saved.get("receipt_confirmed", True) is not True or saved.get("safe_to_close", True) is not True
                or saved.get("via") == observer_save.VIA or saved.get("proof") == change.CLOUD_VERSION_PROOF):
            return False
    if "save_status" in result:
        status = result["save_status"]
        # safe_to_close is also true with an edit still queued or unconfirmed, and with none on record, where
        # only a save that Studio answered says anything.
        if not isinstance(status, dict) or status.get("safe_to_close") is not True:
            return False
        edits = status.get("script_edits")
        if edits in ("pending", "unsettled") or (edits == "none" and "save" not in result):
            return False
    return True


# --- source tools ---

def tool_search(game, a):
    if not re.search(r"\w", str(a.get("query") or "")):
        raise ToolError("search needs a query with at least one word (letters, digits or _), such as a function name. "
                        "For punctuation use your own search on studio/<place>/Files.")
    place, limit = game.place(a["place"]) if a.get("place") else None, int(a.get("limit", 8))
    if isinstance(a["query"], str) and hasattr(game, "state"):
        # The bridge follows the folders, so it opens only the files that changed.
        answer = mcp_bridge.search(game, a["query"], place, limit, bool(a.get("observed")), on_open=CALLS.on_give_up)
        if answer is not None:
            return answer
    arguments = ["search", "--limit", limit]
    if place:
        arguments += ["--place", place]
    if a.get("observed"):
        arguments.append("--observed")
    return game.cli(*arguments, "--", a["query"])


def owned_by_change(game, place, path):
    with edit_owner.PROBE:
        return change.locked(game, place, path)


def tool_change(game, a):
    return change.run(game, a, wait=wait_for_change, save=tool_studio, proof=saved_proof, cancelled=CALLS.gave_up)


def wait_for_change(game, a):
    return tool_wait_synced(game, a, owns_files=True)


def tool_read_script(game, a):
    if "paths" in a:
        return mcp_reads.batch(game, a)
    place, [path] = mcp_reads.scripts(game, a, [a.get("path")])
    return game.cli("read", "--place", place, "--path", path,
                    "--start", int(a.get("start", 1)), "--lines", int(a.get("lines", 80)))


STALE_INVENTORY_NOTE = ("The place is not being observed now, so these entries compare the files with the last source "
                        "seen (age_seconds ago, as does the studio/<place>/Source mirror) and studio_changed is "
                        "unknown. Nothing here proves a file in sync: status says what is connected.")


UPDATING_NOTE = ("The list of scripts of the place is still arriving (updating counts them), so this is only the part received "
                 "so far and nothing here is complete or proven in sync. Call again in a few seconds.")


def inventory_note(inventory):
    return UPDATING_NOTE if "updating" in inventory else STALE_INVENTORY_NOTE


UNDATED_NOTE = ("The answer about this place is incomplete (it does not date its inventory, or does not list the files "
                "that differ), so it proves no file in sync. Call status and, if it warns about versions, update.")


def differing_files(reply):
    """The files a changes answer lists, by path. None when it holds no whole list: an answer cut short must
    not read as a place where nothing differs."""
    rows = reply.get("changes") if isinstance(reply, dict) else None
    if not isinstance(rows, list) or not all(
            isinstance(row, dict) and isinstance(row.get("path"), str) and row["path"] for row in rows):
        return None
    return {row["path"]: row for row in rows}


WHOLE_CHANGES = 50
CHANGES_PAGE = 200


def tool_changes(game, a):
    reply = game.cli("changes", "--place", game.place(a.get("place")))
    if differing_files(reply) is None:
        raise ToolError("Incomplete answer about the files that differ from the place, so nothing is known in sync. "
                        "Call status and, if it warns about versions, update.")
    inventory = reply.get("inventory")
    listed = changes_page(reply["changes"], int(a.get("offset") or 0))
    if not isinstance(inventory, dict):
        return {**listed, "note": UNDATED_NOTE}
    result = {"inventory": inventory, **listed}
    if endings := reply.get("line_endings_only"):  # no change, and nothing to send
        result["line_endings_only"] = endings
    if reply.get("outbound_paused"):
        result["outbound_paused"] = True
    if inventory.get("state") != "current":
        result["note"] = inventory_note(inventory)
    return result


def changes_page(rows, offset):
    """A short list whole. A long one, such as after a formatter ran, by pages and without the hashes."""
    if len(rows) <= WHOLE_CHANGES and not offset:
        return {"changes": rows}
    page = [{key: row[key] for key in ("path", "state", "studio_changed", "line_endings_only")
             if row.get(key) not in (None, False, "unknown")} for row in rows[max(0, offset):][:CHANGES_PAGE]]
    result = {"total": len(rows), "by_state": dict(collections.Counter(str(row.get("state")) for row in rows)), "changes": page}
    if max(0, offset) + len(page) < len(rows):
        result["next_offset"] = max(0, offset) + len(page)
    return result


def with_next(result):
    """Rewords a hint or next step that the core gives as a CLI command into the call of this server."""
    if isinstance(result, dict):
        call = mcp_call(result.get("hint")) or mcp_call(result.get("next"))
        if call:
            result["next"] = call
    return result


def create_scripts(game, a):
    from . import new_scripts
    many = a.get("paths") or []
    if not isinstance(many, list):
        raise ToolError("paths must be a list of file paths")
    if flag(a, "force"):
        raise ToolError("create never replaces a script, so force does not go with it. Nothing was sent.")
    place, paths = mcp_reads.scripts(game, a, ([a["path"]] if a.get("path") else []) + many)
    for path in paths:
        if owned_by_change(game, place, path):
            raise ToolError(f"A change owns {path}. Nothing was sent. Inspect history after it finishes.")
    return new_scripts.run(sys.modules[__name__], game, place, list(dict.fromkeys(paths)),
                           wait=a.get("wait", new_scripts.WAIT_SECONDS))


def tool_apply(game, a):
    if flag(a, "create"):
        return create_scripts(game, a)
    if a.get("paths"):
        raise ToolError("paths goes with create=true, for files whose script is not in the place yet. Saved edits of "
                        "scripts that are there go by themselves: wait_synced takes them all in paths. Nothing was sent.")
    place, [path] = mcp_reads.scripts(game, a, [a.get("path")])
    if owned_by_change(game, place, path):
        raise ToolError("A change owns this file. Inspect history after it finishes.")
    arguments = ["apply", "--place", place, "--path", path, "--wait", float(a.get("wait", 30))]
    if a.get("force"):
        require_confirm(a, "force overwrites a script that changed in the place since your edit began.")
        arguments.append("--force")
    result = with_next(game.cli(*arguments))
    if isinstance(result, dict) and result.get("state") == "waiting_for_editor":
        result.setdefault("note", EDITOR_NOTE.format(next="It is sent by itself once an editor opens the place."))
    if isinstance(result, dict) and result.get("state") == "applied" and not (
            result.get("observed") and result.get("source_matches_requested")):
        result["confirmed"] = False
        result["note"] = ("Studio answered the write, but the place has not been observed holding this source, so it "
                          "is not confirmed. Read the operation (history operation=id) before reporting it applied, "
                          "and do not apply again meanwhile.")
    return result


def tool_hold(game, a):
    action = a.get("action")
    if action not in ("checkout", "release", "rebase", "resume"):
        raise ToolError("action must be checkout, release, rebase or resume")
    place, [path] = mcp_reads.scripts(game, a, [a.get("path")])
    if owned_by_change(game, place, path):
        raise ToolError("A change owns this file. Inspect history after it finishes.")
    arguments = [action, "--place", place, "--path", path]
    if a.get("keep"):
        if action != "rebase" or a["keep"] not in ("local", "studio"):
            raise ToolError("keep (local or studio) only goes with action=rebase")
        arguments += ["--keep", a["keep"]]
    from .bridge import WorkspaceUnavailable
    try:
        result = with_next(game.cli(*arguments))
        if isinstance(result, dict) and result.get("action") == "conflict":
            result["next"] = (f'Nothing was changed. file holds the base, local and studio versions: compare them, '
                              f'then hold action=rebase path="{path}" keep=local (and apply) or keep=studio. Each keeps '
                              "one whole version and the other stays in history.")
        return result
    except WorkspaceUnavailable as error:
        if error.details.get("code") != "bridge_not_ready":
            raise ToolError(str(error)) from error
        # The guard stays: a hold is taken against the place as it is now, which nobody can read while it is offline.
        unheld = ""
        if action == "checkout":
            unheld = (" An edit saved meanwhile is not held: it is sent once the sync is back. pause_sync paused=true "
                      "keeps this place's edits unsent and works offline.")
        raise ToolError(f"{error}. {action} needs the place connected and ready, so nothing was held or changed."
                        f"{unheld} status says what is connected and what to call; repeat {action} after that.") from error


MAX_OFFLINE_WAIT_SECONDS = 120


def offline_wait_seconds(a):
    value = a.get("offline_wait", 0)
    if type(value) not in (int, float) or not 0 <= value <= MAX_OFFLINE_WAIT_SECONDS:
        raise ToolError(f"offline_wait must be a number of seconds from 0 to {MAX_OFFLINE_WAIT_SECONDS}")
    return float(value)


SHOWN_WAITS = 200  # a longer list is answered with counts and the files that need attention
SHOWN_LATE = 50
DETAILS_SIZE = 40_000  # characters of rows in one answer


def tool_wait_synced(game, a, *, owns_files=False, rows_only=False):
    """rows_only: every row and nothing about the rest of the place, for another tool of this server."""
    offline_wait_seconds(a)
    asked = 60.0 if a.get("timeout") is None else float(a["timeout"])
    a = {**a, "timeout": asked if owns_files else call_seconds(asked), "rest": {}, "rows_only": rows_only}
    many = a.get("paths")
    if many is not None and not isinstance(many, list):
        raise ToolError("paths must be a list of file paths")
    if len(many or ()) > mcp_bridge.MAX_WAIT_PATHS:
        raise ToolError(f"paths takes up to {mcp_bridge.MAX_WAIT_PATHS} files in one call, and this list has {len(many)}. "
                        "Nothing was checked. verify_sync compares the whole place.")
    place, paths = mcp_reads.scripts(game, a, ([a["path"]] if a.get("path") else []) + (many or []))
    paths = list(dict.fromkeys(paths))
    if not paths:  # no path given means every file the bridge lists as differing
        reply = game.cli("changes", "--place", place)
        listed = differing_files(reply)
        many = paths = sorted(listed or ())
        if not paths:
            return {**nothing_listed(game, place, reply, listed is not None),
                    **(mcp_bridge.unknown_rest("not_compared") if isinstance(game, Game) else {})}
    if not owns_files:
        for path in paths:
            if owned_by_change(game, place, path):
                raise ToolError(f"Another change owns {path}. Wait for it to finish before checking sync.")
    syntax = None
    if a.get("check_syntax"):
        arguments = ["syntax", "--place", place, "--limit", 50]
        for path in paths:
            arguments += ["--path", path]
        try:
            syntax = game.cli(*arguments)
            if flag(a, "details"):
                broken = {error["path"]: error for error in syntax.get("errors") or ()}
                a["compiled"] = lambda path: ("error" if path in broken else None if syntax.get("truncated") else "ok")
        except (ToolError, RuntimeError, ValueError, OSError) as error:  # optional, must not block the sync wait
            syntax = {"ok": None, "error": str(error)}
    began = time.monotonic()
    results, waited, inventory = wait_synced(game, a, place, paths)
    held = {row["path"] for row in observer_save.held_files(game, place, limit=-1)}
    for item in results:
        if item["state"] == "in_sync" and item["path"] in held:
            item.update(held=True, note=HELD_EQUAL_NOTE)
    # The older way counts in tenths of a second, so its wait can end a little early.
    cut = a["timeout"] < asked and time.monotonic() - began >= a["timeout"] - 1
    if many is None:
        result = results[0]
        if inventory is not None:
            result["inventory"] = inventory
    else:
        # Every file has to be proven by itself, so no file at all is never all_synced.
        result = {"files": results,
                  "all_synced": bool(results) and all(item["state"] in ("in_sync", "applied") for item in results)}
        if len(results) > SHOWN_WAITS:
            result.update(count=len(results), by_state=dict(collections.Counter(item["state"] for item in results)))
        if inventory is not None:
            result["inventory"] = inventory
        for state in ("offline", "busy"):
            if any(item["state"] == state for item in results):
                result[state] = True
        if any(item["state"] == "waiting_for_editor" for item in results):
            result["offline"] = True
        notes = {}
        for item in results:
            if item.get("note"):
                notes.setdefault(item["note"], []).append(item)
        if notes:
            result["note"] = " | ".join(sorted(notes))
        if len(results) > REPEATED_NOTES and notes:
            # One line for many files: the text is said once above, under the state it belongs to.
            if len(notes) > 1:
                result["note"] = " | ".join(sorted(f"{'/'.join(sorted({item['state'] for item in items}))}: {note}"
                                                   for note, items in notes.items()))
            for items in notes.values():
                if len(items) > 1:
                    for item in items:
                        del item["note"]
        if not rows_only:
            result.update(shown_rows(results, flag(a, "details"), int(a.get("offset") or 0)))
    if waited is not None:
        result["waited_seconds"] = waited
    result.update(a["rest"])
    if cut and any(item["state"] == "pending" and item.get("sync") not in ("held", "blocked", "package") for item in results):
        result["continues"] = (f"One call waits at most {CALL_SECONDS} s. The sync goes on by itself: call wait_synced "
                               "again with the same paths.")
    if syntax is not None:
        result["syntax"] = {key: syntax[key] for key in ("ok", "errors", "error") if key in syntax}
        if syntax.get("ok") is False:
            result.pop("done", None)
            # Keep the sync note: a file that does not compile may also still be pending.
            result["note"] = " | ".join(filter(None, ("The file does not compile (loadstring would return nil): fix the "
                                                      "syntax error and save again", result.get("note"))))
    return result


REPEATED_NOTES = 8  # files in one answer


def shown_rows(rows, details, offset):
    """With details, the rows from `offset` that fit one answer. Without, a long list keeps only those to look at."""
    if details:
        page, size = [], 0
        for row in rows[max(0, offset):]:
            size += len(compact_json(row))
            if page and size > DETAILS_SIZE:
                return {"files": page, "next_offset": max(0, offset) + len(page)}
            page.append(row)
        return {"files": page}
    if len(rows) <= SHOWN_WAITS:
        return {}
    # One that needs a decision must not hide behind those on their way.
    late = sorted((row for row in rows if row["state"] not in ("in_sync", "applied") or row.get("held")),
                  key=lambda row: (row["state"] in ("in_sync", "applied"), row["state"] == "pending"))
    return {"files": late[:SHOWN_LATE], **({"files_omitted": len(late) - SHOWN_LATE} if len(late) > SHOWN_LATE else {})}


# What a save alone never sends, by the state the bridge gives the file. Each is final while the place is observed.
UNSENT_FILES = {
    "local_only": ("This file is not in the place: saving a file never creates a script. When the user wants it there, "
                   "apply with create=true and every new file in paths creates them. Do not report it as synced."),
    "unbased": ("This file differs from the script in the place and has no recorded base, so it is never sent. hold "
                "action=rebase with keep=local (then apply) or keep=studio binds it. Do not report it as synced."),
    "deleted_in_studio": ("The script no longer exists in the place and this file has no edit of its own, so nothing "
                          "is sent. Recreate the script explicitly (apply with create=true) or delete the file."),
    "place_ahead": ("The place holds another version of this script and this file has no edit of its own, so nothing "
                    "is sent. The bridge takes the place's version by itself unless the file is held or the script "
                    "was replaced: hold action=rebase settles it. Do not report it as synced."),
    "unknown": ("No inventory of this place was ever received, so this file cannot be compared with it and nothing "
                "is sent. status says what is connected: call wait_synced again once the place is observed."),
}
# Goes before a file's state when the inventory that gave it is not current.
LAST_SEEN_NOTE = ("The place is not observed now (inventory {state}, {age}), so this is what the bridge last saw of it "
                  "and may be out of date: call status, then wait_synced again once the place is observed. ")
NOT_FOUND_NOTE = ("There is no file at this path under Files/ and nothing waits to be sent for it: check the path. "
                  "Nothing was synced.")
UNVERIFIED_NOTE = ("The bridge lists no difference for this path, but the place is not being observed now "
                   "(inventory {state}, {age}), so it is not proven in sync. status says what is connected.")
UNPROVEN_NOTE = ("The bridge lists no difference for this path, but its copy of the place (studio/<place>/Source) was "
                 "not seen holding the text of this file, so it is not proven in sync. Only .luau files under Files/ "
                 "are scripts of the place: check the path, then verify_sync.")
NOTHING_LISTED_NOTE = ("No script file under Files/ is listed as differing from the place, which is observed now. "
                       "That names no file that was compared, so it is not all_synced: pass the files you saved in "
                       "paths and each is proven by its own text.")
BUSY_NOTE = ("The local index was busy (database is locked) while another process wrote to it, so the place could not "
             "be read and nothing is proven. wait_synced only reads: call it again after retry_after seconds, and do "
             "not save or apply again meanwhile.")
EDITOR_NOTE = ("The file is saved here and no editor has the place open, so it is not in the place yet. {next} Do not "
               "report it as synced and do not repeat the save.")
HELD_NOTE = "A checkout holds this file, so it is not sent. hold action=release or apply sends it when it is ready."
HELD_EQUAL_NOTE = ("A checkout holds this file, which equals the place. Its next edit stays here, and Team Create saves "
                   "are refused, until hold action=release or apply ends the hold.")
UNCERTAIN_NOTE = ("This edit was sent and Studio's answer is unknown. It is never sent again by itself. Compare the script "
                  "in the place with the file before anything else.")
# The bridge looks at a saved file again after its debounce (1.5 s by default). Before that an older block can
# remain, and its copy of the place can be one write ahead of the list of changes.
SETTLE_SECONDS = 3


def place_files(game, place):
    """The place's Files folder, or None for a caller that has no workspace folder."""
    root = getattr(game, "root", None)
    return Path(root, "studio", place, "Files") if isinstance(root, (str, Path)) and str(root) else None


def without_workspace(game, place):
    """Whether the caller is no workspace on disk, such as a stub. Only such a caller is answered from a list
    that does not date its inventory: a workspace always dates it, so there an undated answer proves nothing."""
    files = place_files(game, place)
    return not isinstance(game, Game) and (files is None or not files.is_dir())


def nothing_listed(game, place, reply, whole):
    """The answer when no path was given and the bridge lists no file. An empty list is never all_synced."""
    inventory = reply.get("inventory") if whole else None
    if not isinstance(inventory, dict):
        if whole and without_workspace(game, place):
            return {"files": [], "all_synced": True}
        return {"files": [], "all_synced": False, "note": UNDATED_NOTE}
    if inventory.get("state") != "current":
        # No file differs from the last source seen, which is not the place as it is now.
        return {"files": [], "all_synced": False, "inventory": inventory, "note": inventory_note(inventory)}
    return {"files": [], "all_synced": False, "nothing_pending": True, "inventory": inventory,
            "note": NOTHING_LISTED_NOTE}


def inventory_age(inventory):
    age = inventory.get("age_seconds")
    return f"{age:g} s old" if type(age) in (int, float) else "never received"


def unsent_file(path, change, issue, inventory):
    """The answer for a file in a state that no save sends. Under an inventory that is not current it is what
    the bridge last saw, and says so."""
    seen = ""
    if inventory.get("state") != "current" and change != "unknown":
        seen = LAST_SEEN_NOTE.format(state=inventory.get("state"), age=inventory_age(inventory))
    result = {"path": path, "state": change, "note": seen + UNSENT_FILES[change]}
    if issue:
        if issue.get("detail"):
            result["detail"] = issue["detail"]
        call = mcp_call(issue.get("hint"))
        if call:
            result["next"] = call
    return result


def place_file(folder, path):
    """The file a path names inside a folder of the place, as the bridge resolves it. None when it names none
    there: a path that leaves the folder, an absolute one, a name the bridge refuses."""
    from .bridge import inside
    try:
        return inside(folder, path)
    except (ValueError, OSError, RuntimeError):
        return None


def file_stamp(file):
    if file is None:
        return None
    try:
        info = file.lstat()  # the bridge sends no link either
    except OSError:
        return None
    from .bridge_files import seen_file
    return seen_file(info) if stat.S_ISREG(info.st_mode) else None


def proven_in_sync(files, path, before, inventory):
    """The answer for a path the bridge lists no difference for, in a place it observes now. That absence
    proves nothing by itself, since the path may be no script of the place: in_sync needs the bridge's copy
    of the place (Source/) to hold the text of the file. None when it does not, or when the file changed
    while it was compared, so that the next round compares again."""
    if before is None:
        return {"path": path, "state": "not_found", "note": NOT_FOUND_NOTE}
    from .bridge import digest, read_text, same_code
    file, copy = place_file(files, path), place_file(files.parent / "Source", path)
    if file is None or copy is None:
        return None
    try:
        local, observed = read_text(file), read_text(copy)
    except (OSError, UnicodeError):
        return None
    if local is None or not same_code(local, observed) or file_stamp(file) != before:
        return None
    return {"path": path, "state": "in_sync", "inventory_age_seconds": inventory.get("age_seconds"),
            "sha256": digest(local), **({"line_endings_only": True} if local != observed else {})}


def blocked_file(path, issue, operation):
    result = {"path": path, "state": "blocked", "detail": issue.get("detail"), "operation": operation,
              "note": "This file is blocked and is not sent until someone settles it. Do not report it as synced."}
    call = mcp_call(issue.get("hint"))
    if call:
        result["next"] = call
    return result


def settling_call(place, path, issue, info):
    """What ends the block of this file, from the status of the place, or None when only the detail tells."""
    target = f' path="{path}" place="{place}"'
    if "local_sha256" in issue and issue["studio_sha256"] is None:
        return (f'apply create=true paths=["{path}"] place="{place}" makes the script again. If it was deleted on purpose, '
                "delete the file instead.")
    if "local_sha256" in issue and issue["local_sha256"] is None:
        return (f"hold action=rebase{target} keep=studio brings the file back. Deleting the script too is delete_instance, "
                "when the user wants that.")
    if call := mcp_call(issue.get("hint")):
        return call
    if info.get("outbound_paused") or info.get("restart_required"):
        return sync_advice(info, [])
    return f"apply{target}" if info.get("auto_sync") is False and not issue else None


def name_settling_calls(game, place, rows):
    """/wait only says why a file is blocked. status also knows the call that settles it."""
    blocked = [row for row in rows if row["state"] == "blocked"]
    if not blocked:
        return
    info = {}
    with contextlib.suppress(ToolError, RuntimeError, ValueError, OSError, sqlite3.Error):
        info = game.cli("status", "--place", place).get(place) or {}
    issues = {issue.get("path"): issue for issue in info.get("sync_issues") or []}
    for row in blocked:
        if info and (call := settling_call(place, row["path"], issues.get(row["path"]) or {}, info)):
            row["next"] = call


def edit_left(game, operation, *, answering):
    """Whether this edit left and its result is unknown. One on its way counts when no editor in Edit can answer."""
    state = None
    with contextlib.suppress(ToolError, RuntimeError, ValueError, OSError):
        state = game.cli("operation", operation).get("state")
    return state == "uncertain" or state == "delivered" and not answering


def waited_file(game, place, item, playing, timeout, *, ready=True):
    """One file of the bridge's /wait answer, in the words that wait_synced has always used. ready: an editor in Edit
    has the place."""
    path, state, operation = item["path"], item["state"], item.get("operation_id")
    detail = item.get("detail") or None
    if state == "synced":
        if item.get("confirmed") is True:
            return {"path": path, "state": "in_sync", "sha256": item.get("local_sha256"),
                    **({"line_endings_only": True} if item.get("line_endings_only") else {})}
        return {"path": path, "state": "unverified", "note": UNPROVEN_NOTE}
    if state in UNSENT_FILES:
        return unsent_file(path, state, None, {"state": "current"})
    if state == "missing":
        return {"path": path, "state": "not_found", "note": NOT_FOUND_NOTE}
    if operation and edit_left(game, operation,
                               answering=ready and not playing and state != "waiting_for_editor"):
        return {"path": path, "state": "uncertain", "operation": operation, "note": UNCERTAIN_NOTE,
                "next": f'history operation="{operation}"'}
    if state == "waiting_for_editor":
        kept = ("It is sent by itself once an editor opens the place." if game.config.get("auto_sync", False) else
                "Automatic sync is off: apply keeps it for the next editor.")
        return {"path": path, "state": state, "detail": detail, "operation": operation,
                "note": EDITOR_NOTE.format(next=kept)}
    if state in ("blocked", "package"):
        return blocked_file(path, {"detail": detail}, operation)
    result = {"path": path, "state": "pending", "operation": operation, "detail": detail}
    if state == "held":
        return {**result, "sync": "held", "note": HELD_NOTE}
    if playing:
        return {**result, "blocked_by": "play",
                "note": "The place is in Play. The edit is sent once it is back in Edit: report it as pending instead "
                        "of polling, and keep Play running."}
    return {**result, "note": f"Not confirmed within {timeout:g} s; call wait_synced again later (status shows why)"}


MOVING = "The place kept changing while the parts of this list were compared, so they were never seen in sync together"


def file_details(item, compiled):
    """What the bridge knows of one file beyond its state."""
    parent = item["path"].rpartition("/")[0]
    known = {"class": item.get("class"), "parent": parent, "sha256": item.get("local_sha256"),
             "place_sha256": item.get("studio_sha256") if item.get("studio_sha256") != item.get("local_sha256") else None,
             "syntax": compiled(item["path"]) if compiled else None}
    return {key: value for key, value in known.items() if value}


def wait_synced(game, a, place, paths):
    """The bridge's own wait when it has one, else polling. Both answer in the same words. a["rest"], when the caller
    gives one, takes what the bridge says about the place and the time."""
    grace = offline_wait_seconds(a)
    if isinstance(game, Game):
        timeout = float(a.get("timeout", 60))
        if mcp_bridge.just_started(game):
            grace = max(grace, mcp_bridge.JUST_STARTED_SECONDS)
        started = time.monotonic()
        details, asks_rest = bool(a.get("details")), "rest" in a and not a.get("rows_only")
        answered = mcp_bridge.wait(game, place, paths, timeout=timeout, grace=grace, pauses=backoff(1.0), calls=CALLS,
                                   others=asks_rest, details=details)
        waited = round(time.monotonic() - started, 1)
        if answered is not None:
            answer, trusted = answered
            playing = mcp_bridge.in_play(answer)
            files = answer["files"]
            if not trusted:  # the editor changed hands, so what it confirmed no longer counts
                moved = {"detail": MOVING} if answer.get("moving") else {}
                files = [{**item, "state": "waiting", "confirmed": False, **moved} if item["state"] == "synced" else item
                         for item in files]
            ready = answer.get("state") == "ready"
            if "rest" in a:
                a["rest"].update(told_with(answer, trusted, waited, details, asks_rest))
            rows = [waited_file(game, place, item, playing, timeout, ready=ready) for item in files]
            name_settling_calls(game, place, rows)
            if details:
                for row, item in zip(rows, files):
                    row.update(file_details(item, a.get("compiled")))
            return rows, waited or None, None
        a = {**a, "timeout": max(0.0, timeout - waited)}
        if asks_rest:
            a["rest"].update(mcp_bridge.unknown_rest("not_told" if edit_owner.read(game, place).ready else "not_observed"))
    return poll_synced(game, a, place, paths, grace)


def told_with(answer, trusted, waited, details, asks_rest):
    """What a wait says besides its files."""
    inventory, said = answer.get("inventory") or {}, {}
    if asks_rest:
        said.update(mcp_bridge.rest_of_place(answer, trusted))
        if said["place_in_sync"] and "list_changed_seconds_ago" in inventory:
            said["list_changed_seconds_ago"] = inventory["list_changed_seconds_ago"]
    if "updating" in inventory:
        said["updating"] = inventory["updating"]
    if (details or "updating" in inventory) and "revision" in inventory:
        said["revision"] = inventory["revision"]
    spent = {phase: passed for phase, passed in (answer.get("spent_ms") or {}).items() if passed}
    if waited and spent:
        said["spent_ms"] = spent
    return said


def poll_synced(game, a, place, paths, grace):
    """One changes poll per round covers every path. Rounds back off from 0.1 s to 1 s and are never closer than a
    round takes, so a large place is not hammered. Only an edit on its way is waited for: a file in a state that
    no save sends is answered as soon as nothing newer can be learned about it. Every read here is repeated
    freely, since none changes anything. Returns (results, seconds waited or None if the first round did, the
    inventory the last poll gave or None)."""
    timeout = float(a.get("timeout", 60))
    started = time.monotonic()
    deadline = started + timeout
    delays = backoff(1.0)
    paused = False
    operations = {}
    in_flight = set()  # paths with a write of their current text that the place was not yet seen holding
    results = {}
    previous = None
    files = place_files(game, place)
    readable = files is not None and files.is_dir()
    bare = without_workspace(game, place)
    # grace: seconds an offline sync may last before this call gives up on it. 0 answers at once.
    offline = offline_since = busy = None
    bridge_checked = riding = playing = False
    listed, pending, issues, inventory, current, whole = {}, {}, {}, None, False, False
    try:
        sync = game.cli("status", "--place", place).get(place, {})
    except Exception as error:
        if not busy_fields(error):
            raise
        sync = {}  # the answer about the changes carries the same status

    def unsent(path):
        """The answer for a file the bridge lists in a state that no save sends, or None."""
        change = listed.get(path, {}).get("state")
        if not inventory or change not in UNSENT_FILES or path in in_flight:
            return None
        return unsent_file(path, change, issues.get(path), inventory)

    while True:  # one last round at the deadline, so a confirmation just before it still counts
        polled = time.monotonic()
        generation = edit_owner.read(game, place) if isinstance(game, Game) else None
        if previous != generation:
            results.clear()
            operations.clear()
            in_flight.clear()
            bridge_checked = False
            previous = generation
        settled = polled - started >= SETTLE_SECONDS
        stamps = {path: file_stamp(place_file(files, path)) for path in paths if path not in results} if files else {}
        busy = None
        try:
            changes = game.cli("changes", "--place", place)
            rows = differing_files(changes)
            # Only a whole answer that dates its inventory can prove a file in sync or tell a new file from an edit.
            whole, listed = rows is not None, rows or {}
            pending = {path: change.get("local_hash") for path, change in listed.items()}
            inventory = None
            if whole:
                sync = (changes.get("status") or {}).get(place) or sync
                inventory = changes["inventory"] if isinstance(changes.get("inventory"), dict) else None
            current = inventory is not None and inventory.get("state") == "current"
            # An issue about an equal source blocks nothing, unless that source is now under another instance.
            issues = {issue.get("path"): issue for issue in sync.get("sync_issues") or []
                      if isinstance(issue, dict) and (issue.get("direction") != "same_source"
                                                      or issue.get("identity_changed") is True)} if inventory else {}
            for path in [path for path in paths if path not in results]:
                in_flight.discard(path)
                change = listed.get(path, {}).get("state")
                if current and change != "place_ahead" and change in UNSENT_FILES:
                    results[path] = unsent(path)
                    continue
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
                    else:
                        # A core that does not say whether the write was observed is read as before. One that
                        # does has to have seen the place holding, under the same session and instance, the
                        # text this file has now, which an answer cut short cannot tell.
                        landed = whole and (generation is None or current and generation.ready) and ("observed" not in operation or (
                            operation["observed"] and operation.get("source_matches_requested")
                            and (path not in pending or (requested and pending[path] == requested))))
                        if operation.get("state") != "applied" or landed:
                            if operation.get("state") in TERMINAL_OPERATION_STATES:
                                results[path] = {"path": path, "state": operation.get("state"),
                                                 "result": operation.get("result"),
                                                 "local_matches_place": whole and path not in pending}
                            else:
                                in_flight.add(path)
                            continue
                        # Studio answered that write. Until the place is seen holding it, only the inventory
                        # below can prove the file in sync.
                        if not operation.get("observed"):
                            in_flight.add(path)
                if current and change == "place_ahead" and path not in in_flight:
                    results[path] = unsent(path)
                elif path in pending:
                    if path in issues and path not in in_flight and settled:
                        results[path] = blocked_file(path, issues[path], None)
                elif inventory is None:
                    # Such an answer proves nothing for a workspace on disk.
                    if bare and whole and path not in operations:
                        results[path] = {"path": path, "state": "in_sync"}
                    elif readable and stamps.get(path) is None:
                        results[path] = {"path": path, "state": "not_found", "note": NOT_FOUND_NOTE}
                    else:
                        results[path] = {"path": path, "state": "unverified", "note": UNDATED_NOTE}
                elif current:
                    proof = None
                    if path not in issues and files:
                        proof = proven_in_sync(files, path, stamps.get(path), inventory)
                    if proof:
                        results[path] = proof
                    elif settled:
                        # An equal text under another instance stays blocked until a rebase binds it.
                        results[path] = (blocked_file(path, issues[path], None) if path in issues else
                                         {"path": path, "state": "unverified", "note": UNPROVEN_NOTE})
        except Exception as error:
            # A locked index ends this round only: nothing was written, and the next round reads again.
            busy = busy_fields(error)
            if not busy:
                raise
        if generation is not None:
            changed_owner = generation != edit_owner.read(game, place)
            if changed_owner:
                results.clear()
                operations.clear()
                in_flight.clear()
                inventory, current, sync = None, False, {"state": "refreshing"}
                issues, pending, listed = {}, {}, {}
                bridge_checked = False
            elif not generation.ready or not current:
                for path in list(results):
                    if results[path]["state"] in ("in_sync", "applied"):
                        del results[path]
                if current and not generation.ready:
                    inventory = {**inventory, "state": generation.state}
                    current = False
                    state = generation.state if generation.state in ("play", "refreshing") else "offline"
                    lacks = generation.lacks()
                    sync = {"state": state, "reason": f"{lacks['reason']} [{lacks['code']}]"}
        # Nothing is sent during Play, so make one pass instead of waiting out the timeout.
        playing = mcp_bridge.in_play(sync)
        offline = None
        if not busy and len(results) < len(paths) and not playing:
            # Without a running bridge and a live sync nothing is delivered. Say so rather than wait out the timeout.
            if sync.get("state") == "offline":
                offline = f"The sync is offline ({sync.get('reason')})"
                if offline_since is None:
                    offline_since = polled
            else:
                offline_since = None
            if (offline is None or grace) and not bridge_checked:
                bridge_checked = True
                if not game.bridge_alive():
                    # Only the bridge ends an offline sync, so without it there is nothing to wait for.
                    offline, grace = "The sync bridge is not running", 0.0
        riding = offline is not None and grace > 0 and time.monotonic() - offline_since < grace
        if (inventory and not current and not busy and not riding
                and (playing or sync.get("state") != "refreshing")):
            # No newer inventory is on its way, so what the bridge last saw is all there is to say of these files.
            for path in paths:
                if path not in results and unsent(path):
                    results[path] = unsent(path)
        if ((offline and not riding) or playing or len(results) == len(paths) or time.monotonic() >= deadline
                or CALLS.gave_up()):
            break
        pause(delays, deadline, time.monotonic() - polled)
        paused = True
    if busy:
        for path in paths:
            results.setdefault(path, {"path": path, **busy, "operation": operations.get(path), "note": BUSY_NOTE})
    if inventory:
        unproven = UNPROVEN_NOTE
        if not current:
            unproven = UNVERIFIED_NOTE.format(state=inventory.get("state"), age=inventory_age(inventory))
        for path in paths:
            if path in results:
                continue
            if unsent(path):
                results[path] = unsent(path)
            elif path not in pending and path not in operations:
                if path in issues:
                    results[path] = blocked_file(path, issues[path], None)
                elif readable and stamps.get(path) is None:
                    results[path] = {"path": path, "state": "not_found", "note": NOT_FOUND_NOTE}
                else:
                    results[path] = {"path": path, "state": "unverified", "note": unproven}
    if offline:
        if grace:
            tried = f" It stayed offline for {min(grace, timeout):g} s (offline_wait)."
        elif "bridge is not running" in offline:
            tried = ""
        else:
            tried = (" If status shows the observer live, the gap can be short: offline_wait (seconds, at most "
                     f"{MAX_OFFLINE_WAIT_SECONDS}) keeps this call waiting for the sync to come back.")
        for path in paths:
            results.setdefault(path, {"path": path, "state": "offline", "operation": operations.get(path),
                                      "note": f"{offline}: the file is saved locally but NOT in the place. Call status "
                                              f"and connect (or open Studio); do not report it as synced.{tried}"})
    if len(results) < len(paths):
        note = f"Not confirmed within {timeout:g} s; call wait_synced again later (status shows why)"
        blocked = {}
        if sync.get("state") not in (None, "ready"):
            note = (f"The place is {sync.get('state')}: {sync.get('reason')}. The edit is sent once it is back in "
                    "Edit mode and ready; report it as pending instead of polling")
            blocked = {"blocked_by": "play" if playing else sync.get("state")}
        reasons = None
        for path in paths:
            if path in results:
                continue
            if path in issues and path not in in_flight:
                results[path] = blocked_file(path, issues[path], None)
                continue
            if reasons is None:
                reasons = unsent_reasons(game, place) if current else {}
            results[path] = {"path": path, "state": "pending", "operation": operations.get(path), "note": note, **blocked}
            if inventory and listed.get(path, {}).get("state"):
                results[path]["change"] = listed[path]["state"]
            results[path].update(reasons.get(path, {}))
    return [results[path] for path in paths], round(time.monotonic() - started, 1) if paused else None, inventory


def unsent_reasons(game, place):
    """Per differing file, the state the bridge's own sync gave it and why: held by a checkout, waiting for a
    module it requires, blocked. One read, made only for files that a full wait did not settle."""
    try:
        report = game.cli("verify", "--place", place, "--limit", 200)
    except (ToolError, RuntimeError, ValueError, OSError):
        return {}
    lists = [report.get(name) for name in ("differing", "line_endings_only")]
    return {row.get("path"): {key: row[key] for key in ("sync", "detail") if row.get(key)}
            for rows in lists if isinstance(rows, list) for row in rows if isinstance(row, dict)}


def tool_finish(game, a):
    from . import finish
    return finish.run(sys.modules[__name__], game, a)


def tool_verify_sync(game, a):
    return game.cli("verify", "--place", game.place(a.get("place")), "--limit", int(a.get("limit", 20)))


CONSOLE_CURSORS = {}  # (workspace root, place) -> (generation, cursor). A cursor that moves back starts a generation


def tool_console(game, a):
    place = game.place(a.get("place"))
    key = (str(getattr(game, "root", "")), place)
    with STATE_LOCK:
        generation, began = CONSOLE_CURSORS.get(key, (0, None))
    since = a["since"] if a.get("since") is not None else began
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
        following = result["next"]
        with STATE_LOCK:
            current, now = CONSOLE_CURSORS.get(key, (0, None))
            # Calls run side by side. One that began before the cursor moved back knows nothing about the lines since,
            # and one that began at an older cursor must not move it back.
            if current == generation and (now is None or following > now):
                CONSOLE_CURSORS[key] = generation, following
            elif current == generation and now == began and following < now:
                CONSOLE_CURSORS[key] = generation + 1, following
    return result


def tool_check_syntax(game, a):
    place, paths = mcp_reads.scripts(game, a, a.get("paths") or ([a["path"]] if a.get("path") else []))
    arguments = ["syntax", "--place", place, "--limit", int(a.get("limit", 50))]
    for path in paths:
        arguments += ["--path", path]
    return game.cli(*arguments)


# What the offline reader takes for one page of a get: studioworkflow/rbxl.py and tools/src/bin/rbx_query.rs.
PAGE_LIMITS = {"offset": (0, 2_147_483_647), "max_chars": (1, 16_000)}
PAGE_CHARS = 2000


def page_arguments(a, action):
    """The page of text and the attribute decoding a get asks for, as arguments of the CLI. Only get takes them (run
    pages its output), and a value the reader would refuse stops here. An offset of 0 is sent: the reader then proves
    it paged."""
    asked = [key for key in PAGE_LIMITS if a.get(key) is not None]
    decode = flag(a, "decode_attributes")
    if action != "get" and (decode or asked and action != "run"):
        raise ToolError("offset, max_chars and decode_attributes only go with action=get (run takes offset and max_chars)")
    arguments = []
    for key in asked:
        low, high = PAGE_LIMITS[key]
        if type(a[key]) is not int or not low <= a[key] <= high:
            raise ToolError(f"{key} must be an integer from {low} to {high}")
        arguments += [f"--{key.replace('_', '-')}", a[key]]
    return arguments + (["--decode-attributes"] if decode else [])


def run_arguments(a, action, absolute):
    from .rbxl import _run_options
    try:
        _run_options({**a, "action": action})
    except ValueError as error:
        raise ToolError(str(error)) from error
    if action != "run":
        return []
    arguments = [f"--code={a['code']}"] if a.get("code") else [f"--run={absolute(a['script'])}"]
    for key in ("timeout", "memory"):
        if a.get(key) is not None:
            arguments += [f"--{key}", a[key]]
    arguments += [f"--with={absolute(path)}" for path in a.get("files") or ()]
    return arguments + [f"--arg={text}" for text in a.get("args") or ()]


def tool_rbxl_query(game, a):
    if not a.get("file"):
        raise ToolError("file is required")
    action = a.get("action", "tree")

    def absolute(value):
        path = Path(str(value)).expanduser()
        return str(path if path.is_absolute() else Path(game.root) / path)

    file = absolute(a["file"])
    arguments = ["rbxl", "--file", file, "--action", action]
    for key in ("path", "name", "class", "under", "pattern", "group_by"):
        if a.get(key):
            value = instance_paths.dotted(a[key]) if key in ("path", "under") else a[key]
            arguments.append(f"--{key.replace('_', '-')}={value}")  # "=" keeps names starting with "-" as values
    for key in ("depth", "limit", "context"):
        if a.get(key) is not None:
            arguments += [f"--{key}", int(a[key])]
    names = a.get("properties") or []
    if action in ("get", "scan") and not (isinstance(names, list)
                                          and all(isinstance(name, str) and name for name in names)):
        raise ToolError('properties must be a list of property names, such as ["Source"]')
    for name in names:
        arguments.append(f"--property={name}")
    arguments += page_arguments(a, action) + run_arguments(a, action, absolute)
    if action == "find" and not a.get("name") and not a.get("class"):
        raise ToolError("find needs name, class or both. action=tree with path and depth lists what is under a path.")
    if a.get("out"):
        out = Path(absolute(a["out"])).resolve()
        if not out.is_relative_to(Path(game.root).resolve()):
            raise ToolError("out must be inside the game folder")
        if out.exists() and not a.get("overwrite"):
            raise ToolError(f"{out} exists; pass overwrite=true to replace it")
        arguments += ["--out", str(out)]
        if action == "export":
            out.parent.mkdir(parents=True, exist_ok=True)

    def children(parent):
        listed = game.cli("rbxl", "--file", file, "--action", "tree", f"--path={parent}", "--depth", 1,
                          "--limit", instance_paths.LISTED)
        return [node["name"] for node in listed["nodes"]], listed.get("truncated") is True

    try:
        result = game.cli(*arguments)
    except ValueError as error:
        text = instance_paths.explained(str(error), children) if os.path.isfile(file) else instance_paths.missing_file(file)
        if text is None:
            raise
        raise ToolError(text) from error
    if action == "get":
        size = len(compact_json(result))
        if size > MAX_OUTPUT:
            # Cutting the reply would cut a page and lose its cursor.
            raise ToolError(f"The answer has {size} characters and one reply holds {MAX_OUTPUT} at most, so it would "
                            "be cut inside a page. Nothing was returned: repeat at the same offset with a lower "
                            "max_chars or fewer properties.")
    return result


def tool_history(game, a):
    if flag(a, "instances"):
        if "operation" in a or "path" in a:
            raise ToolError("Choose instances, operation or path for history")
        from . import bridge, bridge_instances
        place = game.place(a.get("place"))
        with contextlib.closing(bridge.Workspace(game.root, read_only=True)) as workspace:
            return bridge_instances.history(workspace, place, a.get("before"), a.get("limit", 20))
    if "before" in a or "limit" in a:
        raise ToolError("before and limit require instances=true")
    if a.get("operation"):
        answer = game.cli("operation", a["operation"])
        if a.get("place") and answer.get("place") != game.place(a["place"]):
            raise ToolError("Unknown operation for this place")
        return answer
    place, [path] = mcp_reads.scripts(game, a, [a.get("path")])
    return game.cli("history", "--place", place, "--path", path)


def tool_pause_sync(game, a):
    command = "pause-outbound" if a.get("paused", True) else "unpause-outbound"
    # Only a call without place means every place. A blank one is a place that got lost on the way.
    arguments = [command] + (["--place", game.place(a["place"])] if a.get("place") is not None else [])
    if command == "unpause-outbound" and flag(a, "confirm"):
        arguments.append("--send")
    return game.cli(*arguments, *(["--reason", a["reason"]] if a.get("reason") else []))


def tool_checkpoint(game, a):
    return game.cli("checkpoint", "--place", game.place(a.get("place")))


# --- live DataModel tools ---

@contextlib.contextmanager
def explained_paths(game, place, **route):
    """A path that leads nowhere is answered with the names that are there. It costs one more read, and only then."""
    def children(parent):
        listed = mcp_route.read(sys.modules[__name__], game, place, "tree",
                                {"path": parent, "depth": 1, "limit": instance_paths.LISTED}, **route)
        return [item["name"] for item in listed["items"]], listed.get("truncated") is True

    try:
        yield
    except ToolError as error:
        text = instance_paths.explained(str(error), children)
        if text:
            error.args = (text,)
        raise


def path_fields(fields):
    fields = {key: instance_paths.normal(value) if key in ("path", "parent", "under") else value
              for key, value in fields.items()}
    properties = fields.get("properties")
    if isinstance(properties, dict) and isinstance(properties.get("Parent"), str):
        fields["properties"] = {**properties, "Parent": instance_paths.normal(properties["Parent"])}
    return fields


def read_instances(game, a, operation, *, pin=None, **fields):
    place = game.place(a.get("place"))
    route = {"backend": a.get("backend", "auto"), **read_target(a)}
    with explained_paths(game, place, **route):
        return mcp_route.read(sys.modules[__name__], game, place, operation, path_fields(fields), pin=pin, **route)


def read_target(a):
    target = a.get("target", "Edit")
    if target not in ("Edit", "Server", "Client"):
        raise ToolError("Choose target Edit, Server or Client.")
    return {"target": target, "studio_id": studio_session_id(a["studio_id"]) if "studio_id" in a else None}


def expecting(game, a):
    """The game for a call that names its editor. The check runs where the edit leaves."""
    if (wanted := a.get("expect")) is None:
        return game
    if not isinstance(wanted, str) or not re.fullmatch("(observer|studio)(-[0-9a-f]{12})?", wanted):
        raise ToolError(f'expect takes "observer", "studio" or the edit_session of status. {mcp_route.NOT_SENT}')
    own = mcp_route.one_session(sys.modules[__name__], game)
    own.expected = wanted
    return own


def edit_instances(game, a, operation, **fields):
    from . import mcp_batch
    game = expecting(game, a)
    place = game.place(a.get("place"))
    # Both editors take no path for the place itself.
    needed = {"set": "path", "delete": "path", "create": "parent"}.get(operation)
    if needed and not mcp_batch.valid_path(fields.get(needed)):
        several = "paths" if operation == "delete" else "edits"
        raise ToolError(f"{needed} must name one instance, such as Workspace.Map.Door. Several go in {several}. "
                        f"{mcp_route.NOT_SENT}")
    mcp_batch.check_target(sys.modules[__name__], fields)
    if not (operation == "run" and fields.get("read_only") is True):
        refuse_during_edits(game, place)
    game = mcp_route.one_session(sys.modules[__name__], game)

    def studio(host, game, *call, **options):
        return going_on(game, place, EDIT_TOOLS[operation],
                        lambda own: mcp_route.write_studio(host, own, *call, **options))
    backend = a.get("backend", "auto")
    with explained_paths(game, place, backend=backend) if operation != "run" else contextlib.nullcontext():
        return mcp_route.write(sys.modules[__name__], game, place, operation, path_fields(fields), studio,
                               backend=backend)


def tool_explorer(game, a):
    return read_instances(game, a, "tree", path=a.get("path"), depth=a.get("depth"), limit=a.get("limit"),
                          **{"class": a.get("class")})


def tool_get_instance(game, a):
    if a.get("paths") is not None:
        from . import mcp_batch
        return read_instances(game, a, "get", paths=mcp_batch.paths_of(sys.modules[__name__], a),
                              properties=a.get("properties"))
    return read_instances(game, a, "get", path=a.get("path"), properties=a.get("properties"))


def tool_find_instances(game, a):
    names = a.get("properties")
    if names is not None and not (isinstance(names, list) and names and all(isinstance(n, str) and n for n in names)):
        raise ToolError('properties must be a list of property names, such as ["Size"]')
    pin = {} if names is not None else None
    found = read_instances(game, a, "find", pin=pin, name=a.get("name"), under=a.get("under"), exact=a.get("exact"),
                           limit=a.get("limit"), **{"class": a.get("class")})
    if names is None:
        return found
    from . import mcp_batch
    return mcp_batch.with_properties(sys.modules[__name__], game, game.place(a.get("place")), found, names,
                                     backend=a.get("backend", "auto"), pin=pin, **read_target(a))


DELIVERY_FIELDS = ("ok", "delivery", "local_ok", "server_confirmed", "save_confirmed", "warnings", "not_replicated",
                   "unverified_properties")
DELIVERY_NOTES = {
    "sent": ("The whole edit was sent, so this is no failure: ok stays false because Team Create acknowledges no instance "
             "change. Read it back before relying on it and do not repeat the call. studio action=saved says whether a "
             "saved version holds it."),
    "partial": ("Part of this edit did not reach the place: warnings, not_replicated and scripts say what. Read the "
                "instance back before any retry, since repeating the call would apply the rest twice."),
    "failed": "This call changed nothing in the place: error or warnings say why.",
    "unconfirmed": ("Made in the observer's copy, but not all of it had left this computer yet (queued, left). Do not repeat "
                    "it: it goes on. status says when observer.copy.outgoing is 0. Then read it back."),
    "session_ended": ("The Team Create session ended during this edit, so what the place kept is unknown. Call status "
                      "and read the instance back once the observer is live again. Do not repeat the call before "
                      "that."),
}
SCRATCH_NOTE = ("The observer did not confirm a scratch copy (its reply has no read_only: true), so this code may have "
                "run on the live place. Check undo action=history and status (observer_outdated) before running "
                "anything else.")


def never_sent(error):
    """A refused connection carried nothing. After any other failure the request may have arrived."""
    return isinstance(getattr(error, "reason", error), ConnectionRefusedError)


def unreadable_observer_reply(writing):
    error = ToolError("The observer's answer was cut or not understood. "
                      + (mcp_route.LOST if writing else "Check status, then repeat the read."))
    if writing:
        error.details = mcp_route.UNKNOWN_DETAILS
    return error


def observer_edit_reply(result):
    """Legacy observers answered with just the edited target or a boolean verdict."""
    if (not isinstance(result, dict)
            or any(type(result.get(k, False)) is not bool for k in ("ok", "local_ok"))
            or any(result.get(k, False) is not False for k in ("server_confirmed", "save_confirmed", "retry_safe"))
            or result.get("ok") and (result.get("error") or result.get("local_ok") is False)):
        return False
    if "delivery" not in result:
        return "ok" in result or any(isinstance(result.get(k), str) for k in ("path", "deleted", "undone", "redone"))
    delivery = result["delivery"]
    status = delivery.get("status") if isinstance(delivery, dict) else None
    if (not isinstance(status, str) or status not in (*DELIVERY_NOTES, "not_needed")
            or any(delivery.get(k, False) is not False for k in ("server_confirmed", "save_confirmed", "retry_safe"))):
        return False
    batches = delivery.get("batches", [])
    if type(batches) is int:  # older observers gave only a count
        return batches >= 0
    if not isinstance(batches, list):
        return False
    for batch in batches:
        if not isinstance(batch, dict) or any(batch.get(k, False) is not False
                                              for k in ("server_confirmed", "save_confirmed", "retry_safe")):
            return False
        if "queued" in batch or "left" in batch:
            queued, left = batch.get("queued"), batch.get("left")
            if type(queued) is not int or type(left) is not int or not 0 <= left <= queued:
                return False
    return True


def live_write(game, place, operation, **fields):
    """An edit through the observer. Its reply says what ran in the observer's copy, never that the server kept
    it: the verdict goes first, where a long reply is cut last, and studio action=saved is told of the edit."""
    from . import undo_steps
    key = (str(getattr(game, "root", "")), place)
    if call := undo_steps.name_of(game, operation, fields):
        fields["call"] = call
    try:
        result = game.live(place, operation, **fields)
        if not observer_edit_reply(result):
            raise unreadable_observer_reply(True)
    except ToolError as error:
        cause = error.__cause__
        answered = isinstance(cause, urllib.error.HTTPError) and (
            cause.code in (400, 401) or mcp_route.queue_refusal(error))
        if (getattr(error, "details", None) == mcp_route.UNKNOWN_DETAILS
                or isinstance(cause, (OSError, ValueError, RecursionError, http.client.HTTPException))
                and not answered and not never_sent(cause)):
            LIVE_EDITS[key] = time.time()  # no reply, so the edit may have been made
            error.details = mcp_route.UNKNOWN_DETAILS
        raise
    if undo_id := undo_steps.record(game, place, operation, fields, result):
        result = {**result, "undo_id": undo_id}
    delivery = result.get("delivery")
    status = delivery.get("status") if isinstance(delivery, dict) else None
    scratch = operation == "run" and fields.get("read_only") is True and result.get("read_only") is True
    if status not in ("not_needed", "failed") and not scratch:
        LIVE_EDITS[key] = time.time()
    if status == "unconfirmed":  # the observer's word for an edit without errors
        from . import mcp_batch
        whole = result.get("local_ok") is True and not result.get("not_replicated")
        status = "partial" if not whole else status if mcp_batch.still_leaving(delivery) else "sent"
    if status not in DELIVERY_NOTES:
        return result
    batches = delivery.get("batches")
    if isinstance(batches, list):
        delivery = {**delivery, "batches": [{**batch, "status": status} if isinstance(batch, dict) else batch
                                            for batch in batches]}
    result = {**result, "delivery": {"status": status, **{key: delivery[key] for key in delivery if key != "status"}}}
    verdict = {field: result[field] for field in DELIVERY_FIELDS if field in result}
    said = result.get("note")
    verdict["note"] = " ".join(filter(None, (DELIVERY_NOTES[status], said if isinstance(said, str) else None)))
    return {**verdict, **{key: value for key, value in result.items() if key not in verdict}}


EDIT_TOOLS = {"set": "set_properties", "create": "create_instance", "clone": "clone_instance",
              "delete": "delete_instance", "run": "live_luau"}
EDIT_JOBS = {"set_instances", "create_instances", "delete_instances", "undo", "redo", *EDIT_TOOLS.values()}


def edit_job(game, places):
    """The edit of one of these places that goes on after its call was answered, or None."""
    jobs = [mcp_jobs.running(game.root, place) for place in places] if isinstance(game, Game) else []
    return next((job for job in jobs if job and job.action in EDIT_JOBS), None)


def edit_step(game):
    """The call that waits for an edit of this game that goes on, or None."""
    job = edit_job(game, game.config["places"]) if isinstance(game, Game) else None
    return job and f"studio action=wait place={job.place} job_id={job.id}"


def refuse_during_edits(game, place):
    """An edit that takes too long or is cancelled is still on its way when its call is answered. Until it ends nothing
    else may go after it."""
    if job := edit_job(game, [place]):
        raise busy_place(job, f"An earlier call still edits this place ({job.action}).")


def busy_place(job, text):
    step = f"studio action=wait job_id={job.id}"
    error = ToolError(f"{text} {mcp_route.NOT_SENT} Next: {step}")
    error.details = {"code": "studio_busy", "action": step}
    return error


def edit_several(game, a, operation):
    from . import mcp_batch
    host = sys.modules[__name__]
    edits = mcp_batch.deletions(host, a) if operation == "delete" else mcp_batch.edits_of(host, a, operation)
    place = game.place(a.get("place"))
    game = expecting(game, a)
    return going_on(game, place, f"{operation}_instances", lambda own: mcp_batch.write(
        host, own, place, operation, edits, backend=a.get("backend", "auto")))


def going_on(game, place, action, task):
    """An edit can outlast its call. Past the limit it goes on, and the job tells what became of it."""
    call = CALLS.current()
    if call is None or not isinstance(game, Game):
        return task(mcp_route.one_session(sys.modules[__name__], game))
    if job := mcp_jobs.running(game.root, place):
        raise busy_place(job, f"Studio is busy with this place ({job.action}: {job.phase}).")
    own = mcp_route.one_session(sys.modules[__name__], game)

    def work():
        with CALLS.lent(call):
            return task(own)
    return mcp_jobs.answer(game.root, place, action, work, CALL_SECONDS, CALLS)


def tool_set_properties(game, a):
    if a.get("edits") is not None:
        return edit_several(game, a, "set")
    guard = {"if_properties": a["if_properties"]} if "if_properties" in a else {}
    return edit_instances(game, a, "set", path=a.get("path"), properties=a.get("properties"), **guard)


def tool_create_instance(game, a):
    if a.get("edits") is not None:
        return edit_several(game, a, "create")
    return edit_instances(game, a, "create", parent=a.get("parent"), name=a.get("name"),
                          properties=a.get("properties"), source=a.get("source"), **{"class": a.get("class")})


def tool_clone_instance(game, a):
    from .instance_guards import check_clone
    fields = {key: a[key] for key in ("path", "parent", "name") if key in a}
    require_confirm(a, "Cloning creates an instance and its descendants in Edit.", **fields)
    try:
        check_clone(fields)
    except ValueError as error:
        raise ToolError(f"{error}. {mcp_route.NOT_SENT}") from error
    return edit_instances(game, a, "clone", **fields)


def tool_undo(game, a):
    action = a.get("action", "undo")
    if action not in ("undo", "redo", "history"):
        raise ToolError("action must be undo, redo or history")
    place = game.place(a.get("place"))
    if action != "history":
        from . import undo_steps
        asked = undo_steps.asked(sys.modules[__name__], a)
        refuse_during_edits(game, place)
        return going_on(game, place, action, lambda own: undo_steps.take_back(
            sys.modules[__name__], own, place, action, **asked))
    result = game.live(place, action)
    return {**result, "source": mcp_route.OBSERVER} if isinstance(result, dict) else result


def tool_delete_instance(game, a):
    # Asked for every time, also for an instance this session created: the server cannot tell whose it is.
    require_confirm(a, "Deleting replicates to every collaborator. Undo works only while this observer stays connected. "
                       "Without an observer it acts on the open Studio window, where only Ctrl+Z there undoes it.")
    if a.get("paths") is not None:
        return edit_several(game, a, "delete")
    return edit_instances(game, a, "delete", path=a.get("path"))


def tool_live_luau(game, a):
    code = a.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ToolError("code is required")
    read_only = a.get("read_only") is True
    if not read_only:
        require_confirm(a, "The code runs on the live Team Create DataModel and its changes replicate to every "
                           "collaborator (undo reverts them while this observer stays connected); read_only=true "
                           "runs it on a scratch copy instead. Without an observer it runs in the open Studio window, "
                           "where undo does not reach and timeout is not used.")
    result = edit_instances(game, a, "run", code=code, read_only=read_only, timeout=a.get("timeout"))
    if read_only and isinstance(result, dict) and result.get("read_only") is not True:
        said = result.get("note")
        note = " ".join(filter(None, (SCRATCH_NOTE, said if isinstance(said, str) else None)))
        return {"scratch_confirmed": False, "note": note,
                **{key: value for key, value in result.items() if key not in ("note", "scratch_confirmed")}}
    return result


# --- headless play test ---

# Clients give up on a call after about a minute, so a run lives on its own thread. The call waits this long,
# then returns a run_id that a later call uses to read the report or cancel.
PLAY_WAIT_SECONDS = 45
MAX_PLAY_WAIT_SECONDS = 600
PLAY_KEPT_SECONDS = 1800
# Runs still playing. A finished report nobody read holds no slot, so one caller's unread run cannot stop
# another caller's launch.
MAX_PROJECT_PLAYS = 5
MAX_SESSION_PLAYS = 16
# Unread finished reports kept per workspace. The oldest goes first.
MAX_PROJECT_REPORTS = 10
# Calls that wait for a report beside the request loop. Beyond this a call answers running at once.
MAX_WAITING_CALLS = 32
PLAYS = {}
# Launches that hold a slot before their job is registered, by workspace root.
PLAY_STARTING = {}
SEEDS_STARTING = {}
# Guards PLAYS, PLAY_STARTING, SEEDS_STARTING, PLAY_TOPICS and the saved-place tables.
# Never wait for a run or its answer lock under this lock.
PLAY_LOCK = threading.RLock()
PLAY_SOURCES = ("live", "saved", "last")
# Another server's run may still open a saved copy it chose this recently.
SAVED_GRACE_SECONDS = 3600
# How long Roblox may stay silent about the latest version when a saved copy is here to play instead.
SAVED_QUERY_SECONDS = 5
SAVED_RETRY_SECONDS = 0.5
SAVED_DOWNLOADS = {}
# Copies this server downloaded, with the mtime it last left. Any other mtime is another server's use.
SAVED_OURS = {}
# Copies that a launch or a run of this server plays, counted.
SAVED_HELD = {}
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
    for field in playtest.ASSET_FIELDS:
        if field in a:
            request[field] = a[field]
    for field in playtest.SCRIPTED + ("on", "force"):
        if a.get(field) is not None:
            request[field] = a[field]
    request.update(play_options.options(a))
    return request


def hold_saved(path, hold):
    """Records a use of a saved copy. With hold, drop_older_saved keeps it until release_saved(hold)."""
    with PLAY_LOCK:
        with contextlib.suppress(OSError):
            ours = SAVED_OURS.get(str(path))
            if ours is not None and ours != path.stat().st_mtime_ns:
                del SAVED_OURS[str(path)]  # another server used it since, and may still play it
            os.utime(path)  # last use, read by drop_older_saved in other servers
            if str(path) in SAVED_OURS:
                SAVED_OURS[str(path)] = path.stat().st_mtime_ns
        if hold is not None:
            hold.append(str(path))
            SAVED_HELD[str(path)] = SAVED_HELD.get(str(path), 0) + 1


def release_saved(hold):
    with PLAY_LOCK:
        while hold:
            path = hold.pop()
            SAVED_HELD[path] -= 1
            if not SAVED_HELD[path]:
                del SAVED_HELD[path]


def unanswered(error):
    """No answer from Roblox or a failure of its own. A refusal is an answer."""
    status = getattr(error, "status", None)
    if status is None and isinstance(error, urllib.error.HTTPError):
        status = error.code
    if status is not None:
        return status >= 500
    from .packages import CloudError
    return isinstance(error, (CloudError, OSError, http.client.HTTPException))


def saved_copies(folders, key):
    """[(version, file)] of the saved copies in these folders, newest first."""
    copies = []
    for folder in folders:
        for file in folder.glob(f"{key}-saved-v*"):
            match = re.fullmatch(r"-saved-v([0-9]+)\.rbxlx?", file.name[len(key):])
            if match:
                copies.append((int(match[1]), file))
    return sorted(copies, key=lambda copy: copy[0], reverse=True)


def unconfirmed_copy(game, key, copies, captures, hold, error):
    """(file, origin, None) of the newest saved copy here, for when Roblox does not tell the latest version."""
    if captures:
        captures.inspect(saved=True, assets=False)
    ages = {copy["version"]: copy["saved_at"] for _, copy in mcp_route.kept_copies(game.state / "play", key)
            if copy["source"] == mcp_route.SAVED}
    known = observer_save.known_version(game, key)
    if known and copies[0][0] < known["version"]:
        raise ToolError(f"Roblox did not answer ({error}), and the newest saved copy on this computer, v{copies[0][0]}, is "
                        f"older than version {known['version']}, which exists. Nothing was played.") from error
    for version, file in copies:
        shared = not captures or file.parent != captures.saved
        origin = {"from": "saved", "version": version, "saved_seconds_ago": None}
        if ages.get(version):
            origin["saved_seconds_ago"] = max(0, round(time.time() - ages[version]))
            age = f"saved {origin['saved_seconds_ago']} s ago"
        elif not shared:  # the date of a file in captures/saved is its last use
            with contextlib.suppress(OSError):
                origin["used_seconds_ago"] = max(0, round(time.time() - file.stat().st_mtime))
            age = f"last used {origin.get('used_seconds_ago', '?')} s ago"
        else:
            age = "of unknown age"
        if captures and not captures.cached(file):
            continue
        with PLAY_LOCK:
            if not file.is_file():
                continue
            hold_saved(file, hold)
        origin["not_latest"] = (f"Roblox did not say which version is the newest ({error}). This is the newest saved "
                                f"copy on this computer, v{version}, {age}. A later save would be missing here.")
        return file, origin, None
    raise ToolError(f"Could not read the saved versions of the place: {error}") from error


def saved_place(game, key, *, captures=None, hold=None, unconfirmed=False):
    """Returns (file, origin, download to run on the job thread or None). hold collects the copies this launch
    plays, for release_saved. unconfirmed accepts the newest copy here when Roblox does not tell the latest version."""
    from . import packages, playtest, studio
    if captures and (not isinstance(key, str) or not playtest.NAME.fullmatch(key)):
        raise ToolError("Invalid capture place alias")
    plays = game.state / "play"
    caches = (captures.saved, plays) if captures else (plays,)
    copies = saved_copies(caches, key) if unconfirmed else []
    try:
        api_key = packages.read_key(SimpleWorkspace(game))
        status = game.cli("studio-saved", "--place", key, *(("--timeout", SAVED_QUERY_SECONDS) if copies else ()))
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        if copies and isinstance(error, packages.CloudError) and unanswered(error):
            return unconfirmed_copy(game, key, copies, captures, hold, error)
        raise ToolError(f"Could not read the saved versions of the place: {error}") from error
    asked = time.monotonic()
    version, place_id = status["latest_version"], game.config["places"][key]["place_id"]
    origin = {"from": "saved", "version": version, "saved_seconds_ago": status.get("saved_seconds_ago")}
    if not status.get("safe_to_close", True):
        origin["caution"] = (f"script edits sent {status.get('last_script_edit_seconds_ago')} s ago are newer than this "
                             "saved version (Studio autosaves a Team Create place every few minutes)")
    folder = caches[0]
    if captures:
        if type(version) is not int or version < 1:
            raise ToolError("Invalid saved place version for capture")
        captures.inspect(saved=True, assets=False)
    else:
        folder.mkdir(parents=True, exist_ok=True)
    stem = f"{key}-saved-v{version}"

    def here(file):
        """With PLAY_LOCK. Until this version is here, the age on record is of an older one."""
        hold_saved(file, hold)
        ago = origin["saved_seconds_ago"]
        if type(ago) in (int, float):
            mcp_route.record_saved(folder, key, version, ago + time.monotonic() - asked)

    def captured(file):
        """Older copies of captures go too. A copy in play/ is dropped only by the runs that download there."""
        with PLAY_LOCK:
            if not captures.cached(file):
                return False
            hold_saved(file, hold)
            drop_older_saved(folder, key, version)
            return True

    for cache in caches:
        for suffix in (".rbxl", ".rbxlx"):
            kept = cache / f"{stem}{suffix}"
            if captures:
                if captured(kept):
                    return kept, origin, None
                continue
            with PLAY_LOCK:
                if kept.is_file():
                    here(kept)
                    drop_older_saved(folder, key, version)
                    return kept, origin, None
    target = folder / f"{stem}.rbxl"

    def fetch(job):
        for retry in (True, False):
            try:
                data = studio.download_place(api_key, place_id, version)
                break
            except (ValueError, RuntimeError, OSError, KeyError, http.client.HTTPException) as error:
                # An older copy is not played here: Roblox already said that this version exists.
                if not retry or not unanswered(error):
                    raise RuntimeError(f"Could not download the saved place (v{version}): "
                                       f"{str(error) or type(error).__name__}") from error
            job.raise_if_cancelled()
            time.sleep(SAVED_RETRY_SECONDS)
        job.raise_if_cancelled()
        return data, target if data.startswith(b"<roblox!") else target.with_suffix(".rbxlx")

    def download(job):
        job.raise_if_cancelled()
        if captures:
            with captures.directory(folder, create=True):
                captures.inspect(saved=True, assets=False)
            job.raise_if_cancelled()
            data, final = fetch(job)
            with contextlib.suppress(FileExistsError):
                captures.publish(final, data, job)
            if not captured(final):
                raise RuntimeError("Saved capture file is unavailable")
            job.request["file"] = str(final)
            return
        with PLAY_LOCK:
            gate = SAVED_DOWNLOADS.setdefault(str(target), threading.Lock())
        # One download per version: runs that start meanwhile wait for the file instead of fetching it again.
        while not gate.acquire(timeout=0.25):
            job.raise_if_cancelled()
        try:
            for kept in (target, target.with_suffix(".rbxlx")):
                with PLAY_LOCK:
                    if kept.is_file():
                        here(kept)
                        job.request["file"] = str(kept)
                        return
            job.raise_if_cancelled()
            data, final = fetch(job)
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temporary:
                part = Path(temporary.name)
            try:
                part.write_bytes(data)
                job.raise_if_cancelled()
                with PLAY_LOCK:
                    # A concurrent reader may already have opened this immutable version on Windows.
                    with contextlib.suppress(FileExistsError):
                        os.rename(part, final)
                        with contextlib.suppress(OSError):
                            SAVED_OURS[str(final)] = final.stat().st_mtime_ns
                    here(final)
            finally:
                part.unlink(missing_ok=True)
            job.request["file"] = str(final)
            drop_older_saved(folder, key, version)
        finally:
            gate.release()
            with PLAY_LOCK:
                if SAVED_DOWNLOADS.get(str(target)) is gate:
                    del SAVED_DOWNLOADS[str(target)]

    return target, origin, download


def drop_older_saved(folder, key, version):
    """An older copy goes once no launch or run of this server plays it. One that another server downloaded or
    used may be playing there, so it stays until SAVED_GRACE_SECONDS after its last use."""
    if type(version) is not int:
        return
    now = time.time()
    with PLAY_LOCK:
        for old in folder.glob(f"{key}-saved-v*"):
            match = re.fullmatch(r"-saved-v([0-9]+)\.rbxlx?", old.name[len(key):])
            if not match or int(match[1]) >= version or str(old) in SAVED_HELD:
                continue
            with contextlib.suppress(OSError):
                info = old.stat()
                if SAVED_OURS.get(str(old)) == info.st_mtime_ns or now - info.st_mtime > SAVED_GRACE_SECONDS:
                    old.unlink()
                    SAVED_OURS.pop(str(old), None)


def play_place(game, a, *, captures=None, hold=None):
    """Returns (place file, profile key, origin or None, PlaceCopy to close afterwards or None, prepare step or None)."""
    from .play_copy import PlaceCopy
    source = a.get("source")
    if a.get("file"):
        if source:
            raise ToolError("Give file or source, not both")
        path = Path(str(a["file"])).expanduser()
        path = path if path.is_absolute() else Path(game.root) / path
        if not path.is_file():
            raise ToolError(instance_paths.missing_file(path))
        key = game.place(a["place"]) if a.get("place") else ("file-" + slug(path.stem, "place"))[:40].rstrip("-_")
        return path, key, None, None, None
    source = source or "live"
    if source not in PLAY_SOURCES:
        raise ToolError("source must be live, saved or last")
    key = game.place(a.get("place"))
    if source == "saved":
        path, origin, download = saved_place(game, key, captures=captures, hold=hold, unconfirmed=True)
        place_id = game.config["places"][key]["place_id"]
        if not play_assets.positive_id(place_id):
            raise ToolError("Invalid saved place identity")

        def prepare_saved(job):
            if download is not None:
                download(job)
            job.saved_asset_place_id = place_id

        return path, key, origin, None, prepare_saved
    place_id = None
    if source == "live" and a.get("asset_auth") == "studio":
        place_id = game.config["places"][key]["place_id"]
        if not play_assets.positive_id(place_id):
            raise ToolError("Invalid live place identity")

    folder = game.state / "play"
    last = folder / f"{key}-last.rbxl"
    if source == "last":
        if not last.is_file():
            raise ToolError('No earlier export of this place is kept (a live play_test leaves one); use source="saved" '
                            "or file=")
        copy = PlaceCopy(last)
        origin = {"from": "last"}

        def prepare_last(job):
            copy.settle(job)
            # A live run may have replaced the copy since this call.
            origin["exported_seconds_ago"] = max(0, round(time.time() - last.stat().st_mtime))

        return last, key, origin, copy, prepare_last
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{key}-{os.getpid()}-{time.time_ns()}.rbxl"
    exported = PlaceCopy(last, path)

    def prepare_live(job):
        # A partial export must never become source=last.
        job.raise_if_cancelled()
        try:
            game.live(key, "export", path=str(path))
            job.raise_if_cancelled()
        except NotLive as error:
            exported.close(cancelled=True)
            kept = ', source="last" the copy a play_test last exported' if last.is_file() else ""
            raise ToolError(f"play_test plays the live place and no observer is live for it ({error.detail}). Without "
                            'connect (Roblox Studio may keep the place open): source="saved" plays the version last saved '
                            f"to Roblox{kept}, file= a local .rbxl.") from error
        except BaseException:
            exported.close(cancelled=True)
            raise
        job.saved_asset_place_id = place_id
        exported.settle(job)

    return path, key, None, exported, prepare_live


def local_scripts(game, a, key):
    if a.get("file") and not a.get("place"):
        raise ToolError("local_scripts needs place: whose script files play over this file")
    folder = game.root / "studio" / key / "Files"
    if not folder.is_dir():
        raise ToolError(f"No script files of {key} in this workspace ({folder})")
    return folder


def pending_plays():
    now = time.monotonic()
    with PLAY_LOCK:
        unread = {}
        for started, (run_id, job) in enumerate(list(PLAYS.items())):
            if not job.done.is_set() or getattr(job, "_reading_answer", False) is True:
                continue
            if job.abandoned or now - job.ended > PLAY_KEPT_SECONDS:
                del PLAYS[run_id]
            else:
                # The clock can tick coarsely. Runs that ended together go in the order they started.
                read = getattr(job, "answered", None) is not None
                unread.setdefault(job.root, []).append((not read, job.ended, started, run_id))
        for finished in unread.values():
            for *_, run_id in sorted(finished)[:-MAX_PROJECT_REPORTS]:
                del PLAYS[run_id]
        return PLAYS


def project_plays(root):
    with PLAY_LOCK:
        return {run_id: job for run_id, job in pending_plays().items()
                if job.root == root and getattr(job, "answered", None) is None}


@contextlib.contextmanager
def play_slot(root, limit=None, *, queued=False, seeding=False):
    """Holds a place among the runs still playing. Yields the release, called under PLAY_LOCK with the new job's
    registration so that the run is never counted twice."""
    limit = MAX_PROJECT_PLAYS if limit is None else limit
    reserved = [root]

    def release():
        with PLAY_LOCK:
            if reserved:
                reserved.clear()
                PLAY_STARTING[root] -= 1
                if not PLAY_STARTING[root]:
                    del PLAY_STARTING[root]
                if seeding:
                    SEEDS_STARTING[root] -= 1
                    if not SEEDS_STARTING[root]:
                        del SEEDS_STARTING[root]

    with PLAY_LOCK:
        live = [job for job in pending_plays().values() if not job.done.is_set()]
        playing = [job.root for job in live]
        playing += [starting for starting, count in PLAY_STARTING.items() for _ in range(count)]
        # The shared queue enforces the project cap for Plays. Asset seeding only holds a
        # local slot, so keep the local cap until all seeds in this workspace finish.
        seed_busy = SEEDS_STARTING.get(root) or any(job.root == root and getattr(job, "seed_only", False) is True
                                                  for job in live)
        if len(playing) >= MAX_SESSION_PLAYS or (playing.count(root) >= limit and (not queued or seed_busy)):
            raise ToolError(f"Too many pending play tests: {limit} play at once in a workspace and "
                            f"{MAX_SESSION_PLAYS} in this server. Wait for one to finish, or cancel a run_id of "
                            "your own, before starting another.")
        PLAY_STARTING[root] = PLAY_STARTING.get(root, 0) + 1
        if seeding:
            SEEDS_STARTING[root] = SEEDS_STARTING.get(root, 0) + 1
    try:
        yield release
    finally:
        release()


def no_play(selector):
    return ToolError(f"No play test {selector} is running or waiting to be read in this project and session (a report is "
                     "given once, and kept for 30 minutes)")


def cancel_plays():
    with PLAY_LOCK:
        jobs = list(PLAYS.values())
    for job in jobs:
        job.cancel()
    deadline = time.monotonic() + 5
    for job in jobs:
        if not job.done.is_set():
            job.wait(deadline - time.monotonic())


atexit.register(cancel_plays)


def play_setting(game, field, default):
    if isinstance(game, Unconfigured):
        return default
    config = getattr(game, "config", None)
    settings = config.get("play_test") if isinstance(config, dict) else None
    return settings.get(field, default) if isinstance(settings, dict) else default


def play_wait(a, game=None):
    wait = a.get("wait")
    wait = play_setting(game, "play_wait_seconds", PLAY_WAIT_SECONDS) if wait is None else float(wait)
    if not 0 <= wait <= MAX_PLAY_WAIT_SECONDS:
        raise ToolError(f"wait must be between 0 and {MAX_PLAY_WAIT_SECONDS}")
    return wait


def wait_for_play(job, seconds):
    """Also stops early when the client cancelled this call. Other requests are answered meanwhile."""
    if seconds > 0 and not job.done.is_set() and not CALLS.yield_turn():
        return False
    deadline = time.monotonic() + seconds
    while not job.done.is_set():
        left = deadline - time.monotonic()
        if left <= 0 or CALLS.gave_up():
            break
        job.done.wait(min(0.25, left))
    return job.done.is_set()


def once_per_session(root, result, full):
    """How many limits an earlier report of this session already told."""
    items = result.get("not_covered")
    if not isinstance(items, list):
        return 0
    fresh, repeated = [], 0
    with PLAY_LOCK:
        for item in items:
            topic = str(item).split(":", 1)[0]
            if full or topic in PLAY_TOPICS_ALWAYS or (root, topic) not in PLAY_TOPICS:
                fresh.append(item)
            else:
                repeated += 1
            PLAY_TOPICS.add((root, topic))
    if fresh or not repeated:
        result["not_covered"] = fresh
    else:
        del result["not_covered"]
    return repeated


def told_before(root, topic):
    """True from the second time on in this session."""
    with PLAY_LOCK:
        known = (root, topic) in PLAY_TOPICS
        PLAY_TOPICS.add((root, topic))
        return known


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


SCRIPT_SOURCE_HINT = ("Script.Source needs the PluginOrOpenCloud capability, which no script in Play has. Read the "
                      "script with read_script, its file under studio/<place>/Files, or rbxl_query on a local copy.")
PRELOAD_HINT = ("ContentProvider:PreloadAsync waits for assets that a headless Play may never finish loading, so the "
                "step runs into its timeout. Leave it out of steps, or give that step a short timeout and optional: "
                "true. Assets that did not load are counted in assets_failed.")
ASSET_GUEST_HINT = ("Assets were requested without an account, so private ones are refused (401 or 403) and a frame can "
                    'show boxes or miss textures. asset_auth="studio" loads what the Studio account signed in on this '
                    "computer may read, for assets only (the player stays a guest); seed_assets checks that coverage "
                    "first without running scripts.")
ASSET_403_HINT = ("403 for {count} saved assets: the Studio account has no access to them. "
                  "asset_access.reasons.http_403.samples names up to 8 (truncated: true means there are more). Their "
                  "owner must grant that account access. Another simulated user changes nothing.")
ASSET_401_HINT = ("401 for {count} saved assets: the Studio session on this computer may have expired, or those items "
                  "are denied. Sign in to Studio again and repeat the call. Do not switch accounts.")
VIDEO_FAILED_HINT = ("No MP4 was written, so this run certifies no frame rate: video.error says why. The PNGs that "
                     "were captured stay in the capture folder, and no frame is repeated, dropped or interpolated to "
                     "reach the requested rate.")
VIDEO_SAMPLES_HINT = ("{got} of the {asked} frames asked for were captured. A render that ran out of real time needs a "
                      "larger real_seconds (at most 600), a smaller device or scale, or a shorter duration.")
VIDEO_RATE_HINT = ("The MP4 measures {frames} frames at {fps:g} fps, not the {asked} frames at {wanted:g} fps that were "
                   "asked for. Do not take it as recorded at the requested rate.")
VIDEO_ASSETS_HINT = ("The MP4 has every frame at its rate, but it was rendered while assets were missing (asset_note, "
                     "assets_failed), so its picture can show boxes or miss textures. Record again once they load.")
RECORDING_NOTE = (" Rendering a video is not real time and can take minutes: video.png_files counts the frames "
                  "written so far out of video.requested_frames.")
# Ordinary PNGs share the folder and the numbering of a video's frames, so one count cannot measure both.
MIXED_RECORDING_NOTE = (" Rendering a video is not real time and can take minutes. This run also takes ordinary "
                        "PNGs, numbered with the video's frames: video.video_png_files counts the video's own "
                        "files written so far out of video.requested_frames, and video.png_files every PNG out of "
                        "video.requested_png_files.")
UNSPLIT_RECORDING_NOTE = (" Rendering a video is not real time and can take minutes. This run also takes ordinary "
                          "PNGs and the video's own files could not be counted, so nothing here measures the "
                          "video: video.requested_frames is the video's alone, and video.png_files (when present) "
                          "counts every PNG out of video.requested_png_files.")
FRAME_FILE = re.compile(r"frame-[0-9]{3,4}\.png")
PICTURE_ONLY_HINT = ("steps_ok is true: no step failed. ok is false because the picture lacks what missing and missing_ui list in "
                     "each capture. Do not treat it as a game failure, nor the picture as complete.")
TEXT_HINT = ("The picture has no interface text: no font for it was found. missing_ui names each one. Text is drawn "
             "with the fonts of the Roblox Studio installed on this computer.")
PREVIEW_FIELDS = ("summary", "asset_summary", "worker_retired", "assets_failed_no_id", "assets_failed_no_id_omitted",
                  "partial", "crashed", "exit_code", "exit_code_hex", "timed_out",
                  "failure_kind", "stop_reason", "memory_mb", "elapsed_ms", "timeout_ms", "os_diagnostic",
                  "queue_ms", "queue_reason", "prepare_ms", "worker_mode", "worker_peak_bytes", "report_id",
                  "last_step", "failed_step", "steps_ok", "stopped", "steps_skipped", "steps_omitted", "kicked", "assets_failed",
                  "asset_auth", "asset_note", "probe_note", "hints", "render_incomplete", "log_incomplete", "video", "log",
                  "place_source", "captures_removed", "perf_id", "asset_failure_run", "asset_failure_count", "asset_retry_count",
                  "asset_failures_truncated", "asset_access",
                  "asset_scope", "asset_failures_reset", "asset_report", "error")
VIDEO_FIELDS = ("ok", "path", "frames", "fps", "duration_seconds", "requested_fps", "requested_frames",
                "captured_frames", "error")
PREVIEW_VALUE = 1500


def refused_assets(report):
    """How many assets answered 401 and 403. An authorized run counts them in its access report, any other in
    the reasons of its load failures."""
    counts = {"401": 0, "403": 0}
    access = report.get("asset_access")
    reasons = access.get("reasons") if isinstance(access, dict) else None
    why = report.get("assets_failed_why")
    for code in counts:
        if report.get("asset_auth") == "studio":
            detail = reasons.get(f"http_{code}") if isinstance(reasons, dict) else None
            if isinstance(detail, dict) and type(detail.get("count")) is int:
                counts[code] = detail["count"]
        elif isinstance(why, dict):
            counts[code] = sum(count for reason, count in list(why.items())[:64]
                               if type(count) is int and count > 0 and isinstance(reason, str)
                               and re.fullmatch(rf"(?i)(?:cached: |cached_)?http[ _]{code}", reason))
    return counts


def _server_invokes(steps, default_side):
    return tuple(i for i, step in enumerate(steps[:200], 1)
                 if isinstance(step, dict) and step.get("on", default_side) == "server"
                 and isinstance(step.get("run"), str) and re.search(r":\s*Invoke\s*\(", step["run"]))


def play_hints(report, preload_steps=(), invoke_steps=()):
    """Names a known dead end and what to do about it. Reads the failed steps, the probe, the game's own errors
    and the asset counters, never the output."""
    def strings(source):
        return [value[:4000] for value in (source.values() if isinstance(source, dict) else [source])
                if isinstance(value, str)]

    steps = report.get("steps") if isinstance(report.get("steps"), list) else []
    failed = [text for step in steps[:200] if isinstance(step, dict) and step.get("ok") is False
              for text in strings(step)] + strings(report.get("probe"))
    errors = report.get("errors") if isinstance(report.get("errors"), list) else []
    hints = []
    if "probe_note" not in report and any("PluginOrOpenCloud" in text
                                          for text in failed + [t for e in errors[:50] for t in strings(e)]):
        hints.append(SCRIPT_SOURCE_HINT)
    if report.get("failed_step") in preload_steps or any("PreloadAsync" in text for text in failed):
        hints.append(PRELOAD_HINT)
    if report.get("failed_step") in invoke_steps:
        reason = report.get("reason")
        if ((isinstance(reason, str) and "still running after" in reason)
                or any(isinstance(s, dict) and s.get("i") == report["failed_step"]
                       and s.get("ok") is False and "still running after" in str(s.get("why", "")) for s in steps[:200])):
            hints.append("Check that the server has an OnInvoke handler. Ordinary Play shares client-created objects "
                         "with the server. To check visibility, use a local file with isolated replication.")
    refused = refused_assets(report)
    retry = report.get("asset_failure_run") and report.get("asset_retry_count")
    excluded = False
    visual = report.get("visual")
    shots = visual.get("captures") if isinstance(visual, dict) else None
    shots = [shot for shot in shots if isinstance(shot, dict)] if isinstance(shots, list) else []
    no_files = TEXT_HINT if any(map(play_assets.text_not_drawn, shots)) else None
    if sys.platform == "linux" and (no_files or any(shot.get("sky_missing") for shot in shots)):
        from .linux import text_problem
        no_files = text_problem() or no_files
    if no_files:
        hints.append(no_files)
    if report.get("asset_auth") == "studio":
        reasons = report.get("asset_access", {}).get("reasons", {})
        scope = report.get("asset_scope", {})
        if reasons.get("http_429"):
            hints.append("Asset requests were rate limited (HTTP 429). Wait before retrying.")
        if scope.get("byte_limit") or reasons.get("byte_limit"):
            hints.append("byte_limit reached. Narrow asset_paths or increase asset_bytes within 2 GiB.")
        if scope.get("time_limit") or reasons.get("time_limit"):
            hints.append("time_limit reached. Seed a smaller selection or adjust asset_timeout (up to 900 s).")
        if reasons.get("timeout"):
            hints.append("An individual asset request timed out. Check the connection before retrying.")
        if reasons.get("pending"):
            hints.append("Some assets were still pending at capture time.")
        if scope.get("outside") or reasons.get("outside"):
            excluded = True
            hints.append("IDs outside the saved scope were not requested. Check asset_scope and the saved source.")
        if report.get("asset_report", {}).get("by_tier", {}).get("skipped") or reasons.get("not_selected"):
            excluded = True
            hints.append("not_selected IDs were excluded by the selection. Check asset_paths and asset_rest.")
        if retry:
            hints.append('Resume with seed_assets, from_run=asset_failure_run and asset_auth="studio". '
                         'Repeat the same source and selection. Access is verified again.')
        if refused["403"]:
            hints.append(ASSET_403_HINT.format(count=refused["403"]))
        if refused["401"]:
            hints.append(ASSET_401_HINT.format(count=refused["401"]))
    elif any(refused.values()) or report.get("render_incomplete") is True and not no_files or (
            report.get("assets_failed") and isinstance(report.get("visual"), dict)):
        hints.append(ASSET_GUEST_HINT)
    if retry and report.get("asset_auth") != "studio":
        hints.append('Retry transient failures with seed_assets, the same source, asset_auth="studio" and '
                     'from_run=asset_failure_run. Only authorized assets in scope are eligible.')
    if report.get("asset_failures_truncated"):
        hints.append("The failure log is partial. Only recorded recoverable failures can be retried.")
    if report.get("steps_ok") is True and report.get("render_incomplete") is True:
        hints.append(PICTURE_ONLY_HINT)
    if isinstance(report.get("visual"), dict) and report["visual"].get("first_frame_complete") is False:
        visual = report["visual"]
        if any("No Vulkan driver works here" in text for text in failed):
            from .linux import vulkan_problem
            hints.append(vulkan_problem() or "The installed Vulkan driver does not start here. The error of the failed "
                         "step names the packages that work without a graphics card.")
        elif no_files:
            pass  # Said above, and waiting does not bring them.
        elif play_assets.waited_for_assets(visual):
            hints.append("The first frame stayed incomplete after waiting. Inspect missing_visible and asset_scope "
                         "for pending downloads, exclusions, access errors or exhausted budgets.")
        elif excluded or any(refused.values()):
            hints.append("The first frame is incomplete. Resolve excluded or refused assets before capturing again.")
        else:
            hints.append("The first frame is incomplete. Try capture.wait_assets=true and inspect asset failures.")
    hints += video_hints(report)
    if hints:
        report["hints"] = hints


def video_hints(report):
    """Says when a video run certifies less than it was asked for. The host measured the file: this compares."""
    video = report.get("video")
    if not isinstance(video, dict):
        return []
    asked, got = video.get("requested_frames"), video.get("captured_frames")
    if video.get("ok") is not True:
        hints = [VIDEO_FAILED_HINT]
        if type(asked) is int and type(got) is int and 0 <= got < asked:
            hints.append(VIDEO_SAMPLES_HINT.format(got=got, asked=asked))
        return hints
    hints = []
    frames, fps, wanted = video.get("frames"), video.get("fps"), video.get("requested_fps")
    if (type(frames) is int and type(asked) is int and all(type(rate) in (int, float) for rate in (fps, wanted))
            and (frames != asked or abs(fps - wanted) > 1e-6)):
        hints.append(VIDEO_RATE_HINT.format(frames=frames, fps=fps, asked=asked, wanted=wanted))
    if report.get("render_incomplete") is True or report.get("assets_failed"):
        hints.append(VIDEO_ASSETS_HINT)
    return hints


def capture_advice(steps):
    """Puts numbers on a capture request the host refused. It reads the request and decides nothing."""
    from . import play_video, playtest
    clock, most = play_video.HZ, play_video.MAX_FRAMES

    def real(value):
        return type(value) in (int, float) and 1e-9 <= value <= 1e9

    plain = filmed = 0
    seconds = 0.0
    for i, step in enumerate(steps[:200] if isinstance(steps, list) else (), 1):
        shot = step.get("capture") if isinstance(step, dict) else None
        if shot is None:
            continue
        times = step.get("times", 1)
        if not isinstance(shot, dict) or shot.get("video") is not True:
            plain += int(times) if real(times) else 1
            if plain > playtest.MAX_CAPTURES:
                return (f"PNG-only capture steps stay at {playtest.MAX_CAPTURES} frames a run. A longer sequence is a "
                        f'video: {{"capture": {{"video": true, "fps": {clock}, "duration": 2}}}} records up to {most} '
                        f"frames ({most / clock:g} s at {clock} fps) and keeps every PNG for a day.")
            continue
        fps, every, duration = shot.get("fps"), step.get("every"), shot.get("duration")
        if real(fps) and fps > clock:
            return (f"Step {i}: Play advances {clock} times per second of game time, so a second has {clock} distinct "
                    f"frames at most. Use fps={clock} or less. A higher rate could only repeat frames.")
        if real(fps) and real(every) and abs(fps * every - 1) > 1e-8:
            return (f"Step {i}: fps={fps:g} takes a frame every {1 / fps:.6g} s of game time, and every={every:g} "
                    f"takes {1 / every:.6g} a second. Both set the cadence, and no frame is repeated, dropped or "
                    f"interpolated to reconcile them. Remove every to record {fps:g} frames a second, or remove fps "
                    "to keep the cadence of every.")
        rate = fps if real(fps) else 1 / every if real(every) else 15 if shot.get("preview") is True else 30
        count = times
        if real(duration):
            exact = duration * rate
            count = round(exact)
            if abs(exact - count) > 1e-7:
                lower = int(exact)
                fewer = f"times={lower} or " if lower else ""
                return (f"Step {i}: {duration:g} s at {rate:g} fps is {exact:.6g} frames. Give the step {fewer}"
                        f"times={lower + 1} in place of duration, or a duration that is a whole number of frames "
                        "(frames / fps).")
        if type(count) is int and 0 < count <= 10 ** 9:
            filmed += count
            seconds += count / rate
    if filmed and (filmed + plain > most or seconds > most / clock + 1e-8):
        return (f"This asks for {filmed + plain} frames, {filmed} of video over {seconds:.6g} s of game time. One run "
                f"records at most {most} frames and {most / clock:g} s: record a longer sequence as several runs.")
    return ""


def video_request(a):
    """What a video run asked for, from the host's own plan. None for PNG-only captures. A run that also takes
    ordinary PNGs carries the files of the whole run and, for recording_progress alone, the names of the video's."""
    from . import play_video, playtest
    clip = play_video.plan(a.get("steps"), playtest.capture_plan(a))
    if clip is None:
        return None
    frames = len(clip.frames)
    asked = {"requested_frames": frames, "requested_fps": clip.rate, "game_seconds": round(frames / clip.rate, 6)}
    if clip.total != frames:
        # The host names capture N frame-%03d.png, ordinary or not: only the plan tells whose a file is.
        asked.update(requested_png_files=clip.total,
                     video_files=frozenset(f"frame-{number:03}.png" for number in clip.frames))
    return asked


def recording_progress(recording):
    """A running video: what was asked and how many frame files exist so far. Names only, nothing is opened.
    png_files counts every frame file. Beside ordinary PNGs, video_png_files counts those the plan names as
    frames of the video. Neither is cut to its total."""
    progress = {key: value for key, value in recording.items() if key not in ("folder", "video_files")}
    filmed = recording.get("video_files")
    files = own = 0
    try:
        with os.scandir(recording["folder"]) as entries:
            for _, entry in zip(range(4096), entries):
                if FRAME_FILE.fullmatch(entry.name):
                    files += 1
                    own += isinstance(filmed, frozenset) and entry.name in filmed
    except (OSError, KeyError, TypeError):
        return progress
    progress["png_files"] = files
    if isinstance(filmed, frozenset):
        progress["video_png_files"] = own
    return progress


def recording_note(progress):
    """Which count of a running video goes with which total."""
    if "requested_png_files" not in progress:
        return RECORDING_NOTE
    return MIXED_RECORDING_NOTE if "video_png_files" in progress else UNSPLIT_RECORDING_NOTE


def play_preview(report):
    """What a caller needs before paging a large report. Small values are copied whole, never cut."""
    from .playtest import compact_details
    preview = {key: report[key] for key in PREVIEW_FIELDS
               if report.get(key) is not None and len(compact_json(report[key])) <= PREVIEW_VALUE}
    preview.update(compact_details(report, PREVIEW_VALUE))
    problems = report.get("problems")
    if isinstance(problems, dict):
        preview["problems"] = {key: value for key, value in problems.items() if type(value) is int}
    rows = report.get("errors", problems.get("groups") if isinstance(problems, dict) else None)
    # ok can be true beside script errors, so the first ones are told here.
    rows = [row for row in rows if not isinstance(row, dict) or row.get("level", "error") == "error"][:3] if isinstance(
        rows, list) else []
    if rows:
        preview["errors"] = [{key: value[:300] if isinstance(value, str) else value for key, value in row.items()
                              if key in ("message", "script", "line", "count")} if isinstance(row, dict)
                             else str(row)[:300] for row in rows]
    assets = report.get("asset_report")
    if isinstance(assets, dict) and "asset_report" not in preview and isinstance(assets.get("failed"), list):
        preview["asset_report"] = play_assets.short_report(assets, limit=0)
    access = report.get("asset_access")
    if isinstance(access, dict) and "asset_access" not in preview:
        preview["asset_access"] = {key: access[key] for key in ("scope", "total", "authorized", "failed",
                                    "complete", "bytes", "cache_hits", "downloaded") if key in access}
    gaps = report.get("engine_gaps")
    if isinstance(gaps, dict):
        brief = play_assets.short_gaps(gaps)
        if brief:
            preview["engine_gaps"] = brief
    video = report.get("video")
    if isinstance(video, dict) and "video" not in preview:
        brief = {key: video[key] for key in VIDEO_FIELDS
                 if video.get(key) is not None and len(compact_json(video[key])) <= PREVIEW_VALUE // 3}
        if brief:
            preview["video"] = brief
    visual = report.get("visual")
    if isinstance(visual, dict):
        brief = {key: visual[key] for key in ("frames", "frames_at_last_step", "directory", "png_pattern",
                                              "captures_omitted", "missing", "comparison_counts", "video_cost_ms")
                 if visual.get(key) is not None and len(compact_json(visual[key])) <= PREVIEW_VALUE}
        for key in ("waited_ms", "viewport_frames_not_rendered"):
            if type(visual.get(key)) is int and 0 <= visual[key] < 2**32:
                brief[key] = visual[key]
        for key in ("first_frame_complete", "wait_timed_out", "wait_assets_requested"):
            if type(visual.get(key)) is bool:
                brief[key] = visual[key]
        shots = visual.get("captures")
        if isinstance(shots, list) and shots:
            omitted = visual.get("captures_omitted")
            brief["capture_count"] = len(shots) + (omitted if type(omitted) is int else 0)
            paths = [shot.get("path") for shot in (shots[0], shots[-1]) if isinstance(shot, dict)]
            brief["first_and_last"] = [path for path in paths if isinstance(path, str) and len(path) <= 400]
            for key in ("missing_visible", "missing_ui"):
                for shot in shots:
                    if isinstance(shot, dict) and shot.get(key):
                        samples = shot[key][:3]
                        if len(compact_json(samples)) <= PREVIEW_VALUE:
                            brief[key] = samples
                        break
        if brief:
            preview["visual"] = brief
    return preview


def play_answer(run_id, job, wait, full, offset=None, *, tool="play_test"):
    if not wait_for_play(job, wait):
        if job.cancelled:
            return {"running": True, "cancelling": True, "run_id": run_id,
                    "elapsed_seconds": round(job.elapsed()), "note": "Cancellation pending. Poll this run_id again."}
        doing = "Still playing" if tool == "play_test" else "Still preparing"
        queue = getattr(job, "queue_status", None)
        if isinstance(queue, dict) and "position" in queue:
            from . import play_queue
            queue = play_queue.poll(job, queue)
            doing = "Play queue paused" if queue.get("paused") else "Waiting for a Play slot"
        answer = {"running": True, "run_id": run_id, "elapsed_seconds": round(job.elapsed()),
                  "note": f'{doing}. Call {tool} again with run_id="{run_id}" for the report (it waits again), '
                          "or with cancel=true to stop it."}
        if isinstance(queue, dict) and "position" in queue:
            answer["queue"] = queue
        recording = getattr(job, "recording", None)
        if isinstance(recording, dict):
            answer["video"] = recording_progress(recording)
            answer["note"] += recording_note(answer["video"])
        return answer
    return take_play_answer(run_id, job, full, offset)


def _answer_lock(job):
    # A long capture may need several MiB of JSON. Only readers of the same run
    # should wait for it. Always drop PLAY_LOCK before acquiring the per-run lock.
    with PLAY_LOCK:
        if not hasattr(job, "_answer_lock"):
            job._answer_lock = threading.Lock()
        return job._answer_lock


def _forget_play(run_id):
    with PLAY_LOCK:
        PLAYS.pop(run_id, None)


def take_play_answer(run_id, job, full, offset):
    with _answer_lock(job):
        with PLAY_LOCK:
            if PLAYS.get(run_id) is not job:
                raise no_play(run_id)
            job._reading_answer = True
        try:
            return _read_play_answer(run_id, job, full, offset)
        finally:
            with PLAY_LOCK:
                job._reading_answer = False


def _read_play_answer(run_id, job, full, offset):
    if job.cancelled:
        _forget_play(run_id)
        return {"cancelled": True, "run_id": run_id, "elapsed_seconds": round(job.elapsed())}
    if CALLS.gave_up():
        raise ToolError("Poll cancelled. Read this run_id again to retrieve the report.")
    if job.error is not None:
        _forget_play(run_id)
        if isinstance(job.error, (ValueError, RuntimeError, subprocess.TimeoutExpired, OSError)):
            raise ToolError(str(job.error)) from job.error
        raise job.error
    full = full or offset is not None  # a page is of the whole report
    if getattr(job, "answered", None) is not None and not full:
        return job.answered  # the client can have lost it
    if job.report_json is None:
        report = job.result
        text = None
        short, omitted = report, []
        if not job.isolated:
            if getattr(job, "answered", None) is None:
                preload = getattr(job, "preload_steps", ())
                invokes = getattr(job, "invoke_steps", ())
                play_hints(report, preload if isinstance(preload, tuple) else (),
                           invokes if isinstance(invokes, tuple) else ())
            if not full and getattr(job, "seed_only", None) is not True:
                from .play_brief import brief
                short = dict(report)
                repeated = once_per_session(job.root, short, False)
                text = compact_json(report)
                short, omitted = brief(short, functools.partial(told_before, job.root),
                                       size=len(text), original_limits=report["not_covered"] if repeated else None)
                omitted += ["not_covered"] * bool(repeated)
            else:
                once_per_session(job.root, report, full)
        if text is None:
            text = compact_json(report)
        if omitted:
            short = {**short, "run_id": run_id, "omitted": omitted}
        if omitted and len(compact_json(short)) < min(len(text), MAX_OUTPUT - 1000):
            # The rest waits for report="full" as an unread report does, and leaves before any of those.
            if not told_before(job.root, "omitted"):
                short["note"] = 'play_test with this run_id and report="full" returns the omitted parts (kept 30 minutes).'
            with PLAY_LOCK:
                job.answered = short
            return short
        if len(text) <= MAX_OUTPUT:
            _forget_play(run_id)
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
        else:
            # The verdict, the warnings and where the files are, so that paging is only for the details.
            preview = play_preview(report)
            job.result.update({key: value for key, value in preview.items() if key not in job.result})
            job.result["omitted"] = [key for key in report if key != "ok" and preview.get(key) != report[key]]
    if offset is None:
        return job.result
    text = job.report_json
    if offset >= len(text):
        raise ToolError("report_offset must be less than total_chars")
    end = min(offset + (MAX_OUTPUT - 500) // 2, len(text))  # quotes and backslashes can double
    if end == len(text):
        _forget_play(run_id)
    return {"run_id": run_id, "report_offset": offset, "report_json": text[offset:end],
            "next_offset": end if end < len(text) else None, "total_chars": len(text)}


def play_arguments(a):
    from . import playtest
    if any(isinstance(key, str) and key.startswith("replication_v") for key in a):
        raise ToolError("replication_v1 is internal. Use replication with a local file and steps.")
    if "validate_only" in a:
        flag(a, "validate_only")
        if "replication" in a:
            raise ToolError("validate_only is unavailable with replication")
        if "run_id" in a or "report_offset" in a or a.get("cancel") is True:
            raise ToolError("validate_only is only available when starting a new play_test")
    try:
        play_options.validate(a)
        if "replication" in a:
            return replication.normalize(a), False
    except ValueError as error:
        raise ToolError(str(error)) from error
    if any(k in a for k in ("binary", "_binary", "executable")):
        raise ToolError("play_test does not accept an executable argument")
    unknown = a.keys() - TOOLS["play_test"][2].keys()
    if unknown:
        raise ToolError(f"Unsupported play_test field: {next(iter(unknown))}")
    try:
        a = playtest.asset_options(a)  # asset_account is another name for asset_auth. Two values that differ are refused.
    except ValueError as error:
        raise ToolError(str(error)) from error
    flag(a, "force")
    if "report" in a and a["report"] not in ("short", "full", "verdict"):
        raise ToolError("report must be short, verdict or full")
    if "mode" in a and a["mode"] not in ("edit", "play", "check"):
        raise ToolError("mode must be edit, play or check")
    if a.get("mode") == "check" and any(a.get(key) for key in (
            "asset_auth", "seed_from_real", "seed", "profile", "reset_profile", "perf", "allow_http")):
        raise ToolError("mode=check does not support assets, profiles, seeds, perf or HTTP")
    scripts = a.get("local_scripts", False)
    if type(scripts) is not bool and not isinstance(scripts, list):
        raise ToolError("local_scripts must be a boolean (true or false) or a list of script paths")
    if "asset_auth" in a:
        # Refused here, before any export, download or data store read.
        if type(a["asset_auth"]) is not str or a["asset_auth"] != "studio":
            raise ToolError('asset_auth must be "studio" or omitted')
        if any(a.get(field) for field in ("allow_http", "seed_from_real", "seed")):
            raise ToolError("asset_auth requires local saves without seeds or game HTTP")
    try:
        captures = playtest.capture_plan(a)
    except ValueError as error:
        # The host refuses. The numbers of this request are added so that the caller can fix it in one go.
        advice = capture_advice(a.get("steps"))
        raise ToolError(f"{str(error).rstrip('.')}. {advice}" if advice else str(error)) from error
    if "run_id" in a or "report_offset" in a or a.get("cancel") is True:
        if captures:
            raise ToolError("capture steps are only available when starting a new play_test")
        if a.keys() & ASSET_OPTIONS.keys():
            raise ToolError("Asset options are only available when starting a new play_test")
        if "force" in a or a.get("mode") == "check":
            raise ToolError("force and mode=check are only available when starting a new play_test")
        for field in ("perf", "strict_apis", "asset_auth"):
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
        with PLAY_LOCK:
            if PLAY_STARTING.get(root):
                raise ToolError("A Play is being prepared. Use the exact run_id instead of last.")
            jobs = project_plays(root)
            if any(getattr(job, "_reading_answer", False) is True for job in jobs.values()):
                raise ToolError("A Play report is being read. Use the exact run_id instead of last.")
        if len(jobs) > 1:
            # Callers of one server look alike, and the newest run may be someone else's.
            raise ToolError(f'{len(jobs)} play tests are pending in this workspace, so "last" could read or cancel '
                            "another caller's run. Use the exact run_id that each launch returned.")
        run_id, job = next(iter(jobs.items()), (selector, None))
    else:
        with PLAY_LOCK:
            run_id, job = selector, pending_plays().get(selector)
    if job is not None and isinstance(target, Catalog):
        alias = None
        if job.isolated:
            target = target.isolated_workspace(a)
        elif project is not None:
            target = target.game(project)
            route = a.get("place", "")
            if "/" in route:
                alias = route.split("/", 1)[1]
        else:
            target, alias = target.route(a.get("place"))
        if alias is not None:
            if not alias:
                raise ToolError("Choose a place with project/alias.")
            target.place(alias)
    if job is None or job.root != Path(target.root).resolve():
        raise no_play(selector)
    return run_id, job


def validate_play(game, a, *, visual=None, step_cache=None):
    """Check a Play request against the local workspace without preparing its source."""
    from . import play_inputs, play_preflight, playtest
    try:
        report = play_preflight.check(a, workspace=game.root, visual=visual, step_cache=step_cache)
        key = None
        if not a.get("file") or a.get("place") or a.get("seed_from_real"):
            key = game.place(a.get("place"))
        if a.get("seed_from_real") and not (a.get("seed") or play_setting(game, "seed", None)):
            raise ToolError("seed_from_real needs seed entries or play_test.seed in studio-workflow.json")
        if a.get("source") == "last":
            playtest._replication_file(game.state / "play" / f"{key}-last.rbxl", "source=last")
        scripts = a.get("local_scripts")
        if scripts:
            folder = Path(game.root) / "studio" / key / "Files"
            for directory in (folder.parent.parent, folder.parent, folder):
                play_inputs._inspect(directory, True)
            if isinstance(scripts, list):
                size = 0
                checked = {folder}
                for path in play_inputs.script_paths(scripts, key):
                    for parent in reversed(path.parents):
                        directory = folder / parent
                        if directory not in checked:
                            play_inputs._inspect(directory, True)
                            checked.add(directory)
                    size += play_inputs._inspect(folder / path, False).st_size
                    if size > play_inputs.MAX_BYTES:
                        raise ToolError("local_scripts exceeds the 128 MiB snapshot limit")
    except ValueError as error:
        raise ToolError(str(error)) from error
    except OSError:
        raise ToolError("Could not inspect local_scripts. Check the selected place and script paths.") from None
    return {**report, "validate_only": True}


def tool_play_test(game, a):
    a, visual = play_arguments(a)
    if a.get("validate_only"):
        return validate_play(game, a, visual=visual)
    wait = play_wait(a, game)
    cancel = flag(a, "cancel")
    offset = a.get("report_offset")
    if "report_offset" in a and (type(offset) is not int or offset < 0 or not a.get("run_id") or cancel):
        raise ToolError("report_offset needs a run_id and a nonnegative integer, without cancel")
    if "run_id" in a:
        run_id, job = select_play(game, a)
        # Large seed reports use play_test for paging only.
        if getattr(job, "seed_only", False) is True and (
                offset is None or a["run_id"] == "last" or job.report_json is None):
            raise no_play(a["run_id"])
        if isinstance(game, Catalog) and a.get("wait") is None:
            wait = getattr(job, "default_wait", wait)
        if cancel:
            with _answer_lock(job), PLAY_LOCK:
                if PLAYS.get(run_id) is not job:
                    raise no_play(run_id)
                if job.done.is_set() and isinstance(job.result, dict) and not job.cancelled:
                    del PLAYS[run_id]
                    reply = {"run_id": run_id, "cancelled": False, "discarded": True,
                             "note": "Play already finished. The report was discarded."}
                    if "perf_id" in job.result:
                        reply["note"] += " Its performance reference is still saved."
                    return {**reply, **{key: job.result[key] for key in ("ok", "perf_id") if key in job.result}}
            job.cancel()
            wait = min(10, wait)
        return play_answer(run_id, job, wait, a.get("report") == "full", offset)
    if cancel:
        raise ToolError("cancel needs run_id")
    root = Path(game.root).resolve()
    # Jobs waiting for cross-process admission still count towards the session ceiling.
    limit = play_setting(game, "max_project_plays", MAX_PROJECT_PLAYS)
    with play_slot(root, limit, queued=bool(a.get("queue_wait"))) as started:
        # A saturated waiter budget keeps this launch in line and answers with its handle.
        if visual or not a.get("file") or any(a.get(k) for k in (
                "perf", "seed_from_real", "local_scripts", "script_root", "asset_auth")):
            CALLS.yield_turn()
        if CALLS.gave_up():
            raise ToolError("play_test was cancelled")
        flag(a, "strict_apis")
        job = start_kiu_play(game, a, visual=visual)
        job.root = root
        job.default_wait = play_wait({}, game)
        job.isolated = "replication" in a
        job.report_json = None
        steps = a.get("steps") if isinstance(a.get("steps"), list) else []
        job.preload_steps = tuple(i for i, step in enumerate(steps[:200], 1) if "PreloadAsync" in str(step))
        job.invoke_steps = _server_invokes(steps, a.get("on", "server"))
        run_id = f"run-{os.urandom(12).hex()}"
        with PLAY_LOCK:
            PLAYS[run_id] = job
            started()
    answer = play_answer(run_id, job, wait, a.get("report") == "full")
    if CALLS.gave_up():
        raise ToolError("play_test was cancelled")
    return answer


def use_workspace_binary(root, request):
    from . import playtest
    if os.environ.get("STUDIOWORKFLOW_PLAY_TEST"):
        return
    binary = playtest.workspace_binary(root)
    if binary.is_file():
        request["_binary"] = str(binary)


def start_play(request, finish=None, prepare=None, *, captures=None, seed_only=False, workspace=None):
    from . import playtest
    options = {"seed_only": True} if seed_only else {"captures": captures}
    # A cancellation during export or seeding must reach the job before its thread starts.
    return playtest.Job(request, finish, prepare, before_start=lambda job: CALLS.on_give_up(job.abandon),
                        workspace=workspace, **options)


def project_file(game, value, tool):
    """Refuses a place file outside this workspace, or one reached through a link that leads out of it."""
    root = Path(game.root).resolve()
    if type(value) is not str or not value or "\0" in value:
        raise ToolError(f"{tool} needs file: a place file inside this workspace")
    try:
        path = Path(value).expanduser()
        real = (path if path.is_absolute() else root / path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ToolError(f"{tool} found no place file {value} in this workspace") from None
    if root not in real.parents or not real.is_file():
        raise ToolError(f"{tool} only takes a place file inside this workspace ({root})")


def tool_seed_assets(game, a):
    from . import playtest
    unknown = a.keys() - TOOLS["seed_assets"][2].keys()
    if unknown:
        raise ToolError(f"Unsupported seed_assets field: {min(map(str, unknown))}. It prepares assets and nothing else: "
                        "no player, steps or scripts.")
    wait = play_wait(a, game)
    cancel = flag(a, "cancel")
    if "run_id" in a:
        extra = a.keys() - {"run_id", "cancel", "wait", "place"}
        if extra:
            raise ToolError(f"{min(extra)} is only available when starting a new seed_assets")
        run_id, job = select_play(game, a)
        if getattr(job, "seed_only", None) is not True:
            raise no_play(a["run_id"])
        if isinstance(game, Catalog) and a.get("wait") is None:
            wait = getattr(job, "default_wait", wait)
        if cancel:
            with _answer_lock(job):
                job.cancel()
            wait = min(10, wait)
        return play_answer(run_id, job, wait, False, tool="seed_assets")
    if cancel:
        raise ToolError("cancel needs run_id")
    try:
        options = playtest.asset_options(a)
    except ValueError as error:
        raise ToolError(str(error)) from error
    # Never implied: the Studio account's access is used only when the caller names it.
    if type(options.get("asset_auth")) is not str or options["asset_auth"] != "studio":
        raise ToolError('seed_assets needs an explicit asset_auth="studio" (or asset_account="studio"): it reads the '
                        "assets with the access of the Studio account signed in on this computer")
    file, source = options.get("file"), options.get("source")
    if ("file" in options) == ("source" in options) or (file is None and source != "saved"):
        raise ToolError('seed_assets needs one source: file (a place file inside this workspace) or source="saved" '
                        "(the version last saved to Roblox)")
    try:
        selection = play_assets.selection(game.root, options)
    except ValueError as error:
        raise ToolError(str(error)) from error
    area = None
    if file is not None:
        project_file(game, file, "seed_assets")
    else:
        if game.state != Path(game.root) / ".studio-workflow":
            raise ToolError("Capture state must belong to this workspace")
        area = playtest.CaptureArea(game.state / "captures")
    root = Path(game.root).resolve()
    with play_slot(root, play_setting(game, "max_project_plays", MAX_PROJECT_PLAYS), seeding=True) as started:
        CALLS.yield_turn()
        if CALLS.gave_up():
            raise ToolError("seed_assets was cancelled")
        job, held = None, []
        try:
            place = {key: options[key] for key in ("place", "file", "source") if key in options}
            path, _, origin, _, prepare = play_place(game, place, captures=area, hold=held)
            if CALLS.gave_up():
                raise ToolError("seed_assets was cancelled")
            request = {"file": str(path), **selection, **{k: options[k] for k in playtest.ASSET_FIELDS if k in options}}
            use_workspace_binary(game.root, request)

            def finish(job):
                release_saved(held)
                if origin is not None and job.result is not None:
                    job.result["place_source"] = origin

            job = start_play(request, finish, prepare, seed_only=True, workspace=root)
        except (ValueError, RuntimeError, OSError) as error:
            raise ToolError(str(error)) from error
        finally:
            if job is None:
                release_saved(held)
        job.root = root
        job.isolated = False
        job.default_wait = play_wait({}, game)
        job.report_json = None
        run_id = f"run-{os.urandom(12).hex()}"
        with PLAY_LOCK:
            PLAYS[run_id] = job
            started()
    return play_answer(run_id, job, wait, False, tool="seed_assets")


def start_kiu_play(game, a, *, visual=None):
    from . import play_retention, playtest
    if visual is None:
        a, visual = play_arguments(a)
    if a.get("validate_only"):
        raise ToolError("validate_only cannot start a Play job")
    script_root = None
    if "script_root" in a:
        from . import play_script_root
        try:
            script_root = play_script_root.resolve(game.root, a["script_root"])
        except ValueError as error:
            raise ToolError(str(error)) from error
    captures = None
    if visual:
        if not a.get("file") and a.get("source") not in ("saved", "live"):
            raise ToolError('captures need file, source="saved" or source="live". live plays a copy that the connected '
                            'observer exports. source="saved" plays the version last saved to Roblox without connect, '
                            "and local_scripts adds the script edits it does not have yet.")
        # user only names the simulated player. Nobody is signed in and no save is read.
        if (any(a.get(k) for k in ("allow_http", "seed_from_real", "profile", "reset_profile", "seed"))
                or a.get("players") is not None):
            raise ToolError("captures require one simulated player without HTTP, profiles or seeds")
        if game.state != Path(game.root) / ".studio-workflow":
            raise ToolError("Capture state must belong to this workspace")
        captures = playtest.CaptureArea(game.state / "captures")
        try:
            captures.inspect(saved=a.get("source") == "saved", assets=False)
        except (ValueError, OSError) as error:
            raise ToolError(f"Cannot use capture directories: {error}") from error
        for _, reference in playtest.capture_plan(a).values():
            if reference:
                captures.refresh(reference["run"])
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
    held = []
    try:
        if "replication" in a:
            # The host checks the path without following links and owns the wire envelope.
            path = Path(game.root) / Path(a["file"]).expanduser()
            request = {**a, "file": str(path)}
            use_workspace_binary(game.root, request)
            if CALLS.gave_up():
                raise ToolError("play_test was cancelled")
            return start_play(request, workspace=game.root)
        path, key, origin, exported, prepare = play_place(game, a, captures=captures, hold=held)
        if CALLS.gave_up():
            raise ToolError("play_test was cancelled")
        request = play_request(a, path)
        if a.get("baseline") or a.get("save_report"):
            request["_scenario_source"] = {
                "source": "file" if a.get("file") else a.get("source", "live"),
                "file": str(path.resolve()) if a.get("file") else None,
                "place": key,
                "place_id": getattr(game, "config", {}).get("places", {}).get(key, {}).get("place_id"),
                "scripts": a.get("script_root", a.get("local_scripts", False)),
                "create_folders": a.get("create_folders", False),
            }
        if plan is not None:
            request.update(mode="play", perf=plan.options)
        playtest.time_limit({name: value for name, value in request.items() if value is not None})
        if script_root is not None or a.get("local_scripts"):
            request["local_scripts"] = str(script_root or local_scripts(game, a, key))
            if isinstance(a.get("local_scripts"), list):
                # Only the listed files play over the place. The host checks each path against this folder.
                request["local_script_paths"] = a["local_scripts"]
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
            seed_place = game.place(a.get("place"))
            prepare_source = prepare

            def prepare(job):
                nonlocal seed_report
                if prepare_source is not None:
                    prepare_source(job)
                job.raise_if_cancelled()
                universe = game.universe(seed_place)
                job.raise_if_cancelled()
                cloud = game.cloud()
                user_id = playtest.resolve_user_id(job.request["user"])

                def read_entry(store, entry_key, scope):
                    job.raise_if_cancelled()
                    return cloud.datastore(universe, "get", store, entry_key, scope)

                seed, seed_report = playtest.read_real_seed(read_entry, entries, user_id)
                job.raise_if_cancelled()
                if not seed:
                    raise ToolError(f"Nothing copied from the real data stores: {seed_report}")
                job.request.update(user=user_id, seed=seed)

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
                release_saved(held)
                if exported is not None:
                    exported.close(job.cancelled)
            if job.result is not None:
                if seed_report is not None:
                    job.result["seeded_from_real"] = seed_report
                if origin is not None:
                    job.result["place_source"] = origin
                removed = play_retention.take_note(game.root)
                if removed:
                    job.result["captures_removed"] = removed

        use_workspace_binary(game.root, request)
        recording = video_request(a) if captures else None
        prepare_inputs = prepare

        def admitted(job):
            if prepare_inputs is not None:
                prepare_inputs(job)
            job.raise_if_cancelled()
            if captures:
                folder = str(captures.new_run())
                job.request["capture_dir"] = folder
                if recording:
                    with job.lock:
                        job.recording = {**recording, "folder": folder}
            play_retention.start(game.root)

        job = start_play(request, finish, admitted, captures=captures, workspace=game.root)
        if recording:
            with job.lock:
                if not hasattr(job, "recording"):
                    job.recording = {**recording, "png_files": 0}
                    if "video_files" in recording:
                        job.recording["video_png_files"] = 0
        return job
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        raise ToolError(str(error)) from error
    finally:
        if job is None:
            release_saved(held)
            if exported is not None:
                exported.close(cancelled=True)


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


def studio_absent():
    """Why no Studio can open here, or None where one could."""
    if sys.platform != "linux":
        return None
    from . import linux
    return linux.NO_STUDIO


@contextlib.contextmanager
def studio_turn(game, *, read=False):
    if read:
        turn = mcp_route.studio_turn(game)
        if not turn.acquire(timeout=mcp_route.STUDIO_TURN_SECONDS):
            raise ToolError("another call is using it")
    else:
        turn = mcp_route.take_turn(sys.modules[__name__], game)
    try:
        if isinstance(game, Game):
            previous = getattr(game, "_studio_guard", None)
            game._studio_guard = guard = threading.Lock()
        yield
    finally:
        if isinstance(game, Game):
            # A cancellation already copied by the reader can run after another call takes the proxy.
            with guard:
                game._studio_guard = previous
        turn.release()


def tool_studio_tools(game, a):
    with studio_turn(game):
        tools = game.studio_tools(refresh=True)
    if "tool" in a:
        if a.get("names_only"):
            raise ToolError("Choose tool for details or names_only for discovery.")
        for tool in tools:
            if tool["name"] == a["tool"]:
                return {"tools": [tool]}
        raise ToolError("Studio does not advertise this tool. Refresh studio_tools with names_only.")
    if not tools:
        return {"tools": [], "note": studio_absent() or
                "Studio is not running or not connected to StudioMCP. Use studio(action=open) first."}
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


class StudioBusy(ToolError):
    """A window that may hold this place does not respond right now. Nothing was sent."""


class NoStudio(ToolError):
    """No window of this place. mcp_route goes on to the saved copy, so the advice is for studio_call alone."""

    ADVICE = (". Nothing was sent. explorer, get_instance and find_instances read it without Studio, and live_luau or "
              "set_properties edit it while the observer has it. studio action=open opens it and needs the user's approval.")


class NoPlaceYet(ToolError):
    """A window that names neither its place nor itself, as one that is opening does."""


def studio_window(row, sessions, diagnostic):
    key = studio_session_id(row.get("id"))
    if key in sessions:
        raise ToolError("Duplicate studio_id in StudioMCP session list. Check Studio before retrying.")
    if diagnostic:
        row = studio_session.read_identity(row, row, studio_place_id)
    else:
        studio_session.check_identity(row, row, studio_place_id)
        row = studio_session.session_fields(row)
    if "placeId" in row:
        studio_place_id(row["placeId"])
        if (row.get("state") == "Place is not open"
                or "name" in row and (not isinstance(row["name"], str) or not row["name"].strip())):
            raise ToolError("Contradictory Studio place identity.")
    elif not studio_session.start_page(row) and not (isinstance(row.get("name"), str) and row["name"].strip()):
        raise StudioBusy(STUDIO_BUSY) if row.get("responsive") is False else NoPlaceYet(UNIDENTIFIED_WINDOW)
    return key, row


def studio_sessions(game, proxy, *, diagnostic=False, pinned=None, unidentified=None):
    """{studio_id: row}. A row that cannot be verified refuses the call. A call that names its window (pinned) passes
    over another one that has no place yet, and a call that only lists them collects every such row in unidentified."""
    require_studio(proxy, game)
    listing = proxy.call_tool("list_roblox_studios", {})
    require_studio(proxy, game)
    studios = listing.get("studios") if isinstance(listing, dict) else None
    if (not isinstance(studios, list) or not all(isinstance(row, dict) for row in studios)
            or listing.get("nextCursor") or listing.get("error") or listing.get("success", True) is not True
            or listing.get("ok", True) is not True or listing.get("isError", False) is not False):
        raise ToolError("Invalid StudioMCP session list. Check list_roblox_studios.")
    sessions = {}
    for row in studios:
        try:
            key, listed = studio_window(row, sessions, diagnostic)
        except (ToolError, ValueError) as error:
            if unidentified is not None:
                unidentified.append(studio_reply.unidentified(row, error))
            elif pinned is None or row.get("id") == pinned or not isinstance(error, (NoPlaceYet, StudioBusy)):
                raise
            continue
        sessions[key] = listed
    if isinstance(game, Game):
        game._session_summary = mcp_health.session_summary(sessions)
    page = getattr(game, "_studio_listing", None)
    if isinstance(game, Game) and page and not studio_session.start_page(sessions.get(page[0], {})):
        game._studio_listing = None
    return sessions


# The same Play fields that studio_session.play_state reads.
SESSION_FIELDS = (studio_session._IDENTITY | studio_session._STATE_MODE | studio_session._STATE_MODELS | {
    "state", "datamodeltype", "playing", "isplaying", "isinplay", "isplaytesting", "isplaytestrunning",
    "playtestactive", "inplaymode", "isplaymode", "isinplaymode", "isplaytest", "isplaytestactive", "playtestrunning",
    "isrunning", "ispaused", "playstate", "playteststate", "playstatus", "playteststatus", "playmode", "playtestmode",
})


def session_key(row):
    """What makes a listed window the same session in the same mode: identity, place, process and Play state. Memory
    usage and other readings change between two lists of one session. Values keep their type, since False == 0."""
    key = {"responsive": row.get("responsive") is not False}
    for name, value in studio_session.session_fields(row).items():
        field = studio_session.normalized(name)
        if field not in SESSION_FIELDS:
            continue
        if field == "placeid":
            value = studio_place_id(value)
        typed = (sorted((type(item).__name__, str(item)) for item in value) if isinstance(value, list)
                 else (type(value).__name__, value))
        if key.setdefault(field, typed) != typed:
            raise ValueError("Conflicting Studio session fields. Inspect list_roblox_studios. Nothing was sent.")
    return key


UNIDENTIFIED_WINDOW = ("Cannot identify a Studio session without a placeId. Its window may still be opening. Nothing was "
                       "sent. list_roblox_studios shows which one it is, and a call with the arguments.studio_id of "
                       "another window still works.")
SESSION_CHANGED = "Studio session changed during the request. Inspect list_roblox_studios."
STUDIO_BUSY = ("A Studio window is not responding (responsive: false), so nothing was sent. A busy window can be "
               "listed without its place ID, which does not make it another project. Wait, then check "
               "list_roblox_studios again and keep the same studio_id: do not switch to another window.")
STUDIO_BUSY_ELSEWHERE = ("The selected Studio window is not responding (responsive: false) and lists another place "
                         "ID. A busy window can list a place it is leaving, so its current project is "
                         "uncertain. Nothing was sent. Wait, then check list_roblox_studios again and keep the "
                         "same studio_id.")


def responsive_studio(row, name):
    """Only the state read goes to a window that says it is not responding: anything else would have an
    unknown outcome."""
    if row.get("responsive") is False and name != "get_studio_state":
        raise StudioBusy(STUDIO_BUSY)
    return row


def pinned_window(name, selected):
    """The one window that a call depends on. Opening, closing and saving depend on every window."""
    return None if name in studio_session.START | studio_session.TRANSITIONS | {"save_place"} else selected


def select_studio(game, proxy, place_ids, selected, name, local, *, settle=1.5):
    deadline = None
    delays = backoff(0.5, first=0.25)
    while True:
        sessions = studio_sessions(game, proxy, diagnostic=name == "get_studio_state", pinned=pinned_window(name, selected))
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
            elif "placeId" not in row:
                # A busy window can be listed without its place. That is not evidence of another project.
                if row.get("responsive") is False:
                    raise StudioBusy(STUDIO_BUSY)
                raise ToolError("The selected Studio reports no place ID, so it cannot be matched to this project. "
                                "Nothing was sent. Check list_roblox_studios again.")
            elif studio_place_id(row["placeId"]) not in place_ids:
                if row.get("responsive") is False:
                    raise StudioBusy(STUDIO_BUSY_ELSEWHERE)
                raise ToolError("The selected studio_id belongs to another place or project.")
            return responsive_studio(row, name), sessions
        matches = [row for row in sessions.values() if "placeId" in row and studio_place_id(row["placeId"]) in place_ids]
        if len(matches) > 1:
            raise ToolError("Several Studio sessions have this place. Check list_roblox_studios and pass arguments.studio_id.")
        if matches:
            return responsive_studio(matches[0], name), sessions
        if deadline is None:  # Studio may list the place late. Count from the first response.
            deadline = time.monotonic() + settle
        if time.monotonic() >= deadline:
            if any(row.get("responsive") is False for row in sessions.values()):
                # Opening the place again beside a window that may already have it would end one of the two sessions.
                raise StudioBusy("No responsive Studio reports this place, and a Studio window is not responding "
                                 "(responsive: false), which can hide its place ID or list one it is leaving. Nothing "
                                 "was sent and nothing should be opened: wait, then check list_roblox_studios again.")
            raise NoStudio("No open Studio has this place")
        pause(delays, deadline)


STUDIO_PATIENCE = 6.0  # seconds that a studio_call gives a busy window. Only the list is read meanwhile


def awake_studio(patience, name, choose):
    """select_studio, asked again while the window is busy: heavy code or a load often holds it for a few seconds.
    Opening, closing and saving never wait: they act on the windows as they are."""
    if name in studio_session.START | studio_session.TRANSITIONS | {"save_place"}:
        patience = 0
    deadline = time.monotonic() + patience
    delays = backoff(1.0, first=0.5)
    while True:
        try:
            return choose()
        except StudioBusy:
            if time.monotonic() >= deadline or CALLS.gave_up():
                raise
        pause(delays, deadline)


def studio_alias(game, place_id):
    aliases = [alias for alias in game.config["places"] if studio_place_id(game.place_id(alias)) == place_id]
    if len(aliases) != 1:
        raise ToolError("Cannot identify a unique project alias for this Studio place.")
    return aliases[0]


def require_no_observer(game, place_id):
    place = studio_alias(game, place_id)
    status = game.observer_status(place)
    if status.get("state") not in STOPPED_STATES + ("not-started",) or (
            status.get("state") == "not-started" and lease_files(game, place)):
        raise ToolError("Check the Team Create observer and its users. Disconnect it explicitly before continuing.")


def refuse_while_closing(game, place):
    """A close goes on after its call answered. An edit that reaches the window between its save and its end is lost."""
    with edit_owner.PROBE:
        operation = studio_lifecycle.status(game, place)
    if operation["active"] and operation.get("operation") in ("close", "close_place"):
        job = mcp_jobs.running(game.root, place)
        step = f"studio action=wait job_id={job.id}" if job else "status mode=health until that close ends"
        error = ToolError(f"Studio is closing this place, so an edit now could be lost with its window. {mcp_route.NOT_SENT} "
                          f"Next: {step}")
        error.details = {"code": "studio_busy", "action": step}
        raise error


def refuse_unsettled_save(game, place):
    if studio_lifecycle.holds_edits(game, place):
        error = ToolError(f"{observer_save.EDITS_WAIT} {mcp_route.NOT_SENT} {observer_save.SETTLE}")
        error.details = {"code": "save_unconfirmed", "action": observer_save.SETTLE}
        raise error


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


def studio_destination(game, a, args, place_ids, before, current):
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
    for windows in (before, current):
        for row in windows.values():
            if row.get("responsive", True) is not True:
                raise StudioBusy(STUDIO_BUSY)
            if "placeId" in row:
                if studio_place_id(row["placeId"]) == place:
                    raise ToolError("This place is already open. Inspect list_roblox_studios.")
            elif not studio_session.start_page(row):
                raise NoPlaceYet(UNIDENTIFIED_WINDOW)
    if place in place_ids:
        require_no_observer(game, place)
        if not open_guard(game, studio_alias(game, place)).vacant:
            raise ToolError("This place already has a Studio session. No second open was sent.")


def studio_preflight(game, proxy, tools, name, args, row, local, selected, plugin_action, *, edit_only=False):
    if "get_studio_state" not in tools:
        raise ToolError("Studio must advertise get_studio_state to verify this action.")
    studio_session.policy(tools["get_studio_state"])
    probe = {"studio_id": row["id"]}
    studio_session.validate(tools["get_studio_state"], probe)
    require_studio(proxy, game)
    state = proxy.call_tool("get_studio_state", probe)
    require_studio(proxy, game)
    studio_session.check_identity(state, row, studio_place_id)
    props, _ = studio_session.schema(tools[name])
    requested = "Edit" if name in ("save_place", "close_place") else None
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
    current = studio_sessions(game, proxy, pinned=pinned_window(name, selected))
    listed = current.get(row["id"])
    if listed is None or session_key(listed) != session_key(row) or (selected is None and sum(
            "placeId" in entry and studio_place_id(entry["placeId"]) == studio_place_id(row["placeId"])
            for entry in current.values()) != 1):
        # A window that stopped responding during the checks is busy, which is not another session.
        stalled = isinstance(listed, dict) and listed.get("responsive") is False and row.get("responsive") is not False
        raise ToolError(STUDIO_BUSY if stalled else SESSION_CHANGED)
    # The state was read before this list, so it has to agree with the later row as well.
    studio_session.check_identity(state, listed, studio_place_id)
    if studio_session.play_state(listed, state, requested=requested) != (playing, models):
        raise ToolError(SESSION_CHANGED)
    if edit_only and playing:  # the Edit data model stays available during Play
        raise ToolError(mcp_route.IN_PLAY)
    if not local and (plugin_action or name in studio_session.GUARDED - studio_session.PERMISSIONS):
        require_no_observer(game, studio_place_id(row["placeId"]))
    return state


def tool_studio_call(game, a):
    try:
        tool = a.get("tool")
        transition = tool in ("open_place", "close_place", "save_place", "start_stop_play")
        if transition:
            require_confirm(a, f"Studio {tool} requires explicit authorization.")
        with studio_turn(game), contextlib.ExitStack() as stack:
            if transition:
                aliases = [game.place(a["place"])] if a.get("place") else sorted(game.config["places"])
                if tool in ("save_place", "close_place") and ("local_file" in a or len(aliases) != 1):
                    # Lock only the verified target once the Studio ID has been resolved.
                    aliases = []
                for place in aliases:
                    stack.enter_context(studio_operation(game, place, tool))
            return dispatch_studio(game, a, patience=STUDIO_PATIENCE)
    except NoStudio as error:
        error.args = (f"{error}{NoStudio.ADVICE}",)
        raise
    except ValueError as error:
        raise ToolError(str(error)) from error


def dispatch_studio(game, a, *, settle=1.5, edit_only=False, reads=False, patience=0, before_send=None, on_window=None):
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
        raise ToolError(not tools and studio_absent() or
                        f"Studio has no tool {name!r}. Available: {', '.join(tools) or 'none (open Studio first)'}")
    properties, required = studio_session.schema(tools[name])
    plugin_action = studio_session.policy(tools[name])
    selectors = studio_session.MODEL_FIELDS & arguments.keys()
    if len(selectors) > 1:
        raise ToolError("Choose only one data model field. No action was sent.")
    if selectors - properties.keys():
        raise ToolError(f"Unsupported data model selector. Check studio_tools(tool={name!r}). No action was sent.")
    if "list_roblox_studios" in tools:
        studio_session.policy(tools["list_roblox_studios"])
        studio_session.validate(tools["list_roblox_studios"], {})
    transition = name in studio_session.TRANSITIONS | {"save_place", "request_permission_change", "open_plugin"}
    if transition or plugin_action:
        require_confirm(a, f"Studio {name} requires explicit authorization.")
    if name == "list_roblox_studios":
        if arguments:
            raise ToolError("list_roblox_studios takes no arguments.")
        unidentified = []
        sessions = studio_sessions(game, proxy, diagnostic=True, unidentified=unidentified)
        listing = {"studios": [mcp_health.diagnostic_state(row) for row in sessions.values()] + unidentified}
        return {**listing, "note": studio_reply.UNIDENTIFIED_NOTE} if unidentified else listing
    scoped = name in studio_session.SCOPED or plugin_action or local is not None or "list_roblox_studios" in tools
    if EXPECT_PLACE in os.environ and not scoped and name not in mcp_lanes.STUDIO_READS:
        raise ToolError(f"{EXPECT_PLACE} requires Studio to advertise place-scoped sessions.")
    if (scoped or selected) and "studio_id" not in properties:
        raise ToolError("Studio does not advertise studio_id for this tool. No action was sent.")
    if scoped and "list_roblox_studios" not in tools:
        raise ToolError("Studio does not advertise list_roblox_studios. Cannot verify this session.")
    checked = False
    edit_place = None
    if "studio_id" in properties or "studio_id" in required:
        place_ids = studio_place_scope(game, a, selected)
        row, sessions = awake_studio(patience, name, lambda: select_studio(game, proxy, place_ids, selected, name, local,
                                                                           settle=settle))
        arguments["studio_id"] = row["id"]
        if name in ("save_place", "close_place"):
            return studio_place_call(game, proxy, tools, name, arguments, dict(row), local, selected)
        if name == "open_place":
            # Another game may start Play or use more memory meanwhile. The destination is checked on the later list.
            current = studio_sessions(game, proxy)
            if current.keys() != sessions.keys() or session_key(current[row["id"]]) != session_key(row):
                raise ToolError("Studio sessions changed before opening. Check list_roblox_studios.")
            studio_destination(game, a, arguments, place_ids, sessions, current)
        elif name == "list_place":
            game._studio_listing = None
        elif name != "get_studio_state" and (local or name in studio_session.GUARDED or plugin_action
                                             or scoped and studio_session.MODEL_FIELDS & properties.keys()):
            if name in studio_session.EDITS and not local and not reads:
                target = studio_alias(game, studio_place_id(row["placeId"]))
                refuse_while_closing(game, target)
                if not {arguments.get(field) for field in studio_session.MODEL_FIELDS} & {"Server", "Client"}:
                    refuse_unsettled_save(game, target)
                    edit_place = target
            studio_preflight(game, proxy, tools, name, arguments, row, local, selected, plugin_action,
                             edit_only=edit_only)
            if on_window is not None:
                on_window(row)
            checked = True
    if edit_only and not checked:
        raise ToolError("Studio does not say whether it is in Play")
    if not scoped and "datamodel_type" in properties:
        arguments.setdefault("datamodel_type", "Edit")
    if name == "screen_capture" and "capture_id" in properties:  # only a label for the picture
        arguments.setdefault("capture_id", f"ScreenCapture_{time.time_ns() // 1_000_000}")
    if scoped:
        studio_session.validate(tools[name], arguments)
    if name == "execute_luau" and isinstance(arguments.get("code"), str) and "freshRequire" in arguments["code"]:
        # FRESH_REQUIRE has no newline, so error line numbers stay right.
        arguments["code"] = FRESH_REQUIRE + arguments["code"]
    require_studio(proxy, game)
    from . import bridge_instances
    try:
        with bridge_instances.studio_edit(game, edit_place, ToolError):
            if before_send is not None:
                before_send()
            result = send_studio(game, proxy, name, arguments)
    finally:
        if transition or plugin_action:
            game._studio_listing = game._studio_tools = None
    if name == "list_place":
        remember_studio_places(game, a, arguments, result)
    if name == "get_studio_state":
        if isinstance(result, dict):
            result = mcp_health.diagnostic_state(studio_session.read_identity(result, row, studio_place_id))
        if local:
            studio_session.check_local(game.root, row, result, local)
    return result


def studio_place_call(game, proxy, tools, name, arguments, row, local, selected):
    from .studio import MCP_STATES
    if local:
        # File saves and closes must share one lock regardless of the optional cloud alias.
        import hashlib
        place = "file-" + hashlib.sha256(os.fsencode(os.path.normcase(local))).hexdigest()[:27]
        if place in game.config["places"]:
            raise ToolError("Cannot isolate the local Studio file from a configured place.")
    else:
        place = studio_alias(game, studio_place_id(row["placeId"]))
    with studio_operation(game, place, name) as operation:
        if operation.data["operation"] != name or operation.data["phase"] != "starting":
            raise ToolError("A Studio transition is already in progress. Inspect status mode=health.")
        owner = None if local else edit_owner.studio_route(game, place)
        probe = studio_preflight(game, proxy, tools, name, arguments, row, local, selected, False)
        studio_session.validate(tools[name], arguments)
        require_studio(proxy, game)
        if not local and (latest := edit_owner.studio_route(game, place)) != owner:
            raise edit_owner.refusal(latest, ToolError, code="edit_owner_changed")
        try:
            if name == "close_place":
                return send_studio(game, proxy, name, arguments, operation=operation)
            try:
                result = send_studio(game, proxy, name, arguments, operation=operation,
                                     scripts=None if local else observer_save.asked_scripts(game, place))
                require_studio(proxy, game)
                state = MCP_STATES[result["status"]]
                if state not in ("saved", "nothing_new"):
                    operation.finish({"via": "studio-mcp", "state": state, "receipt_confirmed": False})
                    return {"status": result["status"], "receipt_confirmed": False}
                verify_direct_save(game, proxy, row, probe, local, result)
                if not local and (latest := edit_owner.studio_route(game, place)) != owner:
                    raise edit_owner.refusal(latest, code="edit_owner_changed")
                compact_json(result)  # A malformed reply must not clear the guard before MCP can render it.
                operation.verify_record()
                operation.finish({"via": "studio-mcp", "state": state})
                return result
            except Exception:
                error = ToolError("Studio save unconfirmed. Do not repeat the save, close Studio or reconnect. "
                                  + ("Inspect Studio and the file." if local else observer_save.SETTLE))
                error.details = {"code": "save_unconfirmed", "action": str(error)}
                raise error from None
        finally:
            game._studio_listing = game._studio_tools = None


def verify_direct_save(game, proxy, row, probe, local, receipt):
    version = receipt.get("version")
    if (version is not None and (type(version) is not int or version <= 0)
            or not local and receipt["status"] == "Saved" and version is None
            or receipt.get("receipt_confirmed", True) is not True
            or receipt.get("unconfirmed_receipt", False) is not False
            or receipt.get("safe_to_close", True) is not True
            or receipt.get("proof") or receipt.get("via", "studio-mcp") != "studio-mcp"):
        raise ValueError("Invalid Studio receipt")
    expected = {**studio_session.session_fields(probe), **row}
    studio_session.check_identity(receipt, expected, studio_place_id)
    if local:
        studio_session.check_local(game.root, expected, receipt, local)
    if not any(studio_session.normalized(k) in ("id", "studioid", "studioinstanceid") for k in receipt):
        # An unlabelled reply can only be tied back to the original window on this connection.
        current = studio_sessions(game, proxy).get(row["id"])
        if (not current or current.get("responsive") is False or ("placeId" in row) != ("placeId" in current)
                or "pid" in row and row["pid"] != current.get("pid")):
            raise ValueError("Studio session changed during save")
        studio_session.check_identity(current, expected, studio_place_id)
        if local:
            studio_session.check_local(game.root, expected, current, local)


def direct_save_receipt(reply, text):
    from .studio import MCP_STATES

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate Studio save receipt field")
        return fields

    if reply.keys() - {"structuredContent", "content", "_meta", "isError"}:
        raise ValueError("Unexpected Studio save envelope")
    if "structuredContent" in reply:
        value = reply["structuredContent"]
        if text.lstrip().startswith(("{", "[")):
            other = json.loads(text, object_pairs_hook=unique_fields)
            if (other != value or not isinstance(other, dict)
                    or any(type(other[key]) is not type(value[key]) for key in other)):
                raise ValueError("Conflicting Studio save receipts")
    else:
        value = json.loads(text, object_pairs_hook=unique_fields)
    if (not isinstance(value, dict) or not isinstance(value.get("status"), str)
            or value["status"] not in MCP_STATES or value.get("isError", False) is not False):
        raise ValueError("Invalid Studio save receipt")
    return value


def send_studio(game, proxy, name, arguments, *, operation=None, scripts=None):
    if name in ("save_place", "close_place") and operation is None:
        raise ToolError("Saving or closing requires a verified target and a lifecycle operation.")
    if name == "save_place":
        operation.update("saving", scripts=scripts)
    try:
        return send_verified_studio(game, proxy, name, arguments)
    except (ToolError, RuntimeError, ValueError) as error:
        error.sent = True  # nothing before this point has left, and nothing after it can be repeated
        raise


def studio_refusal(name, text):
    message, details = studio_reply.refusal(name, text)
    error = StudioRefusal(message)
    error.details = details
    return error


def send_verified_studio(game, proxy, name, arguments):
    from .studio import StudioMCPError, state_error, tool_value, _validate_mcp_result
    try:
        result = proxy.request("tools/call", {"name": name, "arguments": arguments})
    except StudioMCPError as error:
        raise studio_refusal(name, studio_reply.protocol_error(name, str(error))) from None
    except (OSError, RuntimeError, ValueError):
        if isinstance(game, Game) and game._studio is proxy:
            game.close()
        else:
            with contextlib.suppress(Exception):
                proxy.close()
        raise ToolError("StudioMCP disconnected. Response unconfirmed. Check Studio before retrying the action.") from None
    try:
        _validate_mcp_result("tools/call", result)
    except RuntimeError:
        raise ToolError("Invalid StudioMCP response. Check the selected Studio.") from None
    content = result.get("content") or []
    text = "".join(part.get("text", "") for part in content if part.get("type") == "text")
    if result.get("isError"):
        if name == "get_studio_state":
            raise ToolError(state_error(text))
        if text == "access denied":
            raise StudioRefusal("Studio access denied.")
        raise studio_refusal(name, text)
    if name == "save_place":
        return direct_save_receipt(result, text)
    if name == "get_studio_state":
        # Diagnostic read only. Guarded preflight uses the strict proxy reader.
        try:
            return tool_value(name, result, tolerant=True)
        except StudioMCPError:
            raise ToolError("Studio state unavailable. Check the selected Studio and its dialogs.") from None
        except (RuntimeError, ValueError) as error:
            raise ToolError(str(error)) from None
    value = result.get("structuredContent")
    if not isinstance(value, dict):
        try:
            value = json.loads(text)
        except ValueError:
            value = {"text": collapse_repeats(text)}
    if isinstance(value, dict) and value.get("isError", False) is not False:
        raise StudioRefusal("Studio rejected the request. Inspect the selected Studio and its dialogs.")
    if name in studio_session.CAPTURES and any(part.get("type") == "image" for part in content):
        return studio_session.Capture(value, studio_session.capture_image(content))
    return value


# --- Open Cloud tools ---

def cloud_write(game, place, action, task):
    """A write to Open Cloud, or its preview. What outlasts a call goes on, and its job tells how it ended. The time
    that the call waited in line counts: its client does not know of the line."""
    call = CALLS.current()
    if call is None or not isinstance(game, Game):
        return task()

    def work():
        with CALLS.lent(call):
            return task()
    seconds = max(CALL_SECONDS / 10, call.began + CALL_SECONDS - time.monotonic())
    return mcp_jobs.answer(game.root, place, action, work, seconds, CALLS, "Open Cloud")


def tool_cloud_luau(game, a):
    place = game.place(a.get("place"))
    if a.get("task"):
        return game.cloud().poll_luau(a["task"])
    script = a.get("script")
    if not script and a.get("file"):
        from .cli_input import text_of
        script = text_of(Path(a["file"]).read_bytes(), a["file"])
    if not script:
        raise ToolError("give script (Luau source) or file")
    require_confirm(a, "cloud_luau runs this code on a Roblox server with the real data stores of the game.",
                    place_id=game.place_id(place), version=a.get("version"), script=script)
    from .opencloud import LUAU_WAIT
    wait = LUAU_WAIT if a.get("wait") is None else float(a["wait"])
    if (call := CALLS.current()) is not None:
        wait = min(wait, call.began + LUAU_WAIT - time.monotonic())
    return cloud_write(game, place, "cloud_luau", lambda: game.cloud().run_luau(
        game.universe(place), game.place_id(place), script, version=a.get("version"),
        timeout_seconds=60 if a.get("timeout") is None else a["timeout"], wait_seconds=wait))


def monetization(kind):
    def tool(game, a):
        place = game.place(a.get("place"))
        action = a.get("action", "list")
        fields = {k: a.get(k) for k in ("name", "description", "price", "isForSale", "isManagedPricingEnabled")}
        if kind == "game-passes":
            fields["isTrialEnabled"] = a.get("isTrialEnabled")

        def task():
            return game.cloud().monetization(kind, game.universe(place), action, a.get("id"), fields,
                                             a.get("image"), a.get("page_token"), a.get("for_sale"))
        if action in ("list", "get"):
            return task()
        if action not in ("create", "update"):
            raise ToolError("action must be list, get, create or update")
        name = kind.replace("-", "_")
        require_confirm(a, f"{name} {action} changes what real players can buy.", id=a.get("id"), **fields, image=a.get("image"))
        return cloud_write(game, place, f"{name} {action}", task)
    return tool


def tool_datastore(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "list_stores")
    if action in ("set", "delete", "increment"):
        require_confirm(a, f"{action} changes live player data.",
                        **{k: a.get(k) for k in ("store", "scope", "key", "value", "amount")})
    if action == "set" and a.get("value") is None:
        raise ToolError("set needs value. Nothing was changed.")
    if action == "increment" and (not float(a.get("amount") or 0).is_integer() or not float(a.get("amount") or 0)):
        raise ToolError("increment needs amount, a whole number other than 0. Nothing was changed.")

    def task():
        return game.cloud().datastore(game.universe(place), action, a.get("store"), a.get("key"), a.get("scope"),
                                      a.get("value"), a.get("prefix"), a.get("page_token"), a.get("limit"), a.get("amount"))
    return task() if action in ("list_stores", "list", "get") else cloud_write(game, place, f"datastore {action}", task)


def tool_messaging(game, a):
    place = game.place(a.get("place"))
    require_confirm(a, "Publishing reaches every live server of the experience.", topic=a.get("topic"), message=a.get("message"))
    if not a.get("topic") or a.get("message") is None:
        raise ToolError("publish_message needs topic and message. Nothing was published.")
    return cloud_write(game, place, "publish_message",
                       lambda: game.cloud().publish_message(game.universe(place), a.get("topic"), a.get("message")))


def tool_experience(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "info")
    if action == "info":
        cloud, universe = game.cloud(), game.universe(place)
        return {"universe_id": universe, "universe": cloud.universe(universe), "place": cloud.place(universe, game.place_id(place))}
    if action == "update_place":
        fields = {k: a.get(k) for k in ("displayName", "description", "serverSize")}
        require_confirm(a, "This changes the public place page.", **fields)
        return cloud_write(game, place, "update_place",
                           lambda: game.cloud().update_place(game.universe(place), game.place_id(place), fields))
    if action == "restart_servers":
        arguments = ["servers-restart", "--place", place]
        if a.get("bleed_minutes") is not None:
            minutes = float(a["bleed_minutes"])
            if not minutes.is_integer() or not 0 <= minutes <= 60:
                raise ToolError("bleed_minutes must be a whole number from 1 to 60 (0 or left out: the servers close at once). "
                                "Nothing was restarted.")
            arguments += ["--bleed-minutes", int(minutes)]
        if flag(a, "confirm"):
            arguments.append("--confirm")
        return cloud_write(game, place, action, lambda: game.cli(*arguments))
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
        return cloud_write(game, place, action, lambda: game.cli(*arguments))
    if action == "publish_history":
        return game.cli("publish-history", "--place", place)
    if action == "key_check":
        return game.cli("key-check")
    raise ToolError("action must be info, update_place, restart_servers, publish, publish_history or key_check")


def tool_badges(game, a):
    place = game.place(a.get("place"))
    action = a.get("action")
    if action == "create":
        if not isinstance(a.get("name"), str) or not a["name"].strip():
            raise ToolError("badges create needs name. Nothing was created.")
        fields = {k: a.get(k) for k in ("name", "description", "image", "expected_cost", "enabled")}
        require_confirm(a, "Creating a badge can spend Robux.", **fields)
        return cloud_write(game, place, "badges create",
                           lambda: game.cloud().create_badge(game.universe(place), **fields))
    if action == "update":
        fields = {k: a.get(k) for k in ("name", "description", "enabled")}
        if a.get("image") or all(value is None for value in fields.values()):
            raise ToolError("update changes name, description or enabled, not the image. Nothing was changed.")
        require_confirm(a, "badges update changes a badge that real players see.", id=a.get("id"), **fields)
        return cloud_write(game, place, "badges update", lambda: game.cloud().update_badge(a.get("id"), fields))
    raise ToolError("action must be create or update")


def tool_bans(game, a):
    place = game.place(a.get("place"))
    action = a.get("action", "list")
    if action in ("ban", "unban"):
        require_confirm(a, f"{action} affects a real player.", **{k: a.get(k) for k in (
            "user_id", "duration_seconds", "display_reason", "private_reason", "exclude_alts")})
    if action == "ban" and a.get("duration_seconds") is not None and float(a["duration_seconds"]) < 1:
        raise ToolError("duration_seconds must be 1 or more. Without it the ban has no end. Nobody was banned.")

    def task():
        return game.cloud().restrictions(game.universe(place), action, a.get("user_id"), a.get("duration_seconds"),
                                         a.get("display_reason"), a.get("private_reason"), a.get("exclude_alts", False),
                                         a.get("page_token"))
    return task() if action in ("list", "get") else cloud_write(game, place, f"bans {action}", task)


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
        return cloud_write(game, place, "packages publish", lambda: game.cli(*arguments))
    raise ToolError("action must be list or publish")


def tool_help(game, a):
    return mcp_tools.help_text(TOOLS, a)


# --- tool catalog ---

S, N, B, O, A = ({"type": "string"}, {"type": "number"}, {"type": "boolean"}, {"type": "object"}, {"type": "array"})
PLACE = {"place": S}  # status says what it is, and a wrong one is answered with the configured names
CONFIRM = {"confirm": {**B, "description": "only when the user asked for it"}}
EXPECT = {"expect": {**S, "description": "observer, studio or status edit_session"}}
EDIT_ROUTE = {**EXPECT, "backend": {**S, "enum": ["auto", "plugin", "studio", "observer"]}}
READ_ROUTE = {"backend": {**S, "enum": [*EDIT_ROUTE["backend"]["enum"], "saved"]},
              "target": {**S, "enum": ["Edit", "Server", "Client"]}, "studio_id": S}
PATH = {"path": {**S, "description": "dotted path, e.g. Workspace.Map.Door (~2 picks a duplicate name). A read also takes a script file path"}}
FILE = {"path": {**S, "description": "script file, relative to studio/<place>/Files"}}
EDITS = {**A, "items": O, "maxItems": 100}
ASSET_OPTIONS = {
    "asset_paths": {**A, "minItems": 1, "maxItems": 128, "uniqueItems": True,
                    "items": {**S, "minLength": 1, "maxLength": 512},
                    "description": "saved subtrees to load first"},
    "asset_rest": {**S, "enum": ["lazy", "skip", "all"], "default": "lazy",
                   "description": "skip needs asset_paths"},
    "asset_bytes": {"type": "integer", "minimum": 1, "maximum": play_assets.MAX_BYTES,
                    "default": play_assets.DEFAULT_BYTES},
    "asset_timeout": {"type": "integer", "minimum": 1, "maximum": play_assets.MAX_TIMEOUT,
                      "default": play_assets.DEFAULT_TIMEOUT},
    "asset_cache": {**S, "enum": ["use", "refresh", "off"], "default": "use"},
    "asset_scope": {**S, "enum": ["saved_static", "place"], "default": "saved_static"},
    "follow_requires": {"type": "integer", "enum": [0, 1], "default": 0},
    "preload_ui": {**B, "default": False},
    "asset_limit": {"type": "integer", "minimum": 1, "maximum": play_assets.MAX_ASSETS},
    "reset_failed_assets": B,
}
REPLICATION = {
    **O, "required": ["mode", "clients"], "additionalProperties": False,
    "description": "Only with file (a trusted disposable place) and steps (run or numeric wait), plus place in a "
                   "catalog. latency_frames: each way at 60 Hz.",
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
    "description": "project/alias, required with multiple projects",
}
PERF = {
    "default": False,
    "description": "measures a scripted Play. baseline: an earlier perf_id.",
    "oneOf": [B, {**O, "additionalProperties": False, "properties": {
        "top": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
        "samples": {"type": "integer", "minimum": 4, "maximum": 32, "default": 8},
        "scripts": {**B, "default": True},
        "memory": {**B, "default": True},
        "physics": {**B, "default": True},
        "baseline": {**S, "description": "Opaque perf_id from this workspace"},
    }}],
}

READ_PATHS = {**A, "minItems": 1, "maxItems": 16, "items": {"oneOf": [
    S, {**O, "required": ["path"], "additionalProperties": False,
        "properties": {**FILE, "start": {"type": "integer", "minimum": 1},
                       "lines": {"type": "integer", "minimum": 1, "maximum": 200}}}]}}
TOOLS = {
    "setup": (tool_setup, "Set up a game folder (default: the folder the agent was opened in): writes "
                          "studio-workflow.json, installs the Studio plugin and starts the sync. Also adds places to "
                          "a game, and in a projects catalog registers it.",
              {"place_id": {**N, "description": "Place ID (roblox.com/games/<id>), not the Universe ID"},
               "alias": {**S, "description": "short lowercase name (default: folder name)"},
               "places": {**S, "description": "several: alias=PLACE_ID,alias2=PLACE_ID"},
               "folder": {**S, "description": "default: the current workspace"},
               "project": {**S, "description": "name in a catalog (default: folder name)"},
               "key_file": {**S, "description": "file with an Open Cloud API key (optional)"},
               "startup": {**B, "description": "start the sync bridge at login"}}),
    "update": (tool_update, "After a version warning and with the user's approval: reinstall this game's Studio "
                            "plugin and skill copy and restart the sync bridge. Leave active Play running. A changed "
                            "plugin loads on the next place open. binaries=true alone is a diagnosis that ends in "
                            "confirmation_required; with confirm=true, after explicit approval, it downloads or "
                            "builds the executables and touches nothing else. Omit restart with binaries.",
               {**PLACE, "restart": B, "binaries": {**B, "const": True}, "confirm": B}),
    "status": (tool_status, "Start here. place is a configured alias, or project/alias in a catalog. Check place_id, "
                            "connection, edit_state, routes and sync. An observer can be live while the sync is offline. "
                            "Check heartbeat_age_seconds and next. A process alone does not identify the Edit owner. "
                            "Use mode=health for diagnostics or full for versions "
                            "and binaries. With bridge_error, offline_reads permits only local reads.",
                {**PLACE, "mode": {**S, "enum": ["health", "full"]}}),
    "connect": (tool_connect, "Reuse Studio or the shared observer. With neither, join Team Create using the Studio "
                              "account. Never use take_over. Leave active Play running. Check routes and edit_state. "
                              "A waiting join continues after timeout. Track job_id with studio action=wait or status. "
                              "For independent work use play_test source=saved or rbxl_query.",
                {**PLACE, "read_only": B,
                 "take_over": {**B, "description": "Only false is accepted."},
                 "timeout": {**N, "minimum": 0, "description": "seconds to wait for the join (default 45, at most "
                                                               f"{CALL_SECONDS})"},
                 "rebuild": {**B, "description": "false joins with the stale binary"}}),
    "disconnect": (tool_disconnect, "Release this session's use of the shared Team Create observer. It stops only "
                                    "when no other session uses it (force=true stops it for everyone, only when the "
                                    "user asked).",
                   {**PLACE, "force": {**B, "description": "stop it for every session"}}),
    "studio": (tool_studio, "Open, save, check or close the place in Roblox Studio. Keep Play running during edits "
                            "and checks, with studio_call on an explicit target. Get separate user approval for each "
                            "action. close can save before quitting: get approval for both save and close. Never "
                            "save or close during Play, never force a quit. open reuses a verified plugin and never "
                            "stops an observer. save asks once for one version, through the live observer "
                            "(via=team-create) or Studio's save tool (via=studio-mcp), and never publishes. "
                            "receipt_confirmed=true with state=saved names the version. An unconfirmed answer may "
                            "have saved: do not ask again, check with saved. resolve_save settles a save "
                            "whose receipt was lost by reading the saved versions, and saves nothing. saved only "
                            "reads. With paths or targets "
                            "it proves by SHA-256 that a saved version holds those files or values (contained). "
                            "Without them it compares times: script_edits is saved, pending, unsettled or none, and "
                            "safe_to_close proves no saved place when it is unsettled or none, nor an instance edit "
                            f"(instance_edits_from_this_server). An open, resolve_save or close over {CALL_SECONDS} s answers "
                            "state=running with a job_id (background=true at once): poll action=wait with it and the "
                            "same place. help topic=studio explains every answer.",
               {**PLACE, "action": {**S, "enum": ["open", "save", "resolve_save", "saved", "close", "wait"]}, "notes": S,
                "background": {**B, "description": "open/close: answer at once"},
                "job_id": S, "wait": {**N, "minimum": 0, "maximum": 50},
                "paths": {"type": "array", "items": S, "maxItems": MAX_SAVED_PATHS,
                          "description": "saved: script files under studio/<place>/Files"},
                "targets": {**A, "minItems": 1, "maxItems": 32,
                            "description": "saved: name segments from the root, class and one stored property or "
                                           "typed attribute each",
                            "items": {**O, "additionalProperties": False, "required": ["path", "class", "type", "expected"],
                                      "oneOf": [{"required": ["property"]}, {"required": ["attribute"]}],
                                      "properties": {"path": {**A, "items": S, "minItems": 1, "maxItems": 32},
                                                     "class": S, "property": S, "attribute": S,
                                                     "type": {**S, "enum": ["Bool", "String", "Int32", "Float64"]},
                                                     "expected": {"oneOf": [B, S, {"type": "integer"}]}}}},
                "version": {**N, "description": "saved: version to read (default: latest)"},
                "sha256": {**S, "description": "saved with one path: expected SHA-256"},
                "reconnect": {**B, "description": "only when separately requested with action=close: rejoin Team "
                                                  "Create after closed or verified not_open. Check reconnected."}}),
    "search": (tool_search, "Search current script files (including unsent edits); observed=true searches the last "
               "place snapshot.", {"query": S, **PLACE, "limit": N, "observed": B}),
    "read_script": (tool_read_script, "Read a script range, or paths for a batch.",
                    {**PLACE, **FILE, "start": N, "lines": N,
                     "paths": {**A, "items": {}, "maxItems": 16,
                               "description": "files, or {path, start, lines} each"}}),
    "read": (mcp_reads.batch, "Read up to 16 script ranges. Each path accepts start and lines.",
             {**PLACE, "paths": READ_PATHS}),
    "place_diff": (mcp_reads.place_diff, "Observed script events. Omit since to get a cursor, then pass it as since.",
                   {**PLACE, "since": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
    "change": (tool_change, "Replace unique text in clean Edit-mode scripts after staged syntax checks. sync must "
                            "match auto_sync. save requires separate approval and confirm=true. Never publishes. "
                            "saved_content confirms only the script hashes at version, receipt_confirmed the "
                            "receipt. After any failure inspect delivery, rollback and saved content before retrying.",
               {**PLACE, "edits": {**A, "minItems": 1, "maxItems": change.MAX_FILES, "items": {
                   **O, "required": ["path", "old", "new"], "additionalProperties": False,
                   "properties": {**FILE, "old": S, "new": S, "sha256": S}}},
                "check": {**S, "enum": ["syntax"]}, "sync": B, "save": B, "publish": {"const": False},
                "timeout": {**N, "minimum": 0, "maximum": 120}, **CONFIRM}),
    "changes": (tool_changes, "Files not known to equal the place, with their state: modified, place_ahead, "
                              "deleted_in_studio, unbased (differs and never sent), local_only (a new file: not in "
                              "the place) or unknown. inventory says whether the place is observed now. An empty "
                              "list proves no file either: wait_synced with paths compares each one. Long lists come "
                              "200 at a time: pass next_offset as offset.",
                {**PLACE, "offset": {**N, "minimum": 0}}),
    "apply": (tool_apply, "Send one held or pending script file now and wait (auto-sync normally does this). force "
                          "overwrites a place-side change and needs confirm. confirmed=false: the place was not seen "
                          "holding the source yet. state=busy: read the operation named in next, do not apply again. "
                          "create=true makes scripts that are only files yet, up to 100 in paths, when the user "
                          "wants them in the place: class from the ending of the file, parents first, each sent "
                          "once. files answers each: created, already_exists, refused (nothing sent) or unknown "
                          "(read it back, never repeat).",
              {**PLACE, **FILE, "paths": {**A, "items": S, "minItems": 1, "maxItems": 100,
                                          "description": "with create=true: the new script files"},
               "create": B,
               "wait": N, "force": B, **CONFIRM}),
    "hold": (tool_hold, "checkout holds a script (no auto-send) for long edits; release drops the hold; rebase "
                        "merges place changes into the local file (keep=local|studio settles a conflict with one "
                        "whole version, the other stays in history; after keep=local call apply); resume retries a "
                        "blocked file. checkout and resume need the place connected (pause_sync works offline).",
             {**PLACE, **FILE, "action": {**S, "enum": ["checkout", "release", "rebase", "resume"]},
              "keep": {**S, "enum": ["local", "studio"]}}),
    "wait_synced": (tool_wait_synced, "After saving script files: wait until the edits are in the live place or "
                                      "rejected for a conflict. Pass every saved file in paths, in one call, however "
                                      "many (none: what changes lists, or nothing_pending=true). Only in_sync and "
                                      "applied mean the place has the file. all_synced is false with any other "
                                      "state: pending, offline, busy (call again after retry_after), blocked (next "
                                      "settles it), unverified, not_found, unknown, and what a save never sends: "
                                      "local_only (a new file: apply create=true), unbased, deleted_in_studio, "
                                      "place_ahead. place_in_sync counts every other file too, null when not known. "
                                      "A saved version is another question: studio action=saved. During Play it "
                                      "returns at once: edits go after Play. check_syntax=true also compiles. "
                                      "offline_wait waits for a sync that dropped for a moment. It never reconnects "
                                      "or takes over anything.",
                    {**PLACE, **FILE, "paths": {"type": "array", "items": S},
                     "timeout": {**N, "description": f"seconds (default and most: {CALL_SECONDS})"},
                     "offline_wait": {**N, "minimum": 0, "maximum": MAX_OFFLINE_WAIT_SECONDS, "default": 0},
                     "check_syntax": B, "details": {**B, "description": "class and hashes of each file"},
                     "offset": {**N, "minimum": 0}}),
    "finish": (tool_finish, "The last call of a script task, in place of check_syntax, wait_synced and verify_sync "
                            "one by one: compiles the saved files, waits for them and proves that the place holds "
                            "the same text. Give every changed file in paths (none: the whole place). "
                            "verdict is in_place, syntax_error, pending, offline or not_in_place, ok is true only "
                            "with that proof, and next is what to do. save=true needs the user's request and "
                            "confirm=true: after in_place it saves once, never repeats it, and compares the saved "
                            f"version by hash. Past {CALL_SECONDS} s it answers a job_id for studio action=wait.",
               {**PLACE, **FILE, "paths": {**A, "items": S},
                "timeout": {**N, "minimum": 0, "description": f"seconds (default and most: {CALL_SECONDS})"},
                "offline_wait": {**N, "minimum": 0, "maximum": MAX_OFFLINE_WAIT_SECONDS},
                "save": B,
                "notes": {**S, "description": "save=true: version note, where the save takes one"}, **CONFIRM}),
    "verify_sync": (tool_verify_sync, "Read-only check that the local files match the last observed place source. "
                                      "in_sync, then the differing files with their sync state, local-only files, "
                                      "scripts without a local file and ambiguous scripts (siblings with the same "
                                      "name, which never sync). full=true lists every ambiguous group and explains "
                                      "each list.",
                    {**PLACE, "limit": {**N, "description": "paths per list (default 20)"}, "full": B}),
    "console": (tool_console, "Studio's Output (print, warn, errors with stack) from Edit, the Play server and the "
                              "Play client. Each call returns only lines new since your previous call (since=0: "
                              "everything kept), repeated lines once with a count. Use it after execute_luau or "
                              "during a Play instead of screenshots.",
                {**PLACE, "level": {"type": "array", "items": {**S, "enum": ["output", "info", "warning", "error"]},
                                    "description": 'e.g. ["error", "warning"]'},
                 "source": {**S, "enum": ["edit", "server", "client"]},
                 "contains": {**S, "description": "text filter"},
                 "since": {**N, "description": "seq cursor (default: your last call)"},
                 "limit": {**N, "description": "distinct lines (default 100, newest kept)"}}),
    "check_syntax": (tool_check_syntax, "Compiles the script files like loadstring, nothing runs, and lists the ones "
                                        "that fail with line and message. Offline. At the end of a "
                                        "task prefer finish, which does this first.",
                     {**PLACE, **FILE, "paths": {"type": "array", "items": S,
                                                 "description": "default: every file"},
                      "limit": {**N, "description": "errors listed (default 50)"}}),
    "rbxl_query": (tool_rbxl_query, "Inspect a .rbxl/.rbxm/.rbxlx/.rbxmx file offline: tree, find, scan, get "
                   "properties, export a subtree as .rbxm, run a Luau script. Use instead of Lune to read a file. "
                   "RUN: code (or script, a .luau file) sees the file as place and game, with the Roblox API for reading "
                   "(GetDescendants, IsA, CFrame math) and print; a Lune script that opens process.args[1] runs as it is. "
                   "place:Query{class=, name=, tag=, under=} lists instances without a loop and one:Read(name) is "
                   "nil, not an error, for a property the class does not have. output has what was printed "
                   "and returned what the script returned, as JSON; truncated and next_offset page the output. It cannot "
                   "change the file or open a second place. "
                   "Paths are dotted names from "
                   "the file's top-level instances (Workspace.Map.Door); duplicate names pick the first and report ambiguous. "
                   "Enums come by name (Enum.Material.Neon); a property the file keeps under another name is found "
                   "anyway (ClockTime is stored as TimeOfDay, Position inside CFrame: stored_as says which). A place of "
                   "hundreds of thousands of instances opens in under a second. "
                   "SCAN: one pass over every instance below under, for what would take a loop in Lune. pattern alone "
                   "finds an asset ID in every stored text, font and ID number, except the properties in not_read: scan "
                   "Source and Attributes by name before calling an asset unused. properties limits it, and Name, "
                   "ClassName, Source, Tags, Attributes (as Name=value) and Attributes.<name> count as properties. Other "
                   "types are matched as get shows them. group_by=match with a capture group counts IDs or words; with "
                   "no properties and no pattern group_by class or parent counts instances. "
                   "total and total_groups cover the whole pass even when truncated, missing names "
                   "properties nothing stores, and note says why nothing matched. "
                   "GET: a script's Source comes only when properties lists it; source_length gives its size either "
                   "way. Text comes in pages of max_chars Unicode characters from offset, both counted in characters, "
                   "never bytes. When more remains, truncated maps each cut property to its total characters, pages "
                   "gives per property offset, returned_chars, total_chars, truncated and next_offset, and "
                   "next_offset is the offset of the next call: repeat with the same properties until next_offset is "
                   "null and join the pages in order. With offset or max_chars the answer always has pages and "
                   "next_offset. A page is never the whole value. decode_attributes=true returns each attribute as "
                   "{type, value} with attribute_status: ok; partial (an entry has error in place of value); "
                   "limit_exceeded or invalid_or_unsupported (the attributes exist and were not read); missing (the "
                   "instance has none); not_selected (properties leaves Attributes out). attribute_pages and "
                   "attribute_next_offset page their strings. A reader too old to page or decode is refused with an "
                   "update notice, and an answer too large for one reply is refused whole, never cut.",
                   {"file": {**S, "description": "place/model file; relative paths resolve against the game folder"},
                    "action": {**S, "enum": ["tree", "find", "scan", "get", "export", "run"],
                               "description": "default tree"},
                    "code": {**S, "description": "run: Luau text, such as return #place:Query{class=\"MeshPart\"}"},
                    "script": {**S, "description": "run: a .luau file in place of code"},
                    "args": {"type": "array", "items": S, "description": "run: process.args from the second one on"},
                    "files": {"type": "array", "items": S, "description": "run: files it may require or read"},
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 50,
                                "description": "run: seconds (default 20)"},
                    "memory": {"type": "integer", "minimum": 256, "maximum": 1024, "description": "run: MB (default 256)"},
                    "path": {**S, "description": "tree: start (default: top level); get/export: the instance"},
                    "name": {**S, "description": "find, scan: case-insensitive substring of the name"},
                    "class": {**S, "description": "find: exact ClassName; scan: IsA"},
                    "under": {**S, "description": "find, scan: only below this path"},
                    "depth": {**N, "description": "tree: levels (default 2)"},
                    "limit": {**N, "description": "tree: nodes (200); find: matches (100); scan: rows (50, up to 1000)"},
                    "properties": {"type": "array", "items": S,
                                   "description": "get, scan: only these properties. Source comes only when "
                                                  "listed here"},
                    "pattern": {**S, "description": "scan: regular expression a value must match. (?i) ignores case; no "
                                                    "look-around or back-references"},
                    "group_by": {**S, "enum": ["value", "match", "class", "property", "parent"],
                                 "description": "scan: counts in place of instances. match counts the first capture "
                                                "group, or the whole match; parent is the child of under it is in, by name"},
                    "context": {**N, "description": "scan: characters around each match (default 60, up to 500)"},
                    # No default key: a client that fills defaults in would send these with another action.
                    "offset": {"type": "integer", "minimum": PAGE_LIMITS["offset"][0],
                               "maximum": PAGE_LIMITS["offset"][1],
                               "description": "get, run: Unicode characters to skip in each text value or the output "
                                              "(default 0). Pass next_offset unchanged for the next page"},
                    "max_chars": {"type": "integer", "minimum": PAGE_LIMITS["max_chars"][0],
                                  "maximum": PAGE_LIMITS["max_chars"][1],
                                  "description": "get, run: characters in one page of each text value "
                                                 f"(default {PAGE_CHARS}) or the output (default 16000)"},
                    "decode_attributes": {**B, "description": "get only: true returns typed attributes ({type, value}) "
                                                              "and attribute_status (default false: undecoded, "
                                                              "and only when properties lists them)"},
                    "out": {**S, "description": "export: .rbxm file to write, inside the game folder"},
                    "overwrite": {**B, "description": "export: replace an existing out file"},
                    **PLACE}),
    "history": (tool_history, "Script events by path, a receipt by operation ID (including instance_request_id), "
                "or recent plugin writes with instances=true. Use next_before as before for older requests.",
                {**PLACE, **FILE, "operation": S, "instances": B, "before": S,
                 "limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
    "pause_sync": (tool_pause_sync, "Pause (paused=true) or resume outbound sync. Only confirm=true sends the "
                   "files saved meanwhile.", {**PLACE, "paused": B, "reason": S, **CONFIRM}),
    "checkpoint": (tool_checkpoint, "Commit the current place scripts to the workspace's local git history.", {**PLACE}),
    "explorer": (tool_explorer, "Tree below path, depth 1-6, class by IsA. Read source and age_seconds. "
                                "Instance reads default to Edit. Server or Client requires Studio MCP and stays "
                                "in Play. Pin studio_id to select a window. full=true keeps paths and zero counts.",
                 {**PLACE, **PATH, "depth": N, "class": S, "limit": N, "full": B, **READ_ROUTE}),
    "get_instance": (tool_get_instance, "Read properties, attributes, tags and script file. Give path or up to "
                     "100 paths. Check source and age_seconds. Pin target and studio_id in Play.",
                     {**PLACE, **PATH, "paths": {**A, "items": S}, "properties": {**A, "items": S}, **READ_ROUTE}),
    "find_instances": (tool_find_instances, "Find by name (substring unless exact) or class. Request properties "
                       "including Attributes and Tags per match. Check source and age_seconds.",
                       {**PLACE, "name": S, "class": S, "under": S, "exact": B, "limit": N,
                        "properties": {**A, "items": S}, **READ_ROUTE}),
    "set_properties": (tool_set_properties, "Edit properties, Name, Parent, Attributes or Tags. Use files for scripts. "
                       "Give path and properties or up to 100 edits. if_properties checks values from get_instance "
                       "for one Studio edit. Inspect delivery and results. Read back and do not repeat the call "
                       "on an unknown result. See help topic=set_properties.",
                       {**PLACE, **PATH, "properties": O, "if_properties": O, "edits": EDITS, **EDIT_ROUTE}),
    "create_instance": (tool_create_instance, "Create under parent. Use apply create=true for new script files. "
                        "Up to 100 edits, parents first. Check delivery and individual results as in set_properties.",
                        {**PLACE, "parent": S, "class": S, "name": S, "properties": O, "source": S, "edits": EDITS,
                         **EDIT_ROUTE}),
    "clone_instance": (tool_clone_instance, "Clone path and descendants in Edit. Defaults to the same parent and name. "
                       "Requires confirm=true. Read back the returned path. Never repeat an uncertain clone.",
                       {**PLACE, **PATH, "parent": S, "name": S, **EDIT_ROUTE, **CONFIRM}),
    "delete_instance": (tool_delete_instance, "Delete path and descendants. confirm is needed every time, including "
                        "your own creations. Up to 100 paths as they were before this call. Check each result.",
                        {**PLACE, **PATH, "paths": {**A, "items": S}, **EDIT_ROUTE, **CONFIRM}),
    "live_luau": (tool_live_luau, "Run code in Edit via observer or Studio MCP. Changes replicate, need confirm "
                  "and must not be repeated after a lost reply. read_only requires an observer scratch copy. "
                  "Stop on scratch_confirmed=false. timeout applies only to the observer.",
                  {**PLACE, "code": S, "read_only": B, "timeout": N, **EXPECT, **CONFIRM,
                   "backend": {**S, "enum": ["auto", "studio", "observer"]}}),
    "play_test": (tool_play_test, 'Headless Play from file, source="saved", "last" (last export) or live '
                                  '(default, needs connect). Local DataStores, HTTP off unless allow_http, never '
                                  'saves or publishes. validate_only checks inputs offline. A plain run ends when '
                                  'probe returns or seconds expire. Scripted Play runs probe after steps. Use one '
                                  'action per step, e.g. {"click":"Buy"}, {"wait":1}, {"run":"return player.Name"} '
                                  'or {"capture":true}. Options include times, every, expect, timeout (default 5 s), '
                                  'on and optional. Steps stop at the first required failure. Luau sees player, '
                                  'gui, character and p1..pN with players. For MP4 use '
                                  '{"capture":{"video":true,"fps":60,"duration":21.6}}. Limits per run include '
                                  '100 PNG captures, 1800 frames and 30 seconds of video. Captures require '
                                  'one player and no allow_http, profile or seeds. Private assets need asset_auth. '
                                  'Use replication with a disposable local file and steps. If running, poll with '
                                  'run_id or add cancel=true. Check steps_ok, kicked, errors, assets_failed and '
                                  'render_incomplete. A failed required step or a kick makes ok false. '
                                  'See help topic=play_test for actions, video, assets and reports.',
                  {**PLACE, "file": S, "replication": REPLICATION, "perf": PERF,
                   "validate_only": {**B, "description": "Offline structural check"},
                   "worker": {**S, "enum": ["auto", "dedicated"]},
                   "task": {**S, "pattern": f"^{play_options.TASK_PATTERN}$"},
                   "queue_wait": {**N, "minimum": 0, "maximum": 600,
                                  "description": "Slot wait in seconds, default 0"},
                   "save_report": {**B, "description": "Return report_id"},
                   "baseline": {**S, "pattern": f"^{play_options.REPORT_PATTERN}$"},
                   "sheet": B,
                   "strict_apis": {**B, "default": False},
                   "source": {**S, "enum": ["live", "saved", "last"],
                              "description": "saved needs the Open Cloud key"},
                   "local_scripts": {"description": "true plays unsent script edits, a list only those paths"},
                   "script_root": {**S, "minLength": 1, "maxLength": 4096},
                   "create_folders": {**B, "description": "Play copy only"},
                   "seconds": {**N, "description": "game time: default 10 (max 300), scripted 300 (max 3600)"},
                   "probe": S, "probe_target": {**S, "enum": ["server", "client"]},
                   "allow_http": B, "profile": S, "reset_profile": B, "limit": N, "seed_from_real": B,
                   "user": {**S, "description": "name or UserId to simulate, never signed in"},
                   **ASSET_OPTIONS,
                   "asset_auth": {**S, "enum": ["studio"]},
                   "asset_account": {**S, "enum": ["studio"],
                                     "description": "same as asset_auth"},
                   "seed": {"type": "array", "items": O,
                            "description": 'e.g. [{"store": "PlayerData", "key": "Player_{user_id}"}]'},
                   "mode": {**S, "enum": ["edit", "play", "check"],
                            "description": "focus-only captures default to edit"},
                   "force": B,
                   "steps": {"type": "array", "items": O, "description": "capture: true or {focus, yaw, pitch, "
                                                                         "padding, from, at, hud, region:[x,y,w,h], "
                                                                         "element, scale, compare, video, fps, "
                                                                         "duration, preview, wait_assets}, with "
                                                                         "times for more frames. capture.compare: "
                                                                         "{run, frame, tolerance, "
                                                                         "max_changed_ratio}, run being an earlier "
                                                                         "visual.captures[].run, not its run_id"},
                   "watch": {"description": "{\"trait\": \"player:GetAttribute('Trait')\"}"},
                   "until": {**S, "description": "Luau condition"},
                   "speed": {"description": '"max" (default) or game seconds per real second'},
                   "real_seconds": {**N, "description": "real-time cap: default 45, 600 when a step records video "
                                                        "(max 600)"},
                   "wait": {**N, "minimum": 0, "maximum": MAX_PLAY_WAIT_SECONDS, "default": PLAY_WAIT_SECONDS,
                            "description": "seconds before answering run_id; not a limit of the run"},
                   "run_id": {**S, "description": '"last": the only pending or unread run, refused while several are '
                                                  "pending"},
                   "report_offset": {"type": "integer", "minimum": 0},
                   "cancel": B,
                   "device": {"description": 'phone [portrait], tablet, pc, laptop, console, "800x600", or a list'},
                   "players": {"description": "how many, or names/UserIds"},
                   "report": {**S, "enum": ["short", "full", "verdict"]},
                   "on": {**S, "enum": ["server", "client"],
                          "description": "where Luau conditions run (default server)"}}),
    "seed_assets": (tool_seed_assets, "Prepare a place's assets for an authorized capture, without Play, scripts, "
                                      "GPU or save: reads what the place names with the access of the Studio account "
                                      "signed in here, into this workspace's cache. Needs an explicit "
                                      'asset_auth="studio" and one source: file, or source="saved" (needs the Open '
                                      "Cloud key). asset_paths puts a screen first, ids or from_run select a subset. "
                                      "Answer: ok (false when some stayed out), asset_access (authorized, failed by "
                                      "reason), asset_scope, asset_note, hints. Then run play_test on the same "
                                      'source with asset_auth="studio": the preparation gives a guest run no access. '
                                      "After wait s it answers running + run_id: call again with it, or with "
                                      "cancel=true.",
                    {**PLACE, "file": {**S, "description": "inside this workspace"},
                     "source": {**S, "enum": ["saved"]},
                     "asset_auth": {**S, "enum": ["studio"]},
                     "asset_account": {**S, "enum": ["studio"], "description": "another name for asset_auth"},
                     **ASSET_OPTIONS,
                     "asset_cache": {**ASSET_OPTIONS["asset_cache"], "enum": ["use", "refresh"]},
                     "ids": {**A, "minItems": 1, "maxItems": play_assets.MAX_ASSETS,
                             "items": {"type": "integer", "minimum": 1, "maximum": play_assets.MAX_ID},
                             "description": "asset IDs in the authorized scope, without from_run"},
                     "from_run": {**S, "pattern": "^run-[a-f0-9]{24}$",
                                  "description": "asset_failure_run whose recoverable failures to retry, without ids"},
                     "wait": {**N, "minimum": 0, "maximum": MAX_PLAY_WAIT_SECONDS, "default": PLAY_WAIT_SECONDS,
                              "description": "seconds to wait before answering run_id"},
                     "run_id": {**S},
                     "cancel": B}),
    "undo": (tool_undo, "Undo or redo instance and live_luau edits in the observer, whose one history every agent and session "
                        "of the place shares. id (undo_id or undo.id in the answer of an edit) takes all steps of that call, "
                        "or its newest steps, and stops at another one's: name it when several agents use this connection. "
                        "Without id: the last edit of this connection, refused when another step is on top. label takes the "
                        "step on top that history shows, whoever made it. Skips what a collaborator changed since.",
             {**PLACE, "action": {**S, "enum": ["undo", "redo", "history"]}, "id": S, "steps": N, "label": S}),
    "studio_tools": (tool_studio_tools, "List live Studio MCP tools: names_only=true for the names, tool for the "
                                        "fields of one (full=true: its schema as Studio sends it).",
                     {**PLACE, "names_only": B, "tool": S, "full": B}),
    "studio_call": (tool_studio_call, "Call one advertised Studio tool. Check list_roblox_studios and "
                                      "get_studio_state. Pin arguments.studio_id during Play, for ambiguous "
                                      "sessions, local files and the start page (list_place/open_place), and "
                                      "explicitly choose arguments.datamodel_type where supported: Edit (default "
                                      "outside Play), Server or Client (temporary). Keep Play running while editing "
                                      "or verifying. Verify effects with a separate read on the same studio_id and "
                                      "target. multi_edit uses Edit, without guaranteed hot reload; "
                                      "freshRequire(moduleScript) in execute_luau bypasses that module's cache. "
                                      "Never save or close during Play. Opening, closing, saving, starting/stopping "
                                      "Play, plugin actions and permission changes each need separate user approval "
                                      "and confirm=true. Re-list sessions after transitions. Never replay an "
                                      "unconfirmed action.",
                    {**PLACE, "tool": S, "arguments": O, **CONFIRM,
                     "template": {**B, "description": "open_place with an ID from the last template page"},
                     "local_file": {**S, "description": "absolute path of a local file already open in Studio"}}),
    "cloud_luau": (tool_cloud_luau, "Run Luau on a Roblox cloud server against the saved place (no Studio; DataModel "
                   "changes are not saved; the DataStores are the real ones, so a script needs confirm). Returns return "
                   "values and logs. One that still runs answers its task: call again with task, never with the script.",
                   {**PLACE, "script": S, "file": S, "version": N, "timeout": N,
                    "wait": {**N, "description": "seconds before answering with task (default and most: 45)"}, "task": S,
                    **CONFIRM}),
    "game_passes": (monetization("game-passes"), "Game passes via Open Cloud: list, get, create, update (name, "
                                                 "description, price, isForSale, image file). create and update need "
                                                 "confirm. list answers ID, name, "
                                                 "price, icon and sale state; get or full=true everything.",
                    {**PLACE, "action": {**S, "enum": ["list", "get", "create", "update"]}, "id": S, "name": S,
                     "description": S, "price": N, "isForSale": B, "isManagedPricingEnabled": B, "isTrialEnabled": B,
                     "image": S, "for_sale": B, "page_token": S, "full": B, **CONFIRM}),
    "developer_products": (monetization("developer-products"), "Developer products via Open Cloud: list, get, "
                                                               "create, update (these two need confirm). list "
                                                               "answers ID, name, price and "
                                                               "sale state; get or full=true everything.",
                           {**PLACE, "action": {**S, "enum": ["list", "get", "create", "update"]}, "id": S, "name": S,
                            "description": S, "price": N, "isForSale": B, "isManagedPricingEnabled": B, "image": S,
                            "for_sale": B, "page_token": S, "full": B, **CONFIRM}),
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
    "badges": (tool_badges, "Badges: create (may spend Robux) or update (name, description, enabled). Both need confirm.",
               {**PLACE, "action": {**S, "enum": ["create", "update"]}, "id": S, "name": S, "description": S,
                "enabled": B, "image": S, "expected_cost": N, **CONFIRM}),
    "bans": (tool_bans, "Experience bans: list, get, ban, unban (ban/unban need confirm).",
             {**PLACE, "action": {**S, "enum": ["list", "get", "ban", "unban"]}, "user_id": S, "duration_seconds": N,
              "display_reason": S, "private_reason": S, "exclude_alts": B, "page_token": S, **CONFIRM}),
    "packages": (tool_packages, "Packages with scripts: list, or publish a version (preview without confirm; offline "
                 "builds it without Studio).", {**PLACE, "action": {**S, "enum": ["list", "publish"]}, "package": S,
                                                    "offline": B, **CONFIRM}),
    "help": (tool_help, "Tool help (topic=play_test, compact=true for fields and examples), guide (topic=pages/save) "
                        "or index (omit topic).", {"topic": S, "compact": B}),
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
                             **(isolated if name == "play_test" else {}),
                             **({"required": ["path", "confirm"]} if name == "clone_instance" else {})}}
            for name, (_, description, properties) in TOOLS.items()]


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str, allow_nan=False)


def render(value):
    text = compact_json(value)
    if len(text) > MAX_OUTPUT:
        return compact_json({"truncated": True, "total_chars": len(text), "preview": text[:(MAX_OUTPUT - 500) // 2],
                             "note": "Narrow the read with filters or a lower limit. Check state before retrying a write."})
    return text


INSTRUCTIONS = ("Load tools in one ToolSearch. In a game folder call status once and match place_id to the requested "
                "game. Without studio-workflow.json call setup with place_id. Scripts: "
                "edit .luau files under studio/<place>/Files, then call finish once with all paths (save=true, "
                "confirm=true if asked). in_place is delivered: no verify_sync or saved after it. A new file creates "
                "no script: apply once with create=true and paths. studio/<place>/Source is a read-only mirror: leave "
                "it out of searches. explorer, get_instance and find_instances answer in any state: read source and "
                "age_seconds. Check routes and pin expect to edit_session. Never repeat a write whose result is "
                "unknown: read the target. On refusal follow Next. "
                "play_test runs without Studio (source=\"saved\" "
                "when Studio has the place open: never take_over a Studio the user works in). Put every check in the "
                "steps of one run; rerun only after a change. In a Studio playtest keep Play running, leave Files/ "
                "alone, use studio_call with arguments.studio_id and arguments.datamodel_type, and never stop Play, "
                "save, close or reconnect. Get separate user approval to open Studio, connect, save or start a Play; "
                "it then counts for this work and place. Ask each time, for the exact target, to clone, delete, overwrite "
                "with force, publish, restart servers, ban, message, change player data, prices, passes or badges, run "
                "cloud code, spend Robux, take over, close Studio or stop a Play. confirm=true only for what was "
                "approved. A subagent reports paths and states and does not save unless asked. play_test wait accepts 0–600 s. "
                "Keep wait and timeout under 50 s on one-minute clients. Prefixes (mcp__plugin_studioworkflow_studioworkflow__ or "
                "mcp__studioworkflow_connector__). Do not register the server again. A StudioWorkflow command named in "
                "CLAUDE.md or AGENTS.md comes first. On \"session expired\" use the other prefix or the CLI with "
                "--root GAME_FOLDER.")


def handle(game, message):
    method = message.get("method")
    if method == "initialize":
        return {"protocolVersion": message.get("params", {}).get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "studioworkflow", "version": "2.0.0"},
                "instructions": mcp_tools.INSTRUCTIONS if mcp_tools.short_list() else INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        listed = game.resolved if isinstance(game, Unconfigured) else game
        return {"tools": mcp_tools.describe(TOOLS) if mcp_tools.short_list() else
                describe(catalog=isinstance(listed, Catalog))}
    if method == "tools/call":
        params = message.get("params", {})
        name, arguments = params.get("name"), params.get("arguments", {})
        if name not in TOOLS and name not in mcp_tools.SHORT:
            raise LookupError(f"Unknown tool {name}")
        try:
            name, arguments = mcp_tools.chosen(TOOLS, name, arguments)
            value = (tool_help(game, arguments) if name == "help" else
                     mcp_brief.shorten(name, arguments, call_tool(game, name, arguments)))
            if isinstance(value, studio_session.Capture):
                if value.image:
                    return {"content": [{"type": "text", "text": render(value.details)}, value.image]}
                value = {"note": "Image omitted. Expected one PNG or JPEG up to 512 KiB.", "details": value.details}
            if (isinstance(value, dict) and value.get("ok") is False and
                    (value.get("code") == mcp_route.UNKNOWN_DETAILS["code"] and ("results" in value or name == "undo") or
                     name == "studio" and value.get("via") == observer_save.VIA or
                     name == "change" and value.get("save_via") == observer_save.VIA)):
                return {"content": [{"type": "text", "text": render(value)}], "isError": True}
            return {"content": [{"type": "text", "text": render(value)}]}
        except Exception as error:
            busy, call = busy_fields(error), next_call(error)
            if index_is_busy(error):
                error = index_busy_error(name)
            # Refusals read the same whichever layer raised them. Any other type is named, since it is a bug.
            from .bridge import ApplyConflict, WorkspaceUnavailable
            refusal = (isinstance(error, (ToolError, ApplyConflict, WorkspaceUnavailable))
                       or type(error) in (ValueError, RuntimeError))
            kind = "ToolError" if refusal else type(error).__name__
            text = f"{kind}: {error}"
            if call and call not in text:
                text += f"{'' if text.endswith('.') else '.'} Next: {call}"
            details = getattr(error, "details", None)
            detail = mcp_health.issue(error, name, code=details.get("code") if isinstance(details, dict) else None,
                                      retry_safe=mcp_transport.retry_safe(name, arguments))
            if call:
                detail["action"] = call
            elif isinstance(details, dict) and details.get("action"):
                detail["action"] = details["action"]
            if isinstance(details, dict) and "instance_request_id" in details:
                identifier = details["instance_request_id"]
                detail["instance_request_id"] = identifier
                text += f" Check history(operation={identifier}) and read back the instance before any new edit."
            if name == "update" and detail["code"] == "confirmation_required" and isinstance(details, dict):
                detail["binaries"] = details.get("binaries", {})
            if isinstance(details, dict) and isinstance(details.get("stopped"), dict) and "phase" in details["stopped"]:
                text += "\nstopped: " + compact_json(details["stopped"])
                text += f"\nmissing: {', '.join(details['missing'])}" if details.get("missing") else ""
            if isinstance(details, dict) and details.get("output") and "output_chars" in details:
                text += f"\nPrinted before the error ({details['output_chars']} characters):\n{details['output']}"
            if busy:
                # A last line of its own, so that a caller can read the pause without parsing the sentence.
                text += "\n" + compact_json(busy)
            return {"content": [{"type": "text", "text": render({"error": text}) if len(text) > MAX_OUTPUT else text}],
                    "isError": True, "_meta": detail}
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


def no_workspace(start):
    """The refusal in a folder that is no game: the games this computer knows, and the command that links one to it."""
    from .diagnostics import command
    from .projects import known_games
    text = f"No studio-workflow.json in {start} or its parents."
    games = known_games(start, workspace_memory().values())
    if not games:
        return ToolError(f"{text} Call the setup tool with the game's place_id to configure this folder (or open the agent "
                         "in a configured game or projects catalog folder).")
    links = [command(start, "projects", "add", game["name"], game["root"], python=sys.executable) for game in games]
    step = links[0] if len(games) == 1 else "Ask which game is meant and run its command from the list. Then repeat the call."
    error = ToolError("\n".join([
        f"{text} Games found on this computer, each with the command that links this folder to it. Ask which one is meant, "
        "run its command and repeat the call:",
        *(f"- {game['name']} ({', '.join(game['places'])}): {link}" for game, link in zip(games, links)),
        "A game that is not listed takes the same command with its own name and folder. For a new game call setup with its "
        "place_id."]))
    error.details = {"code": "workspace_missing", "action": step}
    return error


class Unconfigured:
    """Stands in for Game outside a workspace so tools/list still works."""

    def __init__(self, start):
        self.start = start
        folder = remembered_workspace(start)
        self.resolved = Game(folder) if folder else None

    def refresh(self):
        """The game or catalog this folder got since the server started, so that a link needs no restart."""
        if self.resolved is None:
            found = find_target(self.start)
            self.resolved = found.resolved if isinstance(found, Unconfigured) else found
        return self.resolved

    def __getattr__(self, name):
        raise no_workspace(self.start)

    def close(self):
        if self.resolved is not None:
            self.resolved.close()


class Call:
    __slots__ = ("id", "stop", "abandoned", "turn", "waiting", "began")

    def __init__(self, request_id, turn):
        self.id, self.turn, self.began = request_id, turn, time.monotonic()
        self.stop = None
        self.abandoned = self.waiting = False


class Calls:
    """Tracks notifications/cancelled for each request, by the thread answering it. Tool calls run side by side in
    the order mcp_lanes gives them. A play_test call that waits for its report hands its turn back, so nothing waits
    behind it. A long tool only learns it was cancelled through the reader thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.local = threading.local()
        self.active = []
        self.abandoned = mcp_transport.Cancellations()
        self.waiting = 0

    def _call(self):
        return getattr(self.local, "call", None)

    def current(self):
        """The request this thread answers, or None outside the request loop."""
        return self._call()

    @contextlib.contextmanager
    def lent(self, call):
        """Another thread works for this call: a cancellation reaches it for as long as the call is open."""
        self.local.call = call
        try:
            yield
        finally:
            self.local.call = None

    def plan(self):
        """The mcp_lanes.Plan that this thread's call was admitted with, or None."""
        return getattr(getattr(self._call(), "turn", None), "plan", None)

    def _drop(self, call):
        self.active.remove(call)
        if call.waiting:
            self.waiting -= 1

    def begin(self, request_id, turn=None):
        """False when the request was cancelled while queued. turn (an Event or an mcp_lanes.Ticket) is set once
        the calls behind this one may start."""
        with self.lock:
            if self.abandoned.consume(request_id):
                return False
            if self.abandoned.overflow:
                raise OverflowError("Too many pending cancellations")
            if self._call() is not None:
                self._drop(self._call())
            self.local.call = Call(request_id, turn)
            self.active.append(self.local.call)
            return True

    def end(self):
        with self.lock:
            call, self.local.call = self._call(), None
            if call is None:
                return True
            self._drop(call)
            return not call.abandoned

    def on_give_up(self, stop):
        call = self._call()
        if call is None:
            return
        with self.lock:
            call.stop = stop
            abandoned = call.abandoned
        if abandoned:
            stop()

    def gave_up(self):
        call = self._call()
        return call is not None and call.abandoned

    def cancel(self, request_id):
        if type(request_id) not in (str, int):
            return
        with self.lock:
            calls = [call for call in self.active if call.id == request_id]
            if not calls:
                self.abandoned.record(request_id)
            for call in calls:
                call.abandoned = True
            stops = [call.stop for call in calls if call.stop is not None]
        for stop in stops:
            stop()

    def yield_turn(self):
        """Called before waiting for a Play report. False when too many calls already wait, so this one must
        answer at once. A call made outside the request loop keeps waiting in line."""
        call = self._call()
        if call is None or call.turn is None or call.waiting:
            return True
        with self.lock:
            if self.waiting >= MAX_WAITING_CALLS:
                return False
            call.waiting = True
            self.waiting += 1
        call.turn.set()
        return True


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


def waits_for_play(message):
    params = message.get("params")
    if isinstance(params, dict) and params.get("name") == "play_test":
        arguments = params.get("arguments")
        if isinstance(arguments, dict) and arguments.get("validate_only") is True:
            return False
    return (message.get("method") == "tools/call" and isinstance(params, dict)
            and params.get("name") in ("play_test", "seed_assets"))


def respond(game, message, send, turn=None):
    try:
        try:
            if not CALLS.begin(message["id"], turn):
                return
        except OverflowError:
            send(mcp_transport.cancel_limit(message["id"]))
            return
        reply = None
        try:
            if isinstance(turn, mcp_lanes.Ticket):
                CALLS.on_give_up(turn.wake)
                if turn.turn(CALLS.gave_up):
                    reply = answer(game, message)
            else:
                reply = answer(game, message)
        finally:
            wanted = CALLS.end()
        if wanted:
            send(reply)
    finally:
        if turn is not None:
            turn.set()


# Modules that tools import on first use. Two threads importing a cycle from both ends can see half of a module.
TOOL_MODULES = ("bridge", "studio", "installation", "projects", "bridge_ports", "opencloud", "packages", "rbxl",
                "__main__", "playtest", "play_pool", "play_video", "play_inputs", "saved_content", "performance")
LOADED_MODULES = set()
LOAD_LOCK = threading.Lock()


def load_tool_modules():
    with LOAD_LOCK:
        if not LOADED_MODULES:
            for name in TOOL_MODULES:
                with contextlib.suppress(Exception):  # the tool that needs it reports why
                    importlib.import_module(f"{__package__}.{name}")
            LOADED_MODULES.update(TOOL_MODULES)


def warm_up():
    """What the first calls would otherwise wait for."""
    load_tool_modules()
    with contextlib.suppress(Exception):  # status reports it
        mcp_health.versions(None, [])


def lane_places(target, place, *, studio=False):
    """(project, alias or None, aliases) that a call can change. Without an alias, every place of the project."""
    if isinstance(target, Catalog):
        project, alias = target._select(place, studio=studio)
        if alias:
            return project, alias, [alias]
        root = Path(target._entry(target.projects.read(), project)["root"]).resolve()
        game = target._games.get(project)  # an open Game keeps the configuration it started with
        config = game.config if game is not None and game.root == root else read_config(root)
        return project, None, sorted(config["places"])
    return "", place or None, [place] if place else sorted(target.config["places"])


def call_plan(target, message):
    try:
        if isinstance(target, Unconfigured) and target.resolved is not None:
            target = target.resolved
        params = message["params"]
        return mcp_lanes.plan(params["name"], params.get("arguments", {}), functools.partial(lane_places, target))
    except Exception:  # the call itself says what is wrong with it
        return mcp_lanes.LOST


def answer_requests(game, inbox, send):
    """Tool calls run side by side, each on its own thread, in the order call_plan gives them. Replies carry the
    request id and are written as they finish. Protocol requests are answered here at once. Outside a workspace
    every call is refused or is the setup that the next one needs, so those stay in line."""
    lanes = mcp_lanes.Lanes()

    def run(message, ticket):
        load_tool_modules()
        # The client may be gone by the time a call ends.
        with contextlib.suppress(OSError, ValueError):
            respond(game, message, send, ticket)

    while True:
        message = inbox.get()
        if message is None:
            break
        # The older names only say what order it keeps. The call runs as it was asked: handle refuses its unused fields.
        asked, message = message, mcp_tools.canonical(message)
        if message.get("method") != "tools/call" or mcp_tools.is_help(message):
            respond(game, asked, send)
            continue
        if isinstance(game, Unconfigured) and game.resolved is None:
            load_tool_modules()
            respond(game, asked, send)
            continue
        ticket = lanes.admit(call_plan(game, message))
        try:
            threading.Thread(target=run, args=(asked, ticket), name="tool call", daemon=True).start()
        except RuntimeError:  # no thread to spare
            run(asked, ticket)
        if ticket.free and waits_for_play(message):
            # A launch or a poll keeps its place in line until it answers or starts to wait for its report.
            ticket.done.wait()
        elif ticket.plan.barrier and ticket.plan.project is None:
            # setup can add the project or place that the next call names, so nothing is routed before it ends.
            ticket.done.wait()
    lanes.drain()


def serve(root: Path | None):
    from . import rbxl
    # Keep the real stdout for JSON-RPC. Stray prints from commands or children go to stderr.
    channel = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    start = Path(os.environ.get("STUDIOWORKFLOW_ROOT") or root or os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    game = find_target(start.resolve())
    rbxl.KEEP_OPEN = True  # decode a place file once per session, not per query
    mcp_bridge.AUTO_START = True
    inbox = queue.Queue(maxsize=mcp_transport.MAX_PENDING)
    writing = threading.Lock()

    def send(reply):
        line = json.dumps(reply, ensure_ascii=False) + "\n"
        with writing:  # replies come from several threads: one whole line each
            channel.write(line)
            channel.flush()

    threading.Thread(target=read_messages, args=(sys.stdin, inbox), name="stdin", daemon=True).start()
    threading.Thread(target=warm_up, name="tool modules", daemon=True).start()
    try:
        answer_requests(game, inbox, send)
        cancel_plays()  # nobody is left to read their reports
        mcp_jobs.drain(STUDIO_DRAIN_SECONDS)
    finally:
        cancel_plays()
        rbxl.close_server()
        game.close()


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--worker" not in arguments:
        return mcp_transport.main(arguments)
    sys.stdin.reconfigure(encoding="utf-8")
    root = mcp_transport.options(arguments)
    serve(None if root is None else Path(root))


if __name__ == "__main__":
    main()
