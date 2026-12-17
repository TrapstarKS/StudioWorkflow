"""Bounded binary pipes for a single play_test invocation."""

from contextlib import suppress
import os
import select
import subprocess
import threading
import time


# Six devices with 1 MiB of prints each can use 36 MiB in escaped JSON.
# Leave room for problems, probes, perf and capture metadata. PNGs stay on disk.
MAX_STDOUT = 64 * 1024 * 1024
MAX_STDERR = 1024 * 1024
BLOCK = 64 * 1024
CLEANUP_SECONDS = 2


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
    return lambda: all(fd != wake for fd, _ in poll.poll())


def _transfer(stream, channel, payload, output, stop, wake):
    writing = channel == "stdin"
    ready = _pipe_ready(stream, writing, wake)
    if writing:
        # A POSIX writable pipe guarantees space for PIPE_BUF bytes only.
        size = select.PIPE_BUF if wake is not None else BLOCK
        pending = memoryview(payload)
        while pending and not stop.is_set() and ready():
            sent = stream.write(pending[:size])
            if not sent:
                raise BrokenPipeError
            pending = pending[sent:]
        return

    limit = MAX_STDOUT if channel == "stdout" else MAX_STDERR
    remaining = limit
    while not stop.is_set() and ready():
        chunk = stream.read(min(BLOCK, remaining + 1))
        if chunk == b"":
            return
        remaining -= len(chunk)
        if remaining < 0:
            return f"play_test {channel} exceeded {limit} bytes. Reduce report size or split the run."
        if channel == "stdout":
            output.extend(chunk)


def _cleanup(process, workers, stop, wake):
    deadline = time.monotonic() + CLEANUP_SECONDS
    stop.set()
    if wake:
        with suppress(OSError):
            os.close(wake[1])
    if process.returncode is None:
        kill_child(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=CLEANUP_SECONDS / 2)
    if os.name == "nt":
        # Let normal EOF finish first. Interrupt only our own pending synchronous I/O.
        for thread in workers.values():
            if thread.is_alive():
                thread.join(0.02)
            if thread.is_alive():
                from .studio import _cancel_windows_io
                with suppress(OSError, AttributeError):
                    _cancel_windows_io(thread)
    for thread in workers.values():
        if thread.ident is not None:
            thread.join(max(0, deadline - time.monotonic()))
    if wake:
        with suppress(OSError):
            os.close(wake[0])
    for channel in ("stdin", "stdout", "stderr"):
        if channel not in workers or not workers[channel].is_alive():
            with suppress(OSError):
                getattr(process, channel).close()
    if process.returncode is None:
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=max(0, deadline - time.monotonic()))
    if process.returncode is None or any(t.is_alive() for t in workers.values()):
        raise RuntimeError("play_test did not finish cleanup. Check the binary before retrying.")


def run(command, *, input, timeout, env, creationflags, job=None):
    deadline = time.monotonic() + timeout
    payload = input.encode("utf-8")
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
                error = _transfer(stream, channel, payload, output, stop, wake[0] if wake else None)
        except Exception:
            error = f"play_test {channel} communication failed. Check the binary and retry."
        with lock:
            finished.append(error)
            if error or len(finished) == 3:
                ready.set()

    if job is not None:
        job.raise_if_cancelled()
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   bufsize=0, env=env, creationflags=creationflags)
    except (OSError, ValueError):
        if job is not None:
            job.raise_if_cancelled()
        raise RuntimeError("Could not start play_test. Check the binary and its execute permissions.") from None
    try:
        if job is not None:
            with job.lock:
                job.process = process
                job.raise_if_cancelled()
        remaining()
        if os.name != "nt":
            wake = os.pipe()
        for channel in ("stdout", "stderr", "stdin"):
            if ready.is_set():
                break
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
        process.wait(timeout=remaining())
        remaining()
        try:
            text = output.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None:
            raise RuntimeError("play_test stdout is not valid UTF-8. Check the binary.")
        return subprocess.CompletedProcess(command, process.returncode, text, "")
    except subprocess.TimeoutExpired:
        raise subprocess.TimeoutExpired("play_test", timeout) from None
    except OSError:
        raise RuntimeError("Could not communicate with play_test. Check the binary and retry.") from None
    finally:
        try:
            _cleanup(process, workers, stop, wake)
        finally:
            output.clear()
        if job is not None:
            job.raise_if_cancelled()
