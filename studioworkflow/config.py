"""Validate workspace configuration before touching mirrors or starting a server."""

import json
import os
from pathlib import Path
import re

CONFIG_NAME = "studio-workflow.json"
MAX_PLACE_ID = 2**53 - 1
RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                  *(f"lpt{i}" for i in range(1, 10))}
MAX_CONFIG = 1024 * 1024
EXPECT_PLACE = "STUDIOWORKFLOW_EXPECT_PLACE_ID"


def expected_place_id():
    raw = os.environ.get(EXPECT_PLACE)
    if raw is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,15}", raw) or int(raw) > MAX_PLACE_ID:
        raise ValueError(f"{EXPECT_PLACE} must be a positive decimal Place ID up to {MAX_PLACE_ID}.")
    return int(raw)


def require_expected_place(config, alias):
    """An omitted alias can only stand for a single configured place."""
    expected = expected_place_id()
    if expected is None:
        return
    places = config["places"]
    if alias is None and len(places) == 1:
        alias = next(iter(places))
    if not isinstance(alias, str) or alias not in places or places[alias]["place_id"] != expected:
        raise ValueError(f"{EXPECT_PLACE} requires one target matching Place ID {expected}. "
                         "Check the workspace and alias with status mode=health.")


def validate_video(video):
    """Checks the shape only. play_video decides whether this machine may run the file."""
    if not isinstance(video, dict) or video.keys() - {"ffmpeg"}:
        raise ValueError('video accepts only "ffmpeg": an absolute path to a local FFmpeg outside the workspace')
    path = video.get("ffmpeg")
    if path is not None and (not isinstance(path, str) or not 0 < len(path) <= 1024 or path != path.strip()
                             or re.search(r"[\x00-\x1f\x7f]", path)):
        raise ValueError("video.ffmpeg must be an absolute path to a local FFmpeg executable")
    return video


def configured_ffmpeg(root):
    """(set, path) of video.ffmpeg, whatever else the file holds. A malformed entry is set without a
    path: it is reported and never run."""
    try:
        with open(Path(root) / CONFIG_NAME, "rb") as source:
            data = source.read(MAX_CONFIG + 1)
        config = json.loads(data.decode("utf-8")) if len(data) <= MAX_CONFIG else None
    except (OSError, ValueError, RecursionError):
        return False, None
    if not isinstance(config, dict) or "video" not in config:
        return False, None
    try:
        path = validate_video(config["video"]).get("ffmpeg")
    except ValueError:
        return True, None
    return path is not None, path


def validate_places(places):
    if not isinstance(places, dict) or not places:
        raise ValueError("Configure at least one place using alias=PLACE_ID")
    ids = set()
    for name, definition in places.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) or name in RESERVED_NAMES:
            raise ValueError("Place aliases must be safe lowercase names, such as lobby or arena")
        if not isinstance(definition, dict):
            raise ValueError("Each place needs a place_id")
        place_id = definition.get("place_id")
        if type(place_id) is not int or not 0 < place_id <= MAX_PLACE_ID:
            raise ValueError("Place IDs must be positive safe integers; use Place ID, not Universe ID")
        if place_id in ids:
            raise ValueError("Duplicate Place ID")
        ids.add(place_id)
    return places


def validate_config(config):
    if not isinstance(config, dict):
        raise ValueError("Configuration must be a JSON object")
    config = dict(config)
    if type(config.get("version")) is not int or config["version"] != 1:
        raise ValueError("Unsupported configuration version; expected version 1")
    validate_places(config.get("places"))
    port = config.get("port")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Port must be an integer between 1024 and 65535")
    identity = config.get("installation_id")
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{16}", identity):
        raise ValueError("Invalid installation_id; run init in a new workspace")
    defaults = {"heartbeat_timeout_seconds": 20, "auto_sync": True,
                "sync_debounce_seconds": 1.5, "minimum_observer_protocol": 3}
    for name, default in defaults.items():
        config.setdefault(name, default)
    if config.get("core", "python") not in ("python", "rust"):
        raise ValueError("core must be python or rust")
    if type(config["auto_sync"]) is not bool:
        raise ValueError("auto_sync must be true or false")
    for name, low, high in (("heartbeat_timeout_seconds", 5, 300), ("sync_debounce_seconds", 0, 60)):
        value = config[name]
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError(f"{name} must be a finite number between {low} and {high}")
    protocol = config["minimum_observer_protocol"]
    if type(protocol) is not int or not 1 <= protocol <= 3:
        raise ValueError("minimum_observer_protocol must be between 1 and 3")
    owner = config.get("package_owner")
    if owner is not None and (not isinstance(owner, str) or owner not in config["places"]):
        raise ValueError("package_owner must be one of the configured place aliases")
    mode = config.get("package_mode")
    if mode is not None and mode not in ("studio", "offline"):
        raise ValueError("package_mode must be studio or offline")
    if mode == "offline" and not owner:
        raise ValueError("package_mode offline needs a package_owner whose Files hold package edits")
    key_file = config.get("package_api_key_file")
    if key_file is not None and (not isinstance(key_file, str) or not key_file.strip()):
        raise ValueError("package_api_key_file must be a file path")
    if "play_test" in config:
        settings = config["play_test"]
        if not isinstance(settings, dict):
            raise ValueError("play_test must be an object")
        for field, low, high in (("max_project_plays", 1, 16), ("play_wait_seconds", 0, 600),
                                 ("capture_days", 0, 365)):
            if field in settings and (type(settings[field]) is not int or not low <= settings[field] <= high):
                raise ValueError(f"play_test.{field} must be an integer between {low} and {high}")
    if "video" in config:
        validate_video(config["video"])
    return config


def read_config(root):
    path = Path(root) / CONFIG_NAME
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError(f"No {CONFIG_NAME} in {root}; run studioworkflow init --place lobby=PLACE_ID") from error
    except (json.JSONDecodeError, UnicodeError) as error:
        raise ValueError(f"Invalid JSON in {path}: {error}") from error
    return validate_config(config)
