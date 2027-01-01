"""Read the current bridge generation. A process by itself does not own Edit."""

from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time

from . import bridge


PLUGIN = "studio-plugin"
OBSERVER = "team-create-observer"
ROUTES = {OBSERVER: "observer", PLUGIN: "studio"}
# An OS lock is probed by taking it for an instant. Two threads of one process probing together would each read the
# other's probe as an owner, so every probe holds this.
PROBE = threading.RLock()
JOINING = ("joining", "reconnecting", "starting")
AGAIN = "Call status again in a few seconds."
STAYS = AGAIN + " If it stays, show this answer to the user."
LOOK = "Show the user the end of .studio-workflow/tc-<place>.log before trying anything else."
# What each refusal lacks, and the one step that follows. Only play may name Play.
REASONS = {
    "play": ("Studio is in Play", "Keep Play running and ask again once Studio is back in Edit."),
    # An observer that runs, starts or ends.
    "observer_lock_held": ("An observer process still holds the lock of this place", AGAIN),
    "observer_joining": ("The Team Create observer is still joining this place", AGAIN + " Do not start another one."),
    "observer_running": ("The observer's record says it still runs, while the last session in the index is Studio's", AGAIN),
    "observer_silent": ("The bridge has not heard from the observer within the heartbeat timeout",
                        AGAIN + " Keep the observer running."),
    "observer_changed": ("The observer's record changed while it was being read", AGAIN),
    "script_path_collision": ("Several scripts map to the same file",
                              "Ask the editor to distinguish the colliding script or folder names, then wait for sync."),
    "bridge_unreachable": ("The observer runs but cannot reach the sync bridge",
                           "Call connect without take_over: it restores the bridge and keeps the observer."),
    "observer_read_only": ("The observer joined this place read-only", "Ask the user before joining again without read_only."),
    "observer_owns_edit": ("The Team Create observer has this place, not Studio",
                           "Work through the observer: Files/ with wait_synced, and the instance tools."),
    "observer_in_use": ("Other sessions still use the observer of this place", "Wait until they disconnect."),
    # An observer that left, and what still has to prove it.
    "observer_exited": ("The observer that had this place is not running",
                        "Call connect once, when authorized: it checks that exit and names what is missing."),
    "observer_exit_unrecorded": ("Nobody holds the observer's lock, and the bridge has not recorded its exit yet",
                                 "Call status, which starts a stopped bridge, then connect once."),
    "observer_exit_unproven": ("The observer's record does not prove that it released this place", LOOK),
    "observer_process_running": ("The process of the last observer still runs, or cannot be told from another one",
                                 "Wait for that process to end, then call connect once."),
    "observer_lock_missing": ("The lock file of the last observer is missing, so its exit cannot be proven", LOOK),
    "observer_lock_invalid": ("The observer's lock is not a plain file", "Show the .studio-workflow folder to the user."),
    "observer_record_invalid": ("The observer's status file is missing, incomplete or of another place",
                                "For an old stopped observer, preview studioworkflow recover-observer --place <place>. "
                                "Show .studio-workflow/tc-<place>.json to the user. Do not delete it."),
    "observer_record_damaged": ("The observer's status file is cut, empty or full of NUL bytes",
                                "Preview studioworkflow recover-observer --place <place>: it names what --confirm would do "
                                "or the proof that is missing. Do not delete the file."),
    "observer_record_readable": ("The observer's record can be read, so there is nothing to recover",
                                 "Call status, then connect once, when authorized."),
    "observer_identity_unknown": ("Neither the index nor the log says which observer wrote the damaged record, and the "
                                  "computer has not restarted since", LOOK + " A restart of the computer is a proof too."),
    "studio_operation": ("Another open, save or close of this place has not ended", AGAIN),
    "session_mismatch": ("The index and the observer's record name different sessions", STAYS),
    "session_not_retired": ("The last session in the index was not closed, so it may still own Edit", STAYS),
    "observer_stopping": ("A disconnect was asked and the observer has not confirmed it", STAYS),
    "bridge_stopping": ("The sync bridge was asked to stop and has not started since",
                        "Wait for that stop or update to end, then start the bridge with the run command."),
    "pending_operation": ("An edit or export already left for the place and its result is unknown",
                          "Read its result with changes and history. Do not send it again."),
    "handoff_pending": ("The bridge is still deciding who has this place after Studio left", AGAIN),
    # Studio.
    "studio_silent": ("The Studio plugin stopped calling in without saying goodbye",
                      AGAIN + " If auto_reconnect shows there, let it finish."),
    "studio_exit_unproven": ("The Studio plugin said goodbye, but nothing proves that its Studio process ended",
                             "Call connect once: it uses the plugin if that calls in again, or joins by itself after that "
                             "Studio closes or leaves the place."),
    "studio_owns_edit": ("Studio has this place open", "Call status and keep using that session."),
    "studio_has_place": ("The observer left because Studio opened this place", "Wait for the Studio plugin, then call status."),
    "studio_may_have_place": ("An open Roblox Studio may have this place",
                              "Leave that Studio alone and call connect again after it closes."),
    "studio_unverified": ("Cannot tell which place the open Roblox Studio has",
                          "Leave Studio running. Check list_roblox_studios and get_studio_state for this place."),
    "studio_mcp_only": ("StudioMCP verified the open place without a complete plugin inventory",
                        "Use the listed Studio tools with this studio_id. Check status before sending files."),
    "receipt_unconfirmed": ("The last save of this place has no confirmed receipt",
                            "Do not save or close again. studio action=resolve_save reads the saved versions and settles it."),
    # The index.
    "inventory_incomplete": ("The place inventory is still being received", AGAIN),
    "plugin_transport_error": ("The Studio plugin reported a transport error after its last inventory", AGAIN),
    "plugin_outdated": ("Studio runs a plugin older than this bridge accepts",
                        "Ask before closing or reopening the place: the updated plugin loads when it opens."),
    "session_invalid": ("The index holds an invalid session for this place", "Show this answer to the user."),
    "session_ended": ("The last session of this place ended and nothing has it open",
                      "Ask before connect or studio action=open."),
    "index_busy": ("The local index is busy", "Call status again in 3 s."),
    "state_unreadable": ("The workspace state cannot be read", "Check the .studio-workflow folder and its permissions."),
    # The request itself.
    "outbound_paused": ("Outbound sync is paused", "Ask the user, then resume it with pause_sync paused=false."),
    "editor_differs": ("The edit expects another editor or session than the one that has this place",
                       "Read the target again, then use the edit_session that status shows."),
    "edit_owner_changed": ("The Edit owner of this place changed during the request", "Call status before asking again."),
    "workspace_changed": ("studio-workflow.json changed during the request", "Restart this connector, then call status."),
    "cancelled": ("The request was cancelled", "Call status before asking again."),
}
# For a view that names no proof.
UNNAMED = {"play": "play", "offline": "studio_silent", "refreshing": "inventory_incomplete", "ready": "edit_owner_changed",
           "idle": "session_ended", "closed": "session_ended", "stopped": "session_ended",
           "recovering": "session_mismatch", "unverified": "state_unreadable"}


