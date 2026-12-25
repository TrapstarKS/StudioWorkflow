"""Several edits of one kind in one call of set_properties, create_instance or delete_instance. The observer takes them
one by one, the open Studio all at once as one undo step. Every edit has its own status, none leaves twice, and none
leaves after one whose result is unknown."""

from __future__ import annotations

import collections
import json
import re
import time
import urllib.error

from . import mcp_route


MAX_EDITS = 100
MAX_CHARS = 200_000  # of the whole list
FIELDS = {"set": ("path", "properties"), "create": ("parent", "class", "name", "properties", "source")}
SHARED = {"set": ("properties",), "create": ("parent", "class", "properties")}  # beside edits: the default of each one
NEEDED = {"set": ("path", "properties"), "create": ("parent", "class")}
KEPT = ("path", "file", "descendants", "unverified_properties", "not_replicated", "scripts")
# The observer adds this to every edit that left. The note of the call says it once.
USUAL = "Delivery and save are unconfirmed"
MADE = ("sent", "partial", "unconfirmed", "not_needed", "applied_in_studio")
SENT_NOTE = ("Every edit was made in this observer's copy and sent. ok stays false only because Team Create acknowledges "
             "no instance change. Read them back (get_instance with paths) before relying on them and do not repeat the "
             "call.")
MIXED_NOTE = ("Each result has its own status. refused changed nothing: correct it and send only that one. not_sent never "
              "left: send only those. Never send the others again.")
UNKNOWN_NOTE = ("One edit left and no valid answer came back, so it may have been made or not. Nothing was sent after it. "
                "Read it back with get_instance before any other edit and do not repeat it. ")
ENDED_NOTE = ("The Team Create session ended during the last edit that left, so what the place kept of it is unknown. Call "
              "status and read it back once the observer is live again. ")
UNDO = {mcp_route.OBSERVER: " undo with steps takes them back, the last one first.",
        mcp_route.STUDIO: " One Ctrl+Z in Studio undoes them all."}


# --- paths ---

def names_of(path):
    if not isinstance(path, str):
        return list(path)
    text = re.sub(r"^game(\.|$)", "", path.strip())
    return text.split(".") if text else []


def steps(path):
    """((name, number), ...) as both editors read a path: Door~2 is the second child with that name, Door the first."""
    found = []
    for name in names_of(path):
        numbered = re.fullmatch(r"(.*)~([0-9]+)", name, re.DOTALL)
        found.append((numbered[1], max(int(numbered[2]), 1)) if numbered else (name, 1))
    return tuple(found)


def valid_path(value):
    return isinstance(value, str) and bool(value.strip()) or (
        isinstance(value, list) and bool(value) and all(isinstance(name, str) for name in value))


def shown(path):
    return path if isinstance(path, str) else ".".join(path)


def through(path, spot):
    """Whether this path means the child at `spot`, one of its later same-named siblings, or something under them."""
    last = len(spot) - 1
    return (0 <= last < len(path) and path[:last] == spot[:last] and path[last][0] == spot[last][0]
            and path[last][1] >= spot[last][1])


def shifted(edits):
    """(edit, later one) where a rename or a move changes which instance the later path means, or None."""
    for index, edit in enumerate(edits):
        changed, old = edit["properties"], steps(edit["path"])
        if not old or not changed.keys() & {"Name", "Parent"}:
            continue
        parent = steps(changed["Parent"]) if valid_path(changed.get("Parent")) else old[:-1]
        new = parent + ((str(changed.get("Name", old[-1][0])), 1),)
        for later in range(index + 1, len(edits)):
            asked = [edits[later]["path"], edits[later]["properties"].get("Parent")]
            if any(through(steps(path), spot) for path in asked if valid_path(path) for spot in (old, new)):
                return index, later
    return None


def deletion_order(paths):
    """What is under another one goes before it, and Door~2 before Door~1, so every path keeps its meaning."""
    def key(index):
        return tuple((name, -number) for name, number in steps(paths[index])) + ((chr(0x10FFFF), 0),)
    return sorted(range(len(paths)), key=key)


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
        made.append((index, parent + ((edit.get("name") or edit["class"], 1),)))
    return found


# --- the request ---

