"""Bounded private failure records. A retry is always filtered against the newly authorized source."""

import contextlib
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from . import play_recovery


MAX_ASSETS = 16_384
MAX_ID = 2**63 - 1
MAX_LOG = 2 * 1024 * 1024
RUN = re.compile(r"run-[0-9a-f]{24}")
ACCESS_REASONS = {"http_401", "http_403", "http_404", "http_429", "empty", "invalid", "redirect", "network", "cache_busy"}
FAILURE_REASON = re.compile(r"(?:cached: )?(?:HTTP [45][0-9]{2}|request failed|forbidden|timeout|empty|unknown)"
                            r"|(?:cached_)?(?:http_[45][0-9]{2}|request_failed|forbidden|timeout|unknown|other)")


def positive_id(value):
    return type(value) is int and 0 < value <= MAX_ID


def validate(options, *, seed=False):
    limit = options.get("asset_limit", MAX_ASSETS)
    if type(limit) is not int or not 1 <= limit <= MAX_ASSETS:
        raise ValueError("asset_limit must be an integer from 1 to 16384")
    if "asset_limit" in options and options.get("asset_auth") != "studio":
        raise ValueError('asset_limit requires asset_auth="studio"')
    if type(options.get("reset_failed_assets", False)) is not bool:
        raise ValueError("reset_failed_assets must be a boolean")
    if not seed:
        return
    if "ids" in options:
        ids = options["ids"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= limit or not all(map(positive_id, ids)):
            raise ValueError("ids must be a nonempty JSON array of positive integer asset IDs within asset_limit")
        if "from_run" in options:
            raise ValueError("Give either ids or from_run")
    if "from_run" in options:
        run = options["from_run"]
        if not isinstance(run, str) or not RUN.fullmatch(run):
            raise ValueError("from_run requires an exact asset_failure_run from this workspace")


def wire(request, job):
    place = getattr(job, "saved_asset_place_id", None)
    if place is not None and request.get("asset_auth") == "studio":
        if not positive_id(place):
            raise ValueError("Invalid saved place identity")
        request["asset_place_id"] = place


def _validate_rows(rows, truncated):
    if not isinstance(rows, list) or len(rows) > MAX_ASSETS or type(truncated) is not bool:
        raise ValueError("Invalid asset failure list")
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {"id", "reason"} or not positive_id(row["id"])
                or not isinstance(row["reason"], str) or len(row["reason"]) > 48
                or row["reason"] not in ACCESS_REASONS and not FAILURE_REASON.fullmatch(row["reason"])):
            raise ValueError("Invalid asset failure entry")


def _read(area, path, maximum):
    from .playtest import _pin_windows, _plain
    with area.directory(path.parent) as parent, contextlib.ExitStack() as stack:
        if os.name == "nt":
            _pin_windows(path, stack)
        info = _plain(path)
        if info.st_size > maximum:
            raise ValueError("Oversized asset log")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path if parent is None else path.name, flags, dir_fd=parent), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError("Asset log changed")
            data = stream.read(maximum + 1)
            current = os.fstat(stream.fileno())
            if (len(data) != info.st_size or current.st_nlink != 1 or current.st_mtime_ns != info.st_mtime_ns
                    or not os.path.samestat(info, _plain(path))):
                raise ValueError("Asset log changed")
            return data


def _tag(area, folder, run, data):
    key = _read(area, folder / ".key", 32)
    if len(key) != 32:
        raise ValueError("Invalid asset log key")
    prefix = os.fsencode(os.path.normcase(str(area.root))) + b"\0" + run.encode("ascii") + b"\0"
    return hmac.digest(key, prefix + data, "sha256").hex()


def _location(root):
    from .playtest import CaptureArea
    state = Path(root) / ".studio-workflow"
    return CaptureArea(state / "captures"), state / "asset-failures"


def _save(root, run, rows, truncated, job):
    area, folder = _location(root)
    with area.directory(folder, create=True):
        try:
            (folder / ".key").lstat()
        except FileNotFoundError:
            with contextlib.suppress(FileExistsError):
                area.publish(folder / ".key", os.urandom(32), job)
        record = {"asset_failures": rows, "asset_failures_truncated": truncated}
        data = json.dumps(record, separators=(",", ":")).encode("ascii")
        record["integrity"] = _tag(area, folder, run, data)
        area.publish(folder / (run + ".json"), json.dumps(record, separators=(",", ":")).encode("ascii"), job)


def selection(root, options):
    if options.get("asset_auth") != "studio":
        raise ValueError('seed_assets requires explicit asset_auth="studio"')
    validate(options, seed=True)
    if "from_run" not in options:
        return {k: options[k] for k in ("ids",) if k in options}
    run = options["from_run"]
    area, folder = _location(root)
    try:
        record = _read(area, folder / (run + ".json"), MAX_LOG)
        report = json.loads(record, object_pairs_hook=play_recovery._unique)
        if not isinstance(report, dict) or report.keys() != {"asset_failures", "asset_failures_truncated", "integrity"}:
            raise ValueError
        rows = report["asset_failures"]
        _validate_rows(rows, report["asset_failures_truncated"])
        tag = report.pop("integrity")
        data = json.dumps(report, separators=(",", ":")).encode("ascii")
        if not isinstance(tag, str) or not tag.isascii() or not hmac.compare_digest(tag, _tag(area, folder, run, data)):
            raise ValueError
    except (ValueError, OSError, RecursionError):
        raise ValueError("from_run requires an intact local failure log from this workspace") from None
    ids = list(dict.fromkeys(row["id"] for row in rows))
    if not ids or len(ids) > options.get("asset_limit", MAX_ASSETS):
        raise ValueError("from_run contains no usable failures or exceeds asset_limit")
    return {"ids": ids}


def collect(result, job, *, captures=None):
    """Remove private rows before a full, short or paged report can escape."""
    fields = {"asset_failures", "asset_failures_truncated", "asset_scope", "asset_failures_reset"}
    if isinstance(result.get("runs"), list) and any(
            isinstance(run, dict) and run.keys() & fields
            for run in result["runs"]):
        raise ValueError("Asset failures require a top-level report")
    for key in ("asset_failure_run", "asset_failure_count"):
        result.pop(key, None)
    if not result.keys() & {"asset_failures", "asset_failures_truncated"}:
        return
    rows = result.pop("asset_failures", None)
    truncated = result.pop("asset_failures_truncated", None)
    _validate_rows(rows, truncated)
    result.update(asset_failure_count=len(rows), asset_failures_truncated=truncated)
    if rows:
        root = getattr(job, "workspace", None)
        if root is None and captures is not None and captures.standard:
            root = captures.root
        if root is not None:
            run = "run-" + os.urandom(12).hex()
            _save(root, run, rows, truncated, job)
            result["asset_failure_run"] = run
