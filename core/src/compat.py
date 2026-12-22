"""Private pipe adapter to the installed Workspace. No listener or credentials on this pipe."""

import json
import sys
import threading
import time
from pathlib import Path

_, _, package, root, recover = sys.argv
sys.path.insert(0, package)
from studioworkflow import bridge, code_identity

pipe = sys.stdout.buffer
sys.stdout = sys.stderr


def send(body):
    pipe.write(json.dumps(body, ensure_ascii=False, allow_nan=False).encode() + b"\n")
    pipe.flush()


class Workspace(bridge.Workspace):
    def __init__(self, folder):
        super().__init__(folder)
        self.pool_connections()
        self._issues = {}
        self._dirty = set()
        self._active = False
        self._force_scan = False
        self._dirty_lock = threading.Lock()
        self._closed = threading.Event()
        self._threads = []

    def _status(self, db, place=None, *, compact=False):
        result = super()._status(db, place, compact=True)
        if compact:
            return result
        for name, item in result.items():
            row = db.execute("SELECT * FROM core_counts WHERE place=?", (name,)).fetchone()
            session, readiness = self._readiness(db, name)
            pause = self.outbound_pause(db, name)
            eligible = row["eligible"]
            ambiguous = row["total"] - eligible
            revision, issues = self._issues.get(name, (None, []))
            if revision != row["revision"]:
                issues = self._sync_issues(db, name)
                self._issues[name] = (row["revision"], issues)
            item.update(readiness, scripts=row["total"], transport="local-plugin",
                        editable_scripts=eligible if readiness["state"] == "ready" and not pause["paused"] else 0,
                        guid_identified_scripts=row["identified"], ambiguous_scripts=ambiguous,
                        auto_sync=self.config["auto_sync"], sync_pending=item.get("sync_pending", 0),
                        sync_issues=issues, outbound_paused=pause["paused"], pause_reason=pause["reason"],
                        last_full_snapshot=session["last_snapshot"] if session else None,
                        protocol_version=session["protocol_version"] if session else None,
                        restart_required=item.get("restart_required", False))
            item.update(bridge._observer_diagnostics(self.state, name, self.config["places"][name]["place_id"], session))
            if name in self.reconnect_status:
                item["auto_reconnect"] = {key: value for key, value in self.reconnect_status[name].copy().items()
                                          if key != "next_check_monotonic"}
            if not session:
                continue
            if "capabilities" in session.keys():
                item["capabilities"] = json.loads(session["capabilities"] or "[]")
            if session["session"].startswith("tc"):
                continue
            if "client_pid" in session.keys() and session["client_pid"] and session["client_started"]:
                item["studio_process"] = {"pid": session["client_pid"], "started": session["client_started"]}
            if bridge._release_version(session["plugin_version"]):
                item["plugin_version"] = session["plugin_version"]
            if ambiguous:
                item["identity_warning"] = (f"{ambiguous} scripts lack an unambiguous identity and cannot receive edits. "
                                            "Check verify_sync.")
            code, at = session["plugin_transport_error"], session["plugin_error_reported"]
            if item["state"] != "ready" and code in bridge._PLUGIN_ERRORS and at and 0 < at <= time.time():
                age = int(time.time() - at)
                item.update(plugin_transport_error=code, plugin_error_reported_seconds_ago=age)
                item["reason"] += f". Last plugin transport error reported {bridge._span(age)} ago: {code}"
        return result

    def schedule(self, pairs=(), full=False):
        with self._dirty_lock:
            self._dirty.update(pairs)
            self._active = True
            if full or len(self._dirty) > 2048:
                self._force_scan = True
                self._dirty.clear()
        self.maintenance_wake.set()

    def start(self):
        for target in ([self.scan, self.recover] if recover == "1" else [self.scan]):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self):
        self._closed.set()
        self.maintenance_wake.set()
        for thread in self._threads:
            thread.join(timeout=2)
        self.close()

    def recover(self):
        from studioworkflow.bridge_recovery import Recovery
        schedule = bridge._RecoverySchedule(self, Recovery(self))
        checkpoint = time.monotonic() + 300
        while not self._closed.is_set():
            try:
                schedule.tick()
                if time.monotonic() >= checkpoint:
                    checkpoint = time.monotonic() + 300
                    self.compact_index(time.time())
                    for name, status in self.status(compact=True).items():
                        if status["state"] == "ready" and not self._closed.is_set():
                            self.checkpoint(name)
            except Exception:
                pass
            self._closed.wait(max(0.05, schedule.timeout(time.monotonic() + 0.5)))

    def archive_saves(self, dirty, fingerprints):
        for place, relative in dirty:
            try:
                path = self.work_file(place, relative)
                info = path.stat()
                old = fingerprints.get(str(path))
                fingerprint = info.st_mtime_ns, info.st_size
                source = bridge.read_text(path)
                if source is None:
                    continue
            except (OSError, UnicodeError, ValueError):
                continue
            with self.lock, self.connect() as db:
                base = db.execute("SELECT source FROM file_bases WHERE place=? AND path=?",
                                  (place, relative)).fetchone()
                if not base:
                    continue
                if source != base["source"]:
                    self.archive(db, source)
                    if fingerprint != old:
                        self.event(db, place, relative, "local_saved", {"hash": bridge.digest(source)})
            fingerprints[str(path)] = fingerprint

    def scan(self):
        fingerprints = {}
        safety = report = next_active = 0
        backoff = 0.5
        while not self._closed.is_set():
            self.maintenance_wake.clear()
            with self._dirty_lock:
                dirty, self._dirty = self._dirty, set()
                full, self._force_scan = self._force_scan, False
                active, self._active = self._active, False
            now = time.monotonic()
            try:
                if full or now >= safety:
                    try:
                        self.archive_local_changes(fingerprints)
                    except (OSError, ValueError):
                        # auto_sync records individual unreadable files as blocked.
                        pass
                    safety = time.monotonic() + 30
                    dirty = None
                    self._issues.clear()
                elif dirty:
                    self.archive_saves(dirty, fingerprints)
                    for place, _ in dirty:
                        self._issues.pop(place, None)
                if dirty is None or active or now >= next_active:
                    due = self.auto_sync(only=dirty)
                    next_active = time.monotonic() + (1 if due is None else max(0.02, min(1, due - time.time())))
                if now >= report:
                    self.write_sync_status()
                    report = time.monotonic() + 5
                backoff = 0.5
            except Exception:
                self.schedule(full=True)
                self._closed.wait(backoff)
                backoff = min(30, backoff * 2)
                continue
            self.maintenance_wake.wait(max(0.01, min(next_active, report, safety) - time.monotonic()))

    def probe(self, payload):
        place = payload["place"]
        paths = payload.get("paths")
        if paths is None:
            paths = {change["path"] for change in self.changes(place)["changes"]}
            with self.connect() as db:
                paths.update(row["path"] for row in db.execute("""
                    SELECT path FROM operations WHERE place=? AND (state IN ('queued','delivered','uncertain')
                    OR (state='applied' AND observed=0))""", (place,)))
            paths = sorted(paths)
        paths = list(dict.fromkeys(bridge.safe_relative(p) for p in paths))
        for path in paths:
            if not path.endswith(".luau"):
                raise ValueError("Expected a script path")
            self.work_file(place, path)
        if paths and payload.get("flush", True):
            self.flush(place, paths)
        with self.connect() as db:
            db.execute("BEGIN")
            _, readiness = self._readiness(db, place)
            state = readiness["state"]
            files = [self.file_status(db, place, path, state) for path in paths]
        waiting = sum(f["state"] in ("waiting", "pending") for f in files)
        synced = sum(f["confirmed"] for f in files)
        return {"ok": True, "place": place, "state": state, "reason": readiness["reason"], "files": files,
                "done": not waiting and state not in ("refreshing", "play"),
                "counts": {"synced": synced, "waiting": waiting, "blocked": len(files) - synced - waiting}}

    def flush(self, place, paths):
        if not self.config["auto_sync"]:
            return
        self.auto_sync(only={(place, p) for p in paths})
        with self.connect() as db:
            waiting = [(p, row["observed_hash"]) for p in paths if (row := db.execute(
                "SELECT observed_hash FROM autosync WHERE place=? AND path=? AND state='waiting'",
                (place, p)).fetchone()) and row["observed_hash"]]
        for path, expected in waiting:
            try:
                self.queue_apply(place, path, automatic=True, expected_hash=expected)
            except (bridge.WorkspaceUnavailable, ValueError):
                continue

    def file_status(self, db, place, path, state):
        local = bridge.read_text(self.work_file(place, path))
        digest = bridge.digest(local) if local is not None else None
        remote = db.execute("SELECT hash FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()
        studio = remote["hash"] if remote else None
        op = db.execute("""SELECT id,state FROM operations WHERE place=? AND path=? AND
            (state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0))
            ORDER BY created DESC LIMIT 1""", (place, path)).fetchone()
        sync = db.execute("SELECT * FROM autosync WHERE place=? AND path=?", (place, path)).fetchone()
        detail = ""
        if op and op["state"] == "uncertain":
            status, detail = "blocked", "Delivery is uncertain. Wait for confirmation."
        elif state in ("offline", "restart_required"):
            status = "waiting_for_editor"
        elif state != "ready":
            status = "waiting"
        elif op:
            status = "pending"
        elif digest is not None and digest == studio:
            status = "synced"
        elif sync and sync["state"] in ("held", "blocked", "package"):
            status, detail = sync["state"], sync["detail"]
        elif studio is None:
            status = "local_only" if digest else "missing"
        elif local is None:
            status = "missing"
        elif not db.execute("SELECT 1 FROM file_bases WHERE place=? AND path=?", (place, path)).fetchone():
            status = "unbased"
        elif db.execute("SELECT 1 FROM leases WHERE place=? AND path=?", (place, path)).fetchone():
            status = "held"
        else:
            status = "waiting"
        return {"path": path, "state": status, "detail": detail, "operation_id": op["id"] if op else None,
                "local_sha256": digest, "studio_sha256": studio, "confirmed": status == "synced"}


def dispatch(ws, request):
    action = request["action"]
    if action == "start":
        ws.start()
    elif action == "bind_failure":
        from studioworkflow.bridge_ports import _report
        path = ws.state / "bridge_bind_failed.json"
        if not bridge.is_link(path) and (not path.exists() or path.stat().st_nlink == 1):
            report = _report(ws.config["port"], request["errno"], time.time())
            report.update(pid=request["pid"], installation_id=ws.config["installation_id"])
            bridge.atomic_write(path, json.dumps(report))
    elif action == "status":
        return ws.status(request.get("place"), compact=request.get("compact", False))
    elif action == "scan":
        ws.schedule(map(tuple, request["paths"]), request["full"])
    elif action == "probe":
        return ws.probe(request["payload"])
    elif action == "disconnect_hint":
        ws._signal_recovery(request["place"])
    elif action == "wake":
        ws.schedule()
    else:
        payload = request["payload"]
        version = payload.get("protocol_version", 1)
        if type(version) is int and version >= 2:
            result = ws.try_receive(action, payload)
            if result is None:
                return {"ok": True, "retry": True, "retry_after_seconds": 0.2}
        else:
            result = ws.receive(action, payload)
        if action in ("/changes", "/snapshot/finish", "/operation/result", "/operation/results"):
            ws.schedule(full=action == "/snapshot/finish")
        return result
    return {"ok": True}


workspace = Workspace(Path(root))
send({"code": code_identity(), "port": workspace.config["port"],
      "timeout": workspace.config["heartbeat_timeout_seconds"],
      "places": {name: v["place_id"] for name, v in workspace.config["places"].items()}})
try:
    for raw in sys.stdin.buffer:
        request = json.loads(raw)
        try:
            send({"status": 200, "body": dispatch(workspace, request)})
        except (ValueError, TypeError, KeyError) as exc:
            send({"status": 400 if request["action"] == "probe" else 409, "body": {"error": str(exc)}})
        except Exception:
            send({"status": 500, "body": {"error": "Workspace operation failed"}})
finally:
    workspace.stop()
