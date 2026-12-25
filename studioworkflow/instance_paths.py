"""Instance paths as people write them, and what a path that leads nowhere could have meant."""

import difflib
from pathlib import Path
import re
from urllib.parse import unquote


SERVICES = ("Workspace", "Players", "Lighting", "MaterialService", "ReplicatedFirst", "ReplicatedStorage",
            "ServerScriptService", "ServerStorage", "StarterGui", "StarterPack", "StarterPlayer", "Teams", "SoundService",
            "TextChatService", "Chat", "LocalizationService", "TestService")
_CALL = re.compile(r"""\A(?:game:GetService\(\s*["'](\w+)["']\s*\)|workspace)(?=\.|/|\Z)""")
_SCRIPT_FILE = re.compile(r"(?:\.(?:server|client|local|legacy|plugin))?\.luau\Z")
MISSING = re.compile(r'(?:\A|: )(?P<parent>[^:\n]*?) has no child named "(?P<name>.*?)"')
FILE_MISSING = re.compile(r'(?:\A|\ASaved copy: )no instance named "(?P<name>.*?)" under (?P<parent>.*?)'
                          r'(?:\. Observer: .*)?\Z', re.S)
SHOWN = 12  # names in a hint
LISTED = 1000  # children compared


def trimmed(path):
    """Text without the spaces around it, except those that end the name of an instance: Workspace["Map "] is not
    Workspace.Map. The place, a service and a script file end in none."""
    text = path.strip()
    below = re.search(r"[./]", text.removeprefix("game/").removeprefix("game."))
    return path.lstrip() if below and not ("/" in text and _SCRIPT_FILE.search(text)) else text


def normal(path):
    """A path in the form of a script file, ReplicatedStorage/Shared/Config.luau, as the names it stands for, and
    game:GetService("X") or workspace as the service. Only a path whose first name could not be one is changed, so
    an instance with a slash in its name keeps it. One that ends with a space becomes its names too, because both
    editors trim a text."""
    if not isinstance(path, str):
        return path
    text = _CALL.sub(lambda found: found[1] or "Workspace", trimmed(path))
    names = text.removeprefix("game/").removeprefix("game.").strip("/").split("/")
    if len(names) < 2 or names[0] not in SERVICES or not all(names):
        return text if text == text.rstrip() else text.removeprefix("game.").split(".")
    stem = _SCRIPT_FILE.sub("", names[-1])
    if stem and stem != names[-1]:  # a file path holds the unsafe characters of a name percent-encoded
        names = [unquote(name) for name in (*names[:-1], stem)]
    return names


def script_file(path):
    """The dotted path of the instance that a script file stands for, or None for any other path. The first of the
    siblings with one name answers to it, which can be a folder, so an edit does not take the file for the instance."""
    text = str(path).strip()
    return dotted(text) if isinstance(normal(text), list) and _SCRIPT_FILE.search(text) else None


def dotted(path):
    """The same for a reader that takes only text. It joins the names itself, dots included."""
    path = normal(path)
    return ".".join(path) if isinstance(path, list) else path


def near(name, names):
    """The names most like this one, best first."""
    folded = {}
    for one in names:
        folded.setdefault(one.casefold(), one)
    low = name.casefold()
    found = [low] if low in folded else []
    found += [one for one in folded if one != low and (low in one or one in low and len(one) > 3)]
    found += [one for one in difflib.get_close_matches(low, folded, 5, 0.6) if one not in found]
    return [folded[one] for one in found[:5]]


def hint(parent, name, names, truncated=False):
    """One sentence about what is there instead."""
    parent = "The top level" if parent == "the file root" else parent
    if not names:
        return f"{parent} has no children."
    alike = near(name, names)
    if alike:
        return f"Close names there: {', '.join(alike)}."
    unique = list(dict.fromkeys(names))
    shown = ", ".join(unique[:SHOWN])
    more = f" and {'more' if truncated else f'{len(unique) - SHOWN} more'}" if len(unique) > SHOWN or truncated else ""
    return f"{parent} has: {shown}{more}."


def explained(message, children):
    """The refusal with that sentence, or None when it is about something else. children(parent) lists the names
    there and whether the list was cut, and may fail: the refusal alone is still the answer."""
    found = MISSING.search(message) or FILE_MISSING.search(message)
    if not found:
        return None
    parent, name = found["parent"], found["name"]
    root = parent in ("game", "the file root")
    try:
        names, truncated = (list(SERVICES), True) if parent == "game" else children("" if root else parent)
    except Exception:  # a hint never replaces the refusal
        return None
    if parent == "game" and not near(name, names):
        return None
    return f"{message.rstrip('.')}. {hint(parent, name, names, truncated)}"


def missing_file(path, suffixes=(".rbxl", ".rbxlx", ".rbxm", ".rbxmx")):
    """What is in the folder of a file that is not there: close names, or the newest files."""
    path = Path(path)
    text = f"No place file {path}."
    folder = path.parent
    try:
        if not folder.is_dir():
            while folder != folder.parent and not folder.is_dir():
                folder = folder.parent
            return f"{text} The folder is missing too: {folder} is the last one that exists."
        files = {one.name: one.stat().st_mtime for one in folder.iterdir()
                 if one.suffix.lower() in suffixes and one.is_file()}
    except OSError:
        return text
    if not files:
        return f"{text} {folder} has no place or model file."
    newest = sorted(files, key=files.get, reverse=True)
    alike = [name for name in difflib.get_close_matches(path.name, newest, 3, 0.6)]
    return f"{text} {'Close names' if alike else 'Newest'} in that folder: {', '.join(alike or newest[:3])}."
