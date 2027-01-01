"""Small, read-only diagnostics. Never start Studio, probe cloud scopes or restart services here."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import PACKAGE_ROOT, __version__, code_fingerprint, studio_session
from .config import EXPECT_PLACE, expected_place_id, read_config


_hashed = None, None


def _package_files(folder):
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_dir():
                if entry.name != "__pycache__":
                    found += _package_files(entry.path)
            else:
                info = entry.stat()
                found.append((entry.path, info.st_mtime_ns, info.st_size))
    return sorted(found)


def fingerprint():
    """Of the package on disk. It is read again only after a file in it changed."""
    global _hashed
    try:
        files = _package_files(PACKAGE_ROOT)  # before reading: a write in between is seen by the next call
        if _hashed[0] != files:
            _hashed = files, code_fingerprint.__wrapped__()
        return _hashed[1]
    except (OSError, AttributeError):
        return None


# Pin this before a wheel can replace the files under a long-running server.
try:
    _hashed = _package_files(PACKAGE_ROOT), code_fingerprint()
    LOADED = _hashed[1]
except OSError:
    LOADED = None


def installed_version():
    """Of the wheel. The folder that pip leaves beside the package has it in its name."""
    try:
        beside = [entry.name for entry in os.scandir(PACKAGE_ROOT.parent)
                  if entry.name.startswith("studioworkflow-") and entry.name.endswith(".dist-info")]
        if len(beside) == 1:
            return beside[0][len("studioworkflow-"):-len(".dist-info")]
        import importlib.metadata
        return importlib.metadata.version("studioworkflow")
    except (OSError, ValueError, ImportError):  # PackageNotFoundError is an ImportError
        return None


def versions(health, warnings):
    disk, version = fingerprint(), installed_version()
    loaded = os.environ.get("STUDIOWORKFLOW_RELAY_VERSION") or __version__
    stale = bool(loaded != __version__ or version and version != __version__ or disk and LOADED and LOADED != disk)
    if stale:
        warnings.append(f"MCP outdated (loaded {loaded}, installed {version or 'unknown'}). "
                        "Restart this session's connector before editing.")
    code = (health or {}).get("code") or {}
    return {"loaded": loaded, "installed": version, "loaded_fingerprint": LOADED,
            "disk_fingerprint": disk, "bridge_fingerprint": code.get("fingerprint"), "restart_required": stale}


def _release(version):
    return tuple(map(int, version.split("."))) if re.fullmatch(r"[0-9]{1,5}(\.[0-9]{1,5}){2}", str(version)) else None


def _newer(version):
    there, here = _release(version), _release(__version__)
    return bool(there and here and there > here)


def _use(python):
    """How to leave this server for a newer copy."""
    from .diagnostics import command
    return (f"Use that copy: run {command(None, 'claude-plugin', '--install', python=python)} if this server came with the "
            f"plugin, or make {Path(python).as_posix()} -m studioworkflow.mcp the command of its connector. Then restart "
            "this session.")


def _update(game):
    """The call and the command that bring the bridge and the plugin to this server's version."""
    from .diagnostics import command
    return f"update, or {command(game.root, 'update', python=sys.executable)}"


def older_server(game):
    """Why this server must not start the bridge of this workspace, and the way out, or None. An older bridge would run
    over the files and the index of a newer one."""
    from .installation import other_copy
    version, python = other_copy(game) or (None, None)
    if not _newer(version):
        return None
    return (f"This game is set up with StudioWorkflow {version} and this server is {__version__}, so it did not start "
            "the sync bridge", _use(python))


def newer_server(game):
    """What to say after starting the bridge of a workspace that an older version set up, or None."""
    from .installation import other_copy
    version, _ = other_copy(game) or (None, None)
    if version is None or version == __version__ or _newer(version):
        return None
    # Not which one the bridge runs: a login supervisor of the older copy restarts its own.
    return (f"This game was set up with {version} and this server is {__version__}. When authorized and outside Play call "
            f"{_update(game)}: it brings the bridge and the Studio plugin to this version.")


