"""Pure request and report checks for isolated Play. No workspace or process access."""

from __future__ import annotations

import json
import math
import re


MAX_STEPS = 200
MAX_SECONDS = 3600
MAX_CLIENTS = 8
MAX_LATENCY = 120
_MAX_COUNT = 2**64 - 1
_MAX_PENDING = 65_536  # Transit shares one queue across all worlds.
_ERROR_GROUPS = 12


def _text(value):
    return (type(value) is str and bool(value.strip()) and "\0" not in value
            and not re.search(r"[\ud800-\udfff]", value))


def local_file(value):
    # Lexical only. The caller must still choose a trusted disposable local file.
    if not _text(value) or value != value.strip() or len(value) > 32767:
        return False
    path = value.replace("\\", "/")
    if re.match(r"[A-Za-z]:/", path):
        path = path[2:]
    if path.startswith("//") or re.search(r'[\x00-\x1f:<>"|?*]', path):
        return False
    parts = path.split("/")
    if any(part != "." and part.endswith((" ", ".")) for part in parts):
        return False
    if any(re.match(r"(?i)(con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³]) *(\.|$)", part)
           for part in parts):
        return False
    name = parts[-1]
    stem, _, suffix = name.rpartition(".")
    return bool(stem.strip()) and suffix.lower() in ("rbxl", "rbxlx")


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _seconds(value, low):
    return type(value) in (int, float) and low <= value <= MAX_SECONDS


def _step(item, index, clients):
    where = f"replication step {index}"
    if type(item) is dict and item.keys() == {"wait"}:
        if not _seconds(item["wait"], 0):
            raise ValueError(f"{where} wait must be 0 to {MAX_SECONDS} seconds")
        return item.copy()
    if (type(item) is not dict or not item.keys() <= {"run", "on", "as", "timeout"}
            or not _text(item.get("run"))):
        raise ValueError(f"{where} needs one run with Luau text or a numeric wait")
    side = item.get("on", "server")
    if side not in ("server", "client"):
        raise ValueError(f"{where} on must be server or client")
    step = {"run": item["run"], "on": side}
    if side == "client":
        client = item.get("as", 1)
        if not _integer(client, 1, clients):
            raise ValueError(f"{where} as must be a client number from 1 to {clients}")
        step["as"] = client
    elif "as" in item:
        raise ValueError(f"{where} as requires on=client")
    if "timeout" in item:
        if not _seconds(item["timeout"], 0.1):
            raise ValueError(f"{where} timeout must be 0.1 to {MAX_SECONDS} seconds")
        step["timeout"] = item["timeout"]
    return step


def normalize(request: dict) -> dict:
    """Validate raw arguments before routing or creating a job. Return an independent copy."""
    if type(request) is not dict or request.keys() != {"file", "replication", "steps"}:
        raise ValueError("Isolated Play accepts exactly file, replication and steps")
    if not local_file(request["file"]):
        raise ValueError("Isolated Play requires a local .rbxl or .rbxlx file")
    spec = request["replication"]
    if (type(spec) is not dict or not spec.keys() <= {"mode", "clients", "latency_frames"}
            or spec.get("mode") != "isolated"):
        raise ValueError("replication requires mode=isolated, clients and optional latency_frames")
    clients = spec.get("clients")
    latency = spec.get("latency_frames", 0)
    if not _integer(clients, 1, MAX_CLIENTS):
        raise ValueError(f"replication.clients must be an integer from 1 to {MAX_CLIENTS}")
    if not _integer(latency, 0, MAX_LATENCY):
        raise ValueError(f"replication.latency_frames must be an integer from 0 to {MAX_LATENCY}")
    steps = request["steps"]
    if type(steps) is not list or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"replication needs 1 to {MAX_STEPS} steps")
    return {
        "file": request["file"],
        "replication": {"mode": "isolated", "clients": clients, "latency_frames": latency},
        "steps": [_step(item, i, clients) for i, item in enumerate(steps, 1)],
    }


def envelope(request: dict) -> dict:
    """Pass this object to the existing JSON encoder. Old binaries must see no top-level file."""
    return {"replication_v1": normalize(request)}


