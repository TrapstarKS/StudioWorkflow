"""Headless Play tests through the play_test binary, no Studio needed.

Every run is its own process in its own temp folder. Stores are always local and nothing is saved or published.
A named profile keeps player data between runs; parallel runs on one profile play on a throwaway copy."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .binaries import build_hint, cargo_binary, on_path

REPOSITORY = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
MAX_SECONDS = 300
# Any of these makes a scripted run. It steps faster than real time, so its seconds are game time and the
# wait is bounded by real_seconds instead.
SCRIPTED = (
    "mode", "steps", "watch", "report",
    "until", "speed", "real_seconds",
    "device",
    "players",
)
MAX_SCRIPTED_SECONDS = 3600
# Same default as the binary. Most MCP clients give up on a call after a minute.
REAL_SECONDS = 45
MAX_REAL_SECONDS = 600


def workspace_binary(root):
    # Never search the game files for an executable.
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(Path(root).resolve())))).hexdigest()
    name = "play_test.exe" if os.name == "nt" else "play_test"
    return Path.home() / ".studioworkflow" / "bin" / key / name


def play_binary():
    return cargo_binary("play_test", REPOSITORY, on_path, build_hint(REPOSITORY, "play_test"))


def profile_folder(root, key, profile):
    for label, value in (("place", key), ("profile", profile)):
        if not isinstance(value, str) or not NAME.match(value):
            raise ValueError(f"{label} name must be 1-40 letters, digits, _ or -")
    return Path(root) / ".studio-workflow" / "play-profiles" / key / profile


def studio_folder():
    """The engine measures text with Studio's fonts. It looks under LOCALAPPDATA and Program Files on its own,
    which a host that redirects those folders hides, so pass the registered install along."""
    if os.name != "nt":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\ROBLOX Corporation\Environments\roblox-studio") as key:
            executable = winreg.QueryValueEx(key, "clientExe")[0]
    except (OSError, ImportError):
        return None
    folder = Path(str(executable)).parent
    return folder if (folder / "content" / "fonts").is_dir() else None


def time_limit(request: dict) -> float:
    """Real seconds the binary may take."""
    scripted = any(key in request for key in SCRIPTED)
    most = MAX_SCRIPTED_SECONDS if scripted else MAX_SECONDS
    seconds = float(request.get("seconds", 10))
    if not 0 < seconds <= most:
        raise ValueError(f"seconds must be between 0 and {most}")
    if not scripted:
        # Matches plain_real_cap in tc/src/play.rs, which gives the place as long again (at least a minute)
        # to start and to get through slow frames.
        return seconds + max(seconds, 60) + 120
    real = float(request.get("real_seconds", REAL_SECONDS))
    if not 1 <= real <= MAX_REAL_SECONDS:
        raise ValueError(f"real_seconds must be between 1 and {MAX_REAL_SECONDS}")
    devices = request.get("device")
    runs = len(devices) if isinstance(devices, list) and devices else 1
    return runs * real + 180


class Cancelled(RuntimeError):
    pass


class Job:
    """A Play test on its own thread. The caller can wait a while, come back for the report later or cancel,
    which kills the binary rather than leaving it running unread."""

    def __init__(self, request: dict, finish=None, prepare=None):
        self.request = request
        self.prepare = prepare  # runs on the job's thread first, for slow setup such as a download
        self.finish = finish  # runs on the job's thread before done is set
        self.started = time.monotonic()
        self.ended = None
        self.result = None
        self.error = None
        self.process = None
        self.cancelled = False
        self.lock = threading.Lock()
        self.done = threading.Event()
        threading.Thread(target=self.work, name="play_test", daemon=True).start()

    def work(self):
        try:
            if self.prepare is not None:
                self.prepare(self)
            self.result = play_test(self.request, job=self)
        except Exception as error:
            self.error = error
        finally:
            self.ended = time.monotonic()
            try:
                if self.finish is not None:
                    self.finish(self)
            except Exception as error:
                self.error = self.error or error
            finally:
                self.done.set()

    def wait(self, seconds: float) -> bool:
        return self.done.wait(max(0.0, seconds))

    def elapsed(self) -> float:
        return (self.ended or time.monotonic()) - self.started

    def cancel(self):
        with self.lock:
            self.cancelled = True
            process = self.process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass

    def run(self, command, text, timeout, environment):
        with self.lock:
            if self.cancelled:
                raise Cancelled("play_test was cancelled")
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, text=True, encoding="utf-8", env=environment,
                                            creationflags=NO_WINDOW)
        try:
            output, errors = self.process.communicate(text, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()
            raise
        if self.cancelled:
            raise Cancelled("play_test was cancelled")
        return self.process.returncode, output, errors


def play_test(request: dict, job: Job | None = None) -> dict:
    """Request fields are documented in tc/src/bin/play_test.rs."""
    if not request.get("file"):
        raise ValueError("file is required")
    request = {key: value for key, value in request.items() if value is not None}
    timeout = time_limit(request)
    environment = {key: value for key, value in os.environ.items()
                   if key not in ("KIU_REAL_STORES", "KIU_PLACE_ID", "KIU_UNIVERSE_ID", "KIUSTUDIO_GAPS")}
    environment["KIU_LOCAL_STORES"] = "1"  # the binary forces it too
    if not environment.get("KIUSTUDIO_STUDIO_DIR"):
        folder = studio_folder()
        if folder:
            environment["KIUSTUDIO_STUDIO_DIR"] = str(folder)
    binary = request.pop("_binary", None) or play_binary()
    full = request.get("report") == "full"
    command = [str(binary)]
    if "capture_dir" in request:
        request["report"] = "full"
        timeout = float(request.get("real_seconds", REAL_SECONDS)) + 10
        environment = {k: v for k, v in environment.items()
                       if not k.upper().startswith(("KIU", "ROBLOX", "RBX_", "STUDIOWORKFLOW_", "OPEN_CLOUD"))
                       or k in ("KIU_LOCAL_STORES", "KIUSTUDIO_STUDIO_DIR")}
    with tempfile.TemporaryDirectory(prefix="sw-play-") as scratch:
        environment.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch)
        result = _invoke(job, command, request, timeout, environment)
    if "capture_dir" in request:
        if "visual" not in result:
            raise RuntimeError("play_test did not report visual frames; rebuild the binary")
        folder = Path(request["capture_dir"])
        log = folder / "report.json"
        result["binary"] = str(binary)
        log.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        if not full:
            result = {key: result[key] for key in ("ok", "summary", "failed_step", "stopped", "time", "steps",
                      "visual", "assets_failed", "http_off", "local_scripts", "watch", "kicked") if key in result}
            for step in result.get("steps", []):
                if len(json.dumps(step.get("value"))) > 600:
                    step["value"] = "(see report.json)"
            for key, items in (result.get("local_scripts") or {}).items():
                if isinstance(items, list) and len(items) > 5:
                    result["local_scripts"][key] = [*items[:5], "... see report.json"]
        result["log"] = str(log)
    return result


def _invoke(job, command, request, timeout, environment):
    if job is None:
        completed = subprocess.run(command, input=json.dumps(request), capture_output=True, text=True,
                                   encoding="utf-8", timeout=timeout, env=environment, creationflags=NO_WINDOW)
        code, output, errors = completed.returncode, completed.stdout, completed.stderr
    else:
        code, output, errors = job.run(command, json.dumps(request), timeout, environment)
    try:
        result = json.loads(output) if output.strip() else None
    except ValueError:
        result = None
    if isinstance(result, dict) and "error" in result:
        raise ValueError(result["error"])
    if code != 0 or not isinstance(result, dict):
        raise RuntimeError(f"play_test failed: {(errors or output).strip()[-500:]}")
    if any(key in request for key in SCRIPTED) and "stopped" not in result and "runs" not in result:
        # An older binary plays a plain run and silently ignores the scripted fields.
        raise RuntimeError("play_test is older than this request and ignored its scripted fields; "
                           + build_hint(REPOSITORY, "play_test"))
    if request.get("local_scripts") and "local_scripts" not in result:
        raise RuntimeError("play_test is older than this request and played the place without the local script files; "
                           + build_hint(REPOSITORY, "play_test"))
    return result


def resolve_user_id(user) -> int:
    text = str(user).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    import urllib.request
    request = urllib.request.Request("https://users.roblox.com/v1/usernames/users", method="POST",
                                     data=json.dumps({"usernames": [text], "excludeBannedUsers": False}).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        found = json.load(response).get("data") or []
    if not found:
        raise ValueError(f"No Roblox user named {text!r}")
    return int(found[0]["id"])


def release_session_lock(value):
    """Drop the session lock from a copied save so the game loads it at once instead of waiting for, or stealing,
    the live player's session. Only the local copy changes. Returns (value, library name or None)."""
    if not isinstance(value, dict):
        return value, None
    meta = value.get("MetaData")
    if isinstance(meta, dict) and "Data" in value:  # ProfileStore and ProfileService
        if meta.get("ActiveSession") is None and meta.get("ForceLoadSession") is None:
            return value, None
        meta = {k: v for k, v in meta.items() if k not in ("ActiveSession", "ForceLoadSession")}
        return {**value, "MetaData": meta}, "ProfileStore/ProfileService"
    if "data" in value and value.get("lockId") is not None:  # Lapis
        return {k: v for k, v in value.items() if k != "lockId"}, "Lapis"
    return value, None


