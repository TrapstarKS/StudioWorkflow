"""Bounded private guest processes. Never replay a job once its input may have reached a worker."""

import atexit
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from . import play_process

MAX_WORKSPACE = 2
MAX_TOTAL = 4
MAX_JOBS = 12
IDLE_SECONDS = 60
MAX_SECONDS = 300
MAX_LINE = 8 << 20
MAX_PLACE = 256 << 20
MAX_RESIDENT = 1024 << 20

_lock = threading.Lock()
_workers = []
_support = {}
_closed = False


def _identity(path):
    path = Path(path).resolve(strict=True)
    info = path.stat()
    return os.path.normcase(str(path)), info.st_dev, info.st_ino


def _key(workspace, binary, request, env):
    if (not workspace or "TMPDIR" not in env or not request.get("file")
            or not Path(binary).is_absolute() or not Path(request["file"]).is_absolute()):
        return None
    if (request.keys() & {"asset_auth", "asset_account", "profile", "profile_dir", "seed", "perf",
                          "seed_from_real", "replication", "replication_v1"}
            or request.get("allow_http", False) is not False or request.get("reset_profile", False) is not False):
        return None
    try:
        if Path(request["file"]).stat().st_size > MAX_PLACE:
            return None
        root = _identity(workspace)
        info = Path(binary).stat()
        exe = _identity(binary), info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except (OSError, ValueError):
        return None
    policy = request.get("mode") == "check"
    settings = tuple(sorted((k, v) for k, v in env.items() if v != env["TMPDIR"]))
    return root, exe, policy, settings


def _windows_slot(root):
    """A named object exists only while a host owns this workspace slot, even after a crash."""
    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (w.LPVOID, w.BOOL, w.LPCWSTR)
    kernel.CreateMutexW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    name = hashlib.sha256(os.fsencode(root)).hexdigest()
    for slot in range(MAX_WORKSPACE):
        c.set_last_error(0)
        handle = kernel.CreateMutexW(None, False, f"Local\\sw-play-{name}-{slot}")
        if not handle:
            continue
        if c.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            return lambda: kernel.CloseHandle(handle)
        kernel.CloseHandle(handle)
    return None


class _Support:
    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="sw-guest-assets-")
        self.deadline = time.monotonic() + MAX_SECONDS * 2
        self.users = 0
        self.timer = None


def _discard_support(key, cache):
    with _lock:
        if _support.get(key) is not cache or cache.users:
            return
        del _support[key]
    cache.directory.cleanup()


@contextlib.contextmanager
def guest_support(key, environment):
    """Private disk cache across guest worker replacements. No account or offline check enters it."""
    cache = None
    if key is not None and not key[2]:
        with _lock:
            if not _closed:
                cache = _support.get(key)
                if cache is None and len(_support) < MAX_TOTAL:
                    cache = _support[key] = _Support()
                if cache and time.monotonic() >= cache.deadline:
                    cache = None
                if cache:
                    if cache.timer:
                        cache.timer.cancel()
                    cache.users += 1
    if cache is None:
        yield environment
        return
    try:
        yield dict(environment, SW_PLAY_GUEST_SUPPORT=cache.directory.name)
    finally:
        with _lock:
            cache.users -= 1
            if not cache.users and not _closed:
                delay = max(0, min(MAX_SECONDS, cache.deadline - time.monotonic()))
                cache.timer = threading.Timer(delay, _discard_support, (key, cache))
                cache.timer.daemon = True
                cache.timer.start()
        if _closed:
            _discard_support(key, cache)


def _large(process):
    if os.name != "nt":
        return False
    import ctypes as c
    from ctypes import wintypes as w

    class Counters(c.Structure):
        _fields_ = [("size", w.DWORD), ("faults", w.DWORD), ("peak", c.c_size_t),
                    ("resident", c.c_size_t), ("other", c.c_size_t * 6)]

    query = c.WinDLL("psapi").GetProcessMemoryInfo
    query.argtypes = (w.HANDLE, c.POINTER(Counters), w.DWORD)
    info = Counters()
    info.size = c.sizeof(info)
    return (not query(int(process._handle), c.byref(info), c.sizeof(info))
            or info.resident > MAX_RESIDENT)


def _line(process, limit):
    data = bytearray()
    while len(data) <= limit:
        part = process.stdout.read(min(play_process.BLOCK, limit + 1 - len(data)))
        if not part:
            break
        data.extend(part)
        if b"\n" in part:
            if not part.endswith(b"\n") or b"\n" in part[:-1] or len(data) > limit:
                break
            return json.loads(data.decode("utf-8"))
    raise ValueError("incomplete or oversized Play response")


