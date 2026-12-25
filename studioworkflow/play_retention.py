"""Deletes old capture pictures. There is no undo: whatever does not match what the host wrote stays."""

import contextlib
import json
import os
from pathlib import Path
import re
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
    captures = Path(root) / ".studio-workflow" / "captures"
    with contextlib.suppress(OSError, RuntimeError):
        with contextlib.suppress(FileNotFoundError):
            if _recent(os.lstat(captures / STAMP)):
                return
        with os.scandir(captures) as entries:
            runs = [entry.name for entry in entries if playtest.CAPTURE_RUN.fullmatch(entry.name)
                    and time.time() - entry.stat(follow_symlinks=False).st_mtime > DAY]
        if runs:
            threading.Thread(target=_work, args=(root, captures, runs), name="captures", daemon=True).start()


def take_note(root):
    """What the last sweep of this workspace deleted, told once."""
    with REMOVED_LOCK:
        files, size = REMOVED.pop(str(root), (0, 0))
    if files:
        return (f"{files} old pictures ({size / 1e6:.0f} MB) deleted from .studio-workflow/captures. A finished video "
                "keeps its MP4, its report and its first and last frame.")


def _recent(stamp):
    return stamp.st_size and 0 <= time.time() - stamp.st_mtime < SWEEP_SECONDS


def _work(root, captures, runs):
    yield_turns()
    with contextlib.suppress(OSError, ValueError):
        area = playtest.CaptureArea(captures)
        if _claim(area):
            sweep(area, runs, _capture_days(root), str(root))


def _capture_days(root):
    with contextlib.suppress(OSError, ValueError):
        return read_config(root).get("play_test", {}).get("capture_days", 0)
    return 0


def _claim(area):
    """The lock and the date hold for every process of this workspace."""
    from .bridge import lock_file
    path = area.captures / STAMP
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with area.directory(area.captures) as parent:
        with contextlib.suppress(FileNotFoundError):
            playtest._plain(path)
        with os.fdopen(os.open(path if parent is None else STAMP, flags, 0o600, dir_fd=parent), "r+b") as stream:
            lock_file(stream, blocking=False)
            if _recent(os.fstat(stream.fileno())):
                return False
            stream.write(b"1")
            return True


def sweep(area, runs, days, root):
    for run in runs:
        with contextlib.suppress(OSError, ValueError, RecursionError):
            for size in _trim(area, area.captures / run, days):
                with REMOVED_LOCK:
                    files, total = REMOVED.get(root, (0, 0))
                    REMOVED[root] = files + 1, total + size


def _trim(area, folder, days):
    """Yields the size of each picture it deletes. A run without report.json is unfinished and raises here."""
    report, movie = folder / "report.json", None
    with area.directory(folder) as parent:
        seen = playtest._plain(report)
        with contextlib.suppress(FileNotFoundError):
            movie = playtest._plain(folder / "video.mp4")
        dates = [info.st_mtime for info in (playtest._plain(folder, directory=True), seen, movie) if info]
        age = time.time() - max(dates)
        expired = days > 0 and age > days * DAY
        if age <= DAY or not (movie or expired):
            return
        pictures = {name for name in os.listdir(folder if parent is None else parent) if PICTURE.fullmatch(name)}
        if not expired and len(pictures) <= 2:
            return
        # The host writes the MP4, or else the report, after the last picture. A later date is somebody's edit.
        ended = (movie or seen).st_mtime_ns
        for name in _disposable(json.loads(play_assets._read(area, report, MAX_REPORT)), folder.name, movie, expired):
            if name not in pictures:
                continue
            if playtest._plain(report).st_mtime_ns != seen.st_mtime_ns:
                return  # a comparison named this run meanwhile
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
    if not isinstance(shots, list) or any(not isinstance(shot, dict) or shot.get("run") != run
                                          or shot.get("frame") != n for n, shot in enumerate(shots, 1)):
        return []
    filmed = [n for n, shot in enumerate(shots, 1) if "video_index" in shot]
    whole = (movie and movie.st_size and filmed and isinstance(video, dict) and video.get("ok") is True
             and video.get("frames") == video.get("requested_frames") == len(filmed)
             and [shots[n - 1]["video_index"] for n in filmed] == list(range(1, len(filmed) + 1)))
    kept = {filmed[0], filmed[-1]} if whole else set()
    gone = range(1, len(shots) + 1) if expired else filmed if whole else ()
    return [f"frame-{n:03}.png" for n in gone if n not in kept]
