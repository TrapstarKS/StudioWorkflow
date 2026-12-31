"""The MCP server's own requests to the sync bridge: which routes it has, the wait for saved files, and the start
of a bridge that stopped."""

from __future__ import annotations

from contextlib import closing, contextmanager, suppress
import http.client
import json
import sqlite3
import subprocess
import threading
import time
from urllib.parse import urlencode

from . import bridge_ports, edit_owner
from .config import read_config


CONNECT_SECONDS = 0.3  # Windows retries a refused loopback connect for about 2 s
REPLY_SECONDS = 5
REPLY_LIMIT = 4 * 1024 * 1024
SEARCH_SECONDS = 20  # the first one after an update opens every file
WAIT_PATHS = 200  # in one request: every bridge takes these
MAX_WAIT_PATHS = 20_000
LATE_PASSES = 2  # over a list of several requests, past the deadline, to see it all at one moment
REST_SECONDS = 2  # how long a wait whose files all arrived goes on to learn about the rest of the place
# One /wait request. It answers as soon as the files settle, so a short one only lets a cancelled call end early.
WAIT_SLICE_SECONDS = 5


def request(workspace, method, path, body=None, *, timeout=REPLY_SECONDS, on_open=None):
    """One JSON answer from the bridge that holds this workspace's lock, or None. The key goes to no other listener."""
    port = workspace.config.get("port")
    if type(port) is not int or not 1024 <= port <= 65535:
        return None
    owner = bridge_ports.health_owner(workspace, port)
    if owner is None:
        return None
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=CONNECT_SECONDS)) as connection:
            connection.auto_open = False
            connection.connect()
            connection.sock.settimeout(timeout)
            key = bridge_ports.health_key(workspace.state)
            if not key or bridge_ports.health_owner(workspace, port) != owner:
                return None
            if on_open is not None:
                on_open(connection.close)
            connection.request(method, path, body=None if body is None else json.dumps(body).encode(),
                               headers={"X-Studio-Workflow-Key": key, "Content-Type": "application/json"})
            with closing(connection.getresponse()) as response:
                text = response.read(REPLY_LIMIT + 1)
                if response.status != 200 or len(text) > REPLY_LIMIT:
                    return None
            answer = json.loads(text)
            return answer if isinstance(answer, dict) else None
    except (OSError, ValueError, RecursionError, AttributeError, http.client.HTTPException):
        return None


def routes(workspace):
    """What this bridge offers beyond 1.6.1, which names no routes. A refused route proves nothing by itself."""
    answer = request(workspace, "GET", "/health?status=0")
    listed = answer.get("routes") if answer else None
    return frozenset(name for name in listed if isinstance(name, str)) if isinstance(listed, list) else frozenset()


def search(workspace, query, place, limit, observed, *, on_open=None):
    """The bridge's answer to a search, or None when this bridge has no /search or did not answer."""
    fields = {"query": query, "limit": limit, **({"place": place} if place else {}), **({"observed": 1} if observed else {})}
    answer = request(workspace, "GET", "/search?" + urlencode(fields), timeout=SEARCH_SECONDS, on_open=on_open)
    return answer if answer is not None and isinstance(answer.get("results"), list) else None


# --- waiting for saved files ---

def _valid(answer, place, paths):
    files = answer.get("files") if isinstance(answer, dict) else None
    return (isinstance(files, list) and answer.get("place") == place and type(answer.get("done")) is bool
            and all(isinstance(item, dict) and isinstance(item.get("state"), str) for item in files)
            and [item.get("path") for item in files] == paths)


# Why nobody can say now whether the whole place is in sync. The first four pass by themselves within seconds.
REST_UNKNOWN = {
    "starting": "the bridge just started and has not listed the files yet",
    "updating": "the list of scripts of the place is still arriving",
    "reading": "many files still have to be read",
    "changed": "a file changed during the comparison",
    "unreadable": "a file cannot be read: verify_sync names the problem",
    "not_observed": "no editor in Edit shows the place now",
    "play": "the place is in Play",
    "not_compared": "no script was compared: verify_sync compares the whole place",
    "not_told": "this bridge does not say: verify_sync does",
}
PASSING = ("starting", "updating", "reading", "changed")