@dataclass(frozen=True)
class View:
    state: str
    source: str = "none"
    identity: tuple = field(default=(), repr=False)
    read_only: bool = False
    # The proof that is missing, as a key of REASONS. Not compared: two views of one owner stay equal.
    why: str = field(default="", compare=False)
    detail: str = field(default="", compare=False)
    instances: bool = field(default=False, compare=False)
    paused: bool = field(default=False, compare=False)
    instance_clone: bool = field(default=False, compare=False)

    @property
    def ready(self):
        return self.state == "ready"

    @property
    def vacant(self):
        return self.state in ("idle", "closed", "stopped")

    @property
    def studio_candidate(self):
        """Studio MCP may check for a writable Edit window. It must still verify the session."""
        return (self.vacant or self.ready and self.source == PLUGIN
                or self.state == "offline" and self.source != OBSERVER)

    def public(self, *, bridge_ready=True, port=None):
        ready = self.ready and bridge_ready is True
        return {"connection": self.source if ready else "none",
                "edit_state": "recovering" if self.ready and not ready else self.state,
                "instance_api": ready and self.source == OBSERVER and type(port) is int and 1 <= port <= 65535,
                **({"edit_session": self.session} if ready and self.session else {})}

    @property
    def session(self):
        """Names the route and the session of an editor that is ready, for an edit to expect. "" without one."""
        if not self.ready or self.source not in ROUTES or len(self.identity) < 2:
            return ""
        digest = hashlib.sha256(json.dumps(self.identity[:2]).encode()).hexdigest()[:12]
        return f"{ROUTES[self.source]}-{digest}"

    def lacks(self, code=None):
        """{code, reason, next}. `code` says what else was wrong when the view itself would do."""
        if self.ready or self.vacant:
            code = code or ("observer_read_only" if self.read_only else None)
        else:
            code = self.why or None
        code = code or UNNAMED[self.state]
        reason, step = REASONS[code]
        return {"code": code, "reason": reason + (f" ({self.detail})" if self.detail else ""), "next": step}


