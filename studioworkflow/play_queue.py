"""Cross-process Play admission. Only live file locks count, including after a crash."""

from collections import Counter
from contextlib import ExitStack, contextmanager
import json
import math
import os
import re
import secrets
import time

from . import play_budget, play_options, supervisor
from .bridge import lock_file


def _timestamp(value):
    try:
        return type(value) in (int, float) and value >= 0 and math.isfinite(value * 1000)
    except OverflowError:
        return False


def _read(stream):
    # Byte zero is mandatory-locked on Windows. The gate protects the rest.
    stream.seek(1)
    data = stream.read(1025)
    if len(data) > 1024:
        raise ValueError("Oversized active Play ticket")
    record = json.loads(data, object_pairs_hook=play_budget._unique_fields)
    if (not isinstance(record, dict) or type(record.get("pid")) is not int
            or not isinstance(record.get("project"), str) or not re.fullmatch("[0-9a-f]{64}", record["project"])
            or type(record.get("max_project_plays")) is not int or not 1 <= record["max_project_plays"] <= 16
            or not _timestamp(record.get("queued"))
            or "started" not in record or record["started"] is not None and (
                not _timestamp(record["started"]) or record["started"] < record["queued"])
            or "task" not in record):
        raise ValueError("Invalid active Play ticket")
    if record["task"] is not None:
        play_options.validate_task(record["task"])
    return record


def _ticket(path, *, optional=False):
    if not supervisor._safe_file(path).is_file():
        if optional and not path.exists():
            return None
        raise OSError("Unsafe Play ticket")
    with path.open("r+b") as stream:
        try:
            lock_file(stream, blocking=False)
        except BlockingIOError:
            record = _read(stream)
            record["ticket"] = path.name
            return record
    path.unlink()
    return None


def _live(folder):
    owners, waiting = [], []
    for path in folder.iterdir():
        if not re.fullmatch(r"ticket-[0-9a-f]{24}\.lock", path.name):
            continue
        record = _ticket(path)
        if record is not None:
            (owners if record["started"] is not None else waiting).append(record)
    waiting.sort(key=lambda item: (item["queued"], item["ticket"]))
    return owners, waiting


def _publish(stream, policy, task, queued, started):
    record = {"pid": os.getpid(), "task": task, "queued": queued, "started": started,
              "project": policy["project"], "max_project_plays": policy["max_project_plays"]}
    stream.seek(1)
    stream.write(json.dumps(record).encode("ascii"))
    stream.truncate()
    stream.flush()


def _milliseconds(start, end):
    return max(0, round((end - start) * 1000))


def _summary(record, now):
    started = record["started"]
    result = {key: record[key] for key in ("pid", "task", "project")}
    result["queue_ms"] = _milliseconds(record["queued"], now if started is None else started)
    if started is not None:
        result["elapsed_ms"] = _milliseconds(started, now)
    return result


def control(root, action, **kwargs):
    """Serialize policy changes with admission and return a snapshot of live jobs."""
    folder = play_budget.directory()
    with supervisor._election(folder / "admission.lock", time.monotonic() + 1):
        owners, waiting = _live(folder)
        policy = play_budget.control(root, action, **kwargs)
        now = time.monotonic()
        return {**policy, "active": len(owners), "waiting": len(waiting),
                "project_active": sum(item["project"] == policy["project"] for item in owners),
                "owners": [_summary(item, now) for item in owners],
                "queue": [dict(_summary(item, now), position=i) for i, item in enumerate(waiting, 1)]}


def poll(job, queue):
    """Refresh a requested position at most twice a second, without waiting for the gate."""
    scan = getattr(job, "_queue_scan", None)
    now = time.monotonic()
    if scan is None or now - scan[1] < 0.5:
        return queue
    path, _ = scan
    try:
        if play_budget.directory() != path.parent:
            return queue
        with supervisor._election(path.parent / "admission.lock", now):
            if job._queue_scan is not scan:
                return queue
            _, waiting = _live(path.parent)
            for index, item in enumerate(waiting, 1):
                if item["ticket"] == path.name:
                    queue = {**job.queue_status, "position": index}
                    job.queue_status = queue
                    job._queue_scan = (path, time.monotonic())
                    break
    except (OSError, ValueError, RecursionError):
        # The worker owns admission errors. A poll can still report its last snapshot.
        pass
    return queue


def _available(policy, owners, ahead):
    if len(owners) >= policy["limit"]:
        return False
    taken, limits = Counter(), {}

    def maximum(item):
        # Copies may have different settings. Respect the stricter active limit.
        limit = item["max_project_plays"]
        return min(limit, limits.get(item["project"], limit))

    def count(item):
        project = item["project"]
        limits[project] = maximum(item)
        taken[project] += 1

    for item in owners:
        count(item)
    # Give earlier eligible callers first choice, skipping projects already at capacity.
    free = policy["limit"] - len(owners)
    for item in ahead:
        if taken[item["project"]] < maximum(item):
            count(item)
            free -= 1
            if not free:
                return False
    return taken[policy["project"]] < maximum(policy)


