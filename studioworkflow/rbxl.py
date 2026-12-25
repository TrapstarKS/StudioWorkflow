"""Offline queries of .rbxl/.rbxm/.rbxlx/.rbxmx files through the rbx_query binary.

Long-lived callers (the MCP server) set KEEP_OPEN so the binary stays up with the last file open."""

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
ACTIONS = ("tree", "find", "scan", "get", "export", "run")
DEFAULT_CHARS = 2000
MAX_CHARS = 16_000
MAX_RUN_SECONDS = 50
MAX_OFFSET = 2_147_483_647
INVALID_PAGE = "Missing or inconsistent rbx_query text pages. Update the binary."
REQUEST_SECONDS = 120
KEEP_OPEN = False
# The last file and the columns read from it stay in memory, and an XML one whole, so an idle server is closed.
IDLE_SECONDS = 300
# A binary without --serve reads stdin to the end and never reports ready.
READY_SECONDS = 3


def query_binary():
    return cargo_binary("rbx_query", REPOSITORY, on_path, build_hint(REPOSITORY, "rbx_query"))


def _cursor(record, key, expected):
    cursor = record.get(key)
    if (key not in record or type(cursor) is not type(expected) or cursor != expected
            or (cursor is not None and cursor > MAX_OFFSET)):
        raise RuntimeError(INVALID_PAGE)


def _more(page, value, offset, max_chars):
    if (not isinstance(page, dict) or not isinstance(value, str)
            or any(type(page.get(k)) is not int for k in ("offset", "total_chars", "returned_chars"))):
        raise RuntimeError(INVALID_PAGE)
    total = page["total_chars"]
    count = min(max_chars, max(0, total - offset))
    more = offset + count < total
    if (total < 0 or page["offset"] != offset or page["returned_chars"] != count
            or len(value) != count or page.get("truncated") is not more):
        raise RuntimeError(INVALID_PAGE)
    _cursor(page, "next_offset", offset + count if more else None)
    return more


def require_pages(result, offset, max_chars):
    """Check both cursors. The last text property can end before the last attribute."""
    pages, values = result.get("pages"), result.get("properties")
    if not isinstance(pages, dict) or not isinstance(values, dict):
        raise RuntimeError(INVALID_PAGE)
    truncated = {name: page["total_chars"] for name, page in pages.items()
                 if _more(page, values.get(name), offset, max_chars)}
    if result.get("truncated", {}) != truncated or ("Source" in values and "Source" not in pages):
        raise RuntimeError(INVALID_PAGE)
    if "Source" in pages and "source_length" in result:
        if type(result["source_length"]) is not int or result["source_length"] != pages["Source"]["total_chars"]:
            raise RuntimeError(INVALID_PAGE)

    attributes = values.get("Attributes", values.get("AttributesSerialize"))
    attr_pages = result.get("attribute_pages", {})
    if not isinstance(attr_pages, dict) or (attr_pages and not isinstance(attributes, dict)):
        raise RuntimeError(INVALID_PAGE)
    if isinstance(attributes, dict):
        for key, item in attributes.items():
            if isinstance(item, dict) and item.get("type") == "String" and "value" in item and key not in attr_pages:
                raise RuntimeError(INVALID_PAGE)
    attr_more = False
    for key, page in attr_pages.items():
        item = attributes.get(key)
        if isinstance(item, dict) and item.get("type") == "String":
            item = item.get("value")
        attr_more |= _more(page, item, offset, max_chars)
    if attr_pages or "attribute_next_offset" in result:
        _cursor(result, "attribute_next_offset", offset + max_chars if attr_more else None)
    _cursor(result, "next_offset", offset + max_chars if truncated or attr_more else None)


def _get_options(request):
    if type(request.get("decode_attributes", False)) is not bool:
        raise ValueError("decode_attributes must be boolean")
    running = request.get("action") == "run"
    for name, low, high in (("offset", 0, MAX_OFFSET), ("max_chars", 1, MAX_CHARS)):
        if name in request and (type(request[name]) is not int or not low <= request[name] <= high):
            raise ValueError(f"{name} must be an integer between {low} and {high}")
    if (request.get("decode_attributes") or not running and ("offset" in request or "max_chars" in request)) \
            and request.get("action") != "get":
        raise ValueError("offset, max_chars and decode_attributes require action=get")
    if request.get("properties") is not None and (not isinstance(request["properties"], list)
                                                 or not all(isinstance(name, str) for name in request["properties"])):
        raise ValueError("properties must be an array of names")


