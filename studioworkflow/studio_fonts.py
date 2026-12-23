"""Roblox Studio's fonts, default sky and built-in images on Linux, downloaded when someone asks from the address Roblox
installs Studio from.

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
# Package: its folder in a Studio, and what it has to bring there. The engine draws no default sky without all of its
# images, and the sun and the moon come apart from the rest. A picture with the default character needs its face.
PACKAGES = {"content-fonts.zip": ("content/fonts", "families"),
            "content-textures3.zip": ("PlatformContent/pc/textures", "sky/sky512_up.tex"),
            "content-sky.zip": ("content/sky", "sun.jpg"),
            "content-textures2.zip": ("content/textures", "face.png")}
LIMIT = 64 * 1024 * 1024
UNPACKED_LIMIT = 256 * 1024 * 1024
MAX_FILES = 10000
SECONDS = 300
NOTE = ("These files belong to Roblox and come from the address Roblox installs Studio from. "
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
    """(package, address, MD5, bytes, unpacked bytes) of each package in the current Studio."""
    try:
        version = json.loads(_text(CURRENT, 65536, deadline))["clientVersionUpload"]
        if not re.fullmatch(r"version-[0-9a-f]{16}", version):
            raise ValueError
        lines = _text(f"{FILES}/{version}-rbxPkgManifest.txt", 1024 * 1024, deadline).splitlines()
        found = []
        for package in PACKAGES:
            # After a line with the format, four lines for each package.
            row = lines.index(package)
            digest, size, unpacked = lines[row + 1].lower(), int(lines[row + 2]), int(lines[row + 3])
            if (lines[0] != "v0" or row % 4 != 1 or not re.fullmatch(r"[0-9a-f]{32}", digest)
                    or not 0 < size <= LIMIT or not 0 < unpacked <= UNPACKED_LIMIT):
                raise ValueError
            found.append((package, f"{FILES}/{version}-{package}", digest, size, unpacked))
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise ValueError("Roblox's list of Studio files is not in the expected format. Nothing was downloaded.") from error
    return found


def _extract(package, bundle, studio, unpacked):
    place, needed = PACKAGES[package]
    folder, members = studio / place, bundle.infolist()
    if len(members) > MAX_FILES or sum(item.file_size for item in members) != unpacked:
        raise ValueError(f"{package} does not have the contents Roblox lists")
    count = 0
    for item in members:
        # The ZIP is made on Windows and separates folders with a backslash.
        parts = item.orig_filename.replace("\\", "/").split("/")
        if not parts[-1]:
            continue
        if (any(part in ("", ".", "..") or ":" in part or not part.isprintable() for part in parts)
                or item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise ValueError(f"Unsafe file in {package}: {item.orig_filename!r}")
        path = folder.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        with bundle.open(item) as source, path.open("xb") as dest:  # x: never through a link or over another entry.
            written = 0
            while chunk := source.read(1024 * 1024):
                written += len(chunk)
                if written > item.file_size:
                    raise ValueError(f"{package} does not have the contents Roblox lists")
                dest.write(chunk)
        count += 1
    if not (folder / needed).exists():
        raise ValueError(f"{package} has no {needed}")
    return count


def _install(package, url, digest, size, unpacked, studio, deadline):
    with tempfile.TemporaryFile(dir=studio.parent) as data:
        _download(url, data, size, deadline)
        received = data.tell()
        data.seek(0)
        # MD5 is the only sum Roblox publishes. https is what vouches for the origin.
        if (received != size or hashlib.file_digest(
                data, lambda: hashlib.md5(usedforsecurity=False)).hexdigest() != digest):
            raise ValueError(f"{package} does not match the sum Roblox lists. Nothing was installed.")
        try:
            with zipfile.ZipFile(data) as bundle:
                return _extract(package, bundle, studio, unpacked)
        except (zipfile.BadZipFile, NotImplementedError, EOFError) as error:
            raise ValueError(f"{package} cannot be read. Nothing was installed.") from error


def fetch(*, confirm=False):
    """Says what it would download and where to, and does it only with `confirm`."""
    if sys.platform != "linux":
        raise ValueError("On this system Play uses the files of the installed Roblox Studio. This command is for Linux.")
    deadline = time.monotonic() + SECONDS
    packages = available(deadline)
    target = linux.studio_directory()
    result = {"sources": [url for _, url, *_ in packages], "download_bytes": sum(size for *_, size, _ in packages),
              "unpacked_bytes": sum(unpacked for *_, unpacked in packages), "destination": str(target),
              "installed": all((target / place / needed).exists() for place, needed in PACKAGES.values()), "note": NOTE}
    if not confirm:
        return {**result, "state": "dry_run", "next": "repeat with --confirm to download"}
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".studio-") as staging:
        new, old = Path(staging) / "new", Path(staging) / "old"
        count = sum(_install(*package, new, deadline) for package in packages)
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