def release_warnings(game, health):
    """This server, the bridge, the Studio plugin and the copy that set the game up should be one version."""
    from . import installation
    code = (health or {}).get("code") or {}
    if _newer(code.get("version")) and code.get("python"):
        version, python, what = code["version"], code["python"], "sync bridge runs"
    else:
        version, python = installation.other_copy(game) or (None, None)
        what = "game is set up with"
    if _newer(version):
        return [f"This MCP server is {__version__} and the {what} {version}. Do not call update from this session: it "
                f"would take the game back to {__version__}. {_use(python)}"]
    warnings = []
    if health is not None and code.get("fingerprint") != code_fingerprint():
        there = code.get("version")
        same = "Same number, other code: ask the user which copy should stay. " if there == __version__ else ""
        warnings.append(f"The sync bridge runs {there or 'other code'} ({code.get('module_directory', 'an older copy')}) and "
                        f"this MCP server is {__version__}. {same}When authorized call {_update(game)}: it restarts the "
                        "bridge on this copy")
    try:
        plugin = installation.plugin_state(game.root)
    except (OSError, ValueError, KeyError):
        plugin = {"installed": False}
    if plugin["installed"] and not plugin["current"]:
        warnings.append(f"The Studio plugin ({plugin.get('version') or 'unknown version'}) is not the one of this "
                        f"StudioWorkflow ({__version__}). When authorized and outside Play call {_update(game)}. The updated "
                        "plugin loads the next time the place opens in Studio.")
    return warnings


MIXED_SECONDS = 5
_MATCHED = {}  # workspace root -> when its bridge last answered with the code of this process


def mixed(game):
    """(code, what differs, the way out) when a write would cross two versions of StudioWorkflow, or None. A bridge that
    gives no answer here is left to the write itself, which waits for it or queues."""
    from . import installation
    disk = fingerprint()
    if disk and LOADED and disk != LOADED:
        return ("server_outdated", f"This MCP server still runs StudioWorkflow {__version__} and the files of that copy were "
                f"replaced (now {installed_version() or 'unknown'})", "Restart this session's MCP connector, then call status.")
    if time.monotonic() - _MATCHED.get(game.root, float("-inf")) < MIXED_SECONDS:
        return None
    health, _ = installation.probe_bridge(game, 2, connect_timeout=0.3, include_status=False)
    if health is None:
        older = older_server(game)
        return ("server_older", *older) if older else None
    code = health.get("code") if isinstance(health.get("code"), dict) else {}
    if LOADED and code.get("fingerprint") == LOADED:
        _MATCHED[game.root] = time.monotonic()
        return None
    there = code.get("version")
    differs = f"The sync bridge of this game runs StudioWorkflow {there or 'of an unknown version'} and this MCP server is {__version__}"
    if _newer(there):
        return "server_older", differs, _use(code["python"]) if code.get("python") else "Use the newer copy in this session."
    same = " with other code" if there == __version__ else ""
    return "bridge_differs", differs + same, f"When authorized and outside Play call {_update(game)}. Then repeat this call."


def _tool_part(name, row):
    from . import binaries, prebuilt
    digest, target = row.get("sha256"), prebuilt.host_target()
    version = max((version for (version, platform), release in prebuilt.RELEASES.items() if digest and platform == target
                   and (release.files or {}).get(binaries.file_name(name)) == digest), key=_release, default=None)
    state = ("missing" if row.get("reason") == "missing" else "differs" if row.get("stale")
             else "same" if row.get("available") and row.get("stale") is False else "unknown")
    return {"version": version, "source": row.get("source"), "sha": (digest or "")[:12] or None, "state": state,
            **({"reason": row["reason"]} if state in ("differs", "unknown") and row.get("reason") else {})}


