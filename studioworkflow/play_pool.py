"""Bounded Play workers. Studio identity is verified and pinned inside the child."""

import atexit
import contextlib
from functools import cache
import hashlib
import json
import os
from pathlib import Path
from queue import SimpleQueue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple
import weakref

from . import play_process, play_recovery

MAX_WORKSPACE = 2
MAX_TOTAL = 4
MAX_JOBS = 12
IDLE_SECONDS = 60
SETTLE_SECONDS = 5  # a place that finished its Play can take this long to leave memory
SETTLED_SECONDS = 2  # and has usually left by now, so a Play that comes before the check above measures first
MAX_SECONDS = 300
MAX_LINE = 8 << 20
MAX_PLACE = 256 << 20
MAX_RESIDENT = 1536 << 20  # measured after play_test gave back what it could, the same limit as in play_serve.rs
REAP_SECONDS = 120
EXIT_SECONDS = 1  # what a folder still held may add to the end of the server
FOLDERS = "sw-play-worker-", "sw-guest-assets-"
LEFTOVER_SECONDS = 24 * 60 * 60  # far past the longest life of a worker
RETRY_SECONDS = 15
HANDSHAKE_SECONDS = 8  # a busy computer can take over 2 s to start the binary, and a binary without --serve exits at once
HANDSHAKE_BACKOFF = 10 * 60
WHY = re.compile(r"[a-z ]{1,40}")

_lock = threading.Lock()
_workers = []
_support = {}
_unsupported_studio = {}
_closed = False
_swept = threading.Event()
_QUEUE_TIMEOUT = object()


class _Key(NamedTuple):
    workspace: tuple
    binary: tuple
    offline: bool
    settings: tuple
    studio: bool
    place: str
    place_id: int | None


def _identity(path, *, binary=False):
    path = Path(path).resolve(strict=True)
    info = path.stat()
    identity = os.path.normcase(str(path)), info.st_dev, info.st_ino
    return (identity, info.st_size, info.st_mtime_ns, info.st_ctime_ns) if binary else identity


def _fallback(job, reason):
    if job is not None:
        job.worker_fallback = reason


def _key(workspace, binary, request, env, *, job=None):
    if (not workspace or "TMPDIR" not in env or not request.get("file")
            or not Path(binary).is_absolute() or not Path(request["file"]).is_absolute()):
        return _fallback(job, "worker inputs unavailable")
    studio = request.get("asset_auth") == "studio"
    offline = request.get("mode") == "check"
    if "asset_account" in request or "asset_auth" in request and (not studio or offline):
        return _fallback(job, "asset mode")
    if "profile" in request or "profile_dir" in request or request.get("reset_profile", False) is not False:
        return _fallback(job, "profile")
    if "seed" in request or "seed_from_real" in request:
        return _fallback(job, "seed")
    if "perf" in request:
        return _fallback(job, "perf")
    if "replication" in request or "replication_v1" in request:
        return _fallback(job, "replication")
    if request.get("allow_http", False) is not False:
        return _fallback(job, "game HTTP")
    try:
        if Path(request["file"]).stat().st_size > MAX_PLACE:
            return _fallback(job, "place size limit")
        root = _identity(workspace)
        place = os.path.normcase(str(Path(request["file"]).resolve(strict=True)))
        exe = _identity(binary, binary=True)
    except (OSError, ValueError):
        return _fallback(job, "worker inputs unavailable")
    settings = tuple(sorted((k, v) for k, v in env.items() if v != env["TMPDIR"]))
    return _Key(root, exe, offline, settings, studio, place, request.get("asset_place_id"))


@cache
def _windows_slot_api():
    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (w.LPVOID, w.BOOL, w.LPCWSTR)
    kernel.CreateMutexW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    return kernel


def _windows_slot(root):
    """A named object exists only while a host owns this workspace slot, even after a crash."""
    import ctypes as c

    kernel = _windows_slot_api()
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
    _finish(cache.directory.cleanup)


