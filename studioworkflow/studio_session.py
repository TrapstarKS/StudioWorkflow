"""Checks for a single call to the Studio MCP advertised by the running editor."""

import base64
import binascii
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat


TRANSITIONS = {"open_place", "close_place", "start_stop_play"}
EDITS = {"execute_luau", "multi_edit"}
START = {"open_place", "list_place"}
PERMISSIONS = {"get_permissions", "request_permission_change"}
CAPTURES = {"capture_plugin_gui", "screen_capture"}
INPUTS = {"user_keyboard_input", "user_mouse_input", "character_navigation"}
GUARDED = TRANSITIONS | EDITS | PERMISSIONS | INPUTS | {"save_place", "open_plugin"}
SCOPED = GUARDED | START | CAPTURES | {"get_studio_state", "list_plugin_actions", "list_plugin_guis",
                                      "get_roblox_skill", "list_roblox_skills", "script_read", "inspect_instance",
                                      "search_game_tree"}
MODELS = ("Edit", "Server", "Client")
MODEL_FIELDS = {"datamodel_type", "data_model"}


def policy(tool):
    name = tool["name"]
    key = re.sub("[^a-z0-9]", "", name.lower())
    hints = tool.get("annotations") or {}
    if not isinstance(hints, dict):
        raise ValueError("Invalid StudioMCP tool annotations.")
    plugin_action = "pluginaction" in key and name != "list_plugin_actions"
    if (re.search(r"publish|install|delete|destroy|shutdown|restart|cloud|subagent|upload|discard|httprequest", key)
            or ("permission" in key and name not in PERMISSIONS)
            or (name not in GUARDED and re.search(
                r"save|close|openplace|switchplace|startplay|stopplay|runcode|luau|multiedit|setactivestudio", key))
            or ("plugin" in key and name not in SCOPED and not plugin_action)
            or (name not in GUARDED and hints.get("destructiveHint"))):
        raise ValueError("This action is not available through studio_call. Use the dedicated authorized workflow.")
    return plugin_action


def schema(tool):
    spec = tool.get("inputSchema", {})
    if not isinstance(spec, dict):
        raise ValueError("Invalid StudioMCP tool schema.")
    props, required = spec.get("properties", {}), spec.get("required", [])
    if (not isinstance(props, dict) or not isinstance(required, list)
            or not all(isinstance(field, str) for field in required)):
        raise ValueError("Invalid StudioMCP tool schema. Refresh studio_tools before trying again.")
    return props, required


def validate(tool, args):
    """Check routing, required fields and simple constraints. Studio validates the full schema."""
    props, required = schema(tool)
    if any(key not in args for key in required) or args.keys() - props.keys():
        raise ValueError(f"Check the current arguments with studio_tools(tool={tool['name']!r}).")
    lifecycle = {"open_place": {"file_path", "place_id", "universe_id"},
                 "close_place": set(), "save_place": {"notes"}, "start_stop_play": {"is_start"},
                 "get_studio_state": set(), "list_place": {"source", "page_index", "page_size", "group_id",
                                                          "query", "universe_id"}}
    if tool["name"] in lifecycle and args.keys() - lifecycle[tool["name"]] - {"studio_id"}:
        raise ValueError("Unsupported Studio place or Play action.")
    for key, value in args.items():
        if normalized(key) in ("save", "publish", "install", "discard", "force", "confirm", "takeover"):
            raise ValueError("Use the dedicated authorized workflow for this action.")
        if (normalized(key) in ("action", "operation", "command", "op") and isinstance(value, str)
                and re.search(r"publish|install|delete|save|discard|close|shutdown|restart|permission", value, re.I)):
            raise ValueError("Unsupported Studio action. Use the dedicated authorized workflow.")
        spec = props[key]
        if not isinstance(spec, dict) or "enum" in spec and not isinstance(spec["enum"], list):
            raise ValueError("Invalid StudioMCP argument schema.")
        kind = spec.get("type")
        kinds = kind if isinstance(kind, list) else [kind]
        actual = {bool: "boolean", str: "string", int: "integer", float: "number",
                  list: "array", dict: "object", type(None): "null"}.get(type(value))
        if (kind and actual not in kinds and not (actual == "integer" and "number" in kinds)
                or "enum" in spec and value not in spec["enum"]
                or "const" in spec and value != spec["const"]):
            raise ValueError(f"Unsupported {key} for {tool['name']}. Inspect studio_tools for its current schema.")


