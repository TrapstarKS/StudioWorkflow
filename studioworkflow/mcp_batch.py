"""Several edits of one kind in one call of set_properties, create_instance or delete_instance. The observer takes them
one by one, the open Studio all at once as one undo step. Every edit has its own status, none leaves twice, and none
leaves after one whose result is unknown."""

from __future__ import annotations

import collections
import json
import re
import time

from . import instance_guards, instance_paths, mcp_route, undo_steps
from .instance_guards import names_of, steps
from .new_scripts import outcome


MAX_EDITS = 100
MAX_CHARS = 200_000  # of the whole list
FIELDS = {"set": ("path", "properties"), "create": ("parent", "class", "name", "properties", "source")}
SHARED = {"set": ("properties",), "create": ("parent", "class", "properties")}  # beside edits: the default of each one
NEEDED = {"set": ("path", "properties"), "create": ("parent", "class")}
KEPT = ("path", "file", "descendants", "unverified_properties", "not_replicated", "scripts")
# The observer adds this to every edit that left. The note of the call says it once.
USUAL = "Delivery and save are unconfirmed"
SCRIPTS = ("Script", "LocalScript", "ModuleScript")
TEXTS = ("Name", "Text", "PlaceholderText", "ActionText", "ObjectText", "DisplayName", "ToolTip")  # never an instance
CFRAMES = ("C0", "C1", "CoordinateFrame", "Focus", "Grip", "PivotOffset", "Transform", "Value", "WorldPivot")
MADE = ("sent", "partial", "unconfirmed", "not_needed", "applied_in_studio")
SENT_NOTE = ("Every edit was made in this observer's copy and sent. ok stays false only because Team Create acknowledges "
             "no instance change. Read them back (get_instance with paths) before relying on them and do not repeat the "
             "call.")
MIXED_NOTE = ("Each result has its own status. refused changed nothing: correct it and send only that one. not_sent never "
              "left: send only those. Never send the others again.")
PARENT_NOTE = (" Where a result has parent, send that edit with this parent and not with the one of this call, which can mean "
               "an older instance.")
PARENT_EDIT_NOTE = (" Where a result has parent_edit, that edit goes under what edits[parent_edit] creates. If that one is "
                    "refused or not_sent too, send both in one list, the parent first. Otherwise find the parent in the "
                    "place first.")
UNKNOWN_NOTE = ("One edit left and no valid answer came back, so it may have been made or not. Nothing was sent after it. "
                "Read it back with get_instance before any other edit and do not repeat it. ")
LEAVING_NOTE = (" unconfirmed was made here and was still leaving this computer: status says when observer.copy.outgoing "
                "is 0.")
SAME_NOTE = "Every instance already had these values, so nothing was sent and undo has no step for it."
SOME_SAME = " not_needed already had these values: nothing was sent for it, and undo has no step for it."
ENDED_NOTE = ("The Team Create session ended during the last edit that left, so what the place kept of it is unknown. Call "
              "status and read it back once the observer is live again. ")
STUDIO_UNDO = " One Ctrl+Z in Studio undoes them all."


# --- paths ---

def valid_path(value):
    return isinstance(value, str) and bool(value.strip()) or (
        isinstance(value, list) and bool(value) and all(isinstance(name, str) for name in value))


