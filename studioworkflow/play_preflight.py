"""Offline structural checks for Play. Never prepare a source, run Luau or start a job."""

import json
import math
from pathlib import Path, PureWindowsPath
import re
import struct
import sys

from . import performance, play_video, playtest


# Mirror Step::parse and Plan::parse in tc/src/play.rs. The engine still checks Luau syntax.
ACTIONS = {"capture", "click_3d", "click", "prompt", "fire", "key", "action", "text", "wait", "run", "layout"}
OWNERS = {"args": ("fire",), "hold": ("key", "action"), "into": ("text",)}
MODIFIERS = {"as", "times", "every", "expect", "timeout", "on", "optional", *OWNERS}
STEP_FIELDS = ACTIONS | MODIFIERS
MAX_PLAYERS = 8
MAX_DEVICES = 6
MAX_WATCH = 20


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")


def _range(value, field, low, high, *, integer=False):
    if not (playtest._integer if integer else playtest._number)(value, low, high):
        kind = "an integer" if integer else "a number"
        raise ValueError(f"{field} must be {kind} from {low} to {high}")


def _step(step, index, players):
    where = f"step {index}"
    if not step.keys() <= STEP_FIELDS:
        extra = step.keys() - STEP_FIELDS
        raise ValueError(f"{where} has an unknown field {min(map(str, extra))!r}")
    actions = step.keys() & ACTIONS
    if "wait" in actions:
        if isinstance(step["wait"], str):
            _text(step["wait"], f"{where} wait")
        else:
            _range(step["wait"], f"{where} wait", 0, playtest.MAX_SCRIPTED_SECONDS)
        if len(actions) == 2:
            actions.remove("wait")  # A wait alongside an action runs after it.
    if len(actions) != 1:
        raise ValueError(f"{where} needs one action from {', '.join(sorted(ACTIONS))}")
    action = actions.pop()
    value = step[action]
    for field, owners in OWNERS.items():
        if field in step and action not in owners:
            raise ValueError(f"{where} {field} requires {' or '.join(owners)}")
    if action == "click" and isinstance(value, list):
        if not playtest._vector(value, 2, lambda n: playtest._number(n, -sys.float_info.max, sys.float_info.max)):
            raise ValueError(f"{where} click coordinates must be two finite numbers [x, y]")
    elif action == "text":
        if not isinstance(value, str):
            raise ValueError(f"{where} text must be a string")
    elif action not in ("capture", "wait") and not (action == "layout" and value is True):
        _text(value, f"{where} {action}")
    args = step.get("args")
    if args is not None and not isinstance(args, (str, list)):
        raise ValueError(f"{where} args must be a list or a Luau argument string")
    if isinstance(args, list):
        try:
            json.dumps(args, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            raise ValueError(f"{where} args must contain JSON values with finite numbers") from None
    for field in ("into", "expect"):
        if step.get(field) is not None:
            _text(step[field], f"{where} {field}")
    for field, low, high in (("hold", 0, 60), ("every", 0, 600), ("timeout", .1, playtest.MAX_SCRIPTED_SECONDS)):
        if step.get(field) is not None:
            _range(step[field], f"{where} {field}", low, high)
    if step.get("as") is not None:
        _range(step["as"], f"{where} as", 1, players, integer=True)
    if step.get("on") not in (None, "server", "client"):
        raise ValueError(f"{where} on must be server or client")
    if step.get("optional") is not None and type(step["optional"]) is not bool:
        raise ValueError(f"{where} optional must be a boolean")


def _players(a):
    players = a.get("players", 1)
    count = len(players) if isinstance(players, list) else players
    _range(count, "players count", 1, MAX_PLAYERS, integer=True)
    users = list(players) if isinstance(players, list) else [None] * count
    if a.get("user") is not None:
        if users[0] is not None and users[0] != a["user"]:
            raise ValueError("The first of players must agree with user or be null")
        users[0] = a["user"]
    seen = set()
    for index, user in enumerate(users, 1):
        if user is None:
            if index == 1 and a.get("profile") and not a.get("reset_profile"):
                continue  # The profile may supply a saved identity.
            user = -index
        key = str(user).strip().lower()
        key = int(key) if re.fullmatch(r"-?[0-9]+", key) else key
        if key in seen:
            raise ValueError(f"players must have distinct identities (player {index})")
        seen.add(key)
    return count


def _f32(value):
    # Match the engine's single-precision viewport and crop arithmetic.
    return struct.unpack("f", struct.pack("f", value))[0]


def _viewport(spec):
    _text(spec, "device")
    if not spec.isascii() and any(not c.isascii() and not c.isspace() for c in spec):
        raise ValueError("device names and dimensions must use ASCII characters")
    words = [word for word in re.split(r"[\s,_-]+", spec.lower()) if word]
    if not words or any(word not in ("portrait", "landscape", "touch", "small") for word in words[1:]):
        raise ValueError("device modifiers must be portrait, landscape, touch or small")
    portrait = next((w == "portrait" for w in reversed(words[1:]) if w in ("portrait", "landscape")), False)
    base = words[0]
    if base in ("phone", "mobile", "iphone"):
        if "small" in words:
            width, height = 667, 375
        else:
            return (390, 763) if portrait else (750, 390)
    elif base in ("tablet", "ipad"):
        width, height = 1180, 820
    elif base in ("pc", "desktop", "computer", "console", "xbox", "tv", "playstation"):
        width, height = 1920, 1080
    elif base == "laptop":
        width, height = 1366, 768
    else:
        try:
            width, height = map(float, base.split("x"))
            width, height = _f32(width), _f32(height)
        except (ValueError, OverflowError):
            raise ValueError("device must be phone, tablet, pc, laptop, console or WIDTHxHEIGHT") from None
        for size in (width, height):
            _range(size, "device dimension", 100, 8192)
    if portrait and width > height:
        width, height = height, width
    return int(width), int(height)


def _visual(a, counts, view):
    steps = a["steps"]
    video = any(isinstance(s.get("capture"), dict) and s["capture"].get("video") for s in steps)
    pixels = frames = 0
    for index, (step, times) in enumerate(zip(steps, counts), 1):
        if "capture" not in step:
            continue
        frames += times
        shot = step["capture"]
        shot = {} if shot is True else shot
        for field in ("focus", "element"):
            if shot.get(field) is not None:
                _text(shot[field], f"step {index} capture.{field}")
        if shot.get("from") is not None:
            distance = math.dist(map(_f32, shot["from"]), map(_f32, shot["at"]))
            if distance < .001 and _f32(distance) < _f32(.001):
                raise ValueError(f"step {index} capture.from and capture.at must differ by at least 0.001 studs")
        scale = _f32(shot.get("scale") or (.5 if shot.get("preview") else 1))
        width, height = (int(_f32(axis * scale) + .5) for axis in view)
        if not (16 <= width <= 4096 and 16 <= height <= 4096):
            raise ValueError(f"step {index} scaled capture must be 16 to 4096 pixels on each axis")
        area = compared = width * height
        if shot.get("region") is not None:
            x, y, w, h = shot["region"]
            if (not w or not h or x + w > view[0] or y + h > view[1]
                    or _f32(x * scale) >= width or _f32(y * scale) >= height):
                raise ValueError(f"step {index} capture.region must be nonempty and inside the device viewport")
            if "compare" in shot:
                right = min(width, math.ceil(_f32((x + w) * scale)))
                bottom = min(height, math.ceil(_f32((y + h) * scale)))
                compared = (right - int(_f32(x * scale))) * (bottom - int(_f32(y * scale)))
        if "compare" in shot and shot.get("element") is None and compared > playtest.MAX_PIXELS:
            raise ValueError(f"step {index} exceeds the comparison pixel limit. Reduce scale or crop the frame.")
        pixels += area * times
        if video and (area > playtest.MAX_PIXELS or pixels > play_video.MAX_PIXELS):
            raise ValueError(f"step {index} exceeds the video pixel limit. Reduce scale, fps or duration.")
    mode = "play" if video else playtest._capture_mode(a)
    return mode, frames


def _options(a):
    from . import mcp
    for field in ("allow_http", "strict_apis", "reset_profile", "seed_from_real", "cancel"):
        if type(a.get(field, False)) is not bool:
            raise ValueError(f"{field} must be a boolean")
    for field in ("on", "probe_target"):
        if a.get(field, "server") not in ("server", "client"):
            raise ValueError(f"{field} must be server or client")
    for field in ("probe", "until", "place"):
        if field in a:
            _text(a[field], field)
    if "wait" in a:
        _range(a["wait"], "wait", 0, mcp.MAX_PLAY_WAIT_SECONDS)
    if "limit" in a:
        _range(a["limit"], "limit", 1, 500, integer=True)
    if a.get("speed", "max") != "max":
        _range(a["speed"], "speed", .05, 1000)
    if "real_seconds" in a:
        _range(a["real_seconds"], "real_seconds", 1, playtest.MAX_REAL_SECONDS)
    perf, _ = performance.normalize(a.get("perf", False))
    if perf and a.get("mode", "play") != "play":
        raise ValueError("perf requires mode=play")
    scripted = perf is not None or any(field in a for field in playtest.SCRIPTED)
    maximum = playtest.MAX_SCRIPTED_SECONDS if scripted else playtest.MAX_SECONDS
    if "seconds" in a:
        _range(a["seconds"], "seconds", .5, maximum)
    watch = a.get("watch", [])
    values = watch.values() if isinstance(watch, dict) else watch if isinstance(watch, list) else [watch]
    if len(values) > MAX_WATCH:
        raise ValueError(f"watch accepts at most {MAX_WATCH} expressions")
    for value in values:
        _text(value, "watch expression")
    if "profile" in a and (not isinstance(a["profile"], str) or not playtest.NAME.fullmatch(a["profile"])):
        raise ValueError("profile must use 1 to 40 letters, digits, _ or -")
    if a.get("reset_profile") and not a.get("profile"):
        raise ValueError("reset_profile needs profile")
    if a.get("seed_from_real") and (not a.get("profile") or not a.get("user")):
        raise ValueError("seed_from_real needs profile and user")
    if not isinstance(a.get("seed", []), list):
        raise ValueError("seed must be a list")
    for entry in a.get("seed", []):
        if not isinstance(entry, dict) or not entry.get("store") or not entry.get("key"):
            raise ValueError("each seed entry needs store and key")
    return maximum


def _source(a, workspace):
    from . import mcp
    if "source" in a and "file" in a:
        raise ValueError("Give file or source, not both")
    if a.get("source", "live") not in mcp.PLAY_SOURCES:
        raise ValueError("source must be live, saved or last")
    if "file" in a:
        _text(a["file"], "file")
        if a.get("local_scripts") and not a.get("place"):
            raise ValueError("local_scripts needs place when playing a file")
        windows = PureWindowsPath(a["file"])
        if windows.drive and not windows.root:
            raise ValueError("Play preflight file cannot use a drive-relative path")
        path = Path(a["file"]).expanduser()
        playtest._replication_file(workspace / path, "Play preflight file")
    if "script_root" in a:
        from . import play_script_root
        play_script_root.resolve(workspace, a["script_root"])


def check(a, *, workspace=None, visual=None, step_cache=None):
    """Check local metadata and counts per device. Only pass visual with mcp.play_arguments' normalized request."""
    from . import mcp
    if not isinstance(a, dict) or not all(isinstance(k, str) for k in a):
        raise ValueError("play_test needs a request object")
    if "run_id" in a or "report_offset" in a or a.get("cancel") is True:
        raise ValueError("Preflight requires a new play_test request")
    if visual is None:
        try:
            a, visual = mcp.play_arguments(a)
        except mcp.ToolError as error:
            raise ValueError(str(error)) from error
    steps = a.get("steps", [])
    if not isinstance(steps, list):
        raise ValueError("steps must be a list")
    if "replication" in a:
        players = a["replication"]["clients"]
        mode, devices, repetitions, captures = "isolated", 1, len(steps), 0
        maximum = playtest.MAX_SCRIPTED_SECONDS
    else:
        maximum = _options(a)
        players = _players(a)
        specs = a.get("device", [])
        specs = specs if isinstance(specs, list) else [specs]
        if "device" in a and not 1 <= len(specs) <= MAX_DEVICES:
            raise ValueError(f"device must be a name or a list of 1 to {MAX_DEVICES} devices")
        views = [_viewport(spec) for spec in specs] or [(1280, 720)]
        devices = len(views)
        # A plan shares its read-only defaults. The "as" modifier depends on the player count.
        cached = step_cache.get(players) if step_cache is not None else None
        if cached is not None and cached[0] is steps:
            _, counts, repetitions = cached
        else:
            for index, step in enumerate(steps, 1):
                _step(step, index, players)
            counts = playtest.step_repetitions(steps) if steps else ()
            repetitions = sum(counts)
            if step_cache is not None:
                step_cache[players] = steps, counts, repetitions
        if visual:
            if devices != 1:
                raise ValueError("captures require one device")
            mode, captures = _visual(a, counts, views[0])
        else:
            if a.get("mode") == "edit":
                raise ValueError("mode=edit requires focus or from/at captures without gameplay")
            mode, captures = a.get("mode", "play"), 0
    try:
        _source(a, Path.cwd() if workspace is None else Path(workspace))
    except (OSError, RuntimeError) as error:
        raise ValueError("Could not inspect the local Play source") from error
    return {"ok": True, "mode": mode, "steps": len(steps), "repetitions": repetitions, "captures": captures,
            "devices": devices, "players": players,
            "limits": {"seconds": maximum, "real_seconds": playtest.MAX_REAL_SECONDS, "devices": MAX_DEVICES,
                       "players": MAX_PLAYERS, "steps": 200, "watch": MAX_WATCH, "captures": playtest.MAX_CAPTURES,
                       "video_frames": play_video.MAX_FRAMES},
            "note": "Offline checks only. Luau syntax, place contents and runtime behavior remain unverified."}