def start_page(row):
    return ("placeId" not in row and "place_id" not in row and row.get("name") == ""
            and row.get("mode") == "Unavailable" and row.get("state") == "Place is not open"
            and row.get("persistedToCloud", False) is False
            and not any(normalized(k) in ("file", "filepath", "placeid", "universeid", "experienceid", "isrunning",
                                          "ispaused", "inplaymode", "isinplaymode")
                        or normalized(k).startswith(("isplay", "play", "availabledata", "datamodel")) for k in row))


def local_path(root, value):
    error = "Choose an existing absolute .rbxl or .rbxlx file inside this workspace without links."
    if (not isinstance(value, str) or not value.isprintable() or value.startswith(("//", "\\\\"))
            or "\\" in value and os.name != "nt"):
        raise ValueError(error)
    path = Path(value)
    if (not path.is_absolute() or path.suffix.lower() not in (".rbxl", ".rbxlx")
            or not path.is_relative_to(root)):
        raise ValueError(error)
    current = root
    try:
        for part in path.relative_to(root).parts:
            if (part in (".", "..") or part.casefold() in (".studio-workflow", ".git")
                    or ":" in part or part.endswith((" ", "."))):
                raise ValueError(error)
            current /= part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(error)
        if (current == root or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or current.resolve(strict=True) != current):
            raise ValueError(error)
    except (OSError, RuntimeError):
        raise ValueError(error) from None
    return current


def normalized(key):
    return key.replace("_", "").lower()


def check_local(root, row, state, local):
    paths = [source[k] for source in (session_fields(state), session_fields(row))
             for k in ("filePath", "file_path", "file") if k in source]
    if not paths or any(local_path(root, path) != local for path in paths):
        raise ValueError("Studio must report the exact local file path. A matching name alone is insufficient.")


def permission_ids(args):
    pending = [args]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            for key, value in item.items():
                if normalized(key) in ("experienceid", "universeid"):
                    yield value
                elif item is not args and normalized(key) in ("studioid", "placeid"):
                    raise ValueError("A permission change cannot select another place or Studio.")
                elif normalized(key) == "allowed" and type(value) is not bool:
                    raise ValueError("allowed must be a boolean.")
                else:
                    pending.append(value)


_STATE_TEXT_LIMIT = 4096  # characters
_STATE_LINE_LIMIT = 32
_STATE_FIELD = re.compile(r"(?:[-*]\s*)?([A-Za-z][A-Za-z0-9 _/-]{0,47}?)\s*:\s*(.*)")
_STATE_MODE = frozenset(("currentstudiomode", "studiomode", "currentmode", "mode"))
_STATE_MODELS = frozenset(("availabledatamodels", "availabledatamodeltypes", "datamodels", "datamodeltypes"))


