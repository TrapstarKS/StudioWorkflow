"""Headless Play tests through the play_test binary, no Studio needed.

Every run gets a fresh session and temp folder. Guest jobs may share a host process. Stores stay local.
A named profile keeps player data between runs; parallel runs on one profile play on a throwaway copy."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import play_assets, play_inputs, play_pool, play_process, play_recovery, play_video
from .binaries import build_hint, cargo_binary, on_path

REPOSITORY = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
MAX_SECONDS = 300
# The isolated simulation has a 100 s wall clock, plus time to load and return its report.
ISOLATED_TIMEOUT = 100 + 20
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
# DOWNLOAD_SECONDS in tc/src/play.rs.
DOWNLOAD_SECONDS = 90
# To load and close the place, which real_seconds does not count.
LOADING_SECONDS = 90
ASSET_OVERHEAD = 45
ASSET_FIELDS = ("asset_auth", "asset_limit", "reset_failed_assets", *play_assets.OPTIONS)
UPDATE_PLAY = ("Update the binary after approval by calling update with binaries=true and confirm=true "
               "or running studioworkflow update --binaries --confirm.")


def workspace_binary(root):
    # Never search the game files for an executable.
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(Path(root).resolve())))).hexdigest()
    name = "play_test.exe" if os.name == "nt" else "play_test"
    return Path.home() / ".studioworkflow" / "bin" / key / name


def play_binary():
    return cargo_binary("play_test", REPOSITORY, on_path, build_hint(REPOSITORY, "play_test"))


def profile_folder(root, key, profile):
    for label, value in (("place", key), ("profile", profile)):
        if not isinstance(value, str) or not NAME.fullmatch(value):
            raise ValueError(f"{label} name must be 1-40 letters, digits, _ or -")
    return Path(root) / ".studio-workflow" / "play-profiles" / key / profile


def studio_folder():
    """The engine measures text with Studio's fonts. It looks under LOCALAPPDATA and Program Files on its own,
    which a host that redirects those folders hides, so pass the registered install along."""
    if sys.platform == "linux":
        from .linux import studio_fonts
        return studio_fonts()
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


def default_real_seconds(request):
    steps = request.get("steps")
    if not isinstance(steps, list):
        return REAL_SECONDS
    extra = 0
    for step in steps:
        shot = step.get("capture") if isinstance(step, dict) else None
        if isinstance(shot, dict) and shot.get("video") is True:
            return MAX_REAL_SECONDS
        if isinstance(shot, dict):
            wait = shot.get("wait_assets", False)
            if wait is True:
                extra += 30
            elif _number(wait, 0, 30):
                extra += wait
    return min(MAX_REAL_SECONDS, REAL_SECONDS + extra)


def download_seconds(request):
    """What each run may take past its real_seconds while its downloads advance."""
    if "real_seconds" in request:
        return 0
    return min(DOWNLOAD_SECONDS, MAX_REAL_SECONDS - default_real_seconds(request))


def time_limit(request: dict) -> float:
    """Real seconds the binary may take."""
    if "replication" in request:
        limit = request.get("real_seconds", ISOLATED_TIMEOUT)
        if not _number(limit, 1, MAX_REAL_SECONDS):
            raise ValueError(f"real_seconds must be between 1 and {MAX_REAL_SECONDS}")
        return min(limit, ISOLATED_TIMEOUT)
    scripted = request.get("perf", False) is not False or any(key in request for key in SCRIPTED)
    most = MAX_SCRIPTED_SECONDS if scripted else MAX_SECONDS
    seconds = float(request.get("seconds", 10))
    if not 0 < seconds <= most:
        raise ValueError(f"seconds must be between 0 and {most}")
    if not scripted:
        # Matches plain_real_cap in tc/src/play.rs, which gives the place as long again (at least a minute)
        # to start and to get through slow frames.
        return seconds + max(seconds, 60) + 120
    real = float(request.get("real_seconds", default_real_seconds(request)))
    if not 1 <= real <= MAX_REAL_SECONDS:
        raise ValueError(f"real_seconds must be between 1 and {MAX_REAL_SECONDS}")
    devices = request.get("device")
    runs = len(devices) if isinstance(devices, list) and devices else 1
    # Never less than 180 s past the runs, also with a real_seconds of the request.
    return runs * real + max(runs * download_seconds(request) + LOADING_SECONDS, 180)


class Cancelled(RuntimeError):
    pass


def _isolated(request):
    if not isinstance(request, dict):
        raise ValueError("play_test needs a request object")
    if any(isinstance(key, str) and key.startswith("replication_v") for key in request):
        raise ValueError("replication_v1 is internal. Use replication with a local file and steps.")
    return "replication" in request


def _replication_file(file, label="Isolated Play"):
    """Inspect the local path without following a link into a share or a device."""
    from . import replication
    path = Path(file).absolute()
    if not replication.local_file(str(path)):
        raise ValueError(f"{label} requires an unambiguous local place file")
    if os.name == "nt":
        import ctypes
        drive_type = ctypes.WinDLL("kernel32").GetDriveTypeW
        drive_type.argtypes = (ctypes.c_wchar_p,)
        if drive_type(path.anchor) not in (2, 3, 5, 6):
            raise ValueError(f"{label} requires a local drive")
    try:
        root = Path(path.anchor)
        for parent in reversed(path.parents):
            if parent == root:
                continue
            info = os.lstat(parent)
            # macOS exposes its local temporary directories through these system aliases.
            if (sys.platform == "darwin" and str(parent) in ("/var", "/tmp") and stat.S_ISLNK(info.st_mode)
                    and os.readlink(parent) in ("private" + str(parent), "/private" + str(parent))):
                continue
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError(f"{label} cannot use linked directories")
        info = os.lstat(path)
    except OSError:
        raise ValueError(f"{label} could not inspect the local place file") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"{label} needs a regular, unlinked place file")
    return str(path), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


CAPTURE_RUN = re.compile(r"run-[a-z0-9_]{8}")
MAX_CAPTURES = 100
MAX_PIXELS = 4_194_304
REFERENCE_KEYS = {"run", "frame", "tolerance", "max_changed_ratio"}
METRICS = {"changed_pixels", "total_pixels", "changed_ratio", "max_delta_rgba", "bounds"}


def _integer(n, lo, hi):
    return type(n) is int and lo <= n <= hi


def _number(n, lo, hi):
    return type(n) in (int, float) and lo <= n <= hi and math.isfinite(n)


def _vector(value, length, valid):
    return isinstance(value, list) and len(value) == length and all(valid(n) for n in value)


def _reference(value):
    if not isinstance(value, dict) or value.keys() - REFERENCE_KEYS:
        raise ValueError("capture.compare requires an object with run, frame and optional tolerance, max_changed_ratio")
    run, frame = value.get("run"), value.get("frame")
    tolerance, limit = value.get("tolerance", 0), value.get("max_changed_ratio", 0.0)
    if not isinstance(run, str) or not CAPTURE_RUN.fullmatch(run):
        raise ValueError("capture.compare.run must be a visual capture ID (run-[a-z0-9_]{8}), not a path or run_id")
    if not _integer(frame, 1, MAX_CAPTURES):
        raise ValueError("capture.compare.frame must be an integer from 1 to 100")
    if not _integer(tolerance, 0, 255):
        raise ValueError("capture.compare.tolerance must be an integer from 0 to 255")
    if not _number(limit, 0, 1):
        raise ValueError("capture.compare.max_changed_ratio must be a finite number from 0 to 1")
    return {"run": run, "frame": frame, "tolerance": tolerance, "max_changed_ratio": float(limit)}


def _capture_options(shot):
    if shot is True:
        return
    if not isinstance(shot, dict) or shot.keys() - {
            "focus", "from", "at", "padding", "yaw", "pitch", "hud", "region", "element", "scale", "compare",
            "video", "fps", "duration", "preview", "wait_assets"}:
        raise ValueError("capture needs true or an object of known camera options")
    options = {k: v for k, v in shot.items() if v is not None}
    if any(not isinstance(options[k], str) for k in ("focus", "element") if k in options):
        raise ValueError("capture.focus and capture.element must be strings")
    if ("from" in options) != ("at" in options) or ("focus" in options and "from" in options):
        raise ValueError("capture needs focus or both from and at for an explicit camera")
    for k in ("from", "at"):
        if k in options and not _vector(options[k], 3, lambda n: _number(n, -3.4028235e38, 3.4028235e38)):
            raise ValueError(f"capture.{k} needs three finite coordinates")
    if "hud" in options and type(options["hud"]) is not bool:
        raise ValueError("capture.hud must be a boolean")
    if "element" in options and ("region" in options or options.get("hud") is False):
        raise ValueError("capture.element requires HUD and cannot accompany region")
    if "region" in options and not _vector(options["region"], 4, lambda n: _integer(n, 0, 2**32 - 1)):
        raise ValueError("capture.region needs four nonnegative integers")
    if "focus" not in options and options.keys() & {"padding", "yaw", "pitch"}:
        raise ValueError("capture padding, yaw and pitch require focus")
    for k, lo, hi in (("padding", 1, 10), ("yaw", -3.4028235e38, 3.4028235e38), ("pitch", -89, 89), ("scale", .1, 2)):
        if k in options and not _number(options[k], lo, hi):
            raise ValueError(f"capture.{k} must be a finite number between {lo} and {hi}")


def _capture_mode(request):
    if request.get("mode") == "play":
        return "play"
    if request.get("mode") not in (None, "edit"):
        raise ValueError("capture mode must be play or edit")
    edit = (request.get("perf", False) is False and request.get("until") is None and
            not request.get("watch") and not str(request.get("probe") or "").strip())
    for step in request["steps"]:
        shot = step.get("capture")
        if (not isinstance(shot, dict) or shot.get("element") is not None or shot.get("hud") is True
                or (shot.get("focus") is None and shot.get("from") is None)
                or step.get("every") is not None or step.get("optional")):
            edit = False
            break
    if not edit and request.get("mode") == "edit":
        raise ValueError("mode=edit requires focus or from/at captures without gameplay or perf")
    return "edit" if edit else "play"


def _validate_player(value):
    if value is None:
        return
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"-?[0-9]{1,19}", value):
            value = int(value)
        elif re.fullmatch(r"[a-zA-Z0-9_]{1,20}", value) and not value.isdigit():
            return
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise ValueError("user must be a simulated Roblox username or integer UserId")


def asset_options(request):
    if not isinstance(request, dict):
        raise ValueError("play_test needs a request object")
    if "asset_account" not in request:
        return request
    request = request.copy()
    alias = request.pop("asset_account")
    if type(alias) is not str or alias != "studio" or request.get("asset_auth", alias) != alias:
        raise ValueError('asset_account must be "studio" and agree with asset_auth')
    request["asset_auth"] = alias
    return request


def _validate_assets(request):
    play_assets.validate(request)
    if "asset_auth" in request:
        if type(request["asset_auth"]) is not str or request["asset_auth"] != "studio":
            raise ValueError('asset_auth must be "studio" or omitted')
        if (request.get("seed_from_real", False) is not False or request.get("allow_http", False) is not False
                or request.get("seed") not in (None, [])):
            raise ValueError("asset_auth requires local saves without seeds or game HTTP")
    _validate_player(request.get("user"))
    if isinstance(request.get("players"), list):
        for user in request["players"]:
            _validate_player(user)


def _validate_wire(request):
    fields = {"file", "_binary", "seconds", "probe", "probe_target", "allow_http", "limit", "strict_apis",
              "user", "on", *ASSET_FIELDS, "profile_dir", "reset_profile", "seed", "perf", "local_scripts",
              "capture_dir", "local_script_paths", "force", *SCRIPTED}
    if request.keys() - fields:
        raise ValueError("Unsupported play_test request field. Only native Play options are accepted.")
    if "local_script_paths" in request:
        root = request.get("local_scripts")
        if not isinstance(root, str) or not root.strip():
            raise ValueError("Selecting local_scripts requires the place's Files directory")
        play_inputs.script_paths(request["local_script_paths"], Path(root).parent.name)


def capture_plan(request, *, native=False):
    """Map one-based capture step numbers to (repetitions, normalized first reference or None)."""
    request = asset_options(request)
    _validate_assets(request)
    if type(request.get("force", False)) is not bool:
        raise ValueError("force must be a boolean")
    if request.get("mode") == "check":
        if (any(key in request for key in ("asset_auth", "capture_dir", "profile_dir", "profile", "seed",
                                            "replication"))
                or any(request.get(key, False) is not False for key in
                       ("allow_http", "seed_from_real", "reset_profile", "reset_failed_assets", "perf"))):
            raise ValueError("mode=check runs offline without captures, assets, profiles, seeds, HTTP, perf or replication")
        players = request.get("players")
        for user in (request.get("user"), *(players if isinstance(players, list) else ())):
            if user is not None and (not re.fullmatch(r"-?[0-9]{1,19}", str(user).strip()) or int(user) > 0):
                raise ValueError("mode=check uses local players only. Omit user or pass zero or a negative UserId.")
    if not native and type(request.get("local_scripts", False)) is not bool:
        play_inputs.script_paths(request["local_scripts"], request.get("place"))
    if {"preview", "wait_assets"} & request.keys():
        raise ValueError("preview and wait_assets belong inside steps[].capture")
    if {"video", "fps", "duration"} & request.keys():
        raise ValueError("video, fps and duration belong inside steps[].capture")
    if {"compare", "capture", "capture.compare"} & request.keys():
        raise ValueError("Use steps[].capture.compare for visual comparison")
    steps = request.get("steps")
    if steps is None:
        return {}
    if not isinstance(steps, list) or len(steps) > 200:
        raise ValueError("steps must be a list of up to 200 actions")
    plan = {}
    ordinary = 0
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise ValueError(f"step {i} must be an object")
        if step.keys() & {"preview", "wait_assets"}:
            raise ValueError("preview and wait_assets belong inside steps[].capture")
        if step.keys() & {"video", "fps"} or "capture" in step and "duration" in step:
            raise ValueError("video, fps and duration belong inside steps[].capture")
        if "compare" in step or "capture.compare" in step:
            raise ValueError("compare belongs inside capture.compare")
        if "capture" not in step:
            continue
        if request.get("mode") == "check":
            raise ValueError("mode=check cannot capture frames. Remove capture steps or use mode=play.")
        if (step.keys() - {"capture", "times", "every", "timeout", "as", "on", "optional", "expect"}
                or step.get("expect") is not None):
            raise ValueError(f"step {i} needs a single capture action and its modifiers")
        shot = step["capture"]
        _capture_options(shot)
        times, reference = step.get("times", 1), None
        clip = play_video.schedule(step)
        if clip:
            times, _ = clip
        elif isinstance(shot, dict) and "compare" in shot:
            reference = _reference(shot["compare"])
            if step.get("optional", False) is not False:
                raise ValueError("capture.compare cannot be optional")
            if not _integer(times, 1, MAX_CAPTURES) or reference["frame"] + times - 1 > MAX_CAPTURES:
                raise ValueError("capture.compare needs positive integer times and reference frames within 1–100")
            if step.get("on") not in (None, "server", "client") or (
                    step.get("as") is not None and not _integer(step["as"], 1, 1)):
                raise ValueError("capture.compare requires a single player and on=server or client")
            for field, lo, hi in (("every", 0, 600), ("timeout", .1, MAX_SCRIPTED_SECONDS)):
                if step.get(field) is not None and not _number(step[field], lo, hi):
                    raise ValueError(f"capture.compare step {field} must be a number from {lo} to {hi}")
        else:
            # Ordinary actions use the binary's numeric times, truncated to an integer.
            times = 1 if times is None else times
            if not _number(times, 1, 1000):
                raise ValueError("capture times must be between 1 and 1000")
            times = int(times)
        if not clip:
            ordinary += times
        if ordinary > MAX_CAPTURES:
            raise ValueError("at most 100 captures per run")
        plan[i] = times, reference
    video = play_video.plan(steps, plan)
    if video and request.get("mode") not in (None, "play"):
        raise ValueError("Video requires mode=play to advance the simulation")
    if plan and not request.get("file") and request.get("source") not in ("saved", "live"):
        raise ValueError('captures need file, source="saved" or source="live". live plays a copy that the connected '
                         "Team Create observer exports. While Studio has the place, choose the saved version and use "
                         "local_scripts for pending script edits.")
    if plan and (request.get("players") is not None or any(request.get(k) for k in
                 ("allow_http", "profile", "profile_dir", "reset_profile", "seed", "seed_from_real"))):
        raise ValueError("captures require one simulated player without HTTP, profiles or seeds")
    if video or any(reference for _, reference in plan.values()):
        _capture_mode(request)
        device = request.get("device")
        devices = device if isinstance(device, list) else [device]
        if device is not None and (len(devices) != 1 or not isinstance(devices[0], str) or not devices[0].strip()):
            raise ValueError("capture.compare requires a single device" if not video else "video requires a single device")
    return plan


def _require(condition, field):
    if not condition:
        raise RuntimeError(f"play_test returned missing or inconsistent capture.compare data ({field}). "
                           "Update or rebuild the binary.")


def _comparison(shot, expected, play, assets):
    result = shot.get("comparison")
    _require(isinstance(result, dict), "comparison")
    ref = result.get("reference")
    _require(isinstance(ref, dict) and ref.keys() == REFERENCE_KEYS, "reference")
    try:
        actual = _reference(ref)
    except ValueError:
        raise RuntimeError("play_test returned invalid capture.compare reference fields. Rebuild the binary.") from None
    _require(actual == expected and actual["run"] != shot["run"], "reference")
    status = result.get("status")
    if status == "inconclusive":
        reason = result.get("reason")
        _require(isinstance(reason, str) and reason.strip() and not METRICS.intersection(result), "inconclusive")
        return False
    _require(status in ("pass", "fail") and "reason" not in result and METRICS <= result.keys(), "status/metrics")
    _require(assets == 0, "assets_failed")
    _require(not play or actual["frame"] == shot["frame"], "Play frame")
    width, height = shot.get("width"), shot.get("height")
    origin = shot.get("origin")
    _require(_integer(width, 1, 4096) and _integer(height, 1, 4096)
             and _vector(origin, 2, lambda n: _integer(n, 0, 4095))
             and origin[0] + width <= 4096 and origin[1] + height <= 4096, "crop")
    changed, total, ratio = result["changed_pixels"], result["total_pixels"], result["changed_ratio"]
    _require(_integer(total, 1, MAX_PIXELS) and total == width * height and _integer(changed, 0, total),
             "pixel counts")
    measured = changed / total
    _require(_number(ratio, 0, 1) and math.isclose(ratio, measured, rel_tol=1e-15)
             and (status == "pass") == (measured <= expected["max_changed_ratio"]), "changed_ratio")
    delta = result["max_delta_rgba"]
    _require(_vector(delta, 4, lambda n: _integer(n, 0, 255))
             and (max(delta) > expected["tolerance"]) == (changed > 0), "max_delta_rgba")
    bounds = result["bounds"]
    if changed:
        _require(_vector(bounds, 4, lambda n: _integer(n, 0, 4096)), "bounds")
        x, y, w, h = bounds
        _require(origin[0] <= x and x + w <= origin[0] + width and origin[1] <= y
                 and y + h <= origin[1] + height and w * h >= changed, "bounds")
    else:
        _require(bounds is None, "bounds")
    return status == "pass"


def _expected_frames(plan, request, result, play):
    # Play reports cumulative attempts, including optional captures that stopped early.
    steps = result.get("steps", []) if play else []
    _require(isinstance(steps, list) and len(steps) <= len(request["steps"]), "steps")
    if play and result["ok"]:
        _require(len(steps) == len(request["steps"]), "truncated Play steps")
    frames = []
    for index, (times, reference) in plan.items():
        optional_failure = False
        if index <= len(steps):
            entry = steps[index - 1]
            _require(isinstance(entry, dict) and _integer(entry.get("i"), index, index)
                     and entry.get("capture") is True and type(entry.get("ok")) is bool, "capture step")
            _require(_integer(entry.get("frames"), len(frames), len(frames) + times), "step frames")
            _require(_integer(entry.get("times", 1), times, times) and _integer(entry.get("done", times), 0, times),
                     "step count")
            if entry["ok"]:
                _require(entry["frames"] == len(frames) + times and entry.get("done", times) == times, "step repetitions")
            else:
                optional_failure = request["steps"][index - 1].get("optional") is True
                _require(not result["ok"] or optional_failure, "step failed")
                times = entry["frames"] - len(frames)
        for offset in range(times):
            expected = {**reference, "frame": reference["frame"] + offset} if reference else None
            frames.append((index, expected, optional_failure))
    return frames


def _check_comparisons(plan, request, result, folder):
    ok, visual = result.get("ok"), result.get("visual")
    if ok is False and (visual is None or isinstance(visual, dict) and not visual.get("captures")):
        return  # execution stopped before a PNG was produced
    _require(type(ok) is bool and isinstance(visual, dict), "visual")
    mode = _capture_mode(request)
    _require(visual.get("mode") == mode, "mode")
    play = mode == "play"
    shots = visual.get("captures")
    expected = _expected_frames(plan, request, result, play)
    _require(isinstance(shots, list) and _integer(visual.get("frames"), len(shots), len(expected)), "frames")
    count = sum(times for times, reference in plan.values() if reference)
    if ok or any(isinstance(s, dict) and "comparison" in s for s in shots):
        _require(_integer(visual.get("comparisons_requested"), count, count), "comparisons_requested")
    assets = result.get("assets_failed", None if play else 0)
    previous = compared = 0
    produced = set()
    previous_time = 0
    for shot in shots:
        _require(isinstance(shot, dict) and shot.get("run") == folder.name
                 and _integer(shot.get("frame"), previous + 1, visual["frames"]), "candidate run/frame")
        previous = shot["frame"]
        produced.add(previous)
        step, reference, _ = expected[previous - 1]
        _require("game_time" in shot, "game_time")
        if play:
            # Rust compares the entire time sequence with the reference before measuring.
            _require(_number(shot["game_time"], previous_time, 1e308), "game_time")
            previous_time = shot["game_time"]
        else:
            _require(shot["game_time"] is None, "Edit game_time")
        _require(isinstance(shot.get("path"), str) and Path(shot["path"]) == folder / f"frame-{previous:03}.png",
                 "candidate path")
        if reference is None:
            _require("comparison" not in shot and "step" not in shot, "unexpected comparison")
            continue
        _require(_integer(shot.get("step"), step, step), "comparison step")
        _require(isinstance(shot.get("ms"), dict) and _integer(shot["ms"].get("compare"), 0, 2**64 - 1),
                 "comparison timing")
        _require(_integer(assets, 0, 2**64 - 1), "assets_failed")
        passed = _comparison(shot, reference, play, assets)
        _require(passed or not ok, "failed or inconclusive comparison marked successful")
        if "log_incomplete" in result and shot["comparison"]["status"] != "inconclusive":
            # A lost line can hide an asset failure even after the last frame.
            shot["comparison"] = {"status": "inconclusive", "reason": "incomplete_log",
                                  "reference": shot["comparison"]["reference"]}
            if play and step <= len(result.get("steps", [])):
                entry = result["steps"][step - 1]
                if entry["ok"]:
                    entry.update(ok=False, why="visual comparison inconclusive: incomplete_log")
                if entry.get("times", 1) > 1:
                    entry["done"] = 0
        compared += 1
    if ok:
        _require(all(optional or n in produced for n, (_, _, optional) in enumerate(expected, 1)), "missing frame")
        _require(compared == count and visual["frames"] == len(expected) and not result.get("failed_step")
                 and not result.get("steps_skipped"), "missing or skipped comparison")


def _plain(path, *, directory=False):
    info = os.lstat(path)
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not expected or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Unsafe capture path (link, junction or unexpected type): {path.name}")
    return info


def _pin_windows(path, stack):
    # Keep ancestors open without FILE_SHARE_DELETE while using Windows path-based APIs.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_dir = kernel.CreateFileW
    open_dir.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                         wintypes.DWORD, wintypes.HANDLE)
    open_dir.restype = wintypes.HANDLE
    handle = open_dir(str(path), 0, 3, None, 3, 0x02000000 | 0x00200000, None)  # backup semantics, open reparse point
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    stack.callback(kernel.CloseHandle, handle)


def _inspect_assets(folder):
    # Legacy capture assets are never used as engine support. Check only the directory boundary.
    pending = [(folder, 0)]
    remaining = 64
    while pending and remaining:
        parent, depth = pending.pop()
        _plain(parent, directory=True)
        with os.scandir(parent) as entries:
            for entry in entries:
                if not remaining:
                    break
                remaining -= 1
                path = Path(entry.path)
                directory = entry.is_dir(follow_symlinks=False)
                _plain(path, directory=directory)
                if directory and depth == 0:
                    pending.append((path, 1))


_PUBLISH_LOCK = threading.Lock()


class CaptureArea:
    """Host-owned directories. Pin identities across download, render and publication."""

    def __init__(self, captures):
        self.captures = Path(captures).absolute()
        state = self.captures.parent
        self.standard = self.captures.name == "captures" and state.name == ".studio-workflow"
        self.root = state.parent if self.standard else self.captures
        self.saved = self.captures / "saved"
        self.assets = self.captures / "assets"
        self.run = self.source = None
        self.pins = {}
        self._boundary_checked = False

    def _remember(self, path, info):
        if not os.path.samestat(self.pins.setdefault(path, info), info):
            raise ValueError(f"Capture path changed during play_test: {path.name}")

    @contextlib.contextmanager
    def directory(self, folder, *, create=False):
        parts = folder.relative_to(self.root).parts
        if ".." in parts:
            raise ValueError("Invalid capture directory")
        path = self.root
        fd = None
        with contextlib.ExitStack() as stack:
            for part in (None, *parts):
                if part is not None:
                    path = path / part
                    if create and path not in self.pins:
                        with contextlib.suppress(FileExistsError):
                            os.mkdir(path if fd is None else part, 0o700, dir_fd=fd)
                self._remember(path, _plain(path, directory=True))
                if os.name == "nt":
                    _pin_windows(path, stack)
                    info = _plain(path, directory=True)
                else:
                    fd = os.open(path if fd is None else part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                self._remember(path, info)
            yield fd

    def inspect(self, *, saved=False, assets=True):
        paths = [self.root]
        if self.standard:
            paths += [self.captures.parent, self.captures, self.saved]
            if saved:
                paths.append(self.captures.parent / "play")
        paths.append(self.assets)
        if self.run:
            paths.append(self.run)
        for path in paths:
            try:
                self._remember(path, _plain(path, directory=True))
            except FileNotFoundError:
                if path in self.pins or path in (self.root, self.run):
                    raise ValueError(f"Missing capture directory: {path.name}") from None
                continue
            if path == self.assets and not self._boundary_checked:
                _inspect_assets(path)
                self._boundary_checked = True
        if self.source:
            self._remember(self.source.parent, _plain(self.source.parent, directory=True))
            self._remember(self.source, _plain(self.source))
        if self.run:
            try:
                os.lstat(self.run / "report.json")
            except FileNotFoundError:
                return
            raise FileExistsError("Capture report.json already exists")

    def new_run(self):
        with self.directory(self.captures, create=True) as fd:
            name = "run-" + os.urandom(4).hex()
            self.run = self.captures / name
            os.mkdir(self.run if fd is None else name, 0o700, dir_fd=fd)
            self._remember(self.run, _plain(self.run, directory=True))
        return self.run

    def refresh(self, run):
        """A run in use counts as new for play_retention. The report has the date: a deletion moves the folder's."""
        report = self.captures / run / "report.json"
        with contextlib.suppress(OSError, ValueError), self.directory(report.parent):
            _plain(report)
            os.utime(report)

    def cached(self, path):
        with _PUBLISH_LOCK:
            try:
                with self.directory(path.parent):
                    self._remember(path, _plain(path))
            except FileNotFoundError:
                return False
        self.source = path
        return True

    def publish(self, path, data, job, *, expected=None):
        with self.directory(path.parent) as fd:
            name = ".capture-" + os.urandom(16).hex() + ".tmp"
            temp = path.parent / name if fd is None else name
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            stream = os.fdopen(os.open(temp, flags, 0o600, dir_fd=fd), "wb")
            own = os.fstat(stream.fileno())
            try:
                with stream:
                    if isinstance(data, (bytes, bytearray, memoryview)):
                        stream.write(data)
                    else:
                        remaining = expected.st_size if expected is not None else None
                        while remaining is None or remaining > 0:
                            if job:
                                job.raise_if_cancelled()
                            block = data.read(min(remaining, 256 * 1024) if remaining is not None else 256 * 1024)
                            if not block:
                                break
                            stream.write(block)
                            if remaining is not None:
                                remaining -= len(block)
                        if expected is not None:
                            current = os.fstat(data.fileno())
                            if (remaining or not os.path.samestat(expected, current) or current.st_nlink != 1
                                    or current.st_size != expected.st_size or current.st_mtime_ns != expected.st_mtime_ns):
                                raise ValueError("Capture file changed during publication")
                if job:
                    job.raise_if_cancelled()
                with _PUBLISH_LOCK:
                    self.inspect(assets=False)
                    if not os.path.samestat(own, _plain(path.parent / name)):
                        raise ValueError("Temporary capture file changed")
                    if job:
                        job.raise_if_cancelled()
                    if fd is None:
                        os.rename(temp, path)  # Windows never replaces an existing target
                    else:
                        os.link(temp, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                        os.unlink(temp, dir_fd=fd)
            finally:
                with contextlib.suppress(OSError):
                    if os.path.samestat(own, os.stat(temp, dir_fd=fd, follow_symlinks=False)):
                        os.unlink(temp, dir_fd=fd)


def _perf_request(request):
    if "perf" not in request:
        return request
    if request["perf"] is False:
        return {key: value for key, value in request.items() if key != "perf"}
    from . import performance
    options, baseline = performance.normalize(request["perf"])
    if baseline is not None:
        raise ValueError("perf.baseline requires a workspace. Use the play_test MCP tool.")
    if request.get("mode", "play") != "play":
        raise ValueError("perf requires mode=play")
    return {**request, "mode": "play", "perf": options}


class Job:
    """A Play test on its own thread. The caller can wait a while, come back for the report later or cancel,
    which kills the binary rather than leaving it running unread."""

    def __init__(self, request: dict, finish=None, prepare=None, *, before_start=None, captures=None, seed_only=False,
                 workspace=None):
        from . import play_options
        request = dict(asset_options(request))
        self.options = {}
        self.queue_status = {}
        self.admitted = self.launched = None
        self.scenario_source = None
        if not seed_only:
            play_options.validate(request, resolved=True)
            self.options = play_options.options(request)
            for key in self.options:
                del request[key]
            if self.options.get("save_report") or self.options.get("baseline"):
                if workspace is None:
                    raise ValueError("Saving or comparing Play reports requires a workspace")
                self.scenario_source = request.pop("_scenario_source", None)
        self.workspace = workspace
        self.saved_asset_place_id = None
        self.one_use_place = False
        self.seed_only = seed_only
        if seed_only:
            _validate_seed(request)
            self.request = copy.deepcopy(request)
        elif _isolated(request):
            from . import replication
            if prepare is not None or captures is not None:
                raise ValueError("Isolated Play cannot prepare a remote source or use captures")
            # MCP selects the workspace executable after validating the public arguments.
            request = request.copy()
            if "_binary" in request:
                binary = request.pop("_binary")
                if type(binary) is not str or "\0" in binary or not Path(binary).is_absolute():
                    raise ValueError("The workspace play_test executable must have an absolute path")
                self._isolated_binary = binary
            self.request = replication.normalize(request)
            self.request["file"], self._isolated_source = _replication_file(self.request["file"])
        else:
            _validate_wire(request)
            plan = capture_plan(request, native=True)
            needs_folder = not request.get("capture_dir") and (captures is None or prepare is None)
            if needs_folder and any(ref for _, ref in plan.values()):
                raise ValueError("capture.compare requires a host-created capture_dir")
            if needs_folder and play_video.plan(request.get("steps"), plan):
                raise ValueError("capture.video requires a host-created capture_dir")
            self.request = copy.deepcopy(_perf_request(request))
        self.captures = captures
        self.prepare = prepare  # runs on the job's thread first, for slow setup such as a download
        self.finish = finish  # runs on the job's thread before done is set
        self.started = time.monotonic()
        self.ended = None
        self.result = None
        self.error = None
        self.process = None
        self.owns_tree = False
        self.script_snapshot = None
        self._io_ready = threading.Event()
        self.cancelled = False
        self.abandoned = False
        self.lock = threading.Lock()
        self.done = threading.Event()
        if before_start is not None:
            before_start(self)
        threading.Thread(target=self.work, name="play_test", daemon=True).start()

    def raise_if_cancelled(self):
        if self.cancelled:
            raise Cancelled("play_test was cancelled")

    def work(self):
        previous = None
        try:
            with contextlib.ExitStack() as stack:
                self.raise_if_cancelled()
                if self.options.get("baseline"):
                    from . import play_history
                    previous = play_history.load(self.workspace, self.options["baseline"])
                if self.workspace is not None and not self.seed_only:
                    from . import play_queue
                    stack.enter_context(play_queue.reserve(self))
                    self.raise_if_cancelled()
                self.admitted = time.monotonic()
                if self.request.get("local_scripts"):
                    from . import play_pool_scripts
                    self.script_snapshot = stack.enter_context(play_pool_scripts.snapshot(self))
                if self.prepare is not None:
                    self.prepare(self)
                    self.raise_if_cancelled()
                if hasattr(self, "_isolated_source") != ("replication" in self.request):
                    raise ValueError("A Play job cannot switch replication mode")
                self.result = (seed_assets if self.seed_only else play_test)(self.request, job=self)
        except Exception as error:
            self.error = error
        finally:
            try:
                if self.finish is not None:
                    self.finish(self)
                if isinstance(self.result, dict) and not self.seed_only:
                    if "queue_ms" in self.queue_status and ("queue_wait" in self.options or "task" in self.options):
                        self.result["queue_ms"] = self.queue_status["queue_ms"]
                        if "reason" in self.queue_status:
                            self.result["queue_reason"] = self.queue_status["reason"]
                    # Export, download and script checks: time.phases_ms starts after them.
                    if self.launched and (spent := round((self.launched - self.admitted) * 1000)) >= 1000:
                        self.result["prepare_ms"] = spent
                    if not self.cancelled and (self.options.get("save_report") or self.options.get("baseline")):
                        from . import play_baseline, play_history
                        play_baseline.attach(self)
                        try:
                            if previous is not None:
                                self.result["comparison_errors"] = play_baseline.compare(self.result, previous)
                            if self.options.get("save_report"):
                                self.result["report_id"] = play_history.save(self.workspace, self.result)
                        finally:
                            self.result.pop("baseline_data", None)
                if self.request.get("report") == "verdict" and isinstance(self.result, dict):
                    self.result = verdict(self.result)
            except Exception as error:
                self.error = self.error or error
            finally:
                self.prepare = self.finish = self.captures = self.script_snapshot = None
                self.request = {}
                self.ended = time.monotonic()
                self.done.set()

    def wait(self, seconds: float) -> bool:
        return self.done.wait(max(0.0, seconds))

    def elapsed(self) -> float:
        return (self.ended or time.monotonic()) - self.started

    def abandon(self):
        self.abandoned = True
        self.cancel()

    def cancel(self):
        with self.lock:
            # finish publishes the ID under this lock only after committing the reference.
            if isinstance(self.result, dict) and "perf_id" in self.result:
                return
            self.cancelled = True
            self._io_ready.set()
            # The owner stops and reaps a process group without a competing poll().
            process = None if self.owns_tree else self.process
        play_process.kill_child(process)

    def run(self, command, text, timeout, environment):
        key = None
        deadline = None
        studio = list(command[1:]) == ["--asset-auth", "studio"]
        if (len(command) == 1 or studio) and "replication" not in self.request:
            deadline = time.monotonic() + timeout
            # Direct callers can supply a different wire payload.
            wire = getattr(self, "_wire", None)
            request = wire[1] if isinstance(wire, tuple) and wire[0] is text else json.loads(text)
            if getattr(self, "options", {}).get("worker") == "dedicated":
                if request.get("reset_failed_assets") is True and self.workspace:
                    play_pool.close_idle(self.workspace)
            else:
                self.worker_mode = "pooled"
                pooled = play_pool.run(self, command, request, text, deadline, environment)
                if pooled:
                    return pooled
            self.worker_mode = "dedicated"
            if not studio:
                text = _private_guest(request, text)
                key = play_pool._key(self.workspace, command[0], request, environment)
        with play_pool.guest_support(key, environment) as env:
            if deadline is not None:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise subprocess.TimeoutExpired("play_test", 0)
            completed = play_process.run(command, input=text, timeout=timeout, env=env,
                                         creationflags=NO_WINDOW, job=self)
        return completed.returncode, completed.stdout, completed.stderr


def step_repetitions(actions, *, required_only=False):
    """Match Step::parse for ordinary actions. Compared captures have stricter input checks."""
    counts = []
    for action in actions:
        clip = play_video.schedule(action)
        if clip:
            counts.append(clip[0])
            continue
        count = action["times"] if action.get("times") is not None else 1
        if not _number(count, 1, 1000):
            raise ValueError("step times must be between 1 and 1000")
        counts.append(None if required_only and action.get("optional") is True else int(count))
    return tuple(counts)


def step_issue(report, repetitions, *, reference=False):
    """A skipped position (None) is optional for Play. References require every action."""
    steps = report.get("steps", [])
    if not isinstance(steps, list) or len(steps) > len(repetitions):
        return "step count changed"
    if any(repetitions[len(steps):]):  # A missing suffix includes a required action.
        return "step count changed"
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not _integer(step.get("i"), index, index):
            return "step missing or out of order"
        count = repetitions[index - 1]
        if count is None:
            continue
        if reference and step.get("errors"):
            return "script errors during step"
        if step.get("ok") is not True:
            return "optional step failed" if step.get("optional") is True else "step failed"
        # A completed repetition group omits done, and a single action also omits times.
        if not _integer(step.get("times", 1), count, count) or not _integer(step.get("done", count), count, count):
            return "step repetitions incomplete"
    return None


def _incomplete_work(report, requested, *, aggregate=False):
    if "log_incomplete" in report:
        return "incomplete_log"
    if report.get("failed_step") or report.get("steps_skipped"):
        return "incomplete_steps"
    steps = report.get("steps")
    stopped = report.get("stopped")
    # Older binaries counted the last action even when its settling interval hit the cap.
    if (requested or steps) and isinstance(stopped, str) and re.fullmatch(r"time cap(?: \([^)]* s\))?", stopped):
        return "time_cap"
    if not aggregate and any(requested) and step_issue(report, requested):
        return "incomplete_steps"
    return None


def probe_complete(probe):
    return (isinstance(probe, dict) and probe.get("finished") is True
            and "value" in probe and "error" not in probe)


def _api_pass(report, *, aggregate=False, probe_required=False):
    # Only check the verdict inputs from inspect/aggregate, never the display sample.
    diagnostics = report.get("api_diagnostics")
    if (not isinstance(diagnostics, dict) or diagnostics.get("status") != "pass"
            or diagnostics.get("coverage") != "partial" or "reason" in diagnostics
            or report.get("ok") is not True or report.get("kicked") or report.get("cancelled") or "error" in report):
        return False
    if aggregate:
        counts = ("failed_runs", "inconclusive_runs")
    else:
        if ("runs" in report or diagnostics.get("complete") is not True
                or not _integer(diagnostics.get("fired_names"), 0, 2**64 - 1)):
            return False
        if (probe_required or "probe" in report) and not probe_complete(report.get("probe")):
            return False
        counts = ("failures", "uncertain", "invalid_rows")
    return all(_integer(diagnostics.get(key), 0, 0) for key in counts)


def enforce_play_status(result, request, *, edit=False):
    """Reconcile the root and each device before publishing or saving a reference."""
    strict = request.get("strict_apis") is True
    probe = request.get("probe")
    probe_required = isinstance(probe, str) and bool(probe.strip())

    def fail(report, reason, affected=0, failed=0):
        report["ok"] = False
        report.pop("perf_id", None)
        report.pop("perf_comparison", None)
        diagnostics = report.get("api_diagnostics")
        if not isinstance(diagnostics, dict):
            diagnostics = {}
        status = diagnostics.get("status")
        if status in ("fail", "inconclusive") or (not strict and status != "pass"):
            return
        diagnostics = report["api_diagnostics"] = dict(diagnostics, status="inconclusive")
        diagnostics.setdefault("reason", reason)
        if "complete" in diagnostics:
            diagnostics["complete"] = False
        if reason == "edit_without_play":
            diagnostics["coverage"] = "unavailable"
        if affected and "inconclusive_runs" in diagnostics:
            diagnostics["inconclusive_runs"] = affected - failed
            if failed:
                diagnostics["failed_runs"] = failed

    requested = () if edit else step_repetitions(request.get("steps") or [], required_only=True)
    required = strict or any(requested)
    runs = result.get("runs")
    aggregate = isinstance(runs, list)
    reasons = {_incomplete_work(result, requested, aggregate=aggregate)}
    if strict:
        if edit:
            reasons.add("edit_without_play")
        elif not _api_pass(result, aggregate=aggregate, probe_required=probe_required):
            reasons.add("invalid_api_diagnostics")
    affected = failed = 0
    if required:
        device = request.get("device")
        expected = len(device) if isinstance(device, list) else 1
        # The binary returns one run directly and only wraps multiple devices in runs.
        if expected == 1:
            complete = "runs" not in result
        else:
            complete = aggregate and 2 <= len(runs) == expected
        if not complete or (not strict and type(result.get("ok")) is not bool):
            reasons.add("incomplete_run")
    if aggregate:
        for run in runs:
            if not isinstance(run, dict):
                if required:
                    reasons.add("incomplete_run")
                    affected += 1
                continue
            reason = _incomplete_work(run, requested)
            if strict and not _api_pass(run, probe_required=probe_required):
                reason = reason or "invalid_api_diagnostics"
            missing_verdict = required and type(run.get("ok")) is not bool
            if not reason and (missing_verdict or (run.get("ok") is False and result.get("ok") is True)):
                reason = "incomplete_run"
            if reason:
                fail(run, reason)
                if strict and run["api_diagnostics"]["status"] == "fail":
                    failed += 1
                reasons.add(reason)
                affected += 1
    for code, message in (("incomplete_log", "incomplete log"),
                          ("time_cap", "time cap reached during steps"),
                          ("incomplete_steps", "run failed or incomplete"),
                          ("incomplete_run", "run failed or incomplete"),
                          ("edit_without_play", "Edit has no Play API coverage"),
                          ("invalid_api_diagnostics", "strict API diagnostics did not pass")):
        if code in reasons:
            fail(result, code, affected, failed)
            return message
    return None


def _play_isolated(request, job):
    from . import replication
    logical = replication.normalize(request)
    if job is not None:
        job.raise_if_cancelled()
    logical["file"], source = _replication_file(logical["file"])
    if source != getattr(job, "_isolated_source", source):
        raise ValueError("The isolated place file changed before launch")
    payload = replication.envelope(logical)
    binary = getattr(job, "_isolated_binary", None) or play_binary()
    environment = {k: v for k, v in os.environ.items()
                   if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}}
    with tempfile.TemporaryDirectory(prefix="sw-play-") as scratch:
        environment.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch, HOME=scratch, USERPROFILE=scratch,
                           APPDATA=scratch, LOCALAPPDATA=scratch, KIU_LOCAL_STORES="1", RAYON_NUM_THREADS="1")
        result = _invoke(job, [str(binary)], payload, time_limit(logical), environment)
        if job is not None:
            job.raise_if_cancelled()
        replication.require_report(logical, result)
        result.pop("perf_id", None)
        result.pop("perf_comparison", None)
        if result.get("ok") is True and _replication_file(logical["file"])[1] != source:
            raise ValueError("The isolated place file changed during Play")
        return result


