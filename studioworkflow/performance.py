"""Opt-in Play measurements. References contain numbers and opaque keys only."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path


DEFAULTS = {"top": 10, "samples": 8, "scripts": True, "memory": True, "physics": True}
REFERENCE = re.compile(r"perf-[0-9a-f]{32}")
METRIC_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,95}")
OPAQUE = re.compile(r"[0-9a-f]{32}")
DATABASE = "play-performance.sqlite3"
APPLICATION_ID = 0x53575031  # SWP1
TABLE = "CREATE TABLE refs (id TEXT PRIMARY KEY, created INTEGER, data BLOB)"
MAX_AGE = 7 * 86400
MAX_REFERENCES = 32
MAX_BYTES = 128 * 1024
MAX_STORE_BYTES = 2 * MAX_REFERENCES * MAX_BYTES
NOISE_MS = 0.1
NOISE_PERCENT = 5
SCRIPT_METRIC_PREFIXES = ("script_", "harness_", "api_", "instance_new", "remote")
SCRIPT_LISTS = {"scripts", "apis", "created", "remotes"}
SCRIPT_UNAVAILABLE = ("busy", "foreign", "interrupted")
_DIGESTS = {}
_DIGEST_LOCK = threading.Lock()
_HASH_SECONDS = 5


def normalize(value=False):
    """Return (binary options or None, local baseline ID or None)."""
    if value is False:
        return None, None
    if value is True:
        value = {}
    if not isinstance(value, dict) or value.keys() - DEFAULTS.keys() - {"baseline"}:
        raise ValueError("perf must be a boolean or an object with top, samples, scripts, memory, physics or baseline")
    options = {**DEFAULTS, **value}
    baseline = options.pop("baseline", None)
    if "baseline" in value and (not isinstance(baseline, str) or not REFERENCE.fullmatch(baseline)):
        raise ValueError("perf.baseline must be a perf_id from a previous run in this workspace")
    for name, low, high in (("top", 1, 50), ("samples", 4, 32)):
        if type(options[name]) is not int or not low <= options[name] <= high:
            raise ValueError(f"perf.{name} must be an integer from {low} to {high}")
    for name in ("scripts", "memory", "physics"):
        if type(options[name]) is not bool:
            raise ValueError(f"perf.{name} must be a boolean")
    return options, baseline


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _key(value):
    # The default JSON encoder is reusable and has the same encoding for a single string.
    data = json.dumps(value).encode() if isinstance(value, str) else _encode(value)
    return hashlib.sha256(data).hexdigest()[:32]


def _stamp(info):
    identity = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    created = getattr(info, "st_birthtime_ns", None) if os.name == "nt" else None
    return identity, info.st_ctime_ns, created


def _matches_descriptor(path_stamp, descriptor_stamp):
    if os.name != "nt":
        return path_stamp == descriptor_stamp
    # Windows stat and fstat can report different meanings of ctime for the same file.
    path_key, _, path_created = path_stamp
    descriptor_key, _, descriptor_created = descriptor_stamp
    return path_key == descriptor_key and (
        path_created is None or descriptor_created is None or path_created == descriptor_created
    )


def _executable_digest(path, info, job):
    if not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_size <= 0:
        return None
    stamp = _stamp(info)
    # On Windows st_ctime can be creation time. Never reuse a digest on that basis.
    cacheable = (os.name == "posix" and info.st_dev and info.st_ctime_ns % 1_000_000_000
                 and info.st_ctime_ns < time.time_ns() - 1_000_000_000)
    if cacheable:
        with _DIGEST_LOCK:
            if stamp in _DIGESTS:
                return _DIGESTS[stamp]
    deadline = time.monotonic() + _HASH_SECONDS
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as source:
        descriptor_stamp = _stamp(os.fstat(source.fileno()))
        if not _matches_descriptor(stamp, descriptor_stamp):
            return None
        remaining = info.st_size
        block = memoryview(bytearray(min(remaining, 256 * 1024)))
        while remaining:
            job.raise_if_cancelled()
            if time.monotonic() >= deadline:
                return None
            size = source.readinto(block[:remaining])
            if not size:
                return None
            remaining -= size
            digest.update(block[:size])
        if _stamp(os.fstat(source.fileno())) != descriptor_stamp or time.monotonic() >= deadline:
            return None
    value = digest.hexdigest()
    if cacheable:
        with _DIGEST_LOCK:
            if len(_DIGESTS) >= 4:
                _DIGESTS.pop(next(iter(_DIGESTS)))
            _DIGESTS[stamp] = value
    return value


@contextmanager
def track_executable(job, binary):
    """Bind the measurement to the host's launch target, outside the child protocol."""
    job.perf_binary_sha256 = None
    job.raise_if_cancelled()
    path = Path(binary)
    digest = None
    if path.is_absolute():
        try:
            info = path.stat()
            digest = _executable_digest(path, info, job)
            if digest and _stamp(path.stat()) != _stamp(info):
                digest = None
        except OSError:
            digest = None
    job.raise_if_cancelled()
    yield
    if digest:
        try:
            if _stamp(path.stat()) == _stamp(info):
                job.perf_binary_sha256 = digest
        except OSError:
            pass