def state_fields(text, *, listing=False):
    """Current Studio answers get_studio_state with "- Current Studio Mode: Play" and
    "- Available DataModels: Client, Server". Both must appear exactly once. Other labelled lines
    are passed on, so the session checks still see an identity or a Play flag they do not expect."""
    if len(text) > _STATE_TEXT_LIMIT:
        raise ValueError("reply too long")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) > _STATE_LINE_LIMIT:
        raise ValueError("reply too long")
    if not all(line.isprintable() for line in lines):
        raise ValueError("unprintable characters")
    state, seen = {}, set()
    for line in lines:
        match = _STATE_FIELD.fullmatch(line)
        if not match:
            if listing and (line.startswith(("-", "*")) or ":" in line):
                raise ValueError("malformed listing field")
            continue
        words = re.findall("[A-Za-z0-9]+", match[1])
        label, value = "".join(words).lower(), match[2].strip()
        if label in _STATE_MODE:
            key = "mode"
            if not re.fullmatch("[A-Za-z][A-Za-z ]{0,31}", value):
                raise ValueError("unrecognized Studio mode")
        elif label in _STATE_MODELS:
            key = "availableDataModels"
            value = [item.strip() for item in value.split(",")]
            if len(set(value)) != len(value) or any(item not in MODELS for item in value):
                raise ValueError("unrecognized data model list")
        else:
            if words[0].lower() == "current" and len(words) > 1:
                words = words[1:]
            key = words[0].lower() + "".join(word[:1].upper() + word[1:] for word in words[1:])
            if value.lower() in ("true", "false"):
                value = value.lower() == "true"
            elif key == "pid" and re.fullmatch("[0-9]{1,10}", value):
                value = int(value)
        if key.lower() in seen:
            raise ValueError("repeated field")
        seen.add(key.lower())
        state[key] = value
    if "mode" not in state:
        raise ValueError("no Studio mode line")
    if "availableDataModels" not in state:
        raise ValueError("no data model line")
    return state


def session_fields(source):
    """Preserve outer fields and reject conflicting evidence from the bulleted listing."""
    if not isinstance(source, dict):
        raise ValueError("Cannot verify Studio session fields.")
    text = source.get("state")
    if not isinstance(text, str) or not ("\n" in text or "\r" in text):
        return source
    try:
        fields = state_fields(text, listing=True)
    except ValueError:
        raise ValueError("Cannot verify the current Play state. Inspect the Studio listing.") from None
    for key in fields.keys() & source.keys():
        if type(fields[key]) is not type(source[key]) or fields[key] != source[key]:
            raise ValueError("Conflicting Studio state fields.")
    result = source.copy()
    del result["state"]
    result.update(fields)
    return result


def window_name(name, place_id):
    if not place_id or not isinstance(name, str) or " (placeId:" not in name:
        return name
    match = re.fullmatch(r"(.+) \(placeId: ([1-9][0-9]*)\)", name)
    if (not match or match[2] != str(place_id) or not match[1].strip()
            or " (placeId:" in match[1]):
        raise ValueError("Studio window name does not identify the selected place.")
    return match[1]


def check_identity(state, row, place_id):
    if not isinstance(state, dict):
        raise ValueError("Could not verify get_studio_state.")
    cloud = place_id(row["placeId"]) if "placeId" in row else None
    row, state = session_fields(row), session_fields(state)
    if (state.get("error") or state.get("isError", False) is not False
            or state.get("ok", True) is not True or state.get("success", True) is not True):
        raise ValueError("Could not verify get_studio_state.")
    if "placeId" in row:
        universes = {place_id(v) for source in (state, row) for k, v in source.items()
                     if normalized(k) in ("universeid", "experienceid")}
        if len(universes) > 1:
            raise ValueError("Studio experience changed during the request.")
    for key, value in state.items():
        field = normalized(key)
        if field in ("id", "studioid", "studioinstanceid") and value != row["id"]:
            raise ValueError("Studio session changed during the request.")
        if field == "pid" and (type(value) is not int or value <= 0):
            raise ValueError("Invalid Studio process ID.")
        if field == "placeid" and (cloud is None or place_id(value) != cloud):
            raise ValueError("Studio place changed during the request.")
        if field == "name":
            name = window_name(value, cloud)
            if "name" in row and name != window_name(row["name"], cloud):
                raise ValueError("Studio identity changed during the request.")
        if field == "pid" and "pid" in row and row["pid"] != value:
            raise ValueError("Studio identity changed during the request.")
        if "placeId" in row and (field in ("file", "filepath") and value
                                 or field == "persistedtocloud" and value is not True):
            raise ValueError("Cannot verify the saved Roblox place. Save new places manually first.")
        if "placeId" not in row and field == "persistedtocloud" and value is not False:
            raise ValueError("Cannot verify Studio place identity.")


