"""Read the current bridge generation. A process by itself does not own Edit."""

from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import re
import sqlite3
import threading
import time

from . import bridge


PLUGIN = "studio-plugin"
OBSERVER = "team-create-observer"
# An OS lock is probed by taking it for an instant. Two threads of one process probing together would each read the
# other's probe as an owner, so every probe holds this.
PROBE = threading.RLock()
WAIT = ("Keep Play running. Wait for a complete Edit snapshot and check status. "
        "Local files and history remain available. Do not disconnect or repeat writes.")


@dataclass(frozen=True)
class View:
    state: str
    source: str = "none"
    identity: tuple = field(default=(), repr=False)
    read_only: bool = False

    @property
    def ready(self):
        return self.state == "ready"

    @property
    def vacant(self):
        return self.state in ("idle", "closed", "stopped")

    def public(self, *, bridge_ready=True, port=None):
        ready = self.ready and bridge_ready
        return {"connection": self.source if ready else "none",
                "edit_state": "recovering" if self.ready and not ready else self.state,
                "instance_api": ready and self.source == OBSERVER and port is not None}


def generation(row):
    # Read-only clients can encounter an index the bridge has not migrated yet.
    try:
        value = row["inventory_id"]
    except (IndexError, KeyError):
        return None
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) else None