def parts(game, health, places, tools=None, plugin=None):
    """What runs here and what is selected to run: version, source, short hash, whether it is the version of this copy, and
    the writes that a difference stops. A part that does not tell is unknown, never the same. `plugin` is a state that the
    caller read, or {} when it may not read the key."""
    from . import binaries, installation
    from .bridge import _observer_record, _observer_version
    disk = fingerprint()
    client = "same" if disk and disk == LOADED else "differs" if disk and LOADED else "unknown"
    checkout = (PACKAGE_ROOT.parent / ".git").exists()
    found = [{"part": "package", "version": __version__, "source": "checkout" if checkout else "wheel", "sha": LOADED,
              "state": client, **({"stops": "edits and saves of this process"} if client != "same" else {})}]
    code = (health or {}).get("code") or {}
    state = "not_running" if health is None else "same" if LOADED and code.get("fingerprint") == LOADED else "differs"
    here = code.get("module_directory") == str(PACKAGE_ROOT.parent)
    found.append({"part": "bridge", "version": code.get("version"), "sha": code.get("fingerprint"), "state": state,
                  **({"source": "this copy" if here else "another copy"} if health else {}),
                  **({"stops": "edits and saves of an MCP server with other code"} if state == "differs" else {})})
    try:
        plugin = installation.plugin_state(game.root) if plugin is None else plugin
        state = "missing" if not plugin["installed"] else "same" if plugin["current"] else "differs"
        found.append({"part": "plugin", "version": plugin.get("version"), "source": "installed file", "state": state})
    except (OSError, ValueError, KeyError, TypeError):
        found.append({"part": "plugin", "version": None, "source": "installed file", "state": "unknown"})
    status = (health or {}).get("status") or {}
    for place in places:
        row = status.get(place) if isinstance(status.get(place), dict) else {}
        if version := row.get("plugin_version"):
            found.append({"part": "plugin", "place": place, "version": version, "source": "open in Studio",
                          "state": "same" if version == __version__ else "differs",
                          **({"stops": "edits through Studio"} if row.get("restart_required") else {})})
        try:
            record = (_observer_record(game.state, place, game.config["places"][place]["place_id"]) or (0, 0, {}))[2]
        except (AttributeError, OSError, ValueError, KeyError, RecursionError):
            record = {}
        if record.get("state") == "live":
            version = record["version"] if _observer_version(record) else None
            found.append({"part": "observer", "place": place, "version": version, "source": "running",
                          "state": "same" if version == __version__ else "differs" if version else "unknown",
                          **({"stops": "save"} if record.get("save_version") is not True else {})})
    tools = tools or binaries.binary_status(game.root)
    if "rbx_query" not in tools:
        tools = {**tools, "rbx_query": binaries.query_status()}
    for name, row in tools.items():
        found.append({"part": name, **_tool_part(name, row)})
    return found


def supervisor(state):
    try:
        path = state / "supervisor.heartbeat"
        from .bridge import is_link
        if is_link(state) or is_link(path) or path.stat().st_nlink != 1:
            return {"state": "unknown"}
        with path.open("rb") as stream:
            record = json.loads(stream.read(4097))
        at = record.get("at", record.get("time"))
        if type(at) not in (int, float) or not 0 < at <= time.time():
            return {"state": "unknown"}
        age = round(time.time() - at)
        stopped = record.get("state") in ("stopped", "exited", "stopping")
        status = "stopped" if stopped else "stale" if age > 20 else "recent"
        return {"state": status, "last_seen": at, "age_seconds": age,
                "pid": record.get("pid") if type(record.get("pid")) is int else None}
    except (OSError, ValueError, AttributeError, RecursionError):
        return {"state": "unknown"}


def clean_reason(info):
    if info.get("state") == "ready" and isinstance(info.get("reason"), str):
        return {**info, "reason": info["reason"].split(". Last plugin transport error reported ", 1)[0]}
    return info


_LIFECYCLE_PROBLEMS = {
    "lifecycle_invalid": "Invalid Studio lifecycle record.",
    "lifecycle_unavailable": "Studio lifecycle record unavailable.",
}
_PRESERVE_SESSION = ("Preserve the session and the lifecycle record. Inspect Studio and the saved version "
                     "without making changes. Do not retry, delete the record, close Studio or reconnect.")


