"""Bounded multi-range reads and observed script event cursors."""

import contextlib
import json
import os
from pathlib import Path
import re
import stat

from .bridge import Workspace, is_link, safe_relative


def bounded(value, low, high, field):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} must be an integer from {low} to {high}")
    return value


def scripts(game, arguments, paths):
    """(place, paths under its Files). A full path names its place, and the same script often exists in several places,
    so one that contradicts `place` is refused instead of answered with the other place's script."""
    named, relative = {}, []
    for path in paths:
        alias, rest = script(game, path)
        relative.append(rest)
        if alias:
            named.setdefault(alias, path)
    place = arguments.get("place")
    if not place and len(named) > 1:
        raise ValueError(f"These paths are in several places ({', '.join(named)}). Nothing was run. Call once for each place.")
    place = game.place(place or next(iter(named), None))
    for alias, path in named.items():
        if alias != place:
            raise ValueError(f"{path} is in place {alias}, not {place}. Nothing was run. "
                             f"Call again with place {alias} for that file.")
    return place, relative


def script(game, path):
    """(the place a path names or None, the path under Files)."""
    if not isinstance(path, str) or not path:
        raise ValueError("path is required (relative to studio/<place>/Files)")
    path = path.replace("\\", "/")

    def known(alias):
        try:
            return game.place(alias) == alias
        except Exception:  # not a place
            return False

    alias, found, rest = path.partition("/Files/")
    if found and "/" not in alias and known(alias):
        return alias, rest
    full = list(re.finditer(r"(?:^|/)studio/([^/]+)/Files/", path))
    for match in full:
        if known(match[1]):
            root = path[:match.start()]
            if (Path(root).is_absolute() and not root.startswith("//") and os.path.isdir(root)
                    and not os.path.samefile(root, game.root)):
                raise ValueError(f"{path} is in another workspace, not in {game.root}. Nothing was run.")
            return match[1], path[match.end():]
    if full:
        game.place(full[0][1])  # says which places there are
    return None, path


def batch(game, args):
    paths = args.get("paths")
    if args.keys() - {"place", "paths"} or not isinstance(paths, list) or not 1 <= len(paths) <= 16:
        raise ValueError("Give paths as an array of 1 to 16 paths or {path,start,lines} objects")
    ranges = []
    for entry in paths:
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict) or entry.keys() - {"path", "start", "lines"}:
            raise ValueError("Expected path with optional start and lines")
        path = entry.get("path")
        if isinstance(path, str) and len(path) > 1024:
            raise ValueError("Script path too long")
        ranges.append((path, bounded(entry.get("start", 1), 1, 2**31-1, "start"),
                       bounded(entry.get("lines", 80), 1, 200, "lines")))
    place, found = scripts(game, args, [path for path, _, _ in ranges])
    if any(len(safe_relative(path)) > 512 for path in found):
        raise ValueError("Script path too long")
    ranges = [(path, start, count) for path, (_, start, count) in zip(found, ranges)]
    rows = []
    with contextlib.closing(Workspace(game.root, read_only=True)) as workspace:
        workspace.pool_connections(size=1)
        for path, start, count in ranges:
            target = workspace.work_file(place, path)
            component = workspace.root
            for part in target.relative_to(component).parts:
                component /= part
                if is_link(component):
                    raise ValueError("Cannot read a batch through a link or junction")
            try:
                info = target.stat()
            except (FileNotFoundError, NotADirectoryError):
                raise ValueError(workspace._no_script(place, path)) from None
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4 * 1024 * 1024:
                raise ValueError("Batch reads require unlinked scripts up to 4 MiB")
            record = workspace.read_source(place, path, start, count, min(16000, 32000 // len(ranges)))
            state = record.pop("status")[place]
            record["inventory_state"] = state.get("state")
            record["start"] = start
            record["lines"] = [item["text"] for item in record["lines"]]
            rows.append(record)
    return {"place": place, "files": rows}


def place_diff(game, args):
    if args.keys() - {"place", "since", "limit"}:
        raise ValueError("place_diff accepts place, since and limit")
    place = game.place(args.get("place"))
    limit = bounded(args.get("limit", 40), 1, 100, "limit")
    with contextlib.closing(Workspace(game.root, read_only=True)) as workspace, workspace.connect() as db:
        db.execute("BEGIN")
        session, readiness = workspace._readiness(db, place)
        inventory = workspace._inventory(db, place, session, readiness)
        cursor = db.execute("SELECT coalesce(max(id),0) FROM events WHERE place=?", (place,)).fetchone()[0]
        since = bounded(args.get("since", cursor), 0, cursor, "since")
        events = db.execute("""SELECT id,path,kind,at FROM events WHERE place=? AND id>?
            AND kind IN ('added','changed','removed') ORDER BY id LIMIT ?""", (place, since, limit + 1)).fetchall()
        rows = []
        size = 0
        for event in events[:limit]:
            item = dict(event)
            size += len(json.dumps(item))
            if size > 50000:
                break
            rows.append(item)
    more = len(events) > len(rows)
    if more and not rows:
        raise ValueError("Script event too large for one page")
    return {"place": place, "inventory": inventory, "events": rows, "more": more,
            "cursor": rows[-1]["id"] if more else cursor,
            "scope": "Observed script changes only. Use changes for unsent local edits."}
