"""One save on the observer's existing Edit connection. A receipt identifies a version only."""

from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
import http.client
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import subprocess
import time
import uuid

from . import binaries, bridge, bridge_ports, edit_owner, installation, studio_lifecycle
from .config import MAX_PLACE_ID, read_config


VIA = "team-create"
STUDIO = "studio-mcp"
_TERMINAL = ("studio-open", "stopped", "handed-over-to-studio", "exited")
_UPDATE = "Update StudioWorkflow and its studioworkflow-tc binary together. Coordinate a restart with the session owner."
_INSPECT = "Inspect status, sync and history. No automatic retry, disconnect or switch to Studio."
_UNKNOWN = ("A save may have occurred. Do not resend or close. studio action=resolve_save reads the saved versions "
            "and settles it.")
SETTLE = "Do not save again or close. studio action=resolve_save reads the saved versions and settles it."
EDITS_WAIT = "A save of this place has no receipt, so edits wait: they would hide which version it made."
_TELL = ("The observer still holds an earlier save, so nothing was sent. studio action=resolve_save tells it how that one "
         "ended and saves nothing.")
RESUME = ("With the user's permission pause_sync paused=false confirm=true resumes it and sends the saved files: with "
          "place a pause of this place, without place one of every place.")
_ACTIONS = {
    "observer_update_required": _UPDATE,
    "unsupported_notes": "Team Create save does not accept notes. Nothing was sent. Ask once more without notes.",
    "save_state_busy": _TELL,
    "prior_save_uncertain": _TELL,
    "file_held": "Nothing was sent: a hold keeps a file of this place. status without mode lists it in held.",
    "sync_paused": "Nothing was sent: the sync of this place is paused, and status says why. " + RESUME,
    "sync_pending": "Inspect status and verify_sync. Even with no changes, the observer can still be waiting for sync.",
    "previous_save_unconfirmed": _UNKNOWN,
}
_OBSERVER_SYNC = {
    "heartbeat_not_ready": "Wait for the observer to complete a clean heartbeat.",
    "bridge_pending": "The bridge still has pending writes. Check status and wait_synced.",
    "bridge_operations": "The bridge has operations in progress. Check status and verify_sync.",
    "sync_issues": "Inspect sync_issues in status and resolve blocked changes.",
    "package_exports": "Wait for pending package exports to finish.",
    "unscanned_version": "Wait for the observer to scan the latest document version.",
    "bridge_events": "Wait for the observer to process queued bridge events.",
    "unsynced": "Team Create still has unsynced changes. Check status and verify_sync.",
    "degraded": "The Team Create session is degraded. Inspect status mode=health.",
    "lacking": "The Team Create session still lacks data. Inspect status mode=health.",
    "unconfirmed": "A Team Create edit awaits confirmation. Do not resend the edit.",
    "draft_unsubmitted": "Review unsubmitted Team Create drafts.",
    "client_events": "Wait for the Team Create client to process queued events.",
    "draft_conflict": "Review the conflicting Team Create drafts with the session owner.",
    "draft_awaiting_echo": "Wait for Team Create to acknowledge a draft. Do not resend it.",
}
_SYNC = {
    **_OBSERVER_SYNC,
    "operation_queued": "A bridge write is queued. Check status and wait_synced.",
    "operation_unconfirmed": "A bridge write still needs confirmation. Check history and verify_sync. Do not resend it.",
    "inventory_pending": "Wait for a complete, current inventory in status.",
    "mirror_unbound": "The mirror lacks a script base or identity. Inspect status and changes.",
    "mirror_invalid": "Check the mirror for links, invalid files or a script count that differs from status.",
    "mirror_changes": "Inspect changes and verify_sync. Local files differ from the place.",
    "mirror_changed": "The mirror changed during save checks. Inspect changes and verify_sync.",
}
_RETRYABLE = ("too_soon", "sync_pending", "observer_busy", "saved_versions_older")
_LATER = ("Ask again after Team Create saved the place once more by itself, which follows an edit, or after the user saved "
          "it in Studio. Edits are sent again until then.")
_UNRESOLVED = {
    "too_soon": "It can still land. Ask again three minutes after the request.",
    "sync_pending": "The scripts that the place has now were not compared, and only they can prove more: connect, wait "
                    "for a complete inventory, then ask again.",
    "observer_busy": "The observer still waits for Team Create or reconnects. Ask again in a minute.",
    "request_time_unknown": "No version is surely newer than the request, whose time no record tells. " + _LATER,
    "version_time_uncertain": "The newest version is so close to the request that the clocks do not tell which came first. "
                              + _LATER,
    "saved_scripts_differ": "There are versions after the request, but none holds the scripts of the request or of the "
                            "place now, so nothing proves what became of it. " + _LATER,
    "saved_versions_older": "Roblox listed fewer versions than it already named here, so the list proves nothing. Ask again "
                            "in a minute.",
    "saved_versions_refused": "The account of Roblox Studio on this computer cannot list the versions of this place.",
    "observer_update_required": "The reader of saved versions is missing or older: update binaries_only=true replaces it.",
    "studio_account_unavailable": "Reading saved versions takes the account of a Roblox Studio signed in on this computer, "
                                  "and no Open Cloud key. Sign in to Studio, then ask again.",
}
HELD_SHOWN = 20
PENDING_SHOWN = 5
_MAX_REPLY = 8192
_QUEUE_SECONDS = 1.5
_FRESH_SECONDS = 5  # The observer and its heartbeat report every second.
_RESPONSE_SECONDS = 45  # Observer operation and HTTP limits are 35 s and 41 s from TCP accept.
_LANDED_SECONDS = 180  # The engine itself waits 120 s for Team Create to answer a save.
_READ_SECONDS = 240
LIST_SECONDS = 40  # A client gives up on a call after a minute.
_MOST_READ = 3
_RESTARTED_SECONDS = 60
_SETTLE_SECONDS = 10
_RESTART = (" The running observer still refuses to save. Ask again, which repeats the message to it, or disconnect and "
            "connect.")
