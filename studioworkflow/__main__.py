"""Command-line entry point for StudioWorkflow."""

import argparse
from functools import lru_cache
import getpass
from http.client import RemoteDisconnected
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys

from . import __version__
from .bridge import Workspace


def rbxl_command(args):
    from .rbxl import rbxl_query
    if args.action == "export" and not (args.path and args.out):
        raise ValueError("export needs --path and --out")
    request = {"file": str(args.file.resolve()), "action": args.action, "path": args.path, "name": args.name,
               "class": args.class_name, "under": args.under, "depth": args.depth, "limit": args.limit,
               "properties": args.property, "out": str(args.out.resolve()) if args.out else None}
    return rbxl_query(request)


# With a single place configured these may leave out --place, as the MCP tools do.
ONE_PLACE = ("wait-ready", "read", "changes", "checkpoint", "verify", "console", "syntax", "history")
PLACE_HELP = "place alias (optional when the workspace has one place)"


def only_place(root):
    from .config import read_config
    places = list(read_config(root)["places"])
    if len(places) != 1:
        error = ValueError(f"--place is required: this workspace has several places ({', '.join(places)})")
        error.details = {"places": places}
        raise error
    return places[0]


def readiness_option(command):
    command.add_argument("--wait-ready", type=float, nargs="?", const=120,
                         metavar="SECONDS", help="wait for a fresh Edit-mode inventory (default when set: 120s)")


def progress_option(command):
    command.add_argument("--progress", action=argparse.BooleanOptionalAction, default=None,
                         help="stream JSON progress on stderr (default: interactive terminals)")


def progress_callback(args):
    enabled = getattr(args, "progress", None)
    if enabled is True or (enabled is None and sys.stderr.isatty()):
        from .progress import emit_progress
        return emit_progress
    return None