def issue(message, phase, *, code=None, retry_safe=False):
    value = str(message)
    low = value.lower()
    # Native Studio calls can wrap InvalidState in ToolError and lose its details.
    if not code:
        if low.startswith("invalid studio lifecycle record"):
            code = "lifecycle_invalid"
        elif low.startswith(("studio lifecycle record unavailable", "unsafe studio state file",
                             "cannot trust the studio state directory")):
            code = "lifecycle_unavailable"
    if isinstance(code, str) and code in _LIFECYCLE_PROBLEMS:
        return {"code": code, "message": _LIFECYCLE_PROBLEMS[code], "action": _PRESERVE_SESSION,
                "phase": phase, "retryable": False, "retry_safe": False}
    kind, action, transient = "request_failed", "Check status mode=health and the request arguments.", False
    if value.startswith(EXPECT_PLACE):
        kind = "place_identity_mismatch"
        action = "Check status mode=health, the workspace root and the expected Place ID before editing."
    elif "database is locked" in low or "index is busy" in low or "index stayed busy" in low:
        kind, action, transient = "index_busy", "Wait 3 s and check pending operations.", True
    elif "key" in low and any(k in low for k in ("no ", "missing", "configure", "not found")):
        kind, action = "no_api_key", "Configure the Open Cloud key and run key-check."
    elif "unreachable" in low or "network" in low or "connection reset" in low:
        if "observer" in low:
            kind, action = "observer_unreachable", "Check status and observer identity before connecting."
        else:
            kind, action, transient = "cloud_unreachable", "Check connectivity and run key-check.", True
    elif "studiomcp" in low and ("time" in low or "unconfirmed" in low):
        kind = "studio_mcp_timeout" if "time" in low else "studio_unconfirmed"
        action = "Check Studio MCP, session and the saved version before retrying."
    elif "not responding" in low or "responsive: false" in low:
        kind, action, transient = "studio_busy", "Wait and inspect list_roblox_studios with the same studio_id.", True
    elif "play state" in low or "get_studio_state" in low:
        kind, action = "studio_state_unverified", "Read get_studio_state for this studio_id. Keep Play running."
    elif "studio operation in progress" in low:
        kind, action = "studio_busy", "Check status mode=health for the active operation."
    elif "session changed" in low:
        kind, action = "session_changed", "Compare studio_id, PID and place with list_roblox_studios."
    elif "studio-workflow.json" in low:
        kind, action = "workspace_missing", "Set STUDIOWORKFLOW_ROOT to the intended workspace and restart this connector."
    elif "timed out" in low or "unconfirmed" in low:
        kind, action = "delivery_unknown", "Inspect the target and history before any retry."
    return {"code": code or kind, "message": value[:500], "action": action, "phase": phase,
            "retryable": transient and retry_safe, "retry_safe": retry_safe}


_SCOPES = {}


def key_result(result, workspace=None):
    if workspace is not None:
        key = (workspace.root, workspace.config.get("installation_id"))
        _SCOPES.pop(key, None)
        if isinstance(result, dict) and isinstance(result.get("scopes"), list):
            if len(_SCOPES) >= 16:
                _SCOPES.pop(next(iter(_SCOPES)))
            _SCOPES[key] = (time.monotonic(), [field for field in result["scopes"][:16]
                            if isinstance(field, str) and re.fullmatch(r"[a-zA-Z0-9:_-]{1,64}", field)])
    if isinstance(result, dict) and result.get("ok") is False and "code" not in result:
        problem = str(result.get("problem", ""))
        if re.search(r"unreachable|timed out|network|connection reset", problem, re.I):
            problem = "Roblox Assets API unreachable"
            return {**result, **issue(problem, "key-check", retry_safe=True),
                    "problem": problem, "fix": "Check connectivity and retry key-check."}
    return result


def diagnostic_state(row):
    if "state_unparsed" not in row:
        return row
    raw = row.get("state_raw", "")
    if not isinstance(raw, str) or re.search(
            r"(?i)authorization|cookie|roblosecurity|bearer\s|api[-_ ]?key|password|secret|token", raw):
        row = {**row, "state_raw": "[redacted]"}
        row.pop("state", None)
    return row


def session_summary(sessions):
    result = {}
    for key, row in sessions.items():
        place = str(row.get("placeId"))
        if place in result:
            result[place] = {"ambiguous": True}
            continue
        mode = None
        try:
            fields = studio_session.session_fields(row)
            value = fields.get("mode", fields.get("state"))
            if value in ("Edit", "Play", "Run", "Paused"):
                mode = value
        except ValueError:
            pass
        result[place] = {"studio_id": key, "mode": mode, "cached_at": int(time.time())}
    return result


def plugin_sessions(game, places):
    from .bridge import is_link
    path = game.state / "index.sqlite3"
    if is_link(game.state) or is_link(path) or not path.is_file():
        return {}
    try:
        with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            places = tuple(places)
            result = {}
            size = 500  # Older SQLite builds allow 999 parameters.
            for start in range(0, len(places), size):
                batch = places[start:start + size]
                placeholders = ",".join("?" * len(batch))
                rows = db.execute(f"SELECT place,session,complete,heartbeat FROM sessions WHERE place IN ({placeholders})",
                                  batch)
                for place, session, complete, heartbeat in rows:
                    if session.startswith("tc"):
                        continue
                    age = round(max(0, time.time() - heartbeat), 1) if heartbeat else None
                    result[place] = {"session": hashlib.sha256(session.encode()).hexdigest()[:12],
                                     "complete": bool(complete), "heartbeat_age_seconds": age}
            return {place: result[place] for place in places if place in result}
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
        return {}