def play_state(row, state, *, requested=None):
    """An available Edit model does not imply that Play has stopped."""
    error = "Cannot verify the current Play state. Inspect get_studio_state and the selected Studio session."
    listed, listed_models = set(), None
    for index, source in enumerate((session_fields(row), session_fields(state))):
        flags = set()
        models = None
        for key, value in source.items():
            field = normalized(key)
            if field in ("playing", "isplaying", "isinplay", "isplaytesting", "isplaytestrunning", "playtestactive", "inplaymode",
                         "isplaymode", "isinplaymode", "isplaytest", "isplaytestactive", "playtestrunning",
                         "isrunning", "ispaused"):
                if type(value) is not bool:
                    raise ValueError(error)
                if value or field not in ("ispaused", "isrunning", "isplaytestrunning", "playtestrunning"):
                    flags.add(value)
            elif field in ("playstate", "playteststate", "playstatus", "playteststatus", "playmode", "playtestmode",
                           "mode", "state", "datamodeltype"):
                label = normalized(value).replace(" ", "") if isinstance(value, str) else ""
                if label in ("play", "playing", "paused", "playtest", "playtestrunning", "playtestpaused",
                             "running", "run", "server", "client"):
                    flags.add(True)
                elif label in ("edit", "stopped", "notplaying", "notrunning", "editing", "editmode", "playteststopped"):
                    if field != "datamodeltype":
                        flags.add(False)
                elif field != "state" or label not in ("placeisopen", "open", "ready"):
                    raise ValueError(error)
            elif field in ("availabledatamodeltypes", "availabledatamodels", "datamodeltypes", "datamodels"):
                if (not isinstance(value, list) or not value or any(item not in MODELS for item in value)
                        or models is not None and models != set(value)):
                    raise ValueError("Cannot verify available data models. Inspect get_studio_state.")
                if requested is not None and value.count(requested) > 1:
                    raise ValueError("Ambiguous data model. Studio lists the requested target more than once.")
                models = set(value)
        if index == 0:
            listed, listed_models = flags, models
    if len(flags) != 1 or listed - flags or listed_models and listed_models != models:
        raise ValueError(error)
    playing = flags.pop()
    if not playing and models and models != {"Edit"}:
        raise ValueError(error)
    return playing, models


def target(name, args, props, playing, models):
    if name in INPUTS and not playing:
        raise ValueError("Input simulation requires an active playtest.")
    field = "data_model" if name == "open_plugin" or name not in EDITS and "data_model" in props else "datamodel_type"
    if (MODEL_FIELDS - {field}) & args.keys():
        raise ValueError(f"Specify the target using {field} only.")
    if name in EDITS or field in props or name == "open_plugin" and playing:
        if field not in props:
            raise ValueError(f"Studio does not advertise {field} for {name}.")
        if playing and field not in args:
            raise ValueError(f"Choose {field} explicitly during Play. Edit persists after Stop. Server and Client are temporary.")
        model = args.setdefault(field, "Edit")
        if model not in MODELS or name == "multi_edit" and model != "Edit":
            raise ValueError("multi_edit requires Edit." if name == "multi_edit" else "Invalid Studio data model.")
        if not models or model not in models:
            raise ValueError(f"Cannot verify that {model} is available. Inspect get_studio_state.")
    if name in ("save_place", "close_place") and (playing or models != {"Edit"}):
        raise ValueError("Saving or closing requires verified Edit mode with Play stopped.")
    if name == "start_stop_play":
        if type(args.get("is_start")) is not bool or args["is_start"] == playing:
            raise ValueError("Check the current Play state and supply the intended boolean is_start.")


@dataclass
class Capture:
    details: object
    image: dict | None


def capture_image(content):
    """Pass through at most one bounded raster block, never a path or an external URI."""
    for part in content:
        if part.get("type") != "image":
            continue
        mime, data = part.get("mimeType"), part.get("data")
        if mime not in ("image/png", "image/jpeg") or not isinstance(data, str) or len(data) > 700_000:
            return None
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return None
        if len(raw) <= 512 * 1024 and raw.startswith(b"\x89PNG\r\n\x1a\n" if mime == "image/png" else b"\xff\xd8\xff"):
            return {"type": "image", "mimeType": mime, "data": data}
        return None
