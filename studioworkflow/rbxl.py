"""Offline queries of .rbxl/.rbxm/.rbxlx/.rbxmx files through the rbx_query binary.

The MCP server sets KEEP_OPEN. A batch can opt in per query with keep_open=True."""

from __future__ import annotations

import atexit
import json
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .binaries import _resolve, build_hint, cargo_binary, on_path, query_detail

REPOSITORY = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ACTIONS = ("tree", "find", "scan", "get", "export", "run")
DEFAULT_CHARS = 2000
MAX_CHARS = 16_000
MAX_RUN_SECONDS = 50
RUN_MEMORY, MAX_RUN_MEMORY = 256, 1024
MAX_RUN_FILES = 64
MAX_OFFSET = 2_147_483_647
INVALID_PAGE = "Missing or inconsistent rbx_query text pages. Update the binary."
REQUEST_SECONDS = 120
KEEP_OPEN = False
# The last file and the columns read from it stay in memory, and an XML one whole, so an idle server is closed.
IDLE_SECONDS = 300
# A binary without --serve reads stdin to the end and never reports ready.
READY_SECONDS = 3
_REQUEST = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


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
    names = request.get("properties")
    if names is not None and (not isinstance(names, list) or not all(isinstance(name, str) and name for name in names)):
        raise ValueError("properties must be an array of names")


def _run_options(request):
    given = [name for name in ("code", "script", "args", "files", "timeout", "memory") if request.get(name) is not None]
    if request.get("action") != "run":
        if given:
            raise ValueError("code, script, args, files, timeout and memory require action=run")
        return
    if ("code" in given) == ("script" in given):
        raise ValueError("run needs code (Luau text) or script (a .luau file), one of them")
    key = "code" if "code" in given else "script"
    if not isinstance(request[key], str) or not request[key]:
        raise ValueError(f"{key} must be non-empty text")
    args = request.get("args")
    if args is not None and (not isinstance(args, list) or not all(isinstance(a, str) for a in args)):
        raise ValueError("args must be a list of texts")
    files = request.get("files")
    if files is not None and (not isinstance(files, list) or len(files) > MAX_RUN_FILES
                              or not all(isinstance(path, str) and path for path in files)):
        raise ValueError(f"files must be a list of up to {MAX_RUN_FILES} text file paths")
    for name, low, high in (("timeout", 1, MAX_RUN_SECONDS), ("memory", RUN_MEMORY, MAX_RUN_MEMORY)):
        if name in given and (type(request[name]) is not int or not low <= request[name] <= high):
            raise ValueError(f"{name} must be an integer between {low} and {high}")


def _free_memory():
    """MB that a new process could take without pushing others out, or None when the system does not say."""
    try:
        if sys.platform == "win32":
            import ctypes
            sizes = (ctypes.c_uint64 * 8)()  # MEMORYSTATUSEX: two 32-bit fields, then seven sizes in bytes
            sizes[0] = ctypes.sizeof(sizes)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(sizes)):
                return None
            return min(sizes[2], sizes[4]) >> 20  # physical and commit still free
        if sys.platform == "darwin":
            import ctypes
            level, total = ctypes.c_uint32(), ctypes.c_uint64()  # percent free, bytes installed
            for name, value in ((b"kern.memorystatus_level", level), (b"hw.memsize", total)):
                size = ctypes.c_size_t(ctypes.sizeof(value))
                if ctypes.CDLL(None).sysctlbyname(name, ctypes.byref(value), ctypes.byref(size), None, ctypes.c_size_t(0)):
                    return None
            return total.value * level.value // 100 >> 20
        with open("/proc/meminfo", encoding="ascii") as info:
            return next((int(line.split()[1]) >> 10 for line in info if line.startswith("MemAvailable:")), None)
    except (OSError, ValueError, AttributeError):
        return None


def _require_memory(asked):
    free = _free_memory() if asked > RUN_MEMORY else None
    if free is not None and free < asked:
        raise ValueError(f"memory={asked} was refused: this computer has {free} MB free. Close something, ask for less, "
                         f"or leave memory out for the usual {RUN_MEMORY} MB. The script did not run")


