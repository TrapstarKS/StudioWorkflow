"""The games this user has opened, in the user's own StudioWorkflow folder: {folder: game folder}. A folder that is no
game names the one that setup linked to it, and a game names itself."""

from contextlib import suppress
import json
import os
from pathlib import Path
import tempfile


def workspace_memory_file() -> Path:
    if os.environ.get("STUDIOWORKFLOW_WORKSPACE_MEMORY"):
        return Path(os.environ["STUDIOWORKFLOW_WORKSPACE_MEMORY"])
    from .installation import user_home
    return user_home() / ".studioworkflow" / "workspaces.json"


def read_memory():
    """None for a file that is there and cannot be read: one new entry must not take the place of all it holds."""
    try:
        known = json.loads(workspace_memory_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return known if isinstance(known, dict) else None


def workspace_memory():
    return read_memory() or {}


def remembered_workspace(start: Path):
    """Lets a restarted server started from a non-game folder (a hub) find the game that setup bound to it."""
    folder = workspace_memory().get(str(start))
    return Path(folder) if folder and (Path(folder) / "studio-workflow.json").is_file() else None


def remember_workspace(start: Path, folder: Path, *, blocking=True):
    from .bridge import atomic_write, lock_file
    try:
        memory = workspace_memory_file()
        memory.parent.mkdir(parents=True, exist_ok=True)
        with memory.with_name(f".{memory.name}.lock").open("a+b") as stream:
            lock_file(stream, blocking=blocking)
            known = read_memory()
            if known is None and not blocking:  # only setup, which someone asked for, replaces a broken file
                return
            known = known or {}
            if known.get(str(start)) != str(folder):
                atomic_write(memory, json.dumps({**known, str(start): str(folder)}, indent=1, sort_keys=True))
    except (OSError, ValueError):
        pass  # setup and the bridge work without it


def remember_game(root: Path):
    """A game whose bridge runs is listed by `projects list` from then on. One in the temporary folder is a test."""
    with suppress(OSError, ValueError, RuntimeError):  # a bridge starts without it
        root = Path(root).resolve()
        if not os.environ.get("STUDIOWORKFLOW_WORKSPACE_MEMORY") and root.is_relative_to(Path(tempfile.gettempdir()).resolve()):
            return
        if workspace_memory().get(str(root)) != str(root):
            remember_workspace(root, root, blocking=False)  # else at the next start
