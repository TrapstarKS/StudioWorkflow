"""What Studio answered when it refused a call, and the windows of its list that cannot be identified."""

import re

from .studio_session import EDITS, _PRIVATE_FIELD


LIMIT = 700  # characters of a refusal
_ORIGIN = re.compile(r"(?:sabuiltin_\S+?:\d+: )+")  # the Studio assistant's own frames, before the message
_DIALOGS = "Inspect the selected Studio and its dialogs."


def reason(text):
    """The message without Studio's own frames, bounded, or "". A line that may hold a credential is left out."""
    if not isinstance(text, str):
        return ""
    lines = [" ".join(line.split()) for line in _ORIGIN.sub("", text).splitlines()]
    said = "\n".join("[redacted]" if _PRIVATE_FIELD.search(line) else line for line in lines if line)
    said = "".join(char for char in said if char == "\n" or char.isprintable())
    return said if len(said) <= LIMIT else said[:LIMIT].rstrip() + "..."


_NO_ANSWER = re.compile(r"timed? ?out|(connection|studio|session)[^.]{0,40}(closed|lost|disconnected)|before a response", re.I)
READS = ("list_roblox_studios", "get_studio_state", "get_console_output", "search_game_tree", "inspect_instance", "script_read",
         "script_search", "script_grep", "screen_capture")


def protocol_error(name, message):
    """What a JSON-RPC error says, or "" when it only says that there was one. A state read keeps to the dialogs."""
    found = re.fullmatch(r"StudioMCP tools/call(?: \(-?\d+\))?: (.+)", message, re.S)
    return found[1] if found and name != "get_studio_state" else ""


def refusal(name, text):
    """(message, details) of a tool that answered with an error. Saving and closing keep to the dialogs: their
    result comes from the saved version."""
    said = "" if name in ("save_place", "close_place") else reason(text)
    if not said:
        return f"Studio rejected the request. {_DIALOGS}", None
    if name == "execute_luau" and _ORIGIN.search(text):  # a call that Studio turned away before it ran has no frame
        return (f"The code failed in Studio: {said}\nWhat it did before the error stays done.",
                {"code": "studio_script_error",
                 "action": "Read back what the code may have changed, correct it and send the corrected code once."})
    if _NO_ANSWER.search(said) and name not in READS:
        return (f"Studio did not answer {name} in time: {said}\nIt may have been done.",
                {"code": "delivery_unknown", "action": "Read back what it changes in Studio. Do not repeat it before that."})
    first = "Read back what it may have changed before sending it again. " if name in EDITS else ""
    return (f"Studio refused {name}: {said}",
            {"code": "studio_refused",
             "action": f"{first}Correct the arguments. studio_tools(tool={name!r}) has the schema."})


def unidentified(row, error):
    """A listed window that failed its identity checks, with nothing of it that was not checked."""
    shown = {}
    key = row.get("id")
    if isinstance(key, str) and 0 < len(key) <= 128 and key == key.strip() and key.isprintable():
        shown["id"] = key
    if type(row.get("responsive")) is bool:
        shown["responsive"] = row["responsive"]
    return {**shown, "unidentified": str(error)}


UNIDENTIFIED_NOTE = ("A window with unidentified has no verified place and takes no edit. One without a place ID and a "
                     "name is often still opening: the others work meanwhile with their own arguments.studio_id.")
