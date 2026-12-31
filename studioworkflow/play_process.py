"""Bounded binary pipes for a single play_test invocation."""

import atexit
from contextlib import suppress
from functools import cache
import os
import select
import signal
import subprocess
import sys
import threading
import time


# Six devices with 1 MiB of prints each can use 36 MiB in escaped JSON.
# Leave room for problems, probes, perf and capture metadata. PNGs stay on disk.
MAX_STDOUT = 64 * 1024 * 1024
MAX_STDERR = 1024 * 1024
BLOCK = 64 * 1024
CLEANUP_SECONDS = 2


class HostDeadline(subprocess.TimeoutExpired):
    """The text of TimeoutExpired reads like a command that failed."""

    def __init__(self, seconds, note=""):
        super().__init__("play_test", seconds)
        self.note = note

    def __str__(self):
        return (f"The host ended Play at its deadline of {self.timeout:.0f} s of real time, before a report arrived."
                f"{self.note} Ask for less in one run or raise real_seconds.")


class MissingReport(RuntimeError):
    def __init__(self, message, exit_code):
        super().__init__(message)
        self.exit_code = exit_code


@cache
def _windows_job_api():
    import ctypes as c
    from ctypes import wintypes as w

    class Limits(c.Structure):
        _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                    ("min_working_set", c.c_size_t), ("max_working_set", c.c_size_t),
                    ("active", w.DWORD), ("affinity", c.c_size_t), ("priority", w.DWORD),
                    ("scheduling", w.DWORD)]

    class Extended(c.Structure):
        _fields_ = [("limits", Limits), ("counters", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (w.LPVOID, w.LPCWSTR)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
    kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    with suppress(AttributeError):
        kernel.QueryInformationJobObject.argtypes = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD, w.LPDWORD)
    return kernel, Extended


def _windows_job(process, *, memory_limit=None, report_to=None):
    """Assign before writing stdin. Closing the last job handle terminates the tree."""
    import ctypes as c

    kernel, Extended = _windows_job_api()
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        raise c.WinError(c.get_last_error())
    try:
        config = Extended()
        config.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if memory_limit is not None:
            config.limits.flags |= 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY
            config.memory[1] = memory_limit
        if not kernel.SetInformationJobObject(handle, 9, c.byref(config), c.sizeof(config)):
            raise c.WinError(c.get_last_error())
        if not kernel.AssignProcessToJobObject(handle, int(process._handle)):
            raise c.WinError(c.get_last_error())
    except BaseException:
        kernel.CloseHandle(handle)
        raise

    def close():
        try:
            if report_to is not None:
                # PeakJobMemoryUsed is committed memory across this one Play's process tree.
                with suppress(OSError, AttributeError, c.ArgumentError):
                    query = kernel.QueryInformationJobObject
                    if query(handle, 9, c.byref(config), c.sizeof(config), None) and config.memory[3]:
                        report_to.worker_peak_bytes = config.memory[3]
                        report_to.worker_limit_bytes = memory_limit
        finally:
            kernel.CloseHandle(handle)

    return close


def _kill_group(process):
    # Only the owner reaps the leader. Until then its group ID cannot be reused.
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            kill_child(process)


class _Guard:
    """One helper process per server, started with its first Play. Without it a Play still ends by its own limit."""

    def __init__(self):
        self.lock = threading.Lock()
        self.groups = set()
        self.process = None

    def _send(self, text):
        self.process.stdin.write(text)

    def _start(self):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "play_guard.py")
        # Its own session, so a signal to the server's group does not reach it.
        self.process = subprocess.Popen([sys.executable, "-I", "-S", script], stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0,
                                        cwd="/", start_new_session=True)

    def add(self, pid):
        with self.lock:
            self.groups.add(pid)
            try:
                if self.process is not None and self.process.poll() is None:
                    return self._send(b"+%d\n" % pid)
                self._start()
                self._send(b"".join(b"+%d\n" % group for group in sorted(self.groups)))
            except (OSError, ValueError):
                pass

    def remove(self, pid):
        with self.lock:
            self.groups.discard(pid)
            with suppress(OSError, ValueError):
                if self.process is not None and self.process.poll() is None:
                    self._send(b"-%d\n" % pid)

    def close(self):
        with self.lock, suppress(OSError, ValueError, subprocess.TimeoutExpired):
            if self.process is not None:
                self.process.stdin.close()
                self.process.wait(timeout=1)