def refusal(view=None, kind=ValueError, *, code=None, note=""):
    """The error for an action that this view does not allow. An unusable view explains itself; `code` is for the rest."""
    lacks = (view or View("ready")).lacks(code)
    error = kind(f"{lacks['reason']} [{lacks['code']}]. {note + ' ' if note else ''}Next: {lacks['next']}")
    error.details = {"code": lacks["code"], "action": lacks["next"]}
    return error


def require_expected(view, route, expected, kind, note):
    """Refuses an edit that names another route, or another session of it, than the one it would go to."""
    if not expected:
        return
    if (not view.ready or ROUTES.get(view.source) == route) and expected in (route, view.session):
        return
    found = view.session or f"{route}, without a synced session"
    reason, step = REASONS["editor_differs"]
    error = kind(f"{reason} [editor_differs]. Expected {expected}, found {found}. {note} Next: {step}")
    error.details = {"code": "editor_differs", "action": step}
    raise error


# None of it asks an editor, and mcp_lanes lets it run beside a connect.
LOCAL = ("read, search, check_syntax, changes, place_diff, rbxl_query, play_test with file or source=saved, explorer "
         "and get_instance (read source and age_seconds), and edits to Files/, which are sent once Edit is ready")


def meanwhile(view):
    """What works and what does not while a place has no Edit owner that can write."""
    if view.ready and view.source == PLUGIN and view.instances:
        return {"works": LOCAL + ". Studio MCP has separate permission checks",
                "blocked": "sending Files/, apply, plugin instance edits"}
    if view.studio_candidate:
        return {"works": LOCAL + ". An instance edit goes to an open Studio that shows this place",
                "blocked": "sending Files/, apply"}
    return {"works": LOCAL, "blocked": "sending Files/, apply, instance edits, live_luau, save"}


_WORDS = {"matched": ("place", "universe", "nothing", "unknown"), "from": ("own_log", "launch", "possible_log"),
          "showing": ("place", "another_place", "no_place"), "by": ("plugin", "processes", "timeout"),
          "state": ("ready", "refreshing", "play", "restart_required", "offline")}
_NUMBERS = ("pid", "age_seconds", "heartbeat_age_seconds")
_SOURCES = {"own_log": "its own log", "launch": "how it was started", "possible_log": "a log that may be its own"}


def _told(row):
    if not isinstance(row, dict):
        return {}
    return {**{key: row[key] for key in _WORDS if isinstance(row.get(key), str) and row[key] in _WORDS[key]},
            **{key: row[key] for key in _NUMBERS if type(row.get(key)) in (int, float) and 0 <= row[key] < 1e10},
            **({"version": row["version"]} if re.fullmatch("[0-9.]{1,20}", str(row.get("version"))) else {})}


def waiting(observer):
    """Whether the observer stays outside until an open Studio leaves the place or can be told apart."""
    return (observer or {}).get("join_stage") == "waiting_studio" and observer.get("state") in JOINING


