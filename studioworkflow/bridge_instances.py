"""One-shot DataModel requests for a negotiated Studio plugin inventory."""

from contextlib import closing, contextmanager
import hashlib
import json
import re
import sqlite3
import time


MAX_PENDING = 16  # per place, including the one in Studio
MAX_SECONDS = 30
KEEP_SECONDS = 120
IDENTITY = ("place", "session", "epoch", "inventory_id")
WRITES = {"set", "create", "delete", "clone"}
FIELDS = {
    "tree": {"path", "class", "depth", "limit"},
    "find": {"under", "class", "name", "exact", "limit"},
    "get": {"path", "properties"},
    "set": {"path", "properties", "cleared", "cleared_attributes"},
    "create": {"parent", "class", "name", "properties", "source", "cleared", "cleared_attributes"},
    "clone": {"path", "parent", "name"},
    "delete": {"path"},
}


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS instance_requests (
        id TEXT PRIMARY KEY, place TEXT NOT NULL, session TEXT NOT NULL, epoch INTEGER NOT NULL,
        inventory_id TEXT NOT NULL, writes INTEGER NOT NULL, request_hash TEXT NOT NULL,
        state TEXT NOT NULL, expires REAL NOT NULL, payload TEXT, reply TEXT, error TEXT,
        operation TEXT, created REAL, batch_size INTEGER, outcome TEXT, late_until REAL)""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(instance_requests)")}
    for name, kind in (("operation", "TEXT"), ("created", "REAL"), ("batch_size", "INTEGER"),
                       ("outcome", "TEXT"), ("late_until", "REAL")):
        if name not in columns:
            db.execute(f"ALTER TABLE instance_requests ADD COLUMN {name} {kind}")
    if "outcome" not in columns:
        # Older receipts cannot prove what was applied. Use the same verdict for history and write guards.
        db.execute("UPDATE instance_requests SET outcome='unknown' WHERE writes=1 AND state='completed'")
    db.execute("CREATE INDEX IF NOT EXISTS instances_pending ON instance_requests(place,state)")
    db.execute("CREATE INDEX IF NOT EXISTS instances_history ON instance_requests(place) WHERE writes=1")
    db.execute("CREATE INDEX IF NOT EXISTS instances_expiry ON instance_requests(expires) WHERE expires>0")
    db.execute("""CREATE INDEX IF NOT EXISTS instances_active ON instance_requests(expires,place)
        WHERE state IN ('queued','delivered')""")
    db.execute("""CREATE INDEX IF NOT EXISTS instances_unconfirmed ON instance_requests(place,inventory_id)
        WHERE writes=1 AND (state IN ('delivered','uncertain') OR outcome='unknown')""")
    db.execute("""CREATE INDEX IF NOT EXISTS instances_unknown_payload ON instance_requests(place,inventory_id,request_hash)
        WHERE writes=1 AND (state='uncertain' OR outcome='unknown')""")


def invalidate(db, place, reason):
    # Even a replacement snapshot of the same epoch can give the paths other meanings.
    db.execute("""UPDATE instance_requests SET state=CASE state WHEN 'queued' THEN 'refused' ELSE 'uncertain' END,
        error=?,payload=NULL WHERE place=? AND state IN ('queued','delivered')""", (reason, place))
    db.execute("""UPDATE instance_requests SET late_until=NULL,payload=NULL
        WHERE place=? AND state='uncertain' AND late_until IS NOT NULL""", (place,))


def refuse_writes(db, place, reason):
    db.execute("""UPDATE instance_requests SET state='refused',payload=NULL,error=?
        WHERE state='queued' AND writes=1 AND (? IS NULL OR place=?)""", (reason, place, place))


def overdue(db, now):
    return [row[0] for row in db.execute("""SELECT DISTINCT place FROM instance_requests
        WHERE state IN ('queued','delivered') AND expires<=?""", (now,))]


def expire(db, place, now):
    if db.execute("""UPDATE instance_requests SET state='uncertain',late_until=expires+?,
            error='Studio did not confirm the instance request'
            WHERE place=? AND state='delivered' AND expires<=? AND writes=1""", (KEEP_SECONDS, place, now)).rowcount:
        refuse_writes(db, place, "An earlier edit has no confirmed outcome")
    db.execute("""UPDATE instance_requests SET state=CASE state WHEN 'queued' THEN 'refused' ELSE 'uncertain' END,
        error='Instance request timed out',payload=NULL WHERE place=? AND state IN ('queued','delivered') AND expires<=?""",
        (place, now))