def _ahead(waiting, name, project):
    for index, item in enumerate(waiting):
        if item["ticket"] == name:
            if item["project"] != project:
                raise ValueError("The Play project changed while waiting")
            return waiting[:index]
    raise RuntimeError("Lost the Play queue ticket")


def _blocked(path, policy, owners):
    # A prior scan can only rule out admission, and only while the blocking locks are still live.
    if not policy["paused"]:
        same = [item for item in owners if item["project"] == policy["project"]]
        if same and not _available(policy, same, ()):
            owners = same
        elif len(owners) < policy["limit"]:
            return False
        for item in owners:
            if _ticket(path.parent / item["ticket"], optional=True) != item:
                return False
    own = _ticket(path, optional=True)
    return own is not None and own["started"] is None and own["project"] == policy["project"]


def _reason(policy, owners):
    if policy["paused"]:
        return "paused"
    if len(owners) >= policy["limit"]:
        return f"computer limit of {policy['limit']}"
    limits = [item["max_project_plays"] for item in owners if item["project"] == policy["project"]]
    if len(limits) >= (limit := min([policy["max_project_plays"], *limits])):
        return f"project limit of {limit}"
    return "earlier requests"


def _admission(folder, policy, name):
    owners, waiting = _live(folder)
    ahead = waiting if name is None else _ahead(waiting, name, policy["project"])
    admitted = not policy["paused"] and _available(policy, owners, ahead)
    return admitted, owners, len(ahead) + 1


@contextmanager
def reserve(job):
    """Hold one ticket across preparation and execution. Waiting tickets use no Play slots."""
    if job.workspace is None or getattr(job, "seed_only", False):
        yield
        return
    task = job.options.get("task")
    wait = job.options.get("queue_wait", 0)
    folder = play_budget.directory()
    path = folder / f"ticket-{secrets.token_hex(12)}.lock"
    started = time.monotonic()
    deadline = started + wait
    delay = 0.05
    wake = getattr(job, "_io_ready", None)
    ticket = None
    published_limit = None
    reason = None
    owners = ()
    previous = {} if wait else None
    with ExitStack() as held:
        while True:
            job.raise_if_cancelled()
            now = time.monotonic()
            if wait and now >= deadline:
                raise TimeoutError("Play queue wait expired. Check play-control --action status.")
            with ExitStack() as gate:
                # Recheck cancellation while another process holds the admission lock.
                until = min(deadline, now + 0.5) if wait else now + 1
                try:
                    gate.enter_context(supervisor._election(folder / "admission.lock", until))
                except TimeoutError:
                    job.raise_if_cancelled()
                    if wait:
                        continue
                    raise TimeoutError("Play queue is busy. Check play-control --action status or use queue_wait.") from None
                job.raise_if_cancelled()
                policy = play_budget.check(job.workspace, task, previous=previous)
                if policy["remaining"] == 0:
                    raise ValueError("Play task budget exhausted. Check play-control --action status.")
                scanned = ticket is None or not _blocked(path, policy, owners)
                if scanned:
                    admitted, owners, position = _admission(folder, policy, path.name if ticket is not None else None)
                else:
                    admitted = False
                    position = job.queue_status["position"]
                now = time.monotonic()
                if wait and now >= deadline:
                    raise TimeoutError("Play queue wait expired. Check play-control --action status.")
                if not admitted:
                    reason = _reason(policy, owners)
                if not admitted and not wait:
                    state = "paused" if policy["paused"] else f"busy ({reason})"
                    raise TimeoutError(f"Play queue is {state}. Check play-control --action status or use queue_wait.")
                if ticket is None:
                    ticket = held.enter_context(path.open("x+b"))
                    lock_file(ticket, blocking=False)
                    if not admitted:
                        held.callback(setattr, job, "_queue_scan", None)
                # Later callers use this limit to decide if our ticket has priority.
                if admitted or published_limit != policy["max_project_plays"]:
                    _publish(ticket, policy, task, started, now if admitted else None)
                    published_limit = policy["max_project_plays"]
                queue_ms = _milliseconds(started, now)
                if admitted:
                    if wait:
                        job._queue_scan = None
                    job.queue_status = {"queue_ms": queue_ms, **({"reason": reason} if reason else {})}
                    job.raise_if_cancelled()
                    if policy["remaining"] is not None:
                        play_budget.consume(job.workspace, task, project_id=policy["project"])
                    break
                if scanned:
                    job._queue_scan = (path, now)
                job.queue_status = {"queue_ms": queue_ms, "position": position, "paused": policy["paused"],
                                    "reason": reason}
            pause = min(delay, max(0, deadline - time.monotonic()))
            if wake is None:
                time.sleep(pause)
            else:
                wake.wait(pause)
            delay = min(delay * 2, 0.5)
        del previous
        yield
