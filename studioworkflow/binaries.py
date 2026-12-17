"""Locating the Rust binaries. tools/ builds from public crates; tc/ needs the private kiustudio engine.

A machine that changed CARGO_TARGET_DIR has builds in both places, so pick the newest rather than the first found."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat

from . import prebuilt

REPOSITORY = Path(__file__).resolve().parent.parent
OVERRIDES = {
    "studioworkflow-tc": "STUDIOWORKFLOW_TC",
    "play_test": "STUDIOWORKFLOW_PLAY_TEST",
    "rbx_query": "STUDIOWORKFLOW_RBX_QUERY",
    "luau_check": "STUDIOWORKFLOW_LUAU_CHECK",
}
CRATES = {
    "studioworkflow-tc": "tc",
    "play_test": "tc",
    "rbx_query": "tools",
    "luau_check": "tools",
}
PRIVATE_ENGINE = ("tc/ builds only with read access to kiustudio, a private repository; without it, work through "
                  "Roblox Studio with the plugin (file sync, check_syntax and rbxl_query do not use this binary)")
# Names the checkout our last build came from. cargo does not touch a binary whose sources did not change, so its
# mtime alone would keep looking older than the checkout.
STAMP = ".studioworkflow-built"


def on_path(name):
    """Look up the exact filename in explicit absolute PATH entries only."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        candidate = directory / name
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate  # rustup needs the original cargo link name.
        except OSError:
            continue
    return None


def file_name(name):
    return f"{name}.exe" if os.name == "nt" else name


def configured_target(repository):
    configured = os.environ.get("CARGO_TARGET_DIR")
    if configured:
        # A relative build folder belongs to the checkout, never the MCP client's game folder.
        return Path(repository or REPOSITORY) / configured
    return None


def target_folders(repository=None):
    """tc/target is searched for every binary because older checkouts built rbx_query and luau_check there."""
    root = Path(repository or REPOSITORY)
    folders = [root / crate / "target" for crate in ("tc", "tools")]
    configured = configured_target(root)
    if configured and configured not in folders:
        folders.append(configured)
    return folders


def build_folder(repository=None, crate="tc"):
    target = configured_target(repository) or Path(repository or REPOSITORY) / crate / "target"
    return target / "release"


def built(name, repository=None):
    """(path, mtime) of the newest build, or None."""
    newest = None
    for folder in target_folders(repository):
        candidate = folder / "release" / file_name(name)
        try:
            info = candidate.stat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and (newest is None or info.st_mtime > newest[1]):
            newest = (candidate, info.st_mtime)
    return newest


def checkout(repository=None):
    return str(Path(repository or REPOSITORY).resolve())


def checked(path, repository=None):
    """mtime of our stamp next to path, or 0 when another checkout wrote it. Checkouts sharing CARGO_TARGET_DIR
    build over each other."""
    marker = Path(path).parent / STAMP
    try:
        if marker.read_text(encoding="utf-8").strip() != checkout(repository):
            return 0.0
        return marker.stat().st_mtime
    except OSError:
        return 0.0


def stamp(repository=None):
    try:
        (build_folder(repository) / STAMP).write_text(checkout(repository) + "\n", encoding="utf-8")
    except OSError:
        pass


def build_hint(repository=None, binary=None):
    crate = CRATES.get(binary, "tc")
    manifest = Path(repository or REPOSITORY) / crate / "Cargo.toml"
    only = f" --bin {binary}" if binary else ""
    return (f'run: cargo build --locked --release -j 1 --manifest-path "{manifest}"{only} '
            f"(builds into {build_folder(repository, crate)})")


def cargo_binary(name, repository=None, search=on_path, hint=None):
    variable = OVERRIDES[name]
    override = os.environ.get(variable)
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise RuntimeError(f"Set {variable} to an absolute path to the executable or unset it for automatic discovery.")
        return path
    packaged = prebuilt.installed(file_name(name), fresh=True)
    if packaged:
        return packaged
    found = built(name, repository)
    if found:
        return found[0]
    # shutil.which may implicitly consider the current directory on Windows.
    found = (on_path if search is shutil.which else search)(file_name(name))
    if found:
        return Path(found)
    needs = f". {PRIVATE_ENGINE}" if CRATES[name] == "tc" else ""
    setup = ""
    if prebuilt.host_target():
        setup = "Run python -m studioworkflow.prebuilt in the setup venv for available tools. "
    raise RuntimeError(f"{name} is not built; {setup}{hint or build_hint(repository, name)}{needs}")