def _environment(scratch, studio_auth):
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "PROGRAMFILES", "PROGRAMFILES(X86)",
               "PROGRAMDATA", "KIUSTUDIO_STUDIO_DIR"}
    home = {"HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"}
    if studio_auth:
        allowed.update(home)
    environment = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    if not environment.get("KIUSTUDIO_STUDIO_DIR"):
        folder = studio_folder()
        if folder:
            environment["KIUSTUDIO_STUDIO_DIR"] = str(folder)
    if not studio_auth:
        environment.update(dict.fromkeys(home, scratch))
    # Limit Rayon users only. This is not a global cap on engine or terrain threads.
    environment.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch, KIU_LOCAL_STORES="1", RAYON_NUM_THREADS="1")
    return environment


def _check_asset_binary(binary, scratch, job, timeout, *, seed=False):
    # 1.2 ignores flags and would execute scripts or persist the Studio identity.
    command, payload = [binary], '{"asset_auth":null}'
    expected = "asset_auth must be studio or omitted"
    if seed:
        command += ["--seed-assets", "--asset-auth", "studio"]
        payload = '{"steps":[]}'
        expected = "seed_assets requires only file and asset_auth studio"
    probe = play_process.run(command, input=payload, timeout=min(5, timeout),
                             env=_environment(scratch, False), creationflags=NO_WINDOW, job=job)
    if job is not None:
        with job.lock:
            job.raise_if_cancelled()
            job._io_ready.clear()
    try:
        result = json.loads(probe.stdout)
    except (ValueError, RecursionError):
        result = None
    if probe.returncode != 1 or not isinstance(result, dict) or result.get("error") != expected:
        if seed:
            raise RuntimeError("Cannot confirm --seed-assets support. No file was sent. " + UPDATE_PLAY)
        raise RuntimeError("Cannot confirm asset_auth support before opening a profile. " + UPDATE_PLAY)


