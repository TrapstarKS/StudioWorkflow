"""Bounded process-local handles for authorized Studio transitions and Open Cloud writes."""

import threading
import time
import uuid


_LOCK = threading.Lock()
_JOBS = {}
_LOCAL = threading.local()
# At work at once. One place has one job of each kind: a write to Open Cloud does not wait for its Studio.
LIMITS = {"Studio": 4, "Open Cloud": 16}


class Unknown(ValueError):
    pass


def callback():
    return getattr(_LOCAL, "progress", None)


def op_id():
    """The ID that studio_lifecycle records for what runs in this job, so its end can be asked after a restart."""
    return getattr(_LOCAL, "op_id", None)


class Job:
    def __init__(self, root, place, action, kind="Studio"):
        self.id = "studio-" + uuid.uuid4().hex
        self.root, self.place, self.action, self.kind = root, place, action, kind
        self.began = time.monotonic()
        self.finished = None
        self.done = threading.Event()
        self.phase = "starting"
        self.result = self.error = None

    def update(self, event):
        phase = event.get("phase")
        if isinstance(phase, str):
            self.phase = phase[:80]

    def run(self, task):
        from .mcp_health import issue
        try:
            _LOCAL.progress, _LOCAL.op_id = self.update, self.id.removeprefix("studio-")
            self.result = task()
        except Exception as error:
            self.error = error
            details = getattr(error, "details", None)
            details = details if isinstance(details, dict) else {}
            self.result = {"ok": False, **issue(error, self.phase, code=details.get("code")),
                           "state": details.get("state", "unconfirmed")}
            if details.get("action"):
                self.result["action"] = details["action"]
            if details.get("instance_request_id"):
                self.result["instance_request_id"] = details["instance_request_id"]
        finally:
            _LOCAL.progress = _LOCAL.op_id = None
            with _LOCK:
                self.finished = time.monotonic()
                self.done.set()

    def snapshot(self):
        with _LOCK:
            out = {"job_id": self.id, "action": self.action, "place": self.place,
                   "phase": self.phase, "elapsed_s": round((self.finished or time.monotonic()) - self.began, 1)}
            if self.done.is_set():
                return {**out, "state": "finished", "result": self.result}
            return {**out, "state": "running", "next": f"studio action=wait job_id={self.id}"}


def running(root, place):
    """The Studio job that still works on this place, or None."""
    with _LOCK:
        return next((job for job in _JOBS.values()
                     if (job.root, job.place, job.kind) == (root, place, "Studio") and not job.done.is_set()), None)


def _launch(root, place, action, task, kind="Studio"):
    with _LOCK:
        for key, job in list(_JOBS.items()):
            if job.finished is not None and time.monotonic() - job.finished > 1800:
                del _JOBS[key]
        active = [job for job in _JOBS.values() if job.kind == kind and not job.done.is_set()]
        for job in active:
            if (job.root, job.place) == (root, place):
                step = f"studio action=wait job_id={job.id}"
                error = ValueError(f"{kind} operation in progress ({job.action}: {job.phase}). Do not repeat it. Next: {step}")
                error.details = {"code": "studio_busy", "action": step}
                raise error
        if len(active) >= LIMITS[kind]:
            raise ValueError(f"Too many {kind} operations. Wait for a job to finish.")
        if len(_JOBS) >= 32:
            oldest = min((job for job in _JOBS.values() if job.finished is not None), key=lambda job: job.finished)
            del _JOBS[oldest.id]
        job = Job(root, place, action, kind)
        _JOBS[job.id] = job
        try:
            threading.Thread(target=job.run, args=(task,), name=f"studio-{action}", daemon=True).start()
        except RuntimeError:
            del _JOBS[job.id]
            raise
    return job


def start(root, place, action, task):
    return _launch(root, place, action, task).snapshot()


def answer(root, place, action, task, seconds, calls, kind="Studio"):
    """The task's own result or error when it ends within `seconds`. Otherwise its handle, and the task goes on."""
    job = _launch(root, place, action, task, kind)
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0 and not calls.gave_up():
        if job.done.wait(min(0.25, remaining)):
            break
    seen = job.snapshot()
    if seen["state"] == "running":
        return {**seen, "note": f"{action} is still working after {round(seconds, 1):g} s and goes on by itself. Do not repeat it."}
    with _LOCK:
        _JOBS.pop(job.id, None)
    if job.error is not None:
        raise job.error
    return job.result


def drain(seconds):
    """Before the process ends: a close cut in the middle would leave its save unconfirmed."""
    deadline = time.monotonic() + seconds
    with _LOCK:
        jobs = [job for job in _JOBS.values() if not job.done.is_set()]
    for job in jobs:
        job.done.wait(max(0, deadline - time.monotonic()))


def wait(root, place, job_id, seconds, calls):
    if type(seconds) not in (int, float) or not 0 <= seconds <= 50:
        raise ValueError("wait must be between 0 and 50 seconds")
    with _LOCK:
        job = _JOBS.get(job_id) if isinstance(job_id, str) else None
        if not job or job.root != root or job.place != place:
            raise Unknown("Unknown Studio job for this workspace. Check status mode=health before retrying.")
    deadline = time.monotonic() + seconds
    if seconds and calls.yield_turn():
        while not job.done.is_set() and not calls.gave_up():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            job.done.wait(min(0.25, remaining))
    return job.snapshot()