def read_real_seed(read_entry, entries, user_id: int) -> tuple[list, list]:
    """read_entry must only read (Open Cloud get) so the player's live session is never touched.
    Returns (seed entries for the binary, report)."""
    seed, report = [], []
    for item in entries:
        if not isinstance(item, dict) or not item.get("store") or not item.get("key"):
            raise ValueError("each seed entry needs store and key (key may contain {user_id})")
        store, scope = str(item["store"]), str(item.get("scope") or "global")
        key = str(item["key"]).replace("{user_id}", str(user_id))
        try:
            entry = read_entry(store, key, scope)
        except Exception as error:  # a missing key just means the player never saved there
            report.append({"store": store, "scope": scope, "key": key, "copied": False, "error": str(error)[:300]})
            continue
        if not isinstance(entry, dict) or "value" not in entry:
            report.append({"store": store, "scope": scope, "key": key, "copied": False, "error": "no value"})
            continue
        users = [int(str(u).rsplit("/", 1)[-1]) for u in entry.get("users") or [] if str(u).rsplit("/", 1)[-1].isdigit()]
        value, unlocked = release_session_lock(entry["value"])
        seed.append({"store": store, "scope": scope, "key": key, "value": value, "user_ids": users,
                     "metadata": entry.get("attributes") or {}})
        report.append({"store": store, "scope": scope, "key": key, "copied": True, "revision": entry.get("revisionId"),
                       "bytes": len(json.dumps(value)), "session_lock_cleared": unlocked or False})
    return seed, report
