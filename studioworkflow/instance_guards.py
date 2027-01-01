"""Checks shared by MCP and the bridge for Studio instance requests and replies."""

import re

from . import instance_paths


def _text(value):
    return isinstance(value, str) and bool(value) and not re.search(r"[\x00\ud800-\udfff]", value)


def valid_reply(reply):
    if not isinstance(reply, dict):
        return False
    if reply.get("ok") is True:
        result = reply.get("result")
        return (isinstance(result, dict) and "error" not in reply and "restored" not in reply
                and not {"ok", "error", "restored", "delivery", "local_ok", "server_confirmed", "save_confirmed",
                         "instance_request_id", "retry_safe"} & result.keys())
    return (reply.get("ok") is False and "result" not in reply and _text(reply.get("error"))
            and type(reply.get("restored", False)) is bool)


def _clone(result):
    for key in ("name", "class", "cloned_from"):
        if not _text(result.get(key)):
            return False
    if "descendants" not in result or result.get("children", 0) > result["descendants"]:
        return False
    for key in ("path", "cloned_from"):
        if key + "_segments" in result:
            names = result[key + "_segments"]
            if (not isinstance(names, list) or not names or not all(map(_text, names))
                    or ".".join(names) != result[key]):
                return False
    # Two different paths can have the same dotted spelling when a name contains a dot.
    if "path_segments" in result and "cloned_from_segments" in result:
        return result["path_segments"] != result["cloned_from_segments"]
    return result["path"] != result["cloned_from"]


def identified(operation, result):
    """Each successful write identifies its instance, including the members of a batch."""
    if not isinstance(result, dict) or "results" in result:
        return False
    if ("deleted" in result) != (operation == "delete"):
        return False
    for count in ("descendants", "children"):
        if count in result and (type(result[count]) is not int or result[count] < 0):
            return False
    path = result.get("deleted" if operation == "delete" else "path")
    for field in ("changed", "unverified_properties"):
        names = result.get(field, [])
        if field == "changed" and names == {}:  # Lune encodes an empty list this way
            continue
        if not isinstance(names, list) or not all(map(_text, names)):
            return False
    return (_text(path) and type(result.get("undo_step", False)) is bool and (operation != "clone" or _clone(result)))


def names_of(path):
    if not isinstance(path, str):
        return list(path)
    text = re.sub(r"^game(\.|$)", "", instance_paths.trimmed(path))
    return text.split(".") if text else []


def steps(path):
    """((name, number), ...) as both editors read a path: Door~2 is the second child with that name, Door the first."""
    found = []
    for name in names_of(path):
        numbered = re.fullmatch(r"(.*)~([0-9]+)", name, re.DOTALL)
        found.append((numbered[1], max(int(numbered[2]), 1)) if numbered else (name, 1))
    return tuple(found)


def check_clone(fields):
    """Validate the same selectors before choosing an editor and at the plugin queue boundary."""
    if "name" in fields and not _text(fields["name"]):
        raise ValueError("clone_instance needs a valid name")
    for key in ("path", "parent"):
        if key == "parent" and key not in fields:
            continue
        value = fields.get(key)
        if isinstance(value, str):
            if instance_paths.script_file(value):
                raise ValueError(f"clone_instance {key} must name an instance, not a script file")
            value = names_of(instance_paths.normal(value))
        if (not isinstance(value, list) or not value or not all(map(_text, value))
                or any(not name or index >= 2**53 for name, index in steps(value))):
            raise ValueError(f"clone_instance needs a valid {key}")


def accepts_clone(result, fields):
    """A copy can add an ordinal to the original path, but cannot change its name, parent or earlier ordinal."""
    if not identified("clone", result):
        return False
    try:
        old = steps(result.get("cloned_from_segments", result["cloned_from"]))
        new = steps(result.get("path_segments", result["path"]))
        return (bool(old) and bool(new) and old == steps(fields["path"]) and new != old
                and new[:-1] == (steps(fields["parent"]) if fields.get("parent") is not None else old[:-1])
                and new[-1][0] == result["name"] == fields.get("name", old[-1][0]))
    except (ValueError, KeyError, TypeError):
        return False


def check_name(name):
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("expected a nonempty property name without NUL")
    if name.casefold() in ("source", "scriptguid", "linkedsource"):
        raise ValueError("edit the script file in studio/<place>/Files to preserve conflict checks and identity")
    if name.casefold() in ("parent", "name") and name not in ("Parent", "Name"):
        raise ValueError("use the exact property name, Parent or Name")


def check_if_properties(value):
    """Luau drops JSON nulls, which would silently remove a condition."""
    def valid(item):
        if isinstance(item, dict):
            return all(isinstance(key, str) and valid(child) for key, child in item.items())
        if isinstance(item, list):
            return all(map(valid, item))
        # Above this range Luau can read two adjacent integers as the same double.
        return isinstance(item, (str, bool)) or type(item) in (int, float) and abs(item) < 2**53

    if not isinstance(value, dict) or not value:
        raise ValueError("if_properties must be a nonempty object of property names and expected values")
    for name in value:
        try:
            check_name(name)
        except ValueError as error:
            raise ValueError(f"if_properties: {error}") from error
    try:
        if valid(value):
            return
    except RecursionError:
        pass
    raise ValueError("if_properties needs JSON values without nulls and with numbers strictly between -2^53 and 2^53")