def unknown_rest(why):
    return {"place_in_sync": None, "place_unknown": REST_UNKNOWN[why if why in REST_UNKNOWN else "not_told"]}


def rest_of_place(answer, trusted=True):
    """Whether the whole place is in sync, for the answer of a wait: true, false, or null with the reason."""
    inventory = answer.get("inventory") or {}
    if in_play(answer):
        return unknown_rest("play")
    if "updating" in inventory:
        return unknown_rest("updating")
    if answer.get("state") != "ready":
        return unknown_rest("not_observed")
    if not trusted:
        return unknown_rest("changed" if answer.get("moving") else "not_observed")
    if not all(item.get("confirmed") is True for item in answer["files"]):
        # A path that names no file says nothing about the place.
        return unknown_rest("not_compared") if all(
            item.get("confirmed") is True or item["state"] == "missing" for item in answer["files"]) else {"place_in_sync": False}
    others = answer.get("others")
    if not isinstance(others, dict) or type(others.get("count")) is not int or not isinstance(others.get("files"), list):
        return unknown_rest(others.get("unknown") if isinstance(others, dict) else "not_told")
    if not others["count"]:
        if not inventory:  # an older bridge cannot tell a list of scripts that is still arriving
            return unknown_rest("not_told")
        return {"place_in_sync": True, "done": "Every file of the place is in sync, not only the ones asked for: "
                                               "verify_sync, changes and status have nothing to add about sync."}
    return {"place_in_sync": False, "others": {
        "count": others["count"], "files": others["files"],
        "note": "The files asked for are in the place. These others are not in sync: leave the ones that are not yours."}}


def in_play(readiness):
    """Whether the editor is in Play. Before the first complete inventory the state reads refreshing and only the
    reason says so."""
    return readiness.get("state") == "play" or "playing" in str(readiness.get("reason") or "")


def _together(answers, before):
    """Whether the answers of a whole pass, one for each part of the list, show the place at one moment: the same inventory
    at the same revision, or what every part had read before this pass began."""
    if len(answers) == 1:
        return True
    if len({answer.get("inventory_id") for answer in answers if "inventory_id" in answer}) > 1:
        return False
    listed = {item["path"] for answer in answers for item in answer["files"]}
    if any(row.get("path") in listed for row in (answers[-1].get("others") or {}).get("files") or ()):
        return False  # it changed after its own part was read
    revisions = {(answer.get("inventory") or {}).get("revision") for answer in answers}
    return len(revisions) == 1 and None not in revisions or _read(answers) == before


def _read(answers):
    return [(answer.get("inventory_id"), item["path"], item["state"], item.get("local_sha256"), item.get("studio_sha256"))
            for answer in answers for item in answer["files"]]


def _merged(answers, spent, started):
    """One answer for the whole list. What the last request said about the place is the newest."""
    whole = {**answers[-1], "files": [item for answer in answers for item in answer["files"]],
             "done": all(answer["done"] for answer in answers),
             "elapsed_ms": round((time.monotonic() - started) * 1000)}
    if spent:
        whole["spent_ms"] = spent
    if playing := next((answer for answer in answers if in_play(answer)), None):
        whole.update({key: playing[key] for key in ("state", "reason") if key in playing})
    if len({(answer.get("inventory") or {}).get("revision") for answer in answers}) > 1:
        whole["inventory"] = {key: value for key, value in (whole.get("inventory") or {}).items() if key != "revision"}
    return whole