def edits_of(host, a, operation):
    """The checked list. Nothing was sent when this refuses."""
    def refuse(message):
        raise host.ToolError(f"{message} {mcp_route.NOT_SENT}")

    edits, fields = a["edits"], FIELDS[operation]
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS or not all(isinstance(e, dict) for e in edits):
        refuse(f"edits must be a list of 1 to {MAX_EDITS} objects with {', '.join(fields)}.")
    beside = {name: a[name] for name in fields if a.get(name) is not None}
    if inside := beside.keys() - set(SHARED[operation]):
        refuse(f"{', '.join(sorted(inside))} goes inside each of edits.")
    checked = []
    for index, edit in enumerate(edits):
        edit = {**beside, **{name: value for name, value in edit.items() if value is not None}}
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
        refuse(f"edits[{pair[0]}] renames or moves {shown(checked[pair[0]]['path'])}, which changes what the path of "
               f"edits[{pair[1]}] means. Put renames and moves last, the highest ~number first.")
    small_enough(refuse, checked)
    return checked


def paths_of(host, a):
    def refuse(message):
        raise host.ToolError(f"{message} {mcp_route.NOT_SENT}")

    paths = a["paths"]
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_EDITS or not all(map(valid_path, paths)):
        refuse(f"paths must be a list of 1 to {MAX_EDITS} instance paths.")
    if a.get("path") is not None:
        refuse("Give path or paths, not both.")
    small_enough(refuse, paths)
    return paths


def deletions(host, a):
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

def with_properties(host, game, place, found, names):
    """The matches of a find with these properties, read from the same source right after it."""
    matches = found.get("results") if isinstance(found, dict) else None
    if not matches:
        return found
    asked = {"paths": [match["path"] for match in matches], "properties": names}
    try:
        read = mcp_route.read(host, game, place, "get", asked)
    except host.ToolError as error:
        return {**found, "properties_error": mcp_route.short(error)}
    if (read["source"], read.get("version")) != (found["source"], found.get("version")):
        return {**found, "properties_error": "Another source answers now. Call it again."}
    for match, item in zip(matches, read["results"]):
        if "error" in item:
            match["error"] = item["error"]
        elif item.get("ambiguous"):
            match["error"] = "a saved file cannot tell same-named siblings apart"
        elif item.get("class") != match["class"]:
            match["error"] = "the place changed meanwhile"
        else:
            match["properties"] = item.get("properties")
    left = len(matches) - len(read["results"])
    return {**found, **({"without_properties": left, "properties_note": "The answer was full or late for the last "
                         "matches. Ask with fewer properties or a lower limit."} if left else {})}


# --- the edits ---

def write(host, game, place, operation, edits):
    """`edits` leave in this order, except that deletions keep the meaning of every path. Results keep it always."""
    order = deletion_order([edit["path"] for edit in edits]) if operation == "delete" else list(range(len(edits)))
    under = parents_made_here(edits) if operation == "create" else {}
    results = [{"status": "not_sent", "path": where(operation, edit)} for edit in edits]
    try:
        stopped = to_observer(host, game, place, operation, edits, order, under, results)
        source = mcp_route.OBSERVER
    except host.NotLive as error:  # raised before anything is sent
        if not isinstance(game, host.Game):
            raise
        stopped, undo = to_studio(host, game, place, operation, edits, order, under, results, error)
        return verdict(results, mcp_route.STUDIO, stopped, undo)
    return verdict(results, source, stopped, True)


def where(operation, edit):
    if operation != "create":
        return shown(edit["path"])
    return ".".join([*names_of(edit["parent"]), edit.get("name") or edit["class"]])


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
            answer = host.live_write(game, place, operation, **fields)
        except host.ToolError as error:
            status = outcome(error)
            if status == "not_sent":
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
            name = edits[index].get("name") or edits[index]["class"]
            number = re.search(r"~[0-9]+$", str(results[index]["path"]))
            made[index] = names_of(fields["parent"]) + [name + (number[0] if number else "")]
    return None


def outcome(error):
    """What an error of the observer's API proves about the edit."""
    if getattr(error, "details", None) == mcp_route.UNKNOWN_DETAILS:
        return "unknown"
    cause = error.__cause__
    if not isinstance(cause, urllib.error.HTTPError):
        return "not_sent"  # refused here, before the request
    said = str(error).casefold()
    if cause.code == 400 and mcp_route.NOT_STARTED not in said and "observer is read-only" not in said:
        return "refused"
    return "not_sent" if cause.code in (400, 401, 503) else "unknown"


def kept(answer, path):
    """One result without what every other one repeats."""
    if not isinstance(answer, dict):
        return {"status": "unconfirmed", "path": path}
    delivery = answer.get("delivery")
    status = delivery.get("status") if isinstance(delivery, dict) else None
    item = {"status": status or "unconfirmed", "path": path,
            **{name: answer[name] for name in KEPT if answer.get(name) not in (None, [])}}
    warnings = [text for text in answer.get("warnings") or [] if not str(text).startswith(USUAL)]
    return {**item, "warnings": warnings} if warnings else item