def check_target(host, edit, called=""):
    """What an edit names is one instance: no script file, no place itself, no source for what holds none."""
    def refuse(message):
        raise host.ToolError(f"{called}{message} {mcp_route.NOT_SENT}")

    properties = edit.get("properties")
    moves = isinstance(properties, dict) and "Parent" in properties
    for path in (edit.get("path"), edit.get("parent"), properties["Parent"] if moves else None):
        if instance := isinstance(path, str) and instance_paths.script_file(path):
            refuse(f"{path} is a script file. An edit names the instance: {instance}. A folder beside the script can have "
                   "the same name, so check its class with get_instance first.")
    for field in ("path", "parent"):
        if valid_path(edit.get(field)) and not any(names_of(edit[field])):
            refuse(f"{field} must name one instance, such as Workspace.Map.Door.")
    # An editor reads null, "" and "game" as the place itself and would move the instance out of every service.
    if moves and not (valid_path(properties["Parent"]) and any(names_of(properties["Parent"]))):
        refuse("properties.Parent must name one instance, such as Workspace.Map. delete_instance removes one.")
    for name, value in properties.items() if isinstance(properties, dict) else ():
        try:
            instance_guards.check_name(name)
        except ValueError as error:
            refuse(f"properties: {error}.")
        # An editor would leave out the names it does not know and call an unchanged CFrame done.
        if isinstance(value, dict) and name != "Attributes" and not (
                value and value.keys() <= {"position", "rotation"} or
                value.keys() <= {"x", "y", "z"} and "CFrame" not in name and name not in CFRAMES):
            refuse(f"properties.{name} takes a list such as [x, y, z], or an object with position and/or rotation for a "
                   "CFrame.")
        # Both editors trim a path and would point at the sibling without the space.
        if (isinstance(value, str) and name != "Parent" and name not in texts_of(edit)
                and isinstance(names := instance_paths.normal(value), list) and names[0] in instance_paths.SERVICES
                and names[-1] != names[-1].rstrip()):
            refuse(f"properties.{name} ends with a space. If it is a path, give it as a list of names: {json.dumps(names)}.")
    if edit.get("source") and edit.get("class") not in SCRIPTS:
        refuse(f"source is only for {', '.join(SCRIPTS)}, and class is {edit.get('class')}.")


def texts_of(edit):
    """The properties that hold text and never a path. The class is not known when a property is set."""
    return {"Tags", *TEXTS, *(("Value",) if edit.get("class") == "StringValue" else ())}


def shown(path):
    return path if isinstance(path, str) else ".".join(path)


def through(path, spot):
    """Whether this path means the child at `spot`, one of its later same-named siblings, or something under them."""
    last = len(spot) - 1
    return (0 <= last < len(path) and path[:last] == spot[:last] and path[last][0] == spot[last][0]
            and path[last][1] >= spot[last][1])


def paths_in(edit):
    """Its path and every value that may be one: Parent, PrimaryPart, Part0 and the like take a path."""
    return [path for path in (edit["path"], *edit["properties"].values()) if valid_path(path)]


def moved_spots(edit):
    """Where a rename or a move takes the instance from and to. Paths through both can mean another one afterwards."""
    changed, old = edit["properties"], steps(edit["path"])
    if not old or not changed.keys() & {"Name", "Parent"}:
        return ()
    parent = steps(changed["Parent"]) if valid_path(changed.get("Parent")) else old[:-1]
    return old, parent + ((str(changed.get("Name", old[-1][0])), 1),)


def shifted(edits):
    """(edit, later one) where a rename or a move changes which instance a path in the later one means, or None."""
    for index, edit in enumerate(edits):
        spots = moved_spots(edit)
        for later in range(index + 1, len(edits)) if spots else ():
            if any(through(steps(path), spot) for path in paths_in(edits[later]) for spot in spots):
                return index, later
    return None


def mark_changed_paths(operation, edits, order, results, source):
    """A later rename, move or deletion can change what a path means. An edit that is still to be sent has the paths of
    before the call. The observer told the others right after each edit, and Studio after the last one."""
    late = []
    for index in reversed(order):
        edit, result = edits[index], results[index]
        waits = result["status"] in ("refused", "not_sent")
        paths = [result["path"]] if source == mcp_route.OBSERVER and operation == "set" else []
        if waits:
            paths = paths_in(edit) if operation == "set" else [edit["path"]]
        if any(through(steps(path), spot) for path in paths for spot in late):
            result["path_changed"] = True
        if not waits:
            late += moved_spots(edit) if operation == "set" else [steps(edit["path"])]


def deletion_order(paths):
    """What is under another one goes before it, and Door~2 before Door~1, so every path keeps its meaning."""
    def key(index):
        return tuple((name, -number) for name, number in steps(paths[index])) + ((chr(0x10FFFF), 0),)
    return sorted(range(len(paths)), key=key)


def created_name(edit):
    """Both editors apply properties after the name, so a Name there wins."""
    name = edit.get("properties", {}).get("Name")
    return name if isinstance(name, str) else edit.get("name", edit["class"])


