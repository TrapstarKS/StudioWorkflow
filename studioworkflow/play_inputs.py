"""Bounded local inputs for one Play. Never write into the script mirror."""

import contextlib
import hashlib
import os
from pathlib import Path
import stat
import time
import unicodedata


MAX_ENTRIES = 50_000
MAX_BYTES = 128 * 1024 * 1024
SNAPSHOT_SECONDS = 60
FOLDER_MARKER = ".sw-create-folders"
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_BLOCK = 256 * 1024


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_nlink,
            getattr(info, "st_birthtime_ns", None), info.st_ctime_ns)


def _inspect(path, directory, label="local_scripts"):
    info = os.lstat(path)
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"{label} requires ordinary directories and unlinked files")
    return info


def _check(info, expected):
    if _stamp(info) != expected:
        raise ValueError("local_scripts changed during snapshot. Retry after edits finish.")


@contextlib.contextmanager
def _script_reader(path, stamp):
    fd = os.open(path, _READ_FLAGS)
    try:
        opened = os.fstat(fd)
        # Windows can report creation time via lstat and change time via fstat for the same file.
        if os.name == "nt":
            stamp = (*stamp[:-1], opened.st_ctime_ns)
        _check(opened, stamp)
        yield fd
        _check(os.fstat(fd), stamp)
    finally:
        os.close(fd)


def script_paths(paths, place=None):
    if not isinstance(paths, list) or not 1 <= len(paths) <= 256:
        raise ValueError("local_scripts needs true, false or a list of 1 to 256 script paths")
    selected = []
    keys = set()
    for text in paths:
        if not isinstance(text, str) or not 1 <= len(text) <= 1024:
            raise ValueError("local_scripts paths must be nonempty project-relative strings")
        parts = text.replace("\\", "/").split("/")
        if any(not p or p.endswith((" ", ".")) or ":" in p or any(ord(c) < 32 for c in p) for p in parts):
            raise ValueError("local_scripts cannot contain absolute paths, traversal or empty components")
        if parts[0].casefold() == "studio":
            if len(parts) < 5 or parts[2] != "Files" or (place is not None and parts[1] != place):
                raise ValueError("local_scripts paths must belong to studio/<place>/Files for the selected place")
            parts = parts[3:]
        elif parts[0] == "Files":
            parts = parts[1:]
        if len(parts) < 2 or not parts[-1].endswith(".luau") or len(parts) > 64:
            raise ValueError("local_scripts needs individual .luau files under a service, at most 64 levels deep")
        relative = Path(*parts)
        folded = unicodedata.normalize("NFC", relative.as_posix()).casefold()
        if folded in keys:
            raise ValueError("Duplicate or ambiguous local_scripts paths")
        keys.add(folded)
        selected.append(relative)
    return selected


def _read_script(reader, remaining, checkpoint, consume):
    while chunk := os.read(reader, min(_BLOCK, remaining + 1)):
        checkpoint()
        remaining -= len(chunk)
        if remaining < 0:
            raise ValueError("local_scripts grew during snapshot")
        consume(chunk)
    if remaining:
        raise ValueError("local_scripts changed during snapshot. Retry after edits finish.")


def snapshot_scripts(source, scratch, job, paths=None, *, deadline=None):
    return _snapshot_scripts(source, Path(scratch) / "Files", job, paths, deadline=deadline)


def script_hashes(source):
    """Hash the same guarded snapshot without writing an overlay."""
    return _snapshot_scripts(source, None, None, None)


