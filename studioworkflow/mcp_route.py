"""One instance call, whoever has the place open. Only a read can try another source when a transport fails.

mcp.py runs as __main__ in the server, so its functions pass their own module as `host`."""

from __future__ import annotations

import copy
import contextlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
import urllib.error

from . import capabilities, edit_owner, instance_paths
from .instance_guards import accepts_clone, check_if_properties, identified, valid_reply


SCRIPT = Path(__file__).with_name("studio_instances.luau")
MARK = "StudioWorkflow:"
OBSERVER, PLUGIN, STUDIO, SAVED, EXPORT = "observer", "plugin", "studio", "saved_version", "last_export"
# The observer answers a request it could not start with an error too. Any other error is its answer.
NOT_WRITABLE = "has not confirmed a writable session"  # between two heartbeats, for an instant
STUDIO_TURN_SECONDS = 10  # a read waits this long for another call that uses the same Studio connection


class Answered(Exception):
    """The editor understood the request and refused it, so another source has nothing to add."""


def stamped(result, source, age, **details):
    head = {"source": source, "age_seconds": age, **details}
    if not isinstance(result, dict):
        return {**head, "result": result}
    return {**head, **{key: value for key, value in result.items() if key not in head}}


def short(error):
    return " ".join(str(error).split())[:300].rstrip(".")


# --- Studio ---

TURNS = {}  # workspace root -> lock: one StudioMCP connection per game answers one call at a time
TURNS_LOCK = threading.Lock()


def studio_turn(game):
    with TURNS_LOCK:
        return TURNS.setdefault(str(getattr(game, "root", "")), threading.RLock())


def take_turn(host, game):
    """This call's turn at the Studio connection, to be released. An edit that was handed over can hold it for long."""
    turn = studio_turn(game)
    if turn.acquire(timeout=STUDIO_TURN_SECONDS):
        return turn
    error = host.ToolError(f"Another call is using this Studio. {NOT_SENT}")
    if step := host.edit_step(game):
        error.args = (f"{error} Next: {step}",)
        error.details = {"code": "studio_busy", "action": step}
    raise error


def studio_running():
    """Whether any Studio process runs. Unknown counts as yes, and StudioMCP then says which place it has."""
    from . import studio
    try:
        if os.name == "nt":
            return bool(studio.windows_processes(studio.FocusGuard.STUDIO))
        if sys.platform == "darwin":
            return bool(studio._mac_commands(names_only=True))
        return False
    except (OSError, RuntimeError, ValueError, AttributeError):
        return True


def without_nulls(properties):
    """Luau's JSON drops null, which here means clear: those names go apart."""
    values = dict(properties or {})
    cleared = [name for name, value in values.items() if value is None]
    attributes = values.get("Attributes")
    cleared_attributes = []
    if isinstance(attributes, dict):
        cleared_attributes = [name for name, value in attributes.items() if value is None]
        values["Attributes"] = {name: value for name, value in attributes.items() if value is not None}
    return ({name: value for name, value in values.items() if name not in cleared}, cleared, cleared_attributes)


def whole(value, default, low, high):
    return max(low, min(high, int(value))) if type(value) in (int, float) and value == value else default


def studio_request(operation, fields, place_id):
    request = studio_fields(operation, fields)
    request.update(op=operation, place_id=str(place_id), writes=operation in capabilities.EDITS)
    return request


def studio_code(operation, fields, place_id, *, target="Edit"):
    request = studio_request(operation, fields, place_id)
    if target != "Edit":
        request["datamodel_type"] = target
    # A JSON string is a valid Luau string once the inner text has no raw control character.
    text = json.dumps(json.dumps(request, ensure_ascii=False, allow_nan=False), ensure_ascii=False)
    return f"local REQUEST = {text}\n{SCRIPT.read_text(encoding='utf-8')}"


def studio_fields(operation, fields):
    if "paths" in fields:
        fields = {"batch": [{"path": path, "properties": fields.get("properties")} for path in fields["paths"]]}
    if "batch" in fields:
        return {"batch": [studio_fields(operation, item) for item in fields["batch"]], "reply_chars": REPLY_CHARS}
    request = {key: value for key, value in fields.items() if value is not None}
    if operation == "tree":
        request.update(depth=whole(fields.get("depth"), 1, 1, 6), limit=whole(fields.get("limit"), 200, 1, 2000))
    elif operation == "find":
        request.update(limit=whole(fields.get("limit"), 50, 1, 500))
        if not request.get("name") and not request.get("class"):
            raise ValueError("give name and/or class")
    elif operation in ("set", "create"):
        if not isinstance(fields.get("properties") or {}, dict):
            raise ValueError("properties must be an object")
        values, cleared, attributes = without_nulls(fields.get("properties"))
        request.update(properties=values, cleared=cleared, cleared_attributes=attributes)
    return request