def _scenario(game, args, options):
    from .playtest import default_real_seconds
    if args.get("file"):
        path = Path(str(args["file"])).expanduser()
        origin = ["file", os.path.normcase(os.path.abspath(game.root / path)), args.get("place")]
    else:
        origin = [args.get("source") or "live", game.place(args.get("place"))]
    defaults = {
        "seconds": 300 if args.get("steps") or args.get("until") else 10,
        "real_seconds": default_real_seconds(args), "speed": "max", "steps": [], "watch": None, "until": None,
        "on": "server", "probe": None, "probe_target": "server", "players": 1, "user": None,
        "profile": None, "reset_profile": False, "seed_from_real": False, "allow_http": False,
        "local_scripts": False, "strict_apis": False, "replication": False,
    }
    scenario = {k: args[k] if args.get(k) is not None else v for k, v in defaults.items()}
    if args.get("script_root"):
        path = game.root / args["script_root"].replace("\\", "/")
        scenario["script_root"] = os.path.normcase(os.path.abspath(path))
    if args.get("create_folders"):
        scenario["create_folders"] = True
    if "asset_auth" in args or "asset_account" in args:
        scenario["asset_auth"] = args.get("asset_auth", args.get("asset_account"))
    for name in ("seconds", "real_seconds", "speed"):
        value = scenario[name]
        if isinstance(value, float) and value.is_integer():
            scenario[name] = int(value)
    if scenario["seed_from_real"]:
        scenario["seed"] = args.get("seed") or (game.config.get("play_test") or {}).get("seed")
    devices = args.get("device")
    if devices is not None:
        devices = devices if isinstance(devices, list) else [devices]
        if not 1 <= len(devices) <= 6 or not all(isinstance(d, str) and d.strip() for d in devices):
            raise ValueError("device must name one to six devices")
        scenario["device"] = sorted(d.strip().lower() for d in devices)
    # Changing the displayed top does not change the aggregate.
    scenario["perf"] = {k: v for k, v in options.items() if k != "top"}
    return _key([os.path.normcase(str(game.state)), origin, scenario])