def _validate_seed(request):
    if request.keys() - {"file", "_binary", "ids", *ASSET_FIELDS} or request.get("asset_auth") != "studio":
        raise ValueError('seed_assets needs only a local file and explicit asset_auth="studio"')
    play_assets.validate(request, seed=True)
    if not isinstance(request.get("file"), str) or not request["file"]:
        raise ValueError("seed_assets requires a local file")


def seed_assets(request, job=None):
    request = asset_options(request)
    _validate_seed(request)
    file, _ = _replication_file(request["file"], "seed_assets")
    binary = str(request.get("_binary") or play_binary())
    command = [binary, "--seed-assets", "--asset-auth", "studio"]
    with tempfile.TemporaryDirectory(prefix="sw-seed-") as scratch, play_inputs.saved_copy(Path(file), job):
        _check_asset_binary(binary, scratch, job, 5, seed=True)
        payload = {k: v for k, v in request.items() if k != "_binary"}
        payload["file"] = file
        play_assets.wire(payload, job)
        timeout = request.get("asset_timeout", play_assets.DEFAULT_TIMEOUT) + ASSET_OVERHEAD
        result = _invoke(job, command, payload, timeout, _environment(scratch, True))
    _asset_reset(request, result)
    access = _asset_access(result, seed=True, request=request)
    if (result.get("seed_assets") is not True or "player" in result
            or result["ok"] is not access["complete"]):
        raise RuntimeError("play_test did not confirm seed_assets without Play. " + UPDATE_PLAY)
    play_assets.collect(result, job)
    fields = ("ok", "seed_assets", "asset_auth", "asset_access", "asset_note", "asset_failure_run", "asset_report",
              "asset_failure_count", "asset_retry_count", "asset_failures_truncated", "asset_scope", "asset_failures_reset")
    return {k: result[k] for k in fields if k in result}


