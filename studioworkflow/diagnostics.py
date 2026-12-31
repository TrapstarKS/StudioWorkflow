"""Inspect the installation without creating state or changing a game."""

import contextlib
import json
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

from . import linux
from .bridge import Workspace
from .config import CONFIG_NAME, read_config


HEALTH_TIMEOUT = 2
SLOW_HEALTH_MS = 1000
# Heartbeats come every second in Edit mode, but the plugin can stay silent up to 15 s during a
# back-off (retry_after is capped at 15 s) or while it walks the place for its inventory.
SLOW_HEARTBEAT_SECONDS = 15


def command(root, *arguments, python=None):
    """Forward slashes on Windows: cmd and PowerShell accept them, Git Bash drops unquoted backslashes. `python` names
    one of several installed copies."""
    parts = [*([Path(python), "-m", "studioworkflow"] if python else ["studioworkflow"]),
             *(["--root", Path(root)] if root else []), *arguments]
    if sys.platform == "win32":
        return subprocess.list2cmdline([part.as_posix() if isinstance(part, Path) else part for part in parts])
    return shlex.join(map(str, parts))


def probe_health(workspace, *, on_verified=None):
    """(health, round trip ms, problem); problem is None when the bridge answered."""
    from .installation import probe_bridge
    started = time.perf_counter()
    health, problem = probe_bridge(workspace, HEALTH_TIMEOUT, on_verified=on_verified)
    if problem is not None:
        return None, None, problem
    return health, round((time.perf_counter() - started) * 1000, 1), None


def service_problem(root, port, problem):
    """(detail, fix)"""
    if problem == "key_unavailable":
        return ("The workspace key .studio-workflow/key is missing, invalid or unreadable",
                f"Check workspace permissions and run {command(root, 'init')}, then reopen Studio")
    if problem in ("no_owner", "unverified_owner", "owner_changed"):
        if problem == "owner_changed":
            detail = f"Workspace lock or port changed during /health on port {port}. Result discarded."
        elif problem == "no_owner":
            detail = f"No bridge is listening with verified workspace ownership on port {port}. Authentication skipped."
        else:
            detail = f"Port {port} is occupied but workspace ownership is unverified. Authentication skipped."
        start = f"If the port is free, start the bridge with {command(root, 'run')}. " if problem == "no_owner" else ""
        return (detail, "Check .studio-workflow/bridge.lock and the configured port. " + start +
                f"If another program owns it, choose a free port with {command(root, 'init', '--port', 'PORT')}, "
                "then reopen Studio")
    if problem.startswith("http_3"):
        return (f"Port {port} returned HTTP {problem[5:]}. The /health redirect was refused.",
                f"Check the workspace port and restart the local bridge with {command(root, 'update')}")
    if problem == "not_running":
        return (f"No bridge is listening on 127.0.0.1:{port}",
                f"Start the bridge and keep it running: {command(root, 'run')} (an MCP client starts it too); "
                "its log is .studio-workflow/serve.log")
    if problem == "timeout":
        return (f"The bridge on port {port} did not answer /health within {HEALTH_TIMEOUT} s",
                "It may be activating a large snapshot: run doctor again in a minute. If it stays silent, read "
                f".studio-workflow/serve.log and restart it with {command(root, 'update')}")
    if problem == "no_answer":
        return (f"The program on port {port} closed the connection without answering /health",
                f"If it is this workspace's bridge, read .studio-workflow/serve.log and restart it with "
                f"{command(root, 'update')}; otherwise stop whatever else uses port {port}, or move this workspace "
                f"to a free port with {command(root, 'init', '--port', 'PORT')}")
    answer = "an invalid answer" if problem == "invalid_response" else f"HTTP {problem.removeprefix('http_')}"
    return (f"Port {port} gave {answer}: another program or another workspace's bridge uses it, or the key changed",
            f"Stop whatever else uses port {port}, or move this workspace to a free port with "
            f"{command(root, 'init', '--port', 'PORT')}, then reopen Studio")