def guarded_code(code, place_id):
    """(code that runs only in a window of this place, what it returns from another one). It adds no line, so error
    numbers stay right."""
    other = f"{MARK}other place {os.urandom(8).hex()}"
    return f'if game.PlaceId ~= {place_id} then return "{other}" end {code}', other


def studio_answer(reply):
    """The script's own answer. Studio may hand the returned text back as it is, quoted, or inside other fields."""
    def unique(pairs):
        item = dict(pairs)
        if len(item) != len(pairs):
            raise ValueError("Studio returned duplicate fields")
        return item

    def finite(token):
        number = float(token)
        if not math.isfinite(number):
            raise ValueError("Studio returned an invalid number")
        return number

    decoder = json.JSONDecoder(object_pairs_hook=unique, parse_constant=finite, parse_float=finite)
    texts = [reply] if isinstance(reply, str) else [v for v in reply.values() if isinstance(v, str)] if isinstance(
        reply, dict) else []
    answer = None
    for text in texts:
        if text.lstrip().startswith('"'):
            try:
                text = json.loads(text)
            except ValueError:
                pass
        start = text.find(MARK) if isinstance(text, str) else -1
        if start < 0:
            continue
        try:
            decoded, end = decoder.raw_decode(text, start + len(MARK))
        except (ValueError, RecursionError) as error:
            raise ValueError("Studio's answer was cut or not understood. Ask for less with path, depth or limit") from error
        if not isinstance(decoded, dict):
            raise ValueError("Studio did not return an instance result")
        if answer is not None or MARK in text[end:]:
            raise ValueError("Studio returned more than one answer")
        answer = decoded
    if answer is not None:
        return unpack(answer)
    raise ValueError("Studio's answer was cut or not understood. Ask for less with path, depth or limit")


def unpack(answer):
    if isinstance(answer, dict) and answer.get("ok") is False:
        text = answer.get("error")
        error = Answered(text[:1000] if isinstance(text, str) and text else "The editor refused the request")
        error.restored = valid_reply(answer) and answer.get("restored") is True
        raise error
    if not valid_reply(answer):
        raise ValueError("Studio did not return an instance result")
    return answer["result"]


def ask_studio(host, game, place, code, *, settle, edit_only=False, target="Edit", studio_id=None, before_send=None,
               on_window=None):
    """What execute_luau returned from this place's window. Every check of studio_call applies.
    With edit_only nothing leaves while Studio is in Play. An error that carries `sent` came after the code left."""
    call = {"tool": "execute_luau", "place": place, "arguments": {"code": code, "datamodel_type": target}}
    if studio_id is not None:
        call["arguments"]["studio_id"] = studio_id
    return host.dispatch_studio(game, call, settle=settle, edit_only=edit_only, reads=not edit_only,
                                before_send=before_send, on_window=on_window)


def settle_seconds(view):
    """Studio can list a place late, which is worth waiting for only when its plugin was heard."""
    return 1.5 if view and view.source == edit_owner.PLUGIN and view.state in ("ready", "play", "refreshing") else 0


# --- reads ---

READ_SECONDS = 10  # a busy Studio gives way to the saved copy after this
BUSY_SECONDS = 4  # a busy observer gives way after this, or refuses an edit
BUSY_PAUSE = 0.2
BATCH_SECONDS = 20  # nothing more of a call with several instances starts after this: clients give up after a minute
REPLY_CHARS = 50_000  # of those instances in one answer, which is cut a little above it
OTHER_PLACE = "this Studio window has place"  # how studio_instances.luau begins that refusal


@contextlib.contextmanager
def answer_within(game, seconds):
    proxy = game.studio()
    proxy.deadline = time.monotonic() + seconds
    try:
        yield
    finally:
        vars(proxy).pop("deadline", None)


def refused_by_observer(error):
    """Its answer about what was asked, not about the observer. A 503 or a 504 is about its queue."""
    cause = error.__cause__
    return (isinstance(cause, urllib.error.HTTPError) and cause.code not in (503, 504)
            and not never_started(error) and observer_refusal(error, 400) != "observer stopping. no operation started")


def reason(error):
    """What the observer said of one instance, without how long it took."""
    return re.sub(r" Observer elapsed: \d+ ms$", "", short(error))


def ask_observer(host, game, place, operation, fields):
    """One read. A busy observer that started nothing is asked again for a while."""
    until = time.monotonic() + BUSY_SECONDS
    while True:
        try:
            return game.live(place, operation, **fields)
        except host.ToolError as error:
            busy = getattr(error.__cause__, "code", None) == 503 or (
                never_started(error) and "expired request" in str(error).casefold())
            if not busy or time.monotonic() >= until or host.CALLS.gave_up():
                raise
        time.sleep(BUSY_PAUSE)


