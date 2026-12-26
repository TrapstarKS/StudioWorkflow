"""Persistent Play policy. The caller holds the queue lock through admission and charging."""

import hashlib
import json
import os
from pathlib import Path
import re

from . import config, play_options, supervisor
from .bridge import atomic_write, is_link


DEFAULT_LIMIT = 5
DEFAULT_PROJECT_LIMIT = 5
MAX_BUDGET = 1_000_000
MAX_POLICY_BYTES = 1024 * 1024


def directory():
    folder = supervisor._private_dir() / "play-queue"
    folder.mkdir(mode=0o700, exist_ok=True)
    if is_link(folder):
        raise OSError("Unsafe Play queue directory")
    return folder


def _number(name, value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def _read(path, limit):
    try:
        if is_link(path) or not path.is_file() and path.exists():
            raise OSError(f"Unsafe {path.name}")
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    except FileNotFoundError:
        return None
    if len(data) > limit:
        raise ValueError(f"{path.name} exceeds {limit} bytes")
    return data


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _decode(path, data, default):
    if data is None:
        return default
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Invalid JSON in {path.name}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _project(root, previous=None):
    root = Path(root).resolve()
    path = root / config.CONFIG_NAME
    data = _read(path, config.MAX_CONFIG)
    if previous is not None and previous.get("settings") == (path, data):
        return previous["identity"]
    settings = _decode(path, data, {})
    plays = settings.get("play_test", {})
    if not isinstance(plays, dict):
        raise ValueError("play_test must be an object")
    maximum = _number("max_project_plays", plays.get("max_project_plays", DEFAULT_PROJECT_LIMIT), 1, 16)
    if "places" in settings:
        places = config.validate_places(settings["places"])
        ids = sorted(place["place_id"] for place in places.values())
        identity = b"places:" + json.dumps(ids).encode("ascii")
    else:
        identity = b"path:" + os.fsencode(os.path.normcase(str(root)))
    result = hashlib.sha256(identity).hexdigest(), maximum
    if previous is not None:
        previous.update(settings=(path, data), identity=result)
    return result


def project(root):
    return _project(root)[0]


def _policy_file():
    path = supervisor._safe_file(directory() / "policy.json")
    return path, _read(path, MAX_POLICY_BYTES)


def _decode_policy(path, data):
    value = _decode(path, data, {"paused": False, "limit": DEFAULT_LIMIT, "projects": {}})
    if (set(value) != {"paused", "limit", "projects"} or type(value["paused"]) is not bool
            or not isinstance(value["projects"], dict)):
        raise ValueError("Invalid Play policy")
    _number("limit", value["limit"], 1, 16)
    for key, tasks in value["projects"].items():
        if not re.fullmatch("[0-9a-f]{64}", key) or not isinstance(tasks, dict):
            raise ValueError("Invalid Play project budget")
        for task, rule in tasks.items():
            play_options.validate_task(task)
            if not isinstance(rule, dict) or set(rule) != {"budget", "used"}:
                raise ValueError("Invalid Play task budget")
            _number("budget", rule["budget"], 0, MAX_BUDGET)
            _number("used", rule["used"], 0, MAX_BUDGET)
    return value


def _policy():
    path, data = _policy_file()
    return path, _decode_policy(path, data)


def _save(path, policy):
    data = json.dumps(policy, separators=(",", ":"))
    if len(data) > MAX_POLICY_BYTES:
        raise ValueError("Play policy is full. Reset unused task budgets first.")
    atomic_write(supervisor._safe_file(path), data)


def _remaining(rule):
    return max(0, rule["budget"] - rule["used"]) if rule is not None else None


def _status(policy, key, maximum, task):
    rule = policy["projects"].get(key, {}).get(task)
    return {"project": key, "paused": policy["paused"], "limit": policy["limit"],
            "max_project_plays": maximum, "remaining": _remaining(rule)}


def check(root, task=None, *, previous=None):
    """Read-only. A missing task rule has no limit."""
    if task is not None:
        play_options.validate_task(task)
    key, maximum = _project(root, previous)
    path, data = _policy_file()
    # One waiter can reuse validation of identical bytes, never a timestamp or another job's state.
    source = (key, maximum, task, path, data)
    if previous is not None and previous.get("policy") == source:
        return previous["status"]
    result = _status(_decode_policy(path, data), key, maximum, task)
    if previous is not None:
        previous.update(policy=source, status=result)
    return result


def consume(root, task=None, *, project_id=None):
    """Call once after the slot is secured, under the same lock as check()."""
    if task is not None:
        play_options.validate_task(task)
    path, policy = _policy()
    if policy["paused"]:
        raise ValueError("New Play runs are paused")
    key = project_id if project_id is not None else project(root)
    rule = policy["projects"].get(key, {}).get(task)
    if rule is not None:
        if not _remaining(rule):
            raise ValueError(f"Play budget exhausted for task {task}")
        rule["used"] += 1
        _save(path, policy)


def control(root, action, *, limit=None, task=None, budget=None, confirm=False, **unknown):
    if unknown or type(confirm) is not bool:
        raise ValueError("Invalid Play control options")
    if action not in ("status", "pause", "resume", "configure", "reset"):
        raise ValueError("Invalid Play control action")
    if task is not None:
        play_options.validate_task(task)
        if action in ("pause", "resume"):
            raise ValueError("Pause and resume apply to all new Play runs")
    if action == "configure":
        if (task is None) != (budget is None) or limit is None and budget is None:
            raise ValueError("Configure requires --limit or both --task and --budget")
    elif limit is not None or budget is not None:
        raise ValueError("--limit and --budget require --action configure")

    key, maximum = _project(root)
    path, policy = _policy()
    tasks = policy["projects"].get(key, {})
    if action in ("pause", "resume"):
        policy["paused"] = action == "pause"
    elif action == "configure":
        if limit is not None:
            policy["limit"] = _number("limit", limit, 1, 16)
        if task is not None:
            _number("budget", budget, 0, MAX_BUDGET)
            tasks.setdefault(task, {"used": 0})["budget"] = budget
            policy["projects"][key] = tasks
    elif action == "reset":
        if task is None:
            tasks.clear()
        else:
            tasks.pop(task, None)
        if not tasks:
            policy["projects"].pop(key, None)
    if action != "status" and confirm:
        _save(path, policy)
    result = _status(policy, key, maximum, task)
    result.update(action=action, dry_run=action != "status" and not confirm,
                  tasks={name: dict(rule, remaining=_remaining(rule))
                         for name, rule in tasks.items() if task is None or task == name})
    if task is not None:
        result["task"] = task
    return result