def compact(db, now):
    """Keep a small receipt for each write. An old request ID must never enqueue the same write again."""
    db.execute("""DELETE FROM instance_requests WHERE rowid IN (SELECT rowid FROM instance_requests
        WHERE expires>0 AND expires<? AND writes=0 AND (state!='unknown' OR NOT EXISTS (
            SELECT 1 FROM sessions s WHERE s.place=instance_requests.place AND s.complete=1
            AND s.session=instance_requests.session AND s.epoch=instance_requests.epoch
            AND s.inventory_id=instance_requests.inventory_id))
        ORDER BY expires LIMIT 128)""", (now - KEEP_SECONDS,))
    db.execute("""UPDATE instance_requests SET expires=0,payload=NULL,reply=NULL,late_until=NULL,
        state=CASE state WHEN 'queued' THEN 'refused' WHEN 'delivered' THEN 'uncertain' ELSE state END
        WHERE rowid IN (SELECT rowid FROM instance_requests
        WHERE expires>0 AND expires<? AND writes=1 ORDER BY expires LIMIT 128)""", (now - KEEP_SECONDS,))


def pending_write(db, place, *, include_queued=False):
    """Automatic recovery needs proof about writes in the inventory it is handing over."""
    sent = db.execute("""SELECT 1 FROM instance_requests r JOIN sessions s
        ON s.place=r.place AND s.inventory_id=r.inventory_id
        WHERE r.place=? AND r.writes=1 AND (r.state IN ('delivered','uncertain') OR r.outcome='unknown') LIMIT 1""",
        (place,)).fetchone()
    return bool(sent or include_queued and db.execute("""SELECT 1 FROM instance_requests r JOIN sessions s
        ON s.place=r.place AND s.inventory_id=r.inventory_id
        WHERE r.place=? AND r.writes=1 AND r.state='queued' AND r.expires>? LIMIT 1""", (place, time.time())).fetchone())


def _identity(ws, body):
    if (not isinstance(body.get("place"), str) or body["place"] not in ws.config["places"]
            or not isinstance(body.get("session"), str) or not 1 <= len(body["session"]) <= 100
            or type(body.get("epoch")) is not int or not 0 <= body["epoch"] < 2**63
            or not all(isinstance(body.get(name), str) and re.fullmatch("[0-9a-f]{32}", body[name])
                       for name in ("id", "inventory_id"))):
        raise ValueError("Invalid instance request identity")
    return tuple(body[name] for name in IDENTITY)


