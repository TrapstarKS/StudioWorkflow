"""Inspect the installation without creating state or changing a game."""

from http.client import HTTPException
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from .bridge import Workspace
from .config import CONFIG_NAME, read_config


HEALTH_TIMEOUT = 2
SLOW_HEALTH_MS = 1000
# Heartbeats come every second in Edit mode, but the plugin can stay silent up to 15 s during a
# back-off (retry_after is capped at 15 s) or while it walks the place for its inventory.
SLOW_HEARTBEAT_SECONDS = 15


def command(root, *arguments):
    """Forward slashes on Windows: cmd and PowerShell accept them, Git Bash drops unquoted backslashes."""
    if sys.platform == "win32":
        return subprocess.list2cmdline(["studioworkflow", "--root", Path(root).as_posix(), *arguments])
    return shlex.join(["studioworkflow", "--root", str(root), *arguments])


def probe_health(port, key):
    """(health, round trip ms, problem); problem is None when the bridge answered."""
    from .installation import port_listening
    if port_listening(port) is False:
        return None, None, "not_running"
    request = Request(f"http://127.0.0.1:{port}/health", headers={"X-Studio-Workflow-Key": key})
    started = time.perf_counter()
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=HEALTH_TIMEOUT) as response:
            health = json.load(response)
    except HTTPError as error:
        return None, None, f"http_{error.code}"
    except (OSError, HTTPException, ValueError) as error:
        # urllib wraps connect and send errors in URLError, but read errors come unwrapped.
        cause = error.reason if isinstance(error, URLError) and isinstance(error.reason, BaseException) else error
        if isinstance(cause, ConnectionRefusedError):
            return None, None, "not_running"
        if isinstance(cause, TimeoutError):
            return None, None, "timeout"
        if isinstance(cause, (HTTPException, ValueError)) and not isinstance(cause, ConnectionError):
            return None, None, "invalid_response"
        return None, None, "no_answer"  # closed or reset without answering
    if not isinstance(health, dict) or health.get("ok") is not True:
        return None, None, "invalid_response"
    return health, round((time.perf_counter() - started) * 1000, 1), None


def service_problem(root, port, problem):
    """(detail, fix)"""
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
    check("platform", sys.platform in ("darwin", "win32"), "Roblox Studio runs on macOS and Windows",
          "Run StudioWorkflow on the Windows or macOS computer where Roblox Studio is installed")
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
    try:
        workspace = Workspace(root, read_only=True)
        result["places"] = workspace.status()
        check("index", True, "Local source index is available")
    except (ValueError, OSError) as error:
        check("index", False, str(error), f"Start the bridge once so it creates the index: {command(root, 'run')}")
    round_trip = None
    try:
        key = (state / "key").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        check("service", False, "The workspace key .studio-workflow/key is missing or unreadable", reinstall)
    else:
        health, round_trip, problem = probe_health(config["port"], key)
        if problem is None:
            check("service", True, "Authenticated local server is reachable", round_trip_ms=round_trip)
            if isinstance(health.get("status"), dict):
                result["places"] = health["status"]
            from . import code_fingerprint
            running = (health.get("code") or {}).get("module_directory", "an older StudioWorkflow")
            current = (health.get("code") or {}).get("fingerprint") == code_fingerprint()
            check("bridge_version", current, "The bridge runs this copy of StudioWorkflow" if current else
                  f"The bridge runs other code ({running}); run update to restart it on this copy",
                  command(root, "update"))
        else:
            check("service", False, *service_problem(root, config["port"], problem))
    try:
        from .installation import plugin_state
        plugin = plugin_state(root)
        detail = ("The installed Studio plugin matches this StudioWorkflow" if plugin["current"] else
                  "No installed Studio plugin to compare (see the plugin check)" if not plugin["installed"] else
                  "The Studio plugin is older than this StudioWorkflow; run update, then reopen the place in Studio")
        check("plugin_version", plugin["current"] or not plugin["installed"], detail,
              f"{command(root, 'update')}, then reopen the place in Studio")
    except (ValueError, OSError, KeyError) as error:
        check("plugin_version", False, str(error), reinstall)
    places = result.get("places", {})
    if places:
        ready = any(item["state"] == "ready" for item in places.values())
        check("studio", ready, "Open a configured place in Edit mode and accept the plugin's localhost/script permissions; ready means an inventory is complete",
              studio_fix(root, places))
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