def several(fields, ask, refusal):
    """One read for each of `paths`, in their order. refusal(error) is its text, or None to end the whole read."""
    items, size, until = [], 0, time.monotonic() + BATCH_SECONDS
    for path in fields["paths"]:
        if items and time.monotonic() >= until:
            break
        try:
            item = ask({"path": path, "properties": fields.get("properties")})
        except Exception as error:
            said = refusal(error)
            if said is None:
                raise
            item = {"path": path, "error": said}
        size += len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        if items and size > REPLY_CHARS:
            break
        items.append(item)
    return listed(items, fields["paths"])


def listed(items, paths):
    left = paths[len(items):]
    return {"results": items, **({"not_read": left, "note": "The answer was full or late. Ask for not_read in another "
                                  "call, with fewer properties if one instance is large."} if left else {})}


def read_observer(host, game, place, operation, fields):
    def observer(fields):
        if host.CALLS.gave_up():
            raise host.ToolError("cancelled")
        answer = ask_observer(host, game, place, operation, fields)
        if not isinstance(answer, dict):
            raise host.ToolError("The observer did not return an instance result")
        if answer.get("ok") is False or "error" in answer:
            raise Answered(str(answer.get("error") or "The observer refused the request")[:1000])
        return answer

    if "paths" in fields:
        return several(fields, observer, lambda error: reason(error) if refused_by_observer(error) else None)
    return observer(fields)


def read_studio(host, game, place, operation, fields, view, target, studio_id, pin=None):
    def remember(row):
        window = host.session_key(row)
        if "window" in pin and (pin["window"] != window or pin["studio_id"] != row["id"]):
            raise host.ToolError(host.SESSION_CHANGED)
        pin.update(window=window, studio_id=row["id"])

    if not studio_running():
        raise host.ToolError("not running")
    with host.studio_turn(game, read=True):
        code = studio_code(operation, fields, game.place_id(place), target=target)
        with answer_within(game, READ_SECONDS):
            return studio_answer(ask_studio(host, game, place, code, settle=settle_seconds(view),
                                            target=target, studio_id=studio_id,
                                            on_window=remember if pin is not None else None))


def read(host, game, place, operation, fields, *, backend="auto", target="Edit", studio_id=None, session=None,
         expected_view=None, pin=None):
    """A transport failure can give way to the next source. A refusal about the instance is final."""
    from . import mcp_plugin
    if operation not in capabilities.READS:
        raise host.ToolError("Only tree, find and get can use the instance read routes.")
    view = edit_owner.read(game, place) if isinstance(game, host.Game) else None
    routes = capabilities.plan(view, operation, backend=backend, target=target, studio_id=studio_id).require(host.ToolError)
    if (session and (not view or view.session != session)) or (expected_view and view != expected_view):
        raise edit_owner.refusal(None, host.ToolError, code="edit_owner_changed")
    if pin is not None:
        pin["view"] = view
    tried = []
    for route in routes:
        if host.CALLS.gave_up():
            raise host.ToolError("cancelled")
        label = "Saved copy" if route == "saved" else route.capitalize()
        try:
            if route == OBSERVER:
                result = read_observer(host, game, place, operation, fields)
                if expected_view and edit_owner.read(game, place) != expected_view:
                    raise edit_owner.refusal(None, host.ToolError, code="edit_owner_changed")
                return stamped(result, OBSERVER, 0)
            if route == "saved":
                return read_saved(host, game, place, operation, fields, tried, pin)
            if route == PLUGIN:
                payload = studio_request(operation, fields, game.place_id(place))
                result = unpack(mcp_plugin.exchange(host, game, place, view, payload))
            else:
                result = read_studio(host, game, place, operation, fields, view, target, studio_id, pin)
                if expected_view and edit_owner.read(game, place) != expected_view:
                    raise edit_owner.refusal(None, host.ToolError, code="edit_owner_changed")
            extra = {"target": target, "temporary": True} if target != "Edit" else {}
            if route == PLUGIN:
                extra["edit_session"] = view.session
            if studio_id is not None:
                extra["studio_id"] = studio_id
            return stamped(filled(result, operation, fields), route, 0, **extra)
        except Answered as error:
            if route != STUDIO or not re.fullmatch(rf"{OTHER_PLACE} [0-9]+ open, not {game.place_id(place)}", str(error)):
                earlier = f". {'. '.join(tried)}." if route == "saved" and tried else ""
                raise host.ToolError(f"{label}: {error}{earlier}") from error
            tried.append(f"{label}: {short(error)}")
        except (host.ToolError, RuntimeError, ValueError, OSError, KeyError, mcp_plugin.Unavailable,
                mcp_plugin.Unknown) as error:
            if host.CALLS.gave_up():
                raise host.ToolError("cancelled") from error
            if route == OBSERVER and (refused_by_observer(error) or not isinstance(game, host.Game) or len(routes) == 1):
                raise
            if isinstance(error, host.StudioRefusal) or route == PLUGIN and isinstance(error, host.ToolError):
                raise
            tried.append(f"{label}: {getattr(error, 'detail', None) or short(error)}")
    raise host.ToolError(". ".join(tried) + ".")