def pool_counts(root):
    from . import play_pool
    try:
        key = play_pool._identity(root)
        if not play_pool._lock.acquire(timeout=0.05):
            return {}
        try:
            workers = [w for w in play_pool._workers if w.key[0] == key]
            return {"resident": len(workers),
                    "idle": sum(not w.busy and not w.stale(time.monotonic()) for w in workers)}
        finally:
            play_pool._lock.release()
    except (OSError, ValueError, AttributeError):
        return {}


def _lifecycle_summary(game, place):
    from . import edit_owner, studio_lifecycle
    try:
        with edit_owner.PROBE:
            record = studio_lifecycle.status(game, place)
    except studio_lifecycle.InvalidState:
        record = {"code": "lifecycle_invalid", "pending": True}
    except OSError:
        record = {"code": "lifecycle_unavailable"}
    code = record.get("code")
    if code in _LIFECYCLE_PROBLEMS:
        # The lock flags are conservative guards, not evidence of a running operation.
        flags = {k: record[k] for k in ("active", "pending") if type(record.get(k)) is bool}
        return {**flags, "state": "invalid" if code == "lifecycle_invalid" else "unknown",
                "code": code, "retryable": False, "unconfirmed_receipt": True,
                "action": _LIFECYCLE_PROBLEMS[code] + " " + _PRESERVE_SESSION}
    summary = {k: record[k] for k in ("state", "active", "phase", "op_id", "code", "pending") if k in record}
    if record.get("unconfirmed_receipt") is True:
        summary["unconfirmed_receipt"] = True
        if "receipt_via" in record:
            summary["receipt_via"] = record["receipt_via"]
    return summary


def workspace_identity(game, places):
    # Distinguish equal folder names without returning the full path or installation ID.
    root = Path(game.root).resolve()
    root_id = hashlib.sha256(os.fsencode(os.path.normcase(root))).hexdigest()[:16]
    identity = {"root_name": root.name[:80] if root.name.isprintable() else None, "root_id": root_id}
    try:
        expected = expected_place_id()
    except ValueError:
        return {**identity, "guard": "invalid"}
    if expected is None:
        return identity
    identity["expected_place_id"] = expected
    try:
        if game.config != read_config(root):
            return {**identity, "guard": "workspace_changed"}
    except (OSError, ValueError, RecursionError):
        return {**identity, "guard": "workspace_unavailable"}
    for alias in places:
        if game.place_id(alias) == expected:
            return {**identity, "guard": "matched", "expected_alias": alias}
    return {**identity, "guard": "mismatch"}


INSTANCE_ADVICE = ("A plugin edit is pending or uncertain. Check history with instances=true and read back "
                   "the affected properties in the same editor. Do not repeat the edit.")


def place_routes(game, owner, info, observer, launcher, *, studio=None, lifecycle=None, binaries=None):
    from . import capabilities, observer_save
    return capabilities.describe(owner, info=info, observer=observer,
                                 port=observer_save.observer_port(observer, game.config.get("port")),
                                 studio={"launcher": launcher, **(studio or {})}, lifecycle=lifecycle, binaries=binaries)