def join_check(observer):
    """Why the last join did not start or still waits, from the look at the open Studios in the observer's record:
    {code, reason, next, studio_check}. None when the record does not tell, as an older observer's never does."""
    seen = (observer or {}).get("studio_check")
    if (not isinstance(seen, dict) or seen.get("verdict") not in ("open", "unknown")
            or type(seen.get("at")) not in (int, float)):
        return None
    has_place = seen["verdict"] == "open"
    studios = [_told(row) for row in seen["studios"]] if isinstance(seen.get("studios"), list) else []
    studios.sort(key=lambda row: row.get("matched") not in (("place", "universe") if has_place else ("unknown",)))
    plugin, by = _told(seen.get("plugin")), _told(seen).get("by")
    row = studios[0] if studios else {}
    pid, age, showing = row.get("pid"), row.get("age_seconds"), row.get("showing")
    name = f"Studio PID {pid}" if pid else "An open Studio"
    what = "this place" if row.get("matched") != "universe" else "another place of this experience"
    if by == "plugin":
        pid = plugin.get("pid")
        code, why = "studio_owns_edit", (f"The Studio plugin of this place called in {plugin.get('heartbeat_age_seconds', '?')} s "
                                         "before the check")
        step = "Call status: work in that Studio if it still has the place, or call connect once after it left."
    elif has_place:
        code, source = "studio_may_have_place", _SOURCES.get(row.get("from"), "the open Studios")
        step = "Ask the user which session has the place. Use it if verified. Do not close that Studio to connect."
        if showing in ("no_place", "another_place") and row.get("matched") == "place":
            why = f"{name} had this place ({source}) and nothing proves that its session ended"
        else:
            why = f"{name} {'may have' if row.get('from') == 'possible_log' else 'has'} {what} ({source})"
    elif by == "timeout":
        code, why, step = "studio_unverified", "The open Studios could not be read in time", "Call connect once more."
    elif not pid:
        code, why = "studio_unverified", "The open Studios could not be listed, or one opened or closed during the check"
        step = "Call connect once more."
    elif showing == "no_place" and age is not None and age < 60:
        code, why = "studio_unverified", f"{name} started {age:g} s before the check and can still be opening a place"
        step = "Call connect once more in a minute."
    else:
        code, why = "studio_unverified", f"Nothing tells which place {name} has"
        step = "Leave Studio running. Check list_roblox_studios when it responds. Do not open another place to connect."
    if pid and bridge._observer_pid_absent(pid):
        step = "That Studio has closed since. Call connect once, when authorized."
    if waiting(observer):
        step = ("Nothing to do: it joins by itself once that Studio closes or shows another place, and Studio becomes the "
                "editor if its plugin connects. Local files, search, syntax and play_test on a saved copy work meanwhile.")
    check = {"by": by, "seconds_ago": round(max(0, time.time() - seen["at"])), "plugin": plugin, "studios": studios[:8]}
    return {"code": code, "reason": why, "next": step, "studio_check": {k: v for k, v in check.items() if v not in (None, {}, [])}}


def standing(ws, place, view, observer=None, *, paused=False):
    """Why this view has no Edit owner, as connect would say it now, or None when nothing is missing."""
    if view.ready:
        return {**view.lacks("outbound_paused"), **meanwhile(view)} if paused or view.paused else None
    seen = join_check(observer)
    if seen and len(view.identity) > 3 and (view.identity[3] or 0) > observer["studio_check"]["at"]:
        seen = None  # a session came after that look
    if view.vacant:
        return seen and {**seen, **meanwhile(view)}
    joining = read(ws, place, observer=observer, for_connect=True)
    if joining.vacant:
        lacks = seen or View(view.state, why="observer_exited").lacks()
    else:
        lacks = (view if joining.ready else joining).lacks()
        if seen and lacks["code"] == "observer_joining":  # it waits for an answer about the open Studios
            lacks = {**seen, "code": "observer_joining", "next": seen["next"] if waiting(observer) else lacks["next"]}
    return {**lacks, **meanwhile(view)}


def generation(row):
    # Read-only clients can encounter an index the bridge has not migrated yet.
    try:
        value = row["inventory_id"]
    except (IndexError, KeyError):
        return None
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) else None


def _session(ws, place, db, for_connect=False):
    if db is not None:
        if for_connect:
            # A fresh inventory can reconcile an uncertain delivery. Only the session must be retired.
            return db.execute("""SELECT s.*,
                EXISTS(SELECT 1 FROM retired_sessions r WHERE r.place=s.place AND r.session=s.session) AS retired,
                EXISTS(SELECT 1 FROM outbound_control WHERE scope IN ('',s.place) AND paused=1) AS outbound_paused
                FROM sessions s WHERE s.place=?""", (place,)).fetchone()
        return db.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
    path = ws.state / "index.sqlite3"
    if bridge.is_link(ws.state) or bridge.is_link(path):
        raise ValueError
    try:
        path.stat()
    except FileNotFoundError:
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as index:
        index.row_factory = sqlite3.Row
        return _session(ws, place, index, for_connect)


def _record_lacks(ws, place):
    return "observer_record_damaged" if bridge.observer_record_damaged(ws.state / f"tc-{place}.json") else "observer_record_invalid"


