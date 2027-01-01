"""Keep one local bridge server running for a workspace."""

from __future__ import annotations

import builtins
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import errno
import json
import hmac
import math
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time

from . import __version__, bridge_instances, detached
from .bridge import FAILURE_PHASES, atomic_write, index_busy, is_link, lock_file
from .bridge_ports import bind_failure
from .installation import module_environment


MAX_LOG_BYTES = 5_000_000
SUPERVISOR_PID = "STUDIOWORKFLOW_SUPERVISOR_PID"
RESTART_DELAY = 5
POLL_INTERVAL = 0.5
CHILD_WAIT = 8
READER_WAIT = 2
TASKKILL_TIMEOUT = 2
DEFAULT_CORE = "python"
CRASH_WINDOW = 600
HEALTH_INTERVAL = 15


def _requested_core(workspace):
    return workspace.config.get("core", DEFAULT_CORE)


class SelectiveStopError(RuntimeError):
    """Shutdown failed after accepting this installation's stop request."""


class StartupError(RuntimeError):
    """A child could not start. Other projects may keep running."""


@contextmanager
def _stop_guard(path, *, wait=True):
    # Serialize publication with taking the lifetime lock and clearing a stale request.
    with path.with_name("supervisor.stop.lock").open("a+b") as guard:
        deadline = time.monotonic() + POLL_INTERVAL
        while True:
            try:
                lock_file(guard, blocking=False)
                break
            except BlockingIOError as error:
                if not wait:
                    yield False
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Supervisor stop lock is busy") from error
                time.sleep(min(remaining, 0.01))
        yield True


STOP_COMMANDS = ("stop", "update", "uninstall")


def request_stop(path, installation_id, *, command="stop"):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _stop_guard(path):
        # Older supervisors expect the marker to contain only the installation ID.
        atomic_write(path, installation_id)
        try:
            marker = _matching_stop(path, installation_id)
            if marker and command in STOP_COMMANDS:
                atomic_write(path.with_suffix(".origin"), f"{marker[0]} {marker[1]} {os.getpid()} {command}")
        except OSError:
            pass


def _log_stop(log, path, marker):
    origin = "pid=unknown command=unknown"
    try:
        with path.with_suffix(".origin").open("rb") as stream:
            inode, modified, pid, command = stream.read(128).decode("ascii").split()
        if ((inode, modified) == tuple(map(str, marker)) and pid.isdecimal()
                and len(pid) <= 10 and command in STOP_COMMANDS):
            origin = f"pid={pid} command={command}"
    except (OSError, ValueError):
        pass
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log.write(f"{stamp} Accepted stop request {origin}.\n")


def _matching_stop(path, installation_id):
    try:
        with path.open("rb") as marker:
            if marker.read(len(installation_id) + 1) != installation_id.encode("ascii"):
                return None
            stat = path.stat()
            return stat.st_ino, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def _clear_accepted_stop(path, installation_id, accepted):
    with _stop_guard(path, wait=False) as acquired:
        if acquired and _matching_stop(path, installation_id) == accepted:
            path.unlink(missing_ok=True)


class RotatingLog:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def write(self, content):
        if isinstance(content, str):
            if "Bridge process exited." in content:
                content = "Termination helper failed. Bridge process exited.\n"
            content = content.encode("utf-8", errors="replace")
        with self.lock:
            if is_link(self.path) or (self.path.exists() and self.path.stat().st_nlink != 1):
                raise OSError("Unsafe log destination")
            for start in range(0, len(content), MAX_LOG_BYTES):
                chunk = content[start:start + MAX_LOG_BYTES]
                if self.path.exists() and self.path.stat().st_size + len(chunk) > MAX_LOG_BYTES:
                    self.path.replace(self.path.with_name(self.path.stem + ".previous.log"))
                with self.path.open("ab") as stream:
                    stream.write(chunk)


def _force_windows(child, log):
    start = time.monotonic()
    deadline = start + CHILD_WAIT
    helper_deadline = start + TASKKILL_TIMEOUT + 1

    helper_error = None

    # Keep the original process handle alive while taskkill uses its PID.
    def kill_tree():
        nonlocal helper_error
        try:
            if child.poll() is not None:
                return
            if time.monotonic() >= helper_deadline:
                helper_error = "taskkill startup timed out"
                return
            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=TASKKILL_TIMEOUT, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            helper_error = f"taskkill failed ({error})"

    # On Windows run() can still wait for the helper after its timeout.
    helper = threading.Thread(target=kill_tree, daemon=True)
    try:
        helper.start()
        helper.join(timeout=max(0, helper_deadline - time.monotonic()))
    except (OSError, RuntimeError) as error:
        helper_error = f"Could not start taskkill worker ({error})"

    errors = []
    try:
        if child.poll() is None:
            child.kill()
    except OSError as error:
        errors.append(f"Direct termination failed ({error})")
    exit_error = None
    try:
        child.wait(timeout=max(0, deadline - time.monotonic()))
    except (OSError, subprocess.TimeoutExpired) as error:
        exit_error = error
        try:
            if child.poll() is not None:
                exit_error = None
        except OSError as poll_error:
            errors.append(f"Exit check failed ({poll_error})")

    pending = helper.is_alive()
    if pending:
        errors.insert(0, "taskkill completion unconfirmed")
    elif helper_error:
        errors.insert(0, helper_error)
    if exit_error is not None:
        errors.append(f"Bridge exit unconfirmed ({exit_error})")
    if pending or exit_error is not None:
        raise RuntimeError(". ".join(errors)) from exit_error
    if errors and log is not None:
        log.write(". ".join(errors) + ". Bridge process exited.\n")