_BUSY = ("bridge_busy", "expired", "queue_full")  # An observer in the middle of something else says these too.
# Only the pre-dispatch refusals in tc/src/api.rs and tc/src/save.rs can release the save barrier.
_BLOCKED_CODES = {
    *_BUSY, "timeout", "session_unavailable", "sync_pending", "bridge_not_ready", "preflight_changed",
    "save_state_busy", "client_refused", "prior_save_uncertain", "partial_edit", "request_limit", "replay",
    "save_busy", "session_lost", "bridge_unavailable",
}


def observer_port(status, bridge_port=None):
    port = status.get("api_port")
    return port if (status.get("state") == "live" and type(port) is int
                    and 1 <= port <= 65535 and port != bridge_port) else None


def headers(key):
    return {"X-Studio-Workflow-Key": key, "Content-Type": "application/json"}


def _answer(place, state, code=None, version=None, held=(), sync=None, pending=()):
    saved = state == "saved"
    result = dict(place=place, via=VIA, state=state, ok=saved, receipt_confirmed=saved,
                  retryable=False, safe_to_close=False, instance_edits_verified=False)
    if saved:
        result.update(version=version, next=(
            "Use studio action=saved with this version and paths or targets to check content. "
            "With permission to use the Studio account, compare all scripts with "
            f"studio-saved --all-scripts --studio-auth --place {place} --version {version}."))
    else:
        result.update(code=code, action=_UNKNOWN if state == "unconfirmed" else _ACTIONS.get(code, _INSPECT))
        if sync:
            hint = _SYNC[sync["reason"]]
            if state == "blocked":
                hint = "No save was sent to Team Create. " + hint
            else:
                hint = ("The save was sent to Team Create. " if sync["dispatch"] == "sent"
                        else "Save dispatch is unknown. ") + _UNKNOWN + " " + hint
            result.update(action=hint, sync=sync, **({"pending": pending} if pending and state == "blocked" else {}))
        elif state == "blocked" and code == "sync_pending":
            result["action"] = "No save was sent to Team Create. " + result["action"]
        elif held:
            result.update(action=_release(place, held), held=held)
    return result


def _valid_sync(data, reasons):
    sync = data.get("sync")
    if (data.get("code") != "sync_pending" or not isinstance(sync, dict)
            or sync.keys() not in ({"reason", "dispatch"}, {"reason", "dispatch", "count"})
            or not isinstance(sync["reason"], str) or sync["reason"] not in reasons
            or "count" in sync and (type(sync["count"]) is not int or not 0 < sync["count"] < 2**64)):
        return False
    return (data.get("state") == "blocked" and sync["dispatch"] == "not_sent"
            or data.get("state") == "unconfirmed" and sync["dispatch"] in ("sent", "unknown"))


def sync_fields(receipt):
    if receipt.get("via") == VIA and _valid_sync(receipt, _SYNC):
        pending = _named(receipt.get("pending"))
        return {"sync": receipt["sync"], **({"pending": pending} if pending else {})}
    return {}


def pending_work(db, place, *, packages=True):
    """[(kind, path or None)] of what this place still waits for, a few of them. `packages` counts the files of packages,
    which the bridge never sends."""
    return db.execute("""
        SELECT CASE WHEN state='queued' THEN 'operation_queued' ELSE 'operation_unconfirmed' END, path
        FROM operations WHERE place=?1 AND
            (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed IS NOT 1))
        UNION ALL SELECT 'bridge_pending', path FROM autosync WHERE place=?1 AND state NOT IN ('synced',?2)
        UNION ALL SELECT 'inventory_pending', NULL WHERE EXISTS (SELECT 1 FROM staging WHERE place=?1)
        UNION ALL SELECT 'mirror_unbound', path FROM scripts s WHERE s.place=?1 AND (
            NOT EXISTS (SELECT 1 FROM file_bases b WHERE b.place=s.place AND b.path=s.path)
            OR NOT EXISTS (SELECT 1 FROM file_identities i WHERE i.place=s.place AND i.path=s.path))
        UNION ALL SELECT 'inventory_pending', NULL WHERE EXISTS (SELECT 1 FROM chunks WHERE place=?1) LIMIT ?3""",
                      (place, "" if packages else "package", PENDING_SHOWN)).fetchall()


def shown(rows):
    return [{"path": path, "kind": kind} for kind, path in rows if path]


def _named(pending):
    """The pending files of an answer that came as JSON, or none."""
    good = isinstance(pending, list) and len(pending) <= PENDING_SHOWN and all(
        isinstance(row, dict) and row.keys() == {"path", "kind"} and isinstance(row["path"], str)
        and isinstance(row["kind"], str) and re.fullmatch("[a-z_]{1,40}", row["kind"]) for row in pending)
    return pending if good else ()


def holds(db, place, limit=HELD_SHOWN):
    """The files that a hold keeps here, the oldest first. Nothing records who took one."""
    now = time.time()
    return [{"path": path, "held_seconds": max(0, round(now - created))} for path, created in db.execute(
        "SELECT path,created FROM leases WHERE place=? ORDER BY created,path LIMIT ?", (place, limit))]