class _Worker:
    def __init__(self, key):
        self.key = key
        self.busy = True
        self.born = time.monotonic()
        self.used = self.born
        self.count = 0
        self.timer = self.process = self.close_tree = self.scratch = self.io = self.slot = None
        self.stop = threading.Event()
        self.leases = contextlib.ExitStack()

    def stale(self, now):
        return now - self.used >= IDLE_SECONDS or now - self.born >= MAX_SECONDS or self.count >= MAX_JOBS

    def close(self):
        if self.timer:
            self.timer.cancel()
        try:
            if self.process is not None:
                workers = {"stdout": self.io} if self.io else {}
                play_process._cleanup(self.process, workers, self.stop, None, self.close_tree)
                self.process = None
        finally:
            self.leases.close()
            if self.slot:
                self.slot()
                self.slot = None
        if self.scratch:
            self.scratch.cleanup()
            self.scratch = None

    def exchange(self, job, payload, deadline):
        output = []

        def pump():
            try:
                if payload is not None:
                    play_process._transfer(self.process.stdin, "stdin", payload, None, self.stop, None)
                output.append(_line(self.process, play_process.MAX_STDOUT if payload else 128))
            except (ValueError, OSError, RecursionError):
                pass
            finally:
                job._io_ready.set()

        with job.lock:
            job.raise_if_cancelled()
            job._io_ready.clear()
            job.process = self.process
            job.owns_tree = True
        try:
            if deadline <= time.monotonic():
                raise subprocess.TimeoutExpired("play_test", 0)
            self.io = threading.Thread(target=pump, daemon=True, name="play_test guest I/O")
            self.io.start()
            done = job._io_ready.wait(max(0, deadline - time.monotonic()))
            job.raise_if_cancelled()
            if not done:
                raise subprocess.TimeoutExpired("play_test", 0)
            self.io.join(timeout=max(0, deadline - time.monotonic()))
            if self.io.is_alive() or not output or not isinstance(output[0], dict):
                raise play_process.MissingReport("Invalid play_test worker response.", self.process.poll())
            self.io = None
            return output[0]
        finally:
            with job.lock:
                job.process = None
                job.owns_tree = False
                job._io_ready.clear()

    def start(self, job, command, environment, deadline):
        if os.name == "nt":
            self.slot = _windows_slot(self.key[0][0])
            if self.slot is None:
                return False
        self.scratch = tempfile.TemporaryDirectory(prefix="sw-guest-")
        folder = self.scratch.name
        env = dict(self.leases.enter_context(guest_support(self.key, environment)))
        # Do not inherit real account paths, even if a caller constructed an invalid environment.
        env.update(dict.fromkeys(("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"), folder))
        self.process = subprocess.Popen(
            [*command, "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, cwd=folder, env=env, start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if os.name == "nt":
            self.close_tree = play_process._windows_job(self.process, memory_limit=3 << 30)
        else:
            self.close_tree = lambda: play_process._kill_group(self.process)
        reply = self.exchange(job, None, min(deadline, time.monotonic() + 2))
        return type(reply.get("serve")) is int and reply == {"serve": 1}


def _expire(worker, stamp):
    with _lock:
        if worker not in _workers or worker.busy or worker.used != stamp:
            return
        _workers.remove(worker)
    worker.close()


def _take(key):
    with _lock:
        if _closed:
            return None
        candidates = [w for w in _workers if w.key[0] == key[0]]
        for worker in candidates:
            if not worker.busy and worker.key == key and not worker.stale(time.monotonic()):
                worker.busy = True
                worker.timer.cancel()
                return worker
        if len(candidates) >= MAX_WORKSPACE or len(_workers) >= MAX_TOTAL:
            return None
        worker = _Worker(key)
        _workers.append(worker)
        return worker


def _release(worker, keep):
    with _lock:
        now = time.monotonic()
        if keep and not _closed and not worker.stale(now):
            worker.busy = False
            worker.used = now
            worker.timer = threading.Timer(min(IDLE_SECONDS, MAX_SECONDS - (now - worker.born)),
                                           _expire, (worker, now))
            worker.timer.daemon = True
            worker.timer.start()
            return
        _workers.remove(worker)
    worker.close()


def close_idle(workspace=None):
    root = _identity(workspace) if workspace is not None else None
    with _lock:
        idle = [w for w in _workers if not w.busy and (root is None or root == w.key[0])]
        for worker in idle:
            _workers.remove(worker)
    for worker in idle:
        worker.close()


@atexit.register
def _shutdown():
    global _closed
    with _lock:
        _closed = True
        held = list(_support.items())
    close_idle()
    for key, cache in held:
        if cache.timer:
            cache.timer.cancel()
        _discard_support(key, cache)


def run(job, command, request, text, deadline, environment):
    """Return None when ineligible, False on pre-dispatch startup failure. Never retry after dispatch."""
    if (len(command) != 1 or "file" not in request or "TMPDIR" not in environment
            or not getattr(job, "workspace", None) or len(text) >= MAX_LINE):
        return None
    key = _key(job.workspace, command[0], request, environment)
    if key is None:
        return None
    if request.get("reset_failed_assets") is True:
        close_idle(job.workspace)
    worker = _take(key)
    if worker is None:
        return None
    keep = False
    try:
        job.raise_if_cancelled()
        if worker.process is None:
            try:
                if not worker.start(job, command, environment, deadline):
                    return False
            except (OSError, subprocess.TimeoutExpired, play_process.MissingReport):
                job.raise_if_cancelled()
                return False
        if worker.process.poll() is not None:
            return False
        worker.count += 1
        frame = worker.exchange(job, (text + "\n").encode("utf-8"), deadline)
        report = frame.get("result")
        if (type(frame.get("seq")) is not int or frame["seq"] != worker.count or
                type(frame.get("retire")) is not bool or not isinstance(report, dict) or
                type(report.get("ok")) is not bool and not isinstance(report.get("error"), str)):
            raise play_process.MissingReport("Invalid play_test worker frame.", worker.process.poll())
        job.raise_if_cancelled()
        if report.get("ok") is True and not frame["retire"] and not report.get("error"):
            with contextlib.suppress(OSError, AttributeError):
                keep = not _large(worker.process)
        return (1 if report.get("error") else 0), report, ""
    finally:
        _release(worker, keep)
        with job.lock:
            job.raise_if_cancelled()
            job._io_ready.clear()
