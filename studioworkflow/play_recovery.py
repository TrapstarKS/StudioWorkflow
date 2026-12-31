"""Recover a bounded, untrusted prefix from a failed capture run. Never replay an action."""

import json
import math
import os
import signal
import stat
import time


MAX_LINE = 16_384
MAX_STEPS = 200
NAME = "report.jsonl"
ACTIONS = {"capture", "click", "click_3d", "prompt", "fire", "key", "action", "text", "wait", "run", "layout"}
KEYS = {"schema", "run", "partial", "i", "action", "step_ok", "frames", "simulation_tick"}
WINDOWS_STATUS = {
    0xC0000005: "STATUS_ACCESS_VIOLATION",
    0xC0000017: "STATUS_NO_MEMORY",
    0xC00000FD: "STATUS_STACK_OVERFLOW",
    0xC000012D: "STATUS_COMMITMENT_LIMIT",
    0xC0000374: "STATUS_HEAP_CORRUPTION",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN",
}


OUT_OF_MEMORY = ("STATUS_NO_MEMORY", "STATUS_COMMITMENT_LIMIT")


def require_new(folder):
    try:
        (folder / NAME).lstat()
    except FileNotFoundError:
        return
    raise FileExistsError("Capture report.jsonl already exists")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _finite(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _step(data, previous, index, folder, action, captures):
    row = json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
    if (not isinstance(row, dict) or not KEYS <= row.keys() or row.keys() - KEYS - {"value", "value_omitted", "memory_mb"}
            or "memory_mb" in row and (type(row["memory_mb"]) is not int or not 0 < row["memory_mb"] < 2**32)
            or "value_omitted" in row and (row["value_omitted"] is not True or "value" in row)
            or any(type(row[k]) is not int for k in ("schema", "i", "frames", "simulation_tick"))
            or row["schema"] != 1 or row["run"] != folder.name or row["partial"] is not True
            or row["i"] != index or type(row["step_ok"]) is not bool
            or not isinstance(row["action"], str) or (ACTIONS & action.keys()) != {row["action"]}):
        raise ValueError("unrecognized step")
    before = previous["frames"] if previous else 0
    tick = previous["simulation_tick"] if previous else 0
    count = captures[index][0] if index in captures else 0
    if (not tick <= row["simulation_tick"] <= 2**53 or not before <= row["frames"] <= before + count
            or row["step_ok"] and row["frames"] != before + count):
        raise ValueError("inconsistent step")
    # Values, script text and arbitrary extensions must not pass through a crash diagnostic.
    item = {key: row[key] for key in ("i", "action", "step_ok", "frames", "simulation_tick")}
    if row.keys() & {"value", "value_omitted"}:
        item["value_omitted"] = True
    if "memory_mb" in row:
        item["memory_mb"] = row["memory_mb"]
    return item


def _prefix(area, actions, captures, job):
    folder = area.run
    path = folder / NAME
    prefix = []
    with area.directory(folder) as parent:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("unsafe journal")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path if parent is None else NAME, flags, dir_fd=parent), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError("journal changed")
            truncated = False
            for i, action in enumerate(actions[:MAX_STEPS], 1):
                if job is not None:
                    job.raise_if_cancelled()
                line = stream.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    truncated = True
                    break
                try:
                    entry = _step(line, prefix[-1] if prefix else None, i, folder, action, captures)
                except (ValueError, RecursionError):
                    truncated = True
                    break
                prefix.append(entry)
                if not entry["step_ok"] and action.get("optional") is not True:
                    break
            truncated = truncated or bool(stream.read(1))
            for current in (os.fstat(stream.fileno()), path.lstat()):
                if (not os.path.samestat(info, current) or current.st_nlink != 1 or info.st_size != current.st_size
                        or info.st_mtime_ns != current.st_mtime_ns):
                    raise ValueError("journal changed")
    return prefix, {"path": str(path), "truncated": truncated}


def _os_diagnostic(code):
    if os.name == "nt":
        return WINDOWS_STATUS.get(code & 0xffffffff)
    if code < 0:
        try:
            return signal.Signals(-code).name
        except ValueError:
            return None


