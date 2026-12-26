"""Explicit recovery of stopped observers from before session and epoch were recorded."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from . import bridge, bridge_recovery, mcp, observer_save, studio_lifecycle
from .config import read_config, require_expected_place


def _regular(path):
    studio_lifecycle._private(path)
    return path.stat()


def _index_info(ws):
    if bridge.is_link(ws.state):
        raise ValueError("Cannot trust the local index directory")
    for suffix in ("-wal", "-shm", "-journal"):
        studio_lifecycle._private(Path(str(ws.database) + suffix))
    return _regular(ws.database)


def _legacy(ws, place, path):
    info = _regular(path)
    if info.st_size > 1_048_576:
        raise ValueError("Oversized observer record")
    old = mcp.read_observer_record(path)
    if (not mcp.valid_process_record(old) or old.get("alias") != place
            or type(old.get("place_id")) is not int or old["place_id"] != ws.config["places"][place]["place_id"]
            or old.get("state") != "stopped" or old.get("mode") not in ("edit", "read-only")
            or old.get("exe") not in ("studioworkflow-tc", "studioworkflow-tc.exe")
            or old.keys() & {"session", "epoch", "version", "lifetime_lock", "exit_reason", "exit_code"}
            or type(old.get("started")) not in (float, int) or type(old.get("updated")) not in (float, int)
            or not 0 < old["started"] <= old["updated"] <= time.time()):
        raise ValueError("Expected a stopped legacy observer of this place without session or epoch")
    raw = bridge.read_text(path)
    if not os.path.samestat(info, _regular(path)) or not raw or json.loads(raw) != old:
        raise ValueError("Observer record changed")
    return old, raw, info.st_dev, info.st_ino


def _check(ws, db, place, old):
    if (not bridge._observer_pid_absent(old["pid"]) or bridge_recovery._leases(ws, place)
            or any(bridge.is_link(stop) or stop.exists() for stop in
                   (ws.state / "supervisor.stop", ws.state / f"tc-{place}.stop"))):
        raise ValueError("Cannot prove the observer has exited without a pending stop or lease")
    handoff = db.execute("SELECT expires FROM studio_recovery WHERE place=? AND decision IS NULL", (place,)).fetchone()
    if (bridge_recovery.operation_pending(db, place)
            or handoff and (type(handoff[0]) not in (int, float) or not 0 < handoff[0] <= time.time())):
        raise ValueError("An operation or Studio handoff is unresolved")
    row = db.execute("""SELECT session,epoch,protocol_version,mode,heartbeat,complete,unloaded,last_snapshot
                        FROM sessions WHERE place=?""", (place,)).fetchone()
    if not row:
        return None
    if not isinstance(row["session"], str) or type(row["last_snapshot"]) not in (int, float):
        raise ValueError("Invalid indexed session")
    # Legacy tags concatenate the hexadecimal PID and creation time in milliseconds.
    match = re.fullmatch(rf"tc{old['pid']:x}([1-9a-f][0-9a-f]{{0,15}})-s[1-9][0-9]{{0,19}}", row["session"])
    if (not match or not int(old["started"] * 1000) <= int(match[1], 16) <= int(old["updated"] * 1000)
            or row["protocol_version"] != 3 or row["mode"] != "Edit" or row["heartbeat"] != 0
            or row["complete"] != 0 or row["unloaded"] != 0 or type(row["epoch"]) is not int or row["epoch"] < 0
            or row["last_snapshot"] and not old["started"] <= row["last_snapshot"] <= old["updated"]):
        raise ValueError("The indexed session is not this disconnected legacy observer")
    return row["session"], row["epoch"]


def _idle(status):
    if status.get("active") or status.get("unconfirmed_receipt") or status.get("pending"):
        raise ValueError("A Studio operation or save receipt is unresolved")


def _recover(ws, place, confirm):
    if place not in ws.config["places"]:
        raise ValueError("Choose a configured place alias")
    key, lifecycle = studio_lifecycle._paths(ws, place)
    guard = ws.state / f"tc-{place}.observer.lock"
    path = ws.state / f"tc-{place}.json"
    database = _index_info(ws)
    found = _legacy(ws, place, path)
    old, raw = found[:2]
    _idle(studio_lifecycle.status(ws, place))
    if observer_save._held(guard):
        raise ValueError("The observer lock is held")
    with ws.connect() as db:
        db.execute("PRAGMA busy_timeout=0")
        db.execute("BEGIN")
        owner = _check(ws, db, place, old)
    result = {"place": place, "pid": old["pid"], "session": owner[0] if owner else None}
    if not confirm:
        return dict(result, state="preview", confirm_required=True)

    # Do not replace the lifecycle record or its receipt even when we own the lock.
    with studio_lifecycle._acquire(key, lifecycle):
        key_info = _regular(key)
        previous = studio_lifecycle._read(lifecycle)
        _idle(studio_lifecycle._view(previous, False))
        studio_lifecycle._private(guard)
        if not os.path.samestat(database, _index_info(ws)):
            raise ValueError("The local index changed during recovery")
        with guard.open("r+b" if guard.exists() else "x+b") as lock, closing(sqlite3.connect(
                ws.database.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
            bridge.lock_file(lock, blocking=False)
            db.row_factory = sqlite3.Row

            def verify():
                studio_lifecycle._private(lifecycle)
                if (not os.path.samestat(database, _index_info(ws))
                        or not os.path.samestat(key_info, _regular(key))
                        or not os.path.samestat(os.fstat(lock.fileno()), _regular(guard))
                        or studio_lifecycle._read(lifecycle) != previous or read_config(ws.root) != ws.config
                        or _check(ws, db, place, old) != owner or _legacy(ws, place, path) != found):
                    raise ValueError("Observer state changed during recovery")

            db.execute("BEGIN IMMEDIATE")
            verify()
            archive = path.with_suffix(f".legacy-{secrets.token_hex(12)}.bak")
            if owner is None:
                path.rename(archive)
            else:
                bridge.atomic_write(archive, raw, previous=None)
                # Retire first. A crash before writing the terminal record leaves connect blocked and recovery retryable.
                db.execute("INSERT OR IGNORE INTO retired_sessions VALUES(?,?)", (place, owner[0]))
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                verify()
                terminal = {k: old[k] for k in ("alias", "place_id", "pid", "started", "updated", "exe", "mode")}
                terminal.update(state="stopped", session=owner[0], epoch=owner[1], lifetime_lock=True,
                                recovered_legacy=True)
                bridge.atomic_write(path, json.dumps(terminal, indent=2), previous=raw)
    return dict(result, state="recovered", archive=str(archive))


def recover(root, place, *, confirm=False):
    if type(confirm) is not bool:
        raise ValueError("confirm must be a boolean")
    try:
        with closing(bridge.Workspace(Path(root), read_only=True)) as ws:
            require_expected_place(ws.config, place)
            return _recover(ws, place, confirm)
    except (OSError, sqlite3.Error, RecursionError, OverflowError) as error:
        raise ValueError("Cannot verify the legacy observer, its locks or local index") from error