def terminate(child, *, force=False, log=None):
    if child.poll() is not None:
        return
    if os.name == "nt":
        if force:
            return _force_windows(child, log)
        try:
            try:
                child.send_signal(signal.CTRL_BREAK_EVENT)
            except (AttributeError, OSError):
                child.terminate()
        except ProcessLookupError:
            pass
        return

    # Only this thread reaps the session leader. An exit after the last poll
    # leaves its PID reserved until wait(), even if the group still has members.
    pid = child.pid
    try:
        owns_group = pid > 1 and os.getpgid(pid) == pid and os.getsid(pid) == pid
        if child.poll() is not None:
            return
        if not owns_group:
            raise RuntimeError("Bridge exit unconfirmed: child no longer leads its own session and group")
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except OSError as error:
        if child.poll() is None:
            raise RuntimeError(f"Bridge exit unconfirmed: could not signal its process group ({error})") from error


def _stop_child(child, log):
    terminate(child)
    try:
        child.wait(timeout=CHILD_WAIT)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "nt":
        return terminate(child, force=True, log=log)
    terminate(child, force=True)
    try:
        child.wait(timeout=CHILD_WAIT)
    except (OSError, subprocess.TimeoutExpired) as error:
        if child.poll() is None:
            raise RuntimeError(f"Bridge exit unconfirmed ({error})") from error


_PRIVATE = re.compile(rb"(?i)key|token|cookie|auth|session|password|secret|security|bearer|credential")
_FAILURE = re.compile(rb'''\{"failure": \{"at": "\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "phase": "(?:%s)",'''
                      rb''' "file": "([a-z_]{1,40}\.py)", "line": \d{1,6}, "type": "([A-Za-z_]{1,48})",'''
                      rb''' "code": (?:null|\d{1,10}|"SQLITE_[A-Z_]{1,40}")\}\}''' % "|".join(FAILURE_PHASES).encode())


def _failure(line):
    """Whether this is a line of bridge.report_failure: fixed fields, a file of this package and the name of an error."""
    match = _FAILURE.fullmatch(line)
    return bool(match) and Path(__file__).with_name(match[1].decode()).is_file() and (
        not _PRIVATE.search(match[2]) or hasattr(builtins, match[2].decode()))  # KeyError names no key


def _diagnostic(line):
    if _failure(line):
        return line + b"\n"
    if _PRIVATE.search(line):
        return b"[redacted]\n"
    if re.fullmatch(rb"(?i)(?:bridge|server|observer|supervisor|startup|shutdown|short) "
                    rb"(?:diagnostic|log|output|started|stopped|failed|online|offline)", line):
        return line + b"\n"
    if re.fullmatch(rb'\{"listening": \["127\.0\.0\.1", \d{1,5}\], "pid": \d{1,10}\}', line):
        return line + b"\n"
    match = re.match(rb"([A-Za-z.]{1,48}(?:Error|Exception)):(?: \[(WinError|Errno) (\d{1,5})\])?", line)
    if match:
        return match[1] + (b" " + match[2] + b" " + match[3] if match[2] else b"") + b"\n"
    return b"[diagnostic omitted]\n"


def _drain(stream, log):
    pending = b""
    try:
        read = getattr(stream, "read1", stream.read)
        while True:
            content = read(8192)
            if not content:
                if pending:
                    log.write(_diagnostic(pending))
                return
            lines = (pending + content).split(b"\n")
            pending = lines.pop()[:512]
            if lines:
                log.write(b"".join(_diagnostic(line[:512].rstrip(b"\r")) for line in lines))
    finally:
        stream.close()


def _join_reader(reader, log, *, already_waited=False):
    if reader.ident is None:
        return
    if not already_waited:
        reader.join(timeout=READER_WAIT)
    if reader.is_alive():
        error = RuntimeError("Bridge log reader exit unconfirmed")
        try:
            log.write(f"{error}.\n")
        except OSError as log_error:
            error.add_note(f"Could not write supervisor log: {log_error!r}")
        raise error


def _heartbeat(workspace, state, reason):
    path = workspace.state / "supervisor.heartbeat"
    try:
        if not is_link(path) and (not path.exists() or path.stat().st_nlink == 1):
            atomic_write(path, json.dumps({"at": datetime.now(timezone.utc).timestamp(), "pid": os.getpid(),
                                           "state": state, "reason": reason}), durable=False)
    except OSError:
        pass


def _log_lost(workspace, log):
    """The caller owns the supervisor lock, so whoever still says that it runs has ended without a goodbye."""
    try:
        with (workspace.state / "supervisor.heartbeat").open("rb") as stream:
            record = json.loads(stream.read(4097))
        if record["state"] == "running" and type(record["pid"]) is int and record["pid"] != os.getpid():
            seen, found = (datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                           for at in (record["at"], datetime.now(timezone.utc).timestamp()))
            log.write(f"{found} Supervisor pid={record['pid']} ended without a goodbye. Last seen {seen}.\n")
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        pass