def summary(game, places, health, latency, versions, heartbeat, warnings, tool_error):
    from . import edit_owner, observer_save, studio
    code = (health or {}).get("code") or {}
    status = (health or {}).get("status") or {}
    bridge_version = code.get("version")
    if bridge_version is None and LOADED and code.get("fingerprint") == LOADED:
        bridge_version = __version__
    identity = workspace_identity(game, places)
    result = {"version": __version__, "workspace": identity, "versions": versions, "supervisor": heartbeat,
              "bridge": {"running": bool(health), "port": game.config.get("port"), "latency_ms": latency,
                         "version": bridge_version, "fingerprint": code.get("fingerprint")},
              "studio_mcp": {"launcher": bool(studio.studio_mcp_command())},
              "key": {"configured": bool(game.config.get("package_api_key_file")), "scopes": None},
              "places": {}}
    cached = _SCOPES.get((game.root, game.config.get("installation_id")))
    if cached and time.monotonic() - cached[0] < 300:
        result["key"].update(scopes=cached[1], cached_seconds=round(time.monotonic() - cached[0]))
    sessions = plugin_sessions(game, places)
    if versions["restart_required"]:
        result["next"] = "Restart this session's MCP connector."
    elif not health:
        result["next"] = "Run doctor and check the bridge before editing."
    elif code.get("fingerprint") != LOADED:
        result["next"] = "This server and the sync bridge run different code. Do what warnings says before editing."
    lifecycle_advice = receipt_advice = None
    for place in places:
        info = status.get(place) or {}
        try:
            observer = game.observer_status(place)
        except (OSError, ValueError, RuntimeError, tool_error) as error:
            observer = {"state": "unknown", "code": (getattr(error, "details", None) or {}).get("code")}
        lifecycle = _lifecycle_summary(game, place)
        plugin = sessions.get(place, {"session": None})
        if info.get("state") != "ready" and info.get("plugin_transport_error"):
            plugin["last_error"] = info["plugin_transport_error"]
        place_id = game.place_id(place)
        row = {"place_id": place_id, "sync": info.get("state", "unknown"), "plugin": plugin,
               "observer": {k: observer[k] for k in ("state", "code", "exit_reason", "bridge_error") if observer.get(k)},
               "studio": getattr(game, "_session_summary", {}).get(str(place_id)),
               "lifecycle": lifecycle}
        record_problem = lifecycle.get("code") in _LIFECYCLE_PROBLEMS
        if record_problem:
            row["next"] = lifecycle["action"]
            lifecycle_advice = lifecycle_advice or row["next"]
        elif lifecycle.get("unconfirmed_receipt"):
            team = lifecycle.get("receipt_via") == "team-create"
            row["next"] = (f"Save receipt unconfirmed for {place}. Do not repeat save{',' if not team else ' or'} close "
                           f"Studio{' or reconnect' if not team else ''}. "
                           "After any pending operation studio action=resolve_save settles it and saves nothing. "
                           "studio action=saved with paths verifies script hashes only. Check instance edits separately.")
            receipt_advice = receipt_advice or row["next"]
        owner = edit_owner.read(game, place, observer=observer)
        row.update(owner.public(
            bridge_ready=info.get("state") == "ready", port=observer_save.observer_port(observer, game.config.get("port"))))
        row["routes"] = place_routes(game, owner, info, observer, result["studio_mcp"]["launcher"],
                                     studio=row["studio"], lifecycle=lifecycle)
        if info.get("instance_unsettled"):
            row["instance_unsettled"] = True
            row.setdefault("next", INSTANCE_ADVICE)
            result.setdefault("next", f"{place}: {row['next']}")
        refused = edit_owner.standing(game, place, owner, observer, paused=info.get("outbound_paused") is True)
        if refused:
            row["edit_refusal"] = refused
        for field in ("auto_reconnect", "waiting_edits", "waiting_edit_paths"):
            if info.get(field):
                row[field] = info[field]
        result["places"][place] = row
        if not record_problem and (lifecycle.get("active") or lifecycle.get("pending")):
            result.setdefault("next", "Wait for the Studio operation. Do not repeat it.")
        elif refused and not record_problem and not lifecycle.get("unconfirmed_receipt"):
            result.setdefault("next", f"{place}: {refused['reason']}. {refused['next']}")
        elif info.get("state") != "ready" or info.get("outbound_paused") or observer.get("bridge_error"):
            result.setdefault("next", f"Check status place={place} before editing.")
        elif info.get("sync_issues") or info.get("sync_pending"):
            result.setdefault("next", f"Inspect changes place={place} before editing.")
    if identity.get("guard") not in (None, "matched"):
        warnings.append(f"{EXPECT_PLACE} check failed ({identity['guard']}). "
                        "Verify the workspace, alias and expected Place ID before editing.")
        result["next"] = lifecycle_advice or receipt_advice or warnings[-1]
    if warnings:
        result["warnings"] = warnings
    result.setdefault("next", lifecycle_advice or receipt_advice or "Read the target scripts before editing.")
    return result