def parents_made_here(edits):
    """{edit: (earlier edit, names under it)} for a parent that this call creates. The place may already have an older
    instance at that path, so the path alone could mean the wrong one."""
    made, found = [], {}
    for index, edit in enumerate(edits):
        parent = steps(edit["parent"])
        for earlier, spot in reversed(made):
            if parent[:len(spot)] == spot:
                found[index] = earlier, names_of(edit["parent"])[len(spot):]
                break
        made.append((index, parent + ((created_name(edit), 1),)))
    return found


def made_as(parent, edit, path):
    """The names of a created instance, with the ~number that the editor gave it."""
    number = re.search(r"~[0-9]+$", str(path))
    return parent + [created_name(edit) + (number[0] if number else "")]


def name_parents(edits, under, results):
    """An edit that is still to be sent goes under what this call made, which its own parent does not name."""
    made = {}
    for index, (edit, result) in enumerate(zip(edits, results)):
        earlier, rest = under.get(index, (None, names_of(edit["parent"])))
        parent = rest if earlier is None else made[earlier] + rest if earlier in made else None
        if result["status"] in MADE:
            if parent is not None:
                made[index] = made_as(parent, edit, result["path"])
        elif earlier is not None and result["status"] in ("refused", "not_sent"):
            if parent is None:
                result["parent_edit"] = earlier
            elif parent != names_of(edit["parent"]):
                result.update(parent=parent, path=".".join([*parent, created_name(edit)]))


def named_here(written, read, spot):
    """How a path, its names_of and its steps, names what is created at `spot`: "plain", "unclear" when a ~number there
    may count from the place or from this list, or None."""
    last = len(spot) - 1
    if len(read) <= last or read[:last] != spot[:last]:
        return None
    matches = {written[last] == spot[last][0], read[last][0] == spot[last][0]}
    return "plain" if matches == {True} else "unclear" if True in matches else None


def unclear_here(edits):
    """(edit, field, earlier edit) of the first path that starts at an instance that this call creates and could mean
    another one: a parent with a ~number there, and every property."""
    made = []
    for index, edit in enumerate(edits):
        texts = texts_of(edit)
        paths = [("parent", edit["parent"], ("unclear",)),
                 *((f"properties.{name}", value, ("plain", "unclear")) for name, value in edit.get("properties", {}).items()
                   if valid_path(value) and name not in texts)]
        for field, path, wrong in paths:
            written, read = names_of(path), steps(path)
            for earlier, spot in made:
                if named_here(written, read, spot) in wrong:
                    return index, field, earlier
        made.append((index, steps(edit["parent"]) + ((created_name(edit), 1),)))
    return None


# --- the request ---

def edits_of(host, a, operation):
    """The checked list. Nothing was sent when this refuses."""
    def refuse(message):
        raise host.ToolError(f"{message} {mcp_route.NOT_SENT}")

    if "if_properties" in a:
        refuse("if_properties only applies to a single set_properties edit.")
    edits, fields = a["edits"], FIELDS[operation]
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS or not all(isinstance(e, dict) for e in edits):
        refuse(f"edits must be a list of 1 to {MAX_EDITS} objects with {', '.join(fields)}.")
    beside = {name: a[name] for name in fields if a.get(name) is not None}
    if inside := beside.keys() - set(SHARED[operation]):
        refuse(f"{', '.join(sorted(inside))} goes inside each of edits.")
    checked = []
    for index, edit in enumerate(edits):
        if "if_properties" in edit:
            refuse(f"edits[{index}].if_properties only applies to a single set_properties edit.")
        edit = {**beside, **{name: value for name, value in edit.items() if value is not None}}
        check_target(host, edit, f"edits[{index}]: ")
        if isinstance(edit.get("properties", {}), dict):
            edit = host.path_fields(edit)
        if unknown := edit.keys() - set(fields):
            refuse(f"edits[{index}] has unknown fields: {', '.join(sorted(unknown))}. It takes {', '.join(fields)}.")
        for name in fields:
            if name in edit:
                good = (valid_path(edit[name]) if name in ("path", "parent") else
                        isinstance(edit[name], dict if name == "properties" else str))
                if not good:
                    refuse(f"edits[{index}].{name} is not valid.")
            elif name in NEEDED[operation]:
                refuse(f"edits[{index}] needs {name}.")
        checked.append(edit)
    if operation == "set" and (pair := shifted(checked)):
        refuse(f"edits[{pair[0]}] renames or moves {shown(checked[pair[0]]['path'])}, which changes what a path in "
               f"edits[{pair[1]}] means. Put renames and moves last, the highest ~number first.")
    if operation == "create" and (found := unclear_here(checked)):
        text = f"edits[{found[0]}].{found[1]} names what edits[{found[2]}] creates, and "
        refuse(text + ("its ~number could count from the place or from this list. Put each child right after its parent "
                       "and name that one without a number, or create it in another call with the path that the result gives."
                       if found[1] == "parent" else
                       "the place can already have an older instance at that path. Create first, then set the reference with "
                       "the path that the result gives."))
    small_enough(refuse, checked)
    return checked