def _session(ws, place, db, retry=False):
    if db is not None:
        if retry:
            # A fresh inventory can reconcile an uncertain delivery. Only the session must be retired.
            return db.execute("""SELECT s.*,
                EXISTS(SELECT 1 FROM retired_sessions r WHERE r.place=s.place AND r.session=s.session) AS retired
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
        return _session(ws, place, index, retry)


def _retry_after_doubt(ws, place, observer, row):
    from .bridge_recovery import UNIDENTIFIED, _terminal
    from .mcp import valid_process_record

    item = bridge._observer_record(ws.state, place, ws.config["places"][place]["place_id"])
    if not item or item[2] != observer or not valid_process_record(observer):
        return False
    _terminal(observer, (UNIDENTIFIED,))
    if (observer.get("mode") not in ("edit", "read-only")
            or not (ws.state / f"tc-{place}.observer.lock").is_file()
            or (ws.state / f"tc-{place}.stop").exists() or (ws.state / "supervisor.stop").exists()
            or not bridge._observer_pid_absent(observer["pid"])):
        return False
    never_joined = observer["session"].endswith("-s0") and observer["epoch"] == 0
    if row is None:
        return never_joined
    if (not isinstance(row["session"], str) or not 1 <= len(row["session"]) <= 100
            or type(row["epoch"]) is not int or row["epoch"] < 0
            or not row["retired"] or row["protocol_version"] != 3 or row["mode"] != "Edit"
            or row["heartbeat"] != 0 or row["complete"]):
        return False
    if not never_joined:
        return (row["session"], row["epoch"]) == (observer["session"], observer["epoch"])
    # An attempt that never joined replaced the status file but left the prior generation in the index.
    return (row["last_snapshot"] <= observer["started"]
            and (row["session"].startswith("tc") or bridge.closed_after(ws.state, place, row["last_snapshot"])
                 or bridge.Workspace._studio_gone(row)))


def _studio_left(ws, place, row, terminal):
    """The plugin said goodbye and the exact process that ran it has exited. A goodbye alone is also a plugin
    reload, so without that proof the place may still be open."""
    if (row["session"].startswith("tc") or row["protocol_version"] != 3 or row["mode"] != "Edit"
            or row["heartbeat"] or row["complete"]):
        return False
    if (ws.state / f"tc-{place}.json").exists():
        item = bridge._observer_record(ws.state, place, ws.config["places"][place]["place_id"])
        if not item or item[2]["state"] not in terminal:
            return False
    return bridge.Workspace._studio_gone(row)


def _observer_died(ws, place, row, record):
    """The observer of this very session ended without a goodbye, as when its process tree is killed. Its exact
    process must be gone, with no write or change of owner left open. Anything unproven still refuses."""
    from .bridge_recovery import operation_pending
    from .mcp import process_matches, valid_process_record

    times = [record.get(key) for key in ("started", "updated", "exit_detected_at")]
    if ((record["state"], record.get("exit_reason"), record.get("exit_code")) != ("exited", "unrecorded", None)
            or any(type(at) not in (int, float) for at in times)
            or not times[0] <= times[1] <= times[2] <= time.time()
            or record.get("mode") not in ("edit", "read-only") or not record.get("exe")
            or not valid_process_record(record)
            or row["protocol_version"] != 3 or row["mode"] != "Edit" or not row["heartbeat"] <= times[2]
            or not (ws.state / f"tc-{place}.observer.lock").is_file()
            or (ws.state / f"tc-{place}.stop").exists() or (ws.state / "supervisor.stop").exists()
            or process_matches(record)):
        return False
    path = ws.state / "index.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as index:
        return not (operation_pending(index, place) or index.execute("""SELECT 1 FROM studio_recovery
            WHERE place=? AND decision IS NULL AND expires>?""", (place, time.time())).fetchone())


def read(ws, place, *, db=None, observer=None, for_connect=False):
    """One indexed row and the matching lifetime lock. Never cache across a handoff."""
    from .observer_save import _held, _TERMINAL
    if not isinstance(getattr(ws, "state", None), Path):
        return View("unverified")
    try:
        retry = for_connect and observer is not None and observer.get("exit_code") == 5
        row = _session(ws, place, db, retry)
        with PROBE:
            held = _held(ws.state / f"tc-{place}.observer.lock")
        if retry and not held and (row is None or not row["heartbeat"]):
            if not _retry_after_doubt(ws, place, observer, row):
                return View("unverified")
            if row is not None:
                source = OBSERVER if row["session"].startswith("tc") else PLUGIN
                identity = (row["session"], row["epoch"], row["snapshot_id"], row["last_snapshot"],
                            generation(row), row["client_pid"], row["client_started"])
                return View("stopped", source, identity)
        if row is None:
            if held or observer and observer.get("state") in ("handed-over-to-studio", "studio-open", "unknown"):
                return View("recovering")
            if observer is None and (ws.state / f"tc-{place}.json").exists():
                record = bridge._observer_record(ws.state, place, ws.config["places"][place]["place_id"])
                if not record or record[2]["state"] not in _TERMINAL:
                    return View("unverified")
            return View("idle")
        session, epoch = row["session"], row["epoch"]
        if not isinstance(session, str) or not 1 <= len(session) <= 100 or type(epoch) is not int or epoch < 0:
            return View("unverified")
        team = session.startswith("tc")
        source = OBSERVER if team else PLUGIN
        snapshot, at = row["snapshot_id"], row["last_snapshot"]
        inventory = generation(row)
        token = (session, epoch, snapshot, at, inventory)
        heartbeat = row["heartbeat"]
        if not team and observer and observer.get("state") not in (*_TERMINAL, "not-started"):
            return View("recovering", source, token)
        if not team and not held and bridge.closed_after(ws.state, place, at or heartbeat):
            if bridge.closed_after(ws.state, place, max(heartbeat or 0, at or 0)):
                return View("closed", source, token)
            return View("refreshing", source, token)
        if row["unloaded"]:
            left = not held and _studio_left(ws, place, row, _TERMINAL)
            return View("closed" if left else "recovering", source, token)
        if team or held or (ws.state / f"tc-{place}.json").exists():
            item = bridge._observer_record(ws.state, place, ws.config["places"][place]["place_id"])
            if not item:
                return View("unverified", source, token)
            record = item[2]
            if team:
                if (session, epoch) != (record["session"], record["epoch"]):
                    return View("recovering", source, token)
                if not held and record["state"] == "stopped" and not heartbeat:
                    return View("stopped", source, token)
                if for_connect and not held and _observer_died(ws, place, row, record):
                    return View("stopped", source, token)
                updated = record.get("updated")
                if (not held or record["state"] != "live" or record.get("bridge_error") is not None
                        or type(updated) not in (int, float)
                        or not 0 <= time.time() - updated < ws.config.get("heartbeat_timeout_seconds", 20)
                        or record.get("mode") not in ("edit", "read-only")
                        or (ws.state / f"tc-{place}.stop").exists()
                        or observer is not None and any(observer.get(k) != record.get(k) for k in
                            ("pid", "started", "state", "session", "epoch", "mode", "api_port"))):
                    return View("recovering", source, token)
            elif held or record["state"] not in _TERMINAL:
                return View("recovering", source, token)
        now = time.time()
        if not heartbeat or not 0 <= now - heartbeat < ws.config.get("heartbeat_timeout_seconds", 20):
            return View("offline", source, token)
        if row["mode"] != "Edit":
            return View("play", source, token)
        protocol = row["protocol_version"]
        if (not inventory or row["complete"] != 1 or not 0 < at <= now or row["plugin_transport_error"]
                or not isinstance(snapshot, str)
                or not ws.config.get("minimum_observer_protocol", 1) <= protocol <= 3
                or protocol == 3 and not snapshot
                or team and not re.fullmatch(re.escape(session) + r"-snap[1-9][0-9]{0,19}", snapshot)
                or not team and snapshot and snapshot.startswith("tc") and "-snap" in snapshot):
            return View("refreshing", source, token)
        return View("ready", source, token, team and record["mode"] == "read-only")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        return View("unverified")


def studio_route(ws, place, *, closing=False):
    view = read(ws, place)
    if (view.state != "idle" and not (view.ready and view.source == PLUGIN)
            and not (closing and view.state == "closed")):
        raise ValueError(WAIT)
    return view