def _run_python(workspace, *, stopped=None):
    workspace.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    stop_path = workspace.state / "supervisor.stop"
    supervisor_log = RotatingLog(workspace.state / "supervisor.log")
    server_log = RotatingLog(workspace.state / "serve.log")
    stopped = stopped if stopped is not None else threading.Event()
    old_handlers = {}
    child = None
    reader = None
    retry_at = 0
    accepted = None
    errors = []
    owned = False
    next_heartbeat = 0
    failures = 0
    reason = "shutdown"
    lock = (workspace.state / "supervisor.lock").open("a+b")
    try:
        with _stop_guard(stop_path):
            try:
                lock_file(lock, blocking=False)
            except BlockingIOError:
                return False
            installation_id = workspace.config["installation_id"]
            owned = True
            _log_lost(workspace, supervisor_log)
            marker = _matching_stop(stop_path, installation_id)
            if marker is not None:
                if _runtime_path(workspace).exists():
                    # Core selection has already consumed any stop predating this launch.
                    accepted, reason = marker, "stop_requested"
                    return True
                stop_path.unlink(missing_ok=True)
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                old_handlers[signum] = signal.signal(signum, lambda signum, frame: stopped.set())
        while not stopped.is_set():
            if time.monotonic() >= next_heartbeat:
                _heartbeat(workspace, "running", None)
                next_heartbeat = time.monotonic() + 5
            if stop_path.exists():
                with _stop_guard(stop_path, wait=False) as acquired:
                    if acquired:
                        marker = _matching_stop(stop_path, installation_id)
                        if stopped.is_set():
                            break
                        if marker is not None:
                            accepted = marker
                            reason = "stop_requested"
                            _log_stop(supervisor_log, stop_path, marker)
                            break
            if child is not None and child.poll() is not None:
                exit_code = child.returncode
                failed = bind_failure(workspace, pid=child.pid, since=launched_at)
                failures = failures + 1 if time.monotonic() - launched < 30 else 0
                child = None
                reader.join(timeout=READER_WAIT)
                supervisor_log.write(f"Bridge exited with code {exit_code}.\n")
                if failed:
                    reason = "bridge_bind_failed"
                    supervisor_log.write(f"{reason} port={failed['port']} errno={failed['errno']}. Run init --port N.\n")
                    break
                # Check stops received during the join before deciding whether to restart.
                continue
            if child is None and reader is not None:
                try:
                    _join_reader(reader, supervisor_log, already_waited=True)
                finally:
                    reader = None
                if failures >= 3:
                    reason = "repeated_start_failure"
                    break
                supervisor_log.write(f"Restarting bridge in {RESTART_DELAY} seconds.\n")
                retry_at = time.monotonic() + RESTART_DELAY
            if child is None and time.monotonic() >= retry_at:
                command = [sys.executable, "-m", "studioworkflow", "--root", str(workspace.root), "serve"]
                if _requested_core(workspace) == "rust":
                    command = [sys.executable, "-I", "-c",
                               "import sys;sys.path.insert(0,sys.argv[1]);"
                               "from studioworkflow.supervisor import _serve_fallback;_serve_fallback(sys.argv[2])",
                               str(Path(__file__).resolve().parents[1]), str(workspace.root)]
                creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
                launched_at = datetime.now(timezone.utc).timestamp()
                launched = time.monotonic()
                try:
                    child = subprocess.Popen(command, cwd=workspace.root,
                                             env={**module_environment(), SUPERVISOR_PID: str(os.getpid())},
                                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                             start_new_session=os.name != "nt", creationflags=creation_flags)
                except OSError as error:
                    failures += 1
                    supervisor_log.write(f"Could not start bridge ({type(error).__name__}, errno={error.errno}).\n")
                    if failures >= 3:
                        reason = "repeated_start_failure"
                        break
                    retry_at = time.monotonic() + RESTART_DELAY
                else:
                    supervisor_log.write(f"Started bridge process {child.pid}.\n")
                    reader = threading.Thread(target=_drain, args=(child.stdout, server_log), daemon=True)
                    reader.start()
            stopped.wait(POLL_INTERVAL)
    except BaseException as error:
        errors.append(error)
    finally:
        def cleanup(action, *args, **kwargs):
            try:
                action(*args, **kwargs)
            except BaseException as error:
                errors.append(error)

        if child is not None:
            cleanup(_stop_child, child, supervisor_log)
        if reader is not None:
            cleanup(_join_reader, reader, supervisor_log, already_waited=child is None)
        for signum, handler in old_handlers.items():
            cleanup(signal.signal, signum, handler)
        if accepted is not None:
            cleanup(_clear_accepted_stop, stop_path, installation_id, accepted)
        if owned:
            if errors:
                reason = "supervisor_error"
            _heartbeat(workspace, "stopped", reason)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cleanup(supervisor_log.write, f"{stamp} Supervisor exited pid={os.getpid()} reason={reason}.\n")
        cleanup(lock.close)
        if errors:
            primary = errors[0]
            for secondary in errors[1:]:
                primary.add_note(f"Supervisor cleanup failed: {secondary!r}")
            if accepted is not None and isinstance(primary, Exception):
                raise SelectiveStopError(". ".join(map(str, errors))) from primary
            raise primary
    if reason == "bridge_bind_failed":
        raise StartupError(f"{reason}: {failed['error']} {failed['action']}")
    if reason == "repeated_start_failure":
        raise StartupError("Bridge failed to start three times. Check .studio-workflow/supervisor.log.")
    return True


