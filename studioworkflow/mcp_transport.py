"""Keep the client's stdio open across worker exits. Never replay an ambiguous write."""

import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time

from . import __version__, mcp_tools
from .mcp_tools import canonical
from .turns import ask_for_turns


MAX_LINE = 8 * 1024 * 1024
MAX_PENDING = 128
MAX_CANCELLED = 2 * MAX_PENDING
MAX_REPLAY_BYTES = 4 * 1024 * 1024
REST_SECONDS = 120  # what a worker that only listed its tools stays, from its start


class Cancellations(set):
    """Each ID cancels one arrival. Never evict an ID that could still identify a write."""

    overflow = False

    @staticmethod
    def key(identifier):
        if isinstance(identifier, str) and len(identifier) > 256:
            import hashlib
            return hashlib.sha256(identifier.encode("utf-8", "surrogatepass")).digest()
        return identifier

    def record(self, identifier):
        key = self.key(identifier)
        if key not in self and len(self) >= MAX_CANCELLED:
            self.overflow = True
        else:
            self.add(key)

    def consume(self, identifier):
        key = self.key(identifier)
        if key not in self:
            return False
        self.remove(key)
        return True


def cancel_limit(identifier):
    message = "Too many cancellations before request arrival. Request was not sent."
    detail = {"code": "cancellation_limit", "phase": "transport", "message": message,
              "action": "Restart this connector and review pending calls.", "retry_safe": False, "retryable": False}
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32000, "message": message, "data": detail}}


def retry_safe(name, args):
    if not isinstance(args, dict):
        return False
    return (name in ("status", "wait_synced", "read_script", "read", "changes", "place_diff",
                     "check_syntax", "verify_sync", "studio_tools")
            or name == "studio" and args.get("action") == "saved"
            or name == "finish" and args.get("save", False) is False
            or name == "studio_call" and args.get("tool") in ("list_roblox_studios", "get_studio_state"))


def replayable(request):
    if request.get("method") in ("initialize", "ping", "tools/list"):
        return True
    params = canonical(request).get("params")
    return (request.get("method") == "tools/call" and isinstance(params, dict)
            and retry_safe(params.get("name"), params.get("arguments", {})))


def relay(stream, events, source):
    try:
        while line := stream.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                break
            try:
                value = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict):
                events.put((source, value))
    except (ValueError, OSError):
        pass
    finally:
        events.put((source, None))


def error_reply(identifier, safe, *, busy=False):
    detail = {"code": "session_busy" if busy else "session_lost", "phase": "transport",
              "message": "Too many pending requests." if busy else "Local worker exited. Check the outcome.",
              "action": "Check status mode=health and history before repeating any action.",
              "retry_safe": safe, "retryable": safe}
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32000, "message": detail["message"],
                                                           "data": detail}}


def interpreter():
    """(Python, variables to add) to start this installation. On Windows the python.exe of a venv only starts the real
    one with this variable, and stays as one more process."""
    real = getattr(sys, "_base_executable", None)
    if os.name == "nt" and sys.prefix != sys.base_prefix and real and os.path.isfile(real):
        return real, {"__PYVENV_LAUNCHER__": sys.executable}
    return sys.executable, {}


