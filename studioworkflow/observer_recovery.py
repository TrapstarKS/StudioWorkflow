"""Explicit recovery of an observer's record that connect cannot use: one from before session and epoch were
recorded, or one that a crash left cut, empty or full of NUL bytes."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from . import bridge, bridge_recovery, edit_owner, mcp, observer_save, studio_lifecycle
from .config import read_config, require_expected_place


# Between what the disk says about a time and when the computer says it started. Its clock is corrected as it starts.
RESTART_SECONDS = 60
LOG_TAIL = 65_536
READABLE = "observer_record_readable"


def _refuse(code):
    return edit_owner.refusal(kind=ValueError, code=code)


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
    if bridge._observer_record(ws.state, place, ws.config["places"][place]["place_id"]):
        raise _refuse(READABLE)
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


def _broken(ws, place, path):
    """What is left of a record that holds no JSON object: its bytes and when they were written."""
    info = _regular(path)
    raw = path.read_bytes()
    if not os.path.samestat(info, _regular(path)) or not bridge.observer_record_damaged(path):
        raise _refuse("observer_changed")
    return {"written": info.st_mtime}, raw, info.st_dev, info.st_ino


def _stops(ws, place):
    if any(bridge.is_link(ws.state / name) for name in ("supervisor.stop", f"tc-{place}.stop")):
        raise _refuse("state_unreadable")
    if lacks := edit_owner._stopping(ws, place):
        raise _refuse(lacks)


def _handoff(db, place):
    handoff = db.execute("SELECT expires FROM studio_recovery WHERE place=? AND decision IS NULL", (place,)).fetchone()
    if handoff and (type(handoff[0]) not in (int, float) or not 0 < handoff[0] <= time.time()):
        raise _refuse("handoff_pending")


def _tagged(session):
    """(PID, start) that an observer writes in the name of its session, or None."""
    # Eleven hexadecimal digits of milliseconds last from 2004 to 2527.
    match = re.fullmatch(r"tc([1-9a-f][0-9a-f]{0,7})([1-9a-f][0-9a-f]{10})-s[0-9]{1,20}", session)
    found = match and (int(match[1], 16), int(match[2], 16) / 1000)
    return found if found and found[1] <= time.time() else None


def _logged(path):
    """The last observer that wrote in the logs of this place, or None."""
    found = []
    for log in (path.with_suffix(".log"), path.with_suffix(".recent.log")):
        if not log.exists():
            continue
        _regular(log)
        with log.open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - LOG_TAIL))
            for pid, session in re.findall(rb"pid=([0-9]{1,10}) session=(tc[0-9a-f]{1,24}-s[0-9]{1,20}) ", stream.read()):
                if (tagged := _tagged(session.decode())) and tagged[0] == int(pid):
                    found.append(tagged)
    return max(found, key=lambda tagged: tagged[1], default=None)


def _gone(ws, db, place, old):
    """((session, epoch) or None, the proof). A free lock or a missing process alone do not end a session, so each
    observer that may have written the record is looked up by PID and start, and what it left open is looked for."""
    path = ws.state / f"tc-{place}.json"
    if not (ws.state / f"tc-{place}.observer.lock").exists():
        raise _refuse("observer_lock_missing")
    _stops(ws, place)
    row = db.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
    owner, signs, observers = None, [old["written"]], {_logged(path)}
    if row and str(row["session"]).startswith("tc"):
        tagged = _tagged(row["session"])
        if (not tagged or row["protocol_version"] != 3 or row["mode"] != "Edit"
                or type(row["epoch"]) is not int or row["epoch"] < 0
                or type(row["heartbeat"]) not in (int, float) or type(row["last_snapshot"]) not in (int, float)):
            raise _refuse("session_invalid")
        # A live observer writes its record every two seconds.
        if old["written"] + RESTART_SECONDS < max(tagged[1], row["last_snapshot"]):
            raise _refuse("session_mismatch")
        owner = row["session"], row["epoch"]
        signs += [row["heartbeat"], row["last_snapshot"]]
        observers.add(tagged)
    observers.discard(None)
    restarted = max([*signs, *(started for _, started in observers)]) + RESTART_SECONDS <= studio_lifecycle.clock()
    if not observers and not restarted:
        raise _refuse("observer_identity_unknown")
    # Without the name of the executable: a custom build can have another one.
    if any(mcp.process_matches({"pid": pid, "started": started}) for pid, started in observers):
        raise _refuse("observer_process_running")
    earlier = 0
    for session, retired, count in db.execute("""SELECT o.session, r.session IS NOT NULL, count(*) FROM operations o
            LEFT JOIN retired_sessions r ON r.place=o.place AND r.session=o.session WHERE o.place=?
            AND (o.state IN ('delivered','uncertain') OR (o.state='applied' AND o.observed=0)) GROUP BY o.session""",
                                              (place,)).fetchall():
        # The next inventory settles those of a session that had ended before this one, as it would have for this one.
        if not retired or owner and session == owner[0]:
            raise _refuse("pending_operation")
        earlier += count
    if db.execute("SELECT 1 FROM package_exports WHERE place=? AND state IN ('requested','delivered')", (place,)).fetchone():
        raise _refuse("pending_operation")
    _handoff(db, place)
    last = max(observers, key=lambda tagged: tagged[1], default=None)
    proof = {"computer_restarted": restarted}
    if last:
        proof["process"] = "ended" if mcp.process_identity(last[0]) is None else "pid_reused"
    return owner, {"record": "damaged", "pid": last and last[0], "proof": proof,
                   **({"earlier_operations": earlier} if earlier else {})}


def _check(ws, db, place, old):
    _stops(ws, place)
    if not bridge._observer_gone(old):
        raise _refuse("observer_process_running")
    if bridge_recovery._leases(ws, place):
        raise _refuse("observer_in_use")
    if bridge_recovery.operation_pending(db, place):
        raise _refuse("pending_operation")
    _handoff(db, place)
    row = db.execute("""SELECT session,epoch,protocol_version,mode,heartbeat,complete,unloaded,last_snapshot
                        FROM sessions WHERE place=?""", (place,)).fetchone()
    if not row:
        return None, {"pid": old["pid"]}
    if not isinstance(row["session"], str) or type(row["last_snapshot"]) not in (int, float):
        raise ValueError("Invalid indexed session")
    # Legacy tags concatenate the hexadecimal PID and creation time in milliseconds.
    match = re.fullmatch(rf"tc{old['pid']:x}([1-9a-f][0-9a-f]{{0,15}})-s[1-9][0-9]{{0,19}}", row["session"])
    if (not match or not int(old["started"] * 1000) <= int(match[1], 16) <= int(old["updated"] * 1000)
            or row["protocol_version"] != 3 or row["mode"] != "Edit" or row["heartbeat"] != 0
            or row["complete"] != 0 or row["unloaded"] != 0 or type(row["epoch"]) is not int or row["epoch"] < 0
            or row["last_snapshot"] and not old["started"] <= row["last_snapshot"] <= old["updated"]):
        raise ValueError("The indexed session is not this disconnected legacy observer")
    return (row["session"], row["epoch"]), {"pid": old["pid"]}


def _idle(status):
    if status.get("unconfirmed_receipt"):
        raise _refuse("receipt_unconfirmed")
    if status.get("active") or status.get("pending"):
        raise _refuse("studio_operation")


def _keep(path, raw):
    """The original bytes beside the record. Its name comes from them, so a repeated run finds the same copy."""
    archive = path.with_suffix(f".damaged-{hashlib.sha256(raw).hexdigest()[:24]}.bak")
    studio_lifecycle._private(archive)
    if not archive.exists() or archive.read_bytes() != raw:
        temporary = archive.with_suffix(f".{secrets.token_hex(6)}.tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, archive)
        finally:
            temporary.unlink(missing_ok=True)
    return archive


def _recover(ws, place, confirm):
    if place not in ws.config["places"]:
        raise ValueError("Choose a configured place alias")
    key, lifecycle = studio_lifecycle._paths(ws, place)
    guard = ws.state / f"tc-{place}.observer.lock"
    path = ws.state / f"tc-{place}.json"
    database = _index_info(ws)
    damaged = bridge.observer_record_damaged(path)
    look, check = (_broken, _gone) if damaged else (_legacy, _check)
    found = look(ws, place, path)
    old, raw = found[:2]
    _idle(studio_lifecycle.status(ws, place))
    with edit_owner.PROBE:
        held = observer_save._held(guard)
    if held:
        raise _refuse("observer_lock_held")
    with ws.connect() as db:
        db.execute("PRAGMA busy_timeout=0")
        db.execute("BEGIN")
        owner, told = check(ws, db, place, old)
    result = {"place": place, **told, "session": owner[0] if owner else None}
    if not confirm:
        return dict(result, state="preview", confirm_required=True)

    # Do not replace the lifecycle record or its receipt even when we own the lock.
    with studio_lifecycle._acquire(key, lifecycle):
        key_info = _regular(key)
        previous = studio_lifecycle._read(lifecycle)
        _idle(studio_lifecycle._view(previous, False))
        studio_lifecycle._private(guard)
        if not os.path.samestat(database, _index_info(ws)):
            raise _refuse("observer_changed")
        with guard.open("r+b" if guard.exists() else "x+b") as lock, closing(sqlite3.connect(
                ws.database.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
            try:
                bridge.lock_file(lock, blocking=False)
            except BlockingIOError:
                raise _refuse("observer_lock_held") from None
            db.row_factory = sqlite3.Row

            def verify():
                studio_lifecycle._private(lifecycle)
                if (not os.path.samestat(database, _index_info(ws))
                        or not os.path.samestat(key_info, _regular(key))
                        or not os.path.samestat(os.fstat(lock.fileno()), _regular(guard))
                        or studio_lifecycle._read(lifecycle) != previous or read_config(ws.root) != ws.config
                        or check(ws, db, place, old)[0] != owner or look(ws, place, path) != found):
                    raise _refuse("observer_changed")

            db.execute("BEGIN IMMEDIATE")
            verify()
            if damaged:
                # Each step can be repeated: until the last one the record stays damaged and connect stays blocked.
                archive = _keep(path, raw)
                if owner is None:
                    path.unlink()
                else:
                    ws._end_session(db, place, db.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone())
                    db.commit()
                    db.execute("BEGIN IMMEDIATE")
                    verify()
                    pid, started = _tagged(owner[0])
                    bridge.atomic_write(path, json.dumps(dict(
                        alias=place, place_id=ws.config["places"][place]["place_id"], pid=pid, started=started,
                        updated=max(started, old["written"]), state="stopped", exit_reason="unrecorded",
                        last_error="observer_exited_without_reason", exit_detected_at=time.time(), session=owner[0],
                        epoch=owner[1], lifetime_lock=True, recovered_damaged=True), indent=2))
                return dict(result, state="recovered", archive=str(archive))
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
    except observer_save._Blocked as error:  # the probe of the lifetime lock
        raise _refuse(str(error)) from error
    except studio_lifecycle.Busy as error:
        raise _refuse("studio_operation") from error
    except FileNotFoundError as error:
        raise ValueError("This place has no observer record or no local index to recover") from error
    except (OSError, sqlite3.Error, RecursionError, OverflowError) as error:
        if isinstance(error, sqlite3.OperationalError) and bridge.index_busy(error):
            raise _refuse("index_busy") from error
        raise ValueError("Cannot verify the observer's record, its locks or the local index") from error