def _payload(ws, body):
    request, seconds = body.get("payload"), body.get("timeout_seconds")
    if type(seconds) not in (int, float) or not 1 <= seconds <= MAX_SECONDS:
        raise ValueError("Invalid instance request timeout")
    op = request.get("op") if isinstance(request, dict) else None
    if (not isinstance(op, str) or op not in FIELDS or request.get("writes") is not (op in WRITES)
            or request.get("place_id") != str(ws.config["places"][body["place"]]["place_id"])):
        raise ValueError("Invalid instance operation or place")
    envelope = {"op", "place_id", "writes"}
    if op in ("delete", "clone"):
        if request.get("confirm") is not True:
            raise ValueError(f"Instance {op} requires confirmation")
        envelope.add("confirm")
    if op == "clone":
        from .instance_guards import check_clone
        check_clone(request)
    if "batch" in request:
        batch = request["batch"]
        fields = FIELDS[op] | {"number"} | ({"under", "rest"} if op == "create" else set())
        if (op not in ("set", "create", "delete", "get") or set(request) - envelope - {"batch", "reply_chars"}
                or not isinstance(batch, list) or not 1 <= len(batch) <= (500 if op == "get" else 100)
                or not all(isinstance(item, dict) and not set(item) - fields for item in batch)):
            raise ValueError("Invalid instance batch")
    else:
        if op == "set" and "if_properties" in request:
            from .instance_guards import check_if_properties
            check_if_properties(request["if_properties"])
            envelope.add("if_properties")
        if set(request) - envelope - FIELDS[op]:
            raise ValueError("Invalid instance request fields")
    text = json.dumps(request, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return text, hashlib.sha256(text.encode()).hexdigest()


def _owner(ws, db, identity, operation):
    from . import edit_owner
    place, session, epoch, inventory = identity
    view = edit_owner.read(ws, place, db=db)
    return (ws.instance_routes and view.ready and view.source == edit_owner.PLUGIN and view.instances
            and (operation != "clone" or view.instance_clone)
            and view.identity[:2] == (session, epoch) and view.identity[-1] == inventory)


def _gate(ws, place):
    from . import studio_lifecycle
    lock, _ = studio_lifecycle._paths(ws, place)
    return lock.with_name(f"studio-edit-{place}.lock")


@contextmanager
def studio_edit(ws, place, kind, *, transition=False):
    """Prevent another client from dispatching Edit code while a plugin write may still run.

    Lock first, then check the committed queue. A handout can only start after enqueue commits
    and checks the same lock again. Never hold a SQLite transaction during a Studio call.
    """
    from . import bridge, studio_lifecycle
    if place is None or getattr(ws, "state", None) is None:
        yield
        return
    try:
        path = _gate(ws, place)
        path.parent.mkdir(parents=True, exist_ok=True)
        studio_lifecycle._private(path)
        stream = path.open("a+b")
    except (ValueError, OSError) as exc:
        raise kind("Cannot verify the Studio edit lock. Nothing was sent.") from exc
    with stream:
        try:
            bridge.lock_file(stream, blocking=False)
            if not transition:
                lifecycle = studio_lifecycle.status(ws, place)
                if _transition(lifecycle):
                    raise kind("Studio is saving or closing this place, or its state cannot be read. Nothing was sent.")
            index = path.parent / "index.sqlite3"
            studio_lifecycle._private(index)
            if index.exists():
                with closing(sqlite3.connect(index.as_uri() + "?mode=rw", uri=True, timeout=0.1)) as db:
                    # A reader could see an expired queue entry while the writer commits its delivery.
                    db.execute("BEGIN IMMEDIATE")
                    queue = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instance_requests'")
                    if queue.fetchone() and pending_write(db, place, include_queued=True):
                        step = "Check history with instances=true and the current Edit inventory. Do not repeat the write."
                        error = kind(f"A plugin edit is pending or uncertain. Nothing was sent. Next: {step}")
                        error.details = {"code": "instance_unsettled", "action": step}
                        raise error
        except (OSError, sqlite3.Error) as exc:
            raise kind("Studio Edit is busy or its queue is unreadable. Nothing was sent.") from exc
        yield


def _transition(state):
    return (state.get("code") in ("lifecycle_invalid", "lifecycle_unavailable")
            or state.get("unconfirmed_receipt") and not state.get("needs_newer")
            or (state["active"] or state.get("pending"))
            and state.get("operation") in (None, "close", "close_place", "save", "save_place"))


def _blocked(ws, db, place, inventory, fingerprint):
    from . import edit_owner, studio_lifecycle
    from .observer_save import _held
    try:
        if _held(_gate(ws, place)):
            return "Another client is editing through Studio MCP"
    except (ValueError, OSError):
        return "Cannot verify the Studio edit lock"
    if ws.outbound_pause(db, place)["paused"]:
        return "Outbound delivery is paused"
    if db.execute("""SELECT 1 FROM instance_requests WHERE place=? AND inventory_id=? AND request_hash=?
            AND writes=1 AND (state='uncertain' OR outcome='unknown') LIMIT 1""",
            (place, inventory, fingerprint)).fetchone():
        return "An identical edit has an unknown outcome. Check instance history and read the target before editing."
    if ws.waits_for_save(place, going=True):
        return "A previous save is unconfirmed"
    with edit_owner.PROBE:
        lifecycle = studio_lifecycle.status(ws, place)
    if _transition(lifecycle):
        return "Studio is saving or closing this place, or its state cannot be read"


def _answer(identifier, row):
    answer = {"ok": True, "id": identifier, "state": "unknown"}
    if row:
        answer["state"] = row["state"]
        if row["reply"]:
            answer["reply"] = json.loads(row["reply"])
        elif row["state"] == "completed":
            answer.update(state="unknown", error="Instance reply expired")
        if row["error"]:
            answer["error"] = row["error"]
    return answer


def client(ws, path, body):
    """The MCP client posts once, then only checks the ID. No bridge worker waits for the plugin."""
    identity = _identity(ws, body)
    place, identifier = body["place"], body["id"]
    enqueue = path == "/instance/request"
    cancel = body.get("cancel", False)
    if enqueue:
        if "cancel" in body:
            raise ValueError("Cancel an instance request only through /instance/status")
        text, fingerprint = _payload(ws, body)
    elif type(cancel) is not bool:
        raise ValueError("Expected a boolean cancel flag")
    with ws.connect() as db:
        def find():
            row = db.execute("""SELECT place,session,epoch,inventory_id,request_hash,state,expires,reply,error
                FROM instance_requests WHERE id=?""", (identifier,)).fetchone()
            if row and (identity != tuple(row[key] for key in IDENTITY)
                        or enqueue and row["request_hash"] not in ("", fingerprint)):
                raise ValueError("Instance request ID belongs to another request")
            return row

        # Read a committed receipt even when another client holds the writer lock.
        # Recheck under the lock before creating, cancelling or expiring anything.
        row = find()
        if row and (row["state"] not in ("queued", "delivered")
                    or row["expires"] > time.time() and not (cancel and row["state"] == "queued")):
            return _answer(identifier, row)
        if not row and not enqueue and not cancel:
            return _answer(identifier, row)
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            db.execute("PRAGMA busy_timeout=50")
            ws._begin(db)
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")
        now = time.time()
        expire(db, place, now)
        row = find()
        if not enqueue:
            if cancel and not row:
                # The cancellation can reach another worker before the POST. An absent ID proves no outcome.
                db.execute("""INSERT INTO instance_requests
                    (id,place,session,epoch,inventory_id,writes,request_hash,state,expires)
                    VALUES(?,?,?,?,?,0,'','unknown',?)""", (identifier, *identity, now + MAX_SECONDS))
            elif cancel and row["state"] == "queued":
                db.execute("""UPDATE instance_requests SET state='refused',payload=NULL,error='Cancelled before delivery'
                    WHERE id=?""", (identifier,))
                row = find()
        elif not row:
            compact(db, now)
            writes, reason = body["payload"]["writes"], None
            if not _owner(ws, db, identity, body["payload"]["op"]):
                reason = "A negotiated Studio plugin in this Edit session is required"
            elif writes:
                reason = _blocked(ws, db, place, body["inventory_id"], fingerprint)
            if not reason and db.execute("""SELECT count(*) FROM instance_requests
                    WHERE place=? AND state IN ('queued','delivered')""", (place,)).fetchone()[0] >= MAX_PENDING:
                reason = "The Studio instance queue is full"
            db.execute("""INSERT INTO instance_requests
                (id,place,session,epoch,inventory_id,writes,request_hash,state,expires,payload,error,operation,created,batch_size)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (identifier, *identity, writes, fingerprint,
                "refused" if reason else "queued", now + body["timeout_seconds"], None if reason else text, reason,
                body["payload"]["op"], now, len(body["payload"].get("batch", []))))
            row = find()
        return _answer(identifier, row)


def waiting(db, place, now=None):
    return db.execute("""SELECT 1 FROM instance_requests WHERE place=?1 AND state='queued'
        AND NOT EXISTS (SELECT 1 FROM instance_requests WHERE place=?1 AND state='delivered' AND expires>?2)
        LIMIT 1""", (place, time.time() if now is None else now)).fetchone() is not None


def hand_out(ws, db, place, heartbeat, durable):
    now = time.time()
    if (heartbeat.get("instances") is not True or heartbeat.get("protocol_version") != 3
            or heartbeat.get("mode") != "Edit" or "epoch" not in heartbeat or heartbeat.get("plugin_transport_error")
            or not waiting(db, place, now)):
        return None
    if not durable:
        from .bridge import DeliveryNeedsSync
        raise DeliveryNeedsSync()
    expire(db, place, now)
    item = db.execute("""SELECT * FROM instance_requests WHERE place=? AND state='queued' ORDER BY rowid LIMIT 1""",
                      (place,)).fetchone()
    if not item:
        return None
    if not _owner(ws, db, tuple(item[name] for name in IDENTITY), item["operation"]):
        invalidate(db, place, "Studio plugin or Edit inventory changed")
        return None
    if item["operation"] == "clone" and heartbeat.get("instance_clone") is not True:
        return None
    if item["writes"] and (reason := _blocked(ws, db, place, item["inventory_id"], item["request_hash"])):
        refuse_writes(db, place, reason)
        return None
    if (now := time.time()) >= item["expires"]:
        expire(db, place, now)
        return None
    # A clone's reply must match its requested source, destination and name, even for a late ACK.
    db.execute("""UPDATE instance_requests SET state='delivered',
        payload=CASE WHEN operation='clone' THEN payload END WHERE id=?""", (item["id"],))
    return {"id": item["id"], "place_id": heartbeat["place_id"], "session": item["session"], "epoch": item["epoch"],
            "expires_at": item["expires"], "payload": json.loads(item["payload"])}


def _outcome(operation, count, reply, payload=None):
    """What the plugin confirmed in Studio. A missing or malformed item proves nothing."""
    from .instance_guards import accepts_clone, identified, valid_reply
    if not valid_reply(reply):
        return "unknown"
    if not reply["ok"]:
        return "refused" if reply.get("restored") is True else "unknown"
    if count is None or operation not in WRITES or type(reply["result"].get("undo_step", False)) is not bool:
        return "unknown"
    items = reply["result"].get("results") if count else [reply]
    if not isinstance(items, list) or len(items) != (count or 1):
        return "unknown"
    applied, unverified = 0, False
    for item in items:
        if not valid_reply(item):
            return "unknown"
        if not item["ok"] and item.get("restored") is True:
            continue
        if not item["ok"]:
            return "unknown"
        if operation == "clone":
            if count or not payload or not accepts_clone(item["result"], json.loads(payload)):
                return "unknown"
        elif not identified(operation, item["result"]):
            return "unknown"
        applied += 1
        unverified |= bool(item["result"].get("unverified_properties"))
    if not applied:
        return "refused"
    return "partial" if unverified or applied < len(items) else "applied_in_studio"


def settle(ws, db, place, current, body):
    reply = body.get("reply")
    if (body.get("protocol_version") != 3 or body.get("mode") != "Edit" or "epoch" not in body
            or not isinstance(body.get("id"), str) or not isinstance(reply, dict) or type(reply.get("ok")) is not bool
            or not isinstance(reply.get("result") if reply["ok"] else reply.get("error"), dict if reply["ok"] else str)):
        raise ValueError("Invalid Studio instance result")
    now = time.time()
    expire(db, place, now)
    text = json.dumps(reply, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    identity = tuple(current[name] for name in IDENTITY)
    row = db.execute("""SELECT operation,batch_size,writes,payload FROM instance_requests
        WHERE id=? AND place=? AND session=? AND epoch=? AND inventory_id=? AND
        (state='delivered' OR (state='uncertain' AND late_until>?))""", (body["id"], *identity, now)).fetchone()
    if not row or not _owner(ws, db, identity, row["operation"]):
        return {"ok": True, "ignored": True}
    outcome = _outcome(row["operation"], row["batch_size"], reply, row["payload"]) if row["writes"] else None
    db.execute("""UPDATE instance_requests SET state='completed',reply=?,outcome=?,error=NULL,late_until=NULL,payload=NULL
        WHERE id=?""", (text, outcome, body["id"]))
    if outcome == "unknown":
        refuse_writes(db, place, "An earlier edit has no confirmed outcome")
    return {"ok": True}


# A receipt is evidence of a local request only. Never return payload, reply, raw session or source.
_COLUMNS = "id,place,operation,created,batch_size,state,expires,outcome"
_CHECK = "Check the instance in the current Edit session. Never repeat an uncertain edit or infer a save."


def _receipt(row):
    state = row["state"]
    if state in ("queued", "delivered") and time.time() >= row["expires"]:
        # A read snapshot cannot prove that a concurrent handout did not commit.
        state = "uncertain"
    outcome = row["outcome"] or {
        "refused": "not_sent", "queued": "pending",
    }.get(state, "unknown")
    return {"id": row["id"], "place": row["place"], "operation": row["operation"], "created": row["created"],
            "state": state, "outcome": outcome, **({"batch_size": row["batch_size"]} if row["batch_size"] else {})}


def _available(db):
    return "outcome" in {row[1] for row in db.execute("PRAGMA table_info(instance_requests)")}


def receipt(db, identifier):
    if _available(db):
        row = db.execute(f"SELECT {_COLUMNS} FROM instance_requests WHERE writes=1 AND id=?", (identifier,)).fetchone()
        if row:
            return {**_receipt(row), "source": "plugin", "retry_safe": False, "server_confirmed": False,
                    "save_confirmed": False, "next": _CHECK}
    raise ValueError("Unknown operation")


def history(workspace, place, before=None, limit=20):
    """Most recent plugin writes. The cursor remains valid when a new edit arrives or the reply is compacted."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Choose a history limit from 1 to 100")
    with workspace.connect() as db:
        if not _available(db):
            raise ValueError("This index has no plugin instance history")
        query = f"SELECT {_COLUMNS} FROM instance_requests WHERE writes=1 AND place=?"
        params = [place]
        if before is not None:
            if not isinstance(before, str) or not re.fullmatch("[0-9a-f]{32}", before):
                raise ValueError("Use next_before from the previous page of instance history")
            cursor = db.execute("SELECT rowid FROM instance_requests WHERE writes=1 AND place=? AND id=?",
                                (place, before)).fetchone()
            if not cursor:
                raise ValueError("Unknown instance history cursor for this place")
            query += " AND rowid<?"
            params.append(cursor[0])
        rows = db.execute(query + " ORDER BY rowid DESC LIMIT ?", (*params, limit + 1)).fetchall()
        return {"source": "plugin", "place": place, "requests": [_receipt(row) for row in rows[:limit]],
                **({"next_before": rows[limit - 1]["id"]} if len(rows) > limit else {}), "next": _CHECK}
