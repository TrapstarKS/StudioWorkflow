"""Explicit, workspace-local comparisons of Play console and asset failures."""

import hashlib
import json
import re


MAX_GROUPS = 128
MAX_COUNT = (1 << 63) - 1
_DIGEST = re.compile("[0-9a-f]{64}")
_DIGITS = re.compile("[0-9]+")
_INCOMPLETE = (
    "partial", "timed_out", "crashed", "cancelled", "error", "failed_step", "steps_skipped", "kicked",
    "errors_more", "errors_unsampled", "asset_failures_truncated", "assets_failed_why_dropped",
    "assets_failed_no_id_omitted", "truncated",
)
_STOPPED_EARLY = ("time cap", "real-time budget", "engine stopped", "engine did not confirm stop",
                  "the run used its ", "until was not true", "lost output or replies")


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def signature(request, source=None):
    """The scenario can stay fixed while the place version and overlaid code change."""
    from .playtest import SCRIPTED
    fields = (
        "mode", "seconds", "steps", "watch", "until", "speed", "real_seconds", "device", "players",
        "user", "probe", "probe_target", "on", "allow_http", "strict_apis", "profile_dir", "reset_profile",
        "seed", "asset_auth", "asset_limit", "asset_bytes", "asset_timeout", "asset_paths", "asset_rest",
        "asset_cache", "asset_scope", "follow_requires", "preload_ui", "reset_failed_assets", "place", "place_id",
    )
    scenario = {k: request[k] for k in fields if request.get(k) is not None}
    scenario["source"] = source or request.get("file") or request.get("source")
    scenario["scripted"] = request.get("perf", False) is not False or any(key in request for key in SCRIPTED)
    # Short scripted reports omit the console source. Cross-format matches would misidentify groups.
    scenario["full"] = bool(request.get("capture_dir")) or request.get("report") == "full"
    return _digest(scenario)


def _is_digest(value):
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _count(value):
    return type(value) is int and 0 < value <= MAX_COUNT


def validate_summary(data):
    if (not isinstance(data, dict) or data.keys() != {"version", "signature", "complete", "errors", "assets"}
            or type(data["version"]) is not int or data["version"] != 1
            or type(data["complete"]) is not bool or not _is_digest(data["signature"])):
        return False
    errors, assets = data["errors"], data["assets"]
    return (isinstance(errors, dict) and isinstance(assets, dict) and len(errors) + len(assets) <= MAX_GROUPS
            and all(_is_digest(k) and _count(n) for group in (errors, assets) for k, n in group.items()))


def _add(data, category, identity, count, digests):
    if not _count(count):
        return False
    groups = data[category]
    key = digests.get(identity)
    if key is None:
        key = digests[identity] = _digest(identity)
    previous = groups.get(key, 0)
    if not previous and len(data["errors"]) + len(data["assets"]) >= MAX_GROUPS:
        return False
    if previous + count > MAX_COUNT:
        return False
    groups[key] = previous + count
    return True


def _console(data, run, index):
    problems = run.get("problems", {})
    if (not isinstance(problems, dict) or problems.get("more") or problems.get("distinct_is_lower_bound")
            or problems.get("truncated")):
        return False
    rows = problems.get("groups", run.get("errors", []))
    if (not isinstance(rows, list) or len(rows) > MAX_GROUPS
            or problems.get("distinct", len(rows)) != len(rows)):
        return False
    seen = 0
    digests = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("level", "error") not in ("warning", "error"):
            return False
        if row.get("level") == "warning":
            continue
        message, script, source = row.get("message"), row.get("script", ""), row.get("source", "")
        if (not isinstance(message, str) or not message or len(message) > 500
                or "groups" not in problems and message.endswith("…") and len(message) == 240
                or not isinstance(script, str) or len(script) > 8192 or not isinstance(source, str) or len(source) > 1024):
            return False
        # Match engine::Problems grouping, retaining script identity across line-number changes.
        message = _DIGITS.sub("#", message.partition("\n")[0].strip())
        identity = (index, source, script, message)
        count = row.get("count", 1)
        if not message or not _add(data, "errors", identity, count, digests):
            return False
        seen += count
    return all(type(n) is int and n == seen for n in (problems.get("errors", seen), run.get("error_count", seen)))


