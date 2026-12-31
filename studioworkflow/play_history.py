"""Opt-in, workspace-local Play summaries. Script text and values stay out of history."""

import contextlib
import hmac
import json
import os
from pathlib import Path
import re
import signal

from .play_options import REPORT_PATTERN


KEEP_REPORTS = 100
MAX_REPORT = 16 * 1024
MAX_SCAN = 4096
MAX_PRUNE = 16


def register(commands):
    parser = commands.add_parser("play-report", allow_abbrev=False,
                                 help="read a compact Play report saved by --save-report")
    parser.add_argument("--id", dest="report_id", required=True, help="report_id returned by Play in this workspace")


def execute(args):
    report = load(args.root.resolve(), args.report_id)
    report.pop("baseline_data")
    return report


def _counts(data, names):
    if not isinstance(data, dict):
        return {}
    return {k: data[k] for k in names if type(data.get(k)) is int and 0 <= data[k] < 2**64}


def _compact(report):
    from .play_recovery import WINDOWS_STATUS

    result = {"ok": report.get("ok") is True}
    for k in ("steps_ok", "partial", "timed_out", "crashed", "render_incomplete", "cancelled", "log_incomplete",
              "asset_failures_truncated", "reused", "place_cache_hit", "worker_retired", "probe_failed"):
        if type(report.get(k)) is bool:
            result[k] = report[k]
    result.update(_counts(report, ("failed_step", "last_step", "error_count", "frames",
                                   "assets_failed", "asset_failure_count", "asset_retry_count",
                                   "queue_ms", "prepare_ms", "elapsed_ms", "timeout_ms", "worker_peak_bytes", "memory_mb")))
    for key, allowed in (
        ("mode", ("edit", "check", "play")),
        ("worker_mode", ("pooled", "dedicated")),
        ("stop_reason", ("game_time", "real_time", "memory", "engine_stopped", "lost_output", "process_died",
                         "asset_authorization", "unknown")),
        ("failure_kind", ("missing_report", "abnormal_exit", "asset_authorization", "timeout")),
        ("os_diagnostic", (*signal.Signals.__members__, *WINDOWS_STATUS.values())),
    ):
        if report.get(key) in allowed:
            result[key] = report[key]
    code = report.get("exit_code")
    for key in ("last_step", "exit_code"):
        if key in report and report[key] is None:
            result[key] = None
    if type(code) is int and -2**31 <= code < 2**32:
        result["exit_code"] = code
        if "exit_code_hex" in report:
            result["exit_code_hex"] = f"0x{code & 0xffffffff:08X}"
    timing = report.get("time")
    if isinstance(timing, dict):
        phases = _counts(timing.get("phases_ms"), ("load", "engine", "warmup", "scenario", "finish"))
        if phases:
            result["time"] = {"phases_ms": phases}
    quality = report.get("quality")
    if isinstance(quality, dict) and quality.get("status") in ("issues", "unknown", "not_captured", "no_issues_reported"):
        result["quality"] = {"status": quality["status"]}
    comparison = report.get("comparison_errors")
    if isinstance(comparison, dict) and comparison.get("status") in ("ok", "insufficient", "incompatible"):
        summary = result["comparison_errors"] = {"status": comparison["status"]}
        for group in ("errors", "assets"):
            counts = _counts(comparison.get(group), ("new", "worsened", "recurring", "resolved"))
            if counts:
                summary[group] = counts
    return result


def _location(root):
    from .playtest import CaptureArea
    if root is None:
        raise ValueError("Play reports require a workspace")
    state = Path(root).absolute() / ".studio-workflow"
    return CaptureArea(state / "captures"), state / "play-reports"


def _integrity_suffix(tag):
    return b',"integrity":"' + tag.encode("ascii") + b'"}'


