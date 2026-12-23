"""Roblox Studio's fonts on Linux, downloaded from the address Roblox installs Studio from when someone asks.

They belong to Roblox, so no package or repository of StudioWorkflow carries them."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
import urllib.request
import zipfile

from . import linux

CURRENT = "https://clientsettingscdn.roblox.com/v2/client-version/WindowsStudio64"
FILES = "https://setup.rbxcdn.com"
PACKAGE = "content-fonts.zip"
LIMIT = 64 * 1024 * 1024
UNPACKED_LIMIT = 256 * 1024 * 1024
MAX_FILES = 2000
SECONDS = 300
NOTE = ("These fonts belong to Roblox and come from the address Roblox installs Studio from. "
        "StudioWorkflow does not include them.")


def _download(url, dest, limit, deadline):
    with urllib.request.urlopen(url, timeout=30) as source:
        if not source.geturl().startswith("https://"):
            raise ValueError(f"{url} was redirected to an address without https")
        while True:
            chunk = source.read1(1024 * 1024)
            if time.monotonic() >= deadline:
                raise TimeoutError(f"The download took more than {SECONDS} seconds. Nothing was installed.")
            if not chunk:
                return
            if dest.tell() + len(chunk) > limit:
                raise ValueError(f"{url} is larger than expected")
            dest.write(chunk)


def _text(url, limit, deadline):
    data = io.BytesIO()
    _download(url, data, limit, deadline)
    return data.getvalue().decode("utf-8")


def available(deadline):
    """(address, MD5, bytes, unpacked bytes) of the fonts in the current Studio."""
    try:
        version = json.loads(_text(CURRENT, 65536, deadline))["clientVersionUpload"]
        if not re.fullmatch(r"version-[0-9a-f]{16}", version):
            raise ValueError
        lines = _text(f"{FILES}/{version}-rbxPkgManifest.txt", 1024 * 1024, deadline).splitlines()
        # After a line with the format, four lines for each package.
        row = lines.index(PACKAGE)
        digest, size, unpacked = lines[row + 1].lower(), int(lines[row + 2]), int(lines[row + 3])
        if (lines[0] != "v0" or row % 4 != 1 or not re.fullmatch(r"[0-9a-f]{32}", digest)
                or not 0 < size <= LIMIT or not 0 < unpacked <= UNPACKED_LIMIT):
            raise ValueError
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise ValueError("Roblox's list of Studio files is not in the expected format. Nothing was downloaded.") from error
    return f"{FILES}/{version}-{PACKAGE}", digest, size, unpacked


def _extract(bundle, folder, unpacked):
    members = bundle.infolist()
    if len(members) > MAX_FILES or sum(item.file_size for item in members) != unpacked:
        raise ValueError(f"{PACKAGE} does not have the contents Roblox lists")
    count = 0
    for item in members:
        # The ZIP is made on Windows and separates folders with a backslash.
        parts = item.orig_filename.replace("\\", "/").split("/")
        if not parts[-1]:
            continue
        if (any(part in ("", ".", "..") or ":" in part or not part.isprintable() for part in parts)
                or item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise ValueError(f"Unsafe file in {PACKAGE}: {item.orig_filename!r}")
        path = folder.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        with bundle.open(item) as source, path.open("xb") as dest:  # x: never through a link or over another entry.
            written = 0
            while chunk := source.read(1024 * 1024):
                written += len(chunk)
                if written > item.file_size:
                    raise ValueError(f"{PACKAGE} does not have the contents Roblox lists")
                dest.write(chunk)
        count += 1
    if not (folder / "families").is_dir():
        raise ValueError(f"{PACKAGE} has no font families")
    return count


def fetch(*, confirm=False):
    """Says what it would download and where to, and does it only with `confirm`."""
    if sys.platform != "linux":
        raise ValueError("On this system Play uses the fonts of the installed Roblox Studio. This command is for Linux.")
    deadline = time.monotonic() + SECONDS
    url, digest, size, unpacked = available(deadline)
    target = linux.studio_directory()
    result = {"source": url, "download_bytes": size, "unpacked_bytes": unpacked, "destination": str(target),
              "installed": linux.studio_fonts() is not None, "note": NOTE}
    if not confirm:
        return {**result, "state": "dry_run", "next": "repeat with --confirm to download"}
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".studio-") as staging:
        archive, new, old = (Path(staging) / name for name in ("fonts.zip", "new", "old"))
        with archive.open("w+b") as data:
            _download(url, data, size, deadline)
            received = data.tell()
            data.seek(0)
            # MD5 is the only sum Roblox publishes. https is what vouches for the origin.
            if (received != size or hashlib.file_digest(
                    data, lambda: hashlib.md5(usedforsecurity=False)).hexdigest() != digest):
                raise ValueError(f"{PACKAGE} does not match the sum Roblox lists. Nothing was installed.")
            try:
                with zipfile.ZipFile(data) as bundle:
                    count = _extract(bundle, new / "content" / "fonts", unpacked)
            except (zipfile.BadZipFile, NotImplementedError, EOFError) as error:
                raise ValueError(f"{PACKAGE} cannot be read. Nothing was installed.") from error
        replaced = os.path.lexists(target)
        if replaced:
            target.rename(old)
        try:
            new.rename(target)
        except OSError:
            if replaced:
                old.rename(target)
            raise
    return {**result, "installed": True, "state": "installed", "files": count}