_guard = _Guard()
atexit.register(_guard.close)


def own_group(process):
    """The POSIX side of _windows_job. Returns what ends the group."""
    pid = process.pid
    _guard.add(pid)

    def close():
        _kill_group(process)
        _guard.remove(pid)
    return close


def kill_child(process):
    with suppress(OSError):
        if process is not None and process.poll() is None:
            process.kill()


def _pipe_ready(stream, writing, wake):
    if wake is None:
        return lambda: True
    # A descendant can inherit a pipe. Wake even if the child's exit gives us no EOF.
    if not hasattr(select, "poll"):
        readers, writers = ([wake], [stream]) if writing else ([wake, stream], [])
        return lambda: wake not in select.select(readers, writers, [])[0]
    poll = select.poll()
    poll.register(wake, select.POLLIN)
    poll.register(stream, select.POLLOUT if writing else select.POLLIN)

    def ready():
        for fd, _ in poll.poll():
            if fd == wake:
                return False
        return True

    return ready


def _transfer(stream, channel, payload, output, stop, wake, stdout_limit=None, fail_on_stderr=False):
    writing = channel == "stdin"
    ready = _pipe_ready(stream, writing, wake)
    if writing:
        single = isinstance(payload, (bytes, bytearray, memoryview))
        blocks = (payload,) if single else payload
        size = select.PIPE_BUF if wake is not None else BLOCK
        nonblocking = False
        if wake is not None and (not single or len(payload) > size):
            # poll guarantees only PIPE_BUF bytes. A larger write must still be interruptible.
            with suppress(OSError):
                os.set_blocking(stream.fileno(), False)
                size = BLOCK
                nonblocking = True
        if stop.is_set():
            return
        for block in blocks:
            pending = memoryview(block)
            while pending and not stop.is_set():
                if not ready() or stop.is_set():
                    return
                sent = stream.write(pending if len(pending) <= size else pending[:size])
                if sent is None and nonblocking:
                    continue
                if not sent:
                    raise BrokenPipeError
                if sent == len(pending):
                    break
                pending = pending[sent:]
            if stop.is_set():
                return
        return

    limit = min(MAX_STDOUT, stdout_limit or MAX_STDOUT) if channel == "stdout" else MAX_STDERR
    remaining = limit
    while not stop.is_set() and ready():
        chunk = stream.read(min(BLOCK, remaining + 1))
        if chunk == b"":
            return
        if channel == "stderr" and fail_on_stderr:
            return "Media process reported an error."
        remaining -= len(chunk)
        if remaining < 0:
            return f"play_test {channel} exceeded {limit} bytes. Reduce report size or split the run."
        if channel == "stdout":
            output.extend(chunk)


def _cleanup(process, workers, stop, wake, close_tree):
    deadline = time.monotonic() + CLEANUP_SECONDS
    threads = tuple(dict.fromkeys(workers.values()))
    stop.set()
    if wake:
        with suppress(OSError):
            os.close(wake[1])
    if close_tree is not None:
        close_tree()
    elif process.returncode is None:
        kill_child(process)
    if process.returncode is None:
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=CLEANUP_SECONDS / 2)
    if os.name == "nt":
        # Let normal EOF finish first. Interrupt only our own pending synchronous I/O.
        for thread in threads:
            if thread.is_alive():
                thread.join(0.02)
            if thread.is_alive():
                from .studio import _cancel_windows_io
                with suppress(OSError, AttributeError):
                    _cancel_windows_io(thread)
    for thread in threads:
        if thread.ident is not None:
            thread.join(max(0, deadline - time.monotonic()))
    if wake:
        with suppress(OSError):
            os.close(wake[0])
    for channel in ("stdin", "stdout", "stderr"):
        if channel not in workers or not workers[channel].is_alive():
            with suppress(OSError):
                stream = getattr(process, channel)
                if stream is not None:
                    stream.close()
    if process.returncode is None:
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=max(0, deadline - time.monotonic()))
    if process.returncode is None or any(t.is_alive() for t in threads):
        raise RuntimeError("play_test did not finish cleanup. Check the binary before retrying.")