def to_studio(host, game, place, operation, edits, order, under, results, absent):
    """All of them in one script. Without a valid answer all of them are unknown, which is raised."""
    batch = []
    for index in order:
        item = {**edits[index], "number": index}
        if index in under:
            item["under"], item["rest"] = under[index]
        batch.append(item)
    answer = mcp_route.write_studio(host, game, place, operation, {"batch": batch}, absent)
    entries = answer.get("results")
    if (not isinstance(entries, list) or not 1 <= len(entries) <= len(order) or not all(
            isinstance(entry, dict) and (isinstance(entry.get("result"), dict) if entry.get("ok") is True else
                                         entry.get("ok") is False) for entry in entries)):
        raise mcp_route.unknown(host, game, place, ValueError("its answer did not have the results"))
    stopped = None
    for index, entry in zip(order, entries):
        if entry["ok"]:
            result = {name: entry["result"][name] for name in KEPT if entry["result"].get(name) not in (None, [])}
            results[index].update(status="applied_in_studio", **result)
        elif entry.get("restored") is True:
            results[index].update(status="refused", error=str(entry.get("error"))[:300])
        else:
            results[index].update(status="unknown", error=str(entry.get("error"))[:300])
            stopped = f"The result of {results[index]['path']} is unknown."
    if len(entries) < len(order) and stopped is None:
        raise mcp_route.unknown(host, game, place, ValueError("its answer did not have every result"))
    if any(result["status"] in ("applied_in_studio", "unknown") for result in results):
        host.LIVE_EDITS[(str(game.root), place)] = time.time()
    return stopped, answer.get("undo_step") is True


def verdict(results, source, stopped, undo):
    counts = collections.Counter(result["status"] for result in results)
    unverified = any("unverified_properties" in result for result in results)
    whole = "applied_in_studio" if source == mcp_route.STUDIO else "sent"
    if counts["unknown"]:
        status, note = "unknown", UNKNOWN_NOTE + MIXED_NOTE
    elif counts["session_ended"]:
        status, note = "session_ended", ENDED_NOTE + MIXED_NOTE
    elif set(counts) == {whole}:
        status, note = whole, mcp_route.STUDIO_NOTE if source == mcp_route.STUDIO else SENT_NOTE
    elif any(counts[name] for name in MADE):
        status, note = "partial", MIXED_NOTE
    else:
        status, note = "failed", MIXED_NOTE
    if undo and any(counts[name] for name in MADE):
        note += UNDO[source]
    if unverified:
        note += " Some properties read back differently: see unverified_properties."
    answer = {"ok": status == "applied_in_studio" and not unverified, "source": source,
              "delivery": {"status": status, "retry_safe": False}, "server_confirmed": False,
              "counts": dict(counts), **({"stopped": stopped} if stopped else {}), "note": note.strip()}
    if status == "unknown":
        answer.update(mcp_route.UNKNOWN_DETAILS)
    return {**answer, "results": results}


# --- undo ---

def take_back(host, game, place, action, steps):
    """`steps` undos or redos, one request each. It ends at the first one that did not leave whole."""
    if isinstance(steps, float) and steps.is_integer():
        steps = int(steps)
    if type(steps) is not int or not 1 <= steps <= MAX_EDITS:
        raise host.ToolError(f"steps must be an integer from 1 to {MAX_EDITS}. {mcp_route.NOT_SENT}")
    said, done, stopped = {"undo": "undone", "redo": "redone"}[action], [], None
    until, last = time.monotonic() + mcp_route.BATCH_SECONDS, {}
    for _ in range(steps):
        if done and time.monotonic() >= until:
            stopped = f"This call had {mcp_route.BATCH_SECONDS} s."
            break
        try:
            last = host.live_write(game, place, action)
        except host.ToolError as error:
            if not done:
                raise
            stopped = mcp_route.short(error) + "."
            if outcome(error) == "unknown":
                last = {**last, "ok": False, **mcp_route.UNKNOWN_DETAILS}
            break
        done.append(last.get(said))
        if (last.get("delivery") or {}).get("status") in ("partial", "failed", "session_ended"):
            stopped = "The last one did not leave whole: see warnings and delivery."
            break
    return {**last, said: done, "steps": len(done), **({"stopped": stopped} if stopped else {}),
            "source": mcp_route.OBSERVER}
