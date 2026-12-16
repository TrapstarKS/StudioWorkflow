"""Locating the Rust binaries. tools/ builds from public crates; tc/ needs the private kiustudio engine.

A machine that changed CARGO_TARGET_DIR has builds in both places, so pick the newest rather than the first found."""

from __future__ import annotations

import os
from pathlib import Path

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
    """Absolute PATH entries only. Windows would otherwise search the current folder first."""
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if directory and Path(directory).is_absolute() and (Path(directory) / name).is_file():
            return Path(directory) / name
    return None


def file_name(name):
    return f"{name}.exe" if os.name == "nt" else name


def target_folders(repository=None):
    """tc/target is searched for every binary because older checkouts built rbx_query and luau_check there."""
    root = Path(repository or REPOSITORY)
    folders = [root / crate / "target" for crate in ("tc", "tools")]
    configured = os.environ.get("CARGO_TARGET_DIR")
    if configured and Path(configured) not in folders:
        folders.append(Path(configured))
    return folders


def build_folder(repository=None, crate="tc"):
    configured = os.environ.get("CARGO_TARGET_DIR")
    target = Path(configured) if configured else Path(repository or REPOSITORY) / crate / "target"
    return target / "release"


def built(name, repository=None):
    """(path, mtime) of the newest build, or None."""
    newest = None
    for folder in target_folders(repository):
        candidate = folder / "release" / file_name(name)
        try:
            modified = candidate.stat().st_mtime
        except OSError:
            continue
        if newest is None or modified > newest[1]:
            newest = (candidate, modified)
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
    return (f'run: cargo build --release --manifest-path "{manifest}"{only} '
            f"(builds into {build_folder(repository, crate)})")


def cargo_binary(name, repository=None, search=on_path, hint=None):
    override = os.environ.get(OVERRIDES[name])
    if override:
        return Path(override)
    packaged = prebuilt.installed(file_name(name))
    if packaged:
        return packaged
    found = built(name, repository)
    if found:
        return found[0]
    found = search(file_name(name))
    if found:
        return Path(found)
    needs = f". {PRIVATE_ENGINE}" if CRATES[name] == "tc" else ""
    windows = "On Windows x64 run python -m studioworkflow.prebuilt in the setup venv. " if os.name == "nt" else ""
    raise RuntimeError(f"{name} is not built; {windows}{hint or build_hint(repository, name)}{needs}")