def _request_text(request):
    text = _REQUEST.encode(request)
    # Unpaired surrogates cannot be encoded as UTF-8.
    if not text.isascii() and re.search(r"[\ud800-\udfff]", text):
        return json.dumps(request)
    return text


def _one_off(binary, request):
    completed = subprocess.run([str(binary)], input=_request_text(request), capture_output=True, text=True,
                               encoding="utf-8", timeout=REQUEST_SECONDS, creationflags=NO_WINDOW)
    try:
        result = json.loads(completed.stdout)
    except (ValueError, RecursionError):
        result = None
    if completed.returncode != 0 and not (isinstance(result, dict) and "error" in result):
        result = None
    if not isinstance(result, dict):
        if request.get("action") == "get":
            raise RuntimeError(f"rbx_query get failed to return JSON (exit {completed.returncode})")
        raise RuntimeError(f"rbx_query failed: {(completed.stderr or completed.stdout).strip()[-500:]}")
    return result


def rbxl_query(request: dict, *, keep_open=None) -> dict:
    """Request fields are documented in tools/src/bin/rbx_query.rs."""
    if not request.get("file"):
        raise ValueError("file is required")
    action = request.get("action", "tree")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    _get_options(request)
    _run_options(request)
    request = {key: value for key, value in request.items() if value is not None}
    _require_memory(request.get("memory", 0))
    if keep_open is None:
        keep_open = KEEP_OPEN
    binary, result = _persistent_query(request) if keep_open else (query_binary(), None)
    if result is None:
        result = _one_off(binary, request)
    elif "memory" in request and (result.get("stopped") or result).get("peak_mb", request["memory"] / 2) > RUN_MEMORY:
        # The allocator keeps what a script freed: only the end of the process gives a raised limit back.
        # An answer without peak_mb used up to half of the limit.
        close_server()
    if "error" in result:
        if action == "scan" and str(result["error"]).startswith("unknown action"):
            raise RuntimeError(f"This rbx_query is too old to scan. Update the binary. {query_detail(binary)}")
        if action == "run" and str(result["error"]).startswith("unknown action"):
            raise RuntimeError(f"This rbx_query is too old to run a script. Update the binary. {query_detail(binary)}")
        if (action == "run" and "stopped" not in result and ("files" in request or "memory" in request)
                and re.search(r"A script is one file here|Pass other text in args|needs more than \d+ MB", str(result["error"]))):
            raise RuntimeError(f"This rbx_query is too old for files and memory. Update the binary. {query_detail(binary)}")
        error = ValueError(result["error"])
        details = {key: result[key] for key in ("output", "output_chars", "next_offset") if key in result}
        if not result.get("output"):
            details = {}
        details.update({key: result[key] for key in ("stopped", "missing") if result.get(key)})
        if details:
            error.details = details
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
        self.requests = queue.SimpleQueue()
        self.lines = queue.Queue(maxsize=2)
        self.closed = False
        self.eof = False
        self.timer = None
        self.worker = threading.Thread(target=self._exchange, name="rbx_query", daemon=True)
        self.process = subprocess.Popen([str(binary), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                        creationflags=NO_WINDOW)
        try:
            self.worker.start()
        except BaseException:
            self.close()
            raise

    def _exchange(self):
        # Both protocols send ready first. Callers serialize requests and discard the server on timeout.
        try:
            limit = self.reply_limit
            while not self.closed and (line := self.process.stdout.readline(limit + 1 if limit else -1)):
                if limit and (len(line) > limit or not line.endswith("\n")):
                    break
                self.lines.put_nowait(line)
                del line
                text = self.requests.get()
                if text is None or self.closed:
                    break
                self.process.stdin.write(text)
                del text
                self.process.stdin.write("\n")
                self.process.stdin.flush()
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            try:
                self.lines.put_nowait(None)
            except queue.Full:
                pass
            self._close_pipes()

    def _close_pipes(self):
        # Closing a pipe from another thread can block behind a stalled write or read.
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def line(self, seconds):
        """None when the process ended or wrote something that is not a JSON object. Raises TimeoutError."""
        try:
            text = self.lines.get(timeout=seconds)
        except queue.Empty:
            raise TimeoutError from None
        self.eof = text is None
        try:
            value = json.loads(text) if text else None
        except (ValueError, RecursionError):
            value = None
        return value if isinstance(value, dict) else None

    def ready(self):
        try:
            hello = self.line(READY_SECONDS)
        except TimeoutError:
            self.startup_error = f"timed out waiting for ready after {READY_SECONDS} s"
            return False
        if hello and hello.get("ready") == "rbx_query":
            return True
        if self.eof:
            code = self.process.poll()
            self.startup_error = (f"exited before ready (exit {code})" if code is not None
                                  else "closed its output before ready")
        else:
            self.startup_error = "sent an incompatible ready message"
        return False

    def ask(self, request, *, timeout=None):
        if self.closed or self.eof:
            return None
        deadline = time.monotonic() + (REQUEST_SECONDS if timeout is None else timeout)
        try:
            text = _request_text(request)
        except (OSError, ValueError):
            return None
        if time.monotonic() >= deadline:
            raise TimeoutError
        self.requests.put(text)
        del text
        answer = self.line(max(0, deadline - time.monotonic()))
        if answer is not None and timeout is None:
            self.idle_until = time.monotonic() + IDLE_SECONDS
            if self.timer is None:
                self._schedule(IDLE_SECONDS)
        return answer

    def _schedule(self, seconds):
        self.timer = threading.Timer(seconds, expire, (self, True))
        self.timer.daemon = True
        self.timer.start()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.requests.put(None)
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        deadline = time.monotonic() + 2
        if self.process.poll() is None:
            try:
                self.process.kill()
                self.process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if self.worker.is_alive():
            self.worker.join(timeout=max(0, deadline - time.monotonic()))
        elif self.worker.ident is None:
            self._close_pipes()  # start failed before the worker took ownership


SERVER_LOCK = threading.RLock()
SERVER = {"running": None, "without": None}  # without: identity of a binary that has no --serve


def identity_of(binary):
    try:
        info = Path(binary).stat()
        return str(binary), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except OSError:
        return str(binary), None


def close_server():
    with SERVER_LOCK:
        server, SERVER["running"] = SERVER["running"], None
    if server is not None:
        server.close()


def expire(server, idle=False):
    with SERVER_LOCK:
        if SERVER["running"] is not server:
            return
        if idle:
            # A request may have finished while this timer waited for SERVER_LOCK.
            remaining = server.idle_until - time.monotonic()
            if remaining > 0:
                server._schedule(remaining)
                return
        SERVER["running"] = None
    server.close()


atexit.register(close_server)


def _persistent_query(request):
    with SERVER_LOCK:
        server = SERVER["running"]
        if server is not None and server.process.poll() is None:
            # A cached checksum can qualify an existing process only. Never launch the probe result.
            candidate, _ = _resolve("rbx_query", REPOSITORY, on_path, fresh=False)
            if candidate is not None and server.identity == identity_of(candidate):
                result = _ask(server, request)
                if result is not None:
                    return candidate, result
                return query_binary(), None
        binary = query_binary()
        if SERVER["without"] is not None and SERVER["without"] == identity_of(binary):
            return binary, None
        result = served(binary, request)
        if result is None:
            # A failed startup or first request may have outlived the verified executable.
            binary = query_binary()
        return binary, result


def _ask(server, request):
    try:
        answer = server.ask(request)
    except TimeoutError:
        close_server()
        raise RuntimeError(f"rbx_query did not answer within {REQUEST_SECONDS} s") from None
    except BaseException:
        close_server()  # an interrupted exchange can still leave a reply in the queue
        raise
    if answer is None:
        close_server()
    return answer


def served(binary, request):
    """None means run the binary once instead. That also covers a server that died mid-answer, since a one-off
    run then reports why."""
    identity = identity_of(binary)
    with SERVER_LOCK:
        if SERVER["without"] == identity:
            return None
        server = SERVER["running"]
        if server is not None and (server.identity != identity or server.process.poll() is not None):
            close_server()
            server = None
        if server is None:
            try:
                server = Server(binary, identity)
            except OSError:
                return None
            try:
                if not server.ready():
                    SERVER["without"] = identity
                    return None
                SERVER["running"] = server
            finally:
                if SERVER["running"] is not server:
                    server.close()
        return _ask(server, request)
