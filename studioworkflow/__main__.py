"""Command-line entry point for StudioWorkflow."""

import argparse
import contextlib
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time

from . import __version__, play_control, play_history, play_options, play_plan, play_sheet_cli
from .cli_input import LIMIT, Parser, json_value, standard_input
from .config import EXPECT_PLACE, require_expected_place


def Workspace(root, **options):
    """The index. Importing the bridge costs more than a command that needs none, such as syntax or --help."""
    from .bridge import Workspace as index
    return index(root, **options)


def rbxl_command(args):
    from .rbxl import rbxl_query
    if args.action == "export" and not (args.path and args.out):
        raise ValueError("export needs --path and --out")
    script, code = args.script, args.code
    if script or code:
        args.action = "run"
    if script == "-":
        # A pipe on Windows arrives in the ANSI code page unless its bytes are read.
        script, code = None, sys.stdin.buffer.read().decode("utf-8-sig")
    request = {"file": str(args.file.resolve()), "action": args.action, "path": args.path, "name": args.name,
               "class": args.class_name, "under": args.under, "depth": args.depth, "limit": args.limit,
               "properties": args.property, "out": str(args.out.resolve()) if args.out else None,
               "script": str(Path(script).resolve()) if script else None, "code": code, "args": args.arg,
               "files": [str(path.resolve()) for path in args.files] if args.files else None,
               "timeout": args.timeout, "memory": args.memory}
    for name in ("offset", "max_chars", "decode_attributes", "pattern", "group_by", "context"):
        if getattr(args, name, None) is not None:
            request[name] = getattr(args, name)
    return rbxl_query(request)


# With a single place configured these may leave out --place, as the MCP tools do.
ONE_PLACE = ("wait-ready", "read", "changes", "checkpoint", "verify", "console", "syntax", "history", "apply", "rebase",
             "checkout", "release", "resume", "packages", "studio-open", "studio-save", "studio-saved", "studio-close")
PLACE_HELP = "place alias (optional when the workspace has one place)"


def only_place(root):
    from .config import read_config
    places = list(read_config(root)["places"])
    if len(places) != 1:
        error = ValueError(f"--place is required: this workspace has several places ({', '.join(places)})")
        error.details = {"places": places}
        raise error
    return places[0]


JSON_OPTIONS = ("steps", "players", "watch", "perf", "replication", "ids", "asset_paths")
PLAY_COMMANDS = {"play-control": play_control, "play-plan": play_plan,
                 "play-report": play_history, "play-sheet": play_sheet_cli}


def play_command(args):
    from types import SimpleNamespace
    from . import mcp, play_assets, playtest

    live = args.source == "live" and args.command == "play-test"
    if not args.file and args.source != "saved" and not live:
        raise ValueError(f"{args.command} requires a local --file or --source saved")
    options = {key: value for key in ("file", "source", "place", "asset_auth", "asset_account", "user", "seconds",
                                      "asset_limit", "reset_failed_assets", "from_run", "asset_rest", "asset_scope",
                                      "asset_timeout", "asset_bytes", "asset_cache", "follow_requires", "preload_ui",
                                      "real_seconds", "mode", "device", "report", "force", "local_scripts", "probe",
                                      "probe_target", "strict_apis", "until", "profile", "limit", "on", "allow_http",
                                      "validate_only", *play_options.FIELDS)
               if (value := getattr(args, key, None)) is not None}
    options = playtest.asset_options(options)
    if sum(getattr(args, field, None) == "-" for field in JSON_OPTIONS) > 1:
        raise ValueError("Only one option can read standard input. Give the others as @FILE.")
    if getattr(args, "steps", None) is not None:
        try:
            options["steps"] = json_value(args.steps, "--steps")
        except (ValueError, RecursionError) as error:
            raise ValueError(f"--steps must be a JSON array of actions. {error}") from None
        if not isinstance(options["steps"], list):
            raise ValueError("--steps must be a JSON array of actions, such as [{\"wait\": 1}]")
    if getattr(args, "script", None):
        options["local_scripts"] = args.script
    if getattr(args, "devices", None):
        options["device"] = args.devices
    speed = getattr(args, "speed", None)
    if speed is not None:
        if speed != "max":
            try:
                speed = float(speed)
                if not 0.05 <= speed <= 1000:
                    raise ValueError
            except ValueError:
                raise ValueError('--speed must be "max" or a number from 0.05 to 1000') from None
        options["speed"] = speed
    for field, kinds in (("players", (int, list)), ("watch", (dict,)), ("perf", (bool, dict)),
                         ("replication", (dict,)), ("ids", (list,)), ("asset_paths", (list,))):
        raw = getattr(args, field, None)
        if raw is not None:
            try:
                value = json_value(raw, f"--{field.replace('_', '-')}")
                if type(value) not in kinds:
                    raise ValueError(f"It is a {type(value).__name__}")
            except (ValueError, RecursionError) as error:
                raise ValueError(f"Invalid --{field.replace('_', '-')} JSON. Use the play_test format. {error}") from None
            options[field] = value
    root = args.root.resolve()
    if args.source or args.place is not None:
        game = mcp.Game(root)
    else:
        game = SimpleNamespace(root=root, state=root / ".studio-workflow")
    origin = None
    if args.command == "play-test":
        if options.get("validate_only"):
            return mcp.validate_play(game, options)
        job = mcp.start_kiu_play(game, options)
    else:
        if options.get("asset_auth") != "studio":
            raise ValueError("seed-assets requires explicit --asset-auth studio or --asset-account studio")
        selection = play_assets.selection(root, options)
        if args.file:
            playtest._replication_file(str(root / Path(args.file).expanduser()), "seed_assets")
            mcp.project_file(game, args.file, "seed_assets")
        held = []
        try:
            area = playtest.CaptureArea(game.state / "captures") if args.source == "saved" else None
            path, _, origin, _, prepare = mcp.play_place(game, options, captures=area, hold=held)
            request = {"file": str(path), **selection, **{k: options[k] for k in playtest.ASSET_FIELDS if k in options}}
            mcp.use_workspace_binary(root, request)
            job = playtest.Job(request, prepare=prepare, seed_only=True, workspace=root,
                               finish=lambda _: mcp.release_saved(held))
        except BaseException:
            mcp.release_saved(held)
            raise
    try:
        while not job.wait(0.25):
            pass
    except KeyboardInterrupt:
        job.cancel()
        job.wait(5)
        raise
    if job.error:
        raise job.error
    if origin:
        job.result["place_source"] = origin
    if "replication" not in options:
        mcp.play_hints(job.result)
    return job.result