def end_with_supervisor():
    """POSIX, where a bridge has its own session. If its supervisor is killed, the bridge would keep its lock with
    nobody reading its output, and no login service could take over. So it ends, as a stop would end it."""
    parent = os.environ.pop(SUPERVISOR_PID, "")
    if os.name == "nt" or not parent.isdigit():
        return
    detached.OUTSIDE = True

    def watch():
        while os.getppid() == int(parent):
            time.sleep(1)
        if os.getpgrp() == os.getpid():
            os.killpg(os.getpid(), signal.SIGTERM)
        else:
            os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=watch, daemon=True, name="supervisor watch").start()


def _serve_fallback(root):
    from .bridge import Workspace, report_failure, serve
    end_with_supervisor()

    class FallbackWorkspace(Workspace):
        def _status(self, connection, place=None, *, compact=False):
            result = super()._status(connection, place, compact=compact)
            status = core_status(self)
            for info in result.values():
                info["core_runtime"] = status
            return result

    try:
        with closing(FallbackWorkspace(Path(root))) as workspace:
            serve(workspace)
    except Exception as error:
        report_failure("serve", error)
        raise


def _private_dir():
    from .installation import user_home
    folder = user_home() / ".studio-workflow-core"
    folder.mkdir(mode=0o700, exist_ok=True)
    if not folder.is_absolute() or is_link(folder):
        raise OSError("Unsafe daemon directory")
    if os.name != "nt":
        info = folder.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("The daemon directory must be private")
    return folder


def _safe_file(path):
    if is_link(path) or (path.exists() and path.stat().st_nlink != 1):
        raise OSError("Unsafe control file")
    return path


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("Local service deadline expired")
    return seconds


@contextmanager
def _election(path, deadline):
    with _safe_file(path).open("a+b") as guard:
        while True:
            try:
                lock_file(guard, blocking=False)
                break
            except BlockingIOError:
                time.sleep(min(0.025, _remaining(deadline)))
        yield


def _read_exact(stream, length, deadline):
    data = bytearray()
    while len(data) < length:
        stream.settimeout(_remaining(deadline))
        chunk = stream.recv(min(65536, length - len(data)))
        if not chunk:
            raise ConnectionError("Local service disconnected")
        data.extend(chunk)
    return bytes(data)


def _control(request, deadline):
    folder = _private_dir()
    key = _safe_file(folder / "control.key").read_bytes()
    port = int(_safe_file(folder / "daemon.port").read_text(encoding="ascii"))
    if len(key) != 64 or not 1024 <= port <= 65535:
        raise ValueError("Invalid daemon metadata")
    payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode()
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError("Daemon request too large")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
        stream.settimeout(_remaining(deadline))
        stream.connect(("127.0.0.1", port))
        stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        nonce = secrets.token_bytes(32)
        stream.sendall(nonce)
        challenge = nonce + _read_exact(stream, 32, deadline)
        proof = _read_exact(stream, 32, deadline)
        if not hmac.compare_digest(proof, hmac.digest(key, b"server" + challenge, "sha256")):
            raise ConnectionError("Unexpected daemon identity")
        signature = hmac.digest(key, b"client" + challenge + payload, "sha256")
        stream.settimeout(_remaining(deadline))
        stream.sendall(signature + len(payload).to_bytes(4, "big") + payload)
        proof = _read_exact(stream, 32, deadline)
        length = int.from_bytes(_read_exact(stream, 4, deadline), "big")
        if length > 64 * 1024 * 1024:
            raise ValueError("Daemon response too large")
        body = _read_exact(stream, length, deadline)
        if not hmac.compare_digest(proof, hmac.digest(key, b"reply" + challenge + body, "sha256")):
            raise ConnectionError("Unexpected daemon response")
        result = json.loads(body)
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise ValueError("Invalid daemon response")
        return result


class _DaemonOutdated(StartupError):
    pass


def _package_root():
    return Path(__file__).resolve().parents[1]


def _daemon_alive(deadline, *, replace=False):
    from . import code_identity
    # A listener that stops gives back its lock just before the daemon stops counting it.
    leaving = min(deadline, time.monotonic() + 1)
    while True:
        try:
            info = _control({"action": "ping"}, min(deadline, time.monotonic() + 0.3))
        except (OSError, ValueError):
            return False
        if not info["ok"]:
            return False
        if (info.get("fingerprint") == code_identity()["fingerprint"]
                and info.get("package") == str(_package_root())):
            return True
        if (replace and info.get("listeners") == 0
                and _control({"action": "retire", "pid": info.get("pid")}, deadline)["ok"]):
            break
        if not replace or "listeners" not in info or time.monotonic() >= leaving:
            raise _DaemonOutdated("Another installation is using the daemon")
        time.sleep(0.05)
    with _election(_private_dir() / "daemon.lock", deadline):
        return False


def _spawn_daemon(folder):
    from . import binaries
    if not hasattr(binaries, "core_binary"):
        raise StartupError("Core discovery unavailable")
    executable, origin = binaries.core_binary()
    if (origin not in ("cargo", "prebuilt", "override") or not executable
            or not Path(executable).is_absolute()):
        raise StartupError("Verified sw_core not installed")
    package = _package_root()
    command = [str(executable), "daemon", "--root", str(folder), "--python", sys.executable,
               "--package", str(package)]
    return detached.start(command, cwd=package)


