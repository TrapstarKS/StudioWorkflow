"""Install the matching Windows tools in the setup virtual environment."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import os
import platform
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ASSET = "StudioWorkflow-windows-x64.zip"
URL = f"https://github.com/TrapstarKS/StudioWorkflow/releases/download/v1.0.1/{ASSET}"
SHA256 = "ad3d1be1faec7d69a72c8be89c44f21bbda9950b0397882ff218f7303437e774"
FILES = ("studioworkflow-tc.exe", "play_test.exe", "rbx_query.exe", "luau_check.exe")
LIMIT = 128 * 1024 * 1024


def directory():
    return Path(sys.prefix) / "studioworkflow-bin" / SHA256


def installed(filename):
    if sys.prefix != sys.base_prefix and os.name == "nt":
        path = directory() / filename
        if path.is_file():
            return path
    return None


def install(folder, archive=None):
    if all((folder / name).is_file() for name in FILES):
        return
    if folder.exists():
        raise ValueError(f"Incomplete installation. Close the tools and remove {folder} before retrying.")
    with archive.open("rb") if archive else urllib.request.urlopen(URL, timeout=60) as source:
        data = source.read(LIMIT + 1)
    if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError(f"SHA-256 mismatch for {ASSET}. No tools installed.")
    folder.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as bundle, tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        staging = Path(tmp) / "bin"
        staging.mkdir()
        for name in FILES:
            with bundle.open(name) as src, (staging / name).open("xb") as dest:
                shutil.copyfileobj(src, dest)
        staging.rename(folder)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?", type=Path, help="use a local copy of the release ZIP")
    args = parser.parse_args()
    if os.name != "nt" or platform.machine().lower() not in ("amd64", "x86_64"):
        print("Skipping prebuilt tools (Windows x64 only).", file=sys.stderr)
        return
    if sys.prefix == sys.base_prefix:
        parser.error("Run with the Python interpreter in the setup virtual environment.")
    try:
        install(directory(), args.archive)
    except (OSError, http.client.HTTPException, ValueError, KeyError, zipfile.BadZipFile) as error:
        parser.exit(1, f"Windows tools: {error}\nSet STUDIOWORKFLOW_SKIP_BINARIES=1 for plugin-only setup.\n")
    print(f"Windows tools ready in {directory()}", file=sys.stderr)


if __name__ == "__main__":
    main()