def entries_of(result, operation, count):
    """A batch can stop early on the read limit or after a write that could not be restored."""
    entries = result.get("results")
    if (not isinstance(entries, list) or not 1 <= len(entries) <= count
            or type(result.get("undo_step", False)) is not bool):
        raise ValueError("Studio's answer did not have the results")
    for index, item in enumerate(entries):
        if not valid_reply(item):
            raise ValueError("Studio returned an invalid batch entry")
        if item["ok"]:
            if operation != "get" and not identified(operation, item["result"]):
                raise ValueError("Studio did not identify the instance")
        elif operation != "get" and item.get("restored") is not True and index + 1 != len(entries):
            raise ValueError("Studio reported more edits after an unknown result")
    return entries


def filled(result, operation, fields):
    """The observer's shape: an object for no properties, and null for a name the instance does not have."""
    if not result:
        raise ValueError("Studio returned an empty instance result")
    if "paths" in fields:
        entries = entries_of(result, operation, len(fields["paths"]))
        return listed([filled(entry["result"], operation, {}) if entry["ok"] else
                       {"path": path, "error": str(entry.get("error"))[:300]}
                       for path, entry in zip(fields["paths"], entries)], fields["paths"])
    if operation == "get":
        result = dict(result)
        properties = result.get("properties", {})
        missing = result.pop("missing", [])
        # An empty Luau table may be encoded as either [] or {}.
        if properties == []:
            properties = {}
        if missing == {}:
            missing = []
        if not isinstance(properties, dict):
            raise ValueError("Studio returned invalid properties")
        if not isinstance(missing, list) or any(not isinstance(name, str) or name in properties for name in missing):
            raise ValueError("Studio returned an invalid list of missing properties")
        result["properties"] = {**properties, **dict.fromkeys(missing)}
    return result


# --- the last saved copy ---

CHECK_SECONDS = 30  # a version found this recently is read again without asking Roblox
CHECKED = {}  # (workspace root, place) -> (time.monotonic(), file, details with saved_at)
CHECKED_LOCK = threading.Lock()


class Fetch:
    """The part of a play_test job that a saved place's download uses."""

    def __init__(self, host, file):
        self.host, self.request = host, {"file": str(file)}

    def raise_if_cancelled(self):
        if self.host.CALLS.gave_up():
            raise RuntimeError("cancelled")


def record_saved(folder, place, version, seconds_ago):
    """When this version was saved, for a later read without a network. The file's own time says when it was used."""
    from .bridge import atomic_write
    if type(version) is int and type(seconds_ago) in (int, float) and seconds_ago >= 0:
        try:
            atomic_write(Path(folder) / f"{place}-saved.json",
                         json.dumps({"version": version, "saved_at": time.time() - seconds_ago}), durable=False)
        except (OSError, ValueError):
            pass