@lru_cache(maxsize=1)
def parser():
    """Cached: building it costs more than most commands, and parsing never changes it."""
    result = argparse.ArgumentParser(description="Search and edit Roblox Studio scripts locally.")
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--root", type=Path,
                        help="game workspace or projects catalog directory (default: current directory); "
                             "also accepted after the command")
    commands = result.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="configure workspace and install a local Studio plugin")
    init.add_argument("--place", action="append", help="alias=PLACE_ID; repeat to add places, preserving existing mappings")
    init.add_argument("--port", type=int)
    init.add_argument("--plugins-dir", type=Path)
    init.add_argument("--auto-sync", action=argparse.BooleanOptionalAction, default=None)
    init.add_argument("--debounce", type=float, help="seconds between last save and automatic sending")
    init.add_argument("--agent", choices=("codex", "claude", "both", "none"), default="none")
    init.add_argument("--startup", action="store_true", help="start in background and at login (opt-in)")
    init.add_argument("--package-owner", help="place alias where packaged scripts are edited and published")
    init.add_argument("--package-key-file", help="private file holding an Open Cloud API key with asset:read and asset:write")
    plugin = commands.add_parser("claude-plugin", help="generate the Claude Code plugin (MCP tools and skill); --install installs it")
    plugin.add_argument("--output", type=Path, help="marketplace directory (default: ~/.studio-workflow/claude-marketplace)")
    plugin.add_argument("--install", action="store_true", help="register the marketplace and install the plugin with the claude CLI")
    plugin.add_argument("--config-dir", action="append", type=Path, default=[],
                        help="Claude Code configuration directory (CLAUDE_CONFIG_DIR) to install into; repeat for several")
    for name in ("serve", "run", "stop", "doctor", "uninstall"):
        commands.add_parser(name)
    update = commands.add_parser("update", help="reinstall the Studio plugin and workspace skill from this copy and restart the bridge on it")
    update.add_argument("--no-restart", action="store_true", help="leave the running bridge alone")
    projects = commands.add_parser("projects", help="manage a collection of independent game workspaces")
    project_commands = projects.add_subparsers(dest="projects_command", required=True)
    add = project_commands.add_parser("add", help="register an already initialized workspace")
    add.add_argument("name")
    add.add_argument("workspace", type=Path)
    remove = project_commands.add_parser("remove", help="remove a catalog entry, preserving workspace files")
    remove.add_argument("name")
    listing = project_commands.add_parser("list", help="list registered projects without opening their indexes")
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--offset", type=int, default=0)
    for name in ("status", "run", "stop"):
        command = project_commands.add_parser(name)
        command.add_argument("names", nargs="*", help="registered project names")
        command.add_argument("--all", action="store_true", help="explicitly select every registered project")
    status = commands.add_parser("status")
    status.add_argument("--place")
    ready = commands.add_parser("wait-ready", help="wait for the observer to finish an Edit-mode inventory")
    ready.add_argument("--place", help=PLACE_HELP)
    ready.add_argument("--timeout", type=float, default=120, metavar="SECONDS")
    progress_option(ready)
    query = commands.add_parser("search")
    query.add_argument("query")
    query.add_argument("--place")
    query.add_argument("--limit", type=int, default=8)
    query.add_argument("--full", action="store_true", help="include diagnostic details")
    query.add_argument("--observed", action="store_true", help="search the indexed Studio snapshot instead of current Files")
    read = commands.add_parser("read", help="read a bounded range from the current editable local file")
    read.add_argument("--place", help=PLACE_HELP)
    read.add_argument("--path", required=True)
    read.add_argument("--start", type=int, default=1)
    read.add_argument("--lines", type=int, default=60)
    read.add_argument("--max-chars", type=int, default=16000)
    for name in ("changes", "checkpoint"):
        command = commands.add_parser(name)
        readiness_option(command)
        command.add_argument("--place", help=PLACE_HELP)
    verify = commands.add_parser("verify", help="compare local Files with the last observed place source; lists ambiguous scripts")
    verify.add_argument("--place", help=PLACE_HELP)
    verify.add_argument("--limit", type=int, default=20)
    console = commands.add_parser("console", help="Studio Output lines forwarded by the plugin (Edit and Play)")
    console.add_argument("--place", help=PLACE_HELP)
    console.add_argument("--since", type=int, help="only lines after this seq (the previous answer's next)")
    console.add_argument("--level", action="append", choices=("output", "info", "warning", "error"))
    console.add_argument("--source", choices=("edit", "server", "client"))
    console.add_argument("--contains")
    console.add_argument("--limit", type=int, default=100)
    syntax = commands.add_parser("syntax", help="compile every local script file like loadstring and list syntax errors")
    syntax.add_argument("--place", help=PLACE_HELP)
    syntax.add_argument("--path", action="append", help="only this file (relative to studio/<place>/Files); repeatable")
    syntax.add_argument("--limit", type=int, default=50)
    rbxl = commands.add_parser("rbxl", help="inspect a .rbxl/.rbxm/.rbxlx/.rbxmx file offline: tree, find, get, export")
    rbxl.add_argument("--file", required=True, type=Path)
    rbxl.add_argument("--action", choices=("tree", "find", "get", "export"), default="tree")
    rbxl.add_argument("--path", help="dotted instance path from the file's top-level instances, e.g. Workspace.Map")
    rbxl.add_argument("--name", help="find: case-insensitive substring of the instance name")
    rbxl.add_argument("--class", dest="class_name", help="find: exact ClassName")
    rbxl.add_argument("--under", help="find: only below this dotted path")
    rbxl.add_argument("--depth", type=int, help="tree: levels below path (default 2)")
    rbxl.add_argument("--limit", type=int, help="tree: max nodes (default 200); find: max matches (default 100)")
    rbxl.add_argument("--property", action="append", help="get: only this property; repeatable")
    rbxl.add_argument("--out", type=Path, help="export: .rbxm (or .rbxmx) file to write")
    history = commands.add_parser("history")
    history.add_argument("--place", help=PLACE_HELP)
    history.add_argument("--path", required=True)
    export = commands.add_parser("export-version")
    export.add_argument("hash")
    export.add_argument("--output", required=True, type=Path)
    for name in ("pause-outbound", "unpause-outbound"):
        command = commands.add_parser(name)
        command.add_argument("--place")
        command.add_argument("--reason", default="")
    for name in ("apply", "rebase", "checkout", "release", "resume"):
        command = commands.add_parser(name)
        if name in ("apply", "rebase"):
            readiness_option(command)
        if name == "apply":
            selection = command.add_mutually_exclusive_group(required=True)
            selection.add_argument("--place")
            selection.add_argument("--places", help="comma-separated aliases; copy the first place's local source to each, opening Studio as needed")
            progress_option(command)
        else:
            command.add_argument("--place", required=True)
        command.add_argument("--path", required=True)
        if name == "rebase":
            command.add_argument("--keep", choices=("local", "studio"),
                                 help="settle a conflict by keeping one whole version (the other stays in history); "
                                      "local then needs apply")
        if name == "apply":
            command.add_argument("--wait", type=float, nargs="?", const=60, default=20,
                                 help="wait for observed source confirmation (default: 20s; bare flag: 60s; 0: return queued)")
            command.add_argument("--force", action="store_true",
                                 help="explicitly overwrite conflicting source using the current observed instance and source as the compare-and-swap base")
    operation = commands.add_parser("operation")
    operation.add_argument("id")
    packages = commands.add_parser("packages", help="list Studio packages that contain scripts")
    packages.add_argument("--place", required=True)
    publish = commands.add_parser("package-publish", help="publish a package version from Studio (dry run without --confirm)")
    publish.add_argument("--place", required=True)
    publish.add_argument("--package", required=True, help="package ID, root path or root name")
    publish.add_argument("--confirm", action="store_true", help="export from Studio and upload the new version")
    publish.add_argument("--wait", type=float, default=60, help="seconds to wait for the Studio export")
    publish.add_argument("--offline", action="store_true",
                         help="build the version from the cached published package and local Files, without Studio")
    create = commands.add_parser("package-create", help="upload a .rbxm/.rbxmx as a new package asset (dry run without --confirm)")
    create.add_argument("--file", required=True, type=Path)
    create.add_argument("--name", required=True)
    create.add_argument("--description", default="")
    creator = create.add_mutually_exclusive_group(required=True)
    creator.add_argument("--group", help="group ID that owns the package")
    creator.add_argument("--user", help="user ID that owns the package")
    create.add_argument("--confirm", action="store_true")
    studio_open = commands.add_parser("studio-open", help="open a configured place in Roblox Studio")
    studio_open.add_argument("--place", required=True)
    progress_option(studio_open)
    studio_save = commands.add_parser("studio-save", help="save (never publish): Studio's own save_place on Windows (no focus change), File > Save to Roblox on macOS")
    studio_save.add_argument("--place", required=True)
    studio_save.add_argument("--notes", help="title for the saved version in the version history")
    progress_option(studio_save)
    readiness_option(studio_save)
    studio_saved = commands.add_parser("studio-saved", help="check that Team Create autosaved the place after the last edit")
    studio_saved.add_argument("--place", required=True)
    commands.add_parser("key-check", help="check the Open Cloud key: scopes and access to every configured place")
    studio_close = commands.add_parser("studio-close", help="save if needed, then cleanly quit that place's Studio (never forced)")
    studio_close.add_argument("--place", required=True)
    progress_option(studio_close)
    studio_publish = commands.add_parser("studio-publish",
                                         help="publish the latest saved version to players via Open Cloud, no Studio needed (dry run without --confirm)")
    studio_publish.add_argument("--place", required=True)
    studio_publish.add_argument("--from", dest="source", help="place alias to copy from (e.g. test); default: --place")
    studio_publish.add_argument("--confirm", action="store_true")
    studio_publish.add_argument("--only", nargs="*", metavar="PATH",
                                help="allow only these observed script differences; required for cross-place confirmation (still publishes the entire saved place)")
    readiness_option(studio_publish)
    payload_diff = commands.add_parser("payload-diff", help="compare observed source and destination scripts, not saved cloud assets")
    payload_diff.add_argument("--place", required=True)
    payload_diff.add_argument("--from", dest="source", required=True)
    publish_history = commands.add_parser("publish-history", help="read local publication records and cached cloud versions without network access")
    publish_history.add_argument("--place")
    publish_history.add_argument("--limit", type=int, default=50)
    publish_history.add_argument("--offset", type=int, default=0)
    restart = commands.add_parser("servers-restart", help="restart live servers of places (dry run without --confirm)")
    restart.add_argument("--place", dest="places", required=True, action="append", help="repeat for several places")
    restart.add_argument("--all-versions", action="store_true", help="also restart servers already on the newest version")
    restart.add_argument("--bleed-minutes", type=int, default=0, help="stop matchmaking and shut down after N minutes")
    restart.add_argument("--confirm", action="store_true")
    refresh = commands.add_parser("package-refresh",
                                  help="cache the published version of a package as the offline edit base (Studio open)")
    refresh.add_argument("--place", required=True)
    refresh.add_argument("--package", required=True, help="package ID, root path or root name; 'all' for every package")
    refresh.add_argument("--wait", type=float, default=120, help="seconds to wait for the Studio download")
    # People often write `studioworkflow status --root GAME`, so accept --root after the command too.
    for command in (*commands.choices.values(), *project_commands.choices.values()):
        command.add_argument("--root", dest="command_root", type=Path, default=argparse.SUPPRESS,
                             help=argparse.SUPPRESS)
    return result