def save(root, report):
    from . import play_assets, play_baseline, playtest

    area, folder = _location(root)
    report_id = os.urandom(16).hex()
    baseline = report.get("baseline_data")
    if baseline is None:
        baseline = play_baseline.summarize(report)
    if not play_baseline.validate_summary(baseline):
        raise ValueError("Invalid Play baseline summary")
    # Reuse aggregate status and counts without serializing large probes or sheets.
    fields = ("ok", "error_count", "errors", "problems", "visual", "failed_step", "log_incomplete")
    summary = {k: report[k] for k in fields if k in report}
    if isinstance(report.get("runs"), list):
        summary["runs"] = [{k: run[k] for k in fields if k in run} if isinstance(run, dict) else None
                           for run in report["runs"]]
    verdict = playtest.verdict(summary)
    runs = report["runs"] if "runs" in summary else [report]
    if any(isinstance(run, dict) and isinstance(run.get("probe"), dict) and not run["probe"].get("omitted")
           and not playtest.probe_complete(run["probe"]) for run in runs):
        verdict["probe_failed"] = True
    # Short capture results omit the groups retained before display compaction.
    if not summary.keys() & {"runs", "error_count", "errors", "problems"}:
        if baseline["complete"]:
            verdict["error_count"] = sum(baseline["errors"].values())
        else:
            verdict.pop("error_count", None)
    record = _compact({**report, **verdict})
    record.update(report_id=report_id, baseline_data=baseline)
    with area.directory(folder, create=True):
        try:
            (folder / ".key").lstat()
        except FileNotFoundError:
            with contextlib.suppress(FileExistsError):
                area.publish(folder / ".key", os.urandom(32), None)
        data = play_assets._record_bytes(record)
        suffix = _integrity_suffix(play_assets._tag(area, folder, report_id, data))
        if len(data) - 1 + len(suffix) > MAX_REPORT:
            raise ValueError("Oversized Play summary")
        data = b"".join((memoryview(data)[:-1], suffix))
        area.publish(folder / (report_id + ".json"), data, None)
        with contextlib.suppress(OSError, ValueError):
            _prune(area, folder, report_id)
    return report_id


def _verified(area, folder, report_id, *, compact=True):
    from . import play_assets, play_baseline, play_recovery

    data = play_assets._read(area, folder / (report_id + ".json"), MAX_REPORT)
    record = json.loads(data, object_pairs_hook=play_recovery._unique)
    if (not isinstance(record, dict) or record.get("report_id") != report_id
            or data != play_assets._record_bytes(record)):
        raise ValueError
    tag = record.pop("integrity", None)
    if not isinstance(tag, str) or not tag.isascii():
        raise ValueError
    suffix = _integrity_suffix(tag)
    # Reuse the canonical bytes only when integrity is the last field.
    if data.endswith(suffix):
        payload = b"".join((memoryview(data)[:-len(suffix)], b"}"))
    else:
        payload = play_assets._record_bytes(record)
    expected = play_assets._tag(area, folder, report_id, payload)
    if not hmac.compare_digest(tag, expected):
        raise ValueError
    if not play_baseline.validate_summary(record.get("baseline_data")):
        raise ValueError
    if compact:
        return dict(_compact(record), report_id=report_id, baseline_data=record["baseline_data"])


def load(root, report_id):
    if not isinstance(report_id, str) or not re.fullmatch(REPORT_PATTERN, report_id):
        raise ValueError("Invalid Play report_id")
    area, folder = _location(root)
    try:
        return _verified(area, folder, report_id)
    except (OSError, ValueError, RecursionError):
        raise ValueError("Play report missing, expired or invalid in this workspace") from None


def _prune(area, folder, current):
    """Retire only verified records, leaving edited files and concurrent replacements alone."""
    from heapq import nlargest
    from .playtest import _plain

    names = []

    def candidates():
        for name in names:
            with contextlib.suppress(OSError, ValueError):
                info = _plain(folder / name)
                if info.st_size <= MAX_REPORT:
                    yield info.st_mtime_ns, name, info

    with area.directory(folder) as parent:
        published = current + ".json"
        present = False
        with os.scandir(folder if parent is None else parent) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_SCAN:
                    return
                name = entry.name
                if name == published:
                    present = True
                elif name.endswith(".json") and re.fullmatch(REPORT_PATTERN, name[:-5]):
                    names.append(name)
        if not present or len(names) < KEEP_REPORTS:
            return
        recent = nlargest(KEEP_REPORTS - 1 + MAX_PRUNE, candidates())
        retained = 1
        # Bound verification even when the directory contains many damaged files.
        for index, (_, name, before) in enumerate(recent):
            if retained + len(recent) - index <= KEEP_REPORTS:
                break
            with contextlib.suppress(OSError, ValueError, RecursionError):
                _verified(area, folder, name[:-5], compact=False)
                if retained == KEEP_REPORTS:
                    # Another cleanup may have retired the current report during verification.
                    try:
                        _plain(folder / published)
                    except (OSError, ValueError):
                        return
                path = folder / name
                after = _plain(path)
                if (os.path.samestat(before, after) and before.st_size == after.st_size
                        and before.st_mtime_ns == after.st_mtime_ns):
                    if retained < KEEP_REPORTS:
                        retained += 1
                    else:
                        os.unlink(path if parent is None else name, dir_fd=parent)