@contextlib.contextmanager
def guest_support(key, environment):
    """Private disk cache across guest worker replacements. No account or offline check enters it."""
    cache = None
    if key is not None and not key.offline and not key.studio:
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
        discard = False
        with _lock:
            cache.users -= 1
            if not cache.users and not _closed:
                delay = max(0, min(MAX_SECONDS, cache.deadline - time.monotonic()))
                cache.timer = threading.Timer(delay, _discard_support, (key, cache))
                cache.timer.daemon = True
                try:
                    cache.timer.start()
                except RuntimeError:
                    discard = True
        if discard or _closed:
            _discard_support(key, cache)


@cache
def _windows_memory_api():
    import ctypes as c
    from ctypes import wintypes as w

    class Counters(c.Structure):
        _fields_ = [("size", w.DWORD), ("faults", w.DWORD), ("peak", c.c_size_t),
                    ("resident", c.c_size_t), ("other", c.c_size_t * 6)]

    query = c.WinDLL("psapi").GetProcessMemoryInfo
    query.argtypes = (w.HANDLE, c.POINTER(Counters), w.DWORD)
    return query, Counters


def _resident(process):
    """Bytes in memory, None when they cannot be read and 0 on a system that does not tell."""
    if sys.platform == "darwin":
        from . import mac_process
        try:
            return mac_process.resident_bytes(process.pid)
        except (OSError, AttributeError):
            return None
    if os.name != "nt":
        if os.path.isfile("/proc/self/statm"):
            try:
                resident = int(Path(f"/proc/{process.pid}/statm").read_text().split()[1])
                return resident * os.sysconf("SC_PAGE_SIZE")
            except (IndexError, ValueError, OSError):
                return None
        return 0
    import ctypes as c

    query, Counters = _windows_memory_api()
    info = Counters()
    info.size = c.sizeof(info)
    return info.resident if query(int(process._handle), c.byref(info), c.sizeof(info)) else None


def _large(process):
    """What the process holds in memory when that is too much to keep waiting, or None."""
    try:
        resident = _resident(process)
    except (OSError, AttributeError):
        resident = None
    if resident is None:
        return "memory unknown"
    return f"memory {resident >> 20} MB" if resident > MAX_RESIDENT else None


class _InvalidFrame(play_process.MissingReport):
    """A corrupt frame cannot request a fresh process, even during Studio preparation."""


def decode(text):
    return json.loads(text, object_pairs_hook=play_recovery._unique, parse_constant=play_recovery._finite,
                      parse_float=play_recovery._finite)


def valid_result(report):
    if not isinstance(report, dict):
        return False
    if "error" in report:
        return (report.get("ok", False) is False and isinstance(report["error"], str)
                and bool(report["error"].strip()))
    return type(report.get("ok")) is bool


def _line(process, limit):
    data = bytearray()
    while len(data) <= limit:
        part = process.stdout.read(min(play_process.BLOCK, limit + 1 - len(data)))
        if not part:
            if not data:
                raise BrokenPipeError
            break
        end = part.find(b"\n")
        if end < 0:
            data.extend(part)
            continue
        if end != len(part) - 1 or len(data) + len(part) > limit:
            break
        if data:
            data.extend(part)
            part = data
        text = part.decode("utf-8")
        del data, part
        return decode(text)
    raise ValueError("incomplete or oversized Play response")


