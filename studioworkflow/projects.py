"""Explicit project collections; inactive entries do not run a bridge."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import json
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading

from .bridge import Workspace, atomic_write, lock_file
from .config import read_config
from . import supervisor


CATALOG_NAME = "studio-workflows.json"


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
        return catalog.list(args.limit, args.offset)
    entries = catalog.select(args.names, args.all)
    if command == "status":
        return project_status(entries)
    if command == "stop":
        return stop_projects(entries)
    return run_projects(entries)