class Proxy:
    def __init__(self, root, write):
        python, extra = interpreter()
        self.command = [python, "-m", "studioworkflow.mcp", "--worker"]
        # The client keeps the tools of the version it connected to, whatever a later worker loads.
        self.environment = {**os.environ, **extra, "STUDIOWORKFLOW_RELAY_VERSION": __version__}
        if root is not None:
            self.command.extend(["--root", str(root)])
        self.write = write
        self.worker, self.born = None, 0.0
        self.used = False  # never cleared: jobs, console cursors and unread reports live in a used worker
        self.cancelled = Cancellations()
        self.pending = {}
        self.events = queue.Queue(maxsize=8)
        self.retained = 0

    def start(self):
        self.worker = subprocess.Popen(self.command, env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.born = time.monotonic()
        threading.Thread(target=relay, args=(self.worker.stdout, self.events, self.worker), daemon=True).start()

    def rest(self):
        """Seconds until the worker may go. None while it must stay."""
        if self.worker is None or self.used or self.pending:
            return None
        return max(0, self.born + REST_SECONDS - time.monotonic())

    def retire(self):
        child, self.worker = self.worker, None
        if child is None:
            return
        with contextlib.suppress(OSError):
            child.stdin.close()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)
        child.stdout.close()

    def forget(self, identifier):
        entry = self.pending.pop(identifier, None)
        if entry:
            self.retained -= len(entry[0])

    def lost(self, reconnect):
        self.retire()
        pending, self.pending, self.retained = self.pending, {}, 0
        for identifier, (data, safe) in pending.items():
            if reconnect and data:
                # The worker is stateless for initialize. StudioMCP does its own new handshake on demand.
                try:
                    if self.worker is None:
                        self.start()
                    self.pending[identifier] = (b"", True)
                    self.worker.stdin.write(data)
                    self.worker.stdin.flush()
                    continue
                except OSError:
                    self.forget(identifier)
                    reconnect = False
            self.write(error_reply(identifier, safe))

    def request(self, msg):
        identifier = msg.get("id")
        if "id" in msg and type(identifier) not in (int, str):
            return
        if msg.get("method") == "notifications/cancelled":
            params = msg.get("params")
            if "id" in msg or not isinstance(params, dict) or type(params.get("requestId")) not in (str, int):
                return
            target = params["requestId"]
            if target not in self.pending:
                self.cancelled.record(target)
                return
            self.forget(target)
        elif "id" in msg:
            if self.cancelled.consume(identifier):
                return
            if self.cancelled.overflow:
                self.write(cancel_limit(identifier))
                return
        if self.worker is None:
            # A client's pings must not bring back a worker, which would ignore any other notification.
            if "id" not in msg:
                return
            if msg.get("method") == "ping":
                self.write({"jsonrpc": "2.0", "id": identifier, "result": {}})
                return
        if "id" in msg and (len(self.pending) >= MAX_PENDING or identifier in self.pending):
            self.write(error_reply(identifier, False, busy=True))
            return
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8", errors="backslashreplace")
        if "id" in msg:
            safe = replayable(msg)
            copy = data if safe and self.retained + len(data) <= MAX_REPLAY_BYTES else b""
            self.pending[identifier] = (copy, safe)
            self.retained += len(copy)
        self.used = self.used or msg.get("method") == "tools/call"
        try:
            if self.worker is None:
                self.start()
            self.worker.stdin.write(data)
            self.worker.stdin.flush()
        except OSError:
            self.lost(True)

    def run(self, stream):
        threading.Thread(target=relay, args=(stream, self.events, None), daemon=True).start()
        reading = True
        try:
            while reading or self.worker is not None:
                try:
                    source, msg = self.events.get(timeout=self.rest())
                except queue.Empty:
                    self.retire()
                    continue
                if source is None:
                    if msg is None:
                        reading = False
                        if self.worker is not None:
                            with contextlib.suppress(OSError):
                                self.worker.stdin.close()
                    else:
                        self.request(msg)
                elif source is self.worker:
                    if msg is None:
                        self.lost(reading)
                    elif "id" not in msg or msg["id"] in self.pending:
                        self.forget(msg.get("id"))
                        self.write(msg)
        finally:
            self.retire()


def options(arguments):
    """--root, and --tools for this process and for its worker."""
    if "--tools" in arguments:
        os.environ[mcp_tools.LIST] = arguments[arguments.index("--tools") + 1]
    return arguments[arguments.index("--root") + 1] if "--root" in arguments else None


def main(argv=None):
    ask_for_turns()
    serve(options(list(sys.argv[1:] if argv is None else argv)))


def serve(root):
    def write(msg):
        sys.stdout.buffer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8", errors="backslashreplace"))
        sys.stdout.buffer.flush()

    try:
        Proxy(root, write).run(sys.stdin.buffer)
    except BrokenPipeError:
        pass