def kept_copies(folder, place):
    """[(file, details)] of the copies this workspace holds. saved_at is None when nothing says how old one is."""
    copies = []
    last = folder / f"{place}-last.rbxl"
    if last.is_file():
        copies.append((last, {"source": EXPORT, "saved_at": last.stat().st_mtime}))
    versions = {}
    for file in folder.glob(f"{place}-saved-v*"):
        match = re.fullmatch(r"-saved-v([0-9]+)\.rbxlx?", file.name[len(place):])
        if match and file.is_file():
            versions[int(match[1])] = file
    if versions:
        version = max(versions)
        saved_at = None
        try:
            record = json.loads((folder / f"{place}-saved.json").read_text(encoding="utf-8"))
            if record["version"] == version and type(record["saved_at"]) in (int, float):
                saved_at = record["saved_at"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        copies.append((versions[version], {"source": SAVED, "version": version, "saved_at": saved_at}))
    return copies


def newest(copies):
    """An unknown age loses to a known one."""
    return max(copies, key=lambda copy: copy[1]["saved_at"] or 0)


def saved_copy(host, game, place, hold):
    """The newest copy of the place: the version Roblox has, downloaded if it is not here yet, or without an answer
    from Roblox the newest one that is here."""
    key = (str(game.root), place)
    with CHECKED_LOCK:
        known = CHECKED.get(key)
    if known and time.monotonic() - known[0] < CHECK_SECONDS and known[1].is_file():
        return known[1], known[2]
    folder = game.state / "play"
    problem = None
    try:
        file, origin, download = host.saved_place(game, place, hold=hold)
        job = Fetch(host, file)
        if download is not None:
            download(job)
        ago = origin.get("saved_seconds_ago")
        details = {"source": SAVED, "version": origin["version"],
                   "saved_at": time.time() - ago if type(ago) in (int, float) else None}
        if origin.get("caution"):
            details["caution"] = origin["caution"]
        latest = [(Path(job.request["file"]), details)]
    except (host.ToolError, RuntimeError, ValueError, OSError, KeyError) as error:
        latest, problem = [], error
    kept = [copy for copy in kept_copies(folder, place) if not latest or copy[1]["source"] == EXPORT]
    if not latest and not kept:
        raise problem
    # An export can be newer than the last saved version. Without the time of that version it does not win.
    file, details = latest[0] if latest and latest[0][1]["saved_at"] is None else newest(latest + kept)
    if problem is not None:
        details["not_latest"] = f"Roblox did not say which version is the newest: {short(problem)}"
    with CHECKED_LOCK:
        CHECKED[key] = time.monotonic(), file, details
    return file, details


SAVED_NOTE = ("Read from a saved place file, so newer edits are missing. connect or an open Studio gives the place as "
              "it is now.")
# rbx_query compares the exact class. IsA for the bases that are asked for most.
BASES = {
    "BasePart": ("Part", "MeshPart", "WedgePart", "CornerWedgePart", "TrussPart", "SpawnLocation", "Seat",
                 "VehicleSeat", "SkateboardPlatform", "UnionOperation", "NegateOperation", "IntersectOperation",
                 "Terrain", "PartOperation", "Platform", "FlagStand"),
    "Part": ("Part", "SpawnLocation", "Seat", "SkateboardPlatform", "Platform", "FlagStand"),
    "LuaSourceContainer": ("Script", "LocalScript", "ModuleScript"),
    "BaseScript": ("Script", "LocalScript"),
    "Script": ("Script", "LocalScript"),
    "GuiObject": ("Frame", "ScrollingFrame", "TextLabel", "TextButton", "TextBox", "ImageLabel", "ImageButton",
                  "ViewportFrame", "VideoFrame", "CanvasGroup"),
    "GuiButton": ("TextButton", "ImageButton"),
    "GuiLabel": ("TextLabel", "ImageLabel"),
    "LayerCollector": ("ScreenGui", "BillboardGui", "SurfaceGui"),
    "ValueBase": ("BoolValue", "StringValue", "IntValue", "NumberValue", "ObjectValue", "Vector3Value", "CFrameValue",
                  "Color3Value", "BrickColorValue", "RayValue"),
    "Light": ("PointLight", "SpotLight", "SurfaceLight"),
    "JointInstance": ("Weld", "Motor6D", "Motor", "Snap", "ManualWeld", "ManualGlue", "Glue", "Rotate", "RotateP",
                      "RotateV", "VelocityMotor"),
    "Model": ("Model", "WorldModel", "Actor", "Workspace"),
    "Decal": ("Decal", "Texture"),
}
CLASS_NOTE = "class matches the exact class name in a saved file, not its subclasses."


def saved_path(path):
    text = ".".join(map(str, path)) if isinstance(path, list) else instance_paths.trimmed(str(path or ""))
    text = re.sub(r"^game(\.|$)", "", text)
    for number in re.findall(r"~([0-9]+)(?=\.|$)", text):
        if int(number) > 1:
            raise Answered("a saved file cannot tell same-named siblings apart, and this path asks for one after the "
                           "first")
    return re.sub(r"~[0-9]+(?=\.|$)", "", text)


def nested(nodes, classes):
    """rbx_query's flat list, in tree order with depths, as items inside items. With classes, a node stays when it
    or something under it matches."""
    top = []
    levels = [top]
    for node in nodes:
        item = {key: node[key] for key in ("name", "class", "path", "children") if key in node}
        item["items"] = []
        del levels[node["depth"]:]
        levels[node["depth"] - 1].append(item)
        levels.append(item["items"])

    def pruned(items):
        kept = []
        for item in items:
            item["items"] = pruned(item["items"])
            if item["items"] or classes is None or item["class"] in classes:
                if not item["items"]:
                    del item["items"]
                kept.append(item)
        return kept
    return pruned(top)


def ask_file(query):
    from .rbxl import rbxl_query
    try:
        return rbxl_query(query)
    except ValueError as error:  # the binary answered: no such instance, a bad argument
        raise Answered(short(error)) from error


def query_saved(file, operation, fields):
    if "paths" in fields:
        return several(fields, lambda one: query_saved(file, operation, one),
                       lambda error: str(error) if isinstance(error, Answered) else None)
    asked = fields.get("class")
    classes = BASES.get(asked, (asked,)) if asked else None
    exact = {"note": CLASS_NOTE} if asked and asked not in BASES else {}  # told only when nothing matched
    query = {"file": str(file), "action": operation}
    if operation == "tree":
        limit = whole(fields.get("limit"), 200, 1, 2000)
        answer = ask_file({**query, "path": saved_path(fields.get("path")), "limit": 20_000 if classes else limit,
                           "depth": whole(fields.get("depth"), 1, 1, 6)})
        items = nested(answer["nodes"], classes)
        return {"path": answer["path"] or "game", "class": answer["class"], "items": items,
                "truncated": answer["truncated"], **({} if items else exact)}
    if operation == "find":
        limit = whole(fields.get("limit"), 50, 1, 500)
        name = fields.get("name")
        if not name and not asked:
            raise Answered("give name and/or class")
        results, truncated = [], False
        for one in classes or (None,):
            answer = ask_file({**query, "name": name, "class": one, "under": saved_path(fields.get("under")),
                               "limit": 20_000 if fields.get("exact") else limit})
            truncated = truncated or answer["truncated"]
            results += [match for match in answer["matches"]
                        if not fields.get("exact") or match["name"].casefold() == str(name).casefold()]
        return {"results": results[:limit], "truncated": truncated or len(results) > limit,
                **({} if results else exact)}
    names, path = fields.get("properties"), fields.get("path")
    answer = ask_file({**query, "path": saved_path(path),
                       **({"properties": names} if names else {"decode_attributes": True})})
    last = re.sub(r"~[0-9]+$", "", str(path[-1])) if isinstance(path, list) and path else None
    if last is not None and answer.get("name", last) != last:
        raise Answered(f"a saved file splits a name at its dots, and this path led to {answer['name']}, not to {last}")
    result = {key: value for key, value in answer.items() if key not in ("missing", "attribute_limits")}
    result["properties"] = dict(answer.get("properties") or {}, **{name: None for name in answer.get("missing") or []})
    if not names:
        attributes = result["properties"].pop("Attributes", None)
        if isinstance(attributes, dict) and attributes:
            result["attributes"] = {key: value["value"] if isinstance(value, dict) and value.keys() == {"type", "value"}
                                    else value for key, value in attributes.items()}
    return result


def read_saved(host, game, place, operation, fields, tried, pin=None):
    def check_file():
        if pin is not None:
            stat = file.stat()
            identity = file, stat.st_ino, stat.st_mtime_ns, stat.st_size
            if pin.setdefault("file", identity) != identity:
                raise host.ToolError("The saved file changed during the request")

    hold = []
    try:
        file, details = saved_copy(host, game, place, hold)
        check_file()
        result = query_saved(file, operation, fields)
        check_file()
    finally:
        host.release_saved(hold)
    details = dict(details)
    saved_at, source = details.pop("saved_at"), details.pop("source")
    age = None if saved_at is None else max(0, round(time.time() - saved_at))
    note = " ".join(filter(None, (SAVED_NOTE, result.pop("note", None))))
    if age is None:
        note += " Its age is unknown."
    edited = host.LIVE_EDITS.get((str(game.root), place))
    if edited and (saved_at is None or edited > saved_at):
        note += " An edit from here is newer than this copy, so its old values do not mean that the edit was lost."
    return stamped(result, source, age, **details, live=". ".join(tried), note=note)


# --- writes ---

NOT_SENT = "Nothing was sent."
IN_PLAY = "Studio is in Play, so an edit of the place waits. Keep Play running"
LOST = "Delivery unknown. Read the instance back before anything else and do not repeat the write."
UNKNOWN_DETAILS = {"code": "delivery_unknown",
                   "action": "Read the instance back before any other edit. Do not repeat this one."}
STUDIO_NOTE = "Changed in the open Studio window. It is not saved yet."
UNKNOWN = ("The edit left for Studio and no valid answer came back, so all, part or none of it may have been made. "
           "Read the instance back (get_instance or explorer) before anything else. It was not repeated and went to no "
           "other editor. Delivery unknown.")


def one_session(host, game):
    """The game for one call that edits: a later edit, or the same one asked again, never goes to another session."""
    if not isinstance(game, host.Game) or game.pinned is not None:
        return game
    own = copy.copy(game)
    own.pinned, own.shared, own.call = [], game, secrets.token_hex(4)
    return own


def observer_refusal(error, status):
    cause = error.__cause__
    if isinstance(cause, urllib.error.HTTPError) and cause.code == status:
        return re.sub(r" Observer elapsed: \d+ ms\.$", "", str(error)).removesuffix(".")


def queue_refusal(error):
    """The two 503 replies of api::submit. A timeout after dispatch is a 504."""
    return observer_refusal(error, 503) in (
        "Observer queue full or closed; no operation started",
        "Observer queue timed out",
        "Observer queue timed out. Check the sync bridge and observer status before retrying",
    )


def never_started(error):
    """Match the complete refusal. An instance name can contain the same words."""
    writable = f"This Team Create observer is read-only or the bridge {NOT_WRITABLE}"
    return observer_refusal(error, 400) in (
        "Expired request or changed Team Create session; no operation started",
        "Request overlapped a Team Create save; no operation started",
        "Team Create session unavailable; no operation started",
        "Team Create session unavailable or request expired; no operation started",
        "Sync bridge unavailable or refreshing. Check status and connect without take_over. No operation started",
        "Sync bridge unavailable or refreshing. No operation started",
        "Sync bridge refreshing. No operation started",
        writable, writable + "; pass read_only=true to run the code on a scratch copy",
    )


def to_observer(host, game, place, operation, fields):
    """One edit. Only one that the observer refused to start, between two heartbeats or beside a save, goes again."""
    until = time.monotonic() + BUSY_SECONDS
    while True:
        try:
            return host.live_write(game, place, operation, **fields)
        except host.ToolError as error:
            if not never_started(error) or time.monotonic() >= until or host.CALLS.gave_up():
                raise
        time.sleep(BUSY_PAUSE)


def write_via(host, game, place, operation, backend, observer, studio, *, conditional=False, read_only=False):
    """Game.live verifies the observer itself, including when the bridge is offline for a scratch run.
    Only NotLive, before any edit, can leave the choice of a Studio transport open."""
    view = edit_owner.read(game, place) if isinstance(game, host.Game) else None
    choice = capabilities.plan(view, operation, backend=backend, conditional=conditional, read_only=read_only)
    if view:
        choice.require(host.ToolError)
    window = view and view.ready and view.source == edit_owner.PLUGIN
    if view and view.ready and view.source == edit_owner.OBSERVER and not read_only:
        edit_owner.require_expected(view, OBSERVER, getattr(game, "expected", None), host.ToolError, NOT_SENT)
        if game.pinned == [] and len(view.identity) >= 2:
            game.pinned.append(view.identity[:2])
        if operation == "clone":
            return observer()
    if operation != "clone" and not conditional and (backend == OBSERVER or backend == "auto" and not window):
        if view and read_only:
            edit_owner.require_expected(view, OBSERVER, getattr(game, "expected", None), host.ToolError, NOT_SENT)
        try:
            return observer()
        except host.NotLive:
            if backend == OBSERVER or view is None:
                raise
    source, = choice.require(host.ToolError)
    if source == OBSERVER:
        if read_only:
            raise host.ToolError(f"read_only needs the observer's scratch copy, which Studio does not have. {NOT_SENT}")
        raise edit_owner.refusal(view, host.ToolError, code="edit_owner_changed", note=NOT_SENT)
    edit_owner.require_expected(view, STUDIO, getattr(game, "expected", None), host.ToolError, NOT_SENT)
    return studio(source, view)


def write(host, game, place, operation, fields, studio=None, *, backend="auto", expected_view=None):
    """An edit in one editor. A Studio request can outlast the caller and be handed over to its job."""
    if operation == "clone" and ("path" not in fields or fields.keys() - {"path", "parent", "name"}):
        raise host.ToolError(f"clone needs a path and accepts only parent and name. {NOT_SENT}")
    conditional = "if_properties" in fields
    if conditional:
        try:
            check_if_properties(fields["if_properties"])
        except ValueError as error:
            raise host.ToolError(f"{error}. {NOT_SENT}") from error

    def observer():
        if expected_view:
            raise edit_owner.refusal(None, host.ToolError, code="edit_owner_changed", note=NOT_SENT)
        if operation == "clone":
            from . import observer_clone
            return observer_clone.run(host, game, place, fields)
        result = to_observer(host, game, place, operation, fields)
        return {**result, "source": OBSERVER} if isinstance(result, dict) else result

    def window(source, view):
        if expected_view and view != expected_view:
            raise edit_owner.refusal(None, host.ToolError, code="edit_owner_changed", note=NOT_SENT)
        return (studio or write_studio)(host, game, place, operation, fields, backend=source, view=view)

    return write_via(host, game, place, operation, backend, observer, window, conditional=conditional,
                     read_only=operation == "run" and fields.get("read_only") is True)


def send_studio(host, game, place, operation, fields, view):
    """Only Studio MCP runs code. A lost answer after dispatch can never justify a second request."""
    if not studio_running():
        raise host.ToolError(f"No editor has this place open. {NOT_SENT} An instance edit is not kept for later, "
                             "unlike a script file. connect joins without Studio, and studio action=open opens it. "
                             "Ask before either.")
    host.refuse_while_closing(game, place)
    host.refuse_unsettled_save(game, place)
    other = None
    try:
        if operation == "run":
            code, other = guarded_code(fields["code"], game.place_id(place))
        else:
            code = studio_code(operation, fields, game.place_id(place))
    except ValueError as error:
        raise host.ToolError(f"{error}. {NOT_SENT}") from error

    def check_owner():
        if host.CALLS.gave_up():
            raise edit_owner.refusal(None, host.ToolError, code="cancelled", note=NOT_SENT)
        latest = edit_owner.read(game, place)  # an observer can have joined while this call waited for its turn
        if latest != view:
            raise edit_owner.refusal(latest, host.ToolError, code="edit_owner_changed", note=NOT_SENT)

    with host.studio_turn(game):
        check_owner()
        try:
            reply = ask_studio(host, game, place, code, settle=settle_seconds(view), edit_only=True,
                               before_send=check_owner)
        except (host.ToolError, RuntimeError, ValueError, OSError) as error:
            if getattr(error, "sent", False):
                raise unknown(host, game, place, error) from error
            if getattr(error, "details", None):
                raise
            raise host.ToolError(f"{short(error)}. {NOT_SENT}") from error
        if edit_owner.read(game, place) != view:
            raise unknown(host, game, place, ValueError("The Edit session changed during the request"))
        if other and other in json.dumps(reply, default=str):
            error = Answered("this window has another place open now")
            error.restored = True
            raise error
        return reply if operation == "run" else studio_answer(reply)


def send_plugin(host, game, place, operation, fields, view, request_id):
    from . import mcp_plugin
    if operation not in capabilities.EDITS:
        raise host.ToolError(f"The plugin does not run code. {NOT_SENT}")
    try:
        request = studio_request(operation, fields, game.place_id(place))
        if operation in ("delete", "clone"):
            request["confirm"] = True  # the tool already required the caller's confirmation
        answer = mcp_plugin.exchange(host, game, place, view, request, request_id=request_id)
    except (ValueError, mcp_plugin.Unavailable) as error:
        raise host.ToolError(f"Plugin: {short(error)}. {NOT_SENT}") from error
    except mcp_plugin.Unknown as error:
        raise unknown(host, game, place, error, request_id) from error
    return unpack(answer)


def write_studio(host, game, place, operation, fields, *, backend, view):
    """Both transports run the same instance operations and leave the same undo step in Studio."""
    game = getattr(game, "shared", None) or game  # the shared game owns the Studio MCP connection
    request_id = secrets.token_hex(16) if backend == PLUGIN else None
    try:
        if request_id:
            reply = send_plugin(host, game, place, operation, fields, view, request_id)
            result = {**reply, "instance_request_id": request_id}
        else:
            result = send_studio(host, game, place, operation, fields, view)
    except Answered as error:
        if not getattr(error, "restored", False):
            raise unknown(host, game, place, error, request_id) from error
        raise host.ToolError(f"{backend.capitalize()}: {error}. Nothing was changed.") from error
    except ValueError as error:
        raise unknown(host, game, place, error, request_id) from error
    if "batch" in fields:
        return result
    host.LIVE_EDITS[(str(game.root), place)] = time.time()
    if operation == "run":
        return {"result": result, "source": STUDIO, "server_confirmed": False,
                "delivery": {"status": "returned", "retry_safe": False},
                "note": "Studio returned a result. Check what changed in Edit. The undo tool does not reach this code."}
    if operation == "clone":
        if not accepts_clone(result, fields):
            raise unknown(host, game, place, ValueError("Studio did not identify this clone"), request_id)
    elif not identified(operation, result):
        raise unknown(host, game, place, ValueError("Studio did not identify the changed instance"), request_id)
    unverified = result.pop("unverified_properties", None) or []
    undo = result.get("undo_step") is True
    verdict = {"ok": not unverified, "local_ok": True, "server_confirmed": False,
               "undo_step": undo,
               "delivery": {"status": "applied_in_studio", "retry_safe": False},
               "note": STUDIO_NOTE + (" Ctrl+Z in Studio undoes it." if undo else "")}
    if unverified:
        verdict["unverified_properties"] = unverified
        verdict["warnings"] = ["Some properties read back differently. Inspect unverified_properties."]
    return {**verdict, **{key: value for key, value in result.items() if key not in verdict}, "source": backend}


def unknown(host, game, place, cause, request_id=None):
    host.LIVE_EDITS[(str(game.root), place)] = time.time()
    label = "Plugin" if request_id else "Studio"
    error = host.ToolError(f"{UNKNOWN} {label}: {short(cause)}.")
    error.details = {**UNKNOWN_DETAILS, "instance_request_id": request_id} if request_id else UNKNOWN_DETAILS
    return error