def _snapshot_scripts(source, target, job, paths, *, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + SNAPSHOT_SECONDS
    if not isinstance(source, str) or not source.strip():
        raise ValueError("local_scripts is the folder of the place's script files")
    root = Path(source).absolute()
    if ".." in root.parts:
        raise ValueError("Invalid local_scripts directory")
    options = getattr(job, "options", {})
    if "script_root" in options:
        from . import play_script_root
        if not job.workspace or play_script_root.resolve(job.workspace, options["script_root"]) != root:
            raise ValueError("script_root must match the workspace script directory")

    def checkpoint():
        if job:
            job.raise_if_cancelled()
        if time.monotonic() >= deadline:
            raise RuntimeError("local_scripts snapshot timed out")

    checkpoint()
    ancestors = {}
    if root.name == "Files" and root.parent.parent.name == "studio":
        ancestors = {p: _inspect(p, True) for p in (root.parent.parent, root.parent)}
    try:
        _inspect(root, True)
    except OSError:
        raise ValueError("local_scripts is the folder of the place's script files. Check the directory.") from None
    pending = [root] if paths is None else []
    entries = total = 0
    stamps = []
    if target is None:
        hashes = {}
    else:
        target.mkdir(mode=0o700)
        destinations = {str(target)}
    if paths is not None:
        parents = {root: _inspect(root, True)}
        for relative in script_paths(paths, root.parent.name):
            checkpoint()
            path = root / relative
            try:
                for parent in reversed(relative.parents):
                    folder = root / parent
                    if folder not in parents:
                        parents[folder] = _inspect(folder, True)
                info = _inspect(path, False)
            except FileNotFoundError:
                raise ValueError("Selected local_scripts file is missing. Deleted scripts keep their saved version. "
                                 "Choose an existing .luau file or omit the overlay.") from None
            total += info.st_size
            if total > MAX_BYTES:
                raise ValueError("local_scripts exceeds the 128 MiB snapshot limit")
            stamps.append((path, _stamp(info), target / relative.parent, relative.name))
    while pending:
        checkpoint()
        directory = pending.pop()
        stamps.append((directory, _stamp(_inspect(directory, True)), None, None))
        relative = directory.relative_to(root)
        if target is None:
            destination = relative.as_posix() + "/" if relative.parts else ""
        else:
            destination = target / relative
        with os.scandir(directory) as listing:
            for entry in listing:
                checkpoint()
                entries += 1
                if entries > MAX_ENTRIES:
                    raise ValueError("local_scripts exceeds the 50000-entry inspection limit")
                if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                    path = Path(entry.path)
                    _inspect(path, True)
                    pending.append(path)
                elif entry.name.endswith(".luau"):
                    info = _inspect(entry.path, False)
                    total += info.st_size
                    if total > MAX_BYTES:
                        raise ValueError("local_scripts exceeds the 128 MiB snapshot limit")
                    stamps.append((entry.path, _stamp(info), destination, entry.name))
                elif target is None and entry.name.casefold().endswith(".luau"):
                    raise ValueError("A script inventory requires the exact .luau extension")
    for path, stamp, destination, name in stamps:
        checkpoint()
        if paths is not None:
            for parent in reversed(path.relative_to(root).parents):
                folder = root / parent
                if not os.path.samestat(parents[folder], _inspect(folder, True)):
                    raise ValueError("local_scripts directory changed during snapshot")
        _check(os.lstat(path), stamp)
        if destination is None:
            continue
        if target is None:
            key = destination + name
            if key.startswith(FOLDER_MARKER + "/") or key in hashes:
                raise ValueError("The script snapshot contains a reserved or duplicate path")
            digest = hashlib.sha256()
            with _script_reader(path, stamp) as reader:
                _read_script(reader, stamp[3], checkpoint, digest.update)
            hashes[key] = digest.hexdigest()
            continue
        if str(destination) not in destinations:
            destination.mkdir(parents=True, exist_ok=True)
            destinations.add(str(destination))
        with _script_reader(path, stamp) as reader, (destination / name).open("xb") as writer:
            _read_script(reader, stamp[3], checkpoint, writer.write)
    for path, stamp, _, _ in stamps:
        checkpoint()
        _check(os.lstat(path), stamp)
    if paths is not None:
        for folder, info in parents.items():
            checkpoint()
            if not os.path.samestat(info, _inspect(folder, True)):
                raise ValueError("local_scripts directory changed during snapshot")
    for folder, info in ancestors.items():
        if not os.path.samestat(info, _inspect(folder, True)):
            raise ValueError("local_scripts directory changed during snapshot")
    if "script_root" in options and play_script_root.resolve(job.workspace, options["script_root"]) != root:
        raise ValueError("script_root changed during snapshot")
    checkpoint()
    if target is None:
        return hashes
    marker = target / FOLDER_MARKER
    if os.path.lexists(marker):
        raise ValueError("The script snapshot contains a reserved path")
    if options.get("create_folders") is True:
        with marker.open("xb") as handle:
            handle.write(b"1\n")
    return str(target)


def profile_path(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("profile_dir needs a nonempty directory")
    folder = Path(value).absolute()
    if ".." in folder.parts or folder == Path(folder.anchor):
        raise ValueError("Invalid profile_dir")
    parents = list(folder.parents)
    if len(parents) >= 3 and parents[1].name == "play-profiles" and parents[2].name == ".studio-workflow":
        for parent in reversed(parents[:3]):
            with contextlib.suppress(FileNotFoundError):
                _inspect(parent, True, "profile_dir")
    for path in (folder, folder / "data", folder / ".lock", folder / "identity.json"):
        with contextlib.suppress(FileNotFoundError):
            _inspect(path, path in (folder, folder / "data"), "profile_dir")
    return str(folder)


@contextlib.contextmanager
def saved_copy(path, job=None):
    """Retain one immutable version through all device runs without copying the map."""
    # The workspace refreshes mtime on cache hits, even during another process's Play.
    info = _inspect(path, False, "saved place")

    with path.open("rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise ValueError("The saved place changed before Play")
        yield
        current = _inspect(path, False, "saved place")
        error = "The saved place changed during Play. Retry with a stable version."
        if info.st_size != current.st_size or info.st_size != os.fstat(handle.fileno()).st_size:
            raise ValueError(error)
        if not os.path.samestat(info, current):
            # POSIX rename can publish an identical download from another host process.
            deadline = time.monotonic() + SNAPSHOT_SECONDS
            with path.open("rb") as other:
                if not os.path.samestat(current, os.fstat(other.fileno())):
                    raise ValueError(error)
                while chunk := handle.read(256 * 1024):
                    if job:
                        job.raise_if_cancelled()
                    if time.monotonic() >= deadline or other.read(len(chunk)) != chunk:
                        raise ValueError(error)
                if other.read(1) or not os.path.samestat(current, path.lstat()):
                    raise ValueError(error)