def _record(ws, place):
    """The observer's own record, or None when it is not one of this place."""
    try:
        found = bridge._observer_record(ws.state, place, ws.config["places"][place]["place_id"])
    except (FileNotFoundError, ValueError) as error:
        raise ValueError(_record_lacks(ws, place)) from error
    if found is None and _record_lacks(ws, place) == "observer_record_damaged":  # an empty file is no error there
        raise ValueError("observer_record_damaged")
    return found


def _stopping(ws, place):
    if (ws.state / f"tc-{place}.stop").exists():
        return "observer_stopping"
    return "bridge_stopping" if (ws.state / "supervisor.stop").exists() else ""


# The three checks below answer with the proof that is missing, a key of REASONS, or with "" once all of it is there.

def _doubt_unsettled(ws, place, observer, row):
    """After exit code 4 or 5, an open Studio that had the place or could not be identified. The next observer looks at
    the open Studios again before it joins, so what must be settled here is only the session before it."""
    from .bridge_recovery import HANDOFFS, UNIDENTIFIED, _terminal
    from .mcp import valid_process_record

    item = _record(ws, place)
    if not item or item[2] != observer or not valid_process_record(observer):
        return "observer_record_invalid"
    try:
        _terminal(observer, (HANDOFFS[0], UNIDENTIFIED))
    except ValueError:
        return "observer_exit_unproven"
    if observer.get("mode") not in ("edit", "read-only"):
        return "observer_record_invalid"
    if not (ws.state / f"tc-{place}.observer.lock").is_file():
        return "observer_lock_missing"
    if lacks := _stopping(ws, place):
        return lacks
    if not bridge._observer_gone(observer):
        return "observer_process_running"
    never_joined = observer["session"].endswith("-s0") and observer["epoch"] == 0
    if row is None:
        return "" if never_joined else "session_mismatch"
    if (not isinstance(row["session"], str) or not 1 <= len(row["session"]) <= 100
            or type(row["epoch"]) is not int or row["epoch"] < 0):
        return "session_invalid"
    if (not row["retired"] or row["protocol_version"] != 3 or row["mode"] != "Edit"
            or row["heartbeat"] != 0 or row["complete"]):
        return "session_not_retired"
    if not never_joined:
        return "" if (row["session"], row["epoch"]) == (observer["session"], observer["epoch"]) else "session_mismatch"
    # An attempt that never joined replaced the status file but left the prior generation in the index.
    if not row["last_snapshot"] <= observer["started"]:
        return "session_mismatch"
    if (row["session"].startswith("tc") or bridge.closed_after(ws.state, place, row["last_snapshot"])
            or bridge.Workspace._studio_gone(row)):
        return ""
    return "studio_exit_unproven"


def _studio_unproven(ws, place, row, terminal):
    """The plugin said goodbye and the exact process that ran it has exited. A goodbye alone is also a plugin
    reload, so without that proof the place may still be open."""
    if (row["session"].startswith("tc") or row["protocol_version"] != 3 or row["mode"] != "Edit"
            or row["heartbeat"] or row["complete"]):
        return "session_not_retired"
    if (ws.state / f"tc-{place}.json").exists():
        item = _record(ws, place)
        if not item:
            return "observer_record_invalid"
        if item[2]["state"] not in terminal:
            return "observer_running"
    return "" if bridge.Workspace._studio_gone(row) else "studio_exit_unproven"


def _exit_unproven(ws, place, row, record, terminal):
    """The observer of this very session ended without a goodbye, as when its process tree is killed. Its exact
    process must be gone, with no write or change of owner left open. Anything unproven still refuses."""
    from .bridge_recovery import operation_pending
    from .mcp import process_matches, valid_process_record

    if (record["state"], record.get("exit_reason"), record.get("exit_code")) != ("exited", "unrecorded", None):
        return "observer_exit_unproven" if record["state"] in terminal else "observer_exit_unrecorded"
    times = [record.get(key) for key in ("started", "updated", "exit_detected_at")]
    if (any(type(at) not in (int, float) for at in times)
            or not times[0] <= times[1] <= times[2] <= time.time()
            or record.get("mode") not in ("edit", "read-only") or not record.get("exe")
            or not valid_process_record(record)):
        return "observer_record_invalid"
    if row["protocol_version"] != 3 or row["mode"] != "Edit" or not row["heartbeat"] <= times[2]:
        return "session_mismatch"
    if not (ws.state / f"tc-{place}.observer.lock").is_file():
        return "observer_lock_missing"
    if lacks := _stopping(ws, place):
        return lacks
    if process_matches(record):
        return "observer_process_running"
    path = ws.state / "index.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as index:
        if operation_pending(index, place):
            return "pending_operation"
        return "handoff_pending" if index.execute("""SELECT 1 FROM studio_recovery
            WHERE place=? AND decision IS NULL AND expires>?""", (place, time.time())).fetchone() else ""