def run(command, *, input, timeout, env, creationflags, job=None, stdout_limit=None, fail_on_stderr=False):
    deadline = time.monotonic() + timeout
    payload = input.encode("utf-8") if isinstance(input, str) else input
    output = bytearray()
    stop = threading.Event()
    ready = job._io_ready if job is not None else threading.Event()
    lock = threading.Lock()
    finished = []
    workers = {}
    wake = None

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired("play_test", timeout)
        return seconds

    def pump(channel, stream):
        try:
            with stream:
                error = _transfer(stream, channel, payload, output, stop, wake[0] if wake else None,
                                  stdout_limit, fail_on_stderr)
        except Exception:
            error = f"play_test {channel} communication failed. Check the binary and retry."
        with lock:
            finished.append(error)
            if error or len(finished) == 3:
                ready.set()

    if job is not None:
        job.raise_if_cancelled()
    # Both Play modes supply a private temporary directory and absolute input paths.
    scratch = env and env.get("TMPDIR")
    options = {"cwd": scratch, "start_new_session": os.name != "nt"} if scratch else {}
    close_tree = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   bufsize=0, env=env, creationflags=creationflags, **options)
    except (OSError, ValueError):
        if job is not None:
            job.raise_if_cancelled()
        raise RuntimeError("Could not start play_test. Check the binary and its execute permissions.") from None
    try:
        if scratch:
            try:
                if os.name == "nt":
                    # Exclude the capability probe and subsequent media encoder.
                    if getattr(job, "worker_mode", None) == "dedicated" and not fail_on_stderr:
                        close_tree = _windows_job(process, report_to=job)
                    else:
                        close_tree = _windows_job(process)
                else:
                    close_tree = own_group(process)
            except OSError:
                raise RuntimeError("Could not isolate the play_test process tree. No request was sent.") from None
        if job is not None:
            with job.lock:
                job.process = process
                job.owns_tree = close_tree is not None
                job.raise_if_cancelled()
        remaining()
        if os.name != "nt":
            wake = os.pipe()
        for channel in ("stdout", "stderr", "stdin"):
            if ready.is_set():
                break
            if channel == "stdin" and isinstance(payload, bytes) and not payload:
                # Codec discovery and MP4 verification only need EOF on this unbuffered pipe.
                pump(channel, process.stdin)
                continue
            thread = threading.Thread(target=pump, args=(channel, getattr(process, channel)),
                                      name=f"play_test {channel}", daemon=True)
            workers[channel] = thread
            thread.start()
        if not ready.wait(remaining()):
            raise subprocess.TimeoutExpired("play_test", timeout)
        if job is not None:
            job.raise_if_cancelled()
        with lock:
            for error in finished:
                if error:
                    raise RuntimeError(error)
        if close_tree is not None and job is not None:
            while True:
                job.raise_if_cancelled()
                try:
                    process.wait(timeout=min(0.1, remaining()))
                    break
                except subprocess.TimeoutExpired:
                    remaining()
        else:
            process.wait(timeout=remaining())
        remaining()
        try:
            text = output.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None:
            raise MissingReport("play_test stdout is not valid UTF-8. Check the binary.", process.returncode)
        return subprocess.CompletedProcess(command, process.returncode, text, "")
    except subprocess.TimeoutExpired:
        raise subprocess.TimeoutExpired("play_test", timeout) from None
    except OSError:
        raise RuntimeError("Could not communicate with play_test. Check the binary and retry.") from None
    finally:
        try:
            _cleanup(process, workers, stop, wake, close_tree)
        finally:
            output.clear()
        if job is not None:
            job.raise_if_cancelled()