def _assets(data, report, runs):
    rows = report.get("asset_failures", [])
    if not isinstance(rows, list) or len(rows) > MAX_GROUPS or report.get("asset_failure_count", len(rows)) != len(rows):
        return False
    access = report.get("asset_access", {})
    if (not isinstance(access, dict) or type(access.get("failed", 0)) is not int
            or not 0 <= access.get("failed", 0) <= len(rows)):
        return False
    # The same missing asset can occur on every device. Keep raw identities local to this report.
    digests = {}
    for row in rows:
        if not isinstance(row, dict) or not _count(row.get("id")):
            return False
        reason = row.get("reason")
        if not isinstance(reason, str) or not reason or len(reason) > 48:
            return False
        if not _add(data, "assets", (row["id"], reason), row.get("count", 1), digests):
            return False
    for run in runs:
        missing = run.get("assets_failed_no_id", [])
        if not isinstance(missing, list) or len(missing) > MAX_GROUPS:
            return False
        for row in missing:
            if not isinstance(row, dict):
                return False
            fields = row.get("kind"), row.get("asked"), row.get("where"), row.get("reason")
            if (any(not isinstance(v, str) or len(v) > 1024 for v in fields)
                    or not _add(data, "assets", fields, 1, digests)):
                return False
        failures = run.get("assets_failed", 0)
        if type(failures) is not int or failures < 0 or (not rows and failures > len(missing)):
            return False
    return True


def summarize(report):
    """Hash before private asset rows and full error groups leave the host."""
    context = {k: report[k] for k in ("mode", "file", "place", "place_id", "device", "asset_auth") if k in report}
    runs = report.get("runs", [report])
    # Direct callers can compare native reports without a Job or the original request.
    if isinstance(runs, list) and runs and isinstance(runs[0], dict) and "problems" in runs[0]:
        context["report"] = "full"
    data = {"version": 1, "signature": signature(context), "complete": False, "errors": {}, "assets": {}}
    if not isinstance(runs, list) or not 1 <= len(runs) <= MAX_GROUPS:
        return data
    for item in ([report, *runs] if "runs" in report else runs):
        if (not isinstance(item, dict) or type(item.get("ok")) is not bool or "log_incomplete" in item
                or item.get("steps_ok") is False or any(item.get(k) for k in _INCOMPLETE)):
            return data
        stopped = item.get("stopped")
        if isinstance(stopped, str) and stopped.startswith(_STOPPED_EARLY):
            return data
    if any(("problems" in run) != ("problems" in runs[0]) for run in runs[1:]):
        return data
    data["complete"] = (all(_console(data, run, i) for i, run in enumerate(runs))
                        and _assets(data, report, runs))
    return data


def attach(job):
    data = getattr(job, "baseline_data", None)
    if data is None:
        data = summarize(job.result)
    data["signature"] = signature(job.request, getattr(job, "scenario_source", None))
    devices = job.request.get("device")
    expected = len(devices) if isinstance(devices, list) else 1
    runs = job.result.get("runs", [job.result])
    if not isinstance(runs, list) or len(runs) != expected:
        data["complete"] = False
    job.result["baseline_data"] = data


def _difference(current, old):
    counts = dict(new=0, worsened=0, recurring=0, resolved=0)
    priority, other = [], []
    keys = sorted(current.keys() | old.keys())
    for key in keys:
        before, after = old.get(key, 0), current.get(key, 0)
        if not before:
            status = "new"
        elif not after:
            status = "resolved"
        else:
            status = "worsened" if after > before else "recurring"
        counts[status] += 1
        samples = priority if status in ("new", "worsened") else other
        if len(samples) < 8:
            samples.append({"id": key[:16], "status": status, "before": before, "after": after})
    return {**counts, "samples": (priority + other)[:8], "omitted": max(0, len(keys) - 8)}


def compare(current_report, old_report):
    """Comparison status describes evidence only. The Play verdict remains strict."""
    current = current_report["baseline_data"] if "baseline_data" in current_report else summarize(current_report)
    old = old_report.get("baseline_data")
    if not validate_summary(old) or not validate_summary(current):
        return {"status": "insufficient", "reason": "Missing or invalid baseline data."}
    if not old["complete"] or not current["complete"]:
        return {"status": "insufficient", "reason": "Incomplete or truncated console or asset evidence."}
    if old["signature"] != current["signature"]:
        return {"status": "incompatible", "reason": "Different place, scenario or console format."}
    return {"status": "ok", "errors": _difference(current["errors"], old["errors"]),
            "assets": _difference(current["assets"], old["assets"])}