def _daemon_starting(folder):
    with _safe_file(folder / "daemon.lock").open("a+b") as guard:
        try:
            lock_file(guard, blocking=False)
        except BlockingIOError:
            return True
    return False


def _ensure_daemon(deadline):
    folder = _private_dir()
    with _election(folder / "startup.lock", deadline):
        if _daemon_alive(deadline, replace=True):
            return
        # The daemon holds its lock while its first helper is still importing the package.
        child = None
        if not _daemon_starting(folder):
            path = _safe_file(folder / "control.key")
            if not path.exists():
                atomic_write(path, secrets.token_hex(32))
            child = _spawn_daemon(folder)
        while not _daemon_alive(deadline):
            if (child is None or child.poll() is not None) and not _daemon_starting(folder):
                raise StartupError("Daemon startup failed")
            time.sleep(min(0.1, _remaining(deadline)))


def _register(workspace):
    from . import code_identity
    _ensure_daemon(time.monotonic() + 20)
    deadline = time.monotonic() + 4
    config = workspace.config
    registration = {"installation_id": config["installation_id"], "port": config["port"],
                    "implicit": "core" not in config,
                    "code": code_identity(), "timeout": config["heartbeat_timeout_seconds"],
                    "minimum_observer_protocol": config["minimum_observer_protocol"],
                    "places": {name: item["place_id"] for name, item in config["places"].items()}}
    try:
        with _safe_file(_runtime_path(workspace)).open("rb") as stream:
            registration["started"] = json.loads(stream.read(1025)).get("started")
    except FileNotFoundError:
        pass
    response = _control({"action": "register", "root": str(workspace.root),
                         "package": str(_package_root()), "init": registration}, deadline)
    if response.get("reason") == "daemon_outdated":
        raise _DaemonOutdated("Daemon changed during registration")
    if not response["ok"]:
        raise StartupError("Daemon registration failed")


def _runtime_path(workspace):
    return workspace.state / "core-runtime.json"


def helper_busy(workspace):
    """A draining helper can outlive both the listener and its supervisor lock."""
    try:
        with _safe_file(workspace.state / "core-helper.lock").open("r+b") as helper:
            try:
                lock_file(helper, blocking=False)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def _runtime_record(workspace):
    default = {"core": "python", "failures": 0, "reason": None}
    try:
        with _safe_file(_runtime_path(workspace)).open("rb") as stream:
            raw = stream.read(1025)
        if len(raw) > 1024:
            raise ValueError
        record = json.loads(raw)
        if (not isinstance(record, dict) or record.get("installation_id") != workspace.config["installation_id"]
                or record.get("core") not in ("rust", "python")
                or type(record.get("failures")) is not int or not 0 <= record["failures"] <= 3
                or record.get("reason") not in (None, "rust_start_failed", "rust_fallback",
                                                "edits_pending", "daemon_outdated")):
            raise ValueError
        started = record.get("started")
        if started is not None and (type(started) not in (int, float) or not math.isfinite(started)):
            raise ValueError
        times = record.get("failure_times", [])
        if (not isinstance(times, list) or len(times) > 3
                or any(type(t) not in (int, float) or not math.isfinite(t) for t in times)):
            raise ValueError
        if record.get("version") != __version__:
            record.update(failures=0, failure_times=[])
        return default | record
    except FileNotFoundError:
        return default
    except (ValueError, RecursionError, OverflowError):
        return dict(default, reason="runtime_unverified")


def core_status(workspace):
    """Read-only status, including the reason why a Rust workspace is served by Python."""
    try:
        record = _runtime_record(workspace)
    except OSError:
        record = dict(core="python", failures=0, reason="runtime_unverified")
    return dict(requested=_requested_core(workspace), core=record["core"],
                failures=record["failures"], reason=record["reason"])


def _pending(db):
    for table, where in (
        ("operations", "state IN ('queued','delivered','uncertain') OR (state='applied' AND observed=0)"),
        ("autosync", "state NOT IN ('synced','package')"),
        ("package_exports", "state IN ('requested','delivered')"),
        ("leases", "1"),
        ("deferred_edits", "1"),
    ):
        if table == "deferred_edits" and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deferred_edits'").fetchone():
            continue
        if db.execute(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1").fetchone():
            return True
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instance_requests'").fetchone():
        return False
    return any(bridge_instances.pending_write(db, place, include_queued=True)
               for place, in db.execute("SELECT place FROM sessions"))


def _record_core(workspace, core, failures, reason=None, *, started=None, failure_times=()):
    record = {"core": core, "failures": failures, "reason": reason,
              "failure_times": failure_times,
              "installation_id": workspace.config["installation_id"], "started": started, "version": __version__}
    for delay in (0.05, 0.2, 0.5, None):
        try:
            atomic_write(_safe_file(_runtime_path(workspace)), json.dumps(record))
            return
        except OSError as error:
            if delay is None or error.errno not in (errno.ENOSPC, errno.EACCES, errno.EBUSY):
                raise
            time.sleep(delay)


def _remove_core_metrics(db):
    # Only objects owned by metrics.sql and database::install. Keep inventory_versions intact.
    for table in ("script", "operations", "package_exports", "outbound_control", "sessions",
                  "autosync", "file_bases", "file_identities", "leases", "deferred_edits"):
        for action in ("insert", "update", "delete"):
            db.execute(f"DROP TRIGGER IF EXISTS core_{table}_{action}")
    db.execute("DROP TRIGGER IF EXISTS core_sessions_invalidation")
    for index in ("core_issues", "core_pending", "core_exports"):
        db.execute(f"DROP INDEX IF EXISTS {index}")
    db.execute("DROP TABLE IF EXISTS core_flags")
    db.execute("DROP TABLE IF EXISTS core_counts")


def _transition(workspace, core, failures, reason=None, *, started=None, failure_times=()):
    """Change owner only under the transport lock and an exclusive writer reservation."""
    with _election(workspace.state / "bridge.lock", time.monotonic() + 0.25), \
            _safe_file(workspace.state / "core-helper.lock").open("a+b") as helper:
        lock_file(helper, blocking=False)
        previous = _runtime_record(workspace)
        repair = previous["reason"] == "runtime_unverified"
        if repair:
            # Only the two locked transports can prove it is safe to repair a damaged record.
            core, failures, reason, started, failure_times = "python", 0, None, None, ()
        if repair or previous["core"] != core:
            path = _safe_file(workspace.state / "index.sqlite3")
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.25)) as db:
                db.execute("BEGIN IMMEDIATE")
                # Python must be able to reopen the index to reconcile uncertain deliveries.
                if core == "rust" and _pending(db):
                    _record_core(workspace, previous["core"], failures, "edits_pending")
                    return previous["core"]
                if core == "python":
                    _remove_core_metrics(db)
                    db.commit()
                _record_core(workspace, core, failures, reason, started=started, failure_times=failure_times)
        else:
            _record_core(workspace, core, failures, reason, started=started, failure_times=failure_times)
        return core