def decode(text: str) -> dict:
    """Reject duplicates before a later field can override a failure or a world identity."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate field in isolated Play report")
        return obj

    def finite(token):
        number = float(token)
        if not math.isfinite(number):
            raise ValueError("Invalid number in isolated Play report")
        return number

    return json.loads(text, object_pairs_hook=unique, parse_constant=finite, parse_float=finite)


def _require(condition, field):
    if not condition:
        raise RuntimeError(f"Missing or inconsistent isolated Play evidence for {field}. Check the play_test binary.")


def _complete(record):
    return (not (record.keys() & {"error", "log_incomplete"}) and record.get("ok", True) is True
            and record.get("complete", True) is True and record.get("isolated", True) is True
            and record.get("supported", True) is True and record.get("shared", False) is False
            and record.get("status") not in ("inconclusive", "unsupported", "unavailable", "fail"))


def _require_step(step, entry, index):
    where = f"step {index}"
    _require(type(entry) is dict and _integer(entry.get("i"), index, index)
             and entry.get("ok") is True and _complete(entry), where)
    _require(_integer(entry.get("errors", 0), 0, _MAX_COUNT), f"{where} errors")
    _require(_integer(entry.get("times", 1), 1, 1) and _integer(entry.get("done", 1), 1, 1)
             and not (entry.keys() & {"why", "optional", "capture", "layout", "click", "click_3d", "prompt",
                                      "fire", "key", "action", "text"}), where)
    if "wait" in step:
        _require(not (entry.keys() & {"run", "on", "as", "value"}) and _seconds(entry.get("wait"), 0)
                 and entry["wait"] == step["wait"], f"{where} wait")
    else:
        _require("wait" not in entry and entry.get("on") == step["on"], f"{where} on")
        if "run" in entry and entry["run"] is not True:
            # Scripted Play clips action labels to 80 characters.
            code = step["run"]
            _require(entry["run"] == code or (len(code) > 80 and entry["run"] == code[:79] + "…"),
                     f"{where} run")
        if step["on"] == "client":
            _require(_integer(entry.get("as"), step["as"], step["as"]), f"{where} as")
        else:
            _require("as" not in entry, f"{where} as")


def _require_errors(result, clients):
    groups = result.get("errors", [])
    _require(type(groups) is list and len(groups) <= _ERROR_GROUPS, "errors")
    more = result.get("errors_more", 0)
    _require(_integer(more, 0, _MAX_COUNT) and (not more or len(groups) == _ERROR_GROUPS), "errors_more")
    worlds = ["server"] + [f"client {i}" for i in range(1, clients + 1)]
    minimum = more
    for group in groups:
        _require(type(group) is dict and group.get("world") in worlds
                 and _integer(group.get("count"), 1, _MAX_COUNT)
                 and type(group.get("message")) is str, "errors")
        minimum += group["count"]
    # Each world reports its own omissions once, before the final errors_more cut.
    unsampled = result.get("errors_unsampled", [])
    _require(type(unsampled) is list and len(unsampled) <= len(worlds), "errors_unsampled")
    for item in unsampled:
        _require(type(item) is dict and item.get("world") in worlds, "errors_unsampled.world")
        worlds.remove(item["world"])
        count = item.get("count")
        lower = item.get("groups_is_lower_bound", False)
        _require(_integer(count, 1, _MAX_COUNT), "errors_unsampled.count")
        _require(type(lower) is bool, "errors_unsampled.groups_is_lower_bound")
        _require(_integer(item.get("groups"), 0 if lower else 1, count), "errors_unsampled.groups")
        minimum += count
    # Some errors occur outside steps, and a cut group can represent many occurrences.
    step_errors = sum(entry.get("errors", 0) for entry in result["steps"])
    _require(max(minimum, step_errors) <= _MAX_COUNT and (not step_errors or groups or unsampled), "errors")


def _require_traffic(evidence):
    _require(not (evidence.keys() & {"errors", "errors_more", "errors_unsampled"}), "replication.errors")
    for key in ("frames", "delivered", "pending"):
        _require(_integer(evidence.get(key), 0, _MAX_COUNT), f"replication.{key}")
    for key in ("dropped", "changes_delivered", "changes_pending"):
        _require(_integer(evidence.get(key, 0), 0, _MAX_COUNT), f"replication.{key}")
    # These count interrupted transfers already taken from a mailbox or queue.
    for key in ("undelivered", "changes_undelivered"):
        _require(_integer(evidence.get(key, 0), 0, 0), f"replication.{key}")
    _require(evidence["pending"] + evidence.get("changes_pending", 0) <= _MAX_PENDING,
             "replication.pending + changes_pending")
    # Two drains per frame. A missing target can be dropped before enqueueing.
    frames = evidence["frames"]
    delivered = evidence["delivered"] + evidence.get("changes_delivered", 0)
    _require(delivered <= 2 * frames * _MAX_PENDING and (not delivered or frames >= evidence["latency_frames"]),
             "replication.delivered + changes_delivered")


def require_report(request: dict, result: dict) -> dict:
    """Check a decoded response against the logical request. Preserve failed runs and their diagnostics."""
    expected = normalize(request)
    _require(type(result) is dict, "report")
    if result.get("ok") is False or ("ok" not in result and _text(result.get("error"))):
        return result
    _require(result.get("ok") is True and result.get("stopped") == "steps done", "completion")
    open_worlds = result.get("not_stopped", [])
    _require(type(open_worlds) is list and not open_worlds, "not_stopped")
    _require(_complete(result) and not (result.keys() & {"runs", "failed_step"})
             and not result.get("kicked") and result.get("cancelled", False) is False
             and _integer(result.get("kicked_more", 0), 0, 0)
             and _integer(result.get("steps_skipped", 0), 0, 0), "completion")
    if "file" in result:
        _require(result["file"] == expected["file"], "file")
    evidence = result.get("replication")
    _require(type(evidence) is dict and evidence.get("mode") == "isolated" and _complete(evidence),
             "replication")
    spec = expected["replication"]
    for key, value in (("version", 1), ("clients", spec["clients"]), ("worlds", spec["clients"] + 1),
                       ("latency_frames", spec["latency_frames"])):
        _require(_integer(evidence.get(key), value, value), f"replication.{key}")
    _require_traffic(evidence)
    steps = result.get("steps")
    _require(type(steps) is list and len(steps) == len(expected["steps"]), "steps")
    minimum_frames = 0
    for index, (step, entry) in enumerate(zip(expected["steps"], steps), 1):
        _require_step(step, entry, index)
        if step.get("wait", 0) > 0:
            # Lower bound for a 60 Hz wait, allowing for frame rounding.
            minimum_frames += max(1, int(step["wait"] * 60))
    _require(evidence["frames"] >= minimum_frames, "replication.frames")
    _require_errors(result, spec["clients"])
    return result
