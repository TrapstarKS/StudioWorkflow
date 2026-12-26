"""Resolve a Play script tree without following redirected workspace directories."""

from pathlib import Path

from . import play_inputs, play_options


def resolve(workspace, value):
    path = Path(play_options.validate_script_root(value).replace("\\", "/"))
    root = Path(workspace).absolute()
    folder = root / path
    if folder == root or not folder.is_relative_to(root) or ".." in folder.parts:
        raise ValueError("script_root must be a directory inside this workspace")
    try:
        current = root
        play_inputs._inspect(current, True, "script_root")
        for part in folder.relative_to(root).parts:
            current /= part
            play_inputs._inspect(current, True, "script_root")
        if current.resolve(strict=True) != current:
            raise ValueError("script_root cannot pass through a link")
    except (OSError, RuntimeError):
        raise ValueError("script_root needs an existing directory inside this workspace") from None
    return current
