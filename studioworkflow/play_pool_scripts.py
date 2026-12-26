"""Exclusive, short-lived guest script snapshots. Never link to the editable mirror."""

import contextlib
import os
from pathlib import Path
import tempfile
import threading
import time

from . import play_inputs as inputs


_lock = threading.Lock()
_slots = {}
_MAX_SLOTS = 2


def _scan(root, checkpoint):
    directories, files = [], {}
    pending = [(os.fspath(root), "")]
    entries = total = 0
    while pending:
        path, prefix = pending.pop()
        directories.append((path, inputs._stamp(inputs._inspect(path, True))))
        with os.scandir(path) as listing:
            for entry in listing:
                checkpoint()
                entries += 1
                if entries > inputs.MAX_ENTRIES:
                    raise ValueError("local_scripts exceeds the inspection limit")
                if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                    pending.append((entry.path, prefix + entry.name + "/"))
                elif entry.name.endswith(".luau"):
                    info = inputs._inspect(entry.path, False)
                    total += info.st_size
                    if total > inputs.MAX_BYTES:
                        raise ValueError("local_scripts exceeds the snapshot limit")
                    # Keep exact case even on Windows, without parsing each path again.
                    files[prefix + entry.name] = (entry.path, inputs._stamp(info))
    return directories, files


def _same(left, right, checkpoint):
    remaining = left[1][3]
    if remaining != right[1][3]:
        return False
    with inputs._script_reader(*left) as source, inputs._script_reader(*right) as cached:
        while remaining:
            checkpoint()
            chunk = os.read(source, min(remaining, inputs._BLOCK))
            if not chunk:
                return False
            offset = 0
            while offset < len(chunk):
                if offset:
                    checkpoint()
                part = os.read(cached, len(chunk) - offset)
                if not part or not chunk.startswith(part, offset):
                    return False
                offset += len(part)
            remaining -= len(chunk)
        return True


def _refresh(root, target, job, *, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + inputs.SNAPSHOT_SECONDS

    def checkpoint():
        job.raise_if_cancelled()
        if time.monotonic() >= deadline:
            raise RuntimeError("local_scripts snapshot timed out")

    parents = {p: inputs._stamp(inputs._inspect(p, True))
               for p in (root.parent.parent, root.parent, target.parent)}
    source_dirs, source = _scan(root, checkpoint)
    cached_dirs, cached = _scan(target, checkpoint)
    if source.keys() != cached.keys() or os.path.lexists(target / inputs.FOLDER_MARKER):
        return False
    changed = []
    for name, left in source.items():
        checkpoint()
        if not _same(left, cached[name], checkpoint):
            changed.append(name)
            if len(changed) > 256 or "\\" in name:
                return False
    with contextlib.ExitStack() as stack:
        if changed:
            scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="sw-delta-"))
            try:
                paths = ["Files/" + name for name in changed]
                inputs.script_paths(paths, root.parent.name)
            except ValueError:
                return False
            delta = Path(inputs.snapshot_scripts(str(root), scratch, job, paths, deadline=deadline))
        for stamps in (parents.items(), source_dirs, cached_dirs, source.values(), cached.values()):
            for path, stamp in stamps:
                checkpoint()
                inputs._check(os.lstat(path), stamp)
        for name in changed:
            checkpoint()
            os.replace(delta / name, target / name)
    checkpoint()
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
    options = getattr(job, "options", {})
    # Never retain host metadata or custom script roots in a shared snapshot.
    eligible = (job.workspace and root and root.name == "Files" and root.parent.parent.name == "studio"
                and not options.get("create_folders") and "script_root" not in options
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
        deadline = time.monotonic() + inputs.SNAPSHOT_SECONDS
        if directory is not None and not _refresh(root, Path(directory.name) / "Files", job, deadline=deadline):
            directory.cleanup()
            directory = None
        if directory is None:
            directory = tempfile.TemporaryDirectory(prefix="sw-scripts-", ignore_cleanup_errors=True)
            inputs.snapshot_scripts(source, directory.name, job, deadline=deadline)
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