def _startup_failures(workspace, previous, lost=None):
    """Keep the crash window across launchers. A completed fallback sticks for this release."""
    now = time.time()
    if previous["failures"] == 3:
        return [now] * 3
    if previous["core"] != "rust" or previous.get("version") != __version__:
        return []
    started = previous.get("started")
    times = previous.get("failure_times") or [started or now] * previous["failures"]
    recent = [at for at in times if 0 <= now - at <= CRASH_WINDOW]
    if previous["reason"] or started is None:
        return recent
    last = _listener_heartbeat(workspace, started)
    if last.get("reason") in ("helper_failed", "unresponsive") and last.get("started") == started:
        return [now] * 3
    if last.get("state") == "stopped" and last.get("reason") != "supervisor_error":
        return []
    if _recovery_pending(workspace, started):
        return [now] * 3
    if lost == started or last.get("state") == "running" or last.get("reason") == "supervisor_error":
        return (recent + [now])[-3:]
    return []


def _log_registration_failure(workspace, error):
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        RotatingLog(workspace.state / "supervisor.log").write(
            f"{stamp} Rust registration failed ({type(error).__name__}).\n")
    except OSError:
        pass


def _select_core(workspace, *, lost=None, reserved=None):
    """Return the selected core and its registration time, used to fence older watchers."""
    from .bridge_ports import bridge_locked
    from .installation import _supervisor_running
    previous = _runtime_record(workspace)
    if _requested_core(workspace) == "python":
        _transition(workspace, "python", 0)
        return "python", None
    times = _startup_failures(workspace, previous, lost)
    started = previous.get("started")
    while len(times) < 3:
        now = time.time()
        # Multiple launches can fall on one clock tick.
        started = math.nextafter(started, math.inf) if started is not None and now <= started < now + 1 else now
        # Persist the fence before sending. A lost reply must not orphan an active listener.
        if _transition(workspace, "rust", len(times), started=started, failure_times=times) == "python":
            return "python", None
        if reserved is not None:
            reserved(started)
        try:
            _register(workspace)
        except _DaemonOutdated as error:
            _log_registration_failure(workspace, error)
            _transition(workspace, "python", 0, "daemon_outdated")
            return "python", None
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            _log_registration_failure(workspace, error)
            try:
                with _election(workspace.state / "bridge.lock", time.monotonic() + 0.25):
                    if not _same_registration(workspace, started):
                        raise StartupError("Bridge ownership changed during registration") from None
                    now = time.time()
                    times = [at for at in times if 0 <= now - at <= CRASH_WINDOW] + [now]
                    _record_core(workspace, "rust", len(times), "rust_start_failed",
                                 started=started, failure_times=times)
            except TimeoutError:
                if (bridge_locked(workspace) and _supervisor_running(workspace)
                        and _same_registration(workspace, started)):
                    return "rust", started
                raise StartupError("Bridge ownership changed during registration") from None
            continue
        return "rust", started
    _transition(workspace, "python", 3, "rust_fallback", failure_times=times)
    return "python", None


def _same_registration(workspace, started):
    owner = _runtime_record(workspace)
    if owner["reason"] == "runtime_unverified":
        return None  # Keep watching. Only a locked transition can repair the record.
    return owner["core"] == "rust" and owner.get("started") == started


def _listener_heartbeat(workspace, started):
    try:
        with _safe_file(workspace.state / "supervisor.heartbeat").open("rb") as stream:
            last = json.loads(stream.read(1025))
        if last.get("core") == "rust":
            if "started" in last:
                return last if last["started"] == started else {}
            if last.get("at", 0) >= started:
                return last
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        pass
    return {}


def _requested_shutdown(workspace, started):
    last = _listener_heartbeat(workspace, started)
    return last.get("state") == "stopped" and last.get("reason") not in (
        "supervisor_error", "helper_failed", "unresponsive")


