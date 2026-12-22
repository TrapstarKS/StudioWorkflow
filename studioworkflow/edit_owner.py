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


def _session(ws, place, db):
    if db is not None:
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
        return _session(ws, place, index)


def read(ws, place, *, db=None, observer=None):
    """One indexed row and the matching lifetime lock. Never cache across a handoff."""
    from .observer_save import _held, _TERMINAL
    if not isinstance(getattr(ws, "state", None), Path):
        return View("unverified")
    try:
        row = _session(ws, place, db)
        with PROBE:
            held = _held(ws.state / f"tc-{place}.observer.lock")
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
            return View("recovering", source, token)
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


def studio_route(ws, place):
    view = read(ws, place)
    if view.state != "idle" and not (view.ready and view.source == PLUGIN):
        raise ValueError(WAIT)
    return view
