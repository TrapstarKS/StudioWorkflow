"""Which place each local Studio process has open, shared by the bridges of every workspace.

One small file per process holds the PID, its creation time and the place ID. Its age is the evidence:
only a bridge that keeps hearing from the plugin refreshes it."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time

from .bridge import atomic_write, is_link


FRESH_SECONDS = 10
REFRESH_SECONDS = 2
STALE_SECONDS = 86400
MAX_ENTRY_BYTES = 1024


def directory():
    override = os.environ.get("STUDIOWORKFLOW_STUDIO_REGISTRY")
    if override:
        return Path(override)
    from .installation import user_home
    return user_home() / ".studioworkflow" / "studios"


def _entry(pid, started):
    return directory() / f"{pid}-{int(started * 1000)}.json"


def _plain(path):
    return not is_link(path) and path.is_file() and path.stat().st_nlink == 1


def announce(pid, started, place_id):
    path = _entry(pid, started)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not _plain(path):
        raise OSError("Unsafe Studio registry entry")
    atomic_write(path, json.dumps({"pid": pid, "started": started, "place_id": place_id}), durable=False)
    cutoff = time.time() - STALE_SECONDS
    for old in path.parent.glob("*-*.json"):
        try:
            if _plain(old) and old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            continue


def refresh(pid, started):
    os.utime(_entry(pid, started))


def withdraw(pid, started):
    path = _entry(pid, started)
    if _plain(path):
        path.unlink()


def place_of(pid, started):
    """The place this process reported within the last seconds, or None. Silence is not proof of anything."""
    path = _entry(pid, started)
    try:
        if not _plain(path):
            return None
        info = path.stat()
        if info.st_size > MAX_ENTRY_BYTES or not -1 <= time.time() - info.st_mtime < FRESH_SECONDS:
            return None
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(entry, dict) or entry.get("pid") != pid or entry.get("started") != started
            or type(entry.get("place_id")) is not int or entry["place_id"] <= 0):
        return None
    return entry["place_id"]