def studio_fix(root, places):
    for name, item in places.items():
        if item.get("bridge_error") == "script_path_collision":
            return f"Ask the editor of {name} to distinguish the colliding script or folder names, then wait for sync."
        if "plugin_no_contact_seconds" in item:
            return (f"Studio launched for {name}, but no recent plugin contact. Check localhost and HTTP permissions. "
                    "Wait for the owner to finish before changing the Studio session.")
    by_state = {}
    for name, item in places.items():
        by_state.setdefault(item.get("state"), name)
    if "refreshing" in by_state:
        return f"Studio is still sending the place; wait for it: {command(root, 'wait-ready', '--place', by_state['refreshing'])}"
    if "restart_required" in by_state:
        return f"Close and reopen {by_state['restart_required']} in Studio so it loads the current plugin"
    if "play" in by_state:
        return f"Wait for the owner to finish the Play test in Studio. {by_state['play']} needs Edit mode."
    first = next(iter(places))
    return (f"Open a configured place in Edit mode ({command(root, 'studio-open', '--place', first)} or by hand) and "
            "accept the plugin's HTTP and script permissions")


def _check_observers(workspace, check):
    from . import edit_owner
    for place in workspace.config["places"]:
        owner = edit_owner.read(workspace, place)
        with contextlib.suppress(OSError, ValueError, RecursionError):  # without a record it has nothing to tell
            record = None if owner.ready else edit_owner._record(workspace, place)
            seen = edit_owner.standing(workspace, place, owner, record and record[2])
            if seen and "studio_check" in seen:
                check("observer", False, f"{place}: {seen['reason']}", seen["next"], place=place, code=seen["code"],
                      studio_check=seen["studio_check"])
                continue
        if owner.why not in ("observer_record_invalid", "observer_record_damaged", "observer_lock_invalid", "session_mismatch",
                             "session_invalid", "state_unreadable", "script_path_collision"):
            continue
        failure = owner.lacks()
        fix = failure["next"]
        preview = command(workspace.root, "recover-observer", "--place", place)
        if owner.why == "observer_record_invalid":
            fix = f"Check whether a stopped legacy observer can be recovered with {preview}. Do not delete its file."
        elif owner.why == "observer_record_damaged":
            fix = f"Preview the recovery, which changes nothing and names a missing proof: {preview}. Do not delete the file."
        check("observer", False, f"{place}: {failure['reason']}", fix, place=place, code=owner.why)


def _check_reader(check):
    from .binaries import query_status
    reader = query_status()
    if reader["reason"] == "missing":
        detail = "Optional saved-place reader is not installed"
        ok = True
    else:
        ok = reader["available"] and reader["stale"] is not True
        detail = f"Saved-place reader selected by {reader['python']} ({reader['reason']})"
    check("rbx_query", ok, detail, reader.get("action"), binary=reader)


