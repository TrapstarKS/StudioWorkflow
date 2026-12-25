"""Exclusive, short-lived guest script snapshots. Never link to the editable mirror."""

import contextlib
import os
from pathlib import Path
import stat
import tempfile
import threading
import time

from . import play_inputs as inputs


_lock = threading.Lock()
_slots = {}
_MAX_SLOTS = 2


def _scan(root, checkpoint):
    stamps = {}
    pending = [root]
    entries = total = 0
    while pending:
        path = pending.pop()
        stamps[path] = inputs._stamp(inputs._inspect(path, True))
        with os.scandir(path) as listing:
            for entry in listing:
                checkpoint()
                entries += 1
                if entries > inputs.MAX_ENTRIES:
                    raise ValueError("local_scripts exceeds the inspection limit")
                if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                    pending.append(Path(entry.path))
                elif entry.name.endswith(".luau"):
                    file = Path(entry.path)
                    info = inputs._inspect(file, False)
                    total += info.st_size
                    if total > inputs.MAX_BYTES:
                        raise ValueError("local_scripts exceeds the snapshot limit")
                    stamps[file] = inputs._stamp(info)
    return stamps


def _same(left, right, checkpoint):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with contextlib.ExitStack() as stack:
        handles = []
        for path, stamp in (left, right):
            reader = stack.enter_context(os.fdopen(os.open(path, flags), "rb"))
            opened = os.fstat(reader.fileno())
            # On Windows the path and handle may report different kinds of ctime.
            handle_stamp = (*stamp[:-1], opened.st_ctime_ns) if os.name == "nt" else stamp
            inputs._check(opened, handle_stamp)
            handles.append((reader, handle_stamp))
        remaining = left[1][3]
        same = remaining == right[1][3]
        while same and remaining:
            checkpoint()
            n = min(remaining, 256 * 1024)
            a, b = (reader.read(n) for reader, _ in handles)
            same = len(a) == n and a == b
            remaining -= n
        for reader, stamp in handles:
            inputs._check(os.fstat(reader.fileno()), stamp)
        return same


def _refresh(root, target, job):
    deadline = time.monotonic() + inputs.SNAPSHOT_SECONDS

    def checkpoint():
        job.raise_if_cancelled()
        if time.monotonic() >= deadline:
            raise RuntimeError("local_scripts snapshot timed out")

    parents = {p: inputs._stamp(inputs._inspect(p, True))
               for p in (root.parent.parent, root.parent, target.parent)}
    source = _scan(root, checkpoint)
    cached = _scan(target, checkpoint)

    def names(folder, stamps):
        return {p.relative_to(folder).as_posix() for p, stamp in stamps.items() if stat.S_ISREG(stamp[2])}

    files = names(root, source)
    if files != names(target, cached):
        return False
    changed = []
    for name in files:
        checkpoint()
        a, b = root / name, target / name
        if not _same((a, source[a]), (b, cached[b]), checkpoint):
            changed.append(name)
            if len(changed) > 256:
                return False
    with contextlib.ExitStack() as stack:
        if changed:
            scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="sw-delta-"))
            try:
                paths = ["Files/" + name for name in changed]
                inputs.script_paths(paths, root.parent.name)
            except ValueError:
                return False
            delta = Path(inputs.snapshot_scripts(str(root), scratch, job, paths))
        for stamps in (parents, source, cached):
            for path, stamp in stamps.items():
                checkpoint()
                inputs._check(path.lstat(), stamp)
        for name in changed:
            checkpoint()
            os.replace(delta / name, target / name)
    return True


def _expire(key, directory, timer):
    with _lock:
        if _slots.get(key) != (directory, timer):
            return
        del _slots[key]
    directory.cleanup()


@contextlib.contextmanager
def snapshot(job):
    request = job.request
    source = request["local_scripts"]
    root = Path(source).absolute() if isinstance(source, str) else None
    eligible = (job.workspace and root and root.name == "Files" and root.parent.parent.name == "studio"
                and root.parent.parent.parent == Path(job.workspace).absolute() and ".." not in root.parts
                and not request.keys() & {"asset_auth", "profile_dir", "seed", "perf", "local_script_paths"}
                and request.get("allow_http", False) is False)
    key = (root, request.get("mode") == "check") if eligible else None
    reserved = False
    directory = None
    if key:
        with _lock:
            if key in _slots and _slots[key] is not None:
                directory, timer = _slots[key]
                timer.cancel()
                reserved = True
            elif key not in _slots and len(_slots) < _MAX_SLOTS:
                reserved = True
            if reserved:
                _slots[key] = None
    if not reserved:
        with tempfile.TemporaryDirectory(prefix="sw-scripts-", ignore_cleanup_errors=True) as scratch:
            yield inputs.snapshot_scripts(source, scratch, job, request.get("local_script_paths"))
        return
    keep = False
    try:
        if directory is not None and not _refresh(root, Path(directory.name) / "Files", job):
            directory.cleanup()
            directory = None
        if directory is None:
            directory = tempfile.TemporaryDirectory(prefix="sw-scripts-", ignore_cleanup_errors=True)
            inputs.snapshot_scripts(source, directory.name, job)
        yield str(Path(directory.name) / "Files")
        keep = not job.cancelled and isinstance(job.result, dict) and job.result.get("ok") is True
    finally:
        with _lock:
            if keep:
                timer = threading.Timer(60, lambda: _expire(key, directory, timer))
                timer.daemon = True
                _slots[key] = directory, timer
                timer.start()
            else:
                del _slots[key]
        if directory is not None and not keep:
            directory.cleanup()