def workspace_root(args):
    late = getattr(args, "command_root", None)
    if late is not None and args.root is not None and late.resolve() != args.root.resolve():
        raise ValueError(f"--root names two directories ({args.root} before the command, {late} after it); pass it once")
    return late or args.root or Path.cwd()


def unknown_place(place, places):
    error = ValueError(f"Unknown place alias {place!r}; configured places: {', '.join(places)}")
    error.details = {"places": list(places)}
    return error


def ask(question, default):
    return input(f"{question} [{default}]: ").strip() or default


def ask_key(root):
    from .studio import KEY_HELP
    print("\nOpen Cloud API key (optional; needed for packages, studio-close/publish and servers-restart).\n" + KEY_HELP)
    path = input("Key file path [Enter = paste the key instead]: ").strip()
    if path:
        return str(Path(path).expanduser().resolve())
    key = getpass.getpass("Paste the key (hidden, Enter to skip): ").strip()
    if not key:
        return None
    target = Path(root).expanduser().resolve() / ".studio-workflow" / "opencloud-api-key"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch(mode=0o600, exist_ok=True)
    target.chmod(0o600)
    target.write_text(key + "\n", encoding="utf-8")
    print(f"Saved to {target}")
    return str(target)


def initialize(args):
    from .config import read_config
    from .installation import configure, install_startup, parse_places

    if not shutil.which("git"):
        raise ValueError("Install Git before setup; it is required for conflict merges and checkpoints")
    if args.place:
        places = parse_places(args.place)
    elif (args.root / "studio-workflow.json").exists():
        places = read_config(args.root)["places"]
    elif sys.stdin.isatty():
        print("StudioWorkflow guided setup. Place IDs come from print(game.PlaceId) in Studio (not the Universe ID).")
        values = input("Places, separated by commas (lobby=123456, arena=987654): ")
        places = parse_places(values.split(","))
        if args.agent == "none":
            args.agent = ask("Install agent instructions for codex, claude, both or none?", "both")
        if not args.startup:
            args.startup = ask("Start the bridge now and at login? (y/n)", "y").lower().startswith("y")
    else:
        raise ValueError("Non-interactive setup needs --place alias=PLACE_ID")
    if not args.place and sys.stdin.isatty() and not args.package_key_file and not (
            (args.root / "studio-workflow.json").exists() and read_config(args.root).get("package_api_key_file")):
        args.package_key_file = ask_key(args.root)
    workspace, plugin = configure(args.root, places, port=args.port, plugins_dir=args.plugins_dir,
                                  auto_sync=args.auto_sync, debounce=args.debounce,
                                  agent=None if args.agent == "none" else args.agent,
                                  package_owner=args.package_owner, package_key_file=args.package_key_file)
    result = {"workspace": str(workspace.root), "plugin": str(plugin),
              "restart_studio_required": True, "places": list(workspace.config["places"]),
              "place_ids": {name: place["place_id"] for name, place in workspace.config["places"].items()},
              "port": workspace.config["port"],
              "next": "Restart any running bridge, reopen Studio, open a configured place in Edit mode, and run doctor"}
    if workspace.config.get("package_api_key_file"):
        from .studio import key_check
        try:
            result["api_key"] = key_check(workspace)
        except Exception as error:  # setup already succeeded; report the key, do not fail
            result["api_key"] = {"ok": False, "problem": str(error)}
    else:
        result["api_key"] = {"ok": False, "problem": "No Open Cloud key configured (only needed for packages, "
                             "studio-close/publish and servers-restart)"}
    if args.startup:
        result["startup"] = str(install_startup(workspace))
    else:
        result["next"] = "Start or restart studioworkflow run, reopen Studio, then run doctor"
    return result


