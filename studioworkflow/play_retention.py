"""Deletes old capture pictures. There is no undo: whatever does not match what the host wrote stays."""

import contextlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import stat
import threading
import time

from . import play_assets, playtest
from .config import read_config
from .turns import yield_turns

DAY = 24 * 3600
SWEEP_SECONDS = 3600
STAMP = ".swept"
PICTURE = re.compile(r"frame-[0-9]{3,4}\.png")
MAX_REPORT = 16 * 1024 * 1024
# What this process deleted and has not told yet, by workspace.
REMOVED = {}
REMOVED_LOCK = threading.Lock()


def start(root):
    """Called by every Play. No thread starts within an hour of the last sweep, or while every run is recent."""
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        area = playtest.CaptureArea(Path(root) / ".studio-workflow" / "captures")
        runs = _pending_runs(area)
        first = next(runs, None)
        if first is not None:
            with contextlib.ExitStack() as cleanup:
                cleanup.callback(runs.close)
                threading.Thread(target=_work, args=(root, area, first, runs), name="captures", daemon=True).start()
                cleanup.pop_all()  # The worker owns the rest of this scan.


def _pending_runs(area):
    with area.directory(area.captures) as parent:
        with contextlib.suppress(FileNotFoundError):
            stamp = area.captures / STAMP if parent is None else STAMP
            if _recent(os.lstat(stamp, dir_fd=parent)):
                return
        yield from _old_runs(area.captures if parent is None else parent)


def _old_runs(captures):
    with os.scandir(captures) as entries:
        cutoff = time.time() - DAY
        for entry in entries:
            if not playtest.CAPTURE_RUN.fullmatch(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if (info.st_mtime < cutoff and stat.S_ISDIR(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                yield entry.name


def take_note(root):
    """What the last sweep of this workspace deleted, told once."""
    with REMOVED_LOCK:
        files, size = REMOVED.pop(str(root), (0, 0))
    if files:
        return (f"{files} old pictures ({size / 1e6:.0f} MB) deleted from .studio-workflow/captures. A finished video "
                "keeps its MP4, its report and its first and last frame.")


def _recent(stamp):
    # On Windows the wall clock can lag a fresh file timestamp by one tick.
    return stamp.st_size and -0.05 <= time.time() - stamp.st_mtime < SWEEP_SECONDS


def _work(root, area, first, runs):
    with contextlib.closing(runs), contextlib.suppress(OSError, ValueError):
        yield_turns()
        if _claim(area):
            sweep(area, chain((first,), runs), _capture_days(root), str(root))


def _capture_days(root):
    with contextlib.suppress(OSError, ValueError):
        return read_config(root).get("play_test", {}).get("capture_days", 0)
    return 0


def _claim(area):
    """The lock and the date hold for every process of this workspace."""
    from .bridge import lock_file
    path = area.captures / STAMP
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with area.directory(area.captures) as parent:
        try:
            seen = playtest._plain(path)
        except FileNotFoundError:
            seen = None
            flags |= os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(path if parent is None else STAMP, flags, 0o600, dir_fd=parent), "r+b") as stream:
            lock_file(stream, blocking=False)
            stamp = os.fstat(stream.fileno())
            if (_recent(stamp) or stamp.st_nlink != 1 or (seen is not None and not os.path.samestat(stamp, seen))
                    or not os.path.samestat(stamp, playtest._plain(path))):
                return False
            stream.write(b"1")
            return True


def sweep(area, runs, days, root):
    for run in runs:
        folder = area.captures / run
        pinned = folder in area.pins
        try:
            for size in _trim(area, folder, days):
                with REMOVED_LOCK:
                    files, total = REMOVED.get(root, (0, 0))
                    REMOVED[root] = files + 1, total + size
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            if not pinned:
                area.pins.pop(folder, None)


def _unchanged(path, seen):
    try:
        current = playtest._plain(path)
    except (OSError, ValueError):
        return False
    return (current.st_mtime_ns == seen.st_mtime_ns and current.st_size == seen.st_size
            and os.path.samestat(current, seen))


def _trim(area, folder, days):
    """Yields the size of each picture it deletes. A run without report.json is unfinished and raises here."""
    report, video = folder / "report.json", folder / "video.mp4"
    with area.directory(folder) as parent:
        seen = playtest._plain(report)
        movie = None
        with contextlib.suppress(FileNotFoundError):
            movie = playtest._plain(video)
        has_movie = movie is not None and movie.st_size > 0
        if not days and not has_movie:
            return
        dates = [info.st_mtime for info in (playtest._plain(folder, directory=True), seen, movie) if info]
        age = time.time() - max(dates)
        expired = days > 0 and age > days * DAY
        if age <= DAY or not (expired or has_movie):
            return
        pictures = {name for name in os.listdir(folder if parent is None else parent) if PICTURE.fullmatch(name)}
        if not pictures or (not expired and len(pictures) <= 2):
            return
        # The host writes the MP4, or else the report, after the last picture. A later date is somebody's edit.
        ended = (movie or seen).st_mtime_ns
        for name in _disposable(json.loads(play_assets._read(area, report, MAX_REPORT)), folder.name, movie, expired):
            if name not in pictures:
                continue
            if (movie and not _unchanged(video, movie)) or not _unchanged(report, seen):
                return  # A comparison refreshed the report or the recording changed.
            with contextlib.suppress(OSError, ValueError):
                info = playtest._plain(folder / name)
                if info.st_mtime_ns <= ended:
                    os.unlink(folder / name if parent is None else name, dir_fd=parent)
                    yield info.st_size


def _disposable(report, run, movie, expired):
    """Names from the report: the frames between the first and the last of a verified video, and once the run
    expired every other picture. A list that is not the host's own gives none."""
    visual, video = (report.get("visual"), report.get("video")) if isinstance(report, dict) else (None, None)
    shots = visual.get("captures") if isinstance(visual, dict) else None
    if (not isinstance(shots, list) or report.get("partial")
            or any(not isinstance(shot, dict) or shot.get("run") != run
                   or type(shot.get("frame")) is not int or shot["frame"] != n
                   for n, shot in enumerate(shots, 1))):
        return []
    filmed = [n for n, shot in enumerate(shots, 1) if "video_index" in shot]
    whole = (movie and movie.st_size and filmed and isinstance(video, dict) and video.get("ok") is True
             and filmed[-1] - filmed[0] + 1 == len(filmed)
             and all(type(video.get(key)) is int and video[key] == len(filmed) for key in ("frames", "requested_frames"))
             and all(type(shots[n - 1]["video_index"]) is int and shots[n - 1]["video_index"] == i
                     for i, n in enumerate(filmed, 1)))
    kept = {filmed[0], filmed[-1]} if whole else set()
    gone = range(1, len(shots) + 1) if expired else filmed if whole else ()
    return [f"frame-{n:03}.png" for n in gone if n not in kept]