def _asset_reset(request, result):
    if request.get("reset_failed_assets") is True:
        # Studio reauthorizes every request and never removes public cache entries.
        maximum = 0 if request.get("asset_auth") == "studio" else 2**64 - 1
        if not _integer(result.get("asset_failures_reset"), 0, maximum):
            raise RuntimeError("play_test did not confirm reset_failed_assets. " + UPDATE_PLAY)
    elif "asset_failures_reset" in result:
        raise RuntimeError("Unexpected asset_failures_reset. " + UPDATE_PLAY)


def _asset_access(result, *, seed=False, limit=play_assets.MAX_ASSETS, request=None):
    request = request or {}
    limit = request.get("asset_limit", limit)
    budget = request.get("asset_bytes", play_assets.DEFAULT_BYTES)
    access = result.get("asset_access")
    invalid = "play_test did not confirm asset_auth or report valid asset_access. " + UPDATE_PLAY
    counts = {"authorized", "cache_hits", "downloaded"}
    base = {"scope", "bytes", *counts}
    if (type(result.get("ok")) is not bool or result.get("asset_auth") != "studio"
            or not isinstance(access, dict) or access.get("scope") != request.get("asset_scope", "saved_static")
            or not all(_integer(access.get(k), 0, limit) for k in counts)
            or access["cache_hits"] + access["downloaded"] != access["authorized"]
            or not _integer(access.get("bytes"), 0, budget)):
        raise RuntimeError(invalid)
    result.pop("asset_note", None)
    if "asset_report" not in result and request.keys() & set(play_assets.OPTIONS):
        raise RuntimeError("play_test did not confirm asset_report for the requested options. " + UPDATE_PLAY)
    if not seed and access.keys() == base and not result.keys() & {"asset_scope", "asset_report"}:
        return access
    reasons = access.get("reasons")
    if (access.keys() != base | {"total", "failed", "complete", "reasons", "truncated"}
            or not _integer(access.get("total"), 0, limit) or not _integer(access.get("failed"), 0, limit)
            or access["total"] != access["authorized"] + access["failed"]
            or access.get("complete") is not (access["failed"] == 0)
            or not isinstance(reasons, dict)
            or reasons.keys() - play_assets.ACCESS_REASONS):
        raise RuntimeError(invalid)
    failed = 0
    truncated = False
    for detail in reasons.values():
        if (not isinstance(detail, dict) or detail.keys() != {"samples", "count", "truncated"}
                or not _integer(detail["count"], 1, limit) or not isinstance(detail["samples"], list)
                or len(detail["samples"]) != min(8, detail["count"])
                or detail["truncated"] is not (detail["count"] > 8)):
            raise RuntimeError(invalid)
        failed += detail["count"]
        truncated |= detail["truncated"]
        for item in detail["samples"]:
            if (not isinstance(item, dict) or item.keys() - {"id", "related_id", "kind", "stage"}
                    or not play_assets.positive_id(item.get("id"))
                    or not play_assets.positive_id(item.get("related_id", 1))
                    or item.get("kind") not in play_assets.KINDS
                    or item.get("stage") not in ("permission", "cdn", "content", "scope", "budget", "cache")):
                raise RuntimeError(invalid)
    if failed != access["failed"] or access["truncated"] is not truncated:
        raise RuntimeError(invalid)
    if "asset_scope" in result:
        scope = result["asset_scope"]
        counts = {"static", "asked", "time_limit", "byte_limit"}
        limits = {k: reasons.get(k, {}).get("count", 0) for k in ("time_limit", "byte_limit")}
        if not isinstance(scope, dict):
            raise RuntimeError("Invalid asset_scope from play_test. " + UPDATE_PLAY)
        runtime = scope.get("runtime", 0)
        if (scope.keys() - {"runtime", "limited"} != counts | {"mode", "outside"}
                or type(scope.get("limited", False)) is not bool
                or scope.get("limited") and (seed or scope.get("static") != limit)
                or not _integer(runtime, 0, 0 if seed or request.get("asset_rest") == "skip" else limit)
                or scope["mode"] != ("batch" if seed else "on_demand")
                or not all(_integer(scope[k], 0, limit) for k in counts)
                or not _integer(scope["outside"], 0, play_assets.MAX_ASSETS)
                or not access["total"] == scope["asked"] <= scope["static"] + runtime <= limit
                or any(scope[k] < limits[k] for k in limits)
                or sum(scope[k] - limits[k] for k in limits) > reasons.get("network", {}).get("count", 0)):
            raise RuntimeError("Invalid asset_scope from play_test. " + UPDATE_PLAY)
    if "asset_report" in result:
        play_assets.validate_report(result, budget)
        scope = result.get("asset_scope")
        maximum = scope["static"] + scope.get("runtime", 0) if scope else limit
        if result["asset_report"].get("pending", 0) > (0 if seed else maximum - access["total"]):
            raise RuntimeError(invalid)
        if seed and result["asset_report"].get("cache") == "off":
            raise RuntimeError("seed_assets did not confirm an active cache. " + UPDATE_PLAY)
    if failed:
        denied = reasons.get("http_403", {}).get("count", 0)
        result["asset_note"] = (f'WARNING: {failed} of {access["total"]} assets unavailable. '
                                + (f'{denied} returned HTTP 403. Check Studio account permissions. ' if denied else '')
                                + "See asset_access.reasons for sample IDs. Rendering may be incomplete.")
    scope = result.get("asset_scope", {})
    if scope.get("limited"):
        result["asset_note"] = (result.get("asset_note", "") +
                                " asset_limit reached. Selected paths and UI took priority.").strip()
    for key in ("byte_limit", "time_limit", "outside", "not_selected", "timeout", "pending"):
        count = scope.get(key) or reasons.get(key, {}).get("count")
        if key == "not_selected":
            count = count or result.get("asset_report", {}).get("by_tier", {}).get("skipped")
        if count:
            result["asset_note"] = (result.get("asset_note", "") + f" {key}: {count}.").strip()
    return access


