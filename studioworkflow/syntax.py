"""Offline syntax check of the local script files, compiled as loadstring would by the luau_check binary."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from . import rbxl
from .binaries import cargo_binary, on_path

REPOSITORY = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
REQUEST_SECONDS = 300
WORKER_SECONDS = 60
RETRY_SECONDS = 60


def checker_binary(*, verified=None):
    return cargo_binary("luau_check", REPOSITORY, on_path, verified=verified)


def _report(report, targets, sequence=None):
    if (not isinstance(report, dict)
            or (sequence is not None and (type(report.get("id")) is not int or report["id"] != sequence))
            or type(report.get("checked")) is not int or report["checked"] != len(targets)
            or not isinstance(report.get("errors"), list) or len(report["errors"]) > len(targets)):
        raise RuntimeError("luau_check failed to return a complete report")
    return report


def _once(binary, targets):
    if any("\n" in path or "\r" in path for path in targets):
        raise ValueError("The line-based luau_check protocol cannot check paths containing line breaks")
    completed = subprocess.run([str(binary)], input="\n".join(targets) + "\n", capture_output=True,
                               text=True, encoding="utf-8", timeout=REQUEST_SECONDS, creationflags=NO_WINDOW)
    if completed.returncode != 0:
        raise RuntimeError(f"luau_check failed: {completed.stderr.strip()[-500:]}")
    try:
        report = json.loads(completed.stdout)
    except (ValueError, RecursionError):
        raise RuntimeError("luau_check failed to return JSON") from None
    return _report(report, targets)


def _identity(binary, verified_sha256=None):
    try:
        if binary.is_file() and os.access(binary, os.X_OK):
            if verified_sha256 is not None:
                return str(binary), bytes.fromhex(verified_sha256)
            with binary.open("rb") as stream:
                return str(binary), hashlib.file_digest(stream, "sha256").digest()
    except OSError:
        pass
    return None


class _Checker:
    """One short-lived worker for MCP. Its cache is private to luau_check."""

    def __init__(self):
        self.lock = threading.RLock()
        self.server = self.timer = self.legacy = None
        self.retry_after = 0.0
        self.sequence = 0

    def close(self, expected=None):
        with self.lock:
            if self.server is None or (expected is not None and expected is not self.server):
                return
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            self.server.close()
            self.server = None

    def _start(self, binary, identity):
        self.server = rbxl.Server(binary, identity)
        try:
            ready = self.server.line(0.5)  # older checkers wait for EOF
        except TimeoutError:
            ready = None
        if ready != {"ready": "luau_check"}:
            self.close()
            self.legacy = identity
            self.retry_after = time.monotonic() + RETRY_SECONDS  # a slow startup can look like an old checker
            return False
        if _identity(binary) != identity:
            raise RuntimeError("luau_check changed during startup")
        self.timer = threading.Timer(WORKER_SECONDS, self.close, (self.server,))
        self.timer.daemon = True
        self.timer.start()
        return True

    def ask(self, binary, targets, verified_sha256=None):
        if not self.lock.acquire(blocking=False):
            return None  # an unrelated long batch should not hold up a single script
        try:
            identity = _identity(binary, verified_sha256)
            if self.server and (self.server.identity != identity or self.server.process.poll() is not None):
                self.close()
            if identity is None:
                return None
            if identity == self.legacy:
                if time.monotonic() < self.retry_after:
                    return None
                self.legacy = None
            if self.server is None and not self._start(binary, identity):
                return _once(checker_binary(), targets)  # reverify before a second launch
            self.sequence += 1
            try:
                report = self.server.ask([self.sequence, targets], timeout=REQUEST_SECONDS)
            except TimeoutError:
                raise RuntimeError(f"luau_check did not answer within {REQUEST_SECONDS} s") from None
            return _report(report, targets, self.sequence)
        except BaseException:
            self.close()  # never consume a late reply for the next batch
            raise
        finally:
            self.lock.release()


_WORKER = _Checker()
atexit.register(_WORKER.close)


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
            targets.append(str(target))
    else:
        targets = list(map(str, sorted(files.rglob("*.luau"))))
    if not targets:
        return {"place": place, "checked": 0, "ok": True, "errors": []}
    if rbxl.KEEP_OPEN:
        verified = {}
        binary = checker_binary(verified=verified)
        report = _WORKER.ask(binary, targets, verified.get(binary))
    else:
        binary, report = checker_binary(), None
    if report is None:
        report = _once(binary, targets)
    count, maximum = len(report["errors"]), max(1, limit)
    errors = []
    for error in report["errors"]:
        path = Path(error["path"]).resolve().relative_to(files)
        if len(errors) < maximum:
            relative = path.as_posix()
            errors.append({"path": relative, "line": error["line"], "message": error["message"],
                           "edit_file": f"studio/{place}/Files/{relative}"})
    result = {"place": place, "checked": report["checked"], "ok": not errors, "error_count": count, "errors": errors}
    if count > len(errors):
        result["truncated"] = True
    if errors:
        result["note"] = ("These files do not compile (loadstring would return nil): fix the syntax at the given line, "
                          "then check again")
    return result