def memory_note(job, code=None):
    """What proves that the process ended at its memory limit, or an empty text."""
    peak, limit = getattr(job, "worker_peak_bytes", None), getattr(job, "worker_limit_bytes", None)
    # The allocation that was refused is not in the peak.
    if type(peak) is int and type(limit) is int and peak >= limit // 16 * 15:
        # Only a reused process has this limit.
        return f' Its memory was at the limit: {peak >> 20} of {limit >> 20} MB. worker="dedicated" has no such limit.'
    if os.name == "nt" and code is not None and (status := _os_diagnostic(code)) in OUT_OF_MEMORY:
        return f" Windows gave it no more memory ({status})."
    return ""


def recover(area, actions, captures, job, exit_code, *, full, video, asset_error=None,
            timed_out=False, started=None, timeout=None):
    elapsed = time.monotonic() - started if started is not None else None
    try:
        entries, journal = _prefix(area, actions, captures, job)
    except FileNotFoundError:
        entries, journal = [], {"reason": "missing"}
    except (OSError, ValueError):
        entries, journal = [], {"reason": "unsafe_or_unreadable"}
    last = entries[-1] if entries else None
    if asset_error:
        if not last or not last["frames"]:
            raise ValueError(asset_error)
        failure, stopped, reason = "asset_authorization", "asset authorization failed", "asset_authorization"
        summary = "Studio access could not be confirmed. PNGs kept."
    elif timed_out:
        # Not the time cap of the game: play_test itself never answered.
        failure, stopped, reason = "timeout", "host deadline", "real_time"
        summary = "The host ended Play at its deadline, before a complete report arrived."
    elif exit_code not in (None, 0):
        failure, stopped, reason = "abnormal_exit", "abnormal exit", "process_died"
        summary = "Play exited abnormally without a complete report. Cause unknown."
    else:
        # A worker can return a bad frame while poll() still has no exit status.
        failure, stopped, reason = "missing_report", "incomplete report", "unknown"
        summary = "Missing or invalid Play report. Cause unknown."
    if not asset_error and (note := memory_note(job, exit_code)):
        if not timed_out:
            stopped, reason, summary = "memory limit", "memory", "Play ended without a complete report."
        summary += note
    peak = getattr(job, "worker_peak_bytes", None)
    memory = max([peak >> 20 if type(peak) is int else 0, *(entry.get("memory_mb", 0) for entry in entries)])
    report = {
        "ok": False, "partial": True, "crashed": failure == "abnormal_exit", "exit_code": exit_code,
        "failure_kind": failure,
        "stopped": stopped, "stop_reason": reason, "timed_out": failure == "timeout", "last_step": last["i"] if last else None,
        "summary": f"{summary} Only complete step records are shown. No actions retried.",
        "log_incomplete": True, "journal": {**journal, "steps_recovered": len(entries)}, "steps": entries,
        "visual": {"directory": str(area.run), "png_pattern": "frame-%03d.png",
                   "frames_at_last_step": last["frames"] if last else None},
    }
    if elapsed is not None:
        report["elapsed_ms"] = round(elapsed * 1000)
    if timeout is not None:
        report["timeout_ms"] = round(timeout * 1000)
    if (mode := getattr(job, "worker_mode", None)) in ("dedicated", "pooled"):
        report["worker_mode"] = mode
    if isinstance(reason := getattr(job, "worker_fallback", None), str):
        report["worker_fallback"] = reason
    if type(peak := getattr(job, "worker_peak_bytes", None)) is int and peak > 0:
        report["worker_peak_bytes"] = peak
    if memory:
        report["memory_mb"] = memory
    if exit_code is not None:
        report["exit_code_hex"] = f"0x{exit_code & 0xffffffff:08X}"
        if failure == "abnormal_exit" and (diagnostic := _os_diagnostic(exit_code)):
            report["os_diagnostic"] = diagnostic
    if asset_error:
        report["error"] = asset_error
    if video:
        report["video"] = {"ok": False, "requested_fps": video.rate, "requested_frames": len(video.frames),
                           "error": "Incomplete Play report. No video created. Check the remaining PNGs."}
    from . import play_quality
    report["quality"] = play_quality.describe(report)
    if getattr(job, "options", {}).get("sheet"):
        report["sheet"] = {"ok": False, "error": "Incomplete Play report. No sheet created. Check the remaining PNGs."}
    log = area.run / "report.json"
    area.publish(log, json.dumps(report, ensure_ascii=True, indent=2).encode(), job)
    report["log"] = str(log)
    if not full and len(entries) > 1:
        report.update(steps=entries[-1:], steps_omitted=len(entries) - 1)
    return report