@contextmanager
def _store(state, *, create):
    path = state / DATABASE
    if state.resolve() != state.absolute():
        raise ValueError("Unsafe performance reference store")
    empty = True
    for suffix in ("", "-journal", "-shm", "-wal"):
        try:
            info = (state / (DATABASE + suffix)).lstat()
        except FileNotFoundError:
            if not suffix and not create:
                raise ValueError("Unknown perf.baseline in this workspace") from None
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_STORE_BYTES:
            raise ValueError("Unsafe performance reference store")
        if not suffix:
            empty = info.st_size == 0
    if create:
        state.mkdir(parents=True, exist_ok=True)
    try:
        mode = "rwc" if create else "ro"
        with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=1)) as db, db:
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES + 1024)
            db.execute("PRAGMA trusted_schema=OFF")
            if not empty and db.execute("PRAGMA application_id").fetchone() != (APPLICATION_ID,):
                raise ValueError("Unrecognized performance reference store")
            if create:
                db.execute("BEGIN IMMEDIATE")
            owner, = db.execute("PRAGMA application_id").fetchone()
            schema = db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL LIMIT 2").fetchall()
            if create and empty and not owner and not schema:
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                db.execute(TABLE)
            elif owner != APPLICATION_ID or schema != [(TABLE,)]:
                raise ValueError("Unrecognized performance reference store")
            if db.execute("SELECT 1 FROM refs LIMIT 1 OFFSET ?", (MAX_REFERENCES,)).fetchone():
                raise ValueError("Too many performance references in this workspace")
            yield db
    except sqlite3.Error:
        raise ValueError("Cannot access perf references in this workspace") from None


def _identifier(data):
    return "perf-" + hashlib.sha256(data).hexdigest()[:32]


def _opaque(value):
    return isinstance(value, str) and OPAQUE.fullmatch(value) is not None


def _valid_pairs(items, *, scripts):
    if not isinstance(items, dict) or len(items) > (50 if scripts else 128):
        return False
    for key, pair in items.items():
        if not _opaque(key) or not isinstance(pair, list) or len(pair) != 2 or not _finite(pair[0]):
            return False
        if scripts:
            if pair[0] < 0 or type(pair[1]) is not int or not 0 <= pair[1] < 2**64:
                return False
        elif type(pair[1]) is not bool:
            return False
    return True


def _valid_reference(record):
    fields = {"nonce", "scenario", "snapshot", "runs"}
    if not isinstance(record, dict) or record.keys() not in (fields, fields | {"executable"}):
        return False
    if "executable" in record and not _opaque(record["executable"]):
        return False
    if not _opaque(record["nonce"]) or not _opaque(record["scenario"]) or type(record["snapshot"]) is not bool:
        return False
    runs = record["runs"]
    if not isinstance(runs, dict) or not 1 <= len(runs) <= 6:
        return False
    for key, run in runs.items():
        if not _opaque(key) or not isinstance(run, dict):
            return False
        if run.keys() != {"frames", "metrics", "scripts", "limits", "coverage"}:
            return False
        if type(run["frames"]) is not int or not 0 < run["frames"] < 2**64:
            return False
        if not _opaque(run["limits"]) or (run["coverage"] is not None and not _opaque(run["coverage"])):
            return False
        if not _valid_pairs(run["metrics"], scripts=False) or not _valid_pairs(run["scripts"], scripts=True):
            return False
    return True


def _load(state, baseline):
    now = int(time.time())
    try:
        with _store(state, create=False) as db:
            row = db.execute("SELECT data FROM refs WHERE id=? AND typeof(created)='integer' AND created BETWEEN ? AND ? "
                             "AND typeof(data)='blob' AND length(data) BETWEEN 1 AND ?",
                             (baseline, now - MAX_AGE, now, MAX_BYTES)).fetchone()
    except (OSError, RuntimeError):
        raise ValueError("Cannot access perf.baseline in this workspace") from None
    if not row or _identifier(row[0]) != baseline:
        raise ValueError("Unknown, expired or invalid perf.baseline in this workspace")
    try:
        record = json.loads(row[0].decode("ascii"))
        # Only accept the encoding we write, including unique object keys.
        if _valid_reference(record) and _encode(record) == row[0]:
            return record
    except (ValueError, RecursionError, OverflowError):
        pass
    raise ValueError("Invalid perf.baseline record in this workspace")


