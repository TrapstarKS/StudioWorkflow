"""Offline queries of .rbxl/.rbxm/.rbxlx/.rbxmx files through the rbx_query binary.

Long-lived callers (the MCP server) set KEEP_OPEN so the binary stays up with the last file decoded."""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from .binaries import build_hint, cargo_binary, on_path

REPOSITORY = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ACTIONS = ("tree", "find", "get", "export")
REQUEST_SECONDS = 120
KEEP_OPEN = False
# A decoded place holds several times its file size in memory, so an idle server is closed.
IDLE_SECONDS = 300
# A binary without --serve reads stdin to the end and never reports ready.
READY_SECONDS = 3


def query_binary():
    return cargo_binary("rbx_query", REPOSITORY, on_path, build_hint(REPOSITORY, "rbx_query"))


def rbxl_query(request: dict) -> dict:
    """Request fields are documented in tools/src/bin/rbx_query.rs."""
    if not request.get("file"):
        raise ValueError("file is required")
    action = request.get("action", "tree")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    request = {key: value for key, value in request.items() if value is not None}
    binary = query_binary()
    result = served(binary, request) if KEEP_OPEN else None
    if result is None:
        completed = subprocess.run([str(binary)], input=json.dumps(request), capture_output=True, text=True,
                                   encoding="utf-8", timeout=REQUEST_SECONDS, creationflags=NO_WINDOW)
        try:
            result = json.loads(completed.stdout) if completed.stdout.strip() else None
        except ValueError:
            result = None
        if completed.returncode != 0 and not (isinstance(result, dict) and "error" in result):
            result = None
        if not isinstance(result, dict):
            raise RuntimeError(f"rbx_query failed: {(completed.stderr or completed.stdout).strip()[-500:]}")
    if "error" in result:
        raise ValueError(result["error"])
    return result


class Server:
    """`rbx_query --serve`, one JSON line in and one out."""

    def __init__(self, binary, identity):
        self.identity = identity
        self.process = subprocess.Popen([str(binary), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                        creationflags=NO_WINDOW)
        self.lines = queue.Queue()
        self.timer = None
        threading.Thread(target=self.read, name="rbx_query", daemon=True).start()

    def read(self):
        try:
            for line in self.process.stdout:
                self.lines.put(line)
        except (OSError, ValueError):
            pass
        self.lines.put(None)

    def line(self, seconds):
        """None when the process ended or wrote something that is not a JSON object. Raises TimeoutError."""
        try:
            text = self.lines.get(timeout=seconds)
        except queue.Empty:
            raise TimeoutError from None
        try:
            value = json.loads(text) if text else None
        except ValueError:
            value = None
        return value if isinstance(value, dict) else None

    def ready(self):
        try:
            return (self.line(READY_SECONDS) or {}).get("ready") == "rbx_query"
        except TimeoutError:
            return False

    def ask(self, request):
        self.rest(None)
        try:
            self.process.stdin.write(json.dumps(request) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError):
            return None
        answer = self.line(REQUEST_SECONDS)
        if answer is not None:
            self.rest(IDLE_SECONDS)
        return answer

    def rest(self, seconds):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if seconds is not None:
            self.timer = threading.Timer(seconds, expire, (self,))
            self.timer.daemon = True
            self.timer.start()

    def close(self):
        self.rest(None)
        if self.process.poll() is None:
            try:
                self.process.kill()
            except OSError:
                pass
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


SERVER_LOCK = threading.RLock()
SERVER = {"running": None, "without": None}  # without: identity of a binary that has no --serve


def identity_of(binary):
    try:
        return str(binary), Path(binary).stat().st_mtime
    except OSError:
        return str(binary), None


def close_server():
    with SERVER_LOCK:
        server, SERVER["running"] = SERVER["running"], None
    if server is not None:
        server.close()


def expire(server):
    with SERVER_LOCK:
        if SERVER["running"] is server:
            SERVER["running"] = None
    server.close()


atexit.register(close_server)


def served(binary, request):
    """None means run the binary once instead. That also covers a server that died mid-answer, since a one-off
    run then reports why."""
    identity = identity_of(binary)
    with SERVER_LOCK:
        if SERVER["without"] == identity:
            return None
        server = SERVER["running"]
        if server is not None and (server.identity != identity or server.process.poll() is not None):
            close_server()  # binary was rebuilt, or the process died
            server = None
        if server is None:
            try:
                server = Server(binary, identity)
            except OSError:
                return None
            if not server.ready():
                server.close()
                SERVER["without"] = identity
                return None
            SERVER["running"] = server
        try:
            answer = server.ask(request)
        except TimeoutError:
            close_server()
            raise RuntimeError(f"rbx_query did not answer within {REQUEST_SECONDS} s") from None
        if answer is None:
            close_server()
        return answer