def held_files(ws, place, limit=HELD_SHOWN):
    """The same for an answer that can do without it: [] when the index cannot be read now. -1 is no limit."""
    state = getattr(ws, "state", None)
    if not isinstance(state, Path) or bridge.is_link(state) or bridge.is_link(state / "index.sqlite3"):
        return []
    try:
        with closing(sqlite3.connect((state / "index.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            return holds(db, place, limit)
    except (sqlite3.Error, OSError, ValueError):
        return []


def _release(place, held):
    names = ", ".join(row["path"] for row in held[:3]) + (" and more, listed in held" if len(held) > 3 else "")
    return (f"Nothing was sent: a hold keeps {names}. hold action=release path=\"{held[0]['path']}\" place=\"{place}\" ends "
            "one of your own, and an edit that it kept here is then sent. After that ask for the save again. The hold of "
            "another agent can still be in use: held_seconds is its age, and the user decides.")


def _listed(held):
    """The held files of an answer that came as JSON, or none."""
    good = isinstance(held, list) and len(held) <= HELD_SHOWN and all(
        isinstance(row, dict) and row.keys() == {"path", "held_seconds"} and isinstance(row["path"], str)
        and type(row["held_seconds"]) is int for row in held)
    return held if good else ()


def previous_unconfirmed(place, via=None):
    return {**_answer(place, "blocked", "previous_save_unconfirmed"), "via": via or VIA}


def confirmed(result, place):
    return (isinstance(result, dict) and result.get("via") == VIA and result.get("place") == place
            and result.get("state") == "saved" and result.get("instance_edits_verified") is False
            and result.get("receipt_confirmed") is True and result.get("ok") is True
            and result.get("retryable") is False and result.get("safe_to_close") is False
            and result.get("read_only", False) is False
            and type(result.get("version")) is int and 0 < result["version"] < 2**64
            and not result.keys() & {"proof", "code", "error", "sync", "held", "pending"})


def answer(place, result):
    if confirmed(result, place):
        return _answer(place, "saved", version=result["version"])
    if (isinstance(result, dict) and result.get("via") == VIA and result.get("place") == place
            and result.get("state") in ("failed", "blocked", "unconfirmed")
            and result.get("receipt_confirmed") is False and result.get("ok") is False
            and result.get("retryable") is False and result.get("safe_to_close") is False
            and "version" not in result and isinstance(result.get("code"), str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", result["code"])):
        if "sync" in result and (not _valid_sync(result, _SYNC) or "held" in result):
            return _answer(place, "unconfirmed", "invalid_save_receipt")
        return _answer(place, result["state"], result["code"], held=_listed(result.get("held")), sync=result.get("sync"),
                       pending=_named(result.get("pending")))
    return _answer(place, "unconfirmed", "invalid_save_receipt")


def _unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def _ticket_reply(response, expected):
    if (response.status != 200 or response.getheader("Transfer-Encoding") is not None
            or response.getheader("Content-Encoding") is not None
            or response.getheader("Content-Type", "").split(";")[0].strip().lower() != "application/json"
            or not re.fullmatch(r"[1-9][0-9]{0,3}", response.getheader("Content-Length", ""))
            or not 0 < int(response.getheader("Content-Length")) <= _MAX_REPLY):
        raise ValueError
    size = int(response.getheader("Content-Length"))
    raw = response.read(size)
    if len(raw) != size:
        raise ValueError
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(data, dict) or data.get("via") != VIA or data.get("retryable") is not False
            or any(type(data.get(k)) is not type(v) or data[k] != v for k, v in expected.items())):
        raise ValueError
    return data, expected.keys() | {"state", "via", "receipt_confirmed", "retryable"}


def _receipt(place, response, expected, *, sync_details=False):
    data, common = _ticket_reply(response, expected)
    state = data.get("state")
    if (state == "saved" and data.keys() == common | {"version"} and data["receipt_confirmed"] is True
            and type(data["version"]) is int and 0 < data["version"] < 2**64):
        return _answer(place, state, version=data["version"])
    if "sync" in data:
        if not sync_details or not _valid_sync(data, _OBSERVER_SYNC):
            raise ValueError
        common.add("sync")
    if (state in ("blocked", "failed", "unconfirmed") and data.keys() == common | {"code"}
            and data["receipt_confirmed"] is False and isinstance(data["code"], str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", data["code"])):
        if ((state == "failed" and data["code"] != "save_refused")
                or (state == "blocked" and data["code"] not in _BLOCKED_CODES)):
            raise ValueError
        return _answer(place, state, data["code"], sync=data.get("sync"))
    raise ValueError


class _Blocked(ValueError):
    def __init__(self, code, held=(), *, reason=None, **fields):
        super().__init__(code)
        self.held = held
        self.fields = fields
        self.sync = {"reason": reason, "dispatch": "not_sent"} if reason else None


def _held(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if bridge.is_link(path) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _Blocked("observer_lock_invalid")
    with path.open("r+b") as stream:
        try:
            bridge.lock_file(stream, blocking=False)
        except BlockingIOError:
            return True
    return False


def _owner(ws, place, operation):
    """None permits the existing Studio route. A broken observer record never does."""
    place_id = ws.config["places"][place]["place_id"]
    if type(place_id) is not int or not 0 < place_id <= MAX_PLACE_ID:
        raise _Blocked("invalid_place")
    if bridge.is_link(ws.database):
        raise _Blocked("index_unavailable")
    with ws.connect() as db:
        row = db.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
    session = (row["session"], row["epoch"]) if row else None
    generation = edit_owner.generation(row) if row else None
    if ((row and not generation) or session != getattr(operation, "change_session", session)
            or generation != getattr(operation, "edit_generation", generation)):
        raise _Blocked("session_changed")
    operation.edit_generation = generation
    team = row and row["session"].startswith("tc")
    try:
        found = bridge._observer_record(ws.state, place, place_id)
    except FileNotFoundError:
        found = ()
    if found is None:
        raise _Blocked("observer_invalid")
    locked = _held(ws.state / f"tc-{place}.observer.lock")
    if not found or found[2]["state"] in _TERMINAL:
        if team or locked or (not row and (found or (ws.state / f"tc-{place}.users").exists())):
            raise _Blocked("observer_offline")
        return None
    record = found[2]
    if record["state"] != "live" or record.get("mode") != "edit":
        raise _Blocked("observer_not_edit")
    if record.get("save_version") is not True:
        raise _Blocked("observer_update_required")
    if not locked or not team or (record["session"], record["epoch"]) != session:
        raise _Blocked("session_changed")
    return record


@dataclass(frozen=True)
class _Identity:
    pid: int
    started: float
    created: float
    port: int
    session: str
    epoch: int
    snapshot: str
    snapshot_at: float
    operations: tuple
    generation: str = field(repr=False)
    revision: int


def _process_birth(record, port, process_started):
    created = process_started(record, port)
    if (type(created) not in (int, float) or not 0 < created <= record["started"] <= record["updated"]
            or ("process_started" in record and (type(record["process_started"]) not in (int, float)
                                                 or record["process_started"] != created))):
        raise _Blocked("observer_process_changed")
    return created


def _inspect(ws, place, record, process_started):
    port = observer_port(record, ws.config["port"])
    if (not port or record.get("bridge_error") is not None or record.get("sync_issues") != []
            or record.get("last_error") is not None or (ws.state / f"tc-{place}.stop").exists()
            or type(record.get("updated")) not in (int, float) or not 0 <= time.time() - record["updated"] < _FRESH_SECONDS
            or read_config(ws.root) != ws.config):
        raise _Blocked("observer_not_ready")
    created = _process_birth(record, port, process_started)
    with ws.connect() as db:
        db.execute("BEGIN")
        current = ws.require_ready(db, place)
        generation = edit_owner.generation(current)
        if (not generation or current["protocol_version"] != 3 or current["unloaded"] or current["complete"] != 1
                or current["session"] != record["session"] or current["epoch"] != record["epoch"]
                or not re.fullmatch(re.escape(record["session"]) + r"-snap[1-9][0-9]{0,19}", current["snapshot_id"])
                or not 0 < current["last_snapshot"] <= current["heartbeat"]
                or not 0 <= time.time() - current["heartbeat"] < _FRESH_SECONDS):
            raise _Blocked("session_changed")
        if ws.outbound_pause(db, place)["paused"]:
            raise _Blocked("sync_paused")
        if held := holds(db, place):
            raise _Blocked("file_held", held)
        if issues := ws._sync_issues(db, place, limit=1):
            raise _Blocked("sync_pending", reason="sync_issues", pending=shown([("sync_issue", issues[0]["path"])]))
        if pending := pending_work(db, place):
            raise _Blocked("sync_pending", reason=pending[0][0], pending=shown(pending))
        # Incremental changes do not replace the session or its snapshot ID.
        revision = db.execute("SELECT version FROM inventory_versions WHERE place=?", (place,)).fetchone()
        if not revision or type(revision[0]) is not int or "beat" in bridge._list_growth(current):
            raise _Blocked("sync_pending", reason="inventory_pending")
        ops = db.execute("SELECT max(rowid),max(completed_at) FROM operations WHERE place=?", (place,)).fetchone()
        return _Identity(record["pid"], record["started"], created, port, current["session"], current["epoch"],
                         current["snapshot_id"], current["last_snapshot"], tuple(ops), generation, revision[0])


def _mirror_stamp(ws, place, count, calls, queue_deadline=None):
    """Catch edits during the content scan and connect without rereading sources on the observer queue."""
    root = ws.root / "studio" / place / "Files"
    for folder in (root.parent.parent, root.parent, root):
        if bridge.is_link(folder):
            raise _Blocked("sync_pending", reason="mirror_invalid")
    try:
        root.lstat()
    except FileNotFoundError:
        if count:
            raise _Blocked("sync_pending", reason="mirror_invalid") from None
        return {}
    stamps = {}
    folders = [root]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                if calls and calls.gave_up():
                    raise _Blocked("cancelled")
                if queue_deadline is not None and time.monotonic() >= queue_deadline:
                    raise _Blocked("queue_expired")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise _Blocked("sync_pending", reason="mirror_invalid")
                if stat.S_ISDIR(info.st_mode):
                    folders.append(entry.path)
                elif entry.name.casefold().endswith(".luau"):
                    if (len(stamps) >= count or not entry.name.endswith(".luau") or not stat.S_ISREG(info.st_mode)
                            or info.st_size > bridge.MAX_RECORD_BYTES):
                        raise _Blocked("sync_pending", reason="mirror_invalid")
                    stamps[entry.path] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if len(stamps) != count:
        raise _Blocked("sync_pending", reason="mirror_invalid")
    return stamps


def _bridge_ready(ws, place, identity, *, before_save=False):
    health, _ = installation.probe_bridge(ws, 2, connect_timeout=0.3)
    info = ((health or {}).get("status") or {}).get(place) or {}
    age = info.get("heartbeat_age_seconds")
    owner = dict(place_id=ws.config["places"][place]["place_id"], session=identity.session, epoch=identity.epoch,
                 inventory_id=identity.generation, mode="Edit")
    if (not health or health.get("ok") is not True or info.get("state") != "ready" or info.get("place") != place
            or any(k in info and (type(info[k]) is not type(v) or info[k] != v) for k, v in owner.items())
            or "plugin_version" in info or "updating" in info or info.get("last_full_snapshot") != identity.snapshot_at
            or info.get("bridge_error") is not None or info.get("last_error") is not None
            or type(age) not in (float, int) or not 0 <= age < _FRESH_SECONDS
            or type(info.get("protocol_version")) is not int or info["protocol_version"] != 3
            or type(info.get("scripts")) is not int or info["scripts"] < 0
            or info.get("outbound_paused") is not False or info.get("restart_required") is not False
            or not isinstance(info.get("sync_issues"), list) or type(info.get("sync_pending")) is not int
            or info["sync_pending"] < 0):
        raise _Blocked("bridge_not_ready")
    if info["sync_issues"] or info["sync_pending"]:
        if before_save:
            raise _Blocked("sync_pending", reason="sync_issues" if info["sync_issues"] else "bridge_pending")
        raise _Blocked("bridge_not_ready")
    return info["scripts"]


def _interrupt(sock):
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _bind_studio(ws, place, operation):
    current = edit_owner.studio_route(ws, place)
    generation = current.identity[-1] if current.identity else None
    if generation != operation.edit_generation or current != getattr(operation, "studio_view", current):
        raise _Blocked("session_changed")
    operation.studio_view = current


def require_studio_route(ws, place):
    with studio_lifecycle.operation(ws, place, "save") as operation:
        if studio_lifecycle.blocks_studio_save(operation.data):
            raise _Blocked("previous_save_unconfirmed")
        if _owner(ws, place, operation) is not None:
            raise _Blocked("session_changed")
        _bind_studio(ws, place, operation)
        if hasattr(operation, "check_batch"):
            operation.check_batch()


def try_save(ws, place, notes, progress, process_started, calls):
    """Resolve once, before any Studio discovery. Never retry or fall through after selection."""
    attempted = False
    try:
        with studio_lifecycle.operation(ws, place, "save") as operation:
            if operation.data.get("unconfirmed_receipt"):
                return previous_unconfirmed(place, operation.data.get("receipt_via"))
            if getattr(operation.owner, "config", ws.config) != ws.config:
                raise _Blocked("workspace_changed")
            record = _owner(ws, place, operation)
            if record is None:
                _bind_studio(ws, place, operation)
                return None
            if notes not in (None, ""):
                raise _Blocked("unsupported_notes")
            if calls and calls.gave_up():
                raise _Blocked("cancelled")
            progress.update("checking_observer")
            identity = _inspect(ws, place, record, process_started)
            if identity.generation != operation.edit_generation:
                raise _Blocked("session_changed")
            count = _bridge_ready(ws, place, identity, before_save=True)
            if calls and calls.gave_up():
                raise _Blocked("cancelled")
            mirror = _mirror_stamp(ws, place, count, calls)
            with ws.path_batch():
                changes = ws.changes(place)
            if changes["inventory"]["state"] != "current":
                raise _Blocked("sync_pending", reason="inventory_pending")
            if changes["changes"]:
                raise _Blocked("sync_pending", reason="mirror_changes", pending=shown(
                    ("local_change", change["path"]) for change in changes["changes"][:PENDING_SHOWN]))
            with ws.connect() as db:
                scripts = _digest(_scripts(db, place))

            def verify():
                if hasattr(operation, "check_batch"):
                    operation.check_batch()
                current = _owner(ws, place, operation)
                latest = _inspect(ws, place, current, process_started) if current else None
                if latest and latest.revision != identity.revision:
                    raise _Blocked("sync_pending", reason="inventory_pending")
                if latest != identity:
                    raise _Blocked("session_changed")
                operation.verify_record()
                if calls and calls.gave_up():
                    raise _Blocked("cancelled")

            expected = dict(place_id=ws.config["places"][place]["place_id"], session=identity.session,
                            epoch=identity.epoch, request_id=uuid.uuid4().hex)
            details = record.get("sync_details") is True
            body = json.dumps({"op": "save_version", **expected, **({"sync_details": True} if details else {})}).encode()
            previous = known_version(ws, place)
            asked = time.time()
            operation.update("saving", via=VIA, scripts=scripts)
            progress.update("saving", via=VIA)
            with closing(http.client.HTTPConnection("127.0.0.1", identity.port, timeout=0.5)) as connection:
                connection.auto_open = False
                connection.set_debuglevel(0)
                started = time.monotonic()
                queue_deadline = started + _QUEUE_SECONDS
                deadline = started + _RESPONSE_SECONDS
                connection.connect()
                sock = connection.sock
                if calls:
                    calls.on_give_up(lambda: _interrupt(sock))
                try:
                    auth = headers(bridge_ports.health_key(ws.state))
                    if _mirror_stamp(ws, place, count, calls, queue_deadline) != mirror:
                        raise _Blocked("sync_pending", reason="mirror_changed")
                    del mirror
                    verify()
                    connection.response_class = lambda s, **kw: installation._health_response(s, deadline, **kw)
                    if sock is None or connection.sock is not sock:
                        raise _Blocked("observer_unavailable")
                    remaining = queue_deadline - time.monotonic()
                    if remaining <= 0:
                        raise _Blocked("queue_expired")
                    sock.settimeout(remaining)
                    attempted = True
                    connection.request("POST", "/", body, auth)
                    sock.settimeout(installation._remaining(deadline))
                    with closing(connection.getresponse()) as response:
                        result = _receipt(place, response, expected, sync_details=details)
                    installation._remaining(deadline)
                    if result["state"] == "saved" and previous and result["version"] <= previous["version"]:
                        raise _Blocked("stale_save_receipt")
                finally:
                    if calls:
                        calls.on_give_up(lambda: None)
            until = min(time.monotonic() + _SETTLE_SECONDS, deadline)
            while True:
                try:
                    if _bridge_ready(ws, place, identity) != count:
                        raise _Blocked("sync_pending", reason="inventory_pending")
                    verify()
                    if result["state"] == "saved":
                        remember_version(ws, place, result["version"], asked)
                    return result
                except _Blocked as error:
                    # Team Create confirmed the version. A session that is only late to report can still prove itself.
                    if (result["state"] != "saved" or time.monotonic() >= until
                            or str(error) not in ("bridge_not_ready", "observer_not_ready", "session_changed")):
                        raise
                time.sleep(0.25)
    except _Blocked as error:
        if not attempted:
            return _answer(place, "blocked", str(error), held=error.held, sync=error.sync,
                           pending=error.fields.get("pending", ()))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, OverflowError, http.client.HTTPException,
            sqlite3.Error):
        if not attempted:
            return _answer(place, "blocked", "observer_unavailable")
    return _answer(place, "unconfirmed", "save_unconfirmed")


def _ask_versions(ws, place, *options, timeout=None):
    """The observer binary reads with the Studio account that joins the place, and saves nothing."""
    command = [str(binaries.cargo_binary("studioworkflow-tc")), "--root", str(ws.root), "--place", place, "--read-saved", *options]
    run = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=timeout or _READ_SECONDS, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not run.stdout.strip():
        raise _Blocked("observer_update_required")  # An older binary does not know the option.
    data = json.loads(run.stdout.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError
    if run.returncode or "error" in data:
        code = data.get("error")
        raise _Blocked(code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,63}", code) else "saved_version_unreadable")
    if type(data.get("place_id")) is not int or data["place_id"] != ws.config["places"][place]["place_id"]:
        raise ValueError
    return data


@dataclass(frozen=True)
class _Version:
    number: int
    earliest: float  # on the clock of this computer
    latest: float


def _saved_versions(ws, place, since, timeout=None):
    """The saved versions, newest first, back to one from before `since`. Roblox stamps them with its own clock, and its Date header drops the
    fraction of the second, so each time is known between two limits."""
    # Far enough for a clock that is some minutes wrong.
    data = _ask_versions(ws, place, "--back-to", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(max(0, since - 900))),
                         timeout=timeout)
    limits = []
    for before, date, after in data["clock"]:
        if (type(before) not in (int, float) or type(after) not in (int, float)
                or not 0 < before <= after < 1e11 or not isinstance(date, str)):
            raise ValueError
        at = parsedate_to_datetime(date)
        if at.utcoffset() is None:
            raise ValueError
        second = at.timestamp()
        limits.append((second - after, second + 1 - before))
    behind, ahead = max(low for low, _ in limits), min(high for _, high in limits)
    if behind > ahead:  # This clock was set between two questions.
        behind, ahead = limits[-1]
    by_number = {}
    for row in data["versions"]:
        number, created = row["version"], datetime.fromisoformat(row["created"])
        if type(number) is not int or not 0 < number < 2**64 or created.utcoffset() is None:
            raise ValueError
        stamp = created.timestamp()
        # Saved version pages can overlap. They must agree on when a version was created.
        if by_number.setdefault(number, stamp) != stamp:
            raise ValueError
    found = [_Version(number, stamp - ahead, stamp - behind) for number, stamp in sorted(by_number.items(), reverse=True)]
    if not found or any(new.earliest < old.earliest for new, old in zip(found, found[1:])):
        raise ValueError
    if (known := known_version(ws, place)) and found[0].number < known["version"]:
        raise _Blocked("saved_versions_older", newest_version=known["version"])
    remember_version(ws, place, found[0].number, found[0].earliest)
    return found


def _known_file(ws, place):
    return Path(ws.root) / ".studio-workflow" / f"saved-{place}.json"


def known_version(ws, place):
    """The newest saved version that Roblox named to this workspace, or None. A newer one can exist."""
    try:
        data = json.loads(_known_file(ws, place).read_text(encoding="utf-8"), object_pairs_hook=_unique)
        if (type(data["place_id"]) is int and data["place_id"] == ws.config["places"][place]["place_id"]
                and type(data["version"]) is int and 0 < data["version"] < 2**64
                and all(type(data[key]) in (int, float) and 0 < data[key] < 1e11 for key in ("saved_at", "seen_at"))):
            return data
    except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
        pass
    return None


def remember_version(ws, place, version, saved_at):
    """`saved_at` is never later than the save."""
    known = known_version(ws, place)
    if known and version < known["version"]:
        return
    try:
        file = _known_file(ws, place)
        if file.parent.is_dir():
            bridge.atomic_write(file, json.dumps(dict(place_id=ws.config["places"][place]["place_id"], version=version,
                                                      saved_at=saved_at, seen_at=time.time())), durable=False)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        pass


def tell_known(error, ws, place):
    """The same error, with the last version known here when Roblox did not name one."""
    if known := known_version(ws, place):
        saved, seen = (max(0, round(time.time() - known[key])) for key in ("saved_at", "seen_at"))
        error.args = (f"{str(error).rstrip('.')}. Last known: version {known['version']}, saved {saved} s ago and read "
                      f"{seen} s ago. That is not a proof: a newer one can exist.",)
        error.details = {**(getattr(error, "details", None) or {}), "last_known": {
            "version": known["version"], "saved_seconds_ago": saved, "read_seconds_ago": seen}}
    return error


@contextmanager
def _without_key():
    """An error of the reader names what it lacks and the other way to read."""
    try:
        yield
        return
    except _Blocked as error:
        code = str(error)
        why = _UNRESOLVED.get(code, "Ask again.")
    except subprocess.TimeoutExpired as error:
        code, why = "saved_version_timeout", f"It did not answer in {error.timeout:g} s. Ask again."
    except RuntimeError as error:  # not installed, or a copy that fails its verification
        code, why = "reader_unavailable", str(error)
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError, subprocess.SubprocessError):
        code, why = "saved_version_unreadable", "Ask again."
    error = RuntimeError("This workspace has no package_api_key_file, so saved versions are read with the account of Roblox "
                         f"Studio, and that failed ({code}). {why}")
    error.details = {"code": code, "action": "Correct that, or set an Open Cloud key with init --package-key-file PATH."}
    raise error


def newest_saved(ws, place, timeout=LIST_SECONDS):
    with _without_key():
        return _saved_versions(ws, place, time.time(), timeout)[0]


def saved_hashes(ws, place, version):
    with _without_key():
        return _scripts_of(ws, place, version)


def _scripts_of(ws, place, version):
    data = _ask_versions(ws, place, "--version", str(version))
    scripts = data["scripts"]
    if type(data.get("version")) is not int or data["version"] != version or not isinstance(scripts, dict):
        raise ValueError
    seen = set()
    for path, sha in scripts.items():
        key = bridge.path_collision_key(bridge.safe_relative(path))
        if key in seen or not path.endswith(".luau") or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError
        seen.add(key)
    return scripts


def _digest(scripts):
    return bridge.digest(json.dumps(sorted(scripts.items())))


def _inventory(ws, place):
    """The scripts of the place now, or None when no complete and settled inventory tells."""
    with ws.connect() as db:
        return _place_scripts(db, ws.config, place)


def _place_scripts(db, config, place):
    db.execute("BEGIN")
    session = db.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
    # An observer that was killed leaves a complete inventory of the past.
    if (not session or session["complete"] != 1 or session["mode"] != "Edit" or session["unloaded"]
            or session["plugin_transport_error"] or not edit_owner.generation(session)
            or not 0 < session["last_snapshot"] <= session["heartbeat"]
            or not 0 <= time.time() - session["heartbeat"] < config["heartbeat_timeout_seconds"]
            or "beat" in bridge._list_growth(session)):
        return None
    if db.execute("""SELECT 1 FROM operations WHERE place=?1 AND
            (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed IS NOT 1))
            UNION ALL SELECT 1 FROM chunks WHERE place=?1
            UNION ALL SELECT 1 FROM staging WHERE place=?1 LIMIT 1""", (place,)).fetchone():
        return None
    return _scripts(db, place)


def _scripts(db, place):
    return dict(db.execute("SELECT path,hash FROM scripts WHERE place=?", (place,)))


def asked_scripts(ws, place):
    """The digest of the scripts that Studio is asked to save, or None: then only the place can settle a lost answer."""
    try:
        with closing(sqlite3.connect((ws.state / "index.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            db.row_factory = sqlite3.Row
            scripts = _place_scripts(db, ws.config, place)
    except (AttributeError, KeyError, IndexError, OSError, ValueError, sqlite3.Error):
        return None
    return None if scripts is None else _digest(scripts)


def _settle_observer(ws, place, process_started):
    """The process that sent the save refuses another one until it is told."""
    held = _held(ws.state / f"tc-{place}.observer.lock")
    try:
        found = bridge._observer_record(ws.state, place, ws.config["places"][place]["place_id"])
    except FileNotFoundError:
        found = None
    except ValueError:  # A damaged record. Recovering it asks for this receipt first.
        return "restart_required" if held else "not_running"
    if not found or found[2].get("state") in _TERMINAL or not held:
        return "not_running"
    record = found[2]
    port = observer_port(record, ws.config["port"])
    if not port:
        return "reconnecting"
    for wait in (0.3, 0.7, 1.5, None):
        reply = _tell_settled(ws, record, port, process_started)
        if not wait or reply is None or reply.get("state") == "settled" or reply.get("code") not in _BUSY:
            break
        time.sleep(wait)
    if reply is None:
        return "restart_required"
    if reply.get("state") == "settled":
        return "settled"
    # A read-only observer, or one whose sync is paused, does not take the message.
    return "busy" if reply.get("state") == "blocked" and reply.get("code") == "save_state_busy" else "restart_required"


def _tell_settled(ws, record, port, process_started):
    """The answer of the observer that this record names, or None."""
    try:
        created = _process_birth(record, port, process_started)
        expected = dict(place_id=record["place_id"], session=record["session"], epoch=record["epoch"],
                        request_id=uuid.uuid4().hex)
        deadline = time.monotonic() + 10
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
            connection.auto_open = False
            connection.set_debuglevel(0)
            connection.response_class = lambda s, **kw: installation._health_response(s, deadline, **kw)
            connection.connect()
            auth = headers(bridge_ports.health_key(ws.state))
            if connection.sock is None or _process_birth(record, port, process_started) != created:
                return None
            connection.sock.settimeout(installation._remaining(deadline))
            connection.request("POST", "/", json.dumps({"op": "save_settled", **expected}).encode(), auth)
            with closing(connection.getresponse()) as response:
                reply, common = _ticket_reply(response, expected)
            installation._remaining(deadline)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, http.client.HTTPException):
        return None
    if reply.get("receipt_confirmed") is False:
        if reply.get("state") == "settled" and reply.keys() == common:
            return reply
        if reply.get("state") == "blocked" and reply.keys() == common | {"code"} and isinstance(reply["code"], str):
            return reply
    return None


def resolve(ws, place, progress, process_started):
    """Settles a save without a receipt, of Team Create or of Studio, by reading the saved versions. Never asks for a save."""
    with studio_lifecycle.operation(ws, place, "resolve_save") as operation:
        if not operation.data.get("unconfirmed_receipt"):
            result = dict(place=place, state="nothing_to_resolve", ok=True, next="No save of this place waits for a receipt.")
            # A message that an observer did not get when the save was settled goes again.
            result["observer"] = _settle_observer(ws, place, process_started)
            if result["observer"] == "restart_required":
                result["next"] += _RESTART
        else:
            try:
                result = _resolve(ws, place, operation, progress, process_started)
            except _Blocked as error:
                result = {**_unresolved(place, str(error)), **error.fields}
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.Error,
                    subprocess.SubprocessError):
                result = _unresolved(place, "saved_version_unreadable")
        operation.finish(result)
        return result


def _unresolved(place, code):
    return dict(place=place, state="blocked", ok=False, code=code, retryable=code in _RETRYABLE,
                next="Nothing changed: the save stays unconfirmed and blocks the next one. "
                     + _UNRESOLVED.get(code, "Correct the cause, then ask again."))


def _asked(record):
    """The earliest and the latest time of the request, on the clock of now. The first is None when no record tells."""
    first = record.get("save_requested_at")
    last = record.get("save_requested_before", first)
    clock = studio_lifecycle.clock()
    then = record.get("save_clock", clock)
    moved = clock - then
    if first is not None and abs(moved) > 1:
        if studio_lifecycle.uptime() >= first - then:
            # A clock set since then moves the request by as much.
            first, last = min(first, first + moved), max(last, last + moved)
        else:
            # The computer restarted, which is also when a clock gets corrected and nothing tells by how much.
            first, last = first - _RESTARTED_SECONDS, last + _RESTARTED_SECONDS
    return first, last


def _resolve(ws, place, operation, progress, process_started):
    first, last = _asked(operation.data)
    progress.update("reading_saved_versions")
    versions = _saved_versions(ws, place, last if first is None else first)
    if first is not None and versions[0].latest < first:
        if time.time() - last < _LANDED_SECONDS:
            raise _Blocked("too_soon")
        dialog = "Look for an open dialog in Studio first. " if operation.data.get("receipt_via") == STUDIO else ""
        return _close_receipt(ws, place, operation, process_started, versions[0], dict(
            state="not_saved", reason="no_version_since_the_request",
            next=f"Version {versions[0].number}, the newest, is from before the request. {dialog}"
                 "The place may be saved again, once, with studio action=save."))
    later = [version for version in versions if version.earliest >= last]
    if not later:
        raise _Blocked("request_time_unknown" if first is None else "version_time_uncertain",
                       newest_version=versions[0].number)
    asked = operation.data.get("save_scripts")
    if asked is None and _inventory(ws, place) is None:
        raise _Blocked("sync_pending")
    # The first version after the request is the likeliest to be its own, and the newest to hold the place as it is.
    for version in list(dict.fromkeys((later[-1], later[0], *reversed(later))))[:_MOST_READ]:
        progress.update("reading_saved_version")
        saved = _scripts_of(ws, place, version.number)
        # A version download can outlive several inventories.
        now = _inventory(ws, place)
        if saved == now or asked == _digest(saved):
            break
    else:
        # Without the place, only the scripts of the request were looked for. A later version can hold those of now.
        raise _Blocked("sync_pending" if now is None else "saved_scripts_differ", newest_version=versions[0].number)
    changed = [] if now is None else sorted(path for path in now.keys() | saved.keys() if now.get(path) != saved.get(path))
    result = dict(state="saved", scripts=len(saved), different=len(changed), paths=changed[:20])
    result["next"] = (f"Version {version.number} was made after the request and holds every script "
                      + ("that the place had then" if saved != now else "of the place") + ". "
                      + (f"{len(changed)} scripts changed since and are not in it. " if changed else "")
                      + "Instance edits were not compared: one made after that version is not in it.")
    if versions[0].number != version.number:
        result["newest_version"] = versions[0].number
        result["next"] += f" Version {versions[0].number} is newer, and nothing here compared it with the place."
    return _close_receipt(ws, place, operation, process_started, version, result)


def _close_receipt(ws, place, operation, process_started, version, result):
    # No observer sent a save that Studio was asked for.
    observer = None if operation.data.get("receipt_via") == STUDIO else _settle_observer(ws, place, process_started)
    if observer in ("busy", "reconnecting"):
        raise _Blocked("observer_busy")
    operation.settle()
    result = dict(place=place, ok=True, version=version.number, receipt_confirmed=False, instance_edits_verified=False,
                  saved_seconds_ago=max(0, round(time.time() - version.latest)),
                  **({"observer": observer} if observer else {}), **result)
    if observer == "restart_required":
        result["next"] += _RESTART
    return result