def wait(workspace, place, paths, *, timeout, grace, pauses, calls, others=True, details=False):
    """The bridge's last answer about these files and whether the editor behind it still holds the place, or None when
    this bridge has no /wait or stopped answering. It writes nothing in the place, so the older way can take over at
    any point. A long list goes in parts, and counts as settled only when all of them were seen settled together."""
    if not 1 <= len(paths) <= MAX_WAIT_PATHS or "wait" not in routes(workspace):
        return None
    parts = [paths[start:start + WAIT_PATHS] for start in range(0, len(paths), WAIT_PATHS)]
    answers, spent, before = [None] * len(parts), {}, None
    started = time.monotonic()
    deadline = started + timeout
    seconds, flush, late, settled = 0, True, 0, None  # the first pass only asks, so that Play is told at once
    every = True
    while True:
        # Later only the first part that is behind, until none is.
        asked = range(len(parts)) if every else [next(i for i, answer in enumerate(answers) if not answer["done"])]
        for index in asked:
            answer = request(workspace, "POST", "/wait", {
                "place": place, "paths": parts[index], "timeout_seconds": seconds if len(asked) == 1 else 0, "flush": flush,
                "others": others and index == len(parts) - 1, **({"details": True} if details else {})},
                timeout=seconds + REPLY_SECONDS, on_open=calls.on_give_up)
            if not _valid(answer, place, parts[index]):
                return None
            answers[index] = answer
            for phase, passed in (answer.get("spent_ms") or {}).items():
                spent[phase] = spent.get(phase, 0) + passed
        flush = False
        now = time.monotonic()
        done = all(answer["done"] for answer in answers)
        every = done or now >= deadline or len(parts) == 1
        if every and len(asked) < len(parts):
            before = _read(answers)
            continue  # each part arrived at its own moment
        together = _together(answers, before)
        before = _read(answers)
        # The editor can hand over between that answer and this line.
        trusted = True
        if any(item.get("confirmed") is True for answer in answers for item in answer["files"]):
            editor = edit_owner.read(workspace, place)
            trusted = editor.ready
            seen = {answer["inventory_id"] for answer in answers if "inventory_id" in answer}
            if seen:
                trusted = trusted and bool(editor.identity) and seen == {editor.identity[-1]}
        final = done and trusted and together
        if final and now - started < grace:
            final = not any(item["state"] == "waiting_for_editor" for answer in answers for item in answer["files"])
        whole = _merged(answers, spent, started)
        if final and others and (whole.get("others") or {}).get("unknown") in PASSING:
            settled = now if settled is None else settled
            final = now - settled >= REST_SECONDS
        if done and not together:
            late += now >= deadline
            if late <= LATE_PASSES and not calls.gave_up() and not in_play(whole):
                time.sleep(min(next(pauses), max(0, deadline - now)))
                continue
            trusted, whole["moving"] = False, True
        if final or in_play(whole) or now >= deadline or calls.gave_up():
            return whole, trusted
        if done:  # /wait would answer the same at once
            time.sleep(min(next(pauses), max(0, deadline - now)))
        seconds = round(min(WAIT_SLICE_SECONDS, max(0, deadline - time.monotonic())), 3)


# --- a bridge that stopped ---

AUTO_START = False  # the MCP server and `call` turn it on, so that a test or a script never starts a bridge by reading
START_SECONDS = 5.0
RUNNING_SECONDS = 2.0  # how long a bridge seen running is not looked at again
FAILED_SECONDS = 30.0
FAILURES = ("supervisor_error", "bridge_bind_failed", "repeated_start_failure")
JUST_STARTED_SECONDS = 10.0  # Studio or the observer calls in again within a few seconds


@contextmanager
def auto_start():
    global AUTO_START
    before, AUTO_START = AUTO_START, True
    try:
        yield
    finally:
        AUTO_START = before


class Watch:
    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0
        self.answer = None
        self.started = None


WATCHES = {}  # workspace root -> Watch
WATCHES_LOCK = threading.Lock()


def _watch(workspace):
    with WATCHES_LOCK:
        return WATCHES.setdefault(str(workspace.root), Watch())


def just_started(workspace):
    started = _watch(workspace).started
    return started is not None and time.monotonic() - started < JUST_STARTED_SECONDS