class _Worker:
    def __init__(self, key):
        self.key = key
        self.busy = True
        self.born = time.monotonic()
        self.used = self.born
        self.count = 0
        self.timer = self.process = self.close_tree = self.scratch = self.io = self.slot = self.failed = None
        self.killed = self.settling = False
        self.stop = threading.Event()
        self.inbox = SimpleQueue()
        self.leases = contextlib.ExitStack()

    def stale(self, now):
        return now - self.used >= IDLE_SECONDS or now - self.born >= MAX_SECONDS or self.count >= MAX_JOBS

    def kill(self):
        """Ends the process without waiting for it. The job handle closes once, also when close() comes again."""
        close_tree, self.close_tree = self.close_tree, None
        if close_tree is not None:
            self.killed = True
            close_tree()
            # Only the Play it died in: the peak covers every run of this process.
            if self.failed is not None and (peak := getattr(self, "worker_peak_bytes", None)):
                self.failed.worker_peak_bytes = peak
                self.failed.worker_limit_bytes = self.worker_limit_bytes

    def close(self):
        """RuntimeError when the process has not ended yet, OSError when only its folder is still held. Call again."""
        if self.timer:
            self.timer.cancel()
        self._stop_io()
        try:
            if self.process is not None:
                workers = {"stdin": self.io, "stdout": self.io} if self.io else {}
                self.kill()
                # Popen.kill takes a process that is still ending for one that ended, with its folder still in use.
                play_process._cleanup(self.process, workers, self.stop, None, self.kill if self.killed else None)
                self.process = None
        finally:
            self.leases.close()
            if self.slot:
                self.slot()
                self.slot = None
        if self.scratch:
            self.scratch.cleanup()
            self.scratch = None

    def _stop_io(self):
        if not self.stop.is_set():
            self.stop.set()
            self.inbox.put(None)

    def _pump(self):
        # One owner and one outstanding exchange per worker, including Studio's separate start authorization.
        while (item := self.inbox.get()) is not None:
            job, payload, output, deadline = item
            del item
            try:
                with job.lock:
                    if self.stop.is_set() or getattr(job, "cancelled", False):
                        return
                    if deadline <= time.monotonic():
                        output.append(_QUEUE_TIMEOUT)
                        return
                limit = play_process.MAX_STDOUT if payload else 128
                if payload is not None:
                    play_process._transfer(self.process.stdin, "stdin", payload, None, self.stop, None)
                    if self.stop.is_set():
                        return
                del payload
                output.append(_line(self.process, limit))
            except (ValueError, RecursionError):
                output.append(None)
                return
            except OSError:
                return
            finally:
                with job.lock:
                    if not self.stop.is_set():
                        job._io_ready.set()
                del job, output

    def exchange(self, job, payload, deadline):
        output = []
        with job.lock:
            job.raise_if_cancelled()
            job._io_ready.clear()
            job.process = self.process
            job.owns_tree = True
        try:
            if deadline <= time.monotonic():
                raise subprocess.TimeoutExpired("play_test", 0)
            if self.io is None:
                self.io = threading.Thread(target=self._pump, daemon=True, name="play_test worker I/O")
                self.io.start()
            self.inbox.put((job, payload, output, deadline))
            del payload
            done = job._io_ready.wait(max(0, deadline - time.monotonic()))
            job.raise_if_cancelled()
            if not done or time.monotonic() >= deadline or (output and output[0] is _QUEUE_TIMEOUT):
                raise subprocess.TimeoutExpired("play_test", 0)
            if not output:
                raise play_process.MissingReport("Invalid play_test worker response.", self.process.poll())
            if not isinstance(output[0], dict):
                raise _InvalidFrame("Invalid play_test worker response.", self.process.poll())
            return output[0]
        except BaseException:
            self.failed = job
            self._stop_io()
            raise
        finally:
            with job.lock:
                job.process = None
                job.owns_tree = False
                job._io_ready.clear()

    def start(self, job, command, environment, deadline):
        if os.name == "nt":
            self.slot = _windows_slot(self.key.workspace[0])
            if self.slot is None:
                _fallback(job, "workspace slots busy")
                return False
        self.scratch = tempfile.TemporaryDirectory(prefix="sw-play-worker-")
        folder = self.scratch.name
        studio = self.key.studio
        expected = {"serve": 1}
        if studio:
            env = dict(environment)
            env.pop("SW_PLAY_GUEST_SUPPORT", None)
            expected.update(serve=2, asset_auth="studio")
        else:
            env = dict(self.leases.enter_context(guest_support(self.key, environment)))
            env.update(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"), folder))
        env.update(dict.fromkeys(("TEMP", "TMP", "TMPDIR"), folder))
        job.raise_if_cancelled()
        if deadline <= time.monotonic():
            raise subprocess.TimeoutExpired("play_test", 0)
        self.process = subprocess.Popen(
            [*command, "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, cwd=folder, env=env, start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if os.name == "nt":
            self.close_tree = play_process._windows_job(self.process, memory_limit=3 << 30, report_to=self)
        else:
            self.close_tree = play_process.own_group(self.process)
        handshake = time.monotonic() + HANDSHAKE_SECONDS
        try:
            reply = self.exchange(job, None, min(deadline, handshake))
        except subprocess.TimeoutExpired:
            if not studio or deadline < handshake:
                raise
            _fallback(job, "worker handshake timeout")
            reply = {}
        if type(reply.get("serve")) is int and reply == expected:
            if studio:
                with _lock:
                    _unsupported_studio.pop(self.key.binary, None)
            return True
        if studio:
            incompatible = type(reply.get("serve")) is int and reply["serve"] != expected["serve"]
            with _lock:
                if self.key.binary not in _unsupported_studio and len(_unsupported_studio) >= 8:
                    del _unsupported_studio[next(iter(_unsupported_studio))]
                _unsupported_studio[self.key.binary] = None if incompatible else time.monotonic() + HANDSHAKE_BACKOFF
        return False


def _rest(worker, seconds, *stage):
    """Under _lock. A worker without an expiry timer must retire immediately."""
    worker.timer = threading.Timer(seconds, _expire, (worker, worker.used, *stage))
    worker.timer.daemon = True
    try:
        worker.timer.start()
    except RuntimeError:
        return False
    return True


def _expire(worker, stamp, weigh=False):
    if weigh:
        with _lock:
            if worker not in _workers or worker.busy or worker.used != stamp:
                return
            process = worker.process
        large = _large(process)
    with _lock:
        if worker not in _workers or worker.busy or worker.used != stamp:
            return
        left = min(stamp + IDLE_SECONDS, worker.born + MAX_SECONDS) - time.monotonic()
        if weigh and not large and left > 0:
            worker.settling = False
            if _rest(worker, left):
                return
        _workers.remove(worker)
    _finish(worker.close)


def _take(key, *, job=None):
    _sweep()
    discard = []
    with _lock:
        if _closed:
            return _fallback(job, "server closing")
        now = time.monotonic()
        if key.studio and key.binary in _unsupported_studio:
            until = _unsupported_studio[key.binary]
            if until is not None and now >= until:
                del _unsupported_studio[key.binary]
            elif not any(w.key == key and not w.busy and not w.stale(now) for w in _workers):
                return _fallback(job, "studio worker unsupported" if until is None else "studio handshake backoff")
        for worker in list(_workers):
            if not worker.busy and worker.stale(now):
                _workers.remove(worker)
                discard.append(worker)
        candidates = [w for w in _workers if w.key.workspace == key.workspace]
        for worker in candidates:
            if not worker.busy and worker.key == key:
                worker.busy = True
                worker.timer.cancel()
                break
        else:
            if len(candidates) >= MAX_WORKSPACE or len(_workers) >= MAX_TOTAL:
                victims = candidates if len(candidates) >= MAX_WORKSPACE else _workers
                idle = min((w for w in victims if not w.busy), key=lambda w: w.used, default=None)
                if idle:
                    _workers.remove(idle)
                    discard.append(idle)
            worker = None
            if len(_workers) < MAX_TOTAL and sum(w.key.workspace == key.workspace for w in _workers) < MAX_WORKSPACE:
                worker = _Worker(key)
                _workers.append(worker)
            else:
                _fallback(job, "workers busy")
    # Keep the reservation while measuring. Other places can dispatch meanwhile.
    if worker and worker.settling and now - worker.used >= SETTLED_SECONDS and _large(worker.process):
        with _lock:
            _workers.remove(worker)
            discard.append(worker)
            if _closed:
                worker = _fallback(job, "server closing")
            else:
                worker = _Worker(key)
                _workers.append(worker)
    _close_all(discard)
    return worker


def _reap(close, limit=REAP_SECONDS):
    deadline, delay = time.monotonic() + limit, 0.05
    while time.monotonic() < deadline:
        time.sleep(delay)
        delay = min(delay * 2, 5)
        with contextlib.suppress(RuntimeError, OSError):
            return close()


def _finish(*closes):
    """Closes each one. What does not close at once keeps being tried in the background, and the first error of a
    process that has not ended is returned."""
    failure = None
    for close in closes:
        try:
            close()
        except (RuntimeError, OSError) as error:
            if isinstance(error, RuntimeError):
                failure = failure or error
            elif _closed:  # Windows holds the folder a moment longer, and no thread outlives the interpreter
                _reap(close, EXIT_SECONDS)
                continue
            with contextlib.suppress(RuntimeError):  # no thread starts once the interpreter is ending
                threading.Thread(target=_reap, args=(close,), daemon=True, name="play_test reaper").start()
    return failure


def _sweep():
    """Once per process, removes the folders of a host that was killed before it could."""
    if _swept.is_set():
        return
    with _lock:
        if _swept.is_set():
            return
        _swept.set()

    def sweep():
        with contextlib.suppress(OSError), os.scandir(tempfile.gettempdir()) as entries:
            for entry in entries:
                with contextlib.suppress(OSError):
                    if (entry.name.startswith(FOLDERS) and entry.is_dir(follow_symlinks=False)
                            and time.time() - entry.stat(follow_symlinks=False).st_mtime > LEFTOVER_SECONDS):
                        shutil.rmtree(entry.path, ignore_errors=True)

    with contextlib.suppress(RuntimeError):
        threading.Thread(target=sweep, daemon=True, name="play_test leftovers").start()


def _release(worker, keep, reported=False, settling=False):
    """Returns why a process that could wait for the next Play ended all the same."""
    ended = None
    with _lock:
        now = time.monotonic()
        worker.used, worker.settling = now, settling
        if keep:
            if _closed:
                ended = "server closing"
            elif worker.stale(now):
                ended = "run limit" if worker.count >= MAX_JOBS else "age limit"
            elif any(w.key == worker.key and not w.busy for w in _workers):
                ended = "another process waits for this place"
            else:
                worker.busy = False
                left = min(IDLE_SECONDS, MAX_SECONDS - (now - worker.born))
                scheduled = _rest(worker, min(SETTLE_SECONDS, left), True) if settling else _rest(worker, left)
                if scheduled:
                    return None
                ended = "timer unavailable"
        _workers.remove(worker)
    failure = _finish(worker.close)
    # A whole report stays valid when its process ends slowly on a busy computer.
    if failure is not None and not reported:
        raise failure
    return ended


def _spent(job, worker, frame, report, studio):
    """Why this process may not serve another Play, or None. A failed test alone is no reason."""
    if report.get("error"):
        return "run error"
    if frame["retire"]:
        why = frame.get("why")
        return why if isinstance(why, str) and WHY.fullmatch(why) else "told by play_test"
    if studio and report.get("asset_auth") != "studio":
        return "account not confirmed"
    if getattr(job, "one_use_place", False):
        return "live export used once"
    # Its memory leaves after the report. _expire measures it then.
    return None if frame.get("settling") is True else _large(worker.process)


def close_idle(workspace=None):
    root = _identity(workspace) if workspace is not None else None
    with _lock:
        idle = [w for w in _workers if not w.busy and (root is None or root == w.key.workspace)]
        for worker in idle:
            _workers.remove(worker)
    _close_all(idle)


def _close_all(idle):
    for worker in idle:
        with contextlib.suppress(OSError):
            worker.kill()
    _finish(*(worker.close for worker in idle))


# The first temporary folder registers an exit hook that deletes them all. Registered here, it runs after _shutdown
# and no longer finds a process working inside one.
weakref.finalize(_lock, int).detach()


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


def _can_retry(request):
    # Account workers cannot write profiles or use game HTTP. Never mix two capture attempts.
    if "capture_dir" not in request:
        return True
    try:
        with os.scandir(request["capture_dir"]) as entries:
            return next(entries, None) is None
    except (TypeError, ValueError, OSError):
        return False


def _studio_envelope(job, workspace, request, text):
    # Only _invoke's own compact serialization can go straight into a line.
    wire = getattr(job, "_wire", None)
    if isinstance(wire, tuple) and len(wire) == 2 and wire[0] is text and wire[1] is request:
        return f'{{"workspace":{json.dumps(workspace)},"play":{text}}}'
    return json.dumps({"workspace": workspace, "play": request}, separators=(",", ":"))


def run(job, command, request, text, deadline, environment):
    """None is ineligible. False asks the host for one isolated attempt within the original deadline."""
    job.worker_fallback = None
    studio = request.get("asset_auth") == "studio"
    if (not command or list(command[1:]) != (["--asset-auth", "studio"] if studio else [])
            or "file" not in request or "TMPDIR" not in environment
            or not getattr(job, "workspace", None)):
        return None
    if len(text) >= MAX_LINE:
        return _fallback(job, "request size limit")
    key = _key(job.workspace, command[0], request, environment, job=job)
    if key is None:
        return None
    if studio:
        text = _studio_envelope(job, key.workspace[0], request, text)
        if len(text) >= MAX_LINE:
            return _fallback(job, "request size limit")
    if request.get("reset_failed_assets") is True:
        close_idle(job.workspace)
    worker = _take(key, job=job)
    if worker is None:
        return None
    keep = reported = settling = False
    spent = None
    try:
        job.raise_if_cancelled()
        if worker.process is None:
            try:
                if not worker.start(job, command, environment, deadline):
                    if not job.worker_fallback:
                        _fallback(job, "worker handshake failed")
                    return False
            except (OSError, subprocess.TimeoutExpired, play_process.MissingReport) as error:
                job.raise_if_cancelled()
                _fallback(job, "worker handshake timeout" if isinstance(error, subprocess.TimeoutExpired)
                          else "worker startup failed")
                return False
        if worker.process.poll() is not None:
            _fallback(job, "worker exited")
            return False
        worker.count += 1
        attempt = deadline
        if studio:
            attempt -= min(RETRY_SECONDS, max(0, deadline - time.monotonic()) / 3)
        try:
            frame = worker.exchange(job, (text + "\n").encode("utf-8"), attempt)
        except _InvalidFrame:
            raise
        except (subprocess.TimeoutExpired, play_process.MissingReport):
            if not studio:
                raise
            # Stop and reap before checking for partial output or starting another process.
            failed, worker = worker, None
            _release(failed, False)
            job.raise_if_cancelled()
            if time.monotonic() < deadline and _can_retry(request):
                _fallback(job, "studio preparation failed")
                return False
            raise
        # Only the exact reply from an unused Studio start callback permits a fresh process.
        if (studio and type(frame.get("seq")) is int and frame["seq"] == worker.count
                and frame.get("retire") is True and frame.get("retry_fresh") is True and len(frame) == 3):
            _fallback(job, "studio requested fresh process")
            return False
        if studio and "prepared" in frame:
            if (frame.get("prepared") is not True or type(frame.get("seq")) is not int
                    or frame != {"seq": worker.count, "prepared": True}):
                raise play_process.MissingReport("Invalid play_test preparation.", worker.process.poll())
            # Once start leaves the host even a broken pipe can mean scripts ran.
            payload = json.dumps({"start": worker.count}) + "\n"
            frame = worker.exchange(job, payload.encode("ascii"), deadline)
        elif studio and not (isinstance(frame.get("result"), dict) and isinstance(frame["result"].get("error"), str)):
            raise play_process.MissingReport("Invalid play_test preparation.", worker.process.poll())
        report = frame.get("result")
        if (frame.keys() & {"prepared", "retry_fresh", "start", "serve"} or
                type(frame.get("seq")) is not int or frame["seq"] != worker.count or
                type(frame.get("retire")) is not bool or not valid_result(report)):
            raise play_process.MissingReport("Invalid play_test worker frame.", worker.process.poll())
        reported = True
        job.raise_if_cancelled()
        spent = _spent(job, worker, frame, report, studio)
        keep = spent is None
        settling = frame.get("settling") is True
        return (1 if report.get("error") else 0), report, ""
    finally:
        if worker is not None:
            spent = _release(worker, keep, reported, settling) or spent
            if spent:
                report["worker_retired"] = spent
        with job.lock:
            job.raise_if_cancelled()
            job._io_ready.clear()