def doctor(root):
    root = Path(root).resolve()
    result = {"workspace": str(root), "ok": True, "checks": [], "warnings": []}

    def check(name, ok, detail, fix=None, **extra):
        entry = {"name": name, "ok": ok, "detail": detail, **extra}
        if not ok and fix:
            entry["fix"] = fix
        result["checks"].append(entry)
        if not ok:
            result["ok"] = False
            result.setdefault("next", fix or detail)

    check("git", bool(shutil.which("git")), "Git is required for three-way merges and checkpoints",
          "Install Git (https://git-scm.com/downloads), then open a new terminal so it is on PATH")
    on_linux = sys.platform == "linux"
    check("platform", on_linux or sys.platform in ("darwin", "win32"),
          linux.NO_STUDIO if on_linux else "Roblox Studio runs on macOS and Windows",
          "Run StudioWorkflow on Windows, macOS or Linux")
    if on_linux and (problem := linux.vulkan_problem()):
        result["pictures"] = problem
    if on_linux and (problem := linux.text_problem()):
        result["interface_text"] = problem
    try:
        config = read_config(root)
    except (ValueError, OSError) as error:
        fix = (command(root, "init", "--place", "NAME=PLACE_ID") if not (root / CONFIG_NAME).exists()
               else f"Fix {CONFIG_NAME} (see detail), or move it away and run init again")
        check("configuration", False, str(error), fix)
        return result
    check("configuration", True, f"{len(config['places'])} configured place(s)")
    state = root / ".studio-workflow"
    reinstall = f"{command(root, 'init')} (keeps the configured places), then reopen Studio"
    try:
        record = json.loads((state / "installation.json").read_text(encoding="utf-8"))
        check("plugin", Path(record["plugin"]).is_file(),
              "Re-run init if the installed plugin is missing; reopen Studio after installation", reinstall)
    except (ValueError, KeyError, OSError, TypeError):
        check("plugin", False, "Installation record is missing or invalid; re-run init with the same places", reinstall)
    target = SimpleNamespace(root=root, state=state, config=config, verified_owner=None)

    def remember_owner(owner):
        target.verified_owner = owner

    health, round_trip, problem = probe_health(target, on_verified=remember_owner)
    bridge_places = health.get("status") if problem is None else None
    try:
        workspace = Workspace(root, read_only=True)
        if isinstance(bridge_places, dict):
            # Check the full local index, but leave the process listing to the bridge.
            with workspace.connect() as connection:
                workspace._status(connection)
        else:
            result["places"] = workspace.status()
        check("index", True, "Local source index is available")
    except (ValueError, OSError, sqlite3.Error) as error:
        check("index", False, str(error), f"Start the bridge once so it creates the index: {command(root, 'run')}")
    if isinstance(bridge_places, dict):
        result["places"] = bridge_places
    _check_observers(target, check)
    _check_reader(check)
    plugin = {}
    if problem is not None:
        check("service", False, *service_problem(root, config["port"], problem), problem=problem)
        check("plugin_version", False, "Plugin comparison skipped until the workspace bridge can be verified",
              "Resolve the service check and run doctor again")
    else:
        check("service", True, "Authenticated local server is reachable", round_trip_ms=round_trip)
        from . import code_fingerprint
        current = (health.get("code") or {}).get("fingerprint") == code_fingerprint()
        check("bridge_version", current, "The bridge runs this copy of StudioWorkflow" if current else
              "The bridge runs other code. Run update to restart it on this copy", command(root, "update"))
        try:
            from .installation import plugin_state
            plugin = plugin_state(root, require_bridge=target)
            detail = ("The installed Studio plugin matches this StudioWorkflow" if plugin["current"] else
                      "No installed Studio plugin to compare (see the plugin check)" if not plugin["installed"] else
                      "The Studio plugin is older than this StudioWorkflow; run update, then reopen the place in Studio")
            check("plugin_version", plugin["current"] or not plugin["installed"], detail,
                  f"{command(root, 'update')}, then reopen the place in Studio")
        except (ValueError, OSError, KeyError):
            check("plugin_version", False, "Cannot verify the installed plugin or workspace ownership", reinstall)
    places = result.get("places", {})
    if places:
        ready = any(item["state"] == "ready" for item in places.values())
        if on_linux and not ready:
            check("studio", True, "No Studio on another computer is connected to this bridge, which is optional on Linux")
        else:
            check("studio", ready, "Open a configured place in Edit mode and accept the plugin's localhost/script permissions; ready means an inventory is complete",
                  studio_fix(root, places))
    from .mcp_health import parts
    result["parts"] = parts(target, health if problem is None else None, config["places"], plugin=plugin)
    result["latency"] = {"health_round_trip_ms": round_trip,
                         "heartbeat_age_seconds": {name: item.get("heartbeat_age_seconds")
                                                   for name, item in places.items()}}
    if round_trip is not None and round_trip > SLOW_HEALTH_MS:
        result["warnings"].append(f"The bridge took {round_trip} ms to answer /health: it is busy (a large snapshot "
                                  "or a slow disk); edits are delivered late until it catches up")
    for name, item in places.items():
        age = item.get("heartbeat_age_seconds")
        if item.get("state") == "ready" and age is not None and age > SLOW_HEARTBEAT_SECONDS:
            result["warnings"].append(f"{name}: the last plugin heartbeat is {age} s old (it normally comes every "
                                      "second); Studio or the bridge is busy, or Studio is frozen")
    return result
