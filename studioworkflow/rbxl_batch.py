"""Run a bounded list of offline reads in order on the CLI's own reader."""

import json
from pathlib import Path
import subprocess

from . import rbxl

MAX_READS = 64
MAX_BYTES = 8 * 1024 * 1024
FIELDS = {
    "tree": {"path", "depth", "limit"},
    "find": {"name", "class", "under", "limit"},
    "scan": {"under", "class", "name", "properties", "pattern", "group_by", "context", "limit"},
    "get": {"path", "properties", "offset", "max_chars", "decode_attributes"},
    "run": {"code", "script", "args", "files", "timeout", "memory", "offset", "max_chars"},
}


def _request(file, item):
    if not isinstance(item, dict):
        raise ValueError("expected a read request object")
    action = item.get("action", "tree")
    if not isinstance(action, str) or action not in FIELDS:
        raise ValueError("action must be tree, find, scan, get or run")
    extra = item.keys() - FIELDS[action] - {"action"}
    if extra:
        raise ValueError(f"{action} does not take {', '.join(sorted(extra))}")
    for key in ("name", "class", "under", "path", "pattern", "group_by"):
        if key in item and (not isinstance(item[key], str) or not item[key]):
            raise ValueError(f"{key} must be non-empty text")
    for key, low, high in (("limit", 1, 1000), ("depth", 1, 1000), ("context", 0, 500)):
        if key in item and (type(item[key]) is not int or not low <= item[key] <= high):
            raise ValueError(f"{key} must be an integer from {low} to {high}")
    if action == "find" and not ("name" in item or "class" in item):
        raise ValueError("find needs name or class")
    if action == "get" and "path" not in item:
        raise ValueError("get needs path")
    if any(value is None for value in item.values()):
        raise ValueError("omit unused fields instead of passing null")
    rbxl._get_options(item)
    rbxl._run_options(item)
    if action == "scan":
        group = item.get("group_by")
        if group not in (None, "class", "parent", "value", "property", "match"):
            raise ValueError("group_by must be class, parent, value, property or match")
        if "pattern" in item:
            if len(item["pattern"].encode("utf-8")) > 1000:
                raise ValueError("pattern exceeds 1000 bytes")
        elif group == "match":
            raise ValueError("group_by=match needs pattern")
        elif group in ("value", "property") and not item.get("properties"):
            raise ValueError(f"group_by={group} needs properties or pattern")
    request = {"file": file, "action": action, **item}
    if "script" in item:
        if item["script"] == "-":
            raise ValueError("use code or a script file in a batch")
        request["script"] = str(Path(item["script"]).resolve())
    if "files" in item:
        request["files"] = [str(Path(path).resolve()) for path in item["files"]]
    return request


def _stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def read(path, plan):
    if not isinstance(plan, list) or not 1 <= len(plan) <= MAX_READS:
        raise ValueError(f"plan must be an array of 1 to {MAX_READS} requests")
    path = path.resolve()
    requests = []
    for index, item in enumerate(plan, 1):
        try:
            requests.append(_request(str(path), item))
        except (ValueError, OSError, RuntimeError) as error:
            raise ValueError(f"request {index}: {error}") from error

    results = []
    remaining = MAX_BYTES
    index = 1
    try:
        stamp = _stamp(path)
        for index, request in enumerate(requests, 1):
            result = rbxl.rbxl_query(request, keep_open=True)
            if _stamp(path) != stamp:
                raise ValueError("file changed during the batch, retry with a stable copy")
            remaining -= len(json.dumps(result, separators=(",", ":")))
            if remaining < 0:
                raise ValueError("combined results exceed 8 MiB, reduce limits or split the batch")
            results.append(result)
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        message = str(error)
        if len(message) > 4096:
            message = message[:4096] + " [error truncated]"
        return {"ok": False, "failed": index, "error": message, "results": results,
                **getattr(error, "details", {})}
    finally:
        if not rbxl.KEEP_OPEN:
            rbxl.close_server()
    return {"ok": True, "results": results}
