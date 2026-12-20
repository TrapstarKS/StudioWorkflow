"""Keep one local bridge server running for a workspace."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

from .bridge import atomic_write, is_link, lock_file
from .bridge_ports import bind_failure
from .installation import module_environment


MAX_LOG_BYTES = 5_000_000
RESTART_DELAY = 5
POLL_INTERVAL = 0.5
CHILD_WAIT = 8
READER_WAIT = 2
TASKKILL_TIMEOUT = 2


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
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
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


def _diagnostic(line):
    if re.search(rb"(?i)key|token|cookie|auth|session|password|secret|security|bearer|credential", line):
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


def run(workspace, *, stopped=None):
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
            if _matching_stop(stop_path, installation_id) is not None:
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
                creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
                launched_at = datetime.now(timezone.utc).timestamp()
                launched = time.monotonic()
                try:
                    child = subprocess.Popen(command, cwd=workspace.root, env=module_environment(),
                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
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
