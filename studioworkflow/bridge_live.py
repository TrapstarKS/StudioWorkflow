"""How a save reaches Studio without waiting for a timer: the plugin's long poll, /wait and the save watch."""

from __future__ import annotations

import json
import math
import os
import secrets
import sqlite3
import sys
import threading
import time


CAPABILITIES = ("manifest", "operation_batch", "poll")
ROUTES = ["poll", "wait", "wake"]
POLL_SECONDS = 6  # the plugin gives its request 8
WAIT_SECONDS = 25
WAIT_PATHS = 200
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

    @staticmethod
    def accepted_capabilities(payload):
        """What this bridge grants of the plugin's list. A Team Create observer does not negotiate."""
        asked = payload.get("capabilities")
        if (payload.get("protocol_version") != 3 or str(payload.get("session")).startswith("tc")
                or not isinstance(asked, list)):
            return []
        return [name for name in CAPABILITIES if name in asked]

    @staticmethod
    def session_capabilities(session):
        """Tolerates a row from an index that no bridge with this column has opened yet."""
        if not session or "capabilities" not in session.keys():
            return []
        return json.loads(session["capabilities"])

    def work_generation(self, connection, place):
        """A number that changes when the plugin has something to fetch. It lives in this process only."""
        session = connection.execute("SELECT expected<0 AS stale FROM sessions WHERE place=?", (place,)).fetchone()
        # Rows are never deleted from these tables, so a higher rowid is a newer request.
        queued = connection.execute("SELECT max(rowid) FROM operations WHERE place=? AND state='queued'",
                                    (place,)).fetchone()[0] or 0
        export = connection.execute("SELECT max(rowid) FROM package_exports WHERE place=? AND state='requested'",
                                    (place,)).fetchone()[0] or 0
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
        row = connection.execute("SELECT * FROM sessions WHERE place=?", (place,)).fetchone()
        current = self.work_generation(connection, place)
        if (not row or (row["session"], row["epoch"]) != (session, epoch)
                or time.time() - row["heartbeat"] >= self.config["heartbeat_timeout_seconds"]):
            return {"ok": True, "work": True, "generation": current, "stale": True}
        if "poll" not in self.session_capabilities(row):
            raise ValueError("Poll was not negotiated")
        with self.work:
            # The number a plugin brings from another process can equal ours and still say nothing.
            first, self.polled[place] = self.polled.get(place) != session, session
        return {"ok": True, "work": first or current != generation, "generation": current, "epoch": epoch}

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
        return self._wait_answer(place, paths)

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
        while True:
            seen = self.activity
            if flush and paths:
                self._flush_saves(place, paths)
                flush = False
            answer = self._wait_answer(place, paths)
            elapsed = time.monotonic() - started
            if answer["done"] or elapsed >= limit or stopped():
                answer.update(timed_out=not answer["done"], elapsed_ms=round(elapsed * 1000))
                return answer
            self._wait_activity(seen, min(limit - elapsed, RECHECK_SECONDS))
            time.sleep(0.02)

    def _wait_answer(self, place, paths):
        with self.path_batch(), self.connect(durable=False) as connection:
            # An echo changes both the script hash and the pending operation in one commit.
            connection.execute("BEGIN")
            session, readiness = self._readiness(connection, place)
            pause = self.outbound_pause(connection, place)
            files = [self._file_sync(connection, place, path, session, readiness, pause) for path in paths]
        counts = {"synced": 0, "waiting": 0, "blocked": 0}
        for item in files:
            final = item["state"] in FINAL_FILE_STATES and item["state"] != "waiting_for_editor"
            counts["synced" if item["confirmed"] else "blocked" if final else "waiting"] += 1
        answer = {"ok": True, "place": place, "done": all(item["state"] in FINAL_FILE_STATES for item in files),
                  "timed_out": False, "elapsed_ms": 0, "state": readiness["state"], "reason": readiness["reason"],
                  "counts": counts, "files": files[:WAIT_PATHS]}
        if counts["synced"]:
            answer["inventory_id"] = session["inventory_id"]
        if len(files) > WAIT_PATHS:
            answer["files_omitted"] = len(files) - WAIT_PATHS
        return answer

    def _file_sync(self, connection, place, path, session, readiness, pause):
        """One file's answer. Only a ready place that holds exactly the local text confirms it."""
        from .bridge import digest, read_text
        row = connection.execute("""SELECT s.hash,s.metadata,b.path IS NOT NULL AS based,
                a.state,a.detail,a.observed_hash,i.session AS bound_session,i.instance_id AS bound_instance,
                EXISTS(SELECT 1 FROM leases l WHERE l.place=w.place AND l.path=w.path) AS leased
            FROM (SELECT ? AS place, ? AS path) w
            LEFT JOIN scripts s ON s.place=w.place AND s.path=w.path
            LEFT JOIN file_bases b ON b.place=w.place AND b.path=w.path
            LEFT JOIN autosync a ON a.place=w.place AND a.path=w.path
            LEFT JOIN file_identities i ON i.place=w.place AND i.path=w.path""", (place, path)).fetchone()
        operation = connection.execute("""SELECT id,state FROM operations WHERE place=? AND path=? AND
            (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0))
            ORDER BY created DESC LIMIT 1""", (place, path)).fetchone()
        local_hash = None

        def answer(state, detail=""):
            return {"path": path, "state": state, "detail": detail, "operation_id": operation["id"] if operation else None,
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
            return (answer("blocked", "The script is no longer in the place") if row["based"]
                    else answer("local_only", "Exists only as a local file"))
        if local is None:
            return answer("blocked", "The local file was deleted; that never deletes the script")
        noted = row["state"] if row["observed_hash"] == local_hash else None
        if local_hash == row["hash"]:
            instance = json.loads(row["metadata"]).get("instance_id", "")
            if (row["bound_session"] is not None
                    and (row["bound_session"], row["bound_instance"]) != (session["session"], instance)):
                return answer("blocked" if noted == "blocked" else "waiting", row["detail"] or "Waiting to rebind this script")
            return answer("synced")
        if not row["based"]:
            return answer("unbased", "Differs from the place and has no recorded base; rebase it explicitly")
        if noted in ("blocked", "package", "held"):
            return answer(noted, row["detail"])
        if row["leased"]:
            return answer("held", "Checkout is holding this file; apply or release when ready")
        if pause["paused"]:
            return answer("blocked", "Outbound delivery is paused" + (f": {pause['reason']}" if pause["reason"] else ""))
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
        ready = [identity for identity, (_, due) in self.saves.items() if due is not None and due <= now]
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
    """Sets `wake` as soon as something under the folders is written. Windows and macOS. Everywhere else, and
    for a folder that cannot be watched, the timed scan still finds the save."""

    HANDLES = 64  # WaitForMultipleObjects takes no more

    def __init__(self, folders, wake):
        self.folders = [str(folder) for folder in folders][:self.HANDLES]
        self.wake = wake
        self.active = False
        self.stopped = threading.Event()

    def start(self):
        mac = sys.platform == "darwin"
        if os.name != "nt" and not mac:
            return False
        try:
            if mac:
                from . import mac_events
                mac_events._services()
            else:
                self.api = self._load()
        except (OSError, AttributeError, ImportError):
            return False
        self.active = True
        threading.Thread(target=self._run_mac if mac else self._run, daemon=True).start()
        return True

    def _run_mac(self):
        from . import mac_events
        try:
            mac_events.watch(self.folders, self.wake, self.stopped)
        except (OSError, AttributeError, ValueError):
            pass  # the timed scan takes over
        finally:
            self.active = False

    @staticmethod
    def _load():
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.FindFirstChangeNotificationW.argtypes = wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD
        api.FindFirstChangeNotificationW.restype = wintypes.HANDLE
        for function in (api.FindNextChangeNotification, api.FindCloseChangeNotification):
            function.argtypes = (wintypes.HANDLE,)
            function.restype = wintypes.BOOL
        api.WaitForMultipleObjects.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                               wintypes.DWORD)
        api.WaitForMultipleObjects.restype = wintypes.DWORD
        return api

    def _open(self, folder):
        # Names, sizes and write times, in the whole tree. The first change signals the handle.
        handle = self.api.FindFirstChangeNotificationW(folder, True, 0x1 | 0x2 | 0x8 | 0x10)
        return None if handle in (None, 0, 2 ** 64 - 1, 2 ** 32 - 1) else handle

    def _run(self):
        from ctypes import wintypes
        handles = {}
        try:
            while not self.stopped.is_set():
                for folder in self.folders:
                    if folder not in handles and (handle := self._open(folder)) is not None:
                        handles[folder] = handle
                if not handles:
                    self.stopped.wait(1)
                    continue
                names = list(handles)
                array = (wintypes.HANDLE * len(names))(*(handles[name] for name in names))
                # One second, so a folder created later is picked up and a stop is noticed.
                signalled = self.api.WaitForMultipleObjects(len(names), array, False, 1000)
                if signalled == 0x102:
                    continue
                if not 0 <= signalled < len(names):
                    break
                # Editors truncate and then write: let the second half land before the scan reads it.
                time.sleep(0.02)
                name = names[signalled]
                if not self.api.FindNextChangeNotification(handles[name]):
                    self.api.FindCloseChangeNotification(handles.pop(name))
                self.wake.set()
        finally:
            self.active = False
            for handle in handles.values():
                self.api.FindCloseChangeNotification(handle)