def held_back(workspace):
    """Why a stopped bridge stays stopped until someone starts it on purpose, or None."""
    state = workspace.state
    if (state / "supervisor.stop").exists():
        return "it is being stopped or updated"
    try:
        with (state / "supervisor.heartbeat").open("rb") as stream:
            record = json.loads(stream.read(4097))
        # A bridge that died leaves its last heartbeat. One that ended in order is held unless it names a failure:
        # the Rust core gives no reason.
        if record.get("state") == "stopped" and record.get("reason") not in FAILURES:
            return "it was stopped on purpose"
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError, RecursionError):
        return "its last state cannot be read"
    if bridge_ports.bind_failure(workspace, since=time.time() - 3600):
        return "another program uses its port"
    if read_config(workspace.root) != workspace.config:
        return "the workspace configuration changed"
    index = state / "index.sqlite3"
    if index.is_file():
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as database:
            if database.execute("SELECT 1 FROM operations WHERE state IN ('delivered','uncertain') LIMIT 1").fetchone():
                return "an edit was sent to Studio and its result is unknown. Check that script and history first"
    return None


def _start(workspace, seconds):
    """("running", "starting" or "stopped", reason). One launcher across processes when the supervisor offers it."""
    from . import installation, supervisor
    elect = getattr(supervisor, "ensure_bridge", None)
    if elect is not None:
        answer = elect(workspace, timeout=seconds, held=held_back)
        state = "running" if answer.get("ok") is True else "starting" if answer.get("state") == "starting" else "stopped"
        return state, str(answer.get("reason") or answer.get("state") or "no answer")
    # A supervisor that runs restarts its own bridge.
    if not installation._supervisor_running(workspace):
        installation._start_direct(workspace)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if installation.bridge_health(workspace, 1) is not None:
            return "running", None
        time.sleep(0.1)
    alive = bridge_ports.bridge_locked(workspace) or installation._supervisor_running(workspace)
    return "starting" if alive else "stopped", f"no answer within {seconds:g} s"


def due(workspace):
    """Whether ensure would look at the bridge again, for a caller that does not wait for it."""
    return AUTO_START and time.monotonic() >= _watch(workspace).until


def ensure(workspace, seconds=START_SECONDS):
    """Starts a bridge that ran here and stopped, once however many calls notice it. None when there is nothing to
    say: it runs, or it never ran in this workspace."""
    if not AUTO_START:
        return None
    from . import mcp_health
    watch = _watch(workspace)
    with watch.lock:
        if time.monotonic() < watch.until:
            if watch.answer and watch.answer["state"] == "stopped":  # an update or a person may have started it since
                with suppress(OSError):
                    if bridge_ports.bridge_locked(workspace):
                        watch.answer, watch.until = None, time.monotonic() + RUNNING_SECONDS
            return watch.answer
        watch.answer = older = None
        try:
            if bridge_ports.bridge_locked(workspace) or not (workspace.state / "bridge.lock").is_file():
                watch.until = time.monotonic() + RUNNING_SECONDS
                return None
            older = mcp_health.older_server(workspace)
            reason = older[0] if older else held_back(workspace)
            state = "stopped"
            if reason is None:
                state, reason = _start(workspace, seconds)
        except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
            state, reason = "stopped", type(error).__name__
        now = time.monotonic()
        if state == "starting":
            watch.started, watch.until = now, now + RUNNING_SECONDS
            watch.answer = {"state": "starting", "note": "The sync bridge had stopped and is starting again. Nothing was "
                                                         "resent. Call again in a few seconds."}
            return watch.answer
        if state == "running":
            watch.started, watch.until = now, now + RUNNING_SECONDS
            versions = mcp_health.newer_server(workspace)
            return {"state": "restarted", "note": "The sync bridge had stopped and was started again. Nothing was resent.",
                    **({"versions": versions} if versions else {})}
        watch.until = now + FAILED_SECONDS
        watch.answer = {"state": "stopped", "reason": reason,
                        "note": "The sync bridge is not running and was not started, so saved files stay local. "
                                + (older[1] if older else "connect starts it.")}
        return watch.answer
