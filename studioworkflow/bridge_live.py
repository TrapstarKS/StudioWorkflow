"""How a save reaches Studio without waiting for a timer: the plugin's long poll, /wait and the save watch."""

from __future__ import annotations

import itertools
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
import time


INSTANCE_CAPABILITIES = ("instances", "instance_clone")
CAPABILITIES = ("manifest", "operation_batch", "poll", *INSTANCE_CAPABILITIES)
ROUTES = ["poll", "wait", "wake", "instances"]
POLL_SECONDS = 6  # the plugin gives its request 8
WAIT_SECONDS = 25
WAIT_PATHS = 200
OTHERS_SHOWN = 5
OTHERS_SECONDS = 2  # what the files that have to be opened may take, inside one request
RECHECK_SECONDS = 0.25  # another process commits without telling this one
SAVE_SETTLE_SECONDS = 0.3
SHIPPED_DEBOUNCE_SECONDS = 1.5
FINAL_FILE_STATES = frozenset({"synced", "held", "waiting_for_editor", "blocked", "package", "unbased",
                               "local_only", "missing"})


def _seconds(body, name, default, high):
    value = body.get(name, default)
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= high:
        raise ValueError(f"{name} must be a number between 0 and {high}")
    return value


class LiveSync:
    """Mixed into Workspace. Nothing here hands out an operation or renews a heartbeat."""

    instance_routes = False  # old Rust listeners use this index without serving the instance endpoints

    def _start_live(self):
        self.work = threading.Condition()
        self.activity = 0  # rises with every commit of this process
        self.work_marks = {}
        # A plugin that lost its first answer still holds a number of the previous process.
        self.first_generation = 1 + secrets.randbelow(1_000_000)
        self.generations = {}
        self.polled = {}
        self.ready_saves = {}

    def signal_work(self):
        """Call after a commit. It does not say what changed: whoever waits reads the index again."""
        with self.work:
            self.activity += 1
            self.work.notify_all()

    def _wait_activity(self, seen, seconds):
        with self.work:
            return self.work.wait_for(lambda: self.activity != seen, max(0, seconds))

    def accepted_capabilities(self, payload):
        """What this bridge grants of the plugin's list. A Team Create observer does not negotiate."""
        asked = payload.get("capabilities")
        if (payload.get("protocol_version") != 3 or str(payload.get("session")).startswith("tc")
                or not isinstance(asked, list)):
            return []
        instances = self.instance_routes and "instances" in asked
        return [name for name in CAPABILITIES if name in asked and (instances or name not in INSTANCE_CAPABILITIES)]

    @staticmethod
    def session_capabilities(session):
        """Tolerates a row from an index that no bridge with this column has opened yet."""
        if not session or "capabilities" not in session.keys():
            return []
        return json.loads(session["capabilities"])

    def work_generation(self, connection, place):
        """A number that changes when the plugin has something to fetch. It lives in this process only."""
        session = connection.execute("SELECT expected<0 AS stale FROM sessions WHERE place=?", (place,)).fetchone()
        return self._work_generation(connection, place, session)

    def _work_generation(self, connection, place, session):
        # Rows are never deleted from these tables, so a higher rowid is a newer request.
        queued, export = connection.execute("""SELECT
            COALESCE((SELECT max(rowid) FROM operations WHERE place=?1 AND state='queued'),0),
            COALESCE((SELECT max(rowid) FROM package_exports WHERE place=?1 AND state='requested'),0)""",
            (place,)).fetchone()
        paused = self.outbound_pause(connection, place)["paused"]
        stale = bool(session and session["stale"])
        with self.work:
            old = self.work_marks.get(place, (0, 0, False, False))
            if queued > old[0] or export > old[1] or paused != old[2] or stale and not old[3]:
                self.generations[place] = self.generations.get(place, self.first_generation) + 1
            self.work_marks[place] = max(queued, old[0]), max(export, old[1]), paused, stale
            return self.generations.get(place, self.first_generation)

    def _poll_request(self, payload):
        generation, epoch = payload.get("generation"), payload.get("epoch")
        if payload.get("protocol_version") != 3 or payload.get("mode") != "Edit" or type(generation) is not int:
            raise ValueError("Invalid poll")
        place, session, epoch, _ = self._request_key(payload)
        return place, session, epoch, generation, _seconds(payload, "wait_seconds", POLL_SECONDS, POLL_SECONDS)

    def _poll_answer(self, connection, place, session, epoch, generation):
        row = connection.execute("SELECT *,expected<0 AS stale FROM sessions WHERE place=?", (place,)).fetchone()
        current = self._work_generation(connection, place, row)
        if (not row or (row["session"], row["epoch"]) != (session, epoch)
                or time.time() - row["heartbeat"] >= self.config["heartbeat_timeout_seconds"]):
            return {"ok": True, "work": True, "generation": current, "stale": True}
        capabilities = self.session_capabilities(row)
        if "poll" not in capabilities:
            raise ValueError("Poll was not negotiated")
        with self.work:
            # The number a plugin brings from another process can equal ours and still say nothing.
            first, self.polled[place] = self.polled.get(place) != session, session
        work = first or current != generation
        if not work and self.instance_routes and "instances" in capabilities:
            from . import bridge_instances
            work = bridge_instances.waiting(connection, place)
        return {"ok": True, "work": work, "generation": current, "epoch": epoch}

    def poll_probe(self, payload, client=None):
        """The /poll answer without holding the request, or None when the plugin has nothing to fetch."""
        place, session, epoch, generation, _ = self._poll_request(payload)
        with self.connect(durable=False) as connection:
            answer = self._poll_answer(connection, place, session, epoch, generation)
        return answer if answer["work"] else None

    def poll(self, payload, dropped=lambda: False, stopped=lambda: False):
        """Holds the plugin's request until it has something to fetch. None when nobody is left to answer."""
        place, session, epoch, generation, limit = self._poll_request(payload)
        deadline = time.monotonic() + limit
        gone = False
        with self.connect(durable=False) as connection:
            def version():
                return connection.execute("PRAGMA data_version").fetchone()[0]

            while not gone:
                seen, read_at, stamp = self.activity, time.monotonic(), version()
                answer = self._poll_answer(connection, place, session, epoch, generation)
                if answer["work"]:
                    return answer
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return answer
                    awake = self._wait_activity(seen, min(remaining, RECHECK_SECONDS))
                    if stopped():
                        return None
                    if dropped():
                        gone = True
                        break
                    if awake or version() != stamp:
                        # A large scan commits many times in a row.
                        time.sleep(max(0, 0.02 - (time.monotonic() - read_at)))
                        break
        self.poll_closed(place, session, epoch)
        return None

    def poll_closed(self, place, session, epoch):
        """The plugin's poll connection dropped. That proves nothing about Studio: recovery only looks sooner."""
        with self.connect(durable=False) as connection:
            row = connection.execute("SELECT session,epoch FROM sessions WHERE place=?", (place,)).fetchone()
        if row and (row["session"], row["epoch"]) == (session, epoch):
            self._signal_recovery(place)

    def wake(self, body):
        """Another process committed something for this place."""
        if body.get("place") not in self.config["places"]:
            raise ValueError("Unknown place")
        self.signal_work()
        self.maintenance_wake.set()
        return {"ok": True}

    def mark_saved(self, identities):
        """These files are complete as they are now, so auto_sync skips their debounce. The mark holds for
        this text only: a later save starts over."""
        from .bridge import digest, read_text
        for place, path in identities:
            try:
                local = read_text(self.work_file(place, path))
            except (OSError, UnicodeError, ValueError):
                continue
            if local is not None:
                self.ready_saves[place, path] = digest(local)

    def _wait_request(self, body):
        from .bridge import safe_relative
        place, paths = body.get("place"), body.get("paths")
        if not isinstance(place, str) or place not in self.config["places"]:
            raise ValueError("Unknown place")
        if type(body.get("flush", True)) is not bool:
            raise ValueError("flush must be true or false")
        if paths is not None:
            if (not isinstance(paths, list) or not 1 <= len(paths) <= WAIT_PATHS
                    or not all(isinstance(path, str) for path in paths)):
                raise ValueError(f"paths must list 1 to {WAIT_PATHS} files")
            paths = list(dict.fromkeys(safe_relative(path) for path in paths))
        return place, paths, _seconds(body, "timeout_seconds", 20, WAIT_SECONDS)

    def wait_probe(self, body):
        """The /wait answer as things are now. `flush` sends what is ready first; repeat with flush false."""
        place, paths, _ = self._wait_request(body)
        if paths is None:
            paths = [change["path"] for change in self.changes(place)["changes"]]
        if body.get("flush", True) and paths:
            self._flush_saves(place, paths)
        return self._wait_answer(place, paths, body)

    def _flush_saves(self, place, paths):
        if not self.config.get("auto_sync", False):
            return
        identities = {(place, path) for path in paths}
        try:
            self.mark_saved(identities)
            self.auto_sync(only=identities, pending_place=place)
        except sqlite3.OperationalError as error:
            from .bridge import index_busy
            if not index_busy(error):
                raise
        self.maintenance_wake.set()

    def wait(self, body, stopped=lambda: False):
        """Holds the request until every path is settled or the time ends. No lock is held while waiting."""
        started = time.monotonic()
        place, paths, limit = self._wait_request(body)
        if paths is None:
            paths = [change["path"] for change in self.changes(place)["changes"]]
        flush = body.get("flush", True)
        # queue: not handed to the editor yet. delivery: until the place was seen holding it. proof: comparing.
        spent, mark = {"queue": 0.0, "delivery": 0.0, "proof": 0.0}, started

        def passed(phase):
            nonlocal mark
            mark, before = time.monotonic(), mark
            spent[phase] += mark - before

        while True:
            seen = self.activity
            if flush and paths:
                self._flush_saves(place, paths)
                flush = False
                passed("queue")
            answer = self._wait_answer(place, paths, body)
            passed("proof")
            elapsed = mark - started
            if answer["done"] or elapsed >= limit or stopped():
                answer.update(timed_out=not answer["done"], elapsed_ms=round(elapsed * 1000),
                              spent_ms={phase: round(seconds * 1000) for phase, seconds in spent.items()})
                return answer
            self._wait_activity(seen, min(limit - elapsed, RECHECK_SECONDS))
            time.sleep(0.02)
            passed("queue" if any(item["state"] == "waiting" or item.get("operation_state") == "queued"
                                  for item in answer["files"]) else "delivery")

    def _other_files(self, place, paths, *, expected=None):
        """How many files besides these, which the place holds, are not in sync, and the first of them. A file counts by
        the rules of verify, and also while a wait on it would not confirm it. {"unknown": reason} when that cannot be
        told now."""
        if place not in self.local_files.places:
            return {"unknown": "starting"}
        with self.connect(durable=False) as connection:
            going = self.writes_going(connection, place)  # one can arrive while the files are compared
        until = time.monotonic() + OTHERS_SECONDS
        inventory, changes = self.differing_files(place, prove=True, until=until)
        if inventory["state"] != "current":
            return {"unknown": "updating" if inventory["state"] == "updating" else "not_observed"}
        if expected and inventory.get("revision") != expected[-1]:
            return {"unknown": "changed"}
        if changes is None:
            return {"unknown": "reading"}
        if any(row["path"] in paths for row in changes):
            return {"unknown": "changed"}
        with self.connect(durable=False) as connection:
            connection.execute("BEGIN")
            session, readiness = self._readiness(connection, place)
            # The named files and the rest are compared in separate read transactions.
            if expected and (readiness["state"] != "ready" or "updating" in readiness or
                             (session["session"], session["epoch"], session["inventory_id"],
                              self._revision(connection, place, session).get("revision")) != expected):
                return {"unknown": "changed"}
            stuck = {row["path"] for row in connection.execute(
                "SELECT path FROM autosync WHERE place=? AND state IN ('blocked','package')", (place,))}
            comparison = self._comparison(connection, place)
            # verify's rule: line endings alone are the same code while a later edit of the file is still sent
            rows = [{"path": row["path"], "state": row["state"]} for row in changes
                    if not row.get("line_endings_only") or row["state"] == "unbased" or row["path"] in stuck]
            # A write that already left the file can still reach the place, whatever the file holds now.
            pending = self._pending_operations(connection, place)
            going.update((path, row["state"]) for path, row in pending.items())
            if going.keys() & paths:
                return {"unknown": "changed"}
            # Without a script in the place it can reach nothing.
            rows += [{"path": path, "state": "uncertain" if going[path] == "uncertain" else "pending"}
                     for path in sorted(going.keys() - {row["path"] for row in rows})
                     if connection.execute("SELECT 1 FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()]
            # Equal text is no proof: the script was replaced, or an edit stored for the file needs a decision.
            conflicts = {row["path"] for row in self._deferred(connection, place) if row["state"] == "conflict"}
            doubtful = conflicts.union(stuck, comparison.replaced) - paths.union(row["path"] for row in rows)
            pause = self.outbound_pause(connection, place)
            for path in sorted(doubtful):
                if time.monotonic() >= until:
                    return {"unknown": "reading"}
                item = self._file_sync(connection, place, path, session, readiness, pause, pending)
                if path in conflicts or not item["confirmed"]:
                    rows.append({"path": path, "state": "blocked" if path in conflicts else item["state"]})
        seen = self.local_files.places.get(place, {})
        listed = {row["path"] for row in rows}
        rows += [{"path": path, "state": "missing_local"} for path in comparison.unbased
                 if path not in seen and path not in listed]
        return {"count": len(rows), "files": rows[:OTHERS_SHOWN]}

    def _wait_answer(self, place, paths, body=None):
        body = body or {}
        with self.path_batch(), self.connect(durable=False) as connection:
            # An echo changes both the script hash and the pending operation in one commit.
            connection.execute("BEGIN")
            session, readiness = self._readiness(connection, place)
            inventory = self._inventory(connection, place, session, readiness)
            pause = self.outbound_pause(connection, place)
            pending = self._pending_operations(connection, place, paths)
            files = [self._file_sync(connection, place, path, session, readiness, pause, pending) for path in paths]
            if body.get("details") is True:
                for item in files:
                    row = connection.execute("SELECT json_extract(metadata,'$.class') FROM scripts WHERE place=? AND path=?",
                                             (place, item["path"])).fetchone()
                    if row and row[0]:
                        item["class"] = row[0]
        counts = {"synced": 0, "waiting": 0, "blocked": 0}
        for item in files:
            final = item["state"] in FINAL_FILE_STATES and item["state"] != "waiting_for_editor"
            counts["synced" if item["confirmed"] else "blocked" if final else "waiting"] += 1
        answer = {"ok": True, "place": place, "done": all(item["state"] in FINAL_FILE_STATES for item in files),
                  "timed_out": False, "elapsed_ms": 0, "state": readiness["state"], "reason": readiness["reason"],
                  "inventory": inventory, "counts": counts, "files": files[:WAIT_PATHS]}
        if counts["synced"]:
            answer["inventory_id"] = session["inventory_id"]
        if len(files) > WAIT_PATHS:
            answer["files_omitted"] = len(files) - WAIT_PATHS
        if body.get("others") is True and files and all(item["confirmed"] for item in files):
            try:
                expected = session["session"], session["epoch"], session["inventory_id"], inventory.get("revision")
                answer["others"] = self._other_files(place, set(paths), expected=expected)
            except (OSError, ValueError, sqlite3.Error):  # a file nobody can read spoils no confirmation
                answer["others"] = {"unknown": "unreadable"}
        return answer

    def _file_sync(self, connection, place, path, session, readiness, pause, pending=None):
        """One file's answer. Only a ready place that holds the local text confirms it. Line endings are no other text
        while a later edit of the file would be sent."""
        from .bridge import digest, read_text, same_but_line_endings
        row = connection.execute("""SELECT s.hash,s.metadata,b.path IS NOT NULL AS based,
                a.state,a.detail,a.observed_hash,i.session AS bound_session,i.instance_id AS bound_instance,
                EXISTS(SELECT 1 FROM leases l WHERE l.place=w.place AND l.path=w.path) AS leased
            FROM (SELECT ? AS place, ? AS path) w
            LEFT JOIN scripts s ON s.place=w.place AND s.path=w.path
            LEFT JOIN file_bases b ON b.place=w.place AND b.path=w.path
            LEFT JOIN autosync a ON a.place=w.place AND a.path=w.path
            LEFT JOIN file_identities i ON i.place=w.place AND i.path=w.path""", (place, path)).fetchone()
        if pending is None:
            pending = self._pending_operations(connection, place, (path,))
        operation = pending.get(path)
        local_hash = None

        def answer(state, detail=""):
            return {"path": path, "state": state, "detail": detail, "operation_id": operation["id"] if operation else None,
                    **({"operation_state": operation["state"]} if operation else {}),
                    "local_sha256": local_hash, "studio_sha256": row["hash"], "confirmed": state == "synced"}

        try:
            local = read_text(self.work_file(place, path))
        except (OSError, UnicodeError, ValueError) as error:
            return answer("blocked", str(error))
        if local is not None:
            local_hash = digest(local)
        elif row["hash"] is None:
            return answer("missing", "No local file and no script in the place has this path")
        state = readiness["state"]
        if state == "offline":
            return answer("waiting_for_editor", readiness["reason"])
        if state != "ready":
            if state == "restart_required":
                return answer("blocked", readiness["reason"])
            return answer("pending" if operation else "waiting", readiness["reason"])
        if operation:
            if operation["state"] == "uncertain":
                return answer("blocked", "Delivery is uncertain; it is never sent again without a fresh observation")
            return answer("pending", "Awaiting Studio confirmation")
        if row["hash"] is None:
            if row["based"]:
                return answer("blocked", "The script is no longer in the place")
            if "updating" in readiness:
                return answer("waiting", "The list of scripts of the place is still arriving and does not have this one yet")
            return answer("local_only", "Exists only as a local file")
        if local is None:
            return answer("blocked", "The local file was deleted; that never deletes the script")
        noted = row["state"] if row["observed_hash"] == local_hash else None
        line_endings = (local_hash != row["hash"] and row["based"] and noted not in ("blocked", "package")
                        and same_but_line_endings(local, connection.execute(
                            "SELECT source FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()[0]))
        if local_hash == row["hash"] or line_endings:
            instance = json.loads(row["metadata"]).get("instance_id", "")
            if (row["bound_session"] is not None
                    and (row["bound_session"], row["bound_instance"]) != (session["session"], instance)):
                return answer("blocked" if noted == "blocked" else "waiting", row["detail"] or "Waiting to rebind this script")
            return {**answer("synced"), **({"line_endings_only": True} if line_endings else {})}
        if not row["based"]:
            return answer("unbased", "Differs from the place and has no recorded base; rebase it explicitly")
        if noted in ("blocked", "package", "held"):
            return answer(noted, row["detail"])
        if row["leased"]:
            return answer("held", "Checkout is holding this file; apply or release when ready")
        if pause["paused"]:
            return answer("blocked", "Outbound delivery is paused" + (f": {pause['reason']}" if pause["reason"] else ""))
        if self.waits_for_save(place):
            from .observer_save import EDITS_WAIT, SETTLE
            return answer("blocked", f"{EDITS_WAIT} {SETTLE}")
        if not self.config.get("auto_sync", False):
            return answer("blocked", "Automatic sync is off; send this file with apply")
        return answer("waiting", (row["detail"] if noted else "") or "Waiting to be sent")


class SaveClock:
    """Tells a finished save from a burst. A lone save is ready after SAVE_SETTLE_SECONDS of quiet; a file
    saved again within the configured debounce keeps the full wait. A debounce set above the shipped value is
    a request to wait longer, so nothing is shortened."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.primed = False
        self.saves = {}
        self.unread = {}
        self.retry = math.inf

    def tick(self, changed, now, unread=frozenset()):
        """`unread` are the changed files that did not open, usually for the instant an editor holds them. That is
        not a save yet, only a reason to look again soon."""
        changed = changed - unread
        self.unread = {identity: self.unread.get(identity, now) for identity in unread}
        recent = any(now - since < SHIPPED_DEBOUNCE_SECONDS for since in self.unread.values())
        self.retry = now + SAVE_SETTLE_SECONDS if recent else math.inf
        first, self.primed = not self.primed, True  # the first scan reports every file as changed
        debounce = self.workspace.config.get("sync_debounce_seconds", SHIPPED_DEBOUNCE_SECONDS)
        if first or not SAVE_SETTLE_SECONDS < debounce <= SHIPPED_DEBOUNCE_SECONDS:
            return
        for identity in changed:
            last = self.saves.get(identity, (-math.inf, None))[0]
            # Closer than the quiet time it is one save still being written, not a second one.
            burst = SAVE_SETTLE_SECONDS <= now - last < debounce
            self.saves[identity] = now, None if burst else now + SAVE_SETTLE_SECONDS
        ready = {identity for identity, (_, due) in self.saves.items() if due is not None and due <= now}
        for identity in ready:
            self.saves[identity] = self.saves[identity][0], None
        self.saves = {identity: save for identity, save in self.saves.items()
                      if save[1] is not None or now - save[0] < debounce}
        if ready:
            # The text seen by the last scan. The file may already hold half of the next save.
            with self.workspace.connect() as connection:
                for place, path, seen in connection.execute(
                        "SELECT place,path,observed_hash FROM autosync WHERE state='waiting'"):
                    if (place, path) in ready and seen:
                        self.workspace.ready_saves[place, path] = seen

    def due(self):
        """When the next save is ready or an unread file is worth another try, on the monotonic clock."""
        return min(self.retry, min((due for _, due in self.saves.values() if due is not None), default=math.inf))


class FolderWatch:
    """Tells which files under studio/<place>/Files were written, and sets `wake` for each save, on Windows and macOS.
    Everywhere else, and whenever this watch cannot tell, take() says that anything may have changed."""

    BUFFER = 65536  # bytes, the most a network folder accepts
    WRITTEN = 0.02  # editors truncate and then write: the second half lands before the scan reads it
    MODIFIED = 3
    EVERYTHING = None
    MISSES = 3  # marks in a row that never came back: this drive does not report changes
    # macOS tells of a write when the file is closed, and names only one of the paths of a file that has two.
    LOOK_AGAIN_SECONDS = 10
    CHECK_SECONDS = 1  # how often macOS is asked whether the folders are still the same ones

    def __init__(self, folders, wake):
        self.folders = [str(folder) for folder in folders]
        self.root = Path(folders[0]).parents[1]
        self.places = {Path(folder).parent.name.lower(): str(folder) for folder in folders}
        self.wake = wake
        self.active = False
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.changed = {}  # names per folder, or EVERYTHING when some were lost. Empty while nothing is watched.
        self.marks = {}
        self.numbers = itertools.count()
        self.missed = 0
        self.mac = sys.platform == "darwin"
        self.looked = {}  # when take() last said EVERYTHING on a Mac, per folder
        self.only_wakes = False

    def start(self):
        if os.name != "nt" and not self.mac:
            return False
        try:
            if self.mac:
                from . import mac_events
                mac_events._services()
            else:
                self.api = self._load()
        except (OSError, AttributeError, ImportError):
            return False
        self.active = True
        threading.Thread(target=self._run_mac if self.mac else self._run, daemon=True,
                         name="folder watch").start()
        return True

    def _run_mac(self):
        from . import mac_events
        stream, layout, saved = None, None, threading.Event()
        try:
            while not self.stopped.is_set():
                found = self._mac_layout()
                if found != layout:
                    if stream is not None:
                        stream.close()  # waits for a running notice, which takes the lock
                        stream = None
                    with self.lock:
                        self.changed = {}
                    layout = found
                    root, _, named, others = found
                    if root is not None:
                        linked = [other for other in others if not other.startswith(root + "/")]
                        stream = mac_events.Stream([root, *linked], self._mac_notice(root, others, saved))
                    with self.lock:
                        self.changed = dict.fromkeys(named, self.EVERYTHING)  # nobody told of what was written before
                    saved.set()
                if saved.wait(self.CHECK_SECONDS):
                    self.stopped.wait(self.WRITTEN)
                    saved.clear()
                    self.wake.set()
        except (OSError, AttributeError, ValueError):
            pass  # the timed scan takes over
        finally:
            self.active = False
            if stream is not None:
                stream.close()
            self._forget()

    def _mac_layout(self):
        """(studio/ as notices name it, which folder that is, the places they can name files of, the folders whose
        notices only wake). A place reached through a link is one of the last, and so is everything on a network disk."""
        from . import mac_events
        root, identity = mac_events.locate(self.root)
        if root is None:
            return None, None, (), ()
        believed = not self.only_wakes and mac_events.disk(root)[1]
        named, others = [], []
        for place, folder in self.places.items():
            path = mac_events.locate(folder)[0]
            if believed and (path is None or path.lower() == f"{root}/{place}/files".lower()):
                named.append(folder)
            elif path is not None:
                others.append(path)
        return root, identity, tuple(named), tuple(others)

    def _mac_notice(self, root, others, saved):
        from . import mac_events

        def notice(events):
            names, news = [], False
            for path, flags in events or ():
                if flags & mac_events.LOST:
                    events = None
                elif any(path == other or path.startswith(other + "/") for other in others):
                    news = True
                elif not path.startswith(root + "/") or "\\" in path[len(root):]:
                    events = None
                else:
                    named = flags & (mac_events.CREATED | mac_events.REMOVED | mac_events.RENAMED)
                    names.append((0 if named or not flags & mac_events.IS_DIR else self.MODIFIED,
                                  path[len(root) + 1:].replace("/", "\\")))
            if self._sort(None if events is None else names) or news:
                saved.set()
        return notice

    def take(self, folder):
        """The names written since the last call, relative to the folder. EVERYTHING when this watch cannot tell."""
        folder = str(folder)
        with self.lock:
            if folder not in self.changed:
                return self.EVERYTHING
            names, self.changed[folder] = self.changed[folder], set()
            if self.mac:
                now = time.monotonic()
                if not names and now - self.looked.get(folder, -math.inf) >= self.LOOK_AGAIN_SECONDS:
                    names = self.EVERYTHING
                if names is self.EVERYTHING:
                    self.looked[folder] = now
            return names

    def settle(self, timeout=0.5):
        """Whether take() already knows every change made before this call. The system reports changes in order but
        not at once, so this makes one of its own and waits for it to come back."""
        with self.lock:
            if not self.changed:
                return False
            name = f".workflow-mark-{os.getpid()}-{next(self.numbers)}"
            seen = self.marks[name] = threading.Event()
        try:
            gone = 0 if self.mac else os.O_TEMPORARY
            os.close(os.open(self.root / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | gone))
            if self.mac:
                os.unlink(self.root / name)
            settled = seen.wait(timeout)
        except OSError:
            settled = False
        with self.lock:
            del self.marks[name]
            self.missed = 0 if settled else self.missed + 1
            if self.missed >= self.MISSES and self.mac:
                self.only_wakes, self.changed = True, {}
            elif self.missed >= self.MISSES:
                self.stopped.set()
        return settled

    def _forget(self):
        with self.lock:
            self.changed = {}
            for seen in self.marks.values():
                seen.set()

    @staticmethod
    def _load():
        import ctypes
        from ctypes import wintypes as w
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, result, *arguments in (
                ("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE),
                ("CreateEventW", w.HANDLE, w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR),
                ("ReadDirectoryChangesW", w.BOOL, w.HANDLE, w.LPVOID, w.DWORD, w.BOOL, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID),
                ("GetOverlappedResult", w.BOOL, w.HANDLE, w.LPVOID, ctypes.POINTER(w.DWORD), w.BOOL),
                ("CancelIoEx", w.BOOL, w.HANDLE, w.LPVOID), ("CloseHandle", w.BOOL, w.HANDLE),
                ("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)):
            function = getattr(api, name)
            function.restype, function.argtypes = result, arguments
        return api

    def _run(self):
        opened, wake_at = None, math.inf
        try:
            while not self.stopped.is_set():
                if opened is None:
                    opened = _Folder.open(self.api, str(self.root), self.BUFFER)
                    if opened is None:  # the folder may be created later
                        self.stopped.wait(1)
                        continue
                    with self.lock:
                        self.changed = dict.fromkeys(self.places.values(), self.EVERYTHING)
                    wake_at = time.monotonic()
                # One second, so that a stop is noticed. Rounded up: a wait cut to 0 ms would spin until the time comes.
                seconds = min(1, max(0, wake_at - time.monotonic()))
                if self.api.WaitForSingleObject(opened.signal, math.ceil(seconds * 1000)) == 0:
                    names = opened.read()
                    # Listening again first, so that the next changes are kept by Windows while these are sorted.
                    alive = names is not _Folder.CLOSED and opened.listen()
                    if self._sort(names if alive else None) or not alive:
                        wake_at = min(wake_at, time.monotonic() + self.WRITTEN)
                    if not alive:
                        with self.lock:
                            self.changed = {}
                        opened.close()
                        opened = None
                if time.monotonic() >= wake_at:
                    wake_at = math.inf
                    self.wake.set()
        finally:
            self.active = False
            self._forget()
            if opened is not None:
                opened.close()

    def _sort(self, names):
        """Files each name under its place. True when a place has something new."""
        news = False
        with self.lock:
            if names is None:
                self.changed = dict.fromkeys(self.changed, self.EVERYTHING)
                names, news = self.marks, True
                names = [(0, name) for name in names]
            for action, name in names:
                if name in self.marks:
                    self.marks[name].set()
                    continue
                last = name.rpartition("\\")[2]
                script = last.lower().endswith(".luau")
                # A folder is reported as modified whenever something in it is, and that says nothing new.
                if not script and (last.startswith(".workflow-") or action == self.MODIFIED):
                    continue
                place, _, rest = name.partition("\\")
                folder = self.places.get(place.lower())
                if folder not in self.changed:
                    continue
                inner, _, relative = rest.partition("\\")
                if not rest or not relative and inner.lower() == "files":
                    self.changed[folder] = self.EVERYTHING  # the folder itself came, went or was replaced
                elif inner.lower() == "files" and self.changed[folder] is not self.EVERYTHING:
                    self.changed[folder].add(relative)
                elif inner.lower() != "files":
                    continue
                news = True
        return news


class _Folder:
    """One folder tree under ReadDirectoryChangesW. Changes made between two reads are kept by Windows."""

    CLOSED = object()

    @classmethod
    def open(cls, api, path, size):
        import ctypes
        # Listed and shared in every way, so that nobody is kept from renaming or deleting it.
        handle = api.CreateFileW(path, 0x1, 0x7, None, 3, 0x02000000 | 0x40000000, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            return None
        folder = cls()
        folder.api, folder.handle, folder.signal = api, handle, api.CreateEventW(None, True, False, None)
        folder.size, folder.buffer = size, (ctypes.c_uint32 * (size // 4))()  # Windows wants it aligned
        folder.overlapped = None
        if folder.signal and folder.listen():
            return folder
        folder.close()
        return None

    def listen(self):
        import ctypes

        class Overlapped(ctypes.Structure):
            _fields_ = [("internal", ctypes.c_size_t * 2), ("offset", ctypes.c_uint32 * 2), ("event", ctypes.c_void_p)]

        overlapped = Overlapped(event=self.signal)
        # Names, sizes and write times, in the whole tree.
        started = self.api.ReadDirectoryChangesW(self.handle, self.buffer, self.size, True, 0x1 | 0x2 | 0x8 | 0x10,
                                                 None, ctypes.byref(overlapped), None)
        self.overlapped = overlapped if started else None
        return bool(started)

    def read(self):
        """[(action, name)], None when Windows dropped changes, or CLOSED when it stopped reporting."""
        import ctypes
        import struct
        from ctypes import wintypes as w
        count = w.DWORD()
        if not self.api.GetOverlappedResult(self.handle, ctypes.byref(self.overlapped), ctypes.byref(count), True):
            return None if ctypes.get_last_error() == 1022 else self.CLOSED  # ERROR_NOTIFY_ENUM_DIR
        if not count.value:
            return None
        data, offset, names = ctypes.string_at(self.buffer, count.value), 0, []
        while True:
            following, action, length = struct.unpack_from("<III", data, offset)
            names.append((action, data[offset + 12:offset + 12 + length].decode("utf-16-le", "surrogatepass")))
            if not following:
                return names
            offset += following

    def close(self):
        import ctypes
        from ctypes import wintypes as w
        if self.overlapped is not None and self.api.CancelIoEx(self.handle, ctypes.byref(self.overlapped)):
            # The buffer belongs to Windows until the read ends.
            self.api.GetOverlappedResult(self.handle, ctypes.byref(self.overlapped), ctypes.byref(w.DWORD()), True)
        self.api.CloseHandle(self.handle)
        if self.signal:
            self.api.CloseHandle(self.signal)