PLAIN_MATERIALS = ("Materials show their plain color: Roblox serves their textures only to a signed-in account. "
                   'Use asset_auth="studio" to see them. This does not fail the run.')


def _asset_report(request, result):
    _asset_reset(request, result)
    authorized = request.get("asset_auth") == "studio"
    if not authorized and result.keys() & {"asset_scope", "asset_report", "asset_auth", "asset_access"}:
        raise RuntimeError("Unexpected asset_scope without Studio authorization. " + UPDATE_PLAY)
    player = result.get("player")
    user = request.get("user")
    if user is None and isinstance(request.get("players"), list) and request["players"]:
        user = request["players"][0]
    if authorized:
        _asset_access(result, request=request)
        if user is None:
            known_id = isinstance(player, dict) and type(player.get("user_id")) is int
            guest = known_id and player.get("from") == "default" and player["user_id"] == -1
            saved = request.get("profile_dir") and known_id and player.get("from") == "profile"
            if not guest and not saved:
                raise RuntimeError("play_test did not confirm a guest or local profile player. " + UPDATE_PLAY)
    if user is not None and (authorized or request.get("capture_dir") and (result.get("ok") is True or player is not None)):
        user = str(user).strip()
        valid = (isinstance(player, dict) and player.get("from") == "user"
                 and type(player.get("user_id")) is int)
        if user.lstrip("-").isdigit():
            valid = valid and player["user_id"] == int(user)
        else:
            valid = valid and isinstance(player.get("name"), str) and player["name"].casefold() == user.casefold()
        if not valid:
            raise RuntimeError("play_test did not confirm the simulated user. " + UPDATE_PLAY)
    reports = [result]
    if isinstance(result.get("runs"), list):
        reports.extend(run for run in result["runs"] if isinstance(run, dict))
    for report in reports:
        probe = report.get("probe")
        if isinstance(probe, dict):
            why = str(probe.get("error") or probe.get("why") or "")
            if "PluginOrOpenCloud" in why:
                report["probe_note"] = ("Script.Source requires PluginOrOpenCloud. Play probes cannot read it. "
                                        "Use the workspace's script files or rbxl_query export on an authorized local copy.")
        visual = report.get("visual")
        no_id = play_assets.failures_without_id(report)
        play_assets.capture_details(report, visual, request)
        shots = visual.get("captures") if isinstance(visual, dict) else None
        incomplete = isinstance(shots, list) and any(
            any(shot.get(k) for k in ("assets_pending", "ui_pending", "fonts_pending", "sky_missing"))
            or (isinstance(shot.get("missing"), dict)
                and any(value for key, value in shot["missing"].items() if key != "plain_materials"))
            for shot in shots if isinstance(shot, dict))
        plain = isinstance(shots, list) and any(
            isinstance(shot, dict) and isinstance(shot.get("missing"), dict) and shot["missing"].get("plain_materials")
            for shot in shots)
        partial = authorized and result["asset_access"].get("complete") is False
        if isinstance(visual, dict) and (partial or visual.get("render_incomplete") or report.get("render_incomplete")):
            report.update(ok=False, render_incomplete=True)
            result.update(ok=False, render_incomplete=True)
        if (incomplete or report.get("assets_failed") or report.get("render_incomplete")) and not report.get("asset_note"):
            hint = ("Check asset_access for the Studio account's asset request results." if authorized else
                    'For restricted assets use asset_auth="studio" with an authorized Studio account.')
            count = report.get("assets_failed")
            counted = _integer(count, 1, 2**64 - 1)
            heading = f"{count} asset load failures. " if counted else ""
            # One asset can be asked for again in every frame.
            rows = report.get("asset_failures")
            if (counted and not no_id and isinstance(rows, list) and 0 < len(rows) < count
                    and report.get("asset_failures_truncated") is False):
                heading = f"{len(rows)} assets failed to load in {count} tries. "
            if no_id and counted:
                alone = no_id >= count
                hint = (("None of them names an asset ID" if alone else f"At least {no_id} of them name no asset ID")
                        + ", so account access does not change them. See assets_failed_no_id for each address and instance."
                        + ("" if alone else " " + hint))
            report["asset_note"] = (f"WARNING: {heading}Some content failed to load or was pending. Missing content alone does not "
                                    "confirm a permissions issue. " + hint)
        if plain and not authorized:
            report["asset_note"] = f'{report.get("asset_note", "")} {PLAIN_MATERIALS}'.strip()
    play_assets.add_summary(result, capture="capture_dir" in request)