def paths_of(host, a):
    def refuse(message):
        raise host.ToolError(f"{message} {mcp_route.NOT_SENT}")

    paths = a["paths"]
    if isinstance(paths, list):
        paths = [host.instance_paths.normal(path) if isinstance(path, str) else path for path in paths]
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_EDITS or not all(map(valid_path, paths)):
        refuse(f"paths must be a list of 1 to {MAX_EDITS} instance paths.")
    if a.get("path") is not None:
        refuse("Give path or paths, not both.")
    small_enough(refuse, paths)
    return paths


def deletions(host, a):
    for path in a["paths"] if isinstance(a["paths"], list) else ():
        check_target(host, {"path": path})
    paths, seen = paths_of(host, a), {}
    for index, path in enumerate(paths):
        if (first := seen.setdefault(steps(path), index)) != index:
            raise host.ToolError(f"paths[{first}] and paths[{index}] are the same instance. {mcp_route.NOT_SENT}")
    return [{"path": path} for path in paths]


def small_enough(refuse, items):
    size = len(json.dumps(items, ensure_ascii=False))
    if size > MAX_CHARS:
        refuse(f"This list has {size} characters and one call takes {MAX_CHARS}. Split it.")


# --- reads ---

def with_properties(host, game, place, found, names, *, backend="auto", target="Edit", studio_id=None, pin=None):
    """The matches of a find with these properties, read from the same source right after it."""
    matches = found.get("results") if isinstance(found, dict) else None
    if not matches:
        return found
    if backend == "auto":
        backend = "saved" if found["source"] in (mcp_route.SAVED, mcp_route.EXPORT) else found["source"]

    def valid(match):
        if not isinstance(match, dict) or not valid_path(match.get("path")) or not isinstance(match.get("class"), str):
            return False
        if "path_segments" not in match:
            return all("\x00" not in name for name in names_of(match["path"]))
        parts = match["path_segments"]
        return (isinstance(parts, list) and valid_path(parts) and ".".join(parts) == match["path"]
                and all("\x00" not in name for name in parts))

    if not isinstance(matches, list) or not all(map(valid, matches)):
        raise host.ToolError("find_instances returned an invalid list of matches")
    asked = {"paths": [match.get("path_segments", match["path"]) for match in matches], "properties": names}
    # A repeat lookup must use the same inventory or Studio process, even for identical names and classes.
    expected = (pin or {}).get("view") if backend != "saved" else None
    if backend == mcp_route.STUDIO:
        studio_id = (pin or {}).get("studio_id", studio_id)
    try:
        read = mcp_route.read(host, game, place, "get", asked, backend=backend, target=target, studio_id=studio_id,
                              session=found.get("edit_session"), expected_view=expected, pin=pin)
    except host.ToolError as error:
        return {**found, "properties_error": f"{mcp_route.short(error)}. Another source was not used."}
    if (read["source"], read.get("version")) != (found["source"], found.get("version")):
        return {**found, "properties_error": "Another source answers now. Call it again."}
    for match, item in zip(matches, read["results"]):
        if "error" in item:
            match["error"] = item["error"]
        elif item.get("ambiguous"):
            match["error"] = "a saved file cannot tell same-named siblings apart"
        elif any(item.get(key) != match.get(key) for key in ("class", "name", "path")):
            match["error"] = "the place changed meanwhile"
        else:
            match["properties"] = item.get("properties")
    left = len(matches) - len(read["results"])
    return {**found, **({"without_properties": left, "properties_note": "The answer was full or late for the last "
                         "matches. Ask with fewer properties or a lower limit."} if left else {})}