def execute(args):
    args.root = workspace_root(args)
    if args.command == "projects":
        from .projects import execute as execute_projects
        return execute_projects(args)
    if args.command == "claude-plugin":
        from .installation import claude_plugin
        return claude_plugin(args.output, install=args.install, config_dirs=args.config_dir)
    if args.command == "init":
        return initialize(args)
    if args.command == "update":
        from .installation import update
        return update(args.root, restart=not args.no_restart)
    if args.command == "doctor":
        from .diagnostics import doctor
        return doctor(args.root)
    if args.command == "rbxl":
        return rbxl_command(args)
    if args.command in ONE_PLACE and not args.place:
        args.place = only_place(args.root)
    read_only = args.command in ("key-check", "status", "wait-ready", "search", "read", "changes", "history", "verify", "syntax", "console", "operation", "export-version", "packages", "payload-diff", "publish-history")
    waiting = args.command == "wait-ready" or (getattr(args, "wait_ready", None) is not None and args.place)
    # The observer can hold the writer lock for a while on a large snapshot, so waiting
    # commands poll through a read-only connection.
    workspace = Workspace(args.root, read_only=read_only or bool(waiting))
    if getattr(args, "place", None) and args.place not in workspace.config["places"]:
        raise unknown_place(args.place, workspace.config["places"])
    if waiting:
        target = (args.source or args.place) if args.command == "studio-publish" else args.place
        timeout = args.timeout if args.command == "wait-ready" else args.wait_ready
        ready = workspace.wait_ready(target, timeout, progress=progress_callback(args))
        if args.command == "wait-ready":
            return ready
        if not read_only:
            workspace = Workspace(args.root)
    if args.command == "serve":
        from .bridge import serve
        serve(workspace)
        return
    if args.command == "run":
        from .supervisor import run
        run(workspace)
        return
    if args.command == "stop":
        from .supervisor import request_stop
        request_stop(workspace.state / "supervisor.stop", workspace.config["installation_id"])
        return {"stop_requested": True, "note": "Use uninstall to remove login startup; a configured service manager may restart the server"}
    if args.command == "uninstall":
        from .installation import uninstall
        uninstall(workspace)
        return {"uninstalled": True, "note": "Plugin and login startup removed; local files and history preserved. Reopen Studio to unload the plugin."}
    if args.command == "status":
        return workspace.status(args.place)
    if args.command == "search":
        return workspace.query(args.query, args.place, args.limit, full=args.full, observed=args.observed)
    if args.command == "read":
        return workspace.read_source(args.place, args.path, args.start, args.lines, args.max_chars)
    if args.command in ("pause-outbound", "unpause-outbound"):
        return workspace.set_outbound_paused(args.command == "pause-outbound", args.reason, args.place)
    if args.command == "operation":
        return workspace.operation(args.id)
    if args.command == "verify":
        return workspace.verify(args.place, max(1, args.limit))
    if args.command == "console":
        return workspace.console(args.place, args.since, args.level, args.source, args.contains, max(1, args.limit))
    if args.command == "syntax":
        from .syntax import check_syntax
        return check_syntax(workspace.root, args.place, args.path, max(1, args.limit))
    if args.command == "packages":
        from .packages import list_packages
        return list_packages(workspace, args.place)
    if args.command == "package-publish":
        from .packages import publish, publish_offline
        if args.offline:
            return publish_offline(workspace, args.place, args.package, confirm=args.confirm)
        return publish(workspace, args.place, args.package, confirm=args.confirm, wait=min(max(args.wait, 1), 300))
    if args.command == "package-create":
        from .packages import create
        return create(workspace, args.file, args.name, group=args.group, user=args.user,
                      description=args.description, confirm=args.confirm)
    if args.command == "studio-open":
        from .studio import open_place
        return open_place(workspace, args.place, progress=progress_callback(args))
    if args.command == "studio-save":
        from .studio import save_place
        return save_place(workspace, args.place, notes=args.notes, progress=progress_callback(args))
    if args.command == "studio-saved":
        from .studio import save_status
        return save_status(workspace, args.place)
    if args.command == "key-check":
        from .studio import key_check
        return key_check(workspace)
    if args.command == "studio-close":
        from .studio import close_place
        return close_place(workspace, args.place, progress=progress_callback(args))
    if args.command == "studio-publish":
        from .studio import publish_place
        return publish_place(workspace, args.place, source=args.source, confirm=args.confirm, only=args.only)
    if args.command == "payload-diff":
        from .publication import payload_diff
        return payload_diff(workspace, args.place, args.source)
    if args.command == "publish-history":
        from .publication import publication_history
        return publication_history(workspace, args.place, limit=args.limit, offset=args.offset)
    if args.command == "servers-restart":
        from .studio import restart_servers
        return restart_servers(workspace, args.places, confirm=args.confirm, all_versions=args.all_versions,
                               bleed_minutes=args.bleed_minutes)
    if args.command == "package-refresh":
        from .packages import package_scripts, refresh
        wait = min(max(args.wait, 1), 600)
        if args.package != "all":
            return refresh(workspace, args.place, args.package, wait=wait)
        results = []
        for package_id in sorted(package_scripts(workspace, args.place)):
            try:
                results.append(refresh(workspace, args.place, package_id, wait=wait))
            except (ValueError, RuntimeError) as error:
                results.append({"package_id": package_id, "state": "failed", "error": str(error)})
        return {"packages": results}
    if args.command == "export-version":
        return workspace.export_version(args.hash, args.output)
    if args.command == "apply":
        if args.places is not None:
            from .multi_apply import apply_to_places
            return apply_to_places(workspace, args.places, args.path, wait=args.wait,
                                   ready_timeout=120 if args.wait_ready is None else args.wait_ready,
                                   force=args.force, progress=progress_callback(args))
        if not math.isfinite(args.wait) or args.wait < 0:
            raise ValueError("Operation timeout must be a finite nonnegative number")
        result = workspace.queue_apply(args.place, args.path, force=args.force)
        if result["state"] != "unchanged":
            result = workspace.wait_operation(result["id"], args.wait)
        return result
    method = getattr(workspace, args.command.replace("-", "_"))
    if args.command == "rebase":
        return method(args.place, args.path, keep=args.keep)
    if getattr(args, "path", None) is not None:
        return method(args.place, args.path)
    return method(args.place)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args)
        if result is not None:
            text = json.dumps(result, ensure_ascii=False, indent=2)
            try:
                text.encode(sys.stdout.encoding or "utf-8")
            except (UnicodeEncodeError, LookupError):
                # A Windows console code page cannot show every character, such as the claude CLI's check marks.
                text = json.dumps(result, indent=2)
            print(text)
        if args.command in ("doctor", "key-check") and not result["ok"]:
            return 1
        if args.command == "projects" and result.get("ok") is False:
            return 1
        if args.command == "studio-publish" and result["state"] not in ("published", "dry_run"):
            return 1
        if args.command == "payload-diff" and result["state"] != "available":
            return 1
        if args.command == "apply":
            if args.places is not None:
                return 0 if result["ok"] else 1
            if result["state"] not in ("applied", "unchanged"):
                return 1
            if result["state"] == "applied" and (not result.get("observed") or not result.get("source_matches_requested")):
                return 1
        if args.command == "rebase" and result.get("action") in ("conflict", "deleted_in_studio", "local_delete_requires_explicit_studio_action"):
            return 1
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        details = getattr(error, "details", {})
        if isinstance(error, RemoteDisconnected) and args.command in ("studio-save", "studio-publish"):
            details = {"code": "cloud_disconnected", "hint": "Check Open Cloud connectivity and the current saved or published version before retrying"}
            place = getattr(args, "source", None) or args.place
            try:
                workspace = Workspace(args.root, read_only=True)
                details["observer"] = workspace.status(place, compact=True)[place]
            except (OSError, ValueError, KeyError, sqlite3.Error):
                pass
        print(json.dumps({"error": str(error), "type": type(error).__name__, **details}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
