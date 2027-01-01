"""Private pipe adapter to the installed Workspace. No listener or credentials on this pipe."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path

_, _, package, recover = sys.argv
sys.path.insert(0, package)
from studioworkflow import bridge, code_identity
from studioworkflow.config import read_config

pipe = os.fdopen(os.dup(1), "wb")
with open(os.devnull, "wb") as sink:
    os.dup2(sink.fileno(), 1)
sys.stdout = sys.stderr


output_lock = threading.Lock()


def send(body):
    packet = json.dumps(body, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    with output_lock:
        pipe.write(packet)
        pipe.flush()


class Workspace(bridge.Workspace):
    # Only a listener with these endpoints embeds this adapter.
    instance_routes = "instances" in getattr(bridge, "ROUTES", ())

    def __init__(self, folder):
        path = folder / ".studio-workflow" / "core-helper.lock"
        if bridge.is_link(path):
            raise OSError("Unsafe helper lock")
        self._owner = path.open("a+b")
        try:
            bridge.lock_file(self._owner, blocking=False)
            super().__init__(folder)
        except BaseException:
            self._owner.close()
            raise
        self.pool_connections()
        self._issues = {}
        self._dirty = set()
        self._active = False
        self._force_scan = False
        self._rehash = False
        self._dirty_lock = threading.Lock()
        self._closed = threading.Event()
        self._recovery_wake = threading.Event()
        self._threads = []

    def _status(self, db, place=None, *, compact=False):
        if hasattr(self, "counters"):
            return super()._status(db, place, compact=compact)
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

    def schedule(self, pairs=(), full=False, rehash=False):
        with self._dirty_lock:
            self._dirty.update(pairs)
            self._active = True
            if full or rehash:
                self._force_scan = True
            self._rehash |= rehash
            if len(self._dirty) > 2048:
                self._force_scan = self._rehash = True
                self._dirty.clear()
        self.maintenance_wake.set()

    def idle(self):
        with self._dirty_lock:
            if self._dirty or self._active or self._force_scan:
                return False
        if any(item.get("state") in {"monitoring", "joining", "verifying_exit", "waiting_other_studio"}
               for item in self.reconnect_status.copy().values()):
            return False
        with self.connect() as db:
            return not db.execute("""
                SELECT EXISTS(SELECT 1 FROM sessions WHERE heartbeat>?)
                  OR EXISTS(SELECT 1 FROM operations WHERE state IN ('queued','delivered'))
                  OR EXISTS(SELECT 1 FROM autosync WHERE state='waiting')
            """, (time.time() - self.config["heartbeat_timeout_seconds"],)).fetchone()[0]

    def start(self):
        if self._threads:
            return
        for target in (self.scan, self.recover):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self):
        self._closed.set()
        self._recovery_wake.set()
        self.maintenance_wake.set()
        for thread in self._threads:
            thread.join()
        self.close()
        self._owner.close()

    def _signal_recovery(self, place):
        super()._signal_recovery(place)
        self._recovery_wake.set()

    def recover(self):
        from studioworkflow.bridge_recovery import Recovery

        class NoReconnect:
            def tick(self, place):
                pass

        schedule = bridge._RecoverySchedule(self, Recovery(self) if recover == "1" else NoReconnect())
        checkpoint = time.monotonic() + 300
        while not self._closed.is_set():
            self._recovery_wake.clear()
            if self._closed.is_set():
                break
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
            self._recovery_wake.wait(max(0.05, schedule.timeout(time.monotonic() + bridge.RECOVERY_INTERVAL)))

    def archive_saves(self, dirty, fingerprints):
        unread = set()
        tracked = hasattr(self, "_remember_files")
        for place, relative in dirty:
            try:
                path = self.work_file(place, relative)
                info = path.stat()
                old = fingerprints.get(str(path))
                fingerprint = bridge.bridge_files.seen_file(info) if tracked else (info.st_mtime_ns, info.st_size)
                checked = time.time_ns()
                source = bridge.read_text(path)
                if source is None:
                    continue
            except UnicodeDecodeError:
                if tracked:
                    with self.lock, self.connect() as db:
                        db.execute("DELETE FROM local_files WHERE place=? AND path=?", (place, relative))
                continue
            except (FileNotFoundError, NotADirectoryError, ValueError):
                continue
            except OSError:
                unread.add((place, relative))
                continue
            with self.lock, self.connect() as db:
                base = db.execute("SELECT source FROM file_bases WHERE place=? AND path=?",
                                  (place, relative)).fetchone()
                if not base:
                    continue
                # A second notification can also be an in-place save with the same file ID, size and time.
                if tracked and old == fingerprint and db.execute("""SELECT 1 FROM local_files
                        WHERE place=? AND path=? AND mtime=? AND size=? AND stamp=? AND hash=?""",
                        (place, relative, *fingerprint, bridge.digest(source))).fetchone():
                    continue
                if source != base["source"]:
                    hashed = self.archive(db, source) or bridge.digest(source)
                    if tracked or fingerprint != old:
                        self.event(db, place, relative, "local_saved", {"hash": hashed})
                else:
                    hashed = bridge.digest(source)
                if tracked:
                    record = self._record_file(db, place, relative, fingerprint, source, hashed, checked)
            if tracked:
                self._remember_files([record])
            fingerprints[str(path)] = fingerprint
        return unread

    def scan(self):
        fingerprints = {}
        saves = bridge.SaveClock(self)
        retry_at = float("inf")
        safety = report = next_active = 0
        backoff = 0.5
        while not self._closed.is_set():
            self.maintenance_wake.clear()
            if self._closed.is_set():
                break
            with self.recovery_lock:
                if self.recovery_events:
                    self._recovery_wake.set()
            with self._dirty_lock:
                dirty, self._dirty = self._dirty, set()
                full, self._force_scan = self._force_scan, False
                rehash, self._rehash = self._rehash, False
                active, self._active = self._active, False
            if rehash:
                fingerprints.clear()
            now = time.monotonic()
            requested = dirty
            try:
                with self.connect() as db:
                    live = db.execute("SELECT 1 FROM sessions WHERE heartbeat>? LIMIT 1",
                                      (time.time() - self.config["heartbeat_timeout_seconds"],)).fetchone()
                # A locked file can be released without another filesystem event.
                if retry_at <= now:
                    dirty.update(saves.unread)
                    retry_at = float("inf")
                changed = dirty
                unread = set()
                if full or now >= safety:
                    changed = set()
                    try:
                        changed = self.archive_local_changes(fingerprints)
                    except (OSError, ValueError):
                        # auto_sync records individual unreadable files as blocked.
                        pass
                    unread = self.unread_files(changed, fingerprints)
                    # A stat failure can hide even an explicitly reported path from the full scan.
                    unread.update(self.archive_saves(dirty - changed, fingerprints))
                    changed.update(dirty)
                    safety = time.monotonic() + 30
                    dirty = None if live else dirty.union(changed)
                    self._issues.clear()
                elif dirty:
                    unread = self.archive_saves(dirty, fingerprints)
                    for place, _ in dirty:
                        self._issues.pop(place, None)
                settled = saves.due() <= now
                unread.update(saves.unread.keys() - changed)
                saves.tick(changed, now, unread)
                # Unrelated wakes must not keep postponing an outstanding retry.
                if unread:
                    retry_at = min(retry_at, saves.retry, now + (1 if live else bridge.IDLE_TICK_SECONDS))
                else:
                    retry_at = float("inf")
                if dirty is None or dirty or active or settled or now >= next_active:
                    if hasattr(self, "deliver_deferred"):
                        self.deliver_deferred()
                    due = self.auto_sync(only=dirty)
                    delay = 1 if due is None else max(0.02, min(1, due - time.time()))
                    next_active = time.monotonic() + (delay if live else bridge.IDLE_TICK_SECONDS)
                if now >= report:
                    self.write_sync_status()
                    report = time.monotonic() + 5
                backoff = 0.5
            except Exception:
                # A full scan alone can miss a same-size replacement with its timestamp preserved.
                self.schedule(requested, full=True, rehash=rehash)
                self._closed.wait(backoff)
                backoff = min(30, backoff * 2)
                continue
            deadline = min(next_active, report, safety, retry_at, saves.due())
            self.maintenance_wake.wait(max(0.01, deadline - time.monotonic()))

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
    if action == "init":
        return {"code": code_identity(), "port": ws.config["port"],
                "instance_routes": ws.instance_routes,
                "installation_id": ws.config["installation_id"],
                "minimum_observer_protocol": ws.config["minimum_observer_protocol"],
                "timeout": ws.config["heartbeat_timeout_seconds"],
                "places": {name: v["place_id"] for name, v in ws.config["places"].items()}}
    if action != "bind_failure":
        ws.start()
    if action == "start":
        return {"ok": True}
    elif action == "bind_failure":
        from studioworkflow.bridge_ports import _report
        path = ws.state / "bridge_bind_failed.json"
        if not bridge.is_link(path) and (not path.exists() or path.stat().st_nlink == 1):
            report = _report(ws.config["port"], request["errno"], time.time())
            report.update(pid=request["pid"], installation_id=ws.config["installation_id"])
            bridge.atomic_write(path, json.dumps(report))
    elif action == "status":
        return ws.status(request.get("place"), compact=request.get("compact", False))
    elif action == "instance_client":
        from studioworkflow import bridge_instances
        return bridge_instances.client(ws, request["path"], request["payload"])
    elif action == "scan":
        ws.schedule(map(tuple, request["paths"]), request["full"], request.get("rehash", False))
    elif action == "probe":
        body = request["payload"]
        if body.get("paths") is None and hasattr(ws, "_wait_answer"):
            # The response is capped at 200 files. Keep the entire initial selection off the wire.
            place, _, _ = ws._wait_request(body)
            paths = request.get("wait_paths")
            first = paths is None
            if first:
                paths = [change["path"] for change in ws.changes(place)["changes"]]
                if paths and body.get("flush", True):
                    ws._flush_saves(place, paths)
            options = (body,) if hasattr(ws, "_other_files") else ()
            answer = ws._wait_answer(place, paths, *options)
            return dict(answer, _wait_paths=paths) if first else answer
        return getattr(ws, "wait_probe", ws.probe)(body)
    elif action == "poll_probe":
        if hasattr(ws, "poll_probe"):
            return ws.poll_probe(request["payload"])
        return {"fallback": True}
    elif action == "disconnect_hint":
        if hasattr(ws, "poll_closed"):
            ws.poll_closed(request["place"], request["session"], request["epoch"])
        else:
            ws._signal_recovery(request["place"])
    elif action == "wake":
        ws.schedule()
        if hasattr(ws, "wake"):
            return ws.wake({"place": request["place"]})
    else:
        payload = request["payload"]
        version = payload.get("protocol_version", 1)
        if type(version) is int and version >= 2:
            client = ()
            if hasattr(ws, "resolve_client"):
                client = (ws.resolve_client(action, payload, request["peer"][1], ws.config["port"]),)
            result = ws.try_receive(action, payload, *client)
            if result is None:
                return {"ok": True, "retry": True, "retry_after_seconds": 0.2}
        else:
            result = ws.receive(action, payload)
        if action in ("/changes", "/snapshot/finish", "/operation/result", "/operation/results"):
            ws.schedule(full=action == "/snapshot/finish")
        return result
    return {"ok": True}


class StudioBroker:
    def __init__(self):
        self.lock = threading.Lock()
        self.proxy = self.generation = None

    def close(self):
        if self.proxy:
            self.proxy.close()
        self.proxy = self.generation = None

    def request(self, request):
        from studioworkflow.studio import StudioMCP, StudioMCPError, studio_mcp_command
        with self.lock:
            deadline = request["deadline"]
            if deadline <= time.monotonic():
                return {"ok": False, "reason": "expired"}
            if self.proxy and (self.proxy.closed or self.proxy.failure or self.proxy.process.poll() is not None):
                self.close()
            method = request["method"]
            if method == "open":
                if not self.proxy:
                    command = studio_mcp_command()
                    if not command:
                        return {"ok": False, "reason": "not_installed"}
                    proxy = StudioMCP(command, timeout=120)
                    proxy.deadline = deadline
                    self.proxy = proxy.__enter__()
                    self.generation = secrets.token_hex(16)
                return {"ok": True, "generation": self.generation}
            if not self.proxy or request["generation"] != self.generation:
                return {"ok": False, "reason": "session_changed"}
            params = request["params"]
            if method == "tools/call":
                if params.get("name") != "list_roblox_studios" and not params.get("arguments", {}).get("studio_id"):
                    return {"ok": False, "reason": "missing_target"}
            elif method != "tools/list":
                return {"ok": False, "reason": "unsupported_method"}
            self.proxy.deadline = deadline
            try:
                return {"ok": True, "result": self.proxy.request(method, params)}
            except StudioMCPError:
                return {"ok": False, "reason": "studio_rejected"}
            except Exception:
                self.close()
                return {"ok": False, "reason": "studio_unconfirmed"}


workspaces = {}
locks = {}
studio = StudioBroker()


class PackageChanged(Exception):
    pass


def handle(packet):
    root, request = packet["root"], packet["request"]
    action = request["action"]
    if action == "identity":
        return dict(code_identity(), instance_routes=Workspace.instance_routes)
    if action == "studio":
        return studio.request(request)
    if action == "idle":
        return {"idle": all(ws.idle() for ws in list(workspaces.values()))}
    if action == "busy":
        # The activity table has its own lock. No receipt, transaction or source delivery.
        ws = workspaces.get(root)
        if ws is not None:
            ws.note_busy_request("/heartbeat", request["payload"])
        return {"ok": True}
    with locks.setdefault(root, threading.Lock()):
        if action == "close":
            ws = workspaces.pop(root, None)
            if ws:
                ws.stop()
            return {"ok": True}
        ws = workspaces.get(root)
        if ws is None:
            binding = request.get("binding")
            if binding:
                config = read_config(Path(root))
                if (binding["installation_id"] != config["installation_id"]
                        or binding["port"] != config["port"]
                        or binding["timeout"] != config["heartbeat_timeout_seconds"]
                        or binding["places"] != {k: v["place_id"] for k, v in config["places"].items()}
                        or binding["minimum_observer_protocol"] != config["minimum_observer_protocol"]):
                    raise ValueError("Workspace or installation changed. Restart the bridge.")
                if binding["code"]["fingerprint"] != code_identity()["fingerprint"]:
                    raise PackageChanged
            ws = Workspace(Path(root))
            if binding and ws.config != config:
                ws.stop()
                raise ValueError("Workspace changed while opening. Restart the bridge.")
            workspaces[root] = ws
        return dispatch(ws, request)


def respond(packet):
    try:
        send({"id": packet["id"], "status": 200, "body": handle(packet)})
    except PackageChanged:
        send({"id": packet["id"], "status": 410, "body": {"error": "Bridge package changed"}})
    except (ValueError, TypeError, KeyError) as exc:
        status = 400 if packet["request"]["action"] in ("probe", "poll_probe", "instance_client") else 409
        send({"id": packet["id"], "status": status, "body": {"error": str(exc)}})
    except Exception:
        send({"id": packet["id"], "status": 500, "body": {"error": "Workspace operation failed"}})


try:
    with ThreadPoolExecutor(max_workers=8) as workers, ThreadPoolExecutor(max_workers=1) as broker:
        try:
            for raw in sys.stdin.buffer:
                packet = json.loads(raw)
                executor = broker if packet["request"]["action"] == "studio" else workers
                executor.submit(respond, packet)
        finally:
            # If the daemon died there is no reaper left to release a wedged helper's locks.
            drain = threading.Timer(150, os._exit, args=(1,))
            drain.daemon = True
            drain.start()
finally:
    studio.close()
    for workspace in workspaces.values():
        workspace.stop()