def live_command(args):
    from . import mcp

    if args.timeout is not None and not .5 <= args.timeout <= 15:
        raise ValueError("--timeout must be between 0.5 and 15 seconds")
    code = standard_input() if args.stdin else args.code
    if len(code.encode("utf-8")) > LIMIT:
        raise ValueError("live-luau code exceeds 1 MiB")
    with contextlib.closing(mcp.Game(args.root)) as game:
        if EXPECT_PLACE in os.environ:
            require_expected_place(game.config, args.place)
        result = mcp.call_tool(game, "live_luau", {
            "code": code, "read_only": args.read_only, "confirm": args.confirm,
            **({"place": args.place} if args.place is not None else {}),
            "backend": args.backend, **({"timeout": args.timeout} if args.timeout is not None else {})})
    if (not args.read_only and isinstance(result, dict) and result.get("source") == "studio"
            and "result" in result and (result.get("delivery") or {}).get("status") == "returned"):
        return result
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise RuntimeError("Incomplete live_luau reply. Inspect the observer before repeating any change.")
    if args.read_only and result.get("read_only") is not True:
        raise RuntimeError("The observer did not confirm a scratch copy. Inspect the session before retrying.")
    return result


def busy_details(error):
    from .bridge import IndexBusy, index_busy

    for _ in range(8):
        fields = getattr(error, "details", None) or {}
        if (fields.get("code") == "index_busy" or fields.get("reason") == "database_locked"
                or isinstance(error, IndexBusy) or isinstance(error, sqlite3.OperationalError) and index_busy(error)):
            return {"code": "index_busy", "state": "busy", "reason": "database_locked",
                    "retry_after": 2, "retry_after_seconds": 2}
        error = error.__cause__
        if error is None:
            break
    return {}


def saved_status(root, place, timeout=None):
    from .bridge import WorkspaceUnavailable, index_busy
    from .observer_save import tell_known
    from .studio import save_status

    deadline = time.monotonic() + 12
    for attempt in range(3):
        workspace = None
        try:
            workspace = Workspace(root, read_only=True)
            if place not in workspace.config["places"]:
                raise unknown_place(place, workspace.config["places"])
            try:
                return save_status(workspace, place, timeout=timeout, account=True)
            except (RuntimeError, ValueError) as error:
                raise tell_known(error, workspace, place)
        except WorkspaceUnavailable as error:
            # The original first-use initialization is a write. Never retry it.
            if attempt or workspace is not None or busy_details(error):
                raise
            Workspace(root).close()
            continue
        except sqlite3.OperationalError as error:
            if not index_busy(error):
                raise
            if attempt == 2 or deadline - time.monotonic() < 10.5:
                failure = RuntimeError("The local index is busy (database is locked). Retry the saved version lookup "
                                       "after the bridge finishes syncing. No Play was started.")
                failure.details = busy_details(error)
                raise failure from error
        finally:
            if workspace is not None:
                workspace.close()
        time.sleep(0.15 * (attempt + 1))


def readiness_option(command):
    command.add_argument("--wait-ready", type=float, nargs="?", const=120,
                         metavar="SECONDS", help="wait for a fresh Edit-mode inventory (default when set: 120s)")


def progress_option(command):
    command.add_argument("--progress", action=argparse.BooleanOptionalAction, default=None,
                         help="stream JSON progress on stderr (default: interactive terminals)")


def progress_callback(args):
    if getattr(args, "operation_progress", None) is not None:
        return args.operation_progress
    enabled = getattr(args, "progress", None)
    if enabled is True or (enabled is None and sys.stderr.isatty()):
        from .progress import emit_progress
        return emit_progress
    return None