def _recovery_pending(workspace, started):
    # The listener may have crashed before acknowledging the watchdog.
    try:
        with _safe_file(workspace.state / "core-recover.json").open("rb") as stream:
            marker = json.loads(stream.read(257))
        return marker == {"installation_id": workspace.config["installation_id"], "started": started}
    except (OSError, ValueError, RecursionError):
        return False


def _request_recovery(workspace, started):
    from .config import read_config
    from .installation import _supervisor_running
    with _election(workspace.state / "core-select.lock", time.monotonic() + 1):
        last = _listener_heartbeat(workspace, started)
        if (_same_registration(workspace, started) and _supervisor_running(workspace)
                and last.get("started") == started and last.get("state") == "running"
                and workspace.config == read_config(workspace.root)):
            # Never kill a shared daemon or turn an operator's stop into a restart.
            request = {"installation_id": workspace.config["installation_id"], "started": started}
            atomic_write(_safe_file(workspace.state / "core-recover.json"), json.dumps(request))


def _watch_listener(workspace, started, stopped):
    from .installation import _supervisor_running, probe_bridge
    cancel = stopped if stopped is not None else threading.Event()
    old_handlers = {}
    probe_at = time.monotonic() + HEALTH_INTERVAL
    missed = 0
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                old_handlers[signum] = signal.signal(signum, lambda signum, frame: cancel.set())
        while True:
            try:
                if not _supervisor_running(workspace):
                    return not cancel.is_set()
            except PermissionError:
                if cancel.wait(2):
                    return False
                continue
            if cancel.wait(2):
                with _election(workspace.state / "core-select.lock", time.monotonic() + 5):
                    if (_same_registration(workspace, started) and _supervisor_running(workspace)
                            and _listener_heartbeat(workspace, started).get("started") == started):
                        request_stop(workspace.state / "supervisor.stop", workspace.config["installation_id"])
                return False
            try:
                current = _same_registration(workspace, started)
                if current is None:
                    continue
                if not current:
                    return False
                if time.monotonic() >= probe_at:
                    probe_at = time.monotonic() + HEALTH_INTERVAL
                    _, problem = probe_bridge(workspace, 1, include_status=False)
                    missed = missed + 1 if problem in ("timeout", "no_answer", "not_running") else 0
                    if missed >= 3:
                        _request_recovery(workspace, started)
                        missed = 0
            except (OSError, ValueError):
                # A scanner can hold the record across a watch tick. Never transfer ownership here.
                continue
    finally:
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)


def run(workspace, *, stopped=None):
    if _requested_core(workspace) == "python" and not _runtime_path(workspace).exists():
        return _run_python(workspace, stopped=stopped)
    from .bridge_ports import bridge_locked
    from .config import read_config
    from .installation import _supervisor_running
    stop = workspace.state / "supervisor.stop"
    started = None

    def remember(attempt):
        # A later transition may fail after this reservation is already durable.
        nonlocal started
        started = attempt

    while True:
        try:
            with _election(workspace.state / "core-select.lock", time.monotonic() + 5):
                with _stop_guard(stop):
                    if _supervisor_running(workspace) or bridge_locked(workspace):
                        return started is not None
                    pending = _matching_stop(stop, workspace.config["installation_id"]) is not None
                    if started is not None:
                        if (pending or _same_registration(workspace, started) is False
                                or _requested_shutdown(workspace, started)
                                or (stopped is not None and stopped.is_set())
                                or workspace.config != read_config(workspace.root)):
                            return True
                    elif pending:
                        stop.unlink(missing_ok=True)
                selected, started = _select_core(workspace, lost=started, reserved=remember)
        except (BlockingIOError, TimeoutError, PermissionError, sqlite3.OperationalError, StartupError) as error:
            if started is None:
                raise
            if isinstance(error, sqlite3.OperationalError) and not index_busy(error):
                raise
            # After a daemon crash its helper may still be committing an accepted write.
            if stopped is None:
                time.sleep(2)
            elif stopped.wait(2):
                return True
            continue
        if selected == "python":
            return _run_python(workspace, stopped=stopped)
        if not _watch_listener(workspace, started, stopped):
            return True


def ensure_bridge(workspace, timeout=5.0, held=None):
    """Elect one launcher across processes. No request payload crosses this boundary. `held` says why the bridge has to
    stay stopped, or None. It is asked right before the launch, because a stop can end during the wait."""
    from .bridge_ports import bridge_locked
    from .config import read_config
    from .installation import _start_direct, _supervisor_running, probe_bridge

    def report(state, reason=None):
        status = core_status(workspace)
        return {"ok": state == "online", "state": state, "core": status["core"],
                "reason": reason or status["reason"]}

    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise ValueError("Expected a timeout of up to 30 seconds")
    deadline = time.monotonic() + timeout
    try:
        if (workspace.state != workspace.root / ".studio-workflow" or not workspace.state.is_dir()
                or is_link(workspace.state) or workspace.root.resolve() != workspace.root
                or workspace.config != read_config(workspace.root)):
            return report("blocked", "workspace_changed")
        with _election(workspace.state / "bridge-wake.lock", deadline):
            child = None
            while True:
                locked = bridge_locked(workspace)
                # An offline stop leaves a marker for the next launcher to consume.
                if (workspace.state / "supervisor.stop").exists() and (locked or _supervisor_running(workspace)):
                    return report("blocked", "stopping")
                if locked:
                    health, problem = probe_bridge(workspace, min(_remaining(deadline), 1))
                    if health and health.get("ok") is True:
                        return report("online")
                    if problem not in ("not_running", "no_answer", "timeout"):
                        return report("blocked", problem)
                elif child is None and not _supervisor_running(workspace):
                    if held is not None and (reason := held(workspace)):
                        return report("blocked", reason)
                    child = _start_direct(workspace)
                elif child is not None and child.poll() is not None and not _supervisor_running(workspace):
                    return report("blocked" if core_status(workspace)["reason"] == "edits_pending" else "offline")
                time.sleep(min(0.04, _remaining(deadline)))
    except TimeoutError:
        return report("starting", "startup_timeout")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return report("offline", "startup_failed")


