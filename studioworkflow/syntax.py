"""Offline syntax check of the local script files, compiled as loadstring would by the luau_check binary."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .binaries import build_hint, cargo_binary, on_path

REPOSITORY = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def checker_binary():
    return cargo_binary("luau_check", REPOSITORY, on_path, build_hint(REPOSITORY, "luau_check"))


def check_syntax(root, place, paths=None, limit=50):
    """Returns {checked, ok, errors: [{path, line, message, edit_file}]}. paths are relative to studio/<place>/Files."""
    files = (Path(root) / "studio" / place / "Files").resolve()
    if not files.is_dir():
        raise ValueError(f"No local files for {place}: {files} does not exist")
    if paths:
        targets = []
        for relative in paths:
            target = (files / relative.replace("\\", "/")).resolve()
            if not target.is_relative_to(files):
                raise ValueError(f"{relative} is outside studio/{place}/Files")
            if not target.is_file():
                raise ValueError(f"No local file {relative}")
            targets.append(target)
    else:
        targets = sorted(files.rglob("*.luau"))
    if not targets:
        return {"place": place, "checked": 0, "ok": True, "errors": []}
    completed = subprocess.run([str(checker_binary())], input="\n".join(map(str, targets)) + "\n",
                               capture_output=True, text=True, encoding="utf-8", timeout=300, creationflags=NO_WINDOW)
    if completed.returncode != 0:
        raise RuntimeError(f"luau_check failed: {completed.stderr.strip()[-500:]}")
    report = json.loads(completed.stdout)
    errors = []
    for error in report["errors"]:
        relative = Path(error["path"]).resolve().relative_to(files).as_posix()
        errors.append({"path": relative, "line": error["line"], "message": error["message"],
                       "edit_file": f"studio/{place}/Files/{relative}"})
    result = {"place": place, "checked": report["checked"], "ok": not errors, "error_count": len(errors),
              "errors": errors[:max(1, limit)]}
    if len(errors) > len(result["errors"]):
        result["truncated"] = True
    if errors:
        result["note"] = ("These files do not compile (loadstring would return nil): fix the syntax at the given line, "
                          "then check again")
    return result