@lru_cache(maxsize=1)
def parser():
    """Cached: building it costs more than most commands, and parsing never changes it."""
    result = Parser(description="Search and edit Roblox Studio scripts locally.")
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--root", type=Path,
                        help="game workspace or projects catalog directory (default: current directory); "
                             "also accepted after the command")
    commands = result.commands = result.add_subparsers(dest="command", required=True)
    play = commands.add_parser("play-test", help="run a headless Play on a local, saved or exported live copy",
                               allow_abbrev=False)
    seed = commands.add_parser("seed-assets", aliases=["seed_assets"], allow_abbrev=False,
                               help="prepare authorized assets without running scripts")
    for target in (play, seed):
        source = target.add_mutually_exclusive_group(required=True)
        source.add_argument("--file", help="local place file, relative to --root or absolute")
        if target is play:
            source.add_argument("--source", choices=("saved", "live"),
                                help="saved plays the version from Open Cloud, live a copy that the connected Team "
                                     "Create observer exports")
        else:
            source.add_argument("--source", choices=("saved",), help="use the saved version from Open Cloud")
        target.add_argument("--place", help="configured place alias")
        target.add_argument("--asset-auth", choices=("studio",), help="use Studio permission for assets only")
        target.add_argument("--asset-account", choices=("studio",), help="alias of --asset-auth")
        target.add_argument("--asset-limit", type=int, help="maximum assets with Studio access (1-16384)")
        target.add_argument("--asset-paths", help='JSON array of 1-128 saved paths, e.g. ["StarterGui/HUD"]. '
                            "Includes script literals subject to authorization. Requires --asset-auth studio")
        target.add_argument("--asset-rest", choices=("lazy", "skip", "all"),
                            help="handling of other assets (default lazy, skip requires --asset-paths)")
        target.add_argument("--asset-bytes", type=int, help="download budget in bytes (1-2147483648, default 268435456)")
        target.add_argument("--asset-timeout", type=int, help="asset preparation seconds (1-900, default 270)")
        policies = ("use", "refresh") if target is seed else ("use", "refresh", "off")
        target.add_argument("--asset-cache", choices=policies, help="cache policy (default use)")
        target.add_argument("--asset-scope", choices=("saved_static", "place"),
                            help="place includes saved script literals subject to authorization (default saved_static)")
        target.add_argument("--follow-requires", type=int, choices=(0, 1), help="follow one level of saved requires")
        target.add_argument("--preload-ui", action="store_true", default=None, help="prioritize UI assets")
        target.add_argument("--reset-failed-assets", action="store_true", default=None,
                            help="clear public 401/403 failures only. Studio reauthorizes without clearing entries")
    selection = seed.add_mutually_exclusive_group()
    selection.add_argument("--ids", help="JSON array of positive integer IDs from the authorized source")
    selection.add_argument("--from-run", help="retry recoverable failures from a local asset_failure_run. "
                           "The current source, selection and Studio permissions are checked again")
    overlay = play.add_mutually_exclusive_group()
    overlay.add_argument("--local-scripts", action="store_true", default=None,
                         help="overlay the workspace scripts (with --file, give --place)")
    overlay.add_argument("--script", action="append", help="overlay one script under studio/<place>/Files (repeatable)")
    overlay.add_argument("--script-root", metavar="DIR", help="overlay scripts from a directory inside the workspace")
    play.add_argument("--create-folders", action="store_true", default=None,
                      help="create missing parent folders for overlaid scripts in the isolated copy")
    play.add_argument("--validate-only", action="store_true", default=None,
                      help="check the request offline without exporting a place, joining the queue or running Play")
    play.add_argument("--worker", choices=("auto", "dedicated"), help="worker selection (default auto)")
    play.add_argument("--task", metavar="ID", help="task label for the project Play budget")
    play.add_argument("--queue-wait", type=float, metavar="SECONDS",
                      help="maximum wait for a Play slot in seconds (0-600, default 0)")
    play.add_argument("--baseline", metavar="REPORT_ID", help="compare errors with a saved Play report")
    play.add_argument("--sheet", action="store_true", default=None, help="build a comparison sheet from capture steps")
    play.add_argument("--save-report", action="store_true", default=None,
                      help="save a compact report in the workspace and return its report ID")
    play.add_argument("--user", help="simulate a username or UserId without logging in")
    play.add_argument("--seconds", type=float, help="game seconds")
    play.add_argument("--real-seconds", type=float, help="wall-clock budget in seconds")
    play.add_argument("--steps", help="JSON array of Play actions, including optional captures. Like every JSON option "
                      "here it also takes - (standard input) or @FILE")
    play.add_argument("--mode", choices=("play", "edit", "check"))
    play.add_argument("--force", action="store_true", default=None, help="do not reuse a previous Play result")
    devices = play.add_mutually_exclusive_group()
    devices.add_argument("--device", help="device preset")
    devices.add_argument("--devices", nargs="+", help="presets to run in order, without captures")
    play.add_argument("--speed", help="max or game seconds per real second, between 0.05 and 1000")
    play.add_argument("--on", choices=("server", "client"), help="where Luau conditions run")
    play.add_argument("--allow-http", action="store_true", default=None,
                      help="allow public game HTTP, incompatible with captures and Studio asset access")
    play.add_argument("--report", choices=("short", "full", "verdict"))
    play.add_argument("--probe", help="Luau probe for the isolated copy")
    play.add_argument("--probe-target", choices=("server", "client"))
    play.add_argument("--strict-apis", action="store_true", default=None)
    play.add_argument("--until", help="scripted stopping condition")
    play.add_argument("--limit", type=int, help="log limit")
    play.add_argument("--profile", help="explicit local profile for saves (without capture)")
    play.add_argument("--watch", help="JSON object of Luau expressions to watch")
    play.add_argument("--players", help="player count or JSON array of simulated players")
    play.add_argument("--perf", nargs="?", const="true", help="collect performance data with optional JSON settings")
    play.add_argument("--replication", help="JSON replication settings for isolated clients on a local file")
    for module in PLAY_COMMANDS.values():
        module.register(commands)
    live = commands.add_parser("live-luau", aliases=["live_luau"], allow_abbrev=False,
                               help="run on the current observer or Studio MCP session")
    live.add_argument("--backend", choices=("auto", "observer", "studio"), default="auto")
    live.add_argument("--place", help=PLACE_HELP)
    live.add_argument("--timeout", type=float, help="0.5 to 15 seconds (default 10)")
    code = live.add_mutually_exclusive_group(required=True)
    code.add_argument("--code")
    code.add_argument("--stdin", action="store_true", help="read code from standard input")
    intent = live.add_mutually_exclusive_group()
    intent.add_argument("--read-only", action="store_true", help="run on a disposable copy")
    intent.add_argument("--confirm", action="store_true", help="authorize live execution and replication")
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
    recover = commands.add_parser("recover-observer", allow_abbrev=False,
                                  help="check a stopped Team Create observer before replacing its old or damaged record")
    recover.add_argument("--place", required=True, help="configured place alias")
    recover.add_argument("--confirm", action="store_true", help="archive the verified record and retire its session")
    update = commands.add_parser("update", allow_abbrev=False, help="refresh the plugin and skill or just native binaries")
    update.add_argument("--binaries", action="store_true", help="preview native binary repair, or apply it with --confirm")
    update.add_argument("--confirm", action="store_true", help="authorize the binaries-only operation")
    update.add_argument("--no-restart", action="store_true", help="leave the running bridge alone")
    projects = commands.add_parser("projects", help="manage a collection of independent game workspaces")
    project_commands = projects.add_subparsers(dest="projects_command", required=True)
    add = project_commands.add_parser("add", help="register an already initialized workspace")
    add.add_argument("name")
    add.add_argument("workspace", type=Path)
    remove = project_commands.add_parser("remove", help="remove a catalog entry, preserving workspace files")
    remove.add_argument("name")
    listing = project_commands.add_parser("list", help="list registered projects, and the other games this computer "
                                                       "knows, without opening their indexes")
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--offset", type=int, default=0)
    for name in ("status", "run", "stop"):
        command = project_commands.add_parser(name)
        command.add_argument("names", nargs="*", help="registered project names")
        command.add_argument("--all", action="store_true", help="explicitly select every registered project")
    call = commands.add_parser("call", help="run an MCP tool and wait for its answer", allow_abbrev=False)
    call.add_argument("tool")
    call.add_argument("arguments", nargs="?", help="the same as --json")
    call.add_argument("--json", help="JSON object, - for standard input or @FILE (default {})")
    done = commands.add_parser("finish", allow_abbrev=False, help="last command of a script task: syntax, delivery, the same "
                                                                  "text in the place and, with --save --confirm, one save")
    done.add_argument("--place", help=PLACE_HELP)
    done.add_argument("--path", action="append", help="a changed script file (repeatable; default: the whole place)")
    done.add_argument("--timeout", type=float, help="seconds to wait for the sync (default 50)")
    done.add_argument("--save", action="store_true", help="save the place to Roblox once, and compare the saved version")
    done.add_argument("--confirm", action="store_true", help="the user asked for this save")
    done.add_argument("--notes", help="with --save: version note, where the save takes one")
    change = commands.add_parser("change", allow_abbrev=False, help="guarded script replacements")
    change.add_argument("--json", required=True, help="MCP change arguments, - for standard input or @FILE")
    diff = commands.add_parser("place-diff", aliases=["place_diff"], help="observed script events since a cursor")
    diff.add_argument("--place")
    diff.add_argument("--since", type=int)
    diff.add_argument("--limit", type=int, default=40)
    status = commands.add_parser("status")
    status.add_argument("--mode", choices=("health", "full"))
    status.add_argument("--place")
    status.add_argument("--tools", action="store_true", help="include native binary and encoder diagnostics as in MCP")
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
    selection = read.add_mutually_exclusive_group(required=True)
    selection.add_argument("--path")
    selection.add_argument("--batch", help="JSON array of paths or {path,start,lines} objects, or - for stdin")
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
    batch = commands.add_parser("rbxl-batch", help="run up to 64 offline read requests with one place reader")
    batch.add_argument("--file", required=True, type=Path)
    batch.add_argument("plan", help="JSON file with an array of read requests, or - for standard input")
    rbxl = commands.add_parser("rbxl", help="inspect a .rbxl/.rbxm/.rbxlx/.rbxmx file offline: "
                                            "tree, find, scan, get, export, run")
    rbxl.add_argument("--file", required=True, type=Path)
    rbxl.add_argument("--action", choices=("tree", "find", "scan", "get", "export", "run"), default="tree")
    rbxl.add_argument("--run", dest="script", metavar="SCRIPT",
                      help="run a read-only Luau script (- reads it from stdin) over the file, given as place and game")
    rbxl.add_argument("--code", help="run: the Luau text in place of a script file")
    rbxl.add_argument("--arg", action="append", help="run: repeat for process.args[2] onwards")
    rbxl.add_argument("--with", action="append", type=Path, dest="files", metavar="FILE",
                      help="run: repeat for a module or text file that the script may require or read")
    rbxl.add_argument("--timeout", type=int, help="run: seconds the script may take (default 20, up to 50)")
    rbxl.add_argument("--memory", type=int, help="run: MB the script may use (default 256, up to 1024)")
    rbxl.add_argument("--path", help="dotted instance path from the file's top-level instances, e.g. Workspace.Map")
    rbxl.add_argument("--name", help="find, scan: case-insensitive substring of the instance name")
    rbxl.add_argument("--class", dest="class_name", help="find: exact ClassName; scan: the class and its subclasses")
    rbxl.add_argument("--under", help="find, scan: only below this dotted path")
    rbxl.add_argument("--depth", type=int, help="tree: levels below path (default 2)")
    rbxl.add_argument("--limit", type=int, help="tree: max nodes (default 200); find: max matches (default 100); "
                                                     "scan: max rows (default 50)")
    rbxl.add_argument("--property", action="append",
                      help="get, scan: repeat to select properties. Select Source explicitly")
    rbxl.add_argument("--pattern", help="scan: regular expression a value must match")
    rbxl.add_argument("--group-by", choices=("value", "match", "class", "property", "parent"),
                      help="scan: counts in place of instances")
    rbxl.add_argument("--context", type=int, help="scan: characters around a match in a long text (default 60)")
    rbxl.add_argument("--offset", type=int, help="get, run: Unicode character offset from 0 to 2147483647 (default 0)")
    rbxl.add_argument("--max-chars", type=int, help="get: 1 to 16000 characters per text value (default 2000); "
                                                         "run: 1 to 16000 characters of output (default 16000)")
    rbxl.add_argument("--decode-attributes", action="store_true", default=None, help="get: request typed attributes")
    rbxl.add_argument("--out", type=Path, help="export: .rbxm (or .rbxmx) file to write")
    history = commands.add_parser("history")
    history.add_argument("--place", help=PLACE_HELP)
    selection = history.add_mutually_exclusive_group(required=True)
    selection.add_argument("--path")
    selection.add_argument("--instances", action="store_true", help="recent Studio plugin write receipts")
    history.add_argument("--before", help="next_before from an earlier --instances page")
    history.add_argument("--limit", type=int)
    export = commands.add_parser("export-version")
    export.add_argument("hash")
    export.add_argument("--output", required=True, type=Path)
    for name in ("pause-outbound", "unpause-outbound"):
        command = commands.add_parser(name)
        command.add_argument("--place")
        command.add_argument("--reason", default="")
    command.add_argument("--send", action="store_true", help="also send the files saved during the pause")
    for name in ("apply", "rebase", "checkout", "release", "resume"):
        command = commands.add_parser(name)
        if name in ("apply", "rebase"):
            readiness_option(command)
        if name == "apply":
            selection = command.add_mutually_exclusive_group()
            selection.add_argument("--place", help=PLACE_HELP)
            selection.add_argument("--places", help="comma-separated aliases; copy the first place's local source to each, opening Studio as needed")
            progress_option(command)
        else:
            command.add_argument("--place", help=PLACE_HELP)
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
    packages.add_argument("--place", help=PLACE_HELP)
    publish = commands.add_parser("package-publish", allow_abbrev=False,
                                  help="publish a package version from Studio (dry run without --confirm)")
    publish.add_argument("--place", required=True)
    publish.add_argument("--package", required=True, help="package ID, root path or root name")
    publish.add_argument("--confirm", action="store_true", help="export from Studio and upload the new version")
    publish.add_argument("--wait", type=float, default=60, help="seconds to wait for the Studio export")
    publish.add_argument("--offline", action="store_true",
                         help="build the version from the cached published package and local Files, without Studio")
    create = commands.add_parser("package-create", allow_abbrev=False,
                                 help="upload a .rbxm/.rbxmx as a new package asset (dry run without --confirm)")
    create.add_argument("--file", required=True, type=Path)
    create.add_argument("--name", required=True)
    create.add_argument("--description", default="")
    creator = create.add_mutually_exclusive_group(required=True)
    creator.add_argument("--group", help="group ID that owns the package")
    creator.add_argument("--user", help="user ID that owns the package")
    create.add_argument("--confirm", action="store_true")
    studio_open = commands.add_parser("studio-open", help="open a configured place in Roblox Studio")
    studio_open.add_argument("--place", help=PLACE_HELP)
    progress_option(studio_open)
    studio_save = commands.add_parser(
        "studio-save", help="save without publishing via Team Create or Studio save_place on Windows and macOS",
        description=("With approval, a live Team Create Edit observer requests one version without Studio or notes. "
                     "Check the receipt version with studio-saved for content. When Studio owns the place, "
                     "a verified Edit session on Windows and macOS uses save_place once "
                     "when available, without waiting for autosave. A lost reply never triggers a retry or fallback. "
                     "If the session lacks save_place, macOS uses File > Save to Roblox and waits up to 90 seconds "
                     "for a newer version. The Windows fallback checks Team Create autosave once and writes nothing. "
                     "Without StudioMCP, Windows can still make that read-only check and macOS requires user action. "
                     "--wait-ready waits only for the Edit inventory. Saving never publishes, closes Studio or "
                     "reconnects the observer."))
    studio_save.add_argument("--place", help=PLACE_HELP)
    studio_save.add_argument("--notes", help="request a version history title through save_place")
    progress_option(studio_save)
    readiness_option(studio_save)
    studio_resolve = commands.add_parser(
        "studio-resolve-save", help="settle a save whose receipt was lost, by reading the saved versions",
        description=("Read the saved versions with the Studio account that joins the place. The save is settled as saved "
                     "when a version made after the request holds every script of the place, as it was then or as it is "
                     "now, and as not saved when the newest version is from before the request, which allows one new "
                     "save. Without that proof the block stays. Never saves, publishes or closes."))
    studio_resolve.add_argument("--place", required=True)
    progress_option(studio_resolve)
    studio_saved = commands.add_parser(
        "studio-saved", allow_abbrev=False, help="check save timing, selected content or all scripts in one version",
        description=("Compare the latest saved version's timestamp with script edits sent by StudioWorkflow. "
                     "Use --path to verify selected script contents by hash and --targets for stored properties "
                     "and attributes in the same version. Use --all-scripts separately to compare the entire "
                     "Files script inventory. Reads only. Without an Open Cloud key, all but --targets "
                     "reads with the Studio account of this computer. No save request or proof of authorship."))
    studio_saved.add_argument("--place", help=PLACE_HELP)
    studio_saved.add_argument("--path", action="append", help="verify Source by SHA-256 for this Files path (repeatable)")
    studio_saved.add_argument("--targets", action="append", metavar="JSON",
                              help='one array of 1–32 targets, preferably - for stdin. Example: '
                                   '[{"path":["Workspace","Door"],"class":"Part","property":"Anchored",'
                                   '"type":"Bool","expected":true}]. Use attribute instead of property for '
                                   'Bool, String, Int32 or Float64 (safe integer expected).')
    studio_saved.add_argument("--all-scripts", action="store_true",
                              help="compare all scripts by path and hash (requires --version and --studio-auth)")
    studio_saved.add_argument("--studio-auth", action="store_true",
                              help="authorize the existing Studio account to read this version for --all-scripts")
    studio_saved.add_argument("--version", type=int,
                              help="required for --all-scripts, defaults to latest for --path or --targets")
    studio_saved.add_argument("--sha256", help="expected SHA-256 for one --path in place of the local snapshot")
    studio_saved.add_argument("--timeout", type=float, help=argparse.SUPPRESS)  # play_test, with a saved copy to play
    fonts = commands.add_parser("studio-fonts", allow_abbrev=False,
                                help="on Linux, download the fonts and the default sky of Roblox Studio from "
                                     "Roblox for pictures (dry run without --confirm)")
    fonts.add_argument("--confirm", action="store_true")
    commands.add_parser("key-check", help="check the Open Cloud key: scopes and access to every configured place")
    studio_close = commands.add_parser(
        "studio-close", help="save if needed, then cleanly quit that place's Studio (never forced)",
        description=("Get separate approval to save and to close. If a save is needed, StudioWorkflow prefers "
                     "save_place. For pending script edits in a verified Edit session without save_place, "
                     "Windows may wait up to 300 seconds for Team Create autosave. An unconfirmed save blocks "
                     "the close request. Reconnecting the observer is a separate action requiring its own approval."))
    studio_close.add_argument("--place", help=PLACE_HELP)
    progress_option(studio_close)
    studio_publish = commands.add_parser("studio-publish", allow_abbrev=False,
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
    restart = commands.add_parser("servers-restart", allow_abbrev=False,
                                  help="restart live servers of places (dry run without --confirm)")
    restart.add_argument("--place", dest="places", required=True, action="append", help="repeat for several places")
    restart.add_argument("--all-versions", action="store_true", help="also restart servers already on the newest version")
    restart.add_argument("--bleed-minutes", type=int, default=0, help="stop matchmaking and shut down after N minutes")
    restart.add_argument("--confirm", action="store_true")
    refresh = commands.add_parser("package-refresh",
                                  help="cache the published version of a package as the offline edit base (Studio open)")
    refresh.add_argument("--place", required=True)
    refresh.add_argument("--package", required=True, help="package ID, root path or root name; 'all' for every package")
    refresh.add_argument("--wait", type=float, default=120, help="seconds to wait for the Studio download")
    for command in dict.fromkeys((*commands.choices.values(), *project_commands.choices.values())):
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


def can_ask():
    """On Windows the null device also says that it is a terminal, and a question to it ends the setup."""
    if not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    import ctypes
    import msvcrt
    try:
        console = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    except (OSError, ValueError):
        return False
    return bool(ctypes.WinDLL("kernel32").GetConsoleMode(console, ctypes.byref(ctypes.c_uint32())))


def ask(question, default):
    return input(f"{question} [{default}]: ").strip() or default


def ask_key(root):
    import getpass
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
    from . import linux
    from .installation import _start_direct as start_direct, configure, install_startup, parse_places
    from .playtest import play_binary

    if not shutil.which("git"):
        raise ValueError("Install Git before setup; it is required for conflict merges and checkpoints")
    if args.place:
        places = parse_places(args.place)
    elif (args.root / "studio-workflow.json").exists():
        places = read_config(args.root)["places"]
    elif can_ask():
        print("StudioWorkflow guided setup. Place IDs come from print(game.PlaceId) in Studio (not the Universe ID).")
        values = input("Places, separated by commas (lobby=123456, arena=987654): ")
        places = parse_places(values.split(","))
        if args.agent == "none":
            args.agent = ask("Install agent instructions for codex, claude, both or none?", "both")
        if not args.startup:
            args.startup = ask("Start the bridge now and at login? (y/n)", "y").lower().startswith("y")
    else:
        raise ValueError("Non-interactive setup needs --place alias=PLACE_ID")
    if not args.place and can_ask() and not args.package_key_file and not (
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
            from .mcp_health import key_result
            result["api_key"] = key_result(key_check(workspace), workspace)
        except Exception as error:
            network = isinstance(error, (ConnectionError, TimeoutError)) or "unreachable" in str(error).lower()
            result["api_key"] = {"ok": False, "code": "cloud_unreachable" if network else "key_check_failed",
                                 "problem": "Cannot reach Open Cloud." if network else "Could not check key access.",
                                 "retryable": network, "phase": "key-check",
                                 "action": "Check connectivity and run key-check."}
    else:
        result["api_key"] = {"ok": False, "problem": "No Open Cloud key configured (only needed for packages, "
                             "studio-close/publish and servers-restart)"}
    if args.startup and sys.platform == "linux" and not linux.service_available():
        start_direct(workspace)
        result["startup"], result["startup_note"] = None, linux.NO_SERVICE
    elif args.startup:
        result["startup"] = str(install_startup(workspace))
        if sys.platform == "linux" and (note := linux.service_note()):
            result["startup_note"] = note
    else:
        result["next"] = "Start or restart studioworkflow run, reopen Studio, then run doctor"
    if sys.platform == "linux":
        result.update(restart_studio_required=False, studio=linux.NO_STUDIO, next=(
            "Connect the MCP server" if args.startup
            else "Start or restart studioworkflow run, or connect the MCP server"))
        try:
            play_binary()
        except (OSError, RuntimeError, ValueError):
            result["play_test"] = "Not installed. See Native tools in docs/setup.md."
        if problem := linux.vulkan_problem():
            result["pictures"] = problem
        if problem := linux.text_problem():
            result["interface_text"] = problem
    return result


def job_only_in_the_server(name, data):
    """A handle lives in the process that gave it, and this one ends with its answer."""
    if name in ("play_test", "seed_assets") and data.keys() & {"run_id", "cancel", "report_offset"}:
        raise ValueError(f"A run_id lives in the MCP server that gave it. Here call {name} waits for the whole run.")
    if name == "studio" and (data.get("background") or data.get("action") == "wait"):
        raise ValueError("A job_id lives in the MCP server that gave it. Here studio open, save and close wait for the end: "
                         "leave background out.")


def played(mcp, game, name, data):
    """The report of a run that takes longer than one call, whole."""
    route = {"place": data["place"]} if data.get("place") else {}
    result = mcp.call_tool(game, name, data)
    try:
        poll = dict(route)
        if name == "play_test" and data.get("report") == "full":
            poll["report"] = "full"
        if isinstance(result, dict) and result.get("running"):
            target = game.resolved if isinstance(game, mcp.Unconfigured) else game
            if isinstance(target, mcp.Catalog) or mcp.play_wait({}, target) < 1:
                poll["wait"] = 1
        while isinstance(result, dict) and result.get("running"):
            result = mcp.call_tool(game, name, {"run_id": result["run_id"], **poll})
    except KeyboardInterrupt:
        mcp.call_tool(game, name, {"run_id": result["run_id"], "cancel": True, **route})
        raise
    if isinstance(result, dict) and result.get("truncated") and "next_offset" in result:
        parts, offset = [], 0  # play_test also has the pages of seed_assets
        while offset is not None:
            page = mcp.call_tool(game, "play_test", {"run_id": result["run_id"], "report_offset": offset, **route})
            parts.append(page["report_json"])
            offset = page["next_offset"]
        return json.loads("".join(parts))
    return result


def invoke(args):
    from . import mcp, mcp_tools
    name = args.command.replace("-", "_")
    if name == "call":
        if args.arguments is not None and args.json is not None:
            raise ValueError("Give the arguments once: --json JSON, or the JSON right after the tool")
        name, data = args.tool.replace("-", "_"), json_value(next(
            (given for given in (args.json, args.arguments) if given is not None), "{}"))
    elif name == "change":
        data = json_value(args.json)
    elif name == "read":
        data = {"paths": json_value(args.batch, "--batch"), "place": args.place}
    elif name == "finish":
        data = {"place": args.place, "save": args.save, "confirm": args.confirm,
                **{key: value for key, value in (("paths", args.path), ("timeout", args.timeout), ("notes", args.notes))
                   if value is not None}}
    else:
        data = {"place": args.place, "limit": args.limit}
        if args.since is not None:
            data["since"] = args.since
    if not isinstance(data, dict):
        raise ValueError("The arguments of a tool are a JSON object, such as {\"place\": \"main\"}")
    name, data = mcp_tools.chosen(mcp.TOOLS, name, data)
    if name not in mcp.TOOLS:
        import difflib
        near = difflib.get_close_matches(name, mcp.TOOLS, 3)
        raise ValueError(f"There is no MCP tool {name!r}. " + (f"Did you mean {' or '.join(near)}? " if near else "")
                         + "Tools: " + ", ".join(mcp.TOOLS))
    job_only_in_the_server(name, data)
    if data.get("place") is None and "backend" not in mcp.TOOLS[name][2] and name != "undo":
        data.pop("place", None)
    with contextlib.closing(mcp.find_target(args.root.resolve())) as game:
        run = played if name in ("play_test", "seed_assets") else lambda mcp, *call: mcp.call_tool(*call)
        result = run(mcp, game, name, data)
        if isinstance(result, mcp.studio_session.Capture):
            return result.details
        return result


PLACE_OPERATIONS = {
    "live-luau", "live_luau", "recover-observer", "checkpoint", "apply", "rebase", "checkout", "release", "resume",
    "pause-outbound", "unpause-outbound", "package-publish", "package-refresh", "servers-restart",
    "studio-open", "studio-close", "studio-save", "studio-resolve-save", "studio-publish",
}


def guard_targets(args, config):
    aliases = getattr(args, "places", None)
    if aliases is None:
        aliases = [args.place]
    elif isinstance(aliases, str):
        aliases = [alias.strip() for alias in aliases.split(",")]
    for alias in aliases:
        require_expected_place(config, alias)


def execute(args):
    args.root = workspace_root(args)
    if EXPECT_PLACE in os.environ and args.command in PLACE_OPERATIONS:
        from .config import read_config
        guard_targets(args, read_config(args.root))
    if args.command in ("call", "change", "finish", "place-diff", "place_diff") or (
            args.command == "read" and getattr(args, "batch", None) is not None):
        return invoke(args)
    if args.command == "projects":
        from .projects import execute as execute_projects
        return execute_projects(args)
    if args.command == "claude-plugin":
        from .installation import claude_plugin
        return claude_plugin(args.output, install=args.install, config_dirs=args.config_dir)
    if args.command == "init":
        return initialize(args)
    if args.command == "update":
        from . import installation
        if args.binaries or args.confirm:
            if not args.binaries or args.no_restart:
                raise ValueError("Use update --binaries [--confirm] without --no-restart")
            if not args.confirm:
                plan = installation.binary_update_plan(args.root)
                return {"ok": True, "state": "dry_run", "confirm_required": True,
                        "binaries": plan["binaries"], "action": plan["action"]}
            return installation.update_binaries(args.root)
        return installation.update(args.root, restart=not args.no_restart)
    if args.command == "status" and (args.tools or getattr(args, "mode", None)):
        from . import mcp
        with contextlib.closing(mcp.Game(args.root)) as game:
            return mcp.tool_status(game, {"place": args.place, "mode": getattr(args, "mode", None) or "full"})
    if args.command == "doctor":
        from .diagnostics import doctor
        return doctor(args.root)
    if args.command == "recover-observer":
        from .observer_recovery import recover
        return recover(args.root, args.place, confirm=args.confirm)
    if args.command == "studio-fonts":
        from .studio_fonts import fetch
        return fetch(confirm=args.confirm)
    if args.command == "rbxl":
        return rbxl_command(args)
    if args.command == "rbxl-batch":
        from . import rbxl_batch
        return rbxl_batch.read(args.file, json_value("-" if args.plan == "-" else "@" + args.plan, "plan"))
    if args.command in ("play-test", "seed-assets", "seed_assets"):
        return play_command(args)
    if args.command in PLAY_COMMANDS:
        return PLAY_COMMANDS[args.command].execute(args)
    if args.command in ("live-luau", "live_luau"):
        return live_command(args)
    if args.command in ONE_PLACE and not args.place and getattr(args, "places", None) is None:
        args.place = only_place(args.root)
    if args.command == "syntax":
        from .config import read_config
        from .syntax import check_syntax
        places = read_config(args.root)["places"]
        if args.place not in places:
            raise unknown_place(args.place, places)
        return check_syntax(args.root.resolve(), args.place, args.path, max(1, args.limit))
    if args.command == "studio-saved":
        if args.all_scripts or args.studio_auth:
            if not (args.all_scripts and args.studio_auth):
                raise ValueError("Use --all-scripts and --studio-auth together with --version")
            if args.version is None or not 1 <= args.version <= 2**53 - 1:
                raise ValueError("--all-scripts requires --version with a positive safe integer")
            if any(value is not None for value in (args.path, args.targets, args.sha256, args.timeout)):
                raise ValueError("Use --all-scripts without --path, --targets, --sha256 or --timeout")
            from . import saved_inventory
            return saved_inventory.check(args)
        if args.path is not None or args.version is not None or args.sha256 is not None or args.targets is not None:
            from . import saved_content
            targets = None
            if args.targets is not None:
                if len(args.targets) != 1:
                    raise ValueError("Give --targets once with one JSON array")
                try:
                    targets = json_value(args.targets[0], "--targets", saved_content.MAX_TARGET_BYTES)
                    if not isinstance(targets, list):
                        raise ValueError
                except (ValueError, RecursionError):
                    raise ValueError("Use one --targets JSON array of up to 64 KiB without duplicate keys") from None
            return saved_content.verify(args.root, args.place, args.path, version=args.version, sha256=args.sha256,
                                        targets=targets)
        return saved_status(args.root, args.place, args.timeout)
    read_only = args.command in ("key-check", "status", "wait-ready", "search", "read", "changes", "history", "verify", "console", "operation", "export-version", "packages", "payload-diff", "publish-history")
    if args.command == "studio-save" and (args.root / ".studio-workflow" / "index.sqlite3").is_file():
        read_only = True
    waiting = args.command == "wait-ready" or (getattr(args, "wait_ready", None) is not None and args.place)
    # The observer can hold the writer lock for a while on a large snapshot, so waiting
    # commands poll through a read-only connection.
    with contextlib.ExitStack() as resources:
        return workspace_command(args, resources, read_only, waiting)


def workspace_command(args, resources, read_only, waiting):
    def open_index(read_only):
        workspace = Workspace(args.root, read_only=read_only)
        if EXPECT_PLACE in os.environ and args.command in PLACE_OPERATIONS:
            guard_targets(args, workspace.config)
        if waiting or args.command in ("apply", "rebase", "checkout", "release", "resume"):
            resources.callback(workspace.close)
            workspace.pool_connections(size=1)
        return workspace

    workspace = open_index(read_only or bool(waiting))
    calls = getattr(args, "operation_calls", None)
    if getattr(args, "place", None) and args.place not in workspace.config["places"]:
        raise unknown_place(args.place, workspace.config["places"])
    if waiting:
        target = (args.source or args.place) if args.command == "studio-publish" else args.place
        timeout = args.timeout if args.command == "wait-ready" else args.wait_ready
        ready = workspace.wait_ready(target, timeout, progress=progress_callback(args))
        if args.command == "wait-ready":
            from . import edit_owner, mcp, observer_save
            game = mcp.Game(workspace.root)
            try:
                observer = game.observer_status(target)
            except mcp.ToolError:
                raise edit_owner.refusal(None, code="observer_record_invalid") from None
            owner = edit_owner.read(workspace, target, observer=observer)
            if not owner.ready or game.config != workspace.config:
                raise edit_owner.refusal(owner, code="workspace_changed")
            return {**ready, **owner.public(port=observer_save.observer_port(observer, game.config.get("port")))}
        if not read_only:
            resources.close()
            workspace = open_index(False)
    if args.command == "serve":
        from .bridge import serve
        from .turns import ask_for_turns
        from .supervisor import end_with_supervisor
        end_with_supervisor()
        ask_for_turns()
        serve(workspace)
        return
    if args.command == "run":
        from .supervisor import run
        from .workspace_memory import remember_game
        remember_game(workspace.root)
        if run(workspace) is False and _left_by_a_crash(workspace):
            raise SystemExit(75)  # launchd tries again, and takes over once that bridge ends
        return
    if args.command == "stop":
        from .supervisor import request_stop
        request_stop(workspace.state / "supervisor.stop", workspace.config["installation_id"])
        return {"stop_requested": True, "note": "Use uninstall to remove login startup; it starts the server again at the next login"}
    if args.command == "uninstall":
        from .installation import uninstall
        uninstall(workspace)
        return {"uninstalled": True, "note": "Plugin and login startup removed; local files and history preserved."
                + ("" if sys.platform == "linux" else " Reopen Studio to unload the plugin.")}
    if args.command == "status":
        from . import edit_owner, mcp, observer_save
        result = workspace.status(args.place)
        game = mcp.Game(workspace.root)
        for place, info in result.items():
            try:
                observer = game.observer_status(place)
            except mcp.ToolError:
                observer = {"state": "unknown"}
            info.update(edit_owner.read(workspace, place, observer=observer).public(
                bridge_ready=info.get("state") == "ready",
                port=observer_save.observer_port(observer, workspace.config.get("port"))))
        return result
    if args.command == "search":
        return workspace.query(args.query, args.place, args.limit, full=args.full, observed=args.observed)
    if args.command == "read":
        return workspace.read_source(args.place, args.path, args.start, args.lines, args.max_chars)
    if args.command == "pause-outbound":
        return workspace.set_outbound_paused(True, args.reason, args.place)
    if args.command == "unpause-outbound":
        return workspace.resume_outbound(args.place, args.reason, args.send)
    if args.command == "operation":
        return workspace.operation(args.id)
    if args.command == "history":
        if args.instances:
            from . import bridge_instances
            return bridge_instances.history(workspace, args.place, args.before, 20 if args.limit is None else args.limit)
        if args.before is not None or args.limit is not None:
            raise ValueError("--before and --limit require --instances")
    if args.command == "verify":
        return workspace.verify(args.place, max(1, args.limit))
    if args.command == "console":
        return workspace.console(args.place, args.since, args.level, args.source, args.contains, max(1, args.limit))
    if args.command == "packages":
        from .packages import list_packages
        return list_packages(workspace, args.place)
    if args.command == "package-publish":
        from .packages import publish, publish_offline
        if args.offline:
            return publish_offline(workspace, args.place, args.package, confirm=args.confirm, calls=calls)
        return publish(workspace, args.place, args.package, confirm=args.confirm, wait=min(max(args.wait, 1), 300), calls=calls)
    if args.command == "package-create":
        from .packages import create
        return create(workspace, args.file, args.name, group=args.group, user=args.user,
                      description=args.description, confirm=args.confirm)
    if args.command == "studio-open":
        from .studio import open_place
        return open_place(workspace, args.place, progress=progress_callback(args))
    if args.command == "studio-save":
        from .studio import save_place
        return save_place(workspace, args.place, notes=args.notes, progress=progress_callback(args), calls=calls)
    if args.command == "studio-resolve-save":
        from .studio import resolve_save
        return resolve_save(workspace, args.place, progress=progress_callback(args))
    if args.command == "key-check":
        from .studio import key_check
        from .mcp_health import key_result
        return key_result(key_check(workspace), workspace)
    if args.command == "studio-close":
        from .studio import close_place
        return close_place(workspace, args.place, progress=progress_callback(args))
    if args.command == "studio-publish":
        from .studio import publish_place
        return publish_place(workspace, args.place, source=args.source, confirm=args.confirm, only=args.only, calls=calls)
    if args.command == "payload-diff":
        from .publication import payload_diff
        return payload_diff(workspace, args.place, args.source)
    if args.command == "publish-history":
        from .publication import publication_history
        return publication_history(workspace, args.place, limit=args.limit, offset=args.offset)
    if args.command == "servers-restart":
        from .studio import restart_servers
        return restart_servers(workspace, args.places, confirm=args.confirm, all_versions=args.all_versions,
                               bleed_minutes=args.bleed_minutes, calls=calls)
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
        from . import edit_owner
        owner = edit_owner.read(workspace, args.place)
        if not owner.ready and not args.force and owner.state != "unverified":
            return workspace.defer_apply(args.place, args.path)
        if not owner.ready or owner.read_only:
            raise edit_owner.refusal(owner)
        result = workspace.queue_apply(args.place, args.path, force=args.force, expected_owner=owner)
        if result["state"] in ("queued", "delivered", "applied") and result.get("id") is not None:
            try:
                result = workspace.wait_operation(result["id"], args.wait)
            except (sqlite3.OperationalError, ValueError) as error:
                busy = busy_details(error)
                if not busy:
                    raise
                return {**result, **busy, "hint": f"Read operation {result['id']} before repeating apply."}
        if (result.get("state") in ("applied", "unchanged") and
                edit_owner.read(workspace, args.place) != owner):
            return {"id": result.get("id"), "state": "uncertain", "confirmed": False, "retryable": False,
                    "note": "Edit owner changed. Check history and the new snapshot. Do not repeat apply."}
        return result
    method = getattr(workspace, args.command.replace("-", "_"))
    if args.command == "rebase":
        return method(args.place, args.path, keep=args.keep)
    if getattr(args, "path", None) is not None:
        return method(args.place, args.path)
    return method(args.place)


def _left_by_a_crash(workspace):
    """Started by launchd, and the bridge that already runs has no supervisor."""
    from .bridge_ports import bridge_locked
    from .installation import _supervisor_running
    return (os.environ.get("XPC_SERVICE_NAME", "").startswith("local.studioworkflow.")
            and not _supervisor_running(workspace) and bridge_locked(workspace))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "call":
            from . import mcp_bridge
            with mcp_bridge.auto_start():
                result = execute(args)
        else:
            result = execute(args)
        if result is not None:
            if args.command == "rbxl-batch":
                print(json.dumps(result, separators=(",", ":")))
                return 0 if result["ok"] else 1
            text = json.dumps(result, ensure_ascii=False, indent=2)
            try:
                text.encode(sys.stdout.encoding or "utf-8")
            except (UnicodeEncodeError, LookupError):
                # A Windows console code page cannot show every character, such as the claude CLI's check marks.
                text = json.dumps(result, indent=2)
            print(text)
        if (args.command in ("change", "call", "studio-save", "studio-resolve-save", "finish", *PLAY_COMMANDS)
                and isinstance(result, dict) and result.get("ok") is False):
            return 1
        if args.command == "studio-save" and result.get("state") not in ("saved", "nothing_new"):
            return 1
        if args.command in ("doctor", "key-check") and not result["ok"]:
            return 1
        if args.command == "update" and args.binaries and result.get("ok") is not True:
            return 1
        if args.command in ("play-test", "seed-assets", "seed_assets") and result.get("ok") is not True:
            return 1
        if args.command in ("live-luau", "live_luau") and result.get("ok") is False:
            return 1
        if (args.command == "studio-saved" and (args.all_scripts or args.path is not None or args.targets is not None)
                and result.get("ok") is not True):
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
        if args.command == "rebase" and result.get("action") not in (
                "equal", "take_studio", "keep_local", "merge", "kept_local", "kept_studio", "forgotten"):
            return 1
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        if args.command == "serve":
            from .bridge import report_failure
            report_failure("serve", error)
        details = {**(getattr(error, "details", None) or {}), **busy_details(error)}
        if details.get("reason") == "database_locked":
            details.setdefault("hint", "Check status, changes and pending operations before repeating a write.")
        from http.client import RemoteDisconnected
        if isinstance(error, RemoteDisconnected) and args.command in ("studio-save", "studio-publish"):
            details = {"code": "cloud_disconnected", "hint": "Check Open Cloud connectivity and the current saved or published version before retrying"}
            place = getattr(args, "source", None) or args.place
            try:
                with contextlib.closing(Workspace(args.root, read_only=True)) as workspace:
                    details["observer"] = workspace.status(place, compact=True)[place]
            except (OSError, ValueError, KeyError, sqlite3.Error):
                pass
        from .mcp_health import issue
        problem = issue(error, args.command, retry_safe=args.command in ("read", "status", "changes", "key-check",
                                                                         "place-diff", "place_diff", "studio-saved"))
        print(json.dumps({"error": str(error), "type": type(error).__name__, **problem, **details}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