def _save(state, snapshot):
    data = _encode({**snapshot, "nonce": secrets.token_hex(16)})
    if len(data) > MAX_BYTES:
        raise ValueError("Performance reference too large")
    identifier = _identifier(data)
    now = int(time.time())
    with _store(state, create=True) as db:
        db.execute("DELETE FROM refs WHERE created < ?", (now - MAX_AGE,))
        db.execute("INSERT INTO refs VALUES (?,?,?)", (identifier, now, data))
        db.execute("DELETE FROM refs WHERE rowid IN (SELECT rowid FROM refs ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                   (MAX_REFERENCES,))
    return identifier


@dataclass
class Plan:
    options: dict
    state: Path
    scenario: str
    baseline: str | None
    previous: dict | None
    mutable_save: bool
    repetitions: tuple[int, ...]
    probe_required: bool


def prepare(game, args) -> Plan | None:
    """Call before play_place. Send mode='play' and plan.options as perf when enabled."""
    options, baseline = normalize(args.get("perf", False))
    if options is None:
        return None
    if args.get("mode", "play") != "play":
        raise ValueError("perf requires mode=play")
    from .playtest import step_repetitions

    steps = args["steps"] if args.get("steps") is not None else []
    if not isinstance(steps, list) or len(steps) > 200 or not all(isinstance(step, dict) for step in steps):
        raise ValueError("steps must be a list of up to 200 actions")
    counts = step_repetitions(steps)
    previous = _load(game.state, baseline) if baseline else None
    scenario = _scenario(game, args, options)
    if previous and previous["scenario"] != scenario:
        raise ValueError("perf.baseline needs the same source, devices, players, profile and scenario options")
    mutable = bool(args.get("seed_from_real") or (args.get("profile") and not args.get("reset_profile")))
    probe = args.get("probe")
    return Plan(options, game.state, scenario, baseline, previous, mutable, counts,
                isinstance(probe, str) and bool(probe.strip()))


def require_report(request, result):
    """Validate the binary's report before capture compaction or a direct return."""
    if request.get("perf", False) is False:
        return
    options, _ = normalize(request["perf"])
    for run in _report_runs(request, result):
        _measurements(run, options)


def _report_runs(request, result):
    if not isinstance(result, dict):
        raise RuntimeError("Invalid perf result")
    device = request.get("device")
    count = len(device) if isinstance(device, list) else 1
    runs = result.get("runs", [result])
    if (not isinstance(runs, list) or not 1 <= len(runs) == count <= 6
            or not all(isinstance(run, dict) for run in runs)):
        raise RuntimeError("play_test did not report the requested perf runs")
    for run in runs:
        label = run.get("device")
        if (device is not None or label is not None) and (not isinstance(label, str) or not 1 <= len(label) <= 128):
            raise RuntimeError("play_test omitted or returned an invalid perf device")
    return runs


def _finite(value):
    return type(value) is int and abs(value) < 2**64 or type(value) is float and math.isfinite(value)


def _measurements(run, options):
    perf = run.get("perf")
    if not isinstance(perf, dict) or type(perf.get("schema")) is not int or perf["schema"] != 1:
        raise RuntimeError("play_test did not report perf schema 1. Update the binary.")
    frames, metrics = perf.get("frames"), perf.get("metrics")
    estimated = perf.get("estimated")
    if (type(frames) is not int or not 0 <= frames < 2**64
            or not isinstance(metrics, dict) or len(metrics) > 128
            or not isinstance(estimated, list) or len(estimated) > 128
            or not all(isinstance(name, str) and len(name) <= 96 for name in estimated)):
        raise RuntimeError("Invalid perf report")
    for name, number in metrics.items():
        if not isinstance(name, str) or not METRIC_NAME.fullmatch(name) or not _finite(number):
            raise RuntimeError("Invalid perf metric")
    if "scripts_unavailable" in perf:
        cause = perf["scripts_unavailable"]
        if (not options["scripts"] or not isinstance(cause, str) or cause not in SCRIPT_UNAVAILABLE
                or SCRIPT_LISTS.intersection(perf)
                or any(name.startswith(SCRIPT_METRIC_PREFIXES) for name in (*metrics, *estimated))):
            raise RuntimeError("Invalid or contradictory perf.scripts_unavailable")
        scripts = None
    else:
        scripts = perf.get("scripts") if options["scripts"] else []
        if not isinstance(scripts, list) or len(scripts) > options["top"]:
            raise RuntimeError("Missing or invalid perf.scripts")
    sites = set()
    for item in scripts or ():
        if not isinstance(item, dict):
            raise RuntimeError("Invalid perf script")
        site, wall, calls = item.get("site"), item.get("wall_ms"), item.get("calls")
        if (not isinstance(site, str) or not 1 <= len(site) <= 4096 or site in sites
                or not _finite(wall) or wall < 0 or type(calls) is not int or not 0 <= calls < 2**64):
            raise RuntimeError("Invalid or duplicate perf script site")
        sites.add(site)
    limits = perf.get("not_measured", [])
    if not isinstance(limits, list) or len(limits) > 128 or not all(isinstance(s, str) for s in limits):
        raise RuntimeError("Invalid perf limitations")
    # The short report omits zero sandbox counts.
    gaps = run.get("engine_gaps", {})
    if not isinstance(gaps, dict):
        raise RuntimeError("Invalid perf coverage")
    coverage = [run.get(name, 0) for name in ("assets_failed", "http_off", "http_refused")]
    coverage.append(gaps.get("total", 0))
    if not all(type(n) is int and 0 <= n < 2**64 for n in coverage):
        raise RuntimeError("Invalid perf coverage")
    # The displayed gaps list may be truncated or absent in a compact capture.
    signature = perf.get("gap_signature")
    if "engine_gaps" in run and "total" not in gaps:
        return scripts, None
    if coverage[-1]:
        if not isinstance(signature, str) or not re.fullmatch("[0-9a-f]{16}", signature):
            return scripts, None
        coverage.append(signature)
    elif "gap_signature" in perf:
        return scripts, None
    return scripts, coverage


def _snapshot(run, options):
    scripts, coverage = _measurements(run, options)
    if scripts is None:
        return None  # An unavailable profile cannot supply even an empty reference.
    perf = run["perf"]
    estimated = set(perf["estimated"])
    values = {_key(name): [number, name in estimated] for name, number in perf["metrics"].items()}
    sites = {_key(item["site"]): [item["wall_ms"], item["calls"]] for item in scripts}
    return {"frames": perf["frames"], "metrics": values, "scripts": sites,
            "limits": _key(sorted(perf.get("not_measured", []))),
            "coverage": _key(coverage) if coverage is not None else None}


def _change(before, after, *, timing=False, estimated=False):
    delta = after - before
    if not math.isfinite(delta):
        return {"before": before, "after": after, "signal": "inconclusive"}
    out = {"before": before, "after": after, "delta": delta}
    if before:
        percent = delta / abs(before) * 100
        if math.isfinite(percent):
            out["pct"] = float(f"{percent:.6g}")
    if estimated:
        out["estimated"] = True
    threshold = max(NOISE_MS, abs(before) * (NOISE_PERCENT / 100))
    if not delta:
        out["signal"] = "unchanged"
    elif timing and (abs(delta) <= threshold or math.isclose(abs(delta), threshold)):
        out["signal"] = "within_noise"
    elif timing and delta > 0 and not estimated:
        out["signal"] = "possible_regression"
    else:
        out["signal"] = "increase" if delta > 0 else "decrease"
    return out


def _compare_run(run, before, after):
    out = {"device": run.get("device", "default"), "frames": after["frames"]}
    if before["coverage"] is None or after["coverage"] is None:
        return dict(out, status="inconclusive", reason="API gap signature unavailable")
    if before["frames"] != after["frames"]:
        return dict(out, status="inconclusive", reason="frames changed", before_frames=before["frames"])
    if before["coverage"] != after["coverage"]:
        return dict(out, status="inconclusive", reason="asset, HTTP or API gap coverage changed")

    # Only the engine's aggregate covers sites outside the two top lists.
    metrics, scripts = {}, []
    sites_changed = before["scripts"].keys() != after["scripts"].keys()
    old, new = before["metrics"], after["metrics"]
    common = {k for k in old.keys() & new.keys() if old[k][1] == new[k][1]}
    timed = False
    for name in sorted(run["perf"]["metrics"]):
        k = _key(name)
        if k not in common:
            continue
        timing = name.endswith("_ms")
        if timing and not new[k][1] and min(old[k][0], new[k][0]) > 0:
            timed = True
        show_total = sites_changed and (name.startswith("script_") or name in ("wall_ms", "step_wall_ms"))
        if old[k][0] != new[k][0] or show_total:
            metrics[name] = _change(old[k][0], new[k][0], timing=timing, estimated=new[k][1])
    if metrics:
        out["metrics"] = metrics
    out["metrics_compared"] = len(common)
    if old.keys() != common or new.keys() != common:
        out["metrics_unmatched"] = {"before": len(old) - len(common), "after": len(new) - len(common)}

    old, new = before["scripts"], after["scripts"]
    for i, k in enumerate(new, 1):
        if k in old and old[k] != new[k]:
            row = {"rank": i}
            if old[k][0] != new[k][0]:
                row["wall_ms"] = _change(old[k][0], new[k][0], timing=True)
            if old[k][1] != new[k][1]:
                row["calls"] = _change(old[k][1], new[k][1])
            scripts.append(row)
    if scripts:
        out["scripts"] = scripts
    if (any(change["signal"] == "possible_regression" for change in metrics.values())
            or any(row.get("wall_ms", {}).get("signal") == "possible_regression" for row in scripts)):
        out["possible_regression"] = True
    out["sites_compared"] = len(old.keys() & new.keys())
    if sites_changed:
        out["sites_unmatched"] = {"before": len(old.keys() - new.keys()), "after": len(new.keys() - old.keys())}
    if before["limits"] != after["limits"]:
        out["reason"] = "measurement limitations changed"
    elif sites_changed:
        out["reason"] = "listed script sites changed"
    elif "metrics_unmatched" in out:
        out["reason"] = "measured metrics or estimates changed"
    elif not timed:
        out["reason"] = "no common positive measured aggregate timing"
    if "reason" in out:
        out["status"] = "inconclusive"
    else:
        out["status"] = "changed" if metrics or scripts else "equal"
    return out


def _compare(plan, runs, current):
    previous = plan.previous
    out = {"baseline": plan.baseline, "status": "inconclusive"}
    if "executable" not in previous or "executable" not in current:
        return dict(out, reason="play_test executable identity unavailable")
    if previous["executable"] != current["executable"]:
        return dict(out, reason="play_test executable changed")
    if previous["snapshot"] != current["snapshot"]:
        return dict(out, reason="profile access changed")
    if previous["runs"].keys() != current["runs"].keys():
        return dict(out, reason="devices changed")
    out["noise"] = {"timing_ms_floor": NOISE_MS, "timing_percent": NOISE_PERCENT}
    out["note"] = ("One pair cannot establish statistical significance or prove a leak. "
                   "Timing noise uses the larger threshold. "
                   "Rank indexes current scripts from 1. Missing values are excluded.")
    if plan.mutable_save:
        out["note"] += " Save contents may differ."
    out["runs"] = [_compare_run(run, previous["runs"][key], item)
                   for run, (key, item) in zip(runs, current["runs"].items())]
    statuses = {row["status"] for row in out["runs"]}
    coverage_matches = all(item["coverage"] is not None and item["coverage"] == previous["runs"][key]["coverage"]
                           for key, item in current["runs"].items())
    if coverage_matches and any(row.get("possible_regression") for row in out["runs"]):
        out["possible_regression"] = True
    if "inconclusive" not in statuses:
        out["status"] = "changed" if "changed" in statuses else "equal"
    return out


def _failure(run):
    if isinstance(run.get("asset_access"), dict) and run["asset_access"].get("complete") is False:
        return "incomplete saved asset access"
    if (run.get("ok") is not True or run.get("cancelled") or "error" in run or run.get("kicked")
            or run.get("failed_step") or run.get("steps_skipped")):
        return "run failed or incomplete"
    if run.get("errors") or run.get("errors_more") or run.get("error_count") or run.get("errors_unsampled"):
        return "script errors"
    if "problems" in run:
        problems = run["problems"]
        if not isinstance(problems, dict) or type(problems.get("errors")) is not int:
            return "missing script error count"
        if problems["errors"]:
            return "script errors"
    return None


def _incomplete(plan, run):
    from .playtest import probe_complete, step_issue

    if (plan.probe_required or "probe" in run) and not probe_complete(run.get("probe")):
        return "probe failed or incomplete"
    return step_issue(run, plan.repetitions, reference=True)


def finish(plan: Plan | None, job):
    """Call once in the Job finish callback, before any paging or report decoration."""
    if plan is None or job.result is None:
        return
    from .playtest import enforce_play_status

    result = job.result
    if not isinstance(result, dict):
        raise RuntimeError("Invalid perf result")
    result.pop("perf_id", None)
    result.pop("perf_comparison", None)
    if job.cancelled or job.error is not None:
        result["perf_comparison"] = {"status": "inconclusive", "reason": "cancelled or failed job"}
        return
    if result.get("partial") is True and result.get("ok") is False:
        result["perf_comparison"] = {"status": "inconclusive", "reason": "incomplete Play report"}
        return
    runs = _report_runs(job.request, result)
    reason = enforce_play_status(result, job.request) or _failure(result)
    unavailable = set()
    devices = {}
    for run in runs:
        reason = reason or _failure(run) or _incomplete(plan, run)
        if reason:
            # Still reject malformed measurements on every device, even without a reference to save.
            _measurements(run, plan.options)
            continue
        item = _snapshot(run, plan.options)
        if item is None:
            unavailable.add(run["perf"]["scripts_unavailable"])
            continue
        key = _key(run.get("device"))
        if key in devices:
            reason = reason or "duplicate device"
        devices[key] = item
        if not item["frames"]:
            reason = reason or "no frames processed"
    if reason or unavailable:
        result["perf_comparison"] = {"status": "inconclusive",
                                     "reason": reason or f"scripts unavailable ({', '.join(sorted(unavailable))})"}
        return
    snapshot = bool(result.get("profile_note")) or (result.get("profile") or {}).get("mode") == "snapshot"
    current = {"scenario": plan.scenario, "snapshot": snapshot, "runs": devices}
    digest = getattr(job, "perf_binary_sha256", None)
    if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
        current["executable"] = _key(digest)
    comparison = None
    if plan.previous:
        comparison = _compare(plan, runs, current)
    elif "executable" not in current:
        comparison = {"status": "inconclusive", "reason": "play_test executable identity unavailable"}
    elif any(item["coverage"] is None for item in devices.values()):
        comparison = {"status": "inconclusive", "reason": "API gap signature unavailable"}
    with job.lock:
        if job.cancelled or getattr(job, "abandoned", False):
            result["perf_comparison"] = {"status": "inconclusive", "reason": "cancelled job"}
            return
        result["perf_id"] = _save(plan.state, current)
        if comparison:
            result["perf_comparison"] = comparison