def _short_visual(visual, folder):
    shots = visual.get("captures") if isinstance(visual, dict) else None
    if not isinstance(shots, list) or len(shots) <= 8 and len(json.dumps(shots)) < 16000:
        return visual
    issues = {}
    comparisons = {}
    for shot in shots:
        if not isinstance(shot, dict):
            continue
        missing = shot.get("missing")
        missing = missing if isinstance(missing, dict) else {}
        for key in ("meshes", "textures", "pending", "loading", "saved_assets",
                    "assets_pending", "ui_pending", "fonts_pending", "sky_missing", "missing_ui"):
            value = missing.get(key, shot.get(key))
            if value:
                item = issues.setdefault(key, {"frames": 0, "samples": []})
                item["frames"] += 1
                if isinstance(value, list):
                    for entry in value[:8]:
                        if (type(entry) in (int, str) and re.fullmatch(r"(?:rbxassetid://)?[0-9]{1,20}", str(entry))
                                and len(item["samples"]) < 8 and entry not in item["samples"]):
                            item["samples"].append(entry)
                elif type(value) is int:
                    item["peak"] = max(item.get("peak", 0), value)
        comparison = shot.get("comparison")
        if isinstance(comparison, dict) and comparison.get("status") in ("pass", "fail", "inconclusive"):
            key = comparison["status"]
            comparisons[key] = comparisons.get(key, 0) + 1
    fields = ("run", "frame", "game_time", "path", "width", "height", "simulation_tick", "video_index", "video_step",
              "waited_ms", "wait_timed_out", "viewport_frames", "viewport_frames_not_rendered")
    sample = []
    for shot in (shots[:1] + shots[-1:] if len(shots) > 1 else shots):
        if not isinstance(shot, dict):
            continue
        item = {k: shot[k] for k in fields if k in shot}
        if "missing_visible" in shot:
            item["missing_visible"] = shot["missing_visible"][:3]
            omitted = shot.get("missing_visible_omitted", 0) + max(0, len(shot["missing_visible"]) - 3)
            if omitted:
                item["missing_visible_omitted"] = omitted
        if "missing_ui" in shot:
            item["missing_ui"] = shot["missing_ui"][:3]
            omitted = shot.get("missing_ui_omitted", 0) + max(0, len(shot["missing_ui"]) - 3)
            if omitted:
                item["missing_ui_omitted"] = omitted
        sample.append(item)
    return dict(visual, captures=sample, captures_omitted=max(0, len(shots) - len(sample)), missing=issues,
                comparison_counts=comparisons, directory=str(folder), png_pattern="frame-%03d.png")


def compact_details(report, limit=1500):
    """Keep the same capture and baseline evidence in verdicts and paged previews."""
    def fits(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) <= limit

    result = {}
    for key in ("quality", "comparison_errors", "sheet"):
        detail = report.get(key)
        if not isinstance(detail, dict):
            continue
        if fits(detail):
            result[key] = detail
            continue
        if key == "quality":
            from . import play_quality
            brief = play_quality.compact(detail)
            if not fits(brief):
                brief = {"status": detail.get("status", "unknown"), "truncated": True}
        else:
            fields = ("ok", "format", "frames", "columns", "omitted") if key == "sheet" else ("status",)
            brief = {k: detail[k] for k in fields if k in detail}
            brief["truncated"] = True
            if key == "comparison_errors":
                for group in ("errors", "assets"):
                    counts = detail.get(group)
                    if isinstance(counts, dict):
                        brief[group] = {k: counts[k] for k in ("new", "worsened", "recurring", "resolved")
                                        if type(counts.get(k)) is int}
            for field in ("path", "error", "reason"):
                value = detail.get(field)
                if isinstance(value, str):
                    value = value if field == "path" else value[:240].partition("\n")[0]
                    if fits({**brief, field: value}):
                        brief[field] = value
        if fits(brief):
            result[key] = brief
    return result


def near_memory_limit(report):
    """A worker on Windows ends at 3072 MB. Below two thirds of that the number says nothing."""
    return type(report.get("memory_mb")) is int and report["memory_mb"] >= 2048