def _run_options(request):
    given = [name for name in ("code", "script", "args", "timeout") if request.get(name) is not None]
    if request.get("action") != "run":
        if given:
            raise ValueError("code, script, args and timeout require action=run")
        return
    if ("code" in given) == ("script" in given):
        raise ValueError("run needs code (Luau text) or script (a .luau file), one of them")
    if not isinstance(request.get("args") or [], list) or not all(isinstance(a, str) for a in request.get("args") or []):
        raise ValueError("args must be a list of texts")
    if "timeout" in given and (type(request["timeout"]) is not int or not 1 <= request["timeout"] <= MAX_RUN_SECONDS):
        raise ValueError(f"timeout must be an integer between 1 and {MAX_RUN_SECONDS}")


def rbxl_query(request: dict) -> dict:
    """Request fields are documented in tools/src/bin/rbx_query.rs."""
    if not request.get("file"):
        raise ValueError("file is required")
    action = request.get("action", "tree")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    _get_options(request)
    _run_options(request)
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
            if action == "get":
                raise RuntimeError(f"rbx_query get failed to return JSON (exit {completed.returncode})")
            raise RuntimeError(f"rbx_query failed: {(completed.stderr or completed.stdout).strip()[-500:]}")
    if "error" in result:
        if action == "scan" and str(result["error"]).startswith("unknown action"):
            raise RuntimeError("This rbx_query is too old to scan. Update the binary.")
        if action == "run" and str(result["error"]).startswith("unknown action"):
            raise RuntimeError("This rbx_query is too old to run a script. Update the binary.")
        error = ValueError(result["error"])
        if result.get("output"):  # what the script printed before it stopped
            error.details = {key: result[key] for key in ("output", "output_chars", "next_offset") if key in result}
        raise error
    if action == "get":
        properties = result.get("properties")
        if isinstance(properties, dict):
            # Older binaries included the script body in an unfiltered get.
            for name in list(properties):
                if name.casefold() == "source" and name not in request.get("properties", []):
                    properties.pop(name)
                elif (name in ("Attributes", "AttributesSerialize") and not request.get("decode_attributes")
                      and not {"Attributes", "AttributesSerialize"}.intersection(request.get("properties", []))):
                    properties.pop(name)
        if "offset" in request or "max_chars" in request:
            require_pages(result, request.get("offset", 0), request.get("max_chars", DEFAULT_CHARS))
        if request.get("decode_attributes") and result.get("attribute_status") not in (
                "ok", "partial", "missing", "not_selected", "limit_exceeded", "invalid_or_unsupported"):
            raise RuntimeError("rbx_query did not report attribute decoding status. Update the binary.")
    return result


class Server:
    """`rbx_query --serve`, one JSON line in and one out."""

    def __init__(self, binary, identity, *, reply_limit=None):
        self.identity = identity
        self.reply_limit = reply_limit
        self.process = subprocess.Popen([str(binary), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                        creationflags=NO_WINDOW)
        self.lines = queue.Queue(maxsize=2)
        self.timer = None
        threading.Thread(target=self.read, name="rbx_query", daemon=True).start()

    def read(self):
        try:
            limit = self.reply_limit
            while line := self.process.stdout.readline(limit + 1 if limit else -1):
                if limit and (len(line) > limit or not line.endswith("\n")):
                    break
                self.lines.put_nowait(line)
        except (OSError, ValueError, queue.Full):
            pass
        try:
            self.lines.put_nowait(None)
        except queue.Full:
            pass

    def line(self, seconds):
        """None when the process ended or wrote something that is not a JSON object. Raises TimeoutError."""
        try:
            text = self.lines.get(timeout=seconds)
        except queue.Empty:
            raise TimeoutError from None
        try:
            value = json.loads(text) if text else None
        except (ValueError, RecursionError):
            value = None
        return value if isinstance(value, dict) else None

    def ready(self):
        try:
            return (self.line(READY_SECONDS) or {}).get("ready") == "rbx_query"
        except TimeoutError:
            return False

    def ask(self, request, *, timeout=None):
        self.rest(None)
        try:
            self.process.stdin.write(json.dumps(request) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError):
            return None
        answer = self.line(REQUEST_SECONDS if timeout is None else timeout)
        if answer is not None and timeout is None:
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
                self.process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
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
