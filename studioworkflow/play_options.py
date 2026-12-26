"""Host options for a new Play. These fields stay out of the native request."""

from pathlib import PureWindowsPath
import re


FIELDS = ("worker", "task", "queue_wait", "baseline", "sheet", "save_report", "script_root", "create_folders")
TASK_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
REPORT_PATTERN = r"[a-f0-9]{32}"


def options(a):
    return {key: a[key] for key in FIELDS if key in a}


def validate_task(value):
    if not isinstance(value, str) or not re.fullmatch(TASK_PATTERN, value):
        raise ValueError("task must start with a letter or digit and use 1 to 64 ASCII letters, digits, dots, - or _")
    return value


def validate_script_root(value):
    # Containment and directory checks need the workspace and happen during resolution.
    if (not isinstance(value, str) or len(value) > 4096 or not value.strip()
            or value.startswith(("\\", "//", "/\\")) or any(ord(c) < 32 for c in value)):
        raise ValueError("script_root must name a directory inside the workspace in at most 4096 characters")
    path = PureWindowsPath(value)
    parts = path.parts[1:] if path.anchor else path.parts
    if (path.drive and not path.root or not parts
            or any(part.endswith((" ", ".")) or ":" in part for part in parts)):
        raise ValueError("script_root cannot use traversal, drive-relative paths or ambiguous directory names")
    return value


def validate(a, *, resolved=False):
    field = next((key for key in FIELDS if key in a), None)
    if field is None:
        return
    if "replication" in a:
        raise ValueError(f"{field} is unavailable with replication")
    if "run_id" in a or "report_offset" in a or a.get("cancel") is True:
        raise ValueError(f"{field} is only available when starting a new play_test")
    if a.get("worker", "auto") not in ("auto", "dedicated"):
        raise ValueError("worker must be auto or dedicated")
    if "task" in a:
        validate_task(a["task"])
    wait = a.get("queue_wait", 0)
    if type(wait) not in (int, float) or not 0 <= wait <= 600:
        raise ValueError("queue_wait must be a number from 0 to 600 seconds")
    if "baseline" in a:
        value = a["baseline"]
        if not isinstance(value, str) or not re.fullmatch(REPORT_PATTERN, value):
            raise ValueError("baseline must be a saved report_id of 32 lowercase hexadecimal digits")
    for field in ("sheet", "save_report", "create_folders"):
        if type(a.get(field, False)) is not bool:
            raise ValueError(f"{field} must be a boolean")
    if a.get("sheet"):
        steps = a.get("steps")
        if not isinstance(steps, list) or not any(isinstance(step, dict) and "capture" in step for step in steps):
            raise ValueError("sheet requires a capture step")
    scripts = a.get("local_scripts", False)
    if "script_root" in a:
        validate_script_root(a["script_root"])
        if resolved:
            if not isinstance(scripts, str) or not scripts.strip():
                raise ValueError("script_root requires a resolved local_scripts directory")
        elif scripts is not False:
            raise ValueError("Use either script_root or local_scripts")
    if a.get("create_folders") and not scripts and "script_root" not in a:
        raise ValueError("create_folders requires script_root or local_scripts")