class _SharedStudio:
    def __init__(self, timeout):
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("StudioMCP needs a positive finite timeout")
        self.timeout = timeout
        self.closed = False
        self.failure = None
        self._generation = None

    def _call(self, method, params):
        from .studio import StudioMCPError
        if self.closed:
            raise RuntimeError("StudioMCP is closed")
        deadline = min(time.monotonic() + min(self.timeout, 120), getattr(self, "deadline", math.inf))
        try:
            if method == "open":
                _ensure_daemon(deadline)
            if self.closed:
                raise RuntimeError("StudioMCP is closed")
            reply = _control({"action": "studio", "method": method, "params": params,
                              "deadline": deadline, "generation": self._generation}, deadline)
            if reply["ok"]:
                return reply
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            self.close()
            self.failure = "StudioMCP disconnected. Response unconfirmed. Check Studio before retrying."
            raise RuntimeError(self.failure) from error
        if reply.get("reason") == "studio_rejected":
            raise StudioMCPError("StudioMCP rejected this request")
        self.close()
        if reply.get("reason") == "studio_unconfirmed":
            self.failure = "StudioMCP disconnected. Response unconfirmed. Check Studio before retrying."
        else:
            self.failure = "StudioMCP session changed or unavailable. Check the target and refresh studio_tools."
        raise RuntimeError(self.failure)

    def __enter__(self):
        self._generation = self._call("open", {})["generation"]
        return self

    def request(self, method, params):
        if method not in ("tools/list", "tools/call") or not self._generation:
            raise RuntimeError("Invalid StudioMCP request")
        return self._call(method, params)["result"]

    def call_tool(self, name, arguments):
        from .studio import tool_value
        return tool_value(name, self.request("tools/call", {"name": name, "arguments": arguments}))

    def close(self):
        self.closed = True

    def __exit__(self, *args):
        self.close()


def studio_proxy(workspace, timeout=120):
    """Return an unopened StudioMCP client. A shared client never switches broker mid-session."""
    status = core_status(workspace)
    if (status["requested"] == "rust" and status["reason"] is None
            and ("core" in workspace.config or status["core"] == "rust")):
        return _SharedStudio(timeout)
    from .studio import StudioMCP, studio_mcp_command
    command = studio_mcp_command()
    if not command:
        raise RuntimeError("Cannot find StudioMCP")
    return StudioMCP(command, timeout=timeout)


_PLAY_LIMIT = 5
_PLAY_BUDGET = {"memory_mb": 4096 * _PLAY_LIMIT, "cpu": 2 * _PLAY_LIMIT, "gpu": _PLAY_LIMIT}


def _valid_cost(cost):
    return isinstance(cost, dict) and all(
        type(cost.get(name)) is int and (0 if name == "gpu" else 1) <= cost[name] <= maximum
        for name, maximum in _PLAY_BUDGET.items()
    )


def _reserve_play(folder, cost):
    # Locked slots are live. A crashed caller's stale weight consumes no budget.
    # Even a non-waiting caller needs a turn to inspect the budget.
    with _election(folder / "plays.lock", time.monotonic() + 1), ExitStack() as free:
        available = _PLAY_BUDGET.copy()
        chosen = None
        for index in range(_PLAY_LIMIT):
            path = folder / f"play-{index}.lock"
            record = _safe_file(path.with_suffix(".json"))
            lock = _safe_file(path).open("a+b")
            try:
                lock_file(lock, blocking=False)
            except BlockingIOError:
                lock.close()
                with record.open("rb") as stream:
                    other = json.loads(stream.read(256))
                if not _valid_cost(other):
                    raise RuntimeError("Invalid active Play reservation")
                for name in available:
                    available[name] -= other[name]
            except BaseException:
                lock.close()
                raise
            else:
                if chosen is None:
                    chosen = free.enter_context(lock), record
                else:
                    lock.close()
        if not chosen or any(cost[name] > available[name] for name in available):
            return None
        lock, path = chosen
        atomic_write(path, json.dumps(cost), durable=False)
        free.pop_all()
        return lock


@contextmanager
def play_slot(memory_mb=4096, cpu=2, gpu=1, timeout=0):
    """Reserve the process budget alongside the existing per-project Play limit."""
    cost = {"memory_mb": memory_mb, "cpu": cpu, "gpu": gpu}
    if not _valid_cost(cost):
        raise ValueError("Invalid Play resource request")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Invalid Play timeout")
    folder = _private_dir()
    deadline = time.monotonic() + timeout
    while True:
        lock = _reserve_play(folder, cost)
        if lock is not None:
            with lock:
                yield cost
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Play budget in use. Wait for a running Play to finish.")
        time.sleep(min(remaining, 0.05))