def _unsettled(ws, place, record):
    """Why an observer that holds its lock is not the live one that the caller saw."""
    if record["state"] != "live":
        return "observer_joining" if record["state"] in JOINING else "observer_lock_held"
    if record.get("bridge_error") == "script_path_collision":
        return "script_path_collision"
    if record.get("bridge_error") is not None:
        return "bridge_unreachable"
    updated = record.get("updated")
    if (type(updated) not in (int, float)
            or not 0 <= time.time() - updated < ws.config.get("heartbeat_timeout_seconds", 20)):
        return "observer_silent"
    if record.get("mode") not in ("edit", "read-only"):
        return "observer_record_invalid"
    return "observer_stopping" if (ws.state / f"tc-{place}.stop").exists() else "observer_changed"


def read(ws, place, *, db=None, observer=None, for_connect=False):
    """One indexed row and the matching lifetime lock. Never cache across a handoff."""
    from .observer_save import _held, _TERMINAL
    if not isinstance(getattr(ws, "state", None), Path):
        return View("unverified", why="state_unreadable")
    try:
        retry = for_connect and observer is not None and observer.get("exit_code") in (4, 5)
        row = _session(ws, place, db, for_connect)
        with PROBE:
            held = _held(ws.state / f"tc-{place}.observer.lock")
        if retry and not held and (row is None or not row["heartbeat"]):
            lacks = _doubt_unsettled(ws, place, observer, row)
            if not lacks:
                if row is None:
                    return View("idle")
                source = OBSERVER if row["session"].startswith("tc") else PLUGIN
                identity = (row["session"], row["epoch"], row["snapshot_id"], row["last_snapshot"],
                            generation(row), row["client_pid"], row["client_started"])
                return View("stopped", source, identity)
            # A Studio session that came after that observer needs its own proof, below.
            if (lacks != "session_mismatch" or row is None or row["session"].startswith("tc")
                    or not (row["last_snapshot"] or 0) > observer["started"]):
                return View("unverified", why=lacks)
        if row is None:
            state = (observer or {}).get("state")
            if state in JOINING:
                return View("recovering", why="observer_joining")
            if held:
                return View("recovering", why="observer_lock_held")
            if state == "live":
                return View("recovering", why="observer_exit_unrecorded")
            if state in ("handed-over-to-studio", "studio-open", "unknown"):
                return View("recovering", why=_record_lacks(ws, place) if state == "unknown" else "studio_has_place")
            if observer is None and (ws.state / f"tc-{place}.json").exists():
                record = _record(ws, place)
                if not record or record[2]["state"] not in _TERMINAL:
                    return View("unverified", why="observer_exit_unrecorded" if record else "observer_record_invalid")
            return View("idle")
        session, epoch = row["session"], row["epoch"]
        if not isinstance(session, str) or not 1 <= len(session) <= 100 or type(epoch) is not int or epoch < 0:
            return View("unverified", why="session_invalid")
        team = session.startswith("tc")
        source = OBSERVER if team else PLUGIN
        snapshot, at = row["snapshot_id"], row["last_snapshot"]
        inventory = generation(row)
        token = (session, epoch, snapshot, at, inventory)
        heartbeat = row["heartbeat"]

        def unready(state, why):
            return View(state, source, token, why=why)

        if not team and observer and observer.get("state") not in (*_TERMINAL, "not-started"):
            state = observer.get("state")
            return unready("recovering", _record_lacks(ws, place) if state == "unknown" else "observer_joining"
                           if state in JOINING else "observer_running")
        if not team and not held and bridge.closed_after(ws.state, place, at or heartbeat):
            if bridge.closed_after(ws.state, place, max(heartbeat or 0, at or 0)):
                return View("closed", source, token)
            return unready("refreshing", "inventory_incomplete")
        if row["unloaded"]:
            lacks = "observer_lock_held" if held else _studio_unproven(ws, place, row, _TERMINAL)
            if not lacks:
                return View("closed", source, token)
            pid = row["client_pid"] if lacks == "studio_exit_unproven" else None
            return View("recovering", source, token, why=lacks, detail=f"PID {pid}" if pid else "")
        if team or held or (ws.state / f"tc-{place}.json").exists():
            item = _record(ws, place)
            if not item:
                return unready("unverified", "observer_record_invalid")
            record = item[2]
            if team:
                if (session, epoch) != (record["session"], record["epoch"]):
                    joining = held and record["state"] in JOINING  # the index still has the session before this one
                    return unready("recovering", "observer_joining" if joining else "session_mismatch")
                if not held and record["state"] == "stopped" and not heartbeat:
                    return View("stopped", source, token)
                gone = "observer_exited"  # only connect asks for the rest of the proof
                if for_connect and not held:
                    gone = _exit_unproven(ws, place, row, record, _TERMINAL)
                    if not gone:
                        return View("stopped", source, token)
                updated = record.get("updated")
                if (not held or record["state"] != "live" or record.get("bridge_error") is not None
                        or type(updated) not in (int, float)
                        or not 0 <= time.time() - updated < ws.config.get("heartbeat_timeout_seconds", 20)
                        or record.get("mode") not in ("edit", "read-only")
                        or (ws.state / f"tc-{place}.stop").exists()
                        or observer is not None and any(observer.get(k) != record.get(k) for k in
                            ("pid", "started", "state", "session", "epoch", "mode", "api_port"))):
                    return unready("recovering", _unsettled(ws, place, record) if held else gone)
            elif held or record["state"] not in _TERMINAL:
                return unready("recovering", "observer_lock_held" if held else "observer_exit_unrecorded")
        now = time.time()
        if not heartbeat or not 0 <= now - heartbeat < ws.config.get("heartbeat_timeout_seconds", 20):
            return unready("offline", "observer_silent" if team else "studio_silent")
        if row["mode"] == "Play":
            return unready("play", "play")
        if row["mode"] != "Edit":
            return unready("unverified", "session_invalid")
        protocol = row["protocol_version"]
        if (not inventory or row["complete"] != 1 or not 0 < at <= now or row["plugin_transport_error"]
                or not isinstance(snapshot, str)
                or not ws.config.get("minimum_observer_protocol", 1) <= protocol <= 3
                or protocol == 3 and not snapshot
                or team and not re.fullmatch(re.escape(session) + r"-snap[1-9][0-9]{0,19}", snapshot)
                or not team and snapshot and snapshot.startswith("tc") and "-snap" in snapshot):
            lacks = "inventory_incomplete"
            if inventory and row["complete"] == 1 and 0 < at <= now:  # an index not migrated yet lacks the other columns
                if row["plugin_transport_error"]:
                    lacks = "plugin_transport_error"
                elif isinstance(snapshot, str) and protocol < ws.config.get("minimum_observer_protocol", 1):
                    lacks = "plugin_outdated"
            return unready("refreshing", lacks)
        offered = bridge.Workspace.session_capabilities(row) if not team and protocol == 3 else []
        instances = isinstance(offered, list) and "instances" in offered
        return View("ready", source, token, team and record["mode"] == "read-only",
                    instances=instances, instance_clone=instances and "instance_clone" in offered,
                    paused=for_connect and bool(row["outbound_paused"]))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as error:
        if str(error) in REASONS:  # the lock probe and the record name their refusal
            return View("unverified", why=str(error))
        busy = isinstance(error, sqlite3.OperationalError) and bridge.index_busy(error)
        return View("unverified", why="index_busy" if busy else "state_unreadable", detail=type(error).__name__)


def studio_route(ws, place, *, closing=False):
    view = read(ws, place)
    if (view.state != "idle" and not (view.ready and view.source == PLUGIN)
            and not (closing and view.state == "closed")):
        raise refusal(view, code="observer_owns_edit" if view.ready else None)
    # A save or close owns the lifecycle lock. An edit already in Studio or in the plugin
    # queue must finish first. New edits see the active transition at their own dispatch.
    from . import bridge_instances
    with bridge_instances.studio_edit(ws, place, ValueError, transition=True):
        return view
