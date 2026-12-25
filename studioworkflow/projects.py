"""Explicit project collections; inactive entries do not run a bridge."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, suppress
import itertools
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
from types import SimpleNamespace

from .bridge import Workspace, atomic_write, lock_file
from .config import read_config
from . import supervisor


CATALOG_NAME = "studio-workflows.json"
KNOWN_GAMES = 8
NEARBY_FOLDERS = 200


class Projects:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.path = self.root / CATALOG_NAME

    def read(self):
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeError) as error:
            raise ValueError(f"Invalid project catalog: {self.path}") from error
        if (not isinstance(document, dict) or type(document.get("version")) is not int
                or document["version"] != 1 or not isinstance(document.get("projects"), dict)):
            raise ValueError("Project catalog must contain version 1 and a projects object")
        projects = document["projects"]
        for name, entry in projects.items():
            self.validate_name(name)
            if (not isinstance(entry, dict) or not isinstance(entry.get("root"), str)
                    or not Path(entry["root"]).is_absolute()
                    or not isinstance(entry.get("installation_id"), str)
                    or not re.fullmatch(r"[a-f0-9]{16}", entry["installation_id"])):
                raise ValueError(f"Invalid catalog entry for project {name} in {self.path}: it needs an absolute root and "
                                 "the installation_id of that workspace. Delete the entry from the file, then run "
                                 f"projects add {name} WORKSPACE.")
        return projects

    @staticmethod
    def validate_name(name):
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
            raise ValueError("Project names must be lowercase names, such as game-a or card-game")

    @contextmanager
    def editing(self):
        self.root.mkdir(parents=True, exist_ok=True)
        lock_path = self.root / ".studio-workflows.lock"
        if self.path.is_symlink() or lock_path.is_symlink():
            raise ValueError("Project catalog and lock must be regular files")
        with lock_path.open("a+b") as stream:
            lock_file(stream)
            yield self.read()

    def write(self, projects):
        atomic_write(self.path, json.dumps({"version": 1, "projects": projects}, indent=2) + "\n")

    def add(self, name, root):
        self.validate_name(name)
        root = Path(root).expanduser().resolve()
        config = read_config(root)
        entry = {"root": str(root), "installation_id": config["installation_id"]}
        with self.editing() as projects:
            if name in projects and projects[name] != entry:
                raise ValueError(f"Project {name} already names another installation; remove the entry first")
            for existing, other in projects.items():
                if existing != name and Path(other["root"]).resolve() == root:
                    raise ValueError(f"Workspace is already registered as {existing}")
                if existing != name and other["installation_id"] == entry["installation_id"]:
                    raise ValueError(f"Installation is already registered as {existing}; initialize each game separately instead of copying workspace state")
            if projects.get(name) != entry:
                projects[name] = entry
                self.write(projects)
        return {"project": name, **entry, "catalog": str(self.path)}

    def remove(self, name):
        self.validate_name(name)
        with self.editing() as projects:
            if name not in projects:
                raise ValueError(f"Unknown project: {name}")
            del projects[name]
            self.write(projects)
        return {"removed": name, "note": "Only the catalog entry was removed; workspace and services are unchanged"}

    def list(self, limit=50, offset=0):
        if type(limit) is not int or not 1 <= limit <= 500 or type(offset) is not int or offset < 0:
            raise ValueError("Use --limit between 1 and 500 and a nonnegative --offset")
        projects = self.read()
        names = sorted(projects)[offset:offset + limit]
        end = offset + len(names)
        return {"catalog": str(self.path), "total": len(projects),
                "projects": [{"name": name, **projects[name]} for name in names],
                "next_offset": end if end < len(projects) else None}

    def select(self, names, all_projects=False):
        if bool(names) == bool(all_projects):
            raise ValueError("Select project names or --all, but not both")
        projects = self.read()
        selected = sorted(projects) if all_projects else list(dict.fromkeys(names))
        if not selected:
            raise ValueError("No registered projects; use projects add NAME WORKSPACE")
        for name in selected:
            if name not in projects:
                raise ValueError(f"Unknown project: {name}")
        return {name: projects[name] for name in selected}


def _launcher_root(path):
    """The game folder that a login launcher written by this tool names."""
    raw = path.read_bytes()[:131072]
    if sys.platform == "darwin":
        import plistlib
        return plistlib.loads(raw)["WorkingDirectory"]
    text = raw.decode("utf-8")
    if sys.platform != "win32":
        return re.search(r"(?m)^WorkingDirectory=(.+)$", text)[1].replace("%%", "%")
    value = re.search(r"(?m)^shell\.CurrentDirectory = (.+?)\r?$", text)[1]
    units = "".join(chr(int(code)) if code else literal.replace('""', '"')
                    for literal, code in re.findall(r'"((?:[^"]|"")*)"|ChrW\(([0-9]{1,5})\)', value))
    return units.encode("utf-16", "surrogatepass").decode("utf-16")


def _login_roots():
    from .installation import _startup_path, user_home
    try:
        pattern = _startup_path(SimpleNamespace(config={"installation_id": "*"}))
    except ValueError:
        if sys.platform != "win32":
            raise
        # A host that redirects the user's profile hides the folder from Windows, not the launchers in it.
        pattern = user_home() / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/StudioWorkflow-*.vbs"
    roots = []
    for launcher in sorted(pattern.parent.glob(pattern.name)):
        try:
            roots.append(_launcher_root(launcher))
        except Exception:  # plistlib lets its parser's own errors through
            continue
    return roots


def _nearby(folder):
    """The folders right inside this one that hold a game or a catalog."""
    if str(folder).startswith("\\\\"):
        return
    with os.scandir(folder) as entries:
        for entry in itertools.islice(entries, NEARBY_FOLDERS):
            if entry.is_dir(follow_symlinks=False):
                yield Path(entry.path)


def known_games(start, remembered=(), registered={}):
    """Games this computer already knows, for a folder that is none: {name, root, places}. From the folders beside it,
    the catalogs next to them, the folders that setup linked and the login launchers. Reads only."""
    found, catalogs = {}, set()

    def add(root, name=None):
        root = Path(root)
        if len(found) >= KNOWN_GAMES or not root.is_absolute() or str(root).startswith("\\\\"):
            return
        root = root.resolve()
        if root in found or root in registered:
            return
        try:
            places = sorted(read_config(root)["places"])
        except (OSError, ValueError, KeyError, TypeError):
            return
        base = name = name or re.sub("^[^a-z]+", "", re.sub("[^a-z0-9_-]+", "-", root.name.lower()))[:40].strip("-_") or "game"
        taken = {game["name"] for game in found.values()} | set(registered.values())
        for number in itertools.count(2):
            if name not in taken:
                break
            name = f"{base}-{number}"
        found[root] = {"name": name, "root": root, "places": places}
        for folder in root.parents:
            catalog(folder)

    def catalog(folder):
        if folder in catalogs or str(folder).startswith("\\\\"):  # a share that is gone answers after many seconds
            return
        catalogs.add(folder)
        try:
            for name, entry in sorted(Projects(folder).read().items()):
                add(entry["root"], name)
        except (OSError, ValueError):
            pass

    skipped = OSError, ValueError, TypeError, RuntimeError
    for source in (lambda: _nearby(start), lambda: remembered, _login_roots):
        with suppress(*skipped):
            for folder in source():
                with suppress(*skipped):
                    catalog(Path(folder))
                    add(folder)
    return list(found.values())


def listed(catalog, limit, offset):
    """The registered projects and, on the first page, the games that were opened here and are in no catalog entry."""
    result = catalog.list(limit, offset)
    if offset:
        return result
    from .diagnostics import command
    from .workspace_memory import workspace_memory
    registered = {Path(entry["root"]).resolve(): name for name, entry in catalog.read().items()
                  if not entry["root"].startswith("\\\\")}  # a share is never listed and can take long to answer
    others = known_games(catalog.root, workspace_memory().values(), registered)
    if others:
        result["unregistered"] = [{**game, "root": str(game["root"]),
                                   "add": command(catalog.root, "projects", "add", game["name"], game["root"])}
                                  for game in others]
    return result


def workspace_for(name, entry):
    workspace = Workspace(Path(entry["root"]), read_only=True)
    if workspace.config["installation_id"] != entry["installation_id"]:
        raise ValueError(f"Project {name} now belongs to another installation; register it again")
    return workspace


def project_status(entries):
    results = {}
    for name, entry in entries.items():
        try:
            workspace = workspace_for(name, entry)
            results[name] = {"root": str(workspace.root), "ok": True,
                             "port": workspace.config["port"], "places": workspace.status(compact=True)}
        except (ValueError, OSError, sqlite3.Error) as error:
            results[name] = {"root": entry["root"], "ok": False, "error": str(error)}
    return {"ok": all(item["ok"] for item in results.values()), "projects": results,
            "note": "Observed Studio status; use the workspace doctor command to check service connectivity"}


def validate_group(entries):
    workspaces = {name: workspace_for(name, entry) for name, entry in entries.items()}
    seen = {"workspace": {}, "installation": {}, "port": {}, "Place ID": {}}
    for name, workspace in workspaces.items():
        values = [("workspace", workspace.root), ("installation", workspace.config["installation_id"]),
                  ("port", workspace.config["port"])]
        values.extend(("Place ID", place["place_id"]) for place in workspace.config["places"].values())
        for kind, value in values:
            if value in seen[kind]:
                other = seen[kind][value]
                raise ValueError(f"Projects {other} and {name} share {kind} {value}; use distinct workspaces, ports and places")
            seen[kind][value] = name
    for name, workspace in workspaces.items():
        for filename in ("supervisor.lock", "bridge.lock"):
            path = workspace.state / filename
            if not path.exists():
                continue
            with path.open("r+b") as stream:
                try:
                    lock_file(stream, blocking=False)
                except BlockingIOError as error:
                    raise ValueError(f"Project {name} already has a running supervisor or bridge; it was left running") from error
    return workspaces


def stop_projects(entries):
    # Check every identity first, but stopping must not need a healthy source index.
    requests = {}
    for name, entry in entries.items():
        root = Path(entry["root"]).resolve()
        config = read_config(root)
        if config["installation_id"] != entry["installation_id"]:
            raise ValueError(f"Project {name} now belongs to another installation; register it again")
        requests[name] = (root / ".studio-workflow/supervisor.stop", config["installation_id"])
    for path, identity in requests.values():
        supervisor.request_stop(path, identity)
    return {"ok": True, "stop_requested": list(requests),
            "note": "Stops supervisors, not standalone serve processes; login startup may restart a workspace"}


def _report_stop_error(name, error):
    # Exception text may include the workspace path or the child's command.
    reason = "Selective shutdown failed"
    if error.__cause__ is not None:
        reason += f" ({type(error.__cause__).__name__})"
    try:
        print(json.dumps({"project": name, "error": reason, "type": "SelectiveStopError"}),
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed diagnostic stream must not stop the other supervisors.
    return reason


def run_projects(entries):
    workspaces = validate_group(entries)
    stopped = threading.Event()
    failures = {}
    fatal = None
    old_handlers = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                old_handlers[signum] = signal.signal(signum, lambda signum, frame: stopped.set())
        print(json.dumps({"starting_projects": list(workspaces),
                          "note": "Keep this command running; Ctrl+C stops the supervisors it starts"}), flush=True)
        with ThreadPoolExecutor(max_workers=len(workspaces), thread_name_prefix="workflow") as executor:
            try:
                futures = {}
                for name, workspace in workspaces.items():
                    try:
                        future = executor.submit(supervisor.run, workspace, stopped=stopped)
                    except Exception as error:
                        stopped.set()
                        fatal = error
                        failures[name] = "Supervisor submission failed"
                        break
                    futures[future] = name
                for future in as_completed(futures):
                    name = futures[future]
                    try:
                        started = future.result()
                    except supervisor.SelectiveStopError as error:
                        failures[name] = _report_stop_error(name, error)
                        continue
                    except supervisor.StartupError as error:
                        failures[name] = str(error)
                        print(json.dumps({"project": name, "error": str(error)}), file=sys.stderr, flush=True)
                        continue
                    except Exception as error:
                        stopped.set()
                        failures[name] = f"Supervisor failed ({type(error).__name__})"
                        continue
                    if not started:
                        stopped.set()
                        failures[name] = "Supervisor already running"
                        if fatal is None:
                            fatal = ValueError(f"Project {name} already has a running supervisor; it was left running")
            finally:
                stopped.set()
    finally:
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)
    if failures:
        if fatal is None:
            where = f"project {next(iter(failures))}" if len(failures) == 1 else f"{len(failures)} projects"
            fatal = RuntimeError(f"Supervisor failure in {where}")
        fatal.details = {"failures": failures}
        raise fatal
    return {"ok": True, "stopped": list(workspaces)}


def execute(args):
    catalog = Projects(args.root)
    command = args.projects_command
    if command == "add":
        return catalog.add(args.name, args.workspace)
    if command == "remove":
        return catalog.remove(args.name)
    if command == "list":
        return listed(catalog, args.limit, args.offset)
    entries = catalog.select(args.names, args.all)
    if command == "status":
        return project_status(entries)
    if command == "stop":
        return stop_projects(entries)
    return run_projects(entries)