def verdict(report):
    """Compact only after publication, validation, redaction and performance accounting."""
    result = {"ok": report.get("ok") is True}
    for key in ("mode", "failed_step", "steps_ok", "partial", "timed_out", "crashed", "last_step", "render_incomplete",
                "assets_failed", "asset_failure_count", "asset_failure_run", "asset_retry_count", "reused",
                "place_cache_hit", "worker_retired", "worker_fallback", "perf_id", "log", "cancelled", "captures_removed"):
        if report.get(key) is not None:
            result[key] = report[key]
    for key in ("queue_ms", "prepare_ms", "worker_peak_bytes", "elapsed_ms", "timeout_ms", "exit_code"):
        if type(report.get(key)) in (int, float):
            result[key] = report[key]
    if near_memory_limit(report) or "failure_kind" in report and "memory_mb" in report:
        result["memory_mb"] = report["memory_mb"]
    scripts = report.get("local_scripts")
    if isinstance(scripts, dict) and isinstance(skipped := scripts.get("skipped"), list) and skipped:
        result["scripts_skipped"] = [str(row)[:160] for row in skipped[:3]]
        if len(skipped) > 3:
            result["scripts_skipped"].append(f"+{len(skipped) - 3} more")
    # MCP adds hints after compaction. A Studio request must not receive guest advice.
    if report.get("asset_auth") == "studio":
        result["asset_auth"] = "studio"
    if report.get("asset_failures_truncated") is True:
        result["asset_failures_truncated"] = True
    timing = report.get("time")
    if isinstance(timing, dict) and isinstance(timing.get("phases_ms"), dict):
        phases = timing["phases_ms"]
        names = ("load", "engine", "warmup", "scenario", "finish")
        if all(_integer(phases.get(key), 0, 2**64 - 1) for key in names):
            result["time"] = {"phases_ms": {key: phases[key] for key in names}}
    if isinstance(report.get("place_source"), dict) and "not_latest" in report["place_source"]:
        result["place_source"] = report["place_source"]
    result.update(compact_details(report))
    for key in ("summary", "asset_summary", "error", "profile_note", "worker_mode", "report_id", "stop_reason", "queue_reason",
                "failure_kind",
                "os_diagnostic", "exit_code_hex"):
        if isinstance(report.get(key), str):
            result[key] = report[key][:240].partition("\n")[0]
    for key in ("api_diagnostics", "perf_comparison"):
        item = report.get(key)
        if isinstance(item, dict):
            result[key] = {k: item[k] for k in ("status", "reason") if k in item}
    runs = report.get("runs")
    errors, total = [], 0
    for run in (runs if isinstance(runs, list) else [report]):
        if not isinstance(run, dict):
            result["ok"] = False
            continue
        if run.get("ok") is not True:
            result["ok"] = False
            if run.get("device"):
                result.setdefault("failed_device", run["device"])
        if run.get("failed_step"):
            result.setdefault("failed_step", run["failed_step"])
        if run.get("log_incomplete"):
            result["log_incomplete"] = True
        problems = run.get("problems")
        problems = problems if isinstance(problems, dict) else {}
        rows = run.get("errors", problems.get("groups"))
        count = problems.get("errors", run.get("error_count"))
        if type(count) is int:
            total += count
        for entry in (rows if isinstance(rows, list) else ()):
            if type(count) is int and len(errors) >= 3:
                break
            if not isinstance(entry, dict) or entry.get("level", "error") != "error":
                continue
            if type(count) is not int:
                total += entry["count"] if type(entry.get("count")) is int else 1
            if len(errors) < 3:
                item = {k: entry[k] for k in ("count", "line") if k in entry}
                for k in ("script", "message"):
                    if isinstance(entry.get(k), str):
                        item[k] = entry[k][:160].partition("\n")[0]
                errors.append(item)
        probe = run.get("probe")
        if isinstance(probe, dict):
            if not probe_complete(probe):
                result["probe_failed"] = True
            elif len(json.dumps(probe["value"], ensure_ascii=False)) <= 160:
                result.setdefault("probe", probe)
            else:
                result["probe_omitted"] = True
        steps = run.get("steps")
        for step in (steps if isinstance(steps, list) else ()):
            if isinstance(step, dict) and step.get("ok") is False and not step.get("optional"):
                if isinstance(step.get("why"), str):
                    result.setdefault("reason", step["why"][:200].partition("\n")[0])
                break
    result["error_count"] = total
    if errors:
        result["errors"] = errors
    visual = report.get("visual")
    if isinstance(visual, dict):
        shots = visual.get("captures")
        if isinstance(shots, list):
            result["frames"] = visual.get("frames", len(shots))
            result["png"] = [s["path"] for s in shots[:3] if isinstance(s, dict) and isinstance(s.get("path"), str)]
    video = report.get("video")
    if isinstance(video, dict):
        result["video"] = {k: video[k] for k in ("ok", "path", "error") if k in video}
    return result


def play_test(request: dict, job: Job | None = None) -> dict:
    """Request fields are documented in tc/src/bin/play_test.rs."""
    result = _play(request, job)
    if job is None and request.get("report") == "verdict":
        return verdict(result)
    return result