# --- the edits ---

def write(host, game, place, operation, edits, *, backend="auto"):
    """The results keep the order of `edits`. So do the edits, except deletions, whose order keeps every path true."""
    if operation not in ("set", "create", "delete"):
        raise host.ToolError(f"Only set, create and delete accept a batch. {mcp_route.NOT_SENT}")
    order = deletion_order([edit["path"] for edit in edits]) if operation == "delete" else list(range(len(edits)))
    under = parents_made_here(edits) if operation == "create" else {}
    results = [{"status": "not_sent", "path": where(operation, edit)} for edit in edits]

    def observer():
        stopped = to_observer(host, game, place, operation, edits, order, under, results)
        return mcp_route.OBSERVER, stopped, undo_steps.offer(host, game, place, results), None, None

    def studio(source, view):
        stopped, one_step, request = to_studio(host, game, place, operation, edits, order, under, results, source, view)
        return source, stopped, (None, STUDIO_UNDO if one_step else ""), request, one_step

    source, stopped, undo, request, one_step = mcp_route.write_via(
        host, game, place, operation, backend, observer, studio)
    if operation == "create":
        name_parents(edits, under, results)
    else:
        mark_changed_paths(operation, edits, order, results, source)
    answer = verdict(results, source, stopped, undo, request)
    if one_step is not None:
        answer["undo_step"] = one_step
    return answer


def where(operation, edit):
    if operation != "create":
        return shown(edit["path"])
    return ".".join([*names_of(edit["parent"]), created_name(edit)])


def to_observer(host, game, place, operation, edits, order, under, results):
    """One request for each edit. Returns why the list stopped, or None. An error that proves that nothing left at all
    is raised, as in a call with one edit."""
    made, left, until = {}, False, time.monotonic() + mcp_route.BATCH_SECONDS
    for index in order:
        if left and time.monotonic() >= until:
            return f"This call had {mcp_route.BATCH_SECONDS} s for its edits."
        fields = dict(edits[index])
        if index in under:
            earlier, rest = under[index]
            if earlier not in made:
                results[index].update(status="refused",
                                      error=f"edits[{earlier}] was not made, and this one goes under it")
                continue
            fields["parent"] = made[earlier] + rest
        try:
            answer = mcp_route.to_observer(host, game, place, operation, fields)
        except host.ToolError as error:
            status = outcome(error, host)
            if status not in ("refused", "unknown"):
                if not left:
                    raise
                return mcp_route.short(error) + "."
            left = True
            results[index].update(status=status, error=mcp_route.reason(error))
            if status == "unknown":
                return f"The result of {results[index]['path']} is unknown."
            continue
        except Exception as error:  # what already left must still be reported
            if not left:
                raise
            results[index].update(status="unknown", error=f"{type(error).__name__}: {mcp_route.reason(error)}")
            return f"The result of {results[index]['path']} is unknown."
        left = True
        results[index] = kept(answer, results[index]["path"])
        if results[index]["status"] == "session_ended":
            return "The Team Create session ended."
        if operation == "create":
            made[index] = made_as(names_of(fields["parent"]), fields, results[index]["path"])
    return None


def first_batch(delivery):
    """What the observer says of the one batch of a write. An older one says less of it."""
    batches = delivery.get("batches") if isinstance(delivery, dict) else None
    return batches[0] if isinstance(batches, list) and batches and isinstance(batches[0], dict) else {}


def still_leaving(delivery):
    batch = first_batch(delivery)
    queued, left = batch.get("queued"), batch.get("left")
    return type(queued) is int and type(left) is int and left < queued


def kept(answer, path):
    """One result without what every other one repeats."""
    if not isinstance(answer, dict):
        return {"status": "unconfirmed", "path": path}
    delivery = answer.get("delivery")
    status = delivery.get("status") if isinstance(delivery, dict) else None
    said = {**(delivery if isinstance(delivery, dict) else {}), **first_batch(delivery)}
    item = {"status": status or "unconfirmed", "path": path,
            **{name: answer[name] for name in KEPT if answer.get(name) not in (None, [])},
            **{name: said[name] for name in ("first_error", "not_left", "end_reason") if said.get(name)}}
    warnings = [text for text in answer.get("warnings") or [] if not str(text).startswith(USUAL)]
    return {**item, "warnings": warnings} if warnings else item


def to_studio(host, game, place, operation, edits, order, under, results, source, view):
    """All of them in one script. Without a valid answer all of them are unknown, which is raised."""
    batch = []
    for index in order:
        item = {**edits[index], "number": index}
        if index in under:
            item["under"], item["rest"] = under[index]
        batch.append(item)
    answer = mcp_route.write_studio(host, game, place, operation, {"batch": batch}, backend=source, view=view)
    request = answer.get("instance_request_id") if source == mcp_route.PLUGIN else None
    try:
        entries = mcp_route.entries_of(answer, operation, len(order))
    except ValueError as error:
        raise mcp_route.unknown(host, game, place, error, request) from error
    stopped = None
    for index, entry in zip(order, entries):
        if entry["ok"]:
            result = {name: entry["result"][name] for name in KEPT if entry["result"].get(name) not in (None, [], {})}
            results[index].update(status="applied_in_studio", **result)
        elif entry.get("restored") is True:
            results[index].update(status="refused", error=str(entry.get("error"))[:300])
        else:
            results[index].update(status="unknown", error=str(entry.get("error"))[:300])
            stopped = f"The result of {results[index]['path']} is unknown."
    if len(entries) < len(order) and stopped is None:
        raise mcp_route.unknown(host, game, place, ValueError("its answer did not have every result"), request)
    if any(result["status"] in ("applied_in_studio", "unknown") for result in results):
        host.LIVE_EDITS[(str(game.root), place)] = time.time()
    return stopped, answer.get("undo_step") is True, request


def verdict(results, source, stopped, undo=(None, ""), request=None):
    """`undo` is the id and the steps of this call in the observer, or None, and what the note says of taking it back."""
    counts = collections.Counter(result["status"] for result in results)
    unverified = any("unverified_properties" in result for result in results)
    whole = "sent" if source == mcp_route.OBSERVER else "applied_in_studio"
    if counts["unknown"]:
        status, note = "unknown", UNKNOWN_NOTE + MIXED_NOTE
    elif counts["session_ended"]:
        status, note = "session_ended", ENDED_NOTE + MIXED_NOTE
    elif set(counts) == {"not_needed"}:
        status, note = "not_needed", SAME_NOTE
    elif set(counts) <= {whole, "not_needed"}:
        status, note = whole, SENT_NOTE if source == mcp_route.OBSERVER else mcp_route.STUDIO_NOTE
    elif any(counts[name] for name in MADE):
        status, note = "partial", MIXED_NOTE
    else:
        status, note = "failed", MIXED_NOTE
    if counts["not_needed"] and status != "not_needed":
        note += SOME_SAME
    if counts["unconfirmed"]:
        note += LEAVING_NOTE
    if any("parent" in result for result in results):
        note += PARENT_NOTE
    if any("parent_edit" in result for result in results):
        note += PARENT_EDIT_NOTE
    if any(counts[name] for name in MADE):
        note += undo[1]
    if any("path_changed" in result for result in results):
        note += (" A later rename, move or deletion changed what the paths with path_changed mean: find those instances "
                 "again before the next call.")
    if unverified:
        note += " Some properties read back differently: see unverified_properties."
    answer = {"ok": status in ("applied_in_studio", "not_needed") and not unverified, "source": source,
              "delivery": {"status": status, "retry_safe": False}, "server_confirmed": False,
              "counts": dict(counts), **({"instance_request_id": request} if request else {}),
              **({"stopped": stopped} if stopped else {}),
              **({"undo": undo[0]} if undo[0] else {}), "note": note.strip()}
    if status == "unknown":
        answer.update(mcp_route.UNKNOWN_DETAILS)
    return {**answer, "results": results}