def _play(request, job):
    request = asset_options(request)
    if _isolated(request):
        return _play_isolated(request, job)
    _validate_wire(request)
    plan = capture_plan(request, native=True)
    video = play_video.plan(request.get("steps"), plan)
    if video and not request.get("capture_dir"):
        raise ValueError("capture.video requires a host-created capture_dir")
    comparing = any(reference for _, reference in plan.values())
    if comparing and not request.get("capture_dir"):
        raise ValueError("capture.compare requires a host-created capture_dir")
    request = _perf_request(request)
    if not request.get("file"):
        raise ValueError("file is required")
    if type(request.get("strict_apis", False)) is not bool:
        raise ValueError("strict_apis must be a boolean (true or false)")
    request = {key: value for key, value in request.items() if value is not None}
    if request.get("mode") != "check":
        request.pop("force", None)
    compact = request.get("report") == "verdict"
    if compact:
        request["report"] = "short"
    if plan:
        request["steps"] = play_video.native_steps(request["steps"])
    if video:
        request["mode"] = "play"
    if plan:
        # Only a video is told its cap: a cap the request carries leaves no more time for downloads.
        if video:
            request.setdefault("real_seconds", default_real_seconds(request))
    if "asset_auth" in request:
        request["file"], _ = _replication_file(request["file"], "asset_auth")
        play_assets.wire(request, job)
    source = Path(request["file"])
    if not source.is_absolute() and source.is_file():
        request["file"] = str(source.absolute())
    if "profile_dir" in request:
        request["profile_dir"] = play_inputs.profile_path(request["profile_dir"])
    if not request.get("strict_apis"):
        request.pop("strict_apis", None)
    timeout = time_limit(request)
    if "capture_dir" in request:
        folder = Path(request["capture_dir"]).absolute()
        if ".." in folder.parts:
            raise ValueError("Invalid capture directory")
        captures = getattr(job, "captures", None) or CaptureArea(folder.parent)
        if captures.captures != folder.parent or captures.run not in (None, folder):
            raise ValueError("Capture directory does not belong to this job")
        if video and (not captures.standard or not CAPTURE_RUN.fullmatch(folder.name)):
            raise ValueError("Video requires a host-created run under .studio-workflow/captures")
        if comparing and (not captures.standard or not CAPTURE_RUN.fullmatch(folder.name)
                          or any(ref and ref["run"] == folder.name for _, ref in plan.values())):
            raise ValueError("capture.compare needs a distinct run under .studio-workflow/captures")
        captures.run = folder
        request["capture_dir"] = str(folder)
        captures.inspect(assets=False)
    binary = request.pop("_binary", None) or play_binary()
    full = compact or request.get("report") == "full"
    command = [str(binary)]
    if "asset_auth" in request:
        command += ["--asset-auth", "studio"]
    if "capture_dir" in request:
        request["report"] = "full"
        # The guest ends the picture by itself and tells what it lacks. This is for a guest that hangs.
        if "real_seconds" in request:
            timeout = float(request["real_seconds"]) + 10
        else:
            timeout = default_real_seconds(request) + download_seconds(request) + LOADING_SECONDS
    if "asset_auth" in request:
        timeout += request.get("asset_timeout", play_assets.DEFAULT_TIMEOUT) + ASSET_OVERHEAD
    with tempfile.TemporaryDirectory(prefix="sw-play-", ignore_cleanup_errors=True) as scratch, \
            contextlib.ExitStack() as stack:
        environment = _environment(scratch, request.get("asset_auth") == "studio")
        if "asset_auth" in request and "profile_dir" in request:
            started = time.monotonic()
            _check_asset_binary(command[0], scratch, job, timeout)
            timeout -= time.monotonic() - started
            if timeout <= 0:
                raise subprocess.TimeoutExpired("play_test", 0)
        if (source.parent.name in ("play", "saved") and re.fullmatch(r".+-saved-v\d+\.rbxlx?", source.name)):
            stack.enter_context(play_inputs.saved_copy(source, job))
        if "local_scripts" in request:
            selected = request.pop("local_script_paths", None)
            request["local_scripts"] = (getattr(job, "script_snapshot", None)
                                        or play_inputs.snapshot_scripts(request["local_scripts"], scratch, job, selected))
        recoverable = False
        if "capture_dir" in request:
            stack.enter_context(captures.directory(captures.run))
            captures.inspect()
            recoverable = bool(plan and captures.standard and CAPTURE_RUN.fullmatch(captures.run.name))
            if recoverable:
                play_recovery.require_new(captures.run)
        if job is not None and "perf" in request:
            from . import performance
            stack.enter_context(performance.track_executable(job, command[0]))
        invoked = time.monotonic()
        if job is not None:
            job.launched = invoked
        try:
            result = _invoke(job, command, request, timeout, environment, comparing=comparing)
        except ValueError as error:
            if (not recoverable or request.get("asset_auth") != "studio"
                    or str(error) not in ("asset_auth: Studio account could not be verified",
                                          "asset_auth: HTTP 401, Studio session no longer verified",
                                          "asset_auth: Studio account changed or signed out")):
                raise
            return play_recovery.recover(captures, request["steps"], plan, job, None, full=full, video=video,
                                         asset_error=str(error), started=invoked, timeout=timeout)
        except (play_process.MissingReport, subprocess.TimeoutExpired) as error:
            code = error.exit_code if isinstance(error, play_process.MissingReport) else None
            # A successful exit must return the complete comparison contract.
            if not recoverable or (comparing and code == 0):
                note = play_recovery.memory_note(job, code)
                if isinstance(error, subprocess.TimeoutExpired):
                    raise play_process.HostDeadline(timeout, note) from error
                if note:
                    raise play_process.MissingReport(str(error) + note, code) from error
                raise
            return play_recovery.recover(captures, request["steps"], plan, job, code, full=full, video=video,
                                         timed_out=isinstance(error, subprocess.TimeoutExpired),
                                         started=invoked, timeout=timeout)
    for key in ("baseline_data", "report_id", "quality", "comparison_errors", "sheet", "queue_ms", "queue_reason", "prepare_ms"):
        result.pop(key, None)
    result.pop("worker_fallback", None)
    result.pop("worker_mode", None)
    result.pop("worker_peak_bytes", None)
    if isinstance(reason := getattr(job, "worker_fallback", None), str):
        result["worker_fallback"] = reason
    if "worker" in getattr(job, "options", {}) or result.get("ok") is False:
        if (mode := getattr(job, "worker_mode", None)) in ("dedicated", "pooled"):
            result["worker_mode"] = mode
        if type(peak := getattr(job, "worker_peak_bytes", None)) is int and peak > 0:
            result["worker_peak_bytes"] = peak
    # Validate every frame claimed by a successful binary before downgrading its verdict.
    if comparing:
        _check_comparisons(plan, request, result, captures.run)
    _asset_report(request, result)
    options = getattr(job, "options", {})
    history = options.get("baseline") or options.get("save_report")
    if history:
        from . import play_baseline
        job.baseline_data = play_baseline.summarize(result)
    failed = play_assets.collect(result, None if request.get("mode") == "check" else job,
                                 captures=captures if "capture_dir" in request else None)
    # Edit renders the requested views directly, without executing Play steps.
    issue = enforce_play_status(result, request, edit=bool(plan) and _capture_mode(request) == "edit")
    if issue and history:
        job.baseline_data["complete"] = False
    if request.get("mode") == "check":
        runs = result.get("runs", [result])
        devices = request.get("device")
        expected = len(devices) if isinstance(devices, list) else 1
        if (not isinstance(runs, list) or len(runs) != expected or not runs
                or ("runs" in result) != (expected > 1)):
            raise RuntimeError("Missing device results in check report")
        for run in runs:
            if (not isinstance(run, dict) or run.get("ok") is not True or "visual" in run
                    or not isinstance(run.get("problems", {}), dict) or run.get("errors")
                    or run.get("errors_more") or run.get("error_count") or run.get("problems", {}).get("errors")
                    or str(request.get("probe") or "").strip() and not probe_complete(run.get("probe"))):
                result["ok"] = False
    if "capture_dir" in request:
        folder = Path(request["capture_dir"])
        if not video and not comparing and "visual" not in result:
            raise RuntimeError("play_test did not report visual frames; rebuild the binary")
        result.pop("video", None)
        if video:
            result["video"] = play_video.publish(captures, result.get("visual"), video, job, result.get("steps"))
            if not result["video"]["ok"]:
                result["ok"] = False
        from . import play_quality
        result["quality"] = play_quality.describe(result, failed)
        groups = result["quality"]["assets"]
        if (groups["background"] and not any(groups[key] for key in ("visible", "unknown", "truncated"))
                and isinstance(result.get("asset_note"), str)):
            result["asset_note"] += " No picture shows any of them."
        if options.get("sheet"):
            from . import play_sheet
            job.captures = captures
            result["sheet"] = play_sheet.create(job, result)
            if not result["sheet"]["ok"]:
                result["ok"] = False
        log = folder / "report.json"
        result["binary"] = str(binary)
        captures.publish(log, json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"), job)
        if not full:
            fields = ("ok", "steps_ok", "summary", "asset_summary", "failed_step", "stopped", "stop_reason", "time", "steps", "steps_skipped",
                      "visual", "video", "place_cache_hit", "worker_retired", "worker_fallback",
                      "worker_mode", "worker_peak_bytes",
                      "assets_failed", "asset_counts",
                      "assets_failed_no_id", "assets_failed_no_id_omitted",
                      "asset_auth", "asset_access", "asset_note", "assets_failed_why", "assets_failed_why_dropped",
                      "asset_failure_count", "asset_failure_run", "asset_retry_count", "asset_failures_truncated",
                      "asset_scope", "asset_failures_reset", "asset_report", "error",
                      "engine_gaps", "partial",
                      "http_off", "local_scripts", "watch", "kicked", "api_diagnostics", "log_incomplete", "probe_note",
                      "render_incomplete", "probe")
            if request.get("user") is not None or "asset_auth" in request:
                fields += ("player",)
            if "perf" in request or comparing:
                fields += ("perf", "device", "probe", "error", "errors", "errors_more",
                           "cancelled", "warnings", "warnings_more", "problems", "http_refused", "engine_gaps",
                           "profile", "profile_note", "runs")
            if near_memory_limit(result):
                fields += ("memory_mb",)
            details = compact_details(result)
            result = {key: result[key] for key in fields if key in result}
            result.update(details)
            if "perf" not in request and not comparing and len(json.dumps(result.get("probe"))) > 4096:
                probe = result["probe"]
                result["probe"] = {"omitted": True, "note": "See probe in report.json"}
                if isinstance(probe, dict) and type(probe.get("ok")) is bool:
                    result["probe"]["ok"] = probe["ok"]
            if "visual" in result:
                result["visual"] = _short_visual(result["visual"], folder)
            if "asset_report" in result:
                result["asset_report"] = play_assets.short_report(result["asset_report"])
            if isinstance(result.get("problems"), dict):
                result["problems"] = {k: v for k, v in result["problems"].items() if k != "groups"}
            if isinstance(result.get("engine_gaps"), dict):
                result["engine_gaps"] = play_assets.short_gaps(result["engine_gaps"])
            if isinstance(result.get("steps"), list):
                for step in result["steps"]:
                    if isinstance(step, dict) and len(json.dumps(step.get("value"))) > 600:
                        step["value"] = "(see report.json)"
            for key, items in (result.get("local_scripts") or {}).items():
                if isinstance(items, list) and len(items) > 5:
                    result["local_scripts"][key] = [*items[:5], "... see report.json"]
        result["log"] = str(log)
    return result


def _private_guest(request, text):
    if request.get("mode") == "check":
        return '{"private_guest_v1":' + text + '}'
    if request.get("capture_dir") and "asset_auth" not in request:
        # Older binaries can't see a file in this envelope or access legacy cache descendants.
        legacy = Path(request["capture_dir"]).parent / "assets"
        if os.path.lexists(legacy):
            _plain(legacy, directory=True)
            return '{"private_guest_v1":' + text + '}'
    return text


def _invoke(job, command, request, timeout, environment, *, comparing=False):
    isolated = "replication_v1" in request
    text = json.dumps(request, ensure_ascii=not isolated, allow_nan=False, separators=(",", ":"))
    if job is None:
        completed = play_process.run(command, input=_private_guest(request, text), timeout=timeout, env=environment,
                                     creationflags=NO_WINDOW)
        code, output = completed.returncode, completed.stdout
        del completed
    elif type(job) is Job and not isolated:
        job._wire = text, request
        try:
            code, output, _ = job.run(command, text, timeout, environment)
        finally:
            del job._wire
    else:
        code, output, _ = job.run(command, text, timeout, environment)
    del text
    try:
        if isolated:
            from . import replication
            result = replication.decode(output)
        else:
            result = output if isinstance(output, dict) else play_pool.decode(output)
            if not play_pool.valid_result(result):
                if isinstance(result, dict) and request.get("asset_auth") == "studio" and not comparing:
                    raise RuntimeError("play_test returned an invalid Studio asset report. " + UPDATE_PLAY)
                result = None
    except (ValueError, RecursionError):
        result = None
    finally:
        del output
    studio = request.get("asset_auth") == "studio"
    if studio and isinstance(result, dict):
        result.pop("asset_error", None)
        result.pop("asset_auth_error", None)
        message = result.get("error")
        if "error" in result and ("--seed-assets" in command or result.get("asset_auth") == "studio"
                                  or isinstance(message, str) and message.startswith(("asset_auth:", "asset_paths:"))):
            result["error"] = play_assets.public_error(message)
    # A late account error leaves a complete Play report, even without a capture.
    failed_report = (code in (0, 1) and isinstance(result, dict) and result.get("ok") is False
                     and (comparing or (studio and "--seed-assets" not in command and "asset_access" in result
                                        and ("error" in result or isinstance(result.get("visual"), dict)))))
    if isolated and code == 0 and isinstance(result, dict) and result.get("ok") is False:
        return result
    if isinstance(result, dict) and "error" in result and not failed_report:
        message = result["error"]
        del result
        if isinstance(message, str) and message:
            if "PluginOrOpenCloud" in message:
                raise ValueError("Script.Source and other PluginOrOpenCloud members are restricted in Play. "
                                 "Inspect workspace files or use rbxl_query export on an authorized local copy.")
            if (request.get("capture_dir") and request.get("user") is not None
                    and "signed-out player" in message):
                raise RuntimeError("This play_test binary does not support a simulated capture user. Update the binary.")
            if isolated and message == "file is required":
                raise RuntimeError("play_test is older than replication_v1 (file is required). Update the binary.")
            # The binary's structured validation error is distinct from raw process output.
            message = message[:500].splitlines()[0]
            for prefix in ("no place file", "cannot read", "cannot create the profile folder",
                           "local_scripts is the folder of the place's script files"):
                if message.startswith(prefix + " ") or message.startswith(prefix + ","):
                    raise ValueError(prefix + ". Check the input file or directory.")
            raise ValueError(message.partition(", not ")[0])
        raise RuntimeError(f"play_test returned an invalid error (exit {code}). Check the binary.")
    if (code != 0 and not failed_report) or not isinstance(result, dict):
        if comparing:
            message = (f"play_test returned no complete capture.compare report (exit {code}). "
                       "Check the process or rebuild the binary.")
        else:
            message = f"play_test failed (exit {code}). Expected a complete JSON report. Check the binary."
        raise play_process.MissingReport(message, code)
    if request.get("perf", False) is not False:
        from . import performance
        performance.require_report(request, result)
        # Only the workspace can issue references and comparisons.
        result.pop("perf_id", None)
        result.pop("perf_comparison", None)
    if request.get("strict_apis") and "api_diagnostics" not in result:
        raise RuntimeError("play_test is older than this request and returned no api_diagnostics for strict_apis; "
                           + build_hint(REPOSITORY, "play_test"))
    if failed_report and (comparing or request.get("capture_dir")):
        return result
    if comparing and "visual" not in result:
        raise RuntimeError("play_test did not return a capture.compare report. Rebuild the binary.")
    if request.get("mode") == "check" and (result.get("mode") != "check" or "visual" in result):
        raise RuntimeError("play_test did not confirm a render-free check. " + UPDATE_PLAY)
    if any(key in request for key in SCRIPTED) and "stopped" not in result and "runs" not in result:
        # An older binary plays a plain run and silently ignores the scripted fields.
        raise RuntimeError("play_test is older than this request and ignored its scripted fields; "
                           + build_hint(REPOSITORY, "play_test"))
    if request.get("local_scripts"):
        if "local_scripts" not in result:
            raise RuntimeError("play_test is older than this request and played the place without the local script files; "
                               + build_hint(REPOSITORY, "play_test"))
        expected = getattr(job, "options", {}).get("create_folders") is True
        overlay = result["local_scripts"]
        confirmed = overlay.get("create_folders", False) if isinstance(overlay, dict) else False
        if confirmed is not expected:
            raise RuntimeError("play_test did not confirm the requested create_folders setting. " + UPDATE_PLAY)
    return result


def resolve_user_id(user) -> int:
    text = str(user).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    import urllib.request
    from .packages import tls_context
    request = urllib.request.Request("https://users.roblox.com/v1/usernames/users", method="POST",
                                     data=json.dumps({"usernames": [text], "excludeBannedUsers": False}).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15, context=tls_context()) as response:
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
        except Cancelled:
            raise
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
